# Program N4 — Compare Phases 2–5 mechanisms (SPE-42217)

Ref: https://linear.app/swcstudio/issue/SPE-42217 · Refs SPE-42215 (N1)
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 2, node n4 (A03 ARCH)
Contract: one new doc only (`docs/design/program-n4-SPE42217.md`); no implementation, no
tracker writes; gates/formatters/tests skipped by assignment.

Target reads (the only repo evidence for “verified” below): `docs/design/program-n1-SPE42215.md`
(N1), `swarm/engine_select.py`, `swarm/_native.pyi`, and the responsibilities of
`crates/gsd-governor`, `crates/gsd-sched-core`, `crates/gsd-state` (module docs, public
responsibility surfaces and decision logic — not a full audit of those crates). Every claim
not evidenced there is marked **unknown/proposed** and is not asserted as repo fact. The
“2026-12-01 fixture” in §3 is a fixture this doc *specifies* for the follow-on milestone,
not a fixture file found in the target reads.

## 0. Story and acceptance criteria

- **US-42217-1** — As a program reviewer I want the Phase 2–5 mechanism choices compared on
  repo evidence so the post-v2.4 milestone implements one recommended mechanism per problem,
  not two competing ones.
- **AC-42217-1** — Given a mechanism pair in §2–§9 When the comparison is read Then each has
  a comparison table, one recommendation, its main tradeoff, and the deciding measurement
  that would reverse it.
- **AC-42217-2** — Given a claim about current code When it is used as evidence Then it cites
  a target read; unevidenced options (e.g. sccache) are labelled proposed/unknown.
- **AC-42217-3** — Given this node is design-only When it completes Then the return path (§11)
  names the new milestone after v2.4 and no code or tracker write has occurred.

Inherited settled rulings from N1 §1 (binding, not relitigated): **R1** program executes as a
new milestone after v2.4; **R2 (q2)** Rust-first *read-only* route — read-only routes prefer
the Rust engine when a route is registered and the binary is available, writes keep
never-run-twice semantics; **R3** hard-route default 50 lines / 3 files; **R4** correlation
draft (q3) before dispatch.

## 1. Responsibility map (who owns what today)

| Concern | Owner in target reads | Boundary evidence |
|---|---|---|
| Budget / rate / concurrency refusal (tokens, wall, tool calls, cost) | `gsd-governor` (`GovernorConfig`, `reserve_budget*`) | `swarm/_native.pyi:149-182` (`Governor`); `crates/gsd-governor/src/lib.rs:64-98` |
| Host-health **measurement** (disk free, swap, load/core, freeze-guard file) | `gsd-governor::host_health` — “It only **measures**” | `crates/gsd-governor/src/host_health.rs:1-14` |
| Host-health **admission decision**, selection, waves, stall, claims, AIMD, drain | `gsd-sched-core` — std-only decision core; “never touches the Task Store, telemetry, leases or sessions: all of that is a port” | `crates/gsd-sched-core/src/lib.rs:1-6`; `admission.rs:1-9` (“This module **decides**, and it is the only place that does”) |
| Session state, checkpoints/events backend, worktree registry + reaper report surface | `gsd-state` | `crates/gsd-state/src/lib.rs:1-11,31-35,151-163` |
| Engine choice Python↔Rust binary, binary identity pin, read fallback / write outcome table | Python selector (host side) | `swarm/engine_select.py:1-34,407-438` |
| Native scheduler/chat primitives actually callable from Python today | PyO3 `swarm._native` (mandatory, fail-closed per N1 C7) | `swarm/_native.pyi:50-97,111-262` |

Consequence used throughout: mechanisms that *measure* belong with the governor or the host;
mechanisms that *decide* belong in `gsd-sched-core`; mechanisms that *record* belong in
`gsd-state` or the Python host. A recommendation that crosses this map needs an explicit
port, not a new dependency from the std-only core (`gsd-sched-core/src/lib.rs:1-6` takes the
plain snapshot shape “mirrored field for field”, `host_health.rs:7-9`).

## 2. Workpool object vs anonymous waves

