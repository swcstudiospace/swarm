"""Append-only JSONL run log (the logger unit) — local stand-in for NATS/OTel.

Emits structured logs at every phase of init, lifecycle, run loop (via log_phase) +
end-of-run summary reports (via log_summary).

Every agent script + swarm_run + hooks + subagent_lifecycle use it for causal audit by correlation_id.
Logging paths spec lives in swarm.paths.logging_paths().
"""
import gzip
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .paths import append_text, swarm_dir
from .redact import redact


def _log_file(root: str | Path | None, *, create: bool) -> Path:
    return swarm_dir(root, create=create) / "events.jsonl"


def redact_leases(value: object) -> object:
    """A copy of `value` without substrate lease ids. A lease id is the holder's fencing token (LEASE-02): the Task Store
    mirrors it in notes.lease for A01's own release, and no run-log record, nor its tee, carries it. A task row carries it
    twice, in `notes_json` and in the raw `notes` JSON text."""
    if isinstance(value, dict):
        return {k: redact_leases(v) for k, v in value.items() if k != "lease_id"}
    if isinstance(value, (list, tuple)):
        return [redact_leases(v) for v in value]
    if isinstance(value, str) and '"lease_id"' in value:
        try:
            return json.dumps(redact_leases(json.loads(value)))
        except ValueError:
            return value
    return value


# Identifier fields are validated identifiers, not free text (the top-level `task_id` / `correlation_id` of a record are not redacted
# either), and readers join on them (`telemetry.derive_snapshot` keys activity, handover and timeout state by `run_id`): a token-shaped
# task id such as `sk-onboarding-flow-v2` must survive redaction instead of becoming `[REDACTED].a1`. Only free text is redacted.
_ID_KEYS = ("run_id", "handover_id", "task_id", "parent_id", "correlation_id")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


# swarm.redact.redact is untyped (returns Any); the Callable annotation keeps its call site typed.
_redact: Callable[..., object] = redact


def _redact_payload(payload: Mapping[str, object]) -> object:
    plain = redact_leases(payload)
    clean = _redact(plain)
    if isinstance(plain, dict) and isinstance(clean, dict):
        for key in _ID_KEYS:
            value = plain.get(key)
            if isinstance(value, str) and key in clean and ID_RE.fullmatch(value):
                clean[key] = value
    return clean

DEFAULT_EVENTS_MAX_BYTES = 67108864
_RUN_DIGEST_TYPES = ("swarm.run.completed", "swarm.run.escalated", "swarm.run.stalled", "swarm.run.started")


def _events_max_bytes() -> int:
    raw = os.environ.get("SWARM_EVENTS_MAX_BYTES")
    if raw is None:
        return DEFAULT_EVENTS_MAX_BYTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_EVENTS_MAX_BYTES
    return value if value > 0 else DEFAULT_EVENTS_MAX_BYTES


