"""Archetype mining + anti-pattern gates (SP-10 workbench).

Two jobs, one stdlib-only module with **no intra-package imports** (so it
runs standalone in CI and loads via ``importlib`` in tests without the
package-race caveat):

1. **Mining** — classify graphs from the cross-project corpus into shapes
   (loop-back, stall, budget-blow, fail-gate) and report *counts*.
   Sources, all fail-open: local phase graphs (``.planning/phases/*/``
   + ``.swarm/plans/*.json``), ``swarm.cross_project_corpus.fetch_corpus()``
   (SB-7; unavailable until the server advertises it), and an SP-6 bench
   report JSON when one exists. Unknown outcomes are counted as unknown —
   never invented.

2. **Anti-pattern gates** — ``python -m swarm.archetype gate <graph.json>``
   runs two detectors, prints machine-readable JSON, exits 0 (pass) /
   1 (violations) / 2 (bad input):

   - *unbounded-loop-back*: a cycle (SCC with a self-loop or ≥2 nodes, or
     a rework counter with no cap) whose nodes declare **no** numeric
     bound (``max_attempts``/``max_iterations``/``max_loops``/``bound``/
     ``limit``/``counter``/``retry_cap`` > 0, or ``bounded: true``).
     Mirrors the loop-contract discipline (``taskstore.rework-cap``:
     rework beyond ``MAX_REWORK_LOOPS`` escalates instead of looping).
   - *undecorated-waiting*: a node in a waiting state without a non-empty
     ``reason`` **and** attribution (``attribution``/``owner``/
     ``waiting_on``/``attributed_to``/``project``). Mirrors
     ``swarm/waiting.py``: a waiting node is only explainable with
     kind/project evidence.

Graph JSON schema (gate input)::

    {"graph_id": "g1", "cross_project": false,
     "nodes": [{"id": "n1", "state": "planned", "archetype": "code",
                "max_attempts": 3, "reason": "...", "attribution": "..."}],
     "edges": [{"from": "n1", "to": "n2"}]}

Edges are also accepted as node ``depends_on``/``next`` lists.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: States that mean "this node is waiting on something".
WAITING_STATES = frozenset(
    {
        "waiting",
        "waiting-on-decision",
        "waiting-on-htil",
        "waiting-on-foreign",
        "waiting-on-realm",
        "waiting-on-bus",
        "waiting-on-lane",
        "waiting-on-plane",
        "paused",
        "awaiting-decision",
        "blocked",
    }
)

#: Numeric fields that declare a loop bound when > 0.
BOUND_FIELDS = (
    "max_attempts",
    "max_iterations",
    "max_loops",
    "bound",
    "limit",
    "counter",
    "retry_cap",
    "rework_cap",
)

#: Fields that decorate a waiting node with attribution.
ATTRIBUTION_FIELDS = ("attribution", "owner", "waiting_on", "attributed_to", "project", "kind")

#: Mining shapes.
SHAPES = ("loop_back", "stall", "budget_blow", "fail_gate")

_FAIL_GATE_VALUES = frozenset(
    {"failed", "fail", "changes_requested", "changes-requested", "rejected", "blocked"}
)


# ---------------------------------------------------------------------------
# Graph parsing (tolerant; gates never raise on odd input, they report it)
# ---------------------------------------------------------------------------


def archetype_of(record: Any) -> str:
    """Archetype key: explicit ``archetype`` else capability head.

    A local mirror of ``swarm.cost_model.archetype_of`` (kept import-free):
    ``code.backend`` -> ``code``; unusable input -> ``"unknown"``.
    """
    if isinstance(record, Mapping):
        explicit = record.get("archetype")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        return archetype_of(record.get("capability"))
    if isinstance(record, str) and record.strip():
        return record.strip().split(".")[0].strip() or "unknown"
    return "unknown"


def normalize_graph(raw: Any) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """``(nodes, edges)`` from a graph document or a bare node list.

    Nodes keep every declared field (detectors read them); edges are
    ``(from_id, to_id)`` pairs from the top-level ``edges`` list or from
    per-node ``depends_on``/``next``.
    """
    nodes: list[dict[str, Any]] = []
    edges: list[tuple[str, str]] = []
    if isinstance(raw, Mapping):
        raw_nodes = raw.get("nodes", [])
        raw_edges = raw.get("edges", [])
    elif isinstance(raw, list):
        raw_nodes, raw_edges = raw, []
    else:
        return [], []
    if isinstance(raw_nodes, list):
        for item in raw_nodes:
            if isinstance(item, Mapping) and str(item.get("id", "")).strip():
                nodes.append(dict(item))
            elif isinstance(item, str) and item.strip():
                nodes.append({"id": item.strip()})
    node_ids = {n["id"] for n in nodes}
    if isinstance(raw_edges, list):
        for edge in raw_edges:
            if not isinstance(edge, Mapping):
                continue
            frm, to = edge.get("from", edge.get("source")), edge.get("to", edge.get("target"))
            if (
                isinstance(frm, str)
                and isinstance(to, str)
                and frm.strip()
                and to.strip()
                and frm.strip() in node_ids
                and to.strip() in node_ids
            ):
                edges.append((frm.strip(), to.strip()))
    for node in nodes:
        for key in ("depends_on", "next", "successors"):
            targets = node.get(key)
            if isinstance(targets, list):
                for to in targets:
                    if isinstance(to, str) and to.strip() in node_ids:
                        edges.append((node["id"], to.strip()))
    return nodes, edges


def _state_of(node: Mapping[str, Any]) -> str:
    state = node.get("state")
    return state.strip().lower() if isinstance(state, str) else ""


def _is_bounded(node: Mapping[str, Any]) -> bool:
    if node.get("bounded") is True:
        return True
    for key in BOUND_FIELDS:
        value = node.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return True
    return False


def _decorated_waiting(node: Mapping[str, Any]) -> bool:
    reason = node.get("reason")
    if not (isinstance(reason, str) and reason.strip()):
        return False
    return any(isinstance(node.get(key), str) and str(node.get(key)).strip() for key in ATTRIBUTION_FIELDS)


# ---------------------------------------------------------------------------
# Cycle detection (iterative Tarjan SCC)
# ---------------------------------------------------------------------------


def find_cycles(nodes: list[dict[str, Any]], edges: list[tuple[str, str]]) -> list[list[str]]:
    """Cycle groups: SCCs of size > 1 plus self-loops, each sorted."""
    adjacency: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for frm, to in edges:
        if frm in adjacency and to not in adjacency[frm]:
            adjacency[frm].append(to)
    index_counter = 0
    stack: list[str] = []
    lowlink: dict[str, int] = {}
    index: dict[str, int] = {}
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    for root in adjacency:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, child_i = work[-1]
            if child_i == 0:
                index[node] = index_counter
                lowlink[node] = index_counter
                index_counter += 1
                stack.append(node)
                on_stack.add(node)
            neighbours = adjacency[node]
            if child_i < len(neighbours):
                work[-1] = (node, child_i + 1)
                nxt = neighbours[child_i]
                if nxt not in index:
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], index[nxt])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == index[node]:
                    scc: list[str] = []
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        scc.append(member)
                        if member == node:
                            break
                    if len(scc) > 1:
                        cycles.append(sorted(scc))
                    elif scc and scc[0] in adjacency[scc[0]]:
                        cycles.append([scc[0]])
    return cycles


# ---------------------------------------------------------------------------
# Anti-pattern detectors (shared by both entrypoints; graph_review mirrors)
# ---------------------------------------------------------------------------


def detect_unbounded_loop_backs(nodes: list[dict[str, Any]], edges: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Cycles (and uncapped rework counters) with no declared bound."""
    by_id = {n["id"]: n for n in nodes}
    violations: list[dict[str, Any]] = []
    for cycle in find_cycles(nodes, edges):
        if any(_is_bounded(by_id[node_id]) for node_id in cycle):
            continue
        violations.append(
            {
                "kind": "unbounded-loop-back",
                "nodes": cycle,
                "message": f"cycle {cycle} declares no bound/counter (no {', '.join(BOUND_FIELDS)} > 0 or bounded flag)",
            }
        )
    for node in nodes:
        rework = node.get("rework_loops")
        if (
            isinstance(rework, (int, float))
            and not isinstance(rework, bool)
            and rework > 0
            and not _is_bounded(node)
        ):
            violations.append(
                {
                    "kind": "unbounded-loop-back",
                    "nodes": [node["id"]],
                    "message": f"node {node['id']!r} has rework_loops={rework} with no declared bound/counter",
                }
            )
    return violations


