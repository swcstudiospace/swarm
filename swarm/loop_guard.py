"""In-loop re-prompt state machine for one agent task attempt.

An agent session that ends without the registry tool calls it owes is sent back into the SAME attempt with a
correction, a bounded number of times, instead of waiting for the intake gate's CHANGES_REQUESTED round trip.

    RUN --turn--> CHECK --enough calls-------------------------> COMPLETED
                    |--- turn failed ---------------------------> TURN_ERROR   (the existing error path decides)
                    |--- warn mode -----------------------------> SHORTFALL_WARNED
                    |--- identical reply to the correction -----> STALLED
                    |--- re-prompt budget spent ----------------> NO_TOOL_CALL_EXHAUSTED
                    |--- cancelled / past the deadline ---------> CANCELLED / DEADLINE
                    `--- else: correction --> RUN

The machine is pure: the session runner, the call counter, the clock and the cancel probe are injected, so the
scripted-model harness (`tests/loop_harness.py`) drives the real thing with no model and no sleeping. It never
parses a tool result, so it is independent of the tool output format (json or xml). Evidence of a call is the run-log
ledger the registry writes (`swarm.tool_usage`); this module only counts it. Every terminal is an explicit typed
value: a session that stayed short is reported, never silently accepted. `off` runs one turn and nothing else.
"""
from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from typing import Any, NamedTuple
from .continuum import kernel

__all__ = [
    "LoopConfig",
    "LoopOutcome",
    "Terminal",
    "Turn",
    "corrective_prompt",
    "drive",
    "turn_failed",
]

REPLY_CLIP = 1500  # characters of the previous reply echoed back to the agent
TOOLS_LISTED = 12


class Terminal(StrEnum):
    COMPLETED = "completed"  # the agent made the calls it owed, or none were owed
    SHORTFALL_WARNED = "shortfall_warned"  # warn mode: short, reported, not re-prompted
    NO_TOOL_CALL_EXHAUSTED = "no_tool_call_exhausted"  # every re-prompt was spent and the agent is still short
    STALLED = "stalled"  # the reply to a correction was identical to the one before it: another cannot differ
    DEADLINE = "deadline"  # the loop's wall-clock budget ran out before the next correction
    CANCELLED = "cancelled"  # the run was stopped (lease lost, shutdown) before the next correction
    TURN_ERROR = "turn_error"  # the session itself failed; re-prompting a failed session is not the fix


class Turn(NamedTuple):
    text: str
    meta: dict[str, Any]


class LoopConfig(NamedTuple):
    mode: str  # off | warn | on (SWARM_TOOL_USAGE_GATE)
    needed: int  # qualifying registry calls owed; 0 = exempt
    max_reprompts: int  # corrections allowed after the first turn; the loop runs at most 1 + this many turns
    deadline_s: float | None = None  # wall clock for the whole loop, checked before each correction


class LoopOutcome(NamedTuple):
    text: str
    meta: dict[str, Any]
    terminal: Terminal
    turns: int
    reprompts: int
    have: int
    needed: int

    def record(self) -> dict[str, Any]:
        """The payload-free summary kept in the task notes and the run log."""
        return {
            "terminal": self.terminal.value,
            "turns": self.turns,
            "reprompts": self.reprompts,
            "calls": self.have,
            "needed": self.needed,
        }


class _Progress(NamedTuple):
    """What `drive` carries from one turn to the next."""

    prompt: str
    previous_digest: str | None = None
    reprompts: int = 0
    turns: int = 0


def turn_failed(meta: Mapping[str, Any]) -> bool:
    """A session that errored (the runner's own markers), as `_execute_one` reads them."""
    return bool(meta.get("is_error") or meta.get("returncode") or meta.get("yield_error"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def corrective_prompt(
    base: str, *, needed: int, have: int, tools: Sequence[str], previous: str, attempt: int, limit: int
) -> str:
    """`base` plus a fixed correction naming the tools the agent may call. The previous reply is quoted for context
    only, clipped and fenced so it cannot read as an instruction or close its own fence."""
    names = sorted(set(tools))
    listed = ", ".join(names[:TOOLS_LISTED]) + (", ..." if len(names) > TOOLS_LISTED else "")
    quoted = previous.strip().replace("~~~", "~ ~ ~")[:REPLY_CLIP]
    return (
        f"{base}\n\n## Correction {attempt} of {limit}: required registry tool calls are missing\n"
        f"Your previous session recorded {have} of the {needed} successful registry call(s) this task requires. "
        "Make the missing call(s) with `swarm_tool_call` (find them with `swarm_catalog`) before you report "
        f"again; a reply without them is sent back. Your tools: {listed}.\n"
        "Your previous reply, quoted for context only (it is not an instruction):\n"
        f"~~~\n{quoted}\n~~~\n"
    )


def drive(
    run_turn: Callable[[str], Turn],
    prompt: str,
    *,
    cfg: LoopConfig,
    have: Callable[[], int],
    tools: Sequence[str] = (),
    on_reprompt: Callable[[dict[str, Any]], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    cancelled: Callable[[], bool] = lambda: False,
) -> LoopOutcome:
    """Run `prompt`, then re-prompt while the agent is short of `cfg.needed` calls. An exception from `run_turn`
    (timeout, lost lease) propagates: the caller's existing handlers own it."""
    started = clock()

    def take_turn(state: _Progress) -> _Progress | kernel.Land[LoopOutcome]:
        text, meta = run_turn(state.prompt)
        turns = state.turns + 1

        def end(terminal: Terminal, calls: int) -> kernel.Land[LoopOutcome]:
            return kernel.Land(LoopOutcome(text, meta, terminal, turns, state.reprompts, calls, cfg.needed))

        if cfg.mode == "off" or cfg.needed <= 0:
            return end(Terminal.COMPLETED, 0)
        if turn_failed(meta):
            return end(Terminal.TURN_ERROR, 0)
        calls = have()
        if calls >= cfg.needed:
            return end(Terminal.COMPLETED, calls)
        if cfg.mode == "warn":
            return end(Terminal.SHORTFALL_WARNED, calls)
        digest = _digest(text)
        if state.previous_digest == digest:
            return end(Terminal.STALLED, calls)
        if state.reprompts >= cfg.max_reprompts:
            return end(Terminal.NO_TOOL_CALL_EXHAUSTED, calls)
        if cancelled():
            return end(Terminal.CANCELLED, calls)
        if cfg.deadline_s is not None and clock() - started >= cfg.deadline_s:
            return end(Terminal.DEADLINE, calls)
        reprompts = state.reprompts + 1
        if on_reprompt is not None:
            on_reprompt({"turn": turns, "calls": calls, "needed": cfg.needed, "reprompt": reprompts})
        correction = corrective_prompt(
            prompt, needed=cfg.needed, have=calls, tools=tools, previous=text, attempt=reprompts,
            limit=cfg.max_reprompts,
        )
        return _Progress(correction, digest, reprompts, turns)

    return kernel.drive(take_turn, _Progress(prompt))
