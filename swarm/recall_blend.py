"""Hybrid recall: structural template score blended with semantic recall.

One fused pack ranking from two signals (SP-6 store leverage, lever (d)):

- *structural*: Jaccard overlap between the query's template token set
  and a corpus doc's template token set (the shape of the task, e.g.
  ``{plan, wave, gate}``) — a pure local computation over the current
  corpus, no store involved.
- *semantic*: IDF-weighted cosine over token sets drawn from the corpus
  texts — the local stand-in for Hindsight/LightRAG semantic recall.
  No embeddings, no fabric calls: when the real memory/docs surfaces
  are present their scores can be supplied by the caller as
  ``semantic_override`` and take precedence over the local cosine.

The fused score is ``alpha * structural + (1 - alpha) * semantic``
(``alpha=0.5`` by default); :func:`rank` returns the corpus ordered by
fused score with per-signal scores attached, so callers can see exactly
what each signal contributed. The fused ranking is advisory only —
exactly like ``swarm/recall.py`` packs, never a gate.

Golden set: :func:`golden_corpus` and :func:`golden_queries` define a
small deterministic set where structural-only top-1, semantic-only
top-1, and fused top-1 all disagree on query ``gq-1`` (verified by
``tests/test_sp6_store_leverage.py``); :func:`evaluate_golden` reports
per-signal and fused accuracy over the whole set.

Stdlib only; no swarm imports (loadable standalone via
``importlib.util.spec_from_file_location``).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence, cast

__all__ = [
    "ALPHA_DEFAULT",
    "Doc",
    "Index",
    "tokenize",
    "build_index",
    "structural_score",
    "semantic_scores",
    "fused_scores",
    "rank",
    "golden_corpus",
    "golden_queries",
    "evaluate_golden",
]

ALPHA_DEFAULT = 0.5
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: Any) -> frozenset[str]:
    """Lowercase alphanumeric tokens of ``text`` (empty for non-strings)."""
    if not isinstance(text, str):
        return frozenset()
    return frozenset(_TOKEN_RE.findall(text.lower()))


@dataclass(frozen=True)
class Doc:
    """One corpus doc: id, template tokens, text, optional archetype."""

    doc_id: str
    template: frozenset[str]
    text: str
    archetype: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class Index:
    """Corpus + document-frequency table for IDF weighting."""

    docs: tuple[Doc, ...]
    df: dict[str, int]

    def __len__(self) -> int:
        return len(self.docs)


def build_index(docs: Sequence[Doc]) -> Index:
    """Build the corpus index (document frequencies over texts)."""
    df: dict[str, int] = {}
    for doc in docs:
        for token in tokenize(doc.text):
            df[token] = df.get(token, 0) + 1
    return Index(tuple(docs), df)


def _idf(index: Index, token: str) -> float:
    """Smoothed IDF: ``log((N+1)/(df+1)) + 1`` (always >= 1)."""
    n = len(index)
    return math.log((n + 1) / (index.df.get(token, 0) + 1)) + 1.0


def _cosine(index: Index, query_tokens: frozenset[str], doc_tokens: frozenset[str]) -> float:
    """IDF-weighted cosine over two token sets (0.0 when either is empty)."""
    if not query_tokens or not doc_tokens:
        return 0.0
    overlap = query_tokens & doc_tokens
    if not overlap:
        return 0.0
    num = sum(_idf(index, t) ** 2 for t in overlap)
    qnorm = math.sqrt(sum(_idf(index, t) ** 2 for t in query_tokens))
    dnorm = math.sqrt(sum(_idf(index, t) ** 2 for t in doc_tokens))
    if qnorm <= 0.0 or dnorm <= 0.0:
        return 0.0
    return num / (qnorm * dnorm)


def structural_score(query_template: frozenset[str], doc: Doc) -> float:
    """Jaccard overlap of template token sets (0.0 when either is empty)."""
    if not query_template or not doc.template:
        return 0.0
    inter = len(query_template & doc.template)
    union = len(query_template | doc.template)
    return inter / union if union else 0.0


def semantic_scores(
    index: Index,
    query_text: str,
    semantic_override: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Per-doc semantic scores; caller-supplied scores win when present.

    ``semantic_override`` maps ``doc_id`` to a score (e.g. a real
    Hindsight/LightRAG recall score); docs missing from the mapping
    fall back to the local IDF cosine.
    """
    query_tokens = tokenize(query_text)
    out: dict[str, float] = {}
    for doc in index.docs:
        if semantic_override is not None and doc.doc_id in semantic_override:
            score = float(semantic_override[doc.doc_id])
            out[doc.doc_id] = min(max(score, 0.0), 1.0)
        else:
            out[doc.doc_id] = _cosine(index, query_tokens, tokenize(doc.text))
    return out


