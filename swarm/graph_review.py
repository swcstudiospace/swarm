"""Graph REVIEW protocol (SP-10 workbench): threshold, record, check.

A graph above the review threshold needs a **recorded review** before it
passes the ``check`` gate. The review record is a *loop citizen*: it moves
through ``REVIEW_REQUESTED → REVIEW_RECORDED`` and is persisted as JSON
(default ``.swarm/graph_reviews.json``), so the loop can cite it like any
other state — not a side file a human must remember to check.

Threshold (HITL q2, BASELINE): **≥100 nodes** or **cross-project blast**
(``cross_project: true`` on the graph, or nodes naming >1 project).

Policy, stated once here and enforced by :func:`check_graph`:

- Below threshold: **no review required** — ``check`` passes with no
  record, and :func:`record_review` *refuses* (recording a review for a
  graph that never needed one would let a stale record satisfy a future
  threshold-crossing graph).
- At/above threshold: ``check`` fails (exit 1) until a ``REVIEW_RECORDED``
  record exists for that ``graph_id``; a ``REVIEW_REQUESTED`` record alone
  does not satisfy it.

Stdlib-only, no intra-package imports (standalone in CI, importlib-safe in
tests). The anti-pattern detectors are small mirrors of
``swarm/archetype.py``'s (kept import-free for the same reason); the test
suite asserts the mirrors agree on shared fixtures.

CLI::

    python -m swarm.graph_review check <graph.json> [--reviews FILE]
    python -m swarm.graph_review request <graph.json> [--reviews FILE]
    python -m swarm.graph_review record <graph.json> --reviewer NAME \
        --verdict approve|reject [--reviews FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping

REVIEW_NODE_THRESHOLD = 100  # HITL q2: 100 nodes / cross-project blast
DEFAULT_REVIEWS_PATH = Path(".swarm") / "graph_reviews.json"

REVIEW_REQUESTED = "REVIEW_REQUESTED"
REVIEW_RECORDED = "REVIEW_RECORDED"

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
BOUND_FIELDS = ("max_attempts", "max_iterations", "max_loops", "bound", "limit", "counter", "retry_cap", "rework_cap")
ATTRIBUTION_FIELDS = ("attribution", "owner", "waiting_on", "attributed_to", "project", "kind")


# ---------------------------------------------------------------------------
# Graph parsing (mirror of swarm/archetype.normalize_graph — keep in sync)
# ---------------------------------------------------------------------------


def normalize_graph(raw: Any) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    nodes: list[dict[str, Any]] = []
    edges: list[tuple[str, str]] = []
    if isinstance(raw, Mapping):
        raw_nodes, raw_edges = raw.get("nodes", []), raw.get("edges", [])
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


def _is_bounded(node: Mapping[str, Any]) -> bool:
    if node.get("bounded") is True:
        return True
    return any(
        isinstance(node.get(key), (int, float)) and not isinstance(node.get(key), bool) and node.get(key) > 0  # type: ignore[operator]
        for key in BOUND_FIELDS
    )


def _decorated_waiting(node: Mapping[str, Any]) -> bool:
    reason = node.get("reason")
    if not (isinstance(reason, str) and reason.strip()):
        return False
    return any(isinstance(node.get(key), str) and str(node.get(key)).strip() for key in ATTRIBUTION_FIELDS)


def find_cycles(nodes: list[dict[str, Any]], edges: list[tuple[str, str]]) -> list[list[str]]:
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


def check_anti_patterns(graph: Any) -> list[dict[str, Any]]:
    """Both anti-pattern detectors (mirror of swarm/archetype — keep in sync)."""
    nodes, edges = normalize_graph(graph)
    by_id = {n["id"]: n for n in nodes}
    violations: list[dict[str, Any]] = []
    for cycle in find_cycles(nodes, edges):
        if any(_is_bounded(by_id[node_id]) for node_id in cycle):
            continue
        violations.append({"kind": "unbounded-loop-back", "nodes": cycle})
    for node in nodes:
        rework = node.get("rework_loops")
        if isinstance(rework, (int, float)) and not isinstance(rework, bool) and rework > 0 and not _is_bounded(node):
            violations.append({"kind": "unbounded-loop-back", "nodes": [node["id"]]})
        state = node.get("state")
        if isinstance(state, str) and state.strip().lower() in WAITING_STATES and not _decorated_waiting(node):
            violations.append({"kind": "undecorated-waiting", "nodes": [node["id"]]})
    return violations


# ---------------------------------------------------------------------------
# Review threshold + lifecycle (the protocol)
# ---------------------------------------------------------------------------


def graph_id_of(graph: Any) -> str:
    if isinstance(graph, Mapping):
        explicit = graph.get("graph_id")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        digest = hashlib.sha256(json.dumps(graph, sort_keys=True, default=str).encode()).hexdigest()[:12]
        return f"graph:{digest}"
    digest = hashlib.sha256(json.dumps(graph, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return f"graph:{digest}"


def needs_review(graph: Any) -> tuple[bool, str | None]:
    """``(required, threshold_reason)`` — node count or cross-project blast."""
    nodes, _edges = normalize_graph(graph)
    if len(nodes) >= REVIEW_NODE_THRESHOLD:
        return True, f"node-count>={REVIEW_NODE_THRESHOLD} ({len(nodes)} nodes)"
    if isinstance(graph, Mapping) and graph.get("cross_project") is True:
        return True, "cross-project blast (cross_project=true)"
    projects = {
        str(node.get("project")).strip()
        for node in nodes
        if isinstance(node.get("project"), str) and str(node.get("project")).strip()
    }
    if len(projects) > 1:
        return True, f"cross-project blast ({len(projects)} projects)"
    return False, None


def load_reviews(path: Path) -> list[dict[str, Any]]:
    """Persisted review records; a missing/unreadable file means none yet."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(doc, dict) and isinstance(doc.get("reviews"), list):
        return [r for r in doc["reviews"] if isinstance(r, dict)]
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)]
    return []


