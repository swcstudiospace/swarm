"""Registry tools over the data plane operations (`swarm.dataplane`), one `shared_dp_<operation>` per operation.

The actor is the agent the registry authorized for the call (`current_caller`), never an argument or the environment,
and is never human: operations reserved for a human stay refused here. `merge.run` moves a git ref, outside the swarm
state directory that WRITE tools are confined to, so it has no tool.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from swarm.dataplane.__main__ import plain, run_operation
from swarm.dataplane.core import CHARTS, Actor, Plane
from swarm.errors import ErrorCode, SwarmError
from swarm.paths import swarm_dir
from swarm.taskstore import TaskStore
from swarm.tools.support import current_caller, respond, target_root

OPERATIONS = (
    "list",
    "chart.start", "chart.fold", "chart.replay", "chart.enable", "chart.send", "chart.project",
    "phase.hold", "phase.release", "phase.verdict", "phase.regions",
    "pool.supervise", "pool.exit", "pool.claim",
    "subagent.register", "subagent.heartbeat", "subagent.adopt", "subagent.result", "subagent.orphans",
    "snapshot.post", "snapshot.save", "snapshot.restore",
    "lane.report", "lane.offer", "lane.accept", "lane.commit",
    "bid.request", "bid.submit", "bid.close",
    "realm.announce", "realm.offer", "realm.accept", "realm.bind", "realm.return",
    "budget.set", "budget.get", "budget.settle", "budget.release",
    "plan.amend", "plan.rebase", "plan.revision",
    "hedge.start", "hedge.passed", "hedge.failed", "hedge.ack",
    "quarantine.diagnose", "quarantine.release", "quarantine.get",
    "merge.enqueue",
    "replay.assemble", "replay.open", "replay.frame", "replay.release", "replay.fork",
)
#: operations that write nothing: they never create the Task Store
_READS = frozenset({"list", "chart.project", "phase.regions", "budget.get", "plan.revision", "quarantine.get",
                    "replay.frame"})
_REFUSALS = {ErrorCode.E_POLICY: "UNAUTHORIZED", ErrorCode.E_DEP: "DEPENDENCY_UNAVAILABLE",
             ErrorCode.E_TIMEOUT: "TIMEOUT"}


def _arguments(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    args = {key: value for key, value in payload.items() if key != "probe"}
    if operation == "merge.enqueue":
        args["repo"] = str(target_root())
    return args


def _perform(operation: str, caller: str, payload: dict[str, Any]) -> object:
    args = _arguments(operation, payload)
    if operation in _READS and not (swarm_dir() / "tasks.db").is_file():
        if operation == "list":
            return {feature: [] for feature in CHARTS}
        raise SwarmError(ErrorCode.E_INPUT, "this workspace has no Task Store yet, so there is nothing to read")
    with TaskStore() as store:
        return run_operation(Plane(store), Actor(caller), operation, args)


def _call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    target = f"shared_dp_{operation.replace('.', '_')}"
    caller = current_caller()
    if not caller:
        return {"state": "UNAUTHORIZED", "target": target,
                "reason": "no authenticated caller: data plane tools run only through the registry"}
    try:
        value = json.loads(json.dumps(_perform(operation, caller, payload), default=plain))
    except SwarmError as exc:
        state = _REFUSALS.get(exc.code, "INVALID_INPUT")
        refusal = {"state": state, "code": exc.code.value, "message": str(exc)}
        if state == "UNAUTHORIZED":
            refusal.update(caller=caller, target=target, reason=str(exc))
        elif state == "INVALID_INPUT":
            refusal["field"] = "arguments"
        return refusal
    except (KeyError, TypeError, ValueError) as exc:
        return {"state": "INVALID_INPUT", "field": "arguments", "code": ErrorCode.E_INPUT.value,
                "message": f"bad arguments: {exc}"}
    return {"state": "SUCCESS", "result": value if isinstance(value, dict) else {"value": value}}


def _handler(operation: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def handle(payload: dict[str, Any]) -> dict[str, Any]:
        return respond(payload, lambda: _call(operation, payload))

    handle.__name__ = operation.replace(".", "_")
    return handle


# one function per operation (`swarm.tools.dataplane_tools:chart_start`): the registry serialises calls per function
globals().update({operation.replace(".", "_"): _handler(operation) for operation in OPERATIONS if operation != "list"})
# `list` would shadow the builtin
list_records = _handler("list")
