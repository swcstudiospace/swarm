"""Loop Contract (F1) conformance: registry, envelope, emission.

This is Swarm's local F3 corpus runner: it walks every transition of
every registered table through the F1 envelope, pins the registry
document against the live code (drift is red), and pins fsm_map's
registry-backed view. When the federated corpus lands (Substrate's
hosted evaluation), it plugs into this same walk.
"""
from __future__ import annotations

import pytest

from swarm import fsm_map, loop_contract
from swarm.errors import SwarmError
from swarm.phase_state_store import PhaseStateStore
from swarm.taskstore import TaskStore
from swarm.workbook import validate_workbook_steps


@pytest.fixture(autouse=True)
def _capture_sink():
    captured: list[dict] = []
    loop_contract.set_sink(captured.append)
    yield captured
    loop_contract.set_sink(None)


# --- registry ---------------------------------------------------------------

def test_registry_matches_live_code():
    doc = loop_contract.load_registry()
    assert doc == loop_contract.build_registry()
    loop_contract.validate_registry(doc)


def test_registry_names_every_table_version():
    doc = loop_contract.load_registry()
    assert set(doc["tables"]) == set(loop_contract.TABLE_IDS)
    fresh = loop_contract.extract_tables()
    for table_id, entry in doc["tables"].items():
        assert entry["version"] == loop_contract.TABLE_VERSIONS[table_id]
        assert entry["digest"] == fresh[table_id]["digest"]
        assert entry["states"]


def test_guard_catalogue_is_registered():
    doc = loop_contract.load_registry()
    assert doc["guards"] == loop_contract.GUARD_CATALOGUE
    for name in ("fsm.fail-closed", "workbook.evidence-required", "phase.hold-exit-requires-ruling"):
        assert name in doc["guards"]


def test_fsm_map_reads_the_registry():
    doc = loop_contract.load_registry()
    assert fsm_map.TABLE_VERSION == doc["mapping"]["version"]
    assert fsm_map.MAPPING == {k: dict(v) for k, v in doc["mapping"]["rows"].items()}
    assert fsm_map.impossible == frozenset(tuple(c) for c in doc["mapping"]["impossible"])
    # The W4 behaviour is unchanged by the move.
    assert fsm_map.readiness("CREATED") == {"run": "waiting", "stage": "undiscussed", "lifecycle": "ready"}
    assert fsm_map.is_possible(("DONE", "completed", "done-hold", "completed"))
    assert not fsm_map.is_possible(("DONE", "running", "executing", "executing"))


def test_fsm_allowlist_matches_registry_tables():
    # E7: the table-allowlist derives from the real registry tables, which
    # stay the single source; the denylist is gone (empty schema slot).
    doc = loop_contract.load_registry()
    assert doc["mapping"]["impossible"] == []
    assert fsm_map.impossible == frozenset()
    assert fsm_map.TASK_STATES == set(doc["tables"]["swarm.taskstore"]["states"])
    assert fsm_map.RUN_STATES == set(doc["tables"]["swarm.lifecycle"]["states"])
    assert fsm_map.ALLOWLIST == {
        (task, row["run"], row["stage"], row["lifecycle"])
        for task, row in doc["mapping"]["rows"].items()
    }
    for task, run, stage, lifecycle in fsm_map.ALLOWLIST:
        assert task in doc["tables"]["swarm.taskstore"]["states"]
        assert run in doc["tables"]["swarm.lifecycle"]["states"]
        assert fsm_map.is_possible((task, run, stage, lifecycle)) is True
    assert not (set(fsm_map.ALLOWLIST) & set(tuple(c) for c in doc["mapping"]["impossible"]))


# --- envelope walk (the local F3 corpus) -------------------------------------

def test_envelope_walk_every_transition_of_every_table():
    doc = loop_contract.load_registry()
    walked = 0
    for table_id, entry in doc["tables"].items():
        for state in entry["states"]:
            ev = loop_contract.build_transition_event(
                table=table_id, entity_kind="probe", entity_id="walk", frm=None, to=state)
            loop_contract.validate_event(ev, doc)
        if entry["kind"] == "state-successors":
            pairs = [(frm, to) for frm, tos in entry["transitions"].items() for to in tos]
            for frm, to in pairs:
                ev = loop_contract.build_transition_event(
                    table=table_id, entity_kind="probe", entity_id="walk", frm=frm, to=to)
                loop_contract.validate_event(ev, doc)
                walked += 1
        elif entry["kind"] == "state-pairs":
            for frm, to in entry["transitions"]:
                ev = loop_contract.build_transition_event(
                    table=table_id, entity_kind="probe", entity_id="walk", frm=frm, to=to)
                loop_contract.validate_event(ev, doc)
                walked += 1
        elif entry["kind"] == "event-transitions":
            for row in entry["transitions"]:
                ev = loop_contract.build_transition_event(
                    table=table_id, entity_kind="probe", entity_id="walk",
                    frm=row["from"], to=row["to"], event=row["event"])
                loop_contract.validate_event(ev, doc)
                walked += 1
    assert walked > 100  # the four tables together carry well over 100 edges


