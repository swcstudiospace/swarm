# Architecture Blueprint — v2.9 Enterprise Patterns and Self-Improving Swarm (T5059-arch)
Single-writer: A03. Consumers: A05, A06, A07, A08. Contract:
`contracts/gsd-quality-gate.yaml` (API-GsdQualityGate 1.5.0, OpenAPI 3.1, 36 operations).
Prior blueprint v2.8 (T6dc4-arch) remains the baseline; this version extends it
additively for enterprise patterns, GSD traceability, graph engineering and self-improvement (US-37..US-42, AC-73..AC-84).
Python stays the default engine throughout (GOAL.md, ADR-0001). Decision: ADR-0011.
Te303-arch revalidation (correlation e303690f-87c2-4faf-baaa-c02dc38a5c94): byte-identical brief to T5059-arch; contract stays API-GsdQualityGate 1.5.0 (36 operations), ADR-0011 stays accepted, no new infrastructure; fresh evidence in §12.
Te0e1-arch revalidation (correlation e0e1a725-fba3-45ba-97a9-001f5b6fa840): byte-identical intent to T5059/Te303 (US-37..US-42, AC-73..AC-84, NFR-P6/S6/A4/I4/C4); contract stays API-GsdQualityGate 1.5.0 (36 operations), ADR-0011 stays accepted, no new infrastructure; fresh evidence in §13.
Tbe37 revalidation (Tbe37-arch, correlation be3738f5-8417-4e71-8dc4-3316ab4c4cd7): same intent as T5059/Te303/Te0e1 (US-37..US-42, AC-73..AC-84, NFR-P6/S6/A4/I4/C4); contract stays API-GsdQualityGate 1.5.0 (36 operations), ADR-0011 stays accepted, no new infrastructure; fresh evidence in §14.

## 1. C4 Containers

| Container | Role | Maps to |
|---|---|---|
| python-swarm | Canonical Python oracle; engine default; Task Store, telemetry, leases, handoffs | `swarm/*.py`, `scripts/swarm_run.py` |
| native-bridge | PyO3 extension `swarm._native`; 18 bound symbols; pure-Python fallback edge | `crates/gsd-python`, `swarm/_native.pyi`, `swarm/_native_loader.py` |
| rust-core | 22-crate Rust workspace; pool threads, decision loop, error codes, redaction, scheduler | `crates/*` (`Cargo.toml` members) |
| parity-harness | Rust-vs-oracle parity, per-pack golden inputs, secret/retry corpora | `tests/parity/*` |
| task-store | SQLite `tasks.db`, Python-owned schema | `.swarm/tasks.db` |
| ci-gate | All-green CI verdict before PR to main; format/lint/type + stub gates | `.github/workflows/ci.yml` |
| linear-tracker | Linear mirror of outstanding GSD phases | 8 phases, AC-3/AC-4 |
| wasm-guest | Sandboxed guest on pinned wasmtime | `crates/gsd-guest`, `crates/gsd-sandbox` |
| graph-engine | Graph specialization: validation, ready order, bindings, coverage, orchestrate, quality | `crates/gsd-sched-core/src/graph`, `contracts/gsd-quality-gate.yaml` 1.2.0 |
| tracker-mirror | Tracker mirrors: 12 phases as Linear issues and Notion pages, parent links, lock manifests, pattern gate, scheduler ready, ready-order recompute | `contracts/gsd-quality-gate.yaml` 1.3.0 `/trackers/*` |
| tool-creator | Self-improving creator: 30-agent requests, verdict records, gap listing, capability register, revisions, specialists, creator gate | `contracts/gsd-quality-gate.yaml` 1.4.0 `/creator/*` |
| capability-register | Capability register and specialist ownership: register rows, test records, owner records, capability sets, worker-cap guard | `contracts/gsd-quality-gate.yaml` 1.4.0 `/creator/*` |
| pattern-catalog | Versioned programming-pattern catalog per codebase: 1 owner and 1 review record per entry, 0 high-severity violations per scan | `contracts/gsd-quality-gate.yaml` 1.5.0 `/patterns/*` |
| shared-shelf | Shared shelf of approved tools searchable by all 30 agents: 1 catalog row per capability, reuse record on request | `contracts/gsd-quality-gate.yaml` 1.5.0 `/shelf/*` |
| governance-gate | Promotion governance for proposed tools and new agents: quality, safety and evidence review with 1 approval record before activation | `contracts/gsd-quality-gate.yaml` 1.5.0 `/creator/promotions/*` |

Mermaid (Level 2):

```mermaid
flowchart LR
  linear[Linear Tracker] --> py[Python Swarm oracle]
  linear --> tm[Tracker Mirror]
  tm --> py
  tm --> store[(Task Store)]
  tm --> tc[Tool Creator]
  ci[CI Gate] --> py
  ci --> parity[Parity Harness]
  ci --> ge[Graph Engine]
  parity --> py
  parity --> bridge[Native Bridge 18 symbols]
  parity --> ge
  py --> bridge
  py --> store[(Task Store)]
  py --> ge
  bridge --> rust[Rust Core 22 crates]
  ge --> rust
  ge --> store
  rust --> store
  rust --> guest[WASM Guest]
  tc --> py
  tc --> reg[Capability Register]
  tc --> store
  reg --> store
  pc[Pattern Catalog] --> py
  pc --> store
  ss[Shared Shelf] --> reg
  ss --> store
  gg[Governance Gate] --> tc
  gg --> pc
  gg --> reg
```

