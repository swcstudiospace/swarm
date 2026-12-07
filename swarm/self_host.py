"""SP-9 self-hosting: Swarm carries its own SP program as one compiled graph.

The SP program (defined in ``.planning/phases/SP-9-self-hosting/PLAN.md`` —
``.planning/ROADMAP.md`` carries no SP section) is a task list compiled by
:func:`swarm.graph_compiler.compile_graph` and executed wave by wave in
process. SP-1..SP-5 phases run their profile entrypoint via
:mod:`swarm.profiles.registry` when the parallel lane's module has landed;
SP-6..SP-10 have no importable handler in this lane, so every phase the
machinery cannot carry files a *finding* — emitted as ``findings.json``
plus ``findings.md`` in the output dir. An empty findings list is only
ever reported when every phase actually executed.

Wave durations are scored with the scorecard contract that exists in-repo:
:func:`swarm.cost_model.scorecard` (X5 milestone scorecard). If that
module is ever unimportable, the scorecard degrades to a named stub
finding instead of a fake score.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .graph_compiler import compile_graph
from .profiles.registry import PROFILE_REGISTRY, ProfileError, load_profile_entrypoint

__all__ = [
    "PHASES",
    "build_program_graph",
    "compile_program",
    "run_self_host",
    "SCORECARD_CONTRACT",
]

#: The in-repo scorecard contract used for wave scoring (verified present;
#: SW-10 never named a separate contract in-repo).
SCORECARD_CONTRACT = "swarm.cost_model.scorecard"

#: SP-1..SP-10. ``profile`` names the registry profile for SP-1..SP-5
#: phases (None for phases with no profile handler in this lane).
PHASES: tuple[dict[str, Any], ...] = (
    {"id": "SP-1", "title": "profile runtime + registry contract", "depends_on": [], "profile": "profile-runtime"},
    {"id": "SP-2", "title": "pstack profile", "depends_on": ["SP-1"], "profile": "pstack"},
    {"id": "SP-3", "title": "ultrathink profile", "depends_on": ["SP-1"], "profile": "ultrathink"},
    {"id": "SP-4", "title": "plan profile (reserved)", "depends_on": ["SP-1"], "profile": "plan"},
    {"id": "SP-5", "title": "realm profile", "depends_on": ["SP-1"], "profile": "realm"},
    {"id": "SP-6", "title": "state projection", "depends_on": ["SP-1"], "profile": None},
    {"id": "SP-7", "title": "minimal HITL/engine surface", "depends_on": ["SP-1"], "profile": None},
    {"id": "SP-8", "title": "live truth", "depends_on": ["SP-1"], "profile": None},
    {"id": "SP-9", "title": "self-hosting", "depends_on": ["SP-6", "SP-8"], "profile": None},
    {"id": "SP-10", "title": "scorecard", "depends_on": ["SP-9"], "profile": None},
)


def build_program_graph(phases: tuple[dict[str, Any], ...] = PHASES) -> list[dict[str, Any]]:
    """The SP program as a Swarm task list (``id`` / ``depends_on``)."""
    return [{"id": p["id"], "depends_on": list(p["depends_on"])} for p in phases]


def compile_program(phases: tuple[dict[str, Any], ...] = PHASES) -> dict[str, Any]:
    """Validate + schedule the SP program through the shared DAG compiler."""
    return compile_graph(build_program_graph(phases), origin="sp9-self-host")


def _scorecard(
    wave_rows: list[dict[str, Any]], outcomes: list[dict[str, Any]]
) -> tuple[dict[str, Any], str | None]:
    """Score waves via the in-repo scorecard; stub-with-finding if absent."""
    try:
        from .cost_model import scorecard
    except ImportError as exc:  # pragma: no cover - import failure is the point
        return (
            {"contract": SCORECARD_CONTRACT, "available": False, "waves": wave_rows, "outcomes": outcomes},
            f"scorecard contract {SCORECARD_CONTRACT} is not importable ({exc}); "
            "waves recorded unscored",
        )
    return ({"contract": SCORECARD_CONTRACT, "available": True,
             **scorecard(wave_rows, outcomes)}, None)


def run_self_host(
    out_dir: str | Path,
    *,
    phases: tuple[dict[str, Any], ...] = PHASES,
    registry: dict[str, Any] | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Compile, execute and score the SP program; emit findings.

    Returns the report and writes ``findings.json`` + ``findings.md``
    into ``out_dir``. A phase whose profile module has not landed (or
    which has no profile handler in this lane) is *skipped* and filed as
    a finding naming the phase and the missing machinery.
    """
    reg = PROFILE_REGISTRY if registry is None else registry
    record = compile_program(phases)
    by_id = {p["id"]: p for p in phases}
    findings: list[dict[str, str]] = []
    executed: list[str] = []
    skipped: list[str] = []
    wave_rows: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []

    for wave_index, wave in enumerate(record["waves"]):
        wave_id = f"wave-{wave_index}"
        ids = list(wave)
        start = clock()
        for phase_id in ids:
            phase = by_id[phase_id]
            profile = phase.get("profile")
            if profile is None:
                skipped.append(phase_id)
                findings.append({
                    "phase": phase_id,
                    "kind": "no-handler",
                    "detail": f"{phase_id} ({phase['title']}) has no importable handler in this lane",
                })
                outcomes.append({"capability": phase_id, "failed": True})
                continue
            try:
                _module, entrypoint = load_profile_entrypoint(profile, reg)
            except ProfileError as exc:
                skipped.append(phase_id)
                findings.append({"phase": phase_id, "kind": "profile-absent", "detail": str(exc)})
                outcomes.append({"capability": phase_id, "failed": True})
                continue
            try:
                entrypoint({"phase": phase_id, "title": phase["title"]})
            except TypeError as exc:  # calling convention does not fit this profile
                skipped.append(phase_id)
                findings.append({
                    "phase": phase_id, "kind": "profile-incompatible",
                    "detail": (
                        f"{profile}.{entrypoint.__name__} needs its own arguments ({exc}); "
                        "the generic self-hosting context cannot drive it — "
                        "an adapter in the owning lane is the machinery gap"
                    ),
                })
                outcomes.append({"capability": phase_id, "failed": True})
                continue
            except Exception as exc:  # a failing profile is a finding, not a crash
                skipped.append(phase_id)
                findings.append({
                    "phase": phase_id, "kind": "profile-failed",
                    "detail": f"{profile}.{entrypoint.__name__} raised {type(exc).__name__}: {exc}",
                })
                outcomes.append({"capability": phase_id, "failed": True})
                continue
            executed.append(phase_id)
            outcomes.append({"capability": phase_id, "first_pass": True})
        wave_rows.append({"wave_id": str(wave_id), "predicted_s": None, "actual_s": clock() - start})

    score, score_finding = _scorecard(wave_rows, outcomes)
    if score_finding:
        findings.append({"phase": "SP-10", "kind": "scorecard-unavailable", "detail": score_finding})

    report: dict[str, Any] = {
        "program": "SP-1..SP-10",
        "record": record,
        "executed": executed,
        "skipped": skipped,
        "findings": findings,
        "scorecard": score,
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "findings.json").write_text(
        json.dumps({"findings": findings}, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    lines = ["# Self-hosting findings", ""]
    lines += [f"- {f['phase']} [{f['kind']}]: {f['detail']}" for f in findings] or ["- (none — every phase executed)"]
    (out / "findings.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report
