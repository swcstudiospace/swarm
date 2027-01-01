"""Append-only JSONL run log (the logger unit) — local stand-in for NATS/OTel.

Emits structured logs at every phase of init, lifecycle, run loop (via log_phase) +
end-of-run summary reports (via log_summary).

Every agent script + swarm_run + hooks + subagent_lifecycle use it for causal audit by correlation_id.
Logging paths spec lives in swarm.paths.logging_paths().

The canonical log is ``<swarm_dir>/events.jsonl``. It rotates to a sibling gzip archive named
``events-YYYYMMDD-HHMMSS-<seq>.jsonl.gz`` when it exceeds ``SWARM_EVENTS_MAX_BYTES`` (default 67108864) or is older
than ``SWARM_EVENTS_ROTATE_AGE_S`` (positive int seconds, default 604800).
Rotation holds an exclusive lock on the state directory and appends hold it shared, so concurrent emitters rotate once
and no record lands in a file that is being compressed. After each rotation archives are pruned to
at most ``SWARM_EVENTS_MAX_ARCHIVES`` files (positive int, default 20) and to ``SWARM_EVENTS_RETENTION_DAYS`` days
(positive number, default 30); invalid or non-positive values fall back to the defaults. Readers scan archives in
chronological name order before the fresh ``events.jsonl``.
"""
import calendar
import gzip
import json
import logging
import os
import re
import shutil
import time
import uuid
import zlib
from collections.abc import Callable, Iterator, Mapping
from itertools import chain, count
from pathlib import Path
from typing import Any

from .atomic_file import dir_lock
from .continuum import kernel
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
        clean.update(
            (key, value)
            for key in _ID_KEYS
            if isinstance(value := plain.get(key), str) and key in clean and ID_RE.fullmatch(value)
        )
    return clean

DEFAULT_EVENTS_MAX_BYTES = 67108864
DEFAULT_EVENTS_ROTATE_AGE_S = 604800
DEFAULT_EVENTS_MAX_ARCHIVES = 20
DEFAULT_EVENTS_RETENTION_DAYS = 30
_RUN_DIGEST_TYPES = ("swarm.run.completed", "swarm.run.escalated", "swarm.run.stalled", "swarm.run.started")
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "swarm.event.v1.json"
_SCHEMA_CACHE: dict[str, Any] | None = None
_ARCHIVE_RE = re.compile(r"^events-(\d{8}-\d{6})-(\d+)\.jsonl\.gz$")


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 and value == value and value != float("inf") else default


def _events_rotate_age_s() -> int:
    return _positive_int_env("SWARM_EVENTS_ROTATE_AGE_S", DEFAULT_EVENTS_ROTATE_AGE_S)


def _events_max_archives() -> int:
    return _positive_int_env("SWARM_EVENTS_MAX_ARCHIVES", DEFAULT_EVENTS_MAX_ARCHIVES)


def _events_retention_days() -> float:
    return _positive_float_env("SWARM_EVENTS_RETENTION_DAYS", float(DEFAULT_EVENTS_RETENTION_DAYS))


def _archive_sort_key(path: Path) -> tuple[str, int, str]:
    match = _ARCHIVE_RE.match(path.name)
    if match:
        return (match.group(1), int(match.group(2)), path.name)
    return ("", 0, path.name)


def _archive_paths(log_file: Path) -> list[Path]:
    if log_file.name != "events.jsonl":
        return []
    try:
        return sorted(log_file.parent.glob("events-*.jsonl.gz"), key=_archive_sort_key)
    except OSError:
        return []


def _event_files(log_file: Path) -> list[Path]:
    files = _archive_paths(log_file)
    if log_file.exists():
        files.append(log_file)
    return files


def _file_lines(path: Path) -> Iterator[str]:
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                yield from fh
        else:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                yield from fh
    except (OSError, EOFError, zlib.error):
        # A retention cleanup may remove an archive while a reader is scanning; skip it and continue.
        return


def _iter_event_lines(log_file: Path) -> Iterator[str]:
    yield from chain.from_iterable(map(_file_lines, _event_files(log_file)))


