"""SP-2 pstack profile: verify/deslop/prove-it/review as gate-lane bundles.

Maps pstack vocabulary into profile states and runs verification bundles as
gate lanes. Verdicts are cached keyed by diff hash + generation, so a
generation bump honestly invalidates (the old key is simply never hit
again) without any deletion or proof faking. E11 (SPE-47422): the cache
now sits on the real fabric cache plane when one is configured --
``swarm.fabric_cache`` (DragonflyDB/Redis via ``DRAGONFLY_URL``) -- so
verdicts are shared cross-session and cross-process, with
``backend == "fabric-cache"`` and ``plane`` naming the endpoint
(credential-free). The plane is cache only, never the sole holder:
verdicts remain re-derivable from their run records. When no plane is
configured or the plane is down, the cache honestly degrades to a
local dict fallback (``backend == "local-fallback"``) -- the degraded
mode, not the only mode -- and a plane failure never yields a false
hit. Only verified verdicts are cached; failures are never cached.

Deslop / prove-it outcomes are written as lane lessons at production
time (E7, P-SPE-20 Phase 5): each candidate built by
``swarm.lane_lessons.build_candidate`` is offered through the governed
door (``lane_lessons.offer`` -> ``swarm.memory.memory_write``) first.
Only when the governed door does not admit the lesson (unavailable,
quarantined, proposal, conflict) does the profile-local store keep it,
labelled ``storage == "local-fallback"`` with the governed state that
refused it — the local store is the degraded fallback, not the primary
path. Governed-admitted lessons are labelled ``storage == "governed"``
with their entry id and the ``lane-writeback`` origin marker, and are
recalled cross-session through governed memory search, not from the
local store.

Stdlib-only, typed. Imports of sibling ``swarm`` modules are lazy and
defensive (as in ``swarm/fabric.py``) so this module also loads standalone
via ``importlib.util.spec_from_file_location``.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

__all__ = [
    "DIFF_HASHED",
    "BUNDLE_QUEUED",
    "BUNDLE_RUNNING",
    "BUNDLE_CACHED_HIT",
    "BUNDLE_VERIFIED",
    "BUNDLE_FAILED",
    "LESSON_WRITTEN",
    "LESSON_RECALLED",
    "STATES",
    "PSTACK_VOCAB",
    "DEFAULT_LANES",
    "LESSON_LANES",
    "VOCAB_TO_STATE",
    "VOCAB_STATES",
    "state_for_vocab",
    "states_for_vocab",
    "hash_diff",
    "cache_key",
    "cache_backend",
    "VerdictCache",
    "GOVERNED_STATES",
    "LocalLessonStore",
    "BundleResult",
    "run_bundle",
]

#: Profile states, in the order a cache-miss passing run traverses them.
DIFF_HASHED = "DIFF_HASHED"
BUNDLE_QUEUED = "BUNDLE_QUEUED"
BUNDLE_RUNNING = "BUNDLE_RUNNING"
BUNDLE_CACHED_HIT = "BUNDLE_CACHED_HIT"
BUNDLE_VERIFIED = "BUNDLE_VERIFIED"
BUNDLE_FAILED = "BUNDLE_FAILED"
LESSON_WRITTEN = "LESSON_WRITTEN"
LESSON_RECALLED = "LESSON_RECALLED"

STATES: tuple[str, ...] = (
    DIFF_HASHED,
    BUNDLE_QUEUED,
    BUNDLE_RUNNING,
    BUNDLE_CACHED_HIT,
    BUNDLE_VERIFIED,
    BUNDLE_FAILED,
    LESSON_WRITTEN,
    LESSON_RECALLED,
)

#: Canonical pstack vocabulary handled by this profile.
PSTACK_VOCAB: tuple[str, ...] = ("verify", "deslop", "prove-it-works", "review")

#: Default gate lanes of a verification bundle (pstack vocab, in run order).
DEFAULT_LANES: tuple[str, ...] = ("verify", "deslop", "prove-it-works", "review")

#: Lanes whose outcome becomes a lane lesson.
LESSON_LANES: tuple[str, ...] = ("deslop", "prove-it-works")

#: Terminal profile state for each pstack vocabulary term.
VOCAB_TO_STATE: dict[str, str] = {
    "verify": BUNDLE_VERIFIED,
    "deslop": LESSON_WRITTEN,
    "prove-it-works": BUNDLE_VERIFIED,
    "review": BUNDLE_VERIFIED,
    "review passes": BUNDLE_VERIFIED,
}

#: States traversed by each vocabulary term, in order.
VOCAB_STATES: dict[str, tuple[str, ...]] = {
    "verify": (DIFF_HASHED, BUNDLE_QUEUED, BUNDLE_RUNNING, BUNDLE_VERIFIED),
    "deslop": (LESSON_WRITTEN,),
    "prove-it-works": (BUNDLE_RUNNING, BUNDLE_VERIFIED),
    "review": (BUNDLE_RUNNING, BUNDLE_VERIFIED),
    "review passes": (BUNDLE_RUNNING, BUNDLE_VERIFIED),
}


def _norm_vocab(vocab: Any) -> str:
    return " ".join(str(vocab or "").strip().lower().split())


def state_for_vocab(vocab: str) -> str:
    """Terminal profile state for a pstack vocabulary term.

    Raises ``ValueError`` for unknown vocabulary (never guesses a state).
    """
    key = _norm_vocab(vocab)
    try:
        return VOCAB_TO_STATE[key]
    except KeyError:
        raise ValueError(f"unknown pstack vocab: {vocab!r}") from None


def states_for_vocab(vocab: str) -> tuple[str, ...]:
    """Ordered profile states traversed by a pstack vocabulary term."""
    key = _norm_vocab(vocab)
    try:
        return VOCAB_STATES[key]
    except KeyError:
        raise ValueError(f"unknown pstack vocab: {vocab!r}") from None


def hash_diff(diff: Any) -> str:
    """SHA-256 hex digest of a diff (str, bytes, or Mapping via sorted JSON)."""
    if isinstance(diff, bytes):
        raw = diff
    elif isinstance(diff, Mapping):
        raw = json.dumps(diff, sort_keys=True, separators=(",", ":")).encode("utf-8")
    else:
        raw = str(diff).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cache_key(diff_hash: str, generation: int) -> str:
    """Verdict cache key: ``"<diff_hash>:<generation>"``.

    A generation bump yields a different key, so stale verdicts are never
    returned — invalidation is by construction, not by deletion.
    """
    gen = int(generation)
    if gen < 1:
        raise ValueError(f"generation must be >= 1, got {generation!r}")
    if not diff_hash:
        raise ValueError("diff_hash must be non-empty")
    return f"{diff_hash}:{gen}"


def cache_backend(env: Any = None, client: Any = None) -> tuple[str, str]:
    """``(fabric_state, backend)`` for the verdict cache.

    E11: when a fabric cache plane is configured (``DRAGONFLY_URL`` /
    ``SWARM_FABRIC_CACHE_URL`` / ``FABRIC_CACHE_URL``) and answers a
    ping, the backend is the real plane: ``("up", "fabric-cache")``.
    A configured-but-unreachable plane is ``("down", "local-fallback")``.
    With no plane configured, the ``swarm.store_capabilities`` cache
    state is consulted as before and the backend is the local fallback.
    Never raises.
    """
    try:
        from swarm import fabric_cache as fc  # lazy, defensive

        if client is not None:
            return ("up", "fabric-cache") if client.ping() else ("down", "local-fallback")
        if fc.configured_url(env) is not None:
            probe = client if client is not None else fc.connect_from_env(env)
            if probe is not None and probe.ping():
                return "up", "fabric-cache"
            return "down", "local-fallback"
    except Exception:
        pass
    state = "unknown"
    try:
        from swarm import store_capabilities as caps  # lazy, defensive

        get = getattr(caps, "get", None)
        if callable(get):
            got = get("cache")
            if isinstance(got, str) and got.strip():
                state = got.strip().lower()
    except Exception:
        state = "unknown"
    return state, "local-fallback"


class _CacheDict(Protocol):
    def get(self, key: str) -> Any: ...
    def put(self, key: str, value: Any) -> None: ...


class VerdictCache:
    """Verdict cache keyed by :func:`cache_key`.

    Storage order (E11): an explicitly injected ``storage`` wins (tests
    and embedders); otherwise a configured, reachable fabric cache
    plane (``swarm.fabric_cache``) is the storage, shared across
    sessions and processes; otherwise -- and whenever the plane fails
    mid-operation -- a local dict is the labelled degraded fallback.
    A plane failure on read returns the local value or ``None``: never
    a false hit. ``plane`` is the credential-free plane label when the
    fabric backend is in use, else ``None``.
    """

    def __init__(self, storage: _CacheDict | None = None, fabric_client: Any = None, env: Any = None) -> None:
        self._store: dict[str, Any] = {}
        self._external = storage
        self._env = env
        self._fabric = fabric_client
        self.plane: str | None = None
        if self._fabric is None and storage is None:
            try:
                from swarm import fabric_cache as fc

                self._fabric = fc.connect_from_env(env)
            except Exception:
                self._fabric = None
        if self._fabric is not None:
            self.plane = getattr(self._fabric, "plane_label", None)
        self.fabric_state = "unknown"
        self.backend = "local-fallback"
        self.hits = 0
        self.misses = 0
        self._consult()

    def _consult(self) -> None:
        if self._fabric is not None:
            self.fabric_state, self.backend = cache_backend(self._env, client=self._fabric)
            if self.backend == "fabric-cache":
                self.plane = getattr(self._fabric, "plane_label", None)
                return
            self._fabric = None
            self.plane = None
            return
        self.fabric_state, self.backend = cache_backend(self._env)

    @staticmethod
    def _fabric_key(key: str) -> str:
        return f"verdict:{key}"

    def _get_raw(self, key: str) -> Any:
        if self._external is not None:
            return self._external.get(key)
        if self._fabric is not None:
            try:
                return self._fabric.get_json(self._fabric_key(key))
            except Exception:
                self._fabric = None
                self.plane = None
                self.backend = "local-fallback"
                self.fabric_state = "down"
        return self._store.get(key)

    def _put_raw(self, key: str, value: Any) -> None:
        if self._external is not None:
            self._external.put(key, value)
            return
        if self._fabric is not None:
            try:
                self._fabric.set_json(self._fabric_key(key), value)
                return
            except Exception:
                self._fabric = None
                self.plane = None
                self.backend = "local-fallback"
                self.fabric_state = "down"
        self._store[key] = value

    def get(self, key: str) -> Any:
        """Cached verdict for ``key`` or ``None`` (counts hit/miss)."""
        self._consult()
        value = self._get_raw(key)
        if value is None:
            self.misses += 1
        else:
            self.hits += 1
        return value

    def put(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key`` (consulting the backend first)."""
        self._consult()
        self._put_raw(key, value)


