"""Single-source configuration registry (Wave 22): validated env keys listing offending keys.

One declarative table names every actively validated env variable, its kind, bounds, default and
owning module. `validate_env` never raises and returns every offending key; `load_env` raises a
typed `E-INPUT` SwarmError naming the offending keys (boot-with-bad-config fails closed).
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

__all__ = [
    "ConfigSpec",
    "ConfigValidation",
    "SPECS",
    "load_env",
    "spec_names",
    "validate_env",
]

_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class ConfigSpec:
    """One validated configuration variable."""

    name: str
    kind: str  # "int" | "float" | "bool" | "enum" | "str"
    default: Any
    owner: str
    min_value: float | None = None
    max_value: float | None = None
    choices: tuple[str, ...] = ()


SPECS: tuple[ConfigSpec, ...] = (
    ConfigSpec("SWARM_SCHEDULER", "enum", "continuous", "scripts/swarm_run.py", choices=("continuous", "rounds")),
    ConfigSpec("SWARM_SCHEDULER_DELEGATE", "enum", "off", "swarm/scheduler_delegate.py", choices=("off", "gsd-server")),
    ConfigSpec("SWARM_MAX_PARALLEL", "int", 4, "scripts/swarm_run.py", min_value=1, max_value=32),
    ConfigSpec("SWARM_FAIL_STREAK", "int", 3, "scripts/swarm_run.py", min_value=0, max_value=100),
    ConfigSpec("SWARM_CANCEL_GRACE_S", "float", 10.0, "scripts/swarm_run.py", min_value=0.0, max_value=600.0),
    ConfigSpec("SWARM_SHUTDOWN_BUDGET_S", "float", 15.0, "scripts/swarm_run.py", min_value=0.0, max_value=600.0),
    ConfigSpec("SWARM_STATECHART", "enum", "off", "swarm/dataplane/config.py", choices=("off", "shadow")),
    ConfigSpec("SWARM_TOOL_USAGE_GATE", "enum", "off", "swarm/tool_usage.py", choices=("off", "warn", "on")),
    ConfigSpec("SWARM_TOOL_OUTPUT_FORMAT", "enum", "xml", "swarm/tool_envelope.py", choices=("json", "xml")),
    ConfigSpec("SWARM_TOOL_OUTPUT_MAX_BYTES", "int", 262_144, "swarm/tool_registry.py", min_value=1024, max_value=1_048_576),
    ConfigSpec("SWARM_CIRCUIT_FAILURE_THRESHOLD", "int", 5, "swarm/circuit_breaker.py", min_value=1, max_value=1000),
    ConfigSpec("SWARM_CIRCUIT_COOLDOWN_MS", "int", 30_000, "swarm/circuit_breaker.py", min_value=1, max_value=86_400_000),
    ConfigSpec("SWARM_DECOMPOSE_MAX_DEPTH", "int", 4, "swarm/decompose_bounds.py", min_value=1, max_value=64),
    ConfigSpec("SWARM_DECOMPOSE_MAX_FANOUT", "int", 8, "swarm/decompose_bounds.py", min_value=1, max_value=64),
    ConfigSpec("SWARM_DECOMPOSE_MAX_TOTAL_SUBTASKS", "int", 64, "swarm/decompose_bounds.py", min_value=1, max_value=4096),
    ConfigSpec("SWARM_PHOENIX_REQUIRE_TOKEN", "bool", False, "elixir/swarm_control/lib/swarm_control/boot.ex"),
)
_SPEC_BY_NAME: dict[str, ConfigSpec] = {spec.name: spec for spec in SPECS}


@dataclass(frozen=True)
class ConfigValidation:
    """Result of validating an environment."""

    values: dict[str, Any]
    problems: list[str]
    offending_keys: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems


def spec_names() -> tuple[str, ...]:
    return tuple(spec.name for spec in SPECS)


def _parse(spec: ConfigSpec, raw: str) -> tuple[bool, Any, str]:
    text = raw.strip()
    if spec.kind == "int":
        if not _INT_RE.match(text):
            return False, None, "must be an integer"
        int_value = int(text)
        if spec.min_value is not None and int_value < spec.min_value:
            return False, None, f"must be >= {int(spec.min_value)}"
        if spec.max_value is not None and int_value > spec.max_value:
            return False, None, f"must be <= {int(spec.max_value)}"
        return True, int_value, ""
    if spec.kind == "float":
        try:
            float_value = float(text)
        except ValueError:
            return False, None, "must be a number"
        if not math.isfinite(float_value):
            return False, None, "must be finite"
        if spec.min_value is not None and float_value < spec.min_value:
            return False, None, f"must be >= {spec.min_value}"
        if spec.max_value is not None and float_value > spec.max_value:
            return False, None, f"must be <= {spec.max_value}"
        return True, float_value, ""
    if spec.kind == "bool":
        lowered = text.lower()
        if lowered in _TRUE:
            return True, True, ""
        if lowered in _FALSE:
            return True, False, ""
        return False, None, "must be a boolean (1/0/true/false/yes/no/on/off)"
    if spec.kind == "enum":
        lowered = text.lower()
        if lowered not in spec.choices:
            return False, None, f"must be one of {list(spec.choices)}"
        return True, lowered, ""
    return True, text, ""


def validate_env(env: Mapping[str, str] | None = None) -> ConfigValidation:
    """Validates every declared spec; never raises and lists all offending keys."""
    source: Mapping[str, str] = os.environ if env is None else env

    def resolve(spec: ConfigSpec) -> tuple[str, Any, str | None]:
        """(name, effective value, why the set value was rejected, or None)."""
        raw = source.get(spec.name)
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            return spec.name, spec.default, None
        ok, value, reason = _parse(spec, str(raw))
        return (spec.name, value, None) if ok else (spec.name, spec.default, reason)

    resolved = [resolve(spec) for spec in SPECS]
    values = {name: value for name, value, _ in resolved}
    problems = [f"{name}: {reason}" for name, _, reason in resolved if reason is not None]
    offending = [name for name, _, reason in resolved if reason is not None]
    return ConfigValidation(values=values, problems=problems, offending_keys=offending)


def load_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Validated configuration values; raises typed `E-INPUT` naming all offending keys."""
    result = validate_env(env)
    if not result.ok:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"invalid configuration: {'; '.join(result.problems)}",
            offending_keys=result.offending_keys,
        )
    return dict(result.values)
