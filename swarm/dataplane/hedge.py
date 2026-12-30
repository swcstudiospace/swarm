"""CF-SWARM-16: race a second attempt against a stalled critical task and let exactly one win."""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..gates import validate_verdict
from ..taskstore import TaskStore
from . import budget
from ..continuum.kernel import each
from .core import Actor, Plane, Record, ident

FEATURE = "CF-SWARM-16"
PRIMARY = "primary"
_MIN_SAMPLES = 3


@dataclass(frozen=True)
class SwarmHedge:
    task_id: str
    state: str
    attempts: tuple[str, ...]
    winner: str | None


@dataclass(frozen=True)
class SwarmHedgeCancel:
    task_id: str
    attempt_id: str


def _settle_budget(plane: Plane, task_id: str, attempt_id: str, *, release: bool) -> None:
    """Charge a winning hedge's reservation, or give a losing hedge's back.

    A hedge reservation settles/releases once. The primary's is keyed by attempt and rework number, never by
    hedge id: releasing a failed primary here is a no-op (`budget.reconcile` settles it, as the attempt started)."""
    record = plane.get(budget.FEATURE, plane.store.get(task_id)["correlation_id"])
    if record is None:
        return
    if release:
        budget.release(plane, record.key, f"{task_id}:{attempt_id}")
    else:
        budget.settle(plane, record.key, f"{task_id}:{attempt_id}")


def _primary_won(plane: Plane, task_id: str, raced: int) -> None:
    """The primary won the race for task attempt `raced`: charge its reservation, give every hedge's back."""
    record = plane.get(budget.FEATURE, plane.store.get(task_id)["correlation_id"])
    if record is None:
        return

    def close(item: tuple[str, dict[str, Any]]) -> None:
        key, reservation = item
        if reservation["task_id"] != task_id:
            return
        if key.startswith(f"{task_id}:hedge-"):
            budget.release(plane, record.key, key)
        elif reservation["attempt"] <= raced:
            budget.settle(plane, record.key, key)

    each(close, list(record.data["reservations"].items()))


def _view(record: Record) -> SwarmHedge:
    return SwarmHedge(record.key, record.state, tuple(record.data["attempts"]), record.data.get("winner"))


def _durations(plane: Plane, capability: str) -> list[float]:
    rows = plane.store.conn.execute(
        "SELECT MAX(CASE WHEN t.to_state='IN_REVIEW' THEN t.ts END) - MIN(CASE WHEN t.to_state='IN_PROGRESS' THEN t.ts END)"
        " FROM transitions t JOIN tasks k ON k.task_id=t.task_id WHERE k.capability=? GROUP BY t.task_id", (capability,))
    return [float(r[0]) for r in rows if r[0] is not None and r[0] >= 0]


def expected_seconds(plane: Plane, task: dict[str, Any]) -> float:
    """Median of finished attempts of the capability, else the task's own wall budget."""
    samples = _durations(plane, task["capability"])
    if len(samples) >= _MIN_SAMPLES:
        return statistics.median(samples)
    return float(task["budget"].get("max_wall_s") or 1800)


def critical(plane: Plane, task: dict[str, Any]) -> bool:
    """P0, or on a longest dependency chain of its run."""
    if task["priority"] == "P0":
        return True
    deps = {t["task_id"]: t["depends_on"] for t in plane.store.list(correlation_id=task["correlation_id"])}
    children: dict[str, list[str]] = {tid: [] for tid in deps}
    each(lambda edge: children.get(edge[1], []).append(edge[0]),
         ((tid, parent) for tid, parents in deps.items() for parent in parents))

    def longest(node: str, edges: dict[str, list[str]], memo: dict[str, int]) -> int:
        if node not in memo:
            memo[node] = 0  # a cycle contributes nothing instead of recursing forever
            memo[node] = 1 + max((longest(n, edges, memo) for n in edges.get(node, []) if n in edges), default=0)
        return memo[node]

    up: dict[str, int] = {}
    down: dict[str, int] = {}
    total = max(longest(t, deps, up) for t in deps)
    return longest(task["task_id"], deps, up) + longest(task["task_id"], children, down) - 1 == total


