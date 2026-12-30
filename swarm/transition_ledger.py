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
        # A ledgered claim with no citation cannot be traced, so it is
        # reported (and counted) as not ledgered: results, counts, and
        # the trace must agree about every record.
        traced = bool(outcome.ledgered and outcome.citation is not None)
        results.append({
            "msg_id": record.get("msg_id"),
            "type": record.get("type"),
            "ledgered": traced,
            "status": outcome.status,
            "detail": outcome.detail,
        })
        if not traced:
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
        "ledgered": sum(1 for r in results if r["ledgered"]),
        "refused": sum(1 for r in results if not r["ledgered"]),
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
    seen_msg_ids: set[str] = set()
    cited_seqs: list[int] = []
    inferred = correlation_id
    for position, entry in enumerate(trace):
        if not isinstance(entry, Mapping):
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "trace entry is not a mapping"}
        raw_citation = entry.get("citation")
        citation = raw_citation if isinstance(raw_citation, Mapping) else {}
        msg_id = entry.get("msg_id")
        if not isinstance(msg_id, str) or not msg_id:
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "trace entry carries no usable msg_id"}
        if msg_id in seen_msg_ids:
            return {"status": "broken", "detail": f"duplicate-at-{position}",
                    "reason": "trace cites the same msg_id twice"}
        seen_msg_ids.add(msg_id)
        seq = citation.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < len(records):
            return {"status": "broken", "detail": f"broken-at-{position}",
                    "reason": "cited record absent from the ledger"}
        record = records[seq]
        entry_type = entry.get("type")
        if (record.get("msg_id") != msg_id
                or not isinstance(entry_type, str)
                or entry_type not in TRANSITION_TYPES
                or entry_type != record.get("type")
                or citation.get("ledger") != "runlog"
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
    if inferred is None:
        # No correlation supplied and none inferable (empty trace, or
        # cited records carrying none): completeness cannot be
        # established, so never intact on partial evidence.
        return {"status": "broken", "detail": f"truncated-at-{len(trace)}",
                "reason": "trace carries no correlation_id and none could be "
                          "inferred from its cited records"}
    transition_seqs = [
        i for i, rec in enumerate(records)
        if rec.get("correlation_id") == inferred
        and isinstance(rec.get("type"), str) and rec.get("type") in TRANSITION_TYPES
    ]
    # One refusal excludes exactly one seq, chosen by record identity:
    # a payload ``seq`` when present, else the earliest uncited,
    # unexcluded transition matching its msg_id/swarm_type. A cited
    # seq is never excluded, so a refused duplicate cannot exclude (or
    # be masked by) a ledgered duplicate sharing its msg_id.
    cited_set = set(cited_seqs)
    refused_seqs: set[int] = set()
    for rec in records:
        if rec.get("type") != "ledger.refused" or rec.get("correlation_id") != inferred:
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), Mapping) else {}
        target: int | None = None
        hinted = payload.get("seq")
        if (isinstance(hinted, int) and not isinstance(hinted, bool)
                and hinted in transition_seqs and hinted not in cited_set
                and hinted not in refused_seqs):
            # The hint is trusted only when it names this refusal's own
            # record (same msg_id/swarm_type guard as the fallback below);
            # otherwise it could exclude a different, ledgered transition
            # and mask a truncated trace.
            hinted_record = records[hinted]
            hinted_swarm_type = payload.get("swarm_type")
            if (hinted_record.get("msg_id") == payload.get("msg_id")
                    and (hinted_swarm_type is None
                         or hinted_record.get("type") == hinted_swarm_type)):
                target = hinted
        if target is None:
            for seq in transition_seqs:
                if seq in cited_set or seq in refused_seqs:
                    continue
                candidate = records[seq]
                if candidate.get("msg_id") != payload.get("msg_id"):
                    continue
                swarm_type = payload.get("swarm_type")
                if swarm_type is not None and candidate.get("type") != swarm_type:
                    continue
                target = seq
                break
        if target is not None:
            refused_seqs.add(target)
    expected_seqs = [i for i in transition_seqs if i not in refused_seqs]
    if cited_seqs != expected_seqs:
        return {"status": "broken", "detail": f"truncated-at-{len(trace)}",
                "reason": f"trace has {len(trace)} entries but correlation "
                          f"{inferred!r} has {len(expected_seqs)} ledgered transitions"}
    return {"status": "intact", "detail": f"{len(trace)} transitions chained",
            "head": chain if trace else GENESIS}
