# Bazel in this repo

Bazel was introduced additively (Wave 3 of the Autonogrammer-ecosystem Bazel
programme) alongside the existing cargo / maturin tooling. Nothing was removed:
cargo remains a supported way to build and test this workspace, and the
installable Python package is still produced by maturin. Bazel gives the estate
one hermetic, incremental build graph across repos; this file is the written
standard for how it is wired here, mirroring `docs/bazel.md` in Core
(gsd-pstack) and Ultrathink.

## Pin and mode

- `.bazelversion` pins **Bazel 9.4.0** (the estate pin). Use `bazelisk`, which
  reads the pin.
- **Bzlmod only**: dependencies are declared in `MODULE.bazel`; there is no
  `WORKSPACE` file. `MODULE.bazel.lock` is committed and
  `--lockfile_mode=error` is set in `.bazelrc`, so a stale lockfile fails the
  build instead of silently re-resolving. After changing `MODULE.bazel` or
  `Cargo.toml` / `Cargo.lock`, run `bazelisk mod deps --lockfile_mode=update`
  (it overrides the `.bazelrc` setting) and commit the result.
  CI checks that the lockfile is committed and never rewrites it.
- `.bazelrc` also provides `--config=ci` (no interactive UI, no color).

## Run locally

Install Bazelisk (`brew install bazelisk`, or the `@bazel/bazelisk` npm
package). Personal flags, such as a remote cache, go in `~/.bazelrc`, which
Bazel reads for every workspace; do not add a `user.bazelrc` to the repository
root. The committed configuration (`.bazelrc`, `tools/bazel.rc`,
`MODULE.bazel` and the `BUILD.bazel` files) is code: a change to any of them
changes local and CI builds, so it gets the same review as any other change.

## CI

`.github/workflows/bazel.yml` checks out with `persist-credentials: false`,
sets up Bazel with a pinned `bazel-contrib/setup-bazel` (only pushes to `main`
write its caches), checks that `MODULE.bazel.lock` is committed, then runs
`bazel build //... --config=ci` and `bazel test //... --config=ci`. Actions are
pinned to full commit SHAs, as the organisation's pin policy requires.

## Layout

- `MODULE.bazel` — module `swarm`. Rulesets: `platforms`, `rules_shell`
  (smoke tests), `rules_cc` (the host C toolchain), `rules_python` (hermetic Python 3.13 toolchain + the
  source-only Python target), and `rules_rust` with `crate_universe`:
  third-party crates are spliced from the committed `Cargo.lock`
  (`crate.from_cargo(name = "crates", ...)`), so Bazel and cargo resolve the
  exact same dependency versions. The Rust toolchain is pinned in
  `MODULE.bazel` to **1.98.1, edition 2021**, matching `rust-toolchain.toml`.
- Root `BUILD.bazel` — the smoke tests (`//:bazel_smoke`,
  `//:python_smoke`), the source-only Python target `//:swarm_py` (the
  `swarm/` package sources; the package imports the maturin-built
  `swarm._native` at runtime, so this target carries sources only), and the
  workspace-level filegroups that Rust parity tests read at runtime
  (`omp_src_tree`, `ws_tests_fixtures`, `ws_tests_parity`,
  `ws_tests_omp_contract`, `swarm/errors.py`).
