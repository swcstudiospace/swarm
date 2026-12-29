"""Store-leverage bench (SP-6): before/after numbers for five levers.

Levers (a)-(e) from the SP brief, measured through fabric surfaces +
local fallbacks — there are NO real stores in this environment, so
every number carries an honest ``source`` label and degraded levers
name the missing surface. Lean targets are REPORTED (``targets`` /
``reported_only``), never gated: this module never raises on a miss.

1. ``greptime_batching`` — transition appends batched at wave
   boundaries with a throughput budget (simulated local; the ledger
   store is ``swarm/store_capabilities``' ``ledger`` function).
2. ``dragonfly_cache`` — frontier cache with generation invalidation
   through ``swarm/frontier_cache.read`` (real code path, injected
   fetches): hit rate, staleness bound in waves, wave-latency effect.
3. ``timescale_index`` — structural template index query at corpus
   scale (corpus = local phase docs + ``swarm/cross_project_corpus``
   when it advertises; honest local fallback otherwise): scan vs
   inverted-index query latency, measured locally.
4. ``hybrid_recall`` — ``swarm/recall_blend`` golden-set accuracy per
   signal and fused (lever (d)).
5. ``devnet_anchor`` — roots/counts only: one anchor root per
   milestone batch instead of per event; citations via
   ``swarm/ledger_gates.citation_for_record`` when importable (lever
   (e)). Never touches devnet.

Runner: :func:`run_bench` returns the report dict; the CLI
(``python3 -m swarm.store_bench --repo . --json``) prints it.
Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from collections import deque
from itertools import starmap
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "TARGETS",
    "load_local_corpus",
    "bench_greptime_batching",
    "bench_dragonfly_cache",
    "bench_timescale_index",
    "bench_hybrid_recall",
    "bench_devnet_anchor",
    "run_bench",
    "main",
]

#: Lean targets, REPORTED not gated (see SP brief).
TARGETS: dict[str, Any] = {
    "wave_batch_p95_ms": 5000.0,  # 10k p95 < 5s per wave batch
    "staleness_waves": 1.0,  # staleness < 1 wave
    "replay_hit_rate": 0.80,  # >= 80% replay hit rate
    "roots_per_milestone_batch": 1,  # 1 root per milestone batch
}

# Simulated latencies (ms) for local fallbacks — labelled wherever used.
_SIM = {
    "append_ms": 2.0,  # one Greptime transition append, unbatched
    "flush_ms": 8.0,  # one wave-boundary batch flush
    "local_ms": 0.05,  # one local (in-process) append
    "index_ms": 5.0,  # one index-truth frontier read
    "view_ms": 0.2,  # one cache-view frontier read
}


def _lever(
    name: str,
    before: dict[str, Any],
    after: dict[str, Any],
    methodology: str,
    source: str,
    raw_counts: dict[str, Any],
) -> dict[str, Any]:
    return {
        "name": name,
        "before": before,
        "after": after,
        "methodology": methodology,
        "source": source,
        "raw_counts": raw_counts,
        "targets": dict(TARGETS),
        "reported_only": True,
    }


# ---- corpus -----------------------------------------------------------------


def load_local_corpus(repo_root: str | Path | None = None) -> list[Any]:
    """Local phase docs for the template index (honest local fallback).

    One doc per ``.planning/phases/<phase>/`` dir: template tokens from
    the dir name, text from the first heading of its PLAN.md when
    readable. Returns ``recall_blend.Doc`` records; empty when there is
    no phases dir. The cross-project corpus is NOT folded in here —
    :func:`bench_timescale_index` consults it separately so the local
    fallback stays visible in the counts.
    """
    from swarm import recall_blend

    root = Path(repo_root) if repo_root else Path.cwd()
    phases = root / ".planning" / "phases"
    if not phases.is_dir():
        return []

    def phase_doc(phase_dir: Path) -> Any:
        plan = phase_dir / "PLAN.md"
        try:
            text = plan.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        heading = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), "")
        tokens = recall_blend.tokenize(phase_dir.name.replace("-", " ") + " " + heading)
        return recall_blend.Doc(
            doc_id=phase_dir.name,
            template=tokens,
            text=(phase_dir.name + " " + heading).strip(),
            archetype="phase",
        )

    return [phase_doc(p) for p in sorted(p for p in phases.iterdir() if p.is_dir())]


def _cross_project_docs() -> tuple[list[Any], str]:
    """Cross-project corpus docs, or ``([], reason)`` when unavailable.

    Defensive: the module may be absent, and even when present its
    fetch answers unavailable until the server advertises it (SB-7).
    """
    try:
        from swarm import cross_project_corpus
    except Exception:  # noqa: BLE001 - missing surface degrades, never raises
        return [], "cross_project_corpus module absent"
    try:
        result = cross_project_corpus.fetch_corpus(use_cache=True)
    except Exception:  # noqa: BLE001 - transport failure degrades, never raises
        return [], "cross_project_corpus fetch failed"
    if not isinstance(result, Mapping) or result.get("status") != "ok":
        reason = str(result.get("status") or "unavailable") if isinstance(result, Mapping) else "unavailable"
        return [], "cross_project_corpus: %s" % reason
    from swarm import recall_blend

    docs: list[Any] = []
    corpus = result.get("corpus") or {}
    if isinstance(corpus, Mapping):

        def archetype_doc(archetype: Any, samples: Any) -> Any:
            n = len(samples) if isinstance(samples, (list, tuple)) else 0
            return recall_blend.Doc(
                doc_id="xpc:%s" % archetype,
                template=recall_blend.tokenize(str(archetype)),
                text="%s %d samples" % (archetype, n),
                archetype=str(archetype),
            )

        docs.extend(starmap(archetype_doc, corpus.items()))
    return docs, "cross_project_corpus advertised; %d archetypes" % len(docs)


def _scale_corpus(base: list[Any], scale: int, seed: int = 42) -> list[Any]:
    """Scale the corpus to ``scale`` docs by deterministic mutation.

    Synthetic expansions of the base template vocab (seeded RNG —
    reproducible), labelled ``synthetic-scale`` in the lever's source.
    """
    from swarm import recall_blend

    rng = random.Random(seed)
    vocab = sorted({token for doc in base for token in doc.template}) or ["plan", "wave", "gate"]

    def synthetic(i: int) -> Any:
        tokens = frozenset(rng.sample(vocab, k=min(3, len(vocab))))
        text = " ".join(sorted(tokens))
        return recall_blend.Doc(doc_id="synth-%04d" % i, template=tokens, text=text, archetype="synthetic")

    return [*base, *map(synthetic, range(scale - len(base)))]


# ---- lever (a): Greptime batching ------------------------------------------


def bench_greptime_batching(
    n_transitions: int = 2000,
    wave_size: int = 50,
    budget_ms: float = TARGETS["wave_batch_p95_ms"],
) -> dict[str, Any]:
    """Batched appends at wave boundaries vs per-transition appends.

    Simulated local (no Greptime store in this env): unbatched cost is
    ``n * append_ms``; batched cost is one flush per wave plus a local
    append per transition. The throughput budget caps the wave size
    whose batch p95 (flush + wave*local) stays under budget.
    """
    waves = math.ceil(n_transitions / wave_size) if wave_size > 0 else n_transitions
    before_ms = n_transitions * _SIM["append_ms"]
    after_ms = waves * _SIM["flush_ms"] + n_transitions * _SIM["local_ms"]
    batch_p95_ms = _SIM["flush_ms"] + wave_size * _SIM["local_ms"]
    max_wave = int((budget_ms - _SIM["flush_ms"]) / _SIM["local_ms"]) if _SIM["local_ms"] else wave_size
    return _lever(
        "greptime_batching",
        before={"append_calls": n_transitions, "total_ms": round(before_ms, 2)},
        after={
            "flush_calls": waves,
            "total_ms": round(after_ms, 2),
            "wave_batch_p95_ms": round(batch_p95_ms, 3),
            "max_wave_within_budget": max_wave,
            "speedup": round(before_ms / after_ms, 2) if after_ms else None,
        },
        methodology=(
            "Simulated: unbatched = %d appends x %.1fms; batched = %d wave flushes "
            "x %.1fms + %d local appends x %.2fms. Throughput budget %.0fms/wave "
            "batch caps wave size at %d (p95 = flush + wave*local)."
            % (n_transitions, _SIM["append_ms"], waves, _SIM["flush_ms"], n_transitions, _SIM["local_ms"], budget_ms, max_wave)
        ),
        source="simulated-local (no Greptime store in this env; ledger function via swarm/store_capabilities)",
        raw_counts={"n_transitions": n_transitions, "wave_size": wave_size, "waves": waves, "budget_ms": budget_ms},
    )


# ---- lever (b): Dragonfly frontier cache ------------------------------------


def _bench_dragonfly_real_plane(replays: int, bump_every: int, plane: Any) -> dict[str, Any]:
    """The dragonfly_cache lever measured against the real fabric plane (E11).

    Same replay discipline as the local bench (generation bumps every
    ``bump_every`` replays; the first read of each wave takes the
    generation-mismatch index path and teaches the process), but the
    view entry lives on the shared plane: every view read is a real
    network GET, timed. The index baseline is timed the same way over
    the same replays (local index-truth fetch), so ``latency_reduction``
    compares two measured numbers, not a simulation.
    """
    from swarm import frontier_cache

    frontier_cache.reset()
    graph = "bench-e11"
    truth: dict[str, Any] = {"generation": 1, "fabric_ready": ["n1", "n2"]}
    frontier_cache.publish_frontier(graph, dict(truth), client=plane)
    frontier_cache.note_generation(graph, 1)
    hits = misses = stale_hits = index_reads = max_lag = 0
    view_ms_samples: list[float] = []
    index_ms_samples: list[float] = []

    def replay(i: int) -> None:
        nonlocal hits, index_reads, max_lag, misses, stale_hits
        if i > 0 and i % bump_every == 0:
            truth["generation"] += 1
            frontier_cache.publish_frontier(graph, dict(truth), client=plane)
        gen = truth["generation"]

        def index_fetch(gen: int = gen) -> dict[str, Any]:
            nonlocal index_reads
            start = time.perf_counter()
            record = {"status": "agree", "generation": gen, "fabric_ready": ["n1", "n2"], "local_ready": ["n1", "n2"]}
            index_ms_samples.append((time.perf_counter() - start) * 1000.0)
            index_reads += 1
            return record

        view_fetch = frontier_cache.fabric_view_fetch(graph, client=plane)
        timed_fetch = view_fetch
        if view_fetch is not None:

            def timed_fetch(_vf: Any = view_fetch) -> Any:
                start = time.perf_counter()
                try:
                    return _vf()
                finally:
                    view_ms_samples.append((time.perf_counter() - start) * 1000.0)

        result = frontier_cache.read(graph, ["n1", "n2"], view_fetch=timed_fetch, index_fetch=index_fetch)
        if result.get("source") == "view":
            hits += 1
            lag = gen - int(result.get("generation") or 0)
            max_lag = max(max_lag, lag)
            if lag != 0:
                stale_hits += 1
        else:
            misses += 1

    # Import-free module (loaded standalone), so `map`, not `kernel.each`: these callables raise no StopIteration.
    deque(map(replay, range(replays)), maxlen=0)
    try:
        plane.delete(frontier_cache._frontier_key(graph))
    except Exception:
        pass
    frontier_cache.reset()
    hit_rate = hits / replays if replays else 0.0
    view_total = sum(view_ms_samples)
    index_total = sum(index_ms_samples)
    # Baseline: every replay served by the index path alone, at the
    # measured per-read index cost; after: measured plane + index mix.
    before_ms = (sum(index_ms_samples) / len(index_ms_samples) * replays) if index_ms_samples else 0.0
    after_ms = view_total + index_total
    view_sorted = sorted(view_ms_samples)
    view_p95 = view_sorted[min(len(view_sorted) - 1, int(0.95 * len(view_sorted)))] if view_sorted else 0.0
    label = getattr(plane, "plane_label", "fabric-cache")
    return _lever(
        "dragonfly_cache",
        before={"index_reads": replays, "total_ms": round(before_ms, 4)},
        after={
            "view_hits": hits,
            "index_reads": index_reads,
            "total_ms": round(after_ms, 4),
            "hit_rate": round(hit_rate, 4),
            "stale_hits": stale_hits,
            "staleness_waves": float(max_lag) / float(bump_every) if max_lag else 0.0,
            # No reduction ratio is claimed: the index baseline here is a
            # local fetch, so a ratio against a network plane would
            # compare unlike things. The measured plane latencies are
            # the published numbers.
            "latency_reduction": None,
            "index_latency_mean_ms": round(sum(index_ms_samples) / len(index_ms_samples), 4) if index_ms_samples else None,
            "view_latency_mean_ms": round(view_total / len(view_ms_samples), 4) if view_ms_samples else None,
            "view_latency_p95_ms": round(view_p95, 4) if view_ms_samples else None,
            "view_reads_measured": len(view_ms_samples),
        },
        methodology=(
            "Real frontier_cache.read over %d replays of one graph; the view entry lives on the "
            "fabric cache plane (%s) and every view read is a timed GET against it; index truth + "
            "plane entry bumped together every %d replays (one wave), process taught by the "
            "mismatch fallback. Staleness is the measured served-vs-truth generation lag. "
            "Latencies are MEASURED (perf_counter), not simulated." % (replays, label, bump_every)
        ),
        source=f"fabric-cache-plane ({label}; real Dragonfly/Redis plane; measured latencies)",
        raw_counts={"replays": replays, "hits": hits, "misses": misses, "stale_hits": stale_hits, "bump_every": bump_every},
    )


def bench_dragonfly_cache(replays: int = 60, bump_every: int = 12, client: Any = None, env: Any = None) -> dict[str, Any]:
    """Frontier-cache lever; measured against the real plane when one is reachable (E11).

    With a fabric cache client (injected, or discovered from
    ``DRAGONFLY_URL`` & friends via ``swarm.fabric_cache``), the view
    branch is a real GET against the shared Dragonfly/Redis plane and
    latencies are measured with ``perf_counter`` -- the source label
    names the plane. Without a plane, the original simulated-latency
    local path runs and keeps its honest ``local-fallback`` label.
    """
    plane = client
    if plane is None:
        try:
            from swarm import fabric_cache as _fc

            plane = _fc.connect_from_env(env)
        except Exception:
            plane = None
    if plane is not None:
        return _bench_dragonfly_real_plane(replays, bump_every, plane)
    """Generation-checked frontier cache: hit rate, staleness, latency.

    Runs the REAL ``swarm/frontier_cache.read`` with injected fetches: a
    shared truth dict plays the index and the view cache. Every
    ``bump_every`` replays (one wave) the index truth gains a generation
    and the view cache is refreshed to it, but the process has not been
    taught yet — so the first read of each wave takes the
    ``generation-mismatch`` index path and teaches the process
    generation (exactly the pattern ``tests/test_x4_two_session.py``
    models); the remaining reads of the wave are view hits. A
    generation mismatch can therefore never serve a stale frontier,
    so the bench measures staleness as the served-vs-truth generation
    lag over hits (0 by construction of the check, verified — not
    assumed). Latencies are simulated (index 5ms vs view 0.2ms).
    """
    try:
        from swarm import frontier_cache
    except Exception:  # noqa: BLE001 - missing surface degrades, never raises
        return _lever(
            "dragonfly_cache",
            before={"index_reads": 0, "total_ms": 0.0},
            after={"view_hits": 0, "total_ms": 0.0},
            methodology="Skipped: swarm/frontier_cache unavailable in this checkout.",
            source="degraded:frontier_cache module absent",
            raw_counts={"replays": replays},
        )
    frontier_cache.reset()
    truth: dict[str, Any] = {"generation": 1, "fabric_ready": ["n1", "n2"]}
    entry: dict[str, Any] = {"generation": 1, "fabric_ready": ["n1", "n2"]}
    frontier_cache.note_generation("g", 1)
    hits = 0
    misses = 0
    stale_hits = 0
    index_reads = 0
    max_lag = 0  # max (truth generation - served generation) over hits

    def replay(i: int) -> None:
        nonlocal hits, index_reads, max_lag, misses, stale_hits
        if i > 0 and i % bump_every == 0:
            # Wave boundary: index truth + view cache move together;
            # the process generation is stale until the mismatch read.
            truth["generation"] += 1
            entry["generation"] = truth["generation"]
        gen = truth["generation"]

        def view_fetch(entry: dict[str, Any] = entry) -> dict[str, Any]:
            return dict(entry)

        def index_fetch(gen: int = gen) -> dict[str, Any]:
            nonlocal index_reads
            index_reads += 1
            return {"status": "agree", "generation": gen, "fabric_ready": ["n1", "n2"], "local_ready": ["n1", "n2"]}

        result = frontier_cache.read("g", ["n1", "n2"], view_fetch=view_fetch, index_fetch=index_fetch)
        if result.get("source") == "view":
            hits += 1
            lag = gen - int(result.get("generation") or 0)
            max_lag = max(max_lag, lag)
            if lag != 0:
                stale_hits += 1
        else:
            misses += 1

    deque(map(replay, range(replays)), maxlen=0)
    frontier_cache.reset()
    hit_rate = hits / replays if replays else 0.0
    before_ms = replays * _SIM["index_ms"]
    after_ms = hits * _SIM["view_ms"] + misses * _SIM["index_ms"]
    return _lever(
        "dragonfly_cache",
        before={"index_reads": replays, "total_ms": round(before_ms, 2)},
        after={
            "view_hits": hits,
            "index_reads": index_reads,
            "total_ms": round(after_ms, 2),
            "hit_rate": round(hit_rate, 4),
            "stale_hits": stale_hits,
            "staleness_waves": float(max_lag) / float(bump_every) if max_lag else 0.0,
            "latency_reduction": round(before_ms / after_ms, 2) if after_ms else None,
        },
        methodology=(
            "Real frontier_cache.read over %d replays of one graph; index "
            "truth + view cache bumped together every %d replays (one "
            "wave), process taught by the mismatch fallback. Staleness is "
            "the measured served-vs-truth generation lag (1 generation = "
            "1/%d wave). Latencies simulated: index %.1fms vs view %.1fms."
            % (replays, bump_every, bump_every, _SIM["index_ms"], _SIM["view_ms"])
        ),
        source="local-fallback (real frontier_cache code path; simulated latencies; no Dragonfly store)",
        raw_counts={"replays": replays, "hits": hits, "misses": misses, "stale_hits": stale_hits, "bump_every": bump_every},
    )


# ---- lever (c): Timescale template index ------------------------------------


def _scan_query(docs: list[Any], template: frozenset[str]) -> list[str]:
    return sorted(doc.doc_id for doc in docs if doc.template & template)


def bench_timescale_index(
    repo_root: str | Path | None = None,
    scale: int = 2000,
    queries: tuple[tuple[str, str], ...] = (("plan wave gate", "plan wave gate"), ("patch deploy", "patch deploy retry")),
) -> dict[str, Any]:
    """Structural template index query at corpus scale.

    Corpus = local phase docs + cross-project corpus docs when that
    surface advertises (else the honest local fallback, named in
    ``source``), synthetically scaled to ``scale`` docs for timing.
    Before = full scan per query; after = inverted-index lookup.
    Both are timed locally (perf_counter, median of 5 runs).
    """
    from swarm import recall_blend

    local = load_local_corpus(repo_root)
    xpc_docs, xpc_source = _cross_project_docs()
    base = local + xpc_docs
    corpus = _scale_corpus(base, scale)
    inverted: dict[str, list[str]] = {}

    def post(token: str, doc_id: str) -> None:
        inverted.setdefault(token, []).append(doc_id)

    deque(starmap(post, ((token, doc.doc_id) for doc in corpus for token in doc.template)), maxlen=0)

    def timed(fn: Any) -> float:
        def sample(_: int) -> float:
            start = time.perf_counter()
            fn()
            return (time.perf_counter() - start) * 1000.0

        samples = sorted(map(sample, range(5)))
        return samples[len(samples) // 2]

    before_ms = 0.0
    after_ms = 0.0
    match_counts: list[int] = []

    def measure(template_text: str, _text: str) -> None:
        nonlocal after_ms, before_ms
        template = recall_blend.tokenize(template_text)
        before_ms += timed(lambda: _scan_query(corpus, template))

        def indexed() -> list[str]:
            return sorted(set[str]().union(*(inverted.get(token, []) for token in template)))

        after_ms += timed(indexed)
        match_counts.append(len(_scan_query(corpus, template)))

    deque(starmap(measure, queries), maxlen=0)
    return _lever(
        "timescale_index",
        before={"scan_ms_per_query_set": round(before_ms, 4), "queries": len(queries)},
        after={
            "index_ms_per_query_set": round(after_ms, 4),
            "speedup": round(before_ms / after_ms, 2) if after_ms else None,
            "matches_per_query": match_counts,
        },
        methodology=(
            "Median of 5 runs per query; scan = O(corpus) template-token "
            "intersection over %d docs; index = O(matches) inverted-index "
            "lookup. Corpus = local phases + cross-project (see source) "
            "scaled deterministically to %d docs."
            % (len(corpus), len(corpus))
        ),
        source="local-fallback (local phase docs: %d; %s; synthetic scale-up to %d docs)" % (len(local), xpc_source, len(corpus)),
        raw_counts={
            "local_docs": len(local),
            "xpc_docs": len(xpc_docs),
            "corpus_n": len(corpus),
            "queries": len(queries),
            "matches": match_counts,
        },
    )


# ---- lever (d): hybrid recall ------------------------------------------------


def bench_hybrid_recall(alpha: float = 0.5) -> dict[str, Any]:
    """Golden-set accuracy: structural-only vs semantic-only vs fused."""
    from swarm import recall_blend

    result = recall_blend.evaluate_golden(alpha)
    n = result["n"]
    return _lever(
        "hybrid_recall",
        before={
            "structural_accuracy": round(result["structural_correct"] / n, 4) if n else 0.0,
            "semantic_accuracy": round(result["semantic_correct"] / n, 4) if n else 0.0,
        },
        after={
            "fused_accuracy": round(result["fused_correct"] / n, 4) if n else 0.0,
            "disagreements": result["disagreements"],
        },
        methodology=(
            "recall_blend.evaluate_golden at alpha=%.2f over %d golden "
            "queries; top-1 per signal and fused (corpus order breaks "
            "ties). Fused ranking must differ from either signal alone "
            "on at least one query (see disagreements)."
            % (alpha, n)
        ),
        source="local-fallback (recall_blend local IDF cosine as the Hindsight/LightRAG semantic stand-in; no memory/docs store)",
        raw_counts={
            "golden_n": n,
            "structural_correct": result["structural_correct"],
            "semantic_correct": result["semantic_correct"],
            "fused_correct": result["fused_correct"],
            "top1": result["top1"],
        },
    )


# ---- lever (e): devnet anchor batching ---------------------------------------


def bench_devnet_anchor(milestones: int = 6, events_per_milestone: int = 40) -> dict[str, Any]:
    """One anchor root per milestone batch vs one anchor per event.

    Roots/counts only — no devnet interaction, no proofs fabricated.
    Citations are the real ``ledger_gates.citation_for_record`` digests
    over synthetic runlog records when the module imports; the report
    carries the sample citation's shape, proving the citation form is
    carried, not invented, while counting (not emitting) the rest.
    """
    total_events = milestones * events_per_milestone
    try:
        from swarm import ledger_gates

        records = [{"msg_id": "bench-%d" % i, "kind": "transition", "seq": i} for i in range(total_events)]
        sample = ledger_gates.citation_for_record(records[0], 0)
        citation_shape = "ledger_gates.citation_for_record ok; sample keys %s" % sorted(sample)
    except Exception:  # noqa: BLE001 - missing surface degrades, never raises
        citation_shape = "unavailable (ledger_gates module absent)"
    return _lever(
        "devnet_anchor",
        before={"anchor_calls": total_events, "roots": total_events},
        after={
            "anchor_calls": milestones,
            "roots": milestones,
            "roots_per_milestone_batch": 1,
            "citation_shape": citation_shape,
        },
        methodology=(
            "Counting exercise only: %d milestones x %d events. Before = "
            "one anchor request per event; after = one root per milestone "
            "batch (%d roots), citations per batch via ledger_gates "
            "digests. No devnet call is made from this bench."
            % (milestones, events_per_milestone, milestones)
        ),
        source="simulated-local (counts only; no devnet store; anchor function via swarm/store_capabilities)",
        raw_counts={"milestones": milestones, "events_per_milestone": events_per_milestone, "total_events": total_events},
    )


# ---- runner ------------------------------------------------------------------


def run_bench(
    repo_root: str | Path | None = None,
    *,
    n_transitions: int = 2000,
    wave_size: int = 50,
    replays: int = 60,
    scale: int = 2000,
    alpha: float = 0.5,
) -> dict[str, Any]:
    """Run all five levers; return the report dict (never raises)."""
    levers = [
        bench_greptime_batching(n_transitions, wave_size),
        bench_dragonfly_cache(replays),
        bench_timescale_index(repo_root, scale),
        bench_hybrid_recall(alpha),
        bench_devnet_anchor(),
    ]
    degraded = [lever["name"] for lever in levers if lever["source"].startswith("degraded:")]
    return {
        "levers": levers,
        "lever_count": len(levers),
        "with_before_after": sum(1 for lever in levers if lever["before"] and lever["after"]),
        "degraded": degraded,
        "targets": dict(TARGETS),
        "reported_only": True,
        "methodology": (
            "All levers measured in-process through fabric surfaces + local "
            "fallbacks; no real stores exist in this env. Targets are "
            "reported, never gated. Re-run with `python3 -m "
            "swarm.store_bench --repo . --json`."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SP-6 store-leverage bench")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--scale", type=int, default=2000)
    args = parser.parse_args(argv)
    report = run_bench(args.repo, scale=args.scale)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        def print_lever(lever: Any) -> None:
            print("%s: source=%s" % (lever["name"], lever["source"]))
            print("  before=%s" % lever["before"])
            print("  after=%s" % lever["after"])
            print("  %s" % lever["methodology"])

        deque(map(print_lever, report["levers"]), maxlen=0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
