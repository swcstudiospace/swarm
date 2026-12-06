"""X1 store-aware degradation: the tee spool (swarm/substrate_tee.py).

When the ledger/index POST path (/events) is down, tee() spools the built event locally with a ledger-pending
mark instead of dropping it; drain_spool() posts spooled rows on recovery with a reconciliation mark. Spooled
rows (seen.state ledger-pending + a tee_spool row) are distinguishable in the DB from posted rows (seen.state
sent, no spool row).

Reuses FakeSubstrate from tests/test_substrate_tee.py (that file is NOT edited here).
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from swarm import substrate_client, substrate_tee as tee_mod, workspace
from test_substrate_tee import CORR, GID_A, TOKEN, FakeSubstrate


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_")) or k.lower().endswith("_proxy")]:
        monkeypatch.delenv(k)  # an ambient proxy never leaks into a transport test
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    monkeypatch.setenv("SUBSTRATE_TOKEN", TOKEN)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for surface in tee_mod.AGENT_SURFACES.values():
        monkeypatch.setenv(workspace.server_var(surface), TOKEN)
    substrate_client.reset()
    tee_mod.reset()
    yield
    substrate_client.reset()
    tee_mod.reset()


@pytest.fixture()
def fake(monkeypatch):
    f = FakeSubstrate(bindings={CORR: GID_A})
    monkeypatch.setattr(substrate_client, "_open", f)
    return f


def _db(tmp_path):
    return tmp_path / ".swarm" / "substrate-tee.db"


def _rec(msg_id, source="A05@spool", corr=CORR):
    return {
        "type": "task.claimed",
        "source": source,
        "correlation_id": corr,
        "task_id": "T-spool",
        "payload": {"status": "ok"},
        "msg_id": msg_id,
    }


def _seen(tmp_path):
    con = sqlite3.connect(_db(tmp_path))
    rows = {r[0]: r[1] for r in con.execute("SELECT msg_id, state FROM seen")}
    con.close()
    return rows


def _spooled(tmp_path):
    con = sqlite3.connect(_db(tmp_path))
    rows = con.execute("SELECT surface, msg_id, body, attempts FROM tee_spool ORDER BY msg_id").fetchall()
    con.close()
    return rows


def _down(monkeypatch):
    """Kill only the ledger/index POST path: /events gets no answer, /mcp (graph lookups) keeps working."""
    orig = substrate_client.rest_post

    def _rest_post(path, body, env=None, **kw):
        if path == "/events":
            return None
        return orig(path, body, env, **kw)

    monkeypatch.setattr(substrate_client, "rest_post", _rest_post)


def test_ledger_down_spools_with_ledger_pending_mark(tmp_path, fake, monkeypatch):
    _down(monkeypatch)
    rec = _rec("spool-1")
    assert tee_mod.tee(rec, tmp_path) is False
    assert fake.events == []  # nothing reached the ledger
    rows = _spooled(tmp_path)
    assert len(rows) == 1
    surface, msg_id, text, _attempts = rows[0]
    assert (surface, msg_id) == ("swarm-a05-be", "spool-1")
    assert json.loads(text)["payload"]["correlation_id"] == CORR
    assert _seen(tmp_path) == {"spool-1": tee_mod.SPOOLED_STATE}
    assert tee_mod.SPOOLED_STATE != "sent"
    # a republish while spooled does not duplicate the spool row
    assert tee_mod.tee(dict(rec), tmp_path) is False
    assert len(_spooled(tmp_path)) == 1


def test_recovery_drains_with_reconciliation_marks_intact(tmp_path, fake, monkeypatch):
    with monkeypatch.context() as m:
        _down(m)
        for rec in (_rec("drain-1"), _rec("drain-2")):
            assert tee_mod.tee(rec, tmp_path) is False
        assert len(_spooled(tmp_path)) == 2
    res = tee_mod.drain_spool(tmp_path)
    assert res == {"drained": 2, "remaining": 0}
    assert len(fake.events) == 2
    by_msg = {e["payload"]["msg_id"]: e for e in fake.events}
    assert set(by_msg) == {"drain-1", "drain-2"}
    for body in by_msg.values():
        assert body["payload"]["reconciled"] is True
        assert body["payload"]["swarm_type"] == "task.claimed"
        assert body["payload"]["correlation_id"] == CORR
    assert _spooled(tmp_path) == []
    assert _seen(tmp_path) == {"drain-1": "sent", "drain-2": "sent"}


def test_spooled_vs_posted_distinguishable_in_db(tmp_path, fake, monkeypatch):
    assert tee_mod.tee(_rec("posted-1"), tmp_path) is True
    with monkeypatch.context() as m:
        _down(m)
        assert tee_mod.tee(_rec("spooled-1"), tmp_path) is False
    seen = _seen(tmp_path)
    assert seen["posted-1"] == "sent"
    assert seen["spooled-1"] == tee_mod.SPOOLED_STATE
    assert [r[1] for r in _spooled(tmp_path)] == ["spooled-1"]  # the posted row has no spool row


def test_drain_while_still_down_keeps_spool(tmp_path, fake, monkeypatch):
    _down(monkeypatch)
    assert tee_mod.tee(_rec("keep-1"), tmp_path) is False
    res = tee_mod.drain_spool(tmp_path)
    assert res == {"drained": 0, "remaining": 1}
    assert fake.events == []
    assert _seen(tmp_path) == {"keep-1": tee_mod.SPOOLED_STATE}
    assert [(r[1], r[3]) for r in _spooled(tmp_path)] == [("keep-1", 1)]
