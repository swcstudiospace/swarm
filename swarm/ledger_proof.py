"""Ledger-as-audit-spine proof helpers (X6 ledger audit spine).

Honesty rule (X6 PLAN, Discuss): a local-only proof is labeled ``local-only``,
NEVER "chain intact". Only a fully linked hash/prev chain verifies as
``intact``. Swarm mints no chain (one-writer rule: the ledger owns chaining);
local runlog rows (``ts``/``type``/``source``/``correlation``/``task``/
``payload``/``msg_id`` -- note the ABSENCE of ``hash``/``prev`` fields) can
only prove order/gap/coverage.

Three entry points:

- :func:`collect` -- events from the local runlog (landed) or the Substrate
  ``events_query`` surface IF the tool answers to an MCP probe (fail-open:
  absent/unreachable -> explicit ``unavailable`` naming the dependency,
  never silent).
- :func:`verify` -- WITH ``hash``/``prev`` fields: end-to-end chain check
  (``intact`` / ``gap-at-seq-N`` / ``event-mismatch``). WITHOUT them:
  order/gap/coverage proof labeled ``local-only``. An unavailable-ledger
  envelope verifies as ``unverifiable``, never ``intact``.
- :func:`resolve_dispute` -- ledger governs; returns the tee-able
  disagreement payload.

Gate evidence: cite ledger seqs/entry ids when present, else local msg_ids
with the source marked (provenance survives rotation via the handover,
not the log path).
"""

from __future__ import annotations

from collections import Counter
from itertools import accumulate, islice
from typing import Any, Mapping
from .continuum import kernel

LEDGER_TOOL = "events_query"
LEDGER_DEPENDENCY = (
    "substrate events_query/read surface "
    "(no Substrate events_query/read surface exists yet; "
    "the ledger-alone proof activates when it lands)"
)
DISAGREEMENT_EVENT_TYPE = "ledger.disagreement"
DISAGREEMENT_TEE_REGISTRATION = (
    "pending: TYPE_KINDS['ledger.disagreement'] = 'warning' "
    "in swarm/substrate_tee.py (owned outside this unit; until registered, "
    "the disagreement record is local-only via runlog.emit)"
)

_GENESIS_PREVS = (None, "", "0", "genesis")


