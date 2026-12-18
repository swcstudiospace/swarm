"""Tracker sync: fixture upserts, zero duplicates, conflict never overwrites, resilience, secret hygiene."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from swarm.bulkhead import BulkheadRegistry
from swarm.circuit_breaker import CircuitBreaker
from swarm.errors import ErrorCode, SwarmError
from swarm.fake_tracker import FakeTrackerAdapter
from swarm.phase_content import extract_phase_content
from swarm.tracker_sync import SyncState, TrackerSync, content_fingerprint, redact

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "sync" / "planning"


class RecordingLiveTransport:
    """A transport that must never be called: live writes are blocked until HITL-06 is answered."""

    base_url = "https://api.linear.app"

    def __init__(self) -> None:
        self.calls = 0

    def get(self, fake_id: str) -> dict[str, Any] | None:
        self.calls += 1
        raise AssertionError("live transport get must not be called")

    def create_or_return(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        raise AssertionError("live transport write must not be called")

    def update(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        raise AssertionError("live transport update must not be called")


class FlakyTransport:
    """Fixture adapter wrapper injecting transient (429/5xx) errors before delegating."""

    base_url = "fake://linear"

    def __init__(self, adapter: FakeTrackerAdapter, fail_codes: list[int]) -> None:
        self.adapter = adapter
        self.fail_codes = list(fail_codes)
        self.writes = 0

    def get(self, fake_id: str) -> dict[str, Any] | None:
        return self.adapter.get(fake_id)

    def create_or_return(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.fail_codes:
            code = self.fail_codes.pop(0)
            raise SwarmError(ErrorCode.E_CAPACITY if code == 429 else ErrorCode.E_DEP, f"injected {code}")
        self.writes += 1
        return self.adapter.create_or_return(idempotency_key=idempotency_key, fake_id=fake_id, body=body)

    def update(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.fail_codes:
            code = self.fail_codes.pop(0)
            raise SwarmError(ErrorCode.E_CAPACITY if code == 429 else ErrorCode.E_DEP, f"injected {code}")
        self.writes += 1
        return self.adapter.update(idempotency_key=idempotency_key, fake_id=fake_id, body=body)


class SecretLeakingTransport:
    base_url = "fake://linear"

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.calls = 0

    def get(self, fake_id: str) -> dict[str, Any] | None:
        return None

    def create_or_return(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        raise SwarmError(ErrorCode.E_INPUT, f"auth failed for token {self.secret}")

    def update(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.create_or_return(idempotency_key=idempotency_key, fake_id=fake_id, body=body)


def _sync(adapter: Any, tmp_path: Path, *, snapshot=None, circuit=None, bulkheads=None) -> TrackerSync:
    return TrackerSync(
        snapshot or extract_phase_content(FIXTURE),
        state_path=tmp_path / "state.json",
        mapping_path=tmp_path / "mapping.json",
        tracker=adapter,
        circuit=circuit,
        bulkhead_registry=bulkheads,
    )


def test_first_sync_creates_one_parent_per_phase_and_sub_pers_step_with_zero_replays(tmp_path: Path) -> None:
    adapter = FakeTrackerAdapter("fake://linear")
    report = _sync(adapter, tmp_path).sync(now="2026-12-17T00:00:00Z")
    assert report.blocked_on_hitl06 is False
    assert report.conflicts == []
    assert report.counts["synced"] == 7  # 2 parents + 5 steps
    assert report.counts["pending"] == 0
    records = adapter.list_all()
    assert len(records) == 7
    assert adapter.deliveries == 7
    mapping = json.loads((tmp_path / "mapping.json").read_text(encoding="utf-8"))
    assert len(mapping["external"]) == 7
    assert "phase:PH-101" in mapping["external"]
    assert "phase:PH-101:step:PH-101.s1" in mapping["external"]

    # Re-run (fresh instance from persisted files): zero writes, zero duplicates.
    again = _sync(adapter, tmp_path).sync(now="2026-12-17T00:01:00Z")
    assert again.counts["synced"] == 7
    assert adapter.deliveries == 7
    assert len(adapter.list_all()) == 7


def test_remote_human_edit_becomes_conflict_and_is_never_overwritten(tmp_path: Path) -> None:
    adapter = FakeTrackerAdapter("fake://linear")
    _sync(adapter, tmp_path).sync(now="2026-12-17T00:00:00Z")
    mapping = json.loads((tmp_path / "mapping.json").read_text(encoding="utf-8"))["external"]
    remote_id = mapping["phase:PH-101"]["remote_id"]
    adapter.update(
        idempotency_key="human-edit",
        fake_id=remote_id,
        body={"title": "Human edited title", "body": "changed by human"},
    )
    report = _sync(adapter, tmp_path).sync(now="2026-12-17T00:02:00Z")
    assert "phase:PH-101" in report.conflicts
    by_id = {record.external_id: record for record in report.records}
    assert by_id["phase:PH-101"].state is SyncState.CONFLICT
    assert "refusing to overwrite" in (by_id["phase:PH-101"].error or "")
    assert by_id["phase:PH-102"].state is SyncState.SYNCED
    # Remote still holds the human's text.
    remote = adapter.get(remote_id)
    assert remote is not None
    assert remote["body"]["title"] == "Human edited title"


def test_local_edit_updates_remote_and_syncs(tmp_path: Path) -> None:
    planning = tmp_path / "planning"
    shutil.copytree(FIXTURE, planning)
    adapter = FakeTrackerAdapter("fake://linear")
    first = _sync(adapter, tmp_path, snapshot=extract_phase_content(planning)).sync(now="2026-12-17T00:00:00Z")
    assert first.counts["synced"] == 7
    deliveries_before = adapter.deliveries

    plan = planning / "phases" / "PH-102-beta" / "PLAN.md"
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("keep pending records", "keep PENDING records across restarts"),
        encoding="utf-8",
    )
    second = _sync(adapter, tmp_path, snapshot=extract_phase_content(planning)).sync(now="2026-12-17T00:03:00Z")
    assert second.counts["synced"] == 7
    assert second.conflicts == []
    assert adapter.deliveries == deliveries_before + 1  # only the edited step was updated
    mapping = json.loads((tmp_path / "mapping.json").read_text(encoding="utf-8"))["external"]
    remote_id = mapping["phase:PH-102:step:PH-102.s3"]["remote_id"]
    remote = adapter.get(remote_id)
    assert remote is not None
    assert "PENDING records across restarts" in remote["body"]["body"]


def test_transient_429_5xx_opens_circuit_pending_survives_restart_and_retries(tmp_path: Path) -> None:
    adapter = FakeTrackerAdapter("fake://linear")
    transport = FlakyTransport(adapter, [429, 500])
    circuit = CircuitBreaker(failure_threshold=2, cooldown_s=60.0, use_native=False)
    bulkheads = BulkheadRegistry()
    bulkheads.configure("tracker", 4)
    first = _sync(transport, tmp_path, circuit=circuit, bulkheads=bulkheads).sync(now="2026-12-17T00:00:00Z")
    assert first.counts["pending"] == 7
    assert first.counts["synced"] == 0
    assert circuit.state("tracker") == "open"
    assert adapter.deliveries == 0  # both failures happened before the adapter
    assert any("circuit open" in (r.error or "") for r in first.records)
    assert (tmp_path / "state.json").exists()

    # Restart from persisted files while the circuit is open: still PENDING, no writes.
    reopened = _sync(transport, tmp_path, circuit=circuit, bulkheads=bulkheads)
    still = reopened.sync(now="2026-12-17T00:01:00Z")
    assert still.counts["pending"] == 7
    assert adapter.deliveries == 0

    # Reset the breaker and retry: everything syncs, idempotently.
    circuit.reset("tracker")
    recovered = _sync(transport, tmp_path, circuit=circuit, bulkheads=bulkheads).sync(now="2026-12-17T00:02:00Z")
    assert recovered.counts["synced"] == 7
    assert recovered.counts["pending"] == 0
    assert len(adapter.list_all()) == 7
    assert transport.writes == 7


def test_live_transport_is_blocked_with_zero_calls(tmp_path: Path) -> None:
    live = RecordingLiveTransport()
    report = _sync(live, tmp_path).sync(now="2026-12-17T00:00:00Z")
    assert report.blocked_on_hitl06 is True
    assert report.counts["skipped_unavailable"] == 7
    assert live.calls == 0
    assert all("HITL-06" in (record.error or "") for record in report.records)
    persisted = (tmp_path / "state.json").read_text(encoding="utf-8")
    assert "HITL-06" in persisted


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    adapter = FakeTrackerAdapter("fake://linear")
    report = _sync(adapter, tmp_path).sync(now="2026-12-17T00:00:00Z", dry_run=True)
    assert report.counts["pending"] == 7
    assert adapter.deliveries == 0
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "mapping.json").exists()


def test_corrupt_state_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        _sync(FakeTrackerAdapter("fake://linear"), tmp_path)
    assert excinfo.value.code is ErrorCode.E_INTERNAL


class ReadFailingTransport:
    """Fixture transport whose reads always fail with a non-retryable error."""

    base_url = "fake://linear"

    def get(self, fake_id: str) -> dict[str, Any] | None:
        raise SwarmError(ErrorCode.E_INPUT, "bad read")

    def create_or_return(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("write must not be attempted after a failed read")

    def update(self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("write must not be attempted after a failed read")


def test_non_retryable_read_failure_is_neutral_on_circuit(tmp_path: Path) -> None:
    circuit = CircuitBreaker(failure_threshold=2, cooldown_s=60.0, use_native=False)
    circuit.record_failure("tracker")
    report = _sync(ReadFailingTransport(), tmp_path, circuit=circuit).sync(now="2026-12-17T00:00:00Z")
    assert report.counts["failed"] == 7
    snap = circuit.snapshot("tracker")
    assert snap["failures_total"] == 1  # non-retryable read left the counter untouched
    assert snap["successes_total"] == 0  # and did not reset it via a success record
    assert circuit.state("tracker") == "closed"


def test_secret_hygiene_redacts_token_from_state_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = "sentinel-tracker-token-123"
    monkeypatch.setenv("SWARM_TRACKER_TOKEN", sentinel)
    transport = SecretLeakingTransport(sentinel)
    report = _sync(transport, tmp_path).sync(now="2026-12-17T00:00:00Z")
    assert report.counts["failed"] == 7
    for record in report.records:
        assert "[redacted]" in (record.error or "")
        assert sentinel not in (record.error or "")
    for name in ("state.json", "mapping.json"):
        path = tmp_path / name
        if path.exists():
            assert sentinel not in path.read_text(encoding="utf-8")
    assert redact(f"token {sentinel} leaked", [sentinel]) == "token [redacted] leaked"
    assert content_fingerprint("t", "b") != content_fingerprint("t", "b2")
