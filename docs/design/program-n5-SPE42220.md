# Program N5 — Surface missing ambiguities, settled vs open register (SPE-42220)

Refs: SPE-42220 · Upstream: SPE-42215 (N1, `docs/design/program-n1-SPE42215.md`),
SPE-42216 (N2, `docs/design/program-n2-SPE42216.md`),
SPE-42218 (N3, `docs/design/program-n3-SPE42218.md`),
SPE-42217 (N4, `docs/design/program-n4-SPE42217.md`)
Ref: https://linear.app/swcstudio/issue/SPE-42220
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 3, node n5 (A02 REQ)
Contract: one new doc only (`docs/design/program-n5-SPE42220.md`), no implementation,
no tracker writes; gates/formatters/tests skipped by assignment. Program execution:
**a new milestone after v2.4** (N1 §1 R1, N2 §1 R1). This node registers
ambiguities; it does not resolve evidence that does not yet exist.

Target reads (the only evidence for "verified" below): N1, N2, N3, N4 as listed
above. Assignment-supplied rulings (the discuss-locked defaults in §2, q1–q3) are
**decisions**, not repo findings, and are labelled as such. Every fact not
evidenced by the target reads or the assignment is **unknown** (§3), asserted
nowhere else in this doc.

## 0. Story and acceptance criteria

- **US-42220-1** — As A01/the milestone planner I want every remaining program
  ambiguity in one register split settled vs open, so the post-v2.4 milestone
  never re-derives a settled value and never guesses an open one.
- **AC-42220-1** — Given an item in §2 When it is read Then it is marked settled,
  carries its adopted value and source, a gate type (`evidence` or `decision`),
  a pass condition, and a return path on failure.
- **AC-42220-2** — Given an item in §3 When it is read Then it is marked
  **unknown**, carries the evidence or decision that would close it, a gate
  type, a pass condition, and a return path; no §3 item is asserted as fact
  anywhere in §§2, 4–8.
- **AC-42220-3** — Given this node is design-only When it completes Then the
  return path (§9) names the new milestone after v2.4, A01/Main as receiver,
  and records that no implementation or tracker write occurred.

Gate types used throughout:

| Gate type | Meaning | Pass evidence |
|---|---|---|
| `evidence` | Closed by a measured/observed artifact produced by a named unit or read. Cannot be closed by assertion or vote. | The artifact itself (report, fixture replay, measurement table, digest, suite output) cited by id/digest. |
| `decision` | Closed by an authorised human/A01 ruling recorded as a decision. Cannot be closed by measurement alone. | The recorded ruling (who, when, what value) in the milestone record; `approved_by` is null until then. |

Some items need both; the register names the **primary** gate and notes the
secondary one. A `decision` item with no recorded ruling is open, whatever a
design doc recommends; a recommendation in N2–N4 is not a ruling.

## 1. How this register was built

1. N1 §4 (11 unknowns), N2 §6 (14 unknowns), N3 §8 (5 unknowns), N4 §10
   (5 unknowns) were pooled and de-duplicated; items the assignment now
   settles were moved to §2 with the adopted value.
2. Cross-doc disagreements found while pooling (Workpool object, stall
   mechanism, shadow divergence criterion, retention, reaper approval
   granularity) are not silently resolved: they appear in §3 as open
   conflict items (O-11…O-15) with both positions cited.
3. "Discuss-locked" is read strictly: the brief used it for values a
   discussion was supposed to lock. Where the assignment supplies the locked
   value, §2 records it as adopted; where it does not, the item stays in §3.

## 2. Settled register (do not relitigate)

