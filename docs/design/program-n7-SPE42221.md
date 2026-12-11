# Program N7 — Synthesize wave execution plan (SPE-42221)

Refs: SPE-42221 · Upstream: SPE-42216 (N2, `docs/design/program-n2-SPE42216.md`),
SPE-42220 (N5, `docs/design/program-n5-SPE42220.md`),
SPE-42219 (N6, `docs/design/program-n6-SPE42219.md`); inherited via N2/N5:
SPE-42215 (N1), SPE-42218 (N3), SPE-42217 (N4)
Ref: https://linear.app/swcstudio/issue/SPE-42221
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 4, node n7 (A03 ARCH)
Contract: one new doc only (`docs/design/program-n7-SPE42221.md`), no implementation,
no tracker writes; gates/formatters/tests skipped by assignment. This node plans
execution; it does not execute it, run any verification command below, or lock any
discuss decision.

Target reads (the only evidence for "verified" below): N2, N5, N6 as listed
above. File paths named in §3 are **ownership assignments for disjointness**,
derived from the paths/crates those reads name (`crates/gsd-runtime`,
`crates/gsd-security`, `crates/gsd-governor`/`gsd-sched-core` per N4 via N2/N5,
`swarm/engine_select.py`, `events.jsonl`, `live.json`, `docs/substrate-leases.md`);
where N2 §6/N5 §3/N6 §9 mark a path, crate split, or surface **unknown**, §3
keeps that label and the wave's PLAN.md must confirm the exact path before any
unit is claimed — no path in this doc is asserted as existing beyond what the
target reads evidence.

## 0. Story and acceptance criteria

- **US-42221-1** — As A01/the milestone planner I want Phases 1–10 (N2
  U00–U40) grouped into dependency-ordered waves of file-disjoint parallel
  units, so the post-v2.4 milestone can dispatch each wave without two units
  ever editing the same file concurrently.
- **AC-42221-1** — Given a wave in §3, every unit in it lists files owned
  (exclusive within the wave), the exact change, its hard predecessors
  (N2 §4 edges only), and the verification command(s) that accept it; no
  file appears under two units of the same wave.
- **AC-42221-2** — Given a later wave, it depends on earlier waves only
  through N2 §4 hard edges or a §3-recorded sequencing decision; correlation
  stub resolution follows §4 in order (stub → intake → storage → telemetry →
  surfaces) and is never skipped or reordered silently.
- **AC-42221-3** — Given a phase in §5, it has exactly one PLAN.md, discuss
  locks recorded before planning, a plan-checker pass, verify-work UAT, and a
  SUMMARY carrying the measured numbers named there plus an explicit
  not-done list; a phase with an empty not-done list is not assumed complete.
- **AC-42221-4** — Given the conflicts in §7 (notably the Workpool-object
  conflict and the stall-mechanism composition), they are flagged as
  **Phase 2 discuss decisions**, with both positions cited and no side
  silently picked anywhere in §§2–6.
- **AC-42221-5** — Given this node is design-only, the return path (§8) names
  the new milestone after v2.4, A01/Main as receiver, and records that no
  implementation, tracker, gate, or test write occurred.

## 1. Settled rulings (inherited, do not relitigate)

| # | Ruling | Source |
|---|---|---|
| R1 | Execution is a **new milestone after v2.4**; this graph is design docs only. First milestone unit is U00 (schema freeze); nothing writing N2 S1–S6 is claimed before U00 ratifies them. | N2 §1 R1/§7, N5 S-10 |
| R2 | **Rust-first read-only**: read-only routes prefer the Rust engine when a route is registered and the binary is available; writes keep never-run-twice semantics; Python canonical on fallback/divergence. Extending Rust-first to writes is a new L3 decision. | N2 §1 R2, N5 S-08, N6 §5/P3 |
| R3 | Hard-route threshold **50 lines / 3 files** (strictly above either bound hard-routes); thresholds below are **config defaults until discuss locks them** (§5), not constants edited per crate. | N2 §1 R3, N5 S-02/S-04, N6 HG11 |
| R4 | Milestone work is planned under a **drafted correlation before any dispatch**; the S6 stub (`correlation_id`/`node_id` opaque, nullable) is the placeholder until the external format lands (§4). | N2 §1 R4/§2 S6, N5 S-09/O-06 |
| R5 | One verdict rule only (`shared_verdict`, fixture parity, no second derivation); frozen concurrency load-bearers (N6 F1–F5, incl. `registry_dispatch` cap 8) change only by approved unfreeze. | N2 R5, N5 S-13, N6 §§2–3/HG1–HG3 |
| R6 | HITL before any deletion (per-entry, L3); refusal is a valid terminal outcome. Five failure polarities (N6 P1–P5) are assigned per failure and never traded. | N5 O-15/S-13, N6 §§5–6/HG5–HG6 |

Discuss-locked defaults carried as **config defaults** (N5 §4, adopted values;
mechanism/criterion disputes stay open in §7): stall 10 min (S-03, mechanism
O-12), warn 20 GiB / critical 10 GiB (S-04), shadow 7 d per route (S-05, bar
O-13), rework escalation 3 (S-06), soak 2 h nightly (S-07). Changing any after
the milestone opens is a requirements change (N5 §4: >20 % of committed
stories is L3, `BLOCKED needs=human-approval: scope_change`).

## 2. Wave discipline (applies to every wave in §3)

1. **File-disjoint within a wave.** A file (or crate module) listed under one
   unit of a wave may not be edited by another unit of that wave. Shared
   files (schema/fixture files frozen at W0, the floors file at W9) are
   written by exactly one named unit per wave; all other units consume them
   read-only. A unit that discovers it must edit another unit's file stops,
   returns the collision to A01, and the units are re-sequenced — never
   edited concurrently.
