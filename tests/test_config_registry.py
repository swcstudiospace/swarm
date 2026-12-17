"""Config registry: one declarative source validated at boot listing every offending key."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarm.config_registry import SPECS, load_env, spec_names, validate_env
from swarm.errors import ErrorCode, SwarmError

ROOT = Path(__file__).resolve().parents[1]


def test_defaults_are_complete_and_deterministic() -> None:
    result = validate_env({})
    assert result.ok
    assert result.problems == [] and result.offending_keys == []
    assert set(result.values) == set(spec_names())
    assert result.values["SWARM_SCHEDULER"] == "continuous"
    assert result.values["SWARM_MAX_PARALLEL"] == 4
    assert result.values["SWARM_TOOL_OUTPUT_FORMAT"] == "xml"
    assert result.values["SWARM_PHOENIX_REQUIRE_TOKEN"] is False
    assert len({spec.name for spec in SPECS}) == len(SPECS)


def test_valid_values_parse_to_typed_values() -> None:
    values = load_env(
        {
            "SWARM_SCHEDULER": " ROUNDS ",
            "SWARM_SCHEDULER_DELEGATE": "gsd-server",
            "SWARM_MAX_PARALLEL": "12",
            "SWARM_CANCEL_GRACE_S": "2.5",
            "SWARM_TOOL_USAGE_GATE": "warn",
            "SWARM_TOOL_OUTPUT_FORMAT": "json",
            "SWARM_PHOENIX_REQUIRE_TOKEN": "yes",
            "SWARM_DECOMPOSE_MAX_DEPTH": "3",
        }
    )
    assert values["SWARM_SCHEDULER"] == "rounds"
    assert values["SWARM_SCHEDULER_DELEGATE"] == "gsd-server"
    assert values["SWARM_MAX_PARALLEL"] == 12
    assert values["SWARM_CANCEL_GRACE_S"] == 2.5
    assert values["SWARM_TOOL_USAGE_GATE"] == "warn"
    assert values["SWARM_TOOL_OUTPUT_FORMAT"] == "json"
    assert values["SWARM_PHOENIX_REQUIRE_TOKEN"] is True
    assert values["SWARM_DECOMPOSE_MAX_DEPTH"] == 3


def test_bad_config_lists_every_offending_key_and_boot_fails_closed() -> None:
    bad_env = {
        "SWARM_SCHEDULER": "diagonal",
        "SWARM_MAX_PARALLEL": "0",
        "SWARM_CANCEL_GRACE_S": "nan",
        "SWARM_TOOL_USAGE_GATE": "loud",
        "SWARM_PHOENIX_REQUIRE_TOKEN": "maybe",
        "SWARM_MAX_PARALLEL_CEILING": "not-a-number",
    }
    result = validate_env(bad_env)
    assert not result.ok
    assert result.offending_keys == [
        "SWARM_SCHEDULER",
        "SWARM_MAX_PARALLEL",
        "SWARM_CANCEL_GRACE_S",
        "SWARM_TOOL_USAGE_GATE",
        "SWARM_PHOENIX_REQUIRE_TOKEN",
    ]
    assert all(key.split(":", 1)[0] in result.offending_keys or key.startswith(tuple(result.offending_keys)) for key in result.problems)
    with pytest.raises(SwarmError) as excinfo:
        load_env(bad_env)
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert excinfo.value.details["offending_keys"] == result.offending_keys
    assert "SWARM_SCHEDULER" in str(excinfo.value)


def test_config_check_cli_exits_2_on_bad_env_with_offending_keys() -> None:
    import os

    env = dict(os.environ)
    env["SWARM_MAX_PARALLEL"] = "999"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "config_check.py"), "--json"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    report = json.loads(proc.stdout)
    assert report["ok"] is False
    assert report["offending_keys"] == ["SWARM_MAX_PARALLEL"]
    env.pop("SWARM_MAX_PARALLEL", None)
    ok = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "config_check.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0 and "config: ok" in ok.stdout
