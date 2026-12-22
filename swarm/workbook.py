"""Workbook steps for lanes (Ultrathink E1-E3): fetch, verify, render, step protocol.

A workbook is an ordered list of steps a lane must work through in order. It is
identified by ``(digest, handle)``: the sha256 of the workbook bytes and the
registry handle that names it. Fetching is pluggable: the default fetch reads a
local file when the handle (or ``WorkbookRef.path``) names one, else asks the
substrate registry via ``substrate_client.rest_post`` when ``SUBSTRATE_URL``
is set, else is absent (fail-open: ``verify_workbook`` returns ``None``).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import substrate_client
from .errors import SwarmError, ErrorCode


@dataclass(frozen=True)
class WorkbookRef:
    digest: str
    handle: str
    path: str | None = None


@dataclass(frozen=True)
class WorkbookStep:
    id: str
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    acceptance: str = ""
    #: Loop Contract guard names this step cites (SW-8). A citation is a
    #: contract claim: unknown names refuse at verify time, and the
    #: cited guards are evaluated by swarm.loop_contract.evaluate_guard
    #: when the step's state is recorded.
    guards: tuple[str, ...] = ()
    #: Step ids that must pass before this step may start (U29). Empty for a
    #: step with no prerequisites; unknown ids, self-dependencies and cycles
    #: refuse at verify time (see ``validate_step_dependencies``).
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class Workbook:
    ref: WorkbookRef
    steps: tuple[WorkbookStep, ...] = field(default_factory=tuple)


STEP_STATES = ("pending", "active", "started", "check-passed", "check-failed",
               "evidence-attached", "waived-by-gate")
# ``started`` is the W2-legacy alias of ``active``: it is kept (not renamed) so
# existing callers, stored notes and tests keep working, and it behaves exactly
# like ``active`` in every transition below.
PASS_STATES = ("check-passed", "evidence-attached")
# Legal step transitions. ``waived-by-gate`` is reachable from any other state
# only with a gate ref recorded (see ``transition``); the terminal states have
# no other outgoing transition.
STEP_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("active", "started", "waived-by-gate"),
    "active": ("check-passed", "check-failed", "evidence-attached", "waived-by-gate"),
    "started": ("check-passed", "check-failed", "evidence-attached", "waived-by-gate"),
    "check-failed": ("active", "started", "waived-by-gate"),
    "check-passed": ("waived-by-gate",),
    "evidence-attached": ("waived-by-gate",),
    "waived-by-gate": (),
}
TERMINAL_STATES = ("check-passed", "evidence-attached", "waived-by-gate")


def transition(step_state_from: str, to: str, *, gate_ref: str | None = None) -> str:
    """Enforce the STEP_TRANSITIONS table; returns ``to`` when legal.

    ``started`` behaves exactly like ``active`` (W2-legacy alias). A move to
    ``waived-by-gate`` is refused unless ``gate_ref`` names the waiving gate.
    Refusals are typed: E-INPUT for an unknown state, E-CONTRACT for an illegal
    pair or a missing gate ref. Pure: emits nothing, stores nothing.
    """
    if step_state_from not in STEP_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"workbook step: unknown state {step_state_from!r}")
    if to not in STEP_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"workbook step: unknown state {to!r}")
    if to == "waived-by-gate" and not (isinstance(gate_ref, str) and gate_ref.strip()):
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step_state_from} -> waived-by-gate requires a gate ref",
        )
    if to not in STEP_TRANSITIONS[step_state_from]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step_state_from} -> {to} is not a legal transition",
        )
    return to


def parse_workbook_ref(value: Any) -> WorkbookRef:
    """``'digest:handle'``, a dict with digest/handle (+optional path), or a WorkbookRef."""
    if isinstance(value, WorkbookRef):
        return value
    if isinstance(value, dict):
        digest = str(value.get("digest") or "").strip()
        handle = str(value.get("handle") or "").strip()
        path = value.get("path")
        if not digest or not handle:
            raise SwarmError(ErrorCode.E_INPUT, "workbook_ref needs both digest and handle")
        return WorkbookRef(digest=digest, handle=handle, path=str(path) if path else None)
    if isinstance(value, str) and ":" in value:
        digest, _, handle = value.partition(":")
        digest, handle = digest.strip(), handle.strip()
        if digest and handle:
            return WorkbookRef(digest=digest, handle=handle)
    raise SwarmError(ErrorCode.E_INPUT, f"invalid workbook ref {value!r}: expected 'digest:handle'")


def _workbook_bytes(raw: Any) -> bytes:
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if isinstance(raw, (dict, list)):
        return json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
    raise SwarmError(ErrorCode.E_INPUT, "workbook fetch returned non-bytes content")


def validate_step_dependencies(steps: Any) -> None:
    """Refuse self-dependencies, unknown dependency ids and dependency cycles.

    Raises E-CONTRACT naming the offending step (and, for a cycle, the cycle
    path). The cycle report is deterministic: steps are visited in declared
    order and dependencies in declared order, so the same input always names
    the same cycle.
    """
    steps = tuple(steps)
    ids = {step.id for step in steps}
    for step in steps:
        for dep in step.depends_on:
            if dep == step.id:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} depends on itself (self-dependency)",
                )
            if dep not in ids:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} depends on unknown step {dep!r}",
                )
    by_id = {step.id: step for step in steps}
    state: dict[str, int] = {}  # absent/0 unvisited, 1 on stack, 2 done
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in by_id[node].depends_on:
            if state.get(dep, 0) == 1:
                cycle = stack[stack.index(dep):] + [dep]
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    "workbook step dependency cycle: " + " -> ".join(cycle),
                )
            if state.get(dep, 0) == 0:
                visit(dep)
        stack.pop()
        state[node] = 2

    for step in steps:
        if state.get(step.id, 0) == 0:
            visit(step.id)


def serialize_workbook(workbook: Workbook) -> bytes:
    """Canonical workbook bytes for a Workbook (the inverse of the verify parse)."""
    doc = {
        "steps": [
            {
                "id": step.id,
                "tools": list(step.tools),
                "skills": list(step.skills),
                "checks": list(step.checks),
                "acceptance": step.acceptance,
                "guards": list(step.guards),
                "depends_on": list(step.depends_on),
            }
            for step in workbook.steps
        ]
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def backfill_depends_on_file(path: Any) -> bool:
    """Add ``"depends_on": []`` to every step lacking the key; return True if changed.

    A file whose steps all carry the key is left untouched and returns False,
    so a second run is a byte-identical no-op. Handles a ``{"steps": [...]}``
    document and a bare step list. Unreadable or non-JSON input fails loud.
    """
    target = Path(path)
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    steps = doc.get("steps") if isinstance(doc, dict) else doc
    if not isinstance(steps, list):
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: no steps list"
        )
    changed = False
    for step in steps:
        if isinstance(step, dict) and "depends_on" not in step:
            step["depends_on"] = []
            changed = True
    if not changed:
        return False
    target.write_bytes(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return True


_DEPENDENCY_PROSE = re.compile(r"\b(depends on|blocked by)\b", re.IGNORECASE)


def find_dependency_prose_candidates(paths: Any) -> list[dict[str, Any]]:
    """Scan markdown/text files for dependency prose; reads only, writes nothing.

    Returns one ``{path, line, text, match}`` dict per matching line, in file
    order (directories walk *.md/*.markdown/*.txt in sorted order).
    """
    files: list[Path] = []
    for raw in paths:
        candidate = Path(raw)
        if candidate.is_dir():
            files.extend(
                sorted(
                    p for p in candidate.rglob("*")
                    if p.is_file() and p.suffix.lower() in {".md", ".markdown", ".txt"}
                )
            )
        else:
            files.append(candidate)
    candidates: list[dict[str, Any]] = []
    for source in files:
        text = source.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _DEPENDENCY_PROSE.search(line)
            if match:
                candidates.append({
                    "path": str(source),
                    "line": lineno,
                    "text": line.strip(),
                    "match": match.group(1).lower(),
                })
    return candidates


def format_prose_dependency_report(candidates: Any) -> str:
    """One ``path:line: text`` line per prose candidate."""
    return "\n".join(
        f"{c['path']}:{c['line']}: {c['text']}" for c in candidates
    )


def default_fetch(ref: WorkbookRef) -> bytes | None:
    """Local file when named, else the substrate registry when enabled, else absent (fail-open)."""
    candidates = [ref.path] if ref.path else []
    candidates.append(ref.handle)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_bytes()
    if substrate_client.enabled():
        reply = substrate_client.rest_post(f"/workbooks/{ref.handle}", {})
        if reply is None or reply[0] != 200 or not reply[1]:
            return None
        return reply[1].encode("utf-8")
    return None


def verify_workbook(ref: Any, fetch: Callable[[WorkbookRef], Any] | None = None) -> Workbook | None:
    """Fetch and verify a workbook: ``None`` when absent (fail-open), else a Workbook.

    Raises E-CONTRACT when the fetched bytes do not hash to ``ref.digest``.
    ``fetch`` maps a WorkbookRef to the workbook bytes (or ``None`` when absent).
    """
    ref = parse_workbook_ref(ref)
    raw = fetch(ref) if fetch is not None else default_fetch(ref)
    if raw is None:
        return None
    body = _workbook_bytes(raw)
    digest = hashlib.sha256(body).hexdigest()
    if digest != ref.digest:
        raise SwarmError(ErrorCode.E_CONTRACT, f"workbook digest mismatch: {ref.digest}")
    doc = json.loads(body.decode("utf-8"))
    steps_raw = doc.get("steps", []) if isinstance(doc, dict) else doc
    steps = tuple(
        WorkbookStep(
            id=str(s["id"]),
            tools=tuple(str(t) for t in s.get("tools", []) or []),
            skills=tuple(str(t) for t in s.get("skills", []) or []),
            checks=tuple(str(t) for t in s.get("checks", []) or []),
            acceptance=str(s.get("acceptance", "") or ""),
            guards=tuple(str(g) for g in s.get("guards", []) or []),
            depends_on=tuple(str(d) for d in s.get("depends_on", []) or []),
        )
        for s in steps_raw
    )
    from . import loop_contract

    for step in steps:
        for guard in step.guards:
            if guard not in loop_contract.GUARD_CATALOGUE:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} cites unknown guard {guard!r}; "
                    f"known: {sorted(loop_contract.GUARD_CATALOGUE)}",
                )
    validate_step_dependencies(steps)
    return Workbook(ref=ref, steps=steps)


def _manifest_agents(manifest: Any) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """(agents, baseline_tools, baseline_skills) from a roster list, a roster document,
    or a single agent dict."""
    if isinstance(manifest, dict) and "agents" in manifest:
        baseline = manifest.get("shared_baseline") or {}
        shared = manifest.get("shared_tools") or []
        return (
            list(manifest["agents"]),
            list(baseline.get("tools", []) or [])
            + [t.get("name", "") for t in shared if isinstance(t, dict)],
            list(baseline.get("skills", []) or []),
        )
    if isinstance(manifest, dict) and "id" in manifest:
        return [manifest], [], []
    return list(manifest or []), [], []


def allowed_tools(manifest: Any) -> set[str]:
    agents, baseline, _ = _manifest_agents(manifest)
    names = set(baseline)
    for agent in agents:
        names.update(str(t) for t in agent.get("tools", []) or [])
        for tool in agent.get("registered_tools", []) or []:
            if isinstance(tool, dict) and tool.get("name"):
                names.add(str(tool["name"]))
            elif isinstance(tool, str):
                names.add(tool)
        names.update(str(t) for t in agent.get("skills", []) or [])
    names.discard("")
    return names


def allowed_skills(manifest: Any) -> set[str]:
    agents, _, baseline_skills = _manifest_agents(manifest)
    names = set(baseline_skills)
    for agent in agents:
        names.update(str(t) for t in agent.get("skills", []) or [])
        for skill in agent.get("skills_list", []) or []:
            names.add(str(skill))
    names.discard("")
    return names


def render_brief(workbook: Workbook | None, agents_manifest: Any) -> str:
    """Render the workbook steps in order; refuse a step demanding a tool outside policy.

    ``agents_manifest`` is the agents.json roster (a list, a document, or one agent).
    Raises E-CONTRACT naming the step id for any tool (or skill) outside that policy.
    """
    if workbook is None:
        return ""
    tools_ok = allowed_tools(agents_manifest)
    skills_ok = allowed_skills(agents_manifest)
    # When the manifest names no tools at all there is no policy to check against.
    lines = []
    for step in workbook.steps:
        for tool in step.tools:
            if tools_ok and tool not in tools_ok:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} requires tool {tool} outside policy",
                )
        for skill in step.skills:
            if skills_ok and skill not in skills_ok:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} requires skill {skill} outside policy",
                )
        lines.append(
            f"Step {step.id}: tools={list(step.tools)} skills={list(step.skills)} "
            f"checks={list(step.checks)} acceptance={step.acceptance} guards={list(step.guards)} "
            f"depends_on={list(step.depends_on)}"
        )
    return "\n".join(lines)


def step_key(digest: str | None, step_id: str) -> str:
    return f"{digest}:{step_id}" if digest else step_id


def validate_workbook_steps(result_steps: Any, recorded: Any, digest: str | None = None,
                            expected_order: Any = None) -> dict[str, Any]:
    """Step protocol: evidence for passing steps, sequential order; returns the merged state.

    ``result_steps`` is the result's ``workbook_steps`` list, ``recorded`` the task
    notes ``workbook_steps`` state (a ``{(digest:)?step_id: {step_id, state, evidence, digest}}``
    dict). ``expected_order`` (the plan-time ``workbook_step_ids``) pins the workbook's
    step order: a ``check-passed``/``evidence-attached`` step must carry evidence and every
    predecessor in that order (or, without one, in the merged order) must already be passing;
    otherwise E-CONTRACT naming the step. Returns a new dict; no error means it may be stored.
    """
    merged: dict[str, Any] = {}
    if isinstance(recorded, dict):
        for key, entry in recorded.items():
            if isinstance(entry, dict):
                merged[str(key)] = dict(entry)
    elif isinstance(recorded, list):
        for entry in recorded:
            if isinstance(entry, dict):
                merged[step_key(entry.get("digest") or digest, str(entry.get("step_id") or ""))] = dict(entry)
    if not isinstance(result_steps, list):
        raise SwarmError(ErrorCode.E_INPUT, "workbook_steps must be a list")
    before_states = {key: entry.get("state") for key, entry in merged.items()}
    # Merge in result order first so sequential checks see one ordered view.
    for entry in result_steps:
        if not isinstance(entry, dict) or not entry.get("step_id"):
            raise SwarmError(ErrorCode.E_INPUT, "each workbook_steps entry needs a step_id")
        state = str(entry.get("state") or "")
        if state not in STEP_STATES:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {entry['step_id']}: unknown state {state!r}",
            )
        entry_digest = str(entry.get("digest") or digest or "")
        key = step_key(entry_digest or None, str(entry["step_id"]))
        merged[key] = {
            "step_id": str(entry["step_id"]),
            "state": state,
            "evidence": entry.get("evidence"),
            "digest": entry_digest,
            "guards": [str(g) for g in entry.get("guards", []) or []],
        }
    # Order: expected (plan-time) step order first, then anything else in merged order.
    keys = list(merged)
    ordered: list[str] = []
    if isinstance(expected_order, list):
        for step_id in expected_order:
            for key in keys:
                if merged[key].get("step_id") == str(step_id) and key not in ordered:
                    ordered.append(key)
    ordered += [key for key in keys if key not in ordered]
    keys = ordered
    position = {key: i for i, key in enumerate(keys)}
    for key in keys:
        entry = merged[key]
        state = entry.get("state")
        if state not in PASS_STATES:
            continue
        if isinstance(expected_order, list) and str(entry.get("step_id")) in [str(s) for s in expected_order]:
            step_ids = [str(s) for s in expected_order]
            for prior_id in step_ids[: step_ids.index(str(entry.get("step_id")))]:
                if not any(merged[k].get("step_id") == prior_id and merged[k].get("state") in PASS_STATES for k in merged):
                    raise SwarmError(
                        ErrorCode.E_CONTRACT,
                        f"workbook step {entry.get('step_id')} cannot be {state}: prior step "
                        f"{prior_id} is not check-passed/evidence-attached",
                    )
        if not entry.get("evidence"):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {entry.get('step_id')} requires evidence for state {state}",
            )
        for prior in keys[: position[key]]:
            if merged[prior].get("state") not in PASS_STATES:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {entry.get('step_id')} cannot be {state}: prior step "
                    f"{merged[prior].get('step_id')} is not check-passed/evidence-attached",
                )
    # SW-8: guards cited by a recorded step are evaluated through the
    # registry's definition (swarm.loop_contract.evaluate_guard) — the
    # same verdict any other layer reaches from the same spec.
    from . import loop_contract as _lc

    for key in keys:
        entry = merged[key]
        cited = entry.get("guards") or []
        if not cited:
            continue
        context = {
            "state": entry.get("state"),
            "evidence": entry.get("evidence"),
            "prior_states": [merged[k].get("state") for k in keys[: position[key]]],
            "verdict": entry.get("state"),
        }
        for guard in cited:
            verdict = _lc.evaluate_guard(str(guard), context)
            if verdict["verdict"] == "fail":
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {entry.get('step_id')} guard {guard} failed: {verdict['reason']}",
                )

    from . import loop_contract

    for entry in result_steps:
        key = step_key(str(entry.get("digest") or digest or "") or None, str(entry["step_id"]))
        new_state = str(entry.get("state") or "")
        if before_states.get(key) != new_state:
            loop_contract.emit_transition(
                table="swarm.workbook", entity_kind="workbook-step", entity_id=key,
                frm=before_states.get(key), to=new_state,
                guards=("workbook.evidence-required", "workbook.sequential-order")
                if new_state in PASS_STATES else (),
            )
    return merged


def rework_delta(recorded: Any) -> dict[str, Any]:
    """On rework, passed steps' evidence stands; failed/pending steps are dropped."""
    if not isinstance(recorded, dict):
        return {}
    return {key: dict(entry) for key, entry in recorded.items()
            if isinstance(entry, dict) and entry.get("state") in PASS_STATES}
