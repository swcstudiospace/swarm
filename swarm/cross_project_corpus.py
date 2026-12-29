"""Cross-project cost corpus (SW-3): archetype history beyond this repo.

X5's cost model is pure computation over caller-supplied histories, and
both of its callers (wave ordering in the runner, drift in the plan
record) still feed it local TaskStore history only. This module is the
adapter that widens the history to Substrate's cross-project corpus
(SB-7): every project's runs of an archetype, in one index namespace
with project scoping preserved.

Contract and discipline (the SW-7 adapter pattern):

- The corpus is reached only through ``swarm.substrate_client`` (the
  ``graph_cost_history`` MCP tool), and ONLY when the server advertises
  it: SB-7 has not landed yet, and an unconditional call to a tool the
  server does not have can fail at transport level, which trips the
  shared client's backoff and would suppress the run's critical
  substrate traffic (events tee, handoffs) for the backoff window.
  ``graph_health`` — a tool the server has — is the advertisement
  surface: the fetch proceeds only when its reply carries a corpus
  section (``cost_corpus`` / ``corpus``) or lists the tool. Until
  SB-7 lands, every fetch answers unavailable and callers fall back
  to local history — byte-identical behaviour, by construction.
- Reply parsing is defensive and accepts the plausible shapes:
  ``{archetype: {"samples": [...]}}``, ``{archetype: [...]}``, or a
  list of ``{"archetype", "seconds", ...}`` rows. A sample is a bare
  number of seconds or a mapping with ``seconds``/``duration``/
  ``elapsed_s`` plus optional ``ts`` and ``project``.
- Provenance is counted, never invented: a sample whose reply names no
  project counts toward ``corpus_n`` but names no project.
- The X1 capability map gates the fetch: an index marked degraded or
  down means no call (the corpus is index-served; a sick index defers
  to local history, exactly as ``_cost_consult`` already defers).
- Fetches are cached process-wide for a short TTL: the scheduler
  consults per batch and history is slow-moving.

Fail-open everywhere: this module never raises into a planning or
dispatch path.
"""

from __future__ import annotations

import time
from collections import Counter
from typing import Any, Mapping

from . import substrate_client
from .continuum import kernel

TOOL = "graph_cost_history"
CACHE_TTL_S = 60.0

_cache: dict[str, Any] = {"at": 0.0, "result": None}


def reset_cache() -> None:
    """Forget the cached fetch (tests; a fresh process starts empty anyway)."""
    _cache["at"] = 0.0
    _cache["result"] = None


def _index_down() -> bool:
    """True when the X1 map marks the index degraded/down (no corpus call)."""
    try:
        from swarm import store_capabilities as caps

        return caps.get("index") in ("degraded", "down")
    except Exception:  # noqa: BLE001 - map absent: the fetch itself decides
        return False


def _sample_of(item: Any) -> dict[str, Any] | None:
    """Normalise one corpus sample to cost_model's mapping shape, or None."""
    try:
        if isinstance(item, bool):
            return None
        if isinstance(item, (int, float)):
            return {"seconds": float(item)} if item >= 0 else None
        if isinstance(item, Mapping):
            seconds = next((v for v in map(item.get, ("seconds", "duration", "elapsed_s")) if v is not None), None)
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
                return None
            sample: dict[str, Any] = {"seconds": float(seconds)}
            ts = item.get("ts", item.get("ended_at", item.get("updated_at")))
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                sample["ts"] = float(ts)
            project = item.get("project")
            if isinstance(project, str) and project.strip():
                sample["project"] = project.strip()
            return sample
        return None
    except Exception:  # noqa: BLE001 - one bad sample never poisons the corpus
        return None


def _parse_reply(reply: Any) -> dict[str, list[dict[str, Any]]]:
    """Per-archetype corpus samples out of a graph_cost_history reply."""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        if isinstance(reply, Mapping):
            body = reply.get("archetypes", reply)
            if not isinstance(body, Mapping):
                return {}

            def add_archetype(archetype: Any, value: Any) -> None:
                if not isinstance(archetype, str) or not archetype.strip():
                    return
                items = value.get("samples") if isinstance(value, Mapping) else value
                if not isinstance(items, (list, tuple)):
                    return
                samples = [s for s in (_sample_of(item) for item in items) if s is not None]
                if samples:
                    out[archetype.strip()] = samples

            kernel.each_star(add_archetype, body.items())
            return out
        if isinstance(reply, (list, tuple)):
            def add_row(row: Any) -> None:
                if not isinstance(row, Mapping):
                    return
                archetype = row.get("archetype")
                if not isinstance(archetype, str) or not archetype.strip():
                    return
                sample = _sample_of(row)
                if sample is not None:
                    out.setdefault(archetype.strip(), []).append(sample)

            kernel.each(add_row, reply)
            return out
        return {}
    except Exception:  # noqa: BLE001 - an unusable reply is an unavailable corpus
        return {}


