"""Cited decisions for every ``Route.default`` in the GSD engine selection.

``swarm/engine_select.py`` resolves an unset/empty ``GSD_ENGINE`` through
``Route.default`` (read at call time): the engine an unset call runs
(``"python"`` or ``"rust"``). Until SP-7 every default was an unreferenced
literal or a bare data constant, so a flip of one route's default had no
recorded rationale. This module is that record: every ``Route.default`` that
goes through ``engine_select`` — the three ``orch_status`` routes, the two
inline write routes, the ``gate_route`` factory, and the four gate scripts
that instantiate it — resolves here to one cited decision.

A decision is either ``default-by-data`` (the value lives in a named data
constant a flip edits in one place) or ``default-by-decision`` (the value is
an inline literal kept in Python by an explicit decision, with the
conditions for revisiting it). Either way ``default`` is the value the route
actually resolves to today and ``evidence`` names the file/symbol that holds
it, so ``tests/test_sp7_engine_defaults.py`` can prove the registry covers
every route without a hard-coded drift list.

Adding a route means adding a decision here in the same change: the test
walks ``swarm/engine_select.py`` and ``scripts/*.py`` and fails on any
``Route.default`` / ``run_gate_engine`` it cannot see here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    """One cited default-engine decision for one route.

    ``route_id`` is ``"<script>:<route>"`` (``"engine_select:gate_route"``
    for the shared gate factory). ``source`` is the symbol/expression the
    default is read from, verbatim enough for the test to match a discovered
    route to its decision: a ``DEFAULT_ENGINE*`` name for
    ``default-by-data``, or the inline-literal marker for
    ``default-by-decision``. ``default`` is the value that expression
    resolves to today.
    """

    route_id: str
    script: str
    default: str
    kind: str  # "default-by-data" | "default-by-decision"
    rationale: str
    evidence: str
    source: str


# Every Route.default that goes through engine_select resolves here.
# Rationale keeps to what the code already says (select_engine: an unset
# call reaches the binary only when a binary is found and the route's
# grammar serves the argv; a write is never run twice); the recorded
# decision is to keep the out-of-the-box engine Python until a route's
# Rust leg is proven, which the parity harness does per route.
ENGINE_DEFAULT_DECISIONS: dict[str, Decision] = {
    "orch_status:transition": Decision(
        route_id="orch_status:transition",
        script="orch_status",
        default="python",
        kind="default-by-data",
        rationale="The write route is never run twice: Python answers unless the binary commits. Keep the default Python until the transition Rust leg is proven per gate.",
        evidence="scripts/orch_status.py:558 (DEFAULT_ENGINE_WRITE), :1020 (WRITE_ROUTE)",
        source="DEFAULT_ENGINE_WRITE",
    ),
    "orch_status:ingest": Decision(
        route_id="orch_status:ingest",
        script="orch_status",
        default="python",
        kind="default-by-data",
        rationale="Ingest writes signatures; a default flip is separate from the transition row so one route can move without moving the other. Keep Python by default.",
        evidence="scripts/orch_status.py:559 (DEFAULT_ENGINE_INGEST), :1034 (INGEST_ROUTE)",
        source="DEFAULT_ENGINE_INGEST",
    ),
    "orch_status:read": Decision(
        route_id="orch_status:read",
        script="orch_status",
        default="python",
        kind="default-by-data",
        rationale="Read fallback is safe (Python answers whenever the binary cannot), but the default stays Python until the read Rust leg is proven by the parity harness.",
        evidence="scripts/orch_status.py:547 (DEFAULT_ENGINE), :1047 (READ_ROUTE)",
        source="DEFAULT_ENGINE",
    ),
    "orch_assign:assign": Decision(
        route_id="orch_assign:assign",
        script="orch_assign",
        default="python",
        kind="default-by-decision",
        rationale="The default row stays Python; GSD_ENGINE=rust serves --json inside the known flags only. No Rust leg proven yet, so no default move.",
        evidence="scripts/orch_assign.py:165 (comment), :211 (default=lambda: \"python\")",
        source="inline:python",
    ),
    "orch_plan:plan": Decision(
        route_id="orch_plan:plan",
        script="orch_plan",
        default="python",
        kind="default-by-decision",
        rationale="The default row stays Python; GSD_ENGINE=rust hands the call to the host plan route only on explicit request. No default move without parity proof.",
        evidence="scripts/orch_plan.py:1194 (comment), :1355 (default=lambda: \"python\")",
        source="inline:python",
    ),
    "engine_select:gate_route": Decision(
        route_id="engine_select:gate_route",
        script="engine_select",
        default="python",
        kind="default-by-decision",
        rationale="The shared gate factory defaults to Python: a gate verdict is committed once and never run twice, so an unverified Rust default could double-write. Each gate's explicit rust leg is proven separately.",
        evidence="swarm/engine_select.py:504 (gate_route: default=lambda: \"python\")",
        source="inline:python",
    ),
    "qa_gate:qa-gate": Decision(
        route_id="qa_gate:qa-gate",
        script="qa_gate",
        default="python",
        kind="default-by-decision",
        rationale="Instantiates the gate factory (engine_select:gate_route): the verdict write is never run twice, so the default stays Python.",
        evidence="scripts/qa_gate.py:367 (run_gate_engine, route_name=\"qa-gate\") via swarm/engine_select.py:504",
        source="gate_route",
    ),
    "rev_gate:rev-gate": Decision(
        route_id="rev_gate:rev-gate",
        script="rev_gate",
        default="python",
        kind="default-by-decision",
        rationale="Instantiates the gate factory (engine_select:gate_route): the verdict write is never run twice, so the default stays Python.",
        evidence="scripts/rev_gate.py:315 (run_gate_engine, route_name=\"rev-gate\") via swarm/engine_select.py:504",
        source="gate_route",
    ),
    "sec_gate:sec-gate": Decision(
        route_id="sec_gate:sec-gate",
        script="sec_gate",
        default="python",
        kind="default-by-decision",
        rationale="Instantiates the gate factory (engine_select:gate_route): the verdict write is never run twice, so the default stays Python.",
        evidence="scripts/sec_gate.py:368 (run_gate_engine, route_name=\"sec-gate\") via swarm/engine_select.py:504",
        source="gate_route",
    ),
    "rel_plan:rel-plan": Decision(
        route_id="rel_plan:rel-plan",
        script="rel_plan",
        default="python",
        kind="default-by-decision",
        rationale="Instantiates the gate factory (engine_select:gate_route): the verdict write is never run twice, so the default stays Python.",
        evidence="scripts/rel_plan.py:214 (run_gate_engine, route_name=\"rel-plan\") via swarm/engine_select.py:504",
        source="gate_route",
    ),
}


def decisions() -> dict[str, Decision]:
    """The decision registry, keyed by route id (a copy; the module dict is the record)."""
    return dict(ENGINE_DEFAULT_DECISIONS)


def get_decision(route_id: str) -> Decision:
    """The decision for ``route_id``; ``KeyError`` when no decision is recorded for it."""
    return ENGINE_DEFAULT_DECISIONS[route_id]


def route_ids() -> list[str]:
    """Every route id with a recorded decision, in registry order."""
    return list(ENGINE_DEFAULT_DECISIONS)