def test_envelope_refusals_fail_closed():
    doc = loop_contract.load_registry()
    illegal = loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id="T", frm="CREATED", to="DONE")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(illegal, doc)

    wrong_digest = loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id="T", frm="CREATED", to="VALIDATED")
    wrong_digest["table_digest"] = "0" * 64
    with pytest.raises(SwarmError):
        loop_contract.validate_event(wrong_digest, doc)

    with pytest.raises(SwarmError):
        loop_contract.build_transition_event(
            table="swarm.nope", entity_kind="task", entity_id="T", frm=None, to="x")

    missing = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r", frm="waiting", to="queued",
        event="deps_satisfied")
    del missing["table"]
    with pytest.raises(SwarmError):
        loop_contract.validate_event(missing, doc)

    wrong_event = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r", frm="waiting", to="queued",
        event="finish_ok")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(wrong_event, doc)


# --- emission -----------------------------------------------------------------

def test_taskstore_transition_emits_f1_event(tmp_path, _capture_sink):
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
    store.transition("T-1", "VALIDATED")
    events = [e for e in _capture_sink if e["table"] == "swarm.taskstore"]
    assert len(events) == 1
    ev = events[0]
    assert ev["entity"] == {"kind": "task", "id": "T-1"}
    assert (ev["from"], ev["to"]) == ("CREATED", "VALIDATED")
    assert "fsm.fail-closed" in ev["guards"]
    loop_contract.validate_event(ev)


def test_phase_store_transition_emits_f1_event(tmp_path, _capture_sink):
    store = PhaseStateStore(tmp_path / "tasks.db")
    store.put_phase_state({"phase_id": "9", "stage": "undiscussed", "verdict": "unverified",
                           "correlation_id": "c-9"})
    store.transition_phase("9", "discussing", correlation_id="c-9")
    events = [e for e in _capture_sink if e["table"] == "swarm.workflow"]
    assert len(events) == 1
    assert (events[0]["from"], events[0]["to"]) == ("undiscussed", "discussing")
    assert events[0]["correlation_id"] == "c-9"


def test_workbook_step_change_emits_f1_event(_capture_sink):
    merged = validate_workbook_steps(
        [{"step_id": "s1", "state": "started"}], {}, digest="d" * 8)
    assert merged["d" * 8 + ":s1"]["state"] == "started"
    events = [e for e in _capture_sink if e["table"] == "swarm.workbook"]
    assert len(events) == 1
    assert events[0]["from"] is None and events[0]["to"] == "started"
    # Re-recording the same state emits nothing new.
    validate_workbook_steps([{"step_id": "s1", "state": "started"}], merged, digest="d" * 8)
    assert len([e for e in _capture_sink if e["table"] == "swarm.workbook"]) == 1


def test_emission_is_fail_open(_capture_sink):
    def boom(_ev):
        raise RuntimeError("sink down")

    loop_contract.set_sink(boom)
    before = loop_contract.dropped_events()
    ev = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id="T",
        frm="CREATED", to="VALIDATED")
    assert ev is not None and ev["to"] == "VALIDATED"
    assert loop_contract.dropped_events() == before + 1


def test_sink_failure_does_not_consume_dedupe_record():
    # F-1: a failed sink must not mark the record applied, or a later
    # replay hits the duplicate branch and the emission is lost.
    state = {"fail": True}
    seen: list[dict] = []

    def sink(ev):
        if state["fail"]:
            raise RuntimeError("sink down")
        seen.append(ev)

    loop_contract.set_sink(sink)
    try:
        applied_before = loop_contract.transition_metrics()["applied"]
        ev = loop_contract.emit_transition(
            table="swarm.taskstore", entity_kind="task", entity_id="T-f1",
            frm="CREATED", to="VALIDATED")
        assert ev is not None and seen == []
        assert loop_contract.transition_metrics()["applied"] == applied_before
        state["fail"] = False
        assert loop_contract.apply_transition_event(ev) is True
        assert loop_contract.apply_transition_event(ev) is False
    finally:
        loop_contract.set_sink(None)


def test_dedupe_survives_flood_past_snapshot_bound():
    # F-2: flooding >512 distinct events from another ledger must not
    # evict the victim's dedupe entry and resurrect it as a first apply.
    victim = loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id="victim-f2",
        frm="CREATED", to="VALIDATED", ledger_key="flood-victim")
    assert loop_contract.apply_transition_event(victim, ledger_key="flood-victim") is True
    for i in range(520):
        ev = loop_contract.build_transition_event(
            table="swarm.taskstore", entity_kind="task", entity_id=f"flood-{i}",
            frm="CREATED", to="VALIDATED", ledger_key="flood-other")
        assert loop_contract.apply_transition_event(ev, ledger_key="flood-other") is True
    assert loop_contract.apply_transition_event(victim, ledger_key="flood-victim") is False


def test_forged_future_seq_cannot_preapply():
    # F-3: a crafted record bearing the ledger's predictable next seq
    # (never issued) is refused unmarked, so the legitimate emission
    # for that seq is not suppressed as a duplicate.
    legit = loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id="victim-f3",
        frm="CREATED", to="VALIDATED", ledger_key="forge-ledger")
    forged = dict(legit)
    forged["seq"] = legit["seq"] + 1
    with pytest.raises(SwarmError):
        loop_contract.apply_transition_event(forged, ledger_key="forge-ledger")
    nxt = loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id="victim-f3",
        frm="CREATED", to="VALIDATED", ledger_key="forge-ledger")
    assert nxt["seq"] == forged["seq"]
    assert loop_contract.apply_transition_event(nxt, ledger_key="forge-ledger") is True
