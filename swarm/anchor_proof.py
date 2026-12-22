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
- :func:`anchor_position` / :func:`record_anchor_intent` (U28 dry-run
  slice) -- the landed local computation (deterministic ``dry-run-anchor:``
  digest over the handover/anchor shapes) and its dry-run-only intent
  recording through the U34 ledger client; live publish stays typed-refused
  (``E-POLICY`` without a recorded named-approver authorization, ``E-DEP``
  deferred transport with one) and makes no live call.

7.3 law: this module holds no key material and makes no chain writes. It only
probes a read/query surface (``substrate_client.mcp_call_outcome`` with
:data:`ANCHOR_TOOL`) and cites the returned root. There are no signature
operations, no credential handling, no chain submissions -- a test pins that.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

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

#: U28 dry-run slice constants. The fixture approver is honoured ONLY by the
#: dry-run intent path below, and only where the ledger allowlist contains it.
FIXTURE_APPROVER = "fixture-approver"
#: HITL item whose recorded answer is the named-approver authorization a live
#: publish must find in the U34 ledger first (HITL-05).
APPROVAL_ITEM_ID = "HITL-05"
DRY_RUN_MODE = "dry-run"
DRY_RUN_ROOT_PREFIX = "dry-run-anchor:"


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


def anchor_position(
    correlation_id: str,
    *,
    hour: str | None = None,
    events: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute this hour's anchor root locally (U28 dry-run slice).

    Pure and deterministic over the X7 shapes: the payload
    ``{correlation_id, hour, event_count, events}`` is canonicalised exactly
    like the U34 ledger (``sort_keys``, compact separators, UTF-8,
    ``default=str``), and the root is ``dry-run-anchor:`` + its SHA-256 hex
    digest. Same inputs -> same root (event key order irrelevant; event
    order and content significant, so a tampered event changes the root).

    Returns the :func:`request_anchor` anchored record shape plus the
    honesty fields ``mode: dry-run`` and ``root_source:
    anchor_position-computation``. The ``dry-run-anchor:`` prefix marks the
    root as a local computation, never a live devnet/Substrate root.
    ``hour`` follows the :func:`request_anchor` rule (caller hour, else the
    current UTC bucket). Malformed input raises ``ValueError`` (this
    module's convention) and computes nothing.
    """
    if not isinstance(correlation_id, str) or not correlation_id.strip():
        raise ValueError("anchor_position needs a non-empty correlation_id")
    if hour is not None and (not isinstance(hour, str) or not hour.strip()):
        raise ValueError("anchor_position needs a non-empty hour when given")
    if events is None:
        event_list: list[Mapping[str, Any]] = []
    else:
        event_list = list(events)
    for event in event_list:
        if not isinstance(event, Mapping):
            raise ValueError("anchor_position events must be mappings")
    bucket = _hour_bucket(hour)
    payload = {
        "correlation_id": correlation_id,
        "hour": bucket,
        "event_count": len(event_list),
        "events": [dict(event) for event in event_list],
    }
    try:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, default=str,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"anchor_position: inputs are not canonically encodable ({exc})"
        ) from exc
    root = DRY_RUN_ROOT_PREFIX + hashlib.sha256(canonical).hexdigest()
    record = _anchored(correlation_id, bucket, len(event_list), root)
    record["mode"] = DRY_RUN_MODE
    record["root_source"] = "anchor_position-computation"
    return record


def _recorded_decision(client: Any, item_id: str) -> Any | None:
    """The recorded winning decision for ``item_id`` via the client/store, or None."""
    get_answer = getattr(client, "get_answer", None)
    if get_answer is None:
        get_answer = getattr(getattr(client, "store", None), "get_answer", None)
    if get_answer is None:
        return None
    return get_answer(item_id)


def record_anchor_intent(
    position: Mapping[str, Any],
    *,
    client: Any,
    approver: str,
    approval_item_id: str = APPROVAL_ITEM_ID,
    dry_run: bool = False,
    approver_proof: str | None = None,
) -> dict[str, Any]:
    """Record anchor publish intent through the U34 ledger client (U28).

    ``position`` is an :func:`anchor_position` record. Dry-run is the only
    path that writes in this slice: with ``dry_run=True`` it appends the
    intent (approver, root, hour, correlation) as the answer to
    ``approval_item_id`` through ``client.record_answer`` — the store's
    exactly-one rule makes a duplicate call return the recorded winner and
    append nothing. The fixture approver (:data:`FIXTURE_APPROVER`) is
    honoured only here, and only where the store allowlist contains it.

    Live mode (``dry_run=False``, the default) never writes and never calls
    the client: without a recorded named-approver authorization for
    ``approval_item_id`` by ``approver`` in the ledger it refuses with a
    typed ``E-POLICY`` (HITL-05); with one, the live transport is deferred
    (DECISION-D10) and it refuses with a typed ``E-DEP``. Both refusals
    append nothing and attempt no live call.
    """
    root = position.get("root") if isinstance(position, Mapping) else None
    hour = position.get("hour") if isinstance(position, Mapping) else None
    correlation_id = position.get("correlation_id") if isinstance(position, Mapping) else None
    if (
        not isinstance(position, Mapping)
        or position.get("status") != ANCHORED
        or not isinstance(root, str) or not root
        or not isinstance(hour, str) or not hour
        or not isinstance(correlation_id, str) or not correlation_id
    ):
        raise SwarmError(
            ErrorCode.E_INPUT,
            "record_anchor_intent needs an anchored anchor_position record "
            "(status/root/hour/correlation_id)",
        )
    approver = approver.strip() if isinstance(approver, str) else ""
    if not approver:
        raise SwarmError(ErrorCode.E_INPUT, "record_anchor_intent needs a named approver")
    item_id = approval_item_id.strip() if isinstance(approval_item_id, str) else ""
    if not item_id:
        raise SwarmError(ErrorCode.E_INPUT, "record_anchor_intent needs an approval item id")
    if not dry_run:
        recorded = _recorded_decision(client, item_id)
        if recorded is None or getattr(recorded, "approver", None) != approver:
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"live anchor publish refused: no recorded named-approver "
                f"authorization for {item_id!r} by {approver!r} in the U34 "
                f"ledger (HITL-05); record the named approver's decision "
                f"first, or use dry_run=True to record intent only",
            )
        raise SwarmError(
            ErrorCode.E_DEP,
            "live anchor publish is deferred (DECISION-D10): no live anchor "
            "surface is wired in this slice; use dry_run=True to record intent",
        )
    record_answer = getattr(client, "record_answer", None)
    if record_answer is None:
        raise SwarmError(
            ErrorCode.E_INPUT,
            "record_anchor_intent dry-run needs a ledger client with record_answer",
        )
    from .hitl_ledger_store import AnswerRequest

    decision = record_answer(AnswerRequest(
        item_id=item_id,
        answer=(
            f"anchor_position dry-run intent root={root} hour={hour} "
            f"correlation_id={correlation_id}"
        ),
        approver=approver,
        approver_proof=approver_proof,
        idempotency_key=f"anchor-intent:{item_id}:{approver}:{root}",
    ))
    return {
        **dict(position),
        "mode": DRY_RUN_MODE,
        "recorded": not decision.already_recorded,
        "approval": {
            "item_id": decision.item_id,
            "answer": decision.answer,
            "approver": decision.approver,
            "idempotency_key": decision.idempotency_key,
            "seq": decision.seq,
            "prev_hash": decision.prev_hash,
            "hash": decision.hash,
            "already_recorded": decision.already_recorded,
        },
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
