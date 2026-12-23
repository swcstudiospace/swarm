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
_ITEM_KEYS = frozenset(_as_dict(HitlItem("", "", "", "", "", [], "", False)).keys())
_COMMON_KEYS = frozenset({"seq", "prev_hash", "hash", "kind", "idempotency_key"})
_STATUSES = frozenset({"OPEN", "ANSWERED"})
_MIN_KEY_LEN = 16
_WEAK_KEYS = frozenset({
    b"dev-insecure-key", b"test", b"secret", b"password", b"changeme",
    b"test-signing-key", b"insecure", b"default", b"example",
    b"hitl-ledger-test-ephemeral-key",
    # Formerly shipped public test keys: never deployment signing keys.
    b"test-signing-key-0123456789abcdef",
    b"runtime-signing-key-9f27c1a8b4d64e01",
})
_WEAK_KEY_PREFIXES = (b"test-signing-key", b"dev-insecure-key", b"runtime-signing-key")
_WEAK_KEY_PHRASES = (b"hitl-ledger-test-ephemeral-key",)
_APPROVER_PURPOSE = "hitl-approval-token"
_MIGRATOR_PURPOSE = "hitl-migrate-token"


def _is_weak_key(lowered: bytes) -> bool:
    return (lowered in _WEAK_KEYS or any(lowered.startswith(p) for p in _WEAK_KEY_PREFIXES)
            or hashlib.sha256(b"hitl-ledger-test-ephemeral-key").hexdigest().encode() == lowered
            or any(hashlib.sha256(p).hexdigest().encode() == lowered for p in _WEAK_KEY_PHRASES))


def _checked_key(signing_key: str | bytes) -> bytes:
    """Strip and weak-check a signing key; return case-preserved checked bytes (F-17).

    Only stripping is applied: keys differing only by case are distinct
    secrets and must not collide, and holders minting with the raw
    (case-preserved) key keep verifying. Weakness is judged case-insensitively.
    """
    if isinstance(signing_key, str):
        try:
            raw = signing_key.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("signing key cannot be encoded as UTF-8") from exc
    else:
        raw = signing_key
    stripped = raw.strip()
    if not stripped or len(stripped) < _MIN_KEY_LEN or _is_weak_key(stripped.lower()):
        raise ValueError(f"signing key missing, too short (<{_MIN_KEY_LEN} bytes), or a known weak/public value")
    return stripped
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


def approval_token(signing_key: str | bytes, approver: str, *, purpose: str = "hitl-approval-token",
                   item_id: str | None = None, answer: str | None = None,
                   idempotency_key: str | None = None, payload_digest: Any = None,
                   payload: Any = None, expires_at: Any = None) -> str:
    """Bound credential: weak-checked key + a binding required; unbound form refused (F-1)."""
    key = _checked_key(signing_key)
    bound: dict[str, Any] = dict(payload) if isinstance(payload, dict) else (
        {"payload_digest": payload} if payload is not None else {})
    if item_id is not None:
        bound["item_id"] = item_id.strip()
    if answer is not None:
        bound["answer"] = answer.strip()
    if idempotency_key is not None:
        bound["idempotency_key"] = idempotency_key.strip()
    if payload_digest is not None:
        bound["payload_digest"] = payload_digest.strip() if isinstance(payload_digest, str) else payload_digest
    if expires_at is not None:
        bound["expires_at"] = expires_at
    # F-32: the secure store-bound form is required, not optional. Legacy
    # payload_digest-only / store-less payload forms are refused at mint time
    # so no caller can produce a cross-store-replayable proof via the default.
    store_val = bound.get("store")
    if not bound or not isinstance(store_val, str) or not store_val.strip():
        raise ValueError("approval_token requires a store-bound form (payload/item binding with a non-empty 'store')")
    bound["store"] = store_val.strip()
    return _record_hash({"approver": approver.strip(), "purpose": purpose, **bound}, key)


