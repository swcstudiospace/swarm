"""Graph-shaped planning library (phase X3).

Sole owner of prior-graph similarity. Shapes only: archetype multisets,
wave structure, size, and outcome counters. No briefing text, titles, or
lesson contents are ever loaded or stored.

Substrate note: the swarm calls exactly ``graph_bind`` / ``frontier`` /
``health``, ``memory_search``, ``POST /memory`` and ``POST /brief``. There
is NO live prior-graph list / history / similarity surface, so the local
archive (``.swarm/plans/*.json``) remains the default source. The missing
surface is named by :data:`MISSING_SUBSTRATE_SURFACE` and cited by every
none-found result instead of being invented. The typed client seam at the
bottom of this module (U27, DECISION-D04/D10) defines the list/history/
similarity shapes against the existing :class:`GraphShape`; only a
:class:`DeferredPriorGraphTransport` (typed ``E-DEP``) and an in-memory
:class:`FixturePriorGraphTransport` implement it here — no live wire.
"""

from __future__ import annotations

import copy
import enum
import itertools
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, TypeGuard, cast

from .errors import ErrorCode, SwarmError
from .continuum import kernel

# The Substrate surface X3 needs but that does not exist (verified gap, PLAN
# Discuss). Named here so empty-archive / no-candidate results can cite the
# real dependency instead of failing silently.
MISSING_SUBSTRATE_SURFACE = (
    "substrate prior-graph list/history/similarity surface "
    "(swarm calls only graph_bind/frontier/health, memory_search, "
    "POST /memory, POST /brief)"
)

# Size bands over task count. Boundaries are arbitrary but fixed so that
# band membership is deterministic and shapes-only (no text involved).
SIZE_BANDS: dict[str, tuple[int, int]] = {
    "xs": (1, 3),
    "s": (4, 6),
    "m": (7, 12),
    "l": (13, 24),
    "xl": (25, 10**9),
}


def band_of(size: int) -> str:
    """Size band label for a task count."""
    outside = "xs" if size < 1 else "xl"
    return next((band for band, (lo, hi) in SIZE_BANDS.items() if lo <= size <= hi), outside)


def _band_range(size_band: str | tuple[int, int] | int) -> tuple[int, int]:
    if isinstance(size_band, int):
        return (size_band, size_band)
    if isinstance(size_band, tuple):
        lo, hi = size_band
        return (int(lo), int(hi))
    try:
        return SIZE_BANDS[size_band]
    except KeyError:
        raise ValueError(f"unknown size band: {_safe_repr(size_band)}") from None


def _strict_band_range(size_band: Any) -> tuple[int, int]:
    """Bounded band for the strict seam: ints are counts at most _MAX_COUNT."""
    if isinstance(size_band, bool):
        raise ValueError(f"invalid size band: {_safe_repr(size_band)}")
    if isinstance(size_band, int):
        lo = hi = size_band
    elif isinstance(size_band, tuple):
        if len(size_band) != 2 or any(isinstance(v, bool) or not isinstance(v, int) for v in size_band):
            raise ValueError(f"invalid size band: {_safe_repr(size_band)}")
        lo, hi = size_band
    elif isinstance(size_band, str):
        return _band_range(size_band)
    else:
        raise ValueError(f"invalid size band: {_safe_repr(size_band)}")
    if not 0 <= lo <= hi <= _MAX_COUNT:
        raise ValueError(f"invalid size band: {_safe_repr(size_band)}")
    return (lo, hi)


def archetype_of(task: Mapping[str, Any]) -> str:
    """Structural archetype of one plan task: capability head, else agent id."""
    capability = task.get("capability")
    if isinstance(capability, str) and capability.strip():
        return capability.split(".")[0].strip() or "unknown"
    agent_id = task.get("agent_id")
    if isinstance(agent_id, str) and agent_id.strip():
        return agent_id.strip()
    return "unknown"


@dataclass(frozen=True)
class GraphShape:
    """Shapes-only summary of one archived plan record."""

    source: str
    size: int
    archetypes: tuple[tuple[str, int], ...] = ()
    wave_sizes: tuple[int, ...] = ()
    depth: int = 0
    outcome: Mapping[str, object] = field(default_factory=lambda: {"status": "unknown"})

    @property
    def archetype_mix(self) -> Counter[str]:
        return Counter(dict(self.archetypes))

    @property
    def size_band(self) -> str:
        return band_of(self.size)


def shape_of(record: Mapping[str, Any], source: str) -> GraphShape:
    """Project one plan record dict to its shape. Never reads text fields."""
    tasks = record.get("tasks")
    if not isinstance(tasks, list):
        tasks = []
    tasks = [t for t in tasks if isinstance(t, Mapping)]
    mix = Counter(archetype_of(t) for t in tasks)
    depths: Counter[int] = Counter(
        depth for t in tasks if isinstance(depth := t.get("dag_depth"), int) and not isinstance(depth, bool)
    )
    ordered = tuple(depths[d] for d in sorted(depths))
    outcome = record.get("outcome")
    if not (isinstance(outcome, Mapping) and all(isinstance(v, (int, float)) for v in outcome.values())):
        # Plan records carry no outcome counters; mark unknown, never invent.
        outcome = {"status": "unknown"}
    else:
        outcome = dict(outcome)
    return GraphShape(
        source=source,
        size=len(tasks),
        archetypes=tuple(sorted(mix.items())),
        wave_sizes=ordered,
        depth=len(ordered),
        outcome=outcome,
    )


def _plans_dir(root: str | Path) -> Path:
    root = Path(root)
    if root.name == "plans" and root.is_dir():
        return root
    candidate = root / ".swarm" / "plans"
    if candidate.is_dir():
        return candidate
    return candidate  # missing dir: read_archive yields []


def read_archive(root: str | Path) -> list[GraphShape]:
    """Load plan shapes from ``<root>/.swarm/plans/*.json`` (or ``<root>`` itself
    when it is the plans dir). Malformed files are skipped (fail-open);
    text fields (brief, titles, notes, inputs, acceptance) are never stored.
    """
    plans = _plans_dir(root)
    if not plans.is_dir():
        return []

    def read_shape(path: Path) -> GraphShape | None:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, Mapping):
            return None
        source = record.get("correlation_id")
        if not isinstance(source, str) or not source:
            source = path.stem
        return shape_of(record, source)

    return [shape for path in sorted(plans.glob("*.json")) if (shape := read_shape(path)) is not None]


