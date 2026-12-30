"""Hash-chained ledgering of graph-state transitions (SPE-47426, P-SPE-20 Phase 6).

Phase 4 (SPE-47418, :mod:`swarm.verified_ledger`) built the gated pattern:
a record reaches the ledger strictly downstream of verification. This
module completes that pattern for one record class — graph-state
transitions — and adds the trace a Phase 6 audit needs:

1. **Collect** the transition records of one correlation from the local
   append-only runlog, in ledger order. Only transition record types are
   in scope (:data:`TRANSITION_TYPES`); every other record is ignored,
   never ledgered by this path.
2. **Ledger** each transition through
   :func:`swarm.verified_ledger.ledger_record`. A transition that fails
   verification (tampered, absent, unattributed) is refused by that
   module, is *not* teed, and appears in the result as a labelled refusal
   — it never enters the trace chain.
3. **Chain** the ledgered transitions into a trace chain: each entry
   carries the transition's ledger citation (``{ledger, seq, msg_id,
   digest}``) and a ``chain`` hash linking it to the previous entry
   (``sha256(prev_chain + digest)``, genesis for the first entry). The
   chain is a Swarm-side *trace* over citations — it proves a verified
   event traces to its ledger record and that the ledgered sequence is
   complete and in order. It does not mint the ledger's own chain:
   GreptimeDB chaining stays Substrate's, under the one-writer rule
   (ADR 0004), exactly as :mod:`swarm.ledger_proof` states.

:func:`verify_trace` re-derives the chain from the runlog records the
citations name: any missing record, digest mismatch, broken link,
reordering, duplicate citation, or truncation (a trace shorter than the
correlation's ledgered transitions, refusals excluded) verifies as
``broken-at-<index>`` / ``event-mismatch`` / ``truncated-at-<n>`` —
never ``intact`` on partial evidence.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

from . import ledger_gates, runlog, verified_ledger

__all__ = [
    "TRANSITION_TYPES",
    "GENESIS",
    "ledger_transitions",
    "trace_for_transition",
    "verify_trace",
]

#: Record types that are graph-state transitions for this programme.
#: Every entry is an existing tee-registered type (swarm/substrate_tee.py).
TRANSITION_TYPES = frozenset({
    "swarm.task.transitioned",  # dataplane statechart transition (swarm.dataplane.statechart)
    "task.transition",          # A01 task state move (scripts/orch_status)
    "loop.transition",          # F1 loop-contract transition (swarm.loop_contract)
    "htil.transition",          # HTIL answer-driven scheduler transition (swarm.htil_bus, E6)
})

#: The chain value before the first ledgered transition.
GENESIS = "genesis"


def _chain_link(prev_chain: str, digest: str) -> str:
    """One trace-chain link: sha256 over the previous link and this digest."""
    return hashlib.sha256(f"{prev_chain}:{digest}".encode("utf-8")).hexdigest()


def _transitions(correlation_id: str, *, root: str | Path | None,
                 state_dir: str | Path | None) -> list[dict[str, Any]]:
    """The correlation's transition records, in ledger (runlog) order."""
    records = runlog.read_events(correlation_id=correlation_id, root=root, state_dir=state_dir)
    return [rec for rec in records if rec.get("type") in TRANSITION_TYPES]


