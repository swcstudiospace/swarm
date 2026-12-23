"""TypeScript twins exist and --dry-run --json matches the shared contract."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BUN = shutil.which("bun") or "/root/.local/share/reflex/bun/bin/bun"
HAS_BUN = Path(BUN).exists()


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_every_py_script_has_ts_twin():
    py = {p.stem for p in (ROOT / "scripts").glob("*.py") if not p.name.startswith("_")}
    ts = {p.stem for p in (ROOT / "scripts" / "ts").glob("*.ts")} - {"script_base", "passthrough"}
    assert py <= ts, f"missing ts twins: {sorted(py - ts)}"


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_ts_dry_run_json(tmp_path, monkeypatch):
    env = {**os.environ, "SWARM_DIR": str(tmp_path / ".swarm")}
    skip = {"build_agents", "swarm_run", "orch_status", "script_base", "passthrough"}
    for ts in sorted((ROOT / "scripts" / "ts").glob("*.ts")):
        if ts.stem in skip or ts.name.startswith("_"):
            continue
        r = subprocess.run([BUN, str(ts), "--dry-run", "--json"], cwd=ROOT, capture_output=True, text=True, env=env)
        if ts.stem == "orch_assign":
            data = json.loads(r.stdout)
            assert r.returncode == 2 and data["error"]["code"] == "E-POLICY"
            assert "assignment" not in data and "prompt" not in data
            continue
        assert r.returncode in (0, 1), f"{ts.name} rc={r.returncode}\n{r.stderr[-800:]}\n{r.stdout[-400:]}"
        data = json.loads(r.stdout)
        assert data["status"] in ("ok", "fail"), ts.name
        assert "agent" in data and "script" in data


def test_orch_scorecard_v2_twin_and_python_target_exist():
    py = ROOT / "scripts" / "orch_scorecard_v2.py"
    assert py.exists(), f"missing python passthrough target: {py}"
    twin = (ROOT / "scripts" / "ts" / "orch_scorecard_v2.ts").read_text(encoding="utf-8")
    assert 'passthrough("orch_scorecard_v2")' in twin


def test_orch_scorecard_v2_passthrough_fail_closed_static():
    # Static half of the fail-closed contract, run even without bun (the
    # bun behavioural test below is skipped there): the twin delegates to
    # passthrough with its own stem and exits 2 on throw, passthrough
    # resolves scripts/<stem>.py and returns 2 on spawn error / null
    # status, and an unknown stem's python target does not exist.
    twin = (ROOT / "scripts" / "ts" / "orch_scorecard_v2.ts").read_text(encoding="utf-8")
    assert 'passthrough("orch_scorecard_v2")' in twin
    assert "process.exit(2)" in twin
    passthrough_ts = (ROOT / "scripts" / "ts" / "passthrough.ts").read_text(encoding="utf-8")
    assert "`${stem}.py`" in passthrough_ts
    assert "return 2" in passthrough_ts
    assert "r.status ?? 2" in passthrough_ts
    assert not (ROOT / "scripts" / "no_such_stem_xyz.py").exists()


def test_orch_scorecard_v2_twin_and_passthrough_unknown_stem_fail_closed(tmp_path):
    # Behavioural half (F-77): run for real, never silently skipped.
    # Bun is preferred; node --experimental-strip-types and then a loud
    # failure (not a skip) cover runners without bun, so the runtime
    # fail-closed contract is always exercised or visibly absent.
    node = shutil.which("node")
    runtime = [BUN] if HAS_BUN else ([node, "--experimental-strip-types"] if node else None)
    if runtime is None:
        pytest.fail("no JS runtime (bun or node) to exercise the passthrough fail-closed contract")
    twin_run = subprocess.run(
        [*runtime, str(ROOT / "scripts" / "ts" / "orch_scorecard_v2.ts"), "--dry-run", "--json"],
        cwd=ROOT, capture_output=True, text=True, env={**os.environ, "SWARM_DIR": str(tmp_path / ".swarm")},
    )
    assert twin_run.returncode == 0, f"rc={twin_run.returncode}\n{twin_run.stderr[-800:]}\n{twin_run.stdout[-400:]}"
    assert json.loads(twin_run.stdout)["status"] == "ok"
    probe = tmp_path / "probe.ts"
    passthrough_uri = (ROOT / "scripts" / "ts" / "passthrough.ts").as_uri()
    probe.write_text(
        f'import {{ passthrough }} from "{passthrough_uri}";\n'
        'process.exit(passthrough("no_such_stem_xyz"));\n',
        encoding="utf-8",
    )
    r = subprocess.run([*runtime, str(probe)], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_ts_twin_without_git_on_path(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "SWARM_DIR"} | {"PATH": "/nonexistent"}
    r = subprocess.run([BUN, str(ROOT / "scripts" / "ts" / "req_lint.ts"), "--dry-run", "--json", "--root", str(tmp_path)],
                       cwd=tmp_path, capture_output=True, text=True, env=env)
    assert "Executable not found" not in r.stderr, r.stderr[-800:]
    assert r.returncode in (0, 1), f"rc={r.returncode}\n{r.stderr[-800:]}\n{r.stdout[-400:]}"
    assert json.loads(r.stdout)["status"] in ("ok", "fail")
