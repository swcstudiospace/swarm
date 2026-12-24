"""U8 (FSM-CORE): Workpool + Tracker-Sync under the Loop Contract.

G2: workpool lifecycle transitions and tracker-sync state writes emit via
``loop_contract.emit_transition`` under their pinned tables; the former
bypass sites (TrackerSync/SyncQueue direct writes, silent WorkpoolRuntime
refusals) are routed through the single-writer adapters or fenced typed.
Run first against the pre-change tree: tracker/sync-queue envelopes are
absent, the tables are unknown, and WP-4 refusals leave no audit row.
"""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm import loop_contract  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.fake_tracker import FakeTrackerAdapter  # noqa: E402
from swarm.phase_content import extract_phase_content  # noqa: E402
from swarm.sync_queue import SyncQueue  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402
from swarm.tracker_sync import TrackerSync  # noqa: E402
from swarm.workpool import PoolEvent  # noqa: E402
from swarm.workpool_runtime import LaneTask, WorkpoolRuntime, form_workpool  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "sync" / "planning"


@pytest.fixture(autouse=True)
def _capture_sink():
    captured: list[dict] = []
    loop_contract.set_sink(captured.append)
    yield captured
    loop_contract.set_sink(None)


def _events(captured: list[dict], table: str) -> list[dict]:
    return [e for e in captured if e["table"] == table]


def _assert_all_validate(events: list[dict]) -> None:
    for ev in events:
        loop_contract.validate_event(ev)


# ---- runner pool factory (same loading as test_workpool_runtime) ----------


def _runner_pool_factory():
    spec = importlib.util.spec_from_file_location("swarm_run_u8", ROOT / "scripts" / "swarm_run.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["swarm_run_u8"] = mod
    spec.loader.exec_module(mod)
    return lambda max_workers, name: mod.WorkerPool(max_workers, name)


@pytest.fixture(scope="module")
def pool_factory():
    return _runner_pool_factory()


# ---- tracker sync (TrackerSync) -------------------------------------------


def _tracker_sync(adapter: Any, tmp_path: Path) -> TrackerSync:
    return TrackerSync(
        extract_phase_content(FIXTURE),
        state_path=tmp_path / "state.json",
        mapping_path=tmp_path / "mapping.json",
        tracker=adapter,
    )


def test_tracker_first_sync_emits_entry_to_synced_per_record(tmp_path, _capture_sink):
    adapter = FakeTrackerAdapter("fake://linear")
    report = _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:00:00Z")
    events = _events(_capture_sink, "swarm.tracker-sync")
    _assert_all_validate(events)
    assert len(events) == len(report.records) == 7
    assert {e["entity"]["id"] for e in events} == {r.external_id for r in report.records}
    assert all(e["entity"]["kind"] == "tracker-sync" for e in events)
    assert all(e["from"] is None and e["to"] == "synced" for e in events)
    assert all("fsm.fail-closed" not in e["guards"] for e in events)  # entry precedent


def test_tracker_resync_without_change_emits_nothing(tmp_path, _capture_sink):
    adapter = FakeTrackerAdapter("fake://linear")
    _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:00:00Z")
    first = len(_events(_capture_sink, "swarm.tracker-sync"))
    _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:01:00Z")
    assert len(_events(_capture_sink, "swarm.tracker-sync")) == first


def test_tracker_conflict_emits_synced_to_conflict(tmp_path, _capture_sink):
    adapter = FakeTrackerAdapter("fake://linear")
    _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:00:00Z")
    mapping = json.loads((tmp_path / "mapping.json").read_text(encoding="utf-8"))["external"]
    adapter.update(idempotency_key="human-edit", fake_id=mapping["phase:PH-101"]["remote_id"],
                   body={"title": "Human edited title", "body": "changed by human"})
    _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:02:00Z")
    events = _events(_capture_sink, "swarm.tracker-sync")
    _assert_all_validate(events)
    conflict = [e for e in events if e["entity"]["id"] == "phase:PH-101" and e["to"] == "conflict"]
    assert len(conflict) == 1
    assert conflict[0]["from"] == "synced"
    assert "fsm.fail-closed" in conflict[0]["guards"]


class _LiveTransport:
    base_url = "https://api.linear.app"

    def get(self, fake_id: str) -> dict[str, Any] | None:
        raise AssertionError("live transport must not be called")

    def create_or_return(self, **kw: Any) -> dict[str, Any]:
        raise AssertionError("live transport must not be called")

    def update(self, **kw: Any) -> dict[str, Any]:
        raise AssertionError("live transport must not be called")


def test_tracker_blocked_live_emits_entry_to_skipped(tmp_path, _capture_sink):
    report = _tracker_sync(_LiveTransport(), tmp_path).sync(now="2026-12-22T00:00:00Z")
    assert report.blocked_on_hitl06 is True
    events = _events(_capture_sink, "swarm.tracker-sync")
    _assert_all_validate(events)
    assert len(events) == 7
    assert all(e["from"] is None and e["to"] == "skipped_unavailable" for e in events)


def test_tracker_dry_run_emits_and_persists_nothing(tmp_path, _capture_sink):
    adapter = FakeTrackerAdapter("fake://linear")
    _tracker_sync(adapter, tmp_path).sync(now="2026-12-22T00:00:00Z", dry_run=True)
    assert _events(_capture_sink, "swarm.tracker-sync") == []
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "mapping.json").exists()


