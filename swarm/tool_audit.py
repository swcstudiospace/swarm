"""Tool invocation audit (Wave 13/22 capability manifest): one redacted record per call.

Every invocation records correlation id, project, worker, tool, duration, outcome and a redacted
payload summary. Tokens/secrets never reach the audit log: sensitive key names are replaced and
explicit secret values are redacted. Unregistered or unavailable tools fail fast naming the gap.
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Literal, Mapping

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError

__all__ = [
    "AuditLog",
    "AuditedCall",
    "ToolInvocation",
    "redact_payload",
    "resolve_tool",
]

_SENSITIVE_MARKERS = ("token", "secret", "password", "authorization", "api_key", "apikey", "api-key", "cookie")
_OUTCOMES = frozenset({"success", "failure", "refused", "timeout"})


def _sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_MARKERS)


def redact_payload(payload: Any, secrets: Iterable[str] = ()) -> Any:
    """Recursively redacts sensitive keys and secret substrings in a payload value."""
    secret_list = [s for s in secrets if isinstance(s, str) and s]

    def scrub(text: str) -> str:
        result = text
        for secret in sorted(secret_list, key=len, reverse=True):
            result = result.replace(secret, "[redacted]")
        return result[:200]

    def walk(value: Any, depth: int) -> Any:
        if depth > 6:
            return "[truncated]"
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for key in sorted(value, key=lambda k: str(k)):
                raw_value = value.get(key)
                raw_key = str(key)
                clean_key = scrub(raw_key)
                if _sensitive_key(raw_key):
                    out[clean_key] = "[redacted]"
                else:
                    out[clean_key] = walk(raw_value, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            return [walk(item, depth + 1) for item in value]
        if isinstance(value, str):
            return scrub(value)
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return scrub(str(value))

    return walk(payload, 0)


@dataclass(frozen=True)
class ToolInvocation:
    """One audit record for a tool invocation."""

    correlation_id: str
    project: str
    worker: str
    tool: str
    duration_ms: float
    outcome: str
    payload: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class AuditLog:
    """Append-only JSONL audit log of tool invocations (atomic per record under a lock)."""

    def __init__(self, path: Path, *, secrets: Iterable[str] = ()) -> None:
        self._path = path
        self._secrets = list(secrets)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def _lines(self) -> list[str]:
        if not self._path.exists():
            return []
        raw = self._path.read_text(encoding="utf-8")
        if not raw.strip():
            return []
        return [line for line in raw.splitlines() if line.strip()]

    def record(self, invocation: ToolInvocation, *, secrets: Iterable[str] | None = None) -> ToolInvocation:
        for field_name in ("correlation_id", "project", "worker", "tool"):
            value = getattr(invocation, field_name)
            if not isinstance(value, str) or not value.strip():
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"audit field {field_name} must be a non-empty string",
                    field=field_name,
                )
        if invocation.outcome not in _OUTCOMES:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"audit outcome must be one of {sorted(_OUTCOMES)}",
                field="outcome",
            )
        if (
            isinstance(invocation.duration_ms, bool)
            or not isinstance(invocation.duration_ms, (int, float))
            or not math.isfinite(invocation.duration_ms)
            or not (invocation.duration_ms >= 0)
        ):
            raise SwarmError(ErrorCode.E_INPUT, "duration_ms must be a finite number >= 0", field="duration_ms")
        redacted: Any = redact_payload(invocation.payload, self._secrets if secrets is None else secrets)
        cleaned_payload: dict[str, Any]
        if isinstance(redacted, dict):
            cleaned_payload = {str(k): v for k, v in redacted.items()}
        else:
            cleaned_payload = {"value": redacted}
        cleaned = ToolInvocation(
            correlation_id=invocation.correlation_id,
            project=invocation.project,
            worker=invocation.worker,
            tool=invocation.tool,
            duration_ms=float(invocation.duration_ms),
            outcome=invocation.outcome,
            payload=cleaned_payload,
        )
        line = json.dumps(cleaned.as_dict(), sort_keys=True)
        with self._lock:
            lines = self._lines()
            lines.append(line)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(self._path, "\n".join(lines) + "\n")
        return cleaned

    def records(self) -> list[ToolInvocation]:
        with self._lock:
            lines = self._lines()
        out: list[ToolInvocation] = []
        for index, line in enumerate(lines):
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SwarmError(
                    ErrorCode.E_INTERNAL, f"corrupt audit log line {index + 1}: {exc}"
                ) from exc
            if not isinstance(raw, dict):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt audit log line {index + 1}")
            raw_payload: Any = raw.get("payload")
            payload_map: dict[str, Any]
            if isinstance(raw_payload, dict):
                payload_map = {str(k): v for k, v in raw_payload.items()}
            else:
                payload_map = {}
            out.append(
                ToolInvocation(
                    correlation_id=str(raw.get("correlation_id", "")),
                    project=str(raw.get("project", "")),
                    worker=str(raw.get("worker", "")),
                    tool=str(raw.get("tool", "")),
                    duration_ms=float(raw.get("duration_ms", 0.0)),
                    outcome=str(raw.get("outcome", "")),
                    payload=payload_map,
                )
            )
        return out


class AuditedCall:
    """Context manager: runs a tool call, records duration/outcome with redacted payload."""

    def __init__(
        self,
        log: AuditLog,
        *,
        correlation_id: str,
        project: str,
        worker: str,
        tool: str,
        payload: Mapping[str, Any] | None = None,
        secrets: Iterable[str] = (),
    ) -> None:
        self._log = log
        self._correlation_id = correlation_id
        self._project = project
        self._worker = worker
        self._tool = tool
        self._payload = dict(payload or {})
        self._secrets = list(secrets)
        self._started = 0.0
        self.record: ToolInvocation | None = None

    def __enter__(self) -> AuditedCall:
        self._started = time.monotonic()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> Literal[False]:
        duration_ms = max(0.0, (time.monotonic() - self._started) * 1000.0)
        outcome = "success"
        if exc is not None:
            if isinstance(exc, SwarmError):
                if exc.code is ErrorCode.E_TIMEOUT:
                    outcome = "timeout"
                elif exc.code in {
                    ErrorCode.E_POLICY,
                    ErrorCode.E_CAPACITY,
                    ErrorCode.E_INPUT,
                    ErrorCode.E_CONTRACT,
                }:
                    outcome = "refused"
                else:
                    outcome = "failure"
            else:
                outcome = "failure"
        redacted = redact_payload(self._payload, self._secrets)
        self.record = self._log.record(
            ToolInvocation(
                correlation_id=self._correlation_id,
                project=self._project,
                worker=self._worker,
                tool=self._tool,
                duration_ms=duration_ms,
                outcome=outcome,
                payload=redacted if isinstance(redacted, dict) else {"value": redacted},
            ),
            secrets=self._secrets,
        )
        return False


def resolve_tool(
    manifest: Mapping[str, Any],
    tool_name: str,
    *,
    available: Iterable[str] | None = None,
    caller_scopes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Looks up a tool; fails fast on unknown/unavailable and, when
    ``caller_scopes`` is given, when none of the caller's scopes is in the
    entry's ``permitted_callers`` (the catalog's ``required_scopes``)."""
    tools = manifest.get("tools")
    if not isinstance(tools, list):
        raise SwarmError(ErrorCode.E_CONTRACT, "capability manifest has no tools list")
    entry: dict[str, Any] | None = None
    for candidate in tools:
        if isinstance(candidate, dict) and candidate.get("name") == tool_name:
            entry = candidate
            break
    if entry is None:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"tool {tool_name!r} is not registered in the capability manifest (missing capability)",
            tool=tool_name,
            missing_capability=tool_name,
        )
    layers = entry.get("serving_layers")
    if not isinstance(layers, list) or not layers:
        raise SwarmError(
            ErrorCode.E_DEP,
            f"tool {tool_name!r} has no serving layer (missing capability)",
            tool=tool_name,
            missing_capability=tool_name,
        )
    if caller_scopes is not None:
        permitted = entry.get("permitted_callers")
        allowed = (
            {item for item in permitted if isinstance(item, str)}
            if isinstance(permitted, list)
            else set()
        )
        given = {item for item in caller_scopes if isinstance(item, str)}
        if not allowed or not (given & allowed):
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"tool {tool_name!r} requires caller scope in {sorted(allowed)} (missing capability)",
                tool=tool_name,
                missing_capability=tool_name,
            )
    if available is not None and tool_name not in set(available):
        raise SwarmError(
            ErrorCode.E_DEP,
            f"tool {tool_name!r} is registered but unavailable at runtime",
            tool=tool_name,
            missing_capability=tool_name,
        )
    return dict(entry)
