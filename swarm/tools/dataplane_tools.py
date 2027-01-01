"""Registry tools over the data plane operations (`swarm.dataplane`): `shared_dp_read` and `shared_dp_write`.

Each takes `{op, args}`; the tables below are the per-operation argument contracts, so the registry entries (and the agent
prompts generated from them) do not carry one schema per operation.

The actor is the agent the registry authorized for the call (`current_caller`), never an argument or the environment,
and is never human: operations reserved for a human stay refused here, and the plane checks controller-only operations
against that principal. `merge.run` moves a git ref, outside the swarm state directory that WRITE tools are confined to,
so it is not offered.
"""
from __future__ import annotations

import json
from typing import Any

from swarm.dataplane.__main__ import plain, run_operation
from swarm.dataplane.core import CHARTS, Actor, Plane
from swarm.errors import ErrorCode, SwarmError
from swarm.paths import swarm_dir
from swarm.taskstore import TaskStore
from swarm.tool_registry import payload_errors
from swarm.tools.support import current_caller, respond, target_root

#: per operation: the required argument names and the schema of every argument it takes
_Arguments = tuple[tuple[str, ...], dict[str, dict[str, Any]]]

_ID = {"type": "string", "minLength": 1}
_TEXT = {"type": "string"}
_INT = {"type": "integer"}
_NUM = {"type": "number"}
_BOOL = {"type": "boolean"}
_OBJ = {"type": "object"}
_IDS = {"type": "array", "items": _ID}

