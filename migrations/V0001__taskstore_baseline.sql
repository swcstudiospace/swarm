-- Migration M-2026-001 (file version 0001) — Task-store baseline
-- Engine: sqlite (`.swarm/tasks.db`). Python is the single writer of this
-- schema: the canonical DDL lives in `swarm/taskstore.py` (`_SCHEMA`); this
-- file pins that shape as an idempotent, forward-only baseline. It adds no
-- column, index or constraint relative to `_SCHEMA`, and every statement is
-- `CREATE TABLE IF NOT EXISTS`, so applying it to a populated database is a
-- no-op (A03 blueprint v2.5: keep the Python-owned `tasks.db` schema; no DDL
-- change). The undo pair `U0001__taskstore_baseline.sql` is the rollback
-- script for shadow/disaster rehearsal only.
-- Task: T2484-data; correlation: 24844b3d-8121-45d5-8189-71e5302ff6c9;
-- contract: API-GsdQualityGate 1.1.0 (contracts/gsd-quality-gate.yaml).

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
CREATE TABLE IF NOT EXISTS transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, from_state TEXT, to_state TEXT,
  actor TEXT, reason TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS verdicts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, gate TEXT, verdict TEXT,
  agent_id TEXT, findings TEXT, expires_at REAL, ts REAL, envelope_json TEXT, sig TEXT
);
CREATE TABLE IF NOT EXISTS artifacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, uri TEXT,
  version TEXT, digest TEXT, producer TEXT, ts REAL
);
