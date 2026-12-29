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


def test_fswalk_lets_keep_dir_decide_and_only_follows_when_asked(tmp_path):
    from swarm.fswalk import walk_files
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "top.txt").write_text("t", encoding="utf-8")
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    seen = []

    def keep_all(folder, name):
        seen.append(name)
        return True

    # follow_symlinks defaults off (pre-refactor os.walk behaviour): link not descended,
    # but keep_dir was still consulted for it (callers record the skip there).
    names = [name for _, name in walk_files(tmp_path, lambda e: None, keep_all)]
    assert names == ["top.txt", "a.txt"] and "link" in seen and "real" in seen
    # A caller that wants symlinked dirs descended opts in explicitly.
    followed = [name for _, name in walk_files(tmp_path, lambda e: None, keep_all, follow_symlinks=True)]
    assert followed.count("a.txt") == 2
    # A caller whose keep_dir rejects a dir prunes it either way.
    pruned = [name for _, name in walk_files(tmp_path, lambda e: None, lambda f, n: n != "real", follow_symlinks=True)]
    assert pruned == ["top.txt", "a.txt"]


def test_shard_modifyitems_buffers_before_mutating_and_reports_dropped_once():
    shard = _load("_ci_pytest_shard")

    class Item:
        def __init__(self, nodeid):
            self.nodeid = nodeid

    class Hook:
        def __init__(self):
            self.calls = []

        def pytest_deselected(self, items):
            self.calls.append(list(items))

    class Config:
        def __init__(self, spec):
            self.spec, self.hook = spec, Hook()

        def getoption(self, name):
            return self.spec

    items = [Item(f"test_x.py::t{i}") for i in range(6)] + [Item(f"test_y.py::t{i}") for i in range(6)]
    original_id = id(items)
    config = Config("1/1")
    shard.pytest_collection_modifyitems(config, items)
    assert id(items) == original_id and len(items) == 12 and config.hook.calls == []  # nothing dropped: no empty hook call
    config = Config("1/2")
    shard.pytest_collection_modifyitems(config, items)
    dropped = config.hook.calls[0]
    assert sorted([i.nodeid for i in items] + [i.nodeid for i in dropped]) == sorted(i.nodeid for i in [Item(f"test_x.py::t{i}") for i in range(6)] + [Item(f"test_y.py::t{i}") for i in range(6)] if False else [f"test_x.py::t{i}" for i in range(6)] + [f"test_y.py::t{i}" for i in range(6)])
    assert {i.nodeid.partition("::")[0] for i in items} == {"test_x.py"} or {i.nodeid.partition("::")[0] for i in items} == {"test_y.py"}
    assert {i.nodeid.partition("::")[0] for i in dropped} == ({"test_x.py", "test_y.py"} - {i.nodeid.partition("::")[0] for i in items})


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
