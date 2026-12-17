"""ServerDelegate against an in-process gsd-server stub with a configurable swarm surface."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from swarm.circuit_breaker import CircuitBreaker
from swarm.errors import ErrorCode, SwarmError
from swarm.gsd_server_client import GsdServerClient
from swarm.scheduler_delegate import ENV_FLAG, ServerDelegate, admit_dispatch

TOKEN = "s3cret"


class Stub(BaseHTTPRequestHandler):
    health: dict[str, Any] = {"status": "ok", "swarm": {"dispatch": "accepting"}}
    ready_status: int = 200
    ready_body: dict[str, Any] = {"status": "ready", "degraded": False, "open_circuits": [], "projects": 1}
    dispatch_status: int = 201
    dispatch_body: dict[str, Any] | None = None
    task_body: dict[str, Any] = {"task_id": "T1", "state": "PLANNED", "correlation_id": "c1", "capability": "code.backend", "agent_id": "A05", "title": "Do the thing", "acceptance": ["it works"], "risk_class": "medium", "priority": "P1"}
    seen_paths: list[str] = []
    seen_auth: list[str | None] = []
    seen_bodies: list[Any] = []

    def log_message(self, *a: Any) -> None:
        return

    def _send(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self, *, auth: bool = True) -> bool:
        Stub.seen_paths.append(self.path)
        Stub.seen_auth.append(self.headers.get("Authorization"))
        if auth and self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"error": "unauthorized", "code": "E_POLICY"})
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._auth(auth=self.path not in ("/health", "/ready")):
            return
        if self.path == "/health":
            self._send(200, dict(Stub.health))
        elif self.path == "/ready":
            self._send(Stub.ready_status, dict(Stub.ready_body))
        elif self.path.startswith("/swarm/tasks/"):
            self._send(200, dict(Stub.task_body))
        else:
            self._send(404, {"error": "unknown", "code": "E_NOT_FOUND"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._auth():
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        body = json.loads(raw) if raw else {}
        Stub.seen_bodies.append(body)
        if self.path == "/swarm/dispatch":
            if Stub.dispatch_status != 201:
                self._send(Stub.dispatch_status, Stub.dispatch_body or {"error": "x"})
            else:
                resp = Stub.dispatch_body
                if resp is None:
                    resp = {"task_id": body["task_id"], "state": "PLANNED"}
                self._send(201, resp)
        elif self.path.endswith("/transition"):
            tid = self.path.split("/")[3]
            self._send(200, {"task_id": tid, "state": body["to_state"]})
        else:
            self._send(404, {"error": "unknown", "code": "E_NOT_FOUND"})


def _reset() -> None:
    Stub.health = {"status": "ok", "swarm": {"dispatch": "accepting"}}
    Stub.ready_status = 200
    Stub.ready_body = {"status": "ready", "degraded": False, "open_circuits": [], "projects": 1}
    Stub.dispatch_status = 201
    Stub.dispatch_body = None
    Stub.task_body = {"task_id": "T1", "state": "PLANNED", "correlation_id": "c1", "capability": "code.backend", "agent_id": "A05", "title": "Do the thing", "acceptance": ["it works"], "risk_class": "medium", "priority": "P1"}
    Stub.seen_paths = []
    Stub.seen_auth = []
    Stub.seen_bodies = []


@pytest.fixture()
def server():
    _reset()
    httpd = HTTPServer(("127.0.0.1", 0), Stub)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def client(server: str) -> GsdServerClient:
    return GsdServerClient(server, TOKEN, timeout_s=5)


TASK: dict[str, Any] = {
    "task_id": "T1",
    "correlation_id": "c1",
    "capability": "code.backend",
    "agent_id": "A05",
    "title": "Do the thing",
    "acceptance": ["it works"],
    "risk_class": "medium",
    "priority": "P1",
}
AGENT: dict[str, Any] = {"id": "A05"}


def test_from_env_off_and_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_FLAG, raising=False)
    assert ServerDelegate.from_env() is None
    assert ServerDelegate.from_env({ENV_FLAG: "off"}) is None
    assert ServerDelegate.from_env({ENV_FLAG: "  OFF  "}) is None
    assert ServerDelegate.from_env({ENV_FLAG: ""}) is None


def test_from_env_bogus_flag_is_e_input() -> None:
    with pytest.raises(SwarmError) as e:
        ServerDelegate.from_env({ENV_FLAG: "bogus"})
    assert e.value.code is ErrorCode.E_INPUT


def test_from_env_gsd_server_requires_token() -> None:
    with pytest.raises(SwarmError) as e:
        ServerDelegate.from_env({ENV_FLAG: "gsd-server"})
    assert e.value.code is ErrorCode.E_POLICY


def test_from_env_gsd_server_builds_delegate(server: str) -> None:
    d = ServerDelegate.from_env({ENV_FLAG: "gsd-server", "GSD_SERVER_URL": server, "GSD_SERVER_TOKEN": TOKEN})
    assert isinstance(d, ServerDelegate)
    assert d.client._base == server


def test_check_ready_passes(client: GsdServerClient) -> None:
    ServerDelegate(client).check_ready()
    assert Stub.seen_paths == ["/health", "/ready"]
    assert Stub.seen_auth == [None, None]


def test_check_ready_refuses_draining(client: GsdServerClient) -> None:
    Stub.health = {"status": "ok", "swarm": {"dispatch": "draining"}}
    with pytest.raises(SwarmError) as e:
        ServerDelegate(client).check_ready()
    assert e.value.code is ErrorCode.E_DEP


def test_check_ready_refuses_unavailable(client: GsdServerClient) -> None:
    Stub.health = {"status": "ok", "swarm": {"dispatch": "unavailable"}}
    with pytest.raises(SwarmError) as e:
        ServerDelegate(client).check_ready()
    assert e.value.code is ErrorCode.E_DEP


def test_check_ready_refuses_degraded(client: GsdServerClient) -> None:
    Stub.ready_status = 503
    Stub.ready_body = {"status": "degraded", "degraded": True, "open_circuits": ["gsd-server"], "projects": 1}
    with pytest.raises(SwarmError) as e:
        ServerDelegate(client).check_ready()
    assert e.value.code is ErrorCode.E_DEP


def test_dispatch_posts_envelope(client: GsdServerClient) -> None:
    out = ServerDelegate(client).dispatch(TASK, AGENT)
    assert out == {"task_id": "T1", "state": "PLANNED"}
    assert Stub.seen_paths == ["/swarm/dispatch"]
    assert Stub.seen_auth == [f"Bearer {TOKEN}"]
    assert Stub.seen_bodies == [{
        "task_id": "T1",
        "correlation_id": "c1",
        "capability": "code.backend",
        "agent": "A05",
        "title": "Do the thing",
        "acceptance": ["it works"],
        "risk_class": "medium",
        "priority": "P1",
    }]


def test_dispatch_uses_agent_arg_and_defaults(client: GsdServerClient) -> None:
    task: dict[str, Any] = {"task_id": "T2", "correlation_id": "c2", "capability": "code.backend"}
    ServerDelegate(client).dispatch(task, {"id": "A06"})
    assert Stub.seen_bodies == [{
        "task_id": "T2",
        "correlation_id": "c2",
        "capability": "code.backend",
        "agent": "A06",
        "title": "",
        "acceptance": [],
        "risk_class": "low",
        "priority": "P2",
    }]


def test_dispatch_conflict_falls_back_to_existing_task(client: GsdServerClient) -> None:
    Stub.dispatch_status = 409
    Stub.dispatch_body = {"error": "exists", "code": "E_CONFLICT"}
    out = ServerDelegate(client).dispatch(TASK, AGENT)
    assert out == {"task_id": "T1", "state": "PLANNED", "existing": True}
    assert Stub.seen_paths == ["/swarm/dispatch", "/swarm/tasks/T1"]


def test_transition_and_task(client: GsdServerClient) -> None:
    d = ServerDelegate(client)
    tr = d.transition("T1", "RUNNING", "started")
    assert tr == {"task_id": "T1", "state": "RUNNING"}
    assert Stub.seen_paths[-1] == "/swarm/tasks/T1/transition"
    assert Stub.seen_bodies[-1] == {"to_state": "RUNNING", "reason": "started"}
    assert d.task("T1") == Stub.task_body
    assert Stub.seen_paths[-1] == "/swarm/tasks/T1"


def test_transition_quotes_task_id(client: GsdServerClient) -> None:
    ServerDelegate(client).transition("a/b", "RUNNING")
    assert Stub.seen_paths[-1] == "/swarm/tasks/a%2Fb/transition"


def test_admit_dispatch_ok(client: GsdServerClient) -> None:
    assert admit_dispatch(ServerDelegate(client), TASK, AGENT) is None


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, {"error": "full", "code": "E_CAPACITY"}),
        (429, {"error": "slow down"}),
    ],
)
def test_admit_dispatch_skips_capacity(client: GsdServerClient, status: int, body: dict[str, Any]) -> None:
    Stub.dispatch_status = status
    Stub.dispatch_body = body
    assert admit_dispatch(ServerDelegate(client), TASK, AGENT) == "delegate:E-CAPACITY"


def test_admit_dispatch_skips_timeout(client: GsdServerClient) -> None:
    Stub.dispatch_status = 504
    Stub.dispatch_body = {"error": "slow"}
    assert admit_dispatch(ServerDelegate(client), TASK, AGENT) == "delegate:E-TIMEOUT"


def test_admit_dispatch_reraises_policy(client: GsdServerClient) -> None:
    Stub.dispatch_status = 401
    Stub.dispatch_body = {"error": "unauthorized"}
    with pytest.raises(SwarmError) as e:
        admit_dispatch(ServerDelegate(client), TASK, AGENT)
    assert e.value.code is ErrorCode.E_POLICY


def test_admit_dispatch_reraises_input(client: GsdServerClient) -> None:
    Stub.dispatch_status = 400
    Stub.dispatch_body = {"error": "bad", "code": "E_CONTRACT"}
    with pytest.raises(SwarmError) as e:
        admit_dispatch(ServerDelegate(client), TASK, AGENT)
    assert e.value.code is ErrorCode.E_INPUT


def test_admit_dispatch_unreachable_is_e_dep() -> None:
    dead = GsdServerClient("http://127.0.0.1:1", TOKEN, timeout_s=1)
    with pytest.raises(SwarmError) as e:
        admit_dispatch(ServerDelegate(dead), TASK, AGENT)
    assert e.value.code is ErrorCode.E_DEP


def test_delegate_respects_wired_circuit_breaker(server: str) -> None:
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=60.0, use_native=False)
    c = GsdServerClient(server, TOKEN, timeout_s=5, breaker=breaker)
    Stub.dispatch_status = 503
    Stub.dispatch_body = {"error": "full", "code": "E_CAPACITY"}
    assert admit_dispatch(ServerDelegate(c), TASK, AGENT) == "delegate:E-CAPACITY"
    assert breaker.state("gsd-server") == "open"
    with pytest.raises(SwarmError) as e:
        ServerDelegate(c).dispatch(TASK, AGENT)
    assert e.value.code is ErrorCode.E_CAPACITY


def test_module_level_from_env_matches_classmethod() -> None:
    from swarm import scheduler_delegate
    assert scheduler_delegate.from_env({}) is None
    assert scheduler_delegate.from_env({"SWARM_SCHEDULER_DELEGATE": "off"}) is None
    client = GsdServerClient("http://127.0.0.1:1", "tok", timeout_s=1)
    d = scheduler_delegate.from_env({"SWARM_SCHEDULER_DELEGATE": "gsd-server"}, client=client)
    assert isinstance(d, scheduler_delegate.ServerDelegate)
    with pytest.raises(SwarmError) as excinfo:
        scheduler_delegate.from_env({"SWARM_SCHEDULER_DELEGATE": "gsd-server", "GSD_SERVER_TOKEN": ""})
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        scheduler_delegate.from_env({"SWARM_SCHEDULER_DELEGATE": "bogus"})
    assert excinfo.value.code is ErrorCode.E_INPUT
