"""Tests for swarm.graph_planner: validation, waves, conflicts, makespan."""
from __future__ import annotations

import pytest

from swarm.graph_planner import (
    BlockedNode,
    Blocker,
    CycleError,
    DuplicateNodeError,
    FileConflictError,
    Frontier,
    GraphError,
    GraphHealth,
    GraphPlanner,
    TaskNode,
    TERMINAL_NODE_STATES,
    UnknownDependencyError,
    frontier,
    graph_health,
    plan_graph,
    topological_waves,
)


def test_empty_graph_yields_empty_plan() -> None:
    plan = plan_graph([])
    assert plan.waves == ()
    assert plan.assignments == {}
    assert plan.branches == {}
    assert plan.order == ()
    assert plan.makespan == 0.0


def test_single_task() -> None:
    plan = plan_graph([{"id": "only", "files": ["a.py"], "complexity": 3}])
    assert plan.waves == (("only",),)
    assert plan.makespan == 3.0
    assert plan.branches == {"only": "graph/only"}
    assignment = plan.assignments["only"]
    assert (assignment.wave, assignment.start, assignment.finish) == (0, 0.0, 3.0)
    assert assignment.branch == "graph/only"


def test_chain_is_sequential_and_makespan_sums() -> None:
    nodes = [
        {"id": "c", "dependencies": ["b"], "duration": 2},
        {"id": "a", "duration": 1},
        {"id": "b", "dependencies": ["a"], "duration": 4},
    ]
    plan = plan_graph(nodes)
    assert plan.waves == (("a",), ("b",), ("c",))
    assert plan.order == ("a", "b", "c")
    assert plan.makespan == 7.0
    assert plan.assignments["c"].start == 5.0


def test_diamond_parallel_wave_uses_max_duration() -> None:
    nodes = [
        {"id": "root", "duration": 1},
        {"id": "left", "dependencies": ["root"], "duration": 5},
        {"id": "right", "dependencies": ["root"], "duration": 2},
        {"id": "join", "dependencies": ["left", "right"], "duration": 1},
    ]
    plan = plan_graph(nodes)
    assert plan.waves == (("root",), ("left", "right"), ("join",))
    assert plan.makespan == 7.0  # 1 + max(5, 2) + 1
    assert plan.assignments["left"].start == plan.assignments["right"].start == 1.0


def test_explicit_duration_wins_over_complexity_and_default_is_one() -> None:
    plan = plan_graph([
        {"id": "a", "complexity": 9, "duration": 2},
        {"id": "b"},
    ])
    assert plan.assignments["a"].duration == 2.0
    assert plan.assignments["b"].duration == 1.0
    assert plan.makespan == 2.0  # same wave: max(2, 1)


def test_stable_ordering_regardless_of_input_order() -> None:
    forward = [{"id": name, "priority": 0} for name in ("delta", "alpha", "charlie")]
    shuffled = [forward[2], forward[0], forward[1]]
    assert plan_graph(forward).waves == plan_graph(shuffled).waves == (("alpha", "charlie", "delta"),)


def test_priority_orders_within_a_wave() -> None:
    plan = plan_graph([
        {"id": "low", "priority": 1},
        {"id": "high", "priority": 10},
        {"id": "mid", "priority": 5},
    ])
    assert plan.waves == (("high", "mid", "low"),)


def test_mapping_and_dataclass_inputs_plan_identically() -> None:
    as_dicts = [{"id": "a", "files": ["x.py"]}, {"id": "b", "dependencies": ["a"]}]
    as_nodes = [TaskNode(id="a", files=["x.py"]), TaskNode(id="b", dependencies=["a"])]
    assert plan_graph(as_dicts).waves == plan_graph(as_nodes).waves


def test_graph_planner_class_delegates() -> None:
    planner = GraphPlanner()
    nodes = [{"id": "a"}, {"id": "b", "dependencies": ["a"]}]
    assert planner.waves(nodes) == plan_graph(nodes).waves
    assert [n.id for n in planner.validate(nodes)] == ["a", "b"]


