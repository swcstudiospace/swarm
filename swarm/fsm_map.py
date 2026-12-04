"""Cross-FSM mapping table (W4): task states x run states x workflow stages x Ultrathink lifecycles.

Versioned data (``TABLE_VERSION``), never logic: each row pins how one
Task Store state (``swarm.taskstore.LEGAL_TRANSITIONS`` keys) is projected
onto a run state (``swarm.lifecycle.RunState`` values), a workflow stage
(``swarm.scheduler_ports.WorkflowStage`` values) and an Ultrathink
lifecycle value (``swarm.stage_projection.derive_lifecycle`` outputs).

The table is deliberately lossy and single-valued: one row per task state,
taken along the canonical happy path
``CREATED -> VALIDATED -> PLANNED -> CLAIMED -> IN_PROGRESS -> IN_REVIEW ->
APPROVED -> DONE``. Projections into the table reuse existing seams where
they exist (``run`` mirrors ``swarm.lifecycle.from_task_state`` with
``deps_met=True``; multi-valued realities such as the deps-unmet
``waiting`` variant of ``PLANNED``/``RETRY``, the record-level ``paused`` /
``cleaned-up`` overrides and the unprojected run states ``handing_off`` /
``timed_out`` / stage ``discussed`` are noted in the row comments, not in
second rows).

``impossible`` is the dual list: an explicit frozenset of
``(task, run, stage, lifecycle)`` combinations the table forbids (terminal
tasks with active representations, premature terminal claims, failed or
blocked tasks shown as completed, and stage/lifecycle representations that
skip the task's furthest reached phase). ``is_possible`` fails closed: a
combination is possible iff every component is a known value and the tuple
is not in ``impossible``.

Restart persistence: persist the ``(table_version, task_state)`` pair and
re-derive readiness from the row pinned by that version (see
:func:`persist_state` / :func:`restore_state`). Pure stdlib + enum imports;
importing this module has no side effects.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from .lifecycle import RunState
from .scheduler_ports import WorkflowStage
from .taskstore import LEGAL_TRANSITIONS

__all__ = [
    "TABLE_VERSION",
    "TASK_STATES",
    "RUN_STATES",
    "WORKFLOW_STAGES",
    "LIFECYCLES",
    "MAPPING",
    "impossible",
    "is_possible",
    "readiness",
    "persist_state",
    "restore_state",
    "htil_burn",
]

#: Version of the mapping table. Persisted with every snapshot; bump on any
#: row change. `restore_state` refuses snapshots pinned to another version.
TABLE_VERSION = "1"

#: Task states: exactly the keys of `swarm.taskstore.LEGAL_TRANSITIONS`.
TASK_STATES: frozenset[str] = frozenset(s.value for s in LEGAL_TRANSITIONS)

#: Run states: exactly `swarm.lifecycle.RunState` values.
RUN_STATES: frozenset[str] = frozenset(s.value for s in RunState)

#: Workflow stages: exactly `swarm.scheduler_ports.WorkflowStage` values.
WORKFLOW_STAGES: frozenset[str] = frozenset(s.value for s in WorkflowStage)

#: Ultrathink lifecycle outputs: the complete set `derive_lifecycle` can
#: return (its ``failed`` value is never derived — the upstream quarantine
#: path only — so it is not a lifecycle here). ``paused`` / ``cleaned-up``
#: are record-level overrides (checkpoint / cleanedUpAt) with no task
#: projection; ``blocked`` covers fail-only Verify audits and anything else.
LIFECYCLES: frozenset[str] = frozenset({
    "ready", "discussing", "planning", "executing", "verifying",
    "awaiting-decision", "paused", "cleaned-up", "completed", "blocked",
})

#: The mapping, as data: `{task_state: {"run": ..., "stage": ..., "lifecycle": ...}}`.
#: `run` follows `lifecycle.from_task_state` (deps_met=True); `stage` and
#: `lifecycle` follow the canonical happy path described in the docstring.
MAPPING: dict[str, dict[str, str]] = {
    # No phaseOrder yet: fresh record, pre-Discuss.
    "CREATED": {"run": "waiting", "stage": "undiscussed", "lifecycle": "ready"},
    # Intake accepted; Discuss phase underway.
    "VALIDATED": {"run": "waiting", "stage": "discussing", "lifecycle": "discussing"},
    # Plan phase complete, phase ready to execute (run queued once deps
    # are met; the deps-unmet `waiting` variant is a from_task_state
    # input, not a second row here).
    "PLANNED": {"run": "queued", "stage": "planned", "lifecycle": "planning"},
    # Execute phase has begun (run starting).
    "CLAIMED": {"run": "starting", "stage": "planned", "lifecycle": "executing"},
    # Execute phase in progress.
    "IN_PROGRESS": {"run": "running", "stage": "executing", "lifecycle": "executing"},
    # Verify phase in progress (run already completed per from_task_state).
    "IN_REVIEW": {"run": "completed", "stage": "verification", "lifecycle": "verifying"},
    # Verify re-run loop: gaps found, verifying again.
    "CHANGES_REQUESTED": {"run": "waiting", "stage": "verification", "lifecycle": "verifying"},
    # Ship closed: completed lifecycle, done-hold stage.
    "APPROVED": {"run": "completed", "stage": "done-hold", "lifecycle": "completed"},
    "DONE": {"run": "completed", "stage": "done-hold", "lifecycle": "completed"},
    # Blocked parks the phase at its planning hold until BLOCKED ->
    # PLANNED / CLAIMED; the table freezes the hold at `planning`.
    "BLOCKED": {"run": "waiting", "stage": "planning", "lifecycle": "blocked"},
    # Failed during execution. `failed` is never a derived lifecycle
    # (quarantine path only), so FAILED projects to fail-only `blocked`.
    "FAILED": {"run": "failed", "stage": "executing", "lifecycle": "blocked"},
    # Retry re-enters at the plan gate (RETRY -> PLANNED / CLAIMED).
    "RETRY": {"run": "queued", "stage": "planned", "lifecycle": "planning"},
    # Escalation routes through the verification / human_needed loop
    # with an open human item: awaiting-decision.
    "ESCALATED": {"run": "failed", "stage": "verification", "lifecycle": "awaiting-decision"},
    # Cancellation discards workflow progress; the table claims no stage
    # beyond entry for a cancelled task.
    "CANCELLED": {"run": "cancelled", "stage": "undiscussed", "lifecycle": "blocked"},
}

#: Explicitly forbidden (task, run, stage, lifecycle) combinations.
#: Curated by category; never contains a canonical MAPPING row.
impossible: frozenset[tuple[str, str, str, str]] = frozenset({
    # Terminal task with an active run / stage / lifecycle representation.
    ("DONE", "running", "executing", "executing"),
    ("DONE", "waiting", "planning", "ready"),
    ("DONE", "queued", "planned", "planning"),
    ("DONE", "starting", "planned", "executing"),
    ("DONE", "failed", "executing", "blocked"),
    ("DONE", "cancelled", "undiscussed", "blocked"),
    ("DONE", "completed", "executing", "executing"),
    ("DONE", "completed", "done-hold", "verifying"),
    ("DONE", "completed", "done-hold", "blocked"),
    ("DONE", "completed", "done-hold", "ready"),
    ("DONE", "completed", "verification", "completed"),
    ("APPROVED", "running", "executing", "executing"),
    ("APPROVED", "waiting", "planning", "planning"),
    ("APPROVED", "completed", "verification", "verifying"),
    ("APPROVED", "completed", "done-hold", "verifying"),
    ("CANCELLED", "running", "executing", "executing"),
    ("CANCELLED", "queued", "planned", "planning"),
    ("CANCELLED", "completed", "done-hold", "completed"),
    ("CANCELLED", "failed", "executing", "blocked"),
    ("CANCELLED", "waiting", "discussing", "discussing"),
    # Premature terminal claim: active task shown as completed / done-hold.
    ("IN_PROGRESS", "completed", "done-hold", "completed"),
    ("IN_PROGRESS", "running", "done-hold", "completed"),
    ("IN_PROGRESS", "running", "verification", "verifying"),
    ("CLAIMED", "completed", "done-hold", "completed"),
    ("CLAIMED", "starting", "done-hold", "completed"),
    ("CLAIMED", "starting", "verification", "verifying"),
    ("PLANNED", "completed", "done-hold", "completed"),
    ("PLANNED", "queued", "executing", "executing"),
    ("PLANNED", "queued", "verification", "verifying"),
    ("CREATED", "completed", "done-hold", "completed"),
    ("CREATED", "waiting", "executing", "executing"),
    ("CREATED", "waiting", "done-hold", "completed"),
    ("VALIDATED", "running", "executing", "executing"),
    ("VALIDATED", "queued", "planned", "planning"),
    ("VALIDATED", "completed", "done-hold", "completed"),
    # Failed / blocked / retrying task shown as completed or in progress.
    ("FAILED", "completed", "done-hold", "completed"),
    ("FAILED", "failed", "done-hold", "completed"),
    ("FAILED", "running", "executing", "executing"),
    ("FAILED", "waiting", "planning", "ready"),
    ("ESCALATED", "completed", "done-hold", "completed"),
    ("ESCALATED", "running", "executing", "executing"),
    ("ESCALATED", "failed", "verification", "verifying"),
    ("BLOCKED", "running", "executing", "executing"),
    ("BLOCKED", "completed", "done-hold", "completed"),
    ("BLOCKED", "waiting", "executing", "executing"),
    ("RETRY", "running", "executing", "executing"),
    ("RETRY", "completed", "done-hold", "completed"),
    ("CHANGES_REQUESTED", "completed", "done-hold", "completed"),
    ("CHANGES_REQUESTED", "running", "executing", "executing"),
    ("IN_REVIEW", "running", "executing", "executing"),
    ("IN_REVIEW", "completed", "executing", "executing"),
    ("IN_REVIEW", "completed", "done-hold", "completed"),
})

#: Reserved for a future fabric-identity reference. The burn helper below is
#: a pure local computation (same inputs, same numbers); it deliberately
#: takes no clock, no environment, no config and no source-of-truth lookup.


def _plain(value: Any) -> str | None:
    if isinstance(value, Enum):
        value = value.value
    return value if isinstance(value, str) else None


def is_possible(combo: Any) -> bool:
    """Return True iff ``combo`` is a combination the table allows.

    ``combo`` is a ``(task, run, stage, lifecycle)`` tuple (or list), or a
    mapping with those four keys. Fail-closed like ``swarm.fsm.allowed``:
    a malformed combination, an unknown component value, or a tuple listed
    in ``impossible`` returns False, never raises.
    """
    if isinstance(combo, Mapping):
        combo = tuple(combo.get(key) for key in ("task", "run", "stage", "lifecycle"))
    if not isinstance(combo, Sequence) or isinstance(combo, (str, bytes)):
        return False
    parts = [_plain(part) for part in combo]
    if len(parts) != 4 or any(part is None for part in parts):
        return False
    task, run, stage, lifecycle = parts
    if task not in TASK_STATES or run not in RUN_STATES:
        return False
    if stage not in WORKFLOW_STAGES or lifecycle not in LIFECYCLES:
        return False
    return (task, run, stage, lifecycle) not in impossible


def readiness(task_state: Any) -> dict[str, str]:
    """Return a copy of the ``MAPPING`` row for ``task_state``.

    Accepts a ``TaskState`` or its string value. Unknown states fail closed
    with ``ValueError`` (never a default row).
    """
    name = _plain(task_state)
    if name is None or name not in MAPPING:
        raise ValueError(f"unknown task_state {task_state!r}; known: {sorted(MAPPING)}")
    return dict(MAPPING[name])


def persist_state(task_state: Any) -> dict[str, str]:
    """Persist ``(table_version, task_state)`` for restart. JSON-serializable."""
    name = _plain(task_state)
    if name is None or name not in MAPPING:
        raise ValueError(f"unknown task_state {task_state!r}; known: {sorted(MAPPING)}")
    return {"table_version": TABLE_VERSION, "task_state": name}


def restore_state(record: Mapping[str, Any]) -> dict[str, str]:
    """Re-derive readiness from a :func:`persist_state` record.

    Refuses snapshots pinned to a different ``table_version`` or naming an
    unknown ``task_state`` with ``ValueError``; never assumes the current
    code's table still matches the persisted one.
    """
    if not isinstance(record, Mapping):
        raise ValueError(f"persisted state must be a mapping, got {type(record).__name__}")
    if record.get("table_version") != TABLE_VERSION:
        raise ValueError(
            f"persisted table_version {record.get('table_version')!r} "
            f"!= {TABLE_VERSION!r}; pins a different table"
        )
    return readiness(record.get("task_state"))


def htil_burn(htil_id: str, sla_class: str, now_s: float, created_s: float) -> dict[str, Any]:
    """Pure local burn for one HTIL: ``burn_s = now_s - created_s``.

    The fabric-identity reference for the computation: same inputs, same
    numbers. No clock is read, nothing is stored, no external lookup is
    made — ``sla_class`` passes through untouched.
    """
    return {"htil_id": htil_id, "burn_s": now_s - created_s, "sla_class": sla_class}
