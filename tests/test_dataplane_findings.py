"""Defects found in the second review of the data plane: each test holds one of them shut."""
from __future__ import annotations

import subprocess
import threading
import time

import pytest

from dataplane_harness import A01, CLAIMED, HUMAN, PLANNED, RUNNING, add_done, add_task, open_plane
from swarm import substrate_tee
from swarm.clock import FakeClock
from swarm.dataplane import __main__ as cli, config, hedge, merge_queue, runner, statechart, subagents
from swarm.dataplane.core import Actor, each
from swarm.errors import SwarmError


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                          capture_output=True, text=True, check=True).stdout


def _queue(tmp_path, plane, **branches):
    """A repo whose main holds `base`; each branch writes the given (file, content) and is queued for an approved task."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "commit", "-qm", "base", "--allow-empty")

    def commit(name, content):
        (repo / name).write_text(content)
        _git(repo, "add", name)
        _git(repo, "commit", "-qm", content)

    def branch(item):
        key, change = item
        _git(repo, "checkout", "-qb", key, "main")
        commit(*change)
        _git(repo, "checkout", "-q", "main")
        add_done(plane.store, f"task-{key}", branch=key)
        merge_queue.enqueue(plane, repo, key, actor=A01, task_id=f"task-{key}")

    each(branch, branches.items())
    return repo, commit


def test_a_batch_in_which_every_candidate_conflicts_ejects_them(tmp_path):
    plane = open_plane(tmp_path)
    repo, commit = _queue(tmp_path, plane, a=("shared", "from a"))
    commit("shared", "from main")
    batch = merge_queue.run_batch(plane, repo, "main", lambda sha: True, actor=A01)
    assert (batch.merged, batch.ejected) == ((), ("a",))
    assert plane.require("CF-SWARM-19", "a").state == "ejected"


def test_a_candidate_left_out_of_a_merged_stack_is_ejected(tmp_path):
    plane = open_plane(tmp_path)
    repo, _ = _queue(tmp_path, plane, a=("shared", "from a"), b=("shared", "from b"))
    batch = merge_queue.run_batch(plane, repo, "main", lambda sha: True, actor=A01)
    assert (batch.merged, batch.ejected) == (("a",), ("b",))
    assert plane.require("CF-SWARM-19", "b").state == "ejected"


def test_a_candidate_that_only_conflicted_with_the_breaking_one_is_still_merged(tmp_path):
    plane = open_plane(tmp_path)
    repo, _ = _queue(tmp_path, plane, a=("fine", "a"), b=("shared", "broken"), c=("shared", "good"))

    def gate(sha):
        return "broken" not in _git(repo, "log", "--format=%s", sha).split()

    batch = merge_queue.run_batch(plane, repo, "main", gate, actor=A01)
    assert (batch.merged, batch.ejected) == (("a", "c"), ("b",))


def _stalled(tmp_path):
    # the store stamps transitions with real time, so lateness is only measurable from a clock that starts there
    plane = open_plane(tmp_path, FakeClock(start_wall=time.time()))
    add_task(plane.store, "work", *RUNNING, priority="P0", budget={"max_wall_s": 0.000001})
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    plane.store.update("work", assigned_to="A05")

    def tree(name):
        (tmp_path / name / ".git").mkdir(parents=True)
        return tmp_path / name

    return plane, tree


def test_a_new_race_has_the_primary_of_its_own_dispatch(tmp_path):
    plane, tree = _stalled(tmp_path)
    assert hedge.start(plane, "work", actor=A01, agent_id="A06", worktree=tree("one"))
    hedge.failed(plane, "work", "hedge-1", actor=Actor("A06"))
    plane.store.update("work", assigned_to="A07")
    again = hedge.start(plane, "work", actor=A01, agent_id="A06", worktree=tree("two"))
    assert again is not None and again.attempts == (hedge.PRIMARY, "hedge-2")
    hedge.superseded(plane, "work", "hedge-2", actor=Actor("A07"))
    assert hedge.acknowledge_cancel(plane, "work", hedge.PRIMARY, actor=Actor("A07")).state == "cancelled"


def test_a_failed_primary_does_not_block_the_merge_of_a_later_task_attempt(tmp_path):
    plane, tree = _stalled(tmp_path)
    assert hedge.start(plane, "work", actor=A01, agent_id="A06", worktree=tree("one"))
    hedge.failed(plane, "work", hedge.PRIMARY, actor=Actor("A05"))
    assert not hedge.may_merge(plane, "work", hedge.PRIMARY)
    each(lambda state: plane.store.transition("work", state), ("FAILED", "RETRY", "CLAIMED", "IN_PROGRESS"))
    assert hedge.may_merge(plane, "work", hedge.PRIMARY)


@pytest.mark.parametrize("operation", ["pool.supervise", "hedge.start"])
def test_taking_charge_of_a_pool_or_starting_a_hedge_needs_the_orchestrator(tmp_path, operation):
    with pytest.raises(SwarmError, match="orchestrator"):
        cli.OPERATIONS[operation](open_plane(tmp_path), Actor("A05"), {})


@pytest.mark.parametrize("marker", ["SWARM_CHILD", "SWARM_AGENT_SESSION"])
def test_a_runner_session_is_not_the_orchestrator_whatever_it_names_itself(tmp_path, monkeypatch, marker):
    monkeypatch.setenv(marker, "1")
    monkeypatch.setenv("SWARM_AGENT", "a01-orchestrator")
    with pytest.raises(SwarmError, match="orchestrator"):
        cli.OPERATIONS["budget.settle"](open_plane(tmp_path), cli.current_actor(), {"run_id": "run-1", "key": "k"})


def test_a_divergence_after_equivalence_can_be_replayed_away(tmp_path, monkeypatch):
    plane = open_plane(tmp_path)
    statechart.start(plane, actor=HUMAN, min_transitions=1)
    add_task(plane.store, "work", *PLANNED)
    assert statechart.fold(plane).state == "equivalent"
    with monkeypatch.context() as faulty:  # a chart defect, corrected below
        faulty.setattr(statechart, "refusal", lambda *a, **k: "refused")
        plane.store.transition("work", "CLAIMED")
        assert statechart.fold(plane).data["diverged_total"] == 1
    statechart.replay(plane, actor=HUMAN)
    assert statechart.enable(plane, actor=HUMAN).state == "authoritative"


def test_losing_a_registration_race_is_refused(tmp_path, monkeypatch):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *CLAIMED)
    create = plane.create

    def lose(feature, key, data):
        create(feature, key, {**data, "principal": "A06"})  # the other principal gets there first
        return create(feature, key, data)

    monkeypatch.setattr(plane, "create", lose)
    with pytest.raises(SwarmError, match="already registered"):
        subagents.register(plane, "work.a1", actor=Actor("A05"), session="s", node_id="work")


@pytest.mark.parametrize("end", ["finished", "close"])
def test_a_hedge_is_stopped_and_settled_before_its_admission_is_returned(tmp_path, monkeypatch, end):
    monkeypatch.setattr(substrate_tee, "lookup_graph_id", lambda *a, **k: None)
    subprocess.run(["git", "init", "-qb", "main", str(tmp_path)], check=True, capture_output=True)
    _git(tmp_path, "commit", "-qm", "base", "--allow-empty")
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, priority="P0", notes={"isolate": "worktree", "branch": "swarm/p/work"})
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    order: list[str] = []

    class Watched:
        def __init__(self):
            self.stopped = threading.Event()

        def stop(self, reason):
            self.stopped.set()

    def session(task, agent, tree, watch):
        watch.stopped.wait(30)
        order.append("hedge ended")
        return "", {}, None

    run = runner.RunnerPlane(config.Settings(frozenset(), frozenset({"hedge"}), "h1"), repo=tmp_path,
                             store_path=plane.store.path, correlation_id="run-1", task_timeout_s=60, runtime="omp",
                             env={}, run_session=session, new_watch=Watched)
    monkeypatch.setattr(run, "unsubmitted", lambda *a: order.append("returned"))
    run.dispatched(plane.store.get("work"), "A05")
    run.flights["work"].started -= 10000
    run.tick()
    assert run.flights["work"].hedge is not None
    if end == "finished":
        run.finished("work", "A05", "IN_REVIEW", "")
    else:
        run.close(complete=False)
    assert order == ["hedge ended", "returned"]
    assert plane.require("CF-SWARM-16", "work").state == "single"
