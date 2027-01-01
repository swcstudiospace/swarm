"""U38 seeded-generation harness: one seed source, bounded budgets, shrinker, exact replay.

Single seed source, in precedence order: the `--swarm-test-seed` pytest flag
(wired in tests/conftest.py into the env var), then the `SWARM_TEST_SEED`
environment variable, then the fixed `DEFAULT_SEED`. `SWARM_TEST_SEED=random`
draws one seed per process (printed in the pytest header) for local fuzz
exploration; replay it by setting `SWARM_TEST_SEED=<drawn value>`.

Per-suite seeds derive from the base seed with SHA-256, so a suite's case
sequence is platform- and Python-version-stable. Budgets are pinned in
`SUITE_BUDGETS` from the surveyed sizes of the migrated suites; exceeding a
case or time budget raises the typed `BudgetExceeded`. `run_seeded` raises
`SeededFailure` on a predicate failure, carrying the derived seed and the
shrunk minimal reproducer; `replay(seed, generate)` reproduces the identical
case sequence from that seed.

Deliberate exclusions (see .planning/phases/FSM-CORE/U38/PLAN.md): golden
parity fixtures and the shared redact vectors keep their fixture seeds —
those seeds are cross-language contract data, not local fuzz choices.
"""

from __future__ import annotations

import hashlib
import os
import random
import secrets
import signal
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, TypeVar

__all__ = [
    "DEFAULT_SEED",
    "SEED_ENV",
    "SUITE_BUDGETS",
    "Budget",
    "BudgetExceeded",
    "SeedError",
    "SeededFailure",
    "SeededHarnessError",
    "check_windows",
    "is_ci_pinned",
    "note_test_start",
    "replay",
    "reset_seed_cache",
    "reset_windows",
    "resolved_base_seed",
    "run_seeded",
    "seed_for",
    "seeded_rng",
    "shrink",
]

SEED_ENV = "SWARM_TEST_SEED"
DEFAULT_SEED = 20261222

T = TypeVar("T")


class SeededHarnessError(Exception):
    """Base for harness failures."""


class SeedError(SeededHarnessError, ValueError):
    """The configured seed is not a usable integer (or 'random')."""


class BudgetExceeded(SeededHarnessError):
    """A case, time, or shrink-evaluation budget was exceeded."""


class SeededFailure(SeededHarnessError):
    """A seeded case failed its predicate; carries seed + minimal reproducer."""

    def __init__(self, suite: str, seed: int, base_seed: int | None, minimal: list, cases: int):
        self.suite = suite
        self.seed = seed
        self.base_seed = base_seed
        self.minimal = minimal
        # Only claim the env base reproduces this seed when it actually
        # derives it; an explicit caller seed generally has no such base.
        env_reproduces = base_seed is not None and _derive_seed(suite, base_seed) == seed
        if env_reproduces:
            self.replay_line = (
                f"REPLAY {SEED_ENV}={base_seed} suite={suite} seed={seed} cases={cases} minimal={minimal!r}"
            )
            super().__init__(
                f"seeded failure in {suite}: seed={seed} minimal={minimal!r} "
                f"(replay: {SEED_ENV}={base_seed} reproduces the sequence; "
                f"the suite seed {seed} reproduces it directly)"
            )
        else:
            self.replay_line = f"REPLAY seed={seed} suite={suite} cases={cases} minimal={minimal!r}"
            super().__init__(
                f"seeded failure in {suite}: seed={seed} minimal={minimal!r} "
                f"(replay: seed={seed} reproduces the sequence directly)"
            )


@dataclass(frozen=True)
class Budget:
    max_cases: int
    max_seconds: float


# Pinned from the surveyed sizes of the migrated suites (U38 PLAN): raising a
# suite's generated-case count requires raising its budget in the same diff.
# F-34: for seeded_rng suites max_cases bounds primitive draws (random() /
# getrandbits() calls) per returned RNG, counted by _CountingRandom; the
# migrated suites draw several primitives per logical case (loop_guard ~27
# calls/case, claims/orch many more), so their ceilings are draw ceilings
# above the logical case counts (300/2400/4000/60), derived as analytic
# per-case maxima with headroom for _randbelow rejection retries.
SUITE_BUDGETS: dict[str, Budget] = {
    "fsm_conformance": Budget(max_cases=30000, max_seconds=30.0),
    "graph_authority_mirror": Budget(max_cases=5000, max_seconds=30.0),
    "loop_guard": Budget(max_cases=30000, max_seconds=30.0),
    "retry_limiter": Budget(max_cases=600, max_seconds=30.0),
    "claims_engine": Budget(max_cases=40000, max_seconds=60.0),
    "orch_status_write_selector": Budget(max_cases=150000, max_seconds=60.0),
}

