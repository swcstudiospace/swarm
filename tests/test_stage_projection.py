"""swarm.stage_projection: FSM-wins projection onto the live pool.

Source: claude-ultrathink ``src/workflow/phase-loop.ts`` ``deriveLifecycle``
(``FSM_SCHEMA_VERSION=2``). These tests pin the ``{'stage': str}`` seam, the
``PhaseLoopState`` lifecycle derivation (``derive_lifecycle``), the FSM-wins
correction, the single drift event, the E_INPUT refusals, and the nullable
default in the ``swarm.live.v1`` pool doc (built the way
tests/test_telemetry.py builds it).
"""
import pytest

from swarm import stage_projection, telemetry
from swarm.errors import ErrorCode, SwarmError
from swarm.scheduler_ports import (
    HOLD_TRANSITIONS, STAGE_TRANSITIONS, VERDICT_TRANSITIONS, WorkflowStage,
)


def _pool(**overrides):
    pool = {"pool_id": "corr-1", "correlation_id": "corr-1", "capacity": 4,
            "effective_parallel": 2, "state": "running", "lanes": [], "claims": [],
            "stalled": False, "workflow_stage_projection": None}
    pool.update(overrides)
    return pool


def test_agreement_leaves_pool_unchanged_and_no_drift():
    pool = _pool(workflow_stage_projection="execute")
    before = dict(pool)
    result, drift = stage_projection.project(pool, {"stage": "execute"})
    assert result is pool and pool == before
    assert drift is None


def test_disagreement_fsm_wins_and_emit_drift_emits_exactly_one_record():
    pool = _pool(workflow_stage_projection="plan")
    result, drift = stage_projection.project(pool, {"stage": "execute"})
    assert result is pool
    assert pool["workflow_stage_projection"] == "execute"  # FSM wins
    assert drift == {"from": "plan", "to": "execute"}

    calls = []
    stage_projection.emit_drift(pool, drift, lambda *args: calls.append(args))
    assert len(calls) == 1
    event_type, payload = calls[0]
    assert event_type == "stage.drift"
    assert payload["from"] == "plan" and payload["to"] == "execute"
    assert payload["pool_id"] == "corr-1" and payload["correlation_id"] == "corr-1"


def test_emit_drift_with_no_drift_emits_nothing():
    calls = []
    assert stage_projection.emit_drift(_pool(), None, lambda *args: calls.append(args)) is None
    assert calls == []


def test_first_projection_from_null_is_drift_to_fsm_stage():
    pool = _pool()  # workflow_stage_projection is None by default
    _, drift = stage_projection.project(pool, {"stage": "discuss"})
    assert pool["workflow_stage_projection"] == "discuss"
    assert drift == {"from": None, "to": "discuss"}


@pytest.mark.parametrize("fsm_state", [{}, {"stage": ""}, {"stage": "   "}, {"stage": None}, {"other": "x"}])
def test_missing_or_blank_stage_raises_e_input_and_leaves_pool_unchanged(fsm_state):
    pool = _pool(workflow_stage_projection="plan")
    with pytest.raises(SwarmError) as ei:
        stage_projection.project(pool, fsm_state)
    assert ei.value.code is ErrorCode.E_INPUT
    assert pool["workflow_stage_projection"] == "plan"


def test_read_fsm_state_from_json_file(tmp_path):
    path = tmp_path / "fsm.json"
    path.write_text('{"stage": "verify"}', encoding="utf-8")
    pool = _pool()
    stage_projection.project(pool, stage_projection.read_fsm_state(path))
    assert pool["workflow_stage_projection"] == "verify"


def test_live_doc_pool_has_null_workflow_stage_projection_by_default():
    # Built the way tests/test_telemetry.py builds a live doc (build_snapshot).
    doc = telemetry.build_snapshot([], correlation_id="corr-1", seq=1, updated_wall=1_700_000_000.0,
                                   elapsed_s=10.0, max_parallel=4, effective_parallel=2, degraded=None)
    assert doc["schema"] == "swarm.live.v1"
    assert "workflow_stage_projection" in doc["pool"]
    assert doc["pool"]["workflow_stage_projection"] is None


def _record(**overrides):
    record = {"runtimeId": "deadbeef", "phaseOrder": [], "executeStarts": 0,
              "shipStarts": 0, "operatorConfirmations": 0, "humanItems": []}
    record.update(overrides)
    return record


@pytest.mark.parametrize("phase_order, expected", [
    ([], "ready"),
    (["Discuss"], "discussing"),
    (["Discuss", "Plan"], "planning"),
    (["Discuss", "Plan", "Execute"], "executing"),
    (["Discuss", "Plan", "Execute", "Verify"], "verifying"),
    (["Discuss", "Plan", "Execute", "Verify", "Ship"], "completed"),
    (["Discuss", "Mystery"], "blocked"),
])
def test_derive_lifecycle_by_last_phase(phase_order, expected):
    assert stage_projection.derive_lifecycle(_record(phaseOrder=phase_order)) == expected


