"""T-06-19: the kickoff's planner and runner must not inherit the caller's task or correlation id.

The fake planner and runner record the environment they receive. Before the fix both children saw the caller's
SWARM_TASK_ID and SWARM_CORRELATION_ID. The planner's correlation id is what the hook hands to the runner, so an
inherited id would bind the whole kickoff to the caller's run.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "hooks" / "autonomous_run.py"

# Each fake script writes its own environment and argv to PROBE_DIR/<script>.json, then prints its reply.
_PROBE = (
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "seen = {k: os.environ.get(k) for k in ('SWARM_TASK_ID', 'SWARM_CORRELATION_ID', 'SWARM_CHILD', 'SWARM_LANE_MARK')}\n"
    "seen['argv'] = sys.argv[1:]\n"
    "Path(os.environ['PROBE_DIR'], os.path.basename(__file__) + '.json').write_text(json.dumps(seen))\n"
)


def _fake_root(tmp_path):
    root = tmp_path / "swarm-root"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "orch_plan.py").write_text(
        _PROBE + "print(json.dumps({'status': 'ok', 'correlation_id': 'corr-fresh'}))\n")
    (root / "scripts" / "swarm_run.py").write_text(_PROBE + "print(json.dumps({'complete': True}))\n")
    return root


def test_kickoff_children_do_not_inherit_task_or_correlation_ids(tmp_path):
    probe = tmp_path / "probe"
    probe.mkdir()
    root = _fake_root(tmp_path)
    env = {
        **os.environ,
        "SWARM_DIR": str(tmp_path / ".swarm"),
        "PROBE_DIR": str(probe),
        "SWARM_TASK_ID": "T-caller",
        "SWARM_CORRELATION_ID": "corr-caller",
        "SWARM_LANE_MARK": "kept",
    }
    r = subprocess.run(
        [sys.executable, str(RUNNER), "--cwd", str(tmp_path), "--brief", "implement a billing feature",
         "--swarm-root", str(root)],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert r.returncode == 0, r.stderr + r.stdout

    plan = json.loads((probe / "orch_plan.py.json").read_text())
    run = json.loads((probe / "swarm_run.py.json").read_text())
    for child, seen in (("orch_plan.py", plan), ("swarm_run.py", run)):
        assert seen["SWARM_TASK_ID"] is None, (child, seen)
        assert seen["SWARM_CORRELATION_ID"] is None, (child, seen)
        assert seen["SWARM_CHILD"] == "1", (child, seen)
        # Only the two run ids are stripped; the caller's other variables still reach the children.
        assert seen["SWARM_LANE_MARK"] == "kept", (child, seen)
    assert run["argv"][run["argv"].index("--correlation-id") + 1] == "corr-fresh", run["argv"]

    log = json.loads((tmp_path / ".swarm" / "autonomous.log").read_text())
    assert log["plan_rc"] == 0 and log["run_rc"] == 0, log
