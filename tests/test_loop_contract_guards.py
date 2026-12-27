"""U4 guards-as-data: named-predicate registry, edge guards, pure evaluator, simulation.

Fixture-free on purpose: runnable under pytest in CI and via a plain
``python3 -c`` import-and-call probe in restricted sessions.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _no_callables(obj, path="$") -> None:
    assert not isinstance(obj, Callable), f"callable stored as data at {path}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _no_callables(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _no_callables(v, f"{path}[{i}]")


# --- (1) named-predicate registry as data ------------------------------------

def test_guard_predicates_are_pure_data_covering_the_catalogue():
    preds = loop_contract.GUARD_PREDICATES
    assert set(preds) == set(loop_contract.GUARD_CATALOGUE)
    for name, entry in loop_contract.GUARD_CATALOGUE.items():
        assert preds[name] == entry.get("eval")
    _no_callables(preds)
    json.dumps(preds)  # must be serialisable registry data


def test_edge_guards_are_pure_data():
    _no_callables(loop_contract.EDGE_GUARDS)
    json.dumps(loop_contract.EDGE_GUARDS)


# --- (2) edges carry guard names; digest covers them -------------------------

def test_every_edge_guard_resolves_and_names_a_legal_edge():
    reg = loop_contract.build_registry()
    tables = loop_contract.extract_tables()
    for table_id, entry in reg["tables"].items():
        for eg in entry.get("edge_guards", []):
            assert eg["guard"] in loop_contract.GUARD_CATALOGUE, (table_id, eg)
            loop_contract.resolve_guard(eg["guard"], reg)
            edges = loop_contract._normalised_edges(tables[table_id])
            assert any(
                e["from"] == eg["from"] and e["to"] == eg["to"]
                and e.get("event") == eg.get("event")
                for e in edges
            ), (table_id, eg)


def test_expected_edge_guards_present():
    reg = loop_contract.build_registry()
    wb = {(e["from"], e["to"]): e["guard"] for e in reg["tables"]["swarm.workbook"]["edge_guards"]}
    assert wb[("active", "check-passed")] == "workbook.evidence-required"
    assert wb[("started", "evidence-attached")] == "workbook.evidence-required"
    assert wb[("pending", "waived-by-gate")] == "workbook.waived-requires-gate-ref"
    assert wb[("check-passed", "waived-by-gate")] == "workbook.waived-requires-gate-ref"
    lc = {(e["from"], e["event"]): e["guard"] for e in reg["tables"]["swarm.lifecycle"]["edge_guards"]}
    assert lc[("waiting", "deps_satisfied")] == "lifecycle.wait-kind"
    assert lc[("waiting", "input_received")] == "lifecycle.wait-kind"
    # Additive only: tables without guarded edges carry no edge_guards key.
    for tid in ("swarm.taskstore", "swarm.workflow", "swarm.workpool"):
        assert "edge_guards" not in reg["tables"][tid]


def test_digest_covers_edge_guards():
    reg = loop_contract.build_registry()
    for entry in reg["tables"].values():
        body = {k: v for k, v in entry.items() if k != "digest"}
        assert entry["digest"] == hashlib.sha256(_canon(body)).hexdigest()
    # Tampering a guard changes the recomputed digest -> drift is detectable.
    wb = copy.deepcopy(reg["tables"]["swarm.workbook"])
    wb["edge_guards"][0]["guard"] = "workbook.sequential-order"
    body = {k: v for k, v in wb.items() if k != "digest"}
    assert hashlib.sha256(_canon(body)).hexdigest() != wb["digest"]


def test_validate_registry_rejects_unknown_edge_guard_loudly():
    reg = copy.deepcopy(loop_contract.build_registry())
    reg["tables"]["swarm.workbook"]["edge_guards"][0]["guard"] = "bogus.no-such-guard"
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(reg)


# --- (3) pure evaluator resolves edge guards through the catalogue -----------

def test_evaluate_edge_guard_pass_and_fail():
    ok = loop_contract.evaluate_edge_guard(
        "workbook.evidence-required", {"state": "check-passed", "evidence": "run.log"})
    assert ok["verdict"] == "pass" and ok["guard"] == "workbook.evidence-required"
    bad = loop_contract.evaluate_edge_guard(
        "workbook.evidence-required", {"state": "check-passed"})
    assert bad["verdict"] == "fail"
    assert loop_contract.evaluate_edge_guard(
        "workbook.waived-requires-gate-ref", {"gate_ref": "g1"})["verdict"] == "not-evaluable"


def test_unknown_guard_fails_loud():
    with pytest.raises(SwarmError):
        loop_contract.resolve_guard("nope.not-a-guard")
    with pytest.raises(SwarmError):
        loop_contract.evaluate_edge_guard("nope.not-a-guard", {})


# --- (4) simulation driver ----------------------------------------------------

def test_simulate_steps_completes_with_evidence():
    ctx = {"evidence": "run.log"}
    out = loop_contract.simulate_walk(
        "swarm.workbook", "pending", ctx, steps=["active", "check-passed"])
    assert out["status"] == "completed"
    assert out["path"] == ["pending", "active", "check-passed"]
    assert out["final"] == "check-passed"
    assert out["blocked_at"] is None
    guards = [(g["from"], g["to"], g["guard"], g["verdict"]) for g in out["guards"]]
    assert guards[0] == ("pending", "active", None, "pass")
    assert guards[1] == ("active", "check-passed", "workbook.evidence-required", "pass")


def test_simulate_steps_blocks_without_evidence_deterministically():
    ctx = {}
    out1 = loop_contract.simulate_walk(
        "swarm.workbook", "pending", ctx, steps=["active", "check-passed"])
    out2 = loop_contract.simulate_walk(
        "swarm.workbook", "pending", dict(ctx), steps=["active", "check-passed"])
    assert out1 == out2
    assert ctx == {}  # pure: caller's context untouched
    assert out1["status"] == "blocked"
    assert out1["path"] == ["pending", "active"]
    assert out1["blocked_at"] == {
        "state": "active", "to": "check-passed",
        "guard": "workbook.evidence-required", "verdict": "fail",
        "reason": out1["blocked_at"]["reason"],
    }
    assert out1["blocked_at"]["reason"]


def test_simulate_waived_edge_blocks_as_not_evaluable():
    out = loop_contract.simulate_walk(
        "swarm.workbook", "pending", {"gate_ref": "gate-1"}, steps=["waived-by-gate"])
    assert out["status"] == "blocked"
    assert out["blocked_at"]["guard"] == "workbook.waived-requires-gate-ref"
    assert out["blocked_at"]["verdict"] == "not-evaluable"
    assert out["path"] == ["pending"]


def test_simulate_greedy_is_deterministic_and_pure():
    ctx = {"evidence": "run.log"}
    a = loop_contract.simulate_walk("swarm.workbook", "pending", ctx)
    b = loop_contract.simulate_walk("swarm.workbook", "pending", dict(ctx))
    assert a == b
    assert a["path"][0] == "pending" and a["final"] == a["path"][-1]
    assert a["status"] in ("terminal", "blocked", "incomplete")


def test_simulate_illegal_step_and_unknowns_fail_loud():
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.workbook", "pending", {}, steps=["check-passed"])
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.workbook", "no-such-state", {})
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("no-such-table", "pending", {})


def test_simulate_event_table_wait_kind_blocks():
    out = loop_contract.simulate_walk(
        "swarm.lifecycle", "waiting", {}, steps=[{"to": "queued", "event": "deps_satisfied"}])
    assert out["status"] == "blocked"
    assert out["blocked_at"]["guard"] == "lifecycle.wait-kind"
    assert out["blocked_at"]["state"] == "waiting"
