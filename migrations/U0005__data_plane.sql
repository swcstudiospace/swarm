-- Rollback U0005 for V0005__data_plane.sql (M-2026-005). Destructive: rehearse in a shadow database only,
-- never against a populated `.swarm/tasks.db` without L4 human approval.

DROP TRIGGER IF EXISTS dp_chart_guard;
DROP TABLE IF EXISTS dp_outbox;
DROP TABLE IF EXISTS dp_mailbox;
DROP TABLE IF EXISTS dp_transitions;
DROP TABLE IF EXISTS dp_records;
