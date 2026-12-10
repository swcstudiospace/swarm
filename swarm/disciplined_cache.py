"""Cache discipline: the cache is never the sole holder of state (Phase 4 plumbing, SPE-47420).

Phase 4 of the Swarm 20-enhancement programme builds the shared patterns
once. This is the cache pattern that E11's real fabric cache plane (the
verdict cache and the frontier cache on DragonflyDB/Redis) will
instantiate: a cache in front of an authoritative store, under three
rules that together make "the cache lost it" a non-event:

* **Write-through.** :meth:`DisciplinedCache.put` writes the
  authoritative store *first* and only then the cache. If the store
  write fails, the exception propagates and the cache is untouched: a
  value never exists in the cache that the store does not hold.
* **Read-repair.** :meth:`DisciplinedCache.get` serves the cache when
  it can and otherwise loads from the authoritative store and repairs
  the cache entry from it. The store's answer is the value; the cache
  is a copy.
* **Loss is recoverable by construction.** The cache mapping can be
  dropped wholesale (:meth:`DisciplinedCache.drop_cache` — a flush, a
  restart, an evicted Redis) and every value is re-derived from the
  store on the next read. Nothing needs the cache to survive.

What this pattern deliberately does not do: cache a miss (an absent key
stays absent — a later store write must be visible on the next read,
not masked by a cached negative), and decide eviction or TTL policy
(that is the plane's own concern; this pattern is the discipline, not
the deployment).

The store is a two-method protocol (``load`` / ``store``), so the same
discipline fronts the Task Store, a file, or — in E11 — the fabric
cache plane's authoritative records. :class:`DictStore` is the
reference store for tests and embedders. Cache-role law (fabric store
law, ADR 0004): the cache class holds copies, never records.
"""

from __future__ import annotations

from typing import Any, MutableMapping, Protocol

__all__ = ["AuthoritativeStore", "DictStore", "DisciplinedCache"]


class AuthoritativeStore(Protocol):
    """The holder of truth behind a :class:`DisciplinedCache`.

    ``load`` returns the stored value, or ``None`` when the key is
    absent. ``store`` persists the value, raising on failure — a failed
    store must never look like a successful one.
    """

    def load(self, key: str) -> Any | None: ...

    def store(self, key: str, value: Any) -> None: ...


class DictStore:
    """An in-memory authoritative store (reference implementation for tests and embedders)."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = dict(initial or {})

    def load(self, key: str) -> Any | None:
        return self._data.get(key)

    def store(self, key: str, value: Any) -> None:
        self._data[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self._data


class DisciplinedCache:
    """A write-through, read-repair cache over an authoritative store.

    ``cache`` is any mutable mapping (a plain dict by default); E11
    supplies the fabric plane's client mapping without changing the
    discipline. Counters in :meth:`stats` make the discipline observable
    per run: hits, repairs (store loads that refilled the cache),
    misses (store had nothing), and puts.
    """

    def __init__(self, store: AuthoritativeStore, cache: MutableMapping[str, Any] | None = None) -> None:
        self._store = store
        self._cache: MutableMapping[str, Any] = cache if cache is not None else {}
        self._hits = 0
        self._repairs = 0
        self._misses = 0
        self._puts = 0

    def get(self, key: str) -> Any | None:
        """The value for ``key``: from the cache when held, else repaired from the store.

        Returns ``None`` when the store does not hold the key either —
        and caches nothing in that case, so a later :meth:`put` (or a
        direct store write) is visible on the very next read.
        """
        if key in self._cache:
            self._hits += 1
            return self._cache[key]
        value = self._store.load(key)
        if value is None:
            self._misses += 1
            return None
        self._cache[key] = value  # read-repair: the copy is rebuilt from the truth
        self._repairs += 1
        return value

    def put(self, key: str, value: Any) -> None:
        """Write ``value`` through: the store first, the cache only on success.

        A store failure propagates and leaves the cache exactly as it
        was — the previous truth (held by the store, copied in the
        cache) is what later reads keep serving.
        """
        self._store.store(key, value)
        self._cache[key] = value
        self._puts += 1

    def invalidate(self, key: str) -> None:
        """Drop the cached copy only. The store — the truth — is untouched."""
        self._cache.pop(key, None)

    def drop_cache(self) -> None:
        """Drop every cached copy (a flush, a restart, an eviction).

        State survives in the store by construction; the next reads
        repair the cache from it. This is the cache-loss drill, and it
        is safe to run at any time precisely because the cache is never
        the sole holder.
        """
        self._cache.clear()

    def cached(self, key: str) -> bool:
        """Whether a copy of ``key`` currently sits in the cache (inspection/tests)."""
        return key in self._cache

    def stats(self) -> dict[str, int]:
        return {"hits": self._hits, "repairs": self._repairs, "misses": self._misses, "puts": self._puts}
