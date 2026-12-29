"""CF-SWARM-04: supervise a workpool's children with a restart strategy and a restart budget per window."""
from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..workpool import TERMINAL_STATES
from ..workpool_runtime import LaneTask, PoolRunResult, WorkpoolRuntime
from .core import Actor, Plane, Record, each, ident, number, text

FEATURE = "CF-SWARM-04"
STRATEGIES = ("one_for_one", "one_for_all", "rest_for_one", "escalate")
SwarmRestartStrategy = str


@dataclass(frozen=True)
class SwarmSupervisorNode:
    pool_id: str
    state: str
    strategy: SwarmRestartStrategy
    epochs: dict[str, int]
    awaiting: tuple[str, ...]
    results: dict[str, str]


def _view(record: Record) -> SwarmSupervisorNode:
    children = record.data["children"]
    return SwarmSupervisorNode(
        record.key, record.state, record.data["strategy"], {c: v["epoch"] for c, v in children.items()},
        tuple(c for c, v in children.items() if v["status"] == "awaiting"),
        {c: v["result"] for c, v in children.items() if v["status"] == "done"})


def supervise(plane: Plane, pool_id: str, *, actor: Actor, strategy: SwarmRestartStrategy = "one_for_one",
              max_restarts: int = 3, window_s: float = 600) -> SwarmSupervisorNode:
    """The calling coordinator takes charge of an existing workpool's lanes (idempotent)."""
    if strategy not in STRATEGIES:
        raise SwarmError(ErrorCode.E_INPUT, f"strategy must be one of {STRATEGIES}")
    if isinstance(max_restarts, bool) or not isinstance(max_restarts, int) or max_restarts < 0:
        raise SwarmError(ErrorCode.E_INPUT, "max_restarts must be a non-negative integer")
    number(window_s, "window_s", minimum=1)
    pool = plane.store.get_workpool(ident(pool_id, "pool_id"))
    if pool is None or not pool.lanes:
        raise SwarmError(ErrorCode.E_INPUT, f"no workpool {pool_id!r} with lanes")
    record = plane.create(FEATURE, pool_id, {
        "coordinator": ident(actor.principal, "principal"), "strategy": strategy, "max_restarts": max_restarts,
        "window_s": window_s, "restarts": [],
        "children": {c: {"epoch": 1, "ordinal": 0, "status": "running", "result": None} for c in pool.lanes},
    })
    return _view(record)


def _owned(plane: Plane, pool_id: str, child_id: str, epoch: int, actor: Actor) -> tuple[Record, dict[str, Any]]:
    record = plane.require(FEATURE, pool_id)
    if actor.principal != record.data["coordinator"]:
        raise SwarmError(ErrorCode.E_POLICY, "only the pool coordinator spawns or stops children")
    child = record.data["children"].get(child_id)
    if child is None:
        raise SwarmError(ErrorCode.E_INPUT, f"{child_id} is not a child of {pool_id}")
    if epoch != child["epoch"]:
        raise SwarmError(ErrorCode.E_POLICY, f"{child_id}: lease epoch {epoch} was replaced by {child['epoch']}")
    return record, child


def _escalate(plane: Plane, record: Record, why: str) -> None:
    plane.move(record, "escalated", actor="supervisor")
    plane.emit("swarm.pool.escalated", {"pool_id": record.key, "reason": why})
    plane.emit("escalation.request", {"task_id": record.key, "reason_code": "E-CAPACITY", "evidence": [why],
                                      "options": ["human review", "cancel", "re-plan"]}, task_id=record.key)


def _targets(children: dict[str, Any], strategy: str, child_id: str) -> list[str]:
    ids = list(children)
    if strategy == "one_for_all":
        return ids
    if strategy == "rest_for_one":
        return ids[ids.index(child_id):]
    return [child_id]


