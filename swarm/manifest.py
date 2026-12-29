"""Agent manifest registry — loads agents.json (07-scalability.md §1 schema).

`validate_agents` checks the whole roster (uniqueness, required keys, field shapes) and
returns every problem at once; `load_manifest` raises on any, so a broken roster fails fast.
"""
from __future__ import annotations
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, cast
from .continuum import kernel

ROOT = Path(__file__).resolve().parent.parent
AGENTS_FILE = Path(os.environ.get("SWARM_AGENTS_FILE", ROOT / "agents.json"))
REQUIRED = ("id", "code", "name", "slug", "class", "lane", "capabilities", "consumes",
            "produces", "max_parallel", "autonomy_ceiling", "scripts", "description")

_ID = re.compile(r"A(\d{2})")
_SLUG = re.compile(r"a(\d{2})-[a-z0-9]+(?:-[a-z0-9]+)*")
_CODE = re.compile(r"[A-Z0-9]+")
_SCRIPT = re.compile(r"scripts/[A-Za-z0-9_][A-Za-z0-9_.-]*\.py")
_AUTONOMY_LEVELS = frozenset({"L1", "L2", "L3", "L4"})
_TEXT_FIELDS = ("name", "class", "lane", "description")
_LIST_FIELDS = ("capabilities", "consumes", "produces", "scripts")
_NON_EMPTY_LISTS = ("capabilities", "produces")


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check_list(label: str, field: str, value: object, problems: list[str]) -> None:
    if not isinstance(value, list):
        problems.append(f"{label}: {field} must be a list, got {type(value).__name__}")
        return
    if field in _NON_EMPTY_LISTS and not value:
        problems.append(f"{label}: {field} must not be empty")
    bad = [v for v in value if not _nonempty_str(v)]
    if bad:
        problems.append(f"{label}: {field} must contain only non-empty strings, got {bad!r}")
    seen: set[str] = set()
    dupes: list[str] = []

    def note_duplicate(v: str) -> None:
        if v in seen and v not in dupes:
            dupes.append(v)
        seen.add(v)

    kernel.each(note_duplicate, filter(_nonempty_str, value))
    if dupes:
        problems.append(f"{label}: {field} has duplicate entries {dupes!r}")
    if field == "scripts":
        problems.extend(
            f"{label}: scripts entry {v!r} must be a repo-relative scripts/<name>.py path"
            for v in value
            if _nonempty_str(v) and (not _SCRIPT.fullmatch(v) or ".." in v.split("/"))
        )


def _check_agent(index: int, agent: object, problems: list[str]) -> str:
    """Validate one agent entry in isolation; returns the label used in messages."""
    if not isinstance(agent, dict):
        problems.append(f"agents[{index}]: entry must be an object, got {type(agent).__name__}")
        return f"agents[{index}]"
    ident = agent.get("id")
    label = f"agent {ident}" if _nonempty_str(ident) else f"agents[{index}]"
    missing = [k for k in REQUIRED if k not in agent]
    if missing:
        problems.append(f"{label} manifest missing {missing}")

    id_digits = None
    if "id" in agent:
        m = _ID.fullmatch(ident) if isinstance(ident, str) else None
        if m:
            id_digits = m.group(1)
        else:
            problems.append(f"{label}: id {ident!r} must match ^A\\d{{2}}$ (e.g. 'A07')")
    if "slug" in agent:
        slug = agent["slug"]
        m = _SLUG.fullmatch(slug) if isinstance(slug, str) else None
        if not m:
            problems.append(f"{label}: slug {slug!r} must match a<NN>-<lowercase-words> (e.g. 'a07-data')")
        elif id_digits is not None and m.group(1) != id_digits:
            problems.append(f"{label}: slug {slug!r} number {m.group(1)} does not match id {ident!r}")
    if "code" in agent:
        code = agent["code"]
        if not (isinstance(code, str) and _CODE.fullmatch(code)):
            problems.append(f"{label}: code {code!r} must be a non-empty string of [A-Z0-9]")
    problems.extend(
        f"{label}: {field} must be a non-empty string, got {agent[field]!r}"
        for field in _TEXT_FIELDS
        if field in agent and not _nonempty_str(agent[field])
    )
    if "max_parallel" in agent:
        mp = agent["max_parallel"]
        if not isinstance(mp, int) or isinstance(mp, bool) or mp < 1:
            problems.append(f"{label}: max_parallel must be an integer >= 1, got {mp!r}")

    def check_list_field(field: str) -> None:
        _check_list(label, field, agent[field], problems)

    kernel.each(check_list_field, (field for field in _LIST_FIELDS if field in agent))
    if "autonomy_ceiling" in agent:
        ceiling = agent["autonomy_ceiling"]
        if not isinstance(ceiling, dict):
            problems.append(f"{label}: autonomy_ceiling must be an object, got {type(ceiling).__name__}")
        else:
            problems.extend(
                f"{label}: autonomy_ceiling[{action!r}] must be one of {sorted(_AUTONOMY_LEVELS)}, got {level!r}"
                for action, level in ceiling.items()
                if not isinstance(level, str) or level not in _AUTONOMY_LEVELS
            )
    return label


