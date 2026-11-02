"""Slice worktrees sit outside the checkout's protected state dirs, and the runner hands the lane that path."""
import json
from types import SimpleNamespace

import pytest
from conftest import run_script

from swarm.blast_radius import SLICE_ROOT_ENV, prepare_slice_worktree, slice_worktree_path
from swarm.errors import ErrorCode, SwarmError
from swarm.manifest import get_agent
from swarm.taskstore import TaskStore
from test_blast_radius import BRIEF, _repo, _runner


def test_slice_path_sits_outside_checkout_and_state_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    path = slice_worktree_path(repo, "X-api")
    assert path == (tmp_path / "slices" / "repo-slices" / "X-api").resolve()
    assert repo.resolve() not in path.parents
    assert (repo / ".swarm").resolve() not in path.parents
    assert not {".swarm", ".omp"} & set(path.parts)


def test_default_root_is_home_src_worktrees(tmp_path, monkeypatch):
    monkeypatch.delenv(SLICE_ROOT_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _repo(tmp_path)
    assert slice_worktree_path(repo, "X-api") == (tmp_path / "home" / "src" / "worktrees" / "repo-slices" / "X-api").resolve()


@pytest.mark.parametrize("root_name", ["inside-checkout", "under-dotswarm", "under-dotomp", "relative"])
def test_unsafe_slice_root_is_refused(tmp_path, monkeypatch, root_name):
    repo = _repo(tmp_path)
    roots = {
        "inside-checkout": str(repo / "lanes"),
        "under-dotswarm": str(tmp_path / "state" / ".swarm" / "w"),
        "under-dotomp": str(tmp_path / "state" / ".omp" / "w"),
        "relative": "relative/root",
    }
    monkeypatch.setenv(SLICE_ROOT_ENV, roots[root_name])
    with pytest.raises(SwarmError) as refused:
        slice_worktree_path(repo, "X-api")
    assert refused.value.code == ErrorCode.E_CONTRACT


@pytest.mark.parametrize("task_id", ["", ".", "..", "../escape", "a/b"])
def test_task_id_that_is_not_one_path_component_is_refused(tmp_path, monkeypatch, task_id):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    with pytest.raises(SwarmError) as refused:
        slice_worktree_path(_repo(tmp_path), task_id)
    assert refused.value.code == ErrorCode.E_CONTRACT


def test_lane_worktree_is_created_at_the_slice_path_and_reused(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    dest = slice_worktree_path(repo, "X-api")
    made = prepare_slice_worktree(repo, dest, "swarm/X/api")
    assert made == dest and (made / ".git").exists()
    assert prepare_slice_worktree(repo, dest, "swarm/X/api") == dest


def test_same_named_checkout_does_not_share_a_slice_path(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    first, second = _repo(tmp_path / "one"), _repo(tmp_path / "two")
    assert first.name == second.name
    dest = slice_worktree_path(first, "X-api")
    assert slice_worktree_path(second, "X-api") == dest
    prepare_slice_worktree(first, dest, "swarm/X/api")
    with pytest.raises(SwarmError) as clash:
        prepare_slice_worktree(second, dest, "swarm/X/api")
    assert clash.value.code == ErrorCode.E_CONTRACT and "another repository" in str(clash.value)


def test_runner_isolate_task_gets_a_worktree_outside_dotswarm(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".swarm" / "tasks.db")
    store.create(task_id="X-api", correlation_id="corr", capability="code.backend", title="api lane", agent_id="A05",
                 notes={"role": "slice", "blast_radius": ["swarm/"], "branch": "swarm/X/api", "isolate": "worktree",
                        "gates": []})
    store.transition("X-api", "VALIDATED")
    store.transition("X-api", "PLANNED")
    runner = _runner()
    seen = []

    def capture(agent, prompt, workspace, args, on_session=None):
        seen.append((workspace, prompt))
        return "", {}

    monkeypatch.setattr(runner, "run_agent_headless", capture)
    args = SimpleNamespace(dry_run=False, task_timeout=30, runtime="claude", claude_bin="claude", grok_bin="grok",
                           omp_bin="omp", permission_mode="acceptEdits", max_turns=1, model="", allowed_tools="")
    runner.execute_one(store.path, store.get("X-api"), {"id": "A05", "slug": "a05-backend"}, args,
                       SimpleNamespace(emit=lambda *a, **k: None), repo, None)
    assert len(seen) == 1
    workspace, prompt = seen[0]
    expected = slice_worktree_path(repo, "X-api")
    assert workspace == expected and expected.is_dir()
    assert not {".swarm", ".omp"} & set(expected.parts) and repo.resolve() not in expected.parents
    assert f"## Working repository\n{expected}" in prompt


def test_plan_lane_prompt_names_its_slice_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    env = {"SWARM_DIR": str(repo / ".swarm")}
    plan = run_script("orch_plan.py", "--brief-text", BRIEF, "--pattern", "feature", "--prefix", "X",
                      "--risk-class", "medium", "--json", env=env)
    assert plan.returncode == 0, plan.stderr + plan.stdout
    assert json.loads(plan.stdout)["pattern"] == "parallel"
    store = TaskStore(repo / ".swarm" / "tasks.db")
    workspace = slice_worktree_path(repo, "X-api")
    prompt = _runner().assignment_prompt(store, store.get("X-api"), get_agent("A05"), workspace)
    assert f"## Working repository\n{workspace}" in prompt
