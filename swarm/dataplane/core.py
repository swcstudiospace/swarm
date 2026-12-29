"""Shared lifecycle core: versioned records in the Task Store database, chart-checked transitions, events.

Every record belongs to one catalogued feature and moves only along that feature's chart. Writes run inside
`TaskStore.transaction()` (BEGIN IMMEDIATE), so a read-check-write is one compare-and-swap. Events are published
to the run log only after the outermost commit.
"""
from __future__ import annotations

import collections
import copy
import json
import logging
import math
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .. import runlog
from ..clock import SYSTEM_CLOCK, Clock
from ..errors import ErrorCode, SwarmError
from ..taskstore import TaskStore
from .schema import SCHEMA, installed

_LOG = logging.getLogger(__name__)

#: run-log source of data plane events: the orchestrator's surface
SOURCE = "A01@dataplane"
MAX_ID = 200
MAX_TEXT = 4000
MAX_ITEMS = 500
_T = TypeVar("_T")


def each(action: Callable[[_T], object], items: Iterable[_T]) -> None:
    """Run `action` for its effect on every item, in order."""
    collections.deque(map(action, items), maxlen=0)


def _edges(*pairs: str) -> frozenset[tuple[str, str]]:
    return frozenset((a, b) for a, b in (p.split(">") for p in pairs))


#: feature id -> (initial state, legal transitions). The pairs are the catalogue's, no more and no less.
CHARTS: dict[str, tuple[str, frozenset[tuple[str, str]]]] = {
    "CF-SWARM-01": ("shadow", _edges("shadow>equivalent", "shadow>diverged", "diverged>shadow", "equivalent>authoritative")),
    "CF-SWARM-02": ("running", _edges("running>held", "held>resumed", "resumed>running", "running>verified")),
    "CF-SWARM-03": ("set", frozenset()),
    "CF-SWARM-04": ("supervising", _edges("supervising>restarting", "restarting>supervising", "restarting>degraded",
                                          "degraded>escalated", "restarting>escalated", "escalated>supervising")),
    "CF-SWARM-05": ("owned", _edges("owned>suspect", "adopted>suspect", "suspect>owned", "suspect>orphaned", "orphaned>adopted", "orphaned>cancelled")),
    "CF-SWARM-06": ("cold", _edges("cold>restoring", "restoring>live", "restoring>refused", "refused>cold")),
    "CF-SWARM-07": ("balanced", _edges("balanced>offered", "offered>migrating", "offered>declined", "migrating>migrated",
                                       "migrating>declined")),
    "CF-SWARM-08": ("open", _edges("open>bidding", "bidding>awarded", "bidding>fallback", "awarded>open")),
    "CF-SWARM-09": ("offered", _edges("offered>accepted", "accepted>running", "running>returned", "offered>expired", "accepted>expired", "running>expired")),
    "CF-SWARM-14": ("within", _edges("within>warning", "warning>within", "warning>throttled", "throttled>within",
                                     "throttled>exhausted", "exhausted>within")),
    "CF-SWARM-15": ("proposed", _edges("proposed>validating", "validating>applied", "validating>rejected", "rejected>proposed")),
    "CF-SWARM-16": ("single", _edges("single>racing", "racing>settled", "settled>cancelled", "racing>single",
                                     "cancelled>single")),
    "CF-SWARM-17": ("retrying", _edges("retrying>quarantined", "quarantined>diagnosed", "diagnosed>released", "released>retrying")),
    "CF-SWARM-19": ("queued", _edges("queued>speculating", "speculating>gating", "gating>merged", "gating>ejected", "ejected>queued")),
    "CF-SWARM-21": ("assembling", _edges("assembling>ready", "ready>replaying", "replaying>ready", "replaying>forked")),
}


@dataclass(frozen=True)
class Actor:
    """Who is asking. `human` is established by the entrypoint, never by an argument an agent controls."""

    principal: str
    human: bool = False


@dataclass
class Record:
    feature: str
    key: str
    state: str
    revision: int
    data: dict[str, Any] = field(default_factory=dict)


