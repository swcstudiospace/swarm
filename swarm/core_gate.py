"""Gate a swarm transition on a Core workbook verdict (Phase 5, E16 / SPE-47424).

The gate half of E16: :func:`require_core_verdict` asks Core's verdict
gate (via :class:`swarm.core_client.CoreClient`) whether a run record
is completable under a Core registry entry's workbook verdicts, and
turns the answer into gate evidence:

* **pass** — returns a citation dict naming the verdict by reference:
  the registry entry, the workbook ids and checks of the satisfying
  verdict(s) read from the record, their evidence digests, and the
  Core invocation's exit code. The verdict artefact itself remains
  Core's; the citation is what a swarm run record carries. A
  ``core.verdict.accepted`` runlog record is emitted (teed on the
  closed substrate vocabulary via ``substrate_tee.TYPE_KINDS`` onto
  ``note``).
* **fail** — raises :class:`CoreGateRefused` with a typed
  :class:`CoreGateFinding` whose ``reason`` is a stable token mapped
  from Core's own FAIL line (``no-verdict``, ``wrong-workbook``,
  ``empty-checks``, ``verdict-fail``, ``stale-digest``,
  ``core-refused``) and whose ``detail`` quotes Core's reason verbatim,
  so the refusal cites the verdict it failed on. A
  ``core.verdict.refused`` runlog record is emitted (``warning``).
* **Core unavailable / off-contract** — also a refusal, reason
  ``core-unavailable``, carrying the client's typed reason. A gate that
  cannot hear Core never passes: fail-closed on the contract boundary.

:func:`gated_transition` is the graph-step seam: it runs the gate
first and only then invokes the caller's transition callable — on a
refusal the callable is never invoked, so the gated transition does
not happen. Ledger discipline is unchanged: the runlog records reach
the ledger only downstream of these verified events through the
existing tee; this module writes no ledger state.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, TypeVar

from . import runlog
from .core_client import CoreClient, CoreRefused, CoreVerdict
from .errors import ErrorCode, SwarmError

__all__ = [
    "CoreGateFinding",
    "CoreGateRefused",
    "gated_transition",
    "require_core_verdict",
]

T = TypeVar("T")

#: Core's FAIL-line openings -> stable swarm-side reason tokens. Core's
#: verdict_gate raises VerdictError with these leading phrases; anything
#: unrecognised maps to ``core-refused`` with the verbatim line kept.
_FAIL_REASON_TOKENS: tuple[tuple[str, str], ...] = (
    ("no verdict recorded", "no-verdict"),
    ("no verdict", "no-verdict"),
    ("wrong workbook", "wrong-workbook"),
    ("empty checks", "empty-checks"),
    ("fail verdict", "verdict-fail"),
    ("stale digest", "stale-digest"),
    ("entry has no workbooks", "no-workbooks"),
    ("registry entry not found", "unknown-entry"),
)


class CoreGateFinding:
    """One typed Core-gate finding: stable token + Core's verbatim reason."""

    def __init__(self, reason: str, detail: str, *, verdict: CoreVerdict | None = None) -> None:
        self.reason = reason
        self.detail = detail
        self.verdict = verdict

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "reason": self.reason,
            "detail": self.detail,
            "action": "core.verdict.refused",
        }
        if self.verdict is not None:
            out["verdict"] = self.verdict.as_dict()
        return out


class CoreGateRefused(SwarmError):
    """A transition was refused on a Core workbook verdict (or its absence)."""

    def __init__(self, finding: CoreGateFinding, *, code: ErrorCode = ErrorCode.E_CONTRACT) -> None:
        self.finding = finding
        super().__init__(
            code,
            f"core verdict gate refused ({finding.reason}): {finding.detail}",
            reason=finding.reason,
        )


def _reason_token(core_reason: str) -> str:
    lowered = core_reason.lower()
    for prefix, token in _FAIL_REASON_TOKENS:
        if lowered.startswith(prefix):
            return token
    return "core-refused"


def _satisfying_citations(record: Mapping[str, Any], verdict: CoreVerdict) -> list[dict[str, Any]]:
    """Cite the record's verdicts the way Core's gate reads them.

    Mirrors verdict_gate.assert_completable's selection (dict verdicts
    with non-empty string checks) for citation purposes only — the
    pass/fail determination is Core's, already made; this never
    re-judges it. Digests are cited as recorded (hash-only by Core's
    construction: make_verdict stores the sha256, never the content).
    """
    citations: list[dict[str, Any]] = []
    raw = record.get("verdicts")
    if not isinstance(raw, list):
        return citations
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        checks = item.get("checks")
        if not (isinstance(checks, list) and checks
                and all(isinstance(c, str) and c.strip() for c in checks)):
            continue
        citations.append({
            "workbook_id": item.get("workbook_id"),
            "status": item.get("status"),
            "checks": list(checks),
            "evidence_digest": item.get("evidence_digest"),
            "evidence_path": item.get("evidence_path"),
        })
    return citations