def _normalize_mix(archetype_mix: Any, *, allow_any_iterable: bool = False) -> Counter[str]:
    # Bounded and validated: an attacker-controlled mix is never iterated
    # beyond _MAX_TRANSPORT_ITEMS items (len() is not trusted -- islice is
    # authoritative), tokens are bounded archetype strings, and mapping
    # counts are finite non-negative integers at most _MAX_COUNT. Raises
    # PriorGraphInputError (resolved at call time; defined below).
    # allow_any_iterable restores the pre-existing find_template contract
    # (any iterable, Counter-style, with non-str keys/tokens coerced via
    # str()); the strict default is for the new transport request seam.
    # The legacy path is deliberately unbounded and unwrapped: find_template
    # callers pass trusted local input, and int()/str() failures must surface
    # as the original ValueError/TypeError, not PriorGraphInputError.
    if allow_any_iterable:
        if isinstance(archetype_mix, Mapping):
            return Counter({str(k): int(v) for k, v in archetype_mix.items()})
        return Counter(str(t) for t in archetype_mix)
    if isinstance(archetype_mix, Mapping):
        try:
            items = tuple(itertools.islice(archetype_mix.items(), _MAX_TRANSPORT_ITEMS + 1))
        except Exception as exc:
            raise PriorGraphInputError(
                f"similarity: archetype_mix must be a mapping of archetype counts: {type(exc).__name__}"
            ) from exc
        if len(items) > _MAX_TRANSPORT_ITEMS:
            raise PriorGraphInputError(
                f"similarity: archetype_mix exceeds the maximum item count ({_MAX_TRANSPORT_ITEMS})"
            )
        mix: Counter[str] = Counter()

        def add_count(item: tuple[Any, Any]) -> None:
            try:
                key, value = item
            except (TypeError, ValueError) as exc:
                raise PriorGraphInputError("similarity: archetype_mix must be a mapping of archetype counts") from exc
            if not _is_bounded_token(key, _MAX_ARCHETYPE_LENGTH, _ARCHETYPE_TOKEN_RE):
                raise PriorGraphInputError(
                    f"similarity: archetype_mix key must be a string of at most {_MAX_ARCHETYPE_LENGTH} "
                    f"identifier characters ([A-Za-z0-9._@:-]), got {_safe_repr(key)}"
                )
            if not _finite_nonneg_number(value) or (isinstance(value, float) and not value.is_integer()):
                raise PriorGraphInputError(
                    f"similarity: archetype_mix count for {_safe_repr(key)} must be a finite non-negative "
                    f"integer at most {_MAX_COUNT}, got {_safe_repr(value)}"
                )
            mix[key] += int(value)
            if mix[key] > _MAX_COUNT:
                raise PriorGraphInputError(
                    f"similarity: archetype_mix count for {_safe_repr(key)} must be at most {_MAX_COUNT}"
                )

        kernel.each(add_count, items)
        return mix
    if isinstance(archetype_mix, (str, bytes)) or not isinstance(archetype_mix, (list, tuple)):
        raise PriorGraphInputError(
            f"similarity: archetype_mix must be a mapping or sequence, got {type(archetype_mix).__name__}"
        )
    try:
        tokens = tuple(itertools.islice(archetype_mix, _MAX_TRANSPORT_ITEMS + 1))
    except Exception as exc:
        raise PriorGraphInputError(
            f"similarity: archetype_mix must be a sequence of archetype tokens: {type(exc).__name__}"
        ) from exc
    if len(tokens) > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphInputError(
            f"similarity: archetype_mix exceeds the maximum item count ({_MAX_TRANSPORT_ITEMS})"
        )

    def checked_token(token: Any) -> str:
        if not _is_bounded_token(token, _MAX_ARCHETYPE_LENGTH, _ARCHETYPE_TOKEN_RE):
            raise PriorGraphInputError(
                f"similarity: archetype_mix token must be a string of at most {_MAX_ARCHETYPE_LENGTH} "
                f"identifier characters ([A-Za-z0-9._@:-]), got {_safe_repr(token)}"
            )
        return cast(str, token)

    return Counter(checked_token(token) for token in tokens)


@dataclass(frozen=True)
class TemplateResult:
    """Outcome of :func:`find_template`."""

    found: bool
    shape: GraphShape | None = None
    score: float | None = None
    detail: Mapping[str, object] = field(default_factory=dict)


# Counter ints beyond this bit width are clamped (sign preserved) before
# any Fraction arithmetic: Fraction(10**100000) would materialise a
# 100k-digit numerator on every _score call via the legacy find_template
# path, which accepts unvalidated GraphShape outcomes. 128 bits keeps
# exact ordering far beyond float precision while bounding the work.
_MAX_COUNTER_BITS = 128
_MAX_COUNTER_MAGNITUDE = (1 << _MAX_COUNTER_BITS) - 1


def _exact_counter(value: object) -> Fraction:
    """Exact Fraction for a counter, else 0 (bool/non-finite/non-numeric ignored)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return Fraction(0)
    if isinstance(value, float) and not math.isfinite(value):
        return Fraction(0)
    if isinstance(value, int):
        try:
            bits = int.bit_length(value)
        except Exception:
            return Fraction(0)
        if bits > _MAX_COUNTER_BITS:
            positive = int.__gt__(value, 0)
            magnitude = Fraction(_MAX_COUNTER_MAGNITUDE)
            return magnitude if positive else -magnitude
        try:
            return Fraction(int(value))
        except (OverflowError, ValueError, ZeroDivisionError):
            return Fraction(0)
    try:
        return Fraction(value)
    except (OverflowError, ValueError, ZeroDivisionError):
        return Fraction(0)


def _float_score(score: Fraction) -> float:
    """Float form of an exact score; overflow saturates to +/-inf, never raises."""
    try:
        return float(score)
    except OverflowError:
        return math.inf if score > 0 else -math.inf


def _outcome_bonus(shape: GraphShape) -> Fraction:
    """Prefer shapes with known good outcomes; unknown stays neutral (0).

    Never invents outcomes: only explicit numeric counters on the shape are
    honoured, anything else scores no bonus and no penalty. Exact Fraction
    arithmetic keeps ordering free of float rounding/overflow.
    """
    outcome = shape.outcome
    if not isinstance(outcome, Mapping) or outcome.get("status") == "unknown":
        return Fraction(0)
    passed = _exact_counter(outcome.get("passed", 0) or 0)
    failed = _exact_counter(outcome.get("failed", 0) or 0)
    total = passed + failed
    if total <= 0:
        return Fraction(0)
    return -(passed / total)  # better record -> lower (better) score


def _score(mix: Counter[str], lo: int, hi: int, shape: GraphShape) -> Fraction:
    target = Fraction(lo + hi, 2)
    arche_keys = set(mix) | set(shape.archetype_mix)
    arche_distance = sum(abs(mix.get(k, 0) - shape.archetype_mix.get(k, 0)) for k in arche_keys)
    if lo <= shape.size <= hi:
        size_distance = Fraction(0)
    else:
        size_distance = Fraction(min(abs(shape.size - lo), abs(shape.size - hi)))
        # Scale size distance against the band target so one task more or
        # less does not outweigh a whole archetype mismatch.
        size_distance /= max(target, Fraction(1))
    return Fraction(arche_distance) + size_distance + _outcome_bonus(shape)


def find_template(
    archetype_mix: Any,
    size_band: str | tuple[int, int] | int,
    shapes: list[GraphShape] | tuple[GraphShape, ...] = (),
) -> TemplateResult:
    """Return the structurally-nearest prior graph for the requested mix.

    Scoring uses only the archetype multiset, the size band, and known
    outcome counters. No text is ever compared: a textually identical brief
    with a different structure always loses to a textually distant plan
    with the same structure.

    Empty archive (or no shapes passed) -> explicit none-found result that
    names :data:`MISSING_SUBSTRATE_SURFACE` as the dependency.
    """
    mix = _normalize_mix(archetype_mix, allow_any_iterable=True)
    lo, hi = _band_range(size_band)
    if not shapes:
        return TemplateResult(
            found=False,
            detail={
                "reason": "none-found",
                "dependency": MISSING_SUBSTRATE_SURFACE,
                "hint": "local archive holds no plan shapes; no Substrate list surface to fall back to",
            },
        )
    best_score, best = min(  # shapes non-empty
        ((_score(mix, lo, hi, shape), shape) for shape in shapes),
        key=lambda scored: (scored[0], _shape_sort_key(scored[1])),
    )
    return TemplateResult(
        found=True,
        shape=best,
        score=_float_score(best_score),
        detail={"size_band": band_of(best.size), "requested_band": (lo, hi)},
    )


# ---------------------------------------------------------------------------
# U27 typed prior-graph client seam (DECISION-D04/D10, UNKNOWN-02).
#
# The external Substrate repo is not in this workspace, so the live
# migration/query/retention surface cannot be built here. This seam pins the
# request/response shapes (mirroring find_template / GraphShape, no parallel
# invention) plus two transports: a deferred one that fails closed with a
# typed E-DEP, and an in-memory fixture one for consumers/tests. No live
# network calls are made from this module.


class PriorGraphError(SwarmError):
    """Base for typed prior-graph seam errors (always carries a swarm code)."""


class PriorGraphDeferredError(PriorGraphError):
    """The live Substrate prior-graph transport is deferred (DECISION-D10)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


