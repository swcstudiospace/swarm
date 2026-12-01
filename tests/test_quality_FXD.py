"""The omp preamble's launcher commands keep a runtime root with spaces as one shell word (T-07-15).

omp/src/hooks.ts runtimePart quotes the root with shellQuote; the generator's _OMP_COMMON must emit the same quoted form.
"""
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_agents  # noqa: E402

RUNTIME_ROOT = "/srv/my runtime/agent-swarm"
ELLIPSIS = "\u2026"


def _emitted_argv(launcher: str) -> list[str]:
    """The argv of the first `launcher` command in _OMP_COMMON, with the root filled in as runtimePart fills it.

    The root placeholder sits inside the single quotes the generator emits, so filling it in leaves the same
    quoting that shellQuote produces around the real root.
    """
    rendered = build_agents._OMP_COMMON.replace("<runtime root>", RUNTIME_ROOT)
    start = rendered.index(f"{launcher} ")
    command = rendered[start:].split(f" {ELLIPSIS}", 1)[0]
    return shlex.split(command)


def test_python_launcher_keeps_runtime_root_with_space_as_one_word():
    assert _emitted_argv("python3") == ["python3", f"{RUNTIME_ROOT}/scripts/<script>.py"]


def test_bun_launcher_keeps_runtime_root_with_space_as_one_word():
    assert _emitted_argv("bun") == ["bun", f"{RUNTIME_ROOT}/scripts/ts/<script>.ts"]


def test_emitted_placeholder_uses_shell_quote_form():
    assert "python3 '<runtime root>'/scripts/<script>.py" in build_agents._OMP_COMMON
    assert "bun '<runtime root>'/scripts/ts/<script>.ts" in build_agents._OMP_COMMON
