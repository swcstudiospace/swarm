"""Workbook steps in the lanes: verify, policy-render, step protocol, rework delta, brief."""
import hashlib
import importlib.util
import json
import sys

import pytest

from conftest import ROOT, run_script

from swarm.errors import ErrorCode, SwarmError
from swarm.results import apply_result
from swarm.taskstore import TaskStore
from swarm.workbook import (
    Workbook,
    WorkbookRef,
    WorkbookStep,
    render_brief,
    rework_delta,
    verify_workbook,
)


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {rel}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _wb_bytes(steps):
    return json.dumps({"steps": steps}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _wb_file(tmp_path, steps, name="wb.json"):
    body = _wb_bytes(steps)
    path = tmp_path / name
    path.write_bytes(body)
    return path, hashlib.sha256(body).hexdigest()


def test_verify_workbook_digest_mismatch_raises():
    body = _wb_bytes([{"id": "s1", "tools": ["Read"], "skills": [], "checks": ["c1"], "acceptance": "a1"}])
    ref = WorkbookRef(digest="0" * 64, handle="handle-1")
    with pytest.raises(SwarmError) as excinfo:
        verify_workbook(ref, fetch=lambda r: body)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "workbook digest mismatch: " + "0" * 64 in str(excinfo.value)


def test_verify_workbook_absent_is_fail_open():
    assert verify_workbook(WorkbookRef(digest="a" * 64, handle="missing"), fetch=lambda r: None) is None


def test_digest_mismatch_refusal_no_rows_written(tmp_path):
    path, digest = _wb_file(tmp_path, [{"id": "s1", "tools": ["Read"], "skills": [], "checks": ["c1"], "acceptance": "a1"}])
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    result = run_script("orch_plan.py", "--brief-text", "Build the thing", "--pattern", "hotfix",
                        "--prefix", "W", "--workbook", f"{'0' * 64}:{path}", "--json", env=env)
    assert result.returncode != 0
    assert f"workbook digest mismatch: {'0' * 64}" in (result.stdout + result.stderr)
    db = tmp_path / ".swarm" / "tasks.db"
    assert not db.exists() or TaskStore(db).list() == []


def test_plan_stamps_workbook_ref_on_every_task(tmp_path):
    path, digest = _wb_file(tmp_path, [{"id": "s1", "tools": ["Read"], "skills": [], "checks": ["c1"], "acceptance": "a1"}])
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    result = run_script("orch_plan.py", "--brief-text", "Build the thing", "--pattern", "hotfix",
                        "--prefix", "W", "--workbook", f"{digest}:{path}", "--json", env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout)
    assert plan["tasks"]
    for task in plan["tasks"]:
        assert task["notes"]["workbook_ref"] == {"digest": digest, "handle": str(path)}
        assert task["notes"]["workbook_step_ids"] == ["s1"]


def test_out_of_policy_tool_refusal_names_step():
    wb = Workbook(ref=WorkbookRef(digest="a" * 64, handle="h"),
                  steps=(WorkbookStep(id="s1", tools=("Read",)),
                         WorkbookStep(id="s2", tools=("EvilTool",))))
    manifest = [{"id": "A05", "tools": ["Read"], "registered_tools": []}]
    with pytest.raises(SwarmError) as excinfo:
        render_brief(wb, manifest)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "workbook step s2 requires tool EvilTool outside policy" in str(excinfo.value)


def _leased_store(tmp_path, notes, tid="T-1"):
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id=tid, correlation_id="c", capability="code.backend", agent_id="A05",
                 title="work", notes=notes)
    for state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
        store.transition(tid, state)
    return store


def _apply(store, result, mode="ingest"):
    return apply_result(store, store.get("T-1"), agent_id="A05", result=result, meta={},
                        emit=lambda *a, **k: None, mode=mode)


