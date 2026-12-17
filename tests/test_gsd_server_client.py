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
    seen_bodies: list[dict] = []
    last_dispatch: dict | None = None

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
        if self.path not in ("/health", "/ready") and self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):  # noqa: N802
        if not self._auth():
            return
        if self.path == "/health":
            self._send(200, {"status": "ok", "swarm": {"dispatch": "accepting", "in_flight": 0, "max_in_flight": 4, "drain_grace_s": 0, "refusals": 0}})
        elif self.path == "/ready":
            self._send(200, {"status": "ready", "degraded": False, "open_circuits": [], "projects": 1})
        elif self.path.startswith("/swarm/tasks/"):
            task_id = self.path.split("/")[3]
            if task_id == "missing":
                self._send(404, {"error": "not found", "code": "E_NOT_FOUND"})
            else:
                self._send(200, {"task_id": task_id, "state": "PLANNED"})
        elif self.path == "/redirect":
            self._send(302, {"error": "redirect"}, {"Location": "/health"})
        elif self.path == "/v1/metrics":
            self._send(200, {"admitted": 3, "in_flight": 1})
        elif self.path.endswith("/circuit"):
            self._send(200, {"key": "alpha", "state": "closed", "consecutive_failures": 0, "failures_total": 0,
                             "successes_total": 0, "rejections_total": 0, "remaining_cooldown_ms": 0})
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
        elif self.path == "/threads/a%2Fb%3Fc%23d/messages/m%2Fe/result":
            self._send(200, {"payload": "done"})
        else:
            self._send(404, {"error": "unknown ticket"})

    def do_POST(self):  # noqa: N802
        if not self._auth():
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        body = json.loads(raw) if raw else {}
        if self.path == "/swarm/dispatch":
            Stub.last_dispatch = body
            if body.get("task_id") == "dup":
                self._send(409, {"error": "task exists", "code": "E_CONFLICT"})
            elif body.get("task_id") == "full":
                self._send(503, {"error": "at capacity", "code": "E_CAPACITY"})
            else:
                self._send(201, {"task_id": body.get("task_id"), "state": "PLANNED"})
        elif self.path.startswith("/swarm/tasks/") and self.path.endswith("/transition"):
            task_id = self.path.split("/")[3]
            if task_id == "missing":
                self._send(404, {"error": "not found", "code": "E_NOT_FOUND"})
            elif body.get("to_state") == "PLANNED":
                self._send(400, {"error": "illegal transition", "code": "E_CONTRACT"})
            else:
                self._send(200, {"task_id": task_id, "state": body.get("to_state")})
        elif self.path == "/threads" or self.path.endswith("/threads"):
            code = {"dup": 409, "busy": 503, "full": 429, "slow": 504}.get(body["id"], 201)
            self._send(code, {"error": "x"} if code != 201 else {"id": body["id"]}, {"Retry-After": "1"} if code in (429, 503) else None)
        elif self.path.endswith("/circuit/reset"):
            self._send(200, {"reset": True})
        else:
            self._send(202, {"outcome": "Enqueued", "echo": body["payload"]})

    def do_DELETE(self):  # noqa: N802
        if self._auth():
            self._send(200, {"removed": [{"thread_id": "t", "msg_id": "a"}], "signalled": []})


@pytest.fixture()
def client():
    Stub.pending_polls = 0
    Stub.last_dispatch = None
    Stub.seen_auth = []
    Stub.seen_paths = []
    Stub.seen_bodies = []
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


def test_thread_and_msg_id_are_quoted(client):
    Stub.seen_paths.clear()
    client.result("a/b?c#d", "m/e")
    assert "/threads/a%2Fb%3Fc%23d/messages/m%2Fe/result" in Stub.seen_paths


def test_wait_result_rejects_non_positive_args(client):
    with pytest.raises(SwarmError) as e:
        client.wait_result("t", "m-pending", timeout_s=0)
    assert e.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as e:
        client.wait_result("t", "m-pending", poll_s=0)
    assert e.value.code is ErrorCode.E_INPUT


def test_redirects_are_not_followed(client):
    Stub.seen_paths.clear()
    Stub.seen_auth.clear()
    status, body = client._request("GET", "/redirect")
    assert status == 302
    assert body == {"error": "redirect"}
    assert Stub.seen_paths == ["/redirect"]
    assert Stub.seen_auth == [f"Bearer {TOKEN}"]


def test_project_scoped_routes_and_circuit(client):
    proj = GsdServerClient(client._base, TOKEN, timeout_s=5, project="alpha")
    Stub.seen_paths.clear()
    proj.open_thread("t1", "coder")
    proj.submit("t1", msg_id="m-pending", session_id="s", payload="p")
    Stub.pending_polls = 0
    assert proj.result("t1", "m-pending") == Outcome("ok", payload="done")
    assert proj.cancel_thread("t1") == {"removed": 1, "signalled": 0}
    assert proj.circuit_state()["state"] == "closed"
    assert proj.reset_circuit() is True
    assert Stub.seen_paths == [
        "/v1/projects/alpha/threads",
        "/v1/projects/alpha/threads/t1/messages",
        "/v1/projects/alpha/threads/t1/messages/m-pending/result",
        "/v1/projects/alpha/threads/t1",
        "/v1/projects/alpha/circuit",
        "/v1/projects/alpha/circuit/reset",
    ]


