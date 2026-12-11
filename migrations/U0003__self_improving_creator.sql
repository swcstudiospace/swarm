-- Rollback U0003 for V0003__self_improving_creator.sql (M-2026-003) — Self-improving creator persistence
-- SQLite undo file. DROPs are destructive by policy, so this file is rehearsed
-- in the ephemeral shadow database only and must never run against a populated
-- `.swarm/tasks.db` without L4 human approval. The forward direction of this
-- migration is additive and carries the `destructive: false` verdict; the
-- rollback exists so `data_migration_check` reports the least-reversibility gap
-- as none (V/U pair present) and so `migration.rollback.plan` is executable.
-- Task: T6dc4-data; correlation: 6dc4dd92-ad0a-45e3-9512-30ecd1d7a287.

DROP TABLE IF EXISTS creator_runs;
DROP TABLE IF EXISTS specialists;
DROP TABLE IF EXISTS capability_revisions;
DROP TABLE IF EXISTS capability_registers;
DROP TABLE IF EXISTS creator_gaps;
DROP TABLE IF EXISTS creator_requests;
