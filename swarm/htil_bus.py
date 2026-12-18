"""HTIL bus round trip (P-SPE-20 Phase 5, E6).

The missing half of SWU-8 (SPE-46156 / SPE-46157): until this module, an
HTIL wait in a swarm graph was a *local stub* — `swarm.waiting` defines
the `notes["bus_wait"]` record contract and `swarm.fsm_map.htil_burn`
computes the burn locally, but nothing published the wait anywhere and
no answer could arrive. The shared bus itself already exists server-side
(agent-substrate SB-4 F6, `packages/mcp-server/src/loop-htil-bus.ts`):
the `htil_questions` coordination-index table is the queue's truth, and
the swarm-facing doors are the MCP tools `htil_ask` (write), `htil_queue`
(read) and `htil_answer` (write). No substrate counterpart change was
needed — this module is the swarm-side client plus the scheduler half.

Publish half: :meth:`HtilBusClient.publish_wait` files the wait on the
bus through `htil_ask` in the Clarification shape the bus defines
(header / question / why / options / default / blocking + the bus
envelope project / graph_id / node_id / correlation_id / severity),
carrying the caller's own question id (the waiting node's item id). The
bus dedups by *shape fingerprint* — SHA-256 of the canonical JSON of
{header, question, sorted option labels}, text normalised (trim,
lowercase, collapsed whitespace, trailing sentence punctuation stripped)
— replicated here exactly (:func:`shape_fingerprint`) so a swarm caller
can predict the fingerprint and verify the server's returned one. A
repeat publish of an open shape is the bus's own dedup: it attaches and
returns the existing item (`deduped`), never a second item.

Answer half: answers travel back as ledger events on the closed
vocabulary — kind `note`, `payload.action` `loop.htil.answer`, emitted
server-side by the bus's own `htil_answer` door (the action is reserved;
swarm never forges it). Delivery rides the E5 wake channel
(`swarm.substrate_wake.WakeConsumer.poll_steering`, which already
delivers `loop.htil.answer` notes). :class:`HtilScheduler` matches each
delivered answer to a registered wait by question id (falling back to
graph + node), maps it to exactly one scheduler transition of the
answered kind — resume / rework / escalate — and records that transition
as a contract event in the run record (`htil.transition`, mapped onto
the existing `note` kind in `substrate_tee.TYPE_KINDS`; the fabric action
rides in the payload, no new event kinds). An answer is consumed exactly
once: a redelivery, or an answer for an unknown / already-transitioned
wait, produces no second transition.

The answered kind: the bus answer text is the owner's answer. The kind
is read, in order, from the answer event payload's `transition` field
when it names one of the three kinds, else from the answer text itself
when it *is* one of the three kinds (case-insensitive, surrounding
punctuation ignored — the bus's own shape normalisation), else the
answer is a substantive reply and the kind is `resume` (the asking graph
resumes from the answer text, which is the bus's stated contract).

Burn: the waiting-on-bus burn is live in the status view two ways, both
from the same inputs — `swarm.waiting.explain_waiting` surfaces the
bus_wait record's burn via `fsm_map.htil_burn` (extended here to carry
the fingerprint and the bus's due/burn status), and
:meth:`HtilBusClient.queue` reads the bus's own queue projection whose
`wait_ms` is the server's measure of the same age. The round-trip test
pins the two equal.

Fail posture matches the rest of the integration (substrate_wake):
off (no SUBSTRATE_URL) is a typed `off` outcome and no call; a server
refusal is typed data (`rule`); unreachable/error is `unavailable`.
Nothing here raises into a run for a fabric failure. Effects stay
Python; Solana untouched.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

from . import fsm_map, runlog, substrate_client
from .substrate_wake import SteeringNote, WakeConsumer

# The MCP tools of the bus's swarm-facing doors (agent-substrate mcp.ts).
TOOL_ASK = "htil_ask"
TOOL_QUEUE = "htil_queue"
TOOL_ANSWER = "htil_answer"

ASK_ACTION = "loop.htil.ask"
ANSWER_ACTION = "loop.htil.answer"

# Outcome statuses (mirroring substrate_wake's vocabulary).
PUBLISHED = "published"
REFUSED = "refused"        # the server answered and said no; `rule` names why
UNAVAILABLE = "unavailable"  # no usable answer (unreachable / error / busy)
OFF = "off"                # the integration is off; nothing was sent

# The three scheduler transitions an HTIL answer can drive.
RESUME = "resume"
REWORK = "rework"
ESCALATE = "escalate"
ANSWER_KINDS = frozenset({RESUME, REWORK, ESCALATE})

# swarm.waiting's sla_class vocabulary -> the bus's severity vocabulary.
# waiting records carry sla_class in {standard, expedited, critical}
# (fsm_map.htil_burn passes it through); the bus burns under
# {normal, high, critical} with thresholds 72h / 24h / 4h.
SLA_TO_SEVERITY = {"standard": "normal", "normal": "normal",
                   "expedited": "high", "high": "high",
                   "critical": "critical"}
SEVERITY_TO_SLA = {"normal": "standard", "high": "expedited", "critical": "critical"}

_TRAILING_PUNCT = re.compile(r"[.?!]+$")
_WHITESPACE = re.compile(r"\s+")


def normalise_shape_text(text: str) -> str:
    """The bus's shape normalisation (loop-htil-bus.ts normaliseShapeText)."""
    out = _WHITESPACE.sub(" ", text.strip().lower())
    return _TRAILING_PUNCT.sub("", out).strip()