def start(plane: Plane, task_id: str, *, actor: Actor, agent_id: str, worktree: str | Path) -> SwarmHedge | None:
    """single -> racing, or None when the task is not late and critical or budget or isolation is unavailable.
    Only the task's own agent, the orchestrator or a human races it."""
    ident(agent_id, "agent_id")
    path = Path(worktree).resolve()
    with plane.tx():
        task = plane.store.get(task_id)
        if not (actor.human or actor.principal in ("A01", task["assigned_to"] or task["agent_id"])):
            raise SwarmError(ErrorCode.E_POLICY, "only the task's agent, the orchestrator or a human starts a hedge")
        record = plane.get(FEATURE, task_id)
        if record is not None and record.state == "racing":
            return _view(record)
        if record is not None and record.state == "cancelled":
            # A settled-and-acked race is over for this attempt, not for the task: reopen as single so a
            # later attempt of the same task can be hedged again (winner/cancel belong to the old race).
            record.data.pop("winner", None)
            record.data.pop("cancel", None)
            plane.move(record, "single", actor=actor.principal)
        row = plane.store.conn.execute("SELECT MAX(ts) FROM transitions WHERE task_id=? AND to_state='IN_PROGRESS'",
                                       (task_id,)).fetchone()
        if task["state"] != "IN_PROGRESS" or row[0] is None or (record is not None and record.state != "single"):
            return None
        if plane.now() - row[0] <= expected_seconds(plane, task) or not critical(plane, task):
            return None
        used = [a["worktree"] for a in record.data["attempts"].values()] if record else []
        primary = task["notes_json"].get("worktree")
        if primary:
            used.append(str(Path(primary).resolve()))
        if not (path / ".git").exists() or str(path) in used:
            return None
        ordinal = (record.data["ordinal"] if record else 0) + 1
        attempt_id = f"hedge-{ordinal}"
        run_id = task["correlation_id"]
        if plane.get(budget.FEATURE, run_id) is not None:
            tokens = int(task["budget"].get("max_tokens") or budget.DEFAULT_TASK_TOKENS)
            # The hedge is a new attempt of this task, not the already-started primary one:
            # reserving under the primary's attempt number reads as "started" to the budget,
            # so a hedge that never ran could neither be released nor escape being settled.
            if not budget.reserve(plane, run_id, f"{task_id}:{attempt_id}", tokens, task_id=task_id,
                                  attempt=task["attempt"] + 1).admitted:
                return None
        record = plane.create(FEATURE, task_id, {"ordinal": 0, "attempts": {}})
        record.data["ordinal"] = ordinal
        # each race has its own primary session: nothing recorded about an earlier one applies to it
        record.data["task_attempt"] = task["attempt"]
        record.data["failed"] = [a for a in record.data.get("failed", []) if a != PRIMARY]
        record.data["attempts"] = {
            PRIMARY: {"agent": task["assigned_to"] or task["agent_id"],
                      "worktree": str(Path(primary).resolve()) if primary else ""},
            attempt_id: {"agent": agent_id, "worktree": str(path)}}
        plane.move(record, "racing", actor=actor.principal)
        plane.emit("swarm.hedge.started", {"task_id": task_id, "attempt_id": attempt_id, "agent": agent_id},
                   correlation_id=run_id, task_id=task_id)
    return _view(record)


