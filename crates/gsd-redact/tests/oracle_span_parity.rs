//! Span-level parity with the Python oracle `swarm/redact.py` over the fixed shared corpus
//! (R17, SPE-39176): for every corpus case, [`gsd_redact::redact_spans`] must return exactly the
//! spans — the same `(start, end)` code-point offsets, ascending and disjoint — the oracle's
//! `redact_spans` returns. No rule is added or changed here; the crate under test is held to the
//! oracle's decisions span by span, one level below the output-text parity the committed
//! `fixtures.rs` already pins over the same fixtures.
//!
//! The corpus is the existing committed fixture `tests/fixtures/redact_cases.json`, restricted
//! the way the recorded D-P14 convention allows on the Rust side: its cases whose joined input
//! carries no `{{tok:...}}` placeholder (the other cases need the in-memory token expansion the
//! Python parity test owns). The expected spans were generated once from the real oracle —
//! `swarm.redact.redact_spans` run with `SWARM_PURE_PYTHON=1` over the same joined inputs — and
//! are pinned inline in [`PINNED_SPANS`], following D-P14's generated-corpus deviation: no new
//! committed vector file, the inputs stay in the committed fixture, and no secret-shaped literal
//! is written anywhere (a span is a pair of offsets). A `#[test]` below asserts the pinned table
//! and the fixture agree on exactly which cases the corpus holds, so either side drifting is a
//! visible failure, not a silent narrowing.

use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;

use gsd_redact::redact_spans;
use serde_json::Value;

