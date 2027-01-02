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


# --- End-to-end backend lifetime and pump proofs -------------------------------

_WRAPPED_SERVER_CODE = (
    "import importlib.util, pathlib, sys\n"
    "spec = importlib.util.spec_from_file_location('swarm_mcp_wrapped', {server!r})\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(mod)\n"
    "mod.ORCH_STATUS = pathlib.Path(sys.argv[1])\n"
    "raise SystemExit(mod.main(sys.argv[2:]))\n"
)

_LIFETIME_BACKEND = r'''
import os
import subprocess
import sys
import time
from pathlib import Path

root = Path(os.environ["SWARM_DIR"])
root.mkdir(parents=True, exist_ok=True)
with (root / "spawns.log").open("a", encoding="utf-8") as log:
    log.write(f"{os.getpid()}\n")
    log.flush()
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
(root / "child.pid").write_text(str(os.getpid()), encoding="utf-8")
(root / "grandchild.pid").write_text(str(grandchild.pid), encoding="utf-8")
time.sleep(120)
'''

_FLOOD_BACKEND = r'''
import os
import subprocess
import sys
import time
from pathlib import Path

root = Path(os.environ["SWARM_DIR"])
root.mkdir(parents=True, exist_ok=True)
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
(root / "child.pid").write_text(str(os.getpid()), encoding="utf-8")
(root / "grandchild.pid").write_text(str(grandchild.pid), encoding="utf-8")
try:
    sys.stdout.buffer.write(b"x" * (2 * 1024 * 1024))
    sys.stdout.buffer.flush()
except (BrokenPipeError, OSError):
    pass
time.sleep(120)
'''

_OK_BACKEND = r'''
import json

print(json.dumps({"status": "ok", "tasks": [], "correlation_id": "corr-after-oversize"}))
'''

_CANARY_BACKEND = r'''
import json
import sys

args = sys.argv[1:]
stderr_canary = "CANARY_STDERR_9f3a7c"
stderr_secret = "canary-stderr-secret-4d2b"
print("Traceback (most recent call last):", file=sys.stderr)
print(f"SWARM_SIGNING_KEY={stderr_secret} {stderr_canary}", file=sys.stderr)
sys.stderr.flush()

if any("traceback" in arg for arg in args):
    summary = "Traceback (most recent call last):\n  File \"worker.py\", line 7\n" + "ghp_" + "Q" * 36 + "\x1b[31mred\x1b[0m"
    print(json.dumps({"status": "error", "summary": summary}))
    raise SystemExit(3)

if not any(arg.startswith("--correlation-id=") for arg in args):
    summary = "health ok \x1b[31mred\x1b[0m\x07\x00 " + "SWARM_SIGNING_KEY=" + "CANARY_HEALTH_SECRET_7b1e" + " " + "ghp_" + "H" * 36
    print(json.dumps({"status": "ok", "tasks": [], "summary": summary}))
    raise SystemExit(0)

summary = "boom \x1b[31mred\x1b[0m\x07\x00 " + "SWARM_SIGNING_KEY=" + "CANARY_ERROR_SECRET_5c2d" + " " + "ghp_" + "A" * 36
print(json.dumps({"status": "error", "summary": summary}))
raise SystemExit(7)
'''


def _write_backend(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    return path


def _wrapped_server_argv(backend: Path) -> list[str]:
    code = _WRAPPED_SERVER_CODE.format(server=str(SERVER))
    return [sys.executable, "-c", code, str(backend)]


def _wrapped_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "SWARM_DIR": str(tmp_path / ".swarm"),
        "SWARM_PURE_PYTHON": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
    }


def _start_wrapped(tmp_path: Path, backend: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _wrapped_server_argv(backend),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_wrapped_env(tmp_path),
        cwd=str(ROOT),
    )


