"""W1 AC-07/08/09/11: idempotent admissions, cancellation and ownership fencing in TaskStore."""
from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.gates import make_verdict
from swarm.taskstore import TaskStore


def _nested(depth: int) -> list:
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


def test_concurrent_admit_same_key_exactly_one_created(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    TaskStore(path).close()  # create schema before the contenders open their own connections
    barrier = threading.Barrier(8)

    def worker() -> dict:
        store = TaskStore(path)
        try:
            barrier.wait(timeout=10)
            return store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: worker(), range(8)))

    assert sum(1 for r in receipts if r["created"]) == 1
    stripped = [{k: v for k, v in r.items() if k != "created"} for r in receipts]
    assert all(r == stripped[0] for r in stripped)
    assert stripped[0]["key"] == "k-1"
    assert stripped[0]["state"] == "ADMITTED"
    store = TaskStore(path)
    try:
        assert len(store.list_admissions("c-1")) == 1
    finally:
        store.close()


def test_same_key_different_payload_raises_and_row_unchanged(tmp_path: Path) -> None:
    with TaskStore(tmp_path / "tasks.db") as store:
        first = store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        # dict key order does not change the normalized payload hash
        again = store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        assert again["created"] is False
        assert again["payload_hash"] == first["payload_hash"]
        with pytest.raises(SwarmError) as exc:
            store.admit(key="k-1", correlation_id="c-1", payload={"a": 2})
        assert exc.value.code is ErrorCode.E_INPUT
        assert "idempotency key reused with different payload" in str(exc.value)
        rows = store.list_admissions("c-1")
        assert len(rows) == 1
        assert rows[0]["payload_hash"] == first["payload_hash"]
        assert rows[0]["created_at"] == first["created_at"]
        assert rows[0]["state"] == "ADMITTED"


def test_payload_validation_rejects_and_writes_no_row(tmp_path: Path) -> None:
    with TaskStore(tmp_path / "tasks.db") as store:
        with pytest.raises(SwarmError) as exc:
            store.admit(key="k-big", correlation_id="c-1", payload="x" * 1_000_001)
        assert exc.value.code is ErrorCode.E_INPUT
        assert "admission payload oversize" in str(exc.value)
        for key, payload in (("k-bad1", "{not json"), ("k-bad2", "[1,")):
            with pytest.raises(SwarmError) as exc:
                store.admit(key=key, correlation_id="c-1", payload=payload)
            assert exc.value.code is ErrorCode.E_INPUT
            assert "admission payload malformed" in str(exc.value)
        with pytest.raises(SwarmError) as exc:
            store.admit(key="k-deep", correlation_id="c-1", payload=_nested(33))
        assert exc.value.code is ErrorCode.E_INPUT
        assert "admission payload too deep" in str(exc.value)
        for key in ("k-big", "k-bad1", "k-bad2", "k-deep"):
            assert store.get_admission(key) is None
        ok = store.admit(key="k-deep32", correlation_id="c-1", payload=_nested(32))
        assert ok["created"] is True
        with pytest.raises(SwarmError):
            store.admit(key="", correlation_id="c-1", payload={})
        with pytest.raises(SwarmError):
            store.admit(key="k-x", correlation_id="", payload={})
        assert [r["key"] for r in store.list_admissions("c-1")] == ["k-deep32"]


def test_cancel_before_admit_blocks_new_keys(tmp_path: Path) -> None:
    with TaskStore(tmp_path / "tasks.db") as store:
        result = store.request_cancel(correlation_id="c-1", reason="no longer needed")
        assert result == {"correlation_id": "c-1", "already_cancelled": False, "cancelled_keys": 0}
        with pytest.raises(SwarmError) as exc:
            store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        assert exc.value.code is ErrorCode.E_INPUT
        assert "correlation cancelled" in str(exc.value)
        assert store.get_admission("k-1") is None


