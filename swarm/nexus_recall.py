"""Nexus-routed recall blended into assignment packs (E8, SPE-47422).

Phase 5 of the Swarm 20-enhancement programme, Wave W2. Absorbs
SPE-46136. Before E8, assignment packs came from Hindsight alone
(``swarm/recall.py``) and the blend in ``swarm/recall_blend.py`` was a
local IDF stand-in whose real surface scores only "can be supplied by
the caller". E8 routes recall through the real surfaces, all read
through Substrate's MCP surface (Swarm holds no store client):

* ``memory_search`` — Hindsight, the derived-memory plane.
* ``nexus_search`` — the Nexus recall surface (Anda Brain's Nexus
  planes, read-only from Swarm's side).
* ``docs_search`` — the docs plane, blended as a third source.

Every returned item carries per-source provenance: ``source`` (one of
``hindsight`` / ``nexus`` / ``docs`` / ``local_fallback``) plus a
``provenance`` mapping ``{"source": ..., "score": ...}`` extended with
the reply's own ``id`` / ``plane`` when it named them — real fields
only, never invented. The pack answer carries ``provenance_counts``
(per-source item counts) so a dispatcher can see which plane each
item came from.

Blend: each item's score is the surface's own score when the reply
carried a numeric one, else a rank-decay score (``1/(rank+1)`` within
its source); items are merged and ordered by that score. The local
IDF blend is used only as a labelled fallback: when no live surface
answers, the pack source is ``local_fallback`` and the degradation is
recorded — never presented as a live blend.

Advisory, fail-open: like recall, this never raises and never gates
dispatch.
"""

from __future__ import annotations

import json
from itertools import chain, islice
from pathlib import Path
from typing import Any, Mapping

from . import substrate_client

__all__ = ["SOURCES", "blend_responses", "fetch_blended_pack", "load_recorded_pack", "render_blended_section"]

SOURCES: tuple[str, ...] = ("hindsight", "nexus", "docs")
LOCAL_FALLBACK = "local_fallback"
MAX_PACK_ITEMS = 10
_TEXT_MAX = 1000
_WINDOW = "assignment-pack"

_TOOL_BY_SOURCE = {"hindsight": "memory_search", "nexus": "nexus_search", "docs": "docs_search"}


def _text_of(entry: Mapping[str, Any]) -> str:
    values = (entry.get(key) for key in ("text", "content", "summary", "body", "note", "snippet"))
    return next((value.strip() for value in values if isinstance(value, str) and value.strip()), "")


def _score_of(entry: Mapping[str, Any], rank: int) -> float:
    values = (entry.get(key) for key in ("score", "relevance"))
    return next(
        (min(max(float(value), 0.0), 1.0) for value in values
         if isinstance(value, (int, float)) and not isinstance(value, bool)),
        1.0 / (rank + 1),
    )


def _entries(reply: Any) -> list[Any]:
    if isinstance(reply, list):
        return reply
    if isinstance(reply, Mapping):
        values = (reply.get(key) for key in ("results", "items", "entries", "chunks", "hits"))
        return next((value for value in values if isinstance(value, list)), [])
    return []


def _item(source: str, rank: int, entry: Any) -> dict[str, Any] | None:
    """One pack item from a surface entry; None when the entry carries no text."""
    if not isinstance(entry, Mapping):
        return None
    text = _text_of(entry)
    if not text:
        return None
    provenance: dict[str, Any] = {"source": source, "score": _score_of(entry, rank)}
    provenance.update(
        ("plane" if key == "embedding_plane" else key, value.strip())
        for key in ("id", "plane", "embedding_plane")
        if isinstance(value := entry.get(key), str) and value.strip()
    )
    kind = entry.get("kind")
    item: dict[str, Any] = {
        "kind": str(kind) if isinstance(kind, str) and kind.strip() else "outcome",
        "text": text[:_TEXT_MAX],
        "source": source,
        "provenance": provenance,
    }
    if "id" in provenance:
        item["id"] = provenance["id"]
    return item


