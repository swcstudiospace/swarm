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
/// `Ok` and `Err` results pass through unchanged. A panic is reported as a generic redacted
/// message without the raw payload, so internal paths or secret-adjacent values from
/// attacker-triggered panics cannot cross the FFI boundary into the audit store.
pub fn tagged<F, T>(f: F) -> Result<T, String>
where
    F: FnOnce() -> Result<T, String>,
{
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(_) => Err("E-INTERNAL: panic in native call".to_string()),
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
    // Iterative: avoids recursion so deep structures cannot overflow the stack.
    // Early exit only past the cap so over-deep values still report above
    // `MAX_INPUT_DEPTH`, keeping the caller's post-parse check reachable.
    let mut max = 0usize;
    let mut stack: Vec<(&Value, usize)> = vec![(value, 0)];
    while let Some((current, parent)) = stack.pop() {
        match current {
            Value::Array(items) => {
                let depth = parent + 1;
                max = max.max(depth);
                if depth > MAX_INPUT_DEPTH {
                    return depth;
                }
                stack.extend(items.iter().map(|v| (v, depth)));
            }
            Value::Object(map) => {
                let depth = parent + 1;
                max = max.max(depth);
                if depth > MAX_INPUT_DEPTH {
                    return depth;
                }
                stack.extend(map.values().map(|v| (v, depth)));
            }
            _ => {}
        }
    }
    max
}

/// Scans raw JSON bytes tracking bracket depth outside strings (iterative, no allocation).
/// Returns the maximum nesting depth; string contents/escapes are skipped so markers
/// inside string literals do not count.
pub fn json_depth_bytes(input: &str) -> usize {
    let bytes = input.as_bytes();
    let mut depth = 0usize;
    let mut max = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for &b in bytes {
        if in_string {
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_string = false;
            }
            continue;
        }
        match b {
            b'"' => in_string = true,
            b'{' | b'[' => {
                depth += 1;
                max = max.max(depth);
                if max > MAX_INPUT_DEPTH {
                    return max;
                }
            }
            b'}' | b']' => {
                depth = depth.saturating_sub(1);
            }
            _ => {}
        }
    }
    max
}

/// Pre-parse depth gate: rejects inputs deeper than [`MAX_INPUT_DEPTH`] before serde runs,
/// so deep nesting never reaches a recursive parser regardless of the lead byte.
pub fn check_json_depth(input: &str) -> Result<(), String> {
    let depth = json_depth_bytes(input);
    if depth > MAX_INPUT_DEPTH {
        return Err(format!(
            "E-INPUT: input depth {depth} exceeds {MAX_INPUT_DEPTH}"
        ));
    }
    Ok(())
}

/// Parses a JSON value enforcing the byte cap and [`MAX_INPUT_DEPTH`].
///
/// The depth check runs on raw bytes before `serde_json` parses, so an over-deep
/// payload is rejected without a full recursive parse.
pub fn parse_bounded_json(input: &str) -> Result<Value, String> {
    if input.len() > MAX_PAYLOAD_BYTES {
        return Err(format!(
            "E-INPUT: input too large: {} bytes exceeds {MAX_PAYLOAD_BYTES}",
            input.len()
        ));
    }
    check_json_depth(input)?;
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
