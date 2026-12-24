"""Append-only HITL ledger store: hash-chained JSONL records + typed client facade (U34).

The file ledger in :mod:`swarm.hitl_ledger` stays the human/machine view; this store is the
append-only record of record. Records are never mutated or deleted — the only write is an
append under an exclusive ``flock`` (the ``swarm.join_ledger`` pattern), guarded by a thread
lock. Each record carries ``seq`` + ``prev_hash`` chaining to the previous record's ``hash``
(HMAC-SHA256 of the canonical record without ``hash``, keyed by the store signing key;
genesis prev is 64 zeroes), so a file writer without the key cannot rewrite history and pass
verification. Every append also rewrites a MACed sidecar head anchor (``<file>.head``:
seq + head hash + HMAC over them, replaced atomically under the same lock); truncating the
tail and rewriting the anchor without the key fails verification on read with
``E-CONTRACT``, as does an unterminated final line. (An attacker who holds the signing key
can forge both chain and anchor — that key is the trust root and must stay secret; no
external monotonic anchor is consulted.) The store fails closed (``E-DEP``) when no signing
key of at least 16 bytes — or a known weak/public value — is configured; there is no
unkeyed mode.

Answers additionally require a *known* item (an item record must already exist, so an
answer-only/empty store cannot pre-approve a future item) and an approver from the
configured allowlist (constructor ``authorized_approvers`` or ``SWARM_HITL_APPROVERS``)
who proves identity with a credential: ``approver_proof`` must equal
``approval_token(signing_key, approver)`` (an HMAC only a holder of the signing key — or
of a token issued by one — can produce). Knowing an allowlisted name alone never
authorizes a write, and every record carries a content-bound ``attestation`` recomputed
from that credential on read, so API-forged and file-forged records fail verification.

Exactly-one semantics: :meth:`HitlLedgerStore.record_answer` checks the approver allowlist
(``E-POLICY``) and the reserved ``migrate:`` key prefix *before* any idempotent-replay or
already-decided return, so an unauthorized caller cannot probe a recorded decision. It then
returns the already-recorded winner — and writes nothing — when the idempotency key was seen
before or an answer record exists for the item. A latest ANSWERED snapshot (no answer record)
is a migration decision: a differing ``answer`` is an ``E-POLICY`` conflict, not a silent
return. Concurrent retries therefore converge on a single appended record and a single
decision. ``ledger_view``/``get_answer`` share the answer-winner rule, so they cannot disagree.

Read-time validation mirrors the write-time invariants: answer records must name an item
already seen in the chain, an allowlisted approver, a non-empty answer, and a non-``migrate:``
key (exactly one answer per item); item/gates records must carry the content-derived
``migrate:`` key for their exact payload; item snapshots must be fully typed (see
``_validate_record``). A MAC-valid record that violates these is ``E-CONTRACT`` corruption.

Migration is authenticated like answering: ``migrate_ledger``/``migrate_from_json`` require a
``migrator`` (alias ``approver``) in the same allowlist plus a valid migrator proof
(``migrator_proof`` argument, else the constructor-bound ``migrator_proof``), else
``E-POLICY`` and no append. Item/gates records persist that ``migrator`` identity and its
attestation, and a migrated ANSWERED snapshot reports it as the decision approver.

Migration keys are content-derived (``migrate:item:<id>:<digest>``,
``migrate:phase_blockers:<digest>``): re-migrating identical content is a no-op, while
different content appends a superseding snapshot that the fold (latest snapshot wins) and
the gate map (latest gates record wins) honour — a crafted first migration can be repaired
by the legitimate migration instead of permanently suppressing it.

Substrate transport (DECISION-D10) is deliberately only the :class:`SubstrateHitlTransport`
protocol plus :class:`DeferredSubstrateTransport`, which raises ``E-DEP`` and writes nothing.
No live external calls are made from this module.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeGuard

try:  # POSIX flock probe, as in swarm.telemetry: None is the non-POSIX fallback.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from .errors import ErrorCode, SwarmError
from .hitl_ledger import HitlItem, HitlLedger, HitlOption, _as_dict, load_ledger, open_blocking_ids

__all__ = [
    "AnswerRequest",
    "answer_approval_token",
    "approval_token",
    "ledger_content_digest",
    "migrate_approval_token",
    "migrator_token",
    "DeferredSubstrateTransport",
    "HitlDecision",
    "HitlLedgerClient",
    "HitlLedgerStore",
    "HitlRecord",
    "HitlStoreCorruptError",
    "HitlStoreDeferredError",
    "HitlStoreError",
    "ParityReport",
    "SubstrateHitlTransport",
    "parity_report",
]

_GENESIS = "0" * 64
_APPROVER_PURPOSE = "hitl-approval-token"
_MIGRATOR_PURPOSE = "hitl-migrate-token"
_ANSWER_PURPOSE = "hitl-answer-token"
_ITEM_KEYS = frozenset(_as_dict(HitlItem("", "", "", "", "", [], "", False)).keys())
_COMMON_KEYS = frozenset({"seq", "prev_hash", "hash", "kind", "idempotency_key"})
_STATUSES = frozenset({"OPEN", "ANSWERED"})
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
    # Formerly shipped public test keys: never deployment signing keys.
    b"test-signing-key-0123456789abcdef",
    b"runtime-signing-key-9f27c1a8b4d64e01",
})
_WEAK_KEY_PREFIXES = (b"test-signing-key", b"dev-insecure-key", b"runtime-signing-key")
_HEXDIGITS = frozenset("0123456789abcdefABCDEF")


def _is_hex_digest(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEXDIGITS for c in value)


class HitlStoreError(SwarmError):
    """Base for typed HITL-store errors (always carries a swarm taxonomy code)."""


class HitlStoreCorruptError(HitlStoreError):
    """The JSONL chain is broken: bad JSON, seq/hash mismatch, duplicate key, unterminated final line."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_CONTRACT, message)


class HitlStoreDeferredError(HitlStoreError):
    """The Substrate transport is deferred (DECISION-D10); no live call was attempted."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


def _input(message: str) -> HitlStoreError:
    return HitlStoreError(ErrorCode.E_INPUT, message)


def _require_encodable(value: str, name: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _input(f"{name} contains characters that cannot be encoded as UTF-8") from exc


@dataclass(frozen=True)
class HitlRecord:
    """One verified append-only record, in chain order."""

    seq: int
    prev_hash: str
    hash: str
    kind: str
    idempotency_key: str
    item_id: str | None = None
    item: dict[str, Any] | None = None
    phase_blockers: dict[str, list[str]] | None = None
    answer: str | None = None
    approver: str | None = None


@dataclass(frozen=True)
class HitlDecision:
    """The winning decision for an item; ``already_recorded`` marks a deduped retry."""

    item_id: str
    answer: str
    approver: str
    idempotency_key: str
    seq: int
    prev_hash: str
    hash: str
    already_recorded: bool = False


@dataclass(frozen=True)
class AnswerRequest:
    """Typed input to a HITL answer recording (local store or Substrate transport)."""

    item_id: str
    answer: str
    approver: str
    idempotency_key: str
    approver_proof: str | None = None


@dataclass(frozen=True)
class ParityReport:
    """Gate-view parity between a file ledger and the store's folded view."""

    equal: bool
    differing_phases: tuple[str, ...]
    items_equal: bool


def _canonical(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _record_hash(payload: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()


def _normalize_key(signing_key: str | bytes) -> bytes:
    if isinstance(signing_key, str):
        try:
            key = signing_key.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("signing key cannot be encoded as UTF-8") from exc
    else:
        key = signing_key
    return key.strip()  # strip-only (F-59): matches legacy external minters; store dual-verifies lowered


def approval_token(signing_key: str | bytes, approver: str, *, purpose: str = _APPROVER_PURPOSE,
                   item_id: str | None = None, answer: str | None = None,
                   idempotency_key: str | None = None, payload_digest: str | None = None,
                   store: str | None = None, payload: dict[str, Any] | None = None,
                   expires_at: Any = None) -> str:
    """Bound credential an authorized approver presents with each write.

    Derived by HMAC from the store signing key, so only a holder of that key (or of a
    token issued by one) can produce it; knowing the approver's name is not enough.
    The unbound (approver + purpose only) form is restored as legacy minting
    input (F-99, e.g. for the graph-finding guard transform): it mints the bare
    token again instead of raising ``ValueError``; store verification still
    requires a bound proof (item/answer/idempotency, payload digest and/or
    store), so a bare token never authorizes a store write. Reserved payload
    keys (approver/purpose/store/payload_digest/expires_at) are likewise
    accepted as legacy minting input instead of raising; explicit keyword
    arguments win over payload values, so no binding is silently dropped.
    ``expires_at`` is bound into the token body when given; the store never
    mints an expiry into its expected proofs, so expired tokens fail closed.
    """
    key = _normalize_key(signing_key)
    body: dict[str, Any] = {"approver": approver.strip(), "purpose": purpose}
    if payload is not None:
        if not isinstance(payload, dict):
            raise ValueError("payload must be a mapping")
        for k, v in payload.items():
            if not isinstance(k, str):  # check type before any comparison (F-60)
                raise ValueError("payload keys must be strings")
            # F-99: reserved keys are accepted (legacy minters); explicit
            # kwargs applied below win, so binding is never silently dropped.
            body[k] = v.strip() if isinstance(v, str) else v
        body["approver"] = approver.strip()
        body["purpose"] = purpose
        try:
            _canonical(body)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"payload is not JSON-serializable: {exc}") from exc
    if item_id is not None:
        body["item_id"] = item_id.strip()
    if answer is not None:
        body["answer"] = answer.strip()
    if idempotency_key is not None:
        body["idempotency_key"] = idempotency_key.strip()
    if payload_digest is not None:
        body["payload_digest"] = payload_digest.strip()
    if isinstance(body.get("store"), str):
        body["store"] = body["store"].strip()
    if store is not None:
        body["store"] = store.strip()
    if isinstance(body.get("payload_digest"), str):
        body["payload_digest"] = body["payload_digest"].strip()
    if expires_at is not None:
        body["expires_at"] = expires_at
    try:
        _canonical(body)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"payload is not JSON-serializable: {exc}") from exc
    return _record_hash(body, key)