def test_admit_then_cancel_and_readmit_returns_cancelled(tmp_path: Path) -> None:
    with TaskStore(tmp_path / "tasks.db") as store:
        store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        store.admit(key="k-2", correlation_id="c-2", payload={"a": 1})
        result = store.request_cancel(correlation_id="c-1", reason="stop")
        assert result["cancelled_keys"] == 1
        assert result["already_cancelled"] is False
        row = store.get_admission("k-1")
        assert row is not None and row["state"] == "CANCELLED" and row["created"] is False
        again = store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        assert again["created"] is False and again["state"] == "CANCELLED"
        with pytest.raises(SwarmError) as exc:
            store.admit(key="k-new", correlation_id="c-1", payload={"a": 1})
        assert "correlation cancelled" in str(exc.value)
        other = store.get_admission("k-2")
        assert other is not None and other["state"] == "ADMITTED"


def test_ownership_fencing(tmp_path: Path) -> None:
    with TaskStore(tmp_path / "tasks.db") as store:
        assert store.current_generation("c-1") == 0
        assert store.claim_ownership(correlation_id="c-1", owner="owner-a") == 1
        store.assert_generation(correlation_id="c-1", generation=1)
        assert store.claim_ownership(correlation_id="c-1", owner="owner-b") == 2
        assert store.current_generation("c-1") == 2
        with pytest.raises(SwarmError) as exc:
            store.assert_generation(correlation_id="c-1", generation=1)
        assert exc.value.code is ErrorCode.E_INPUT
        assert "stale generation" in str(exc.value)
        receipt = store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        assert receipt["generation"] == 2
        assert receipt["owner"] == "owner-b"


