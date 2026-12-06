"""SW-2: the shared DAG compiler — one validate/schedule path for
Swarm-native task lists, Ultrathink uplift documents, Realm session
graph documents and GSD PLAN.md files, with typed refusals."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm.errors import SwarmError
from swarm.graph_compiler import compile_graph, compile_plan_md

FIXTURE = Path(__file__).parent / "fixtures" / "ultrathink_uplift_graph.json"


def test_native_task_list_compiles():
    record = compile_graph([
        {"id": "a", "depends_on": []},
        {"id": "b", "depends_on": ["a"]},
        {"id": "c", "depends_on": ["a"]},
        {"id": "d", "depends_on": ["b", "c"]},
    ])
    assert record["origin"] == "swarm"
    assert record["waves"] == [["a"], ["b", "c"], ["d"]]
    assert record["nodes"] == ["a", "b", "c", "d"]
    assert len(record["digest"]) == 64


def test_ultrathink_uplift_fixture_compiles_with_waves():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record = compile_graph(doc, origin="ultrathink")
    assert record["graph_id"] == "fsm-program-swarm-uplift"
    assert record["waves"] == [
        ["SW-1"],
        ["SW-2", "SW-8", "SW-6", "SW-7"],
        ["SW-4", "SW-3"],
        ["SW-5"],
        ["SW-9"],
        ["SW-10"],
    ]


def test_realm_session_document_compiles():
    record = compile_graph(
        {"graph_id": "realm-session-1",
         "tasks": [{"id": "boot", "depends_on": []},
                   {"id": "work", "depends_on": ["boot"]}]},
        origin="realm")
    assert record["origin"] == "realm"
    assert record["waves"] == [["boot"], ["work"]]


def test_plan_md_compiles_to_a_chain():
    plan = """# Example plan

## Step U1 — Scope
Do the first thing.

## Step U2 — Build
Do the second thing.

## Step U3 — Verify
Check it.
"""
    record = compile_plan_md(plan)
    assert record["origin"] == "gsd"
    assert record["waves"] == [["U1"], ["U2"], ["U3"]]


def test_refusals_are_typed():
    with pytest.raises(SwarmError) as ei:
        compile_graph([{"id": "a"}, {"id": "a"}])
    assert "graph-duplicate-id" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        compile_graph([{"id": "a", "depends_on": ["ghost"]}])
    assert "graph-dangling-ref" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        compile_graph([{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}])
    assert "graph-cycle" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        compile_graph({"surprise": []})
    assert "graph-bad-shape" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        compile_graph({"nodes": [{"depends_on": []}]})
    assert "graph-bad-shape" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        compile_plan_md("# A plan with no steps\n\nJust prose.\n")
    assert "graph-bad-shape" in str(ei.value)


def test_digest_is_stable_and_dep_order_insensitive():
    a = compile_graph([{"id": "x", "depends_on": []}, {"id": "y", "depends_on": ["x"]}])
    b = compile_graph({"nodes": [{"id": "x"}, {"id": "y", "deps": ["x"]}]})
    assert a["digest"] == b["digest"]


def test_native_lists_keep_oracle_semantics():
    # The native path delegates to graph_intake uninterpreted: a string
    # depends_on iterates elementwise there (the parity-pinned oracle
    # behaviour the Rust plan_derive mirrors), so 'not-a-list' puts
    # 'a' in task a's deps and the refusal is the self-loop one.
    with pytest.raises(SwarmError) as ei:
        compile_graph([{"id": "a", "depends_on": "not-a-list"}])
    assert "graph-self-loop" in str(ei.value)
