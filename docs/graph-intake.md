# Phase 10 — graph intake, stage projection, one intake in two syntaxes (U38–U40)

Phase 10 gives the swarm a second way in. Until now a run started from a
brief: prose that A01 decomposed into a task DAG. Phase 10 adds a
**graph form** beside the brief form — a machine-supplied graph (an
uplifted Graph of Thought) that enters the same intake as nodes, capabilities
and edges, with **no A01 prose re-decomposition** — plus a stage projection
that mirrors an external workflow FSM onto the pool, and a mechanical proof
that the two syntaxes are one intake, not two.

> **Honest state (read this first).** The Ultrathink FSM record is the
> `PhaseLoopState` JSON written by `claude-ultrathink`
> `src/workflow/phase-loop.ts` (`FSM_SCHEMA_VERSION=2`, one file per
> `runtimeId`), and `swarm/stage_projection.py` is wired to it: the adapter
> reads that record and derives the lifecycle with a faithful port of
> `deriveLifecycle`. The projection moves only when the adapter supplies a
> stage; with no record supplied, it does not move at all, and that
> stillness is the correct state, not a gap to paper over.

| Unit | Artifact | Truth it serves | Blocking behaviour |
| --- | --- | --- | --- |
| U38 graph-form intake | `swarm/graph_intake.py` (`validate_graph`, `schedule_waves`), `scripts/orch_from_graph.py`, `scripts/orch_plan.py --pattern custom` | The supplied graph | An invalid graph is a typed refusal; **never a partial plan** |
| U39 stage projection | `swarm/stage_projection.py`, `workflow_stage_projection` on the pool in `swarm.live.v1` | The external Ultrathink FSM (single truth) | On disagreement the FSM wins, the projection is corrected, one `stage.drift` event is emitted |
| U40 one intake, two syntaxes | `tests/test_graph_equivalence.py` | Mechanical equivalence of brief form and graph form | A non-empty `(capability, agent, depends_on)` diff fails the evidence |

The three units are file-disjoint by design: intake validation/scheduling,
stage projection, and the equivalence evidence share no file.

## U38 — Graph-form intake beside the brief form

### The two forms

| | Brief form (existing) | Graph form (U38) |
| --- | --- | --- |
| Input | A prose brief | A graph: nodes, each naming a capability, joined by dependency edges |
| Decomposition | A01 decomposes the brief into a task DAG (`orch_plan` patterns, or an ad-hoc custom plan) | None — the graph *is* the decomposition; no A01 prose re-decomposition happens for uplifted graphs |
| Plan path | `scripts/orch_plan.py --pattern <pattern>` | `scripts/orch_from_graph.py` converts the validated graph, then `scripts/orch_plan.py --pattern custom --plan <file>` plans it |
| Output | A plan of tasks | The same plan shape (see U40) |

### Mapping

The conversion is a direct, mechanical mapping — it interprets nothing:

| Graph element | Becomes | Rule |
| --- | --- | --- |
| Node | Task | One node produces one task in the custom plan |
| Node's capability | Agent | The capability determines the agent through the swarm's capability→agent routing; a capability never resolves to an agent outside the roster |
| Edge (`depends_on`) | Task dependency | An edge from node A to node B records that A's task depends on B's task, exactly as a `depends_on` entry in any custom plan |

`scripts/orch_from_graph.py` performs this conversion and hands the result
to the existing custom-plan path (`orch_plan --pattern custom`). The custom
path is not a second planner: it consumes the converted plan the way it
consumes any `--plan` file.

### Validation: typed refusals, never partial plans

`validate_graph` in `swarm/graph_intake.py` is the admission check, and it
runs **before** any conversion or planning. Validation is all-or-nothing:
a graph that fails is refused whole, with a typed reason, and **no partial
plan is ever emitted** — not the valid prefix, not the valid subset. A
refused graph produces no tasks, no waves, and nothing for the pool to
execute.

