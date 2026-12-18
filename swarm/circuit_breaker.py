"""Keyed circuit breaker (native-first): closed / open / half-open state machine.

Mirrors ``gsd-failure::circuit::BreakerRegistry`` (and ``swarm._native.CircuitBreakerRegistry``). When the
native extension exposes ``CircuitBreakerRegistry`` and no custom clock is injected, this class delegates to
it; otherwise a pure-Python implementation with the identical semantics runs, using an injectable ``clock``
(monotonic seconds) so tests are deterministic.

Semantics: keys start closed lazily on first ``allow``/``record_*``; ``failure_threshold`` consecutive
failures open the circuit; while open every ``allow`` is refused (counting ``rejections_total``) until
``cooldown_s`` elapses; then exactly one half-open trial call is admitted. A successful trial closes the
circuit; a failed trial (or a failure while open) reopens it and restarts the cooldown. ``reset`` returns a
key to closed with zeroed counters. Read-only calls never advance the state machine, and an unknown key reads
as a closed zeroed snapshot without creating an entry.
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

__all__ = ["CircuitBreaker", "DEFAULT_COOLDOWN_MS", "DEFAULT_FAILURE_THRESHOLD"]

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_COOLDOWN_MS = 30_000

_SNAPSHOT_KEYS = (
    "key",
    "state",
    "consecutive_failures",
    "failures_total",
    "successes_total",
    "rejections_total",
    "remaining_cooldown_ms",
)


def _load_native() -> type[Any] | None:
    """Return ``swarm._native.CircuitBreakerRegistry`` when the extension is importable, else None."""
    try:
        from swarm import _native
    except ImportError:
        return None
    return getattr(_native, "CircuitBreakerRegistry", None)


def _parse_int(raw: str, name: str) -> int:
    try:
        return int(raw, 10)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


class _Entry:
    __slots__ = (
        "state",
        "consecutive_failures",
        "opened_at",
        "trial_outstanding",
        "failures_total",
        "successes_total",
        "rejections_total",
    )

    def __init__(self) -> None:
        self.state = "closed"
        self.consecutive_failures = 0
        self.opened_at: float | None = None
        self.trial_outstanding = False
        self.failures_total = 0
        self.successes_total = 0
        self.rejections_total = 0


def _closed_snapshot(key: str) -> dict[str, Any]:
    return {
        "key": key,
        "state": "closed",
        "consecutive_failures": 0,
        "failures_total": 0,
        "successes_total": 0,
        "rejections_total": 0,
        "remaining_cooldown_ms": 0,
    }


def _snapshot_entry(key: str, entry: _Entry, cooldown_s: float, now: float) -> dict[str, Any]:
    remaining = 0.0
    if entry.state == "open" and entry.opened_at is not None:
        remaining = max(0.0, cooldown_s - (now - entry.opened_at))
    return {
        "key": key,
        "state": entry.state,
        "consecutive_failures": entry.consecutive_failures,
        "failures_total": entry.failures_total,
        "successes_total": entry.successes_total,
        "rejections_total": entry.rejections_total,
        "remaining_cooldown_ms": int(remaining * 1000),
    }


class CircuitBreaker:
    """Thread-safe, keyed circuit breaker with a native backend when available."""

    def __init__(
        self,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_s: float = 30.0,
        *,
        clock: Callable[[], float] | None = None,
        use_native: bool | None = None,
    ) -> None:
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, int) or failure_threshold < 1:
            raise ValueError(f"failure_threshold must be an int >= 1, got {failure_threshold!r}")
        if (
            isinstance(cooldown_s, bool)
            or not isinstance(cooldown_s, (int, float))
            or not math.isfinite(cooldown_s)
            or cooldown_s < 0
        ):
            raise ValueError(f"cooldown_s must be a finite number >= 0, got {cooldown_s!r}")
        self._failure_threshold = failure_threshold
        self._cooldown_s = float(cooldown_s)
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        native_cls = _load_native() if use_native is not False else None
        if use_native is True and native_cls is None:
            raise RuntimeError("CircuitBreakerRegistry is not available in swarm._native")
        if use_native is False or clock is not None or native_cls is None:
            self._native = None
            self._lock: threading.Lock | None = threading.Lock()
            self._entries: dict[str, _Entry] = {}
            self._backend = "python"
        else:
            self._native = native_cls(failure_threshold, int(round(self._cooldown_s * 1000)))
            self._lock = None
            self._entries = {}
            self._backend = "native"

    @property
    def backend(self) -> Literal["native", "python"]:
        """``"native"`` when delegating to ``swarm._native``, else ``"python"``."""
        return self._backend  # type: ignore[return-value]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CircuitBreaker:
        """Builds a breaker from ``SWARM_CIRCUIT_FAILURE_THRESHOLD`` / ``SWARM_CIRCUIT_COOLDOWN_MS``."""
        source = env if env is not None else os.environ
        raw_threshold = (source.get("SWARM_CIRCUIT_FAILURE_THRESHOLD") or "").strip()
        raw_cooldown = (source.get("SWARM_CIRCUIT_COOLDOWN_MS") or "").strip()
        threshold = (
            DEFAULT_FAILURE_THRESHOLD
            if raw_threshold == ""
            else _parse_int(raw_threshold, "SWARM_CIRCUIT_FAILURE_THRESHOLD")
        )
        cooldown_ms = (
            DEFAULT_COOLDOWN_MS if raw_cooldown == "" else _parse_int(raw_cooldown, "SWARM_CIRCUIT_COOLDOWN_MS")
        )
        if threshold < 1:
            raise ValueError("SWARM_CIRCUIT_FAILURE_THRESHOLD must be >= 1")
        if cooldown_ms < 0:
            raise ValueError("SWARM_CIRCUIT_COOLDOWN_MS must be >= 0")
        return cls(failure_threshold=threshold, cooldown_s=cooldown_ms / 1000.0)

    def _ensure(self, key: str) -> _Entry:
        entry = self._entries.get(key)
        if entry is None:
            entry = _Entry()
            self._entries[key] = entry
        return entry

    def allow(self, key: str) -> bool:
        """Admits one call for ``key``; ``False`` when the circuit refuses it."""
        if self._native is not None:
            return bool(self._native.allow(key))
        assert self._lock is not None
        with self._lock:
            entry = self._ensure(key)
            if entry.state == "closed":
                return True
            if entry.state == "open":
                now = self._clock()
                if entry.opened_at is not None and now - entry.opened_at >= self._cooldown_s:
                    entry.state = "half_open"
                    entry.trial_outstanding = True
                    return True
            elif entry.state == "half_open" and not entry.trial_outstanding:
                entry.trial_outstanding = True
                return True
            entry.rejections_total += 1
            return False

    def record_success(self, key: str) -> None:
        """Records a successful call for ``key``, closing the circuit."""
        if self._native is not None:
            self._native.record_success(key)
            return
        assert self._lock is not None
        with self._lock:
            entry = self._ensure(key)
            entry.state = "closed"
            entry.consecutive_failures = 0
            entry.opened_at = None
            entry.trial_outstanding = False
            entry.successes_total += 1

    def record_failure(self, key: str) -> None:
        """Records a failed call for ``key``; opens the circuit at the threshold."""
        if self._native is not None:
            self._native.record_failure(key)
            return
        assert self._lock is not None
        with self._lock:
            entry = self._ensure(key)
            now = self._clock()
            entry.failures_total += 1
            if entry.state == "closed":
                entry.consecutive_failures += 1
                if entry.consecutive_failures >= self._failure_threshold:
                    entry.state = "open"
                    entry.opened_at = now
                    entry.consecutive_failures = 0
            else:
                entry.state = "open"
                entry.opened_at = now
                entry.trial_outstanding = False

    def release_trial(self, key: str) -> None:
        """Releases an admitted half-open trial without counting success or failure.

        Used when the circuit admitted the call but a downstream guard (the second breaker or a
        bulkhead) rejected it, or when the outcome is explicitly neutral: the next eligible caller
        must be able to take the trial instead of the circuit wedging in half-open.
        """
        if self._native is not None:
            release = getattr(self._native, "release_trial", None)
            if release is None:
                raise RuntimeError(
                    "CircuitBreakerRegistry.release_trial is not available in swarm._native "
                    "(stale build: reinstall with `pip install .`)"
                )
            release(key)
            return
        assert self._lock is not None
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.state == "half_open":
                entry.trial_outstanding = False

    def state(self, key: str) -> str:
        """``"closed"``, ``"open"`` or ``"half_open"`` (read-only)."""
        if self._native is not None:
            return str(self._native.state(key))
        assert self._lock is not None
        with self._lock:
            entry = self._entries.get(key)
            return entry.state if entry is not None else "closed"

    def retry_after_s(self, key: str) -> float:
        """Remaining cooldown in seconds (``0.0`` unless the circuit is open)."""
        if self._native is not None:
            return float(self._native.retry_after_ms(key)) / 1000.0
        assert self._lock is not None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.state != "open" or entry.opened_at is None:
                return 0.0
            return max(0.0, self._cooldown_s - (self._clock() - entry.opened_at))

    def reset(self, key: str) -> None:
        """Resets ``key`` to closed with zeroed counters."""
        if self._native is not None:
            self._native.reset(key)
            return
        assert self._lock is not None
        with self._lock:
            self._entries[key] = _Entry()

    def snapshot(self, key: str) -> dict[str, Any]:
        """Snapshot dict for ``key``; an unknown key reads as a closed zeroed snapshot."""
        if self._native is not None:
            return dict(self._native.snapshot(key))
        assert self._lock is not None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return _closed_snapshot(key)
            return _snapshot_entry(key, entry, self._cooldown_s, self._clock())

    def snapshots(self) -> list[dict[str, Any]]:
        """Snapshot dicts for every tracked key, sorted by key, read under one lock hold."""
        if self._native is not None:
            return [dict(item) for item in self._native.snapshots()]
        assert self._lock is not None
        with self._lock:
            now = self._clock()
            return [
                _snapshot_entry(key, entry, self._cooldown_s, now)
                for key, entry in sorted(self._entries.items())
            ]
