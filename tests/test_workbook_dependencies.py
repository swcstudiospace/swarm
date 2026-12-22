"""U29: WorkbookStep.depends_on — round-trip, validation, backfill, prose report."""
from __future__ import annotations

import hashlib
import json

import pytest

from swarm.errors import SwarmError
from swarm.workbook import (
    Workbook,
    WorkbookRef,
    WorkbookStep,
    backfill_depends_on_file,
    find_dependency_prose_candidates,
    format_prose_dependency_report,
    serialize_workbook,
    verify_workbook,
)


def _wb_bytes(steps):
    return json.dumps({"steps": steps}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load(steps):
    body = _wb_bytes(steps)
    ref = {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"}
    return verify_workbook(ref, fetch=lambda r: body)


def test_depends_on_round_trip():
    wb = _load([{"id": "a"}, {"id": "b", "depends_on": ["a"]}])
    assert wb.steps[0].depends_on == ()
    assert wb.steps[1].depends_on == ("a",)
    body = serialize_workbook(wb)
    again = verify_workbook(
        {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"},
        fetch=lambda r: body,
    )
    assert again.steps[1].depends_on == ("a",)
    assert b'"depends_on":["a"]' in body


def test_absent_depends_on_defaults_empty():
    wb = _load([{"id": "a", "guards": []}])
    assert wb.steps[0].depends_on == ()


def test_unknown_dependency_refused_naming_both():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "b", "depends_on": ["nope"]}])
    assert "unknown step" in str(ei.value)
    assert "b" in str(ei.value) and "nope" in str(ei.value)


def test_self_dependency_refused():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "a", "depends_on": ["a"]}])
    assert "itself" in str(ei.value) or "self" in str(ei.value)


def test_two_cycle_refused_with_deterministic_cycle_report():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}])
    assert "cycle" in str(ei.value)
    assert "a -> b -> a" in str(ei.value)


def test_longer_cycle_refused():
    with pytest.raises(SwarmError) as ei:
        _load([
            {"id": "a", "depends_on": ["c"]},
            {"id": "b", "depends_on": ["a"]},
            {"id": "c", "depends_on": ["b"]},
        ])
    assert "cycle" in str(ei.value)


def test_constructed_step_dependencies_validate_directly():
    from swarm.workbook import validate_step_dependencies

    validate_step_dependencies((WorkbookStep(id="a"), WorkbookStep(id="b", depends_on=("a",))))
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="b", depends_on=("ghost",)),))


def test_backfill_idempotent_second_run_byte_identical(tmp_path):
    path = tmp_path / "wb.json"
    path.write_bytes(_wb_bytes([{"id": "a"}, {"id": "b", "depends_on": ["a"]}]))
    assert backfill_depends_on_file(path) is True
    after_first = path.read_bytes()
    doc = json.loads(after_first)
    assert doc["steps"][0]["depends_on"] == []
    assert doc["steps"][1]["depends_on"] == ["a"]
    assert backfill_depends_on_file(path) is False
    assert path.read_bytes() == after_first


def test_backfill_bare_list_and_invalid_json(tmp_path):
    path = tmp_path / "wb.json"
    path.write_text(json.dumps([{"id": "a"}]))
    assert backfill_depends_on_file(path) is True
    assert json.loads(path.read_bytes()) == [{"id": "a", "depends_on": []}]
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(bad)


def test_prose_candidate_report_finds_planted_line_and_writes_nothing(tmp_path):
    path = tmp_path / "notes.md"
    original = "# Plan\nStep b depends on a.\nStep c is BLOCKED BY d.\nNothing here.\n"
    path.write_text(original)
    candidates = find_dependency_prose_candidates([path])
    assert [c["line"] for c in candidates] == [2, 3]
    report = format_prose_dependency_report(candidates)
    assert "notes.md:2:" in report and "depends on a" in report
    assert path.read_text() == original
