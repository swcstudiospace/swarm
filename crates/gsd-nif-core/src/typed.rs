//! Typed NIF wire types: the `version/0` payload schema and the wire error terms.
//!
//! # Schema `swarm.nif.v1` (version payload)
//!
//! `version/0` takes no request arguments. Its response is exactly one JSON object with two
//! string keys, in this shape (key order on encode is alphabetical, as emitted by
//! `serde_json` maps, matching the historical [`crate::version_payload`] bytes):
//!
//! ```json
//! {"api":"swarm.nif.v1","crate":"<gsd-nif-core version>"}
//! ```
//!
//! - `api` must equal [`crate::NIF_API_VERSION`] (`"swarm.nif.v1"`);
//! - `crate` must be a non-empty (after trimming) string;
//! - no other keys are accepted by [`VersionPayload::decode`]: `v1` has exactly these two keys;
//! - duplicate keys in the wire bytes are rejected by [`VersionPayload::decode`] (via
//!   [`crate::parse_bounded_json`]'s raw-bytes duplicate scan, before `serde_json::Map`
//!   would collapse them last-wins); [`VersionPayload::from_value`] cannot see duplicates
//!   because a `Value` object has already collapsed them.
//!
//! [`VersionPayload::encode`] reproduces [`crate::version_payload`]'s bytes exactly;
//! `version_payload()` itself is unchanged and remains the negative control.
//!
//! # Wire errors
//!
//! Every failure crossing the NIF boundary is the string `<CODE>: <message>`. [`NifError`] is
//! the typed form of those strings: [`NifError::Internal`] (`E-INTERNAL`, panics/encode
//! failures in the pure leaf), [`NifError::Input`] (`E-INPUT`, caller/input validation),
//! [`NifError::Policy`] (`E-POLICY`, caller-identity denial at the Rustler edge) and
//! [`NifError::NotFound`] (`E-NOTFOUND`, unknown project at the Rustler edge). `Display`
//! reproduces the wire string byte-for-byte, and [`NifError::from_wire`] parses it back;
//! unrecognized strings are preserved verbatim as [`NifError::Other`].

use std::fmt;

use serde_json::{json, Map, Value};

use crate::NIF_API_VERSION;

/// Typed form of a NIF wire error string (`<CODE>: <message>`; see module docs).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NifError {
    /// `E-INTERNAL: …` — panic in a native call, or a leaf/encode failure.
    Internal(String),
    /// `E-INPUT: …` — invalid caller input (names, ids, sizes, depth, schema).
    Input(String),
    /// `E-POLICY: …` — caller identity is not authorized for the requested project.
    Policy(String),
    /// `E-NOTFOUND: …` — the named project does not exist.
    NotFound(String),
    /// Any other wire string, preserved verbatim (including strings without a `CODE: ` prefix).
    Other(String),
}

impl NifError {
    /// The wire code (`"E-INTERNAL"`, …), or `None` for [`NifError::Other`].
    pub fn code(&self) -> Option<&'static str> {
        match self {
            Self::Internal(_) => Some("E-INTERNAL"),
            Self::Input(_) => Some("E-INPUT"),
            Self::Policy(_) => Some("E-POLICY"),
            Self::NotFound(_) => Some("E-NOTFOUND"),
            Self::Other(_) => None,
        }
    }

    /// The message after the `<CODE>: ` prefix; for [`NifError::Other`], the whole raw string.
    pub fn message(&self) -> &str {
        match self {
            Self::Internal(m)
            | Self::Input(m)
            | Self::Policy(m)
            | Self::NotFound(m)
            | Self::Other(m) => m,
        }
    }

    /// Parses a wire string back into its typed form. Recognized `<CODE>: ` prefixes map to
    /// their variants (message = the remainder); anything else is preserved as
    /// [`NifError::Other`], so `from_wire(w).to_string() == w` for every `w`.
    pub fn from_wire(wire: &str) -> Self {
        if let Some(m) = wire.strip_prefix("E-INTERNAL: ") {
            Self::Internal(m.to_string())
        } else if let Some(m) = wire.strip_prefix("E-INPUT: ") {
            Self::Input(m.to_string())
        } else if let Some(m) = wire.strip_prefix("E-POLICY: ") {
            Self::Policy(m.to_string())
        } else if let Some(m) = wire.strip_prefix("E-NOTFOUND: ") {
            Self::NotFound(m.to_string())
        } else {
            Self::Other(wire.to_string())
        }
    }

    /// The exact wire string (`<CODE>: <message>`, or the raw string for [`NifError::Other`]).
    pub fn to_wire_string(&self) -> String {
        self.to_string()
    }
}

