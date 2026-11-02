"""Slice worktrees sit outside the checkout's protected state dirs; lane merges stay inside their blast radius."""
import re
from types import SimpleNamespace

import pytest
from conftest import ROOT

from swarm import blast_radius
from swarm.blast_radius import (SLICE_ROOT_ENV, check_lane_scope, lane_radius, merge_branches, prepare_slice_worktree,
                                slice_worktree_path)
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import TaskStore
from test_blast_radius import _git, _repo, _runner


def _write_on(repo, branch, path, text="x\n"):
    """Commit `path` on `branch`, a lane worktree of `repo` created for that branch."""
    lane = prepare_slice_worktree(repo, repo.parent / f"lane-{branch.replace('/', '-')}", branch)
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
                 notes={"role": "slice", "blast_radius": ["swarm/"], "branch": "swarm/X/api", "isolate": "worktree",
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


def test_lane_change_outside_its_radius_is_refused_before_any_merge(tmp_path, monkeypatch):
    monkeypatch.setenv(SLICE_ROOT_ENV, str(tmp_path / "slices"))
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


@pytest.mark.parametrize(("path", "refused"), [
    ("docs/guide.md", False),
    ("tests/test_x.py", False),
    ("README.md", False),
    ("scripts/gate.py", True),
    ("swarm/envelope.py", True),
    ("omp/src/guard.ts", True),
])
def test_merge_into_the_runtime_checkout_touches_only_docs_tests_and_markdown(tmp_path, monkeypatch, path, refused):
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


def test_protected_dirs_match_the_guard():
    source = (ROOT / "omp" / "src" / "guard.ts").read_text(encoding="utf-8")
    listed = re.search(r"const PROTECTED_DIRS = \[([^\]]*)\]", source)
    assert listed is not None
    guard_dirs = set(re.findall(r'"([^"]+)"', listed.group(1)))
    assert guard_dirs == set(blast_radius._PROTECTED_STATE_DIRS)