Evidence: “workpool” is prose-only in the codebase (N1 §2 C11) — no tool, registry entry,
module or type. Two real, different things exist instead: (a) the sched-core `Planner` emits
anonymous waves — `Wave::Batch(Vec<NodeId>)`, `Done`, `Cancelled` — with only aggregate
counts (`Aggregate {total, emitted, cancelled, pending, waves, max_wave_width}`), the host
runs them, cancellation is a shared sticky token checked between waves
(`crates/gsd-sched-core/src/graph/schedule.rs:6-16,57-97`); (b) the PyO3 `ChatPool` is a
named pool object with threads, dedupe, tickets and shutdown reports, but it is a
chat-thread pool that “does not reach the scheduler, so it takes no lease”
(`swarm/_native.pyi:192-252`).

| Axis | Workpool object (named pool, per-pool lifecycle) | Anonymous waves (current `Planner`) |
|---|---|---|
| Identity / addressability | Pool id; waves/messages individually cancellable, deduped (`ChatPool.submit → already_accepted`) | No wave identity; only per-node `NodeOutcome` + counts |
| State & ownership | Pool owns queues/workers; must define lease, claim, shutdown semantics | Stateless decision core; host owns execution, claims, leases via ports |
| Cancellation | Per-thread/per-message (`cancel_message`, `cancel_thread`) | Whole-run cooperative token between waves only |
| Fit to scheduler | Poor today: existing pool object explicitly does not reach the scheduler or leases | Exact fit: bounded by `max_parallel`, deterministic `(priority, NodeId)` order, re-runnable |
| Cost | New scheduler-facing object = new lifecycle, failure and accounting surface | Cannot answer “cancel/retry wave 3” or attribute cost per wave |

**Recommendation: anonymous waves for task scheduling; do not build a Workpool object.**
Keep `ChatPool` for chat threads only. If per-wave addressability is later needed, add a
thin `WaveId` (correlation + wave index) to `Wave::Batch` and `Aggregate` — an identifier,
not a pool object with its own workers.
Tradeoff: no per-wave cancel/retry handle and no per-wave cost attribution.
**Deciding measurement:** in the first milestone month, count operator actions that needed
to address one wave (cancel/replay/audit it) and could not; if ≥1 such action per week, or
if per-wave cost attribution is required by A13, revisit with the `WaveId` increment first.

## 3. Stall rule: 2026-12-01 fixture vs healthy negative

Evidence: the Rust loop distinguishes four idle outcomes, not one “stall”
(`crates/gsd-sched-core/src/runtime.rs:17-20,621-635`): ready = 0 → `NothingReady`;
earliest retry backoff pending → sleep; ready tasks waiting on leases → `LeaseWait`;
otherwise `Idle::Retry`, and `internal_failure_limit` **consecutive** such passes →
`Stalled` (`runtime.rs:374-385`). Default limit is 3 (`ports.rs:485-487`,
`RunConfig::internal_failure_limit`), typed end states are `StopReason::{Closed,
NothingReady, LeaseWait, Stalled, Cancelled}` (`ports.rs:397-427`).

Proposed fixture pair, to be frozen on 2026-12-01 in the follow-on milestone (design
fixture specified here; not a repo file in the target reads):

| Fixture | Pass state (per pass) | Expected result |
|---|---|---|
| **Stall-positive** | ready > 0, in-flight = 0, no backoff wake, no lease-wait lines, pass dispatches 0, repeated ≥ `internal_failure_limit` (3) consecutive passes | `StopReason::Stalled` exactly at pass 3; facade logs `stalled: ready tasks could not be dispatched` |
| **Healthy negative A** | ready = 0, in-flight = 0 | `NothingReady` on pass 1 — never counted toward stall |
| **Healthy negative B** | ready > 0 but earliest `retry_after` in future | Sleep until wake — never counted toward stall |
| **Healthy negative C** | ready > 0, all waiting on leases | `LeaseWait` on pass 1 — never counted toward stall |
| **Healthy negative D** | 2 `Idle::Retry` passes, then a dispatch | Counter resets (non-consecutive); no stall |

