# Program N6 — Harden cross-cutting risks (SPE-42219)

Ref: https://linear.app/swcstudio/issue/SPE-42219
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 3, node n6 (A10 SEC)
Contract: one new doc only (`docs/design/program-n6-SPE42219.md`); no implementation, no
tracker writes, no product-code edits; gates/formatters/tests skipped by assignment.
This node designs only; implementation is for the new milestone after v2.4 (N3 §1 R1,
N4 §11.3, inherited — not relitigated here).

Target reads (the only repo evidence for "verified" below):
`docs/design/program-n3-SPE42218.md` (N3), `docs/design/program-n4-SPE42217.md` (N4),
and the responsibilities of `crates/gsd-runtime` (`src/lib.rs`, `src/sync.rs` module
surface) and `crates/gsd-security` (`src/lib.rs`, `src/registry_dispatch.rs` caps and
tests surface). Every statement not evidenced by those reads is a **design decision**
(labelled D), a **settled ruling** supplied with the assignment (§1, labelled R), or an
**unknown** (§9), never repo fact. In particular `shared_verdict`, the lease-tool
surface, `swarm.tool.v1`, poteto-mode principle text and Greptile behaviour were not
target reads for this node; §§3–7 treat them as assignment rulings to be re-verified at
milestone intake, not as verified repo fact.

## 0. Story and acceptance criteria

- **US-42219-1** — As a program reviewer I want the cross-cutting risks that every
  Phase 1–10 mechanism shares (concurrency caps, one verdict rule, contract versioning,
  failure polarity, deletion/intake safety) frozen as checkable gates, so no wave
  re-derives, duplicates, or silently weakens them.
- **AC-42219-1 (frozen concurrency)** — Given a change touches a load-bearer in §2
  When it is reviewed Then the frozen value/behaviour is unchanged or the change stops
  for human approval, and the §2 contention tests (existing suites plus the new tests
  named there) are the acceptance evidence.
- **AC-42219-2 (one verdict rule)** — Given any gate or agent derives a verdict from
  findings When the derivation is checked Then it is the single shared rule (§3), with
  fixture parity against the gate scripts, and no second derivation exists in the diff.
- **AC-42219-3 (contract versioning)** — Given a proposed `swarm.tool.v1 → v2` bump
  When it is reviewed Then a justification record (§4) exists and names a breaking
  change; additive changes stay on v1.
- **AC-42219-4 (five polarities)** — Given any of the five failures in §5 When it
  occurs Then it takes exactly its assigned polarity; the forbidden opposite outcome
  is a blocking finding.
- **AC-42219-5 (deletion + intake)** — Given any deletion, or any intake carrying
  pool/correlation/node ids, paths, branches or digests When it is processed Then
  deletion has prior per-entry HITL approval (§6.1) and intake values pass §6.2
  sanitisation before any use.
- **AC-42219-6 (this node)** — Given this node is design-only When it completes Then
  the hard-gate list (§8) gives a verification method per gate, the return path (§10)
  names the new milestone after v2.4, Greptile is recorded as skipped (§7.2), and no
  code, tracker, gate or test write has occurred.

## 1. Settled rulings (do not relitigate)

Rulings supplied with the assignment or inherited from N3/N4; decisions, not repo findings.

| # | Ruling | Evidence / status in target reads |
|---|---|---|
| R1 | Program executes as a **new milestone after v2.4**; this graph is design docs only. Hard-route default 50 lines / 3 files; correlation drafted before dispatch. | N3 §1 R1–R3, §10.3; N4 §0, §11.3. |
| R2 | Concurrency load-bearers are **frozen** (§2): semaphores, `registry_dispatch` cap 8, lease tools. Any touch runs existing suites plus new contention tests. | Cap corroborated: §2. Lease-tool surface: unknown in target reads. |
| R3 | **One** `shared_verdict` rule; fixture parity with the gate scripts; no second rule. | Assignment ruling; rule text not in target reads — re-verify at intake (§3, §9.1). |
| R4 | `swarm.tool.v1 → v2` **only with a justification record** (§4). | Assignment ruling; v1 surface not in target reads. |
| R5 | Five failure polarities (§5) are assigned per failure and may not be traded between failures. | Assignment ruling; composes with N3 R5 fail-open engagement (§5.1) and N4 M7 deletion gate. |
| R6 | **HITL before any deletion**; intake sanitisation (§6) precedes use of ids/paths/branches/digests. | N4 §8 M7/U20-analogue: dry-run-first, deletion only as per-entry HITL follow-up. |
| R7 | Greptile review is **skipped for this node and the skip is recorded** (§7.2), not silently absent. | Assignment instruction for this docs-only, file-disjoint node. |
| R8 | Poteto principles apply only as **checkable gates** (§7.1), never as vibes: each principle names an observable pass/fail. | Assignment ruling; principle wording to be read from the leaf skills at intake (§9.4). |
| R9 | Honest verification (§8.1): every claim in a future report names its command and exit code; an unrun check is reported as unrun, not as a pass. | Assignment ruling; this node ran no gates/tests (see §8.1). |

