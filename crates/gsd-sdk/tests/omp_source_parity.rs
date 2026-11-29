//! Pin parity (R19): the pinned constants of `omp_constants_mirror` compared byte-exactly
//! against the omp source they mirror — `omp/src/tools.ts` and `omp/src/bridge.ts`, parsed
//! here as plain text (no regex crate, no new dependency).
//!
//! The frozen vectors (`tests/omp_contract/vectors.json`) are records frozen at a point in
//! time; this test goes one step further and reads the authority itself, which this crate
//! never edits (`lib.rs`: `omp/src` stays the authority). An omp value that changes now fails
//! here even before a new vector is frozen. The one unescape is TypeScript's own: `\\.` inside
//! a string literal is the runtime `\.`, the same replay the frozen `C-ID-PATTERN` record gets.

use std::fs;
use std::path::{Path, PathBuf};

use gsd_sdk::omp_constants_mirror::{
    BLOCKING_SEVERITY, CATALOG_KINDS, DEFAULT_TIMEOUT_MS, ERROR_CODE_UNION, GATE_SCRIPTS,
    ID_PATTERN, KILL_GRACE_MS, MAX_TOOL_INPUT_BYTES, PATTERNS, PRIORITIES, QA_GATE_TIMEOUT_MS,
    RISK_CLASSES, SCRIPT_NAME_PATTERN_SOURCE, SCRIPT_UNION, SEVERITIES, STATES, STRIPPED_ENV,
    TAIL_CHARS, TOOL_NAME_PATTERN_SOURCE,
};

fn omp_src() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../omp/src")
}

fn source(file: &str) -> String {
    let path = omp_src().join(file);
    fs::read_to_string(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))
}

/// The text from `marker` up to, excluding, the first `end` after it.
fn window<'a>(text: &'a str, marker: &str, end: &str) -> &'a str {
    let start = text
        .find(marker)
        .unwrap_or_else(|| panic!("{marker} not found in omp source"));
    let rest = &text[start + marker.len()..];
    let stop = rest
        .find(end)
        .unwrap_or_else(|| panic!("{marker}: no {end:?} after it"));
    &rest[..stop]
}

/// Every double-quoted literal in `text`, in order.
fn quoted(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut rest = text;
    while let Some(open) = rest.find('"') {
        let after = &rest[open + 1..];
        let close = after
            .find('"')
            .unwrap_or_else(|| panic!("unterminated string literal in omp source"));
        out.push(&after[..close]);
        rest = &after[close + 1..];
    }
    out
}

/// The numeric literal after `marker`, with `_` digit separators removed.
fn number(text: &str, marker: &str) -> u64 {
    window(text, marker, ";")
        .chars()
        .filter(|character| character.is_ascii_digit())
        .collect::<String>()
        .parse()
        .unwrap_or_else(|error| panic!("{marker}: {error}"))
}

/// The text of a `/.../` regex literal after `marker` (no `/` occurs inside these patterns).
fn regex_literal<'a>(text: &'a str, marker: &str) -> &'a str {
    let window = window(text, marker, ";");
    let start = window.find('/').expect("the regex literal opens");
    let end = window.rfind('/').expect("the regex literal closes");
    assert!(end > start, "{marker}: not a regex literal");
    &window[start + 1..end]
}

/// The `(identifier, "value")` pairs of a one-line object literal after `marker`.
fn pairs<'a>(text: &'a str, marker: &str) -> Vec<(&'a str, &'a str)> {
    let window = window(text, marker, "}");
    let open = window.find('{').expect("the object literal opens");
    window[open + 1..]
        .split(',')
        .filter_map(|part| {
            let (name, value) = part.split_once(':')?;
            Some((name.trim(), quoted(value).pop()?))
        })
        .collect()
}