| ID | Item | Settled value | Source | Gate | Pass condition | Return path on failure |
|---|---|---|---|---|---|---|
| S-01 | Crate count | **22 workspace members** (`Cargo.toml` members list); 25 crate directories on disk, 2 excluded (`gsd-ipc`, `gsd-cli`) | N1 §2 C8 (corrected → resolved; `Cargo.toml:3-28` + supplied `cargo metadata`) | evidence | Milestone intake re-count equals 22 members; any drift is reported as a new count, not edited into this row | BLOCKED to A01 naming S-01; re-verify per N1 NFR-42215-R1 before any crate-scoped unit is claimed |
| S-02 | Hard-route threshold (q1) | **50 lines / 3 files**; strictly above either bound hard-routes to the full milestone path, at/below soft-routes | Assignment (q1 settled); N1 §1 R3, N2 §1 R3, N3 §1 R2 + §6.1 boundary semantics, N4 §1 R3 | decision (adopted) + evidence (boundary tests at execution) | N3 T5 boundary cases pass: 3 files/50 lines soft, 4 files/51 lines hard, no-signal soft | Below-threshold misroute returns to the Phase 1 unit (N2 U02, N3 §6) as a rework finding; threshold value itself does not reopen without a new human ruling |
| S-03 | Stall default | **10 min** configurable threshold adopted (brief suggestion in N2 U06 promoted to default by assignment) | Assignment; N2 §3 U06 | decision (adopted) + evidence | Stall verdict fires only when the pass condition of the mechanism chosen under O-12 holds sustained beyond 10 min; healthy negatives never fire (N4 §3) | Tuning changes are milestone config changes recorded with measured false-stall/latency data (N4 §3 deciding measurement); mechanism dispute goes to O-12, not to implementers |
| S-04 | Host warn threshold | **20 GiB** free-disk warn band (non-build only + halved concurrency); companion critical band 10 GiB (admit nothing that builds; build ceiling trips before it) | Assignment (warn 20 GiB); N4 §7 (both bands evidenced `host_health.rs`/`admission.rs`), N2 §3 U14 | evidence | Parity fixtures: same fixture text yields the same band/refusal class on governor and sched-core sides (N4 §7) | Parity failure returns to O-14 (canonical config owner); thresholds are config, never edited as constants in one crate only |
| S-05 | Shadow window | **7 days** per read-only route in shadow (both engines answer, outputs diffed, divergences evented; Python canonical) | Assignment; mechanism N2 §3 U11, N4 §4 | decision (adopted duration) + evidence | 7 days elapsed **and** the divergence criterion of O-13 met; writes never shadowed (N4 NFR-42217-S1) | Route stays Python-canonical; promotion failure is a per-route record in the Phase 2 SUMMARY (N2 U11: an empty promoted list is legitimate with reasons) |
| S-06 | Rework escalation threshold | **3** repeated identical failures escalate via `shared_escalate`/`swarm-escalation-takeover` | Assignment; brief suggestion in N2 §3 U33 promoted to default | decision (adopted) + evidence | Attempt history shows loops 1–2 as rework, the 3rd identical failure as an escalation record (N2 U33) | Escalation is the designed outcome, not a program failure; threshold change needs a new ruling plus attempt-history data |
| S-07 | Soak | **2 h, nightly** (CI-nightly, not per-PR), synthetic pool + fixture workload | Assignment; N2 §3 U37, N2 NFR-42216-Q1 | evidence | Soak report asserts end invariants: no leaked leases, no orphaned worktrees (registry-shaped if O-15/U20 refused), verdict counts reconcile with attempt history | Failed invariant returns to the owning unit (lease U31 / registry U17 / gate U32 per N2 §4 edges); soak length changes only by ruling with prior soak data |
| S-08 | Rust-first route (q2) | **Rust-first read-only**: read-only routes prefer the Rust engine when a route is registered and the binary is available; writes keep never-run-twice semantics; Python canonical on fallback/divergence | Assignment (q2 settled by user); N1 §1 R2, N2 §1 R2, N4 §§4, 6 | decision (settled by user) + evidence | Per-route telemetry (`python`/`rust`/`rust-fallback`+reason, N2 U09) shows the preference; missing binary on a default route is a loud `E-DEP` event, silent-fallback count zero | Route inventory gaps return to O-03; any proposal to extend Rust-first to writes is a new L3 decision, BLOCKED `needs=human-approval` |
| S-09 | Correlation draft (q3) | Milestone work is **planned under a drafted correlation before any dispatch**; A01 preflight runs inside the draft before `swarm_plan` | Assignment (q3 settled); N1 §1 R4, N2 §1 R4/S6, N3 §1 R3 + §7 | decision (settled) + evidence | First dispatch of the milestone cites the drafted `correlation_id`; preflight `BLOCKED needs: depth` precedes any `swarm_plan` call on failure (N3 T11) | Missing draft stops dispatch at A01; the *format* of the id is O-06 and never blocks the draft procedure itself (S6 stub, N2 §2) |
| S-10 | Execution frame | Program executes as a **new milestone after v2.4**; this graph is design docs only; first milestone unit is the schema freeze (N2 U00) | N1 §1 R1, N2 §§1, 7, N3 §10, N4 §11 | decision | Milestone is opened after v2.4 under S-09 with S-02 routing; nothing writing S1–S6 schemas is claimed before U00 ratifies them | v2.4 cut-line evidence is O-01; until it exists the milestone does not open and downstream nodes return BLOCKED naming O-01 |
| S-11 | Digest *content* shape | Per-run/per-day digest fields: started / completed / escalated / stalled, effective vs offered parallelism, engine field per route (stub/`unknown` until engine telemetry lands) | N2 §3 U07, §5 NFR-42216-P2; N4 §4 | evidence | A real run's digest names engine usage per route and reconciles with `events.jsonl` for the same window | Shape gaps are additive schema changes under the N2 §2 freeze rule; retention/cap questions are O-05, not shape changes |
| S-12 | Coverage-floors *pattern* | agent-realm coverage-floors pattern: **measure baseline first, floors set at baseline, ratchet upward only with justifying tests**, one floors file across Rust + Python/TS surfaces, enforced on the CI gate leg | N2 §3 U35, NFR-42216-Q1; N4 §10 (pattern referenced, not re-derived) | decision (pattern adopted) + evidence (baseline) | Floors file exists with baseline-derived values; a floor decrease without justifying-test removal is refused in review | Baseline numbers and file path are O-07; a ratchet-down proposal is a decision item for A01/human, never an implementer edit |
| S-13 | DONE_WHEN *standard form* | Every phase's DONE_WHEN is evidence, not prose: (a) prove-it-works artifact/digest ref, (b) test evidence for changed behaviour (command, exit code, counts; behaviour not implementation), (c) recorded deslop pass for code changes — judged at the intake done-gate | N2 §3 U32 (S4/S5), §5 NFR-42216-S1; per-phase instantiation in §7 of this doc | evidence | Each phase SUMMARY cites (a)–(c) per §7; intake gate derives its verdict by the single `shared_verdict` rule (no second rule, N2 R5) | Missing/failing evidence routes through the rework loop (S-06), not around the gate; the separation guard (worker's `swarm-self-verify` ≠ intake gate, N2 U34) is not mergeable to make a phase pass |