def test_unscoped_client_keeps_legacy_routes_and_circuit_defaults_to_default_project(client):
    assert client.project is None
    Stub.seen_paths.clear()
    client.open_thread("t1", "coder")
    assert "/threads" in Stub.seen_paths
    assert client.circuit_state()["state"] == "closed"
    assert "/v1/projects/default/circuit" in Stub.seen_paths


@pytest.mark.parametrize("bad", ["", ".", "..", "a" * 65, "bad name", "bad/name", "bad!x"])
def test_invalid_project_name_raises_value_error(bad):
    with pytest.raises(ValueError):
        GsdServerClient("http://127.0.0.1:1", TOKEN, project=bad)


def test_breaker_gates_requests_and_records_failures(client):
    from swarm.circuit_breaker import CircuitBreaker

    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=60.0, use_native=False)
    gated = GsdServerClient(client._base, TOKEN, timeout_s=5, breaker=breaker)
    with pytest.raises(SwarmError):
        gated.open_thread("busy", "coder")  # 503 -> failure recorded
    assert breaker.snapshot("gsd-server")["failures_total"] == 1
    with pytest.raises(SwarmError):
        gated.open_thread("busy", "coder")
    assert breaker.state("gsd-server") == "open"
    before = len(Stub.seen_paths)
    with pytest.raises(SwarmError) as e:
        gated.open_thread("ok", "coder")
    assert e.value.code is ErrorCode.E_CAPACITY
    assert len(Stub.seen_paths) == before  # gated before reaching the server


def test_half_open_trial_resolves_on_a_4xx(client):
    from swarm.circuit_breaker import CircuitBreaker

    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=0.0, use_native=False)
    gated = GsdServerClient(client._base, TOKEN, timeout_s=5, breaker=breaker)
    with pytest.raises(SwarmError):
        gated.open_thread("busy", "coder")  # 503 -> opens the circuit
    assert breaker.state("gsd-server") == "open"
    with pytest.raises(SwarmError):
        gated.open_thread("dup", "coder")  # cooldown 0 -> half-open trial; 409 resolves it
    assert breaker.state("gsd-server") == "closed"


def test_project_name_with_trailing_newline_is_rejected():
    with pytest.raises(ValueError):
        GsdServerClient("http://127.0.0.1:1", TOKEN, project="abc\n")


def test_circuit_control_routes_bypass_the_local_breaker_and_clear_it(client):
    from swarm.circuit_breaker import CircuitBreaker

    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=60.0, use_native=False)
    gated = GsdServerClient(client._base, TOKEN, timeout_s=5, breaker=breaker)
    with pytest.raises(SwarmError):
        gated.open_thread("busy", "coder")
    assert breaker.state("gsd-server") == "open"
    Stub.seen_paths.clear()
    assert gated.reset_circuit() is True
    assert breaker.state("gsd-server") == "closed"
    assert gated.circuit_state()["state"] == "closed"
    assert Stub.seen_paths == ["/v1/projects/default/circuit/reset", "/v1/projects/default/circuit"]


def test_swarm_methods_paths_bodies_and_auth(client):
    hs = client.health_status()
    assert hs["status"] == "ok"
    assert hs["swarm"]["dispatch"] == "accepting"
    assert client.readiness()["status"] == "ready"

    Stub.seen_paths.clear()
    Stub.seen_auth.clear()
    out = client.swarm_dispatch(
        {
            "task_id": "SWU-1",
            "correlation_id": "c-1",
            "capability": "plan.schedule",
            "agent": "A01",
            "title": "t",
            "acceptance": ["a"],
        }
    )
    assert out == {"task_id": "SWU-1", "state": "PLANNED"}
    assert Stub.last_dispatch["task_id"] == "SWU-1"
    task = client.swarm_task("SWU-1")
    assert task["task_id"] == "SWU-1"
    moved = client.swarm_transition("SWU-1", "CLAIMED", "claim")
    assert moved["state"] == "CLAIMED"
    assert Stub.seen_paths == [
        "/swarm/dispatch",
        "/swarm/tasks/SWU-1",
        "/swarm/tasks/SWU-1/transition",
    ]
    assert all(a == f"Bearer {TOKEN}" for a in Stub.seen_auth)

    Stub.seen_auth.clear()
    client.readiness()
    client.health_status()
    assert Stub.seen_auth == [None, None]


def test_swarm_dispatch_conflict_and_capacity_mapping(client):
    with pytest.raises(SwarmError) as excinfo:
        client.swarm_dispatch({"task_id": "dup"})
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert excinfo.value.details.get("status") == 409
    assert excinfo.value.details.get("conflict") is True
    with pytest.raises(SwarmError) as excinfo:
        client.swarm_dispatch({"task_id": "full"})
    assert excinfo.value.code is ErrorCode.E_CAPACITY


def test_swarm_transition_illegal_and_unknown_errors(client):
    with pytest.raises(SwarmError) as excinfo:
        client.swarm_transition("SWU-1", "PLANNED")
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        client.swarm_task("missing")
    assert excinfo.value.code is ErrorCode.E_INPUT