class PriorGraphRecordError(PriorGraphError):
    """A prior-graph record is malformed (strict fixture/wire shape violated)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_CONTRACT, message)


class PriorGraphInputError(PriorGraphError):
    """A prior-graph request is invalid (empty source, bad limit, ...)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_INPUT, message)


def _deferred_message(operation: str) -> str:
    return (
        f"Substrate prior-graph {operation} is deferred (DECISION-D04/D10, "
        "UNKNOWN-02: external Substrate repo not in workspace): fall back to "
        "the local archive via read_archive through the strict bounded seam "
        "(FixturePriorGraphTransport/PriorGraphClient, with a validated "
        "PriorGraphSimilarityRequest for similarity), or inject "
        "FixturePriorGraphTransport for tests"
    )


_PRIOR_RECORD_KEYS = frozenset({"source", "size", "archetypes", "wave_sizes", "depth", "outcome"})

# Bounds on caller limits and on untrusted transport collections: a request
# limit may never exceed _MAX_LIMIT, and a transport response is never
# materialised beyond the requested limit (or _MAX_TRANSPORT_ITEMS when the
# request carries no limit), so a broken/malicious transport cannot force
# unbounded memory/CPU with a huge or infinite iterable.
_MAX_LIMIT = 1000
_MAX_TRANSPORT_ITEMS = 1000

# Upper bound on every count a strict record may carry (size, depth,
# archetype/wave values, outcome counters). Aligned with the xl size band
# (10**9): a larger value is not a plausible plan shape, and bounding it
# keeps the float()/repr() work in scoring and shape sorting bounded
# instead of letting one huge int (e.g. 10**100000) consume unbounded CPU
# or trip sys.get_int_max_str_digits() as a bare ValueError.
_MAX_COUNT = 10**9


def _safe_repr(value: Any) -> str:
    """Bounded repr for error messages: never formats a huge untrusted value.

    Huge ints return a bit-length placeholder (their repr would allocate
    unboundedly or raise ValueError past the int-to-string digit limit),
    huge str/bytes return a short preview plus length (slicing before
    repr, so the full value is never repr'd), containers and other
    objects return only a type/length tag.
    """
    try:
        if isinstance(value, bool) or value is None:
            return repr(value)
        if isinstance(value, int):
            if value.bit_length() > 63:
                return f"<int:{value.bit_length()} bits>"
            return repr(value)
        if isinstance(value, float):
            return repr(value)
        if isinstance(value, str):
            if len(value) <= 64:
                return repr(value)
            return f"{value[:32]!r}...(len={len(value)})"
        if isinstance(value, bytes):
            if len(value) <= 64:
                return repr(value)
            return f"{value[:32]!r}...(len={len(value)})"
        if isinstance(value, (list, tuple, set, frozenset, dict)):
            return f"<{type(value).__name__} len={len(value)}>"
        return f"<{type(value).__name__}>"
    except Exception:
        return f"<{type(value).__name__}>"

# Bounds on the free-text keys of a strict record. Source and archetype keys
# flow downstream (TemplateResult.detail["prior_source"], shape consumers),
# so -- like outcome keys -- they get a length/charset bound instead of an
# unbounded attacker-controlled text channel: identifier characters only,
# no whitespace or control characters that could smuggle prompt text.
_MAX_SOURCE_LENGTH = 128
_MAX_ARCHETYPE_LENGTH = 128
_SOURCE_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_ARCHETYPE_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@:-]*")


def _is_bounded_token(value: Any, max_length: int, pattern: re.Pattern[str]) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and pattern.fullmatch(value) is not None
    )

# The only numeric outcome counter keys a strict prior-graph record may
# carry. Anything else (``status``/``brief``/``notes``/... or an arbitrary
# key) is text-bearing or unknown by definition and is refused, so an
# outcome can never smuggle contents past the shapes-only contract.
_OUTCOME_COUNTER_KEYS = frozenset(
    {
        "completed",
        "count",
        "done",
        "error_count",
        "errors",
        "failed",
        "failed_count",
        "failures",
        "first_pass",
        "passed",
        "passed_count",
        "passes",
        "rework_loops",
        "rework_transitions",
        "score",
        "skipped",
        "succeeded",
        "successes",
        "total",
        "warnings",
    }
)


def _finite_nonneg_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return 0 <= value <= _MAX_COUNT
    return math.isfinite(value) and 0 <= value <= _MAX_COUNT


