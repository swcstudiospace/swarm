"""Muse merge-gate evaluator: every refusal path fails closed, one flake re-run, offline fakes e2e."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.external_fakes import FakeCi, FakeMuse
from swarm.merge_gate import (
    CheckResult,
    MergeDecision,
    MuseVerdict,
    can_rerun_flake,
    evaluate_merge_gate,
    parse_checks,
    parse_muse_verdict,
)


def _check(name: str, status: str = "completed", conclusion: str | None = "success") -> CheckResult:
    return CheckResult(name=name, status=status, conclusion=conclusion)


def _evaluate(
    checks: list[CheckResult] | None = None,
    muse: MuseVerdict | None = None,
    **kwargs: Any,
) -> MergeDecision:
    required = kwargs.pop("required_checks", ["test", "rust"])
    return evaluate_merge_gate(
        required_checks=required,
        checks=checks if checks is not None else [_check("test"), _check("rust")],
        muse=muse if muse is not None else MuseVerdict(score=5, findings=[]),
        **kwargs,
    )


def test_all_green_and_muse_5_allows_merge() -> None:
    decision = _evaluate()
    assert decision.allowed is True
    assert decision.reasons == []
    assert decision.checks_ok is True and decision.muse_ok is True
    assert decision.flake_rerun_allowed is False
    assert can_rerun_flake(decision, 0) is False


@pytest.mark.parametrize(
    ("checks", "muse", "kwargs", "needle"),
    [
        ([_check("test", "in_progress", None), _check("rust")], None, {}, "required check pending: test (in_progress)"),
        ([_check("test", "completed", "failure"), _check("rust")], None, {}, "required check failed: test (failure)"),
        ([_check("rust")], None, {}, "required check missing: test"),
        (None, MuseVerdict(score=None, available=False), {}, "muse verdict unavailable"),
        (None, MuseVerdict(score=None, parse_error="HTTP 503"), {}, "muse verdict unparseable: HTTP 503"),
        (None, MuseVerdict(score=None), {}, "muse score missing"),
        (None, MuseVerdict(score=4, findings=[]), {}, "muse score 4 below target 5"),
        (None, None, {"unresolved_blocking": 2}, "unresolved blocking findings: 2"),
        (None, None, {"hitl_open_blocking": 1}, "hitl blocking items open: 1"),
        (None, None, {"pr_state": "closed"}, "pr state is 'closed', not open"),
        (None, None, {"mergeable": False}, "pr is not mergeable"),
    ],
)
def test_each_refusal_path_fails_closed(
    checks: list[CheckResult] | None,
    muse: MuseVerdict | None,
    kwargs: dict[str, Any],
    needle: str,
) -> None:
    decision = _evaluate(checks=checks, muse=muse, **kwargs)
    assert decision.allowed is False
    assert any(needle in reason for reason in decision.reasons), decision.reasons


def test_flake_rerun_only_for_failed_conclusions_and_once() -> None:
    failing = _evaluate([_check("test", "completed", "failure"), _check("rust")])
    assert failing.allowed is False
    assert failing.flake_rerun_allowed is True
    assert can_rerun_flake(failing, 0) is True
    assert can_rerun_flake(failing, 1) is False

    # A pending or missing check disables the flake allowance.
    pending = _evaluate([_check("test", "in_progress", None), _check("rust")])
    assert pending.flake_rerun_allowed is False
    missing = _evaluate([_check("test", "completed", "failure")])
    assert missing.flake_rerun_allowed is False
    # Another blocker (muse, hitl, unresolved) disables it too.
    bad_muse = _evaluate([_check("test", "completed", "failure"), _check("rust")], MuseVerdict(score=4))
    assert bad_muse.flake_rerun_allowed is False
    unresolved = _evaluate([_check("test", "completed", "failure"), _check("rust")], unresolved_blocking=1)
    assert unresolved.flake_rerun_allowed is False
    # Using the re-run already removes the allowance.
    used = _evaluate([_check("test", "completed", "failure"), _check("rust")], flake_reruns_used=1)
    assert used.flake_rerun_allowed is False


@pytest.mark.parametrize(
    ("payload", "status", "available", "score", "error_part"),
    [
        ({"score": 5, "findings": []}, 200, True, 5, None),
        ({"score": 5, "findings": [{"id": "F-1"}]}, 200, True, 5, None),
        (None, 503, True, None, "HTTP 503"),
        (None, 200, False, None, "verdict unavailable"),
        ("not a dict", 200, True, None, "not an object"),
        ({"findings": []}, 200, True, None, "score missing"),
        ({"score": True}, 200, True, None, "not an integer"),
        ({"score": "5"}, 200, True, None, "not an integer"),
        ({"score": 6}, 200, True, None, "out of range"),
        ({"score": 5, "findings": "nope"}, 200, True, None, "findings"),
        ({"score": 5, "findings": [1]}, 200, True, None, "findings"),
    ],
)
def test_parse_muse_verdict_fail_closed(
    payload: Any, status: int, available: bool, score: int | None, error_part: str | None
) -> None:
    verdict = parse_muse_verdict(payload, status=status, available=available)
    assert verdict.score == score
    if error_part is None:
        assert verdict.parse_error is None
    else:
        assert verdict.parse_error is not None and error_part in verdict.parse_error


def test_parse_checks_normalises_and_rejects_malformed() -> None:
    parsed = parse_checks({"checks": [{"name": "Test", "status": "COMPLETED", "conclusion": "SUCCESS"}]})
    assert parsed == [CheckResult(name="Test", status="completed", conclusion="success")]
    parsed_list = parse_checks([{"name": "rust", "status": "completed", "conclusion": None}])
    assert parsed_list[0].conclusion is None
    for bad in (None, "x", [1], [{"name": "", "status": "completed"}], [{"name": "t", "status": ""}], [{"name": "t", "status": "completed", "conclusion": 1}]):
        with pytest.raises(SwarmError) as excinfo:
            parse_checks(bad)
        assert excinfo.value.code is ErrorCode.E_CONTRACT


def _http_json(url: str) -> tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as response:
            return int(response.status), json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            body: Any = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = None
        return int(exc.code), body


def test_offline_end_to_end_with_fake_muse_and_ci() -> None:
    with FakeMuse() as muse_srv, FakeCi() as ci_srv:
        muse_srv.set_verdict(5, [])
        ci_srv.set_checks(
            [
                {"name": "test", "status": "completed", "conclusion": "success"},
                {"name": "rust", "status": "completed", "conclusion": "success"},
            ]
        )
        status, body = _http_json(f"{muse_srv.base_url}/api/muse/verdict")
        verdict = parse_muse_verdict(body, status=status)
        status, ci_body = _http_json(f"{ci_srv.base_url}/api/checks")
        checks = parse_checks(ci_body)
        decision = evaluate_merge_gate(required_checks=["test", "rust"], checks=checks, muse=verdict)
        assert decision.allowed is True
        assert decision.reasons == []

        # An injected 503 on the Muse endpoint fails closed as unparseable.
        muse_srv.fail_next(503)
        status, body = _http_json(f"{muse_srv.base_url}/api/muse/verdict")
        verdict = parse_muse_verdict(body, status=status)
        assert verdict.score is None
        decision = evaluate_merge_gate(required_checks=["test", "rust"], checks=checks, muse=verdict)
        assert decision.allowed is False
        assert any("unparseable" in reason for reason in decision.reasons)
