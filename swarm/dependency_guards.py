"""Per-project-per-dependency breakers, bulkheads and global backstops (Wave 11 wiring).

The seven wired dependencies are Omp, Linear, Notion, Muse, the Python bridge, the NIF edge and
the HTTP edge. Each `(project, dependency)` pair owns an independent circuit breaker and a
dedicated bulkhead; each dependency also has a global backstop breaker and bulkhead so one noisy
project cannot starve unrelated pools and one project's sustained failures stay confined to its
own scope until the backstop trips.
"""
from __future__ import annotations

import math
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Callable, Literal

from .bulkhead import Bulkhead
from .circuit_breaker import CircuitBreaker
from .errors import ErrorCode, SwarmError

DEFAULT_MAX_PROJECTS = 64

__all__ = [
    "DEFAULT_DEPENDENCIES",
    "DEFAULT_MAX_PROJECTS",
    "CircuitOpen",
    "DependencyGuard",
    "DependencyGuards",
    "DependencySnapshot",
]

DEFAULT_DEPENDENCIES: tuple[str, ...] = (
    "omp",
    "linear",
    "notion",
    "muse",
    "python_bridge",
    "nif_edge",
    "http_edge",
)
_RETRYABLE = frozenset({ErrorCode.E_TIMEOUT, ErrorCode.E_DEP, ErrorCode.E_CAPACITY})


class CircuitOpen(SwarmError):
    """Typed REJECTED_BY_CIRCUIT outcome carrying dependency, project and retry-after."""

    def __init__(self, dependency: str, project: str, retry_after_s: float, *, scope: str) -> None:
        message = (
            f"REJECTED_BY_CIRCUIT: {dependency} circuit open for {scope} scope "
            f"({project!r}); retry after {retry_after_s:.2f}s"
        )
        super().__init__(
            ErrorCode.E_CAPACITY,
            message,
            dependency=dependency,
            project=project,
            retry_after_s=retry_after_s,
            scope=scope,
        )
        self.dependency = dependency
        self.project = project
        self.retry_after_s = retry_after_s
        self.scope = scope


@dataclass(frozen=True)
class DependencySnapshot:
    """Point-in-time state of one `(project, dependency)` guard."""

    project: str
    dependency: str
    state: str
    retry_after_s: float
    failures_total: int
    successes_total: int
    in_flight: int
    limit: int
    rejected: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "dependency": self.dependency,
            "state": self.state,
            "retry_after_s": self.retry_after_s,
            "failures_total": self.failures_total,
            "successes_total": self.successes_total,
            "in_flight": self.in_flight,
            "limit": self.limit,
            "rejected": self.rejected,
        }