def save_reviews(path: Path, reviews: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"reviews": reviews}, indent=2), encoding="utf-8")


def _find(reviews: list[dict[str, Any]], review_id: str) -> dict[str, Any] | None:
    for record in reviews:
        if record.get("id") == review_id:
            return record
    return None


def request_review(graph: Any, reviews_path: Path = DEFAULT_REVIEWS_PATH) -> dict[str, Any]:
    """REVIEW_REQUESTED: persist the request for an at-threshold graph.

    Below threshold this is a no-op record-free answer — never write a
    request for a graph that does not need review.
    """
    required, reason = needs_review(graph)
    graph_id = graph_id_of(graph)
    if not required:
        return {"graph_id": graph_id, "state": None, "review_required": False, "reason": None}
    review_id = f"review:{graph_id}"
    reviews = load_reviews(reviews_path)
    existing = _find(reviews, review_id)
    if existing is not None:
        return existing
    record = {
        "id": review_id,
        "graph_id": graph_id,
        "state": REVIEW_REQUESTED,
        "threshold_reason": reason,
        "reviewer": None,
        "verdict": None,
        "created_at": time.time(),
    }
    reviews.append(record)
    save_reviews(reviews_path, reviews)
    return record


def record_review(
    graph: Any,
    *,
    reviewer: str,
    verdict: str,
    reviews_path: Path = DEFAULT_REVIEWS_PATH,
) -> dict[str, Any]:
    """REVIEW_RECORDED: transition a REQUESTED record to RECORDED.

    Refuses (``{"error": ...}``) below threshold — a review is not
    required there, and recording one must not mint a satisfying record.
    Idempotent: a RECORDED record for the same graph is returned as-is.
    """
    required, reason = needs_review(graph)
    graph_id = graph_id_of(graph)
    if not required:
        return {"error": "review not required below threshold; refusing to record", "graph_id": graph_id}
    if not reviewer.strip():
        return {"error": "reviewer must be non-empty", "graph_id": graph_id}
    if verdict.strip().lower() not in ("approve", "approved", "reject", "rejected"):
        return {"error": "verdict must be approve|reject", "graph_id": graph_id}
    reviews = load_reviews(reviews_path)
    review_id = f"review:{graph_id}"
    existing = _find(reviews, review_id)
    if existing is not None and existing.get("state") == REVIEW_RECORDED:
        return existing
    record = existing or {
        "id": review_id,
        "graph_id": graph_id,
        "state": REVIEW_REQUESTED,
        "threshold_reason": reason,
        "reviewer": None,
        "verdict": None,
        "created_at": time.time(),
    }
    record["state"] = REVIEW_RECORDED
    record["threshold_reason"] = reason
    record["reviewer"] = reviewer.strip()
    record["verdict"] = verdict.strip().lower()
    if existing is None:
        reviews.append(record)
    save_reviews(reviews_path, reviews)
    return record


def check_graph(graph: Any, reviews_path: Path = DEFAULT_REVIEWS_PATH) -> dict[str, Any]:
    """Gate verdict: anti-patterns + review policy in one dict."""
    required, reason = needs_review(graph)
    graph_id = graph_id_of(graph)
    violations = check_anti_patterns(graph)
    recorded = False
    if required:
        for record in load_reviews(reviews_path):
            if record.get("graph_id") == graph_id and record.get("state") == REVIEW_RECORDED:
                recorded = True
                break
    review_required = bool(required and not recorded)
    return {
        "gate": "graph-review",
        "graph_id": graph_id,
        "pass": not violations and not review_required,
        "review_required": review_required,
        "review_recorded": recorded,
        "threshold_reason": reason,
        "violations": violations,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_graph(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    # `--reviews` is accepted before or after the subcommand (CI ergonomics).
    reviews_value: str | None = None
    if "--reviews" in argv:
        i = argv.index("--reviews")
        if i + 1 >= len(argv):
            print(json.dumps({"gate": "graph-review", "pass": False, "error": "--reviews needs a path"}))
            return 2
        reviews_value = argv[i + 1]
        del argv[i : i + 2]
    parser = argparse.ArgumentParser(prog="python -m swarm.graph_review", description="Graph REVIEW protocol")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "request", "record"):
        sub_parser = sub.add_parser(name)
        sub_parser.add_argument("graph", help="path to a graph JSON file")
        if name == "record":
            sub_parser.add_argument("--reviewer", required=True)
            sub_parser.add_argument("--verdict", required=True, help="approve|reject")
    args = parser.parse_args(argv)
    reviews_path = Path(reviews_value) if reviews_value else DEFAULT_REVIEWS_PATH
    try:
        graph = _load_graph(args.graph)
    except (OSError, ValueError) as exc:
        print(json.dumps({"gate": "graph-review", "pass": False, "error": f"cannot read graph: {exc}"}))
        return 2
    if args.command == "check":
        verdict = check_graph(graph, reviews_path)
        print(json.dumps(verdict, indent=2))
        return 0 if verdict["pass"] else 1
    if args.command == "request":
        print(json.dumps(request_review(graph, reviews_path), indent=2))
        return 0
    result = record_review(graph, reviewer=args.reviewer, verdict=args.verdict, reviews_path=reviews_path)
    print(json.dumps(result, indent=2))
    return 1 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