/// The oracle's spans, case by case, in fixture order. Generated once from
/// `swarm/redact.py` (pure-Python path) over the joined fixture inputs; see the module docs.
const PINNED_SPANS: &[(&str, &[(usize, usize)])] = &[
    ("ghp token", &[(4, 36)]),
    ("github_pat token", &[(4, 45)]),
    ("sk token", &[(4, 23)]),
    ("aws key id", &[(4, 24)]),
    ("slack token", &[(4, 30)]),
    ("jwt", &[(4, 82)]),
    ("upper case BEARER header", &[(22, 48)]),
    ("pipe token in bearer header", &[(22, 45)]),
    ("percent token in bearer header", &[(22, 47)]),
    ("quoted bearer token", &[(23, 43)]),
    ("short value under a basic header", &[(30, 34)]),
    ("subscript env assignment", &[(24, 41)]),
    ("single-quoted subscript password", &[(23, 40)]),
    ("config subscript token", &[(16, 33)]),
    ("subscript in a comment", &[(20, 38)]),
    ("benign subscripts and comparisons untouched", &[]),
    ("bearer header keeps the scheme", &[(22, 45)]),
    ("bearer with extra spaces", &[(33, 56)]),
    ("basic authorization header", &[(30, 58)]),
    ("proxy basic authorization header", &[(27, 55)]),
    ("basic header in quotes lower case", &[(29, 63)]),
    ("pem block", &[(5, 96)]),
    ("truncated pem block", &[(2, 54)]),
    ("url userinfo", &[(14, 23)]),
    ("url userinfo with at sign in the password", &[(16, 27)]),
    ("env assignment", &[(8, 22)]),
    ("env assignment with quoted value", &[(19, 35)]),
    ("single-quoted env assignment", &[(13, 21)]),
    ("query string token", &[(24, 30)]),
    ("flag with equals", &[(15, 21)]),
    ("space-separated password flag", &[(17, 24)]),
    ("space-separated password flag mid-command", &[(29, 36)]),
    ("space-separated api-key flag", &[(17, 26)]),
    ("space-separated token flag with quoted value", &[(11, 27)]),
    ("single-dash compound flag", &[(18, 25)]),
    ("flag followed by another flag keeps both", &[]),
    ("json pair", &[(13, 19)]),
    ("single-quoted python repr pair", &[(14, 21)]),
    ("mixed quote pair", &[(12, 19)]),
    ("re-serialised json pair", &[(17, 24)]),
    ("task id untouched", &[]),
    ("digest untouched", &[]),
    ("prose about keys untouched", &[]),
    ("author untouched", &[]),
    ("bare key and counts untouched", &[]),
    ("short lookalikes untouched", &[]),
    ("basic in prose untouched", &[]),
    ("mail address and path untouched", &[]),
    ("plain flags untouched", &[]),
    ("swarm ed25519 signer seed assignment", &[(25, 89)]),
    ("swarm ed25519 seed in a quoted assignment", &[(18, 53)]),
    ("swarm signing key assignment", &[(18, 39)]),
    ("ed25519 seed variant", &[(19, 39)]),
    ("ed25519 key with spaces around equals", &[(20, 40)]),
    ("ed25519 key json pair", &[(23, 43)]),
    ("ed25519 key re-serialised json pair", &[(26, 46)]),
    ("camelCase ed25519 key", &[(16, 36), (49, 69)]),
    ("ed25519 key flag", &[(21, 41), (57, 77)]),
    ("signing key header", &[(24, 44), (64, 76)]),
    ("substrate handoff key", &[(22, 40)]),
    ("substrate operator token list", &[(26, 41), (71, 80)]),
    ("hmac and jwt keys", &[(9, 21), (29, 41), (49, 61)]),
    ("key file and path names stay visible", &[]),
    ("key file json pair stays visible", &[]),
    ("benign key-like names untouched", &[]),
    ("benign seed and algorithm names untouched", &[]),
    ("bar key untouched", &[]),
    ("comma inside a secret value", &[(9, 14), (28, 36)]),
    ("cookie headers", &[(17, 45), (66, 85), (114, 138)]),
    ("benign assignment does not hide a later password (comma)", &[(24, 31)]),
    ("benign assignments then token (comma)", &[(14, 20)]),
    ("sensitive name masks its whole comma-bearing value", &[(7, 15)]),
    ("url query string", &[(34, 40)]),
    ("semicolon separated options", &[(20, 27)]),
    ("space separated options", &[(20, 27)]),
    ("comma then space ends the secret value at the space", &[(21, 29)]),
    ("key=value pairs inside a JSON string", &[(29, 36)]),
    ("password inside a quoted benign value", &[(19, 26)]),
    ("quoted benign value then password", &[(22, 32)]),
    ("nested benign assignments then password", &[(15, 21)]),
    ("windows paths with = stay readable and a later token is masked", &[(35, 41)]),
    ("benign option lists are untouched", &[]),
    ("benign colon form then password assignment", &[(26, 33)]),
    ("masked comma value swallowed a second credential name (colon, space before its value)", &[(11, 39)]),
    ("masked comma value swallowed a second credential name (= with spaces)", &[(9, 30)]),
    ("masked comma value swallowed a name that has spaces before its separator", &[(8, 37)]),
    ("masked value swallowed a second credential with a quoted value", &[(6, 30)]),
    ("masked value swallowed a sensitive flag", &[(9, 33)]),
    ("benign flag does not hide a later flag (semicolon)", &[(25, 32)]),
    ("benign flag does not hide a later flag (comma, ampersand)", &[(16, 22), (43, 49)]),
    ("sensitive flag value then semicolon then another sensitive flag", &[(11, 39)]),
    ("shell command list", &[(34, 41)]),
    ("flag inside a quoted value of a benign flag", &[(20, 27)]),
    ("a secret that starts with // after = is still masked", &[(9, 20)]),
    ("credential-named URL schemes are not assignments", &[]),
    ("a closing quote of an enclosing string is not swallowed", &[(20, 27)]),
    ("benign names that are not credentials after a masked value", &[(6, 29)]),
    ("cookie and authorization prose untouched", &[]),
    ("re-serialised JSON pair keeps its structure", &[(18, 21)]),
    ("curl -u user:pass", &[(8, 30)]),
    ("curl --user quoted", &[(12, 36)]),
    ("curl --proxy-user", &[(18, 36)]),
    ("docker run -u uid:gid and -u name are not credentials", &[]),
    ("docker login -p", &[(22, 38)]),
    ("docker run -p is a port", &[]),
    ("mysql glued -p", &[(16, 32)]),
    ("mysql -p alone is a prompt", &[]),
    ("sshpass -p quoted", &[(11, 29)]),
    ("redis-cli -a and sqlcmd -P", &[(13, 29), (51, 67)]),
    ("redis-cli without a password flag", &[]),
    ("openssl -passin", &[(35, 51)]),
    ("underscore flag names", &[(20, 36), (47, 63), (80, 96)]),
    ("flags with = and headers", &[(13, 29), (45, 61), (80, 96)]),
    ("aligned name = value", &[(21, 37), (52, 68), (83, 99)]),
    ("stripe live key", &[(4, 44)]),
    ("stripe restricted key and webhook secret", &[(0, 40), (41, 79)]),
    ("google api key", &[(4, 42)]),
    ("sendgrid key", &[(5, 41)]),
    ("npm token", &[(4, 44)]),
    ("gitlab and digitalocean tokens", &[(0, 22), (23, 62)]),
    ("aws temporary key id", &[(4, 24)]),
    ("github refresh and oauth tokens", &[(0, 42), (43, 85)]),
    ("slack app token and hugging face token", &[(0, 26), (27, 62)]),
    ("vendor KEY name with a credential-shaped value", &[(11, 49), (77, 117)]),
    ("lookup-style KEY names stay readable", &[]),
    ("azure account key", &[(56, 94)]),
    ("kubernetes env name/value pair", &[(34, 50), (111, 129)]),
    ("kubernetes env pair with CRLF and valueFrom untouched", &[(30, 46)]),
    ("yaml block scalar", &[(10, 53)]),
    ("yaml folded block scalar with blank line, nested", &[(21, 70)]),
    ("yaml block scalar of a benign key is kept", &[]),
    ("credential after CJK text in a URL", &[(13, 33)]),
    ("trailing newline and CRLF", &[(9, 25), (42, 58)]),
    ("already masked values are idempotent", &[(24, 34)]),
    ("quoted value then comma is masked once", &[(24, 42)]),
    ("token-shaped prefix inside a sensitive value keeps the whole value (bare prefix)", &[(7, 32)]),
    ("token-shaped prefix inside a sensitive value keeps the whole value (real token)", &[(7, 56)]),
    ("sk- token then comma tail under a sensitive name", &[(6, 43)]),
    ("quoted comma value stays bounded by its quotes", &[(9, 14)]),
    ("AWS key id then second value under a sensitive name", &[(8, 35)]),
    ("token shape under a benign name is still masked", &[(5, 32)]),
    ("docker login: a later -p after an incomplete -u", &[(26, 31)]),
    ("a newline ends the command: the next line's flags are not checked", &[]),
    ("a semicolon ends the command", &[]),
    ("-u uid:gid in markdown stays", &[]),
    ("GL7: mysql -p'!!!' keeps no password", &[(8, 13)]),
    ("GL7: mysql -p with a double-quoted punctuation password", &[(8, 13)]),
    ("GL7: sshpass -p'***' masks the password, not ssh", &[(10, 15)]),
    ("GL7: sshpass -p double-quoted dots", &[(10, 15)]),
    ("GL7: sshpass -p '!!!' (separate word)", &[(11, 16)]),
    ("GL7: sshpass -p *** (separate word)", &[(11, 14)]),
    ("GL7: unquoted punctuation passwords glued to -p", &[(8, 11), (23, 25), (37, 39), (51, 54)]),
    ("GL7: quoted punctuation password in every flag form", &[(21, 26), (42, 47), (63, 67), (87, 91)]),
    ("GL7: a quoted password holds blanks and shell breaks", &[(10, 17), (35, 40), (64, 71)]),
    ("GL8: a leading-space password inside escaped quotes (JSON evidence) is masked", &[(8, 26)]),
    ("GL8: blank-only and punctuation-only quoted values are values", &[(8, 13), (30, 33), (47, 53), (65, 68)]),
    ("GL8: ANSI-C and locale quoted values with blanks and an escaped quote", &[(8, 23), (36, 44)]),
    ("GL8: backslash-escaped blanks stay in a bare value", &[(11, 23)]),
    ("GL8: an unclosed quote runs to the end of its line", &[(8, 20)]),
    ("GL8: a newline inside a closed quote belongs to the value", &[(13, 22)]),
    ("GL8: user:password with the password quoted, the whole pair quoted, or escaped-quoted", &[(8, 18), (30, 40), (56, 68)]),
    ("GL8: a twice-serialised JSON pair with an escaped quote inside", &[(23, 38)]),
    ("GL8: --password with a quoted value, separate and attached", &[(15, 25), (44, 52)]),
    ("GL8: a benign JSON pair does not hide a pair inside its value", &[(32, 37)]),
    ("GL7: a flag word wrapped in prose is not a password", &[]),
    ("GL9 finding 1: a multi-line quoted value stays fully masked when a later unmatched quote restarts the scan", &[(13, 25)]),
    ("GL9 finding 2: an apostrophe inside a double-quoted string is not the opener of the password quote", &[(27, 32)]),
    ("GL9: a stray quote earlier on the line (unbalanced quoting) does not hide a punctuation-only password", &[(21, 26)]),
    ("GL9: a possessive plural apostrophe is prose, not a quote", &[(27, 32)]),
    ("GL9: prose apostrophes before NAME=value", &[(15, 27), (52, 65)]),
    ("GL9: a multi-line NAME=\"...\" value followed by a stray quote line", &[(12, 24)]),
    ("GL9: a multi-line --password value followed by a stray apostrophe line", &[(16, 30)]),
    ("GL9: a multi-line quoted YAML scalar is masked to its closing quote", &[(29, 45)]),
    ("GL9: a multi-line quoted YAML scalar after a stray quote line", &[(41, 57)]),
    ("GL9: a quote of the other kind nests inside a quoted shell command", &[(17, 29)]),
    ("GL9: a nested quote that nothing inside its enclosing quote closes runs to the end of its line", &[(17, 38)]),
    ("GL9: JSON-escaped command with an apostrophe before the password quote", &[(28, 40)]),
    ("GL9: the same JSON string serialised again", &[(32, 50)]),
    ("GL9: a Python repr dict with prose before the pair", &[(32, 42)]),
    ("GL9: a cookie header ends at its line, a stray quote inside it does not end it", &[(8, 28)]),
    ("GL9: a cookie header inside a quote ends before the quote that closes it", &[(17, 38)]),
    ("GL9: a cookie header with a quoted cookie value inside a quote", &[(17, 44)]),
    ("GL9: a value is a shell word: quotes that touch it continue it", &[(8, 25), (49, 65), (80, 93)]),
    ("GL9: a flag word in prose with apostrophes around it is still prose", &[]),
    ("R7: a comment value stops at its line (shell semantics): the next line is read from a clean state, so its quoted segment is no part of the value", &[(11, 17)]),
    ("F1 (review P2): a quote a comment's glued value leaves open does not cross the newline, so TOKEN= is read as it would be alone", &[(11, 21), (28, 42)]),
    ("F2: the F1 assignment with the comment removed is masked the same way", &[(6, 20)]),
    ("F3: a comment with a glued quoted value, then a multi-line TOKEN value on the next line", &[(11, 31), (38, 53)]),
    ("F4: a comment whose glued value is the last text of the string, with no newline", &[(11, 31)]),
    ("F5: a comment with a glued quoted value, then a command line", &[(11, 31)]),
    ("GL9: restart: the same carrier followed by every kind of stray quote line", &[(8, 20), (36, 71)]),
    ("J1: a bare run then a quoted segment with a blank inside it is one word (single quotes)", &[(9, 15)]),
    ("J2: a bare run then a double-quoted segment with a blank inside it; the word after the blank stays visible", &[(9, 15)]),
    ("J3: a quoted segment with a blank inside it between bare runs, then a bare word", &[(9, 18)]),
    ("J4: a quoted value keeps its blank and ends at its closing quote", &[(16, 21)]),
    ("J5: two joined segments with blanks, then a bare run; the word after the blank stays visible", &[(6, 20)]),
    ("J6: a quoted value with a blank inside a comment ends at its closing quote", &[(11, 16)]),
    ("J7: a joined value with a blank inside a comment, then a bare word", &[(11, 20)]),
    ("J8: a joined value in a comment with a blank in each segment, then a bare word and the next line", &[(11, 22)]),
];

