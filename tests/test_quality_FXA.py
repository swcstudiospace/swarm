"""Quality fix-up lane FXA: a malformed or unreadable per-target findings file is an E-INPUT, not a raw parse error."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.verdicts import load_per_target


@pytest.mark.parametrize("content", [b'{"T-1": [', b"\xff\xfe"], ids=["truncated-json", "invalid-utf8"])
def test_malformed_per_target_findings_raise_e_input(tmp_path: Path, content: bytes) -> None:
    findings = tmp_path / "per_target.json"
    findings.write_bytes(content)
    with pytest.raises(SwarmError) as caught:
        load_per_target(str(findings), 0)
    assert caught.value.code is ErrorCode.E_INPUT
    assert str(findings) in str(caught.value)


def test_unreadable_per_target_findings_raise_e_input(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"
    with pytest.raises(SwarmError) as caught:
        load_per_target(str(missing), 0)
    assert caught.value.code is ErrorCode.E_INPUT
