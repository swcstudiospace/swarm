# Audit N5 — Unknowns blocking implementation (SPE-42106)

Ref: https://linear.app/swcstudio/issue/SPE-42106/n5-surface-unknowns-blocking-implementation
Date: 2026-12-01 · Wave n5 · read-only audit (no implementation, no tracker writes, no gates/formatters/tests)
Scope: exactly three target reads; every claim cites one of them; anything else is `unknown`.
Contract: no code edits; edit only this new file (file-disjoint with sibling Wave-2 lanes).

Target reads:

- `N1` = `docs/design/audit-n1-SPE42104.md` (§§0–9, U1–U12, D1–D10, PG-1…PG-9)
- `R` = `.planning/ROADMAP.md` (v2.4, phases 6–15 + 14.1–14.7, deps + status fields)
- `S` = `.planning/STATE.md` (frontmatter + Project State + run/pause registers)

Sibling kinship: N1 established the FSM–graph division as a **working assumption** (N1 §1) with
10 division rows, 9 pause guards (closed set), and 12 unknowns. N5 does not re-decide N1.
N5 converts every unknown that blocks implementation into a named **gate** (evidence or decision),
grouped in 4 clusters, each with an explicit **return path**. Implementation may start only when
every gate in the path it touches is green; otherwise it returns along the named path.

## 0. Settled rulings (do not relitigate)

Recorded here verbatim as the Wave-2 settlement; N5 adds no ruling and changes none.

1. **Reliability-first (q1).** Any ambiguity between liveness/progress and correctness resolves
   toward fail-closed pauses and explicit user decisions (N1 §0.1; T2 `handle_blocker`, retry
   ceiling, deferred-verification halt).
2. **FSM sole authority (q2).** Only one executor owns transition semantics (who may advance,
   pause, retry, skip). Graph/projections never advance state on their own (N1 §0.2).
3. **Strict additive (q3 default).** This doc adds a gating overlay only. It changes no workflow
   step, no ROADMAP phase, no STATE field, no gate (N1 §0.4).
4. **Pauses fixed (q4).** The pause set is closed (N1 §4, PG-1…PG-9). No new pause kind is added
   by this audit; every gate below that needs a human resolves through an existing PG guard,
   never a new one.

Consequence: any implementation proposal that requires a new pause kind, a second transition
authority, a liveness-over-correctness shortcut, or a non-additive change is out of scope and
returns via `R-USER` (see §5) before design begins.

## 1. Cluster A — Terminology: what the contested words name

Why this blocks implementation: code cannot declare a module, type, or import named
`workflowz`, `Graph`, or `intent dimension` until the referent of each word is fixed. N1 is
explicit that none of these names appears in its four target files (N1 §8 U2/U9; N1 §1 status
"working assumption only"). R and S likewise never use the words "workflowz", "Ultrathink", or
"intent dimension" (R phase headers use `Depends on`/`Goal`/`Status`; S uses phase/pause/decision
registers). Any implementer guessing a referent risks building the wrong seam.

| # | Unknown | Gate (type + pass condition) | Return path on red |
|---|---|---|---|
| A1 | `workflowz` referent. Candidate readings: (a) the ROADMAP phase-DAG projection itself (N1 §5); (b) a not-yet-read DAG module/schema (N1 U2); (c) a runtime scheduler (S "swarm means the concurrent job runtime", 2026-10-22 clarification). N1 marks it unknown (N1 §8 U2). | **D-A1 (decision gate).** A user/owner ruling names exactly one referent and records it in STATE Decisions. PASS = one sentence + stable ID quoted by the implementer. | `R-USER` via existing PG-2/PG-3 ask (grey-area acceptance, N1 §4). No code until ruled. |
| A2 | `intent dimension`. The phrase appears only in the SPE-42106 brief; it has no definition in N1, R, or S. Candidate readings: (a) a new axis orthogonal to FSM-state × graph-node (e.g. why/intent vs. what/order vs. how/fsm-step); (b) a relabel of existing CONTEXT goal/success-criteria fields (R per-phase `Goal`, T2 `roadmap.get-phase` per N1 §5.1); (c) a prompt-scope tag. | **D-A2 (decision gate).** Owner rules (a)/(b)/(c) and, if (a), gives the axis its enumerated values. PASS = written definition + value list, or "no such dimension; use (b)". | `R-USER` (grey-area acceptance, PG-1). Implementer must not invent values. |
| A3 | `Ultrathink` / FSM-owner naming. N1 §1 assumes "Ultrathink owns FSM execution semantics" but records status "absent from T1–T4; reconstruction hypothesis" (N1 §8 U9). S names an "ultrathink session" only as a run record (S Run Log), never as a code owner. | **E-A3 (evidence gate).** Cite the repo path that owns transition semantics (file + exported symbol), or record "no such module; FSM is convention-only". PASS = path or explicit absence statement. | `R-EVIDENCE`: return to repo search (one bounded grep for transition/dispatch symbols); if still absent, escalate as `R-USER` to accept convention-only FSM. |