# Hard ceiling for an allow_unpinned ad-hoc suite: a caller-supplied
# max_seconds above this is capped, mirroring the pinned-budget cap.
_UNPINNED_MAX_SECONDS = 30.0
# F-39: all allow_unpinned suites share this one cumulative bucket, so
# rotating caller-chosen suite names cannot reset the total per call.
_UNPINNED_KEY = "__unpinned__"

_cached_base_seed: int | None = None
_drawn_random_seed: int | None = None
# Open seeded-work windows (suite -> monotonic start of the current segment)
# and the cumulative elapsed already attributed to each suite. check_windows()
# folds each open segment into _elapsed and closes it, so a suite spread over
# multiple tests accumulates its total instead of resetting per test, and the
# gap between tests (before the next seeded_rng call) is not attributed.
_windows: dict[str, float] = {}
_elapsed: dict[str, float] = {}
# Monotonic start of the current test (set by conftest pytest_runtest_setup),
# so work done before the first seeded_rng/run_seeded call in a test is still
# attributed to that suite's cumulative budget instead of escaping the window.
_test_start_at: float | None = None
_test_index: int = 0
_reported_breaches: dict[str, int] = {}
# F-28: once conftest pytest_configure seals the pins, the public reset
# entry points refuse to run and re-resolution is rechecked against the
# pinned base, so test code cannot cherry-pick a new base or erase
# cumulative elapsed mid-session after the header printed the pinned seed.
_pinned_base_seed: int | None = None
_sealed: bool = False
# F-55/F-65: configure-time snapshots. Once sealed, budgets and the env
# value are read from these, so in-place mutation of the live dict/env
# by test code cannot raise ceilings or re-derive suites.
_pinned_budgets: dict[str, Budget] | None = None
_pinned_env_raw: str | None = None
_pin_suspend_depth: int = 0

# CI markers that survive a step env overriding SWARM_TEST_SEED and unsetting
# CI: hosted runners set far more than CI/GITHUB_ACTIONS/GITHUB_RUN_ID/
# GITHUB_WORKFLOW/GITHUB_RUN_NUMBER (repository, sha, ref, job, runner OS/
# temp/tool-cache, ...), so a step that `env -u`s only the classic five
# markers still carries runner markers and the F-16 pin stays fail-closed
# for that step shape instead of silently resolving with ci_pinned=False.
_CI_PRESENT_MARKERS = (
    "GITHUB_RUN_ID", "GITHUB_WORKFLOW", "GITHUB_RUN_NUMBER", "GITHUB_ACTION",
    "GITHUB_ACTION_PATH", "GITHUB_ACTOR", "GITHUB_EVENT_NAME", "GITHUB_EVENT_PATH",
    "GITHUB_JOB", "GITHUB_REF", "GITHUB_REF_NAME", "GITHUB_REPOSITORY",
    "GITHUB_SHA", "GITHUB_WORKSPACE", "RUNNER_OS", "RUNNER_ARCH", "RUNNER_TEMP",
    "RUNNER_TOOL_CACHE", "RUNNER_WORKSPACE", "RUNNER_NAME",
)


def is_ci_pinned() -> bool:
    """True when this process runs under CI / a runner that pins the seed.

    Computed from the environment as found (callers snapshot it BEFORE copying
    a --swarm-test-seed flag into SWARM_TEST_SEED), and from more than the
    mutable CI variable alone: a step that replaces SWARM_TEST_SEED with a
    non-default value and unsets CI still carries the runner's GITHUB_* markers.
    """
    if os.environ.get("CI") in ("true", "1") or os.environ.get("GITHUB_ACTIONS") in ("true", "1"):
        return True
    return any(os.environ.get(name) for name in _CI_PRESENT_MARKERS)


def note_test_start() -> None:
    """Record the current test's start so pre-first-seeded-call work counts."""
    global _test_start_at, _test_index
    _test_start_at = time.monotonic()
    _test_index += 1


def _reset_seed_cache() -> None:
    """Internal cache clear (conftest configure, harness self-tests).

    F-37: sealed-aware like the public wrappers — once pytest_configure
    has sealed the pins this refuses too; trusted paths reconfigure
    inside _pin_suspended() (conftest pytest_configure/sessionfinish).
    """
    global _cached_base_seed
    if _sealed:
        raise SeededHarnessError(
            "seeded_harness._reset_seed_cache() is sealed after pytest_configure pinned the base seed; "
            "use the trusted _pin_suspended() path (conftest) to reconfigure"
        )
    _cached_base_seed = None


