#!/usr/bin/env python3
"""Regenerate .planning/STATE.md's current-position/progress as a projection
of Swarm graph state.

Graph state is read from ``<root>/.swarm/plans/*.json`` (the plan records
``scripts/orch_plan.py`` writes): every task of every plan, in
filename-sorted plan order, then document order. The projection carries:

- frontmatter ``state_head`` (git HEAD sha; ``unknown`` without git),
  ``current_phase`` (the first non-terminal task id in graph order) and
  ``progress`` (total / completed / percent over terminal states
  ``DONE``/``APPROVED``, the same set ``swarm.cost_model`` uses);
- ``## Current Position`` and ``## Progress`` body sections.

The projection is a pure function of (graph state, git HEAD): it emits no
timestamps and no host data, so regenerating twice yields identical bytes
(idempotent) and ``--check`` detects drift by byte comparison. This differs
from ``scripts/gen_state.py`` (same destination, different source): that
projects git merged-PR titles; this one projects the Swarm graph itself.
The orchestrator owns when the projection is written over the real
``.planning/STATE.md``; this script is what makes that write mechanical.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.atomic_file import write_text_atomic  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.script_base import AgentScript, Ctx  # noqa: E402

DEFAULT_OUT = Path(".planning/STATE.md")
DEFAULT_PLANS = Path(".swarm/plans")
GENERATED_BY = "scripts/project_state.py (projection — do not hand-edit; regenerate)"
TERMINAL_STATES = frozenset({"DONE", "APPROVED"})


def _head_sha(root: Path) -> str:
    proc = subprocess.run(
        ["git", "log", "-1", "--format=%H"],
        cwd=root, capture_output=True, text=True, timeout=60, check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def load_graph_state(plans_dir: Path) -> list[dict[str, Any]]:
    """Every task of every plan file, in deterministic order.

    Each row is normalised to ``{plan, task_id, state}``. A plans dir with
    no plan files is an honest dependency error, never an empty graph.
    """
    if not plans_dir.is_dir():
        raise SwarmError(ErrorCode.E_DEP, f"project_state: plans dir not found: {plans_dir}")
    files = sorted(plans_dir.glob("*.json"))
    if not files:
        raise SwarmError(ErrorCode.E_DEP, f"project_state: no Swarm graph state in {plans_dir}")

    def plan_rows(path: Path) -> list[dict[str, Any]]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SwarmError(ErrorCode.E_INPUT, f"project_state: unreadable plan {path.name}: {exc}") from exc
        if not isinstance(record, dict) or not isinstance(record.get("tasks"), list):
            raise SwarmError(ErrorCode.E_INPUT, f"project_state: plan {path.name} carries no tasks list")

        def task_row(task: Any) -> dict[str, Any]:
            if not isinstance(task, dict) or not task.get("task_id"):
                raise SwarmError(ErrorCode.E_INPUT, f"project_state: plan {path.name} has a task with no task_id")
            return {
                "plan": path.name,
                "task_id": str(task["task_id"]),
                "state": str(task.get("state") or "PLANNED"),
            }

        return [task_row(task) for task in record["tasks"]]

    tasks = [row for path in files for row in plan_rows(path)]
    if not tasks:
        raise SwarmError(ErrorCode.E_DEP, f"project_state: graph state in {plans_dir} names no tasks")
    return tasks


def project(tasks: list[dict[str, Any]], head: str) -> dict[str, Any]:
    """The projection: progress counts plus the current position."""
    total = len(tasks)
    completed = sum(1 for t in tasks if t["state"] in TERMINAL_STATES)
    current = next((t["task_id"] for t in tasks if t["state"] not in TERMINAL_STATES), None)
    return {
        "head": head,
        "tasks": tasks,
        "total": total,
        "completed": completed,
        "percent": round(100 * completed / total) if total else 0,
        "current_phase": current,
        "done": current is None,
    }


def render(projection: dict[str, Any]) -> str:
    """Deterministic STATE.md text for a projection (no timestamps)."""
    p = projection
    current_line = "none — every task is terminal" if p["done"] else p["current_phase"]
    rows = "\n".join(f"| {t['task_id']} | {t['state']} |" for t in p["tasks"])
    return (
        "---\n"
        'gsd_state_version: "1.0"\n'
        f"generated_by: {GENERATED_BY}\n"
        f"state_head: {p['head']}\n"
        f"current_phase: {current_line}\n"
        "progress:\n"
        f"  total_phases: {p['total']}\n"
        f"  completed_phases: {p['completed']}\n"
        f"  percent: {p['percent']}\n"
        "---\n\n"
        "# Project State (generated projection)\n\n"
        f"Generated by {GENERATED_BY}. Source: Swarm graph state\n"
        f"(`.swarm/plans/*.json`) + git HEAD. Nothing here is hand-edited.\n\n"
        "## Current Position\n\n"
        f"Current phase: {current_line}\n\n"
        "## Progress\n\n"
        f"**Progress:** {p['completed']}/{p['total']} ({p['percent']}%)\n\n"
        "| Task | State |\n|---|---|\n"
        f"{rows}\n"
    )


def render_state(root: Path, plans_dir: Path | None = None) -> dict[str, Any]:
    """Full projection: graph state plus the deterministic STATE.md text.

    An ABSENT plans dir (fresh checkout / no Swarm run yet) projects the
    honest empty graph; an EXISTING dir with no plan files stays the
    ``load_graph_state`` honest error (pinned by SP-9).
    """
    effective = plans_dir or (root / DEFAULT_PLANS)
    tasks = load_graph_state(effective) if effective.is_dir() else []
    proj = project(tasks, _head_sha(root))
    proj["text"] = render(proj)
    return proj


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    root = ctx.root
    out = Path(args.out) if args.out else root / DEFAULT_OUT
    plans_dir = Path(args.plans_dir) if args.plans_dir else None
    proj = render_state(root, plans_dir)
    result: dict[str, Any] = {
        "out": str(out),
        "head": proj["head"],
        "total": proj["total"],
        "completed": proj["completed"],
        "percent": proj["percent"],
        "current_phase": proj["current_phase"],
        "drift": False,
        "written": False,
        "status": "ok",
    }
    if args.check:
        current = out.read_text(encoding="utf-8") if out.is_file() else None
        result["drift"] = current != proj["text"]
        if result["drift"]:
            result["status"] = "fail"
    elif args.write and not ctx.dry_run:
        if proj["total"] == 0:
            result["status"] = "fail"
            result["reason"] = "no Swarm graph state to write"
        else:
            write_text_atomic(out, proj["text"], encoding="utf-8")
            result["written"] = True
    return result


def _add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", help=f"STATE.md to write (default: {DEFAULT_OUT})")
    parser.add_argument("--plans-dir", help="Swarm plans dir (default: <root>/.swarm/plans)")
    parser.add_argument("--write", action="store_true", help="write the projection (default: print only)")
    parser.add_argument("--check", action="store_true", help="fail on drift, write nothing")



if __name__ == "__main__":
    sys.exit(AgentScript("A01", "project_state", run, description="Project STATE.md position/progress from Swarm graph state", add_args=_add_args).main())
