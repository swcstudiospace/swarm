"""E16 (SPE-47424): Swarm -> Core tool invocation client.

Verify-first context: Core's stable surfaces already exist on
gsd-pstack origin/main (verdict_gate.py check CLI, workbook_verifier.py
discover CLI, registry tools.json). These tests pin the client contract
against that surface shape: allowlist-only invocation, fail-closed when
Core is absent/off-contract, and a Core fail verdict returned as data —
never raised, never upgraded to a pass.
"""
import subprocess
import sys
from pathlib import Path

import pytest

from swarm.core_client import CORE_TOOLS, CoreClient, CoreRefused
from swarm.errors import ErrorCode


def _fake_core(tmp_path: Path) -> Path:
    root = tmp_path / "core"
    for rel, _leading in CORE_TOOLS.values():
        script = root / rel
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stub; runner is injected\n", encoding="utf-8")
    return root


def _client(tmp_path, runner, **kw):
    return CoreClient(_fake_core(tmp_path), runner=runner, **kw)


def _record(tmp_path: Path) -> Path:
    rec = tmp_path / "run.json"
    rec.write_text('{"run_id": "r1", "verdicts": []}', encoding="utf-8")
    return rec


def test_verdict_pass_is_parsed_from_gate_line(tmp_path):
    seen = {}

    def runner(argv, timeout_s):
        seen["argv"] = list(argv)
        return 0, "PASS: demo-entry is completable under the verdict gate\n", ""

    verdict = _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "demo-entry")
    assert verdict.passed and verdict.status == "pass"
    assert verdict.entry_name == "demo-entry"
    assert "completable" in verdict.reason
    assert verdict.exit_code == 0
    # invoked as: python <core>/omp-plugin/scripts/verdict_gate.py check <record> <entry>
    argv = seen["argv"]
    assert argv[0] == sys.executable
    assert argv[1].endswith("omp-plugin/scripts/verdict_gate.py")
    assert argv[2] == "check"
    assert argv[3].endswith("run.json") and argv[4] == "demo-entry"


def test_verdict_fail_is_returned_not_raised(tmp_path):
    def runner(argv, timeout_s):
        return 1, "FAIL: fail verdict: workbook 'wb' verdict status is 'fail', not 'pass'\n", ""

    verdict = _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "demo-entry")
    assert not verdict.passed and verdict.status == "fail"
    assert verdict.reason.startswith("fail verdict:")
    assert verdict.exit_code == 1


def test_registry_flag_is_passed_through(tmp_path):
    def runner(argv, timeout_s):
        assert "--registry" in argv and argv[-1].endswith("tools.json")
        return 0, "PASS: ok\n", ""

    reg = tmp_path / "tools.json"
    reg.write_text("{}", encoding="utf-8")
    _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "e", registry=reg)


def test_unknown_tool_refused_as_input(tmp_path):
    client = _client(tmp_path, lambda a, t: (0, "", ""))
    with pytest.raises(CoreRefused) as ei:
        client.invoke("rm-everything")
    assert ei.value.reason == "unknown-tool"
    assert ei.value.code == ErrorCode.E_INPUT


def test_missing_core_root_refused_as_dep(tmp_path):
    client = CoreClient(tmp_path / "no-such-core", runner=lambda a, t: (0, "", ""))
    with pytest.raises(CoreRefused) as ei:
        client.invoke("workbook-verdict", "x", "y")
    assert ei.value.reason == "core-absent"
    assert ei.value.code == ErrorCode.E_DEP