def _rotate_events_file(log_file: Path) -> None:
    """Gzip `log_file` to events-<UTC YYYYMMDD-HHMMSS>-<seq>.jsonl.gz beside it, then remove the original.

    Nothing is deleted until the compressed copy is complete and in place; `seq` starts at 1 and increments
    while the name already exists (two rotations in one second). Raises on failure: the caller falls back
    to a plain append with the original still intact.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    seq = 1
    while True:
        dest = log_file.with_name(f"events-{stamp}-{seq}.jsonl.gz")
        if not dest.exists():
            break
        seq += 1
    tmp = log_file.with_name(f".{dest.name}.tmp-{os.getpid()}")
    try:
        with log_file.open("rb") as src, gzip.open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    log_file.unlink()


def _maybe_rotate(log_file: Path) -> None:
    """Fail-open rotation: any error leaves the plain append to proceed against the existing file."""
    try:
        if log_file.stat().st_size > _events_max_bytes():
            _rotate_events_file(log_file)
    except Exception:  # noqa: BLE001 - rotation must never lose or block the record being emitted
        pass


def digest_events(path: str | Path) -> dict[str, Any]:
    """Tolerant JSONL digest of an events file (a directory means its events.jsonl); a missing file is empty.

    Returns {"records", "by_type", "engine", "days"}: `by_type` counts swarm.run.started/completed/
    escalated/stalled when present, `engine` counts `payload.engine` (falling back to `engine.*` record
    types, counted under the suffix), and `days` counts records per UTC date from their `ts`. Torn or
    non-object lines are skipped, as in `read_events`.
    """
    log_file = Path(path)
    if log_file.is_dir():
        log_file = log_file / "events.jsonl"
    by_type: dict[str, int] = {}
    engine: dict[str, int] = {}
    days: dict[str, int] = {}
    records = 0
    if log_file.exists():
        for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:  # torn trailing line: skip, never fail the digest
                continue
            if not isinstance(rec, dict):
                continue
            records += 1
            rtype = rec.get("type")
            if rtype in _RUN_DIGEST_TYPES:
                by_type[rtype] = by_type.get(rtype, 0) + 1
            payload = rec.get("payload")
            engine_name: object = payload.get("engine") if isinstance(payload, dict) else None
            if not (isinstance(engine_name, str) and engine_name):
                engine_name = rtype[len("engine."):] if isinstance(rtype, str) and rtype.startswith("engine.") else None
            if isinstance(engine_name, str) and engine_name:
                engine[engine_name] = engine.get(engine_name, 0) + 1
            ts = rec.get("ts")
            if isinstance(ts, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ts[:10]):
                day = ts[:10]
                days[day] = days.get(day, 0) + 1
    return {"records": records,
            "by_type": {k: by_type[k] for k in sorted(by_type)},
            "engine": {k: engine[k] for k in sorted(engine)},
            "days": {k: days[k] for k in sorted(days)}}


def emit(event_type: str, payload: Mapping[str, object], *, source: str, correlation_id: str | None = None,
         task_id: str | None = None, node_id: str | None = None, root: str | Path | None = None, tee: bool = True,
         state_dir: str | Path | None = None) -> dict[str, Any]:
    """Append one record to the run log; `tee=False` (dry runs) keeps it local and never sends it to substrate. Lease ids
    are dropped from the payload (`redact_leases`), then secrets are replaced (`redact.redact`) in everything but the identifier
    fields `_ID_KEYS`; the caller's own payload object is left as it is. A validated `node_id` is stamped onto the
    record payload (never a new top-level record key, so the record shape stays stable); an invalid one is dropped.
    `state_dir` names the state directory itself, for a caller that knows its own (a store via its db path):
    the record lands in that directory's events.jsonl directly, without the cwd/git resolution `root` goes through."""
    if state_dir is not None:
        log_file = Path(state_dir) / "events.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
    else:
        log_file = _log_file(root, create=True)
    valid_node_id: str | None = None
    if node_id is not None:
        from .correlation import validate_id  # lazy: correlation is dependency-free, this keeps the cycle impossible
        valid_node_id = validate_id(node_id, "node_id")
    clean_payload = _redact_payload(payload)
    if valid_node_id is not None and isinstance(clean_payload, dict):
        clean_payload["node_id"] = valid_node_id
    record: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "type": event_type,
        "source": source,
        "correlation_id": correlation_id,
        "task_id": task_id,
        "payload": clean_payload,
        "msg_id": uuid.uuid4().hex,
    }
    _maybe_rotate(log_file)
    append_text(log_file, json.dumps(record, ensure_ascii=False) + "\n")
    if not tee:
        return record
    try:  # substrate tee (ADR 0001 S1): after the local write, fail-open, a no-op without SUBSTRATE_URL
        from .substrate_tee import tee as tee_record
        tee_record(record, root)
    except Exception:  # noqa: BLE001 - the local log is the source of truth; the tee never disturbs it
        pass
    return record


def read_events(*, correlation_id: str | None = None, task_id: str | None = None,
                event_type: str | None = None, root: str | Path | None = None,
                state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    log_file = Path(state_dir) / "events.jsonl" if state_dir is not None else _log_file(root, create=False)
    if not log_file.exists():
        return []
    out: list[dict[str, Any]] = []
    skipped = 0
    for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:  # a torn trailing line from a crash mid-append must not fail every reader (telemetry skips it too)
            skipped += 1
            continue
        if correlation_id and rec.get("correlation_id") != correlation_id:
            continue
        if task_id and rec.get("task_id") != task_id:
            continue
        if event_type and rec.get("type") != event_type:
            continue
        out.append(rec)
    if skipped:
        logging.getLogger(__name__).warning("skipped %d undecodable line(s) in %s", skipped, log_file)
    return out


def log_phase(phase: str, payload: Mapping[str, object], *, source: str = "swarm", correlation_id: str | None = None,
              task_id: str | None = None, root: str | Path | None = None, tee: bool = True) -> dict[str, Any]:
    """Logger unit: emit structured log at a run phase (e.g. 'init', 'reconcile', 'dispatch', 'execute', 'summary').
    Every phase of init/lifecycle/run gets a typed event in events.jsonl.
    """
    p = {"phase": phase, **(payload or {})}
    return emit(f"phase.{phase}", p, source=source, correlation_id=correlation_id, task_id=task_id, root=root, tee=tee)


def log_summary(report: Mapping[str, object], *, source: str = "swarm_run", correlation_id: str | None = None,
                root: str | Path | None = None, tee: bool = True) -> dict[str, Any]:
    """Logger unit: emit end-of-run summary report (counts, complete, escalated, timings, log excerpts).
    Called at lifecycle end.
    """
    return emit("run.summary", report, source=source, correlation_id=correlation_id, root=root, tee=tee)
