"""CF-SWARM-08 bids, 09 Realm receiver, 14 budget."""
from __future__ import annotations

import threading

import pytest

from dataplane_harness import CLAIMED, HUMAN, PLANNED, RUNNING, add_task, open_plane
from swarm.clock import FakeClock
from swarm.dataplane import bids, budget, hooks, realm
from swarm.dataplane.core import Actor, Plane
from swarm.errors import SwarmError
from swarm.taskstore import TaskStore

KEY = "k" * 40


def _bidding(tmp_path):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    claims = {"claims": ["swarm/api.py"]}
    add_task(plane.store, "old", *RUNNING, "IN_REVIEW", notes={**claims, "gates": []})
    plane.store.update("old", assigned_to="A06")
    plane.store.conn.execute("UPDATE tasks SET state='DONE' WHERE task_id='old'")
    plane.store.conn.commit()
    add_task(plane.store, "new", *PLANNED, notes=claims)
    bids.request(plane, "new", window_s=30)
    return plane, clock


def test_given_two_eligible_bidders_when_one_holds_warm_context_then_the_policy_records_why_it_won(tmp_path):
    """Given two eligible bidders, when one holds warm context for the files, then the policy records why it won."""
    plane, clock = _bidding(tmp_path)
    assert bids.bid(plane, "new", actor=Actor("A05")) and bids.bid(plane, "new", actor=Actor("A06"))
    assert bids.bid(plane, "new", actor=Actor("A04")) is False  # no code.patch scope
    clock.advance(31)
    award = bids.close(plane, "new")
    assert (award.state, award.winner) == ("awarded", "A06") and "1 warm files" in award.reason
    assert plane.store.get("new")["assigned_to"] == "A06"


def test_given_a_bid_arrives_after_the_window_when_awarding_then_it_is_ignored(tmp_path):
    """Given a bid arrives after the window, when awarding, then it is ignored."""
    plane, clock = _bidding(tmp_path)
    assert bids.bid(plane, "new", actor=Actor("A05"))
    clock.advance(31)
    assert bids.bid(plane, "new", actor=Actor("A06")) is False
    assert bids.close(plane, "new").winner == "A05"


def test_given_no_bidder_answers_when_the_window_closes_then_static_routing_is_used(tmp_path):
    """Given no bidder answers, when the window closes, then static routing is used."""
    plane, clock = _bidding(tmp_path)
    clock.advance(31)
    award = bids.close(plane, "new")
    assert (award.state, award.winner) == ("fallback", "A05")


def _offered(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *CLAIMED)
    keys = {"sandbox": KEY}.get
    with pytest.raises(SwarmError, match="no live receiver"):
        realm.offer(plane, "work", realm="sandbox", workspace="ws-1")
    at = int(plane.now())
    realm.announce(plane, "sandbox", at=at, signature=realm.sign(KEY, "announce", "sandbox", 0, str(at)), key_for=keys)
    offer = realm.offer(plane, "work", realm="sandbox", workspace="ws-1")
    realm.accept(plane, offer.dispatch_id, epoch=1, signature=realm.sign(KEY, "accept", offer.dispatch_id, 1), key_for=keys)
    realm.bind(plane, offer.dispatch_id, epoch=1, sandbox_id="box",
               signature=realm.sign(KEY, "bind", offer.dispatch_id, 1, "box"), key_for=keys)
    return plane, offer.dispatch_id, keys


def _return(plane, dispatch_id, keys, epoch=1):
    checks = {"tests": {"command": "pytest", "exit_code": 0, "passed": 1, "failed": 0}, "deslop": {"performed": True}}
    result = realm.SwarmRealmReturn("ws-1", "done", ("artifact://report",), digest="sha256:abc", checks=checks)
    return realm.deliver(plane, dispatch_id, result, epoch=epoch,
                         signature=realm.sign(KEY, "return", dispatch_id, epoch, result.body()), key_for=keys)


def test_given_an_offered_task_when_the_receiver_returns_evidence_then_the_task_moves_to_review(tmp_path):
    """Given an offered task, when the receiver returns evidence, then the task moves to review."""
    plane, dispatch_id, keys = _offered(tmp_path)
    assert _return(plane, dispatch_id, keys).state == "returned"
    assert plane.store.get("work")["state"] == "IN_REVIEW"


def test_given_the_return_carries_an_old_epoch_when_it_arrives_then_it_is_rejected(tmp_path):
    """Given the return carries an old epoch, when it arrives, then it is rejected."""
    plane, dispatch_id, keys = _offered(tmp_path)
    with pytest.raises(SwarmError, match="stale epoch"):
        _return(plane, dispatch_id, keys, epoch=0)
    assert plane.store.get("work")["state"] == "IN_PROGRESS"


def test_given_the_same_return_is_delivered_twice_when_processed_then_one_result_is_stored(tmp_path):
    """Given the same return is delivered twice, when processed, then one result is stored."""
    plane, dispatch_id, keys = _offered(tmp_path)
    _return(plane, dispatch_id, keys)
    _return(plane, dispatch_id, keys)
    count = plane.store.conn.execute("SELECT COUNT(*) FROM artifacts WHERE task_id='work'").fetchone()[0]
    assert count == 1


def test_given_two_admissions_race_for_the_last_budget_when_both_reserve_then_at_most_one_succeeds(tmp_path):
    """Given two admissions race for the last budget, when both reserve, then at most one succeeds."""
    plane = open_plane(tmp_path)
    budget.set_limit(plane, "run-1", 100, actor=HUMAN)
    with pytest.raises(SwarmError, match="human"):
        budget.set_limit(plane, "run-1", 10_000, actor=Actor("A01"))
    start = threading.Barrier(2)
    admitted: list[bool] = []

    def race(key):
        with TaskStore(plane.store.path) as store:
            own = Plane(store)
            start.wait()
            admitted.append(budget.reserve(own, "run-1", key, 80, task_id=key, attempt=1).admitted)

    threads = [threading.Thread(target=race, args=(key,)) for key in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(admitted) == [False, True]


def test_given_the_limit_is_reached_when_more_work_is_ready_then_it_is_deferred_and_running_tasks_finish(tmp_path):
    """Given the limit is reached, when more work is ready, then it is deferred and running tasks finish."""
    plane = open_plane(tmp_path)
    budget.set_limit(plane, "run-1", 1000, actor=HUMAN)
    size = {"max_tokens": 1000}
    add_task(plane.store, "running", *PLANNED, budget=size)
    add_task(plane.store, "waiting", *PLANNED, budget=size)
    assert hooks.admit(plane.store, plane.store.get("running")) is None
    plane.store.transition("running", "CLAIMED")
    assert hooks.admit(plane.store, plane.store.get("waiting")) == "budget:deferred"
    plane.store.transition("running", "IN_PROGRESS")
    plane.store.transition("running", "IN_REVIEW")
    assert hooks.admit(plane.store, plane.store.get("waiting")) == "budget:deferred"
    view = budget.view(plane, "run-1")
    assert (view.state, view.spent, view.reserved) == ("exhausted", 1000, 0)  # no usage report: charged in full
    assert plane.store.get("running")["state"] == "IN_REVIEW"
