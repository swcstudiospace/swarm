"""SP-6 store leverage: bench report shape + fused recall disagreement.

Both modules are loaded via ``importlib.util.spec_from_file_location``
(per the SP shared rules) to avoid package-race with lanes creating
``swarm/profiles/__init__.py``. Module-level loading registers the
module in ``sys.modules`` (required by dataclasses/future-annotations
when a module is loaded standalone).

No real stores exist in this env: the bench measures through fabric
surfaces + local fallbacks and labels every number's source; the tests
assert the report's honesty shape (sources present, >=3 levers with
before/after numbers + methodology) and that the fused recall ranking
differs from either signal alone on the golden set. Lean targets are
reported, never asserted as gates.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _load(name: str, path: Path):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def recall_blend():  # type: ignore[no-untyped-def]
    return _load("sp6_recall_blend", _REPO / "swarm" / "recall_blend.py")


@pytest.fixture(scope="module")
def store_bench():  # type: ignore[no-untyped-def]
    return _load("sp6_store_bench", _REPO / "swarm" / "store_bench.py")


# ---- bench report shape ------------------------------------------------------


def test_bench_report_has_three_levers_with_before_after(store_bench) -> None:  # type: ignore[no-untyped-def]
    report = store_bench.run_bench(_REPO, scale=200)
    assert report["lever_count"] >= 3
    assert report["with_before_after"] >= 3
    assert report["reported_only"] is True
    for lever in report["levers"]:
        assert lever["before"], lever["name"]
        assert lever["after"], lever["name"]
        assert lever["methodology"], lever["name"]
        assert lever["source"], lever["name"]
        assert lever["raw_counts"], lever["name"]
        assert lever["reported_only"] is True


def test_every_number_labels_its_source(store_bench) -> None:  # type: ignore[no-untyped-def]
    report = store_bench.run_bench(_REPO, scale=200)
    for lever in report["levers"]:
        source = lever["source"]
        assert any(
            token in source
            for token in ("simulated-local", "local-fallback", "degraded:")
        ), (lever["name"], source)


def test_greptime_batching_arithmetic(store_bench) -> None:  # type: ignore[no-untyped-def]
    lever = store_bench.bench_greptime_batching(1000, 50)
    assert lever["before"]["append_calls"] == 1000
    assert lever["after"]["flush_calls"] == 20
    assert lever["after"]["total_ms"] < lever["before"]["total_ms"]
    assert lever["after"]["wave_batch_p95_ms"] < lever["targets"]["wave_batch_p95_ms"]


def test_dragonfly_cache_hit_rate_and_no_stale_hits(store_bench) -> None:  # type: ignore[no-untyped-def]
    lever = store_bench.bench_dragonfly_cache(replays=60, bump_every=12)
    after = lever["after"]
    assert after["hit_rate"] > 0.0
    assert after["stale_hits"] == 0
    assert after["staleness_waves"] < lever["targets"]["staleness_waves"]


def test_timescale_index_counts_honest_corpus(store_bench, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # Self-contained fixture corpus mirroring .planning/phases shape
    # (load_local_corpus: one doc per phase dir, tokens from dir name +
    # first "# " heading of PLAN.md). The real repo tree is gitignored
    # and absent in CI checkouts, so never read it here.
    phases = tmp_path / ".planning" / "phases"
    fixture_phases = (
        ("01-engine-profiles", "Engine profiles runtime", "Plan wave gate setup for engine profiles."),
        ("02-store-leverage", "Store leverage bench", "Patch deploy retry plan for the store bench."),
        ("03-task-state-machine", "Task state machine", "Plan wave gate transitions for task state."),
    )
    for dirname, heading, body in fixture_phases:
        phase_dir = phases / dirname
        phase_dir.mkdir(parents=True)
        (phase_dir / "PLAN.md").write_text("# %s\n\n%s\n" % (heading, body), encoding="utf-8")
    lever = store_bench.bench_timescale_index(tmp_path, scale=200)
    counts = lever["raw_counts"]
    assert counts["corpus_n"] == 200
    assert counts["local_docs"] == len(fixture_phases)
    assert "local phase docs" in lever["source"]
    # scan finds the same matches the index finds (same counts emitted)
    assert len(counts["matches"]) == len(lever["after"]["matches_per_query"])


def test_devnet_anchor_roots_per_batch(store_bench) -> None:  # type: ignore[no-untyped-def]
    lever = store_bench.bench_devnet_anchor(milestones=6, events_per_milestone=40)
    assert lever["before"]["anchor_calls"] == 240
    assert lever["after"]["anchor_calls"] == 6
    assert lever["after"]["roots_per_milestone_batch"] == 1


# ---- fused recall differs from either signal alone -----------------------------


def test_fused_ranking_differs_from_both_signals(recall_blend) -> None:  # type: ignore[no-untyped-def]
    result = recall_blend.evaluate_golden()
    assert result["disagreements"], "expected at least one golden query where signals disagree"
    for query_id in result["disagreements"]:
        tops = result["top1"][query_id]
        assert tops["fused"] != tops["structural"], (query_id, tops)
        assert tops["fused"] != tops["semantic"], (query_id, tops)


def test_fused_accuracy_beats_either_signal(recall_blend) -> None:  # type: ignore[no-untyped-def]
    result = recall_blend.evaluate_golden()
    assert result["fused_correct"] >= result["structural_correct"]
    assert result["fused_correct"] >= result["semantic_correct"]
    assert result["fused_correct"] == result["n"]


def test_rank_rows_carry_all_three_scores(recall_blend) -> None:  # type: ignore[no-untyped-def]
    index = recall_blend.golden_corpus()
    rows = recall_blend.rank(index, recall_blend.tokenize("plan wave gate"), "plan wave gate scheduling")
    assert len(rows) == len(index)
    assert rows[0]["doc_id"] == "g-c"
    for row in rows:
        assert set(row) >= {"doc_id", "structural", "semantic", "fused"}
        assert row["fused"] == pytest.approx(0.5 * row["structural"] + 0.5 * row["semantic"])


def test_hybrid_recall_lever_reports_disagreement(store_bench) -> None:  # type: ignore[no-untyped-def]
    lever = store_bench.bench_hybrid_recall()
    assert lever["after"]["disagreements"]
    assert lever["after"]["fused_accuracy"] >= lever["before"]["structural_accuracy"]
    assert lever["after"]["fused_accuracy"] >= lever["before"]["semantic_accuracy"]
