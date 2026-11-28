//! Parity between this crate's wire codes and the canonical taxonomy in
//! `swarm/errors.py`. The Python enum is the single source of the code list;
//! this test turns drift into a build failure with a diff of both sides.

use gsd_codes::ErrorCode;
use std::fs;
use std::path::Path;

/// The wire codes this crate exposes, in declaration order.
fn rust_codes() -> Vec<&'static str> {
    vec![
        ErrorCode::Input.as_str(),
        ErrorCode::Timeout.as_str(),
        ErrorCode::Dep.as_str(),
        ErrorCode::Capacity.as_str(),
        ErrorCode::Contract.as_str(),
        ErrorCode::Policy.as_str(),
        ErrorCode::Internal.as_str(),
    ]
}

/// Extracts the `E_* = "E-..."` enum member assignments from `swarm/errors.py`.
///
/// Only member lines match: `_HANDLING` keys read `ErrorCode.E_INPUT: ...`,
/// which never starts with `E_`, and every other `=` in the file names a
/// variable that does not start with `E_` either.
fn python_codes(errors_py: &str) -> Vec<String> {
    let mut codes = Vec::new();
    for line in errors_py.lines() {
        let line = line.trim();
        let Some(eq) = line.find('=') else {
            continue;
        };
        let (name, value) = (line[..eq].trim(), line[eq + 1..].trim());
        let is_member =
            name.starts_with("E_") && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
        if !is_member {
            continue;
        }
        let Some(quoted) = quoted_string(value) else {
            continue;
        };
        if quoted.starts_with("E-") {
            codes.push(quoted.to_string());
        }
    }
    codes
}

/// Returns the contents of the first double-quoted string in `value`.
fn quoted_string(value: &str) -> Option<&str> {
    let start = value.find('"')? + 1;
    let end = start + value[start..].find('"')?;
    Some(&value[start..end])
}

/// Formats one side of the mismatch diff.
fn diff_block(codes: &[String]) -> String {
    if codes.is_empty() {
        "    (none)".to_string()
    } else {
        codes
            .iter()
            .map(|code| format!("    {code}"))
            .collect::<Vec<_>>()
            .join("\n")
    }
}

#[test]
fn wire_codes_match_swarm_errors_py() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../swarm/errors.py");
    let source = fs::read_to_string(&path)
        .unwrap_or_else(|err| panic!("failed to read {}: {err}", path.display()));

    let python = python_codes(&source);
    let rust = rust_codes();

    let mut missing_in_rust: Vec<String> = python
        .iter()
        .filter(|code| !rust.contains(&code.as_str()))
        .cloned()
        .collect();
    let mut missing_in_python: Vec<String> = rust
        .iter()
        .filter(|code| !python.iter().any(|parsed| parsed.as_str() == **code))
        .map(|code| (*code).to_string())
        .collect();
    missing_in_rust.sort_unstable();
    missing_in_python.sort_unstable();

    // Set equality on purpose: the Python enum's declaration order carries no
    // behaviour, so only membership and count are contractual.
    assert!(
        missing_in_rust.is_empty() && missing_in_python.is_empty(),
        "gsd-codes wire codes drifted from swarm/errors.py\n  in errors.py but not ErrorCode:\n{}\n  in ErrorCode but not errors.py:\n{}",
        diff_block(&missing_in_rust),
        diff_block(&missing_in_python)
    );
    assert_eq!(
        python.len(),
        7,
        "swarm/errors.py should declare exactly 7 canonical codes, parsed: {python:?}"
    );
    assert_eq!(
        rust.len(),
        7,
        "ErrorCode should expose exactly 7 wire codes, found: {rust:?}"
    );
}