def _send_json(proc: subprocess.Popen[bytes], message: dict[str, object]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
    proc.stdin.flush()


def _recv_json(proc: subprocess.Popen[bytes], timeout_s: float = 5.0) -> dict[str, object]:
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], timeout_s)
    assert ready, f"server did not answer within {timeout_s}s (exit={proc.poll()})"
    raw = proc.stdout.readline()
    assert raw, f"server closed stdout (exit={proc.poll()})"
    return json.loads(raw.decode("utf-8"))


def _initialize(proc: subprocess.Popen[bytes]) -> None:
    _send_json(proc, {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "hardening-proof", "version": "0"},
        },
    })
    reply = _recv_json(proc)
    assert reply.get("id") == 1 and "result" in reply, reply
    _send_json(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})


def _reap(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            _close_quietly(stream)


def _read_pid_file(path: Path, timeout_s: float = 5.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text.isdigit():
            return int(text)
        time.sleep(0.02)
    raise AssertionError(f"backend did not write a pid to {path} within {timeout_s}s")


def _proc_state(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return stat.rsplit(")", 1)[1].split()[0]
    except (IndexError, ValueError):
        return None


def _pid_running(pid: int) -> bool:
    if Path("/proc").is_dir():
        state = _proc_state(pid)
        return state is not None and state not in ("Z", "X", "x")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_pid_gone(pid: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_running(pid):
            return
        time.sleep(0.02)
    assert not _pid_running(pid), f"pid {pid} is still running after owner shutdown"


def _result_text(result: dict[str, object]) -> str:
    return "".join(
        block.get("text", "")
        for block in result.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


def test_ac12_owner_terminate_during_inflight_backend_kills_group_without_replay(tmp_path):
    backend = _write_backend(tmp_path / "lifetime_backend.py", _LIFETIME_BACKEND)
    proc = _start_wrapped(tmp_path, backend)
    swarm_dir = tmp_path / ".swarm"
    try:
        _initialize(proc)
        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "swarm_status", "arguments": {"correlation_id": "corr-lifetime"}},
        })
        child_pid = _read_pid_file(swarm_dir / "child.pid")
        grandchild_pid = _read_pid_file(swarm_dir / "grandchild.pid")
        if os.name == "posix":
            assert os.getpgid(child_pid) == child_pid
            assert os.getpgid(grandchild_pid) == child_pid

        started = time.monotonic()
        proc.terminate()
        proc.wait(timeout=5)
        elapsed = time.monotonic() - started
    finally:
        _reap(proc)

    assert elapsed < 5, elapsed
    if os.name == "posix":
        assert proc.returncode == -signal.SIGTERM, proc.returncode
    else:
        assert proc.returncode is not None
    _assert_pid_gone(child_pid)
    _assert_pid_gone(grandchild_pid)
    time.sleep(0.1)
    spawn_lines = (swarm_dir / "spawns.log").read_text(encoding="utf-8").splitlines()
    assert spawn_lines == [str(child_pid)], spawn_lines


def test_ac15_backend_stdout_flood_is_error_and_kills_process_group(tmp_path):
    backend = _write_backend(tmp_path / "flood_backend.py", _FLOOD_BACKEND)
    proc = _start_wrapped(tmp_path, backend)
    swarm_dir = tmp_path / ".swarm"
    try:
        _initialize(proc)
        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "swarm_status", "arguments": {"correlation_id": "corr-flood"}},
        })
        reply = _recv_json(proc)
        result = reply.get("result")
        assert "error" not in reply and isinstance(result, dict), reply
        assert result.get("isError") is True, result
        text = _result_text(result)
        assert text == f"orch_status wrote more than {mcp.BACKEND_STDOUT_MAX_BYTES} bytes", text
        assert all(ch == " " or ch.isprintable() for ch in text), repr(text)
        assert "x" * 64 not in text, text

        child_pid = _read_pid_file(swarm_dir / "child.pid")
        grandchild_pid = _read_pid_file(swarm_dir / "grandchild.pid")
        _assert_pid_gone(child_pid)
        _assert_pid_gone(grandchild_pid)

        _send_json(proc, {"jsonrpc": "2.0", "id": 12, "method": "ping"})
        pong = _recv_json(proc)
        assert pong.get("id") == 12 and pong.get("result") == {}, pong
        assert proc.stdin is not None
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        _reap(proc)


