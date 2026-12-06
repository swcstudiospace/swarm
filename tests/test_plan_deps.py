"""X9 plan compilation: stated dependencies, ambiguity report, criteria capture.

compile_plan_md keeps the chain default; marker lines in a step's own
section (``after`` | ``depends on`` | ``depends_on`` | ``dependencies`` |
``deps`` | ``dep``) replace the chain edge for that step only. Unknown
refs refuse with ``graph-ambiguity`` (never a guessed edge); acceptance
lines and gate refs land in ``record["criteria"]``.
"""
from __future__ import annotations

import pytest

from swarm.errors import SwarmError
from swarm.graph_compiler import compile_plan_md

STATED_PLAN = """# Example plan

## Step U1 — Scope
Do the first thing.

## Step U2 — Build
Do the second thing.

## Step U3 — Verify
Depends on Step U1
Check it.

## Step U4 — Ship
- deps: U1, U3
Ship it.
"""

AMBIGUOUS_PLAN = """# Example plan

## Step U1 — Scope
Do the first thing.

## Step U2 — Build
after U9
Do the second thing.
"""

CRITERIA_PLAN = """# Example plan

## Step U1 — Scope
- [ ] the scope is written down
AC: out of scope is listed too
Gate: QA
Do the first thing.

## Step U2 — Build
Nothing to prove.
"""

CHAIN_PLAN = """# Example plan

## Step U1 — Scope
Do the first thing.

## Step U2 — Build
Do the second thing.

## Step U3 — Verify
Check it.
"""


def test_stated_deps_compile_to_the_stated_dag_not_the_chain():
    record = compile_plan_md(STATED_PLAN)
    # Chain would be [[U1], [U2], [U3], [U4]]; stated edges rewire U3 and U4.
    assert record["waves"] == [["U1"], ["U2", "U3"], ["U4"]]
    assert record["stated_deps"] == {"U3": ["U1"], "U4": ["U1", "U3"]}


def test_ambiguous_ref_refuses_with_named_steps_report():
    with pytest.raises(SwarmError) as excinfo:
        compile_plan_md(AMBIGUOUS_PLAN)
    message = str(excinfo.value)
    assert "graph-ambiguity" in message
    assert "U2" in message
    assert "U9" in message


def test_criteria_and_gate_refs_land_in_the_record():
    record = compile_plan_md(CRITERIA_PLAN)
    assert record["waves"] == [["U1"], ["U2"]]
    criteria = record["criteria"]
    assert "the scope is written down" in criteria["U1"]["text"]
    assert "out of scope is listed too" in criteria["U1"]["text"]
    assert criteria["U1"]["gates"] == ["QA"]
    assert criteria["U2"] == {"text": "", "gates": []}


def test_chain_default_unchanged_when_the_plan_states_nothing():
    record = compile_plan_md(CHAIN_PLAN)
    assert record["waves"] == [["U1"], ["U2"], ["U3"]]
    assert record["stated_deps"] == {}
    assert all(entry == {"text": "", "gates": []} for entry in record["criteria"].values())
