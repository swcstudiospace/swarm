-- Migration M-2026-004 (file version 0004) — Enterprise patterns, GSD mirrors, shelf and governance persistence
-- Engine: sqlite (`.swarm/tasks.db`). Python is the single writer of this
-- schema: the canonical DDL lives in `swarm/taskstore.py` (`_SCHEMA`); this
-- file adds six tables that make the enterprise operations of
-- API-GsdQualityGate 1.5.0 (contracts/gsd-quality-gate.yaml, digest
-- sha256:46d33546db8698b6cde34472671ca3652957b6a778ef64879bf9e79e5bd47a3f)
-- traceable per task after the fact, instead of recomputing them in memory:
-- pattern catalog for getPatternCatalog (AC-73, AC-74),
-- GSD phase mirrors for listGsdPhaseMirrors (AC-75, AC-76),
-- graph status for getGraphStatus (AC-77, AC-78; NFR-P6),
-- shared shelf for searchToolShelf (AC-79, AC-80),
-- improvement proposals for listImprovementProposals (AC-81, AC-82),
-- and promotion gate for getPromotionGate (AC-83, AC-84; NFR-S6, NFR-C4).
-- Blueprint v2.9 (docs/architecture/blueprint.md) containers pattern-catalog,
-- shared-shelf and governance-gate (layer core); ADR-0011 (accepted):
-- no new infrastructure, Python stays the default engine, worker cap 30,
-- native exports hold at 18.
-- Every statement is `CREATE TABLE IF NOT EXISTS` with no `ALTER TABLE`,
-- no `DROP`, no `CREATE INDEX` and no FOREIGN KEY constraint, so applying
-- it to a populated database is additive-only and a no-op on re-apply.
-- Joins stay by TEXT logical key (`codebase`, `capability`, `proposal_id`)
-- enforced in `swarm/taskstore.py`, matching the baseline M-2026-001,
-- graph-engine M-2026-002 and creator M-2026-003 conventions. The undo pair
-- `U0004__enterprise_patterns_shelf_governance.sql` is the rollback script
-- for shadow/disaster rehearsal only.
-- Task: T5059-data; correlation: 505972c3-00fa-4952-8539-2a3392721f09;
-- contract: API-GsdQualityGate 1.5.0 (contracts/gsd-quality-gate.yaml).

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
