"""Focused regression tests for PR #272 review findings."""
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

    path.write_text("12345", encoding="utf-8")  # passes fstat; the stub then grows past the limit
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


def test_dotnet_linger_ticks_only_while_group_alive_and_before_deadline(monkeypatch):
    import time as time_mod
    dotnet = _load("_dotnet_quality")
    ticks = []
    monkeypatch.setattr(dotnet, "_group_alive", lambda pgid: False)
    dotnet._linger(123, time_mod.monotonic() + 10, lambda: ticks.append(1))
    assert ticks == []  # dead group: no tick, no nap
    states = iter([True, True, False])
    monkeypatch.setattr(dotnet, "_group_alive", lambda pgid: next(states))
    monkeypatch.setattr(dotnet.time, "sleep", lambda s: None)
    dotnet._linger(123, time_mod.monotonic() + 10, lambda: ticks.append(1))
    assert ticks == [1, 1]  # ticked once per alive iteration, then stopped when group died
