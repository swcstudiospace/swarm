# OMP reuse optimisations — SPE-41935 (q2 = scaffold template)

Status: design doc only. No code changes to `omp/src/*`, `omp/test/*`,
`web/src/*`; no edits to `docs/requirements.md`; no gates/formatters/test
runs (orchestrator verifies). Companion to `docs/omp-reuse.md` (FSM + Graph
reuse contracts, the normative-oracle list). Refs SPE-41935.

Edge constraint: OMP is a TS host-extension. Nothing here installs
anything globally, touches `PATH`, shells, or services. All three
candidates run inside the existing host + repo toolchain.

## 1. Candidate C1 — phase scaffold template (q2, this slice's pick)

A copy-paste phase scaffold: `CONTEXT` / `PLAN` / `SUMMARY` sections
plus a `STATE` / `ROADMAP` checklist. Pure markdown, zero imports.

Template (normative copy — also embedded as the runnable example in
`web/tool-creator-t6dc4.test.mjs` header):

```markdown
# Phase <n> — <goal>

## CONTEXT
- Graph ID: <graph-id> (immutable once set)
- Upstream: <satisfied task ids / rows>
- Inputs: <files, tracker rows, decisions>

## PLAN
1. <step> → <owner agent> → <artifact>
2. <step> → <owner agent> → <artifact>

## STATE / ROADMAP checklist
- [ ] STATE row matches tracker status (STATE > tracker on dispute)
- [ ] ROADMAP phase marked with matching status
- [ ] Graph ID set on every created row, never edited afterwards
- [ ] Re-run is a no-op (duplicate-suppressed) on byte-identical fields

## SUMMARY
- Completed: <facts>
- Remaining: <next steps>
- Decisions: <decision + rationale>
- Open questions: <unresolved>
```

Manual-step reduction: ~6 manual steps per phase → ~1 (fill + tick
checklist). Estimate: eliminates the "what sections / what checklist"
recall on every phase kickoff. Compat risk: **lowest** — additive docs
only, no import surface, no behaviour change; worst case is a stale
template, fixed by editing one file.

## 2. Candidate C2 — tracking helper lookup-or-create (idempotent, Graph-ID dedup)

A thin helper around the existing tracker adapter
(`swarm/fake_tracker.py::create_or_return` semantics): query by Graph ID
exact match first, then by node/step key; hit → update in place; miss →
create exactly one row with the Graph ID set at creation and immutable
afterwards; byte-identical replay → no-op counted as
`duplicate-suppressed` (mirrors §2.4 / §5 of `docs/omp-reuse.md` and §5
of `docs/design/tracker-link-SPE41927-41930.md`).

Manual-step reduction: ~4 steps per row (search → compare → decide
create/update → verify) → ~1 helper call. Estimate. Compat risk:
**medium** — touches write-path semantics; must preserve
`create_or_return` dedup contract (`deduped` flag, lost-reply retry
replays the same key) and never invent a second key per retry; needs
contract tests before rollout.

## 3. Candidate C3 — quality-gate wrapper pinned to existing scripts

A single entry point that runs the already-existing gates in a fixed
order and reports pass/fail per gate — no new gate logic. Pinned set
(example pin; exact set confirmed at implementation):
`scripts/qa_gate.py`, `scripts/code_checks.py`,
`scripts/fe_a11y_check.py`. Pin = name + relative path + invocation as
documented in-repo; the wrapper adds no flags and edits no pipelines
(A11 owns pipelines).

Manual-step reduction: ~3 invocations + output collation → 1 command.
Estimate. Compat risk: **low behaviour, medium maintenance** — the
wrapper changes no gate outcome, but a renamed/changed script breaks the
pin; mitigation is fail-closed (`E-DEP`, names the missing script)
rather than skipping the gate.

## 4. Comparison

| Candidate | Manual steps saved (est./phase) | Compat risk | Failure mode |
|---|---|---|---|
| C1 scaffold template | ~5 (6 → 1) | Lowest — docs only | Stale template; fix in one file |
| C2 lookup-or-create | ~3/row (4 → 1) | Medium — write path | Duplicate rows if dedup key drifts; needs contract tests |
| C3 gate wrapper | ~2 (3+collation → 1) | Low behaviour / medium pin-rot | Missing script → fail closed `E-DEP`, never skip |

Estimates are planning figures, not measurements.

## 5. Recommended order: scaffold-first

1. **C1 now** — zero compat surface, immediate toil reduction, and it
   standardises the `STATE`/Graph-ID discipline that C2 automates.
2. **C2 next** — automate the checklist's idempotency rule once the
   template has proven the field set (Graph ID, parent links,
   duplicate-suppressed counting).
3. **C3 last** — wrap the gates once phases are uniform, so the wrapper
   collates one predictable output shape.

Rationale: each step narrows the manual surface the next step
automates; reversing the order would pin automation onto an
unstandardised phase shape.

## 6. Runnable example

`web/tool-creator-t6dc4.test.mjs` header carries a self-contained,
dependency-free scaffold example (`omp-reuse scaffold example
(SPE-41935)` test): builds the C1 sections from `{ phase, goal,
graphId }`, asserts the `CONTEXT`/`PLAN`/`SUMMARY` headings plus the
four `STATE`/`ROADMAP` checklist lines, and asserts re-rendering the
same input is byte-identical (duplicate-suppressed no-op). Run:
`node --test web/tool-creator-t6dc4.test.mjs`. No `web/src/*`,
`omp/src/*`, or `omp/test/*` changes; no installs.

## 7. What this slice did not do

- Zero edits to `omp/src/*`, `omp/test/*`, `web/src/*`,
  `docs/requirements.md`.
- Zero global installs, `PATH`/shell/service changes.
- Zero tracker writes, zero gate runs; gates/formatters skipped for the
  orchestrator to verify.