def reset_seed_cache() -> None:
    """Clear the cached resolution, preserving any drawn 'random' value.

    'random' is documented as drawn once per process: re-resolving after a
    reset must reuse the value already drawn (the one printed in the pytest
    header), not draw a new one. An explicit env value set after a reset
    still wins, since it is re-read from the environment.

    F-28: once pytest_configure has sealed the pins this public entry
    point refuses; the trusted configure/session paths use the private
    reset plus the recheck in resolved_base_seed() instead.
    """
    if _sealed:
        raise SeededHarnessError(
            "reset_seed_cache() is sealed after pytest_configure pinned the base seed; "
            "changing SWARM_TEST_SEED mid-session cannot re-derive the suites"
        )
    _reset_seed_cache()


def _reset_windows() -> None:
    """Internal window clear (conftest session finish, harness self-tests).

    F-37: sealed-aware like reset_windows(); the trusted sessionfinish
    path clears inside _pin_suspended().
    """
    global _test_start_at
    if _sealed:
        raise SeededHarnessError(
            "seeded_harness._reset_windows() is sealed after pytest_configure; "
            "use the trusted _pin_suspended() path (conftest sessionfinish) to clear"
        )
    _windows.clear()
    _elapsed.clear()
    _reported_breaches.clear()
    _test_start_at = None


def reset_windows() -> None:
    """Clear all window/elapsed accounting (session finish, test isolation).

    F-28: sealed mid-session (see reset_seed_cache); cumulative totals
    survive until pytest_sessionfinish's final check + internal reset.
    """
    if _sealed:
        raise SeededHarnessError(
            "reset_windows() is sealed after pytest_configure; cumulative seeded "
            "totals cannot be erased mid-session"
        )
    _reset_windows()


def _require_trusted_caller(what: str) -> None:
    """Refuse unless the first caller outside this module is trusted (F-70).

    Skips every frame defined in this module (including _pin_suspended's
    own), so the guard cannot be satisfied by the module itself, and the
    ``contextlib`` frames of a ``with`` statement; the immediate external
    caller must be conftest or the harness self-tests.
    """
    import inspect

    allowed = {"conftest", "seeded_harness", "test_seeded_harness"}
    frame = inspect.currentframe()
    try:
        while frame is not None and (
            Path(frame.f_code.co_filename).resolve() == Path(__file__).resolve()
            or frame.f_globals.get("__name__") == "contextlib"
        ):
            frame = frame.f_back
        stem = Path(frame.f_code.co_filename).stem if frame is not None else None
    finally:
        del frame
    if stem not in allowed:
        raise SeededHarnessError(f"{what} is restricted to conftest/harness trusted paths")


def _seal_pins() -> None:
    """Freeze the resolved base seed (conftest pytest_configure, post-check).

    F-71: trusted callers only, so test code cannot mutate the live
    budgets/env and re-snapshot them as the new pins. F-69: the cold-cache
    value is captured in a local and assigned after the suspension exits
    (the suspension's finally would otherwise restore the pre-suspend pin).
    """
    global _pinned_base_seed, _sealed, _pinned_budgets, _pinned_env_raw
    _require_trusted_caller("_seal_pins()")
    if _cached_base_seed is not None:
        resolved_value = _cached_base_seed
    else:
        with _pin_suspended():
            resolved_value = resolved_base_seed()
    _pinned_base_seed = resolved_value
    _pinned_budgets = dict(SUITE_BUDGETS)
    _pinned_env_raw = os.environ.get(SEED_ENV)
    _sealed = True


def _budgets() -> dict[str, Budget]:
    return _pinned_budgets if (_sealed and _pinned_budgets is not None) else SUITE_BUDGETS


@contextmanager
def _pin_suspended() -> Iterator[None]:
    """Temporarily unseal for trusted paths only (F-55).

    Only conftest, this module, and the harness self-tests may suspend;
    migrated suite tests importing this are refused, so test code cannot
    unseal, re-resolve a cherry-picked base, and restore the seal.
    """
    _require_trusted_caller("_pin_suspended()")
    global _pinned_base_seed, _sealed, _pin_suspend_depth
    saved = (_pinned_base_seed, _sealed)
    _pinned_base_seed, _sealed = None, False
    _pin_suspend_depth += 1
    try:
        yield
    finally:
        _pin_suspend_depth -= 1
        _pinned_base_seed, _sealed = saved


