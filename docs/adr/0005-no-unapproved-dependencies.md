# ADR-0005. No unapproved dependencies

- **Status:** accepted
- **Date:** 2026-11-20
- **Deciders:** A03
- **Task:** T3742-arch

## Context and Problem Statement

Supply-chain risk across 22 crates and Python/JS deps during the quality sweep.

## Decision Drivers

SBOM on artifacts; license matrix; auditable diffs

## Considered Options

- Free dependency addition (rejected)
- vendoring everything (rejected)

## Decision Outcome

Chosen option: "Approve dependencies only via the workspace pins and deny.toml allowlist; any new first-party dependency needs an ADR".

### Positive Consequences

- Auditable, SBOM-backed supply chain across 22 crates.

### Negative Consequences

- Dependency onboarding needs an ADR and slows the sweep.

## Consequences

Plus: enterprise-grade supply chain; Minus: slower dependency onboarding
