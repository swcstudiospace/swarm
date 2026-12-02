# Swarm tasks under substrate leases (ADR 0001, phase S2)

This document covers the lease half of S2 in
[ADR 0001](https://github.com/swcstudiospace/agent-substrate/blob/main/docs/adr/0001-agent-swarm-as-sdlc-mesh-on-substrate.md)
(Linear SPE-5053, requirements LEASE-05..09). Every swarm task is worked under a substrate lease on its Graph-of-Thought
node. The runner holds that lease for the agent it dispatches the task to. The result: two replicas never work one node,
and a dead replica's node frees itself. The lease decides **who may touch the work**. The Task Store stays A01's record
of **lifecycle state**, keeps the DAG, budgets, bids and arbitration records, and loses nothing (LEASE-09).

Code: `swarm/substrate_lease.py` (the bridge), `scripts/swarm_run.py` (`select_batch`, `execute_one`,
`run_agent_headless(on_session=)`, `run_gate_script(on_process=)`, `DispatchWatch`, `ChildGroup`, `lease_bridge`),
`swarm/results.py` (`reconcile(..., leases=)`), `scripts/orch_status.py` (`--transition`), `swarm/runlog.py`
(`redact_leases`). Transport, timeouts and back-off are the ones in [substrate-tee.md](substrate-tee.md). The server side
(session shape, holder-only `lease_id`, `not-holder`, no swarm operator) is agent-substrate's Phase 11 and
`docs/coordination.md` there. Tests: `tests/test_substrate_lease.py`.

## When it is on

The bridge is on when `SUBSTRATE_URL` is set (and `SUBSTRATE_DISABLED` is not `1`), and only for a real `swarm_run`.
`--dry-run` never touches the substrate. With the integration off nothing is sent or recorded, and the run is
byte-for-byte what it was. The in-session path (`orch_status --ingest`, Agent-tool delegation) does not lease in this
phase.

| Variable | Meaning |
|---|---|
| `SWARM_REPLICA` | This runner's replica name, default `r0`, 1-64 characters of `[A-Za-z0-9._-]`. Anything else stops the run at start with `E-INPUT`: the substrate would refuse every claim anyway (LEASE-01). |
| `SWARM_LEASE_TTL_S` | TTL to request, default 900 (the substrate's default), clamped to [30, 86400]. A value that is not a whole number stops the run with `E-INPUT`. |
| `XDG_CONFIG_HOME` | Where the agents' env files live (`${XDG_CONFIG_HOME:-~/.config}/agent-swarm/agents/<workspace key>/<slug>.env`); each lease call carries the token in the executing agent's file. See *Identity* and [substrate-workspace.md](substrate-workspace.md). |

## Identity

A claim is made **as the executing agent**. The call carries `surface: swarm-aNN-xxx` and that agent's token, and the
session is `<AGENT>@<replica>:<graph_id>`, the same `substrate_tee.session_id()` the event tee uses. Two replicas of
A05 are therefore two holders (`A05@r1:…`, `A05@r2:…`), and the session is derived from the replica, never chosen per
call. A runner restarted under the same replica is the same holder: its claim on its own still-live lease is `renewed`,
and the lease keeps its id.

All four lease calls, and the handoff packets of [substrate-handoffs.md](substrate-handoffs.md), go through one function,
`substrate_lease._call()`, which takes the executing agent's token from
`workspace.credential()`, the one lookup the agent's session, its handoffs and its teed rows share (Phase 14, INST-03;
[substrate-workspace.md](substrate-workspace.md)). That lookup reads the agent's env file for the workspace (the runner's
`--repo`). Only when that file does not exist does it fall back to `SUBSTRATE_TOKEN_<SURFACE>`, the same secret under the
server's name. `SUBSTRATE_TOKEN`, which is the runner's (A01's), never stands in. With neither, or with a file that is
not 0600, not this user's or not exactly one `SUBSTRATE_TOKEN=` line, the claim is refused before any request is sent.
The refusal, naming the file, is recorded and the task is not dispatched. A deployment that never delivered an agent's
token cannot quietly run that agent unleased. Its sibling `has_own_token()` asks the same lookup, so a handoff sender
without a token of its own sends nothing.

`force` is never sent. Taking a node off another holder is an operator action, and no swarm token is an operator.

## Lifecycle

| Swarm event | Substrate call | Notes |
|---|---|---|
| Run start (`run`, before the first reconcile) | `graph_claim` for every IN_REVIEW / APPROVED task of the run (`LeaseBridge.resume`) | Work an earlier runner process left in review (`--once`, `--max-rounds`, a restart) is held again, so the keeper beats it through the gates, DONE completes it and a rework releases it. The same replica's claim on its own live lease is `renewed` and keeps the id. |
| Task picked for a round (`select_batch`), before `CLAIMED` | `graph_claim {graph_id, node_id: task_id, session_id, ttl_seconds, surface}` | `lease_s` in `task.assign` is the granted TTL: the reply's top-level `ttl_seconds`, else the requested TTL. |
| Session running, gate script running, and the task waiting in review | `graph_heartbeat` every TTL/3 | One keeper thread per run beats every held lease, not only the leases of running sessions. |
| `DONE` (`reconcile`, after APPROVED) | `graph_complete`, fenced on the held `lease_id` | A process with no lease in memory claims first as the producer (`renewed` if its lease is live), then completes. |
| `CHANGES_REQUESTED` → rework (`reconcile`) | `graph_release`, then `graph_claim` | The trail reads `released` then `claim`, so the rework loop is visible. The rework dispatch reuses the new lease. |
| `FAILED`, `BLOCKED`, `ESCALATED` (`execute_one`'s `finally`, `reconcile`) | `graph_release`, fenced | `execute_one` settles only after the session's and the gate script's process groups are gone. An `ESCALATED` producer still holding the node (the rework cap is reached in review) hands the lease over inside its `coord_handoff` packet instead (`release_lease`), and the mirror reads `released` with action `handover`. |
| `CANCELLED` or any manual transition (`orch_status --transition`) | `graph_release` (or `graph_complete` for DONE) with the `lease_id` mirrored in `notes.lease` | Not while a runner still works the task (`notes.running` set): see *A task that moves on elsewhere*. A live runner's keeper also settles a task that left the holding states, on its next beat. |

The producer's lease is held **through review**: it is not released at IN_REVIEW. LEASE-07 has DONE go through
`graph_complete` fenced on `lease_id`, and has CHANGES_REQUESTED *release* and re-claim. Both assume a lease that is still
held when review ends. Holding it also keeps the node reading as the producer's while the producer is the only agent
that may touch the artifact next.

Gate reruns (`<base>.rN`) are created after `orch_plan` registered the node set. The first claim on one comes back
`unknown node`. The bridge then registers the node as `swarm-a01-orch` (`graph_register {graph_id, nodes: [{node_id}]}`,
which upserts the node and leaves edges alone) and claims once more.

## Outcomes of a claim

| Outcome | When | Dispatched | Recorded |
|---|---|---|---|
| `held` | `claimed: true` with a `lease_id` | yes, leased | `notes.lease` `held` |
| `denied` | another session holds a live lease | **no** | `notes.lease` `denied` with the holder and expiry; run-log `lease.denied` (`note`) |
| `refused` | the server said no to graph lookup, dynamic node registration or claim: HTTP 401/403, or an `isError` reply `{"error": …}` (wrong token for the surface, malformed session) | **no** | `notes.lease` `refused`; `lease.refused` (`warning`) |
| `busy` | the call deadline expires waiting for a local request slot (including an uncached Graph ID lookup) | **no** | task and lease mirror unchanged; runner reports `waiting on leases` |
| `unleased` | no answer (network, deadline, back-off), any other server error (no Postgres, a DB outage), or no Graph ID bound to the run | yes, fail-open | `notes.lease` `unleased` with the reason; `lease.unleased` (`warning`) |
| `off` | integration off | yes, as before | nothing |

A task whose claim is denied, refused or busy stays where it was (PLANNED/RETRY, or IN_PROGRESS for a rework) and takes no
parallel slot. Its attempt counter does not move. When a round has candidates but every one of them is waiting on a
lease, the run ends with `waiting on leases: […]` in its log instead of spinning through `--max-rounds`. The next round
or the next run asks again.

Graph lookup refusals are never cached as unbound or as an outage. Lease lookups bypass the tee's negative cache, so a
previous optional lookup cannot turn a current authorization refusal into an unleased dispatch.

`substrate_client.mcp_call_outcome` makes the "no" versus "no answer" distinction. `mcp_call` / `mcp_call_json`
still fold everything into `None`, unchanged for their callers.

## Heartbeats and refusals

The interval is TTL/3 of the clamped TTL, so two beats can be missed before the lease lapses, and beats are never more
often than every 10 s. After a beat that gets no answer, the next one comes after `min(TTL/3, 30 s)`, the client's
outage back-off, so one blip cannot run the TTL out.

Held leases are not capped by `--max-parallel`: review leases outlive the round that produced them. The keeper therefore
schedules every lease on its own due time and beats up to `HEARTBEAT_WORKERS` of them at once, on a small thread pool.
That is `substrate_client.MAX_IN_FLIGHT - 1` (3): one request slot stays free for the run's claims, settlements and tee.
If other calls fill it too, requests wait for capacity within their own deadline; local contention never starts the
client's outage back-off. With 1 s replies and a 30 s TTL, three workers renew 30 leases within TTL/3, where one at a time
renewed 10.

Claims, beats, settlements and reworks of one task run one at a time (a per-task lock in the bridge). A worker that
settles a task while the keeper's re-claim of it is on the wire waits for that claim, then releases the lease it brought
back. A re-claim that can no longer be installed is released at once, so no grant is left held by nobody.
Escalation transitions, handoff attempts and settlement share that same reentrant task lock, so the keeper cannot
observe ESCALATED and release the node while the packet is still being written. FAILED normally releases before the
later max-attempt escalation; that path does not invent or retain a lease just to send a packet.

The keeper watches the whole dispatch, not only the agent session: `execute_one` attaches a `DispatchWatch` before the
session spawns and detaches it once the result is written. While a dispatch is watched, a refused heartbeat applies this
table (`substrate_lease.SESSION_REFUSALS`):

| Refusal | Action | Task |
|---|---|---|
| `expired` | Re-claim as the same session. The lease lapsed but nobody took the node, so it comes back under a new id (`reclaimed` in the trail), and the session carries on. | unchanged |
| `expired`, and the re-claim is denied or refused | stop the dispatch | FAILED `E-TIMEOUT: lease expired and the re-claim was not granted` |
| `expired`, and the re-claim is locally busy or unanswered | keep the dispatch and retry after `min(TTL/3, 30 s)`; no server refusal has arrived | unchanged |
| `lost` (another session holds it) | stop the dispatch | FAILED `E-TIMEOUT: lease lost: …` |
| `unheld` (released or force-released under it) | stop the dispatch | FAILED `E-TIMEOUT: lease unheld: …` |
| `not-holder` (the runner's token is not the holder's surface) | stop the dispatch | FAILED `E-POLICY: lease not-holder: …` |
| `refused` (HTTP 401/403 or an MCP authentication/identity refusal) | stop the dispatch; never treat it as an outage | FAILED `E-POLICY: lease refused: the substrate no longer authorizes this caller` |
| any other `ok: false` reason | stop the dispatch | FAILED `E-TIMEOUT: lease refused (<reason>)` |
| no answer, or a server error | keep working; retry sooner | unchanged |

Stopping a dispatch stops whichever child works the task at that moment: the agent session, or afterwards the runner's
gate script, which runs in its own process group too and is registered for the runner's signal teardown. Each is
SIGTERMed as a group and SIGKILLed `STOP_GRACE_S` (10 s) later. The runner forgets a stopped group only once no process
is left in it: a tool with its own pipes can outlive SIGTERM after its parent has exited, so the leader's exit proves
nothing, and whatever is still there at the grace is SIGKILLed first. The session's partial output is kept in
`results/`, and its result is **never applied**: `LeaseStopped` carries the table's reason to FAILED. A stop recorded
between the session's exit and the result write rejects the result as well, and a gate script stopped half-way leaves
its gate task FAILED, so the verdict rows it may have written never approve a target (T-05-11). The keeper's stop waits
while a result is being written; that result was written under a held lease. FAILED rather than RETRY, because FAILED
runs the existing ladder: RETRY behind a fresh claim, bounded by `max_attempts`, then ESCALATED. A lease that keeps
slipping therefore escalates rather than looping. A lease lost before the session spawned stops the dispatch before
it starts.

Runner shutdown marks every signaled child group stopped, including children spawned during teardown, so a gate script
cannot approve a result after shutdown even if it exits cleanly. Gate scripts terminated by a signal (negative return
code or a shell's `128 + signal` exit code) are rejected too: committed verdict rows cannot approve a target while a
release plan is missing or incomplete. Exit 1 remains the normal, accepted findings exit code.

Between rounds no session is running, so nothing is at risk. `expired` and `unheld` re-claim if the task still needs the
node, and every other refusal drops the lease with a `lease.lost` warning. The task's state is left to A01. If the
gates then pass, DONE stands and the completion's claim is denied, which is recorded as `lease.unsettled`.

## A task that moves on elsewhere

`orch_status --transition` (CANCELLED, or any manual move out of the holding states) runs in another process. When the
task has no running dispatch it releases (or, for DONE, completes) the mirrored lease at once. While a runner still works
the task (`notes.running` is set) it leaves the lease alone (`settle_mirrored` returns `deferred`): releasing then would
free the node while the agent is still editing, and another replica could claim it. On its next beat the runner's
keeper sees the new state, stops the dispatch (reason `the task moved on to <STATE> outside this runner`) and keeps
beating the lease. The dispatch records no transition of its own, since the other process's transition stands, and
`execute_one` releases the lease once the session's process group is gone. A runner that died with `notes.running` set
leaves the lease to lapse within one TTL.

## A dead replica

A killed runner stops beating, and that is its whole contribution. Its lease lapses one TTL after the last beat, and the
next claimant's `graph_claim` is granted (`stolen`, a `warning` in the trail), with no reaper on the path. Until then
every other claim is denied, so two replicas never hold the node at once. A runner that only stalled finds the node
gone at its next beat (`lost`) and stops its session.

## The mirror in the Task Store

`notes.lease` holds the latest lease state only: `state` (`held | denied | refused | unleased | released | completed |
lost | unsettled`), plus `lease_id`, `agent`, `surface`, `session_id`, `graph_id`, `ttl_s`, `action`, `reason`, `holder`
and `at` as they apply. It is advisory, the "advisory mirror of `lease_id`" the ADR names, and never a second authority.
It is what lets `orch_status --transition` release a lease it does not hold in memory. No `lease_id` goes into any
run-log event: `runlog.emit` drops every `lease_id` key from the payload it records and tees (`redact_leases`), including
the copy inside a task row's raw `notes` JSON. A script's exit record, such as `orch_status --transition`'s, which
carries the whole task, is covered by that; the CLI output and the Task Store still show the mirror.

## Run-log types

| Swarm type | Kind | Meaning |
|---|---|---|
| `lease.denied` | `note` | Another session holds the node; the task waits. |
| `lease.unleased` | `warning` | Dispatched without a lease (fail-open). |
| `lease.refused` | `warning` | The server refused this agent's claim; not dispatched. |
| `lease.lost` | `warning` | A refused heartbeat stopped a session (`session_stopped: true`) or dropped a held lease. |
| `lease.unsettled` | `warning` | A release or completion did not land, or DONE could not be completed because another session holds the node. |

The runner (A01) emits them, so the tee attributes them to `swarm-a01-orch`. Grants, re-claims, steals, releases and
completions are not re-emitted: the substrate writes its own `claim`, `warning` and `note` events for them.

## Limits

- The runner holds every agent's lease from one process, reading every agent's env file. That is attributable but not
  unforgeable among agents sharing an account: 0600 separates OS accounts, not processes of one account. Each agent
  session holds only its own token, and the runner holds that agent's lease with the same one.
- A run that stops early (`--once`, `--max-rounds`, a signal) leaves leases on work that is still IN_REVIEW. They lapse
  within one TTL unless the same replica runs again first: its next run re-claims them as the same holder (`renewed`)
  before it reconciles (`LeaseBridge.resume`).
- The in-session path (`orch_status --ingest`) does not lease in this phase. `coord_handoff` packets at
  accountable-agent boundaries are in [substrate-handoffs.md](substrate-handoffs.md).

## Graph lease contract (N4 D2, six clauses)

Extension section owned by the graph program (N2 U10; N5 U5 single-doc home,
A15 to confirm; editorial only, zero behavior). The Rust form lives in
`crates/gsd-sched-core/src/lease_contract.rs` (pure arithmetic, std-only).
Playbook: poteto-mode **investigation**
(`skills/poteto-mode/playbooks/investigation.md`).

| Clause | Rule | Evidence |
|---|---|---|
| Acquire | `graph_claim {graph_id, node_id, session_id, ttl_seconds}`; TTL requested = `SWARM_LEASE_TTL_S`, default **900**, clamped **[30, 86400]**; non-integer ⇒ `E-INPUT` before any request | `substrate_lease.py:74-85`; §Lifecycle |
| Renew | Keeper beats every held lease at **TTL/3** (`heartbeat_due`); two beats may be missed before lapse. Floor: beats never more often than every **10 s** | `substrate_lease.py:88-90`; §"Heartbeats and refusals" |
| Keeper budget | `KeeperPolicy { retry: min(TTL/3, 30 s), workers: 3 }` — 3 slots renew ~30 leases per TTL/3 at 1 s/reply; wider waves are capacity input for the n6 soak (U12), not a design blocker (N5 U4) | §"Heartbeats and refusals"; N6 §5 audit cadence |
| Fail-closed acquire | No answer / server error / unbound Graph ID ⇒ NOT dispatched (`waiting on leases`), recorded, retried next round | N6 §2 reversal of `unleased` fail-open |
| Release fencing | `graph_release` fenced on the held `lease_id`; `graph_complete` on DONE; CHANGES_REQUESTED releases then re-claims (trail `released` then `claim`) | §Lifecycle table |
| Takeover + cooperative cancel | Takeover only via fresh `graph_claim` once free; `force` never sent (operator-only). Stop = SIGTERM the agent session / gate-script process group, SIGKILL after `STOP_GRACE_S` (**10 s**); partial output kept in `results/`; result **never applied** after a stop; FAILED (not RETRY) so the ladder → ESCALATED path bounds slips | §Identity; §§"Heartbeats and refusals", "Stopping a dispatch" |

Heartbeat disambiguation: the **manifest 10 s default is not the lease
heartbeat.** `SWARM_HEARTBEAT_S` default **10.0** (`telemetry.py:55,152`)
drives the run/telemetry heartbeat (`swarm.run.heartbeat`); the lease keeper
uses TTL/3 (default 900/3 = 300 s). Same word, unrelated clocks.

Fail-closed ships behind a reversal flag defaulting to current fail-open
behavior, with a `lease.would-refuse` warn event emitted for every acquire
that *would* have been refused under fail-closed while still dispatching
fail-open (N6 warn-first). Enforcement (flag-on) requires all three N6 §2
gates, in order: **A01 acknowledgement** of the behavior change (`unleased`
dispatch true → false on the graph path) and its availability cost (a
lease-service outage now pauses graph dispatch instead of running unleased);
**this migration note** (what changed, graph-path acquires only —
`OFF`/non-graph paths keep current semantics — how `waiting on leases`
surfaces, the keeper retry rule holders rely on); and **one full Nightly+30d
reaper cycle (q2) of warn data** showing zero unexpected `would-refuse`
volume (or A01 explicitly shortening the window on the data). Rollback is
one line: flip the flag back; the warn event stays on so the next attempt
re-measures instead of re-arguing.

## Lease contract for external consumers (swarm-lease-contract.v1)

This section publishes the lease semantics above as a frozen external
contract, **swarm-lease-contract.v1**. It extends — and never forks — the
behaviour documented in the sections above and implemented in
`swarm/substrate_lease.py` and `crates/gsd-sched-core/src/lease_contract.rs`.
It is the contract an external consumer may code against without reading the
runner's internals; publishing it unblocks **claude-ultrathink Phase 3**,
which consumes these semantics from outside the swarm runner.

### Versioning

- The version string is exactly `swarm-lease-contract.v1`. A consumer pins
  that string; it does not pin a runner release.
- Within v1, changes are **additive only**: new fields in replies, new
  trail or run-log events, and new refusal reasons may appear, and v1
  consumers must ignore ones they do not recognise. Additive fields never
  break v1.
- Any change to the meaning, required fields, timing or fencing of an
  existing operation is breaking and therefore ships under a **new version
  string** (for example `swarm-lease-contract.v2`), never as a silent edit
  to v1. The semantics below do not change under the v1 string.
- The `swarm.tool` contract is unchanged by this publication, because no
  tool surface changes: no tool is added, removed, renamed or given new or
  changed parameters. This section only names and freezes semantics that
  the existing substrate calls (`graph_claim`, `graph_heartbeat`,
  `graph_release`, `graph_complete`) already implement, so existing tool
  callers and the substrate wire calls they make are unaffected.

### Semantics a consumer may rely on

**Acquire.** A consumer acquires a node with
`graph_claim {graph_id, node_id, session_id, ttl_seconds}` (§Lifecycle,
§"Graph lease contract"). The requested TTL is `SWARM_LEASE_TTL_S`, default
**900** seconds, clamped to **[30, 86400]**. A value that is not a whole
number is rejected with `E-INPUT` before any request is sent. Only a
`claimed: true` reply carrying a `lease_id` authorises work on the node; a
denial means another session holds a live lease and the work is not
dispatched (§"Outcomes of a claim").

**Renew.** While a lease is held, the keeper beats it every **TTL/3**
(§"Heartbeats and refusals"), so two beats can be missed before the lease
lapses. This lease heartbeat is **not** the 10 s telemetry heartbeat: the
manifest's `SWARM_HEARTBEAT_S` default of 10.0 drives the run/telemetry
heartbeat (`swarm.run.heartbeat`), while the lease keeper uses TTL/3
(default 900/3 = 300 s). Same word, unrelated clocks (see the heartbeat
disambiguation in §"Graph lease contract").

**Expire.** A lease whose beats stop lapses one TTL after the last beat,
and the node frees itself with no reaper on the path (§"A dead replica").
Until the lapse, every other claim on the node is denied, so two holders
never hold the node at once. A holder that finds its own lease expired may
re-claim as the same session; the node comes back under a new `lease_id`
(`reclaimed` in the trail) only if nobody else took it in the meantime.

**Release.** `graph_release` is **fenced on the held `lease_id`**: only the
holder, presenting the `lease_id` it was granted, can release the node
(§Lifecycle). A process with no lease in memory claims first as the
producer and only then settles — it never settles on an empty fence.

**Complete.** Completion on DONE is `graph_complete`, likewise **fenced on
the held `lease_id`** (§Lifecycle). The producer's lease is held through
review precisely so this fencing holds when review ends; CHANGES_REQUESTED
instead releases and then re-claims, so the trail reads `released` then
`claim`.

**Takeover.** A node changes hands **only via a fresh `graph_claim` once
the node is free** — after release, completion or expiry (§"A dead
replica"; the next claimant's grant is recorded as `stolen`). `force` is
never sent: taking a node off another holder is an operator action, and no
swarm token is an operator (§Identity). A consumer must never try to seize
a live lease; it waits, and claims again once the node is free.

**Cooperative cancel.** Stopping a dispatch SIGTERMs the agent session's
(or gate script's) **process group** and SIGKILLs whatever remains after
`STOP_GRACE_S` (**10 s**) (§"Heartbeats and refusals"). The stop is
cooperative but bounded: partial output is kept in `results/`, the result
of a stopped dispatch is **never applied**, and the task ends FAILED rather
than RETRY, so the existing ladder to ESCALATED bounds repeated stops.

**Evidence left behind.** Every transition is observable without trusting
the holder's word. The substrate trail records the lease events —
`claim`, `renewed` (a same-holder re-claim of a live lease), `reclaimed`
(a re-claim after expiry), `stolen` (the first grant after a lapse),
`released` and `complete` — and the Task Store mirror `notes.lease` holds
the latest lease state (`held`, `denied`, `refused`, `unleased`,
`released`, `completed`, `lost`, `unsettled`, with holder and expiry as
they apply) (§"The mirror in the Task Store"). The runner additionally
emits the run-log types `lease.denied`, `lease.unleased`, `lease.refused`,
`lease.lost` and `lease.unsettled` (§"Run-log types"). No `lease_id` ever
appears in a run-log event (`redact_leases`); the mirror and the substrate
trail are where a lease id may be read.

### Failure semantics: an unreachable lease service

Two statements are both true, and a consumer must hold them apart:

- **Under swarm-lease-contract.v1, new acquires fail closed.** When the
  lease service gives no answer, a server error, or no Graph ID bound to
  the run, a *new* acquire does not dispatch the work unleased: the task
  stays where it was, is recorded as waiting, and is retried on the next
  round (`waiting on leases`, §"Outcomes of a claim" and §"Graph lease
  contract").
- **The current runner still ships warn-first.** That fail-closed
  behaviour sits behind the `FailClosedReversal` flag, which defaults to
  the current fail-open behaviour: today an unreachable lease service
  still dispatches, recorded as `unleased` with a warning, and every
  acquire that *would* have been refused under fail-closed emits a warn
  event while dispatching anyway (§"Graph lease contract"). Enforcement
  follows the gates named there; until the flag flips, a consumer that
  needs the v1 guarantee must treat an `unleased` record as exactly what
  it says — work ran without a lease — not as a v1 acquire.

Either way, an outage does not disturb existing holders: a holder keeps its
lease until expiry, the keeper retries a beat that gets no answer after
`min(TTL/3, 30 s)` rather than on the normal beat, and no other consumer
can take the node while that lease is live. When the service returns there
is no thundering reclaim: held leases simply resume beating on their own
due times, waiting acquires are retried round by round, and a node is
handed over only by the ordinary fresh-claim path above.

### Conformance

The conformance suite for this contract is
`tests/test_lease_conformance.py`. An external implementation runs it by
implementing the suite's factory — the one seam the suite requires, which
constructs the implementation under test (its lease client and keeper, or
an adapter onto them) against an ephemeral lease service — and then
running the suite's named cases, one per guarantee above: acquire and the
TTL default and clamp, `E-INPUT` on a non-integer TTL, renew at TTL/3 with
two missed beats before lapse, expiry freeing the node, release and
complete fenced on `lease_id`, takeover only by fresh claim with `force`
never sent, cooperative cancel (SIGTERM the group, SIGKILL after 10 s, and
the result never applied), the evidence trail each transition leaves, and
fail-closed behaviour for new acquires while existing holders keep their
leases. An implementation conforms to swarm-lease-contract.v1 when every
named case passes unmodified; a case an implementation cannot run is a
failed case, not a skipped guarantee.