#[test]
fn id_and_name_patterns_match_their_source_literals() {
    let tools = &source("tools.ts");
    let bridge = &source("bridge.ts");
    // TypeScript unescapes `\\.` to `\.`: the pin is omp's runtime pattern, the source holds
    // its literal spelling.
    let id_literal = quoted(window(tools, "export const ID_PATTERN =", ";"))
        .pop()
        .expect("ID_PATTERN is one string literal");
    assert_eq!(id_literal.replace("\\\\", "\\"), ID_PATTERN);
    assert_eq!(
        quoted(window(tools, "const TOOL_NAME_PATTERN =", ";")),
        [TOOL_NAME_PATTERN_SOURCE]
    );
    assert_eq!(
        regex_literal(bridge, "const SCRIPT_NAME ="),
        SCRIPT_NAME_PATTERN_SOURCE
    );
}

#[test]
fn enumerated_lists_match_their_source_in_order() {
    let tools = &source("tools.ts");
    assert_eq!(quoted(window(tools, "const STATES", "]")), STATES);
    assert_eq!(
        quoted(window(tools, "export const PATTERNS", "]")),
        PATTERNS
    );
    assert_eq!(
        quoted(window(tools, "export const RISK_CLASSES", "]")),
        RISK_CLASSES
    );
    assert_eq!(quoted(window(tools, "const PRIORITIES", "]")), PRIORITIES);
    assert_eq!(quoted(window(tools, "const SEVERITIES", "]")), SEVERITIES);
    assert_eq!(
        quoted(window(tools, "const CATALOG_KINDS", "]")),
        CATALOG_KINDS
    );
}

#[test]
fn gate_scripts_match_their_source_pairs_in_order() {
    let tools = &source("tools.ts");
    let parsed = pairs(tools, "const GATE_SCRIPTS");
    assert_eq!(parsed.len(), GATE_SCRIPTS.len());
    for (parsed_pair, pinned) in parsed.iter().zip(GATE_SCRIPTS) {
        assert_eq!(*parsed_pair, *pinned, "{pinned:?}");
    }
}

#[test]
fn script_and_error_code_unions_and_stripped_env_match_bridge_ts_in_order() {
    let bridge = &source("bridge.ts");
    assert_eq!(
        quoted(window(bridge, "export type Script", ";")),
        SCRIPT_UNION
    );
    assert_eq!(
        quoted(window(bridge, "const ERROR_CODES", "}")),
        ERROR_CODE_UNION
    );
    assert_eq!(
        quoted(window(bridge, "const STRIPPED_ENV", "]")),
        STRIPPED_ENV
    );
}

#[test]
fn blocking_severity_matches_the_prose_pin_in_tools_ts() {
    let tools = &source("tools.ts");
    // No code constant in omp: the value is pinned as prose in the SEVERITIES comment
    // (`BLOCKING_SEVERITY = "major"`), which is the counterpart this crate documents.
    assert_eq!(
        quoted(window(tools, "BLOCKING_SEVERITY =", "*/")),
        [BLOCKING_SEVERITY]
    );
}

#[test]
fn timing_and_size_constants_match_their_source_numbers() {
    let tools = &source("tools.ts");
    let bridge = &source("bridge.ts");
    assert_eq!(
        number(bridge, "const DEFAULT_TIMEOUT_MS ="),
        DEFAULT_TIMEOUT_MS
    );
    assert_eq!(number(bridge, "const KILL_GRACE_MS ="), KILL_GRACE_MS);
    assert_eq!(number(bridge, "const TAIL ="), TAIL_CHARS as u64);
    assert_eq!(
        number(tools, "const MAX_TOOL_INPUT_BYTES ="),
        MAX_TOOL_INPUT_BYTES as u64
    );
    // qa_gate's own 1800 s `--timeout` plus the 60 s cleanup margin, the exact arithmetic
    // the pin documents (`tools.ts:42-43`).
    let timeout_s = number(tools, "const QA_GATE_TIMEOUT_S =");
    let cleanup_s = number(tools, "const QA_GATE_CLEANUP_S =");
    assert_eq!(QA_GATE_TIMEOUT_MS, (timeout_s + cleanup_s) * 1000);
}
