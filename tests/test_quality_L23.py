"""Quality lane L23: ACP declarations for the four handover kinds, and the AGENTS.md DAG sizes."""
from __future__ import annotations

import re

from conftest import ROOT

from swarm.acp import load_agents, message_allowed, routing_table

# Owning agent -> (side of the ACP list, kinds). A03 produces the two models, A08 consumes the
# production telemetry that A13 emits, and A15 produces the coverage report.
OWNED_KINDS = {
    "A03": ("produces", ("threat.model", "capacity.model")),
    "A08": ("consumes", ("deploy.telemetry",)),
    "A15": ("produces", ("doc.coverage.report",)),
}

# The prompt sources that name each owning agent's kinds in their own I/O sections.
PROMPT_SOURCES = {
    "A03": "prompts/A03-architect.md",
    "A08": "prompts/A08-qa.md",
    "A15": "prompts/A15-docs.md",
}


def test_owning_agents_declare_the_handover_kinds_in_agents_json():
    table = routing_table(load_agents())
    for agent_id, (side, kinds) in OWNED_KINDS.items():
        key = "produces" if side == "produces" else "accepts"
        for kind in kinds:
            assert kind in table[agent_id][key], f"{agent_id} {side} must declare {kind}"


def test_acp_check_accepts_deploy_telemetry_from_a13_to_a08():
    data = load_agents()
    assert message_allowed(data, "A13", "A08", "deploy.telemetry") is True


def test_threat_and_capacity_models_stay_unrouted_because_their_skills_send_them_elsewhere():
    # The threat-model and capacity-model skills state that no consumer accepts these kinds as
    # a routed message type: they go to A10, A11, A13 or A01 by handover, not by ACP.
    data = load_agents()
    assert message_allowed(data, "A03", "A10", "threat.model") is False
    assert message_allowed(data, "A03", "A07", "capacity.model") is False


def test_prompt_sources_name_the_same_kinds_as_the_registry():
    for agent_id, (_side, kinds) in OWNED_KINDS.items():
        text = (ROOT / PROMPT_SOURCES[agent_id]).read_text(encoding="utf-8")
        for kind in kinds:
            assert f"`{kind}`" in text, f"{PROMPT_SOURCES[agent_id]} must name {kind}"


def test_agents_md_states_the_pinned_dag_sizes():
    roster = (ROOT / "tests" / "test_roster_routing.py").read_text(encoding="utf-8")
    pinned = dict(re.findall(r'"(cloud-native|cluster|web3)": \((\d+),', roster))
    assert pinned == {"cloud-native": "16", "cluster": "14", "web3": "15"}

    doc = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "cloud-native = 16, cluster = 14, web3 = 15" in doc
    assert "cloud-native=16, cluster=14, web3=15" in doc
    for stale in ("cloud-native=15", "cluster=12", "web3=14"):
        assert stale not in doc
