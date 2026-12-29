"""Tracker sync state machine: phase content -> fixture-only upserts with conflict safety.

States: PENDING, SYNCED, CONFLICT, FAILED, SKIPPED_UNAVAILABLE. Fixture transports (`fake://`)
may write through idempotency-keyed create/update; any live base URL performs zero calls and
every record is SKIPPED_UNAVAILABLE naming BLOCKED-ON-HITL-06 (the safe default while HITL-06 is
unanswered). A remote edit that differs from the last synced base becomes CONFLICT and is never
overwritten. Transient failures (429/5xx/offline) behind the circuit breaker and bulkhead leave
records PENDING, persisted so the next run (or a restart) retries idempotently. Secrets from the
token env var are redacted from every persisted field and error.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from functools import reduce
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Protocol

from .atomic_file import write_text_atomic
from .bulkhead import BulkheadRegistry
from .circuit_breaker import CircuitBreaker
from .errors import ErrorCode, SwarmError
from .phase_content import ContentSnapshot, PhaseRecord, PhaseStep
from .continuum import kernel

__all__ = [
    "SyncIntent",
    "SyncRecord",
    "SyncReport",
    "SyncState",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "TrackerSync",
    "TrackerTransport",
    "content_fingerprint",
    "redact",
    "remote_id_for",
]

_RETRYABLE = frozenset({ErrorCode.E_CAPACITY, ErrorCode.E_TIMEOUT, ErrorCode.E_DEP})


class SyncState(str, Enum):
    """State of one tracker sync record."""

    PENDING = "pending"
    SYNCED = "synced"
    CONFLICT = "conflict"
    FAILED = "failed"
    SKIPPED_UNAVAILABLE = "skipped_unavailable"


#: The pinned Loop Contract table for this state machine
#: (``swarm.tracker-sync`` v1, state-successors): every non-self edge.
#: ``sync()`` recomputes each record per pass from its previously
#: persisted state, and every outcome below is reachable from every
#: prior state — read-fail → pending/failed, remote-equal → synced,
#: remote-differs → conflict, dry-run → pending (unpersisted),
#: write-ok → synced, write-fail → pending/failed, live-blocked →
#: skipped_unavailable. Self-loops are absent: an unchanged state is
#: not a transition (the workbook precedent) and emits nothing.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    state.value: tuple(other.value for other in SyncState if other is not state)
    for state in SyncState
}

#: No state is terminal: every record is re-driven by the next pass.
TERMINAL_STATES: frozenset[SyncState] = frozenset()


class TrackerTransport(Protocol):
    """Transport shape used by :class:`TrackerSync` (satisfied by ``FakeTrackerAdapter``)."""

    base_url: str

    def get(self, fake_id: str) -> dict[str, Any] | None: ...

    def create_or_return(
        self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...

    def update(
        self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class SyncIntent:
    """One external tracker item derived from the phase content snapshot."""

    external_id: str
    kind: str
    phase_id: str
    step_key: str | None
    title: str
    body: str


@dataclass
class SyncRecord:
    """Persisted state of one sync intent."""

    external_id: str
    kind: str
    phase_id: str
    step_key: str | None
    title: str
    body: str
    state: SyncState
    local_fingerprint: str
    remote_fingerprint: str | None
    base_fingerprint: str | None
    remote_id: str | None
    error: str | None
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "external_id": self.external_id,
            "kind": self.kind,
            "phase_id": self.phase_id,
            "step_key": self.step_key,
            "title": self.title,
            "body": self.body,
            "state": self.state.value,
            "local_fingerprint": self.local_fingerprint,
            "remote_fingerprint": self.remote_fingerprint,
            "base_fingerprint": self.base_fingerprint,
            "remote_id": self.remote_id,
            "error": self.error,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SyncRecord:
        def _str(field: str, *, optional: bool = False) -> str | None:
            value = raw.get(field)
            if value is None and optional:
                return None
            if not isinstance(value, str):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync state: field {field!r} must be a string")
            return value

        state_raw = raw.get("state")
        try:
            state = SyncState(str(state_raw))
        except ValueError as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync state: unknown state {state_raw!r}") from exc
        kind = _str("kind")
        phase_id = _str("phase_id")
        local_fp = _str("local_fingerprint")
        assert kind is not None and phase_id is not None and local_fp is not None
        return cls(
            external_id=_str("external_id") or "",
            kind=kind,
            phase_id=phase_id,
            step_key=_str("step_key", optional=True),
            title=_str("title") or "",
            body=_str("body") or "",
            state=state,
            local_fingerprint=local_fp,
            remote_fingerprint=_str("remote_fingerprint", optional=True),
            base_fingerprint=_str("base_fingerprint", optional=True),
            remote_id=_str("remote_id", optional=True),
            error=_str("error", optional=True),
            updated_at=_str("updated_at") or "",
        )


@dataclass
class SyncReport:
    """Outcome of one sync run."""

    records: list[SyncRecord]
    counts: dict[str, int]
    conflicts: list[str]
    blocked_on_hitl06: bool


def content_fingerprint(title: str, body: str) -> str:
    """Deterministic fingerprint of a tracker item's title and body."""
    canonical = json.dumps({"title": title, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def remote_id_for(external_id: str) -> str:
    """Deterministic fixture remote id for a stable external id."""
    return "fix-" + hashlib.sha256(external_id.encode("utf-8")).hexdigest()[:16]


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret in `text` with ``[redacted]`` (longest first)."""
    return reduce(
        lambda output, secret: output.replace(secret, "[redacted]"),
        sorted({s for s in secrets if s}, key=len, reverse=True),
        text,
    )


def _intents(snapshot: ContentSnapshot) -> list[SyncIntent]:
    return [
        intent
        for phase in snapshot.phases
        for intent in (_phase_intent(phase), *(_step_intent(phase, step) for step in phase.steps))
    ]


def _phase_intent(phase: PhaseRecord) -> SyncIntent:
    return SyncIntent(
        external_id=f"phase:{phase.phase_id}",
        kind="parent",
        phase_id=phase.phase_id,
        step_key=None,
        title=phase.title,
        body=phase.goal,
    )


def _step_intent(phase: PhaseRecord, step: PhaseStep) -> SyncIntent:
    return SyncIntent(
        external_id=f"phase:{phase.phase_id}:step:{step.key}",
        kind="sub",
        phase_id=phase.phase_id,
        step_key=step.key,
        title=step.title,
        body=step.detail,
    )


def _remote_fingerprint(record: dict[str, Any] | None) -> str | None:
    if record is None:
        return None
    body = record.get("body")
    if not isinstance(body, dict):
        return None
    title = body.get("title", "")
    text = body.get("body", "")
    if not isinstance(title, str) or not isinstance(text, str):
        return None
    return content_fingerprint(title, text)


class TrackerSync:
    """Fixture-only tracker sync engine with conflict detection and resilient persistence."""

    def __init__(
        self,
        snapshot: ContentSnapshot,
        *,
        state_path: Path,
        mapping_path: Path,
        tracker: TrackerTransport,
        circuit: CircuitBreaker | None = None,
        bulkhead_registry: BulkheadRegistry | None = None,
        token_env: str = "SWARM_TRACKER_TOKEN",
        secrets: Iterable[str] = (),
        bulkhead_name: str = "tracker",
        circuit_key: str = "tracker",
    ) -> None:
        self._snapshot = snapshot
        self._state_path = state_path
        self._mapping_path = mapping_path
        self._tracker = tracker
        self._circuit = circuit
        self._bulkheads = bulkhead_registry
        self._bulkhead_name = bulkhead_name
        self._circuit_key = circuit_key
        token = os.environ.get(token_env, "")
        self._secrets: list[str] = [item for item in [*secrets, token] if item]
        self._records: dict[str, SyncRecord] = {}
        self._mapping: dict[str, dict[str, Any]] = {}
        self._load()

    def _redacted(self, text: str) -> str:
        return redact(text, self._secrets)

    def _load(self) -> None:
        if self._state_path.exists():
            try:
                raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync state {self._state_path}: {exc}") from exc
            if not isinstance(raw, dict) or not isinstance(raw.get("records"), dict):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync state {self._state_path}: missing records map")

            def load_record(key: Any, value: Any) -> None:
                if not isinstance(key, str) or not isinstance(value, dict):
                    raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync state {self._state_path}: bad record {key!r}")
                self._records[key] = SyncRecord.from_dict(value)

            kernel.each_star(load_record, raw["records"].items())
        if self._mapping_path.exists():
            try:
                raw = json.loads(self._mapping_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync mapping {self._mapping_path}: {exc}") from exc
            if not isinstance(raw, dict) or not isinstance(raw.get("external"), dict):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync mapping {self._mapping_path}: missing external map")

            def load_mapping_entry(key: Any, value: Any) -> None:
                if not isinstance(key, str) or not isinstance(value, dict):
                    raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt sync mapping {self._mapping_path}: bad entry {key!r}")
                self._mapping[key] = dict(value)

            kernel.each_star(load_mapping_entry, raw["external"].items())

    def _commit_records(self, records: dict[str, SyncRecord], *, persist: bool) -> None:
        """The single writer for sync records (U8): validate every
        edge against the pinned ``TRANSITIONS`` table fail-closed,
        adopt the candidate records, persist, then emit one F1
        envelope per entry (frm=None) or state change. An illegal
        candidate (unknown state, unlisted edge) raises E-CONTRACT
        before anything is adopted or written — there is no direct
        ``self._records =`` / ``_save()`` path around this fence.
        ``persist=False`` (dry-run) validates and adopts in memory
        only: nothing is written and nothing is emitted, preserving
        the pre-existing dry-run semantics."""
        unknown = next(((ext, record) for ext, record in records.items() if not isinstance(record.state, SyncState)), None)
        if unknown is not None:
            ext, record = unknown
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"tracker-sync record {ext!r} names unknown state {record.state!r}",
                field="state",
            )
        previous_records = self._records
        illegal = next(
            (
                (ext, previous, record)
                for ext, record in records.items()
                if (previous := previous_records.get(ext)) is not None
                and previous.state is not record.state
                and record.state.value not in TRANSITIONS[previous.state.value]
            ),
            None,
        )
        if illegal is not None:
            ext, previous, record = illegal
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"illegal tracker-sync transition {previous.state.value} -> "
                f"{record.state.value} for {ext!r}",
                field="state",
            )
        self._records = records
        if not persist:
            return
        try:
            self._save()
        except Exception:
            # Roll back adoption: in-memory state must not diverge
            # from persisted state on a save failure, or the next
            # sync() would compute transitions from never-persisted
            # states (wrong frm values).
            self._records = previous_records
            raise
        from . import loop_contract  # lazy: emission helpers stay out of import time

        def emit_changed(ext: str) -> None:
            record = records[ext]
            previous = previous_records.get(ext)
            if previous is not None and previous.state is record.state:
                return
            try:
                loop_contract.emit_transition(
                    table="swarm.tracker-sync", entity_kind="tracker-sync", entity_id=ext,
                    frm=previous.state.value if previous is not None else None,
                    to=record.state.value,
                    guards=("fsm.fail-closed",) if previous is not None else (),
                    state_dir=self._state_path.parent,
                )
            except Exception:  # noqa: BLE001 - post-commit audit is fail-open (drop already counted); continue remaining records
                return

        kernel.each(emit_changed, sorted(records))

    def _save(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._mapping_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "version": 1,
            "records": {key: self._records[key].to_dict() for key in sorted(self._records)},
        }
        mapping = {"version": 1, "external": {key: self._mapping[key] for key in sorted(self._mapping)}}
        write_text_atomic(self._state_path, json.dumps(state, sort_keys=True, indent=2) + "\n")
        write_text_atomic(self._mapping_path, json.dumps(mapping, sort_keys=True, indent=2) + "\n")

    @staticmethod
    def _report(records: dict[str, SyncRecord], conflicts: list[str], blocked: bool) -> SyncReport:
        ordered = [records[key] for key in sorted(records)]
        counter: Counter[str] = Counter(record.state.value for record in ordered)
        counts = {state.value: int(counter.get(state.value, 0)) for state in SyncState}
        return SyncReport(
            records=ordered,
            counts=counts,
            conflicts=sorted(conflicts),
            blocked_on_hitl06=blocked,
        )

    def _blocked_records(self, intents: list[SyncIntent], stamp: str) -> dict[str, SyncRecord]:
        def blocked(intent: SyncIntent) -> SyncRecord:
            local_fp = content_fingerprint(intent.title, intent.body)
            previous = self._records.get(intent.external_id)
            return SyncRecord(
                external_id=intent.external_id,
                kind=intent.kind,
                phase_id=intent.phase_id,
                step_key=intent.step_key,
                title=intent.title,
                body=intent.body,
                state=SyncState.SKIPPED_UNAVAILABLE,
                local_fingerprint=local_fp,
                remote_fingerprint=None,
                base_fingerprint=previous.base_fingerprint if previous else None,
                remote_id=previous.remote_id if previous else None,
                error="BLOCKED-ON-HITL-06: live tracker writes are blocked until HITL-06 is answered",
                updated_at=stamp,
            )

        return {intent.external_id: blocked(intent) for intent in intents}

    def _write_remote(
        self,
        intent: SyncIntent,
        remote_record: dict[str, Any] | None,
        remote_id: str,
        local_fp: str,
    ) -> None:
        body = {
            "title": intent.title,
            "body": intent.body,
            "status_fake": "open",
            "provenance": intent.external_id,
        }
        if remote_record is None:
            self._tracker.create_or_return(
                idempotency_key=intent.external_id, fake_id=remote_id, body=body
            )
        else:
            self._tracker.update(
                idempotency_key=f"{intent.external_id}:update:{local_fp[:12]}",
                fake_id=remote_id,
                body=body,
            )

    def _attempt_write(
        self,
        intent: SyncIntent,
        remote_record: dict[str, Any] | None,
        remote_id: str,
        local_fp: str,
        remote_fp: str | None,
        base_fp: str | None,
        previous: SyncRecord,
        stamp: str,
    ) -> tuple[SyncRecord, dict[str, Any] | None]:
        def _failed(exc: SwarmError) -> tuple[SyncRecord, dict[str, Any] | None]:
            code = exc.code
            retryable = code in _RETRYABLE
            if self._circuit is not None and retryable:
                self._circuit.record_failure(self._circuit_key)
            state = SyncState.PENDING if retryable else SyncState.FAILED
            label = "retryable" if retryable else "non-retryable"
            record = SyncRecord(
                external_id=intent.external_id,
                kind=intent.kind,
                phase_id=intent.phase_id,
                step_key=intent.step_key,
                title=intent.title,
                body=intent.body,
                state=state,
                local_fingerprint=local_fp,
                remote_fingerprint=remote_fp,
                base_fingerprint=base_fp,
                remote_id=remote_id if remote_record is not None else previous.remote_id,
                error=self._redacted(f"{label} {code.value}: {exc}"),
                updated_at=stamp,
            )
            return record, None

        if self._circuit is not None and not self._circuit.allow(self._circuit_key):
            return _failed(SwarmError(ErrorCode.E_CAPACITY, f"circuit open for {self._circuit_key}"))
        try:
            if self._bulkheads is not None:
                with self._bulkheads.acquire(self._bulkhead_name):
                    self._write_remote(intent, remote_record, remote_id, local_fp)
            else:
                self._write_remote(intent, remote_record, remote_id, local_fp)
        except SwarmError as exc:
            return _failed(exc)
        if self._circuit is not None:
            self._circuit.record_success(self._circuit_key)
        record = SyncRecord(
            external_id=intent.external_id,
            kind=intent.kind,
            phase_id=intent.phase_id,
            step_key=intent.step_key,
            title=intent.title,
            body=intent.body,
            state=SyncState.SYNCED,
            local_fingerprint=local_fp,
            remote_fingerprint=local_fp,
            base_fingerprint=local_fp,
            remote_id=remote_id,
            error=None,
            updated_at=stamp,
        )
        mapping = {"remote_id": remote_id, "fingerprint": local_fp, "last_synced_at": stamp}
        return record, mapping

    def sync(self, *, now: str | None = None, dry_run: bool = False) -> SyncReport:
        """Run one sync pass over the snapshot; persists state/mapping unless `dry_run`."""
        stamp = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
        intents = _intents(self._snapshot)
        base_url = str(getattr(self._tracker, "base_url", "") or "")
        fixture_allowed = base_url.startswith("fake://") or bool(
            getattr(self._tracker, "fixture_only", False)
        )
        if not fixture_allowed:
            blocked_records = self._blocked_records(intents, stamp)
            self._commit_records(blocked_records, persist=not dry_run)
            return self._report(blocked_records, [], blocked=True)

        records: dict[str, SyncRecord] = {}
        conflicts: list[str] = []

        def reconcile(intent: SyncIntent) -> None:
            ext = intent.external_id
            local_fp = content_fingerprint(intent.title, intent.body)
            entry = self._mapping.get(ext)
            remote_id = str(entry["remote_id"]) if entry and isinstance(entry.get("remote_id"), str) else remote_id_for(ext)
            base_fp = entry.get("fingerprint") if entry and isinstance(entry.get("fingerprint"), str) else None
            previous = self._records.get(ext)
            if previous is None:
                previous = SyncRecord(
                    external_id=ext,
                    kind=intent.kind,
                    phase_id=intent.phase_id,
                    step_key=intent.step_key,
                    title=intent.title,
                    body=intent.body,
                    state=SyncState.PENDING,
                    local_fingerprint=local_fp,
                    remote_fingerprint=None,
                    base_fingerprint=base_fp,
                    remote_id=remote_id if entry else None,
                    error=None,
                    updated_at=stamp,
                )
            try:
                remote_record = self._tracker.get(remote_id)
            except SwarmError as exc:
                retryable = exc.code in _RETRYABLE
                if self._circuit is not None and retryable:
                    self._circuit.record_failure(self._circuit_key)
                state = SyncState.PENDING if retryable else SyncState.FAILED
                label = "retryable" if retryable else "non-retryable"
                records[ext] = replace(
                    previous,
                    title=intent.title,
                    body=intent.body,
                    local_fingerprint=local_fp,
                    state=state,
                    error=self._redacted(f"read failed ({label} {exc.code.value}): {exc}"),
                    updated_at=stamp,
                )
                return
            remote_fp = _remote_fingerprint(remote_record)

            if remote_record is not None and remote_fp == local_fp:
                records[ext] = replace(
                    previous,
                    title=intent.title,
                    body=intent.body,
                    state=SyncState.SYNCED,
                    local_fingerprint=local_fp,
                    remote_fingerprint=remote_fp,
                    base_fingerprint=local_fp,
                    remote_id=remote_id,
                    error=None,
                    updated_at=stamp,
                )
                self._mapping[ext] = {"remote_id": remote_id, "fingerprint": local_fp, "last_synced_at": stamp}
                return

            if remote_record is not None and remote_fp != base_fp:
                records[ext] = replace(
                    previous,
                    title=intent.title,
                    body=intent.body,
                    state=SyncState.CONFLICT,
                    local_fingerprint=local_fp,
                    remote_fingerprint=remote_fp,
                    base_fingerprint=base_fp,
                    remote_id=remote_id,
                    error="conflict: remote content differs from the synced base; refusing to overwrite",
                    updated_at=stamp,
                )
                conflicts.append(ext)
                return

            if dry_run:
                records[ext] = replace(
                    previous,
                    title=intent.title,
                    body=intent.body,
                    state=SyncState.PENDING,
                    local_fingerprint=local_fp,
                    remote_fingerprint=remote_fp,
                    base_fingerprint=base_fp,
                    remote_id=remote_id if remote_record is not None else previous.remote_id,
                    error="dry run: write not attempted",
                    updated_at=stamp,
                )
                return

            record, mapping = self._attempt_write(
                intent, remote_record, remote_id, local_fp, remote_fp, base_fp, previous, stamp
            )
            records[ext] = record
            if mapping is not None:
                self._mapping[ext] = mapping

        kernel.each(reconcile, intents)

        self._commit_records(records, persist=not dry_run)
        return self._report(records, conflicts, blocked=False)
