"""CF-SWARM-01: one statechart for a task and its run projection, shadowing the Task Store table.

The chart's edges and run projection are read from `continuum/charts/task.chart.json`, the data the XState chart is built
from; this module names the events. It also refuses
combinations the table cannot see (a lease or a running session on a task whose dependencies are not satisfied).
Shadow mode folds the store's transition
ledger and only records; enforcement starts when a human moves the chart to `authoritative`.
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..lifecycle import WAIT_KIND_OF_STATE, WAIT_KIND_STATES, RunState
from ..taskstore import SATISFIED_STATES, TaskStore
from ..waiting import explain_task
from .core import MAX_ITEMS, Actor, Plane, Record, each, ident
from .schema import installed

FEATURE = "CF-SWARM-01"
CHART_KEY = "chart"
DEFAULT_SOAK = 50

_CHART_FILE = Path(__file__).parent.parent / "continuum" / "charts" / "task.chart.json"
_CHART = json.loads(_CHART_FILE.read_text(encoding="utf-8"))
CHART_VERSION = str(_CHART["version"])
#: source state -> legal target states
_EDGES: dict[str, list[str]] = _CHART["transitions"]
#: task state -> run state, before dependency and foreign waits are considered
_RUN_OF: dict[str, RunState] = {state: RunState(run) for state, run in _CHART["runStates"].items()}

#: event -> (target state, legal source states)
CHART: dict[str, tuple[str, frozenset[str]]] = {
    event: (target, frozenset(source for source, targets in _EDGES.items() if target in targets))
    for event, target in (
        ("VALIDATE", "VALIDATED"),
        ("PLAN", "PLANNED"),
        ("CLAIM", "CLAIMED"),
        ("START", "IN_PROGRESS"),
        ("SUBMIT", "IN_REVIEW"),
        ("REQUEST_CHANGES", "CHANGES_REQUESTED"),
        ("APPROVE", "APPROVED"),
        ("COMPLETE", "DONE"),
        ("BLOCK", "BLOCKED"),
        ("FAIL", "FAILED"),
        ("RETRY", "RETRY"),
        ("ESCALATE", "ESCALATED"),
        ("CANCEL", "CANCELLED"),
    )
}
_EVENT_OF_TARGET = {target: event for event, (target, _sources) in CHART.items()}
_NEEDS_DEPS = frozenset({"CLAIMED", "IN_PROGRESS"})
_QUEUED = frozenset(state for state, run in _RUN_OF.items() if run is RunState.QUEUED)
_LIVE = frozenset({"CLAIMED", "IN_PROGRESS"})

RUN_SUPERSTATE: dict[RunState, str] = {
    RunState.QUEUED: "queued", RunState.WAITING_DEPENDENCY: "waiting", RunState.WAITING_INPUT: "waiting",
    RunState.STARTING: "active", RunState.RUNNING: "active", RunState.HANDING_OFF: "review",
    RunState.COMPLETED: "finished", RunState.FAILED: "finished", RunState.CANCELLED: "finished",
    RunState.WAITING_REALM: "waiting", RunState.WAITING_FOREIGN: "waiting", RunState.WAITING_BUS: "waiting",
    RunState.WAITING_PLANE: "waiting",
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


def _offered_to_realm(store: TaskStore, task_id: str) -> bool:
    """A live CF-SWARM-09 offer: a realm holds the task."""
    return installed(store.conn) and store.conn.execute(
        "SELECT 1 FROM dp_records WHERE feature='CF-SWARM-09' AND state IN ('offered','accepted','running')"
        " AND json_extract(data,'$.task_id')=?", (task_id,)).fetchone() is not None


_PLANE_DONE = frozenset({"ready", "completed", "complete", "done", "resolved", "up", "available"})


def _lease_expired(value: Any, now: float) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return float(value) <= now
    if isinstance(value, str):
        try:
            return float(value) <= now
        except ValueError:
            try:
                from datetime import datetime

                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() <= now
            except ValueError:
                return False
    return False


def _stale_wait(task: dict[str, Any], found: dict[str, Any], now: float) -> bool:
    """A wait note whose own evidence says the wait is over: an expired foreign lease, or a plane no longer waiting."""
    kind = found["kind"]
    if kind == "foreign":
        return _lease_expired(found.get("lease_expires_at"), now)
    if kind == "plane":
        return str((task["notes_json"].get("plane_wait") or {}).get("state") or "").lower() in _PLANE_DONE
    return False


def _external_wait(store: TaskStore, task: dict[str, Any]) -> str | None:
    """The wait kind another project holds the task in (realm, foreign, bus, plane), from the producers' records.

    Note records outlive their wait, so they explain only a BLOCKED task (and, for a realm child graph, a live one);
    a stale foreign/plane note (expired lease, finished plane) is dropped here and the next evidence wins, since
    only bus_wait has a clearer at its producer."""
    state = task["state"]
    if state in _LIVE and _offered_to_realm(store, task["task_id"]):
        return "realm"
    if state != "BLOCKED" and state not in _LIVE:
        return None
    now = time.time()
    found = explain_task(task, now_s=now)
    if found is not None and _stale_wait(task, found, now):
        drop = "foreign_wait" if found["kind"] == "foreign" else "plane_wait"
        trimmed = {**task, "notes_json": {k: v for k, v in task["notes_json"].items() if k != drop}}
        found = explain_task(trimmed, now_s=now)
    if found is None or (state in _LIVE and found["kind"] != "realm"):
        return None
    return str(found["kind"])


def project(store: TaskStore, task_id: str) -> SwarmTaskSnapshot:
    """Run projection and task superstate from one function, so they cannot disagree."""
    task = store.get(task_id)
    state = task["state"]
    run = _RUN_OF[state]
    wait: SwarmWaitReason | None = None
    blocking = _blocking(store, task["depends_on"]) if state in _QUEUED else ()
    if blocking:
        run, wait = RunState.WAITING_DEPENDENCY, SwarmWaitReason("dependency", blocking)
    elif (kind := _external_wait(store, task)) is not None:
        run, wait = WAIT_KIND_STATES[kind], SwarmWaitReason(kind)
    elif run in WAIT_KIND_OF_STATE:
        wait = SwarmWaitReason(WAIT_KIND_OF_STATE[run])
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
            "min_transitions": min_transitions, "chart_version": CHART_VERSION, "snapshots": {}}


def _actor_key(task_id: str) -> str:
    return f"task:{task_id}"


def _forget_actors(plane: Plane, record: Record | None = None) -> None:
    """Drop the appended actor transitions and any snapshots they judged; a refold from the start rewrites both.

    Clearing snapshots here matters on a chart-version bump: an untouched or deleted task would otherwise keep
    a snapshot judged by the old chart indefinitely. The caller's record is cleared in place (its next
    save/move persists it); without one, the stored record is cleared and saved."""
    plane.store.conn.execute("DELETE FROM dp_transitions WHERE feature=? AND key<>?", (FEATURE, CHART_KEY))
    if record is None:
        record = plane.get(FEATURE, CHART_KEY)
        if record is not None and record.data.get("snapshots"):
            record.data["snapshots"] = {}
            plane.save(record)
    elif record.data.get("snapshots"):
        record.data["snapshots"] = {}


def restore(plane: Plane, task_id: str) -> dict[str, Any] | None:
    """The persisted chart snapshot of one task's actor, or None before its first fold."""
    record = plane.get(FEATURE, CHART_KEY)
    snapshot = None if record is None else record.data.get("snapshots", {}).get(task_id)
    return None if snapshot is None else dict(snapshot)


