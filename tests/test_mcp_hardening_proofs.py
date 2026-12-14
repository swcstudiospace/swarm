"""AC-12/14/15 hardening proofs for the local Swarm MCP server (scripts/swarm_mcp.py).

Targets the private hardening seams that tests/test_mcp_protocol.py does not cover:
that suite proves the wire protocol and clean exit on stdin EOF via its stdio
client, but never calls ``_child_env`` / ``_capture_stdout`` / ``_clean`` and never
terminates a live server. Stdlib only; no product code is patched.
"""

from __future__ import annotations

import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "scripts" / "swarm_mcp.py"

_spec = importlib.util.spec_from_file_location("swarm_mcp_under_test", SERVER)
assert _spec is not None and _spec.loader is not None
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)

# Mirrors SIGNING_KEY_ENV | APPROVED_KEY_ENV extras in scripts/orch_status.py
# (ROUTE_KEY_ENV["transition-approved"] / ["ingest"]): the route-key class that
# a read-only MCP backend must never receive.
ROUTE_KEY_NAMES = (
    "SWARM_SIGNING_KEY",
    "SWARM_ED25519_KEY",
    "SWARM_ED25519_KEY_FILE",
    "SWARM_ALLOW_INSECURE_DEV_KEY",
    "SWARM_REQUIRE_KEY",
    "SWARM_AGENT_SESSION",
    "XDG_CONFIG_HOME",
)


# --- AC-14: child environment scrub -------------------------------------------

def test_ac14_child_env_scrubs_signing_material_and_forces_pure_python(monkeypatch):
    secrets = {
        "SWARM_SIGNING_KEY": "proof-hmac-material",
        "SWARM_ED25519_KEY": "proof-ed25519-material",
        "SWARM_ED25519_KEY_FILE": "/proof/ed25519.hex",
        "SWARM_ALLOW_INSECURE_DEV_KEY": "proof-allow-insecure",
        "SWARM_REQUIRE_KEY": "proof-require-key",
        "SWARM_AGENT_SESSION": "proof-session",
        "XDG_CONFIG_HOME": "/proof/xdg",
        "GITHUB_TOKEN": "proof-token",
        "PYTHONPATH": "/evil/inherited",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", "/proof/bin")
    monkeypatch.setenv("HOME", "/proof/home")
    monkeypatch.setenv("SWARM_DIR", "/proof/.swarm")

    env = mcp._child_env()

    for name in ROUTE_KEY_NAMES:
        assert name not in env, name
    for value in secrets.values():
        assert value not in env.values()
    assert env["SWARM_PURE_PYTHON"] == "1"
    assert env["PYTHONPATH"] == str(ROOT)
    # Exact allowlist: PATH/HOME/SWARM_DIR inherited, the rest forced by _child_env.
    assert env == {
        "PATH": "/proof/bin",
        "HOME": "/proof/home",
        "SWARM_DIR": "/proof/.swarm",
        "LANG": "C.UTF-8",
        "SWARM_PURE_PYTHON": "1",
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }


# --- AC-15: flood caps and summary sanitization -------------------------------


class _FakeProc:
    """Minimal stand-in for the backend Popen _capture_stdout reads."""

    args = ["fake-backend"]

    def __init__(self, stream) -> None:
        self.stdout = stream


def _start_writer(fd: int, payload: bytes) -> threading.Thread:
    def _write() -> None:
        view = memoryview(payload)
        try:
            while view:
                written = os.write(fd, view)
                view = view[written:]
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    thread = threading.Thread(target=_write, daemon=True)
    thread.start()
    return thread


def _close_quietly(stream) -> None:
    try:
        stream.close()
    except (OSError, ValueError):
        pass


def test_ac15_capture_stdout_returns_payload_under_cap():
    # Positive control: the same rig must return bytes when under the cap,
    # so the overflow test below cannot pass on a function that always raises.
    payload = b"proof-under-cap"
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb", buffering=0)
    writer = _start_writer(write_fd, payload)
    try:
        result = mcp._capture_stdout(_FakeProc(stream), time.monotonic() + 10)
    finally:
        writer.join(timeout=5)
        _close_quietly(stream)
    assert result == payload


def test_ac15_capture_stdout_raises_overflow_past_backend_cap():
    payload = b"x" * (mcp.BACKEND_STDOUT_MAX_BYTES + 65536)
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb", buffering=0)
    writer = _start_writer(write_fd, payload)
    try:
        with pytest.raises(mcp._Overflow):
            mcp._capture_stdout(_FakeProc(stream), time.monotonic() + 10)
    finally:
        writer.join(timeout=5)
        if writer.is_alive():
            _close_quietly(stream)
            writer.join(timeout=5)
        _close_quietly(stream)


def test_ac15_clean_strips_control_chars_and_truncates_to_summary_max():
    raw = "ok\x00tab\tnewline\nesc\x1b[31mred\x07del\x7fend café"
    cleaned = mcp._clean(raw)
    assert cleaned == "ok tab newline esc [31mred del end café"
    assert all(ch == " " or ch.isprintable() for ch in cleaned)

    long = mcp._clean("a\x00" * 400)
    assert len(long) == mcp.SUMMARY_MAX_CHARS == 512
    assert long == "a " * 256


# --- AC-12: owner kill ---------------------------------------------------------


def _ppid_map() -> dict[int, int] | None:
    """pid -> ppid from /proc, or None where /proc is absent (non-Linux)."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    parents: dict[int, int] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        try:
            after_comm = stat.rsplit(")", 1)[1].split()
            parents[int(entry.name)] = int(after_comm[1])  # state, ppid, ...
        except (IndexError, ValueError):
            continue
    return parents


def _descendants(parents: dict[int, int], root_pid: int) -> set[int]:
    found: set[int] = set()
    frontier = [root_pid]
    while frontier:
        current = frontier.pop()
        for pid, ppid in parents.items():
            if ppid == current and pid not in found:
                found.add(pid)
                frontier.append(pid)
    return found


def test_ac12_owner_terminate_exits_within_5s_and_leaves_no_children(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "SWARM_DIR": str(tmp_path / ".swarm"),
        "SWARM_PURE_PYTHON": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
    }
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(ROOT),
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "proof", "version": "0"},
            },
        }
        proc.stdin.write(json.dumps(request).encode() + b"\n")
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 5)
        assert ready, "server did not answer initialize within 5s"
        reply = json.loads(proc.stdout.readline())
        assert reply["id"] == 1 and reply["result"]["protocolVersion"] == "2025-06-18", reply

        parents_before = _ppid_map()
        descendants_before = (
            _descendants(parents_before, proc.pid) if parents_before is not None else set()
        )

        started = time.monotonic()
        proc.terminate()
        proc.wait(timeout=5)
        elapsed = time.monotonic() - started
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                _close_quietly(stream)

    assert 5 > elapsed
    if os.name == "posix":
        assert proc.returncode == -signal.SIGTERM, proc.returncode
    else:
        assert proc.returncode is not None

    parents_after = _ppid_map()
    if parents_after is None:
        pytest.skip("no /proc: cannot scan for surviving children")
    assert proc.pid not in parents_after
    assert not [pid for pid, ppid in parents_after.items() if ppid == proc.pid]
    assert not (descendants_before & parents_after.keys())
