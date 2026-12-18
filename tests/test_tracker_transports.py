"""Fixture HTTP tracker transports over the offline fakes: upsert, conflict, resilience, provenance."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm.circuit_breaker import CircuitBreaker
from swarm.errors import ErrorCode, SwarmError
from swarm.external_fakes import FakeLinear, FakeNotion
from swarm.phase_content import extract_phase_content
from swarm.tracker_sync import SyncState, TrackerSync
from swarm.tracker_transports import (
    LinearHttpTransport,
    NotionHttpTransport,
    is_loopback_base,
)

ROOT = Path(__file__).resolve().parents[1]
PLANNING = ROOT / "tests" / "fixtures" / "sync" / "planning"
NOW = "2026-12-17T00:00:00Z"


def t_state(tmp_path: Path) -> Path:
    return tmp_path / "sync-state.json"


def t_map(tmp_path: Path) -> Path:
    return tmp_path / "sync-mapping.json"


@pytest.mark.parametrize(
    ("transport_cls", "fake_cls"),
    [(NotionHttpTransport, FakeNotion), (LinearHttpTransport, FakeLinear)],
)
def test_transport_upsert_dedup_get_update(transport_cls, fake_cls) -> None:
    with fake_cls() as fake:
        transport = transport_cls(fake.base_url, token="tok-test")
        assert transport.fixture_only is True
        created = transport.create_or_return(
            idempotency_key="phase:PH-101",
            fake_id="fix-a",
            body={"title": "Alpha", "body": "goal", "provenance": "phase:PH-101"},
        )
        assert created["body"]["title"] == "Alpha"
        assert created["body"]["body"] == "goal"
        assert created["body"]["provenance"] == "phase:PH-101"
        duplicate = transport.create_or_return(
            idempotency_key="phase:PH-101",
            fake_id="fix-a",
            body={"title": "Alpha", "body": "goal", "provenance": "phase:PH-101"},
        )
        assert duplicate.get("deduped") is True
        assert transport.get("fix-a")["body"]["title"] == "Alpha"
        assert transport.get("missing") is None
        updated = transport.update(
            idempotency_key="phase:PH-101:update",
            fake_id="fix-a",
            body={"title": "Alpha v2", "body": "new goal", "provenance": "phase:PH-101"},
        )
        assert updated["body"]["title"] == "Alpha v2"
        assert updated["body"]["provenance"] == "phase:PH-101"
        assert transport.get("fix-a")["body"]["body"] == "new goal"


@pytest.mark.parametrize(
    ("transport_cls", "fake_cls", "accessor", "field"),
    [
        (NotionHttpTransport, FakeNotion, "page", "properties"),
        (LinearHttpTransport, FakeLinear, "issue", "fields"),
    ],
)
def test_tracker_sync_over_http_transport_zero_duplicates_and_conflict(
    transport_cls, fake_cls, accessor, field, tmp_path: Path
) -> None:
    snapshot = extract_phase_content(PLANNING)
    with fake_cls() as fake:
        transport = transport_cls(fake.base_url, token="tok-secret")
        sync = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=transport,
        )
        report = sync.sync(now=NOW)
        assert report.counts["synced"] == 7
        assert report.counts["pending"] == 0
        mapping = json.loads(t_map(tmp_path).read_text(encoding="utf-8"))
        external = mapping["external"]
        assert len(external) == 7
        fake_records = {}
        for ext_id, entry in external.items():
            record = getattr(fake, accessor)(entry["remote_id"])
            assert record is not None, ext_id
            fields = record[field]
            assert fields["provenance"] == ext_id
            fake_records[ext_id] = fields
        assert "phase:PH-101" in fake_records
        assert "phase:PH-101:step:PH-101.s1" in fake_records
        assert "phase:PH-102:step:PH-102.s3" in fake_records

        transport.requests.clear()
        rerun = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=transport,
        ).sync(now=NOW)
        assert rerun.counts["synced"] == 7
        assert all(method == "GET" for method, _ in transport.requests)

        target = "phase:PH-101"
        remote_id = external[target]["remote_id"]
        transport.update(
            idempotency_key="human-edit",
            fake_id=remote_id,
            body={"title": "Human edited", "body": "do not overwrite", "provenance": target},
        )
        transport.requests.clear()
        conflicted = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=transport,
        ).sync(now=NOW)
        assert conflicted.counts["conflict"] == 1
        assert target in conflicted.conflicts
        assert all(method == "GET" for method, _ in transport.requests)
        record = getattr(fake, accessor)(remote_id)
        assert record[field]["title"] == "Human edited"


def test_429_resilience_and_pending_survives_breaker(tmp_path: Path) -> None:
    snapshot = extract_phase_content(PLANNING)
    with FakeNotion() as fake:
        fake.fail_next(429)
        transport = NotionHttpTransport(fake.base_url, token="tok")
        breaker = CircuitBreaker(failure_threshold=5, cooldown_s=60.0, use_native=False)
        sync = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=transport,
            circuit=breaker,
        )
        first = sync.sync(now=NOW)
        assert first.counts["pending"] == 1
        assert first.counts["synced"] == 6
        pending_rec = next(r for r in first.records if r.state is SyncState.PENDING)
        assert pending_rec.error is not None and "retryable" in pending_rec.error
        second = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=NotionHttpTransport(fake.base_url, token="tok"),
            circuit=breaker,
        ).sync(now=NOW)
        assert second.counts["synced"] == 7
        assert second.counts["pending"] == 0
        mapping = json.loads(t_map(tmp_path).read_text(encoding="utf-8"))
        assert len(mapping["external"]) == 7


def test_non_loopback_base_refused_and_fixture_flag() -> None:
    assert is_loopback_base("http://127.0.0.1:1234")
    assert not is_loopback_base("https://api.notion.com")
    assert not is_loopback_base("http://example.com:80")
    with pytest.raises(SwarmError) as excinfo:
        NotionHttpTransport("https://api.notion.com", token="t")
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        LinearHttpTransport("http://example.com:80", token="t")
    assert excinfo.value.code is ErrorCode.E_POLICY


def test_token_redaction_and_no_secret_in_state(tmp_path: Path, monkeypatch) -> None:
    sentinel = "sentinel-notion-token-987"
    monkeypatch.setenv("SWARM_NOTION_TOKEN", sentinel)
    with FakeNotion() as fake:
        for _ in range(7):
            fake.fail_next(500)
        transport = NotionHttpTransport(fake.base_url)
        assert transport._token == sentinel
        snapshot = extract_phase_content(PLANNING)
        report = TrackerSync(
            snapshot,
            state_path=t_state(tmp_path),
            mapping_path=t_map(tmp_path),
            tracker=transport,
        ).sync(now=NOW)
        assert report.counts["pending"] == 1
        assert report.counts["synced"] == 6
        state_text = t_state(tmp_path).read_text(encoding="utf-8")
        assert sentinel not in state_text
        assert "retryable" in state_text
    assert transport._redact(f"auth failed for {sentinel}") == "auth failed for [redacted]"


def test_recorded_fixtures_match_transport_shapes_and_provenance() -> None:
    pages = json.loads((ROOT / "tests/fixtures/notion/recorded_pages.json").read_text(encoding="utf-8"))
    issues = json.loads((ROOT / "tests/fixtures/linear/recorded_issues.json").read_text(encoding="utf-8"))
    assert pages["schema"] == "notion.recorded.fixture.v1"
    assert issues["schema"] == "linear.recorded.fixture.v1"
    with FakeNotion() as notion, FakeLinear() as linear:
        notion_transport = NotionHttpTransport(notion.base_url, token="tok")
        linear_transport = LinearHttpTransport(linear.base_url, token="tok")
        for entry in pages["pages"]:
            props = entry["properties"]
            notion_transport.create_or_return(
                idempotency_key=props["provenance"],
                fake_id=entry["id"],
                body={"title": props["title"], "body": props["body"], "provenance": props["provenance"]},
            )
            stored = notion.page(entry["id"])
            assert stored is not None
            assert stored["properties"]["provenance"] == props["provenance"]
        for entry in issues["issues"]:
            fields = entry["fields"]
            linear_transport.create_or_return(
                idempotency_key=fields["provenance"],
                fake_id=entry["id"],
                body={"title": fields["title"], "body": fields["body"], "provenance": fields["provenance"]},
            )
            stored = linear.issue(entry["id"])
            assert stored is not None
            assert stored["fields"]["provenance"] == fields["provenance"]
    notion_phases = {p["properties"]["provenance"] for p in pages["pages"]}
    linear_phases = {i["fields"]["provenance"] for i in issues["issues"]}
    assert "phase:PH-101" in notion_phases
    assert any(prov.startswith("phase:PH-101:step:") for prov in linear_phases)
