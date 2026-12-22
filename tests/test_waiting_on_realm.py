"""X8: waiting-on-realm — the `realm` wait kind, `realm_resolved`, and the lane-wiring fixture.

A sandboxed lane whose supervisor reports `conflicted`/`reconciling` (via the
injectable status transport in `swarm.realm`, read-only) enters WAITING with
`wait_kind="realm"`; `REALM_RESOLVED` returns it to RUNNING. The live view
carries the waiting-on-realm candidacy (reason + raw Realm state attached) on
the run row, and the new kind/event are registered in the loop-contract
registry. Additive: every pre-existing lifecycle transition is pinned intact.

Surfacing history: X8 originally shipped with the derived `waiting_reason`
for `wait_kind="realm"` falling back to `capacity/unclassified` and an
all-held-on-realm pool reading `stall_verdict="stalled"`, with the
reason-kind promotion + held classification declared a deferred, owned
follow-up. SW-9 (SPE-45267) is that follow-up: `realm` is a first-class
reason kind with the raw Realm state attached, an all-realm pool reads
`stall_verdict="held"` with `held_by=["realm"]`, and the fixtures below
pin the NEW verdicts — the change was made as the deliberate diff X8
anticipated.
"""
import json
from pathlib import Path

import pytest

from swarm import realm
from swarm.clock import FakeClock
from swarm.errors import ErrorCode, SwarmError
from swarm.lifecycle import (
    RunEvent,
    RunState,
    TRANSITIONS,
    WAIT_INPUT,
    WAIT_KINDS,
    WAIT_REALM,
    _WAIT_KIND_REQUIRED,
    allowed_events,
    can_transition,
    next_state,
)
from swarm.loop_contract import extract_tables
from swarm.schema import load_schema, validate
from swarm.telemetry import Telemetry, _WAIT_KIND_TO_REASON, build_snapshot


# ---- fixtures -------------------------------------------------------------------------------------------------------
def _transport_for(raw_answer):
    """Injectable status-transport fixture: one raw Realm answer, read-only."""

    def _transport(sandbox_id):
        assert sandbox_id == "sbx-9"
        return dict(raw_answer)

    return _transport


@pytest.fixture(autouse=True)
def _default_stall_threshold(monkeypatch):
    monkeypatch.delenv("SWARM_POOL_STALL_S", raising=False)  # default 600s; fixtures wait 3600s


@pytest.fixture()
def prod(tmp_path, monkeypatch):
    """Isolated producer: its own SWARM_DIR, FakeClock, no substrate tee."""
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.delenv("SWARM_POOL_STALL_S", raising=False)
    tel = Telemetry(root=tmp_path, clock=FakeClock(), tee=False, correlation_id="corr-x8")
    return tel


def _row(run_id, state, *, state_elapsed_s=3600.0, **extra):
    row = {"run_id": run_id, "task_id": run_id.rsplit(".a", 1)[0], "agent": "a21-cluster-ops", "state": state,
           "attempt": 1, "elapsed_s": state_elapsed_s, "state_elapsed_s": state_elapsed_s,
           "since_activity_s": None, "stalled": False, "activity": None, "tool_calls": 0, "last_tool": None,
           "parent": None, "handover_in": None, "handover_out": None, "error": None}
    row.update(extra)
    return row


def _snapshot(rows):
    return build_snapshot(rows, correlation_id="corr-x8", seq=1, updated_wall=1_700_000_000.0, elapsed_s=10.0,
                          max_parallel=4, effective_parallel=2, degraded=None)


# ---- kind and event registration ------------------------------------------------------------------------------------
def test_realm_kind_names_the_x8_dialect_kind():
    assert WAIT_REALM == realm.WAIT_REALM_KIND == "realm"
    assert WAIT_REALM in WAIT_KINDS
    assert RunEvent.REALM_RESOLVED.value == "realm_resolved"


def test_realm_resolved_returns_a_realm_wait_to_running():
    # F-24: no direct resolution from legacy waiting; refine first.
    assert (RunState.WAITING, RunEvent.REALM_RESOLVED) not in TRANSITIONS
    assert TRANSITIONS[(RunState.WAITING_REALM, RunEvent.REALM_RESOLVED)] is RunState.RUNNING
    assert _WAIT_KIND_REQUIRED[RunEvent.REALM_RESOLVED] == WAIT_REALM
    assert next_state(next_state("waiting", "await_realm", wait_kind="realm"),
                      "realm_resolved", wait_kind=WAIT_REALM) is RunState.RUNNING


def test_mapping_entry_routes_realm_to_the_realm_reason():
    assert _WAIT_KIND_TO_REASON[WAIT_REALM] == "realm"


# ---- fail-closed wait-kind rules ------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [None, "dependency", "input"])
def test_realm_resolved_rejects_every_other_kind(bad):
    with pytest.raises(SwarmError) as ei:
        next_state("waiting", "realm_resolved", wait_kind=bad)
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert can_transition("waiting", "realm_resolved", wait_kind=bad) is False


