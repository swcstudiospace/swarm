"""Phase content extraction from ROADMAP.md and phase CONTEXT/PLAN artifacts with line provenance.

Every extracted text field (phase title, goal, step title/detail) records the file and 1-based
line number it came from; ``snapshot_digest`` hashes the canonical snapshot for change detection.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
    for idx, line in enumerate(lines):
        if line.strip() == "## Goal":
            collected: list[str] = []
            provenance: list[Provenance] = []
            for offset in range(idx + 1, len(lines)):
                current = lines[offset]
                if current.startswith("#"):
                    break
                stripped = current.strip()
                if not stripped:
                    if collected:
                        break
                    continue
                collected.append(stripped)
                provenance.append(Provenance(path=rel, line=offset + 1))
            return " ".join(collected), provenance
    return "", []


def _plan_steps(lines: list[str], phase_id: str, rel: str) -> list[PhaseStep]:
    steps: list[PhaseStep] = []
    current: PhaseStep | None = None
    for idx, line in enumerate(lines):
        match = _UNIT_LINE.match(line)
        if match:
            if current is not None:
                steps.append(current)
            number = int(match.group(1))
            current = PhaseStep(
                key=f"{phase_id}.s{number}",
                title=match.group(2).strip(),
                detail=match.group(3).strip(),
                provenance=[Provenance(path=rel, line=idx + 1)],
            )
            continue
        if current is None:
            continue
        stripped = line.strip()
        if not stripped or line.startswith("#"):
            steps.append(current)
            current = None
            continue
        if stripped.startswith("- ") and not line.startswith(" "):
            steps.append(current)
            current = None
            continue
        current.detail = f"{current.detail} {stripped}".strip()
        current.provenance.append(Provenance(path=rel, line=idx + 1))
    if current is not None:
        steps.append(current)
    return steps


def _roadmap_entries(lines: list[str]) -> dict[str, tuple[str, str, Provenance]]:
    entries: dict[str, tuple[str, str, Provenance]] = {}
    for idx, line in enumerate(lines):
        match = _PHASE_LINE.match(line)
        if not match:
            continue
        phase_id = match.group(1)
        if phase_id in entries:
            continue
        raw = match.group(2).strip()
        split = _TITLE_SEPARATOR.split(raw, maxsplit=1)
        title = split[0].strip()
        detail = split[1].strip() if len(split) > 1 else ""
        entries[phase_id] = (title, detail, Provenance(path="ROADMAP.md", line=idx + 1))
    return entries


def _unique_provenance(items: list[Provenance]) -> list[Provenance]:
    seen: set[tuple[str, int]] = set()
    out: list[Provenance] = []
    for prov in items:
        marker = (prov.path, prov.line)
        if marker not in seen:
            seen.add(marker)
            out.append(prov)
    return out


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

    phase_dirs: list[tuple[int, str, Path, str, str | None]] = []
    for entry in phases_dir.iterdir():
        if not entry.is_dir():
            continue
        match = _PHASE_DIR.match(entry.name)
        if not match:
            continue
        phase_dirs.append((int(match.group(1)[3:]), entry.name, entry, match.group(1), match.group(2)))
    phase_dirs.sort(key=lambda item: (item[0], item[1]))

    phases: list[PhaseRecord] = []
    for _num, _name, directory, phase_id, slug in phase_dirs:
        context_path = directory / "CONTEXT.md"
        plan_path = directory / "PLAN.md"
        if not context_path.is_file() and not plan_path.is_file():
            continue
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
        if context_lines:
            for idx, line in enumerate(context_lines):
                if line.startswith("# "):
                    heading_title = _strip_heading_separator(line[2:].strip()) or (slug or phase_id)
                    heading_prov = Provenance(path=context_rel, line=idx + 1)
                    break

        roadmap_entry = roadmap.get(phase_id)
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

        steps = _plan_steps(plan_lines, phase_id, plan_rel) if plan_lines else []
        provenance = _unique_provenance(title_prov + goal_prov + extra_prov)
        phases.append(
            PhaseRecord(
                phase_id=phase_id,
                title=title,
                goal=goal,
                steps=steps,
                provenance=provenance,
            )
        )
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