def _materialize(value: Any, operation: str, what: str, max_items: int) -> tuple[Any, ...]:
    """Tuple-ise an untrusted collection, bounded, or raise typed E-CONTRACT.

    Iteration stops after ``max_items + 1`` items (never ``tuple(value)`` on
    an unbounded iterable), so a huge or infinite transport iterable fails
    loudly instead of consuming unbounded memory/CPU.
    """
    if value is None or isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed {what}: {_safe_repr(value)}"
        )
    try:
        iterator = iter(value)
    except Exception as exc:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed {what}: {_safe_repr(value)}"
        ) from exc
    try:
        items = tuple(itertools.islice(iterator, max_items + 1))
    except Exception as exc:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed {what}: {_safe_repr(value)}"
        ) from exc
    if len(items) > max_items:
        # Close an early-stopped generator promptly so its finally blocks
        # run now instead of at GC; a no-op for list/tuple iterators.
        close = getattr(iterator, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        raise PriorGraphRecordError(
            f"{operation}: transport returned more than {max_items} {what} "
            "(exceeds the requested limit / maximum)"
        )
    return items


def _effective_cap(limit: int | None) -> int:
    """Item cap for a transport collection: the request limit, else the max."""
    return _MAX_TRANSPORT_ITEMS if limit is None else limit


def shape_to_record(shape: GraphShape) -> dict[str, Any]:
    """Serialise a GraphShape to the strict prior-graph record dict."""
    return {
        "source": shape.source,
        "size": shape.size,
        "archetypes": dict(shape.archetypes),
        "wave_sizes": list(shape.wave_sizes),
        "depth": shape.depth,
        "outcome": dict(shape.outcome),
    }


def _nonneg_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_COUNT:
        raise PriorGraphRecordError(
            f"prior-graph record: {what} must be a non-negative int at most {_MAX_COUNT}, got {_safe_repr(value)}"
        )
    return int(value)


def record_to_shape(record: Mapping[str, Any]) -> GraphShape:
    """Strictly project one prior-graph record dict to its GraphShape.

    Unlike read_archive's fail-open local scan, a malformed fixture/wire
    record is refused loudly (PriorGraphRecordError / E-CONTRACT): unknown
    or text-bearing fields are rejected -- shapes only, never contents.
    """
    if not isinstance(record, Mapping):
        raise PriorGraphRecordError(f"prior-graph record must be a mapping, got {type(record).__name__}")
    try:
        keys = set(itertools.islice(record.keys(), len(_PRIOR_RECORD_KEYS) + 1))
    except Exception as exc:
        raise PriorGraphRecordError(
            f"prior-graph record fields must be exactly {sorted(_PRIOR_RECORD_KEYS)}"
        ) from exc
    if keys != _PRIOR_RECORD_KEYS:
        raise PriorGraphRecordError(
            f"prior-graph record fields must be exactly {sorted(_PRIOR_RECORD_KEYS)}, got {[_safe_repr(k) for k in sorted(keys, key=_safe_repr)]}"
        )
    source = record["source"]
    if not _is_bounded_token(source, _MAX_SOURCE_LENGTH, _SOURCE_TOKEN_RE):
        raise PriorGraphRecordError(
            f"prior-graph record: source must be a string of at most {_MAX_SOURCE_LENGTH} "
            f"identifier characters ([A-Za-z0-9._-]), got {_safe_repr(source)}"
        )
    size = _nonneg_int(record["size"], "size")
    depth = _nonneg_int(record["depth"], "depth")
    archetypes_raw = record["archetypes"]
    if not isinstance(archetypes_raw, Mapping):
        raise PriorGraphRecordError("prior-graph record: archetypes must be a mapping")
    try:
        archetypes_len = len(archetypes_raw)
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: archetypes must be a mapping") from exc
    if archetypes_len > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: archetypes exceeds the maximum item count")
    # islice is authoritative: a Mapping subclass can lie about __len__.
    try:
        archetype_items = tuple(itertools.islice(archetypes_raw.items(), _MAX_TRANSPORT_ITEMS + 1))
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: archetypes must be a mapping") from exc
    if len(archetype_items) > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: archetypes exceeds the maximum item count")

    def checked_archetype(item: tuple[Any, Any]) -> tuple[str, int]:
        try:
            key, value = item
        except (TypeError, ValueError) as exc:
            raise PriorGraphRecordError("prior-graph record: archetypes must be a mapping") from exc
        if not _is_bounded_token(key, _MAX_ARCHETYPE_LENGTH, _ARCHETYPE_TOKEN_RE):
            raise PriorGraphRecordError(
                f"prior-graph record: archetype key must be a string of at most "
                f"{_MAX_ARCHETYPE_LENGTH} identifier characters ([A-Za-z0-9._@:-]), got {_safe_repr(key)}"
            )
        return key, _nonneg_int(value, f"archetypes[{_safe_repr(key)}]")

    archetypes = dict(checked_archetype(item) for item in archetype_items)
    wave_raw = record["wave_sizes"]
    if not isinstance(wave_raw, (list, tuple)):
        raise PriorGraphRecordError("prior-graph record: wave_sizes must be a list of ints")
    try:
        wave_len = len(wave_raw)
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: wave_sizes must be a list of ints") from exc
    if wave_len > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: wave_sizes exceeds the maximum item count")
    try:
        wave_items = tuple(itertools.islice(wave_raw, _MAX_TRANSPORT_ITEMS + 1))
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: wave_sizes must be a list of ints") from exc
    if len(wave_items) > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: wave_sizes exceeds the maximum item count")
    wave_sizes = tuple(_nonneg_int(v, "wave_sizes[]") for v in wave_items)
    outcome_raw = record["outcome"]
    if not isinstance(outcome_raw, Mapping):
        raise PriorGraphRecordError("prior-graph record: outcome must be a mapping with string keys")
    try:
        outcome_len = len(outcome_raw)
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: outcome must be a mapping with string keys") from exc
    if outcome_len > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: outcome exceeds the maximum item count")
    try:
        outcome_items = tuple(itertools.islice(outcome_raw.items(), _MAX_TRANSPORT_ITEMS + 1))
    except Exception as exc:
        raise PriorGraphRecordError("prior-graph record: outcome must be a mapping with string keys") from exc
    if len(outcome_items) > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphRecordError("prior-graph record: outcome exceeds the maximum item count")
    try:
        outcome_dict = dict(outcome_items)
    except (TypeError, ValueError) as exc:
        raise PriorGraphRecordError("prior-graph record: outcome must be a mapping with string keys") from exc
    if not all(isinstance(k, str) for k in outcome_dict):
        raise PriorGraphRecordError("prior-graph record: outcome must be a mapping with string keys")
    if set(outcome_dict) == {"status"} and outcome_dict["status"] == "unknown":
        outcome: dict[str, Any] = {"status": "unknown"}
    elif (
        bool(outcome_dict)
        and set(outcome_dict) <= _OUTCOME_COUNTER_KEYS
        and all(_finite_nonneg_number(v) for v in outcome_dict.values())
    ):
        outcome = dict(outcome_dict)
    else:
        raise PriorGraphRecordError(
            'prior-graph record: outcome must be {"status": "unknown"} or a non-empty mapping '
            f"of finite non-negative numeric counters with keys in {sorted(_OUTCOME_COUNTER_KEYS)}"
        )
    return GraphShape(
        source=source,
        size=size,
        archetypes=tuple(sorted(archetypes.items())),
        wave_sizes=wave_sizes,
        depth=depth,
        outcome=outcome,
    )


def _is_plain_str(value: Any) -> TypeGuard[str]:
    """True for plain str (and StrEnum members, whose equality is
    enum-defined); a hostile str subclass with rigged __eq__/__str__
    is not a plain source string."""
    return type(value) is str or isinstance(value, enum.Enum)


def _plain_str_value(value: Any) -> Any:
    """The plain str an enum source carries (Enum.__str__ is not the
    value for (str, Enum) mixins)."""
    return value.value if isinstance(value, enum.Enum) else value


def _validate_shape_strict(shape: Any, operation: str) -> GraphShape:
    """Re-validate an untrusted GraphShape through the strict record contract."""
    if not isinstance(shape, GraphShape):
        raise PriorGraphRecordError(
            f"{operation}: transport returned non-GraphShape {type(shape).__name__}"
        )
    # Length-check before shape_to_record copies the collections, so an
    # oversized archetypes/wave_sizes/outcome is refused after O(1) len()
    # calls instead of after unbounded dict()/list() copying.
    try:
        field_lengths = (
            ("archetypes", len(shape.archetypes)),
            ("wave_sizes", len(shape.wave_sizes)),
            ("outcome", len(shape.outcome)),
        )
    except Exception as exc:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed GraphShape: {type(exc).__name__}"
        ) from exc
    oversized = next((name for name, length in field_lengths if length > _MAX_TRANSPORT_ITEMS), None)
    if oversized is not None:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed GraphShape: "
            f"{oversized} exceeds the maximum item count"
        )
    # Bounded materialisation before shape_to_record copies: len() above is
    # only a fast path -- a subclass can lie about __len__ while iterating
    # millions, so islice caps are authoritative here too.
    try:
        archetypes_bounded = tuple(itertools.islice(shape.archetypes, _MAX_TRANSPORT_ITEMS + 1))
        wave_bounded = tuple(itertools.islice(shape.wave_sizes, _MAX_TRANSPORT_ITEMS + 1))
        if isinstance(shape.outcome, Mapping):
            outcome_bounded = tuple(itertools.islice(shape.outcome.items(), _MAX_TRANSPORT_ITEMS + 1))
        else:
            outcome_bounded = tuple(itertools.islice(shape.outcome, _MAX_TRANSPORT_ITEMS + 1))
        # Re-iterate the originals: a one-shot/stateful iterable that
        # raises or changes on the second pass is malformed (downstream
        # consumers iterate the collections again), and a lying __len__
        # is caught by the bounded comparison. Hostile __eq__ raising
        # here is likewise malformed, caught below as typed.
        if tuple(itertools.islice(shape.archetypes, _MAX_TRANSPORT_ITEMS + 1)) != archetypes_bounded \
                or tuple(itertools.islice(shape.wave_sizes, _MAX_TRANSPORT_ITEMS + 1)) != wave_bounded:
            raise PriorGraphRecordError(
                f"{operation}: transport returned malformed GraphShape: "
                "a field changed on re-iteration"
            )
        _outcome_again = tuple(itertools.islice(
            shape.outcome.items() if isinstance(shape.outcome, Mapping) else shape.outcome,
            _MAX_TRANSPORT_ITEMS + 1))
        if _outcome_again != outcome_bounded:
            raise PriorGraphRecordError(
                f"{operation}: transport returned malformed GraphShape: "
                "a field changed on re-iteration"
            )
    except PriorGraphRecordError:
        raise
    except Exception as exc:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed GraphShape: {type(exc).__name__}"
        ) from exc
    if (
        len(archetypes_bounded) > _MAX_TRANSPORT_ITEMS
        or len(wave_bounded) > _MAX_TRANSPORT_ITEMS
        or len(outcome_bounded) > _MAX_TRANSPORT_ITEMS
    ):
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed GraphShape: "
            "a field exceeds the maximum item count"
        )
    try:
        outcome_dict = dict(outcome_bounded)
        sanitized = GraphShape(
            source=shape.source,
            size=shape.size,
            archetypes=archetypes_bounded,
            wave_sizes=wave_bounded,
            depth=shape.depth,
            outcome=outcome_dict,
        )
        record = shape_to_record(sanitized)
    except (TypeError, ValueError, AttributeError) as exc:
        raise PriorGraphRecordError(
            f"{operation}: transport returned malformed GraphShape: {type(exc).__name__}"
        ) from exc
    try:
        return record_to_shape(record)
    except PriorGraphRecordError as exc:
        raise PriorGraphRecordError(f"{operation}: {exc}") from exc


