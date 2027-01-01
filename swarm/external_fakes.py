"""Deterministic offline fakes for external services: Muse, CI checks, Notion, Linear and Omp.

Every fake is an in-process HTTP server bound to ``127.0.0.1:0`` (loopback only) that records
each request and answers deterministically from controllable state. Tests run with no external
network: no API keys, no real endpoints, no sleeps.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from operator import methodcaller
from types import TracebackType
from typing import Any, Literal, Self
from .continuum import kernel

__all__ = [
    "FakeCi",
    "FakeLinear",
    "FakeMuse",
    "FakeNotion",
    "FakeOmp",
    "all_offline_fakes",
]

RequestRecord = tuple[str, str, dict[str, str], str]


class _FakeServer:
    """Base in-process fake HTTP server; subclasses implement :meth:`handle`."""

    def __init__(self) -> None:
        self.requests: list[RequestRecord] = []
        self._fail_status: int | None = None
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        """Loopback base URL once started."""
        if self._server is None:
            raise RuntimeError("fake server is not started")
        port = int(self._server.server_address[1])
        return f"http://127.0.0.1:{port}"

    def fail_next(self, status: int) -> None:
        """Make the next request answer ``status`` with a deterministic error body once."""
        if not 100 <= status <= 599:
            raise ValueError(f"status must be 100..599, got {status}")
        with self._lock:
            self._fail_status = status

    def _take_failure(self) -> int | None:
        with self._lock:
            status = self._fail_status
            self._fail_status = None
        return status

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        """Answer one request; subclasses override."""
        raise NotImplementedError

    def start(self) -> str:
        """Start serving on a loopback ephemeral port and return the base URL."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D401 - silence test noise
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                text = raw.decode("utf-8", errors="replace")
                headers = {key.lower(): value for key, value in self.headers.items()}
                fake.requests.append((method, self.path, headers, text))
                injected = fake._take_failure()
                if injected is not None:
                    status, payload = injected, {"error": "injected", "status": injected}
                else:
                    status, payload = fake.handle(method, self.path, text)
                encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def do_PATCH(self) -> None:  # noqa: N802
                self._dispatch("PATCH")

            def do_DELETE(self) -> None:  # noqa: N802
                self._dispatch("DELETE")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        """Stop the server and join its thread (idempotent)."""
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        self.stop()
        return False


def _json_body(text: str) -> dict[str, Any] | None:
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class FakeMuse(_FakeServer):
    """Muse review verdict: score plus findings."""

    def __init__(self) -> None:
        super().__init__()
        self._score = 5
        self._findings: list[dict[str, Any]] = []

    def set_verdict(self, score: int, findings: list[dict[str, Any]] | None = None) -> None:
        with self._lock:
            self._score = score
            self._findings = list(findings or [])

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/api/muse/verdict":
            with self._lock:
                return 200, {"score": self._score, "findings": list(self._findings)}
        return 404, {"error": "not found"}


class FakeCi(_FakeServer):
    """CI checks: status list and a rerun counter."""

    def __init__(self) -> None:
        super().__init__()
        self._checks: list[dict[str, str]] = []
        self._reruns = 0

    def set_checks(self, checks: list[dict[str, str]]) -> None:
        with self._lock:
            self._checks = [dict(check) for check in checks]

    @property
    def reruns(self) -> int:
        with self._lock:
            return self._reruns

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/api/checks":
            with self._lock:
                return 200, {"checks": [dict(check) for check in self._checks]}
        if method == "POST" and path == "/api/checks/rerun":
            with self._lock:
                self._reruns += 1
                return 200, {"reruns": self._reruns}
        return 404, {"error": "not found"}


