"""Idempotency store: typed missing key, dedupe, persistence and concurrent reserve."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.idempotency import IdempotencyStore


def test_missing_or_blank_key_is_typed_input_error(tmp_path: Path):
    store = IdempotencyStore(tmp_path / "idem.json")
    for bad in ("", "   ", "\t"):
        with pytest.raises(SwarmError) as excinfo:
            store.reserve(bad, fingerprint="fp")
        assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        store.reserve("k1", fingerprint=" ")
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_reserve_claims_once_then_returns_existing(tmp_path: Path):
    store = IdempotencyStore(tmp_path / "idem.json")
    status, record = store.reserve("job-1", fingerprint="fp-1")
    assert status == "claimed"
    assert record.status == "in_progress"
    assert record.result is None
    status, again = store.reserve("job-1", fingerprint="fp-1")
    assert status == "existing"
    assert again.key == "job-1"
    assert again.fingerprint == "fp-1"
    done = store.complete("job-1", "R=ok")
    assert done.status == "done"
    assert done.result == "R=ok"
    status, after = store.reserve("job-1", fingerprint="fp-1")
    assert status == "existing"
    assert after.status == "done"
    assert after.result == "R=ok"


def test_different_fingerprint_on_same_key_is_conflict(tmp_path: Path):
    store = IdempotencyStore(tmp_path / "idem.json")
    store.reserve("job-1", fingerprint="fp-1")
    with pytest.raises(SwarmError) as excinfo:
        store.reserve("job-1", fingerprint="fp-2")
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_records_persist_across_reopen_and_fail_is_recorded(tmp_path: Path):
    path = tmp_path / "nested" / "idem.json"
    store = IdempotencyStore(path)
    store.reserve("job-a", fingerprint="fa")
    store.complete("job-a", "done-a")
    store.reserve("job-b", fingerprint="fb")
    failed = store.fail("job-b", "boom")
    assert failed.status == "failed"
    assert failed.error == "boom"

    reopened = IdempotencyStore(path)
    assert reopened.keys() == ["job-a", "job-b"]
    a = reopened.get("job-a")
    assert a is not None and a.status == "done" and a.result == "done-a"
    b = reopened.get("job-b")
    assert b is not None and b.status == "failed" and b.error == "boom"
    assert reopened.get("missing") is None
    with pytest.raises(SwarmError) as excinfo:
        reopened.complete("missing", "x")
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        reopened.fail("missing", "x")
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_corrupt_store_fails_closed_instead_of_dropping_records(tmp_path: Path):
    import json

    good = {
        "key": "k1",
        "status": "done",
        "fingerprint": "fp",
        "result": "r",
        "error": None,
        "created_at": 1.0,
        "updated_at": 2.0,
    }
    corrupt_entries = [
        "not-a-dict",
        {**good, "status": "mystery"},
        {**good, "created_at": "not-a-number"},
        {**good, "updated_at": None},
    ]
    for entry in corrupt_entries:
        path = tmp_path / "idem.json"
        path.write_text(json.dumps({"version": 1, "records": {"k1": entry}}), encoding="utf-8")
        with pytest.raises(SwarmError) as excinfo:
            IdempotencyStore(path)
        assert excinfo.value.code is ErrorCode.E_INTERNAL


def test_save_failure_rolls_back_reserve_and_finish(tmp_path: Path):
    store = IdempotencyStore(tmp_path / "idem.json")
    store.reserve("k1", fingerprint="fp")

    def boom() -> None:
        raise OSError("disk full")

    store._save = boom  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.reserve("k2", fingerprint="fp2")
    assert store.get("k2") is None
    with pytest.raises(OSError):
        store.complete("k1", "r")
    assert store.get("k1").status == "in_progress"


def test_concurrent_reserve_yields_exactly_one_claim(tmp_path: Path):
    store = IdempotencyStore(tmp_path / "idem.json")
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        status, _ = store.reserve("shared", fingerprint="same")
        with lock:
            results.append(status)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("claimed") == 1
    assert results.count("existing") == 7


def test_derive_child_key_is_deterministic_and_attempt_independent(tmp_path) -> None:
    from swarm.idempotency import derive_child_key

    key = derive_child_key("root-job-1", "PH-17.step-2", 0)
    assert key == derive_child_key("root-job-1", "PH-17.step-2", 0)
    assert key.startswith("child-") and len(key) == len("child-") + 32
    others = {
        key,
        derive_child_key("root-job-1", "PH-17.step-2", 1),
        derive_child_key("root-job-1", "PH-17.step-3", 0),
        derive_child_key("root-job-2", "PH-17.step-2", 0),
    }
    assert len(others) == 4
    # Attempt numbers are excluded: a retry of the same subtask reuses the key and replays the effect.
    store = IdempotencyStore(tmp_path / "effects.json")
    status, record = store.reserve(key, fingerprint="effect-v1")
    assert status == "claimed"
    store.complete(key, "done-once")
    retry_status, retry_record = store.reserve(
        derive_child_key("root-job-1", "PH-17.step-2", 0), fingerprint="effect-v1"
    )
    assert retry_status == "existing"
    assert retry_record.result == "done-once"
    for bad in [("", "step", 0), ("root", "  ", 0), ("root", "step", -1), ("root", "step", True)]:
        with pytest.raises(SwarmError) as excinfo:
            derive_child_key(*bad)  # type: ignore[arg-type]
        assert excinfo.value.code is ErrorCode.E_INPUT