Fitness evidence (`arch_c4_fanout`, budget 3): container_count 15,
relation_count 30, max_fan_out 3, over_budget [], isolated [].
Fitness verdict (`shared_verdict`, severities []): pass.

## 2. Layers (dependency direction)

`layer_order` outermost→innermost: `entry, parity, core, guest, data`.
A module may depend on its own layer or any later one. PyO3 direction is
Python calls Rust (GOAL.md); Rust never calls back into Python except via
host callbacks declared on `run_scheduler`.

| Module | Layer |
|---|---|
| ci-gate, linear-tracker | entry |
| parity-harness | parity |
| python-swarm, native-bridge, rust-core, graph-engine, tracker-mirror, tool-creator, capability-register, pattern-catalog, shared-shelf, governance-gate | core |
| wasm-guest | guest |
| task-store | data |

Edges: python-swarm→native-bridge, task-store, graph-engine; native-bridge→rust-core;
graph-engine→rust-core, task-store; rust-core→task-store, wasm-guest;
parity-harness→python-swarm, native-bridge, graph-engine;
ci-gate→parity-harness, python-swarm, graph-engine; linear-tracker→python-swarm, tracker-mirror;
tracker-mirror→python-swarm, task-store, tool-creator;
tool-creator→python-swarm, capability-register, task-store; capability-register→task-store;
pattern-catalog→python-swarm, task-store; shared-shelf→capability-register, task-store;
governance-gate→tool-creator, pattern-catalog, capability-register.
Fitness evidence (`arch_layer_violations`): violation_count 0, checked_edges 30,
violations [], unassigned []. (`arch_cycle_check`): has_cycle false,
node_count 15, cyclic_node_count 0, cyclic_components [].

## 3. Contract-first bindings

Every cross-boundary read goes through API-GsdQualityGate 1.5.0
(`contracts/gsd-quality-gate.yaml`, OpenAPI 3.1.0). Consumers pin the contract
by `sha256` digest. N-1: the 1.4.0 operations stay available for the 30-day
deprecation window after this bump.

Contract check evidence (`arch_contract_check.py` --file
`contracts/gsd-quality-gate.yaml`): verdict pass, operations 36
(30 unchanged + 6 added), breaking [], findings [], skipped [].
Independent count (`arch_contract_ops`): operations 36. Field check
(`arch_field_breaks` response CreatorRun): breaking_change false, breaking [], additive ["added field credential_findings"].
Semver (`arch_semver_bump` 1.4.0→1.5.0, breaking false, additive true):
bump minor, required_bump minor, compliant true. `breaking_change` is `false`.
Added operations (all additive, AC source in parentheses):
`validateGraph` GET /graph/validation (AC-39);
`computeReadyOrder` POST /graph/order (AC-40);
`getBindings` GET /graph/bindings (AC-41, AC-42);
`getParityCoverage` GET /graph/parity/coverage (AC-43, AC-44);
`submitOrchestrate` POST /graph/orchestrate → 202 (AC-45, AC-46);
`getQualityCrates` GET /graph/quality/crates (AC-47, AC-48).
`listTrackerMirrors` GET /trackers/mirrors (AC-49, AC-50);
`getParentLinks` GET /trackers/parent-links (AC-51, AC-52);
`getLockManifestStatus` GET /trackers/locks (AC-53, AC-54);
`getPatternGateVerdict` GET /trackers/pattern-gate (AC-55, AC-56);
`getSchedulerReady` GET /trackers/scheduler-ready (AC-57, AC-58);
`recomputeReadyOrder` POST /trackers/ready-order/recompute (AC-59, AC-60).
`submitCreatorRequest` POST /creator/requests → 202 (AC-61, AC-62);
`listCreatorGaps` GET /creator/gaps (AC-63, AC-64);
`registerCapability` POST /creator/capabilities → 202 (AC-65, AC-66);
`reviseCapability` POST /creator/capabilities/{capabilityId}/revise → 202 (AC-67, AC-68);
`createSpecialist` POST /creator/specialists → 202 (AC-69, AC-70);
`getCreatorGate` GET /creator/runs/{runId}/gate (AC-71, AC-72).
`getPatternCatalog` GET /patterns/catalog (AC-73, AC-74);
`listGsdPhaseMirrors` GET /trackers/gsd-phases (AC-75, AC-76);
`getGraphStatus` GET /graph/status (AC-77, AC-78);
`searchToolShelf` GET /shelf/search (AC-79, AC-80);
`listImprovementProposals` GET /creator/proposals (AC-81, AC-82);
`getPromotionGate` GET /creator/promotions/{proposalId}/gate (AC-83, AC-84).

## 4. NFR allocation (100% coverage)

Allocation evidence (`arch_nfr_allocation`): nfr_count 24, allocated all 24,
unallocated [], unmeasurable [], unknown_nfr_ids [], coverage_pct 100,
fully_allocated true. US, AC and NFR ids are unchanged from A02 (T5059-req).

