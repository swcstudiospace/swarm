"""X5 cost model: distributions reorder waves per policy, drift flags, scorecard math.

Hand-computed fixtures throughout: every expected number below follows by
plain arithmetic from the fixture (weighted quantiles, relative change,
counter fractions), so a reader can reproduce each assertion without
running the code.
"""

from __future__ import annotations

import math

from swarm.cost_model import (
    DEFAULT_MARK,
    DEFAULT_SECONDS,
    OK_MARK,
    POINT_MARK,
    THIN_DATA,
    detect_drift,
    distributions,
    order_wave,
    order_wave_detail,
    scorecard,
)


def _close(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)


def test_distributions_basic_quantiles_and_marks():
    # code: 8 x 10s -> p50 target 0.5*8=4 -> 4th value 10; p95 target 7.6 -> 8th value 10; n=8 -> ok.
    # review: [40,50,60,70] -> p50 target 2 -> 50; p95 target 3.8 -> 70; n=4 < 5 -> thin-data.
    dists = distributions({"code": [10.0] * 8, "review": [40.0, 50.0, 60.0, 70.0]})
    assert dists["code"]["p50"] == 10.0
    assert dists["code"]["p95"] == 10.0
    assert dists["code"]["n"] == 8
    assert dists["code"]["mark"] == OK_MARK
    assert dists["review"]["p50"] == 50.0
    assert dists["review"]["p95"] == 70.0
    assert dists["review"]["n"] == 4
    assert dists["review"]["mark"] == THIN_DATA


def test_zero_history_takes_declared_default_marked():
    dists = distributions({"code": [], "docs": None})
    for arch in ("code", "docs"):
        assert dists[arch]["p50"] == DEFAULT_SECONDS
        assert dists[arch]["p95"] == DEFAULT_SECONDS
        assert dists[arch]["n"] == 0
        assert dists[arch]["mark"] == DEFAULT_MARK
        assert dists[arch]["p50"] > 0 and math.isfinite(dists[arch]["p50"])
        assert dists[arch]["p95"] > 0 and math.isfinite(dists[arch]["p95"])


def test_recency_decay_half_life_config():
    now = 1_000_000.0
    old = now - 30 * 24 * 3600  # 30 days ago
    samples = [{"seconds": 1000.0, "ts": old}] * 8 + [{"seconds": 10.0, "ts": now}] * 8
    # A 1-day half-life: old weight 0.5**30 ~= 0, so p95 sees only the recent 10s.
    short = distributions({"code": samples}, half_life_s=24 * 3600)["code"]
    assert short["p50"] == 10.0
    assert short["p95"] == 10.0
    # A 100-year half-life: weights ~= 1; sorted [10 x8, 1000 x8], p95 target
    # 0.95*16 = 15.2 -> first 1000; p50 target 8 -> 8th value 10.
    long = distributions({"code": samples}, half_life_s=100 * 365 * 24 * 3600)["code"]
    assert long["p50"] == 10.0
    assert long["p95"] == 1000.0


def test_distribution_reorders_wave_differently_from_point_order():
    # Point estimates order t-a (400s) before t-b (50s); the distributions say
    # the opposite (code p50=40, review p50=500), and the policy costs both at p50.
    dists = distributions({"code": [40.0] * 8, "review": [500.0] * 8})
    tasks = [
        {"task_id": "t-a", "capability": "code.backend", "seconds": 400.0},
        {"task_id": "t-b", "capability": "review.quality", "seconds": 50.0},
    ]
    point_order = [t["task_id"] for t in sorted(tasks, key=lambda t: -t["seconds"])]
    assert point_order == ["t-a", "t-b"]
    ordered, predicted = order_wave(tasks, dists)
    assert ordered == ["t-b", "t-a"]
    assert ordered != point_order
    assert predicted == 500.0


def test_critical_p95_policy_toggle():
    # x history [10 x7, 1000]: p50 target 4 -> 10; p95 target 7.6 -> 1000.
    # y history [100 x8]: p50 = p95 = 100. Critical t-c costs 1000 under the
    # default policy but 10 when critical_p95 is off, flipping the order.
    dists = distributions({"x": [10.0] * 7 + [1000.0], "y": [100.0] * 8})
    assert dists["x"]["p50"] == 10.0
    assert dists["x"]["p95"] == 1000.0
    tasks = [
        {"task_id": "t-c", "capability": "x", "critical": True},
        {"task_id": "t-d", "capability": "y"},
    ]
    ordered, predicted = order_wave(tasks, dists)
    assert ordered == ["t-c", "t-d"]
    assert predicted == 1000.0
    ordered_plain, predicted_plain = order_wave(tasks, dists, {"critical_p95": False})
    assert ordered_plain == ["t-d", "t-c"]
    assert predicted_plain == 100.0


def test_order_wave_fallback_marks():
    dists = distributions({"code": [40.0] * 8})
    tasks = [
        {"task_id": "t-a", "capability": "code.backend"},
        {"task_id": "t-p", "capability": "mystery", "seconds": 12.0},
        {"task_id": "t-q", "capability": "mystery"},
    ]
    ordered, predicted, marks = order_wave_detail(tasks, dists)
    # costs: t-a 40 (ok), t-p 12 (point), t-q 300 default -> longest-first.
    assert ordered == ["t-q", "t-a", "t-p"]
    assert predicted == DEFAULT_SECONDS
    assert marks == {"t-q": DEFAULT_MARK, "t-a": OK_MARK, "t-p": POINT_MARK}


