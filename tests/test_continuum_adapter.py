"""Unit tests for the Swarm continuum adapter mapping tables.

Pure-python: no plane, no bridge. Covers the shared contract's
state_map for every Swarm stage/verdict/hold value, the phase and task
event planners, node identity sanitising, and loud refusal of unknown
values.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from swarm import continuum_adapter as adapter
from swarm.scheduler_ports import (
    HOLD_TRANSITIONS,
    LEGAL_TRANSITIONS,
    STAGE_TRANSITIONS,
    VERDICT_TRANSITIONS,
    HoldKind,
    PhaseVerdict,
    WorkflowStage,
)

REPO = Path(adapter.__file__).resolve().parent.parent
CONTRACT = json.loads(
    (Path(adapter.__file__).parent / "gspl_continuum_contract.json")
    .read_text(encoding="utf-8"))


def row(stage, **kw):
    base = {"phase_id": "9.1", "stage": stage, "correlation_id": "corr-1",
            "holds": [], "awaiting": None, "debt": [], "evidence": {}}
    base.update(kw)
    return base


# --- contract coverage ----------------------------------------------------

def test_contract_state_map_matches_adapter_for_swarm_values():
    swarm_values = (
        {stage.value for stage in WorkflowStage}
        | {verdict.value for verdict in PhaseVerdict}
        | {kind.value for kind in HoldKind}
        | {to for _, to in LEGAL_TRANSITIONS}
        | {frm for frm, _ in LEGAL_TRANSITIONS}
    )
    # 'unverified' is a verdict, never a stage: VERDICT_TO_PHASE_STATE
    # parks it at stage 'verification', and the contract state_map has
    # no entry for it. It is the one verdict value with no stage map.
    swarm_values.discard("unverified")
    assert "unverified" not in CONTRACT["state_map"]
    for value in swarm_values:
        assert value in adapter.STATE_MAP, f"{value} unmapped"
        if value in CONTRACT["state_map"]:
            assert adapter.STATE_MAP[value] == CONTRACT["state_map"][value], \
                f"{value}: adapter {adapter.STATE_MAP[value]} != " \
                f"contract {CONTRACT['state_map'][value]}"


def test_every_legal_transition_endpoint_is_mapped():
    for table in (STAGE_TRANSITIONS, VERDICT_TRANSITIONS, HOLD_TRANSITIONS):
        for frm, to in table:
            assert adapter.kernel_state_for(frm)
            assert adapter.kernel_state_for(to)


def test_unknown_phase_value_refused_loudly():
    with pytest.raises(ValueError):
        adapter.kernel_state_for("bogus_stage")
    with pytest.raises(ValueError):
        adapter.next_phase_event("active", row("bogus"), row("executing"))
    with pytest.raises(ValueError):
        adapter.next_phase_event("active", row("executing"), row("bogus"))


def test_unknown_task_state_refused_loudly():
    with pytest.raises(ValueError):
        adapter.task_kernel_state_for("BOGUS")
    with pytest.raises(ValueError):
        adapter.next_task_event("active", {"state": "BOGUS"},
                                {"state": "DONE"})


# --- node identity -----------------------------------------------------------

def test_phase_node_identity_and_sanitising():
    assert adapter.phase_node_id("corr.1 x", "14.4") == \
        "swarm-phases-corr-1-x/phase-14-4"
    assert adapter.task_node_id("corr 2", "T.7") == \
        "swarm-tasks-corr-2/task-T-7"
    assert adapter.sanitise("a.b c\td") == "a-b-c-d"


# --- phase planner -------------------------------------------------------------

def test_fresh_phase_discussing_activates():
    step = adapter.next_phase_event("proposed", row("undiscussed"),
                                    row("discussing"))
    assert step["event"]["type"] == "ACTIVATE"


def test_intra_active_is_documented_noop():
    step = adapter.next_phase_event("active", row("executing"),
                                    row("verification"))
    assert step["done"] and "intra-active" in step["why"]


def test_human_needed_gates_with_awaiting_question():
    step = adapter.next_phase_event(
        "active", row("discussing"),
        row("human_needed", awaiting={"kind": "user_ruling",
                                      "detail": "pick one"}))
    assert step["event"] == {"type": "GATE", "question": "user_ruling: pick one"}


def test_human_needed_exit_is_gate_approve():
    step = adapter.next_phase_event("gated", row("human_needed"),
                                    row("verification"))
    assert step["event"]["type"] == "GATE_APPROVE"


def test_passed_lands_only_from_active():
    assert adapter.next_phase_event("active", row("verification"),
                                    row("passed"))["land"] is True
    step = adapter.next_phase_event("proposed", row("undiscussed"),
                                    row("passed"))
    assert step["event"]["type"] == "ACTIVATE"  # activation comes first


def test_blocked_hold_entry_blocks_from_current_state():
    for k in ("active", "gated"):
        step = adapter.next_phase_event(k, row("executing"),
                                        row("blocked_hold"))
        assert step["event"]["type"] == "BLOCK"


def test_hold_exit_resumes():
    step = adapter.next_phase_event("held", row("blocked_hold"),
                                    row("verification"))
    assert step["event"]["type"] == "RESUME"


def test_gaps_found_hold_reasons():
    step = adapter.next_phase_event("active", row("verification"),
                                    row("gaps_found"))
    assert step["event"] == {"type": "HOLD", "reason": "rework: gaps_found"}
    step = adapter.next_phase_event("active", row("executing"),
                                    row("gaps_found"))
    assert step["event"] == {"type": "HOLD", "reason": "verdict: gaps_found"}
    step = adapter.next_phase_event("active", row("executing"),
                                    row("failed"))
    assert step["event"] == {"type": "HOLD", "reason": "verdict: failed"}


def test_gaps_or_failed_from_human_needed_is_gate_reject():
    for target in ("gaps_found", "failed"):
        step = adapter.next_phase_event("gated", row("human_needed"),
                                        row(target))
        assert step["event"]["type"] == "GATE_REJECT"


def test_rework_reentry_is_repropose_then_activate():
    step = adapter.next_phase_event("held", row("gaps_found"),
                                    row("verification"))
    assert step["event"]["type"] == "REPROPOSE"
    step = adapter.next_phase_event("proposed", row("gaps_found"),
                                    row("verification"))
    assert step["event"]["type"] == "ACTIVATE"
    step = adapter.next_phase_event("held", row("failed"), row("executing"))
    assert step["event"]["type"] == "REPROPOSE"


def test_holds_list_changes():
    frm = row("executing")
    to = row("executing", holds=[{"kind": "blocked_hold"}])
    assert adapter.holds_change_events("active", frm, to) == \
        [{"type": "BLOCK", "reason": "hold added: blocked_hold"}]
    to = row("executing", holds=[{"kind": "paused_user_choice"}])
    assert adapter.holds_change_events("active", frm, to) == \
        [{"type": "HOLD", "reason": "hold added: paused_user_choice"}]
    frm = row("executing", holds=[{"kind": "held"}])
    assert adapter.holds_change_events("held", frm, row("executing")) == \
        [{"type": "RESUME"}]
    assert adapter.holds_change_events("active", frm, row("executing")) == []


# --- task planner --------------------------------------------------------------

def trow(state, **kw):
    base = {"task_id": "T1", "state": state, "correlation_id": "corr-1",
            "notes_json": {}}
    base.update(kw)
    return base


def test_task_activation_and_review_noop():
    step = adapter.next_task_event("proposed", trow("PLANNED"),
                                   trow("CLAIMED"))
    assert step["event"]["type"] == "ACTIVATE"
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("IN_REVIEW"))
    assert step["done"] and "IN_REVIEW" in step["why"]


def test_task_rework_cycle():
    step = adapter.next_task_event("active", trow("IN_REVIEW"),
                                   trow("CHANGES_REQUESTED"))
    assert step["event"] == {"type": "HOLD", "reason": "rework"}
    step = adapter.next_task_event("held", trow("CHANGES_REQUESTED"),
                                   trow("IN_PROGRESS"))
    assert step["event"]["type"] == "REPROPOSE"
    step = adapter.next_task_event("proposed", trow("CHANGES_REQUESTED"),
                                   trow("IN_PROGRESS"))
    assert step["event"]["type"] == "ACTIVATE"


def test_task_gate_block_and_hold_reasons():
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("ESCALATED"), reason="needs a human")
    assert step["event"] == {"type": "GATE", "question": "needs a human"}
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("BLOCKED"))
    assert step["event"]["type"] == "BLOCK"
    for target in ("FAILED", "RETRY", "CANCELLED"):
        step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                       trow(target))
        assert step["event"] == {"type": "HOLD", "reason": target}


def test_task_landings_need_active():
    assert adapter.next_task_event("active", trow("IN_REVIEW"),
                                   trow("APPROVED"))["land"] is True
    assert adapter.next_task_event("active", trow("APPROVED"),
                                   trow("DONE"))["land"] is True
    step = adapter.next_task_event("landed", trow("APPROVED"), trow("DONE"))
    assert step["done"]  # DONE after APPROVED: already landed, no-op


# --- opt-in ----------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "0"])
def test_mirroring_is_off_unless_enabled(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SWARM_CONTINUUM_MIRROR", raising=False)
    else:
        monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", value)
    assert adapter.mirror_phase_transition(
        None, row("undiscussed"), row("discussing")) == \
        {"mirrored": False, "disabled": True}
    assert adapter.mirror_task_transition(
        trow("CREATED"), trow("CLAIMED")) == \
        {"mirrored": False, "disabled": True}
    assert adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"}) == \
        {"mirrored": False, "disabled": True}


@pytest.mark.skipif(
    shutil.which("node") is None
    or subprocess.run(["node", "-e", "require.resolve('xstate')"], cwd=REPO,
                      capture_output=True).returncode != 0,
    reason="needs node with the optional xstate dependency installed")
def test_enabled_mirror_keeps_the_password_off_argv_and_quotes_literals(monkeypatch, tmp_path):
    argv_log = tmp_path / "argv.log"
    stubs = {"bendsql": f"printf '%s\\n' \"$*\" >> '{argv_log}'", "python": "echo seq=1"}
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "pass").write_text("pw-only-in-env")
    for key, value in {
        "SWARM_CONTINUUM_MIRROR": "1",
        "CONTINUUM_BENDSQL": str(tmp_path / "bendsql"),
        "CONTINUUM_PYTHON": str(tmp_path / "python"),
        "CONTINUUM_PASS_FILE": str(tmp_path / "pass"),
    }.items():
        monkeypatch.setenv(key, value)
    result = adapter.drive_event("g/o'brien\\", "t", "o", {"type": "ACTIVATE", "at": "2026-01-01\u0000"})
    assert result["mirrored"] is True and result["state"] == "active"
    argv = argv_log.read_text()
    assert "pw-only-in-env" not in argv
    # The quote is doubled and the trailing backslash escaped, so the literal stays closed.
    assert "'g/o''brien\\\\'" in argv