class DependencyGuard(AbstractContextManager["DependencyGuard"]):
    """Context manager for one dependency call; records outcomes on both breakers."""

    def __init__(self, owner: DependencyGuards, project: str, dependency: str) -> None:
        self._owner = owner
        self.project = project
        self.dependency = dependency
        self._prj_permit: Any = None
        self._global_permit: Any = None
        self._timeout_s: float = 0.0

    def __enter__(self) -> DependencyGuard:
        self._owner._acquire(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        self._owner._release(self, exc)
        return False


class DependencyGuards:
    """Wires breakers, bulkheads and a global backstop for every wired dependency."""

    def __init__(
        self,
        *,
        dependencies: tuple[str, ...] = DEFAULT_DEPENDENCIES,
        project_failure_threshold: int = 2,
        project_cooldown_s: float = 30.0,
        backstop_failure_threshold: int = 4,
        backstop_cooldown_s: float = 30.0,
        bulkhead_limit: int = 4,
        global_bulkhead_limit: int = 8,
        clock: Callable[[], float] | None = None,
        max_projects: int = 64,
    ) -> None:
        if not dependencies:
            raise SwarmError(ErrorCode.E_INPUT, "at least one dependency must be wired")
        if isinstance(max_projects, bool) or not isinstance(max_projects, int) or max_projects < 1:
            raise SwarmError(ErrorCode.E_INPUT, "max_projects must be an integer >= 1", field="max_projects")
        self._dependencies = tuple(sorted(set(dependencies)))
        self._max_projects = max_projects
        self._project_failure_threshold = project_failure_threshold
        self._project_cooldown_s = project_cooldown_s
        self._backstop_failure_threshold = backstop_failure_threshold
        self._backstop_cooldown_s = backstop_cooldown_s
        self._bulkhead_limit = bulkhead_limit
        self._global_bulkhead_limit = global_bulkhead_limit
        self._clock = clock
        self._lock = threading.Lock()
        self._breakers: dict[tuple[str, str], CircuitBreaker] = {}
        self._backstops: dict[str, CircuitBreaker] = {
            name: self._make_breaker(backstop_failure_threshold, backstop_cooldown_s)
            for name in self._dependencies
        }
        self._bulkheads: dict[tuple[str, str], Bulkhead] = {}
        self._global_bulkheads: dict[str, Bulkhead] = {
            name: Bulkhead(f"global:{name}", global_bulkhead_limit) for name in self._dependencies
        }

    def _make_breaker(self, threshold: int, cooldown_s: float) -> CircuitBreaker:
        kwargs: dict[str, Any] = {
            "failure_threshold": threshold,
            "cooldown_s": cooldown_s,
            "use_native": False,
        }
        if self._clock is not None:
            kwargs["clock"] = self._clock
        return CircuitBreaker(**kwargs)

    def _check_dependency(self, dependency: str) -> None:
        if dependency not in self._dependencies:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"unknown dependency {dependency!r}; wired: {', '.join(self._dependencies)}",
                dependency=dependency,
            )

    def _require_project(self, project: str) -> str:
        if not isinstance(project, str) or not project.strip():
            raise SwarmError(ErrorCode.E_INPUT, "project must be a non-empty string", field="project")
        return project.strip()

    def _check_project_cap_locked(self, project: str) -> None:
        known = {p for (p, _dep) in self._breakers} | {p for (p, _dep) in self._bulkheads}
        if project not in known and len(known) >= self._max_projects:
            raise SwarmError(
                ErrorCode.E_CAPACITY,
                f"too many projects (limit {self._max_projects})",
                project=project,
                max_projects=self._max_projects,
            )

    def _get_breaker(self, project: str, dependency: str) -> CircuitBreaker:
        key = (project, dependency)
        with self._lock:
            breaker = self._breakers.get(key)
            if breaker is None:
                self._check_project_cap_locked(project)
                breaker = self._make_breaker(
                    self._project_failure_threshold, self._project_cooldown_s
                )
                self._breakers[key] = breaker
            return breaker

    def _get_bulkhead(self, project: str, dependency: str) -> Bulkhead:
        key = (project, dependency)
        with self._lock:
            bulkhead = self._bulkheads.get(key)
            if bulkhead is None:
                self._check_project_cap_locked(project)
                bulkhead = Bulkhead(f"{project}:{dependency}", self._bulkhead_limit)
                self._bulkheads[key] = bulkhead
            return bulkhead

    def guard(
        self, dependency: str, project: str, *, timeout_s: float = 0.0
    ) -> DependencyGuard:
        """Returns a context manager admitting one call through both breakers and bulkheads."""
        self._check_dependency(dependency)
        cleaned = self._require_project(project)
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s < 0:
            raise SwarmError(ErrorCode.E_INPUT, "timeout_s must be a finite non-negative number", field="timeout_s")
        guard = DependencyGuard(self, cleaned, dependency)
        guard._timeout_s = float(timeout_s)
        return guard

    def _acquire(self, guard: DependencyGuard) -> None:
        project, dependency = guard.project, guard.dependency
        timeout_s = float(getattr(guard, "_timeout_s", 0.0))
        backstop = self._backstops[dependency]
        backstop_allowed = backstop.allow(dependency)
        if not backstop_allowed:
            raise CircuitOpen(dependency, project, backstop.retry_after_s(dependency), scope="global")
        breaker: CircuitBreaker | None = None
        breaker_allowed = False
        prj_permit: Any = None
        try:
            breaker = self._get_breaker(project, dependency)
            breaker_allowed = breaker.allow(dependency)
            if not breaker_allowed:
                # Project rejected: neutral on backstop (do not reset consecutive failures).
                raise CircuitOpen(dependency, project, breaker.retry_after_s(dependency), scope="project")
            deadline = time.monotonic() + timeout_s
            try:
                prj_permit = self._get_bulkhead(project, dependency).acquire(timeout_s)
                remaining = max(0.0, deadline - time.monotonic())
                global_permit = self._global_bulkheads[dependency].acquire(remaining)
            except BaseException:
                if prj_permit is not None:
                    prj_permit.__exit__(None, None, None)
                # Saturation is neutral for both circuits (do not reset consecutive failures).
                guard._prj_permit = None
                raise
        except BaseException:
            # Any half-open trial admitted above is released: the rejection was downstream
            # admission, not a call result, so neither success nor failure is recorded.
            if breaker is not None and breaker_allowed:
                breaker.release_trial(dependency)
            if backstop_allowed:
                backstop.release_trial(dependency)
            raise
        guard._prj_permit = prj_permit
        guard._global_permit = global_permit

    def _release(self, guard: DependencyGuard, exc: BaseException | None) -> None:
        project, dependency = guard.project, guard.dependency
        prj_permit = getattr(guard, "_prj_permit", None)
        global_permit = getattr(guard, "_global_permit", None)
        guard._prj_permit = None
        guard._global_permit = None
        try:
            if global_permit is not None:
                global_permit.__exit__(None, None, None)
            if prj_permit is not None:
                prj_permit.__exit__(None, None, None)
        finally:
            if prj_permit is None and global_permit is None:
                return
            breaker = self._get_breaker(project, dependency)
            backstop = self._backstops[dependency]
            retryable = isinstance(exc, SwarmError) and exc.code in _RETRYABLE
            if exc is None:
                breaker.record_success(dependency)
                backstop.record_success(dependency)
            elif retryable:
                breaker.record_failure(dependency)
                backstop.record_failure(dependency)
            else:
                # Non-tripping outcomes (Permanent/Internal/non-SwarmError) are neutral:
                # do not reset consecutive failures nor inflate success totals, but release
                # any half-open trial so the next call can take it.
                breaker.release_trial(dependency)
                backstop.release_trial(dependency)

    def breaker_state(self, project: str, dependency: str) -> str:
        self._check_dependency(dependency)
        cleaned = self._require_project(project)
        return self._get_breaker(cleaned, dependency).state(dependency)

    def backstop_state(self, dependency: str) -> str:
        self._check_dependency(dependency)
        return self._backstops[dependency].state(dependency)

    def snapshot(self) -> list[DependencySnapshot]:
        with self._lock:
            pairs = sorted(set(self._breakers) | set(self._bulkheads))
        out: list[DependencySnapshot] = []
        for project, dependency in pairs:
            breaker = self._get_breaker(project, dependency)
            bulkhead = self._get_bulkhead(project, dependency)
            snap = breaker.snapshot(dependency)
            out.append(
                DependencySnapshot(
                    project=project,
                    dependency=dependency,
                    state=breaker.state(dependency),
                    retry_after_s=breaker.retry_after_s(dependency),
                    failures_total=int(snap.get("failures_total", 0)),
                    successes_total=int(snap.get("successes_total", 0)),
                    in_flight=bulkhead.in_flight,
                    limit=bulkhead.limit,
                    rejected=bulkhead.rejected,
                )
            )
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "dependencies": list(self._dependencies),
            "pairs": [item.as_dict() for item in self.snapshot()],
            "backstops": {name: self._backstops[name].state(name) for name in self._dependencies},
        }