def test_ac15_oversized_no_newline_input_is_drained_and_session_continues(tmp_path):
    backend = _write_backend(tmp_path / "ok_backend.py", _OK_BACKEND)
    proc = _start_wrapped(tmp_path, backend)
    try:
        _initialize(proc)
        assert proc.stdin is not None
        proc.stdin.write(b"x" * (mcp.MAX_LINE_BYTES + 16384))
        proc.stdin.flush()
        time.sleep(0.05)  # still no newline: the server must drain rather than buffer or parse a prefix
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        oversized = _recv_json(proc)
        assert oversized.get("id") is None, oversized
        assert oversized["error"]["code"] == mcp.INVALID_REQUEST, oversized
        assert "exceeds" in oversized["error"]["message"], oversized

        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {"name": "swarm_status", "arguments": {"correlation_id": "corr-after-oversize"}},
        })
        reply = _recv_json(proc)
        result = reply.get("result")
        assert "error" not in reply and isinstance(result, dict), reply
        assert result.get("isError") is False, result
        structured = result.get("structuredContent")
        assert isinstance(structured, dict) and structured.get("tasks") == [], result
    finally:
        _reap(proc)


def test_ac15_backend_error_and_summary_sanitize_canaries_and_control(tmp_path):
    backend = _write_backend(tmp_path / "canary_backend.py", _CANARY_BACKEND)
    proc = _start_wrapped(tmp_path, backend)
    try:
        _initialize(proc)
        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {"name": "swarm_status", "arguments": {"correlation_id": "corr-canary-error"}},
        })
        reply = _recv_json(proc)
        result = reply.get("result")
        assert "error" not in reply and isinstance(result, dict), reply
        assert result.get("isError") is True, result
        text = _result_text(result)
        assert "boom" in text, text
        assert "[REDACTED]" in text, text
        assert "Traceback" not in text and "CANARY_STDERR_9f3a7c" not in text, text
        for forbidden in ("canary-stderr-secret-4d2b", "CANARY_ERROR_SECRET_5c2d", "ghp_", "\x1b", "\x07", "\x00"):
            assert forbidden not in text, (forbidden, text)
        assert all(ch == " " or ch.isprintable() for ch in text), repr(text)

        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {"name": "swarm_status", "arguments": {"correlation_id": "corr-canary-traceback"}},
        })
        reply = _recv_json(proc)
        result = reply.get("result")
        assert "error" not in reply and isinstance(result, dict), reply
        assert result.get("isError") is True, result
        text = _result_text(result)
        assert text == "orch_status failed with exit status 3", text
        assert "Traceback" not in text and "ghp_" not in text, text
        assert "Q" * 20 not in text and "CANARY_STDERR_9f3a7c" not in text, text
        assert all(ch == " " or ch.isprintable() for ch in text), repr(text)

        _send_json(proc, {
            "jsonrpc": "2.0",
            "id": 33,
            "method": "tools/call",
            "params": {"name": "swarm_health", "arguments": {}},
        })
        reply = _recv_json(proc)
        result = reply.get("result")
        assert "error" not in reply and isinstance(result, dict), reply
        assert result.get("isError") is False, result
        structured = result.get("structuredContent")
        assert isinstance(structured, dict), result
        summary = structured.get("summary")
        assert isinstance(summary, str) and "health ok" in summary, structured
        assert "[REDACTED]" in summary, summary
        for forbidden in ("CANARY_HEALTH_SECRET_7b1e", "canary-stderr-secret-4d2b", "ghp_",
                          "CANARY_STDERR_9f3a7c", "\x1b", "\x07", "\x00"):
            assert forbidden not in summary, (forbidden, summary)
        assert all(ch == " " or ch.isprintable() for ch in summary), repr(summary)
    finally:
        _reap(proc)
