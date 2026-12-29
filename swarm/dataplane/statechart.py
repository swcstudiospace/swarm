"""CF-SWARM-01: one statechart for a task and its run projection, shadowing the Task Store table.

The chart is declared here independently of `LEGAL_TRANSITIONS` and also refuses combinations the table cannot see
(a lease or a running session on a task whose dependencies are not satisfied). Shadow mode folds the store's
transition ledger and only records; enforcement starts when a human moves the chart to `authoritative`.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..lifecycle import RunState
from ..taskstore import SATISFIED_STATES, TaskStore
from .core import MAX_ITEMS, Actor, Plane, Record, each, ident

FEATURE = "CF-SWARM-01"
CHART_KEY = "chart"
DEFAULT_SOAK = 50

#: event -> (target state, legal source states)
CHART: dict[str, tuple[str, frozenset[str]]] = {
    "VALIDATE": ("VALIDATED", frozenset({"CREATED"})),
    "PLAN": ("PLANNED", frozenset({"VALIDATED", "BLOCKED", "RETRY", "ESCALATED"})),
    "CLAIM": ("CLAIMED", frozenset({"PLANNED", "BLOCKED", "RETRY"})),
    "START": ("IN_PROGRESS", frozenset({"CLAIMED", "CHANGES_REQUESTED"})),
    "SUBMIT": ("IN_REVIEW", frozenset({"IN_PROGRESS"})),
    "REQUEST_CHANGES": ("CHANGES_REQUESTED", frozenset({"IN_REVIEW"})),
    "APPROVE": ("APPROVED", frozenset({"IN_REVIEW"})),
    "COMPLETE": ("DONE", frozenset({"APPROVED"})),
    "BLOCK": ("BLOCKED", frozenset({"VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"})),
    "FAIL": ("FAILED", frozenset({"PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW"})),
    "RETRY": ("RETRY", frozenset({"CLAIMED", "IN_PROGRESS", "FAILED"})),
    "ESCALATE": ("ESCALATED", frozenset({"CHANGES_REQUESTED", "BLOCKED", "FAILED", "RETRY"})),
    "CANCEL": ("CANCELLED", frozenset({"CREATED", "VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW",
                                       "CHANGES_REQUESTED", "APPROVED", "BLOCKED", "FAILED", "ESCALATED"})),
}
_EVENT_OF_TARGET = {target: event for event, (target, _sources) in CHART.items()}
_NEEDS_DEPS = frozenset({"CLAIMED", "IN_PROGRESS"})
_QUEUED = frozenset({"CREATED", "VALIDATED", "PLANNED", "RETRY"})

RUN_SUPERSTATE: dict[RunState, str] = {
    RunState.QUEUED: "queued", RunState.WAITING_DEPENDENCY: "waiting", RunState.WAITING_INPUT: "waiting",
    RunState.STARTING: "active", RunState.RUNNING: "active", RunState.HANDING_OFF: "review",
    RunState.COMPLETED: "finished", RunState.FAILED: "finished", RunState.CANCELLED: "finished",
}


@dataclass(frozen=True)
class SwarmWaitReason:
    kind: str
    blocking: tuple[str, ...] = ()


@dataclass(frozen=True)
class SwarmTaskSnapshot:
    task_id: str
    state: str
    superstate: str
    run_state: RunState
    wait_reason: SwarmWaitReason | None
    revision: int


@dataclass(frozen=True)
class SwarmChartDivergence:
    task_id: str
    revision: int
    from_state: str
    to_state: str
    reason: str


def refusal(from_state: str, to_state: str, *, deps_ok: bool) -> str | None:
    """Why the chart refuses `from_state -> to_state`, or None when it accepts."""
    event = _EVENT_OF_TARGET.get(to_state)
    if event is None or from_state not in CHART[event][1]:
        return f"no chart event moves {from_state} to {to_state}"
    if to_state in _NEEDS_DEPS and from_state != "CHANGES_REQUESTED" and not deps_ok:
        return f"{to_state} while waiting on a dependency"
    return None


def revision_of(store: TaskStore, task_id: str) -> int:
    return int(store.conn.execute("SELECT COUNT(*) FROM transitions WHERE task_id=?", (task_id,)).fetchone()[0])


def _blocking(store: TaskStore, depends_on: list[str]) -> tuple[str, ...]:
    def unmet(dep: str) -> bool:
        row = store.conn.execute("SELECT state FROM tasks WHERE task_id=?", (dep,)).fetchone()
        return row is None or row[0] not in SATISFIED_STATES

    return tuple(filter(unmet, depends_on))


def project(store: TaskStore, task_id: str) -> SwarmTaskSnapshot:
    """Run projection and task superstate from one function, so they cannot disagree."""
    task = store.get(task_id)
    state = task["state"]
    wait: SwarmWaitReason | None = None
    blocking = _blocking(store, task["depends_on"]) if state in _QUEUED else ()
    if blocking:
        run, wait = RunState.WAITING_DEPENDENCY, SwarmWaitReason("dependency", blocking)
    elif state in _QUEUED:
        run = RunState.QUEUED
    elif state in ("BLOCKED", "ESCALATED"):
        run, wait = RunState.WAITING_INPUT, SwarmWaitReason("input")
    elif state == "CLAIMED":
        run = RunState.STARTING
    elif state in ("IN_PROGRESS", "CHANGES_REQUESTED"):
        run = RunState.RUNNING
    elif state in ("IN_REVIEW", "APPROVED"):
        run = RunState.HANDING_OFF
    else:
        run = {"DONE": RunState.COMPLETED, "FAILED": RunState.FAILED, "CANCELLED": RunState.CANCELLED}[state]
    return SwarmTaskSnapshot(task_id, state, RUN_SUPERSTATE[run], run, wait, revision_of(store, task_id))


def _holder(task: dict[str, Any]) -> str | None:
    holder = task["assigned_to"] or task["agent_id"]
    return None if holder is None else str(holder)


def send(plane: Plane, task_id: str, event: str, *, actor: Actor, revision: int) -> SwarmTaskSnapshot:
    """Apply one chart event for the lane lease holder, at the transition revision the sender saw."""
    if event not in CHART:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown chart event {event!r}")
    ident(actor.principal, "principal")
    target = CHART[event][0]
    with plane.tx():
        task = plane.store.get(task_id)
        current = revision_of(plane.store, task_id)
        if revision != current:
            raise SwarmError(ErrorCode.E_CONTRACT, f"stale event for {task_id}: revision {revision}, task is at {current}")
        holder = _holder(task)
        if holder is not None and holder != actor.principal:
            raise SwarmError(ErrorCode.E_POLICY, f"{actor.principal} does not hold the lane lease of {task_id}")
        if holder is None and event != "CLAIM":
            raise SwarmError(ErrorCode.E_POLICY, f"{task_id} has no lane lease holder; only CLAIM is accepted")
        why = refusal(task["state"], target, deps_ok=not _blocking(plane.store, task["depends_on"]))
        if why:
            raise SwarmError(ErrorCode.E_CONTRACT, f"chart refuses {event} for {task_id}: {why}")
        if event == "CLAIM":
            plane.store.update(task_id, assigned_to=actor.principal)
        plane.store.transition(task_id, target, actor=actor.principal, reason=f"chart:{event}")
        plane.emit("swarm.task.transitioned", {"task_id": task_id, "event": event, "from": task["state"], "to": target,
                                               "revision": current + 1},
                   correlation_id=task["correlation_id"], task_id=task_id)
    return project(plane.store, task_id)


def _fresh(min_transitions: int) -> dict[str, Any]:
    return {"last_id": 0, "states": {}, "folded": 0, "dropped": 0, "divergences": [], "diverged_total": 0,
            "min_transitions": min_transitions}


def start(plane: Plane, *, actor: Actor, min_transitions: int = DEFAULT_SOAK) -> Record:
    """Begin shadow mode (idempotent)."""
    if not actor.human:
        raise SwarmError(ErrorCode.E_POLICY, "only a human operates the chart switch")
    if isinstance(min_transitions, bool) or not isinstance(min_transitions, int) or min_transitions < 1:
        raise SwarmError(ErrorCode.E_INPUT, "min_transitions must be a positive integer")
    return plane.create(FEATURE, CHART_KEY, _fresh(min_transitions))


def fold(plane: Plane) -> Record:
    """Fold transitions written since the last call. Never blocks or changes a task write."""
    with plane.tx():
        record = plane.require(FEATURE, CHART_KEY)
        if record.state == "authoritative":
            return record
        data = record.data
        states: dict[str, str] = data["states"]
        rows = plane.store.conn.execute(
            "SELECT t.id, t.task_id, t.from_state, t.to_state, k.depends_on, k.correlation_id FROM transitions t"
            " LEFT JOIN tasks k ON k.task_id=t.task_id WHERE t.id>? ORDER BY t.id", (data["last_id"],)).fetchall()
        if not rows:
            return _settle_state(plane, record)
        def take(row: tuple[Any, ...]) -> None:
            row_id, task_id, from_state, to_state, depends_on, correlation_id = row
            data["last_id"] = row_id
            try:
                if from_state is not None:
                    deps_ok = all(states.get(d) in SATISFIED_STATES for d in _json_list(depends_on))
                    why = refusal(from_state, to_state, deps_ok=deps_ok)
                    if why:
                        divergence = SwarmChartDivergence(task_id, row_id, from_state, to_state, why)
                        data["diverged_total"] += 1
                        data["divergences"] = [*data["divergences"], vars(divergence)][-MAX_ITEMS:]
                        plane.emit("swarm.task.diverged", dict(vars(divergence)), correlation_id=correlation_id,
                                   task_id=task_id)
                states[task_id] = to_state
                data["folded"] += 1
            except Exception:  # noqa: BLE001 - shadow: the table already stands; the drop is counted and blocks promotion
                data["dropped"] += 1

        each(take, rows)
        if len(states) > MAX_ITEMS * 4:  # bound the persisted blob: forget non-satisfied terminal states
            for tid in [t for t, s in list(states.items()) if s in ("CANCELLED", "FAILED", "ESCALATED")]:
                del states[tid]
        return _settle_state(plane, plane.save(record))


def _json_list(raw: str | None) -> list[str]:
    value = json.loads(raw or "[]")
    if not isinstance(value, list):
        raise ValueError("depends_on is not a list")
    return value


def _settle_state(plane: Plane, record: Record) -> Record:
    data = record.data
    if record.state == "shadow" and data["diverged_total"]:
        return plane.move(record, "diverged", actor="chart")
    if record.state == "shadow" and not data["dropped"] and data["folded"] >= data["min_transitions"]:
        return plane.move(record, "equivalent", actor="chart")
    return record


def _still_refused(store: TaskStore) -> bool:
    states: dict[str, str] = {}
    rows = store.conn.execute(
        "SELECT t.task_id, t.from_state, t.to_state, k.depends_on FROM transitions t"
        " LEFT JOIN tasks k ON k.task_id=t.task_id ORDER BY t.id")
    def refused(row: tuple[Any, ...]) -> bool:
        task_id, from_state, to_state, depends_on = row
        if from_state is not None and refusal(
                from_state, to_state, deps_ok=all(states.get(d) in SATISFIED_STATES for d in _json_list(depends_on))):
            return True
        states[task_id] = to_state
        return False

    if any(map(refused, rows)):
        return True
    return False


def replay(plane: Plane, *, actor: Actor) -> Record:
    """After the chart or table was corrected: a clean replay of every stored transition returns to shadow."""
    if not actor.human:
        raise SwarmError(ErrorCode.E_POLICY, "only a human operates the chart switch")
    with plane.tx():
        record = plane.require(FEATURE, CHART_KEY)
        if record.state != "diverged":
            raise SwarmError(ErrorCode.E_CONTRACT, f"replay applies to a diverged chart, not {record.state}")
        if _still_refused(plane.store):
            raise SwarmError(ErrorCode.E_CONTRACT, "replay still diverges; correct the chart or the table first")
        record.data = _fresh(record.data["min_transitions"])
        plane.move(record, "shadow", actor=actor.principal)
        return fold(plane)


def enable(plane: Plane, *, actor: Actor) -> Record:
    """The owner switch: enforcement on, only from a chart that has proven equivalent on everything stored."""
    if not actor.human:
        raise SwarmError(ErrorCode.E_POLICY, "enforcement is an operator switch; a human must enable it")
    with plane.tx():
        record = fold(plane)
        if record.state != "equivalent" or record.data["diverged_total"] or record.data["dropped"]:
            raise SwarmError(ErrorCode.E_POLICY, f"chart is not equivalent (state {record.state})")
        # Replace any guard left by an earlier enable: CREATE ... IF NOT EXISTS would silently
        # keep a stale chart definition while the Python guard follows the current one.
        plane.store.conn.execute("DROP TRIGGER IF EXISTS dp_chart_guard")
        plane.store.conn.execute(_guard_trigger())
        return plane.move(record, "authoritative", actor=actor.principal)


def _quoted(values: Iterable[str]) -> str:
    return ",".join(f"'{value.replace(chr(39), chr(39) * 2)}'" for value in sorted(values))


def _guard_trigger() -> str:
    """`refusal` as a trigger on the Task Store, so writers outside this process (`gsd_engine`, gsd-server) obey an
    authoritative chart too."""
    legal = " OR ".join(f"(NEW.state='{target}' AND OLD.state IN ({_quoted(sources)}))"
                        for target, sources in CHART.values())
    waiting = (f"(NEW.state IN ({_quoted(_NEEDS_DEPS)}) AND OLD.state<>'CHANGES_REQUESTED' AND EXISTS("
               "SELECT 1 FROM json_each(NEW.depends_on) d LEFT JOIN tasks k ON k.task_id=d.value"
               f" WHERE k.state IS NULL OR k.state NOT IN ({_quoted(SATISFIED_STATES)})))")
    return ("CREATE TRIGGER IF NOT EXISTS dp_chart_guard BEFORE UPDATE OF state ON tasks"
            " WHEN NEW.state<>OLD.state AND EXISTS(SELECT 1 FROM dp_records WHERE"
            f" feature='{FEATURE}' AND key='{CHART_KEY}' AND state='authoritative')"
            f" AND (NOT ({legal}) OR {waiting})"
            f" BEGIN SELECT RAISE(ABORT, '{FEATURE}: the authoritative chart refuses this transition'); END")


def guard(store: TaskStore, task: dict[str, Any], to_state: str) -> None:
    """Called by TaskStore.transition while the chart is authoritative."""
    why = refusal(task["state"], to_state, deps_ok=not _blocking(store, task["depends_on"]))
    if why:
        raise SwarmError(ErrorCode.E_CONTRACT, f"chart refuses {task['task_id']}: {why}", task_id=task["task_id"])
