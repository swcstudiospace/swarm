"""E13 (SPE-47424): workbook-first dispatch enforcement — dispatch ticket + tools-released claim state.

Refusal tests both ways: dispatch without a ticket refused; digest-mismatch
ticket refused; pre-release ingest refused with the typed finding and
accepted after release.
"""
import hashlib
import json

import pytest

from swarm import workbook_dispatch as wd
from swarm.errors import ErrorCode, SwarmError
from swarm.results import apply_result
from swarm.runlog import read_events
from swarm.taskstore import TaskStore


def _wb(tmp_path, steps=None):
    body = json.dumps({"steps": steps or [{"id": "s1", "tools": ["Read"], "checks": ["c1"], "acceptance": "a1"}]},
                      sort_keys=True, separators=(",", ":")).encode()
    path = tmp_path / "wb.json"
    path.write_bytes(body)
    return str(path), hashlib.sha256(body).hexdigest(), body


def _store(tmp_path, notes, tid="T-1"):
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id=tid, correlation_id="c", capability="code.backend", agent_id="A05",
                 title="work", notes=notes)
    return store


def _leased_store(tmp_path, notes, tid="T-1"):
    store = _store(tmp_path, notes, tid)
    for state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
        store.transition(tid, state)
    return store


def test_issue_ticket_binds_agent_archetype_and_verified_workbook(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    ticket = wd.issue_ticket(store, store.get("T-1"), agent_id="A05")
    assert ticket.agent_id == "A05"
    assert ticket.archetype == "code"  # cost_model.archetype_of: capability head
    assert ticket.workbook_digest == digest
    assert ticket.workbook_handle == path
    assert ticket.claim_state == "ticketed"
    stored = store.get("T-1")["notes_json"]["dispatch_ticket"]
    assert stored["ticket_id"] == ticket.ticket_id
    assert stored["claim_state"] == "ticketed"
    types = [e["type"] for e in read_events(correlation_id="c", state_dir=tmp_path)]
    assert "workbook.ticket.issued" in types


def test_issue_ticket_is_idempotent_for_the_same_binding(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    first = wd.issue_ticket(store, store.get("T-1"))
    again = wd.issue_ticket(store, store.get("T-1"))
    assert again.ticket_id == first.ticket_id


def test_dispatch_without_a_workbook_refused(tmp_path):
    store = _store(tmp_path, {})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.issue_ticket(store, store.get("T-1"))
    assert excinfo.value.finding.reason == "no-workbook"
    assert "dispatch_ticket" not in store.get("T-1")["notes_json"]


def test_digest_mismatch_ticket_refused(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": "0" * 64, "handle": path}})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.issue_ticket(store, store.get("T-1"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert excinfo.value.finding.reason == "digest-mismatch"
    assert "dispatch_ticket" not in store.get("T-1")["notes_json"]
    types = [e["type"] for e in read_events(correlation_id="c", state_dir=tmp_path)]
    assert "workbook.dispatch.refused" in types


def test_absent_workbook_ticket_refused(tmp_path):
    store = _store(tmp_path, {"workbook_ref": {"digest": "a" * 64, "handle": str(tmp_path / "nope.json")}},
                   )
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.issue_ticket(store, store.get("T-1"), fetch=lambda ref: None)
    assert excinfo.value.code == ErrorCode.E_DEP
    assert excinfo.value.finding.reason == "workbook-absent"


def test_require_dispatch_ticket_refuses_without_ticket(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.require_dispatch_ticket(store.get("T-1"))
    assert excinfo.value.finding.reason == "no-ticket"


def test_release_tools_moves_claim_state_and_emits(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    wd.issue_ticket(store, store.get("T-1"))
    released = wd.release_tools(store, store.get("T-1"))
    assert released.claim_state == "tools-released"
    assert store.get("T-1")["notes_json"]["dispatch_ticket"]["claim_state"] == "tools-released"
    types = [e["type"] for e in read_events(correlation_id="c", state_dir=tmp_path)]
    assert "workbook.tools.released" in types
    # idempotent
    assert wd.release_tools(store, store.get("T-1")).claim_state == "tools-released"


def test_release_without_ticket_refused(tmp_path):
    store = _store(tmp_path, {})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.release_tools(store, store.get("T-1"))
    assert excinfo.value.finding.reason == "no-ticket"


def test_release_refused_when_workbook_swapped_after_ticketing(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    wd.issue_ticket(store, store.get("T-1"))
    other = json.dumps({"steps": []}, sort_keys=True, separators=(",", ":")).encode()
    (tmp_path / "wb.json").write_bytes(other)
    with pytest.raises(wd.DispatchRefused) as excinfo:
        wd.release_tools(store, store.get("T-1"))
    assert excinfo.value.finding.reason == "digest-mismatch"
    assert store.get("T-1")["notes_json"]["dispatch_ticket"]["claim_state"] == "ticketed"


def test_claim_state_transition_table():
    assert wd.transition_claim_state("ticketed", "tools-released") == "tools-released"
    with pytest.raises(SwarmError) as excinfo:
        wd.transition_claim_state("tools-released", "ticketed")
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as excinfo:
        wd.transition_claim_state("bogus", "tools-released")
    assert excinfo.value.code == ErrorCode.E_INPUT


def _apply(store, result, mode="ingest"):
    return apply_result(store, store.get("T-1"), agent_id="A05", result=result, meta={},
                        emit=lambda *a, **k: None, mode=mode)


def test_pre_release_ingest_refused_with_typed_finding(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    wd.issue_ticket(store, store.get("T-1"))
    with pytest.raises(wd.DispatchRefused) as excinfo:
        _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"})
    assert excinfo.value.finding.reason == "pre-release"
    assert excinfo.value.finding.claim_state == "ticketed"
    assert store.get("T-1")["state"] == "IN_PROGRESS"


def test_ingest_refused_when_no_ticket_at_all(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"})
    assert excinfo.value.finding.reason == "no-ticket"
    assert store.get("T-1")["state"] == "IN_PROGRESS"


def test_ingest_accepted_after_release(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    wd.issue_ticket(store, store.get("T-1"))
    wd.release_tools(store, store.get("T-1"))
    assert _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"}) == "IN_REVIEW"
    assert store.get("T-1")["state"] == "IN_REVIEW"


def test_ingest_refused_when_ticket_binds_another_digest(tmp_path):
    path, digest, _ = _wb(tmp_path)
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": digest, "handle": path}})
    wd.issue_ticket(store, store.get("T-1"))
    wd.release_tools(store, store.get("T-1"))
    store.set_notes("T-1", workbook_ref={"digest": "b" * 64, "handle": path})
    with pytest.raises(wd.DispatchRefused) as excinfo:
        _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"})
    assert excinfo.value.finding.reason == "digest-mismatch"


def test_unbound_task_ingest_untouched(tmp_path):
    store = _leased_store(tmp_path, {})
    assert _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"}) == "IN_REVIEW"
