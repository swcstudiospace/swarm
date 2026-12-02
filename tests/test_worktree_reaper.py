"""swarm/worktree_reaper.py + scripts/swarm_reaper.py: reaper report, registry, guarded reap."""
import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from conftest import run_script  # noqa: E402
from swarm.worktree_reaper import (  # noqa: E402
    IDLE_THRESHOLD_SECS,
    build_registry,
    build_report,
    classify,
    dir_size_bytes,
    probe_worktrees,
    reap_eligible,
)

OLD = 1_577_836_800  # 2020-01-01T00:00:00Z
DAY = 24 * 3600


# ---------------------------------------------------------------------------
# Pure classify (plain dicts, no git)
# ---------------------------------------------------------------------------

def _entry(**over):
    e = {"path": "/tmp/wt-x", "branch": "done", "head": "a" * 40,
         "clean_tracked": True, "untracked": [], "merged": True, "pushed": False,
         "live_cwd": False, "last_activity_epoch": OLD, "size_bytes": 123, "size_errors": 0}
    e.update(over)
    return e


def test_threshold_mirrors_rust_constant():
    assert IDLE_THRESHOLD_SECS == 7 * 24 * 3600


def test_classify_merged_clean_old_is_eligible():
    out = classify(_entry(), now=OLD + 31 * DAY)
    assert out["decision"] == "eligible" and out["reasons"] == []
    assert out["idle_secs"] == 31 * DAY


def test_classify_pushed_alone_is_eligible_and_idle_boundary_is_young():
    assert classify(_entry(merged=False, pushed=True), now=OLD + 8 * DAY)["decision"] == "eligible"
    boundary = classify(_entry(), now=OLD + IDLE_THRESHOLD_SECS)
    assert boundary["decision"] == "hold" and boundary["reasons"] == ["young"]


def test_classify_tracked_wip_holds():
    out = classify(_entry(clean_tracked=False), now=OLD + 31 * DAY)
    assert out["decision"] == "hold" and out["reasons"] == ["wip"]


def test_classify_young_holds():
    out = classify(_entry(), now=OLD + 3600)
    assert out["decision"] == "hold" and out["reasons"] == ["young"]


def test_classify_unpushed_and_unmerged_holds():
    out = classify(_entry(merged=False, pushed=False), now=OLD + 31 * DAY)
    assert out["decision"] == "hold" and out["reasons"] == ["unmerged-unpushed"]


def test_classify_in_use_via_injected_live_cwd_set():
    out = classify(_entry(), now=OLD + 31 * DAY, live_cwd_paths={"/tmp/wt-x/sub/dir"})
    assert out["decision"] == "hold" and out["reasons"] == ["in-use"] and out["live_cwd"] is True
    direct = classify(_entry(live_cwd=True), now=OLD + 31 * DAY)
    assert direct["reasons"] == ["in-use"]


def test_classify_does_not_mutate_input_and_collects_reasons():
    e = _entry(clean_tracked=False, merged=False, pushed=False, live_cwd=True)
    out = classify(e, now=OLD)
    assert out["reasons"] == ["wip", "unmerged-unpushed", "in-use", "young"]
    assert "decision" not in e


# ---------------------------------------------------------------------------
# Size walk excludes .git
# ---------------------------------------------------------------------------

def test_size_excludes_dotgit_dir_and_file(tmp_path):
    wt = tmp_path / "wt"
    (wt / ".git" / "objects").mkdir(parents=True)
    (wt / "a.txt").write_text("abc")
    (wt / ".git" / "objects" / "big").write_bytes(b"x" * 100)
    assert dir_size_bytes(wt) == (3, 0)

    wt2 = tmp_path / "wt2"
    wt2.mkdir()
    (wt2 / ".git").write_text("gitdir: /elsewhere/.git/worktrees/wt2\n")
    (wt2 / "b.txt").write_text("ab")
    assert dir_size_bytes(wt2) == (2, 0)


# ---------------------------------------------------------------------------
# Real tmp git repos: probe + classify
# ---------------------------------------------------------------------------

def _git(cwd, *args, date=None):
    env = dict(os.environ)
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout.strip()


@pytest.fixture()
def merged_repo(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt-done"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base", date="2020-01-01T00:00:00+00:00")
    _git(repo, "branch", "done")
    _git(repo, "worktree", "add", str(wt), "done")
    (wt / "feature.txt").write_text("done work\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-m", "work", date="2020-01-01T00:00:00+00:00")
    _git(repo, "merge", "--no-ff", "done", "-m", "merge done")
    return repo, wt


def _probed(repo, wt, now):
    entries = probe_worktrees(repo, now=now)
    by_path = {e["path"]: e for e in entries}
    key = str(Path(wt).resolve())
    assert key in by_path, by_path.keys()
    return by_path[key]