def answer_approval_token(signing_key: str | bytes, approver: str, *, item_id: str,
                          answer: str, idempotency_key: str, store: str | None = None) -> str:
    """Single-use approval proof bound to one item/answer/idempotency key (and store)."""
    payload: dict[str, Any] = {"kind": "answer", "item_id": item_id, "answer": answer,
                               "idempotency_key": idempotency_key}
    return approval_token(signing_key, approver, purpose=_ANSWER_PURPOSE, payload=payload, store=store)


def migrator_token(signing_key: str | bytes, migrator: str, *, payload: Any = None,
                   ledger_digest: str | None = None, store: str | None = None) -> str:
    """Migration proof bound to a ledger digest (and optionally a store identity).

    ``payload`` may be a digest string or a mapping carrying
    ``ledger_digest``/``store`` (extra keys are bound into the token).
    """
    key = _normalize_key(signing_key)
    body: dict[str, Any] = {"approver": migrator.strip(), "purpose": _MIGRATOR_PURPOSE}
    digest: Any = ledger_digest
    st: Any = store
    if isinstance(payload, str):
        digest = payload
    elif isinstance(payload, dict):
        digest = payload.get("ledger_digest", digest)
        st = payload.get("store", st)
        for k, v in payload.items():
            if not isinstance(k, str):  # type-check before any eq/membership comparison (F-60)
                raise ValueError("payload keys must be strings")
            if k == "expires_at":
                raise ValueError("expires_at is not a verified binding; refusing false binding")
            if k in ("approver", "purpose"):
                raise ValueError(f"payload key {k!r} is reserved; pass it as an explicit keyword argument")
            if k not in ("ledger_digest", "store"):
                body[k] = v.strip() if isinstance(v, str) else v
    elif payload is not None:
        raise ValueError("migrator_token payload must be a digest string or a mapping")
    if not digest:
        raise ValueError("migrator_token requires a ledger binding")
    body["payload_digest"] = digest.strip() if isinstance(digest, str) else digest
    if st is not None:
        body["store"] = st.strip() if isinstance(st, str) else st
    try:
        _canonical(body)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"payload is not JSON-serializable: {exc}") from exc
    return _record_hash(body, key)


def migrate_approval_token(signing_key: str | bytes, migrator: str, *, ledger_digest: str,
                           store: str | None = None) -> str:
    """Single-purpose migration proof bound to one exact ledger's content digest."""
    return migrator_token(signing_key, migrator, ledger_digest=ledger_digest, store=store)


def ledger_content_digest(ledger: HitlLedger) -> str:
    """Digest of the exact snapshots + gate map a migration proof binds to."""
    snapshot = {"items": [_as_dict(item) for item in ledger.items],
                "phase_blockers": {p: list(v) for p, v in ledger.phase_blockers.items()}}
    return _content_digest(snapshot)


def _ledger_content_digest(ledger: HitlLedger) -> str:
    return ledger_content_digest(ledger)


def _attestation(key: bytes, actor: str, payload: dict[str, Any]) -> str:
    token = _record_hash({"approver": actor, "purpose": "hitl-approval-token"}, key)
    return hmac.new(token.encode("utf-8"), _canonical(payload), hashlib.sha256).hexdigest()


def _proof_matches_any(provided: str | None, expecteds: Any) -> bool:
    return any(_proof_matches(provided, e) for e in expecteds if e)


