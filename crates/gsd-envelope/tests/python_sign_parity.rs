//! Cross-language sign/verify parity with the Python oracle `swarm/envelope.py`
//! (R16, SPE-39176), over a fixed payload and fixed throwaway test keys.
//!
//! The expected bytes below were generated once from the REAL oracle by running
//! `swarm.envelope.sign_envelope` (and `_canonical`) with `SWARM_PURE_PYTHON=1` over exactly
//! [`ENVELOPE_TEXT`], with exactly these environment tables; each vector was verified by the
//! oracle's own `verify_envelope` and by a flipped-byte refusal control before being pinned.
//! The Rust test re-derives the same keys at run time and must reproduce the same signature
//! bytes. A failure names the divergence side: the canonical-form test isolates whether the
//! divergence is in the canonical bytes (`_canonical` order, separators, float text) or
//! downstream of them (key choice or MAC/signature computation).
//!
//! The keys are derived at run time from a documented phrase — `sha256(KEY_PHRASE + label)` in
//! hex — the same idiom the crate's other tests use. No key here is a secret, and no host key
//! (`~/.config/agent-swarm/signing-key.hex`, `SWARM_*` of the real environment) is read: the
//! [`KeyMaterial`] comes from [`KeyMaterial::from_lookup`] over a fixed table, with the
//! conventional key file classified absent. The Python key order the vectors pin is the
//! recorded precedence: a loadable `SWARM_ED25519_KEY` seed signs over any `SWARM_SIGNING_KEY`
//! HMAC secret, the dev-key opt-in is last.
//!
//! The committed vectors harness (`tests/vectors.rs` over `tests/vectors/envelope.json`)
//! already replays the generator's full matrix; these tests pin the sign bytes against a
//! freshly generated fixed vector so a Python-side change that the generator misses (for
//! example in `sign_envelope` itself) is caught by the crate's own suite too.

use std::collections::HashMap;
use std::ffi::OsString;

use gsd_envelope::{
    canonical_bytes, parse_envelope, sign_envelope, verify_envelope, KeyFilePresence, KeyMaterial,
    SignOutcome,
};
use gsd_route::{obj_get, Json};
use sha2::{Digest, Sha256};

/// The documented phrase of this vector set; a key named `@label` is `sha256(PHRASE + label)` hex.
const KEY_PHRASE: &str = "gsd-envelope python sign parity test: derived key phrase, not a secret: ";

/// The signed payload, as JSON text. The `é` (written as an escape) pins `ensure_ascii=False`:
/// Python's canonical form carries it as raw UTF-8, and a Rust canonical form that escaped it
/// would fail the canonical test before any signature could match.
const ENVELOPE_TEXT: &str = r#"{"msg_id":"m1","type":"gate.verdict","ttl_s":300,"score":0.5,"payload":{"verdict":"APPROVED","n":[1,2.5,"é"]}}"#;

/// `_canonical` of [`ENVELOPE_TEXT`] under `swarm/envelope.py` (sig excluded, sorted keys,
/// `,`/`:` separators, UTF-8): `{"msg_id":"m1","payload":{"n":[1,2.5,"é"],"verdict":"APPROVED"},
/// "score":0.5,"ttl_s":300,"type":"gate.verdict"}`.
const PINNED_CANONICAL: &[u8] = b"{\"msg_id\":\"m1\",\"payload\":{\"n\":[1,2.5,\"\xc3\xa9\"],\"verdict\":\"APPROVED\"},\"score\":0.5,\"ttl_s\":300,\"type\":\"gate.verdict\"}";

/// `sign_envelope` under `SWARM_SIGNING_KEY = key("hmac")` — the Python HMAC vector.
const PINNED_HMAC_SIG: &str = "hmac:8J512fzSMytfxgWmzCcUJmjd+zr2FHkeNOK9dJ5t8ZM=";

/// `sign_envelope` under `SWARM_ED25519_KEY = key("ed")` — the Python Ed25519 vector.
const PINNED_ED25519_SIG: &str =
    "ed25519:VxwrBgC7Puo5B5TvOmX3us0AE9i/ljeAW6wsGnLZ1ssrR+k7W0t5e19Y5fZutqjAplYl6S7Nqnhh8sF7UayVDw==";