def _shape_sort_key(shape: GraphShape) -> tuple[Any, ...]:
    """Full deterministic tie-break key for a shape (source included first)."""
    outcome = shape.outcome
    # Legacy find_template shapes may carry a non-Mapping outcome, which
    # _outcome_bonus scores neutrally; sort those as empty rather than crash.
    # A forged Mapping whose items() yields non-pairs or raises is likewise
    # malformed-but-tolerated here: sort it as empty, matching _outcome_bonus.
    if isinstance(outcome, Mapping):
        try:
            # Bounded keys as well as values: _safe_repr never materialises
            # a huge str(k) (10**5000, a 1MB string, a hostile __str__).
            # islice caps a forged items() iterator; a non-pair/unorderable
            # entry still sorts as empty, matching _outcome_bonus tolerance
            # on the legacy find_template path.
            items = tuple(itertools.islice(outcome.items(), _MAX_TRANSPORT_ITEMS + 1))
            if len(items) > _MAX_TRANSPORT_ITEMS:
                outcome_key: tuple[tuple[str, str], ...] = ()
            else:
                outcome_key = tuple(sorted((_safe_repr(k), _safe_repr(v)) for k, v in items))
        except Exception:
            outcome_key = ()
    else:
        outcome_key = ()
    return (
        shape.source,
        shape.size,
        shape.archetypes,
        shape.wave_sizes,
        shape.depth,
        outcome_key,
    )


@dataclass(frozen=True)
class PriorGraphListRequest:
    limit: int | None = None

    def __post_init__(self) -> None:
        _check_limit(self.limit, "list_priors")


@dataclass(frozen=True)
class PriorGraphHistoryRequest:
    source: str

    def __post_init__(self) -> None:
        try:
            valid = isinstance(self.source, str) and bool(self.source.strip())
        except Exception as exc:
            raise PriorGraphInputError("history: source must be a non-empty string") from exc
        if not valid:
            raise PriorGraphInputError("history: source must be a non-empty string")


@dataclass(frozen=True)
class PriorGraphSimilarityRequest:
    archetype_mix: Any
    size_band: Any
    limit: int | None = None

    def __post_init__(self) -> None:
        _check_limit(self.limit, "similarity")
        # Snapshot the normalized Counter: the request is frozen, so a
        # caller mutating the original list/dict afterwards must not
        # change the mix transports later re-read from this request.
        # _validated_mix is an immutable copy: mutating the exposed
        # Counter afterwards is detected against it, not re-deriving a
        # fresh snapshot from the mutated Counter.
        normalized = _normalize_mix(self.archetype_mix)
        object.__setattr__(self, "archetype_mix", Counter(normalized))
        object.__setattr__(self, "_validated_mix", tuple(sorted(normalized.items())))
        try:
            _strict_band_range(self.size_band)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise PriorGraphInputError(f"similarity: invalid size_band {_safe_repr(self.size_band)}: {exc}") from exc