def _archive_name_timestamp(path: Path) -> float | None:
    """UTC epoch seconds encoded in an archive's ``events-YYYYMMDD-HHMMSS-seq.jsonl.gz`` name, if any."""
    match = _ARCHIVE_RE.match(path.name)
    if not match:
        return None
    try:
        return float(calendar.timegm(time.strptime(match.group(1), "%Y%m%d-%H%M%S")))
    except ValueError:
        return None


def _cleanup_archives(log_file: Path) -> None:
    """Retention cleanup: drop archives beyond the count cap or older than the retention window."""
    archives = _archive_paths(log_file)
    max_archives = _events_max_archives()
    cutoff = time.time() - _events_retention_days() * 86400.0

    def prune(index: int, path: Path) -> None:
        over_count = len(archives) - index > max_archives
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        named = _archive_name_timestamp(path)
        old = (min(mtime, named) if named is not None else mtime) < cutoff
        if over_count or old:
            try:
                path.unlink()
            except OSError:
                pass

    kernel.each_star(prune, enumerate(archives))


def _schema() -> dict[str, Any]:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is None:
        try:
            loaded = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {"properties": {}, "allOf": []}
        if not isinstance(loaded, dict):
            loaded = {"properties": {}, "allOf": []}
        _SCHEMA_CACHE = loaded
    return _SCHEMA_CACHE


