"""Cross-project fairness queue: a noisy project cannot starve a quiet one."""
from __future__ import annotations

import threading

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.project_fairness import FairProjectQueue


def test_round_robin_serves_quiet_project_between_noisy_items() -> None:
    queue = FairProjectQueue()
    for index in range(20):
        queue.add("noisy", f"n-{index}")
    for index in range(2):
        queue.add("quiet", f"q-{index}")
    assert len(queue) == 22
    first_batch = queue.drain(10)
    projects = [project for project, _ in first_batch]
    assert projects[:4] == ["noisy", "quiet", "noisy", "quiet"]
    assert projects.count("quiet") == 2
    assert [task for project, task in first_batch if project == "quiet"] == ["q-0", "q-1"]
    assert queue.depth() == {"noisy": 12}
    rest = queue.drain()
    assert len(rest) == 12 and all(project == "noisy" for project, _ in rest)
    assert queue.next() is None
    assert queue.turns() == {"noisy": 20, "quiet": 2}
    assert queue.as_dict() == {"size": 0, "depth": {}, "turns": {"noisy": 20, "quiet": 2}}


def test_drained_projects_free_their_capacity_slot() -> None:
    queue = FairProjectQueue(max_projects=2)
    queue.add("alpha", "a-1")
    assert queue.next() == ("alpha", "a-1")
    queue.add("beta", "b-1")
    assert queue.next() == ("beta", "b-1")
    # Both earlier projects drained: a third distinct project must fit.
    queue.add("gamma", "g-1")
    assert queue.next() == ("gamma", "g-1")
    assert queue.turns() == {"alpha": 1, "beta": 1, "gamma": 1}


def test_quiet_project_latency_is_bounded_regardless_of_noisy_backlog() -> None:
    queue = FairProjectQueue()
    for index in range(100):
        queue.add("noisy", f"n-{index}")
    quiet_ids = [f"q-{index}" for index in range(5)]
    for task_id in quiet_ids:
        queue.add("quiet", task_id)
    served = queue.drain()
    positions = [i for i, (project, _) in enumerate(served) if project == "quiet"]
    # With round-robin, each quiet item is served within two positions of its arrival turn.
    assert positions == [1, 3, 5, 7, 9]
    assert all(gap <= 2 for gap in (b - a for a, b in zip(positions, positions[1:])))
    assert len(served) == 105


def test_queue_validates_input_and_is_thread_safe() -> None:
    queue = FairProjectQueue()
    with pytest.raises(SwarmError) as excinfo:
        queue.add("", "t")
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError):
        queue.add("p", "  ")
    with pytest.raises(SwarmError) as excinfo:
        queue.drain(-1)
    assert excinfo.value.code is ErrorCode.E_INPUT

    def worker(project: str) -> None:
        for index in range(50):
            queue.add(project, f"{project}-{index}")

    threads = [threading.Thread(target=worker, args=(f"p{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    items = queue.drain()
    assert len(items) == 200
    assert len({project for project, _ in items}) == 4
    assert queue.turns() == {"p0": 50, "p1": 50, "p2": 50, "p3": 50}
