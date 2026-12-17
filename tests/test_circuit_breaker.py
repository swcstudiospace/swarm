"""CircuitBreaker pure-Python semantics (fake clock, no sleeps) plus native delegation when built."""
from __future__ import annotations

import pytest

from swarm.circuit_breaker import DEFAULT_COOLDOWN_MS, DEFAULT_FAILURE_THRESHOLD, CircuitBreaker


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_closed_default_and_counters() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=3, cooldown_s=10.0, clock=clock)
    assert breaker.backend == "python"
    assert breaker.allow("p") is True
    assert breaker.state("p") == "closed"
    snap = breaker.snapshot("p")
    assert snap == {
        "key": "p",
        "state": "closed",
        "consecutive_failures": 0,
        "failures_total": 0,
        "successes_total": 0,
        "rejections_total": 0,
        "remaining_cooldown_ms": 0,
    }


def test_opens_at_threshold_and_counts_rejections() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=3, cooldown_s=10.0, clock=clock)
    breaker.record_failure("p")
    breaker.record_failure("p")
    assert breaker.state("p") == "closed"
    assert breaker.snapshot("p")["consecutive_failures"] == 2
    breaker.record_failure("p")
    assert breaker.state("p") == "open"
    assert breaker.snapshot("p")["failures_total"] == 3
    assert breaker.allow("p") is False
    assert breaker.allow("p") is False
    snap = breaker.snapshot("p")
    assert snap["rejections_total"] == 2
    assert snap["remaining_cooldown_ms"] == 10_000
    assert breaker.retry_after_s("p") == pytest.approx(10.0)


def test_cooldown_admits_a_single_half_open_trial_then_success_closes() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=clock)
    breaker.record_failure("p")
    assert breaker.state("p") == "open"
    clock.advance(4.999)
    assert breaker.allow("p") is False
    clock.advance(0.001)
    assert breaker.allow("p") is True  # half-open trial admitted
    assert breaker.state("p") == "half_open"
    assert breaker.allow("p") is False  # single trial: a second call is refused
    assert breaker.snapshot("p")["rejections_total"] == 2
    breaker.record_success("p")
    assert breaker.state("p") == "closed"
    snap = breaker.snapshot("p")
    assert snap["consecutive_failures"] == 0
    assert snap["successes_total"] == 1
    assert breaker.allow("p") is True


def test_half_open_failure_reopens_and_restarts_cooldown() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=clock)
    breaker.record_failure("p")
    clock.advance(5.0)
    assert breaker.allow("p") is True
    assert breaker.state("p") == "half_open"
    breaker.record_failure("p")
    assert breaker.state("p") == "open"
    clock.advance(4.0)
    assert breaker.allow("p") is False
    clock.advance(1.0)
    assert breaker.allow("p") is True
    assert breaker.state("p") == "half_open"


def test_failure_while_open_restarts_cooldown() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=clock)
    breaker.record_failure("p")
    clock.advance(8.0)
    breaker.record_failure("p")
    clock.advance(3.0)  # only 3s since the latest failure
    assert breaker.allow("p") is False
    clock.advance(7.0)
    assert breaker.allow("p") is True


def test_reset_zeroes_state_and_counters() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=clock)
    breaker.record_failure("p")
    breaker.allow("p")
    breaker.reset("p")
    snap = breaker.snapshot("p")
    assert snap["state"] == "closed"
    assert snap["failures_total"] == 0
    assert snap["rejections_total"] == 0
    assert breaker.allow("p") is True


def test_snapshot_of_unknown_key_is_closed_without_creating_an_entry() -> None:
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=1.0, clock=FakeClock())
    assert breaker.state("nope") == "closed"
    assert breaker.snapshot("nope")["state"] == "closed"
    assert breaker.snapshots() == []


def test_snapshots_are_sorted_and_keys_are_independent() -> None:
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=5.0, clock=FakeClock())
    breaker.record_failure("zeta")
    breaker.record_success("alpha")
    breaker.record_success("mid")
    assert [s["key"] for s in breaker.snapshots()] == ["alpha", "mid", "zeta"]
    assert breaker.state("zeta") == "open"
    assert breaker.state("alpha") == "closed"


def test_invalid_config_and_env_raise_value_error() -> None:
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CircuitBreaker(cooldown_s=-1.0)
    with pytest.raises(ValueError):
        CircuitBreaker(cooldown_s=float("nan"))
    with pytest.raises(ValueError):
        CircuitBreaker.from_env({"SWARM_CIRCUIT_FAILURE_THRESHOLD": "nope"})
    with pytest.raises(ValueError):
        CircuitBreaker.from_env({"SWARM_CIRCUIT_COOLDOWN_MS": "-1"})
    with pytest.raises(ValueError):
        CircuitBreaker.from_env({"SWARM_CIRCUIT_FAILURE_THRESHOLD": "0"})


def test_from_env_defaults_and_overrides() -> None:
    default = CircuitBreaker.from_env({})
    assert default._failure_threshold == DEFAULT_FAILURE_THRESHOLD
    assert default._cooldown_s == pytest.approx(DEFAULT_COOLDOWN_MS / 1000.0)
    custom = CircuitBreaker.from_env({"SWARM_CIRCUIT_FAILURE_THRESHOLD": "7", "SWARM_CIRCUIT_COOLDOWN_MS": "1500"})
    assert custom._failure_threshold == 7
    assert custom._cooldown_s == pytest.approx(1.5)


def test_native_backend_delegates_when_available() -> None:
    from swarm import _native  # type: ignore[attr-defined]

    if not hasattr(_native, "CircuitBreakerRegistry"):
        pytest.skip("swarm._native.CircuitBreakerRegistry not built in this interpreter")
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=0.0, use_native=True)
    assert breaker.backend == "native"
    assert breaker.allow("p") is True
    breaker.record_failure("p")
    breaker.record_failure("p")
    assert breaker.state("p") == "open"
    assert breaker.allow("p") is True  # cooldown 0 -> half-open trial
    assert breaker.state("p") == "half_open"
    assert breaker.allow("p") is False
    breaker.record_success("p")
    assert breaker.state("p") == "closed"
    snap = breaker.snapshot("p")
    assert set(snap) == {
        "key",
        "state",
        "consecutive_failures",
        "failures_total",
        "successes_total",
        "rejections_total",
        "remaining_cooldown_ms",
    }
    assert snap["failures_total"] == 2
    assert snap["successes_total"] == 1
    breaker.reset("p")
    assert breaker.snapshot("p")["failures_total"] == 0
    assert isinstance(breaker.snapshots(), list)
