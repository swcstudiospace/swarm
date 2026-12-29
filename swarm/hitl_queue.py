"""Durable HITL queue: park blocked steps, survive restart, resume with an answer.

A parked step releases its worker slot conceptually and is persisted atomically to one JSON
file; reopening the queue from the same path sees every parked step. A corrupt file fails closed
with ``E-INTERNAL`` instead of silently resetting the queue.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError

__all__ = ["HitlQueue", "ParkedStep"]

_STATUSES = frozenset({"parked", "resumed"})


@dataclass
class ParkedStep:
    """One step parked at the HITL gate."""

    step_id: str
    phase: str
    blocking_ids: list[str]
    status: str
    parked_at: float
    resumed_at: float | None = None
    answer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ParkedStep:
        step_id = raw.get("step_id")
        phase = raw.get("phase")
        blocking_ids = raw.get("blocking_ids")
        status = raw.get("status")
        parked_at = raw.get("parked_at")
        resumed_at = raw.get("resumed_at")
        answer = raw.get("answer")
        if not isinstance(step_id, str) or not step_id:
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad step_id")
        if not isinstance(phase, str) or not phase:
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad phase")
        if not isinstance(blocking_ids, list) or any(not isinstance(i, str) for i in blocking_ids):
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad blocking_ids")
        if not isinstance(status, str) or status not in _STATUSES:
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad status")
        if isinstance(parked_at, bool) or not isinstance(parked_at, (int, float)):
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad parked_at")
        if resumed_at is not None and (
            isinstance(resumed_at, bool) or not isinstance(resumed_at, (int, float))
        ):
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad resumed_at")
        if answer is not None and not isinstance(answer, str):
            raise SwarmError(ErrorCode.E_INTERNAL, "corrupt HITL queue entry: bad answer")
        return cls(
            step_id=step_id,
            phase=phase,
            blocking_ids=list(blocking_ids),
            status=status,
            parked_at=float(parked_at),
            resumed_at=None if resumed_at is None else float(resumed_at),
            answer=answer,
        )


class HitlQueue:
    """File-backed atomic queue of steps parked at the HITL gate."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._steps: dict[str, ParkedStep] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt HITL queue {self._path}: {exc}") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("steps"), dict):
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt HITL queue {self._path}: missing steps map")
        if raw.get("version") != 1:
            raise SwarmError(
                ErrorCode.E_INTERNAL,
                f"corrupt HITL queue {self._path}: unsupported version {raw.get('version')!r}",
            )

        def load_step(key: Any, value: Any) -> ParkedStep:
            if not isinstance(key, str) or not isinstance(value, dict):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt HITL queue {self._path}: bad step {key!r}")
            step = ParkedStep.from_dict(value)
            if step.step_id != key:
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt HITL queue {self._path}: key mismatch {key!r}")
            return step

        self._steps = {key: load_step(key, value) for key, value in raw["steps"].items()}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "steps": {key: self._steps[key].to_dict() for key in sorted(self._steps)},
        }
        write_text_atomic(self._path, json.dumps(payload, sort_keys=True, indent=2) + "\n")

    def park(
        self,
        step_id: str,
        phase: str,
        blocking_ids: list[str],
        *,
        now: float | None = None,
    ) -> ParkedStep:
        """Park a blocked step (idempotent per step; keeps the first parked_at while still parked)."""
        cleaned_step = step_id.strip() if isinstance(step_id, str) else ""
        cleaned_phase = phase.strip() if isinstance(phase, str) else ""
        if not isinstance(blocking_ids, list) or any(
            not isinstance(item, str) or not item.strip() for item in blocking_ids
        ):
            raise SwarmError(ErrorCode.E_INPUT, "park requires a list of non-empty blocking ids")
        ids = sorted({item.strip() for item in blocking_ids})
        if not cleaned_step or not cleaned_phase or not ids:
            raise SwarmError(ErrorCode.E_INPUT, "park requires step_id, phase and at least one blocking id")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            previous = self._steps.get(cleaned_step)
            parked_at = previous.parked_at if previous is not None and previous.status == "parked" else stamp
            parked = ParkedStep(
                step_id=cleaned_step,
                phase=cleaned_phase,
                blocking_ids=ids,
                status="parked",
                parked_at=parked_at,
                resumed_at=None,
                answer=None,
            )
            self._steps[cleaned_step] = parked
            self._save()
            return ParkedStep.from_dict(parked.to_dict())

    def get(self, step_id: str) -> ParkedStep | None:
        with self._lock:
            step = self._steps.get(step_id)
            return None if step is None else ParkedStep.from_dict(step.to_dict())

    def parked(self) -> list[ParkedStep]:
        with self._lock:
            return [ParkedStep.from_dict(self._steps[key].to_dict()) for key in sorted(self._steps)]

    def blocked_count(self) -> int:
        with self._lock:
            return sum(1 for step in self._steps.values() if step.status == "parked")

    def resume(self, step_id: str, answer: str, *, now: float | None = None) -> ParkedStep:
        """Resume a parked step with its HITL answer; persists the new state."""
        cleaned_answer = answer.strip() if isinstance(answer, str) else ""
        if not cleaned_answer:
            raise SwarmError(ErrorCode.E_INPUT, "resume requires a non-empty answer")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            step = self._steps.get(step_id)
            if step is None:
                raise SwarmError(ErrorCode.E_INPUT, f"unknown parked step {step_id!r}")
            if step.status == "resumed" and step.answer == cleaned_answer:
                return ParkedStep.from_dict(step.to_dict())
            step.status = "resumed"
            step.answer = cleaned_answer
            step.resumed_at = stamp
            self._save()
            return ParkedStep.from_dict(step.to_dict())
