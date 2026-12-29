"""CF-SWARM-02: stage, verdict and hold as parallel regions, with the origin stage kept in history.

The stage region is `swarm.phase_state`; the hold and held-time verdict live in the data plane record, so a hold
never moves the stage. While a hold is active `PhaseStateStore` refuses stage moves (`schema.refuse_held_phase`).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..errors import ErrorCode, SwarmError
from ..phase_state_store import PhaseStateStore
from ..scheduler_ports import PhaseVerdict
from .core import MAX_ITEMS, Actor, Plane, Record, ident, text

FEATURE = "CF-SWARM-02"


@dataclass(frozen=True)
class SwarmPhaseHistory:
    origin_stage: str | None
    holder: str
    reason: str


@dataclass(frozen=True)
class SwarmPhaseRegions:
    phase_id: str
    stage: str
    verdict: str
    hold: str
    history: SwarmPhaseHistory | None
    needs_human: bool


def _stored(plane: Plane, phase_id: str) -> tuple[str, str]:
    """(stage, verdict) read on the store's own connection: a second writer connection would deadlock a transaction."""
    try:
        row = plane.store.conn.execute("SELECT stage, verdict FROM phase_state WHERE phase_id=?", (phase_id,)).fetchone()
    except sqlite3.OperationalError:  # no phase was ever written to this store
        row = None
    if row is None:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown phase {phase_id!r}")
    return row[0], row[1]


def regions(plane: Plane, phase_id: str) -> SwarmPhaseRegions:
    stage, stored_verdict = _stored(plane, phase_id)
    record = plane.get(FEATURE, phase_id)
    if record is None:
        return SwarmPhaseRegions(phase_id, stage, stored_verdict, "running", None, False)
    history = record.data.get("history")
    return SwarmPhaseRegions(
        phase_id, stage, record.data.get("verdict") or stored_verdict, record.state,
        SwarmPhaseHistory(**history) if history else None, bool(record.data.get("needs_human")))


def _seen(record: Record, delivery_id: str) -> bool:
    return delivery_id in record.data.get("deliveries", [])


_DELIVERY_WINDOW = MAX_ITEMS * 20  # wider idempotency window; deliveries older than this are forgotten


def _mark(record: Record, delivery_id: str) -> None:
    record.data["deliveries"] = [*record.data.get("deliveries", []), delivery_id][-_DELIVERY_WINDOW:]


def hold(plane: Plane, phase_id: str, *, actor: Actor, delivery_id: str, reason: str = "") -> SwarmPhaseRegions:
    ident(delivery_id, "delivery_id")
    text(reason, "reason")
    with plane.tx():
        stage, _ = _stored(plane, phase_id)
        record = plane.create(FEATURE, phase_id, {})
        if not _seen(record, delivery_id):
            if record.state == "held":  # a fresh delivery of a hold already placed: idempotent no-op
                _mark(record, delivery_id)
                plane.save(record)
                return regions(plane, phase_id)
            if record.state != "running":
                raise SwarmError(ErrorCode.E_CONTRACT, f"phase {phase_id} is {record.state}; only a running phase can be held")
            _mark(record, delivery_id)
            record.data["history"] = vars(SwarmPhaseHistory(stage, ident(actor.principal, "principal"), reason))
            record.data["needs_human"] = False
            plane.move(record, "held", actor=actor.principal)
            plane.emit("swarm.phase.held", {"phase_id": phase_id, "stage": stage, "holder": actor.principal})
    return regions(plane, phase_id)


