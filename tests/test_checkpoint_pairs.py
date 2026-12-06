"""X8 checkpoint pairs: swarm <-> substrate checkpoint binding in notes.checkpoints."""

from __future__ import annotations

import threading

from swarm import checkpoints
from swarm.taskstore import TaskStore


def _store(db, task_id="T-pair"):
    store = TaskStore(db)
    store.create(task_id=task_id, correlation_id="corr-x8", capability="code.backend")
    return store


def test_record_then_read_back(tmp_path):
    store = _store(tmp_path / "tasks.db")
    pair = checkpoints.record_checkpoint_pair(store, "T-pair", "swarm-1", "substrate-9", at=1_700_000_000.0)
    assert pair == {"swarm_checkpoint": "swarm-1", "substrate_checkpoint": "substrate-9", "at": 1_700_000_000.0}
    row = store.get("T-pair")
    assert row["notes_json"]["checkpoints"] == [pair]
    assert checkpoints.pair_for(row) == pair


def test_concurrent_merges_keep_both_pairs(tmp_path):
    db = tmp_path / "tasks.db"
    _store(db).close()
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def _record(i: int):
        try:
            store = TaskStore(db)
            try:
                barrier.wait(timeout=30)
                checkpoints.record_checkpoint_pair(store, "T-pair", f"swarm-{i}", f"substrate-{i}")
            finally:
                store.close()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_record, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    row = TaskStore(db).get("T-pair")
    pairs = row["notes_json"]["checkpoints"]
    assert len(pairs) == 4
    assert {(p["swarm_checkpoint"], p["substrate_checkpoint"]) for p in pairs} == {
        (f"swarm-{i}", f"substrate-{i}") for i in range(4)
    }
    assert checkpoints.pair_for(row) in pairs


def test_missing_pair_returns_none_not_an_error(tmp_path):
    store = _store(tmp_path / "tasks.db")
    assert checkpoints.pair_for(store.get("T-pair")) is None
