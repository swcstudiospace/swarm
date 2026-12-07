"""SW-10: the Graph Engineering scorecard — five metrics per project,
computed from the evidence each project's swarm workspace already
persists. No new instrumentation, no writes to evidence workspaces.

Metrics (each reported as ``{"value": ..., "n": ...}`` or
``{"value": None, "reason": ...}`` — a metric with no evidence says
so; a zero is only ever a measured zero):

- ``makespan_prediction_error``: median relative error between the
  X5 cost record's ``predicted_makespan_s`` (plans/<corr>.json) and
  the correlation's actual transition span.
- ``loop_back_rate``: DONE tasks with ``rework_loops >= 1`` / DONE
  tasks (SW-4 child loop-back events are counted in the evidence).
- ``first_pass_gate_rate``: first verdict per (task, gate), by ts,
  being ``pass`` / (task, gate) pairs.
- ``foreign_node_success_rate``: SW-5 result envelopes on the
  workspace's foreign dispatch surfaces: ``ok`` / terminal results.
- ``trace_completeness``: % of tasks with all five F4 layers present
  in persisted evidence, plus per-layer coverage. Layer sources per
  ``swarm.loop_trace.SOURCE_DOCS``: ultrathink = phase_state rows for
  the task's correlation; swarm = a transition record; workbook =
  task-notes ``workbook_steps``; realm = the persisted
  ``sandbox_binding`` (poll records themselves are return-only);
  pstack = host records — no persisted source exists in a swarm
  workspace, so the layer is absent there by construction and the
  coverage figure says so.

The closeout hash follows the F5 train format declared by Substrate's
SB-6: a record of (project, milestone, tree hash, CI verdict hash),
hashed as canonical JSON. The joint anchoring is Substrate's side;
Swarm produces its hash in the format (F5 citations only).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

__all__ = [
    "LAYERS",
    "closeout_hash",
    "compute_scorecard",
    "read_workspace",
]

#: The five F4 layers, mirroring swarm.loop_trace.LAYERS.
LAYERS: tuple[str, ...] = ("ultrathink", "swarm", "workbook", "realm", "pstack")


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _notes(task: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = task.get("notes")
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


def _read_store(root: Path) -> dict[str, Any]:
    """Read tasks/verdicts/transitions/phase_state read-only; absent
    pieces come back empty and are recorded in ``sources``."""
    out: dict[str, Any] = {
        "tasks": [],
        "verdicts": [],
        "transitions_by_task": {},
        "transition_span": {},
        "phase_correlations": set(),
        "sources": {"tasks_db": False, "verdicts": False, "transitions": False, "phase_state": False},
    }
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
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

        def rows(table: str) -> list[dict[str, Any]]:
            if table not in tables:
                return []
            try:
                return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]  # noqa: S608 - table from allowlist above
            except sqlite3.Error:
                return []

        out["tasks"] = rows("tasks")
        out["sources"]["tasks_db"] = bool(out["tasks"]) or "tasks" in tables
        out["verdicts"] = rows("verdicts")
        out["sources"]["verdicts"] = "verdicts" in tables
        transitions = rows("transitions")
        out["sources"]["transitions"] = "transitions" in tables
        by_task: dict[str, int] = {}
        spans: dict[str, list[float]] = {}
        task_corr = {str(t.get("task_id")): str(t.get("correlation_id")) for t in out["tasks"]}
        for tr in transitions:
            tid = str(tr.get("task_id"))
            by_task[tid] = by_task.get(tid, 0) + 1
            ts = _num(tr.get("ts"))
            corr = task_corr.get(tid)
            if ts is not None and corr:
                spans.setdefault(corr, []).append(ts)
        out["transitions_by_task"] = by_task
        out["transition_span"] = {
            corr: (max(ts_list) - min(ts_list)) for corr, ts_list in spans.items() if len(ts_list) >= 2
        }
        if "phase_state" in tables:
            out["sources"]["phase_state"] = True
            try:
                out["phase_correlations"] = {
                    str(r[0])
                    for r in conn.execute("SELECT DISTINCT correlation_id FROM phase_state")
                }
            except sqlite3.Error:
                out["phase_correlations"] = set()
    finally:
        conn.close()
    return out


def _read_plans(root: Path) -> dict[str, float]:
    """correlation -> predicted makespan (s) from X5 cost records."""
    predictions: dict[str, float] = {}
    plans_dir = root / ".swarm" / "plans"
    if not plans_dir.is_dir():
        return predictions
    for path in sorted(plans_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, Mapping):
            continue
        corr = doc.get("correlation_id")
        cost = doc.get("cost")
        if not isinstance(corr, str) or not isinstance(cost, Mapping):
            continue
        predicted = _num(cost.get("predicted_makespan_s"))
        if predicted is not None and predicted > 0:
            predictions[corr] = predicted
    return predictions


def _read_child_loopbacks(root: Path) -> int:
    """Count graph.child_loopback events in the workspace runlog(s)."""
    count = 0
    swarm_dir = root / ".swarm"
    if not swarm_dir.is_dir():
        return 0
    candidates = [swarm_dir / "events.jsonl"] + sorted(swarm_dir.glob("events-*.jsonl.gz"))
    for path in candidates:
        try:
            if path.suffix == ".gz":
                stream = gzip.open(path, "rt", encoding="utf-8", errors="replace")
            else:
                stream = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with stream:
            for line in stream:
                if "graph.child_loopback" in line:
                    count += 1
    return count


def _read_foreign_results(root: Path) -> list[bool]:
    """ok flags from SW-5 result envelopes under any foreign surface
    in the workspace (bounded walk of .swarm)."""
    results: list[bool] = []
    swarm_dir = root / ".swarm"
    if not swarm_dir.is_dir():
        return results
    for path in sorted(swarm_dir.rglob("*.result.json")):
        if "foreign" not in path.parts:
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, Mapping) and isinstance(doc.get("ok"), bool):
            results.append(bool(doc["ok"]))
    return results


def read_workspace(project: str, root: str | Path) -> dict[str, Any]:
    """Extract one project's evidence (read-only, fail-open per source)."""
    base = Path(root)
    store = _read_store(base)
    return {
        "project": project,
        "root": str(base),
        "tasks": store["tasks"],
        "verdicts": store["verdicts"],
        "transitions_by_task": store["transitions_by_task"],
        "transition_span": store["transition_span"],
        "phase_correlations": store["phase_correlations"],
        "predictions": _read_plans(base),
        "child_loopbacks": _read_child_loopbacks(base),
        "foreign_results": _read_foreign_results(base),
        "sources": store["sources"],
    }


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _metric_makespan(ev: Mapping[str, Any]) -> dict[str, Any]:
    errors: list[float] = []
    for corr, predicted in ev["predictions"].items():
        actual = ev["transition_span"].get(corr)
        if actual is None or actual <= 0:
            continue
        errors.append(abs(actual - predicted) / predicted)
    if not errors:
        return {"value": None, "n": 0, "reason": "no plan cost records paired with run spans in evidence"}
    return {"value": round(_median(errors), 4), "n": len(errors), "kind": "median_relative_error"}


