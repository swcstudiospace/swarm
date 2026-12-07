"""SWU-1: the Workpool object, its FSM, its persistence, its contract table.

The workpool is the decomposition + parallel-execution object the operator's
model always named and the engine never had: formed over a correlation's
subtask DAG, it owns the lanes, the capacity, the join and its own lifecycle
FSM (swarm.workpool, registered in the Loop Contract). These tests pin the
table's legality, the store's round-trip and audit behaviour, the F1 envelope
emission, and the registry's coverage of the new table.
"""
from __future__ import annotations

import pytest

from swarm import loop_contract
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import TaskStore
from swarm.workpool import (
    TERMINAL_STATES,
    TRANSITIONS,
    PoolEvent,
    PoolState,
    next_state,
)


@pytest.fixture()
def captured(monkeypatch):
    events: list[dict] = []
    loop_contract.set_sink(events.append)
    yield events
    loop_contract.set_sink(None)


def test_every_declared_transition_is_legal():
    for (state, event), target in TRANSITIONS.items():
        assert next_state(state, event) is target


def test_terminal_states_have_no_exits():
    for state in TERMINAL_STATES:
        for event in PoolEvent:
            with pytest.raises(SwarmError) as exc:
                next_state(state, event)
            assert exc.value.code is ErrorCode.E_CONTRACT


def test_illegal_pairs_refuse():
    for state, event in [
        (PoolState.FORMED, PoolEvent.JOIN_COMPLETE),
        (PoolState.FORMED, PoolEvent.LANE_RUNNING),
        (PoolState.JOINING, PoolEvent.LANE_RUNNING),
        (PoolState.HELD, PoolEvent.JOIN_COMPLETE),
        (PoolState.RUNNING, PoolEvent.BEGIN_DISPATCH),
    ]:
        with pytest.raises(SwarmError):
            next_state(state, event)


def test_lifecycle_walk_and_loop_back():
    state = PoolState.FORMED
    state = next_state(state, PoolEvent.BEGIN_DISPATCH)
    state = next_state(state, PoolEvent.LANE_RUNNING)
    assert state is PoolState.RUNNING
    state = next_state(state, PoolEvent.LOOP_BACK)  # a lane re-opened its dependents
    assert state is PoolState.DISPATCHING
    state = next_state(state, PoolEvent.LANE_RUNNING)
    state = next_state(state, PoolEvent.ALL_LANES_TERMINAL)
    assert state is PoolState.JOINING
    state = next_state(state, PoolEvent.JOIN_COMPLETE)
    assert state is PoolState.COMPLETED


def test_unknown_state_or_event_strings_raise_typed():
    for state, event in [("bogus", "hold"), ("formed", "bogus"), ("bogus", "bogus")]:
        with pytest.raises(SwarmError) as exc:
            next_state(state, event)
        assert exc.value.code is ErrorCode.E_CONTRACT


def test_hold_and_resume():
    state = next_state(PoolState.RUNNING, PoolEvent.HOLD)
    assert state is PoolState.HELD
    assert next_state(state, PoolEvent.RESUME) is PoolState.DISPATCHING


def _store(tmp_path) -> TaskStore:
    return TaskStore(tmp_path / "tasks.db")


def test_create_get_list_round_trip(tmp_path):
    store = _store(tmp_path)
    pool = store.create_workpool("pool-1", "corr-1", graph_id="g-1", capacity=3,
                                 waves=[["t1", "t2"], ["t3"]])
    assert pool.state is PoolState.FORMED
    assert pool.capacity == 3
    assert pool.lanes == ("t1", "t2", "t3")
    assert pool.waves == (("t1", "t2"), ("t3",))
    got = store.get_workpool("pool-1")
    assert got == pool
    assert store.list_workpools("corr-1") == [pool]
    assert store.list_workpools("corr-other") == []
    assert store.get_workpool("nope") is None