| Refusal code | Condition | Meaning |
| --- | --- | --- |
| `graph-cycle` | The dependency edges form a cycle | No topological dispatch order exists; the graph cannot be scheduled |
| `graph-dangling-ref` | An edge (or other reference) names a node id that is not in the graph | The dependency cannot be honoured or even identified |
| `graph-duplicate-id` | Two nodes carry the same id | References to that id are ambiguous; node→task identity breaks |
| `graph-self-loop` | A node depends on itself | The degenerate cycle; named separately so the author fixes the node, not the whole graph |

These codes are the contract: a caller (or a graph author) can tell *which*
invariant failed from the refusal alone, without parsing prose. Anything
that is not one of these refusals and is not a valid graph is an input
error, not a fifth silent outcome — the graph is admitted whole or refused
with a named code.

### Waves: topological levels are the dispatch order

`schedule_waves` in `swarm/graph_intake.py` groups the validated graph into
**topological levels**: a node sits in the first level after every node it
depends on, so every node in a level has all of its dependencies in earlier
levels. Those levels are the dispatch order the pool executes — nodes in
one level may dispatch together; a node is never dispatched before its
level.

The levels are **recorded on the plan as its `waves`**, so the plan carries
its own dispatch order: a reader of the plan (the pool, a reviewer, a later
resume) sees the same waves the scheduler computed, rather than recomputing
or guessing them. Because validation ran first, `schedule_waves` only ever
sees an acyclic graph — a cycle cannot reach it (see `graph-cycle` above).

## U39 — Stage projection: the FSM wins

### What the projection is

`pool.workflow_stage_projection` (carried in the `swarm.live.v1` live
document) records GSD-style phase/stage transitions on the pool as
**projections of Ultrathink FSM state**. It is a read model, written and
maintained by `swarm/stage_projection.py`:

- The **external Ultrathink FSM is the single state truth**. The projection
  is derived from it and can be rebuilt or corrected from it at any time.
- The projection never writes back to the FSM, never advances a stage on its
  own, and is never a second source of truth that a consumer may prefer
  over the FSM.

### The adapter: reading the phase-loop record

`swarm/stage_projection.py` reads the Ultrathink phase-loop record: a
`PhaseLoopState` JSON document as written by `claude-ultrathink`
`src/workflow/phase-loop.ts` (`FSM_SCHEMA_VERSION=2`), one file per
`runtimeId`. The adapter derives the lifecycle with a faithful port of
`deriveLifecycle(row, checkpoint?)` from that module — the same ordered
rules, applied in the same order. The eleven `PhaseLifecycle` values and
their derivation rules are:

| Lifecycle | Derivation rule |
| --- | --- |
| `ready` | `phaseOrder` is empty (no phase attempted yet) |
| `discussing` | the last `phaseOrder` entry is `Discuss` |
| `planning` | the last `phaseOrder` entry is `Plan` |
| `executing` | the last `phaseOrder` entry is `Execute` |
| `verifying` | the last `phaseOrder` entry is `Verify`, and the audits are not fail-without-pass |
| `awaiting-decision` | any `humanItems` entry has `state` `open` |
| `blocked` | the last `phaseOrder` entry is `Verify` with a failing audit and no pass, or is any other phase not matched above |
| `paused` | a stored `checkpoint` is present |
| `completed` | the loop is closed: the last `phaseOrder` entry is `Ship` |
| `cleaned-up` | `cleanedUpAt` is set |
| `failed` | never derived (see below) |

Order matters: `cleaned-up` first, then `completed`, then `paused`, then
`awaiting-decision`, then the phase-based rules (`ready` … `blocked`).

The `{'stage': str}` minimal form remains accepted alongside the record:
a mapping or JSON object carrying a `stage` string is projected directly,
for fixtures and callers that already hold a stage value.

> **Honest note.** Swarm never writes the phase-loop record — it only
> reads it. `failed` is never derived from a readable record either: it is
> the quarantined/corrupt path upstream (`PhaseLoopCorruptError` / restore),
> and the adapter cannot read it off the record it holds.


### Drift: disagreement corrects to the FSM, once per disagreement

When the projection and the FSM disagree — the projection says a stage the
FSM does not, or lags a stage the FSM has reached — the rule is
**FSM-wins** (source-wins, never projection-wins and never last-writer-wins):