def detect_undecorated_waiting(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Waiting nodes lacking reason+attribution (waiting.py's evidence rule)."""
    violations: list[dict[str, Any]] = []
    for node in nodes:
        state = _state_of(node)
        if state in WAITING_STATES and not _decorated_waiting(node):
            violations.append(
                {
                    "kind": "undecorated-waiting",
                    "nodes": [node["id"]],
                    "message": f"node {node['id']!r} is {state!r} without reason+attribution",
                }
            )
    return violations


def check_gate(graph: Any) -> dict[str, Any]:
    """Run both detectors over one graph; the gate verdict as a dict."""
    nodes, edges = normalize_graph(graph)
    violations = detect_unbounded_loop_backs(nodes, edges) + detect_undecorated_waiting(nodes)
    graph_id = graph.get("graph_id") if isinstance(graph, Mapping) else None
    return {
        "gate": "archetype-anti-pattern",
        "graph_id": graph_id,
        "pass": not violations,
        "violations": violations,
        "counts": {"nodes": len(nodes), "edges": len(edges), "violations": len(violations)},
    }


# ---------------------------------------------------------------------------
# Mining: classify shapes, count them
# ---------------------------------------------------------------------------


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _gate_failing(record: Mapping[str, Any]) -> bool:
    verdict = record.get("gate_verdict", record.get("gate_status", record.get("outcome")))
    if isinstance(verdict, str) and verdict.strip().lower() in _FAIL_GATE_VALUES:
        return True
    gates = record.get("gates")
    if isinstance(gates, list):
        for gate in gates:
            if isinstance(gate, Mapping):
                status = gate.get("verdict", gate.get("status"))
                if isinstance(status, str) and status.strip().lower() in _FAIL_GATE_VALUES:
                    return True
            elif isinstance(gate, str) and gate.strip().lower() in _FAIL_GATE_VALUES:
                return True
    return False


def classify_graph(record: Mapping[str, Any]) -> list[str]:
    """Shapes one graph record belongs to (subset of :data:`SHAPES`)."""
    shapes: list[str] = []
    nodes, edges = normalize_graph(record)
    rework = _number(record.get("rework_loops"))
    if find_cycles(nodes, edges) or (rework is not None and rework >= 1):
        shapes.append("loop_back")
    stalled = _number(record.get("stalled_s"))
    has_waiting = any(_state_of(node) in WAITING_STATES for node in nodes)
    if has_waiting or (stalled is not None and stalled > 0):
        shapes.append("stall")
    spent, budget = _number(record.get("spent_s")), _number(record.get("budget_s"))
    if spent is not None and budget is not None and spent > budget:
        shapes.append("budget_blow")
    if _gate_failing(record):
        shapes.append("fail_gate")
    return shapes


def mine_corpus(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Count shapes over corpus records; unknown outcomes stay unknown."""
    shape_counts = {shape: 0 for shape in SHAPES}
    by_archetype: dict[str, dict[str, int]] = {}
    per_graph: list[dict[str, Any]] = []
    sources: dict[str, int] = {}
    n = 0
    for record in records:
        if not isinstance(record, Mapping):
            continue
        n += 1
        shapes = classify_graph(record)
        arch = archetype_of(record)
        source_key = str(record.get("source", "unknown"))
        sources[source_key] = sources.get(source_key, 0) + 1
        row = by_archetype.setdefault(arch, {shape: 0 for shape in SHAPES})
        row["total"] = row.get("total", 0) + 1
        for shape in shapes:
            shape_counts[shape] += 1
            row[shape] += 1
        per_graph.append(
            {
                "graph_id": record.get("graph_id", record.get("correlation_id")),
                "archetype": arch,
                "source": str(record.get("source", "unknown")),
                "shapes": shapes,
                "outcome_known": bool(record.get("outcome_known", True)),
            }
        )
    return {
        "total_graphs": n,
        "shapes": shape_counts,
        "by_archetype": by_archetype,
        "per_graph": per_graph,
        "sources": sources,
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    """Markdown phase-artifact report of a :func:`mine_corpus` report."""
    lines = [
        "# Archetype mining report",
        "",
        f"Graphs mined: **{report.get('total_graphs', 0)}**",
        "",
        "## Shape counts",
        "",
        "| shape | graphs |",
        "|---|---|",
    ]
    shapes = report.get("shapes", {}) if isinstance(report.get("shapes"), Mapping) else {}
    for shape in SHAPES:
        lines.append(f"| {shape} | {shapes.get(shape, 0)} |")
    lines += ["", "## By archetype (shape counts)", "", "| archetype | total | " + " | ".join(SHAPES) + " |", "|---|---|---|---|---|"]
    by_arch = report.get("by_archetype", {}) if isinstance(report.get("by_archetype"), Mapping) else {}
    for arch in sorted(by_arch):
        row = by_arch[arch]
        lines.append(
            f"| {arch} | {row.get('total', 0)} | " + " | ".join(str(row.get(shape, 0)) for shape in SHAPES) + " |"
        )
    lines += ["", "## Sources", ""]
    sources = report.get("sources", {}) if isinstance(report.get("sources"), Mapping) else {}
    for source in sorted(sources):
        lines.append(f"- {source}: {sources[source]}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Local corpus collection (fail-open everywhere)
# ---------------------------------------------------------------------------


def _phase_records(root: Path) -> list[dict[str, Any]]:
    """One record per ``.planning/phases/*/PLAN.md`` (outcome unknown)."""
    records: list[dict[str, Any]] = []
    phases = root / ".planning" / "phases"
    if not phases.is_dir():
        return records
    for phase_dir in sorted(phases.iterdir()):
        if not phase_dir.is_dir() or not (phase_dir / "PLAN.md").exists():
            continue
        records.append(
            {
                "graph_id": f"phase:{phase_dir.name}",
                "archetype": phase_dir.name.split("-", 1)[-1] if "-" in phase_dir.name else phase_dir.name,
                "source": "planning-phase",
                "outcome_known": False,
            }
        )
    return records


def _plan_records(root: Path) -> list[dict[str, Any]]:
    """``.swarm/plans/*.json``: tasks -> nodes, depends_on -> edges."""
    records: list[dict[str, Any]] = []
    plans = root / ".swarm" / "plans"
    if not plans.is_dir():
        return records
    for path in sorted(plans.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, Mapping) or not isinstance(doc.get("tasks"), list):
            continue
        tasks = [t for t in doc["tasks"] if isinstance(t, Mapping)]
        nodes = [
            {"id": str(t.get("task_id", f"t{i}")), "state": str(t.get("state", "")).lower(), "capability": t.get("capability")}
            for i, t in enumerate(tasks)
        ]
        edges: list[dict[str, str]] = []
        for node, task in zip(nodes, tasks):
            depends = task.get("depends_on")
            if isinstance(depends, list):
                for dep in depends:
                    if isinstance(dep, str):
                        edges.append({"from": str(node["id"]), "to": dep})
        records.append(
            {
                "graph_id": doc.get("correlation_id", path.stem),
                "nodes": nodes,
                "edges": edges,
                "source": "swarm-plan",
                "outcome_known": False,
            }
        )
    return records


def _corpus_records() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Cross-project corpus (SB-7) records + availability note. Fail-open."""
    try:
        import importlib

        module = importlib.import_module("swarm.cross_project_corpus")
        result = module.fetch_corpus()
    except Exception:  # noqa: BLE001 - corpus is optional; local sources stand alone
        return [], {"available": False, "reason": "cross_project_corpus unavailable"}
    if not isinstance(result, Mapping) or not result.get("available"):
        return [], {"available": False, "reason": "SB-7 corpus not advertised (fetch_corpus fail-open)"}
    records: list[dict[str, Any]] = []
    samples = result.get("samples", {})
    if isinstance(samples, Mapping):
        for arch, items in samples.items():
            if isinstance(items, list):
                for item in items:
                    record: dict[str, Any] = {"archetype": str(arch), "source": "cross-project-corpus"}
                    if isinstance(item, Mapping):
                        record.update({k: item[k] for k in ("seconds", "project", "ts") if k in item})
                    records.append(record)
    return records, {"available": True, "samples": len(records)}


def _bench_note(root: Path, bench_path: Path | None) -> dict[str, Any]:
    """SP-6 bench report (optional): consumed if a file exists, else noted."""
    candidates = [bench_path] if bench_path else sorted(root.glob(".swarm/*bench*.json"))
    for path in candidates:
        if path and path.exists():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {"available": False, "reason": f"bench file {path} unreadable"}
            return {"available": True, "path": str(path), "document": doc}
    return {"available": False, "reason": "no SP-6 bench report found (swarm/store_bench.py not landed yet)"}


def collect_local_corpus(
    root: Path, *, corpus_file: Path | None = None, bench_path: Path | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """All corpus records + a provenance note (what was/wasn't available)."""
    records: list[dict[str, Any]] = []
    if corpus_file:
        try:
            doc = json.loads(corpus_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, list):
            records.extend(dict(r) for r in doc if isinstance(r, Mapping))
        elif isinstance(doc, Mapping):
            records.append(dict(doc))
    records.extend(_phase_records(root))
    records.extend(_plan_records(root))
    corpus_records, corpus_note = _corpus_records()
    records.extend(corpus_records)
    note = {"corpus": corpus_note, "bench": _bench_note(root, bench_path)}
    return records, note


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m swarm.archetype", description="Archetype mining + anti-pattern gates")
    sub = parser.add_subparsers(dest="command", required=True)
    gate_parser = sub.add_parser("gate", help="run the anti-pattern gate on one graph JSON")
    gate_parser.add_argument("graph", help="path to a graph JSON file")
    mine_parser = sub.add_parser("mine", help="mine the corpus and write archetype.json + markdown report")
    mine_parser.add_argument("--root", default=".", help="repo root (default: cwd)")
    mine_parser.add_argument("--out", default=None, help="output dir (default: <root>/.swarm/archetype)")
    mine_parser.add_argument("--corpus", default=None, help="extra corpus JSON (list of graph records)")
    mine_parser.add_argument("--bench", default=None, help="SP-6 bench report JSON")
    args = parser.parse_args(argv)
    if args.command == "gate":
        try:
            graph = _load_json(Path(args.graph))
        except (OSError, ValueError) as exc:
            print(json.dumps({"gate": "archetype-anti-pattern", "pass": False, "error": f"cannot read graph: {exc}"}))
            return 2
        verdict = check_gate(graph)
        print(json.dumps(verdict, indent=2))
        return 0 if verdict["pass"] else 1
    # mine
    root = Path(args.root)
    out_dir = Path(args.out) if args.out else root / ".swarm" / "archetype"
    records, note = collect_local_corpus(
        root,
        corpus_file=Path(args.corpus) if args.corpus else None,
        bench_path=Path(args.bench) if args.bench else None,
    )
    report = mine_corpus(records)
    report["provenance"] = note
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "archetype.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out_dir / "archetype-report.md").write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({"total_graphs": report["total_graphs"], "shapes": report["shapes"], "out": str(out_dir)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
