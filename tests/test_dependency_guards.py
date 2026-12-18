"""Dependency guards: typed rejections, per-project isolation, dedicated bulkheads, global backstop."""
from __future__ import annotations

import pytest

from swarm.bulkhead import BulkheadSaturated
from swarm.dependency_guards import (
    DEFAULT_DEPENDENCIES,
    CircuitOpen,
    DependencyGuards,
)
from swarm.errors import ErrorCode, SwarmError


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_typed_rejection_isolation_and_recovery() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=2,
        project_cooldown_s=60.0,
        backstop_failure_threshold=10,
        bulkhead_limit=4,
        clock=clock,
    )
    for _ in range(2):
        with pytest.raises(SwarmError):
            with guards.guard("linear", "alpha"):
                raise SwarmError(ErrorCode.E_DEP, "linear down")
    assert guards.breaker_state("alpha", "linear") == "open"
    assert guards.backstop_state("linear") == "closed"
    with pytest.raises(CircuitOpen) as excinfo:
        guards.guard("linear", "alpha").__enter__()
    err = excinfo.value
    assert err.code is ErrorCode.E_CAPACITY
    assert err.scope == "project"
    assert err.dependency == "linear" and err.project == "alpha"
    assert err.retry_after_s > 0
    assert str(err).startswith("E-CAPACITY: REJECTED_BY_CIRCUIT:")
    assert err.details["dependency"] == "linear"

    # Other project and other dependency keep working.
    with guards.guard("linear", "beta"):
        pass
    with guards.guard("notion", "alpha"):
        pass
    assert guards.breaker_state("beta", "linear") == "closed"
    assert guards.breaker_state("alpha", "notion") == "closed"

    snap = {item.dependency: item for item in guards.snapshot() if item.project == "alpha"}
    assert snap["linear"].state == "open" and snap["linear"].failures_total == 2
    assert snap["linear"].limit == 4

    # After cooldown a single half-open probe is admitted and closes the circuit on success.
    clock.advance(61.0)
    with guards.guard("linear", "alpha"):
        pass
    assert guards.breaker_state("alpha", "linear") == "closed"
    payload = guards.as_dict()
    assert payload["dependencies"] == sorted(DEFAULT_DEPENDENCIES)
    assert payload["backstops"]["linear"] == "closed"


def test_permanent_errors_and_non_swarm_exceptions_never_trip() -> None:
    guards = DependencyGuards(
        project_failure_threshold=1,
        project_cooldown_s=60.0,
        backstop_failure_threshold=1,
    )
    for _ in range(3):
        with pytest.raises(SwarmError):
            with guards.guard("notion", "alpha"):
                raise SwarmError(ErrorCode.E_INPUT, "bad request")
        with pytest.raises(RuntimeError):
            with guards.guard("notion", "alpha"):
                raise RuntimeError("caller bug")
    assert guards.breaker_state("alpha", "notion") == "closed"
    assert guards.backstop_state("notion") == "closed"
    snap = next(i for i in guards.snapshot() if i.dependency == "notion")
    assert snap.failures_total == 0
    assert snap.successes_total == 0


def test_dedicated_bulkheads_per_project_and_dependency_are_isolated() -> None:
    guards = DependencyGuards(bulkhead_limit=1, global_bulkhead_limit=4)
    with guards.guard("linear", "alpha"):
        with pytest.raises(BulkheadSaturated) as excinfo:
            guards.guard("linear", "alpha").__enter__()
        assert excinfo.value.code is ErrorCode.E_CAPACITY
        assert excinfo.value.details["dependency"] == "alpha:linear"
        assert guards.breaker_state("alpha", "linear") == "closed"
        # Other dependency and other project keep their own slots.
        with guards.guard("notion", "alpha"):
            pass
        with guards.guard("linear", "beta"):
            pass
    # Slot released after the holder exits.
    with guards.guard("linear", "alpha"):
        pass


def test_global_backstop_trips_across_projects_and_recovers() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=10,
        project_cooldown_s=60.0,
        backstop_failure_threshold=3,
        backstop_cooldown_s=30.0,
        clock=clock,
    )
    for project in ("alpha", "beta", "gamma"):
        with pytest.raises(SwarmError):
            with guards.guard("muse", project):
                raise SwarmError(ErrorCode.E_TIMEOUT, "muse timeout")
    assert guards.backstop_state("muse") == "open"
    with pytest.raises(CircuitOpen) as excinfo:
        guards.guard("muse", "delta").__enter__()
    assert excinfo.value.scope == "global"
    assert excinfo.value.project == "delta"
    # Unrelated dependency is unaffected by the muse backstop.
    with guards.guard("http_edge", "delta"):
        pass
    clock.advance(31.0)
    with guards.guard("muse", "alpha"):
        pass
    assert guards.backstop_state("muse") == "closed"