def _proof_matches(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    try:
        return hmac.compare_digest(provided.strip().encode("utf-8"), expected.encode("utf-8"))
    except (TypeError, AttributeError, UnicodeEncodeError):
        return False


def _check_attestation(
    obj: dict[str, Any], at: str, signing_key: bytes | None, actor: str, payload: dict[str, Any],
) -> None:
    if signing_key is None:
        return
    att = obj.get("attestation")
    if not _is_hex_digest(att) or not hmac.compare_digest(att, _attestation(signing_key, actor, payload)):
        raise HitlStoreCorruptError(f"{at}: attestation mismatch (record not credential-bound)")


def _content_digest(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()[:16]


def _parse(
    data: bytes, where: str, key: bytes,
    authorized_approvers: frozenset[str] | None = None,
) -> list[HitlRecord]:
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise HitlStoreCorruptError(f"{where}: final line is not newline-terminated (truncated append?)")
    records: list[HitlRecord] = []
    seen_keys: set[str] = set()
    known_items: set[str] = set()
    answered_items: set[str] = set()
    prev_hash = _GENESIS
    for lineno, raw in enumerate(data.split(b"\n")[:-1], start=1):
        at = f"{where}:{lineno}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{at}: not valid UTF-8 JSON ({exc})") from exc
        if not isinstance(obj, dict):
            raise HitlStoreCorruptError(f"{at}: record must be a JSON object")
        payload = {k: v for k, v in obj.items() if k != "hash"}
        try:
            expected_hash = _record_hash(payload, key)
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(
                f"{at}: record contains characters that cannot be encoded as UTF-8") from exc
        if not _is_hex_digest(obj.get("hash")) or not hmac.compare_digest(obj["hash"], expected_hash):
            raise HitlStoreCorruptError(f"{at}: hash mismatch (record was tampered with)")
        try:
            record = _validate_record(obj, at, authorized_approvers, key)
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(
                f"{at}: record contains characters that cannot be encoded as UTF-8") from exc
        # Read-time write invariants (F3/F7/F10): a MAC-valid record must still obey policy.
        if record.kind == "item":
            known_items.add(record.item_id or "")
        elif record.kind == "gates" and record.phase_blockers is not None:
            unknown = sorted({x for v in record.phase_blockers.values() for x in v
                              if not isinstance(x, str) or not x.strip() or x not in known_items})
            if unknown:
                raise HitlStoreCorruptError(f"{at}: gates reference unknown item(s) {unknown!r}")
        elif record.kind == "answer":
            if record.item_id not in known_items:
                raise HitlStoreCorruptError(f"{at}: answer for unknown item {record.item_id!r}")
            if record.item_id in answered_items:
                raise HitlStoreCorruptError(f"{at}: second answer record for item {record.item_id!r}")
            answered_items.add(record.item_id or "")
        if record.seq != len(records) + 1:
            raise HitlStoreCorruptError(f"{at}: seq {record.seq} breaks the chain (expected {len(records) + 1})")
        if record.prev_hash != prev_hash:
            raise HitlStoreCorruptError(f"{at}: prev_hash does not chain to the previous record")
        if record.idempotency_key in seen_keys:
            raise HitlStoreCorruptError(f"{at}: duplicate idempotency key {record.idempotency_key!r}")
        seen_keys.add(record.idempotency_key)
        prev_hash = record.hash
        records.append(record)
    return records


def _validate_record(
    obj: dict[str, Any], at: str, authorized_approvers: frozenset[str] | None = None,
    signing_key: bytes | None = None,
) -> HitlRecord:
    kind = obj.get("kind")
    extra = {
        "item": {"item_id", "item", "migrator", "attestation"},
        "gates": {"phase_blockers", "migrator", "attestation"},
        "answer": {"item_id", "answer", "approver", "attestation"},
    }.get(kind) if isinstance(kind, str) else None
    if extra is None:
        raise HitlStoreCorruptError(f"{at}: unknown record kind {kind!r}")
    if set(obj) != set(_COMMON_KEYS) | extra:
        raise HitlStoreCorruptError(f"{at}: {kind} record has wrong fields {sorted(obj)}")
    seq = obj["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise HitlStoreCorruptError(f"{at}: seq must be a positive int")
    for name in ("prev_hash", "hash"):
        if not _is_hex_digest(obj[name]):
            raise HitlStoreCorruptError(f"{at}: {name} must be a 64-char hex digest")
    if not isinstance(obj["idempotency_key"], str) or not obj["idempotency_key"]:
        raise HitlStoreCorruptError(f"{at}: idempotency_key must be a non-empty string")
    if obj["idempotency_key"] != obj["idempotency_key"].strip():
        raise HitlStoreCorruptError(f"{at}: idempotency_key must be a stripped string")
    base: dict[str, Any] = {
        "seq": seq,
        "prev_hash": obj["prev_hash"],
        "hash": obj["hash"],
        "kind": kind,
        "idempotency_key": obj["idempotency_key"],
    }
    if kind == "item":
        item = obj["item"]
        if not isinstance(item, dict) or set(item) != set(_ITEM_KEYS):
            raise HitlStoreCorruptError(f"{at}: item snapshot has wrong fields")
        if not isinstance(obj["item_id"], str) or not obj["item_id"] or obj["item_id"] != item.get("id"):
            raise HitlStoreCorruptError(f"{at}: item_id does not match the item snapshot id")
        for name in ("id", "phase", "header", "question", "why", "default", "status"):
            if not isinstance(item[name], str):
                raise HitlStoreCorruptError(f"{at}: item.{name} must be a string")
        if item["status"] not in _STATUSES:
            raise HitlStoreCorruptError(f"{at}: item.status must be one of {sorted(_STATUSES)}")
        if type(item["blocking"]) is not bool:
            raise HitlStoreCorruptError(f"{at}: item.blocking must be a bool")
        if not isinstance(item["options"], list) or not all(
            isinstance(o, dict) and set(o) == {"label", "description"}
            and isinstance(o["label"], str) and isinstance(o["description"], str)
            for o in item["options"]
        ):
            raise HitlStoreCorruptError(f"{at}: item.options must be [{{label, description}}] string pairs")
        if item["answer"] is not None and not isinstance(item["answer"], str):
            raise HitlStoreCorruptError(f"{at}: item.answer must be a string or null")
        if item["status"] == "ANSWERED" and not (isinstance(item["answer"], str) and item["answer"].strip()):
            raise HitlStoreCorruptError(f"{at}: ANSWERED item must carry a non-empty answer")
        expected_key = f"migrate:item:{item['id']}:{_content_digest(item)}"
        if obj["idempotency_key"] != expected_key:
            raise HitlStoreCorruptError(f"{at}: item record key must be its content-derived {expected_key!r}")
        migrator = obj["migrator"]
        if not isinstance(migrator, str) or not migrator.strip() or migrator != migrator.strip():
            raise HitlStoreCorruptError(f"{at}: migrator must be a non-empty stripped string")
        if authorized_approvers is not None and migrator not in authorized_approvers:
            raise HitlStoreCorruptError(f"{at}: migrator {migrator!r} is not authorized")
        _check_attestation(obj, at, signing_key, migrator, {
            "kind": "item", "idempotency_key": obj["idempotency_key"],
            "item_id": obj["item_id"], "item": item, "migrator": migrator,
        })
        return HitlRecord(**base, item_id=obj["item_id"], item=item, approver=migrator)
    if kind == "gates":
        gates = obj["phase_blockers"]
        if not isinstance(gates, dict) or not all(
            isinstance(k, str) and k and isinstance(v, list)
            and all(isinstance(x, str) and x.strip() and x == x.strip() for x in v)
            for k, v in gates.items()
        ):
            raise HitlStoreCorruptError(f"{at}: phase_blockers must map phase -> list of item ids")
        normalized = {k: list(v) for k, v in gates.items()}
        expected_key = f"migrate:phase_blockers:{_content_digest(normalized)}"
        if obj["idempotency_key"] != expected_key:
            raise HitlStoreCorruptError(f"{at}: gates record key must be its content-derived {expected_key!r}")
        migrator = obj["migrator"]
        if not isinstance(migrator, str) or not migrator.strip() or migrator != migrator.strip():
            raise HitlStoreCorruptError(f"{at}: migrator must be a non-empty stripped string")
        if authorized_approvers is not None and migrator not in authorized_approvers:
            raise HitlStoreCorruptError(f"{at}: migrator {migrator!r} is not authorized")
        _check_attestation(obj, at, signing_key, migrator, {
            "kind": "gates", "idempotency_key": obj["idempotency_key"],
            "phase_blockers": normalized, "migrator": migrator,
        })
        return HitlRecord(**base, phase_blockers=normalized, approver=migrator)
    for name in ("item_id", "answer", "approver"):
        value = obj[name]
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise HitlStoreCorruptError(f"{at}: {name} must be a non-empty stripped string")
    if obj["idempotency_key"].strip().lower().startswith("migrate:"):
        raise HitlStoreCorruptError(f"{at}: answer record must not use a reserved migrate: key")
    if authorized_approvers is not None and obj["approver"] not in authorized_approvers:
        raise HitlStoreCorruptError(f"{at}: approver {obj['approver']!r} is not authorized")
    _check_attestation(obj, at, signing_key, obj["approver"], {
        "kind": "answer", "idempotency_key": obj["idempotency_key"],
        "item_id": obj["item_id"], "answer": obj["answer"], "approver": obj["approver"],
    })
    return HitlRecord(
        **base, item_id=obj["item_id"], answer=obj["answer"], approver=obj["approver"],
    )


def _decision_from_record(record: HitlRecord, *, already: bool) -> HitlDecision:
    if record.kind == "answer":
        assert record.item_id is not None and record.answer is not None and record.approver is not None
        return HitlDecision(
            record.item_id, record.answer, record.approver, record.idempotency_key,
            record.seq, record.prev_hash, record.hash, already,
        )
    # Migrated ANSWERED snapshot: the item record itself is the recorded winner.
    assert record.item is not None and record.item_id is not None
    return HitlDecision(
        record.item_id, str(record.item.get("answer") or ""), record.approver or "migration",
        record.idempotency_key, record.seq, record.prev_hash, record.hash, already,
    )


class HitlLedgerStore:
    """Append-only JSONL store for HITL items, gates and answers. Append is the only write."""

    def __init__(
        self, path: str | Path, *, signing_key: str | bytes | None = None,
        authorized_approvers: Iterable[str] | None = None,
        migrator: str | None = None,
        migrator_proof: str | None = None,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        if isinstance(signing_key, str):
            try:
                self._explicit_key: bytes | None = signing_key.encode("utf-8")
            except UnicodeEncodeError:
                self._explicit_key = b""  # unencodable key fails closed as E-DEP in _key()
        else:
            self._explicit_key = signing_key
        self._explicit_approvers = (
            frozenset(a.strip() for a in authorized_approvers if a.strip())
            if authorized_approvers is not None else None
        )
        self._explicit_migrator = migrator.strip() if migrator is not None else None
        self._explicit_migrator_proof = migrator_proof.strip() if migrator_proof is not None else None
        self._local = threading.local()

    @property
    def _anchor_path(self) -> Path:
        return self.path.with_name(self.path.name + ".head")

    @property
    def _genesis_path(self) -> Path:
        return self.path.with_name(self.path.name + ".genesis")

    @property
    def _pending_path(self) -> Path:
        return self.path.with_name(self.path.name + ".pending")

    @property
    def _external_anchor_path(self) -> Path:
        return self.path.with_name("." + self.path.name + ".external")

    @property
    def _init_path(self) -> Path:
        return self.path.with_name(self.path.name + ".init")

    @property
    def _generation_path(self) -> Path:
        return self.path.with_name(self.path.name + ".gen")

    def _store_identity(self) -> str:
        return str(self.path.resolve())

    def _parent_identity(self) -> tuple[int, int]:
        try:
            st = self.path.parent.stat()
            return st.st_dev, st.st_ino
        except OSError:
            return (0, 0)

    def _generation_mac(self, generation: str) -> str:
        # Not store-path bound (F-72/F-25): relocation must not brick a store.
        return _record_hash({"purpose": "hitl-generation",
                             "generation": generation}, self._key())

    def _generation_id(self) -> str:
        try:
            obj = json.loads(self._generation_path.read_text(encoding="utf-8"))
            val = obj.get("generation") if isinstance(obj, dict) else None
            mac = obj.get("mac") if isinstance(obj, dict) else None
            if not isinstance(val, str) or not val or not _is_hex_digest(mac):
                return ""
            return val if hmac.compare_digest(mac, self._generation_mac(val)) else ""
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return ""

    def _genesis_mac(self) -> str:
        # Current (modern) genesis purpose form. Domain-separated from the
        # seq-0 head anchor MAC so .genesis cannot be copied into .head to
        # make a truncated-to-empty chain verify as fresh. Not store-path
        # bound: relocation must not brick a valid store (F-25/F-72).
        # Minted whenever current code writes .genesis, so its presence
        # distinguishes a migrated modern store from a genuine predecessor
        # store (which carries only the predecessor purpose form below).
        return _record_hash({"purpose": "hitl-genesis",
                             "seq": 0, "head": _GENESIS}, self._key())

    def _predecessor_genesis_mac(self) -> str:
        # Unchanged purpose form predecessor code minted for .genesis
        # (F-70): a genuine predecessor store has this MAC plus a legacy
        # {seq,head} head MAC and no .init/.external/.gen.
        return _record_hash({"purpose": "genesis",
                             "seq": 0, "head": _GENESIS}, self._key())

    def _head_mac(self, seq: int, head: str) -> str:
        # Not store-path bound (F-72/F-24/F-25): moving/renaming a valid
        # store directory must not brick it. Purpose separation from the
        # genesis/init MACs is retained.
        return _record_hash({"purpose": "hitl-head",
                             "seq": seq, "head": head}, self._key())

    def _legacy_head_mac(self, seq: int, head: str) -> str:
        # Pre-purpose head MAC (F-46): accepted only on the legacy
        # backfill path (no .init/.external/.gen), then rewritten current.
        # Keyed with the legacy strip-only key (F-71): predecessor stores
        # minted these MACs before key resolution lowercased the secret.
        return _record_hash({"seq": seq, "head": head},
                            self._legacy_strip_key() or self._key())

    def _init_mac(self, seq: int, head: str, gen: str | None = None) -> str:
        # Bound to the incarnation generation (F-48): .init is the monotonic
        # record of the current generation, so a restored .gen/.external
        # pair from an earlier incarnation does not match the surviving
        # .init and fails closed. Not store-path bound (F-72/F-25).
        return _record_hash({"purpose": "hitl-init",
                             "seq": seq, "head": head,
                             "gen": self._generation_id() if gen is None else gen}, self._key())

    def _external_mac(self, payload: dict[str, Any]) -> str:
        return _record_hash({"purpose": "hitl-external-anchor", **payload}, self._key())

    def _external_payload(self, seq: int, head: str) -> dict[str, Any]:
        # Bind the current generation (F-37): restoring a captured older
        # .gen makes the live external anchor fail validation instead of
        # re-legitimising captured pending markers. No path/parent binding
        # (F-24/F-25), so relocation does not brick a store.
        return {"seq": seq, "head": head, "gen": self._generation_id()}

    def _read_external_anchor_locked(self) -> dict[str, Any] | None:
        if not self._external_anchor_path.is_file():
            return None
        try:
            obj = json.loads(self._external_anchor_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _write_external_anchor_locked(self, seq: int, head: str) -> None:
        payload = self._external_payload(seq, head)
        payload["mac"] = self._external_mac(payload)
        self._atomic_write_json_locked(self._external_anchor_path, payload)

    def _external_valid(self, seq: int, head: str) -> bool:
        obj = self._read_external_anchor_locked()
        if not isinstance(obj, dict) or set(obj) != {"seq", "head", "gen", "mac"}:
            return False
        payload = {k: obj[k] for k in ("seq", "head", "gen")}
        mac = obj.get("mac")
        return payload == self._external_payload(seq, head) and _is_hex_digest(mac) \
            and hmac.compare_digest(mac, self._external_mac(payload))

    def _check_init_locked(self) -> bool:
        if not self._init_path.is_file():
            return False
        try:
            obj = json.loads(self._init_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        mac = obj.get("mac") if isinstance(obj, dict) else None
        return (isinstance(obj, dict) and set(obj) == {"seq", "head", "gen", "mac"}
                and obj.get("seq") == 0 and obj.get("head") == _GENESIS
                and obj.get("gen") == self._generation_id()
                and _is_hex_digest(mac)
                and hmac.compare_digest(mac, self._init_mac(0, _GENESIS, obj.get("gen") or "")))

    def _write_init_locked(self) -> None:
        if self._init_path.is_file():
            try:
                obj = json.loads(self._init_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                obj = None
            mac = obj.get("mac") if isinstance(obj, dict) else None
            if (isinstance(obj, dict) and set(obj) == {"seq", "head", "gen", "mac"}
                    and obj.get("seq") == 0 and obj.get("head") == _GENESIS
                    and isinstance(obj.get("gen"), str) and _is_hex_digest(mac)
                    and hmac.compare_digest(mac, self._init_mac(0, _GENESIS, obj["gen"]))):
                return  # self-valid init (current or prior generation): never rewrite
                # a prior-generation init to legitimise a restored .gen (F-48);
                # legacy/invalid shapes fall through and are upgraded/repaired.
        _gen = self._generation_id()
        self._atomic_write_json_locked(self._init_path,
                                       {"seq": 0, "head": _GENESIS, "gen": _gen,
                                        "mac": self._init_mac(0, _GENESIS, _gen)})

    def _write_generation_locked(self) -> None:
        if self._generation_id():
            return  # MAC-valid generation present; repair plaintext/forged (F-22/F-28)
        _gen = secrets.token_hex(16)
        self._atomic_write_json_locked(self._generation_path,
                                       {"generation": _gen, "mac": self._generation_mac(_gen)})

    def _self_valid_init_gen(self) -> str | None:
        try:
            obj = json.loads(self._init_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        mac = obj.get("mac") if isinstance(obj, dict) else None
        gen = obj.get("gen") if isinstance(obj, dict) else None
        if (isinstance(obj, dict) and set(obj) == {"seq", "head", "gen", "mac"}
                and obj.get("seq") == 0 and obj.get("head") == _GENESIS
                and isinstance(gen, str) and gen and _is_hex_digest(mac)
                and hmac.compare_digest(mac, self._init_mac(0, _GENESIS, gen))):
            return gen
        return None

    def _external_gen(self) -> str | None:
        obj = self._read_external_anchor_locked()
        if not isinstance(obj, dict) or set(obj) != {"seq", "head", "gen", "mac"}:
            return None
        gen = obj.get("gen")
        mac = obj.get("mac")
        if not isinstance(gen, str) or not gen or not _is_hex_digest(mac):
            return None
        payload = {k: obj[k] for k in ("seq", "head", "gen")}
        return gen if hmac.compare_digest(mac, self._external_mac(payload)) else None

    def _repair_generation_locked(self) -> None:
        # Repair .gen from a surviving MAC-valid pin (F-56/F-58): self-valid
        # .init wins, else a MAC-valid .external; mint only when nothing pins it.
        for _pinned in (self._self_valid_init_gen(), self._external_gen()):
            if _pinned and _pinned != self._generation_id():
                self._atomic_write_json_locked(self._generation_path,
                    {"generation": _pinned, "mac": self._generation_mac(_pinned)})
                return
            if _pinned:
                return
        self._write_generation_locked()

    def _genesis_is_current_locked(self) -> bool:
        try:
            obj = json.loads(self._genesis_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        mac = obj.get("mac") if isinstance(obj, dict) else None
        return bool(_is_hex_digest(mac) and hmac.compare_digest(mac, self._genesis_mac()))

    def _is_predecessor_genesis_locked(self) -> bool:
        # Genuine predecessor .genesis carries the predecessor purpose MAC
        # (F-70); current code rewrites it to the modern form on backfill,
        # so a modern genesis can never be downgraded to legacy (F-57/F-69).
        try:
            obj = json.loads(self._genesis_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        mac = obj.get("mac") if isinstance(obj, dict) else None
        return bool(_is_hex_digest(mac) and hmac.compare_digest(mac, self._predecessor_genesis_mac()))

    def _legacy_strip_key(self) -> bytes | None:
        raw = self._explicit_key
        if raw is None:
            raw = (os.environ.get("SWARM_HITL_LEDGER_KEY") or "").encode("utf-8")
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        return raw.strip() or None

    def _key(self) -> bytes:
        pinned = getattr(getattr(self, "_local", None), "key", None)
        return pinned if pinned is not None else self._resolve_key_uncached()

    @contextmanager
    def _pinned_signing_key(self) -> Iterator[None]:
        """Pin one resolved signing key for a whole operation (no mid-call rotation)."""
        local = getattr(self, "_local", None)
        if local is None or getattr(local, "key", None) is not None:
            yield
            return
        try:
            local.key = self._resolve_key_uncached()
        except Exception:
            yield  # unpinned: the operation raises its own typed key error at _key()
            return
        try:
            yield
        finally:
            local.key = None

    def _resolve_key_uncached(self) -> bytes:
        raw = self._explicit_key
        if raw is None:
            # Dedicated ledger env only: the generic SWARM_SIGNING_KEY is
            # never borrowed (no cross-purpose key reuse, fail closed).
            env = os.environ.get("SWARM_HITL_LEDGER_KEY") or ""
            try:
                raw = env.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise HitlStoreError(ErrorCode.E_DEP, "fail-closed: HITL ledger signing key cannot "
                    "be encoded as UTF-8 (pass signing_key or set "
                    "SWARM_HITL_LEDGER_KEY to a strong secret)") from exc
        stripped = raw.strip()
        lowered = stripped.lower()
        if (not stripped or len(stripped) < _MIN_KEY_LEN or lowered in _WEAK_KEYS
                or any(lowered.startswith(p) for p in _WEAK_KEY_PREFIXES)):
            raise HitlStoreError(ErrorCode.E_DEP, "fail-closed: HITL ledger signing key missing, too "
                f"short (<{_MIN_KEY_LEN} bytes), or a known weak/public value "
                "(pass signing_key or set SWARM_HITL_LEDGER_KEY to a strong secret)")
        return stripped  # strip-only (F-71): predecessor record/anchor MACs were minted with the stripped (not lowered) key, so mixed-case keys still verify

    def _authorized_approvers(self) -> frozenset[str]:
        if self._explicit_approvers is not None:
            return self._explicit_approvers
        return frozenset(a.strip() for a in os.environ.get("SWARM_HITL_APPROVERS", "").split(",") if a.strip())

    def _check_genesis_marker_locked(self) -> bool:
        genesis = self._genesis_path
        if not genesis.is_file():
            return False
        try:
            obj = json.loads(genesis.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{genesis}: unreadable genesis marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        expected_mac = self._genesis_mac()
        if (
            not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
            or type(obj.get("seq")) is not int or obj.get("seq") != 0
            or obj.get("head") != _GENESIS
            or not _is_hex_digest(mac) or not (hmac.compare_digest(mac, expected_mac)
                or hmac.compare_digest(mac, self._predecessor_genesis_mac())
                or hmac.compare_digest(mac, self._legacy_head_mac(0, _GENESIS)))
        ):
            raise HitlStoreCorruptError(f"{genesis}: invalid genesis marker (tampered?)")
        return True

    def _check_anchor_locked(self, records: list[HitlRecord]) -> None:
        genesis_present = self._check_genesis_marker_locked()
        anchor = self._anchor_path
        if records and not genesis_present:
            # F-69: no genesis-missing legacy backfill. Absence of every
            # sidecar plus a legacy head MAC is indistinguishable from a
            # migrated modern store whose sidecars were deleted and whose
            # chain was truncated to a captured legacy point, so it fails
            # closed. Genuine predecessor stores carry a predecessor-form
            # .genesis, but restoring that captured file plus a legacy .head
            # is equally indistinguishable (F-81), so the genesis-present
            # legacy branch below fails closed too.
            raise HitlStoreCorruptError(f"{self.path}: genesis marker missing for a non-empty "
                "chain (deleted genesis sidecar; truncation/rollback?)")
        if records:
            if not anchor.is_file():
                raise HitlStoreCorruptError(f"{self.path}: head anchor missing (truncation or rewrite?)")
            try:
                obj = json.loads(anchor.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HitlStoreCorruptError(f"{anchor}: unreadable head anchor ({exc})") from exc
            mac = obj.get("mac") if isinstance(obj, dict) else None
            # F-81: no genesis-present legacy backfill. The predecessor
            # genesis MAC is deterministic and store-independent and the
            # legacy head MAC binds only {seq, head}, so an attacker who
            # captured both at seq N can delete the modern sidecars,
            # truncate in place to N, restore those two files, and the old
            # backfill would mint fresh sidecars accepting the truncated
            # chain — indistinguishable from a never-migrated legacy store
            # (the F-69 genesis-missing case, defeated by restoring
            # .genesis). A legacy head therefore fails the modern MAC
            # check below and is refused.
            expected_mac = self._head_mac(len(records), records[-1].hash)
            if (
                not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
                or obj.get("seq") != len(records) or obj.get("head") != records[-1].hash
                or not _is_hex_digest(mac) or not hmac.compare_digest(mac, expected_mac)
            ):
                raise HitlStoreCorruptError(f"{self.path}: chain desynchronised from head anchor (truncation or rewrite?)")
            # No legacy backfill (F-36): both sidecars absent is
            # indistinguishable from attacker deletion on a modern store
            # (which also carries .gen), so missing/invalid sidecars fail closed.
            # F-56/F-58: repair .gen from a surviving MAC-valid pin first.
            self._repair_generation_locked()
            if not self._check_init_locked():
                raise HitlStoreCorruptError(f"{self.path}: init marker missing/invalid (rollback?)")
            if not self._external_valid(len(records), records[-1].hash):
                raise HitlStoreCorruptError(f"{self.path}: external anchor desynchronised (truncation or rewrite?)")
        elif anchor.is_file():
            try:
                obj = json.loads(anchor.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HitlStoreCorruptError(f"{anchor}: unreadable head anchor ({exc})") from exc
            mac = obj.get("mac") if isinstance(obj, dict) else None
            expected_mac = self._head_mac(0, _GENESIS)
            if (
                not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
                or type(obj.get("seq")) is not int or obj.get("seq") != 0
                or obj.get("head") != _GENESIS
                or not _is_hex_digest(mac) or not hmac.compare_digest(mac, expected_mac)
            ):
                raise HitlStoreCorruptError(f"{self.path}: empty chain but head anchor is not a "
                    "valid MACed genesis anchor (rollback to genesis?)")
            # F-89: no empty-chain heal. Writing absent .genesis/.init/
            # .external (or repairing .gen) whenever the store-independent
            # seq-0 head MAC validates is indistinguishable from a modern
            # store truncated to empty with those sidecars deleted and a
            # captured seq-0 .head restored, so absent sidecars fail closed
            # exactly like present-but-invalid ones. A genuine empty store
            # carries every seq-0 sidecar from its completed bootstrap.
            if not genesis_present:
                raise HitlStoreCorruptError(f"{self.path}: empty chain but genesis sidecar "
                    "missing (rollback to genesis?)")
            if not self._generation_id():
                raise HitlStoreCorruptError(f"{self.path}: empty chain but generation sidecar "
                    "missing/invalid (rollback to genesis?)")
            if not self._init_path.is_file() or not self._check_init_locked():
                raise HitlStoreCorruptError(f"{self.path}: empty chain but init sidecar "
                    "missing/invalid or desynchronised (rollback to genesis?)")
            if not self._external_anchor_path.is_file() or not self._external_valid(0, _GENESIS):
                raise HitlStoreCorruptError(f"{self.path}: empty chain but external sidecar "
                    "missing/invalid or desynchronised (rollback to genesis?)")
        elif genesis_present:
            raise HitlStoreCorruptError(f"{self.path}: empty chain but genesis marker present and "
                "head anchor missing (rollback to genesis?)")
        else:
            # Empty chain with neither sidecar on the read path: refuse.
            # _locked bootstraps only files it just created; a pre-existing
            # empty file may be a ledger truncated to empty with sidecars
            # deleted, so bootstrapping here would reset it undetected.
            raise HitlStoreCorruptError(f"{self.path}: empty chain with no head anchor or "
                "genesis sidecar (truncated/rollback?)")

    def _fsync_dir_locked(self, directory: Any = None) -> None:
        dir_fd = os.open(str(Path(directory) if directory is not None else self.path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _atomic_write_json_locked(self, target: Path, payload: dict[str, Any]) -> None:
        if target.is_symlink():
            raise HitlStoreCorruptError(f"{target}: refusing to replace a symlinked sidecar (F-26)")
        data = json.dumps(payload, sort_keys=True) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd: int | None = None
        tmp: Path | None = None
        for _ in range(5):
            tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(8)}")
            try:
                fd = os.open(tmp, flags, 0o600)
                break
            except FileExistsError:
                continue
        if fd is None or tmp is None:
            raise HitlStoreCorruptError(f"{target}: cannot create a unique temp file (symlink planted?)")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, target)
        self._fsync_dir_locked(target.parent)

    def _write_genesis_marker_locked(self) -> None:
        if self._genesis_path.is_file():
            try:
                if self._check_genesis_marker_locked():
                    return
            except HitlStoreCorruptError:
                pass  # repair invalid/forged genesis under lock (F-28)
        self._atomic_write_json_locked(
            self._genesis_path, {"seq": 0, "head": _GENESIS, "mac": self._genesis_mac()})

    def _write_head_locked(self, seq: int, head: str) -> None:
        self._atomic_write_json_locked(
            self._anchor_path, {"seq": seq, "head": head, "mac": self._head_mac(seq, head)})

    def _write_anchor_locked(self, record: HitlRecord) -> None:
        self._repair_generation_locked()
        self._write_genesis_marker_locked()
        self._write_init_locked()
        self._write_head_locked(record.seq, record.hash)
        self._write_external_anchor_locked(record.seq, record.hash)

    def _pending_mac(self, seq: int, head: str, prev_hash: str, start: int) -> str:
        # No store-path/parent/file identity binding (F-24/F-25 relocation);
        # generation is MAC-validated in _generation_id (F-22).
        return _record_hash(
            {"purpose": "hitl-pending", "seq": seq, "head": head,
             "prev_hash": prev_hash, "start": start, "anchor_seq": seq - 1,
             "anchor_head": prev_hash, "gen": self._generation_id()}, self._key())

    def _clear_pending_locked(self) -> None:
        try:
            self._pending_path.unlink(missing_ok=True)
        except TypeError:  # pragma: no cover - very old Python without missing_ok
            if self._pending_path.is_file():
                self._pending_path.unlink()
        self._fsync_dir_locked()

    def _recover_pending_locked(self, fh: Any) -> None:
        """Resolve an interrupted append left by a crash, under the exclusive lock.

        A MAC-valid pending marker bound to (seq, head, prev_hash, start) proves the
        append was in flight: if the record landed, advance the anchor to it; if it
        did not (or is torn), roll the anchor back to the chain head. No marker means
        any anchor desync is genuine truncation/rewrite and stays E-CONTRACT.
        """
        pending = self._pending_path
        if not pending.is_file():
            return
        try:
            obj = json.loads(pending.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{pending}: unreadable pending marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        valid_shape = (
            isinstance(obj, dict) and set(obj) == {"seq", "head", "prev_hash", "start", "mac"}
            and type(obj.get("seq")) is int and obj["seq"] >= 1
            and _is_hex_digest(obj.get("head")) and _is_hex_digest(obj.get("prev_hash"))
            and type(obj.get("start")) is int and obj["start"] >= 0
        )
        # F-90: only the generation/anchor-bound pending MAC is accepted;
        # a legacy purpose-only marker (no gen/anchor binding) fails closed
        # on a modern store instead of recovering after migration/rotation.
        if not valid_shape or not _is_hex_digest(mac) or not hmac.compare_digest(
                mac, self._pending_mac(obj["seq"], obj["head"], obj["prev_hash"], obj["start"])):
            raise HitlStoreCorruptError(f"{pending}: invalid pending marker (tampered?)")
        fh.seek(0)
        data = fh.read()
        # start must be an exact record boundary (0 or just past a newline)
        # within the file; never truncate mid-line on a forged/de-synced marker.
        if obj["start"] > len(data) or (obj["start"] > 0 and data[obj["start"] - 1:obj["start"]] != b"\n"):
            raise HitlStoreCorruptError(
                f"{self.path}: pending start {obj['start']} is not on a record boundary")
        try:
            records = _parse(data, str(self.path), self._key(), self._authorized_approvers())
        except HitlStoreCorruptError:
            # Torn record write: only the pending append's own bytes may be dropped,
            # and only when the prefix before it verifies as the exact predecessor
            # chain (seq-1 records ending at prev_hash) the marker binds to.
            if len(data) <= obj["start"]:
                raise
            try:
                records = _parse(data[:obj["start"]], str(self.path), self._key(),
                                 self._authorized_approvers())
            except HitlStoreCorruptError:
                raise
            if len(records) != obj["seq"] - 1 or (
                    (records and records[-1].hash != obj["prev_hash"])
                    or (not records and obj["prev_hash"] != _GENESIS)):
                raise HitlStoreCorruptError(
                    f"{self.path}: pending prefix does not match the bound predecessor chain")
            # The suffix must be exactly the pending record or its torn
            # prefix: a single JSON-object line (complete lines must carry
            # the bound seq/head/prev_hash), never arbitrary trailing
            # garbage that truncation would silently mask as corruption.
            suffix = data[obj["start"]:]
            suffix_core = suffix[:-1] if suffix.endswith(b"\n") else suffix
            if suffix_core.count(b"\n") > 0 or not suffix_core.lstrip().startswith(b"{"):
                raise HitlStoreCorruptError(
                    f"{self.path}: pending suffix is not the bound pending record")
            if suffix.endswith(b"\n"):
                try:
                    suffix_obj = json.loads(suffix_core.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise HitlStoreCorruptError(
                        f"{self.path}: complete pending suffix is not valid JSON") from exc
                if not isinstance(suffix_obj, dict) or suffix_obj.get("seq") != obj["seq"] \
                        or suffix_obj.get("hash") != obj["head"] \
                        or suffix_obj.get("prev_hash") != obj["prev_hash"]:
                    raise HitlStoreCorruptError(
                        f"{self.path}: complete pending suffix does not match the bound record")
            # Re-establish the verified prefix anchor before the destructive
            # truncation: if this write fails the file bytes and pending
            # marker are untouched, so recovery retries on the next read.
            if records:
                self._write_anchor_locked(records[-1])
            else:
                self._write_head_locked(0, _GENESIS)
            try:
                fh.truncate(obj["start"])
                fh.seek(obj["start"])
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as exc:
                raise HitlStoreError(ErrorCode.E_DEP,
                    f"{self.path}: could not truncate torn append ({exc}); "
                    "prefix anchor restored and pending marker retained for recovery") from exc
        if len(records) == obj["seq"] and records[-1].hash == obj["head"] \
                and records[-1].prev_hash == obj["prev_hash"]:
            # F-5: only advance when the existing head anchor is exactly the
            # pending record's predecessor (or already this record); any
            # other anchor seq is a rollback/desync, never silently repaired.
            anch: dict[str, Any] | None = None
            if self._anchor_path.is_file():
                try:
                    anch = json.loads(self._anchor_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    anch = None
            _anch_mac = anch.get("mac") if isinstance(anch, dict) else None
            # F-96: _write_anchor_locked writes head before external, so two
            # legitimate crash windows leave anchors behind the pending
            # record: after the record append but before the head write
            # (both anchors at the predecessor), and after the head write
            # but before the external write (external at the predecessor).
            # Either anchor may therefore be at the predecessor
            # (seq-1, prev_hash) or already at this record, as long as it
            # is present and MAC-valid for that bound position; anything
            # else (missing/unreadable/other seq or head) still fails
            # closed instead of bricking on the legitimate windows.
            def _head_at(_seq: int, _head: str) -> bool:
                return (isinstance(anch, dict) and type(anch.get("seq")) is int
                        and anch.get("seq") == _seq and anch.get("head") == _head
                        and _is_hex_digest(_anch_mac)
                        and hmac.compare_digest(_anch_mac, self._head_mac(_seq, _head)))
            _anch_ok = (_head_at(obj["seq"], obj["head"])
                        or _head_at(obj["seq"] - 1, obj["prev_hash"]))
            if not _anch_ok:
                raise HitlStoreCorruptError(
                    f"{self.path}: pending landing refused, existing head anchor is neither "
                    "the MAC-valid bound predecessor nor the pending record (rollback?)")
            # F-35/F-56/F-80: .init/.external must already describe the bound
            # predecessor or this pending record; repair .gen from the
            # self-valid .init pin first (rotated .gen must not brick recovery),
            # and accept the lagging-external crash window (predecessor).
            # The external anchor must already corroborate the pending
            # record itself: missing/invalid or predecessor-lagging external
            # refuses landing instead of being rewritten to the pending
            # head by _write_anchor_locked below. F-88: accepting the
            # predecessor external made the head/external crash window
            # indistinguishable from a captured N-state replayed after
            # truncation to N, silently erasing records N+1..M.
            self._repair_generation_locked()
            if not self._check_init_locked():
                raise HitlStoreCorruptError(
                    f"{self.path}: pending landing refused, init anchor missing/invalid (rollback?)")
            # F-96: accept the lagging-external crash window too — external
            # MAC-valid at the predecessor (seq-1, prev_hash) or at this
            # record; missing/invalid/other positions fail closed.
            if not (self._external_valid(obj["seq"], obj["head"])
                    or self._external_valid(obj["seq"] - 1, obj["prev_hash"])):
                raise HitlStoreCorruptError(
                    f"{self.path}: pending landing refused, external anchor is neither "
                    "the bound predecessor nor the pending record (rollback?)")
            self._write_anchor_locked(records[-1])
        elif len(records) > obj["seq"] and records[obj["seq"] - 1].hash == obj["head"] \
                and records[obj["seq"] - 1].prev_hash == obj["prev_hash"]:
            # Stale marker: only clear when the current head anchor is
            # MAC-valid for the actual chain head (F-23).
            _cur: dict[str, Any] | None = None
            if self._anchor_path.is_file():
                try:
                    _cur = json.loads(self._anchor_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    _cur = None
            _cur_mac = _cur.get("mac") if isinstance(_cur, dict) else None
            if not (isinstance(_cur, dict) and _cur.get("seq") == len(records)
                    and _cur.get("head") == records[-1].hash and _is_hex_digest(_cur_mac)
                    and hmac.compare_digest(_cur_mac, self._head_mac(len(records), records[-1].hash))):
                raise HitlStoreCorruptError(
                    f"{self.path}: stale pending marker but head anchor does not "
                    "MAC-match the current chain head (desync?)")
            pass  # verified stale marker after advance; clear below
        elif len(records) == obj["seq"] - 1 and (
                (records and records[-1].hash == obj["prev_hash"])
                or (not records and obj["prev_hash"] == _GENESIS)):
            if records:
                self._write_anchor_locked(records[-1])
            else:
                self._write_head_locked(0, _GENESIS)
        else:
            raise HitlStoreCorruptError(
                f"{self.path}: chain desynchronised from pending append (tampered?)")
        try:
            self._clear_pending_locked()
        except OSError as exc:
            raise HitlStoreError(ErrorCode.E_DEP,
                f"{pending}: resolved append but could not clear pending marker ({exc})") from exc

    # -- locking / IO primitives (join_ledger pattern: flock the data file itself) --
    def _interrupted_bootstrap_locked(self) -> bool:
        # F-98: _bootstrap_locked writes .gen, .head, .genesis, .init,
        # .external in that order, so an interrupted bootstrap leaves a
        # prefix of that sequence (any present sidecar MAC-valid at seq 0
        # for the surviving generation). A proper prefix is completable;
        # a gap, an invalid present sidecar, a pending marker, or a
        # complete set is not an interrupted bootstrap and falls through
        # to _check_anchor_locked's fail-closed checks.
        if self._pending_path.is_file() or not self._generation_id():
            return False
        present = [True]  # .gen, validated above
        if self._anchor_path.is_file():
            try:
                _hobj = json.loads(self._anchor_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return False
            _hmac = _hobj.get("mac") if isinstance(_hobj, dict) else None
            if not (isinstance(_hobj, dict) and set(_hobj) == {"seq", "head", "mac"}
                    and type(_hobj.get("seq")) is int and _hobj.get("seq") == 0
                    and _hobj.get("head") == _GENESIS and _is_hex_digest(_hmac)
                    and hmac.compare_digest(_hmac, self._head_mac(0, _GENESIS))):
                return False
            present.append(True)
        else:
            present.append(False)
        if self._genesis_path.is_file():
            try:
                if not self._check_genesis_marker_locked():
                    return False
            except HitlStoreCorruptError:
                return False
            present.append(True)
        else:
            present.append(False)
        if self._init_path.is_file():
            if not self._check_init_locked():
                return False
            present.append(True)
        else:
            present.append(False)
        if self._external_anchor_path.is_file():
            if not self._external_valid(0, _GENESIS):
                return False
            present.append(True)
        else:
            present.append(False)
        if all(present):
            return False  # completed bootstrap; _check_anchor_locked decides
        seen_missing = False
        for _p in present:
            if not _p:
                seen_missing = True
            elif seen_missing:
                return False
        return True

    def _bootstrap_locked(self) -> None:
        # Head first: a crash after it still verifies as an empty chain (the genesis
        # marker is re-planted by the first append), while genesis-only is reserved
        # for rollback detection.
        self._write_generation_locked()
        self._write_head_locked(0, _GENESIS)
        self._write_genesis_marker_locked()
        self._write_init_locked()
        self._write_external_anchor_locked(0, _GENESIS)

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[Any]:
        # Always exclusive: reads may need to bootstrap or resolve a pending append,
        # and a shared lock would let two instances race that state. `exclusive` is
        # retained for call-site compatibility.
        with self._lock:
            if self.path.is_symlink():
                raise HitlStoreCorruptError(f"{self.path}: data file is a symlink (refusing to follow)")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                _fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                existed = True
            else:
                os.close(_fd)
                existed = False
            fh = open(self.path, "a+b")  # noqa: SIM115 - flock needs a real fd, held for the block
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                # Recheck under flock (F-16/F-26 TOCTOU); no per-lock chmod:
                # creation above uses 0600, existing/shared perms untouched.
                if self.path.is_symlink():
                    raise HitlStoreCorruptError(f"{self.path}: data file is a symlink (refusing to follow)")
                # Recheck under the flock: `existed` predates the lock and another
                # instance may have bootstrapped (and appended) while we waited.
                # Bootstrap only a genuinely new, still-empty ledger with no sidecars;
                # a missing JSONL with surviving sidecars is a rollback, not fresh.
                fh.seek(0, 2)
                # Bootstrap only a file this open("a+b") just created: a
                # pre-existing empty file with no sidecars may be a ledger
                # truncated to empty with its sidecars deleted, so it must
                # fall through to _check_anchor_locked's E-CONTRACT rollback
                # refusal instead of being silently re-bootstrapped as fresh.
                # Surviving sidecars likewise block bootstrap.
                if (
                    fh.tell() == 0
                    and not existed
                    and not self._anchor_path.is_file()
                    and not self._genesis_path.is_file()
                    and not self._pending_path.is_file()
                    and not self._external_anchor_path.is_file()
                    and not self._init_path.is_file()
                    and not self._generation_path.is_file()
                ):
                    self._bootstrap_locked()
                elif fh.tell() == 0 and self._interrupted_bootstrap_locked():
                    # F-91/F-98: a crash at any point during _bootstrap_locked
                    # (after .gen, .head, .genesis or .init, before the next
                    # sidecar) leaves a MAC-valid prefix of the bootstrap
                    # sequence on an empty file; complete that interrupted
                    # bootstrap under the surviving generation instead of
                    # bricking it in _check_anchor_locked. Gap/invalid
                    # shapes are not prefixes and still fail closed there.
                    self._bootstrap_locked()
                yield fh
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                fh.close()

    def _read_locked(self, fh: Any) -> list[HitlRecord]:
        self._recover_pending_locked(fh)
        fh.seek(0)
        records = _parse(fh.read(), str(self.path), self._key(), self._authorized_approvers())
        self._check_anchor_locked(records)
        return records

    def _append_locked(self, fh: Any, records: list[HitlRecord], payload: dict[str, Any]) -> HitlRecord:
        with self._pinned_signing_key():
            return self._append_locked_impl(fh, records, payload)

    def _append_locked_impl(self, fh: Any, records: list[HitlRecord], payload: dict[str, Any]) -> HitlRecord:
        seq = len(records) + 1
        prev_hash = records[-1].hash if records else _GENESIS
        body = {"seq": seq, "prev_hash": prev_hash, **payload}
        try:
            obj = {**body, "hash": _record_hash(body, self._key())}
            # Validate before any byte is written: a rejected payload must leave no trace.
            record = _validate_record(obj, f"{self.path}:{seq}", self._authorized_approvers(), self._key())
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(f"{self.path}:{seq}: record contains characters that "
                "cannot be encoded as UTF-8") from exc
        created = seq == 1
        fh.seek(0, 2)
        start = fh.tell()
        appended = False
        try:
            # Intent marker first: a crash after this point is recoverable by
            # _recover_pending_locked instead of bricking the store on desync.
            self._atomic_write_json_locked(self._pending_path, {
                "seq": seq, "head": record.hash, "prev_hash": prev_hash, "start": start,
                "mac": self._pending_mac(seq, record.hash, prev_hash, start)})
            fh.write((json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
            if created:
                self._fsync_dir_locked()
            records.append(record)
            appended = True
            self._write_anchor_locked(record)
            try:
                self._clear_pending_locked()
            except OSError:
                pass  # anchor already committed; next locked read clears the marker
        except BaseException:
            # Roll back in crash-safe order: restore the predecessor anchor
            # FIRST (pending still present, so a crash here recovers via
            # _recover_pending_locked), then truncate, and clear pending
            # LAST -- only once anchor and bytes agree. Never clear pending
            # after a failed step: it is the recovery evidence.
            if appended and records and records[-1] is record:
                records.pop()
            anchor_ok = False
            try:
                if records:
                    self._write_anchor_locked(records[-1])
                else:
                    self._write_head_locked(0, _GENESIS)
                anchor_ok = True
            except Exception:
                pass
            truncated = False
            try:
                fh.truncate(start)
                fh.seek(start)
                fh.flush()
                os.fsync(fh.fileno())
                truncated = True
            except OSError:
                pass
            if anchor_ok and truncated:
                try:
                    self._clear_pending_locked()
                except Exception:
                    pass
            raise
        return record

    # -- reads --
    def records(self) -> tuple[HitlRecord, ...]:
        """All records in chain order; raises :class:`HitlStoreCorruptError` on any break."""
        with self._locked(exclusive=False) as fh:
            return tuple(self._read_locked(fh))

    def verify(self) -> bool:
        """True when the whole chain verifies (reads raise on corruption)."""
        self.records()
        return True

    @staticmethod
    def _winners(records: list[HitlRecord]) -> dict[str, HitlDecision]:
        """One winner rule shared by view/get_answer/record_answer: the first answer
        record for an item wins; absent one, the latest item snapshot wins when it is
        ANSWERED (so a superseding OPEN snapshot reopens a forged ANSWERED snapshot)."""
        out: dict[str, HitlDecision] = {}
        latest_snap: dict[str, HitlRecord] = {}
        for record in records:
            if record.item_id is None:
                continue
            if record.kind == "answer":
                out.setdefault(record.item_id, _decision_from_record(record, already=True))
            elif record.kind == "item":
                latest_snap[record.item_id] = record
        for item_id, record in latest_snap.items():
            if item_id not in out and record.item is not None and record.item.get("status") == "ANSWERED":
                out[item_id] = _decision_from_record(record, already=True)
        return out

    def ledger_view(self) -> HitlLedger:
        """Fold records into a HitlLedger: latest item snapshot supplies metadata, the
        shared winner rule (see ``_winners``) supplies status/answer, latest gates win."""
        records = list(self.records())
        winners = self._winners(records)
        items: dict[str, HitlItem] = {}
        gates: dict[str, list[str]] = {}
        for record in records:
            if record.kind == "item" and record.item is not None:
                raw = record.item
                items[record.item_id or ""] = HitlItem(
                    id=str(raw.get("id", "")), phase=str(raw.get("phase", "")),
                    header=str(raw.get("header", "")), question=str(raw.get("question", "")),
                    why=str(raw.get("why", "")),
                    options=[HitlOption(str(o.get("label", "")), str(o.get("description", "")))
                             for o in raw.get("options", []) if isinstance(o, dict)],
                    default=str(raw.get("default", "")), blocking=bool(raw.get("blocking", False)),
                    status=str(raw.get("status", "OPEN")),
                    answer=str(raw["answer"]) if raw.get("answer") is not None else None,
                )
            elif record.kind == "gates" and record.phase_blockers is not None:
                gates = {k: list(v) for k, v in record.phase_blockers.items()}
        for item_id, winner in winners.items():
            item = items.get(item_id)
            if item is None:  # legacy answer-only record: stub until items arrive
                item = items[item_id] = HitlItem(id=item_id, phase="", header="", question="", why="",
                                                 options=[], default="", blocking=False)
            item.status = "ANSWERED"
            item.answer = winner.answer
        return HitlLedger(items=list(items.values()), phase_blockers=gates)

    def get_answer(self, item_id: str) -> HitlDecision | None:
        """The recorded winning decision for ``item_id`` (same rule as ``ledger_view``)."""
        return self._winners(list(self.records())).get(item_id)

    # -- writes (append-only; no update/delete API) --
    def record_answer(
        self, item_id: str, answer: str, approver: str, idempotency_key: str,
        *, approver_proof: str | None = None,
    ) -> HitlDecision:
        with self._pinned_signing_key():
            return self._record_answer_impl(
                item_id, answer, approver, idempotency_key, approver_proof=approver_proof)

    def _record_answer_impl(
        self, item_id: str, answer: str, approver: str, idempotency_key: str,
        *, approver_proof: str | None = None,
    ) -> HitlDecision:
        """Append an answer unless one is already recorded; losers get the winner back."""
        item_id, answer, approver, idempotency_key = (
            item_id.strip(), answer.strip(), approver.strip(), idempotency_key.strip(),
        )
        if not item_id:
            raise _input("item_id must not be empty")
        if not answer:
            raise _input("answer must not be empty")
        if not approver:
            raise _input("approver must not be empty")
        if not idempotency_key:
            raise _input("idempotency_key must not be empty")
        _require_encodable(item_id, "item_id")
        _require_encodable(answer, "answer")
        _require_encodable(approver, "approver")
        _require_encodable(idempotency_key, "idempotency_key")
        # Authorization/reservation first: no replay or winner return may leak a decision
        # to an unauthorized approver (F1/F10).
        if idempotency_key.lower().startswith("migrate:"):
            raise _input(f"idempotency key {idempotency_key!r} is reserved for migration records")
        if approver not in self._authorized_approvers():
            raise HitlStoreError(ErrorCode.E_POLICY,
                f"approver {approver!r} is not in the configured authorized-approver allowlist")
        if approver_proof is not None:
            try:
                approver_proof.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise HitlStoreError(ErrorCode.E_POLICY,
                    "approver proof cannot be encoded as UTF-8") from exc
            except AttributeError:
                pass  # non-string proofs fail the bound _proof_matches below
        _expected = [answer_approval_token(
                self._key(), approver, item_id=item_id, answer=answer,
                idempotency_key=idempotency_key, store=self._store_identity()),
            # F-99: store-less bound tokens dual-verify as the legacy form
            # (still bound to item/answer/idempotency_key); a token bound
            # to a different store matches neither and stays rejected.
            answer_approval_token(
                self._key(), approver, item_id=item_id, answer=answer,
                idempotency_key=idempotency_key)]
        _legacy_key = self._legacy_strip_key()
        if _legacy_key and _legacy_key != self._key():
            _expected.append(answer_approval_token(_legacy_key, approver, item_id=item_id,
                answer=answer, idempotency_key=idempotency_key, store=self._store_identity()))
            _expected.append(answer_approval_token(_legacy_key, approver, item_id=item_id,
                answer=answer, idempotency_key=idempotency_key))
        if not _proof_matches_any(approver_proof, _expected):  # dual strip/lowered keys (F-59), store-bound or store-less bound (F-99)
            raise HitlStoreError(ErrorCode.E_POLICY,
                f"approver {approver!r} must present a valid approval proof bound to "
                "this item, answer, and idempotency key")
        with self._locked(exclusive=True) as fh:
            records = self._read_locked(fh)
            for record in records:
                if record.idempotency_key != idempotency_key:
                    continue
                if record.kind != "answer":
                    raise _input(
                        f"idempotency key {idempotency_key!r} already used by a {record.kind} record"
                    )
                if record.item_id != item_id or record.answer != answer or record.approver != approver:
                    raise _input(f"idempotency key {idempotency_key!r} already used for a different answer")
                return _decision_from_record(record, already=True)
            answer_winner = next(
                (r for r in records if r.kind == "answer" and r.item_id == item_id), None)
            if answer_winner is not None:
                if answer_winner.answer != answer or answer_winner.approver != approver:
                    raise HitlStoreError(ErrorCode.E_POLICY,
                        f"item {item_id!r} already decided by approver "
                        f"{answer_winner.approver!r} with a different answer/approver; "
                        "a conflicting decision is refused, not silently accepted")
                return _decision_from_record(answer_winner, already=True)
            latest_snap = next(
                (r for r in reversed(records) if r.kind == "item" and r.item_id == item_id), None)
            if latest_snap is not None and latest_snap.item is not None \
                    and latest_snap.item.get("status") == "ANSWERED":
                if str(latest_snap.item.get("answer") or "") != answer:
                    raise HitlStoreError(ErrorCode.E_POLICY,
                        f"item {item_id!r} already decided by a migration snapshot; "
                        "a differing answer conflicts with the recorded decision")
                if latest_snap.approver != approver:
                    raise HitlStoreError(ErrorCode.E_POLICY,
                        f"item {item_id!r} already decided by migration snapshot "
                        f"approver {latest_snap.approver!r}; a different approver "
                        "must not be conflated with the migrator's identity")
                return _decision_from_record(latest_snap, already=True)
            known_items = {r.item_id for r in records if r.kind == "item"}
            if item_id not in known_items:
                raise _input(f"unknown HITL item {item_id!r} (migrate the ledger before answering)")
            att_payload = {"kind": "answer", "idempotency_key": idempotency_key,
                           "item_id": item_id, "answer": answer, "approver": approver}
            record = self._append_locked(fh, records, {**att_payload,
                "attestation": _attestation(self._key(), approver, att_payload)})
            return _decision_from_record(record, already=False)

    @staticmethod
    def _winner_locked(records: list[HitlRecord], item_id: str) -> HitlDecision | None:
        return HitlLedgerStore._winners(records).get(item_id)

    def migrate_ledger(
        self, ledger: HitlLedger, migrator: str | None = None, *, approver: str | None = None,
        migrator_proof: str | None = None,
    ) -> int:
        with self._pinned_signing_key():
            return self._migrate_ledger_impl(
                ledger, migrator, approver=approver, migrator_proof=migrator_proof)

    def _migrate_ledger_impl(
        self, ledger: HitlLedger, migrator: str | None = None, *, approver: str | None = None,
        migrator_proof: str | None = None,
    ) -> int:
        """Append item snapshots + the gate map from ``ledger``; idempotent, content wins.

        Requires an authorized migrator identity — ``migrator``/``approver`` argument, else
        the store-bound ``migrator`` — in the same allowlist as ``record_answer`` (``E-POLICY``
        and no append otherwise), so migration cannot be used as an unauthenticated approval
        path. Answer records already in the store are untouched; ``record_answer`` against an
        ANSWERED snapshot with a differing answer is an ``E-POLICY`` conflict.
        Returns the number of records appended (0 when already migrated).
        """
        effective = (migrator or approver or self._explicit_migrator or "").strip()
        if not effective or effective not in self._authorized_approvers():
            raise HitlStoreError(ErrorCode.E_POLICY,
                f"migrate_ledger requires an authorized migrator identity (got {effective!r})")
        proof = migrator_proof if migrator_proof is not None else self._explicit_migrator_proof
        try:
            expected_proof = migrate_approval_token(
                self._key(), effective, ledger_digest=ledger_content_digest(ledger),
                store=self._store_identity())
        except UnicodeEncodeError as exc:
            raise HitlStoreError(ErrorCode.E_POLICY,
                "migrator identity/proof cannot be encoded as UTF-8") from exc
        except (AttributeError, TypeError, ValueError) as exc:
            raise _input(f"ledger cannot be bound for migration, nothing appended: {exc}") from exc
        _expecteds = [expected_proof,
            # F-99: store-less bound migrator tokens dual-verify as legacy.
            migrate_approval_token(
                self._key(), effective, ledger_digest=ledger_content_digest(ledger))]
        _legacy_key = self._legacy_strip_key()
        if _legacy_key and _legacy_key != self._key():
            _expecteds.append(migrate_approval_token(_legacy_key, effective,
                ledger_digest=ledger_content_digest(ledger), store=self._store_identity()))
            _expecteds.append(migrate_approval_token(_legacy_key, effective,
                ledger_digest=ledger_content_digest(ledger)))
        if not _proof_matches_any(proof, _expecteds):  # dual strip/lowered keys (F-59), store-bound or store-less bound (F-99)
            raise HitlStoreError(ErrorCode.E_POLICY,
                "migrate_ledger requires a valid migrator proof bound to this exact ledger")
        try:
            ids = [item.id for item in ledger.items]
            invalid_ids = any(not isinstance(i, str) or not i.strip() or i != i.strip() for i in ids) \
                or len(set(ids)) != len(ids)
        except (AttributeError, TypeError) as exc:
            raise _input(f"ledger items must be HitlItem records ({exc})") from exc
        if not ids:
            raise _input("refusing to migrate an empty ledger (no items to record)")
        if invalid_ids:
            raise _input("ledger items must have unique, non-empty ids")
        with self._locked(exclusive=True) as fh:
            records = self._read_locked(fh)
            seen = {r.idempotency_key for r in records}
            # Pre-validate every payload before appending any: an invalid ledger is a
            # rejected no-op (E-INPUT), never a partially persisted migration.
            pending: list[dict[str, Any]] = []
            try:
                for item in ledger.items:
                    snapshot = _as_dict(item)
                    key = f"migrate:item:{item.id}:{_content_digest(snapshot)}"
                    if key in seen:
                        continue
                    att_payload: dict[str, Any] = {
                        "kind": "item", "idempotency_key": key, "item_id": item.id,
                        "item": snapshot, "migrator": effective,
                    }
                    payload = {**att_payload,
                               "attestation": _attestation(self._key(), effective, att_payload)}
                    at = f"{self.path}:{len(records) + len(pending) + 1}"
                    _validate_record({"seq": len(records) + len(pending) + 1,
                                      "prev_hash": _GENESIS, "hash": "0" * 64, **payload},
                                     at, self._authorized_approvers(), self._key())
                    pending.append(payload)
                    seen.add(key)
                if not isinstance(ledger.phase_blockers, dict) or not all(
                    isinstance(v, (list, tuple)) for v in ledger.phase_blockers.values()
                ):
                    raise _input("ledger phase_blockers must map each phase to a list of item ids")
                gates = {p: list(v) for p, v in ledger.phase_blockers.items()}
                gates_key = f"migrate:phase_blockers:{_content_digest(gates)}"
                if gates_key not in seen:
                    gates_att: dict[str, Any] = {
                        "kind": "gates", "idempotency_key": gates_key,
                        "phase_blockers": gates, "migrator": effective,
                    }
                    gates_payload: dict[str, Any] = {**gates_att,
                        "attestation": _attestation(self._key(), effective, gates_att)}
                    at = f"{self.path}:{len(records) + len(pending) + 1}"
                    _validate_record({"seq": len(records) + len(pending) + 1,
                                      "prev_hash": _GENESIS, "hash": "0" * 64, **gates_payload},
                                     at, self._authorized_approvers(), self._key())
                    known_ids = {r.item_id for r in records if r.kind == "item"} | {i.id for i in ledger.items}
                    unknown = sorted({x for v in gates.values() for x in v if x not in known_ids})
                    if unknown:
                        raise _input(
                            f"phase_blockers reference unknown items {unknown!r} "
                            "(gate ids must name migrated items)")
                    pending.append(gates_payload)
                    seen.add(gates_key)
            except HitlStoreCorruptError as exc:
                raise _input(f"invalid ledger for migration, nothing appended: {exc}") from exc
            except (AttributeError, TypeError, UnicodeEncodeError) as exc:
                raise _input(f"invalid ledger for migration, nothing appended: {exc}") from exc
            for payload in pending:
                self._append_locked(fh, records, payload)
            return len(pending)

    def migrate_from_json(
        self, json_path: str | Path, migrator: str | None = None, *, approver: str | None = None,
        migrator_proof: str | None = None,
    ) -> int:
        """Import the JSON companion ledger at ``json_path`` (e.g. HITL_DECISIONS.json)."""
        path = Path(json_path)
        if not path.is_file():
            raise _input(f"HITL ledger JSON not found: {path}")
        return self.migrate_ledger(load_ledger(path, path), migrator, approver=approver,
                                   migrator_proof=migrator_proof)


def parity_report(source: HitlLedger, store: HitlLedgerStore) -> ParityReport:
    """Compare gate views: per-phase open blocking ids + item tuples, file ledger vs store."""
    view = store.ledger_view()
    phases = sorted(set(source.phase_blockers) | set(view.phase_blockers))
    differing = tuple(
        phase for phase in phases
        if open_blocking_ids(source, phase) != open_blocking_ids(view, phase)
    )
    def item_tuples(ledger: HitlLedger) -> list[tuple[str, str, bool, str, str | None]]:
        return sorted(
            [(i.id, i.phase, i.blocking, i.status, i.answer) for i in ledger.items],
            key=lambda t: t[0],
        )

    items_equal = item_tuples(source) == item_tuples(view)
    return ParityReport(equal=not differing and items_equal, differing_phases=differing, items_equal=items_equal)


class SubstrateHitlTransport(Protocol):
    """Interface stub for the future Substrate-backed HITL transport (DECISION-D10).

    Implementations must honour the same idempotency-key contract as the local store.
    No implementation in this repo performs a live external call.
    """

    def record_answer(self, request: AnswerRequest) -> HitlDecision:
        ...


class DeferredSubstrateTransport:
    """SubstrateHitlTransport placeholder: deferred per DECISION-D10, writes nothing."""

    def record_answer(self, request: AnswerRequest) -> HitlDecision:
        raise HitlStoreDeferredError(
            "Substrate HITL transport is deferred (DECISION-D10): "
            "record answers through the local HitlLedgerStore until the transport is wired"
        )


class HitlLedgerClient:
    """Typed facade: local store by default, or a (stub) Substrate transport when given."""

    def __init__(
        self, store: HitlLedgerStore, transport: SubstrateHitlTransport | None = None,
    ) -> None:
        self.store = store
        self.transport = transport

    def record_answer(self, request: AnswerRequest) -> HitlDecision:
        if self.transport is not None:
            return self.transport.record_answer(request)
        return self.store.record_answer(
            request.item_id, request.answer, request.approver, request.idempotency_key,
            approver_proof=request.approver_proof,
        )
