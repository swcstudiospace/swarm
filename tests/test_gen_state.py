"""scripts/gen_state.py: STATE projection matches this repo's merged-PR record; --check drift."""
import importlib.util
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace


from conftest import ROOT
from swarm.script_base import Ctx

SCRIPTS = ROOT / "scripts"


def _load():
    spec = importlib.util.spec_from_file_location("gen_state_under_test", SCRIPTS / "gen_state.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen_state = _load()


def _ctx(root):
    return Ctx("A05", "gen_state", None, None, False, Path(root))


def _args(out, check=False):
    return SimpleNamespace(out=str(out), check=check, json=True)


def _independent_merge_tokens(root):
    proc = subprocess.run(
        ["git", "log", "--merges", "--format=%s"],
        cwd=root, capture_output=True, text=True, timeout=120, check=True,
    )
    tokens = set()
    for line in proc.stdout.splitlines():
        if not line.startswith("Merge pull request"):
            continue
        for m in re.finditer(r"\b(?:wave|w)[- ]?(\d+)", line, re.IGNORECASE):
            tokens.add(f"W{m.group(1)}")
        for m in re.finditer(r"\bphase[- ]?(\d+)", line, re.IGNORECASE):
            tokens.add(f"Phase {m.group(1)}")
    return tokens


def test_projection_matches_this_repos_merged_pr_record():
    proj = gen_state.render_state(ROOT)
    states = proj["states"]
    merged = _independent_merge_tokens(ROOT)
    for item, state in states.items():
        assert state == ("merged" if item in merged else "open"), item


def test_phases_1_to_10_all_merged_in_this_repo():
    states = gen_state.render_state(ROOT)["states"]
    for n in range(1, 11):
        assert states[f"Phase {n}"] == "merged", n


def test_render_includes_scorecard_stub():
    text = gen_state.render_state(ROOT)["text"]
    assert "wave.predicted" in text
    assert "recall.compare" in text
    assert "stall_verdict" in text


def test_write_then_check_passes_and_tamper_fails(tmp_path):
    out = tmp_path / "STATE.md"
    result = gen_state.run(_args(out), _ctx(ROOT))
    assert result["written"] is True and result["status"] != "fail"
    assert out.is_file()

    check_ok = gen_state.run(_args(out, check=True), _ctx(ROOT))
    assert check_ok["drift"] is False and check_ok["status"] != "fail"

    out.write_text(out.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    drift = gen_state.run(_args(out, check=True), _ctx(ROOT))
    assert drift["drift"] is True and drift["status"] == "fail"


def test_check_on_missing_file_is_drift(tmp_path):
    out = tmp_path / "MISSING.md"
    result = gen_state.run(_args(out, check=True), _ctx(ROOT))
    assert result["drift"] is True and result["status"] == "fail"
    assert not out.exists()


def test_dry_run_writes_nothing(tmp_path):
    out = tmp_path / "STATE.md"
    ctx = Ctx("A05", "gen_state", None, None, True, ROOT)
    result = gen_state.run(_args(out), ctx)
    assert result["written"] is False
    assert not out.exists()
    assert result["scorecard_stub"] == gen_state.SCORECARD_STUB
