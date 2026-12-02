"""Result intake gate for code patches (Phase 8, PSTACK U32+U33+U34).

U34: the worker's self-verify (prompts/skills/shared/self-verify.md) is advisory
pre-emit only; this intake gate is independent and a self_verified flag NEVER
satisfies (a)-(c) - evidence must be in the result.

This module is pure: ``evaluate`` inspects a ``task.result`` dict and returns
``swarm.gates.make_finding`` dicts. It performs no I/O and no state changes;
``swarm.results.apply_result`` owns the store transaction that records a
failing intake, moves the task, and escalates identical repeats.
"""
from __future__ import annotations

import hashlib
from typing import Any

from .gates import make_finding

CODE_KINDS = {"code.patch"}
ESCALATE_AFTER = 3


def evaluate(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Intake findings for ``result``; non-code results always return ``[]``.

    Only when some output kind is in ``CODE_KINDS``:
    (a) no output with a non-empty digest -> ``intake-missing-artifact-digest``;
    (b) ``evidence.tests`` missing -> ``intake-missing-test-evidence``, or
        present but not (exit_code 0, passed >= 1, failed == 0) ->
        ``intake-test-evidence-failed``;
    (c) ``evidence.deslop.performed`` is not ``True`` -> ``intake-missing-deslop``.
    All findings are ``major``, so any finding fails ``derive_verdict``.
    ``evidence.self_verified`` is deliberately never consulted (U34).
    """
    outputs = result.get("outputs")
    if not isinstance(outputs, list):
        return []
    outputs = [o for o in outputs if isinstance(o, dict)]
    if not any(o.get("kind") in CODE_KINDS for o in outputs):
        return []
    findings: list[dict[str, Any]] = []

    def add(kind: str, summary: str) -> None:
        findings.append(make_finding(f"INTAKE-{len(findings) + 1:03d}", "major", kind, summary))

    if not any(str(o.get("digest") or "").strip() for o in outputs):
        add("intake-missing-artifact-digest", "code.patch result has no output with a non-empty digest")
    evidence = result.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    tests = evidence.get("tests")
    if not isinstance(tests, dict):
        add("intake-missing-test-evidence", "code.patch result has no evidence.tests {command, exit_code, passed, failed}")
    elif not (tests.get("exit_code") == 0 and isinstance((passed := tests.get("passed")), int)
              and not isinstance(passed, bool) and passed >= 1
              and tests.get("failed") == 0):
        add("intake-test-evidence-failed",
            "evidence.tests does not show a passing run (need exit_code 0, passed >= 1, failed 0)")
    deslop = evidence.get("deslop")
    if not (isinstance(deslop, dict) and deslop.get("performed") is True):
        add("intake-missing-deslop", "code.patch result has no evidence.deslop.performed=true")
    return findings


def signature(findings: list[dict[str, Any]]) -> str:
    """sha256 hex of the sorted finding kinds: identical finding sets share a signature."""
    kinds = sorted(str(f.get("kind", "")) for f in findings if isinstance(f, dict))
    return hashlib.sha256(",".join(kinds).encode("utf-8")).hexdigest()
