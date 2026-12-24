"""Workbook steps as FSM citizens (X10 wave 1): STEP_TRANSITIONS legality,
started/active alias equivalence, waived-by-gate gate-ref guard, and
validate_workbook_steps behavior for old states unchanged."""
from __future__ import annotations

import os

import pytest

from swarm import loop_contract
from swarm.errors import ErrorCode, SwarmError
from swarm.workbook import (
    STEP_STATES,
    STEP_TRANSITIONS,
    TERMINAL_STATES,
    transition,
    validate_workbook_steps,
)

@pytest.fixture(autouse=True)
def _mint_authority(monkeypatch):
    # Gate-ref attestations mint under owner authority: token must match
    # the per-test ephemeral signing key (conftest ephemeral_signing_key).
    monkeypatch.setenv("SWARM_ATTESTATION_MINT_TOKEN",
                       os.environ.get("SWARM_SIGNING_KEY", ""))
    yield


def _gate(frm):
    return loop_contract._mint_gate_attestation("quality", "waive", "ent-1", from_state=frm, attempt=0)

LEGAL = {
    ("pending", "active"), ("pending", "started"),
    ("pending", "waived-by-gate"),
    ("active", "check-passed"), ("active", "check-failed"),
    ("active", "evidence-attached"), ("active", "waived-by-gate"),
    ("started", "check-passed"), ("started", "check-failed"),
    ("started", "evidence-attached"), ("started", "waived-by-gate"),
    ("check-failed", "active"), ("check-failed", "started"),
    ("check-failed", "waived-by-gate"),
    ("check-passed", "waived-by-gate"),
    ("evidence-attached", "waived-by-gate"),
}


def test_step_states_extended_started_kept():
    assert set(STEP_STATES) == {
        "pending", "active", "started", "check-passed",
        "check-failed", "evidence-attached", "waived-by-gate",
    }
    # W2-legacy states all still present.
    for legacy in ("started", "check-passed", "check-failed", "evidence-attached"):
        assert legacy in STEP_STATES


def test_table_covers_every_state():
    assert set(STEP_TRANSITIONS) == set(STEP_STATES)
    for targets in STEP_TRANSITIONS.values():
        assert set(targets) <= set(STEP_STATES)


def test_terminals_have_no_outgoing_but_waive():
    for state in TERMINAL_STATES:
        assert state in STEP_TRANSITIONS
        assert set(STEP_TRANSITIONS[state]) <= {"waived-by-gate"}
    assert STEP_TRANSITIONS["waived-by-gate"] == ()


@pytest.mark.parametrize("frm", list(STEP_STATES))
@pytest.mark.parametrize("to", list(STEP_STATES))
def test_whole_table_legality(frm, to):
    """Every pair is either legal (returns its target) or refused — nothing else."""
    if (frm, to) in LEGAL:
        assert transition(frm, to, gate_ref=_gate(frm), entity_id="ent-1") == to
    else:
        with pytest.raises(SwarmError):
            transition(frm, to, gate_ref=_gate(frm), entity_id="ent-1")


def test_table_matches_implementation():
    table_pairs = {
        (frm, to)
        for frm, targets in STEP_TRANSITIONS.items()
        for to in targets
    }
    assert table_pairs == LEGAL


@pytest.mark.parametrize("to", list(STEP_STATES))
def test_alias_equivalence_outgoing(to):
    """started behaves as active everywhere it leaves."""
    if (("active", to)) in LEGAL:
        assert transition("started", to, gate_ref=_gate("started"), entity_id="ent-1") == to
        assert transition("active", to, gate_ref=_gate("active"), entity_id="ent-1") == to
    else:
        for frm in ("active", "started"):
            with pytest.raises(SwarmError) as excinfo:
                transition(frm, to, gate_ref=_gate(frm), entity_id="ent-1")
            assert excinfo.value.code == ErrorCode.E_CONTRACT


@pytest.mark.parametrize("frm", list(STEP_STATES))
def test_alias_equivalence_incoming(frm):
    """check-failed rework accepts started exactly where it accepts active."""
    for to in ("active", "started"):
        if (frm, to) in LEGAL:
            assert transition(frm, to, gate_ref=_gate(frm), entity_id="ent-1") == to
        else:
            with pytest.raises(SwarmError):
                transition(frm, to, gate_ref=_gate(frm), entity_id="ent-1")