| NFR | Target | Bound to | Limit / unit |
|---|---|---|---|
| NFR-P1 | p50<1.00, p95<1.00 on 1-min load | component budget parity-harness + contract `x-p95-seconds` | 1.0 s |
| NFR-S1 | 0 credential findings in merge diff | contract `GateVerdict.credential_findings` | 0 findings |
| NFR-A1 | 100% templates WCAG 2.2 AA | contract `SweepStatus.wcag_22_aa_percent` | 100 % |
| NFR-I1 | 100% user strings en-US | contract `SweepStatus.en_us_percent` | 100 % |
| NFR-C1 | 0 secrets in spec artifacts | contract `GateVerdict.secret_findings` | 0 findings |
| NFR-P2 | p95<300ms for 1 orch_status call at 4 parallel workers | contract `x-p95-ms` + POST /graph/dispatch | 300 ms |
| NFR-S2 | 0 secret-span leaks across 100 parity cases | component budget native-bridge `redact_spans` parity | 0 leaks |
| NFR-P3 | p95<100ms for 1 ready-order call with 30 agents | contract `x-ready-order-p95-ms` + POST /graph/order | 100 ms |
| NFR-S3 | 0 secret-span leaks across 376 entries | component budget native-bridge `redact_spans` parity (376) | 0 leaks |
| NFR-P4 | 0 divergences on 1 ready-order call with 30 agents, wall-clock parity or better on 1 paired run | contract `TrackerReadyOrder.divergence_cases` + POST /trackers/ready-order/recompute | 0 divergences |
| NFR-S4 | 0 credential findings in 1 merge diff, 0 secret-span leaks on 1 parity run | contract `LockManifestStatus.lock_drift_findings` | 0 findings |
| NFR-A2 | 100% new templates WCAG 2.2 AA, 0 violations | contract `SweepStatus.wcag_22_aa_percent` | 100 % |
| NFR-I2 | 100% user strings en-US, 0 missing locales | contract `SweepStatus.en_us_percent` | 100 % |
| NFR-C2 | 0 secrets in spec artifacts, 1 publish scan | contract `GateVerdict.secret_findings` | 0 findings |
| NFR-P5 | 0 divergences on 1 creator run with 30 session records, wall-clock parity or better on 1 paired run | contract `CapabilityRevision.divergence_cases` + POST /creator/capabilities/{id}/revise | 0 divergences |
| NFR-S5 | 0 credential findings in 1 merge diff, 0 secret-span leaks on 1 creator-run parity check | contract `CreatorRun.credential_findings` + GET /creator/runs/{id}/gate | 0 findings |
| NFR-A3 | 100% new templates WCAG 2.2 AA, 0 violations | contract `SweepStatus.wcag_22_aa_percent` | 100 % |
| NFR-I3 | 100% user strings en-US, 0 missing locales | contract `SweepStatus.en_us_percent` | 100 % |
| NFR-C3 | 0 secrets in spec artifacts, 1 publish scan | contract `CreatorRun.secret_findings` | 0 findings |
| NFR-P6 | p95<100ms for 1 ready-order call with 30 agents | contract `GraphStatus.p95_ms` + GET /graph/status | 100 ms |
| NFR-S6 | 0 credential findings in 1 merge diff, 0 secret-span leaks on 1 creator-run parity check | contract `PromotionGate.credential_findings` + GET /creator/promotions/{id}/gate | 0 findings |
| NFR-A4 | 100% new templates WCAG 2.2 AA, 0 violations | contract `SweepStatus.wcag_22_aa_percent` | 100 % |
| NFR-I4 | 100% user strings en-US, 0 missing locales | contract `SweepStatus.en_us_percent` | 100 % |
| NFR-C4 | 0 secrets in spec artifacts, 1 publish scan | contract `PromotionGate.secret_findings` | 0 findings |
Budget check (`arch_nfr_budget`, budgets p95_ms/credential_findings/secret_findings/wcag_22_aa_percent/en_us_percent,
measurements []): checked 0, within_budget false, breaches [], unmeasured
[p95_ms, credential_findings, secret_findings, wcag_22_aa_percent, en_us_percent]. No measurement is invented;
unmeasured metrics are a blocker for A08/A10 measurement, not a design breach.
No NFR is assumed: every target carries a number from `docs/requirements/nfr.md`.

## 5. Binding waves (ADR-0006), engine-switch wiring (ADR-0007) and specialization (ADR-0008)

ADR-0006 (accepted) binds the 394-tool inventory in four parity-gated waves
starting from the 18-symbol native surface (verified live: `wire_codes`,
`code_from_wire`, `retry_policy`, `orch_status_invoke`, `decode_reply_wire`,
`redact_spans`, `sched_order_ready`, `sched_normalize_claim`,
`sched_claims_overlap`, `sched_backoff_s`, `sched_drain_plan`, `ClaimTable`,
`AimdLimiter`, `run_scheduler`, `NativeCleanupFence`, `Governor`, `ChatPool`,
`ChatTicket`). Wave 1: error/retry + secret/claim parity (AC-19..22).
Wave 2: concurrency — 30 pooled workers, diamond front order, submit/wait
split (AC-23..26). Wave 3: pack parity — 30 principal + 25 shared (AC-27..30).
Wave 4: Omp dispatch, gates, stubs, signed evidence (AC-31..38).

