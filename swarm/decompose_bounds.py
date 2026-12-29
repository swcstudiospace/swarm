"""Decomposition bounds (Wave 8): validated max depth/fan-out/total with typed refusal.

Limits come from validated config (env keys `SWARM_DECOMPOSE_MAX_DEPTH`,
`SWARM_DECOMPOSE_MAX_FANOUT`, `SWARM_DECOMPOSE_MAX_TOTAL_SUBTASKS`; proposed defaults are
flagged non-production per HITL-10). Runaway self-decomposition or a bound overrun is refused
with a typed `E-INPUT`/`E-CAPACITY` error naming the offending keys.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_FANOUT",
    "DEFAULT_MAX_TOTAL_SUBTASKS",
    "DecompositionLimits",
    "limits_from_env",
    "check_decomposition",
]

DEFAULT_MAX_DEPTH = 4
DEFAULT_MAX_FANOUT = 8
DEFAULT_MAX_TOTAL_SUBTASKS = 64


def _check_positive_int(name: str, value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 1


@dataclass(frozen=True)
class DecompositionLimits:
    """Validated decomposition bounds (proposed defaults: non-production, HITL-10)."""

    max_depth: int = DEFAULT_MAX_DEPTH
    max_fanout: int = DEFAULT_MAX_FANOUT
    max_total_subtasks: int = DEFAULT_MAX_TOTAL_SUBTASKS

    def validate(self) -> None:
        """Raises `E-INPUT` listing every offending key when a limit is invalid."""
        offending = [
            name
            for name, value in (
                ("max_depth", self.max_depth),
                ("max_fanout", self.max_fanout),
                ("max_total_subtasks", self.max_total_subtasks),
            )
            if not _check_positive_int(name, value)
        ]
        if offending:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"invalid decomposition limits: {', '.join(offending)}",
                offending_keys=offending,
            )

    def as_dict(self) -> dict[str, int]:
        return {
            "max_depth": self.max_depth,
            "max_fanout": self.max_fanout,
            "max_total_subtasks": self.max_total_subtasks,
        }


def limits_from_env(env: Mapping[str, str] | None = None) -> DecompositionLimits:
    """Reads `SWARM_DECOMPOSE_*`; malformed or out-of-range values list the offending keys."""
    source = os.environ if env is None else env
    offending: list[str] = []

    def read(key: str, default: int, maximum: int) -> int:
        raw = source.get(key)
        if raw is None or raw.strip() == "":
            return default
        try:
            value = int(raw.strip())
        except ValueError:
            offending.append(key)
            return default
        if value < 1 or value > maximum:
            offending.append(key)
        return value

    limits = DecompositionLimits(
        max_depth=read("SWARM_DECOMPOSE_MAX_DEPTH", DEFAULT_MAX_DEPTH, 64),
        max_fanout=read("SWARM_DECOMPOSE_MAX_FANOUT", DEFAULT_MAX_FANOUT, 64),
        max_total_subtasks=read("SWARM_DECOMPOSE_MAX_TOTAL_SUBTASKS", DEFAULT_MAX_TOTAL_SUBTASKS, 4096),
    )
    if offending:
        keys = sorted(set(offending))
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"invalid decomposition limit env keys: {', '.join(keys)}",
            offending_keys=keys,
        )
    return limits


def check_decomposition(
    limits: DecompositionLimits,
    *,
    depth: int,
    fanout: int,
    total_subtasks: int,
    parent_task_id: str | None = None,
    child_task_id: str | None = None,
) -> None:
    """Refuses self-decomposition (`E-INPUT`) and bound overruns (`E-CAPACITY`)."""
    limits.validate()
    values: list[tuple[str, Any]] = [
        ("depth", depth),
        ("fanout", fanout),
        ("total_subtasks", total_subtasks),
    ]
    invalid = next(
        (name for name, value in values if isinstance(value, bool) or not isinstance(value, int) or value < 0),
        None,
    )
    if invalid is not None:
        raise SwarmError(ErrorCode.E_INPUT, f"{invalid} must be a non-negative integer", field=invalid)
    if (
        parent_task_id is not None
        and child_task_id is not None
        and parent_task_id.strip() == child_task_id.strip()
        and parent_task_id.strip() != ""
    ):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"self-decomposition refused: task {parent_task_id!r} cannot decompose into itself",
            parent_task_id=parent_task_id,
            child_task_id=child_task_id,
        )
    breaches: dict[str, dict[str, int]] = {}
    if depth > limits.max_depth:
        breaches["max_depth"] = {"limit": limits.max_depth, "value": depth}
    if fanout > limits.max_fanout:
        breaches["max_fanout"] = {"limit": limits.max_fanout, "value": fanout}
    if total_subtasks > limits.max_total_subtasks:
        breaches["max_total_subtasks"] = {
            "limit": limits.max_total_subtasks,
            "value": total_subtasks,
        }
    if breaches:
        keys = sorted(breaches)
        raise SwarmError(
            ErrorCode.E_CAPACITY,
            f"decomposition bounds exceeded: {', '.join(keys)}",
            breaches=breaches,
            parent_task_id=parent_task_id,
        )
