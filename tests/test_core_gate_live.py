"""E16 live round trip against the real Core (gsd-pstack) surfaces.

Skipped unless SWARM_CORE_ROOT names a gsd-pstack checkout: CI has no
Core tree, and a fabricated stand-in would prove nothing about the real
surface. When the env var is set, this test builds a genuine Core
verdict with Core's own verdict_gate API (imported by path from the
checkout, the pattern Core's own workbook_verifier uses), records it
in a Core-shaped run record, and gates a swarm workbook-step
transition on Core's verdict through swarm's subprocess client:

* pass verdict -> transition proceeds, citation cites the workbook;
* evidence tampered after the verdict -> Core's gate recomputes the
  digest and refuses (stale-digest), transition never runs;
* fail verdict -> refused with the verdict cited (verdict-fail).
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

from swarm import workbook as wb
from swarm.core_client import CoreClient
from swarm.core_gate import CoreGateRefused, gated_transition

CORE_ROOT = os.environ.get("SWARM_CORE_ROOT")
pytestmark = pytest.mark.skipif(
    not CORE_ROOT or not (Path(CORE_ROOT or "") / "omp-plugin" / "scripts" / "verdict_gate.py").is_file(),
    reason="SWARM_CORE_ROOT does not name a gsd-pstack checkout",
)


def _load_verdict_gate():
    path = Path(CORE_ROOT) / "omp-plugin" / "scripts" / "verdict_gate.py"
    spec = importlib.util.spec_from_file_location("core_verdict_gate_live", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setup(tmp_path: Path, status: str):
    gate = _load_verdict_gate()
    evidence = tmp_path / "evidence.txt"
    evidence.write_bytes(b"evidence v1\n")
    entry = {"name": "demo-entry", "workbooks": ["wb-demo"]}
    registry = tmp_path / "tools.json"
    registry.write_text(json.dumps({"registry_version": 1, "tools": [entry]}), encoding="utf-8")
    verdict = gate.make_verdict("wb-demo", status, evidence, ["wb-check-1"])
    record = {"run_id": "run-live", "tool": "demo-entry", "state": "running", "verdicts": []}
    recorded = gate.record_verdict(record, verdict)
    record_path = tmp_path / "run.json"
    record_path.write_text(json.dumps(recorded), encoding="utf-8")
    return evidence, registry, record_path


def test_live_core_verdict_gates_swarm_transition_both_ways(tmp_path):
    client = CoreClient(CORE_ROOT)  # real subprocesses into the real Core tree

    evidence, registry, record_path = _setup(tmp_path, "pass")
    calls = []
    citation, result = gated_transition(
        lambda: calls.append("ran") or wb.transition("active", "check-passed"),
        record_path, "demo-entry", client=client, registry=registry,
        root=tmp_path, correlation_id="c16-live",
    )
    assert result == "check-passed" and calls == ["ran"]
    assert citation["verdicts"][0]["workbook_id"] == "wb-demo"
    assert citation["verdicts"][0]["evidence_digest"] == hashlib.sha256(b"evidence v1\n").hexdigest()

    # Tamper with the evidence: Core's gate recomputes the digest live.
    evidence.write_bytes(b"evidence v2 tampered\n")
    calls.clear()
    with pytest.raises(CoreGateRefused) as ei:
        gated_transition(lambda: calls.append("ran"), record_path, "demo-entry",
                         client=client, registry=registry, root=tmp_path)
    assert calls == []
    assert ei.value.finding.reason == "stale-digest"

    # A genuine Core fail verdict refuses with the verdict cited.
    fail_dir = tmp_path / "failcase"
    fail_dir.mkdir()
    _ev, registry2, record2 = _setup(fail_dir, "fail")
    with pytest.raises(CoreGateRefused) as ei2:
        gated_transition(lambda: calls.append("ran"), record2, "demo-entry",
                         client=client, registry=registry2, root=tmp_path)
    assert ei2.value.finding.reason == "verdict-fail"
    assert ei2.value.finding.verdict is not None
    assert ei2.value.finding.verdict.status == "fail"
