"""Per-process generation-checked frontier view (X4 hot cache plane).

``read()`` is the consumer contract for the cached frontier: it tries an
injected view branch first and falls back to the index truth on any miss.
The view branch is a probe point for a future fabric view tool — it is only
ever the injected ``view_fetch`` callable, never a hardcoded tool name
(no graph-view cache tool exists on the Substrate surface; verified absent).

Laws (PLAN X4):

- Every cached entry carries its generation; a generation mismatch, an
  absent entry, a view outage, or an X1-cache-down map state all take the
  index-true path with the degradation marked.
- The index always wins: a view entry only serves a read when its
  generation equals the last generation learned from index truth. A stale
  (forged or bumped-past) entry can therefore never yield a frontier that
  would justify an unheld claim; same-generation forgery is out of scope
  here and belongs to the claim-time holder check (``claim_map`` /
  ``claim_via_fabric`` dependency, named not called).
- Per-process view only (degraded mode): ``_GENERATIONS`` is a plain
  process-local dict. E11 (SPE-47422) adds the real shared plane:
  :func:`publish_frontier` / :func:`fabric_view_fetch` /
  :func:`read_via_fabric` put the frontier entry on the fabric cache
  plane (``swarm.fabric_cache``, DragonflyDB/Redis) so it is shared
  cross-session and cross-process. The generation discipline is
  unchanged -- the plane entry is a copy; the index still teaches the
  generation and still wins on any mismatch, and a plane outage takes
  the same labelled index fallback as any other view outage.
- Fail-open: the view branch never raises; the index branch is truth and
  its errors propagate (there is nothing safer to fall back to).

Card dependencies (missing surfaces, named not assumed): a fabric
graph-view read tool, presence keys, a shared generation schema (the
per-process schema here is ``entry["generation"]`` learned only from
index results), and the claim-time index holder check.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

__all__ = [
    "CACHE_DEGRADED",
    "FALLBACK",
    "WINDOW",
    "current_generation",
    "fabric_view_fetch",
    "note_generation",
    "publish_frontier",
    "read",
    "read_via_fabric",
    "reset",
]

#: Degradation window/fallback labels, matching the fabric triple shape
#: ``{"function", "window", "fallback"}`` consumed by handover records.
WINDOW = "hot-cache-read"
FALLBACK = "index-truth"

#: Record marking a read that fell back to the index truth.
CACHE_DEGRADED = {"function": "cache", "window": WINDOW, "fallback": FALLBACK}

_MISSING: Any = object()

# Per-process only: graph_id -> last generation learned from index truth.
# Never shared across sessions; the index always re-teaches it.
_GENERATIONS: dict[str, Any] = {}


def reset() -> None:
    """Forget every learned generation (plan start, tests)."""
    _GENERATIONS.clear()


def note_generation(graph_id: str, generation: Any) -> None:
    """Record ``generation`` as index truth for ``graph_id``."""
    _GENERATIONS[str(graph_id)] = generation


def current_generation(graph_id: str) -> Any:
    """Last index-taught generation for ``graph_id`` (``None`` when unknown)."""
    return _GENERATIONS.get(str(graph_id))


def _cache_down() -> bool:
    """Whether the X1 map marks the cache function down/degraded.

    Defensive: an absent sibling map (or any error) means "not down",
    so the view branch stays available. Fail-open by design.
    """
    try:
        from swarm import store_capabilities
    except Exception:
        return False
    try:
        get = getattr(store_capabilities, "get", None)
        if not callable(get):
            return False
        return get("cache") in ("down", "degraded")
    except Exception:
        return False


def _index_truth(
    graph_id: str,
    local_ready: list[str],
    index_fetch: Callable[[], Any] | None,
) -> dict[str, Any]:
    """Index-direct frontier; the default reuses ``fabric.check_frontier``."""
    if index_fetch is not None:
        result = index_fetch()
    else:
        from swarm import fabric

        result = fabric.check_frontier(graph_id, local_ready)
    return dict(result) if isinstance(result, Mapping) else {}


def read(
    graph_id: str,
    local_ready: Any,
    view_fetch: Callable[[], Any] | None = None,
    index_fetch: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Read the frontier for ``graph_id`` through the generation-checked view.

    ``local_ready`` is the local ready-id iterable. ``view_fetch`` is a
    zero-argument callable returning the cached entry mapping (or ``None``);
    the view branch runs only when it is provided and answers. ``index_fetch``
    is a zero-argument callable returning the index truth mapping; when
    omitted, ``fabric.check_frontier(graph_id, local_ready)`` is reused.

    A view hit returns ``source: "view"`` with ``degraded: False``. Any
    miss returns the index truth with ``source: "index"``, ``degraded:
    True``, a ``degradations`` entry for the cache function, and a
    ``cache_reason`` naming the miss (``cache-down``, ``view-outage``,
    ``view-absent``, ``generation-unknown`` or ``generation-mismatch``).
    A view-hit ``cache_reason`` is ``"view-hit"``.
    """
    gid = str(graph_id)
    local = sorted({str(node) for node in (local_ready or []) if node})

    def _fallback(reason: str) -> dict[str, Any]:
        record = _index_truth(gid, local, index_fetch)
        generation = record.get("generation", _MISSING)
        if generation is not _MISSING:
            note_generation(gid, generation)
            known: Any = generation
        else:
            known = current_generation(gid)
        merged = list(record.get("degradations") or [])
        merged.append(dict(CACHE_DEGRADED))
        record["source"] = "index"
        record["degraded"] = True
        record["degradations"] = merged
        record["cache_reason"] = reason
        record["generation"] = known
        record.setdefault("local_ready", local)
        return record

    if _cache_down():
        return _fallback("cache-down")

    if view_fetch is None or not callable(view_fetch):
        return _fallback("view-absent")
    try:
        entry = view_fetch()
    except Exception:
        return _fallback("view-outage")
    if not isinstance(entry, Mapping):
        return _fallback("view-absent")

    known = current_generation(gid)
    entry_generation = entry.get("generation", _MISSING)
    if known is None or entry_generation is _MISSING:
        # Cold view (or an entry without a generation stamp): only the
        # index can teach us the current generation. Never learn from
        # the view itself — a forged entry must not become truth.
        return _fallback("generation-unknown")
    if entry_generation != known:
        return _fallback("generation-mismatch")

    fabric_ready = sorted({str(node) for node in (entry.get("fabric_ready") or []) if node})
    drift_section = entry.get("drift")
    drift: dict[str, Any] | None
    if set(fabric_ready) == set(local):
        status = "agree"
        drift = dict(drift_section) if isinstance(drift_section, Mapping) else None
    else:
        status = "drift"
        drift = dict(drift_section) if isinstance(drift_section, Mapping) else {}
        drift["fabric_ready"] = fabric_ready
        drift["local_ready"] = local
    health = entry.get("health")
    return {
        "status": status,
        "fabric_ready": fabric_ready,
        "local_ready": local,
        "drift": drift,
        "health": dict(health) if isinstance(health, Mapping) else {},
        "source": "view",
        "degraded": False,
        "cache_reason": "view-hit",
        "generation": known,
    }


