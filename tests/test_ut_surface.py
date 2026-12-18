"""E12: Ultrathink <-> Swarm two-way surface.

Round-trip proof: a REAL recorded Ultrathink uplift session
(``tests/fixtures/ultrathink_session_recorded.json`` — field-extracted
verbatim from ``/root/.omp/agent/ultrathink/sessions/01a204be-*.json``
on the VPS, source sha256 pinned in the fixture) is consumed by
``swarm.graph_compiler`` via the defined intake, and the resulting
plan record cites its session + graph id.

Convention-contract tests: writer/reader schema agreement on both
sides of the seam — v1 writers validate against the versioned
schemas, and the existing ``.swarm/plans`` readers
(``swarm.archetype`` / ``swarm.graph_library``) read what the writer
writes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm import ut_surface
from swarm.errors import SwarmError

FIXTURE = Path(__file__).parent / "fixtures" / "ultrathink_session_recorded.json"
SESSION_ID = "01a204be-6bd0-73d8-951f-4a9f182c9203"
GRAPH_ID = "ut-9d9ac2fb4f-28374980"


def _session_doc() -> dict:
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {"sessionId": fx["sessionId"], "plan": {"graphId": fx["graphId"]}, "graph": fx["graph"]}


def test_fixture_is_the_recorded_session():
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert fx["sessionId"] == SESSION_ID
    assert fx["graphId"] == GRAPH_ID
    assert len(fx["source_sha256"]) == 64
    assert fx["recorded_from"].endswith(f"sessions/{SESSION_ID}.json")
    # The recorded shape: deps arrive under the camelCase dependsOn key.
    assert fx["graph"]["nodes"][1]["dependsOn"] == ["n1"]
    assert fx["graph"]["nodes"][4]["dependsOn"] == ["n1", "n2"]


def test_round_trip_real_uplift_compiles_and_cites_provenance():
    record = ut_surface.compile_uplift(_session_doc())
    assert record["origin"] == "ultrathink"
    assert record["graph_id"] == GRAPH_ID
    assert record["uplift_session_id"] == SESSION_ID
    assert record["provenance"]["session_id"] == SESSION_ID
    assert record["provenance"]["graph_id"] == GRAPH_ID
    assert record["provenance"]["contract"] == ut_surface.UPLIFT_SCHEMA
    assert record["nodes"] == ["n1", "n2", "n3", "n4", "n5", "n6", "n7"]
    assert record["waves"] == [["n1"], ["n2", "n3", "n4"], ["n5", "n6"], ["n7"]]


def test_plan_record_cites_uplift_and_validates():
    plan = ut_surface.build_plan_record(_session_doc(), correlation_id="e12-round-trip", brief="recorded uplift")
    assert ut_surface.validate_plan_record(plan) == []
    assert plan["provenance"]["session_id"] == SESSION_ID
    assert plan["provenance"]["graph_id"] == GRAPH_ID
    assert plan["compilation"]["graph_id"] == GRAPH_ID
    by_id = {t["task_id"]: t for t in plan["tasks"]}
    assert by_id["n2"]["depends_on"] == ["n1"]
    assert by_id["n5"]["depends_on"] == ["n1", "n2"]


def test_written_plan_record_is_read_by_existing_readers(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    plan = ut_surface.build_plan_record(_session_doc(), correlation_id="e12-round-trip")
    path = ut_surface.write_plan_record(tmp_path, plan)
    assert path == tmp_path / ".swarm" / "plans" / "e12-round-trip.json"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert ut_surface.validate_plan_record(on_disk) == []

    from swarm.graph_library import read_archive

    shapes = read_archive(tmp_path)
    assert [s.source for s in shapes] == ["e12-round-trip"]

    from swarm.archetype import _plan_records

    records = _plan_records(tmp_path)
    assert len(records) == 1
    assert records[0]["nodes"][1]["id"] == "n2"


def test_artifact_contract_writer_reader_agreement(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    record = ut_surface.build_artifact_record(
        sha="8ea9e867393eb6656e14d24364ece1e279d421d0",
        correlation_id="0175ffa9-9918-483f-83c9-49ea421aeb28",
        producer="A11@local",
        timestamp="2026-11-19T10:55:35Z",
        branch="swarm/T0175/sync-baseline",
        task_id="T0175-sync-baseline",
    )
    assert ut_surface.validate_artifact_record(record) == []
    path = ut_surface.write_artifact_record(tmp_path, record)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["kind"] == "build.artifact"
    assert ut_surface.validate_artifact_record(on_disk) == []


def test_envelope_validates_and_bad_shapes_refuse_typed():
    envelope = ut_surface.extract_uplift(_session_doc())
    assert ut_surface.validate_uplift_envelope(envelope) == []

    with pytest.raises(SwarmError) as ei:
        ut_surface.extract_uplift({"graph": {"nodes": [{"id": "n1"}]}})
    assert "ut-uplift-bad-shape" in str(ei.value)

    with pytest.raises(SwarmError) as ei:
        ut_surface.extract_uplift(
            {"sessionId": "s", "plan": {"graphId": "g"}, "graph": {"nodes": [{"id": "n1", "dependsOn": "['n1'"}]}}
        )
    assert "ut-uplift-bad-shape" in str(ei.value)


def test_stringified_depends_on_is_parsed_not_guessed():
    doc = {
        "sessionId": "s-1",
        "plan": {"graphId": "ut-x"},
        "graph": {"nodes": [{"id": "a", "dependsOn": "[]"}, {"id": "b", "dependsOn": "['a']"}]},
    }
    envelope = ut_surface.extract_uplift(doc)
    assert envelope["nodes"][1]["depends_on"] == ["a"]


def test_plan_record_without_provenance_fails_contract():
    plan = ut_surface.build_plan_record(_session_doc(), correlation_id="x")
    del plan["provenance"]["session_id"]
    assert ut_surface.validate_plan_record(plan) != []
