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
    # F-34: max_cases is the per-RNG primitive-draw ceiling for seeded_rng
    # suites (logical case counts 7300/60/300/550/2400/4000 draw several
    # primitives per case in loop_guard/claims/graph/orch).
    "fsm_conformance": (30000, 30),
    "graph_authority_mirror": (5000, 30),
    "loop_guard": (30000, 30),
    "retry_limiter": (600, 30),
    "claims_engine": (40000, 60),
    "orch_status_write_selector": (150000, 60),
}


@pytest.fixture(autouse=True)
def _fresh_seed():
    # F-28: harness self-tests exercise resolution/reset in a suspended
    # pin; real suites run sealed after pytest_configure.
    with h._pin_suspended():
        h._reset_seed_cache()
        h._reset_windows()
        yield
        # F-46: a test may have re-sealed inside the suspended region;
        # re-suspend so teardown resets do not raise 'sealed'.
        with h._pin_suspended():
            h._reset_seed_cache()
            h._reset_windows()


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
    base = h.resolved_base_seed()
    assert h.seed_for("loop_guard", base=base) == h.seed_for("loop_guard", base=base)
    assert h.seed_for("loop_guard", base=base) != h.seed_for("retry_limiter", base=base)
    # F-50: a divergent explicit base is rejected (single seed source).
    with pytest.raises(h.SeedError, match="diverges from the single resolved seed source"):
        h.seed_for("loop_guard", base=h.resolved_base_seed() + 1)


def test_exact_replay_same_seed_identical_sequence_across_fresh_rngs():
    a = h.seeded_rng("loop_guard")
    b = h.seeded_rng("loop_guard")
    assert [a.random() for _ in range(50)] == [b.random() for _ in range(50)]
    seed = h.seed_for("loop_guard")
    first = h.replay(seed, _ints, suite="loop_guard")
    assert h.replay(seed, _ints, suite="loop_guard") == first
    with pytest.raises(h.SeedError, match="diverges from the single resolved seed source"):
        h.replay(seed + 1, _ints, suite="loop_guard")


def test_planted_failure_replays_exactly_and_shrinks_to_minimal():
    # Negative control: the case at index 5 of the seeded sequence is planted
    # as the failure. Replay must reproduce it exactly; the shrinker must
    # reduce the sequence to that single case; the printed REPLAY line must
    # carry the exact seed and minimal case.
    seed = h.seed_for("planted_failure")
    sequence = h.replay(seed, _ints, suite="planted_failure")
    target = sequence[5]
    with pytest.raises(h.SeededFailure) as caught:
        h.run_seeded("planted_failure", _ints, lambda c: c == target, count=200, seed=seed, allow_unpinned=True)
    failure = caught.value
    assert failure.seed == seed
    assert failure.minimal == [target]
    assert h.replay(failure.seed, _ints, suite="planted_failure")[5] == target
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
    with pytest.raises(h.SeedError, match="diverges from the single resolved seed source"):
        h.replay(failure.seed, _ints, suite="planted_failure")


def test_run_seeded_caps_max_seconds_at_pinned_budget(monkeypatch):
    def slow_generate(rng):
        h.time.sleep(0.3)
        return [1, 2, 3]
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=300, max_seconds=0.05))
    try:
        with pytest.raises(h.BudgetExceeded):
            h.run_seeded("loop_guard", slow_generate, lambda c: False, count=3, max_seconds=3600)
    finally:
        # The deliberately-over-budget run charged the suite window;
        # clear it so the conftest teardown budget check does not
        # re-report this test's own planted breach as an ERROR.
        h._reset_windows()


def test_run_seeded_caps_unpinned_max_seconds_at_ceiling(monkeypatch):
    captured = []
    orig = h._run_bounded
    def spy(suite, limit, work):
        captured.append(limit)
        return orig(suite, limit, work)
    monkeypatch.setattr(h, "_run_bounded", spy)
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
    # F-38: breach total is retained for diagnostics but reported exactly
    # once — later checks (new segment, next test, final=True) never
    # re-raise it into unrelated tests' teardowns or sessionfinish.
    assert h._elapsed["loop_guard"] >= 40
    h.check_windows()
    h._windows["loop_guard"] = h.time.monotonic() - 20
    h.check_windows()  # cumulative 60s: retained, not re-reported
    assert h._elapsed["loop_guard"] >= 60
    h.note_test_start()
    h.check_windows()
    h.check_windows(final=True)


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
    # Backdate the next window so the cumulative breach does not depend
    # on wall-clock sleep segmentation under load (a prior test's
    # watchdog can truncate the first call's measured segment).
    h._open_window("loop_guard")
    h._windows["loop_guard"] -= 0.25
    with pytest.raises(h.BudgetExceeded, match="cumulative seeded time"):
        h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.25)


