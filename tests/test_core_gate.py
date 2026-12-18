"""E16 (SPE-47424): a swarm transition gated on a real Core workbook verdict.

Shown both ways, per the spec's named verification: verdict pass ->
the transition proceeds and the run record carries the verdict
citation; verdict fail -> the transition is refused with the verdict
cited and the transition callable is never invoked. Core unavailable
is a refusal too (fail-closed), with a distinct reason.
"""
import hashlib
import json
from pathlib import Path

import pytest

from swarm import workbook as wb
from swarm.core_client import CORE_TOOLS, CoreClient
from swarm.core_gate import CoreGateRefused, gated_transition, require_core_verdict
from swarm.errors import ErrorCode
from swarm.runlog import read_events


def _client(tmp_path: Path, runner) -> CoreClient:
    root = tmp_path / "core"
    for rel, _leading in CORE_TOOLS.values():
        script = root / rel
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stub; runner injected\n", encoding="utf-8")
    return CoreClient(root, runner=runner)


def _record(tmp_path: Path, verdicts) -> Path:
    evidence = tmp_path / "evidence.txt"
    evidence.write_bytes(b"evidence v1\n")
    digest = hashlib.sha256(b"evidence v1\n").hexdigest()
    rec = {
        "run_id": "run-1",
        "tool": "demo-entry",
        "state": "running",
        "verdicts": [
            {"workbook_id": "wb-demo", "status": status,
             "evidence_path": str(evidence), "evidence_digest": digest,
             "checks": ["wb-check-1"]}
            for status in verdicts
        ],
    }
    path = tmp_path / "run.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _pass_runner(argv, timeout_s):
    return 0, "PASS: demo-entry is completable under the verdict gate\n", ""


def test_pass_verdict_lets_transition_proceed_and_cites_verdict(tmp_path):
    record = _record(tmp_path, ["pass"])
    client = _client(tmp_path, _pass_runner)
    calls = []

    def step_transition():
        calls.append("ran")
        return wb.transition("active", "check-passed")

    citation, result = gated_transition(
        step_transition, record, "demo-entry",
        client=client, correlation_id="c16", root=tmp_path,
    )
    assert result == "check-passed"
    assert calls == ["ran"]
    assert citation["verdict_status"] == "pass"
    assert citation["entry_name"] == "demo-entry"
    assert citation["core_tool"] == "workbook-verdict"
    assert citation["verdicts"][0]["workbook_id"] == "wb-demo"
    assert citation["verdicts"][0]["checks"] == ["wb-check-1"]
    assert citation["verdicts"][0]["evidence_digest"] == hashlib.sha256(b"evidence v1\n").hexdigest()
    types = [e["type"] for e in read_events(correlation_id="c16", root=tmp_path)]
    assert "core.verdict.accepted" in types


def test_fail_verdict_refuses_transition_with_verdict_cited(tmp_path):
    record = _record(tmp_path, ["fail"])

    def runner(argv, timeout_s):
        return 1, "FAIL: fail verdict: workbook 'wb-demo' verdict status is 'fail', not 'pass'\n", ""

    client = _client(tmp_path, runner)
    calls = []
    with pytest.raises(CoreGateRefused) as ei:
        gated_transition(lambda: calls.append("ran"), record, "demo-entry",
                         client=client, correlation_id="c16", root=tmp_path)
    assert calls == []  # the gated transition never happened
    finding = ei.value.finding
    assert finding.reason == "verdict-fail"
    assert finding.verdict is not None and finding.verdict.status == "fail"
    assert "wb-demo" in finding.detail
    assert ei.value.code == ErrorCode.E_CONTRACT
    types = [e["type"] for e in read_events(correlation_id="c16", root=tmp_path)]
    assert "core.verdict.refused" in types


@pytest.mark.parametrize("line,token", [
    ("no verdict recorded: run cannot complete without a verdict", "no-verdict"),
    ("wrong workbook: verdict workbook 'wb-x' is not in entry workbooks ['wb-demo']", "wrong-workbook"),
    ("empty checks: verdict for workbook 'wb-demo' has no checks", "empty-checks"),
    ("stale digest: evidence_digest mismatch for workbook 'wb-demo'", "stale-digest"),
    ("entry has no workbooks: entry 'e' lists no workbook ids", "no-workbooks"),
])
def test_fail_reason_tokens_map_core_lines(tmp_path, line, token):
    record = _record(tmp_path, ["pass"])

    def runner(argv, timeout_s):
        return 1, f"FAIL: {line}\n", ""

    client = _client(tmp_path, runner)
    with pytest.raises(CoreGateRefused) as ei:
        require_core_verdict(record, "demo-entry", client=client, root=tmp_path)
    assert ei.value.finding.reason == token
    assert line in ei.value.finding.detail


def test_core_unavailable_refuses_fail_closed(tmp_path):
    record = _record(tmp_path, ["pass"])
    client = CoreClient(tmp_path / "absent-core")  # no checkout there
    calls = []
    with pytest.raises(CoreGateRefused) as ei:
        gated_transition(lambda: calls.append("ran"), record, "demo-entry",
                         client=client, root=tmp_path)
    assert calls == []
    assert ei.value.finding.reason == "core-unavailable"
    assert "core-absent" in ei.value.finding.detail
    assert ei.value.code == ErrorCode.E_DEP


def test_record_must_be_consumed_by_reference(tmp_path):
    client = _client(tmp_path, _pass_runner)
    with pytest.raises(CoreGateRefused) as ei:
        require_core_verdict({"verdicts": []}, "demo-entry", client=client, root=tmp_path)
    assert ei.value.finding.reason == "record-not-a-file"
    assert ei.value.code == ErrorCode.E_INPUT


def test_require_core_verdict_returns_citation_without_transition(tmp_path):
    record = _record(tmp_path, ["pass"])
    citation = require_core_verdict(record, "demo-entry",
                                    client=_client(tmp_path, _pass_runner),
                                    root=tmp_path, emit=False)
    assert citation["action"] == "core.verdict.accepted"
    assert citation["core_exit_code"] == 0