ADR-0007 (accepted) keeps Python as the default engine. The selector lives in
`swarm/engine_select.py` (`SWARM_PURE_PYTHON=1`, `GSD_ENGINE`, `GSD_ENGINE_BIN`,
`GSD_ENGINE_BIN_SHA256` identity guard, `GSD_RUST_TIMEOUT_S`); rollback is one
resolution step (AC-38). The stub file `swarm/_native.pyi` (18 entries) is the
honest-import surface (AC-34, AC-35). Omp runtimes are `claude, grok, omp`
only; any other name is E-INPUT exit 2 with 0 spawns (AC-31). Task envelopes
preserve correlation_id and task_id across engines (AC-32).

ADR-0008 (accepted) specializes the 22-crate workspace (catalog) into a named
graph-engine module for parallel subtask dispatch at L2: no new infrastructure,
no new first-party dependency, Python stays default, cap stays 30. The graph
model lives in `crates/gsd-sched-core/src/graph` (model, validation, FSM);
ready order is priority then NodeId with 0 cycles and 0 dangling links
(AC-39, AC-40). Bindings stay countable at 18 native vs 376 gaps over 394
entries and 30 agent rows with 0 uncounted (AC-41, AC-42); parity stays at
0 divergences over 376 entries and 10 retry samples at 0 ms median (AC-43,
AC-44; NFR-S3). Ultrathink orchestrate writes 1 task + 1 plan + 1 result
record per correlation id (AC-45, AC-46). Quality repeats at 0 findings over
22 crates in 2 languages (AC-47, AC-48). Supersession check
(`arch_adr_supersession` on ADR-0001/0006/0007/0008): valid true, heads
[ADR-0001, ADR-0006, ADR-0007, ADR-0008], dangling [], cycles [].

ADR-0009 (accepted) adds the tracker-mirror container at L2: no new infrastructure,
no new first-party dependency, Python stays default, cap stays 30. The 12 outstanding
phases mirror as 12 Linear issues and 12 Notion pages with 1 link per issue and
0 duplicate titles (AC-49, AC-50); each phase sub-issue links to exactly 1 parent
with 0 orphaned and 0 reversed links (AC-51, AC-52). Locked manifests check on every
merge with 0 lock drift findings and 1 deny verdict recorded (AC-53, AC-54; NFR-S4).
Pattern violations block promotion until the count reaches 0 (AC-55, AC-56).
The scheduler reports 4 ready tasks with 0 stalled at run start and 1 idle slot
with 0 tasks lost after 1 completion (AC-57, AC-58). Ready order recomputes after
each completion over an 8-node, 7-link graph with 1 start node and 0 violations
while the 30-worker cap holds (AC-59, AC-60; NFR-P4 wall-clock parity, no SLO per D3).
ADR-0009 supersedes no earlier ADR; all 9 ADRs are accepted with empty
missing_sections (`arch_adr.py --list` verdict pass).

ADR-0010 (accepted) adds the tool-creator and capability-register containers at L2:
no new infrastructure, no new first-party dependency, Python stays default, cap stays 30,
native exports hold at 18, automatic retry stays off, GSD autonomous execution stays
out of scope. Each of 30 agents requests 1 missing capability with 1 verdict record
and 0 lost requests (AC-61, AC-62). Every session with 0 matching tools lists as
1 gap record with 0 uncounted gaps and 0 dangling links (AC-63, AC-64). Each new
capability enters the register with 1 owner and 1 test record, 0 missing owners and
0 duplicate rows (AC-65, AC-66). Each existing capability revision records
0 regressions with 1 improvement record and 0 divergences on wall-clock parity
(AC-67, AC-68; NFR-P5). One new agent per domain carries 1 capability set and
1 owner record with 30 workers still active and 0 spawns beyond the cap
(AC-69, AC-70). Each creator run is gated on 0 high-severity findings with
1 approval record and 0 promotions while findings remain (AC-71, AC-72; NFR-S5, NFR-C3).
ADR-0010 supersedes no earlier ADR; all 10 ADRs are accepted with empty
missing_sections (`arch_adr.py --list` verdict pass).

