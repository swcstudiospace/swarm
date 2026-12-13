# ADR-0003. Recover WIP quality tests before phase work

- **Status:** accepted
- **Date:** 2026-11-20
- **Deciders:** A03
- **Task:** T3742-arch

## Context and Problem Statement

The dirty tree holds 16 untracked quality test files (tests/test_quality_*.py, web/quality-L21.test.mjs, crates/gsd-runtime/tests/quality_L02.rs) that evidence quality before recovery.

## Decision Drivers

AC-1 five untracked quality test files with 0 lost; US-1 no evidence lost on branch recovery

## Considered Options

- Stash and ignore (rejected)
- delete (rejected: destroys evidence)

## Decision Outcome

Chosen option: "Inventory every untracked quality test, record a verdict, and recover into versioned paths before starting phase work".

### Positive Consequences

- No quality evidence is lost on branch recovery; every untracked test gets a verdict (AC-1).

### Negative Consequences

- Phase work stays blocked until the WIP inventory is green.

## Consequences

Plus: no quality evidence lost; Minus: phase start blocked until inventory is green