def _metric_loop_back(ev: Mapping[str, Any]) -> dict[str, Any]:
    done = [t for t in ev["tasks"] if t.get("state") == "DONE"]
    if not done:
        return {"value": None, "n": 0, "reason": "no DONE tasks in evidence"}
    looped = sum(1 for t in done if (t.get("rework_loops") or 0) >= 1)
    return {
        "value": round(looped / len(done), 4),
        "n": len(done),
        "looped_tasks": looped,
        "child_loopback_events": ev["child_loopbacks"],
    }


def _metric_first_pass(ev: Mapping[str, Any]) -> dict[str, Any]:
    first: dict[tuple[str, str], tuple[float, str]] = {}
    for v in ev["verdicts"]:
        ts = _num(v.get("ts"))
        if ts is None:
            continue
        key = (str(v.get("task_id")), str(v.get("gate")))
        current = first.get(key)
        if current is None or ts < current[0]:
            first[key] = (ts, str(v.get("verdict")))
    if not first:
        return {"value": None, "n": 0, "reason": "no gate verdicts in evidence"}
    passed = sum(1 for _, verdict in first.values() if verdict == "pass")
    return {"value": round(passed / len(first), 4), "n": len(first), "first_pass": passed}


def _metric_foreign(ev: Mapping[str, Any]) -> dict[str, Any]:
    results: list[bool] = ev["foreign_results"]
    if not results:
        return {"value": None, "n": 0, "reason": "no foreign dispatch results in evidence"}
    ok = sum(1 for r in results if r)
    return {"value": round(ok / len(results), 4), "n": len(results), "succeeded": ok}


