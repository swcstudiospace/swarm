"""E17 (P-SPE-20 Phase 5, SPE-47421; absorbs SPE-46169 + SPE-46160): workpool
observability completion — the live projection fed by genuine Workpool
records, and five-layer trace spans assembled from workpool lifecycle events.

Named verification:
- a projection test fed by genuine pool records (not Task Store rows alone),
  plus restart re-derivation from those records;
- a trace query over a real workpool run showing assembled spans for its
  lifecycle events;
- the telemetry / loop-trace suites stay green (run alongside this file).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swarm import loop_trace, runlog, telemetry
from swarm.schema import load_schema, validate
from swarm.taskstore import TaskStore
from swarm.workpool import PoolState
from swarm.workpool_runtime import LaneTask, WorkpoolRuntime, form_workpool

CORR = "corr-e17"
POOL = "pool-e17"


def _store(tmp_path: Path) -> TaskStore:
    return TaskStore(tmp_path / "tasks.db")


def _lanes(store: TaskStore) -> list[LaneTask]:
    """Three lane tasks in the store (t1, t2 independent; t3 joins them) plus
    their LaneTask handles."""
    for task_id, deps in (("t1", ()), ("t2", ()), ("t3", ("t1", "t2"))):
        store.create(task_id=task_id, correlation_id=CORR, capability="test",
                     depends_on=list(deps))
    return [
        LaneTask(task_id="t1", fn=lambda ctx: "a"),
        LaneTask(task_id="t2", fn=lambda ctx: "b"),
        LaneTask(task_id="t3", fn=lambda ctx: "c", depends_on=("t1", "t2")),
    ]


def _run_pool(store: TaskStore) -> WorkpoolRuntime:
    lanes = _lanes(store)
    pool = form_workpool(store, POOL, CORR, lanes, capacity=2, graph_id="g-e17")
    rt = WorkpoolRuntime(store=store, pool=pool,
                         pool_factory=lambda n, name: ThreadPoolExecutor(max_workers=n))
    result = rt.run(lanes)
    rt.shutdown()
    assert result.ok and result.completed == 3
    return rt


# ---- projection fed by genuine pool records (SPE-46169) --------------------


def test_projection_is_fed_by_genuine_pool_records(tmp_path):
    store = _store(tmp_path)
    _run_pool(store)
    assert store.get_workpool(POOL).state is PoolState.COMPLETED

    snap = telemetry.derive_snapshot(db_path=tmp_path / "tasks.db", correlation_id=CORR)
    assert not validate(snap, load_schema(telemetry.LIVE_SCHEMA))  # still a valid swarm.live.v1 document

    # The pools list is the genuine Workpool record, not a synthesis from task rows.
    assert len(snap["pools"]) == 1
    rec = snap["pools"][0]
    assert rec["pool_id"] == POOL and rec["correlation_id"] == CORR
    assert rec["source"] == "workpool"
    assert rec["state"] == "completed"  # the pool FSM's own state
    assert rec["capacity"] == 2 and rec["graph_id"] == "g-e17"
    assert rec["waves"] == [["t1", "t2"], ["t3"]]
    assert rec["lanes"] == ["t1", "t2", "t3"]
    assert set(rec["lane_states"]) == {"t1", "t2", "t3"}
    raw = {t: store.conn.execute("SELECT state FROM tasks WHERE task_id=?", (t,)).fetchone()[0]
           for t in ("t1", "t2", "t3")}
    assert rec["lane_states"] == raw

    # The singular pool record is backed by that record, not the correlation synonym.
    pool = snap["pool"]
    assert pool["pool_id"] == POOL and pool["pool_id"] != CORR
    assert pool["source"] == "workpool" and pool["workpool_state"] == "completed"
    assert pool["capacity"] == 2 and pool["graph_id"] == "g-e17"
    assert pool["waves"] == [["t1", "t2"], ["t3"]]


def test_restart_rederivation_from_pool_records(tmp_path):
    store = _store(tmp_path)
    _run_pool(store)
    before = telemetry.derive_snapshot(db_path=tmp_path / "tasks.db", correlation_id=CORR)
    store.conn.close()

    # Restart: a brand-new store object over the same file, and a derivation
    # that opens its own read-only connection — nothing in memory carries over.
    reopened = _store(tmp_path)
    assert reopened.get_workpool(POOL).state is PoolState.COMPLETED
    after = telemetry.derive_snapshot(db_path=tmp_path / "tasks.db", correlation_id=CORR)
    reopened.conn.close()

    assert after["pools"] == before["pools"]
    assert after["pool"]["pool_id"] == before["pool"]["pool_id"] == POOL
    assert after["pool"]["workpool_state"] == before["pool"]["workpool_state"] == "completed"
    assert after["pool"]["waves"] == before["pool"]["waves"]


def test_projection_without_pool_records_keeps_synthesis(tmp_path):
    store = _store(tmp_path)
    store.create(task_id="solo", correlation_id=CORR, capability="test")
    snap = telemetry.derive_snapshot(db_path=tmp_path / "tasks.db", correlation_id=CORR)
    assert "pools" not in snap  # the key appears only when genuine pool records feed it
    assert snap["pool"]["pool_id"] == CORR  # the pre-E17 synthesis, untouched
    assert "source" not in snap["pool"] and "workpool_state" not in snap["pool"]


def test_projection_reflects_pool_state_mid_lifecycle(tmp_path):
    store = _store(tmp_path)
    store.create(task_id="t1", correlation_id=CORR, capability="test")
    store.create_workpool(POOL, CORR, graph_id="g-e17", capacity=3, waves=[["t1"]])
    store.transition_workpool(POOL, "begin_dispatch")
    snap = telemetry.derive_snapshot(db_path=tmp_path / "tasks.db", correlation_id=CORR)
    assert snap["pools"][0]["state"] == "dispatching"
    assert snap["pool"]["workpool_state"] == "dispatching" and snap["pool"]["capacity"] == 3


# ---- five-layer trace spans for workpool lifecycle events (SPE-46160) ------


def test_trace_query_over_real_workpool_run(tmp_path):
    store = _store(tmp_path)
    _run_pool(store)

    spans = loop_trace.pool_spans_from_runlog(CORR, POOL, state_dir=tmp_path)
    states = [s["state"] for s in spans]
    assert states == ["formed", "dispatching", "running", "joining", "completed"]
    assert [s["event"] for s in spans] == [None, "begin_dispatch", "lane_running", "all_lanes_terminal", "join_complete"]
    # Ledger order: real int seqs from the F1 events, strictly increasing, no proxies.
    seqs = [s["seq"] for s in spans]
    assert all(isinstance(s, int) for s in seqs) and seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all("seq_proxy" not in s for s in spans)
    # The spans chain: each transition starts where the previous one ended.
    assert spans[0]["from"] is None
    for prev, nxt in zip(spans, spans[1:]):
        assert nxt["from"] == prev["state"]
    assert all(s["pool_id"] == POOL and s["correlation_id"] == CORR and s["graph_id"] == "g-e17" for s in spans)
    assert all(s["at"] for s in spans)  # runlog records stamp the span times

    records = runlog.read_events(correlation_id=CORR, event_type="loop.transition", state_dir=tmp_path)
    result = loop_trace.trace_for_pool(CORR, POOL, events=records)
    assert result["spans"] == spans
    present = [e for e in result["trace"] if not e.get("absent")]
    absent = [e for e in result["trace"] if e.get("absent")]
    assert [e["state"] for e in present] == states
    assert all(e["layer"] == "swarm" and e["origin"] == "swarm.workpool" for e in present)
    assert [e["layer"] for e in absent] == ["ultrathink", "workbook", "realm", "pstack"]


def test_pool_spans_from_bare_f1_events_and_filtering(tmp_path):
    store = _store(tmp_path)
    store.create_workpool(POOL, CORR, waves=[["t1"]])
    store.transition_workpool(POOL, "begin_dispatch")
    store.create_workpool("pool-other", CORR, waves=[["t1"]])

    records = loop_trace.pool_spans_from_runlog(CORR, POOL, state_dir=tmp_path)
    assert [s["state"] for s in records] == ["formed", "dispatching"]  # the other pool is filtered out

    bare = [{"table": "swarm.workpool", "kind": "transition",
             "entity": {"kind": "workpool", "id": POOL}, "from": "dispatching", "to": "running",
             "event": "lane_running", "seq": 41, "correlation_id": CORR, "graph_id": None},
            {"table": "swarm.lifecycle", "kind": "transition",
             "entity": {"kind": "task", "id": "t1"}, "from": None, "to": "running",
             "event": None, "seq": 42, "correlation_id": CORR, "graph_id": None}]
    spans = loop_trace.pool_spans(bare)
    assert len(spans) == 1  # non-workpool tables never assemble into pool spans
    assert spans[0]["state"] == "running" and spans[0]["seq"] == 41 and spans[0]["span_id"] == f"{POOL}@41"

    with pytest.raises(Exception):
        loop_trace.pool_spans("not-records")
