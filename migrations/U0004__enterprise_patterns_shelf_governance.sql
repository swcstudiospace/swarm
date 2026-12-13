-- Rollback U0004 for V0004__enterprise_patterns_shelf_governance.sql (M-2026-004) — Enterprise patterns, GSD mirrors, shelf and governance persistence
-- SQLite undo file. DROPs are destructive by policy, so this file is rehearsed
-- in the ephemeral shadow database only and must never run against a populated
-- `.swarm/tasks.db` without L4 human approval. The forward direction of this
-- migration is additive and carries the `destructive: false` verdict; the
-- rollback exists so `data_migration_check` reports the least-reversibility gap
-- as none (V/U pair present) and so `migration.rollback.plan` is executable.
-- Task: T5059-data; correlation: 505972c3-00fa-4952-8539-2a3392721f09.

DROP TABLE IF EXISTS promotion_gates;
DROP TABLE IF EXISTS improvement_proposals;
DROP TABLE IF EXISTS tool_shelf_rows;
DROP TABLE IF EXISTS graph_statuses;
DROP TABLE IF EXISTS gsd_phase_mirrors;
DROP TABLE IF EXISTS pattern_catalogs;
