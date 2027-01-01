"""SP-1..SP-5 profile registry (SP-9 self-hosting lane owns this file).

Shape: ``{profile_name: {"module": str, "states": [str, ...],
"entrypoint": str}}``. ``module`` is a dotted import path the parallel
SP lanes build (`swarm.profiles.<slug>`); ``states`` are the FSM states
the profile emits/cares about (mirroring each module's own STATES
constant); ``entrypoint`` is the attribute on the module the
self-hosting runner calls — each profile's canonical public entry.

Profiles are registered, never imported, until a runner asks for one:
their modules are built in parallel and may not exist yet. A missing
module is an honest, named absence — callers file it as a finding; this
module never fabricates a profile. When an entrypoint takes its own
arguments (a plan, a DAG, a diff), the runner's generic context call
cannot drive it and the mismatch is filed as a
``profile-incompatible`` finding for the owning lane to adapt.
"""
from __future__ import annotations

import importlib
import re
from types import ModuleType
from typing import Any, Callable
from ..continuum import kernel

__all__ = [
    "ProfileError",
    "PROFILE_REGISTRY",
    "validate_registry",
    "get_profile",
    "load_profile_entrypoint",
]

_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: SP-1..SP-5 profile phases. Modules entrypoints/states track the
#: landed parallel-lane modules; lanes update their own entry in place.
PROFILE_REGISTRY: dict[str, dict[str, Any]] = {
    "profile-runtime": {
        "module": "swarm.profiles.gsd_core",
        "states": [
            "STEP_PENDING", "STEP_GUARDED", "STEP_RUNNING", "STEP_VERIFYING",
            "STEP_REWORK_QUEUED", "STEP_VERIFIED", "STEP_FAILED",
        ],
        "entrypoint": "run_profile",
    },
    "pstack": {
        "module": "swarm.profiles.pstack",
        "states": [
            "DIFF_HASHED", "BUNDLE_QUEUED", "BUNDLE_RUNNING", "BUNDLE_CACHED_HIT",
            "BUNDLE_VERIFIED", "BUNDLE_FAILED", "LESSON_WRITTEN", "LESSON_RECALLED",
        ],
        "entrypoint": "run_bundle",
    },
    "ultrathink": {
        "module": "swarm.profiles.ultrathink",
        "states": [
            "NODE_PLANNED", "NODE_SUBWAVE_FANNED_OUT", "NODE_WAITING_ON_DECISION",
            "NODE_WAITING_ON_HTIL", "NODE_RECALLING", "NODE_BUDGET_EXCEEDED_AS_TRANSITION",
            "NODE_COMPLETED",
        ],
        "entrypoint": "execute_uplift_dag",
    },
    "plan": {
        "module": "swarm.profiles.plan",
        "states": ["PLANNED", "IN_PROGRESS", "DONE", "APPROVED", "BLOCKED"],
        "entrypoint": "run_profile",
    },
    "realm": {
        "module": "swarm.profiles.realm",
        "states": [
            "PLACEMENT_CHECKED", "LANE_ATTACHED", "LANE_VIEWING", "CHECKPOINT_PAIRED",
            "ROLLBACK_EXECUTED", "PROOF_ANCHORED", "PROOF_PENDING",
        ],
        "entrypoint": "RealmProfile",
    },
}


class ProfileError(ValueError):
    """Registry shape or lookup failure; the message names the profile."""


def validate_registry(registry: dict[str, Any]) -> list[str]:
    """Shape-check a registry; return a list of problems (empty = valid).

    Pure: never imports anything, so synthetic fixture registries validate
    without the real profile modules existing.
    """
    problems: list[str] = []
    if not isinstance(registry, dict) or not registry:
        return ["registry is empty or not a mapping"]
    seen_modules: dict[str, str] = {}

    def check_entry(name: str, entry: Any) -> None:
        if not isinstance(name, str) or not name.strip():
            problems.append(f"profile name is empty: {name!r}")
            return
        if not isinstance(entry, dict):
            problems.append(f"{name}: entry is not a mapping")
            return
        module = entry.get("module")
        if not isinstance(module, str) or not _MODULE_RE.match(module):
            problems.append(f"{name}: module is not a dotted path: {module!r}")
        elif module in seen_modules:
            problems.append(f"{name}: module {module!r} already used by {seen_modules[module]}")
        else:
            seen_modules[module] = name
        states = entry.get("states")
        if not isinstance(states, list) or not states or not all(isinstance(s, str) and s for s in states):
            problems.append(f"{name}: states must be a non-empty list of strings")
        entrypoint = entry.get("entrypoint")
        if not isinstance(entrypoint, str) or not _ATTR_RE.match(entrypoint):
            problems.append(f"{name}: entrypoint is not an attribute name: {entrypoint!r}")

    kernel.each_star(check_entry, registry.items())
    return problems


def get_profile(name: str, registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """The registry entry for ``name``; ProfileError when unknown."""
    reg = PROFILE_REGISTRY if registry is None else registry
    try:
        return reg[name]
    except KeyError:
        raise ProfileError(f"unknown profile: {name!r}") from None


def load_profile_entrypoint(
    name: str,
    registry: dict[str, Any] | None = None,
    *,
    importer: Callable[[str], ModuleType] | None = None,
) -> tuple[ModuleType, Callable[..., Any]]:
    """Import the profile module and return ``(module, entrypoint)``.

    A module that has not landed yet raises ProfileError naming the
    profile and module — the caller files it as a machinery finding.
    ``importer`` exists for tests with fixture modules.
    """
    entry = get_profile(name, registry)
    imp = importlib.import_module if importer is None else importer
    try:
        module = imp(entry["module"])
    except ImportError as exc:
        raise ProfileError(
            f"profile {name!r}: module {entry['module']!r} is not importable ({exc})"
        ) from exc
    fn = getattr(module, entry["entrypoint"], None)
    if not callable(fn):
        raise ProfileError(
            f"profile {name!r}: module {entry['module']!r} has no callable {entry['entrypoint']!r}"
        )
    return module, fn
