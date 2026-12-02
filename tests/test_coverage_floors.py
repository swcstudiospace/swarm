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
    assert config == {"version": 1, "surfaces": {
        "python": {"baseline": None, "floor": None, "report": "coverage.json"},
        "rust": {"baseline": None, "floor": None, "report": "lcov.info"},
        "ts": {"baseline": None, "floor": None, "report": "coverage/lcov.info"},
    }}
    assert Path(SCRIPTS / "ts" / "coverage_floors.ts").exists()