@pytest.mark.parametrize("nodes", [
    [{"id": "a", "dependencies": ["a"]}],
    [{"id": "a", "dependencies": ["b"]}, {"id": "b", "dependencies": ["a"]}],
    [{"id": "a", "dependencies": ["c"]}, {"id": "b", "dependencies": ["a"]}, {"id": "c", "dependencies": ["b"]}],
])
def test_cycles_are_refused(nodes: list[dict]) -> None:
    with pytest.raises(CycleError):
        plan_graph(nodes)


def test_unknown_dependency_is_refused() -> None:
    with pytest.raises(UnknownDependencyError, match="ghost"):
        plan_graph([{"id": "a", "dependencies": ["ghost"]}])


def test_duplicate_ids_are_refused() -> None:
    with pytest.raises(DuplicateNodeError, match="dup"):
        plan_graph([{"id": "dup"}, {"id": "dup"}])


@pytest.mark.parametrize("bad", [
    {"id": ""},
    {"id": "a", "duration": -1},
    {"id": "a", "complexity": float("inf")},
    {"id": "a", "duration": "soon"},
    {"id": "a", "files": [42]},
    {"id": "a", "dependencies": [None]},
])
def test_malformed_nodes_are_refused(bad: dict) -> None:
    with pytest.raises(GraphError):
        plan_graph([bad])


def test_overlapping_files_in_parallel_wave_are_refused() -> None:
    nodes = [
        {"id": "a", "files": ["src/shared.py"]},
        {"id": "b", "files": ["src/shared.py"]},
    ]
    with pytest.raises(FileConflictError, match="both claim"):
        plan_graph(nodes)


def test_nested_path_overlap_in_parallel_wave_is_refused() -> None:
    nodes = [
        {"id": "a", "files": ["pkg"]},
        {"id": "b", "files": ["pkg/mod.py"]},
    ]
    with pytest.raises(FileConflictError):
        topological_waves(nodes)


def test_same_file_in_sequential_waves_is_allowed() -> None:
    nodes = [
        {"id": "a", "files": ["src/shared.py"], "duration": 1},
        {"id": "b", "files": ["src/shared.py"], "dependencies": ["a"], "duration": 1},
    ]
    assert plan_graph(nodes).makespan == 2.0


def test_disjoint_files_in_parallel_wave_are_allowed() -> None:
    nodes = [
        {"id": "a", "files": ["src/a.py"]},
        {"id": "b", "files": ["src/b.py"]},
        {"id": "c"},  # a node claiming no files never conflicts
    ]
    assert plan_graph(nodes).waves == (("a", "b", "c"),)


def test_branch_names_are_unique_and_slugified() -> None:
    plan = plan_graph([{"id": "add login form"}, {"id": "add/login"}])
    assert set(plan.branches.values()) == {"graph/add-login-form", "graph/add-login"}
    assert len(set(plan.branches.values())) == 2


@pytest.mark.parametrize("node", [
    TaskNode(id="a", complexity=float("nan")),
    TaskNode(id="a", complexity=float("inf")),
    TaskNode(id="a", complexity=-1.0),
    TaskNode(id="a", duration=float("inf")),
    TaskNode(id="a", duration=-1.0),
    TaskNode(id="a", complexity=True),
    TaskNode(id="  "),
])
def test_tasknode_invalid_types_are_refused_at_plan_time(node: TaskNode) -> None:
    # Direct TaskNode construction bypasses mapping coercion; the planner
    # must still refuse invalid numeric/id invariants (no NaN/inf leaks).
    with pytest.raises(GraphError):
        plan_graph([node])


def test_tasknode_invalid_priority_type_is_refused_at_plan_time() -> None:
    with pytest.raises(GraphError):
        plan_graph([TaskNode(id="a", priority="high")])  # type: ignore[arg-type]


def test_disconnected_components_plan_as_separate_wave_zero() -> None:
    plan = plan_graph([
        {"id": "solo-a"},
        {"id": "solo-b"},
        {"id": "root"}, {"id": "child", "dependencies": ["root"]},
    ])
    # Every component is placed; dep-less nodes share wave 0.
    assert plan.waves[0] == ("root", "solo-a", "solo-b")
    assert plan.waves[1] == ("child",)


def test_sequential_fallback_flattens_waves_with_same_order() -> None:
    nodes = [
        {"id": "start"},
        {"id": "n1", "dependencies": ["start"]},
        {"id": "n2", "dependencies": ["start"]},
        {"id": "last", "dependencies": ["n1", "n2"]},
    ]
    plan = plan_graph(nodes)
    sequential_makespan = sum(a.duration for a in plan.assignments.values())
    assert plan.order == tuple(n for wave in plan.waves for n in wave)
    # Flattened singletons preserve order and cost the sum (CW1 §7 fallback).
    assert sequential_makespan >= plan.makespan