def test_work_before_first_seeded_call_is_attributed():
    # F-21: generation before the first seeded_rng call counts via test start.
    h.note_test_start()
    h._test_start_at -= 35
    h.seeded_rng("loop_guard")
    with pytest.raises(h.BudgetExceeded):
        h.check_windows()


def test_sealed_pins_refuse_mid_session_reset_and_reresolution(monkeypatch):
    # F-28: after sealing (pytest_configure), public resets refuse and a
    # cherry-picked env value re-resolving via the private reset raises.
    monkeypatch.delenv(h.SEED_ENV, raising=False)
    h._reset_seed_cache()
    h._seal_pins()
    h.resolved_base_seed()
    try:
        with pytest.raises(h.SeededHarnessError, match="sealed"):
            h.reset_seed_cache()
        with pytest.raises(h.SeededHarnessError, match="sealed"):
            h.reset_windows()
        # F-37: private resets refuse once sealed too, and env mutation
        # cannot re-derive suites: sealed resolution returns the pin.
        with pytest.raises(h.SeededHarnessError, match="sealed"):
            h._reset_seed_cache()
        with pytest.raises(h.SeededHarnessError, match="sealed"):
            h._reset_windows()
        monkeypatch.setenv(h.SEED_ENV, "999")
        with pytest.raises(h.SeedError, match="changed after sealing"):
            h.resolved_base_seed()
    finally:
        with h._pin_suspended():
            h._reset_seed_cache()


def test_run_seeded_failure_folds_window_without_teardown_hook():
    # F-29: failure paths fold immediately; no open window remains for a
    # later call to attribute the inter-call gap to.
    seed = h.seed_for("planted_failure")
    sequence = h.replay(seed, _ints, suite="planted_failure")
    with pytest.raises(h.SeededFailure):
        h.run_seeded("planted_failure", _ints, lambda c: c == sequence[0], count=200, seed=seed, allow_unpinned=True)
    assert "planted_failure" not in h._windows
    def slow(rng):
        h.time.sleep(0.3)
        return [1, 2, 3]
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.05)
    assert "loop_guard" not in h._windows


def test_time_limit_bounds_threaded_swallowed_and_tampered_blocks():
    # F-27 threaded run: no SIGALRM in a worker thread, watchdog bounds it.
    outcome = []
    def worker():
        try:
            with h._time_limit("loop_guard", 0.05):
                h.time.sleep(0.5)
        except h.BudgetExceeded:
            outcome.append("budget")
        except BaseException as exc:  # pragma: no cover - diagnostic
            outcome.append(type(exc).__name__)
    t = h.threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert outcome == ["budget"]
    # Swallowed BudgetExceeded + return: still rejected after the block.
    def swallowing_generate(rng):
        try:
            h.time.sleep(1)
        except h.BudgetExceeded:
            pass
        return [1, 2, 3]
    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", swallowing_generate, lambda c: False, count=3, max_seconds=0.05)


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
    # F-46: a successful configure seals the pins, so later resets in this
    # test go through the trusted suspension instead of the sealed public reset.
    def _reset():
        with h._pin_suspended():
            h._reset_seed_cache()
    monkeypatch.setenv(h.SEED_ENV, str(h.DEFAULT_SEED))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _reset()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig("999"))
    _reset()
    pytest_configure(_FakeConfig(str(h.DEFAULT_SEED)))  # same seed: allowed; seals
    # Step-env override under CI (no flag) is also rejected.
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv(h.SEED_ENV, "999")
    _reset()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    # F-19: step-env override unsetting CI but keeping runner markers still pins.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(h.SEED_ENV, "999")
    _reset()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    _reset()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    for _marker in h._CI_PRESENT_MARKERS:
        monkeypatch.delenv(_marker, raising=False)
    # F-26: `env -u` of the classic five markers still leaves runner markers.
    monkeypatch.setenv("GITHUB_REPOSITORY", "swcstudiospace/swarm")
    monkeypatch.setenv("RUNNER_OS", "Linux")
    _reset()
    with pytest.raises(pytest.UsageError, match="defeats the pinned CI seed"):
        pytest_configure(_FakeConfig(None))
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("RUNNER_OS", raising=False)
    # Local exploration without the pin/CI marker stays allowed.
    # F-76: clear every CI-present marker, not just CI/SEED, or a real
    # runner's remaining GITHUB_*/RUNNER_* markers re-pin the seed.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    for _marker in h._CI_PRESENT_MARKERS:
        monkeypatch.delenv(_marker, raising=False)
    monkeypatch.delenv(h.SEED_ENV, raising=False)
    _reset()
    pytest_configure(_FakeConfig("999"))
    assert h.resolved_base_seed() == 999