def _provenance(samples: Mapping[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    return {
        archetype: {
            "corpus_n": len(items),
            "projects": dict(Counter(
                project for sample in items if isinstance(project := sample.get("project"), str) and project
            )),
        }
        for archetype, items in samples.items()
    }


def fetch_corpus(env: Mapping[str, str] | None = None, *, use_cache: bool = True) -> dict[str, Any]:
    """Fetch the cross-project corpus; fail-open to unavailable.

    Returns ``{"available": bool, "samples": {archetype: [sample]},
    "provenance": {archetype: {"corpus_n", "projects"}}}``. Unavailable
    covers: substrate disabled, index degraded/down on the X1 map, the
    call failing, or a reply with no usable samples (including SB-7
    not having landed yet).
    """
    try:
        now = time.monotonic()
        if use_cache and _cache["result"] is not None and now - float(_cache["at"]) < CACHE_TTL_S:
            cached: dict[str, Any] = _cache["result"]
            return cached
        result = _fetch(env)
        _cache["at"] = now
        _cache["result"] = result
        return result
    except Exception:  # noqa: BLE001 - fail-open
        return {"available": False, "samples": {}, "provenance": {}}


def _corpus_advertised(env: Mapping[str, str] | None) -> bool:
    """True when graph_health advertises the SB-7 corpus surface.

    The advertisement is a ``cost_corpus`` / ``corpus`` section in the
    health reply, or the tool named in a ``tools`` / ``surfaces`` list.
    Anything else — including no health answer at all — means the
    corpus tool is not called (see the module docstring: an unknown-
    tool call can trip the shared client's backoff).
    """
    try:
        health = substrate_client.mcp_call("graph_health", {}, env)
        if not isinstance(health, Mapping):
            return False

        if any(
            isinstance(section := health.get(key), Mapping) or section is True
            for key in ("cost_corpus", "corpus")
        ):
            return True
        return any(
            isinstance(listed := health.get(key), (list, tuple)) and TOOL in listed
            for key in ("tools", "surfaces")
        )
    except Exception:  # noqa: BLE001 - no advertisement readable: do not call
        return False


def _fetch(env: Mapping[str, str] | None) -> dict[str, Any]:
    unavailable = {"available": False, "samples": {}, "provenance": {}}
    if not substrate_client.enabled(env):
        return unavailable
    if _index_down():
        return unavailable
    if not _corpus_advertised(env):
        return unavailable
    reply = substrate_client.mcp_call_json(TOOL, {}, env)
    samples = _parse_reply(reply)
    if not samples:
        return unavailable
    return {"available": True, "samples": samples, "provenance": _provenance(samples)}


def merge_samples(
    local: Mapping[str, Any],
    corpus: Mapping[str, Any],
) -> tuple[dict[str, list[Any]], dict[str, dict[str, Any]]]:
    """Merge local histories with a fetch_corpus result.

    Returns ``(merged, provenance)``: merged maps archetype -> local
    samples followed by corpus samples (cost_model's sample shape
    accepts both bare seconds and mappings); provenance maps archetype
    -> ``{"local_n", "corpus_n", "projects"}`` and includes an
    archetype only when the corpus contributed to it.
    """
    merged: dict[str, list[Any]] = {arch: list(items) for arch, items in local.items() if isinstance(items, (list, tuple))}
    provenance: dict[str, dict[str, Any]] = {}
    try:
        corpus_samples = corpus.get("samples") if isinstance(corpus, Mapping) else None
        corpus_prov = corpus.get("provenance") if isinstance(corpus, Mapping) else None
        if not isinstance(corpus_samples, Mapping):
            return merged, provenance

        def merge_archetype(archetype: Any, items: Any) -> None:
            if not isinstance(items, (list, tuple)) or not items:
                return
            merged.setdefault(archetype, []).extend(items)
            entry = corpus_prov.get(archetype) if isinstance(corpus_prov, Mapping) else None
            projects = entry.get("projects") if isinstance(entry, Mapping) else None
            provenance[archetype] = {
                "local_n": len(local.get(archetype) or []),
                "corpus_n": len(items),
                "projects": dict(projects) if isinstance(projects, Mapping) else {},
            }

        kernel.each_star(merge_archetype, corpus_samples.items())
        return merged, provenance
    except Exception:  # noqa: BLE001 - a bad corpus merge leaves local history standing
        return {arch: list(items) for arch, items in local.items() if isinstance(items, (list, tuple))}, {}