| Axis | Single generic “no progress ⇒ stalled” rule | Typed rule (current: consecutive `Idle::Retry` ≥ limit) |
|---|---|---|
| False stalls | Fires on backoff, lease-wait and empty-ready hosts | Each healthy cause has its own exit; counter is consecutive-only |
| Diagnosis | One label; operator must re-derive the cause | `stopped` value + waiting lines carry the cause |
| Detection latency | 1 pass (but wrong) | `limit` passes (default 3) |
| Tuning surface | None | One config number, at least 1, validated |

**Recommendation: keep the typed rule; freeze the fixture pair above as its contract.**
Do not collapse `NothingReady`/`LeaseWait`/backoff-sleep into `Stalled`, and do not lower
the default limit to 1.
Tradeoff: a genuinely wedged ready task is declared stalled only after 3 idle passes.
**Deciding measurement:** false-stall rate on healthy-negative replays (must be 0) and
wall-time from first `Idle::Retry` pass to `Stalled` declaration; if detection latency —
not false positives — is the operational pain, tune `internal_failure_limit` or the pass
cadence, never the typing.

## 4. Events growth: rotation+digest vs engine telemetry+pin+shadow (q2)

Evidence: `.swarm/events.jsonl` is 132.7 MB / 304,210 lines with no rotation logic found in
the target reads and only a 256 KB tail-read in telemetry (N1 §2 C10, NFR-42215-P1).
Separately, the engine route already has a **pin**: a child holding a signing key starts
the Rust binary only when its sha256 equals `GSD_ENGINE_BIN_SHA256`, else E-POLICY on an
explicit `rust` call / Python answers on a default call (`swarm/engine_select.py:11-13,
150-173`); read answers fall back to Python on `RUST_FALLBACK_CODES` and are recorded
before printing (`engine_select.py:14-15,227-280`), which is exactly the seam a *shadow*
comparison (run Rust read-only route, compare with Python answer, keep Python canonical)
needs under R2.

| Axis | Rotation + digest (file mechanism) | Engine telemetry + pin + shadow (route mechanism) |
|---|---|---|
| Problem solved | Bounds the 132.7 MB unbounded append-only log; retention | Proves the Rust read route answers identically before it is preferred |
| Integrity | Per-segment sha256 manifest; a truncated/corrupt segment is detectable | Binary pin (exists today); reply digest comparison per shadowed call |
| Effect on growth | Direct: size-capped segments, oldest dropped by retention rule | None: telemetry *adds* records unless rotation also exists |
| Risk | Rotation must be atomic with the writer and not break tail-readers | Shadow doubles read cost on shadowed routes; divergence needs a typed verdict |
| Owner fit | Host/state side (`gsd-state` event backend is the Rust analogue, `gsd-state/src/lib.rs:143-149`) | `engine_select` (exists) + telemetry host port; sched-core stays telemetry-free by design |

**Recommendation: adopt both, sequenced — rotation+digest first as the mechanism for
`events.jsonl`; pin (already specified) + shadow as the adoption mechanism for Rust-first
read-only routes. Neither substitutes for the other.** Shadow runs only on registered
read-only routes, Python stays canonical on any divergence or fallback code, and a route
leaves shadow only after the divergence budget in the deciding measurement is met.
Tradeoff: two mechanisms to operate; shadow temporarily doubles read-route cost.
**Deciding measurement:** (rotation) segment digest-verify failures = 0 and events-dir size
stays under the retention cap for 30 days; (shadow) per-route reply divergence rate —
promote a route out of shadow at < 0.1 % divergent replies over ≥ 1,000 shadowed calls,
with zero divergences on verdict-bearing fields; any verdict-field divergence keeps the
route Python-canonical regardless of rate.

## 5. Reachability map

Evidence: validation already computes reachability — entries are `graph.roots` when given,
else the dep-less nodes; the reachable set is walked over dependents, and a *required* node
outside it is a typed refusal `ValidationError::UnreachableRequired`
(`crates/gsd-sched-core/src/graph/validation.rs:5-10,97-99,240-266`). Checks run in a fixed
order and only the first failure is returned (`validation.rs:5-10`), so today the caller
learns about one unreachable node at a time and gets no map artifact.