def test_ci_test_job_pins_the_exact_default_seed_as_interim_proxy():
    # F-26: scope every assertion to the `test` job’s section so a decoy
    # job carrying the first SWARM_TEST_SEED cannot satisfy the proxy.
    lines = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8").splitlines()
    start = lines.index("  test:")
    end = next(i for i in range(start + 1, len(lines)) if re.match(r"  \S[^:]*:$", lines[i]))
    section = "\n".join(lines[start:end])
    matches = re.findall(r'SWARM_TEST_SEED:\s*"(\d+)"', section)
    assert matches == [str(h.DEFAULT_SEED)], "test job must pin exactly the default seed, once"
    pytest_lines = [ln for ln in lines[start:end] if "pytest" in ln]
    assert pytest_lines and all("--swarm-test-seed" not in ln and "PYTEST_ADDOPTS" not in ln for ln in pytest_lines)
    assert not re.search(r"env -u[^|\n]*(CI|GITHUB_ACTIONS|GITHUB_RUN_ID|GITHUB_WORKFLOW|GITHUB_RUN_NUMBER|SWARM_TEST_SEED)", section), (
        "test job must not unset CI/runner/seed markers around pytest"
    )
    # F-56: env -i / unset / env --unset scrubbing every marker also fails open.
    assert not re.search(r"(env\s+(-i|--ignore-environment|--unset)|\bunset\b)[^\n]*(CI|GITHUB_|RUNNER_|SWARM_TEST_SEED)", section)
    assert not re.search(r"env\s+-i\b[^\n]*pytest", section)
    assert len(re.findall(r"SWARM_TEST_SEED\s*[:=]", section)) == 1, "seed assigned only by the single pin"
    # CONFLICT-04: branch protection is 404, so this is the interim proxy,
    # never claimed as armed required-check membership.
    assert "interim proxy" in section and "CONFLICT-04" in section


def test_seeded_rng_counts_actual_draws_without_declared_cases(monkeypatch):
    # F-34: draws are counted per RNG against max_cases even when the
    # caller omits `cases` (previously the check was skipped entirely).
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=5, max_seconds=30.0))
    rng = h.seeded_rng("loop_guard")
    for _ in range(5):
        rng.random()
    assert rng.draws == 5
    with pytest.raises(h.BudgetExceeded, match="seeded draws"):
        rng.random()
    rng2 = h.seeded_rng("loop_guard", cases=5)
    with pytest.raises(h.BudgetExceeded, match="seeded draws"):
        for _ in range(6):
            rng2.randint(0, 100)


def test_second_run_seeded_call_not_recharged_since_test_start():
    # F-35: after the first call folds, _test_start_at advances to the
    # fold, so the second same-suite call only charges its own segment.
    h.note_test_start()
    h._test_start_at -= 20
    h.run_seeded("loop_guard", lambda rng: [1, 2, 3], lambda c: False, count=3)
    assert 20 <= h._elapsed["loop_guard"] < 21
    h.run_seeded("loop_guard", lambda rng: [1, 2, 3], lambda c: False, count=3)
    assert h._elapsed["loop_guard"] < 21  # not ~40s recharged since test start


def test_unpinned_cumulative_shared_across_rotating_suite_names(monkeypatch):
    # F-39: allow_unpinned calls accumulate into one bucket; rotating
    # suite names cannot reset the cumulative total.
    monkeypatch.setattr(h, "_UNPINNED_MAX_SECONDS", 0.3)
    def slow(rng):
        h.time.sleep(0.2)
        return [1, 2, 3]
    h.run_seeded("ad_hoc_a", slow, lambda c: False, count=3, max_seconds=0.25, allow_unpinned=True)
    with pytest.raises(h.BudgetExceeded, match="unpinned bucket"):
        h.run_seeded("ad_hoc_b", slow, lambda c: False, count=3, max_seconds=0.25, allow_unpinned=True)


def test_run_seeded_from_worker_thread_is_time_bounded():
    # F-36: off the main thread the per-call limit still bounds the
    # caller (daemon offload + join timeout), not just post-hoc checks.
    outcome = []
    def slow(rng):
        h.time.sleep(5)
        return [1, 2, 3]
    def worker():
        try:
            h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.05)
        except h.BudgetExceeded:
            outcome.append("budget")
    started = h.time.monotonic()
    t = h.threading.Thread(target=worker)
    t.start()
    t.join(timeout=3)
    assert outcome == ["budget"]
    assert h.time.monotonic() - started < 2