def ensure_shadow(plane: Plane) -> Record:
    """SWARM_STATECHART=shadow: the operator's environment starts the shadow, so no `chart.start` is needed."""
    return plane.create(FEATURE, CHART_KEY, _fresh(DEFAULT_SOAK))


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
        if data.setdefault("chart_version", CHART_VERSION) != CHART_VERSION:
            _forget_actors(plane, record)  # another chart judged these: fold the whole ledger again
            data = record.data = _fresh(data["min_transitions"])
        states: dict[str, str] = data["states"]
        snapshots: dict[str, dict[str, Any]] = data.setdefault("snapshots", {})
        touched: dict[str, None] = {}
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
                    try:  # separate from validation: an append failure must not lose this row's folded count
                        plane.store.conn.execute(
                            "INSERT INTO dp_transitions (feature, key, from_state, to_state, actor, ts) VALUES (?,?,?,?,?,?)",
                            (FEATURE, _actor_key(task_id), from_state, to_state, "chart", plane.now()))
                    except Exception:  # noqa: BLE001 - duplicate/constraint on the append is idempotent here
                        pass
                if depends_on is not None:  # a deleted task has no actor left to snapshot
                    touched[task_id] = None
                states[task_id] = to_state
                data["folded"] += 1
            except Exception:  # noqa: BLE001 - shadow: the table already stands; the drop is counted and blocks promotion
                data["dropped"] += 1

        def snap(task_id: str) -> None:
            try:
                seen = project(plane.store, task_id)
                snapshots[task_id] = {
                    "state": seen.state, "run_state": seen.run_state.value, "revision": seen.revision,
                    "wait_kind": None if seen.wait_reason is None else seen.wait_reason.kind,
                    "chart_version": CHART_VERSION}
            except Exception:  # noqa: BLE001 - shadow: counted like any other drop
                data["dropped"] += 1

        each(take, rows)
        each(snap, touched)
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
        _forget_actors(plane, record)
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