def answer_approval_token(signing_key: str | bytes, approver: str, *, item_id: str,
                          answer: str, idempotency_key: str, store: str) -> str:
    """Store-bound approval proof (F-32: ``store`` is required, no unbound default)."""
    if not isinstance(store, str) or not store.strip():
        raise ValueError("answer_approval_token requires a non-empty store bound")
    return approval_token(signing_key, approver, purpose="hitl-approval-token",
                            item_id=item_id, answer=answer, idempotency_key=idempotency_key,
                            payload={"kind": "answer", "item_id": item_id.strip(),
                                     "answer": answer.strip(), "store": store.strip(),
                                     "idempotency_key": idempotency_key.strip()})


def migrate_approval_token(signing_key: str | bytes, migrator: str, *, ledger_digest: str,
                           store: str) -> str:
    """Store-bound migration proof (F-32: ``store`` required)."""
    if not isinstance(store, str) or not store.strip():
        raise ValueError("migrate_approval_token requires a non-empty store bound")
    return approval_token(signing_key, migrator, purpose="hitl-migrate-token",
                          payload={"ledger_digest": ledger_digest, "store": store.strip()})


def ledger_content_digest(ledger: HitlLedger) -> str:
    """Digest of the exact snapshots + gate map a migration proof binds to."""
    snapshot = {"items": [_as_dict(item) for item in ledger.items],
                "phase_blockers": {p: list(v) for p, v in ledger.phase_blockers.items()}}
    return _content_digest(snapshot)


def _attestation(key: bytes, actor: str, payload: dict[str, Any]) -> str:
    token = _record_hash({"approver": actor, "purpose": "hitl-approval-token"}, key)
    return hmac.new(token.encode("utf-8"), _canonical(payload), hashlib.sha256).hexdigest()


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
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _ledger_content_digest(ledger: HitlLedger) -> str:
    return ledger_content_digest(ledger)


