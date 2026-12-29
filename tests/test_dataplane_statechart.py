"""CF-SWARM-01 (statechart) and CF-SWARM-02 (phase regions)."""
from __future__ import annotations

import pytest

from dataplane_harness import CLAIMED, HUMAN, PLANNED, add_task, open_plane
from swarm.dataplane import phase_regions, statechart
from swarm.dataplane.core import Actor
from swarm.errors import SwarmError
from swarm.lifecycle import RunState
from swarm.phase_state_store import PhaseStateStore


def test_given_a_task_waiting_on_a_dependency_when_the_run_projection_is_read_then_it_reports_the_same_superstate(tmp_path):
    """Given a task waiting on a dependency, when the run projection is read, then it reports the same superstate as the task chart."""
    plane = open_plane(tmp_path)
    add_task(plane.store, "dep", *PLANNED)
    add_task(plane.store, "work", *PLANNED, depends_on=["dep"])
    snapshot = statechart.project(plane.store, "work")
    assert snapshot.run_state is RunState.WAITING_DEPENDENCY
    assert snapshot.wait_reason is not None and snapshot.wait_reason.blocking == ("dep",)
    assert snapshot.superstate == statechart.RUN_SUPERSTATE[snapshot.run_state] == "waiting"


def test_given_two_workers_send_claim_for_one_revision_when_both_are_folded_then_one_is_applied(tmp_path):
    """Given two workers send CLAIM for one revision, when both are folded, then one is applied and the other is refused as stale."""
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    revision = statechart.revision_of(plane.store, "work")
    first = statechart.send(plane, "work", "CLAIM", actor=Actor("A05"), revision=revision)
    with pytest.raises(SwarmError, match="stale"):
        statechart.send(plane, "work", "CLAIM", actor=Actor("A06"), revision=revision)
    assert first.state == "CLAIMED" and plane.store.get("work")["assigned_to"] == "A05"
    with pytest.raises(SwarmError, match="lane lease"):
        statechart.send(plane, "work", "START", actor=Actor("A06"), revision=first.revision)


def test_given_the_chart_and_table_disagree_when_shadow_mode_runs_then_a_divergence_is_recorded(tmp_path):
    """Given the chart and table disagree, when shadow mode runs, then a divergence is recorded and the table result stands."""
    plane = open_plane(tmp_path)
    statechart.start(plane, actor=HUMAN, min_transitions=1)
    add_task(plane.store, "dep", *PLANNED)
    add_task(plane.store, "work", *CLAIMED, depends_on=["dep"])  # the table accepts a lease on a waiting task
    record = statechart.fold(plane)
    assert record.state == "diverged"
    assert [d["task_id"] for d in record.data["divergences"]] == ["work"]
    assert plane.store.get("work")["state"] == "CLAIMED"
    with pytest.raises(SwarmError, match="still diverges"):
        statechart.replay(plane, actor=HUMAN)


def test_enforcement_needs_a_human_and_then_refuses_what_the_chart_does_not_accept(tmp_path):
    plane = open_plane(tmp_path)
    statechart.start(plane, actor=HUMAN, min_transitions=1)
    add_task(plane.store, "dep", *PLANNED)
    add_task(plane.store, "work", *PLANNED, depends_on=["dep"])
    assert statechart.fold(plane).state == "equivalent"
    with pytest.raises(SwarmError, match="human"):
        statechart.enable(plane, actor=Actor("A01"))
    statechart.enable(plane, actor=HUMAN)
    with pytest.raises(SwarmError, match="chart refuses"):
        plane.store.transition("work", "CLAIMED")
    assert plane.store.get("work")["state"] == "PLANNED"


def _phase_in(plane, stage: str) -> PhaseStateStore:
    phases = PhaseStateStore(plane.store.path)
    for step in ("discussing", "discussed", "planning", "planned", "executing", "verification"):
        phases.transition_phase("1", step, correlation_id="run-1")
        if step == stage:
            break
    return phases


def test_given_a_phase_held_during_verification_when_it_is_released_then_verification_resumes(tmp_path):
    """Given a phase held during verification, when it is released, then verification resumes and not execution."""
    plane = open_plane(tmp_path)
    phases = _phase_in(plane, "verification")
    phase_regions.hold(plane, "1", actor=Actor("A09"), delivery_id="d1")
    with pytest.raises(SwarmError, match="held"):
        phases.transition_phase("1", "blocked_hold", correlation_id="run-1")
    with pytest.raises(SwarmError, match="placed the hold"):
        phase_regions.release(plane, "1", actor=Actor("A05"), delivery_id="d2")
    released = phase_regions.release(plane, "1", actor=Actor("A09"), delivery_id="d3")
    assert (released.stage, released.hold) == ("verification", "running")
    assert plane.history("CF-SWARM-02", "1") == [("running", "held"), ("held", "resumed"), ("resumed", "running")]


def test_given_a_verdict_arrives_while_the_phase_is_held_when_it_is_applied_then_the_stage_does_not_move(tmp_path):
    """Given a verdict arrives while the phase is held, when it is applied, then the verdict region updates and the stage does not move."""
    plane = open_plane(tmp_path)
    _phase_in(plane, "verification")
    phase_regions.hold(plane, "1", actor=HUMAN, delivery_id="d1")
    regions = phase_regions.apply_verdict(plane, "1", "gaps_found", correlation_id="run-1", delivery_id="d2")
    assert (regions.verdict, regions.stage, regions.hold) == ("gaps_found", "verification", "held")
