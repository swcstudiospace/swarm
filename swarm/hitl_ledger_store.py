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
``E-CONTRACT``, as does an unterminated final line. A MACed ``<file>.init`` marker planted
at bootstrap is never removed, so deleting the JSONL plus ``.head``/``.genesis``/``.pending``
is detected as rollback rather than first use. Every head advance also rewrites a MACed
external monotonic anchor outside the store directory (``external_anchor_path``, else
``SWARM_HITL_EXTERNAL_ANCHOR_DIR``, else ``$XDG_STATE_HOME/swarm/hitl-anchors/`` keyed by
the resolved store path and bound to the store parent's dev+inode), so deleting the JSONL
plus all sidecars including ``.init``, or restoring seq-0 sidecars beside an emptied JSONL,
is detected as rollback instead of bootstrapping a fresh-history store. Once any local
sidecar or record exists, a missing or stale (parent-recreated) external anchor fails
closed with ``E-CONTRACT`` rather than being ignored, and a lagging external anchor is
never silently repaired on a plain read — pending-append recovery likewise never
advances a lagging anchor; it fails closed unless every anchor already records the
recovery target. (An attacker
who holds the signing key can forge chain and anchors — that key is the trust root and
must stay secret.) The store fails closed (``E-DEP``) when no signing
key of at least 16 bytes — or a known weak/public value — is configured; there is no
unkeyed mode.

Answers additionally require a *known* item (an item record must already exist, so an
answer-only/empty store cannot pre-approve a future item) and an approver from the
configured allowlist (constructor ``authorized_approvers`` or ``SWARM_HITL_APPROVERS``)
who proves identity with a credential: ``approver_proof`` must be a payload-bound,
expiring ``approval_token(signing_key, approver, payload=...)`` over the exact
``{kind, idempotency_key, item_id, answer, approver, store}`` being recorded, where
``store`` is this store's resolved path (an HMAC only a holder of the signing key
— or of a proof issued by one for that payload and store — can produce), so a proof
issued for one store cannot be replayed against another store sharing the key.
A bare static ``approval_token(signing_key, approver)`` is never accepted: observing one
legitimate proof cannot be replayed for a different item, answer, or ledger, and an
expired proof is rejected. Knowing an allowlisted name alone never authorizes a write,
and every record carries a content-bound ``attestation`` recomputed directly from the
signing key on read, so API-forged and file-forged records fail verification.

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
``migrator`` (alias ``approver``) in the same allowlist plus a valid per-call, payload-bound
expiring ``migrator_proof`` over ``{store, ledger_digest}`` for the exact ledger content being
migrated and this store's resolved path (a constructor-bound
``migrator_proof`` is never accepted as a credential, and neither is a bare static token), else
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
import stat as _stat
import tempfile
import threading
import time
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
    "approval_token",
    "approver_token",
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
    # Formerly shipped public test keys: never deployment signing keys.
    b"hitl-ledger-test-ephemeral-key",
    b"test-signing-key-0123456789abcdef",
    b"runtime-signing-key-9f27c1a8b4d64e01",
})
_WEAK_KEY_PREFIXES = (b"test-signing-key", b"dev-insecure-key", b"runtime-signing-key")
# Public deterministic derivations once shipped in tests: their sha256 hexdigests are
# weak deployment keys even though they look like high-entropy secrets.
_WEAK_KEY_SEEDS = (
    b"hitl-ledger-test-ephemeral-key",
    b"runtime-signing-key-9f27c1a8b4d64e01",
    b"test-signing-key-0123456789abcdef",
)
_WEAK_KEY_DIGESTS = frozenset(hashlib.sha256(seed).hexdigest().encode("ascii") for seed in _WEAK_KEY_SEEDS)
_HEXDIGITS = frozenset("0123456789abcdefABCDEF")

_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(key, threading.RLock())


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


_APPROVER_PURPOSE = "hitl-approval-token"
_MIGRATOR_PURPOSE = "hitl-migrator-token"


_PROOF_TTL_SECONDS = 3600


def approval_token(
    signing_key: str | bytes, approver: str, purpose: str = _APPROVER_PURPOSE,
    *, payload: Any = None, expires_at: int | None = None,
) -> str:
    """Credential an authorized approver presents with each answer write.

    Domain-separated by ``purpose``: an approver token never satisfies a migrator
    proof (and vice versa). When ``payload`` is given (the exact answer or ledger
    content digest being authorized) the token is ``"<exp>:<hmac>"`` bound to that
    payload and expiring at ``expires_at`` (default one hour): an observed proof
    cannot be replayed for a different item, answer, or ledger. A payload is
    required: bare static tokens (which look like proofs but bind nothing) are
    no longer minted (F-49).
    """
    key = signing_key.encode("utf-8") if isinstance(signing_key, str) else signing_key
    # Match HitlLedgerStore._key(): strip + lowercase, so a proof minted with the
    # same mixed-case/padded key the store was given verifies (F-40).
    key = key.strip().lower()
    if payload is None and expires_at is None:
        raise ValueError(
            "approval_token requires a payload-bound proof: bare static tokens are no longer minted")
    exp = int(time.time()) + _PROOF_TTL_SECONDS if expires_at is None else int(expires_at)
    mac = _record_hash(
        {"approver": approver.strip(), "purpose": purpose, "payload": payload, "exp": exp}, key)
    return f"{exp}:{mac}"


def approver_token(
    signing_key: str | bytes, approver: str, *, payload: Any = None, expires_at: int | None = None,
) -> str:
    """Approver-purpose proof accepted by ``record_answer`` (see :func:`approval_token`)."""
    return approval_token(signing_key, approver, purpose=_APPROVER_PURPOSE,
                          payload=payload, expires_at=expires_at)


def migrator_token(
    signing_key: str | bytes, migrator: str, *, payload: Any = None, expires_at: int | None = None,
) -> str:
    """Migrator-purpose proof accepted only by ``migrate_ledger``/``migrate_from_json``."""
    return approval_token(signing_key, migrator, purpose=_MIGRATOR_PURPOSE,
                          payload=payload, expires_at=expires_at)


