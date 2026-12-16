"""GsdServerClient against an in-process stub that speaks gsd-server's route contract."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.gsd_server_client import GsdServerClient, Outcome

TOKEN = "s3cret"


class Stub(BaseHTTPRequestHandler):
    pending_polls = 0
    seen_auth: list[str | None] = []
    seen_paths: list[str] = []

    def log_message(self, *a):  # noqa: D401
        return

    def _send(self, status, body, headers=None):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self):
        Stub.seen_paths.append(self.path)
        Stub.seen_auth.append(self.headers.get("Authorization"))
        if self.path != "/health" and self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):  # noqa: N802
        if not self._auth():
            return
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        elif self.path == "/v1/metrics":
            self._send(200, {"admitted": 3, "in_flight": 1})
        elif self.path.endswith("/m-pending/result"):
            if Stub.pending_polls > 0:
                Stub.pending_polls -= 1
                self._send(202, {"pending": True})
            else:
                self._send(200, {"payload": "done"})
        elif self.path.endswith("/m-fail/result"):
            self._send(200, {"failed": "boom"})
        elif self.path.endswith("/m-cancel/result"):
            self._send(200, {"cancelled": True})
        elif self.path.endswith("/m-never/result"):
            self._send(202, {"pending": True})
        elif self.path.endswith("/m-bad/result"):
            self._send(200, {"weird": 1})
        else:
            self._send(404, {"error": "unknown ticket"})

    def do_POST(self):  # noqa: N802
        if not self._auth():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/threads":
            code = {"dup": 409, "busy": 503, "full": 429, "slow": 504}.get(body["id"], 201)
            self._send(code, {"error": "x"} if code != 201 else {"id": body["id"]}, {"Retry-After": "1"} if code in (429, 503) else None)
        else:
            self._send(202, {"outcome": "Enqueued", "echo": body["payload"]})

    def do_DELETE(self):  # noqa: N802
        if self._auth():
            self._send(200, {"removed": [{"thread_id": "t", "msg_id": "a"}], "signalled": []})


@pytest.fixture()
def client():
    Stub.pending_polls = 0
    Stub.seen_auth = []
    server = HTTPServer(("127.0.0.1", 0), Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield GsdServerClient(f"http://127.0.0.1:{server.server_port}", TOKEN, timeout_s=5)
    server.shutdown()
    server.server_close()


def test_round_trip_and_bearer_on_every_call_but_health(client):
    assert client.health() is True
    assert Stub.seen_auth[-1] is None
    client.open_thread("t1", "coder")
    assert client.submit("t1", msg_id="m1", session_id="s", payload="p") == "Enqueued"
    assert client.metrics() == {"admitted": 3, "in_flight": 1}
    assert client.cancel_thread("t1") == {"removed": 1, "signalled": 0}
    assert all(a == f"Bearer {TOKEN}" for a in Stub.seen_auth[1:])


def test_wait_result_polls_until_terminal(client):
    Stub.pending_polls = 3
    assert client.wait_result("t", "m-pending", poll_s=0.001) == Outcome("ok", payload="done")
    assert client.result("t", "m-fail") == Outcome("failed", error="boom")
    assert client.result("t", "m-cancel") == Outcome("cancelled")


def test_wait_result_times_out_as_e_timeout(client):
    with pytest.raises(SwarmError) as e:
        client.wait_result("t", "m-never", timeout_s=0.05, poll_s=0.01)
    assert e.value.code is ErrorCode.E_TIMEOUT


@pytest.mark.parametrize(
    ("thread_id", "code"),
    [("dup", ErrorCode.E_INPUT), ("busy", ErrorCode.E_CAPACITY), ("full", ErrorCode.E_CAPACITY), ("slow", ErrorCode.E_TIMEOUT)],
)
def test_http_statuses_map_to_taxonomy(client, thread_id, code):
    with pytest.raises(SwarmError) as e:
        client.open_thread(thread_id, "coder")
    assert e.value.code is code


def test_wrong_token_is_e_policy(client):
    bad = GsdServerClient(client._base, "wrong", timeout_s=5)
    with pytest.raises(SwarmError) as e:
        bad.metrics()
    assert e.value.code is ErrorCode.E_POLICY


def test_malformed_result_is_e_contract(client):
    with pytest.raises(SwarmError) as e:
        client.result("t", "m-bad")
    assert e.value.code is ErrorCode.E_CONTRACT


def test_unreachable_server_is_e_dep():
    with pytest.raises(SwarmError) as e:
        GsdServerClient("http://127.0.0.1:1", TOKEN, timeout_s=1).health()
    assert e.value.code is ErrorCode.E_DEP


@pytest.mark.parametrize("url", ["http://example.com:7878", "https://127.0.0.1:7878", "http://10.0.0.5:7878", "file:///x"])
def test_non_loopback_or_non_http_is_refused(url):
    with pytest.raises(SwarmError) as e:
        GsdServerClient(url, TOKEN)
    assert e.value.code is ErrorCode.E_POLICY


def test_token_required_and_from_env():
    with pytest.raises(SwarmError):
        GsdServerClient("http://127.0.0.1:1", "")
    c = GsdServerClient.from_env({"GSD_SERVER_URL": "http://localhost:9", "GSD_SERVER_TOKEN": "t"})
    assert c._base == "http://localhost:9"
    with pytest.raises(SwarmError):
        GsdServerClient.from_env({})


@pytest.mark.parametrize("payload", [{"x": "NaNish"}, {"x": None}, {"x": [1]}])
def test_malformed_metrics_is_e_contract(client, monkeypatch, payload):
    monkeypatch.setattr(client, "_request", lambda *a, **k: (200, payload))
    with pytest.raises(SwarmError) as e:
        client.metrics()
    assert e.value.code is ErrorCode.E_CONTRACT


@pytest.mark.parametrize("payload", [{"removed": None, "signalled": []}, {"removed": {"a": 1}, "signalled": []}, {"removed": [], "signalled": "x"}])
def test_malformed_cancel_is_e_contract(client, monkeypatch, payload):
    monkeypatch.setattr(client, "_request", lambda *a, **k: (200, payload))
    with pytest.raises(SwarmError) as e:
        client.cancel_thread("t1")
    assert e.value.code is ErrorCode.E_CONTRACT


@pytest.mark.parametrize(("kw", "id"), [({"timeout_s": 0}, "/threads/a%2Fb%3Fc%23d/messages/m%2Fe/result"), ({"poll_s": 0}, "/threads/a%2Fb%3Fc%23d/messages/m%2Fe/result")])
def test_thread_and_msg_id_are_quoted(client, kw, id):
    Stub.seen_paths.clear()
    Stub.pending_polls = 0
    client.result("a/b?c#d", "m/e")
    assert id in Stub.seen_paths


def test_wait_result_rejects_non_positive_args(client):
    with pytest.raises(SwarmError) as e:
        client.wait_result("t", "m-pending", timeout_s=0)
    assert e.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as e:
        client.wait_result("t", "m-pending", poll_s=0)
    assert e.value.code is ErrorCode.E_INPUT


def test_redirects_are_not_followed(client, monkeypatch):
    import urllib.error
    import urllib.request
    from swarm.gsd_server_client import _NoRedirectHandler

    req = urllib.request.Request("http://127.0.0.1/threads/t/messages/m/result")
    with pytest.raises(urllib.error.HTTPError) as e:
        _NoRedirectHandler().http_error_302(req, None, 302, "Found", {}, "http://example.com/")
    assert e.value.code == 302
