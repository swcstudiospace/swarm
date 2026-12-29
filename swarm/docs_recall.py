"""Docs-plane (LightRAG) recall with measured freshness (E9, SPE-47422).

Phase 5 of the Swarm 20-enhancement programme, Wave W2. The docs plane
is LightRAG, owned by Substrate; Swarm holds no LightRAG client or
credential. Every read here transits Substrate's MCP surface through
:mod:`swarm.substrate_client` — the docs function of the recall surface
(`swarm/recall.py`'s ``_RECALL_FUNCTIONS`` names ``docs`` alongside
``memory`` and ``embeddings``):

* ``docs_search`` — the docs plane's own search door. Its reply names
  the corpus it was answered under (``corpus_root`` / ``corpus_count``)
  and says so when it is degraded (``degraded`` + ``reason``, e.g. a
  Hindsight fallback while the LightRAG breaker is open).
* ``corpus_status`` — the corpus manifest's status: ``active`` /
  ``total`` item counts, ``lastIngestAt`` (the corpus as-of signal),
  ``lagSeconds`` and ``manifestVersion``.

The laws:

* **Freshness is measured, never assumed.** :func:`fetch_docs` records
  a ``freshness`` measurement in every answer: the corpus as-of
  timestamp *as the server reported it*, the age computed against the
  caller's clock at measure time, the lag the server reported, and
  the item count. A plane whose as-of cannot be read is
  ``unmeasured`` — never silently fresh.
* **Stale or degraded degrades the brief, labelled.** An as-of older
  than ``max_age_s`` is ``stale``; a degraded search reply is
  ``degraded``; an absent plane is ``absent``. Each lands as a
  {"function": "docs", "window", "fallback"} degradation entry —
  the same triple shape the brief and the recall layer already use —
  and the rendered section carries the label in words.
* **Advisory, fail-open.** Like recall, docs recall never raises and
  never gates dispatch: the brief informs, the gate decides.
"""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import islice
from typing import Any, Mapping

from . import substrate_client

__all__ = ["DEFAULT_MAX_AGE_S", "fetch_docs", "measure_freshness", "render_docs_section"]

DEFAULT_MAX_AGE_S = 24 * 60 * 60
"""A corpus whose newest ingest is older than this is stale (24h)."""

MAX_DOC_ITEMS = 10
_TEXT_MAX = 1000
_DOCS_WINDOW = "brief-docs"


def _degradation(fallback: str) -> dict[str, str]:
    return {"function": "docs", "window": _DOCS_WINDOW, "fallback": fallback}


