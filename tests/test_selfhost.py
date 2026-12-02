"""Phase 8 self-hosting acceptance: scripts/swarm_selfhost.py drives a real meta-task (plan ->
swarm_run --dry-run -> orch_status) through a fresh SWARM_DIR and is green only when every task is DONE."""
import json

from conftest import run_script


def test_selfhost_default_brief_all_done(tmp_path):
    swarm_dir = tmp_path / "selfhost-swarm"
    out = tmp_path / "evidence.json"
    r = run_script("swarm_selfhost.py", "--swarm-dir", str(swarm_dir), "--out", str(out), "--json")
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]

    evidence = json.loads(out.read_text(encoding="utf-8"))
    assert evidence["correlation_id"]
    assert evidence["tasks"], "harness must report the planned tasks"
    assert all(t["state"] == "DONE" for t in evidence["tasks"]), evidence["tasks"]
    assert evidence["correlation_id"] in evidence["correlation_ids_seen"]
    assert evidence["blocked_reasons"] == []

    printed = json.loads(r.stdout)
    assert printed["status"] == "ok"
    assert printed["correlation_id"] == evidence["correlation_id"]


def test_selfhost_dry_run_is_canned_and_creates_nothing(tmp_path):
    swarm_dir = tmp_path / "unused-swarm"
    r = run_script("swarm_selfhost.py", "--dry-run", "--swarm-dir", str(swarm_dir), "--json")
    assert r.returncode == 0, r.stdout[-1000:] + r.stderr[-1000:]
    data = json.loads(r.stdout)
    assert data["status"] == "ok" and data["dry_run"] is True
    assert data["tasks"] == [] and data["blocked_reasons"] == []
    assert not swarm_dir.exists()
