"""Per-graph presence from heartbeat activity + lease holders (X4).

Covers PLAN §X4 for ``swarm/presence.py`` and the ``orch_status`` presence
section: live/dead heartbeat mapping against TTLs, dead lanes yielding
W6 ``waiting-on-lane`` candidates with last-seen attached, per-graph
rendering, and the advisory ``orch_status`` payload. No substrate, no I/O
beyond tmp dirs.
"""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path

from swarm import presence
from swarm.presence import (
    WAITING_ON_LANE,
    LanePresence,
    derive,
    is_alive,
    lane_last_seen,
    parse_ts,
    presence_block,
    waiting_on_lane,
)

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_700_000_000.0


def _ts(wall: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall))


def _lease(graph="g1", agent="A05", session="s1", at=NOW - 10, ttl=900):
    return {"graph_id": graph, "agent": agent, "session_id": session, "lease_id": "L1", "ttl_s": ttl, "at": at}


def _task(task_id, lease=None, agent="A05"):
    return {"task_id": task_id, "agent_id": agent, "notes_json": {"lease": lease} if lease is not None else {}}


def _hb(task_id, wall, run_id=None):
    return {
        "ts": _ts(wall),
        "type": "swarm.run.heartbeat",
        "source": "t",
        "correlation_id": "c",
        "task_id": task_id,
        "payload": {"run_id": run_id or task_id, "agent": "A05"},
    }


def _act(task_id, wall):
    rec = _hb(task_id, wall)
    rec["type"] = "swarm.run.activity"
    return rec


# --- stamp parsing -----------------------------------------------------------


def test_parse_ts_round_trips_runlog_format():
    assert parse_ts(_ts(NOW)) == NOW


def test_parse_ts_rejects_non_stamps():
    assert parse_ts(None) is None
    assert parse_ts(NOW) is None
    assert parse_ts("not-a-ts") is None
    assert parse_ts("2026-13-99T99:99:99Z") is None


# --- live/dead mapping -------------------------------------------------------


def test_recent_heartbeat_is_alive():
    lanes = derive([_task("t1", _lease(at=NOW - 10))], [_hb("t1", NOW - 5)], NOW)
    assert len(lanes) == 1
    lane = lanes[0]
    assert lane.alive is True and lane.reason is None
    assert lane.last_seen_wall == NOW - 5


def test_stale_heartbeat_is_dead():
    lanes = derive([_task("t1", _lease(at=NOW - 2000))], [_hb("t1", NOW - 2000)], NOW)
    (lane,) = lanes
    assert lane.alive is False
    assert lane.reason == "heartbeat-stale"
    assert lane.last_seen_wall == NOW - 2000


def test_activity_event_counts_as_signal():
    lanes = derive([_task("t1")], [_act("t1", NOW - 5)], NOW)
    (lane,) = lanes
    assert lane.alive is True and lane.last_seen_wall == NOW - 5


def test_lease_mirror_alone_is_signal():
    (lane,) = derive([_task("t1", _lease(at=NOW - 30))], [], NOW)
    assert lane.alive is True


def test_run_id_attempt_suffix_maps_to_lane():
    lanes = derive([_task("t1", _lease(at=NOW - 2000))], [_hb("other", NOW - 5, run_id="t1.a2")], NOW)
    assert lanes[0].alive is True


def test_malformed_stamps_and_tasks_are_skipped_fail_open():
    lanes = derive(
        [_task("t1", _lease(at=NOW - 5)), {"task_id": "", "notes_json": {}}, "not-a-task", _task("t2")],
        [
            {"ts": "bogus", "type": "swarm.run.heartbeat", "task_id": "t1", "payload": {}},
            {"type": "swarm.run.heartbeat", "task_id": "t1", "payload": {}, "ts": _ts(NOW - 3)},
            "not-a-record",
        ],
        NOW,
    )
    by_id = {lane.task_id: lane for lane in lanes}
    assert set(by_id) == {"t1", "t2"}
    assert by_id["t1"].alive is True and by_id["t1"].last_seen_wall == NOW - 3
    assert by_id["t2"].alive is False and by_id["t2"].reason == "no-signal"


def test_future_stamp_counts_as_alive():
    assert is_alive(NOW + 60, 900, NOW) is True
    assert is_alive(None, 900, NOW) is False
    assert lane_last_seen(None, []) is None
    assert lane_last_seen({"at": -5}, []) is None


# --- TTLs --------------------------------------------------------------------


def test_lane_ttl_beats_default():
    alive = derive([_task("t1", _lease(at=NOW - 100, ttl=3600))], [], NOW)
    assert alive[0].alive is True and alive[0].ttl_s == 3600
    dead = derive([_task("t1", _lease(at=NOW - 100, ttl=60))], [], NOW)
    assert dead[0].alive is False


def test_missing_or_bad_ttl_falls_back_to_default():
    for lease in (None, {}, {"ttl_s": 0}, {"ttl_s": -5}, {"ttl_s": "x"}):
        (lane,) = derive([_task("t1", lease)], [], NOW - 100 if lease else NOW)
        assert lane.ttl_s == presence.DEFAULT_TTL_S == 900


# --- waiting-on-lane ---------------------------------------------------------


