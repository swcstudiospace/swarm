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
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Check a package against the trace it claims to summarise.

    Recomputes the dry-run root over ``trace`` and compares the package
    root, the payload root, and the root event count against that
    recomputation (not against each other, so two equally forged roots
    cannot pass), requires every trace entry to be a well-formed
    transition trace entry, and verifies the trace itself against the
    runlog/ledger (:func:`swarm.transition_ledger.verify_trace`), so a
    forged package+trace pair whose root merely recomputes over its own
    fabricated citations still fails. Malformed untrusted input is
    reported as ``{ok: False, ...}``, never raised. Returns
    ``{ok, checks}`` with each check named, so an inspector sees
    exactly which claim failed.
    """
    check_names = (
        "root_recomputes", "payload_root_matches", "count_matches_trace",
        "trace_verifies", "trace_head_matches", "submit_unexecuted",
        "submit_gate_named",
    )

    def _failed() -> dict[str, Any]:
        return {"ok": False, "checks": dict.fromkeys(check_names, False)}

    if not isinstance(package, Mapping) or not isinstance(trace, (list, tuple)):
        return _failed()

    def _sub(key: str) -> Mapping[str, Any]:
        value = package.get(key)
        return value if isinstance(value, Mapping) else {}

    payload, counts, submit = _sub("payload"), _sub("counts"), _sub("submit")
    correlation_id = package.get("correlation_id")
    if not isinstance(correlation_id, str) or not correlation_id.strip():
        return _failed()
    raw_hour = package.get("hour")
    if raw_hour is not None and not (isinstance(raw_hour, str) and raw_hour.strip()):
        return _failed()
    try:
        position = anchor_proof.anchor_position(
            correlation_id, hour=raw_hour, events=list(trace),
        )
    except Exception:  # noqa: BLE001 - malformed input reports, never raises
        return _failed()

    def _is_transition_entry(entry: Any) -> bool:
        return (
            isinstance(entry, Mapping)
            and isinstance(entry.get("type"), str)
            and entry.get("type") in transition_ledger.TRANSITION_TYPES
            and isinstance(entry.get("msg_id"), str) and bool(entry.get("msg_id"))
            and isinstance(entry.get("citation"), Mapping)
            and entry.get("chain") is not None
        )

    trace_verifies = False
    if trace and all(isinstance(entry, Mapping) for entry in trace):
        try:
            verdict = transition_ledger.verify_trace(
                list(trace), root=root, state_dir=state_dir,
                correlation_id=correlation_id,
            )
            trace_verifies = (
                isinstance(verdict, Mapping) and verdict.get("status") == "intact"
            )
        except Exception:  # noqa: BLE001 - malformed traces report, never raise
            trace_verifies = False
    elif not trace:
        try:
            verdict = transition_ledger.verify_trace(
                [], root=root, state_dir=state_dir, correlation_id=correlation_id,
            )
            trace_verifies = (
                isinstance(verdict, Mapping) and verdict.get("status") == "intact"
            )
        except Exception:  # noqa: BLE001 - malformed input reports, never raises
            trace_verifies = False

    head = None
    if trace:
        head = trace[-1].get("chain") if isinstance(trace[-1], Mapping) else None
    else:
        head = transition_ledger.GENESIS
    checks = {
        "root_recomputes": (
            package.get("root") == position.get("root")
            and package.get("hour") == position.get("hour")
            and package.get("mode") == position.get("mode")
        ),
        "payload_root_matches": (
            payload.get("root") == position.get("root")
            and payload.get("hour") == position.get("hour")
            and payload.get("correlation_id") == correlation_id
        ),
        "count_matches_trace": (
            counts.get("root_event_count") == position.get("event_count")
            and payload.get("event_count") == position.get("event_count")
            and len(trace) == position.get("event_count")
            and all(_is_transition_entry(entry) for entry in trace)
        ),
        "trace_verifies": trace_verifies,
        "trace_head_matches": package.get("trace_head") == head,
        "submit_unexecuted": submit.get("executed") is False,
        "submit_gate_named": submit.get("gate") == SUBMIT_GATE,
    }
    return {"ok": all(checks.values()), "checks": checks}
