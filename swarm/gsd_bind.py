"""GSD step binding for swarm units (Enhancement W8, dogfood).

Parses step ids out of a GSD PLAN.md, binds swarm tasks (units) to steps,
marks ``notes['gsd_step']`` on each bound unit, and emits a loop-transition
event record when a bound unit reaches DONE.

Step extraction is tolerant, in precedence order:

1. an explicit bindings sidecar (JSON ``{step_id: [task_ids]}``) — its keys
   are the steps, in file order;
2. headings matching a step pattern: ``Step <id>`` / ``Task <id>`` /
   ``Unit <id>`` / ``U<digits>`` (``U2``, ``U5.1``) / ``Phase <n>`` /
   ``Wave <n>`` / ``W<n>``, or a ``step:``/``step_id:`` marker — seen in
   real plans under ``.planning/`` (numbered ``## N. Title`` sections and
   ``### Phase 6 — ...`` / ``## Wave 1 — ...`` headings);
3. numbered top-level headings (``## 1. Scope``) as a last resort, with the
   number as the step id.

Binding precedence for one task (first match wins): the sidecar; an existing
``notes['gsd_step']``; a ``gsd_step``/``step_id``/``step`` task field; the
step id named in the task title or id; and — only when every task and every
step is still unmatched and the counts are equal — task order. Unbound steps
are reported as ``unbound``, never invented.

The DONE hook emits a transition record shaped for the agent-substrate GSD
feed (``loop-gsd-feed.ts`` ``gsdToLoopTransition``): ``node_id`` is the step
id, ``phase`` must be one of the loop phases (``discuss|plan|execute|verify|
ship``) or the hook returns a typed refusal — a phase is never invented.
The record rides ``swarm.runlog.emit`` (source ``A05@gsd_bind``, runlog type
``gsd.state`` — TYPE_KINDS-mapped to a substrate ``note``), so it reaches
substrate events/tee when ``SUBSTRATE_URL`` is set; an emit failure is
fail-open and never fails the unit's DONE.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import ErrorCode, SwarmError

__all__ = [
    "LOOP_PHASES",
    "parse_steps",
    "load_sidecar",
    "bind",
    "build_transition_record",
    "on_unit_done",
]

LOOP_PHASES = ("discuss", "plan", "execute", "verify", "ship")

_STEP_TOKEN = r"([A-Za-z0-9][A-Za-z0-9._-]*)"
_HEADING_STEP_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bstep[_ ]?(?:id)?\s*[:=]\s*" + _STEP_TOKEN, re.IGNORECASE),
    re.compile(r"\bstep\s+" + _STEP_TOKEN, re.IGNORECASE),
    re.compile(r"\btask\s+" + _STEP_TOKEN, re.IGNORECASE),
    re.compile(r"\bunit\s+" + _STEP_TOKEN, re.IGNORECASE),
    re.compile(r"\b(U\d+(?:\.\d+)*)\b"),
    re.compile(r"\b(Phase\s+\d+)\b", re.IGNORECASE),
    re.compile(r"\b(Wave\s+\d+)\b", re.IGNORECASE),
    re.compile(r"\b(W\d+)\b"),
)
_NUMBERED_HEADING_RE = re.compile(r"^##\s+(\d+)\.\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^#{1,4}\s+(.*\S)\s*$")

_SATISFIED = {"DONE", "APPROVED", "IN_REVIEW"}
_DONE = {"DONE", "APPROVED"}
_BAD = {"FAILED", "BLOCKED", "ESCALATED", "CANCELLED"}
_ACTIVE = {"IN_PROGRESS", "CLAIMED"}


def _step_id_from_heading(heading: str) -> str | None:
    for pattern in _HEADING_STEP_RES:
        match = pattern.search(heading)
        if match:
            return match.group(1).strip()
    return None


def parse_steps(plan_text: str) -> list[str]:
    """Step ids of a PLAN.md, in document order (empty when the plan names none)."""
    steps: list[str] = []
    seen: set[str] = set()
    for line in plan_text.splitlines():
        match = _HEADING_RE.match(line)
        if match is None:
            continue
        step = _step_id_from_heading(match.group(1))
        if step is not None and step not in seen:
            seen.add(step)
            steps.append(step)
    if steps:
        return steps
    for line in plan_text.splitlines():
        match = _NUMBERED_HEADING_RE.match(line)
        if match is not None and match.group(1) not in seen:
            seen.add(match.group(1))
            steps.append(match.group(1))
    return steps


def load_sidecar(sidecar: Mapping[str, Any] | str | Path | None) -> dict[str, list[str]]:
    """Explicit bindings ``{step_id: [task_ids]}`` from a mapping or a JSON file."""
    if sidecar is None:
        return {}
    if isinstance(sidecar, Mapping):
        return {str(step): [str(t) for t in (ids or [])] for step, ids in sidecar.items()}
    text = Path(sidecar).read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.E_INPUT, "gsd bindings sidecar must be a JSON object {step_id: [task_ids]}")
    return load_sidecar(data)


def _read_plan(plan_path: str | Path) -> str:
    path = Path(plan_path)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    text = str(plan_path)
    if "\n" in text:
        return text  # a markdown string, not a path
    raise SwarmError(ErrorCode.E_INPUT, f"gsd PLAN.md not found: {plan_path}")


def _task_id(task: Mapping[str, Any]) -> str:
    tid = task.get("task_id") or task.get("id")
    if not isinstance(tid, str) or not tid:
        raise SwarmError(ErrorCode.E_INPUT, "gsd bind: every task needs a task_id")
    return tid


def _notes(task: dict[str, Any]) -> dict[str, Any]:
    notes = task.get("notes_json")
    if notes is None:
        notes = {}
        task["notes_json"] = notes
    if isinstance(notes, str):
        parsed = json.loads(notes or "{}")
        notes = parsed if isinstance(parsed, dict) else {}
        task["notes_json"] = notes
    if not isinstance(notes, dict):
        raise SwarmError(ErrorCode.E_INPUT, "gsd bind: task notes_json must be an object")
    return notes


def _mentions(step: str, text: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(step) + r"(?![A-Za-z0-9])", text) is not None


def _match_task(step: str, task: Mapping[str, Any], bound_ids: Mapping[str, list[str]]) -> bool:
    if _task_id(task) in bound_ids.get(step, []):
        return True
    notes = task.get("notes_json") or {}
    if isinstance(notes, dict) and str(notes.get("gsd_step") or "") == step:
        return True
    for field in ("gsd_step", "step_id", "step"):
        if str(task.get(field) or "") == step:
            return True
    text = f"{task.get('title') or ''} {_task_id(task)}"
    return _mentions(step, text)


def _step_status(states: list[str]) -> str:
    if not states:
        return "unbound"
    if any(state in _BAD for state in states):
        return "blocked"
    if all(state in _DONE for state in states):
        return "done"
    if any(state in _SATISFIED for state in states):
        return "partial"
    if any(state in _ACTIVE for state in states):
        return "in-progress"
    return "pending"


def bind(plan_path: str | Path, tasks: list[dict[str, Any]], sidecar: Mapping[str, Any] | str | Path | None = None) -> dict[str, Any]:
    """Bind ``tasks`` to the steps of the plan at ``plan_path``.

    Marks ``notes['gsd_step']`` on every bound task (mutated in place) and
    returns ``{"steps": {step_id: {"task_ids", "states", "status", "done",
    "total"}}, "units": [bound task ids]}``.
    """
    sidecar_map = load_sidecar(sidecar)
    steps = list(sidecar_map) or parse_steps(_read_plan(plan_path))
    if not steps:
        raise SwarmError(ErrorCode.E_INPUT, "gsd bind: the PLAN.md names no steps and no bindings sidecar was given")

    by_step: dict[str, list[dict[str, Any]]] = {step: [] for step in steps}
    unmatched: list[dict[str, Any]] = []
    for task in tasks:
        match = next((step for step in steps if _match_task(step, task, sidecar_map)), None)
        if match is None:
            unmatched.append(task)
        else:
            by_step[match].append(task)
    if unmatched and not any(by_step.values()) and len(tasks) == len(steps):
        by_step = {step: [task] for step, task in zip(steps, tasks)}
        unmatched = []

    for step, unit_tasks in by_step.items():
        for task in unit_tasks:
            _notes(task)["gsd_step"] = step

    summary: dict[str, Any] = {}
    for step in steps:
        unit_tasks = by_step[step]
        states = { _task_id(t): str(t.get("state") or "CREATED") for t in unit_tasks }
        state_list = list(states.values())
        summary[step] = {
            "task_ids": [ _task_id(t) for t in unit_tasks ],
            "states": states,
            "status": _step_status(state_list),
            "done": sum(1 for s in state_list if s in _DONE),
            "total": len(state_list),
        }
    bound_ids = [tid for step in steps for tid in summary[step]["task_ids"]]
    return {"steps": summary, "units": bound_ids}


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def build_transition_record(
    step_id: str,
    phase: str,
    from_state: str,
    to_state: str,
    *,
    phase_id: str | None = None,
    session_id: str | None = None,
    correlation_id: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """One feed-shaped transition record (``node_id`` is the step id)."""
    record: dict[str, Any] = {
        "phaseId": phase_id or step_id,
        "step_id": step_id,
        "node_id": step_id,
        "phase": phase,
        "from": from_state,
        "to": to_state,
        "outcome": "applied",
        "ts": ts or _utc_now(),
        "actor": "swarm",
        "source": "emitted",
        "provenance": "emitted",
    }
    graph_key = session_id or correlation_id
    if graph_key:
        record["planning_session_id"] = graph_key
    if correlation_id:
        record["correlation_id"] = correlation_id
    return record


def on_unit_done(
    task: Mapping[str, Any],
    *,
    phase: str,
    phase_id: str | None = None,
    session_id: str | None = None,
    from_state: str | None = None,
    root: str | Path | None = None,
    emit: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """The unit-completion hook: on DONE, emit the feed-shaped transition.

    Never throws: an unmapped phase or a missing step binding comes back as
    a typed refusal; an emit failure is fail-open (``type: "dropped"``).
    """
    notes = task.get("notes_json") or {}
    step_id = (notes.get("gsd_step") if isinstance(notes, dict) else None) or task.get("gsd_step") or task.get("step_id")
    if not isinstance(step_id, str) or not step_id:
        return {"type": "refused", "reason": {"code": "invalid-event", "field": "node_id",
                                               "message": "unit carries no gsd_step binding"}}
    if phase not in LOOP_PHASES:
        return {"type": "refused", "reason": {"code": "invalid-event", "field": "phase",
                                               "message": f"gsd phase {phase!r} is not a loop phase"}}
    record = build_transition_record(
        step_id, phase,
        from_state or "IN_PROGRESS",
        "DONE",
        phase_id=phase_id,
        session_id=session_id,
        correlation_id=task.get("correlation_id"),
    )

    def _default_emit(payload: Mapping[str, Any]) -> Any:
        from .runlog import emit as runlog_emit

        return runlog_emit(
            "gsd.state", payload, source="A05@gsd_bind",
            correlation_id=task.get("correlation_id"),
            task_id=task.get("task_id") or task.get("id"),
            node_id=step_id, root=root,
        )

    try:
        event = (emit or _default_emit)(record)
    except Exception as exc:  # noqa: BLE001 - fail-open: the tee never fails a unit's DONE
        return {"type": "dropped", "record": record, "error": f"{type(exc).__name__}: {exc}"}
    return {"type": "emitted", "record": record, "event": event}