/// `tests/fixtures/redact_cases.json`, as `fixtures.rs` loads it.
fn load_fixture() -> Value {
    let path: PathBuf = [
        env!("CARGO_MANIFEST_DIR"),
        "..",
        "..",
        "tests",
        "fixtures",
        "redact_cases.json",
    ]
    .iter()
    .collect();
    let text =
        fs::read_to_string(&path).unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
    serde_json::from_str(&text)
        .unwrap_or_else(|e| panic!("{} is not valid JSON: {e}", path.display()))
}

/// `value` as the fixture's `_join` reads it: a string, or a list of strings joined with no
/// separator.
fn joined(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Array(pieces) => pieces
            .iter()
            .map(|piece| {
                piece
                    .as_str()
                    .unwrap_or_else(|| panic!("a fixture input piece is not a string: {piece}"))
            })
            .collect(),
        other => panic!("a fixture input is neither a string nor a list of strings: {other}"),
    }
}

/// The pinned table must agree with the fixture on exactly which cases the fixed corpus holds:
/// every case without a placeholder is pinned by name, none else is. A fixture edit or a table
/// edit that drifts from the other side fails here, not as a silent narrowing.
#[test]
fn the_pinned_table_matches_the_fixture_corpus_exactly() {
    let doc = load_fixture();
    let cases = doc
        .get("cases")
        .and_then(Value::as_array)
        .unwrap_or_else(|| panic!("redact_cases.json has no `cases` array"));
    let mut corpus: Vec<&str> = Vec::new();
    let mut with_placeholders = 0usize;
    for case in cases {
        let name = case
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("a fixture case has no name: {case}"));
        if joined(&case["input"]).contains("{{tok:") {
            with_placeholders += 1;
        } else {
            corpus.push(name);
        }
    }
    assert_eq!(
        with_placeholders, 80,
        "the placeholder-bearing share of the fixture changed; the corpus boundary moves with it"
    );
    assert_eq!(
        corpus.len(),
        PINNED_SPANS.len(),
        "the fixed corpus is {} cases, the pinned table holds {}",
        corpus.len(),
        PINNED_SPANS.len()
    );
    let pinned: std::collections::HashSet<&str> =
        PINNED_SPANS.iter().map(|(name, _)| *name).collect();
    for name in &corpus {
        assert!(
            pinned.contains(name),
            "fixture case {name:?} carries no placeholder but is not pinned; regenerate the table from the oracle"
        );
    }
    let fixture_names: std::collections::HashSet<&str> = corpus.into_iter().collect();
    for (name, _) in PINNED_SPANS {
        assert!(
            fixture_names.contains(name),
            "pinned case {name:?} is not in the fixture corpus any more"
        );
    }
}

