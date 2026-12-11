# ADR-0009. Extend Graph Engineering with tracker mirrors and locked-manifest gates

- **Status:** accepted
- **Date:** 2026-11-25
- **Deciders:** A03
- **Task:** Tb26b-arch

## Context and Problem Statement

Tb26b-arch US-25..US-30 AC-49..AC-60 require tracker mirrors for 12 outstanding milestone phases, parent links, locked-manifest checks, pattern-violation gating, scheduler ready work and ready-order recomputation without changing prior US AC or NFR ids.

## Decision Drivers

12 Linear issues with 12 Notion pages and 1 link per issue; 12 parent links with 0 orphans; 0 lock drift with 1 deny verdict; promotion refused while violations remain; 4 ready tasks with 0 stalled at run start; cap 30 holds with wall-clock parity and 0 divergences; Python stays default engine; no new workflowz crates; no new infrastructure

## Considered Options

- leave v2.6 blueprint unchanged
- bind native symbols in one wave without parity gates
- flip Python default to Rust

## Decision Outcome

Chosen option: "Extend Graph Engineering with additive API 1.3.0 tracker mirrors and locked-manifest gates (L2)".

### Positive Consequences

- L2 scope: no new infrastructure; contract pinned by digest for A05/A06/A07/A08; 12 phases become auditable (1 link per issue, 0 orphans)

### Negative Consequences

- Linear free issue limit still applies (limit refusal records as tracker gap); unmeasured NFR budgets stay a blocker for A08/A10 measurement

## Consequences

Contract 1.3.0 adds 6 operations and 6 schemas additively with N-1 1.2.0 retained 30 days; 14 NFRs allocated at 100 percent coverage; tracker-mirror container added with fan-out at most 3 and acyclic layering; no new infrastructure so L2
