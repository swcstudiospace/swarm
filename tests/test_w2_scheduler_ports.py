"""scheduler_ports: transition table, frontier aging, dead-end defence (happy)."""
from swarm.scheduler_ports import (
    FrontierEntry, dead_end_blocked, is_legal_transition, order_frontier,
    LEGAL_TRANSITIONS,
)
from swarm.scheduler_ports import (
    HOLD_TRANSITIONS, STAGE_TRANSITIONS, VERDICT_TRANSITIONS,
    HoldKind, PhaseVerdict, WorkflowStage,
)


def test_legal_transitions_are_exhaustive_and_sane():
    assert is_legal_transition("undiscussed", "discussing")
    assert is_legal_transition("planning", "planned")
    assert is_legal_transition("verification", "passed")
    # forbidden (B3-style): no path to passed without verification
    assert not is_legal_transition("executing", "passed")
    assert not is_legal_transition("undiscussed", "done-hold")
    assert len(LEGAL_TRANSITIONS) > 20


def test_frontier_excludes_held_done_and_downstream():
    entries = [
        FrontierEntry("9", priority=5),
        FrontierEntry("14.4", priority=9, holds=("held",)),
        FrontierEntry("14.7", priority=9, upstream_done=False),
        FrontierEntry("8", verdict="passed"),
        FrontierEntry("6", stage="executing", priority=1),
    ]
    got = [e.phase_id for e in order_frontier(entries)]
    assert got == ["9", "6"]


def test_frontier_zero_slots_defers_never_drops():
    assert order_frontier([FrontierEntry("9")], free_slots=0) == []


def test_starvation_aging_promotes_waiting_phase():
    entries = [FrontierEntry("new", priority=99, waves_waited=0),
               FrontierEntry("old", priority=1, waves_waited=3)]
    assert [e.phase_id for e in order_frontier(entries)] == ["old", "new"]


def test_dead_end_blocked_requires_plan_or_ruling():
    assert dead_end_blocked("failed", has_recovery_plan=False) is True
    assert dead_end_blocked("failed", has_recovery_plan=True) is False
    assert dead_end_blocked("failed", has_recovery_plan=False, superseded_by="r1") is False
    assert dead_end_blocked("gaps_found", has_recovery_plan=False) is False

def test_namespace_tables_union_is_the_legal_table():
    assert STAGE_TRANSITIONS | VERDICT_TRANSITIONS | HOLD_TRANSITIONS == LEGAL_TRANSITIONS
    assert len(LEGAL_TRANSITIONS) == 42
    assert len(STAGE_TRANSITIONS) == 10
    assert len(VERDICT_TRANSITIONS) == 21
    assert len(HOLD_TRANSITIONS) == 11


def test_namespace_tables_are_pairwise_disjoint():
    assert not (STAGE_TRANSITIONS & VERDICT_TRANSITIONS)
    assert not (STAGE_TRANSITIONS & HOLD_TRANSITIONS)
    assert not (VERDICT_TRANSITIONS & HOLD_TRANSITIONS)


def test_namespace_tables_split_by_target_namespace():
    stages = {s.value for s in WorkflowStage}
    verdicts = {v.value for v in PhaseVerdict}
    holds = {h.value for h in HoldKind}
    assert {dst for _, dst in STAGE_TRANSITIONS} <= stages
    assert {dst for _, dst in VERDICT_TRANSITIONS} <= verdicts
    assert {dst for _, dst in HOLD_TRANSITIONS} <= holds
    # one adapter probe per table: semantics flow through the union
    assert is_legal_transition("planned", "executing")
    assert is_legal_transition("verification", "passed")
    assert is_legal_transition("executing", "blocked_hold")
