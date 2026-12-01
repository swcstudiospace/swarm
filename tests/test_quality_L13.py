"""Quality lane L13 regressions: a torn multibyte tail in the run log, and caller extras that cannot overwrite the reserved
error-aggregate fields."""
from __future__ import annotations

import time
from pathlib import Path

from swarm import observability
from swarm.runlog import _log_file, emit, read_events

CORR = "quality-l13-corr"
SID = "subagent-t1-0123456789ab-1700000000000"


def test_emit_error_agg_caller_extra_cannot_overwrite_ts(tmp_path: Path) -> None:
    result = observability.emit_error_agg(SID, {"errors": 1}, task_id="t1", corr=CORR, root=tmp_path, dry_run=True, ts=1)

    assert result["written"] is True
    assert result["payload"]["ts"] != 1
    assert abs(result["payload"]["ts"] - time.time()) < 60


def test_read_events_skips_a_torn_multibyte_tail(tmp_path: Path) -> None:
    emit("quality.probe", {"n": 1}, source="test", correlation_id=CORR, root=tmp_path, tee=False)
    torn = '{"type": "quality.torn", "payload": "\u20ac'.encode("utf-8")[:-1]  # the euro sign cut inside its last byte
    with _log_file(tmp_path, create=False).open("ab") as handle:
        handle.write(torn)  # no newline: a crash mid-append

    records = read_events(root=tmp_path)

    assert [r["type"] for r in records] == ["quality.probe"]