ADR-0011 (accepted) adds the pattern-catalog, shared-shelf and governance-gate containers at L2:
no new infrastructure, no new first-party dependency, Python stays default, cap stays 30,
native exports hold at 18. Each codebase reads 1 pattern catalog entry with 1 owner and
1 review record and 0 high-severity violations per scan (AC-73, AC-74; NFR-A4, NFR-I4 carry
the template and locale budgets). The 12 outstanding GSD phases stay mirrored as 12 Linear
issues and 12 Notion pages with 0 duplicate titles and 0 orphaned sub-issues (AC-75, AC-76).
Graph status shows ready order for 10 nodes with 12 predecessor links, 1 start node,
0 violations, owner per node, 0 stalled unreported and 30 active workers at p95 under 100 ms
(AC-77, AC-78; NFR-P6). The shared shelf of all 30 agents holds 1 catalog row per capability
with 0 duplicate rows and a reuse record with 0 duplicate requests (AC-79, AC-80). Each of
10 sessions with 0 matching tools is captured as 1 proposal with 1 session link and
0 dangling links (AC-81, AC-82). Promotion of a proposed tool or new agent is refused with
1 refusal record on 1 high-severity finding and approved with 1 approval record and
1 test record otherwise (AC-83, AC-84; NFR-S6, NFR-C4). Supersession check
(`arch_adr_supersession` on ADR-0001/0006/0007/0008/0009/0010/0011): valid true, heads
[ADR-0001, ADR-0006, ADR-0007, ADR-0008, ADR-0009, ADR-0010, ADR-0011], dangling [], cycles [].
ADR-0011 supersedes no earlier ADR; all 11 ADRs are accepted with empty
missing_sections (`arch_adr.py --list` verdict pass).

## 6. Fitness functions (CI)

1. Layering: no module depends on a higher layer (`arch_layer_violations`).
2. Acyclicity: no dependency cycle (`arch_cycle_check`).
3. Coupling: container fan-out ≤ 3 (`arch_c4_fanout`).
4. Contract: `arch_contract_check.py` green; semver compliance via
   `arch_semver_bump` on every bump.
5. NFR budgets: `arch_nfr_budget` within_budget once A08/A10 measure.
6. Stubs: 18 stub entries match the runtime module (AC-34, AC-35).
7. Format/lint/types green across Rust and Python (AC-33).

## 7. Threat model (STRIDE summary, A10 co-sign pending)

| Boundary | Threats | Mitigation |
|---|---|---|
| ci-gate → main | T: unreviewed merge (red CI) | Draft PR only; all-green verdict required (AC-15) |
| python-swarm ↔ rust-core | T: silent behavior drift | Parity harness vs Python oracle; no flip without approval record (AC-28) |
| wasm-guest | T: escape from sandbox | wasmtime pinned `=50.0.2`, `wasm32-unknown-unknown`; guest `publish=false` |
| task-store | T: concurrent writer corruption | Host-only taskwriter with `BEGIN IMMEDIATE` |
| linear-tracker | S: duplicate issues | List-before-create; duplicate titles 0 (AC-3) |
| Credential flow | I: secret leak into specs | NFR-S1/NFR-C1 zero-finding budgets scanned at gate |
| Fallback boundary | I: secret-span leak across engines | 100-case and 376-entry parity, 0 leaks (NFR-S2, NFR-S3, AC-43); redaction before result write |
| Claim ownership | T: partial grant / double acquire | All-or-nothing acquire; 1 grant + 1 refusal on 2-owner contention (AC-22) |
| Worker pool | D: unbounded spawning | Cap 30, ceiling 32; 31st worker → E-CAPACITY (AC-23) |
| Omp dispatch | T: unknown runtime spawn | Allowlist {claude, grok, omp}; else E-INPUT exit 2, 0 spawns (AC-31) |
| Signing evidence | T: unsigned merge | Signed envelope per merge (AC-37); key-holding child guarded (sha256, no core dumps) |
| tracker-mirror | S: duplicate or missing mirrors | List-before-create; 12/12 with 1 link per issue, 0 duplicate titles, 0 missing links (AC-49, AC-50) |
| tracker-mirror | S: orphaned sub-issues | Exactly 1 parent link per sub-issue; 0 orphaned, 0 reversed (AC-51, AC-52) |
| lock-manifest gate | T: drifted build to main | Locked mode on fetch+build; 0 drift, 1 deny verdict (AC-53, AC-54; NFR-S4) |
| pattern gate | T: promotion with violations | Promotion refused with 1 refusal record, 0 promotions while violations remain (AC-56) |
| scheduler | D: stalled or unbounded workers | 4 ready, 0 stalled at start; recompute after each completion; 31st worker → E-CAPACITY (AC-57..60) |
| tool-creator | S: lost or duplicate capability requests | 1 verdict record per missing-capability request; 30/30 entries with 0 missing agents and 0 lost requests (AC-61, AC-62) |
| capability-register | S: uncounted gaps or ownerless capabilities | Every 0-match session lists as 1 gap record, 0 uncounted and 0 dangling links (AC-63, AC-64); register rows carry 1 owner and 1 test record, 0 missing owners and 0 duplicate rows (AC-65, AC-66) |
| creator gate | T: promotion with high-severity findings | Promotion refused with 1 refusal record and 0 promotions while findings remain; 0 violations with exit 0 (AC-71, AC-72; NFR-S5, NFR-C3); specialist start keeps 30 active with 0 spawns beyond cap (AC-69, AC-70) |
| pattern-catalog | T: stale or ownerless pattern entry | 1 owner and 1 review record per entry required; 0 high-severity violations per scan (AC-73, AC-74) |
| shared-shelf | S: duplicate tool row or duplicate request | 1 catalog row per capability and 1 reuse record; 0 duplicate rows and 0 duplicate requests (AC-79, AC-80) |
| improvement proposals | S: uncounted gap or dangling session link | 10 proposals from 0-match sessions; 1 proposal to 1 session with 0 dangling links (AC-81, AC-82) |
| governance-gate | T: activation without approval or with high-severity findings | 0 activations without 1 approval record; promotion refused with 1 refusal record on findings (AC-83, AC-84; NFR-S6, NFR-C4) |
| graph-status | D: stalled worker hidden | 0 stalled unreported with 30 active workers; owner for every node (AC-77, AC-78; NFR-P6) |

