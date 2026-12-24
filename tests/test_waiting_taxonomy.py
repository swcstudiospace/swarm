"""SW-9 (SPE-45267): foreign-state fluency — the waiting taxonomy
completed (realm / foreign / bus / plane), the stall verdict
(HELD vs stalled, holding project named), and orch_status
explaining a multi-project run's every waiting node.

Lifecycle/telemetry patterns mirror tests/test_waiting_on_realm.py
(the X8 suite whose deferred follow-up this phase is).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swarm import waiting  # noqa: E402
from swarm.clock import FakeClock  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.lifecycle import (  # noqa: E402
    TRANSITIONS,
    WAIT_BUS,
    WAIT_FOREIGN,
    WAIT_KIND_STATES,
    WAIT_KINDS,
    WAIT_PLANE,
    RunEvent,
    RunState,
    can_transition,
    next_state,
)
from swarm.telemetry import Telemetry, build_snapshot  # noqa: E402

CORR = "corr-sw9"


@pytest.fixture()
def prod(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.delenv("SWARM_POOL_STALL_S", raising=False)
    return Telemetry(root=tmp_path, clock=FakeClock(), tee=False, correlation_id=CORR)


def _row(run_id, state, *, state_elapsed_s=3600.0, **extra):
    row = {"run_id": run_id, "task_id": run_id.rsplit(".a", 1)[0], "agent": "a21-cluster-ops", "state": state,
           "attempt": 1, "elapsed_s": state_elapsed_s, "state_elapsed_s": state_elapsed_s,
           "since_activity_s": None, "stalled": False, "activity": None, "tool_calls": 0, "last_tool": None,
           "parent": None, "handover_in": None, "handover_out": None, "error": None}
    row.update(extra)
    return row


def _snapshot(rows):
    return build_snapshot(rows, correlation_id=CORR, seq=1, updated_wall=1_700_000_000.0, elapsed_s=10.0,
                          max_parallel=4, effective_parallel=2, degraded=None)


# ---- lifecycle: kinds + kind-bound resolution (SPE-45269) -------------------

@pytest.mark.parametrize("kind,event", [(WAIT_FOREIGN, RunEvent.FOREIGN_RESOLVED),
                                        (WAIT_BUS, RunEvent.BUS_RESOLVED),
                                        (WAIT_PLANE, RunEvent.PLANE_RESOLVED)])
def test_new_wait_kinds_resolve_only_through_their_own_event(kind, event):
    assert kind in WAIT_KINDS
    # F-24/F-26: legacy `waiting` has no direct resolution edges; refine
    # into the kind state first, then resolve through its own event.
    kind_state = WAIT_KIND_STATES[kind]
    assert (RunState.WAITING, event) not in TRANSITIONS
    assert TRANSITIONS[(kind_state, event)] is RunState.RUNNING
    assert next_state(kind_state, event.value, wait_kind=kind) is RunState.RUNNING
    with pytest.raises(SwarmError) as ei:
        next_state("waiting", event.value, wait_kind=kind)
    assert ei.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as ei:
        next_state(kind_state, event.value, wait_kind="input")
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert can_transition("waiting", event.value, wait_kind=kind) is False
    assert can_transition(kind_state, event.value, wait_kind="input") is False
    assert can_transition("running", event.value, wait_kind=kind) is False


# ---- telemetry: derivation with the foreign state attached (SPE-45269) -------

def test_producer_wait_detail_reaches_the_reason(prod):
    prod.run_queued("T1.a1", "a21-cluster-ops")
    prod.run_started("T1.a1", sid="s1", runtime="omp")
    prod.transition("T1.a1", "await_foreign", wait_kind="foreign",
                    wait_detail={"project": "ultrathink", "foreign_state": "offered", "dispatch_id": "fd-T1-a1"})
    run = prod.snapshot()["runs"][0]
    assert run["waiting_reason"] == {"kind": "foreign", "detail": {
        "project": "ultrathink", "foreign_state": "offered", "dispatch_id": "fd-T1-a1"}}
    prod.transition("T1.a1", "foreign_resolved")
    assert prod.snapshot()["runs"][0]["state"] == "running"


def test_snapshot_derives_each_foreign_kind_with_its_state():
    doc = _snapshot([
        _row("Tf.a1", "waiting", wait_kind="foreign",
             wait_detail={"project": "realm", "foreign_state": "claimed", "dispatch_id": "fd-Tf-a1"}),
        _row("Tb.a1", "waiting", wait_kind="bus",
             wait_detail={"project": "gsd", "foreign_state": "pending", "item_id": "htil-7", "burn_s": 120.0}),
        _row("Tp.a1", "waiting", wait_kind="plane",
             wait_detail={"foreign_state": "down", "plane": "mac"}),
    ])
    reasons = {r["task_id"]: r["waiting_reason"] for r in doc["runs"]}
    assert reasons["Tf"] == {"kind": "foreign", "detail": {
        "project": "realm", "foreign_state": "claimed", "dispatch_id": "fd-Tf-a1"}}
    assert reasons["Tb"]["kind"] == "bus"
    assert reasons["Tb"]["detail"]["item_id"] == "htil-7" and reasons["Tb"]["detail"]["burn_s"] == 120.0
    assert reasons["Tp"] == {"kind": "plane", "detail": {
        "project": "substrate", "foreign_state": "down", "plane": "mac"}}


# ---- the stall verdict (SPE-45271) -------------------------------------------

def test_fully_foreign_explained_pool_is_held_and_names_its_holders():
    doc = _snapshot([
        _row("Tf.a1", "waiting", wait_kind="foreign",
             wait_detail={"project": "ultrathink", "foreign_state": "offered"}),
        _row("Tr.a1", "waiting", wait_kind="realm",
             wait_detail={"foreign_state": "conflicted", "sandbox_id": "sbx-1"}),
        _row("Tb.a1", "waiting", wait_kind="bus",
             wait_detail={"project": "gsd", "foreign_state": "pending", "item_id": "htil-1", "burn_s": 30.0}),
        _row("Tp.a1", "waiting", wait_kind="plane", wait_detail={"foreign_state": "down", "plane": "vps-tei"}),
    ])
    pool = doc["pool"]
    assert pool["stalled"] is True
    assert pool["stall_verdict"] == "held"
    assert pool["held_by"] == ["gsd", "realm", "substrate", "ultrathink"]


def test_one_unexplained_wait_makes_the_pool_stalled():
    doc = _snapshot([
        _row("Tf.a1", "waiting", wait_kind="foreign",
             wait_detail={"project": "ultrathink", "foreign_state": "offered"}),
        _row("Td.a1", "waiting", wait_kind="dependency", deps=["T-x"]),
    ])
    pool = doc["pool"]
    assert pool["stall_verdict"] == "stalled"
    assert "held_by" not in pool


# ---- orch_status explanation (SPE-45273) --------------------------------------

def _task(tid, state, **notes):
    return {"task_id": tid, "state": state, "notes_json": notes}


def test_explain_waiting_covers_the_whole_taxonomy():
    tasks = [
        _task("T-foreign", "BLOCKED", foreign_wait={
            "state": "waiting-on-foreign", "dispatch_id": "fd-T-foreign-a1",
            "executor": {"kind": "ultrathink", "target": "uplift"}, "foreign_state": "offered",
            "claimed_by": None, "lease_expires_at": None}),
        _task("T-realm", "IN_PROGRESS", sandbox_binding={
            "child_graph_id": "realm:session-1", "child_state": "conflicted"}),
        _task("T-bus", "BLOCKED", bus_wait={
            "item_id": "htil-9", "project": "gsd", "sla_class": "standard", "created_s": 1000.0}),
        _task("T-plane", "BLOCKED", plane_wait={"plane": "mac", "state": "down"}),
        _task("T-done", "DONE", foreign_wait={  # terminal: stale evidence is not a wait
            "state": "waiting-on-foreign", "executor": {"kind": "realm"}, "foreign_state": "offered"}),
        _task("T-plain", "BLOCKED"),  # blocked without foreign evidence: unexplained, absent
    ]
    out = waiting.explain_waiting(tasks, now_s=1300.0)
    by_id = {w["task_id"]: w for w in out}
    assert set(by_id) == {"T-foreign", "T-realm", "T-bus", "T-plane"}
    assert by_id["T-foreign"]["kind"] == "foreign" and by_id["T-foreign"]["project"] == "ultrathink"
    assert by_id["T-foreign"]["foreign_state"] == "offered"
    assert by_id["T-realm"]["kind"] == "realm" and by_id["T-realm"]["foreign_state"] == "conflicted"
    assert by_id["T-bus"]["kind"] == "bus" and by_id["T-bus"]["project"] == "gsd"
    assert by_id["T-bus"]["burn_s"] == 300.0  # fsm_map.htil_burn over the attached window
    assert by_id["T-plane"]["kind"] == "plane" and by_id["T-plane"]["project"] == "substrate"
    assert by_id["T-plane"]["foreign_state"] == "down"


def test_orch_status_explains_a_multi_project_run(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    from swarm.taskstore import TaskStore

    store = TaskStore(tmp_path / ".swarm" / "tasks.db")

    def make(tid, agent, state, **notes):
        store.create(task_id=tid, correlation_id=CORR, capability="code.backend", agent_id=agent,
                     title=f"{tid} work", notes=notes)
        store.transition(tid, "VALIDATED")
        store.transition(tid, "PLANNED")
        if state != "PLANNED":
            store.transition(tid, state)

    make("T-foreign", "A05", "BLOCKED", gates=[], foreign_wait={
        "state": "waiting-on-foreign", "dispatch_id": "fd-T-foreign-a1",
        "executor": {"kind": "ultrathink", "target": "uplift"}, "foreign_state": "claimed",
        "claimed_by": "ultrathink-worker", "lease_expires_at": "2026-12-07T01:00:00Z"})
    make("T-realm", "A21", "BLOCKED", gates=[], sandbox_binding={
        "child_graph_id": "realm:session-9", "child_state": "reconciling"})
    make("T-bus", "A01", "BLOCKED", gates=[], bus_wait={
        "item_id": "htil-3", "project": "gsd", "sla_class": "standard", "created_s": 1.0})
    make("T-plane", "A09", "BLOCKED", gates=[], plane_wait={"plane": "vps-tei", "state": "down"})

    spec = importlib.util.spec_from_file_location("orch_status_sw9", ROOT / "scripts" / "orch_status.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "RELEASE_BINARY", tmp_path / "no-release" / "gsd_engine")
    # The explanation is orch_status's Python-only --waiting mode (the
    # default read route's bytes are frozen against the Rust engine).
    args = SimpleNamespace(history=None, verify=None, transition=None, ingest=None, waiting=True)
    out = mod.run(args, SimpleNamespace(root=tmp_path, correlation_id=CORR))
    explained = {w["task_id"]: w for w in out["waiting"]}
    assert set(explained) == {"T-foreign", "T-realm", "T-bus", "T-plane"}
    assert explained["T-foreign"]["project"] == "ultrathink" and explained["T-foreign"]["foreign_state"] == "claimed"
    assert explained["T-realm"]["project"] == "realm" and explained["T-realm"]["foreign_state"] == "reconciling"
    assert explained["T-bus"]["project"] == "gsd" and explained["T-bus"]["burn_s"] > 0
    assert explained["T-plane"]["project"] == "substrate" and explained["T-plane"]["foreign_state"] == "down"
    assert "waiting: T-foreign on foreign/ultrathink (claimed)" in out["summary"]
