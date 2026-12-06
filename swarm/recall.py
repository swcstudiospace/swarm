"""Recall-fed lanes (W7): advisory memory packs for lane assignments.

Fail-open contract: recall is advisory only. ``fetch_pack`` never raises and never
gates dispatch — when the substrate is off, down or answers badly it returns an
empty pack with ``source: "absent"`` and the caller renders no recall section.

A pack item is ``{"kind": "outcome" | "lesson" | "rework-cause", "text": str}``;
when the memory_search entry metadata marks lane origin the item also carries
``"origin": "lane-writeback"`` and the entry ``"id"`` (absent otherwise — never
invented); the runner records ``notes["recall"] = {"present": bool, "items": n}``
per task so the with/without-pack delta stays measurable, and the milestone
SUMMARY uses :func:`compare` over task outcomes grouped by
``notes.recall.present`` (plus ``origin_reconsumed`` counts when nonzero).
"""

from __future__ import annotations

from typing import Any, Mapping

from . import embedding_reach, substrate_client

PACK_KINDS = ("outcome", "lesson", "rework-cause")
MAX_PACK_ITEMS = 10
PACK_LIMIT = 10
_TEXT_MAX = 1000

# ---- SW-7 dual-plane provenance ------------------------------------------------
# Pack items carry ``"plane"`` when the reach's reply named the serving
# plane (see swarm/embedding_reach.py); the capability map tracks the
# two planes independently, so one plane out degrades recall planning
# (marked, surviving plane) instead of deferring it — both out still
# defers, via the folded embeddings state.

# ---- X1 store-aware degradation -------------------------------------------------
# The per-function map is the sibling unit's ``swarm/store_capabilities.py``
# (PLAN API: FUNCTIONS, refresh, report_outcome, for_planning/labels); absent
# here, so every read is defensive. ``fetch_pack`` serves the last-good pack
# marked stale (never fresh) while memory/docs are down or recall planning is
# deferred for embeddings; the process cache is bounded and advisory only.
_RECALL_FUNCTIONS = ("memory", "docs", "embeddings")

_DOWN_STATES = frozenset({"down", "degraded", "unavailable", "error", "timeout", "refused", "offline"})

_RECALL_WINDOW = "recall-fetch"
_DEFER_REASON = "defer-recall-planning"
_DEFER_FALLBACK = "defer-recall-planning"
_STALE_FALLBACK = "stale-cache"

_LAST_GOOD_MAX = 128
_LAST_GOOD: dict[str, list[dict[str, str]]] = {}


def reset_cache() -> None:
    """Forget last-good packs (tests; a fresh process starts empty anyway)."""
    _LAST_GOOD.clear()


def _is_down(value: Any) -> bool:
    """A map state value meaning down/degraded (also handles ``"func: state"`` labels)."""
    if not isinstance(value, str):
        return False
    state = value.rpartition(": ")[2] if ": " in value else value
    return state.strip().lower() in _DOWN_STATES


def _map_states() -> dict[str, str]:
    """Per-function states from the sibling map; {} when absent. Read-only, never raises."""
    try:
        try:
            from swarm import store_capabilities as caps
        except Exception:  # noqa: BLE001 - sibling unit not landed yet
            return {}
        for attr in ("unavailable", "for_planning", "labels"):
            fn = getattr(caps, attr, None)
            if not callable(fn):
                continue
            try:
                got = fn()
            except Exception:  # noqa: BLE001 - a map read never disturbs recall
                continue
            if isinstance(got, Mapping):
                nested = got.get("functions")
                states = nested if isinstance(nested, Mapping) else got
                return {key: value for key, value in states.items() if isinstance(key, str) and isinstance(value, str)}
        return {}
    except Exception:  # noqa: BLE001 - fail-open
        return {}


def _down_entries(states: Mapping[str, Any], window: str, fallback: str) -> list[dict[str, str]]:
    """Degradation entries for down/degraded recall functions, in _RECALL_FUNCTIONS order."""
    if not isinstance(states, Mapping):
        return []
    return [{"function": func, "window": window, "fallback": fallback} for func in _RECALL_FUNCTIONS if _is_down(states.get(func))]


