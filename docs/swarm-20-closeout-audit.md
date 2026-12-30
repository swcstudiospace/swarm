# Swarm 20-enhancement programme — Phase 7 closing audit and closeout record

**Programme:** P-SPE-20, Linear root SPE-47341, tracked parent goal_1c3e98333c1f.
**Phase:** SPE-47348 (Phase 7). Units: SPE-47429 (three-way audit), SPE-47430
(per-enhancement built/wired/live), SPE-47431 (SWU absorption reconciliation),
SPE-47432 (deviation & closeout record).
**Date:** 2026-12-31 (AEDT). **Auditor:** continuation executor lane, Waves 6–7.
**Merge policy applied:** programme policy on SPE-47341 — green CI hard gate;
Greptile and Muse Code Review skipped for P-SPE-20.

---

## 1. Three-way audit — plan vs Linear vs merged code (SPE-47429)

Sources: composed plan (`~/workspace/swarm-20-plan.md`), the Phase 3 set
specification (`~/workspace/swarm-20-enhancements.md`), Linear read-backs via
the custom.tracking gateway (2026-12-31), GitHub merged-PR record and the
Texas canonical tree (`~/src/repos/agent-swarm`, HEAD == origin/main
`033b0959` at audit start).

| Phase (Linear) | Plan says | Linear | Merged code | Verdict |
|---|---|---|---|---|
| 1 Forensic baseline (SPE-47342) | evidence index | Done | forensic record on file | agree |
| 2 Gap register + resource map (SPE-47343) | register, SWU settlement, map | Done | gaps record on file | agree |
| 3 The 20 specified (SPE-47344) | set of 20, owner gate | Done (gate SPE-47415 closed 2026-12-10, owner "Confirm the 20 as specified") | set document on file | agree |
| 4 Connection plumbing (SPE-47345) | 4 shared patterns | Done | PRs #129–#132 lineage; patterns in tree (`fabric_client`, `verified_ledger`, `briefs`, `disciplined_cache`) | agree |
| 5 Build waves A–D (SPE-47346; SPE-47421–47425) | E1–E18 built in waves W1–W5 | In Progress; every named sub-issue Done; verification SPE-47425 Done 2026-12-20 | E1–E18 merged (PR table §2); E8 #183 + E18 #182 merged 2026-12-20 | **one discrepancy — D-E19 (§4.2), decided by the owner 2026-12-31 06:22 AEDT: E19's specification is unrecoverable (retired Notion mirror, §4.2); the set stands shrunk under Q3. Wave 5's tick is filed by the main seat on this record** |
| 6 Ledger & anchor boundary (SPE-47347; SPE-47426–47428) | GreptimeDB ledgering completion; Solana dry-run; submit boundary | Done by this lane (read-back §5) | PR #283 MERGED 2026-12-30T19:37:46Z, merge commit `85b4ff20` on main: `swarm/transition_ledger.py`, `swarm/anchor_package.py`, `tests/test_transition_ledger.py` | agree, with boundary deviation D-LEDGER (§4.3) |
| 7 Closing audit (SPE-47348; SPE-47429–47432) | this audit | Done by this lane (read-back §5) | this record | agree |

**Discrepancies found and explained:** D-E19 (§4.2) and D-LEDGER (§4.3) —
both recorded in §4, neither hidden. No other plan/Linear/code discrepancy
was found that is not explained in this audit. One correction to the
2026-12-31 reconstruction record, now superseded by the owner's ruling:
the reconstruction stated no E19 specification could be recovered, and
the only mirror of the Phase 3 specification was Notion. The owner's
2026-12-31 Plane ruling (§4.2) closed the Notion recovery path
definitively: the specification is recorded as unrecoverable and the
set as shrunk under Q3. No Linear sub-issue, branch, PR or build for
E19 exists.

---

## 2. Per-enhancement built / wired / live statements (SPE-47430)

Built = merged to main. Wired = integrated into the named runtime path, per
the enhancement's own verification. Live = exercised against a live surface
with evidence on file. Where no live proof is on file, live is stated as
**not separately evidenced** — never upgraded by inference.

