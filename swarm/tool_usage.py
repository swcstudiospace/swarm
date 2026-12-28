"""Tool-use enforcement: did the agent actually call its registry tools while it worked a task?

Evidence is the `swarm.tool.call` run-log ledger that `swarm.tool_registry.call_tool` already writes (tool, caller,
state; never a payload value). A call counts for a task when it
  * is a SUCCESS / PARTIAL_SUCCESS call by the task's agent,
  * names a tool the agent is permitted to call (`permitted_callers` in the registry),
  * belongs to the task's plan (same correlation id) and to this task (its task id, or no task id: an agent session
    does not inherit SWARM_TASK_ID, so most rows carry none), and
  * was written at or after the task's latest claim, so calls made before a rework loop do not satisfy the next one.

The gate is `SWARM_TOOL_USAGE_GATE=off|warn|on` (default `off`): `warn` evaluates and reports without blocking, `on`
turns a shortfall into a major `tool-not-used` intake finding (CHANGES_REQUESTED, then ESCALATED by the intake gate's
existing repeat rule). Run-log timestamps have one-second resolution, so a claim time is floored to the second.
"""
from __future__ import annotations

import calendar
import json
import os
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .gates import make_finding

__all__ = [
    "MODES",
    "POLICY_FILE",
    "evaluate",
    "gate_mode",
    "load_policy",
    "min_calls",
    "permitted_tools",
    "qualifying_calls",
    "required_tools_note",
]

MODES = ("off", "warn", "on")
POLICY_FILE = Path(os.environ.get("SWARM_TOOL_USAGE_POLICY", Path(__file__).with_name("tool_usage_policy.json")))
_OK = frozenset({"SUCCESS", "PARTIAL_SUCCESS"})


def gate_mode(env: Mapping[str, str] | None = None) -> str:
    """`off` (default), `warn` or `on`. `1`/`true`/`yes` mean `on`. An unknown value raises: a typo must not disable the gate."""
    raw = (env if env is not None else os.environ).get("SWARM_TOOL_USAGE_GATE", "").strip().lower()
    if raw in ("", "0", "false", "no"):
        return "off"
    if raw in ("1", "true", "yes"):
        return "on"
    if raw not in MODES:
        raise ValueError(f"invalid SWARM_TOOL_USAGE_GATE {raw!r} (expected off, warn or on)")
    return raw


def load_policy(path: Path | None = None) -> dict[str, Any]:
    policy: dict[str, Any] = json.loads(Path(path or POLICY_FILE).read_text(encoding="utf-8"))
    default = policy.get("default_min_calls")
    if not isinstance(default, int) or isinstance(default, bool) or default < 0:
        raise ValueError("tool usage policy: default_min_calls must be an integer >= 0")
    return policy


def min_calls(policy: Mapping[str, Any], agent_id: str, capability: str) -> int:
    """Calls required of `agent_id` for `capability`; 0 for an exempt agent."""
    if agent_id in (policy.get("exempt_agents") or []):
        return 0
    override = (policy.get("per_capability_min_calls") or {}).get(capability)
    if isinstance(override, int) and not isinstance(override, bool) and override >= 0:
        return override
    return int(policy["default_min_calls"])


def permitted_tools(data: Mapping[str, Any], agent_id: str) -> list[str]:
    """Registry tool names `agent_id` may call (own plus shared), sorted."""
    from .tool_registry import iter_entries

    names = {
        str(tool["name"])
        for _container, tool in iter_entries(dict(data))
        if isinstance(tool, dict) and tool.get("name") and agent_id in (tool.get("permitted_callers") or [])
    }
    return sorted(names)


def _epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def qualifying_calls(
    events: Iterable[Mapping[str, Any]],
    *,
    agent_id: str,
    correlation_id: str,
    task_id: str,
    permitted: Iterable[str],
    since: float,
    exclude: frozenset[str] = frozenset(),
) -> list[Mapping[str, Any]]:
    """The `swarm.tool.call` rows that count toward `task_id` (see the module docstring)."""
    allowed = frozenset(permitted)
    floor = float(int(since))

    def qualifies(ev: Mapping[str, Any]) -> bool:
        if ev.get("type") != "swarm.tool.call" or ev.get("correlation_id") != correlation_id:
            return False
        msg_id = ev.get("msg_id")
        if not msg_id or msg_id in exclude:  # unidentifiable rows cannot be spent on one task; excluded rows are spent
            return False
        if ev.get("task_id") not in (None, "", task_id):
            return False
        body = ev.get("payload")
        if not isinstance(body, dict) or body.get("caller") != agent_id or body.get("state") not in _OK:
            return False
        if body.get("tool") not in allowed:
            return False
        stamp = _epoch(ev.get("ts"))
        return stamp is not None and stamp >= floor

    return [ev for ev in events if qualifies(ev)]


def evaluate(
    *,
    agent_id: str,
    capability: str,
    task_id: str,
    correlation_id: str,
    since: float,
    events: Iterable[Mapping[str, Any]],
    permitted: Iterable[str],
    policy: Mapping[str, Any],
    exclude: frozenset[str] = frozenset(),
    spent: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Intake findings: empty when the agent made enough qualifying calls, else one major `tool-not-used` finding.

    A call is spent on one task only: `exclude` holds the `msg_id`s already spent elsewhere in the plan, and on success
    the `msg_id`s this task spent are appended to `spent` (when given) so the caller can record them."""
    needed = min_calls(policy, agent_id, capability)
    tools = sorted(set(permitted))
    if needed == 0 or not tools:
        # No permitted tools => exempt (F-2): the agent can never make a qualifying call, so do not set it up to fail.
        return []
    calls = qualifying_calls(
        events, agent_id=agent_id, correlation_id=correlation_id, task_id=task_id, permitted=tools, since=since,
        exclude=exclude,
    )
    seen = len(calls)
    if seen >= needed:
        if spent is not None:
            spent.extend(str(c["msg_id"]) for c in calls[:needed] if c.get("msg_id"))
        return []
    preview = ", ".join(tools[:8]) + (", ..." if len(tools) > 8 else "")
    return [
        make_finding(
            "TOOLUSE-001",
            "major",
            "tool-not-used",
            f"{agent_id} made {seen} qualifying registry tool call(s) on {task_id}; {needed} required. "
            f"Call your registry tools with swarm_tool_call (permitted: {preview or 'none'}) before reporting IN_REVIEW.",
        )
    ]


def required_tools_note(agent_id: str, capability: str, tools: Iterable[str], policy: Mapping[str, Any], mode: str = "on") -> str:
    """The assignment-prompt section naming the required tool calls; '' when the agent owes none.

    `mode` is the gate mode (`off`/`warn`/`on`); the consequence sentence matches it: `warn` reports but does not block.
    An agent with no permitted tools is exempt (evaluate() returns no finding), so no note is emitted for it either."""
    needed = min_calls(policy, agent_id, capability)
    names = sorted(set(tools))
    if needed == 0 or not names:
        # `not names` is exempt (F-2): the agent cannot make a qualifying call, so quiet is correct.
        return ""
    listed = ", ".join(names[:12]) + (", ..." if len(names) > 12 else "")
    consequence = (
        "A shortfall is reported but does not block IN_REVIEW.\n"
        if mode == "warn"
        else "A result with no recorded tool call is sent back for rework.\n"
    )
    return (
        "\n## Required tool use\n"
        f"Before reporting IN_REVIEW, make at least {needed} successful registry call(s) with `swarm_tool_call` "
        f"(find them with `swarm_catalog`). Your tools: {listed}. {consequence}"
    )