#: Governed offer states that mean the lesson lives behind the governed
#: door (admitted, already present, or filed as a supersession proposal):
#: the profile-local store must NOT also keep it as its own record.
GOVERNED_STATES: tuple[str, ...] = ("ADMITTED", "CITED", "SUPERSESSION_CANDIDATE")


class LocalLessonStore:
    """Lane-lesson store: governed write-back first, local fallback second.

    ``write_outcome`` builds a structured candidate with
    ``swarm.lane_lessons.build_candidate`` (kind/scope/subject/capped
    text) and offers it through the governed door
    (``swarm.lane_lessons.offer``, injectable for tests). When the door
    admits the lesson (state in :data:`GOVERNED_STATES`) the returned
    lesson is labelled ``storage == "governed"`` with the governed
    ``entry_id`` and the ``origin == "lane-writeback"`` provenance
    marker, and only a citation is kept here (``governed``), never a
    local copy. When the door does not admit it — unavailable,
    quarantined, proposal, conflict, or the offer itself failing — the
    lesson is kept in the profile-local store as the degraded fallback,
    labelled ``storage == "local-fallback"`` with the governed state and
    reason recorded. ``recall`` returns the local fallback lessons only:
    governed lessons are recalled through governed memory search.
    """

    def __init__(self, offer_fn: Callable[..., Any] | None = None) -> None:
        self._lessons: list[dict[str, Any]] = []
        self.governed: list[dict[str, Any]] = []
        self._offer_fn = offer_fn

    def _offer(self, candidate: Any) -> Any:
        """Offer ``candidate`` through the governed door. Never raises."""
        try:
            if self._offer_fn is not None:
                return self._offer_fn(candidate)
            from swarm import lane_lessons as ll  # lazy, defensive

            return ll.offer(candidate)
        except Exception as exc:  # the door itself failed: degrade, labelled
            from types import SimpleNamespace

            return SimpleNamespace(
                state="UNAVAILABLE",
                entry_id=None,
                reason=f"offer raised: {exc}",
                idempotency_key="",
            )

    def write_outcome(self, outcome: Mapping[str, Any]) -> dict[str, Any] | None:
        """Build + write back a lesson from ``outcome``; ``None`` if no lesson."""
        try:
            from swarm import lane_lessons as ll  # lazy, defensive

            candidate = ll.build_candidate(outcome)
        except Exception:
            candidate = None
        if candidate is None:
            # No structured candidate (e.g. lane_lessons unavailable):
            # fall back to a minimal local record rather than dropping
            # the outcome silently.
            subject = str(outcome.get("pattern") or outcome.get("failure_mode") or "").strip()
            if not subject:
                return None
            lesson = {
                "kind": "pattern",
                "scope": "global",
                "subject": " ".join(subject.split()).lower(),
                "text": subject,
                "correlation_id": str(outcome.get("correlation_id") or ""),
                "task_id": str(outcome.get("task_id") or ""),
                "origin": "lane-writeback",
                "storage": "local-fallback",
                "governed_state": "not-attempted",
                "governed_reason": "no structured candidate to offer",
            }
            self._lessons.append(lesson)
            return lesson
        lesson = {
            "kind": candidate.kind,
            "scope": candidate.scope,
            "subject": candidate.subject,
            "text": candidate.text,
            "correlation_id": candidate.correlation_id,
            "task_id": candidate.task_id,
            "origin": "lane-writeback",
        }
        result = self._offer(candidate)
        state = str(getattr(result, "state", "UNAVAILABLE") or "UNAVAILABLE")
        lesson["governed_state"] = state
        lesson["governed_reason"] = str(getattr(result, "reason", "") or "")
        entry_id = getattr(result, "entry_id", None)
        if isinstance(entry_id, str) and entry_id:
            lesson["entry_id"] = entry_id
        idem = getattr(result, "idempotency_key", "")
        if isinstance(idem, str) and idem:
            lesson["idempotency_key"] = idem
        if state in GOVERNED_STATES:
            lesson["storage"] = "governed"
            self.governed.append(lesson)
        else:
            lesson["storage"] = "local-fallback"
            self._lessons.append(lesson)
        return lesson

    def recall(self) -> tuple[dict[str, Any], ...]:
        """Local-fallback lessons, as the recall pack for the next bundle.

        Governed lessons are deliberately absent here: they are recalled
        through governed memory search (``swarm.memory.memory_query``),
        which is what makes them visible across sessions.
        """
        return tuple(self._lessons)

    def __len__(self) -> int:
        return len(self._lessons)


