#!/usr/bin/env python3
"""Generate per-crate BUILD.bazel files for the swarm Rust workspace.

Parses each member crate's Cargo.toml, resolves workspace-inherited deps
from the root [workspace.dependencies], and emits rust_library/rust_binary/
rust_test targets in the estate pattern:
  - path deps        -> //crates/<dir>:<crate>
  - third-party deps -> @crates//:<dep>   (crate_universe)
  - crate_features   -> what cargo activates for a normal (non-dev) workspace build
Excluded crates get a comment-only BUILD.bazel stating the reason.
"""
import glob
import json
import os
import subprocess
import sys
import textwrap
import tomllib
from itertools import starmap

EXCLUDED = {
    "gsd-sandbox": (
        "Excluded from Bazel at introduction: its build.rs runs a nested "
        "`cargo build` of the gsd-guest wasm component (wasm32-unknown-unknown) "
        "with the host toolchain and network access, which a Bazel build-script "
        "sandbox does not provide. The cargo build keeps covering it; modelling "
        "the guest component as a Bazel target is a follow-up."
    ),
    "gsd-adapter": (
        "Excluded from Bazel at introduction: it depends on gsd-sandbox, whose "
        "build.rs runs a nested cargo build of the wasm guest (see "
        "//crates/gsd-sandbox). It lands when gsd-sandbox does."
    ),
    "gsd_nif": (
        "Excluded from Bazel at introduction: the Elixir-facing NIF crate "
        "(rustler). No BEAM toolchain is modelled in Bazel in this programme; "
        "the cargo/mix build keeps covering it. Its pure-Rust core, "
        "gsd-nif-core, is a normal target."
    ),
    "gsd-ipc": "Excluded upstream in the cargo workspace itself (incomplete module tree).",
    "gsd-cli": "Excluded upstream in the cargo workspace itself (invalid manifest).",
    "concurrency": "Not a member of the cargo workspace (stray crate directory); not built by cargo either.",
}

if not os.path.exists("Cargo.toml"):
    sys.exit("gen_crate_builds.py: run from the repository root (no Cargo.toml here)")


def cargo(*args):
    # Offline and locked: the graph is the committed Cargo.lock (`cargo fetch` first).
    return subprocess.check_output(["cargo", *args, "--locked", "--offline"], text=True)


