# ADR-0006. Graph Engineering PyO3 binding waves for the 394-tool inventory

- **Status:** accepted
- **Date:** 2026-11-22
- **Deciders:** A03
- **Task:** T2484-arch

## Context and Problem Statement

394 principal tools and 25 shared entries face 18 native symbols; binding order must follow evidence not enthusiasm

## Decision Drivers

US-9 inventory, US-10 error identity, US-11 secret parity, US-14/US-15 pack parity, AC-17/AC-18 coverage counts

## Considered Options

- bind all 394 tools at once
- bind in four parity-gated waves
- leave gaps unbound

## Decision Outcome

Chosen option: "Bind the 394-tool inventory in four parity-gated waves starting from the 18-symbol native surface".

### Positive Consequences

- Wave order is auditable: Wave 1 error/retry and secret/claim parity (AC-19..22), Wave 2 concurrency (30 cap, diamond order, submit/wait AC-23..26), Wave 3 pack parity 30 principal + 25 shared (AC-27..30), Wave 4 Omp dispatch, gates, stubs and signed evidence (AC-31..38).
- Gaps stay countable (18 native vs 376 gaps, AC-18) until parity evidence closes each pack; no tool changes engine implicitly.

### Negative Consequences

- 376 of 394 principal tools remain Python-only until their wave closes; consumers must not assume native coverage beyond the 18 bound symbols.
- Each wave adds parity-harness cost (golden inputs per pack, 100 secret-span cases, 20 retry samples) before the next wave starts.

## Consequences

Wave order is auditable; gaps stay countable until parity evidence closes them; no tool changes engine implicitly