def test_admissions_persist_across_reopen(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        created = store.admit(key="k-1", correlation_id="c-1", payload=b'{"a":1}')
        store.claim_ownership(correlation_id="c-1", owner="owner-a")
        store.request_cancel(correlation_id="c-2", reason="later")
    with TaskStore(path) as store:
        row = store.get_admission("k-1")
        assert row is not None
        assert row["payload_hash"] == created["payload_hash"]
        assert row["created_at"] == created["created_at"]
        assert row["state"] == "ADMITTED"
        assert row["created"] is False
        assert store.current_generation("c-1") == 1
        with pytest.raises(SwarmError):
            store.admit(key="k-2", correlation_id="c-2", payload={})


def test_first_cancel_reason_retained(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        first = store.request_cancel(correlation_id="c-1", reason="first reason")
        second = store.request_cancel(correlation_id="c-1", reason="second reason")
        assert first["already_cancelled"] is False and first["cancelled_keys"] == 1
        assert second["already_cancelled"] is True and second["cancelled_keys"] == 0
        row = store.conn.execute(
            "SELECT reason FROM cancelled_correlations WHERE correlation_id=?", ("c-1",)
        ).fetchone()
        assert row["reason"] == "first reason"


def test_read_only_store_without_admission_tables_degrades(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE dummy (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    store = TaskStore(path, read_only=True)
    try:
        assert store.get_admission("k-1") is None
        assert store.list_admissions("c-1") == []
        assert store.current_generation("c-1") == 0
    finally:
        store.close()

def test_same_key_under_different_correlation_conflicts(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    try:
        store.admit(key="k-1", correlation_id="corr-a", payload={"x": 1})
        with pytest.raises(SwarmError):
            store.admit(key="k-1", correlation_id="corr-b", payload={"x": 1})
        assert store.get_admission("k-1")["correlation_id"] == "corr-a"
    finally:
        store.close()


def test_str_and_dict_payloads_hash_identically(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    try:
        first = store.admit(key="k-1", correlation_id="corr-a", payload='{"x": 1}')
        second = store.admit(key="k-1", correlation_id="corr-a", payload={"x": 1})
        assert first["created"] is True and second["created"] is False
        assert first["payload_hash"] == second["payload_hash"]
    finally:
        store.close()


def test_tuple_nesting_counts_toward_depth(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    try:
        deep: object = []
        for _ in range(33):
            deep = (deep,)
        with pytest.raises(SwarmError):
            store.admit(key="k-1", correlation_id="corr-a", payload={"x": deep})
        assert store.get_admission("k-1") is None
    finally:
        store.close()


def test_writes_on_read_only_store_raise_typed_error(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    TaskStore(path).close()
    store = TaskStore(path, read_only=True)
    try:
        with pytest.raises(SwarmError):
            store.admit(key="k-1", correlation_id="corr-a", payload={"x": 1})
        with pytest.raises(SwarmError):
            store.request_cancel(correlation_id="corr-a")
        with pytest.raises(SwarmError):
            store.claim_ownership(correlation_id="corr-a", owner="a01")
    finally:
        store.close()


def test_empty_correlation_rejected_by_cancel_and_ownership(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    try:
        with pytest.raises(SwarmError):
            store.request_cancel(correlation_id="")
        with pytest.raises(SwarmError):
            store.claim_ownership(correlation_id="", owner="a01")
        with pytest.raises(SwarmError):
            store.current_generation("")
    finally:
        store.close()


def _owned_db(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv("SWARM_OWNERSHIP_GENERATION", raising=False)
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        store.create(task_id="T-1", correlation_id="c-1", capability="code.backend", title="T-1")
        assert store.claim_ownership(correlation_id="c-1", owner="owner-a") == 1
    return path


def _verdict(task_id: str = "T-1", correlation_id: str = "c-1") -> dict:
    return make_verdict(gate="review", task_id=task_id, agent_id="A09", correlation_id=correlation_id, audit=False)


def test_stale_generation_rejects_authoritative_mutations(tmp_path: Path, monkeypatch) -> None:
    path = _owned_db(tmp_path, monkeypatch)
    with TaskStore(path, ownership_generation=1) as store:
        before = store.get("T-1")
        before_verdicts = store.conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
        before_artifacts = store.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
        with TaskStore(path) as newer:
            assert newer.claim_ownership(correlation_id="c-1", owner="owner-b") == 2
        mutations = (
            ("update", lambda: store.update("T-1", title="changed")),
            ("transition", lambda: store.transition("T-1", "VALIDATED")),
            ("set_notes", lambda: store.set_notes("T-1", flag=True)),
            ("append_feedback", lambda: store.append_feedback("T-1", {"note": "stale"})),
            ("add_artifact", lambda: store.add_artifact("T-1", kind="patch", uri="file:///stale")),
            ("record_verdict", lambda: store.record_verdict("T-1", _verdict())),
            ("create", lambda: store.create(task_id="T-2", correlation_id="c-1", capability="code.backend")),
        )
        for name, mutate in mutations:
            with pytest.raises(SwarmError) as exc:
                mutate()
            assert exc.value.code is ErrorCode.E_INPUT, name
            assert "stale generation" in str(exc.value), name
        after = store.get("T-1")
        assert after == before
        assert after["notes_json"] == before["notes_json"]
        assert after["outputs"] == before["outputs"]
        assert store.conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == before_verdicts
        assert store.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == before_artifacts
        assert [t["task_id"] for t in store.list(correlation_id="c-1")] == ["T-1"]
        assert [h["to_state"] for h in store.history("T-1")] == ["CREATED"]


def test_current_generation_allows_authoritative_mutations(tmp_path: Path, monkeypatch) -> None:
    path = _owned_db(tmp_path, monkeypatch)
    with TaskStore(path, ownership_generation=1) as store:
        assert store.transition("T-1", "VALIDATED")["state"] == "VALIDATED"
        assert store.update("T-1", title="new title")["title"] == "new title"
        assert store.set_notes("T-1", flag=True)["notes_json"]["flag"] is True
        assert store.append_feedback("T-1", {"note": "ok"})["notes_json"]["feedback"] == [{"note": "ok"}]
        store.add_artifact("T-1", kind="patch", uri="file:///ok")
        assert store.get("T-1")["outputs"] == [
            {"kind": "patch", "uri": "file:///ok", "version": "1", "digest": ""}
        ]
        store.record_verdict("T-1", _verdict())
        assert set(store.latest_verdicts("T-1")) == {"review"}
        assert store.create(task_id="T-2", correlation_id="c-1", capability="code.backend")["task_id"] == "T-2"
        assert store.create(task_id="T-3", correlation_id="c-other", capability="code.backend")["task_id"] == "T-3"


def test_claim_ownership_increments_and_bind_tracks_generation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SWARM_OWNERSHIP_GENERATION", raising=False)
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
        assert store.claim_ownership(correlation_id="c-1", owner="owner-a") == 1
        store.bind_ownership(1)
        assert store.update("T-1", title="gen-1")["title"] == "gen-1"
        assert store.claim_ownership(correlation_id="c-1", owner="owner-b") == 2
        with pytest.raises(SwarmError) as exc:
            store.update("T-1", title="stale")
        assert exc.value.code is ErrorCode.E_INPUT
        assert "stale generation" in str(exc.value)
        store.bind_ownership(2)
        assert store.update("T-1", title="gen-2")["title"] == "gen-2"
        store.bind_ownership(None)
        assert store.claim_ownership(correlation_id="c-1", owner="owner-c") == 3
        assert store.update("T-1", title="unbound")["title"] == "unbound"


def test_env_ownership_generation_binds_store_and_rejects_invalid_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARM_OWNERSHIP_GENERATION", "1")
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
        assert store.claim_ownership(correlation_id="c-1", owner="owner-a") == 1
        assert store.transition("T-1", "VALIDATED")["state"] == "VALIDATED"
        with TaskStore(path) as newer:
            assert newer.claim_ownership(correlation_id="c-1", owner="owner-b") == 2
        with pytest.raises(SwarmError) as exc:
            store.update("T-1", title="stale")
        assert exc.value.code is ErrorCode.E_INPUT
        assert "stale generation" in str(exc.value)
    invalid_values = ("not-a-number", "-1", "")
    for raw in invalid_values:
        monkeypatch.setenv("SWARM_OWNERSHIP_GENERATION", raw)
        with pytest.raises(SwarmError) as exc:
            TaskStore(path)
        assert exc.value.code is ErrorCode.E_INPUT


def test_unbound_store_mutations_and_admission_behavior_preserved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SWARM_OWNERSHIP_GENERATION", raising=False)
    path = tmp_path / "tasks.db"
    with TaskStore(path) as store:
        store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
        assert store.claim_ownership(correlation_id="c-1", owner="owner-a") == 1
        assert store.claim_ownership(correlation_id="c-1", owner="owner-b") == 2
        assert store.transition("T-1", "VALIDATED")["state"] == "VALIDATED"
        assert store.set_notes("T-1", ok=True)["notes_json"]["ok"] is True
        receipt = store.admit(key="k-1", correlation_id="c-1", payload={"a": 1})
        assert receipt["generation"] == 2
        assert receipt["owner"] == "owner-b"
        assert store.get_admission("k-1")["state"] == "ADMITTED"


def test_invalid_ownership_generation_argument_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SWARM_OWNERSHIP_GENERATION", raising=False)
    path = tmp_path / "tasks.db"
    with pytest.raises(SwarmError) as exc:
        TaskStore(path, ownership_generation=-1)
    assert exc.value.code is ErrorCode.E_INPUT
    with TaskStore(path, ownership_generation=0) as store:
        with pytest.raises(SwarmError):
            store.bind_ownership(True)
        with pytest.raises(SwarmError):
            store.bind_ownership(-1)
        assert store.current_generation("c-1") == 0
        store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
        assert store.transition("T-1", "VALIDATED")["state"] == "VALIDATED"
