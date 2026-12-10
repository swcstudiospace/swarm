"""Ledgering of verified events only (Phase 4 plumbing, SPE-47418).

Phase 4 of the Swarm 20-enhancement programme builds the shared patterns
once. This is the ledgering pattern: the rule that a transition or event
record reaches the fabric's ledger **strictly downstream of verification**
— nothing unverified is ledgered.

The ledger is GreptimeDB, owned and written by Substrate alone (ADR 0004,
one-writer rule); Swarm's only lawful road into it is the tee
(:mod:`swarm.substrate_tee`, POST /events). The tee's ordinary path is
fail-open and unconditional — every mapped record goes out. This module is
the gated path for records a caller needs to be able to *prove* were
ledgered:

1. The record offered must be the record the local append-only runlog
   actually holds — found by ``msg_id``, and digest-equal
   (:func:`swarm.ledger_gates.record_digest`) to the ledger's own copy. A
   caller offering a mutated copy is refused as ``mismatch``: what gets
   ledgered is the ledger's record, never the caller's claim about it.
2. The record's citation (``{ledger, seq, msg_id, digest}``) must verify
   through a :class:`swarm.ledger_gates.LedgerVerifier` — by default the
   runlog verifier, the same machinery SW-6 gate assessments bind to.
   ``unverifiable`` (absent from the ledger, rotated away, no verifier)
   and ``mismatch`` both refuse.
3. Only then is the record handed to the tee. Verification alone is not
   ledgering: if the tee does not accept it (substrate off, unbound
   graph, no token of its own), the result says so — ``ledgered`` is
   true only when the tee accepted.

A refusal is a returned, labelled :class:`LedgerResult` plus a local
``ledger.refused`` runlog record (never teed itself) — never silent, and
never a raise: like every emission path in this repo, ledgering must not
disturb the host program. A caller in a fabric-required mode (E1) gates
on ``result.ledgered``; an advisory caller records and proceeds.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from . import ledger_gates, runlog, substrate_tee
from .ledger_gates import LedgerVerifier, RunlogLedgerVerifier

__all__ = ["LedgerResult", "ledger_record", "ledger_records"]

# The tee's own signature: (record, ctx_root, *, env) -> bool.
TeeFn = Callable[..., bool]


@dataclass(frozen=True)
class LedgerResult:
    """What one ledgering attempt came to.

    ``ledgered`` is true only when the record verified AND the tee
    accepted it. ``status`` is the verification axis: ``verified``,
    ``unverifiable``, ``mismatch``, or ``unattributed`` (the record
    carries no ``msg_id``, so it cannot be cited at all). ``teed`` is
    meaningful only when ``status == "verified"``.
    """

    ledgered: bool
    status: str
    detail: str
    citation: dict[str, Any] | None = None
    teed: bool = False


def _refuse(
    record: Mapping[str, Any],
    status: str,
    detail: str,
    *,
    citation: dict[str, Any] | None = None,
    teed: bool = False,
    root: str | Path | None,
    state_dir: str | Path | None,
) -> LedgerResult:
    """Record the refusal locally (labelled, never teed) and return it."""
    try:
        runlog.emit(
            "ledger.refused",
            {
                "action": "ledger.refused",
                "msg_id": record.get("msg_id"),
                "swarm_type": record.get("type"),
                "status": status,
                "detail": detail,
            },
            source="verified_ledger",
            correlation_id=record.get("correlation_id") if isinstance(record.get("correlation_id"), str) else None,
            task_id=record.get("task_id") if isinstance(record.get("task_id"), str) else None,
            root=root,
            state_dir=state_dir,
            tee=False,
        )
    except Exception:  # noqa: BLE001 - the refusal record must never disturb the caller either
        pass
    return LedgerResult(ledgered=False, status=status, detail=detail, citation=citation, teed=teed)


def ledger_record(
    record: Mapping[str, Any],
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
    verifier: LedgerVerifier | None = None,
    tee_fn: TeeFn | None = None,
    env: Mapping[str, str] | None = None,
) -> LedgerResult:
    """Ledger one runlog record, strictly downstream of verification.

    ``record`` is the caller's copy of a runlog record; the ledger's own
    copy (found by ``msg_id`` under ``root`` / ``state_dir``) is what is
    verified and, on success, teed. ``verifier`` defaults to
    :class:`swarm.ledger_gates.RunlogLedgerVerifier` over the same root;
    ``tee_fn`` defaults to :func:`swarm.substrate_tee.tee`.
    """
    msg_id = record.get("msg_id")
    if not isinstance(msg_id, str) or not msg_id:
        return _refuse(record, "unattributed", "record carries no msg_id; it cannot be cited in the ledger",
                       root=root, state_dir=state_dir)

    records = runlog.read_events(root=root, state_dir=state_dir)
    seq = next((i for i, rec in enumerate(records) if rec.get("msg_id") == msg_id), None)
    if seq is None:
        return _refuse(record, "unverifiable",
                       "record is not in the local ledger (never emitted here, or rotated away)",
                       root=root, state_dir=state_dir)
    held = records[seq]
    if ledger_gates.record_digest(dict(record)) != ledger_gates.record_digest(held):
        return _refuse(record, "mismatch",
                       f"the record offered differs from the ledger's record at seq {seq}; "
                       "only the ledger's own record can be ledgered",
                       root=root, state_dir=state_dir)

    citation = ledger_gates.citation_for_record(held, seq)
    checker = verifier if verifier is not None else RunlogLedgerVerifier(root=root, state_dir=state_dir)
    try:
        outcome = checker.verify(citation)
    except Exception as exc:  # noqa: BLE001 - a broken verifier demotes to unverifiable, never crashes
        outcome = {"status": "unverifiable", "detail": f"verifier error: {exc}"}
    if outcome.get("status") != "verified":
        return _refuse(record, str(outcome.get("status") or "unverifiable"),
                       str(outcome.get("detail") or "citation did not verify"),
                       citation=citation, root=root, state_dir=state_dir)

    send = tee_fn if tee_fn is not None else substrate_tee.tee
    try:
        teed = bool(send(held, root, env=env))
    except Exception:  # noqa: BLE001 - the tee never raises by contract; a foreign tee_fn might
        teed = False
    if not teed:
        return _refuse(record, "verified",
                       "citation verified, but the tee did not accept the record (substrate off, unbound "
                       "graph, or no token of its own): it stays local and is NOT ledgered",
                       citation=citation, teed=False, root=root, state_dir=state_dir)
    return LedgerResult(ledgered=True, status="verified",
                        detail="citation verified and the record was accepted by the tee "
                               "(Substrate /events; the ledger is Substrate's, one-writer)",
                        citation=citation, teed=True)


def ledger_records(
    records: list[Mapping[str, Any]],
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
    verifier: LedgerVerifier | None = None,
    tee_fn: TeeFn | None = None,
    env: Mapping[str, str] | None = None,
) -> list[LedgerResult]:
    """Ledger a batch, one :class:`LedgerResult` per record, in order. One refusal never stops the batch."""
    return [
        ledger_record(record, root=root, state_dir=state_dir, verifier=verifier, tee_fn=tee_fn, env=env)
        for record in records
    ]
