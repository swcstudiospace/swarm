"""Per-node pstack skill bundles (Enhancement W8, dogfood).

The fleet mapping is consumed as DATA: an archetype -> bundle dict. The
defaults below document their source of truth — the fleet resolver
``playbookForStage`` + ``PLAYBOOK_ROUTES`` in claude-ultrathink
``src/pstack/subagents.ts`` (discuss -> investigation, plan ->
multi-phase-plan, execute -> feature, review -> shipping; skills ``how``,
``architect``, ``arena``, ``tdd``, ``interrogate``, ``no-comments``) — as
data mirroring that resolver, so the resolver stays the single code path
upstream: nothing here resolves, it only narrows.

``select_bundle`` narrows a bundle by the ``agents.json`` capability policy
for the agent: the agent's ``tools`` + registered-tool names + capabilities
(+ the shared baseline) form the ceiling. Any bundle tool outside that
ceiling is refused with ``SwarmError(E_CONTRACT)`` naming the tool (the
default, ``on_excess="refuse"``) or clamped off (``on_excess="clamp"``) —
the policy is a ceiling and is never exceeded. Pstack skill names live in
the fleet namespace (poteto playbooks), not the swarm skill registry, so
skills ride as data; only tools are narrowed.

Precedence in the runner (``scripts/swarm_run.py``): when a task carries
required workbooks, the bundle rides the workbook context instead of a
standalone assignment section — workbook context wins over the assignment
bundle section, so the two never duplicate.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

__all__ = [
    "STAGE_PLAYBOOKS",
    "DEFAULT_BUNDLES",
    "agent_policy",
    "select_bundle",
    "render_bundle_section",
]

STAGE_PLAYBOOKS: dict[str, str] = {
    "discuss": "investigation",
    "plan": "multi-phase-plan",
    "execute": "feature",
    "review": "shipping",
}

DEFAULT_BUNDLES: dict[str, dict[str, Any]] = {
    stage: {
        "archetype": stage,
        "playbook": playbook,
        "route": stage,
        "skills": skills,
        "tools": [],
    }
    for stage, playbook, skills in (
        ("discuss", "investigation", ["how"]),
        ("plan", "multi-phase-plan", ["architect", "arena"]),
        ("execute", "feature", ["tdd"]),
        ("review", "shipping", ["interrogate", "no-comments"]),
    )
}


def _agents_list(agents: Any) -> list[dict[str, Any]]:
    if agents is None:
        from .manifest import load_manifest

        return load_manifest()
    if isinstance(agents, Mapping):
        doc = agents.get("agents")
        return list(doc) if isinstance(doc, list) else []
    if isinstance(agents, list):
        return [a for a in agents if isinstance(a, dict)]
    return []


def agent_policy(agent_id: str, agents: Any = None) -> set[str]:
    """The tool ceiling for one agent: tools + registered tools + capabilities + shared baseline."""
    roster = _agents_list(agents)
    agent = next(
        (a for a in roster if str(a.get("id", "")).lower() == agent_id.lower()
         or str(a.get("code", "")).lower() == agent_id.lower()
         or str(a.get("slug", "")).lower() == agent_id.lower()),
        None,
    )
    if agent is None:
        raise SwarmError(ErrorCode.E_INPUT, f"pstack bundle: no agent matches {agent_id!r}")
    policy: set[str] = set(agent.get("tools") or [])
    policy |= {str(t.get("name")) for t in (agent.get("registered_tools") or []) if isinstance(t, dict) and t.get("name")}
    policy |= set(agent.get("capabilities") or [])
    if isinstance(agents, Mapping):
        baseline = agents.get("shared_baseline")
        if isinstance(baseline, Mapping):
            policy |= set(baseline.get("tools") or [])
    else:
        try:
            import json

            from .manifest import AGENTS_FILE

            doc = json.loads(Path(AGENTS_FILE).read_text(encoding="utf-8"))
            baseline = doc.get("shared_baseline") if isinstance(doc, Mapping) else None
            if isinstance(baseline, Mapping):
                policy |= set(baseline.get("tools") or [])
        except Exception:  # noqa: BLE001 - no readable manifest doc, no ceiling beyond the agent row
            pass
    return policy


def _bundle_map(manifest: Any) -> dict[str, Any]:
    if manifest is None:
        return dict(DEFAULT_BUNDLES)
    if isinstance(manifest, Mapping):
        bundles = manifest.get("bundles") or manifest.get("archetypes")
        if isinstance(bundles, Mapping):
            return {str(k): v for k, v in bundles.items()}
        return {str(k): v for k, v in manifest.items()}
    raise SwarmError(ErrorCode.E_INPUT, "pstack bundle: manifest must be an archetype -> bundle mapping")


def _resolve_archetype(archetype: str, bundles: Mapping[str, Any]) -> str:
    if archetype in bundles:
        return archetype

    stage = next(
        (stage for stage, playbook in STAGE_PLAYBOOKS.items() if archetype == playbook and stage in bundles),
        None,
    )
    if stage is not None:
        return stage
    raise SwarmError(ErrorCode.E_INPUT, f"pstack bundle: unknown archetype {archetype!r}")


def _normalize_bundle(archetype: str, raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"playbook": raw}
    if not isinstance(raw, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, f"pstack bundle: bundle for {archetype!r} must be an object")
    bundle = dict(raw)
    bundle.setdefault("archetype", archetype)
    bundle.setdefault("playbook", STAGE_PLAYBOOKS.get(archetype, archetype))
    bundle.setdefault("skills", [])
    bundle.setdefault("tools", [])
    bundle["skills"] = [str(s) for s in (bundle["skills"] or [])]
    bundle["tools"] = [str(t) for t in (bundle["tools"] or [])]
    return bundle


def select_bundle(
    archetype: str,
    agent_id: str,
    manifest: Any = None,
    *,
    on_excess: str = "refuse",
    agents: Any = None,
    agents_path: str | Path | None = None,
) -> dict[str, Any]:
    """The bundle for ``archetype``, narrowed by ``agent_id``'s capability policy.

    ``on_excess="refuse"`` (default) raises ``E_CONTRACT`` naming the first
    bundle tool outside the policy; ``on_excess="clamp"`` narrows the tools
    and reports the dropped names in ``clamped``.
    """
    if on_excess not in ("refuse", "clamp"):
        raise SwarmError(ErrorCode.E_INPUT, f"pstack bundle: on_excess must be refuse|clamp, got {on_excess!r}")
    if agents is None and agents_path is not None:
        from .manifest import load_manifest

        agents = load_manifest(Path(agents_path))
    if agents is None and isinstance(manifest, Mapping) and "agents" in manifest:
        agents = manifest["agents"]
    bundles = _bundle_map(manifest)
    key = _resolve_archetype(archetype, bundles)
    bundle = _normalize_bundle(key, bundles[key])
    policy = agent_policy(agent_id, agents)
    excess = [tool for tool in bundle["tools"] if tool not in policy]
    if excess and on_excess == "refuse":
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"pstack bundle tool {excess[0]!r} for archetype {key!r} is outside the capability policy of {agent_id}",
            tool=excess[0], archetype=key, agent_id=agent_id,
        )
    bundle["tools"] = [tool for tool in bundle["tools"] if tool in policy]
    bundle["clamped"] = excess
    return bundle


def render_bundle_section(bundle: Mapping[str, Any]) -> str:
    lines = [
        "## Pstack bundle",
        f"Archetype: {bundle.get('archetype')}",
        f"Playbook: {bundle.get('playbook')}",
    ]
    skills = bundle.get("skills") or []
    tools = bundle.get("tools") or []
    lines.append(f"Skills: {', '.join(skills) if skills else '(none)'}")
    lines.append(f"Tools: {', '.join(tools) if tools else '(none)'}")
    clamped = bundle.get("clamped") or []
    if clamped:
        lines.append(f"Clamped by agent capability policy: {', '.join(clamped)}")
    return "\n".join(lines) + "\n"
