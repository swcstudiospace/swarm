-- Migration M-2026-003 (file version 0003) — Self-improving creator persistence
-- Engine: sqlite (`.swarm/tasks.db`). Python is the single writer of this
-- schema: the canonical DDL lives in `swarm/taskstore.py` (`_SCHEMA`); this
-- file adds six tables that make the self-improving creator operations of
-- API-GsdQualityGate 1.4.0 (contracts/gsd-quality-gate.yaml, digest
-- sha256:ac0b3a8762272967d7db72ae2e1dfa73aef7d663134e3dad7c707bb543676a3b)
-- traceable per task after the fact, instead of recomputing them in memory:
-- creator requests for submitCreatorRequest (AC-61, AC-62),
-- gap listings for listCreatorGaps (AC-63, AC-64),
-- register rows for registerCapability (AC-65, AC-66),
-- revisions for reviseCapability (AC-67, AC-68; NFR-P5),
-- specialists for createSpecialist (AC-69, AC-70),
-- and creator runs for getCreatorGate (AC-71, AC-72; NFR-S5, NFR-C3).
-- Blueprint v2.8 (docs/architecture/blueprint.md) containers tool-creator
-- and capability-register (layer core); ADR-0010 (accepted): no new
-- infrastructure, Python stays the default engine, worker cap 30, native
-- exports hold at 18, automatic retry stays off.
-- Every statement is `CREATE TABLE IF NOT EXISTS` with no `ALTER TABLE`,
-- no `DROP`, no `CREATE INDEX` and no FOREIGN KEY constraint, so applying
-- it to a populated database is additive-only and a no-op on re-apply.
-- Joins stay by TEXT logical key (`capability_id`, `agent_id`, `run_id`,
-- `request_id`) enforced in `swarm/taskstore.py`, matching the baseline
-- M-2026-001 and graph-engine M-2026-002 conventions. The undo pair
-- `U0003__self_improving_creator.sql` is the rollback script for
-- shadow/disaster rehearsal only.
-- Task: T6dc4-data; correlation: 6dc4dd92-ad0a-45e3-9512-30ecd1d7a287;
-- contract: API-GsdQualityGate 1.4.0 (contracts/gsd-quality-gate.yaml).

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
