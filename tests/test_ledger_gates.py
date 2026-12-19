"""SW-6: ledger-verified gates.

A gate verdict whose evidence cites ledger records (seq + digest) is
assessed at intake: citations that chain-verify make the verdict
*binding*; anything else — no citations, an unverifiable ledger, a
tampered record — demotes it to *advisory*, and the assessment says
so. The gate's own pass/fail is never altered.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm import ledger_gates, runlog
from swarm.gates import make_finding, make_verdict
from swarm.taskstore import TaskStore


def _emit_ledger(root: Path) -> list[dict]:
    """Two real ledger records: an F1 loop.transition and a phase note."""
    runlog.emit("loop.transition",
                {"table": "swarm.taskstore", "entity": {"kind": "task", "id": "T-1"},
                 "from": "CREATED", "to": "VALIDATED"},
                source="swarm.loop_contract", correlation_id="c-1", task_id="T-1",
                root=root, tee=False)
    runlog.emit("swarm.run.state",
                {"run_id": "T-1.a1", "agent": "a05-backend", "from": "queued", "to": "running", "event": "process_started", "reason": None, "wait_kind": None},
                source="telemetry", correlation_id="c-1", task_id="T-1", root=root, tee=False)
    return runlog.read_events(root=root)


def _verdict(citations: list[dict] | None) -> dict:
    finding = make_finding("f1", "info", "test", "all good", evidence="ledger")
    extra = {"ledger_citations": citations} if citations is not None else None
    return make_verdict(gate="quality", task_id="T-1", agent_id="A27",
                        findings=[finding], correlation_id="c-1", audit=False, extra=extra)


def test_real_verdict_cites_verified_seqs(tmp_path):
    records = _emit_ledger(tmp_path)
    citations = ledger_gates.citations_from_events(records)
    assessment = ledger_gates.assess_verdict(
        _verdict(citations), verifier=ledger_gates.RunlogLedgerVerifier(tmp_path))
    assert assessment["binding"] == "verified"
    assert assessment["verdict"] == "pass"
    assert [c["status"] for c in assessment["citations"]] == ["verified", "verified"]
    assert assessment["citations"][0]["seq"] == 0


def test_tampered_ledger_record_demotes_to_advisory(tmp_path):
    records = _emit_ledger(tmp_path)
    citations = ledger_gates.citations_from_events(records)
    env = _verdict(citations)
    # Tamper: rewrite the first stored record's payload after the fact.
    from swarm.paths import swarm_dir

    log = swarm_dir() / "events.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["payload"]["to"] = "DONE"
    lines[0] = json.dumps(rec)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assessment = ledger_gates.assess_verdict(
        env, verifier=ledger_gates.RunlogLedgerVerifier(tmp_path))
    assert assessment["binding"] == "advisory"
    assert "mismatch" in assessment["reason"]
    assert assessment["verdict"] == "pass"  # the gate's verdict is untouched


def test_no_citations_is_advisory_and_says_so(tmp_path):
    assessment = ledger_gates.assess_verdict(
        _verdict(None), verifier=ledger_gates.RunlogLedgerVerifier(tmp_path))
    assert assessment["binding"] == "advisory"
    assert "no ledger citations" in assessment["reason"]


def test_unverifiable_ledger_is_advisory(tmp_path):
    records = _emit_ledger(tmp_path)
    citations = ledger_gates.citations_from_events(records)
    # Default verifier (none configured) cannot verify anything.
    assessment = ledger_gates.assess_verdict(_verdict(citations))
    assert assessment["binding"] == "advisory"
    # A citation past the end of the local ledger (rotated away).
    assessment = ledger_gates.assess_verdict(
        _verdict([{"ledger": "runlog", "seq": 99, "msg_id": "x", "digest": "y"}]),
        verifier=ledger_gates.RunlogLedgerVerifier(tmp_path))
    assert assessment["binding"] == "advisory"
    assert assessment["citations"][0]["status"] == "unverifiable"


def test_record_verdict_emits_the_assessment(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="T-1", correlation_id="c-1", capability="code.backend")
    store.record_verdict("T-1", _verdict(None))
    events = runlog.read_events(state_dir=tmp_path, event_type="gate.assessment")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["gate"] == "quality" and payload["binding"] == "advisory"


def test_citation_shape_is_checked():
    with pytest.raises(Exception):
        ledger_gates.require_citation_shape({"ledger": "runlog"})
    ok = ledger_gates.require_citation_shape(
        {"ledger": "runlog", "seq": 0, "digest": "x"})
    assert ok["seq"] == 0
