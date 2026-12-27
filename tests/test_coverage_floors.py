"""Coverage floors (A11): exact report math, null = not-yet-baselined, missing
reports degrade to notes, and only a baselined below-floor surface fails."""
import importlib.util
import json

from pathlib import Path
from types import SimpleNamespace

from conftest import ROOT, run_script

SCRIPTS = ROOT / "scripts"


def _load():
    spec = importlib.util.spec_from_file_location("coverage_floors_under_test", SCRIPTS / "coverage_floors.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

cf = _load()

from swarm.script_base import Ctx  # noqa: E402


def _ctx(tmp_path):
    return Ctx("A11", "coverage_floors", None, None, False, tmp_path)


def _run(tmp_path, surfaces):
    (tmp_path / "coverage-floors.json").write_text(
        json.dumps({"version": 1, "surfaces": surfaces}), encoding="utf-8")
    return cf.run(SimpleNamespace(config=None), _ctx(tmp_path))


def _lcov(*records):
    out = []
    for sf, lf, lh in records:
        out += [f"SF:{sf}", f"LF:{lf}", f"LH:{lh}", "end_of_record"]
    return "\n".join(out) + "\n"


def test_python_json_and_lcov_math_exact(tmp_path):
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 87.5}}), encoding="utf-8")
    # rust: (8 + 1) hit of (10 + 5) found = 60.0%; ts: 3 of 4 = 75.0%
    (tmp_path / "lcov.info").write_text(_lcov(("src/a.rs", 10, 8), ("src/b.rs", 5, 1)), encoding="utf-8")
    cov_dir = tmp_path / "coverage"
    cov_dir.mkdir()
    (cov_dir / "lcov.info").write_text(_lcov(("src/a.ts", 4, 3)), encoding="utf-8")

    result = _run(tmp_path, {
        "python": {"baseline": 80.0, "floor": 80.0, "report": "coverage.json"},
        "rust": {"baseline": 50.0, "floor": 50.0, "report": "lcov.info"},
        "ts": {"baseline": 70.0, "floor": 70.0, "report": "coverage/lcov.info"},
    })

    assert result["status"] == "ok-with-notes"
    assert result["surfaces"]["python"] == {"coverage_pct": 87.5, "floor": 80.0, "status": "ok"}
    assert result["surfaces"]["rust"]["coverage_pct"] == 60.0
    assert result["surfaces"]["rust"]["status"] == "ok"
    assert result["surfaces"]["ts"]["coverage_pct"] == 75.0
    assert result["surfaces"]["ts"]["status"] == "ok"


def test_below_floor_fails_and_exits_1(tmp_path):
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}), encoding="utf-8")
    surfaces = {"python": {"baseline": 90.0, "floor": 90.0, "report": "coverage.json"}}

    result = _run(tmp_path, surfaces)
    assert result["surfaces"]["python"]["status"] == "below-floor"
    assert result["status"] == "fail"

    r = run_script("coverage_floors.py", "--root", str(tmp_path), "--json")
    assert r.returncode == 1, r.stdout[-1000:] + r.stderr[-1000:]
    assert json.loads(r.stdout)["status"] == "fail"


def test_null_baseline_is_not_yet_baselined_never_fails(tmp_path):
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 12.5}}), encoding="utf-8")

    result = _run(tmp_path, {"python": {"baseline": None, "floor": None, "report": "coverage.json"}})

    surface = result["surfaces"]["python"]
    assert surface["status"] == "not-yet-baselined"
    assert surface["coverage_pct"] == 12.5 and surface["floor"] is None
    assert result["status"] == "ok-with-notes"


def test_missing_report_is_report_missing_with_note(tmp_path):
    result = _run(tmp_path, {"rust": {"baseline": 50.0, "floor": 50.0, "report": "lcov.info"}})

    surface = result["surfaces"]["rust"]
    assert surface["status"] == "report-missing"
    assert surface["coverage_pct"] is None
    assert result["status"] == "ok-with-notes"
    assert any("skipped:tool-missing" in note and "rust" in note for note in result["notes"])


def test_lcov_with_no_covered_lines_is_not_fabricated_zero(tmp_path):
    (tmp_path / "lcov.info").write_text(_lcov(("src/a.rs", 0, 0)), encoding="utf-8")

    result = _run(tmp_path, {"rust": {"baseline": 50.0, "floor": 50.0, "report": "lcov.info"}})

    assert result["surfaces"]["rust"]["status"] == "report-missing"
    assert result["surfaces"]["rust"]["coverage_pct"] is None


def test_no_surfaces_baselined_is_not_fail(tmp_path):
    # The shipped config shape: every baseline/floor null.
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 1.0}}), encoding="utf-8")

    result = _run(tmp_path, {
        "python": {"baseline": None, "floor": None, "report": "coverage.json"},
        "rust": {"baseline": None, "floor": None, "report": "lcov.info"},
        "ts": {"baseline": None, "floor": None, "report": "coverage/lcov.info"},
    })

    assert result["status"] != "fail"
    assert result["status"] == "ok-with-notes"
    assert result["surfaces"]["python"]["status"] == "not-yet-baselined"
    assert result["surfaces"]["rust"]["status"] == "report-missing"
    assert result["surfaces"]["ts"]["status"] == "report-missing"