@dataclass(frozen=True)
class PriorGraphListResponse:
    shapes: tuple[GraphShape, ...] = ()


@dataclass(frozen=True)
class PriorGraphHistoryResponse:
    source: str
    shapes: tuple[GraphShape, ...] = ()


@dataclass(frozen=True)
class PriorGraphSimilarity:
    shape: GraphShape
    score: float


@dataclass(frozen=True)
class PriorGraphSimilarityResponse:
    ranked: tuple[PriorGraphSimilarity, ...] = ()


def _check_limit(limit: int | None, operation: str) -> None:
    if limit is None:
        return
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_LIMIT:
        raise PriorGraphInputError(f"{operation}: limit must be a positive int at most {_MAX_LIMIT} or None, got {_safe_repr(limit)}")


def _check_list_request(request: Any) -> PriorGraphListRequest:
    if not isinstance(request, PriorGraphListRequest):
        raise PriorGraphInputError(f"list_priors: request must be PriorGraphListRequest, got {type(request).__name__}")
    _check_limit(request.limit, "list_priors")
    return request


def _check_history_request(request: Any) -> PriorGraphHistoryRequest:
    if not isinstance(request, PriorGraphHistoryRequest):
        raise PriorGraphInputError(f"history: request must be PriorGraphHistoryRequest, got {type(request).__name__}")
    try:
        valid = isinstance(request.source, str) and bool(request.source.strip())
    except Exception as exc:
        raise PriorGraphInputError("history: source must be a non-empty string") from exc
    if not valid:
        raise PriorGraphInputError("history: source must be a non-empty string")
    return request


def _stored_mix(request: Any) -> Counter[str] | None:
    stored = getattr(request, "_validated_mix", None)
    if isinstance(stored, tuple):
        try:
            return Counter(dict(stored))
        except Exception:
            return None
    return None


def _validated_stored_mix(request: Any) -> Counter[str] | None:
    """Validated immutable snapshot mix, or None when no snapshot is present.

    A present-but-malformed snapshot is a mutation, never silently
    ignored in favour of re-reading the mutable archetype_mix.
    """
    stored = getattr(request, "_validated_mix", None)
    if not isinstance(stored, tuple):
        return None
    if len(stored) > _MAX_TRANSPORT_ITEMS:
        raise PriorGraphInputError("similarity: archetype_mix was mutated after construction")
    mix: Counter[str] = Counter()

    def add_count(item: Any) -> None:
        try:
            key, value = item
        except (TypeError, ValueError) as exc:
            raise PriorGraphInputError("similarity: archetype_mix was mutated after construction") from exc
        if (
            not _is_bounded_token(key, _MAX_ARCHETYPE_LENGTH, _ARCHETYPE_TOKEN_RE)
            or isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= _MAX_COUNT
        ):
            raise PriorGraphInputError("similarity: archetype_mix was mutated after construction")
        mix[key] += value
        if mix[key] > _MAX_COUNT:
            raise PriorGraphInputError("similarity: archetype_mix was mutated after construction")

    kernel.each(add_count, stored)
    return mix


def _plain_mutable_mix(request: Any) -> Counter[str] | None:
    """Mix of a plain (exact-type) mutable field, else None (do not read).

    Only exact Counter/dict/list/tuple fields -- whose storage cannot
    toggle between iterations -- are compared against the snapshot.
    Any other Mapping/sequence (e.g. a stateful items() that yields a
    different mix per read) is never invoked when a validated snapshot
    exists: the snapshot is the sole validated mix.
    """
    mutable = getattr(request, "archetype_mix", None)
    mutable_type = type(mutable)
    if mutable_type is Counter:
        return mutable
    if mutable_type in (dict, list, tuple):
        return _normalize_mix(mutable)
    return None


def _snapshot_similarity_checked(request: Any) -> tuple[Counter[str], tuple[int, int], int | None]:
    """Validate a similarity request once and return its scoring snapshot.

    When a validated stored snapshot is present it is the sole mix:
    the mutable archetype_mix is not re-normalized (a stateful Mapping
    toggling back to the stored value on a comparison read must not
    influence -- or evade detection for -- scoring), except for a
    plain exact-type field compared directly for mutation. Without a
    snapshot the mutable field is normalized exactly once and frozen.
    """
    if not isinstance(request, PriorGraphSimilarityRequest):
        raise PriorGraphInputError(f"similarity: request must be PriorGraphSimilarityRequest, got {type(request).__name__}")
    _check_limit(request.limit, "similarity")
    try:
        band = _strict_band_range(request.size_band)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise PriorGraphInputError(f"similarity: invalid size_band {_safe_repr(request.size_band)}: {exc}") from exc
    stored = _validated_stored_mix(request)
    if stored is not None:
        plain = _plain_mutable_mix(request)
        if plain is not None and plain != stored:
            raise PriorGraphInputError("similarity: archetype_mix was mutated after construction")
        return Counter(stored), band, request.limit
    archetype_mix = getattr(request, "archetype_mix", None)
    if not isinstance(archetype_mix, (Mapping, Counter, list, tuple)):
        raise PriorGraphInputError(f"similarity: archetype_mix must be a mapping or sequence, got {type(archetype_mix).__name__}")
    normalized = _normalize_mix(archetype_mix)
    try:
        object.__setattr__(request, "_validated_mix", tuple(sorted(normalized.items())))
        object.__setattr__(request, "archetype_mix", Counter(normalized))
    except Exception:
        pass
    return Counter(normalized), band, request.limit


def _check_similarity_request(request: Any) -> PriorGraphSimilarityRequest:
    _snapshot_similarity_checked(request)
    checked: PriorGraphSimilarityRequest = request
    return checked


def _snapshot_similarity(request: PriorGraphSimilarityRequest) -> tuple[Counter[str], tuple[int, int], int | None]:
    """Private copies of the request fields validation re-derives scores from.

    Taken before the untrusted transport runs: it can rewrite the frozen
    request via object.__setattr__ (or mutate the Counter in place), so the
    client must neither re-read those fields afterwards nor let a tampered
    value surface as a bare input error. The mix comes from the immutable
    validated snapshot when present, never re-derived from the mutable
    Counter a caller/transport may have mutated since _check.
    """
    stored = _stored_mix(request)
    mix = stored if stored is not None else Counter(_normalize_mix(request.archetype_mix))
    return mix, _strict_band_range(request.size_band), request.limit


def _ensure_similarity_unmutated(
    request: PriorGraphSimilarityRequest,
    snapshot: tuple[Counter[str], tuple[int, int], int | None],
) -> None:
    mix, band, limit = snapshot
    try:
        current_band = _strict_band_range(request.size_band)
        stored = _validated_stored_mix(request)
        if stored is not None:
            # Stored snapshot is sole validated mix: never re-normalize a
            # non-plain mutable field (stateful Mapping toggle evasion).
            plain = _plain_mutable_mix(request)
            mutated = stored != mix or (plain is not None and plain != mix)
        else:
            mutated = _normalize_mix(request.archetype_mix) != mix
        # Exact-type checks short-circuit before ==/!=, so a forged
        # subclass with raising comparisons is never invoked; any
        # raising comparison on a same-type value is caught below.
        current_limit = request.limit
        mutated = (
            mutated
            or type(current_band[0]) is not type(band[0])
            or type(current_band[1]) is not type(band[1])
            or current_band != band
            or type(current_limit) is not type(limit)
            or current_limit != limit
        )
    except Exception as exc:
        raise PriorGraphRecordError(
            f"similarity: transport mutated the request: {type(exc).__name__}"
        ) from exc
    if mutated:
        raise PriorGraphRecordError("similarity: transport mutated the request")