def ident(value: object, name: str) -> str:
    """A bounded, non-empty identifier, or E-INPUT."""
    if (not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > MAX_ID
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a non-empty string of at most {MAX_ID} characters")
    return value


def text(value: object, name: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a string of at most {limit} characters")
    return value


def number(value: object, name: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a finite number >= {minimum}")
    return float(value)


def bounded(values: object, name: str, limit: int = MAX_ITEMS) -> list[Any]:
    if not isinstance(values, (list, tuple)) or len(values) > limit:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a list of at most {limit} items")
    return list(values)


class Plane:
    """One Task Store seen through the data plane tables."""

    def __init__(self, store: TaskStore, *, clock: Clock = SYSTEM_CLOCK, correlation_id: str | None = None) -> None:
        self.store = store
        self.clock = clock
        self.correlation_id = correlation_id  # of events that name neither a run nor a task
        self._pending: list[tuple[str, dict[str, Any], str | None, str | None]] = []
        self._undo: list[tuple[Record, str, int, dict[str, Any], bool]] = []
        self._depth = 0
        self.dropped_events = 0
        if not installed(store.conn):
            if store.conn.in_transaction:
                # executescript implicitly COMMITs first; a caller-held transaction must not be
                # committed out from under its owner by constructing a Plane inside it.
                statements, buffer = [], ""
                for line in SCHEMA.splitlines():
                    buffer += line + "\n"
                    if sqlite3.complete_statement(buffer):
                        statements.append(buffer.strip())
                        buffer = ""
                if buffer.strip():
                    statements.append(buffer.strip())
                each(lambda stmt: store.conn.execute(stmt), statements)
            else:
                store.conn.executescript(SCHEMA)

    def _snapshot_record(self, record: Record, existed: bool = True) -> None:
        if self._depth:
            self._undo.append((record, record.state, record.revision, copy.deepcopy(record.data), existed))

    def _restore(self, mark: int) -> None:
        undone, self._undo = self._undo[mark:], self._undo[:mark]
        for record, state, revision, data, existed in reversed(undone):
            record.state, record.revision, record.data = state, revision, data
            if not existed:
                record.state, record.revision = "__rolled_back__", -1

    def now(self) -> float:
        return self.clock.wall()

    @contextmanager
    def tx(self) -> Iterator[None]:
        mark = len(self._pending)
        undo_mark = len(self._undo)
        self._depth += 1
        try:
            with self.store.transaction():
                yield
        except BaseException:
            self._restore(undo_mark)
            del self._pending[mark:]
            raise
        finally:
            self._depth -= 1
        if not self._depth:
            self._flush()

    def emit(self, event_type: str, payload: dict[str, Any], *, correlation_id: str | None = None,
             task_id: str | None = None) -> None:
        self._pending.append((event_type, payload, correlation_id, task_id))
        if not self._depth:
            self._flush()

    def _flush(self) -> None:
        pending, self._pending = self._pending, []
        each(self._log, pending)

    def _log(self, event: tuple[str, dict[str, Any], str | None, str | None]) -> None:
        event_type, payload, correlation_id, task_id = event
        try:
            # the tee forwards only records an agent and a run can be named for
            task = task_id or payload.get("task_id")
            if correlation_id is None and task:
                row = self.store.conn.execute("SELECT correlation_id FROM tasks WHERE task_id=?", (task,)).fetchone()
                correlation_id = None if row is None else row[0]
            runlog.emit(event_type, payload, source=SOURCE,
                        correlation_id=correlation_id or payload.get("run_id") or self.correlation_id,
                        task_id=task_id, state_dir=self.store.path.parent)
        except Exception:  # noqa: BLE001 - the tables are the source of truth; a lost log line is counted
            self.dropped_events += 1
            _LOG.warning("data plane event %s not logged", event_type, exc_info=True)

    def get(self, feature: str, key: str) -> Record | None:
        row = self.store.conn.execute(
            "SELECT state, revision, data FROM dp_records WHERE feature=? AND key=?", (feature, key)).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row[2])
        except (TypeError, ValueError):
            _LOG.warning("corrupt data plane record %s %s; treating data as empty", feature, key)
            data = {}
        return Record(feature, key, row[0], row[1], data if isinstance(data, dict) else {})

    def require(self, feature: str, key: str) -> Record:
        record = self.get(feature, key)
        if record is None:
            raise SwarmError(ErrorCode.E_INPUT, f"no {feature} record {key!r}")
        return record

    def summaries(self, feature: str) -> list[tuple[str, str]]:
        """(key, state) for every record of a feature, without loading (or parsing) any record data."""
        rows = self.store.conn.execute(
            "SELECT key, state FROM dp_records WHERE feature=? ORDER BY created_at, key", (feature,)).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def records(self, feature: str, state: str | None = None) -> list[Record]:
        sql = "SELECT key, state, revision, data FROM dp_records WHERE feature=?"
        args: tuple[str, ...] = (feature,)
        if state is not None:
            sql, args = sql + " AND state=?", (feature, state)
        rows = self.store.conn.execute(sql + " ORDER BY created_at, key", args).fetchall()
        def parse(row: Any) -> Record:
            try:
                data = json.loads(row[3])
            except (TypeError, ValueError):
                _LOG.warning("corrupt data plane record %s %s; treating data as empty", feature, row[0])
                data = {}
            return Record(feature, row[0], row[1], row[2], data if isinstance(data, dict) else {})
        return list(map(parse, rows))

    def create(self, feature: str, key: str, data: dict[str, Any]) -> Record:
        """Create in the chart's initial state; an existing record is returned unchanged (idempotent)."""
        initial = CHARTS[feature][0]
        with self.tx():
            existing = self.get(feature, key)
            if existing is not None:
                return existing
            now = self.now()
            self.store.conn.execute(
                "INSERT INTO dp_records (feature, key, state, revision, data, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (feature, key, initial, 0, json.dumps(data), now, now))
            created = Record(feature, key, initial, 0, copy.deepcopy(data))
            self._snapshot_record(created, existed=False)
            return created
        return Record(feature, key, initial, 0, copy.deepcopy(data))

    def save(self, record: Record) -> Record:
        """Persist `record.data` (no state change), refusing a write over a newer revision."""
        self._snapshot_record(record)
        with self.tx():
            cur = self.store.conn.execute(
                "UPDATE dp_records SET data=?, revision=revision+1, updated_at=? WHERE feature=? AND key=? AND revision=?",
                (json.dumps(record.data), self.now(), record.feature, record.key, record.revision))
            if cur.rowcount != 1:
                raise SwarmError(ErrorCode.E_CONTRACT, f"stale write on {record.feature} {record.key}")
        record.revision += 1
        return record

    def move(self, record: Record, to: str, *, actor: str) -> Record:
        if (record.state, to) not in CHARTS[record.feature][1]:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{record.feature} {record.key}: illegal transition {record.state} -> {to}")
        self._snapshot_record(record)
        with self.tx():
            cur = self.store.conn.execute(
                "UPDATE dp_records SET state=?, data=?, revision=revision+1, updated_at=?"
                " WHERE feature=? AND key=? AND state=? AND revision=?",
                (to, json.dumps(record.data), self.now(), record.feature, record.key, record.state, record.revision))
            if cur.rowcount != 1:
                raise SwarmError(ErrorCode.E_CONTRACT, f"stale write on {record.feature} {record.key}")
            self.store.conn.execute(
                "INSERT INTO dp_transitions (feature, key, from_state, to_state, actor, ts) VALUES (?,?,?,?,?,?)",
                (record.feature, record.key, record.state, to, actor, self.now()))
        record.state, record.revision = to, record.revision + 1
        return record

    def history(self, feature: str, key: str) -> list[tuple[str, str]]:
        rows = self.store.conn.execute(
            "SELECT from_state, to_state FROM dp_transitions WHERE feature=? AND key=? ORDER BY id", (feature, key)).fetchall()
        return [(r[0], r[1]) for r in rows]
