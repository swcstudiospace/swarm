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


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_orch_scorecard_v2_twin_and_passthrough_unknown_stem_fail_closed(tmp_path):
    twin_run = subprocess.run(
        [BUN, str(ROOT / "scripts" / "ts" / "orch_scorecard_v2.ts"), "--dry-run", "--json"],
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
    r = subprocess.run([BUN, str(probe)], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_ts_twin_without_git_on_path(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "SWARM_DIR"} | {"PATH": "/nonexistent"}
    r = subprocess.run([BUN, str(ROOT / "scripts" / "ts" / "req_lint.ts"), "--dry-run", "--json", "--root", str(tmp_path)],
                       cwd=tmp_path, capture_output=True, text=True, env=env)
    assert "Executable not found" not in r.stderr, r.stderr[-800:]
    assert r.returncode in (0, 1), f"rc={r.returncode}\n{r.stderr[-800:]}\n{r.stdout[-400:]}"
    assert json.loads(r.stdout)["status"] in ("ok", "fail")


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_orch_scorecard_v2_wrapper_exit_bounds_behaviorally(tmp_path):
    # F-14: exercise the real wrapper (validExitCode at both process.exit
    # sites) with a stub passthrough, so removing the bounds check fails here
    # even if the bounds strings remain in dead code.
    ts_dir = tmp_path / "scripts" / "ts"
    ts_dir.mkdir(parents=True)
    (ts_dir / "orch_scorecard_v2.ts").write_text(
        (ROOT / "scripts" / "ts" / "orch_scorecard_v2.ts").read_text(encoding="utf-8"), encoding="utf-8")
    (ts_dir / "passthrough.ts").write_text(
        "export function passthrough(_stem: string): number {\n"
        "  const m = process.env.STUB_MODE;\n"
        "  if (m === 'ret5') return 5;\n"
        "  if (m === 'ret300') return 300;\n"
        "  if (m === 'retneg') return -1;\n"
        "  if (m === 'retfloat') return 1.5;\n"
        "  if (m === 'throw7') throw { exitCode: 7 };\n"
        "  if (m === 'throw0') throw { exit_code: 0 };\n"
        "  if (m === 'throw999') throw { exitCode: 999 };\n"
        "  if (m === 'throwplain') throw new Error('boom');\n"
        "  return 0;\n"
        "}\n", encoding="utf-8")
    cases = {"ret5": 5, "ret300": 2, "retneg": 2, "retfloat": 2,
             "throw7": 7, "throw0": 0, "throw999": 2, "throwplain": 2}
    for mode, expected in cases.items():
        r = subprocess.run([BUN, str(ts_dir / "orch_scorecard_v2.ts")], cwd=tmp_path,
                           capture_output=True, text=True,
                           env={**os.environ, "STUB_MODE": mode})
        assert r.returncode == expected, f"{mode}: rc={r.returncode} want {expected}\n{r.stderr[-400:]}"