def _parse_ts(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp the server reported; None when unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def measure_freshness(status: Mapping[str, Any] | None, *, now: datetime | None = None, max_age_s: float = DEFAULT_MAX_AGE_S) -> dict[str, Any]:
    """The freshness measurement for one corpus_status reply.

    Pure: no I/O, never raises. ``state`` is ``fresh`` only when an
    as-of timestamp was actually read and its measured age is within
    ``max_age_s``; ``stale`` when the measured age exceeds it;
    ``unmeasured`` when the reply carried no usable as-of (absent
    reply, missing or unparseable field) — the absence of evidence is
    recorded as such, never rounded up to fresh.
    """
    measured_at = _now(now)
    freshness: dict[str, Any] = {
        "state": "unmeasured",
        "as_of": None,
        "age_s": None,
        "lag_s": None,
        "item_count": None,
        "total": None,
        "manifest_version": None,
        "max_age_s": max_age_s,
        "measured_at": measured_at.isoformat(),
    }
    if not isinstance(status, Mapping):
        return freshness
    active = status.get("active")
    if isinstance(active, int) and not isinstance(active, bool):
        freshness["item_count"] = active
    total = status.get("total")
    if isinstance(total, int) and not isinstance(total, bool):
        freshness["total"] = total
    lag = status.get("lagSeconds")
    if isinstance(lag, (int, float)) and not isinstance(lag, bool):
        freshness["lag_s"] = lag
    version = status.get("manifestVersion")
    if isinstance(version, int) and not isinstance(version, bool):
        freshness["manifest_version"] = version
    as_of_raw = status.get("lastIngestAt")
    as_of = _parse_ts(as_of_raw)
    if as_of is None:
        return freshness
    freshness["as_of"] = as_of_raw if isinstance(as_of_raw, str) else as_of.isoformat()
    age_s = max(0.0, (measured_at - as_of).total_seconds())
    freshness["age_s"] = age_s
    freshness["state"] = "fresh" if age_s <= max_age_s else "stale"
    return freshness


def _report_docs_outcome(ok: bool, kind: str) -> None:
    """Fold one docs outcome into the capability map; silent no-op when absent."""
    try:
        from swarm import store_capabilities as caps
    except Exception:  # noqa: BLE001 - sibling accounting never disturbs recall
        return
    fn = getattr(caps, "report_outcome", None)
    if not callable(fn):
        return
    try:
        fn("docs", ok, kind)
    except Exception:  # noqa: BLE001
        pass


def _item(chunk: Any) -> dict[str, Any] | None:
    if not isinstance(chunk, Mapping):
        return None
    snippet = chunk.get("snippet")
    if not isinstance(snippet, str) or not snippet.strip():
        return None
    item: dict[str, Any] = {"text": snippet.strip()[:_TEXT_MAX], "plane": "docs"}
    item.update(
        (key, value.strip())
        for key in ("title", "source_url", "dataset")
        if isinstance(value := chunk.get(key), str) and value.strip()
    )
    return item


def _items(reply: Mapping[str, Any], limit: int) -> list[dict[str, Any]]:
    chunks = reply.get("chunks")
    if not isinstance(chunks, list):
        return []
    # max(): a limit below one still admits the first usable chunk.
    return list(islice(filter(None, map(_item, chunks)), max(limit, 1)))


def fetch_docs(query: str, env: Mapping[str, str] | None = None, *, limit: int = MAX_DOC_ITEMS, max_age_s: float = DEFAULT_MAX_AGE_S, now: datetime | None = None) -> dict[str, Any]:
    """Fetch docs-plane material for query with its freshness measured.

    Returns {"items", "source", "freshness", "degradations", ...}:
    source is docs (a live, non-degraded docs reply),
    degraded (the plane answered degraded — e.g. a fallback served
    in LightRAG's place — or the freshness measurement reads stale),
    or absent (substrate off, no answer, or no items). freshness
    is :func:`measure_freshness`'s record, extended with the search
    reply's own corpus signals (``corpus_root`` / ``corpus_count``)
    when it carried them. Never raises; never gates dispatch.
    """
    try:
        if not substrate_client.enabled(env):
            return {
                "items": [],
                "source": "absent",
                "freshness": measure_freshness(None, now=now, max_age_s=max_age_s),
                "degradations": [_degradation("substrate-off")],
            }
        status = substrate_client.mcp_call("corpus_status", {}, env)
        freshness = measure_freshness(status, now=now, max_age_s=max_age_s)
        degradations: list[dict[str, str]] = []
        if status is None:
            degradations.append(_degradation("freshness-unmeasured"))
        elif freshness["state"] == "unmeasured":
            degradations.append(_degradation("freshness-unmeasured"))
        elif freshness["state"] == "stale":
            degradations.append(_degradation("stale-docs-plane"))

        reply = substrate_client.mcp_call_json("docs_search", {"question": str(query or "")}, env)
        if not isinstance(reply, Mapping):
            _report_docs_outcome(False, "unreachable")
            degradations.append(_degradation("docs-plane-unavailable"))
            return {"items": [], "source": "absent", "freshness": freshness, "degradations": degradations}
        corpus_count = reply.get("corpus_count")
        if isinstance(corpus_count, int) and not isinstance(corpus_count, bool):
            freshness["corpus_count"] = corpus_count
        corpus_root = reply.get("corpus_root")
        if isinstance(corpus_root, str) and corpus_root.strip():
            freshness["corpus_root"] = corpus_root.strip()
        items = _items(reply, max(1, min(MAX_DOC_ITEMS, int(limit))))
        plane_degraded = reply.get("degraded") is True
        if plane_degraded:
            reason = reply.get("reason")
            entry = _degradation("docs-plane-degraded")
            if isinstance(reason, str) and reason.strip():
                entry["reason"] = reason.strip()[:200]
            degradations.append(entry)
        _report_docs_outcome(bool(items) and not plane_degraded, "ok" if items and not plane_degraded else "degraded")
        if not items:
            if not any(d["fallback"] == "docs-plane-degraded" for d in degradations):
                degradations.append(_degradation("absent-docs"))
            return {"items": [], "source": "absent", "freshness": freshness, "degradations": degradations}
        source = "degraded" if (plane_degraded or freshness["state"] != "fresh") else "docs"
        return {"items": items, "source": source, "freshness": freshness, "degradations": degradations}
    except Exception:  # noqa: BLE001 - fail-open: docs recall is advisory only
        return {
            "items": [],
            "source": "absent",
            "freshness": measure_freshness(None, now=now, max_age_s=max_age_s),
            "degradations": [_degradation("docs-plane-unavailable")],
        }


def _item_line(item: Any) -> str:
    line = f"- {item.get('text', '')}"
    source_url = item.get("source_url")
    if isinstance(source_url, str) and source_url.strip():
        line += f" (source: {source_url.strip()})"
    return line


def render_docs_section(docs: Mapping[str, Any] | None) -> str:
    """The brief's ## Docs block; "" when there are no items.

    The freshness measurement renders with the material — as-of, age
    and item count — and a stale or degraded plane is labelled in the
    section itself, the way the recall layer labels a stale pack.
    """
    items = (docs or {}).get("items") or []
    if not items:
        return ""
    freshness = (docs or {}).get("freshness")
    freshness = freshness if isinstance(freshness, Mapping) else {}
    lines = ["## Docs — corpus material (advisory only; the gate decides)"]
    as_of = freshness.get("as_of")
    age_s = freshness.get("age_s")
    count = freshness.get("item_count")
    state = freshness.get("state") or "unmeasured"
    signal = f"docs freshness: {state}"
    if isinstance(as_of, str) and as_of:
        signal += f"; corpus as of {as_of}"
    if isinstance(age_s, (int, float)) and not isinstance(age_s, bool):
        signal += f" (age {age_s:.0f}s)"
    if isinstance(count, int) and not isinstance(count, bool):
        signal += f"; {count} active documents"
    lines.append(f"({signal})")

    lines.extend(_item_line(item) for item in items)
    if state == "stale":
        lines.append("(stale: the docs corpus as-of is older than the freshness bound; treat this material as possibly out of date)")
    if (docs or {}).get("source") == "degraded":
        lines.append("(degraded: the docs plane answered degraded; this material may not be the plane's own)")
    return "\n" + "\n".join(lines) + "\n"