def _attestation(
    key: bytes, actor: str, payload: dict[str, Any], purpose: str = _APPROVER_PURPOSE,
) -> str:
    # Bound directly to the signing key and this record's payload: whoever merely
    # observed a presented proof (or a past record) cannot mint one for new content.
    return _record_hash({"purpose": purpose, "approver": actor, "payload": payload}, key)


def _verify_bound_proof(
    provided: str | None, key: bytes, actor: str, purpose: str, payload: Any,
) -> bool:
    if not provided:
        return False
    try:
        exp_text, sep, mac = provided.strip().partition(":")
        exp = int(exp_text)
        if not sep or exp <= 0 or exp <= int(time.time()) or not _is_hex_digest(mac):
            return False
        expected = _record_hash(
            {"approver": actor.strip(), "purpose": purpose, "payload": payload, "exp": exp}, key)
        return hmac.compare_digest(mac.encode("utf-8"), expected.encode("utf-8"))
    except (TypeError, UnicodeEncodeError, ValueError):
        return False


def _ledger_content_digest(ledger: HitlLedger) -> str:
    snapshots = [_as_dict(item) for item in ledger.items]
    gates = {p: list(v) for p, v in ledger.phase_blockers.items()}
    return _content_digest({"items": snapshots, "phase_blockers": gates})


def _check_attestation(
    obj: dict[str, Any], at: str, signing_key: bytes | None, actor: str, payload: dict[str, Any],
    purpose: str = _APPROVER_PURPOSE,
) -> None:
    if signing_key is None:
        return
    att = obj.get("attestation")
    if not _is_hex_digest(att) or not hmac.compare_digest(
            att, _attestation(signing_key, actor, payload, purpose)):
        raise HitlStoreCorruptError(f"{at}: attestation mismatch (record not credential-bound)")