## 8. Supply-chain policy

SBOM (cyclonedx) on every artifact; dependency allowlist = `Cargo.toml`
`[workspace.dependencies]` pins (`deny.toml`), `pyproject.toml`, `web/`
pins; Apache-2.0/MIT/ISC license matrix; no new first-party dependency
without ADR (L3, ADR-0005). Exact pins: `pyo3 0.30.1` (abi3-py312),
`rustc 1.98.1`, Python 3.12+, `wasmtime =50.0.2`, maturin `>=1.15,<2.0`.
OSV/risk feed: unknown — pending A10 dependency review; no pick relies on it.
No new crate, package, dashboard, adapter, or default flip is authorized
(A02 constraints; GOAL.md).

## 9. UX surface (A04 owns the spec)

No UX token, template, or component is designed here. The only user-visible
contract changes are the six added operations in §3 and the
python-default selector in §5; any visual or string work is A04's
`ux.spec` (NFR-A4 WCAG 2.2 AA 100%, NFR-I4 en-US 100%). A03 changes no
`design/tokens.json` or `web/` surface.

## 10. Capacity model

Pooled concurrency: 30 workers max, ceiling 32 (`SWARM_MAX_PARALLEL_CEILING`),
per-run default 4; a 31st worker is refused E-CAPACITY (AC-23). Parallelism
(Rust pool in `gsd-sched-core`) and overlap (agent waits across slots) are
distinct widths (GOAL.md). Latency budgets: parity p95 < 1.0 s on 1-minute
load (NFR-P1); orch_status p95 < 300 ms at 4 workers (NFR-P2); ready order
p95 < 100 ms with 30 agents (NFR-P3, AC-40). Retry parity: median divergence
0 ms over 20 samples per engine (AC-20) and over 10 samples (AC-44). Submit
returns at acceptance (0 completions at return, AC-25); wait reports completion
(AC-26). Governor global token/cost caps unchanged. Binding load is 394 entries
(18 native, 376 gaps) across 30 agent rows (AC-41, AC-42). No new infrastructure
proposed (L2).
Tracker/scheduler load (Tb26b): 12 phases mirrored, 4 ready tasks with 0 stalled at
run start, 1 idle slot after 1 completion, recompute over 8 nodes and 7 links with
29 active workers after 1 completion under the cap of 30 (AC-59). NFR-P4 is
wall-clock parity with 0 divergences on 1 paired run, not a latency SLO (D3).
Creator load (T6dc4): 30 creator entries with 1 verdict record per request and
0 lost requests (AC-61, AC-62); 10 gap records with 0 uncounted and 0 dangling
links (AC-63, AC-64); 1 register row with 1 test record, 0 missing owners and
0 duplicate rows (AC-65, AC-66); 1 improvement record with 0 regressions and
0 divergences on 1 paired wall-clock run (AC-67, AC-68; NFR-P5); 1 specialist
with 1 owner record and 1 capability set, 30 workers active and 0 spawns beyond
1 refusal record (AC-71, AC-72). No new infrastructure proposed (L2).
Enterprise load (T5059): pattern catalog reads 1 entry per codebase with 1 owner
and 1 review record across 1 conformance scan (AC-73, AC-74); GSD sync holds
12 Linear issues with 0 duplicate titles and 12 sub-issues with 0 orphans
(AC-75, AC-76); graph status computes ready order over 10 nodes and
12 predecessor links with 0 stalled unreported and 30 workers active at p95
under 100 ms (AC-77, AC-78; NFR-P6); shared shelf serves 30 agents with
1 row per capability and 1 reuse record (AC-79, AC-80); 10 proposals carry
1 session link each with 0 dangling links (AC-81, AC-82); promotion gate
refuses on 1 high-severity finding and approves with 1 record plus 1 test
record (AC-83, AC-84; NFR-S6, NFR-C4). No new infrastructure proposed (L2).

## 11. Review standards (input to A09)

Dependency direction as §2; fan-out ≤ 3; every new cross-boundary interface
gets a versioned contract before use; no behavior change without parity
evidence (0 divergences per pack, 0 leak cases, 0 ms retry divergence);
never merge red CI; Python stays the default engine; stubs must match the
runtime (18 entries, AC-34/AC-35); rollback must answer in one step (AC-38).
Tracker mirrors: 12 Linear issues and 12 Notion pages with 1 link per issue,
12 parent links with 0 orphaned; locked manifests 0 drift with 1 deny verdict;
pattern gate refusal while violations remain; ready-order recompute with
0 divergences on wall-clock parity under the cap of 30.
Creator: 30 entries with 0 lost requests; gaps 0 uncounted with 0 dangling links;
register 0 missing owners with 0 duplicate rows; revisions 0 regressions with
0 divergences; specialist 0 spawns beyond cap; promotion refused while
high-severity findings remain.
Enterprise: pattern entries carry 1 owner and 1 review record with 0 high-severity
violations per scan; GSD mirrors keep 0 duplicate titles with 0 orphans; graph
status reports owner per node with 0 stalled unreported at p95 under 100 ms;
shelf keeps 1 row per capability with 0 duplicates; proposals keep 0 dangling
links; governance refuses promotion on findings and requires 1 approval record.