def resolved_base_seed() -> int:
    """The single base seed: env `SWARM_TEST_SEED`, else `DEFAULT_SEED`.

    `random` draws once per process and caches, so the drawn value printed in
    the pytest header is exactly the value that replay needs. Invalid values
    raise `SeedError` instead of silently falling back.
    """
    global _cached_base_seed, _drawn_random_seed
    # F-37: once sealed, the pinned base is authoritative — env mutation
    # and cache clears (refused above, attempted via direct assignment)
    # can never re-derive later suites away from the printed header seed.
    if _sealed and _pinned_base_seed is not None:
        if os.environ.get(SEED_ENV) != _pinned_env_raw:
            raise SeedError(
                f"{SEED_ENV} changed after sealing (pinned {_pinned_env_raw!r}); "
                f"mid-session re-resolution refused (pinned seed {_pinned_base_seed})"
            )
        if _cached_base_seed is not None and _cached_base_seed != _pinned_base_seed:
            raise SeedError(
                f"{SEED_ENV}={_cached_base_seed} diverges from the sealed pinned seed "
                f"{_pinned_base_seed} (F-28 mid-session re-resolution refused)"
            )
        return _pinned_base_seed
    if _cached_base_seed is not None:
        return _cached_base_seed
    raw = os.environ.get(SEED_ENV)
    if raw is None:
        _cached_base_seed = DEFAULT_SEED
    elif raw == "random":
        if _drawn_random_seed is None:
            _drawn_random_seed = secrets.randbits(31)
        _cached_base_seed = _drawn_random_seed
    else:
        try:
            value = int(raw, 10)
        except ValueError:
            raise SeedError(f"{SEED_ENV}={raw!r} is not an integer seed or 'random'") from None
        if not 0 <= value < 2**63:
            raise SeedError(f"{SEED_ENV}={value} is outside the accepted range [0, 2**63)")
        _cached_base_seed = value
    return _cached_base_seed