def test_tracker_commit_fence_refuses_corrupt_state_without_persisting(tmp_path, _capture_sink):
    adapter = FakeTrackerAdapter("fake://linear")
    engine = _tracker_sync(adapter, tmp_path)
    engine.sync(now="2026-12-22T00:00:00Z")
    persisted_before = (tmp_path / "state.json").read_bytes()
    events_before = len(_capture_sink)
    record = next(iter(engine._records.values()))  # noqa: SLF001 - fence pin below
    bogus = dataclasses.replace(record, state="bogus")
    with pytest.raises(SwarmError) as exc:
        engine._commit_records({record.external_id: bogus}, persist=True)  # noqa: SLF001
    assert exc.value.code is ErrorCode.E_CONTRACT
    assert (tmp_path / "state.json").read_bytes() == persisted_before
    assert len(_capture_sink) == events_before
    # adopting is all-or-nothing: the live records still hold the synced record
    assert engine._records[record.external_id].state.value == "synced"  # noqa: SLF001


# ---- sync queue ------------------------------------------------------------


def _intent(key: str, corr: str = "c-u8") -> dict[str, Any]:
    return {"idempotency_key": key, "phase_id": "9", "op": "create_primary",
            "tracker": "linear", "correlation_id": corr}


def _queue_events(_capture_sink: list[dict], entity_id: str) -> list[dict]:
    return [e for e in _events(_capture_sink, "swarm.sync-queue") if e["entity"]["id"] == entity_id]


def test_sync_queue_enqueue_and_deliver_emit(tmp_path, _capture_sink):
    queue = SyncQueue(tmp_path / "tasks.db")
    rec = queue.enqueue(_intent("k1"))
    dup = queue.enqueue(_intent("k1"))
    assert dup["deduped"] is True
    events = _queue_events(_capture_sink, rec["intent_id"])
    assert [(e["from"], e["to"]) for e in events] == [(None, "enqueued")]  # dedupe emits nothing
    queue.deliver_all(lambda it: None)
    events = _queue_events(_capture_sink, rec["intent_id"])
    _assert_all_validate(events)
    assert [(e["from"], e["to"]) for e in events] == [(None, "enqueued"), ("enqueued", "delivered")]
    assert all(e["correlation_id"] == "c-u8" for e in events)


def test_sync_queue_transient_retry_emits_state_changes_only(tmp_path, _capture_sink):
    queue = SyncQueue(tmp_path / "tasks.db")
    rec = queue.enqueue(_intent("k1"))
    calls = {"n": 0}

    def flaky(it):
        calls["n"] += 1
        if calls["n"] < 3:
            raise SwarmError(ErrorCode.E_TIMEOUT, "slow", field="transport")

    queue.deliver_all(flaky)
    events = _queue_events(_capture_sink, rec["intent_id"])
    _assert_all_validate(events)
    # second transient failure leaves state failed_transient: no envelope for the self-loop
    assert [(e["from"], e["to"]) for e in events] == [
        (None, "enqueued"), ("enqueued", "failed_transient"), ("failed_transient", "delivered")]


def test_sync_queue_dlq_redrive_and_discard_emit(tmp_path, _capture_sink):
    queue = SyncQueue(tmp_path / "tasks.db")
    rec = queue.enqueue(_intent("k1"))
    iid = rec["intent_id"]

    def always(it):
        raise SwarmError(ErrorCode.E_TIMEOUT, "down", field="transport")

    queue.deliver_all(always)
    dlq_id = queue.list_dead_letter()[0]["dlq_id"]
    queue.redrive(dlq_id)
    queue.enqueue(_intent("k2"))
    queue.deliver_all(always)  # FIFO: redriven k1 and new k2 both exhaust
    dlq2 = [d for d in queue.list_dead_letter() if d["intent_id"] != iid]
    if dlq2:
        queue.discard(dlq2[0]["dlq_id"], approved_by="user")
    events = _queue_events(_capture_sink, iid)
    _assert_all_validate(events)
    pairs = [(e["from"], e["to"]) for e in events]
    assert ("failed_transient", "dead_lettered") in pairs
    assert ("dead_lettered", "enqueued") in pairs  # redrive re-enqueues the outbox row
    dlq_events = [e for e in _events(_capture_sink, "swarm.sync-queue")
                  if e["entity"]["kind"] == "sync-dlq-entry"]
    _assert_all_validate(dlq_events)
    dlq_pairs = [(e["from"], e["to"]) for e in dlq_events]
    assert (None, "pending_redrive") in dlq_pairs
    assert ("pending_redrive", "redriven") in dlq_pairs
    assert ("pending_redrive", "discarded") in dlq_pairs