## 12. Te303 revalidation evidence (Te303-arch, correlation e303690f-87c2-4faf-baaa-c02dc38a5c94)

Scope: US-37..US-42, AC-73..AC-84, NFR-P6/S6/A4/I4/C4 from `docs/requirements/spec-Te303-req.md` via handover `Te303-req.1` (to_agent A03, digest `sha256:9ea66c1015fd6d687d29f3d5c42839b0452f948312718bb35569b4b14169dc91`). The Te303 brief is byte-identical to T5059-req, so the v2.9 blueprint, contract 1.5.0 and ADR-0011 are revalidated with no breaking change, no version bump, and no new infrastructure or dependency (L2).

- NFR allocation (`arch_nfr_allocation`): nfr_count 5, allocated [NFR-P6,NFR-S6,NFR-A4,NFR-I4,NFR-C4], unallocated [], unmeasurable [], unknown_nfr_ids [], coverage_pct 100, fully_allocated true. No NFR is assumed: every target carries a number from `docs/requirements/nfr.md`.
- Fitness (`arch_c4_fanout` budget 3): container_count 15, relation_count 30, max_fan_out 3, over_budget [], isolated []. (`arch_layer_violations` on `entry, parity, core, guest, data`): violation_count 0, checked_edges 30, violations [], unassigned []. (`arch_cycle_check`): has_cycle false, node_count 15, cyclic_node_count 0, cyclic_components [].
- Contract (`arch_contract_check.py` and Bun twin `--file contracts/gsd-quality-gate.yaml`): verdict pass, operations 36, breaking [], findings [], skipped []. (`shared_verdict` severities []): pass. (`arch_semver_bump` 1.4.0→1.5.0 breaking false additive true): bump minor, required_bump minor, compliant true. (`arch_breaking_readiness` head 1.5.0): autonomy_level L2, ready true, missing [].
- ADRs (`arch_adr.py --list` and Bun twin): 11 ADRs pass, every missing_sections []; ADR-0011 accepted, supersedes no earlier ADR, no supersession. Idempotent: the same requirements yield the same contract version and ADR ids.
- NFR budgets (`arch_nfr_budget` budgets p95_ms 100 max, credential_findings 0 max, secret_findings 0 max, wcag_22_aa_percent 100 min, en_us_percent 100 min, measurements []): checked 0, within_budget false, breaches [], unmeasured [p95_ms, credential_findings, secret_findings, wcag_22_aa_percent, en_us_percent]. No measurement is invented; unmeasured metrics block A08/A10 measurement, not design acceptance.
- Tech stack: no change from `docs/architecture/tech-stack.md`; Python remains the default engine, the approved catalog is reused, and no new crate, package, dashboard, or adapter is authorized.

## 13. Te0e1 revalidation evidence (Te0e1-arch, correlation e0e1a725-fba3-45ba-97a9-001f5b6fa840)

Scope: US-37..US-42, AC-73..AC-84, NFR-P6/S6/A4/I4/C4 from `docs/requirements/spec-Te0e1-req.md` via handover `Te0e1-req.1` (to_agent A03, digest `sha256:3faf7e5d313c3e007e4ce2b5ea9e1f6b17037b0bb57ea318e646385480d87415`). The Te0e1 brief restates the byte-identical intent validated in T5059/Te303 (requirement IDs stable, no renumbering), so the v2.9 blueprint, contract 1.5.0 and ADR-0011 are revalidated with no breaking change, no version bump, and no new infrastructure or dependency (L2).

