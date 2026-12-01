# PR Slicing Plan — Dirty Tree at 970f862 (2026-12-01)

Goal: land the dirty tree on `main` as small file-disjoint PR slices with green CI.
Greptile review: SKIP requested. Do NOT merge, push, or auto-merge — open draft PRs only, human merges.

## Inventory (54 untracked + 6 modified = 60 paths)

### Modified (tracked)
| Path | Category | Slice |
|---|---|---|
| `.claude/swarm-state.json` | STRAY runtime state — never commit | — (leave dirty / checkout) |
| `tests/ts/screens.test.ts` | phase Tbe37 (18→36 ops assertion) | Slice 1 |
| `web/src/IMPL_NOTES.md` | FROZEN per ticket — do not touch | — (leave dirty) |
| `web/src/api.mjs` | FROZEN per ticket — do not touch | — (leave dirty) |
| `web/src/screens.mjs` | FROZEN per ticket — do not touch | — (leave dirty) |
| `web/src/stories.mjs` | FROZEN per ticket — do not touch | — (leave dirty) |

### Untracked — phase 14.7 / 15 (in scope)
- `Tbe37-be.patch` — Tbe37-be backend patch (apply to tree, then delete working file) → Slice 1
- `contracts/` (4: `gsd-quality-gate.yaml`, `sc-creator.json`, `sc-enterprise.json`, `sc-graph-engine.json`) → Slice 1
- `migrations/` (8: `U0001`–`U0004`, `V0001`–`V0004`) → Slice 1
- `tests/test_creator_be.py`, `tests/test_quality_FXA.py`, `tests/test_quality_FXD.py`, `tests/test_quality_L10.py`, `tests/test_quality_L12.py`, `tests/test_quality_L13.py`, `tests/test_quality_L14.py`, `tests/test_quality_L15.py`, `tests/test_quality_L16.py`, `tests/test_quality_L17.py`, `tests/test_quality_L18.py`, `tests/test_quality_L23.py`, `tests/test_quality_manifests.py` (13 files) → Slice 2
- `crates/gsd-runtime/tests/quality_L02.rs` → Slice 3 (touches Rust → cargo CI)
- `omp/test/quality-L19.test.ts` → Slice 3
- `web/enterprise-quality-t5059.test.mjs`, `web/enterprise-quality-tbe37.test.mjs`, `web/enterprise-quality-te0e1.test.mjs`, `web/enterprise-quality-te303.test.mjs`, `web/graph-engineering-t74c2.test.mjs`, `web/graph-engineering.test.mjs`, `web/quality-L21.test.mjs`, `web/tool-creator-t6dc4.test.mjs` (8 files) → Slice 3
- `web/screens/*.html` (19 files) → Slice 3
- `design/tokens.json` → Slice 3

### Untracked — frozen / excluded (NOT in any slice)
- `docs/**` (`acceptance.md`, `adr/`, `architecture/`, `data/`, `design/`, `requirements/`) — FROZEN per ticket, triage only.

### Untracked — env, not code (NOT in any slice, never commit as code)
- `uv.lock`, `rust/Cargo.lock` — environment lockfiles. Keep local / gitignore; do not bundle into code PRs.

## Slices (file-disjoint, merge order 1 → 2 → 3)

### Slice 1 — `slice/tbe37-be-contract` (backend + contract + migrations)
Paths: applied `Tbe37-be.patch` result + `contracts/` (4) + `migrations/` (8) + `tests/ts/screens.test.ts` (mod).
CI: `ruff check .` · `python3 -m pytest tests/test_quality_manifests.py -p no:cacheprovider` then full `python3 -m pytest` · `bun test tests/ts` · `tsc --noEmit` (tsconfig.json).
Note: `tests/test_quality_manifests.py` and `web/tool-creator-t6dc4.test.mjs` already exist in tree as untracked — manifests test rides Slice 1 CI as the contract-path gate.

### Slice 2 — `slice/quality-py-tests` (Python quality suite)
Paths: the 13 `tests/test_quality_*.py` + `tests/test_creator_be.py` files (minus manifests if already landed in Slice 1 — keep disjoint: manifests stays in Slice 1, 12 files here).
CI: `ruff check .` · `python3 -m pytest tests/test_quality_FXA.py tests/test_quality_FXD.py tests/test_quality_L10.py tests/test_quality_L12.py tests/test_quality_L13.py tests/test_quality_L14.py tests/test_quality_L15.py tests/test_quality_L16.py tests/test_quality_L17.py tests/test_quality_L18.py tests/test_quality_L23.py tests/test_creator_be.py -p no:cacheprovider`.
No Rust touched → no cargo run.

### Slice 3 — `slice/quality-js-rust-screens` (JS tests + Rust test + screens)
Paths: `web/*.test.mjs` (8) + `omp/test/quality-L19.test.ts` + `crates/gsd-runtime/tests/quality_L02.rs` + `web/screens/*.html` (19) + `design/tokens.json`.
CI: `bun test` (or `node --test web/tool-creator-t6dc4.test.mjs` per file header) · `tsc --noEmit` · `cargo test --workspace --locked --no-fail-fast` (Rust touched) · `ruff check .`.
`web/tool-creator-t6dc4.test.mjs` header: `node --test web/tool-creator-t6dc4.test.mjs`.

## Out of scope / left dirty
`web/src/*.mjs` (4 modified), `docs/**` (untracked), `.claude/swarm-state.json` (stray — `git checkout --` it or leave), `uv.lock` + `rust/Cargo.lock` (env). `omp/src/*` untouched — no changes observed.
