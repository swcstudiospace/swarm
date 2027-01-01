"""CDP-158-05: report one Swarm registry or MCP tool call to Agent Substrate as a `tool.receipt` event.

Off unless SUBSTRATE_CAPTURE_TOOLS is on and SUBSTRATE_URL is set. Arguments and results never leave the host: only the
sha256 digest of the canonical arguments and their redacted top-level key names do. A report is posted only with the
calling agent's own token (`workspace.credential`), under the tee's session id `<agent>@<replica>:<graph_id>` when the
call's run has a Graph ID, else its correlation id or `adhoc`. Reports are posted in the background,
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
from pathlib import Path
from typing import Any

from . import substrate_client, substrate_tee, workspace
from .paths import swarm_dir
from .redact import redact_text

_LOG = logging.getLogger(__name__)

CAPTURE_ENV = "SUBSTRATE_CAPTURE_TOOLS"
ACTION = "tool.receipt"
MAX_PENDING = 32
FLUSH_S = 2.0  # how long a short-lived process waits for its reports before it exits
_MAX_TOOL, _MAX_KEYS, _MAX_KEY = 200, 64, 100

_lock = threading.Lock()
_pending: set[threading.Thread] = set()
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


def _event(tool: str, args: object, outcome: str, duration_s: float, surface: str) -> dict[str, Any]:
    # substrate attributes the member by tool name prefix, so every report carries `swarm_`
    name = redact_text(tool if tool.startswith("swarm_") else f"swarm_{tool}")[:_MAX_TOOL]
    keys = [redact_text(str(key))[:_MAX_KEY] for key in sorted(args, key=str)[:_MAX_KEYS]] if isinstance(args, dict) else []
    duration_ms = max(0, round(duration_s * 1000))
    started = datetime.fromtimestamp(time.time() - max(0.0, duration_s), timezone.utc)
    summary = f"{name} {outcome} in {duration_ms} ms" + (f" (args: {', '.join(keys)})" if keys else "")
    return {
        "surface": surface, "kind": "tool.call", "actor": "agent", "summary": summary[:1000],
        "payload": {
            "action": ACTION, "call_id": uuid.uuid4().hex, "tool": name, "outcome": outcome,
            "started_at": started.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "duration_ms": duration_ms,
            "args_digest": args_digest(args), "args_keys": [key for key in keys if key], "summary": summary[:1000],
        },
    }


def _graph_id(corr: str, root: Path, env: Mapping[str, str]) -> str | None:
    """The run's Graph ID, as the tee looks it up; a workspace without a state dir is not given one."""
    if not swarm_dir().exists():
        return None
    try:
        return substrate_tee.lookup_graph_id(corr, root=root, env=env)
    except Exception:  # noqa: BLE001 - an unreadable cache costs the Graph ID, not the receipt
        _LOG.debug("no graph id for a tool receipt", exc_info=True)
        return None


def _post(event: dict[str, Any], agent: str, args: object, env: Mapping[str, str]) -> bool:
    """Post one receipt as `agent`; False when it was not accepted or the agent has no token of its own."""
    from . import tool_registry  # lazy: the registry imports this module

    root = swarm_dir().parent
    token, _source, problem = workspace.credential(agent, root, env)
    if token is None:  # never another agent's token: substrate would refuse or misattribute the receipt
        _LOG.debug("tool receipt not sent: no token for %s (%s)", agent, problem)
        return False
    corr, _task = tool_registry.run_ids(args, env)
    graph_id = None if corr is None else _graph_id(corr, root, env)
    body = {**event, "session_id": substrate_tee.session_id(agent, graph_id or corr or "adhoc", env)}
    if graph_id is not None:
        body["graph_id"] = graph_id
    own = {key: value for key, value in env.items() if not workspace.carries_token(key)}
    answer = substrate_client.rest_post("/events", body, {**own, workspace.TOKEN: token}, surface=event["surface"])
    return answer is not None and 200 <= answer[0] < 300


def _send(event: dict[str, Any], agent: str, args: object, env: Mapping[str, str]) -> None:
    try:
        if not _post(event, agent, args, env):
            _drop()
    except Exception:  # noqa: BLE001 - capture is derived: nothing here raises
        _drop()
        _LOG.debug("tool receipt not sent", exc_info=True)
    finally:
        with _lock:
            _pending.discard(threading.current_thread())


def report(tool: object, agent: str, args: object, *, outcome: str, duration_s: float,
           env: Mapping[str, str] | None = None) -> None:
    """Offer one finished call; returns at once and never raises. `outcome` is ok, error, denied or cancelled."""
    try:
        e = dict(os.environ if env is None else env)
        surface = substrate_tee.AGENT_SURFACES.get(agent)
        if not enabled(e) or not substrate_client.enabled(e) or surface is None or not isinstance(tool, str) or not tool:
            return
        worker = threading.Thread(
            target=_send, args=(_event(tool, args, outcome, duration_s, surface), agent, args, e),
            name="swarm-tool-receipt", daemon=True)
        with _lock:
            full = len(_pending) >= MAX_PENDING
            if not full:
                worker.start()
                _pending.add(worker)  # only a started thread may be joined; _send cannot discard it before we unlock
        if full:
            _drop()
    except Exception:  # noqa: BLE001 - capture is derived: the tool call result is the contract
        _drop()
        _LOG.debug("tool receipt not offered", exc_info=True)


def flush(timeout_s: float = FLUSH_S) -> None:
    """Wait, at most `timeout_s` in total, for reports still being posted."""
    deadline = time.monotonic() + timeout_s
    with _lock:
        waiting = list(_pending)
    collections.deque(map(lambda worker: worker.join(max(0.0, deadline - time.monotonic())), waiting), maxlen=0)


atexit.register(flush)