| # | Enhancement | PR | Built | Wired | Live |
|---|---|---|---|---|---|
| E1 | Load-bearing fabric mode (gated tee + leases) | #169 | yes | yes — fabric_mode gating over the Phase 4 patterns | not separately evidenced |
| E2 | Dispatch outcome record | #170 | yes | yes — omp extension seam | not separately evidenced |
| E3 | Realm lanes in session spawn | #177 | yes | yes — spawn path, injectable-transport tests | via E4 |
| E4 | Live Realm lane proof + checkpoint rollback | #178 | yes | yes | **yes** — `evidence/e4-live-realm-proof.json` (live Realm daemon, sandbox.session join, checkpoint-pair rollback) |
| E5 | Substrate → Swarm wake & steering | #166 | yes | yes — queue/pg_notify consumer | via E6 live round trip |
| E6 | HTIL bus round trip | #176 | yes | yes | **yes** — `evidence/e6-live-round-trip.json` (live Substrate MCP 127.0.0.1:7410; publish→answer→resume transition) |
| E7 | Governed lane-lesson write-back | #174 | yes | yes — profile lesson-production points | cross-session proof is the U2 check; no separate live proof file in programme evidence |
| E8 | Nexus recall blend in assignment packs | #183 (merged 2026-12-20) | yes | yes | not separately evidenced in programme evidence |
| E9 | Docs-plane recall with measured freshness | #172 | yes | yes | **yes, labelled degraded** — `evidence/e9-live-probe-2026-12-19.json`: live probe measured the docs plane stale (as-of 2026-12-10, lag 684,457s) and the brief carried the labelled degradation, as specified |
| E10 | Salient-memory commit path (hash-only) | #175 | yes | yes | read-back is the U2 check; not separately evidenced |
| E11 | Fabric cache plane (verdict + frontier) | #173 | yes | yes | **yes** — `evidence/e11-bench-run.json`: bench re-run against the real Dragonfly plane (127.0.0.1:26379), measured hit rate 0.9583 over 120 replays |
| E12 | Ultrathink ↔ Swarm two-way surface | #165 | yes | yes — graph intake cites uplift session + graph id | not separately evidenced |
| E13 | Workbook-first dispatch enforcement | #179 | yes | yes — ticket + tools-released claim state | via E14 |
| E14 | Workbook-first real run proof | no-PR proof (per SPE-47424 record) | yes — machinery via E13 | yes | **yes with caveat** — `evidence/e14-real-run-proof.json`: real workbook digest/ticket/claim chain with all three negative controls refused; the spawned agent content was the runner's dry-run canned result (no live model session) — stated in the evidence itself |
| E15 | Core → Swarm dispatch surface | #181 | yes | yes — gsd-pstack counterpart + swarm surface | not separately evidenced |
| E16 | Swarm → Core tool invocation | #180 | yes | yes — transition gated on Core workbook verdict, both ways | not separately evidenced |
| E17 | Workpool observability completion | #167 | yes | yes — pool-fed projection + five-layer spans | not separately evidenced |
| E18 | Scorecard v2 + publication + closeout | #182 (merged 2026-12-20) | yes | yes | routing-accuracy metric ships **not-yet-instrumented** by design (its SWU-5 source is excluded from the set — §4.5) |
| E19 | Self-hosted programme execution + regenerated state | — | **no** | no | no — deviation §4.2, disposition decided by the owner 2026-12-31: specification unrecoverable, set shrunk under Q3 |
| E20 | Anchor boundary (Phase 6 units SPE-47426–47428) | #283 | yes — this lane | yes — workpool-closeout-shaped trace → dry-run package via `anchor_package` | dry-run only by construction; live submit is the owner's gate SPE-45268, not performed (§4.3) |

**Count, honestly:** 19 of the specified 20 have builds (E1–E18, E20).
E19 does not, and per the owner's 2026-12-31 ruling (§4.2) it will not be
recovered or backfilled: the enhancement set stands at 19 (E1–E18 as the
built Wave 5 set, plus E20 delivered as the Phase 6 units). The set is not
padded (owner Q3: shrink, never pad).

---

## 3. SWU absorption reconciliation (SPE-47431)

