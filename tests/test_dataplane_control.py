"""CF-SWARM-15 amendments, 16 hedging, 17 quarantine."""
from __future__ import annotations

import pytest

from dataplane_harness import PLANNED, RUNNING, add_task, open_plane
from swarm.clock import SystemClock
from swarm.dataplane import amendments, hedge, hooks, quarantine
from swarm.dataplane.core import Actor, Plane
from swarm.errors import SwarmError
from swarm.gates import make_verdict
from swarm.taskstore import TaskStore

PLANNER = Actor("A01")


def _amendment(plane, amendment_id, revision, node):
    return amendments.SwarmAmendment(amendment_id, "run-1", revision,
                                     add=(amendments.SwarmNewNode(node, "code.patch", depends_on=("first",)),))


def test_given_a_running_graph_when_a_node_is_added_after_unfinished_work_then_it_runs_in_order(tmp_path):
    """Given a running graph, when a node is added after unfinished work, then it runs in order without restarting others."""
    plane = open_plane(tmp_path)
    add_task(plane.store, "first", *RUNNING)
    before = plane.store.history("first")
    revision = amendments.graph_revision(plane, "run-1")
    assert amendments.propose(plane, _amendment(plane, "am-1", revision, "later"), actor=PLANNER).state == "applied"
    assert plane.store.history("first") == before
    assert "later" not in [t["task_id"] for t in plane.store.ready("run-1")]
    plane.store.transition("first", "IN_REVIEW")
    assert "later" in [t["task_id"] for t in plane.store.ready("run-1")]


def test_given_two_amendments_share_a_base_revision_when_applied_then_the_second_is_rejected(tmp_path):
    """Given two amendments share a base revision, when applied, then the second is rejected."""
    plane = open_plane(tmp_path)
    add_task(plane.store, "first", *RUNNING)
    revision = amendments.graph_revision(plane, "run-1")
    amendments.propose(plane, _amendment(plane, "am-1", revision, "b"), actor=PLANNER)
    second = amendments.propose(plane, _amendment(plane, "am-2", revision, "c"), actor=PLANNER)
    assert (second.state, second.reason) == ("rejected", "the base revision moved")
    with pytest.raises(SwarmError):
        plane.store.get("c")


def _racing(tmp_path):
    plane = Plane(TaskStore(tmp_path / ".swarm" / "tasks.db"), clock=SystemClock())
    add_task(plane.store, "work", *RUNNING, priority="P0", budget={"max_wall_s": 0.000001})
    plane.store.update("work", assigned_to="A05")
    tree = tmp_path / "hedge-tree"
    (tree / ".git").mkdir(parents=True)
    started = hedge.start(plane, "work", actor=PLANNER, agent_id="A06", worktree=tree)
    assert started is not None and started.state == "racing"
    return plane


def _pass(attempt_id):
    return make_verdict(gate="quality", task_id="work", agent_id="A08", extra={"attempt_id": attempt_id}, audit=False)


def test_given_both_attempts_pass_at_once_when_settling_then_one_compare_and_swap_wins(tmp_path):
    """Given both attempts pass at once, when settling, then one compare-and-swap wins."""
    plane = _racing(tmp_path)
    first = hedge.passed(plane, "work", "hedge-1", _pass("hedge-1"))
    second = hedge.passed(plane, "work", hedge.PRIMARY, _pass(hedge.PRIMARY))
    assert first.winner == second.winner == "hedge-1"
    assert [to for _, to in plane.history("CF-SWARM-16", "work")].count("settled") == 1


def test_given_the_loser_finishes_later_when_it_requests_a_merge_then_it_is_refused(tmp_path):
    """Given the loser finishes later, when it requests a merge, then it is refused."""
    plane = _racing(tmp_path)
    hedge.passed(plane, "work", "hedge-1", _pass("hedge-1"))
    assert not hedge.may_merge(plane, "work", hedge.PRIMARY)
    assert hedge.may_merge(plane, "work", "hedge-1")
    assert hedge.acknowledge_cancel(plane, "work", hedge.PRIMARY, actor=Actor("A05")).state == "cancelled"
    assert not hedge.may_merge(plane, "work", hedge.PRIMARY)


def _fail_three_times(plane):
    add_task(plane.store, "work", *PLANNED, max_attempts=10)
    for attempt in range(3):
        for state in ("CLAIMED", "IN_PROGRESS"):
            plane.store.transition("work", state)
        plane.store.transition("work", "FAILED", reason=f"E-DEP: timeout after {attempt + 30}s")
        if attempt < 2:
            assert not hooks.holds_retry(plane.store, plane.store.get("work"))
            plane.store.transition("work", "RETRY")


def test_given_three_identical_failures_when_the_next_retry_is_due_then_it_is_quarantined_instead(tmp_path, monkeypatch):
    """Given three identical failures, when the next retry is due, then it is quarantined instead."""
    monkeypatch.setenv("SWARM_DATAPLANE_TRIGGERS", "quarantine")
    plane = open_plane(tmp_path)
    _fail_three_times(plane)
    assert hooks.holds_retry(plane.store, plane.store.get("work"))
    assert quarantine.view(plane, "work").state == "quarantined"
    assert plane.store.get("work")["state"] == "FAILED"


def test_given_nothing_changed_when_an_agent_asks_to_release_then_it_is_refused(tmp_path, monkeypatch):
    """Given nothing changed, when an agent asks to release, then it is refused."""
    monkeypatch.setenv("SWARM_DATAPLANE_TRIGGERS", "quarantine")
    plane = open_plane(tmp_path)
    _fail_three_times(plane)
    hooks.holds_retry(plane.store, plane.store.get("work"))
    quarantine.diagnose(plane, "work", "upstream times out", actor=Actor("A09"))
    with pytest.raises(SwarmError, match="changed input"):
        quarantine.release(plane, "work", actor=Actor("A05"))
    plane.store.update("work", acceptance=["use the cached upstream"])
    assert quarantine.release(plane, "work", actor=Actor("A05")).state == "released"
    assert not hooks.holds_retry(plane.store, plane.store.get("work"))