def migrator_token(signing_key: str | bytes, migrator: str, *, payload: Any = None,
                   ledger_digest: str | None = None, store: str | None = None) -> str:
    # F-32: require a store-bound dict payload (or store= + digest).
    bound: Any = payload
    if bound is None and ledger_digest is not None:
        bound = {"ledger_digest": ledger_digest, **({"store": store.strip()} if isinstance(store, str) and store.strip() else {})}
    if isinstance(bound, dict) and store and "store" not in bound:
        bound = {**bound, "store": store.strip()}
    return approval_token(signing_key, migrator, purpose=_MIGRATOR_PURPOSE, payload=bound)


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
        # F-31 dual-verify: accept records signed with legacy key spellings
        # (raw padded / lowered) as well as the canonical stripped key.
        _cands = key if isinstance(key, (tuple, list)) else (key,)
        _matched = None
        try:
            for _ck in _cands:
                if _is_hex_digest(obj.get("hash")) and hmac.compare_digest(obj["hash"], _record_hash(payload, _ck)):
                    _matched = _ck; break
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(
                f"{at}: record contains characters that cannot be encoded as UTF-8") from exc
        if _matched is None:
            raise HitlStoreCorruptError(f"{at}: hash mismatch (record was tampered with)")
        try:
            record = _validate_record(obj, at, authorized_approvers, _matched)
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
        _full = _content_digest(item)
        expected_key = f"migrate:item:{item['id']}:{_full}"
        # F-31: accept legacy 16-char digest keys on read (dual-verify migration).
        if obj["idempotency_key"] not in (expected_key, f"migrate:item:{item['id']}:{_full[:16]}"):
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
        _fullg = _content_digest(normalized)
        expected_key = f"migrate:phase_blockers:{_fullg}"
        if obj["idempotency_key"] not in (expected_key, f"migrate:phase_blockers:{_fullg[:16]}"):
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
    def _init_path(self) -> Path:
        return self.path.with_name(self.path.name + ".init")

    @property
    def _generation_path(self) -> Path:
        return self.path.with_name(self.path.name + ".gen")

    @property
    def _external_anchor_path(self) -> Path:
        return self.path.parent / f".{self.path.name}.external.json"

    @property
    def _store_id(self) -> str:
        return str(self.path.resolve())

    def _parent_identity(self) -> tuple[int, int]:
        try:
            st = self.path.parent.stat()
        except OSError:
            return (0, 0)
        return (st.st_dev, st.st_ino)

    def _read_external_anchor_locked(self) -> dict[str, Any] | None:
        if not self._external_anchor_path.is_file():
            return None
        try:
            obj = json.loads(self._external_anchor_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _write_external_anchor_locked(self, seq: int, head: str) -> None:
        parent_dev, parent_ino = self._parent_identity()
        payload: dict[str, Any] = {"store": self._store_id, "parent_dev": parent_dev,
                                   "parent_ino": parent_ino, "seq": seq, "head": head}
        self._atomic_write_json_locked(self._external_anchor_path,
                                       {**payload, "mac": self._external_mac(payload)})

    def _genesis_mac(self) -> str:
        # Domain-separated from the seq-0 head anchor MAC (same fields, different
        # purpose) so the .genesis contents cannot be copied into .head to make a
        # truncated-to-empty chain verify as a fresh store.
        return _record_hash({"purpose": "genesis", "seq": 0, "head": _GENESIS}, self._key())

    def _head_mac(self, seq: int, head: str) -> str:
        return _record_hash({"purpose": "head", "store": self._store_id, "seq": seq, "head": head}, self._key())

    def _init_mac(self, seq: int, head: str) -> str:
        return _record_hash({"purpose": "init", "store": self._store_id, "seq": seq, "head": head}, self._key())

    def _external_mac(self, payload: dict[str, Any]) -> str:
        return _record_hash({"purpose": "external", **payload}, self._key())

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
        if not stripped or len(stripped) < _MIN_KEY_LEN or _is_weak_key(stripped.lower()):
            raise HitlStoreError(ErrorCode.E_DEP, "fail-closed: HITL ledger signing key missing, too "
                f"short (<{_MIN_KEY_LEN} bytes), or a known weak/public value "
                "(pass signing_key or set SWARM_HITL_LEDGER_KEY to a strong secret)")
        return stripped  # F-17: case-preserved (weakness judged on lowered form)

    def _key_candidates(self) -> tuple[bytes, ...]:
        """Canonical key plus legacy spellings (raw padded, lowered) for dual-verify (F-31)."""
        raw = self._explicit_key
        if raw is None:
            try: raw = os.environ.get("SWARM_HITL_LEDGER_KEY", "").encode("utf-8")
            except UnicodeEncodeError: raw = b""
        if isinstance(raw, str):
            try: raw = raw.encode("utf-8")
            except UnicodeEncodeError: raw = b""
        out: list[bytes] = []
        for cand in (raw.strip(), raw, raw.strip().lower(), raw.lower()):
            if cand and len(cand.strip()) >= _MIN_KEY_LEN and not _is_weak_key(cand.strip().lower()) and cand not in out:
                out.append(cand)
        try:
            canon = self._resolve_key_uncached()
        except Exception:
            canon = None  # type: ignore
        if canon is not None and canon not in out:
            out.insert(0, canon)
        return tuple(out) or (self._key(),)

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
            or not _is_hex_digest(mac) or not hmac.compare_digest(mac, expected_mac)
        ):
            raise HitlStoreCorruptError(f"{genesis}: invalid genesis marker (tampered?)")
        return True

    def _check_init_locked(self) -> None:
        init = self._init_path
        if not init.is_file():
            raise HitlStoreCorruptError(f"{self.path}: init marker missing (rollback/truncation?)")
        try:
            obj = json.loads(init.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{init}: unreadable init marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        if (not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
                or type(obj.get("seq")) is not int or obj.get("seq") != 0
                or obj.get("head") != _GENESIS or not _is_hex_digest(mac)
                or not hmac.compare_digest(mac, self._init_mac(0, _GENESIS))):
            raise HitlStoreCorruptError(f"{init}: invalid init marker (tampered?)")

    def _check_external_locked(self, seq: int, head: str) -> None:
        ext = self._external_anchor_path
        if not ext.is_file():
            raise HitlStoreCorruptError(f"{self.path}: external anchor missing (truncation/rollback?)")
        try:
            obj = json.loads(ext.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{ext}: unreadable external anchor ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        parent_dev, parent_ino = self._parent_identity()
        if (not isinstance(obj, dict)
                or set(obj) != {"store", "parent_dev", "parent_ino", "seq", "head", "mac"}
                or obj.get("store") != self._store_id
                or obj.get("parent_dev") != parent_dev or obj.get("parent_ino") != parent_ino
                or obj.get("seq") != seq or obj.get("head") != head
                or not _is_hex_digest(mac)
                or not hmac.compare_digest(mac, self._external_mac(
                    {k: obj.get(k) for k in ("store", "parent_dev", "parent_ino", "seq", "head")}))):
            raise HitlStoreCorruptError(f"{self.path}: chain desynchronised from external anchor (rollback?)")

    def _check_anchor_locked(self, records: list[HitlRecord]) -> None:
        genesis_present = self._check_genesis_marker_locked()
        anchor = self._anchor_path
        if records and not genesis_present:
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
            expected_mac = self._head_mac(len(records), records[-1].hash)
            if (
                not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
                or obj.get("seq") != len(records) or obj.get("head") != records[-1].hash
                or not _is_hex_digest(mac) or not hmac.compare_digest(mac, expected_mac)
            ):
                raise HitlStoreCorruptError(f"{self.path}: chain desynchronised from head anchor (truncation or rewrite?)")
            self._check_init_locked()
            self._check_external_locked(len(records), records[-1].hash)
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
            # F-13: a valid genesis anchor alone is not a fresh store when the
            # surviving external/init/genesis evidence says history existed.
            self._check_external_locked(0, _GENESIS)
            self._check_init_locked()
        elif genesis_present or self._init_path.is_file() or self._generation_path.is_file() \
                or self._external_anchor_path.is_file():
            raise HitlStoreCorruptError(f"{self.path}: empty chain but prior-incarnation sidecar "
                "evidence survives (rollback to genesis?)")
        else:
            # F-28: a pre-existing emptied file with every sidecar deleted is
            # indistinguishable from fresh locally, so fail closed as a
            # possible rollback instead of silently re-bootstrapping. A truly
            # new file is bootstrapped in _locked before this check (head present).
            raise HitlStoreCorruptError(f"{self.path}: empty chain with no anchor evidence "
                "(pre-existing emptied file / all sidecars deleted; rollback?)")

    def _fsync_dir_locked(self) -> None:
        dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _atomic_write_json_locked(self, target: Path, payload: dict[str, Any]) -> None:
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
        data = json.dumps(payload, sort_keys=True) + "\n"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        self._fsync_dir_locked()

    def _write_genesis_marker_locked(self) -> None:
        if self._genesis_path.is_file():
            return
        self._atomic_write_json_locked(
            self._genesis_path, {"seq": 0, "head": _GENESIS, "mac": self._genesis_mac()})

    def _write_head_locked(self, seq: int, head: str) -> None:
        self._atomic_write_json_locked(
            self._anchor_path, {"seq": seq, "head": head, "mac": self._head_mac(seq, head)})

    def _write_anchor_locked(self, record: HitlRecord) -> None:
        self._write_genesis_marker_locked()
        if not self._init_path.is_file():
            self._atomic_write_json_locked(self._init_path,
                                           {"seq": 0, "head": _GENESIS, "mac": self._init_mac(0, _GENESIS)})
        self._ensure_generation_locked()
        self._write_head_locked(record.seq, record.hash)
        self._write_external_anchor_locked(record.seq, record.hash)

    def _generation_locked(self) -> str:
        """Current generation id; a missing/unreadable .gen is the distinct
        sentinel "missing" (never ""), so a marker coerced for a missing
        generation cannot verify once a generation exists (F-15)."""
        try:
            obj = json.loads(self._generation_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return "missing"
        gen = obj.get("gen") if isinstance(obj, dict) else None
        return gen if isinstance(gen, str) and gen else "missing"

    def _ensure_generation_locked(self) -> None:
        if not self._generation_path.is_file():
            self._atomic_write_json_locked(self._generation_path,
                                           {"gen": secrets.token_hex(16)})

    def _pending_mac(self, seq: int, head: str, prev_hash: str, start: int) -> str:
        # F-14/F-15: bind the marker to this store path, parent+file inode and
        # current generation, so a captured marker cannot be transplanted to a
        # sibling store or a prior/next incarnation at the same path.
        parent_dev, parent_ino = self._parent_identity()
        try:
            fst = self.path.stat()
            file_dev, file_ino = fst.st_dev, fst.st_ino
        except OSError:
            file_dev, file_ino = 0, 0
        return _record_hash(
            {"purpose": "hitl-pending", "store": self._store_id, "seq": seq, "head": head,
             "prev_hash": prev_hash, "start": start, "parent_dev": parent_dev,
             "parent_ino": parent_ino, "file_dev": file_dev, "file_ino": file_ino,
             "gen": self._generation_locked()}, self._key())

    def _clear_pending_locked(self) -> None:
        try:
            self._pending_path.unlink(missing_ok=True)
        except TypeError:  # pragma: no cover - very old Python without missing_ok
            if self._pending_path.is_file():
                self._pending_path.unlink()
        self._fsync_dir_locked()

    def _clear_pending_if_intact_locked(self, fh: Any) -> None:
        # F-30: a torn/invalid marker must not brick an otherwise intact,
        # anchor-valid chain — clear it only after full chain+anchor validation.
        fh.seek(0)
        records = _parse(fh.read(), str(self.path), self._key_candidates(), self._authorized_approvers())
        self._check_anchor_locked(records)
        self._clear_pending_locked()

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
            try:
                self._clear_pending_if_intact_locked(fh); return
            except Exception:
                raise HitlStoreCorruptError(f"{pending}: unreadable pending marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        valid_shape = (
            isinstance(obj, dict) and set(obj) == {"seq", "head", "prev_hash", "start", "mac"}
            and type(obj.get("seq")) is int and obj["seq"] >= 1
            and _is_hex_digest(obj.get("head")) and _is_hex_digest(obj.get("prev_hash"))
            and type(obj.get("start")) is int and obj["start"] >= 0
        )
        if not valid_shape or not _is_hex_digest(mac) or not hmac.compare_digest(
                mac, self._pending_mac(obj["seq"], obj["head"], obj["prev_hash"], obj["start"])):
            try:
                self._clear_pending_if_intact_locked(fh); return
            except Exception:
                raise HitlStoreCorruptError(f"{pending}: invalid pending marker (tampered?)")
        fh.seek(0)
        data = fh.read()
        # start must be an exact record boundary (0 or just past a newline)
        # within the file; never truncate mid-line on a forged/de-synced marker.
        if obj["start"] > len(data) or (obj["start"] > 0 and data[obj["start"] - 1:obj["start"]] != b"\n"):
            try:
                self._clear_pending_if_intact_locked(fh); return
            except Exception:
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
        if len(records) > obj["seq"]:
            pass  # F-30: chain already advanced past this stale marker; clear below without re-anchoring
        elif len(records) == obj["seq"] and records[-1].hash == obj["head"] \
                and records[-1].prev_hash == obj["prev_hash"]:
            # F-14: never re-anchor a landed record whose .head lags at seq-1:
            # that is indistinguishable from a rollback-and-replay truncating
            # later history. Only repair external/init when .head already
            # commits to this record (a crash after the head write).
            try:
                head_obj = json.loads(self._anchor_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HitlStoreCorruptError(f"{self._anchor_path}: unreadable head anchor ({exc})") from exc
            if not (isinstance(head_obj, dict) and head_obj.get("seq") == obj["seq"]
                    and head_obj.get("head") == obj["head"] and _is_hex_digest(head_obj.get("mac"))
                    and hmac.compare_digest(head_obj["mac"], self._head_mac(obj["seq"], obj["head"]))):
                raise HitlStoreCorruptError(
                    f"{self.path}: pending record landed but head anchor lags (rollback-and-replay?)")
            # F-27: require the external anchor to already commit exactly to
            # this record (valid MAC, seq and head). Never downgrade/rewrite
            # it here — a lagging/missing/external-behind anchor is fail-closed,
            # so a captured transient trio cannot erase N+1..M.
            self._check_external_locked(obj["seq"], obj["head"])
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
    def _bootstrap_locked(self) -> None:
        # Head first: a crash after it still verifies as an empty chain (the genesis
        # marker is re-planted by the first append), while genesis-only is reserved
        # for rollback detection.
        self._write_head_locked(0, _GENESIS)
        self._write_genesis_marker_locked()
        # F-29: never swallow init/generation/external failures — _check_anchor
        # requires them, so a swallowed failure bricks a store whose creation
        # reported success. Surface a typed E-DEP instead.
        try:
            self._atomic_write_json_locked(self._init_path,
                                           {"seq": 0, "head": _GENESIS, "mac": self._init_mac(0, _GENESIS)})
            if not self._generation_path.is_file():
                self._atomic_write_json_locked(self._generation_path,
                                               {"gen": secrets.token_hex(16)})
            self._write_external_anchor_locked(0, _GENESIS)
        except Exception as exc:
            raise HitlStoreError(ErrorCode.E_DEP,
                f"{self.path}: bootstrap anchor write failed ({exc}); store not created") from exc

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[Any]:
        # Always exclusive: reads may need to bootstrap or resolve a pending append,
        # and a shared lock would let two instances race that state. `exclusive` is
        # retained for call-site compatibility.
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                _fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
            except FileExistsError:
                existed = True
            else:
                os.close(_fd)
                existed = False
            fh = open(self.path, "a+b")  # noqa: SIM115 - flock needs a real fd, held for the block
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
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
                try:
                    os.fchmod(fh.fileno(), 0o600)
                except OSError:
                    pass
                if (
                    fh.tell() == 0
                    and not existed  # F-13: only a file this open created may bootstrap
                    and not self._anchor_path.is_file()
                    and not self._genesis_path.is_file()
                    and not self._pending_path.is_file()
                    and not self._init_path.is_file()
                    and not self._generation_path.is_file()
                    and not self._external_anchor_path.is_file()
                ):
                    self._bootstrap_locked()
                yield fh
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                fh.close()

    def _read_locked(self, fh: Any) -> list[HitlRecord]:
        self._recover_pending_locked(fh)
        fh.seek(0)
        records = _parse(fh.read(), str(self.path), self._key_candidates(), self._authorized_approvers())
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
        _ans_payload = {"kind": "answer", "idempotency_key": idempotency_key,
                        "item_id": item_id, "answer": answer, "approver": approver}
        _store_id = str(self.path.resolve())
        if not any(_proof_matches(approver_proof, cand) for cand in (
                _record_hash({"approver": approver, "purpose": "hitl-approval-token",
                              **_ans_payload, "store": _store_id}, _ck)
                for _ck in self._key_candidates())):  # F-16/F-31: store-bound, dual-verify legacy keys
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
                store=str(self.path.resolve()))
        except UnicodeEncodeError as exc:
            raise HitlStoreError(ErrorCode.E_POLICY,
                "migrator identity/proof cannot be encoded as UTF-8") from exc
        except (AttributeError, TypeError, ValueError) as exc:
            raise _input(f"ledger cannot be bound for migration, nothing appended: {exc}") from exc
        _digest = ledger_content_digest(ledger)
        _store_id2 = str(self.path.resolve())
        if not any(_proof_matches(proof, cand) for cand in (
                _record_hash({"approver": effective, "purpose": _MIGRATOR_PURPOSE,
                              "store": _store_id2, "ledger_digest": _dg}, _ck)
                for _dg in {_digest, _digest[:16]} for _ck in self._key_candidates())):  # F-16/F-31 store-bound + legacy digest/key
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
                    if key in seen or f"migrate:item:{item.id}:{_content_digest(snapshot)[:16]}" in seen:
                        continue  # F-31: legacy 16-char key already migrated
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
                if gates_key not in seen and f"migrate:phase_blockers:{_content_digest(gates)[:16]}" not in seen:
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
