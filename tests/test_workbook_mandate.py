"""Workbook mandate: brief workbooks land in task notes and head every assignment prompt."""
import hashlib
import importlib.util
import json
import sys

import pytest

from conftest import ROOT, run_script

from swarm.errors import SwarmError
from swarm.results import apply_result
from swarm.taskstore import TaskStore


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {rel}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _brief(tmp_path):
    first = tmp_path / "wb" / "architecture.md"
    second = tmp_path / "wb" / "data-contracts.md"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_bytes(b"architecture bytes")
    second.write_bytes(b"contract bytes")
    return (
        "Build the thing.\n\n"
        "Required workbooks - read these before anything else:\n"
        f"- Architecture: {first}\n"
        f"- Contracts: {second}\n"
        "\n"
        f"- After the blank line: {tmp_path}/wb/not-a-workbook.md\n"
    ), [str(first), str(second)]


def _plan(tmp_path, brief, prefix):
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    result = run_script("orch_plan.py", "--brief-text", brief, "--pattern", "hotfix", "--prefix", prefix,
                        "--json", env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout), env


def test_workbooks_extracted_from_the_brief_block(tmp_path):
    brief, paths = _brief(tmp_path)
    plan, _ = _plan(tmp_path, brief, "W")
    assert plan["tasks"]
    for task in plan["tasks"]:
        assert task["notes"]["required_workbooks"] == paths


def test_no_workbook_block_omits_required_workbooks(tmp_path):
    plan, _ = _plan(tmp_path, "Build the thing, no workbooks named.", "N")
    assert plan["tasks"]
    for task in plan["tasks"]:
        assert "required_workbooks" not in task["notes"]


def _prompt(tmp_path, notes):
    mod = _load("swarm_run_workbook_under_test", "scripts/swarm_run.py")
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="T-1", correlation_id="c", capability="code.backend", agent_id="A05",
                 title="work", notes=notes)
    return mod.assignment_prompt(store, store.get("T-1"), {"id": "A05", "slug": "a05-backend"}, tmp_path)


def _assert_mandate(prompt, paths):
    assert "## Required workbooks - read these before anything else" in prompt
    for path in paths:
        assert f"- {path}" in prompt
    assert "before any other work" in prompt
    assert "finish FAILED with error code E-DEP" in prompt
    assert "do no domain work" in prompt
    assert prompt.index("## Required workbooks") < prompt.index("## Working repository")
    assert "workbook_digests" in prompt
    assert "sha256" in prompt
    assert "refused mechanically" in prompt


def test_assignment_prompt_carries_the_mandate_after_the_lane_section(tmp_path):
    _, paths = _brief(tmp_path)
    prompt = _prompt(tmp_path, {"brief_excerpt": "brief", "required_workbooks": paths,
                                "role": "slice", "blast_radius": ["swarm/"], "branch": "swarm/W/api"})
    _assert_mandate(prompt, paths)
    assert prompt.index("## Blast radius") < prompt.index("## Required workbooks")


def test_assignment_prompt_without_workbooks_has_no_mandate(tmp_path):
    prompt = _prompt(tmp_path, {"brief_excerpt": "brief", "required_workbooks": []})
    assert "## Required workbooks" not in prompt
    assert "workbook_digests" not in prompt


def test_both_dispatch_paths_share_the_mandated_prompt(tmp_path):
    # swarm_run.dispatch writes the archived assignment file; orch_assign (swarm_assignment)
    # returns the prompt for a leased task. Both call the one assignment_prompt.
    assign = _load("orch_assign_workbook_under_test", "scripts/orch_assign.py")
    runner = sys.modules["scripts.swarm_run"]
    assert assign.assignment_prompt is runner.assignment_prompt
    _, paths = _brief(tmp_path)
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="T-2", correlation_id="c", capability="code.backend", agent_id="A05",
                 title="work", notes={"brief_excerpt": "brief", "required_workbooks": paths})
    prompt = assign.assignment_prompt(store, store.get("T-2"), {"id": "A05", "slug": "a05-backend"}, tmp_path)
    _assert_mandate(prompt, paths)


def test_archived_assignment_file_contains_the_mandate(tmp_path):
    brief, paths = _brief(tmp_path)
    _, env = _plan(tmp_path, brief, "W")
    dry = run_script("swarm_run.py", "--dry-run", "--json", env=env)
    assert dry.returncode == 0, dry.stdout[-1500:] + dry.stderr[-800:]
    assignments = list((tmp_path / ".swarm" / "assignments").glob("W-*.md"))
    assert assignments
    for path in assignments:
        _assert_mandate(path.read_text(encoding="utf-8"), paths)


