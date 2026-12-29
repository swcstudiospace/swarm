"""CF-SWARM-07: move an unstarted task from a loaded lane to an idle one with a new lease epoch.

A lane is a worker principal of one run (`tasks.assigned_to`, else the planned `agent_id`). Load is read from the Task
Store; lanes report in with their capability scope, and without a fresh report no offer is made.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..manifest import get_agent
from .core import Actor, Plane, Record, bounded, each, ident, number

FEATURE = "CF-SWARM-07"
_UNSTARTED = ("CREATED", "VALIDATED", "PLANNED", "CLAIMED", "RETRY")
#: Stealable queued states: CLAIMED already carries a lease granted to the source lane (its CLAIM set
#: `assigned_to`), so moving it would break the single-holder chart invariant.
_STEALABLE = ("CREATED", "VALIDATED", "PLANNED", "RETRY")
SAMPLE_TTL_S = 60.0


@dataclass(frozen=True)
class SwarmLaneLoad:
    lane: str
    queued: int
    running: int


@dataclass(frozen=True)
class SwarmStealOffer:
    key: str
    task_id: str
    source: str
    target: str
    epoch: int
    state: str


def report_lane(plane: Plane, correlation_id: str, *, actor: Actor, capabilities: list[str]) -> None:
    """A lane's load sample: who it is and what it can run. Capabilities are checked against the manifest."""
    lane = ident(actor.principal, "principal")
    try:
        held = set(get_agent(actor.principal)["capabilities"])
    except KeyError:
        raise SwarmError(ErrorCode.E_POLICY, f"unknown agent {actor.principal!r} cannot report a lane") from None
    caps = [ident(c, "capability") for c in bounded(capabilities, "capabilities", 64)]
    unheld = [c for c in caps if c not in held]
    if unheld:
        raise SwarmError(ErrorCode.E_POLICY, f"{lane}: capabilities not held: {unheld}")
    with plane.tx():
        record = plane.create(FEATURE, f"lane:{ident(correlation_id, 'correlation_id')}:{lane}", {"kind": "lane", "lane": lane})
        record.data["capabilities"] = caps
        record.data["at"] = plane.now()
        plane.save(record)


def load(plane: Plane, correlation_id: str, lane: str) -> SwarmLaneLoad:
    queued, running = plane.store.conn.execute(
        f"SELECT COALESCE(SUM(state IN ({','.join('?' * len(_STEALABLE))})),0), COALESCE(SUM(state='IN_PROGRESS'),0)"
        " FROM tasks WHERE correlation_id=? AND COALESCE(assigned_to, agent_id)=?",
        (*_STEALABLE, correlation_id, lane)).fetchone()
    return SwarmLaneLoad(lane, int(queued), int(running))


def _offer_of(record: Record) -> SwarmStealOffer:
    d = record.data
    return SwarmStealOffer(record.key, d["task_id"], d["source"], d["target"], d["epoch"], record.state)


def _epoch(plane: Plane, task_id: str) -> int:
    return int(plane.store.get(task_id)["notes_json"].get("lease_epoch") or 0)


