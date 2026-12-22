"""Stdlib HTTP client for the Elixir/Phoenix Swarm control plane (`elixir/swarm_control`).

The control plane is a loopback-only JSON API over a Rustler NIF (`crates/gsd-nif`) that fronts
`gsd-server`'s `ProjectRegistry` and `gsd-pool`'s `ChatPool`. Like the `gsd-server` client this one
refuses a non-loopback host and redirects, caps response size, and maps the server's HTTP statuses
onto the swarm error taxonomy. Bearer auth is required: the Elixir endpoint fails closed
(401 on every `/api` route) when `SWARM_PHOENIX_TOKEN` is unset, so the header is sent whenever a
non-empty token is configured.

    client = PhoenixClient.from_env()          # SWARM_PHOENIX_URL, SWARM_PHOENIX_TOKEN
    if client is not None:
        client.trigger("my-project", payload={"kind": "omp.trigger", "task": "build it"})
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import warnings
from typing import Any

from .control_mutation_guard import ControlMutationGuardError, require_signed_control_mutation
from .errors import ErrorCode, SwarmError

__all__ = ["PhoenixClient", "DEFAULT_URL"]

DEFAULT_URL = "http://127.0.0.1:4041"
MAX_RESPONSE_BYTES = 1 << 20

#: Project names are single path segments: no separators, no `.`/`..` directory tokens.
_PROJECT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
#: Thread, message, session and subagent identifiers are opaque slugs.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_project(project: Any) -> str:
    if not isinstance(project, str) or project in (".", "..") or not _PROJECT_RE.fullmatch(project):
        raise ValueError(f"invalid project name {project!r}")
    return project


def _validate_id(what: str, value: Any) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"invalid {what} {value!r}")
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the loopback check covers only the original host."""

    def _reject(self, req: Any, fp: Any, code: int, msg: str, headers: Any, *args: Any, **kwargs: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


class PhoenixClient:
    """Loopback-only JSON client for the Phoenix multi-project control-plane API."""

    def __init__(self, base_url: str = DEFAULT_URL, *, token: str | None = None, timeout: float = 5.0) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "http" or not parsed.hostname or not _is_loopback(parsed.hostname):
            raise SwarmError(ErrorCode.E_POLICY, f"phoenix control plane is loopback-only; refusing {base_url!r}")
        if not math.isfinite(timeout) or timeout <= 0:
            raise SwarmError(ErrorCode.E_INPUT, "timeout must be positive")
        if token is None:
            token = os.environ.get("SWARM_PHOENIX_TOKEN", "")
        self._base = base_url.rstrip("/")
        self._token = token or ""
        self._timeout = timeout
        self._consumed_mutation_sigs: dict[str, float] = {}
        self._consumed_mutation_lock = threading.Lock()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> PhoenixClient | None:
        """The configured client, or None when `SWARM_PHOENIX_URL` is unset and not enabled.

        `SWARM_PHOENIX_ENABLED=1` enables the default loopback URL without `SWARM_PHOENIX_URL`.
        The token always comes from `SWARM_PHOENIX_TOKEN` of the same mapping (never the host env
        when an explicit mapping is passed).
        """
        source = env if env is not None else dict(os.environ)
        url = (source.get("SWARM_PHOENIX_URL") or "").strip()
        enabled = (source.get("SWARM_PHOENIX_ENABLED") or "").strip() == "1"
        if not url and not enabled:
            return None
        token = (source.get("SWARM_PHOENIX_TOKEN") or "").strip()
        return cls(url or DEFAULT_URL, token=token)

    # -- transport ---------------------------------------------------------------------------------------------------

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, *, auth: bool = True) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth and self._token:
            req.add_header("Authorization", f"Bearer {self._token}")
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:  # noqa: S310 - loopback http only, checked in __init__
                status, raw = resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            except (http.client.HTTPException, ValueError, TimeoutError, OSError) as read_exc:
                raise SwarmError(ErrorCode.E_DEP, f"phoenix control plane unreachable: {read_exc}") from read_exc
        except (urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError, OSError) as exc:
            raise SwarmError(ErrorCode.E_DEP, f"phoenix control plane unreachable: {exc}") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SwarmError(ErrorCode.E_CONTRACT, "phoenix response exceeds 1 MiB")
        try:
            return status, (json.loads(raw) if raw else None)
        except ValueError as exc:
            raise SwarmError(ErrorCode.E_CONTRACT, f"phoenix returned non-JSON ({status})") from exc

    @staticmethod
    def _raise_for(status: int, body: Any, what: str) -> None:
        message = body.get("error") if isinstance(body, dict) else None
        detail = f"{what}: HTTP {status}" + (f" ({message})" if message else "")
        if status in (401, 403):
            raise SwarmError(ErrorCode.E_POLICY, detail)
        if status in (429, 503):
            raise SwarmError(ErrorCode.E_CAPACITY, detail)
        if status == 504:
            raise SwarmError(ErrorCode.E_TIMEOUT, detail)
        if status in (400, 404, 409):
            raise SwarmError(ErrorCode.E_INPUT, detail)
        raise SwarmError(ErrorCode.E_DEP, detail)

    @staticmethod
    def _project_path(project: str) -> str:
        return f"/api/projects/{urllib.parse.quote(_validate_project(project), safe='')}"

    @classmethod
    def _thread_path(cls, project: str, thread_id: str) -> str:
        tid = urllib.parse.quote(_validate_id("thread_id", thread_id), safe="")
        return f"{cls._project_path(project)}/threads/{tid}"

    @staticmethod
    def _dict_body(body: Any, what: str) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"{what} returned a non-object body")
        return body

    # -- routes ------------------------------------------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Liveness (`GET /health`, no auth required)."""
        status, body = self._request("GET", "/health", auth=False)
        if status != 200:
            self._raise_for(status, body, "health")
        return self._dict_body(body, "phoenix health")

    def projects(self) -> list[dict[str, Any]]:
        """Known projects from `GET /api/projects` (`{"projects": [...]}`)."""
        status, body = self._request("GET", "/api/projects")
        if status != 200:
            self._raise_for(status, body, "projects")
        payload = self._dict_body(body, "phoenix projects")
        entries = payload.get("projects")
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise SwarmError(ErrorCode.E_CONTRACT, "phoenix projects response has no list of project objects")
        return entries

    def delete_project(self, name: str) -> bool:
        """Remove a project; the boolean reports whether it existed (`DELETE /api/projects/:project`)."""
        status, body = self._request("DELETE", self._project_path(name))
        if status != 200:
            self._raise_for(status, body, f"delete project {name}")
        payload = self._dict_body(body, "phoenix delete_project")
        removed = payload.get("removed")
        if not isinstance(removed, bool):
            raise SwarmError(ErrorCode.E_CONTRACT, "phoenix delete_project response has no boolean removed member")
        return removed

    def open_thread(self, project: str, thread_id: str, subagent_type: str) -> dict[str, Any]:
        """Open a chat thread on a project (`POST /api/projects/:project/threads`)."""
        tid = _validate_id("thread_id", thread_id)
        subagent = _validate_id("subagent_type", subagent_type)
        status, body = self._request(
            "POST",
            f"{self._project_path(project)}/threads",
            {"id": tid, "subagent_type": subagent},
        )
        if status != 201:
            self._raise_for(status, body, f"open thread {tid}")
        return self._dict_body(body, f"phoenix open_thread {tid}")

    def submit(self, project: str, thread_id: str, msg_id: str, session_id: str, payload: Any) -> dict[str, Any]:
        """Submit a message ticket (`POST /api/projects/:project/threads/:thread/messages`).

        `payload` is a string when the caller already serialised it; any other JSON value is encoded
        to a string, because the control plane's `payload` body member is a string.
        """
        mid = _validate_id("msg_id", msg_id)
        sid = _validate_id("session_id", session_id)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        status, body = self._request(
            "POST",
            f"{self._thread_path(project, thread_id)}/messages",
            {"msg_id": mid, "session_id": sid, "payload": text},
        )
        if status not in (200, 202):
            self._raise_for(status, body, f"submit {thread_id}/{mid}")
        result = self._dict_body(body, f"phoenix submit {thread_id}/{mid}")
        outcome = result.get("outcome")
        if not isinstance(outcome, str) or not outcome:
            raise SwarmError(ErrorCode.E_CONTRACT, "phoenix submit response has no string outcome")
        return result

    def result(self, project: str, thread_id: str, msg_id: str) -> dict[str, Any]:
        """One poll of a message ticket; the body is `{"pending": true}` (202) until terminal."""
        mid = urllib.parse.quote(_validate_id("msg_id", msg_id), safe="")
        status, body = self._request("GET", f"{self._thread_path(project, thread_id)}/messages/{mid}/result")
        if status not in (200, 202):
            self._raise_for(status, body, f"result {thread_id}/{msg_id}")
        return self._dict_body(body, f"phoenix result {thread_id}/{msg_id}")

    def cancel_thread(self, project: str, thread_id: str) -> dict[str, Any]:
        """Delete/cancel a project thread (`DELETE /api/projects/:project/threads/:thread`)."""
        status, body = self._request("DELETE", self._thread_path(project, thread_id))
        if status != 200:
            self._raise_for(status, body, f"cancel thread {thread_id}")
        return self._dict_body(body, f"phoenix cancel_thread {thread_id}")

    def circuit(self, project: str) -> dict[str, Any]:
        """A project's circuit-breaker snapshot (`GET /api/projects/:project/circuit`)."""
        status, body = self._request("GET", f"{self._project_path(project)}/circuit")
        if status != 200:
            self._raise_for(status, body, f"circuit {project}")
        return self._dict_body(body, f"phoenix circuit {project}")

    def _require_mutation(
        self, action: str, project: str, mutation: Any, key: str | bytes | None,
        *, allow_unsigned: bool = False,
    ) -> dict[str, Any] | None:
        """Verify (check-only) the signed entry BEFORE any HTTP; refuse unsigned/tampered/replayed.

        Freshness is enforced here (the guard's default 300s window). The
        signature is NOT consumed here: consumption happens in
        ``_consume_mutation`` only after the server accepts (HTTP 200).
        A transient ``_request`` failure therefore leaves the entry
        retryable through this client instead of burning it client-side
        while the server never saw it. A signature already consumed by a
        prior successful call through this client is refused as
        ``replayed`` before any HTTP. The client set is per-instance /
        in-memory only; the server's file-backed store is authoritative
        (a fresh client or direct POST is still single-use server-side).
        Unsigned mutations are always refused, for every action
        including ``circuit-reset``: ``allow_unsigned`` and env
        ``SWARM_CONTROL_MUTATION_ALLOW_UNSIGNED`` are retained only so
        old call sites fail closed (``missing-signature`` before any
        HTTP) instead of silently resetting a circuit on the bearer
        token alone -- there is no unsigned path at any layer, upgraded
        or not.
        """
        validated_project = _validate_project(project)
        if mutation is None and allow_unsigned:
            # Deprecation path for legacy unsigned callers: honored only
            # as a double opt-in (parameter AND env), never silently.
            # Upgraded servers still refuse server-side; old servers
            # that accept unsigned keep working during migration.
            import os as _os
            if _os.environ.get("SWARM_CONTROL_MUTATION_ALLOW_UNSIGNED", "").strip() == "1":
                warnings.warn(
                    "unsigned control mutation via allow_unsigned is deprecated; "
                    "pass mutation=make_signed_control_mutation(...) with "
                    "SWARM_CONTROL_MUTATION_KEY set",
                    DeprecationWarning, stacklevel=3)
                return None
            warnings.warn(
                "allow_unsigned control mutation refused (missing-signature); "
                "pass mutation=make_signed_control_mutation(...) with "
                "SWARM_CONTROL_MUTATION_KEY set, or set both allow_unsigned "
                "and SWARM_CONTROL_MUTATION_ALLOW_UNSIGNED=1 for the legacy path",
                DeprecationWarning, stacklevel=3)
        verified = require_signed_control_mutation(
            mutation, key=key, expected_action=action, expected_target=validated_project)
        sig = verified.get("sig")
        if isinstance(sig, str):
            # Atomic check-and-reserve under lock: a concurrent call
            # with the same sig through this client is refused as
            # replayed before any HTTP, closing the check-then-add gap.
            # The reservation is released on HTTP failure/non-200 (see
            # _release_mutation) so legitimate retry stays possible;
            # _consume_mutation refreshes its expiry on success.
            with self._consumed_mutation_lock:
                self._prune_consumed_mutation_sigs()
                if sig in self._consumed_mutation_sigs:
                    raise ControlMutationGuardError(
                        ErrorCode.E_POLICY,
                        f"control mutation refused: {action!r}->{validated_project!r}: replayed",
                        action=action, target=validated_project, reason="replayed")
                self._consumed_mutation_sigs[sig] = time.time() + 360.0
        return verified

    def _prune_consumed_mutation_sigs(self) -> None:
        """Drop consumed sigs past their freshness expiry (bounded growth).

        Entries are stored as ``sig -> expiry`` (unix seconds, issued_at
        window plus clock skew); a legacy plain set is treated as empty.
        """
        # Caller must hold _consumed_mutation_lock. A legacy plain set
        # (assigned externally) is migrated, preserving its entries,
        # instead of silently discarding them.
        current = self._consumed_mutation_sigs
        if isinstance(current, (set, frozenset)):
            current = {s: time.time() + 360.0 for s in current}
            self._consumed_mutation_sigs = current
        if isinstance(current, dict):
            cutoff = time.time()
            self._consumed_mutation_sigs = {
                s: e for s, e in current.items() if isinstance(e, (int, float)) and e >= cutoff
            }

    def _release_mutation(self, signed: dict[str, Any] | None) -> None:
        """Drop an in-flight reservation after transport failure or non-200.

        The server may still have consumed the signature if it accepted
        the request before the failure surfaced; releasing locally only
        restores this client's retryability for failures that never
        reached a consuming server (unreachable/flaky transport, or a
        server that released on controller failure).
        """
        if isinstance(signed, dict):
            sig = signed.get("sig")
            if isinstance(sig, str):
                with self._consumed_mutation_lock:
                    self._consumed_mutation_sigs.pop(sig, None)

    def _consume_mutation(self, signed: dict[str, Any] | None) -> None:
        """Mark a signature consumed only after the server accepted it (HTTP 200)."""
        if isinstance(signed, dict):
            sig = signed.get("sig")
            if isinstance(sig, str):
                with self._consumed_mutation_lock:
                    self._prune_consumed_mutation_sigs()
                    current = self._consumed_mutation_sigs
                    if not isinstance(current, dict):
                        current = {s: time.time() + 360.0 for s in current} if isinstance(current, (set, frozenset)) else {}
                        self._consumed_mutation_sigs = current
                    # Retain through the freshness window (300s) plus the 60s
                    # future clock skew; after that the entry is expired anyway.
                    current[sig] = time.time() + 360.0

    def pause_project(
        self, project: str, *, mutation: Any = None, key: str | bytes | None = None,
        allow_unsigned: bool = False,
    ) -> dict[str, Any]:
        """Pause a project (`POST /api/projects/:project/pause`); signed entry required."""
        signed = self._require_mutation("pause", project, mutation, key, allow_unsigned=allow_unsigned)
        try:
            status, body = self._request("POST", f"{self._project_path(project)}/pause", signed)
        except BaseException:
            self._release_mutation(signed)
            raise
        if status != 200:
            self._release_mutation(signed)
            self._raise_for(status, body, f"pause project {project}")
        self._consume_mutation(signed)
        return self._dict_body(body, f"phoenix pause_project {project}")

    def stop_project(
        self, project: str, *, mutation: Any = None, key: str | bytes | None = None,
        allow_unsigned: bool = False,
    ) -> dict[str, Any]:
        """Stop a project (`POST /api/projects/:project/stop`); signed entry required."""
        signed = self._require_mutation("stop", project, mutation, key, allow_unsigned=allow_unsigned)
        try:
            status, body = self._request("POST", f"{self._project_path(project)}/stop", signed)
        except BaseException:
            self._release_mutation(signed)
            raise
        if status != 200:
            self._release_mutation(signed)
            self._raise_for(status, body, f"stop project {project}")
        self._consume_mutation(signed)
        return self._dict_body(body, f"phoenix stop_project {project}")

    def reset_circuit(
        self, project: str, *, mutation: Any = None, key: str | bytes | None = None,
        allow_unsigned: bool = False,
    ) -> bool:
        """Reset a project's circuit breaker (`POST .../circuit/reset`); signed entry required.

        Legacy ``reset_circuit(project)`` callers migrate by passing
        ``mutation=make_signed_control_mutation("circuit-reset", project, ...)``
        (with ``SWARM_CONTROL_MUTATION_KEY`` set). Unsigned resets are
        always refused before any HTTP at every layer: ``allow_unsigned``
        (and env ``SWARM_CONTROL_MUTATION_ALLOW_UNSIGNED``) no longer
        permit a bodyless reset on the bearer token alone.
        """
        signed = self._require_mutation("circuit-reset", project, mutation, key, allow_unsigned=allow_unsigned)
        try:
            status, body = self._request("POST", f"{self._project_path(project)}/circuit/reset", signed)
        except BaseException:
            self._release_mutation(signed)
            raise
        if status != 200:
            self._release_mutation(signed)
            self._raise_for(status, body, f"reset circuit {project}")
        self._consume_mutation(signed)
        payload = self._dict_body(body, f"phoenix reset_circuit {project}")
        reset = payload.get("reset")
        if not isinstance(reset, bool):
            raise SwarmError(ErrorCode.E_CONTRACT, "phoenix circuit reset response has no boolean reset member")
        return reset

    def trigger(
        self,
        project: str,
        *,
        payload: Any,
        session_id: str = "omp",
        thread_id: str = "swarm",
        subagent_type: str = "a01-orchestrator",
        msg_id: str | None = None,
    ) -> dict[str, Any]:
        """Open the thread (tolerating an existing one) and submit one message.

        A `409` on open means the thread is already there, which is the normal path on a second
        trigger; any other non-201 open status raises. Returns the message identity and outcome.
        """
        _validate_project(project)
        tid = _validate_id("thread_id", thread_id)
        subagent = _validate_id("subagent_type", subagent_type)
        sid = _validate_id("session_id", session_id)
        mid = _validate_id("msg_id", msg_id) if msg_id is not None else uuid.uuid4().hex
        status, body = self._request(
            "POST",
            f"{self._project_path(project)}/threads",
            {"id": tid, "subagent_type": subagent},
        )
        if status not in (201, 409):
            self._raise_for(status, body, f"open thread {tid}")
        submitted = self.submit(project, tid, mid, sid, payload)
        return {"project": project, "thread_id": tid, "msg_id": mid, "outcome": submitted["outcome"]}
