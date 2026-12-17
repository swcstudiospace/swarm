"""Bulkheads: limit enforcement, typed saturation, timeouts and registry isolation."""
from __future__ import annotations

import threading
import time

import pytest

from swarm.bulkhead import Bulkhead, BulkheadRegistry, BulkheadSaturated
from swarm.errors import ErrorCode


def test_limit_is_enforced_and_rejections_counted():
    b = Bulkhead("linear", 2)
    with b.acquire():
        with b.acquire():
            assert b.in_flight == 2
            assert b.limit == 2
            with pytest.raises(BulkheadSaturated) as excinfo:
                b.acquire()
            assert excinfo.value.code is ErrorCode.E_CAPACITY
            assert excinfo.value.dependency == "linear"
            assert excinfo.value.limit == 2
            assert excinfo.value.details == {"dependency": "linear", "limit": 2}
            assert "bulkhead saturated for linear (limit 2)" in str(excinfo.value)
        assert b.in_flight == 1
    assert b.in_flight == 0
    assert b.rejected == 1


def test_permit_releases_when_body_raises():
    b = Bulkhead("notion", 1)
    with pytest.raises(RuntimeError):
        with b.acquire():
            assert b.in_flight == 1
            raise RuntimeError("boom")
    assert b.in_flight == 0
    with b.acquire():
        assert b.in_flight == 1


def test_timeout_path_raises_within_bound():
    b = Bulkhead("muse", 1)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with b.acquire():
            held.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(1.0)
        started = time.monotonic()
        with pytest.raises(BulkheadSaturated):
            b.acquire(timeout_s=0.05)
        assert time.monotonic() - started < 0.8
        assert b.rejected == 1
    finally:
        release.set()
        t.join(2.0)
    assert b.in_flight == 0
    with b.acquire():
        assert b.in_flight == 1


def test_registry_isolates_dependencies_and_snapshots_sorted():
    reg = BulkheadRegistry()
    reg.configure("beta", 2)
    reg.configure("alpha", 1)
    with reg.acquire("alpha"):
        with pytest.raises(BulkheadSaturated):
            reg.acquire("alpha")
        with reg.acquire("beta"):
            with reg.acquire("beta"):
                snap = reg.snapshot()
                assert list(snap) == ["alpha", "beta"]
                assert snap["alpha"] == {"in_flight": 1, "limit": 1, "rejected": 1}
                assert snap["beta"] == {"in_flight": 2, "limit": 2, "rejected": 0}
    assert reg.snapshot()["alpha"]["in_flight"] == 0


def test_registry_unknown_dependency_and_limit_creation():
    reg = BulkheadRegistry()
    with pytest.raises(ValueError):
        reg.acquire("unknown")
    created = reg.bulkhead("fresh", limit=3)
    assert created.limit == 3
    assert reg.bulkhead("fresh") is created
    with reg.acquire("fresh"):
        assert reg.snapshot()["fresh"]["in_flight"] == 1


def test_invalid_configuration_is_value_error():
    with pytest.raises(ValueError):
        Bulkhead("", 1)
    with pytest.raises(ValueError):
        Bulkhead("x", 0)
    with pytest.raises(ValueError):
        Bulkhead("x", True)  # type: ignore[arg-type]
    b = Bulkhead("x", 1)
    with pytest.raises(ValueError):
        b.acquire(timeout_s=-1)
    with pytest.raises(ValueError):
        b.acquire(timeout_s=float("nan"))
