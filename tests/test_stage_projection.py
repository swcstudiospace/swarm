"""swarm.stage_projection: provisional FSM-wins projection onto the live pool.

The FSM format is external/unknown; these tests pin only the adapter shape
``{'stage': str}``, the FSM-wins correction, the single drift event, the
E_INPUT refusal on a missing/blank stage, and the nullable default in the
``swarm.live.v1`` pool doc (built the way tests/test_telemetry.py builds it).
"""
import pytest

from swarm import stage_projection, telemetry
from swarm.errors import ErrorCode, SwarmError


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
