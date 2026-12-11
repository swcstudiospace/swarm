# Program N2 — Decompose Phases 1–10 into executable units (SPE-42216)

Refs: SPE-42216 · Upstream: SPE-42215 (`docs/design/program-n1-SPE42215.md`)
Ref: https://linear.app/swcstudio/issue/SPE-42215/n1-verify-repo-truth-vs-claims
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 2, node n2 (A03 ARCH)
Contract: one new doc only, no code edits, no tracker writes; gates/formatters/tests skipped
by assignment. Program execution: **a new milestone after v2.4** (N1 §1 R1). This node
decomposes; it does not execute. Brief source: `/tmp/swarm-prompt.txt` §§3–5 (Phases 1–10).

## 0. Story and acceptance criteria

- **US-42216-1** — As A01/the milestone planner I want Phases 1–10 broken into ordered,
  executable units with true dependencies, so work can be dispatched wave-by-wave after
  v2.4 without re-deriving the DAG from prose.
- **AC-42216-1** — Given the brief Phases 1–10, the doc lists ordered units (§3), each with
  its brief reference, hard predecessor unit ids, and the artifact it produces.
- **AC-42216-2** — Given cross-phase coupling (pool/task/lease/handover/verdict/correlation),
  the shared schemas are frozen first (§2) before any unit that writes them, and the frozen
  list names fields, authority, and freeze rule per schema.
