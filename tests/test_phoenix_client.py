"""PhoenixClient against an in-process stub that speaks the control-plane route contract."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.phoenix_client import DEFAULT_URL, PhoenixClient

TOKEN = "s3cret"


class Stub(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, str | None, Any]] = []
    fail_projects: int | None = None

    def log_message(self, *a):  # noqa: D401
        return

    def _send(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, method: str) -> tuple[bool, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        Stub.seen.append((method, self.path, self.headers.get("Authorization"), body))
        if self.path.startswith("/api/") and self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"error": "unauthorized"})
            return False, body
        return True, body

    def do_GET(self):  # noqa: N802
        ok, _ = self._record("GET")
        if not ok:
            return
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        elif self.path == "/redirect":
            self._send(302, {"error": "redirect"}, {"Location": "/health"})
        elif self.path == "/api/projects":
            if Stub.fail_projects is not None:
                self._send(Stub.fail_projects, {"error": "boom"})
            else:
                self._send(200, {"projects": [{"project": "p1", "threads": 1}]})
        elif self.path.endswith("/circuit"):
            self._send(200, {"state": "closed", "consecutive_failures": 0})
        elif self.path.endswith("/m-pending/result"):
            self._send(202, {"pending": True})
        elif self.path.endswith("/result"):
            self._send(200, {"status": "completed", "payload": "done"})
        else:
            self._send(404, {"error": "unknown route"})

    def do_POST(self):  # noqa: N802
        ok, body = self._record("POST")
        if not ok:
            return
        if self.path.endswith("/circuit/reset"):
            self._send(200, {"reset": True})
        elif self.path.endswith("/threads"):
            if body["id"] == "existing":
                self._send(409, {"error": "E-CONFLICT: thread exists"})
            else:
                self._send(201, {"id": body["id"]})
        elif self.path.endswith("/messages"):
            if body["msg_id"] == "fail":
                self._send(500, {"error": "boom"})
            else:
                self._send(202, {"msg_id": body["msg_id"], "thread_id": "swarm", "outcome": "Enqueued"})
        else:
            self._send(404, {"error": "unknown route"})

    def do_DELETE(self):  # noqa: N802
        ok, _ = self._record("DELETE")
        if not ok:
            return
        if self.path.startswith("/api/projects/p1/threads/"):
            self._send(200, {"deleted": True})
        elif self.path == "/api/projects/p1":
            self._send(200, {"removed": True})
        else:
            self._send(404, {"error": "E-NOTFOUND: unknown project"})


@pytest.fixture()
def client():
    Stub.seen = []
    Stub.fail_projects = None
    server = HTTPServer(("127.0.0.1", 0), Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield PhoenixClient(f"http://127.0.0.1:{server.server_port}", token=TOKEN, timeout=5.0)
    finally:
        server.shutdown()
        server.server_close()


def test_health_projects_bearer_and_health_has_no_auth(client):
    assert client.health() == {"status": "ok"}
    assert Stub.seen[-1] == ("GET", "/health", None, None)
    assert client.projects() == [{"project": "p1", "threads": 1}]
    assert Stub.seen[-1][0:3] == ("GET", "/api/projects", f"Bearer {TOKEN}")


def test_open_submit_result_cancel_paths_and_bodies(client):
    assert client.open_thread("p1", "t1", "a01-orchestrator") == {"id": "t1"}
    method, path, auth, body = Stub.seen[-1]
    assert (method, path, auth) == ("POST", "/api/projects/p1/threads", f"Bearer {TOKEN}")
    assert body == {"id": "t1", "subagent_type": "a01-orchestrator"}

    submitted = client.submit("p1", "t1", "m1", "s1", "work")
    assert submitted == {"msg_id": "m1", "thread_id": "swarm", "outcome": "Enqueued"}
    method, path, auth, body = Stub.seen[-1]
    assert (method, path, auth) == ("POST", "/api/projects/p1/threads/t1/messages", f"Bearer {TOKEN}")
    assert body == {"msg_id": "m1", "session_id": "s1", "payload": "work"}

    assert client.result("p1", "t1", "m-pending") == {"pending": True}
    assert Stub.seen[-1][1] == "/api/projects/p1/threads/t1/messages/m-pending/result"
    assert client.result("p1", "t1", "m1") == {"status": "completed", "payload": "done"}

    assert client.cancel_thread("p1", "t1") == {"deleted": True}
    assert Stub.seen[-1][0:2] == ("DELETE", "/api/projects/p1/threads/t1")


def test_delete_project_circuit_and_reset(client):
    assert client.delete_project("p1") is True
    assert Stub.seen[-1][0:2] == ("DELETE", "/api/projects/p1")
    assert client.circuit("p1") == {"state": "closed", "consecutive_failures": 0}
    assert Stub.seen[-1][0:2] == ("GET", "/api/projects/p1/circuit")
    assert client.reset_circuit("p1") is True
    assert Stub.seen[-1][0:2] == ("POST", "/api/projects/p1/circuit/reset")


def test_trigger_tolerates_existing_thread_and_returns_identity(client):
    out = client.trigger("p1", payload="hello", thread_id="existing", msg_id="m1", session_id="omp")
    assert out == {"project": "p1", "thread_id": "existing", "msg_id": "m1", "outcome": "Enqueued"}
    opens = [entry for entry in Stub.seen if entry[1] == "/api/projects/p1/threads"]
    assert opens and opens[-1][3] == {"id": "existing", "subagent_type": "a01-orchestrator"}
    messages = [entry for entry in Stub.seen if entry[1].endswith("/messages")]
    assert messages[-1][1] == "/api/projects/p1/threads/existing/messages"
    assert messages[-1][3] == {"msg_id": "m1", "session_id": "omp", "payload": "hello"}


def test_trigger_generates_hex_msg_id_and_encodes_object_payload(client):
    out = client.trigger("p1", payload={"kind": "omp.trigger", "task": "build", "workspace": "/tmp/w"})
    assert out["project"] == "p1" and out["thread_id"] == "swarm"
    assert len(out["msg_id"]) == 32 and all(ch in "0123456789abcdef" for ch in out["msg_id"])
    body = [entry for entry in Stub.seen if entry[1].endswith("/messages")][-1][3]
    assert body["payload"] == json.dumps({"kind": "omp.trigger", "task": "build", "workspace": "/tmp/w"})
    assert json.loads(body["payload"])["kind"] == "omp.trigger"


def test_non_2xx_submit_raises_swarm_error(client):
    with pytest.raises(SwarmError) as err:
        client.submit("p1", "t1", "fail", "s1", "x")
    assert err.value.code is ErrorCode.E_DEP


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, ErrorCode.E_POLICY),
        (403, ErrorCode.E_POLICY),
        (429, ErrorCode.E_CAPACITY),
        (503, ErrorCode.E_CAPACITY),
        (504, ErrorCode.E_TIMEOUT),
        (404, ErrorCode.E_INPUT),
        (409, ErrorCode.E_INPUT),
        (500, ErrorCode.E_DEP),
    ],
)
def test_status_taxonomy_mapping(status, code):
    with pytest.raises(SwarmError) as err:
        PhoenixClient._raise_for(status, {"error": "x"}, "op")
    assert err.value.code is code


def test_trigger_propagates_open_failure(client, monkeypatch):
    monkeypatch.setattr(client, "_request", lambda *a, **k: (503, {"error": "E-CIRCUIT"}))
    with pytest.raises(SwarmError) as err:
        client.trigger("p1", payload="x")
    assert err.value.code is ErrorCode.E_CAPACITY


@pytest.mark.parametrize("url", ["http://example.com:4041", "https://127.0.0.1:4041", "http://10.0.0.5:4041", "file:///x"])
def test_non_loopback_or_non_http_is_refused(url):
    with pytest.raises(SwarmError) as err:
        PhoenixClient(url, token=TOKEN)
    assert err.value.code is ErrorCode.E_POLICY


def test_timeout_must_be_positive():
    with pytest.raises(SwarmError) as err:
        PhoenixClient("http://127.0.0.1:1", token=TOKEN, timeout=0)
    assert err.value.code is ErrorCode.E_INPUT


@pytest.mark.parametrize(
    ("call", "kwargs"),
    [
        (lambda c: c.circuit("."), {}),
        (lambda c: c.circuit(".."), {}),
        (lambda c: c.circuit("bad/name"), {}),
        (lambda c: c.circuit("a" * 65), {}),
        (lambda c: c.open_thread("p1", "bad id", "a01-orchestrator"), {}),
        (lambda c: c.open_thread("p1", "t1", "bad/id"), {}),
        (lambda c: c.submit("p1", "t1", "m.", "s1", "x"), {}),
        (lambda c: c.submit("p1", "t1", "m1", "s/1", "x"), {}),
        (lambda c: c.trigger("p1", payload="x", thread_id="t.", msg_id="m1"), {}),
    ],
)
def test_invalid_project_and_ids_are_value_errors(client, call, kwargs):
    with pytest.raises(ValueError):
        call(client, **kwargs)


def test_from_env_is_opt_in_and_reads_the_given_mapping(monkeypatch):
    assert PhoenixClient.from_env({}) is None
    monkeypatch.setenv("SWARM_PHOENIX_TOKEN", "host-token")
    enabled = PhoenixClient.from_env({"SWARM_PHOENIX_ENABLED": "1"})
    assert enabled is not None and enabled._base == DEFAULT_URL and enabled._token == ""
    configured = PhoenixClient.from_env({"SWARM_PHOENIX_URL": "http://localhost:9", "SWARM_PHOENIX_TOKEN": "t"})
    assert configured is not None and configured._base == "http://localhost:9" and configured._token == "t"
    with pytest.raises(SwarmError):
        PhoenixClient.from_env({"SWARM_PHOENIX_URL": "http://example.com:4041"})


def test_token_defaults_to_env_and_empty_token_sends_no_auth_header(client, monkeypatch):
    monkeypatch.setenv("SWARM_PHOENIX_TOKEN", "env-token")
    assert PhoenixClient("http://127.0.0.1:1")._token == "env-token"
    assert PhoenixClient("http://127.0.0.1:1", token="")._token == ""
    anon = PhoenixClient(client._base, token="")
    assert anon.health() == {"status": "ok"}
    # the stub rejects /api without the bearer header, so an unauthenticated client sees E_POLICY
    with pytest.raises(SwarmError) as err:
        anon.open_thread("p1", "t1", "a01-orchestrator")
    assert err.value.code is ErrorCode.E_POLICY
    assert Stub.seen[-1][2] is None


def test_redirects_are_not_followed(client):
    Stub.seen = []
    status, body = client._request("GET", "/redirect", auth=False)
    assert status == 302
    assert body == {"error": "redirect"}
    assert [entry[1] for entry in Stub.seen] == ["/redirect"]
