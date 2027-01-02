"""SQLite Task Store implementing swarm.task.v1 and the lifecycle state machine.

Only A01 (orchestrator) may call `transition`
other agents call `report_status`,
which is validated and applied by the orchestrator scripts.
"""

from __future__ import annotations
import threading
import builtins
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, cast

from .envelope import insecure_dev_key, real_key_configured
from .errors import SwarmError, ErrorCode
from .continuum.kernel import each_star, emit_while, first
from .fsm import allowed as _fsm_allowed, require_legal as _fsm_require_legal
from .paths import swarm_dir
from .gates import validate_verdict
from .workpool import PoolEvent, PoolState, Workpool, next_state as _pool_next_state


class TaskState(str, Enum):
    CREATED = "CREATED"
    VALIDATED = "VALIDATED"
    PLANNED = "PLANNED"
    CLAIMED = "CLAIMED"
    IN_PROGRESS = "IN_PROGRESS"
    IN_REVIEW = "IN_REVIEW"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    APPROVED = "APPROVED"
    DONE = "DONE"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    RETRY = "RETRY"
    ESCALATED = "ESCALATED"
    CANCELLED = "CANCELLED"


S = TaskState
# The task statechart (also imported by the TS machine) is the table: state -> legal next states.
# The chart ships inside the package: a missing file is a broken install.
_CHART = json.loads((Path(__file__).parent / "continuum" / "charts" / "task.chart.json").read_text(encoding="utf-8"))
LEGAL_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState(state): {TaskState(target) for target in targets}
    # Table iteration order keeps the terminal states (no exits) last; the sort is stable for the rest.
    for state, targets in sorted(_CHART["transitions"].items(), key=lambda row: not row[1])
}
MAX_REWORK_LOOPS = 2
SATISFIED_STATES = {S.IN_REVIEW.value, S.APPROVED.value, S.DONE.value}
# A gate task in one of these states had its result accepted by apply_result (never refused, FAILED or BLOCKED).
ACCEPTED_ISSUER_STATES = frozenset({S.IN_REVIEW.value, S.APPROVED.value, S.DONE.value})
DEFAULT_MAX_ATTEMPTS = 3

#: U9 (SPE-51670): RETRY-bound edges budgeted as transition metadata.
#: Entering RETRY is the retry request; the re-dispatch exits
#: RETRY->{PLANNED,CLAIMED} are not budget edges (CLAIMED-from-RETRY already
#: enforces the task's attempt cap in `transition`). Order is pinned.
RETRY_EDGES: tuple[tuple[TaskState, TaskState], ...] = (
    (TaskState.CLAIMED, TaskState.RETRY),
    (TaskState.IN_PROGRESS, TaskState.RETRY),
    (TaskState.FAILED, TaskState.RETRY),
)
#: Exhaustion target: the outcome the rework-cap path in `transition` already
#: uses. FAILED is unreachable from RETRY and TIMED_OUT names a deadline.
RETRY_EXHAUSTION_STATE = TaskState.ESCALATED
RETRY_EXHAUSTION_REASON = "retry budget exhausted"
#: Backoff defaults mirror swarm/retry.py (DEFAULT_BASE_S/DEFAULT_CAP_S,
#: jitter default 0.25 in `backoff_s`) — the same (base, cap, jitter) shape
#: as native `sched_backoff_s`. Values are mirrored, not imported, to keep
#: this module's lazy-import cost unchanged; `retry_backoff_s` delegates.
DEFAULT_RETRY_BACKOFF: dict[str, float] = {"base_s": 0.1, "cap_s": 5.0, "jitter": 0.25}
_RETRY_BUDGET_FIELDS = frozenset({"max_attempts", "base_s", "cap_s", "jitter"})


def _canonical_retry_edge(edge: object) -> tuple[TaskState, TaskState]:
    try:
        pair: tuple[Any, ...] = tuple(edge)  # type: ignore[arg-type]
        frm_raw: Any = pair[0]
        to_raw: Any = pair[1]
        frm, to = TaskState(frm_raw), TaskState(to_raw)
    except Exception:  # noqa: BLE001 - any malformed edge config refuses as E_CONTRACT
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"retry edge must be a (from_state, to_state) pair, got {edge!r}") from None
    if (frm, to) not in RETRY_EDGES:
        known = [f"{f.value}->{t.value}" for f, t in RETRY_EDGES]
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown retry edge {frm.value}->{to.value}; known: {known}")
    return frm, to


def _validate_retry_budget(partial: Mapping[str, Any], *, edge: tuple[TaskState, TaskState]) -> dict[str, Any]:
    """Validate one budget field-set (partial overrides allowed); loud on
    unknown fields or invalid values, mirroring `swarm.retry.backoff_s`."""
    if not isinstance(partial, Mapping):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"retry budget for {edge[0].value}->{edge[1].value} must be a mapping, got {type(partial).__name__}")
    bad = [k for k in partial if k not in _RETRY_BUDGET_FIELDS]
    if bad:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown retry budget field(s) {bad} for {edge[0].value}->{edge[1].value}; "
                         f"known: {sorted(_RETRY_BUDGET_FIELDS)}")

    def checked(field: str, value: object) -> object:
        if field == "max_attempts":
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"retry budget max_attempts for {edge[0].value}->{edge[1].value} "
                                 f"must be a positive int, got {value!r}")
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"retry budget {field} for {edge[0].value}->{edge[1].value} "
                             f"must be a finite number, got {value!r}")
        num = float(value)
        if not math.isfinite(num) or (field == "jitter" and not 0.0 <= num <= 1.0) or (field != "jitter" and num <= 0):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"retry budget {field} for {edge[0].value}->{edge[1].value} is out of range, got {value!r}")
        return num

    return {field: checked(field, value) for field, value in partial.items()}


def retry_budget_for(edge: object, *, task_max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                     overrides: Mapping[object, Any] | None = None) -> dict[str, Any]:
    """Resolved retry budget for a known RETRY edge: defaults (task
    ``max_attempts``, swarm.retry backoff primitives) merged with a validated
    per-edge override. Unknown edges/config refuse loudly (E_CONTRACT)."""
    canonical = _canonical_retry_edge(edge)
    if isinstance(task_max_attempts, bool) or not isinstance(task_max_attempts, int) or task_max_attempts <= 0:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"task max_attempts must be a positive int, got {task_max_attempts!r}")
    budget: dict[str, Any] = {"max_attempts": task_max_attempts, **DEFAULT_RETRY_BACKOFF}
    if overrides is None:
        return budget
    if not isinstance(overrides, Mapping):
        raise SwarmError(ErrorCode.E_CONTRACT, f"retry budget overrides must be a mapping edge -> budget, got {type(overrides).__name__}")

    def merge(key: object, partial: Any) -> None:
        key_edge = _canonical_retry_edge(key)  # every configured edge must be known, loud even if unused here
        if not isinstance(partial, Mapping):
            raise SwarmError(ErrorCode.E_CONTRACT, f"retry budget for {key_edge[0].value}->{key_edge[1].value} must be a mapping, got {type(partial).__name__}")
        validated = _validate_retry_budget(partial, edge=key_edge)
        if key_edge == canonical:
            budget.update(validated)

    each_star(merge, overrides.items())
    return budget


def retry_backoff_s(budget: Mapping[str, Any], attempt: int, *, rng: Any = None, edge: object = None) -> float:
    """Delay before retry `attempt` under a resolved budget, delegated to
    `swarm.retry.backoff_s` (the Python surface `sched_backoff_s` mirrors).
    Metadata only — computing a delay never sleeps. `budget` must be a
    complete resolved budget (all of max_attempts/base_s/cap_s/jitter, as
    from `retry_budget_for`); `attempt` must be a positive int (1-based,
    per `swarm.retry.backoff_s`). Passing `edge` pins validation errors to
    that known RETRY edge and refuses unknown edges loudly."""
    import random as _random

    from .retry import backoff_s

    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
        raise SwarmError(ErrorCode.E_CONTRACT, f"retry attempt must be a positive int, got {attempt!r}")
    canonical = _canonical_retry_edge(edge) if edge is not None else RETRY_EDGES[0]
    resolved = _validate_retry_budget(budget, edge=canonical)
    missing = [f for f in ("max_attempts", "base_s", "cap_s", "jitter") if f not in resolved]
    if missing:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"retry budget for {canonical[0].value}->{canonical[1].value} is missing field(s) {missing}; "
                         f"use retry_budget_for for that edge")
    return backoff_s(attempt, base=resolved["base_s"], cap=resolved["cap_s"],
                     jitter=resolved["jitter"], rng=rng if rng is not None else _random)
GATES_BY_RISK = {"low": ["review"], "medium": ["review", "quality"], "high": ["review", "quality", "security", "release"]}