def _workbook_files(tmp_path):
    first = tmp_path / "wb" / "architecture.md"
    second = tmp_path / "wb" / "data-contracts.md"
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_bytes(b"architecture bytes")
    second.write_bytes(b"contract bytes")
    paths = [str(first), str(second)]
    digests = {p: hashlib.sha256((tmp_path / "wb" / name).read_bytes()).hexdigest()
               for p, name in zip(paths, ["architecture.md", "data-contracts.md"])}
    return paths, digests


def _leased_store(tmp_path, notes, tid="T-1"):
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id=tid, correlation_id="c", capability="code.backend", agent_id="A05",
                 title="work", notes=notes)
    for state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
        store.transition(tid, state)
    return store


def _apply(store, result, mode, tid="T-1", events=None):
    emit = (lambda etype, payload: events.append((etype, payload))) if events is not None else (lambda *a, **k: None)
    return apply_result(store, store.get(tid), agent_id="A05", result=result, meta={}, emit=emit, mode=mode)


def test_in_review_without_digests_refused_headless(tmp_path):
    paths, _ = _workbook_files(tmp_path)
    store = _leased_store(tmp_path, {"required_workbooks": paths})
    events = []
    outcome = _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"}, "headless", events=events)
    assert outcome == "FAILED"
    assert store.get("T-1")["state"] == "FAILED"
    assert "IN_REVIEW" not in [h["to_state"] for h in store.history("T-1")]
    assert any(paths[0] in p["reason"] for t, p in events if t == "task.result.rejected")


def test_in_review_with_wrong_digest_refused_headless(tmp_path):
    paths, digests = _workbook_files(tmp_path)
    store = _leased_store(tmp_path, {"required_workbooks": paths})
    wrong = dict(digests, **{paths[0]: "0" * 64})
    outcome = _apply(store, {"task_id": "T-1", "state": "IN_REVIEW", "workbook_digests": wrong}, "headless")
    assert outcome == "FAILED"
    assert store.get("T-1")["state"] == "FAILED"


def test_in_review_with_correct_digests_applied(tmp_path):
    paths, digests = _workbook_files(tmp_path)
    store = _leased_store(tmp_path, {"required_workbooks": paths})
    outcome = _apply(store, {"task_id": "T-1", "state": "IN_REVIEW", "workbook_digests": digests}, "headless")
    assert outcome == "IN_REVIEW"
    assert store.get("T-1")["state"] == "IN_REVIEW"


def test_missing_workbook_file_refused_naming_path(tmp_path):
    paths, digests = _workbook_files(tmp_path)
    missing = str(tmp_path / "wb" / "gone.md")
    store = _leased_store(tmp_path, {"required_workbooks": [*paths, missing]})
    events = []
    outcome = _apply(store, {"task_id": "T-1", "state": "IN_REVIEW", "workbook_digests": digests},
                     "headless", events=events)
    assert outcome == "FAILED"
    assert store.get("T-1")["state"] == "FAILED"
    assert any(missing in p["reason"] and "E-DEP" in p["reason"] for t, p in events if t == "task.result.rejected")


def test_failed_result_without_digests_still_applied(tmp_path):
    paths, _ = _workbook_files(tmp_path)
    store = _leased_store(tmp_path, {"required_workbooks": paths})
    outcome = _apply(store, {"task_id": "T-1", "state": "FAILED",
                             "error": {"code": "E-INTERNAL", "message": "boom"}}, "headless")
    assert outcome == "FAILED"
    assert store.get("T-1")["state"] == "FAILED"


def test_ingest_missing_proof_raises(tmp_path):
    paths, _ = _workbook_files(tmp_path)
    store = _leased_store(tmp_path, {"required_workbooks": paths})
    with pytest.raises(SwarmError) as excinfo:
        _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"}, "ingest")
    assert paths[0] in str(excinfo.value)
    assert store.get("T-1")["state"] == "IN_PROGRESS"


def test_task_without_workbooks_in_review_without_digests_applied(tmp_path):
    store = _leased_store(tmp_path, {"brief_excerpt": "brief"})
    outcome = _apply(store, {"task_id": "T-1", "state": "IN_REVIEW"}, "ingest")
    assert outcome == "IN_REVIEW"
    assert store.get("T-1")["state"] == "IN_REVIEW"


def test_canned_result_includes_digests_for_existing_workbooks(tmp_path):
    paths, digests = _workbook_files(tmp_path)
    missing = str(tmp_path / "wb" / "gone.md")
    mod = _load("swarm_run_canned_workbook_under_test", "scripts/swarm_run.py")
    task = {"task_id": "T-1", "capability": "code.backend", "title": "work",
            "notes_json": {"required_workbooks": [*paths, missing]}}
    payload = json.loads(mod.canned_result(task, {"id": "A05"}).split("```json", 1)[1].split("```", 1)[0])
    assert payload["workbook_digests"] == digests