## 3. Open register (unknown; not asserted anywhere)

| ID | Item | Why it is unknown | Gate | Pass condition (what closes it) | Return path |
|---|---|---|---|---|---|
| O-01 | v2.4 cut-line | No v2.4 tag/roadmap in target reads (N1 §4 item 3, §1 R1) | evidence | A01's v2.4 completion record (tag + roadmap) cited at milestone opening | Milestone does not open; nodes depending on the opening return BLOCKED `needs: O-01` |
| O-02 | Serialised schema versions for N2 S1–S5 | Beyond verified `swarm.live.v1`/`swarm.tool.v1` they are unassigned (N2 §2, §6 item 2) | evidence | N2 U00 assigns each version from its owning store and records the freeze | Any unit writing S1–S5 before U00 returns BLOCKED `needs: O-02` |
| O-03 | Engine route inventory + `gsd_engine` binary state | Which routes are registered today, which are read-only, and the binary's state in the deployment environment are per-script unknowns (N1 §2 C6, §4 item 8; N2 §6 item 4–5; N4 §10 unknown 3) | evidence | Route inventory artifact from N2 U08/U10 + CI-pinned binary (SHA-256 via `GSD_ENGINE_BIN_SHA256`) | Shadow (S-05) cannot start for an uninventoried route; that route stays Python-canonical |
| O-04 | Lease conformance + tool version | Current code vs `docs/substrate-leases.md` (incl. whether the fail-closed reversal flag exists) unverified; whether the consumer surface forces `swarm.tool.v1`→`v2` undecided (N1 §4 item 10; N2 §6 items 6–7) | evidence, then decision (version bump) | N2 U29 contract doc + U31 conformance suite passing against Swarm's own implementation; U30 records the v1/v2 decision with justification | Ultrathink Phase 3 stays blocked by name (N2 U31); no lease-dependent unit asserts conformance from the doc alone (N1 C13) |
| O-05 | Digest/event **retention** | Direct conflict: N2 U07 specifies rotation (size + daily, compressed) with **keep-everything retention**; N4 §§4, 10 requires the events directory to stay **under a retention cap** (NFR-42217-P1). No cap size or retention period is given by either, and external rotation (logrotate/systemd) is unverified (N1 §4 item 7; N4 §10 unknown 4) | decision (cap/period) + evidence (host check) | A recorded ruling sets cap bytes and/or retention days and reconciles keep-everything vs cap; host check confirms/refutes external rotation; 30-day run shows size under cap with zero digest-verify failures (N4 §4) | Until ruled, rotation may compress but must not delete; the milestone's first dispatch requires the ruling because N1 NFR-42215-P1 bounds growth before wave 1 |
| O-06 | Correlation/node id **format** + FSM format | External to this repo: claude-ultrathink Phase 4 (id format) and Phase 1 (FSM truth); landing status unknown (N2 §6 item 8, U25/U39) | evidence (external artifact) | The external format is pinned (or its documented draft is recorded as the dependency, per brief Phase 6 preamble) and N2 U26–U28 propagate it | Dependent units build on the S6 stub and record the dependency; a missing external predecessor blocks only its dependent unit (N2 §4) |
| O-07 | Coverage baseline + floors file path | Baseline numbers across the three surfaces do not exist until measured; the floors file's path/name is not named in any target read (N2 §6 item 10; pattern itself is S-12) | evidence | N2 U35 baseline report (measured numbers) + floors file checked in at a path recorded in the Phase 9 SUMMARY | Floors enforcement cannot start; CI gate leg reports floors as not-yet-baselined rather than passing vacuously |
| O-08 | **Runbook path** | No runbook path, owner, or format for this program (stall response, reaper operation, soak failure, digest review) is named in N1–N4 or the assignment | decision | A01 records one runbook path (repo-relative), its owning seat, and which §7 phase failures link into it, before the first milestone wave | Operational items in §7 that cite "runbook" return BLOCKED `needs: O-08`; inventing a path in an implementing task is a review finding |
| O-09 | Build-policy winner | Shared target vs sccache vs quota/LRU is unmeasured; sccache and any existing shared-target setup are **unknown/proposed**, not evidenced (N2 §6 item 9, U22; N4 §9) | evidence | N2 U22 measurement table over the same build matrix (cold/warm wall-time, hit rate, accounted bytes by the no-double-counting rule, band crossings); N4 §9 reversal thresholds applied as written (sccache only at ≥25 % warm improvement and ≥40 % hit rate without more accounted bytes) | N4 M8 (quota+LRU over shared target) stands as the *default candidate* only; an implementer adopting sccache without the table returns to U22 |
| O-10 | Task-record crate split; probe storage; per-unit sizes; bridge details | `gsd-taskwriter` vs `gsd-state` ownership of task fields, whether host-probe facts need stored schema, per-unit R3 size estimates, the engagement-event bridge script name/shape, `swarm.signal_detector` internals, cross-surface double-handling, Python hard route, and existing test pins on `SWARM_CONTEXT` bytes are all unread/undecided (N2 §6 items 12–14; N3 §8 items 1–5) | evidence | Each is closed by its named read/unit (U26, U13, milestone plan step, N3 implementing task's first action) recorded in that unit's SUMMARY | The affected unit returns BLOCKED naming this item's sub-part; no other unit is blocked by it |
| O-11 | **Workpool: object vs anonymous waves** | Direct conflict: N2 S1/U05 specifies a persisted Workpool object (pool id, lanes, claim set, state) as Phase 2's first unit; N4 §2/M1 recommends **anonymous waves, do not build a Workpool object** (optional `WaveId` later), on the evidence that "workpool" is prose-only today (N1 C11) | decision | A01/human ruling choosing one: (a) N2's S1 object as frozen at U00, or (b) N4's waves + `WaveId`, with N2 §2 S1 and §4 edges re-issued accordingly. The ruling and its rationale are recorded; the losing design is marked superseded, not left as a parallel spec | Both U05 and every S1 consumer (U06, U12, U14, U17, U32, U38) stay unclaimed until the ruling; implementing either side without it is a review blocker |
| O-12 | **Stall mechanism: 10 min wall-clock vs typed pass-count** | S-03 adopts the 10 min value, but the mechanisms differ: N2 U06 defines stall as `waiting>0 ∧ running==0` sustained beyond the threshold; N4 §3 evidences a typed rule — consecutive `Idle::Retry` passes ≥ `internal_failure_limit` (default 3) — and recommends never collapsing `NothingReady`/`LeaseWait`/backoff into `Stalled` | decision + evidence | Ruling states how the two compose (e.g. typed rule is the detector, 10 min is the escalation bound — or one replaces the other); the N4 §3 fixture pair (stall-positive at exactly the limit; healthy negatives A–D never stall) then passes against the composed rule | Stall unit (U06) returns BLOCKED `needs: O-12` rather than implementing the `waiting>0 ∧ running==0` formula over the typed runtime |
| O-13 | Shadow **divergence criterion** | Window is settled (7 d, S-05) but the pass bar conflicts: N2 U11 requires **zero divergence** over the window; N4 §4 proposes **< 0.1 % divergent replies over ≥ 1,000 shadowed calls, zero on verdict-bearing fields** | decision | Ruling picks one bar (or the N4 bar with the verdict-field carve-out stated verbatim); the bar is recorded per route in the promotion record | No route is promoted on elapsed time alone; disputes return to A01 with the route's divergence log attached |
| O-14 | Canonical disk-threshold config owner | The 10/20 GiB thresholds are duplicated in `gsd-governor` and `gsd-sched-core` (N4 §7); which crate's config is canonical is unarbitrated (N4 §10 unknown 5) | decision | A03/A07 arbitration in one cycle names the canonical source; the other side receives thresholds via snapshot/config hand-off, `<=` band helper unchanged | If unarbitrated, duplicated config stands guarded by parity fixtures (S-04); a threshold changed on one side only is a defect, not a tuning |
| O-15 | Reaper approval granularity + HITL outcome | N2 U20 is one owner approval of a full dry-run report enabling a scheduled reaper; N4 §8 evidences the follow-up as documented **owner HITL per entry, never batched** (`q1 approve-each`) with no deletion path implemented. Whether U20 is approved at all is also unknowable in advance (N2 §6 item 11) | decision (human, L3) | Owner's recorded approval/refusal; if approved, the record states per-entry vs batch granularity explicitly and every gate is re-verified at removal time (N4 §8) | Refusal is a valid terminal outcome: reaper stays report-only, U21 does not run, and the soak worktree invariant is checked report-only against the registry (N2 U37). No path around this gate exists (N2 §4) |
| O-16 | Residual externals | `crates/concurrency/` intent, Prometheus exporter consumption, `live.json` freshness, policy-enforcement mechanics for the 10–15 capability policy, brief's original baseline list (N1 §4 items 1, 2, 5, 6, 7) | evidence | Each closed by its N1 §5 named owner/read at milestone intake | None blocks this register; any downstream claim needing one returns BLOCKED naming O-16 and the N1 item number |

## 4. Discuss-locked defaults — adopted values in one place

For milestone intake, the locked set is exactly: hard-route **50 lines / 3
files** (S-02), stall **10 m** (S-03, mechanism O-12), warn **20 GiB** (S-04),
shadow **7 d** (S-05, bar O-13), rework **3** (S-06), soak **2 h nightly**
(S-07). Changing any of them after the milestone opens is a requirements
change: impact is estimated against committed scope, and a change touching
more than 20 % of committed stories is L3 — `BLOCKED
needs=human-approval: scope_change` with `approved_by: null` until a human
rules. Defaults adopted by assignment are not implementer-tunable constants.

## 5. Digest retention and status-bar shapes

- **Settled (S-11):** digest fields (started/completed/escalated/stalled,
  effective vs offered parallelism, per-route engine field), emitted as an
  event for the brief surface; consumers dedupe engagement observations on
  `(prompt_hash, decision)` (N3 §3.3).
- **Settled shapes (surfaces, not pixels):** pool lanes on the status bar
  (N2 U05), stall alarm on the bar (N2 U06), host-health + queue-by-reason
  beside pool state (N2 U16), reaper report on the status surface (N4 §8),
  correlation id in log/status/digest surfaces (N2 U28). Exact layout,
  refresh cadence, and bar rendering are **unknown** — no target read
  specifies them and this doc does not invent them.
- **Open:** retention cap/period and the keep-everything conflict (O-05);
  rotation mechanics must be atomic with the single writer and must not
  break tail-readers (N4 §4) — mechanism detail belongs to the implementing
  unit, evidenced by zero digest-verify failures over 30 days.

## 6. Runbook path

**Unknown (O-08).** No target read names a runbook for this program. What is
settled is only what a runbook must be *reachable from*: a stall verdict
(S-03/O-12), an admission refusal with measured numbers (S-04), a reaper
HOLD list (O-15), a failed soak invariant (S-07), and a shadow divergence
record (O-13) each need an operator next step. Until A01 records the path,
owner, and format, implementing tasks link to `O-08` instead of a path.

## 7. Per-phase DONE_WHEN evidence standards

Standard form is S-13. Each row's evidence is produced at execution time in
the post-v2.4 milestone; nothing here is evidence yet.

| Phase | DONE_WHEN evidence (pass condition) | Gate | Return path |
|---|---|---|---|
| 1 Deterministic engagement | One week of engagement events (or fixture corpus if sooner) computing the engagement rate from events alone (N2 NFR-42216-P1); parity corpus incl. N3 F1–F7 green on both classifiers; boundary/fail-open/preflight tests (N3 T5, T9, T11) green | evidence | Failures return to N3 §8 item order; preflight failure is `BLOCKED needs: depth` before any plan |
| 2 Workpool/stall/digest/engine/replan | Real-run digest naming per-route engine usage with zero silent fallbacks (N2 NFR-42216-P2); stall fixture pair replayed (O-12); promoted-route list or an explicit why-empty SUMMARY (N2 U11); replan regression case green (N4 §6) | evidence (+ O-11 decision before U05) | Per-unit return per N2 §4 edges; O-11/O-12/O-13 block only their units |
| 3 Host admission | Refusal log lines carrying measured disk/swap/load numbers; proof refusal consumed no lease and recorded no attempt failure (N2 NFR-42216-P3) | evidence | Numbers missing = gate fail at U14/U15, not a prose fix in the SUMMARY |
| 4 Worktree lifecycle | Owner-reviewable dry-run report over this repo's real worktrees (eligible/hold, sizes, reasons, zero deletions) + the O-15 approval/refusal record | evidence, then decision (L3) | Refusal terminates Phase 4 report-only (N2 U20); approval granularity per O-15 |
| 5 Build artifact policy | Measurement table (cold/warm, hit rate, accounted bytes, band crossings) naming the winner (O-09); ceiling demonstrated to trip before the 10 GiB floor with running-build eviction refused (N2 NFR-42216-P4) | evidence | No table = winner stays unknown; ceiling work (U23) does not start from a guessed candidate |
| 6 Correlation backfill | Documented queries tracing one id Linear card → spans → logs → handover bundle; id-less legacy units flagged, not rejected (N2 NFR-42216-S2) | evidence (after O-06) | On the S6 stub the phase reports propagation as stub-shaped; format claims wait for O-06 |
| 7 Lease contract | Versioned contract doc extending `docs/substrate-leases.md` (not a fork) + conformance suite passing against Swarm's own implementation, expiry/takeover races under the existing semaphore harness (N2 U31) | evidence | Suite failure blocks Ultrathink Phase 3 by name; conformance is never asserted from the doc (O-04) |
| 8 PSTACK gates in pool | Intake gate fixtures proving the single verdict rule equals gate-script derivation (N2 NFR-42216-S1); rework loop records in attempt history; separation guard documented and enforced (N2 U34) | evidence | Missing evidence loops via S-06; merging self-verify into the intake gate to pass is prohibited (N2 U34) |
| 9 Floors, chaos, soak | Baseline report + floors file at the O-07 path enforced on the CI gate leg; named chaos tests (worker kill, lease-expiry-during-handover, disk-full, duplicate delivery, scheduler restart) green nightly; 2 h nightly soak report with all end invariants asserted (S-07) | evidence | Any chaos/soak failure names its invariant and owning unit; floors ratchet only per S-12 |
| 10 Graph intake | A real uplifted Graph of Thought runs as a pool with **no A01 re-decomposition**; brief-form and graph-form produce mechanically diffed-identical pool/task shapes for equivalent work (N2 U40) | evidence (FSM format O-06) | Equivalence diff failure returns to U38–U40; FSM/projection disagreement resolves FSM-wins with a drift event (N2 U39), never by editing the projection silently |

## 8. Coverage-floors pattern (detail of S-12/O-07)

Settled pattern: one report across Rust workspace and Python/TS surfaces;
measure the baseline first; floors are set **at** the measured baseline;
floors ratchet upward only, each ratchet justified by tests; enforcement is
on the CI gate leg (N2 U35). Not settled: the baseline numbers, the floors
file path/name, and whether any surface is exempt — exemptions, if any, are
a decision recorded in the Phase 9 SUMMARY with rationale, not silent
omissions from the report. A floor that has never been measured is not a
floor; reporting it as passing is a gate fabrication.

## 9. Return path

1. This doc is the node's only output (plus the task result to A01/Main).
   No code, no tracker write, no gate/formatter/test run occurred.
2. **Return to:** A01 (orchestrator) / Main for planning graph
   `ut-2176909abe`. §2 is the milestone's locked-values sheet; §3 is its
   evidence/decision backlog; §7 is the DONE_WHEN standard each phase
   SUMMARY is judged against.
3. **Program start condition (unchanged):** a new milestone **after v2.4**
   (S-10/O-01), opened under a drafted correlation (S-09), read-only routes
   Rust-first where registered (S-08), changes over **50 lines / 3 files**
   hard-routing (S-02). First actions: U00 schema freeze (O-02), the
   O-11 Workpool ruling, and the O-05 retention ruling — all before the
   first dispatch wave.
4. **Blocked/unknown handling:** a unit whose acceptance needs a §3 item
   returns BLOCKED naming that item's ID (e.g. `needs: O-12`) rather than
   asserting the unverified fact or adopting the unruled side of a
   conflict. Decisions in §3 marked L3 (O-15, and any >20 % scope change
   per §4) stop as `BLOCKED needs=human-approval` with no approval implied
   by this doc.

## 10. Traceability

| Requirement | Where satisfied | Downstream consumer |
|---|---|---|
| US-42220-1 / AC-42220-1 | §2 S-01…S-13 (value, source, gate, pass condition, return path each) | Milestone planner / A01 dispatch |
| AC-42220-2 | §3 O-01…O-16 (unknown, closing evidence, gate, return path each); §1 rule that recommendations ≠ rulings | Milestone intake re-verification (A02); phase owners |
| AC-42220-3 | §9 return path; header contract | A01/Main; new milestone after v2.4 |
| Assignment items: crate count, discuss-locked defaults, q1–q3 | S-01, §4/S-02…S-07, S-02, S-08, S-09 | All Wave-3+ nodes |
| Assignment items: digest retention/bar, runbook, coverage floors, DONE_WHEN | §5 (S-11/O-05), §6 (O-08), §8 (S-12/O-07), §7 (S-13) | A13 (digest/bar), A01 (runbook), A08/A09 (floors, DONE_WHEN) |