def _report_outcome(function: str, ok: bool, kind: str) -> None:
    """One call signal to the sibling map (PLAN: report_outcome); silent no-op when absent."""
    try:
        from swarm import store_capabilities as caps
    except Exception:  # noqa: BLE001 - sibling absent
        return
    fn = getattr(caps, "report_outcome", None)
    if not callable(fn):
        return
    try:
        fn(function, ok, kind)
    except Exception:  # noqa: BLE001 - map accounting never disturbs the caller
        pass


def _report_plane(pack: list[dict[str, Any]]) -> None:
    """Fold the serving plane's success into the map (SW-7); silent no-op when unnamed."""
    try:
        plane = None
        for item in pack:
            if isinstance(item, Mapping) and isinstance(item.get("plane"), str):
                plane = item["plane"]
                break
        if plane is None:
            return
        from swarm import store_capabilities as caps

        fn = getattr(caps, "report_plane_outcome", None)
        if callable(fn):
            fn(plane, True, "ok")
    except Exception:  # noqa: BLE001 - map accounting never disturbs recall
        pass


def _remember(node: str, pack: list[dict[str, Any]]) -> None:
    """Cache the last-good pack for stale fallback; bounded, never raises."""
    try:
        if node not in _LAST_GOOD and len(_LAST_GOOD) >= _LAST_GOOD_MAX:
            _LAST_GOOD.pop(next(iter(_LAST_GOOD)))
        _LAST_GOOD[node] = [dict(item) for item in pack]
    except Exception:  # noqa: BLE001 - the cache never disturbs recall
        pass


def _cached(node: str) -> list[dict[str, Any]] | None:
    """A copy of the last-good pack for ``node``, or None; never raises."""
    try:
        hit = _LAST_GOOD.get(node)
        return [dict(item) for item in hit] if hit is not None else None
    except Exception:  # noqa: BLE001 - fail-open
        return None


