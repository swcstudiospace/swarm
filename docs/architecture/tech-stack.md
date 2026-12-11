# Tech Stack Selection — T5059-arch (A03)

Decision: reuse the approved catalog; no new stack. Python remains the
default engine and oracle; Rust remains parity-gated behind it (ADR-0001,
ADR-0006, ADR-0007, ADR-0008, ADR-0009, ADR-0010, ADR-0011). No new crate, package, dashboard, adapter, or default
flip (A02 constraints; GOAL.md). Graph-engine specialization is the named
`gsd-sched-core` graph module, not a new crate. Tb26b adds the tracker-mirror
container over the same catalog: no new infrastructure, no new dependency.
T6dc4 adds the tool-creator and capability-register containers over the same
catalog: no new infrastructure, no new dependency, native exports hold at 18.
T5059 adds the pattern-catalog, shared-shelf and governance-gate containers over the same
catalog: no new infrastructure, no new dependency, native exports hold at 18.
Te303 revalidation (Te303-arch, correlation e303690f-87c2-4faf-baaa-c02dc38a5c94): same catalog, no new stack, no new dependency, contract 1.5.0 unchanged.
Te0e1 revalidation (Te0e1-arch, correlation e0e1a725-fba3-45ba-97a9-001f5b6fa840): same catalog, no new stack, no new dependency, contract 1.5.0 unchanged, ADR-0011 stays accepted.
Tbe37 revalidation (Tbe37-arch, correlation be3738f5-8417-4e71-8dc4-3316ab4c4cd7): same catalog, no new stack, no new dependency, contract 1.5.0 unchanged, ADR-0011 stays accepted.
| Concern | Selected | Evidence |
|---|---|---|
| Canonical runtime | Python 3.12 (abi3) | `pyo3 abi3-py312`, AC-6/AC-16/AC-28 |
| Parity core | Rust workspace, 22 crates | `Cargo.toml` `[workspace] members` |
| PyO3 bridge | pyo3 `0.30.1`, abi3-py312, extension-module | `Cargo.toml`, `pyproject.toml` maturin |
| Native surface | `swarm._native` 18 symbols (verified live) | `crates/gsd-python` |
| WASM runtime | wasmtime `=50.0.2` exact pin, component-model | `Cargo.toml` pins block |
| Rust toolchain | 1.98.1 (+rustfmt, clippy) | `rust-toolchain.toml`, gsd-pins |
| Task persistence | SQLite via Python-owned `tasks.db` schema | `crates/gsd-taskwriter` |
| Engine selector | `swarm/engine_select.py` (SWARM_PURE_PYTHON, GSD_ENGINE, GSD_ENGINE_BIN) | `swarm/engine_select.py` |
| CI | GitHub Actions `ci.yml` / `wheel.yml` | `.github/workflows/` |
| Contract format | OpenAPI 3.1, semver, digest-pinned (1.5.0, 36 ops) | `contracts/gsd-quality-gate.yaml` |
| Tracker mirrors | Linear issues + Notion pages via tracker-mirror container; container only, no new service | `contracts/gsd-quality-gate.yaml` 1.3.0 `/trackers/*` |
| Tool creator | Self-improving creator + capability register containers; containers only, no new service | `contracts/gsd-quality-gate.yaml` 1.4.0 `/creator/*` |
| Pattern catalog | Versioned pattern catalog per codebase; container only, no new service | `contracts/gsd-quality-gate.yaml` 1.5.0 `/patterns/*` |
| Shared shelf + governance | Shared shelf searchable by 30 agents + promotion governance gate; containers only, no new service | `contracts/gsd-quality-gate.yaml` 1.5.0 `/shelf/*` and `/creator/promotions/*` |

Binding waves (ADR-0006): Wave 1 error/retry + secret/claim; Wave 2
concurrency (30 cap, submit/wait); Wave 3 pack parity (30+25); Wave 4 Omp
dispatch + gates + stubs + signed evidence. Tb26b waves (ADR-0009): tracker
mirrors (12/12, 1 link per issue) + parent links (0 orphans); locked
manifests (0 drift, 1 deny verdict); pattern gate (refusal while violations);
scheduler ready (4 ready, 0 stalled) + ready-order recompute (cap 30, wall-clock
parity, 0 divergences). T6dc4 waves (ADR-0010): creator reachability
(30/30, 0 lost) + gap listing (10/10, 0 uncounted); register rows (1 owner,
1 test record, 0 duplicates) + revisions (0 regressions, 0 divergences);
specialists (1 owner record, cap 30, 0 spawns beyond) + creator gate
(0 high-severity findings, refusal while findings remain). T5059 waves (ADR-0011): pattern catalog (1 owner, 1 review record, 0 violations) + GSD mirrors (12/12, 0 duplicates, 0 orphans); graph status (10 nodes, 12 links, 0 stalled unreported, p95<100ms) + shared shelf (1 row/capability, 0 duplicates, 0 duplicate requests); proposals (10/10, 0 dangling) + promotion gate (refusal on findings, 1 approval + 1 test record).

Supply-chain rows: SBOM (cyclonedx) required on every artifact; allowlist =
`[workspace.dependencies]` pins + `deny.toml` + `pyproject.toml` (ADR-0005);
license matrix Apache-2.0/MIT/ISC; OSV risk feed unknown pending A10 review;
picks rely on exact pins above, not on the feed. Infrastructure change
proposals for A11: none (no new infrastructure — L2).

Rejected alternatives: flipping `GSD_ENGINE` to Rust (needs approval,
AC-6/AC-28), binding all 394 tools at once (ADR-0006), adopting a new
scheduler/WASM runtime (catalog miss ⇒ L3 ADR), adding Python packages
outside the approved set (upstream dependency policy), workflowz crates /
second package / dashboard (GOAL.md).