# --- frontier / graph_health (E10) ---


def test_frontier_empty_graph() -> None:
    assert frontier([]) == Frontier(ready=(), blocked=(), terminal=())
    assert graph_health([]) == GraphHealth(total=0, ready_count=0, blocked_count=0, terminal_count=0)


def test_frontier_no_deps_are_ready() -> None:
    result = frontier([{"id": "b"}, {"id": "a"}])
    assert result.ready == ("a", "b")
    assert result.blocked == ()
    assert result.terminal == ()


def test_frontier_chain_blocked_with_named_blocker_state() -> None:
    nodes = [
        {"id": "a"},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["b"]},
    ]
    result = frontier(nodes, {"a": "in_progress"})
    assert result.ready == ("a",)
    assert result.blocked == (
        BlockedNode(node_id="b", blockers=(Blocker(node_id="a", state="in_progress"),)),
        BlockedNode(node_id="c", blockers=(Blocker(node_id="b", state="queued"),)),
    )
    assert result.terminal == ()


def test_frontier_terminal_dep_unblocks() -> None:
    nodes = [{"id": "a"}, {"id": "b", "dependencies": ["a"]}]
    result = frontier(nodes, {"a": "succeeded"})
    assert result.terminal == ("a",)
    assert result.ready == ("b",)
    assert result.blocked == ()


def test_frontier_unknown_state_is_non_terminal() -> None:
    nodes = [{"id": "a"}, {"id": "b", "dependencies": ["a"]}]
    result = frontier(nodes, {"a": "mystery-state"})
    assert result.terminal == ()
    assert result.ready == ("a",)
    assert result.blocked == (
        BlockedNode(node_id="b", blockers=(Blocker(node_id="a", state="mystery-state"),)),
    )


def test_frontier_state_case_and_whitespace_normalised() -> None:
    nodes = [
        {"id": "a"},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["b"]},
    ]
    result = frontier(nodes, {"a": "  SUCCEEDED ", "b": " Running "})
    assert result.terminal == ("a",)
    assert result.ready == ("b",)
    assert result.blocked == (
        BlockedNode(node_id="c", blockers=(Blocker(node_id="b", state="running"),)),
    )


def test_terminal_states_union_rust_and_substrate_words() -> None:
    assert {
        "succeeded", "failed", "cancelled", "timed_out", "skipped",
        "complete", "completed", "done", "shipped", "passed", "verified",
    } == TERMINAL_NODE_STATES
    # Every listed word classifies its node terminal (and unblocks dependents).
    for word in sorted(TERMINAL_NODE_STATES):
        result = frontier(
            [{"id": "a"}, {"id": "b", "dependencies": ["a"]}], {"a": word}
        )
        assert result.terminal == ("a",), word
        assert result.ready == ("b",), word


def test_frontier_ordering_ready_by_sort_key_blocked_terminal_by_id() -> None:
    nodes = [
        {"id": "low", "priority": 0},
        {"id": "high", "priority": 10},
        {"id": "mid", "priority": 5},
        {"id": "z-term"},
        {"id": "a-term"},
        {"id": "dep1"},
        {"id": "dep2"},
        {"id": "m-blocked", "dependencies": ["dep2", "dep1"]},
        {"id": "a-blocked", "dependencies": ["dep1"]},
    ]
    states = {"z-term": "done", "a-term": "failed", "dep1": "running", "dep2": "queued"}
    result = frontier(nodes, states)
    # Ready uses _sort_key: priority desc, then id (dep1/dep2/low all priority 0).
    assert result.ready == ("high", "mid", "dep1", "dep2", "low")
    assert result.terminal == ("a-term", "z-term")
    assert [b.node_id for b in result.blocked] == ["a-blocked", "m-blocked"]
    # Blockers stay in dependency order, not sorted.
    m_blocked = result.blocked[1]
    assert [bl.node_id for bl in m_blocked.blockers] == ["dep2", "dep1"]


