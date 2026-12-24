#!/usr/bin/env python3
"""Generate per-crate BUILD.bazel files for the swarm Rust workspace.

Parses each member crate's Cargo.toml, resolves workspace-inherited deps
from the root [workspace.dependencies], and emits rust_library/rust_binary/
rust_test targets in the estate pattern:
  - path deps        -> //crates/<dir>:<crate>
  - third-party deps -> @crates//:<dep>   (crate_universe)
  - crate_features   -> union of features requested by all dependents + defaults
Excluded crates get a comment-only BUILD.bazel stating the reason.
"""
import glob
import json
import os
import subprocess
import sys
import tomllib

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

# Proc-macro crates in the resolved graph: rules_rust requires these in
# proc_macro_deps, not deps.
_metadata = json.loads(
    subprocess.check_output(["cargo", "metadata", "--format-version", "1", "--locked"])
)
PROC_MACROS = {
    p["name"]
    for p in _metadata["packages"]
    if any("proc-macro" in t["kind"] for t in p["targets"])
}


root = tomllib.load(open("Cargo.toml", "rb"))
ws_deps = root.get("workspace", {}).get("dependencies", {})
members = root["workspace"]["members"]
member_dirs = {os.path.basename(m.rstrip("/")): m for m in members}

# dir -> parsed manifest
manifests = {}
for d in sorted(glob.glob("crates/*")):
    if not os.path.isdir(d):
        continue
    try:
        manifests[os.path.basename(d)] = tomllib.load(open(os.path.join(d, "Cargo.toml"), "rb"))
    except Exception as e:
        print(f"WARN: cannot parse {d}/Cargo.toml: {e}", file=sys.stderr)

name_of = {}
for d, m in manifests.items():
    name_of[m["package"]["name"]] = d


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
            for k in ("default-features", "optional"):
                if k in spec:
                    merged[k] = spec[k]
            # Cargo features are additive: the member's add to the workspace's.
            if "features" in spec:
                merged["features"] = merged.get("features", []) + spec["features"]
            spec = merged
    return ("path" if "path" in spec else "crates", spec)


def dep_target_name(dep_name, spec):
    if isinstance(spec, dict) and "package" in spec:
        return spec["package"]
    return dep_name


# First pass: gather features requested on each workspace crate by dependents.
features_wanted = {}  # crate name -> set of features
for d, m in manifests.items():
    for sect in ("dependencies", "dev-dependencies", "build-dependencies"):
        for dep_name, spec in m.get(sect, {}).items():
            kind, data = resolve_dep(dep_name, spec)
            if kind == "path":
                tgt = dep_target_name(dep_name, data)
                feats = data.get("features", []) if isinstance(data, dict) else []
                features_wanted.setdefault(tgt, set()).update(feats)

header = "# Generated in the estate Bazel pattern (see docs/bazel.md). Workspace\n# deps map to //crates/<dir> targets; third-party deps to @crates//: targets\n# resolved by crate_universe from the committed Cargo.lock.\n\n"
loads = ('load("@rules_rust//rust:defs.bzl", "rust_binary", "rust_library", "rust_shared_library", "rust_test")\n'
         'load("@rules_rust//cargo:defs.bzl", "cargo_build_script")\n\n')

