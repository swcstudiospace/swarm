"""CDP-158-05: report one Swarm registry or MCP tool call to Agent Substrate as a `tool.receipt` event.

Off unless SUBSTRATE_CAPTURE_TOOLS is on and SUBSTRATE_URL is set. Arguments and results never leave the host: only the
sha256 digest of the canonical arguments and their redacted top-level key names do. Reports are posted in the background,
at most `MAX_PENDING` at once; what does not fit or is not accepted is counted in `dropped()`. Nothing here raises.
"""
from __future__ import annotations

import atexit
import collections
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from . import substrate_client, substrate_tee
from .redact import redact_text

_LOG = logging.getLogger(__name__)

CAPTURE_ENV = "SUBSTRATE_CAPTURE_TOOLS"
ACTION = "tool.receipt"
MAX_PENDING = 32
FLUSH_S = 2.0  # how long a short-lived process waits for its reports before it exits
_MAX_TOOL, _MAX_KEYS, _MAX_KEY = 200, 64, 100

_lock = threading.Lock()
_idle = threading.Condition(_lock)
_pending: set[threading.Thread] = set()
_pending_count = 0  # counted apart from _pending so a worker can start after the lock is released
_dropped = 0


def enabled(env: Mapping[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    return e.get(CAPTURE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def dropped() -> int:
    return _dropped


def _drop() -> None:
    global _dropped
    with _lock:
        _dropped += 1


def args_digest(args: object) -> str:
    """sha256 of the canonical JSON of the arguments (sorted keys, no spaces)."""
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()


def _event(tool: str, agent: str, args: object, outcome: str, duration_s: float, env: Mapping[str, str],
           surface: str) -> dict[str, Any]:
    # substrate attributes the member by tool name prefix, so every report carries `swarm_`
    name = redact_text(tool if tool.startswith("swarm_") else f"swarm_{tool}")[:_MAX_TOOL]
    keys: list[str] = []
    if isinstance(args, dict):
        for key in sorted(args, key=str)[:_MAX_KEYS]:  # sort and name by str() alike; dedupe after redaction
            redacted = redact_text(str(key))[:_MAX_KEY]
            if redacted and redacted not in keys:
                keys.append(redacted)
    duration_ms = max(0, round(duration_s * 1000))
    started = datetime.fromtimestamp(time.time() - max(0.0, duration_s), timezone.utc)
    summary = f"{name} {outcome} in {duration_ms} ms" + (f" (args: {', '.join(keys)})" if keys else "")
    corr = (env.get("SWARM_CORRELATION_ID") or "").strip() or "adhoc"
    return {
        "surface": surface, "kind": "tool.call", "actor": "agent", "summary": summary[:1000],
        "session_id": substrate_tee.session_id(agent, corr, env),
        "payload": {
            "action": ACTION, "call_id": uuid.uuid4().hex, "tool": name, "outcome": outcome,
            "started_at": started.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "duration_ms": duration_ms,
            "args_digest": args_digest(args), "args_keys": [key for key in keys if key], "summary": summary[:1000],
        },
    }


def _send(event: dict[str, Any], surface: str, env: Mapping[str, str]) -> None:
    try:
        answer = substrate_client.rest_post("/events", event, env, surface=surface)
        if answer is None or not 200 <= answer[0] < 300:
            _drop()
    finally:
        global _pending_count
        with _idle:
            _pending.discard(threading.current_thread())
            _pending_count -= 1
            _idle.notify_all()


def report(tool: object, agent: str, args: object, *, outcome: str, duration_s: float,
           env: Mapping[str, str] | None = None) -> None:
    """Offer one finished call; returns at once and never raises. `outcome` is ok, error, denied or cancelled."""
    try:
        e = dict(os.environ if env is None else env)
        surface = substrate_tee.AGENT_SURFACES.get(agent)
        if not enabled(e) or not substrate_client.enabled(e) or surface is None or not isinstance(tool, str) or not tool:
            return
        worker = threading.Thread(
            target=_send, args=(_event(tool, agent, args, outcome, duration_s, e, surface), surface, e),
            name="swarm-tool-receipt", daemon=True)
        global _pending_count
        with _idle:
            full = _pending_count >= MAX_PENDING
            if not full:
                _pending_count += 1
                _pending.add(worker)
        if full:
            _drop()
            return
        try:
            worker.start()  # after releasing the lock: _send's finally needs it to discard this worker
        except Exception:  # noqa: BLE001 - thread could not start: uncount it instead of leaking a pending slot
            with _idle:
                _pending.discard(worker)
                _pending_count -= 1
                _idle.notify_all()
            _drop()
    except Exception:  # noqa: BLE001 - capture is derived: the tool call result is the contract
        _drop()
        _LOG.debug("tool receipt not offered", exc_info=True)


def flush(timeout_s: float = FLUSH_S) -> None:
    """Wait, at most `timeout_s` in total, for reports still being posted."""
    deadline = time.monotonic() + timeout_s
    with _idle:
        _idle.wait_for(lambda: _pending_count == 0, max(0.0, deadline - time.monotonic()))


atexit.register(flush)
