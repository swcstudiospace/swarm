"""Hourly-root anchor proof helpers (X7 anchored runs).

Honesty rule (X7 PLAN, Discuss): no anchor/verify surface exists anywhere in
code or docs yet, so the anchor branch is probed and fail-open. When the
``anchor_position`` surface (or the requested hour) is unlanded,
:func:`request_anchor` returns a ``pending`` record -- never a fabricated
root, never a block on close (async by design: close carries the pending
record, completion lands later). :func:`anchor_status` re-runs the probe to
complete a pending record once the surface/hour lands.

Four entry points (``request_anchor``/``anchor_status``/``anchor_section`` are
X7Anchor wave scope; ``verify_inclusion`` is X7Prove):

- :func:`request_anchor` -- probe the ``anchor_position`` surface at close;
  ``anchored`` when it answers with a root, ``pending`` otherwise.
- :func:`anchor_status` -- re-run the probe for a pending record; completes
  it to ``anchored`` when the surface/hour has landed, else ``pending`` again.
- :func:`anchor_section` -- the handover ``anchor`` section
  ``{status, root, hour, event_count, verify_entrypoint}`` (X7 PLAN design).
- :func:`verify_inclusion` -- extend an X6 chain proof to anchor inclusion
  (events -> hour root -> devnet memo); ``verified`` when landed,
  ``pending`` (re-runnable) otherwise.

7.3 law: this module holds no key material and makes no chain writes. It only
probes a read/query surface (``substrate_client.mcp_call_outcome`` with
:data:`ANCHOR_TOOL`) and cites the returned root. There are no signature
operations, no credential handling, no chain submissions -- a test pins that.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

ANCHOR_TOOL = "anchor_position"
ANCHOR_DEPENDENCY = (
    "substrate anchor_position query surface "
    "(no Substrate anchor-position surface exists yet; "
    "the anchored proof activates when it lands)"
)
#: fabric.py FUNCTIONS entry this proof cites (devnet=anchor). Read/cite only.
ANCHOR_FUNCTION = "anchor"

PENDING = "pending"
ANCHORED = "anchored"


def _hour_bucket(hour: str | None) -> str:
    """Caller hour, else the current UTC hour (``YYYY-MM-DDTHH:00Z``)."""
    if hour:
        return hour
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")


def _anchor_root(value: Any) -> str | None:
    """Ledger ``anchor_position`` payload -> root string, or None when absent."""
    if isinstance(value, dict):
        root = value.get("root")
        return root if isinstance(root, str) and root else None
    return None


def _pending(
    correlation_id: str,
    hour: str,
    event_count: int,
    *,
    reason: str,
    detail: str = "",
) -> dict[str, Any]:
    """A pending record: honest about the miss, re-runnable via anchor_status."""
    record: dict[str, Any] = {
        "status": PENDING,
        "correlation_id": correlation_id,
        "hour": hour,
        "root": None,
        "event_count": event_count,
        "verify_entrypoint": ANCHOR_TOOL,
        "reason": reason,
        "dependency": ANCHOR_DEPENDENCY,
    }
    if detail:
        record["detail"] = detail
    return record


def _anchored(
    correlation_id: str,
    hour: str,
    event_count: int,
    root: str,
) -> dict[str, Any]:
    return {
        "status": ANCHORED,
        "correlation_id": correlation_id,
        "hour": hour,
        "root": root,
        "event_count": event_count,
        "verify_entrypoint": ANCHOR_TOOL,
    }


def request_anchor(
    correlation_id: str,
    *,
    events: list[Mapping[str, Any]] | None = None,
    hour: str | None = None,
) -> dict[str, Any]:
    """Ask the anchor surface for this hour's root; never blocks close.

    Probes :data:`ANCHOR_TOOL` via ``substrate_client.mcp_call_outcome``:
    ``ok`` with a root activates the anchored branch; any other outcome
    (``off``/``unreachable``/``error``/``refused``/``busy``), a malformed
    reply, or a reply with no root returns ``status: pending`` naming
    :data:`ANCHOR_DEPENDENCY` -- never a silent empty proof, never an
    exception past the caller.
    """
    bucket = _hour_bucket(hour)
    event_count = len(events) if events is not None else 0
    try:
        from . import substrate_client

        outcome = substrate_client.mcp_call_outcome(
            ANCHOR_TOOL, {"hour": bucket, "correlation_id": correlation_id}
        )
    except Exception as exc:  # noqa: BLE001 - fail open: close carries pending
        return _pending(
            correlation_id, bucket, event_count,
            reason="error", detail=f"probe raised: {exc!r}"[:300],
        )
    if outcome.status != "ok":
        record = _pending(
            correlation_id, bucket, event_count, reason=outcome.status,
        )
        if outcome.detail:
            record["detail"] = outcome.detail
        return record
    root = _anchor_root(outcome.value)
    if root is None:
        return _pending(
            correlation_id, bucket, event_count,
            reason="malformed", detail="anchor_position reply held no root",
        )
    return _anchored(correlation_id, bucket, event_count, root)


def anchor_status(
    record: Mapping[str, Any],
    *,
    events: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-run the probe for a pending record; complete it when landed.

    Takes a :func:`request_anchor` record (its ``correlation_id`` and
    ``hour`` make the re-run address the same bucket) and returns a fresh
    record: ``anchored`` with the root once the surface/hour has landed,
    ``pending`` again otherwise. Already-``anchored`` records pass through
    unchanged. Re-running never raises for probe failures (fail-open).
    """
    if not isinstance(record, Mapping) or not record.get("correlation_id"):
        raise ValueError("anchor_status needs a request_anchor record (correlation_id)")
    if record.get("status") == ANCHORED:
        return dict(record)
    hour = record.get("hour") if isinstance(record.get("hour"), str) else None
    if events is not None:
        return request_anchor(record["correlation_id"], events=events, hour=hour)
    rerun = request_anchor(record["correlation_id"], hour=hour)
    stored = record.get("event_count")
    if isinstance(stored, int):
        # The re-probe carries no new events; the count still describes the
        # hour's events from the original request.
        rerun["event_count"] = stored
    return rerun