for d, m in sorted(manifests.items()):
    pkg = m["package"]
    name = pkg["name"]
    build_path = os.path.join("crates", d, "BUILD.bazel")
    if name in EXCLUDED:
        with open(build_path, "w") as f:
            f.write(f"# {name}: no Bazel targets at introduction.\n#\n")
            reason = EXCLUDED[name]
            words, line = reason.split(), ""
            for w in words:
                if len(line) + len(w) > 95:
                    f.write(f"# {line}\n")
                    line = w
                else:
                    line = f"{line} {w}".strip()
            if line:
                f.write(f"# {line}\n")
        print(f"{name}: EXCLUDED")
        continue

    edition = str(pkg.get("edition", "2021"))
    lib = m.get("lib", {})
    crate_type = lib.get("crate-type")
    proc_macro = lib.get("proc-macro", False)
    lib_path = lib.get("path", "src/lib.rs")
    has_lib = os.path.exists(os.path.join("crates", d, lib_path))
    bins = []
    for b in m.get("bin", []):
        bins.append((b["name"], b.get("path", f"src/bin/{b['name']}.rs")))
    if os.path.exists(os.path.join("crates", d, "src/main.rs")) and not bins:
        bins.append((name, "src/main.rs"))
    # Cargo auto-discovers src/bin/*.rs as binaries.
    for bf in sorted(glob.glob(os.path.join("crates", d, "src", "bin", "*.rs"))):
        bname = os.path.splitext(os.path.basename(bf))[0]
        if all(bname != b[0] for b in bins):
            bins.append((bname, f"src/bin/{os.path.basename(bf)}"))

    has_build_rs_pre = os.path.exists(os.path.join("crates", d, "build.rs"))

    def collect(sect):
        """Return (deps, proc_macro_deps) label lists for a manifest section."""
        labels, proc_labels = [], []
        for dep_name, spec in m.get(sect, {}).items():
            kind, data = resolve_dep(dep_name, spec)
            tgt = dep_target_name(dep_name, data)
            if kind == "path":
                tdir = name_of.get(tgt)
                if tdir is None:
                    print(f"WARN {name}: path dep {tgt} not a member", file=sys.stderr)
                    continue
                label = f"//crates/{tdir}:{tgt}"
            else:
                label = f"@crates//:{tgt}"
            (proc_labels if tgt in PROC_MACROS else labels).append(label)
        return sorted(set(labels)), sorted(set(proc_labels))

    deps, pm_deps = collect("dependencies")
    if has_build_rs_pre:
        deps = sorted(set(deps) | {":build_script"})
    _dd, _dpm = collect("dev-dependencies")
    dev_deps = sorted(set(_dd) | set(deps))
    dev_pm_deps = sorted(set(_dpm) | set(pm_deps))
    build_deps, build_pm_deps = collect("build-dependencies")
    has_build_rs = os.path.exists(os.path.join("crates", d, "build.rs"))
    my_features = sorted(features_wanted.get(name, set()))
    default_feats = m.get("features", {}).get("default", [])
    # cargo default features may name deps (dep:x) or other features; keep only
    # plain feature names that exist in the features table.
    feat_table = set(m.get("features", {}).keys())
    default_plain = [f for f in default_feats if f in feat_table]
    all_features = sorted(set(my_features) | set(default_plain))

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
    pkg_version = pkg.get("version", "0.1.0")
    if isinstance(pkg_version, dict):
        pkg_version = root.get("workspace", {}).get("package", {}).get("version", "0.1.0")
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
        "gsd-sdk": ["//:ws_tests_fixtures", "//:ws_tests_omp_contract"],
    }
    ITEST_COMPILE_DATA_LABELS = {
        "gsd-sdk": ["//:ws_tests_fixtures", "//:ws_tests_omp_contract"],
        "gsd-taskwriter": ["//crates/gsd-route:tests/vectors/transition.json"],
    }

    out = [header, loads, out_extra]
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
        cd = '    compile_data = glob(["**"], exclude = ["**/*.rs", "BUILD.bazel"])'
        if name in LIB_COMPILE_DATA_LABELS:
            cd += " + [\n" + "".join(
                f'        "{x}",\n' for x in LIB_COMPILE_DATA_LABELS[name]
            ) + "    ]"
        out.append(cd + ",")
        if all_features:
            feats = ", ".join(f'"{f}"' for f in all_features)
            out.append(f"    crate_features = [{feats}],")
        out.append(f'    edition = "{edition}",')
        out += rustc_env_lines
        if proc_macro:
            out.append("    proc_macro = True,")
        if deps:
            out.append("    deps = [")
            out += [f'        "{x}",' for x in deps]
            out.append("    ],")
        if pm_deps:
            out.append("    proc_macro_deps = [")
            out += [f'        "{x}",' for x in pm_deps]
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
        out.append(f'    edition = "{edition}",')
        if build_deps:
            out.append("    deps = [")
            out += [f'        "{x}",' for x in build_deps]
            out.append("    ],")
        if build_pm_deps:
            out.append("    proc_macro_deps = [")
            out += [f'        "{x}",' for x in build_pm_deps]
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
            out += [f'        "{x}",' for x in extra_data]
            out.append("    ],")
        if protos:
            # prost-build reads PROTOC: the pinned release from MODULE.bazel,
            # never a protoc installed on the host.
            out.append('    build_script_env = {"PROTOC": "$(execpath //:protoc)"},')
            out.append('    tools = ["//:protoc", "//:protoc_include"],')
        out.append('    visibility = ["//visibility:private"],')
        out.append(")")
        out.append("")
    for bname, bpath in bins:
        if not os.path.exists(os.path.join("crates", d, bpath)):
            continue
        # Bazel target names are unique per package; when the cargo binary
        # shares the library's name (gsd-server), the binary target takes a
        # _bin suffix. The cargo binary name is unchanged under cargo.
        tname = bname + "_bin" if (has_lib and bname == name) else bname
        out.append("rust_binary(")
        out.append(f'    name = "{tname}",')
        out.append('    srcs = glob(["src/**/*.rs"]),')
        out.append(f'    crate_root = "{bpath}",')
        out.append(f'    edition = "{edition}",')
        out += rustc_env_lines
        bdeps = list(deps)
        if has_lib:
            bdeps = sorted(set(bdeps) | {f":{name}"})
        if bdeps:
            out.append("    deps = [")
            out += [f'        "{x}",' for x in bdeps]
            out.append("    ],")
        if pm_deps:
            out.append("    proc_macro_deps = [")
            out += [f'        "{x}",' for x in pm_deps]
            out.append("    ],")
        out.append('    visibility = ["//visibility:public"],')
        out.append(")")
        out.append("")
    if has_lib and not cdylib_only:
        out.append("rust_test(")
        out.append(f'    name = "{name}_test",')
        out.append(f'    crate = ":{name}",')
        out.append('    compile_data = glob(["**"], exclude = ["**/*.rs", "BUILD.bazel"]),')
        out += rustc_env_lines
        if name in UNIT_TEST_DATA:
            out.append("    data = [")
            out += [f'        "{x}",' for x in UNIT_TEST_DATA[name]]
            out.append("    ],")
        if dev_deps:
            out.append("    deps = [")
            out += [f'        "{x}",' for x in dev_deps]
            out.append("    ],")
        if dev_pm_deps:
            out.append("    proc_macro_deps = [")
            out += [f'        "{x}",' for x in dev_pm_deps]
            out.append("    ],")
        out.append('    visibility = ["//visibility:private"],')
        out.append(")")
        out.append("")
    # integration tests in tests/*.rs
    tests_dir = os.path.join("crates", d, "tests")
    if os.path.isdir(tests_dir):
        for tf in sorted(glob.glob(os.path.join(tests_dir, "*.rs"))):
            tname = os.path.splitext(os.path.basename(tf))[0].replace("-", "_")
            out.append("rust_test(")
            out.append(f'    name = "{name}_itest_{tname}",')
            srcs = f'    srcs = ["tests/{os.path.basename(tf)}"]'
            # Modules shared between suites (`mod` files in tests/ subdirectories).
            if glob.glob(os.path.join(tests_dir, "*", "**", "*.rs"), recursive=True):
                srcs += ' + glob(["tests/*/**/*.rs"])'
            out.append(srcs + ",")
            out.append(f'    crate_root = "tests/{os.path.basename(tf)}",')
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
                out += [f'        "{x}",' for x in idata]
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
                out += [f'        "{x}",' for x in ideps]
                out.append("    ],")
            if dev_pm_deps:
                out.append("    proc_macro_deps = [")
                out += [f'        "{x}",' for x in dev_pm_deps]
                out.append("    ],")
            out.append('    visibility = ["//visibility:private"],')
            out.append(")")
            out.append("")
    with open(build_path, "w") as f:
        f.write("\n".join(out))
    print(f"{name}: lib={has_lib} bins={[b[0] for b in bins]} deps={len(deps)} devdeps={len(dev_deps)} features={all_features} buildrs={has_build_rs}")
