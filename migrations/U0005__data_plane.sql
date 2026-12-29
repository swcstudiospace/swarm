-- Rollback U0005 for V0005__data_plane.sql (M-2026-005). Destructive: rehearse in a shadow database only,
-- never against a populated `.swarm/tasks.db` without L4 human approval.
-- NOTE: Plane.__init__ recreates these tables on the next data-plane touch of the store, so a
-- rollback is only durable while no data-plane code runs against this store afterwards.

DROP TRIGGER IF EXISTS dp_chart_guard;
DROP TABLE IF EXISTS dp_outbox;
DROP TABLE IF EXISTS dp_mailbox;
DROP TABLE IF EXISTS dp_transitions;
DROP TABLE IF EXISTS dp_records;
