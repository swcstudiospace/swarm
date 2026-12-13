# ADR-0008. Specialize graph-engineering module for parallel dispatch

- **Status:** accepted
- **Date:** 2026-11-23
- **Deciders:** A03
- **Task:** T74c2-arch

## Context and Problem Statement

T74c2-arch US-20..US-24 AC-39..AC-48 require explicit predecessor graphs, native binding inventory, zero-divergence parity and ultrathink orchestrate records without changing US AC or NFR ids.

## Decision Drivers

US-20 decomposition with zero cycles and dangling links; US-21 inventory 394 entries with 18 native symbols and 376 gaps across 30 agents; US-22 zero divergence across 376 entries; US-23 ultrathink orchestrate traceability; US-24 quality repeat with 0 findings; NFR-P3 p95 under 100ms; NFR-S3 0 leaks across 376 entries; Python stays default engine; cap 30 workers.

## Considered Options

- leave v2.5 blueprint unchanged
- bind native symbols in one wave without parity gates
- flip Python default to Rust

## Decision Outcome

Chosen option: "Specialize graph-engineering module for parallel dispatch with additive API 1.2.0".

### Positive Consequences

- L2 scope: no new infrastructure; contract pinned by digest for A05/A06/A08.

### Negative Consequences

- 376 gaps stay Python-only until each wave closes with 0 divergences.

## Consequences

Graph-engine container added with fan-out at most 3 and acyclic layering; contract 1.2.0 adds 6 operations and 6 schemas additively with N-1 1.1.0 retained 30 days; 9 NFRs allocated at 100 percent coverage; 376 gaps stay countable until parity closes each pack; no new infrastructure so L2.
