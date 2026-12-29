"""CF-SWARM-01 (statechart) and CF-SWARM-02 (phase regions)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataplane_harness import CLAIMED, HUMAN, PLANNED, add_task, open_plane
from swarm.dataplane import amendments, hooks, phase_regions, runner, statechart
from swarm.dataplane.core import Actor, Plane
from swarm.dataplane.schema import installed
from swarm.errors import SwarmError
from swarm.lifecycle import RunState
from swarm.phase_state_store import PhaseStateStore
from swarm.taskstore import TaskStore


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


def test_given_the_shadow_is_switched_on_when_the_scheduler_sweeps_then_it_folds_without_a_chart_start(tmp_path, monkeypatch):
    """Given SWARM_STATECHART=shadow and no chart.start, when a pass sweeps, then actors are snapshotted and appended."""
    monkeypatch.setenv("SWARM_STATECHART", "shadow")
    store = TaskStore(tmp_path / ".swarm" / "tasks.db")
    add_task(store, "work", *PLANNED)
    hooks.sweep(store)
    plane = Plane(TaskStore(tmp_path / ".swarm" / "tasks.db"))  # another process restores what was persisted
    snapshot = statechart.restore(plane, "work")
    assert snapshot is not None and (snapshot["state"], snapshot["run_state"]) == ("PLANNED", "queued")
    assert plane.history("CF-SWARM-01", "task:work") == [("CREATED", "VALIDATED"), ("VALIDATED", "PLANNED")]
    add_task(plane.store, "other", *PLANNED)
    plane.store.transition("work", "CLAIMED")
    hooks.sweep(plane.store)
    assert statechart.restore(plane, "work")["state"] == "CLAIMED"
    assert plane.history("CF-SWARM-01", "task:work")[2:] == [("PLANNED", "CLAIMED")]


def test_given_the_shadow_is_off_when_the_scheduler_sweeps_then_no_data_plane_tables_appear(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_STATECHART", raising=False)
    store = TaskStore(tmp_path / ".swarm" / "tasks.db")
    add_task(store, "work", *PLANNED)
    hooks.sweep(store)
    assert not installed(store.conn)


def test_given_the_fold_fails_when_a_plan_is_amended_then_the_amendment_still_applies(tmp_path, monkeypatch):
    plane = open_plane(tmp_path)
    statechart.start(plane, actor=HUMAN)
    add_task(plane.store, "work", *PLANNED)

    def broken(_plane: Plane) -> None:
        raise RuntimeError("fold broke")

    monkeypatch.setattr(statechart, "fold", broken)
    verdict = amendments.propose(plane, amendments.SwarmAmendment(
        "a1", "run-1", amendments.graph_revision(plane, "run-1"), remove=("work",)), actor=HUMAN)
    assert verdict.state == "applied"
    assert plane.store.get("work")["state"] == "CANCELLED"


@pytest.mark.parametrize(("notes", "kind", "run_state"), [
    ({"foreign_wait": {"state": "waiting-on-foreign", "executor": {"kind": "external"}}}, "foreign",
     RunState.WAITING_FOREIGN),
    ({"sandbox_binding": {"child_state": "conflicted"}}, "realm", RunState.WAITING_REALM),
    ({"bus_wait": {"item_id": "work", "project": "swarm"}}, "bus", RunState.WAITING_BUS),
    ({"plane_wait": {"plane": "code", "state": "building"}}, "plane", RunState.WAITING_PLANE),
    ({}, "input", RunState.WAITING_INPUT),
])
def test_given_a_blocked_task_when_it_is_projected_then_the_wait_names_who_holds_it(tmp_path, notes, kind, run_state):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED, "BLOCKED", notes=notes)
    snapshot = statechart.project(plane.store, "work")
    assert snapshot.wait_reason is not None and snapshot.wait_reason.kind == kind
    assert (snapshot.run_state, snapshot.superstate) == (run_state, "waiting")


def test_given_a_tasks_question_is_on_the_bus_when_the_relay_runs_then_it_waits_on_the_bus_until_answered(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED, "BLOCKED")
    fleet = SimpleNamespace(plane=lambda: plane, corr="run-1", project="acme/repo")
    runner.RunnerPlane._bus_wait(fleet, SimpleNamespace(id="work", status="OPEN"))
    assert statechart.project(plane.store, "work").run_state is RunState.WAITING_BUS
    runner.RunnerPlane._bus_wait(fleet, SimpleNamespace(id="work", status="ANSWERED"))
    assert statechart.project(plane.store, "work").run_state is RunState.WAITING_INPUT


def test_given_a_task_offered_to_a_realm_when_it_is_projected_then_it_waits_on_the_realm(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *CLAIMED)
    plane.create("CF-SWARM-09", "fd-work-a1", {"task_id": "work"})
    snapshot = statechart.project(plane.store, "work")
    assert (snapshot.run_state, snapshot.superstate) == (RunState.WAITING_REALM, "waiting")


def test_given_a_blocked_task_with_an_expired_foreign_lease_when_projected_then_it_waits_on_input(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED, "BLOCKED", notes={
        "foreign_wait": {"state": "waiting-on-foreign", "executor": {"kind": "external"}, "lease_expires_at": 1.0}})
    assert statechart.project(plane.store, "work").run_state is RunState.WAITING_INPUT


def test_given_a_bus_wait_note_when_the_relay_replays_then_project_sla_and_created_survive(tmp_path):
    plane = open_plane(tmp_path)
    held = {"item_id": "work", "project": "orig", "sla_class": "urgent", "created_s": 42.0, "published": True}
    add_task(plane.store, "work", *PLANNED, "BLOCKED", notes={"bus_wait": held})
    fleet = SimpleNamespace(plane=lambda: plane, corr="run-1", project="acme/repo")
    runner.RunnerPlane._bus_wait(fleet, SimpleNamespace(id="work", status="OPEN"))
    assert plane.store.get("work")["notes_json"]["bus_wait"] == held


def test_given_a_folded_chart_when_actors_are_forgotten_then_snapshots_are_cleared(tmp_path):
    plane = open_plane(tmp_path)
    record = statechart.start(plane, actor=HUMAN, min_transitions=1)
    add_task(plane.store, "work", *PLANNED)
    record = statechart.fold(plane)
    assert record.data.get("snapshots")
    statechart._forget_actors(plane, record)
    assert record.data["snapshots"] == {}


def test_given_shadow_on_a_store_without_a_connection_when_swept_then_sweep_returns(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_STATECHART", "shadow")
    hooks.sweep(SimpleNamespace(conn=None))  # no _LOG NameError, no Plane construction
