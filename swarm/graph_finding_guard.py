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
When anchoring was requested, an outcome that does not prove *this* finding
anchored (see :func:`_record_anchors_finding`) also raises ``anchor-failed``
rather than returning a receipt — a receipt is never issued for a finding
that was not proven anchored.

Completeness binding: :func:`require_phase_exit` optionally takes
``expected_finding_ids`` (the complete id set for the phase, hence also the
expected count) and ``phase``/``repository``. When given, the presented ids
must match the expected set exactly (an empty or subset batch — e.g. a retry
of only an already-anchored prefix after a mid-batch failure — is refused),
duplicate ids are always refused, and every finding must carry the expected
``phase``/``repository`` values (fields already covered by the signature).
Callers anchoring a phase exit should pass these so a dropped finding or a
finding from another phase/repository cannot exit clean.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import inspect
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .errors import ErrorCode, SwarmError
from .continuum import kernel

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
    # Formerly shipped public keys (mirrors swarm.hitl_ledger_store): never accepted.
    b"test-signing-key-0123456789abcdef",
    b"runtime-signing-key-9f27c1a8b4d64e01",
})
_WEAK_KEY_PREFIXES = (b"test-signing-key", b"dev-insecure-key", b"runtime-signing-key")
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
    lowered = stripped.lower()
    if (len(stripped) < _MIN_KEY_LEN or lowered in _WEAK_KEYS
            or any(lowered.startswith(p) for p in _WEAK_KEY_PREFIXES)):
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
    _require_id(finding)
    key_bytes = _resolve_key(key)
    signed = copy.deepcopy({k: v for k, v in finding.items() if k != "sig"})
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