@dataclass(frozen=True)
class BundleResult:
    """Outcome of one :func:`run_bundle` call."""

    diff_hash: str
    generation: int
    key: str
    states: tuple[str, ...]
    status: str  # "verified" | "failed" | "cached"
    verdict: str
    cache_hit: bool
    duration_s: float
    lanes_run: tuple[str, ...]
    lane_verdicts: dict[str, str] = field(default_factory=dict)
    lesson: dict[str, Any] | None = None
    lesson_storage: str = ""  # "governed" | "local-fallback" | "" (no lesson)
    recall_pack: tuple[dict[str, Any], ...] = ()
    backend: str = "local-fallback"
    fabric_state: str = "unknown"


def _default_runner(lane: str, diff_hash: str) -> bool:
    return True


def _coerce_verdict(raw: Any) -> tuple[bool, str]:
    """Runner return → ``(passed, verdict_text)``. Never raises."""
    if isinstance(raw, bool):
        return raw, ("pass" if raw else "fail")
    if isinstance(raw, Mapping):
        verdict = str(raw.get("verdict") or raw.get("status") or "")
        passed = bool(raw.get("ok", raw.get("passed", verdict.lower() in ("pass", "passed", "verified", "ok"))))
        return passed, (verdict or ("pass" if passed else "fail"))
    text = str(raw or "").strip()
    return text.lower() in ("pass", "passed", "verified", "ok", "true"), (text or "pass")


