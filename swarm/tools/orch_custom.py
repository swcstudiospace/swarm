"""A01-only WRITE adapter for strictly typed, inline canonical custom-task planning.

This operation only plans tasks in the workspace's Task Store. It neither dispatches
work nor grants an assignment, lease, gate verdict, shell command or filesystem path.
"""
from __future__ import annotations

from argparse import Namespace

from swarm.errors import ErrorCode, SwarmError
from swarm.script_base import Ctx
from swarm.tools.support import current_caller, respond, script, target_root


def plan_custom(payload: dict) -> dict:
    """Invoke the canonical planner in memory, with authority supplied only by the registry."""
    if current_caller() != "A01":
        return {"state": "UNAUTHORIZED", "target": "orch_plan_custom",
                "reason": "custom planning requires the registry-authorized A01 caller"}
    try:
        planner = script("orch_plan")
        planner.validate_custom_input(payload)

        def work() -> dict:
            args = Namespace(
                brief=None, brief_text=payload["brief"], pattern="custom", plan=None,
                slices=None, slices_json=None, graph_id=None,
                risk_class=payload["risk_class"], priority=payload.get("priority", "P2"),
                prefix=payload.get("prefix"), acceptance=payload.get("acceptance", []),
            )
            ctx = Ctx(agent_id="A01", script="orch_plan", task_id=None,
                      correlation_id=payload["correlation_id"], dry_run=False, root=target_root())
            result = planner.run(args, ctx, custom_plan={"tasks": payload["tasks"]})
            return {**result, "state": "SUCCESS"}

        return respond(payload, work)
    except SwarmError as exc:
        states = {ErrorCode.E_INPUT: "INVALID_INPUT", ErrorCode.E_CONTRACT: "INVALID_INPUT",
                  ErrorCode.E_POLICY: "UNAUTHORIZED", ErrorCode.E_TIMEOUT: "TIMEOUT"}
        error = {"state": states.get(exc.code, "DEPENDENCY_UNAVAILABLE"),
                 "error_code": exc.code.value, "message": str(exc)}
        if "field" in exc.details:
            error["field"] = exc.details["field"]
        return error
