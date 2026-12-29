"""The run and stage charts are the transition data: the Python tables say the same, and the stage moves are moves the
vendored Continuum phase machine can make."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from swarm import continuum_adapter as adapter
from swarm import lifecycle, scheduler_ports

REPO = Path(__file__).resolve().parent.parent
CONTINUUM = REPO / "swarm" / "continuum"

# Replays each line's event list on a fresh actor and answers with the state it rests in.
REPLAY_JS = """
import { createInterface } from "node:readline";
import { createActor } from "xstate";
const { phaseStateMachine } = await import(process.argv[1]);
for await (const line of createInterface({ input: process.stdin })) {
  const actor = createActor(phaseStateMachine, { input: { nodeId: "n", title: "t", owner: "o" } }).start();
  for (const event of JSON.parse(line)) actor.send(event);
  console.log(actor.getSnapshot().value);
}
"""

# How a node comes to rest in each kernel state a move can start from.
SEEDS = {
    "proposed": [],
    "active": [{"type": "ACTIVATE"}],
    "gated": [{"type": "ACTIVATE"}, {"type": "GATE", "question": "q"}],
    "held": [{"type": "ACTIVATE"}, {"type": "HOLD", "reason": "r"}],
}


def chart(name):
    return json.loads((CONTINUUM / "charts" / f"{name}.chart.json").read_text(encoding="utf-8"))


# Independent literal expectations: deliberately NOT derived from the chart
# files or from lifecycle.TRANSITIONS / scheduler_ports.LEGAL_TRANSITIONS
# (both are built from the charts), so a wrong chart edit fails here.
EXPECTED_RUN_TRANSITIONS = {
    "waiting": {"cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed",
                "await_dependency": "waiting_dependency", "await_input": "waiting_input",
                "await_realm": "waiting_realm", "await_foreign": "waiting_foreign",
                "await_bus": "waiting_bus", "await_plane": "waiting_plane"},
    "waiting_dependency": {"deps_satisfied": "queued", "cancel": "cancelled",
                           "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "waiting_input": {"input_received": "running", "cancel": "cancelled",
                      "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "waiting_realm": {"realm_resolved": "running", "cancel": "cancelled",
                      "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "waiting_foreign": {"foreign_resolved": "running", "cancel": "cancelled",
                        "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "waiting_bus": {"bus_resolved": "running", "cancel": "cancelled",
                    "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "waiting_plane": {"plane_resolved": "running", "cancel": "cancelled",
                      "deadline_exceeded": "timed_out", "finish_error": "failed"},
    "queued": {"slot_acquired": "starting", "cancel": "cancelled", "deadline_exceeded": "timed_out"},
    "starting": {"process_started": "running", "finish_error": "failed",
                 "cancel": "cancelled", "deadline_exceeded": "timed_out"},
    "running": {"begin_handoff": "handing_off", "finish_ok": "completed", "finish_error": "failed",
                "cancel": "cancelled", "deadline_exceeded": "timed_out",
                "await_dependency": "waiting_dependency", "await_input": "waiting_input",
                "await_realm": "waiting_realm", "await_foreign": "waiting_foreign",
                "await_bus": "waiting_bus", "await_plane": "waiting_plane"},
    "handing_off": {"handoff_done": "completed", "finish_error": "failed",
                    "cancel": "cancelled", "deadline_exceeded": "timed_out"},
    "completed": {}, "failed": {}, "cancelled": {}, "timed_out": {},
}

EXPECTED_STAGE_TRANSITIONS = {
    "undiscussed": ["discussing", "gaps_found", "human_needed", "blocked_hold"],
    "discussing": ["discussed", "gaps_found", "human_needed", "blocked_hold"],
    "discussed": ["planning", "gaps_found", "human_needed", "blocked_hold"],
    "planning": ["planned", "gaps_found", "human_needed", "blocked_hold"],
    "planned": ["executing", "gaps_found", "human_needed", "blocked_hold"],
    "executing": ["verification", "gaps_found", "human_needed", "blocked_hold"],
    "verification": ["passed", "passed_with_recorded_debt", "gaps_found", "human_needed", "blocked_hold"],
    "done-hold": ["gaps_found", "human_needed", "blocked_hold"],
    "passed": [], "passed_with_recorded_debt": [],
    "gaps_found": ["verification", "human_needed", "blocked_hold"],
    "human_needed": ["verification", "blocked_hold"],
    "failed": ["executing", "gaps_found", "human_needed", "blocked_hold"],
    "blocked_hold": ["verification"],
}


def test_run_chart_matches_lifecycle_table():
    transitions = chart("run")["transitions"]
    assert transitions == EXPECTED_RUN_TRANSITIONS
    assert {(source.value, event.value, target.value) for (source, event), target in lifecycle.TRANSITIONS.items()} \
        == {(source, event, target) for source, row in EXPECTED_RUN_TRANSITIONS.items()
            for event, target in row.items()}


def test_stage_chart_matches_scheduler_tables():
    assert chart("stage")["transitions"] == EXPECTED_STAGE_TRANSITIONS
    pairs = {(source, target) for source, row in EXPECTED_STAGE_TRANSITIONS.items() for target in row}
    assert pairs == scheduler_ports.LEGAL_TRANSITIONS
    # Every move lands in exactly one of the three namespace tables.
    assert len(pairs) == sum(map(len, (scheduler_ports.STAGE_TRANSITIONS, scheduler_ports.VERDICT_TRANSITIONS,
                                       scheduler_ports.HOLD_TRANSITIONS)))


def test_every_stage_move_is_reachable_on_the_phase_machine():
    node = shutil.which("node")
    if node is None or subprocess.run([node, "--input-type=module", "-e", 'import "xstate";'],
                                      cwd=REPO, capture_output=True, timeout=30).returncode:
        pytest.skip("node with xstate is not installed")
    machine = (CONTINUUM / "phase-state.machine.mjs").as_uri()
    with subprocess.Popen([node, "--input-type=module", "-e", REPLAY_JS, machine], cwd=REPO,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as replay:

        def state_after(events):
            replay.stdin.write(json.dumps(events) + "\n")
            replay.stdin.flush()
            return replay.stdout.readline().strip()

        for source, target in sorted(scheduler_ports.LEGAL_TRANSITIONS):
            events = list(SEEDS[adapter.kernel_state_for(source)])
            state = state_after(events)
            assert state == adapter.kernel_state_for(source)
            for _ in range(6):
                step = adapter.next_phase_event(state, {"stage": source}, {"stage": target})
                if step.get("done"):
                    break
                events.append({"type": "LAND", "evidenceRef": "ledger://e"} if step.get("land") else step["event"])
                state = state_after(events)
                if state == "landed":
                    break
            assert state == adapter.kernel_state_for(target), (source, target, events)
        replay.stdin.close()
