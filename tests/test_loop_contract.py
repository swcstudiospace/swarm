"""Loop Contract (F1) conformance: registry, envelope, emission.

This is Swarm's local F3 corpus runner: it walks every transition of
every registered table through the F1 envelope, pins the registry
document against the live code (drift is red), and pins fsm_map's
registry-backed view. When the federated corpus lands (Substrate's
hosted evaluation), it plugs into this same walk.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from swarm import fsm_map, loop_contract
from swarm.errors import SwarmError
from swarm.phase_state_store import PhaseStateStore
from swarm.taskstore import TaskStore
from swarm.workbook import validate_workbook_steps


def _attested(entity_id="walk"):
    p = Path(__file__)
    return loop_contract._mint_evidence_attestation(entity_id, p, step_id=entity_id, attempt=0)


def _wait_ev(entity_id, event, kind):
    if not kind:
        return None
    return loop_contract._mint_wait_kind_proof(entity_id, event, kind, episode=1, attempt=0)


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
            if table_id == "swarm.workbook" and state in ("check-passed", "evidence-attached", "waived-by-gate"):
                continue  # guarded creations require evidence/a prior step; covered by guard-seam tests
            ev = loop_contract.build_transition_event(
                table=table_id, entity_kind="probe", entity_id="walk", frm=None, to=state)
            loop_contract.validate_event(ev, doc)
        if entry["kind"] == "state-successors":
            pairs = [(frm, to) for frm, tos in entry["transitions"].items() for to in tos]
            for frm, to in pairs:
                ev = loop_contract.build_transition_event(
                    table=table_id, entity_kind="probe", entity_id="walk", frm=frm, to=to,
                    evidence=_attested(), attempt=0,
                    gate_ref=loop_contract._mint_gate_attestation("quality", "waive", "walk", from_state=frm, attempt=0) if to == "waived-by-gate" else None)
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
                    frm=row["from"], to=row["to"], event=row["event"],
                    episode=1, attempt=0,
                    wait_kind={"deps_satisfied": "dependency",
                               "input_received": "input"}.get(row["event"]),
                    evidence=_wait_ev("walk", row["event"],
                                      {"deps_satisfied": "dependency",
                                       "input_received": "input"}.get(row["event"])))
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


def test_wait_proof_requires_event_episode_and_attempt_binding():
    proof = _wait_ev("walk", "deps_satisfied", "dependency")
    unbound = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="walk",
        frm="waiting", to="queued", event="deps_satisfied",
        wait_kind="dependency", evidence=proof)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(unbound)
    bound = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="walk",
        frm="waiting", to="queued", event="deps_satisfied",
        wait_kind="dependency", evidence=proof, episode=1, attempt=0)
    loop_contract.validate_event(bound)


def test_wait_kind_digest_requires_mint_authority(monkeypatch):
    monkeypatch.delenv("SWARM_ATTESTATION_MINT_TOKEN", raising=False)
    with pytest.raises(SwarmError):
        loop_contract._wait_kind_digest("walk", "deps_satisfied", "dependency",
                                        issued_at=1.0, nonce="n", episode=1, attempt=0)


def test_preexisting_wait_kind_key_file_loads_without_pin_but_not_on_mismatch(tmp_path, monkeypatch):
    import secrets as _secrets

    key_file = tmp_path / "wait-kind.key"
    key_file.write_text(_secrets.token_hex(32), encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setenv("SWARM_WAIT_KIND_KEY_FILE", str(key_file))
    monkeypatch.delenv("SWARM_WAIT_KIND_KEY", raising=False)
    monkeypatch.delenv("SWARM_WAIT_KIND_KEY_FINGERPRINT", raising=False)
    orig = loop_contract._WAIT_KIND_KEY
    loop_contract._WAIT_KIND_KEY = None
    try:
        assert loop_contract._load_wait_kind_key()
        loop_contract._WAIT_KIND_KEY = None
        monkeypatch.setenv("SWARM_WAIT_KIND_KEY_FINGERPRINT", "0" * 64)
        with pytest.raises(SwarmError):
            loop_contract._load_wait_kind_key()
    finally:
        loop_contract._WAIT_KIND_KEY = orig


def test_consume_wait_nonce_persist_failure_does_not_poison_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_WAIT_KIND_CONSUMED_FILE", str(tmp_path))
    nonce = "retry-nonce-f68"
    loop_contract._CONSUMED_WAIT_NONCES.discard(nonce)
    try:
        with pytest.raises(SwarmError):
            loop_contract._consume_wait_nonce(nonce, 1.0)
        assert nonce not in loop_contract._CONSUMED_WAIT_NONCES
        monkeypatch.setenv("SWARM_WAIT_KIND_CONSUMED_FILE", str(tmp_path / "consumed"))
        loop_contract._PERSISTED_NONCE_CACHE.pop(str(tmp_path / "consumed"), None)
        assert loop_contract._consume_wait_nonce(nonce, 1.0) is True
    finally:
        loop_contract._CONSUMED_WAIT_NONCES.discard(nonce)


def test_persisted_consumed_wait_nonces_incremental_and_prunes_expired(tmp_path, monkeypatch):
    import time as _time

    store = tmp_path / "consumed"
    now = _time.time()
    store.write_text(f"fresh-nonce {now}\nstale-nonce {now - 10000}\n", encoding="utf-8")
    monkeypatch.setenv("SWARM_WAIT_KIND_CONSUMED_FILE", str(store))
    loop_contract._PERSISTED_NONCE_CACHE.pop(str(store), None)
    seen = loop_contract._persisted_consumed_wait_nonces()
    assert "fresh-nonce" in seen and "stale-nonce" not in seen
    with store.open("a", encoding="utf-8") as fh:
        fh.write(f"later-nonce {now}\n")
    assert "later-nonce" in loop_contract._persisted_consumed_wait_nonces()
