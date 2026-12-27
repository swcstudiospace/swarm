"""Signed pause/stop/circuit-reset control entries: sign, verify, refuse (U40).

Mirrors the U10 ``graph_finding_guard`` pattern (canonical JSON + HMAC-SHA256
+ ``key_id`` fingerprint, dedicated env key, fail-closed weak/missing key)
for control-plane mutations. A mutation entry is
``{action, target, approver, issued_at}``; the signature binds all four, so
replaying a valid signature under a different action/target is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import TYPE_CHECKING, Any

from .errors import ErrorCode, SwarmError

if TYPE_CHECKING:  # typing only; the seam is duck-typed at runtime
    from .hitl_ledger_store import HitlLedgerClient

__all__ = [
    "CONTROL_MUTATION_ACTIONS",
    "CONTROL_MUTATION_KEY_ENV",
    "ControlMutationGuardError",
    "anchor_signed_control_mutation",
    "canonical_control_mutation_bytes",
    "control_mutation_key_id",
    "make_signed_control_mutation",
    "require_signed_control_mutation",
    "sign_control_mutation",
    "verify_control_mutation",
]

CONTROL_MUTATION_KEY_ENV = "SWARM_CONTROL_MUTATION_KEY"
CONTROL_MUTATION_ACTIONS = frozenset({"pause", "stop", "circuit-reset"})
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
})
_SIG_HEX_LEN = 64
_HEXDIGITS = frozenset("0123456789abcdef")


class ControlMutationGuardError(SwarmError):
    """Control-mutation refusal (or key failure) naming action/target/reason."""

    def __init__(
        self, code: ErrorCode, message: str, *,
        action: str = "", target: str = "", reason: str = "",
    ) -> None:
        super().__init__(code, message)
        self.action = action
        self.target = target
        self.reason = reason


def _resolve_key(key: str | bytes | None) -> bytes:
    raw: bytes | None
    if isinstance(key, (str, bytes)):
        raw = key.encode("utf-8") if isinstance(key, str) else key
    elif key is None:
        raw = (os.environ.get(CONTROL_MUTATION_KEY_ENV) or "").encode("utf-8")
    else:
        raise ControlMutationGuardError(
            ErrorCode.E_INPUT, "control-mutation key must be str or bytes", reason="weak-key")
    stripped = raw.strip()
    if not stripped:
        raise ControlMutationGuardError(
            ErrorCode.E_DEP,
            f"fail-closed: control-mutation signing key missing "
            f"(pass key or set {CONTROL_MUTATION_KEY_ENV})",
            reason="missing-key")
    if len(stripped) < _MIN_KEY_LEN or stripped.lower() in _WEAK_KEYS:
        raise ControlMutationGuardError(
            ErrorCode.E_DEP,
            f"fail-closed: control-mutation signing key too short (<{_MIN_KEY_LEN} bytes) "
            "or a known weak/public value",
            reason="weak-key")
    return raw


def control_mutation_key_id(key: str | bytes | None = None) -> str:
    """Public fingerprint of the dedicated key: sha256(key)[:16] hex. Not secret."""
    return hashlib.sha256(_resolve_key(key)).hexdigest()[:16]


def _field(mutation: Any, name: str) -> str:
    if isinstance(mutation, dict):
        value = mutation.get(name)
        if isinstance(value, str):
            return value
    return ""


def _validate_fields(mutation: Any) -> tuple[str, str]:
    """(action, target) or raise typed; used by both sign and require paths."""
    action = _field(mutation, "action")
    target = _field(mutation, "target")

    def refuse(reason: str, label: str) -> ControlMutationGuardError:
        return ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation {action or '<missing>'}->{target or '<missing>'}: {label}",
            action=action, target=target, reason=reason)

    if not action.strip():
        raise refuse("missing-action", "'action' must be a non-empty string")
    if action not in CONTROL_MUTATION_ACTIONS:
        raise refuse("unknown-action", f"action {action!r} is not pause/stop/circuit-reset")
    if not target.strip():
        raise refuse("missing-target", "'target' must be a non-empty string")
    if not _field(mutation, "approver").strip():
        raise refuse("missing-approver", "'approver' must be a non-empty string")
    if not _field(mutation, "issued_at").strip():
        raise refuse("missing-issued-at", "'issued_at' must be a non-empty string")
    return action, target


def canonical_control_mutation_bytes(mutation: dict[str, Any]) -> bytes:
    """Canonical JSON of the entry without ``sig`` (the bytes that are signed)."""
    body = {k: v for k, v in mutation.items() if k != "sig"}
    try:
        return json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation {_field(mutation, 'action') or '<missing>'}: "
            f"not JSON-encodable ({exc})",
            action=_field(mutation, "action"), target=_field(mutation, "target"),
            reason="unencodable") from exc


def _signature(mutation: dict[str, Any], key_bytes: bytes) -> str:
    return hmac.new(key_bytes, canonical_control_mutation_bytes(mutation), hashlib.sha256).hexdigest()


def sign_control_mutation(mutation: dict[str, Any], *, key: str | bytes | None = None) -> dict[str, Any]:
    """Return a signed copy of ``mutation`` (input is not mutated; any old sig is dropped)."""
    _validate_fields(mutation)
    key_bytes = _resolve_key(key)
    signed = {k: v for k, v in mutation.items() if k != "sig"}
    signed["key_id"] = hashlib.sha256(key_bytes).hexdigest()[:16]
    signed["sig"] = _signature(signed, key_bytes)
    return signed


def make_signed_control_mutation(
    action: str, target: str, approver: str, issued_at: str, *,
    key: str | bytes | None = None,
) -> dict[str, Any]:
    """Build and sign a well-formed control-mutation entry."""
    return sign_control_mutation(
        {"action": action, "target": target, "approver": approver, "issued_at": issued_at},
        key=key)


def _verify_reason(
    mutation: Any, key_bytes: bytes, *,
    expected_action: str | None = None, expected_target: str | None = None,
) -> str:
    """Empty string when valid, else the refusal reason."""
    action, target = _validate_fields(mutation)
    if expected_action is not None and action != expected_action:
        return "action-mismatch"
    if expected_target is not None and target != expected_target:
        return "target-mismatch"
    sig = mutation.get("sig") if isinstance(mutation, dict) else None
    if not isinstance(sig, str) or not sig:
        return "missing-signature"
    if mutation.get("key_id") != hashlib.sha256(key_bytes).hexdigest()[:16]:
        return "key-mismatch"
    if len(sig) != _SIG_HEX_LEN or any(c not in _HEXDIGITS for c in sig):
        return "tampered"
    try:
        expected = _signature(mutation, key_bytes)
    except ControlMutationGuardError:
        return "unencodable"
    return "" if hmac.compare_digest(sig, expected) else "tampered"


def require_signed_control_mutation(
    mutation: Any, *, key: str | bytes | None = None,
    expected_action: str | None = None, expected_target: str | None = None,
) -> dict[str, Any]:
    """Return ``mutation`` only when validly signed (and bound, when expected given).

    Refuses loudly (typed error naming action/target + reason) on unsigned,
    mismatched-key, tampered, malformed, or replayed-across-binding entries.
    ``None`` is reported as ``missing-signature`` (an absent entry is the
    unsigned legacy shape), not as a malformed entry.
    """
    if mutation is None:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            "control mutation refused: missing-signature (no signed entry supplied)",
            reason="missing-signature")
    key_bytes = _resolve_key(key)
    try:
        reason = _verify_reason(
            mutation, key_bytes, expected_action=expected_action, expected_target=expected_target)
    except ControlMutationGuardError as exc:
        raise ControlMutationGuardError(
            exc.code, f"control mutation refused: {exc}",
            action=exc.action, target=exc.target, reason=exc.reason) from exc
    if reason:
        action = _field(mutation, "action")
        target = _field(mutation, "target")
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation refused: {action!r}->{target!r}: {reason}",
            action=action, target=target, reason=reason)
    return mutation


def verify_control_mutation(mutation: Any, *, key: str | bytes | None = None) -> bool:
    """True only when ``mutation`` carries a valid signature under the dedicated key."""
    key_bytes = _resolve_key(key)
    try:
        return _verify_reason(mutation, key_bytes) == ""
    except ControlMutationGuardError:
        return False


def anchor_signed_control_mutation(
    signed_mutation: dict[str, Any], *, client: HitlLedgerClient,
    approver: str | None = None, key: str | bytes | None = None,
) -> Any:
    """Verify, then anchor through the existing HITL client seam (U10 pattern).

    Reuses ``HitlLedgerClient.record_answer`` unchanged (item
    ``control-mutation:<action>:<target>``, answer ``sig:<sig>``,
    idempotency key derived from action+target+signature, so
    re-anchoring the same entry is a deduped no-op). ``approver`` defaults
    to the entry's bound approver. The item must already exist in the
    store (the seam's inherited constraint).
    """
    from .hitl_ledger_store import AnswerRequest, approval_token

    verified = require_signed_control_mutation(signed_mutation, key=key)
    who = (approver or verified.get("approver") or "").strip()
    if not who:
        raise ControlMutationGuardError(
            ErrorCode.E_INPUT,
            "anchoring a signed control mutation requires an approver identity",
            action=_field(verified, "action"), target=_field(verified, "target"),
            reason="missing-approver")
    action, target = verified["action"], verified["target"]
    sig = verified["sig"]
    return client.record_answer(AnswerRequest(
        item_id=f"control-mutation:{action}:{target}",
        answer=f"sig:{sig}",
        approver=who,
        approver_proof=approval_token(_resolve_key(key), who),
        idempotency_key=f"control-mutation:{action}:{target}:{sig[:16]}",
    ))
