"""swarm.pstack_bundles: fleet-mirror defaults, policy narrowing, assignment carry."""
import importlib.util

import pytest

from conftest import ROOT
from swarm import pstack_bundles
from swarm.errors import SwarmError

AGENTS = [
    {
        "id": "A05",
        "code": "BE",
        "slug": "a05-backend",
        "tools": ["Read", "Write"],
        "capabilities": ["code.backend"],
        "registered_tools": [{"name": "be_route_norm"}],
    },
    {
        "id": "A09",
        "code": "RV",
        "slug": "a09-reviewer",
        "tools": ["Read"],
        "capabilities": ["review.code"],
        "registered_tools": [{"name": "shared_verdict"}],
    },
]

CUSTOM_BUNDLES = {
    "execute": {"playbook": "feature", "skills": ["tdd"], "tools": ["Read", "be_route_norm"]},
    "review": {"playbook": "shipping", "skills": ["interrogate"], "tools": ["Read", "be_deploy_now"]},
    "discuss": {"playbook": "investigation", "skills": ["how"], "tools": []},
}


def test_defaults_mirror_playbook_for_stage():
    expected = {"discuss": "investigation", "plan": "multi-phase-plan", "execute": "feature", "review": "shipping"}
    for stage, playbook in expected.items():
        assert pstack_bundles.DEFAULT_BUNDLES[stage]["playbook"] == playbook
        assert pstack_bundles.STAGE_PLAYBOOKS[stage] == playbook


def test_select_bundle_within_policy():
    bundle = pstack_bundles.select_bundle("execute", "A05", CUSTOM_BUNDLES, agents=AGENTS)
    assert bundle["tools"] == ["Read", "be_route_norm"]
    assert bundle["skills"] == ["tdd"]
    assert bundle["clamped"] == []


def test_select_bundle_refuses_tool_outside_policy_naming_it():
    with pytest.raises(SwarmError) as excinfo:
        pstack_bundles.select_bundle("review", "A05", CUSTOM_BUNDLES, agents=AGENTS)
    assert excinfo.value.code.value == "E-CONTRACT"
    assert "be_deploy_now" in str(excinfo.value)


def test_select_bundle_clamp_narrows_and_reports():
    bundle = pstack_bundles.select_bundle("review", "A05", CUSTOM_BUNDLES, agents=AGENTS, on_excess="clamp")
    assert bundle["tools"] == ["Read"]
    assert bundle["clamped"] == ["be_deploy_now"]


def test_select_bundle_unknown_archetype_and_agent():
    with pytest.raises(SwarmError) as excinfo:
        pstack_bundles.select_bundle("frobnicate", "A05", CUSTOM_BUNDLES, agents=AGENTS)
    assert excinfo.value.code.value == "E-INPUT"
    with pytest.raises(SwarmError):
        pstack_bundles.select_bundle("execute", "A99", CUSTOM_BUNDLES, agents=AGENTS)


def test_select_bundle_default_bundles_against_real_manifest():
    bundle = pstack_bundles.select_bundle("execute", "A05", None)
    assert bundle["playbook"] == "feature"
    assert bundle["tools"] == []


def _load_swarm_run():
    spec = importlib.util.spec_from_file_location("swarm_run_w8_under_test", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.build_envelope = lambda **kw: {"fixed": True, "msg_type": kw["msg_type"]}
    mod.sign_envelope = lambda env, **kw: env
    return mod


def _task(notes):
    return {"task_id": "T1", "correlation_id": "C1", "capability": "code.backend", "title": "t",
            "budget": {"max_wall_s": 60}, "inputs": {}, "acceptance": [], "risk_class": "low",
            "priority": 1, "attempt": 1, "rework_loops": 0, "notes_json": notes, "depends_on": []}


def test_assignment_prompt_carries_bundle_section(tmp_path):
    mod = _load_swarm_run()
    repo = tmp_path / "work"
    repo.mkdir()
    prompt = mod.assignment_prompt(None, _task({"pstack_archetype": "execute"}), {"id": "A05"}, repo)
    assert "## Pstack bundle" in prompt
    assert "Playbook: feature" in prompt


def test_assignment_prompt_no_bundle_without_archetype(tmp_path):
    mod = _load_swarm_run()
    repo = tmp_path / "work"
    repo.mkdir()
    prompt = mod.assignment_prompt(None, _task({}), {"id": "A05"}, repo)
    assert "## Pstack bundle" not in prompt


def test_bundle_rides_workbook_context_when_workbooks_present(tmp_path):
    mod = _load_swarm_run()
    repo = tmp_path / "work"
    repo.mkdir()
    notes = {"pstack_archetype": "execute", "required_workbooks": [str(repo / "WB.md")]}
    prompt = mod.assignment_prompt(None, _task(notes), {"id": "A05"}, repo)
    assert prompt.count("## Pstack bundle") == 1
    assert prompt.index("## Pstack bundle") > prompt.index("## Required workbooks")