def release(plane: Plane, phase_id: str, *, actor: Actor, delivery_id: str) -> SwarmPhaseRegions:
    """held -> resumed -> running, back into the stage the hold was placed in; never a guessed stage."""
    ident(delivery_id, "delivery_id")
    with plane.tx():
        stage, _ = _stored(plane, phase_id)
        record = plane.require(FEATURE, phase_id)
        if not _seen(record, delivery_id):
            history = record.data.get("history") or {}
            if record.state not in ("held", "resumed"):
                raise SwarmError(ErrorCode.E_CONTRACT, f"phase {phase_id} is not held")
            if not actor.human and actor.principal != history.get("holder"):
                raise SwarmError(ErrorCode.E_POLICY, "release needs the principal that placed the hold, or a human")
            origin = history.get("origin_stage")
            if origin is None:
                record.data["needs_human"] = True
                plane.save(record)
            else:
                _mark(record, delivery_id)
                if stage != origin:
                    record.data["needs_human"] = True
                if record.state == "held":
                    plane.move(record, "resumed", actor=actor.principal)
                if stage == origin:
                    record.data["needs_human"] = False
                    plane.move(record, "running", actor=actor.principal)
                    plane.emit("swarm.phase.resumed", {"phase_id": phase_id, "stage": origin, "by": actor.principal})
                elif record.state == "resumed" and actor.human:
                    # a human force-release is the escape from a resumed phase whose stage moved
                    record.data["needs_human"] = False
                    plane.move(record, "running", actor=actor.principal)
                    plane.emit("swarm.phase.resumed", {"phase_id": phase_id, "stage": stage, "by": actor.principal})
                elif record.state == "resumed":
                    raise SwarmError(ErrorCode.E_POLICY,
                                     "phase is resumed but its stage moved; a human must move the stage or force-release")
                _verify(plane, record)
    _apply_deferred(plane, phase_id)
    return regions(plane, phase_id)


def _apply_deferred(plane: Plane, phase_id: str) -> None:
    """A verdict that arrived during the hold reaches the stage region once the phase is free again.

    Verdicts that need a payload this region does not keep (debt, awaiting) stay in the verdict region only.
    """
    record = plane.require(FEATURE, phase_id)
    deferred = record.data.get("deferred")
    if record.state not in ("running", "verified") or not deferred:
        return
    value = record.data["verdict"]
    with plane.tx():  # pop first (committed) so a crash after apply cannot re-apply the verdict
        record = plane.require(FEATURE, phase_id)
        record.data.pop("deferred", None)
        plane.save(record)
    if value in (PhaseVerdict.PASSED.value, PhaseVerdict.GAPS_FOUND.value, PhaseVerdict.FAILED.value):
        try:
            PhaseStateStore(plane.store.path).apply_verdict(
                phase_id, value, correlation_id=deferred["correlation_id"], evidence_digest=deferred["evidence_digest"])
        except Exception:
            with plane.tx():
                record = plane.require(FEATURE, phase_id)
                record.data.setdefault("deferred", deferred)
                plane.save(record)
            raise


def apply_verdict(plane: Plane, phase_id: str, verdict: PhaseVerdict | str, *, correlation_id: str,
                  delivery_id: str, evidence_digest: str | None = None) -> SwarmPhaseRegions:
    """Held: only the verdict region updates. Not held: the single phase verdict writer applies it."""
    ident(delivery_id, "delivery_id")
    try:
        value = PhaseVerdict(verdict).value
    except ValueError:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown verdict {verdict!r}") from None
    record = plane.get(FEATURE, phase_id)
    if record is not None and record.state in ("held", "resumed"):
        with plane.tx():
            record = plane.require(FEATURE, phase_id)
            if not _seen(record, delivery_id):
                _mark(record, delivery_id)
                record.data["verdict"] = value
                record.data["deferred"] = {"correlation_id": ident(correlation_id, "correlation_id"),
                                           "evidence_digest": evidence_digest}
                plane.save(record)
        return regions(plane, phase_id)
    PhaseStateStore(plane.store.path).apply_verdict(phase_id, value, correlation_id=correlation_id, evidence_digest=evidence_digest)
    with plane.tx():
        record = plane.create(FEATURE, phase_id, {})
        record.data["verdict"] = value
        _verify(plane, plane.save(record))
    return regions(plane, phase_id)


def _verify(plane: Plane, record: Record) -> None:
    """running -> verified once the verdict region has passed and no hold is active."""
    verdict = record.data.get("verdict") or _stored(plane, record.key)[1]
    if record.state == "running" and verdict == PhaseVerdict.PASSED.value:
        plane.move(record, "verified", actor="verdict")
    else:
        plane.save(record)
