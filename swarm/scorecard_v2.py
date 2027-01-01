"""E18: scorecard v2 — the programme-evidence scorecard, publication,
and graph-generated closeout (SWU-9 / SPE-46161, SPE-46162, SPE-46166).

v1 (``swarm/scorecard.py``, SW-10) computes five per-project metrics
from workspace evidence. v2 is the *programme* scorecard the E18 spec
names — five different metrics, every one traceable to a run record,
and every unmeasured one reported as unmeasured (the v1 honesty rule,
carried over: a metric with no evidence says so; a zero is only ever
a measured zero):

- ``decomposition``: mean nodes per scheduled wave across the plan
  records in evidence (``.swarm/plans/<corr>.json`` task lists, layered
  by ``depends_on`` / ``dag_depth``) — how finely the programme's work
  was decomposed into parallel waves. Measured from plan records only.
- ``parallelism_efficiency``: per correlation, the sum of per-task
  transition spans divided by (correlation span x task count) — the
  span-utilisation of the run: 1.0 when every task's span covers the
  whole correlation span (fully overlapped), ~1/n when fully serial.
  Reported as the median across correlations with >= 2 spanned tasks.
- ``preflight_catch_rate``: E13 workbook-first pre-flight decisions in
  the runlog — ``workbook.dispatch.refused`` catches over all pre-flight
  records (``workbook.ticket.issued`` + ``workbook.tools.released`` +
  ``workbook.dispatch.refused``), plus the dispatch tickets persisted
  on task records. Depends on E13 (landed, PR #179).
- ``routing_accuracy``: **not-yet-instrumented** — by spec. Its source
  (SWU-5 confidence-routed selection) is not in this programme's set
  (enhancements section 4), so no routing instrumentation exists in run
  records. v2 ships this metric reported as not-yet-instrumented
  rather than fabricated.
- ``pack_usefulness``: **blocked-by-E8** — the metric scores the
  usefulness of E8's Nexus-routed recall packs (per-source provenance
  in assignment packs). E8 has not landed, so no Nexus-provenance pack
  records exist in evidence to score; the metric is reported
  unavailable with the blocker recorded, never estimated.

Publication (SPE-46162): :func:`publish_scorecard` writes the v2
document as the programme record — ``scorecard-v2.json`` plus a
rendered ``scorecard-v2.md`` — and returns the SHA-256 digest of the
canonical JSON, so anything citing the published scorecard cites a
hash of exactly what was published.

Closeout (SPE-46166): :func:`generate_closeout` builds the closeout
report from a compiled graph record (``swarm.graph_compiler``) + a v2
scorecard document: graph shape (nodes, waves, digest), the metric
table, an honesty section listing every non-measured metric with its
status and reason, and the F5 train-format closeout hash per project
(``swarm.scorecard.closeout_hash``). :func:`write_closeout` writes
``closeout.json`` + ``closeout.md`` and returns their digest.

Read-only against evidence workspaces, like v1: no writes to evidence,
no new runlog types, no instrumentation invented after the fact.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .scorecard import closeout_hash, read_workspace
from .continuum import kernel

__all__ = [
    "METRICS_V2",
    "STATUS_BLOCKED_BY_E8",
    "STATUS_MEASURED",
    "STATUS_NO_EVIDENCE",
    "STATUS_NOT_INSTRUMENTED",
    "compute_scorecard_v2",
    "generate_closeout",
    "publish_scorecard",
    "render_closeout_markdown",
    "render_scorecard_markdown",
    "write_closeout",
]

#: The five v2 metrics, in spec order.
METRICS_V2: tuple[str, ...] = (
    "decomposition",
    "parallelism_efficiency",
    "preflight_catch_rate",
    "routing_accuracy",
    "pack_usefulness",
)

STATUS_MEASURED = "measured"
STATUS_NO_EVIDENCE = "no-evidence"
STATUS_NOT_INSTRUMENTED = "not-yet-instrumented"
STATUS_BLOCKED_BY_E8 = "blocked-by-E8"

#: E13 pre-flight record types on the closed runlog vocabulary
#: (substrate_tee.TYPE_KINDS maps them onto existing kinds).
_PREFLIGHT_TYPES = (
    "workbook.ticket.issued",
    "workbook.tools.released",
    "workbook.dispatch.refused",
)

_ROUTING_REASON = (
    "routing accuracy is not instrumented: its source (SWU-5 confidence-routed "
    "selection) is not in this programme's set (enhancements section 4), so no routing "
    "decisions are recorded in run records to score against outcomes"
)

_PACK_REASON = (
    "pack usefulness scores E8's Nexus-routed recall packs (per-source provenance "
    "in assignment packs); E8 (SPE-46136) has not landed, so no Nexus-provenance "
    "pack records exist in evidence to score"
)


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _notes(task: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = task.get("notes")
    if raw is None:
        raw = task.get("notes_json")
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, Mapping):
            return parsed
    return {}


# ---------------------------------------------------------------- evidence


def _read_plans_full(root: Path) -> list[dict[str, Any]]:
    """Plan records with their task lists (correlation, tasks)."""
    plans: list[dict[str, Any]] = []
    plans_dir = root / ".swarm" / "plans"
    if not plans_dir.is_dir():
        return plans

    def read_plan(path: Path) -> None:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(doc, Mapping):
            return
        tasks = doc.get("tasks")
        plans.append(
            {
                "correlation_id": doc.get("correlation_id"),
                "tasks": [t for t in tasks if isinstance(t, Mapping)] if isinstance(tasks, list) else [],
            }
        )

    kernel.each(read_plan, sorted(plans_dir.glob("*.json")))
    return plans


def _wave_widths(tasks: list[Mapping[str, Any]]) -> list[int]:
    """Layer a plan's tasks into scheduled waves; return wave widths.

    Uses ``dag_depth`` when every task carries one, else Kahn layering
    over ``depends_on`` (deps outside the plan are ignored, matching
    the plan record's own view). A dependency cycle leaves the
    unplaced remainder as one final wave — the width is still honest
    about the record as written.
    """
    if not tasks:
        return []
    depths = [_num(t.get("dag_depth")) for t in tasks]
    if all(d is not None for d in depths):
        by_depth = Counter(depths)
        return [by_depth[d] for d in sorted(d for d in by_depth if d is not None)]
    ids = [str(t.get("id") or t.get("task_id") or i) for i, t in enumerate(tasks)]
    known = set(ids)

    def known_deps(tid: str, task: Mapping[str, Any]) -> set[str]:
        raw = task.get("depends_on") or []
        return {str(d) for d in raw if str(d) in known and str(d) != tid} if isinstance(raw, list) else set()

    deps = {tid: known_deps(tid, task) for tid, task in zip(ids, tasks)}
    placed: set[str] = set()
    remaining = set(ids)

    def next_wave() -> tuple[int]:
        ready = {tid for tid in remaining if deps[tid] <= placed}
        if not ready:  # a dependency cycle: the rest forms one final wave
            stuck = len(remaining)
            remaining.clear()
            return (stuck,)
        placed.update(ready)
        remaining.difference_update(ready)
        return (len(ready),)

    return list(kernel.emit_while(lambda: remaining, next_wave))


def _read_preflight_events(root: Path) -> dict[str, int]:
    """Count E13 pre-flight records in the workspace runlog(s)."""
    counts = {t: 0 for t in _PREFLIGHT_TYPES}
    swarm_dir = root / ".swarm"
    if not swarm_dir.is_dir():
        return counts
    candidates = [swarm_dir / "events.jsonl"] + sorted(swarm_dir.glob("events-*.jsonl.gz"))

    hits: Counter[str] = Counter()

    def count_file(path: Path) -> None:
        try:
            if path.suffix == ".gz":
                stream = gzip.open(path, "rt", encoding="utf-8", errors="replace")
            else:
                stream = path.open(encoding="utf-8", errors="replace")
        except OSError:
            return
        with stream:
            hits.update(event_type for line in stream for event_type in _PREFLIGHT_TYPES if event_type in line)

    kernel.each(count_file, candidates)
    return {event_type: hits[event_type] for event_type in counts}


def _read_task_spans(root: Path) -> dict[str, dict[str, Any]]:
    """correlation -> {span, task_spans} from the transitions table."""
    out: dict[str, dict[str, Any]] = {}
    db = root / ".swarm" / "tasks.db"
    if not db.is_file():
        return out
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return out
    try:
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "tasks" not in tables or "transitions" not in tables:
            return out
        task_corr = {
            str(r["task_id"]): str(r["correlation_id"])
            for r in conn.execute("SELECT task_id, correlation_id FROM tasks")
        }
        per_task: dict[str, list[float]] = {}

        def collect_task_ts(r: Any) -> None:
            ts = _num(r["ts"])
            if ts is not None:
                per_task.setdefault(str(r["task_id"]), []).append(ts)

        kernel.each(collect_task_ts, conn.execute("SELECT task_id, ts FROM transitions"))

        def add_task_span(tid: str, ts_list: list[float]) -> None:
            if len(ts_list) < 2:
                return
            corr = task_corr.get(tid)
            if not corr:
                return
            bucket = out.setdefault(corr, {"task_spans": [], "span": 0.0})
            bucket["task_spans"].append(max(ts_list) - min(ts_list))

        kernel.each_star(add_task_span, per_task.items())
        # The correlation span is the envelope of all its tasks'
        # transition timestamps.
        per_corr: dict[str, list[float]] = {}

        def collect_corr_ts(r: Any) -> None:
            ts = _num(r["ts"])
            corr = task_corr.get(str(r["task_id"]))
            if ts is not None and corr:
                per_corr.setdefault(corr, []).append(ts)

        kernel.each(collect_corr_ts, conn.execute("SELECT task_id, ts FROM transitions"))

        def set_envelope(corr: str, ts_list: list[float]) -> None:
            if corr in out and len(ts_list) >= 2:
                out[corr]["span"] = max(ts_list) - min(ts_list)

        kernel.each_star(set_envelope, per_corr.items())
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


def read_workspace_v2(project: str, root: str | Path) -> dict[str, Any]:
    """v1 evidence plus the v2-only evidence (plans, pre-flight, spans)."""
    base = Path(root)
    ev = read_workspace(project, base)
    ev["plans_full"] = _read_plans_full(base)
    ev["preflight_events"] = _read_preflight_events(base)
    ev["task_spans"] = _read_task_spans(base)
    ev["tickets"] = [
        _notes(t).get("dispatch_ticket")
        for t in ev["tasks"]
        if isinstance(_notes(t).get("dispatch_ticket"), Mapping)
    ]
    return ev


# ----------------------------------------------------------------- metrics


def _metric_decomposition(ev: Mapping[str, Any]) -> dict[str, Any]:
    measured = [
        (len(plan["tasks"]), plan_widths)
        for plan in ev["plans_full"]
        if (plan_widths := _wave_widths(plan["tasks"]))
    ]
    plans = len(measured)
    nodes = sum(count for count, _ in measured)
    widths = [width for _, plan_widths in measured for width in plan_widths]
    if not widths:
        return {
            "value": None,
            "n": 0,
            "status": STATUS_NO_EVIDENCE,
            "reason": "no plan records with task lists in evidence",
        }
    return {
        "value": round(sum(widths) / len(widths), 4),
        "n": len(widths),
        "status": STATUS_MEASURED,
        "kind": "mean_nodes_per_wave",
        "plans": plans,
        "nodes": nodes,
        "waves": len(widths),
        "max_wave_width": max(widths),
    }


def _metric_parallelism(ev: Mapping[str, Any]) -> dict[str, Any]:
    ratios: list[float] = [
        sum(spans) / (span * len(spans))
        for bucket in ev["task_spans"].values()
        for spans in ([s for s in bucket["task_spans"] if s > 0],)
        for span in (bucket["span"],)
        if len(spans) >= 2 and span and span > 0
    ]
    if not ratios:
        return {
            "value": None,
            "n": 0,
            "status": STATUS_NO_EVIDENCE,
            "reason": "no correlation with >= 2 spanned tasks in evidence",
        }
    return {
        "value": round(_median(ratios), 4),
        "n": len(ratios),
        "status": STATUS_MEASURED,
        "kind": "median_span_utilisation",
    }


def _metric_preflight(ev: Mapping[str, Any]) -> dict[str, Any]:
    counts = ev["preflight_events"]
    issued = counts["workbook.ticket.issued"]
    released = counts["workbook.tools.released"]
    refused = counts["workbook.dispatch.refused"]
    decisions = issued + released + refused
    if decisions == 0:
        return {
            "value": None,
            "n": 0,
            "status": STATUS_NO_EVIDENCE,
            "reason": "no E13 pre-flight records (ticket issued / tools released / dispatch refused) in evidence",
            "tickets_in_store": len(ev["tickets"]),
        }
    return {
        "value": round(refused / decisions, 4),
        "n": decisions,
        "status": STATUS_MEASURED,
        "kind": "refusals_per_preflight_decision",
        "issued": issued,
        "released": released,
        "refused": refused,
        "tickets_in_store": len(ev["tickets"]),
    }


def _metric_routing() -> dict[str, Any]:
    return {
        "value": None,
        "n": 0,
        "status": STATUS_NOT_INSTRUMENTED,
        "reason": _ROUTING_REASON,
    }


def _metric_pack_usefulness() -> dict[str, Any]:
    return {
        "value": None,
        "n": 0,
        "status": STATUS_BLOCKED_BY_E8,
        "reason": _PACK_REASON,
        "blocked_by": "E8",
    }


def compute_scorecard_v2(
    workspaces: Iterable[tuple[str, str | Path]],
    *,
    milestone: str,
    generated_at: str,
) -> dict[str, Any]:
    """Compute the v2 scorecard document for one milestone from the
    given (project, workspace root) evidence sources."""

    def project_entry(project: str, root: str | Path) -> dict[str, Any]:
        ev = read_workspace_v2(project, root)
        correlations = {str(t.get("correlation_id")) for t in ev["tasks"]}
        return {
            "project": project,
            "evidence": {
                "tasks": len(ev["tasks"]),
                "correlations": len(correlations),
                "verdicts": len(ev["verdicts"]),
                "plan_cost_records": len(ev["predictions"]),
                "plans_with_tasks": sum(1 for p in ev["plans_full"] if p["tasks"]),
                "preflight_events": ev["preflight_events"],
                "tickets_in_store": len(ev["tickets"]),
                "sources": ev["sources"],
            },
            "metrics": {
                "decomposition": _metric_decomposition(ev),
                "parallelism_efficiency": _metric_parallelism(ev),
                "preflight_catch_rate": _metric_preflight(ev),
                "routing_accuracy": _metric_routing(),
                "pack_usefulness": _metric_pack_usefulness(),
            },
        }

    projects = [project_entry(project, root) for project, root in workspaces]
    return {
        "version": 2,
        "milestone": milestone,
        "generated_at": generated_at,
        "projects": projects,
    }


# ------------------------------------------------------------- publication


def _canonical_digest(document: Mapping[str, Any]) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _metric_line(name: str, metric: Mapping[str, Any]) -> str:
    status = metric.get("status", STATUS_MEASURED)
    if metric.get("value") is None:
        return f"| {name} | — | {status} | {metric.get('n', 0)} | {metric.get('reason', '')} |"
    return f"| {name} | {metric['value']} | {status} | {metric.get('n', 0)} | {metric.get('kind', '')} |"


def _metric_table(row: Mapping[str, Any]) -> tuple[str, ...]:
    """One project's metric table, closed by a blank line."""
    return (
        "| metric | value | status | n | detail |",
        "|---|---|---|---|---|",
        *(_metric_line(name, row["metrics"][name]) for name in METRICS_V2),
        "",
    )


def render_scorecard_markdown(document: Mapping[str, Any]) -> str:
    """Render the published v2 scorecard as a Markdown programme record."""
    lines = [
        f"# Scorecard v2 — {document.get('milestone') or 'unspecified milestone'}",
        "",
        f"Generated: {document.get('generated_at', '')}",
        "",
    ]
    lines.extend(
        line
        for row in document.get("projects", [])
        for line in (f"## {row['project']}", "", *_metric_table(row))
    )
    return "\n".join(lines) + "\n"


def publish_scorecard(document: Mapping[str, Any], out_dir: str | Path) -> dict[str, Any]:
    """Publish the v2 scorecard as the programme record (SPE-46162):
    ``scorecard-v2.json`` + ``scorecard-v2.md`` under ``out_dir``.
    Returns the written paths and the canonical-JSON digest."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "scorecard-v2.json"
    md_path = out / "scorecard-v2.md"
    json_path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_scorecard_markdown(document), encoding="utf-8")
    return {
        "json_path": str(json_path),
        "markdown_path": str(md_path),
        "digest": _canonical_digest(document),
    }


# ---------------------------------------------------------------- closeout


def generate_closeout(
    *,
    programme: str,
    milestone: str,
    graph: Mapping[str, Any],
    scorecard: Mapping[str, Any],
    tree_hash: str,
    ci_verdict_hash: str,
    generated_at: str,
) -> dict[str, Any]:
    """Generate the closeout report from a compiled graph record +
    a v2 scorecard document (SPE-46166). Every number in the report
    comes from one of those two inputs; every non-measured metric is
    carried into the honesty section with its status and reason."""
    waves = graph.get("waves") or []
    honesty: list[dict[str, Any]] = []

    def review(row: Any) -> dict[str, Any]:
        metrics = row.get("metrics", {})
        honesty.extend(
            {
                "project": row["project"],
                "metric": name,
                "status": metric.get("status", STATUS_NO_EVIDENCE),
                "reason": metric.get("reason", ""),
            }
            for name in METRICS_V2
            if (metric := metrics.get(name, {})).get("status") != STATUS_MEASURED
        )
        return {
            "project": row["project"],
            "closeout_hash": closeout_hash(row["project"], milestone, tree_hash, ci_verdict_hash),
            "metrics": metrics,
        }

    projects = [review(row) for row in scorecard.get("projects", [])]
    return {
        "programme": programme,
        "milestone": milestone,
        "generated_at": generated_at,
        "graph": {
            "graph_id": graph.get("graph_id"),
            "origin": graph.get("origin"),
            "digest": graph.get("digest"),
            "nodes": len(graph.get("nodes") or []),
            "waves": len(waves),
            "wave_widths": [len(w) for w in waves],
        },
        "tree_hash": tree_hash,
        "ci_verdict_hash": ci_verdict_hash,
        "projects": projects,
        "honesty": honesty,
    }


def render_closeout_markdown(closeout: Mapping[str, Any]) -> str:
    """Render the generated closeout report as Markdown."""
    graph = closeout["graph"]
    lines = [
        f"# Closeout — {closeout['programme']}",
        "",
        f"Milestone: {closeout['milestone']}",
        f"Generated: {closeout['generated_at']}",
        "",
        "## Graph",
        "",
        f"- graph_id: {graph['graph_id']}",
        f"- origin: {graph['origin']}",
        f"- digest: {graph['digest']}",
        f"- nodes: {graph['nodes']}",
        f"- waves: {graph['waves']} (widths: {', '.join(str(w) for w in graph['wave_widths'])})",
        "",
        f"Tree hash: {closeout['tree_hash']}",
        f"CI verdict hash: {closeout['ci_verdict_hash']}",
        "",
    ]
    lines.extend(
        line
        for row in closeout["projects"]
        for line in (f"## {row['project']}", "", f"Closeout hash: {row['closeout_hash']}", "", *_metric_table(row))
    )
    lines += ["## Honesty — metrics not measured", ""]
    if closeout["honesty"]:
        lines.extend(
            f"- {entry['project']} / {entry['metric']}: {entry['status']} — {entry['reason']}"
            for entry in closeout["honesty"]
        )
    else:
        lines.append("- (none — every metric measured)")
    lines.append("")
    return "\n".join(lines) + "\n"


def write_closeout(closeout: Mapping[str, Any], out_dir: str | Path) -> dict[str, Any]:
    """Write the closeout report (``closeout.json`` + ``closeout.md``)
    under ``out_dir``; returns the written paths and the digest."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "closeout.json"
    md_path = out / "closeout.md"
    json_path.write_text(json.dumps(closeout, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_closeout_markdown(closeout), encoding="utf-8")
    return {
        "json_path": str(json_path),
        "markdown_path": str(md_path),
        "digest": _canonical_digest(closeout),
    }
