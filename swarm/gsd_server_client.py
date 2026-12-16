"""Stdlib HTTP client for `gsd-server` (the Rust chat-thread pool front end).

The Python scheduler stays the default engine; this client is the opt-in door to the multithreaded server. It is
localhost-only by construction (a non-loopback host is refused, since the server's accept-all budget is only safe
behind loopback + bearer auth), sends the bearer token on every call but `/health`, and maps the server's HTTP
statuses onto the swarm error taxonomy so callers can tell "full, retry" from "refused".

    client = GsdServerClient.from_env()      # GSD_SERVER_URL (default http://127.0.0.1:7878), GSD_SERVER_TOKEN
    client.open_thread("t1", "coder")
    client.submit("t1", msg_id="m1", session_id="s1", payload="...")
    outcome = client.wait_result("t1", "m1", timeout_s=30)
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

from .errors import ErrorCode, SwarmError

__all__ = ["GsdServerClient", "Outcome"]

DEFAULT_URL = "http://127.0.0.1:7878"
MAX_RESPONSE_BYTES = 1 << 20


@dataclass(frozen=True)
class Outcome:
    """Terminal result of one message: `ok` carries `payload`; `failed` carries the pool's error text."""

    kind: Literal["ok", "failed", "cancelled"]
    payload: str = ""
    error: str = ""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the loopback check covers only the original host."""

    def _reject(self, req: Any, fp: Any, code: int, msg: str, headers: Any, *args: Any, **kwargs: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


class GsdServerClient:
    def __init__(self, base_url: str = DEFAULT_URL, token: str | None = None, *, timeout_s: float = 10.0) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "http" or not parsed.hostname or not _is_loopback(parsed.hostname):
            raise SwarmError(ErrorCode.E_POLICY, f"gsd-server is loopback-only; refusing {base_url!r}")
        if not token:
            raise SwarmError(ErrorCode.E_POLICY, "GSD_SERVER_TOKEN is required: the server fails closed without bearer auth")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise SwarmError(ErrorCode.E_INPUT, "timeout_s must be positive")
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> GsdServerClient:
        source = env if env is not None else dict(os.environ)
        return cls(source.get("GSD_SERVER_URL", DEFAULT_URL), source.get("GSD_SERVER_TOKEN"))

    # -- transport ---------------------------------------------------------------------------------------------------

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, *, auth: bool = True) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", "Bearer " + self._token)
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:  # noqa: S310 - loopback http only, checked in __init__
                status, raw = resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            except (http.client.HTTPException, ValueError, TimeoutError, OSError) as read_exc:
                raise SwarmError(ErrorCode.E_DEP, f"gsd-server unreachable: {read_exc}") from read_exc
        except (urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError, OSError) as exc:
            raise SwarmError(ErrorCode.E_DEP, f"gsd-server unreachable: {exc}") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server response exceeds 1 MiB")
        try:
            return status, (json.loads(raw) if raw else None)
        except ValueError as exc:
            raise SwarmError(ErrorCode.E_CONTRACT, f"gsd-server returned non-JSON ({status})") from exc

    @staticmethod
    def _raise_for(status: int, body: Any, what: str) -> None:
        message = body.get("error") if isinstance(body, dict) else None
        detail = f"{what}: HTTP {status}" + (f" ({message})" if message else "")
        if status == 401:
            raise SwarmError(ErrorCode.E_POLICY, detail)
        if status in (429, 503):
            raise SwarmError(ErrorCode.E_CAPACITY, detail)
        if status == 504:
            raise SwarmError(ErrorCode.E_TIMEOUT, detail)
        if status in (400, 404, 409):
            raise SwarmError(ErrorCode.E_INPUT, detail)
        raise SwarmError(ErrorCode.E_DEP, detail)

    # -- routes ------------------------------------------------------------------------------------------------------

    def health(self) -> bool:
        status, body = self._request("GET", "/health", auth=False)
        return status == 200 and isinstance(body, dict) and body.get("status") == "ok"

    def metrics(self) -> dict[str, int]:
        status, body = self._request("GET", "/v1/metrics")
        if status != 200:
            self._raise_for(status, body, "metrics")
        if not isinstance(body, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server metrics has non-dict body")
        if any(type(v) is not int for v in body.values()):
            raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server metrics has non-integer values")
        return dict(body)

    def open_thread(self, thread_id: str, subagent_type: str) -> None:
        status, body = self._request("POST", "/threads", {"id": thread_id, "subagent_type": subagent_type})
        if status != 201:
            self._raise_for(status, body, f"open thread {thread_id}")

    def submit(self, thread_id: str, *, msg_id: str, session_id: str, payload: str) -> str:
        """Returns the server's outcome name (`Enqueued` or `AlreadyAccepted`)."""
        status, body = self._request(
            "POST",
            f"/threads/{urllib.parse.quote(thread_id, safe='')}/messages",
            {"msg_id": msg_id, "session_id": session_id, "payload": payload},
        )
        if status not in (200, 202):
            self._raise_for(status, body, f"submit {thread_id}/{msg_id}")
        if not isinstance(body, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"submit {thread_id}/{msg_id} has non-dict body")
        outcome = body.get("outcome")
        if not isinstance(outcome, str) or not outcome:
            raise SwarmError(ErrorCode.E_CONTRACT, f"submit {thread_id}/{msg_id} response has no string outcome")
        return outcome

    def result(self, thread_id: str, msg_id: str) -> Outcome | None:
        """One poll: the terminal Outcome, or None while pending."""
        status, body = self._request(
            "GET",
            f"/threads/{urllib.parse.quote(thread_id, safe='')}/messages/{urllib.parse.quote(msg_id, safe='')}/result",
        )
        if status == 202:
            return None
        if status != 200:
            self._raise_for(status, body, f"result {thread_id}/{msg_id}")
        if not isinstance(body, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"result {thread_id}/{msg_id} has non-dict body")
        if "payload" in body:
            if not isinstance(body["payload"], str):
                raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server result payload is not a string")
            return Outcome("ok", payload=body["payload"])
        if "failed" in body:
            if not isinstance(body["failed"], str):
                raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server result failed is not a string")
            return Outcome("failed", error=body["failed"])
        if body.get("cancelled"):
            return Outcome("cancelled")
        raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server result has no payload, failed or cancelled member")

    def wait_result(self, thread_id: str, msg_id: str, *, timeout_s: float = 30.0, poll_s: float = 0.05) -> Outcome:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise SwarmError(ErrorCode.E_INPUT, "timeout_s must be positive")
        if not math.isfinite(poll_s) or poll_s <= 0:
            raise SwarmError(ErrorCode.E_INPUT, "poll_s must be positive")
        deadline = time.monotonic() + timeout_s
        while True:
            outcome = self.result(thread_id, msg_id)
            if outcome is not None:
                return outcome
            if time.monotonic() >= deadline:
                raise SwarmError(ErrorCode.E_TIMEOUT, f"result {thread_id}/{msg_id} still pending after {timeout_s}s")
            time.sleep(min(poll_s, deadline - time.monotonic()))

    def cancel_thread(self, thread_id: str) -> dict[str, int]:
        """Cancels a thread; returns how many queued messages were removed and in-flight ones signalled."""
        status, body = self._request("DELETE", f"/threads/{urllib.parse.quote(thread_id, safe='')}")
        if status != 200:
            self._raise_for(status, body, f"cancel {thread_id}")
        if not isinstance(body, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"cancel {thread_id} has non-dict body")
        if "removed" not in body or "signalled" not in body:
            raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server cancel response missing removed/signalled members")
        removed, signalled = body["removed"], body["signalled"]
        if not isinstance(removed, list) or not isinstance(signalled, list):
            raise SwarmError(ErrorCode.E_CONTRACT, "gsd-server cancel response has non-list members")
        return {"removed": len(removed), "signalled": len(signalled)}