#: READ_OPERATIONS write nothing: they never create the Task Store
READ_OPERATIONS: dict[str, _Arguments] = {
    "list": ((), {}),
    "chart.project": (("task_id",), {"task_id": _ID}),
    "phase.regions": (("phase_id",), {"phase_id": _ID}),
    "budget.get": (("run_id",), {"run_id": _ID}),
    "plan.revision": (("correlation_id",), {"correlation_id": _ID}),
    "quarantine.get": (("task_id",), {"task_id": _ID}),
    "replay.frame": (("session_id", "index"), {"session_id": _ID, "index": _INT}),
}
WRITE_OPERATIONS: dict[str, _Arguments] = {
    "chart.start": ((), {"min_transitions": _INT}),
    "chart.fold": ((), {}),
    "chart.replay": ((), {}),
    "chart.enable": ((), {}),
    "chart.send": (("task_id", "event", "revision"), {"task_id": _ID, "event": _ID, "revision": _INT}),
    "phase.hold": (("phase_id", "delivery_id"), {"phase_id": _ID, "delivery_id": _ID, "reason": _TEXT}),
    "phase.release": (("phase_id", "delivery_id"), {"phase_id": _ID, "delivery_id": _ID}),
    "phase.verdict": (("phase_id", "verdict", "correlation_id", "delivery_id"), {
        "phase_id": _ID,
        "verdict": _ID,
        "correlation_id": _ID,
        "delivery_id": _ID,
        "evidence_digest": _ID}),
    "pool.supervise": (("pool_id",), {"pool_id": _ID, "strategy": _ID, "max_restarts": _INT, "window_s": _NUM}),
    "pool.exit": (("pool_id", "child_id", "epoch", "ok"), {
        "pool_id": _ID,
        "child_id": _ID,
        "epoch": _INT,
        "ok": _BOOL,
        "result": _TEXT}),
    "pool.claim": (("pool_id", "child_id", "epoch"), {"pool_id": _ID, "child_id": _ID, "epoch": _INT}),
    "subagent.register": (("subagent_id", "session", "node_id"), {
        "subagent_id": _ID,
        "session": _ID,
        "node_id": _ID,
        "interval_s": _NUM,
        "grace_s": _NUM,
        "adopt_deadline_s": _NUM}),
    "subagent.heartbeat": (("subagent_id", "epoch"), {"subagent_id": _ID, "epoch": _INT}),
    "subagent.adopt": (("subagent_id", "session", "node_id", "expected_epoch"), {
        "subagent_id": _ID,
        "session": _ID,
        "node_id": _ID,
        "expected_epoch": _INT}),
    "subagent.result": (("subagent_id", "result", "epoch"), {"subagent_id": _ID, "result": _TEXT, "epoch": _INT}),
    "subagent.orphans": ((), {}),
    "snapshot.post": (("actor_id", "message"), {"actor_id": _ID, "message": _OBJ}),
    "snapshot.save": (("actor_id", "mailbox_seq", "pending_joins"), {
        "actor_id": _ID,
        "mailbox_seq": _INT,
        "pending_joins": _IDS,
        "chart_version": _INT,
        "timers": {"type": 'array', "items": {"type": 'array'}}}),
    "snapshot.restore": (("actor_id", "boot_id", "pool_id"), {"actor_id": _ID, "boot_id": _ID, "pool_id": _ID}),
    "lane.report": (("correlation_id", "capabilities"), {"correlation_id": _ID, "capabilities": _IDS}),
    "lane.offer": (("correlation_id",), {"correlation_id": _ID, "skew": _INT, "ttl_s": _NUM}),
    "lane.accept": (("key",), {"key": _ID}),
    "lane.commit": (("key",), {"key": _ID}),
    "bid.request": (("task_id",), {"task_id": _ID, "window_s": _NUM, "claim_within_s": _NUM}),
    "bid.submit": (("task_id",), {"task_id": _ID}),
    "bid.close": (("task_id",), {"task_id": _ID}),
    "realm.announce": (("realm", "at", "signature"), {"realm": _ID, "at": _INT, "signature": _ID}),
    "realm.offer": (("task_id", "realm", "workspace"), {
        "task_id": _ID,
        "realm": _ID,
        "workspace": _ID,
        "ack_within_s": _NUM,
        "deadline_s": _NUM}),
    "realm.accept": (("dispatch_id", "epoch", "signature"), {"dispatch_id": _ID, "epoch": _INT, "signature": _ID}),
    "realm.bind": (("dispatch_id", "epoch", "sandbox_id", "signature"), {
        "dispatch_id": _ID,
        "epoch": _INT,
        "sandbox_id": _ID,
        "signature": _ID}),
    "realm.return": (("dispatch_id", "epoch", "signature", "result"), {
        "dispatch_id": _ID,
        "epoch": _INT,
        "signature": _ID,
        "result": {"type": 'object', "additionalProperties": False, "required": ['workspace', 'summary', 'evidence'], "properties": {"workspace": _ID, "summary": _TEXT, "evidence": _IDS, "digest": _TEXT, "checks": _OBJ}}}),
    "budget.set": (("run_id", "limit"), {"run_id": _ID, "limit": _INT, "soft_fraction": _NUM}),
    "budget.settle": (("run_id", "key"), {"run_id": _ID, "key": _ID, "used": _INT}),
    "budget.release": (("run_id", "key"), {"run_id": _ID, "key": _ID}),
    "plan.amend": (("amendment_id", "correlation_id", "base_revision"), {
        "amendment_id": _ID,
        "correlation_id": _ID,
        "base_revision": _ID,
        "add": {"type": 'array', "items": {"type": 'object', "additionalProperties": False, "required": ['task_id', 'capability'], "properties": {"task_id": _ID, "capability": _ID, "title": _TEXT, "depends_on": _IDS}}},
        "remove": _IDS,
        "rewire": _OBJ}),
    "plan.rebase": (("amendment_id",), {"amendment_id": _ID}),
    "hedge.start": (("task_id", "agent_id", "worktree"), {"task_id": _ID, "agent_id": _ID, "worktree": _ID}),
    "hedge.passed": (("task_id", "attempt_id", "envelope"), {"task_id": _ID, "attempt_id": _ID, "envelope": _OBJ}),
    "hedge.failed": (("task_id", "attempt_id"), {"task_id": _ID, "attempt_id": _ID}),
    "hedge.ack": (("task_id", "attempt_id"), {"task_id": _ID, "attempt_id": _ID}),
    "quarantine.diagnose": (("task_id", "diagnosis"), {"task_id": _ID, "diagnosis": _ID}),
    "quarantine.release": (("task_id",), {"task_id": _ID}),
    "merge.enqueue": (("branch", "task_id"), {"branch": _ID, "task_id": _ID, "attempt_id": _ID}),
    "replay.assemble": (("run_id",), {"run_id": _ID}),
    "replay.open": (("session_id",), {"session_id": _ID}),
    "replay.release": (("session_id",), {"session_id": _ID}),
    "replay.fork": (("session_id", "index"), {"session_id": _ID, "index": _INT}),
}
_REFUSALS = {ErrorCode.E_POLICY: "UNAUTHORIZED", ErrorCode.E_DEP: "DEPENDENCY_UNAVAILABLE",
             ErrorCode.E_TIMEOUT: "TIMEOUT"}