def test_unlocated_core_root_refused_as_dep(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_CORE_ROOT", raising=False)
    client = CoreClient(runner=lambda a, t: (0, "", ""))
    with pytest.raises(CoreRefused) as ei:
        client.invoke("workbook-verdict", "x", "y")
    assert ei.value.reason == "core-absent"


def test_env_var_locates_core_root(tmp_path, monkeypatch):
    root = _fake_core(tmp_path)
    monkeypatch.setenv("SWARM_CORE_ROOT", str(root))
    client = CoreClient(runner=lambda a, t: (0, "PASS: ok\n", ""))
    assert client.core_root == root
    assert client.workbook_verdict(_record(tmp_path), "e").passed


def test_timeout_is_dep_refusal_never_a_verdict(tmp_path):
    def runner(argv, timeout_s):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout_s)

    with pytest.raises(CoreRefused) as ei:
        _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "e")
    assert ei.value.reason == "core-timeout"
    assert ei.value.code == ErrorCode.E_DEP


def test_off_contract_exit_code_refused(tmp_path):
    def runner(argv, timeout_s):
        return 7, "PASS: lies\n", ""

    with pytest.raises(CoreRefused) as ei:
        _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "e")
    assert ei.value.reason == "core-contract"
    assert ei.value.code == ErrorCode.E_CONTRACT


def test_pass_line_with_exit_1_is_off_contract(tmp_path):
    def runner(argv, timeout_s):
        return 1, "PASS: inconsistent\n", ""

    with pytest.raises(CoreRefused) as ei:
        _client(tmp_path, runner).workbook_verdict(_record(tmp_path), "e")
    assert ei.value.reason == "core-contract"


def test_missing_record_is_input_refusal(tmp_path):
    client = _client(tmp_path, lambda a, t: (0, "PASS: ok\n", ""))
    with pytest.raises(CoreRefused) as ei:
        client.workbook_verdict(tmp_path / "absent.json", "e")
    assert ei.value.reason == "record-absent"
    assert ei.value.code == ErrorCode.E_INPUT


def test_discover_parses_ok_and_missing_lines(tmp_path):
    def runner(argv, timeout_s):
        assert argv[2] == "discover"
        return 1, "OK: wb-a.md -> /core/wb-a.md\nMISSING: wb-b.md (nope)\n", \
            "FAIL: entry 'e' has unresolved workbook paths (see above)\n"

    disc = _client(tmp_path, runner).discover_workbooks("e")
    assert not disc.ok
    assert disc.workbooks[0] == {"workbook_id": "wb-a.md", "resolved_path": "/core/wb-a.md", "resolved": True}
    assert disc.workbooks[1]["workbook_id"] == "wb-b.md"
    assert disc.workbooks[1]["resolved"] is False
    assert "unresolved" in disc.reason


def test_discover_all_resolved_ok(tmp_path):
    def runner(argv, timeout_s):
        return 0, "OK: wb-a.md -> /core/wb-a.md\n", ""

    disc = _client(tmp_path, runner).discover_workbooks("e")
    assert disc.ok and len(disc.workbooks) == 1


# -- end-to-end through a real subprocess against a contract-shaped fake Core --

_STUB_VERDICT_GATE = '''
import json, sys
rec = json.load(open(sys.argv[2]))
if any(v.get("status") == "pass" for v in rec.get("verdicts", [])):
    print("PASS: %s is completable under the verdict gate" % sys.argv[3]); sys.exit(0)
print("FAIL: no verdict recorded: run cannot complete without a verdict"); sys.exit(1)
'''


def test_subprocess_end_to_end_both_ways(tmp_path):
    root = tmp_path / "core"
    script = root / "omp-plugin" / "scripts" / "verdict_gate.py"
    script.parent.mkdir(parents=True)
    script.write_text(_STUB_VERDICT_GATE, encoding="utf-8")
    (root / "omp-plugin" / "scripts" / "workbook_verifier.py").write_text("# stub\n", encoding="utf-8")

    client = CoreClient(root)  # real subprocess runner
    good = tmp_path / "good.json"
    good.write_text('{"verdicts": [{"status": "pass"}]}', encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text('{"verdicts": []}', encoding="utf-8")
    assert client.workbook_verdict(good, "e").passed
    fail = client.workbook_verdict(bad, "e")
    assert not fail.passed and fail.reason.startswith("no verdict recorded")
