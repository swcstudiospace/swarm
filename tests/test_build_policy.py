"""swarm/build_policy.py + scripts/swarm_build.py: ceiling bands, accounting, eviction safety."""
import fcntl
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from conftest import run_script  # noqa: E402
from swarm.build_policy import (  # noqa: E402
    BYTES_PER_GIB,
    REFUSE_FREE_BYTES,
    WARN_FREE_BYTES,
    ceiling_decision,
    eviction_plan,
    execute_eviction,
    measure_build_output,
)

GIB = BYTES_PER_GIB


def _wt(base: Path, name: str, target_bytes: int, source_bytes: int = 7) -> Path:
    wt = base / name
    (wt / "target" / "debug").mkdir(parents=True)
    (wt / "target" / "debug" / "out.bin").write_bytes(b"x" * target_bytes)
    (wt / "src.rs").write_bytes(b"s" * source_bytes)
    return wt


# ---------------------------------------------------------------------------
# Accounting: shared cache counted once, source never counted
# ---------------------------------------------------------------------------

def test_measure_counts_target_only_and_shared_cache_once(tmp_path):
    a = _wt(tmp_path, "a", 100)
    b = _wt(tmp_path, "b", 250)
    shared = tmp_path / "cargo"
    shared.mkdir()
    (shared / "registry.bin").write_bytes(b"c" * 40)

    out = measure_build_output([a, b], shared_cache=shared)

    assert {row["path"]: row["target_bytes"] for row in out["worktrees"]} == {
        str(a): 100, str(b): 250}
    assert out["shared_cache_bytes"] == 40
    # 100 + 250 + 40 once -- not 40 per worktree, and no source bytes (7 + 7).
    assert out["total_accounted"] == 390
    assert out["total_accounted_bytes"] == 390


def test_measure_shared_cache_not_double_counted_with_more_worktrees(tmp_path):
    wts = [_wt(tmp_path, f"w{i}", 10) for i in range(3)]
    out = measure_build_output(wts, shared_cache=123)
    assert out["shared_cache_bytes"] == 123
    assert out["total_accounted"] == 30 + 123


def test_measure_missing_target_and_missing_shared_cache_are_zero(tmp_path):
    wt = tmp_path / "bare"
    wt.mkdir()
    (wt / "main.rs").write_bytes(b"m" * 99)
    out = measure_build_output([wt], shared_cache=tmp_path / "nope")
    assert out["worktrees"][0]["target_bytes"] == 0
    assert out["shared_cache_bytes"] == 0
    assert out["total_accounted"] == 0


# ---------------------------------------------------------------------------
# Ceiling bands mirror Rust: Normal >20, Warn <=20, Refuse <=10 (at the line)
# ---------------------------------------------------------------------------

def test_bands_mirror_rust_thresholds():
    assert WARN_FREE_BYTES == 20 * GIB
    assert REFUSE_FREE_BYTES == 10 * GIB


def test_ceiling_normal_above_warn_line():
    d = ceiling_decision(20 * GIB + 1, 100 * GIB)
    assert d["level"] == "Normal"
    assert d["throttle_divisor"] == 1 and d["throttle"] is False
    assert d["would_refuse"] is False and d["refused"] is False


def test_ceiling_warn_at_warn_line_halves_parallelism():
    d = ceiling_decision(20 * GIB, 100 * GIB)
    assert d["level"] == "Warn"
    assert d["warn_active"] is True
    assert d["throttle_divisor"] == 2 and d["throttle"] is True
    assert d["would_refuse"] is False and d["refused"] is False


def test_ceiling_refuse_band_would_refuse_without_enforce():
    for free in (10 * GIB, 10 * GIB - 1, 0):
        d = ceiling_decision(free, 100 * GIB)
        assert d["level"] == "Refuse"
        assert d["would_refuse"] is True
        # WarnOnly default: reported, not refused.
        assert d["refused"] is False and d["refuse_new_builds"] is False
        assert d["throttle_divisor"] == 2


def test_ceiling_refuse_band_refuses_only_with_enforce():
    d = ceiling_decision(10 * GIB, 100 * GIB, enforce=True)
    assert d["would_refuse"] is True
    assert d["refused"] is True and d["refuse_new_builds"] is True
    # Enforcement does not refuse the warn band, only the refuse band.
    warn = ceiling_decision(15 * GIB, 100 * GIB, enforce=True)
    assert warn["level"] == "Warn" and warn["refused"] is False


# ---------------------------------------------------------------------------
# Eviction plan: LRU idle only, until under ceiling, running never planned
# ---------------------------------------------------------------------------

def _entry(path, size, last, **over):
    e = {"path": path, "target_bytes": size, "last_activity": last,
         "running_build": False, "state": "idle"}
    e.update(over)
    return e


def test_eviction_plan_empty_when_under_ceiling():
    entries = [_entry("/wt/a", 100, 1), _entry("/wt/b", 100, 2)]
    assert eviction_plan(entries, 200) == []
    assert eviction_plan(entries, 500) == []