| Axis | Refusal-only (current `validate`) | Emitted reachability map (+ refusal) |
|---|---|---|
| Output | First `UnreachableRequired` error only | Per-node: entry set used, reachable?, required?, path from an entry |
| Debugging fan-in/fan-out | Re-run per fixed node | Whole unreachable set and its entry gap in one artifact |
| Non-required unreachable nodes | Silently ignored (they simply never emit) | Visible as warning rows; still not a refusal |
| Determinism | Sorted-id iteration, input-order independent | Same traversal; map sorted by `NodeId` |
| Cost | Zero artifact to store/version | One derived artifact per graph submission to pin with the graph digest |

**Recommendation: keep the typed refusal for required nodes, and emit a reachability map
as a derived artifact of the same traversal** (entry set, reachable set, unreachable
required = refusal rows, unreachable optional = warning rows). Do not make optional
unreachable nodes an error, and do not add a second traversal to produce the map.
Tradeoff: an extra artifact to version alongside the graph; stale maps must be invalidated
by the graph digest, never edited.
**Deciding measurement:** pre-dispatch defects caught — graphs refused for
`UnreachableRequired` per month and median time-to-diagnosis with vs without the map; if
refusals stay at zero for a full milestone, demote the map to on-demand (same traversal,
printed by the status route) rather than a stored artifact.

## 6. `orch_plan`: idempotent-return vs typed refusal

