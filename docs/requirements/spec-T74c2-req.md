# Requirements Spec — T74c2-req Graph Engineering (req.spec)

Status: VALIDATED for downstream architecture. Task result state is IN_REVIEW; VALIDATED denotes the publish-gate marker defined in `a02-requirements--publish-gate`.

## Scope

The Graph Engineering module shall decompose a large assignment into subtasks with explicit predecessors and validate zero cycles and zero dangling links. Ready subtasks shall run concurrently up to 30 workers. Individual and shared capabilities for 30 agents shall return identical outcomes from both engines with zero divergence cases. The binding inventory shall count 394 principal entries and 25 shared entries with 18 bound symbols and 376 gaps. Ultrathink orchestrate requests shall produce 1 task record and 1 plan record and 1 result record for 1 correlation id. Formatting and lint checks shall report 0 findings across 22 crates.

## Assumptions

- Python remains the default engine on every route. Evidence: `docs/rust-core.md` section 3 and root `Cargo.toml` pins.
- Concurrency cap is 30 threads or workers per session. Evidence: `docs/inventory.md` "Concurrency cap ≤ 30" and `crates/concurrency/src/execution.rs` `MAX_WORKERS = 30` (repointed in U23 from the deleted standalone `rust/` crate).
- The 394-entry inventory, 25 shared entries, 18 native symbols and 376 gaps are authoritative counts. Evidence: `docs/adr/0006-graph-engineering-pyo3-binding-waves-for-the-394-tool-invent.md` and `docs/inventory.md` section "swarm._native exports: 18".
- No 31st agent is introduced. Evidence: `docs/inventory.md` "Out of scope".

## Prioritization

Prioritization method for the new tranche is MoSCoW. WSJF input values from stakeholders remain absent; no values were invented. Must: US-20 decomposition, US-21 binding inventory, US-22 capability parity, US-23 Omp handling. Should: US-24 quality repetition after each upgrade.

## Traceability

Each story links to 2 acceptance criteria and each NFR links to 1 verifier check. Coverage total 33 requirements with 33 covered. Link file: `docs/requirements/traceability.md`. NFR detail: `docs/requirements/nfr.md`.

## Evidence

- Per-story INVEST score 6 with zero failed checks.
- Duplicate scan across 24 stories: pair_count 0.
- Structure scan: 10 criteria with zero missing Given/When/Then blocks.
- Testability: 10 automated criteria with zero manual-only criteria.
- NFR categories present: a11y, compliance, i18n, perf, security with 1.0 coverage.