impl fmt::Display for NifError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Other(m) => f.write_str(m),
            Self::Internal(m) => write!(f, "E-INTERNAL: {m}"),
            Self::Input(m) => write!(f, "E-INPUT: {m}"),
            Self::Policy(m) => write!(f, "E-POLICY: {m}"),
            Self::NotFound(m) => write!(f, "E-NOTFOUND: {m}"),
        }
    }
}

impl std::error::Error for NifError {}

/// Bounded, escaped echo of an attacker-controlled value for error messages: control
/// characters are escaped and the total output (including the truncation marker) is
/// capped at 64 bytes of the *escaped* form, so escapes such as `\n` or `\u{...}`
/// cannot expand past the cap. Line/paragraph separators (U+2028/U+2029, U+0085),
/// which `escape_debug` leaves raw but line-based log parsers split on, are escaped
/// explicitly so the echoed value cannot inject a forged log line.
pub(crate) fn echo_for_error(value: &str) -> String {
    const MAX_ECHO_BYTES: usize = 64;
    const MARKER: &str = "...(truncated)";
    // Collect escaped units only until the cap is exceeded (bounded work/memory):
    // each unit is at least 1 byte, so at most MAX_ECHO_BYTES + 1 units are kept.
    let mut units: Vec<String> = Vec::new();
    let mut total = 0usize;
    let mut truncated = false;
    for c in value.chars() {
        let escaped: String = match c {
            '\u{2028}' => "\\u{2028}".to_string(),
            '\u{2029}' => "\\u{2029}".to_string(),
            '\u{85}' => "\\u{85}".to_string(),
            _ => c.escape_debug().collect(),
        };
        total += escaped.len();
        if total > MAX_ECHO_BYTES {
            truncated = true;
            break;
        }
        units.push(escaped);
    }
    if !truncated {
        return units.concat();
    }
    let mut out = String::with_capacity(MAX_ECHO_BYTES);
    for unit in &units {
        if out.len() + unit.len() > MAX_ECHO_BYTES - MARKER.len() {
            break;
        }
        out.push_str(unit);
    }
    out.push_str(MARKER);
    out
}

/// Required string field of a decoded payload object, or a typed `E-INPUT` schema error.
fn required_string(obj: &Map<String, Value>, key: &str) -> Result<String, NifError> {
    match obj.get(key) {
        Some(Value::String(s)) => Ok(s.clone()),
        Some(_) => Err(NifError::Input(format!("{key} must be a string"))),
        None => Err(NifError::Input(format!("missing {key} in version payload"))),
    }
}

/// The `version/0` response payload (wire schema `swarm.nif.v1`; see module docs).
///
/// `crate_version` is the wire key `"crate"` (a Rust keyword, hence the field name).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VersionPayload {
    /// Wire contract version; must equal [`crate::NIF_API_VERSION`] to decode.
    pub api: String,
    /// Version of the `gsd-nif-core` crate reporting the payload; must be non-empty.
    pub crate_version: String,
}

impl VersionPayload {
    /// This crate's payload: [`crate::NIF_API_VERSION`] and the crate version.
    pub fn current() -> Self {
        Self {
            api: NIF_API_VERSION.to_string(),
            crate_version: env!("CARGO_PKG_VERSION").to_string(),
        }
    }

