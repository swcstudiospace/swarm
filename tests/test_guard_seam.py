"""Guard seam agreement (X10 reconcile): canonical evaluate_guard vs enforcement.

Main's canonical seam is data-driven: ``evaluate_guard(name, context)``
interprets the registry GUARD_CATALOGUE eval spec, so any layer reading the
same spec reaches the same verdict for the same context. Guards without an
eval spec are enforced by their owning code, not here: they return
``verdict="not-evaluable"``. Unknown names fail closed. The parallel
layer-dispatch seam (``evaluate_guard`` with a ``layer`` tag dispatching to
enforcement code) is retired: keeping both seams is the failure mode.

These tests pin the canonical contract:

- every spec'd guard agrees (pass) and refuses (fail) identically from two
  call sites (two layers, same context -> byte-identical verdicts);
- the waived guard is not-evaluable by design while workbook.transition
  refuses a gateless move (seam + enforcement agree on the outcome);
- conformance: TABLE_IDS pinned, versions incl. workbook 2, digest recompute
  green, catalogue contains the new entry.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from swarm import loop_contract
from swarm import workbook
from swarm.errors import ErrorCode, SwarmError


def _attested(entity_id="s1") -> dict:
    p = Path(__file__)
    if entity_id is None:
        return {"path": str(p), "verifier_digest": hashlib.sha256(p.read_bytes()).hexdigest()}
    return loop_contract._mint_evidence_attestation(entity_id, p, step_id=entity_id, attempt=0)


def _both_layers(name: str, ctx: dict) -> dict:
    """Two layers, one registry definition: same context, byte-identical verdict."""
    first = loop_contract.evaluate_guard(name, dict(ctx))
    second = loop_contract.evaluate_guard(name, dict(ctx))
    assert first == second
    assert set(first) == {"guard", "verdict", "reason"}
    assert first["guard"] == name
    return first


# --- spec'd guards: agree/refuse identically across layers --------------------

def test_workbook_evidence_required_agree_and_refuse_identically():
    agree = _both_layers("workbook.evidence-required", {"state": "check-passed", "evidence": _attested(), "entity_id": "s1"})
    assert _both_layers("workbook.evidence-required", {"state": "check-passed", "evidence": {"verifier_digest": "ab" * 32}})["verdict"] == "fail"
    assert _both_layers("workbook.evidence-required", {"state": "check-passed", "evidence": "run.log"})["verdict"] == "fail"
    assert agree["verdict"] == "pass"
    refuse = _both_layers("workbook.evidence-required", {"state": "check-passed", "evidence": None})
    assert refuse["verdict"] == "fail"
    # Non-passing states need no evidence.
    assert _both_layers("workbook.evidence-required", {"state": "started", "evidence": None})["verdict"] == "pass"


def test_workbook_sequential_order_agree_and_refuse_identically():
    agree = _both_layers(
        "workbook.sequential-order",
        {"state": "check-passed", "prior_states": ["check-passed", "evidence-attached"]},
    )
    assert agree["verdict"] == "pass"
    refuse = _both_layers(
        "workbook.sequential-order",
        {"state": "check-passed", "prior_states": ["check-passed", "started"]},
    )
    assert refuse["verdict"] == "fail"


_HEX64 = "ab" * 32


def test_phase_evidence_digest_required_agree_and_refuse_identically():
    agree = _both_layers(
        "phase.evidence-digest-required",
        {"verdict": "passed", "evidence": {"verifier_digest": _HEX64}},
    )
    assert agree["verdict"] == "pass"
    refuse = _both_layers("phase.evidence-digest-required", {"verdict": "passed", "evidence": {}})
    assert refuse["verdict"] == "fail"


# --- waived guard: not-evaluable by design, enforced by transition -------------

def test_workbook_waived_requires_gate_ref_is_not_evaluable_by_design():
    for ctx in ({"from": "active", "gate_ref": "gate-1"}, {"from": "active"}, {}):
        verdict = loop_contract.evaluate_guard("workbook.waived-requires-gate-ref", ctx)
        assert verdict["guard"] == "workbook.waived-requires-gate-ref"
        assert verdict["verdict"] == "not-evaluable"
        assert isinstance(verdict["reason"], str) and verdict["reason"]


def test_waived_seam_and_enforcement_agree_on_the_outcome():
    # The seam never passes the waive (not-evaluable); the owning code refuses
    # a gateless move and allows a gated one. Both decline the unref'd waive.
    seam = loop_contract.evaluate_guard("workbook.waived-requires-gate-ref", {"from": "active"})
    assert seam["verdict"] != "pass"
    with pytest.raises(SwarmError) as excinfo:
        workbook.transition("active", "waived-by-gate")
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    # Legacy string gate_ref no longer waives (signed attestation only).
    with pytest.raises(SwarmError) as _legacy_exc:
        workbook.transition("active", "waived-by-gate", gate_ref="gate-1")
    assert _legacy_exc.value.code == ErrorCode.E_CONTRACT
    assert workbook.transition("active", "waived-by-gate", entity_id="ent-1", attempt=0,
                               gate_ref=loop_contract._mint_gate_attestation("quality", "waive", "ent-1", from_state="active", attempt=0)) == "waived-by-gate"
    # Signed envelope without explicit entity/attempt derives them (attempt 0).
    assert workbook.transition("active", "waived-by-gate",
                               gate_ref=loop_contract._mint_gate_attestation("quality", "waive", "ent-1", from_state="active", attempt=0)) == "waived-by-gate"


def test_real_emit_and_validate_refuse_waive_without_gate_ref():
    # F-3: enforcement on the actual FSM path, not simulation only.
    captured: list[dict] = []
    loop_contract.set_sink(captured.append)
    try:
        before = loop_contract.dropped_events()
        with pytest.raises(SwarmError) as emit_exc:
            loop_contract.emit_transition(
                table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
                frm="active", to="waived-by-gate")
        assert emit_exc.value.code == ErrorCode.E_CONTRACT
        assert emit_exc.value.details.get("guard") == "workbook.waived-requires-gate-ref"
        assert loop_contract.dropped_events() == before + 1
        assert captured == []
        ev = loop_contract.build_transition_event(
            table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
            frm="active", to="waived-by-gate")
        with pytest.raises(SwarmError) as excinfo:
            loop_contract.validate_event(ev)
        assert excinfo.value.code == ErrorCode.E_CONTRACT
        _gate = loop_contract._mint_gate_attestation("quality", "waive", "s1", from_state="active", attempt=0)
        gated = loop_contract.emit_transition(
            table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
            frm="active", to="waived-by-gate", gate_ref=_gate, attempt=0)
        assert gated is not None and gated["gate_ref"] == _gate and len(captured) == 1
        loop_contract.validate_event(gated)
    finally:
        loop_contract.set_sink(None)


def test_real_validate_refuses_evidence_and_wait_kind_guards():
    # F-7/F-8: evidence-required and wait-kind fail closed on the real
    # path, and an omitted/spoofed event cannot dodge or borrow a guard.
    no_ev = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="check-passed")
    with pytest.raises(SwarmError) as excinfo:
        loop_contract.validate_event(no_ev)
    assert excinfo.value.details.get("guard") == "workbook.evidence-required"
    spoofed = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="check-passed", event="finish_ok")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(spoofed)
    with_ev = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="check-passed", evidence=_attested("s1"))
    loop_contract.validate_event(with_ev)
    # F-28: unsigned known-file evidence reusing this repo's own file fails.
    _p = Path(__file__)
    forged = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="check-passed",
        evidence={"path": str(_p), "verifier_digest": hashlib.sha256(_p.read_bytes()).hexdigest()})
    with pytest.raises(SwarmError):
        loop_contract.validate_event(forged)
    no_kind = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting_dependency", to="queued", event="deps_satisfied")
    with pytest.raises(SwarmError) as excinfo:
        loop_contract.validate_event(no_kind)
    assert excinfo.value.details.get("guard") == "lifecycle.wait-kind"
    # F-36/F-37/F-38/F-39 regressions (see test below for the focused pins)
    wrong_kind = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting_dependency", to="queued", event="deps_satisfied", wait_kind="input")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(wrong_kind)
    eventless = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting", to="queued")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(eventless)
    wk = "dependency"
    loop_contract.validate_event(loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting_dependency", to="queued", event="deps_satisfied", wait_kind=wk, attempt=0,
        evidence=loop_contract._mint_wait_kind_proof("r1", "deps_satisfied", wk, episode=1, attempt=0)))


def test_greedy_walk_truncated_at_cap_and_skipped_blocked_edges():
    # F-10: cap exhaustion at a non-terminal state is "truncated", not
    # terminal/incomplete; rerouted-around blocked edges are recorded.
    capped = loop_contract.simulate_walk("swarm.workbook", "active", {"evidence": _attested(), "entity_id": "s1"}, max_steps=1)
    assert capped["status"] == "truncated"
    rerouted = loop_contract.simulate_walk("swarm.workbook", "active", {})
    assert rerouted["status"] == "blocked"
    assert rerouted["skipped"]


# --- seam shape -----------------------------------------------------------------

def test_unknown_guard_fails_closed():
    with pytest.raises(SwarmError):
        loop_contract.evaluate_guard("nope.not-a-guard", {})


def test_every_catalogue_name_evaluates_without_raising():
    for name, entry in loop_contract.GUARD_CATALOGUE.items():
        result = loop_contract.evaluate_guard(name, {})
        assert set(result) == {"guard", "verdict", "reason"}
        assert result["guard"] == name
        assert isinstance(result["reason"], str) and result["reason"]
        if entry.get("eval") is None:
            assert result["verdict"] == "not-evaluable"
        else:
            assert result["verdict"] in ("pass", "fail")


# --- conformance ------------------------------------------------------------------

def test_table_ids_still_pinned_and_versions_match():
    assert loop_contract.TABLE_IDS == (
        "swarm.taskstore", "swarm.lifecycle", "swarm.workflow", "swarm.workbook", "swarm.workpool",
        "swarm.tracker-sync", "swarm.sync-queue",
    )
    assert loop_contract.TABLE_VERSIONS == {
        "swarm.taskstore": "1",
        "swarm.lifecycle": "1",
        "swarm.workflow": "1",
        "swarm.workbook": "2",
        "swarm.workpool": "1",
        "swarm.tracker-sync": "1",
        "swarm.sync-queue": "1",
    }
    tables = loop_contract.extract_tables()
    assert set(tables) == set(loop_contract.TABLE_IDS)
    for table_id in loop_contract.TABLE_IDS:
        assert tables[table_id]["version"] == loop_contract.TABLE_VERSIONS[table_id]


def test_workbook_table_is_live_step_table_at_v2():
    tables = loop_contract.extract_tables()
    entry = tables["swarm.workbook"]
    assert entry["version"] == "2"
    assert entry["states"] == list(workbook.STEP_STATES)
    assert entry["transitions"] == {frm: list(tos) for frm, tos in workbook.STEP_TRANSITIONS.items()}
    assert entry["pass_states"] == list(workbook.PASS_STATES)
    assert entry["terminal"] == list(workbook.TERMINAL_STATES)
    assert "waived-by-gate" in entry["states"]


def test_registry_digest_recompute_still_green():
    doc = loop_contract.build_registry()
    assert set(doc["tables"]) == set(loop_contract.TABLE_IDS)
    assert doc["guards"] == dict(loop_contract.GUARD_CATALOGUE)
    body = {k: v for k, v in doc.items() if k != "digest"}
    assert doc["digest"] == hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def test_catalogue_addition_is_only_the_waived_rule():
    assert "workbook.waived-requires-gate-ref" in loop_contract.GUARD_CATALOGUE
    for legacy in (
        "fsm.fail-closed",
        "lifecycle.wait-kind",
        "taskstore.gate-issuer-acceptance",
        "taskstore.signing-key-required",
        "taskstore.rework-cap",
        "taskstore.max-attempts",
        "phase.evidence-digest-required",
        "phase.debt-requires-user-acceptance",
        "phase.human-needed-requires-awaiting",
        "phase.hold-exit-requires-ruling",
        "phase.held-never-runnable",
        "workbook.evidence-required",
        "workbook.sequential-order",
    ):
        assert legacy in loop_contract.GUARD_CATALOGUE
    assert len(loop_contract.GUARD_CATALOGUE) == 14


# --- caller-supplied registries cannot weaken guards (F-1..F-5) ----------------

def test_supplied_registry_cannot_redefine_known_guard_spec():
    # F-1: a divergent registry is loud (SwarmError), never silently
    # discarded in favour of the catalogue.
    import copy
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["guards"]["workbook.evidence-required"] = {"description": "x", "eval": None}
    with pytest.raises(SwarmError):
        loop_contract.evaluate_guard(
            "workbook.evidence-required", {"state": "check-passed", "evidence": None}, crafted)
    with pytest.raises(SwarmError):
        loop_contract.resolve_guard("workbook.evidence-required", crafted)


def test_duplicate_and_malformed_edge_guards_fail_closed():
    # F-2/F-4: duplicate (from,to,event) guards and unhashable/
    # unorderable values raise SwarmError, never bare TypeError.
    import copy
    dup = copy.deepcopy(loop_contract.load_registry())
    dup["tables"]["swarm.workbook"]["edge_guards"].append(
        {"from": "active", "to": "check-passed", "guard": "lifecycle.wait-kind"})
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(dup)
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.workbook", "active", {"evidence": "x"}, registry=dup)
    bad = copy.deepcopy(loop_contract.load_registry())
    bad["tables"]["swarm.workbook"]["edge_guards"][0]["from"] = ["active"]
    bad["tables"]["swarm.workbook"]["edge_guards"][0]["evil"] = object()
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(bad)


def test_validate_and_simulate_reject_dropped_edge_guards():
    import copy
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["tables"]["swarm.workbook"]["edge_guards"].pop()
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted)
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.workbook", "active", {"evidence": "x"}, registry=crafted)


def test_simulate_walk_steps_require_event_on_event_tables():
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.lifecycle", "waiting_dependency", steps=["queued"])
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.lifecycle", "waiting_dependency", steps=[{"to": "queued"}])
    blocked = loop_contract.simulate_walk(
        "swarm.lifecycle", "waiting_dependency", steps=[{"to": "queued", "event": "deps_satisfied"}])
    assert blocked["status"] == "blocked"


def test_greedy_walk_guard_log_records_only_taken_edges():
    result = loop_contract.simulate_walk("swarm.workbook", "active", {})
    assert result["status"] == "blocked"
    assert len(result["guards"]) == len(result["path"]) - 1
    assert all(g["verdict"] == "pass" for g in result["guards"])


def test_custom_table_and_registry_only_guard_are_rejected():
    import copy
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["guards"]["evil.trivial"] = {"description": "x", "eval": {"rule": "evidence-required", "states": []}}
    crafted["tables"]["evil.custom"] = {
        "version": "1", "kind": "state-successors", "states": ["a", "b"],
        "transitions": {"a": ["b"]}, "terminal": ["b"], "digest": "0" * 64,
        "edge_guards": [{"from": "a", "to": "b", "guard": "evil.trivial"}],
    }
    with pytest.raises(SwarmError):
        loop_contract.resolve_guard("evil.trivial", crafted)
    with pytest.raises(SwarmError):
        loop_contract.evaluate_guard("evil.trivial", {"state": "b"}, crafted)
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("evil.custom", "a", {}, registry=crafted)
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted)


def test_row_level_guard_and_extra_edge_guard_keys_are_drift():
    import copy
    row_tampered = copy.deepcopy(loop_contract.load_registry())
    for row in row_tampered["tables"]["swarm.lifecycle"]["transitions"]:
        if row["from"] == "waiting_dependency" and row["event"] == "deps_satisfied":
            row["guard"] = "evil.trivial"  # digest/version strings untouched
    with pytest.raises(SwarmError):
        loop_contract.simulate_walk("swarm.lifecycle", "waiting_dependency", {}, registry=row_tampered)
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(row_tampered)
    extra_key = copy.deepcopy(loop_contract.load_registry())
    extra_key["tables"]["swarm.workbook"]["edge_guards"][0]["evil"] = 1
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(extra_key)


def test_greedy_walk_reroutes_around_blocked_first_successor(monkeypatch):
    # F-3: first sorted successor (active->check-failed) is guard-blocked
    # while a later destination (active->check-passed, guard removed)
    # passes: greedy takes the first passing successor instead of
    # stopping, so terminal reachability stays explorable.
    import copy
    tables = copy.deepcopy(loop_contract.extract_tables())
    guards = tables["swarm.workbook"]["edge_guards"]
    guards[:] = [g for g in guards if not (g["from"] == "active" and g["to"] == "check-passed")]
    guards.append({"from": "active", "to": "check-failed", "guard": "test.evidence-required-check-failed"})
    monkeypatch.setattr(loop_contract, "extract_tables", lambda: tables)
    monkeypatch.setattr(loop_contract, "GUARD_CATALOGUE", {
        **loop_contract.GUARD_CATALOGUE,
        "test.evidence-required-check-failed": {
            "description": "test-only blocking guard for the check-failed edge",
            "eval": {"rule": "evidence-required", "states": ["check-failed"]},
        },
    })
    result = loop_contract.simulate_walk("swarm.workbook", "active", {})
    assert result["status"] == "terminal"
    assert result["path"] == ["active", "check-passed"]
    assert result["blocked_at"] is None
    assert len(result["guards"]) == 1 and result["guards"][0]["to"] == "check-passed"
    assert [s["to"] for s in result["skipped"]] == ["check-failed"]


def test_greedy_walk_allows_revisiting_states():
    result = loop_contract.simulate_walk("swarm.workbook", "active", {"evidence": _attested(), "entity_id": "s1"})
    assert result["status"] == "terminal"
    assert result["path"].count("active") >= 2
    assert len(result["guards"]) == len(result["path"]) - 1


def test_validate_event_rejects_stripped_edge_guards_and_fabricated_gate():
    # F-16/F-18: stripped guards or a gate_ref naming no known gate fail closed.
    import copy
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["tables"]["swarm.workbook"]["edge_guards"] = []
    ev = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="waived-by-gate", gate_ref="quality:" + "ab" * 32)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev, crafted)
    fabricated = loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="waived-by-gate", gate_ref="gate-1")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(fabricated)


def test_f36_f39_bounded_evidence_waive_only_and_shared_wait_key(tmp_path, monkeypatch):
    import time as _time

    # F-36: /dev/zero (non-regular) and oversize files never attesting/minting.
    junk = {"path": "/dev/zero", "verifier_digest": "ab" * 32}
    assert loop_contract.evidence_attested(junk, entity_id="s1") is False
    with pytest.raises(SwarmError):
        loop_contract._mint_evidence_attestation("s1", "/dev/zero", attempt=0)
    # F-37: no entity binding -> nothing attests, even a correct self-digest.
    p = Path(__file__)
    unsigned = {"path": str(p), "verifier_digest": hashlib.sha256(p.read_bytes()).hexdigest()}
    assert loop_contract.evidence_attested(unsigned) is False
    assert loop_contract.evaluate_guard("workbook.evidence-required",
                                         {"state": "check-passed", "evidence": unsigned})["verdict"] == "fail"
    # F-38: a 'pass' verdict never waives; bound attempt/from replay refused; stale refused.
    _pass = loop_contract._mint_gate_attestation("quality", "pass", "s1", attempt=0)
    assert loop_contract.gate_attested(_pass, entity_id="s1") is False
    bound = loop_contract._mint_gate_attestation("quality", "waive", "s1", from_state="check-failed", attempt=1)
    assert loop_contract.gate_attested(bound, entity_id="s1", from_state="check-failed", attempt=1) is True
    assert loop_contract.gate_attested(bound, entity_id="s1", from_state="check-failed", attempt=2) is False
    stale = loop_contract._mint_gate_attestation("quality", "waive", "s1", issued_at=_time.time() - 10_000, attempt=0)
    assert loop_contract.gate_attested(stale, entity_id="s1") is False
    # F-39: env-shared key verifies after in-process reset; conflicting registration is loud.
    monkeypatch.setenv("SWARM_WAIT_KIND_KEY", "cd" * 32)
    orig = loop_contract._WAIT_KIND_KEY
    try:
        loop_contract._WAIT_KIND_KEY = None
        d1 = loop_contract._wait_kind_digest("r1", "deps_satisfied", "dependency")
        loop_contract._WAIT_KIND_KEY = None
        assert loop_contract._wait_kind_digest("r1", "deps_satisfied", "dependency") == d1
        with pytest.raises(SwarmError):
            loop_contract._register_wait_kind_key(b"x" * 32)
    finally:
        loop_contract._WAIT_KIND_KEY = orig


def test_validate_registry_rejects_non_dict_guards():
    # F-19: a non-dict guards section cannot skip the drift check.
    import copy
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["guards"] = ["quality"]
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted)


def test_f56_f57_f58_fail_closed_and_attempt_bound(tmp_path):
    import copy
    import os

    # F-56: forged ttl_s / non-ASCII digest / NUL path attest nothing, never leak.
    forged_gate = loop_contract._mint_gate_attestation("quality", "waive", "s1", from_state="active", attempt=0)
    forged_gate = copy.deepcopy(forged_gate)
    forged_gate["envelope"]["ttl_s"] = "not-a-number"
    assert loop_contract.gate_attested(forged_gate, entity_id="s1", from_state="active") is False
    bad_wait = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting_dependency", to="queued", event="deps_satisfied", wait_kind="dependency",
        evidence={"wait_kind": "dependency", "digest": "é" * 64})
    with pytest.raises(SwarmError):
        loop_contract.validate_event(bad_wait)
    nul_evidence = copy.deepcopy(_attested("s1"))
    nul_evidence["path"] = "x\x00y"
    assert loop_contract.evidence_attested(nul_evidence, entity_id="s1") is False
    captured: list[dict] = []
    loop_contract.set_sink(captured.append)
    try:
        with pytest.raises(SwarmError):
            loop_contract.emit_transition(
                table="swarm.lifecycle", entity_kind="run", entity_id="r1",
                frm="waiting_dependency", to="queued", event="deps_satisfied", wait_kind="dependency",
                evidence={"wait_kind": "dependency", "digest": "é" * 64})
    finally:
        loop_contract.set_sink(None)
    assert captured == []
    # F-57: same-size overwrite with restored mtime must not hit the stale cache.
    p = tmp_path / "ev.txt"
    p.write_bytes(b"aaaa")
    attested = loop_contract._mint_evidence_attestation("s1", p, step_id="s1", attempt=0)
    assert loop_contract.evidence_attested(attested, entity_id="s1") is True
    st = p.stat()
    p.write_bytes(b"bbbb")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert loop_contract.evidence_attested(attested, entity_id="s1") is False
    # F-58: an attempt-1 envelope does not replay without/with a different attempt.
    ev1 = loop_contract._mint_evidence_attestation("s1", Path(__file__), step_id="s1", attempt=1)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(loop_contract.build_transition_event(
            table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
            frm="active", to="check-passed", evidence=ev1))
    loop_contract.validate_event(loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm="active", to="check-passed", evidence=ev1, attempt=1))
    with pytest.raises(SwarmError):
        loop_contract.validate_event(loop_contract.build_transition_event(
            table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
            frm="active", to="check-passed", evidence=ev1, attempt=2))


def test_f63_f70_round7_regressions(tmp_path, monkeypatch):
    import copy
    import os
    import stat as _stat
    # F-70: mint callables are not public exports; unknown gates refuse.
    assert "mint_evidence_attestation" not in loop_contract.__all__
    assert "mint_gate_attestation" not in loop_contract.__all__
    assert not hasattr(loop_contract, "mint_evidence_attestation")
    assert not hasattr(loop_contract, "mint_gate_attestation")
    with pytest.raises(SwarmError):
        loop_contract._mint_gate_attestation("evil", "waive", "s1")
    # F-65: step-bound form alone does not attest to a different entity.
    p = Path(__file__)
    replay = loop_contract._mint_evidence_attestation("attacker-ent", p, step_id="s1", workbook_digest="d" * 8, attempt=0)
    assert loop_contract.evidence_attested(replay, entity_id="d" * 8 + ":s1", workbook_digest="d" * 8, step_id="s1") is False
    # F-66: bare-entity gate minted for one binding does not replay to another.
    g = loop_contract._mint_gate_attestation("quality", "waive", "ent-1", from_state="active", attempt=0)
    assert loop_contract.gate_attested(g, entity_id="ent-1", workbook_digest="d" * 8, step_id="s1", from_state="active") is False
    # F-68: caller registry with tampered transitions fails closed.
    crafted = copy.deepcopy(loop_contract.load_registry())
    crafted["tables"]["swarm.workbook"]["transitions"]["pending"] = ["check-passed"]
    ev = loop_contract.build_transition_event(table="swarm.workbook", entity_kind="workbook-step", entity_id="s1", frm="pending", to="check-passed")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev, crafted)
    # F-67: pre-planted world-readable wait-kind key is not trusted.
    kf = tmp_path / "wait-kind.key"
    kf.write_text("cd" * 32)
    os.chmod(kf, 0o644)
    monkeypatch.setenv("SWARM_WAIT_KIND_KEY_FILE", str(kf))
    monkeypatch.delenv("SWARM_WAIT_KIND_KEY", raising=False)
    orig = loop_contract._WAIT_KIND_KEY
    try:
        loop_contract._WAIT_KIND_KEY = None
        with pytest.raises(SwarmError):
            loop_contract._load_wait_kind_key()
    finally:
        loop_contract._WAIT_KIND_KEY = orig
    assert _stat.S_IMODE(kf.stat().st_mode) == 0o644


def test_f76_f78_f79_f80_f81_round8_regressions(monkeypatch):
    # F-79: public mint callables are gone from the validator module.
    assert not hasattr(loop_contract, "mint_gate_attestation")
    assert not hasattr(loop_contract, "mint_evidence_attestation")
    # F-76: creation into a guarded workbook state needs its guard satisfied.
    for to in ("check-passed", "evidence-attached", "waived-by-gate"):
        ev = loop_contract.build_transition_event(
            table="swarm.workbook", entity_kind="workbook-step", entity_id="s1", frm=None, to=to)
        with pytest.raises(SwarmError):
            loop_contract.validate_event(ev)
    # ...and attested evidence satisfies a check-passed creation.
    loop_contract.validate_event(loop_contract.build_transition_event(
        table="swarm.workbook", entity_kind="workbook-step", entity_id="s1",
        frm=None, to="check-passed", evidence=_attested("s1")))
    # F-80: a lone-surrogate digest attests nothing as SwarmError, never bare UnicodeEncodeError.
    bad = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1",
        frm="waiting_dependency", to="queued", event="deps_satisfied", wait_kind="dependency",
        evidence={"wait_kind": "dependency", "digest": "\ud800" * 64})
    assert loop_contract._wait_attested(bad, "dependency") is False
    with pytest.raises(SwarmError):
        loop_contract.validate_event(bad)
    # F-81: an invalid shared wait-kind key fails loud instead of diverging per-process.
    monkeypatch.setenv("SWARM_WAIT_KIND_KEY", "not-hex")
    orig = loop_contract._WAIT_KIND_KEY
    try:
        loop_contract._WAIT_KIND_KEY = None
        with pytest.raises(SwarmError):
            loop_contract._load_wait_kind_key()
    finally:
        loop_contract._WAIT_KIND_KEY = orig


def test_round1_f1_f6_regressions(tmp_path, monkeypatch):
    import copy
    import os
    from swarm import workbook as _wb
    # F-1: supplied verifier_digest fail-opens when path is un-digestible.
    with pytest.raises(SwarmError):
        loop_contract._mint_evidence_attestation("s1", "/dev/zero", verifier_digest="ab" * 32, attempt=0)
    with pytest.raises(SwarmError):
        loop_contract._mint_evidence_attestation("s1", str(tmp_path / "missing"), verifier_digest="ab" * 32, attempt=0)
    # F-5: unhashable mapping run/stage -> SwarmError, not bare TypeError.
    crafted = copy.deepcopy(loop_contract.load_registry())
    _task = next(iter(crafted["mapping"]["rows"]))
    crafted["mapping"]["rows"][_task]["run"] = []
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted)
    crafted["mapping"]["rows"][_task]["run"] = crafted["mapping"]["rows"][_task]["stage"]
    crafted["mapping"]["rows"][_task]["stage"] = {}
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted)
    # F-3: proof from earlier episode cannot replay into a later episode.
    proof = loop_contract._mint_wait_kind_proof("r1", "deps_satisfied", "dependency", episode=1, attempt=0)
    loop_contract.validate_event(loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1", frm="waiting_dependency", to="queued",
        event="deps_satisfied", wait_kind="dependency", attempt=0, episode=1, evidence=proof))
    with pytest.raises(SwarmError):
        loop_contract.validate_event(loop_contract.build_transition_event(
            table="swarm.lifecycle", entity_kind="run", entity_id="r1", frm="waiting_dependency", to="queued",
            event="deps_satisfied", wait_kind="dependency", attempt=0, episode=2, evidence=proof))
    # F-4: racer loser converges on pre-existing 0600 key without a pin.
    kf = tmp_path / "wait-kind.key"
    kf.write_text("cd" * 32)
    os.chmod(kf, 0o600)
    monkeypatch.setenv("SWARM_WAIT_KIND_KEY_FILE", str(kf))
    monkeypatch.delenv("SWARM_WAIT_KIND_KEY", raising=False)
    monkeypatch.delenv("SWARM_WAIT_KIND_KEY_FINGERPRINT", raising=False)
    orig = loop_contract._WAIT_KIND_KEY
    try:
        loop_contract._WAIT_KIND_KEY = None
        assert loop_contract._load_wait_kind_key() == bytes.fromhex("cd" * 32)
    finally:
        loop_contract._WAIT_KIND_KEY = orig
    # F-6: legacy string gate_ref no longer waives via workbook.transition.
    with pytest.raises(SwarmError):
        _wb.transition("active", "waived-by-gate", gate_ref="quality")
    # F-20: malformed impossible combos -> SwarmError, not bare TypeError/KeyError.
    crafted2 = copy.deepcopy(loop_contract.load_registry())
    crafted2["mapping"]["impossible"] = [[[], "waiting", "queued", "x"]]
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted2)
    crafted2["mapping"]["impossible"] = [123]
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(crafted2)
    # F-21: build failure on a guarded emit fails closed, not dropped.
    def _boom_build(**_kw):
        raise RuntimeError("build down")
    monkeypatch.setattr(loop_contract, "build_transition_event", _boom_build)
    with pytest.raises(SwarmError):
        loop_contract.emit_transition(table="swarm.workbook", entity_kind="workbook-step",
                                      entity_id="s1", frm="pending", to="active",
                                      guards=("workbook.evidence-required",))
    monkeypatch.undo()
    # F-23: event=None still describes a legal (from,to) pair (guard enforced via sole matching event).
    loop_contract.validate_event(loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="r1", frm="waiting_dependency", to="queued",
        wait_kind="dependency", attempt=0, episode=1, evidence=proof))
    # F-22: arbitrary self-set mint token does not match the trusted signing key.
    monkeypatch.setenv("SWARM_ATTESTATION_MINT_TOKEN", "x" * 16)
    with pytest.raises(SwarmError):
        loop_contract._require_mint_authority()
    # F-2: unrelated delta with task attempt does not re-attest legacy recorded step.
    recorded = {"d" * 8 + ":s1": {"step_id": "s1", "state": "check-passed", "evidence": "legacy", "digest": "d" * 8, "guards": []}}
    merged = _wb.validate_workbook_steps([{"step_id": "s2", "state": "started"}], recorded, digest="d" * 8, attempt=5)
    assert merged["d" * 8 + ":s1"]["state"] == "check-passed"
