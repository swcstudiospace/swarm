"""Ledger-verified gates (SW-6): gate evidence must cite the ledger.

A gate verdict's findings are only as good as the evidence they judge.
SW-6 makes that evidence *cite* the event ledger: a verdict payload
may carry ``ledger_citations`` — one entry per piece of evidence —
each naming a ledger record by sequence and content digest:

    {"ledger": "runlog", "seq": 12, "msg_id": "…", "digest": "…"}

:func:`assess_verdict` validates the verdict envelope (signature and
all, via ``swarm.gates.validate_verdict``) and then verifies every
citation against the ledger. The outcome is a *binding* assessment
kept separate from the gate's own pass/fail:

- **verified** — every citation resolves to the record it names, with
  a matching digest. The verdict's evidence is chain-checked.
- **advisory** — no citations, or any citation unverifiable or
  mismatched. The verdict still counts for what it is, but consumers
  must treat its evidence as unverified — and the assessment *says
  so*, naming the failing citations.

The verifier is a seam. :class:`RunlogLedgerVerifier` verifies
against Swarm's local append-only runlog (``events.jsonl``): ``seq``
is the record's ordinal among decodable records in the file, and
``digest`` is the sha256 of the record's canonical JSON. The fabric's
authoritative ledger is GreptimeDB (Substrate ADR 0004, hash-chained)
and the runlog tees into it; a Greptime-backed verifier implementing
the same protocol slots in here when the X6 run-proof machinery
lands — the citation shape does not change. Until then, a citation
into a rotated-away runlog segment verifies as *unverifiable*, never
as verified: fail-closed on the binding, fail-open on the gate.

``taskstore.record_verdict`` emits the assessment as a
``gate.assessment`` runlog event at intake (fail-open, like every
emission), so the binding is on the record without mutating the
signed envelope.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Protocol

from . import runlog
from .errors import ErrorCode, SwarmError
from .gates import validate_verdict

__all__ = [
    "record_digest", "citation_for_record", "citations_from_events",
    "LedgerVerifier", "RunlogLedgerVerifier", "UnverifiedLedger",
    "assess_verdict",
]


def record_digest(record: dict[str, Any]) -> str:
    """sha256 of a ledger record's canonical JSON (the stored form)."""
    return hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def citation_for_record(record: dict[str, Any], seq: int, *, ledger: str = "runlog") -> dict[str, Any]:
    """The citation naming ``record`` at ledger position ``seq``."""
    return {"ledger": ledger, "seq": seq, "msg_id": record.get("msg_id"),
            "digest": record_digest(record)}


def citations_from_events(records: list[dict[str, Any]], *, ledger: str = "runlog") -> list[dict[str, Any]]:
    """Citations for a runlog read (records in file order ⇒ seq = index)."""
    return [citation_for_record(rec, i, ledger=ledger) for i, rec in enumerate(records)]


class LedgerVerifier(Protocol):
    """Verifies one citation. Returns {"status", "detail"} where status
    is "verified", "unverifiable" (cannot be checked here) or
    "mismatch" (checked, and wrong)."""

    def verify(self, citation: dict[str, Any]) -> dict[str, str]: ...


class UnverifiedLedger:
    """The fail-closed default: nothing can be verified through it."""

    def verify(self, citation: dict[str, Any]) -> dict[str, str]:
        return {"status": "unverifiable", "detail": "no ledger verifier configured"}