def offer(plane: Plane, correlation_id: str, *, skew: int = 3, ttl_s: float = 60.0) -> list[SwarmStealOffer]:
    """Offer one unstarted task per idle lane when another lane's queue is at least `skew`."""
    if skew < 1:
        raise SwarmError(ErrorCode.E_INPUT, "skew must be >= 1")
    number(ttl_s, "ttl_s", minimum=1)
    made: list[SwarmStealOffer] = []
    with plane.tx():
        now = plane.now()
        records = plane.records(FEATURE)
        lanes = [r for r in records if r.data.get("kind") == "lane" and r.key == f"lane:{correlation_id}:{r.data['lane']}"
                 and now - r.data["at"] <= SAMPLE_TTL_S]
        loads = {r.data["lane"]: load(plane, correlation_id, r.data["lane"]) for r in lanes}
        open_offers = [r for r in records if r.data.get("kind") == "offer" and r.state in ("offered", "migrating")]
        taken = {r.data["task_id"] for r in open_offers}
        targeted = {r.data["target"] for r in open_offers}
        def queued_on(lane: str) -> list[Any]:
            return plane.store.conn.execute(
                f"SELECT task_id, capability FROM tasks WHERE correlation_id=? AND COALESCE(assigned_to, agent_id)=?"
                f" AND state IN"
                f" ({','.join('?' * len(_STEALABLE))}) ORDER BY created_at DESC, task_id DESC",
                (correlation_id, lane, *_STEALABLE)).fetchall()

        def offer_to(idle: Record) -> None:
            target = idle.data["lane"]
            if loads[target].queued or loads[target].running or target in targeted:
                return
            donors = sorted((s for s in loads.values() if s.queued >= skew), key=lambda s: -s.queued)
            candidates = ((f"offer:{task_id}:{_epoch(plane, task_id)}", task_id, donor.lane, capability)
                          for donor in donors for task_id, capability in queued_on(donor.lane))
            picked = next((c for c in candidates if c[1] not in taken and c[3] in idle.data["capabilities"]), None)
            if picked is None:
                return
            key, task_id, source, _capability = picked
            # A declined/expired offer at this epoch must not block a fresh one: `taken` above already
            # excludes tasks with a still-open offer, so any record left at this key is closed; drop it
            # (its transitions stay in dp_transitions) so create starts a new offered record.
            existing = plane.get(FEATURE, key)
            if existing is not None and existing.state == "declined":
                # Reuse the row (history and monotonic revision survive): reset to the initial
                # state in place rather than DELETE+CREATE, which orphaned transitions and
                # made cached records look fresh again at revision 0.
                record = existing
                record.data = {
                    "kind": "offer", "task_id": task_id, "source": source, "target": target,
                    "epoch": _epoch(plane, task_id), "expires": now + ttl_s, "correlation_id": correlation_id}
                plane.store.conn.execute(
                    "UPDATE dp_records SET state='balanced' WHERE feature=? AND key=? AND state='declined'",
                    (FEATURE, key))
                record.state = "balanced"
            else:
                record = plane.create(FEATURE, key, {
                    "kind": "offer", "task_id": task_id, "source": source, "target": target, "epoch": _epoch(plane, task_id),
                    "expires": now + ttl_s, "correlation_id": correlation_id})
            if record.state == "balanced":
                plane.move(record, "offered", actor="stealer")
            plane.emit("swarm.lane.offered", {"task_id": task_id, "source": source, "target": target},
                       correlation_id=correlation_id, task_id=task_id)
            taken.add(task_id)
            made.append(_offer_of(record))

        each(offer_to, lanes)
    return made


def accept(plane: Plane, key: str, *, actor: Actor) -> SwarmStealOffer:
    with plane.tx():
        record = plane.require(FEATURE, key)
        data = record.data
        if actor.principal != data.get("target"):
            raise SwarmError(ErrorCode.E_POLICY, "only the offered lane may accept")
        if record.state == "offered":
            lane = plane.require(FEATURE, f"lane:{data['correlation_id']}:{data['target']}")
            fits = plane.store.get(data["task_id"])["capability"] in lane.data["capabilities"]
            plane.move(record, "migrating" if plane.now() <= data["expires"] and fits else "declined", actor=actor.principal)
    return _offer_of(record)


def commit(plane: Plane, key: str, *, actor: Actor) -> SwarmStealOffer:
    """Move the lease, unless the source lane started the task first."""
    with plane.tx():
        record = plane.require(FEATURE, key)
        data = record.data
        if actor.principal != data.get("target"):
            raise SwarmError(ErrorCode.E_POLICY, "only the offered lane may take the task")
        if record.state == "migrating" and plane.now() > data["expires"]:
            plane.move(record, "declined", actor=actor.principal)
        elif record.state == "migrating":
            task = plane.store.get(data["task_id"])
            unchanged = (task["state"] in _STEALABLE and (task["assigned_to"] or task["agent_id"]) == data["source"]
                         and _epoch(plane, data["task_id"]) == data["epoch"])
            if unchanged:
                plane.store.update(data["task_id"], assigned_to=data["target"])
                plane.store.set_notes(data["task_id"], lease_epoch=data["epoch"] + 1)
                plane.move(record, "migrated", actor=actor.principal)
                plane.emit("swarm.lane.stolen", {"task_id": data["task_id"], "source": data["source"],
                                                 "target": data["target"], "epoch": data["epoch"] + 1},
                           correlation_id=data["correlation_id"], task_id=data["task_id"])
            else:
                plane.move(record, "declined", actor=actor.principal)
    return _offer_of(record)


def sweep(plane: Plane) -> None:
    with plane.tx():
        each(lambda record: plane.move(record, "declined", actor="sweep"),
             [r for r in plane.records(FEATURE) if r.state in ("offered", "migrating") and plane.now() > r.data["expires"]])
