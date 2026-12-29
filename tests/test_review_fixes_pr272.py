"""Focused regression tests for PR #272 review findings F-1/F-2/F-3."""
import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_skipped_yaml_file_is_still_checked(tmp_path, monkeypatch):
    afc = _load("audit_findings_check")
    monkeypatch.setattr(afc, "_yaml_module", lambda: None)
    path = tmp_path / "findings.yaml"
    path.write_text("findings: []\n", encoding="utf-8")
    out, reasons, skipped = [], [], []
    tally = afc._check_file(tmp_path, path, out, reasons, skipped, {"by_category": {}, "by_severity": {}, "by_status": {}})
    assert tally.checked == 1 and tally.analysed == 0
    assert skipped and "tool-missing" in skipped[0]


def test_read_never_requests_or_buffers_past_limit(tmp_path, monkeypatch):
    inst = _load("_install_omp")
    path = tmp_path / "config.yml"
    path.write_text("12345", encoding="utf-8")
    assert inst._read(path, limit=5) == "12345"
    path.write_text("123456", encoding="utf-8")
    assert inst._read(path, limit=5) is None
    requested, real_read = [], os.read

    def greedy(fd, n):
        requested.append(n)
        return b"x" * 100 if len(requested) == 1 else b""

    monkeypatch.setattr(os, "read", greedy)
    assert inst._read(path, limit=5) is None
    assert requested == [6]  # explicit bound: at most limit+1 requested/buffered despite growth past fstat


def test_tool_path_shared_match_precedes_missing_agents():
    intake = _load("_registry_intake")
    text = json.dumps({"shared_tools": [{"name": "t"}]})  # no "agents" key
    assert intake._tool_path(text, "t") == ["shared_tools", 0]
    owned = json.dumps({"shared_tools": [], "agents": [{"registered_tools": [{"name": "u"}]}]})
    assert intake._tool_path(owned, "u") == ["agents", 0, "registered_tools", 0]
    import pytest
    with pytest.raises(KeyError, match="missing"):
        intake._tool_path(owned, "missing")
