"""CF-SWARM-05: durable subagent heartbeats, orphaning and adoption by compare-and-swap on the epoch."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..errors import ErrorCode, SwarmError
from .core import Actor, Plane, Record, each, ident, number, text

FEATURE = "CF-SWARM-05"
#: Without the heartbeat cache only store timestamps remain, so suspicion windows are this much longer.
DEGRADED_FACTOR = 2.0


class HeartbeatCache(Protocol):
    """The client boundary of the heartbeat cache; either call raises OSError when it is down."""

    def put(self, subagent_id: str, at: float) -> None: ...

    def get(self, subagent_id: str) -> float | None: ...


@dataclass(frozen=True)
class SwarmHeartbeat:
    subagent_id: str
    epoch: int
    at: float


@dataclass(frozen=True)
class SwarmAdoption:
    subagent_id: str
    epoch: int
    session: str
    principal: str


def register(plane: Plane, subagent_id: str, *, actor: Actor, session: str, node_id: str, interval_s: float = 30,
             grace_s: float = 60, adopt_deadline_s: float = 900) -> Record:
    """The parent session records ownership of a subagent it spawned (idempotent per subagent id)."""
    ident(subagent_id, "subagent_id")
    existing = plane.get(FEATURE, subagent_id)
    if existing is not None and (existing.data.get("principal") != ident(actor.principal, "principal")
                                  or existing.data.get("session") != ident(session, "session")):
        raise SwarmError(ErrorCode.E_POLICY, f"{subagent_id} is already registered to another principal/session")
    return plane.create(FEATURE, subagent_id, {
        "session": ident(session, "session"), "node_id": ident(node_id, "node_id"),
        "principal": ident(actor.principal, "principal"), "epoch": 1, "last_beat": plane.now(),
        "interval_s": number(interval_s, "interval_s", minimum=1), "grace_s": number(grace_s, "grace_s"),
        "adopt_deadline_s": number(adopt_deadline_s, "adopt_deadline_s", minimum=1), "result": None,
    })


def _fence(record: Record, actor: Actor, epoch: int) -> None:
    if record.state in ("cancelled",) or epoch != record.data["epoch"]:
        raise SwarmError(ErrorCode.E_POLICY, f"{record.key}: epoch {epoch} is fenced out")
    if actor.principal != record.data["principal"]:
        raise SwarmError(ErrorCode.E_POLICY, f"{actor.principal} does not own {record.key}")


def heartbeat(plane: Plane, subagent_id: str, *, actor: Actor, epoch: int,
              cache: HeartbeatCache | None = None) -> SwarmHeartbeat:
    with plane.tx():
        record = plane.require(FEATURE, subagent_id)
        _fence(record, actor, epoch)
        if record.state == "orphaned":
            raise SwarmError(ErrorCode.E_CONTRACT, f"{subagent_id} is orphaned; it must be adopted")
        now = plane.now()
        record.data["last_beat"] = now
        if record.state == "suspect":
            plane.move(record, "owned", actor=actor.principal)
        else:
            plane.save(record)
    if cache is not None:
        try:
            cache.put(subagent_id, now)
        except OSError:
            pass  # the store timestamp above is the durable heartbeat
    return SwarmHeartbeat(subagent_id, epoch, now)


def _last_beat(record: Record, cache: HeartbeatCache | None) -> tuple[float, float]:
    """(latest heartbeat, window factor)."""
    stored = float(record.data["last_beat"])
    if cache is None:
        return stored, 1.0
    try:
        cached = cache.get(record.key)
    except OSError:
        return stored, DEGRADED_FACTOR
    return max(stored, cached or stored), 1.0


def sweep(plane: Plane, *, cache: HeartbeatCache | None = None) -> list[str]:
    """Advance suspicion by time; returns the ids now orphaned."""
    with plane.tx():
        now = plane.now()
        def age(record: Record) -> None:
            data = record.data
            if data["result"] is not None:
                return
            last, factor = _last_beat(record, cache)
            late = now - last
            entered = record.state
            if record.state in ("owned", "adopted") and late > data["interval_s"] * factor:
                data["suspect_at"] = now
                plane.move(record, "suspect", actor="sweep")
            if entered == "suspect" and record.state == "suspect" and late > (data["interval_s"] + data["grace_s"]) * factor:
                data["orphaned_at"] = now
                plane.move(record, "orphaned", actor="sweep")
                plane.emit("swarm.subagent.orphaned", {"subagent_id": record.key, "epoch": data["epoch"],
                                                       "node_id": data["node_id"]})
            elif record.state == "orphaned" and now - data["orphaned_at"] > data["adopt_deadline_s"]:
                data["epoch"] += 1
                plane.move(record, "cancelled", actor="sweep")

        each(age, plane.records(FEATURE))
        return [r.key for r in plane.records(FEATURE, "orphaned")]


def adopt(plane: Plane, subagent_id: str, *, actor: Actor, session: str, node_id: str,
          expected_epoch: int) -> SwarmAdoption:
    with plane.tx():
        record = plane.require(FEATURE, subagent_id)
        data = record.data
        if record.state != "orphaned" or data["epoch"] != expected_epoch:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{subagent_id}: not orphaned at epoch {expected_epoch}")
        if not actor.human and (node_id != data["node_id"] or actor.principal != data["principal"]):
            raise SwarmError(ErrorCode.E_POLICY, "adoption needs the same graph node and surface principal, or a human")
        data.update(epoch=expected_epoch + 1, session=ident(session, "session"), principal=actor.principal,
                    last_beat=plane.now())
        plane.move(record, "adopted", actor=actor.principal)
        plane.emit("swarm.subagent.adopted", {"subagent_id": subagent_id, "epoch": data["epoch"], "session": session})
    return SwarmAdoption(subagent_id, data["epoch"], session, actor.principal)


def deliver_result(plane: Plane, subagent_id: str, result: str, *, actor: Actor, epoch: int) -> None:
    """Store the subagent's result; a stale epoch (a returned parent after adoption) is refused."""
    text(result, "result")
    with plane.tx():
        record = plane.require(FEATURE, subagent_id)
        _fence(record, actor, epoch)
        if record.data["result"] is None:
            record.data["result"] = result
            plane.save(record)