def load_toml(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


_metadata = json.loads(cargo("metadata", "--format-version", "1"))
# Only these manifests have been validated by cargo.
MEMBER_DIRS = {
    os.path.dirname(p["manifest_path"])
    for p in _metadata["packages"]
    if p["id"] in set(_metadata["workspace_members"])
}

# Proc-macro crates in the resolved graph: rules_rust requires these in
# proc_macro_deps, not deps.
PROC_MACROS = {
    p["name"]
    for p in _metadata["packages"]
    if any("proc-macro" in t["kind"] for t in p["targets"])
}


root = load_toml("Cargo.toml")
ws_deps = root.get("workspace", {}).get("dependencies", {})

name_of: dict[str, str] = {}  # package name -> dir


def member_manifest(d: str) -> tuple[str, dict] | None:
    """(dir name, manifest) of a workspace member or excluded crate; None for anything else under crates/."""
    base = os.path.basename(d)
    if os.path.realpath(d) in MEMBER_DIRS:
        manifest = load_toml(os.path.join(d, "Cargo.toml"))
        name_of[manifest["package"]["name"]] = base
    elif base in EXCLUDED:
        # Comment-only BUILD file: the non-member manifest is never read.
        manifest = {"package": {"name": base}}
    else:
        # A stray manifest is unvalidated text that must not reach a BUILD file.
        print(f"WARN: skipping {d}: not a workspace member", file=sys.stderr)
        return None
    return base, manifest


# dir -> parsed manifest
manifests = dict(filter(None, map(member_manifest, filter(os.path.isdir, sorted(glob.glob("crates/*"))))))

# package name -> features cargo's resolver activates for a normal build of the
# workspace (dev-dependency features are not unified into it).
FEATURES: dict[str, set[str]] = {}


def record_features(line: str) -> None:
    package, _, features = line.partition("|")
    # A package can repeat (per target); keep every feature it is listed with.
    FEATURES.setdefault(package.split()[0], set()).update(features.split(" ")[0].split(","))


all((record_features(line) or True) for line in filter(None, cargo(
    "tree", "--workspace", "--edges", "normal,build", "--target", "all",
    "--prefix", "none", "--format", "{p}|{f}",
).splitlines()))


def resolve_dep(dep_name, spec):
    """Return (kind, data) where kind in {'path','crates','skip'}."""
    if isinstance(spec, str):
        return ("crates", {"version": spec})
    if not isinstance(spec, dict):
        return ("crates", {})
    if spec.get("workspace"):
        ws = ws_deps.get(dep_name)
        if ws is not None:
            merged = dict(ws) if isinstance(ws, dict) else {"version": ws}
            merged.update({k: spec[k] for k in ("default-features", "optional") if k in spec})
            # Cargo features are additive: the member's add to the workspace's.
            if "features" in spec:
                merged["features"] = merged.get("features", []) + spec["features"]
            spec = merged
    return ("path" if "path" in spec else "crates", spec)


def dep_target_name(dep_name, spec):
    if isinstance(spec, dict) and "package" in spec:
        return spec["package"]
    return dep_name


header = "# Generated in the estate Bazel pattern (see docs/bazel.md). Workspace\n# deps map to //crates/<dir> targets; third-party deps to @crates//: targets\n# resolved by crate_universe from the committed Cargo.lock.\n\n"


def excluded_reason(name: str) -> str:
    """The comment-only BUILD file of an excluded crate, its reason wrapped at 95 columns."""
    reason = " ".join(EXCLUDED[name].split())
    wrapped = textwrap.wrap(reason, width=96, break_long_words=False, break_on_hyphens=False)
    return f"# {name}: no Bazel targets at introduction.\n#\n" + "".join(f"# {line}\n" for line in wrapped)


def emit_crate(d: str, m: dict) -> None:
    pkg = m["package"]
    name = pkg["name"]
    build_path = os.path.join("crates", d, "BUILD.bazel")
    if name in EXCLUDED:
        with open(build_path, "w") as f:
            f.write(excluded_reason(name))
        print(f"{name}: EXCLUDED")
        return

    def package_field(key, default):
        value = pkg.get(key, default)
        if isinstance(value, dict):  # `key.workspace = true`
            value = root.get("workspace", {}).get("package", {}).get(key, default)
        return value

    edition = package_field("edition", "2021")
    lib = m.get("lib", {})
    crate_type = lib.get("crate-type")
    proc_macro = lib.get("proc-macro", False)
    lib_path = lib.get("path", "src/lib.rs")
    has_lib = os.path.exists(os.path.join("crates", d, lib_path))
    bins = [(b["name"], b.get("path", f"src/bin/{b['name']}.rs")) for b in m.get("bin", [])]
    # Cargo adds src/main.rs as the package binary unless a [[bin]] claims the name or the path.
    if os.path.exists(os.path.join("crates", d, "src/main.rs")) and all(
        b != name and p != "src/main.rs" for b, p in bins
    ):
        bins.append((name, "src/main.rs"))
    # Cargo auto-discovers src/bin/*.rs and src/bin/*/main.rs as binaries.
    bin_dir = os.path.join("crates", d, "src", "bin")

    def discover_bin(source: str) -> None:
        bpath = os.path.relpath(source, os.path.join("crates", d))
        parts = bpath.split(os.sep)
        bname = parts[2] if len(parts) == 4 else os.path.splitext(parts[2])[0]
        if all(bname != b and bpath != p for b, p in bins):
            bins.append((bname, bpath))

    found = glob.glob(os.path.join(bin_dir, "*.rs")) + glob.glob(os.path.join(bin_dir, "*", "main.rs"))
    all((discover_bin(source) or True) for source in sorted(found))

    has_build_rs_pre = os.path.exists(os.path.join("crates", d, "build.rs"))

    def collect(sect):
        """Return (deps, proc_macro_deps) label lists for a manifest section."""

        def dep_label(dep_name: str, spec: object) -> tuple[bool, str] | None:
            """(is proc macro, label), or None for a path dep outside the workspace."""
            kind, data = resolve_dep(dep_name, spec)
            tgt = dep_target_name(dep_name, data)
            if kind != "path":
                return tgt in PROC_MACROS, f"@crates//:{tgt}"
            tdir = name_of.get(tgt)
            if tdir is None:
                print(f"WARN {name}: path dep {tgt} not a member", file=sys.stderr)
                return None
            return tgt in PROC_MACROS, f"//crates/{tdir}:{tgt}"

        found = list(filter(None, starmap(dep_label, m.get(sect, {}).items())))
        return (
            sorted({label for is_proc, label in found if not is_proc}),
            sorted({label for is_proc, label in found if is_proc}),
        )

    deps, pm_deps = collect("dependencies")
    if has_build_rs_pre:
        deps = sorted(set(deps) | {":build_script"})
    _dd, _dpm = collect("dev-dependencies")
    dev_deps = sorted(set(_dd) | set(deps))
    dev_pm_deps = sorted(set(_dpm) | set(pm_deps))
    build_deps, build_pm_deps = collect("build-dependencies")
    has_build_rs = os.path.exists(os.path.join("crates", d, "build.rs"))
    all_features = sorted(FEATURES.get(name, set()) - {""})

    cdylib_only = crate_type == ["cdylib"]
    if name == "gsd-route":
        # A sibling crate's integration test include_str!s this vector file.
        out_extra = 'exports_files(glob(["tests/vectors/*.json"]))\n\n'
    else:
        out_extra = ""

    # Cargo-provided compile-time env the sources read via env!(): rules_rust
    # does not set these for hand-written targets, so they are declared.
    # CARGO_MANIFEST_DIR is the workspace-relative package path: at test
    # runtime the working directory is the runfiles root, so relative reads
    # (CARGO_MANIFEST_DIR/../../tests/...) resolve the same way as in cargo.
    pkg_version = package_field("version", "0.1.0")
    rustc_env_lines = [
        "    rustc_env = {",
        f'        "CARGO_MANIFEST_DIR": "crates/{d}",',
        f'        "CARGO_PKG_NAME": "{name}",',
        f'        "CARGO_PKG_VERSION": "{pkg_version}",',
        "    },",
    ]

    # Cross-tree files that specific tests read at runtime through
    # CARGO_MANIFEST_DIR-relative paths, supplied as data (runfiles).
    UNIT_TEST_DATA = {
        "gsd-sched-core": ["//:ws_tests_parity"],
        "gsd-sdk": ["//:omp_src_tree"],
    }
    ITEST_DATA = {
        "gsd-codes": ["//:swarm/errors.py"],
        "gsd-nif-core": ["//:ws_tests_fixtures"],
        "gsd-python": ["//:swarm/errors.py"],
        "gsd-redact": ["//:ws_tests_fixtures"],
        "gsd-route": ["//:ws_tests_fixtures"],
        "gsd-sdk": ["//:omp_src_tree"],
    }
    # Integration suites that drive the Python implementation in a writable
    # checkout (they shell out to python3 against swarm/*.py and write task
    # files): not sandbox-shaped, declared manual with the reason.
    MANUAL_ITEST_CRATES = {"gsd-taskwriter"}
    # Individual integration tests that read build-script OUT_DIR artefacts
    # at runtime by their cargo path: Bazel does not stage build-script
    # outputs into test runfiles at that path. Cargo keeps covering them.
    MANUAL_ITESTS = {("gsd-proto", "proto_digest")}

    # Compile-time include_str! reads that leave the crate directory and land
    # in workspace-level trees (or a sibling crate): supplied as compile_data
    # labels so the files are action inputs at the same workspace paths.
    LIB_COMPILE_DATA_LABELS = {
        "gsd-route": ["//:swarm/continuum/charts/task.chart.json"],
        "gsd-sdk": ["//:ws_tests_fixtures", "//:ws_tests_omp_contract"],
    }
    ITEST_COMPILE_DATA_LABELS = {
        "gsd-sdk": ["//:ws_tests_fixtures", "//:ws_tests_omp_contract"],
        "gsd-taskwriter": ["//crates/gsd-route:tests/vectors/transition.json"],
    }

    # Binaries and the build script compile crate sources too, so they get the library's set.
    lib_compile_data = '    compile_data = glob(["**"], exclude = ["**/*.rs", "BUILD.bazel"])'
    if name in LIB_COMPILE_DATA_LABELS:
        lib_compile_data += " + [\n" + "".join(
            f'        "{x}",\n' for x in LIB_COMPILE_DATA_LABELS[name]
        ) + "    ]"
    lib_compile_data += ","

    out = [header, out_extra]
    if has_lib:
        # cdylib-only crates (the wasm guest) become rust_shared_library; all
        # others rust_library. The attribute tail below is shared.
        out.append("rust_shared_library(" if cdylib_only else "rust_library(")
        out.append(f'    name = "{name}",')
        out.append('    srcs = glob(["src/**/*.rs"]),')
        out.append(f'    crate_root = "{lib_path}",')
        lib_name = lib.get("name")
        if lib_name and lib_name != name:
            # Cargo [lib] name override (gsd-python builds the _native module).
            out.append(f'    crate_name = "{lib_name}",')
        # Non-Rust files of the crate (test vectors, fixtures, WIT files):
        # cargo sees the whole crate directory; include_str!/include_bytes!
        # in sources and tests resolve relative paths against it.
        out.append(lib_compile_data)
        if all_features:
            feats = ", ".join(f'"{f}"' for f in all_features)
            out.append(f"    crate_features = [{feats}],")
        out.append(f'    edition = "{edition}",')
        out.extend(rustc_env_lines)
        if proc_macro:
            out.append("    proc_macro = True,")
        if deps:
            out.append("    deps = [")
            out.extend([f'        "{x}",' for x in deps])
            out.append("    ],")
        if pm_deps:
            out.append("    proc_macro_deps = [")
            out.extend([f'        "{x}",' for x in pm_deps])
            out.append("    ],")
        if has_build_rs:
            # rules_rust consumes a cargo_build_script from deps (BuildInfo).
            out.append("    # The build script target rides in deps: rules_rust picks up")
            out.append("    # its BuildInfo (OUT_DIR, rustc env/flags) from there.")
            pass
        out.append('    visibility = ["//visibility:public"],')
        out.append(")")
        out.append("")
    if has_build_rs:
        out.append("cargo_build_script(")
        out.append('    name = "build_script",')
        out.append('    srcs = ["build.rs"] + glob(["src/**/*.rs"]),')
        out.append('    crate_root = "build.rs",')
        out.append(lib_compile_data)
        out.append(f'    edition = "{edition}",')
        if build_deps:
            out.append("    deps = [")
            out.extend([f'        "{x}",' for x in build_deps])
            out.append("    ],")
        if build_pm_deps:
            out.append("    proc_macro_deps = [")
            out.extend([f'        "{x}",' for x in build_pm_deps])
            out.append("    ],")
        # Files the build script reads relative to CARGO_MANIFEST_DIR
        # (gsd-proto: src/gsd.proto is in srcs; the digest pin rides as data).
        extra_data = []
        if os.path.exists(os.path.join("crates", d, "proto.digest")):
            extra_data.append("proto.digest")
        # Non-Rust sources the build script reads (e.g. .proto files).
        protos = sorted(glob.glob(os.path.join("crates", d, "src", "**", "*.proto"), recursive=True))
        extra_data += [os.path.relpath(pf, os.path.join("crates", d)) for pf in protos]
        if extra_data:
            out.append("    data = [")
            out.extend([f'        "{x}",' for x in extra_data])
            out.append("    ],")
        if protos:
            # prost-build reads PROTOC: the pinned release from MODULE.bazel,
            # never a protoc installed on the host.
            out.append('    build_script_env = {"PROTOC": "$(execpath //:protoc)"},')
            out.append('    tools = ["//:protoc", "//:protoc_include"],')
        out.append('    visibility = ["//visibility:private"],')
        out.append(")")
        out.append("")

    def emit_binary(bname: str, bpath: str) -> None:
        if not os.path.exists(os.path.join("crates", d, bpath)):
            return
        # Bazel target names are unique per package; when the cargo binary
        # shares the library's name (gsd-server), the binary target takes a
        # _bin suffix. The cargo binary name is unchanged under cargo.
        tname = bname + "_bin" if (has_lib and bname == name) else bname
        out.append("rust_binary(")
        out.append(f'    name = "{tname}",')
        out.append('    srcs = glob(["src/**/*.rs"]),')
        out.append(f'    crate_root = "{bpath}",')
        out.append(lib_compile_data)
        out.append(f'    edition = "{edition}",')
        out.extend(rustc_env_lines)
        bdeps = list(deps)
        if has_lib:
            bdeps = sorted(set(bdeps) | {f":{name}"})
        if bdeps:
            out.append("    deps = [")
            out.extend([f'        "{x}",' for x in bdeps])
            out.append("    ],")
        if pm_deps:
            out.append("    proc_macro_deps = [")
            out.extend([f'        "{x}",' for x in pm_deps])
            out.append("    ],")
        out.append('    visibility = ["//visibility:public"],')
        out.append(")")
        out.append("")

    all((emit_binary(*binary) or True) for binary in bins)
    if has_lib and not cdylib_only:
        out.append("rust_test(")
        out.append(f'    name = "{name}_test",')
        out.append(f'    crate = ":{name}",')
        out.append('    compile_data = glob(["**"], exclude = ["**/*.rs", "BUILD.bazel"]),')
        out.extend(rustc_env_lines)
        if name in UNIT_TEST_DATA:
            out.append("    data = [")
            out.extend([f'        "{x}",' for x in UNIT_TEST_DATA[name]])
            out.append("    ],")
        if dev_deps:
            out.append("    deps = [")
            out.extend([f'        "{x}",' for x in dev_deps])
            out.append("    ],")
        if dev_pm_deps:
            out.append("    proc_macro_deps = [")
            out.extend([f'        "{x}",' for x in dev_pm_deps])
            out.append("    ],")
        out.append('    visibility = ["//visibility:private"],')
        out.append(")")
        out.append("")
    # integration tests in tests/*.rs
    tests_dir = os.path.join("crates", d, "tests")
    if os.path.isdir(tests_dir):
        # Cargo's test targets are tests/*.rs and tests/*/main.rs.
        suites = glob.glob(os.path.join(tests_dir, "*.rs")) + glob.glob(os.path.join(tests_dir, "*", "main.rs"))

        def emit_suite(tf: str) -> None:
            root_rs = os.path.relpath(tf, os.path.join("crates", d))
            in_dir = os.path.basename(tf) == "main.rs" and os.path.dirname(tf) != tests_dir
            stem = os.path.basename(os.path.dirname(tf)) if in_dir else os.path.splitext(os.path.basename(tf))[0]
            tname = stem.replace("-", "_")
            out.append("rust_test(")
            out.append(f'    name = "{name}_itest_{tname}",')
            # Modules shared between suites (`mod` files in tests/ subdirectories);
            # that glob already holds a directory suite's own main.rs.
            srcs = [] if in_dir else [f'["{root_rs}"]']
            if glob.glob(os.path.join(tests_dir, "*", "**", "*.rs"), recursive=True):
                srcs.append('glob(["tests/*/**/*.rs"])')
            out.append(f"    srcs = {' + '.join(srcs)},")
            out.append(f'    crate_root = "{root_rs}",')
            cd = '    compile_data = glob(["**"], exclude = ["**/*.rs", "BUILD.bazel"])'
            if name in ITEST_COMPILE_DATA_LABELS:
                cd += " + [\n" + "".join(
                    f'        "{x}",\n' for x in ITEST_COMPILE_DATA_LABELS[name]
                ) + "    ]"
            out.append(cd + ",")
            out.append("    # rustc_env as for the library, plus CARGO_TARGET_TMPDIR")
            out.append("    # (compile-time for env!() readers; /tmp is the scratch base).")
            out.append("    rustc_env = {")
            out.append(f'        "CARGO_MANIFEST_DIR": "crates/{d}",')
            out.append(f'        "CARGO_PKG_NAME": "{name}",')
            out.append(f'        "CARGO_PKG_VERSION": "{pkg_version}",')
            out.append('        "CARGO_TARGET_TMPDIR": "/tmp",')
            out.append("    },")
            idata = list(ITEST_DATA.get(name, []))
            if name == "gsd-server" and tname == "soak_two_projects":
                idata.append(":soak_two_projects")
                out.append("    env = {")
                out.append('        "CARGO_BIN_EXE_soak_two_projects": "$(execpath :soak_two_projects)",')
                out.append("    },")
            if idata:
                out.append("    data = [")
                out.extend([f'        "{x}",' for x in idata])
                out.append("    ],")
            if name in MANUAL_ITEST_CRATES:
                out.append("    # Manual: this suite drives the Python implementation in a")
                out.append("    # writable checkout (python3 against swarm/*.py, writes task")
                out.append("    # files; SWARM_REPO_ROOT is its own escape hatch). Not")
                out.append("    # sandbox-shaped; cargo keeps covering it.")
                out.append('    tags = ["manual"],')
            if (name, tname) in MANUAL_ITESTS:
                out.append("    # Manual: reads the build script's OUT_DIR artefacts at")
                out.append("    # runtime by their cargo path; Bazel does not stage")
                out.append("    # build-script outputs into test runfiles at that path.")
                out.append('    tags = ["manual"],')
            out.append(f'    edition = "{edition}",')
            ideps = list(dev_deps)
            if has_lib and not cdylib_only:
                ideps = sorted(set(ideps) | {f":{name}"})
            if ideps:
                out.append("    deps = [")
                out.extend([f'        "{x}",' for x in ideps])
                out.append("    ],")
            if dev_pm_deps:
                out.append("    proc_macro_deps = [")
                out.extend([f'        "{x}",' for x in dev_pm_deps])
                out.append("    ],")
            out.append('    visibility = ["//visibility:private"],')
            out.append(")")
            out.append("")

        all((emit_suite(suite) or True) for suite in sorted(suites))
    # Load only the rules this package instantiates.
    rules = {line[:-1] for line in out if line.startswith(("rust_", "cargo_")) and line.endswith("(")}

    def load_line(bzl: str, used: set[str]) -> str:
        names = ", ".join(f'"{r}"' for r in sorted(used))
        return f'load("@rules_rust//{bzl}:defs.bzl", {names})\n'

    used_rules = (("rust", rules - {"cargo_build_script"}), ("cargo", rules & {"cargo_build_script"}))
    loads = [load_line(bzl, used) for bzl, used in used_rules if used]
    out.insert(1, "".join(loads))
    with open(build_path, "w") as f:
        f.write("\n".join(out))
    print(f"{name}: lib={has_lib} bins={[b[0] for b in bins]} deps={len(deps)} devdeps={len(dev_deps)} features={all_features} buildrs={has_build_rs}")


all((emit_crate(name, manifest) or True) for name, manifest in sorted(manifests.items()))
