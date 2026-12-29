//! Pure NIF leaf primitives for the Swarm control plane.
//!
//! This crate sits behind the `gsd-nif` Rustler edge. It must stay free of PyO3, Python and
//! tokio net/io dependencies (`cargo tree -e features -p gsd-nif-core` proves the separation):
//! it holds only pure, bounded, lock-free helpers:
//!
//! - input size and depth caps ([`check_id`], [`check_payload_len`], [`parse_bounded_json`]),
//! - tagged `catch_unwind` wrapping returning `Result<T, String>` ([`tagged`]),
//! - the NIF wire contract version payload ([`version_payload`]),
//! - project-name validation ([`validate_project_name`]),
//! - typed wire types ([`typed`]: the `version/0` schema and [`NifError`]).
//!
//! There is no global mutable state; every function is deterministic except for panic payloads
//! observed by [`tagged`].

use std::panic::{catch_unwind, AssertUnwindSafe};

use serde_json::{json, Value};

pub mod typed;

pub use typed::{NifError, VersionPayload};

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

/// Returns the true nesting depth of `value` (scalars are depth 0, one array/object is depth 1).
/// No truncation: a value nested 20 deep reports 20 even though [`MAX_INPUT_DEPTH`] is 8.
pub fn json_depth(value: &Value) -> usize {
    // Iterative: avoids recursion so deep structures cannot overflow the stack.
    let mut stack: Vec<(&Value, usize)> = vec![(value, 0)];
    std::iter::from_fn(|| {
        let (current, parent) = stack.pop()?;
        Some(match current {
            Value::Array(items) => {
                let depth = parent + 1;
                stack.extend(items.iter().map(|v| (v, depth)));
                depth
            }
            Value::Object(map) => {
                let depth = parent + 1;
                stack.extend(map.values().map(|v| (v, depth)));
                depth
            }
            _ => parent,
        })
    })
    .max()
    .unwrap_or(0)
}