def _resolve_finding_proof(proof: Any, fid: str, sig: str) -> str | None:
    """Per-finding approver proof for a batch: mapping by id, callable(fid[, sig]), or a single string."""
    if isinstance(proof, Mapping):
        value = proof.get(fid)
        return value if isinstance(value, str) else None
    if callable(proof):
        try:
            params = inspect.signature(proof).parameters
        except (TypeError, ValueError):
            result = proof(fid, sig)
            return result if isinstance(result, str) else None
        positional = [p for p in params.values()
                      if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                    inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        result = proof(fid, sig) if len(positional) >= 2 else proof(fid)
        return result if isinstance(result, str) else None
    return proof if isinstance(proof, str) else None


_MISSING: Any = object()


def _outcome_field(outcome: Any, name: str) -> Any:
    if isinstance(outcome, dict):
        return outcome.get(name, _MISSING)
    return getattr(outcome, name, _MISSING)


def _is_hex64(v: Any) -> bool:
    return isinstance(v, str) and len(v) == 64 and all(c in _HEXDIGITS for c in v)


def _record_anchors_finding(
    outcome: Any, *, fid: str, sig: str, approver: str, idempotency_key: str,
    ledger_key: bytes | None = None, client: Any = None,
) -> bool:
    """True only when a ``record_answer`` outcome proves *this* finding was anchored.

    Fail-closed over the seam's return shapes (record/response object, dict,
    status string, bool): the outcome must not contradict this finding
    (different answer/item/idempotency key, refused status, unapproved
    approver) and must positively bind to *this* finding via a
    signature-bound field — ``answer == "sig:<sig>"`` or
    ``idempotency_key == graph-finding:<id>:<sig>``. A bare ``True``, a
    status string ("answered"/"recorded"/...), a lone ``anchored=True``
    flag, a dedupe flag, or a bare ``item_id`` match is not proof: none of
    them distinguishes this finding from a previous record for the same
    item. ``None`` and unrecognizable outcomes are likewise not proof — a
    deduped/refused re-anchor that returns the *previous* record (or
    nothing) must not read as anchored.
    """
    if outcome is None or isinstance(outcome, bool):
        return False
    is_text = isinstance(outcome, str)

    def field(name: str) -> Any:
        return _MISSING if is_text else _outcome_field(outcome, name)

    # Any present binding field that contradicts this finding vetoes proof,
    # even if another field matches (e.g. a previous record carrying this
    # request's idempotency key but a different answer).
    bound = False
    answer = field("answer")
    if answer is not _MISSING:
        if answer != f"sig:{sig}":
            return False
        bound = True
    item_id = field("item_id")
    if item_id is _MISSING and answer is not _MISSING:
        item_id = field("id")
    if item_id is not _MISSING and item_id != f"graph-finding:{fid}":
        return False
    idem = field("idempotency_key")
    if idem is not _MISSING:
        if idem != idempotency_key:
            return False
        bound = True
    recorded_approver = field("approver")
    if recorded_approver is not _MISSING and str(recorded_approver).strip() != approver.strip():
        return False

    if any(field(name) is False for name in ("anchored", "recorded", "stored", "accepted", "verified_persisted")):
        return False
    status: str | None = outcome if is_text else next(
        (value for value in map(field, ("status", "outcome", "result")) if isinstance(value, str) and value),
        None)
    if status is not None:
        lowered = status.lower()
        if any(marker in lowered for marker in (
            "refus", "reject", "denied", "conflict", "fail", "error", "blocked",
            "quarantin", "unavailab", "stale", "superseded", "skipped", "ignored",
        )):
            return False
    # Positive status/bool/dedupe flags never substitute for the
    # signature-bound proof required above.
    if not bound:
        return False
    # Persisted-record proof: a bare echo of the request fields is not
    # anchoring. Require a store-shaped record (positive seq, hex
    # prev_hash/hash); when the ledger key is resolvable, recompute the
    # record hash/attestation and require an exact match; when a bound
    # store is readable, require its persisted winner to match exactly.
    seq = field("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return False
    prev_hash = field("prev_hash")
    rec_hash = field("hash")
    if not _is_hex64(prev_hash) or not _is_hex64(rec_hash):
        return False
    attestation = field("attestation")
    if attestation is _MISSING or not _is_hex64(attestation):
        return False
    item_id_expected = f"graph-finding:{fid}"
    # Hash/attestation recomputation is mandatory: without a resolvable
    # ledger key a supplied client can fabricate seq/hex fields that echo
    # this finding and pass as anchored with nothing persisted.
    if ledger_key is None:
        return False
    try:
        from .hitl_ledger_store import _attestation, _record_hash
        att_payload = {"kind": "answer", "idempotency_key": idempotency_key,
                       "item_id": item_id_expected, "answer": f"sig:{sig}",
                       "approver": approver.strip()}
        expected_att = _attestation(ledger_key, approver.strip(), att_payload)
        if attestation is not _MISSING and not hmac.compare_digest(str(attestation), expected_att):
            return False
        body = {"seq": seq, "prev_hash": prev_hash, **att_payload, "attestation": expected_att}
        if not hmac.compare_digest(str(rec_hash), _record_hash(body, ledger_key)):
            return False
    except Exception:
        return False
    # Persistence proof: a transport client persists remotely, so the
    # hash/attestation recomputation above (mandatory when a key is
    # resolvable) is its proof and no local store read is required.
    # Without a transport, proof must come from the real local store
    # (whose reads verify chain/head anchors) matching exactly; a
    # keyless/store-less client with neither proves nothing.
    store = getattr(client, "store", None) if client is not None else None
    transport = getattr(client, "transport", None) if client is not None else None
    if transport is not None:
        return True
    if store is None:
        return False
    if not callable(getattr(store, "get_answer", None)):
        return False
    try:
        persisted = store.get_answer(item_id_expected)
    except Exception:
        return False
    if persisted is None:
        return False
    def pfield(name: str) -> Any:
        return _outcome_field(persisted, name)
    if (pfield("answer") != f"sig:{sig}" or pfield("idempotency_key") != idempotency_key
            or pfield("seq") != seq or pfield("hash") != rec_hash
            or pfield("prev_hash") != prev_hash
            or str(pfield("approver")).strip() != approver.strip()):
        return False
    return True


def _ledger_key_bytes(client: Any, explicit: str | bytes | None) -> bytes | None:
    """Ledger signing key for approver proofs (never the graph-finding key).

    Explicit argument first, then the real client store's key, then the
    ``SWARM_HITL_LEDGER_KEY`` environment only (never the generic
    signing key) — the same sources ``HitlLedgerStore._key`` uses. None
    when no ledger key is
    resolvable (e.g. a fake seam); explicit proofs then pass through to
    the seam, which is the verifier, rather than being judged against
    the graph-finding key.
    """
    def _strict(raw: Any, src: str) -> bytes:
        if isinstance(raw, str):
            try:
                raw = raw.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise GraphFindingGuardError(ErrorCode.E_DEP,
                    f"fail-closed: ledger signing key from {src} cannot be encoded as UTF-8",
                    reason="weak-key") from exc
        if not isinstance(raw, (bytes, bytearray)):
            raise GraphFindingGuardError(ErrorCode.E_DEP,
                f"fail-closed: ledger signing key from {src} is unresolvable", reason="missing-key")
        stripped = bytes(raw).strip()
        lowered = stripped.lower()
        if (not stripped or len(stripped) < _MIN_KEY_LEN or lowered in _WEAK_KEYS
                or any(lowered.startswith(p) for p in _WEAK_KEY_PREFIXES)):
            raise GraphFindingGuardError(ErrorCode.E_DEP,
                f"fail-closed: ledger signing key from {src} missing, too short, or weak/public",
                reason="weak-key" if stripped else "missing-key")
        return stripped
    if explicit is not None:
        return _strict(explicit, "explicit ledger_signing_key")
    store = getattr(client, "store", None) if client is not None else None
    key_fn = getattr(store, "_key", None) if store is not None else None
    if callable(key_fn):
        try:
            return _strict(key_fn(), "client store signing key")
        except Exception:
            pass  # weak/unresolvable store key: fall through to env / seam verification
    # Dedicated ledger env only: the generic SWARM_SIGNING_KEY is never
    # borrowed (no cross-purpose reuse). A weak env value is ignored
    # (unresolvable) rather than raised, so a valid store/explicit key or
    # store-side proof verification is not pre-empted by an unrelated
    # weak env var present in the process.
    env = os.environ.get("SWARM_HITL_LEDGER_KEY") or ""
    if env.strip():
        try:
            return _strict(env, "environment ledger key")
        except GraphFindingGuardError:
            return None
    return None


def _anchor_verified_finding(
    signed_finding: dict[str, Any], *, key_bytes: bytes, client: HitlLedgerClient,
    approver: str, approver_proof: str | None = None,
    ledger_signing_key: str | bytes | None = None,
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
    from .hitl_ledger_store import AnswerRequest, _proof_matches, answer_approval_token

    signed_finding = copy.deepcopy(signed_finding)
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
    # The approver proof is bound to the ledger signing key (the store
    # verifies answer_approval_token(ledger_key, approver, ...)), never to the
    # dedicated graph-finding key — no cross-purpose reuse, so separated
    # keys anchor against a real store.
    ledger_key = _ledger_key_bytes(client, ledger_signing_key)
    if ledger_key is None:
        # Fail closed even for a transport-backed client: without the
        # ledger key the bound proof cannot be verified here and the
        # transport outcome cannot be hash/attestation-recomputed, so a
        # stub transport could fabricate a record and pass as anchored.
        raise GraphFindingGuardError(ErrorCode.E_DEP,
            f"graph finding {fid!r}: fail-closed: no ledger signing key resolvable "
            "(explicit ledger_signing_key, bound store key, or "
            "SWARM_HITL_LEDGER_KEY); anchoring cannot be proven",
            finding_id=fid, reason="missing-key")
    if not isinstance(approver_proof, str) or not approver_proof.strip():
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY,
            f"graph finding {fid!r}: caller must present an approver proof (never auto-minted)",
            finding_id=fid, reason="bad-approver-proof")
    proof = approver_proof.strip()
    sig = signed_finding["sig"]
    idem_key = _anchor_idempotency_key(fid, sig)
    try:
        proof.encode("utf-8")
        approver.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise GraphFindingGuardError(ErrorCode.E_POLICY,
            f"graph finding {fid!r}: approver proof cannot be encoded as UTF-8",
            finding_id=fid, reason="bad-approver-proof") from exc
    # Forward only a proof bound to this finding (item/answer/idempotency
    # key). A legacy unbound approver token presented by the caller is
    # verified against the resolved ledger key and transformed into that
    # bound proof here, never forwarded at the seam: an observer of the
    # seam request cannot replay it for another item or as a migrator
    # proof. The store independently re-verifies the bound proof.
    # Only a caller-presented proof already bound to this finding is
    # accepted. A legacy unbound token is refused, never transformed:
    # minting the bound proof here would let mere possession of a
    # long-lived unbound token anchor any finding the approver never saw.
    bound_proof = answer_approval_token(ledger_key, approver.strip(),
        item_id=f"graph-finding:{fid}", answer=f"sig:{sig}", idempotency_key=idem_key)
    if not _proof_matches(proof, bound_proof):
        raise GraphFindingGuardError(ErrorCode.E_POLICY,
            f"graph finding {fid!r}: approver proof must be bound to this approver/finding "
            "(unbound legacy tokens are refused, not transformed)",
            finding_id=fid, reason="bad-approver-proof")
    # The store additionally binds the proof to its own resolved path.
    # The caller proof is already bound to this exact finding/sig, and
    # this guard holds the ledger key, so forwarding the same binding
    # re-minted with store_id is a strengthening, not a transformation
    # of an unbound token. Clients without an exposed store keep the
    # caller proof unchanged.
    forwarded_proof = proof
    _store_path = getattr(getattr(client, "store", None), "path", None)
    if _store_path is not None:
        forwarded_proof = answer_approval_token(
            ledger_key, approver.strip(),
            item_id=f"graph-finding:{fid}", answer=f"sig:{sig}",
            idempotency_key=idem_key, store_id=str(_store_path.resolve()))
    outcome = client.record_answer(AnswerRequest(
        item_id=f"graph-finding:{fid}",
        answer=f"sig:{sig}",
        approver=approver.strip(),
        approver_proof=forwarded_proof,
        idempotency_key=idem_key,
    ))
    if not _record_anchors_finding(outcome, fid=fid, sig=sig, approver=approver,
            idempotency_key=_anchor_idempotency_key(fid, sig),
            ledger_key=ledger_key, client=client):
        raise GraphFindingGuardError(ErrorCode.E_DEP,
            f"graph finding {fid!r}: anchor outcome did not prove persisted anchoring",
            finding_id=fid, reason="anchor-failed")
    return outcome


def anchor_signed_finding(
    signed_finding: dict[str, Any], *, client: HitlLedgerClient, approver: str,
    approver_proof: str | None = None, key: str | bytes | None = None,
    ledger_signing_key: str | bytes | None = None,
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
        approver=approver, approver_proof=approver_proof,
        ledger_signing_key=ledger_signing_key)


def require_phase_exit(
    findings: list[dict[str, Any]], *,
    key: str | bytes | None = None,
    hitl_client: HitlLedgerClient | None = None,
    approver: str | None = None,
    approver_proof: str | Mapping[str, str] | Callable[..., str] | None = None,
    ledger_signing_key: str | bytes | None = None,
    expected_finding_ids: Any = None,
    phase: str | None = None,
    repository: str | None = None,
) -> PhaseExitReceipt:
    """Admit phase exit only when every finding is validly signed under the dedicated key.

    Refuses loudly (typed error naming finding id + reason) on unsigned legacy
    findings, mismatched-key findings, and tampered findings. An empty list
    exits clean unless ``expected_finding_ids`` says otherwise. Duplicate
    finding ids in one batch are refused (``duplicate-finding-id``): two
    findings for the same ``graph-finding:<id>`` item are ambiguous even if
    both signatures verify. When ``expected_finding_ids`` is given (the
    complete expected set/count for the phase), the presented ids must match
    it exactly — an empty/subset batch (e.g. retrying only an
    already-anchored prefix) or an unexpected extra id is refused as
    ``incomplete-findings``. When ``phase``/``repository`` are given, every
    finding must carry that exact ``phase``/``repository`` value (signature-
    covered fields); a missing or different value is refused.

    When ``hitl_client`` is given, ``approver`` is required and each verified
    finding is anchored in order. Anchoring is per-finding idempotent but not
    atomic: a mid-batch anchor failure raises ``anchor-failed`` naming the
    failing finding and the ids already anchored (``anchored_finding_ids``);
    re-running dedupes those and resumes. An anchor outcome that does not
    prove *this* finding anchored (see :func:`_record_anchors_finding`) is
    likewise ``anchor-failed`` — no receipt is returned.
    """
    # Snapshot: verify and anchor the same immutable copies, so mutating
    # the caller's list/dicts between phases cannot make the anchored
    # signature differ from the verified signature.
    if not isinstance(findings, (list, tuple)):
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT,
            "findings must be a list of finding dicts",
            reason="bad-findings")
    try:
        findings = copy.deepcopy(list(findings))
    except Exception as exc:
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT,
            f"findings cannot be copied for verification ({exc})",
            reason="bad-findings") from exc
    if hitl_client is not None and not (isinstance(approver, str) and approver.strip()):
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT,
            "anchoring verified findings requires an authorized approver identity",
            reason="missing-approver")
    if phase is not None and not (isinstance(phase, str) and phase.strip()):
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT, "phase binding must be a non-empty string", reason="bad-phase")
    if repository is not None and not (isinstance(repository, str) and repository.strip()):
        raise GraphFindingGuardError(
            ErrorCode.E_INPUT, "repository binding must be a non-empty string",
            reason="bad-repository")
    expected: tuple[str, ...] | None = None
    if expected_finding_ids is not None:
        if isinstance(expected_finding_ids, (str, bytes)):
            raise GraphFindingGuardError(
                ErrorCode.E_INPUT,
                "expected_finding_ids must be a collection of finding ids, not a string",
                reason="bad-expected-ids")
        expected = tuple(expected_finding_ids)
        if any(not isinstance(x, str) or not x.strip() for x in expected):
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                "phase exit refused: expected finding ids must be non-empty strings",
                reason="incomplete-findings")
        if len(set(expected)) != len(expected):
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                "phase exit refused: expected finding ids contain duplicates",
                reason="incomplete-findings")
    key_bytes = _resolve_key(key)
    verified: list[str] = []
    seen: set[str] = set()

    def verify_finding(finding: dict[str, Any]) -> None:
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
        if fid in seen:
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                f"phase exit refused: graph finding {fid!r}: duplicate-finding-id "
                "(ambiguous batch: same id presented more than once)",
                finding_id=fid, reason="duplicate-finding-id")
        seen.add(fid)
        if phase is not None and finding.get("phase") != phase:
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                f"phase exit refused: graph finding {fid!r}: phase-mismatch "
                f"(expected phase {phase!r}, finding carries {finding.get('phase')!r})",
                finding_id=fid, reason="phase-mismatch")
        if repository is not None and finding.get("repository") != repository:
            raise GraphFindingGuardError(
                ErrorCode.E_POLICY,
                f"phase exit refused: graph finding {fid!r}: repository-mismatch "
                f"(expected repository {repository!r}, finding carries "
                f"{finding.get('repository')!r})",
                finding_id=fid, reason="repository-mismatch")
        verified.append(fid)

    kernel.each(verify_finding, findings)
    if expected is not None and set(verified) != set(expected):
        missing = tuple(x for x in expected if x not in seen)
        extra = tuple(x for x in verified if x not in set(expected))
        raise GraphFindingGuardError(
            ErrorCode.E_POLICY,
            f"phase exit refused: incomplete-findings (expected {expected!r}, "
            f"presented {tuple(verified)!r}; missing {missing!r}, unexpected {extra!r})",
            finding_id=missing[0] if missing else (extra[0] if extra else ""),
            reason="incomplete-findings")
    # expected_finding_ids / hitl_client stay optional bindings: without
    # an expected set there is no completeness check, and without a
    # client this is a verify-only exit (anchored=False), as before.
    anchored = False
    if hitl_client is not None:
        assert approver is not None  # checked above
        anchored_ids: list[str] = []

        def anchor_finding(finding: dict[str, Any]) -> None:
            fid = _finding_id_of(finding)
            sig = finding["sig"]
            try:
                _anchor_verified_finding(
                    finding, key_bytes=key_bytes, client=hitl_client,
                    approver=approver,
                    approver_proof=_resolve_finding_proof(approver_proof, fid, sig),
                    ledger_signing_key=ledger_signing_key)
            except Exception as exc:
                raise GraphFindingGuardError(
                    ErrorCode.E_DEP,
                    f"phase exit refused: anchoring graph finding {fid!r} failed ({exc}); "
                    f"already anchored: {tuple(anchored_ids)!r}; re-running is safe (idempotent)",
                    finding_id=fid, reason="anchor-failed",
                    anchored_finding_ids=tuple(anchored_ids)) from exc
            # _anchor_verified_finding already proved this outcome anchors
            # this finding (full ledger_key/client check inside); do not
            # re-judge it here with a weaker bound-only check.
            anchored_ids.append(fid)

        kernel.each(anchor_finding, findings)
        anchored = bool(findings) and len(anchored_ids) == len(findings)
    return PhaseExitReceipt(verified_finding_ids=tuple(verified), anchored=anchored)