def _content_digest(payload: Any) -> str:
    # Full 256-bit digest: migrator proofs and migrate: idempotency keys bind
    # exact content, so a 64-bit truncation (birthday ~2^32) must not suffice.
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _parse(
    data: bytes, where: str, key: bytes,
    authorized_approvers: frozenset[str] | None = None,
    store: str | None = None,
) -> list[HitlRecord]:
    # Attestations are bound to the store's resolved path (F-27); callers pass
    # `where` as the store path, so derive it when not given explicitly.
    store_id = store if store is not None else str(Path(where).resolve())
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
            record = _validate_record(obj, at, authorized_approvers, key, store=store_id)
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(
                f"{at}: record contains characters that cannot be encoded as UTF-8") from exc
        # Read-time write invariants (F3/F7/F10): a MAC-valid record must still obey policy.
        if record.kind == "item":
            known_items.add(record.item_id or "")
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
    signing_key: bytes | None = None, store: str | None = None,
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
        _item_att: dict[str, Any] = {
            "kind": "item", "idempotency_key": obj["idempotency_key"],
            "item_id": obj["item_id"], "item": item, "migrator": migrator,
        }
        if store is not None:
            _item_att["store"] = store
        _check_attestation(obj, at, signing_key, migrator, _item_att, purpose=_MIGRATOR_PURPOSE)
        return HitlRecord(**base, item_id=obj["item_id"], item=item, approver=migrator)
    if kind == "gates":
        gates = obj["phase_blockers"]
        if not isinstance(gates, dict) or not all(
            isinstance(k, str) and k and isinstance(v, list) and all(isinstance(x, str) for x in v)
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
        _gates_att: dict[str, Any] = {
            "kind": "gates", "idempotency_key": obj["idempotency_key"],
            "phase_blockers": normalized, "migrator": migrator,
        }
        if store is not None:
            _gates_att["store"] = store
        _check_attestation(obj, at, signing_key, migrator, _gates_att, purpose=_MIGRATOR_PURPOSE)
        return HitlRecord(**base, phase_blockers=normalized, approver=migrator)
    for name in ("item_id", "answer", "approver"):
        value = obj[name]
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise HitlStoreCorruptError(f"{at}: {name} must be a non-empty stripped string")
    if obj["idempotency_key"].startswith("migrate:"):
        raise HitlStoreCorruptError(f"{at}: answer record must not use a reserved migrate: key")
    if authorized_approvers is not None and obj["approver"] not in authorized_approvers:
        raise HitlStoreCorruptError(f"{at}: approver {obj['approver']!r} is not authorized")
    _answer_att: dict[str, Any] = {
        "kind": "answer", "idempotency_key": obj["idempotency_key"],
        "item_id": obj["item_id"], "answer": obj["answer"], "approver": obj["approver"],
    }
    if store is not None:
        _answer_att["store"] = store
    _check_attestation(obj, at, signing_key, obj["approver"], _answer_att)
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
        external_anchor_path: str | Path | None = None,
    ) -> None:
        self.path = Path(path)
        self._explicit_external_anchor_path = (
            Path(external_anchor_path) if external_anchor_path is not None else None)
        # Per-path process lock: serializes same-process instances even without flock.
        self._lock = _process_lock_for(self.path)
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
        if self._explicit_external_anchor_path is not None:
            return self._explicit_external_anchor_path
        digest = hashlib.sha256(str(self.path.resolve()).encode("utf-8", "surrogatepass")).hexdigest()
        env_dir = os.environ.get("SWARM_HITL_EXTERNAL_ANCHOR_DIR")
        if env_dir:
            return Path(env_dir) / f"{digest}.json"
        state_home = os.environ.get("XDG_STATE_HOME")
        base = Path(state_home) if state_home else Path.home() / ".local" / "state"
        return base / "swarm" / "hitl-anchors" / f"{digest}.json"

    def _parent_identity(self) -> tuple[int, int]:
        st = os.stat(self.path.parent)
        return (st.st_dev, st.st_ino)

    def _store_identity(self) -> str:
        return str(self.path.resolve())

    def _external_mac(self, payload: dict[str, Any]) -> str:
        # Bound to the incarnation generation (F-17): restoring a captured .gen
        # over a fresh bootstrap's generation invalidates every anchor MAC.
        return _record_hash(
            {"purpose": "hitl-external-anchor", "gen": self._generation_locked(), **payload},
            self._key())

    def _read_external_anchor_raw_locked(self) -> dict[str, Any] | None:
        anchor = self._external_anchor_path
        if not anchor.is_file():
            return None
        try:
            obj = json.loads(anchor.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{anchor}: unreadable external anchor ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        if (
            not isinstance(obj, dict)
            or set(obj) != {"store", "parent_dev", "parent_ino", "seq", "head", "mac"}
            or not isinstance(obj.get("store"), str)
            or type(obj.get("parent_dev")) is not int or type(obj.get("parent_ino")) is not int
            or type(obj.get("seq")) is not int or obj["seq"] < 0
            or not _is_hex_digest(obj.get("head"))
            or not _is_hex_digest(mac)
        ):
            raise HitlStoreCorruptError(f"{anchor}: invalid external anchor (tampered?)")
        payload = {k: obj[k] for k in ("store", "parent_dev", "parent_ino", "seq", "head")}
        try:
            expected_mac = self._external_mac(payload)
        except UnicodeEncodeError as exc:
            raise HitlStoreCorruptError(f"{anchor}: invalid external anchor (tampered?)") from exc
        if not hmac.compare_digest(mac, expected_mac):
            raise HitlStoreCorruptError(f"{anchor}: invalid external anchor (tampered?)")
        return obj

    def _external_anchor_is_current(self, obj: dict[str, Any]) -> bool:
        if obj["store"] != self._store_identity():
            return False
        try:
            current_parent = self._parent_identity()
        except OSError:
            return False
        return (obj["parent_dev"], obj["parent_ino"]) == current_parent

    def _read_external_anchor_locked(self) -> dict[str, Any] | None:
        obj = self._read_external_anchor_raw_locked()
        if obj is None or not self._external_anchor_is_current(obj):
            return None  # missing, or stale (other store / parent recreated)
        return obj

    def _has_local_sidecar_locked(self) -> bool:
        return (self._init_path.is_file() or self._anchor_path.is_file()
                or self._genesis_path.is_file() or self._generation_path.is_file())

    def _check_external_anchor_locked(self, records: list[HitlRecord]) -> None:
        # Fail closed: once any record or local sidecar exists this store is not a
        # fresh incarnation, so a missing/stale external anchor (deleted file, or a
        # recreated parent directory invalidating its dev+inode binding) is
        # corruption, not a silent pass. A lagging anchor is likewise never
        # repaired here: only pending-append recovery may advance it.
        # Stale-but-present evidence for this store at seq>0 (parent recreated)
        # fails closed even with no records/sidecars at this moment (F-25).
        raw_ext = self._read_external_anchor_raw_locked()
        if (
            raw_ext is not None and raw_ext["store"] == self._store_identity()
            and not self._external_anchor_is_current(raw_ext)
        ):
            raise HitlStoreCorruptError(
                f"{self.path}: external anchor stale for this store at seq {raw_ext['seq']} (rollback?)")
        ext = self._read_external_anchor_locked()
        if ext is None:
            # No genesis-head tolerance (F-9): _write_head_locked writes the
            # external anchor before the local head, so a genesis head always
            # implies a seq-0 external anchor exists; missing means rollback.
            if records or self._has_local_sidecar_locked():
                raise HitlStoreCorruptError(
                    f"{self.path}: external anchor missing or stale (rollback?)")
            return
        expected_seq = len(records)
        expected_head = records[-1].hash if records else _GENESIS
        if (ext["seq"], ext["head"]) == (expected_seq, expected_head):
            return
        raise HitlStoreCorruptError(
            f"{self.path}: chain desynchronised from external anchor (rollback?)")

    def _write_external_anchor_locked(self, seq: int, head: str) -> None:
        # Failures propagate: an append must not return a decision while the
        # external anchor still records the previous seq (the next read would
        # then brick). ``_append_locked`` rolls the record back on failure.
        parent_dev, parent_ino = self._parent_identity()
        payload: dict[str, Any] = {
            "store": str(self.path.resolve()), "parent_dev": parent_dev,
            "parent_ino": parent_ino, "seq": seq, "head": head,
        }
        payload["mac"] = self._external_mac(payload)
        target = self._external_anchor_path
        target.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_json_locked(target, payload)

    def _init_mac(self, seq: int = 0, head: str = _GENESIS) -> str:
        # Store-bound (like _pending_mac/_external_mac): an anchor captured
        # from a sibling store sharing the key must not verify here.
        return _record_hash(
            {"purpose": "hitl-init", "store": self._store_identity(), "seq": seq, "head": head,
             "gen": self._generation_locked()},
            self._key())

    def _read_init_locked(self) -> dict[str, Any] | None:
        init = self._init_path
        if not init.is_file():
            return None
        try:
            obj = json.loads(init.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{init}: unreadable init marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        if (
            not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}
            or type(obj.get("seq")) is not int or obj["seq"] < 0
            or not _is_hex_digest(obj.get("head"))
            or not _is_hex_digest(mac)
            or not hmac.compare_digest(mac, self._init_mac(obj["seq"], obj["head"]))
        ):
            raise HitlStoreCorruptError(f"{init}: invalid init marker (tampered?)")
        return obj

    def _check_recovery_target_locked(
            self, seq: int, head: str, *, allow_init: tuple[int, str] | None = None,
            lagging_ok: tuple[int, str] | None = None,
            allow_missing_external: bool = False) -> None:
        # Never legitimise a rollback on a recovery path: if the external anchor
        # or the monotonic .init marker already records a later/different head,
        # restoring to (seq, head) and re-MACing anchors would erase that record.
        # Lagging evidence is accepted only at exactly ``lagging_ok`` (the
        # target's predecessor): any smaller seq with a divergent head is
        # evidence of a rewritten history the target would erase (F-45).
        raw_ext = self._read_external_anchor_raw_locked()
        ext = raw_ext if (raw_ext is not None and self._external_anchor_is_current(raw_ext)) else None
        if ext is None and not (
            allow_missing_external and seq == 0 and head == _GENESIS
            and not (raw_ext is not None and raw_ext["store"] == self._store_identity()
                     and raw_ext["seq"] > 0)
        ) and (
            self._has_local_sidecar_locked()
            or (raw_ext is not None and raw_ext["store"] == self._store_identity())
        ):
            raise HitlStoreCorruptError(
                f"{self.path}: external anchor missing or stale (rollback?)")
        # A stale anchor for this store (parent recreated) is still evidence:
        # never let recovery to an earlier target overwrite past it.
        evidence = raw_ext if (raw_ext is not None and raw_ext["store"] == self._store_identity()) else ext
        if evidence is not None and (evidence["seq"], evidence["head"]) != (seq, head) \
                and (evidence["seq"], evidence["head"]) != lagging_ok:
            raise HitlStoreCorruptError(
                f"{self.path}: external anchor ahead of recovery target (rollback?)")
        init = self._read_init_locked()
        if init is not None and (init["seq"], init["head"]) == allow_init:
            pass  # the in-flight pending append itself; rolling it back is not erasing a committed record
        elif init is not None and (init["seq"], init["head"]) != (seq, head) \
                and (init["seq"], init["head"]) != lagging_ok:
            raise HitlStoreCorruptError(f"{self.path}: init marker ahead of recovery target (rollback?)")

    def _genesis_mac(self) -> str:
        # Domain-separated from the seq-0 head anchor MAC (same fields, different
        # purpose) so the .genesis contents cannot be copied into .head to make a
        # truncated-to-empty chain verify as a fresh store.
        return _record_hash(
            {"purpose": "genesis", "store": self._store_identity(), "seq": 0, "head": _GENESIS,
             "gen": self._generation_locked()},
            self._key())

    def _head_mac(self, seq: int, head: str) -> str:
        # Store-bound with its own purpose: sibling anchors must not verify
        # cross-store under a shared signing key, nor be copied between the
        # .head/.init/.genesis files of one store.
        return _record_hash(
            {"purpose": "hitl-head", "store": self._store_identity(), "seq": seq, "head": head},
            self._key())

    def _key(self) -> bytes:
        raw = self._explicit_key
        if raw is None:
            env = os.environ.get("SWARM_HITL_LEDGER_KEY") or os.environ.get("SWARM_SIGNING_KEY") or ""
            try:
                raw = env.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise HitlStoreError(ErrorCode.E_DEP, "fail-closed: HITL ledger signing key cannot "
                    "be encoded as UTF-8 (pass signing_key or set "
                    "SWARM_HITL_LEDGER_KEY/SWARM_SIGNING_KEY to a strong secret)") from exc
        stripped = raw.strip()
        lowered = stripped.lower()
        if (not stripped or len(stripped) < _MIN_KEY_LEN or lowered in _WEAK_KEYS
                or lowered in _WEAK_KEY_DIGESTS
                or any(lowered.startswith(p) for p in _WEAK_KEY_PREFIXES)):
            raise HitlStoreError(ErrorCode.E_DEP, "fail-closed: HITL ledger signing key missing, too "
                f"short (<{_MIN_KEY_LEN} bytes), or a known weak/public value "
                "(pass signing_key or set SWARM_HITL_LEDGER_KEY/SWARM_SIGNING_KEY to a strong secret)")
        # Return the exact lowered key that was checked against the weak sets,
        # so the checked identity and the used signing identity are identical
        # for case/whitespace variants (F-26/F-32).
        return lowered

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

    def _check_anchor_locked(self, records: list[HitlRecord]) -> None:
        # Local init/head/genesis verify first; the external check runs last and
        # strictly (no read-time repair of a lagging external anchor).
        init = self._read_init_locked()
        expected_seq = len(records)
        expected_head = records[-1].hash if records else _GENESIS
        if init is not None and (init["seq"], init["head"]) != (expected_seq, expected_head):
            raise HitlStoreCorruptError(
                f"{self.path}: chain desynchronised from init marker (rollback?)")
        if init is None and records:
            raise HitlStoreCorruptError(f"{self.path}: init marker missing for non-empty chain")
        genesis_present = self._check_genesis_marker_locked()
        anchor = self._anchor_path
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
        elif genesis_present:
            raise HitlStoreCorruptError(f"{self.path}: empty chain but genesis marker present and "
                "head anchor missing (rollback to genesis?)")
        else:
            # A pre-existing ledger file with neither sidecar was rolled back to genesis
            # (a genuinely new file is bootstrapped with both in _locked before any read).
            raise HitlStoreCorruptError(f"{self.path}: empty chain but head anchor and genesis "
                "marker both missing (rollback to genesis?)")
        self._check_external_anchor_locked(records)

    def _fsync_dir_locked(self, dir_path: Path | None = None) -> None:
        dir_fd = os.open(str(dir_path if dir_path is not None else self.path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _atomic_write_json_locked(self, target: Path, payload: dict[str, Any]) -> None:
        # mkstemp: unpredictable name, O_EXCL creation, 0600 — a pre-planted symlink
        # at a guessed tmp path is never followed, and same-pid instances never collide.
        data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.tmp.")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._fsync_dir_locked(target.parent)

    def _write_genesis_marker_locked(self) -> None:
        if self._genesis_path.is_file():
            return
        self._atomic_write_json_locked(
            self._genesis_path, {"seq": 0, "head": _GENESIS, "mac": self._genesis_mac()})

    def _write_head_locked(self, seq: int, head: str) -> None:
        # External anchor first (F-47): a crash before the local head lands
        # leaves at most a seq-0 external (re-bootstrappable), never a local
        # head with no external anchor bricking an empty fresh store.
        self._write_external_anchor_locked(seq, head)
        self._atomic_write_json_locked(
            self._anchor_path, {"seq": seq, "head": head, "mac": self._head_mac(seq, head)})

    def _write_init_marker_locked(self, seq: int = 0, head: str = _GENESIS) -> None:
        # Monotonic: rewritten on every anchor advance so an emptied chain beside
        # restored seq-0 sidecars desynchronises from a valid MACed .init.
        self._atomic_write_json_locked(
            self._init_path, {"seq": seq, "head": head, "mac": self._init_mac(seq, head)})

    def _write_anchor_locked(self, record: HitlRecord) -> None:
        self._write_genesis_marker_locked()
        self._write_init_marker_locked(record.seq, record.hash)
        self._write_head_locked(record.seq, record.hash)

    def _generation_mac(self, generation: str) -> str:
        return _record_hash(
            {"purpose": "hitl-generation", "store": self._store_identity(), "gen": generation},
            self._key())

    def _generation_locked(self) -> str:
        # Read-only (F-44): verification must never mint a generation, or a
        # captured .pending could be legitimised by the very call checking it.
        # Missing -> "" (any real pending MAC was computed over a planted gen).
        gen_path = self._generation_path
        if not gen_path.is_file():
            return ""
        try:
            obj = json.loads(gen_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HitlStoreCorruptError(f"{gen_path}: unreadable generation marker ({exc})") from exc
        mac = obj.get("mac") if isinstance(obj, dict) else None
        if (
            not isinstance(obj, dict) or set(obj) != {"gen", "mac"}
            or not isinstance(obj.get("gen"), str) or not obj["gen"]
            or not _is_hex_digest(mac)
            or not hmac.compare_digest(mac, self._generation_mac(obj["gen"]))
        ):
            raise HitlStoreCorruptError(f"{gen_path}: invalid generation marker (tampered?)")
        return obj["gen"]

    def _plant_generation_locked(self, *, rotate: bool = False) -> str:
        # Planted at bootstrap (and before the first append mint for legacy
        # stores), so a marker captured in a previous incarnation at this
        # path cannot verify after reset (F-44). Bootstrap rotates (F-8):
        # a surviving .gen must not legitimise a captured pending marker.
        existing = self._generation_locked()
        if existing and not rotate:
            return existing
        generation = secrets.token_hex(16)
        self._atomic_write_json_locked(
            self._generation_path, {"gen": generation, "mac": self._generation_mac(generation)})
        return generation

    def _pending_mac(self, seq: int, head: str, prev_hash: str, start: int) -> str:
        # Bound to this store's resolved path, parent + data-file identity and
        # incarnation generation: a marker copied from a sibling store, or
        # captured in a previous incarnation of this store at the same path,
        # must not authorise an advance here (F-41).
        # Fail closed (never coerce to gen="" / 0,0): a marker captured in an
        # incarnation where generation was missing or a stat failed must not
        # verify here under the same coerced identity. A legitimate mint always
        # plants generation first (_append_locked) and the data file/parent
        # exist under the lock, so a failure here means tampering or teardown.
        try:
            parent_dev, parent_ino = self._parent_identity()
        except OSError as exc:
            raise HitlStoreCorruptError(
                f"{self.path}: cannot stat store parent for pending MAC ({exc})") from exc
        try:
            file_stat = os.stat(self.path)
            file_dev, file_ino = file_stat.st_dev, file_stat.st_ino
        except OSError as exc:
            raise HitlStoreCorruptError(
                f"{self.path}: cannot stat data file for pending MAC ({exc})") from exc
        generation = self._generation_locked()
        if not generation:
            raise HitlStoreCorruptError(
                f"{self.path}: generation marker missing; refusing to mint or verify a pending MAC")
        return _record_hash(
            {"purpose": "hitl-pending", "store": str(self.path.resolve()), "seq": seq, "head": head,
             "prev_hash": prev_hash, "start": start, "parent_dev": parent_dev,
             "parent_ino": parent_ino, "file_dev": file_dev, "file_ino": file_ino,
             "gen": generation}, self._key())

    def _clear_pending_locked(self) -> None:
        try:
            self._pending_path.unlink(missing_ok=True)
        except TypeError:  # pragma: no cover - very old Python without missing_ok
            if self._pending_path.is_file():
                self._pending_path.unlink()
        self._fsync_dir_locked()

    def _try_check_anchor_locked(self, records: list[HitlRecord]) -> bool:
        try:
            self._check_anchor_locked(records)
        except HitlStoreCorruptError:
            return False
        return True

    def _read_head_anchor_locked(self) -> tuple[int, str] | None:
        anchor = self._anchor_path
        if not anchor.is_file():
            return None
        try:
            obj = json.loads(anchor.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}:
            return None
        seq, head, mac = obj.get("seq"), obj.get("head"), obj.get("mac")
        if type(seq) is not int or seq < 0 or not _is_hex_digest(head) or not _is_hex_digest(mac):
            return None
        if not hmac.compare_digest(mac, self._head_mac(seq, head)):
            return None
        return (seq, head)

    def _anchor_matches_locked(self, records: list[HitlRecord]) -> bool:
        # MAC-verified: a seq/head match without a valid MAC is a forged anchor
        # (e.g. planted after a clean truncation); recovery must never re-MAC it
        # into legitimacy. A genuine one-behind anchor from a crashed append
        # carries a valid MAC for the previous seq and still matches here.
        anchor = self._anchor_path
        if not anchor.is_file():
            return False
        try:
            obj = json.loads(anchor.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(obj, dict) or set(obj) != {"seq", "head", "mac"}:
            return False
        seq = obj.get("seq")
        head = records[-1].hash if records else _GENESIS
        mac = obj.get("mac")
        return (
            type(seq) is int and seq == len(records) and obj.get("head") == head
            and _is_hex_digest(mac) and hmac.compare_digest(mac, self._head_mac(seq, head))
        )

    def _rewrite_anchor_for_locked(self, records: list[HitlRecord]) -> None:
        if records:
            self._write_anchor_locked(records[-1])
        else:
            self._write_init_marker_locked(0, _GENESIS)
            self._write_head_locked(0, _GENESIS)

    def _recover_without_valid_pending_locked(self, fh: Any) -> None:
        """Repair from chain+anchor alone when the pending marker is torn/invalid.

        Only MAC-valid chain bytes are trusted: drop a torn tail past the longest
        prefix the anchor still matches. Never advance a one-behind anchor to a
        fully landed record here — that needs a MAC-valid pending intent bound
        to this store. Anything else stays E-CONTRACT (genuine tamper/truncation).
        """
        fh.seek(0)
        data = fh.read()
        try:
            records = _parse(data, str(self.path), self._key(), self._authorized_approvers())
        except HitlStoreCorruptError:
            # Only the MAC-verified anchor's own (seq, head) can match a prefix,
            # so parse at most that one prefix (O(n)) instead of every boundary.
            anchor = self._read_head_anchor_locked()
            if anchor is None:
                raise HitlStoreCorruptError(
                    f"{self.path}: chain corrupt and pending marker invalid (no repair possible)")
            anchor_seq, anchor_head = anchor
            if anchor_seq == 0:
                self._check_recovery_target_locked(0, _GENESIS)
                # F-48: never truncate a non-empty corrupt file on a seq-0 head
                # alone; require current external evidence at genesis seq 0.
                _ext0 = self._read_external_anchor_locked()
                if _ext0 is None or (_ext0["seq"], _ext0["head"]) != (0, _GENESIS):
                    raise HitlStoreCorruptError(
                        f"{self.path}: external anchor missing for genesis recovery (rollback?)")
                self._check_anchor_locked([])
                fh.truncate(0)
                fh.seek(0)
                fh.flush()
                os.fsync(fh.fileno())
                self._fsync_dir_locked()
                return
            end = 0
            for _ in range(anchor_seq):
                nl = data.find(b"\n", end)
                if nl < 0:
                    break
                end = nl + 1
            else:
                if end < len(data):
                    try:
                        prefix = _parse(data[:end], str(self.path), self._key(),
                                        self._authorized_approvers())
                    except HitlStoreCorruptError:
                        prefix = []
                    if len(prefix) == anchor_seq and prefix[-1].hash == anchor_head:
                        # Anchor MAC-matches the prefix: verify external/init
                        # agree before truncating, never rewrite anchors here.
                        self._check_anchor_locked(prefix)
                        fh.truncate(end)
                        fh.seek(end)
                        fh.flush()
                        os.fsync(fh.fileno())
                        return
            raise HitlStoreCorruptError(
                f"{self.path}: chain corrupt and pending marker invalid (no repair possible)")
        if self._try_check_anchor_locked(records):
            return
        # Never advance anchors to records[-1] here: with no MAC-valid pending
        # intent bound to this store, a one-behind anchor matching records[:-1]
        # may be a transplanted record chained onto a sibling store's head.
        # A genuine crashed append left a MAC-valid pending marker instead.
        if not records and self._anchor_matches_locked([]):
            self._check_recovery_target_locked(0, _GENESIS)
            self._write_init_marker_locked(0, _GENESIS)
            self._write_head_locked(0, _GENESIS)
            return
        raise HitlStoreCorruptError(
            f"{self.path}: chain desynchronised from head anchor and pending marker invalid")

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
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            obj = None
        mac = obj.get("mac") if isinstance(obj, dict) else None
        valid_shape = (
            isinstance(obj, dict) and set(obj) == {"seq", "head", "prev_hash", "start", "mac"}
            and type(obj.get("seq")) is int and obj["seq"] >= 1
            and _is_hex_digest(obj.get("head")) and _is_hex_digest(obj.get("prev_hash"))
            and type(obj.get("start")) is int and obj["start"] >= 0
        )
        try:
            expected_pending_mac = (
                self._pending_mac(obj["seq"], obj["head"], obj["prev_hash"], obj["start"])
                if valid_shape else None)
        except HitlStoreCorruptError:
            expected_pending_mac = None  # e.g. generation marker gone: fail closed below
        if not valid_shape or not _is_hex_digest(mac) or expected_pending_mac is None \
                or not hmac.compare_digest(mac, expected_pending_mac):
            # Torn/forged marker must not brick intact history: repair from the
            # MAC-valid chain + anchor if possible, then drop the marker.
            self._recover_without_valid_pending_locked(fh)
            try:
                self._clear_pending_locked()
            except OSError:
                pass
            return
        fh.seek(0)
        data = fh.read()
        try:
            records = _parse(data, str(self.path), self._key(), self._authorized_approvers())
        except HitlStoreCorruptError:
            # Torn record write: only the pending append's own bytes may be dropped,
            # and only when the prefix before it verifies as a whole chain.
            if len(data) <= obj["start"]:
                raise
            try:
                records = _parse(data[:obj["start"]], str(self.path), self._key(),
                                 self._authorized_approvers())
            except HitlStoreCorruptError:
                raise
            # F-46: fail-closed validation BEFORE any destructive truncate.
            _prefix_head = records[-1].hash if records else _GENESIS
            if len(records) != obj["seq"] - 1 or _prefix_head != obj["prev_hash"]:
                raise HitlStoreCorruptError(
                    f"{self.path}: pending prefix desynchronised from pending append (tampered?)")
            self._check_recovery_target_locked(
                len(records), _prefix_head, allow_init=(obj["seq"], obj["head"]),
                lagging_ok=((len(records) - 1,
                             records[-2].hash if len(records) >= 2 else _GENESIS)
                            if records else None))
            fh.truncate(obj["start"])
            fh.seek(obj["start"])
            fh.flush()
            os.fsync(fh.fileno())
        actual_start = None
        if len(records) >= obj["seq"]:
            _lines = data.split(b"\n")[:-1]
            actual_start = sum(len(line) + 1 for line in _lines[: obj["seq"] - 1])
        if len(records) == obj["seq"] and records[-1].hash == obj["head"] \
                and records[-1].prev_hash == obj["prev_hash"]:
            # The landed record must sit exactly at the marker's start offset in
            # the current file, and init/external anchors may only lag at the
            # previous head (or already be at the target) -- never older (F-41).
            if actual_start != obj["start"]:
                raise HitlStoreCorruptError(
                    f"{self.path}: pending record offset desynchronised from pending append (tampered?)")
            # F-16: never re-anchor a landed record on lagging (seq-1) evidence:
            # restored lagging anchors + a captured pending would silently erase
            # later superseding records. Every anchor must already record the
            # target, so recovery only clears the marker (fail closed otherwise).
            self._check_recovery_target_locked(obj["seq"], obj["head"])
            _allowed = {(obj["seq"], obj["head"])}
            _init = self._read_init_locked()
            if _init is not None and (_init["seq"], _init["head"]) not in _allowed:
                raise HitlStoreCorruptError(
                    f"{self.path}: init marker lagging pending recovery target (rollback?)")
            _raw_ext = self._read_external_anchor_raw_locked()
            if _raw_ext is not None and _raw_ext["store"] == self._store_identity() \
                    and (_raw_ext["seq"], _raw_ext["head"]) not in _allowed:
                raise HitlStoreCorruptError(
                    f"{self.path}: external anchor lagging pending recovery target (rollback?)")
            if not self._anchor_matches_locked(records):
                raise HitlStoreCorruptError(
                    f"{self.path}: head anchor lagging pending recovery target (rollback?)")
            self._write_anchor_locked(records[-1])
        elif len(records) == obj["seq"] - 1 and (
                (records and records[-1].hash == obj["prev_hash"])
                or (not records and obj["prev_hash"] == _GENESIS)):
            self._check_recovery_target_locked(
                len(records), records[-1].hash if records else _GENESIS,
                allow_init=(obj["seq"], obj["head"]),
                lagging_ok=((len(records) - 1,
                             records[-2].hash if len(records) >= 2 else _GENESIS)
                            if records else None))
            if records:
                self._write_anchor_locked(records[-1])
            else:
                self._write_init_marker_locked(0, _GENESIS)
                self._write_head_locked(0, _GENESIS)
        elif len(records) >= obj["seq"] and records[obj["seq"] - 1].hash == obj["head"] \
                and records[obj["seq"] - 1].prev_hash == obj["prev_hash"] \
                and self._try_check_anchor_locked(records):
            # Stale/replayed marker only for this exact record, already landed
            # and advanced past; a divergent pending intent fails closed (F-24).
            pass
        else:
            raise HitlStoreCorruptError(
                f"{self.path}: chain desynchronised from pending append (tampered?)")
        try:
            self._clear_pending_locked()
        except OSError:
            pass  # idempotent: the next locked read re-resolves the same marker

    # -- locking / IO primitives (join_ledger pattern: flock the data file itself) --
    def _bootstrap_locked(self) -> None:
        # Head first (external before local, F-47): a crash after it still
        # verifies as an empty chain (the genesis marker is re-planted by the
        # first append), while genesis-only is reserved for rollback detection.
        # Generation first, rotated (F-8/F-17/F-44): every anchor MAC below is
        # bound to it, so restoring a captured .gen after bootstrap invalidates
        # the anchors instead of re-legitimising a captured pending marker.
        self._plant_generation_locked(rotate=True)
        self._write_head_locked(0, _GENESIS)
        self._write_genesis_marker_locked()
        # A crash before .init lands still verifies (empty genesis chain,
        # no history lost); once any append lands, _write_anchor_locked plants it.
        self._write_init_marker_locked()

    def _data_file_linked_locked(self, fh: Any) -> bool:
        try:
            path_stat = os.lstat(self.path)  # lstat: a symlink's own inode never matches the fd
        except OSError:
            return False
        if _stat.S_ISLNK(path_stat.st_mode):
            return False
        fh_stat = os.fstat(fh.fileno())
        return (path_stat.st_dev, path_stat.st_ino) == (fh_stat.st_dev, fh_stat.st_ino)

    def _ensure_data_file_linked_locked(self, fh: Any) -> None:
        # The flock guards the opened inode, not the pathname: if the JSONL was
        # unlinked mid-operation, sidecar writes by pathname would advance anchors
        # for a chain that no longer exists at the path. Resurrect the same inode
        # at the path when it is merely unlinked; a replaced path is corruption.
        if self._data_file_linked_locked(fh):
            return
        try:
            os.stat(self.path)
        except FileNotFoundError:
            try:
                os.link(f"/proc/self/fd/{fh.fileno()}", self.path)
                self._fsync_dir_locked()
                if self._data_file_linked_locked(fh):
                    return
            except OSError:
                pass
        raise HitlStoreCorruptError(
            f"{self.path}: data file unlinked or replaced during locked operation")

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[Any]:
        # Always exclusive: reads may need to bootstrap or resolve a pending append,
        # and a shared lock would let two instances race that state. `exclusive` is
        # retained for call-site compatibility.
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path_stat = os.lstat(self.path)
            except FileNotFoundError:
                path_stat = None
            if path_stat is not None and _stat.S_ISLNK(path_stat.st_mode):
                raise HitlStoreCorruptError(f"{self.path}: data file is a symlink (refusing to follow)")
            flags = os.O_RDWR | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW  # atomic: a pre-planted symlink fails with ELOOP
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            try:
                fh = os.fdopen(os.open(str(self.path), flags, 0o600), "a+b")
            except OSError as exc:
                raise HitlStoreCorruptError(
                    f"{self.path}: cannot open data file without following symlinks ({exc})") from exc
            try:
                # Tighten before locking/reading: a pre-existing world-readable
                # file must not stay readable while we wait for the flock.
                if hasattr(os, "fchmod"):
                    os.fchmod(fh.fileno(), 0o600)
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                self._ensure_data_file_linked_locked(fh)
                fh.seek(0, 2)
                if (
                    fh.tell() == 0
                    and not self._anchor_path.is_file()
                    and not self._genesis_path.is_file()
                    and not self._pending_path.is_file()
                    and not self._init_path.is_file()
                    and not self._generation_path.is_file()
                ):
                    # Raw (not current-only) read: a stale seq>0 anchor whose
                    # parent was recreated must fail closed here, not be
                    # overwritten by bootstrapping a fresh genesis store.
                    ext = self._read_external_anchor_raw_locked()
                    if ext is not None and not (
                        ext["store"] == self._store_identity()
                        and ext["seq"] == 0 and ext["head"] == _GENESIS
                        and self._external_anchor_is_current(ext)
                    ) and (
                        ext["store"] == self._store_identity()
                        or not (ext["seq"] == 0 and ext["head"] == _GENESIS)
                    ):
                        raise HitlStoreCorruptError(
                            f"{self.path}: store erased but external anchor records seq "
                            f"{ext['seq']} (rollback?)")
                    self._bootstrap_locked()
                try:
                    yield fh
                except BaseException:
                    raise
                else:
                    self._ensure_data_file_linked_locked(fh)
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
        seq = len(records) + 1
        prev_hash = records[-1].hash if records else _GENESIS
        body = {"seq": seq, "prev_hash": prev_hash, **payload}
        try:
            obj = {**body, "hash": _record_hash(body, self._key())}
            # Validate before any byte is written: a rejected payload must leave no trace.
            record = _validate_record(obj, f"{self.path}:{seq}", self._authorized_approvers(), self._key(),
                                      store=self._store_identity())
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
            self._plant_generation_locked()  # before any pending mint (F-44)
            self._atomic_write_json_locked(self._pending_path, {
                "seq": seq, "head": record.hash, "prev_hash": prev_hash, "start": start,
                "mac": self._pending_mac(seq, record.hash, prev_hash, start)})
            fh.write((json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
            self._ensure_data_file_linked_locked(fh)
            if created:
                self._fsync_dir_locked()
            records.append(record)
            appended = True
            self._write_anchor_locked(record)
            self._ensure_data_file_linked_locked(fh)
            try:
                self._clear_pending_locked()
            except OSError:
                pass  # anchor already committed; next locked read clears the marker
        except BaseException:
            # Truncate the failed append and restore the previous anchor (the anchor
            # replace may already have landed before a dir-fsync failure). Best
            # effort: any leftover is resolved by pending recovery on the next read.
            truncated = True
            try:
                fh.truncate(start)
                fh.seek(start)
                fh.flush()
                os.fsync(fh.fileno())
            except OSError:
                truncated = False
            if appended and records and records[-1] is record:
                records.pop()
            restored = truncated
            try:
                if records:
                    self._write_anchor_locked(records[-1])
                else:
                    # Init first: _write_anchor_locked already advanced it to
                    # seq 1, and it must return to genesis even if the head /
                    # external rewrite below then fails (pending recovery would
                    # otherwise find init desynchronised from the empty chain).
                    self._write_init_marker_locked(0, _GENESIS)
                    self._write_head_locked(0, _GENESIS)
            except Exception:
                restored = False
            # Only clear the intent marker once truncate+anchor-restore landed;
            # otherwise leave it so the next locked read recovers instead of bricking.
            if restored:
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
        if idempotency_key.startswith("migrate:"):
            raise _input(f"idempotency key {idempotency_key!r} is reserved for migration records")
        if approver not in self._authorized_approvers():
            raise HitlStoreError(ErrorCode.E_POLICY,
                f"approver {approver!r} is not in the configured authorized-approver allowlist")
        att_payload = {"kind": "answer", "idempotency_key": idempotency_key,
                       "item_id": item_id, "answer": answer, "approver": approver}
        proof_payload = {**att_payload, "store": self._store_identity()}
        if not _verify_bound_proof(approver_proof, self._key(), approver, _APPROVER_PURPOSE, proof_payload):
            raise HitlStoreError(ErrorCode.E_POLICY,
                f"approver {approver!r} must present a valid payload-bound approval_token proof")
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
                return _decision_from_record(answer_winner, already=True)
            latest_snap = next(
                (r for r in reversed(records) if r.kind == "item" and r.item_id == item_id), None)
            if latest_snap is not None and latest_snap.item is not None \
                    and latest_snap.item.get("status") == "ANSWERED":
                if str(latest_snap.item.get("answer") or "") != answer:
                    raise HitlStoreError(ErrorCode.E_POLICY,
                        f"item {item_id!r} already decided by a migration snapshot; "
                        "a differing answer conflicts with the recorded decision")
                return _decision_from_record(latest_snap, already=True)
            known_items = {r.item_id for r in records if r.kind == "item"}
            if item_id not in known_items:
                raise _input(f"unknown HITL item {item_id!r} (migrate the ledger before answering)")
            att_payload = {"kind": "answer", "idempotency_key": idempotency_key,
                           "item_id": item_id, "answer": answer, "approver": approver}
            record = self._append_locked(fh, records, {**att_payload,
                "attestation": _attestation(self._key(), approver,
                                            {**att_payload, "store": self._store_identity()})})
            return _decision_from_record(record, already=False)

    @staticmethod
    def _winner_locked(records: list[HitlRecord], item_id: str) -> HitlDecision | None:
        return HitlLedgerStore._winners(records).get(item_id)

    def migrate_ledger(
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
        # Per-call proof only: a constructor-bound proof must never authorize a later
        # caller on a long-lived store (unlike the migrator identity, which merely
        # names whose per-call proof is required).
        try:
            ledger_digest = _ledger_content_digest(ledger)
        except (AttributeError, TypeError, UnicodeEncodeError, ValueError) as exc:
            raise _input(f"invalid ledger for migration, nothing appended: {exc}") from exc
        if not _verify_bound_proof(migrator_proof, self._key(), effective, _MIGRATOR_PURPOSE,
                                   {"store": self._store_identity(), "ledger_digest": ledger_digest}):
            raise HitlStoreError(ErrorCode.E_POLICY,
                "migrate_ledger requires a valid payload-bound migrator proof for this ledger content")
        try:
            ids = [item.id for item in ledger.items]
            invalid_ids = any(not i for i in ids) or len(set(ids)) != len(ids)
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
                               "attestation": _attestation(
                                   self._key(), effective,
                                   {**att_payload, "store": self._store_identity()},
                                   purpose=_MIGRATOR_PURPOSE)}
                    at = f"{self.path}:{len(records) + len(pending) + 1}"
                    _validate_record({"seq": len(records) + len(pending) + 1,
                                      "prev_hash": _GENESIS, "hash": "0" * 64, **payload},
                                     at, self._authorized_approvers(), self._key(),
                                     store=self._store_identity())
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
                        "attestation": _attestation(
                            self._key(), effective,
                            {**gates_att, "store": self._store_identity()},
                            purpose=_MIGRATOR_PURPOSE)}
                    at = f"{self.path}:{len(records) + len(pending) + 1}"
                    _validate_record({"seq": len(records) + len(pending) + 1,
                                      "prev_hash": _GENESIS, "hash": "0" * 64, **gates_payload},
                                     at, self._authorized_approvers(), self._key(),
                                     store=self._store_identity())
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