def test_probe_merged_clean_old_worktree_is_eligible(merged_repo):
    repo, wt = merged_repo
    e = _probed(repo, wt, now=OLD + 31 * DAY)
    assert e["branch"] == "done" and e["clean_tracked"] is True and e["untracked"] == []
    assert e["merged"] is True and e["pushed"] is False and e["live_cwd"] is False
    assert e["last_activity_epoch"] == OLD
    assert e["size_bytes"] == len("base\n") + len("done work\n")  # .git pointer file excluded
    out = classify(e, now=OLD + 31 * DAY)
    assert out["decision"] == "eligible" and out["reasons"] == []


def test_probe_tracked_wip_holds_and_untracked_listed_separately(merged_repo):
    repo, wt = merged_repo
    (wt / "feature.txt").write_text("changed\n")
    (wt / "scratch.txt").write_text("scratch\n")
    e = _probed(repo, wt, now=OLD + 31 * DAY)
    assert e["clean_tracked"] is False and e["untracked"] == ["scratch.txt"]
    assert classify(e, now=OLD + 31 * DAY)["reasons"] == ["wip"]


def test_probe_young_head_holds(merged_repo):
    repo, wt = merged_repo
    e = _probed(repo, wt, now=OLD + 3600)
    assert classify(e, now=OLD + 3600)["reasons"] == ["young"]



# ---------------------------------------------------------------------------
# reap_eligible: deletion only for explicit, still-eligible, non-primary paths
# ---------------------------------------------------------------------------

def test_reap_eligible_removes_old_clean_merged_and_preserves_branch(merged_repo):
    repo, wt = merged_repo
    results = reap_eligible(repo, [str(wt)], now=OLD + 31 * DAY)
    assert results == [{"path": str(wt.resolve()), "removed": True, "reason": ""}]
    assert not wt.exists()
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert str(wt.resolve()) not in listed and str(repo.resolve()) in listed
    probed_paths = [e["path"] for e in probe_worktrees(repo, now=OLD + 31 * DAY)]
    assert probed_paths == [str(repo.resolve())]
    # Branch ref survives: no branch deletion.
    assert _git(repo, "rev-parse", "--verify", "refs/heads/done")
    assert _git(repo, "branch", "--list", "done")


def test_reap_skips_entry_that_became_dirty_after_report(merged_repo):
    repo, wt = merged_repo
    report = build_report(probe_worktrees(repo, now=OLD + 31 * DAY), now=OLD + 31 * DAY)
    row = {e["path"]: e for e in report["entries"]}[str(wt.resolve())]
    assert row["decision"] == "eligible"
    (wt / "feature.txt").write_text("changed after report\n")
    results = reap_eligible(repo, [str(wt)], now=OLD + 31 * DAY)
    assert results[0]["removed"] is False and "wip" in results[0]["reason"]
    assert wt.exists() and _git(repo, "branch", "--list", "done")


def test_reap_skips_primary_worktree(merged_repo):
    repo, wt = merged_repo
    results = reap_eligible(repo, [str(repo)], now=OLD + 31 * DAY)
    assert results == [{"path": str(repo.resolve()), "removed": False, "reason": "primary"}]
    assert repo.exists() and wt.exists()


def test_reap_skips_path_not_registered_by_git(merged_repo, tmp_path):
    repo, wt = merged_repo
    ghost = tmp_path / "not-a-worktree"
    results = reap_eligible(repo, [str(ghost)], now=OLD + 31 * DAY)
    assert results[0]["removed"] is False and results[0]["reason"] == "not-registered"
    assert wt.exists()


def test_reap_unlisted_eligible_entry_is_not_removed(merged_repo):
    repo, wt = merged_repo
    assert reap_eligible(repo, [], now=OLD + 31 * DAY) == []
    assert wt.exists()


def test_script_reap_path_removes_listed_and_reports_results(merged_repo):
    repo, wt = merged_repo
    env = {"SWARM_DIR": str(repo / ".swarm")}
    r = run_script("swarm_reaper.py", "--json", "--root", str(repo), "--task-id", "T-reaper",
                   "--reap-path", str(wt), env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout)
    assert out["report"]["dry_run"] is True  # report ran first, unchanged
    assert out["reap_results"] == [{"path": str(wt.resolve()), "removed": True, "reason": ""}]
    assert "reap:" in out["summary"] and str(wt.resolve()) in out["summary"]
    assert not wt.exists()
    assert _git(repo, "rev-parse", "--verify", "refs/heads/done")

def _snapshot(tree: Path):
    return {str(p.relative_to(tree)): (hashlib.sha256(p.read_bytes()).hexdigest(),
                                       p.stat().st_mtime_ns)
            for p in sorted(tree.rglob("*")) if p.is_file() and ".git" != p.name}