def _derive_seed(suite: str, base: int) -> int:
    """Pure derivation (internal; public seed_for enforces the single source)."""
    digest = hashlib.sha256(f"swarm-test-seed:{base}:{suite}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def seed_for(suite: str, base: int | None = None) -> int:
    """The derived seed for one suite under the resolved base seed (F-50).

    An explicit `base` diverging from the resolved single seed source is
    rejected, so `replay(seed_for(suite, base=<chosen>), ...)` cannot
    cherry-pick a benign base while the header prints the resolved one.
    """
    resolved = resolved_base_seed()
    if base is not None and base != resolved:
        raise SeedError(
            f"{suite}: explicit base={base} diverges from the single resolved seed source "
            f"(resolved {SEED_ENV}={resolved}); set the resolved base seed instead"
        )
    return _derive_seed(suite, resolved if base is None else base)


def _budget_for(suite: str) -> Budget:
    try:
        return _budgets()[suite]
    except KeyError:
        raise SeededHarnessError(f"no pinned budget for suite {suite!r}; refusing an unbounded budget") from None


def _check_explicit_seed(suite: str, derived: int, kind: str) -> None:
    """Reject an explicit base/seed diverging from the single seed source.

    Suite entry points (seeded_rng/run_seeded/replay) must not cherry-pick a
    benign explicit seed while the pytest header prints the resolved base:
    the derived seed has to equal seed_for(suite) under the resolved base.
    seed_for() likewise rejects a divergent explicit base (F-50).
    """
    expected = seed_for(suite)
    if derived != expected:
        raise SeedError(
            f"{suite}: explicit {kind}={derived} diverges from the single resolved seed source "
            f"(seed_for={expected} under {SEED_ENV}={resolved_base_seed()}); "
            "set the resolved base seed instead of passing a divergent explicit seed/base"
        )


def _open_window(suite: str) -> None:
    # Backfill to the current test's start so generation done before the
    # first seeded call in the test is attributed to this suite.
    if suite not in _windows:
        _windows[suite] = _test_start_at if _test_start_at is not None else time.monotonic()


def _fold_window(suite: str) -> float:
    global _test_start_at
    start = _windows.pop(suite, None)
    if start is not None:
        now = time.monotonic()
        _elapsed[suite] = _elapsed.get(suite, 0.0) + (now - start)
        # F-72: fold (do not erase) every other open suite's segment since
        # its own start into its accumulated elapsed, then restart it at
        # `now`. The folding suite no longer steals the whole interval
        # regardless of fold order; each suite keeps its own segment.
        # _test_start_at still advances so suites opened after this fold
        # are not backfilled over the folded interval (F-35).
        for other in list(_windows):
            segment = now - _windows[other]
            if segment > 0:
                _elapsed[other] = _elapsed.get(other, 0.0) + segment
            _windows[other] = now
        if _test_start_at is not None:
            _test_start_at = now
    return _elapsed.get(suite, 0.0)


def _check_cumulative(suite: str, ceiling: float, label: str | None = None) -> None:
    # F-59: run_seeded/replay re-raise on every call past the ceiling (no
    # silent unbounded overrun); check_windows teardown stays exactly-once.
    if _elapsed.get(suite, 0.0) > ceiling:
        _reported_breaches[suite] = _test_index
        raise BudgetExceeded(
            f"{label or suite}: cumulative seeded time {_elapsed[suite]:.1f}s exceeds the pinned {ceiling}s budget "
            f"(seeded_rng/run_seeded windows accumulate across calls and tests)"
        )


def _check_cases(suite: str, cases: int, budget: Budget) -> None:
    if cases > budget.max_cases:
        raise BudgetExceeded(
            f"{suite}: {cases} cases exceeds the pinned CI budget of {budget.max_cases} cases "
            f"(raise SUITE_BUDGETS in tests/seeded_harness.py deliberately, with review)"
        )


class _CountingRandom(random.Random):
    """random.Random counting primitive draws (F-34).

    Every random()/getrandbits() call — the two primitives all other
    Random methods funnel through — increments `draws`; exceeding the
    suite's pinned max_cases raises BudgetExceeded at the draw, whether
    or not the caller declared `cases`.
    """

    def __init__(self, seed: int, suite: str, limit: int):
        self._draw_suite = suite
        self._draw_limit = limit
        self.draws = 0
        self._draws_exhausted = False
        self._initializing = True
        try:
            super().__init__(seed)
        finally:
            self._initializing = False

    def seed(self, *args, **kwargs):  # F-57: reseeding would bypass counting
        if getattr(self, "_initializing", False):
            return super().seed(*args, **kwargs)
        raise SeedError("seeded_rng result cannot be reseeded; derive a new suite seed via seed_for()")

    def setstate(self, state):  # F-57
        raise SeedError("seeded_rng result state cannot be restored; use seed_for()/replay()")

    def _count_draw(self) -> None:
        self.draws += 1
        if self._draws_exhausted or self.draws > self._draw_limit:
            self._draws_exhausted = True  # latched: swallowing one breach never resumes draws
            raise BudgetExceeded(
                f"{self._draw_suite}: {self.draws} seeded draws exceeds the pinned "
                f"{self._draw_limit}-draw budget (seeded_rng draws are counted, F-34)"
            )

    def random(self) -> float:
        self._count_draw()
        return super().random()

    def getrandbits(self, k: int) -> int:
        self._count_draw()
        return super().getrandbits(k)


def seeded_rng(suite: str, cases: int | None = None, *, base: int | None = None) -> random.Random:
    """A fresh counting `random.Random` for `suite`'s derived seed.

    Every call returns an identical sequence (the determinism pattern the
    migrated suites already rely on). When `cases` is given it is checked
    against the pinned case budget; actual draws are always counted by
    _CountingRandom against the same budget (omitting `cases` no longer
    skips enforcement). The first call in a test records the time window
    that `check_windows` (pytest teardown) bounds.
    """
    budget = _budget_for(suite)
    if cases is not None:
        _check_cases(suite, cases, budget)
    derived = seed_for(suite, base=base)
    if base is not None:
        _check_explicit_seed(suite, derived, "base")
    _open_window(suite)
    return _CountingRandom(derived, suite, budget.max_cases)


def check_windows(*, final: bool = False) -> None:
    """Fold open windows into per-suite cumulative elapsed and close them.

    Raises `BudgetExceeded` if a suite's cumulative elapsed exceeds its pinned
    budget. Cumulative (not per-test) so a suite spread over multiple tests
    cannot reset its budget at each teardown; segments opened by `seeded_rng`
    or `run_seeded` are backfilled to the current test's start, so work done
    before the first seeded call in a test is attributed too.

    F-38: a breach is reported exactly once per suite (per session, until
    reset). The retained total is kept for diagnostics but never
    re-reported — not by later tests' teardowns (which would turn
    unrelated passing tests into teardown errors masking the original
    breach) and not by `final=True` at sessionfinish after teardown
    already failed the responsible test. A not-yet-reported breach
    (e.g. a segment opened outside a test) is still reported here/final.
    """
    global _test_start_at
    folded = set(_windows)
    for suite in folded:
        _fold_window(suite)
    _test_start_at = None
    ceilings = {name: budget.max_seconds for name, budget in _budgets().items()}
    ceilings[_UNPINNED_KEY] = _UNPINNED_MAX_SECONDS
    over_suites = [
        suite
        for suite, total in _elapsed.items()
        if suite in ceilings and total > ceilings[suite] and suite not in _reported_breaches
    ]
    if over_suites:
        for suite in over_suites:
            _reported_breaches[suite] = _test_index
        over = [
            f"{suite}: {_elapsed[suite]:.1f}s exceeds the pinned {ceilings[suite]}s budget"
            for suite in over_suites
        ]
        raise BudgetExceeded("; ".join(over))


def _inject_async_exc(ident: int, exc: BaseException) -> None:
    """Queue `exc` in thread `ident` (watchdog backstop, F-27)."""
    try:
        import ctypes

        # PyThreadState_SetAsyncExc takes the exception CLASS: passing
        # an instance is delivered as SystemError on CPython 3.12
        # ("exception ... is not a BaseException subclass").
        _arg = type(exc) if isinstance(exc, BaseException) else exc
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(ident), ctypes.py_object(_arg)
        )
        if res > 1:  # more than one thread state matched: undo
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), None)
    except Exception:
        pass