- `crates/<crate>/BUILD.bazel` — one package per workspace member. The files
  are **generated from the members' `Cargo.toml`s** by
  `bazel/gen_crate_builds.py`; regenerate after changing a member's
  dependencies, features, bins or test layout, and review the diff like any
  other generated file. Conventions the generator encodes:
  - path dependencies become `//crates/<dir>:<name>` labels; third-party
    dependencies become `@crates//:<name>`; proc-macro crates are routed to
    `proc_macro_deps` (a rules_rust requirement);
  - features are read from `cargo tree` (normal and build edges): the set
    cargo's resolver activates for a full-workspace build, without
    dev-dependency features (run `cargo fetch --locked` once first, the
    generator runs cargo offline);
  - a member's `build.rs` becomes a `cargo_build_script` consumed through
    the library's `deps` (rules_rust picks up its `BuildInfo` from there);
  - `CARGO_PKG_NAME` / `CARGO_PKG_VERSION` / `CARGO_MANIFEST_DIR` are set
    via `rustc_env` (rules_rust does not provide them for hand-written
    targets). `CARGO_MANIFEST_DIR` is the workspace-relative package path:
    test binaries run from the runfiles root, so runtime reads relative to it
    resolve as under cargo. Unlike cargo's it is not absolute, so do not build
    an `include_str!` path from it (use a path relative to the source file);
  - every target carries `compile_data` with the crate's non-Rust files
    (test vectors, fixtures, WIT files), because cargo sees the whole crate
    directory and sources `include_str!` from it. Cross-tree compile-time
    reads (workspace `tests/` trees, a sibling crate's vectors) are wired as
    explicit `compile_data` labels, never copied;
  - `src/bin/*.rs` files become `rust_binary` targets, as cargo's
    auto-discovery does; a binary whose name collides with the library
    target gets a `_bin` suffix on the target only (the cargo binary name
    is unchanged).
- `bazel/` — the smoke scripts and the BUILD generator.
- `.bazelignore` — `node_modules`, `dist`, `target`, `.venv` and friends are
  invisible to Bazel.

## Build and test

```sh
bazelisk build //...            # 21 workspace members, binaries, tests
bazelisk test //... --config=ci # every test target not tagged manual
```

## Coverage and exclusions

Native targets exist for 21 of the 25 workspace members, including the
`gsd-server` binary and its `soak_two_projects` helper. Excluded, with the
reason recorded in a comment-only `BUILD.bazel` at the point of use:

- `gsd-sandbox` — its `build.rs` runs a nested `cargo build` of the
  `gsd-guest` wasm component (wasm32 target, host toolchain, network), which
  a Bazel build-script sandbox does not provide. Modelling the guest
  component as a Bazel target is a follow-up.
- `gsd-adapter` — depends on `gsd-sandbox` (cascade).
- `gsd-nif` (package `gsd_nif`) — the Elixir-facing rustler NIF; no BEAM
  toolchain is modelled. Its pure-Rust core, `gsd-nif-core`, is a normal
  target.
- `gsd-ipc`, `gsd-cli` — excluded from the cargo workspace upstream
  (incomplete module tree / invalid manifest); Bazel mirrors upstream.
- `crates/concurrency` — a stray directory, not a workspace member; cargo
  does not build it either.
- The `rust/` tree is a standalone workspace (`gsd_orchestrator`) that
  upstream keeps independent; it is untouched.

Declared `manual` (built on demand, not in `//...`; cargo keeps covering
them):

- `gsd-taskwriter` integration tests — they drive the Python implementation
  in a writable checkout (shelling out to `python3` against `swarm/*.py` and
  writing task files; `SWARM_REPO_ROOT` is their own escape hatch).
- `gsd-proto`'s `proto_digest` integration test — reads the build script's
  `OUT_DIR` artefacts at runtime by their cargo path; Bazel does not stage
  build-script outputs into test runfiles at that path.

## Known caveats

- **PyO3**: `gsd-python`'s library compiles natively under Bazel, including
  its PyO3 dependencies, with `crate_name = "_native"` matching the
  `[lib] name` in its `Cargo.toml`. Producing the installable Python
  extension module remains maturin's job; Bazel-native PyO3 packaging is a
  follow-up, not part of this wave.
- **protoc**: `gsd-proto`'s build script (prost-build) uses the release
  binary pinned by version and sha256 in `MODULE.bazel` (`//:protoc`, for
  Linux x86_64 / arm64 and macOS arm64; other platforms fail with a message
  naming this list), so Bazel needs no installed `protoc`. Cargo builds still find `protoc` on the host `PATH`.
- The TypeScript trees (`omp/`, `web/`) are not modelled; they keep their
  existing tooling. The Python pytest suite likewise keeps running under
  the existing maturin-based tooling — `//:swarm_py` is a source target,
  not a test runner.

## Adding a target

1. Prefer adding the dependency / bin / test in the member's `Cargo.toml`
   (cargo stays the source of truth), then run
   `python3 bazel/gen_crate_builds.py` and commit the regenerated
   `BUILD.bazel` files.
2. If a test reads files outside its crate at runtime, add them as `data`
   (root filegroups exist for the workspace `tests/` trees and `omp/src`);
   if it reads them at compile time, use `compile_data` labels instead.
3. Never weaken a test to make it pass under Bazel. If a test genuinely
   cannot run in the sandbox, tag it `manual` with the measured reason in a
   comment, as above.