def test_report_and_script_perform_zero_deletions(merged_repo, tmp_path):
    repo, wt = merged_repo
    before = _snapshot(wt)
    entries = probe_worktrees(repo, now=OLD + 31 * DAY)
    report = build_report(entries, now=OLD + 31 * DAY)
    assert report["dry_run"] is True and report["eligible_count"] >= 1

    env = {"SWARM_DIR": str(repo / ".swarm")}
    r = run_script("swarm_reaper.py", "--json", "--root", str(repo), "--task-id", "T-reaper",
                   env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout)
    assert out["status"] == "ok" and out["report"]["dry_run"] is True
    assert (repo / ".swarm" / "worktree-registry.json").exists()
    assert (repo / ".swarm" / "events.jsonl").exists()
    assert _snapshot(wt) == before and wt.exists()
    assert _git(repo, "branch", "--list", "done")


# ---------------------------------------------------------------------------
# Registry projection
# ---------------------------------------------------------------------------

def test_registry_preserves_created_at_and_derives_states(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("SWARM_DIR", str(repo / ".swarm"))
    raw = [
        _entry(path=str(repo / "wt-live"), live_cwd=True),
        _entry(path=str(repo / "wt-done")),
        _entry(path=str(repo / "wt-young"), last_activity_epoch=OLD),
    ]
    first = build_registry(repo, raw, now=OLD + 31 * DAY)
    assert first["schema"] == "swarm.worktree-registry.v1" and first["dry_run"] is True
    rows = {r["path"]: r for r in first["worktrees"]}
    assert rows[str(repo / "wt-live")]["state"] == "active"
    assert rows[str(repo / "wt-done")]["state"] == "done"
    assert rows[str(repo / "wt-young")]["state"] == "done"  # old + merged: eligible -> done

    young = [_entry(path=str(repo / "wt-young"), last_activity_epoch=OLD + 31 * DAY)]
    second = build_registry(repo, young, now=OLD + 31 * DAY + 10)
    row = second["worktrees"][0]
    assert row["created_at"] == OLD + 31 * DAY  # first seen preserved
    assert row["last_heartbeat"] == OLD + 31 * DAY + 10
    assert row["state"] == "idle" and row["correlation_id"] is None
    assert row["branch"] == "done" and row["head"] == "a" * 40
    on_disk = json.loads((repo / ".swarm" / "worktree-registry.json").read_text())
    assert on_disk["schema"] == "swarm.worktree-registry.v1"


def test_registry_young_entry_is_idle(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("SWARM_DIR", str(repo / ".swarm"))
    doc = build_registry(repo, [_entry(path=str(repo / "wt"))], now=OLD + 60)
    assert doc["worktrees"][0]["state"] == "idle"


# ---------------------------------------------------------------------------
# Script surface: dry-run, table, no deletion path, TS twin
# ---------------------------------------------------------------------------

def test_script_dry_run_json_is_canned_and_writes_no_registry(tmp_path):
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    r = run_script("swarm_reaper.py", "--json", "--dry-run", "--root", str(tmp_path), env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout)
    assert out["source"] == "dry-run" and out["report"]["dry_run"] is True
    by_path = {e["path"]: e for e in out["report"]["entries"]}
    assert by_path["/tmp/worktrees/old-merged"]["decision"] == "eligible"
    assert by_path["/tmp/worktrees/fresh-wip"]["decision"] == "hold"
    assert "wip" in by_path["/tmp/worktrees/fresh-wip"]["reasons"]
    assert not (tmp_path / ".swarm" / "worktree-registry.json").exists()


def test_script_text_mode_prints_report_table(tmp_path):
    r = run_script("swarm_reaper.py", "--dry-run", "--root", str(tmp_path),
                   env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "eligible" in r.stdout and "hold" in r.stdout and "4096" in r.stdout


def test_no_unapproved_deletion_code_path_in_script_or_module():
    for rel in ("scripts/swarm_reaper.py", "swarm/worktree_reaper.py"):
        src = (ROOT / rel).read_text()
        assert "--force" not in src and '"--delete"' not in src
        tree = ast.parse(src)
        reap_lines: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "reap_eligible":
                reap_lines = set(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.lineno not in reap_lines:
                segment = ast.get_source_segment(src, node) or ""
                is_subprocess = "subprocess" in segment or "_git(" in segment
                if is_subprocess:
                    assert "remove" not in segment and "prune" not in segment
    # Removal/prune live only inside reap_eligible, called only via --reap-path.
    module = (ROOT / "swarm/worktree_reaper.py").read_text()
    assert module.count('"remove"') == 1 and module.count('"prune"') == 1


def test_ts_twin_is_a_thin_passthrough():
    src = (ROOT / "scripts" / "ts" / "swarm_reaper.ts").read_text()
    assert 'passthrough("swarm_reaper")' in src and "passthrough.ts" in src
