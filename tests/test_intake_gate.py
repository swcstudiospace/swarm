"""Phase 8 intake gate (U32-U34): code.patch results must carry digest/test/deslop evidence in the result.

Drives ``TaskStore`` + ``apply_result`` directly (tmp SWARM_DIR via ``swarm_dir``), like test_ingest_dedup.
"""
from __future__ import annotations

from typing import Any

import pytest

AGENT = "A05"
DIGEST = "sha256:" + "a" * 64


class Rig:
    def __init__(self) -> None:
        from swarm import intake_gate, results
        from swarm.taskstore import TaskStore

        self.intake_gate, self.results, self.ts = intake_gate, results, TaskStore()
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, etype: str, payload: dict[str, Any], **_: object) -> None:
        self.events.append((etype, payload))

    def task(self, tid: str = "T-1", *, notes: dict[str, Any] | None = None) -> str:
        self.ts.create(task_id=tid, correlation_id="c", capability="code.backend",
                       notes={"gates": []} if notes is None else notes)
        for s in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
            self.ts.transition(tid, s)
        return tid

    def apply(self, tid: str, result: dict[str, Any]) -> str:
        return self.results.apply_result(self.ts, self.ts.get(tid), agent_id=AGENT, result=result,
                                         meta={}, emit=self.emit, mode="ingest")

    def artifacts(self, tid: str) -> list[str]:
        return [r[0] for r in self.ts.conn.execute("SELECT uri FROM artifacts WHERE task_id=? ORDER BY id", (tid,))]

    def feedback_findings(self, tid: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self.ts.get(tid)["notes_json"].get("feedback", []):
            out.extend(entry.get("findings", []))
        return out

    def escalations(self) -> list[dict[str, Any]]:
        return [p for t, p in self.events if t == "escalation.request"]


@pytest.fixture()
def rig(swarm_dir):
    return Rig()


def _code(tid: str, *, digest: str = "", **extra: Any) -> dict[str, Any]:
    return {"task_id": tid, "state": "IN_REVIEW",
            "outputs": [{"kind": "code.patch", "uri": "file://x", "version": "1", "digest": digest}], **extra}


def _evidence(**over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {"tests": {"command": "pytest -q", "exit_code": 0, "passed": 3, "failed": 0},
                          "deslop": {"performed": True, "tool": "deslop"}}
    ev.update(over)
    return ev


def _compliant(tid: str) -> dict[str, Any]:
    return _code(tid, digest=DIGEST, evidence=_evidence())


def _rework(rig: Rig, tid: str) -> None:
    """CHANGES_REQUESTED -> IN_PROGRESS, the way existing results tests cycle a task back for another attempt."""
    rig.ts.transition(tid, "IN_PROGRESS")


# ---- pure evaluate / signature ---------------------------------------------------------------------------------------

def test_evaluate_non_code_is_empty(rig):
    assert rig.intake_gate.evaluate({"task_id": "T-1", "state": "IN_REVIEW", "outputs": [
        {"kind": "code.backend", "uri": "dry://T-1", "version": "1", "digest": ""}]}) == []
    assert rig.intake_gate.evaluate({"task_id": "T-1", "state": "IN_REVIEW"}) == []


def test_evaluate_compliant_is_empty(rig):
    assert rig.intake_gate.evaluate(_compliant("T-1")) == []


def test_evaluate_missing_only_digest_is_exactly_one_finding(rig):
    findings = rig.intake_gate.evaluate(_code("T-1", evidence=_evidence()))
    assert [f["kind"] for f in findings] == ["intake-missing-artifact-digest"]
    assert findings[0]["severity"] == "major"


def test_evaluate_failed_tests_and_signature(rig):
    bad = _code("T-1", digest=DIGEST, evidence=_evidence(
        tests={"command": "pytest -q", "exit_code": 1, "passed": 0, "failed": 2}))
    findings = rig.intake_gate.evaluate(bad)
    assert [f["kind"] for f in findings] == ["intake-test-evidence-failed"]
    bare = rig.intake_gate.evaluate(_code("T-1"))
    assert [f["kind"] for f in bare] == ["intake-missing-artifact-digest",
                                         "intake-missing-test-evidence", "intake-missing-deslop"]
    # signature is order-insensitive over kinds and stable
    assert rig.intake_gate.signature(bare) == rig.intake_gate.signature(list(reversed(bare)))
    assert rig.intake_gate.signature(bare) != rig.intake_gate.signature(findings)


# ---- apply_result wiring ---------------------------------------------------------------------------------------------

def test_bare_code_patch_goes_to_changes_requested_with_findings_and_no_artifacts(rig):
    tid = rig.task()
    assert rig.apply(tid, _code(tid)) == "CHANGES_REQUESTED"
    task = rig.ts.get(tid)
    assert task["state"] == "CHANGES_REQUESTED"
    assert [f["kind"] for f in rig.feedback_findings(tid)] == [
        "intake-missing-artifact-digest", "intake-missing-test-evidence", "intake-missing-deslop"]
    assert rig.artifacts(tid) == []
    assert task["outputs"] == []
    failures = task["notes_json"]["intake_failures"]
    assert list(failures.values()) == [1]
    assert rig.escalations() == []


def test_compliant_code_patch_reaches_in_review(rig):
    tid = rig.task()
    assert rig.apply(tid, _compliant(tid)) == "IN_REVIEW"
    assert rig.ts.get(tid)["state"] == "IN_REVIEW"
    assert rig.artifacts(tid) == ["file://x"]
    assert rig.feedback_findings(tid) == []


def test_self_verified_flag_alone_still_rejected(rig):
    tid = rig.task()
    result = _code(tid, evidence={"self_verified": True})
    assert rig.apply(tid, result) == "CHANGES_REQUESTED"
    assert [f["kind"] for f in rig.feedback_findings(tid)] == [
        "intake-missing-artifact-digest", "intake-missing-test-evidence", "intake-missing-deslop"]


def test_missing_only_digest_records_exactly_that_finding(rig):
    tid = rig.task()
    assert rig.apply(tid, _code(tid, evidence=_evidence())) == "CHANGES_REQUESTED"
    assert [f["kind"] for f in rig.feedback_findings(tid)] == ["intake-missing-artifact-digest"]
    assert rig.artifacts(tid) == []


def test_non_code_in_review_untouched(rig):
    tid = rig.task()
    result = {"task_id": tid, "state": "IN_REVIEW",
              "outputs": [{"kind": "code.backend", "uri": "dry://T-1", "version": "1", "digest": ""}]}
    assert rig.apply(tid, result) == "IN_REVIEW"
    assert rig.ts.get(tid)["state"] == "IN_REVIEW"
    assert rig.feedback_findings(tid) == []
    assert "intake_failures" not in rig.ts.get(tid)["notes_json"]


def test_three_identical_failures_escalate(rig):
    tid = rig.task()
    result = _code(tid)
    for _ in range(2):
        assert rig.apply(tid, result) == "CHANGES_REQUESTED"
        _rework(rig, tid)
    assert rig.apply(tid, result) == "ESCALATED"
    assert rig.ts.get(tid)["state"] == "ESCALATED"
    failures = rig.ts.get(tid)["notes_json"]["intake_failures"]
    assert list(failures.values()) == [3]
    sig = rig.intake_gate.signature(rig.intake_gate.evaluate(result))
    assert list(failures) == [sig]
    assert rig.escalations() == [{"task_id": tid, "signature": sig, "findings": [
        "intake-missing-artifact-digest", "intake-missing-test-evidence", "intake-missing-deslop"]}]
    assert rig.artifacts(tid) == []