## 2. Responsibility map and frozen concurrency load-bearers

### 2.1 Who owns what (target reads only)

| Concern | Owner in target reads | Boundary evidence |
|---|---|---|
| Async sync primitives: priority semaphore, lock-free queues/channels, barriers, wait-for/deadlock surface | `gsd-runtime::sync` — "Semaphore with priority support", all permit accounting under one mutex, release hands the permit to the highest-priority live waiter (FIFO among equals) | `crates/gsd-runtime/src/lib.rs:1-11`; `crates/gsd-runtime/src/sync.rs:1-9,91-99` |
| Deterministic clock, I/O utilities, simulation/replay primitives | `gsd-runtime::{clock,io}` | `crates/gsd-runtime/src/lib.rs:1-11` |
| Tool registry, dispatch, shared in-flight limits, graph-validate family | `gsd-security::{registry,registry_dispatch}` | `crates/gsd-security/src/lib.rs:1-8`; `registry_dispatch.rs` caps below |
| Capability tokens, audit logging, PII redaction, sandbox config | `gsd-security` (`lib.rs`) | `crates/gsd-security/src/lib.rs:1-4` |
| Engagement routing, fail-open classification, A01 depth preflight | omp/Python hooks + A01 (N3) | N3 §§3–7 |
| Mechanism choices Phases 2–5 (pool, stall, probe, reaper, build store) | `gsd-governor` measures, `gsd-sched-core` decides (per N4) | N4 §1 |

Consequence: a concurrency change in `gsd-runtime::sync` or in
`gsd-security::registry_dispatch` is never a local optimisation. Both crates sit under
every dispatch; their caps and wakeup orders are program invariants.

### 2.2 The frozen set (F)

| ID | Load-bearer | Frozen behaviour | Evidence in target reads |
|---|---|---|---|
| F1 | `PrioritySemaphore` (`gsd-runtime::sync`) | Permit accounting under one mutex; release hands off directly to the highest-priority live waiter, FIFO among equal priorities; `available` grows only when no queued waiter can take the permit. Max-permit count is set at construction and is not mutated at runtime. | `sync.rs:91-99` (responsibilities read; constructor/body beyond that surface is not asserted) |
| F2 | Other `gsd-runtime::sync` primitives (lock-free queues/channels, barriers, wait-for surface) | Semantics frozen as-is; no reordering, fairness, or timeout change without §2.3 treatment. | `sync.rs:1-9` |
| F3 | `registry_dispatch` shared in-flight cap | `SharedLimits { max_concurrent: 8 }` — at most 8 concurrent shared-tool calls; the cap holds under contention (a second call while the cap is saturated does not slip through). | `crates/gsd-security/src/registry_dispatch.rs:115-127,792`; existing test `concurrent_shared_in_flight_cap_is_enforced` at `registry_dispatch.rs:1010-1014` |
| F4 | Lease tools (acquire/renew/release/takeover surface) | Frozen interface and semantics; acquire polarity is fail-closed (§5.2). Exact tool names/fields are **unknown** in target reads and must be inventoried before any touch (§9.2). | Assignment ruling R2; no lease surface in the two crates' responsibilities reads |
| F5 | Deterministic clock / replay primitives (`gsd-runtime::clock`) | Frozen insofar as contention and verdict fixtures depend on reproducible ordering/timing; any change is a §2.3 touch. | `crates/gsd-runtime/src/lib.rs:3-10` |

**Freeze rule (D):** changing a frozen value (notably `8`), a wakeup/handoff order, a
permit-accounting location, or any F4 lease semantic is a breaking change: it stops
for human approval, it may not ride along inside a feature diff, and its PR must say
"unfreezes F<n>" in the first line of its rationale. Refactors that provably preserve
the frozen behaviour (rename, move, comment) are not unfreezes but still run §2.3.

