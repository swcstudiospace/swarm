"""SP-2 pstack profile: cache hit + cheaper, lesson recall, generation bump.

Loads ``swarm/profiles/pstack.py`` via ``importlib.util.spec_from_file_location``
to avoid package-race with lanes creating ``swarm/profiles/__init__.py``.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "sp2_pstack", ROOT / "swarm" / "profiles" / "pstack.py"
)
pstack = importlib.util.module_from_spec(spec)
sys.modules["sp2_pstack"] = pstack
spec.loader.exec_module(pstack)


def _slow_runner(calls):
    def run(lane, diff_hash):
        calls.append(lane)
        time.sleep(0.05)  # each gate lane costs; cache hit must skip all
        return True

    return run


def test_vocab_mapping():
    assert pstack.state_for_vocab("verify") == pstack.BUNDLE_VERIFIED
    assert pstack.state_for_vocab("deslop") == pstack.LESSON_WRITTEN
    assert pstack.state_for_vocab("prove-it-works") == pstack.BUNDLE_VERIFIED
    assert pstack.state_for_vocab("review passes") == pstack.BUNDLE_VERIFIED
    assert pstack.states_for_vocab("verify")[-1] == pstack.BUNDLE_VERIFIED
    assert pstack.states_for_vocab("deslop") == (pstack.LESSON_WRITTEN,)
    with pytest.raises(ValueError):
        pstack.state_for_vocab("bogus-vocab")


def test_hash_and_key_invalidation():
    assert pstack.hash_diff("a") == pstack.hash_diff(b"a")
    assert pstack.hash_diff({"b": 1, "a": 2}) == pstack.hash_diff({"a": 2, "b": 1})
    assert pstack.hash_diff("a") != pstack.hash_diff("b")
    k1 = pstack.cache_key(pstack.hash_diff("x"), 1)
    k2 = pstack.cache_key(pstack.hash_diff("x"), 2)
    assert k1 != k2 and k1.startswith(pstack.hash_diff("x"))
    with pytest.raises(ValueError):
        pstack.cache_key("h", 0)


def test_two_bundles_second_is_cheaper_cache_hit():
    cache = pstack.VerdictCache()
    lessons = pstack.LocalLessonStore()
    calls: list[str] = []
    runner = _slow_runner(calls)
    diff = "diff --git a/a.py b/a.py\n+print(1)\n"

    run1 = pstack.run_bundle(diff, generation=1, runner=runner, cache=cache, lessons=lessons)
    n_calls_after_run1 = len(calls)
    run2 = pstack.run_bundle(diff, generation=1, runner=runner, cache=cache, lessons=lessons)

    assert run1.cache_hit is False
    assert run1.status == "verified"
    assert run1.states[0] == pstack.DIFF_HASHED
    assert pstack.BUNDLE_VERIFIED in run1.states
    assert pstack.LESSON_WRITTEN in run1.states
    assert n_calls_after_run1 == len(pstack.DEFAULT_LANES) > 0

    assert run2.cache_hit is True
    assert run2.status == "cached"
    assert run2.verdict == run1.verdict
    assert pstack.BUNDLE_CACHED_HIT in run2.states
    assert pstack.BUNDLE_RUNNING not in run2.states
    assert run2.lanes_run == ()
    # Runner never invoked for run 2.
    assert len(calls) == n_calls_after_run1
    # Measurably cheaper: generous >30% margin (cache hit skips all sleeps).
    assert run2.duration_s < 0.7 * run1.duration_s, (run1.duration_s, run2.duration_s)
    assert cache.hits >= 1


def test_lesson_from_run1_in_run2_recall_pack():
    cache = pstack.VerdictCache()
    lessons = pstack.LocalLessonStore()
    diff = "same diff for recall"
    run1 = pstack.run_bundle(diff, runner=lambda lane, h: True, cache=cache, lessons=lessons)
    run2 = pstack.run_bundle(diff, runner=lambda lane, h: True, cache=cache, lessons=lessons)

    assert run1.lesson is not None
    assert pstack.LESSON_WRITTEN in run1.states
    assert run1.recall_pack == ()
    assert pstack.LESSON_RECALLED in run2.states
    assert len(run2.recall_pack) == 1
    recalled = run2.recall_pack[0]
    assert recalled["subject"] == run1.lesson["subject"]
    assert recalled["text"] == run1.lesson["text"]
    assert run1.lesson["subject"] in recalled["text"] or recalled["subject"]


def test_generation_bump_invalidates():
    cache = pstack.VerdictCache()
    lessons = pstack.LocalLessonStore()
    calls: list[str] = []

    def runner(lane, h):
        calls.append(lane)
        return True

    diff = "gen diff"
    run1 = pstack.run_bundle(diff, generation=1, runner=runner, cache=cache, lessons=lessons)
    run2 = pstack.run_bundle(diff, generation=1, runner=runner, cache=cache, lessons=lessons)
    run3 = pstack.run_bundle(diff, generation=2, runner=runner, cache=cache, lessons=lessons)

    assert run1.cache_hit is False and run2.cache_hit is True
    assert run3.cache_hit is False
    assert run3.key != run1.key
    assert pstack.BUNDLE_CACHED_HIT not in run3.states
    assert pstack.BUNDLE_RUNNING in run3.states
    assert len(calls) == 2 * len(pstack.DEFAULT_LANES)


def test_different_diff_misses_and_failure_not_cached():
    cache = pstack.VerdictCache()
    lessons = pstack.LocalLessonStore()
    r1 = pstack.run_bundle("diff A", runner=lambda lane, h: True, cache=cache, lessons=lessons)
    r2 = pstack.run_bundle("diff B", runner=lambda lane, h: True, cache=cache, lessons=lessons)
    assert r1.cache_hit is False and r2.cache_hit is False
    assert r1.diff_hash != r2.diff_hash

    fail_cache = pstack.VerdictCache()
    fail_lessons = pstack.LocalLessonStore()
    f1 = pstack.run_bundle("diff F", runner=lambda lane, h: False, cache=fail_cache, lessons=fail_lessons)
    f2 = pstack.run_bundle("diff F", runner=lambda lane, h: False, cache=fail_cache, lessons=fail_lessons)
    assert f1.status == "failed" and pstack.BUNDLE_FAILED in f1.states
    assert f2.cache_hit is False  # failures never cached
    assert fail_cache.hits == 0


def test_cache_backend_consults_store_capabilities():
    state, backend = pstack.cache_backend()
    assert isinstance(state, str) and state
    assert backend in ("fabric-cache", "local-fallback")
    # In env-clean runs the fabric cache is not up, so fallback is honest.
    if state != "up":
        assert backend == "local-fallback"
    cache = pstack.VerdictCache()
    cache.put("k", "v")
    assert cache.get("k") == "v"
    assert cache.backend == backend
