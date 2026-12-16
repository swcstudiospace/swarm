"""Scripted fake-model harness for the in-loop re-prompt state machine (`swarm.loop_guard`).

`ScriptedModel` stands in for the agent session at the one seam `run_agent_headless` has: it takes a prompt and
returns the session's final text. Each scripted turn is a list of actions. A `Call` goes through the REAL registry
(`swarm.tool_registry.call_tool`), so the run-log ledger the tool-use gate counts is written by the real code path, and
the reply the "agent" reads back is rendered in the format under test (`json`, or the XML TOOL_ENVELOPE) and parsed
again, so a field lost in the XML round trip is visible as a difference in what the agent learned. Nothing here calls a
model, sleeps or touches the network; the script is the only source of behaviour.

What this does NOT measure: how a live model reacts to either format. A live-model eval is separate and non-blocking.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, NamedTuple


class Say(NamedTuple):
    text: str


class Call(NamedTuple):
    name: str
    payload: dict[str, Any]


Action = Say | Call


def read_result(fmt: str, name: str, caller: str, result: dict[str, Any]) -> dict[str, Any]:
    """What an agent learns from one tool result in `fmt`: `{"ok", "state", "fields"}` (fields = everything but state)."""
    if fmt == "json":
        wire = json.loads(json.dumps(result, sort_keys=True))
        return {"ok": wire["state"] in ("SUCCESS", "PARTIAL_SUCCESS"), "state": wire["state"],
                "fields": {k: v for k, v in wire.items() if k != "state"}}
    from swarm.tool_envelope import parse_envelope, render_call_result

    env = parse_envelope(render_call_result(name, caller, result))
    body: dict[str, Any] = json.loads(env["result"]) if isinstance(env["result"], str) else {}
    error = env["error"] if isinstance(env["error"], dict) else None
    state = body.get("state") or (error or {}).get("code") or ""
    fields = {k: v for k, v in body.items() if k != "state"}
    if error and error.get("message") and "message" not in fields:
        fields["message"] = error["message"]
    return {"ok": env["status"] == "succeeded", "state": state, "fields": fields}


class ScriptedModel:
    """Replays `script`, one entry per turn; a turn past the end of the script is text-only (the stuck agent)."""

    def __init__(self, script: Sequence[Sequence[Action]], *, caller: str = "A05", fmt: str = "json") -> None:
        self._script = list(script)
        self.caller = caller
        self.fmt = fmt
        self.prompts: list[str] = []
        self.reads: list[dict[str, Any]] = []  # what the agent learned from each Call, in order
        self.first_turn_calls = 0

    def run_turn(self, prompt: str) -> tuple[str, dict[str, Any]]:
        from swarm.tool_registry import call_tool

        index = len(self.prompts)
        self.prompts.append(prompt)
        actions: Sequence[Action] = self._script[index] if index < len(self._script) else (Say("still no tool call"),)
        said = [f"turn {index + 1}"]
        for action in actions:
            if isinstance(action, Say):
                said.append(action.text)
                continue
            result = call_tool(action.name, self.caller, action.payload)
            self.reads.append(read_result(self.fmt, action.name, self.caller, result))
            if index == 0:
                self.first_turn_calls += 1
        return " | ".join(said), {}
