"""Graph-quality findings as phase-exit guards: sign, verify, refuse tampering (U10).

Data shape: a finding is a JSON object with a required non-empty string ``id``
(the ``{"id", "severity", "summary"}`` shape produced across ``swarm.tools`` and
consumed by ``swarm.graph_quality``); every other key is arbitrary JSON-encodable
data. A signed finding adds ``key_id`` (a public fingerprint, sha256(key)[:16] —
not secret) and ``sig`` (HMAC-SHA256 hex over the canonical JSON of the finding
without ``sig``).

Signing primitive: ``swarm.envelope`` fits whole envelopes and takes its key from
the environment only, so it cannot express caller-supplied keys or a wrong-key
refusal for a bare finding. This module therefore follows the
``swarm.hitl_ledger_store`` pattern instead: stdlib HMAC-SHA256 over canonical
JSON (``sort_keys``, compact separators), key supplied by the caller.

Key concept (HITL-04 binding): a *dedicated* graph-finding key — explicit ``key``
argument, else ``SWARM_GRAPH_FINDING_KEY`` only. No fallback to the generic
signing key or the public dev key (no cross-purpose reuse, nothing checked in;
tests use ephemeral keys). Missing/short/known-weak keys fail closed (``E-DEP``).

Legacy unsigned findings are refused by default: there is no grandfathering and
no opt-out flag — sign at production time with the dedicated key.

Phase exit: :func:`require_phase_exit` verifies every finding and raises the
typed :class:`GraphFindingGuardError` (``E-POLICY``) naming the finding id and
reason on unsigned / mismatched-key / tampered input. Severity judgement stays
with the existing gates; this guard only proves findings are authentic.
Optionally, verified findings are anchored through the existing HITL ledger
client seam (``HitlLedgerClient.record_answer``) — no new write path, and the
seam's constraint (the item must already exist in the store) is inherited.

Anchoring is per-finding and idempotent (idempotency key derived from
finding id + signature), but not atomic across a batch: if anchoring fails
part-way through :func:`require_phase_exit`, earlier findings stay anchored
and the raised error names the failing finding (``anchor-failed``) plus the
ids already anchored (``anchored_finding_ids``). Re-running is safe —
already-anchored findings dedupe at the seam — and resumes the remainder.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .errors import ErrorCode, SwarmError

if TYPE_CHECKING:  # typing only; the seam is duck-typed at runtime
    from .hitl_ledger_store import HitlLedgerClient

__all__ = [
    "GRAPH_FINDING_KEY_ENV",
    "GraphFindingGuardError",
    "PhaseExitReceipt",
    "anchor_signed_finding",
    "canonical_finding_bytes",
    "finding_key_id",
    "require_phase_exit",
    "sign_finding",
    "verify_finding",
]

GRAPH_FINDING_KEY_ENV = "SWARM_GRAPH_FINDING_KEY"
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
})
_SIG_HEX_LEN = 64
_HEXDIGITS = frozenset("0123456789abcdef")


class GraphFindingGuardError(SwarmError):
    """Phase-exit refusal (or key failure) naming the finding and the reason."""

    def __init__(self, code: ErrorCode, message: str, *, finding_id: str = "", reason: str = "",
                 anchored_finding_ids: tuple[str, ...] = ()) -> None:
        super().__init__(code, message)
        self.finding_id = finding_id
        self.reason = reason
        # Ids anchored before a mid-batch anchor failure (empty otherwise).
        self.anchored_finding_ids = tuple(anchored_finding_ids)


@dataclass(frozen=True)
class PhaseExitReceipt:
    """Verified finding ids admitted at phase exit, and whether they were anchored."""

    verified_finding_ids: tuple[str, ...]
    anchored: bool = False


def _resolve_key(key: str | bytes | None) -> bytes:
    raw: bytes | None
    if isinstance(key, str):
        try:
            raw = key.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise GraphFindingGuardError(
                ErrorCode.E_DEP, "fail-closed: graph-finding key cannot be encoded as UTF-8",
                reason="weak-key") from exc
    elif isinstance(key, bytes):
        raw = key
    elif key is None:
        env = os.environ.get(GRAPH_FINDING_KEY_ENV) or ""
        try:
            raw = env.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise GraphFindingGuardError(
                ErrorCode.E_DEP, "fail-closed: graph-finding key cannot be encoded as UTF-8",
                reason="weak-key") from exc
    else:
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT, "graph-finding key must be str or bytes", reason="weak-key")
    stripped = raw.strip()
    if not stripped:
        raise GraphFindingGuardError(
            ErrorCode.E_DEP,
            f"fail-closed: graph-finding signing key missing (pass key or set {GRAPH_FINDING_KEY_ENV})",
            reason="missing-key")
    if len(stripped) < _MIN_KEY_LEN or stripped.lower() in _WEAK_KEYS:
        raise GraphFindingGuardError(
            ErrorCode.E_DEP,
            f"fail-closed: graph-finding signing key too short (<{_MIN_KEY_LEN} bytes) "
            "or a known weak/public value",
            reason="weak-key")
    return stripped


def finding_key_id(key: str | bytes | None = None) -> str:
    """Public fingerprint of the dedicated key: sha256(key)[:16] hex. Not secret."""
    return hashlib.sha256(_resolve_key(key)).hexdigest()[:16]


def _finding_id_of(finding: Any) -> str:
    if isinstance(finding, dict):
        value = finding.get("id")
        if isinstance(value, str):
            return value
    return ""


def _require_id(finding: Any) -> str:
    fid = _finding_id_of(finding)
    if not isinstance(finding, dict) or not fid.strip():
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY,
            f"graph finding {_finding_id_of(finding) or '<missing>'!r}: 'id' must be a non-empty string",
            finding_id=fid, reason="missing-id")
    return fid


def canonical_finding_bytes(finding: dict[str, Any]) -> bytes:
    """Canonical JSON of the finding without ``sig`` (the bytes that are signed)."""
    body = {k: v for k, v in finding.items() if k != "sig"}
    try:
        return json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY,
            f"graph finding {_finding_id_of(finding) or '<missing>'!r}: not JSON-encodable ({exc})",
            finding_id=_finding_id_of(finding), reason="unencodable") from exc


def _signature(finding: dict[str, Any], key_bytes: bytes) -> str:
    return hmac.new(key_bytes, canonical_finding_bytes(finding), hashlib.sha256).hexdigest()


def sign_finding(finding: dict[str, Any], *, key: str | bytes | None = None) -> dict[str, Any]:
    """Return a signed copy of ``finding`` (input is not mutated; any old sig is dropped)."""
    fid = _require_id(finding)
    key_bytes = _resolve_key(key)
    signed = {k: v for k, v in finding.items() if k != "sig"}
    signed["key_id"] = hashlib.sha256(key_bytes).hexdigest()[:16]
    signed["sig"] = _signature(signed, key_bytes)
    return signed


def _verify_reason(finding: Any, key_bytes: bytes) -> str:
    """Empty string when valid, else the refusal reason."""
    _require_id(finding)
    sig = finding.get("sig")
    if not isinstance(sig, str) or not sig:
        return "missing-signature"
    if finding.get("key_id") != hashlib.sha256(key_bytes).hexdigest()[:16]:
        return "key-mismatch"
    if len(sig) != _SIG_HEX_LEN or any(c not in _HEXDIGITS for c in sig):
        return "tampered"
    try:
        expected = _signature(finding, key_bytes)
    except GraphFindingGuardError:
        return "unencodable"
    return "" if hmac.compare_digest(sig, expected) else "tampered"


def verify_finding(finding: dict[str, Any], *, key: str | bytes | None = None) -> bool:
    """True only when ``finding`` carries a valid signature under the dedicated key."""
    key_bytes = _resolve_key(key)
    try:
        return _verify_reason(finding, key_bytes) == ""
    except GraphFindingGuardError:
        return False


def _anchor_idempotency_key(fid: str, sig: str) -> str:
    """Full-signature idempotency key: an identical re-anchor dedupes, a re-signed finding does not."""
    return f"graph-finding:{fid}:{sig}"


_MISSING: Any = object()


def _outcome_field(outcome: Any, name: str) -> Any:
    if isinstance(outcome, dict):
        return outcome.get(name, _MISSING)
    return getattr(outcome, name, _MISSING)


def _record_anchors_finding(
    outcome: Any, *, fid: str, sig: str, approver: str, idempotency_key: str,
) -> bool:
    """True only when a ``record_answer`` outcome proves *this* finding was anchored.

    Fail-closed over the seam's return shapes (record/response object, dict,
    status string, bool): the outcome must not contradict this finding
    (different answer/item/idempotency key, refused status, unapproved
    approver) and must positively match it. ``None`` and unrecognizable
    outcomes are not proof — a deduped/refused re-anchor that returns the
    *previous* record (or nothing) must not read as anchored.
    """
    if outcome is None:
        return False
    if isinstance(outcome, bool):
        return outcome
    is_text = isinstance(outcome, str)

    def field(name: str) -> Any:
        return _MISSING if is_text else _outcome_field(outcome, name)

    matched = False
    answer = field("answer")
    if answer is not _MISSING:
        if answer != f"sig:{sig}":
            return False
        matched = True
    item_id = field("item_id")
    if item_id is _MISSING and answer is not _MISSING:
        item_id = field("id")
    if item_id is not _MISSING:
        if item_id != f"graph-finding:{fid}":
            return False
        matched = True
    idem = field("idempotency_key")
    if idem is not _MISSING:
        if idem != idempotency_key:
            return False
        matched = True
    recorded_approver = field("approver")
    if recorded_approver is not _MISSING and str(recorded_approver).strip() != approver.strip():
        return False
    for name in ("anchored", "recorded", "stored", "accepted", "verified_persisted"):
        value = field(name)
        if isinstance(value, bool):
            if not value:
                return False
            matched = True
    for name in ("deduped", "deduplicated", "duplicate", "already_anchored", "already_recorded", "replayed"):
        # A dedupe is proof only when it matched this anchor above (same
        # answer/idempotency key); deduped alone may be the previous record.
        if field(name) is True and not matched:
            return False
    status: str | None = outcome if is_text else None
    if status is None:
        for name in ("status", "outcome", "result"):
            value = field(name)
            if isinstance(value, str) and value:
                status = value
                break
    if status is not None:
        lowered = status.lower()
        if any(marker in lowered for marker in (
            "refus", "reject", "denied", "conflict", "fail", "error", "blocked",
            "quarantin", "unavailab", "stale", "superseded", "skipped", "ignored",
        )):
            return False
        if any(marker in lowered for marker in (
            "anchor", "accept", "stored", "record", "answered", "dedup", "replay",
            "persist", "success", "complete",
        )):
            matched = True
    return matched


def _anchor_verified_finding(
    signed_finding: dict[str, Any], *, key_bytes: bytes, client: HitlLedgerClient,
    approver: str, approver_proof: str | None = None,
) -> Any:
    """Verify, authorize, and record the anchor for one finding under ``key_bytes``.

    Shared by every anchoring path (phase exit and the exported
    :func:`anchor_signed_finding`), so the checks live here, not only in
    ``require_phase_exit``: the signature is re-verified at anchor time
    (never trusted from the caller), a non-empty ``approver`` is required,
    and the approver proof is generated here when absent — a caller-supplied
    proof must match the generated token, so anchoring with an empty
    approver or no/invalid proof is refused before the seam is called.
    """
    from .hitl_ledger_store import AnswerRequest, approval_token

    fid = _require_id(signed_finding)
    if not isinstance(approver, str) or not approver.strip():
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT,
            "anchoring verified findings requires an authorized approver identity",
            finding_id=fid, reason="missing-approver")
    reason = _verify_reason(signed_finding, key_bytes)
    if reason:
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY, f"graph finding {fid!r}: cannot anchor unverified finding: {reason}",
            finding_id=fid, reason=reason)
    expected_proof = approval_token(key_bytes, approver)
    proof = expected_proof if approver_proof is None else approver_proof
    try:
        proof_ok = isinstance(proof, str) and hmac.compare_digest(proof, expected_proof)
    except TypeError:
        proof_ok = False
    if not proof_ok:
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY,
            f"graph finding {fid!r}: invalid approver proof",
            finding_id=fid, reason="bad-approver-proof")
    sig = signed_finding["sig"]
    return client.record_answer(AnswerRequest(
        item_id=f"graph-finding:{fid}",
        answer=f"sig:{sig}",
        approver=approver,
        approver_proof=proof,
        idempotency_key=_anchor_idempotency_key(fid, sig),
    ))


def anchor_signed_finding(
    signed_finding: dict[str, Any], *, client: HitlLedgerClient, approver: str,
    approver_proof: str | None = None, key: str | bytes | None = None,
) -> Any:
    """Verify, then anchor one finding through the existing HITL client seam.

    The finding must verify under the dedicated key (``key`` or
    ``SWARM_GRAPH_FINDING_KEY``): unsigned, mismatched-key, and tampered
    findings are refused typed and never reach the store — a caller cannot
    anchor a forged finding by supplying an arbitrary ``sig``. Reuses
    ``HitlLedgerClient.record_answer`` unchanged (item
    ``graph-finding:<id>``, answer ``sig:<sig>``, idempotency key derived from
    id+signature, so re-anchoring the same finding is a deduped no-op). The
    item must already exist in the store (the seam's inherited constraint);
    the store's exactly-one answer rule applies.
    """
    fid = _require_id(signed_finding)
    sig = signed_finding.get("sig")
    if not isinstance(sig, str) or not sig:
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY, f"graph finding {fid!r}: cannot anchor an unsigned finding",
            finding_id=fid, reason="missing-signature")
    # Approver/proof validation, signature re-verification, and proof
    # generation all live in the shared helper (see _anchor_verified_finding).
    key_bytes = _resolve_key(key)
    return _anchor_verified_finding(
        signed_finding, key_bytes=key_bytes, client=client,
        approver=approver, approver_proof=approver_proof)


def require_phase_exit(
    findings: list[dict[str, Any]], *,
    key: str | bytes | None = None,
    hitl_client: HitlLedgerClient | None = None,
    approver: str | None = None,
) -> PhaseExitReceipt:
    """Admit phase exit only when every finding is validly signed under the dedicated key.

    Refuses loudly (typed error naming finding id + reason) on unsigned legacy
    findings, mismatched-key findings, and tampered findings. An empty list
    exits clean. When ``hitl_client`` is given, ``approver`` is required and
    each verified finding is anchored in order. Anchoring is per-finding
    idempotent but not atomic: a mid-batch anchor failure raises
    ``anchor-failed`` naming the failing finding and the ids already anchored
    (``anchored_finding_ids``); re-running dedupes those and resumes.
    """
    if hitl_client is not None and not (approver and approver.strip()):
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT,
            "anchoring verified findings requires an authorized approver identity",
            reason="missing-approver")
    key_bytes = _resolve_key(key)
    verified: list[str] = []
    for finding in findings:
        fid = _finding_id_of(finding)
        try:
            reason = _verify_reason(finding, key_bytes)
        except GraphFindingGuardError as exc:  # missing-id, raised with context already set
            raise GraphFindingGuardError(
                exc.code, f"phase exit refused: {exc}",
                finding_id=exc.finding_id, reason=exc.reason) from exc
        if reason:
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                f"phase exit refused: graph finding {fid!r}: {reason}",
                finding_id=fid, reason=reason)
        verified.append(fid)
    anchored = False
    if hitl_client is not None:
        assert approver is not None  # checked above
        anchored_ids: list[str] = []
        for finding in findings:
            fid = _finding_id_of(finding)
            sig = finding["sig"]
            idem_key = _anchor_idempotency_key(fid, sig)
            try:
                outcome = _anchor_verified_finding(
                    finding, key_bytes=key_bytes, client=hitl_client,
                    approver=approver)
            except Exception as exc:
                raise GraphFindingGuardError(
                    ErrorCode.E_DEP,
                    f"phase exit refused: anchoring graph finding {fid!r} failed ({exc}); "
                    f"already anchored: {tuple(anchored_ids)!r}; re-running is safe (idempotent)",
                    finding_id=fid, reason="anchor-failed",
                    anchored_finding_ids=tuple(anchored_ids)) from exc
            # Only outcomes proving *this* finding anchored count: a seam
            # that dedupes/refuses a re-anchor without raising (previous
            # record or no record returned) leaves anchored False.
            if _record_anchors_finding(
                    outcome, fid=fid, sig=sig, approver=approver,
                    idempotency_key=idem_key):
                anchored_ids.append(fid)
        anchored = bool(findings) and len(anchored_ids) == len(findings)
    return PhaseExitReceipt(verified_finding_ids=tuple(verified), anchored=anchored)
