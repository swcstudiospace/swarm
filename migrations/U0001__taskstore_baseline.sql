-- Rollback U0001 for V0001__taskstore_baseline.sql (M-2026-001) — Task-store baseline
-- SQLite undo file. DROPs are destructive by policy, so this file is rehearsed
-- in the ephemeral shadow database only and must never run against a populated
-- `.swarm/tasks.db` without L4 human approval. The forward direction of this
-- migration is additive and carries the `destructive: false` verdict; the
-- rollback exists so `data_migration_check` reports the least-reversibility gap
-- as none (V/U pair present) and so `migration.rollback.plan` is executable.
-- Task: T2484-data; correlation: 24844b3d-8121-45d5-8189-71e5302ff6c9.

DROP TABLE IF EXISTS artifacts;
DROP TABLE IF EXISTS verdicts;
DROP TABLE IF EXISTS transitions;
DROP TABLE IF EXISTS tasks;
