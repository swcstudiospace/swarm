"""Phase 4 plumbing (SPE-47420): cache discipline — never the sole holder of state.

The laws under test: writes go through to the authoritative store first
(a failed store write leaves the cache untouched); reads repair the
cache from the store; total cache loss loses nothing — every value is
re-derived from the store; a miss is never cached, so a later store
write is visible at once.
"""

from __future__ import annotations

import pytest

from swarm.disciplined_cache import DictStore, DisciplinedCache


class FailingStore(DictStore):
    """A store whose writes fail while `fail` is set (reads keep working)."""

    def __init__(self, initial=None):
        super().__init__(initial)
        self.fail = False

    def store(self, key, value):
        if self.fail:
            raise OSError("authoritative store unavailable")
        super().store(key, value)


def test_put_writes_through_and_get_serves_the_copy():
    store = DictStore()
    cache = DisciplinedCache(store)
    cache.put("verdict:1", {"verdict": "pass"})
    assert store.load("verdict:1") == {"verdict": "pass"}  # the truth is in the store
    assert cache.cached("verdict:1")
    assert cache.get("verdict:1") == {"verdict": "pass"}
    assert cache.stats() == {"hits": 1, "repairs": 0, "misses": 0, "puts": 1}


def test_cache_loss_recovers_everything_from_the_store():
    store = DictStore()
    cache = DisciplinedCache(store)
    cache.put("a", 1)
    cache.put("b", {"frontier": ["n1", "n2"]})
    cache.drop_cache()  # total cache loss: flush / restart / eviction
    assert not cache.cached("a") and not cache.cached("b")
    assert cache.get("a") == 1  # re-derived from the authoritative store
    assert cache.get("b") == {"frontier": ["n1", "n2"]}
    assert cache.stats()["repairs"] == 2  # both reads repaired the cache from the truth
    assert cache.cached("a") and cache.cached("b")


def test_failed_store_write_never_reaches_the_cache():
    store = FailingStore({"k": "old"})
    cache = DisciplinedCache(store)
    assert cache.get("k") == "old"  # cache now holds a copy of the old truth
    store.fail = True
    with pytest.raises(OSError):
        cache.put("k", "new")
    assert store.load("k") == "old"  # the store still holds the old truth
    cache.drop_cache()
    assert cache.get("k") == "old"  # and reads keep serving it: "new" exists nowhere


def test_read_repairs_after_invalidation():
    store = DictStore({"k": "v"})
    cache = DisciplinedCache(store)
    assert cache.get("k") == "v"
    cache.invalidate("k")
    assert not cache.cached("k")
    assert store.load("k") == "v"  # invalidation never touches the truth
    assert cache.get("k") == "v"
    assert cache.stats()["repairs"] == 2


def test_a_miss_is_not_cached():
    store = DictStore()
    cache = DisciplinedCache(store)
    assert cache.get("later") is None
    assert cache.stats()["misses"] == 1
    store.store("later", "now")  # the truth arrives by another road
    assert cache.get("later") == "now"  # no cached negative masks it


def test_put_overwrites_a_stale_cached_copy():
    store = DictStore({"k": "v1"})
    cache = DisciplinedCache(store)
    assert cache.get("k") == "v1"
    cache.put("k", "v2")
    assert cache.get("k") == "v2"
    cache.drop_cache()
    assert cache.get("k") == "v2"  # the store agrees: the copy was never ahead of the truth