def ledger_transitions(
    correlation_id: str,
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
    verifier: ledger_gates.LedgerVerifier | None = None,
    tee_fn: verified_ledger.TeeFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Ledger every graph-state transition of one correlation, with a trace chain.

    Returns ``{correlation_id, transitions_found, ledgered, refused,
    trace, results}``: ``trace`` holds one entry per *ledgered*
    transition, in order, each ``{index, type, msg_id, citation, chain}``;
    ``results`` holds one entry per transition found, ledgered or
    refused (``{msg_id, type, ledgered, status, detail}``), so a refusal
    is visible in the outcome and never silently dropped from the count.
    """
    found = _transitions(correlation_id, root=root, state_dir=state_dir)
    outcomes = verified_ledger.ledger_records(
        found, root=root, state_dir=state_dir, verifier=verifier, tee_fn=tee_fn, env=env,
    )
    trace: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    chain = GENESIS
    for record, outcome in zip(found, outcomes):
        results.append({
            "msg_id": record.get("msg_id"),
            "type": record.get("type"),
            "ledgered": outcome.ledgered,
            "status": outcome.status,
            "detail": outcome.detail,
        })
        if not outcome.ledgered or outcome.citation is None:
            continue
        chain = _chain_link(chain, outcome.citation["digest"])
        trace.append({
            "index": len(trace),
            "type": record.get("type"),
            "msg_id": record.get("msg_id"),
            "citation": outcome.citation,
            "chain": chain,
        })
    return {
        "correlation_id": correlation_id,
        "transitions_found": len(found),
        "ledgered": len(trace),
        "refused": len(found) - len(trace),
        "trace": trace,
        "results": results,
    }


def trace_for_transition(
    msg_id: str,
    trace: list[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """The trace entry for one transition's ``msg_id``, or None when absent.

    This is the Phase 6 proof in one lookup: a verified transition event
    (named by ``msg_id``) traces to exactly one ledger record (its
    citation) at exactly one chain position.
    """
    for entry in trace:
        if entry.get("msg_id") == msg_id:
            return dict(entry)
    return None


def verify_trace(
    trace: list[Mapping[str, Any]],
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Re-derive a trace chain from the runlog and check every link.

    ``intact`` only when every cited record is still in the runlog,
    digest-equal to its citation, in citation order, and every chain
    link recomputes. The cited record is located by the citation's
    ``seq``, never by ``msg_id`` alone, so a duplicate ``msg_id`` later
    in the runlog cannot shadow the record a citation names; a repeated
    ``msg_id`` *within the trace* is a duplicate citation, not a second
    entry. Completeness is checked too: the cited seqs must be exactly
    the correlation's ledgered transition seqs (its transition records
    minus those named by a ``ledger.refused`` record), so a truncated
    trace — a deleted suffix included — verifies as broken, never
    intact. ``correlation_id`` names the correlation when the trace
    itself is empty; otherwise it is inferred from the cited records.
    Anything else names the first failing index.
    """
    records = runlog.read_events(root=root, state_dir=state_dir)
    chain = GENESIS
    last_seq = -1
    seen_msg_ids: set[Any] = set()
    cited_seqs: list[int] = []
    inferred = correlation_id
    for position, entry in enumerate(trace):
        citation = entry.get("citation") or {}
        msg_id = entry.get("msg_id")
        if msg_id is not None and msg_id in seen_msg_ids:
            return {"status": "broken", "detail": f"duplicate-at-{position}",
                    "reason": "trace cites the same msg_id twice"}
        if msg_id is not None:
            seen_msg_ids.add(msg_id)
        seq = citation.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < len(records):
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "cited record absent from the ledger"}
        record = records[seq]
        if (record.get("msg_id") != msg_id
                or (citation.get("msg_id") is not None and citation.get("msg_id") != msg_id)
                or citation.get("digest") != ledger_gates.record_digest(record)):
            return {"status": "broken", "detail": f"event-mismatch-at-{position}",
                    "reason": "citation does not match the ledger record it names"}
        rec_corr = record.get("correlation_id")
        if inferred is None:
            inferred = rec_corr if isinstance(rec_corr, str) else None
        elif rec_corr is not None and rec_corr != inferred:
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "trace entries span more than one correlation"}
        if seq <= last_seq:
            return {"status": "broken", "detail": f"out-of-order-at-{position}",
                    "reason": "trace entries are not in ledger order"}
        last_seq = seq
        cited_seqs.append(seq)
        chain = _chain_link(chain, citation["digest"])
        if entry.get("chain") != chain:
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "chain link does not recompute"}
        if entry.get("index") != position:
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "trace index does not match its position"}
    if inferred is not None:
        refused_ids = set()
        for rec in records:
            if rec.get("type") == "ledger.refused" and rec.get("correlation_id") == inferred:
                payload = rec.get("payload") if isinstance(rec.get("payload"), Mapping) else {}
                if payload.get("msg_id") is not None:
                    refused_ids.add(payload.get("msg_id"))
        expected_seqs = [
            i for i, rec in enumerate(records)
            if rec.get("correlation_id") == inferred
            and rec.get("type") in TRANSITION_TYPES
            and rec.get("msg_id") not in refused_ids
        ]
        if cited_seqs != expected_seqs:
            return {"status": "broken", "detail": f"truncated-at-{len(trace)}",
                    "reason": f"trace has {len(trace)} entries but correlation "
                              f"{inferred!r} has {len(expected_seqs)} ledgered transitions"}
    return {"status": "intact", "detail": f"{len(trace)} transitions chained",
            "head": chain if trace else GENESIS}
