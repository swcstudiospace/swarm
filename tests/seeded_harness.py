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
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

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
    "replay",
    "reset_seed_cache",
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

    def __init__(self, suite: str, seed: int, base_seed: int, minimal: list, cases: int):
        self.suite = suite
        self.seed = seed
        self.base_seed = base_seed
        self.minimal = minimal
        self.replay_line = (
            f"REPLAY {SEED_ENV}={base_seed} suite={suite} seed={seed} cases={cases} minimal={minimal!r}"
        )
        super().__init__(
            f"seeded failure in {suite}: seed={seed} minimal={minimal!r} "
            f"(replay: {SEED_ENV}={base_seed} reproduces the sequence; "
            f"the suite seed {seed} reproduces it directly)"
        )


@dataclass(frozen=True)
class Budget:
    max_cases: int
    max_seconds: float


# Pinned from the surveyed sizes of the migrated suites (U38 PLAN): raising a
# suite's generated-case count requires raising its budget in the same diff.
SUITE_BUDGETS: dict[str, Budget] = {
    "fsm_conformance": Budget(max_cases=7300, max_seconds=30.0),
    "graph_authority_mirror": Budget(max_cases=60, max_seconds=30.0),
    "loop_guard": Budget(max_cases=300, max_seconds=30.0),
    "retry_limiter": Budget(max_cases=550, max_seconds=30.0),
    "claims_engine": Budget(max_cases=2400, max_seconds=60.0),
    "orch_status_write_selector": Budget(max_cases=4000, max_seconds=60.0),
}

_cached_base_seed: int | None = None
_windows: dict[str, float] = {}


def reset_seed_cache() -> None:
    global _cached_base_seed
    _cached_base_seed = None


def resolved_base_seed() -> int:
    """The single base seed: env `SWARM_TEST_SEED`, else `DEFAULT_SEED`.

    `random` draws once per process and caches, so the drawn value printed in
    the pytest header is exactly the value that replay needs. Invalid values
    raise `SeedError` instead of silently falling back.
    """
    global _cached_base_seed
    if _cached_base_seed is not None:
        return _cached_base_seed
    raw = os.environ.get(SEED_ENV)
    if raw is None:
        _cached_base_seed = DEFAULT_SEED
    elif raw == "random":
        _cached_base_seed = secrets.randbits(31)
    else:
        try:
            value = int(raw, 10)
        except ValueError:
            raise SeedError(f"{SEED_ENV}={raw!r} is not an integer seed or 'random'") from None
        if not 0 <= value < 2**63:
            raise SeedError(f"{SEED_ENV}={value} is outside the accepted range [0, 2**63)")
        _cached_base_seed = value
    return _cached_base_seed


def seed_for(suite: str, base: int | None = None) -> int:
    """The derived seed for one suite under the resolved (or given) base seed."""
    base = resolved_base_seed() if base is None else base
    digest = hashlib.sha256(f"swarm-test-seed:{base}:{suite}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _budget_for(suite: str) -> Budget:
    try:
        return SUITE_BUDGETS[suite]
    except KeyError:
        raise SeededHarnessError(f"no pinned budget for suite {suite!r}; refusing an unbounded budget") from None


def _check_cases(suite: str, cases: int, budget: Budget) -> None:
    if cases > budget.max_cases:
        raise BudgetExceeded(
            f"{suite}: {cases} cases exceeds the pinned CI budget of {budget.max_cases} cases "
            f"(raise SUITE_BUDGETS in tests/seeded_harness.py deliberately, with review)"
        )


def seeded_rng(suite: str, cases: int | None = None, *, base: int | None = None) -> random.Random:
    """A fresh `random.Random` for `suite`'s derived seed.

    Every call returns an identical sequence (the determinism pattern the
    migrated suites already rely on). When `cases` is given it is checked
    against the pinned case budget; the first call in a test records the
    time window that `check_windows` (pytest teardown) bounds.
    """
    budget = _budget_for(suite)
    if cases is not None:
        _check_cases(suite, cases, budget)
    _windows.setdefault(suite, time.monotonic())
    return random.Random(seed_for(suite, base=base))


def check_windows() -> None:
    """Raise `BudgetExceeded` if any suite window exceeds its time budget; always clears."""
    now = time.monotonic()
    over = [
        f"{suite}: {now - start:.1f}s exceeds the pinned {SUITE_BUDGETS[suite].max_seconds}s budget"
        for suite, start in _windows.items()
        if now - start > SUITE_BUDGETS[suite].max_seconds
    ]
    _windows.clear()
    if over:
        raise BudgetExceeded("; ".join(over))


def replay(seed: int, generate: Callable[[random.Random], list[T]]) -> list[T]:
    """Regenerate the exact case sequence for `seed` (fresh RNG, same draws)."""
    return generate(random.Random(seed))


def shrink(cases: list[T], fails: Callable[[list[T]], bool], *, max_evals: int = 10_000) -> list[T]:
    """Deterministically minimize a failing case list to a 1-minimal reproducer.

    ddmin-lite: chunk removal at doubling granularity, then single-element
    removal until no element can be dropped. The result still satisfies
    `fails`; shrinking a non-failing list is a `SeededHarnessError`.
    """
    evals = 0

    def check(candidate: list[T]) -> bool:
        nonlocal evals
        evals += 1
        if evals > max_evals:
            raise BudgetExceeded(f"shrink exceeded its budget of {max_evals} predicate evaluations")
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


def run_seeded(
    suite: str,
    generate: Callable[[random.Random], list[T]],
    predicate: Callable[[T], bool],
    *,
    count: int,
    seed: int | None = None,
    max_seconds: float | None = None,
) -> list[T]:
    """Generate `count` cases for `suite` and check `predicate` on each.

    `predicate(case)` returning True marks a failure. On the first failure
    the whole sequence is shrunk (failure = any case failing) and
    `SeededFailure` is raised with the derived seed and minimal reproducer.
    Case-count and time budgets are enforced loudly as `BudgetExceeded`.
    """
    budget = SUITE_BUDGETS.get(suite)
    if budget is not None:
        _check_cases(suite, count, budget)
        limit = budget.max_seconds if max_seconds is None else max_seconds
    else:
        # Ad-hoc suite (e.g. a planted negative control): the explicit `count`
        # and time limit are the bound; migrated suites must pin a budget.
        limit = 30.0 if max_seconds is None else max_seconds
    derived = seed_for(suite) if seed is None else seed
    start = time.monotonic()
    cases = replay(derived, generate)
    for case in cases:
        if time.monotonic() - start > limit:
            raise BudgetExceeded(f"{suite}: generation/check exceeded the {limit}s time budget")
        if predicate(case):
            minimal = shrink(cases, lambda seq: any(predicate(c) for c in seq))
            raise SeededFailure(suite, derived, resolved_base_seed(), minimal, len(cases))
    return cases