def test_dead_lane_yields_waiting_on_lane_with_last_seen():
    lanes = derive([_task("t1", _lease(at=NOW - 2000))], [_hb("t1", NOW - 1500)], NOW)
    assert lanes[0].alive is False
    (cand,) = waiting_on_lane(lanes, NOW)
    assert cand["kind"] == "lease"  # a read-only W6 taxonomy kind
    detail = cand["detail"]
    assert detail["reason"] == WAITING_ON_LANE
    assert detail["lane"] == "t1"
    assert detail["graph"] == "g1"
    assert detail["last_seen_wall"] == NOW - 1500
    assert detail["last_seen_age_s"] == 1500
    assert detail["ttl_s"] == 900


def test_unknown_lane_yields_no_candidate():
    lanes = [LanePresence("t9", "g1", None, None, False, None, 900, "no-signal")]
    assert waiting_on_lane(lanes, NOW) == []
    assert waiting_on_lane(derive([_task("t1", _lease(at=NOW - 5))], [], NOW), NOW) == []


# --- presence block ----------------------------------------------------------


def test_presence_groups_per_graph_with_sessions():
    tasks = [
        _task("t1", _lease(graph="g1", session="s1", at=NOW - 5)),
        _task("t2", _lease(graph="g1", session="s1", at=NOW - 5000)),
        _task("t3", _lease(graph="g2", session="s2", at=NOW - 5000)),
        _task("t4"),
    ]
    block = presence_block(tasks, [], NOW)
    assert set(block["graphs"]) == {"g1", "g2", presence.UNBOUND_GRAPH}
    assert block["graphs"]["g1"]["alive"] == ["t1"]
    assert block["graphs"]["g1"]["dead"] == ["t2"]
    assert block["graphs"]["g1"]["sessions"] == ["s1"]
    assert block["graphs"]["g2"]["dead"] == ["t3"]
    assert block["graphs"][presence.UNBOUND_GRAPH]["unknown"] == ["t4"]
    assert {c["detail"]["lane"] for c in block["waiting_on_lane"]} == {"t2", "t3"}
    assert "2 alive" not in block["summary"]
    assert block["summary"] == ("presence: 3 graph(s), 1 alive / 2 dead / 1 unknown lane(s); 2 waiting-on-lane")
    assert len(block["lanes"]) == 4


def test_presence_block_is_plain_json_data():
    import json

    block = presence_block([_task("t1", _lease(at=NOW - 5))], [_hb("t1", NOW - 5)], NOW)
    json.dumps(block)  # must serialize without custom encoders


# --- orch_status render ------------------------------------------------------


def _load_orch_status():
    spec = importlib.util.spec_from_file_location("orch_status_presence_under_test", ROOT / "scripts" / "orch_status.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStore:
    def __init__(self, tasks):
        self._tasks = tasks

    def list(self, correlation_id=None, state=None):
        return self._tasks

    def ready(self, correlation_id):
        return []

    def latest_verdicts(self, task_id):
        return {}

    def required_gates(self, task_id):
        return []

    def missing_gates(self, task_id):
        return []


def _row(task_id, lease):
    return {
        "task_id": task_id,
        "agent_id": "A05",
        "state": "IN_PROGRESS",
        "dag_depth": 0,
        "attempt": 1,
        "rework_loops": 0,
        "depends_on": [],
        "outputs": [],
        "notes_json": {"lease": lease} if lease is not None else {},
    }


def test_presence_renders_in_orch_status_payload(monkeypatch, tmp_path):
    orch_status = _load_orch_status()
    store = _FakeStore([_row("t1", _lease(at=time.time() - 5)), _row("t2", _lease(at=time.time() - 5000))])
    monkeypatch.setattr(orch_status, "_open_read_store", lambda root: store)
    monkeypatch.setattr(orch_status, "latest_correlation", lambda root: "c-x")
    monkeypatch.setattr(orch_status, "read_events", lambda **kw: [])
    monkeypatch.setattr(orch_status, "_capability_state", lambda: {})
    ctx = orch_status.Ctx("A01", "orch_status", None, "c-x", False, tmp_path)

    payload = orch_status._status(ctx)

    assert "presence" in payload
    assert payload["presence"]["graphs"]["g1"]["alive"] == ["t1"]
    assert payload["presence"]["graphs"]["g1"]["dead"] == ["t2"]
    assert [c["detail"]["lane"] for c in payload["presence"]["waiting_on_lane"]] == ["t2"]
    assert "presence:" in payload["summary"]
    assert "waiting-on-lane: t2" in payload["summary"]


def test_presence_failure_never_fails_status(monkeypatch, tmp_path):
    orch_status = _load_orch_status()
    store = _FakeStore([_row("t1", _lease(at=time.time() - 5))])
    monkeypatch.setattr(orch_status, "_open_read_store", lambda root: store)
    monkeypatch.setattr(orch_status, "latest_correlation", lambda root: "c-x")
    monkeypatch.setattr(orch_status, "read_events", lambda **kw: (_ for _ in ()).throw(RuntimeError("log torn")))
    monkeypatch.setattr(orch_status, "_capability_state", lambda: {})
    ctx = orch_status.Ctx("A01", "orch_status", None, "c-x", False, tmp_path)

    payload = orch_status._status(ctx)

    assert payload["status"] == "ok"
    assert payload["presence"]["status"] == "unavailable"
    assert "presence:" in payload["summary"]
