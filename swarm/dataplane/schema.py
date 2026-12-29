"""Canonical DDL of the data plane tables (mirrored by migrations/V0005) and the cheap reads hot paths use."""
from __future__ import annotations

import sqlite3

from ..errors import ErrorCode, SwarmError

SCHEMA = """
CREATE TABLE IF NOT EXISTS dp_records (
  feature TEXT NOT NULL, key TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL,
  data TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (feature, key)
);
CREATE TABLE IF NOT EXISTS dp_transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, feature TEXT NOT NULL, key TEXT NOT NULL,
  from_state TEXT NOT NULL, to_state TEXT NOT NULL, actor TEXT NOT NULL, ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dp_mailbox (
  actor_id TEXT NOT NULL, seq INTEGER NOT NULL, message TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY (actor_id, seq)
);
CREATE TABLE IF NOT EXISTS dp_outbox (
  stream TEXT PRIMARY KEY, cursor INTEGER NOT NULL, attempt INTEGER NOT NULL, retry_at REAL NOT NULL,
  overflow INTEGER NOT NULL
);
"""


def installed(conn: sqlite3.Connection) -> bool:
    """True once any data plane feature has been used on this store; hot paths do nothing before that."""
    cached = getattr(conn, "_dp_installed", None)
    if cached is not None:
        return bool(cached)
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dp_records'").fetchone() is not None
    try:
        conn._dp_installed = found  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - a connection that refuses attributes simply stays uncached
        pass
    return found


def record_state(conn: sqlite3.Connection, feature: str, key: str) -> str | None:
    """State of one record, or None when the record (or the whole data plane) does not exist."""
    if not installed(conn):
        return None
    row = conn.execute("SELECT state FROM dp_records WHERE feature=? AND key=?", (feature, key)).fetchone()
    return None if row is None else str(row[0])


def refuse_held_phase(conn: sqlite3.Connection, phase_id: str) -> None:
    """PhaseStateStore: the stage of a phase held by CF-SWARM-02 does not move."""
    if record_state(conn, "CF-SWARM-02", phase_id) in ("held", "resumed"):
        raise SwarmError(ErrorCode.E_CONTRACT, f"phase {phase_id} is held; release it first", field="holds")
