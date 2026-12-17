"""Offline external fakes: deterministic responses, error injection, state and full offline suite."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from swarm.external_fakes import (
    FakeCi,
    FakeLinear,
    FakeMuse,
    FakeNotion,
    FakeOmp,
    all_offline_fakes,
)


def _req(url: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            payload = json.loads(resp.read())
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read())
        return exc.code, payload


def test_muse_verdict_and_fail_next():
    with FakeMuse() as muse:
        status, body = _req(muse.base_url + "/api/muse/verdict")
        assert status == 200
        assert body == {"findings": [], "score": 5}
        muse.set_verdict(3, [{"id": "F-1", "path": "x.py"}])
        status, body = _req(muse.base_url + "/api/muse/verdict")
        assert status == 200
        assert body == {"findings": [{"id": "F-1", "path": "x.py"}], "score": 3}
        muse.fail_next(503)
        status, body = _req(muse.base_url + "/api/muse/verdict")
        assert status == 503
        assert body == {"error": "injected", "status": 503}
        status, body = _req(muse.base_url + "/api/muse/verdict")
        assert status == 200
        assert muse.requests[-1][0] == "GET"
        assert muse.requests[-1][1] == "/api/muse/verdict"


def test_ci_checks_and_rerun_counter():
    with FakeCi() as ci:
        ci.set_checks([{"name": "test", "status": "completed", "conclusion": "success"}])
        status, body = _req(ci.base_url + "/api/checks")
        assert status == 200
        assert body == {"checks": [{"name": "test", "status": "completed", "conclusion": "success"}]}
        status, body = _req(ci.base_url + "/api/checks/rerun", method="POST", body={})
        assert status == 200
        assert body == {"reruns": 1}
        assert ci.reruns == 1
        ci.fail_next(500)
        status, body = _req(ci.base_url + "/api/checks")
        assert status == 500
        assert body == {"error": "injected", "status": 500}
        status, _ = _req(ci.base_url + "/api/checks")
        assert status == 200
        assert ci.requests[-1][0] == "GET"
        assert ci.requests[-1][1] == "/api/checks"


def test_notion_create_read_update_and_conflict():
    with FakeNotion() as notion:
        status, body = _req(notion.base_url + "/v1/pages", "POST", {"id": "p1", "properties": {"Status": "Draft"}})
        assert status == 201
        assert body == {"id": "p1", "properties": {"Status": "Draft"}}
        status, _ = _req(notion.base_url + "/v1/pages", "POST", {"id": "p1", "properties": {}})
        assert status == 409
        status, body = _req(notion.base_url + "/v1/pages/p1")
        assert status == 200
        assert body["properties"]["Status"] == "Draft"
        status, body = _req(notion.base_url + "/v1/pages/p1", "PATCH", {"properties": {"Status": "Done"}})
        assert status == 200
        assert body["properties"] == {"Status": "Done"}
        assert notion.page("p1") == {"id": "p1", "properties": {"Status": "Done"}}
        status, _ = _req(notion.base_url + "/v1/pages/missing")
        assert status == 404
        status, _ = _req(notion.base_url + "/v1/pages/missing", "PATCH", {"properties": {}})
        assert status == 404
        notion.fail_next(503)
        status, body = _req(notion.base_url + "/v1/pages/p1")
        assert status == 503
        assert body["status"] == 503
        assert notion.requests[-1][:2] == ("GET", "/v1/pages/p1")


def test_linear_create_conflict_update_and_injected_429():
    with FakeLinear() as linear:
        status, body = _req(linear.base_url + "/v1/issues", "POST", {"id": "SPE-1", "fields": {"state": "Todo"}})
        assert status == 201
        assert body == {"id": "SPE-1", "fields": {"state": "Todo"}}
        status, _ = _req(linear.base_url + "/v1/issues", "POST", {"id": "SPE-1", "fields": {}})
        assert status == 409
        status, body = _req(linear.base_url + "/v1/issues/SPE-1", "PATCH", {"fields": {"state": "Done"}})
        assert status == 200
        assert body["fields"] == {"state": "Done"}
        linear.fail_next(429)
        status, body = _req(linear.base_url + "/v1/issues/SPE-1")
        assert status == 429
        assert body["status"] == 429
        status, body = _req(linear.base_url + "/v1/issues/SPE-1")
        assert status == 200
        assert linear.issue("SPE-1") == {"id": "SPE-1", "fields": {"state": "Done"}}
        status, _ = _req(linear.base_url + "/v1/issues/missing")
        assert status == 404


def test_omp_records_triggers():
    with FakeOmp() as omp:
        status, body = _req(omp.base_url + "/trigger", "POST", {"kind": "omp.trigger", "task": "build"})
        assert status == 200
        assert body == {"ok": True}
        status, body = _req(omp.base_url + "/triggers")
        assert status == 200
        assert body == {"triggers": [{"kind": "omp.trigger", "task": "build"}]}
        assert omp.triggers == [{"kind": "omp.trigger", "task": "build"}]
        omp.fail_next(502)
        status, body = _req(omp.base_url + "/trigger", "POST", {"task": "second"})
        assert status == 502
        assert body == {"error": "injected", "status": 502}
        status, body = _req(omp.base_url + "/triggers")
        assert status == 200
        assert body == {"triggers": [{"kind": "omp.trigger", "task": "build"}]}
        assert omp.requests[-1][1] == "/triggers"


def test_all_offline_fakes_context_manager_and_loopback_urls():
    with all_offline_fakes() as fakes:
        assert set(fakes) == {"muse", "ci", "notion", "linear", "omp"}
        for fake in fakes.values():
            url = fake.base_url
            assert url.startswith("http://127.0.0.1:")
            status, _ = _req(url + "/api/muse/verdict" if isinstance(fake, FakeMuse) else url + "/api/checks")
            assert status in (200, 404)
        status, body = _req(fakes["omp"].base_url + "/trigger", "POST", {"task": "t"})
        assert status == 200 and body == {"ok": True}
    assert fakes["muse"]._server is None  # stopped on exit
