//! Pure NIF leaf primitives for the Swarm control plane.
//!
//! This crate sits behind the `gsd-nif` Rustler edge. It must stay free of PyO3, Python and
//! tokio net/io dependencies (`cargo tree -e features -p gsd-nif-core` proves the separation):
//! it holds only pure, bounded, lock-free helpers:
//!
//! - input size and depth caps ([`check_id`], [`check_payload_len`], [`parse_bounded_json`]),
//! - tagged `catch_unwind` wrapping returning `Result<T, String>` ([`tagged`]),
//! - the NIF wire contract version payload ([`version_payload`]),
//! - project-name validation ([`validate_project_name`]).
//!
//! There is no global mutable state; every function is deterministic except for panic payloads
//! observed by [`tagged`].

use std::any::Any;
use std::panic::{catch_unwind, AssertUnwindSafe};

use serde_json::{json, Value};

/// Wire contract version reported by the NIF `version/0` and checked at Elixir boot.
pub const NIF_API_VERSION: &str = "swarm.nif.v1";
/// Largest accepted project name in bytes (matches the server's project-name rule).
pub const MAX_PROJECT_NAME_BYTES: usize = 64;
/// Largest accepted id (`thread_id`, `msg_id`, `session_id`, `subagent_type`) in bytes.
pub const MAX_ID_BYTES: usize = 256;
/// Largest accepted message payload in bytes (matches `gsd-pool::MAX_PAYLOAD_BYTES`).
pub const MAX_PAYLOAD_BYTES: usize = 1024 * 1024;
/// Largest accepted JSON nesting depth for bounded inputs.
pub const MAX_INPUT_DEPTH: usize = 8;

/// Runs a NIF body under `catch_unwind`, mapping a panic to a tagged `E-INTERNAL` error string.
///
/// `Ok` and `Err` results pass through unchanged. A panic payload that is a `&str` or `String`
/// is included in the error; any other payload is reported as a non-string panic payload.
pub fn tagged<F, T>(f: F) -> Result<T, String>
where
    F: FnOnce() -> Result<T, String>,
{
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(payload) => Err(format!(
            "E-INTERNAL: panic in native call: {}",
            panic_text(payload.as_ref())
        )),
    }
}

fn panic_text(payload: &(dyn Any + Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        (*text).to_string()
    } else if let Some(text) = payload.downcast_ref::<String>() {
        text.clone()
    } else {
        "non-string panic payload".to_string()
    }
}

/// JSON wire-contract payload: `{"api":"swarm.nif.v1","crate":"<version>"}`.
pub fn version_payload() -> Result<String, String> {
    let body = json!({
        "api": NIF_API_VERSION,
        "crate": env!("CARGO_PKG_VERSION"),
    });
    serde_json::to_string(&body).map_err(|e| format!("E-INTERNAL: {e}"))
}

/// Returns `true` when `name` is a safe project name: 1..=64 ASCII bytes from
/// `[A-Za-z0-9._-]`, and neither `.` nor `..`.
pub fn valid_project_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= MAX_PROJECT_NAME_BYTES
        && name != "."
        && name != ".."
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// Validates and returns a project name, or a tagged `E-INPUT` error.
pub fn validate_project_name(name: &str) -> Result<String, String> {
    if valid_project_name(name) {
        Ok(name.to_string())
    } else {
        Err("E-INPUT: invalid project name".to_string())
    }
}

/// Checks an id field is non-empty and within [`MAX_ID_BYTES`].
pub fn check_id(kind: &str, value: &str) -> Result<(), String> {
    if value.is_empty() {
        return Err(format!("E-INPUT: {kind} must not be empty"));
    }
    if value.len() > MAX_ID_BYTES {
        return Err(format!("E-INPUT: {kind} exceeds {MAX_ID_BYTES} bytes"));
    }
    Ok(())
}

/// Checks a message payload is within [`MAX_PAYLOAD_BYTES`].
pub fn check_payload_len(payload: &str) -> Result<(), String> {
    if payload.len() > MAX_PAYLOAD_BYTES {
        return Err(format!(
            "E-INPUT: input too large: payload exceeds {MAX_PAYLOAD_BYTES} bytes"
        ));
    }
    Ok(())
}

/// Returns the nesting depth of `value` (scalars are depth 0, one array/object is depth 1).
pub fn json_depth(value: &Value) -> usize {
    match value {
        Value::Array(items) => 1 + items.iter().map(json_depth).max().unwrap_or(0),
        Value::Object(map) => 1 + map.values().map(json_depth).max().unwrap_or(0),
        _ => 0,
    }
}

/// Parses a JSON value enforcing the byte cap and [`MAX_INPUT_DEPTH`].
pub fn parse_bounded_json(input: &str) -> Result<Value, String> {
    if input.len() > MAX_PAYLOAD_BYTES {
        return Err(format!(
            "E-INPUT: input too large: {} bytes exceeds {MAX_PAYLOAD_BYTES}",
            input.len()
        ));
    }
    let value: Value =
        serde_json::from_str(input).map_err(|e| format!("E-INPUT: invalid json: {e}"))?;
    let depth = json_depth(&value);
    if depth > MAX_INPUT_DEPTH {
        return Err(format!(
            "E-INPUT: input depth {depth} exceeds {MAX_INPUT_DEPTH}"
        ));
    }
    Ok(value)
}
