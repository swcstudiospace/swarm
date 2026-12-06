"""orch_status --verify (X6 ledger audit spine, verify mode only).

Verify mode prints the proof verdict — chain state, gaps, gate verdicts and
transitions AS RECORDED in the source, with a source label (`local-only` vs
`ledger`). It is read-only: no state writes, never disturbs dispatch.
Fail-open: an unreachable ledger reports `unverifiable` (never `intact`).

`swarm.ledger_proof` has not landed (the X6 card dependency), so these tests
code against the PLAN API (`collect(corr, root, source)` / `verify(events)`)
with stub modules: absent by default, raising for ledger-down, answering for
ledger-up.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

import swarm
from swarm.taskstore import TaskStore

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "orch_status.py"
CORR = "X6verify-corr-1"


@pytest.fixture(autouse=True)
def _hermetic_substrate(monkeypatch) -> None:
    """Hermetic verify: no live substrate, no real ledger surface."""
    for var in ("SUBSTRATE_URL", "SUBSTR2", "SUBSTRATE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    for var in list(os.environ):
        if var.startswith("SUBSTRATE_"):
            monkeypatch.delenv(var, raising=False)
    # Hide the real swarm.ledger_proof surface by default (absent -> local-only);
    # ledger tests override with a stub via setattr below.
    monkeypatch.setattr(swarm, "ledger_proof", types.SimpleNamespace(), raising=False)


def _load():
    name = "orch_status_under_verify_test"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _seed(corr: str, root: Path, n_events: int = 3, with_task: bool = True) -> None:
    from swarm.runlog import emit

    for i in range(n_events):
        emit(f"probe.event-{i}", {"n": i}, source="verify-test", correlation_id=corr, task_id="T-vrfy-1", root=root, tee=False)
    if with_task:
        store = TaskStore(root=root)
        try:
            store.create(task_id="T-vrfy-1", correlation_id=corr, capability="code.backend")
            for state in ("VALIDATED", "PLANNED", "CLAIMED"):
                store.transition("T-vrfy-1", state, actor="A01", reason="verify-test")
        finally:
            store.conn.close()


def _ctx(mod, root: Path, corr: str | None = None):
    return mod.Ctx(agent_id="A01", script="orch_status", task_id=None, correlation_id=corr, dry_run=False, root=root)


def test_verify_local_only_proof_carries_verdict_and_source(tmp_path: Path) -> None:
    mod = _load()
    _seed(CORR, tmp_path)
    out = mod._verify(CORR, _ctx(mod, tmp_path))
    assert out["status"] == "ok"
    assert out["correlation_id"] == CORR
    # the acceptance shape: verdict + source label at the top level
    assert out["source"] == "local-only"
    assert out["verdict"] == "local-only"
    assert out["verdict"] != "intact"
    assert "local-only" in out["chain_state"]
    # gate verdicts / transitions AS RECORDED in the source
    # 3 probe emits plus 3 transition emits (one loop_contract.emit_transition per
    # store.transition under the same correlation id)
    assert out["events"] >= 3
    assert {"probe.event-0", "probe.event-1", "probe.event-2"} <= set(out["event_types"])
    assert out["gate_verdicts"]["T-vrfy-1"] == {}
    kinds = [(h.get("from_state"), h.get("to_state")) for h in out["transitions"]["T-vrfy-1"]]
    assert ("VALIDATED", "PLANNED") in kinds and ("PLANNED", "CLAIMED") in kinds
    assert out["ledger"]["status"] == "absent"
    assert "proof verdict" in out["summary"] and "local-only" in out["summary"]


def test_verify_empty_source_is_unverifiable(tmp_path: Path) -> None:
    mod = _load()
    out = mod._verify("X6verify-empty", _ctx(mod, tmp_path))
    assert out["status"] == "ok"
    assert out["source"] == "local-only"
    assert out["verdict"] == "unverifiable"
    assert out["verdict"] != "intact"
    assert out["events"] == 0


def test_verify_ledger_down_is_unverifiable_never_intact(tmp_path: Path, monkeypatch) -> None:
    mod = _load()
    _seed(CORR, tmp_path)
    stub = types.ModuleType("swarm.ledger_proof")

    def _collect(corr, root, source):
        raise RuntimeError("substrate unreachable")

    stub.collect = _collect
    stub.verify = lambda events: {"verdict": "intact"}
    monkeypatch.setattr(swarm, "ledger_proof", stub, raising=False)
    out = mod._verify(CORR, _ctx(mod, tmp_path))
    assert out["verdict"] == "unverifiable"
    assert out["verdict"] != "intact"
    assert out["source"] == "local-only"
    assert out["ledger"]["status"] == "unreachable"
    # the X1 mark travels with the fail-open verdict
    assert out["ledger"].get("x1_ledger") == "unreachable"
    assert "capabilities" in out
    # the local inventory is still reported as recorded: 3 probe emits plus 3
    # transition emits (one loop_contract.emit_transition per store.transition
    # under the same correlation id)
    assert out["events"] >= 3
    assert {"probe.event-0", "probe.event-1", "probe.event-2"} <= set(out["event_types"])


def test_verify_ledger_up_names_ledger_source(tmp_path: Path, monkeypatch) -> None:
    mod = _load()
    _seed(CORR, tmp_path)
    stub = types.ModuleType("swarm.ledger_proof")
    stub.collect = lambda corr, root, source: [{"seq": 1}, {"seq": 2}]
    stub.verify = lambda events: {"verdict": "intact", "chain_state": "intact", "gaps": []}
    monkeypatch.setattr(swarm, "ledger_proof", stub, raising=False)
    out = mod._verify(CORR, _ctx(mod, tmp_path))
    assert out["source"] == "ledger"
    assert out["verdict"] == "intact"
    assert out["ledger"]["status"] == "ok"


def test_verify_writes_no_state(tmp_path: Path) -> None:
    mod = _load()
    _seed(CORR, tmp_path)
    from swarm.paths import swarm_dir

    db = swarm_dir(tmp_path) / "tasks.db"
    log = swarm_dir(tmp_path) / "events.jsonl"
    db_before = db.read_bytes()
    log_before = log.read_bytes()
    out = mod._verify(CORR, _ctx(mod, tmp_path))
    assert out["status"] == "ok"
    assert db.read_bytes() == db_before
    assert log.read_bytes() == log_before


def test_verify_cli_prints_verdict_and_source(tmp_path: Path) -> None:
    _seed(CORR, tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--verify", CORR, "--json", "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    reply = json.loads(proc.stdout)
    assert reply["status"] == "ok"
    assert reply["verdict"] == "local-only"
    assert reply["source"] == "local-only"