#: How long past the deadline the watchdog of `_time_limit` waits for the itimer before it delivers the breach itself.
_REDELIVER_GRACE_S = 0.1


@contextmanager
def _time_limit(suite: str, seconds: float) -> Iterator[None]:
    """Interrupt the wrapped block at `seconds`, in any thread (F-27).

    Main thread: SIGALRM (clean interrupt, outer timer restored). Every
    thread gets a watchdog: at the deadline it records the breach, and
    if the block is still running (signal unavailable in this thread, the
    block replaced/cleared our SIGALRM handler, or it swallowed the
    BudgetExceeded and kept going) it re-delivers SIGALRM / injects the
    exception into the wrapped thread until the block exits. A block that
    swallows the exception and returns is still rejected after `yield`
    via the fired/timed-out flags and the elapsed check, so generation
    is bounded in threaded runs too, not only checked after it returns.
    """
    if seconds <= 0:
        raise BudgetExceeded(f"{suite}: generation/check exceeded the {seconds}s time budget")
    start = time.monotonic()
    deadline = start + seconds
    can_signal = (
        threading.current_thread() is threading.main_thread()
        and hasattr(signal, "setitimer")
        and hasattr(signal, "SIGALRM")
    )
    fired: list[bool] = []
    timed_out: list[bool] = []
    done = threading.Event()
    target_ident = threading.get_ident()
    closing = False

    def _handler(signum, frame):
        if closing:
            return  # a late alarm must not abort the restore below
        fired.append(True)
        raise BudgetExceeded(f"{suite}: generation/check exceeded the {seconds}s time budget")

    old_handler = None
    old_timer = (0.0, 0.0)
    old_captured_at = start
    if can_signal:
        old_handler = signal.signal(signal.SIGALRM, _handler)
        old_timer = signal.getitimer(signal.ITIMER_REAL)
        # Anchor the pre-existing timer's remaining time to when it was read,
        # not to `start` (when this limit was entered): the two differ by the
        # handler-setup gap, and anchoring to `start` shifts the restored
        # outer deadline by that gap.
        old_captured_at = time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, seconds)

    def _watchdog() -> None:
        # F-45: wait until the deadline (not a busy-spin on wait(0)).
        remaining = deadline - time.monotonic()
        if can_signal:
            # The itimer is armed after `start`, so it fires after `deadline`: re-delivering at the deadline raises
            # twice, and the second raise lands in the unwind and skips the handler restore.
            remaining += _REDELIVER_GRACE_S
        if remaining > 0 and done.wait(remaining):
            return
        if done.is_set():
            return
        timed_out.append(True)
        while not done.is_set():
            if can_signal:
                try:
                    handler_intact = signal.getsignal(signal.SIGALRM) is _handler
                except Exception:
                    handler_intact = False
                if handler_intact:
                    try:
                        signal.pthread_kill(target_ident, signal.SIGALRM)
                    except Exception:
                        pass
                    if done.wait(0.02):
                        return
                    if fired and done.is_set():
                        return
                    # Handler fired but was swallowed, or delivery lost:
                    # escalate to async injection below.
                _inject_async_exc(
                    target_ident,
                    BudgetExceeded(f"{suite}: generation/check exceeded the {seconds}s time budget"),
                )
            else:
                _inject_async_exc(
                    target_ident,
                    BudgetExceeded(f"{suite}: generation/check exceeded the {seconds}s time budget"),
                )
            if done.wait(0.02):
                return

    watchdog = threading.Thread(target=_watchdog, daemon=True, name=f"seeded-time-limit-{suite}")
    watchdog.start()
    try:
        yield
    finally:
        closing = True
        done.set()
        watchdog.join(timeout=1.0)
        if can_signal:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
            if old_timer[0] > 0:
                remaining = old_timer[0] - (time.monotonic() - old_captured_at)
                signal.setitimer(signal.ITIMER_REAL, max(remaining, 1e-6), old_timer[1])
    if fired or timed_out or time.monotonic() - start > seconds:
        raise BudgetExceeded(f"{suite}: generation/check exceeded the {seconds}s time budget")


