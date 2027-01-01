"""Signed pause/resume/stop/circuit-reset control entries: sign, verify, refuse (U40).

Mirrors the U10 ``graph_finding_guard`` pattern (canonical JSON + HMAC-SHA256
+ ``key_id`` fingerprint, dedicated env key, fail-closed weak/missing key)
for control-plane mutations. A mutation entry is
``{action, target, approver, issued_at}``; the signature binds all four, so
replaying a valid signature under a different action/target is refused.
Entries carry only those four fields plus the ``key_id``/``sig`` envelope:
extra fields are stripped at signing and refused at verification, so a
verified entry can be forwarded downstream without leaking unsanitized
fields. ``issued_at`` must be fresh (within ``max_age_seconds`` of the
verification time, allowing a small clock skew into the future); a captured
entry therefore stops verifying after the window instead of replaying
forever. Pass ``max_age_seconds=None`` only for offline/local checks.

Single-use note: the optional client-side ``consumed_sigs`` set is
per-instance/in-memory only, so the server's consumed-signature store is
authoritative: it is file-backed (path configurable, surviving restarts
on the same filesystem and, when replicas share the filesystem path,
across replicas) and re-read on each consume. A fresh client/direct POST
cannot bypass it within the freshness window; only a deployment that
points replicas at disjoint stores loses cross-replica recall.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .errors import ErrorCode, SwarmError
from .continuum import kernel

if TYPE_CHECKING:  # typing only; the seam is duck-typed at runtime
    from .hitl_ledger_store import HitlLedgerClient

__all__ = [
    "CONTROL_MUTATION_ACTIONS",
    "CONTROL_MUTATION_KEY_ENV",
    "CONTROL_MUTATION_MAX_AGE_SECONDS",
    "ControlMutationGuardError",
    "anchor_signed_control_mutation",
    "approver_key_id",
    "canonical_control_mutation_bytes",
    "control_mutation_key_id",
    "make_signed_control_mutation",
    "require_signed_control_mutation",
    "sign_control_mutation",
    "verify_control_mutation",
]

CONTROL_MUTATION_KEY_ENV = "SWARM_CONTROL_MUTATION_KEY"
CONTROL_MUTATION_ACTIONS = frozenset({"pause", "resume", "stop", "circuit-reset"})
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
    # Formerly shipped public test keys: never deployment signing keys.
    b"u40-ephemeral-key-0123456789ab",
    b"test-control-mutation-key-0123456789",
    # Formerly shipped public keys from the HITL/phoenix test fixtures.
    b"runtime-signing-key-9f27c1a8b4d64e01",
    b"test-signing-key-0123456789abcdef",
})
#: Formerly shipped deterministic test keys: hex SHA-256 of these public
#: seed strings. Anyone can compute them, so they are never accepted as
#: deployment keys even though they pass the length check.
_WEAK_KEY_SEEDS = (
    b"u40-ephemeral-seed-control-mutation", b"u40-ephemeral-seed-other",
    b"u40-ephemeral-seed-ledger", b"u40-ephemeral-seed-phoenix-test",
    b"swarm-control-test-mutation-seed",
)
_WEAK_KEYS = _WEAK_KEYS | frozenset(
    hashlib.sha256(seed).hexdigest().encode() for seed in _WEAK_KEY_SEEDS)
_SIG_HEX_LEN = 64
_HEXDIGITS = frozenset("0123456789abcdef")
#: Signed payload fields, in canonical order. Anything else is not part of a
#: control-mutation entry: stripped at signing, refused at verification.
_SIGNED_FIELDS = ("action", "target", "approver", "issued_at")
_SIGNED_FIELD_SET = frozenset(_SIGNED_FIELDS)
_ENVELOPE_FIELDS = frozenset({"key_id", "sig", "approver_proof"})
#: Default freshness window for ``issued_at`` (seconds); entries older than
#: this (or issued more than the clock skew in the future) are refused.
CONTROL_MUTATION_MAX_AGE_SECONDS = 300.0
_CLOCK_SKEW_SECONDS = 60.0
#: Unicode White_Space only -- exactly Elixir String.trim's set. Python's
#: argument-less str.strip() additionally removes U+001C-U+001F, which
#: String.trim preserves; trimming with this explicit set keeps both
#: sides byte-identical for edge characters in signed fields.
_WHITE_SPACE_CHARS = (
    "\t\n\x0b\x0c\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _trim(value: str) -> str:
    return value.strip(_WHITE_SPACE_CHARS)


# One Python json escape: \\uXXXX as a unit, otherwise the backslash plus one character.
_JASON_ESCAPE = re.compile(r"\\(?:u.{4}|.)", re.DOTALL)
_JASON_SHORT_ESCAPES = {"\\b": "\\u0008", "\\f": "\\u000c"}


def _jason_escape(match: re.Match[str]) -> str:
    escape = match[0]
    if len(escape) == 2:
        return _JASON_SHORT_ESCAPES.get(escape, escape)
    return escape.lower()  # \\uXXXX: only the hex digits can change case


def _mirror_jason_escapes(text: str) -> str:
    """Rewrite Python json escapes to Jason's: \\b/\\f become \\u0008/\\u000c.

    Escape-aware scan (an escaped backslash is passed through untouched,
    so a literal backslash+b in a value is never rewritten) and \\u hex
    is lowercased, matching Jason.encode!/1 output byte-for-byte.
    """
    return _JASON_ESCAPE.sub(_jason_escape, text)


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
    if isinstance(key, str):
        raw = _trim(key).encode("utf-8")
    elif isinstance(key, bytes):
        try:
            raw = _trim(key.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            raw = key.strip()
    elif key is None:
        raw = _trim(os.environ.get(CONTROL_MUTATION_KEY_ENV) or "").encode("utf-8")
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
    # Canonical key identity is the stripped key: surrounding whitespace from
    # env/config plumbing must not change key_id or the HMAC.
    return stripped


def control_mutation_key_id(key: str | bytes | None = None) -> str:
    """Public fingerprint of the dedicated key: sha256(key)[:16] hex. Not secret."""
    return hashlib.sha256(_resolve_key(key)).hexdigest()[:16]


def approver_key_id(key: str | bytes) -> str:
    """Registered fingerprint of an approver's own key: sha256(key)[:16] hex.

    Trusted config registers one fingerprint per approver identity; the
    presenter must prove possession of the matching key at anchor time.
    """
    raw = _trim(key).encode("utf-8") if isinstance(key, str) else _trim(
        key.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape").strip() if isinstance(key, bytes) else b""
    return hashlib.sha256(raw).hexdigest()[:16]


def _field(mutation: Any, name: str) -> str:
    if isinstance(mutation, dict):
        value = mutation.get(name)
        if isinstance(value, str):
            return value
    return ""


def _canonical_str(mutation: Any, name: str) -> str:
    """Stripped string value of a signed field; '' when missing or non-string."""
    if isinstance(mutation, dict):
        value = mutation.get(name)
        if isinstance(value, str):
            return _trim(value)
    return ""


def _validate_fields(mutation: Any) -> tuple[str, str]:
    """(action, target) stripped, or raise typed; used by both sign and require paths.

    Every signed field must be a real string: a non-string value is refused
    under that field's ``missing-*`` reason instead of being signed verbatim
    (sign/verify asymmetry). Surrounding whitespace is canonicalised away
    here, so signing, verification and expected-action/target comparisons
    all operate on the stripped values that are actually signed.
    """
    action = _canonical_str(mutation, "action")
    target = _canonical_str(mutation, "target")

    def refuse(reason: str, label: str) -> ControlMutationGuardError:
        return ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation {action or '<missing>'}->{target or '<missing>'}: {label}",
            action=action, target=target, reason=reason)

    if not action:
        raise refuse("missing-action", "'action' must be a non-empty string")
    if action not in CONTROL_MUTATION_ACTIONS:
        raise refuse("unknown-action", f"action {action!r} is not pause/resume/stop/circuit-reset")
    if not target:
        raise refuse("missing-target", "'target' must be a non-empty string")
    if not _canonical_str(mutation, "approver"):
        raise refuse("missing-approver", "'approver' must be a non-empty string")
    if not _canonical_str(mutation, "issued_at"):
        raise refuse("missing-issued-at", "'issued_at' must be a non-empty string")
    # Lone surrogates have no UTF-8 encoding and no Jason counterpart:
    # refuse them identically here instead of diverging at encode time.
    def require_encodable(name: str) -> None:
        value = _canonical_str(mutation, name)
        if any(0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise refuse("unencodable", f"'{name}' contains a lone surrogate")

    kernel.each(require_encodable, _SIGNED_FIELDS)
    return action, target


def _canonical_entry(mutation: dict[str, Any]) -> dict[str, Any]:
    """Signed/envelope fields with string values stripped (the signed form)."""
    return {
        k: _trim(value) if isinstance(value, str) else value
        for k in (*_SIGNED_FIELDS, "key_id", "sig", "approver_proof")
        if k in mutation
        for value in (mutation[k],)
    }


# Extended ISO8601 only, mirroring Elixir DateTime.from_iso8601:
# YYYY-MM-DDTHH:MM:SS[.frac](Z|±HH:MM). Basic format (20260101T000000+0000),
# missing separators, a space separator and lowercase z/t are refused.
_EXTENDED_ISO8601_RE = re.compile(
    r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z")


def _parse_issued_at(value: str) -> datetime | None:
    # Strictly mirror the Elixir server (DateTime.from_iso8601 extended
    # grammar): an explicit offset (Z or ±HH:MM) and a 'T' time separator
    # are required. Naive, date-only, basic-format, space-separated and
    # lowercase-z forms are refused here too, so a Python-minted entry
    # cannot be one the server rejects.
    text = _trim(value)
    if not text or not _EXTENDED_ISO8601_RE.match(text):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _freshness_reason(mutation: Any, *, now: datetime | None, max_age_seconds: float | None) -> str:
    issued = _parse_issued_at(_field(mutation, "issued_at"))
    if issued is None:
        return "invalid-issued-at"
    if max_age_seconds is None:
        return ""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age = (current.astimezone(timezone.utc) - issued).total_seconds()
    if age < -_CLOCK_SKEW_SECONDS:
        return "not-yet-valid"
    if age > max_age_seconds:
        return "expired"
    return ""


def canonical_control_mutation_bytes(mutation: dict[str, Any]) -> bytes:
    """Canonical JSON of the signed fields (plus ``key_id``), without ``sig``."""
    body = {k: (_trim(mutation[k]) if isinstance(mutation[k], str) else mutation[k])
            for k in _SIGNED_FIELDS if k in mutation}
    if "key_id" in mutation:
        body["key_id"] = _trim(mutation["key_id"]) if isinstance(mutation["key_id"], str) else mutation["key_id"]
    try:
        # Mirror Elixir Jason.encode!/1 exactly: non-ASCII stays raw
        # UTF-8 (ensure_ascii=False), &, < and > are escaped, and
        # control escapes are Jason-style \\u00XX (json.dumps emits
        # \b/\f for U+0008/U+000C, which _mirror_jason_escapes rewrites).
        # &, < and > occur only inside string literals in this flat
        # object, so a textual replace of the encoded form is safe.
        text = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
        # DEL (U+007F) is raw in Python's output but escaped by Jason;
        # escape it explicitly so both sides agree byte-for-byte. The
        # &<> replaces are safe textually: those characters occur only
        # inside string literals of this flat object (never structural,
        # and never inside a \uXXXX escape this pass just produced).
        return (
            _mirror_jason_escapes(text)
            .replace("\x7f", "\\u007f")
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .encode("utf-8")
        )
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation {_field(mutation, 'action') or '<missing>'}: "
            f"not JSON-encodable ({exc})",
            action=_field(mutation, "action"), target=_field(mutation, "target"),
            reason="unencodable") from exc


def _signature(mutation: dict[str, Any], key_bytes: bytes) -> str:
    return hmac.new(key_bytes, canonical_control_mutation_bytes(mutation), hashlib.sha256).hexdigest()


def _approver_key_bytes(approver_key: str | bytes) -> bytes:
    return (
        _trim(approver_key).encode("utf-8") if isinstance(approver_key, str)
        else _trim(approver_key.decode("utf-8", "surrogateescape")).encode(
            "utf-8", "surrogateescape").strip() if isinstance(approver_key, bytes)
        else b"")


def sign_control_mutation(
    mutation: dict[str, Any], *, key: str | bytes | None = None,
    approver_key: str | bytes | None = None,
) -> dict[str, Any]:
    """Return a signed copy of ``mutation`` (input is not mutated; any old sig is dropped)."""
    action, target = _validate_fields(mutation)
    if _parse_issued_at(_canonical_str(mutation, "issued_at")) is None:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            f"control mutation {action!r}->{target!r}: 'issued_at' must be an ISO8601 "
            "timestamp with an explicit offset (e.g. 2026-01-01T00:00:00Z)",
            action=action, target=target, reason="invalid-issued-at")
    key_bytes = _resolve_key(key)
    # Allowlist only, canonical (stripped-string) values: extra input fields
    # never enter (or leak from) a signed entry, and what is signed is exactly
    # what verification canonicalises and compares.
    signed = {k: _trim(mutation[k]) for k in _SIGNED_FIELDS if k in mutation}
    signed["key_id"] = hashlib.sha256(key_bytes).hexdigest()[:16]
    signed["sig"] = _signature(signed, key_bytes)
    if approver_key is not None:
        approver_bytes = _approver_key_bytes(approver_key)
        if not approver_bytes:
            raise ControlMutationGuardError(
                ErrorCode.E_DEP,
                "fail-closed: a non-empty approver key is required to mint approver_proof",
                action=action, target=target, reason="missing-approver-key")
        # Envelope (not part of the control-key signature): HMAC of the
        # canonical entry under the approver's own key. The Elixir plug
        # verifies it against the server-registered approver key, so a
        # holder of only the shared control key cannot frame an approver.
        signed["approver_proof"] = hmac.new(
            approver_bytes, canonical_control_mutation_bytes(signed), hashlib.sha256).hexdigest()
    return signed


def make_signed_control_mutation(
    action: str, target: str, approver: str, issued_at: str, *,
    key: str | bytes | None = None, approver_key: str | bytes | None = None,
) -> dict[str, Any]:
    """Build and sign a well-formed control-mutation entry."""
    return sign_control_mutation(
        {"action": action, "target": target, "approver": approver, "issued_at": issued_at},
        key=key, approver_key=approver_key)


def _verify_reason(
    mutation: Any, key_bytes: bytes, *,
    expected_action: str | None = None, expected_target: str | None = None,
    now: datetime | None = None,
    max_age_seconds: float | None = CONTROL_MUTATION_MAX_AGE_SECONDS,
) -> str:
    """Empty string when valid, else the refusal reason."""
    action, target = _validate_fields(mutation)
    if isinstance(mutation, dict) and set(mutation) - _SIGNED_FIELD_SET - _ENVELOPE_FIELDS:
        return "unexpected-field"
    # Expected values and key_id are canonicalised (stripped) exactly as
    # the signed fields are, mirroring the Elixir server's String.trim
    # comparisons: a whitespace-padded key_id/expected value signs and
    # verifies consistently instead of failing fail-closed here only.
    exp_action = _trim(expected_action) if isinstance(expected_action, str) else expected_action
    exp_target = _trim(expected_target) if isinstance(expected_target, str) else expected_target
    if exp_action is not None and action != exp_action:
        return "action-mismatch"
    if exp_target is not None and target != exp_target:
        return "target-mismatch"
    sig = mutation.get("sig") if isinstance(mutation, dict) else None
    if not isinstance(sig, str) or not sig:
        return "missing-signature"
    raw_key_id = mutation.get("key_id") if isinstance(mutation, dict) else None
    if not isinstance(raw_key_id, str) or _trim(raw_key_id) != hashlib.sha256(key_bytes).hexdigest()[:16]:
        return "key-mismatch"
    if len(sig) != _SIG_HEX_LEN or any(c not in _HEXDIGITS for c in sig):
        return "tampered"
    try:
        expected = _signature(mutation, key_bytes)
    except ControlMutationGuardError:
        return "unencodable"
    if not hmac.compare_digest(sig, expected):
        return "tampered"
    # Freshness last (after the signature): tampering stays "tampered", while a
    # legitimately signed but captured entry stops verifying once it is stale.
    return _freshness_reason(mutation, now=now, max_age_seconds=max_age_seconds)


def require_signed_control_mutation(
    mutation: Any, *, key: str | bytes | None = None,
    expected_action: str | None = None, expected_target: str | None = None,
    now: datetime | None = None,
    max_age_seconds: float | None = CONTROL_MUTATION_MAX_AGE_SECONDS,
    consumed_sigs: set[str] | None = None,
) -> dict[str, Any]:
    """Return a sanitized copy of ``mutation`` only when validly signed.

    When ``consumed_sigs`` (a caller-owned set of signature strings) is
    given, a valid entry whose signature is already in the set is refused
    as ``replayed`` and a newly accepted signature is added to it: this is
    the single-use seam for capture/replay defence (the Phoenix server
    keeps its own file-backed consumed store; the client passes a
    per-client set). The client set is in-memory only and does not survive
    restart or span replicas; the server store is authoritative.
    ``None`` (the default) performs no consumption, for offline checks.

    Refuses loudly (typed error naming action/target + reason) on unsigned,
    mismatched-key, tampered, malformed, stale (``expired``/``not-yet-valid``/
    ``invalid-issued-at``), extra-field, or replayed-across-binding entries.
    The returned dict carries only the signed fields plus ``key_id``/``sig``,
    so callers may forward it downstream verbatim. ``None`` is reported as
    ``missing-signature`` (an absent entry is the unsigned legacy shape), not
    as a malformed entry; migrate legacy callers with
    ``make_signed_control_mutation``.
    """
    if mutation is None:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            "control mutation refused: missing-signature (no signed entry supplied; "
            "migrate with make_signed_control_mutation)",
            reason="missing-signature")
    key_bytes = _resolve_key(key)
    try:
        reason = _verify_reason(
            mutation, key_bytes, expected_action=expected_action, expected_target=expected_target,
            now=now, max_age_seconds=max_age_seconds)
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
    canonical = _canonical_entry(mutation)
    if consumed_sigs is not None:
        sig_value = canonical.get("sig")
        if isinstance(sig_value, str) and sig_value in consumed_sigs:
            raise ControlMutationGuardError(
                ErrorCode.E_POLICY,
                f"control mutation refused: {_field(mutation, 'action')!r}->{_field(mutation, 'target')!r}: replayed",
                action=_field(mutation, "action"), target=_field(mutation, "target"),
                reason="replayed")
        if isinstance(sig_value, str):
            consumed_sigs.add(sig_value)
    return canonical


def verify_control_mutation(
    mutation: Any, *, key: str | bytes | None = None,
    now: datetime | None = None,
    max_age_seconds: float | None = CONTROL_MUTATION_MAX_AGE_SECONDS,
) -> bool:
    """True only when ``mutation`` carries a valid, fresh signature under the key.

    Pure predicate: a missing/weak key (or any other guard failure) yields
    ``False``, never an exception. Use ``require_signed_control_mutation``
    when the refusal reason matters.
    """
    try:
        key_bytes = _resolve_key(key)
    except ControlMutationGuardError:
        return False
    try:
        return _verify_reason(mutation, key_bytes, now=now, max_age_seconds=max_age_seconds) == ""
    except ControlMutationGuardError:
        return False


def _ledger_key_bytes(
    *, ledger_key: str | bytes | None, signing_key: str | bytes | None,
) -> bytes:
    # Fail closed: the ledger key must be supplied explicitly by the caller.
    # Never extract it from a duck-typed client/store (client.store._key()):
    # holding a store-backed client must not by itself mint approver proofs.
    raw = ledger_key if ledger_key is not None else signing_key
    if isinstance(raw, (str, bytes)):
        stripped = raw.strip() if isinstance(raw, str) else raw.strip()
        if stripped:
            return stripped  # type: ignore[return-value]
    raise ControlMutationGuardError(
        ErrorCode.E_DEP,
        "fail-closed: anchoring requires the HITL ledger key (pass ledger_key "
        "explicitly); the control-mutation key and any client/store key are "
        "never substituted for it",
        reason="missing-ledger-key")


def anchor_signed_control_mutation(
    signed_mutation: dict[str, Any], *, client: HitlLedgerClient,
    approver: str | None = None, key: str | bytes | None = None,
    ledger_key: str | bytes | None = None, signing_key: str | bytes | None = None,
    approver_key: str | bytes | None = None,
    approver_key_id: str | bytes | None = None,
    consumed_sigs: set[str] | None = None,
) -> Any:
    """Verify, then anchor through the existing HITL client seam (U10 pattern).

    Reuses ``HitlLedgerClient.record_answer`` unchanged (item
    ``control-mutation:<action>:<target>``, answer ``sig:<sig[:16]>`` --
    an audit fingerprint only, never the reusable full signature,
    idempotency key derived from action+target+signature, so
    re-anchoring the same entry is a deduped no-op). ``approver`` defaults
    to the entry's bound approver. The item must already exist in the
    store (the seam's inherited constraint). The approver proof recorded
    is the bound ``answer_approval_token`` over this item/answer/
    idempotency key (and the client store's resolved path when the
    client exposes one) — the exact credential
    ``HitlLedgerStore.record_answer`` verifies — minted with the HITL
    ledger key (``ledger_key``, alias ``signing_key``), never extracted
    from the client; without it this fails closed
    (``missing-ledger-key``) before any write. The approver's own key is
    separately verified against the trusted fingerprint registry below
    before any proof is minted, so this helper cannot be used by a
    control/ledger-key holder alone to anchor as another approver.
    """
    from .hitl_ledger_store import AnswerRequest, answer_approval_token

    verified = require_signed_control_mutation(signed_mutation, key=key, consumed_sigs=consumed_sigs)
    bound_approver = _canonical_str(verified, "approver")
    if approver is not None and _trim(approver) != bound_approver:
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            "anchoring a signed control mutation as a different approver than "
            "the approver bound in the signed entry is refused",
            action=_field(verified, "action"), target=_field(verified, "target"),
            reason="approver-mismatch")
    who = bound_approver
    if not who:
        raise ControlMutationGuardError(
            ErrorCode.E_INPUT,
            "anchoring a signed control mutation requires an approver identity",
            action=_field(verified, "action"), target=_field(verified, "target"),
            reason="missing-approver")
    action, target = verified["action"], verified["target"]
    sig = verified["sig"]
    ledger_bytes = _ledger_key_bytes(ledger_key=ledger_key, signing_key=signing_key)
    ledger_bytes = ledger_bytes.encode("utf-8") if isinstance(ledger_bytes, str) else ledger_bytes
    # Non-repudiation seam: the bound approver name inside the symmetric
    # control-key HMAC is self-asserted, so anchoring additionally
    # requires the approver's own key (explicit, distinct from both the
    # control-mutation and ledger keys). The proof binds the whole
    # canonical signed entry (action/target/approver/issued_at/key_id),
    # so a worker holding only the control+ledger keys cannot mint a
    # genuine proof framing another approver. Still symmetric: it does
    # not give third-party non-repudiation against the approver-key
    # holder itself.
    if approver_key is None:
        raise ControlMutationGuardError(
            ErrorCode.E_DEP,
            "fail-closed: anchoring requires the approver's own key "
            "(pass approver_key explicitly); the control-mutation and "
            "ledger keys are never substituted for it",
            action=action, target=target, reason="missing-approver-key")
    approver_bytes = _approver_key_bytes(approver_key)
    if not approver_bytes:
        raise ControlMutationGuardError(
            ErrorCode.E_DEP,
            "fail-closed: anchoring requires a non-empty approver key",
            action=action, target=target, reason="missing-approver-key")
    if approver_bytes in (ledger_bytes, _resolve_key(key)):
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            "approver key must be distinct from the control-mutation and ledger keys",
            action=action, target=target, reason="approver-key-not-distinct")
    # F-71: expected fingerprint comes ONLY from trusted registered
    # config (env SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS=
    # "name:fp16,..."), never from a caller-supplied approver_key_id
    # (kept ignored for compat: a presenter must not register their
    # own key as the victim's fingerprint).
    _ = approver_key_id
    _registry = _trim(os.environ.get("SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS") or "")
    # The last registry entry naming the approver wins.
    _expected = next(
        (
            _trim(_fp)
            for _name, _sep, _fp in (entry.rpartition(":") for entry in reversed(_registry.split(",")))
            if _sep and _trim(_name) == who
        ),
        "",
    )
    if not _expected:
        raise ControlMutationGuardError(
            ErrorCode.E_DEP,
            "fail-closed: no registered approver fingerprint for the bound "
            "approver in SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS",
            action=action, target=target, reason="missing-approver-key-id")
    if not hmac.compare_digest(hashlib.sha256(approver_bytes).hexdigest()[:16], _expected):
        raise ControlMutationGuardError(
            ErrorCode.E_POLICY,
            "approver key does not match the registered fingerprint for the bound approver",
            action=action, target=target, reason="approver-key-mismatch")
    # F-72: full-length (non-credential) fingerprint of the sig, never the
    # reusable sig itself and never a truncated prefix.
    sig_fp = hashlib.sha256(sig.encode("utf-8")).hexdigest()
    item_id = f"control-mutation:{action}:{target}"
    answer = f"sigfp:{sig_fp}"
    idempotency_key = f"control-mutation:{action}:{target}:{sig_fp}"
    # The real store verifies approver_proof as the bound
    # answer_approval_token over item/answer/idempotency key (and the
    # store's resolved path when the client exposes its store); mint
    # exactly that (the approver-key fingerprint check above gates
    # this helper, and the ledger key is therefore used for the proof,
    # not merely checked).
    _store_path = getattr(getattr(client, "store", None), "path", None)
    proof = answer_approval_token(
        ledger_bytes, who, item_id=item_id, answer=answer,
        idempotency_key=idempotency_key,
        store_id=str(_store_path.resolve()) if _store_path is not None else None)
    return client.record_answer(AnswerRequest(
        item_id=item_id,
        answer=answer,
        approver=who,
        approver_proof=proof,
        idempotency_key=idempotency_key,
    ))
