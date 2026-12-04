"""engine_shadow report shape on a fixture, and reachability output parses."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import engine_shadow  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_measure_equivalent_row_shape():
    row = engine_shadow.measure("fixture.route", lambda x: x + 1, lambda x: x + 1, [1, 2, 3], repeats=2)
    assert row["route"] == "fixture.route"
    assert row["equivalent"] is True
    assert isinstance(row["latency_python_ms"], float)
    assert isinstance(row["latency_native_ms"], float)
    assert row["divergence"] is None
    assert row["cases"] == 3


def test_measure_divergence_event_shape():
    row = engine_shadow.measure("fixture.route", lambda x: x + 1, lambda x: x + 2, [1], repeats=1)
    assert row["equivalent"] is False
    assert row["divergence"]["kind"] == "value-mismatch"
    assert isinstance(row["divergence"]["detail"], str) and row["divergence"]["detail"]


def test_measure_no_native_export_shape():
    row = engine_shadow.measure("binary.only", lambda x: x, None, [], repeats=1)
    assert row["equivalent"] is False
    assert row["latency_native_ms"] is None
    assert row["divergence"]["kind"] == "no-native-export"


def test_build_report_shape_and_out_file(tmp_path):
    rows = [engine_shadow.measure("fixture.route", lambda x: x, lambda x: x, [1], repeats=1)]
    report = engine_shadow.build_report(rows, native_available=True)
    assert report["schema"] == "engine-shadow.v1"
    assert report["summary"] == {"routes": 1, "equivalent": 1, "no_native_export": 0}
    out = tmp_path / "shadow.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    parsed = json.loads(out.read_text(encoding="utf-8"))
    assert parsed["routes"][0]["route"] == "fixture.route"


def test_every_engine_route_has_a_row():
    routes = {spec["route"] for spec in engine_shadow.ROUTES}
    assert routes == {
        "orch_status.read",
        "orch_status.transition",
        "orch_status.ingest",
        "qa_gate",
        "rel_plan",
        "rev_gate",
        "sec_gate",
        "orch_plan",
        "orch_assign",
        "swarm_tool.catalog",
        "redact",
    }


def test_reachability_output_parses():
    doc = json.loads((REPO / "docs" / "crate-reachability.json").read_text(encoding="utf-8"))
    assert set(doc) == {"crates", "excluded", "unwired"}
    assert all(set(entry) == {"crate", "door", "via"} for entry in doc["crates"])
    assert [entry["crate"] for entry in doc["crates"]] == sorted(e["crate"] for e in doc["crates"])
    assert doc["unwired"] == [e["crate"] for e in doc["crates"] if e["door"] == "none"]
    module = _load("reachability_under_test", REPO / "scripts" / "_reachability.py")
    rendered = module._render(REPO)
    assert json.loads(rendered) == doc
