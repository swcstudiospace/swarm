"""Local features the runner drives by itself when configured: supervised pools, lane offers, bid rounds and merge
batches. Each call is idempotent, so a scheduling pass may repeat it.
"""
from __future__ import annotations

import shlex
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..errors import SwarmError
from ..manifest import by_capability, load_manifest
from ..taskstore import TaskStore
from . import bids, hedge, lanes, merge_queue, supervision
from .core import Actor, Plane, each

RUNNER = Actor("A01")
BID_WINDOW_S = 0.2
_CLOSED = ("DONE", "CANCELLED", "ESCALATED")


def pool_of(store: TaskStore, correlation_id: str, task_id: str) -> str | None:
    return next((p.pool_id for p in store.list_workpools(correlation_id) if task_id in p.lanes), None)


def supervise_pools(plane: Plane, correlation_id: str) -> None:
    """Take charge of every workpool of the run. The runner's own retry restarts exactly the failed child."""
    each(lambda pool: supervision.supervise(plane, pool.pool_id, actor=RUNNER),
         (p for p in plane.store.list_workpools(correlation_id)
          if p.lanes and plane.get(supervision.FEATURE, p.pool_id) is None))


def _child(plane: Plane, correlation_id: str, task_id: str) -> tuple[str, dict[str, Any]] | None:
    pool_id = pool_of(plane.store, correlation_id, task_id)
    record = None if pool_id is None else plane.get(supervision.FEATURE, pool_id)
    child = None if record is None else record.data["children"].get(task_id)
    return None if pool_id is None or child is None else (pool_id, child)


def pool_dispatched(plane: Plane, correlation_id: str, task_id: str) -> None:
    found = _child(plane, correlation_id, task_id)
    if found is not None and found[1]["status"] == "awaiting":
        supervision.claim_replacement(plane, found[0], task_id, epoch=found[1]["epoch"], actor=RUNNER)


def pool_finished(plane: Plane, correlation_id: str, task_id: str, *, ok: bool, result: str) -> None:
    found = _child(plane, correlation_id, task_id)
    if found is not None:
        supervision.child_exit(plane, found[0], task_id, epoch=found[1]["epoch"], actor=RUNNER, ok=ok,
                               result=result[:4000])


def offer_lanes(plane: Plane, correlation_id: str) -> None:
    """Report each capable agent as a lane, then move unstarted work to the idle ones."""
    wanted = {t["capability"] for t in plane.store.list(correlation_id=correlation_id) if t["state"] not in _CLOSED}
    each(lambda agent: lanes.report_lane(plane, correlation_id, actor=Actor(agent["id"]),
                                         capabilities=list(agent["capabilities"])[:64]),
         (a for a in load_manifest() if wanted & set(a["capabilities"])))
    each(lambda offer: _take(plane, offer), lanes.offer(plane, correlation_id))


def _take(plane: Plane, offer: lanes.SwarmStealOffer) -> None:
    target = Actor(offer.target)
    if lanes.accept(plane, offer.key, actor=target).state == "migrating":
        lanes.commit(plane, offer.key, actor=target)


def bid_rounds(plane: Plane, correlation_id: str, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """One bid round for each planned task that has had none; expired rounds from an interrupted pass are closed."""
    each(lambda task_id: bids.close(plane, task_id),
         [r.key for r in plane.records(bids.FEATURE, "bidding") if plane.now() > r.data.get("deadline", 0)])
    fresh = [t for t in plane.store.list(correlation_id=correlation_id, state="PLANNED")
             if plane.get(bids.FEATURE, t["task_id"]) is None]
    started_at = time.monotonic()
    open_rounds = [_call(plane, t) for t in fresh]
    if open_rounds:
        sleep(max(0.0, BID_WINDOW_S + 0.01 - (time.monotonic() - started_at)))
        each(lambda task_id: bids.close(plane, task_id), open_rounds)


def _call(plane: Plane, task: dict[str, Any]) -> str:
    task_id = str(task["task_id"])
    bids.request(plane, task_id, window_s=BID_WINDOW_S)
    each(lambda agent: bids.bid(plane, task_id, actor=Actor(agent["id"])), by_capability(task["capability"]))
    return task_id


def merge_branches(plane: Plane, repo: Path, correlation_id: str, *, base: str, gate: str,
                   checked: Callable[[str, str, str, bool], None] | None = None) -> merge_queue.SwarmMergeBatch | None:
    """Queue the branches of approved tasks and run one gated batch. `checked(branch, head, stack, passed)` per branch."""
    done = [t for t in plane.store.list(correlation_id=correlation_id)
            if t["state"] in ("APPROVED", "DONE") and t["notes_json"].get("branch")]
    queued = [_enqueue(plane, repo, t) for t in done]
    heads = {c.branch: c.head for c in queued if c is not None}
    if not heads:
        return None
    run = merge_queue.command_gate(repo, shlex.split(gate))
    batch = merge_queue.run_batch(plane, repo, base, run, actor=RUNNER)
    if checked is not None:
        outcomes: Sequence[tuple[str, bool]] = [*((b, True) for b in batch.merged), *((b, False) for b in batch.ejected)]
        each(lambda got: checked(got[0], heads[got[0]], batch.base, got[1]), (o for o in outcomes if o[0] in heads))
    return batch


def _enqueue(plane: Plane, repo: Path, task: dict[str, Any]) -> merge_queue.SwarmMergeCandidate | None:
    attempt = str(task["notes_json"].get("attempt_id") or hedge.PRIMARY)
    try:
        return merge_queue.enqueue(plane, repo, str(task["notes_json"]["branch"]), actor=RUNNER,
                                   task_id=task["task_id"], attempt_id=attempt)
    except SwarmError as exc:
        plane.emit("swarm.merge.refused", {"task_id": task["task_id"], "reason": str(exc)[:500]},
                   task_id=task["task_id"])
        return None