def _invalid(field: str, message: str) -> dict[str, Any]:
    return {"state": "INVALID_INPUT", "field": field, "code": ErrorCode.E_INPUT.value, "message": message}


def _argument_error(operation: str, spec: _Arguments, args: dict[str, Any]) -> dict[str, Any] | None:
    required, properties = spec
    errors = payload_errors({"required": required, "additionalProperties": False, "properties": properties}, args)
    if not errors:
        return None
    field, message = errors[0]
    takes = ", ".join(f"{name} ({'required ' if name in required else ''}{schema['type']})"
                      for name, schema in properties.items())
    return _invalid(f"args.{field}", f"{message}; {operation} takes: {takes or 'no arguments'}")


def _perform(operation: str, caller: str, args: dict[str, Any]) -> object:
    if operation in READ_OPERATIONS and not (swarm_dir() / "tasks.db").is_file():
        if operation == "list":
            return {feature: [] for feature in CHARTS}
        raise SwarmError(ErrorCode.E_INPUT, "this workspace has no Task Store yet, so there is nothing to read")
    if operation == "merge.enqueue":
        args = {**args, "repo": str(target_root())}
    elif operation == "plan.amend":
        args = dict(args)  # the operation takes its node lists out of the mapping
    with TaskStore() as store:
        return run_operation(Plane(store), Actor(caller), operation, args)


def _call(target: str, operations: dict[str, _Arguments], payload: dict[str, Any]) -> dict[str, Any]:
    caller = current_caller()
    if not caller:
        return {"state": "UNAUTHORIZED", "target": target,
                "reason": "no authenticated caller: data plane tools run only through the registry"}
    operation = str(payload.get("op"))
    spec = operations.get(operation)
    if spec is None:
        return _invalid("op", f"op must be one of {', '.join(operations)}")
    args = payload.get("args", {})
    if not isinstance(args, dict):
        return _invalid("args", "args must be an object")
    invalid = _argument_error(operation, spec, args)
    if invalid:
        return invalid
    try:
        value = json.loads(json.dumps(_perform(operation, caller, args), default=plain))
    except SwarmError as exc:
        state = _REFUSALS.get(exc.code, "INVALID_INPUT")
        refusal = {"state": state, "code": exc.code.value, "message": str(exc)}
        if state == "UNAUTHORIZED":
            refusal.update(caller=caller, target=target, reason=str(exc))
        elif state == "INVALID_INPUT":
            refusal["field"] = "args"
        return refusal
    except (KeyError, TypeError, ValueError) as exc:
        return _invalid("args", f"bad arguments: {exc}")
    return {"state": "SUCCESS", "result": value if isinstance(value, dict) else {"value": value}}


def read(payload: dict[str, Any]) -> dict[str, Any]:
    return respond(payload, lambda: _call("shared_dp_read", READ_OPERATIONS, payload))


def write(payload: dict[str, Any]) -> dict[str, Any]:
    return respond(payload, lambda: _call("shared_dp_write", WRITE_OPERATIONS, payload))
