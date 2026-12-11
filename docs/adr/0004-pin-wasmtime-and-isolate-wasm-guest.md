# ADR-0004. Pin wasmtime and isolate WASM guest

- **Status:** accepted
- **Date:** 2026-11-20
- **Deciders:** A03
- **Task:** T3742-arch

## Context and Problem Statement

v2.4 needs a sandboxed WASM guest without destabilizing the Rust toolchain (rustc 1.98.1) or the Python oracle.

## Decision Drivers

Reproducible builds; guest publish = false; no new first-party runtime

## Considered Options

- Floating wasmtime (rejected)
- in-process execution (rejected)

## Decision Outcome

Chosen option: "Pin wasmtime =50.0.2 and run the guest as wasm32-unknown-unknown via the gsd-sandbox host".

### Positive Consequences

- Deterministic guest execution; the toolchain never drifts under the oracle.

### Negative Consequences

- Pin bumps need a superseding ADR with a fresh parity run.

## Consequences

Plus: deterministic guest boundary; Minus: pin bumps need a new ADR