def run_bundle(
    diff: Any,
    *,
    generation: int = 1,
    lanes: Any = None,
    runner: Callable[[str, str], Any] | None = None,
    cache: VerdictCache | None = None,
    lessons: LocalLessonStore | None = None,
    correlation_id: str = "",
    task_id: str = "",
    repo: str = "",
    graph_id: str = "",
) -> BundleResult:
    """Run one verification bundle (gate lanes) for ``diff``.

    Cache lookup by ``cache_key(hash_diff(diff), generation)`` happens
    before any lane runs; a hit returns the cached verdict without
    invoking ``runner``. On a miss the lanes run in order through
    ``runner(lane, diff_hash)``; all passing → ``BUNDLE_VERIFIED`` and
    the verdict is cached; any failing → ``BUNDLE_FAILED`` (not cached).
    Deslop/prove-it outcomes write a lane lesson. Prior lessons are
    recalled into ``recall_pack`` at the start of every run.
    """
    started = time.monotonic()
    digest = hash_diff(diff)
    key = cache_key(digest, generation)
    cache = cache if cache is not None else VerdictCache()
    lessons = lessons if lessons is not None else LocalLessonStore()
    lane_names = tuple(lanes) if lanes is not None else DEFAULT_LANES
    run = runner if runner is not None else _default_runner

    states: list[str] = [DIFF_HASHED]
    recall_pack = lessons.recall()
    if recall_pack:
        states.append(LESSON_RECALLED)

    cached = cache.get(key)
    if cached is not None:
        states.append(BUNDLE_CACHED_HIT)
        return BundleResult(
            diff_hash=digest,
            generation=int(generation),
            key=key,
            states=tuple(states),
            status="cached",
            verdict=str(cached),
            cache_hit=True,
            duration_s=time.monotonic() - started,
            lanes_run=(),
            lane_verdicts={},
            lesson=None,
            recall_pack=recall_pack,
            backend=cache.backend,
            fabric_state=cache.fabric_state,
        )

    states.append(BUNDLE_QUEUED)
    states.append(BUNDLE_RUNNING)
    lane_verdicts: dict[str, str] = {}

    def run_lane(lane: str) -> bool:
        passed, verdict = _coerce_verdict(run(lane, digest))
        lane_verdicts[lane] = verdict
        return passed

    # A list, not a generator: every lane runs even after one has failed.
    all_passed = all([run_lane(lane) for lane in lane_names])
    verdict = "verified" if all_passed else "failed"
    states.append(BUNDLE_VERIFIED if all_passed else BUNDLE_FAILED)

    lesson: dict[str, Any] | None = None
    if any(lane in lane_names for lane in LESSON_LANES):
        lesson = lessons.write_outcome(
            {
                "pattern": (
                    f"pstack bundle {verdict} for diff {digest[:12]} "
                    f"via lanes {','.join(lane_names)}"
                ),
                "verdict": verdict,
                "correlation_id": correlation_id,
                "task_id": task_id,
                "agent": "pstack-profile",
                **({"repo": repo} if repo else {}),
                **({"graph_id": graph_id} if graph_id else {}),
            }
        )
        if lesson is not None:
            states.append(LESSON_WRITTEN)

    if all_passed:
        cache.put(key, verdict)

    return BundleResult(
        diff_hash=digest,
        generation=int(generation),
        key=key,
        states=tuple(states),
        status=verdict,
        verdict=verdict,
        cache_hit=False,
        duration_s=time.monotonic() - started,
        lanes_run=lane_names,
        lane_verdicts=lane_verdicts,
        lesson=lesson,
        lesson_storage=str(lesson.get("storage") or "") if lesson else "",
        recall_pack=recall_pack,
        backend=cache.backend,
        fabric_state=cache.fabric_state,
    )
