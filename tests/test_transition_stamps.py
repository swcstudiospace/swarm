"""U3 (FSM-CORE, HITL-07): transitions persist (state, table_version).

New audit rows are stamped at the owning write site; legacy unstamped
rows stay readable (replay inference is logged, never silent); the
forward migration is additive-only and idempotent; rollback restores
the pre-migration rows exactly; replay resolution refuses unknown
versions loudly.
"""
from __future__ import annotations

import logging
import sqlite3

import pytest

from swarm import loop_contract
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import (
    TaskStore,
    forward_transition_stamps,
    rollback_transition_stamps,
    snapshot_transitions,
    transition_stamp_parity,
)


def _legacy_conn(path) -> sqlite3.Connection:
    """Pre-U3 shape: transitions/workpool_transitions without stamps."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,"
        " from_state TEXT, to_state TEXT, actor TEXT, reason TEXT, ts REAL)"
    )
    conn.execute(
        "CREATE TABLE workpool_transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, pool_id TEXT,"
        " from_state TEXT, to_state TEXT, event TEXT, actor TEXT, reason TEXT, ts REAL)"
    )
    conn.execute("INSERT INTO transitions VALUES (1,'T1',NULL,'CREATED','system','created',1.0)")
    conn.execute("INSERT INTO transitions VALUES (2,'T1','CREATED','VALIDATED','A01','ok',2.0)")
    conn.execute(
        "INSERT INTO workpool_transitions VALUES (1,'P1',NULL,'formed',NULL,'A01','formed',1.0)"
    )
    conn.commit()
    return conn


def test_new_transition_rows_carry_stamp(tmp_path):
    store = TaskStore(tmp_path / "t.db")
    store.create(task_id="T1", correlation_id="C1", capability="x")
    history = store.history("T1")
    assert history and all(r["table_version"] == "1" for r in history)
    assert history[0]["to_state"] == "CREATED"  # the (state, table_version) pair
    store.close()


def test_forward_is_additive_idempotent_and_parity_is_stamp_only(tmp_path):
    conn = _legacy_conn(tmp_path / "legacy.db")
    before = snapshot_transitions(conn)
    report = forward_transition_stamps(conn)
    assert report == {"table": "transitions", "added_column": True,
                      "stamped_rows": 2, "table_version": "1"}
    after = snapshot_transitions(conn)
    parity = transition_stamp_parity(before, after)
    assert parity["parity_ok"]
    assert {d["field"] for d in parity["field_diffs"]} == {"table_version"}
    # second run: no-op
    again = forward_transition_stamps(conn)
    assert again["added_column"] is False and again["stamped_rows"] == 0
    assert snapshot_transitions(conn) == after
    conn.close()


def test_forward_on_fully_stamped_table_issues_no_update(tmp_path):
    """Re-opening an already-migrated store must not take a write lock:
    the second forward run probes for NULL rows via the partial index
    over unstamped rows (O(1) when none, not a full scan) and skips
    the UPDATE and any DDL."""
    conn = _legacy_conn(tmp_path / "legacy.db")
    forward_transition_stamps(conn)
    plan = " ".join(
        str(row[-1]) for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM transitions WHERE table_version IS NULL LIMIT 1"
        )
    )
    assert "idx_transitions_table_version_null" in plan
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        again = forward_transition_stamps(conn)
    finally:
        conn.set_trace_callback(None)
    assert again["added_column"] is False and again["stamped_rows"] == 0
    assert not any(
        s.lstrip().upper().startswith(("UPDATE", "CREATE", "ALTER"))
        for s in statements
    )
    conn.close()


def test_rollback_restores_pre_migration_rows_byte_identical(tmp_path):
    conn = _legacy_conn(tmp_path / "legacy.db")
    before = snapshot_transitions(conn)
    forward_transition_stamps(conn)
    report = rollback_transition_stamps(conn)
    assert report["dropped_column"] is True
    assert snapshot_transitions(conn) == before
    assert rollback_transition_stamps(conn)["dropped_column"] is False  # idempotent
    conn.close()


def test_taskstore_open_backfills_legacy_store(tmp_path):
    path = tmp_path / "legacy.db"
    _legacy_conn(path).close()
    store = TaskStore(path)  # opening runs the additive forward migration
    rows = snapshot_transitions(store.conn)
    assert [r["table_version"] for r in rows] == ["1", "1"]
    store.close()


def test_replay_resolution_stamped_unstamped_and_unknown(caplog):
    stamped = loop_contract.resolve_replay_table("swarm.taskstore", "1")
    assert stamped["inferred"] is False and stamped["version"] == "1"
    assert stamped["entry"]["states"]

    with caplog.at_level(logging.WARNING, logger="swarm.loop_contract"):
        inferred = loop_contract.resolve_replay_table("swarm.taskstore", None)
    assert inferred["inferred"] is True and inferred["version"] == "1"
    assert "inferring" in caplog.text  # fallback is logged, never silent

    with pytest.raises(SwarmError) as exc:
        loop_contract.resolve_replay_table("swarm.taskstore", "99")
    assert exc.value.code is ErrorCode.E_CONTRACT
    assert "99" in str(exc.value)

    rec = loop_contract.resolve_replay_for_record(
        "swarm.taskstore", {"to_state": "VALIDATED", "table_version": "1"})
    assert rec["state"] == "VALIDATED" and rec["inferred"] is False
    legacy = loop_contract.resolve_replay_for_record(
        "swarm.taskstore", {"to_state": "VALIDATED"})
    assert legacy["inferred"] is True and legacy["state"] == "VALIDATED"