def test_shipped_config_has_no_invented_numbers():
    config = json.loads((ROOT / "coverage-floors.json").read_text(encoding="utf-8"))
    assert set(config["surfaces"]) == {"python", "rust", "ts"}
    assert all(s["floor"] is None and s["baseline"] is None for s in config["surfaces"].values())
    assert config["surfaces"]["python"]["report"] == "coverage.json"
    assert config["surfaces"]["rust"]["report"] == "lcov.info"
    assert config["surfaces"]["ts"]["report"] == "coverage/lcov.info"
    assert "coverage-floor-decision/v1" in config["ratchet"]
    assert Path(SCRIPTS / "ts" / "coverage_floors.ts").exists()


def _args(**overrides):
    values = {"config": None, "report_only": False, "baseline_report": None, "check_ratchet": None, "ratchet_decision": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_report_only_measures_below_floor_without_failing(tmp_path):
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}), encoding="utf-8")
    result = cf.run(
        _args(report_only=True),
        _ctx(tmp_path),
    ) if (tmp_path / "coverage-floors.json").write_text(json.dumps({
        "version": 1, "surfaces": {"python": {"baseline": 90.0, "floor": 90.0, "report": "coverage.json"}}
    }), encoding="utf-8") else None
    assert result is not None
    assert result["status"] == "ok-with-notes"
    assert result["surfaces"]["python"]["coverage_pct"] == 80.0
    assert result["surfaces"]["python"]["status"] == "below-floor"
    assert any("report-only" in note for note in result["notes"])


def test_baseline_report_records_measured_values_only_and_does_not_arm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 12.5}}), encoding="utf-8")
    config = {"version": 1, "surfaces": {
        "python": {"baseline": None, "floor": None, "report": "coverage.json"},
        "rust": {"baseline": None, "floor": None, "report": "lcov.info"},
    }}
    (tmp_path / "coverage-floors.json").write_text(json.dumps(config), encoding="utf-8")
    result = cf.run(_args(baseline_report="baseline.json"), _ctx(tmp_path))
    assert result["status"] == "ok-with-notes"
    raw = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    assert raw["schema"] == "coverage-baseline/v1"
    assert raw["report_only"] is True and raw["floors_armed"] is False
    assert raw["surfaces"]["python"]["measured"] == 12.5
    assert raw["surfaces"]["python"]["floor"] is None
    assert raw["surfaces"]["rust"]["measured"] is None and raw["surfaces"]["rust"]["status"] == "report-missing"
    # The config itself is untouched: no invented baselines or armed floors.
    assert json.loads((tmp_path / "coverage-floors.json").read_text(encoding="utf-8")) == config


def test_ratchet_guard_refuses_unapproved_lower_and_arming_and_allows_with_decision(tmp_path):
    current = {"version": 1, "surfaces": {"python": {"baseline": 80.0, "floor": 80.0, "report": "coverage.json"}}}
    (tmp_path / "coverage-floors.json").write_text(json.dumps(current), encoding="utf-8")
    (tmp_path / "lower.json").write_text(json.dumps({
        "version": 1, "surfaces": {"python": {"baseline": 75.0, "floor": 75.0, "report": "coverage.json"}}
    }), encoding="utf-8")
    refused = cf.run(_args(check_ratchet="lower.json"), _ctx(tmp_path))
    assert refused["status"] == "fail"
    assert refused["ratchet_violations"]

    decision = {"schema": "coverage-floor-decision/v1", "approved_by": "owner-test", "reason": "measured regression",
                "surfaces": {"python": {"from": 80.0, "to": 75.0}}}
    (tmp_path / "decision.json").write_text(json.dumps(decision), encoding="utf-8")
    allowed = cf.run(_args(check_ratchet="lower.json", ratchet_decision="decision.json"), _ctx(tmp_path))
    assert allowed["status"] == "ok" and allowed["ratchet_violations"] == []

    (tmp_path / "raise.json").write_text(json.dumps({
        "version": 1, "surfaces": {"python": {"baseline": 90.0, "floor": 90.0, "report": "coverage.json"}}
    }), encoding="utf-8")
    raised = cf.run(_args(check_ratchet="raise.json"), _ctx(tmp_path))
    assert raised["status"] == "ok"

    # Arming a null floor requires a recorded owner decision too (HITL-03 careful mode).
    (tmp_path / "coverage-floors.json").write_text(json.dumps({"version": 1, "surfaces": {
        "python": {"baseline": None, "floor": None, "report": "coverage.json"}
    }}), encoding="utf-8")
    arm_refused = cf.run(_args(check_ratchet="raise.json"), _ctx(tmp_path))
    assert arm_refused["status"] == "fail"
    arm_decision = {"schema": "coverage-floor-decision/v1", "approved_by": "owner-test", "reason": "baseline sign-off",
                    "surfaces": {"python": {"from": None, "to": 90.0}}}
    (tmp_path / "arm-decision.json").write_text(json.dumps(arm_decision), encoding="utf-8")
    arm_allowed = cf.run(_args(check_ratchet="raise.json", ratchet_decision="arm-decision.json"), _ctx(tmp_path))
    assert arm_allowed["status"] == "ok"