def test_frontier_every_node_classified_exactly_once() -> None:
    nodes = [
        {"id": "a"},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["b"]},
        {"id": "d"},
    ]
    result = frontier(nodes, {"a": "passed", "d": "cancelled"})
    classified = list(result.ready) + [b.node_id for b in result.blocked] + list(result.terminal)
    assert sorted(classified) == ["a", "b", "c", "d"]
    assert len(classified) == len(set(classified))


def test_graph_health_invariant_and_counts() -> None:
    nodes = [
        {"id": "a"},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["b"]},
        {"id": "d"},
    ]
    health = graph_health(nodes, {"a": "done", "d": "timed_out"})
    assert health == GraphHealth(total=4, ready_count=1, blocked_count=1, terminal_count=2)
    assert health.ready_count + health.blocked_count + health.terminal_count == health.total


def test_frontier_and_health_refuse_duplicates_and_unknown_deps_unchanged() -> None:
    with pytest.raises(DuplicateNodeError, match="dup"):
        frontier([{"id": "dup"}, {"id": "dup"}])
    with pytest.raises(DuplicateNodeError, match="dup"):
        graph_health([{"id": "dup"}, {"id": "dup"}])
    with pytest.raises(UnknownDependencyError, match="ghost"):
        frontier([{"id": "a", "dependencies": ["ghost"]}])
    with pytest.raises(UnknownDependencyError, match="ghost"):
        graph_health([{"id": "a", "dependencies": ["ghost"]}])


def test_graph_planner_frontier_and_health_delegate() -> None:
    planner = GraphPlanner()
    nodes = [{"id": "a"}, {"id": "b", "dependencies": ["a"]}]
    states = {"a": "verified"}
    assert planner.frontier(nodes, states) == frontier(nodes, states)
    assert planner.graph_health(nodes, states) == graph_health(nodes, states)
    assert planner.frontier(nodes) == frontier(nodes)


# --- review round 1: frontier cycles, empty native call, pure-Python ---


def test_frontier_cycle_among_non_terminal_classifies_as_blocked() -> None:
    nodes = [
        {"id": "a", "dependencies": ["b"]},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["a"]},
        {"id": "d"},
    ]
    result = frontier(nodes)
    assert result.ready == ("d",)
    assert result.blocked == (
        BlockedNode(node_id="a", blockers=(Blocker(node_id="b", state="queued"),)),
        BlockedNode(node_id="b", blockers=(Blocker(node_id="a", state="queued"),)),
        BlockedNode(node_id="c", blockers=(Blocker(node_id="a", state="queued"),)),
    )
    assert result.terminal == ()
    assert graph_health(nodes) == GraphHealth(total=4, ready_count=1, blocked_count=3, terminal_count=0)
    # A cycle through a terminal node classifies normally.
    through_terminal = frontier(
        [{"id": "x", "dependencies": ["y"]}, {"id": "y", "dependencies": ["x"]}],
        {"y": "done"},
    )
    assert through_terminal.ready == ("x",) and through_terminal.terminal == ("y",)


def test_empty_and_all_terminal_skip_native(monkeypatch: pytest.MonkeyPatch) -> None:
    import swarm.graph_planner as gp

    def _boom():  # native binding must not be consulted for empty input
        raise AssertionError("native consulted for empty graph")

    monkeypatch.setattr(gp, "_native_module", _boom)
    assert plan_graph([]).waves == ()
    assert frontier([]) == Frontier(ready=(), blocked=(), terminal=())
    assert frontier([{"id": "a"}], {"a": "done"}).terminal == ("a",)


def test_pure_python_fallback_without_native(monkeypatch: pytest.MonkeyPatch) -> None:
    import swarm.graph_planner as gp

    monkeypatch.setattr(gp, "_native_module", lambda: None)
    nodes = [
        {"id": "c", "dependencies": ["b"], "duration": 2},
        {"id": "a", "duration": 1},
        {"id": "b", "dependencies": ["a"], "duration": 4},
    ]
    plan = plan_graph(nodes)
    assert plan.waves == (("a",), ("b",), ("c",)) and plan.makespan == 7.0
    assert frontier(nodes, {"a": "running"}).ready == ("a",)
    with pytest.raises(CycleError):
        plan_graph([{"id": "a", "dependencies": ["b"]}, {"id": "b", "dependencies": ["a"]}])
