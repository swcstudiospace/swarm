"""L12 quality fixes: envelope encoding errors, Ed25519 load-failure diagnostics, and unimplemented schema keywords."""
from __future__ import annotations

import logging
import re

import pytest

from swarm.envelope import _ed25519_material
from swarm.schema import validate


def _envelope_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "swarm.envelope"]


def test_unloadable_raw_ed25519_seed_logs_cause_class_not_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SWARM_ED25519_KEY", "zz-not-a-seed")
    caplog.set_level(logging.DEBUG, logger="swarm.envelope")
    key, error = _ed25519_material()
    assert key is None
    assert error == ("fail-closed: SWARM_ED25519_KEY is set but cannot be loaded "
                     "(cryptography missing or seed is not 32-byte hex)")
    messages = _envelope_messages(caplog)
    assert any("SWARM_ED25519_KEY could not be loaded" in m for m in messages)
    assert any(name in m for m in messages for name in ("ValueError", "ModuleNotFoundError", "ImportError"))
    assert not any("zz-not-a-seed" in m for m in messages)
    assert "zz-not-a-seed" not in error


def test_unloadable_private_reference_logs_cause_class_not_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("SWARM_ED25519_KEY", raising=False)
    monkeypatch.delenv("SWARM_SIGNING_KEY", raising=False)
    monkeypatch.delenv("SWARM_AGENT_SESSION", raising=False)
    monkeypatch.setenv("SWARM_ED25519_KEY_FILE", str(tmp_path / "missing-seed.hex"))
    caplog.set_level(logging.DEBUG, logger="swarm.envelope")
    key, error = _ed25519_material()
    assert key is None
    assert error == "fail-closed: private Ed25519 signing reference cannot be loaded safely"
    messages = _envelope_messages(caplog)
    assert any(re.search(r"private Ed25519 signing reference could not be loaded \(\w*Error\)", m) for m in messages)
    assert not any(str(tmp_path) in m for m in messages)


class TestUnimplementedSchemaKeywords:
    def test_assertion_keyword_this_validator_lacks_raises(self) -> None:
        with pytest.raises(ValueError, match="unsupported schema keyword 'pattern'"):
            validate("abc", {"type": "string", "pattern": "^x"})

    def test_unimplemented_keyword_in_a_nested_schema_raises(self) -> None:
        with pytest.raises(ValueError, match="unsupported schema keyword") as caught:
            validate({"a": 1}, {"properties": {"a": {"$ref": "#/x"}}})
        assert "/a" in str(caught.value)

    def test_else_branch_is_not_silently_ignored(self) -> None:
        with pytest.raises(ValueError, match="'else'"):
            validate(1, {"if": {"const": 1}, "then": {"type": "integer"}, "else": {"type": "string"}})

    def test_annotation_keywords_stay_inert(self) -> None:
        sch = {
            "type": "string", "title": "t", "description": "d", "$comment": "c", "examples": ["abc"],
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        }
        assert validate("abc", sch) == []
