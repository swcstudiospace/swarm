"""U38: fixed-seed budget CI + shrinker + exact seed replay (tests/seeded_harness.py).

Negative controls are planted here: a predicate that fails on a generated case
must be replayed exactly from its recorded seed and shrunk to the minimal
reproducer, and a planted budget breach must raise the typed BudgetExceeded.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import seeded_harness as h

ROOT = Path(__file__).resolve().parent.parent

PINNED_BUDGETS = {
    "fsm_conformance": (7300, 30),
    "graph_authority_mirror": (60, 30),
    "loop_guard": (300, 30),
    "retry_limiter": (550, 30),
    "claims_engine": (2400, 60),
    "orch_status_write_selector": (4000, 60),
}


@pytest.fixture(autouse=True)
def _fresh_seed():
    h.reset_seed_cache()
    h.reset_windows()
    yield
    h.reset_seed_cache()
    try:
        h.check_windows()
    finally:
        h.reset_windows()


def _ints(rng: h.random.Random, count: int = 200) -> list[int]:
    return [rng.randint(0, 9) for _ in range(count)]


def test_seed_resolution_default_env_random_and_invalid(monkeypatch):
    monkeypatch.delenv(h.SEED_ENV, raising=False)
    assert h.resolved_base_seed() == h.DEFAULT_SEED
    h.reset_seed_cache()
    monkeypatch.setenv(h.SEED_ENV, "12345")
    assert h.resolved_base_seed() == 12345
    h.reset_seed_cache()
    monkeypatch.setenv(h.SEED_ENV, "random")
    drawn = h.resolved_base_seed()
    assert 0 <= drawn < 2**31
    assert h.resolved_base_seed() == drawn  # stable within the process: replayable
    for bad in ("abc", "-1", "12.5", "", str(2**63)):
        h.reset_seed_cache()
        monkeypatch.setenv(h.SEED_ENV, bad)
        with pytest.raises(h.SeedError):
            h.resolved_base_seed()


def test_seed_for_is_deterministic_suite_specific_and_base_sensitive():
    assert h.seed_for("loop_guard", base=20261222) == h.seed_for("loop_guard", base=20261222)
    assert h.seed_for("loop_guard", base=20261222) != h.seed_for("retry_limiter", base=20261222)
    assert h.seed_for("loop_guard", base=1) != h.seed_for("loop_guard", base=2)


def test_exact_replay_same_seed_identical_sequence_across_fresh_rngs():
    a = h.seeded_rng("loop_guard")
    b = h.seeded_rng("loop_guard")
    assert [a.random() for _ in range(50)] == [b.random() for _ in range(50)]
    seed = h.seed_for("loop_guard")
    first = h.replay(seed, _ints)
    assert h.replay(seed, _ints) == first
    assert h.replay(seed + 1, _ints) != first


def test_planted_failure_replays_exactly_and_shrinks_to_minimal():
    # Negative control: the case at index 5 of the seeded sequence is planted
    # as the failure. Replay must reproduce it exactly; the shrinker must
    # reduce the sequence to that single case; the printed REPLAY line must
    # carry the exact seed and minimal case.
    seed = h.seed_for("planted_failure")
    sequence = h.replay(seed, _ints)
    target = sequence[5]
    with pytest.raises(h.SeededFailure) as caught:
        h.run_seeded("planted_failure", _ints, lambda c: c == target, count=200, seed=seed, allow_unpinned=True)
    failure = caught.value
    assert failure.seed == seed
    assert failure.minimal == [target]
    assert h.replay(failure.seed, _ints)[5] == target
    assert f"SWARM_TEST_SEED={h.resolved_base_seed()}" in failure.replay_line
    assert f"seed={seed}" in failure.replay_line
    assert str([target]) in failure.replay_line


def test_explicit_seed_failure_replay_line_does_not_claim_false_base():
    # F-20: a divergent explicit seed/base is rejected at the suite entry
    # points, so the printed resolved base can never diverge from the run.
    seed = h.seed_for("planted_failure") + 1
    assert seed != h.seed_for("planted_failure")
    with pytest.raises(h.SeedError, match="diverges from the single resolved seed source"):
        h.run_seeded("planted_failure", _ints, lambda c: False, count=200, seed=seed, allow_unpinned=True)
    with pytest.raises(h.SeedError, match="diverges from the single resolved seed source"):
        h.seeded_rng("loop_guard", base=h.resolved_base_seed() + 1)
    # Directly constructed failures still never claim a false reproducing base.
    failure = h.SeededFailure("planted_failure", seed, h.resolved_base_seed(), [1], 200)
    assert failure.base_seed == h.resolved_base_seed()
    assert f"SWARM_TEST_SEED={h.resolved_base_seed()}" not in failure.replay_line
    assert h.replay(failure.seed, _ints)[5] == h.replay(seed, _ints)[5]


def test_run_seeded_caps_max_seconds_at_pinned_budget(monkeypatch):
    def slow_generate(rng):
        h.time.sleep(0.3)
        return [1, 2, 3]
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=300, max_seconds=0.05))
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", slow_generate, lambda c: False, count=3, max_seconds=3600)


def test_run_seeded_caps_unpinned_max_seconds_at_ceiling(monkeypatch):
    import contextlib
    captured = []
    orig = h._time_limit
    @contextlib.contextmanager
    def spy(suite, seconds):
        captured.append(seconds)
        with orig(suite, seconds):
            yield
    monkeypatch.setattr(h, "_time_limit", spy)
    h.run_seeded("ad_hoc_suite", _ints, lambda c: False, count=200, max_seconds=3600, allow_unpinned=True)
    h.run_seeded("ad_hoc_suite", _ints, lambda c: False, count=200, max_seconds=5.0, allow_unpinned=True)
    h.run_seeded("ad_hoc_suite", _ints, lambda c: False, count=200, allow_unpinned=True)
    assert captured == [30.0, 5.0, 30.0]


def test_time_limit_restores_preexisting_timer_after_its_own_alarm():
    if not hasattr(h.signal, "setitimer") or h.threading.current_thread() is not h.threading.main_thread():
        pytest.skip("SIGALRM unavailable")
    fired = []
    def outer_handler(signum, frame):
        fired.append(signum)
    prev_handler = h.signal.signal(h.signal.SIGALRM, outer_handler)
    h.signal.setitimer(h.signal.ITIMER_REAL, 5.0)
    try:
        with pytest.raises(h.BudgetExceeded):
            with h._time_limit("loop_guard", 0.05):
                h.time.sleep(1)
        assert h.signal.getsignal(h.signal.SIGALRM) is outer_handler
        remaining = h.signal.getitimer(h.signal.ITIMER_REAL)[0]
        assert 4.0 < remaining <= 5.0  # outer deadline restored (~5s minus inner elapsed), not inner/cleared
        assert not fired
    finally:
        h.signal.setitimer(h.signal.ITIMER_REAL, 0)
        h.signal.signal(h.signal.SIGALRM, prev_handler)


def test_shrinker_keeps_every_needed_case_and_rejects_non_failing_input():
    noisy = [9, 3, 1, 5, 9, 3, 0, 5, 9]
    minimal = h.shrink(noisy, lambda seq: 3 in seq and 5 in seq)
    assert minimal == [3, 5]
    with pytest.raises(h.SeededHarnessError):
        h.shrink([1, 2], lambda seq: 7 in seq)


def test_budget_breach_is_a_typed_loud_failure():
    budget = h.SUITE_BUDGETS["loop_guard"]
    with pytest.raises(h.BudgetExceeded):
        h.seeded_rng("loop_guard", cases=budget.max_cases + 1)
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", _ints, lambda c: False, count=budget.max_cases + 1)
    # Planted time breach: a negative time budget is exceeded by construction.
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", _ints, lambda c: False, count=10, max_seconds=-1.0)
    # Planted shrink-evaluation breach.
    with pytest.raises(h.BudgetExceeded):
        h.shrink(list(range(100)), lambda seq: bool(seq), max_evals=3)


def test_random_seed_survives_cache_reset(monkeypatch):
    monkeypatch.setenv(h.SEED_ENV, "random")
    h.reset_seed_cache()
    drawn = h.resolved_base_seed()
    h.reset_seed_cache()
    assert h.resolved_base_seed() == drawn


def test_windows_accumulate_across_checks():
    h.reset_windows()
    h._windows["loop_guard"] = h.time.monotonic() - 20
    h.check_windows()  # 20s accumulated, segment closed, no raise yet
    assert "loop_guard" not in h._windows
    h._windows["loop_guard"] = h.time.monotonic() - 20
    with pytest.raises(h.BudgetExceeded):
        h.check_windows()  # cumulative 40s > 30s pinned budget
    # Breach total is retained, not discarded: a check with no new segment
    # does not re-raise it, but the next segment reports the new cumulative.
    assert h._elapsed["loop_guard"] >= 40
    h.check_windows()
    h._windows["loop_guard"] = h.time.monotonic() - 20
    with pytest.raises(h.BudgetExceeded, match=r"60\.\ds"):
        h.check_windows()  # cumulative 60s, reported again (not reset to 20s)


def test_run_seeded_refuses_unpinned_without_explicit_allowance():
    with pytest.raises(h.SeededHarnessError):
        h.run_seeded("typo_suite", _ints, lambda c: False, count=10)
    assert h.run_seeded("typo_suite", _ints, lambda c: False, count=200, allow_unpinned=True)


def test_run_seeded_bounds_generation_time():
    def slow_generate(rng):
        h.time.sleep(0.3)
        return [1, 2, 3]
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", slow_generate, lambda c: False, count=3, max_seconds=0.05)
    with pytest.raises(h.BudgetExceeded):
        h.shrink(list(range(50)), lambda seq: h.time.sleep(0.05) or bool(seq), max_seconds=0.01)


def test_run_seeded_cumulative_time_accumulates_across_calls(monkeypatch):
    # F-21: many run_seeded calls each under the per-call limit must still
    # breach the pinned cumulative budget.
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=300, max_seconds=0.3))
    def slow(rng):
        h.time.sleep(0.2)
        return [1, 2, 3]
    h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.25)
    with pytest.raises(h.BudgetExceeded, match="cumulative seeded time"):
        h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.25)


def test_work_before_first_seeded_call_is_attributed():
    # F-21: generation before the first seeded_rng call counts via test start.
    h.note_test_start()
    h._test_start_at -= 20
    h.seeded_rng("loop_guard")
    with pytest.raises(h.BudgetExceeded):
        h.check_windows()


def test_budgets_are_pinned_to_the_surveyed_suite_sizes():
    assert {name: (b.max_cases, b.max_seconds) for name, b in h.SUITE_BUDGETS.items()} == PINNED_BUDGETS
    # Every budget is bounded: no suite may declare an unbounded (None/inf) budget.
    for budget in h.SUITE_BUDGETS.values():
        assert budget.max_cases > 0 and budget.max_seconds > 0


def test_run_seeded_rejects_generate_returning_wrong_count():
    # F-17: the actual generated list, not just declared count, is budgeted.
    with pytest.raises(h.BudgetExceeded, match=r"generate\(\) returned 200 cases.*count=10"):
        h.run_seeded("loop_guard", _ints, lambda c: False, count=10)
    with pytest.raises(h.BudgetExceeded, match=r"generate\(\) returned 200 cases.*count=10"):
        h.run_seeded("ad_hoc_suite", _ints, lambda c: False, count=10, allow_unpinned=True)
    with pytest.raises(h.BudgetExceeded, match=r"generate\(\) returned 0 cases.*count=10"):
        h.run_seeded("loop_guard", lambda rng: [], lambda c: False, count=10)


class _FakeConfig:
    def __init__(self, seed):
        self._seed = seed

    def getoption(self, name, default=None):
        return self._seed if name == "--swarm-test-seed" else default


def test_pytest_configure_rejects_flag_defeating_the_ci_seed_pin(monkeypatch):
    # F-16: flag (CLI or PYTEST_ADDOPTS, same getoption path) over the CI pin.
    from conftest import pytest_configure
    monkeypatch.delenv("SWARM_TEST_ENGINE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv(h.SEED_ENV, str(h.DEFAULT_SEED))
    h.reset_seed_cache()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig("999"))
    h.reset_seed_cache()
    pytest_configure(_FakeConfig(str(h.DEFAULT_SEED)))  # same seed: allowed
    # Step-env override under CI (no flag) is also rejected.
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv(h.SEED_ENV, "999")
    h.reset_seed_cache()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    # F-19: step-env override unsetting CI but keeping runner markers still pins.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(h.SEED_ENV, "999")
    h.reset_seed_cache()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    h.reset_seed_cache()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    # Local exploration without the pin/CI marker stays allowed.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(h.SEED_ENV, raising=False)
    h.reset_seed_cache()
    pytest_configure(_FakeConfig("999"))
    assert h.resolved_base_seed() == 999


def test_ci_test_job_pins_the_exact_default_seed_as_interim_proxy():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    match = re.search(r'SWARM_TEST_SEED:\s*"(\d+)"', ci)
    assert match is not None, "CI test job must pin SWARM_TEST_SEED"
    assert int(match.group(1)) == h.DEFAULT_SEED
    pytest_lines = [ln for ln in ci.splitlines() if "pytest" in ln]
    assert all("--swarm-test-seed" not in ln and "PYTEST_ADDOPTS" not in ln for ln in pytest_lines)
    # CONFLICT-04: branch protection is 404, so this is the interim proxy,
    # never claimed as armed required-check membership.
    assert "interim proxy" in ci and "CONFLICT-04" in ci
