"""SW-8: workbook steps as Loop Contract citizens.

Pins three things:
- a workbook step may cite guards by catalogue name; unknown names
  refuse at verify time (E_CONTRACT);
- cited guards are enforced when a step's state is recorded, through
  the registry's definition;
- guard evaluation is layer-independent: the fixture corpus below is
  evaluated by swarm.loop_contract.evaluate_guard AND by a reference
  interpreter that reads only the registry document's eval specs
  (standing in for any other layer — Ultrathink's gate, a hosted
  evaluator), and the verdicts are byte-identical.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.workbook import render_brief, validate_workbook_steps, verify_workbook


# --- the reference interpreter: registry document only ------------------------

def reference_evaluate(guards_doc: dict, name: str, context: dict) -> dict:
    """Evaluate a guard from the registry document alone.

    Deliberately shares no code with swarm.loop_contract: it is the
    second layer. If the registry's eval spec is sufficient, both
    layers produce the same verdict bytes.
    """
    spec = guards_doc[name]["eval"]
    rule = spec["rule"]
    if rule == "evidence-required":
        if context.get("state") not in spec["states"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"state {context.get('state')} does not require evidence"}
        ev = context.get("evidence") or {}
        try:
            ok = (isinstance(ev, dict) and ev.get("path") and ev.get("verifier_digest")
                  and hashlib.sha256(Path(str(ev["path"])).read_bytes()).hexdigest() == ev["verifier_digest"])
        except OSError:
            ok = False
        if ok:
            return {"guard": name, "verdict": "pass", "reason": "evidence attested (digest/existing file)"}
        return {"guard": name, "verdict": "fail",
                "reason": f"state {context.get('state')} requires digest-attested or existing-file evidence"}
    if rule == "sequential-order":
        if context.get("state") not in spec["pass_states"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"state {context.get('state')} is not a passing state"}
        if all(s in spec["pass_states"] for s in (context.get("prior_states") or [])):
            return {"guard": name, "verdict": "pass", "reason": "all predecessors passing"}
        return {"guard": name, "verdict": "fail",
                "reason": "a predecessor is not in a passing state"}
    if rule == "evidence-digest":
        if context.get("verdict") != spec["applies_to_verdict"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"guard applies only to verdict {spec['applies_to_verdict']}"}
        value = (context.get("evidence") or {}).get(spec["field"])
        if isinstance(value, str) and re.match(spec["pattern"], value):
            return {"guard": name, "verdict": "pass",
                    "reason": f"evidence.{spec['field']} matches the required pattern"}
        return {"guard": name, "verdict": "fail",
                "reason": f"evidence.{spec['field']} missing or not matching the required pattern"}
    raise AssertionError(f"corpus names a rule the reference layer cannot read: {rule}")


_ENT = "d" * 8 + ":s1"
def _attested() -> dict:
    return loop_contract._mint_evidence_attestation(_ENT, Path(__file__), attempt=0)


CORPUS = [
    ("workbook.evidence-required", {"state": "check-passed", "evidence": None}, "fail"),
    ("workbook.evidence-required", {"state": "check-passed", "evidence": "ATTESTED", "entity_id": _ENT, "attempt": 0}, "pass"),
    ("workbook.evidence-required", {"state": "check-passed", "evidence": {"verifier_digest": "ab" * 32}}, "fail"),
    ("workbook.evidence-required", {"state": "evidence-attached", "evidence": "x"}, "fail"),
    ("workbook.evidence-required", {"state": "evidence-attached", "evidence": "ATTESTED", "entity_id": _ENT, "attempt": 0}, "pass"),
    ("workbook.evidence-required", {"state": "started", "evidence": None}, "pass"),
    ("workbook.evidence-required", {"state": "check-failed", "evidence": None}, "pass"),
    ("workbook.sequential-order", {"state": "check-passed", "prior_states": []}, "pass"),
    ("workbook.sequential-order", {"state": "check-passed", "prior_states": ["check-passed"]}, "pass"),
    ("workbook.sequential-order", {"state": "check-passed", "prior_states": ["started"]}, "fail"),
    ("workbook.sequential-order", {"state": "started", "prior_states": ["started"]}, "pass"),
    ("phase.evidence-digest-required", {"verdict": "passed", "evidence": {"verifier_digest": "a" * 64}}, "pass"),
    ("phase.evidence-digest-required", {"verdict": "passed", "evidence": {"verifier_digest": "zz"}}, "fail"),
    ("phase.evidence-digest-required", {"verdict": "passed", "evidence": {}}, "fail"),
    ("phase.evidence-digest-required", {"verdict": "unverified", "evidence": {}}, "pass"),
]


def test_guard_verdicts_are_byte_identical_across_layers():
    guards_doc = loop_contract.load_registry()["guards"]
    for name, context, expected in CORPUS:
        if context.get("evidence") == "ATTESTED":
            context = {**context, "evidence": _attested()}
        mine = loop_contract.evaluate_guard(name, context)
        theirs = reference_evaluate(guards_doc, name, context)
        assert mine["verdict"] == expected, (name, context, mine)
        assert json.dumps(mine, sort_keys=True) == json.dumps(theirs, sort_keys=True), (name, context)


def test_unknown_guard_fails_closed():
    with pytest.raises(SwarmError):
        loop_contract.evaluate_guard("workbook.no-such-guard", {})


def test_non_evaluable_guard_is_honest():
    verdict = loop_contract.evaluate_guard("fsm.fail-closed", {})
    assert verdict["verdict"] == "not-evaluable"


# --- workbook citations --------------------------------------------------------

def _workbook_bytes(steps: list[dict]) -> bytes:
    return json.dumps({"steps": steps}, sort_keys=True).encode("utf-8")


def _ref(body: bytes) -> dict:
    return {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"}


def test_step_cites_guards_and_they_parse():
    body = _workbook_bytes([
        {"id": "s1", "tools": [], "skills": [], "checks": ["c1"],
         "acceptance": "done", "guards": ["workbook.evidence-required"]},
    ])
    wb = verify_workbook(_ref(body), fetch=lambda _r: body)
    assert wb is not None
    assert wb.steps[0].guards == ("workbook.evidence-required",)
    brief = render_brief(wb, [])
    assert "workbook.evidence-required" in brief


def test_unknown_guard_citation_refuses_the_workbook():
    body = _workbook_bytes([{"id": "s1", "guards": ["workbook.invented"]}])
    with pytest.raises(SwarmError) as ei:
        verify_workbook(_ref(body), fetch=lambda _r: body)
    assert "unknown guard" in str(ei.value)


def test_cited_guard_is_enforced_when_the_step_is_recorded():
    # A passing step without evidence refuses — the cited guard and the
    # built-in evidence rule are the same rule in two expressions, and
    # either may fire first; the refusal is the contract behaviour.
    steps = [{"step_id": "s1", "state": "check-passed", "evidence": None,
              "guards": ["workbook.evidence-required"]}]
    with pytest.raises(SwarmError):
        validate_workbook_steps(steps, {}, digest="d" * 8)

    # An unknown guard name cited at record time is refused by the
    # guard pass itself (evaluate_guard fails closed) — no built-in
    # check covers citation names.
    bogus = [{"step_id": "s1", "state": "started", "guards": ["workbook.invented"]}]
    with pytest.raises(SwarmError) as ei:
        validate_workbook_steps(bogus, {}, digest="d" * 8)
    assert "unknown guard" in str(ei.value)

    ok = [{"step_id": "s1", "state": "check-passed", "evidence": _attested(),
           "guards": ["workbook.evidence-required", "workbook.sequential-order"]}]
    merged = validate_workbook_steps(ok, {}, digest="d" * 8)
    assert merged["d" * 8 + ":s1"]["guards"] == [
        "workbook.evidence-required", "workbook.sequential-order"]
