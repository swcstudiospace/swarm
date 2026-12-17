"""Admission adapter that hands scheduler dispatches to gsd-server's swarm surface."""
from __future__ import annotations

import os
from typing import Any

from .errors import ErrorCode, SwarmError
from .gsd_server_client import GsdServerClient

__all__ = ["ENV_FLAG", "SKIP_CODES", "ServerDelegate", "admit_dispatch", "from_env"]

ENV_FLAG = "SWARM_SCHEDULER_DELEGATE"
SKIP_CODES: frozenset[ErrorCode] = frozenset({ErrorCode.E_CAPACITY, ErrorCode.E_TIMEOUT})


class ServerDelegate:
    """Thin admission and transition adapter over :class:`GsdServerClient`."""

    def __init__(self, client: GsdServerClient) -> None:
        self.client = client

    def check_ready(self) -> None:
        hs = self.client.health_status()
        swarm = hs.get("swarm")
        if not isinstance(swarm, dict) or swarm.get("dispatch") != "accepting":
            raise SwarmError(ErrorCode.E_DEP, f"gsd-server swarm surface is not accepting dispatches: {swarm!r}")
        r = self.client.readiness()
        if r.get("degraded"):
            raise SwarmError(ErrorCode.E_DEP, f"gsd-server is degraded: open circuits {r.get('open_circuits')!r}")

    def dispatch(self, task: dict[str, Any], agent: dict[str, Any]) -> dict[str, Any]:
        task_id = task["task_id"]
        payload: dict[str, Any] = {
            "task_id": task_id,
            "correlation_id": task["correlation_id"],
            "capability": task["capability"],
            "agent": str(task.get("agent_id") or agent["id"]),
            "title": str(task.get("title") or ""),
            "acceptance": list(task.get("acceptance") or []),
            "risk_class": str(task.get("risk_class") or "low"),
            "priority": str(task.get("priority") or "P2"),
        }
        try:
            return self.client.swarm_dispatch(payload)
        except SwarmError as exc:
            if exc.code is ErrorCode.E_INPUT and (
                exc.details.get("conflict") is True or exc.details.get("status") == 409
            ):
                existing = self.client.swarm_task(task_id)
                if not self._matches(existing, payload):
                    raise
                return {"task_id": task_id, "state": existing.get("state"), "existing": True}
            raise

    @staticmethod
    def _matches(existing: dict[str, Any], payload: dict[str, Any]) -> bool:
        pairs = [
            ("correlation_id", "correlation_id"),
            ("capability", "capability"),
            ("agent", "agent_id"),
            ("title", "title"),
            ("risk_class", "risk_class"),
            ("priority", "priority"),
            ("acceptance", "acceptance"),
        ]
        for payload_key, existing_key in pairs:
            if existing_key not in existing or existing[existing_key] is None:
                return False
            if existing[existing_key] != payload.get(payload_key):
                return False
        return True

    def transition(self, task_id: str, to_state: str, reason: str = "") -> dict[str, Any]:
        return self.client.swarm_transition(task_id, to_state, reason)

    def task(self, task_id: str) -> dict[str, Any]:
        return self.client.swarm_task(task_id)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, *, client: GsdServerClient | None = None) -> ServerDelegate | None:
        source: dict[str, str] = env if env is not None else dict(os.environ)
        flag = source.get(ENV_FLAG, "").strip().lower()
        if flag in ("", "off"):
            return None
        if flag == "gsd-server":
            resolved = client if client is not None else GsdServerClient.from_env(env)
            return cls(resolved)
        raise SwarmError(ErrorCode.E_INPUT, "SWARM_SCHEDULER_DELEGATE must be 'off' or 'gsd-server'")


def admit_dispatch(delegate: ServerDelegate, task: dict[str, Any], agent: dict[str, Any]) -> str | None:
    try:
        delegate.dispatch(task, agent)
    except SwarmError as exc:
        if exc.code in SKIP_CODES or exc.details.get("status") == 503:
            return f"delegate:{exc.code.value}"
        raise
    return None

def from_env(env: dict[str, str] | None = None, *, client: GsdServerClient | None = None) -> ServerDelegate | None:
    """Module-level resolver used by `scripts/swarm_run.py`: None when disabled, a delegate when enabled."""
    return ServerDelegate.from_env(env, client=client)