/// `sign_envelope` under `SWARM_ALLOW_INSECURE_DEV_KEY=1` alone — the Python dev-key vector,
/// HMAC over the public dev literal.
const PINNED_DEV_SIG: &str = "hmac:E/KPtDz0h7ZrBfHj72qNk92VbuWt44SDHJjAFGQQc90=";

/// The derived test key for `label`.
fn key(label: &str) -> String {
    hex::encode(Sha256::digest(format!("{KEY_PHRASE}{label}").as_bytes()))
}

type TestResult = Result<(), String>;

/// A [`KeyMaterial`] over a fixed environment table; the conventional key file is absent.
fn keys(vars: &[(&str, &str)]) -> Result<KeyMaterial, String> {
    let map: HashMap<String, OsString> = vars
        .iter()
        .map(|(name, value)| {
            let value = match *value {
                "@hmac" => key("hmac"),
                "@ed" => key("ed"),
                other => other.to_string(),
            };
            ((*name).to_string(), OsString::from(value))
        })
        .collect();
    KeyMaterial::from_lookup(|name| map.get(name).cloned(), |_| KeyFilePresence::Absent)
        .map_err(|e| e.to_string())
}

/// The `sig` member of a parsed envelope, when it is a string.
fn sig_of(env: &gsd_envelope::ParsedEnvelope) -> Option<String> {
    let Json::Obj(fields) = env.as_json() else {
        return None;
    };
    match obj_get(fields, "sig") {
        Some(Json::Str(sig)) => Some(sig.clone()),
        _ => None,
    }
}

/// Signs [`ENVELOPE_TEXT`] under `vars` and returns (outcome, sig).
fn signed(vars: &[(&str, &str)]) -> Result<(SignOutcome, String), String> {
    let mut env = parse_envelope(ENVELOPE_TEXT).map_err(|e| e.to_string())?;
    let material = keys(vars)?;
    let outcome = sign_envelope(&mut env, &material).map_err(|e| e.to_string())?;
    let sig = sig_of(&env).ok_or_else(|| "signing wrote no sig".to_string())?;
    Ok((outcome, sig))
}

/// The pinned bytes must reproduce on the Rust side; a mismatch names both sides.
fn assert_python_parity(actual: &str, pinned: &str, canonical_ok: bool) {
    assert_eq!(
        actual, pinned,
        "SIGNATURE DIVERGENCE: the Python oracle (swarm/envelope.py) pins {pinned:?}, the Rust side produced {actual:?}. {}",
        if canonical_ok {
            "The canonical bytes match, so the divergence is on the Rust signing side (key choice, MAC or signature computation)."
        } else {
            "Run the canonical-form test first: if it fails too, the divergence is in the canonical bytes both sides sign."
        }
    );
}

/// The canonical bytes the Rust side signs must equal the Python `_canonical` bytes byte for byte.
#[test]
fn the_canonical_form_matches_the_python_oracle_bytes() -> TestResult {
    let env = parse_envelope(ENVELOPE_TEXT).map_err(|e| e.to_string())?;
    let canonical = canonical_bytes(&env).map_err(|e| e.to_string())?;
    assert_eq!(
        canonical, PINNED_CANONICAL,
        "CANONICAL DIVERGENCE: the Python oracle (swarm/envelope.py _canonical) pins {:?}, the Rust side produced {:?} — divergence on the Rust canonical side (member order, separators, number or string encoding)",
        String::from_utf8_lossy(PINNED_CANONICAL),
        String::from_utf8_lossy(&canonical)
    );
    Ok(())
}

/// The Rust HMAC signature over the fixed payload and fixed test key is exactly the signature
/// the Python oracle produced, verifies under the same material, and a flipped byte refuses.
#[test]
fn the_hmac_signature_matches_the_python_oracle_bytes() -> TestResult {
    let material = keys(&[("SWARM_SIGNING_KEY", "@hmac")])?;
    let mut env = parse_envelope(ENVELOPE_TEXT).map_err(|e| e.to_string())?;
    let outcome = sign_envelope(&mut env, &material).map_err(|e| e.to_string())?;
    assert!(
        !outcome.dev_key_audit,
        "a real HMAC secret asks for no dev-key audit"
    );
    let sig = sig_of(&env).ok_or_else(|| "signing wrote no sig".to_string())?;
    assert_python_parity(&sig, PINNED_HMAC_SIG, true);
    assert!(
        verify_envelope(&env, &material),
        "VERIFY DIVERGENCE: the signature the Python oracle pinned must verify on the Rust side"
    );
    let flipped = flip_last_char(PINNED_HMAC_SIG);
    assert!(
        !verify_envelope(&env_with_sig(&flipped)?, &material),
        "VERIFY DIVERGENCE: a flipped byte of the pinned signature must not verify on the Rust side"
    );
    Ok(())
}