class PriorGraphTransport(Protocol):
    """Interface for the future Substrate prior-graph transport (DECISION-D10).

    No implementation in this repo performs a live external call.
    """

    def list_priors(self, request: PriorGraphListRequest) -> PriorGraphListResponse:
        ...

    def history(self, request: PriorGraphHistoryRequest) -> PriorGraphHistoryResponse:
        ...

    def similarity(self, request: PriorGraphSimilarityRequest) -> PriorGraphSimilarityResponse:
        ...


class DeferredPriorGraphTransport:
    """PriorGraphTransport placeholder: deferred per DECISION-D04/D10, no network."""

    def list_priors(self, request: PriorGraphListRequest) -> PriorGraphListResponse:
        _check_list_request(request)
        raise PriorGraphDeferredError(_deferred_message("list"))

    def history(self, request: PriorGraphHistoryRequest) -> PriorGraphHistoryResponse:
        _check_history_request(request)
        raise PriorGraphDeferredError(_deferred_message("history"))

    def similarity(self, request: PriorGraphSimilarityRequest) -> PriorGraphSimilarityResponse:
        _check_similarity_request(request)
        raise PriorGraphDeferredError(_deferred_message("similarity"))


class FixturePriorGraphTransport:
    """In-memory PriorGraphTransport over strict prior-graph records.

    Records are GraphShape instances or record dicts (see shape_to_record);
    each is validated at construction and malformed records are refused
    loudly. List/history preserve insertion order; similarity ranks by
    (score, full shape tie-break) using find_template's scoring, so
    selection is deterministic regardless of store order.
    """

    def __init__(self, records: Iterable[GraphShape | Mapping[str, Any]] = ()) -> None:

        def as_shape(record: Any) -> GraphShape:
            if isinstance(record, GraphShape):
                return _validate_shape_strict(record, "FixturePriorGraphTransport")
            return record_to_shape(record)

        self._shapes: tuple[GraphShape, ...] = tuple(
            as_shape(record)
            for record in _materialize(records, "FixturePriorGraphTransport", "records", _MAX_TRANSPORT_ITEMS)
        )

    def list_priors(self, request: PriorGraphListRequest) -> PriorGraphListResponse:
        _check_list_request(request)
        shapes = self._shapes if request.limit is None else self._shapes[: request.limit]
        return PriorGraphListResponse(shapes=shapes)

    def history(self, request: PriorGraphHistoryRequest) -> PriorGraphHistoryResponse:
        _check_history_request(request)
        try:
            requested = request.source
            shapes = tuple(s for s in self._shapes if s.source == requested)
        except Exception as exc:
            raise PriorGraphInputError("history: source must be a non-empty string") from exc
        return PriorGraphHistoryResponse(source=requested, shapes=shapes)

    def similarity(self, request: PriorGraphSimilarityRequest) -> PriorGraphSimilarityResponse:
        # Score only from the snapshot taken by the single validated
        # normalization; never re-read the mutable request fields.
        mix, (lo, hi), limit = _snapshot_similarity_checked(request)
        scored = sorted(
            ((_score(mix, lo, hi, s), _shape_sort_key(s), s) for s in self._shapes),
            key=lambda item: (item[0], item[1]),
        )
        ranked = [
            PriorGraphSimilarity(shape=s, score=_float_score(score)) for score, _key, s in scored
        ]
        if limit is not None:
            ranked = ranked[:limit]
        return PriorGraphSimilarityResponse(ranked=tuple(ranked))


# Hit scores are recomputed from validated shapes/mixes, so any
# legitimate score is far below this cap; bounding magnitude (by
# bit_length, before any Fraction conversion or tolerance arithmetic)
# keeps a hostile 10**50000 int/Fraction from forcing giant allocations.
_MAX_HIT_SCORE_BITS = 128
_MAX_HIT_SCORE = 1 << 64


def _bounded_hit_fraction(score: Any) -> Fraction:
    """Exact Fraction for a transport hit score, magnitude-bounded first."""
    if isinstance(score, bool) or not isinstance(score, (int, float, Fraction)):
        raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
    if isinstance(score, float):
        if not math.isfinite(score):
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
        if abs(score) > _MAX_HIT_SCORE:
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
        return Fraction(score)
    if isinstance(score, int):
        if int.bit_length(score) > _MAX_HIT_SCORE_BITS:
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
        frac = Fraction(int(score))
    else:  # Fraction (incl. subclasses): bound numerator/denominator first
        try:
            numerator, denominator = score.numerator, score.denominator
        except Exception as exc:
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}") from exc
        if (
            isinstance(numerator, bool) or not isinstance(numerator, int)
            or isinstance(denominator, bool) or not isinstance(denominator, int)
            or int.bit_length(numerator) > _MAX_HIT_SCORE_BITS
            or int.bit_length(denominator) > _MAX_HIT_SCORE_BITS
            or int.bit_length(numerator) - int.bit_length(denominator) > 64
        ):
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
        try:
            frac = Fraction(numerator, denominator)
        except (OverflowError, ValueError, ZeroDivisionError) as exc:
            raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}") from exc
    if abs(frac) > _MAX_HIT_SCORE:
        raise PriorGraphRecordError(f"similarity: hit score must be finite, got {_safe_repr(score)}")
    return frac


