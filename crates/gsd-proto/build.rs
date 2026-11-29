use std::env;
use std::error::Error;
use std::fs;
use std::path::Path;

const PROTO_FILES: &[&str] = &["src/gsd.proto"];
const INCLUDE_DIRS: &[&str] = &["src"];
/// Committed sha256 hex of the proto source; the freshness gate below.
const DIGEST_FILE: &str = "proto.digest";
/// Where this script records the digest it computed, for tests/proto_digest.rs.
const COMPUTED_DIGEST_FILE: &str = "proto.digest.computed";

fn main() -> Result<(), Box<dyn Error>> {
    for proto in PROTO_FILES {
        println!("cargo:rerun-if-changed={proto}");
    }
    println!("cargo:rerun-if-changed={DIGEST_FILE}");
    prost_build::Config::new().compile_protos(PROTO_FILES, INCLUDE_DIRS)?;
    enforce_proto_freshness()?;
    Ok(())
}

/// Fails the build when the committed `proto.digest` no longer matches the
/// current proto source, i.e. when `gsd.proto` changed without a regeneration
/// round-trip. `cargo test` re-checks this even when the build script itself is
/// cached (see tests/proto_digest.rs).
fn enforce_proto_freshness() -> Result<(), Box<dyn Error>> {
    let proto = fs::read(PROTO_FILES[0])?;
    let computed = sha256_hex(&proto);
    let computed_path = Path::new(&env::var("OUT_DIR").expect("OUT_DIR is set for build scripts"))
        .join(COMPUTED_DIGEST_FILE);
    fs::write(computed_path, &computed)?;

    let committed = match fs::read_to_string(DIGEST_FILE) {
        Ok(digest) => digest.trim().to_ascii_lowercase(),
        Err(err) => panic!(
            "{DIGEST_FILE} is unreadable ({err}); commit the sha256 hex of {} to it",
            PROTO_FILES[0]
        ),
    };
    if committed != computed {
        panic!(
            "{} no longer matches {DIGEST_FILE} (computed {computed}, committed {committed}); re-run generation and update {DIGEST_FILE}",
            PROTO_FILES[0]
        );
    }
    Ok(())
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = sha256(bytes);
    let mut hex = String::with_capacity(digest.len() * 2);
    for byte in digest {
        hex.push_str(&format!("{byte:02x}"));
    }
    hex
}

/// Minimal dependency-free SHA-256: the freshness gate must not add a hashing
/// crate to the workspace (no-new-dependencies constraint), and build scripts
/// cannot share code with the test target that re-checks them.
fn sha256(bytes: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    // Pad to a whole 512-bit block: 0x80, zeros, then the bit length in
    // big-endian.
    let bit_len = (bytes.len() as u64) * 8;
    let mut padded = bytes.to_vec();
    padded.push(0x80);
    while padded.len() % 64 != 56 {
        padded.push(0);
    }
    padded.extend_from_slice(&bit_len.to_be_bytes());

    // Padding guarantees a whole number of 64-byte blocks, so the remainder
    // from as_chunks is always empty.
    for chunk in padded.as_chunks::<64>().0 {
        let mut w = [0u32; 64];
        for (i, word) in w.iter_mut().enumerate().take(16) {
            *word = u32::from_be_bytes(chunk[i * 4..i * 4 + 4].try_into().expect("whole word"));
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h7] = h;
        for (ki, wi) in K.iter().zip(w.iter()) {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = h7
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(*ki)
                .wrapping_add(*wi);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            h7 = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (slot, round) in h.iter_mut().zip([a, b, c, d, e, f, g, h7]) {
            *slot = slot.wrapping_add(round);
        }
    }

    let mut out = [0u8; 32];
    for (slot, word) in out.as_chunks_mut::<4>().0.iter_mut().zip(h) {
        slot.copy_from_slice(&word.to_be_bytes());
    }
    out
}
