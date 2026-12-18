"""E3 (P-SPE-20 Phase 5): Realm lanes wired into interactive session spawn.

The interactive spawn path is `scripts/orch_assign.py`: the signed assignment it
hands out is what authorises A01's host `task` spawn in an interactive session.
Spawn-path tests with the injectable transport prove, for both spawn paths'
shared gate (`swarm.realm.resolve_spawn_lane`) and for the interactive path
itself:

- lane taken when required + active: the assignment is produced, its prompt
  carries the sandbox lane section, and the result records the binding;
- typed refusal, task unclaimed, when inactive: `E_DEP, REALM_NOT_ACTIVE`,
  no assignment is produced and the stored task is byte-identical (this
  operation never claims or mutates; a refused lane spawns nothing);
- no requirement: the transport is never called and the assignment is
  exactly as before (no `sandbox_binding`).

A live end-to-end in-sandbox lane proof is E4's UAT, not a claim here.
"""
import importlib.util
import sys
from types import SimpleNamespace

import pytest

from conftest import ROOT
from test_controller_bootstrap import _signer

from swarm import realm
from swarm.errors import ErrorCode, SwarmError
from swarm.script_base import Ctx
from swarm.taskstore import TaskStore

CORR = "fixture-correlation"
ACTIVE = lambda req: {"sandbox_id": "sbx-9", "state": "active", "session_id": "sess-1"}  # noqa: E731
INACTIVE = lambda req: {"sandbox_id": "sbx-1", "state": "connecting"}  # noqa: E731


# --- the shared spawn gate -----------------------------------------------------------------------------

def test_gate_no_requirement_never_calls_transport():
    calls = []

    def transport(req):
        calls.append(req)
        raise AssertionError("transport must not be called without a requirement")

    assert realm.resolve_spawn_lane({}, transport=transport) is None
    assert realm.resolve_spawn_lane(None, transport=transport) is None
    assert realm.resolve_spawn_lane({"sandbox": {}}, transport=transport) is None
    assert calls == []


def test_gate_active_returns_binding():
    binding = realm.resolve_spawn_lane({"sandbox": {"project": "app", "profile": "p1"}},
                                       transport=ACTIVE)
    assert binding is not None
    assert binding.to_record() == {"sandbox_id": "sbx-9", "state": "active", "project": "app",
                                   "profile": "p1", "session_id": "sess-1"}


def test_gate_inactive_raises_typed_refusal():
    with pytest.raises(SwarmError) as excinfo:
        realm.resolve_spawn_lane({"sandbox": {"project": "app"}}, transport=INACTIVE)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(excinfo.value)
    assert excinfo.value.details["state"] == "connecting"


def test_gate_unreachable_raises_typed_refusal():
    def dead(_req):
        raise realm.RealmUnavailable("daemon absent")

    with pytest.raises(SwarmError) as excinfo:
        realm.resolve_spawn_lane({"sandbox": {"project": "app"}}, transport=dead)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(excinfo.value)
    assert excinfo.value.details["state"] == "unreachable"


# --- the interactive spawn path (orch_assign) ----------------------------------------------------------

@pytest.fixture
def operation(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for name in ("SWARM_CHILD", "SWARM_AGENT_SESSION", "SWARM_AGENT", "SWARM_TASK_ID",
                 "SWARM_CORRELATION_ID", "SWARM_ALLOW_INSECURE_DEV_KEY", "SUBSTRATE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SWARM_SIGNING_KEY", raising=False)
    _signer(tmp_path, monkeypatch)
    spec = importlib.util.spec_from_file_location("orch_assign_spawn_test", ROOT / "scripts" / "orch_assign.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["orch_assign_spawn_test"] = module
    spec.loader.exec_module(module)
    return module


def _task(root, notes):
    store = TaskStore(root=root)
    store.create(task_id="SPEC-req", correlation_id=CORR, agent_id="A02",
                 capability="req.spec", title="Spawn lane task",
                 inputs=[{"kind": "resource", "uri": "fixture://brief"}],
                 acceptance=["Stored acceptance"], risk_class="medium", priority="P1",
                 budget={"max_wall_s": 137, "max_tokens": 911, "max_cost_usd": 2}, notes=notes)
    for next_state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
        store.transition("SPEC-req", next_state)
    return store


def _run(operation, root, transport):
    args = SimpleNamespace(sandbox_transport=transport)
    return operation.run(args, Ctx("A01", "orch_assign", "SPEC-req", CORR, False, root))


def test_interactive_active_lane_taken(operation, tmp_path):
    store = _task(tmp_path, {"sandbox": {"project": "app", "profile": "p1"},
                             "brief_excerpt": "lane brief"})
    before = store.get("SPEC-req")
    result = _run(operation, tmp_path, ACTIVE)
    assert result["status"] == "ok" and result["assignment_verified"] is True
    assert result["sandbox_binding"] == {"sandbox_id": "sbx-9", "state": "active",
                                         "project": "app", "profile": "p1",
                                         "session_id": "sess-1"}
    assert "## Realm sandbox lane" in result["prompt"]
    assert "sbx-9" in result["prompt"]
    assert "exec_in_sandbox" in result["prompt"]
    # the read-only spawn path records the binding on the assignment, never in the store
    assert store.get("SPEC-req") == before


def test_interactive_inactive_refused_typed_task_unclaimed(operation, tmp_path):
    store = _task(tmp_path, {"sandbox": {"project": "app", "profile": "p1"}})
    before = store.get("SPEC-req")
    history = store.history("SPEC-req")
    with pytest.raises(SwarmError) as excinfo:
        _run(operation, tmp_path, INACTIVE)
    err = excinfo.value
    assert err.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(err)
    assert err.details["state"] == "connecting"
    # unclaimed/unspawned: no assignment was produced and the stored task is untouched
    assert store.get("SPEC-req") == before
    assert store.history("SPEC-req") == history


def test_interactive_unreachable_refused_typed(operation, tmp_path):
    store = _task(tmp_path, {"sandbox": {"project": "app"}})
    before = store.get("SPEC-req")

    def dead(_req):
        raise realm.RealmUnavailable("daemon absent")

    with pytest.raises(SwarmError) as excinfo:
        _run(operation, tmp_path, dead)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "REALM_NOT_ACTIVE" in str(excinfo.value)
    assert store.get("SPEC-req") == before


def test_interactive_no_requirement_never_calls_transport(operation, tmp_path):
    _task(tmp_path, {"brief_excerpt": "plain brief"})
    calls = []

    def transport(req):
        calls.append(req)
        raise AssertionError("transport must not be called without a requirement")

    result = _run(operation, tmp_path, transport)
    assert result["status"] == "ok"
    assert "sandbox_binding" not in result
    assert "Realm sandbox lane" not in result["prompt"]
    assert calls == []