- **AC-42216-3** — Given a dependency edge in §4, it is a true dependency (the successor
  cannot be accepted without the predecessor's artifact); pure sequencing choices and
  parallelizable units are labelled as such, not disguised as edges.
- **AC-42216-4** — Given a fact not evidenced by N1's target reads or the brief, it is
  marked **unknown** (§6) and asserted nowhere else; the return path (§7) names the new
  milestone after v2.4 and records that no implementation or tracker write occurred.

## 1. Settled rulings (inherited, do not relitigate)

| # | Ruling | Source |
|---|---|---|
| R1 | Execution is a new milestone **after v2.4**; this graph is design docs only. | N1 §1 R1 (user authority; v2.4 artifact itself **unknown**, N1 §4 item 3) |
| R2 | **Rust-first read-only**: read-only routes prefer the Rust engine when registered and available; writes keep never-run-twice semantics. | N1 §1 R2, §2 C6 (`swarm/engine_select.py` fallback codes; writes do not retry) |
| R3 | **Hard-route default: 50 lines / 3 files** — work above it hard-routes to the full milestone path. This supersedes the brief's "discuss-locked size threshold" (brief §Phase 1, item 1.2) for this program. | N1 §1 R3 |
| R4 | **Correlation draft**: milestone work is planned under a drafted correlation before any dispatch. The correlation/node format itself is a stub until Phase 6 (§2 S6). | N1 §1 R4 |
| R5 | No second verdict rule, no competing state format: `shared_verdict`'s rule, the handover format, and Ultrathink's FSM (Phase 10) remain the single authorities in their domains. | Brief §§1, 3 Phase 8/10, 4 |

## 2. Frozen schemas first (Unit U00 output — freeze before all other units)

Freeze rule for every row: fields below are the minimum frozen shape; adding a field is a
versioned, additive change recorded in the milestone; removing/renaming/re-typing a field,
or changing an authority, is breaking and stops for human approval. Serialised schema
versions beyond those N1 verified (`swarm.manifest.v1`, `swarm.live.v1`, `swarm.tool.v1`)
are **unknown** and must be assigned at U00, not assumed here.

| ID | Schema | Frozen minimum fields | Authority / existing source | Frozen consumers |
|---|---|---|---|---|
| S1 | Workpool (pool) | `pool_id`, `correlation_id` (S6 stub, nullable), `lanes[]` each `{agent, task_id}`, `capacity`, `claim_set[]`, `state`, `workflow_stage_projection` (Phase 10, nullable until U39) | New persisted object (brief Phase 2.1); written to `live.json` + event stream. "Workpool" is prose-only today (N1 §2 C11) — S1 creates the contract, it does not describe existing code. | U05, U06, U32, U38 |
| S2 | Task / work unit | `task_id`, `correlation_id` + `node_id` (S6 stub, nullable), `capability`, `state`, `attempt_history[]`, `lease_ref` (S3, nullable), `pool_id` (S1) | Task Store / `gsd-taskwriter`–`gsd-state` per brief Phase 6.1 (exact crate split **unknown**) | All phases |
| S3 | Lease | `lease_id`/unit ref, `holder`, `acquired_at`, `heartbeat_at`, `expires_at`, `state` (acquire/renew/expire/release/takeover/cancel per brief Phase 7.1), `correlation_id` (S6 stub) | `docs/substrate-leases.md` — extend, do not fork (brief Phase 7.1); implementation conformance **unknown** (N1 §4 item 10) | U15, U29–U31, U36 |
| S4 | Handover bundle | Existing bundle fields (goal/completed/remaining/decisions/artifacts/digest) + `correlation_id` + `node_id` (S6), evidence digests for Phase 8 | Existing handover format; versioned migration only (brief §4) | U26, U32–U34 |
| S5 | Verdict / finding | `findings[]` each `{severity, …}`, derived `verdict` — one derivation rule only | `shared_verdict` = gate scripts' rule (brief §1); never duplicated (R5) | U32, U33, U36, U37 |
| S6 | Correlation / node stub | `correlation_id`: opaque string, nullable; `node_id`: opaque string, nullable; `id_less: bool` flag on status surfaces | Drafted correlation (R4); real format is defined by the claude-ultrathink program Phase 4 and consumed, not invented, at U25 (brief Phase 6 preamble). Landing status **unknown**. | Every schema above; replaced in place by U26–U28 (additive: stub fields are already the real field names) |

U00 also freezes the event envelope extension used by U01/U09 (event kind + reason enum,
carried on the existing `events.jsonl` path, N1 §2 C10) — the reason enum for Phase 1 is
frozen as: `question-shape, slash-command, negative-marker, trivial, no-SDLC-match,
uplift-XML` (brief Phase 1.1), plus `hard-route-failure` (Phase 1.2) and
`engine-missing` / `engine-fallback` (Phase 2.4). Any further reason is an additive change.

## 3. Ordered executable units

Order is a topological order of §4. "Hard deps" are true dependencies (AC-42216-3);
a unit marked *parallelizable after X* is sequenced here for readability and may be
moved earlier once X lands, without changing §4. Size routing (R3): at execution, any
unit estimated above 50 lines / 3 files hard-routes to the full milestone path; per-unit
size estimates are **unknown** until the milestone's plan step and are not guessed here.

### Freeze

| Unit | Brief | Unit (outcome) | Hard deps | Produces |
|---|---|---|---|---|
| U00 | §2 | **Schema freeze**: ratify S1–S6 + event reason enum; assign serialised versions where unknown; record freeze in milestone. | — (first; needs only R1–R5 + N1 §2) | Frozen schema list (§2 as ratified) |

### Phase 1 — Deterministic connection (telemetry → hard route → preflight)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U01 | 1.1 | Engagement telemetry: every classifier decision events `engaged`/`skipped`+reason (S-frozen enum) into `events.jsonl`; TS/Python classifier parity kept; fixture corpus gains one case per skip reason; weekly engagement rate computable from events alone. | U00 | Engagement event stream; rate query result |
| U02 | 1.2 (+1.4 constraint) | Hard route: above the R3 threshold the extension itself constructs/dispatches the A01 `task` call; soft route retained below it; `SWARM_DISABLED=1` registers nothing; hard-route failure fails open to a normal session and is evented. The `/gsd-autonomous` handoff semantics (brief 1.4) are unchanged — this unit changes who initiates, not who owns the loop. | U00, U01 (failure/engagement events ride U01's path) | Deterministic dispatch mechanism (not live-enabled until U03) |
| U03 | 1.3 | A01 preflight: before dispatch, verify the A01 session will hold the `task` tool; if not, surface `BLOCKED needs:depth` immediately. Live enablement of U02 is gated on this unit passing. | U02 | Preflight check; U02 live-enable decision |

### Phase 2 — Workpool, stall/digest, Rust front door, promotion, replan fix

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U05 | 2.1 | Workpool object: implement S1 persisted to `live.json` + event stream, queryable via `swarm_status`, status bar renders lanes; existing runs migrate as single-pool records. | U00 (S1, S2, S6) | Pool records; lane surface |
| U06 | 2.2 | Stall detection: `waiting>0 ∧ running==0` sustained beyond a configurable threshold (brief suggests 10 min; final value discuss-locked, **unknown**) → stalled verdict as event + bar alarm + operator escalation surface. 2026-12-01 `live.json` shape is the fixture (N1 §2 C10). | U05 | Stall verdict events |
| U07 | 2.3 | `events.jsonl` rotation (size + daily, compressed, keep-everything retention) with no event loss, plus per-run/per-day digest (started/completed/escalated/stalled, effective vs offered parallelism; engine field reports the S6-style stub/`unknown` until U09). Emitted as an event for Substrate's brief surface. | U01 (event path), U05, U06 (stalled counts) | Rotation policy live; digest v1 |
| U08 | 2.4a | Rust front door artifact: build `gsd_engine` in CI as a versioned artifact at a stable path, SHA-256 pinned via `GSD_ENGINE_BIN_SHA256`, pin extended to all routes (today: key-holding children only, N1 §3 NFR-42215-S1). Rust-first read-only applies (R2). | U00 | Pinned binary artifact; route registry (**unknown**: which routes exist today, per-route — N1 §2 C6) |
| U09 | 2.4b | Engine telemetry (non-negotiable half): every routed call logs `python`/`rust`/`rust-fallback`+reason; missing binary on a default route is a loud `E-DEP` event, never silent fallback; digest (U07) engine field becomes real data. | U08, U07 | Per-route engine-usage statistic |
| U10 | 2.5 | Crate reachability audit: CI-generated map crate → door (`_native` export in `swarm/_native.pyi`, engine route, or reachable dependency) diffed against a checked-in expectation; a crate behind no door is wired in deliberately or moved to the workspace exclude list with rationale (`gsd-ipc`/`gsd-cli` precedent, N1 §2 C8). | U08 (engine door must exist to map to); *parallelizable after U00 for the `_native`-only partial map* | Reachability map + expectation file |
| U11 | 2.4c | Per-route promotion: shadow mode (both engines answer, outputs diffed, divergences evented) → Rust default for that route after zero divergence over a discuss-locked window (**unknown** length) → Python kept as oracle + explicit `GSD_ENGINE=python` escape. Read-only routes first (R2). | U09, U10 | Promoted route list (may legitimately be empty — then the Phase 2 SUMMARY states why, per brief) |
| U12 | 2.6 | `orch_plan` replan fix: re-plan of an existing correlation is idempotent (returns the verified existing plan) or a typed refusal — never an `IntegrityError` traceback (incident: N1 §2 C12, corrected there to historical). Regression case from the real log. | U00 (S2), U05 (plan/pool identity); *parallelizable after U00* — sequenced last in Phase 2 per assignment, not by dependency | Idempotent replan behaviour |

### Phase 3 — Host admission (probe → admission → recovery)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U13 | 3.1 | Host-health probe owned by scheduler/governor layer (read `gsd-governor`/`gsd-sched-core` responsibilities first; placement decision is part of this unit — not an agent/skill bolt-on): root-disk free bytes+%, swap used bytes, 1-min load vs cores, cargo-freeze-guard state file if cheaply available. If the probe output needs a stored record, it is an additive S-schema extension via U00 change rule; that need is **unknown** until this unit reads the crates. | U00 | Probe + measured host facts |
| U14 | 3.2 | Admission rule before a unit is offered: disk < 10 GiB → admit nothing that builds; disk < warn threshold (default 20 GiB, guard-aligned, configurable) → non-build only + halved pool concurrency; swap active ∧ load > cores → queue. Thresholds are config, every refusal logs the measured numbers. Ceiling interaction: any later build ceiling (U23) must trip before the 10 GiB guard floor. | U13, U05 (pool concurrency is pool state) | Admission decisions with numbers |
| U15 | 3.3 | Queue-not-fail recovery: refused units stay queued, lease state untouched, no attempt-history failure recorded; on health recovery admission resumes automatically without re-offering already-leased units. | U14, U00 (S3 — refusal must provably not consume a lease) | Queue semantics; resume behaviour |
| U16 | 3.4 | Admission observability: probe + queue depth by reason (disk/swap/load) exposed through the existing metrics/status surface beside pool state. | U13, U15 | Host-health status surface |

### Phase 4 — Worktree lifecycle (registry → dry-run → HITL-gated reaper)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U17 | 4.1 | Worktree registry: durable entry per Swarm-created worktree `{path, owning_repo, work_unit_id, graph_node_id, correlation_id (S6 stub), branch, created_at, last_heartbeat, state: active/idle/done}` living in `gsd-state`, not a new database. | U00 (S2, S6), U05 | Registry records |
| U18 | 4.2 | Eligibility rule encoded: eligible iff **all** of clean (untracked scratch named in report, then disposable), branch merged **or** HEAD pushed to origin, no live process cwd inside, idle > 7 days; otherwise HOLD with reason. Removal is `git worktree remove` from the owning repo; branch refs always survive. | U17 | Eligibility evaluator |
| U19 | 4.3 (first half) | Dry-run reaper (ships first, deletes nothing): report eligible/hold with sizes and reasons over this repo's real worktrees. | U18 | Owner-reviewable dry-run report |
| U20 | 4.3 (gate) | **HITL gate (human, L3)**: owner reviews one full dry-run report and approves or refuses deletion enablement. Refusal is a valid terminal outcome for Phase 4 — the reaper then stays report-only and U21 does not run. | U19 | Approval/refusal record |
| U21 | 4.4 + 4.3 (second half) | Scheduled (daily) reaper armed post-approval: removes exactly the eligible set, `git worktree prune` consistency, report lands in status surface + Substrate event (reclaimed bytes per repo per week). | U20 (approved), U19, U16 (status surface) | Armed reaper; reclaim events |

### Phase 5 — Build artifact policy (measure → ceiling)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U22 | 5.1 | Measure the candidates on this repo's real workspace: (a) shared `CARGO_TARGET_DIR`, (b) sccache + per-worktree targets, (c) per-worktree targets + hard quota/LRU eviction. Measure cold build, warm build, cross-worktree cache hit rate, disk ceiling per candidate. A performance claim without before/after numbers is labelled a guess (brief §2). Winner is **unknown** until this unit runs. | U13 (host numbers), U17 (worktree inventory) | Measurement table; winner decision |
| U23 | 5.2 | Implement the winner: configurable total disk ceiling for build output; eviction never touches source or a worktree with a running build; evictions reported like the reaper (what/bytes/why); ceiling trips before the cargo-freeze-guard's 10 GiB floor (guard is a safety net, not the quota system). | U22, U14 (admission interplay) | Enforced ceiling |
| U24 | 5.3 | Accounting correction: worktree size reports (U17 registry) must not double-count shared build output, or the reaper chases phantom gigabytes. | U23 (depends on which sharing model won), U17 | Corrected size accounting |

### Phase 6 — Correlation backfill (stub → real, consumer side)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U25 | 6 (preamble) | External contract intake: obtain the correlation/node id format from the claude-ultrathink program Phase 4; if it has not landed, build against its documented draft and record the dependency on this unit. Format and landing status **unknown**. | U00 (S6 stub is the placeholder this replaces) + external program | Pinned id format (or draft + recorded dependency) |
| U26 | 6.1 | Storage backfill: every inbound unit carries `correlation_id`+`node_id`; stored on task record (S2), lease (S3), handover bundle (S4), attempt history, DoD evidence. Legacy id-less units are accepted but flagged id-less (brief Phase 6 Tests). Note: the lease carrier field already exists via S6; the lease *service* surface that exposes it is U30 — no dependency inversion. | U25, U05, U17 (registry already carries the stub) | Id present at every storage hop |
| U27 | 6.2 | Telemetry propagation: id as attribute on every span/log for the unit; on metrics only where cardinality is bounded, with that choice stated in review notes. | U26 | Traceable spans/logs |
| U28 | 6.3 | Human surfaces: `shared_log_emit` and `shared_status_report` include the id; a handover read names its Graph node without a lookup; digest (U07) can group by correlation. | U26, U07 | Id in log/status/digest surfaces |

### Phase 7 — Lease contract (doc → surface → conformance)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U29 | 7.1 | Lease contract document: extend `docs/substrate-leases.md` (do not fork) into the versioned contract — acquire, renew (heartbeat vs the manifest 10 s default), expire, release, takeover-after-expiry, cooperative cancel, evidence a lease leaves behind; failure semantics: unreachable lease service = fail-closed for new acquires, existing holders keep lease until expiry. Includes the fail-closed reversal already sketched in that doc (N1 §2 C13). | U00 (S3), U26 (lease evidence carries the real id) | Versioned lease contract doc |
| U30 | 7.2 | Minimal consumer surface/client for another process (Ultrathink) behind existing tool contract versioning: `swarm.tool.v1` → `v2` only if the surface actually changes, justified either way in this unit (**unknown** until U29 fixes the surface). | U29 | Consumer surface; version decision |
| U31 | 7.3 | Conformance suite (the deliverable Ultrathink Phase 3 runs): runnable suite any implementation must pass; passes against Swarm's own implementation; expiry/takeover races under the existing semaphore harness; killed holder's lease expires and is taken over exactly once. Suite passing unblocks the claude-ultrathink Phase 3 card **by name** (brief Phase 7 Done). | U29, U30 | Conformance suite + pass evidence |

### Phase 8 — PSTACK gates inside the pool

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U32 | 8.1 | Done-gate at intake: a unit cannot transition to done unless its handover bundle (S4) contains (a) prove-it-works evidence as artifact/digest ref (`shared_artifact_digest`), not prose; (b) test evidence for the changed behaviour (command, exit code, counts), judged by test-behaviour-not-implementation; (c) a recorded deslop pass for code changes. Uses S5's single verdict rule (R5). | U00 (S4, S5), U05 (pool state transition), U26 (bundle carries id) | Intake gate |
| U33 | 8.2 | Rework loop: missing/failing evidence routes via `swarm-rework-intake` as structured findings feeding S5; attempt history records each loop; repeated identical failures escalate via `shared_escalate`/`swarm-escalation-takeover` at a discuss-locked threshold (brief suggests 3, **unknown** final). | U32 | Rework/escalation path |
| U34 | 8.3 | Separation guard: `swarm-self-verify` (worker's own, pre-emit) and the U32 intake gate (independent) remain distinct checks — do not merge. *Parallelizable with U33* once U32 exists. | U32 | Guarded separation (documented + enforced at intake) |

### Phase 9 — Floors, chaos, soak

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U35 | 9.1 | Coverage aggregation + floors: one report across Rust workspace and Python/TS surfaces, one floors file following agent-realm's coverage-floors pattern — measure baseline first, floors at baseline, ratchet only upward with justifying tests; enforced on the CI gate leg. Baseline numbers **unknown** until measured. | U32 (all gated surfaces P1–P8 exist to be measured; in practice every prior phase) | Baseline report; floors file; CI enforcement |
| U36 | 9.2 | Chaos/fault-injection suite, each a named repeatable test: worker killed mid-task (lease expiry path); lease expires during handover emit (no duplicate delivery, no lost bundle); disk-full simulated during build (U14 queues, nothing corrupts); duplicate delivery of one unit (idempotent intake — same verdict, one effect); scheduler restart with in-flight leases (recovery reconciles from durable state, completed units not re-executed). | U15, U23, U31, U33 | Chaos suite (nightly) |
| U37 | 9.3 | Soak: synthetic pool, fixture workload, bounded window (start 2 h, CI-nightly, not per-PR); end invariants: no leaked leases, no orphaned worktrees in the registry, verdict counts reconcile with attempt history. If U20 refused deletion, the worktree invariant is checked against the registry as report-only (**unknown** pass shape until U20's outcome). | U36, U35, U17 | Soak report for the phase SUMMARY |

### Phase 10 — Graph intake (FSM wins)

| Unit | Brief | Unit | Hard deps | Produces |
|---|---|---|---|---|
| U38 | 10.1 | Graph-form intake: `swarm_plan` gains a graph form beside the brief form (node → task, capability → agent, edge → dependency, using S2/S6 node ids). `graph_validate` is the admission check (cycles/dangling refs are typed refusals, never partial plans); `graph_schedule`'s wave order is the dispatch order the pool (U05) executes. No A01 prose re-decomposition for uplifted graphs. | U05, U25 (node id format), U00 | Graph intake; validated DAG = dispatch waves |
| U39 | 10.2 | Stage projection, FSM wins: GSD phase transitions recorded on the pool (S1 `workflow_stage_projection`) as projections of Ultrathink FSM state; FSM is the single state truth — on disagreement the FSM wins, the projection is corrected, drift is evented for the reconciler/Substrate drift surface. FSM contract is external (claude-ultrathink Phase 1); its landed format is **unknown**. | U38 + external FSM contract | Projection + drift events |
| U40 | 10.3 | One intake, two syntaxes: brief form remains for ad-hoc work; both forms produce the identical pool/task shape for equivalent work (mechanically diffed), so downstream gates/leases/handovers cannot tell which syntax created a run. Phase 10 Done evidence: a real uplifted Graph of Thought runs as a Workpool with no A01 re-decomposition. | U38, U39, U32 (downstream indistinguishability is proven at the gate) | Equivalence evidence |

## 4. Dependency edges (hard edges only; `A → B` = B cannot be accepted without A)

```mermaid
graph TD
  U00 --> U01 --> U02 --> U03
  U00 --> U05 --> U06 --> U07
  U01 --> U07
  U00 --> U08 --> U09 --> U11
  U07 --> U09
  U08 --> U10 --> U11
  U05 --> U12
  U05 --> U14
  U13 --> U14 --> U15 --> U16
  U13 --> U16
  U05 --> U17 --> U18 --> U19 --> U20 --> U21
  U16 --> U21
  U13 --> U22 --> U23 --> U24
  U17 --> U22
  U17 --> U24
  U14 --> U23
  U00 --> U25 --> U26 --> U27
  U26 --> U28
  U07 --> U28
  U26 --> U29 --> U30 --> U31
  U26 --> U32 --> U33
  U32 --> U34
  U32 --> U35 --> U37
  U15 --> U36
  U23 --> U36
  U31 --> U36
  U33 --> U36
  U36 --> U37
  U17 --> U37
  U25 --> U38 --> U39 --> U40
  U05 --> U38
  U32 --> U40
```

Edge notes (truth over tidiness):

- **Not edges:** U12 needs only U00+U05 and U10's `_native` half needs only U00; both are
  sequenced late in their phases by assignment order. U34 is parallel with U33. Phase
  boundaries themselves are not edges — e.g. U13 (Phase 3 probe) could start any time
  after U00; it is ordered after Phase 2 because the milestone executes phases in brief
  order (brief §3), which is a sequencing decision, recorded here as such.
- **External edges (not units):** U25 ← claude-ultrathink Phase 4 (id format);
  U39 ← claude-ultrathink Phase 1 (FSM truth); U31 → unblocks claude-ultrathink Phase 3.
  Each external predecessor is **unknown** as to landing state; a missing external
  predecessor blocks only its dependent unit, which falls back to the S6 stub / draft
  contract and records the dependency, per brief Phase 6 preamble.
- **Human edge:** U20 is a human approval, not an implementation unit; U21 has no path
  around it (brief Phase 4.3: the gate is part of acceptance, not a follow-up).
- **Cross-phase hard edges that break naive phase order:** U28 needs U07 (digest),
  U29 needs U26 (lease evidence carries the real correlation id, so the lease doc cannot
  be finalised on the stub), and U40 needs U32 (equivalence is proven where downstream
  consumers — the gates — cannot distinguish intake syntaxes).

## 5. NFR bindings (measurable; allocated to units)

| ID | Target | Bound to |
|---|---|---|
| NFR-42216-P1 | Engagement rate over SDLC-shaped prompts computable from events alone, reported as a measured number in the Phase 1 SUMMARY (brief Phase 1 Done: one week of events, or fixture corpus if sooner). | U01 |
| NFR-42216-P2 | Digest names engine usage per route for a real run; missing binary on a default route produces a loud `E-DEP` event, counted in the digest — silent fallback count is zero by construction after U09. | U07, U09 |
| NFR-42216-P3 | Admission refusals always log measured disk/swap/load numbers; refusal never consumes a lease or records an attempt failure (asserted at execution by U15's tests, brief Phase 3). | U14, U15 |
| NFR-42216-P4 | Build-output ceiling trips strictly before 10 GiB free-disk guard floor; eviction of a running build's output is refused. | U23 (with U14) |
| NFR-42216-R1 | Reaper deletes only the U18-eligible set; tracked WIP, in-use cwd, or age ≤ 7 days is always HOLD with reason; branch refs always survive. Dry-run performs zero deletions. | U18, U19, U21 |
| NFR-42216-R2 | Re-plan of an existing correlation never surfaces a raw `IntegrityError`; idempotent return or typed refusal only (inherits N1 §2 C12 correction). | U12 |
| NFR-42216-S1 | No second verdict rule anywhere (R5); intake verdict derivation equals gate-script derivation on a shared fixture corpus. | U32, U33 |
| NFR-42216-S2 | Correlation id traceable Linear card → spans → logs → handover bundle with documented queries; id-less legacy units flagged, not rejected. | U26–U28 |
| NFR-42216-Q1 | Coverage floors start at measured baseline and only ratchet upward; chaos suite runs nightly; soak starts at 2 h nightly with all end invariants asserted. | U35–U37 |

## 6. Unknown list (not asserted anywhere; each needs its named evidence)

1. **v2.4 cut-line** — tag/roadmap evidence for "after v2.4" (inherited, N1 §4 item 3). Milestone opening needs A01's v2.4 completion record.
2. **Serialised schema versions** for S1–S5 beyond `swarm.live.v1`/`swarm.tool.v1` — assigned at U00 from the owning stores' current versions.
3. **Stall threshold** (brief suggests 10 min), **promotion divergence window**, and **rework escalation threshold** (brief suggests 3) — discuss-locked values, decided at U06/U11/U33 respectively.
4. **Engine route inventory** — which routes are registered today and which are read-only (R2 scope); produced by U08/U10, not assumed here (N1 §2 C6).
5. **`gsd_engine` binary state in the deployment environment** (inherited, N1 §4 item 8) — U08's CI artifact replaces this unknown with a pinned path.
6. **Lease implementation conformance** — current code vs `docs/substrate-leases.md`, including whether the fail-closed reversal flag exists (N1 §4 item 10); U29/U31 evidence closes it.
7. **Whether the lease surface changes `swarm.tool.v1` → `v2`** — decided with justification at U30.
8. **Correlation/node id format and its landing state** in claude-ultrathink Phase 4, and the **FSM state format** in its Phase 1 — external; U25/U39 consume or record the draft dependency.
9. **Build-policy winner** (shared target vs sccache vs quota/LRU) and all build/cache numbers — measured at U22 only.
10. **Coverage baseline numbers** across the three surfaces — measured at U35 only.
11. **HITL outcome at U20** — owner approval/refusal is unknowable in advance; U21 and U37's worktree invariant are written to survive either outcome.
12. **Task-record crate split** (`gsd-taskwriter` vs `gsd-state` ownership of S2 fields, brief Phase 6.1 "as appropriate") — read at U26.
13. **Probe record storage** — whether U13's host facts need a new stored schema or ride existing metrics only; decided at U13 under the U00 additive rule.
14. **Per-unit size estimates** for R3 routing — produced by the milestone's own plan step, not by this doc.

## 7. Return path

1. This doc is the node's only output (plus the task result to A01/Main). No code, no
   tracker write, no gate run, no ADR or contract file was created by this node.
2. **Return to:** A01 (orchestrator) / Main for planning graph `ut-2176909abe`. §2 is the
   freeze agenda for the milestone's first action; §3/§4 are its dispatch DAG; §6 is its
   evidence backlog.
3. **Program start condition (unchanged from N1 §5):** a new milestone **after v2.4**
   (R1), opened under a drafted correlation (R4/S6 stub), read-only routes Rust-first
   where registered (R2), any change over **50 lines / 3 files** hard-routing (R3).
   First unit of that milestone is U00 (schema freeze); nothing that writes S1–S6 may be
   claimed before U00 is ratified.
4. **Blocked/unknown handling:** if any §6 item blocks a unit's acceptance, that unit
   returns BLOCKED naming the §6 item number as its `needs` rather than asserting the
   unverified fact. U20 refusal and missing external predecessors (U25/U39) are designed
   outcomes with fallbacks (§4 notes), not program failures.

## 8. Traceability

| Requirement | Where satisfied | Downstream consumer |
|---|---|---|
| US-42216-1 / AC-42216-1 | §3 unit tables U00–U40 (each: brief ref, hard deps, product) | Milestone planner / A01 dispatch |
| AC-42216-2 | §2 frozen-schema list S1–S6 + event reason enum | Every unit writing pool/task/lease/handover/verdict data (A05/A07 lanes at execution) |
| AC-42216-3 | §4 Mermaid DAG + edge notes (parallelizable and sequencing-only orderings labelled) | Wave scheduling; graph-form intake design at U38 |
| AC-42216-4 | §6 unknowns 1–14; §1 rulings R1–R5; §7 return path | Milestone intake re-verification (NFR-42215-R1 discipline, N1 §3) |
| NFR-42216-P1…Q1 | §5, bound per-unit | A13 (P1–P4), A10 (S1/S2 at gates), A08/A09 (Q1, S1) at execution time |