@pytest.mark.parametrize("event", ["deps_satisfied", "input_received"])
def test_other_waiting_resolutions_reject_the_realm_kind(event):
    with pytest.raises(SwarmError):
        next_state("waiting", event, wait_kind="realm")
    assert can_transition("waiting", event, wait_kind="realm") is False


def test_realm_resolution_never_widens_other_states():
    assert can_transition("running", "realm_resolved", wait_kind="realm") is False
    assert can_transition("queued", "realm_resolved", wait_kind="realm") is False


def test_allowed_events_filters_by_realm_kind():
    # F-24/F-26: from legacy waiting only the matching await_* entry is
    # advertised (resolutions require refinement into the kind state).
    realm_events = {e.value for e in allowed_events("waiting", wait_kind="realm")}
    input_events = {e.value for e in allowed_events("waiting", wait_kind=WAIT_INPUT)}
    assert realm_events == {"await_realm", "realm_resolved", "cancel", "deadline_exceeded", "finish_error"}
    assert input_events == {"await_input", "input_received", "cancel", "deadline_exceeded", "finish_error"}
    assert {e.value for e in allowed_events("waiting")} == realm_events | input_events | {
        e.value for e in allowed_events("waiting", wait_kind="dependency")} | {
        e.value for e in allowed_events("waiting", wait_kind="foreign")} | {
        e.value for e in allowed_events("waiting", wait_kind="bus")} | {
        e.value for e in allowed_events("waiting", wait_kind="plane")}


# ---- lane wiring: conflicted supervisor -> WAITING(realm) -> REALM_RESOLVED -> RUNNING ------------------------------
def test_conflicted_lane_waits_on_realm_and_resolves_to_running(prod):
    poll = realm.poll_lane_state("sbx-9", status_transport=_transport_for({"graph_state": "conflicted"}))
    assert poll["waiting_on_realm"] is True and poll["realm_state"] == "conflicted"
    candidate = realm.waiting_on_realm_candidate(poll)
    assert candidate["kind"] == "realm"
    assert candidate["detail"]["reason"] == realm.WAITING_ON_REALM == "waiting-on-realm"

    prod.run_queued("T9realm.a1", "a21-cluster-ops")
    prod.run_started("T9realm.a1", sid="s1", runtime="omp")
    # The supervisor reports conflicted: the lane waits on realm, candidacy attached to the report.
    assert prod.transition("T9realm.a1", "await_realm", wait_kind="realm",
                           reason="waiting-on-realm: conflicted on sbx-9") is RunState.WAITING_REALM
    waiting = prod.snapshot()["runs"][0]
    assert waiting["state"] == "waiting_realm" and waiting["wait_kind"] == "realm"

    # The lane reconciles and resolves: back to RUNNING, the wait kind cleared.
    assert prod.transition("T9realm.a1", "realm_resolved", reason="realm reconciled on sbx-9") is RunState.RUNNING
    running = prod.snapshot()["runs"][0]
    assert running["state"] == "running" and "wait_kind" not in running


def test_reconciling_lane_waits_on_realm(prod):
    poll = realm.poll_lane_state("sbx-9", status_transport=_transport_for({"graph_state": "reconciling"}))
    assert realm.waiting_on_realm_candidate(poll)["detail"]["realm_state"] == "reconciling"
    prod.run_queued("T9rec.a1", "a21-cluster-ops")
    prod.run_started("T9rec.a1", sid="s1", runtime="omp")
    assert prod.transition("T9rec.a1", "await_realm", wait_kind="realm",
                           reason="waiting-on-realm: reconciling on sbx-9") is RunState.WAITING_REALM
    assert prod.snapshot()["runs"][0]["wait_kind"] == "realm"


# ---- live view: waiting-on-realm reason with Realm state attached, schema accepts the new kind ----------------------
def test_live_view_carries_the_candidacy_and_accepts_the_new_kind():
    poll = realm.poll_lane_state("sbx-9", status_transport=_transport_for({"graph_state": "conflicted"}))
    candidate = realm.waiting_on_realm_candidate(poll)
    doc = _snapshot([_row("T9realm.a1", "waiting", wait_kind="realm", waiting_on_realm=candidate,
                          state_elapsed_s=60.0)])
    run = doc["runs"][0]
    assert run["wait_kind"] == "realm"
    assert run["waiting_on_realm"]["detail"] == {
        "reason": "waiting-on-realm", "sandbox_id": "sbx-9", "realm_state": "conflicted",
        "lane_state": "waiting", "mapping_version": realm.X8MAPPING_VERSION}
    # SW-9: the derived `waiting_reason` is the first-class realm kind,
    # with the raw Realm state from the candidacy attached.
    assert run["waiting_reason"] == {"kind": "realm", "detail": {
        "project": "realm", "foreign_state": "conflicted", "sandbox_id": "sbx-9"}}
    assert validate(doc, load_schema("swarm.live.v1")) == []