def test_derive_lifecycle_verify_blocked_only_when_audits_are_fail_only():
    verify = ["Discuss", "Plan", "Execute", "Verify"]
    fail_only = _record(phaseOrder=verify, audits=[{"id": "a1", "result": "fail"}])
    assert stage_projection.derive_lifecycle(fail_only) == "blocked"
    fail_and_pass = _record(phaseOrder=verify, audits=[{"id": "a1", "result": "fail"},
                                                      {"id": "a2", "result": "pass"}])
    assert stage_projection.derive_lifecycle(fail_and_pass) == "verifying"
    pass_only = _record(phaseOrder=verify, audits=[{"id": "a1", "result": "pass"}])
    assert stage_projection.derive_lifecycle(pass_only) == "verifying"
    no_audits = _record(phaseOrder=verify)  # no 'audits' key at all
    assert stage_projection.derive_lifecycle(no_audits) == "verifying"


def test_derive_lifecycle_open_human_item_awaits_decision():
    record = _record(phaseOrder=["Discuss"], humanItems=[{"id": "h1", "state": "open"}])
    assert stage_projection.derive_lifecycle(record) == "awaiting-decision"
    resolved = _record(phaseOrder=["Discuss"], humanItems=[{"id": "h1", "state": "resolved"}])
    assert stage_projection.derive_lifecycle(resolved) == "discussing"


def test_derive_lifecycle_cleaned_up_wins_over_ship_and_checkpoint():
    record = _record(phaseOrder=["Discuss", "Plan", "Execute", "Verify", "Ship"],
                     cleanedUpAt="2026-01-01T00:00:00Z")
    assert stage_projection.derive_lifecycle(record, checkpoint={"reason": "x", "at": "2026-01-02"}) == "cleaned-up"


def test_derive_lifecycle_paused_by_explicit_checkpoint():
    record = _record(phaseOrder=["Discuss", "Plan"])
    assert stage_projection.derive_lifecycle(record, checkpoint={"reason": "x", "at": "2026-01-01"}) == "paused"
    assert stage_projection.stage_of_record(record, checkpoint={"reason": "x", "at": "2026-01-01"}) == "paused"
    assert stage_projection.derive_lifecycle(record) == "planning"


def test_stage_of_record_reads_checkpoint_from_the_record():
    record = _record(phaseOrder=["Discuss", "Plan"], checkpoint={"reason": "x", "at": "2026-01-01"})
    assert stage_projection.stage_of_record(record) == "paused"
    assert stage_projection.stage_of_record(record, checkpoint=None) == "planning"


def test_project_with_full_record_set():
    pool = _pool(workflow_stage_projection="plan")
    record = _record(phaseOrder=["Discuss", "Plan", "Execute"])
    result, drift = stage_projection.project(pool, record)
    assert result is pool
    assert pool["workflow_stage_projection"] == "executing"
    assert drift == {"from": "plan", "to": "executing"}


def test_project_with_record_checkpoint_inside_record_is_paused():
    pool = _pool()
    record = _record(phaseOrder=["Discuss"], checkpoint={"reason": "x", "at": "2026-01-01"})
    _, drift = stage_projection.project(pool, record)
    assert pool["workflow_stage_projection"] == "paused"
    assert drift == {"from": None, "to": "paused"}


def test_project_with_json_file_record(tmp_path):
    path = tmp_path / "fsm.json"
    path.write_text('{"runtimeId": "deadbeef", "phaseOrder": ["Discuss", "Plan"], '
                    '"executeStarts": 0, "shipStarts": 0, "operatorConfirmations": 0, '
                    '"humanItems": []}', encoding="utf-8")
    pool = _pool()
    _, drift = stage_projection.project(pool, path)
    assert pool["workflow_stage_projection"] == "planning"
    assert drift == {"from": None, "to": "planning"}


@pytest.mark.parametrize("record", [{"phaseOrder": "Plan"}, {"phaseOrder": 123}, {"phaseOrder": None}])
def test_non_list_phase_order_raises_e_input_and_leaves_pool_unchanged(record):
    pool = _pool(workflow_stage_projection="plan")
    with pytest.raises(SwarmError) as ei:
        stage_projection.project(pool, record)
    assert ei.value.code is ErrorCode.E_INPUT
    assert pool["workflow_stage_projection"] == "plan"

def test_scheduler_stage_split_keeps_projection_vocabulary_stable():
    # E9: verdict/hold parking never mints a WorkflowStage value, so the
    # FSM-wins projection only ever sees WorkflowStage vocabulary on the
    # stage axis; entry/exit guards live in swarm.phase_state_store.
    stages = {s.value for s in WorkflowStage}
    assert {dst for _, dst in STAGE_TRANSITIONS} <= stages
    parked = {dst for _, dst in VERDICT_TRANSITIONS | HOLD_TRANSITIONS}
    assert not (parked & stages)