def passed(plane: Plane, task_id: str, attempt_id: str, envelope: dict[str, Any]) -> SwarmHedge:
    """Settle on the first attempt with a signed passing gate verdict naming it; later passes change nothing."""
    verdict = validate_verdict(envelope)
    if verdict["task_id"] != task_id or verdict.get("attempt_id") != attempt_id or verdict["verdict"] != "pass":
        raise SwarmError(ErrorCode.E_POLICY, "settling needs a passing verdict signed for this attempt")
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        if record.state == "racing":
            if attempt_id not in record.data["attempts"]:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown attempt {attempt_id}")
            record.data["winner"] = attempt_id
            record.data["cancel"] = [a for a in record.data["attempts"] if a != attempt_id]
            plane.move(record, "settled", actor=str(envelope["source"]))
            if attempt_id == PRIMARY:
                _primary_won(plane, task_id, record.data["task_attempt"])
            else:
                _settle_budget(plane, task_id, attempt_id, release=False)
            plane.emit("swarm.hedge.settled", {"task_id": task_id, "winner": attempt_id}, task_id=task_id)
    return _view(record)


def superseded(plane: Plane, task_id: str, attempt_id: str, *, actor: Actor) -> SwarmHedge:
    """Settle a race the hedge won in the runner: record the winner, keep the primary attempt for its cancel ack."""
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        if record.state == "racing":
            if attempt_id not in record.data["attempts"]:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown attempt {attempt_id}")
            record.data["winner"] = attempt_id
            record.data["cancel"] = [a for a in record.data["attempts"] if a != attempt_id]
            plane.move(record, "settled", actor=actor.principal)
            _settle_budget(plane, task_id, attempt_id, release=False)
            plane.emit("swarm.hedge.settled", {"task_id": task_id, "winner": attempt_id}, task_id=task_id)
    return _view(record)


def cancels(plane: Plane, task_id: str) -> list[SwarmHedgeCancel]:
    """Cancellations the losing attempts have not acknowledged yet."""
    record = plane.require(FEATURE, task_id)
    return [SwarmHedgeCancel(task_id, a) for a in record.data.get("cancel", [])]


def acknowledge_cancel(plane: Plane, task_id: str, attempt_id: str, *, actor: Actor) -> SwarmHedge:
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        if attempt_id in record.data.get("cancel", []):
            if actor.principal != record.data["attempts"][attempt_id]["agent"]:
                raise SwarmError(ErrorCode.E_POLICY, "only the losing attempt acknowledges its cancellation")
            record.data["cancel"].remove(attempt_id)
            if record.state == "settled" and not record.data["cancel"]:
                plane.move(record, "cancelled", actor=actor.principal)
            else:
                plane.save(record)
    return _view(record)


def failed(plane: Plane, task_id: str, attempt_id: str, *, actor: Actor) -> SwarmHedge:
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        attempt = record.data["attempts"].get(attempt_id)
        if record.state == "racing" and attempt is not None:
            if not actor.human and actor.principal != attempt["agent"]:
                raise SwarmError(ErrorCode.E_POLICY, "only the attempt's agent reports its failure")
            del record.data["attempts"][attempt_id]
            record.data["failed"] = [*record.data.get("failed", []), attempt_id]
            plane.move(record, "single", actor=actor.principal)
            _settle_budget(plane, task_id, attempt_id, release=True)
    return _view(record)


def adopt_branch(store: TaskStore, task: dict[str, Any], branch: str, worktree: Path) -> None:
    """Point the task, and every join that merges its branch, at the winning attempt's branch. Call it in the
    transaction that applies the winner's result."""
    old = task["notes_json"].get("branch")
    store.set_notes(task["task_id"], branch=branch, worktree=str(worktree))
    each(lambda join: store.set_notes(join["task_id"], merge_branches=[
        branch if name == old else name for name in join["notes_json"]["merge_branches"]]),
        [t for t in store.list(correlation_id=task["correlation_id"])
         if old in (t["notes_json"].get("merge_branches") or [])])


def may_merge(plane: Plane, task_id: str, attempt_id: str) -> bool:
    record = plane.get(FEATURE, task_id)
    if record is None:
        return True
    if record.state == "racing":
        return False
    raced = record.data.get("task_attempt")
    if attempt_id == PRIMARY and raced is not None and plane.store.get(task_id)["attempt"] > raced:
        return True  # a race decides only the task attempt it ran for
    if record.state == "single":
        return attempt_id not in record.data.get("failed", [])
    return bool(attempt_id == record.data["winner"])
