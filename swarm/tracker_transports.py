"""Fixture-only HTTP tracker transports for Notion pages and Linear issues.

Both transports speak JSON over loopback HTTP to the offline fakes in `swarm.external_fakes` (or
any loopback stub). Tokens come from the environment (`SWARM_NOTION_TOKEN`, `SWARM_LINEAR_TOKEN`)
or an explicit argument, travel only in the Authorization header, and are redacted from every
error string. Each transport sets `fixture_only = True`, so `TrackerSync` admits it in fixture
mode; a non-loopback base URL is refused with `E-POLICY` (HITL-06 default: read-only fixture
sync; live writes need explicit approval).
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .errors import ErrorCode, SwarmError

__all__ = [
    "HttpTrackerTransport",
    "LinearHttpTransport",
    "NotionHttpTransport",
    "is_loopback_base",
]


def is_loopback_base(base_url: str) -> bool:
    """True for an explicit http loopback base URL with a port."""
    try:
        parsed = urllib.parse.urlsplit(base_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"} and bool(port)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


class HttpTrackerTransport:
    """Base loopback HTTP transport with bearer-token auth and secret redaction."""

    fixture_only = True
    backend = "tracker"
    base_url = "fake://tracker"
    token_env = ""
    _collection = ""
    _field_key = "fields"

    def __init__(
        self,
        http_base: str,
        *,
        token: str | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        cleaned = (http_base or "").strip().rstrip("/")
        if not is_loopback_base(cleaned):
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"{self.backend} fixture transport must target a loopback http base, got {cleaned!r}; live writes remain blocked (HITL-06)",
                base=cleaned,
            )
        self._http_base = cleaned
        env_token = os.environ.get(self.token_env, "") if self.token_env else ""
        self._token = (token if token is not None else env_token).strip()
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or timeout_s <= 0
        ):
            raise SwarmError(ErrorCode.E_INPUT, "timeout_s must be a positive number", field="timeout_s")
        self._timeout_s = float(timeout_s)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )
        self.requests: list[tuple[str, str]] = []

    def _redact(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "[redacted]")
        return text

    def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(self._http_base + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        try:
            with self._opener.open(request, timeout=self._timeout_s) as response:
                status = int(response.status)
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            raw = exc.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            raise SwarmError(
                ErrorCode.E_DEP, self._redact(f"{self.backend} transport unreachable: {exc}")
            ) from exc
        self.requests.append((method, path))
        try:
            body: Any = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            body = {"raw": raw[:200]}
        return status, body

    def _check_status(self, status: int, what: str) -> None:
        if status == 429:
            raise SwarmError(
                ErrorCode.E_CAPACITY, self._redact(f"{self.backend} {what}: HTTP 429 rate limited")
            )
        if status >= 500:
            raise SwarmError(ErrorCode.E_DEP, self._redact(f"{self.backend} {what}: HTTP {status}"))
        if status in (401, 403):
            raise SwarmError(
                ErrorCode.E_POLICY, self._redact(f"{self.backend} {what}: HTTP {status} unauthorized")
            )
        raise SwarmError(ErrorCode.E_INPUT, self._redact(f"{self.backend} {what}: HTTP {status}"))

    def _record_path(self, fake_id: str) -> str:
        return f"{self._collection}/{urllib.parse.quote(fake_id, safe='')}"

    def _fields(self, body: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        provenance = str(body.get("provenance") or idempotency_key)
        return {
            "title": str(body.get("title", "")),
            "body": str(body.get("body", "")),
            "provenance": provenance,
            "idempotency_key": idempotency_key,
        }

    def _normalize(self, fake_id: str, record: Any) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise SwarmError(
                ErrorCode.E_CONTRACT, f"{self.backend} returned a non-object record for {fake_id}"
            )
        fields = record.get(self._field_key)
        if not isinstance(fields, dict):
            fields = {}
        return {
            "fake_id": fake_id,
            "body": {
                "title": str(fields.get("title", "")),
                "body": str(fields.get("body", "")),
                "provenance": str(fields.get("provenance", "")),
            },
            "idempotency_key": str(fields.get("idempotency_key", "")),
        }

    def get(self, fake_id: str) -> dict[str, Any] | None:
        status, body = self._request("GET", self._record_path(fake_id))
        if status == 404:
            return None
        if status != 200:
            self._check_status(status, f"get {fake_id}")
        return self._normalize(fake_id, body)

    def create_or_return(
        self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {"id": fake_id, self._field_key: self._fields(body, idempotency_key)}
        status, response = self._request("POST", self._collection, payload)
        if status == 409:
            existing = self.get(fake_id)
            if existing is None:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    self._redact(f"{self.backend} reported 409 for missing record {fake_id}"),
                )
            return {**existing, "deduped": True}
        if status != 201:
            self._check_status(status, f"create {fake_id}")
        return self._normalize(fake_id, response)

    def update(
        self, *, idempotency_key: str, fake_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {self._field_key: self._fields(body, idempotency_key)}
        status, response = self._request("PATCH", self._record_path(fake_id), payload)
        if status != 200:
            self._check_status(status, f"update {fake_id}")
        return self._normalize(fake_id, response)


class NotionHttpTransport(HttpTrackerTransport):
    """Notion pages (`POST /v1/pages`, `GET|PATCH /v1/pages/:id`) over loopback HTTP."""

    backend = "notion"
    base_url = "fake://notion"
    token_env = "SWARM_NOTION_TOKEN"
    _collection = "/v1/pages"
    _field_key = "properties"


class LinearHttpTransport(HttpTrackerTransport):
    """Linear issues (`POST /v1/issues`, `GET|PATCH /v1/issues/:id`) over loopback HTTP."""

    backend = "linear"
    base_url = "fake://linear"
    token_env = "SWARM_LINEAR_TOKEN"
    _collection = "/v1/issues"
    _field_key = "fields"
