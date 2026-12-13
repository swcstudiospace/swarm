# ADR-0002. All-green CI gates merges to main

- **Status:** accepted
- **Date:** 2026-11-20
- **Deciders:** A03
- **Task:** T3742-arch

## Context and Problem Statement

Brief demands merge only after all-green CI on branch feat/v2.4-rust-wasm-core; red CI must never reach main.

## Decision Drivers

AC-15 all-green verdict; US-8 main stays stable; zero credential findings (NFR-S1)

## Considered Options

- Merge on partial green (rejected)
- direct push (rejected)

## Decision Outcome

Chosen option: "Require a recorded all-green CI verdict (AC-15) and a draft PR before any merge to main".

### Positive Consequences

- Main stays stable; secret and credential scans run on every merge diff.

### Negative Consequences

- Merges wait on CI; a flaky gate blocks delivery until fixed.

## Consequences

Plus: main stable, secret scan enforced; Minus: slower merges, CI must be trustworthy