def _metric_trace(ev: Mapping[str, Any]) -> dict[str, Any]:
    tasks = ev["tasks"]
    if not tasks:
        return {"value": None, "n": 0, "reason": "no tasks in evidence"}
    coverage = {layer: 0 for layer in LAYERS}
    full = 0
    for task in tasks:
        notes = _notes(task)
        present = {
            "ultrathink": str(task.get("correlation_id")) in ev["phase_correlations"],
            "swarm": ev["transitions_by_task"].get(str(task.get("task_id")), 0) > 0,
            "workbook": isinstance(notes.get("workbook_steps"), Mapping) and bool(notes.get("workbook_steps")),
            "realm": isinstance(notes.get("sandbox_binding"), Mapping),
            "pstack": False,  # host records only; never persisted in a swarm workspace
        }
        for layer in LAYERS:
            if present[layer]:
                coverage[layer] += 1
        if all(present.values()):
            full += 1
    total = len(tasks)
    return {
        "value": round(full / total, 4),
        "n": total,
        "full_trace_tasks": full,
        "layer_coverage": {layer: round(coverage[layer] / total, 4) for layer in LAYERS},
    }


def compute_scorecard(
    workspaces: Iterable[tuple[str, str | Path]],
    *,
    milestone: str,
    generated_at: str,
) -> dict[str, Any]:
    """Compute the scorecard document for one milestone from the given
    (project, workspace root) evidence sources."""
    projects: list[dict[str, Any]] = []
    for project, root in workspaces:
        ev = read_workspace(project, root)
        correlations = {str(t.get("correlation_id")) for t in ev["tasks"]}
        projects.append(
            {
                "project": project,
                "evidence": {
                    "tasks": len(ev["tasks"]),
                    "correlations": len(correlations),
                    "verdicts": len(ev["verdicts"]),
                    "plan_cost_records": len(ev["predictions"]),
                    "foreign_results": len(ev["foreign_results"]),
                    "sources": ev["sources"],
                },
                "metrics": {
                    "makespan_prediction_error": _metric_makespan(ev),
                    "loop_back_rate": _metric_loop_back(ev),
                    "first_pass_gate_rate": _metric_first_pass(ev),
                    "foreign_node_success_rate": _metric_foreign(ev),
                    "trace_completeness": _metric_trace(ev),
                },
            }
        )
    return {"milestone": milestone, "generated_at": generated_at, "projects": projects}


def closeout_hash(project: str, milestone: str, tree_hash: str, ci_verdict_hash: str) -> str:
    """The F5 train-format closeout hash: sha256 over the canonical
    JSON of the declared record (project, milestone, tree hash, CI
    verdict hash)."""
    record = {
        "project": project,
        "milestone": milestone,
        "tree_hash": tree_hash,
        "ci_verdict_hash": ci_verdict_hash,
    }
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
