"""Review findings on hedging (CF-SWARM-16) and pool supervision (CF-SWARM-04)."""
from __future__ import annotations

import time

import pytest

from dataplane_harness import A01, HUMAN, RUNNING, add_task, open_plane
from swarm.clock import FakeClock
from swarm.dataplane import budget, hedge, supervision
from swarm.dataplane.core import Actor
from swarm.errors import SwarmError
from swarm.gates import make_verdict


def _stalled(tmp_path):
    # the store stamps transitions with real time, so lateness is only measurable from a clock that starts there
    plane = open_plane(tmp_path, FakeClock(start_wall=time.time()))
    add_task(plane.store, "work", *RUNNING, priority="P0", budget={"max_wall_s": 0.000001, "max_tokens": 100})
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    plane.store.update("work", assigned_to="A05")
    tree = tmp_path / "hedge-tree"
    (tree / ".git").mkdir(parents=True)
    return plane, tree


def test_a_primary_pass_charges_the_primary_and_gives_the_hedge_reservation_back(tmp_path):
    plane, tree = _stalled(tmp_path)
    budget.set_limit(plane, "run-1", 1000, actor=HUMAN)
    assert budget.admit(plane, plane.store.get("work")) is None
    assert hedge.start(plane, "work", actor=A01, agent_id="A06", worktree=tree)
    assert budget.view(plane, "run-1").reserved == 200
    verdict = make_verdict(gate="quality", task_id="work", agent_id="A08", extra={"attempt_id": hedge.PRIMARY},
                           audit=False)
    assert hedge.passed(plane, "work", hedge.PRIMARY, verdict).winner == hedge.PRIMARY
    after = budget.view(plane, "run-1")
    assert (after.spent, after.reserved) == (100, 0)


def test_another_agent_cannot_race_a_task_it_does_not_hold(tmp_path):
    plane, tree = _stalled(tmp_path)
    with pytest.raises(SwarmError, match="starts a hedge"):
        hedge.start(plane, "work", actor=Actor("A07"), agent_id="A06", worktree=tree)
    assert plane.get(hedge.FEATURE, "work") is None and hedge.may_merge(plane, "work", hedge.PRIMARY)
    assert hedge.start(plane, "work", actor=Actor("A05"), agent_id="A06", worktree=tree)


def test_an_agent_cannot_squat_a_pool_before_the_runner_supervises_it(tmp_path):
    plane = open_plane(tmp_path)
    plane.store.create_workpool("pool", "run-1", capacity=1, waves=[["c1"]])
    with pytest.raises(SwarmError, match="orchestrator"):
        supervision.supervise(plane, "pool", actor=Actor("A05"))
    supervision.supervise(plane, "pool", actor=A01)
    assert supervision.child_exit(plane, "pool", "c1", epoch=1, actor=A01, ok=True, result="ok").results == {"c1": "ok"}
