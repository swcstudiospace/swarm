# E12 — Ultrathink <-> Swarm two-way surface (contract v1)

P-SPE-20 Phase 5, E12 (absorbs SPE-46158). One pair, one seam:

| Direction | Surface | Contract |
|---|---|---|
| Ultrathink -> Swarm (planning feed) | `swarm/ut_surface.py`: `extract_uplift` / `compile_uplift` over the shared `swarm.graph_compiler` | `swarm/schemas/swarm.ut-uplift.v1.json` |
| Swarm -> Ultrathink (artefacts) | `.swarm/` convention (Swarm-owned, D-08; resolved by `swarm.paths.swarm_dir`): `plans/<correlation_id>.json`, `artifacts/<sha>.json`, `live.json`, `events.jsonl` | `swarm/schemas/swarm.plan.v1.json`, `swarm/schemas/swarm.artifact.v1.json` |

## Intake

A recorded Ultrathink session document carries `sessionId`,
`plan.graphId` and `graph.nodes[]`; node deps arrive under the
camelCase `dependsOn` key, sometimes as a stringified list
(`"['n1']"`). `extract_uplift` normalises that into the v1 envelope;
`compile_uplift` schedules it through the one shared compiler — there
is no second graph model. Malformed documents refuse with the typed
`SwarmError(E_INPUT)` (`ut-uplift-bad-shape: ...`); no edge is ever
guessed.

## Provenance

Every compilation record and plan record built from an uplift carries
`provenance = {source: "ultrathink-uplift", contract, contract_version,
session_id, graph_id}`. A plan record that cannot cite the uplift
session + graph id it came from is not a v1 record (the plan schema
requires both fields).

## Evolution

Additive fields only within v1. A breaking change bumps
`CONTRACT_VERSION`, adds a new schema file, and v1 readers keep
reading v1 records. The reader-side counterpart in claude-ultrathink
needs no change for v1: its trees' `.swarm/plans` / `.swarm/artifacts`
files are already the shapes these schemas pin (verified against a
real artefact record in the round-trip test suite,
`tests/test_ut_surface.py`).
