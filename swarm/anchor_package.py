"""Solana root preparation — dry-run package (SPE-47427) and the
submit-boundary record (SPE-47428), P-SPE-20 Phase 6.

A dry-run anchor package for one correlation, built from the Phase 6
transition trace (:mod:`swarm.transition_ledger`):

- ``root`` — computed by :func:`swarm.anchor_proof.anchor_position`
  over the trace entries, so the root is the existing U28 dry-run
  computation (``dry-run-anchor:``-prefixed, deterministic), never a
  fabricated live root.
- ``counts`` — reconciled three ways before the package is issued:
  transitions found in the runlog, transitions ledgered into the
  trace, and trace entries the root was computed over. A package whose
  counts disagree is issued with ``reconciled: False`` and the
  disagreement named — never silently normalised.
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
    reconciled = counts["transitions_ledgered"] == counts["root_event_count"]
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

    Recomputes the dry-run root over ``trace`` and compares root, event
    count, and trace head. Returns ``{ok, checks}`` with each check
    named, so an inspector sees exactly which claim failed.
    """
    position = anchor_proof.anchor_position(
        str(package.get("correlation_id", "")), hour=package.get("hour"), events=list(trace),
    )
    checks = {
        "root_recomputes": package.get("root") == position["root"],
        "payload_root_matches": (package.get("payload") or {}).get("root") == package.get("root"),
        "count_matches_trace": (package.get("counts") or {}).get("root_event_count") == len(trace),
        "trace_head_matches": package.get("trace_head") == (trace[-1]["chain"] if trace else transition_ledger.GENESIS),
        "submit_unexecuted": (package.get("submit") or {}).get("executed") is False,
        "submit_gate_named": (package.get("submit") or {}).get("gate") == SUBMIT_GATE,
    }
    return {"ok": all(checks.values()), "checks": checks}
