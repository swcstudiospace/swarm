"""The F2 dual embedding plane reach, swarm side (SW-7).

Swarm never embeds directly and holds no store connection: lane recall
and write-back embed *through the substrate's embedding reach*
(Substrate SB-2), which serves two planes — the VPS TEI endpoint
(``vps-tei``) and the operator's Mac Mini endpoint (``mac``). This
module is swarm's adapter over that reach:

- :func:`plane_of` reads the serving plane out of a reach reply
  (a ``memory_search`` entry, a ``memory_write`` result) — real fields
  only, exactly like recall's lane-origin discipline (X2): an explicit
  ``embedding_plane`` / ``plane`` field, at the top level or nested
  under ``provenance`` / ``embeddings`` / ``entry``. A reply that names
  no plane yields ``None`` — provenance is never invented. Until the
  sibling SB-2 landing teaches the reach to report planes, every reply
  yields ``None`` and behaviour is unchanged.
- :func:`plane_states` / :func:`down_planes` / :func:`serving_plane`
  read the X1 capability map's per-plane extension
  (:mod:`swarm.store_capabilities`), defensively: the map absent or
  silent means no plane facts, never an error.
- :func:`degradation_entries` renders the map's down/degraded planes as
  handover-grade degradation entries, so a plane outage shows up as a
  marked capability fact — never as a lane failure.

Fail-open everywhere, standard library only: this module never raises
and never calls the network.
"""

from __future__ import annotations

from typing import Any, Mapping

PLANES: tuple[str, ...] = ("vps-tei", "mac")
"""The F2 embedding planes, primary first."""

PRIMARY = "vps-tei"

_ALIASES: dict[str, str] = {
    "tei": "vps-tei",
    "vps": "vps-tei",
    "vpstei": "vps-tei",
    "mac": "mac",
    "macmini": "mac",
}

_DOWN_STATES = frozenset({"down", "degraded"})

_PROVENANCE_KEYS = ("embedding_plane", "plane")
_NESTED_KEYS = ("provenance", "embeddings", "entry")


def normalise_plane(value: Any) -> str | None:
    """Canonical plane name for a wire value, or None when it names none."""
    try:
        if not isinstance(value, str):
            return None
        key = "".join(ch for ch in value.strip().lower() if ch.isalnum())
        return _ALIASES.get(key)
    except Exception:  # noqa: BLE001 - provenance reading never raises
        return None


def plane_of(payload: Any) -> str | None:
    """The plane a reach reply names as serving, or None when it names none.

    Reads ``embedding_plane`` / ``plane`` at the top level of the
    payload, then inside a ``provenance`` / ``embeddings`` / ``entry``
    mapping. Only real fields are read; an absent marker means the
    reach did not say — never a guess.
    """
    try:
        if not isinstance(payload, Mapping):
            return None
        for key in _PROVENANCE_KEYS:
            plane = normalise_plane(payload.get(key))
            if plane is not None:
                return plane
        for key in _NESTED_KEYS:
            nested = payload.get(key)
            if isinstance(nested, Mapping):
                plane = plane_of(nested)
                if plane is not None:
                    return plane
        return None
    except Exception:  # noqa: BLE001 - fail-open
        return None


def _caps() -> Any | None:
    try:
        from swarm import store_capabilities as caps
    except Exception:  # noqa: BLE001 - sibling map absent: no plane facts
        return None
    return caps


def plane_states() -> dict[str, str]:
    """Per-plane states from the capability map; {} when it has none."""
    try:
        caps = _caps()
        fn = getattr(caps, "plane_states", None) if caps is not None else None
        if not callable(fn):
            return {}
        got = fn()
        if isinstance(got, Mapping):
            return {str(k): str(v) for k, v in got.items() if isinstance(k, str) and isinstance(v, str)}
        return {}
    except Exception:  # noqa: BLE001 - fail-open
        return {}


def down_planes() -> list[str]:
    """Planes the map currently marks down or degraded, in PLANES order."""
    try:
        states = plane_states()
        return [plane for plane in PLANES if states.get(plane, "").strip().lower() in _DOWN_STATES]
    except Exception:  # noqa: BLE001 - fail-open
        return []


def serving_plane() -> str | None:
    """The plane the map expects to serve, or None when it cannot say.

    The primary when it is up, the surviving plane when exactly one is
    up, the primary when both are up. When no plane is known up the
    reach decides server-side and swarm does not guess.
    """
    try:
        states = plane_states()
        ups = [plane for plane in PLANES if states.get(plane, "").strip().lower() == "up"]
        if PRIMARY in ups:
            return PRIMARY
        if len(ups) == 1:
            return ups[0]
        return None
    except Exception:  # noqa: BLE001 - fail-open
        return None


def degradation_entries(window: str) -> list[dict[str, str]]:
    """Degradation entries for the down/degraded planes, in PLANES order.

    Each entry names the plane and the fallback that actually applies:
    the surviving plane serves while the other is out.
    """
    try:
        states = plane_states()
        entries: list[dict[str, str]] = []
        for plane in PLANES:
            state = states.get(plane, "").strip().lower()
            if state in _DOWN_STATES:
                entries.append(
                    {
                        "function": "embeddings",
                        "plane": plane,
                        "state": state,
                        "window": window,
                        "fallback": "surviving-plane",
                    }
                )
        return entries
    except Exception:  # noqa: BLE001 - fail-open
        return []
