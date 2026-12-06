"""SW-4 — nested graphs: child-graph binding, loop-back propagation, trace nesting.

The runner fixtures follow tests/test_realm.py's injectable-transport
pattern (a real TaskStore, scripted Realm transports, no session
spawn). Honest limit, W3's own: a live end-to-end proof needs a Realm
daemon on the UAT host; these fixtures prove the contract, and the
live proof is UAT, not a claim.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT

from swarm import nested_graphs, realm, substrate_tee
from swarm.taskstore import TaskStore

CORR = "corr-sw4/nested"

spec = importlib.util.spec_from_file_location("swarm_run_sw4", ROOT / "scripts" / "swarm_run.py")
swarm_run = importlib.util.module_from_spec(spec)
sys.modules.setdefault("swarm_run_sw4", swarm_run)
spec.loader.exec_module(swarm_run)


# ---- child graph identity + binding record -----------------------------


def _binding(session: str | None = "sess-1") -> realm.SandboxBinding:
    return realm.SandboxBinding(sandbox_id="sbx-9", state="active", project="app", profile="p1", session_id=session)


def test_child_graph_id_prefers_session_then_sandbox():
    assert nested_graphs.child_graph_id(_binding()) == "realm:sess-1"
    assert nested_graphs.child_graph_id(_binding(None)) == "realm:sbx-9"
    assert nested_graphs.child_graph_id({"sandbox_id": "sbx-2", "session_id": "s-7"}) == "realm:s-7"


def test_binding_record_carries_parent_linkage():
    record = nested_graphs.child_binding_record(_binding(), parent_graph_id="g-42", parent_correlation_id=CORR)
    assert record["sandbox_id"] == "sbx-9"
    assert record["child_graph_id"] == "realm:sess-1"
    assert record["parent_graph_id"] == "g-42"
    assert record["parent_correlation_id"] == CORR
    assert record["mapping_version"] == realm.X8MAPPING_VERSION
    assert record["child_state"] is None


def test_binding_record_omits_unresolved_parent_graph_id_never_invents():
    record = nested_graphs.child_binding_record(_binding(), parent_graph_id=None, parent_correlation_id=CORR)
    assert "parent_graph_id" not in record
    assert record["parent_correlation_id"] == CORR


# ---- loop-back classification ------------------------------------------


@pytest.mark.parametrize(
    "prev,nxt",
    [
        ("conflicted", "running"),
        ("conflicted", "queued"),
        ("reconciling", "queued"),
        ("reconciling", "running"),
        ("failed", "queued"),
        ("failed", "running"),
        ("paused", "running"),
    ],
)
def test_loopback_steps(prev, nxt):
    step = nested_graphs.classify_child_transition(prev, nxt)
    assert step is not None
    assert step["kind"] == "child-loopback"
    assert step["child_from"] == prev and step["child_to"] == nxt
    assert step["lane_from"] == realm.map_realm_state(prev)
    assert step["lane_to"] == realm.map_realm_state(nxt)


@pytest.mark.parametrize(
    "prev,nxt",
    [
        ("waiting", "running"),  # ordinary resume, not rework
        ("queued", "running"),
        ("running", "completed"),
        ("running", "waiting"),
        ("completed", "queued"),  # terminal: a new graph, not a loop-back
        ("running", "running"),
        (None, "running"),
        ("conflicted", None),
        ("bogus", "running"),
    ],
)
def test_non_loopback_steps(prev, nxt):
    assert nested_graphs.classify_child_transition(prev, nxt) is None


def test_tracker_sequence_yields_one_loopback_payload():
    tracker = nested_graphs.ChildGraphTracker()
    kw = {"task_id": "T1", "parent_graph_id": "g-42", "parent_correlation_id": CORR, "child_id": "realm:sess-1"}

    def poll(state):
        return {"sandbox_id": "sbx-9", "realm_state": state, "lane_state": realm.map_realm_state(state),
                "waiting_on_realm": state in realm.REALM_WAITING_STATES, "mapping_version": realm.X8MAPPING_VERSION}

    assert tracker.observe(poll("running"), **kw) is None
    assert tracker.observe(poll("conflicted"), **kw) is None
    event = tracker.observe(poll("running"), **kw)
    assert event is not None
    assert event["kind"] == "child-loopback"
    assert event["child_from"] == "conflicted" and event["child_to"] == "running"
    assert event["child_graph_id"] == "realm:sess-1"
    assert event["parent_graph_id"] == "g-42" and event["parent_correlation_id"] == CORR
    assert event["task_id"] == "T1"
    # the sequence continues without re-firing on steady state
    assert tracker.observe(poll("running"), **kw) is None
    assert tracker.last("realm:sess-1") == "running"


def test_tee_maps_the_loopback_event():
    assert nested_graphs.LOOPBACK_EVENT == "graph.child_loopback"
    assert substrate_tee.kind_for("graph.child_loopback") == "note"


# ---- runner fixtures: the trace fragment (SPE-45246) --------------------


def _store(tmp_path: Path) -> Path:
    return tmp_path / ".swarm" / "tasks.db"


def _make_task(store_path: Path, notes: dict, task_id: str = "T-sw4"):
    store = TaskStore(store_path)
    store.create(task_id=task_id, correlation_id=CORR, capability="build.artifact", title="lane", notes=dict(notes))
    store.transition(task_id, "VALIDATED", reason="test walk")
    store.transition(task_id, "PLANNED", reason="test walk")
    store.close()
    return task_id


def _agent():
    return {"id": "A05", "slug": "a05-backend", "max_parallel": 1, "command": "claude"}


@pytest.fixture()
def _no_spawn(monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("session spawn attempted")

    monkeypatch.setattr(swarm_run, "run_agent_headless", _boom)
    monkeypatch.setattr(swarm_run, "dry_run_invocation", lambda *a, **kw: {})


def _run(tmp_path, monkeypatch, status_answers, prior_notes=None):
    store_path = _store(tmp_path)
    notes = {"sandbox": {"project": "app", "profile": "p1"}}
    if prior_notes:
        notes.update(prior_notes)
    tid = _make_task(store_path, notes)
    answers = list(status_answers)

    def status_transport(sandbox_id):
        assert sandbox_id == "sbx-9"
        return {"graph_state": answers.pop(0) if answers else "running"}

    args = SimpleNamespace(
        dry_run=True,
        task_timeout=60,
        runtime="auto",
        sandbox_transport=lambda req: {"sandbox_id": "sbx-9", "state": "active", "session_id": "sess-1"},
        sandbox_status_transport=status_transport,
    )
    events = []
    ctx = SimpleNamespace(emit=lambda kind, payload: events.append((kind, payload)))
    task = TaskStore(store_path).get(tid)
    outcome = swarm_run._execute_one(store_path, task, _agent(), args, ctx, tmp_path, None, None)
    row = TaskStore(store_path).get(tid)
    return outcome, row, events


def test_runner_trace_shows_child_nested_with_loopback(tmp_path, monkeypatch, _no_spawn):
    # claim poll: child conflicted; close poll: child running again — a
    # loop-back across the lane's execution, declared at the parent.
    outcome, row, events = _run(tmp_path, monkeypatch, ["conflicted", "running"])
    assert outcome[2] == "IN_REVIEW"
    kinds = [k for k, _ in events]
    session = dict(events)["sandbox.session"]
    assert session["child_graph_id"] == "realm:sess-1"
    assert session["parent_correlation_id"] == CORR
    assert "graph.child_loopback" in kinds
    loopback = dict(events)["graph.child_loopback"]
    assert loopback["child_from"] == "conflicted" and loopback["child_to"] == "running"
    assert loopback["child_graph_id"] == "realm:sess-1"
    binding = row["notes_json"]["sandbox_binding"]
    assert binding["child_graph_id"] == "realm:sess-1"
    assert binding["child_state"] == "running"


def test_runner_retry_after_child_failure_loops_back_at_claim(tmp_path, monkeypatch, _no_spawn):
    # A previous dispatch recorded the child failed; this dispatch's
    # claim poll finds it queued again: the loop-back spans dispatches.
    prior = {"sandbox_binding": {"sandbox_id": "sbx-9", "state": "active", "project": "app", "profile": "p1",
                                 "session_id": "sess-1", "child_state": "failed"}}
    outcome, row, events = _run(tmp_path, monkeypatch, ["queued", "running"], prior_notes=prior)
    assert outcome[2] == "IN_REVIEW"
    assert "graph.child_loopback" in [k for k, _ in events]
    loopback = dict(events)["graph.child_loopback"]
    assert loopback["child_from"] == "failed" and loopback["child_to"] == "queued"


def test_runner_steady_child_emits_no_loopback(tmp_path, monkeypatch, _no_spawn):
    outcome, row, events = _run(tmp_path, monkeypatch, ["running", "completed"])
    assert outcome[2] == "IN_REVIEW"
    assert "graph.child_loopback" not in [k for k, _ in events]
    assert row["notes_json"]["sandbox_binding"]["child_state"] == "completed"