# ---- workpool ---------------------------------------------------------------


def test_workpool_store_bound_runtime_emits_dispatch_to_complete(pool_factory, tmp_path, _capture_sink):
    store = TaskStore(tmp_path / "tasks.db")

    def lane_fn(ctx):
        time.sleep(0.2)
        return "ok"

    lanes = [LaneTask(task_id=f"s{i}", fn=lane_fn) for i in range(2)]
    pool = form_workpool(store, "pool-u8", "corr-u8", lanes, capacity=2, graph_id="g-u8")
    rt = WorkpoolRuntime(store=store, pool=pool, pool_factory=pool_factory)
    result = rt.run(lanes)
    rt.shutdown()
    assert result.ok
    events = _events(_capture_sink, "swarm.workpool")
    _assert_all_validate(events)
    chain = [(e["from"], e["to"]) for e in events]
    assert chain[0] == (None, "formed")
    assert ("formed", "dispatching") in chain
    assert chain[-1] == ("joining", "completed")
    for (frm_a, to_a), (frm_b, _to_b) in zip(chain, chain[1:]):
        assert to_a == frm_b  # one unbroken chain, no silent gaps


def test_workpool_illegal_transition_refused_and_emits_nothing(tmp_path, _capture_sink):
    store = TaskStore(tmp_path / "tasks.db")
    store.create_workpool("pool-bad", "corr-bad")
    before = len(_events(_capture_sink, "swarm.workpool"))
    with pytest.raises(SwarmError) as exc:
        store.transition_workpool("pool-bad", PoolEvent.JOIN_COMPLETE)
    assert exc.value.code is ErrorCode.E_CONTRACT
    assert len(_events(_capture_sink, "swarm.workpool")) == before


def test_workpool_note_is_no_move_audit_without_envelope(tmp_path, _capture_sink):
    store = TaskStore(tmp_path / "tasks.db")
    store.create_workpool("pool-note", "corr-note")
    before = len(_events(_capture_sink, "swarm.workpool"))
    store.note_workpool("pool-note", "lane refused (E-CAPACITY)", actor="A01")
    assert len(_events(_capture_sink, "swarm.workpool")) == before
    assert any("E-CAPACITY" in n["note"] for n in store.workpool_notes("pool-note"))


def test_workpool_runtime_refusal_is_audited_not_silent(pool_factory, tmp_path, _capture_sink):
    store = TaskStore(tmp_path / "tasks.db")
    lanes = [LaneTask(task_id="only", fn=lambda ctx: 1)]
    pool = form_workpool(store, "pool-ref", "corr-ref", lanes, capacity=1)
    rt = WorkpoolRuntime(store=store, pool=pool, pool_factory=pool_factory)
    assert rt.run(lanes).ok
    rt.shutdown()
    assert store.get_workpool("pool-ref").state.value == "completed"
    before = len(_events(_capture_sink, "swarm.workpool"))
    rt._transition(PoolEvent.BEGIN_DISPATCH, "probe after terminal")  # noqa: SLF001 - fence pin
    assert len(_events(_capture_sink, "swarm.workpool")) == before  # refused: no envelope
    assert store.get_workpool("pool-ref").state.value == "completed"
    notes = [n["note"] for n in store.workpool_notes("pool-ref")]
    assert any("transition refused" in n and "begin_dispatch" in n for n in notes)


# ---- registry ----------------------------------------------------------------


def test_new_tables_registered_and_every_edge_validates():
    loop_contract.validate_registry()
    for table_id in ("swarm.tracker-sync", "swarm.sync-queue"):
        loop_contract.table_entry(table_id)
    from swarm import sync_queue, tracker_sync

    for module in (tracker_sync, sync_queue):
        for frm, tos in module.TRANSITIONS.items():
            for to in tos:
                ev = loop_contract.build_transition_event(
                    table="swarm.tracker-sync" if module is tracker_sync else "swarm.sync-queue",
                    entity_kind="probe", entity_id="x", frm=frm, to=to)
                loop_contract.validate_event(ev)


def test_envelope_fence_refuses_illegal_edges():
    def probe(table: str, frm: str, to: str) -> None:
        loop_contract.validate_event(loop_contract.build_transition_event(
            table=table, entity_kind="probe", entity_id="x", frm=frm, to=to))

    with pytest.raises(SwarmError):
        probe("swarm.tracker-sync", "pending", "pending")  # self-loop not in the pinned table
    with pytest.raises(SwarmError):
        probe("swarm.sync-queue", "delivered", "enqueued")  # terminal: no exits
    with pytest.raises(SwarmError):
        probe("swarm.tracker-sync", "pending", "bogus-state")