def _replay_pure(seed: int, generate: Callable[[random.Random], list[T]]) -> list[T]:
    return generate(random.Random(seed))


def replay(seed: int, generate: Callable[[random.Random], list[T]], *, suite: str, count: int | None = None) -> list[T]:
    """Regenerate `seed`'s sequence under `suite`'s budget (F-50).

    Enforces the single seed source, case budget (pinned suites), a
    per-call time limit and cumulative window accounting, so a
    hand-rolled replay loop cannot bypass run_seeded's enforcement.
    Unpinned suites use the shared unpinned bucket/ceiling.
    """
    _check_explicit_seed(suite, seed, "seed")
    budget = _budgets().get(suite)
    ceiling = budget.max_seconds if budget is not None else _UNPINNED_MAX_SECONDS
    key = suite if budget is not None else _UNPINNED_KEY
    label = suite if budget is not None else f"unpinned bucket (suite {suite})"
    if count is not None and budget is not None:
        _check_cases(suite, count, budget)
    _open_window(key)
    try:
        with _fold_window_on_failure(key, ceiling, label):
            cases = _run_bounded(suite, ceiling, lambda: _replay_pure(seed, generate))
            if budget is not None:
                _check_cases(suite, len(cases), budget)
            if count is not None and len(cases) != count:
                raise BudgetExceeded(f"{suite}: generate() returned {len(cases)} cases, expected count={count}")
    except BaseException:
        _fold_window(key)
        raise
    _fold_window(key)
    _check_cumulative(key, ceiling, label)
    return cases


