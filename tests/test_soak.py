"""Phase 9 soak: scripts/swarm_soak.py repeats the Phase 8 self-hosting flow in fresh stores and
is green only when every iteration is all-DONE with its lease/worktree/verdict invariants holding."""
import json

from conftest import run_script

_INVARIANT_KEYS = ("leases", "worktrees", "verdicts")


def test_soak_dry_run_one_iteration_invariant_fields_present():
    r = run_script("swarm_soak.py", "--iterations", "1", "--dry-run", "--json")
    assert r.returncode == 0, r.stdout[-1000:] + r.stderr[-1000:]
    data = json.loads(r.stdout)
    assert data["status"] == "ok" and data["dry_run"] is True
    assert data["iterations_requested"] == 1 and len(data["iterations"]) == 1
    (entry,) = data["iterations"]
    assert "correlation_id" in entry and "tasks_done" in entry
    for key in _INVARIANT_KEYS:
        assert key in entry["invariants"], entry["invariants"]
        assert entry["invariants"][key]["ok"] is True
    assert entry["invariants"]["leases"]["leaked"] == []
    assert entry["invariants"]["worktrees"]["open"] == []
    assert entry["invariants"]["verdicts"]["recorded_rows"] == entry["invariants"]["verdicts"]["expected_rows"]


def test_soak_one_iteration_all_done_and_invariants_hold():
    r = run_script("swarm_soak.py", "--iterations", "1", "--json")
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    data = json.loads(r.stdout)
    assert data["status"] == "ok" and data["stopped_reason"] == ""
    (entry,) = data["iterations"]
    assert entry["correlation_id"] and entry["all_done"] is True and entry["ok"] is True
    assert entry["tasks_total"] > 0 and entry["tasks_done"] == entry["tasks_total"]

    leases = entry["invariants"]["leases"]
    assert leases["ok"] is True and leases["leaked"] == [] and leases["checked_tasks"] == entry["tasks_total"]

    worktrees = entry["invariants"]["worktrees"]
    assert worktrees["ok"] is True and worktrees["open"] == [] and worktrees["open_count"] == 0

    verdicts = entry["invariants"]["verdicts"]
    assert verdicts["ok"] is True
    assert verdicts["recorded_rows"] == verdicts["expected_rows"] > 0
    assert verdicts["gate_tasks_in_review"], "feature pattern must reach gate tasks"
    assert verdicts["issuers"] == verdicts["gate_tasks_in_review"]

def test_soak_seconds_cap_stops_before_requested_iterations():
    r = run_script("swarm_soak.py", "--iterations", "3", "--seconds", "1", "--json")
    assert r.returncode == 1, r.stdout[-2000:] + r.stderr[-2000:]
    data = json.loads(r.stdout)
    assert data["status"] == "fail" and data["stopped_reason"] == "seconds_cap"
    assert data["iterations_requested"] == 3
    assert 1 <= data["iterations_completed"] < 3
    assert data["iterations_completed"] == len(data["iterations"])
