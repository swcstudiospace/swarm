"""CF-SWARM-06: coordinator actor snapshots plus a mailbox, restored after a crash.

A snapshot covers the mailbox up to its sequence; restore replays the rest, drops joins the Task Store already
satisfied and fires each due timer once. Anything missing or unreadable is rebuilt from the authoritative tables.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..taskstore import SATISFIED_STATES, TaskState
from .core import Actor, Plane, Record, bounded, each, ident, number

FEATURE = "CF-SWARM-06"
CHART_VERSION = 1
#: old chart version -> function producing the next version's snapshot state
MIGRATIONS: Mapping[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}
_MAX_BYTES = 262_144
_JOINED = SATISFIED_STATES | {TaskState.CANCELLED.value}


@dataclass(frozen=True)
class SwarmActorSnapshot:
    actor_id: str
    mailbox_seq: int
    chart_version: int
    pending_joins: tuple[str, ...]
    timers: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class SwarmRestorePlan:
    actor_id: str
    source: str  # "snapshot" or "tables"
    pending_joins: tuple[str, ...]
    fired_timers: tuple[str, ...]
    pending_timers: tuple[tuple[str, float], ...]


def post(plane: Plane, actor_id: str, message: dict[str, Any], *, actor: Actor) -> int:
    """Append to the actor's durable mailbox; returns the sequence. Only the actor's coordinator writes it: the owner
    of its snapshots, or before the first one the orchestrator or a human."""
    body = json.dumps(message)
    if len(body) > _MAX_BYTES:
        raise SwarmError(ErrorCode.E_INPUT, "mailbox message too large")
    with plane.tx():
        owners = {r.data.get("owner") for r in _snapshots(plane, actor_id) if r.data.get("owner")}
        if not (actor.principal in owners if owners else actor.human or actor.principal == "A01"):
            raise SwarmError(ErrorCode.E_POLICY, "the mailbox is written by the owning coordinator")
        seq = int(plane.store.conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM dp_mailbox WHERE actor_id=?", (ident(actor_id, "actor_id"),)).fetchone()[0])
        plane.store.conn.execute("INSERT INTO dp_mailbox (actor_id, seq, message, ts) VALUES (?,?,?,?)",
                                 (actor_id, seq, body, plane.now()))
    return seq


def save_snapshot(plane: Plane, snapshot: SwarmActorSnapshot, *, actor: Actor) -> None:
    ident(snapshot.actor_id, "actor_id")
    bounded(snapshot.pending_joins, "pending_joins")
    timers = [(ident(t, "timer id"), number(due, "timer due")) for t, due in bounded(snapshot.timers, "timers")]
    with plane.tx():
        existing = _snapshots(plane, snapshot.actor_id)
        if existing:
            if any(r.data.get("owner") != actor.principal for r in existing):
                raise SwarmError(ErrorCode.E_POLICY, "snapshots belong to the owning coordinator")
        elif not (actor.human or actor.principal == "A01"):
            raise SwarmError(ErrorCode.E_POLICY, "snapshots belong to the owning coordinator: "
                                                 "the first snapshot must be written by the orchestrator or a human")
        data = {
            "actor_id": snapshot.actor_id, "owner": ident(actor.principal, "principal"), "seq": snapshot.mailbox_seq,
            "version": snapshot.chart_version,
            "state": {"pending_joins": list(snapshot.pending_joins), "timers": [list(t) for t in timers]},
        }
        key = f"snap:{snapshot.actor_id}@{snapshot.mailbox_seq}"
        prior = plane.get(FEATURE, key)
        if prior is not None:
            if prior.data != data:  # create() would silently keep the stale snapshot; refuse instead
                raise SwarmError(ErrorCode.E_CONTRACT, f"snapshot {key} already exists with different state")
            return  # the identical snapshot was already saved
        plane.create(FEATURE, key, data)


def _snapshots(plane: Plane, actor_id: str) -> list[Record]:
    prefix = f"snap:{actor_id}@"
    return [r for r in plane.records(FEATURE) if r.key.startswith(prefix)]


def _from_tables(plane: Plane, pool_id: str) -> list[str]:
    pool = plane.store.get_workpool(pool_id)
    if pool is None:
        raise SwarmError(ErrorCode.E_DEP, f"no workpool {pool_id!r} to rebuild from")
    return _open_joins(plane, list(pool.lanes))


def _open_joins(plane: Plane, task_ids: list[str]) -> list[str]:
    def unjoined(task_id: str) -> bool:
        row = plane.store.conn.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return row is None or row[0] not in _JOINED

    return list(filter(unjoined, task_ids))


def restore(plane: Plane, actor_id: str, *, actor: Actor, boot_id: str, pool_id: str) -> SwarmRestorePlan:
    """Boot a coordinator: snapshot + mailbox replay when usable, otherwise the tables. Idempotent per boot id."""
    with plane.tx():
        key = f"boot:{ident(actor_id, 'actor_id')}@{ident(boot_id, 'boot_id')}"
        done = plane.get(FEATURE, key)
        snapshots = _snapshots(plane, actor_id)
        if any(r.data.get("owner") != actor.principal for r in snapshots) or (done and done.data.get("owner") != actor.principal):
            raise SwarmError(ErrorCode.E_POLICY, "snapshots are readable only by the owning coordinator")
        if done is not None and "plan" in done.data:
            return _plan_of(done.data["plan"])
        latest = max(snapshots, key=lambda r: r.data["seq"], default=None)
        if latest is not None and int(latest.data.get("version", CHART_VERSION)) > CHART_VERSION:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "snapshot was written by a newer chart version; refusing to destroy it")
        record = plane.create(FEATURE, key, {"owner": actor.principal})
        source, joins, timers = "tables", [], []
        table_joins: list[str] | None = None
        if latest is not None:
            plane.move(record, "restoring", actor=actor.principal)
            loaded = _load(plane, latest)
            if loaded is None:
                # Validate the table rebuild before deleting anything: a bad pool must
                # not destroy the snapshots it was about to fall back from.
                table_joins = _from_tables(plane, pool_id)
                plane.move(record, "refused", actor=actor.principal)
                plane.emit("swarm.actor.restore_refused", {"actor_id": actor_id, "chart_version": latest.data["version"]})
                each(lambda stale: plane.store.conn.execute(
                    "DELETE FROM dp_records WHERE feature=? AND key=?", (FEATURE, stale.key)), snapshots)
                plane.move(record, "cold", actor=actor.principal)
            else:
                source, joins, timers = "snapshot", loaded[0], loaded[1]
        if source == "tables":
            joins = table_joins if table_joins is not None else _from_tables(plane, pool_id)
        else:
            joins = _open_joins(plane, joins)
        fired_key = f"timers:{actor_id}"
        fired = plane.create(FEATURE, fired_key, {"owner": actor.principal, "fired": []})
        if fired.data.get("owner") not in (None, actor.principal):
            raise SwarmError(ErrorCode.E_POLICY, "fired timers belong to the owning coordinator")
        already = set(fired.data["fired"])
        due = tuple(t for t, at in timers if at <= plane.now() and t not in already)
        waiting = tuple((t, at) for t, at in timers if at > plane.now() and t not in already)
        fired.data["fired"] = [*fired.data["fired"], *due]
        plane.save(fired)
        plan = SwarmRestorePlan(actor_id, source, tuple(joins), due, waiting)
        record.data["plan"] = vars(plan)
        if record.state == "cold":
            plane.move(record, "restoring", actor=actor.principal)
        if record.state == "restoring":
            plane.move(record, "live", actor=actor.principal)
        else:
            plane.save(record)
        plane.emit("swarm.actor.restored", {"actor_id": actor_id, "source": source, "pending_joins": len(joins)})
    return plan


def _load(plane: Plane, snapshot: Record) -> tuple[list[str], list[tuple[str, float]]] | None:
    """Migrated snapshot state with the mailbox replayed to its head, or None when it cannot be used."""
    try:
        version, state = int(snapshot.data["version"]), dict(snapshot.data["state"])
        def upgrade(state: dict[str, Any], version: int) -> tuple[dict[str, Any], int]:
            if version >= CHART_VERSION:
                return state, version
            return upgrade(MIGRATIONS[version](state), version + 1)

        state, version = upgrade(state, version)
        if version != CHART_VERSION:
            return None
        joins: list[str] = list(state["pending_joins"])
        timers = {t: float(at) for t, at in state["timers"]}
        rows = plane.store.conn.execute("SELECT message FROM dp_mailbox WHERE actor_id=? AND seq>? ORDER BY seq",
                                        (snapshot.data["actor_id"], snapshot.data["seq"])).fetchall()
        def apply(raw: str) -> None:
            nonlocal joins
            message = json.loads(raw)
            if message["type"] == "child_joined":
                joins = [j for j in joins if j != message["child"]]
            elif message["type"] == "timer_set":
                timers[message["id"]] = float(message["due"])

        each(apply, (raw for (raw,) in rows))
        return joins, list(timers.items())
    except (KeyError, TypeError, ValueError):
        return None


def _plan_of(raw: dict[str, Any]) -> SwarmRestorePlan:
    return SwarmRestorePlan(raw["actor_id"], raw["source"], tuple(raw["pending_joins"]), tuple(raw["fired_timers"]),
                            tuple((t, at) for t, at in raw["pending_timers"]))