Cluster A exit rule: no artifact may use the words `workflowz`, `Graph module`, or `intent
dimension` as a component name until D-A1 and D-A2 are ruled and E-A3 is answered. Drafts may
quote them only as unresolved terms with gate IDs attached.

## 2. Cluster B — Architecture: Graph-module boundary vs FSM

Why this blocks implementation: N1's division table (D1–D10) assigns every concern to an FSM
side or a graph side, but both sides are projections of the same files (N1 §6: STATE = FSM
projection, ROADMAP = graph projection, per-node files = evidence). Without a pinned seam, an
implementer cannot know which module enforces what, and risks creating the second transition
authority forbidden by ruling q2.

| # | Unknown | Gate (type + pass condition) | Return path on red |
|---|---|---|---|
| B1 | Graph-module boundary. Where the phase-DAG lives as code: is it the ROADMAP markdown itself (R headers + `Depends on` edges, N1 §5.2), a parser/query layer (`roadmap.get-phase`, N1 U5), or a dedicated module (N1 U2)? R shows only the data (18 phases, linear `Depends on` chains, inserted 14.1–14.7); no module path is in scope. | **E-B1 (evidence gate).** Cite the module + schema that parses/validates R headers, or rule "markdown is the schema; parser is shell queries". PASS = path + grammar reference (cf. N1 §5.1 number grammar `12A`, `23.1.2`) or explicit absence. | `R-EVIDENCE` (bounded repo read of `roadmap.*` impls per N1 U5); then `R-USER` if no owner found. |
| B2 | Transition-authority seam. N1 D5/D9 place authority in `transition.md` + pstack gate + STATE append-only lines (N1 §3 rows GATE_PSTACK/ROUTE/TRANSITION). The bodies (`transition.md`, `Skill(gsd-execute-phase --no-transition)`, dispatcher records) were not read (N1 U3/U6/U7). Who exactly fires a transition, and what atomicity the STATE append has, is therefore unproven. | **E-B2 (evidence gate).** Produce `transition.md` body + the writer identity for STATE lines (N1 §6 Writer column) + atomicity statement (append-only vs rewrite). PASS = three citations or marked gaps with IDs. | `R-EVIDENCE` (read the three bodies); any authority ambiguity returns `R-USER` under q2 (FSM sole authority may not be split by implementer fiat). |
| B3 | Projection-rule direction. N1 §6 rule "artifacts decide": when STATE/ROADMAP prose disagrees with phase artifacts, artifacts win and projections are rewritten. R and S both assert this pattern (R checkpoint "Exact ledger: STATE and POSTRUN"; S "Artifacts decide" discovery note), but neither states the rewrite procedure (who rewrites, in what order, with what lock). | **D-B3 (decision gate).** Owner confirms or amends the artifacts-decide rewrite procedure, including serialization (S Run Log serial order; R "Main owns serialized verification"). PASS = ordered procedure or "manual only, no concurrent writers". | `R-USER` (grey-area, PG-1). Concurrent-writer designs are out of scope until ruled. |

Cluster B exit rule: any design that moves transition authority, adds a writer, or inverts the
artifacts-decide direction fails q2/q3 and returns `R-USER` without implementation.

## 3. Cluster C — Missing implementation evidence (FSM + graph)

Why this blocks implementation: N1 §8 lists every body the division depends on but did not read.
Each row below is one N1 unknown converted to a gate. An implementer that codes against the
candidate labels in N1 §3 (INIT/DISCOVER/GATE_PSTACK/…) without these bodies is coding against
audit labels, not repo behavior — N1 §3 warns they are "candidate states only".

