"""Phase content extraction from ROADMAP.md and phase CONTEXT/PLAN artifacts with line provenance.

Every extracted text field (phase title, goal, step title/detail) records the file and 1-based
line number it came from; ``snapshot_digest`` hashes the canonical snapshot for change detection.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from itertools import dropwhile, takewhile
from pathlib import Path
from typing import Any

from .continuum import kernel
from .errors import ErrorCode, SwarmError

__all__ = [
    "ContentSnapshot",
    "PhaseRecord",
    "PhaseStep",
    "Provenance",
    "extract_phase_content",
    "snapshot_digest",
    "snapshot_to_dict",
]

_PHASE_LINE = re.compile(r"^\s*-\s*\[[ xX]\]\s+(PH-\d+):\s+(.+?)\s*$")
_PHASE_DIR = re.compile(r"^(PH-\d+)(?:-(.+))?$")
_UNIT_LINE = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\*\*\s+[\u2014-]\s+(.+?)\s*$")
_TITLE_SEPARATOR = re.compile(r"\s+[\u2014-]\s+")


@dataclass(frozen=True)
class Provenance:
    """One source line a text field came from (path relative to the planning root, 1-based line)."""

    path: str
    line: int


@dataclass
class PhaseStep:
    """One numbered PLAN unit of a phase."""

    key: str
    title: str
    detail: str
    provenance: list[Provenance] = field(default_factory=list)


@dataclass
class PhaseRecord:
    """One GSD-Core phase with its goal and numbered steps."""

    phase_id: str
    title: str
    goal: str
    steps: list[PhaseStep] = field(default_factory=list)
    provenance: list[Provenance] = field(default_factory=list)


@dataclass
class ContentSnapshot:
    """Deterministic extraction of every phase under a planning root."""

    phases: list[PhaseRecord]
    source_files: list[str]


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot read {path}: {exc}") from exc


def _strip_heading_separator(text: str) -> str:
    parts = _TITLE_SEPARATOR.split(text.strip(), maxsplit=1)
    return parts[-1].strip()


def _goal_paragraph(lines: list[str], rel: str) -> tuple[str, list[Provenance]]:
    heading = next((idx for idx, line in enumerate(lines) if line.strip() == "## Goal"), None)
    if heading is None:
        return "", []
    section = takewhile(
        lambda offset: not lines[offset].startswith("#"), range(heading + 1, len(lines))
    )
    body = dropwhile(lambda item: not item[1], ((offset, lines[offset].strip()) for offset in section))
    paragraph = list(takewhile(lambda item: item[1], body))
    return (
        " ".join(text for _, text in paragraph),
        [Provenance(path=rel, line=offset + 1) for offset, _ in paragraph],
    )


def _continues_step(line: str) -> bool:
    """Whether `line` extends the detail of the PLAN unit above it."""
    stripped = line.strip()
    if not stripped or line.startswith("#") or _UNIT_LINE.match(line):
        return False
    return line.startswith(" ") or not stripped.startswith("- ")


def _plan_step(lines: list[str], idx: int, unit: re.Match[str], phase_id: str, rel: str) -> PhaseStep:
    tail = list(takewhile(lambda offset: _continues_step(lines[offset]), range(idx + 1, len(lines))))
    return PhaseStep(
        key=f"{phase_id}.s{int(unit.group(1))}",
        title=unit.group(2).strip(),
        detail=" ".join(filter(None, (unit.group(3).strip(), *(lines[offset].strip() for offset in tail)))),
        provenance=[Provenance(path=rel, line=offset + 1) for offset in (idx, *tail)],
    )


def _plan_steps(lines: list[str], phase_id: str, rel: str) -> list[PhaseStep]:
    return [
        _plan_step(lines, idx, unit, phase_id, rel)
        for idx, line in enumerate(lines)
        if (unit := _UNIT_LINE.match(line))
    ]


def _roadmap_entries(lines: list[str]) -> dict[str, tuple[str, str, Provenance]]:
    entries: dict[str, tuple[str, str, Provenance]] = {}

    def add_entry(idx: int, line: str) -> None:
        match = _PHASE_LINE.match(line)
        if not match:
            return
        phase_id = match.group(1)
        if phase_id in entries:
            return
        raw = match.group(2).strip()
        split = _TITLE_SEPARATOR.split(raw, maxsplit=1)
        title = split[0].strip()
        detail = split[1].strip() if len(split) > 1 else ""
        entries[phase_id] = (title, detail, Provenance(path="ROADMAP.md", line=idx + 1))

    kernel.each_star(add_entry, enumerate(lines))
    return entries


def _unique_provenance(items: list[Provenance]) -> list[Provenance]:
    return list(dict.fromkeys(items))


def _phase_record(
    root: Path,
    directory: Path,
    phase_id: str,
    slug: str | None,
    roadmap_entry: tuple[str, str, Provenance] | None,
    source_files: set[str],
) -> PhaseRecord | None:
    """The record of one phase directory, adding what it read to `source_files`; None without CONTEXT and PLAN."""
    context_path = directory / "CONTEXT.md"
    plan_path = directory / "PLAN.md"
    if not context_path.is_file() and not plan_path.is_file():
        return None
    context_lines = _read_lines(context_path) if context_path.is_file() else []
    plan_lines = _read_lines(plan_path) if plan_path.is_file() else []
    context_rel = (context_path.relative_to(root)).as_posix()
    plan_rel = (plan_path.relative_to(root)).as_posix()
    if context_path.is_file():
        source_files.add(context_rel)
    if plan_path.is_file():
        source_files.add(plan_rel)

    title = ""
    title_prov: list[Provenance] = []
    heading_prov: Provenance | None = None
    heading_title = ""
    heading = next(((idx, line) for idx, line in enumerate(context_lines) if line.startswith("# ")), None)
    if heading is not None:
        idx, line = heading
        heading_title = _strip_heading_separator(line[2:].strip()) or (slug or phase_id)
        heading_prov = Provenance(path=context_rel, line=idx + 1)

    if roadmap_entry is not None:
        title, _detail, title_prov_item = roadmap_entry
        title_prov.append(title_prov_item)
    elif heading_title:
        title = heading_title
        if heading_prov is not None:
            title_prov.append(heading_prov)
    elif plan_lines:
        first_line = next((i for i, line in enumerate(plan_lines) if line.strip()), None)
        if first_line is not None:
            title = slug or phase_id
            title_prov.append(Provenance(path=plan_rel, line=first_line + 1))
    else:
        title = slug or phase_id

    goal, goal_prov = _goal_paragraph(context_lines, context_rel)
    extra_prov: list[Provenance] = []
    if roadmap_entry is not None:
        extra_prov.append(roadmap_entry[2])
        if not goal and roadmap_entry[1]:
            goal = roadmap_entry[1]
            goal_prov = [roadmap_entry[2]]
    if heading_prov is not None:
        extra_prov.append(heading_prov)

    return PhaseRecord(
        phase_id=phase_id,
        title=title,
        goal=goal,
        steps=_plan_steps(plan_lines, phase_id, plan_rel) if plan_lines else [],
        provenance=_unique_provenance(title_prov + goal_prov + extra_prov),
    )


def extract_phase_content(root: Path) -> ContentSnapshot:
    """Extract every ``PH-NNN-*`` phase under `root/phases` with ROADMAP/CONTEXT/PLAN provenance."""
    if not root.is_dir():
        raise SwarmError(ErrorCode.E_INPUT, f"planning root is not a directory: {root}")
    roadmap_path = root / "ROADMAP.md"
    phases_dir = root / "phases"
    if not roadmap_path.is_file():
        raise SwarmError(ErrorCode.E_INPUT, f"missing ROADMAP.md under {root}")
    if not phases_dir.is_dir():
        raise SwarmError(ErrorCode.E_INPUT, f"missing phases directory under {root}")
    roadmap_lines = _read_lines(roadmap_path)
    roadmap = _roadmap_entries(roadmap_lines)
    source_files: set[str] = {"ROADMAP.md"}

    phase_dirs: list[tuple[int, str, Path, str, str | None]] = sorted(
        (
            (int(match.group(1)[3:]), entry.name, entry, match.group(1), match.group(2))
            for entry in phases_dir.iterdir()
            if entry.is_dir() and (match := _PHASE_DIR.match(entry.name))
        ),
        key=lambda item: (item[0], item[1]),
    )
    phases = [
        record
        for _num, _name, directory, phase_id, slug in phase_dirs
        if (record := _phase_record(root, directory, phase_id, slug, roadmap.get(phase_id), source_files))
        is not None
    ]
    return ContentSnapshot(phases=phases, source_files=sorted(source_files))


def snapshot_to_dict(snapshot: ContentSnapshot) -> dict[str, Any]:
    """Deterministic JSON-ready representation of a snapshot."""
    return {
        "phases": [
            {
                "phase_id": phase.phase_id,
                "title": phase.title,
                "goal": phase.goal,
                "steps": [
                    {
                        "key": step.key,
                        "title": step.title,
                        "detail": step.detail,
                        "provenance": [{"path": p.path, "line": p.line} for p in step.provenance],
                    }
                    for step in phase.steps
                ],
                "provenance": [{"path": p.path, "line": p.line} for p in phase.provenance],
            }
            for phase in snapshot.phases
        ],
        "source_files": list(snapshot.source_files),
    }


def snapshot_digest(snapshot: ContentSnapshot) -> str:
    """SHA-256 hex digest of the canonical snapshot JSON."""
    canonical = json.dumps(snapshot_to_dict(snapshot), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