1. The projection is corrected to the FSM's stage.
2. Exactly **one `stage.drift` event** is emitted for that disagreement,
   so the reconciler / drift surface sees that the projection was repaired
   and can audit it after the fact.

A drift event means “the projection was wrong and has been corrected to the
truth”, not “two truths conflicted”. Consumers read the stage from the
projection for convenience and from the FSM for authority; a consumer that
finds them still disagreeing is looking at a projection that has not yet
been reconciled, not at a choice it gets to make.

### What is not wired

- **Swarm never writes the phase-loop record.** The adapter only reads the
  `PhaseLoopState` JSON; the record is written by the Ultrathink side, and
  the projection never writes back, advances, or corrects it.
- **No push feed exists.** There is no subscription, poller, socket, or
  file watcher: the adapter reads the record when a projection runs, and
  nothing else carries FSM state into this repo.
- **The projection moves only when the adapter supplies a stage.** No
  record (or `{'stage': str}` mapping) supplied ⇒ the projection keeps its
  last supplied value, verbatim. Stillness is not staleness by itself; it
  is the absence of input.


## U40 — One intake, two syntaxes

### The claim

Brief form remains for ad-hoc work. Graph form serves uplifted graphs.
U40's claim is that this is **one intake with two syntaxes**, not two
intakes: for equivalent work, both forms produce the identical pool/task
shape, so downstream gates, leases, and handovers **cannot tell which
syntax created a run** — and do not need to.

### How it is asserted: mechanically, not by inspection

The equivalence is asserted in `tests/test_graph_equivalence.py` by a
mechanical comparison, never by eyeballing two plans. For an equivalent
brief-form input and graph-form input, the test extracts from each
resulting plan the per-task triple

```text
(capability, agent, depends_on)
```

and asserts the two collections of triples are **identical**. That triple
is the whole downstream-visible identity of a task: what it does (capability),
who does it (agent), and what it waits on (depends_on). If those match for
every task, everything downstream — gates keyed on capability and agent,
leases and handovers keyed on the task and its dependencies — sees the same
run, whichever syntax wrote it.

- An empty diff passes. A non-empty diff **fails the evidence**: it is a
  bug in one of the two intake paths (conversion, capability→agent routing,
  or dependency mapping), to be fixed in that path — never an acceptable
  variance to note and ship.
- The comparison deliberately covers the triple and not presentation
  details (ordering of prose, titles, or other text a syntax happens to
  carry): the claim is about the executed shape, and the test asserts
  exactly the claim.
- The same test file carries the **graph-seeded dry-run evidence**: a dry
  run seeded from the graph form, showing the graph path end to end —
  graph in, validated, converted, planned, dry-run — producing the same
  task shape without a live dispatch. It is the U38 path exercised as
  evidence, and the dry run dispatches nothing for real.

### Phase 10 Done evidence

Phase 10 is done when a real uplifted Graph of Thought runs as a workpool
with **no A01 re-decomposition**: the graph enters through U38, its tasks
are indistinguishable downstream per U40, and its stage projection tracks
the FSM per U39 — the adapter reading the phase-loop record (and, in
tests, exercising the FSM-wins drift drill through the `{'stage': str}`
minimal form).

## Not done

Named plainly, with return paths — these are open items, not footnotes:

- **Swarm never writes the phase-loop record.** The Ultrathink side owns
  the `PhaseLoopState` JSON (`FSM_SCHEMA_VERSION=2`, one file per
  `runtimeId`); this repo only reads it through the U39 adapter, and the
  projection never writes back.
- **No push feed is wired.** There is no subscription, poller, socket, or
  file watcher: the adapter reads the record when a projection runs.
- **`failed` is never derived.** It is the quarantined/corrupt path
  upstream (`PhaseLoopCorruptError` / restore), not a lifecycle the
  adapter can read off a record.
- Brief form is **not** deprecated by any of this: it stays the ad-hoc
  intake, and U40 exists precisely so that keeping both costs downstream
  nothing.
