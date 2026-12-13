"""Phase 09 rows 8-9: harness engine selector and `GSD_ENGINE=rust` vs Python byte-compare.

The selector tests pin `harness.select_engine`, mirroring `route_table.rs select_engine`/`parse_engine`:
unset or empty is the Python default, `python`/`rust` are explicit, anything else is rejected naming the
allowed values. `harness.main` honours the same env: `GSD_ENGINE=rust` runs the Rust leg without `--rust`,
an invalid value exits 2 before any case runs, and unset leaves the default (Python-only) behaviour unchanged.

The byte-compare tests drive the production strangler seam the way `PythonEngine`
(`crates/gsd-adapter/src/strangler_seam.rs`, whose `run_through_sdk` executes `scripts/orch_status.py`)
is reached in production: the same script and argv as the Python oracle (`GSD_ENGINE=python`), through the
script selector with `GSD_ENGINE=rust` (`harness.invoke(..., engine="selector")`, which starts the real
`gsd_engine` binary), and the binary alone (`engine="rust"`). All legs start from one restored snapshot of a
seeded store and use read-only argv, so stdout bytes and exit codes must be exactly equal with no mask.
The in-process `PythonEngine` drive itself lives in the cargo suite (`crates/gsd-adapter/tests/phase09_read_seam.rs`);
from Python the binary is the seam entrypoint. Unset `GSD_ENGINE_BIN` skips the binary legs, and fails under
CI when the job promised a binary, as in `test_ingest_route_parity.py`.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

# Read-only orch_status argv the Rust engine serves, from the harness read cases (happy_path, history).
SERVED_ARGVS: tuple[tuple[str, ...], ...] = (
    (),
    ("--task-id", "T-1"),
    ("--history", "T-1"),
)


def _binary() -> str:
    value = os.environ.get("GSD_ENGINE_BIN", "")
    if not value:
        reason = "GSD_ENGINE_BIN is not set: point it at the built gsd_engine binary to run the byte-compare legs"
        if os.environ.get("CI") and os.environ.get("GSD_ENGINE_BUILD"):
            pytest.fail(f"{reason}. CI is set and this job names its build: the legs must run, not skip")
        pytest.skip(reason)
    if not os.access(value, os.X_OK):
        pytest.fail(f"GSD_ENGINE_BIN is set but not executable: {value}")
    return value


def test_select_engine_defaults_to_python_when_unset_or_empty(monkeypatch) -> None:
    monkeypatch.delenv("GSD_ENGINE", raising=False)
    assert harness.select_engine() == "python"
    assert harness.select_engine("") == "python"
    assert harness.select_engine("python") == "python"
    assert harness.select_engine("rust") == "rust"
    monkeypatch.setenv("GSD_ENGINE", "rust")
    assert harness.select_engine() == "rust"
    monkeypatch.setenv("GSD_ENGINE", "python")
    assert harness.select_engine() == "python"
    monkeypatch.setenv("GSD_ENGINE", "")
    assert harness.select_engine() == "python"


@pytest.mark.parametrize("value", ["bogus", "Rust", "PYTHON", "rust ", " python"])
def test_select_engine_rejects_unknown_values_listing_allowed(value: str) -> None:
    with pytest.raises(ValueError) as caught:
        harness.select_engine(value)
    message = str(caught.value)
    assert "'python'" in message and "'rust'" in message
    assert value.strip() not in ("bogus",) or "bogus" not in message


def test_main_rejects_an_invalid_engine_env_before_running(monkeypatch, capsys) -> None:
    monkeypatch.setenv("GSD_ENGINE", "bogus")
    assert harness.main([]) == 2
    err = capsys.readouterr().err
    assert "GSD_ENGINE must be 'python' or 'rust'" in err


def test_main_with_rust_engine_env_runs_the_rust_leg_without_the_flag(monkeypatch, capsys) -> None:
    monkeypatch.setenv("GSD_ENGINE", "rust")
    monkeypatch.delenv("GSD_ENGINE_BIN", raising=False)
    assert harness.main([]) == 1
    assert "GSD_ENGINE_BIN is not set" in capsys.readouterr().err


def _sandbox(tmp_path: Path, binary: str, name: str, *, seed: bool) -> harness.Sandbox:
    sandbox = harness.Sandbox(tmp_path / name, "strangler_byte_compare", rust_bin=binary)
    if seed:
        harness.seed_tasks(sandbox, "T-1", "T-2")
    return sandbox


def _legs(sandbox: harness.Sandbox, args: list[str]) -> tuple[harness.Probe, harness.Probe, harness.Probe]:
    """Python oracle, direct binary and selector legs of one argv, each from the same restored snapshot."""
    before = sandbox.snapshot("before")
    truth = harness.invoke(sandbox, "orch_status", args, engine="python")
    sandbox.restore(before)
    rust = harness.invoke(sandbox, "orch_status", args, engine="rust")
    sandbox.restore(before)
    selector = harness.invoke(sandbox, "orch_status", args, engine="selector")
    sandbox.restore(before)
    return truth, rust, selector


def _assert_same_bytes(args: list[str], got: harness.Probe, truth: harness.Probe) -> None:
    assert got.exit_code == truth.exit_code, f"{args}: exit {got.exit_code} vs Python {truth.exit_code}"
    assert got.stdout == truth.stdout, (
        f"{args}: stdout differs from Python's bytes\npython: {truth.stdout!r}\ngot:    {got.stdout!r}"
    )


@pytest.mark.parametrize("args", SERVED_ARGVS, ids=["-".join(a) or "list" for a in SERVED_ARGVS])
def test_rust_and_selector_legs_match_python_bytes_on_a_seeded_store(args: tuple[str, ...], tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path, _binary(), "seeded", seed=True)
    truth, rust, selector = _legs(sandbox, list(args))
    assert truth.payload is not None and truth.exit_code == 0
    _assert_same_bytes(list(args), rust, truth)
    assert harness.served_by(rust, rust) == "rust", "the binary did not answer this argv itself"
    _assert_same_bytes(list(args), selector, truth)
    assert sandbox.started_marker.exists(), "the selector leg never started the binary"


def test_rust_and_selector_legs_match_python_bytes_on_an_empty_store(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path, _binary(), "empty", seed=False)
    truth, rust, selector = _legs(sandbox, [])
    assert truth.payload is not None and truth.exit_code == 0
    _assert_same_bytes([], rust, truth)
    assert harness.served_by(rust, rust) == "rust"
    _assert_same_bytes([], selector, truth)


def test_selector_leg_prints_python_bytes_on_an_argv_rust_refuses(tmp_path: Path) -> None:
    sandbox = _sandbox(tmp_path, _binary(), "refused", seed=True)
    before = sandbox.snapshot("before")
    truth = harness.invoke(sandbox, "orch_status", ["--task-id", "bad..id"], engine="python")
    sandbox.restore(before)
    selector = harness.invoke(sandbox, "orch_status", ["--task-id", "bad..id"], engine="selector")
    _assert_same_bytes(["--task-id", "bad..id"], selector, truth)


def test_harness_case_runs_on_both_engines() -> None:
    result = harness.run_case(harness.CASES[0], rust_bin=_binary())
    assert result.status == "pass", [f"{check.label}: {check.detail}" for check in result.checks if not check.ok]
    assert any(check.served_by == "rust" for check in result.checks), "no check was served by the Rust engine"