class PriorGraphClient:
    """Typed consumer facade over a PriorGraphTransport.

    Re-validates transport responses so a broken transport fails loudly
    (E-CONTRACT) instead of leaking malformed shapes downstream.
    """

    def __init__(self, transport: PriorGraphTransport) -> None:
        self.transport = transport

    @staticmethod
    def _checked_shapes(shapes: Any, operation: str, limit: int | None = None) -> tuple[GraphShape, ...]:
        return tuple(
            _validate_shape_strict(shape, operation)
            for shape in _materialize(shapes, operation, "shapes", _effective_cap(limit))
        )

    @staticmethod
    def _validated_ranked(
        response: Any,
        archetype_mix: Any,
        size_band: Any,
        limit: int | None = None,
    ) -> tuple[PriorGraphSimilarity, ...]:
        try:
            mix = _normalize_mix(archetype_mix)
            lo, hi = _strict_band_range(size_band)
        except Exception as exc:
            raise PriorGraphRecordError(
                f"similarity: transport mutated the request: {type(exc).__name__}"
            ) from exc

        def verified(hit: Any) -> tuple[tuple[Fraction, tuple[Any, ...]], PriorGraphSimilarity]:
            if not isinstance(hit, PriorGraphSimilarity):
                raise PriorGraphRecordError("similarity: transport returned a malformed ranked hit")
            validated_shape = _validate_shape_strict(hit.shape, "similarity")
            hit_score = _bounded_hit_fraction(hit.score)
            expected = _score(mix, lo, hi, validated_shape)
            # Accept only the exact score or its exact float rounding
            # (FixturePriorGraphTransport returns _float_score(expected)):
            # a relative tolerance would mask large absolute disagreements.
            expected_float = _float_score(expected)
            if hit_score != expected and not (
                math.isfinite(expected_float) and hit_score == Fraction(expected_float)
            ):
                raise PriorGraphRecordError(
                    f"similarity: hit score {_safe_repr(hit.score)} does not match recomputed score {_safe_repr(expected)} for source {_safe_repr(validated_shape.source)}"
                )
            exact_key = (expected, _shape_sort_key(validated_shape))
            return exact_key, PriorGraphSimilarity(shape=validated_shape, score=_float_score(expected))

        checked = [
            verified(hit)
            for hit in _materialize(getattr(response, "ranked", None), "similarity", "ranked", _effective_cap(limit))
        ]
        exact_keys = [exact_key for exact_key, _ in checked]
        if exact_keys != sorted(exact_keys):
            raise PriorGraphRecordError(
                "similarity: transport returned ranked hits not ordered by (score, shape)"
            )
        return tuple(hit for _, hit in checked)

    @staticmethod
    def _transport_clone(request: Any) -> Any:
        # The transport is untrusted: hand it a copy, never the caller's
        # live object, so object.__setattr__ mutations cannot persist on
        # the caller's request and take effect on a later retry/fallback.
        return copy.copy(request)

    @staticmethod
    def _similarity_clone(
        request: PriorGraphSimilarityRequest,
        snapshot: tuple[Counter[str], tuple[int, int], int | None],
    ) -> PriorGraphSimilarityRequest:
        cloned = copy.copy(request)
        object.__setattr__(cloned, "archetype_mix", Counter(snapshot[0]))
        object.__setattr__(cloned, "_validated_mix", tuple(sorted(snapshot[0].items())))
        return cloned

    def list_priors(self, request: PriorGraphListRequest) -> PriorGraphListResponse:
        _check_list_request(request)
        limit = request.limit
        cloned = self._transport_clone(request)
        response = self.transport.list_priors(cloned)
        try:
            mutated = type(cloned.limit) is not type(limit) or cloned.limit != limit
        except Exception as exc:
            raise PriorGraphRecordError("list_priors: transport mutated the request") from exc
        if mutated:
            raise PriorGraphRecordError("list_priors: transport mutated the request")
        return PriorGraphListResponse(
            shapes=self._checked_shapes(getattr(response, "shapes", None), "list_priors", limit)
        )

    def history(self, request: PriorGraphHistoryRequest) -> PriorGraphHistoryResponse:
        _check_history_request(request)
        requested_source = request.source
        cloned = self._transport_clone(request)
        response = self.transport.history(cloned)
        try:
            mutated = type(cloned.source) is not type(requested_source) or cloned.source != requested_source
        except Exception as exc:
            raise PriorGraphRecordError("history: transport mutated the request") from exc
        if mutated:
            raise PriorGraphRecordError("history: transport mutated the request")
        source = None
        try:
            source = getattr(response, "source", None)
            if not _is_plain_str(source) or not source.strip():
                raise PriorGraphRecordError(f"history: transport returned malformed source {_safe_repr(source)}")
            if source != requested_source:
                raise PriorGraphRecordError(
                    f"history: transport returned source {_safe_repr(source)} for request source {_safe_repr(requested_source)}"
                )
        except PriorGraphRecordError:
            raise
        except Exception as exc:
            raise PriorGraphRecordError(
                f"history: transport returned malformed source {_safe_repr(source)}"
            ) from exc
        # PriorGraphHistoryRequest has no limit field, so limit=None caps
        # at _MAX_TRANSPORT_ITEMS: exactly that many shapes is accepted,
        # one more is refused loudly by _materialize (never truncated).
        shapes = self._checked_shapes(getattr(response, "shapes", None), "history", None)

        def require_requested_source(shape: GraphShape) -> None:
            try:
                if not _is_plain_str(shape.source):
                    raise PriorGraphRecordError(
                        f"history: transport returned shape for source {_safe_repr(shape.source)} for request source {_safe_repr(requested_source)}"
                    )
                mismatch = _plain_str_value(shape.source) != _plain_str_value(requested_source)
            except Exception as exc:
                raise PriorGraphRecordError(
                    f"history: transport returned shape for source {_safe_repr(shape.source)} for request source {_safe_repr(requested_source)}"
                ) from exc
            if mismatch:
                raise PriorGraphRecordError(
                    f"history: transport returned shape for source {_safe_repr(shape.source)} for request source {_safe_repr(requested_source)}"
                )

        kernel.each(require_requested_source, shapes)
        return PriorGraphHistoryResponse(source=requested_source, shapes=shapes)

    def similarity(self, request: PriorGraphSimilarityRequest) -> PriorGraphSimilarityResponse:
        snapshot = _snapshot_similarity_checked(request)
        cloned = self._similarity_clone(request, snapshot)
        response = self.transport.similarity(cloned)
        _ensure_similarity_unmutated(cloned, snapshot)
        ranked = self._validated_ranked(response, snapshot[0], snapshot[1], snapshot[2])
        return PriorGraphSimilarityResponse(ranked=ranked)

    def find_nearest(
        self,
        archetype_mix: Mapping[str, int] | Counter[str] | list[str] | tuple[str, ...],
        size_band: str | tuple[int, int] | int,
    ) -> TemplateResult:
        """Nearest prior graph via the transport, as the existing TemplateResult.

        Empty store -> the same none-found result as find_template (cites
        MISSING_SUBSTRATE_SURFACE). Deferred transport -> typed E-DEP.
        """
        request = PriorGraphSimilarityRequest(archetype_mix, size_band)
        snapshot = _snapshot_similarity_checked(request)
        cloned = self._similarity_clone(request, snapshot)
        response = self.transport.similarity(cloned)
        _ensure_similarity_unmutated(cloned, snapshot)
        ranked = self._validated_ranked(response, snapshot[0], snapshot[1])
        if not ranked:
            return TemplateResult(
                found=False,
                detail={
                    "reason": "none-found",
                    "dependency": MISSING_SUBSTRATE_SURFACE,
                    "hint": "prior-graph transport holds no shapes; no Substrate list surface to fall back to",
                },
            )
        # _validated_ranked already ordered by exact Fraction score;
        # ranked[0] preserves ordering beyond float precision.
        best = ranked[0]
        lo, hi = snapshot[1]
        return TemplateResult(
            found=True,
            shape=best.shape,
            score=float(best.score),
            detail={
                "size_band": band_of(best.shape.size),
                "requested_band": (lo, hi),
                "prior_source": best.shape.source,
            },
        )
