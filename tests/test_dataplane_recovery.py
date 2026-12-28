"""CF-SWARM-04 supervision, 05 heartbeats, 06 snapshots, 07 lane stealing."""
from __future__ import annotations

import threading

import pytest

from dataplane_harness import A01, CLAIMED, HUMAN, PLANNED, RUNNING, add_task, open_plane
from swarm.clock import FakeClock
from swarm.dataplane import lanes, snapshots, subagents, supervision
from swarm.dataplane.core import Actor
from swarm.errors import SwarmError
from swarm.workpool_runtime import LaneTask

CHILDREN = ["c1", "c2", "c3", "c4", "c5"]


def _pool(plane, **kwargs):
    plane.store.create_workpool("pool", "run-1", capacity=5, waves=[CHILDREN])
    return supervision.supervise(plane, "pool", actor=A01, **kwargs)


def test_given_one_of_five_children_crashes_when_one_for_one_then_only_that_child_restarts(tmp_path):
    """Given one of five children crashes, when the strategy is one_for_one, then only that child restarts and siblings keep their results."""
    plane = open_plane(tmp_path)
    plane.store.create_workpool("pool", "run-1", capacity=5, waves=[CHILDREN])
    runs: dict[str, int] = {}
    lock = threading.Lock()

    def work(name):
        def run(_ctx):
            with lock:
                runs[name] = runs.get(name, 0) + 1
            if name == "c3" and runs[name] == 1:
                raise RuntimeError("crash")
            return f"{name}-done"
        return run

    node = supervision.run_supervised(plane, "pool", [LaneTask(c, work(c)) for c in CHILDREN], actor=A01)
    assert runs == {"c1": 1, "c2": 1, "c3": 2, "c4": 1, "c5": 1}
    assert node.state == "supervising" and node.results == {c: f"{c}-done" for c in CHILDREN}


def test_given_a_child_crashes_repeatedly_when_the_limit_is_passed_then_one_escalation_is_raised(tmp_path):
    """Given a child crashes repeatedly, when the limit is passed, then restarts stop and one escalation is raised."""
    plane = open_plane(tmp_path)
    node = _pool(plane, max_restarts=2)
    for _ in range(2):
        node = supervision.child_exit(plane, "pool", "c1", epoch=node.epochs["c1"], actor=A01, ok=False)
        node = supervision.claim_replacement(plane, "pool", "c1", epoch=node.epochs["c1"], actor=A01)
    node = supervision.child_exit(plane, "pool", "c1", epoch=node.epochs["c1"], actor=A01, ok=False)
    node = supervision.child_exit(plane, "pool", "c2", epoch=1, actor=A01, ok=False)
    assert node.state == "escalated" and node.awaiting == ()
    assert [to for _, to in plane.history("CF-SWARM-04", "pool")].count("escalated") == 1


def test_given_the_old_child_reports_after_its_replacement_was_claimed_then_it_is_refused(tmp_path):
    """Given the old child reports after its replacement was claimed, when the result arrives, then it is refused by lease epoch."""
    plane = open_plane(tmp_path)
    _pool(plane)
    node = supervision.child_exit(plane, "pool", "c1", epoch=1, actor=A01, ok=False)
    supervision.claim_replacement(plane, "pool", "c1", epoch=node.epochs["c1"], actor=A01)
    with pytest.raises(SwarmError, match="lease epoch"):
        supervision.child_exit(plane, "pool", "c1", epoch=1, actor=A01, ok=True, result="late")


def _orphan(tmp_path):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    parent = Actor("A05")
    subagents.register(plane, "sub-1", actor=parent, session="s1", node_id="n1", interval_s=10, grace_s=20)
    clock.advance(11)
    assert subagents.sweep(plane) == []
    clock.advance(20)
    assert subagents.sweep(plane) == ["sub-1"]
    return plane, parent


def test_given_a_parent_session_is_killed_when_the_grace_period_passes_then_its_subagents_are_orphaned(tmp_path):
    """Given a parent session is killed, when the grace period passes, then its subagents are listed as orphaned."""
    plane, _parent = _orphan(tmp_path)
    assert [r.key for r in plane.records("CF-SWARM-05", "orphaned")] == ["sub-1"]


def test_given_two_successors_adopt_at_once_when_both_write_then_exactly_one_epoch_wins(tmp_path):
    """Given two successors adopt at once, when both write, then exactly one epoch wins."""
    plane, parent = _orphan(tmp_path)
    won = subagents.adopt(plane, "sub-1", actor=parent, session="s2", node_id="n1", expected_epoch=1)
    with pytest.raises(SwarmError):
        subagents.adopt(plane, "sub-1", actor=parent, session="s3", node_id="n1", expected_epoch=1)
    assert (won.epoch, won.session) == (2, "s2")


