-- Rollback U0002 for V0002__graph_engine.sql (M-2026-002) — Graph-engine persistence
-- SQLite undo file. DROPs are destructive by policy, so this file is rehearsed
-- in the ephemeral shadow database only and must never run against a populated
-- `.swarm/tasks.db` without L4 human approval. The forward direction of this
-- migration is additive and carries the `destructive: false` verdict; the
-- rollback exists so `data_migration_check` reports the least-reversibility gap
-- as none (V/U pair present) and so `migration.rollback.plan` is executable.
-- Task: T74c2-data; correlation: 74c21365-b306-464b-bed8-4a60f55c495a.

DROP TABLE IF EXISTS quality_snapshots;
DROP TABLE IF EXISTS orchestrate_receipts;
DROP TABLE IF EXISTS parity_coverage;
DROP TABLE IF EXISTS capability_bindings;
DROP TABLE IF EXISTS graph_edges;