| # | Unknown (N1 ref) | Gate (type + pass condition) | Return path on red |
|---|---|---|---|
| C1 | Actual FSM source module: states, transition function, guard predicates (N1 U1). | **E-C1.** Cite file + state enum + guard predicates, or record "no FSM module; lifecycle is T2 prose + per-step shell checks". PASS = path or explicit absence. | `R-EVIDENCE` (bounded search); absence → `R-USER` to accept prose-FSM and forbid inventing one. |
| C2 | `transition.md` body (N1 U3; N1 D5/D6 routing depends on it). | **E-C2.** Quote the routing table (status → edge) verbatim. PASS = cited table or "unread; ROUTE semantics taken from T2 §3d prose only". | `R-EVIDENCE` (single-file read). No paraphrase-as-authority. |
| C3 | Skill bodies invoked via `Skill()` (N1 U7: discuss/plan/execute/review/audit/complete/cleanup/verify-work). | **E-C3.** Per skill used by the implementation path: cite path + entry contract (inputs/outputs/artifacts written). PASS = one row per skill or explicit "not in path" exclusion. | `R-EVIDENCE` (read only the skills on the path); unread skills stay out of the design. |
| C4 | Query + playbook implementations: `init.*/roadmap.*/verification.*/config-get/dispatch-should-flatten/commit` (N1 U5); `dispatchPhasePlaybook/playbookForStage/fleetStageFor/resolveFleetOutcome` + `src/pstack/*` (N1 U6). | **E-C4.** Cite implementation path per query/playbook on the path, or mark "shell-contract only". PASS = path per item or explicit shell-boundary statement. | `R-EVIDENCE`; shell-boundary items may not be reimplemented behind the interface. |
| C5 | Graph module / schema (N1 U2; Cluster B B1 code side): node/edge types, insertion rule for 14.x phases (R shows insertion; N1 §5.4 notes dynamic re-read but no author). | **E-C5.** Cite schema (fields, edge grammar, insertion writer). PASS = schema or "ROADMAP markdown is the schema; insertion is manual edit". | `R-EVIDENCE`, then `R-USER` if insertion authority is unclear (cf. N1 T4 q1 "run never adds phases"). |
| C6 | Templates: `autonomous-smart-discuss.md`, `autonomous-ui-design-contract.md`, `minimal-context.md` (N1 U4); `response-language-directive.md`, `agent-skills-bootstrap.md`, converge-* steps (N1 U8). | **E-C6.** Cite template path per DISCUSS/PLAN input the path uses. PASS = path or "template not on this path". | `R-EVIDENCE` (read only on-path templates). |

Cluster C exit rule: every implementation plan lists its E-C1…E-C6 dispositions in a table;
any cell not PASS constrains the design to exclude that body (prose-only behavior, no
reimplementation, no signature change).

## 4. Cluster D — Missing persistence / operational constraints

Why this blocks implementation: even with terminology (A), seam (B), and bodies (C) settled,
an implementer still needs the durability and operating envelope: who writes STATE/ROADMAP,
under what concurrency, and under which operational ceilings (quiet-host A2, retry ceiling,
pstack lifecycle, cancel bounds). R and S state fragments of this envelope but no single
contract; N1 marks current-tree truth and out-of-range artifacts unknown (N1 U10/U11/U12).

| # | Unknown | Gate (type + pass condition) | Return path on red |
|---|---|---|---|
| D1 | Persistence write authority + concurrency. N1 §6 names writers ("autonomous loop append-only", "pstack host emits, loop appends") and S frontmatter carries `state_head`/progress, but atomicity, lock order (STATE vs ROADMAP vs POSTRUN), and concurrent-writer policy are unstated. R asserts "Main owns serialized verification" and S Run Log is serial; no lock file is cited. | **D-D1 (decision gate) + evidence.** Owner confirms: single-writer identity, append vs rewrite per file, and "no concurrent writers" (or the lock). PASS = three answers + citation of one serial-order source (S Run Log or R Main-owns line). | `R-USER` (grey-area, PG-1). Until ruled, designs assume single-writer serial append; any background/parallel writer is out of scope. |
| D2 | Current-tree truth of R/S quantitative claims (N1 U10: build/test counts, commit SHAs, Notion/Linear state, PR numbers). R and S quote scoped evidence with SHAs and suite totals (R checkpoint lines; S baseline/run records) but N1 performed no re-verification by contract. | **E-D2.** Re-run or re-read the exact claim the path depends on (one command or one artifact diff), or mark "historical; not relied upon". PASS = fresh citation or explicit non-reliance. | `R-EVIDENCE` (narrowest re-check: one suite, one SHA, one ledger row). Never carry a stale number into a gate threshold. |
| D3 | Out-of-range artifacts (N1 U11): STATE lines beyond returned ranges; anything under `.planning/phases/`, `milestones/`, `research/`, `graph-module/`. | **E-D3.** List the paths the implementation reads; any path outside the three target reads gets one line: read-and-cited or excluded. PASS = closed read list. | `R-EVIDENCE` (bounded read of listed paths only). Unlisted paths are not authority. |
| D4 | Operational envelope: A2 quiet-host baseline rule (S P-A2/P-U5; R D-P21 strict `p50<1.00 AND p95<1.00`, quiet S6 before ship, S7 approval/rollback); retry ceiling 3 → `needs_human` (N1 PG-9; S Run Log); pstack lifecycle `running/degraded/skipped`, bypass `ULTRATHINK_PSTACK=0` byte-identical legacy (N1 D9); cancel bound 500 ms slices in 3 s force-drop (S 2026-10-23 reconciliation). | **D-D4 (decision gate).** Owner confirms which envelope items bind this implementation (A2? retry ceiling? pstack mode? cancel bound?) with values copied verbatim from R/S. PASS = bound-table with one source citation per row. | `R-USER` (validation request, PG-3/PG-9). No threshold may be loosened, relabelled (`gaps_found` never relabelled per R 14.4 rule), or "moderate-load accepted as quiet" without an explicit user ruling (cf. S D1 deviation precedent). |
| D5 | Repo-fact closure (N1 U12): any path, API, or config not visible in N1/R/S. | **E-D5.** Every repo fact in the design carries one citation (path:line or command output). PASS = zero uncited facts; the rest sit under an explicit UNVERIFIED heading, never in the authority chain. | `R-EVIDENCE`. Uncited facts are cut, not footnoted into authority. |