# ---- E11: the frontier entry on the real fabric cache plane -------------------


def _frontier_key(graph_id: str) -> str:
    return f"frontier:{graph_id}"


def publish_frontier(graph_id: str, entry: Mapping[str, Any], client: Any = None, env: Any = None) -> bool:
    """Publish a frontier entry to the fabric cache plane.

    Returns ``True`` when the plane accepted the entry. ``False`` is
    the honest degraded signal (no plane configured, plane down): the
    caller keeps its local/index path and labels it. Never raises.
    The entry is a copy -- index truth remains re-derivable without it.
    """
    try:
        from swarm import fabric_cache as fc

        plane = client if client is not None else fc.connect_from_env(env)
        if plane is None:
            return False
        plane.set_json(_frontier_key(str(graph_id)), dict(entry))
        return True
    except Exception:
        return False


def fabric_view_fetch(graph_id: str, client: Any = None, env: Any = None) -> Callable[[], Any] | None:
    """A ``view_fetch`` for :func:`read` backed by the fabric cache plane.

    Returns ``None`` when no plane is reachable (the read then takes
    the labelled ``view-absent`` index fallback). The returned callable
    raises on a mid-read plane failure, which :func:`read` already maps
    to the labelled ``view-outage`` index fallback -- never a false hit.
    """
    try:
        from swarm import fabric_cache as fc

        plane = client if client is not None else fc.connect_from_env(env)
        if plane is None:
            return None
        key = _frontier_key(str(graph_id))

        def _fetch() -> Any:
            return plane.get_json(key)

        return _fetch
    except Exception:
        return None


def read_via_fabric(
    graph_id: str,
    local_ready: Any,
    client: Any = None,
    env: Any = None,
    index_fetch: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Read the frontier through the shared fabric cache plane (E11).

    The view branch is the plane entry published by
    :func:`publish_frontier`; every miss/outage/mismatch takes the
    ordinary labelled index fallback in :func:`read`.
    """
    return read(graph_id, local_ready, view_fetch=fabric_view_fetch(graph_id, client=client, env=env), index_fetch=index_fetch)
