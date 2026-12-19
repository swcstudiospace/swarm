"""E15 (SPE-47424): Core -> Swarm dispatch surface — Core work orders recorded into Swarm in code.

The fixture below is a real work order minted by the real Core code
(gsd-pstack origin/main 90b186c, omp-plugin/scripts/runner.py dispatch
--tool fanout-dispatch, 2026-12-19) — not a hand-invented shape. The
round-trip proof against the live Core tree is recorded in
docs/core-dispatch.md; these tests pin the contract it proved.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarm import core_dispatch as cd
from swarm.errors import ErrorCode
from swarm.runlog import read_events
from swarm.schema import load_schema, validate
from swarm.taskstore import TaskStore

ROOT = Path(__file__).resolve().parents[1]

# A real Core work order: gsd-pstack @ 90b186c, runner.dispatch for the
# swarm-kind suite entry "fanout-dispatch" (workbook is null — the tool
# binds no single workbook leg, runner._tool_workbook).
WORK_ORDER = {
    "run_id": "run-20261218T231307Z-2f953faa",
    "tool": "fanout-dispatch",
    "workbook": None,
    "kind": "swarm",
    "workflow": "Bind an N-unit fan-out to N recorded subcommand runs with one workbook per worker brief; join gates completion on per-unit evidence (fanout_dispatch.py)",
    "subagent": "workpool of bound workers plus one join verifier",
    "skills": [],
    "entry_point": {"ref": "omp-plugin/scripts/fanout_dispatch.py", "type": "code"},
    "verification": {
        "artefacts": ["omp-plugin/scripts/fanout_dispatch.py", "tests/test_fanout_dispatch.py"],
        "done_check": "fanout_dispatch.py --self-test exits 0; tests/test_fanout_dispatch.py passes (binding, refusals, dry-run zero-mutation, join verdict gate pinned)",
        "playbooks": [],
        "ww_task": None,
    },
    "termination": "every unit bound and joined done, or parked units listed for HITL and the join report names refused/no-result units",
    "failure": "ambiguous selection, same-tool collision and missing playbook leg park the unit for HITL (no run record); an unevidenced verdict is refused with the record untouched",
    "state_dir": ".gsd/fanout-dispatch",
    "record_path": ".gsd/fanout-dispatch/runs/run-20261218T231307Z-2f953faa.json",
}

CORRELATION = "core-run-20261218T231307Z-2f953faa"


def _store(tmp_path):
    return TaskStore(tmp_path / "tasks.db")


def test_fixture_matches_the_v1_schema():
    assert validate(WORK_ORDER, load_schema(cd.WORK_ORDER_SCHEMA)) == []


def test_dispatch_records_a_planned_task_with_the_core_binding(tmp_path):
    store = _store(tmp_path)
    record = cd.dispatch_work_order(store, WORK_ORDER, prompt="dispatch the fan-out")
    assert record["status"] == "dispatched"
    assert record["correlation_id"] == CORRELATION
    assert record["core_run_id"] == WORK_ORDER["run_id"]
    assert record["state"] == "PLANNED"

    task = store.get(record["task_id"])
    assert task["correlation_id"] == CORRELATION
    assert task["state"] == "PLANNED"
    assert task["agent_id"] == "A01"
    assert task["capability"] == "core.dispatch"
    binding = task["notes_json"]["core_dispatch"]
    assert binding["contract"] == "core.work-order.v1"
    assert binding["tool"] == "fanout-dispatch"
    assert binding["workbook"] is None
    assert binding["core_record_path"] == WORK_ORDER["record_path"]
    assert binding["verification"]["done_check"] == WORK_ORDER["verification"]["done_check"]
    # the prompt is hash-only in the record, never in clear
    assert binding["prompt_sha256"] == hashlib.sha256(b"dispatch the fan-out").hexdigest()
    assert binding["prompt_chars"] == len("dispatch the fan-out")
    assert "dispatch the fan-out" not in json.dumps(binding)

    types = [e["type"] for e in read_events(correlation_id=CORRELATION, state_dir=tmp_path)]
    assert "core.dispatch.received" in types


def test_dispatch_is_idempotent_per_core_run(tmp_path):
    store = _store(tmp_path)
    first = cd.dispatch_work_order(store, WORK_ORDER)
    again = cd.dispatch_work_order(store, WORK_ORDER)
    assert again["task_id"] == first["task_id"]
    assert again["status"] == "already-dispatched"
    assert len(store.list(correlation_id=CORRELATION)) == 1
    types = [e["type"] for e in read_events(correlation_id=CORRELATION, state_dir=tmp_path)]
    assert types.count("core.dispatch.received") == 1


def test_same_run_id_with_a_different_binding_refused(tmp_path):
    store = _store(tmp_path)
    cd.dispatch_work_order(store, WORK_ORDER)
    rebound = {**WORK_ORDER, "tool": "workflow-stack"}
    with pytest.raises(cd.CoreDispatchRefused) as excinfo:
        cd.dispatch_work_order(store, rebound)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert excinfo.value.finding.reason == "binding-mismatch"
    assert len(store.list(correlation_id=CORRELATION)) == 1
    types = [e["type"] for e in read_events(correlation_id=CORRELATION, state_dir=tmp_path)]
    assert "core.dispatch.refused" in types


def test_non_swarm_kind_refused_and_recorded(tmp_path):
    store = _store(tmp_path)
    gsd_order = {**WORK_ORDER, "run_id": "run-20261218T000000Z-aaaa1111", "kind": "gsd"}
    with pytest.raises(cd.CoreDispatchRefused) as excinfo:
        cd.dispatch_work_order(store, gsd_order)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert excinfo.value.finding.reason == "not-swarm-kind"
    assert store.list() == []
    types = [e["type"] for e in read_events(
        correlation_id="core-run-20261218T000000Z-aaaa1111", state_dir=tmp_path)]
    assert types == ["core.dispatch.refused"]


@pytest.mark.parametrize("bad", [
    None,
    "not-a-mapping",
    {k: v for k, v in WORK_ORDER.items() if k != "run_id"},
    {**WORK_ORDER, "skills": "not-a-list"},
    {**WORK_ORDER, "entry_point": {"ref": "x"}},
    {**WORK_ORDER, "workbook": 42},
    {**WORK_ORDER, "run_id": "has spaces/bad"},
])
def test_malformed_work_orders_refused_bad_shape(tmp_path, bad):
    store = _store(tmp_path)
    with pytest.raises(cd.CoreDispatchRefused) as excinfo:
        cd.dispatch_work_order(store, bad)
    assert excinfo.value.code == ErrorCode.E_INPUT
    assert excinfo.value.finding.reason == "bad-shape"
    assert store.list() == []


def _run_cli(tmp_path, order, *extra):
    order_path = tmp_path / "order.json"
    order_path.write_text(json.dumps(order), encoding="utf-8")
    env = {"SWARM_DIR": str(tmp_path / "state"), "PATH": "/usr/bin:/bin",
           "SWARM_PURE_PYTHON": "1", "PYTHONPATH": str(ROOT)}
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "core_dispatch.py"),
         "--work-order", str(order_path), "--json", *extra],
        capture_output=True, text=True, env=env, timeout=60)


def test_cli_dry_run_writes_no_task_store(tmp_path):
    proc = _run_cli(tmp_path, WORK_ORDER, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    record = json.loads(proc.stdout)
    assert record["status"] == "ok"
    assert record["would_dispatch"]["correlation_id"] == CORRELATION
    assert record["would_dispatch"]["task_id"] == cd.task_id_for(WORK_ORDER["run_id"])
    # the repo script contract lets a dry run write its local script.*
    # runlog record, but the Task Store — the dispatch itself — is never created
    assert not (tmp_path / "state" / "tasks.db").exists()


def test_cli_end_to_end_and_replay(tmp_path):
    proc = _run_cli(tmp_path, WORK_ORDER, "--prompt", "dispatch the fan-out")
    assert proc.returncode == 0, proc.stderr
    record = json.loads(proc.stdout)
    assert record["status"] == "dispatched"

    store = TaskStore(tmp_path / "state" / "tasks.db")
    task = store.get(record["task_id"])
    assert task["state"] == "PLANNED"
    assert task["notes_json"]["core_dispatch"]["core_run_id"] == WORK_ORDER["run_id"]

    replay = _run_cli(tmp_path, WORK_ORDER)
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["status"] == "already-dispatched"


def test_cli_refuses_non_swarm_kind_with_exit_1(tmp_path):
    proc = _run_cli(tmp_path, {**WORK_ORDER, "kind": "task"})
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["status"] == "fail"
    assert payload["reason"] == "not-swarm-kind"