def test_sequential_skip_refused_at_ingest(tmp_path):
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": "a" * 64, "handle": "h"},
                                     "workbook_step_ids": ["s1", "s2"]})
    result = {"task_id": "T-1", "state": "IN_PROGRESS",
              "workbook_steps": [{"step_id": "s2", "state": "check-passed", "evidence": "e2"}]}
    with pytest.raises(SwarmError) as excinfo:
        _apply(store, result)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "workbook step s2" in str(excinfo.value)
    assert store.get("T-1")["state"] == "IN_PROGRESS"


def test_passing_step_without_evidence_refused_naming_step(tmp_path):
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": "a" * 64, "handle": "h"},
                                     "workbook_step_ids": ["s1", "s2"]})
    result = {"task_id": "T-1", "state": "IN_PROGRESS",
              "workbook_steps": [{"step_id": "s1", "state": "check-passed"}]}
    with pytest.raises(SwarmError) as excinfo:
        _apply(store, result)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "workbook step s1" in str(excinfo.value)


def test_steps_stored_in_notes_on_ingest(tmp_path):
    store = _leased_store(tmp_path, {"workbook_ref": {"digest": "a" * 64, "handle": "h"},
                                     "workbook_step_ids": ["s1", "s2"]})
    ev_path = tmp_path / "evidence.log"
    ev_path.write_text("evidence", encoding="utf-8")
    from swarm import loop_contract as _lc
    evidence = _lc._mint_evidence_attestation("a" * 64 + ":s1", ev_path, attempt=store.get("T-1")["attempt"])
    result = {"task_id": "T-1", "state": "IN_PROGRESS",
              "workbook_steps": [{"step_id": "s1", "state": "check-passed", "evidence": evidence},
                                 {"step_id": "s2", "state": "started"}]}
    assert _apply(store, result) == "IN_PROGRESS"
    steps = store.get("T-1")["notes_json"]["workbook_steps"]
    assert steps["a" * 64 + ":s1"]["state"] == "check-passed"
    assert steps["a" * 64 + ":s1"]["evidence"] == evidence


def test_rework_delta_keeps_passed_drops_failed():
    recorded = {}
    for i in range(7):
        state = "check-failed" if i in (2, 5) else "check-passed"
        recorded[f"d:s{i}"] = {"step_id": f"s{i}", "state": state, "evidence": f"e{i}", "digest": "d"}
    kept = rework_delta(recorded)
    assert sorted(kept) == [f"d:s{i}" for i in (0, 1, 3, 4, 6)]
    assert kept["d:s0"]["evidence"] == "e0"


def test_brief_render_contains_steps_in_order(tmp_path):
    steps = [{"id": f"s{i}", "tools": ["Read"], "skills": [], "checks": [f"c{i}"], "acceptance": f"a{i}"}
             for i in (1, 2, 3)]
    path, digest = _wb_file(tmp_path, steps)
    store = _leased_store(tmp_path, {"brief_excerpt": "brief",
                                     "workbook_ref": {"digest": digest, "handle": str(path)}})
    mod = _load("swarm_run_workbook_under_test", "scripts/swarm_run.py")
    prompt = mod.assignment_prompt(store, store.get("T-1"), {"id": "A05", "slug": "a05-backend"}, tmp_path)
    i1, i2, i3 = prompt.index("Step s1"), prompt.index("Step s2"), prompt.index("Step s3")
    assert i1 < i2 < i3
    assert "## Required workbooks" not in prompt


def test_rework_without_workbook_writes_no_workbook_steps_key(swarm_dir):
    """Rust-oracle parity: a rework outside the workbook protocol inserts no notes key."""
    from swarm.results import reconcile
    from swarm.taskstore import TaskState as S
    ts = TaskStore()
    ts.create(task_id="R-ok", correlation_id="rw", capability="code.backend", notes={})
    for step in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW"):
        ts.transition("R-ok", step)
    ts.required_gates = lambda task_id: ["review"]
    ts.latest_verdicts = lambda task_id, **k: {"review": {"verdict": "fail"}}
    log = reconcile(ts, "rw", lambda *_a, **_k: None)
    assert any("rework #1" in line for line in log)
    task = ts.get("R-ok")
    assert task["state"] == S.IN_PROGRESS.value
    assert "workbook_steps" not in task["notes_json"]