### 2.3 Required evidence on any touch (existing + new)

Existing suites (must pass, unmodified assertions): the `gsd-runtime` tests
(`crates/gsd-runtime/tests/` — `barrier_generations.rs`, `deterministic_clock.rs`,
`quality_L02.rs` as inventoried in the responsibilities read) and the `gsd-security`
tests (`crates/gsd-security/tests/` — `audit_every_deny.rs`, `tool_registry.rs`,
`redactor_refusal.rs`), plus inline tests in the touched module (e.g.
`concurrent_shared_in_flight_cap_is_enforced`, `registry_dispatch.rs:1010`).

New contention tests the implementing milestone must add **before or with** the first
touch of each load-bearer (names are the contract; files are the implementer's):

| # | New test | Pins | Fails if |
|---|---|---|---|
| C1 | `semaphore_saturation_never_exceeds_permits`: N permits, ≫N contenders, instrumented critical section records max concurrent holders | F1 | Max holders ≠ N at any sample, or a permit is lost/duplicated after all releases |
| C2 | `semaphore_priority_handoff_order`: queued waiters of mixed priorities (FIFO ties) are woken in the documented order across repeated releases | F1 | Any wakeup order deviates from highest-priority-then-FIFO |
| C3 | `registry_dispatch_cap8_under_burst`: burst of ≥ 3×8 concurrent shared calls against a handler that blocks on a barrier; record max in-flight inside the handler | F3 | Max in-flight > 8, or any call is dropped silently instead of queued/refused per the dispatch contract |
| C4 | `lease_tools_contention_single_winner` (once F4 surface is inventoried): two holders race acquire on one unit; exactly one wins; loser gets the §5.2 closed outcome; renew/release by the non-holder are refused | F4 | Both win, neither wins without error, or a non-holder mutation succeeds |
| C5 | `frozen_values_regression`: a fixture/test asserts the literal cap value `8` and the semaphore construction contract, so a silent constant change is a red test, not a review miss | F1, F3 | The constant or contract changes without the test (and its unfreeze approval) changing |

Timeout/flake rule (D): a contention test that times out is a **failure**, never a
skip; retries are allowed only to prove flakiness, and a flaky contention test blocks
the touch until fixed — contention is exactly where "usually passes" is worthless.

## 3. One verdict rule (no second rule)

**Rule (R3, to be re-verified verbatim at intake):** there is exactly one derivation
from finding severities to a gate verdict — the shared rule exposed as
`shared_verdict` and used by the gate scripts. Every agent, gate script, and this
program's future checks call it or reproduce its fixture outcomes bit-for-bit; nobody
re-implements "any major-or-above ⇒ fail"-style logic inline, in prose, in a prompt,
or in a second language port.

Design requirements for the implementing milestone:

1. **Fixture parity fixture (frozen before use).** A severity-vector fixture set —
   empty set, each single severity, boundary pair at the blocking threshold, mixed
   sets, and (if the rule rejects them) unknown severities — is checked in once.
   Every consumer (each gate script, the registry `shared_verdict` tool, any Rust
   port) runs the same fixture file and must produce the identical verdict per case.
   A consumer that cannot load the fixture fails closed (§5.3-style loud failure),
   it does not fall back to a local rule.
2. **No-second-rule audit.** Acceptance includes a repo search for verdict-derivation
   shapes (severity comparisons, threshold constants, verdict string literals outside
   the single implementation and its fixtures). Each hit is either the one rule, a
   caller of it, or a blocking finding. This audit is part of the §8 gate HG3.
3. **Stricter-wins is not a second rule.** Where two *verdicts* (not derivations)
   disagree, the stricter verdict stands and the disagreement is recorded — that is
   a composition rule over outputs, not a new derivation from severities.
4. **Unknown severities are contract errors**, never coerced to pass; the fixture set
   pins whichever behaviour the re-verified rule actually has (§9.1).

## 4. `swarm.tool.v1 → v2` only with justification

`swarm.tool.v1` stays the tool-contract version until a justification record proves a
breaking change. Additive, backwards-compatible changes (new optional field, new
tool, widened enum where old consumers are specified to ignore unknowns) **do not**
justify v2 and ship on v1.

A v2 proposal is admissible only with a justification record (checked in with the
change, reviewed by A03 + A10) containing: (a) the exact v1 behaviour that breaks —
field removed/renamed/re-typed, required-field added, semantic change to an existing
field, or authority change; (b) why the change cannot be expressed additively on v1;
(c) the consumer inventory that must change and each consumer's migration state;
(d) the fixture diff (v1 fixtures that change outcome, and why each change is the
intended break); (e) the dual-read/transition window or an explicit statement, with
approver, that a hard cutover is intended. Missing any of (a)–(e) ⇒ the bump is
refused and the change is reworked as additive v1 or not at all. A v2 bump without
the record, or a version string changed without (a), is a blocking finding (HG4);
conversely a breaking change smuggled in **without** a bump is the same finding.

## 5. Five failure polarities (assigned; never traded)

Polarity vocabulary: **OPEN** = the user's work proceeds untouched; **CLOSED** = the
operation is refused and nothing partial persists; **LOUD** = a typed taxonomy error
is surfaced (`E-DEP`) and the run stops; **QUEUED** = the work is admitted to a queue
with a visible queued state, neither run nor failed yet; **SOURCE-WINS** = on drift,
the source of truth overwrites the projection and the drift is evented.

| # | Failure | Polarity | Required behaviour | Forbidden opposite |
|---|---|---|---|---|
| P1 | Hard-route engagement failure (classifier or event sink throws on the deterministic-engagement path) | **OPEN** | Prompt left untouched: no block, no injected context; failure logged; routing continues. Exactly one event attempt, no partial JSON line. (N3 §3.5/AC-42218-4.) | Blocking or half-injecting the prompt because the classifier/sink failed |
| P2 | Lease acquire (contended, expired-holder, or non-holder mutation) | **CLOSED** | Exactly one holder wins; losers get a typed refusal; no partial lease state, no unleased work proceeds. A missing lease token never degrades to "run unleased". | Two holders, or silently running the task without a lease |
| P3 | Missing binary (Rust engine, gate scanner, or any required executable absent/unpinned) | **LOUD** (`E-DEP`) | Typed error naming the missing binary, the run/check stops, and any report records `skipped:tool-missing` for optional tools only. Required-tool absence fails the gate; it is never scored as zero findings. | Passing a gate/scan because the scanner was absent |
| P4 | Admission saturation (pool/host admission at capacity) | **QUEUED** | Work is queued with a visible state and a queue position/order contract; it is not failed, not dropped, and not run over capacity. Queueing is bounded and observable; only an explicit policy limit (queue full/expired) converts queued → a typed refusal, evented as such. | Failing saturated work as if it had errored, or running it over the frozen caps (§2) |
| P5 | FSM vs projection drift (GSD stage projection disagrees with the Ultrathink FSM) | **SOURCE-WINS** | The FSM is the single state truth: the projection is corrected to the FSM, the drift is evented for the reconciler, and dispatch decisions read the FSM state, never the stale projection. (Composes with N2's "FSM wins" Phase 10 design; FSM contract itself is external/unknown, §9.3.) | Letting the projection win, averaging the two, or dispatching from an uncorrected projection |

Cross-polarity rule (D): polarities are per-failure properties, not a global mood.
"Fail-closed everywhere" is wrong (it breaks P1/P4); "fail-open everywhere" is wrong
(it breaks P2/P3). A change that alters any row's polarity, or applies one row's
polarity to another row's failure, is a breaking change under the §2 freeze rule.

## 6. HITL before deletion, and intake sanitisation

### 6.1 Deletion (HITL, no exceptions in this program)

No deletion path is built, armed, or executed without prior human approval:

1. **Dry-run first.** Any reaper/cleanup mechanism ships report-only first: per-entry
   list with identity, size, eligibility reason, and HOLD reasons (N4 §8 M7 pattern).
2. **Per-entry HITL gate (human, L3).** A human reviews one full dry-run report and
   approves or refuses deletion enablement. Approval is scoped to that report's
   entries and mechanism; it is not a standing licence for future entries, which go
   through the armed mechanism's own per-entry eligibility plus audit events.
3. **Refusal is terminal and valid.** If HITL refuses, the mechanism stays
   report-only and dependent units do not run; refusal is not a failure to retry
   around. Branch refs always survive worktree removal (N4 §8).
4. **Audit.** Every executed deletion emits an event (what, bytes, why, approval ref)
   reconcilable against the dry-run report; an unaudited deletion is a blocking
   finding regardless of eligibility.

This applies to worktrees, build stores (§9/N4 quota+LRU eviction is *not* deletion
of source or worktrees and never touches a worktree with a running build), events
rotation, and any future lease/pool record cleanup. Eviction under an approved quota
still requires the §6.1.1 report shape; calling it "eviction" does not bypass HITL
for a new store until that store's mechanism has its own approval.

### 6.2 Intake sanitisation (validate before any use)

Every value arriving on an intake surface (graph intake, brief intake, handover,
pool/lease/task creation) is treated as untrusted until it passes its row below.
Validation happens at the boundary, once, before storage, dispatch, or shell use;
failures are typed refusals with the offending field named (never the raw value
echoed into logs beyond a redacted prefix/digest).

| Field | Sanitisation rule (D; exact charsets to be frozen at U00-analogue) | Refuse on |
|---|---|---|
| `pool_id`, `correlation_id`, `node_id` | Opaque ids: bounded length, id charset only (letters/digits/`-`/`_` per the frozen id format), no whitespace, no path separators, no leading `-`. `node_id` must resolve to a node in the admitted graph. Correlation ids are drafted, never caller-forged into another run's scope. | Empty/oversize, separator or whitespace, dangling `node_id`, correlation that collides with a live run |
| Paths | Repo-relative after normalisation; canonicalised target stays inside the owning repo/worktree; no `..` escape, no absolute host paths, no symlink hop out of the tree (checked at use, not only at intake). | Absolute path, `..` escape, symlink escape, NUL byte |
| Branches | Valid git ref components; no leading `-` (option injection), no `..`, no whitespace/control chars, no refspec metacharacters beyond the frozen subset; branch is data, never concatenated into a shell string (argv only). | Leading `-`, `..`, control chars, shell metacharacters reaching a shell |
| Digests | Exact `sha256:` + 64 lowercase hex (the handover/artifact digest shape); compared, never truncated into equality; a digest is evidence, not an identity substitute. | Missing prefix, wrong length, uppercase/unpadded forms unless the frozen format says otherwise, digest mismatch on use |
| Sizes/counts (lines/files for hard-route) | Non-negative bounded integers, recomputed by the decider where the decision depends on them (cf. N3 §7: A01 recomputes the estimate, does not trust the hook's). | Negative/overflow, trusting a caller-supplied size for a routing or admission decision |

Sanitisation is not authorisation: a well-formed id from the wrong holder is still
refused by the lease/authority checks (P2). Logs and events carry the digest or a
redacted prefix, never raw prompts, secrets, or full offending payloads (N3 §3.1:
`prompt_hash`, never the raw prompt).

## 7. Process gates: poteto principles, Greptile

### 7.1 Poteto principles as checkable gates (not vibes)

Each principle below is binding on implementing-milestone work only in its checkable
form. "Applied the principle" without its check is not evidence. Principle wording is
to be cited from the leaf skills actually read at intake (§9.4); the checks stand
even if wording is re-verified.

| Gate | Principle (checkable form) | Pass condition (observable) |
|---|---|---|
| PG1 | Smallest change / laziness: bias to deletion, no added abstraction without a caller | Diff removes or reuses before it adds; any new abstraction names ≥ 2 present callers or is refused; diff size is stated in the PR (lines/files vs the 50/3 hard-route) |
| PG2 | Name the data shape first (foundational thinking) | The change names the core type/schema it touches (frozen §2/§3/§4 shapes) before logic; a change that threads new hidden state without naming it fails review |
| PG3 | Attack the premise after repeated same-gate failure | After 2 failures sharing one premise, the next attempt documents the premise and a direct test of it; a third same-premise fix without that test is refused |
| PG4 | Subtract before you add | Dead code/weight removed in the same or an earlier change is identified; additions built on un-removed dead weight are flagged |
| PG5 | Verified work: never hand the human a check you could run | Every claim in the report carries §8.1 command + exit code; a claim checkable by the author but left for the reviewer is a finding |
| PG6 | Measured numbers only | Any performance/size number cites its measurement (command, input, before/after); an unmeasured performance claim is labelled a guess or removed |
| PG7 | Clean prose/code surface (unslop/deslop, no-comments posture at review) | The pre-commit/pre-review passes named by the standing workflow are recorded with exit codes; unrecorded passes count as not done |
| PG8 | Fresh-agent hygiene for retries/rework | A retry/fix round starts from the original brief plus every later directive and the prior report; silently resumed stale context is a finding |

### 7.2 Greptile: skipped, recorded

Greptile review was **not run for this node**: the assignment is docs-only and
file-disjoint (one new design doc, no PR diff against code), and gates/tests are
skipped by assignment. Record: `skipped:greptile — docs-only design node, no code
diff; not a pass, not evidence of review`. This skip does not propagate: implementing
milestone PRs get whatever review their gate requires, and no future report may cite
this node as Greptile-reviewed. Any automated check that requires a Greptile status
must read this paragraph as an explicit skip, never as success.

## 8. Hard-gate list (acceptance) and honest verification

### 8.1 Honest verification rule (applies to every row and every future report)

Every verified claim states: the exact command, its exit code, and the artifact or
output digest where one exists. Exit 0 = pass; 1 = finding-fail; 2 (or the tool's
documented error code) = taxonomy error — the claim then reports the error, not a
verdict. A check that was not run is written as `not run (<reason>)`; a check whose
tool was missing is `skipped:tool-missing`. This node itself ran **no** gates,
formatters, or tests (assignment: skipped) and no implementation commands; its only
evidence is the target reads cited above. Any other verification claim for this node
would be fabrication.

### 8.2 Hard gates (each row is blocking; "verification method" is the acceptance evidence)

| Gate | Requirement | Verification method (command + exit code, per §8.1) |
|---|---|---|
| HG1 | Frozen concurrency values unchanged (cap `8`, semaphore contract), or an approved unfreeze record exists | Repo diff search for the frozen constants/contracts in `crates/gsd-security/src/registry_dispatch.rs` and `crates/gsd-runtime/src/sync.rs` (exit 0 = search ran; any hit is triaged against an unfreeze record); plus C5 literal-value test green (test command, exit 0) |
| HG2 | On any §2 touch, existing suites pass unmodified and C1–C5 contention tests exist and pass | `cargo test -p gsd-runtime -p gsd-security` (exit 0) with the C1–C5 test names present in the test list output; a missing name or a skipped/timeout-marked contention test fails this gate |
| HG3 | Single verdict rule: fixture parity across all consumers; no second derivation | Parity runner over the frozen severity fixture for every consumer (each consumer's command, exit 0, identical verdict vectors); no-second-rule audit search (§3.2) with every hit classified (search command + exit code recorded) |
| HG4 | No unjustified `swarm.tool.v2`; no breaking change without a bump | Diff search for the version string and contract fixtures; any v2 hit must pair with a §4 record containing (a)–(e); fixture-diff review signed by A03 + A10 |
| HG5 | Five polarities hold (P1–P5) | One negative test per polarity asserting the forbidden opposite cannot occur (P1 prompt untouched on sink throw; P2 single lease winner; P3 missing binary ⇒ typed `E-DEP` stop; P4 saturation ⇒ queued state, not failure; P5 drift ⇒ projection corrected + drift event), each with command + exit 0 |
| HG6 | No deletion without prior per-entry HITL; refusal leaves the mechanism report-only | Dry-run report artifact exists and predates any deletion event; approval record references that report; event-log reconciliation (deletions ⊆ approved entries) with the reconciliation command + exit 0; a deletion event without an approval ref fails |
| HG7 | Intake sanitisation at the boundary (§6.2) | Fuzz/negative fixtures per field row (ids, paths, branches, digests, sizes) rejected with typed refusals, and positive fixtures admitted; boundary test command + exit 0; shell-use audit shows argv-only branch/path use |
| HG8 | Audit and redaction intact in touched surfaces (every deny audited; no secret/raw prompt in logs or events) | Existing `crates/gsd-security/tests/audit_every_deny.rs` and `redactor_refusal.rs` pass (exit 0); event-schema check on emitted lines (core fields only, hash-not-payload) |
| HG9 | Poteto gates PG1–PG8 evidenced in the implementing PR/report | PR checklist mapping each PG row to its observable artefact (diff stats, premise-test note, measurement citation, pass records); reviewer (A09) confirms each artefact exists — an assertion without the artefact fails |
| HG10 | Honest verification: every claim in the implementing report carries command + exit code; skips are explicit (incl. Greptile where applicable) | Report lint/review pass over the claims list; any claim without command + exit code, and any silent skip, is a blocking finding (this doc's §7.2 is the recording template) |
| HG11 | Correlation with N3/N4 contracts preserved (engagement fail-open, hard-route 50/3, milestone-after-v2.4) | N3 §9 test list (T1–T12) and N4 §10 NFRs re-run or explicitly carried as `not run` at milestone intake; no row silently dropped |

A gate row that cannot be verified at a given change is reported `not run (<reason>)`
and blocks merge for that change until run — "not run" is a state, never a pass.

## 9. Unknowns (not asserted; implementing task must resolve)

1. **`shared_verdict` rule text and fixture location** — severities scale, blocking
   threshold, unknown-severity behaviour, and where gate scripts keep the shared
   fixture. Resolve by direct read before HG3's fixture is frozen; §3 pins the
   parity requirement, not the rule's contents.
2. **Lease-tool surface (F4)** — tool names, fields, TTL/heartbeat semantics, and
   existing contention tests. Inventory before C4 is written; until then F4 is
   frozen by ruling, not by cited code.
3. **FSM contract (P5)** — the Ultrathink FSM's landed state format and drift-event
   shape are external to the target reads (cf. N4 §10 unknowns); P5 pins the
   polarity, not the format.
4. **Poteto leaf wording** — PG1–PG8 cite principle names in checkable form; the
   implementing task reads the leaf skills it applies and cites only those.
5. **`gsd-runtime::sync` internals beyond the responsibilities surface** — barrier
   generation and wait-for semantics are frozen by F2 as surfaces; a touch requires
   a direct read of the module before C1/C2 are finalised.
6. **Which consumers derive verdicts today** (scripts, Rust ports, agent tooling) —
   the HG3 consumer inventory is built at intake; an uninventoried consumer is a
   second-rule risk by definition.

## 10. Return path

1. This doc is the node's only output (plus the task result to A01/Main). No code, no
   tracker write, no gate run, no test run, no Greptile run (§7.2).
2. **Return to:** A01 (orchestrator) / Main for planning graph `ut-2176909abe`.
   Downstream nodes consume §1 as binding rulings, §§2–6 as the frozen contracts,
   §8 as their acceptance gates, and §9 as their evidence backlog.
3. **Program start condition:** the program executes as a new milestone **after
   v2.4** (R1), opened under a drafted correlation, hard-routing above 50 lines /
   3 files. The first implementing task re-verifies §9 items 1–2 (verdict rule text,
   lease surface) before freezing the HG3 fixture or writing C4.
4. **Implementing owners (not this node):** A05/A06 implement under §§2–6; A08 owns
   C1–C5, the HG5 negative tests and the HG7 fixtures; A09 reviews HG1–HG11 evidence;
   A10 re-checks HG3/HG4/HG8 at the gate; A01 owns HITL routing for §6.1 approvals
   (human, L3 — agents propose, humans approve).
5. **Blocked/unknown handling:** if any §9 item blocks an implementing task's
   acceptance, that task returns BLOCKED naming the §9 item rather than guessing;
   an unfreeze (§2.2), a polarity change (§5), or a v2 bump (§4) each stop for the
   human approval named there.

## 11. Traceability

| Requirement | Design | Verified by (implementing milestone) |
|---|---|---|
| AC-42219-1 / F1–F5 | §2.2 freeze, §2.3 evidence | HG1, HG2 (C1–C5 + existing suites) |
| AC-42219-2 | §3 one rule, fixture parity, no-second-rule audit | HG3 |
| AC-42219-3 | §4 justification record (a)–(e) | HG4 |
| AC-42219-4 / P1–P5 | §5 polarity table + cross-polarity rule | HG5 (one negative test per polarity) |
| AC-42219-5 | §6.1 HITL deletion, §6.2 sanitisation | HG6, HG7 |
| AC-42219-6 | §7.2 Greptile skip, §8 hard gates, §10 return path | HG9, HG10; this doc's §8.1 statement |
| N3 inheritance (fail-open, 50/3, after-v2.4) | §1 R1, §5 P1 | HG11 (N3 T1–T12 carried, none dropped) |
| N4 inheritance (reaper HITL, mechanisms M1–M8) | §5 P4–P5, §6.1 | HG6, HG11 (N4 §10 NFRs) |

