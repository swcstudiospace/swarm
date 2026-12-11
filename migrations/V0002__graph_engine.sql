-- Migration M-2026-002 (file version 0002) — Graph-engine persistence
-- Engine: sqlite (`.swarm/tasks.db`). Python is the single writer of this
-- schema: the canonical DDL lives in `swarm/taskstore.py` (`_SCHEMA`); this
-- file adds five tables that make the graph-specialization operations of
-- API-GsdQualityGate 1.2.0 (contracts/gsd-quality-gate.yaml, digest
-- sha256:677e2cce0da984752e2f1935249f8fea84e38357de1f0676baa3ef7bb8323611)
-- traceable per task after the fact, instead of recomputing them in memory:
-- graph edges for validateGraph/computeReadyOrder (AC-39, AC-40),
-- capability bindings for getBindings (AC-41, AC-42), parity coverage for
-- getParityCoverage (AC-43, AC-44), orchestrate receipts for
-- submitOrchestrate (AC-45, AC-46) and quality snapshots for
-- getQualityCrates (AC-47, AC-48). Blueprint v2.6 (docs/architecture/
-- blueprint.md) container graph-engine (layer core); ADR-0008 (accepted):
-- no new infrastructure, Python stays the default engine, worker cap 30.
-- Every statement is `CREATE TABLE IF NOT EXISTS` with no `ALTER TABLE`,
-- no `DROP`, no `CREATE INDEX` and no FOREIGN KEY constraint, so applying
-- it to a populated database is additive-only and a no-op on re-apply.
-- Joins stay by TEXT logical key (`task_id`, `correlation_id`,
-- `capability`) enforced in `swarm/taskstore.py`, matching the baseline
-- M-2026-001 convention. The undo pair `U0002__graph_engine.sql` is the
-- rollback script for shadow/disaster rehearsal only.
-- Task: T74c2-data; correlation: 74c21365-b306-464b-bed8-4a60f55c495a;
-- contract: API-GsdQualityGate 1.2.0 (contracts/gsd-quality-gate.yaml).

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
CREATE TABLE IF NOT EXISTS quality_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT, crate_id TEXT NOT NULL,
  language TEXT NOT NULL, findings INTEGER DEFAULT 0, ts REAL,
  UNIQUE (crate_id, language)
);