def _json_type_ok(value: object, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _validate_schema(value: object, schema: object, path: str, problems: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    if isinstance(expected, str):
        if not _json_type_ok(value, expected):
            problems.append(f"{path} must be {expected}")
            return
    elif isinstance(expected, list):
        if not any(isinstance(entry, str) and _json_type_ok(value, entry) for entry in expected):
            problems.append(f"{path} has wrong type")
            return
    if "const" in schema and value != schema["const"]:
        problems.append(f"{path} must equal {schema['const']!r}")
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        problems.append(f"{path} is not an allowed value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            problems.append(f"{path} must be >= {minimum}")
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            def check_item(index: int, entry: object) -> None:
                _validate_schema(entry, items, f"{path}[{index}]", problems)

            kernel.each_star(check_item, enumerate(value))
    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            problems.extend(f"{path}.{key} is required" for key in required if isinstance(key, str) and key not in value)
        properties = schema.get("properties")
        if isinstance(properties, dict):
            # comprehension, not a generator: this runs on every emit and a generator adds a frame switch per part
            [_validate_schema(value[key], sub, f"{path}.{key}", problems) for key, sub in properties.items() if key in value]  # type: ignore[func-returns-value]
        additional = schema.get("additionalProperties")
        if isinstance(additional, dict):
            def check_additional(key: object, entry: object) -> None:
                if not (isinstance(properties, dict) and key in properties):
                    _validate_schema(entry, additional, f"{path}.{key}", problems)

            kernel.each_star(check_additional, value.items())
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        [_validate_schema(value, sub, path, problems) for sub in all_of]  # type: ignore[func-returns-value]
    condition = schema.get("if")
    consequence = schema.get("then")
    if isinstance(condition, dict) and isinstance(consequence, dict):
        condition_problems: list[str] = []
        _validate_schema(value, condition, path, condition_problems)
        if not condition_problems:
            _validate_schema(value, consequence, path, problems)


def _validate_event(record: Mapping[str, Any]) -> None:
    # list comprehensions, not generators: this runs on every emit and they cost no frame per part
    problems: list[str] = [f"{key} is required" for key in ("ts", "type", "source", "payload", "msg_id") if key not in record]
    problems += [
        f"{key} must be a non-empty string"
        for key in ("ts", "type", "source", "msg_id")
        if not (isinstance(value := record.get(key), str) and value)
    ]
    problems += [
        f"{key} is required" if key not in record else f"{key} must be a string or null"
        for key in ("correlation_id", "task_id")
        if key not in record or not (record.get(key) is None or isinstance(record.get(key), str))
    ]
    if not isinstance(record.get("payload"), dict):
        problems.append("payload must be an object")
    schema = _schema()
    event_type = record.get("type")
    type_enum = schema.get("properties", {}).get("type", {}).get("enum", [])
    if isinstance(event_type, str) and event_type in (type_enum if isinstance(type_enum, list) else []):
        branches = schema.get("allOf", [])
        if isinstance(branches, list):
            matching = next(
                (
                    branch
                    for branch in branches
                    if isinstance(branch, dict)
                    and branch.get("if", {}).get("properties", {}).get("type", {}).get("const") == event_type
                ),
                None,
            )
            if matching is not None:
                _validate_schema(record, matching.get("then"), "event", problems)
    if problems:
        from .errors import ErrorCode, SwarmError
        raise SwarmError(ErrorCode.E_INPUT, f"invalid event {event_type!r}: " + "; ".join(problems))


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
    candidates = (log_file.with_name(f"events-{stamp}-{seq}.jsonl.gz") for seq in count(1))
    dest = next(candidate for candidate in candidates if not candidate.exists())
    tmp = log_file.with_name(f".{dest.name}.tmp-{uuid.uuid4().hex}")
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


def _rotation_due(log_file: Path) -> bool:
    stat = log_file.stat()
    if stat.st_size > _events_max_bytes():
        return True
    return stat.st_size > 0 and (time.time() - stat.st_mtime) >= _events_rotate_age_s()


def _maybe_rotate(log_file: Path) -> None:
    """Fail-open rotation by SWARM_EVENTS_MAX_BYTES or SWARM_EVENTS_ROTATE_AGE_S, then prune archives by
    SWARM_EVENTS_MAX_ARCHIVES and SWARM_EVENTS_RETENTION_DAYS (invalid/non-positive values fall back to defaults)."""
    try:
        if not _rotation_due(log_file):
            return
        with dir_lock(log_file.parent):
            if _rotation_due(log_file):  # a peer may have rotated while this one waited
                _rotate_events_file(log_file)
                _cleanup_archives(log_file)
    except Exception:  # noqa: BLE001 - rotation must never lose or block the record being emitted
        pass


def digest_events(path: str | Path) -> dict[str, Any]:
    """Tolerant JSONL digest of the rotated event stream; a missing file is empty.

    A directory means its ``events.jsonl`` plus sibling ``events-*.jsonl.gz`` archives (oldest first). A direct
    ``events.jsonl`` path also includes its sibling archives; a direct archive path digests only that archive.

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

    def tally(line: str) -> None:
        nonlocal records
        if not line.strip():
            return
        try:
            rec = json.loads(line)
        except ValueError:  # torn trailing line: skip, never fail the digest
            return
        if not isinstance(rec, dict):
            return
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

    kernel.each(tally, _iter_event_lines(log_file))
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
    _validate_event(record)
    if state_dir is not None:
        log_file = Path(state_dir) / "events.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
    else:
        log_file = _log_file(root, create=True)
    _maybe_rotate(log_file)
    with dir_lock(log_file.parent, shared=True):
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
    """Read matched records in order: sibling ``events-*.jsonl.gz`` archives oldest-first, then fresh ``events.jsonl``.
    Torn or non-object lines and archives removed mid-scan are skipped; a missing log yields an empty list."""
    log_file = Path(state_dir) / "events.jsonl" if state_dir is not None else _log_file(root, create=False)
    if not _event_files(log_file):
        return []
    out: list[dict[str, Any]] = []
    skipped = 0

    def collect(line: str) -> None:
        nonlocal skipped
        if not line.strip():
            return
        try:
            rec = json.loads(line)
        except ValueError:  # a torn trailing line from a crash mid-append must not fail every reader (telemetry skips it too)
            skipped += 1
            return
        if not isinstance(rec, dict):
            skipped += 1
            return
        if correlation_id and rec.get("correlation_id") != correlation_id:
            return
        if task_id and rec.get("task_id") != task_id:
            return
        if event_type and rec.get("type") != event_type:
            return
        out.append(rec)

    kernel.each(collect, _iter_event_lines(log_file))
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
