"""SP-9 self-hosting: projection idempotence/drift, registry validation,
program-graph validation + execution, findings emission.

Modules are loaded via importlib spec_from_file_location (package-race
safe); sys.modules registration keeps relative imports working.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# swarm.profiles package may be mid-creation by parallel lanes; ensure it.
pkg = sys.modules.get("swarm.profiles")
if pkg is None:
    pkg = types.ModuleType("swarm.profiles")
    pkg.__path__ = [str(ROOT / "swarm" / "profiles")]
    sys.modules["swarm.profiles"] = pkg

registry = _load("swarm.profiles.registry", ROOT / "swarm" / "profiles" / "registry.py")
self_host = _load("swarm.self_host", ROOT / "swarm" / "self_host.py")
project_state = _load("project_state_sp9", ROOT / "scripts" / "project_state.py")


def _write_plans(tmp_path: Path, rows: list[dict]) -> Path:
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "plan-a.json").write_text(json.dumps({"correlation_id": "a", "tasks": rows}))
    return plans


TASKS = [
    {"task_id": "T-1-req", "state": "DONE"},
    {"task_id": "T-2-be", "state": "APPROVED"},
    {"task_id": "T-3-qa", "state": "IN_PROGRESS"},
    {"task_id": "T-4-rel", "state": "PLANNED"},
]


# --- projection idempotence + drift -------------------------------------------

def test_projection_is_idempotent(tmp_path):
    plans = _write_plans(tmp_path, TASKS)
    proj = project_state.render_state(tmp_path, plans)
    assert proj["text"] == project_state.render(proj)
    assert proj["total"] == 4 and proj["completed"] == 2 and proj["percent"] == 50
    assert proj["current_phase"] == "T-3-qa"
    again = project_state.render_state(tmp_path, plans)
    assert again["text"] == proj["text"]


def test_projection_header_and_sections(tmp_path):
    plans = _write_plans(tmp_path, TASKS)
    text = project_state.render_state(tmp_path, plans)["text"]
    assert "do not hand-edit" in text
    assert "## Current Position" in text and "## Progress" in text
    assert "state_head:" in text and "current_phase: T-3-qa" in text


def test_check_detects_drift_and_clean(tmp_path):
    plans = _write_plans(tmp_path, TASKS)
    out = tmp_path / "STATE.md"
    proj = project_state.render_state(tmp_path, plans)
    out.write_text(proj["text"])
    # --check semantics: byte comparison against a fresh projection
    assert (out.read_text() == project_state.render_state(tmp_path, plans)["text"]) is True
    out.write_text(proj["text"].replace("T-3-qa", "T-9-forged"))
    assert (out.read_text() == project_state.render_state(tmp_path, plans)["text"]) is False


def test_empty_plans_is_honest_error(tmp_path):
    plans = tmp_path / "plans"
    plans.mkdir()
    with pytest.raises(Exception) as exc:
        project_state.load_graph_state(plans)
    assert "no Swarm graph state" in str(exc.value)


def test_run_absent_plans_dir_projects_empty_graph(tmp_path):
    # No plans dir at all (fresh checkout): honest empty projection, status ok.
    args = types.SimpleNamespace(
        out=None, plans_dir=str(tmp_path / "plans"), write=False, check=False,
    )
    ctx = project_state.Ctx("A01", "project_state", None, None, False, tmp_path)
    result = project_state.run(args, ctx)
    assert result["status"] == "ok"
    assert result["total"] == 0
    assert result["percent"] == 0
    assert result["current_phase"] is None
    assert result["drift"] is False


# --- registry validation (synthetic fixtures; real modules may be absent) -----

GOOD = {"fixture": {"module": "swarm.profiles.fixture", "states": ["DONE"], "entrypoint": "run_profile"}}


def test_registry_validation_fixtures():
    assert registry.validate_registry(GOOD) == []
    assert registry.validate_registry({}) != []
    assert registry.validate_registry({"x": {"module": "not a path", "states": [], "entrypoint": "1bad"}}) != []
    dup = {"a": GOOD["fixture"], "b": dict(GOOD["fixture"])}
    assert any("already used" in p for p in registry.validate_registry(dup))
    assert registry.validate_registry(registry.PROFILE_REGISTRY) == []


def test_real_profile_imports_best_effort():
    """SP-1..SP-5 modules build in parallel: attempt, tolerate absence."""
    for name in registry.PROFILE_REGISTRY:
        try:
            _module, fn = registry.load_profile_entrypoint(name)
            assert callable(fn)
        except registry.ProfileError as exc:
            assert name in str(exc)  # honest, named absence


def test_load_profile_with_fixture_module():
    calls = []
    fake = types.ModuleType("swarm.profiles.fixture")
    fake.run_profile = lambda ctx: calls.append(ctx)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "swarm.profiles.fixture", fake)
        module, fn = registry.load_profile_entrypoint("fixture", GOOD)
        fn({"phase": "SP-2"})
    assert module is fake and calls == [{"phase": "SP-2"}]


# --- program graph: validate + execute ----------------------------------------

def test_program_graph_compiles():
    record = self_host.compile_program()
    assert record["nodes"] == [p["id"] for p in self_host.PHASES]
    assert record["waves"][0] == ["SP-1"]
    assert record["digest"]


def test_run_executes_fixture_profiles(tmp_path):
    phases = (
        {"id": "SP-1", "title": "t1", "depends_on": [], "profile": "fixture"},
        {"id": "SP-2", "title": "t2", "depends_on": ["SP-1"], "profile": "fixture2"},
    )
    reg = {
        "fixture": {"module": "swarm.profiles.fixture", "states": ["DONE"], "entrypoint": "run_profile"},
        "fixture2": {"module": "swarm.profiles.fixture2", "states": ["DONE"], "entrypoint": "run_profile"},
    }
    fake1 = types.ModuleType("swarm.profiles.fixture")
    fake1.run_profile = lambda ctx: None
    fake2 = types.ModuleType("swarm.profiles.fixture2")
    fake2.run_profile = lambda ctx: None
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "swarm.profiles.fixture", fake1)
        mp.setitem(sys.modules, "swarm.profiles.fixture2", fake2)
        report = self_host.run_self_host(tmp_path, phases=phases, registry=reg)
    assert report["executed"] == ["SP-1", "SP-2"]
    assert report["findings"] == []
    assert report["scorecard"]["contract"] == self_host.SCORECARD_CONTRACT
    assert (tmp_path / "findings.json").is_file() and (tmp_path / "findings.md").is_file()
    assert json.loads((tmp_path / "findings.json").read_text()) == {"findings": []}


def test_run_files_findings_for_absent_profiles(tmp_path):
    phases = ({"id": "SP-1", "title": "t1", "depends_on": [], "profile": "ghost"},)
    reg = {"ghost": {"module": "swarm.profiles.ghost_missing_xyz", "states": ["DONE"], "entrypoint": "run_profile"}}
    report = self_host.run_self_host(tmp_path, phases=phases, registry=reg)
    assert report["executed"] == [] and report["skipped"] == ["SP-1"]
    assert len(report["findings"]) == 1 and report["findings"][0]["kind"] == "profile-absent"
    assert "ghost" in report["findings"][0]["detail"]
    on_disk = json.loads((tmp_path / "findings.json").read_text())
    assert on_disk["findings"] == report["findings"]


def test_run_no_handler_phases_are_findings(tmp_path):
    report = self_host.run_self_host(tmp_path)  # real SP-1..SP-10, real registry
    kinds = {f["kind"] for f in report["findings"]}
    assert "no-handler" in kinds or "profile-absent" in kinds
    assert (tmp_path / "findings.md").is_file()
    assert report["record"]["nodes"] == [p["id"] for p in self_host.PHASES]


def test_run_files_profile_incompatible(tmp_path):
    phases = ({"id": "SP-1", "title": "t1", "depends_on": [], "profile": "fixture"},)
    reg = {"fixture": {"module": "swarm.profiles.fixture", "states": ["DONE"], "entrypoint": "run_needs_args"}}
    fake = types.ModuleType("swarm.profiles.fixture")
    def run_needs_args(plan: str, executor) -> None:  # needs its own args
        raise AssertionError("should not be called with a context dict")
    fake.run_needs_args = run_needs_args
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "swarm.profiles.fixture", fake)
        report = self_host.run_self_host(tmp_path, phases=phases, registry=reg)
    assert report["executed"] == [] and report["skipped"] == ["SP-1"]
    assert report["findings"][0]["kind"] == "profile-incompatible"
    assert "adapter" in report["findings"][0]["detail"]
