# ADR-0001. Python canonical oracle; Rust parity-gated

- **Status:** accepted
- **Date:** 2026-11-20
- **Deciders:** A03
- **Task:** T3742-arch

## Context and Problem Statement

v2.4 brings a 22-crate Rust workspace and WASM guest alongside the Python swarm runtime. Behavior must not change silently when crates graduate.

## Decision Drivers

AC-5 zero divergence; AC-6 and AC-16 engine stays python; US-3 scheduler closure on parity evidence

## Considered Options

- Dual-run without oracle (rejected)
- flip default to Rust now (rejected: permission)

## Decision Outcome

Chosen option: "Keep Python as canonical oracle; admit Rust only with parity evidence and never flip the default without an approval record".

### Positive Consequences

- Single behavioral truth; every Rust crate is judged against the Python oracle before it ships.

### Negative Consequences

- Rust cannot become the execution default until parity evidence plus an approval record exist.

## Consequences

Plus: single truth for behavior; Minus: Rust cannot be the execution default until evidence plus approval
