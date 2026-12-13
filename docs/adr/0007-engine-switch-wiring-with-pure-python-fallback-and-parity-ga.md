# ADR-0007. Engine-switch wiring with pure-Python fallback and parity gates

- **Status:** accepted
- **Date:** 2026-11-22
- **Deciders:** A03
- **Task:** T2484-arch

## Context and Problem Statement

Python stays default per GOAL; rollback via SWARM_PURE_PYTHON=1 and GSD_ENGINE=python must answer in one resolution step

## Decision Drivers

US-13 submit-vs-wait, US-16 Omp dispatch claude/grok/omp, US-18 stubs and fallback, US-19 signed evidence and rollback, AC-28/AC-36/AC-38

## Considered Options

- flip default to Rust
- ship selector without fallback
- keep selector with fallback

## Decision Outcome

Chosen option: "Keep Python as default engine and route native calls through a parity-gated selector with pure-Python fallback".

### Positive Consequences

- Rollback is one resolution step (GSD_ENGINE=python or SWARM_PURE_PYTHON=1 answers in Python, AC-38); no silent default flip can strand a run (AC-28).
- Stale or missing native builds warn per reason and answer in Python (AC-30, AC-36); the 18-entry stub file keeps imports honest (AC-34, AC-35).

### Negative Consequences

- The dual-engine surface (selector, stubs, fallback telemetry) must be maintained by both engines until parity closes every wave.
- Explicit Rust calls still fail closed (E-DEP/E-TIMEOUT) when the binary is missing or slow; only default routes fall back.

## Consequences

No silent default flip; stale or missing native builds warn and answer in Python; every merge carries signed evidence