@pytest.mark.parametrize("frm", list(STEP_STATES))
@pytest.mark.parametrize("gate_ref", [None, "", "   "])
def test_waived_without_gate_ref_refused(frm, gate_ref):
    if frm == "waived-by-gate":
        pytest.skip("terminal self-move is illegal regardless")
    with pytest.raises(SwarmError) as excinfo:
        transition(frm, "waived-by-gate", gate_ref=gate_ref)
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "gate ref" in str(excinfo.value)


def test_illegal_pair_is_contract_refusal():
    with pytest.raises(SwarmError) as excinfo:
        transition("pending", "check-passed")
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_unknown_state_is_input_refusal():
    with pytest.raises(SwarmError) as excinfo:
        transition("active", "nope")
    assert excinfo.value.code == ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        transition("nope", "active")
    assert excinfo.value.code == ErrorCode.E_INPUT


# --- validate_workbook_steps unchanged for old states ------------------------


def test_validate_old_states_unchanged():
    merged = validate_workbook_steps(
        [{"step_id": "s1", "state": "started"}],
        {}, digest="d" * 8,
    )
    assert merged["d" * 8 + ":s1"]["state"] == "started"
    # Unknown states still refused as E-INPUT.
    with pytest.raises(SwarmError) as excinfo:
        validate_workbook_steps([{"step_id": "s1", "state": "bogus"}], {}, digest="d" * 8)
    assert excinfo.value.code == ErrorCode.E_INPUT
    # Passing without evidence still refused as E-CONTRACT naming the step.
    with pytest.raises(SwarmError) as excinfo:
        validate_workbook_steps(
            [{"step_id": "s1", "state": "check-passed"}], {}, digest="d" * 8
        )
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert "workbook step s1" in str(excinfo.value)


def test_transition_entity_bound_gate_ref():
    # F-38/F-40: transition honours entity binding when supplied.
    mine = loop_contract._mint_gate_attestation("quality", "waive", "ent-1", from_state="check-failed", attempt=0)
    assert transition("check-failed", "waived-by-gate", gate_ref=mine, entity_id="ent-1", attempt=0) == "waived-by-gate"
    assert transition("check-failed", "waived-by-gate", gate_ref=mine) == "waived-by-gate"  # entity/attempt derived
    with pytest.raises(SwarmError):
        transition("check-failed", "waived-by-gate", gate_ref=mine, entity_id="ent-2")
    _pass = loop_contract._mint_gate_attestation("quality", "pass", "ent-1", from_state="check-failed", attempt=0)
    with pytest.raises(SwarmError):
        transition("check-failed", "waived-by-gate", gate_ref=_pass, entity_id="ent-1")


def test_validate_accepts_new_states():
    merged = validate_workbook_steps(
        [
            {"step_id": "s1", "state": "pending"},
            {"step_id": "s2", "state": "active"},
        ],
        {}, digest="d" * 8,
    )
    assert merged["d" * 8 + ":s1"]["state"] == "pending"
    assert merged["d" * 8 + ":s2"]["state"] == "active"


def test_validate_unchanged_recorded_steps_are_not_reattested():
    # F-77: a later unrelated result must not re-demand live evidence /
    # fresh gate attestations for steps this result leaves unchanged.
    recorded = {
        "d" * 8 + ":s1": {"step_id": "s1", "state": "check-passed", "evidence": "run.log", "digest": "d" * 8},
        "d" * 8 + ":s2": {"step_id": "s2", "state": "waived-by-gate", "gate_ref": "stale", "digest": "d" * 8},
    }
    merged = validate_workbook_steps([{"step_id": "s3", "state": "pending"}], recorded, digest="d" * 8)
    assert merged["d" * 8 + ":s1"]["state"] == "check-passed"
    assert merged["d" * 8 + ":s2"]["state"] == "waived-by-gate"
    # Re-submitting a step at its recorded state re-attests (fresh + attempt).
    with pytest.raises(SwarmError):
        validate_workbook_steps([{"step_id": "s1", "state": "check-passed", "evidence": "run.log"}], recorded, digest="d" * 8)
    # F-78: creation directly into waived-by-gate is refused even with a gate envelope.
    gate = loop_contract._mint_gate_attestation("quality", "waive", "d" * 8 + ":s9", from_state="active", attempt=0)
    with pytest.raises(SwarmError):
        validate_workbook_steps(
            [{"step_id": "s9", "state": "waived-by-gate", "gate_ref": gate}], {}, digest="d" * 8)