def test_guard_input_validation() -> None:
    guards = DependencyGuards()
    with pytest.raises(SwarmError) as excinfo:
        guards.guard("nope", "alpha").__enter__()
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        guards.guard("linear", "  ").__enter__()
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        guards.guard("linear", "alpha", timeout_s=-1).__enter__()
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        guards.breaker_state("alpha", "unknown")
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_project_bulkhead_saturation_releases_half_open_probe() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=1,
        project_cooldown_s=60.0,
        backstop_failure_threshold=10,
        backstop_cooldown_s=60.0,
        bulkhead_limit=1,
        global_bulkhead_limit=4,
        clock=clock,
    )
    with pytest.raises(SwarmError):
        with guards.guard("linear", "alpha"):
            raise SwarmError(ErrorCode.E_DEP, "linear down")
    assert guards.breaker_state("alpha", "linear") == "open"
    clock.advance(61.0)
    holder = guards._get_bulkhead("alpha", "linear").acquire()
    try:
        with pytest.raises(BulkheadSaturated):
            guards.guard("linear", "alpha").__enter__()
    finally:
        holder.__exit__(None, None, None)
    # The half-open probe was released: a fresh call enters instead of wedging in CircuitOpen.
    with guards.guard("linear", "alpha"):
        pass
    assert guards.breaker_state("alpha", "linear") == "closed"


def test_project_rejection_releases_backstop_half_open_probe() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=1,
        project_cooldown_s=60.0,
        backstop_failure_threshold=1,
        backstop_cooldown_s=30.0,
        clock=clock,
    )
    with pytest.raises(SwarmError):
        with guards.guard("linear", "alpha"):
            raise SwarmError(ErrorCode.E_DEP, "linear down")
    assert guards.breaker_state("alpha", "linear") == "open"
    assert guards.backstop_state("linear") == "open"
    clock.advance(31.0)
    with pytest.raises(CircuitOpen) as excinfo:
        guards.guard("linear", "alpha").__enter__()
    assert excinfo.value.scope == "project"
    clock.advance(30.0)
    # The backstop probe was released: once the project cooldown elapses the call can enter.
    with guards.guard("linear", "alpha"):
        pass
    assert guards.breaker_state("alpha", "linear") == "closed"
    assert guards.backstop_state("linear") == "closed"


def test_project_cap_refusal_releases_backstop_half_open_probe() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=10,
        project_cooldown_s=60.0,
        backstop_failure_threshold=1,
        backstop_cooldown_s=30.0,
        max_projects=1,
        clock=clock,
    )
    with pytest.raises(SwarmError):
        with guards.guard("linear", "alpha"):
            raise SwarmError(ErrorCode.E_TIMEOUT, "linear timeout")
    assert guards.backstop_state("linear") == "open"
    clock.advance(31.0)
    # A new project beyond max_projects is refused with E-CAPACITY; the admitted
    # backstop half-open trial must be released, not wedged.
    with pytest.raises(SwarmError) as excinfo:
        guards.guard("linear", "beta").__enter__()
    assert excinfo.value.code is ErrorCode.E_CAPACITY
    clock.advance(30.0)
    with guards.guard("linear", "alpha"):
        pass
    assert guards.backstop_state("linear") == "closed"


def test_global_bulkhead_saturation_releases_backstop_half_open_probe() -> None:
    clock = FakeClock()
    guards = DependencyGuards(
        project_failure_threshold=10,
        project_cooldown_s=60.0,
        backstop_failure_threshold=1,
        backstop_cooldown_s=30.0,
        bulkhead_limit=4,
        global_bulkhead_limit=1,
        clock=clock,
    )
    with pytest.raises(SwarmError):
        with guards.guard("linear", "alpha"):
            raise SwarmError(ErrorCode.E_TIMEOUT, "linear timeout")
    assert guards.backstop_state("linear") == "open"
    clock.advance(31.0)
    holder = guards._global_bulkheads["linear"].acquire()
    try:
        with pytest.raises(BulkheadSaturated):
            guards.guard("linear", "beta").__enter__()
    finally:
        holder.__exit__(None, None, None)
    # The backstop probe was released: a fresh call enters instead of wedging in CircuitOpen.
    with guards.guard("linear", "beta"):
        pass
    assert guards.backstop_state("linear") == "closed"
