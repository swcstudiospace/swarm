"""SP-10 workbench: archetype mining, anti-pattern gates, graph review.

Modules are loaded via ``importlib.util.spec_from_file_location`` so the
suite is safe against the package race (lanes creating
``swarm/profiles/__init__.py``); ``swarm.graph_quality`` is loaded via
``importlib.import_module`` since it needs its package context.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _REPO / "swarm" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archetype = _load("sp10_archetype", "archetype.py")
graph_review = _load("sp10_graph_review", "graph_review.py")
graph_quality = importlib.import_module("swarm.graph_quality")


def _big_graph(n: int, graph_id: str = "big", **extra) -> dict:
    return {
        "graph_id": graph_id,
        "nodes": [{"id": f"n{i}", "state": "planned"} for i in range(n)],
        "edges": [{"from": f"n{i}", "to": f"n{i+1}"} for i in range(n - 1)],
        **extra,
    }


def _clean_graph() -> dict:
    return {
        "graph_id": "clean",
        "nodes": [
            {"id": "a", "state": "planned", "max_attempts": 3},
            {"id": "b", "state": "waiting", "reason": "waiting on lane peer", "attribution": "A09"},
            {"id": "c", "state": "done"},
        ],
        "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}, {"from": "c", "to": "a"}],
    }


def _violating_graph() -> dict:
    return {
        "graph_id": "dirty",
        "nodes": [
            {"id": "a", "state": "planned"},
            {"id": "b", "state": "running"},
            {"id": "w", "state": "waiting"},
        ],
        "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}],
    }


def _write(tmp_path: Path, name: str, doc) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _run_cli(module: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        timeout=60,
    )


# ---------------------------------------------------------------------------
# Mining
# ---------------------------------------------------------------------------


def test_mine_corpus_fixture_shape_counts():
    records = [
        {"graph_id": "g-loop", "archetype": "code", "rework_loops": 2, "source": "fixture"},
        {"graph_id": "g-loop2", "capability": "code.backend", "nodes": [{"id": "a"}, {"id": "b"}],
         "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}], "source": "fixture"},
        {"graph_id": "g-stall", "archetype": "review", "nodes": [{"id": "a", "state": "waiting"}], "source": "fixture"},
        {"graph_id": "g-budget", "archetype": "code", "spent_s": 900, "budget_s": 300, "source": "fixture"},
        {"graph_id": "g-gate", "archetype": "docs", "gate_verdict": "CHANGES_REQUESTED", "source": "fixture"},
        {"graph_id": "g-clean", "archetype": "code", "nodes": [{"id": "a", "state": "done"}], "source": "fixture"},
        {"graph_id": "g-unknown", "archetype": "code", "outcome_known": False, "source": "fixture"},
    ]
    report = archetype.mine_corpus(records)
    assert report["total_graphs"] == 7
    assert report["shapes"] == {"loop_back": 2, "stall": 1, "budget_blow": 1, "fail_gate": 1}
    assert report["by_archetype"]["code"]["total"] == 5
    assert report["by_archetype"]["code"]["loop_back"] == 2
    assert report["by_archetype"]["review"]["stall"] == 1
    assert report["by_archetype"]["docs"]["fail_gate"] == 1
    md = archetype.render_markdown(report)
    for shape in archetype.SHAPES:
        assert shape in md
    assert "| loop_back | 2 |" in md


# ---------------------------------------------------------------------------
# Anti-pattern gates (both entrypoints, violation + clean fixtures)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module", ["swarm.archetype", "swarm.graph_review"])
def test_each_gate_flags_fixture_violations(tmp_path, module):
    path = _write(tmp_path, "dirty.json", _violating_graph())
    assert _run_cli(module, "gate" if module == "swarm.archetype" else "check", str(path)).returncode == 1


@pytest.mark.parametrize("module", ["swarm.archetype", "swarm.graph_review"])
def test_each_gate_passes_clean_fixture(tmp_path, module):
    path = _write(tmp_path, "clean.json", _clean_graph())
    result = _run_cli(module, "gate" if module == "swarm.archetype" else "check", str(path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_bounded_cycle_and_decorated_waiting_pass():
    graph = _clean_graph()
    assert archetype.check_gate(graph)["pass"] is True
    nodes, edges = archetype.normalize_graph(graph)
    assert archetype.detect_unbounded_loop_backs(nodes, edges) == []
    assert archetype.detect_undecorated_waiting(nodes) == []


def test_detectors_disagree_with_nothing_mirrored():
    nodes, edges = archetype.normalize_graph(_violating_graph())
    assert {v["kind"] for v in archetype.check_gate(_violating_graph())["violations"]} == {
        "unbounded-loop-back",
        "undecorated-waiting",
    }
    assert {v["kind"] for v in graph_review.check_anti_patterns(_violating_graph())} == {
        "unbounded-loop-back",
        "undecorated-waiting",
    }


# ---------------------------------------------------------------------------
# Review protocol
# ---------------------------------------------------------------------------


def test_review_flow_above_threshold_records_and_passes(tmp_path):
    graph = _big_graph(105)
    path = _write(tmp_path, "big.json", graph)
    reviews = tmp_path / "reviews.json"
    # Above threshold: check fails before any review.
    assert graph_review.check_graph(graph, reviews)["review_required"] is True
    assert _run_cli("swarm.graph_review", "check", str(path), "--reviews", str(reviews)).returncode == 1
    # Request, then record.
    requested = graph_review.request_review(graph, reviews)
    assert requested["state"] == graph_review.REVIEW_REQUESTED
    assert requested["threshold_reason"] is not None
    recorded = graph_review.record_review(graph, reviewer="human-1", verdict="approve", reviews_path=reviews)
    assert recorded["state"] == graph_review.REVIEW_RECORDED
    assert recorded["reviewer"] == "human-1"
    assert recorded["verdict"] == "approve"
    assert recorded["id"] == requested["id"]
    # Persisted on disk with the loop-citizen fields.
    on_disk = json.loads(reviews.read_text(encoding="utf-8"))["reviews"]
    assert on_disk[0]["state"] == "REVIEW_RECORDED"
    # Now check passes.
    assert graph_review.check_graph(graph, reviews)["pass"] is True
    assert _run_cli("swarm.graph_review", "check", str(path), "--reviews", str(reviews)).returncode == 0
    # Record is idempotent.
    again = graph_review.record_review(graph, reviewer="human-2", verdict="reject", reviews_path=reviews)
    assert again["reviewer"] == "human-1"


def test_review_below_threshold_refuses_record_and_passes_check(tmp_path):
    graph = _big_graph(5, graph_id="small")
    reviews = tmp_path / "reviews.json"
    required, reason = graph_review.needs_review(graph)
    assert required is False and reason is None
    assert graph_review.check_graph(graph, reviews)["pass"] is True
    refused = graph_review.record_review(graph, reviewer="human-1", verdict="approve", reviews_path=reviews)
    assert "error" in refused
    assert not reviews.exists()  # nothing persisted
    assert graph_review.request_review(graph, reviews)["state"] is None
    assert not reviews.exists()


def test_cross_project_blast_needs_review():
    graph = _big_graph(3, graph_id="xp", cross_project=True)
    required, reason = graph_review.needs_review(graph)
    assert required is True and reason is not None and "cross-project" in reason


def test_graph_quality_scoring_integration():
    assert graph_quality.REVIEW_NODE_THRESHOLD == 100
    assert graph_quality.REVIEW_NODE_THRESHOLD == graph_review.REVIEW_NODE_THRESHOLD
    assert graph_quality.review_required_for_graph(_big_graph(105))["review_required"] is True
    assert graph_quality.review_required_for_graph(_clean_graph())["review_required"] is False
    scored = graph_quality.graph_score(_violating_graph())
    assert scored["score"] == 0 and scored["pass"] is False
    assert {v["kind"] for v in scored["violations"]} == {"unbounded-loop-back", "undecorated-waiting"}
    clean = graph_quality.graph_score(_clean_graph())
    assert clean["score"] == 1 and clean["pass"] is True
