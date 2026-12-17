"""RB-* degradation invariants for the Python control modules, offline and fail-closed."""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

from swarm.bulkhead import Bulkhead, BulkheadRegistry, BulkheadSaturated
from swarm.atomic_file import write_text_atomic
from swarm.circuit_breaker import CircuitBreaker
from swarm.errors import ErrorCode, SwarmError
from swarm.gsd_server_client import GsdServerClient
from swarm.hitl_gate import DispatchBlocked, HitlGate
from swarm.hitl_ledger import default_ledger, render_markdown, save_json
from swarm.hitl_queue import HitlQueue
from swarm.idempotency import IdempotencyStore
from swarm.merge_gate import CheckResult, MuseVerdict, evaluate_merge_gate
from swarm.merge_lease import MergeLeaseStore, prepare_merge
from swarm.phoenix_client import PhoenixClient
from swarm.scheduler_delegate import ServerDelegate


def _closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_rb_hitl_gate_blocks_and_queue_survives_restart(tmp_path: Path) -> None:
    ledger = default_ledger()
    md, js = tmp_path / "ledger.md", tmp_path / "ledger.json"
    save_json(ledger, js)
    write_text_atomic(md, render_markdown(ledger))
    gate = HitlGate(md, js)
    with pytest.raises(DispatchBlocked) as excinfo:
        gate.gate("PH-7", "step-1")
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert "HITL-01" in str(excinfo.value)
    assert excinfo.value.details == {
        "step_id": "step-1",
        "phase": "PH-7",
        "blocking_ids": ["HITL-01", "HITL-02"],
    }
    # A timeout never resolves the item.
    assert gate.on_timeout("HITL-01").status == "OPEN"
    gate.record_answer("HITL-01", "wrapped")
    gate.record_answer("HITL-02", "dirty schedulers")
    gate.gate("PH-7", "step-1")

    queue_path = tmp_path / "queue.json"
    queue = HitlQueue(queue_path)
    queue.park("step-1", "PH-7", ["HITL-01"], now=10.0)
    reopened = HitlQueue(queue_path)
    assert reopened.blocked_count() == 1
    resumed = reopened.resume("step-1", "wrapped", now=20.0)
    assert resumed.status == "resumed"
    assert HitlQueue(queue_path).get("step-1").status == "resumed"  # type: ignore[union-attr]


def test_rb_idempotency_corrupt_store_and_missing_key(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.json")
    with pytest.raises(SwarmError) as excinfo:
        store.reserve("", fingerprint="f")
    assert excinfo.value.code is ErrorCode.E_INPUT
    status, first = store.reserve("job-1", fingerprint="payload-hash")
    assert status == "claimed"
    executions: list[str] = [first.key] if status == "claimed" else []
    status2, again = store.reserve("job-1", fingerprint="payload-hash")
    if status2 == "claimed":
        executions.append(again.key)
    assert status2 == "existing"
    assert executions == ["job-1"]
    assert again.created_at == first.created_at
    store.complete("job-1", '"ok"')
    assert IdempotencyStore(tmp_path / "idem.json").get("job-1").result == '"ok"'  # type: ignore[union-attr]

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        IdempotencyStore(corrupt)
    assert excinfo.value.code is ErrorCode.E_INTERNAL


def test_rb_open_circuit_half_open_trial_and_bulkhead() -> None:
    clock = [100.0]
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=30.0, clock=lambda: clock[0], use_native=False)
    assert breaker.allow("gsd-server") is True
    breaker.record_failure("gsd-server")
    breaker.record_failure("gsd-server")
    assert breaker.state("gsd-server") == "open"
    assert breaker.allow("gsd-server") is False
    clock[0] += 31.0
    assert breaker.allow("gsd-server") is True  # single half-open trial
    assert breaker.allow("gsd-server") is False
    breaker.record_success("gsd-server")
    assert breaker.state("gsd-server") == "closed"
    breaker.reset("gsd-server")
    assert breaker.state("gsd-server") == "closed"
    assert breaker.snapshot("gsd-server")["failures_total"] == 0

    registry = BulkheadRegistry()
    bulkhead = registry.configure("gsd-server", 1)
    with registry.acquire("gsd-server"):
        with pytest.raises(BulkheadSaturated) as excinfo:
            registry.acquire("gsd-server")
        assert excinfo.value.code is ErrorCode.E_CAPACITY
        assert excinfo.value.details["dependency"] == "gsd-server"
        assert bulkhead.rejected == 1
    assert registry.snapshot()["gsd-server"]["in_flight"] == 0
    assert isinstance(Bulkhead("x", 1), Bulkhead)


def test_rb_gsd_server_and_phoenix_down_fail_closed() -> None:
    port = _closed_loopback_port()
    client = GsdServerClient(f"http://127.0.0.1:{port}", "token", timeout_s=0.5)
    delegate = ServerDelegate(client)
    with pytest.raises(SwarmError) as excinfo:
        delegate.check_ready()
    assert excinfo.value.code is ErrorCode.E_DEP

    phoenix = PhoenixClient(f"http://127.0.0.1:{port}", token="token", timeout=0.5)
    with pytest.raises(SwarmError) as excinfo:
        phoenix.health()
    assert excinfo.value.code is ErrorCode.E_DEP


def test_rb_merge_gate_and_merge_lease_fail_closed(tmp_path: Path) -> None:
    missing = evaluate_merge_gate(
        required_checks=["test"],
        checks=[],
        muse=MuseVerdict(score=5, findings=[]),
    )
    assert missing.allowed is False
    assert any("required check missing: test" in r for r in missing.reasons)

    sub_target = evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "completed", "success")],
        muse=MuseVerdict(score=4, findings=[]),
    )
    assert sub_target.allowed is False
    assert any("below target 5" in r for r in sub_target.reasons)

    pending = evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "in_progress", None)],
        muse=MuseVerdict(score=5, findings=[]),
    )
    assert pending.allowed is False
    assert any("required check pending: test (in_progress)" in r for r in pending.reasons)

    unparseable = evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "completed", "success")],
        muse=MuseVerdict(score=None, findings=[], parse_error="bad score"),
    )
    assert unparseable.allowed is False
    assert any("muse verdict unparseable: bad score" in r for r in unparseable.reasons)

    store = MergeLeaseStore(tmp_path / "leases.json")
    lease = store.acquire(1, "alice", ttl_s=60.0, now=1.0)
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=1, lease_token=lease.fencing_token, decision=missing, now=2.0)
    assert excinfo.value.code is ErrorCode.E_POLICY