class RunlogLedgerVerifier:
    """Verifies runlog citations against a state root's events.jsonl.
    `state_dir` names the state directory itself (a store via its db
    path), bypassing root resolution — the directory the records were
    written to is the directory they are verified against."""

    def __init__(self, root: str | Path | None = None, *, state_dir: str | Path | None = None) -> None:
        self._root = root
        self._state_dir = state_dir

    def verify(self, citation: dict[str, Any]) -> dict[str, str]:
        if citation.get("ledger") != "runlog":
            return {"status": "unverifiable",
                    "detail": f"ledger {citation.get('ledger')!r} is not verifiable here"}
        seq = citation.get("seq")
        if not isinstance(seq, int) or seq < 0:
            return {"status": "unverifiable", "detail": "citation names no usable seq"}
        records = runlog.read_events(root=self._root, state_dir=self._state_dir)
        if seq >= len(records):
            return {"status": "unverifiable",
                    "detail": f"seq {seq} beyond the local ledger ({len(records)} records; rotated away?)"}
        record = records[seq]
        if citation.get("msg_id") is not None and record.get("msg_id") != citation["msg_id"]:
            return {"status": "mismatch",
                    "detail": f"record at seq {seq} is {record.get('msg_id')!r}, citation names {citation['msg_id']!r}"}
        digest = record_digest(record)
        if digest != citation.get("digest"):
            return {"status": "mismatch",
                    "detail": f"record at seq {seq} digests to {digest[:12]}…, citation claims {str(citation.get('digest'))[:12]}…"}
        return {"status": "verified", "detail": f"seq {seq} digest matches"}


def assess_verdict(env: dict[str, Any], *, verifier: LedgerVerifier | None = None) -> dict[str, Any]:
    """Validate a gate.verdict envelope and assess its ledger binding.

    Returns {"gate", "task_id", "verdict", "binding", "reason",
    "citations": [{citation…, "status", "detail"}]}. The gate's own
    verdict is never altered; ``binding`` is the separate axis that
    says whether its evidence chain-verified.
    """
    payload = validate_verdict(env)
    verifier = verifier or UnverifiedLedger()
    raw = payload.get("ledger_citations")
    citations: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                citations.append(dict(item))
    if not citations:
        return {"gate": payload["gate"], "task_id": payload["task_id"],
                "verdict": payload["verdict"], "binding": "advisory",
                "reason": "verdict carries no ledger citations; its evidence is unverified",
                "citations": []}
    checked: list[dict[str, Any]] = []
    failing: list[str] = []
    for citation in citations:
        try:
            outcome = verifier.verify(citation)
        except Exception as exc:  # noqa: BLE001 - a broken verifier demotes, never crashes intake
            outcome = {"status": "unverifiable", "detail": f"verifier error: {exc}"}
        checked.append({**citation, "status": outcome["status"], "detail": outcome["detail"]})
        if outcome["status"] != "verified":
            failing.append(f"seq {citation.get('seq')}: {outcome['status']} ({outcome['detail']})")
    if failing:
        return {"gate": payload["gate"], "task_id": payload["task_id"],
                "verdict": payload["verdict"], "binding": "advisory",
                "reason": "evidence not chain-verified: " + "; ".join(failing),
                "citations": checked}
    return {"gate": payload["gate"], "task_id": payload["task_id"],
            "verdict": payload["verdict"], "binding": "verified",
            "reason": f"all {len(checked)} citation(s) chain-verified",
            "citations": checked}


def assessment_event(assessment: dict[str, Any]) -> dict[str, Any]:
    """The runlog record payload for an assessment (intake emission)."""
    return {"gate": assessment["gate"], "task_id": assessment["task_id"],
            "verdict": assessment["verdict"], "binding": assessment["binding"],
            "reason": assessment["reason"],
            "citations": [{"seq": c.get("seq"), "status": c.get("status")}
                          for c in assessment["citations"]]}


def require_citation_shape(citation: Any) -> dict[str, Any]:
    """Fail closed (E_CONTRACT) when a would-be citation is malformed —
    for producers building verdicts, so a bad citation is caught at
    authoring time, not discovered at assessment."""
    if not isinstance(citation, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, f"ledger citation must be a mapping, got {type(citation).__name__}")
    for key in ("ledger", "seq", "digest"):
        if key not in citation:
            raise SwarmError(ErrorCode.E_CONTRACT, f"ledger citation missing {key!r}")
    return citation
