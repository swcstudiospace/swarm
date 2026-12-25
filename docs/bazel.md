# Bazel

This repository builds and tests with [Bazel](https://bazel.build) 9.4.0. Bazel is additive. The existing
tooling for Rust, Python, TypeScript and Elixir keeps working unchanged, and Bazel targets are added one package at a time, next to the
code they build.

## Layout

| Path | Purpose |
| --- | --- |
| `.bazelversion` | The Bazel version. Bazelisk reads it, and CI does too. |
| `MODULE.bazel` | Module and dependency declarations (bzlmod). Versions are exact. |
| `MODULE.bazel.lock` | The resolved dependency graph. It is committed and CI checks it. |
| `.bazelrc` | Shared flags, plus the `ci` config. |
| `.bazelignore` | Directories Bazel never loads (`node_modules` and build output). |
| `BUILD.bazel` | Targets, one per package that adopts Bazel. |

## Run locally

Install Bazelisk (`brew install bazelisk`, or the `@bazel/bazelisk` npm package). It fetches the version in
`.bazelversion`, then:

```sh
bazel build //...
bazel test //...
```

Personal flags, such as a remote cache, go in `~/.bazelrc`, which Bazel reads for every workspace. Nothing reads
a personal file from the repository root, so do not add a `user.bazelrc` there. The committed configuration
(`.bazelrc`, `tools/bazel.rc`, `MODULE.bazel` and `BUILD.bazel`) is code: a change to any of them changes local
and CI builds, so it gets the same review as any other change.

## Add a target

1. Add a `BUILD.bazel` next to the sources and load rules from their own module, for example
   `load("@rules_python//python:defs.bzl", "py_test")`.
2. If the rules need a new module, add `bazel_dep(name = ..., version = ...)` with an exact version to
   `MODULE.bazel`.
3. Run `bazel mod deps --lockfile_mode=update` and commit `MODULE.bazel.lock` with the change.
4. Run `bazel test //path/to/package/...` before you push.

## Lockfile policy

`.bazelrc` sets `--lockfile_mode=error`, so a build never rewrites the lockfile. A stale lockfile fails the
build and test steps, and CI checks that `MODULE.bazel.lock` is committed. CI never runs a resolution that
rewrites the lockfile.

## CI

`.github/workflows/bazel.yml` checks out with `persist-credentials: false`, sets up Bazel with a pinned
`bazel-contrib/setup-bazel`, checks the lockfile, then runs `bazel build //... --config=ci` and
`bazel test //... --config=ci`. Actions are pinned to full commit SHAs, as the organisation's pin policy
requires.

## Status

Seeded targets:
- `//crates/gsd-codes:gsd_codes_unit_test`, the `gsd-codes` crate's unit tests (no third-party crates).
- `//:python_smoke` (hermetic Python 3.13 toolchain) and `//:bazel_smoke`.

Not migrated yet (these keep their existing tooling):
- `crates/gsd-codes/tests/errors_parity.rs`: it reads `swarm/errors.py` outside the crate, so it needs a Bazel data dependency first.
- The other Cargo crates (use `crate_universe` with `Cargo.lock`).
- The Python tooling (`uv`, `pyproject.toml`) and the TypeScript `web` and `omp` packages.
- `elixir/swarm_control` (Mix).
