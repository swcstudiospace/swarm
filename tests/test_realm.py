"""W3: Realm sandbox lanes — resolver contract and pre-claim dispatch binding.

Fixtures (injectable transports) prove the contract: inactive refuses typed with zero
host side effects (no claim notes, no session spawn), active binds + completes with
sandbox provenance, no requirement never calls the resolver, and an absent Realm is
fail-closed only when a requirement is present. A live end-to-end in-sandbox lane
proof needs a Realm daemon + podman/OpenShell on UAT; that is UAT, not a claim here.
"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT

from swarm import realm
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import TaskStore

CORR = "corr-realm/w3"


def _load_swarm_run():
    spec = importlib.util.spec_from_file_location("swarm_run_under_test", ROOT / "scripts" / "swarm_run.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["swarm_run_under_test"] = module
    spec.loader.exec_module(module)
    return module


swarm_run = _load_swarm_run()


# --- realm unit contract -------------------------------------------------------------------------------------

def test_requirement_absent_or_blank_is_none():
    assert realm.requirement_from_notes({}) is None
    assert realm.requirement_from_notes({"sandbox": {}}) is None
    assert realm.requirement_from_notes({"sandbox": {"project": "  "}}) is None
    assert realm.requirement_from_notes({"sandbox": "x"}) is None
    req = realm.requirement_from_notes({"sandbox": {"project": "app"}})
    assert req == realm.SandboxRequirement(project="app", profile="default")


def test_resolve_inactive_raises_typed_realm_not_active():
    req = realm.SandboxRequirement(project="app", profile="p1")
    resolver = realm.Resolver(transport=lambda r: {"sandbox_id": "sbx-1", "state": "unbound"})
    with pytest.raises(SwarmError) as excinfo:
        resolver.resolve(req)
    err = excinfo.value
    assert err.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(err)
    assert err.details["state"] == "unbound"
    assert err.details["sandbox_id"] == "sbx-1"


def test_resolve_unreachable_raises_typed_realm_not_active():
    req = realm.SandboxRequirement(project="app")

    def dead(_req):
        raise realm.RealmUnavailable("daemon absent")

    with pytest.raises(SwarmError) as excinfo:
        realm.Resolver(transport=dead).resolve(req)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(excinfo.value)
    assert excinfo.value.details["state"] == "unreachable"


def test_resolve_active_returns_binding():
    binding = realm.Resolver(transport=lambda r: {"sandbox_id": "sbx-9", "state": "active",
                                                  "session_id": "sess-1"}).resolve(
        realm.SandboxRequirement(project="app", profile="p1"))
    assert binding.sandbox_id == "sbx-9"
    assert binding.to_record() == {"sandbox_id": "sbx-9", "state": "active", "project": "app",
                                   "profile": "p1", "session_id": "sess-1"}


# The live `realm status` CLI shape (E4, 2026-12-19): state nested at
# `snapshot.state`, `sessionId` flat. The flat fixture shape above is NOT what
# the daemon answers; a reader that only looks flat refuses every live lane.
_LIVE_CLI_ANSWER = {
    "snapshot": {"state": "active", "reason": "container running",
                 "lastTransitionAt": "2026-12-18T10:45:32.631Z"},
    "display": {"label": "realm active", "reason": "container running"},
    "mode": "fail-closed",
    "boundRoot": "/root/src/repos/agent-swarm",
    "sessionId": "p523b38a4814c",
    "usage": {"checkpoints": 0},
}


def test_resolve_reads_live_cli_status_shape():
    binding = realm.Resolver(transport=lambda r: dict(_LIVE_CLI_ANSWER)).resolve(
        realm.SandboxRequirement(project="agent-swarm"))
    assert binding.state == "active"
    assert binding.session_id == "p523b38a4814c"
    assert binding.to_record()["session_id"] == "p523b38a4814c"


def test_resolve_live_cli_inactive_shape_still_refuses_typed():
    answer = dict(_LIVE_CLI_ANSWER)
    answer["snapshot"] = {"state": "stopping"}
    with pytest.raises(SwarmError) as excinfo:
        realm.Resolver(transport=lambda r: answer).resolve(realm.SandboxRequirement(project="app"))
    assert excinfo.value.code is ErrorCode.E_DEP
    assert excinfo.value.details["state"] == "stopping"


def test_poll_lane_state_reads_live_cli_status_shape():
    poll = realm.poll_lane_state("agent-swarm", status_transport=lambda sid: dict(_LIVE_CLI_ANSWER))
    assert poll["realm_state"] == "active"
    assert poll["lane_state"] == "running"
    assert poll["waiting_on_realm"] is False


@pytest.mark.parametrize("reply", ["inactive", "not active", "REALM_NOT_ACTIVE", "error: session is not active"])
def test_prose_status_reply_is_not_read_as_active(reply):
    with pytest.raises(realm.RealmUnavailable):
        realm._parse_status(reply)


@pytest.mark.parametrize("reply", ["active\n", "state: active", '{"state": "active"}'])
def test_whole_state_reply_is_accepted(reply):
    assert realm._parse_status(reply)["state"] == "active"


def test_default_transport_absent_binary_is_realm_not_active(monkeypatch):
    monkeypatch.setenv("REALM_BIN", "/definitely/not/here/realm-xyz")
    with pytest.raises(SwarmError) as excinfo:
        realm.Resolver().resolve(realm.SandboxRequirement(project="app"))
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(excinfo.value)


def test_exec_in_sandbox_with_injected_transport():
    seen = {}

    def fake(sandbox_id, argv):
        seen["sandbox_id"], seen["argv"] = sandbox_id, argv
        return {"result": {"exit": 0}}

    out = realm.exec_in_sandbox("sbx-9", ["echo", "hi"], exec_transport=fake)
    assert out == {"result": {"exit": 0}}
    assert seen == {"sandbox_id": "sbx-9", "argv": ["echo", "hi"]}


def test_exec_in_sandbox_rejects_bad_argv():
    with pytest.raises(SwarmError) as excinfo:
        realm.exec_in_sandbox("sbx", [])
    assert excinfo.value.code is ErrorCode.E_INPUT


# --- dispatch binding --------------------------------------------------------------------------------------

def _store(tmp_path: Path) -> Path:
    return tmp_path / ".swarm" / "tasks.db"


def _make_task(store_path: Path, notes: dict, task_id: str = "T-realm"):
    store = TaskStore(store_path)
    store.create(task_id=task_id, correlation_id=CORR, capability="build.artifact",
                 title="lane", notes=dict(notes))
    store.transition(task_id, "VALIDATED", reason="test walk")
    store.transition(task_id, "PLANNED", reason="test walk")
    store.close()
    return task_id


def _args(transport):
    return SimpleNamespace(dry_run=True, task_timeout=60, runtime="auto",
                           sandbox_transport=transport)


def _agent():
    return {"id": "A05", "slug": "a05-backend", "max_parallel": 1, "command": "claude"}


def _ctx():
    events = []

    def emit(kind, payload):
        events.append((kind, payload))

    return SimpleNamespace(emit=emit), events


@pytest.fixture()
def _no_spawn(monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("session spawn attempted")

    monkeypatch.setattr(swarm_run, "run_agent_headless", _boom)
    monkeypatch.setattr(swarm_run, "dry_run_invocation", lambda *a, **kw: {})


def test_inactive_refuses_before_claim_with_zero_side_effects(tmp_path, monkeypatch, _no_spawn):
    store_path = _store(tmp_path)
    tid = _make_task(store_path, {"sandbox": {"project": "app", "profile": "p1"}})
    ctx, events = _ctx()
    task = TaskStore(store_path).get(tid)
    outcome = swarm_run._execute_one(store_path, task, _agent(), _args(
        lambda req: {"sandbox_id": "sbx-1", "state": "connecting"}), ctx, tmp_path, None, None)
    assert outcome[2] == "FAILED"
    row = TaskStore(store_path).get(tid)
    assert row["state"] == "FAILED"
    notes = row["notes_json"]
    assert "sandbox_binding" not in notes, "no claim record gains sandbox on refusal"
    assert "running" not in notes, "no claim/running notes written"
    assert notes.get("sandbox") == {"project": "app", "profile": "p1"}, "requirement untouched"
    kinds = [k for k, _ in events]
    assert "sandbox.refused" in kinds
    refused = dict(events)[ "sandbox.refused"]
    assert refused["state"] == "connecting"
    assert "REALM_NOT_ACTIVE" in refused["reason"]


def test_active_binds_claim_and_names_sandbox(tmp_path, monkeypatch, _no_spawn):
    store_path = _store(tmp_path)
    tid = _make_task(store_path, {"sandbox": {"project": "app", "profile": "p1"}})
    ctx, events = _ctx()
    task = TaskStore(store_path).get(tid)
    outcome = swarm_run._execute_one(store_path, task, _agent(), _args(
        lambda req: {"sandbox_id": "sbx-9", "state": "active", "session_id": "sess-1"}),
        ctx, tmp_path, None, None)
    assert outcome[2] == "IN_REVIEW", "active lane completes"
    row = TaskStore(store_path).get(tid)
    binding = row["notes_json"]["sandbox_binding"]
    assert binding["sandbox_id"] == "sbx-9"
    assert binding["session_id"] == "sess-1"
    kinds = [k for k, _ in events]
    assert "sandbox.session" in kinds, "tee event carries the Realm audit join"
    session = dict(events)["sandbox.session"]
    assert session["sandbox_id"] == "sbx-9" and session["session_id"] == "sess-1"
    from swarm import substrate_handoff
    assert substrate_handoff.sandbox_provenance_of(row) == "sandbox_id=sbx-9 session_id=sess-1"
    b = substrate_handoff.boundary(round_="dispatch@T", part="dep:D", sender="A05", receiver="A06",
                                   node_id="T", goal="g", dod=[], files=[], blockers=[],
                                   body="hello", occurred_at=1.0,
                                   provenance=substrate_handoff.sandbox_provenance_of(row))
    assert "sandbox provenance: sandbox_id=sbx-9 session_id=sess-1" in b.notes


def test_no_requirement_never_calls_resolver(tmp_path, monkeypatch, _no_spawn):
    store_path = _store(tmp_path)
    tid = _make_task(store_path, {})
    calls = []

    def transport(req):
        calls.append(req)
        raise AssertionError("resolver must not be called without a requirement")

    ctx, events = _ctx()
    task = TaskStore(store_path).get(tid)
    outcome = swarm_run._execute_one(store_path, task, _agent(), _args(transport),
                                     ctx, tmp_path, None, None)
    assert outcome[2] == "IN_REVIEW"
    assert calls == []
    row = TaskStore(store_path).get(tid)
    assert "sandbox_binding" not in row["notes_json"]
    assert "sandbox.session" not in [k for k, _ in events]