def test_watchdog_interrupts_hanging_threaded_block_promptly():
    # F-45/F-78: off-main-thread _time_limit must interrupt at the deadline,
    # not spin until the block returns. Async injection cannot interrupt a
    # C-level sleep, so the hang is a Python loop the injection can land in.
    outcome = []
    def worker():
        try:
            with h._time_limit("loop_guard", 0.05):
                while h.time.monotonic() - started < 5:
                    pass
        except h.BudgetExceeded:
            outcome.append("budget")
    started = h.time.monotonic()
    t = h.threading.Thread(target=worker)
    t.start()
    t.join(timeout=3)
    assert outcome == ["budget"] and h.time.monotonic() - started < 2


def test_an_abandoned_generation_thread_never_closes_a_later_window():
    release, abandoned = h.threading.Event(), []

    def hang(rng):
        abandoned.append(h.threading.current_thread())
        release.wait(5)
        return [1]

    with pytest.raises(h.BudgetExceeded):
        h.run_seeded("loop_guard", hang, lambda c: False, count=1, max_seconds=0.05)
    before = h._elapsed["loop_guard"]

    def next_call(rng):
        release.set()
        abandoned[0].join(5)  # it unwinds while this call's window is open
        h.time.sleep(0.2)
        return [1]

    h.run_seeded("loop_guard", next_call, lambda c: False, count=1)
    assert h._elapsed["loop_guard"] - before >= 0.2


def test_cumulative_breach_reported_exactly_once_across_run_seeded_paths(monkeypatch):
    # F-47: first breach raises; later calls do not re-raise it.
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=300, max_seconds=0.3))
    def slow(rng):
        h.time.sleep(0.2)
        return [1, 2, 3]
    h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.25)
    with pytest.raises(h.BudgetExceeded, match="cumulative seeded time"):
        h.run_seeded("loop_guard", slow, lambda c: False, count=3, max_seconds=0.25)
    with pytest.raises(h.BudgetExceeded, match="cumulative seeded time"):
        h.run_seeded("loop_guard", lambda rng: [1, 2, 3], lambda c: False, count=3)
    h.check_windows()  # teardown itself stays exactly-once


def test_sealed_resolved_base_seed_rejects_mutated_cache(monkeypatch):
    # F-48: direct cache mutation while sealed raises instead of silent pin.
    monkeypatch.delenv(h.SEED_ENV, raising=False)
    h._reset_seed_cache()
    h._seal_pins()
    try:
        pinned = h.resolved_base_seed()
        h._cached_base_seed = pinned + 1
        with pytest.raises(h.SeedError, match="diverges from the sealed pinned seed"):
            h.resolved_base_seed()
    finally:
        with h._pin_suspended():
            h._reset_seed_cache()


def test_overlapping_suites_not_double_charged_since_test_start():
    # F-72: each overlapping suite keeps its own segment since its open;
    # folding one must not erase (or steal) the other's elapsed.
    h.note_test_start()
    h._test_start_at -= 20
    h.seeded_rng("loop_guard")
    h.seeded_rng("retry_limiter")
    h.check_windows()
    assert 20 <= h._elapsed["loop_guard"] < 21
    assert 20 <= h._elapsed["retry_limiter"] < 21


def test_untrusted_caller_cannot_suspend_or_reseal(tmp_path):
    # F-70/F-71: a non-trusted module must not suspend pins or re-seal
    # mutated budgets/env as the new pinned values.
    import importlib.util

    mod_path = tmp_path / "untrusted_caller.py"
    mod_path.write_text(
        "import seeded_harness as h\n\n"
        "def suspend():\n"
        "    with h._pin_suspended():\n"
        "        pass\n\n"
        "def reseal():\n"
        "    h._seal_pins()\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("untrusted_caller", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(h.SeededHarnessError, match="restricted to conftest/harness trusted paths"):
        mod.suspend()
    with pytest.raises(h.SeededHarnessError, match="restricted to conftest/harness trusted paths"):
        mod.reseal()


def test_replay_enforces_budgets(monkeypatch):
    # F-50: public replay checks case budget for pinned suites.
    monkeypatch.setitem(h.SUITE_BUDGETS, "loop_guard", h.Budget(max_cases=5, max_seconds=30.0))
    seed = h.seed_for("loop_guard")
    with pytest.raises(h.BudgetExceeded, match="exceeds the pinned CI budget of 5"):
        h.replay(seed, lambda rng: [1] * 10, suite="loop_guard")
