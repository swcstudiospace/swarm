"""Integration tests across layers (surviving surface after U23).

The legacy orchestrator decomposer/pool package and the standalone
Rust crate were deleted in U23 (HITL-02). Decomposition/frontier
now live in ``swarm/graph_planner.py`` (U24/U25 native-compute seam)
and error classification in ``swarm/errors.py`` — the module the
legacy pool said it ported. These tests pin the cross-layer contract
on that surviving surface:

- plan_graph: decompose a task graph into waves/order (chain, diamond)
- frontier/graph_health: ready vs blocked vs terminal partition
- classify: exception -> SwarmError taxonomy codes (error propagation
  with no silent loss, as the retired pool's classify_error asserted)

Refs: docs/usage.md (superseded), swarm/graph_planner.py,
swarm/errors.py, crates/concurrency (via swarm._native).

Run: SWARM_PURE_PYTHON=1 python -m pytest tests/integration_test.py -q --tb=line
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# pure for swarm
os.environ.setdefault("SWARM_PURE_PYTHON", "1")

from swarm.errors import ErrorCode, SwarmError, classify  # noqa: E402
from swarm.graph_planner import frontier, graph_health, plan_graph  # noqa: E402


def test_plan_to_frontier_workflow():
    """Graph plans into dependency waves; frontier partitions by state."""
    nodes = [
        {"id": "a"},
        {"id": "left", "dependencies": ["a"]},
        {"id": "right", "dependencies": ["a"]},
        {"id": "z", "dependencies": ["left", "right"]},
    ]
    plan = plan_graph(nodes)
    assert plan.waves == (("a",), ("left", "right"), ("z",))
    assert plan.order == ("a", "left", "right", "z")

    # 'a' terminal -> its dependents become ready; 'z' stays blocked.
    result = frontier(nodes, states={"a": "done"})
    assert result.terminal == ("a",)
    assert result.ready == ("left", "right")
    assert [b.node_id for b in result.blocked] == ["z"]
    assert [b.node_id for b in result.blocked[0].blockers] == ["left", "right"]

    health = graph_health(nodes, states={"a": "done"})
    assert (health.total, health.ready_count, health.blocked_count, health.terminal_count) == (4, 2, 1, 1)


def test_chain_frontier_blocks_dependents_until_deps_clear():
    nodes = [{"id": "a"}, {"id": "b", "dependencies": ["a"]}, {"id": "c", "dependencies": ["b"]}]
    result = frontier(nodes)
    assert result.ready == ("a",)
    assert result.terminal == ()
    assert [b.node_id for b in result.blocked] == ["b", "c"]
    assert result.blocked[0].blockers[0].node_id == "a"
    assert result.blocked[0].blockers[0].state == "queued"


def test_error_classification_taxonomy():
    """classify maps exceptions onto SwarmError codes; none are lost."""
    assert classify(ValueError("bad")) == ErrorCode.E_INPUT
    assert classify(KeyError("k")) == ErrorCode.E_INPUT
    assert classify(TimeoutError("t")) == ErrorCode.E_TIMEOUT
    assert classify(SwarmError(ErrorCode.E_POLICY, "p")) == ErrorCode.E_POLICY
    assert classify(OSError("net")) == ErrorCode.E_DEP
    assert classify(ConnectionError("down")) == ErrorCode.E_DEP
    assert classify(RuntimeError("x")) == ErrorCode.E_INTERNAL
    # SwarmError round-trips its code and message.
    err = SwarmError(ErrorCode.E_CAPACITY, "full")
    assert err.code == ErrorCode.E_CAPACITY
    assert "full" in str(err)
    assert err.to_dict()["code"] == "E-CAPACITY"


def test_usage_note_does_not_claim_graph_planner_replaces_pool():
    """U23 deleted the pool with no drop-in replacement; docs must say so."""
    import swarm.graph_planner as gp

    assert not hasattr(gp, "OrchestrationPool")
    assert not hasattr(gp, "TaskDecomposer")
    banner = (ROOT / "docs" / "usage.md").read_text(encoding="utf-8").splitlines()[2]
    assert "no drop-in replacement" in banner
    assert "OrchestrationPool" in banner and "classify_error" in banner
    assert "swarm.errors.classify" in banner


if __name__ == "__main__":
    import pytest as _p

    sys.exit(_p.main([__file__, "-q", "--tb=line"]))