/// The Rust Ed25519 signature (deterministic) is exactly the Python oracle's bytes for the same
/// seed and payload.
#[test]
fn the_ed25519_signature_matches_the_python_oracle_bytes() -> TestResult {
    let (outcome, sig) = signed(&[("SWARM_ED25519_KEY", "@ed")])?;
    assert!(
        !outcome.dev_key_audit,
        "an Ed25519 signer asks for no dev-key audit"
    );
    assert_python_parity(&sig, PINNED_ED25519_SIG, true);
    Ok(())
}

/// The Python key order, pinned byte for byte: with BOTH a loadable Ed25519 seed and an HMAC
/// secret configured, both sides sign Ed25519 — the Rust signature equals the Python vector
/// produced with the same two keys, not the HMAC vector.
#[test]
fn key_order_follows_the_python_oracle_ed25519_wins_over_hmac() -> TestResult {
    let (_, sig) = signed(&[("SWARM_ED25519_KEY", "@ed"), ("SWARM_SIGNING_KEY", "@hmac")])?;
    assert!(
        sig.starts_with("ed25519:"),
        "KEY ORDER DIVERGENCE: with both keys configured the Python oracle signs Ed25519, the Rust side produced {sig:?}"
    );
    assert_python_parity(&sig, PINNED_ED25519_SIG, true);
    Ok(())
}

/// The dev-key opt-in signs exactly what Python signs (HMAC over the public dev literal) and
/// keeps the dev-key audit flag parity.
#[test]
fn the_dev_key_opt_in_signs_exactly_what_python_signs() -> TestResult {
    let (outcome, sig) = signed(&[("SWARM_ALLOW_INSECURE_DEV_KEY", "1")])?;
    assert!(
        outcome.dev_key_audit,
        "the implicit dev key is the case Python records as security.dev_key"
    );
    assert_python_parity(&sig, PINNED_DEV_SIG, true);
    Ok(())
}

/// A fresh envelope with `sig` set to `sig`, for the verify-side checks.
fn env_with_sig(sig: &str) -> Result<gsd_envelope::ParsedEnvelope, String> {
    let text = sig_json(sig);
    parse_envelope(&text).map_err(|e| e.to_string())
}

/// The envelope text with `sig` appended as the last member (Python's `env["sig"] = ...`).
fn sig_json(sig: &str) -> String {
    let mut body = ENVELOPE_TEXT
        .strip_suffix('}')
        .expect("the envelope ends with }")
        .to_string();
    body.push_str(",\"sig\":\"");
    for ch in sig.chars() {
        match ch {
            '"' => body.push_str("\\\""),
            '\\' => body.push_str("\\\\"),
            other => body.push(other),
        }
    }
    body.push_str("\"}");
    body
}

/// The pinned signature with its final base64 char replaced by a different one.
fn flip_last_char(sig: &str) -> String {
    let mut bytes = sig.as_bytes().to_vec();
    let last = bytes.len() - 1;
    bytes[last] = if bytes[last] == b'A' { b'B' } else { b'A' };
    String::from_utf8(bytes).expect("the signature stays ASCII")
}

#[test]
fn the_verify_side_of_the_python_hmac_vector_is_exclusive() -> TestResult {
    // The Python-pinned HMAC bytes verify only under the same secret: a different secret refuses
    // (the verify side names its refusal rather than accepting a forged vector).
    let env = parse_envelope(&sig_json(PINNED_HMAC_SIG)).map_err(|e| e.to_string())?;
    let other = keys(&[("SWARM_SIGNING_KEY", "another-test-secret")])?;
    assert!(
        !verify_envelope(&env, &other),
        "VERIFY DIVERGENCE: the pinned Python HMAC bytes must not verify under another secret"
    );
    let none = keys(&[])?;
    assert!(
        !verify_envelope(&env, &none),
        "VERIFY DIVERGENCE: the pinned Python HMAC bytes must not verify without a key"
    );
    Ok(())
}