def test_detect_drift_flags_shifted_archetype():
    history = {"code": [100.0] * 10, "docs": [50.0] * 10}
    recent = {"code": [100.0] * 10, "docs": [200.0] * 10}
    flags = detect_drift(recent, history, band=0.5)
    assert set(flags) == {"code", "docs"}
    assert flags["code"]["flagged"] is False
    assert flags["code"]["relative_change"] == 0.0
    assert flags["code"]["sick_store_check"] is False
    assert flags["code"]["causes"] == []
    # (200-50)/50 = 3.0 > 0.5 -> flagged with cause hypotheses + X1 cross-check.
    shifted = flags["docs"]
    assert _close(shifted["relative_change"], 3.0)
    assert shifted["flagged"] is True
    assert shifted["sick_store_check"] is True
    assert len(shifted["causes"]) >= 2
    assert any("X1" in cause for cause in shifted["causes"])


def test_scorecard_reproduces_fixture_history():
    waves = [
        {"wave_id": "w1", "predicted_s": 300.0, "actual_s": 360.0},
        {"wave_id": "w2", "predicted_s": 100.0, "actual_s": 80.0},
    ]
    outcomes = [
        {"task_id": "t1", "archetype": "code", "cited": True, "first_pass": True},
        {"task_id": "t2", "archetype": "code", "cited": False, "reworked": True},
        {"task_id": "t3", "archetype": "review", "cited": True, "failed": True},
        {"task_id": "t4", "archetype": "review", "cited": False},
    ]
    card = scorecard(waves, outcomes)
    # Per-wave: w1 delta +60 ratio 1.2; w2 delta -20 ratio 0.8.
    assert card["waves"][0] == {
        "wave_id": "w1",
        "predicted_s": 300.0,
        "actual_s": 360.0,
        "delta_s": 60.0,
        "ratio": 1.2,
    }
    assert card["waves"][1]["delta_s"] == -20.0
    assert _close(card["waves"][1]["ratio"], 0.8)
    # Makespan totals: predicted 400, actual 440, delta 40, ratio 1.1.
    assert card["makespan"]["predicted_s"] == 400.0
    assert card["makespan"]["actual_s"] == 440.0
    assert card["makespan"]["delta_s"] == 40.0
    assert _close(card["makespan"]["ratio"], 1.1)
    # code: 2 tasks, both known, 1 first-pass + 1 reworked -> rates 1/2.
    code = card["by_archetype"]["code"]
    assert code["tasks"] == 2 and code["with_outcomes"] == 2
    assert code["first_pass"] == 1 and code["reworked"] == 1
    assert code["first_pass_rate"] == 0.5 and code["rework_rate"] == 0.5
    # review: t3 failed (known), t4 unknown -> rates 0/1.
    review = card["by_archetype"]["review"]
    assert review["tasks"] == 2 and review["with_outcomes"] == 1
    assert review["failed"] == 1 and review["unknown"] == 1
    assert review["first_pass_rate"] == 0.0 and review["rework_rate"] == 0.0
    # cited: t1 first-pass + t3 failed -> first-pass rate 1/2, rework 0/2.
    cited = card["groups"]["cited"]
    assert cited["tasks"] == 2 and cited["with_outcomes"] == 2
    assert cited["first_pass"] == 1 and cited["failed"] == 1
    assert cited["first_pass_rate"] == 0.5 and cited["rework_rate"] == 0.0
    # uncited: t2 reworked + t4 unknown -> first-pass 0/1, rework 1/1.
    uncited = card["groups"]["uncited"]
    assert uncited["tasks"] == 2 and uncited["with_outcomes"] == 1
    assert uncited["reworked"] == 1 and uncited["unknown"] == 1
    assert uncited["first_pass_rate"] == 0.0 and uncited["rework_rate"] == 1.0
    # Totals: 4 tasks, 3 known, one of each status -> rates 1/3.
    totals = card["totals"]
    assert totals["tasks"] == 4 and totals["with_outcomes"] == 3
    assert totals["first_pass"] == 1 and totals["reworked"] == 1
    assert totals["failed"] == 1 and totals["unknown"] == 1
    assert _close(totals["first_pass_rate"], 1 / 3)
    assert _close(totals["rework_rate"], 1 / 3)


def test_scorecard_accepts_x3_outcome_rows_and_missing_actuals():
    # X3-shaped rows (template_stats conventions): a clean pass and a rework
    # loop with passing verdicts still count as first-pass / reworked.
    outcomes = [
        {
            "task_id": "t1",
            "capability": "code.backend",
            "cited": True,
            "rework_loops": 0,
            "rework_transitions": 0,
            "verdicts": [{"gate": "review", "verdict": "pass"}],
        },
        {
            "task_id": "t2",
            "capability": "code.api",
            "cited": True,
            "rework_loops": 1,
            "rework_transitions": 1,
            "verdicts": [{"gate": "review", "verdict": "pass"}],
        },
    ]
    card = scorecard([{"wave_id": "w3", "predicted_s": 50.0}], outcomes)
    assert card["waves"][0]["actual_s"] is None
    assert card["waves"][0]["delta_s"] is None
    assert card["waves"][0]["ratio"] is None
    assert card["makespan"]["actual_s"] is None
    code = card["by_archetype"]["code"]
    assert code["first_pass"] == 1 and code["reworked"] == 1
    assert code["first_pass_rate"] == 0.5 and code["rework_rate"] == 0.5
