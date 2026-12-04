"""swarm.gsd_bind: PLAN step parsing, task binding, DONE transition records."""
import pytest

from swarm import gsd_bind

PLAN_4_STEPS = """# PLAN — fixture

## Step 1: scaffold
Do the scaffold.

## Step 2: bind
Do the binding.

## Step 3: emit
Do the emit.

## Step 4: verify
Do the verify.
"""


def _task(tid, state, notes=None):
    return {"task_id": tid, "title": tid, "state": state, "notes_json": dict(notes or {})}


def test_parse_steps_finds_four_step_headings():
    assert gsd_bind.parse_steps(PLAN_4_STEPS) == ["1", "2", "3", "4"]


def test_parse_steps_numbered_plan_fallback():
    text = "# PLAN\n\n## 1. Scope\n\n## 2. Acceptance\n"
    assert gsd_bind.parse_steps(text) == ["1", "2"]


def test_bind_four_steps_four_units_partial_completion(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN_4_STEPS, encoding="utf-8")
    tasks = [
        _task("T-Step-1", "DONE"),
        _task("T-Step-2", "DONE"),
        _task("T-Step-3", "IN_PROGRESS"),
        _task("T-Step-4", "PLANNED"),
    ]
    result = gsd_bind.bind(plan, tasks)
    assert result["units"] == ["T-Step-1", "T-Step-2", "T-Step-3", "T-Step-4"]
    assert [t["notes_json"]["gsd_step"] for t in tasks] == ["1", "2", "3", "4"]
    steps = result["steps"]
    assert steps["1"]["status"] == "done" and steps["2"]["status"] == "done"
    assert steps["3"]["status"] == "in-progress"
    assert steps["4"]["status"] == "pending"
    assert steps["1"]["done"] == 1 and steps["1"]["total"] == 1


def test_bind_marks_partial_when_some_units_done(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN_4_STEPS, encoding="utf-8")
    tasks = [_task("T1", "DONE"), _task("T2", "PLANNED"), _task("T3", "PLANNED"), _task("T4", "PLANNED")]
    # sidecar-free order fallback: four tasks onto four steps
    result = gsd_bind.bind(plan, tasks)
    statuses = [result["steps"][s]["status"] for s in ("1", "2", "3", "4")]
    assert statuses == ["done", "pending", "pending", "pending"]


def test_bind_sidecar_explicit_mapping(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("# PLAN\n\n## Scope\n\nNothing numbered.\n", encoding="utf-8")
    tasks = [_task("T-a", "DONE"), _task("T-b", "DONE")]
    result = gsd_bind.bind(plan, tasks, sidecar={"step-a": ["T-a"], "step-b": ["T-b"]})
    assert list(result["steps"]) == ["step-a", "step-b"]
    assert result["steps"]["step-a"]["status"] == "done"
    assert tasks[0]["notes_json"]["gsd_step"] == "step-a"


def test_bind_without_steps_is_e_input():
    with pytest.raises(Exception) as excinfo:
        gsd_bind.bind("# PLAN\n\nNo headings.\n", [_task("T", "PLANNED")])
    assert "E-INPUT" in str(excinfo.value)


def test_on_unit_done_emits_feed_shaped_record(tmp_path):
    task = _task("T-Step-2", "DONE", {"gsd_step": "2"})
    task["correlation_id"] = "corr-1"
    sent = []
    result = gsd_bind.on_unit_done(task, phase="execute", emit=sent.append)
    assert result["type"] == "emitted"
    record = sent[0]
    assert record["node_id"] == "2" and record["step_id"] == "2"
    assert record["phase"] == "execute" and record["phaseId"] == "2"
    assert record["from"] == "IN_PROGRESS" and record["to"] == "DONE"
    assert record["planning_session_id"] == "corr-1"
    assert record["source"] == "emitted"


def test_on_unit_done_refuses_unmapped_phase():
    task = _task("T1", "DONE", {"gsd_step": "1"})
    sent = []
    result = gsd_bind.on_unit_done(task, phase="frobnicate", emit=sent.append)
    assert result["type"] == "refused"
    assert result["reason"]["field"] == "phase"
    assert sent == []


def test_on_unit_done_refuses_missing_step_binding():
    task = _task("T1", "DONE")
    result = gsd_bind.on_unit_done(task, phase="ship", emit=lambda r: None)
    assert result["type"] == "refused"
    assert result["reason"]["field"] == "node_id"


def test_on_unit_done_emit_failure_is_fail_open():
    task = _task("T1", "DONE", {"gsd_step": "1"})

    def _boom(record):
        raise ConnectionError("substrate down")

    result = gsd_bind.on_unit_done(task, phase="verify", emit=_boom)
    assert result["type"] == "dropped"
    assert "ConnectionError" in result["error"]
