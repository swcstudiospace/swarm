"""U7 (FSM-CORE): Ultrathink node-kind mapping yields verdict-bearing phases.

Proves the G2 predicate: a fixture Ultrathink graph covering every mapped
node-kind compiles to phases with the pinned phase-kinds and verdict slots,
an unknown kind is refused loudly, and compilation is deterministic.
Also pins the negative control: kindless existing inputs and the
graph_planner/graph_mirror path behave as before.
"""
from __future__ import annotations

import pytest

from swarm.errors import SwarmError
from swarm.graph_compiler import NODE_KIND_TO_PHASE_KIND, compile_graph
from swarm.scheduler_ports import PhaseVerdict, WorkflowStage

KINDS = ["understand", "compare", "decompose", "generate", "refine", "critique", "synthesize"]


def _fixture() -> dict:
    nodes = []
    prev = None
    for i, kind in enumerate(KINDS, 1):
        nodes.append({"id": f"n{i}", "kind": kind, "depends_on": [prev] if prev else []})
        prev = f"n{i}"
    return {"graph_id": "ut-u7", "nodes": nodes}


def test_mapping_covers_seven_kinds_with_workflow_stage_values():
    assert set(NODE_KIND_TO_PHASE_KIND) == set(KINDS)
    assert set(NODE_KIND_TO_PHASE_KIND.values()) <= {s.value for s in WorkflowStage}
    assert NODE_KIND_TO_PHASE_KIND == {
        "understand": "discussing",
        "compare": "discussing",
        "decompose": "planning",
        "generate": "executing",
        "refine": "executing",
        "critique": "verification",
        "synthesize": "planned",
    }


def test_compile_yields_verdict_bearing_phases():
    record = compile_graph(_fixture(), origin="ultrathink")
    phases = record["phases"]
    assert [p["id"] for p in phases] == [f"n{i}" for i in range(1, 8)]
    assert [p["kind"] for p in phases] == KINDS
    assert [p["phase_kind"] for p in phases] == [NODE_KIND_TO_PHASE_KIND[k] for k in KINDS]
    allowed = [v.value for v in PhaseVerdict]
    for phase in phases:
        assert phase["verdict"] == PhaseVerdict.UNVERIFIED.value
        assert phase["allowed_verdicts"] == allowed
        assert "passed" in phase["allowed_verdicts"]
    assert phases[0]["depends_on"] == []
    assert phases[1]["depends_on"] == ["n1"]


def test_unknown_kind_refused_loudly():
    doc = {"nodes": [{"id": "n1", "kind": "explore", "depends_on": []}]}
    with pytest.raises(SwarmError) as ei:
        compile_graph(doc, origin="ultrathink")
    msg = str(ei.value)
    assert "graph-unknown-node-kind" in msg
    assert "n1" in msg and "explore" in msg


def test_compile_twice_identical_and_dep_order_insensitive():
    a = compile_graph(_fixture(), origin="ultrathink")
    b = compile_graph(_fixture(), origin="ultrathink")
    assert a == b
    shuffled = {"graph_id": "ut-u7", "nodes": [
        {"id": "n2", "kind": "compare", "depends_on": ["n1"]},
        {"id": "n1", "kind": "understand", "depends_on": []},
    ]}
    record = compile_graph(shuffled, origin="ultrathink")
    assert [p["id"] for p in record["phases"]] == ["n1", "n2"]


def test_kindless_existing_inputs_unchanged_with_default_phase():
    record = compile_graph([{"id": "a", "depends_on": []}, {"id": "b", "depends_on": ["a"]}])
    assert record["nodes"] == ["a", "b"]
    assert record["waves"] == [["a"], ["b"]]
    assert [p["phase_kind"] for p in record["phases"]] == ["undiscussed", "undiscussed"]
    assert [p["kind"] for p in record["phases"]] == [None, None]
    assert all(p["verdict"] == "unverified" for p in record["phases"])


@pytest.mark.parametrize("key", ["deps", "after", "dependencies"])
def test_phase_depends_on_normalises_alternative_dep_keys(key):
    record = compile_graph([{"id": "a"}, {"id": "b", key: ["a"]}])
    phases = {p["id"]: p for p in record["phases"]}
    assert phases["a"]["depends_on"] == []
    assert phases["b"]["depends_on"] == ["a"]


def test_digest_covers_node_kinds():
    base = {"id": "n1", "depends_on": []}
    critique = compile_graph([{**base, "kind": "critique"}])
    generate = compile_graph([{**base, "kind": "generate"}])
    kindless = compile_graph([base])
    assert critique["digest"] != generate["digest"]
    assert critique["digest"] != kindless["digest"]
    # Kinds mapping to the same phase_kind still digest differently.
    understand = compile_graph([{**base, "kind": "understand"}])
    compare = compile_graph([{**base, "kind": "compare"}])
    assert understand["digest"] != compare["digest"]


@pytest.mark.parametrize(
    "bad", [None, 42, "n1", (t for t in [{"id": "a"}]), [42]]
)
def test_malformed_sources_refuse_with_typed_bad_shape(bad):
    with pytest.raises(SwarmError) as ei:
        compile_graph(bad)
    assert "graph-bad-shape" in str(ei.value)


def test_planner_and_mirror_negative_control():
    from swarm.graph_mirror import python_graph_order
    from swarm.graph_planner import plan_graph

    plan = plan_graph([{"id": "a"}, {"id": "b", "dependencies": ["a"]}])
    assert list(plan.order) == ["a", "b"]
    assert python_graph_order(["a", "b"], [("a", "b")]) == ["a", "b"]