def _normalise(source: str, reply: Any, limit: int) -> list[dict[str, Any]]:
    candidates = (_item(source, rank, entry) for rank, entry in enumerate(_entries(reply)))
    # max(): a limit below one still admits the first usable item, as in docs_recall._items.
    return list(islice((item for item in candidates if item is not None), max(limit, 1)))


def blend_responses(responses: Mapping[str, Any], *, limit: int = MAX_PACK_ITEMS) -> dict[str, Any]:
    """Blend per-source surface replies into one pack (pure, no I/O).

    ``responses`` maps a source name to that surface's raw reply.
    Every item keeps its per-source provenance; the answer carries
    ``provenance_counts`` and ``sources`` (the sources that served).
    When no source served an item, the pack is the labelled local
    fallback (empty pack, ``source == "local_fallback"``).
    """
    limit = max(1, min(MAX_PACK_ITEMS, int(limit)))
    batches = {source: _normalise(source, responses.get(source), limit) for source in SOURCES if source in responses}
    served = [source for source, got in batches.items() if got]
    items = sorted(chain.from_iterable(batches.values()), key=lambda item: -float(item["provenance"]["score"]))[:limit]
    counts = {source: sum(1 for item in items if item["source"] == source) for source in SOURCES}
    counts = {k: v for k, v in counts.items() if v}
    if not items:
        return {"pack": [], "source": LOCAL_FALLBACK, "sources": [], "provenance_counts": {},
                "degradations": [{"function": "recall", "window": _WINDOW, "fallback": LOCAL_FALLBACK}]}
    return {"pack": items, "source": "nexus-blend" if "nexus" in served else served[0],
            "sources": served, "provenance_counts": counts, "degradations": []}


def load_recorded_pack(path: str | Path | None = None) -> dict[str, Any]:
    """Load the recorded-response pack (tests; no live Nexus needed)."""
    fixture = Path(path) if path else Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "nexus_recall_recorded.json"
    data = json.loads(Path(fixture).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def fetch_blended_pack(query: str, archetype: str = "", env: Mapping[str, str] | None = None, *, limit: int = MAX_PACK_ITEMS) -> dict[str, Any]:
    """Fetch the Nexus-blended pack for a node. Never raises, never gates."""
    try:
        if not substrate_client.enabled(env):
            return {"pack": [], "source": LOCAL_FALLBACK, "sources": [], "provenance_counts": {},
                    "degradations": [{"function": "recall", "window": _WINDOW, "fallback": "substrate-off"}]}
        q = " ".join(part for part in (str(query or ""), str(archetype or "")) if part).strip()
        args: dict[str, dict[str, Any]] = {"hindsight": {"query": q, "limit": limit}, "nexus": {"query": q, "limit": limit}, "docs": {"question": q}}
        responses: dict[str, Any] = {
            source: reply
            for source in SOURCES
            if (reply := substrate_client.mcp_call_json(_TOOL_BY_SOURCE[source], args[source], env)) is not None
        }
        blended = blend_responses(responses, limit=limit)
        if blended["source"] == LOCAL_FALLBACK:
            blended["degradations"] = [{"function": "recall", "window": _WINDOW, "fallback": LOCAL_FALLBACK}]
        return blended
    except Exception:  # noqa: BLE001 - fail-open: recall is advisory only
        return {"pack": [], "source": LOCAL_FALLBACK, "sources": [], "provenance_counts": {},
                "degradations": [{"function": "recall", "window": _WINDOW, "fallback": LOCAL_FALLBACK}]}


def render_blended_section(pack_dict: Mapping[str, Any] | None) -> str:
    """The assignment's ``## Recall`` blend block; "" when empty.

    Every bullet cites its source — per-source provenance in the
    rendered pack, not only in the data shape.
    """
    pack = (pack_dict or {}).get("pack") or []
    if not pack:
        return ""
    lines = ["## Recall — blended pack (advisory only; the gate decides)"]
    lines.extend(
        f"- [{item.get('kind', 'outcome')}] {item.get('text', '')} (source: {item.get('source', LOCAL_FALLBACK)})"
        for item in pack
    )
    if (pack_dict or {}).get("source") == LOCAL_FALLBACK:
        lines.append("(local fallback: no live recall surface answered; advisory only)")
    return "\n" + "\n".join(lines) + "\n"