def shrink(cases: list[T], fails: Callable[[list[T]], bool], *, max_evals: int = 10_000, max_seconds: float | None = None) -> list[T]:
    """Deterministically minimize a failing case list to a 1-minimal reproducer.

    ddmin-lite: chunk removal at doubling granularity, then single-element
    removal until no element can be dropped. The result still satisfies
    `fails`; shrinking a non-failing list is a `SeededHarnessError`.
    """
    evals = 0
    shrink_start = time.monotonic()

    def check(candidate: list[T]) -> bool:
        nonlocal evals
        evals += 1
        if evals > max_evals:
            raise BudgetExceeded(f"shrink exceeded its budget of {max_evals} predicate evaluations")
        if max_seconds is not None and time.monotonic() - shrink_start > max_seconds:
            raise BudgetExceeded(f"shrink exceeded its time budget of {max_seconds}s")
        return fails(candidate)

    result = list(cases)
    if not check(result):
        raise SeededHarnessError("shrink called on a non-failing case list")
    granularity = 2
    while len(result) >= 2:
        chunk = -(-len(result) // granularity)  # ceil
        reduced = False
        i = 0
        while i < len(result):
            candidate = result[:i] + result[i + chunk:]
            if candidate and check(candidate):
                result = candidate
                reduced = True
            else:
                i += chunk
        if not reduced:
            if granularity >= len(result):
                break
            granularity = min(len(result), granularity * 2)
    changed = True
    while changed:
        changed = False
        for i in range(len(result)):
            candidate = result[:i] + result[i + 1:]
            if candidate and check(candidate):
                result = candidate
                changed = True
                break
    return result


def _run_bounded(suite: str, limit: float, work: Callable[[], T]) -> T:
    """Run `work` bounded by `limit` in any thread (F-36, F-73).

    Async injection alone cannot interrupt a C-level hang or a swallowed
    exception before the block returns, and _time_limit is not called on
    this path, so work always runs in a daemon thread joined with the
    limit: on timeout the caller raises BudgetExceeded at the deadline
    (after one async-injection attempt to stop a Python-level hang) and
    abandons the thread instead of blocking past the budget.
    """
    # F-58: always offload + join(limit) so adversarial code that clears
    # SIGALRM or swallows BudgetExceeded in a loop cannot hold the caller
    # past the deadline; the daemon thread is abandoned on timeout.
    box: dict[str, object] = {}

    def _target() -> None:
        try:
            box["result"] = work()
        except BaseException as exc:  # propagated to the caller thread below
            box["exc"] = exc

    thread = threading.Thread(target=_target, daemon=True, name=f"seeded-run-{suite}")
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        if thread.ident is not None:
            _inject_async_exc(
                thread.ident,
                BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget"),
            )
        thread.join(0.1)
        raise BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget")
    if "exc" in box:
        raise box["exc"]  # type: ignore[misc]
    return box.get("result")  # type: ignore[return-value]


@contextmanager
def _fold_window_on_failure(suite: str, ceiling: float, label: str | None = None) -> Iterator[None]:
    """F-29: fold the window on every failure exit, not only success.

    SeededFailure/BudgetExceeded from generate/predicate/shrink must not
    leave the window open for a teardown hook that direct library use
    may not have: folding here closes the segment (no inter-call gap
    attribution by the next call's setdefault) and checks the cumulative
    total immediately, chaining a BudgetExceeded over it.
    """
    try:
        yield
    except BaseException as exc:
        _fold_window(suite)
        if _elapsed.get(suite, 0.0) > ceiling:
            _reported_breaches.setdefault(suite, _test_index)
            raise BudgetExceeded(
                f"{label or suite}: cumulative seeded time {_elapsed[suite]:.1f}s exceeds the pinned {ceiling}s budget "
                f"(seeded_rng/run_seeded windows accumulate across calls and tests)"
            ) from exc
        raise


def run_seeded(
    suite: str,
    generate: Callable[[random.Random], list[T]],
    predicate: Callable[[T], bool],
    *,
    count: int,
    seed: int | None = None,
    max_seconds: float | None = None,
    allow_unpinned: bool = False,
) -> list[T]:
    """Generate `count` cases for `suite` and check `predicate` on each.

    `predicate(case)` returning True marks a failure. On the first failure
    the whole sequence is shrunk (failure = any case failing) and
    `SeededFailure` is raised with the derived seed and minimal reproducer.
    Case-count and time budgets are enforced loudly as `BudgetExceeded`.
    """
    budget = _budgets().get(suite)
    if budget is not None:
        _check_cases(suite, count, budget)
        limit = budget.max_seconds if max_seconds is None else min(max_seconds, budget.max_seconds)
    elif allow_unpinned:
        # Explicit ad-hoc allowance (e.g. a planted negative control): the
        # caller's count and time limit are the bound; migrated suites must
        # pin a budget instead of relying on this fallback.
        limit = _UNPINNED_MAX_SECONDS if max_seconds is None else min(max_seconds, _UNPINNED_MAX_SECONDS)
    else:
        raise SeededHarnessError(
            f"no pinned budget for suite {suite!r}; refusing an unbounded budget "
            f"(pin SUITE_BUDGETS or pass allow_unpinned=True explicitly)"
        )
    derived = seed_for(suite) if seed is None else seed
    if seed is not None:
        _check_explicit_seed(suite, derived, "seed")
    ceiling = budget.max_seconds if budget is not None else _UNPINNED_MAX_SECONDS
    # F-39: unpinned suites accumulate into the shared bucket key, so
    # rotating suite names cannot reset the cumulative total per call.
    key = suite if budget is not None else _UNPINNED_KEY
    label = suite if budget is not None else f"unpinned bucket (suite {suite})"
    _open_window(key)
    start = time.monotonic()

    def _work() -> list[T]:
        # Bound generation itself (not just the predicate loop): _run_bounded
        # interrupts/abandons a generate() past the limit in any thread (F-36).
        cases = _replay_pure(derived, generate)
        if len(cases) != count:
            raise BudgetExceeded(
                f"{suite}: generate() returned {len(cases)} cases, expected the declared "
                f"count={count} (the actual generated list is checked against the case budget)"
            )
        if budget is not None:
            _check_cases(suite, len(cases), budget)
        if time.monotonic() - start > limit:
            raise BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget")
        for case in cases:
            if time.monotonic() - start > limit:
                raise BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget")
            if predicate(case):
                remaining = limit - (time.monotonic() - start)
                if remaining <= 0:
                    raise BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget")
                minimal = shrink(cases, lambda seq: any(predicate(c) for c in seq), max_seconds=remaining)
                resolved = resolved_base_seed()
                failure_base = resolved if _derive_seed(suite, resolved) == derived else None
                raise SeededFailure(suite, derived, failure_base, minimal, len(cases))
        return cases

    # Window state is touched on this thread only: a thread abandoned at the deadline unwinds during a later call and
    # must not close that call's window.
    with _fold_window_on_failure(key, ceiling, label):
        cases = _run_bounded(suite, limit, _work)
    # Success path: fold this call into the cumulative total and enforce it,
    # so many under-limit calls cannot accumulate past the pinned budget.
    # Failure paths fold via _fold_window_on_failure above (F-29).
    _fold_window(key)
    _check_cumulative(key, ceiling, label)
    return cases