def shape_fingerprint(header: str, question: str,
                      options: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] = ()) -> str:
    """The bus's shape fingerprint: SHA-256 of the canonical JSON of
    {header, options, question} — header/question normalised, options the
    sorted normalised option labels. Project, graph, node, why-text,
    default and severity are NOT in the shape (the bus's own rule)."""
    labels = sorted(normalise_shape_text(str(o.get("label") or "")) for o in options)
    canonical = json.dumps(
        {"header": normalise_shape_text(header), "options": labels,
         "question": normalise_shape_text(question)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def answer_kind(note: SteeringNote) -> str:
    """The scheduler transition kind one delivered HTIL answer drives."""
    payload = note.payload
    named = payload.get("transition")
    if isinstance(named, str) and named.strip().lower() in ANSWER_KINDS:
        return named.strip().lower()
    answer = payload.get("answer")
    if isinstance(answer, str):
        word = normalise_shape_text(answer)
        if word in ANSWER_KINDS:
            return word
        if word == "resolve":
            return RESUME
    return RESUME


class BusTransport(Protocol):
    """One MCP tool call, classified. The default is substrate_client's."""

    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome: ...


class _ClientTransport:
    def __init__(self, env: Mapping[str, str] | None, surface: str | None) -> None:
        self._env = env
        self._surface = surface

    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
        return substrate_client.mcp_call_outcome(tool, arguments, self._env, surface=self._surface)


def _refusal_rule(detail: str) -> str:
    for rule in ("not_open", "not_found", "bad_request", "redaction_refused", "io"):
        if rule in detail:
            return rule
    return "refused"


@dataclass(frozen=True)
class PublishOutcome:
    """What one publish attempt came to. Branch on `status` / `rule`."""

    status: str  # PUBLISHED | REFUSED | UNAVAILABLE | OFF
    question_id: str = ""
    fingerprint: str = ""       # the bus's fingerprint for the item
    local_fingerprint: str = ""  # this module's computation, for verification
    deduped: bool = False
    bus_status: str = ""        # the item's bus status (open, ...) when known
    severity: str = ""
    due_at: str | None = None
    rule: str = ""
    detail: str = ""
    record: Mapping[str, Any] = field(default_factory=dict)  # the bus_wait record


@dataclass(frozen=True)
class QueueItem:
    """One open item on the bus surface, as `htil_queue` shapes it."""

    question_id: str
    header: str = ""
    question: str = ""
    project: str = ""
    graph_id: str = ""
    node_id: str | None = None
    severity: str = ""
    burn: str = ""              # the bus's burn status (healthy/approaching/breached/...)
    wait_ms: int | None = None  # the bus's own measure of the wait's age
    due_at: str | None = None
    expiry: str | None = None
    askers: int = 0


@dataclass(frozen=True)
class AnswerOutcome:
    """What one `htil_answer` attempt came to."""

    status: str  # "answered" | REFUSED | UNAVAILABLE | OFF
    question_id: str = ""
    answered_at: str | None = None
    rule: str = ""
    detail: str = ""


class HtilBusClient:
    """The swarm-side HTIL bus client: publish, queue read, answer.

    One client per running/waiting swarm. `transport` is injectable for
    tests; production uses substrate_client over the caller's env/surface.
    Publish/transition records land in the run record via runlog (pass
    `record=False` to keep the client record-silent, e.g. a probe).
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        surface: str | None = None,
        transport: BusTransport | None = None,
        record: bool = True,
        correlation_id: str | None = None,
        root: str | Any | None = None,
        state_dir: str | Any | None = None,
    ) -> None:
        self._transport: BusTransport = transport or _ClientTransport(env, surface)
        self._record_enabled = record
        self._correlation_id = correlation_id
        self._root = root
        self._state_dir = state_dir

    # -- publish ------------------------------------------------------------------

    def publish_wait(
        self,
        *,
        question_id: str,
        project: str,
        graph_id: str,
        node_id: str | None = None,
        header: str,
        question: str,
        why: str | None = None,
        options: list[Mapping[str, Any]] | None = None,
        default: str | None = None,
        blocking: bool = True,
        sla_class: str = "standard",
        severity: str | None = None,
        created_s: float | None = None,
    ) -> PublishOutcome:
        """Publish one HTIL wait to the shared bus and return its record.

        On PUBLISHED the outcome carries the `bus_wait` record contract
        `swarm.waiting` explains — {item_id, project, sla_class,
        created_s} — extended with the bus identity (fingerprint,
        graph_id, node_id, question_id, due_at), so the status view's
        burn and the bus surface name the same wait.
        """
        sev = severity or SLA_TO_SEVERITY.get(sla_class, "normal")
        local_fp = shape_fingerprint(header, question, tuple(options or ()))
        created = time.time() if created_s is None else float(created_s)
        args: dict[str, Any] = {
            "project": project,
            "graph_id": graph_id,
            "question_id": question_id,
            "header": header,
            "question": question,
            "blocking": bool(blocking),
            "severity": sev,
        }
        if node_id is not None:
            args["node_id"] = node_id
        if self._correlation_id is not None:
            args["correlation_id"] = self._correlation_id
        if why is not None:
            args["why"] = why
        if options:
            args["options"] = [dict(o) for o in options]
        if default is not None:
            args["default"] = default
        outcome = self._transport.call(TOOL_ASK, args)
        if outcome.status == "off":
            return PublishOutcome(OFF, question_id=question_id, local_fingerprint=local_fp,
                                  detail=outcome.detail)
        if outcome.status == "refused":
            return PublishOutcome(REFUSED, question_id=question_id, local_fingerprint=local_fp,
                                  rule=_refusal_rule(outcome.detail), detail=outcome.detail)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return PublishOutcome(UNAVAILABLE, question_id=question_id, local_fingerprint=local_fp,
                                  detail=outcome.detail or outcome.status)
        value = outcome.value
        if value.get("error"):
            return PublishOutcome(REFUSED, question_id=question_id, local_fingerprint=local_fp,
                                  rule=_refusal_rule(str(value.get("error"))),
                                  detail=str(value.get("error")))
        bus_fp = str(value.get("fingerprint") or "")
        record: dict[str, Any] = {
            "item_id": str(value.get("question_id") or question_id),
            "question_id": str(value.get("question_id") or question_id),
            "project": project,
            "sla_class": SEVERITY_TO_SLA.get(str(value.get("severity") or sev), "standard"),
            "created_s": created,
            "fingerprint": bus_fp,
            "graph_id": graph_id,
            "node_id": node_id,
            "published": True,
            "deduped": bool(value.get("deduped")),
        }
        if value.get("due_at") is not None:
            record["due_at"] = value.get("due_at")
        got = PublishOutcome(
            PUBLISHED,
            question_id=record["question_id"],
            fingerprint=bus_fp,
            local_fingerprint=local_fp,
            deduped=bool(value.get("deduped")),
            bus_status=str(value.get("status") or ""),
            severity=str(value.get("severity") or sev),
            due_at=value.get("due_at") if isinstance(value.get("due_at"), str) else None,
            record=record,
        )
        self._guard(lambda: runlog.emit("htil.bus.published", {
            "question_id": got.question_id,
            "fingerprint": got.fingerprint,
            "project": project,
            "graph_id": graph_id,
            "node_id": node_id,
            "deduped": got.deduped,
            "action": "swarm.htil.publish",
        }, source="htil_bus", correlation_id=self._correlation_id,
            root=self._root, state_dir=self._state_dir))
        return got

    # -- queue read -----------------------------------------------------------------

    def queue(self, *, project: str | None = None) -> list[QueueItem] | None:
        """The bus surface's open items, or None when no usable answer
        came back (off / unreachable / error). The queue is the truth."""
        args: dict[str, Any] = {}
        if project is not None:
            args["project"] = project
        outcome = self._transport.call(TOOL_QUEUE, args)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return None
        rows = outcome.value.get("items")
        if not isinstance(rows, list):
            return None
        out: list[QueueItem] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            wait = row.get("wait_ms")
            out.append(QueueItem(
                question_id=str(row.get("question_id") or ""),
                header=str(row.get("header") or ""),
                question=str(row.get("question") or ""),
                project=str(row.get("project") or ""),
                graph_id=str(row.get("graph_id") or ""),
                node_id=row.get("node_id") if isinstance(row.get("node_id"), str) else None,
                severity=str(row.get("severity") or ""),
                burn=str(row.get("burn") or ""),
                wait_ms=int(wait) if isinstance(wait, (int, float)) and not isinstance(wait, bool) else None,
                due_at=row.get("due_at") if isinstance(row.get("due_at"), str) else None,
                expiry=row.get("expiry") if isinstance(row.get("expiry"), str) else None,
                askers=int(row.get("askers") or 0) if isinstance(row.get("askers"), (int, float)) else 0,
            ))
        return out

    def queue_item(self, question_id: str, *, project: str | None = None) -> QueueItem | None:
        """One open item by question id from the bus surface, or None."""
        for item in self.queue(project=project) or []:
            if item.question_id == question_id:
                return item
        return None

    # -- answer (the owner's door, for completeness) --------------------------------

    def answer(self, *, question_id: str, answer: str, answered_by: str) -> AnswerOutcome:
        """Answer one open bus question through the bus's own door. The
        bus stores the answer and emits the `loop.htil.answer` event the
        asking graph resumes from — this client never emits that action."""
        outcome = self._transport.call(TOOL_ANSWER, {
            "question_id": question_id, "answer": answer, "answered_by": answered_by,
        })
        if outcome.status == "off":
            return AnswerOutcome(OFF, question_id=question_id, detail=outcome.detail)
        if outcome.status == "refused":
            return AnswerOutcome(REFUSED, question_id=question_id,
                                 rule=_refusal_rule(outcome.detail), detail=outcome.detail)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return AnswerOutcome(UNAVAILABLE, question_id=question_id,
                                 detail=outcome.detail or outcome.status)
        value = outcome.value
        if value.get("error"):
            return AnswerOutcome(REFUSED, question_id=question_id,
                                 rule=_refusal_rule(str(value.get("error"))),
                                 detail=str(value.get("error")))
        return AnswerOutcome(
            "answered",
            question_id=str(value.get("question_id") or question_id),
            answered_at=value.get("answered_at") if isinstance(value.get("answered_at"), str) else None,
        )

    # -- run record -------------------------------------------------------------------

    def _guard(self, thunk: Callable[[], Any]) -> None:
        if not self._record_enabled:
            return
        try:
            thunk()
        except Exception:  # noqa: BLE001 - the record never disturbs the bus
            pass


@dataclass(frozen=True)
class PendingWait:
    """One registered HTIL wait the scheduler is holding."""

    question_id: str
    node_id: str
    graph_id: str
    record: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HtilTransition:
    """One answer-driven scheduler transition, as recorded."""

    question_id: str
    node_id: str
    graph_id: str
    kind: str  # RESUME | REWORK | ESCALATE
    answer: Any
    answered_by: str | None
    from_state: str = "NODE_WAITING_ON_HTIL"
    to_state: str = ""


_TO_STATE = {RESUME: "NODE_RESUMED", REWORK: "NODE_REWORK", ESCALATE: "NODE_ESCALATED"}


class HtilScheduler:
    """The answer-driven transition half: registered waits + E5 delivery.

    Holds the waits this graph published (by question id), polls the wake
    channel for `loop.htil.answer` notes, and applies each answer as
    exactly one recorded transition. Consumed question ids are remembered
    for the scheduler's life, so a redelivered answer can never drive a
    second transition.
    """

    def __init__(
        self,
        consumer: WakeConsumer,
        *,
        record: bool = True,
        correlation_id: str | None = None,
        root: str | Any | None = None,
        state_dir: str | Any | None = None,
    ) -> None:
        self._consumer = consumer
        self._waits: dict[str, PendingWait] = {}
        self._consumed: set[str] = set()
        self._record_enabled = record
        self._correlation_id = correlation_id
        self._root = root
        self._state_dir = state_dir
        self.transitions: list[HtilTransition] = []

    def register(self, wait: PendingWait) -> None:
        self._waits[wait.question_id] = wait

    def register_publish(self, outcome: PublishOutcome, *, node_id: str, graph_id: str) -> PendingWait:
        wait = PendingWait(question_id=outcome.question_id, node_id=node_id,
                           graph_id=graph_id, record=outcome.record)
        self.register(wait)
        return wait

    def pending(self) -> list[PendingWait]:
        return [w for qid, w in self._waits.items() if qid not in self._consumed]

    def poll_and_apply(self, *, graph_id: str | None = None,
                       session_id: str | None = None) -> list[HtilTransition]:
        """Poll the wake channel once and apply every new HTIL answer."""
        notes = self._consumer.poll_steering(
            graph_id=graph_id, session_id=session_id,
            actions=frozenset({ANSWER_ACTION}),
        )
        return self.apply_answers(notes)

    def wait_and_apply(self, *, timeout_s: float, graph_id: str | None = None,
                       session_id: str | None = None) -> list[HtilTransition]:
        """Block on the wake channel until an HTIL answer lands (or the
        timeout elapses), then apply every answer delivered."""
        notes = self._consumer.wait_for_steering(
            timeout_s=timeout_s, graph_id=graph_id, session_id=session_id,
            actions=frozenset({ANSWER_ACTION}),
        )
        return self.apply_answers(notes)

    def apply_answers(self, notes: list[SteeringNote]) -> list[HtilTransition]:
        """Apply delivered answer notes: exactly one transition per wait."""
        applied: list[HtilTransition] = []
        for note in notes:
            if note.action != ANSWER_ACTION:
                continue
            wait = self._match(note)
            if wait is None or wait.question_id in self._consumed:
                continue
            self._consumed.add(wait.question_id)
            kind = answer_kind(note)
            transition = HtilTransition(
                question_id=wait.question_id,
                node_id=wait.node_id,
                graph_id=wait.graph_id,
                kind=kind,
                answer=note.payload.get("answer"),
                answered_by=(note.payload.get("answered_by")
                             if isinstance(note.payload.get("answered_by"), str) else None),
                to_state=_TO_STATE[kind],
            )
            self.transitions.append(transition)
            applied.append(transition)
            self._record(transition, note)
        return applied

    def _match(self, note: SteeringNote) -> PendingWait | None:
        qid = note.payload.get("question_id")
        if isinstance(qid, str) and qid in self._waits:
            return self._waits[qid]
        for wait in self._waits.values():
            if wait.graph_id == note.graph_id and wait.node_id == note.node_id:
                return wait
        return None

    def _record(self, transition: HtilTransition, note: SteeringNote) -> None:
        if not self._record_enabled:
            return
        try:
            runlog.emit("htil.transition", {
                "action": "swarm.htil.transition",
                "question_id": transition.question_id,
                "node_id": transition.node_id,
                "graph_id": transition.graph_id,
                "transition": transition.kind,
                "from": transition.from_state,
                "to": transition.to_state,
                "answer": transition.answer,
                "answered_by": transition.answered_by,
                "bus_event_ts": note.ts,
            }, source="htil_bus", correlation_id=self._correlation_id,
                root=self._root, state_dir=self._state_dir)
        except Exception:  # noqa: BLE001 - the record never disturbs the scheduler
            pass


def burn_for_record(record: Mapping[str, Any], *, now_s: float) -> dict[str, Any] | None:
    """The live burn of one published bus_wait record, via fsm_map.htil_burn
    — the same computation the status view (`swarm.waiting`) surfaces."""
    item_id, created, sla = record.get("item_id"), record.get("created_s"), record.get("sla_class")
    if not isinstance(item_id, str) or not item_id:
        return None
    if not isinstance(created, (int, float)) or isinstance(created, bool):
        return None
    if not isinstance(sla, str):
        return None
    return fsm_map.htil_burn(item_id, sla, now_s, float(created))