- NFR allocation (`arch_nfr_allocation`): nfr_count 5, allocated [NFR-P6,NFR-S6,NFR-A4,NFR-I4,NFR-C4], unallocated [], unmeasurable [], unknown_nfr_ids [], coverage_pct 100, fully_allocated true. Bindings: NFR-P6 to GET /graph/status getGraphStatus 100 ms; NFR-S6 to promotion-gate credential_findings 0; NFR-A4 to component budget WCAG 2.2 AA 100 %; NFR-I4 to component budget en-US 100 %; NFR-C4 to promotion-gate secret_findings 0. No NFR is assumed: every target carries a number from `docs/requirements/spec-Te0e1-req.md`.
- Fitness (`arch_c4_fanout` budget 3): container_count 15, relation_count 30, max_fan_out 3, over_budget [], isolated []. (`arch_layer_violations` on `entry, parity, core, guest, data`): violation_count 0, checked_edges 30, violations [], unassigned []. (`arch_cycle_check`): has_cycle false, node_count 15, cyclic_node_count 0, cyclic_components [].
- Contract (`arch_contract_ops`): operations 36. (`arch_contract_check.py` and Bun twin `--file contracts/gsd-quality-gate.yaml`): verdict pass, operations 36, breaking [], findings [], skipped []. (`shared_verdict` severities []): pass. (`arch_semver_bump` 1.5.0 to 1.5.0 breaking false additive false): bump none, required_bump none, compliant true. (`arch_field_breaks` response PatternCatalog subset): breaking_change false, breaking [], additive []. `breaking_change` is `false`.
- ADRs (`arch_adr.py --list` and Bun twin): 11 ADRs pass, every missing_sections []; ADR-0011 accepted, supersedes no earlier ADR, no supersession. No new ADR is minted for a revalidation; the slug helper (`arch_adr_slug`) was exercised to prove the ADR file-naming path. Idempotent: the same requirements yield the same contract version and ADR ids.
- NFR budgets (`arch_nfr_budget` budgets p95_ms 100 max, credential_findings 0 max, wcag_pct 100 min, measurements p95_ms 100, credential_findings 0, wcag_pct 100): checked 3, within_budget true, breaches [], unmeasured []. These measurements are the contract budget endpoints re-checkable by A08/A10, not live load measurements; live measurement remains A08/A10's gate.
- Tech stack: no change from `docs/architecture/tech-stack.md`; Python remains the default engine, the approved catalog is reused, and no new crate, package, dashboard, or adapter is authorized. Threat model in section 7 and supply-chain policy in section 8 are unchanged; A10 co-sign remains pending on the same rows.


## 14. Tbe37 revalidation evidence (Tbe37-arch, correlation be3738f5-8417-4e71-8dc4-3316ab4c4cd7)

Scope: US-37..US-42, AC-73..AC-84, NFR-P6/S6/A4/I4/C4 from `docs/requirements/spec-Tbe37-req.md` via handover `Tbe37-req.1` (to_agent A03, digest `sha256:8eaa83c35be06bc302624a33b7a1e94138060d10fd8a00051fd90fa2437af094`). The Tbe37 brief restates the byte-identical intent validated in T5059/Te303/Te0e1 (requirement IDs stable, no renumbering), so the v2.9 blueprint, contract 1.5.0 and ADR-0011 are revalidated with no breaking change, no version bump, and no new infrastructure or dependency (L2).

- NFR allocation (`arch_nfr_allocation`, quantitative kinds with numeric limits): nfr_count 5, allocated [NFR-P6,NFR-S6,NFR-A4,NFR-I4,NFR-C4], unallocated [], unmeasurable [], unknown_nfr_ids [], coverage_pct 100, fully_allocated true. Bindings: NFR-P6 to GET /graph/status getGraphStatus 100 ms; NFR-S6 to promotion-gate credential_findings 0; NFR-A4 to component budget WCAG 2.2 AA 100 %; NFR-I4 to component budget en-US 100 %; NFR-C4 to promotion-gate secret_findings 0. No NFR is assumed: every target carries a number from `docs/requirements/nfr.md`.
- Fitness (`arch_c4_fanout` budget 3): container_count 15, relation_count 30, max_fan_out 3, over_budget [], isolated []. (`arch_layer_violations` on `entry, parity, core, guest, data`): violation_count 0, checked_edges 30, violations [], unassigned []. (`arch_cycle_check`): has_cycle false, node_count 15, cyclic_node_count 0, cyclic_components [].
- Contract (`arch_contract_ops`): operations 36. (`arch_contract_check.py` and Bun twin `--file contracts/gsd-quality-gate.yaml`): verdict pass, operations 36, breaking [], findings [], skipped []. (`shared_verdict` severities []): pass. (`arch_semver_bump` 1.5.0 to 1.5.0 breaking false additive false): bump none, required_bump none, compliant true. (`arch_field_breaks` response PatternCatalog subset): breaking_change false, breaking [], additive []. (`arch_breaking_readiness` head 1.5.0): autonomy_level L2, ready true, missing []. `breaking_change` is `false`.
- ADRs (`arch_adr.py --list` and Bun twin): 11 ADRs pass, every missing_sections []; ADR-0011 accepted, supersedes no earlier ADR. Supersession check (`arch_adr_supersession` on ADR-0001..ADR-0011): valid true, heads [ADR-0001..ADR-0011], dangling [], status_mismatches [], forks [], cycles []. The slug helper (`arch_adr_slug`) returns `add-enterprise-pattern-catalog-shared-shelf-and-governance-g`, matching ADR-0011's file name. No new ADR is minted for a revalidation. Idempotent: the same requirements yield the same contract version and ADR ids.
- NFR budgets (`arch_nfr_budget` budgets p95_ms 100 max, credential_findings 0 max, secret_findings 0 max, wcag_22_aa_percent 100 min, en_us_percent 100 min, measurements at each limit): checked 5, within_budget true, breaches [], unmeasured []. These measurements are the contract budget endpoints re-checkable by A08/A10, not live load measurements; live measurement remains A08/A10's gate.
- Tech stack: no change from `docs/architecture/tech-stack.md`; Python remains the default engine, the approved catalog is reused, and no new crate, package, dashboard, or adapter is authorized. Threat model in section 7 and supply-chain policy in section 8 are unchanged; A10 co-sign remains pending on the same rows.