Cluster D exit rule: the design's persistence section names its writer, lock assumption, and
envelope table (D1/D4); its evidence section carries a closed read list (D3), fresh-or-non-relied
numbers (D2), and zero uncited repo facts (D5).

## 5. Return paths (normative)

Three return paths, no others. Every gate above names one.

- **`R-EVIDENCE`** — bounded read-only return. Read the single named body/path/command, cite it,
  re-evaluate the gate. Scope: one file or one command per return; never a sweep. If the body
  does not exist, record the absence explicitly (absence is a finding, not a failure) and, where
  the gate requires, continue to `R-USER`. Successor: gate PASS with citation, or escalation to
  `R-USER`.
- **`R-USER`** — human-decision return through an existing pause guard (PG-1 grey-area, PG-2
  blocker, PG-3 validation, PG-9 retry-ceiling; N1 §4). The ask quotes the gate ID, the options
  (with the N1/R/S default named where one exists, e.g. q3 strict-additive default), and the
  resume record location (STATE Pause register / CONTEXT answer table). No new pause kind is
  created (q4). Successor: ruled PASS with decision ID (D-*) recorded in STATE Decisions.
- **`R-SCOPE`** — cut-line return to A01/owner. Used when a gate reveals the work needs a
  non-additive change, a second authority, a new pause, or >20% committed-scope movement
  (A02 change-control ceiling). The design stops; the scope question (drop, defer, or new
  phase owned by the requester — cf. N1 T4 q1 "run never adds phases") goes to the owner.
  Successor: rescoped assignment, never silent narrowing.

Precedence: q1 reliability-first overrides schedule pressure on every path; q2 forbids any
return that invents a parallel transition authority; q3 keeps every return additive (no step,
phase, field, or gate is rewritten as a side effect of answering); q4 forces every human ask
into PG-1…PG-9.

## 6. Verification performed (this audit)

- [x] N1 read in full (§§0–9; D1–D10; PG-1…PG-9; U1–U12). Every N1 unknown appears in exactly one N5 cluster (A1←U2/U9, A3←U9, B1←U2, B2←U3/U6/U7, B3←§6-rule, C1←U1, C2←U3, C3←U7, C4←U5/U6, C5←U2, C6←U4/U8, D2←U10, D3←U11, D5←U12).
- [x] R read (milestone framing, phase headers + `Depends on` + Status/Plans lines, 14.4/14.6/15 checkpoints, D-P21/D-P43/D-P47 ledgers, strict `gaps_found` rule).
- [x] S read (frontmatter + Project State + Decisions + run/pause registers + envelope values: A2 watchers, retry ceiling, pstack lifecycle, cancel bound).
- [x] No implementation, no code edit, no tracker write, no gate/formatter/test invocation. Only file written: this doc.
- [x] No new pause kind introduced; every `R-USER` cites an existing PG guard. No solution design beyond gate pass conditions (A02 boundary: what and how-well, never how).

## 7. Counts & deliverable

- Clusters: **4** (A terminology 3 items; B architecture 3 items; C evidence 6 items; D persistence/operations 5 items).
- Gates: **17** (D-type decision: A1, A2, B3, D1, D4; E-type evidence: A3, B1, B2, C1–C6, D2, D3, D5). Every item has exactly one gate; every gate names exactly one return path.
- Settled rulings recorded: **4** (q1 reliability-first, q2 FSM sole authority, q3 strict additive, q4 pauses fixed).
- Return paths: **3** (`R-EVIDENCE`, `R-USER`, `R-SCOPE`), precedence per §5.
- Path: `docs/design/audit-n5-SPE42106.md` (new file; only file written).
