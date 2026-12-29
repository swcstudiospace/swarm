"""Per-dependency bulkheads: bounded concurrency with typed saturation errors.

A :class:`Bulkhead` limits how many calls for one dependency may be in flight at once. When every
slot is busy an immediate acquire (or one that times out) raises :class:`BulkheadSaturated`
(``E-CAPACITY`` carrying the dependency name and limit) instead of blocking forever. Permits
release on context exit, including when the body raises.
"""

from __future__ import annotations

import math
import threading
import time
from types import TracebackType
from typing import Literal

from .errors import ErrorCode, SwarmError

__all__ = ["Bulkhead", "BulkheadRegistry", "BulkheadSaturated", "DEFAULT_BULKHEAD_LIMIT"]

DEFAULT_BULKHEAD_LIMIT = 8


class BulkheadSaturated(SwarmError):
    """Raised when every bulkhead slot for a dependency is in use."""

    def __init__(self, dependency: str, limit: int) -> None:
        super().__init__(
            ErrorCode.E_CAPACITY,
            f"bulkhead saturated for {dependency} (limit {limit})",
            dependency=dependency,
            limit=limit,
        )
        self.dependency = dependency
        self.limit = limit


class _Permit:
    """Context manager holding one bulkhead slot; releases on exit."""

    def __init__(self, bulkhead: Bulkhead) -> None:
        self._bulkhead = bulkhead
        self._released = False

    def __enter__(self) -> _Permit:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        if not self._released:
            self._released = True
            self._bulkhead._release()
        return False


class Bulkhead:
    """A concurrency limiter for one dependency."""

    def __init__(self, name: str, limit: int) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("bulkhead name must be a non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"bulkhead limit must be an int >= 1, got {limit!r}")
        self._name = name
        self._limit = limit
        self._cond = threading.Condition()
        self._in_flight = 0
        self._rejected = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        with self._cond:
            return self._in_flight

    @property
    def rejected(self) -> int:
        with self._cond:
            return self._rejected

    def acquire(self, timeout_s: float = 0.0) -> _Permit:
        """Take a slot now, or wait up to `timeout_s` (0 = no wait) before raising."""
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError(f"timeout_s must be a finite number >= 0, got {timeout_s!r}")
        deadline = time.monotonic() + float(timeout_s)
        with self._cond:
            if self._in_flight >= self._limit:
                if timeout_s <= 0:
                    self._rejected += 1
                    raise BulkheadSaturated(self._name, self._limit)
                remaining = deadline - time.monotonic()
                # wait_for re-checks the predicate after every wakeup, so one `if` replaces a wait loop.
                if remaining <= 0 or not self._cond.wait_for(lambda: self._in_flight < self._limit, remaining):
                    self._rejected += 1
                    self._cond.notify()
                    raise BulkheadSaturated(self._name, self._limit)
            self._in_flight += 1
        return _Permit(self)

    def _release(self) -> None:
        with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify()

    def status(self) -> dict[str, int]:
        """Counters snapshot: in_flight, limit, rejected."""
        with self._cond:
            return {"in_flight": self._in_flight, "limit": self._limit, "rejected": self._rejected}


class BulkheadRegistry:
    """Per-dependency bulkheads keyed by dependency name."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bulkheads: dict[str, Bulkhead] = {}

    def configure(self, name: str, limit: int) -> Bulkhead:
        """Create or replace the bulkhead for `name` with `limit` slots."""
        bulkhead = Bulkhead(name, limit)
        with self._lock:
            self._bulkheads[name] = bulkhead
        return bulkhead

    def bulkhead(self, name: str, limit: int | None = None) -> Bulkhead:
        """Return the bulkhead for `name`; create it when `limit` is given, else raise ValueError."""
        with self._lock:
            existing = self._bulkheads.get(name)
            if existing is not None:
                return existing
            if limit is not None:
                created = Bulkhead(name, limit)
                self._bulkheads[name] = created
                return created
        raise ValueError(f"unknown dependency {name!r}: configure it first")

    def acquire(self, name: str, timeout_s: float = 0.0) -> _Permit:
        """Acquire one slot for the configured dependency `name`."""
        return self.bulkhead(name).acquire(timeout_s)

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Sorted snapshot of every configured dependency's counters."""
        with self._lock:
            entries = sorted(self._bulkheads.items())
        return {name: bulkhead.status() for name, bulkhead in entries}
