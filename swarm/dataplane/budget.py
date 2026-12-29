"""CF-SWARM-14: a token budget per run, enforced while it runs.

Admission reserves tokens inside one write transaction, so two admissions cannot both take the last of a budget.
`swarm_run.select_batch` calls `admit`; a finished reservation is charged in full unless usage was reported.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from .core import Actor, Plane, Record, each, ident, number

FEATURE = "CF-SWARM-14"
DEFAULT_TASK_TOKENS = 200_000


@dataclass(frozen=True)
class SwarmBudget:
    run_id: str
    state: str
    limit: int
    spent: int
    reserved: int


@dataclass(frozen=True)
class SwarmBudgetDecision:
    admitted: bool
    state: str
    reason: str


def _reserved(data: dict[str, Any]) -> int:
    return sum(r["tokens"] for r in data["reservations"].values())


def _tokens(value: object, name: str, *, minimum: int = 0) -> int:
    return int(number(value, name, minimum=minimum))


def view(plane: Plane, run_id: str) -> SwarmBudget:
    record = plane.require(FEATURE, run_id)
    d = record.data
    return SwarmBudget(run_id, record.state, d["limit"], d["spent"], _reserved(d))


def set_limit(plane: Plane, run_id: str, limit: int, *, actor: Actor, soft_fraction: float = 0.8) -> SwarmBudget:
    """Only a human sets or raises a limit."""
    if not actor.human:
        raise SwarmError(ErrorCode.E_POLICY, "only a human sets a budget limit")
    tokens = _tokens(limit, "limit", minimum=1)
    soft = number(soft_fraction, "soft_fraction")
    if not 0 < soft <= 1:
        raise SwarmError(ErrorCode.E_INPUT, "soft_fraction must be in (0, 1]")
    with plane.tx():
        record = plane.create(FEATURE, ident(run_id, "run_id"), {"limit": tokens, "soft": soft, "spent": 0, "reservations": {}})
        record.data.update(limit=tokens, soft=soft)
        if record.state == "exhausted" and record.data["spent"] < tokens:
            plane.move(record, "within", actor=actor.principal)
        _evaluate(plane, plane.save(record))
    return view(plane, run_id)


def _evaluate(plane: Plane, record: Record, demand: int = 0) -> None:
    """Walk the chart to where the committed and demanded totals put the budget."""
    data = record.data
    limit, spent = data["limit"], data["spent"]
    committed, soft = spent + _reserved(data), limit * data["soft"]
    full = spent >= limit

    def warn() -> None:
        plane.move(record, "warning", actor="budget")
        plane.emit("swarm.budget.warning", {"run_id": record.key, "committed": committed, "limit": limit},
                   correlation_id=record.key)

    if record.state == "within" and (committed + demand > soft or full):
        warn()
    if record.state == "warning" and (committed + demand > limit or full):
        plane.move(record, "throttled", actor="budget")
    if record.state == "warning" and not demand and committed < soft and not full:
        plane.move(record, "within", actor="budget")
    if record.state == "throttled":
        if full:
            plane.move(record, "exhausted", actor="budget")
            plane.emit("swarm.budget.exhausted", {"run_id": record.key, "spent": spent, "limit": limit},
                       correlation_id=record.key)
        elif not demand and committed < soft:
            plane.move(record, "within", actor="budget")


def reserve(plane: Plane, run_id: str, key: str, tokens: int, *, task_id: str, attempt: int, hedge: bool = False) -> SwarmBudgetDecision:
    amount = _tokens(tokens, "tokens", minimum=1)
    ident(key, "reservation key")
    with plane.tx():
        record = plane.require(FEATURE, run_id)
        data = record.data
        if key in data["reservations"]:
            return SwarmBudgetDecision(True, record.state, "already reserved")
        fits = record.state != "exhausted" and data["spent"] + _reserved(data) + amount <= data["limit"]
        if not fits:
            # A refused reservation mutates nothing: evaluating with its demand would walk the chart
            # to warning/throttled for work that was never admitted, and throttled only relaxes when
            # no demand is presented, so the run would stay throttled on a hedge that never ran.
            return SwarmBudgetDecision(False, record.state, "deferred: budget would be exceeded")
        data["reservations"][key] = {"task_id": task_id, "attempt": attempt, "tokens": amount, **({"hedge": True} if hedge else {})}
        plane.save(record)
        _evaluate(plane, record, 0)
        return SwarmBudgetDecision(True, record.state, "reserved")


def settle(plane: Plane, run_id: str, key: str, used: int | None = None) -> SwarmBudget:
    """Turn a reservation into spend; a missing usage report charges the whole reservation."""
    with plane.tx():
        record = plane.require(FEATURE, run_id)
        reservation = record.data["reservations"].pop(key, None)
        if reservation is not None:
            record.data["spent"] += reservation["tokens"] if used is None else _tokens(used, "used")
            _evaluate(plane, plane.save(record))
    return view(plane, run_id)


def release(plane: Plane, run_id: str, key: str) -> SwarmBudget:
    """Give back a reservation whose attempt never started."""
    with plane.tx():
        record = plane.require(FEATURE, run_id)
        reservation = record.data["reservations"].get(key)
        if reservation is not None:
            if _started(plane, reservation):
                raise SwarmError(ErrorCode.E_POLICY, "a started attempt is settled, not released")
            del record.data["reservations"][key]
            _evaluate(plane, plane.save(record))
    return view(plane, run_id)


def _started(plane: Plane, reservation: dict[str, Any]) -> bool:
    if reservation.get("hedge"):
        return False  # a hedge is not a task attempt; a later retry must not make it unreleasable
    row = plane.store.conn.execute("SELECT attempt FROM tasks WHERE task_id=?", (reservation["task_id"],)).fetchone()
    return row is not None and row[0] >= reservation["attempt"]


def release_task(plane: Plane, run_id: str, task_id: str, attempt: int, rework_loops: int) -> None:
    """Release a never-started reservation for a deferred task, under either attempt keying."""
    for key in (f"{task_id}:{attempt}:{rework_loops}", f"{task_id}:{attempt + 1}:{rework_loops}"):
        try:
            release(plane, run_id, key)
        except SwarmError:
            pass


def reconcile(plane: Plane, run_id: str) -> None:
    """Settle reservations whose task left the running states; release those cancelled before starting."""
    with plane.tx():
        record = plane.require(FEATURE, run_id)
        def reconcile(item: tuple[str, dict[str, Any]]) -> None:
            key, reservation = item
            row = plane.store.conn.execute("SELECT state FROM tasks WHERE task_id=?", (reservation["task_id"],)).fetchone()
            state = None if row is None else row[0]
            if state in ("CLAIMED", "IN_PROGRESS"):
                return
            if _started(plane, reservation):
                settle(plane, run_id, key)
            elif state in (None, "CANCELLED", "ESCALATED", "DONE", "CREATED", "VALIDATED", "PLANNED", "RETRY"):
                release(plane, run_id, key)  # never started: a deferred reservation must not hold tokens

        each(reconcile, list(record.data["reservations"].items()))


def admit(plane: Plane, task: dict[str, Any]) -> str | None:
    """Why `task` must wait for budget, or None. A run without a limit is not governed."""
    run_id = task["correlation_id"]
    with plane.tx():
        if plane.get(FEATURE, run_id) is None:
            return None
        reconcile(plane, run_id)
        attempt = task["attempt"] if task["state"] == "IN_PROGRESS" else task["attempt"] + 1
        tokens = int(task["budget"].get("max_tokens") or DEFAULT_TASK_TOKENS)
        decision = reserve(plane, run_id, f"{task['task_id']}:{attempt}:{task['rework_loops']}", tokens,
                           task_id=task["task_id"], attempt=attempt)
    return None if decision.admitted else "budget:deferred"