def verify_inclusion(
    proof: Mapping[str, Any],
    *,
    anchor: Mapping[str, Any] | None = None,
    correlation_id: str | None = None,
    hour: str | None = None,
    events: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extend an X6 chain proof to anchor inclusion: events -> hour root -> devnet memo.

    Takes a :func:`swarm.ledger_proof.verify` verdict mapping (the X6-style
    proof: chain verdict over events plus ``event_count``/``cites``) and binds
    it to this hour's anchor root. The provenanced events are covered by the
    anchor hour, the hour root is cited from the ``anchor_position`` surface
    reply, and the root's memo is the devnet ``anchor`` fabric entry
    (:data:`ANCHOR_FUNCTION`, read/cite only).

    Landed surface/hour: ``status: verified`` end to end, carrying the chain
    verdict as ``chain_verdict``. Inclusion attests coverage by the hour root;
    chain integrity stays under the carried verdict and is never upgraded
    here (a ``local-only`` chain verifies inclusion as ``local-only``-carried).
    Unlanded surface/hour: ``status: pending`` naming the miss, re-runnable
    (``correlation_id`` + ``hour`` preserved, completes via
    :func:`anchor_status` once the hour lands). A pending ``anchor`` record
    handed in is re-run inline, so a pending record whose hour has since
    anchored completes to verified inclusion on re-run.

    7.3 law: read/cite only -- the single probe is :data:`ANCHOR_TOOL` via
    ``substrate_client.mcp_call_outcome``; no key material, no chain writes.
    """
    if not isinstance(proof, Mapping):
        raise ValueError("verify_inclusion needs a ledger_proof.verify verdict mapping")
    verdict = proof.get("verdict")
    if not isinstance(verdict, str):
        raise ValueError("verify_inclusion needs a ledger_proof.verify verdict mapping (verdict)")
    cid = correlation_id
    if cid is None and isinstance(proof.get("correlation_id"), str):
        cid = proof["correlation_id"]
    if cid is None and isinstance(anchor, Mapping) and isinstance(anchor.get("correlation_id"), str):
        cid = anchor["correlation_id"]
    if not cid:
        raise ValueError("verify_inclusion needs a correlation_id (argument, proof, or anchor record)")
    bucket = hour
    if bucket is None and isinstance(anchor, Mapping) and isinstance(anchor.get("hour"), str):
        bucket = anchor["hour"]
    if verdict == "unverifiable":
        why = proof.get("reason")
        halted = _pending(
            cid, _hour_bucket(bucket), 0,
            reason=why if isinstance(why, str) and why else "unverifiable",
        )
        halted["chain_verdict"] = verdict
        return halted
    record: dict[str, Any]
    if isinstance(anchor, Mapping):
        root_in = anchor.get("root")
        if anchor.get("status") == ANCHORED and isinstance(root_in, str) and root_in:
            record = dict(anchor)
        else:
            anchor_cid = anchor.get("correlation_id")
            if isinstance(anchor_cid, str) and anchor_cid:
                record = anchor_status(anchor, events=events)
            else:
                record = request_anchor(cid, events=events, hour=bucket)
    else:
        record = request_anchor(cid, events=events, hour=bucket)
    count = proof.get("event_count")
    event_count = count if isinstance(count, int) else (len(events) if events is not None else 0)
    root = record.get("root")
    record_hour = record.get("hour")
    stamp = record_hour if isinstance(record_hour, str) else _hour_bucket(bucket)
    if record.get("status") == ANCHORED and isinstance(root, str) and root:
        raw_cites = proof.get("cites")
        cites = [c for c in raw_cites if isinstance(c, str)] if isinstance(raw_cites, list) else []
        cites = [*cites, f"root:{root}", f"memo:{ANCHOR_FUNCTION}"]
        entrypoint = record.get("verify_entrypoint")
        return {
            "status": "verified",
            "chain_verdict": verdict,
            "correlation_id": cid,
            "hour": stamp,
            "root": root,
            "event_count": event_count,
            "cites": cites,
            "memo": ANCHOR_FUNCTION,
            "verify_entrypoint": entrypoint if isinstance(entrypoint, str) and entrypoint else ANCHOR_TOOL,
        }
    reason = record.get("reason")
    pending = _pending(
        cid, stamp, event_count,
        reason=reason if isinstance(reason, str) and reason else "unlanded",
    )
    pending["chain_verdict"] = verdict
    detail = record.get("detail")
    if isinstance(detail, str) and detail:
        pending["detail"] = detail
    return pending


def anchor_section(record: Mapping[str, Any]) -> dict[str, Any]:
    """The handover ``anchor`` section for a request/status record.

    Exactly ``{status, root, hour, event_count, verify_entrypoint}`` (X7 PLAN
    design); old readers ignore unknown keys, and bundles without this
    section still parse (X7Wire). ``root`` is ``None`` while pending.
    """
    return {
        "status": record.get("status"),
        "root": record.get("root"),
        "hour": record.get("hour"),
        "event_count": record.get("event_count"),
        "verify_entrypoint": record.get("verify_entrypoint", ANCHOR_TOOL),
    }
