"""Slice worktrees sit outside the checkout's protected state dirs; lane merges stay inside their blast radius."""
import os
import re
import subprocess
from types import SimpleNamespace

import pytest
from conftest import ROOT

from swarm import blast_radius
from swarm.blast_radius import (SLICE_ROOT_ENV, check_lane_scope, lane_radius, merge_branches, prepare_slice_worktree,
                                slice_worktree_path)
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import TaskStore
from test_blast_radius import _git, _repo, _runner


def _out(cwd, *args, text_input=None):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          input=text_input).stdout.strip()


def _lane(repo, branch):
    """A lane worktree of `repo` on `branch`, beside the checkout (never inside it)."""
    return prepare_slice_worktree(repo, repo.parent / f"lane-{branch.replace('/', '-')}", branch)


def _write_on(repo, branch, path, text="x\n"):
    """Commit `path` on a lane worktree of `branch`."""
    lane = _lane(repo, branch)
    target = lane / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(lane, "add", path)
    _git(lane, "commit", "-m", path)
    return lane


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


@pytest.mark.parametrize("root_name", ["inside-checkout", "under-dotswarm", "under-dotomp", "under-upper-dotswarm",
                                       "inside-runtime-root", "relative"])
def test_unsafe_slice_root_is_refused(tmp_path, monkeypatch, root_name):
    repo = _repo(tmp_path)
    roots = {
        "inside-checkout": str(repo / "lanes"),
        "under-dotswarm": str(tmp_path / "state" / ".swarm" / "w"),
        "under-dotomp": str(tmp_path / "state" / ".omp" / "w"),
        "under-upper-dotswarm": str(tmp_path / "state" / ".Swarm" / "w"),
        "inside-runtime-root": str(ROOT / "lanes"),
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


def test_same_named_checkout_is_refused_not_shared(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    first, second = _repo(tmp_path / "one"), _repo(tmp_path / "two")
    assert first.name == second.name
    dest = slice_worktree_path(first, "X-api")
    assert slice_worktree_path(second, "X-api") == dest
    prepare_slice_worktree(first, dest, "swarm/X/api")
    with pytest.raises(SwarmError) as clash:
        prepare_slice_worktree(second, dest, "swarm/X/api")
    assert clash.value.code == ErrorCode.E_CONTRACT and "another repository" in str(clash.value)


def test_worktree_git_cannot_identify_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    dest = slice_worktree_path(repo, "X-api")
    (dest / ".git").mkdir(parents=True)
    with pytest.raises(SwarmError) as broken:
        prepare_slice_worktree(repo, dest, "swarm/X/api")
    assert broken.value.code == ErrorCode.E_CONTRACT and "not a readable git worktree" in str(broken.value)


def test_checkout_itself_is_never_a_lane_worktree(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(SwarmError) as refused:
        prepare_slice_worktree(repo, repo, "swarm/X/api")
    assert refused.value.code == ErrorCode.E_CONTRACT


def _runner_args(dry_run):
    return SimpleNamespace(dry_run=dry_run, task_timeout=30, runtime="claude", claude_bin="claude", grok_bin="grok",
                           omp_bin="omp", permission_mode="acceptEdits", max_turns=1, model="", allowed_tools="")


def _slice_store(repo):
    store = TaskStore(repo / ".swarm" / "tasks.db")
    store.create(task_id="X-api", correlation_id="corr", capability="code.backend", title="api lane", agent_id="A05",
                 notes={"role": "slice", "blast_radius": ["swarm"], "branch": "swarm/X/api", "isolate": "worktree",
                        "gates": []})
    store.transition("X-api", "VALIDATED")
    store.transition("X-api", "PLANNED")
    return store


def test_runner_isolate_task_gets_a_worktree_outside_dotswarm(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    store = _slice_store(repo)
    runner = _runner()
    seen = []

    def capture(agent, prompt, workspace, args, on_session=None):
        seen.append((workspace, prompt))
        return "", {}

    monkeypatch.setattr(runner, "run_agent_headless", capture)
    runner.execute_one(store.path, store.get("X-api"), {"id": "A05", "slug": "a05-backend"}, _runner_args(False),
                       SimpleNamespace(emit=lambda *a, **k: None), repo, None)
    assert len(seen) == 1
    workspace, prompt = seen[0]
    expected = slice_worktree_path(repo, "X-api")
    assert workspace == expected and expected.is_dir()
    assert not {".swarm", ".omp"} & set(expected.parts) and repo.resolve() not in expected.parents
    assert f"## Working repository\n{expected}" in prompt


def test_dry_run_creates_no_lane_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
    repo = _repo(tmp_path)
    store = _slice_store(repo)
    runner = _runner()
    monkeypatch.setattr(runner, "run_agent_headless", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model ran")))
    runner.execute_one(store.path, store.get("X-api"), {"id": "A05", "slug": "a05-backend"}, _runner_args(True),
                       SimpleNamespace(emit=lambda *a, **k: None), repo, None)
    assert not slice_worktree_path(repo, "X-api").exists()


def test_lane_change_outside_its_radius_is_refused_before_any_merge(tmp_path):
    repo = _repo(tmp_path)
    _write_on(repo, "swarm/X/api", "other.txt")
    with pytest.raises(SwarmError) as outside:
        check_lane_scope(repo, "swarm/X/api", ["api.txt"])
    assert outside.value.code == ErrorCode.E_CONTRACT and "outside its blast radius" in str(outside.value)
    with pytest.raises(SwarmError):
        merge_branches(repo, ["swarm/X/api"], {"swarm/X/api": ["api.txt"]})
    assert not (repo / "other.txt").exists()


def test_lane_change_into_a_state_dir_is_refused_even_inside_the_radius(tmp_path):
    repo = _repo(tmp_path)
    _write_on(repo, "swarm/X/api", ".swarm/evil.txt")
    with pytest.raises(SwarmError) as state:
        check_lane_scope(repo, "swarm/X/api", [".swarm"])
    assert state.value.code == ErrorCode.E_CONTRACT and "protected state directory" in str(state.value)


def test_symlink_entry_is_refused_even_inside_the_radius(tmp_path):
    repo = _repo(tmp_path)
    lane = _lane(repo, "swarm/X/link")
    (lane / "docs").mkdir()
    os.symlink("../.swarm", lane / "docs" / "state")
    _git(lane, "add", "docs/state")
    _git(lane, "commit", "-m", "link")
    with pytest.raises(SwarmError) as link:
        check_lane_scope(repo, "swarm/X/link", ["docs"])
    assert link.value.code == ErrorCode.E_CONTRACT and "symlink or submodule" in str(link.value)


def test_gitlink_entry_is_refused_even_inside_the_radius(tmp_path):
    repo = _repo(tmp_path)
    lane = _lane(repo, "swarm/X/sub")
    head = _out(lane, "rev-parse", "HEAD")
    _git(lane, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/sub")
    _git(lane, "commit", "-m", "gitlink")
    with pytest.raises(SwarmError) as gitlink:
        check_lane_scope(repo, "swarm/X/sub", ["vendor"])
    assert gitlink.value.code == ErrorCode.E_CONTRACT and "symlink or submodule" in str(gitlink.value)


@pytest.mark.parametrize(("path", "refused"), [
    ("docs/guide.md", False),
    ("README.md", False),
    ("CHANGELOG.md", False),
    ("docs/diagram.png", True),
    ("tests/test_x.py", True),
    ("tests/conftest.py", True),
    ("AGENTS.md", True),
    ("scripts/gate.py", True),
    ("swarm/envelope.py", True),
    ("omp/src/guard.ts", True),
])
def test_merge_into_the_runtime_checkout_touches_only_docs_markdown_and_top_level_docs(tmp_path, monkeypatch, path,
                                                                                      refused):
    repo = _repo(tmp_path / "runtime")
    monkeypatch.setattr(blast_radius, "RUNTIME_ROOT", repo.resolve())
    _write_on(repo, "swarm/X/s", path)
    radius = [path.split("/")[0]]
    if refused:
        with pytest.raises(SwarmError) as policy:
            check_lane_scope(repo, "swarm/X/s", radius)
        assert policy.value.code == ErrorCode.E_POLICY and "human-approval" in str(policy.value)
    else:
        check_lane_scope(repo, "swarm/X/s", radius)


def test_runtime_target_is_matched_by_identity_not_by_spelling(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "runtime")
    alias = tmp_path / "alias"
    os.symlink(repo, alias)
    monkeypatch.setattr(blast_radius, "RUNTIME_ROOT", alias)  # the unresolved spelling of the same checkout
    _write_on(repo, "swarm/X/s", "scripts/gate.py")
    with pytest.raises(SwarmError) as policy:
        check_lane_scope(repo, "swarm/X/s", ["scripts"])
    assert policy.value.code == ErrorCode.E_POLICY


def test_join_refuses_a_branch_with_no_recorded_radius(tmp_path):
    repo = _repo(tmp_path)
    _write_on(repo, "swarm/X/api", "api.txt")
    with pytest.raises(SwarmError) as unchecked:
        merge_branches(repo, ["swarm/X/api"], {})
    assert unchecked.value.code == ErrorCode.E_CONTRACT and "no blast radius" in str(unchecked.value)


def test_lane_radius_reads_each_slice_task_from_the_join_dependencies(tmp_path):
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".swarm" / "tasks.db")
    store.create(task_id="X-api", correlation_id="corr", capability="code.backend", agent_id="A05",
                 notes={"role": "slice", "branch": "swarm/X/api", "blast_radius": ["api.txt"]})
    store.create(task_id="X-cli", correlation_id="corr", capability="code.backend", agent_id="A05",
                 notes={"role": "slice", "branch": "swarm/X/cli", "blast_radius": ["cli"]})
    store.create(task_id="X-join", correlation_id="corr", capability="ci.pipeline", agent_id="A11",
                 notes={"role": "join", "merge_branches": ["swarm/X/api", "swarm/X/cli"]},
                 depends_on=["X-api", "X-cli"])
    assert lane_radius(store, store.get("X-join")) == {"swarm/X/api": ["api.txt"], "swarm/X/cli": ["cli"]}


def test_two_slices_naming_one_branch_are_refused(tmp_path):
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".swarm" / "tasks.db")
    for task_id in ("X-a", "X-b"):
        store.create(task_id=task_id, correlation_id="corr", capability="code.backend", agent_id="A05",
                     notes={"role": "slice", "branch": "swarm/X/same", "blast_radius": ["x"]})
    store.create(task_id="X-join", correlation_id="corr", capability="ci.pipeline", agent_id="A11",
                 notes={"role": "join", "merge_branches": ["swarm/X/same"]}, depends_on=["X-a", "X-b"])
    with pytest.raises(SwarmError) as dup:
        lane_radius(store, store.get("X-join"))
    assert dup.value.code == ErrorCode.E_CONTRACT


def test_protected_dirs_match_the_guard():
    source = (ROOT / "omp" / "src" / "guard.ts").read_text(encoding="utf-8")
    listed = re.search(r"const PROTECTED_DIRS = \[([^\]]*)\]", source)
    assert listed is not None
    guard_dirs = set(re.findall(r'"([^"]+)"', listed.group(1)))
    assert guard_dirs == set(blast_radius._PROTECTED_STATE_DIRS)
