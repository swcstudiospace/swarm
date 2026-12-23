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


def test_orch_scorecard_v2_source_fixed_e_dep_static():
    # Runs without bun: the dynamic-import-inside-try + fixed E-DEP shape is
    # what keeps missing/broken passthrough from leaking the runtime error.
    src = (ROOT / "scripts/ts/orch_scorecard_v2.ts").read_text()
    try_at = src.index("try {")
    import_at = src.index('await import("./passthrough.ts")')
    catch_at = src.index("} catch {")
    assert try_at < import_at < catch_at
    assert "fail();" in src[catch_at:]
    assert '"E-DEP"' in src and '"passthrough failed"' in src
    code = "\n".join(
        line for line in src.splitlines() if not line.lstrip().startswith("//")
    )
    assert "String(err" not in code and "String(error" not in code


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


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_orch_scorecard_v2_broken_passthrough_is_fixed_e_dep(tmp_path):
    src = (ROOT / "scripts/ts/orch_scorecard_v2.ts").read_text()
    for label, module in (
        ("broken", 'throw new Error("secret-boom");\nexport function passthrough(): never { throw new Error("secret-boom"); }\n'),
        ("missing", None),
    ):
        case = tmp_path / label
        case.mkdir()
        (case / "orch_scorecard_v2.ts").write_text(src)
        if module is not None:
            (case / "passthrough.ts").write_text(module)
        r = subprocess.run([BUN, str(case / "orch_scorecard_v2.ts")], cwd=case, capture_output=True, text=True)
        assert r.returncode == 2, label
        assert r.stdout == "", label
        assert "secret-boom" not in r.stderr, label
        assert json.loads(r.stderr) == {
            "status": "error",
            "error": {"code": "E-DEP", "message": "passthrough failed"},
        }, label


@pytest.mark.skipif(not HAS_BUN, reason="bun not installed")
def test_ts_twin_without_git_on_path(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "SWARM_DIR"} | {"PATH": "/nonexistent"}
    r = subprocess.run([BUN, str(ROOT / "scripts" / "ts" / "req_lint.ts"), "--dry-run", "--json", "--root", str(tmp_path)],
                       cwd=tmp_path, capture_output=True, text=True, env=env)
    assert "Executable not found" not in r.stderr, r.stderr[-800:]
    assert r.returncode in (0, 1), f"rc={r.returncode}\n{r.stderr[-800:]}\n{r.stdout[-400:]}"
    assert json.loads(r.stdout)["status"] in ("ok", "fail")