2. **Hard edges only.** Predecessors in §3 are N2 §4 hard edges (successor
   cannot be accepted without predecessor's artifact). Orderings that are
   sequencing choices (phase order, N2's "sequenced last in phase") are
   labelled *seq* and may be re-planned at PLAN time without a design change.
3. **One correlation, in order.** Every wave runs under the drafted
   correlation (R4); §4's resolution order binds which wave may replace the
   S6 stub at which hop. A wave may not consume a real id format before the
   wave that pins it.
4. **GSD gate per phase (§5) before the next wave is dispatched.** A wave is
   a phase (W1–W10 map to Phases 1–10) plus W0 (freeze) and W11 (program
   close-out); no phase's units are claimed until the prior phase's SUMMARY
   exists or A01 records a designed fallback (e.g. U20 refusal, §7 OC-5).
5. **Verification is evidence, not prose (N5 S-13, N6 §8.1).** Every command
   in §3/§6 is run at execution time and cited in the SUMMARY as command +
   exit code + artifact/digest; exit 0 = pass, 1 = finding-fail, 2/taxonomy
   code = error reported as such. A check not run is written `not run
   (<reason>)`; a missing required tool is a loud `E-DEP` (N6 P3), never a
   pass. This node ran none of them.
6. **Thresholds are config.** Stall/shadow/rework/admission/build values are
   read from the single config surface the owning wave names; the canonical
   disk-threshold owner is itself an open decision (OC-4) guarded until then
   by parity fixtures (N5 S-04).

## 3. Waves and file-disjoint parallel units

Unit ids are N2's (U00–U40). "Files owned" is the exclusive edit set for that
wave; `—` under Parallel means the unit is the wave's only writer of shared
state and the other units wait on its artifact (still disjoint, not
concurrent on that file).

### W0 — Schema freeze (precedes all waves; N2 U00)

| Unit | Files owned (exclusive) | Exact change | Hard deps | Verification (at execution) |
|---|---|---|---|---|
| U00 | Frozen-schema record + event-reason enum record in the milestone record (paths assigned at milestone opening; serialised versions **unknown**, N2 §6.2/N5 O-02) | Ratify N2 S1–S6 minimum fields, authorities, freeze rule; assign serialised versions for S1–S5 from owning stores; freeze Phase 1 reason enum (`question-shape, slash-command, negative-marker, trivial, no-SDLC-match, uplift-XML, hard-route-failure, engine-missing, engine-fallback`) | — (needs only R1–R5) | Schema-record review against N2 §2 (A03+A07); every later wave's PLAN.md cites the frozen version string |

W0 is single-unit by design: it is the only wave allowed to write the frozen
shapes; every later unit that needs a field addition uses the N2 §2 additive
rule and records it in its SUMMARY, it does not re-open W0.

### W1 — Phase 1: deterministic connection (telemetry → hard route → preflight)

| Unit | Files owned | Exact change | Hard deps | Verification |
|---|---|---|---|---|
| U01 Engagement telemetry | `events.jsonl` writer path + classifier event emission (TS/Python classifier surfaces; exact bridge script **unknown**, N5 O-10) | Every classifier decision emits `engaged`/`skipped`+frozen reason; TS/Python parity kept; one fixture per skip reason; weekly engagement rate computable from events alone | U00 | `pytest` engine-telemetry/intake suite incl. parity corpus (N5 §7 Phase 1: fixture cases green on both classifiers); rate computed from a fixture event window equals the recorded rate |
| U02 Hard route | Hard-route dispatch in the extension/A01-initiation surface (exact path **unknown** until PLAN; disjoint from U01's writer) | Above 50/3 (R3) the extension constructs/dispatches the A01 `task` call; below it soft route retained; `SWARM_DISABLED=1` registers nothing; hard-route failure fails **open** (N6 P1) and is evented via U01's path (read-only consume) | U00, U01 | Boundary tests 3 files/50 lines soft, 4 files/51 lines hard, no-signal soft (N5 S-02); fail-open negative test (N6 HG5/P1: prompt untouched on sink throw) |
| U03 A01 preflight | Preflight check surface (disjoint from U02's dispatch) | Before dispatch, verify the A01 session holds the `task` tool; otherwise surface `BLOCKED needs:depth` immediately; U02 goes live only when this passes | U02 | Preflight test: missing-`task` session yields `BLOCKED needs:depth` before any `swarm_plan` call (N5 S-09) |

Parallelism: U01 → U02 → U03 is a hard chain (N2 §4); W1 has no concurrent
pair — claiming otherwise would share the event path. The wave's parallelism
is with nothing else; W2 units may not start until W1's SUMMARY exists (§5).

### W2 — Phase 2: Workpool, stall/digest, Rust front door, promotion, replan fix

**Gate before any W2 unit is claimed: Phase 2 discuss must decide OC-1
(Workpool object) and OC-2 (stall composition) (§7).** The table below is
written against N2's units; if discuss picks N4's side of OC-1, U05's row is
re-issued as anonymous waves + optional `WaveId` and S1 consumers are
re-pointed in the Phase 2 PLAN.md — this doc does not pick.

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U05 Workpool/waves (per OC-1 ruling) | Pool state writer: `live.json` pool records + pool event emission (N2 S1 shape if OC-1=(a); wave records if OC-1=(b)) | Persist pool/wave records, queryable via `swarm_status`, status bar renders lanes; existing runs migrate as single-pool records | U00 (S1/S2/S6) | — (sole pool writer) | Pool record fixture round-trip; lane surface renders fixture lanes |
| U06 Stall detection | Stall evaluator + stall event/bar-alarm surface (disjoint from U05's writer; consumes pool state read-only) | Implement the **discuss-composed** stall rule (OC-2) with the 10 min config default (S-03); stalled verdict as event + bar alarm + operator escalation surface; `live.json` 2026-12-01 shape is the fixture | U05 | U08, U10-partial, U12 | Stall fixture pair: stall-positive at exactly the composed limit fires; healthy negatives never fire (N5 O-12 pass condition); sustained-beyond-threshold check with the threshold supplied by config override in the test, not edited constants |
| U08 Rust front door artifact | CI artifact definition + binary pin (`GSD_ENGINE_BIN_SHA256`) + route registry (route inventory **unknown**, N5 O-03) | Build `gsd_engine` in CI as a versioned artifact at a stable path, SHA-256-pinned on **all** routes (today: key-holding children only); Rust-first read-only (R2) | U00 | U06, U12 | CI artifact digest equals the pin; route inventory artifact lists each route and its read-only/write class |
| U10 Crate reachability audit | CI reachability map job + checked-in expectation file | Map crate → door (`swarm/_native.pyi` export, engine route, reachable dependency); diff vs expectation; a crate behind no door is wired in deliberately or moved to the workspace exclude list with rationale (`gsd-ipc`/`gsd-cli` precedent) | U08 (*_native*-only partial map parallelizable after U00, N2 §4 note) | U06, U12 | Reachability check: map diff vs expectation is empty or every delta carries its wire-in/exclude rationale |
| U07 Rotation + digest v1 | `events.jsonl` rotation mechanism + per-run/per-day digest emitter (sole events-file writer in W2) | Rotation size+daily, compressed, no event loss, retention per OC-3 ruling (until ruled: compress, never delete — N5 O-05); digest started/completed/escalated/stalled, effective vs offered parallelism, engine field stub/`unknown` until U09 | U01, U05, U06 (stalled counts) | — after U06 | Rotation/digest checks: rotation over a fixture log loses zero events and preserves tail-readers (N5 §5); digest for a fixture window reconciles with `events.jsonl` for the same window |
| U09 Engine telemetry | Per-route telemetry emission (disjoint from U07's digest emitter; digest consumes it read-only) | Every routed call logs `python`/`rust`/`rust-fallback`+reason; missing binary on a default route is a loud `E-DEP` event, never silent fallback (N6 P3); U07 digest engine field becomes real data | U08, U07 | U12 | `pytest` engine-telemetry suite: per-route log lines present for a real run; missing-binary drill yields typed `E-DEP`, silent-fallback count 0 |
| U12 `orch_plan` replan fix | `orch_plan`/plan-identity surface (exact crate **unknown**, N2 §6.14) | Re-plan of an existing correlation is idempotent (returns the verified existing plan) or a typed refusal — never a raw `IntegrityError`; regression case from the real log | U00 (S2), U05 (*parallelizable after U00*, *seq* last in phase) | U06, U08, U10 | Double-plan check: second plan call on one correlation returns the existing plan or the typed refusal; regression fixture green; no `IntegrityError` surface |
| U11 Per-route promotion | Promotion record per route (config/default flip per route; disjoint per route) | Per route: shadow (both engines, outputs diffed, divergences evented) → Rust default only after the 7 d window (S-05) **and** the OC-6 divergence bar; Python kept as oracle + `GSD_ENGINE=python` escape; read-only first (R2); promoted list may legitimately be empty with reasons in the SUMMARY | U09, U10 | — after U09/U10 | Shadow diff log per route over ≥ the window; promotion record cites window + divergence bar; write routes never shadowed (N5 S-05/N4 NFR via N5) |

### W3 — Phase 3: host admission (probe → admission → recovery)

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U13 Host-health probe | Probe in the scheduler/governor layer (placement read first: `gsd-governor`/`gsd-sched-core` responsibilities; **not** an agent/skill bolt-on) | Report root-disk free bytes+%, swap used bytes, 1-min load vs cores, cargo-freeze-guard state file if cheaply available; stored-record need decided under the W0 additive rule (**unknown**, N2 §6.13) | U00 | — (first in wave) | Probe outputs measured numbers on the execution host; placement decision recorded in SUMMARY |
| U14 Admission rule | Admission decider (canonical config owner per OC-4; disjoint from U13's probe) | Before a unit is offered: disk < 10 GiB → admit nothing that builds; disk < warn 20 GiB (config default, S-04) → non-build only + halved pool concurrency; swap active ∧ load > cores → queue (N6 P4: QUEUED, never failed); every refusal logs measured numbers; build ceiling (U23) must trip before the 10 GiB floor | U13, U05 (pool concurrency) | U17-readiness read (W4 prep, no shared file) | Simulated low-disk demo via config override: override free-disk below each band and show (a) build admission refused at <10 GiB, (b) non-build-only + halved concurrency at <20 GiB, (c) every refusal line carries the measured numbers; parity fixtures governor vs sched-core identical per fixture (N5 S-04) |
| U15 Queue-not-fail recovery | Queue/recovery surface (disjoint from U14's decider) | Refused units stay queued, lease state untouched, no attempt-history failure recorded; on health recovery admission resumes automatically without re-offering already-leased units | U14, U00 (S3) | — | Recovery test: refusal consumes no lease and records no attempt failure (N2 NFR-42216-P3); resume does not re-offer leased units |
| U16 Admission observability | Metrics/status surface addition (disjoint from U13–U15) | Probe + queue depth by reason (disk/swap/load) exposed beside pool state on the existing metrics/status surface | U13, U15 | — | Status surface shows fixture queue depths by reason; runbook link is `O-08` until §7 OC-7 is ruled (no path invented, N5 §6) |

### W4 — Phase 4: worktree lifecycle (registry → dry-run → HITL-gated reaper)

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U17 Worktree registry | Registry records in `gsd-state` (not a new database) | Durable entry per Swarm-created worktree `{path, owning_repo, work_unit_id, graph_node_id, correlation_id (S6 stub), branch, created_at, last_heartbeat, state: active/idle/done}` | U00 (S2/S6), U05 | U13-read (W3 probe numbers, read-only) | Registry fixture round-trip; every Swarm-created fixture worktree has exactly one entry |
| U18 Eligibility rule | Eligibility evaluator (disjoint from U17's store) | Eligible iff **all** of: clean (untracked scratch named in report, then disposable), branch merged **or** HEAD pushed, no live process cwd inside, idle > 7 days; otherwise HOLD with reason; removal is `git worktree remove` from the owning repo; branch refs always survive | U17 | — | Eligibility fixtures per conjunct; tracked WIP / in-use cwd / age ≤ 7 d always HOLD with reason (N2 NFR-42216-R1) |
| U19 Dry-run reaper | Dry-run report generator (deletes nothing) | Report eligible/hold with sizes and reasons over this repo's real worktrees | U18 | — | Dry run performs zero deletions (asserted: worktree set identical before/after); report is owner-reviewable |
| U20 HITL gate | Approval/refusal record (human, L3) | Owner reviews one full dry-run report and approves or refuses deletion enablement; granularity per OC-5; refusal is terminal — reaper stays report-only and U21 does not run | U19 | — | Record exists and references the exact dry-run report (N6 HG6 reconciliation shape) |
| U21 Scheduled reaper | Scheduled (daily) reaper + status/Substrate reporting | Only if U20 approved: removes exactly the eligible set, `git worktree prune` consistency, report in status surface + Substrate event (reclaimed bytes/repo/week); every gate re-verified at removal time | U20 (approved), U19, U16 | — | Reaper mtime assertions: `last_heartbeat`/idle computed from on-disk mtimes in fixtures — a worktree touched inside 7 d is HOLD even if the registry says idle, registry mtime vs filesystem mtime disagreement is reported, never silently trusted; deletions ⊆ approved entries, branch refs survive |

### W5 — Phase 5: build artifact policy (measure → ceiling)

| Unit | Files owned | Exact change | Hard deps | Verification |
|---|---|---|---|---|
| U22 Measure candidates | Measurement harness + results table (no policy code) | On this repo's real workspace measure (a) shared `CARGO_TARGET_DIR`, (b) sccache + per-worktree targets, (c) per-worktree targets + hard quota/LRU: cold build, warm build, cross-worktree cache hit rate, disk ceiling per candidate. Winner is **unknown** until measured (N5 O-09); N4's reversal thresholds apply as written (sccache only at ≥25 % warm improvement and ≥40 % hit rate without more accounted bytes) | U13, U17 | Measurement table over the same build matrix (cold/warm wall-time, hit rate, accounted bytes by U24's no-double-count rule, band crossings); an unmeasured claim is labelled a guess (N6 PG6) |
| U23 Implement winner | Build-output ceiling + eviction mechanism (store per U22's winner) | Configurable total disk ceiling for build output; eviction never touches source or a worktree with a running build; evictions reported like the reaper (what/bytes/why); ceiling trips **before** the 10 GiB guard floor | U22, U14 | Ceiling demonstration: with the ceiling set by config, build output stops at the ceiling while free disk is still above 10 GiB; eviction of a running build's output is refused (N2 NFR-42216-P4) |
| U24 Accounting correction | Worktree size accounting in the registry surface (U17's records, consumed — this unit is W5's sole writer of that accounting) | Size reports must not double-count shared build output, or the reaper chases phantom gigabytes | U23, U17 | Accounting fixture: shared-target bytes counted once across all worktree reports; totals reconcile with `du` over the fixture tree |

W5's parallelism is internal only: U22 is measurement-only and may overlap
W4's U19 dry-run (disjoint files), but U23 may not start before U22's table
exists — that is a hard edge, not sequencing.

### W6 — Phase 6: correlation backfill (stub → real, consumer side) — see §4

| Unit | Files owned | Exact change | Hard deps | Verification |
|---|---|---|---|---|
| U25 External contract intake | Pinned id-format record (or draft + recorded dependency) | Obtain the correlation/node id format from the claude-ultrathink program Phase 4; if not landed, build against its documented draft and record the dependency. Format/landing **unknown** (N5 O-06) | U00 (S6 stub) + external program | Pinned format (or draft + dependency record) cited in the W6 SUMMARY; absence blocks only U26+ format claims, never the stub procedure (N5 S-09) |
| U26 Storage backfill | Task record (S2), lease record (S3), handover bundle (S4), attempt history, DoD evidence — one writer per carrier, carriers disjoint by file | Every inbound unit carries `correlation_id`+`node_id` at every storage hop; legacy id-less units accepted but flagged id-less; task-record crate split read here (`gsd-taskwriter` vs `gsd-state`, **unknown** until read, N5 O-10) | U25, U05, U17 | `pytest` intake/conformance checks: an id-bearing unit is traceable at every hop; an id-less fixture is flagged, not rejected (N2 NFR-42216-S2) |
| U27 Telemetry propagation | Span/log attribute emission (disjoint from U26's stores) | Id as attribute on every span/log for the unit; on metrics only where cardinality is bounded, with that choice stated in review notes | U26 | Documented queries trace one id Linear card → spans → logs (N5 §7 Phase 6) |
| U28 Human surfaces | `shared_log_emit`/`shared_status_report` surfaces + digest grouping (digest emitter consumed read-only) | Log/status include the id; a handover read names its Graph node without a lookup; digest (U07) can group by correlation | U26, U07 | Handover-read fixture names its node with no lookup; digest grouped by a fixture correlation reconciles with the ungrouped digest |

### W7 — Phase 7: lease contract (doc → surface → conformance)

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U29 Lease contract document | `docs/substrate-leases.md` (**extend, do not fork**) | Versioned contract: acquire, renew (heartbeat vs manifest 10 s default), expire, release, takeover-after-expiry, cooperative cancel, evidence a lease leaves behind; unreachable lease service = fail-closed for new acquires, existing holders keep lease until expiry (N6 P2) | U00 (S3), U26 (lease evidence carries the real id) | — (doc is sole writer; U30 waits) | Contract-doc review against N6 F4/P2; doc carries the real correlation id in its evidence shape, not the stub |
| U30 Consumer surface/client | Minimal consumer surface for another process (Ultrathink) behind existing tool contract versioning | Expose the U29 surface; `swarm.tool.v1` → `v2` **only** with the N6 §4 justification record (a)–(e), decided with justification here (**unknown** until U29 fixes the surface, N5 O-04) | U29 | U32-prep read (W8 gate fixtures, no shared file) | Justification record present iff v2 is proposed; additive change stays on v1 (N6 HG4 diff check) |
| U31 Conformance suite | Conformance suite (runnable, any implementation must pass) | Passes against Swarm's own implementation; expiry/takeover races under the existing semaphore harness; killed holder's lease expires and is taken over exactly once. Passing unblocks claude-ultrathink Phase 3 **by name** | U29, U30 | — | `cargo test` on touched crates incl. N6 C4 lease contention (single winner; non-holder renew/release refused) plus existing `gsd-runtime`/`gsd-security` suites unmodified (N6 §2.3/HG2); `pytest` conformance leg where the surface is Python-consumed; suite output cited by name |

### W8 — Phase 8: PSTACK gates inside the pool

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U32 Done-gate at intake | Intake gate (pool state transition) | A unit cannot reach done unless its handover bundle (S4) contains (a) prove-it-works artifact/digest ref, not prose; (b) test evidence (command, exit code, counts; behaviour not implementation); (c) recorded deslop pass for code changes; verdict derived by the single `shared_verdict` rule only (R5, N6 §3) | U00 (S4/S5), U05, U26 | — (gate is sole writer of the done transition) | `pytest` intake suite: fixture bundles missing each of (a)–(c) are refused; verdict-parity fixture — intake derivation equals gate-script derivation on the shared severity corpus (N2 NFR-42216-S1, N6 HG3) |
| U33 Rework loop | Rework/escalation wiring (`swarm-rework-intake`, `shared_escalate`/`swarm-escalation-takeover`) | Missing/failing evidence routes as structured findings feeding S5; attempt history records each loop; repeated identical failures escalate at the config default 3 (S-06) | U32 | U34 | Attempt-history fixture: loops 1–2 recorded as rework, 3rd identical failure as escalation record (N5 S-06) |
| U34 Separation guard | Guard documentation + intake enforcement point (disjoint from U33's wiring) | `swarm-self-verify` (worker's own, pre-emit) and the U32 intake gate (independent) remain distinct checks — do not merge | U32 | U33 | Intake fixture proves a self-verify pass alone cannot satisfy the gate (N5 §7 Phase 8 return path) |

### W9 — Phase 9: floors, chaos, soak

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U35 Coverage aggregation + floors | Coverage report aggregator + the single floors file (path **unknown** until recorded in the W9 SUMMARY, N5 O-07) — sole writer of the floors file | One report across Rust workspace + Python/TS surfaces; **measure baseline first, floors at baseline, ratchet upward only with justifying tests** (S-12); enforced on the CI gate leg | U32 (all gated surfaces exist to be measured) | — | Coverage-floors CI leg: floors file exists with baseline-derived values; a floor above baseline without justifying tests, or any floor decrease, fails the leg; report names every surface (exemptions, if any, recorded as decisions in the SUMMARY, N5 §8) |
| U36 Chaos/fault-injection suite | Chaos suite (nightly; each fault a named repeatable test) | Named tests: worker killed mid-task (lease expiry path); lease expires during handover emit (no duplicate delivery, no lost bundle); disk-full simulated during build (U14 queues per N6 P4, nothing corrupts); duplicate delivery of one unit (idempotent intake — same verdict, one effect); scheduler restart with in-flight leases (recovery reconciles from durable state, completed units not re-executed) | U15, U23, U31, U33 | U35-report read (floors measured in parallel; no shared file) | `pytest` chaos suite (nightly leg): each named test green; the disk-full case reuses W3's config-override mechanism, it does not fill a real disk; duplicate-delivery case asserts one effect + one verdict |
| U37 Soak | Soak harness + soak report (nightly) | Synthetic pool, fixture workload, bounded window starting at 2 h, CI-nightly not per-PR (S-07); end invariants: no leaked leases, no orphaned worktrees in the registry, verdict counts reconcile with attempt history. If U20 refused, the worktree invariant is checked report-only against the registry (shape **unknown** until U20, N2 §6.11) | U36, U35, U17 | — | Nightly soak: 2 h report asserts all end invariants; a failed invariant names its owning unit (lease U31 / registry U17 / gate U32, N5 S-07 return path) |

### W10 — Phase 10: graph intake (FSM wins)

| Unit | Files owned | Exact change | Hard deps | Parallel with | Verification |
|---|---|---|---|---|---|
| U38 Graph-form intake | `swarm_plan` graph form + `graph_validate` + `graph_schedule` consumption (disjoint from U39's projection) | Graph form beside the brief form (node → task, capability → agent, edge → dependency, S2/S6 node ids); `graph_validate` is the admission check (cycles/dangling refs are typed refusals, never partial plans); `graph_schedule`'s wave order is the dispatch order the pool (U05) executes; no A01 prose re-decomposition for uplifted graphs. Intake values pass N6 §6.2 sanitisation before any use | U05, U25, U00 | — | Graph fixtures: cyclic and dangling-ref graphs refused with typed errors and zero partial plan; a valid fixture graph's dispatch order equals `graph_schedule`'s wave order; sanitisation negative fixtures per N6 HG7 (ids/paths/branches/digests) |
| U39 Stage projection (FSM wins) | Pool stage projection (S1 `workflow_stage_projection`) + drift-event emission | GSD phase transitions recorded on the pool as **projections** of Ultrathink FSM state; FSM is the single state truth — on disagreement the FSM wins, the projection is corrected, drift is evented (N6 P5 SOURCE-WINS). FSM format external/**unknown** (N5 O-06) | U38 + external FSM contract | U40-fixture prep (equivalence fixtures, disjoint) | Drift drill: a fixture projection/FSM disagreement ends with the projection corrected to the FSM and one drift event; dispatch reads FSM state, never the stale projection |
| U40 One intake, two syntaxes | Equivalence evidence harness (consumes U38/U39 read-only) | Brief form remains for ad-hoc work; both forms produce the identical pool/task shape for equivalent work, mechanically diffed, so downstream gates/leases/handovers cannot tell which syntax created a run | U38, U39, U32 | — | Mechanical diff of pool/task shape for an equivalent brief-form and graph-form fixture is empty; a real uplifted Graph of Thought runs as a pool with no A01 re-decomposition (N2 Phase 10 Done, N5 §7 Phase 10) |

### W11 — Program close-out (no new mechanisms)

| Unit | Files owned | Exact change | Hard deps | Verification |
|---|---|---|---|---|
| Close-out record | Program SUMMARY (milestone record) | Aggregate the ten phase SUMMARYs: measured engagement rate, per-route engine usage/promotion list, build winner + numbers, coverage baseline→floor record, chaos + soak results, and the **program not-done list** (every unit, gate, or unknown not closed, named with its return path). No mechanism is built here; an item found missing routes back to its owning wave, it is not fixed in close-out. | W1–W10 SUMMARYs (U37, U40 terminal units) | Record review (A01/A09): every W1–W10 SUMMARY cited; not-done list is present and non-assumed (§5 gate G5) |

## 4. Correlation stub resolution — in order, never reordered

The S6 stub (R4) is replaced hop-by-hop; each step's wave is the earliest
that may consume the next form. Building on the stub is always allowed;
claiming the real form before its step is a review blocker (N5 S-09/O-06).

| Step | Resolution | Wave/unit | Replaces | Fallback if external format has not landed |
|---|---|---|---|---|
| C0 | Stub drafted: `correlation_id`/`node_id` opaque, nullable, already the real field names on S1–S5 | W0/U00 (+ Phase 1–5 units consume the stub) | — | — (this is the fallback) |
| C1 | Format pinned (or documented draft recorded as the dependency) | W6/U25 ← claude-ultrathink Phase 4 (external) | Guessing a format | Record the draft + dependency; U26+ report propagation as stub-shaped (N5 §7 Phase 6) |
| C2 | Storage: id present on task, lease, handover bundle, attempt history, DoD evidence; id-less legacy flagged | W6/U26 | Stub-at-storage | Stub fields carry the draft id; no format claim in the SUMMARY |
| C3 | Telemetry: id on spans/logs; metrics only where cardinality-bounded | W6/U27 | Stub-in-telemetry | Same, with the bounded-cardinality choice still stated |
| C4 | Human surfaces: log/status/digest name the id and its Graph node without lookup | W6/U28 (digest grouping consumes W2/U07) | Stub-in-surfaces | Surfaces render the stub id verbatim |
| C5 | Downstream consumers on the real id: lease evidence (W7/U29), done-gate bundle (W8/U32), graph intake node ids (W10/U38) | W7–W10 in wave order | Any residual stub consumer | Each consumer records stub-shape in its SUMMARY; FSM format (U39) is the parallel external dependency, polarity N6 P5 regardless |

Order rationale (N2 §4 cross-phase edges): U29 cannot be finalised on the
stub (lease evidence carries the real id), U32's bundle and U38's node ids
are meaningless before C2, and the digest grouping (C4) needs both U07's
digest (W2) and C2. No wave may pull a later step forward to "save time";
a missing external predecessor blocks only its dependent step (N2 §4).

## 5. GSD gates per phase (every phase, no exceptions)

One row set per phase; "phase" = the wave of §3 (W0 is the milestone's
opening action and takes G1–G5 in miniature: its discuss is the milestone
opening ruling, its PLAN is the freeze agenda of N2 §2).

| Gate | Rule (applies to W1–W10 identically) |
|---|---|
| **G1 Discuss** | Before any planning: context gathered, grey areas named, and the phase's discuss locks recorded — every threshold the phase touches is either locked here (leaving config-default status, §1) or explicitly carried as a config default with its §7 conflict id. Phase 2's discuss additionally **must** decide OC-1 and OC-2 (§7) before its PLAN.md is written. Decisions are recorded (who/when/value); a design doc's recommendation is not a lock (N5 §1). |
| **G2 Plan** | **Exactly one PLAN.md per phase.** It lists the phase's units from §3 with files owned (re-confirming disjointness against the actual tree), hard deps, per-unit size estimate for R3 routing (50/3), and the verification commands from §3/§6. Adding a second PLAN.md, or planning a unit whose file is owned by another unit in the same wave, is a gate failure returned to G1. |
| **G3 Plan-checker** | The PLAN.md is checked before execution: every §3 verification command for the phase is present and runnable as written, every hard dep is inside the plan or in an earlier phase's SUMMARY, every §7 conflict touching the phase is either decided at G1 or named as the unit's `needs`. A plan that asserts an **unknown** (N2 §6/N5 §3/N6 §9) as fact fails here, not at review. |
| **G4 Execute** | Units run in the §3 parallel groups; a unit that needs another unit's file, a frozen value (N6 F1–F5), or an unruled §7 side stops and returns its blocker — it does not improvise. HITL (U20) and unfreeze/v2/polarity changes stop for human approval (L3) wherever they occur (N6 §§2, 4–6). |
| **G5 Verify-work (UAT)** | The phase's §3 verification commands are re-run as UAT against the built behaviour (not the unit diffs), including the phase's negative/polarity cases (N6 HG5). User-observable behaviour is walked through; a UAT step that was not run is recorded `not run (<reason>)`, never passed silently (N6 §8.1). |
| **G6 SUMMARY** | One SUMMARY per phase containing, measured and cited as command + exit code: the phase's **numbers** — Phase 1: engagement rate; Phase 2: per-route engine usage + promoted list (or why-empty), stall fixture result; Phase 3: refusal numbers sample; Phase 4: dry-run/reclaim bytes; Phase 5: build cold/warm, hit rate, accounted bytes; Phase 6: one traced id end-to-end; Phase 7: conformance pass counts; Phase 8: gate fixture results; Phase 9: coverage baseline→floors, chaos results, soak invariants; Phase 10: equivalence diff — plus **rate/engine/build/coverage/chaos** rollups where the phase owns them, and an explicit **not-done list**: every unit, gate step, or unknown the phase did not close, each with its return path. A SUMMARY without a not-done section, or whose numbers have no command citation, fails G6 and the next wave is not dispatched. |

Phase-specific gate notes: W4's G4 contains the human HITL (U20, L3) —
agents propose, humans approve; refusal ends the phase report-only and
W4's G6 records it as the outcome, not a failure to retry around. W9's G5
UAT includes the nightly chaos/soak legs (§6), which are not per-PR. W2's
G1 is the program's discuss hotspot: OC-1, OC-2, OC-3 and OC-6 all touch
Phase 2 (§7) and each must be decided or explicitly carried there.

## 6. Verification matrix (consolidated; commands are execution-time)

All commands are run in the milestone, cited per N6 §8.1 (command, exit
code, artifact/digest). This node ran none of them (Verify line, §9).

| # | Check | Command shape (exact crate/test names confirmed at PLAN) | Waves |
|---|---|---|---|
| V1 | Touched-crate tests incl. frozen concurrency: `gsd-runtime` + `gsd-security` suites unmodified, plus N6 C1–C5 contention tests present and passing (C1 semaphore saturation, C2 priority handoff, C3 registry cap-8 burst, C4 lease single-winner once F4 inventoried, C5 literal-cap regression). A missing name, skip, or timeout on a contention test fails the gate. | `cargo test -p gsd-runtime -p gsd-security` (exit 0) with C1–C5 names in the test-list output; per-touched-crate equivalent for any other crate a wave edits | Any wave touching N6 F1–F5; always W7 (lease), W8 (pool gate) |
| V2 | Engine-telemetry, intake, conformance, chaos legs (Python surfaces) | `pytest` engine-telemetry suite (U09: per-route lines, `E-DEP` drill) · `pytest` intake suite (U32/U38: gate fixtures, graph refusals, sanitisation negatives) · `pytest` conformance leg (U31 surface) · `pytest` chaos suite nightly (U36 named tests) | W2, W6–W9 |
| V3 | Type safety of the omp/TS surfaces | `tsc` typecheck over the omp tree (exact project config confirmed at PLAN); parity corpus still green on both classifiers after the check | W1, W2 (status bar), W10 |
| V4 | Stall / rotation / digest / reachability / double-plan checks | Stall fixture pair (U06, composed rule per OC-2); rotation zero-loss + tail-reader check and digest↔`events.jsonl` reconciliation (U07); crate reachability map diff vs expectation (U10); double-plan idempotence/typed-refusal check (U12) | W2 |
| V5 | Simulated low-disk demo via config override | Admission demo with free-disk overridden per band (never a filled disk): <10 GiB builds refused, <20 GiB non-build-only + halved concurrency, swap∧load queueing; refusal lines carry measured numbers (U14/U15) | W3 (reused by W9 disk-full chaos) |
| V6 | Reaper assertions | Dry-run zero deletions; eligibility fixtures per conjunct; **mtime assertions** — filesystem mtime beats registry idle on disagreement, touch-inside-7 d is HOLD (U18/U21); deletions ⊆ approved entries, branch refs survive (N6 HG6) | W4 |
| V7 | Coverage floors + nightly chaos/soak | Coverage-floors CI leg (U35: baseline-derived floors, ratchet-only, per-PR) · nightly chaos leg (U36) · nightly 2 h soak (U37 end invariants) | W9; chaos/soak nightly thereafter |
| V8 | One verdict rule / contract version / HITL / polarity hard gates | N6 HG3 fixture parity + no-second-rule audit · HG4 v2 justification diff check · HG5 one negative test per polarity P1–P5 · HG6 deletion⊆approval reconciliation · HG7 intake sanitisation fixtures | W7–W10 at the phases that touch them; HG3/HG4/HG6 are merge-blocking wherever they apply |

## 7. Open conflicts and decisions (listed, not picked)

Every item below is open at this node. Where a wave needs one, the wave's
discuss (G1) decides it or the unit returns `BLOCKED needs: OC-<n>`; no
§§2–6 text may be read as having picked a side. Sources: N5 §3 (O-ids),
N6 §9, N2 §6.

| ID | Conflict / open item | Positions / why unknown | Decided at | Blocks |
|---|---|---|---|---|
| **OC-1** | **Workpool: persisted object vs anonymous waves** — N2 S1/U05 specifies a persisted Workpool object (pool id, lanes, claim set, state) as Phase 2's first unit; N4 (via N5 O-11) recommends anonymous waves, **do not build a Workpool object** (optional `WaveId` later), on the evidence that "workpool" is prose-only today (N2 §2 S1 itself records this). This doc flags it and picks neither: §3 U05 is written to be re-issued either way. | (a) N2 object vs (b) N4 waves + `WaveId`; losing side must be marked superseded and N2 §2 S1/§4 edges re-issued | **Phase 2 discuss (W2/G1), A01/human ruling** — before U05 is claimed | U05 and every S1 consumer (U06, U12, U14, U17, U32, U38) |
| **OC-2** | **Stall-mechanism composition** — the 10 min value is a settled config default (S-03), but N2 U06 defines stall as `waiting>0 ∧ running==0` sustained beyond the threshold while N4 (via N5 O-12) evidences a typed rule (consecutive `Idle::Retry` passes ≥ `internal_failure_limit`, default 3) and recommends never collapsing `NothingReady`/`LeaseWait`/backoff into `Stalled`. How the two compose is undecided; §3 U06 implements "the discuss-composed rule", whichever it is. | Wall-clock predicate vs typed pass-count, or typed-detector + 10 min escalation bound | **Phase 2 discuss (W2/G1), decision + evidence**: ruling states the composition, then the N5 O-12 fixture pair must pass against it | U06; the stall counts U07 digests |
| OC-3 | Digest/event **retention**: N2 U07 keep-everything vs N4 (via N5 O-05) an events-directory retention cap; no cap size/period given; external rotation unverified | Keep-everything vs cap bytes/days | Phase 2 discuss (decision) + host check (evidence); until ruled, rotation compresses but never deletes (N5 O-05) | U07 deletion aspect only (rotation/digest ship without it); first dispatch needs the ruling per N5 §9.3 |
| OC-4 | Canonical disk-threshold **config owner**: 10/20 GiB thresholds duplicated in `gsd-governor` and `gsd-sched-core` (N5 O-14) | Either crate canonical; the other receives thresholds by snapshot/config hand-off | A03/A07 arbitration in one cycle, Phase 3 discuss at the latest; parity fixtures (S-04) guard duplication until then | Any single-sided threshold change (a defect, not tuning) |
| OC-5 | Reaper **approval granularity + HITL outcome**: N2 U20 one owner approval of a full dry-run report vs N4 (via N5 O-15) per-entry HITL, never batched; and whether approval is granted at all is unknowable in advance | Batch-report approval vs per-entry approval; approve vs refuse | W4, human L3 (U20 record states granularity explicitly) | U21 only; refusal leaves Phase 4 report-only and U37's worktree invariant report-only (by design) |
| OC-6 | Shadow **divergence criterion**: N2 U11 zero divergence over the window vs N4 (via N5 O-13) < 0.1 % over ≥ 1,000 shadowed calls, zero on verdict-bearing fields. Window itself settled at 7 d (S-05) | Zero vs budgeted-with-carve-out | Phase 2 discuss; bar recorded per route in the promotion record | U11 promotion only; no route promotes on elapsed time alone |
| OC-7 | **Runbook path** (N5 O-08): no path, owner, or format named in any read; stall/admission/HOLD/soak/divergence operator steps need one | — (nothing to pick between; the path does not exist yet) | A01 records path + owning seat + linked phase failures before the first milestone wave | Operational links only; units cite `O-08` instead of inventing a path |
| OC-8 | Remaining evidence unknowns, each closed by its named unit and blocking only it: v2.4 cut-line (O-01, milestone does not open without it); serialised schema versions (O-02, at U00); engine route inventory + binary state (O-03, at U08/U10); lease conformance + `swarm.tool` v1/v2 call (O-04, at U29–U31, N6 §4 record required); correlation/FSM external formats (O-06, §4); coverage baseline + floors-file path (O-07, at U35); build-policy winner (O-09, at U22 with N4 reversal thresholds); crate splits, probe storage, per-unit sizes, bridge details (O-10, at their units); residual externals (O-16); N6 §9 items (verdict-rule text/fixture location, lease-tool surface inventory, verdict-consumer inventory) re-verified at milestone intake before HG3's fixture is frozen or C4 is written | Each item's evidence is named in N5 §3/N6 §9; a recommendation in any design doc is not a ruling | Their units' G3 plan-checker verifies the closing evidence exists | Only the dependent unit (N2 §4 external-edge rule) |

**Phase 2 discuss decisions (explicit):** OC-1 and OC-2 — plus OC-3 and
OC-6, which also land in Phase 2 — are the four decisions W2/G1 must record
before the Phase 2 PLAN.md is written. This plan deliberately leaves U05's
object-vs-waves shape and U06's detector composition as the two shapes the
PLAN.md will take after that discuss; an implementer who builds either side
before the ruling is a review blocker (N5 O-11/O-12 return paths).

## 8. Return path

1. This doc is the node's only output (plus the task result to A01/Main).
   No code, no tracker write, no gate/formatter/test run, no ADR or contract
   file was created by this node; every command in §§3/6 is an
   execution-time instruction to the milestone, not a run performed here.
2. **Return to:** A01 (orchestrator) / Main for planning graph
   `ut-2176909abe`. §3 is the milestone's wave/DAG dispatch sheet, §4 its
   correlation-resolution order, §5 its per-phase gate sheet, §6 its
   verification matrix, and §7 its discuss agenda (Phase 2 first).
3. **Program start condition (unchanged):** a new milestone **after v2.4**
   (R1, gated on OC-8/O-01 evidence), opened under a drafted correlation
   (R4), read-only routes Rust-first where registered (R2), changes over
   **50 lines / 3 files** hard-routing (R3), thresholds as config defaults
   until discuss locks them (§1). First action of the milestone is W0
   (U00 schema freeze); its second is the Phase 2 discuss agenda pre-read
   (OC-1/OC-2), because W2's PLAN.md cannot be written without it.
4. **Blocked/unknown handling:** a unit whose acceptance needs a §7 item
   returns BLOCKED naming that item (e.g. `needs: OC-2`) rather than
   asserting the unverified fact or adopting an unruled side. U20 refusal
   and missing external predecessors (U25/U39) are designed outcomes with
   fallbacks (§§3–4), not program failures. L3 items (OC-5, unfreezes,
   v2 bumps, polarity changes, >20 % scope changes) stop as
   `BLOCKED needs=human-approval` with no approval implied by this doc.

## 9. Verify

Verify: RETURN_PATH=docs/design/program-n7-SPE42221.md; waves W0–W11 in §3
with per-unit files owned / exact change / hard deps / verification; GSD
gates G1–G6 per phase in §5 (one PLAN.md, discuss locks, plan-checker,
verify-work UAT, SUMMARY with measured rate/engine/build/coverage/chaos +
not-done list); correlation resolution C0–C5 in §4; open conflicts OC-1…
OC-8 in §7 with the Workpool-object conflict (OC-1) and stall-mechanism
composition (OC-2) flagged as Phase 2 discuss decisions and picked nowhere;
program frame in §§1/8 (new milestone after v2.4, Rust-first read-only,
thresholds as config defaults until discuss locks). Checks run by this
node: none — gates/formatters/tests skipped by assignment; all commands in
§§3/6 are execution-time evidence for the milestone (N6 §8.1: an unrun
check is reported as unrun, not as a pass).

## 10. Traceability

| Requirement | Where satisfied | Downstream consumer |
|---|---|---|
| US-42221-1 / AC-42221-1 | §3 W0–W11 unit tables (files owned, exact change, hard deps, verification per unit; disjointness rule §2.1) | Milestone planner / A01 dispatch |
| AC-42221-2 | §2.2 hard-edges rule; §3 wave order on N2 §4; §4 C0–C5 | Wave scheduling; graph intake at U38 consumes the same wave order |
| AC-42221-3 | §5 G1–G6 (one PLAN.md, discuss locks, plan-checker, verify-work UAT, SUMMARY numbers + not-done list); §6 V1–V8 | Phase owners; A08/A09 at gates, A10 on HG3/HG4/HG8, A13 on rate/engine/build/coverage/chaos numbers |
| AC-42221-4 | §7 OC-1 (Workpool object vs anonymous waves) and OC-2 (stall composition) as Phase 2 discuss decisions; §3 W2 gate note | A01/human at W2/G1; A03/A07 on OC-4 |
| AC-42221-5 | §8 return path; header contract; §9 Verify line | A01/Main; new milestone after v2.4 |
| Assignment checks enumerated (semaphore/lease/registry contention; engine-telemetry/intake/conformance/chaos; tsc; stall/rotation/digest/reachability/double-plan; low-disk config-override demo; reaper mtime; coverage-floors CI + nightly chaos/soak) | §3 per-unit verification cells; consolidated §6 V1–V7 | A05/A06 implement, A08 owns contention/chaos/soak evidence, A09 reviews |
