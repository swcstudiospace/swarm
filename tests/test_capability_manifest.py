"""Capability manifest: deterministic build, validation, published copies and --check."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType

from swarm.capability_manifest import (
    SCHEMA,
    build_capability_manifest,
    render_manifest,
    validate_manifest,
)

REPO = Path(__file__).resolve().parents[1]


def _load_script() -> ModuleType:
    path = REPO / "scripts" / "_write_capability_manifest.py"
    spec = importlib.util.spec_from_file_location("write_capability_manifest_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_builds_and_validates_clean() -> None:
    manifest = build_capability_manifest(REPO)
    assert manifest["schema"] == SCHEMA
    assert validate_manifest(manifest, REPO) == []
    assert manifest["summary"]["agents"] == len(manifest["agents"]) == 30
    assert manifest["summary"]["tools"] == len(manifest["tools"]) > 0
    assert manifest["summary"]["unmapped"] == []
    assert manifest["summary"]["by_serving_layer"]["python"] == len(manifest["tools"])

    layers = manifest["serving_layers"]
    assert "version" in layers["nif_exports"]
    assert "project_summary" in layers["nif_exports"]
    assert "/ready" in layers["http_routes"]
    assert "/swarm/tasks/:id/transition" in layers["http_routes"]
    assert "ChatPool" in layers["pyo3_exports"]
    assert "swarm_gate" in layers["omp_tools"]
    # Deterministic: rebuilding yields the same bytes.
    assert render_manifest(build_capability_manifest(REPO)) == render_manifest(manifest)


def test_published_manifests_match_build_and_each_other() -> None:
    rendered = render_manifest(build_capability_manifest(REPO))
    docs = (REPO / "docs" / "capability-manifest.json").read_text(encoding="utf-8")
    omp = (REPO / "omp" / "capability-manifest.json").read_text(encoding="utf-8")
    assert docs == rendered
    assert omp == rendered
    assert docs == omp
    assert json.loads(docs)["schema"] == SCHEMA


def test_script_check_manifest_and_check_files(tmp_path: Path) -> None:
    script = _load_script()
    assert script.check_manifest(REPO) == []
    rendered = "{\"x\": 1}\n"
    target = tmp_path / "manifest.json"
    assert script.check_files(rendered, [target])  # missing file is stale
    target.write_text("{\"x\": 2}\n", encoding="utf-8")
    problems = script.check_files(rendered, [target])
    assert len(problems) == 1 and "stale" in problems[0]
    target.write_text(rendered, encoding="utf-8")
    assert script.check_files(rendered, [target]) == []


def test_validate_manifest_flags_problems() -> None:
    manifest = build_capability_manifest(REPO)

    duplicate = copy.deepcopy(manifest)
    duplicate["tools"].append(dict(duplicate["tools"][0]))
    problems = validate_manifest(duplicate, REPO)
    assert any("duplicate tool name" in problem for problem in problems)

    ghost = copy.deepcopy(manifest)
    ghost["tools"].append(
        {
            "name": "ghost_tool",
            "owners": ["A01"],
            "entrypoint": "swarm/tools/ghost_tool.py",
            "handler": "swarm.tools.ghost_tool:call",
            "serving_layers": ["python"],
        }
    )
    problems = validate_manifest(ghost, REPO)
    assert any("ghost_tool" in problem and "handler file missing" in problem for problem in problems)

    unmapped = copy.deepcopy(manifest)
    unmapped["tools"][0]["serving_layers"] = []
    problems = validate_manifest(unmapped, REPO)
    assert any("no serving layer" in problem for problem in problems)

    bad_script = copy.deepcopy(manifest)
    bad_script["agents"][0]["scripts"] = ["scripts/does_not_exist.py"]
    problems = validate_manifest(bad_script, REPO)
    assert any("script missing" in problem for problem in problems)

    bad_schema = copy.deepcopy(manifest)
    bad_schema["schema"] = "wrong"
    problems = validate_manifest(bad_schema, REPO)
    assert any("schema" in problem for problem in problems)
