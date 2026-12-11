# ADR-0010. Add self-improving tool creator with specialist register

- **Status:** accepted
- **Date:** 2026-11-26
- **Deciders:** A03
- **Task:** T6dc4-arch

## Context and Problem Statement

T6dc4-arch US-31..US-36 AC-61..AC-72 require self-improvement without changing prior IDs

## Decision Drivers

- TBD

## Considered Options

- Extend with additive API 1.4.0 creator surface (L2): 30-agent reachability, 10-gap listing, register rows with owner and test record, revisions at 0 regressions and 0 divergences, 1 specialist per domain at cap 30, promotion gated on 0 high-severity findings; Python default, native 18, no autonomous execution

## Decision Outcome

Chosen option: "Extend with additive API 1.4.0 creator surface (L2): 30-agent reachability, 10-gap listing, register rows with owner and test record, revisions at 0 regressions and 0 divergences, 1 specialist per domain at cap 30, promotion gated on 0 high-severity findings; Python default, native 18, no autonomous execution".

### Positive Consequences

- TBD

### Negative Consequences

- TBD

## Consequences

Contract 1.4.0 adds 6 operations additively; 19 NFRs at 100 percent; 2 containers at fan-out at most 3 and acyclic