_LOG = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY, correlation_id TEXT NOT NULL, parent_id TEXT,
  dag_depth INTEGER DEFAULT 0, capability TEXT NOT NULL, agent_id TEXT,
  title TEXT, inputs TEXT DEFAULT '[]', outputs TEXT DEFAULT '[]',
  acceptance TEXT DEFAULT '[]', budget TEXT DEFAULT '{}', risk_class TEXT DEFAULT 'low',
  priority TEXT DEFAULT 'P2', state TEXT NOT NULL, attempt INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 3, rework_loops INTEGER DEFAULT 0,
  depends_on TEXT DEFAULT '[]', assigned_to TEXT, notes TEXT,
  created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_order ON tasks(dag_depth, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_corr_order ON tasks(correlation_id, dag_depth, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_state_order ON tasks(state, dag_depth, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_corr_state_order ON tasks(correlation_id, state, dag_depth, created_at, task_id);
CREATE TABLE IF NOT EXISTS transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, from_state TEXT, to_state TEXT,
  actor TEXT, reason TEXT, ts REAL, table_version TEXT
);
CREATE TABLE IF NOT EXISTS verdicts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, gate TEXT, verdict TEXT,
  agent_id TEXT, findings TEXT, expires_at REAL, ts REAL, envelope_json TEXT, sig TEXT
);
CREATE TABLE IF NOT EXISTS artifacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, uri TEXT,
  version TEXT, digest TEXT, producer TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS graph_edges (
  id INTEGER PRIMARY KEY AUTOINCREMENT, correlation_id TEXT NOT NULL,
  node_id TEXT NOT NULL, predecessor_id TEXT NOT NULL,
  priority REAL DEFAULT 0, ts REAL,
  UNIQUE (correlation_id, node_id, predecessor_id)
);
CREATE TABLE IF NOT EXISTS capability_bindings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL,
  capability TEXT NOT NULL, engine TEXT NOT NULL, native_symbol TEXT,
  bound INTEGER DEFAULT 0, ts REAL,
  UNIQUE (agent_id, capability, engine)
);
CREATE TABLE IF NOT EXISTS parity_coverage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL,
  pack_id TEXT NOT NULL, native_outcome TEXT, python_outcome TEXT,
  diverged INTEGER DEFAULT 0, retry_divergence_ms INTEGER DEFAULT 0,
  secret_leak INTEGER DEFAULT 0, ts REAL,
  UNIQUE (entry_id, pack_id)
);
CREATE TABLE IF NOT EXISTS orchestrate_receipts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, correlation_id TEXT NOT NULL UNIQUE,
  task_id TEXT, plan_uri TEXT, result_uri TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS admissions (
  idempotency_key TEXT PRIMARY KEY, correlation_id TEXT NOT NULL,
  payload_hash TEXT NOT NULL, generation INTEGER NOT NULL, state TEXT NOT NULL,
  owner TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cancelled_correlations (
  correlation_id TEXT PRIMARY KEY, reason TEXT NOT NULL DEFAULT '',
  requested_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS admission_generations (
  correlation_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
  owner TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS quality_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT, crate_id TEXT NOT NULL,
  language TEXT NOT NULL, findings INTEGER DEFAULT 0, ts REAL,
  UNIQUE (crate_id, language)
);
CREATE TABLE IF NOT EXISTS creator_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL, creator_entries INTEGER DEFAULT 0,
  verdict_records INTEGER DEFAULT 0, lost_requests INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS creator_gaps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, sessions_checked INTEGER DEFAULT 0,
  gap_records INTEGER DEFAULT 0, uncounted_gaps INTEGER DEFAULT 0,
  dangling_links INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS capability_registers (
  id INTEGER PRIMARY KEY AUTOINCREMENT, capability_id TEXT NOT NULL UNIQUE,
  owner TEXT, test_records INTEGER DEFAULT 0, missing_owners INTEGER DEFAULT 0,
  duplicate_rows INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS capability_revisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, capability_id TEXT NOT NULL,
  regressions INTEGER DEFAULT 0, improvement_records INTEGER DEFAULT 0,
  divergence_cases INTEGER DEFAULT 0, paired_runs INTEGER DEFAULT 0,
  wall_clock_parity INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS specialists (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL UNIQUE,
  domain TEXT, capability_set INTEGER DEFAULT 0, owner_records INTEGER DEFAULT 0,
  active_workers INTEGER DEFAULT 0, worker_cap INTEGER DEFAULT 30,
  spawns_beyond_cap INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS creator_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL UNIQUE,
  high_severity_findings INTEGER DEFAULT 0, promotions INTEGER DEFAULT 0,
  refusal_records INTEGER DEFAULT 0, credential_findings INTEGER DEFAULT 0,
  secret_findings INTEGER DEFAULT 0, high_severity_violations INTEGER DEFAULT 0,
  exit_code INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS pattern_catalogs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, codebase TEXT NOT NULL UNIQUE,
  catalog_entries INTEGER DEFAULT 0, owners INTEGER DEFAULT 0,
  review_records INTEGER DEFAULT 0, high_severity_violations INTEGER DEFAULT 0,
  ts REAL
);
CREATE TABLE IF NOT EXISTS gsd_phase_mirrors (
  id INTEGER PRIMARY KEY AUTOINCREMENT, phases_total INTEGER DEFAULT 0,
  linear_issues INTEGER DEFAULT 0, notion_pages INTEGER DEFAULT 0,
  duplicate_titles INTEGER DEFAULT 0, sub_issues INTEGER DEFAULT 0,
  orphaned_sub_issues INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS graph_statuses (
  id INTEGER PRIMARY KEY AUTOINCREMENT, nodes INTEGER DEFAULT 0,
  predecessor_links INTEGER DEFAULT 0, start_node TEXT,
  violations INTEGER DEFAULT 0, stalled_nodes INTEGER DEFAULT 0,
  stalled_unreported INTEGER DEFAULT 0, owners INTEGER DEFAULT 0,
  active_workers INTEGER DEFAULT 0, worker_cap INTEGER DEFAULT 30,
  p95_ms REAL DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS tool_shelf_rows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, capability TEXT NOT NULL UNIQUE,
  catalog_rows INTEGER DEFAULT 0, duplicate_rows INTEGER DEFAULT 0,
  reuse_records INTEGER DEFAULT 0, duplicate_requests INTEGER DEFAULT 0,
  agents INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS improvement_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, sessions_checked INTEGER DEFAULT 0,
  proposals INTEGER DEFAULT 0, uncounted_gaps INTEGER DEFAULT 0,
  dangling_links INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS promotion_gates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id TEXT NOT NULL UNIQUE,
  high_severity_findings INTEGER DEFAULT 0, promotions INTEGER DEFAULT 0,
  refusal_records INTEGER DEFAULT 0, approval_records INTEGER DEFAULT 0,
  test_records INTEGER DEFAULT 0, credential_findings INTEGER DEFAULT 0,
  secret_findings INTEGER DEFAULT 0, ts REAL
);
CREATE TABLE IF NOT EXISTS workpools (
  pool_id TEXT PRIMARY KEY, correlation_id TEXT NOT NULL, graph_id TEXT,
  capacity INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL,
  waves TEXT DEFAULT '[]', created_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS workpool_transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, pool_id TEXT, from_state TEXT, to_state TEXT,
  event TEXT, actor TEXT, reason TEXT, ts REAL, table_version TEXT
);

"""
_VERIFIED = {"ok", "fail", "expired"}  # a verified, current envelope; reconcile acts only on these
_JSON_COLS = ("inputs", "outputs", "acceptance", "budget", "depends_on")
# Frozen column allowlists for the two dynamic UPDATE builders (update/_apply).
# Column identifiers cannot be bound parameters, so they are taken only from
# this allowlist (never from caller input); every value stays a `?` parameter.
# `task_id` is excluded: it is the row key, never an updatable column.
_TASK_COLUMNS = frozenset(
    {
        "correlation_id",
        "parent_id",
        "dag_depth",
        "capability",
        "agent_id",
        "title",
        "inputs",
        "outputs",
        "acceptance",
        "budget",
        "risk_class",
        "priority",
        "state",
        "attempt",
        "max_attempts",
        "rework_loops",
        "depends_on",
        "assigned_to",
        "notes",
        "created_at",
        "updated_at",
    }
)
_APPLY_EXTRA_COLUMNS = frozenset({"rework_loops", "notes", "attempt"})

#: U3 (HITL-07): persisted transition-audit table -> FSM table whose
#: registry version stamps each row's ``(to_state, table_version)`` pair.
#: Closed allowlist — table names reach DDL strings, never caller data.
TRANSITION_TABLES: dict[str, str] = {
    "transitions": "swarm.taskstore",
    "workpool_transitions": "swarm.workpool",
}


def _transition_table_version(table: str) -> str:
    """Current registry version for a transition-audit table (lazy
    import, as loop_contract emission elsewhere in this module)."""
    if table not in TRANSITION_TABLES:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown transition table {table!r}; known: {sorted(TRANSITION_TABLES)}")
    from . import loop_contract

    return str(loop_contract.TABLE_VERSIONS[TRANSITION_TABLES[table]])


def _transition_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if table not in TRANSITION_TABLES:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown transition table {table!r}; known: {sorted(TRANSITION_TABLES)}")
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def snapshot_transitions(conn: sqlite3.Connection, table: str = "transitions") -> list[dict[str, Any]]:
    """Every row of a transition-audit table as dicts, oldest first —
    the fixture snapshot the U3 parity/rollback proofs diff against."""
    _transition_columns(conn, table)  # allowlist check before the name reaches SQL
    cur = conn.execute(f"SELECT * FROM {table} ORDER BY id")
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def forward_transition_stamps(conn: sqlite3.Connection, table: str = "transitions") -> dict[str, Any]:
    """U3 forward migration (additive only, HITL-07): add the
    ``table_version`` column iff absent, then backfill only unstamped
    (NULL) rows to the current registry version. Existing rows are
    never rewritten beyond filling their NULL stamp; a second run is a
    no-op (``added_column=False``, ``stamped_rows=0``). The caller owns
    the transaction/commit."""
    version = _transition_table_version(table)
    added = False
    if "table_version" not in _transition_columns(conn, table):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN table_version TEXT")
            added = True
        except sqlite3.OperationalError as e:  # concurrent opener added it first
            if "duplicate column" not in str(e):
                raise
    # Partial index over just the unstamped rows, created once (after the
    # column exists): the probe below then answers from the index in
    # O(number of NULL rows) instead of scanning every row to confirm
    # there are none, so a fully stamped store costs O(1) per open no
    # matter how large the audit table grows. The existence check keeps
    # steady-state opens free of any DDL/write statement.
    index_name = f"idx_{table}_table_version_null"
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (index_name,)
    ).fetchone() is None:
        try:
            conn.execute(
                f"CREATE INDEX {index_name} ON {table}(table_version) WHERE table_version IS NULL"
            )
        except sqlite3.OperationalError as e:  # concurrent opener created it first
            if "already exists" not in str(e):
                raise
    # Only write when there is work: a just-added column leaves every row
    # NULL, otherwise a cheap existence probe decides. Skipping the UPDATE
    # on a fully stamped table avoids taking a write lock on every open
    # (read-heavy/concurrent opens of an existing store need none).
    stamped_rows = 0
    if added or conn.execute(f"SELECT 1 FROM {table} WHERE table_version IS NULL LIMIT 1").fetchone():
        cur = conn.execute(f"UPDATE {table} SET table_version=? WHERE table_version IS NULL", (version,))
        stamped_rows = cur.rowcount
    return {"table": table, "added_column": added, "stamped_rows": stamped_rows, "table_version": version}


def rollback_transition_stamps(conn: sqlite3.Connection, table: str = "transitions") -> dict[str, Any]:
    """U3 rollback: drop the ``table_version`` column iff present,
    restoring the pre-migration column set and byte-identical original
    rows (values of every surviving column untouched). No-op when the
    column is already absent. The caller owns the transaction/commit."""
    has_column = "table_version" in _transition_columns(conn, table)
    if has_column:
        # The unstamped-rows partial index references the column, so it
        # must go first (SQLite refuses to drop an indexed column).
        conn.execute(f"DROP INDEX IF EXISTS idx_{table}_table_version_null")
        conn.execute(f"ALTER TABLE {table} DROP COLUMN table_version")
    rows = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return {"table": table, "dropped_column": has_column, "rows": int(rows)}


def transition_stamp_parity(before: list[dict[str, Any]], after: list[dict[str, Any]],
                            stamp_fields: tuple[str, ...] = ("table_version",)) -> dict[str, Any]:
    """U3 parity report: diff two transition-row snapshots field-wise.
    ``parity_ok`` iff row counts and ids match and every differing
    field is a stamp field — i.e. the migration changed stamps only."""
    after_by_id = {r.get("id"): r for r in after}
    before_ids = {r.get("id") for r in before}

    def row_diffs(b: dict[str, Any]) -> list[dict[str, Any]]:
        a = after_by_id.get(b.get("id"))
        if a is None:
            return [{"id": b.get("id"), "field": "__row__", "before": b, "after": None}]
        return [{"id": b.get("id"), "field": field, "before": b.get(field), "after": a.get(field)}
                for field in sorted(set(b) | set(a)) if b.get(field) != a.get(field)]

    diffs: list[dict[str, Any]] = [diff for b in before for diff in row_diffs(b)]
    diffs += [{"id": a.get("id"), "field": "__row__", "before": None, "after": a}
              for a in after if a.get("id") not in before_ids]
    return {
        "rows_before": len(before),
        "rows_after": len(after),
        "field_diffs": diffs,
        "parity_ok": len(before) == len(after) and all(d["field"] in stamp_fields for d in diffs),
    }


# A task row as read from SQLite. JSON columns hold per-column types, so their values stay Any.
TaskRow = dict[str, Any]


def _verdicts_since(task: TaskRow) -> float:
    """Rework cut-off that transition(CHANGES_REQUESTED) writes to notes.verdicts_since; 0 before any rework."""
    return float(task["notes_json"].get("verdicts_since") or 0)


def _gates_of(task: TaskRow) -> list[str]:
    override = (task.get("notes_json") or {}).get("gates")
    return list(override) if override is not None else GATES_BY_RISK[task["risk_class"]]


_SQLITE_HEADER = b"SQLite format 3\x00"


def _is_wal_database(path: Path) -> bool:
    """True when `path` is a SQLite file whose header marks it as WAL (file format bytes 18 and 19 are both 2)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(100)
    except OSError:
        return False
    return len(head) == 100 and head.startswith(_SQLITE_HEADER) and head[18] == 2 and head[19] == 2


def connect_readonly(path: str | Path, *, timeout: float = 30) -> sqlite3.Connection:
    """A read-only connection to the existing Task Store file at `path`, which creates nothing beside it (no -journal,
    -wal or -shm). Only a WAL database makes SQLite create a sidecar on a read-only open, so the open depends on what is
    there: with a -wal file, the existing -shm is used read-only (`readonly_shm`), and a missing -shm is an explicit error;
    with no -wal, every commit is in the main file, and `immutable` reads it without locks or sidecars. A rollback-journal
    database needs no sidecar to read. The pre-open check races a writer that starts a WAL between the check and the
    open, so the open is optimistic: try the checked mode first, then retry the other read-only modes on failure.
    Every candidate is a read-only mode, so a retry never creates a file; a stale read is still possible when the
    writer commits after the open. Raises sqlite3.Error when the file is absent, is not a database or cannot be read."""
    db = Path(os.path.abspath(path))
    if Path(f"{db}-wal").exists():
        primary = "mode=ro&readonly_shm=1"
    elif _is_wal_database(db):
        primary = "mode=ro&immutable=1"
    else:
        primary = "mode=ro"
    candidates = dict.fromkeys((primary, "mode=ro&readonly_shm=1", "mode=ro&immutable=1", "mode=ro"))
    last: sqlite3.Error | None = None

    def attempt(params: str) -> sqlite3.Connection | None:
        nonlocal last
        try:
            conn = sqlite3.connect(f"{db.as_uri()}?{params}", uri=True, timeout=timeout)
            try:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            except sqlite3.Error:
                conn.close()
                raise
            return conn
        except sqlite3.Error as exc:
            last = exc
            return None

    opened = first(attempt, candidates)
    if opened is not None:
        return opened
    if last is not None:
        raise last
    raise SwarmError(ErrorCode.E_DEP, f"connect_readonly: no read-only mode succeeded for {path}")


def transition_guards(to_state: TaskState) -> list[str]:
    """The F1 guards a taskstore transition is recorded under (SW-1):
    every transition is fail-closed; an APPROVED transition additionally
    cites the gate-acceptance and signing-key guards its legality was
    checked against. One source for the store and for the orch_status
    replay of a Rust-served transition."""
    guards = ["fsm.fail-closed"]
    if to_state is TaskState.APPROVED:
        guards += ["taskstore.gate-issuer-acceptance", "taskstore.signing-key-required"]
    return guards


OWNERSHIP_GENERATION_ENV = "SWARM_OWNERSHIP_GENERATION"
_OWNERSHIP_FROM_ENV: Any = object()


def _ownership_generation_from_env() -> int | None:
    raw = os.environ.get(OWNERSHIP_GENERATION_ENV)
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"{OWNERSHIP_GENERATION_ENV} must be a non-negative integer, got {raw!r}",
        ) from None
    if value < 0:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"{OWNERSHIP_GENERATION_ENV} must be a non-negative integer, got {raw!r}",
        )
    return value


def _checked_ownership_generation(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SwarmError(ErrorCode.E_INPUT, f"ownership generation must be a non-negative integer, got {value!r}")
    return value


class TaskStore:
    def __init__(self, path: str | Path | None = None, *, root: str | Path | None = None, read_only: bool = False,
                 retry_budgets: Mapping[object, Any] | None = None,
                 ownership_generation: int | None = _OWNERSHIP_FROM_ENV):
        if ownership_generation is _OWNERSHIP_FROM_ENV:
            self._ownership_generation: int | None = _ownership_generation_from_env()
        elif ownership_generation is None:
            self._ownership_generation = None
        else:
            self._ownership_generation = _checked_ownership_generation(ownership_generation)
        # U9: validate per-edge retry budget overrides eagerly (loud on
        # unknown edges/fields) and keep the canonicalised copies.
        self._retry_budgets: dict[tuple[TaskState, TaskState], dict[str, Any]] = {}
        if retry_budgets is not None:
            if not isinstance(retry_budgets, Mapping):
                raise SwarmError(ErrorCode.E_CONTRACT, f"retry_budgets must be a mapping edge -> budget, got {type(retry_budgets).__name__}")

            def remember(_edge: object, _partial: Any) -> None:
                _canonical = _canonical_retry_edge(_edge)
                if not isinstance(_partial, Mapping):
                    raise SwarmError(ErrorCode.E_CONTRACT, f"retry budget for {_canonical[0].value}->{_canonical[1].value} must be a mapping, got {type(_partial).__name__}")
                self._retry_budgets[_canonical] = _validate_retry_budget(_partial, edge=_canonical)

            each_star(remember, retry_budgets.items())
        self._tx_lock = threading.RLock()  # serializes outermost BEGIN..COMMIT and _tx_depth mutation across threads
        # Transitions made inside an enclosing transaction(), mirrored once it commits and dropped if it rolls back.
        self._pending_mirrors: builtins.list[tuple[TaskRow, TaskRow, str]] = []
        if read_only:  # a read route: an existing store, opened without creating anything; no schema, no migration
            self.path = Path(path) if path else swarm_dir(root) / "tasks.db"
            self.conn = connect_readonly(self.path)
            self.conn.row_factory = sqlite3.Row
            self._tx_depth = 0
            self._live_dirty = False
            return
        self.path = Path(path) if path else swarm_dir(root, create=True) / "tasks.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the _tx_lock above serializes transactions across threads by design,
        # and the Workpool runtime (PR-5) drives workpool transitions from its dispatcher thread.
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)  # contenders wait for the write lock, not "database is locked"
        self.conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        self._live_dirty = False  # a transition committed-in-intent inside transaction(): refresh live.json after the outermost commit
        self._tune_journal()
        self.conn.executescript(_SCHEMA)
        self._migrate_verdicts()
        self._migrate_parity_coverage()
        self._migrate_transition_stamps()

    def close(self) -> None:
        self.conn.close()

    def bind_ownership(self, generation: int | None) -> None:
        """Bind this store to `generation` (None unbinds): later task mutations verify
        the correlation's current ownership generation inside their write transaction."""
        checked = None if generation is None else _checked_ownership_generation(generation)
        with self._tx_lock:
            self._ownership_generation = checked

    def __enter__(self) -> TaskStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _tune_journal(self) -> None:
        """Opt-in (SWARM_TASKSTORE_WAL=1, read at every open): WAL + synchronous=NORMAL, so a commit costs no fsync of
        the main file instead of about two (measured 17% of a dry run). Off by default: default-on changes the scheduler's
        retry-versus-priority ordering in timing-sensitive scenarios (faster commits) and makes read-only openers leave
        tasks.db-wal and tasks.db-shm behind."""
        if os.environ.get("SWARM_TASKSTORE_WAL") != "1":
            return
        try:
            mode = str(self.conn.execute("PRAGMA journal_mode").fetchone()[0])
            if mode.lower() != "wal":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error as exc:
            # read-only filesystem, no shared memory, or a concurrent opener holds the lock: keep the current mode, only slower
            _LOG.debug("journal_mode WAL not applied (%s); keeping the current mode", exc)

    def _migrate_verdicts(self) -> None:
        """D-14: in-place, idempotent add of the signed-envelope columns to a v1 verdicts table.
        No backup is taken; legacy rows keep NULL envelope_json and count as missing."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(verdicts)")}

        def add_column(col: str, ddl: str) -> None:
            if col in cols:
                return
            try:
                self.conn.execute(ddl)
            except sqlite3.OperationalError as e:  # concurrent opener added it first
                if "duplicate column" not in str(e):
                    raise

        each_star(add_column, (
            ("envelope_json", "ALTER TABLE verdicts ADD COLUMN envelope_json TEXT"),
            ("sig", "ALTER TABLE verdicts ADD COLUMN sig TEXT"),
        ))
        self._commit()

    def _migrate_parity_coverage(self) -> None:
        """F-4: rebuild a legacy nullable-pack_id parity_coverage table with pack_id NOT NULL.
        CREATE TABLE IF NOT EXISTS in _SCHEMA is a no-op on existing DBs, so a pre-tightening
        table keeps NULL pack_id rows, which never match ON CONFLICT(entry_id, pack_id)
        (NULL != NULL) and silently duplicate on every upsert. Rebuild in one transaction:
        copy rows ordered by id with pack_id coalesced NULL->'' (INSERT OR REPLACE: the later
        row wins a coalesced conflict), then swap tables. No-op when already NOT NULL.
        A legacy '' pack row and a NULL pack row for the same entry likewise coalesce to one
        row (later id wins) — defined merge semantics, not silent loss beyond that collision."""
        with self.transaction():
            cols = {r[1]: r for r in self.conn.execute("PRAGMA table_info(parity_coverage)")}
            pack = cols.get("pack_id")
            if pack is None or pack[3]:  # absent, or already NOT NULL (fresh schema / migrated)
                return
            self.conn.execute("DROP TABLE IF EXISTS parity_coverage_new")
            self.conn.execute(
                "CREATE TABLE parity_coverage_new ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL,"
                " pack_id TEXT NOT NULL, native_outcome TEXT, python_outcome TEXT,"
                " diverged INTEGER DEFAULT 0, retry_divergence_ms INTEGER DEFAULT 0,"
                " secret_leak INTEGER DEFAULT 0, ts REAL,"
                " UNIQUE (entry_id, pack_id))"
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO parity_coverage_new"
                " (id, entry_id, pack_id, native_outcome, python_outcome, diverged,"
                " retry_divergence_ms, secret_leak, ts)"
                " SELECT id, entry_id, COALESCE(pack_id, ''), native_outcome, python_outcome,"
                " diverged, retry_divergence_ms, secret_leak, ts"
                " FROM parity_coverage ORDER BY id ASC"
            )
            self.conn.execute("DROP TABLE parity_coverage")
            self.conn.execute("ALTER TABLE parity_coverage_new RENAME TO parity_coverage")

    def _migrate_transition_stamps(self) -> None:
        """U3: idempotent additive forward migration on open — stamp
        column + NULL backfill for both transition-audit tables (see
        :func:`forward_transition_stamps`)."""

        def migrate(table: str) -> bool:
            # A missing partial index means forward-transition-stamps
            # creates one (a write): commit only when something actually
            # changed, so a fully stamped reopen issues no COMMIT/write
            # transaction on every open.
            had_index = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (f"idx_{table}_table_version_null",),
            ).fetchone()
            report = forward_transition_stamps(self.conn, table)
            return had_index is None or bool(report["added_column"]) or bool(report["stamped_rows"])

        changed = [migrate(table) for table in TRANSITION_TABLES]  # every table migrates, then one commit
        if any(changed):
            self._commit()

    def _commit(self) -> None:
        """Commit unless inside transaction(); the outermost transaction() commits."""
        with self._tx_lock:
            if self._tx_depth == 0:
                self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[TaskStore]:
        """All-or-nothing block: BEGIN IMMEDIATE (write lock) on outermost entry,
        commit on success, rollback on exception. Nested entries join the outer one."""
        mirrors: builtins.list[tuple[TaskRow, TaskRow, str]] = []
        with self._tx_lock:
            if self._tx_depth > 0:
                # Nested entry: a SAVEPOINT, so an inner failure rolls back only the inner
                # writes (and this caller's queued mirrors) while the outer transaction
                # stays usable; joining the outer transaction would keep partial writes.
                seq = getattr(self, "_savepoint_seq", 0) + 1
                self._savepoint_seq = seq
                mark = len(self._pending_mirrors)
                name = f"swarm_sp_{seq}"
                self.conn.execute(f"SAVEPOINT {name}")
                self._tx_depth += 1
                try:
                    yield self
                except BaseException:
                    self._tx_depth -= 1
                    del self._pending_mirrors[mark:]
                    self.conn.execute(f"ROLLBACK TO {name}")
                    self.conn.execute(f"RELEASE {name}")
                    raise
                self._tx_depth -= 1
                self.conn.execute(f"RELEASE {name}")
                return
            if self._tx_depth == 0:
                if self.conn.in_transaction:
                    # Parity contract (tests/parity/_scheduler_corpus.py, reconcile vectors):
                    # setup and verdict writes land in implicit transactions that the
                    # next transaction() is expected to commit, not discard.
                    self.conn.commit()
                self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self
            except BaseException:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    self._live_dirty = False  # rolled back: nothing to publish
                    self._pending_mirrors.clear()
                    self.conn.rollback()
                raise
            self._tx_depth -= 1
            if self._tx_depth == 0:
                try:
                    self.conn.commit()
                except BaseException:
                    self._live_dirty = False  # not committed: nothing to publish
                    self._pending_mirrors.clear()
                    self.conn.rollback()
                    raise
                if self._live_dirty:  # after the write lock is released
                    self._live_dirty = False
                    self._notify_committed()
                mirrors, self._pending_mirrors = self._pending_mirrors, []
        # Outside the thread lock: a mirror runs subprocesses and must not stall other writers.
        each_star(self._mirror_transition, mirrors)

    def _check_ownership(self, correlation_id: str) -> None:
        bound = self._ownership_generation
        if bound is None:
            return
        current = self.current_generation(correlation_id)
        if current != bound:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"stale generation {bound} for correlation {correlation_id}: current generation is {current}",
            )

    def _check_task_ownership(self, task_id: str) -> None:
        if self._ownership_generation is None:
            return
        row = self.conn.execute("SELECT correlation_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is not None:
            self._check_ownership(str(row["correlation_id"]))

    def _check_create_ownership(self, correlation_id: str) -> None:
        bound = self._ownership_generation
        if bound is None or not correlation_id:
            return
        current = self.current_generation(correlation_id)
        if current != 0 and current != bound:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"stale generation {bound} for correlation {correlation_id}: current generation is {current}",
            )

    # ---- CRUD -------------------------------------------------------------
    def create(
        self,
        *,
        task_id: str,
        correlation_id: str,
        capability: str,
        title: str = "",
        parent_id: str | None = None,
        dag_depth: int = 0,
        inputs: object = None,
        acceptance: object = None,
        budget: object = None,
        risk_class: str = "low",
        priority: str = "P2",
        depends_on: object = None,
        agent_id: str | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        notes: dict[str, Any] | None = None,
    ) -> TaskRow:
        now = time.time()
        with self.transaction():
            self._check_create_ownership(correlation_id)
            self.conn.execute(
                "INSERT INTO tasks (task_id, correlation_id, parent_id, dag_depth, capability, agent_id, title,"
                " inputs, acceptance, budget, risk_class, priority, state, depends_on, max_attempts,"
                " notes, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    correlation_id,
                    parent_id,
                    dag_depth,
                    capability,
                    agent_id,
                    title,
                    json.dumps(inputs or []),
                    json.dumps(acceptance or []),
                    json.dumps(budget or {"max_tokens": 200000, "max_wall_s": 1800, "max_cost_usd": 5}),
                    risk_class,
                    priority,
                    S.CREATED.value,
                    json.dumps(depends_on or []),
                    max_attempts,
                    json.dumps(notes or {}),
                    now,
                    now,
                ),
            )
            self._log(task_id, None, S.CREATED, "system", "created")
            self._commit()
        return self.get(task_id)

    def get(self, task_id: str) -> TaskRow:
        row = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown task {task_id}")
        return self._row(row)

    def list(self, *, correlation_id: str | None = None, state: str | None = None,
             limit: int | None = None, offset: int = 0) -> builtins.list[TaskRow]:
        # SQLite treats LIMIT 0 as empty and negative LIMIT as unlimited; guard the
        # public contract instead of silently accepting either.
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise SwarmError(ErrorCode.E_INPUT, f"limit must be a positive integer or None, got {limit!r}")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise SwarmError(ErrorCode.E_INPUT, f"offset must be a non-negative integer, got {offset!r}")
        # SQLite binds int64 only: reject larger values typed instead of
        # letting the driver raise OverflowError on bind.
        if limit is not None and limit > 2**63 - 1:
            raise SwarmError(ErrorCode.E_INPUT, f"limit is out of range, got {limit!r}")  # F-33: task_read caps API pages; direct callers keep large limits
        if offset > 2**63 - 1:
            raise SwarmError(ErrorCode.E_INPUT, f"offset is out of range, got {offset!r}")
        q = "SELECT * FROM tasks"
        args: list[Any] = []
        conds = []
        if correlation_id:
            conds.append("correlation_id=?")
            args.append(correlation_id)
        if state:
            conds.append("state=?")
            args.append(state)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY dag_depth, created_at, task_id"
        if limit is not None:
            q += " LIMIT ? OFFSET ?"
            args += [limit, offset]
        elif offset:
            q += " LIMIT -1 OFFSET ?"
            args.append(offset)
        return [self._row(r) for r in self.conn.execute(q, args)]

    def count(self, *, correlation_id: str | None = None, state: str | None = None) -> int:
        q, args = "SELECT COUNT(*) FROM tasks", []
        conds = []
        if correlation_id:
            conds.append("correlation_id=?")
            args.append(correlation_id)
        if state:
            conds.append("state=?")
            args.append(state)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        return int(self.conn.execute(q, args).fetchone()[0])

    # ---- workpools (SWU-1) ------------------------------------------------
    def create_workpool(self, pool_id: str, correlation_id: str, *, graph_id: str | None = None,
                        capacity: int = 1, waves: Iterable[Iterable[str]] = (), actor: str = "A01") -> Workpool:
        """Form a workpool over a correlation's subtask DAG. Idempotent: an
        existing pool_id returns the existing record unchanged (re-planning a
        correlation must never die on a uniqueness error — the orch_plan
        IntegrityError lesson). The formation is an F1 entry event."""
        if capacity < 1:
            raise SwarmError(ErrorCode.E_INPUT, f"workpool capacity must be >= 1, got {capacity}", task_id=pool_id)
        waves_json = json.dumps([list(wave) for wave in waves])
        now = time.time()
        with self.transaction():
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO workpools (pool_id, correlation_id, graph_id, capacity, state, waves,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pool_id, correlation_id, graph_id, capacity, PoolState.FORMED.value, waves_json, now, now),
            )
            row = self.conn.execute("SELECT * FROM workpools WHERE pool_id=?", (pool_id,)).fetchone()
            if cur.rowcount == 1:  # this call created it; a re-form keeps the original record + audit
                self._log_workpool(pool_id, None, PoolState.FORMED, None, actor, "formed")
                from . import loop_contract  # lazy, as in _apply
                loop_contract.emit_transition(
                    table="swarm.workpool", entity_kind="workpool", entity_id=pool_id,
                    frm=None, to=PoolState.FORMED.value, graph_id=graph_id,
                    correlation_id=correlation_id, state_dir=self.path.parent,
                )
        return self._workpool(row)

    def get_workpool(self, pool_id: str) -> Workpool | None:
        row = self.conn.execute("SELECT * FROM workpools WHERE pool_id=?", (pool_id,)).fetchone()
        return self._workpool(row) if row is not None else None

    def list_workpools(self, correlation_id: str | None = None) -> builtins.list[Workpool]:
        if correlation_id:
            rows = self.conn.execute(
                "SELECT * FROM workpools WHERE correlation_id=? ORDER BY created_at", (correlation_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM workpools ORDER BY created_at").fetchall()
        return [self._workpool(r) for r in rows]

    def transition_workpool(self, pool_id: str, event: PoolEvent | str, *, actor: str = "A01",
                            reason: str = "") -> Workpool:
        """Drive one pool FSM transition: legality from swarm.workpool's table,
        the write conditional on the current state, an audit row, and the F1
        envelope event — all inside one transaction (the _apply pattern)."""
        try:
            event = PoolEvent(event)
        except ValueError:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown workpool event {event!r}", task_id=pool_id) from None
        with self.transaction():
            row = self.conn.execute("SELECT * FROM workpools WHERE pool_id=?", (pool_id,)).fetchone()
            if row is None:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown workpool {pool_id}", task_id=pool_id)
            try:
                from_state = PoolState(row["state"])
            except ValueError:
                raise SwarmError(
                    ErrorCode.E_CONTRACT, f"corrupt workpool state {row['state']!r} on pool {pool_id}",
                    task_id=pool_id,
                ) from None
            to_state = _pool_next_state(from_state, event)
            cur = self.conn.execute(
                "UPDATE workpools SET state=?, updated_at=? WHERE pool_id=? AND state=?",
                (to_state.value, time.time(), pool_id, from_state.value),
            )
            if cur.rowcount != 1:
                raise SwarmError(
                    ErrorCode.E_CONTRACT, f"concurrent workpool transition on {pool_id}: expected {from_state.value}",
                    task_id=pool_id,
                )
            self._log_workpool(pool_id, from_state, to_state, event, actor, reason)
            from . import loop_contract  # lazy, as in _apply
            loop_contract.emit_transition(
                table="swarm.workpool", entity_kind="workpool", entity_id=pool_id,
                frm=from_state.value, to=to_state.value, event=event.value,
                graph_id=row["graph_id"], correlation_id=row["correlation_id"],
                state_dir=self.path.parent,
            )
            row = self.conn.execute("SELECT * FROM workpools WHERE pool_id=?", (pool_id,)).fetchone()
        return self._workpool(row)

    def note_workpool(self, pool_id: str, note: str, *, actor: str = "A01") -> None:
        """Append a no-move audit note to a workpool's trail (PR-5): the
        recorded reasons for lane refusals and cancellations live here —
        facts about the pool that are not FSM transitions. The row carries
        from_state == to_state == the current state and no event, so the
        transition audit and the Loop Contract emission are untouched."""
        with self.transaction():
            row = self.conn.execute("SELECT * FROM workpools WHERE pool_id=?", (pool_id,)).fetchone()
            if row is None:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown workpool {pool_id}", task_id=pool_id)
            state = PoolState(row["state"])
            self._log_workpool(pool_id, state, state, None, actor, note)

    def workpool_notes(self, pool_id: str) -> builtins.list[dict[str, Any]]:
        """The pool's audit notes (see `note_workpool`), oldest first."""
        rows = self.conn.execute(
            "SELECT actor, reason, ts FROM workpool_transitions"
            " WHERE pool_id=? AND event IS NULL AND from_state IS NOT NULL AND from_state=to_state"
            " ORDER BY id", (pool_id,),
        ).fetchall()
        return [{"actor": r[0], "note": r[1], "ts": r[2]} for r in rows]

    def _log_workpool(self, pool_id: str, from_state: PoolState | None, to_state: PoolState,
                      event: PoolEvent | None, actor: str, reason: str) -> None:
        self.conn.execute(
            "INSERT INTO workpool_transitions (pool_id, from_state, to_state, event, actor, reason, ts, table_version)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (pool_id, from_state.value if from_state else None, to_state.value,
             event.value if event else None, actor, reason, time.time(),
             _transition_table_version("workpool_transitions")),
        )

    @staticmethod
    def _workpool(row: Any) -> Workpool:
        try:
            waves = json.loads(row["waves"] or "[]")
        except (TypeError, ValueError):
            waves = []
        return Workpool.from_row(row, waves)

    # ---- graph-engine facts (M-2026-002, SC-GraphEngine) ----------------
    def record_graph_edges(self, correlation_id: str, edges: Iterable[tuple[str, str, float]]) -> int:
        """Idempotently record predecessor edges; returns rows written."""
        now = time.time()

        def insert(node_id: str, predecessor_id: str, priority: float) -> int:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO graph_edges (correlation_id, node_id, predecessor_id, priority, ts) VALUES (?,?,?,?,?)",
                (correlation_id, node_id, predecessor_id, float(priority), now),
            )
            return cursor.rowcount

        written = sum(insert(node_id, predecessor_id, priority) for node_id, predecessor_id, priority in edges)
        self._commit()
        return written

    def graph_edges(self, correlation_id: str | None = None) -> builtins.list[dict[str, Any]]:
        """Recorded predecessor edges, oldest first."""
        q = "SELECT node_id, predecessor_id, priority FROM graph_edges"
        args: builtins.list[Any] = []
        if correlation_id is not None:
            q += " WHERE correlation_id=?"
            args.append(correlation_id)
        q += " ORDER BY id"
        return [
            {"node_id": str(r["node_id"]), "predecessor_id": str(r["predecessor_id"]), "priority": float(r["priority"] or 0)}
            for r in self.conn.execute(q, args)
        ]

    def record_capability_binding(
        self,
        agent_id: str,
        capability: str,
        engine: str,
        native_symbol: str | None,
        bound: int,
    ) -> None:
        """Upsert one capability binding row (one row per agent/capability/engine)."""
        self.conn.execute(
            "INSERT INTO capability_bindings (agent_id, capability, engine, native_symbol, bound, ts)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(agent_id, capability, engine) DO UPDATE SET"
            " native_symbol=excluded.native_symbol, bound=excluded.bound, ts=excluded.ts",
            (agent_id, capability, engine, native_symbol, int(bound), time.time()),
        )
        self._commit()

    def capability_bindings(self) -> builtins.list[dict[str, Any]]:
        """All recorded capability bindings, oldest first."""
        return [
            {
                "agent_id": str(r["agent_id"]),
                "capability": str(r["capability"]),
                "engine": str(r["engine"]),
                "native_symbol": r["native_symbol"],
                "bound": int(r["bound"] or 0),
            }
            for r in self.conn.execute("SELECT agent_id, capability, engine, native_symbol, bound FROM capability_bindings ORDER BY id")
        ]

    def record_parity_coverage(
        self,
        entry_id: str,
        pack_id: str,
        native_outcome: str,
        python_outcome: str,
        diverged: int,
        retry_divergence_ms: int,
        secret_leak: int,
    ) -> None:
        """Upsert one parity-coverage row (one row per entry/pack). A None pack_id from a
        legacy/dynamic caller coalesces to '' (the migration sentinel) instead of failing NOT NULL."""
        self.conn.execute(
            "INSERT INTO parity_coverage (entry_id, pack_id, native_outcome, python_outcome, diverged, retry_divergence_ms, secret_leak, ts)"
            " VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(entry_id, pack_id) DO UPDATE SET"
            " native_outcome=excluded.native_outcome, python_outcome=excluded.python_outcome,"
            " diverged=excluded.diverged, retry_divergence_ms=excluded.retry_divergence_ms,"
            " secret_leak=excluded.secret_leak, ts=excluded.ts",
            (entry_id, pack_id or "", native_outcome, python_outcome, int(diverged), int(retry_divergence_ms), int(secret_leak), time.time()),
        )
        self._commit()

    def parity_coverage(self) -> builtins.list[dict[str, Any]]:
        """All recorded parity-coverage rows, oldest first."""
        return [
            {
                "entry_id": str(r["entry_id"]),
                "pack_id": r["pack_id"],
                "native_outcome": r["native_outcome"],
                "python_outcome": r["python_outcome"],
                "diverged": int(r["diverged"] or 0),
                "retry_divergence_ms": int(r["retry_divergence_ms"] or 0),
                "secret_leak": int(r["secret_leak"] or 0),
            }
            for r in self.conn.execute(
                "SELECT entry_id, pack_id, native_outcome, python_outcome, diverged, retry_divergence_ms, secret_leak"
                " FROM parity_coverage ORDER BY id"
            )
        ]

    def record_orchestrate_receipt(
        self,
        correlation_id: str,
        task_id: str | None,
        plan_uri: str | None,
        result_uri: str | None,
    ) -> dict[str, Any]:
        """Upsert the one orchestrate receipt per correlation id (AC-45/46)."""
        self.conn.execute(
            "INSERT INTO orchestrate_receipts (correlation_id, task_id, plan_uri, result_uri, ts)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(correlation_id) DO UPDATE SET"
            " task_id=excluded.task_id, plan_uri=excluded.plan_uri, result_uri=excluded.result_uri, ts=excluded.ts",
            (correlation_id, task_id, plan_uri, result_uri, time.time()),
        )
        self._commit()
        receipt = self.orchestrate_receipt(correlation_id)
        assert receipt is not None  # the row just written; keeps the interface non-optional
        return receipt

    def orchestrate_receipt(self, correlation_id: str) -> dict[str, Any] | None:
        """The recorded orchestrate receipt for one correlation id, if any."""
        row = self.conn.execute(
            "SELECT correlation_id, task_id, plan_uri, result_uri FROM orchestrate_receipts WHERE correlation_id=?",
            (correlation_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "correlation_id": str(row["correlation_id"]),
            "task_id": row["task_id"],
            "plan_uri": row["plan_uri"],
            "result_uri": row["result_uri"],
        }

    def record_quality_snapshot(self, crate_id: str, language: str, findings: int) -> None:
        """Upsert one quality snapshot row (one row per crate/language)."""
        self.conn.execute(
            "INSERT INTO quality_snapshots (crate_id, language, findings, ts) VALUES (?,?,?,?)"
            " ON CONFLICT(crate_id, language) DO UPDATE SET findings=excluded.findings, ts=excluded.ts",
            (crate_id, language, int(findings), time.time()),
        )
        self._commit()

    def quality_snapshots(self) -> builtins.list[dict[str, Any]]:
        """All recorded quality snapshots, by crate then language."""
        return [
            {"crate_id": str(r["crate_id"]), "language": str(r["language"]), "findings": int(r["findings"] or 0)}
            for r in self.conn.execute("SELECT crate_id, language, findings FROM quality_snapshots ORDER BY crate_id, language")
        ]

    # ---- self-improving creator facts (M-2026-003, SC-Creator) ----------
    def record_creator_request(
        self,
        request_id: str,
        agent_id: str,
        creator_entries: int,
        verdict_records: int,
        lost_requests: int,
    ) -> None:
        """Upsert one creator request row (one row per request id)."""
        self.conn.execute(
            "INSERT INTO creator_requests (request_id, agent_id, creator_entries,"
            " verdict_records, lost_requests, ts) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(request_id) DO UPDATE SET agent_id=excluded.agent_id,"
            " creator_entries=excluded.creator_entries, verdict_records=excluded.verdict_records,"
            " lost_requests=excluded.lost_requests, ts=excluded.ts",
            (request_id, agent_id, int(creator_entries), int(verdict_records), int(lost_requests), time.time()),
        )
        self._commit()

    def creator_requests(self) -> builtins.list[dict[str, Any]]:
        """All recorded creator requests, oldest first."""
        return [
            {
                "request_id": str(r["request_id"]),
                "agent_id": str(r["agent_id"]),
                "creator_entries": int(r["creator_entries"] or 0),
                "verdict_records": int(r["verdict_records"] or 0),
                "lost_requests": int(r["lost_requests"] or 0),
            }
            for r in self.conn.execute(
                "SELECT request_id, agent_id, creator_entries, verdict_records, lost_requests FROM creator_requests ORDER BY id"
            )
        ]

    def record_creator_gaps(
        self,
        sessions_checked: int,
        gap_records: int,
        uncounted_gaps: int,
        dangling_links: int,
    ) -> None:
        """Append one gap-listing aggregate row (AC-63/64)."""
        self.conn.execute(
            "INSERT INTO creator_gaps (sessions_checked, gap_records, uncounted_gaps, dangling_links, ts) VALUES (?,?,?,?,?)",
            (int(sessions_checked), int(gap_records), int(uncounted_gaps), int(dangling_links), time.time()),
        )
        self._commit()

    def creator_gaps(self) -> builtins.list[dict[str, Any]]:
        """All recorded gap listings, oldest first."""
        return [
            {
                "sessions_checked": int(r["sessions_checked"] or 0),
                "gap_records": int(r["gap_records"] or 0),
                "uncounted_gaps": int(r["uncounted_gaps"] or 0),
                "dangling_links": int(r["dangling_links"] or 0),
            }
            for r in self.conn.execute("SELECT sessions_checked, gap_records, uncounted_gaps, dangling_links FROM creator_gaps ORDER BY id")
        ]

    def record_capability_register(
        self,
        capability_id: str,
        owner: str,
        test_records: int,
    ) -> None:
        """Upsert one capability register row (one row per capability id)."""
        self.conn.execute(
            "INSERT INTO capability_registers (capability_id, owner, test_records, ts)"
            " VALUES (?,?,?,?)"
            " ON CONFLICT(capability_id) DO UPDATE SET owner=excluded.owner,"
            " test_records=excluded.test_records, ts=excluded.ts",
            (capability_id, owner, int(test_records), time.time()),
        )
        self._commit()

    def capability_registers(self) -> builtins.list[dict[str, Any]]:
        """All recorded capability register rows, oldest first."""
        return [
            {
                "capability_id": str(r["capability_id"]),
                "owner": r["owner"],
                "test_records": int(r["test_records"] or 0),
            }
            for r in self.conn.execute("SELECT capability_id, owner, test_records FROM capability_registers ORDER BY id")
        ]

    def capability_register(self, capability_id: str) -> dict[str, Any] | None:
        """The recorded register row for one capability id, if any."""
        row = self.conn.execute(
            "SELECT capability_id, owner, test_records FROM capability_registers WHERE capability_id=?",
            (capability_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "capability_id": str(row["capability_id"]),
            "owner": row["owner"],
            "test_records": int(row["test_records"] or 0),
        }

    def record_capability_revision(
        self,
        capability_id: str,
        regressions: int,
        improvement_records: int,
        divergence_cases: int,
        paired_runs: int,
        wall_clock_parity: int,
    ) -> None:
        """Append one capability revision row (AC-67/68)."""
        self.conn.execute(
            "INSERT INTO capability_revisions (capability_id, regressions, improvement_records,"
            " divergence_cases, paired_runs, wall_clock_parity, ts) VALUES (?,?,?,?,?,?,?)",
            (
                capability_id,
                int(regressions),
                int(improvement_records),
                int(divergence_cases),
                int(paired_runs),
                int(wall_clock_parity),
                time.time(),
            ),
        )
        self._commit()

    def capability_revisions(self, capability_id: str) -> builtins.list[dict[str, Any]]:
        """All recorded revisions for one capability id, oldest first."""
        return [
            {
                "capability_id": str(r["capability_id"]),
                "regressions": int(r["regressions"] or 0),
                "improvement_records": int(r["improvement_records"] or 0),
                "divergence_cases": int(r["divergence_cases"] or 0),
                "paired_runs": int(r["paired_runs"] or 0),
                "wall_clock_parity": bool(r["wall_clock_parity"]),
            }
            for r in self.conn.execute(
                "SELECT capability_id, regressions, improvement_records, divergence_cases,"
                " paired_runs, wall_clock_parity FROM capability_revisions"
                " WHERE capability_id=? ORDER BY id",
                (capability_id,),
            )
        ]

    def record_specialist(
        self,
        agent_id: str,
        domain: str,
        capability_set: int,
        owner_records: int,
        active_workers: int,
        worker_cap: int,
        spawns_beyond_cap: int,
    ) -> None:
        """Upsert one specialist record (one row per agent id)."""
        self.conn.execute(
            "INSERT INTO specialists (agent_id, domain, capability_set, owner_records,"
            " active_workers, worker_cap, spawns_beyond_cap, ts) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(agent_id) DO UPDATE SET domain=excluded.domain,"
            " capability_set=excluded.capability_set, owner_records=excluded.owner_records,"
            " active_workers=excluded.active_workers, worker_cap=excluded.worker_cap,"
            " spawns_beyond_cap=excluded.spawns_beyond_cap, ts=excluded.ts",
            (
                agent_id,
                domain,
                int(capability_set),
                int(owner_records),
                int(active_workers),
                int(worker_cap),
                int(spawns_beyond_cap),
                time.time(),
            ),
        )
        self._commit()

    def specialists(self) -> builtins.list[dict[str, Any]]:
        """All recorded specialist records, oldest first."""
        return [
            {
                "agent_id": str(r["agent_id"]),
                "domain": r["domain"],
                "capability_set": int(r["capability_set"] or 0),
                "owner_records": int(r["owner_records"] or 0),
                "active_workers": int(r["active_workers"] or 0),
                "worker_cap": int(r["worker_cap"] or 0),
                "spawns_beyond_cap": int(r["spawns_beyond_cap"] or 0),
            }
            for r in self.conn.execute(
                "SELECT agent_id, domain, capability_set, owner_records, active_workers,"
                " worker_cap, spawns_beyond_cap FROM specialists ORDER BY id"
            )
        ]

    def record_creator_run(
        self,
        run_id: str,
        high_severity_findings: int,
        promotions: int,
        refusal_records: int,
        credential_findings: int,
        secret_findings: int,
        high_severity_violations: int,
        exit_code: int,
    ) -> None:
        """Upsert one creator run row (one row per run id)."""
        self.conn.execute(
            "INSERT INTO creator_runs (run_id, high_severity_findings, promotions, refusal_records,"
            " credential_findings, secret_findings, high_severity_violations, exit_code, ts)"
            " VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(run_id) DO UPDATE SET high_severity_findings=excluded.high_severity_findings,"
            " promotions=excluded.promotions, refusal_records=excluded.refusal_records,"
            " credential_findings=excluded.credential_findings, secret_findings=excluded.secret_findings,"
            " high_severity_violations=excluded.high_severity_violations, exit_code=excluded.exit_code,"
            " ts=excluded.ts",
            (
                run_id,
                int(high_severity_findings),
                int(promotions),
                int(refusal_records),
                int(credential_findings),
                int(secret_findings),
                int(high_severity_violations),
                int(exit_code),
                time.time(),
            ),
        )
        self._commit()

    def creator_run(self, run_id: str) -> dict[str, Any] | None:
        """The recorded creator run for one run id, if any."""
        row = self.conn.execute(
            "SELECT run_id, high_severity_findings, promotions, refusal_records,"
            " credential_findings, secret_findings, high_severity_violations, exit_code"
            " FROM creator_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "run_id": str(row["run_id"]),
            "high_severity_findings": int(row["high_severity_findings"] or 0),
            "promotions": int(row["promotions"] or 0),
            "refusal_records": int(row["refusal_records"] or 0),
            "credential_findings": int(row["credential_findings"] or 0),
            "secret_findings": int(row["secret_findings"] or 0),
            "high_severity_violations": int(row["high_severity_violations"] or 0),
            "exit_code": int(row["exit_code"] or 0),
        }

    # ---- enterprise patterns, GSD mirrors, shelf, governance (M-2026-004) --
    def record_pattern_catalog(
        self,
        codebase: str,
        catalog_entries: int,
        owners: int,
        review_records: int,
        high_severity_violations: int,
    ) -> None:
        """Upsert one pattern catalog row (one row per codebase)."""
        self.conn.execute(
            "INSERT INTO pattern_catalogs (codebase, catalog_entries, owners,"
            " review_records, high_severity_violations, ts) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(codebase) DO UPDATE SET catalog_entries=excluded.catalog_entries,"
            " owners=excluded.owners, review_records=excluded.review_records,"
            " high_severity_violations=excluded.high_severity_violations, ts=excluded.ts",
            (codebase, int(catalog_entries), int(owners), int(review_records), int(high_severity_violations), time.time()),
        )
        self._commit()

    def pattern_catalogs(self) -> builtins.list[dict[str, Any]]:
        """All recorded pattern catalog rows, oldest first."""
        return [
            {
                "codebase": str(r["codebase"]),
                "catalog_entries": int(r["catalog_entries"] or 0),
                "owners": int(r["owners"] or 0),
                "review_records": int(r["review_records"] or 0),
                "high_severity_violations": int(r["high_severity_violations"] or 0),
            }
            for r in self.conn.execute(
                "SELECT codebase, catalog_entries, owners, review_records, high_severity_violations FROM pattern_catalogs ORDER BY id"
            )
        ]

    def record_gsd_phase_mirrors(
        self,
        phases_total: int,
        linear_issues: int,
        notion_pages: int,
        duplicate_titles: int,
        sub_issues: int,
        orphaned_sub_issues: int,
    ) -> None:
        """Append one GSD phase mirror aggregate row (AC-75/76)."""
        self.conn.execute(
            "INSERT INTO gsd_phase_mirrors (phases_total, linear_issues, notion_pages,"
            " duplicate_titles, sub_issues, orphaned_sub_issues, ts)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                int(phases_total),
                int(linear_issues),
                int(notion_pages),
                int(duplicate_titles),
                int(sub_issues),
                int(orphaned_sub_issues),
                time.time(),
            ),
        )
        self._commit()

    def gsd_phase_mirrors(self) -> builtins.list[dict[str, Any]]:
        """All recorded GSD phase mirror listings, oldest first."""
        return [
            {
                "phases_total": int(r["phases_total"] or 0),
                "linear_issues": int(r["linear_issues"] or 0),
                "notion_pages": int(r["notion_pages"] or 0),
                "duplicate_titles": int(r["duplicate_titles"] or 0),
                "sub_issues": int(r["sub_issues"] or 0),
                "orphaned_sub_issues": int(r["orphaned_sub_issues"] or 0),
            }
            for r in self.conn.execute(
                "SELECT phases_total, linear_issues, notion_pages, duplicate_titles,"
                " sub_issues, orphaned_sub_issues FROM gsd_phase_mirrors ORDER BY id"
            )
        ]

    def record_graph_status(
        self,
        nodes: int,
        predecessor_links: int,
        start_node: str,
        violations: int,
        stalled_nodes: int,
        stalled_unreported: int,
        owners: int,
        active_workers: int,
        worker_cap: int,
        p95_ms: float,
    ) -> None:
        """Append one graph status snapshot row (AC-77/78, NFR-P6)."""
        self.conn.execute(
            "INSERT INTO graph_statuses (nodes, predecessor_links, start_node, violations,"
            " stalled_nodes, stalled_unreported, owners, active_workers, worker_cap,"
            " p95_ms, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(nodes),
                int(predecessor_links),
                start_node,
                int(violations),
                int(stalled_nodes),
                int(stalled_unreported),
                int(owners),
                int(active_workers),
                int(worker_cap),
                float(p95_ms),
                time.time(),
            ),
        )
        self._commit()

    def graph_statuses(self) -> builtins.list[dict[str, Any]]:
        """All recorded graph status snapshots, oldest first."""
        return [
            {
                "nodes": int(r["nodes"] or 0),
                "predecessor_links": int(r["predecessor_links"] or 0),
                "start_node": r["start_node"],
                "violations": int(r["violations"] or 0),
                "stalled_nodes": int(r["stalled_nodes"] or 0),
                "stalled_unreported": int(r["stalled_unreported"] or 0),
                "owners": int(r["owners"] or 0),
                "active_workers": int(r["active_workers"] or 0),
                "worker_cap": int(r["worker_cap"] or 0),
                "p95_ms": float(r["p95_ms"] or 0),
            }
            for r in self.conn.execute(
                "SELECT nodes, predecessor_links, start_node, violations, stalled_nodes,"
                " stalled_unreported, owners, active_workers, worker_cap, p95_ms"
                " FROM graph_statuses ORDER BY id"
            )
        ]

    def record_tool_shelf_row(
        self,
        capability: str,
        catalog_rows: int,
        duplicate_rows: int,
        reuse_records: int,
        duplicate_requests: int,
        agents: int,
    ) -> None:
        """Upsert one shared shelf row (one row per capability)."""
        self.conn.execute(
            "INSERT INTO tool_shelf_rows (capability, catalog_rows, duplicate_rows,"
            " reuse_records, duplicate_requests, agents, ts) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(capability) DO UPDATE SET catalog_rows=excluded.catalog_rows,"
            " duplicate_rows=excluded.duplicate_rows, reuse_records=excluded.reuse_records,"
            " duplicate_requests=excluded.duplicate_requests, agents=excluded.agents,"
            " ts=excluded.ts",
            (capability, int(catalog_rows), int(duplicate_rows), int(reuse_records), int(duplicate_requests), int(agents), time.time()),
        )
        self._commit()

    def tool_shelf_rows(self) -> builtins.list[dict[str, Any]]:
        """All recorded shared shelf rows, oldest first."""
        return [
            {
                "capability": str(r["capability"]),
                "catalog_rows": int(r["catalog_rows"] or 0),
                "duplicate_rows": int(r["duplicate_rows"] or 0),
                "reuse_records": int(r["reuse_records"] or 0),
                "duplicate_requests": int(r["duplicate_requests"] or 0),
                "agents": int(r["agents"] or 0),
            }
            for r in self.conn.execute(
                "SELECT capability, catalog_rows, duplicate_rows, reuse_records,"
                " duplicate_requests, agents FROM tool_shelf_rows ORDER BY id"
            )
        ]

    def tool_shelf_row(self, capability: str) -> dict[str, Any] | None:
        """The recorded shelf row for one capability, if any."""
        row = self.conn.execute(
            "SELECT capability, catalog_rows, duplicate_rows, reuse_records,"
            " duplicate_requests, agents FROM tool_shelf_rows WHERE capability=?",
            (capability,),
        ).fetchone()
        if row is None:
            return None
        return {
            "capability": str(row["capability"]),
            "catalog_rows": int(row["catalog_rows"] or 0),
            "duplicate_rows": int(row["duplicate_rows"] or 0),
            "reuse_records": int(row["reuse_records"] or 0),
            "duplicate_requests": int(row["duplicate_requests"] or 0),
            "agents": int(row["agents"] or 0),
        }

    def record_improvement_proposals(
        self,
        sessions_checked: int,
        proposals: int,
        uncounted_gaps: int,
        dangling_links: int,
    ) -> None:
        """Append one improvement proposals aggregate row (AC-81/82)."""
        self.conn.execute(
            "INSERT INTO improvement_proposals (sessions_checked, proposals, uncounted_gaps, dangling_links, ts) VALUES (?,?,?,?,?)",
            (int(sessions_checked), int(proposals), int(uncounted_gaps), int(dangling_links), time.time()),
        )
        self._commit()

    def improvement_proposals(self) -> builtins.list[dict[str, Any]]:
        """All recorded improvement proposals aggregates, oldest first."""
        return [
            {
                "sessions_checked": int(r["sessions_checked"] or 0),
                "proposals": int(r["proposals"] or 0),
                "uncounted_gaps": int(r["uncounted_gaps"] or 0),
                "dangling_links": int(r["dangling_links"] or 0),
            }
            for r in self.conn.execute(
                "SELECT sessions_checked, proposals, uncounted_gaps, dangling_links FROM improvement_proposals ORDER BY id"
            )
        ]

    def record_promotion_gate(
        self,
        proposal_id: str,
        high_severity_findings: int,
        promotions: int,
        refusal_records: int,
        approval_records: int,
        test_records: int,
        credential_findings: int,
        secret_findings: int,
    ) -> None:
        """Upsert one promotion gate row (one row per proposal id)."""
        self.conn.execute(
            "INSERT INTO promotion_gates (proposal_id, high_severity_findings, promotions,"
            " refusal_records, approval_records, test_records, credential_findings,"
            " secret_findings, ts) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(proposal_id) DO UPDATE SET"
            " high_severity_findings=excluded.high_severity_findings,"
            " promotions=excluded.promotions, refusal_records=excluded.refusal_records,"
            " approval_records=excluded.approval_records, test_records=excluded.test_records,"
            " credential_findings=excluded.credential_findings,"
            " secret_findings=excluded.secret_findings, ts=excluded.ts",
            (
                proposal_id,
                int(high_severity_findings),
                int(promotions),
                int(refusal_records),
                int(approval_records),
                int(test_records),
                int(credential_findings),
                int(secret_findings),
                time.time(),
            ),
        )
        self._commit()

    def promotion_gates(self) -> builtins.list[dict[str, Any]]:
        """All recorded promotion gate rows, oldest first."""
        return [
            {
                "proposal_id": str(r["proposal_id"]),
                "high_severity_findings": int(r["high_severity_findings"] or 0),
                "promotions": int(r["promotions"] or 0),
                "refusal_records": int(r["refusal_records"] or 0),
                "approval_records": int(r["approval_records"] or 0),
                "test_records": int(r["test_records"] or 0),
                "credential_findings": int(r["credential_findings"] or 0),
                "secret_findings": int(r["secret_findings"] or 0),
            }
            for r in self.conn.execute(
                "SELECT proposal_id, high_severity_findings, promotions, refusal_records,"
                " approval_records, test_records, credential_findings, secret_findings"
                " FROM promotion_gates ORDER BY id"
            )
        ]

    def promotion_gate(self, proposal_id: str) -> dict[str, Any] | None:
        """The recorded promotion gate for one proposal id, if any."""
        row = self.conn.execute(
            "SELECT proposal_id, high_severity_findings, promotions, refusal_records,"
            " approval_records, test_records, credential_findings, secret_findings"
            " FROM promotion_gates WHERE proposal_id=?",
            (proposal_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "proposal_id": str(row["proposal_id"]),
            "high_severity_findings": int(row["high_severity_findings"] or 0),
            "promotions": int(row["promotions"] or 0),
            "refusal_records": int(row["refusal_records"] or 0),
            "approval_records": int(row["approval_records"] or 0),
            "test_records": int(row["test_records"] or 0),
            "credential_findings": int(row["credential_findings"] or 0),
            "secret_findings": int(row["secret_findings"] or 0),
        }

    def update(self, task_id: str, **fields: object) -> TaskRow:
        def assignment(k: str, v: object) -> tuple[str, Any]:
            if k not in _TASK_COLUMNS:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown task column: {k!r}", task_id=task_id)
            return f"{k}=?", json.dumps(v) if k in _JSON_COLS else v

        assignments = [assignment(k, v) for k, v in fields.items()]
        cols: list[str] = [col for col, _ in assignments]
        args: list[Any] = [arg for _, arg in assignments]
        cols.append("updated_at=?")
        args.append(time.time())
        args.append(task_id)
        with self.transaction():
            self._check_task_ownership(task_id)
            self.conn.execute(f"UPDATE tasks SET {', '.join(cols)} WHERE task_id=?", args)
            self._commit()
        return self.get(task_id)

    # ---- state machine (A01 only) ----------------------------------------
    def transition(self, task_id: str, to_state: TaskState | str, *, actor: str = "A01", reason: str = "") -> TaskRow:
        to_state = TaskState(to_state)
        # Caller reasons must not forge the exhaustion audit rows that
        # retry_metrics keys on; only transition()'s internal budget
        # path writes those reasons.
        if reason == RETRY_EXHAUSTION_REASON or reason.startswith(f"{RETRY_EXHAUSTION_REASON} for "):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "reason is reserved for retry-budget exhaustion audit rows",
                             task_id=task_id)
        # WR-02: read, legality/cap checks and every write run under one BEGIN IMMEDIATE write lock, so
        # concurrent callers serialize and a state change never commits without its audit row.
        with self.transaction():
            task = self.get(task_id)
            self._check_ownership(task["correlation_id"])
            from_state = TaskState(task["state"])
            try:
                # E3: shared fail-closed guard (swarm.fsm) behind LEGAL_TRANSITIONS. The ValueError
                # channel is translated so the outward contract stays byte-identical (SwarmError /
                # E_CONTRACT with the exact message below); the table stays the single source of truth.
                _fsm_require_legal(LEGAL_TRANSITIONS, from_state, to_state)
            except ValueError:
                raise SwarmError(
                    ErrorCode.E_CONTRACT, f"illegal transition {from_state.value} → {to_state.value} for {task_id}", task_id=task_id
                ) from None
            from .dataplane.schema import record_state  # lazy: taskstore import cost unchanged

            if record_state(self.conn, "CF-SWARM-01", "chart") == "authoritative":
                from .dataplane import statechart

                statechart.guard(self, task, to_state.value)
            extra = {}
            # U9: RETRY-edge budget, counted per (task, edge) from the existing
            # U3-stamped transition rows (no new store). Exhaustion escalates
            # via RETRY in one audited transaction, like the rework cap below.
            retry_exhausted = False
            retry_budget: dict[str, Any] | None = None
            retry_used = 0
            if (from_state, to_state) in RETRY_EDGES:
                retry_budget = retry_budget_for(
                    (from_state, to_state),
                    task_max_attempts=int(task["max_attempts"]) if task["max_attempts"] is not None else DEFAULT_MAX_ATTEMPTS,
                    overrides=getattr(self, "_retry_budgets", None) or None,
                )
                edge_used = self._retry_edge_count(task_id, from_state)
                explicit = (getattr(self, "_retry_budgets", None) or {}).get((from_state, to_state)) or {}
                # Default budgets are the task's total budget across edges in
                # the current progress window; an explicit per-edge
                # max_attempts override is honoured per-edge as configured.
                retry_used = edge_used if "max_attempts" in explicit else self._retry_total_count(task_id)
                retry_exhausted = retry_used + 1 > int(retry_budget["max_attempts"])
            if to_state is S.CHANGES_REQUESTED:
                loops = task["rework_loops"] + 1
                notes = task["notes_json"]
                # T-06-10: the next dispatch replaces notes result/meta and reuses the same attempt
                # number, so stash this attempt's failing evidence before rework supersedes it. One
                # entry per rework loop, bounded by MAX_REWORK_LOOPS. Inside this transaction, so the
                # stash commits or rolls back with the state change itself.
                prior = {k: notes[k] for k in ("result", "meta") if notes.get(k)}
                if prior:
                    history = notes.get("rework_evidence")
                    if not isinstance(history, list):
                        history = notes["rework_evidence"] = []
                    history.append(prior)
                if loops > MAX_REWORK_LOOPS:
                    to_state, reason = S.ESCALATED, f"rework loops exhausted ({loops - 1}); {reason}"
                    if prior:
                        extra["notes"] = json.dumps(notes)
                    if not _fsm_allowed(LEGAL_TRANSITIONS, from_state, S.ESCALATED):
                        # IN_REVIEW → CHANGES_REQUESTED → ESCALATED in one audited step
                        self._apply(task_id, from_state, S.CHANGES_REQUESTED, actor, "rework cap reached",
                                    correlation_id=task["correlation_id"])
                        from_state = S.CHANGES_REQUESTED
                else:
                    extra["rework_loops"] = loops
                    notes["verdicts_since"] = time.time() + 0.001
                    extra["notes"] = json.dumps(notes)
            if to_state in (S.CLAIMED,) and from_state in (S.PLANNED, S.RETRY, S.BLOCKED):
                attempt = task["attempt"] + 1
                if attempt > task["max_attempts"]:
                    raise SwarmError(ErrorCode.E_TIMEOUT, f"max_attempts exceeded for {task_id}", task_id=task_id)
                extra["attempt"] = attempt
            if to_state is S.APPROVED:
                if os.environ.get("SWARM_REQUIRE_KEY") == "1" and not real_key_configured():
                    raise SwarmError(ErrorCode.E_POLICY, "fail-closed: SWARM_REQUIRE_KEY=1 but no signing key configured", task_id=task_id)
                if not real_key_configured() and insecure_dev_key() is None:
                    raise SwarmError(ErrorCode.E_POLICY, "fail-closed: no signing key configured", task_id=task_id)
                # missing_gates includes a gate task's verified fail on an owned target (including itself)
                # even when notes.gates is []; a non-gate task with gates [] and no fail is unchanged.
                missing = self.missing_gates(task_id)
                if missing:
                    raise SwarmError(ErrorCode.E_POLICY, f"fail-closed: {task_id} lacks passing gates {missing}", task_id=task_id)
                # T-05-31: every path (reconcile, `orch_status --transition`, the runner) applies the issuer rule, not
                # only reconcile: a passing row whose gate task's result was never accepted approves nothing
                unaccepted = self.unaccepted_gates(task_id)
                if unaccepted:
                    raise SwarmError(
                        ErrorCode.E_POLICY, f"fail-closed: {task_id} has unaccepted gates {sorted(unaccepted)}", task_id=task_id
                    )
            if retry_exhausted:
                assert retry_budget is not None
                if not _fsm_allowed(LEGAL_TRANSITIONS, S.RETRY, RETRY_EXHAUSTION_STATE):
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"illegal transition {S.RETRY.value} → {RETRY_EXHAUSTION_STATE.value} for {task_id}: "
                                     f"retry exhaustion target is not a legal edge", task_id=task_id)
                self._apply(task_id, from_state, S.RETRY, actor,
                            f"{RETRY_EXHAUSTION_REASON} for {from_state.value}->RETRY "
                            f"({retry_used}/{retry_budget['max_attempts']}); {reason}",
                            correlation_id=task["correlation_id"])
                self._apply(task_id, S.RETRY, RETRY_EXHAUSTION_STATE, actor, RETRY_EXHAUSTION_REASON,
                            correlation_id=task["correlation_id"])
            else:
                self._apply(task_id, from_state, to_state, actor, reason,
                            correlation_id=task["correlation_id"], **extra)
        self._notify_committed()
        after = self.get(task_id)
        with self._tx_lock:
            if self._tx_depth:  # inside an enclosing transaction(): not committed yet
                self._pending_mirrors.append((task, after, reason))
                return after
        self._mirror_transition(task, after, reason)
        return after

    def _mirror_transition(self, before: TaskRow, after: TaskRow, reason: str) -> None:
        """Wave 4 continuum mirror of one committed transition (additive, fail-soft, off unless enabled):
        dual-write it onto the continuum ledger and flow. `before` is the row read under the write lock."""
        try:
            from . import continuum_adapter

            continuum_adapter.mirror_task_transition(before, after, reason=reason, store=self)
        except Exception:  # noqa: BLE001 - mirror never breaks the transition
            pass

    def _retry_cutoff_id(self, task_id: str) -> int:
        """Last audit row in which the task made progress (IN_REVIEW/APPROVED/DONE); retry attempts before it are stale."""
        placeholders = ",".join("?" * len(SATISFIED_STATES))
        row = self.conn.execute(
            f"SELECT COALESCE(MAX(id),0) FROM transitions WHERE task_id=? AND to_state IN ({placeholders})",
            (task_id, *sorted(SATISFIED_STATES)),
        ).fetchone()
        return int(row[0])

    def _retry_edge_count(self, task_id: str, from_state: TaskState) -> int:
        """Prior attempts on one (task, RETRY edge) in the current progress window."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM transitions WHERE task_id=? AND from_state=? AND to_state=? AND id>?",
            (task_id, from_state.value, S.RETRY.value, self._retry_cutoff_id(task_id)),
        ).fetchone()
        return int(row[0])

    def _retry_total_count(self, task_id: str) -> int:
        """All RETRY attempts in the current progress window, across edges."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM transitions WHERE task_id=? AND to_state=? AND id>?",
            (task_id, S.RETRY.value, self._retry_cutoff_id(task_id)),
        ).fetchone()
        return int(row[0])

    def retry_metrics(self, task_id: str | None = None) -> dict[str, Any]:
        """Per-attempt retry counters snapshot, derived on read from the
        U3-stamped transition rows: attempts per known RETRY edge (zero-
        initialised) plus budget exhaustions. Store-wide, or one task."""
        counts = {f"{frm.value}->{to.value}": 0 for frm, to in RETRY_EDGES}
        clauses, args = ["to_state=?"], [S.RETRY.value]
        if task_id is not None:
            clauses.append("task_id=?")
            args.append(task_id)

        def tally(frm: str, n: int) -> None:
            key = f"{frm}->{S.RETRY.value}"
            if key in counts:
                counts[key] = int(n)

        each_star(tally, self.conn.execute(
            f"SELECT from_state, COUNT(*) FROM transitions WHERE {' AND '.join(clauses)} GROUP BY from_state", args
        ))
        # Exact, case-sensitive match on the RETRY->ESCALATED exhaustion step only:
        # `=` (BINARY) avoids SQLite LIKE's ASCII case-insensitivity and prefix spoofing.
        # The exact reason alone is caller-suppliable on a manual RETRY->ESCALATED
        # transition, so also require the budget path's immediately preceding row:
        # the ->RETRY audit row whose reason carries the structured
        # "<reason> for <FROM>->RETRY (<used>/<max>); ..." discriminator that
        # transition() writes in the same transaction before escalating.
        _prefix = f"{RETRY_EXHAUSTION_REASON} for "
        xclauses = ["t.from_state=?", "t.to_state=?", "t.reason=?",
                    "EXISTS (SELECT 1 FROM transitions p WHERE p.id="
                    "(SELECT MAX(p2.id) FROM transitions p2 WHERE p2.task_id=t.task_id AND p2.id<t.id) "
                    "AND p.task_id=t.task_id AND p.to_state=? AND substr(p.reason,1,?)=?)"]
        xargs: list[Any] = [S.RETRY.value, RETRY_EXHAUSTION_STATE.value, RETRY_EXHAUSTION_REASON,
                            S.RETRY.value, len(_prefix), _prefix]
        if task_id is not None:
            xclauses.append("t.task_id=?")
            xargs.append(task_id)
        exhausted = int(self.conn.execute(
            f"SELECT COUNT(*) FROM transitions t WHERE {' AND '.join(xclauses)}", xargs
        ).fetchone()[0])
        return {"attempts_by_edge": counts, "exhausted": exhausted}

    def _notify_committed(self) -> None:
        """Post-commit observer: refresh `live.json` (best effort). Skipped inside an enclosing transaction() (not yet
        committed) and never raises; it runs after the write lock is released.

        The transition write-effect (`telemetry.refresh_live` → `live.json`)
        is part of the frozen parity manifest (SW-1) and is restored exactly
        as on origin/main for that reason: the Rust leg declares the same
        effect, so removing it diverges the harness by one entry. No
        Python-only effect is added here. `live_truth` derives on read for
        `--cross-project`/`swarm_live`, and `live_truth.regenerate` remains
        the operator-triggered atomic write of the same document."""
        with self._tx_lock:
            if self._tx_depth:
                self._live_dirty = True  # refreshed by the outermost transaction() once it has committed
                return
        try:
            from . import telemetry  # lazy: keeps taskstore import cost unchanged

            telemetry.refresh_live(db_path=self.path, conn=self.conn)  # the commit is visible to the connection that made it
        except Exception:  # noqa: BLE001 - observer must never fail a committed transition
            import logging

            logging.getLogger("swarm.telemetry").warning("live.json refresh failed", exc_info=True)

    def _apply(self, task_id: str, from_state: TaskState, to_state: TaskState, actor: str, reason: str,
               correlation_id: str | None = None, **extra: object) -> None:
        """State write conditional on from_state plus its audit row; the caller's transaction() commits both."""
        bad = [k for k in extra if k not in _APPLY_EXTRA_COLUMNS]
        if bad:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown task column(s): {bad}", task_id=task_id)
        cols = ["state=?", *(f"{k}=?" for k in extra), "updated_at=?"]
        args: list[Any] = [to_state.value, *extra.values(), time.time(), task_id, from_state.value]
        cur = self.conn.execute(f"UPDATE tasks SET {', '.join(cols)} WHERE task_id=? AND state=?", args)
        if cur.rowcount != 1:
            raise SwarmError(ErrorCode.E_CONTRACT, f"concurrent transition on {task_id}: expected {from_state.value}", task_id=task_id)
        self._log(task_id, from_state, to_state, actor, reason)
        from . import loop_contract  # lazy: keeps taskstore import cost unchanged

        loop_contract.emit_transition(
            table="swarm.taskstore", entity_kind="task", entity_id=task_id,
            frm=from_state.value, to=to_state.value, guards=transition_guards(to_state),
            correlation_id=correlation_id, state_dir=self.path.parent,
        )

    def _log(self, task_id: str, from_state: TaskState | None, to_state: TaskState, actor: str, reason: str) -> None:
        self.conn.execute(
            "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts, table_version)"
            " VALUES (?,?,?,?,?,?,?)",
            (task_id, from_state.value if from_state else None, to_state.value, actor, reason,
             time.time(), _transition_table_version("transitions")),
        )

    def history(self, task_id: str) -> builtins.list[TaskRow]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM transitions WHERE task_id=? ORDER BY id", (task_id,))]

    # ---- gates ------------------------------------------------------------
    def record_verdict(self, task_id: str, envelope: dict[str, Any]) -> None:
        """Store a signed gate.verdict envelope as a row on task_id (the envelope's own task_id).

        SW-6: at intake the verdict's ledger binding is assessed
        (swarm.ledger_gates.assess_verdict against the local runlog)
        and emitted as a `gate.assessment` runlog event — fail-open,
        and the signed envelope itself is never mutated.
        """
        p = validate_verdict(envelope)
        if p["task_id"] != task_id:
            raise SwarmError(ErrorCode.E_CONTRACT, f"verdict names {p['task_id']!r}, recorded on {task_id!r}", task_id=task_id)
        with self.transaction():
            task = self.get(task_id)
            self._check_ownership(task["correlation_id"])
            now = time.time()
            self.conn.execute(
                "INSERT INTO verdicts (task_id, gate, verdict, agent_id, findings, expires_at, ts,"
                " envelope_json, sig) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    p["gate"],
                    p["verdict"],
                    envelope["source"],
                    json.dumps(p["findings"]),
                    now + p["expires_s"],
                    now,
                    json.dumps(envelope),
                    envelope["sig"],
                ),
            )
            try:
                from . import ledger_gates, runlog

                state_dir = self.path.parent
                assessment = ledger_gates.assess_verdict(
                    envelope, verifier=ledger_gates.RunlogLedgerVerifier(state_dir=state_dir))
                correlation = envelope.get("correlation_id")
                runlog.emit("gate.assessment", ledger_gates.assessment_event(assessment),
                            source="swarm.taskstore",
                            correlation_id=correlation if isinstance(correlation, str) else None,
                            task_id=task_id, state_dir=state_dir)
            except Exception:  # noqa: BLE001 - the assessment never blocks verdict intake
                pass
            self._commit()

    def latest_verdicts(self, task_id: str, *, include_stale: bool = False, verified_only: bool = False) -> dict[str, TaskRow]:
        """Latest verdict per gate. Verdicts issued before the task's last rework loop are stale
        (the producer changed the artifact) and are ignored unless include_stale=True.
        verified_only=True drops rows whose signed envelope does not verify or disagrees with the row or task."""
        task = self.get(task_id)
        out = self._latest_rows(task, include_stale=include_stale)
        if verified_only:
            now = time.time()
            out = {g: d for g, d in out.items() if self._check_row(task, g, d, now) in _VERIFIED}
        return out

    def _latest_rows(self, task: TaskRow, *, include_stale: bool = False) -> dict[str, TaskRow]:
        """Highest-id row per gate of `task`, inserted at or after its last rework unless include_stale."""
        since = 0.0 if include_stale else _verdicts_since(task)

        def decoded(r: sqlite3.Row) -> TaskRow:
            d = dict(r)
            d["findings"] = json.loads(d["findings"])
            return d

        rows = self.conn.execute("SELECT * FROM verdicts WHERE task_id=? AND ts>=? ORDER BY id", (task["task_id"], since))
        return {d["gate"]: d for d in (decoded(r) for r in rows)}

    def required_gates(self, task_id: str) -> builtins.list[str]:
        """Gates from risk class, unless the plan overrides them via notes.gates (e.g. [] for
        non-code tasks such as requirements or docs, or gate tasks themselves)."""
        return _gates_of(self.get(task_id))

    def _check_row(self, task: TaskRow, gate: str, row: TaskRow | None, now: float) -> str:
        """Verify one verdict row of `task` against its signed envelope. Returns ok | fail | expired
        (signature verified and current) or absent | unsigned | bad-sig | mismatch | stale | dry-run (not
        trustworthy for this task). mismatch: the signed gate/task_id/verdict disagree with the row, or the
        envelope's correlation_id is not the task's. stale: the signed issued_at precedes the task's last rework
        (notes.verdicts_since), even when the row itself was re-inserted after it. dry-run: a signed dry_run
        verdict on a task that A01 did not dispatch in a runner dry-run (notes.dry_run)."""
        if row is None:
            return "absent"
        if not row.get("envelope_json"):
            return "unsigned"
        try:
            env = json.loads(row["envelope_json"])
            p = validate_verdict(env)
        except Exception:  # any corrupt/forged envelope is untrusted, never an abort of missing_gates/reconcile
            return "bad-sig"
        if p["gate"] != gate or p["task_id"] != task["task_id"] or p["verdict"] != row["verdict"]:
            return "mismatch"
        if env["correlation_id"] != task["correlation_id"]:
            return "mismatch"
        try:
            if float(p["issued_at"]) < _verdicts_since(task):
                return "stale"
        except (KeyError, TypeError, ValueError):
            return "mismatch"
        if p.get("dry_run") and not task["notes_json"].get("dry_run"):
            return "dry-run"
        try:
            if not float(p["issued_at"]) + float(p["expires_s"]) > now:
                return "expired"
        except (KeyError, TypeError, ValueError):
            return "mismatch"
        if p["verdict"] not in ("pass", "waive"):
            return "fail"
        return "ok"

    def _owned_target_fail(self, task: TaskRow, now: float) -> str | None:
        """Gate name when a verified current fail sits on a target this gate task owns.

        Ownership is notes.gate_for, which the plan may set to the gate task itself. A fail on another
        owned target counts only when this task issued it (signed gate_task). A fail recorded on the
        gate task itself counts either way: notes.gates [] must not hide it. None for a non-gate task,
        so an empty notes.gates override there still means no required gates.
        """
        notes = task.get("notes_json") or {}
        gate = notes.get("gate")
        targets = notes.get("gate_for")
        if not isinstance(gate, str) or not gate or not isinstance(targets, list):
            return None
        tid = task["task_id"]

        def failed_on(target_id: object) -> str | None:
            if not isinstance(target_id, str) or not target_id:
                return None
            try:
                target = task if target_id == tid else self.get(target_id)
            except SwarmError:
                # Parity contract (reconcile-vector fixtures seed gate tasks whose
                # gate_for names capabilities, not tasks): a missing owned target
                # is skipped here. Verdict enforcement for real rows happens at
                # intake (U11), not in this transition-time check.
                return None
            row = self._latest_rows(target).get(gate)
            if row is None or self._check_row(target, gate, row, now) != "fail":
                return None
            if target_id == tid:
                return gate
            try:
                issuer = validate_verdict(json.loads(row["envelope_json"])).get("gate_task")
            except Exception:  # noqa: BLE001 - an unreadable envelope is not a fail this task recorded
                return None
            if issuer == tid:
                return gate
            return None

        return first(failed_on, targets)

    def missing_gate_reasons(self, task_id: str) -> dict[str, str]:
        """Required gates lacking a verified, current, unexpired pass/waive verdict → reason, in required order.

        A gate task that recorded a verified current fail on a target it owns (notes.gate_for, including
        itself) is missing that gate with reason "fail", even when notes.gates is empty. A non-gate task
        with notes.gates [] is unchanged.
        """
        task = self.get(task_id)
        latest = self._latest_rows(task)
        now = time.time()
        checked = ((g, self._check_row(task, g, latest.get(g), now)) for g in _gates_of(task))
        out = {g: reason for g, reason in checked if reason != "ok"}
        owned = self._owned_target_fail(task, now)
        if owned is not None and owned not in out:
            out[owned] = "fail"
        return out

    def missing_gates(self, task_id: str) -> builtins.list[str]:
        return list(self.missing_gate_reasons(task_id))

    def unaccepted_gates(self, task_id: str, reasons: dict[str, str] | None = None) -> dict[str, str]:
        """T-05-11/T-05-31: required gates of `task_id` whose current row passes (a gate in `reasons`, default
        missing_gate_reasons, is already reported as missing and skipped) but was recorded by a gate task (the signed
        `gate_task`) whose result has not been accepted: leased, refused (review verdict mismatch), FAILED, BLOCKED, RETRY,
        ESCALATED or CANCELLED. → {gate: "unaccepted"}. Such a row may be contradicted by its own gate agent, so it never
        approves the target. A row with no `gate_task` (written outside a gate task) counts as accepted; an unreadable
        envelope or a gate task that does not exist fails closed."""
        if reasons is None:
            reasons = self.missing_gate_reasons(task_id)
        latest = self.latest_verdicts(task_id)

        def accepted(g: str) -> bool:
            try:
                issuer = validate_verdict(json.loads(latest[g]["envelope_json"])).get("gate_task")
                return issuer is None or self.get(issuer)["state"] in ACCEPTED_ISSUER_STATES
            except Exception:  # noqa: BLE001 - any unreadable envelope or unknown issuer is untrusted
                return False

        return {g: "unaccepted" for g in self.required_gates(task_id)
                if g not in reasons and g in latest and not accepted(g)}

    def gate_verdict_since(self, target: str, *, gate: str, gate_task_id: str, since: float) -> bool:
        """True when a `gate` row on `target` holds a verifying signed envelope for that gate and target that
        gate task `gate_task_id`'s script issued at or after `since` (its lease start): proof the script ran for
        this lease. Pass/fail does not matter; malformed or forged rows are skipped."""
        return self.gate_verdict_value_since(target, gate=gate, gate_task_id=gate_task_id, since=since) is not None

    def gate_verdict_value_since(self, target: str, *, gate: str, gate_task_id: str, since: float) -> str | None:
        """The signed verdict of the latest row gate_verdict_since accepts (same filtering), else None."""

        def signed(r: sqlite3.Row) -> tuple[str] | None:
            try:
                p = validate_verdict(json.loads(r["envelope_json"]))
                if p["gate"] == gate and p["task_id"] == target and p.get("gate_task") == gate_task_id and float(p["issued_at"]) >= since:
                    return (cast(str, p["verdict"]),)  # validate_verdict only checks that the key exists; a signed verdict is a string
            except Exception:
                return None
            return None

        found = first(signed, self.conn.execute("SELECT envelope_json FROM verdicts WHERE task_id=? AND gate=? ORDER BY id DESC", (target, gate)))
        return None if found is None else found[0]

    # ---- artifacts --------------------------------------------------------
    def add_artifact(self, task_id: str, *, kind: str, uri: str, version: str = "1", digest: str = "", producer: str = "") -> None:
        with self.transaction():
            task = self.get(task_id)
            self._check_ownership(task["correlation_id"])
            self.conn.execute(
                "INSERT INTO artifacts (task_id, kind, uri, version, digest, producer, ts) VALUES (?,?,?,?,?,?,?)",
                (task_id, kind, uri, version, digest, producer, time.time()),
            )
            outputs = task["outputs"] + [{"kind": kind, "uri": uri, "version": version, "digest": digest}]
            self.update(task_id, outputs=outputs)

    # ---- DAG helpers ------------------------------------------------------
    def deps_satisfied(self, task: TaskRow, tasks: builtins.list[TaskRow] | None = None) -> bool:
        """A dependency is satisfied once its work is complete (IN_REVIEW/APPROVED/DONE).
        Gates are a separate ledger: gate tasks consume IN_REVIEW work, and a failing gate
        pulls the producer back to CHANGES_REQUESTED, which un-satisfies its dependants."""
        tasks = tasks or self.list(correlation_id=task["correlation_id"])
        ok = {t["task_id"] for t in tasks if t["state"] in SATISFIED_STATES}
        return all(d in ok for d in task["depends_on"])

    def ready(self, correlation_id: str | None = None) -> builtins.list[TaskRow]:
        """Schedulable tasks: PLANNED/RETRY (or CREATED/VALIDATED) with all dependencies satisfied."""
        tasks = self.list(correlation_id=correlation_id)
        return [
            t
            for t in tasks
            if t["state"] in (S.PLANNED.value, S.RETRY.value, S.CREATED.value, S.VALIDATED.value) and self.deps_satisfied(t, tasks)
        ]

    def _row(self, row: sqlite3.Row) -> TaskRow:
        d = dict(row)
        # Parity contract (transition_matrix vec-row-corrupt-*): a corrupt cell
        # refuses the command instead of degrading. Do not guard this: the
        # vectors pin refusal-on-corrupt as intended behavior.
        d.update({c: json.loads(d[c] or ("{}" if c == "budget" else "[]")) for c in _JSON_COLS})
        try:
            d["notes_json"] = json.loads(d["notes"]) if d.get("notes") else {}
            if not isinstance(d["notes_json"], dict):
                d["notes_json"] = {}
        except json.JSONDecodeError:
            d["notes_json"] = {}
        return d

    def set_notes(self, task_id: str, **kv: object) -> TaskRow:
        """Merge kv into notes; re-read and write under one write lock so concurrent writers keep each other's keys."""
        with self.transaction():
            task = self.get(task_id)
            self._check_ownership(task["correlation_id"])
            notes = task["notes_json"]
            notes.update(kv)
            self.update(task_id, notes=json.dumps(notes))
        return self.get(task_id)

    def append_feedback(self, task_id: str, entry: dict[str, Any]) -> TaskRow:
        """Append entry to notes.feedback in one transaction; parallel gate scripts and runner threads lose none."""
        with self.transaction():
            task = self.get(task_id)
            self._check_ownership(task["correlation_id"])
            notes = task["notes_json"]
            notes.setdefault("feedback", []).append(entry)
            self.update(task_id, notes=json.dumps(notes))
        return self.get(task_id)

    # ---- admissions (W1 AC-07/08/09/11) ----------------------------------
    # Writes require a writable store. On a read_only store the admission
    # tables may not exist (schema runs only on writable open), so the read
    # APIs degrade to None/[]/0 via a table-exists guard instead of a sqlite error.
    @staticmethod
    def _admission_depth(value: object) -> int:
        """Iterative nesting depth: scalar 0, []/{} 1, each nested level adds 1."""
        stack: list[tuple[object, int]] = [(value, 0)]

        def visit() -> int:
            """Pop one node, queue its children, return its level (0 for a scalar)."""
            item, depth = stack.pop()
            if isinstance(item, dict):
                children: Iterable[object] = item.values()
            elif isinstance(item, (list, tuple)):
                children = item
            else:
                return 0
            level = depth + 1
            stack.extend((v, level) for v in children)
            return level

        return max(emit_while(lambda: stack, lambda: (visit(),)), default=0)

    @classmethod
    def _admission_payload_bytes(cls, payload: bytes | str | dict[str, Any] | builtins.list[Any]) -> bytes:
        """Normalize payload to bytes and validate before any txn write:
        oversize (>1_000_000 bytes), malformed JSON (bytes/str starting with {/[),
        or nesting deeper than 32 each raise E_INPUT."""
        if isinstance(payload, (dict, list)):
            try:
                raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            except (TypeError, ValueError, RecursionError) as exc:
                raise SwarmError(ErrorCode.E_INPUT, "admission payload malformed") from exc
            if len(raw) > 1_000_000:
                raise SwarmError(ErrorCode.E_INPUT, "admission payload oversize")
            if cls._admission_depth(payload) > 32:
                raise SwarmError(ErrorCode.E_INPUT, "admission payload too deep")
            return raw
        if isinstance(payload, str):
            raw = payload.encode("utf-8")
        elif isinstance(payload, bytes):
            raw = payload
        else:
            raise SwarmError(ErrorCode.E_INPUT, "admission payload malformed: unsupported payload type")
        if len(raw) > 1_000_000:
            raise SwarmError(ErrorCode.E_INPUT, "admission payload oversize")
        if raw.strip()[:1] in (b"{", b"["):
            try:
                parsed = json.loads(raw)
            except (ValueError, UnicodeDecodeError, RecursionError) as exc:
                raise SwarmError(ErrorCode.E_INPUT, "admission payload malformed") from exc
            if cls._admission_depth(parsed) > 32:
                raise SwarmError(ErrorCode.E_INPUT, "admission payload too deep")
            raw = json.dumps(parsed, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return raw

    @staticmethod
    def _admission_receipt(row: sqlite3.Row, *, created: bool) -> dict[str, Any]:
        return {
            "key": row["idempotency_key"],
            "correlation_id": row["correlation_id"],
            "payload_hash": row["payload_hash"],
            "generation": row["generation"],
            "state": row["state"],
            "owner": row["owner"],
            "created": created,
            "created_at": row["created_at"],
        }

    def _has_table(self, name: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def _fetch_admission(self, key: str) -> sqlite3.Row | None:
        found: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM admissions WHERE idempotency_key=?", (key,)
        ).fetchone()
        return found

    def _require_writable(self) -> None:
        if int(self.conn.execute("PRAGMA query_only").fetchone()[0]):
            raise SwarmError(ErrorCode.E_INPUT, "admission writes require a writable store")

    @staticmethod
    def _require_correlation(correlation_id: object) -> str:
        if not isinstance(correlation_id, str) or not correlation_id:
            raise SwarmError(ErrorCode.E_INPUT, "admission correlation_id must be non-empty")
        return correlation_id

    def admit(self, *, key: str, correlation_id: str, payload: bytes | str | dict[str, Any] | builtins.list[Any]) -> dict[str, Any]:
        """Idempotently admit `payload` under `key` for `correlation_id` (writable store only).

        Returns a receipt dict with key, correlation_id, payload_hash, generation,
        state, owner, created and created_at. Re-admitting the same key with the
        same payload returns the stored row with created=False (even when that row
        was CANCELLED); the same key with a different payload raises E_INPUT.
        A new key under a cancelled correlation raises E_INPUT."""
        if not isinstance(key, str) or not key:
            raise SwarmError(ErrorCode.E_INPUT, "admission key must be non-empty")
        if not isinstance(correlation_id, str) or not correlation_id:
            raise SwarmError(ErrorCode.E_INPUT, "admission correlation_id must be non-empty")
        raw = self._admission_payload_bytes(payload)
        self._require_writable()
        payload_hash = hashlib.sha256(raw).hexdigest()
        now = time.time()
        with self.transaction():
            existing = self._fetch_admission(key)
            if existing is not None:
                if existing["correlation_id"] != correlation_id:
                    raise SwarmError(ErrorCode.E_INPUT, "idempotency key belongs to a different correlation")
                if existing["payload_hash"] != payload_hash:
                    raise SwarmError(ErrorCode.E_INPUT, "idempotency key reused with different payload")
                return self._admission_receipt(existing, created=False)
            if self.conn.execute(
                "SELECT 1 FROM cancelled_correlations WHERE correlation_id=?", (correlation_id,)
            ).fetchone() is not None:
                raise SwarmError(ErrorCode.E_INPUT, "correlation cancelled")
            gen_row = self.conn.execute(
                "SELECT generation, owner FROM admission_generations WHERE correlation_id=?", (correlation_id,)
            ).fetchone()
            generation = int(gen_row["generation"]) if gen_row is not None else 0
            owner = str(gen_row["owner"] or "") if gen_row is not None else ""
            cur = self.conn.execute(
                "INSERT INTO admissions (idempotency_key, correlation_id, payload_hash, generation, state, owner, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(idempotency_key) DO NOTHING",
                (key, correlation_id, payload_hash, generation, "ADMITTED", owner, now, now),
            )
            if cur.rowcount == 1:
                row = self._fetch_admission(key)
                if row is None:
                    raise SwarmError(ErrorCode.E_INTERNAL, "admission row vanished after insert")
                return self._admission_receipt(row, created=True)
            row = self._fetch_admission(key)
            if row is None:
                raise SwarmError(ErrorCode.E_INTERNAL, "admission row vanished after conflict")
            if row["correlation_id"] != correlation_id:
                raise SwarmError(ErrorCode.E_INPUT, "idempotency key belongs to a different correlation")
            if row["payload_hash"] != payload_hash:
                raise SwarmError(ErrorCode.E_INPUT, "idempotency key reused with different payload")
            return self._admission_receipt(row, created=False)

    def get_admission(self, key: str) -> dict[str, Any] | None:
        """Receipt for `key` (same shape as admit, with created=False), or None.
        Returns None on a read_only store whose file predates the admissions tables."""
        if not self._has_table("admissions"):
            return None
        row = self._fetch_admission(key)
        return self._admission_receipt(row, created=False) if row is not None else None

    def list_admissions(self, correlation_id: str) -> builtins.list[dict[str, Any]]:
        """Receipts for `correlation_id` ordered by created_at, key (created=False shape).
        Returns [] on a read_only store whose file predates the admissions tables."""
        if not self._has_table("admissions"):
            return []
        rows = self.conn.execute(
            "SELECT * FROM admissions WHERE correlation_id=? ORDER BY created_at, idempotency_key",
            (correlation_id,),
        ).fetchall()
        return [self._admission_receipt(r, created=False) for r in rows]

    def request_cancel(self, *, correlation_id: str, reason: str = "") -> dict[str, Any]:
        """Cancel `correlation_id` (writable store only): record the first cancel
        (reason is first-write-wins) and flip its ADMITTED rows to CANCELLED.
        Idempotent. Returns correlation_id, already_cancelled and cancelled_keys
        (rows flipped by this call)."""
        self._require_correlation(correlation_id)
        self._require_writable()
        now = time.time()
        with self.transaction():
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO cancelled_correlations (correlation_id, reason, requested_at) VALUES (?,?,?)",
                (correlation_id, reason or "", now),
            )
            already_cancelled = cur.rowcount == 0
            cur = self.conn.execute(
                "UPDATE admissions SET state='CANCELLED', updated_at=? WHERE correlation_id=? AND state='ADMITTED'",
                (now, correlation_id),
            )
            return {
                "correlation_id": correlation_id,
                "already_cancelled": already_cancelled,
                "cancelled_keys": int(cur.rowcount or 0),
            }

    def claim_ownership(self, *, correlation_id: str, owner: str = "") -> int:
        """Fence `correlation_id` to `owner` (writable store only): bump its
        generation (starting at 1) and return the new generation."""
        self._require_correlation(correlation_id)
        self._require_writable()
        with self.transaction():
            self.conn.execute(
                "INSERT INTO admission_generations (correlation_id, generation, owner) VALUES (?,1,?)"
                " ON CONFLICT(correlation_id) DO UPDATE SET"
                " generation=admission_generations.generation+1, owner=excluded.owner",
                (correlation_id, owner or ""),
            )
            row = self.conn.execute(
                "SELECT generation FROM admission_generations WHERE correlation_id=?", (correlation_id,)
            ).fetchone()
            return int(row["generation"]) if row is not None else 0

    def current_generation(self, correlation_id: str) -> int:
        """Current fencing generation for `correlation_id`, or 0 when none.
        Returns 0 on a read_only store whose file predates the admission tables."""
        self._require_correlation(correlation_id)
        if not self._has_table("admission_generations"):
            return 0
        row = self.conn.execute(
            "SELECT generation FROM admission_generations WHERE correlation_id=?", (correlation_id,)
        ).fetchone()
        return int(row["generation"]) if row is not None else 0

    def assert_generation(self, *, correlation_id: str, generation: int) -> None:
        """Raise E_INPUT (no conflict-specific ErrorCode exists) when `generation`
        is not the current generation for `correlation_id`."""
        self._require_correlation(correlation_id)
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise SwarmError(ErrorCode.E_INPUT, "generation must be an int")
        current = self.current_generation(correlation_id)
        if int(generation) != current:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"stale generation {generation} for correlation {correlation_id}: current generation is {current}",
            )