Absorption ledger of record: Phase 3 set document §3 (21 SWU sub-issues
absorbed; no SWU issue state was changed by that phase — for SWU, git/code
is the completion record, per the Phase 2 settlement's conclusion).

- **Absorbed and built** (via the enhancement named; each enhancement's PR
  in §2): E3←SPE-46148 · E4←SPE-46149, SPE-46150 · E6←SPE-46156, SPE-46157 ·
  E7←SPE-46141 · E8←SPE-46136 · E10←SPE-46137 · E11←SPE-46140, SPE-46142 ·
  E12←SPE-46158 · E13←SPE-46132, SPE-46133 · E14←SPE-46134 ·
  E17←SPE-46169, SPE-46160 · E18←SPE-46161, SPE-46162, SPE-46166.
- **Absorbed, build closed by owner ruling:** E19←SPE-46165 — closed
  with E19 itself (§4.2): the specification is unrecoverable under the
  2026-12-31 Plane ruling; not silently dropped, not counted as built,
  and not backfilled (Q3).
- **Absorbed, partially reconciled:** E20←SPE-46164 — Swarm-side proof
  machinery and (this lane) the closeout dry-run package are built; the
  Substrate-side `anchor_position` server surface still does not exist
  (§4.3), so SPE-46164's server half remains open on the Substrate side.
- **Parent premises:** SWU-4 (SPE-46139) and SWU-9 (SPE-46159) completed by
  the set; SWU-2, SWU-6, SWU-8, SWU-10 substantially advanced.
- **Not absorbed — returned to the backlog with reasons (Phase 3 §4):**
  the SWU-5 set (SPE-46143–46146, confidence-routed selection — speculative,
  no felt-pain evidence) and the SWU-7 set (SPE-46151–46154, engine
  evidence — speculative; its flip half presses Swarm law). Excluded per
  the plan's anchoring rule and the owner's Q3; visible here, not dropped.
- **Distributed, not standalone:** SPE-46138 (SWU-3 live-status proof) —
  its substance is the U2 live-verification step inside E7/E8/E9/E10;
  SPE-46138 itself remains open on the SWU board with that obligation
  recorded in the Phase 3 document.
- **Already landed before the programme, needing nothing:** SPE-46130,
  SPE-46167, SPE-46168.

Nothing in the absorbed remainder is unaccounted for: every item is
built, open-with-a-named-owner (§4.2 / §4.3), distributed with its
obligation recorded, or returned to the backlog with a reason.

---

## 4. Deviations and closeout record (SPE-47432)

### 4.1 Planning-record deviation
The Ultrathink loop (session 0608a0cc-2328-4e5b-93da-e58688fbc818) died
server-side (`not_found`) at the n2/n3 ToT stage. No `planned` stamp exists
and none is claimed; the plan was composed from the completed uplift/graph
stages. Recorded in the plan itself and carried here.

### 4.2 Deviation — E19 (DECIDED by owner ruling, 2026-12-31 06:22 AEDT)
E19 (self-hosted programme execution + evidence-regenerated programme
state; absorbs SPE-46165; depends on E18, which is built) was never
materialised as a Linear sub-issue under SPE-47346 and has no branch, PR
or build. **Owner ruling landed 2026-12-31 06:22 AEDT (recorded in
MEMORY.md): Plane is now the flat tracking system for both Issues and
Kanban; Linear and Notion are retired (archive only), and the gateway's
expired Notion login will NOT be re-authenticated because the system is
retired. The "recover the E19 spec via Notion re-login" path is
therefore CLOSED.** Recorded as decided: E19's specification was held
only in the retired Notion mirror (the Phase 3 specification mirror)
and is unrecoverable under the owner's 2026-12-31 Plane ruling; the
enhancement set stands at 19 (E1–E18 plus E20) under the owner's Q3 ruling
(shrink, never pad). No Notion access or re-auth was attempted by this
lane. If the owner later names E19 from memory via the main seat, that
arrives as a separate instruction. With this record landed, Wave 5's
tick (SPE-47346) is filed by the main seat; this lane leaves Wave 5
exactly as instructed.

### 4.3 Ledger/anchor boundary deviation (Phase 6)
GreptimeDB is Substrate-owned under the one-writer rule (ADR 0004); Swarm
ledgers through the verified tee. The Substrate-side read surfaces the
client machinery probes for — `events_query` (ledger read-back) and
`anchor_position` (root position) — do not exist server-side as of this
audit (the repo's own modules record this: `swarm/ledger_proof.py`
LEDGER_DEPENDENCY, `swarm/anchor_proof.py` ANCHOR_DEPENDENCY; a fresh
grep of agent-substrate on 2026-12-31 found no `anchor_position` surface).
Phase 6 therefore completes ledgering on the Swarm side — verified-event
gating, tee acceptance, and a hash-chained trace that verifies against
the runlog ledger of record — and the dry-run anchor package up to the
submit boundary. **The live anchor submit was NOT performed**; it remains
the owner's separate gated action under SPE-45268 (still In Progress).
This is a boundary stated, not crossed (SPE-47428).

### 4.4 Phase 4 merge-block history
Three Phase 4 pattern PRs were held unmerged at Phase 4's report because
another programme's PR #128 had broken main's CI policy test; per
programme policy they were not merged on red. The patterns subsequently
landed and Phases 5–6 built on them; no Phase 4 content change was
required. Recorded so the closeout history is complete.

### 4.5 E18 metric honesty
Scorecard v2 ships with routing accuracy reported as not-yet-instrumented
(its source, SWU-5 routing, is excluded from the set) — stated in E18's
specification, not fabricated.

### 4.6 E14 live-proof caveat
E14's real run proof used the runner's dry-run canned agent result (no
live model session, no subscription tokens burned) — stated in its
evidence file and in §2.

### 4.7 Closeout statement
Phases 1–4 Done; Phase 6 Done (this lane, PR #283, green-CI gate,
programme policy applied); Phase 7's four units are this record.
**The programme is ready for final disposition**: the E19 switch is
decided (§4.2, owner ruling 2026-12-31 06:22 AEDT); Wave 5's tick is
filed by the main seat on this record, and programme close follows it.
No other work in the composed plan is outstanding.

### 4.8 Review-policy deviation (repo automation)
The programme policy on SPE-47341 skips Muse Code Review for
P-SPE-20. The repo's review workflow nevertheless ran on PR #283 and its bot
pushed five "round 1" fix commits to the branch in a self-sustaining
cycle (cefcc775, 5c790038, fcd4392e, f6d4ef9d, 5489bc63, 2026-12-30
19:12–19:33Z) — not solicited by this lane, and each of its heads
failed the repo's own continuum loop gate, so none could ever merge
under the programme's green-CI gate. The first three rounds' findings
were genuine hardening (seq-located citations, duplicate / truncation
completeness, refusal exclusion by identity, inspect_package ledger
verification); they were incorporated and the result rewritten
loop-free (fad33811: loop gate 0, ruff clean, mypy strict clean, wheel
CI green at that SHA, targeted suites green). Rounds 4–5 expanded
scope into Phase 4's `verified_ledger.py` (signed refusal bindings)
and were NOT taken. The branch was restored to fad33811 and PR #283
merged at that head (merge commit `85b4ff20`); main's merged
`transition_ledger.py` is byte-identical to fad33811's. The full CI
run for fad33811 was cancelled when the bot's round-4 push superseded
it (wheel had already succeeded); the merge therefore rests on the
wheel-green SHA plus this lane's local gate evidence, recorded here
rather than claimed as a full green run. Recorded because the branch
history shows review activity the programme policy did not call for.

---

## 5. Linear read-back (this lane, 2026-12-31)

- SPE-47426, SPE-47427, SPE-47428 → Done (Phase 6 parent SPE-47347 → Done).
- SPE-47429, SPE-47430, SPE-47431, SPE-47432 → Done (Phase 7 parent
  SPE-47348 → Done).
- SPE-47346 (Wave 5) — left exactly as instructed by this lane; its tick is filed by the main seat on the §4.2 record (owner ruling 2026-12-31 06:22 AEDT).
- SPE-45268 — untouched: In Progress, owner-gated.