def test_given_the_original_parent_returns_after_adoption_when_it_sends_a_result_then_it_is_fenced(tmp_path):
    """Given the original parent returns after adoption, when it sends a result, then it is fenced out."""
    plane, parent = _orphan(tmp_path)
    subagents.adopt(plane, "sub-1", actor=HUMAN, session="s2", node_id="other", expected_epoch=1)
    with pytest.raises(SwarmError, match="fenced"):
        subagents.deliver_result(plane, "sub-1", "stale", actor=parent, epoch=1)


def _snapshot(plane, joins, timers=(), version=snapshots.CHART_VERSION):
    snapshots.save_snapshot(plane, snapshots.SwarmActorSnapshot("coord", 0, version, joins, timers), actor=A01)


def test_given_a_pool_with_two_joined_children_when_the_coordinator_restarts_then_only_remaining_joins_are_awaited(tmp_path):
    """Given a pool with two joined children, when the coordinator restarts, then only the remaining joins are awaited."""
    plane = open_plane(tmp_path)
    _snapshot(plane, ("c1", "c2", "c3"))
    snapshots.post(plane, "coord", {"type": "child_joined", "child": "c1"}, actor=A01)
    snapshots.post(plane, "coord", {"type": "child_joined", "child": "c2"}, actor=A01)
    plan = snapshots.restore(plane, "coord", actor=A01, boot_id="b1", pool_id="pool")
    assert (plan.source, plan.pending_joins) == ("snapshot", ("c3",))
    with pytest.raises(SwarmError, match="owning coordinator"):
        snapshots.restore(plane, "coord", actor=Actor("A05"), boot_id="b2", pool_id="pool")


def test_given_a_timer_fell_due_while_down_when_restore_completes_then_it_fires_once(tmp_path):
    """Given a timer fell due while down, when restore completes, then it fires once."""
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    _snapshot(plane, (), (("t1", clock.wall() + 5),))
    clock.advance(60)
    assert snapshots.restore(plane, "coord", actor=A01, boot_id="b1", pool_id="pool").fired_timers == ("t1",)
    assert snapshots.restore(plane, "coord", actor=A01, boot_id="b2", pool_id="pool").fired_timers == ()


def test_given_an_older_chart_version_with_no_migration_when_restore_runs_then_it_is_refused(tmp_path):
    """Given an older chart version with no migration, when restore runs, then it is refused and tables are used."""
    plane = open_plane(tmp_path)
    add_task(plane.store, "c1", *RUNNING)
    plane.store.create_workpool("pool", "run-1", waves=[["c1"]])
    _snapshot(plane, ("stale",), version=0)
    plan = snapshots.restore(plane, "coord", actor=A01, boot_id="b1", pool_id="pool")
    assert (plan.source, plan.pending_joins) == ("tables", ("c1",))
    assert ("restoring", "refused") in plane.history("CF-SWARM-06", "boot:coord@b1")


def _lanes(plane, queued=6):
    for n in range(queued):
        add_task(plane.store, f"t{n}", *PLANNED)
        plane.store.update(f"t{n}", assigned_to="A05")
    lanes.report_lane(plane, "run-1", actor=Actor("A05"), capabilities=["code.patch"])
    lanes.report_lane(plane, "run-1", actor=Actor("A06"), capabilities=["code.patch"])


def test_given_an_idle_lane_and_a_queue_of_six_when_the_threshold_is_crossed_then_a_task_moves_once(tmp_path):
    """Given an idle lane and a queue of six, when the threshold is crossed, then an unstarted task moves once."""
    plane = open_plane(tmp_path)
    _lanes(plane)
    (made,) = lanes.offer(plane, "run-1")
    lanes.accept(plane, made.key, actor=Actor("A06"))
    assert lanes.commit(plane, made.key, actor=Actor("A06")).state == "migrated"
    assert plane.store.get(made.task_id)["assigned_to"] == "A06"
    assert lanes.offer(plane, "run-1") == []


def test_given_the_source_lane_starts_the_task_during_migration_when_the_thief_commits_then_refused(tmp_path):
    """Given the source lane starts the task during migration, when the thief commits, then the move is refused."""
    plane = open_plane(tmp_path)
    _lanes(plane)
    (made,) = lanes.offer(plane, "run-1")
    lanes.accept(plane, made.key, actor=Actor("A06"))
    for state in CLAIMED[len(PLANNED):] + ("IN_PROGRESS",):
        plane.store.transition(made.task_id, state)
    assert lanes.commit(plane, made.key, actor=Actor("A06")).state == "declined"
    assert plane.store.get(made.task_id)["assigned_to"] == "A05"
