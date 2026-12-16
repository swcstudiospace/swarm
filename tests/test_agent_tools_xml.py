"""Every agent's generated prompt carries a valid, registry-complete XML tool block (swarm.tool_xml)."""
import json
from pathlib import Path

import pytest

from swarm.tool_registry import iter_entries, load_document
from swarm.tool_xml import render_agent_tools_xml, validate_agent_tools_xml

ROOT = Path(__file__).resolve().parents[1]
DOC = load_document()
AGENTS = [a for a in json.loads((ROOT / "agents.json").read_text())["agents"]]


def _expected(agent_id: str) -> list[str]:
    return sorted(
        str(t["name"]) for _c, t in iter_entries(DOC)
        if isinstance(t, dict) and agent_id in (t.get("permitted_callers") or [])
    )


def test_thirty_agents():
    assert len(AGENTS) == 30


@pytest.mark.parametrize("agent", AGENTS, ids=[a["id"] for a in AGENTS])
@pytest.mark.parametrize("target", [".claude/agents", ".grok/agents", "omp/agents"])
def test_generated_agent_prompt_has_valid_block(agent, target):
    text = (ROOT / target / f"{agent['slug']}.md").read_text(encoding="utf-8")
    expected = _expected(agent["id"])
    assert expected, f"{agent['id']} has no registry tools"
    assert validate_agent_tools_xml(text, agent["id"], expected) == []


def _block(**over):
    tool = {"name": "t1", "purpose": "does <b> & more", "side_effect_tier": "READ", "timeout_s": 5,
            "input_schema": {"required": ["path"], "properties": {"path": {"type": "string"}}}}
    tool.update(over)
    return render_agent_tools_xml("A05", [tool])


def test_hostile_text_is_escaped_and_valid():
    text = _block(name='n"ame<injected a="1"/>&')
    assert "<injected" not in text
    assert validate_agent_tools_xml(text, "A05", ['n"ame<injected a="1"/>&']) == []


def test_block_stays_within_the_prompt_size_budget():
    assert len(_block()) < 600


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda t: t.replace("</registry_tools>", ""), "exactly one"),
        (lambda t: t.replace("<tool ", "<tool x=", 1), "well-formed"),
        (lambda t: t.replace('agent="A05"', 'agent="A06"', 1), "agent="),
        (lambda t: t.replace('count="1"', 'count="2"'), "count="),
        (lambda t: t.replace("<tool_use_rule>", "<x>", 1), "tool_use_rule"),
        (lambda t: "<!DOCTYPE x>" + t, "DTD"),
        (lambda t: t.replace('tier="READ"', 'tier=""'), "no tier"),
    ],
)
def test_validator_rejects_malformed_blocks(mutate, fragment):
    problems = validate_agent_tools_xml(mutate(_block()), "A05", ["t1"])
    assert any(fragment in p for p in problems), problems


def test_validator_flags_registry_drift():
    assert any("differs" in p for p in validate_agent_tools_xml(_block(), "A05", ["t1", "t2"]))


def test_prompt_sources_are_in_sync_with_the_registry():
    import subprocess
    import sys

    done = subprocess.run([sys.executable, "scripts/_write_tool_blocks.py", "--check"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
