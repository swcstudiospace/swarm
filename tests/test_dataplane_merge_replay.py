"""CF-SWARM-19 speculative merge queue and 21 run replay."""
from __future__ import annotations

import subprocess

from dataplane_harness import A01, RUNNING, add_done, add_task, open_plane
from swarm import runlog
from swarm.dataplane import merge_queue, replay

BRANCHES = ("a", "b", "c")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                          capture_output=True, text=True, check=True).stdout


def _commit(repo, name):
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)


def _queue(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _commit(repo, "base")
    for branch in BRANCHES:
        _git(repo, "checkout", "-qb", branch, "main")
        _commit(repo, f"file-{branch}")
    _git(repo, "checkout", "-q", "main")
    plane = open_plane(tmp_path)
    for branch in BRANCHES:
        add_done(plane.store, f"task-{branch}", branch=branch)
        merge_queue.enqueue(plane, repo, branch, actor=A01, task_id=f"task-{branch}")
    return plane, repo


def _files(repo, ref):
    return set(_git(repo, "ls-tree", "--name-only", ref).split())


def test_given_three_green_candidates_when_batched_then_one_gate_run_merges_all_three(tmp_path):
    """Given three green candidates, when batched, then one gate run merges all three."""
    plane, repo = _queue(tmp_path)
    runs = []
    batch = merge_queue.run_batch(plane, repo, "main", lambda sha: runs.append(sha) is None, actor=A01)
    assert batch.merged == BRANCHES and len(runs) == 1
    assert _files(repo, "main") == {"base", "file-a", "file-b", "file-c"}


def test_given_one_breaks_the_batch_when_bisected_then_only_it_is_ejected(tmp_path):
    """Given one breaks the batch, when bisected, then only it is ejected."""
    plane, repo = _queue(tmp_path)
    batch = merge_queue.run_batch(plane, repo, "main", lambda sha: "file-b" not in _files(repo, sha), actor=A01)
    assert (batch.merged, batch.ejected) == (("a", "c"), ("b",))
    assert _files(repo, "main") == {"base", "file-a", "file-c"}


def test_given_the_base_moves_externally_when_merging_then_the_ref_update_is_refused_and_rebuilt(tmp_path):
    """Given the base moves externally, when merging, then the ref update is refused and the batch rebuilds."""
    plane, repo = _queue(tmp_path)
    runs: list[str] = []

    def gate(sha):
        runs.append(sha)
        if len(runs) == 1:
            _commit(repo, "external")
        return True

    batch = merge_queue.run_batch(plane, repo, "main", gate, actor=A01)
    assert len(runs) == 2 and batch.merged == BRANCHES
    assert _files(repo, "main") == {"base", "external", "file-a", "file-b", "file-c"}


def _failed_run(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, "FAILED")
    marker = tmp_path / "executed"
    runlog.emit("tool.call", {"command": f"touch {marker}"}, source="test", correlation_id="run-1", task_id="work",
                state_dir=plane.store.path.parent)
    session = replay.assemble(plane, "run-1")
    replay.open_cursor(plane, session.session_id, actor=A01)
    return plane, session, marker


def test_given_a_failed_run_when_replayed_to_a_frame_then_task_states_match_the_recorded_digest(tmp_path):
    """Given a failed run, when replayed to a frame, then task states match the recorded digest."""
    plane, session, _ = _failed_run(tmp_path)
    frames = [replay.frame(plane, session.session_id, n) for n in range(session.frames)]
    assert all(f.matches_digest for f in frames)
    assert frames[-1].states == {"work": "FAILED"}


def test_given_a_replay_reaches_a_tool_call_when_the_frame_is_shown_then_the_tool_is_not_executed(tmp_path):
    """Given a replay reaches a tool call, when the frame is shown, then the tool is not executed."""
    plane, session, marker = _failed_run(tmp_path)
    frames = [replay.frame(plane, session.session_id, n) for n in range(session.frames)]
    assert [f.detail["command"].split()[0] for f in frames if f.kind == "tool.call"] == ["touch"]
    assert not marker.exists()
