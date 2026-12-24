"""Signed binding receipts in task provenance: bind a task to a dispatch (U33).

Data shape (pinned in ``.planning/phases/XSTACK/U33/PLAN.md``): a receipt is a
JSON object with exactly ``{receipt_version, task_id, source, operation,
deadline, producer, issued_at, key_id, sig}``. ``source``/``operation``/
``deadline`` are the identity of the U32 foreign-dispatch receive envelope
(``swarm.foreign_dispatch._validate_receive_envelope``), with ``deadline``
normalised to epoch seconds; the payload is deliberately not bound.
``producer`` names who issued the binding and ``issued_at`` is epoch seconds.

Signing follows the U10 pattern in ``swarm.graph_finding_guard`` (reused, not
edited): stdlib HMAC-SHA256 hex over the canonical JSON of the receipt
without ``sig`` (``sort_keys``, compact separators, ``allow_nan=False``),
plus a public ``key_id = sha256(key)[:16]`` fingerprint that is itself
signed. The key is a *dedicated* binding-receipt key — explicit ``key``
argument, else ``SWARM_BINDING_RECEIPT_KEY`` only. No fallback to the generic
signing key or the public dev key; missing/short/known-weak keys fail closed
(``E-DEP``) on both sign and verify.

Provenance write: the receipt is stored additively at
``notes_json["binding_receipt"]`` on the task row via the existing
``TaskStore.set_notes`` merge — no new column, no schema migration, and
``taskstore.py`` itself is untouched. Verification happens on the receipt
read path (:func:`read_binding_receipt`); plain ``TaskStore.get`` is
unchanged and never verifies.

Legacy policy: tasks predating this unit have no receipt key and stay
readable — :func:`read_binding_receipt` returns ``None`` by default, and
raises ``missing-receipt`` only under ``require=True``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
from collections.abc import Mapping
from typing import Any

from .errors import ErrorCode, SwarmError
from .foreign_dispatch import _deadline_epoch, _validate_receive_envelope

__all__ = [
    "BINDING_RECEIPT_KEY_ENV",
    "BINDING_RECEIPT_FIELD",
    "RECEIPT_FIELDS",
    "RECEIPT_VERSION",
    "BindingReceiptError",
    "bind_task",
    "binding_receipt_key_id",
    "canonical_receipt_bytes",
    "read_binding_receipt",
    "require_verified_binding_receipt",
    "sign_binding_receipt",
    "verify_binding_receipt",
]

BINDING_RECEIPT_KEY_ENV = "SWARM_BINDING_RECEIPT_KEY"
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
})
_SIG_HEX_LEN = 64
_HEXDIGITS = frozenset("0123456789abcdef")
# Epoch seconds must be a plausible calendar time: 1970-01-01 .. 9999-12-31.
_MAX_EPOCH_SECONDS = 253402300799.0

RECEIPT_VERSION = "swarm-binding-receipt.v1"
#: notes_json key the receipt lives under (display: ``notes.binding_receipt``).
BINDING_RECEIPT_FIELD = "binding_receipt"
_FIELD_DISPLAY = f"notes.{BINDING_RECEIPT_FIELD}"
RECEIPT_FIELDS = frozenset({
    "receipt_version", "task_id", "source", "operation", "deadline",
    "producer", "issued_at", "key_id", "sig",
})


class BindingReceiptError(SwarmError):
    """Binding-receipt refusal (or key failure) naming the task, field and reason."""

    def __init__(self, code: ErrorCode, message: str, *, task_id: str = "",
                 reason: str = "") -> None:
        super().__init__(code, message)
        self.task_id = task_id
        self.reason = reason


def _resolve_key(key: str | bytes | None) -> bytes:
    raw: bytes | None
    if isinstance(key, str):
        try:
            raw = key.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise BindingReceiptError(
                ErrorCode.E_DEP, "fail-closed: binding-receipt key cannot be encoded as UTF-8",
                reason="weak-key") from exc
    elif isinstance(key, bytes):
        raw = key
    elif key is None:
        env = os.environ.get(BINDING_RECEIPT_KEY_ENV) or ""
        try:
            raw = env.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise BindingReceiptError(
                ErrorCode.E_DEP, "fail-closed: binding-receipt key cannot be encoded as UTF-8",
                reason="weak-key") from exc
    else:
        raise BindingReceiptError(
            ErrorCode.E_INPUT, "binding-receipt key must be str or bytes", reason="weak-key")
    stripped = raw.strip()
    if not stripped:
        raise BindingReceiptError(
            ErrorCode.E_DEP,
            f"fail-closed: binding-receipt signing key missing (pass key or set {BINDING_RECEIPT_KEY_ENV})",
            reason="missing-key")
    if len(stripped) < _MIN_KEY_LEN or stripped.lower() in _WEAK_KEYS:
        raise BindingReceiptError(
            ErrorCode.E_DEP,
            f"fail-closed: binding-receipt signing key too short (<{_MIN_KEY_LEN} bytes) "
            "or a known weak/public value",
            reason="weak-key")
    # Sign/verify with the stripped key actually checked above, so a key
    # padded with accidental whitespace (e.g. from the environment) is the
    # same key an operator inspected, not a silently different one.
    return stripped


def binding_receipt_key_id(key: str | bytes | None = None) -> str:
    """Public fingerprint of the dedicated key: sha256(key)[:16] hex. Not secret."""
    return hashlib.sha256(_resolve_key(key)).hexdigest()[:16]


def _task_id_of(receipt: Any) -> str:
    if isinstance(receipt, Mapping):
        value = receipt.get("task_id")
        if isinstance(value, str):
            return value.strip()
    return ""


def _refusal(task_id: str, reason: str) -> BindingReceiptError:
    named = task_id or "<missing>"
    return BindingReceiptError(
        ErrorCode.E_POLICY,
        f"binding receipt for task {named!r} field {_FIELD_DISPLAY!r}: {reason}",
        task_id=named, reason=reason)


def _require_non_empty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BindingReceiptError(
            ErrorCode.E_INPUT, f"binding receipt {name} must be a non-empty string",
            reason="bad-input")
    return value.strip()


def canonical_receipt_bytes(receipt: Mapping[str, Any]) -> bytes:
    """Canonical JSON of the receipt without ``sig`` (the bytes that are signed)."""
    body = {k: v for k, v in receipt.items() if k != "sig"}
    try:
        return json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        task_id = _task_id_of(receipt)
        raise _refusal(task_id, "unencodable") from exc


def _signature(receipt: Mapping[str, Any], key_bytes: bytes) -> str:
    return hmac.new(key_bytes, canonical_receipt_bytes(receipt), hashlib.sha256).hexdigest()


def sign_binding_receipt(
    *, task_id: str, envelope: Mapping[str, Any], producer: str,
    issued_at: float | None = None, key: str | bytes | None = None,
) -> dict[str, Any]:
    """Sign one binding receipt for ``task_id`` over a U32 dispatch envelope.

    The envelope is validated by the U32 receiver validator (malformed →
    ``ForeignEnvelopeError`` ``E-CONTRACT``, propagated unchanged); its
    ``deadline`` is bound in normalised epoch-seconds form. Neither the
    envelope nor any caller mapping is mutated.
    """
    named_task = _require_non_empty(task_id, "task_id")
    named_producer = _require_non_empty(producer, "producer")
    _env = envelope
    if isinstance(envelope, Mapping) and "signature" not in envelope:
        # Binding receipts sign the envelope's identity fields themselves;
        # an unsigned envelope is structurally validated with a placeholder
        # signature (the receiver still requires a real one to dispatch).
        _env = {**envelope, "signature": "0" * 64}
    source, operation, _payload, deadline, _envelope_signature = _validate_receive_envelope(_env)
    try:
        deadline = _deadline_epoch(deadline)
    except Exception as exc:  # noqa: BLE001 - deadline parse refusal collapses to E-INPUT
        raise BindingReceiptError(
            ErrorCode.E_INPUT,
            "binding receipt deadline must be finite epoch seconds in [0, "
            f"{_MAX_EPOCH_SECONDS:g}]",
            task_id=named_task, reason="bad-input") from exc
    if not _is_epoch_seconds(deadline):
        raise BindingReceiptError(
            ErrorCode.E_INPUT,
            "binding receipt deadline must be finite epoch seconds in [0, "
            f"{_MAX_EPOCH_SECONDS:g}]",
            task_id=named_task, reason="bad-input")
    if issued_at is None:
        issued_at = time.time()
    if not _is_epoch_seconds(issued_at):
        raise BindingReceiptError(
            ErrorCode.E_INPUT,
            "binding receipt issued_at must be finite epoch seconds in [0, "
            f"{_MAX_EPOCH_SECONDS:g}]",
            task_id=named_task, reason="bad-input")
    key_bytes = _resolve_key(key)
    body: dict[str, Any] = {
        "receipt_version": RECEIPT_VERSION,
        "task_id": named_task,
        "source": source,
        "operation": operation,
        "deadline": deadline,
        "producer": named_producer,
        "issued_at": float(issued_at),
        "key_id": hashlib.sha256(key_bytes).hexdigest()[:16],
    }
    body["sig"] = _signature(body, key_bytes)
    return body


def _is_finite_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) \
        and math.isfinite(float(value))


def _is_epoch_seconds(value: Any) -> bool:
    return _is_finite_number(value) and 0.0 <= float(value) <= _MAX_EPOCH_SECONDS


def _shape_ok(receipt: Mapping[str, Any]) -> bool:
    if receipt.get("receipt_version") != RECEIPT_VERSION:
        return False
    for name in ("task_id", "source", "operation", "producer"):
        value = receipt.get(name)
        if not isinstance(value, str) or not value.strip():
            return False
    return _is_epoch_seconds(receipt.get("deadline")) \
        and _is_epoch_seconds(receipt.get("issued_at"))


def _verify_reason(receipt: Any, key_bytes: bytes, expected_task_id: str | None) -> str:
    """Empty string when valid, else the refusal reason."""
    if not isinstance(receipt, Mapping):
        return "tampered"
    sig = receipt.get("sig")
    if not isinstance(sig, str) or not sig:
        return "missing-signature"
    if set(receipt.keys()) != RECEIPT_FIELDS or not _shape_ok(receipt):
        return "tampered"
    # Check the signature (format and value) before key_id: reporting
    # key-mismatch first would leak which key_id is configured to anyone
    # who can submit receipts, and would label a tampered receipt whose
    # key_id was forged as a mere key mismatch, obscuring tamper evidence.
    # Both failures are therefore collapsed to "tampered"; key-mismatch is
    # reported only for a validly signed receipt claiming another key_id.
    if len(sig) != _SIG_HEX_LEN or any(c not in _HEXDIGITS for c in sig):
        return "tampered"
    try:
        expected = _signature(receipt, key_bytes)
    except BindingReceiptError:
        return "unencodable"
    if not hmac.compare_digest(sig, expected):
        return "tampered"
    if receipt.get("key_id") != hashlib.sha256(key_bytes).hexdigest()[:16]:
        return "key-mismatch"
    if expected_task_id is not None and receipt["task_id"].strip() != expected_task_id:
        return "task-mismatch"
    return ""


def verify_binding_receipt(receipt: Any, *, key: str | bytes | None = None) -> bool:
    """True only when ``receipt`` is well-shaped and validly signed under the key.

    Key-configuration failures (missing/weak key) still raise fail-closed
    ``E-DEP``, mirroring U10's ``verify_finding``.
    """
    key_bytes = _resolve_key(key)
    return _verify_reason(receipt, key_bytes, None) == ""


def require_verified_binding_receipt(
    receipt: Any, *, key: str | bytes | None = None, task_id: str | None = None,
) -> dict[str, Any]:
    """Return ``receipt`` only when it verifies; else typed refusal naming task+field."""
    key_bytes = _resolve_key(key)
    reason = _verify_reason(receipt, key_bytes, task_id.strip() if task_id else None)
    if reason:
        raise _refusal(task_id.strip() if task_id else _task_id_of(receipt), reason)
    return dict(receipt)


def _notes_or_refuse(row: Any, named_task: str) -> Mapping[str, Any]:
    """Notes mapping of a store row, refusing missing/corrupt rows typed.

    Legacy is an absent receipt key in a well-formed notes mapping; a
    missing row or a row/notes shape that is not a mapping is corruption
    (or a missing task), never legacy.
    """
    if row is None:
        named = named_task or "<missing>"
        raise BindingReceiptError(
            ErrorCode.E_INPUT,
            f"binding receipt for task {named!r} field {_FIELD_DISPLAY!r}: missing-task",
            task_id=named, reason="missing-task")
    if not isinstance(row, Mapping) or "notes_json" not in row:
        raise _refusal(named_task, "corrupt-notes")
    notes = row.get("notes_json")
    if not isinstance(notes, Mapping):
        raise _refusal(named_task, "corrupt-notes")
    return notes


def _wrap_store_error(exc: Exception, named_task: str, reason: str) -> BindingReceiptError:
    code = exc.code if isinstance(exc, SwarmError) else ErrorCode.E_POLICY
    return BindingReceiptError(
        code,
        f"binding receipt for task {named_task!r} field {_FIELD_DISPLAY!r}: "
        f"{reason} (store operation failed: {exc})",
        task_id=named_task, reason=reason)


def bind_task(
    store: Any, task_id: str, envelope: Mapping[str, Any], producer: str,
    *, key: str | bytes | None = None, issued_at: float | None = None,
) -> dict[str, Any]:
    """Sign a receipt for ``task_id`` and store it additively in its notes.

    Uses the existing ``TaskStore.set_notes`` merge, so every other
    ``notes_json`` key is preserved. The task is checked to exist before
    signing/writing, store failures are wrapped as ``BindingReceiptError``,
    and the stored receipt is read back and compared before success is
    returned — a receipt is never reported bound when nothing was stored.
    """
    named_task = _require_non_empty(task_id, "task_id")
    try:
        existing = store.get(named_task)
    except BindingReceiptError:
        raise
    except Exception as exc:
        raise _wrap_store_error(exc, named_task, "missing-task") from exc
    _notes_or_refuse(existing, named_task)
    receipt = sign_binding_receipt(
        task_id=named_task, envelope=envelope, producer=producer,
        issued_at=issued_at, key=key,
    )
    try:
        store.set_notes(named_task, **{BINDING_RECEIPT_FIELD: receipt})
    except BindingReceiptError:
        raise
    except Exception as exc:
        raise _wrap_store_error(exc, named_task, "store-error") from exc
    try:
        stored_row = store.get(named_task)
    except BindingReceiptError:
        raise
    except Exception as exc:
        raise _wrap_store_error(exc, named_task, "store-error") from exc
    stored = _notes_or_refuse(stored_row, named_task).get(BINDING_RECEIPT_FIELD)
    if stored != receipt:
        raise _refusal(named_task, "read-back-mismatch")
    return receipt


def read_binding_receipt(
    store: Any, task_id: str, *, key: str | bytes | None = None, require: bool = False,
) -> dict[str, Any] | None:
    """Verify and return the stored receipt for ``task_id`` (the receipt read path).

    Legacy tasks without a receipt return ``None`` (still readable), or raise
    ``missing-receipt`` under ``require=True``. A present-but-invalid receipt,
    a missing task row, or corrupt (non-mapping) notes always refuse typed,
    naming the task and field — never a silent legacy ``None``.
    """
    named_task = task_id.strip() if isinstance(task_id, str) else ""
    row = store.get(task_id)
    notes = _notes_or_refuse(row, named_task)
    if BINDING_RECEIPT_FIELD not in notes:
        if require:
            raise _refusal(named_task, "missing-receipt")
        return None
    receipt = notes.get(BINDING_RECEIPT_FIELD)
    if receipt is None:
        raise _refusal(named_task, "corrupt-notes")
    return require_verified_binding_receipt(receipt, key=key, task_id=named_task or None)