def test_create_is_idempotent(tmp_path):
    store = _store(tmp_path)
    first = store.create_workpool("pool-1", "corr-1", capacity=2, waves=[["t1"]])
    again = store.create_workpool("pool-1", "corr-1", capacity=9, waves=[["zz"]])
    assert again == first  # the original record stands; no IntegrityError, no silent overwrite
    rows = store.conn.execute("SELECT COUNT(*) FROM workpool_transitions WHERE pool_id='pool-1'").fetchone()[0]
    assert rows == 1  # one formation audit row, not two


def test_create_rejects_zero_capacity(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(SwarmError) as exc:
        store.create_workpool("pool-0", "corr-1", capacity=0)
    assert exc.value.code is ErrorCode.E_INPUT


def test_transition_persists_and_audits(tmp_path):
    store = _store(tmp_path)
    store.create_workpool("pool-1", "corr-1", waves=[["t1"]])
    pool = store.transition_workpool("pool-1", PoolEvent.BEGIN_DISPATCH, actor="A01", reason="run start")
    assert pool.state is PoolState.DISPATCHING
    rows = store.conn.execute(
        "SELECT from_state, to_state, event, actor FROM workpool_transitions WHERE pool_id='pool-1' ORDER BY id"
    ).fetchall()
    assert [(r[0], r[1], r[2], r[3]) for r in rows] == [
        (None, "formed", None, "A01"),
        ("formed", "dispatching", "begin_dispatch", "A01"),
    ]
    assert store.get_workpool("pool-1").state is PoolState.DISPATCHING


def test_illegal_transition_leaves_state_unchanged(tmp_path):
    store = _store(tmp_path)
    store.create_workpool("pool-1", "corr-1")
    with pytest.raises(SwarmError) as exc:
        store.transition_workpool("pool-1", PoolEvent.JOIN_COMPLETE)
    assert exc.value.code is ErrorCode.E_CONTRACT
    assert store.get_workpool("pool-1").state is PoolState.FORMED


def test_transition_unknown_event_string_raises_typed(tmp_path):
    store = _store(tmp_path)
    store.create_workpool("pool-1", "corr-1")
    with pytest.raises(SwarmError) as exc:
        store.transition_workpool("pool-1", "bogus-event")
    assert exc.value.code is ErrorCode.E_INPUT
    assert store.get_workpool("pool-1").state is PoolState.FORMED


def test_transition_unknown_pool_refuses(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(SwarmError) as exc:
        store.transition_workpool("ghost", PoolEvent.BEGIN_DISPATCH)
    assert exc.value.code is ErrorCode.E_INPUT


def test_transitions_emit_f1_events(tmp_path, captured):
    store = _store(tmp_path)
    store.create_workpool("pool-1", "corr-9", graph_id="g-9", waves=[["t1"]])
    store.transition_workpool("pool-1", "begin_dispatch")
    pool_events = [e for e in captured if e["table"] == "swarm.workpool"]
    assert len(pool_events) == 2
    entry, step = pool_events
    assert entry["from"] is None and entry["to"] == "formed"  # entry event: creation
    assert step["from"] == "formed" and step["to"] == "dispatching" and step["event"] == "begin_dispatch"
    assert step["entity"] == {"kind": "workpool", "id": "pool-1"}
    assert step["correlation_id"] == "corr-9" and step["graph_id"] == "g-9"
    for ev in pool_events:  # every emitted event validates against the live registry
        loop_contract.validate_event(ev)


def test_registry_covers_workpool_table():
    tables = loop_contract.extract_tables()
    assert "swarm.workpool" in tables
    entry = tables["swarm.workpool"]
    assert entry["kind"] == "event-transitions"
    assert entry["version"] == loop_contract.TABLE_VERSIONS["swarm.workpool"]
    assert set(entry["terminal"]) == {s.value for s in TERMINAL_STATES}
    on_disk = loop_contract.load_registry()
    assert on_disk["tables"]["swarm.workpool"]["digest"] == entry["digest"]
    loop_contract.validate_registry(on_disk)
