"""L17 quality rows: the release freeze record is read and written defensively (P4-21). Each test fails on the code
before its fix.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

import pytest

from swarm import atomic_file
from swarm.script_base import Ctx

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_l17_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("body", [b"[]", b"7", b'"frozen"', b"\xff\xfe{"], ids=["list", "number", "string", "not-utf8"])
def test_non_object_freeze_file_is_an_unreadable_freeze(body, tmp_path, monkeypatch):
    # P4-21: a freeze file that is not a JSON object reads as the unreadable freeze, never as a crash or a raw value
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    rel = _load("rel_plan")
    rel.freeze_file(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    rel.freeze_file(tmp_path).write_bytes(body)
    assert rel.read_freeze(tmp_path) == {"reason": "unreadable freeze file", "frozen_at": None, "by": "unknown"}


def test_freeze_write_goes_through_the_atomic_helper(tmp_path, monkeypatch):
    # P4-21: a freeze is written via a temp file and os.replace, so a failed rename leaves the previous freeze intact
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    rel = _load("rel_plan")
    freeze = rel.freeze_file(tmp_path)
    freeze.parent.mkdir(parents=True, exist_ok=True)
    freeze.write_text(json.dumps({"reason": "INC-1", "frozen_at": None}))

    def refuse(src, dst):
        raise OSError("rename refused")

    monkeypatch.setattr(atomic_file.os, "replace", refuse)
    args = argparse.Namespace(freeze="INC-2", unfreeze=False, task_ids=None, release_id=None)
    ctx = Ctx("A12@test", "rel_plan", None, None, False, tmp_path)
    with pytest.raises(OSError):
        rel.run(args, ctx)
    assert json.loads(freeze.read_text())["reason"] == "INC-1"