def _ledger_events(value: Any) -> list[Any] | None:
    """Ledger ``events_query`` payload -> event list, or None when malformed."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        events = value.get("events")
        return events if isinstance(events, list) else None
    return None


def collect(
    correlation_id: str,
    *,
    root: str | None = None,
    source: str = "local",
) -> dict[str, Any]:
    """Collect audit events for one correlation id from one source.

    ``source="local"`` reads the landed runlog. ``source="ledger"`` probes
    the hypothetical ``events_query`` MCP tool via
    ``substrate_client.mcp_call_outcome``: ``ok`` activates the ledger branch;
    any other outcome (``off``/``unreachable``/``error``/``refused``/
    ``busy``) returns ``state: unavailable`` naming :data:`LEDGER_DEPENDENCY`
    -- never a silent empty proof.
    """
    if source == "local":
        from .runlog import read_events

        events = read_events(correlation_id=correlation_id, root=root)
        return {
            "source": "local",
            "state": "ok",
            "correlation_id": correlation_id,
            "events": events,
        }
    if source == "ledger":
        from . import substrate_client

        outcome = substrate_client.mcp_call_outcome(LEDGER_TOOL, {"correlation_id": correlation_id})
        if outcome.status != "ok":
            return {
                "source": "ledger",
                "state": "unavailable",
                "correlation_id": correlation_id,
                "dependency": LEDGER_DEPENDENCY,
                "reason": outcome.status,
                "detail": outcome.detail,
                "events": [],
            }
        ledger_events = _ledger_events(outcome.value)
        if ledger_events is None:
            return {
                "source": "ledger",
                "state": "error",
                "correlation_id": correlation_id,
                "dependency": LEDGER_DEPENDENCY,
                "reason": "malformed",
                "detail": "events_query reply held no event list",
                "events": [],
            }
        return {
            "source": "ledger",
            "state": "ok",
            "correlation_id": correlation_id,
            "events": ledger_events,
        }
    raise ValueError(f"unknown ledger_proof source: {source!r}")


def _is_envelope(obj: Any) -> bool:
    return isinstance(obj, Mapping) and "source" in obj and "state" in obj and "events" in obj


def verify(
    events_or_envelope: list[Mapping[str, Any]] | Mapping[str, Any],
    *,
    source: str = "local",
) -> dict[str, Any]:
    """Verify one event set; see the module docstring for the honesty rule.

    Accepts either an event list or a :func:`collect` envelope. An envelope
    whose ``state`` is not ``ok`` (e.g. unreachable ledger) verifies as
    ``unverifiable`` -- never ``intact``.
    """
    if isinstance(events_or_envelope, Mapping) and _is_envelope(events_or_envelope):
        envelope: Mapping[str, Any] = events_or_envelope
        if envelope["state"] != "ok":
            return {
                "verdict": "unverifiable",
                "source": envelope.get("source", source),
                "chain": False,
                "reason": envelope.get("reason", envelope.get("state")),
                "detail": envelope.get("detail", ""),
                "dependency": envelope.get("dependency", LEDGER_DEPENDENCY),
                "event_count": 0,
            }
        inner: Any = envelope["events"]
        return verify(inner, source=str(envelope.get("source", source)))
    events: list[Any] = list(events_or_envelope)
    chained = any(isinstance(e, Mapping) and ("hash" in e or "prev" in e) for e in events)
    if chained:
        return _verify_chain(events, source)
    if source == "ledger" and not events:
        return {
            "verdict": "unverifiable",
            "source": source,
            "chain": False,
            "reason": "empty",
            "detail": "ledger returned no events for this correlation",
            "dependency": LEDGER_DEPENDENCY,
            "event_count": 0,
        }
    return _verify_local(events, source)


def _seq_label(event: Mapping[str, Any], index: int) -> str:
    seq = event.get("seq")
    return f"seq {seq}" if isinstance(seq, int) else f"index {index}"


def _verify_chain(events: list[Mapping[str, Any]], source: str) -> dict[str, Any]:
    if all(isinstance(e, Mapping) and isinstance(e.get("seq"), int) for e in events):
        ordered = sorted(events, key=lambda e: e["seq"])
    else:
        ordered = list(events)

    malformed = next(
        (
            (pos, event)
            for pos, event in enumerate(ordered)
            if not isinstance(event, Mapping) or "hash" not in event or "prev" not in event
        ),
        None,
    )
    if malformed is not None:
        pos, event = malformed
        return {
            "verdict": "event-mismatch",
            "source": source,
            "chain": True,
            "at_seq": event.get("seq") if isinstance(event, Mapping) else None,
            "detail": f"{_seq_label(event, pos) if isinstance(event, Mapping) else f'index {pos}'}: "
            "record is missing hash/prev chain fields",
            "event_count": len(ordered),
        }
    first_prev = ordered[0]["prev"]
    if first_prev not in _GENESIS_PREVS and first_prev != ordered[0].get("hash"):
        return {
            "verdict": "event-mismatch",
            "source": source,
            "chain": True,
            "at_seq": ordered[0].get("seq"),
            "detail": f"{_seq_label(ordered[0], 0)}: prev {first_prev!r} is not a genesis anchor; chain prefix is missing",
            "event_count": len(ordered),
        }
    seqs: list[Any] = [e.get("seq") for e in ordered]
    if all(isinstance(s, int) for s in seqs):
        first_seq: int = seqs[0]
        gap = next((pos for pos in range(1, len(seqs)) if seqs[pos] != first_seq + pos), None)
        if gap is not None:
            expected = first_seq + gap
            return {
                "verdict": f"gap-at-seq-{expected}",
                "source": source,
                "chain": True,
                "at_seq": expected,
                "detail": f"seq {expected} is missing between seq {seqs[gap - 1]} and seq {seqs[gap]}",
                "event_count": len(ordered),
            }
    broken = next((pos for pos in range(1, len(ordered)) if ordered[pos]["prev"] != ordered[pos - 1]["hash"]), None)
    if broken is not None:
        return {
            "verdict": "event-mismatch",
            "source": source,
            "chain": True,
            "at_seq": ordered[broken].get("seq"),
            "detail": f"{_seq_label(ordered[broken], broken)}: prev "
            f"{ordered[broken]['prev']!r} != hash "
            f"{ordered[broken - 1]['hash']!r} of {_seq_label(ordered[broken - 1], broken - 1)}",
            "event_count": len(ordered),
        }
    cites = [f"seq:{e['seq']}" if isinstance(e.get("seq"), int) else f"index:{pos}" for pos, e in enumerate(ordered)]
    return {
        "verdict": "intact",
        "source": source,
        "chain": True,
        "event_count": len(ordered),
        "cites": cites,
    }


def _verify_local(events: list[Mapping[str, Any]], source: str) -> dict[str, Any]:
    """Order/gap/coverage proof over chain-less records. Never ``intact``."""
    seen: set[Any] = set()
    duplicates: list[Any] = []

    def note_msg_id(msg_id: Any) -> None:
        if msg_id in seen and msg_id not in duplicates:
            duplicates.append(msg_id)
        seen.add(msg_id)

    kernel.each(
        note_msg_id,
        (msg_id for event in events if isinstance(event, Mapping) and (msg_id := event.get("msg_id")) is not None),
    )
    stamps = [ts for event in events if isinstance(event, Mapping) and isinstance(ts := event.get("ts"), str)]
    # Each stamp against the high-water mark of all stamps before it.
    out_of_order = sum(ts < high for ts, high in zip(islice(stamps, 1, None), accumulate(stamps, max)))
    kinds = (event.get("type") if isinstance(event, Mapping) else None for event in events)
    inventory: dict[str, int] = dict(Counter(kind if isinstance(kind, str) else "<missing>" for kind in kinds))
    cites = [f"msg_id:{event['msg_id']}" for event in events if isinstance(event, Mapping) and event.get("msg_id") is not None]
    complete = not duplicates and out_of_order == 0
    return {
        "verdict": "local-only",
        "source": source,
        "chain": False,
        "complete": complete,
        "event_count": len(events),
        "out_of_order": out_of_order,
        "duplicates": duplicates,
        "inventory": inventory,
        "cites": cites,
        "note": "local runlog rows carry no hash/prev fields: order/gap/coverage only, never a chain-intact claim",
    }


def resolve_dispute(
    local_proof: Mapping[str, Any],
    ledger_proof: Mapping[str, Any],
    *,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Resolve a local/ledger disagreement: the ledger governs.

    Returns the governing (ledger) account plus a tee-able disagreement
    payload shaped for ``runlog.emit`` (``(event_type, payload, source)``);
    the handover cites the ledger account. Fires for real when both sources
    exist; until then it is exercised via fixtures.
    """
    local_verdict = local_proof.get("verdict")
    ledger_verdict = ledger_proof.get("verdict")
    disagreement = local_verdict != ledger_verdict
    payload: dict[str, Any] = {
        "decision": "ledger-governs",
        "local_verdict": local_verdict,
        "ledger_verdict": ledger_verdict,
        "disagreement": disagreement,
        "correlation_id": correlation_id,
    }
    return {
        "decision": "ledger-governs",
        "account": dict(ledger_proof),
        "local_proof": dict(local_proof),
        "ledger_proof": dict(ledger_proof),
        "disagreement": disagreement,
        "tee": {
            "type": DISAGREEMENT_EVENT_TYPE,
            "payload": payload,
            "source": "ledger_proof",
            "registration": DISAGREEMENT_TEE_REGISTRATION,
        },
        "handover_note": "cite the ledger account (ledger seqs/entry ids); provenance survives rotation via the handover, not the log path",
    }
