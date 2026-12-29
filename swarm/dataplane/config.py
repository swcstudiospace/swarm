"""What the data plane does automatically. Everything is off unless named in the environment."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from ..errors import ErrorCode, SwarmError

REMOTE_ENV = "SWARM_DATAPLANE_REMOTE"
TRIGGERS_ENV = "SWARM_DATAPLANE_TRIGGERS"
STATECHART_ENV = "SWARM_STATECHART"
REMOTE = frozenset({"export", "events", "priorgraph", "hitl", "contract", "runroot", "handover", "regions", "fairshare"})
TRIGGERS = frozenset({"pools", "lanes", "bids", "hedge", "subagents", "merge", "quarantine"})
REALM_KEY_PREFIX = "SWARM_REALM_KEY_"
OPERATOR_KEY_ENV = "SWARM_OPERATOR_KEY"


def controller_secret(name: str) -> bool:
    """Data plane credentials only the controller or the operator holds: no agent session inherits one."""
    return name.startswith(REALM_KEY_PREFIX) or name == OPERATOR_KEY_ENV


@dataclass(frozen=True)
class Settings:
    remote: frozenset[str] = frozenset()
    triggers: frozenset[str] = frozenset()
    host: str = ""
    hitl_store: str = ""
    hitl_approver: str = ""
    merge_base: str = ""
    merge_gate: str = ""

    def __bool__(self) -> bool:
        return bool(self.remote or self.triggers)


def _names(env: Mapping[str, str], name: str, known: frozenset[str]) -> frozenset[str]:
    chosen = frozenset(part.strip() for part in env.get(name, "").split(",") if part.strip())
    if chosen - known:
        raise SwarmError(ErrorCode.E_INPUT, f"{name}: unknown {sorted(chosen - known)}; known {sorted(known)}")
    return chosen


def statechart_shadow(env: Mapping[str, str] | None = None) -> bool:
    """SWARM_STATECHART=shadow (default off): the task chart shadows the Task Store."""
    e = os.environ if env is None else env
    return e.get(STATECHART_ENV, "").strip().lower() == "shadow"


def settings(env: Mapping[str, str] | None = None) -> Settings:
    e = os.environ if env is None else env
    return Settings(
        _names(e, REMOTE_ENV, REMOTE), _names(e, TRIGGERS_ENV, TRIGGERS), e.get("SWARM_DATAPLANE_HOST", "").strip(),
        e.get("SWARM_DATAPLANE_HITL_STORE", "").strip(), e.get("SWARM_DATAPLANE_HITL_APPROVER", "").strip(),
        e.get("SWARM_DATAPLANE_MERGE_BASE", "").strip(), e.get("SWARM_DATAPLANE_MERGE_GATE", "").strip())
