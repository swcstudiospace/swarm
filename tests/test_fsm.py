"""Unit tests for the minimal table-driven FSM guard (swarm/fsm.py).

Playbook: poteto-mode ``investigation``
(``skills/poteto-mode/playbooks/investigation.md``) — vectors below mirror
the allowed/declined pairs of ``.planning/graph-module/OMP-FSM-GRAPH.md``
§2.6, reduced to a fixture table owned by these tests.

SKIP gates/formatters; do NOT run cargo/pytest (orchestrator verifies).
"""

import pathlib

import pytest

from swarm.fsm import TransitionTable, allowed, is_terminal, require_legal

TABLE: TransitionTable = {
    "queued": frozenset({"ready", "cancelled", "skipped"}),
    "ready": frozenset({"running", "paused", "cancelled", "skipped"}),
    "running": frozenset({"paused", "succeeded", "failed", "cancelled", "timed_out"}),
    "paused": frozenset({"ready", "running", "cancelled", "skipped"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "timed_out": frozenset(),
    "skipped": frozenset(),
}

TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "skipped"}


@pytest.mark.parametrize(
    "frm,to",
    [
        ("queued", "ready"),
        ("queued", "cancelled"),
        ("ready", "running"),
        ("running", "paused"),
        ("paused", "ready"),
        ("paused", "running"),
        ("running", "succeeded"),
        ("running", "timed_out"),
        ("running", "failed"),
        ("ready", "skipped"),
    ],
)
def test_allowed_transition_passes(frm, to):
    assert allowed(TABLE, frm, to) is True
    assert require_legal(TABLE, frm, to) is None


@pytest.mark.parametrize(
    "frm,to",
    [
        ("queued", "running"),  # skip ready
        ("ready", "succeeded"),  # skip running
        ("succeeded", "ready"),  # backwards; retry is a fresh queued
        ("failed", "running"),
        ("cancelled", "queued"),
        ("timed_out", "ready"),
        ("skipped", "running"),
        ("paused", "succeeded"),
        ("running", "ready"),
        ("ready", "timed_out"),
    ],
)
def test_declined_transition_raises_naming_from_to_allowed(frm, to):
    assert allowed(TABLE, frm, to) is False
    with pytest.raises(ValueError) as excinfo:
        require_legal(TABLE, frm, to)
    message = str(excinfo.value)
    assert frm in message  # from-state named
    assert to in message  # to-state named
    assert "allowed=" in message  # allowed set named
    for state in TABLE[frm]:
        assert state in message


def test_declined_transition_names_custom_action():
    with pytest.raises(ValueError, match=r"illegal promotion:"):
        require_legal(TABLE, "queued", "running", what="promotion")


def test_unknown_state_fails_closed():
    assert allowed(TABLE, "no-such-state", "ready") is False
    assert allowed(TABLE, "queued", "no-such-state") is False
    with pytest.raises(ValueError) as excinfo:
        require_legal(TABLE, "no-such-state", "ready")
    message = str(excinfo.value)
    assert "no-such-state" in message
    assert "allowed=[]" in message


def test_terminal_states_documented_and_tested():
    documented = {state for state in TABLE if is_terminal(TABLE, state)}
    assert documented == TERMINAL
    for state in TERMINAL:
        for other in TABLE:
            assert allowed(TABLE, state, other) is False
        with pytest.raises(ValueError):
            require_legal(TABLE, state, "queued")
    assert is_terminal(TABLE, "queued") is False
    assert is_terminal(TABLE, "ready") is False
    assert is_terminal(TABLE, "running") is False
    assert is_terminal(TABLE, "paused") is False


def test_unknown_state_reports_terminal_fail_closed():
    assert is_terminal(TABLE, "no-such-state") is True


def test_module_is_pure_stdlib_without_side_effects():
    source = pathlib.Path(__file__).resolve().parent.parent.joinpath("swarm", "fsm.py").read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        assert not stripped.startswith("import swarm")
        assert not stripped.startswith("from swarm")
        assert not stripped.startswith("from .")
        assert not stripped.startswith("import .")
