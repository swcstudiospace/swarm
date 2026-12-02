"""Workbook mandate: brief workbooks land in task notes and head every assignment prompt."""
import importlib.util
import json
import sys

from conftest import ROOT, run_script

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


def test_assignment_prompt_carries_the_mandate_after_the_lane_section(tmp_path):
    _, paths = _brief(tmp_path)
    prompt = _prompt(tmp_path, {"brief_excerpt": "brief", "required_workbooks": paths,
                                "role": "slice", "blast_radius": ["swarm/"], "branch": "swarm/W/api"})
    _assert_mandate(prompt, paths)
    assert prompt.index("## Blast radius") < prompt.index("## Required workbooks")


def test_assignment_prompt_without_workbooks_has_no_mandate(tmp_path):
    prompt = _prompt(tmp_path, {"brief_excerpt": "brief", "required_workbooks": []})
    assert "## Required workbooks" not in prompt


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
