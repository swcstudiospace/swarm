-- Migration M-2026-005 (file version 0005) - data plane lifecycle records
-- Engine: sqlite (`.swarm/tasks.db`). Canonical DDL: `swarm/dataplane/schema.py`.
-- Additive only: `CREATE TABLE IF NOT EXISTS`, no `ALTER`, no `DROP`; a no-op on re-apply.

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