def _load_record(record: str | Path | Mapping[str, Any]) -> tuple[Path, dict[str, Any]]:
    """Resolve the record to (path for Core, parsed dict for citation)."""
    if isinstance(record, Mapping):
        raise CoreGateRefused(
            CoreGateFinding(
                "record-not-a-file",
                "core verdict gate consumes a run record by reference (a file path): "
                "Core's gate hashes the evidence the record cites, so the record must "
                "exist on disk as Core's own artefact",
            ),
            code=ErrorCode.E_INPUT,
        )
    path = Path(record)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CoreGateRefused(
            CoreGateFinding("record-absent", f"run record is not readable: {path} ({exc})"),
            code=ErrorCode.E_INPUT,
        ) from None
    except json.JSONDecodeError as exc:
        raise CoreGateRefused(
            CoreGateFinding("record-invalid", f"run record is not valid JSON: {path} ({exc})"),
            code=ErrorCode.E_INPUT,
        ) from None
    if not isinstance(data, dict):
        raise CoreGateRefused(
            CoreGateFinding("record-invalid", f"run record must be a JSON object: {path}"),
            code=ErrorCode.E_INPUT,
        )
    return path, data


def _emit_accepted(payload: Mapping[str, Any], *, correlation_id: str | None,
                   task_id: str | None, root: str | Path | None) -> None:
    """Write the verdict-accepted runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("core.verdict.accepted", dict(payload), source="core_gate",
                    correlation_id=correlation_id, task_id=task_id, root=root)
    except Exception:  # noqa: BLE001 - the record must never mask the gate outcome
        pass


def _emit_refused(payload: Mapping[str, Any], *, correlation_id: str | None,
                  task_id: str | None, root: str | Path | None) -> None:
    """Write the verdict-refused runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("core.verdict.refused", dict(payload), source="core_gate",
                    correlation_id=correlation_id, task_id=task_id, root=root)
    except Exception:  # noqa: BLE001 - the record must never mask the gate outcome
        pass


def require_core_verdict(
    record: str | Path | Mapping[str, Any],
    entry_name: str,
    *,
    client: CoreClient | None = None,
    registry: str | Path | None = None,
    correlation_id: str | None = None,
    task_id: str | None = None,
    root: str | Path | None = None,
    emit: bool = True,
) -> dict[str, Any]:
    """Gate on Core's workbook verdict for ``record`` under ``entry_name``.

    Returns the verdict citation dict on pass; raises
    :class:`CoreGateRefused` (typed finding, verdict cited) on a Core
    fail verdict, on Core being unavailable/off-contract, and on a
    record that cannot be consumed by reference.
    """
    client = client if client is not None else CoreClient()
    path, parsed = _load_record(record)
    try:
        verdict = client.workbook_verdict(path, entry_name, registry=registry)
    except CoreRefused as exc:
        finding = CoreGateFinding(
            "core-unavailable",
            f"core invocation refused ({exc.reason}): {exc}",
        )
        if emit:
            _emit_refused(finding.as_dict(),
                          correlation_id=correlation_id, task_id=task_id, root=root)
        raise CoreGateRefused(finding, code=exc.code) from None
    if not verdict.passed:
        finding = CoreGateFinding(_reason_token(verdict.reason), verdict.reason, verdict=verdict)
        if emit:
            _emit_refused(finding.as_dict(),
                          correlation_id=correlation_id, task_id=task_id, root=root)
        raise CoreGateRefused(finding)
    citation: dict[str, Any] = {
        "action": "core.verdict.accepted",
        "entry_name": verdict.entry_name,
        "record_path": verdict.record_path,
        "core_tool": verdict.tool,
        "core_exit_code": verdict.exit_code,
        "verdict_status": verdict.status,
        "verdict_reason": verdict.reason,
        "verdicts": _satisfying_citations(parsed, verdict),
    }
    if emit:
        _emit_accepted(citation,
                       correlation_id=correlation_id, task_id=task_id, root=root)
    return citation


def gated_transition(
    transition: Callable[[], T],
    record: str | Path | Mapping[str, Any],
    entry_name: str,
    **gate_kwargs: Any,
) -> tuple[dict[str, Any], T]:
    """Run ``transition`` only when Core's workbook verdict passes.

    The graph-step seam: the gate runs first; on refusal the transition
    callable is never invoked and :class:`CoreGateRefused` propagates
    with the verdict cited. On pass, returns (citation, transition
    result).
    """
    citation = require_core_verdict(record, entry_name, **gate_kwargs)
    return citation, transition()
