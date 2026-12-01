"""Contract pins for Omp graph reuse — EXISTING behaviors only, no source changes.

Covers docs/omp-reuse.md §2: cycle detection (CycleError + path),
wave ordering (dependencies respected), idempotent create_or_return
replay, and bounded fan-out caps (dispatch_batch).

Uses only existing public APIs:
  swarm.graph_planner.{plan_graph, topological_waves, CycleError, TaskNode}
  swarm.fake_tracker.{FakeTrackerAdapter, fake_id_for}
  swarm.tools.a01_tools.dispatch_batch
"""

from __future__ import annotations

import pytest

from swarm.fake_tracker import FakeTrackerAdapter, fake_id_for
from swarm.graph_planner import (
    CycleError,
    TaskNode,
    plan_graph,
    topological_waves,
)
from swarm.tools.a01_tools import dispatch_batch


def _payload(**kw):
    base = {"ready": [], "running": {}, "ceilings": {}, "global_cap": 4}
    base.update(kw)
    return base


def test_cycle_detection_raises_with_path() -> None:
    nodes = [
        TaskNode(id="a", dependencies=("b",)),
        TaskNode(id="b", dependencies=("a",)),
    ]
    with pytest.raises(CycleError) as ei:
        plan_graph(nodes)
    message = str(ei.value)
    assert "dependency cycle detected" in message
    # The path names both members of the cycle.
    assert "a" in message and "b" in message
    assert "->" in message


def test_self_cycle_is_detected() -> None:
    with pytest.raises(CycleError):
        topological_waves([{"id": "solo", "dependencies": ["solo"]}])


def test_waves_respect_dependencies() -> None:
    nodes = [
        {"id": "join", "dependencies": ["left", "right"]},
        {"id": "left", "dependencies": ["root"]},
        {"id": "right", "dependencies": ["root"]},
        {"id": "root"},
    ]
    waves = topological_waves(nodes)
    assert waves[0] == ("root",)
    assert sorted(waves[1]) == ["left", "right"]
    assert waves[-1] == ("join",)
    # Every dependency lands in a strictly earlier wave.
    position = {nid: wi for wi, wave in enumerate(waves) for nid in wave}
    deps = {"join": ("left", "right"), "left": ("root",), "right": ("root",)}
    for node, ds in deps.items():
        for dep in ds:
            assert position[dep] < position[node]


def test_create_or_return_replays_same_record() -> None:
    tracker = FakeTrackerAdapter("fake://linear")
    first = tracker.create_or_return(
        idempotency_key="k-reuse-1",
        fake_id=fake_id_for("9"),
        body={"status_fake": "open"},
    )
    assert first["deduped"] is False
    replay = tracker.create_or_return(
        idempotency_key="k-reuse-1",
        fake_id=fake_id_for("9"),
        body={"status_fake": "open"},
    )
    assert replay["deduped"] is True
    assert replay["fake_id"] == first["fake_id"]
    assert replay["idempotency_key"] == first["idempotency_key"]
    assert len(tracker.list_all()) == 1


def test_bounded_fan_out_caps_hold() -> None:
    ready = [{"id": f"lane{i}", "agent_id": "A05"} for i in range(4)]
    out = dispatch_batch(_payload(ready=ready, running={}, ceilings={"A05": 3}, global_cap=8))
    assert out["state"] == "SUCCESS"
    assert out["start"] == ["lane0", "lane1", "lane2"]
    assert out["deferred"] == [{"id": "lane3", "reason": "agent_ceiling"}]

    capped = dispatch_batch(
        _payload(
            ready=[
                {"id": "a", "agent_id": "A05"},
                {"id": "b", "agent_id": "A06"},
            ],
            running={"A09": 3},
            ceilings={"A05": 2, "A06": 2},
            global_cap=4,
        )
    )
    assert capped["state"] == "SUCCESS"
    assert capped["start"] == ["a"]
    assert {"id": "b", "reason": "global_cap"} in capped["deferred"]
    assert capped["global_free"] == 0