def child_exit(plane: Plane, pool_id: str, child_id: str, *, epoch: int, actor: Actor, ok: bool,
               result: str = "") -> SwarmSupervisorNode:
    """A child finished (`ok`) or exited abnormally."""
    text(result, "result")
    with plane.tx():
        record, child = _owned(plane, pool_id, child_id, epoch, actor)
        if child["status"] != "running":
            return _view(record)
        if ok:
            child.update(status="done", result=result)
            plane.save(record)
            return _view(record)
        data = record.data
        child["status"] = "failed"
        now = plane.now()
        data["restarts"] = [*(t for t in data["restarts"] if now - t < data["window_s"]), now]
        over = len(data["restarts"]) > data["max_restarts"]
        if record.state == "escalated":
            plane.save(record)
        elif record.state == "degraded":
            plane.emit("swarm.pool.child_failed", {"pool_id": pool_id, "child_id": child_id,
                                                   "state": record.state, "over_limit": over})
            if over:
                _escalate(plane, record, f"restart limit exceeded after {child_id}")
            else:
                plane.save(record)
        else:
            if record.state == "supervising":
                plane.move(record, "restarting", actor=actor.principal)
            pool = plane.store.get_workpool(pool_id)
            if data["strategy"] == "escalate":
                _escalate(plane, record, f"{child_id} exited abnormally and the strategy is escalate")
            elif over or pool is None or pool.state in TERMINAL_STATES:
                plane.move(record, "degraded", actor="supervisor")
                if over:
                    _escalate(plane, record, f"restart limit exceeded after {child_id}")
            else:
                def restart(target: str) -> None:
                    node = data["children"][target]
                    if node["status"] == "awaiting":
                        return  # already awaiting from an earlier failure: do not orphan its next claim
                    node.update(epoch=node["epoch"] + 1, ordinal=node["ordinal"] + 1, status="awaiting", result=None)
                    plane.emit("swarm.pool.child_restarted", {"pool_id": pool_id, "child_id": target,
                                                              "ordinal": node["ordinal"], "epoch": node["epoch"]})

                each(restart, _targets(data["children"], data["strategy"], child_id))
                plane.save(record)
    return _view(record)


def stand_down(plane: Plane, pool_id: str, *, actor: Actor) -> SwarmSupervisorNode:
    """Human/coordinator escape from `escalated`: failed children await replacement again."""
    with plane.tx():
        record = plane.require(FEATURE, pool_id)
        if not actor.human and actor.principal != record.data["coordinator"]:
            raise SwarmError(ErrorCode.E_POLICY, "stand-down needs the coordinator or a human")
        if record.state != "escalated":
            raise SwarmError(ErrorCode.E_CONTRACT, f"pool is {record.state}; only an escalated pool stands down")
        for child in record.data["children"].values():
            if child["status"] == "failed":
                child["status"] = "awaiting"
        plane.move(record, "supervising", actor=actor.principal)
    return _view(record)


def claim_replacement(plane: Plane, pool_id: str, child_id: str, *, epoch: int, actor: Actor) -> SwarmSupervisorNode:
    with plane.tx():
        record, child = _owned(plane, pool_id, child_id, epoch, actor)
        if record.state != "restarting":
            raise SwarmError(ErrorCode.E_CONTRACT, f"pool is {record.state}; no replacement is admitted")
        if child["status"] == "awaiting":
            child["status"] = "running"
            if any(c["status"] == "awaiting" for c in record.data["children"].values()):
                plane.save(record)
            else:
                plane.move(record, "supervising", actor=actor.principal)
    return _view(record)


def run_supervised(plane: Plane, pool_id: str, lanes: list[LaneTask], *, actor: Actor,
                   runtime: Callable[[int], WorkpoolRuntime] = lambda capacity: WorkpoolRuntime(capacity=capacity),
                   **supervision: Any) -> SwarmSupervisorNode:
    """Run a workpool's lanes on the lane runtime, restarting failed ones as the supervisor decides."""
    pool = plane.store.get_workpool(pool_id)
    node = supervise(plane, pool_id, actor=actor, **supervision)
    by_id = {lane.task_id: lane for lane in lanes}
    if pool is None or set(by_id) != set(pool.lanes):
        raise SwarmError(ErrorCode.E_INPUT, "lanes must be exactly the pool's lanes")
    pending = list(lanes)
    capacity = pool.capacity

    def round_of(_: int) -> bool:
        """One pass of the pending lanes; True when there is nothing left to restart."""
        nonlocal node, pending
        if not pending:
            return True
        epochs = node.epochs
        names = {lane.task_id for lane in pending}
        outcome: PoolRunResult = runtime(capacity).run(
            [replace(lane, depends_on=tuple(d for d in lane.depends_on if d in names)) for lane in pending])
        skipped: list[str] = []

        def settle(lane: LaneTask) -> None:
            nonlocal node
            done = outcome.outcomes.get(lane.task_id)
            if done is None or done.status == "skipped":
                skipped.append(lane.task_id)
                return
            current = plane.require(FEATURE, pool_id).data["children"][lane.task_id]
            if current["epoch"] == epochs[lane.task_id]:  # else a sibling's failure already replaced it
                node = child_exit(plane, pool_id, lane.task_id, epoch=current["epoch"], actor=actor,
                                  ok=done.status == "completed",
                                  result=str(done.result if done.status == "completed" else done.error)[:4000])

        each(settle, pending)
        node = _view(plane.require(FEATURE, pool_id))
        if node.state != "restarting":
            return True
        again = [*node.awaiting, *(s for s in skipped if s not in node.awaiting)]

        def claim(child_id: str) -> None:
            nonlocal node
            node = claim_replacement(plane, pool_id, child_id, epoch=node.epochs[child_id], actor=actor)

        each(claim, node.awaiting)
        pending = [by_id[c] for c in again]
        return False

    any(map(round_of, itertools.count()))
    return node