/// Scans raw JSON bytes tracking bracket depth outside strings (iterative, no allocation).
/// Returns the true maximum nesting depth; string contents/escapes are skipped so markers
/// inside string literals do not count. No truncation at [`MAX_INPUT_DEPTH`].
pub fn json_depth_bytes(input: &str) -> usize {
    let mut depth = 0usize;
    let mut max = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    input.bytes().for_each(|b| match b {
        _ if escaped => escaped = false,
        b'\\' if in_string => escaped = true,
        b'"' => in_string = !in_string,
        _ if in_string => {}
        b'{' | b'[' => {
            depth += 1;
            max = max.max(depth);
        }
        b'}' | b']' => depth = depth.saturating_sub(1),
        _ => {}
    });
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

/// Decoded key of the duplicate JSON object key in `input`, if any. Tolerant scanner:
/// malformed input yields `None` and is left for `serde_json` to reject as `invalid json`.
/// String escapes (including `\uXXXX` surrogate pairs) are decoded, so `"api"` and
/// `"\\u0061pi"` collide as they do after parsing. Runs after the depth cap, so its
/// recursion is bounded by [`MAX_INPUT_DEPTH`].
fn duplicate_json_key(input: &str) -> Option<String> {
    use std::ops::ControlFlow;

    enum ScanError {
        Malformed,
    }
    struct Scan<'a> {
        b: &'a [u8],
        i: usize,
        duplicate: Option<String>,
    }
    impl Scan<'_> {
        fn ws(&mut self) {
            self.i += self
                .b
                .iter()
                .skip(self.i)
                .take_while(|b| matches!(b, b' ' | b'\t' | b'\n' | b'\r'))
                .count();
        }
        fn peek(&mut self) -> Option<u8> {
            self.ws();
            self.b.get(self.i).copied()
        }
        fn hex4(&mut self) -> Option<u32> {
            // Validate hex digits first: from_str_radix accepts a leading '+', which JSON forbids.
            let digits = self.b.get(self.i..self.i + 4)?;
            if !digits.iter().all(|b| b.is_ascii_hexdigit()) {
                return None;
            }
            let s = std::str::from_utf8(digits).ok()?;
            let v = u32::from_str_radix(s, 16).ok()?;
            self.i += 4;
            Some(v)
        }
        fn string(&mut self) -> Option<String> {
            if self.peek()? != b'"' {
                return None;
            }
            self.i += 1;
            let mut out = String::new();
            gsd_continuum::try_unfold(|| -> Option<ControlFlow<String>> {
                let c = *self.b.get(self.i)?;
                self.i += 1;
                match c {
                    b'"' => return Some(ControlFlow::Break(std::mem::take(&mut out))),
                    b'\\' => {
                        let e = *self.b.get(self.i)?;
                        self.i += 1;
                        match e {
                            b'"' => out.push('"'),
                            b'\\' => out.push('\\'),
                            b'/' => out.push('/'),
                            b'b' => out.push('\u{8}'),
                            b'f' => out.push('\u{c}'),
                            b'n' => out.push('\n'),
                            b'r' => out.push('\r'),
                            b't' => out.push('\t'),
                            b'u' => {
                                let mut cp = self.hex4()?;
                                if (0xD800..0xDC00).contains(&cp) {
                                    if self.b.get(self.i..self.i + 2)? == b"\\u" {
                                        self.i += 2;
                                        let lo = self.hex4()?;
                                        if !(0xDC00..0xE000).contains(&lo) {
                                            return None;
                                        }
                                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                                    } else {
                                        return None;
                                    }
                                }
                                out.push(char::from_u32(cp)?);
                            }
                            _ => return None,
                        }
                    }
                    _ => {
                        // Raw control characters are invalid in JSON strings.
                        if c < 0x20 {
                            return None;
                        }
                        // Copy one UTF-8 char verbatim.
                        let start = self.i - 1;
                        let len = if c < 0x80 {
                            1
                        } else if c >= 0xF0 {
                            4
                        } else if c >= 0xE0 {
                            3
                        } else {
                            2
                        };
                        out.push_str(std::str::from_utf8(self.b.get(start..start + len)?).ok()?);
                        self.i = start + len;
                    }
                }
                Some(ControlFlow::Continue(()))
            })
        }
        fn primitive(&mut self) -> bool {
            let start = self.i;
            // Length of the digit run starting at `j`.
            let digits = |s: &Scan<'_>, j: usize| {
                s.b.iter()
                    .skip(j)
                    .take_while(|c| c.is_ascii_digit())
                    .count()
            };
            // A number/literal token is only valid when followed by a delimiter
            // (whitespace, ',', ']', '}' or end of input): reject `01`, `1x`,
            // `truex` here instead of relying on each caller to notice the
            // trailing junk (F-14).
            let at_delim = |s: &Scan<'_>, j: usize| {
                matches!(
                    s.b.get(j),
                    None | Some(b' ' | b'\t' | b'\n' | b'\r' | b',' | b']' | b'}')
                )
            };
            match self.b.get(start) {
                Some(b't') => {
                    if self.b.get(start..start + 4) == Some(b"true".as_slice())
                        && at_delim(self, start + 4)
                    {
                        self.i = start + 4;
                        true
                    } else {
                        false
                    }
                }
                Some(b'f') => {
                    if self.b.get(start..start + 5) == Some(b"false".as_slice())
                        && at_delim(self, start + 5)
                    {
                        self.i = start + 5;
                        true
                    } else {
                        false
                    }
                }
                Some(b'n') => {
                    if self.b.get(start..start + 4) == Some(b"null".as_slice())
                        && at_delim(self, start + 4)
                    {
                        self.i = start + 4;
                        true
                    } else {
                        false
                    }
                }
                Some(b'-' | b'0'..=b'9') => {
                    let mut j = start;
                    if self.b.get(j) == Some(&b'-') {
                        j += 1;
                    }
                    match self.b.get(j) {
                        Some(b'0') => j += 1,
                        Some(b'1'..=b'9') => j += digits(self, j),
                        _ => return false,
                    }
                    if self.b.get(j) == Some(&b'.') {
                        j += 1;
                        let run = digits(self, j);
                        if run == 0 {
                            return false;
                        }
                        j += run;
                    }
                    if matches!(self.b.get(j), Some(b'e' | b'E')) {
                        j += 1;
                        if matches!(self.b.get(j), Some(b'+' | b'-')) {
                            j += 1;
                        }
                        let run = digits(self, j);
                        if run == 0 {
                            return false;
                        }
                        j += run;
                    }
                    if !at_delim(self, j) {
                        return false;
                    }
                    self.i = j;
                    true
                }
                _ => false,
            }
        }
        fn value(&mut self) -> Result<(), ScanError> {
            match self.peek() {
                Some(b'{') => {
                    self.i += 1;
                    let mut seen = std::collections::HashSet::new();
                    if self.peek() == Some(b'}') {
                        self.i += 1;
                        return Ok(());
                    }
                    gsd_continuum::try_unfold(|| -> Result<ControlFlow<()>, ScanError> {
                        let key = self.string().ok_or(ScanError::Malformed)?;
                        if !seen.insert(key.clone()) && self.duplicate.is_none() {
                            self.duplicate = Some(key);
                        }
                        if self.peek() != Some(b':') {
                            return Err(ScanError::Malformed);
                        }
                        self.i += 1;
                        self.value()?;
                        match self.peek() {
                            // A comma must be followed by another member: looping
                            // back to parse a key (a '"' string) is what rejects a
                            // trailing comma as malformed instead of treating the
                            // '}' as the initial empty-object end above.
                            Some(b',') => {
                                self.i += 1;
                                if self.peek() != Some(b'"') {
                                    return Err(ScanError::Malformed);
                                }
                            }
                            Some(b'}') => {
                                self.i += 1;
                                return Ok(ControlFlow::Break(()));
                            }
                            _ => return Err(ScanError::Malformed),
                        }
                        Ok(ControlFlow::Continue(()))
                    })
                }
                Some(b'[') => {
                    self.i += 1;
                    if self.peek() == Some(b']') {
                        self.i += 1;
                        return Ok(());
                    }
                    gsd_continuum::try_unfold(|| -> Result<ControlFlow<()>, ScanError> {
                        self.value()?;
                        match self.peek() {
                            Some(b',') => {
                                self.i += 1;
                            }
                            Some(b']') => {
                                self.i += 1;
                                return Ok(ControlFlow::Break(()));
                            }
                            _ => return Err(ScanError::Malformed),
                        }
                        Ok(ControlFlow::Continue(()))
                    })
                }
                Some(b'"') => {
                    self.string().ok_or(ScanError::Malformed)?;
                    Ok(())
                }
                Some(_) => {
                    if self.primitive() {
                        Ok(())
                    } else {
                        Err(ScanError::Malformed)
                    }
                }
                None => Err(ScanError::Malformed),
            }
        }
    }
    let mut scan = Scan {
        b: input.as_bytes(),
        i: 0,
        duplicate: None,
    };
    // Report a duplicate only once the whole input scanned as valid JSON
    // (recorded during the scan, so malformed input after a repeated key
    // still yields None and is left for serde_json to reject).
    match scan.value() {
        Ok(()) => {
            scan.ws();
            if scan.i == scan.b.len() {
                scan.duplicate
            } else {
                None
            }
        }
        Err(_) => None,
    }
}

/// Parses a JSON value enforcing the byte cap and [`MAX_INPUT_DEPTH`].
///
/// The depth check runs on raw bytes before `serde_json` parses, so an over-deep
/// payload is rejected without a full recursive parse. Duplicate object keys are
/// also rejected on the raw bytes: `serde_json::Map` would otherwise collapse
/// them last-wins and lose the ambiguity.
pub fn parse_bounded_json(input: &str) -> Result<Value, String> {
    if input.len() > MAX_PAYLOAD_BYTES {
        return Err(format!(
            "E-INPUT: input too large: {} bytes exceeds {MAX_PAYLOAD_BYTES}",
            input.len()
        ));
    }
    check_json_depth(input)?;
    if let Some(key) = duplicate_json_key(input) {
        return Err(format!(
            "E-INPUT: duplicate key in JSON object: {}",
            typed::echo_for_error(&key)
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