/// Span parity, case by case: the Rust detector returns exactly the oracle's spans.
#[test]
fn rust_spans_equal_the_python_oracle_spans_on_every_corpus_case() {
    let doc = load_fixture();
    let cases = doc
        .get("cases")
        .and_then(Value::as_array)
        .unwrap_or_else(|| panic!("redact_cases.json has no `cases` array"));
    let pinned: HashMap<&str, &[(usize, usize)]> = PINNED_SPANS
        .iter()
        .map(|(name, spans)| (*name, *spans))
        .collect();
    let mut checked = 0usize;
    for case in cases {
        let name = case
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("a fixture case has no name: {case}"));
        let input = joined(&case["input"]);
        if input.contains("{{tok:") {
            continue; // the D-P14 Rust-side boundary: no in-memory expansion in this crate's tests
        }
        let expected = pinned
            .get(name)
            .unwrap_or_else(|| panic!("case {name:?} is not pinned"));
        let got = redact_spans(&input).expect("a fixture text is far below the length limit");
        assert_eq!(
            got.as_slice(),
            *expected,
            "case {name:?}: input {input:?} gives spans {got:?}, the Python oracle pins {expected:?}"
        );
        checked += 1;
    }
    assert!(
        checked >= 180,
        "only {checked} corpus cases checked; the fixture shrank"
    );
}

/// The pinned vectors themselves are oracle-shaped: ascending, non-empty, and non-overlapping
/// (touching ranges are one merged range), which is what `redact_spans` promises its callers.
#[test]
fn every_pinned_vector_is_ascending_disjoint_and_non_empty() {
    for (name, spans) in PINNED_SPANS {
        let mut previous_end = 0usize;
        for &(start, end) in *spans {
            assert!(
                start < end,
                "{name}: the empty span ({start}, {end}) hides nothing"
            );
            assert!(
                start >= previous_end,
                "{name}: span ({start}, {end}) overlaps or precedes the one before it"
            );
            previous_end = end;
        }
    }
}