Evidence: the historical raw leak (`IntegrityError: UNIQUE constraint failed:
tasks.task_id` escaping as E-INTERNAL) is not current behaviour — current code catches
`sqlite3.IntegrityError` and re-raises a typed `SwarmError(E-CONTRACT, “prefix … already in
use; pass a new --prefix”)`, and plan re-runs reuse-or-refuse before creating (N1 §2 C12,
citing `scripts/orch_plan.py:438-456,481-482`; that file is outside this node's target
reads, so this rests on N1's citation). The write-side engine rule points the same way: a
write is never run twice, and doubtful outcomes get a typed refusal rather than a silent
replay (`swarm/engine_select.py:15-17,309-330`).

| Axis | Idempotent-return (replay returns the existing plan) | Typed refusal (current reuse-or-refuse) |
|---|---|---|
| Same prefix, same payload | Returns existing plan; caller proceeds | Refuses (or reuses, per current pre-check) — caller must fetch explicitly |
| Same prefix, **different** payload | Dangerous: silently returns a plan the caller did not ask for | Correct: `E-CONTRACT` naming the prefix collision |
| Crash/retry ergonomics | Best: retry is always safe | Caller must distinguish “already done, fetch it” from real conflicts |
| Auditability | Replay is invisible unless the return is marked as a replay | Every collision is a typed, loggable event |

**Recommendation: typed refusal as the default, with one narrow idempotent-return: return
the existing plan only when the stored plan's payload digest equals the replayed
payload's digest, and mark that reply as a replay (same plan id, `replayed: true`). Any
digest mismatch is the current `E-CONTRACT` refusal.** Never idempotent-return on prefix
match alone.
Tradeoff: the host must store a payload digest per plan prefix (new recorded field), and
callers must handle the marked replay.
**Deciding measurement:** replay traffic in the first month — fraction of prefix collisions
that are exact-digest replays (safe retries) vs mismatches (real conflicts). If exact
replays are < 1 % of collisions, drop the digest-return branch and keep pure typed refusal.

## 7. Host probe placement: governor (measure) vs sched-core (decide)

Evidence: the split already exists and is documented on both sides. The governor probe
measures root-disk free, swap, 1-minute load vs cores and the freeze-guard file, with
defaults 10 GiB critical / 20 GiB warn
(`crates/gsd-governor/src/host_health.rs:1-35`). The sched-core admission gate is “the only
place that decides”: below critical (default 10 GiB) no build work; below warn (default
20 GiB) only non-build work and parallelism halved; swap active **and** load > core count
queues everything; freeze-guard held refuses builds like disk-critical
(`crates/gsd-sched-core/src/admission.rs:9-17`). Refusals stay `QUEUED` with a
`host-health:*` reason embedding the measured numbers, consume no slot, call no port, and
need no recovery step — the next pass re-evaluates a fresh snapshot (`admission.rs:19-30`).
Both crates declare the thresholds (duplicated 10/20 GiB constants,
`host_health.rs:23-30` and `admission.rs:43-50`), and both now delegate the at-the-line
comparison to one helper: bands trip at **or below** the threshold
(`admission.rs:101-134`), with the throttle divisor 2 at/below warn (`admission.rs:268-290`).

| Axis | Probe in governor, decision in sched-core (current) | Probe + decision both in sched-core | Probe + decision both in governor |
|---|---|---|---|
| Crate rules | Kept: sched-core stays std-only, takes a mirrored plain snapshot | Broken: core would do `/proc`, `df`, file I/O | Governor would own scheduling policy, not just capacity |
| Testability | Fixture text in, snapshot out; decision is a pure function of snapshot + config | Host-dependent tests in the decision core | Pure decision tests impossible without the probe |
| Threshold drift | Real risk: two copies of 10/20 GiB (mitigated: config, never constants, + shared band helper) | One copy | One copy, wrong owner |
| Refusal quality | Reason embeds measured numbers from the snapshot | Same, if snapshot retained | Governor refusals today are budget-shaped, not queue-shaped |

**Recommendation: keep the current split — governor measures, sched-core decides — and
treat the duplicated thresholds as config with one canonical source.** At implementation
time the milestone must pick which crate's config is canonical and have the other receive
it through the snapshot/config hand-off, keeping the `<=` band helper as the single
comparison. Do not move the probe into the std-only core.
Tradeoff: a mirrored snapshot type maintained field-for-field across two crates.
**Deciding measurement:** parity fixtures — the same fixture text (meminfo/loadavg/df)
must yield the same band and the same refusal class on both sides; any parity failure, or
a threshold changed in one crate only, is the trigger to collapse the config to one source
(not to move the probe).

## 8. Worktree reaper: dry-run-first

Evidence: the reaper in `gsd-state` is report-only by construction — `DRY_RUN_ONLY = true`,
“there is intentionally NO filesystem-deletion path in this module”, and the deletion
follow-up (`git worktree remove --force` + `git worktree prune`, re-verify every gate at
removal time, **owner HITL approval per entry, never batched silently**) is documented but
not implemented (`crates/gsd-state/src/worktree_registry.rs:17-46`). Classification gates:
tracked-dirty, neither-merged-nor-pushed, live cwd inside, running build, idle ≤ 7 days
(`IDLE_THRESHOLD_SECS`, `worktree_registry.rs:25,286-345`); untracked scratch is listed,
never a hold on its own; partial size sums are flagged with their error count
(`worktree_registry.rs:329-335`). The report lands on the state status surface plus the
event hook (`crates/gsd-state/src/lib.rs:156-163,200-203`).

| Axis | Dry-run-first (current) | Immediate deletion of `Eligible` | Deletion behind one batch approval |
|---|---|---|---|
| Irreversible-loss risk | Zero: no deletion path exists | Highest: stale report = permission | Medium: batch hides per-entry staleness |
| Signal quality | Report ages visibly; eligible set/bytes are measurable before any risk | No baseline to judge precision against | Baseline exists, approval granularity wrong |
| Operational cost | Registry + probes must be kept truthful with no payoff yet | Lowest bookkeeping | Middle |
| Gate freshness | Follow-up already requires re-verification at removal time | Temptation to trust the old report | Same requirement, weaker per-entry check |

**Recommendation: dry-run-first, unchanged. The deletion follow-up ships only as the
documented `reap_eligible`: `Eligible`-only, every gate re-verified at removal time, owner
HITL per entry (`q1 approve-each`).** No auto-delete on report age, no batch approval.
Tradeoff: disk is reclaimed late; eligible worktrees accumulate until the HITL step exists.
**Deciding measurement:** dry-run precision over ≥ 4 weekly reports — entries that stayed
`Eligible` across consecutive reports and whose re-verified gates still passed at spot
check; if precision is < 100 % on any gate (dirty/merged/pushed/cwd/build/idle), that gate's
probe is fixed before deletion is even proposed.

## 9. Build candidates: shared target vs sccache vs quota+LRU

Evidence in target reads: disk is the binding constraint (10 GiB freeze / 20 GiB warn
bands, §7); the P3 build ceiling already adds “an LRU eviction *advisory* + halved
parallelism” at warn, with its refuse path behind `EnforcementMode::WarnOnly` (off)
(`crates/gsd-sched-core/src/admission.rs:252-255`). **sccache and any shared-target
configuration are not evidenced in the target reads — unknown/proposed**, evaluated here
as candidates only.

Candidate definitions (proposed, for the milestone): **shared target** = one canonical
`CARGO_TARGET_DIR` per repo/host shared by all worktrees; **sccache** = compiler cache in
front of per-worktree targets; **quota+LRU** = a byte quota over the build-artifact store
with LRU eviction advisory at warn and refusal only at the existing critical band.

| Axis | Shared target | sccache | Quota + LRU (over either store) |
|---|---|---|---|
| Cold build (empty store) | No gain; full compile, one store written | No gain (cache miss ≈ compile + hash/store cost) | No gain; quota only bounds the damage |
| Warm build (new worktree, store intact) | Largest gain: artifacts reused in place, no copy | Gain ∝ hit rate; per-worktree targets still written on miss | Neutral to build time; prevents warm store eating the disk |
| Hit-rate meaning | “Hit” = artifact already present & fresh (fingerprint) — not directly counted | Directly counted: hits / compilations, the cleanest signal | Not a hit mechanism; eviction count/bytes is its signal |
| Disk ceiling behaviour | Worst: unbounded shared growth accelerates 20→10 GiB band crossing | Cache size is separately capped by sccache config | Best: accounted bytes capped; eviction advisory at warn, existing critical refusal unchanged |
| Concurrency | Cargo file-lock serialises some steps across worktrees; corruption blast radius = all worktrees | Isolated targets; cache is append-mostly shared | Depends on underlying store |
| Failure mode | One poisoned target dir hurts every worktree | Cache poisoning / stale artifacts need digest hygiene | Evicting a hot artifact turns warm builds cold |

**No-double-counting rule (applies whichever candidate wins):** accounted bytes are the
size of the *union* of physical stores, counted once per canonical path. A sccache cache
directory nested inside the shared target (or vice versa) is counted once, under its
canonical path; the same bytes must never be summed as both “target size” and “cache
size”, hardlinked/symlinked duplicates are counted at their canonical target only, and
the ceiling/admission inputs consume exactly one accounted-bytes number per store. The
warn/critical bands keep reading *free* bytes from the probe (§7) — quota accounting is
an eviction input, never a second free-space truth.

**Recommendation: quota+LRU over a shared target as the default candidate; sccache only
as a measured challenger.** Rationale: the evidenced pain is disk bands and freeze, not
compile CPU; shared target gives the warm gain with one store to account, and quota+LRU
is the only candidate that respects the ceiling. sccache is adopted only if the deciding
measurement shows cross-worktree recompilation dominating *and* a warm hit rate that a
shared target cannot match (e.g. across hosts/clean stores).
Tradeoff: shared-target lock contention and single blast radius; LRU can evict hot
artifacts if the quota is set from stale sizes (partial sums must carry their error
count, as in §8).
**Deciding measurement:** per candidate over the same build matrix — cold wall-time, warm
wall-time (new worktree), sccache hit rate where applicable, accounted bytes by the
no-double-counting rule, and free-band crossings per week. Adopt sccache over shared
target only if warm wall-time improves ≥ 25 % at a sustained hit rate ≥ 40 % without
increasing accounted bytes; shrink the quota if evictions of artifacts rebuilt within
24 h exceed 5 % of evicted bytes.

## 10. Consolidated recommendations and NFRs

| # | Mechanism | Recommendation | Section |
|---|---|---|---|
| M1 | Execution pool | Anonymous waves; no Workpool object; optional `WaveId` later | §2 |
| M2 | Stall | Typed consecutive-`Idle::Retry` rule (default limit 3) + frozen fixture pair | §3 |
| M3 | Events / engine trust | Rotation+digest first; binary pin (exists) + shadow for Rust-first read routes | §4 |
| M4 | Reachability | Keep required-node refusal; emit map from the same traversal | §5 |
| M5 | `orch_plan` replay | Typed refusal; idempotent-return only on exact payload-digest match, marked as replay | §6 |
| M6 | Host probe | Governor measures, sched-core decides; one canonical threshold config | §7 |
| M7 | Worktree reaper | Dry-run-first; deletion only as documented per-entry HITL follow-up | §8 |
| M8 | Build store | Quota+LRU over shared target; sccache as measured challenger; union accounting | §9 |

| ID | Kind | Target | Verified by |
|---|---|---|---|
| NFR-42217-P1 | perf | Events directory stays under its retention cap; rotation overhead < 5 % of writer wall-time (§4) | 30-day size + digest-verify log (A13) |
| NFR-42217-R1 | reliability | Healthy-negative fixtures A–D never yield `Stalled`; stall-positive yields it at exactly `internal_failure_limit` passes (§3) | Fixture replay at milestone intake (A08) |
| NFR-42217-R2 | reliability | No deletion path exists until the per-entry HITL follow-up is separately approved (§8) | Code review of the follow-up change (A09) |
| NFR-42217-S1 | security | No new key handling: binary pin stays `GSD_ENGINE_BIN_SHA256`-only; shadow never runs write routes (§4) | A10 review of the shadow change |
| NFR-42217-C1 | compliance | Accounted build bytes counted once per canonical path; quota and free-space bands never double-truth (§9) | Accounting report vs `df` free bytes (A13) |

Unknowns (not asserted; evidence that would settle each): (1) sccache presence/config and
any existing shared-target setup on build hosts — host inventory at milestone start;
(2) `scripts/orch_plan.py` current text beyond N1's citation — direct read before M5 is
implemented; (3) whether any Rust read route is registered today (per-script, N1 C6) —
route inventory before shadow is enabled; (4) external rotation of `events.jsonl`
(logrotate/systemd, N1 §4 item 7) — host check before rotation is designed; (5) the
canonical owner of the duplicated 10/20 GiB threshold config (M6) — A07/A03 arbitration
in one cycle, else the config stays duplicated with parity fixtures as the guard.

## 11. Return path

1. This doc is the node's only output (plus the task result to A01/Main). No code, no
   tracker write, no gate run.
2. **Return to:** A01 (orchestrator) / Main for planning graph `ut-2176909abe`. Downstream
   Wave-3+ nodes consume §10 M1–M8 as the decided mechanism set and §10 unknowns as their
   evidence backlog; N1 §1 rulings R1–R4 remain binding.
3. **Program start condition:** the program executes as a new milestone **after v2.4**
   (R1), opened under a drafted correlation (R4), read-only routes Rust-first where
   registered (R2), any change over the **50-line / 3-file** default hard-routing to the
   full milestone path (R3). Every M1–M8 implementation change is therefore a milestone
   change, not a follow-up patch from this graph.
4. **First actions of that milestone (owners, not this node):** freeze the §3 fixture pair
   (A08); inventory routes, build hosts and external log rotation (§10 unknowns 1, 3, 4 —
   A02/A13); read `scripts/orch_plan.py` directly before touching M5 (A05); arbitrate the
   canonical disk-threshold config (A03/A07).
5. **Blocked/unknown handling:** if any §10 unknown blocks a downstream node's acceptance,
   that node returns BLOCKED naming the unknown's number, rather than asserting it.

## 12. Traceability

| Requirement | Source evidence | Downstream consumer |
|---|---|---|
| US-42217-1 / AC-42217-1 | §2–§9 tables, each with recommendation + deciding measurement | Wave-3+ program nodes via A01 |
| AC-42217-2 | §1 responsibility map; citations in each section; unknowns in §10 | Milestone intake re-verification (A02) |
| AC-42217-3 | §11, N1 §1 R1 | New milestone after v2.4 (A01 planning) |
| NFR-42217-P1/R1/R2/S1/C1 | §4 / §3 / §8 / §4 / §9 | A13 / A08 / A09 / A10 / A13 at milestone start |
