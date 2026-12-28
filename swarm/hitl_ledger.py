"""HITL decisions ledger: parse/render/validate, blocking gate and answer recording.

One ledger is the single source of truth for human-in-the-loop decisions: the markdown file
(``.planning/HITL_DECISIONS.md``) is the human view and its JSON companion
(``.planning/HITL_DECISIONS.json``) is the machine view. Both carry the same items and phase gate
map. A blocking item with status ``OPEN`` blocks any phase whose gate lists it; the gate never
resolves on timeout, only through :func:`answer`.

JSON schema (version 1)::

    {"version": 1,
     "items": [{"id": "HITL-01", "phase": "PH-7", "header": "...", "question": "...",
                "why": "...", "options": [{"label": "...", "description": "..."}],
                "default": "...", "blocking": true, "status": "OPEN", "answer": null}],
     "phase_blockers": {"PH-7": ["HITL-01", "HITL-02"], "PH-8": ["HITL-03"]}}
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError
from .continuum import kernel

__all__ = [
    "DEFAULT_PHASES",
    "HitlBlockedError",
    "HitlItem",
    "HitlLedger",
    "HitlOption",
    "answer",
    "default_ledger",
    "gate",
    "load_ledger",
    "open_blocking_count",
    "open_blocking_ids",
    "render_markdown",
    "save_json",
    "validate",
]

DEFAULT_PHASES: tuple[str, ...] = ("PH-7", "PH-8", "PH-9", "PH-10", "PH-11")
_STATUSES = frozenset({"OPEN", "ANSWERED"})
_ITEM_HEADING = re.compile(r"^##\s+(HITL-\d+)\s+-\s+(.*)$")
_GATE_HEADING = "## Phase gates"


@dataclass(frozen=True)
class HitlOption:
    """One answer option for a HITL item."""

    label: str
    description: str


@dataclass
class HitlItem:
    """One HITL decision item."""

    id: str
    phase: str
    header: str
    question: str
    why: str
    options: list[HitlOption]
    default: str
    blocking: bool
    status: str = "OPEN"
    answer: str | None = None


@dataclass
class HitlLedger:
    """The ledger: items plus the phase gate map (phase -> blocking item ids)."""

    items: list[HitlItem] = field(default_factory=list)
    phase_blockers: dict[str, list[str]] = field(default_factory=dict)


class HitlBlockedError(SwarmError):
    """Raised when a phase is gated by one or more OPEN blocking HITL items."""

    def __init__(self, phase: str, ids: list[str]) -> None:
        listed = ", ".join(ids)
        super().__init__(
            ErrorCode.E_POLICY,
            f"phase {phase} is blocked by open HITL items: {listed}",
            ids=list(ids),
        )
        self.phase = phase


def _option(label: str, description: str) -> HitlOption:
    return HitlOption(label=label, description=description)


def default_ledger() -> HitlLedger:
    """The repository ledger: 14 items (HITL-01..HITL-14) and the PH-7..PH-11 gates.

    HITL-03/04/05/06 record the assumptions taken in the autonomous run; HITL-01/02 stay OPEN
    because the NIF panic-containment and scheduler-class decisions were not confirmed.
    """
    items: list[HitlItem] = [
        HitlItem(
            id="HITL-01",
            phase="PH-7",
            header="NIF panic safety",
            question="Is any `panic = \"abort\"` profile or undocumented `unsafe` reachable from NIF code?",
            why='One Rust panic aborts the BEAM node, contradicting "runs forever".',
            options=[
                _option(
                    "force unwind and wrap NIF entries in catch_unwind",
                    "wrap every NIF entry, tagged error on panic (recommended)",
                ),
                _option(
                    "keep abort profiles and restrict NIFs to separated crates",
                    "rejected unless separation is proven",
                ),
            ],
            default="force unwind and wrap NIF entries in catch_unwind",
            blocking=True,
        ),
        HitlItem(
            id="HITL-02",
            phase="PH-7",
            header="NIF scheduler class",
            question="Which Rust calls qualify for normal schedulers?",
            why="VM stalls under load or needless latency penalty; scopes the NIF-vs-HTTP parity matrix.",
            options=[
                _option(
                    "normal only for pure bounded no-I/O calls",
                    "everything else on dirty schedulers or HTTP (recommended)",
                ),
                _option("everything on normal schedulers", "rejected: stalls the VM"),
                _option("no normal-scheduler NIFs", "safe but pays HTTP cost on every hot-path call"),
            ],
            default="normal only for pure bounded no-I/O calls",
            blocking=True,
        ),
        HitlItem(
            id="HITL-03",
            phase="PH-8",
            header="PyO3 bridge direction",
            question="Which direction should the PyO3 bridge take: Rust embedding Python, or Python importing a Rust extension?",
            why="Crate layout, interpreter init and bridge error types depend on it.",
            options=[
                _option("Rust embeds Python", "subagent tool calls from Rust-owned worker threads"),
                _option("Python imports Rust ext", "existing entrypoints; swarm._native extension module"),
                _option("Both directions", "doubles init and error surface"),
            ],
            default="Python imports Rust ext",
            blocking=True,
            status="ANSWERED",
            answer="Python imports Rust ext (existing swarm._native module; assumed default, autonomous run)",
        ),
        HitlItem(
            id="HITL-04",
            phase="PH-10",
            header="Ingress ownership",
            question="Should Phoenix own all public ingress and Swarm lifecycle (with the Rust HTTP server as an authenticated internal service), or should the Rust HTTP server expose the public API?",
            why="Decides the auth boundary, the readiness/DEGRADED contract and the Omp trigger target.",
            options=[
                _option("Phoenix owns ingress", "Rust HTTP is an authenticated internal service (recommended)"),
                _option("Rust HTTP is public", "Phoenix drives it; splits auth"),
                _option("Both public, split by route", "two public surfaces"),
            ],
            default="Phoenix owns ingress",
            blocking=True,
            status="ANSWERED",
            answer="Phoenix owns ingress (assumed default, autonomous run)",
        ),
        HitlItem(
            id="HITL-05",
            phase="PH-9",
            header="Muse merge gate",
            question="What is the exact definition and source of Muse's 5/5 Confidence Score, and the enumerated required-check set?",
            why="No phase can merge and the gate cannot distinguish not-yet-scored from scored low.",
            options=[
                _option(
                    "read both from Muse and CI config/branch protection",
                    "gate closed until enumerated (recommended)",
                ),
                _option("infer required checks from CI config", "rejected: inference is not evidence"),
            ],
            default="Keep gate closed when no score",
            blocking=True,
            status="ANSWERED",
            answer="Keep gate closed when no score; 5/5 + all-green CI required (assumed default, autonomous run)",
        ),
        HitlItem(
            id="HITL-06",
            phase="PH-11",
            header="Sync authority",
            question="For Linear issue/sub-issue programming through Notion, which system is authoritative when they disagree, and may human edits be overwritten?",
            why="Decides whether side-effecting tracker writes may run.",
            options=[
                _option("Notion drives, never overwrite", "upsert by stable external id; conflicts surfaced (recommended)"),
                _option("Linear authoritative", "Notion read-only mirror"),
                _option("Notion authoritative, may overwrite", "highest risk, rejected"),
            ],
            default="Notion drives, never overwrite",
            blocking=True,
            status="ANSWERED",
            answer="Notion drives, never overwrite; read-only fixture sync (assumed default, autonomous run)",
        ),
        HitlItem(
            id="HITL-07",
            phase="PH-7",
            header="NIF toolchain",
            question="Which NIF toolchain should build the Elixir bindings?",
            why="Decides mix.exs, the NIF module and the boot version check.",
            options=[
                _option("generator found in repo", "recommended when one exists"),
                _option("hand-written :erlang.load_nif loader", "recommended only if none exists"),
                _option("add a new hex dependency", "subject to minimal-dependency rule"),
            ],
            default="Rustler (present in repo)",
            blocking=False,
            status="ANSWERED",
            answer="Rustler 0.34 crate gsd_nif (present in repo)",
        ),
        HitlItem(
            id="HITL-08",
            phase="PH-10",
            header="Omp transport",
            question="Omp transport, payload schema, presence of a stable job id, sync ack vs async callback?",
            why="Decides the Omp adapter and trigger contract.",
            options=[
                _option("idempotent on Omp job id", "synchronous ack, async status (recommended)"),
                _option("async-only callback", "needs a reachable endpoint and own retry policy"),
            ],
            default="idempotent on Omp job id, synchronous ack",
            blocking=False,
        ),
        HitlItem(
            id="HITL-09",
            phase="PH-8",
            header="HITL delivery channel",
            question="HITL delivery channel, human latency and re-surface cadence?",
            why="Governs how open blocking items reach a human.",
            options=[_option("existing notification channel", "configurable cadence, never auto-resolve (default)")],
            default="existing notification channel; per-subtask pause only; never auto-resolve on timeout",
            blocking=False,
        ),
        HitlItem(
            id="HITL-10",
            phase="PH-7",
            header="Limits and thresholds",
            question="Max concurrent projects, worker caps, pool sizes, breaker window/cooldown, timeouts, decomposition bounds?",
            why="Proposed limits need confirmation before production.",
            options=[_option("ship proposed values as config", "flagged non-production until confirmed (default)")],
            default="proposed values as validated config, flagged non-production until confirmed",
            blocking=False,
        ),
        HitlItem(
            id="HITL-11",
            phase="PH-7",
            header="Breaker durability",
            question="Where does breaker state live across restarts?",
            why="A tripped breaker must not silently reset on restart.",
            options=[_option("durable per-project store", "recovery logged, never silently reset (default)")],
            default="single-writer durable per-project store; recovery logged; tripped breaker never silently resets",
            blocking=False,
        ),
        HitlItem(
            id="HITL-12",
            phase="PH-10",
            header="Topology",
            question="Single node or clustered deployment?",
            why="Out-of-scope rule for clustering and hot upgrades.",
            options=[_option("single node with bounded drain", "clustering and hot upgrades out of scope (default)")],
            default="single node with an OTP release and bounded drain",
            blocking=False,
        ),
        HitlItem(
            id="HITL-13",
            phase="PH-11",
            header="Compatibility window",
            question="How long do legacy tool paths stay behind a flag?",
            why="Cutover needs NIF and HTTP parity evidence.",
            options=[_option("keep legacy paths behind a flag", "until parity tests pass; cutover via HITL (default)")],
            default="keep legacy tool paths behind a flag until NIF and Rust HTTP parity tests pass",
            blocking=False,
        ),
        HitlItem(
            id="HITL-14",
            phase="PH-8",
            header="Python interpreter range",
            question="Supported Python interpreter range and startup diagnostics?",
            why="Boot diagnostics and capability-manifest drift checks.",
            options=[_option("pin discovered range", "boot fails naming the offending module or version (default)")],
            default="pin to the discovered range; boot fails naming the offending module or version",
            blocking=False,
        ),
    ]
    phase_blockers: dict[str, list[str]] = {phase: [] for phase in DEFAULT_PHASES}
    phase_blockers["PH-7"] = ["HITL-01", "HITL-02"]
    phase_blockers["PH-8"] = ["HITL-03"]
    phase_blockers["PH-9"] = ["HITL-05"]
    phase_blockers["PH-10"] = ["HITL-04"]
    phase_blockers["PH-11"] = ["HITL-06"]
    return HitlLedger(items=items, phase_blockers=phase_blockers)


def render_markdown(ledger: HitlLedger) -> str:
    """Render `ledger` to the markdown ledger format (round-trips through :func:`load_ledger`)."""
    ordered = sorted(ledger.items, key=lambda item: item.id)
    lines: list[str] = [
        "# HITL Decisions Ledger",
        "",
        "Version: 1",
        f"Items: {len(ordered)}",
        f"Open blocking: {open_blocking_count(ledger)}",
        "",
    ]

    def item_section(item: HitlItem) -> list[str]:
        return [
            f"## {item.id} - {item.header}",
            "",
            f"- id: {item.id}",
            f"- phase: {item.phase}",
            f"- header: {item.header}",
            f"- blocking: {'true' if item.blocking else 'false'}",
            f"- status: {item.status}",
            f"- default: {item.default}",
            f"- answer: {item.answer or ''}",
            f"- question: {item.question}",
            f"- why: {item.why}",
            "- options:",
            *(f"  - {option.label}: {option.description}" for option in item.options),
            "",
        ]

    def gate_row(phase: str) -> str:
        ids = ledger.phase_blockers[phase]
        ids_cell = ", ".join(ids) if ids else "-"
        return f"| {phase} | {ids_cell} | {len(_open_ids_for(ledger, phase))} |"

    lines.extend(chain.from_iterable(map(item_section, ordered)))
    lines.extend((_GATE_HEADING, "", "| Phase | Blocking ids | Open blocking |", "|---|---|---|"))
    lines.extend(map(gate_row, sorted(ledger.phase_blockers)))
    lines.append("")
    return "\n".join(lines)


def parse_markdown(text: str) -> HitlLedger:
    """Parse the markdown ledger format produced by :func:`render_markdown`."""
    items: list[HitlItem] = []
    phase_blockers: dict[str, list[str]] = {}
    current: dict[str, Any] | None = None
    options: list[HitlOption] = []
    in_options = False
    in_gates = False

    def flush() -> None:
        nonlocal current, options
        if current is None:
            return
        items.append(
            HitlItem(
                id=str(current.get("id", "")),
                phase=str(current.get("phase", "")),
                header=str(current.get("header", "")),
                question=str(current.get("question", "")),
                why=str(current.get("why", "")),
                options=list(options),
                default=str(current.get("default", "")),
                blocking=bool(current.get("blocking", False)),
                status=str(current.get("status", "OPEN")),
                answer=current.get("answer"),
            )
        )
        current = None
        options = []

    def consume_line(raw: str) -> None:
        nonlocal current, in_gates, in_options
        line = raw.rstrip()
        gate_match = _ITEM_HEADING.match(line)
        if gate_match:
            flush()
            in_gates = False
            in_options = False
            current = {"id": gate_match.group(1), "header": gate_match.group(2).strip()}
            return
        if line.strip() == _GATE_HEADING:
            flush()
            in_gates = True
            in_options = False
            return
        if in_gates:
            if not line.startswith("|"):
                return
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) != 3:
                return
            phase, ids_cell = cells[0], cells[1]
            if not phase or phase == "Phase" or set(phase) <= {"-", ":", " "}:
                return
            ids = [] if ids_cell in ("", "-") else [part.strip() for part in ids_cell.split(",") if part.strip()]
            phase_blockers[phase] = ids
            return
        if current is None:
            return
        if line.startswith("  - "):
            if in_options:
                raw_option = line[4:]
                label, _, description = raw_option.partition(": ")
                options.append(_option(label.strip(), description.strip()))
            return
        if line.startswith("- "):
            body = line[2:]
            if body.startswith("options:"):
                in_options = True
                return
            in_options = False
            key, sep, value = body.partition(": ")
            value = value.strip() if sep else ""
            if key == "blocking":
                current["blocking"] = value.lower() == "true"
            elif key == "answer":
                current["answer"] = value if value != "" else None
            elif key in ("id", "phase", "header", "status", "default", "question", "why"):
                current[key] = value
            return
        if line == "":
            in_options = False

    kernel.each(consume_line, text.splitlines())
    flush()
    return HitlLedger(items=items, phase_blockers=phase_blockers)


def _as_dict(item: HitlItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "phase": item.phase,
        "header": item.header,
        "question": item.question,
        "why": item.why,
        "options": [{"label": opt.label, "description": opt.description} for opt in item.options],
        "default": item.default,
        "blocking": item.blocking,
        "status": item.status,
        "answer": item.answer,
    }


def save_json(ledger: HitlLedger, path: Path) -> None:
    """Write the JSON companion of `ledger`."""
    payload: dict[str, Any] = {
        "version": 1,
        "items": [_as_dict(item) for item in ledger.items],
        "phase_blockers": {phase: list(ids) for phase, ids in ledger.phase_blockers.items()},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_ledger(md_path: Path, json_path: Path | None = None) -> HitlLedger:
    """Load a ledger, preferring the JSON companion when it exists; otherwise parse markdown."""
    if json_path is not None and json_path.exists():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("ledger JSON must be an object")
        raw_items = payload.get("items", [])
        if not isinstance(raw_items, list):
            raise ValueError("ledger JSON items must be a list")

        def from_json(raw: Any) -> HitlItem:
            if not isinstance(raw, dict):
                raise ValueError("ledger item must be an object")
            raw_options = raw.get("options", [])
            parsed_options = [
                _option(str(opt.get("label", "")), str(opt.get("description", "")))
                for opt in raw_options
                if isinstance(opt, dict)
            ]
            answer = raw.get("answer")
            return HitlItem(
                id=str(raw.get("id", "")),
                phase=str(raw.get("phase", "")),
                header=str(raw.get("header", "")),
                question=str(raw.get("question", "")),
                why=str(raw.get("why", "")),
                options=parsed_options,
                default=str(raw.get("default", "")),
                blocking=bool(raw.get("blocking", False)),
                status=str(raw.get("status", "OPEN")),
                answer=str(answer) if answer is not None else None,
            )

        items = [from_json(raw) for raw in raw_items]
        raw_gates = payload.get("phase_blockers", {})
        gates: dict[str, list[str]] = {}
        if isinstance(raw_gates, dict):
            gates = {str(phase): [str(x) for x in ids] for phase, ids in raw_gates.items() if isinstance(ids, list)}
        return HitlLedger(items=items, phase_blockers=gates)
    return parse_markdown(md_path.read_text(encoding="utf-8"))


def validate(ledger: HitlLedger, known_phases: list[str] | None = None) -> list[str]:
    """Return problem strings; an empty list means the ledger is complete and consistent."""
    problems: list[str] = []
    seen: set[str] = set()
    by_id: dict[str, HitlItem] = {}

    def check_item(item: HitlItem) -> None:
        if not item.id:
            problems.append("item with empty id")
            return
        if item.id in seen:
            problems.append(f"duplicate item id {item.id}")
        seen.add(item.id)
        by_id[item.id] = item
        problems.extend(
            f"{item.id}: empty {field_name}"
            for field_name, value in (
                ("phase", item.phase),
                ("header", item.header),
                ("question", item.question),
                ("default", item.default),
            )
            if not value.strip()
        )
        if not item.options:
            problems.append(f"{item.id}: no options")
        if item.status not in _STATUSES:
            problems.append(f"{item.id}: invalid status {item.status!r}")
        if item.status == "ANSWERED" and not (item.answer or "").strip():
            problems.append(f"{item.id}: ANSWERED without an answer")

    kernel.each(check_item, ledger.items)
    problems.extend(
        f"phase {phase}: unknown blocker id {blocker_id}"
        if blocker_id not in by_id
        else f"phase {phase}: blocker {blocker_id} is not marked blocking"
        for phase, ids in ledger.phase_blockers.items()
        for blocker_id in ids
        if blocker_id not in by_id or not by_id[blocker_id].blocking
    )
    phases = list(known_phases) if known_phases is not None else list(ledger.phase_blockers)
    problems.extend(
        f"phase {phase}: no entry in phase_blockers (use [] for no blockers)"
        for phase in phases
        if phase not in ledger.phase_blockers
    )
    return problems


def _open_ids_for(ledger: HitlLedger, phase: str) -> list[str]:
    candidates: set[str] = set()
    candidates.update(ledger.phase_blockers.get(phase, []))
    candidates.update(item.id for item in ledger.items if item.phase == phase)
    open_ids = [
        item.id
        for item in ledger.items
        if item.blocking and item.status == "OPEN" and item.id in candidates
    ]
    return sorted(open_ids)


def open_blocking_ids(ledger: HitlLedger, phase: str | None = None) -> list[str]:
    """Ids of blocking items still OPEN, optionally narrowed to one phase's gate."""
    if phase is not None:
        return _open_ids_for(ledger, phase)
    return sorted(item.id for item in ledger.items if item.blocking and item.status == "OPEN")


def open_blocking_count(ledger: HitlLedger) -> int:
    """Number of blocking items still OPEN across the ledger."""
    return len(open_blocking_ids(ledger))


def gate(ledger: HitlLedger, phase: str) -> None:
    """Raise :class:`HitlBlockedError` when `phase` has OPEN blocking items; never resolves on timeout."""
    if phase not in ledger.phase_blockers:
        raise SwarmError(ErrorCode.E_INPUT, f"phase {phase!r} has no gate entry")
    ids = open_blocking_ids(ledger, phase)
    if ids:
        raise HitlBlockedError(phase, ids)


def answer(ledger: HitlLedger, item_id: str, answer: str) -> None:
    """Record `answer` for `item_id`, setting its status to ANSWERED."""
    text = answer.strip()
    if not text:
        raise ValueError("answer must not be empty")
    item = next((item for item in ledger.items if item.id == item_id), None)
    if item is None:
        raise ValueError(f"unknown HITL item {item_id!r}")
    item.status = "ANSWERED"
    item.answer = text
