# ADR-0011. Add enterprise pattern catalog, shared shelf and governance gate for self-improving swarm

- **Status:** accepted
- **Date:** 2026-11-26
- **Deciders:** A03
- **Task:** T5059-arch

## Context and Problem Statement

T5059-arch US-37..US-42 AC-73..AC-84 require enterprise patterns, GSD traceability, graph engineering and self-improving swarm without changing prior IDs

## Decision Drivers

catalog pattern first; every NFR bound; no new infrastructure; Python default; 30-worker cap holds

## Considered Options

- Add 6 additive operations on API-GsdQualityGate (L2, chosen)
- new service for shelf (L3 novel infrastructure, rejected)
- breaking change to existing creator ops (L3 breaking, rejected)

## Decision Outcome

Chosen option: "Extend with additive API 1.5.0 enterprise surface (L2): pattern catalog with owner and review record and 0 high-severity violations; GSD phase mirrors 12 Linear issues with 0 duplicates and 0 orphans; graph status with ready order, stalled nodes and owner per node at p95 under 100ms; shared shelf searchable with 1 row per capability and 0 duplicates; 10 improvement proposals with session links and 0 dangling; promotion gate refused on 1 high-severity finding with 1 approval record; Python default, native 18, cap 30".

### Positive Consequences

- Pattern catalog gives every codebase 1 owner and 1 review record per entry (AC-73) with 0 high-severity violations across 1 scan (AC-74); GSD mirrors stay traceable end to end.
- Operations are additive only; consumers pinned by digest keep working; N-1 1.4.0 remains for 30 days.

### Negative Consequences

- New containers are L2 container views only — no new service, no new dependency; Shelf governance depends on A10/A08 measurement before promotion.
- Pattern catalog and shelf entries remain authoritative only while owners keep review records current.

## Consequences

Contract 1.5.0 adds 6 operations additively; 24 NFRs at 100 percent; 3 containers at fan-out at most 3 and acyclic
