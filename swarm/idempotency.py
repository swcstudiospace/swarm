"""File-backed idempotency store for side-effecting calls.

A caller supplies a key (for example an Omp job id) and a fingerprint of the request. The first
``reserve`` claims the key (status ``in_progress``); repeats with the same fingerprint get the
existing record back instead of executing again, and a different fingerprint on the same key is a
typed ``E-INPUT`` refusal. Records persist as one JSON file written atomically, so a process
restart keeps completed results and never repeats a completed side effect.

The store is thread-safe: concurrent ``reserve`` calls on one key yield exactly one ``claimed``.

The store fails closed on corruption: any malformed entry (a non-object record, an unknown
status, or a non-numeric timestamp) raises ``E-INTERNAL`` on load instead of silently dropping
the record, because dropping a ``done`` record would let a later ``reserve`` re-execute a
completed side effect.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError

__all__ = [
    "derive_child_key","IdempotencyRecord", "IdempotencyStore"]

_STATUSES = frozenset({"in_progress", "done", "failed"})


@dataclass
class IdempotencyRecord:
    """One persisted idempotency entry."""

    key: str
    status: str
    fingerprint: str
    result: str | None
    error: str | None
    created_at: float
    updated_at: float


class IdempotencyStore:
    """Thread-safe, file-backed idempotency records keyed by caller-supplied key."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._records: dict[str, IdempotencyRecord] = {}
        self._load()

    @property
    def path(self) -> Path:
        """The JSON file backing this store."""
        return self._path

    def _load(self) -> None:
        if not self._path.exists():
            return
        raw = self._path.read_text(encoding="utf-8")
        if not raw.strip():
            return
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"idempotency store is corrupt: {exc}") from exc
        if not isinstance(payload, dict):
            raise SwarmError(ErrorCode.E_INTERNAL, "idempotency store must be a JSON object")
        records = payload.get("records", {})
        if not isinstance(records, dict):
            raise SwarmError(ErrorCode.E_INTERNAL, "idempotency store records must be an object")
        for key, entry in records.items():
            corrupt = f"idempotency store is corrupt: record {key!r}"
            if not isinstance(entry, dict):
                raise SwarmError(ErrorCode.E_INTERNAL, corrupt)
            status = entry.get("status")
            if not isinstance(status, str) or status not in _STATUSES:
                raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: unknown status {status!r}")
            fingerprint = entry.get("fingerprint")
            if not isinstance(fingerprint, str):
                raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: fingerprint must be a string")
            record_key = entry.get("key", key)
            if not isinstance(record_key, str):
                raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: key must be a string")
            result = entry.get("result")
            if result is not None and not isinstance(result, str):
                raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: result must be a string or null")
            error = entry.get("error")
            if error is not None and not isinstance(error, str):
                raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: error must be a string or null")

            def _timestamp(field: str) -> float:
                value = entry.get(field)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise SwarmError(ErrorCode.E_INTERNAL, f"{corrupt}: {field} must be a number")
                return float(value)

            self._records[str(key)] = IdempotencyRecord(
                key=record_key,
                status=status,
                fingerprint=fingerprint,
                result=result,
                error=error,
                created_at=_timestamp("created_at"),
                updated_at=_timestamp("updated_at"),
            )

    def _save(self) -> None:
        payload: dict[str, object] = {
            "version": 1,
            "records": {
                key: {
                    "key": record.key,
                    "status": record.status,
                    "fingerprint": record.fingerprint,
                    "result": record.result,
                    "error": record.error,
                    "created_at": record.created_at,
                    "updated_at": record.updated_at,
                }
                for key, record in sorted(self._records.items())
            },
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._path, json.dumps(payload, indent=2) + "\n")

    @staticmethod
    def _require_key(key: str) -> str:
        if not isinstance(key, str) or not key.strip():
            raise SwarmError(
                ErrorCode.E_INPUT,
                "idempotency key is required for side-effecting calls",
                field="key",
            )
        return key

    def reserve(self, key: str, *, fingerprint: str) -> tuple[str, IdempotencyRecord]:
        """Claim `key` for side-effecting work, or return the existing record.

        Returns ``("claimed", record)`` for a new key and ``("existing", record)`` when the key is
        already present with the same fingerprint. A different fingerprint raises ``E-INPUT``.
        """
        cleaned = self._require_key(key)
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise SwarmError(ErrorCode.E_INPUT, "idempotency fingerprint is required", field="fingerprint")
        with self._lock:
            existing = self._records.get(cleaned)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    raise SwarmError(
                        ErrorCode.E_INPUT,
                        f"idempotency key {cleaned!r} was already used with a different fingerprint",
                        key=cleaned,
                    )
                return "existing", IdempotencyRecord(**vars(existing))
            now = time.time()
            record = IdempotencyRecord(
                key=cleaned,
                status="in_progress",
                fingerprint=fingerprint,
                result=None,
                error=None,
                created_at=now,
                updated_at=now,
            )
            self._records[cleaned] = record
            try:
                self._save()
            except BaseException:
                del self._records[cleaned]
                raise
            return "claimed", IdempotencyRecord(**vars(record))

    def complete(self, key: str, result: str) -> IdempotencyRecord:
        """Mark `key` done with `result` and persist it."""
        return self._finish(key, "done", result=result, error=None)

    def fail(self, key: str, error: str) -> IdempotencyRecord:
        """Mark `key` failed with `error` and persist it."""
        return self._finish(key, "failed", result=None, error=error)

    def _finish(self, key: str, status: str, *, result: str | None, error: str | None) -> IdempotencyRecord:
        cleaned = self._require_key(key)
        with self._lock:
            existing = self._records.get(cleaned)
            if existing is None:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown idempotency key {cleaned!r}", key=cleaned)
            updated = IdempotencyRecord(
                key=existing.key,
                status=status,
                fingerprint=existing.fingerprint,
                result=result,
                error=error,
                created_at=existing.created_at,
                updated_at=time.time(),
            )
            self._records[cleaned] = updated
            try:
                self._save()
            except BaseException:
                self._records[cleaned] = existing
                raise
            return IdempotencyRecord(**vars(updated))

    def get(self, key: str) -> IdempotencyRecord | None:
        """Return the record for `key`, or None."""
        with self._lock:
            record = self._records.get(key)
            return IdempotencyRecord(**vars(record)) if record is not None else None

    def keys(self) -> list[str]:
        """Every stored key, sorted."""
        with self._lock:
            return sorted(self._records)


def derive_child_key(parent_key: str, phase_step: str, subtask_index: int) -> str:
    """Derive a deterministic child idempotency key from parent key, phase-step and subtask index.

    Attempt numbers are intentionally excluded: a retried attempt of the same subtask reuses the
    same key and therefore replays the recorded effect instead of producing a second one.
    """
    parent = IdempotencyStore._require_key(parent_key)
    if not isinstance(phase_step, str) or not phase_step.strip():
        raise SwarmError(ErrorCode.E_INPUT, "phase_step is required", field="phase_step")
    if (
        isinstance(subtask_index, bool)
        or not isinstance(subtask_index, int)
        or subtask_index < 0
    ):
        raise SwarmError(
            ErrorCode.E_INPUT, "subtask_index must be a non-negative integer", field="subtask_index"
        )
    material = json.dumps(
        {"parent": parent, "phase_step": phase_step.strip(), "subtask_index": subtask_index},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "child-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