    /// The payload as a JSON value: `{"api": …, "crate": …}` and nothing else.
    pub fn to_value(&self) -> Value {
        json!({
            "api": &self.api,
            "crate": &self.crate_version,
        })
    }

    /// Encodes to the exact wire bytes of [`crate::version_payload`].
    pub fn encode(&self) -> Result<String, NifError> {
        serde_json::to_string(&self.to_value()).map_err(|e| NifError::Internal(e.to_string()))
    }

    /// Decodes wire bytes via the bounded parser ([`crate::parse_bounded_json`]: size and
    /// depth caps enforced before/without unbounded materialization), then enforces the
    /// `v1` schema (exactly `api` + `crate` strings, `api == swarm.nif.v1`, non-empty
    /// `crate`). Malformed JSON is an `E-INPUT` error, matching
    /// [`crate::parse_bounded_json`]'s `invalid json` wording.
    pub fn decode(input: &str) -> Result<Self, NifError> {
        let value =
            crate::parse_bounded_json(input).map_err(|e| match e.strip_prefix("E-INPUT: ") {
                Some(msg) => NifError::Input(msg.to_string()),
                None => NifError::Input(e),
            })?;
        Self::from_value(&value)
    }

    /// Decodes an already-parsed JSON value against the `v1` schema (see [`Self::decode`]).
    pub fn from_value(value: &Value) -> Result<Self, NifError> {
        let obj = value
            .as_object()
            .ok_or_else(|| NifError::Input("version payload must be a JSON object".to_string()))?;
        for key in obj.keys() {
            if key != "api" && key != "crate" {
                return Err(NifError::Input(format!(
                    "unknown key in version payload: {}",
                    echo_for_error(key)
                )));
            }
        }
        let api = required_string(obj, "api")?;
        let crate_version = required_string(obj, "crate")?;
        if api != NIF_API_VERSION {
            return Err(NifError::Input(format!(
                "unexpected api version: {}",
                echo_for_error(&api)
            )));
        }
        if crate_version.trim().is_empty() {
            return Err(NifError::Input(
                "crate version must not be empty".to_string(),
            ));
        }
        Ok(Self { api, crate_version })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::version_payload;

    #[test]
    fn api_version_constant_is_the_v1_contract() {
        assert_eq!(NIF_API_VERSION, "swarm.nif.v1");
    }

    #[test]
    fn encode_matches_version_payload_bytes_exactly() {
        let typed = VersionPayload::current().encode().expect("encode current");
        let legacy = version_payload().expect("legacy version_payload");
        assert_eq!(typed, legacy);
        // Both are the documented v1 wire shape, byte for byte.
        assert_eq!(
            typed,
            format!(
                "{{\"api\":\"swarm.nif.v1\",\"crate\":\"{}\"}}",
                env!("CARGO_PKG_VERSION")
            )
        );
    }

    #[test]
    fn decode_round_trips_encode() {
        let payload = VersionPayload::current();
        let decoded =
            VersionPayload::decode(&payload.encode().expect("encode")).expect("decode round-trip");
        assert_eq!(decoded, payload);
    }

    #[test]
    fn decode_accepts_a_peer_payload_and_value_form() {
        let wire = r#"{"api":"swarm.nif.v1","crate":"9.9.9"}"#;
        let expected = VersionPayload {
            api: "swarm.nif.v1".to_string(),
            crate_version: "9.9.9".to_string(),
        };
        assert_eq!(VersionPayload::decode(wire).expect("decode wire"), expected);
        let value: Value = serde_json::from_str(wire).expect("parse wire");
        assert_eq!(
            VersionPayload::from_value(&value).expect("decode value"),
            expected
        );
        // Key order in the input does not matter; encode normalizes it.
        let swapped = VersionPayload::decode(r#"{"crate":"9.9.9","api":"swarm.nif.v1"}"#)
            .expect("decode swapped keys");
        assert_eq!(swapped.encode().expect("re-encode"), wire);
    }

    #[test]
    fn decode_rejects_every_schema_violation_as_e_input() {
        let cases: &[(&str, &str)] = &[
            ("", "invalid json"),
            ("not json", "invalid json"),
            ("[]", "must be a JSON object"),
            ("null", "must be a JSON object"),
            (r#"{"crate":"1.0.0"}"#, "missing api"),
            (r#"{"api":"swarm.nif.v1"}"#, "missing crate"),
            (
                r#"{"api":"swarm.nif.v2","crate":"1.0.0"}"#,
                "unexpected api version",
            ),
            (
                r#"{"api":"swarm.nif.v1","crate":""}"#,
                "crate version must not be empty",
            ),
            (
                r#"{"api":"swarm.nif.v1","crate":"   "}"#,
                "crate version must not be empty",
            ),
            (r#"{"api":1,"crate":"1.0.0"}"#, "api must be a string"),
            (
                r#"{"api":"swarm.nif.v1","crate":2}"#,
                "crate must be a string",
            ),
            (
                r#"{"api":"swarm.nif.v1","crate":"1.0.0","extra":true}"#,
                "unknown key in version payload: extra",
            ),
            // Duplicate keys (incl. the evil-first/well-formed-second smuggle) are
            // rejected on the raw bytes before serde_json::Map collapses last-wins.
            (
                r#"{"api":"evil","api":"swarm.nif.v1","crate":"1"}"#,
                "duplicate key in JSON object: api",
            ),
            (
                r#"{"api":"swarm.nif.v1","crate":"1","crate":"2"}"#,
                "duplicate key in JSON object: crate",
            ),
            (
                r#"{"api":"swarm.nif.v1","api":"swarm.nif.v1","crate":"1"}"#,
                "duplicate key in JSON object: api",
            ),
            // Duplicate empty-string key must not collapse last-wins (F-1).
            (r#"{"":1,"":2}"#, "duplicate key in JSON object"),
            // "\u+061pi" is invalid JSON (F-2): scanner must not decode '+' as hex, so serde rejects it.
            (
                "{\"\\u+061pi\":\"evil\",\"api\":\"swarm.nif.v1\",\"crate\":\"1\"}",
                "invalid json",
            ),
            // Escaped spelling of the same key still collides after decoding.
            (
                "{\"\\u0061pi\":\"evil\",\"api\":\"swarm.nif.v1\",\"crate\":\"1\"}",
                "duplicate key in JSON object: api",
            ),
            // Malformed JSON containing a repeated key is invalid-json, not
            // duplicate-key: invalid literals/numbers and raw string controls
            // must yield None from the duplicate scan (F-6).
            (r#"{"api":truX,"api":"x","crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":truX,"crate":"1"}"#, "invalid json"),
            (r#"{"api":01,"api":"x","crate":"1"}"#, "invalid json"),
            // Invalid numbers/literals (F-14): a token not followed by a
            // delimiter (`01`, `1x`, `truex`, ...) is malformed even when a
            // repeated key precedes it, in object and array positions alike.
            (r#"{"api":"evil","api":01,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":1x,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":truex,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":falsey,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":nul,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":1.,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":1e,"crate":"1"}"#, "invalid json"),
            (r#"{"api":"evil","api":[01],"crate":"1"}"#, "invalid json"),
            (
                r#"{"api":"evil","api":[truex],"crate":"1"}"#,
                "invalid json",
            ),
            (
                "{\"api\":\"swarm.nif.v1\",\"crate\":\"1\",\"api\":\"a\u{1}b\"}",
                "invalid json",
            ),
            // Trailing comma (F-9): malformed, not duplicate-key, even when the
            // repeated key was already seen before the trailing comma.
            (r#"{"a":1,"a":2,}"#, "invalid json"),
            (r#"{"a":1,}"#, "invalid json"),
            // Nested object / array trailing commas are likewise malformed (F-11).
            (r#"{"a":{"b":1,"b":2,}}"#, "invalid json"),
            (r#"{"a":{"b":1,}}"#, "invalid json"),
            (r#"{"a":[1,]}"#, "invalid json"),
        ];
        for (input, needle) in cases {
            let err = VersionPayload::decode(input).expect_err("decode must reject");
            assert_eq!(err.code(), Some("E-INPUT"), "case {input}");
            assert!(
                err.to_string().starts_with("E-INPUT: "),
                "case {input}: {err}"
            );
            assert!(
                err.to_string().contains(needle),
                "case {input}: {err} must mention {needle}"
            );
        }
    }

    #[test]
    fn decode_rejects_oversize_and_overdeep_inputs_before_schema() {
        let deep = format!("{}1{}", "[".repeat(9), "]".repeat(9));
        let err = VersionPayload::decode(&deep).expect_err("over-deep must reject");
        assert_eq!(err.code(), Some("E-INPUT"));
        assert!(err.to_string().contains("input depth 9 exceeds 8"), "{err}");

        let oversize = format!(
            "{{\"api\":\"swarm.nif.v1\",\"crate\":\"{}\"}}",
            "a".repeat(crate::MAX_PAYLOAD_BYTES)
        );
        let err = VersionPayload::decode(&oversize).expect_err("oversize must reject");
        assert_eq!(err.code(), Some("E-INPUT"));
        assert!(err.to_string().contains("input too large"), "{err}");
    }

    #[test]
    fn decode_truncates_and_escapes_echoed_attacker_values() {
        let long_api = format!("{}\nEVIL", "x".repeat(200));
        let wire = serde_json::json!({"api": long_api, "crate": "1"}).to_string();
        let err = VersionPayload::decode(&wire).expect_err("bad api must reject");
        let msg = err.to_string();
        assert!(
            msg.starts_with("E-INPUT: unexpected api version: "),
            "{msg}"
        );
        assert!(!msg.contains('\n'), "newline must be escaped: {msg:?}");
        assert!(
            !msg.contains(&"x".repeat(65)),
            "echo must be truncated: {msg}"
        );
        assert!(msg.contains("...(truncated)"), "{msg}");

        let long_key = format!("{}\nEVIL", "k".repeat(200));
        let mut obj = serde_json::Map::new();
        obj.insert("api".to_string(), Value::String("swarm.nif.v1".to_string()));
        obj.insert("crate".to_string(), Value::String("1".to_string()));
        obj.insert(long_key, Value::Bool(true));
        let err =
            VersionPayload::from_value(&Value::Object(obj)).expect_err("unknown key must reject");
        let msg = err.to_string();
        assert!(!msg.contains('\n'), "{msg:?}");
        assert!(!msg.contains(&"k".repeat(65)), "{msg}");
        assert!(msg.contains("...(truncated)"), "{msg}");

        // Escaped-length cap: 64 newlines escape to 128 bytes, so the echo
        // (before the marker) must stay within the 64-byte total bound.
        // U+2028/U+2029/U+0085 are line breaks for downstream log parsers but
        // `escape_debug` leaves them raw (log injection, F-16): they must be
        // escaped too, without breaking the byte cap.
        for sep in ["\u{2028}", "\u{2029}", "\u{85}"] {
            let evil = format!("a{sep}EVIL");
            let wire = serde_json::json!({"api": evil, "crate": "1"}).to_string();
            let err = VersionPayload::decode(&wire).expect_err("bad api must reject");
            let msg = err.to_string();
            assert!(
                !msg.contains(sep),
                "line separator must be escaped: {msg:?}"
            );
            assert!(msg.contains("\\u{"), "escaped separator expected: {msg:?}");
            assert!(msg.len() <= 100, "echo must stay bounded: {msg:?}");
        }
        for evil in [
            "\n".repeat(64),
            "\u{1}".repeat(64),
            "\u{2028}".repeat(64),
            "\u{2029}".repeat(64),
        ] {
            let wire = serde_json::json!({"api": evil, "crate": "1"}).to_string();
            let err = VersionPayload::decode(&wire).expect_err("bad api must reject");
            let echo = err
                .to_string()
                .strip_prefix("E-INPUT: unexpected api version: ")
                .expect("message prefix")
                .to_string();
            assert!(echo.len() <= 64, "echo must be byte-capped: {echo:?}");
            assert!(echo.ends_with("...(truncated)"), "{echo:?}");
            assert!(!echo.contains('\n'), "newline must be escaped: {echo:?}");
        }
    }

    #[test]
    fn duplicate_key_echo_is_byte_capped() {
        // F-3: control-char keys escape to multiple bytes; echo must stay <=64 bytes with marker.
        let key_json = serde_json::to_string(&"\u{1}".repeat(64)).expect("key json");
        let wire = format!("{{{key_json}:1,{key_json}:2}}");
        let err = VersionPayload::decode(&wire).expect_err("duplicate must reject");
        let echo = err
            .to_string()
            .strip_prefix("E-INPUT: duplicate key in JSON object: ")
            .expect("prefix")
            .to_string();
        assert!(echo.len() <= 64, "echo must be byte-capped: {echo:?}");
        assert!(echo.ends_with("...(truncated)"), "{echo:?}");
    }

    #[test]
    fn error_display_preserves_exact_wire_strings() {
        let cases = [
            (
                NifError::Internal("panic in native call".to_string()),
                "E-INTERNAL: panic in native call",
                Some("E-INTERNAL"),
                "panic in native call",
            ),
            (
                NifError::Input("invalid project name".to_string()),
                "E-INPUT: invalid project name",
                Some("E-INPUT"),
                "invalid project name",
            ),
            (
                NifError::Policy(
                    "cross-project access denied (caller identity does not include requested project)"
                        .to_string(),
                ),
                "E-POLICY: cross-project access denied (caller identity does not include requested project)",
                Some("E-POLICY"),
                "cross-project access denied (caller identity does not include requested project)",
            ),
            (
                NifError::NotFound("unknown project".to_string()),
                "E-NOTFOUND: unknown project",
                Some("E-NOTFOUND"),
                "unknown project",
            ),
            (
                NifError::Other("E-WOBBLE: unrecognized".to_string()),
                "E-WOBBLE: unrecognized",
                None,
                "E-WOBBLE: unrecognized",
            ),
        ];
        for (err, wire, code, message) in cases {
            assert_eq!(err.to_string(), wire);
            assert_eq!(err.to_wire_string(), wire);
            assert_eq!(err.code(), code);
            assert_eq!(err.message(), message);
        }
    }

    #[test]
    fn error_from_wire_round_trips_every_wire_string() {
        for wire in [
            "E-INTERNAL: panic in native call",
            "E-INTERNAL: swarm control plane not started",
            "E-INPUT: thread_id must not be empty",
            "E-INPUT: input depth 9 exceeds 8",
            "E-POLICY: nif caller identity not configured (GSD_NIF_CALLER_PROJECTS is empty)",
            "E-NOTFOUND: unknown project",
            "E-WOBBLE: unrecognized",
            "bare message without a code",
            "E-INPUT:no space after the colon",
        ] {
            let parsed = NifError::from_wire(wire);
            assert_eq!(parsed.to_string(), wire, "round-trip {wire}");
            assert_eq!(NifError::from_wire(&parsed.to_string()), parsed);
        }
        assert_eq!(
            NifError::from_wire("E-INPUT: invalid project name"),
            NifError::Input("invalid project name".to_string())
        );
        assert_eq!(
            NifError::from_wire("E-WOBBLE: x"),
            NifError::Other("E-WOBBLE: x".to_string())
        );
        // A known code without the ": " separator is not a typed wire error.
        assert_eq!(
            NifError::from_wire("E-INPUT:no space"),
            NifError::Other("E-INPUT:no space".to_string())
        );
    }
}