def validate_agents(agents: object) -> list[str]:
    """Return every problem found in the roster document; an empty list means it is valid."""
    if not isinstance(agents, list) or not agents:
        return [f"agents must be a non-empty list of objects, got {_describe(agents)}"]
    problems: list[str] = []
    seen: dict[str, dict[str, int]] = {"id": {}, "slug": {}, "code": {}}

    def check_entry(index: int, agent: Any) -> None:
        label = _check_agent(index, agent, problems)
        if not isinstance(agent, dict):
            return

        def claim(field: str) -> None:
            value = agent.get(field)
            if not isinstance(value, str) or not value:
                return
            key = value if field == "id" else value.lower()
            if key in seen[field]:
                problems.append(f"{label}: duplicate {field} {value!r} (already used by agents[{seen[field][key]}])")
            else:
                seen[field][key] = index

        kernel.each(claim, seen)

    kernel.each_star(check_entry, enumerate(agents))
    return problems


def _describe(value: object) -> str:
    return "an empty list" if value == [] else type(value).__name__


class _Record:
    """Immutable cached view of one validated roster; only JSON text is kept so callers can never alias it."""

    __slots__ = ("all_text", "agent_texts", "index", "capabilities", "slugs")

    def __init__(self, agents: list[dict[str, Any]]) -> None:
        self.all_text: str = json.dumps(agents)
        self.agent_texts: tuple[str, ...] = tuple(json.dumps(a) for a in agents)
        index: dict[str, int] = {}

        def claim(key: str, pos: int) -> None:
            index.setdefault(key.lower(), pos)  # first agent wins, matching _find_listed

        kernel.each_star(claim, ((a[field], pos) for pos, a in enumerate(agents) for field in ("id", "code", "slug")))
        self.index: dict[str, int] = index
        self.capabilities: tuple[tuple[str, ...], ...] = tuple(tuple(a["capabilities"]) for a in agents)
        self.slugs: tuple[str, ...] = tuple(a["slug"] for a in agents)


_CacheKey = tuple[str, int, int, int]
_CACHE_MAX = 4
_CACHE_MIN_AGE_NS = 2_000_000_000  # files modified more recently are never cached (same-mtime rewrites stay visible)
_cache: dict[_CacheKey, _Record] = {}
_cache_lock = threading.Lock()


def _read_roster(source: Path) -> list[dict[str, Any]]:
    try:
        data: object = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{source.name}: invalid JSON: {exc}") from exc
    if isinstance(data, dict):
        if "agents" not in data:
            raise ValueError(f"{source.name}: document has no 'agents' key")
        agents: object = data["agents"]
    else:
        agents = data
    problems = validate_agents(agents)
    if problems:
        raise ValueError("\n".join(f"{source.name}: {p}" for p in problems))
    # validate_agents() accepted this value, so it is a non-empty list of agent objects.
    return cast(list[dict[str, Any]], agents)


def _record(path: Path | None) -> _Record | list[dict[str, Any]]:
    """Cached record when available; otherwise the freshly validated (uncacheable) list."""
    source = Path(path or AGENTS_FILE)
    try:
        before = os.stat(source)
        key: _CacheKey = (str(source.resolve()), before.st_mtime_ns, before.st_size, before.st_ino)
    except OSError:
        # Missing/unreadable: take the plain read path so the same exception is raised as before.
        return _read_roster(source)
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit
    agents = _read_roster(source)
    try:
        after = os.stat(source)
    except OSError:
        return agents
    stable = (after.st_mtime_ns, after.st_size, after.st_ino) == (before.st_mtime_ns, before.st_size, before.st_ino)
    if not stable or time.time_ns() - before.st_mtime_ns < _CACHE_MIN_AGE_NS:
        return agents
    record = _Record(agents)
    with _cache_lock:
        if key not in _cache and len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = record
    return record


def load_manifest(path: Path | None = None) -> list[dict[str, Any]]:
    rec = _record(path)
    if isinstance(rec, list):
        return rec
    return cast(list[dict[str, Any]], json.loads(rec.all_text))


def _find_listed(agents: list[dict[str, Any]], ident_l: str) -> dict[str, Any] | None:
    """The first agent whose id, code or slug lower-cases to `ident_l`."""
    return next((a for a in agents if ident_l in (a["id"].lower(), a["code"].lower(), a["slug"].lower())), None)


def get_agent(ident: str, path: Path | None = None) -> dict[str, Any]:
    ident_l = ident.lower()
    rec = _record(path)
    if isinstance(rec, list):
        if (found := _find_listed(rec, ident_l)) is not None:
            return found
    else:
        pos = rec.index.get(ident_l)
        if pos is not None:
            return cast(dict[str, Any], json.loads(rec.agent_texts[pos]))
    raise KeyError(f"no agent matches {ident!r}")


def agent_slug(ident: str, path: Path | None = None) -> str:
    """The `slug` of the agent `ident` names (id, code or slug, any case): `get_agent(ident, path)["slug"]` without copying the
    record. A str is immutable, so the cached roster is never aliased. KeyError when no agent matches."""
    ident_l = ident.lower()
    rec = _record(path)
    if isinstance(rec, list):
        if (found := _find_listed(rec, ident_l)) is not None:
            return str(found["slug"])
    else:
        pos = rec.index.get(ident_l)
        if pos is not None:
            return rec.slugs[pos]
    raise KeyError(f"no agent matches {ident!r}")


def by_capability(capability: str, path: Path | None = None) -> list[dict[str, Any]]:
    rec = _record(path)
    if isinstance(rec, list):
        return [a for a in rec if capability in a["capabilities"]]
    return [json.loads(rec.agent_texts[i]) for i, caps in enumerate(rec.capabilities) if capability in caps]
