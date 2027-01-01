"""Cross-project fairness queue (Wave 8): round-robin across projects so one noisy project
cannot starve another. Deterministic, lock-protected, no sleeps."""
from __future__ import annotations

import sys
import threading
from collections import deque
from itertools import islice
from typing import Any

from .errors import ErrorCode, SwarmError
from .continuum import kernel

__all__ = ["DEFAULT_MAX_PROJECTS", "FairProjectQueue"]


DEFAULT_MAX_PROJECTS = 64


class FairProjectQueue:
    """FIFO per project with round-robin selection across projects."""

    def __init__(self, max_projects: int = DEFAULT_MAX_PROJECTS) -> None:
        if isinstance(max_projects, bool) or not isinstance(max_projects, int) or max_projects < 1:
            raise SwarmError(ErrorCode.E_INPUT, "max_projects must be an integer >= 1", field="max_projects")
        self._max_projects = max_projects
        self._lock = threading.Lock()
        self._queues: dict[str, deque[str]] = {}
        self._order: deque[str] = deque()
        self._turns: dict[str, int] = {}

    def add(self, project: str, task_id: str) -> None:
        if not isinstance(project, str) or not project.strip():
            raise SwarmError(ErrorCode.E_INPUT, "project must be a non-empty string", field="project")
        if not isinstance(task_id, str) or not task_id.strip():
            raise SwarmError(ErrorCode.E_INPUT, "task_id must be a non-empty string", field="task_id")
        project = project.strip()
        task_id = task_id.strip()
        with self._lock:
            queue = self._queues.get(project)
            if queue is None:
                # The cap counts live (non-drained) project queues only: a project
                # whose queue drained frees its slot, while _turns keeps its history.
                known = set(self._queues)
                if project not in known and len(known) >= self._max_projects:
                    raise SwarmError(
                        ErrorCode.E_CAPACITY,
                        f"too many projects (limit {self._max_projects})",
                        project=project,
                        max_projects=self._max_projects,
                    )
                queue = deque()
                self._queues[project] = queue
                self._order.append(project)
            queue.append(task_id)

    def next(self) -> tuple[str, str] | None:
        """Returns the next `(project, task_id)` in round-robin order, or None when empty."""
        with self._lock:
            popped = kernel.emit_while(lambda: self._order, lambda: (self._order.popleft(),))
            return kernel.first(self._take_turn, popped)

    def _take_turn(self, project: str) -> tuple[str, str] | None:
        """Dequeue one task of `project` (lock held); None drops a project with nothing queued."""
        queue = self._queues.get(project)
        if not queue:
            self._queues.pop(project, None)
            return None
        task_id = queue.popleft()
        if queue:
            self._order.append(project)
        else:
            del self._queues[project]
        self._turns[project] = self._turns.get(project, 0) + 1
        return project, task_id

    def drain(self, limit: int | None = None) -> list[tuple[str, str]]:
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise SwarmError(ErrorCode.E_INPUT, "limit must be a non-negative integer", field="limit")
        # islice rejects stops above sys.maxsize, and no queue can hold that many.
        return list(islice(iter(self.next, None), None if limit is None else min(limit, sys.maxsize)))

    def depth(self) -> dict[str, int]:
        with self._lock:
            return {project: len(self._queues[project]) for project in sorted(self._queues)}

    def turns(self) -> dict[str, int]:
        with self._lock:
            return dict(sorted(self._turns.items()))

    def __len__(self) -> int:
        with self._lock:
            return sum(len(queue) for queue in self._queues.values())

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "size": sum(len(queue) for queue in self._queues.values()),
                "depth": {project: len(self._queues[project]) for project in sorted(self._queues)},
                "turns": dict(sorted(self._turns.items())),
            }
