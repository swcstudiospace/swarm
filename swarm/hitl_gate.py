"""HITL dispatch gate: refuse a step while its blocking HITL items are OPEN.

The gate is ledger-driven (no timeout ever resolves an item): a step whose phase has OPEN
blocking items is refused with ``BLOCKED_ON_HITL`` naming the ids. Recording an answer persists
the ledger (markdown + JSON companion) and appends ``- <id>: <answer>`` under a
``## HITL answers`` section in each supplied CONTEXT/PLAN artifact.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError
from .hitl_ledger import (
    HitlItem,
    HitlLedger,
    answer as answer_ledger,
    load_ledger,
    open_blocking_ids,
    render_markdown,
)

__all__ = ["DispatchBlocked", "HitlGate", "check_dispatch", "queue_presentation"]

_ANSWERS_HEADING = "## HITL answers"
_HEADING_LINE = re.compile(r"^#{1,2}\s")


def _render_ledger_json(ledger: HitlLedger) -> str:
    payload: dict[str, Any] = {
        "version": 1,
        "items": [
            {
                "id": item.id,
                "phase": item.phase,
                "header": item.header,
                "question": item.question,
                "why": item.why,
                "options": [
                    {"label": option.label, "description": option.description}
                    for option in item.options
                ],
                "default": item.default,
                "blocking": item.blocking,
                "status": item.status,
                "answer": item.answer,
            }
            for item in ledger.items
        ],
        "phase_blockers": {
            phase: list(ids) for phase, ids in ledger.phase_blockers.items()
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def _parse_answer_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("- "):
        return None
    parsed_id, sep, answer = line[2:].partition(":")
    if not sep:
        return None
    cleaned_id = parsed_id.strip()
    if not cleaned_id or any(char.isspace() for char in cleaned_id):
        return None
    return cleaned_id, answer.strip()


class DispatchBlocked(SwarmError):
    """A dispatch refused because its phase has OPEN blocking HITL items."""

    def __init__(self, step_id: str, phase: str, blocking_ids: Sequence[str]) -> None:
        ids = ", ".join(sorted(blocking_ids))
        super().__init__(
            ErrorCode.E_POLICY,
            f"BLOCKED_ON_HITL: {step_id} blocked by {ids}",
            step_id=step_id,
            phase=phase,
            blocking_ids=sorted(blocking_ids),
        )
        self.step_id = step_id
        self.phase = phase
        self.blocking_ids = sorted(blocking_ids)


def check_dispatch(ledger: HitlLedger, phase: str, step_id: str) -> None:
    """Raise :class:`DispatchBlocked` when `phase` has OPEN blocking items; else return None."""
    ids = open_blocking_ids(ledger, phase)
    if ids:
        raise DispatchBlocked(step_id, phase, ids)


def queue_presentation(ledger: HitlLedger) -> list[dict[str, Any]]:
    """Deterministic queue view of OPEN blocking items."""
    out: list[dict[str, Any]] = []
    for item in sorted(ledger.items, key=lambda entry: entry.id):
        if item.blocking and item.status == "OPEN":
            out.append(
                {
                    "id": item.id,
                    "phase": item.phase,
                    "header": item.header,
                    "question": item.question,
                    "default": item.default,
                    "blocking_ids": [item.id],
                }
            )
    return out


class HitlGate:
    """File-backed gate over a HITL ledger plus optional CONTEXT/PLAN artifacts."""

    def __init__(self, md_path: Path, json_path: Path, *, artifacts: Sequence[Path] = ()) -> None:
        self._md_path = md_path
        self._json_path = json_path
        self._artifacts = list(artifacts)

    def _load(self) -> HitlLedger:
        return load_ledger(self._md_path, self._json_path)

    def _persist(self, ledger: HitlLedger) -> None:
        self._md_path.parent.mkdir(parents=True, exist_ok=True)
        self._json_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._json_path, _render_ledger_json(ledger))
        write_text_atomic(self._md_path, render_markdown(ledger))

    def gate(self, phase: str, step_id: str) -> None:
        """Refuse `step_id` in `phase` while blocking items are open."""
        check_dispatch(self._load(), phase, step_id)

    def record_answer(
        self,
        item_id: str,
        answer: str,
        *,
        artifacts: Sequence[Path] | None = None,
    ) -> HitlItem:
        """Persist `answer` for `item_id`, append it to artifacts and return the updated item."""
        ledger = self._load()
        answer_ledger(ledger, item_id, answer)
        self._persist(ledger)
        targets = list(self._artifacts if artifacts is None else artifacts)
        cleaned = answer.strip()
        for path in targets:
            self._write_artifact(path, item_id, cleaned)
        return next(item for item in ledger.items if item.id == item_id)

    def on_timeout(self, item_id: str) -> HitlItem:
        """A timeout never resolves an item: the status/answer stay untouched and the item is returned."""
        ledger = self._load()
        for item in ledger.items:
            if item.id == item_id:
                return item
        raise ValueError(f"unknown HITL item {item_id!r}")

    def blocking(self, phase: str | None = None) -> list[HitlItem]:
        """OPEN blocking items (optionally narrowed to one phase)."""
        ledger = self._load()
        ids = set(open_blocking_ids(ledger, phase))
        return sorted(
            (item for item in ledger.items if item.id in ids),
            key=lambda item: item.id,
        )

    @staticmethod
    def _write_artifact(path: Path, item_id: str, answer_text: str) -> None:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        lines = existing.splitlines()
        heading_index = next(
            (
                index
                for index, line in enumerate(lines)
                if line.strip() == _ANSWERS_HEADING
            ),
            -1,
        )
        if heading_index == -1:
            if lines and lines[-1].strip() != "":
                lines.append("")
            lines.append(_ANSWERS_HEADING)
            lines.append("")
            start = len(lines)
            end = len(lines)
        else:
            start = heading_index + 1
            end = len(lines)
            for index in range(start, len(lines)):
                if _HEADING_LINE.match(lines[index].strip()):
                    end = index
                    break

        entries: dict[str, str] = {}
        kept: list[str] = []
        insert_at: int | None = None
        for line in lines[start:end]:
            parsed = _parse_answer_line(line)
            if parsed is None:
                kept.append(line)
                continue
            if insert_at is None:
                insert_at = len(kept)
            entries[parsed[0]] = parsed[1]
        entries[item_id] = answer_text
        if insert_at is None:
            insert_at = len(kept)
            while insert_at > 0 and kept[insert_at - 1].strip() == "":
                insert_at -= 1
        answer_lines = [f"- {key}: {entries[key]}" for key in sorted(entries)]
        new_section = kept[:insert_at] + answer_lines + kept[insert_at:]
        new_lines = lines[:start] + new_section + lines[end:]
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, "\n".join(new_lines) + "\n")