def fused_scores(
    index: Index,
    query_template: frozenset[str],
    query_text: str,
    alpha: float = ALPHA_DEFAULT,
    semantic_override: Mapping[str, float] | None = None,
) -> dict[str, dict[str, float]]:
    """Per-doc ``{"structural", "semantic", "fused"}`` scores."""
    alpha = min(max(float(alpha), 0.0), 1.0)
    semantic = semantic_scores(index, query_text, semantic_override)
    out: dict[str, dict[str, float]] = {}
    for doc in index.docs:
        structural = structural_score(query_template, doc)
        sem = semantic[doc.doc_id]
        out[doc.doc_id] = {
            "structural": structural,
            "semantic": sem,
            "fused": alpha * structural + (1.0 - alpha) * sem,
        }
    return out


def rank(
    index: Index,
    query_template: frozenset[str],
    query_text: str,
    alpha: float = ALPHA_DEFAULT,
    semantic_override: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Docs ordered by fused score (ties keep corpus order).

    Each row carries ``doc_id``, the three scores, and the doc's
    archetype — one fused pack row per doc.
    """
    scores = fused_scores(index, query_template, query_text, alpha, semantic_override)
    rows = [
        {
            "doc_id": doc.doc_id,
            "structural": scores[doc.doc_id]["structural"],
            "semantic": scores[doc.doc_id]["semantic"],
            "fused": scores[doc.doc_id]["fused"],
            "archetype": doc.archetype,
        }
        for doc in index.docs
    ]
    rows.sort(key=lambda row: -cast(float, row["fused"]))
    return rows


def _doc(doc_id: str, template: str, text: str, archetype: str = "") -> Doc:
    return Doc(doc_id, tokenize(template), text, archetype)


# ---- Golden set ------------------------------------------------------------
# Query "gq-1" (template {plan, wave, gate}, text "plan wave gate
# scheduling") is constructed so the signals disagree: g-a is the
# template twin (structural 1.0, semantic 0.0), g-b is the text twin
# (structural 0.0, semantic highest), and g-c is half-right on both
# and wins the fused ranking at alpha=0.5. Filler docs keep IDF honest
# and serve the sanity queries gq-2/gq-3, where all signals agree.


def golden_corpus() -> Index:
    """The deterministic golden corpus (6 docs)."""
    docs = [
        _doc("g-a", "plan wave gate", "billing invoice refund payment", "feature"),
        _doc("g-b", "patch deploy retry", "plan wave gate scheduling ordering", "hotfix"),
        _doc("g-c", "plan wave review", "plan wave gate billing", "feature"),
        _doc("g-e", "patch deploy", "patch deploy retry rollback", "hotfix"),
        _doc("g-f", "audit ledger citation", "audit ledger citation verify", "audit"),
        _doc("g-h", "anchor root milestone", "anchor root milestone count", "release"),
    ]
    return build_index(docs)


def golden_queries() -> list[dict[str, Any]]:
    """Golden queries: query template/text plus the expected top doc."""
    return [
        {
            "query_id": "gq-1",
            "template": tokenize("plan wave gate"),
            "text": "plan wave gate scheduling",
            "expected": "g-c",
        },
        {
            "query_id": "gq-2",
            "template": tokenize("patch deploy"),
            "text": "patch deploy retry rollback",
            "expected": "g-e",
        },
        {
            "query_id": "gq-3",
            "template": tokenize("audit ledger citation"),
            "text": "audit ledger citation verify",
            "expected": "g-f",
        },
    ]


def _top1(index: Index, query: Mapping[str, Any], alpha: float, mode: str) -> str | None:
    scores = fused_scores(index, query["template"], query["text"], alpha)
    key = {"structural": "structural", "semantic": "semantic", "fused": "fused"}[mode]
    best: str | None = None
    best_score = -1.0
    for doc in index.docs:  # corpus order breaks ties deterministically
        score = scores[doc.doc_id][key]
        if score > best_score:
            best_score = score
            best = doc.doc_id
    return best


def evaluate_golden(alpha: float = ALPHA_DEFAULT) -> dict[str, Any]:
    """Per-signal and fused accuracy over the golden queries.

    Returns ``{"n", "alpha", "structural_correct", "semantic_correct",
    "fused_correct", "top1", "disagreements"}`` where ``top1`` maps
    each query id to its structural/semantic/fused top-1 doc and
    ``disagreements`` lists queries whose three top-1s are not all
    equal.
    """
    index = golden_corpus()
    queries = golden_queries()
    n = len(queries)
    counts = {"structural": 0, "semantic": 0, "fused": 0}
    top1: dict[str, dict[str, str | None]] = {}
    disagreements: list[str] = []
    for query in queries:
        tops = {
            "structural": _top1(index, query, alpha, "structural"),
            "semantic": _top1(index, query, alpha, "semantic"),
            "fused": _top1(index, query, alpha, "fused"),
        }
        top1[query["query_id"]] = tops
        for mode, top in tops.items():
            if top == query["expected"]:
                counts[mode] += 1
        if len({tops["structural"], tops["semantic"], tops["fused"]}) > 1:
            disagreements.append(query["query_id"])
    return {
        "n": n,
        "alpha": alpha,
        "structural_correct": counts["structural"],
        "semantic_correct": counts["semantic"],
        "fused_correct": counts["fused"],
        "top1": top1,
        "disagreements": disagreements,
    }