def test_eviction_plan_lru_oldest_first_until_under_ceiling():
    entries = [_entry("/wt/new", 100, 300), _entry("/wt/old", 100, 100),
               _entry("/wt/mid", 100, 200)]
    plan = eviction_plan(entries, 150)
    # Total 300 -> evict oldest two (100+100) leaving 100 <= 150.
    assert [p["path"] for p in plan] == ["/wt/old", "/wt/mid"]
    assert [p["target_bytes"] for p in plan] == [100, 100]
    assert all(p["why"] for p in plan)


def test_eviction_plan_skips_running_and_non_idle():
    entries = [
        _entry("/wt/running", 500, 1, running_build=True),
        _entry("/wt/active", 500, 2, state="active", running_build=False),
        _entry("/wt/idle", 100, 3),
    ]
    plan = eviction_plan(entries, 100)
    # Running is never planned even though it is the coldest and largest;
    # the only idle entry is planned and the total may stay over ceiling.
    assert [p["path"] for p in plan] == ["/wt/idle"]


def test_eviction_plan_accepts_reaper_shaped_entries():
    entries = [
        {"path": "/wt/a", "size_bytes": 100, "last_activity_epoch": 5, "live_cwd": True},
        {"path": "/wt/b", "size_bytes": 100, "last_use_epoch_secs": 9},
    ]
    plan = eviction_plan(entries, 50)
    assert [p["path"] for p in plan] == ["/wt/b"]


# ---------------------------------------------------------------------------
# Execution: only target/ removed, running builds skipped, source untouched
# ---------------------------------------------------------------------------

def test_execute_removes_only_target_and_frees_bytes(tmp_path):
    wt = _wt(tmp_path, "a", 128)
    results = execute_eviction([{"path": str(wt), "target_bytes": 128, "why": "lru"}])
    assert results == [{"path": str(wt), "freed_bytes": 128,
                        "status": "removed", "removed": True}]
    assert not (wt / "target").exists()
    assert (wt / "src.rs").read_bytes() == b"s" * 7


def test_execute_skips_injected_running_check(tmp_path):
    wt = _wt(tmp_path, "a", 64)
    results = execute_eviction([{"path": str(wt), "target_bytes": 64, "why": "lru"}],
                                 running_check=lambda path: True)
    assert results[0]["status"] == "skipped-running"
    assert results[0]["freed_bytes"] == 0 and results[0]["removed"] is False
    assert (wt / "target").exists() and (wt / "src.rs").exists()


def test_execute_skips_build_holding_target_flock(tmp_path):
    wt = _wt(tmp_path, "a", 64)
    lock_file = wt / "target" / ".package-cache"
    lock_file.write_bytes(b"")
    fd = lock_file.open("r+b")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = execute_eviction([{"path": str(wt), "target_bytes": 64, "why": "lru"}])
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()
    assert results[0]["status"] == "skipped-running"
    assert (wt / "target" / "debug" / "out.bin").exists()
    assert (wt / "src.rs").exists()


def test_execute_never_deletes_non_target_paths(tmp_path):
    wt = _wt(tmp_path, "a", 32)
    # A plan item pointing at the worktree's parent must not delete it:
    # only <path>/target of the listed path is ever removed.
    results = execute_eviction([{"path": str(tmp_path), "target_bytes": 1, "why": "x"}])
    assert results[0]["status"] == "removed"  # removes only tmp_path/target (absent)
    assert wt.exists() and (wt / "target").exists() and (wt / "src.rs").exists()


# ---------------------------------------------------------------------------
# Script surface: dry-run canned, --evict approval, TS twin
# ---------------------------------------------------------------------------

def test_script_dry_run_json_is_canned(tmp_path):
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    r = run_script("swarm_build.py", "--dry-run", "--json", "--root", str(tmp_path), env=env)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["agent"] == "A11" and doc["script"] == "swarm_build"
    assert doc["report"]["total_accounted"] == 7168
    assert doc["report"]["shared_cache_bytes"] == 2048
    assert doc["report"]["ceiling_decision"]["level"] == "Normal"


def test_script_evict_removes_only_advisory_target_dirs(tmp_path):
    wt = _wt(tmp_path, "a", 2048)
    shared = tmp_path / "cargo"
    shared.mkdir()
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    r = run_script("swarm_build.py", "--json", "--root", str(tmp_path),
                   "--worktree", str(wt), "--shared-cache", str(shared),
                   "--ceiling-gib", "0.000001", "--evict", env=env)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["evictions"][0]["status"] == "removed"
    assert doc["evictions"][0]["freed_bytes"] == 2048
    assert not (wt / "target").exists()
    assert (wt / "src.rs").read_bytes() == b"s" * 7


def test_script_default_is_report_only(tmp_path):
    wt = _wt(tmp_path, "a", 2048)
    shared = tmp_path / "cargo"
    shared.mkdir()
    env = {"SWARM_DIR": str(tmp_path / ".swarm")}
    r = run_script("swarm_build.py", "--json", "--root", str(tmp_path),
                   "--worktree", str(wt), "--shared-cache", str(shared),
                   "--ceiling-gib", "0.000001", env=env)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["eviction_plan"] and "evictions" not in doc
    assert (wt / "target").exists()


def test_ts_twin_is_a_thin_passthrough():
    src = (ROOT / "scripts" / "ts" / "swarm_build.ts").read_text()
    assert 'passthrough("swarm_build")' in src and "passthrough.ts" in src
