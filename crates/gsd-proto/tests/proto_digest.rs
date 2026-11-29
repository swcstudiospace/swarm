//! Independent freshness check for the generated-types crate: the committed
//! `proto.digest` must match what `build.rs` hashed from the current
//! `gsd.proto`. `cargo test` re-derives this even when the build script itself
//! is cached, because build.rs rewrites its computed digest on every run.

use std::fs;

#[test]
fn committed_digest_matches_the_proto_build_rs_hashed() {
    let computed = fs::read_to_string(concat!(env!("OUT_DIR"), "/proto.digest.computed")).expect(
        "build.rs always runs before this crate compiles and records the digest it computed",
    );
    let committed = include_str!("../proto.digest");

    assert_eq!(
        committed.trim().to_ascii_lowercase(),
        computed.trim().to_ascii_lowercase(),
        "proto.digest is stale: re-run generation and update proto.digest"
    );
}
