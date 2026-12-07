"""SP-3 tests: ultrathink (Graph-of-Thought) profile.

Loaded by file path to avoid package races with parallel lanes
creating swarm/profiles/__init__.py.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ultrathink_profile", ROOT / "swarm" / "profiles" / "ultrathink.py")
assert SPEC is not None and SPEC.loader is not None
ultra = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ultra
SPEC.loader.exec_module(ultra)  # type: ignore[union-attr]


def _dag() -> list[ultra.UpliftNode]:
    return [
        ultra.UpliftNode("root", cot_fan_out=2, query="plan"),
        ultra.UpliftNode("decide", depends_on=("root",), wait_kind="decision", query="choose"),
        ultra.UpliftNode("htil", depends_on=("root",), wait_kind="htil", item_id="ti-1", query="ask"),
        ultra.UpliftNode("budget", depends_on=("root",), token_budget=10, estimated_tokens=99, query="big"),
        ultra.UpliftNode("sibling", query="alone"),
    ]


def test_states_are_exactly_the_contracted_seven() -> None:
    assert set(ultra.STATES) == {
        "NODE_PLANNED",
        "NODE_SUBWAVE_FANNED_OUT",
        "NODE_WAITING_ON_DECISION",
        "NODE_WAITING_ON_HTIL",
        "NODE_RECALLING",
        "NODE_BUDGET_EXCEEDED_AS_TRANSITION",
        "NODE_COMPLETED",
    }


def test_decision_wait_and_budget_are_ordinary_states_sibling_completes() -> None:
    result = ultra.execute_uplift_dag(_dag())
    states = result.states()
    # Decision-wait and budget excess appear as ordinary trace states.
    assert "NODE_WAITING_ON_DECISION" in states
    assert "NODE_BUDGET_EXCEEDED_AS_TRANSITION" in states
    # Sibling completes while another node waits (final states).
    assert result.final_states["sibling"] is ultra.NodeState.NODE_COMPLETED
    assert result.final_states["decide"] is ultra.NodeState.NODE_WAITING_ON_DECISION
    assert result.final_states["budget"] is ultra.NodeState.NODE_BUDGET_EXCEEDED_AS_TRANSITION
    # Sibling's completion is not ordered after the waiting node's resolution
    # (there is none): it completes in the same walk.
    sibling_seq = [e.seq for e in result.events_for("sibling") if e.state.value == "NODE_COMPLETED"][0]
    assert sibling_seq > [e.seq for e in result.events_for("decide")][0]


def test_fan_out_subwave_recorded_before_recall() -> None:
    result = ultra.execute_uplift_dag(_dag())
    assert result.subwaves["root"] == ("root:cot-0", "root:cot-1")
    root_states = [e.state.value for e in result.events_for("root")]
    assert root_states.index("NODE_SUBWAVE_FANNED_OUT") < root_states.index("NODE_RECALLING")
    assert result.final_states["root"] is ultra.NodeState.NODE_COMPLETED


def test_recall_pack_carries_per_plane_provenance() -> None:
    result = ultra.execute_uplift_dag(
        _dag(), local_items={"sibling": [{"id": "x1"}]}
    )
    pack = result.recall_packs["sibling"]
    assert pack.items == ({"id": "x1"},)
    assert pack.provenance["embedding_plane"] == pack.embedding_plane
    assert pack.provenance["source"] in {"embedding_reach", "local-fallback"}
    assert isinstance(pack.provenance["local_fallback"], bool)
    assert pack.provenance["local_fallback"] == (pack.provenance["source"] == "local-fallback")
    # Per-plane provenance: every plane named in the state map has an entry.
    for plane, entry in pack.provenance["per_plane"].items():
        assert set(entry) == {"state", "serving", "down"}
        assert entry["serving"] == (plane == pack.embedding_plane)
    # When planes are named at all, per-plane covers them.
    for plane in pack.provenance["plane_states"]:
        assert plane in pack.provenance["per_plane"]
    # Recall event detail carries the same provenance.
    recall = [e for e in result.events_for("sibling") if e.state.value == "NODE_RECALLING"][0]
    assert recall.detail["embedding_plane"] == pack.embedding_plane
    assert recall.detail["provenance"]["per_plane"] == pack.provenance["per_plane"]


def test_answered_waits_complete_unanswered_stay_waiting() -> None:
    result = ultra.execute_uplift_dag(_dag(), answers={"decide": "option-2"})
    assert result.final_states["decide"] is ultra.NodeState.NODE_COMPLETED
    decide_states = [e.state.value for e in result.events_for("decide")]
    assert decide_states.index("NODE_WAITING_ON_DECISION") < decide_states.index("NODE_COMPLETED")
    # HTIL branch still waiting, unaffected.
    assert result.final_states["htil"] is ultra.NodeState.NODE_WAITING_ON_HTIL


def test_htil_wait_is_named_sb4_stub_with_bus_wait_shape() -> None:
    result = ultra.execute_uplift_dag(_dag())
    wait = [e for e in result.events_for("htil") if e.state.value == "NODE_WAITING_ON_HTIL"][0]
    assert wait.detail["stub"] is True
    assert "SB-4" in wait.detail["sb4"]
    assert wait.detail["bus_wait"] == {"item_id": "ti-1", "project": "ultrathink", "sla_class": "standard"}


def test_budget_excess_is_not_an_exception_and_skips_recall() -> None:
    result = ultra.execute_uplift_dag(_dag())
    budget_states = [e.state.value for e in result.events_for("budget")]
    assert budget_states == ["NODE_PLANNED", "NODE_BUDGET_EXCEEDED_AS_TRANSITION"]
    assert "budget" not in result.recall_packs


def test_trace_records_use_loop_trace_shape() -> None:
    result = ultra.execute_uplift_dag(_dag(), answers={"decide": "ok"})
    records = result.trace_records_for("decide")
    assert [r["state"] for r in records] == [
        "NODE_PLANNED", "NODE_RECALLING", "NODE_WAITING_ON_DECISION", "NODE_COMPLETED",
    ]
    assert all(isinstance(r["seq"], int) and r["origin"] == "ultrathink-profile" for r in records)
    assert [r["seq"] for r in records] == sorted(r["seq"] for r in records)


def test_bad_input_raises_value_error() -> None:
    with pytest.raises(ValueError):
        ultra.execute_uplift_dag([ultra.UpliftNode("a", depends_on=("missing",))])
    with pytest.raises(ValueError):
        ultra.execute_uplift_dag([ultra.UpliftNode("a", depends_on=("b",)), ultra.UpliftNode("b", depends_on=("a",))])
    with pytest.raises(ValueError):
        ultra.execute_uplift_dag([ultra.UpliftNode("a", wait_kind="bogus")])
