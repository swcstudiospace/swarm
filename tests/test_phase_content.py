"""Phase content extraction: provenance points at real lines; digest tracks edits; missing root fails."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.phase_content import (
    extract_phase_content,
    snapshot_digest,
    snapshot_to_dict,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "sync" / "planning"


def _line_at(root: Path, rel_path: str, line: int) -> str:
    lines = (root / rel_path).read_text(encoding="utf-8").splitlines()
    assert 1 <= line <= len(lines), f"{rel_path}:{line} out of range"
    return lines[line - 1]


def test_extracts_phases_with_line_provenance() -> None:
    snapshot = extract_phase_content(FIXTURE)
    assert [p.phase_id for p in snapshot.phases] == ["PH-101", "PH-102"]
    assert snapshot.source_files == [
        "ROADMAP.md",
        "phases/PH-101-alpha/CONTEXT.md",
        "phases/PH-101-alpha/PLAN.md",
        "phases/PH-102-beta/CONTEXT.md",
        "phases/PH-102-beta/PLAN.md",
    ]

    alpha, beta = snapshot.phases
    assert alpha.title == "Alpha extraction"
    assert alpha.goal.startswith("Extract phase records from the roadmap")
    assert [s.key for s in alpha.steps] == ["PH-101.s1", "PH-101.s2"]
    assert alpha.steps[0].title == "Roadmap parser"
    assert "Continuation lines belong to the same unit." in alpha.steps[0].detail
    assert len(alpha.steps[0].provenance) == 2
    assert alpha.steps[1].title == "Artifact reader"

    assert beta.title == "Beta sync"
    assert [s.title for s in beta.steps] == [
        "Content fingerprints",
        "Conflict detection",
        "Resilient write",
    ]

    # Every text field traces to a line that actually contains a token from the field.
    for phase in snapshot.phases:
        assert phase.provenance
        title_tokens = phase.title.split()
        for prov in phase.provenance:
            line = _line_at(FIXTURE, prov.path, prov.line)
            assert line.strip(), f"empty provenance line {prov}"
        if phase.phase_id == "PH-101":
            roadmap_prov = [p for p in phase.provenance if p.path == "ROADMAP.md"]
            assert roadmap_prov and "PH-101" in _line_at(FIXTURE, "ROADMAP.md", roadmap_prov[0].line)
        assert any(token in _line_at(FIXTURE, p.path, p.line) for token in title_tokens for p in phase.provenance)
        if phase.goal:
            goal_tokens = phase.goal.split()[:3]
            assert any(token in _line_at(FIXTURE, p.path, p.line) for token in goal_tokens for p in phase.provenance)
        for step in phase.steps:
            assert step.provenance
            first_line = _line_at(FIXTURE, step.provenance[0].path, step.provenance[0].line)
            assert step.title.split()[0] in first_line
            detail_first = step.detail.split()[0]
            assert any(detail_first in _line_at(FIXTURE, p.path, p.line) for p in step.provenance)


def test_digest_changes_when_a_plan_detail_changes(tmp_path: Path) -> None:
    original = extract_phase_content(FIXTURE)
    copied = tmp_path / "planning"
    shutil.copytree(FIXTURE, copied)
    plan = copied / "phases" / "PH-102-beta" / "PLAN.md"
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("Mark a record CONFLICT", "Flag a record CONFLICT"),
        encoding="utf-8",
    )
    changed = extract_phase_content(copied)
    assert snapshot_digest(original) != snapshot_digest(changed)
    assert snapshot_digest(original) == snapshot_digest(extract_phase_content(FIXTURE))
    data = snapshot_to_dict(changed)
    assert data["phases"][1]["steps"][2]["detail"].startswith("Route writes")


def test_missing_root_or_roadmap_fails_with_e_input(tmp_path: Path) -> None:
    with pytest.raises(SwarmError) as excinfo:
        extract_phase_content(tmp_path / "absent")
    assert excinfo.value.code is ErrorCode.E_INPUT
    (tmp_path / "phases").mkdir()
    with pytest.raises(SwarmError) as excinfo:
        extract_phase_content(tmp_path)
    assert excinfo.value.code is ErrorCode.E_INPUT
    (tmp_path / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
    snapshot = extract_phase_content(tmp_path)
    assert snapshot.phases == []
