"""Tool audit: redacted invocation records, outcome mapping and fail-fast unknown tools."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.capability_manifest import build_capability_manifest
from swarm.errors import ErrorCode, SwarmError
from swarm.tool_audit import AuditLog, AuditedCall, ToolInvocation, redact_payload, resolve_tool

ROOT = Path(__file__).resolve().parents[1]


def test_redact_payload_removes_sensitive_keys_and_secret_values() -> None:
    payload = {
        "task": "deploy",
        "token": "tok-abc",
        "nested": {"Authorization": "Bearer x", "note": "uses sentinel-123 here"},
        "items": [{"password": "p"}, "seen sentinel-123"],
        "count": 3,
        "flag": True,
        "none": None,
    }
    redacted = redact_payload(payload, ["sentinel-123"])
    assert redacted["task"] == "deploy"
    assert redacted["token"] == "[redacted]"
    assert redacted["nested"]["Authorization"] == "[redacted]"
    assert redacted["nested"]["note"] == "uses [redacted] here"
    assert redacted["items"][0]["password"] == "[redacted]"
    assert redacted["items"][1] == "seen [redacted]"
    assert redacted["count"] == 3 and redacted["flag"] is True and redacted["none"] is None
    deep: object = "leaf"
    for _ in range(10):
        deep = {"k": deep}
    assert "[truncated]" in str(redact_payload(deep))


def test_redact_payload_recognizes_hyphenated_api_key_names() -> None:
    redacted = redact_payload(
        {"api-key": "one", "x-api-key": "two", "API-KEY": "three", "task": "deploy"}
    )
    assert redacted["api-key"] == "[redacted]"
    assert redacted["x-api-key"] == "[redacted]"
    assert redacted["API-KEY"] == "[redacted]"
    assert redacted["task"] == "deploy"


def test_audit_log_records_invocations_with_redaction_and_persists(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    secret = "sk-live-sentinel"
    with AuditedCall(
        log,
        correlation_id="corr-1",
        project="alpha",
        worker="w-1",
        tool="orch_registry_ping",
        payload={"token": secret, "prompt": f"call with {secret}"},
        secrets=[secret],
    ) as call:
        pass
    assert call.record is not None
    assert call.record.outcome == "success"
    assert call.record.duration_ms >= 0
    assert call.record.payload == {"prompt": "call with [redacted]", "token": "[redacted]"}

    with pytest.raises(SwarmError):
        with AuditedCall(
            log, correlation_id="corr-2", project="alpha", worker="w-1", tool="late"
        ):
            raise SwarmError(ErrorCode.E_TIMEOUT, "slow")
    with pytest.raises(SwarmError):
        with AuditedCall(
            log, correlation_id="corr-3", project="beta", worker="w-2", tool="denied"
        ):
            raise SwarmError(ErrorCode.E_POLICY, "denied")
    with pytest.raises(RuntimeError):
        with AuditedCall(
            log, correlation_id="corr-4", project="beta", worker="w-2", tool="crashed"
        ):
            raise RuntimeError("boom")
    records = AuditLog(tmp_path / "audit.jsonl").records()
    assert [r.outcome for r in records] == ["success", "timeout", "refused", "failure"]
    assert [r.correlation_id for r in records] == ["corr-1", "corr-2", "corr-3", "corr-4"]
    assert all(r.duration_ms >= 0 for r in records)
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert secret not in text
    assert '"project": "alpha"' in text


def test_audit_log_record_redacts_secret_values_under_plain_keys(tmp_path: Path) -> None:
    secret = "s3cr3t-value-9"
    log = AuditLog(tmp_path / "audit.jsonl")
    cleaned = log.record(
        ToolInvocation("c1", "p", "w", "t", 1.0, "success", {"note": f"leaked {secret} here"}),
        secrets=[secret],
    )
    assert cleaned.payload == {"note": "leaked [redacted] here"}
    by_default = AuditLog(tmp_path / "audit2.jsonl", secrets=[secret]).record(
        ToolInvocation("c2", "p", "w", "t", 1.0, "success", {"note": secret})
    )
    assert by_default.payload == {"note": "[redacted]"}
    assert secret not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert secret not in (tmp_path / "audit2.jsonl").read_text(encoding="utf-8")


def test_audit_log_rejects_invalid_field_and_corrupt_log(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    with pytest.raises(SwarmError) as excinfo:
        log.record(ToolInvocation("", "p", "w", "t", 1.0, "success", {}))
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError):
        log.record(ToolInvocation("c", "p", "w", "t", 1.0, "bogus", {}))
    (tmp_path / "audit.jsonl").write_text("{not json\n", encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        log.records()
    assert excinfo.value.code is ErrorCode.E_INTERNAL


def test_resolve_tool_fails_fast_naming_missing_capability() -> None:
    manifest = build_capability_manifest(ROOT)
    tools = manifest["tools"]
    assert isinstance(tools, list) and tools
    first = next(tool for tool in tools if isinstance(tool, dict) and tool.get("name"))
    resolved = resolve_tool(manifest, first["name"])
    assert resolved["name"] == first["name"]
    from swarm.capability_scopes import build_tool_scope_catalog

    entry = build_tool_scope_catalog()["tools"][resolved["name"]]
    assert isinstance(entry["required_scopes"], list)
    assert set(entry["limits"]) == {"timeout_s", "idempotency"}
    with pytest.raises(SwarmError) as excinfo:
        resolve_tool(manifest, "ghost_tool_xyz")
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert "missing capability" in str(excinfo.value)
    assert excinfo.value.details["missing_capability"] == "ghost_tool_xyz"
    with pytest.raises(SwarmError) as excinfo:
        resolve_tool(manifest, first["name"], available=[])
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "unavailable" in str(excinfo.value)