class FakeNotion(_FakeServer):
    """Notion pages keyed by id: create, read and merge-update."""

    def __init__(self) -> None:
        super().__init__()
        self._pages: dict[str, dict[str, Any]] = {}

    def page(self, page_id: str) -> dict[str, Any] | None:
        with self._lock:
            stored = self._pages.get(page_id)
            return json.loads(json.dumps(stored)) if stored is not None else None

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        parsed = _json_body(body)
        if method == "POST" and path == "/v1/pages":
            if parsed is None:
                return 400, {"error": "invalid json"}
            page_id = parsed.get("id")
            props = parsed.get("properties")
            if not isinstance(page_id, str) or not page_id or not isinstance(props, dict):
                return 400, {"error": "id and properties are required"}
            with self._lock:
                if page_id in self._pages:
                    return 409, {"error": "page already exists", "id": page_id}
                page = {"id": page_id, "properties": dict(props)}
                self._pages[page_id] = page
                return 201, json.loads(json.dumps(page))
        if path.startswith("/v1/pages/"):
            page_id = path[len("/v1/pages/"):]
            with self._lock:
                existing = self._pages.get(page_id)
                if existing is None:
                    return 404, {"error": "page not found"}
                if method == "GET":
                    return 200, json.loads(json.dumps(existing))
                if method == "PATCH":
                    if parsed is None or not isinstance(parsed.get("properties"), dict):
                        return 400, {"error": "properties object required"}
                    merged = dict(existing["properties"])
                    merged.update(parsed["properties"])
                    existing["properties"] = merged
                    return 200, json.loads(json.dumps(existing))
        return 404, {"error": "not found"}


class FakeLinear(_FakeServer):
    """Linear issues keyed by id: create, read and merge-update."""

    def __init__(self) -> None:
        super().__init__()
        self._issues: dict[str, dict[str, Any]] = {}

    def issue(self, issue_id: str) -> dict[str, Any] | None:
        with self._lock:
            stored = self._issues.get(issue_id)
            return json.loads(json.dumps(stored)) if stored is not None else None

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        parsed = _json_body(body)
        if method == "POST" and path == "/v1/issues":
            if parsed is None:
                return 400, {"error": "invalid json"}
            issue_id = parsed.get("id")
            fields = parsed.get("fields")
            if not isinstance(issue_id, str) or not issue_id or not isinstance(fields, dict):
                return 400, {"error": "id and fields are required"}
            with self._lock:
                if issue_id in self._issues:
                    return 409, {"error": "issue already exists", "id": issue_id}
                issue = {"id": issue_id, "fields": dict(fields)}
                self._issues[issue_id] = issue
                return 201, json.loads(json.dumps(issue))
        if path.startswith("/v1/issues/"):
            issue_id = path[len("/v1/issues/"):]
            with self._lock:
                existing = self._issues.get(issue_id)
                if existing is None:
                    return 404, {"error": "issue not found"}
                if method == "GET":
                    return 200, json.loads(json.dumps(existing))
                if method == "PATCH":
                    if parsed is None or not isinstance(parsed.get("fields"), dict):
                        return 400, {"error": "fields object required"}
                    merged = dict(existing["fields"])
                    merged.update(parsed["fields"])
                    existing["fields"] = merged
                    return 200, json.loads(json.dumps(existing))
        return 404, {"error": "not found"}


class FakeOmp(_FakeServer):
    """Omp trigger sink: records every POST /trigger body."""

    def __init__(self) -> None:
        super().__init__()
        self._triggers: list[dict[str, Any]] = []

    @property
    def triggers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(trigger) for trigger in self._triggers]

    def handle(self, method: str, path: str, body: str) -> tuple[int, dict[str, Any]]:
        if method == "POST" and path == "/trigger":
            parsed = _json_body(body)
            if parsed is None:
                return 400, {"error": "invalid json"}
            with self._lock:
                self._triggers.append(parsed)
            return 200, {"ok": True}
        if method == "GET" and path == "/triggers":
            with self._lock:
                return 200, {"triggers": [dict(item) for item in self._triggers]}
        return 404, {"error": "not found"}


@contextmanager
def all_offline_fakes() -> Iterator[dict[str, _FakeServer]]:
    """Start every fake, yield them by name, and stop them all on exit."""
    fakes: dict[str, _FakeServer] = {
        "muse": FakeMuse(),
        "ci": FakeCi(),
        "notion": FakeNotion(),
        "linear": FakeLinear(),
        "omp": FakeOmp(),
    }
    started: list[_FakeServer] = []
    try:
        def start_and_track(fake: _FakeServer) -> None:
            fake.start()
            started.append(fake)

        kernel.each(start_and_track, fakes.values())
        yield fakes
    finally:
        kernel.each(methodcaller("stop"), reversed(started))
