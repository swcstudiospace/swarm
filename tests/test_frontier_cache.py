"""X4 frontier_cache tests: generation-checked per-process view.

- A generation bump invalidates a cached entry mid-run (index wins).
- A cache-down map state skips the view: index truth with the mark.
- A forged stale entry never yields an unheld claim (index truth wins).
- Fail-open: absent/raising view answers take the index path with a mark.
- A cold view learns its generation only from index truth, then hits.
"""

from __future__ import annotations

import pytest

from swarm import frontier_cache, store_capabilities


@pytest.fixture(autouse=True)
def _isolated_state():
    frontier_cache.reset()
    store_capabilities.reset()
    try:
        yield
    finally:
        frontier_cache.reset()
        store_capabilities.reset()


def _index_fetch(truth, calls):
    def _fetch():
        calls.append(1)
        return dict(truth)

    return _fetch


def test_view_hit_serves_matching_generation_without_index():
    frontier_cache.note_generation("g1", 7)
    calls: list[int] = []
    record = frontier_cache.read(
        "g1",
        ["a", "b"],
        view_fetch=lambda: {"generation": 7, "fabric_ready": ["b", "a"]},
        index_fetch=_index_fetch({"fabric_ready": ["z"]}, calls),
    )
    assert record["source"] == "view"
    assert record["degraded"] is False
    assert record["status"] == "agree"
    assert record["fabric_ready"] == ["a", "b"]
    assert record["generation"] == 7
    assert record["cache_reason"] == "view-hit"
    assert calls == []


def test_generation_bump_invalidates_mid_run():
    frontier_cache.note_generation("g1", 7)
    view = {"generation": 7, "fabric_ready": ["a", "b"]}
    index_truth = {"generation": 8, "fabric_ready": ["a", "c"], "status": "x"}
    calls: list[int] = []
    first = frontier_cache.read(
        "g1",
        ["a", "b"],
        view_fetch=lambda: view,
        index_fetch=_index_fetch(index_truth, calls),
    )
    assert first["source"] == "view"

    # The index teaches generation 8 (e.g. a bump observed by a sibling
    # read); the still-cached generation-7 entry must now miss.
    frontier_cache.note_generation("g1", 8)
    second = frontier_cache.read(
        "g1",
        ["a", "b"],
        view_fetch=lambda: view,
        index_fetch=_index_fetch(index_truth, calls),
    )
    assert second["source"] == "index"
    assert second["degraded"] is True
    assert second["cache_reason"] == "generation-mismatch"
    assert second["fabric_ready"] == ["a", "c"]
    assert calls == [1]
    assert frontier_cache.CACHE_DEGRADED in second["degradations"]


def test_cache_down_runs_at_index_with_mark_and_skips_view():
    store_capabilities.report_outcome("cache", False, "unreachable")
    store_capabilities.report_outcome("cache", False, "unreachable")
    assert store_capabilities.get("cache") == "down"

    view_calls: list[int] = []

    def _view():
        view_calls.append(1)
        return {"generation": 1, "fabric_ready": ["stale"]}

    index_calls: list[int] = []
    record = frontier_cache.read(
        "g1",
        ["a"],
        view_fetch=_view,
        index_fetch=_index_fetch({"fabric_ready": ["a"]}, index_calls),
    )
    assert view_calls == []
    assert index_calls == [1]
    assert record["source"] == "index"
    assert record["degraded"] is True
    assert record["cache_reason"] == "cache-down"
    assert record["fabric_ready"] == ["a"]
    assert frontier_cache.CACHE_DEGRADED in record["degradations"]


def test_forged_stale_entry_never_yields_unheld_claim():
    # Index truth (generation 9) holds only "a"; the forged view entry
    # claims "forged-node" at a stale generation 3.
    frontier_cache.note_generation("g1", 9)
    calls: list[int] = []
    record = frontier_cache.read(
        "g1",
        ["a"],
        view_fetch=lambda: {"generation": 3, "fabric_ready": ["a", "forged-node"]},
        index_fetch=_index_fetch({"generation": 9, "fabric_ready": ["a"]}, calls),
    )
    assert record["source"] == "index"
    assert record["cache_reason"] == "generation-mismatch"
    assert "forged-node" not in record["fabric_ready"]
    assert record["fabric_ready"] == ["a"]
    assert record["generation"] == 9
    assert calls == [1]


def test_view_absent_and_outage_fall_back_to_index():
    calls: list[int] = []
    absent = frontier_cache.read(
        "g1",
        ["a"],
        view_fetch=lambda: None,
        index_fetch=_index_fetch({"fabric_ready": ["a"]}, calls),
    )
    assert absent["source"] == "index"
    assert absent["cache_reason"] == "view-absent"
    assert absent["degraded"] is True

    def _boom():
        raise RuntimeError("view exploded")

    outage = frontier_cache.read(
        "g1",
        ["a"],
        view_fetch=_boom,
        index_fetch=_index_fetch({"fabric_ready": ["a"]}, calls),
    )
    assert outage["source"] == "index"
    assert outage["cache_reason"] == "view-outage"
    assert outage["fabric_ready"] == ["a"]
    assert calls == [1, 1]


def test_cold_view_learns_generation_only_from_index_truth():
    # No known generation: even a well-formed view entry must miss, and
    # the index result teaches the generation for the next read.
    calls: list[int] = []
    view = {"generation": 5, "fabric_ready": ["a"]}
    first = frontier_cache.read(
        "g9",
        ["a"],
        view_fetch=lambda: view,
        index_fetch=_index_fetch({"generation": 5, "fabric_ready": ["a"]}, calls),
    )
    assert first["source"] == "index"
    assert first["cache_reason"] == "generation-unknown"
    assert frontier_cache.current_generation("g9") == 5

    second = frontier_cache.read(
        "g9",
        ["a"],
        view_fetch=lambda: view,
        index_fetch=_index_fetch({"generation": 5, "fabric_ready": ["a"]}, calls),
    )
    assert second["source"] == "view"
    assert second["status"] == "agree"
    assert calls == [1]
