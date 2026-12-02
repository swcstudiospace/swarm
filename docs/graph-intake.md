# Phase 10 — graph intake, stage projection, one intake in two syntaxes (U38–U40)

Phase 10 gives the swarm a second way in. Until now a run started from a
brief: prose that A01 decomposed into a task DAG. Phase 10 adds a
**graph form** beside the brief form — a machine-supplied graph (an
uplifted Graph of Thought) that enters the same intake as nodes, capabilities
and edges, with **no A01 prose re-decomposition** — plus a stage projection
that mirrors an external workflow FSM onto the pool, and a mechanical proof
that the two syntaxes are one intake, not two.

> **Honest state (read this first).** The Ultrathink FSM's landed format is
> **external and unknown**. Nothing in this repo invents it, guesses it, or
> parses a guessed version of it. U39 therefore ships a *provisional adapter*
> — the seam where the real format lands when its owner publishes it — and
> **no live Ultrathink FSM feed is wired**. The projection moves only when an
> adapter supplies stages; with no adapter supplying stages, it does not move
> at all, and that stillness is the correct state, not a gap to paper over.
> The open FSM question is named under U39 and in “Not done”.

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

### The provisional adapter (the open question)

The FSM's landed format is **external and unknown** (recorded as an open
question for the FSM's owner — the Ultrathink side, not this repo). U39
therefore does **not** define, guess, or parse that format. Instead,
`swarm/stage_projection.py` consumes stages through a provisional adapter
whose supplied shape is only:

```python
{"stage": str}
```

That adapter is a **seam, not a format**:

- It is the one place the real landed FSM format will be translated into,
  when its owner publishes it. When that happens, the adapter changes and
  the projection logic does not.
- Until it happens, any stage string a test or fixture supplies through the
  adapter is fixture data, not a claim about the FSM's actual states,
  names, or transition rules. No stage vocabulary is specified here,
  because none is known.
- Code that needs the real FSM contract today has exactly one correct
  answer: it is unknown, it belongs to the owner, and the adapter is where
  it lands.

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

- **No live Ultrathink FSM feed is wired.** There is no subscription,
  poller, socket, or file watcher carrying real FSM state into this repo,
  and none is implied by the adapter's existence.
- **The projection moves only when an adapter supplies stages.** No
  adapter supplying a stage ⇒ the projection keeps its last supplied
  value, verbatim. Stillness is not staleness by itself; it is the absence
  of input.
- The adapter shape (`{"stage": str}`) is provisional and may be replaced
  wholesale by the landed format; nothing downstream of the projection may
  depend on the adapter shape, only on the projection itself.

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
are indistinguishable downstream per U40, and — once a real adapter lands —
its stage projection tracks the FSM per U39. Until the adapter lands, the
third leg of that sentence is fixture-proven (drift drill through the
provisional adapter), not feed-proven, and the record must say so.

## Not done

Named plainly, with return paths — these are open items, not footnotes:

- **FSM landed format: unknown.** The Ultrathink FSM state format is
  external (owned on the Ultrathink side). It remains an **open question
  for the owner**. This repo records the dependency and builds on the
  provisional adapter; it does not invent, pin, or parse a guessed format.
- **No live Ultrathink FSM feed is wired.** No real FSM state reaches
  `swarm/stage_projection.py` today. The projection moves **only when an
  adapter supplies stages**; wiring a live feed is future work that lands
  in the U39 adapter seam, and nothing else changes when it does.
- **No stage vocabulary is defined.** Because the format is unknown, no
  stage names, ordering, or transition rules are specified anywhere in this
  repo; any stage string in a fixture is fixture data only.
- Brief form is **not** deprecated by any of this: it stays the ad-hoc
  intake, and U40 exists precisely so that keeping both costs downstream
  nothing.
