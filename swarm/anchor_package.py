"""Solana root preparation — dry-run package (SPE-47427) and the
submit-boundary record (SPE-47428), P-SPE-20 Phase 6.

A dry-run anchor package for one correlation, built from the Phase 6
transition trace (:mod:`swarm.transition_ledger`):

- ``root`` — computed by :func:`swarm.anchor_proof.anchor_position`
  over the trace entries, so the root is the existing U28 dry-run
  computation (``dry-run-anchor:``-prefixed, deterministic), never a
  fabricated live root.
- ``counts`` — reconciled before the package is issued: transitions
  found must equal ledgered plus refused, and the root must have been
  computed over every transition found (so any refusal, which the root
  cannot cover, leaves the package ``reconciled: False``) — never
  silently normalised.
- ``payload`` — the devnet submit payload *shape* (root, counts, hour,
  correlation), produced and inspected here, and explicitly
  **unexecuted**: ``submit.executed`` is ``False`` and
  ``submit.gate`` names SPE-45268, the owner's separate gated action.
  This module contains no signing, no key material, and no chain
  submission path — the boundary is stated in the package itself, not
  crossed (SPE-47428).

:func:`inspect_package` re-derives the root and the counts from the
trace and reports whether a package still matches them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from . import anchor_proof, transition_ledger

__all__ = ["SUBMIT_GATE", "build_package", "inspect_package"]

#: The owner's separate gated action for the first live anchor submit.
SUBMIT_GATE = "SPE-45268"


def build_package(
    correlation_id: str,
    *,
    hour: str | None = None,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
    verifier: Any = None,
    tee_fn: Any = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the dry-run anchor package for one correlation's transitions.

    Ledgers the correlation's transitions (Phase 6, SPE-47426), computes
    the dry-run root over the resulting trace, reconciles the counts,
    and returns the package with the submit step unexecuted.
    """
    ledgered = transition_ledger.ledger_transitions(
        correlation_id, root=root, state_dir=state_dir,
        verifier=verifier, tee_fn=tee_fn, env=env,
    )
    trace = ledgered["trace"]
    position = anchor_proof.anchor_position(correlation_id, hour=hour, events=trace)
    counts = {
        "transitions_found": ledgered["transitions_found"],
        "transitions_ledgered": ledgered["ledgered"],
        "transitions_refused": ledgered["refused"],
        "root_event_count": position["event_count"],
    }
    # Reconciled only when every transition found is accounted for
    # (ledgered + refused) *and* the root covers all of them: with any
    # refusal the root was computed over a subset trace, so
    # ledgered == root_event_count alone would mask incomplete coverage.
    reconciled = (
        counts["transitions_found"]
        == counts["transitions_ledgered"] + counts["transitions_refused"]
        and counts["transitions_ledgered"] == counts["root_event_count"]
        and counts["transitions_found"] == counts["root_event_count"]
    )
    return {
        "mode": "dry-run",
        "correlation_id": correlation_id,
        "hour": position["hour"],
        "root": position["root"],
        "root_source": position["root_source"],
        "counts": counts,
        "reconciled": reconciled,
        "trace_head": trace[-1]["chain"] if trace else transition_ledger.GENESIS,
        "payload": {
            "root": position["root"],
            "event_count": position["event_count"],
            "hour": position["hour"],
            "correlation_id": correlation_id,
        },
        "submit": {
            "executed": False,
            "gate": SUBMIT_GATE,
            "statement": (
                "Live anchor submit NOT performed by this programme; it remains "
                "the owner's separate gated action under SPE-45268."
            ),
        },
    }


def inspect_package(
    package: Mapping[str, Any],
    trace: list[Mapping[str, Any]],
) -> dict[str, Any]:
    """Check a package against the trace it claims to summarise.

    Recomputes the dry-run root over ``trace`` and compares the package
    root, the payload root, and the root event count against that
    recomputation (not against each other, so two equally forged roots
    cannot pass), and requires every trace entry to be a well-formed
    transition trace entry. Returns ``{ok, checks}`` with each check
    named, so an inspector sees exactly which claim failed.
    """
    position = anchor_proof.anchor_position(
        str(package.get("correlation_id", "")), hour=package.get("hour"), events=list(trace),
    )

    def _is_transition_entry(entry: Any) -> bool:
        return (
            isinstance(entry, Mapping)
            and entry.get("type") in transition_ledger.TRANSITION_TYPES
            and isinstance(entry.get("msg_id"), str) and bool(entry.get("msg_id"))
            and isinstance(entry.get("citation"), Mapping)
            and entry.get("chain") is not None
        )

    head = None
    if trace:
        head = trace[-1].get("chain") if isinstance(trace[-1], Mapping) else None
    else:
        head = transition_ledger.GENESIS
    checks = {
        "root_recomputes": package.get("root") == position["root"],
        "payload_root_matches": (package.get("payload") or {}).get("root") == position["root"],
        "count_matches_trace": (
            (package.get("counts") or {}).get("root_event_count") == position["event_count"]
            and len(trace) == position["event_count"]
            and all(_is_transition_entry(entry) for entry in trace)
        ),
        "trace_head_matches": package.get("trace_head") == head,
        "submit_unexecuted": (package.get("submit") or {}).get("executed") is False,
        "submit_gate_named": (package.get("submit") or {}).get("gate") == SUBMIT_GATE,
    }
    return {"ok": all(checks.values()), "checks": checks}
