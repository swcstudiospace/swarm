"""Retrieval into subagent briefs (Phase 4 plumbing, SPE-47419).

Phase 4 of the Swarm 20-enhancement programme builds the shared patterns
once. This is the retrieval pattern the recall enhancements (E8, E9)
build on: the governed read path that assembles what a subagent is
briefed with — the substrate's run-start context plus the dispatch-time
recall pack — into one assignment brief.

The laws:

* **One assembly path.** :func:`build_brief` is the single place where
  run-start context (:func:`swarm.memory.run_start_context`, the
  substrate's ``memory_brief``) and recall
  (:func:`swarm.recall.fetch_pack`) are combined. Callers do not fetch
  the halves themselves and improvise the join.
* **Degradation is labelled, never silent.** Every way the brief can be
  less than full — substrate off, no run-start context, recall planning
  deferred, a stale pack served from cache, an absent pack — lands in
  the brief's ``degradations`` list as a ``{"function", "window",
  "fallback"}`` entry (the fabric's triple shape), and the stale case is
  also marked on the rendered section by the recall layer itself. A
  brief with no degradations is the only brief that may be read as
  complete.
* **Advisory, fail-open.** Retrieval never gates dispatch and never
  raises: with the substrate off or down the brief is the empty brief
  with its degradations labelled, exactly as the recall layer's own
  contract promises. The gate decides; the brief informs.
* **Docs freshness is measured (E9).** The brief also carries the
  docs plane's material (:mod:`swarm.docs_recall`): its freshness is
  a measurement recorded in the brief (corpus as-of, age, item
  count), and a stale, degraded or absent docs plane degrades the
  brief labelled — the same posture stale Hindsight packs already
  get from the recall layer.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import docs_recall, memory, nexus_recall, recall, substrate_client

__all__ = ["build_brief", "render_brief"]

_CONTEXT_WINDOW = "brief-context"
_RECALL_WINDOW = "brief-recall"


def _degradation(function: str, window: str, fallback: str) -> dict[str, str]:
    return {"function": function, "window": window, "fallback": fallback}


def build_brief(
    node_id: str,
    *,
    archetype: str = "",
    repo: str | None = None,
    graph_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble the assignment brief for ``node_id``.

    Returns ``{"node_id", "archetype", "context", "context_source",
    "recall", "docs", "degradations", "present", "section"}``: ``context`` is the
    substrate's run-start brief (``context_source`` ``"substrate"`` or
    ``"absent"``), ``docs`` is the docs plane's answer with its measured
    ``freshness`` (:mod:`swarm.docs_recall`), ``recall`` is the recall layer's own pack dict
    (``source`` memory / stale / absent, with its degradations carried
    through untouched), ``degradations`` is the union of both halves'
    labels, ``present`` says whether the brief carries any material at
    all, and ``section`` is the rendered markdown. Never raises.
    """
    degradations: list[dict[str, Any]] = []

    if substrate_client.enabled(env):
        context = memory.run_start_context(repo, graph_id, env=env)
        if context:
            context_source = "substrate"
        else:
            context_source = "absent"
            degradations.append(_degradation("memory", _CONTEXT_WINDOW, "no-run-start-context"))
    else:
        context = ""
        context_source = "absent"
        degradations.append(_degradation("memory", _CONTEXT_WINDOW, "substrate-off"))

    docs = docs_recall.fetch_docs(" ".join(part for part in (node_id, archetype) if part).strip(), env)
    docs_degradations = docs.get("degradations")
    if isinstance(docs_degradations, list):
        degradations.extend(dict(d) for d in docs_degradations if isinstance(d, Mapping))

    blend = nexus_recall.fetch_blended_pack(node_id, archetype, env)
    blend_degradations = blend.get("degradations")
    if isinstance(blend_degradations, list):
        degradations.extend(dict(d) for d in blend_degradations if isinstance(d, Mapping))

    pack = recall.fetch_pack(node_id, archetype, env)
    pack_degradations = pack.get("degradations")
    if isinstance(pack_degradations, list):
        degradations.extend(dict(d) for d in pack_degradations if isinstance(d, Mapping))
    if pack.get("source") == "absent" and not any(d.get("window") == _RECALL_WINDOW for d in degradations):
        # fetch_pack keeps a clean-absent answer in its pre-degradation shape; the brief labels it:
        # an absent pack is a degradation of the brief even when nothing is "down".
        degradations.append(_degradation("memory", _RECALL_WINDOW, "absent-pack"))

    brief: dict[str, Any] = {
        "node_id": node_id,
        "archetype": archetype,
        "context": context,
        "context_source": context_source,
        "recall": pack,
        "blend": blend,
        "docs": docs,
        "degradations": degradations,
        "present": bool(context or pack.get("pack") or blend.get("pack") or docs.get("items")),
    }
    brief["section"] = render_brief(brief)
    return brief


def render_brief(brief: Mapping[str, Any]) -> str:
    """The brief's markdown: the run-start context block, then the recall section.

    Each half renders only when it carries material; the recall half is
    rendered by the recall layer itself, so its advisory wording and its
    stale marking are the layer's own, never paraphrased here.
    """
    parts: list[str] = []
    context = brief.get("context")
    if isinstance(context, str) and context.strip():
        parts.append("## Brief context (substrate run-start context)\n\n" + context.strip())
    pack = brief.get("recall")
    if isinstance(pack, Mapping):
        section = recall.render_section(pack)
        if section:
            parts.append(section.strip())
    blend = brief.get("blend")
    if isinstance(blend, Mapping):
        blend_section = nexus_recall.render_blended_section(blend)
        if blend_section:
            parts.append(blend_section.strip())
    docs = brief.get("docs")
    if isinstance(docs, Mapping):
        docs_section = docs_recall.render_docs_section(docs)
        if docs_section:
            parts.append(docs_section.strip())
    return "\n\n".join(parts) + ("\n" if parts else "")
