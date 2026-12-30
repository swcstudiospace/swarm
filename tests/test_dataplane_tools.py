"""The data plane through the tool registry: every feature reachable, the caller's identity never chosen by the caller."""
from __future__ import annotations

from typing import Any

import pytest

from dataplane_harness import PLANNED, add_task
from swarm.taskstore import TaskStore
from swarm.tool_registry import call_tool


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for name in ("SWARM_DATAPLANE_MERGE_BASE", "SWARM_DATAPLANE_MERGE_GATE", "SWARM_AGENT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / ".swarm"


@pytest.fixture
def task(_state):
    with TaskStore() as store:
        add_task(store, "work", *PLANNED)
    return "work"


def call(operation: str, caller: str = "A05", **payload: Any) -> dict[str, Any]:
    return call_tool(f"shared_dp_{operation.replace('.', '_')}", caller, payload)


def test_each_feature_is_driven_through_the_registry(task):
    expected = [
        ("SUCCESS", call("chart.project", task_id=task)),  # 01
        ("INVALID_INPUT", call("phase.regions", phase_id="nope")),  # 02
        ("INVALID_INPUT", call("pool.supervise", pool_id="nope")),  # 04
        ("SUCCESS", call("subagent.register", subagent_id="sub", session="s", node_id="n")),  # 05
        ("SUCCESS", call("snapshot.post", "A01", actor_id="coord", message={"type": "child_joined", "child": task})),  # 06
        ("SUCCESS", call("lane.report", correlation_id="run-1", capabilities=["code.patch"])),  # 07
        ("SUCCESS", call("bid.request", task_id=task)),  # 08
        ("SUCCESS", call("bid.submit", task_id=task)),
        ("DEPENDENCY_UNAVAILABLE", call("realm.offer", "A01", task_id=task, realm="sandbox", workspace="ws")),  # 09
        ("INVALID_INPUT", call("budget.get", run_id="run-1")),  # 14
        ("SUCCESS", call("plan.revision", correlation_id="run-1")),  # 15
        ("SUCCESS", call("hedge.start", task_id=task, agent_id="A06", worktree="nowhere")),  # 16
        ("INVALID_INPUT", call("quarantine.get", task_id=task)),  # 17
        ("DEPENDENCY_UNAVAILABLE", call("merge.enqueue", "A01", branch="nope", task_id=task)),  # 19
        ("SUCCESS", call("replay.assemble", run_id="run-1")),  # 21
    ]
    assert [result["state"] for _, result in expected] == [state for state, _ in expected], expected
    listed = call("list")["result"]
    assert [row["key"] for row in listed["CF-SWARM-05"]] == ["sub"]


def test_the_actor_is_the_authorized_caller(task, monkeypatch):
    monkeypatch.setenv("SWARM_AGENT", "A01")
    assert call("subagent.register", "A05", subagent_id="sub", session="s", node_id="n")["result"]["data"]["principal"] == "A05"
    assert call("subagent.heartbeat", "A06", subagent_id="sub", epoch=1)["state"] == "UNAUTHORIZED"
    assert call("snapshot.post", "A05", actor_id="coord", message={})["state"] == "UNAUTHORIZED"
    assert call("subagent.register", "A05", subagent_id="x", session="s", node_id="n", actor="A01")["state"] == "INVALID_INPUT"


def test_controller_and_human_operations_stay_closed(task):
    assert call("budget.set", "A01", run_id="run-1", limit=10)["state"] == "UNAUTHORIZED"
    assert call("chart.enable", "A01")["state"] == "UNAUTHORIZED"


def test_a_read_on_a_fresh_workspace_creates_no_store(_state):
    assert call("list")["state"] == "SUCCESS"
    assert call("quarantine.get", task_id="work")["state"] == "INVALID_INPUT"
    assert not _state.exists()