def planning_state(env: Mapping[str, str] | None = None, _states: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Whether recall planning should proceed (the scheduling path hook for X1).

    Embeddings down/degraded defers recall planning: ``{"proceed": False,
    "reason": "defer-recall-planning", ...}`` with a handover-grade
    ``"degradations"`` entry. Read-only (never refreshes the map, never calls
    the substrate); ``{"proceed": True, ...}`` otherwise. Never raises.
    """
    try:
        states = _states if isinstance(_states, Mapping) else _map_states()
        state = states.get("embeddings") if isinstance(states, Mapping) else None
        # SW-7 (F2): when the map holds plane facts, the planes decide —
        # one plane serving means recall planning proceeds on it (marked
        # with the out plane's degradation entry); every known plane out
        # defers. With no plane facts the pre-SW-7 function-state rule
        # below applies unchanged (embeddings down OR degraded defers).
        plane_states = embedding_reach.plane_states()
        known = {plane: plane_states.get(plane, "") for plane in embedding_reach.PLANES if plane_states.get(plane)}
        if known:
            if any(value.strip().lower() == "up" for value in known.values()):
                entries = embedding_reach.degradation_entries(_RECALL_WINDOW)
                return {"proceed": True, "reason": None, "function": None, "degradations": entries}
            if all(value.strip().lower() in _DOWN_STATES for value in known.values()) and len(known) == len(embedding_reach.PLANES):
                return {
                    "proceed": False,
                    "reason": _DEFER_REASON,
                    "function": "embeddings",
                    "degradations": [{"function": "embeddings", "window": _RECALL_WINDOW, "fallback": _DEFER_FALLBACK}],
                }
        if isinstance(state, str) and state.strip().lower() in _DOWN_STATES:
            return {
                "proceed": False,
                "reason": _DEFER_REASON,
                "function": "embeddings",
                "degradations": [{"function": "embeddings", "window": _RECALL_WINDOW, "fallback": _DEFER_FALLBACK}],
            }
        return {"proceed": True, "reason": None, "function": None, "degradations": []}
    except Exception:  # noqa: BLE001 - fail-open: proceed when the check itself fails
        return {"proceed": True, "reason": None, "function": None, "degradations": []}


def _unavailable(node_id: str, node: str, states: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """Failed-fetch answer: stale-if-cached (marked), else absent. Never raises."""
    try:
        _report_outcome("memory", False, kind)
        entries = _down_entries(states, _RECALL_WINDOW, _STALE_FALLBACK)
        cached = _cached(node)
        if cached is None:
            if not entries:
                return {"pack": [], "source": "absent", "node_id": node_id}
            return {"pack": [], "source": "absent", "node_id": node_id, "degradations": entries}
        if not any(entry["function"] == "memory" for entry in entries):
            entries = [*entries, {"function": "memory", "window": _RECALL_WINDOW, "fallback": _STALE_FALLBACK}]
        return {"pack": cached, "source": "stale", "stale": True, "node_id": node_id, "degradations": entries}
    except Exception:  # noqa: BLE001 - fail-open
        return {"pack": [], "source": "absent", "node_id": node_id}


def _deferred(node_id: str, node: str, states: Mapping[str, Any], plan: Mapping[str, Any]) -> dict[str, Any]:
    """Embeddings-down answer: stale-if-cached, else absent, always marked deferred. Never raises."""
    try:
        entries = plan.get("degradations") or _down_entries(states, _RECALL_WINDOW, _DEFER_FALLBACK)
        cached = _cached(node)
        if cached is None:
            return {"pack": [], "source": "absent", "node_id": node_id, "deferral": _DEFER_REASON, "degradations": list(entries)}
        return {
            "pack": cached,
            "source": "stale",
            "stale": True,
            "node_id": node_id,
            "deferral": _DEFER_REASON,
            "degradations": list(entries),
        }
    except Exception:  # noqa: BLE001 - fail-open
        return {"pack": [], "source": "absent", "node_id": node_id}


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


LANE_WRITEBACK_ORIGIN = "lane-writeback"


def _swarm_surface_writer(value: object) -> bool:
    """True when a ``writer`` value names a swarm lane surface (``swarm-aNN-<lane>``)."""
    if not isinstance(value, str):
        return False
    head, dash, rest = value.strip().partition("-")
    if head != "swarm" or not dash:
        return False
    seat, dash2, _lane = rest.partition("-")
    return bool(dash2) and len(seat) == 3 and seat.startswith("a") and seat[1:].isdigit()


def _entry_origin(entry: Mapping[str, Any]) -> str | None:
    """Lane-writeback marker on a memory_search entry, or None when absent.

    Discovery (FakeSubstrate + entry helpers in tests/test_swarm_memory.py):
    search entries carry ``id``/``kind``/``subject``/``version``/``scope``/``text``
    (plus ``superseded_by``); ``writer`` is reported on memory_write results.
    No lane-origin field exists on the wire today, so only real fields are read
    and a missing marker means absent — never invented. An entry marks lane
    origin with an explicit ``origin`` marker equal to ``"lane-writeback"``, or
    with a ``writer`` naming a swarm lane surface.
    """
    if entry.get("origin") == LANE_WRITEBACK_ORIGIN:
        return LANE_WRITEBACK_ORIGIN
    if _swarm_surface_writer(entry.get("writer")):
        return LANE_WRITEBACK_ORIGIN
    return None


def fetch_pack(node_id: str, archetype: str = "", env: Mapping[str, str] | None = None, *, limit: int = PACK_LIMIT) -> dict[str, Any]:
    """Fetch the advisory recall pack for a node.

    Returns ``{"pack": [...], "source": "memory" | "stale" | "absent", ...}``:
    ``"memory"`` is a fresh Hindsight pack, ``"stale"`` is the last-good pack
    served from the process cache while memory/docs are down or recall planning
    is deferred (marked with ``"stale": True``, never fresh), ``"absent"`` is
    an empty pack when the substrate is off, down or answers badly with nothing
    cached. A stale or deferred answer carries ``"degradations"``
    (``{"function", "window", "fallback"}`` entries) for the handover; a clean
    absent/memory answer keeps the exact pre-X1 shape. It never raises and
    never gates dispatch.
    """
    node = str(node_id or "")
    try:
        # memory surfaces via the substrate's memory_search MCP surface (the
        # swarm memory door is substrate_client; memory.py wraps the same call).
        if not substrate_client.enabled(env):
            return {"pack": [], "source": "absent", "node_id": node_id}
        states = _map_states()
        plan = planning_state(env, _states=states)
        if not plan["proceed"]:
            return _deferred(node_id, node, states, plan)
        query = " ".join(part for part in (str(node_id or ""), str(archetype or "")) if part).strip()
        got = substrate_client.mcp_call_json("memory_search", {"query": query, "limit": max(1, min(100, int(limit)))}, env)
        if not isinstance(got, list):
            return _unavailable(node_id, node, states, "unusable-reply")
        pack: list[dict[str, Any]] = []
        for entry in got:
            if not isinstance(entry, dict):
                continue
            text = _entry_text(entry)
            if not text:
                continue
            item: dict[str, Any] = {"kind": _classify(entry, text), "text": text[:_TEXT_MAX]}
            if _entry_origin(entry) is not None:
                item["origin"] = LANE_WRITEBACK_ORIGIN
                entry_id = entry.get("id")
                if isinstance(entry_id, str) and entry_id.strip():
                    item["id"] = entry_id.strip()
            plane = embedding_reach.plane_of(entry)
            if plane is not None:
                item["plane"] = plane
            pack.append(item)
            if len(pack) >= MAX_PACK_ITEMS:
                break
        _remember(node, pack)
        _report_outcome("memory", True, "ok")
        _report_plane(pack)
        answer: dict[str, Any] = {"pack": pack, "source": "memory", "node_id": node_id}
        degradations = plan.get("degradations")
        if isinstance(degradations, list) and degradations:
            answer["degradations"] = list(degradations)
        return answer
    except Exception:  # noqa: BLE001 - fail-open: recall is advisory only, never gates dispatch
        return _unavailable(node_id, node, _map_states(), "unreachable")


def _render_item(item: Mapping[str, Any]) -> str:
    """One pack bullet; origin-marked items cite their origin (and entry id).

    SW-7: an item whose embedding the reach served on a named plane
    cites that plane too (``plane: mac``) — provenance, never decoration:
    the field exists only when the reply named the plane.
    """
    line = f"- [{item.get('kind', 'outcome')}] {item.get('text', '')}"
    cites: list[str] = []
    if item.get("origin"):
        cite = str(item["origin"])
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id.strip():
            cite += f", {item_id.strip()}"
        cites.append(cite)
    plane = item.get("plane")
    if isinstance(plane, str) and plane.strip():
        cites.append(f"plane: {plane.strip()}")
    if cites:
        line += f" ({', '.join(cites)})"
    return line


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
        *(_render_item(item) for item in pack),
    ]
    if (pack_dict or {}).get("stale") is True or (pack_dict or {}).get("source") == "stale":
        lines.append("(stale: served from cache while memory/docs were unavailable; advisory only, never coordination truth)")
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


def _origin_reconsumed_of(run: Mapping[str, Any]) -> int:
    """Re-consumed lane-writeback items recorded for a run, else 0.

    The runner records ``notes["recall"] = {"present": bool, "items": n}``;
    runs that consumed origin-marked pack items additionally record
    ``"origin_items"`` (a count) or ``"origins"`` (the re-consumed item ids).
    Anything else means none re-consumed — never inferred, never raised.
    """
    for container_key in ("notes_json", "notes"):
        container = run.get(container_key)
        if isinstance(container, Mapping):
            recall = container.get("recall")
            if isinstance(recall, Mapping):
                direct = recall.get("origin_items")
                if isinstance(direct, bool):
                    pass  # malformed: fall through, never inferred
                elif isinstance(direct, (int, float)):
                    return max(0, int(direct))
                listed = recall.get("origins")
                if isinstance(listed, list):
                    return len(listed)
    return 0


def compare(runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """With/without-pack delta over task outcomes (pure function over rows).

    Groups rows by ``notes.recall.present``: a row is reworked when its
    ``rework_loops`` (or ``rework_count``) is positive; ``first_pass_rate`` is
    the share of rows with no rework. Returns
    ``{"with_pack": {rework_rate, first_pass_rate, n}, "without_pack": {...}}``,
    plus ``"origin_reconsumed": {"with_pack": int, "without_pack": int}`` only
    when at least one run re-consumed lane-writeback items (absent otherwise,
    so packs without origin stay byte-identical).
    """
    with_pack = [r for r in runs if _present_of(r)]
    without_pack = [r for r in runs if not _present_of(r)]
    out: dict[str, Any] = {"with_pack": _stats(with_pack), "without_pack": _stats(without_pack)}
    with_origin = sum(_origin_reconsumed_of(r) for r in with_pack)
    without_origin = sum(_origin_reconsumed_of(r) for r in without_pack)
    if with_origin or without_origin:
        out["origin_reconsumed"] = {"with_pack": with_origin, "without_pack": without_origin}
    return out