def test_producer_snapshot_with_realm_wait_validates_against_the_live_schema(prod):
    prod.run_queued("T9realm.a1", "a21-cluster-ops")
    prod.run_started("T9realm.a1", sid="s1", runtime="omp")
    prod.transition("T9realm.a1", "await_realm", wait_kind="realm", reason="waiting-on-realm: conflicted")
    doc = prod.snapshot()
    assert doc["runs"][0]["wait_kind"] == "realm"
    assert validate(doc, load_schema("swarm.live.v1")) == []


# ---- stall verdict: all-held-on-realm reads exactly like all-held-on-input ------------------------------------------
def test_all_realm_waiting_pool_is_held_after_sw9_unlike_the_input_pool():
    """Verdict after SW-9: the all-realm pool is `held` (a foreign-explained
    wait is a legitimate hold, and `held_by` names the holding project);
    the all-input pool still reads `stalled`, unchanged. X8 pinned
    `stalled` for both until this owned follow-up landed.
    """
    privileged = {"wait_kind": "realm", "state_elapsed_s": 3600.0}
    realm_doc = _snapshot([_row(f"T{i}.a1", "waiting", **privileged) for i in range(3)])
    input_doc = _snapshot([_row(f"T{i}.a1", "waiting", wait_kind="input", state_elapsed_s=3600.0) for i in range(3)])
    assert realm_doc["pool"]["stalled"] is True
    assert realm_doc["pool"]["stall_verdict"] == "held"
    assert realm_doc["pool"]["held_by"] == ["realm"]
    assert input_doc["pool"]["stall_verdict"] == "stalled"


# ---- registry pins the new kind/event; every pre-existing transition is intact ---------------------------------------
def test_registry_pins_the_realm_kind_and_event():
    doc = json.loads((Path(__file__).resolve().parent.parent
                      / "swarm" / "loop_contract_registry.json").read_text(encoding="utf-8"))
    entry = doc["tables"]["swarm.lifecycle"]
    assert "realm_resolved" in entry["events"]
    assert {"event": "realm_resolved", "from": "waiting_realm", "to": "running"} in entry["transitions"]
    assert {"event": "realm_resolved", "from": "waiting", "to": "running"} not in entry["transitions"]  # F-24
    # The stored table is exactly what the live code generates (guards text is
    # owned by the loop-contract module and is unchanged by this unit).
    assert entry == extract_tables()["swarm.lifecycle"]


def test_pre_existing_lifecycle_table_is_unchanged():
    intact = {("waiting", "cancel", None): "cancelled",
              ("waiting", "deadline_exceeded", None): "timed_out",
              ("waiting", "finish_error", None): "failed",
              ("queued", "slot_acquired", None): "starting",
              ("queued", "cancel", None): "cancelled",
              ("queued", "deadline_exceeded", None): "timed_out",
              ("starting", "process_started", None): "running",
              ("starting", "finish_error", None): "failed",
              ("starting", "cancel", None): "cancelled",
              ("starting", "deadline_exceeded", None): "timed_out",
              ("running", "await_input", None): "waiting_input",
              ("running", "begin_handoff", None): "handing_off",
              ("running", "finish_ok", None): "completed",
              ("running", "finish_error", None): "failed",
              ("running", "cancel", None): "cancelled",
              ("running", "deadline_exceeded", None): "timed_out",
              ("handing_off", "handoff_done", None): "completed",
              ("handing_off", "finish_error", None): "failed",
              ("handing_off", "cancel", None): "cancelled",
              ("handing_off", "deadline_exceeded", None): "timed_out"}
    for (state, event, kind), target in intact.items():
        assert next_state(state, event, wait_kind=kind).value == target
    # F-16: deps/input resolutions go via await_* refinement from legacy waiting.
    assert next_state(next_state("waiting", "await_dependency", wait_kind="dependency"),
                      "deps_satisfied", wait_kind="dependency").value == "queued"
    assert next_state(next_state("waiting", "await_input", wait_kind="input"),
                      "input_received", wait_kind="input").value == "running"
    assert len(TRANSITIONS) == 55  # pre-existing rows + U1 wait-kind edges (entries from waiting/running, kind resolutions, kind exits; no direct waiting resolutions, F-24)
    assert [s.value for s in RunState] == ["waiting", "waiting_dependency", "waiting_input", "waiting_realm",
                                           "waiting_foreign", "waiting_bus", "waiting_plane", "queued", "starting",
                                           "running", "handing_off", "completed", "failed", "cancelled", "timed_out"]
    assert sorted(e.value for e in RunEvent) == sorted(
        ["deps_satisfied", "slot_acquired", "process_started", "await_input", "input_received", "realm_resolved",
             "foreign_resolved", "bus_resolved", "plane_resolved",
         "await_dependency", "await_realm", "await_foreign", "await_bus", "await_plane",
         "begin_handoff", "handoff_done", "finish_ok", "finish_error", "cancel", "deadline_exceeded"])
