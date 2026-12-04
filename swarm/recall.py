"""Recall-fed lanes (W7): advisory memory packs for lane assignments.

Fail-open contract: recall is advisory only. ``fetch_pack`` never raises and never
gates dispatch — when the substrate is off, down or answers badly it returns an
empty pack with ``source: "absent"`` and the caller renders no recall section.

A pack item is ``{"kind": "outcome" | "lesson" | "rework-cause", "text": str}``;
the runner records ``notes["recall"] = {"present": bool, "items": n}`` per task
so the with/without-pack delta stays measurable, and the milestone SUMMARY uses
:func:`compare` over task outcomes grouped by ``notes.recall.present``.
"""
from __future__ import annotations

from typing import Any, Mapping

from . import substrate_client

PACK_KINDS = ("outcome", "lesson", "rework-cause")
MAX_PACK_ITEMS = 10
PACK_LIMIT = 10
_TEXT_MAX = 1000


def _entry_text(entry: Mapping[str, Any]) -> str:
    for key in ("text", "content", "summary", "body", "note"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _classify(entry: Mapping[str, Any], text: str) -> str:
    """Map a substrate entry onto the three recall kinds; default ``outcome``."""
    raw = str(entry.get("kind") or "").strip().lower().replace("_", "-")
    if raw in PACK_KINDS:
        return raw
    hints = " ".join(str(entry.get(k) or "") for k in ("kind", "category", "label", "tag", "scope")).lower()
    lowered = text.lower()
    if "rework" in hints or "rework" in lowered:
        return "rework-cause"
    if "lesson" in hints or "lesson" in lowered or "retro" in hints or "pattern" in hints:
        return "lesson"
    return "outcome"


def fetch_pack(node_id: str, archetype: str = "", env: Mapping[str, str] | None = None, *,
               limit: int = PACK_LIMIT) -> dict[str, Any]:
    """Fetch the advisory recall pack for a node.

    Returns ``{"pack": [...], "source": "memory" | "absent", "node_id": node_id}``.
    ``source`` is ``"absent"`` when the substrate is off, down or answers badly
    (pack is then empty); it never raises and never gates dispatch.
    """
    try:
        # memory surfaces via the substrate's memory_search MCP surface (the
        # swarm memory door is substrate_client; memory.py wraps the same call).
        if not substrate_client.enabled(env):
            return {"pack": [], "source": "absent", "node_id": node_id}
        query = " ".join(part for part in (str(node_id or ""), str(archetype or "")) if part).strip()
        got = substrate_client.mcp_call_json(
            "memory_search", {"query": query, "limit": max(1, min(100, int(limit)))}, env)
        if not isinstance(got, list):
            return {"pack": [], "source": "absent", "node_id": node_id}
        pack: list[dict[str, Any]] = []
        for entry in got:
            if not isinstance(entry, dict):
                continue
            text = _entry_text(entry)
            if not text:
                continue
            pack.append({"kind": _classify(entry, text), "text": text[:_TEXT_MAX]})
            if len(pack) >= MAX_PACK_ITEMS:
                break
        return {"pack": pack, "source": "memory", "node_id": node_id}
    except Exception:  # noqa: BLE001 - fail-open: recall is advisory only, never gates dispatch
        return {"pack": [], "source": "absent", "node_id": node_id}


def render_section(pack_dict: Mapping[str, Any] | None) -> str:
    """The assignment's ``## Recall`` block; ``""`` when the pack is absent or empty.

    Wording is advisory by design: prior outcomes are context for the agent, but
    the gate decides — recall never gates dispatch.
    """
    pack = (pack_dict or {}).get("pack") or []
    if not pack:
        return ""
    lines = [
        "## Recall — prior outcomes for similar nodes - the gate decides (advisory only)",
        "Prior outcomes for similar nodes - the gate decides. Recall is advisory context only; it never gates dispatch.",
        *(f"- [{item.get('kind', 'outcome')}] {item.get('text', '')}" for item in pack),
    ]
    return "\n" + "\n".join(lines) + "\n"


def _present_of(run: Mapping[str, Any]) -> bool:
    for container_key in ("notes_json", "notes"):
        container = run.get(container_key)
        if isinstance(container, Mapping):
            recall = container.get("recall")
            if isinstance(recall, Mapping) and "present" in recall:
                return bool(recall["present"])
    recall = run.get("recall")
    if isinstance(recall, Mapping) and "present" in recall:
        return bool(recall["present"])
    if "recall_present" in run:
        return bool(run["recall_present"])
    return False


def _rework_loops_of(run: Mapping[str, Any]) -> int:
    for key in ("rework_loops", "rework_count", "rework"):
        value = run.get(key)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
    return 0


def _stats(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    reworked = sum(1 for row in rows if _rework_loops_of(row) > 0)
    return {
        "rework_rate": reworked / n if n else 0.0,
        "first_pass_rate": (n - reworked) / n if n else 0.0,
        "n": n,
    }


def compare(runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """With/without-pack delta over task outcomes (pure function over rows).

    Groups rows by ``notes.recall.present``: a row is reworked when its
    ``rework_loops`` (or ``rework_count``) is positive; ``first_pass_rate`` is
    the share of rows with no rework. Returns
    ``{"with_pack": {rework_rate, first_pass_rate, n}, "without_pack": {...}}``.
    """
    with_pack = [r for r in runs if _present_of(r)]
    without_pack = [r for r in runs if not _present_of(r)]
    return {"with_pack": _stats(with_pack), "without_pack": _stats(without_pack)}
