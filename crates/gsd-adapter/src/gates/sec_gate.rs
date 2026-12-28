//! The host `sec_gate` route (phase 14.5, unit U3.6e).
//!
//! Ports `scripts/sec_gate.py`: the file walk, the scanner regexes, the four dependency audits, the allow list and the
//! signed `security` verdict. The Python script stays the oracle and the default. Anything this module cannot prove
//! identical to Python is `E-DEP` with `write_state = not_started`, and the selector runs the Python body.
//!
//! What the port reproduces, and what it declines:
//! - The walk is `Path.rglob("*")` on CPython 3.12, which runs on `Path.walk()`: a stack DFS that lists each walked
//!   directory's child directories as starting points. [`walk_order`] emits in that order.
//! - `read_text(encoding="utf-8")` translates `\r\n` and `\r` to `\n`, then `str.splitlines` splits on the ASCII
//!   separators. A scanned file holding non-ASCII text or invalid UTF-8 (which Python decodes with replacement) or one
//!   that cannot be read declines the call: Python's Unicode `\w`, `\s`, `(?i)` and `isspace` tables are not reproduced.
//! - A `pyproject.toml` declines the dependency audit: whether it declares dependencies needs a TOML read.
//! - Python's `\s` on str matches `\t \n \v \f \r \x1c-\x1f` and space. Inside a line that is `[\t \x1f]`.
//! - `sum()` of floats in CPython 3.12 is Neumaier-compensated; [`entropy`] reproduces it bit for bit.
//! - Audit output is served only when it is ASCII without `\r`, and parses with `serde_json` into the shapes the Python
//!   branches accept. A timeout is served with `TimeoutExpired`'s exact text. Any other exception declines.
//! - `--dry-run`, text mode, a per-target file with more than one target or with a `--task-id` (keys are checked
//!   against the store), an allow list the expiry parser cannot prove, and a self-scan of `sec_gate.py` decline.

use std::collections::{BTreeSet, HashMap};
use std::ffi::OsString;
use std::fs;
use std::io::Read;
use std::ops::ControlFlow;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, LazyLock, Mutex, PoisonError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gsd_envelope::KeyMaterial;
use gsd_failure::ErrorCode;
use gsd_route::plan_derive::sha256_hex;
use gsd_route::{jstr, to_python_json, Json, Reply, SeamError};
use gsd_taskwriter::{
    derive_gate_issue, open_for_write, Decline, GateIssueRequest, StoreFacts, SystemIds,
    TaskStoreWriter, WriterConfig,
};
use regex::Regex;
use serde_json::Value;

use super::is_executable_candidate;
use crate::strangler_seam::{
    after_commit, before_any_write, canonical_or, env_value, resolve_swarm_dir, Invocation,
};

const SEVERITIES: &[&str] = &["info", "minor", "major", "critical", "blocker"];
const CODE_EXTS: &[&str] = &[
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
    ".vue", ".svelte",
];
const IAC_EXTS: &[&str] = &[".tf", ".yaml", ".yml"];
/// With [`CODE_EXTS`] and [`IAC_EXTS`], the suffixes scanned whatever their encoding (`TEXT_EXTS`).
const CONFIG_EXTS: &[&str] = &[
    ".json",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".properties",
    ".xml",
    ".sh",
];
const PY_EXTS: &[&str] = &[".py"];
const JS_EXTS: &[&str] = &[".js", ".ts", ".tsx", ".jsx", ".vue", ".svelte"];
const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "__pycache__",
    ".swarm",
];
const MAX_SCAN_BYTES: u64 = 2_000_000;
/// Bytes read from a file's head to decide it binary before the size check.
const PREFIX_BYTES: u64 = 8192;
const KINDS: [&str; 3] = ["secrets", "sast", "iac"];

/// `(name, manifest globs, binary for shutil.which, argv run)`, in Python's `AUDITS` order.
const AUDITS: [(&str, &[&str], &str, &[&str]); 4] = [
    (
        "pip-audit",
        &["requirements*.txt", "pyproject.toml"],
        "pip-audit",
        &["pip-audit", "--format", "json", "--progress-spinner", "off"],
    ),
    (
        "npm-audit",
        &["package-lock.json", "package.json"],
        "npm",
        &["npm", "audit", "--json"],
    ),
    (
        "cargo-audit",
        &["Cargo.lock"],
        "cargo-audit",
        &["cargo", "audit", "--json"],
    ),
    (
        "govulncheck",
        &["go.mod"],
        "govulncheck",
        &["govulncheck", "-json", "./..."],
    ),
];

/// True when `argv` is the grammar this route serves. `--json` is required so Python's text mode stays Python's.
pub fn served(argv: &[String]) -> bool {
    parse(argv).is_some()
}

struct Args {
    root: Option<String>,
    timeout: u64,
    strict: bool,
    allow_list: Option<String>,
    per_target: Option<String>,
    task_id: Option<String>,
    correlation_id: Option<String>,
}

fn parse(argv: &[String]) -> Option<Args> {
    let mut out = Args {
        root: None,
        timeout: 600,
        strict: false,
        allow_list: None,
        per_target: None,
        task_id: None,
        correlation_id: None,
    };
    let mut json = false;
    let mut args = argv.iter();
    gsd_continuum::try_unfold(|| -> Option<ControlFlow<()>> {
        let Some(token) = args.next() else {
            return Some(ControlFlow::Break(()));
        };
        match token.as_str() {
            "--json" => json = true,
            "--strict" => out.strict = true,
            "--dry-run" => return None,
            token => {
                let (flag, inline) = match token.split_once('=') {
                    Some((flag, value)) => (flag, Some(value.to_string())),
                    None => (token, None),
                };
                if !matches!(
                    flag,
                    "--root"
                        | "--allow-list"
                        | "--timeout"
                        | "--per-target-findings"
                        | "--task-id"
                        | "--correlation-id"
                ) {
                    return None;
                }
                let value = match inline {
                    Some(value) => value,
                    None => args.next().filter(|next| !next.starts_with('-'))?.clone(),
                };
                match flag {
                    "--root" => out.root = Some(value),
                    "--allow-list" => out.allow_list = Some(value),
                    "--per-target-findings" => out.per_target = Some(value),
                    "--task-id" => out.task_id = Some(value),
                    "--correlation-id" => out.correlation_id = Some(value),
                    "--timeout" => {
                        // Python's int() also takes signs, spaces, underscores and non-ASCII digits: only plain digits here.
                        if value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
                            return None;
                        }
                        out.timeout = value.parse().ok().filter(|&seconds| seconds > 0)?;
                    }
                    _ => return None,
                }
            }
        }
        Some(ControlFlow::Continue(()))
    })?;
    json.then_some(out)
}

fn decline(reason: &str) -> SeamError {
    before_any_write(SeamError::new(ErrorCode::Dep, reason))
}

/// `check_task_id`: `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` fully matched, and no `..`.
fn valid_task_id(value: &str) -> bool {
    let bytes = value.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= 128
        && bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        && !value.contains("..")
}

/// Python's `str.strip()` on ASCII text.
fn py_strip(text: &str) -> &str {
    text.trim_matches(|c: char| {
        matches!(
            c,
            '\t' | '\n' | '\x0b' | '\x0c' | '\r' | '\x1c'..='\x1f' | ' '
        )
    })
}

/// Python's `str.splitlines()` on text whose `\r` has already been translated away.
fn py_splitlines(text: &str) -> Vec<&str> {
    text.split_terminator(['\n', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\r'])
        .collect()
}

/// Python's `Path.suffix` for one file name.
fn py_suffix(name: &str) -> &str {
    match name.rfind('.') {
        Some(index) if index > 0 && index < name.len() - 1 => &name[index..],
        _ => "",
    }
}

/// `_entropy` of `sec_gate.py`: Counter values in first-occurrence order, summed with CPython 3.12's compensated `sum`.
fn entropy(text: &str) -> f64 {
    let n = text.len() as f64;
    let mut counts: Vec<(u8, usize)> = Vec::new();
    text.bytes().for_each(
        |byte| match counts.iter_mut().find(|(seen, _)| *seen == byte) {
            Some(slot) => slot.1 += 1,
            None => counts.push((byte, 1)),
        },
    );
    let mut terms = counts.iter().map(|&(_, count)| {
        let p = count as f64 / n;
        p * p.log2()
    });
    let first = terms.next().map_or(0.0, |term| 0.0 + term);
    let (mut sum, compensation) = terms.fold((first, 0.0_f64), |(sum, compensation), term| {
        let total = sum + term;
        let lost = if sum.abs() >= term.abs() {
            (sum - total) + term
        } else {
            (term - total) + sum
        };
        (total, compensation + lost)
    });
    if compensation != 0.0 && compensation.is_finite() {
        sum += compensation;
    }
    -sum
}

/// `"SEC-" + sha1("|".join(parts))[:8]`.
fn fid(parts: &[&str]) -> String {
    format!("SEC-{}", &sha1_hex(parts.join("|").as_bytes())[..8])
}

fn sha1_hex(data: &[u8]) -> String {
    let mut h: [u32; 5] = [
        0x6745_2301,
        0xEFCD_AB89,
        0x98BA_DCFE,
        0x1032_5476,
        0xC3D2_E1F0,
    ];
    let mut message = data.to_vec();
    let bit_len = (data.len() as u64).wrapping_mul(8);
    message.push(0x80);
    // Zero-fill to the next length that is 56 modulo 64.
    message.resize(message.len() + (120 - message.len() % 64) % 64, 0);
    message.extend_from_slice(&bit_len.to_be_bytes());
    message.chunks(64).for_each(|chunk| {
        let mut w = [0u32; 80];
        w.iter_mut().enumerate().take(16).for_each(|(i, word)| {
            *word = u32::from_be_bytes([
                chunk[4 * i],
                chunk[4 * i + 1],
                chunk[4 * i + 2],
                chunk[4 * i + 3],
            ]);
        });
        (16..80).for_each(|i| {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        });
        let rounds = w.iter().enumerate().fold(h, |[a, b, c, d, e], (i, word)| {
            let (f, k) = match i {
                0..=19 => ((b & c) | (!b & d), 0x5A82_7999),
                20..=39 => (b ^ c ^ d, 0x6ED9_EBA1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1B_BCDC),
                _ => (b ^ c ^ d, 0xCA62_C1D6),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(*word);
            [temp, a, b.rotate_left(30), c, d]
        });
        h.iter_mut().zip(rounds).for_each(|(slot, value)| {
            *slot = slot.wrapping_add(value);
        });
    });
    h.iter().map(|word| format!("{word:08x}")).collect()
}

/// One finding as `make_finding` builds it. `owner`, `location` and `ac_ref` are Python `None` when absent.
#[derive(Clone)]
struct Finding {
    id: String,
    severity: String,
    kind: String,
    summary: String,
    evidence: String,
    ac_ref: Option<String>,
    owner: Option<String>,
    location: Option<String>,
    justification: Option<String>,
}

impl Finding {
    /// `make_finding(id, severity, kind, summary, evidence=...)` with the default `None` members.
    fn plain(id: String, severity: &str, kind: &str, summary: String, evidence: String) -> Self {
        Self {
            id,
            severity: severity.into(),
            kind: kind.into(),
            summary,
            evidence,
            ac_ref: None,
            owner: None,
            location: None,
            justification: None,
        }
    }

    fn to_json(&self) -> Json {
        let mut fields = vec![
            ("id".to_string(), jstr(&self.id)),
            ("severity".to_string(), jstr(&self.severity)),
            ("kind".to_string(), jstr(&self.kind)),
            ("summary".to_string(), jstr(&self.summary)),
            ("evidence".to_string(), jstr(&self.evidence)),
            ("ac_ref".to_string(), opt_json(self.ac_ref.as_deref())),
            (
                "owner_suggestion".to_string(),
                opt_json(self.owner.as_deref()),
            ),
            ("location".to_string(), opt_json(self.location.as_deref())),
        ];
        if let Some(justification) = &self.justification {
            fields.push(("justification".to_string(), jstr(justification)));
        }
        Json::Obj(fields)
    }
}

fn opt_json(value: Option<&str>) -> Json {
    value.map_or(Json::Null, jstr)
}

struct Patterns {
    secrets: Vec<(&'static str, Regex)>,
    placeholder: Regex,
    sast: Vec<(&'static str, Regex, &'static [&'static str], &'static str)>,
    yaml_call: Regex,
    yaml_loader: Regex,
    iac: Vec<(&'static str, Regex, &'static str)>,
    comment: Regex,
}

fn compile(pattern: &str) -> Regex {
    // The patterns are fixed; a failure here is a programming error in this file, caught by the unit tests.
    Regex::new(pattern).expect("sec_gate pattern compiles")
}

/// The scanner regexes. `\s` is written `[\t \x1f]` and `\w`, `\b` are the ASCII forms (the scanned text is ASCII).
/// The Python PLACEHOLDER alternative `…` cannot match ASCII text and is dropped.
fn patterns() -> &'static Patterns {
    static PATTERNS: LazyLock<Patterns> = LazyLock::new(|| {
        Patterns {
        secrets: [
            ("aws-access-key", r"\bAKIA[0-9A-Z]{16}\b"),
            (
                "github-token",
                r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})",
            ),
            ("slack-token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
            ("stripe-live-key", r"\bsk_live_[0-9a-zA-Z]{24,}"),
            ("google-api-key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
            (
                "private-key",
                r"-----BEGIN (RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY( BLOCK)?-----",
            ),
            (
                "jwt",
                r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
            ),
            (
                "aws-secret-key",
                r#"(?i)aws_secret_access_key['"]?[\t \x1f]*[:=][\t \x1f]*['"]?([A-Za-z0-9/+=]{40})"#,
            ),
            (
                "generic-credential",
                r#"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd)\b['"]?[\t \x1f]*[:=][\t \x1f]*['"]([^'"\t \x1f]{16,})['"]"#,
            ),
        ]
        .into_iter()
        .map(|(name, pattern)| (name, compile(pattern)))
        .collect(),
        placeholder: compile(
            r"(?i)example|placeholder|xxx|changeme|dummy|redacted|<[^>]*>|\$\{|\{\{|your[_-]|\.\.\.|\*{3}|sample|fake",
        ),
        sast: vec![
            (
                "py.eval-exec",
                compile(r#"\b(eval|exec)\([\t \x1f]*[^'")\t \x1f]"#),
                PY_EXTS,
                "major",
            ),
            (
                "py.shell-injection",
                compile(
                    r#"(subprocess\.\w+|os\.system|os\.popen)\(.*(f['"]|%[\t \x1f]*\(|\.format\(|\+[\t \x1f]*\w).*shell[\t \x1f]*=[\t \x1f]*True|(os\.system|os\.popen)\([\t \x1f]*(f['"]|\w+[\t \x1f]*\+)"#,
                ),
                PY_EXTS,
                "major",
            ),
            ("py.pickle-load", compile(r"\bpickle\.loads?\("), PY_EXTS, "major"),
            // Two-step in `yaml_unsafe`: the Python negative look-ahead cannot be expressed here.
            ("py.yaml-unsafe-load", compile(r"\byaml\.load\("), PY_EXTS, "major"),
            (
                "js.eval",
                compile(r#"\beval\([\t \x1f]*[^'")\t \x1f]|new Function\("#),
                JS_EXTS,
                "major",
            ),
            (
                "js.inner-html",
                compile(r"\.innerHTML[\t \x1f]*=|dangerouslySetInnerHTML[\t \x1f]*="),
                JS_EXTS,
                "major",
            ),
            (
                "sql.string-build",
                compile(
                    r#"(?i)(f['"][^'"]*\b(select|insert|update|delete)\b[^'"]*\{|['"][\t \x1f]*\b(select|insert|update|delete)\b[^'"]*['"][\t \x1f]*(\+|%|\|\|)[\t \x1f]*\w|\.(execute|query|raw)\([\t \x1f]*(f['"]|`[^`]*\$\{|['"][^'"]*['"][\t \x1f]*(\+|%)))"#,
                ),
                CODE_EXTS,
                "major",
            ),
        ],
        yaml_call: compile(r"\byaml\.load\("),
        yaml_loader: compile(r"Loader[\t \x1f]*="),
        iac: vec![
            ("iac.open-ingress", compile(r"0\.0\.0\.0/0|::/0"), "major"),
            (
                "iac.privileged",
                compile(r"privileged[\t \x1f]*[:=][\t \x1f]*true"),
                "major",
            ),
            (
                "iac.host-network",
                compile(r"host(Network|PID|IPC)[\t \x1f]*[:=][\t \x1f]*true"),
                "major",
            ),
            (
                "iac.priv-escalation",
                compile(
                    r"allowPrivilegeEscalation[\t \x1f]*:[\t \x1f]*true|runAsUser[\t \x1f]*:[\t \x1f]*0\b",
                ),
                "minor",
            ),
        ],
        comment: compile(r"^[\t \x1f]*(#|//|/\*|\*|--)"),
    }
    });
    &PATTERNS
}

/// `py.yaml-unsafe-load`: `\byaml\.load\((?![^)]*Loader\s*=)` matches when some `yaml.load(` occurrence has no
/// `Loader =` before the next `)`. Every occurrence is tried, as Python's `search` does.
fn yaml_unsafe(patterns: &Patterns, line: &str) -> bool {
    patterns.yaml_call.find_iter(line).any(|found| {
        let rest = &line[found.end()..];
        let before_close = rest.find(')').map_or(rest, |index| &rest[..index]);
        !patterns.yaml_loader.is_match(before_close)
    })
}

#[derive(Default)]
struct Scan {
    findings: Vec<Finding>,
    /// `seen` of `scan_files`: raw hits per kind, before the allow list.
    seen: [i64; 3],
}

impl Scan {
    fn add(
        &mut self,
        kind: &str,
        (rule, severity): (&str, &str),
        summary: &str,
        loc: &str,
        evidence: String,
        cwe: &str,
    ) {
        let slot = KINDS.iter().position(|item| *item == kind).unwrap_or(0);
        self.seen[slot] += 1;
        self.findings.push(Finding {
            id: fid(&[kind, rule, loc]),
            severity: severity.into(),
            kind: kind.into(),
            summary: format!("{rule}: {summary}"),
            evidence,
            ac_ref: Some(cwe.into()),
            owner: Some("A05".into()),
            location: Some(loc.into()),
            justification: None,
        });
    }
}

fn is_alpha(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_alphabetic())
}

fn scan_line(patterns: &Patterns, scan: &mut Scan, ext: &str, rel: &str, no: usize, line: &str) {
    let loc = format!("{rel}:{no}");
    patterns.secrets.iter().for_each(|(name, regex)| {
        let Some(captures) = regex.captures(line) else {
            return;
        };
        let val = if *name == "generic-credential" || *name == "aws-secret-key" {
            captures.get(captures.len() - 1).map_or("", |m| m.as_str())
        } else {
            captures.get(0).map_or("", |m| m.as_str())
        };
        // The placeholder test runs on the captured value. A placeholder word elsewhere on the line, such as a
        // comment that says `example`, does not make a real token a placeholder.
        if patterns.placeholder.is_match(val) {
            return;
        }
        if *name == "generic-credential" && (entropy(val) < 3.2 || is_alpha(val)) {
            return;
        }
        scan.add(
            "secrets",
            (name, "critical"),
            "credential material committed (value redacted)",
            &loc,
            format!("value not recorded ({} chars)", val.chars().count()),
            "CWE-798",
        );
    });
    if CODE_EXTS.contains(&ext) && !patterns.comment.is_match(line) {
        let applicable = patterns
            .sast
            .iter()
            .filter(|(_, _, exts, _)| exts.contains(&ext));
        applicable.for_each(|(name, regex, _, severity)| {
            let hit = if *name == "py.yaml-unsafe-load" {
                yaml_unsafe(patterns, line)
            } else {
                regex.is_match(line)
            };
            if !hit {
                return;
            }
            let mut severity = *severity;
            if *name == "sql.string-build" && (line.contains('?') || line.contains("%s")) {
                severity = "minor";
            }
            let cwe = match *name {
                "sql.string-build" => "CWE-89",
                "js.inner-html" => "CWE-79",
                "py.pickle-load" | "py.yaml-unsafe-load" => "CWE-502",
                _ => "CWE-94",
            };
            scan.add(
                "sast",
                (name, severity),
                "dangerous pattern",
                &loc,
                py_strip(line).chars().take(160).collect(),
                cwe,
            );
        });
    }
    if IAC_EXTS.contains(&ext) && !patterns.comment.is_match(line) {
        let hits = patterns
            .iac
            .iter()
            .filter(|(_, regex, _)| regex.is_match(line));
        hits.for_each(|(name, _, severity)| {
            scan.add(
                "iac",
                (name, severity),
                "insecure infrastructure setting",
                &loc,
                py_strip(line).chars().take(160).collect(),
                "CWE-284",
            );
        });
    }
}

/// One directory listing as `scandir` returns it: entry name and whether it is a real directory (not a symlink).
/// `Ok(None)` when the directory cannot be opened, which Python's walk and selector skip silently.
fn list_dir(dir: &Path) -> Result<Option<Vec<(OsString, bool)>>, SeamError> {
    let Ok(read) = fs::read_dir(dir) else {
        return Ok(None);
    };
    read.map(|entry| {
        let entry =
            entry.map_err(|_| decline("a directory entry could not be read; Python answers"))?;
        let is_dir = entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false);
        Ok((entry.file_name(), is_dir))
    })
    .collect::<Result<_, _>>()
    .map(Some)
}

fn is_skip_name(name: &std::ffi::OsStr) -> bool {
    name.to_str().is_some_and(|text| SKIP_DIRS.contains(&text))
}

/// The emission order of `root.rglob("*")` on CPython 3.12.
///
/// `_iterate_directories` yields the root, then the child directories of each directory `Path.walk()` yields, in walk
/// order. The wildcard selector lists each of those starting points in `scandir` order. Walk order is a stack DFS that
/// pushes children reversed. Directories named in [`SKIP_DIRS`] are not descended: every path under them is filtered.
fn walk_order(root: &Path) -> Result<Vec<PathBuf>, SeamError> {
    let mut out = Vec::new();
    if !root.is_dir() {
        return Ok(out);
    }
    if let Some(entries) = list_dir(root)? {
        out.extend(entries.iter().map(|(name, _)| root.join(name)));
    }
    let mut stack = vec![root.to_path_buf()];
    gsd_continuum::try_unfold(|| -> Result<ControlFlow<()>, SeamError> {
        let Some(dir) = stack.pop() else {
            return Ok(ControlFlow::Break(()));
        };
        let Some(entries) = list_dir(&dir)? else {
            return Ok(ControlFlow::Continue(()));
        };
        let children: Vec<PathBuf> = entries
            .into_iter()
            .filter(|(name, is_dir)| *is_dir && !is_skip_name(name))
            .map(|(name, _)| dir.join(name))
            .collect();
        children
            .iter()
            .try_for_each(|child| -> Result<(), SeamError> {
                if let Some(entries) = list_dir(child)? {
                    out.extend(entries.iter().map(|(name, _)| child.join(name)));
                }
                Ok(())
            })?;
        stack.extend(children.into_iter().rev());
        Ok(ControlFlow::Continue(()))
    })?;
    Ok(out)
}

/// True when the first [`PREFIX_BYTES`] of a file are not UTF-8 with an error that is not an incomplete sequence at the
/// prefix end, which the prefix may have cut. A prefix that cannot be read proves nothing, so the file is not binary.
fn binary_prefix(path: &Path) -> bool {
    let mut prefix = Vec::new();
    let read =
        fs::File::open(path).and_then(|file| file.take(PREFIX_BYTES).read_to_end(&mut prefix));
    read.is_ok()
        && matches!(std::str::from_utf8(&prefix), Err(error) if error.error_len().is_some())
}

/// `scan_files`: the secrets, SAST and IAC findings of every scanned file, in Python's order.
fn scan(root: &Path) -> Result<Scan, SeamError> {
    let mut scan = Scan::default();
    let patterns = patterns();
    walk_order(root)?
        .into_iter()
        .try_for_each(|path| -> Result<(), SeamError> {
            let Ok(meta) = fs::metadata(&path) else {
                return Ok(());
            };
            if !meta.is_file() {
                return Ok(());
            }
            let resolved = fs::canonicalize(&path)
                .map_err(|_| decline("a path could not be resolved; Python answers"))?;
            if resolved.file_name().and_then(|name| name.to_str()) == Some("sec_gate.py") {
                return Err(decline(
                    "a file named sec_gate.py may be the script itself; Python answers",
                ));
            }
            let relative = path
                .strip_prefix(root)
                .map_err(|_| decline("a scanned path is outside the root; Python answers"))?;
            // `iter_files` tests the parts below the root only.
            if relative
                .components()
                .any(|part| matches!(part, Component::Normal(name) if is_skip_name(name)))
            {
                return Ok(());
            }
            let parts = relative
                .components()
                .map(|part| {
                    let Component::Normal(name) = part else {
                        return Err(decline("an unexpected path component; Python answers"));
                    };
                    name.to_str()
                        .ok_or_else(|| decline("a file name is not UTF-8; Python answers"))
                })
                .collect::<Result<Vec<_>, _>>()?;
            let rel = parts.join("/");
            let name = parts.last().copied().unwrap_or("");
            let ext = py_suffix(name);
            let text_file = CODE_EXTS.contains(&ext)
                || IAC_EXTS.contains(&ext)
                || CONFIG_EXTS.contains(&ext)
                || name.starts_with(".env");
            // An oversized binary is not in-scope text; only oversized text is scan-incomplete (AGENTS.md doctrine).
            if !text_file && binary_prefix(&path) {
                return Ok(());
            }
            // An in-scope input over the cap is not read. It is one major `scan-incomplete` finding (AGENTS.md).
            if meta.len() > MAX_SCAN_BYTES {
                let mut finding = Finding::plain(
                fid(&["secrets", "scan-incomplete", rel.as_str()]),
                "major",
                "secrets",
                format!(
                    "scan-incomplete: scan incomplete, status is fail until every in-scope input is analysed: {rel} is {} bytes, over the {MAX_SCAN_BYTES}-byte scan cap",
                    meta.len()
                ),
                format!("{} bytes exceeds the {MAX_SCAN_BYTES}-byte scan cap; not analysed", meta.len()),
            );
                finding.location = Some(rel.clone());
                scan.findings.push(finding);
                return Ok(());
            }
            let bytes = fs::read(&path)
                .map_err(|_| decline("a scanned file could not be read; Python answers"))?;
            let Some(text) = std::str::from_utf8(&bytes)
                .ok()
                .filter(|text| text.is_ascii())
            else {
                return Err(decline(
                    "a scanned file holds non-ASCII or undecodable text; Python answers",
                ));
            };
            let translated = text.replace("\r\n", "\n").replace('\r', "\n");
            py_splitlines(&translated)
                .into_iter()
                .enumerate()
                .for_each(|(index, line)| {
                    scan_line(patterns, &mut scan, ext, &rel, index + 1, line);
                });
            Ok(())
        })?;
    Ok(scan)
}

/// `shutil.which`: some PATH entry holds a non-directory with an execute bit. Python's `os.access` check is the
/// real-uid form of the same test: a positive here is confirmed by the spawn, and a spawn that fails declines.
fn which(binary: &str) -> Result<bool, SeamError> {
    let path = std::env::var_os("PATH")
        .filter(|value| !value.is_empty())
        .ok_or_else(|| decline("PATH is unset or empty; Python answers"))?;
    let path = path
        .to_str()
        .ok_or_else(|| decline("PATH is not UTF-8; Python answers"))?;
    Ok(path
        .split(':')
        .any(|dir| is_executable_candidate(&Path::new(dir).join(binary))))
}

/// `manifest` glob match of `dep_audit`: a literal name must exist (`Path.exists`, following links); a name with one
/// `*` matches any entry of the root by fnmatch.
fn manifest_present(root: &Path, glob: &str) -> bool {
    match glob.split_once('*') {
        None => root.join(glob).exists(),
        Some((prefix, suffix)) => list_dir(root).ok().flatten().is_some_and(|entries| {
            entries.iter().any(|(name, _)| {
                name.to_str().is_some_and(|text| {
                    text.len() >= prefix.len() + suffix.len()
                        && text.starts_with(prefix)
                        && text.ends_with(suffix)
                })
            })
        }),
    }
}

enum AuditRun {
    Done {
        code: Option<i32>,
        stdout: Vec<u8>,
        stderr: Vec<u8>,
    },
    TimedOut,
}

/// Grace for the pipes to reach EOF once a direct child exits 0 and its process group is killed.
const PIPE_GRACE: Duration = Duration::from_secs(1);

/// `subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=t)`: inherited environment and stdin, both
/// pipes read while the child runs, and a direct-child kill at the deadline. The child leads its own process group.
/// When it exits 0 before the deadline, the group is killed, so a daemon it left behind cannot hold the pipes; the
/// pipes then get [`PIPE_GRACE`] to reach EOF, and the output read so far is kept.
fn run_audit<S: AsRef<std::ffi::OsStr>>(
    argv: &[S],
    cwd: &Path,
    timeout: u64,
) -> Result<AuditRun, SeamError> {
    let mut child = Command::new(&argv[0])
        .args(&argv[1..])
        .current_dir(cwd)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null())
        .process_group(0)
        .spawn()
        .map_err(|_| decline("an audit tool could not be started; Python answers"))?;
    let out_pipe = child
        .stdout
        .take()
        .ok_or_else(|| decline("no stdout pipe"))?;
    let err_pipe = child
        .stderr
        .take()
        .ok_or_else(|| decline("no stderr pipe"))?;
    let (out_sink, out_reader) = drain_pipe(out_pipe);
    let (err_sink, err_reader) = drain_pipe(err_pipe);
    let deadline = Instant::now() + Duration::from_secs(timeout);
    let mut status = None;
    let mut grace_until = None;
    // Breaks with `true` when the deadline passed, `false` when the tool finished.
    let timed_out = gsd_continuum::try_unfold(|| -> Result<ControlFlow<bool>, SeamError> {
        if status.is_none() {
            status = child
                .try_wait()
                .map_err(|_| decline("an audit tool could not be waited; Python answers"))?;
            // A tool that exits 0 before the deadline may leave a daemon holding the pipes: the group is killed.
            if status.is_some_and(|value| value.code() == Some(0)) && Instant::now() < deadline {
                kill_group(child.id());
                grace_until = Some(Instant::now() + PIPE_GRACE);
            }
        }
        let pipes_done = out_reader.is_finished() && err_reader.is_finished();
        let grace_over = grace_until.is_some_and(|until| Instant::now() >= until);
        if status.is_some() && (pipes_done || grace_over) {
            return Ok(ControlFlow::Break(false));
        }
        // A tool that exited 0 has its grace running instead of the deadline.
        if grace_until.is_none() && Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            // The reader threads are left to finish on their own, as Python leaves a grandchild's open pipe.
            return Ok(ControlFlow::Break(true));
        }
        std::thread::sleep(Duration::from_millis(5));
        Ok(ControlFlow::Continue(()))
    })?;
    if timed_out {
        return Ok(AuditRun::TimedOut);
    }
    Ok(AuditRun::Done {
        code: status.and_then(|value| value.code()),
        stdout: take_bytes(&out_sink),
        stderr: take_bytes(&err_sink),
    })
}

/// Reads a pipe to its end on a thread. The bytes read so far stay in the shared buffer, so a read cut short by the
/// grace keeps what it captured.
fn drain_pipe<R: Read + Send + 'static>(
    mut pipe: R,
) -> (Arc<Mutex<Vec<u8>>>, std::thread::JoinHandle<()>) {
    let sink = Arc::new(Mutex::new(Vec::new()));
    let writer = Arc::clone(&sink);
    let reader = std::thread::spawn(move || {
        let mut chunk = [0u8; 8192];
        gsd_continuum::unfold(|| {
            match pipe.read(&mut chunk) {
                Ok(0) => return Some(()),
                Ok(read) => writer
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .extend_from_slice(&chunk[..read]),
                Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
                Err(_) => return Some(()),
            }
            None
        });
    });
    (sink, reader)
}

fn take_bytes(sink: &Mutex<Vec<u8>>) -> Vec<u8> {
    sink.lock().unwrap_or_else(PoisonError::into_inner).clone()
}

/// Kills the process group led by `leader`, the audit tool spawned with `process_group(0)`. An empty group is not an
/// error.
fn kill_group(leader: u32) {
    if let Some(group) = i32::try_from(leader)
        .ok()
        .and_then(rustix::process::Pid::from_raw)
    {
        let _ = rustix::process::kill_process_group(group, rustix::process::Signal::KILL);
    }
}

/// `json.loads` branches of `dep_audit`, read with the shapes the Python branches accept. Any other shape is an
/// exception in Python (uncaught, exit 2), so it declines here.
fn audit_outcome(
    name: &str,
    out: &str,
    nonzero: bool,
) -> Result<(&'static str, Vec<Finding>), SeamError> {
    let stripped = py_strip(out);
    let data: Option<Value> = if stripped.starts_with('{') || stripped.starts_with('[') {
        match serde_json::from_str::<Value>(out) {
            Ok(value) => Some(value),
            // Both parsers reject the text: `data` is None, as Python's JSONDecodeError makes it.
            Err(_) if python_json_rejects(out) => None,
            Err(_) => {
                return Err(decline(
                    "the audit output may be JSON Python accepts; Python answers",
                ))
            }
        }
    } else {
        None
    };
    let data_truthy = match &data {
        Some(Value::Object(map)) => !map.is_empty(),
        Some(Value::Array(items)) => !items.is_empty(),
        _ => false,
    };
    let mut crit: i64 = 0;
    let mut high: i64 = 0;
    let mut other: i64 = 0;
    let mut kev: i64 = 0;
    if name == "npm-audit" && data_truthy {
        let top = object_of(data.as_ref())?;
        let metadata = object_or_empty(top.get("metadata"))?;
        let vulnerabilities = object_or_empty(metadata.get("vulnerabilities"))?;
        crit = int_field(vulnerabilities, "critical")?;
        high = int_field(vulnerabilities, "high")?;
        other = int_field(vulnerabilities, "moderate")?
            .checked_add(int_field(vulnerabilities, "low")?)
            .ok_or_else(|| decline("an audit count overflows; Python answers"))?;
    } else if name == "pip-audit" && data_truthy {
        let items = match data.as_ref() {
            Some(Value::Object(top)) => match top.get("dependencies") {
                Some(Value::Array(items)) => items,
                _ => {
                    return Err(decline(
                        "pip-audit output has no dependency list; Python answers",
                    ))
                }
            },
            Some(Value::Array(items)) => items,
            _ => {
                return Err(decline(
                    "pip-audit output has an unexpected shape; Python answers",
                ))
            }
        };
        items
            .iter()
            .try_for_each(|dependency| -> Result<(), SeamError> {
                let Value::Object(dependency) = dependency else {
                    return Err(decline(
                        "a pip-audit dependency is not an object; Python answers",
                    ));
                };
                let vulns = match dependency.get("vulns") {
                    None => &[][..],
                    Some(Value::Array(vulns)) => vulns.as_slice(),
                    Some(_) => {
                        return Err(decline("pip-audit vulns is not a list; Python answers"))
                    }
                };
                high += vulns.len() as i64;
                kev += vulns.iter().filter(|vuln| has_kev_word(vuln)).count() as i64;
                Ok(())
            })?;
    } else if name == "cargo-audit" && data_truthy {
        let top = object_of(data.as_ref())?;
        let vulnerabilities = object_or_empty(top.get("vulnerabilities"))?;
        crit = int_field(vulnerabilities, "count")?;
    } else if name == "govulncheck" {
        (high, other) = govulncheck_counts(out)?;
    }
    if nonzero && crit == 0 && high == 0 && other == 0 {
        // A failed audit with no counted vulnerability did not complete, even when its output parsed.
        high = 1;
    }
    let state = if crit != 0 || high != 0 || other != 0 {
        "fail"
    } else {
        "pass"
    };
    let evidence = tail(out, 600);
    let mut findings = Vec::new();
    if kev != 0 || crit != 0 {
        let (severity, suffix) = if kev != 0 {
            ("blocker", " / KEV-listed")
        } else {
            ("critical", "")
        };
        findings.push(Finding {
            evidence,
            ..Finding::plain(
                fid(&["deps", name, "critical"]),
                severity,
                "deps",
                format!("{name}: {crit} critical{suffix} vulnerabilities"),
                String::new(),
            )
        });
    } else if high != 0 {
        findings.push(Finding::plain(
            fid(&["deps", name, "high"]),
            "major",
            "deps",
            format!("{name}: {high} high vulnerabilities"),
            evidence,
        ));
    } else if other != 0 {
        findings.push(Finding::plain(
            fid(&["deps", name, "other"]),
            "minor",
            "deps",
            format!("{name}: {other} moderate/low advisories"),
            evidence,
        ));
    }
    Ok((state, findings))
}

/// `_govulncheck_counts`: the (called, uncalled) distinct vulnerabilities of a `govulncheck -json` object stream. Text
/// that is not a stream serde proves declines, and Python answers.
fn govulncheck_counts(out: &str) -> Result<(i64, i64), SeamError> {
    let mut seen = BTreeSet::new();
    let mut called = BTreeSet::new();
    serde_json::Deserializer::from_str(out)
        .into_iter::<Value>()
        .try_for_each(|message| -> Result<(), SeamError> {
            let message = message.map_err(|_| {
                decline("govulncheck output is not a JSON stream this route proves; Python answers")
            })?;
            let Some(Value::Object(finding)) = message.get("finding") else {
                return Ok(());
            };
            let Some(Value::String(osv)) = finding.get("osv") else {
                return Err(decline(
                    "a govulncheck finding has no osv id; Python answers",
                ));
            };
            seen.insert(osv.clone());
            if finding
                .get("trace")
                .and_then(|trace| trace.get(0))
                .and_then(|frame| frame.get("function"))
                .is_some_and(truthy)
            {
                called.insert(osv.clone());
            }
            Ok(())
        })?;
    Ok((called.len() as i64, (seen.len() - called.len()) as i64))
}

/// `_audit_commands`: `pip-audit` is pointed at the root's `requirements*.txt`; the other tools run as listed. A
/// `pyproject.toml` declines.
fn audit_argv(name: &str, root: &Path, argv: &[&str]) -> Result<Vec<String>, SeamError> {
    let mut out: Vec<String> = argv.iter().map(|arg| (*arg).to_string()).collect();
    if name != "pip-audit" {
        return Ok(out);
    }
    if root.join("pyproject.toml").exists() {
        return Err(decline("pyproject.toml needs a TOML read; Python answers"));
    }
    let mut requirements = list_dir(root)?
        .unwrap_or_default()
        .into_iter()
        .filter_map(|(entry, _)| {
            let Ok(entry) = entry.into_string() else {
                return Some(Err(decline("a file name is not UTF-8; Python answers")));
            };
            if !(entry.starts_with("requirements") && entry.ends_with(".txt")) {
                return None;
            }
            // The timeout text quotes each argument as Python's `repr` does: only plain names are reproduced.
            if !entry
                .bytes()
                .all(|b| b.is_ascii_graphic() && b != b'\'' && b != b'\\')
            {
                return Some(Err(decline(
                    "an unusual requirements file name; Python answers",
                )));
            }
            Some(Ok(entry))
        })
        .collect::<Result<Vec<_>, SeamError>>()?;
    requirements.sort();
    out.extend(
        requirements
            .into_iter()
            .flat_map(|requirement| ["-r".to_string(), requirement]),
    );
    Ok(out)
}

/// True when Python's `json.loads` also rejects text serde_json rejects. The text must hold none of the forms Python
/// accepts that serde does not: `NaN`, `Infinity`, escapes (lone surrogates), a number with an exponent (overflow to
/// `inf`), or nesting past serde's limit. Otherwise a serde failure is a Python failure too.
fn python_json_rejects(text: &str) -> bool {
    let exponent = text
        .as_bytes()
        .windows(2)
        .any(|pair| pair[0].is_ascii_digit() && matches!(pair[1], b'e' | b'E'));
    let nesting = text
        .bytes()
        .filter(|byte| matches!(byte, b'[' | b'{'))
        .count();
    !(text.contains("NaN")
        || text.contains("Infinity")
        || text.contains('\\')
        || exponent
        || nesting > 100)
}

fn tail(text: &str, chars: usize) -> String {
    let count = text.chars().count();
    text.chars().skip(count.saturating_sub(chars)).collect()
}

/// `dumps(vuln).lower()` contains `kev` or `exploited`. For ASCII input every such match lies inside one key or string
/// of the value, because the JSON escapes never complete one of those words.
fn has_kev_word(value: &Value) -> bool {
    let word = |text: &str| {
        let lower = text.to_ascii_lowercase();
        lower.contains("kev") || lower.contains("exploited")
    };
    match value {
        Value::String(text) => word(text),
        Value::Array(items) => items.iter().any(has_kev_word),
        Value::Object(map) => map
            .iter()
            .any(|(key, item)| word(key) || has_kev_word(item)),
        _ => false,
    }
}

fn object_of(value: Option<&Value>) -> Result<&serde_json::Map<String, Value>, SeamError> {
    match value {
        Some(Value::Object(map)) => Ok(map),
        _ => Err(decline(
            "an audit document is not an object; Python answers",
        )),
    }
}

fn object_or_empty(value: Option<&Value>) -> Result<&serde_json::Map<String, Value>, SeamError> {
    static EMPTY: LazyLock<serde_json::Map<String, Value>> = LazyLock::new(serde_json::Map::new);
    match value {
        None => Ok(&EMPTY),
        Some(Value::Object(map)) => Ok(map),
        Some(_) => Err(decline("an audit field is not an object; Python answers")),
    }
}

fn int_field(map: &serde_json::Map<String, Value>, key: &str) -> Result<i64, SeamError> {
    match map.get(key) {
        None => Ok(0),
        Some(Value::Number(number)) => number
            .as_i64()
            .ok_or_else(|| decline("an audit count is not an integer; Python answers")),
        Some(_) => Err(decline("an audit count is not a number; Python answers")),
    }
}

type DependencyAuditResults = (Vec<(String, String)>, Vec<Finding>);

/// `dep_audit`: one audit per manifest that exists. Returns the `runs` entries and the findings in Python's order.
fn dep_audits(root: &Path, timeout: u64) -> Result<DependencyAuditResults, SeamError> {
    let mut runs = Vec::new();
    let mut findings = Vec::new();
    AUDITS
        .into_iter()
        .try_for_each(|(name, globs, binary, argv)| -> Result<(), SeamError> {
            if !globs.iter().any(|glob| manifest_present(root, glob)) {
                return Ok(());
            }
            let argv = audit_argv(name, root, argv)?;
            if !which(binary)? {
                runs.push((name.to_string(), "skipped:tool-missing".to_string()));
                return Ok(());
            }
            match run_audit(&argv, root, timeout)? {
                AuditRun::TimedOut => {
                    runs.push((name.to_string(), "fail".to_string()));
                    let repr = format!(
                        "[{}]",
                        argv.iter()
                            .map(|arg| format!("'{arg}'"))
                            .collect::<Vec<_>>()
                            .join(", ")
                    );
                    findings.push(Finding::plain(
                    fid(&["deps", name, "run"]),
                    "major",
                    "deps",
                    format!(
                        "{name} did not complete: Command '{repr}' timed out after {timeout} seconds"
                    ),
                    String::new(),
                ));
                }
                AuditRun::Done {
                    code,
                    stdout,
                    stderr,
                } => {
                    let out = String::from_utf8(stdout)
                        .map_err(|_| decline("audit output is not UTF-8; Python answers"))?;
                    if !out.is_ascii() || out.contains('\r') {
                        return Err(decline(
                            "audit output is outside ASCII or has a carriage return; Python answers",
                        ));
                    }
                    if !stderr.is_ascii() {
                        return Err(decline("audit stderr is not ASCII; Python answers"));
                    }
                    let (state, found) = audit_outcome(name, &out, code != Some(0))?;
                    runs.push((name.to_string(), state.to_string()));
                    findings.extend(found);
                }
            }
            Ok(())
        })?;
    Ok((runs, findings))
}

fn today_utc() -> (i64, u32, u32) {
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0);
    civil_from_days(seconds.div_euclid(86_400))
}

/// Howard Hinnant's `civil_from_days`: the proleptic Gregorian date of a day count since 1970-01-01.
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = (if mp < 10 { mp + 3 } else { mp - 9 }) as u32;
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

/// `time.strptime(text, "%Y-%m-%d")` for the strict form only: four, two and two ASCII digits, a real date, year 1 or
/// later. Anything else declines, because Python's `%m` and `%d` also take one digit and a leading space.
fn parse_iso_date(text: &str) -> Option<(i64, u32, u32)> {
    let bytes = text.as_bytes();
    if bytes.len() != 10 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let digits = |range: std::ops::Range<usize>| -> Option<u32> {
        let slice = &bytes[range];
        if slice.iter().all(u8::is_ascii_digit) {
            std::str::from_utf8(slice).ok()?.parse().ok()
        } else {
            None
        }
    };
    let year = i64::from(digits(0..4)?);
    let month = digits(5..7)?;
    let day = digits(8..10)?;
    if year < 1 || !(1..=12).contains(&month) {
        return None;
    }
    let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
    let days = match month {
        2 if leap => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    };
    (1..=days).contains(&day).then_some((year, month, day))
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|value| value != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

fn read_json(path: &str, what: &str) -> Result<Value, SeamError> {
    let bytes = fs::read(path)
        .map_err(|_| decline(&format!("{what} could not be read; Python answers")))?;
    let text = std::str::from_utf8(&bytes)
        .map_err(|_| decline(&format!("{what} is not UTF-8; Python answers")))?;
    if !text.is_ascii() {
        return Err(decline(&format!("{what} is outside ASCII; Python answers")));
    }
    serde_json::from_str(text).map_err(|_| {
        decline(&format!(
            "{what} is not JSON this route proves; Python answers"
        ))
    })
}

/// Suppressions and the expired entries (id, expiry text) read from an allow list.
type LoadedAllowList = (HashMap<String, String>, Vec<(String, String)>);

/// `apply_allow_list`: the entries are an array, or an object whose `allow` is one. Expired entries (date not after
/// today, UTC) do not suppress; they are returned with their id and expiry text. An entry without a justification is
/// Python's E-POLICY and declines.
fn load_allow_list(path: &str) -> Result<LoadedAllowList, SeamError> {
    let raw = read_json(path, "the allow list")?;
    let entries: Vec<&Value> = match &raw {
        Value::Array(items) => items.iter().collect(),
        Value::Object(map) => match map.get("allow") {
            Some(Value::Array(items)) => items.iter().collect(),
            None if map.is_empty() => Vec::new(),
            _ => return Err(decline("the allow list has no allow array; Python answers")),
        },
        _ => return Err(decline("the allow list is not a list; Python answers")),
    };
    let today = today_utc();
    let mut allow = HashMap::new();
    let mut expired = Vec::new();
    entries
        .into_iter()
        .try_for_each(|entry| -> Result<(), SeamError> {
            let Value::Object(entry) = entry else {
                return Err(decline(
                    "an allow-list entry is not an object; Python answers",
                ));
            };
            let justification = match entry.get("justification") {
                Some(Value::String(text)) if !text.is_empty() => text.clone(),
                _ => {
                    return Err(decline(
                        "an allow-list entry has no justification; Python answers",
                    ))
                }
            };
            let id = match entry.get("id") {
                Some(Value::String(text)) => text.clone(),
                _ => return Err(decline("an allow-list id is not a string; Python answers")),
            };
            if let Some(expires) = entry.get("expires").filter(|value| truthy(value)) {
                let Value::String(text) = expires else {
                    return Err(decline(
                        "an allow-list expiry is not a string; Python answers",
                    ));
                };
                let date = parse_iso_date(text).ok_or_else(|| {
                    decline("an allow-list expiry is not a valid date; Python answers")
                })?;
                if date <= today {
                    expired.push((id, text.clone()));
                    return Ok(());
                }
            }
            allow.insert(id, justification);
            Ok(())
        })?;
    Ok((allow, expired))
}

fn apply_allow_list(
    findings: Vec<Finding>,
    path: Option<&str>,
) -> Result<(Vec<Finding>, Vec<Finding>), SeamError> {
    let Some(path) = path.filter(|value| !value.is_empty()) else {
        return Ok((findings, Vec::new()));
    };
    let (allow, expired) = load_allow_list(path)?;
    let mut kept = Vec::new();
    let mut suppressed = Vec::new();
    findings
        .into_iter()
        .for_each(|finding| match allow.get(&finding.id) {
            Some(justification) => suppressed.push(Finding {
                justification: Some(justification.clone()),
                ..finding
            }),
            None => kept.push(finding),
        });
    // P4-26: an expired suppression no longer applies; the info finding names the entry that lapsed
    kept.extend(expired.iter().map(|(id, expires)| {
        Finding::plain(
            fid(&["allow-list", "expired", id.as_str()]),
            "info",
            "allow-list",
            format!(
                "allow-list entry {id} expired on {expires}; its suppression no longer applies"
            ),
            String::new(),
        )
    }));
    Ok((kept, suppressed))
}

/// `load_per_target` with prefix `SF` and owner `A10`. The object must hold at most one target, so the key order that
/// Python keeps and `serde_json` does not is never observed.
fn load_per_target(
    path: Option<&str>,
    offset: usize,
) -> Result<Vec<(String, Vec<Finding>)>, SeamError> {
    let Some(path) = path.filter(|value| !value.is_empty()) else {
        return Ok(Vec::new());
    };
    let Value::Object(map) = read_json(path, "the per-target findings")? else {
        return Err(decline(
            "the per-target findings are not an object; Python answers",
        ));
    };
    if map.len() > 1 {
        return Err(decline(
            "per-target findings name more than one target; Python answers",
        ));
    }
    // At most one target (checked above), so each list is numbered from `offset`.
    map.into_iter()
        .map(|(target, items)| {
            let Value::Array(items) = items else {
                return Err(decline("a per-target value is not a list; Python answers"));
            };
            let parsed = items
                .iter()
                .zip(offset + 1..)
                .map(|(item, index)| agent_finding(item, index))
                .collect::<Result<Vec<_>, _>>()?;
            Ok((target, parsed))
        })
        .collect()
}

/// `agent_finding` with prefix `SF` and owner `A10`.
fn agent_finding(item: &Value, index: usize) -> Result<Finding, SeamError> {
    let Value::Object(item) = item else {
        return Err(decline(
            "a per-target finding is not an object; Python answers",
        ));
    };
    let severity = match item.get("severity") {
        None => "minor".to_string(),
        Some(Value::String(text)) if SEVERITIES.contains(&text.as_str()) => text.clone(),
        _ => {
            return Err(decline(
                "a per-target severity is not valid; Python answers",
            ))
        }
    };
    let id = match item.get("id") {
        None | Some(Value::Null) | Some(Value::Bool(false)) => format!("SF-{index:03}"),
        Some(Value::Number(number)) if number.as_f64() == Some(0.0) => format!("SF-{index:03}"),
        Some(Value::String(text)) if text.is_empty() => format!("SF-{index:03}"),
        Some(Value::String(text)) => text.clone(),
        _ => return Err(decline("a per-target id is not a string; Python answers")),
    };
    let text_field = |key: &str, default: &str| -> Result<String, SeamError> {
        match item.get(key) {
            None => Ok(default.to_string()),
            Some(Value::String(text)) => Ok(text.clone()),
            Some(_) => Err(decline(
                "a per-target field is not a string; Python answers",
            )),
        }
    };
    let optional_field = |key: &str| -> Result<Option<String>, SeamError> {
        match item.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(text)) => Ok(Some(text.clone())),
            Some(_) => Err(decline(
                "a per-target field is not a string; Python answers",
            )),
        }
    };
    let owner = match item.get("owner_suggestion") {
        None => Some("A10".to_string()),
        Some(Value::Null) => None,
        Some(Value::String(text)) => Some(text.clone()),
        Some(_) => {
            return Err(decline(
                "a per-target owner is not a string; Python answers",
            ))
        }
    };
    Ok(Finding {
        id,
        severity,
        kind: text_field("kind", "semantic")?,
        summary: text_field("summary", "")?,
        evidence: text_field("evidence", "")?,
        ac_ref: optional_field("ac_ref")?,
        owner,
        location: optional_field("location")?,
        justification: None,
    })
}

fn obj_str<'a>(value: &'a Json, key: &str) -> Option<&'a str> {
    let Json::Obj(fields) = value else {
        return None;
    };
    fields
        .iter()
        .find(|(name, _)| name == key)
        .and_then(|(_, value)| match value {
            Json::Str(text) => Some(text.as_str()),
            _ => None,
        })
}

/// `{'name': 'state', ...}`: Python's repr of the runs dict, whose values carry no quote characters.
fn py_dict_repr(runs: &[(String, String)]) -> String {
    let items: Vec<String> = runs
        .iter()
        .map(|(name, state)| format!("'{name}': '{state}'"))
        .collect();
    format!("{{{}}}", items.join(", "))
}

fn verdict_of(envelope: &Json, recorded: &[(String, Json)]) -> String {
    let fail = std::iter::once(envelope)
        .chain(recorded.iter().map(|(_, env)| env))
        .any(|env| {
            let Json::Obj(fields) = env else {
                return false;
            };
            fields
                .iter()
                .find(|(name, _)| name == "payload")
                .is_some_and(|(_, payload)| obj_str(payload, "verdict") == Some("fail"))
        });
    if fail { "fail" } else { "pass" }.into()
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// The commit condition of `issue_gate`: a store call (`task_id` given) whose plan has no error and writes rows. The no-task
/// path derives the plan without a store and commits nothing, so its writes are not recorded.
fn committed(request: &GateIssueRequest, plan: &gsd_taskwriter::GatePlan) -> bool {
    request.task_id.is_some() && plan.error.is_none() && !plan.writes.is_empty()
}

/// Writes the verdict file and its directory. A failure after a commit is final: the verdict is recorded and must not be
/// recorded again. Otherwise nothing was committed and the failure is not_started, so Python answers.
fn write_plan_file(
    swarm: &Path,
    plan: &gsd_taskwriter::GatePlan,
    committed: bool,
) -> Result<(), SeamError> {
    let refuse = |reason: &str| {
        if committed {
            after_commit(SeamError::new(
                ErrorCode::Internal,
                format!("the verdict is recorded in the Task Store, but {reason}; the outcome is final and is not run again"),
            ))
        } else {
            before_any_write(SeamError::new(
                ErrorCode::Dep,
                format!("{reason}; Python answers"),
            ))
        }
    };
    if plan.ensure_verdicts_dir {
        fs::create_dir_all(swarm.join("verdicts"))
            .map_err(|_| refuse("the verdicts directory could not be created"))?;
    }
    if let Some(file) = &plan.file {
        fs::write(swarm.join("verdicts").join(&file.name), &file.bytes)
            .map_err(|_| refuse("the verdict file could not be written"))?;
    }
    Ok(())
}

fn reply_of(body: Json, exit_code: i32) -> Reply {
    Reply {
        exit_code,
        stdout: format!("{}\n", to_python_json(&body)),
    }
}

/// Answers one served `sec_gate` call. A [`SeamError`] of `E-DEP` is not-started: the selector runs Python.
pub async fn answer(call: &Invocation) -> Result<Reply, SeamError> {
    let Some(args) = parse(&call.argv) else {
        return Err(decline(
            "sec_gate argv is outside the host grammar; Python answers",
        ));
    };
    // Python takes --task-id and --correlation-id from the environment when the flag is absent: such a call is Python's.
    let env_set = |key: &str| {
        env_value(&call.env, key).is_some()
            || std::env::var(key).is_ok_and(|value| !value.is_empty())
    };
    if (args.task_id.is_none() && env_set("SWARM_TASK_ID"))
        || (args.correlation_id.is_none() && env_set("SWARM_CORRELATION_ID"))
    {
        return Err(decline(
            "a task or correlation id comes from the environment; Python answers",
        ));
    }
    let mut given_ids = args.task_id.iter().chain(&args.correlation_id);
    if given_ids.any(|id| !valid_task_id(id)) {
        return Err(decline("an id fails check_task_id; Python answers"));
    }
    let root = canonical_or(&call.root.join(args.root.as_deref().unwrap_or(".")));
    if !root.is_dir() {
        return Err(decline("the root is not a directory; Python answers"));
    }
    let scanned = scan(&root)?;
    let mut findings = scanned.findings;
    let (mut runs, audit_findings) = dep_audits(&root, args.timeout)?;
    findings.extend(audit_findings);
    if args.strict {
        let skipped = runs
            .iter()
            .filter(|(_, state)| state.starts_with("skipped"));
        findings.extend(skipped.map(|(name, state)| {
            Finding::plain(
                fid(&["deps", name, "missing"]),
                "major",
                "deps",
                format!("{name} unavailable ({state}); fail-closed under --strict"),
                String::new(),
            )
        }));
    }
    let (kept, suppressed) = apply_allow_list(findings, args.allow_list.as_deref())?;
    runs.extend(KINDS.iter().enumerate().map(|(slot, kind)| {
        let blocking = kept.iter().any(|finding| {
            finding.kind == *kind
                && matches!(finding.severity.as_str(), "major" | "critical" | "blocker")
        });
        let state = if blocking {
            "fail"
        } else if scanned.seen[slot] > 0 || *kind != "iac" {
            "pass"
        } else {
            "skipped:no-iac"
        };
        ((*kind).to_string(), state.to_string())
    }));
    let mut listed_ids: Vec<&str> = kept
        .iter()
        .chain(suppressed.iter())
        .map(|finding| finding.id.as_str())
        .collect();
    listed_ids.sort_unstable();
    let listed = format!(
        "[{}]",
        listed_ids
            .iter()
            .map(|id| format!("\"{id}\""))
            .collect::<Vec<_>>()
            .join(", ")
    );
    let digest = format!("sha256:{}", sha256_hex(listed.as_bytes()));
    let own = load_per_target(args.per_target.as_deref(), kept.len())?;
    if !own.is_empty() && args.task_id.is_some() {
        return Err(decline(
            "per-target findings with a task id are checked against the store; Python answers",
        ));
    }
    // Python exits 1 when a blocking finding of any kind is reported, and status `ok` when the verdict passes. The
    // engine's exit contract allows exit 1 only with status `fail`. Without a task id the verdict is derived from the
    // script's findings alone, so a blocking agent finding under a passing script verdict is Python's answer.
    let blocking =
        |finding: &Finding| matches!(finding.severity.as_str(), "major" | "critical" | "blocker");
    if own.iter().any(|(_, items)| items.iter().any(blocking)) && !kept.iter().any(blocking) {
        return Err(decline(
            "a blocking agent finding under a passing script verdict; Python answers",
        ));
    }
    let kept_json: Vec<Json> = kept.iter().map(Finding::to_json).collect();
    let per_target: Vec<(String, Vec<Json>)> = own
        .iter()
        .map(|(target, items)| {
            let mut list = kept_json.clone();
            list.extend(items.iter().map(Finding::to_json));
            (target.clone(), list)
        })
        .collect();
    let runs_fields: Vec<(String, Json)> = runs
        .iter()
        .map(|(name, state)| (name.clone(), jstr(state)))
        .collect();
    let suppressed_json: Vec<Json> = suppressed.iter().map(Finding::to_json).collect();
    let request = GateIssueRequest {
        gate: "security".into(),
        agent_id: "A10@local".into(),
        findings: kept_json.clone(),
        runs: runs_fields,
        expires_s: 86400,
        extra: vec![
            ("scan_digest".into(), jstr(&digest)),
            ("suppressed".into(), Json::Arr(suppressed_json.clone())),
        ],
        simulate: false,
        per_target,
        task_id: args.task_id.clone(),
        correlation_id: args.correlation_id.clone(),
        session: env_value(&call.env, "SWARM_AGENT_SESSION") == Some("1"),
        dryrun_fail: std::env::var("SWARM_DRYRUN_FAIL").unwrap_or_default(),
        now: now_secs(),
    };
    let keys = KeyMaterial::from_env().map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the signing configuration is Python's",
        ))
    })?;
    let mut ids = SystemIds::open().map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the id source could not be opened; Python answers",
        ))
    })?;
    let swarm = resolve_swarm_dir(&root, env_value(&call.env, "SWARM_DIR"));
    let plan = if request.task_id.is_none() {
        derive_gate_issue(&request, &StoreFacts::default(), &keys, &mut ids)
            .map_err(|Decline(reason)| before_any_write(SeamError::new(ErrorCode::Dep, reason)))?
    } else {
        let store = open_for_write(&WriterConfig::new(swarm.join("tasks.db")))
            .await
            .map_err(|error| {
                if error.write_state() == gsd_taskwriter::WriteState::NotStarted {
                    before_any_write(error.to_seam_error())
                } else {
                    error.to_seam_error()
                }
            })?;
        TaskStoreWriter::new(store)
            .issue_gate(&request, &keys, &mut ids)
            .await
            .map_err(|error| {
                if error.write_state() == gsd_taskwriter::WriteState::NotStarted {
                    before_any_write(error.to_seam_error())
                } else {
                    error.to_seam_error()
                }
            })?
    };
    if let Some(error) = &plan.error {
        write_plan_file(&swarm, &plan, committed(&request, &plan))?;
        return Err(error.clone());
    }
    write_plan_file(&swarm, &plan, committed(&request, &plan))?;
    let envelope = plan.envelope.clone().unwrap_or(Json::Obj(vec![]));
    let verdict = verdict_of(&envelope, &plan.recorded);
    let mut reported = kept_json;
    reported.extend(
        own.iter()
            .flat_map(|(_, items)| items.iter().map(Finding::to_json)),
    );
    let major = reported.iter().any(|item| {
        matches!(
            obj_str(item, "severity"),
            Some("major" | "critical" | "blocker")
        )
    });
    let mut recorded_ids: Vec<&str> = plan.recorded.iter().map(|(id, _)| id.as_str()).collect();
    recorded_ids.sort_unstable();
    let summary = format!(
        "security gate {} — {} findings, {} suppressed; runs: {}",
        verdict.to_uppercase(),
        reported.len(),
        suppressed.len(),
        py_dict_repr(&runs)
    );
    let status = if verdict == "pass" { "ok" } else { "fail" };
    let body = Json::Obj(vec![
        (
            "recorded".into(),
            Json::Arr(recorded_ids.into_iter().map(jstr).collect()),
        ),
        ("status".into(), jstr(status)),
        ("verdict".into(), jstr(&verdict)),
        ("findings".into(), Json::Arr(reported)),
        (
            "runs".into(),
            Json::Obj(
                runs.iter()
                    .map(|(name, state)| (name.clone(), jstr(state)))
                    .collect(),
            ),
        ),
        ("suppressed".into(), Json::Arr(suppressed_json)),
        ("scan_digest".into(), jstr(&digest)),
        ("envelope".into(), envelope),
        ("summary".into(), jstr(&summary)),
        ("agent".into(), jstr("A10")),
        ("script".into(), jstr("sec_gate")),
    ]);
    let exit_code = if verdict == "fail" || major { 1 } else { 0 };
    Ok(reply_of(body, exit_code))
}

#[cfg(test)]
mod tests {
    use super::{apply_allow_list, Finding};
    use super::{
        civil_from_days, entropy, fid, has_kev_word, parse_iso_date, patterns, py_splitlines,
        py_strip, py_suffix, scan, sha1_hex, yaml_unsafe, MAX_SCAN_BYTES,
    };
    use super::{committed, write_plan_file};
    use gsd_failure::ErrorCode;
    use gsd_route::{Json, SeamError};
    use gsd_taskwriter::{GateFile, GateIssueRequest, GatePlan, GateWrite};
    use serde_json::json;

    #[test]
    fn sha1_matches_the_standard_vectors() {
        assert_eq!(sha1_hex(b""), "da39a3ee5e6b4b0d3255bfef95601890afd80709");
        assert_eq!(sha1_hex(b"abc"), "a9993e364706816aba3e25717850c26c9cd0d89d");
        assert_eq!(
            sha1_hex(b"The quick brown fox jumps over the lazy dog"),
            "2fd4e1c67a2d28fced849ee1bb76e7391b93eb12"
        );
    }

    #[test]
    fn a_finding_id_is_the_sha1_prefix_of_its_parts() {
        assert_eq!(
            fid(&["deps", "npm-audit", "run"]),
            format!("SEC-{}", &sha1_hex(b"deps|npm-audit|run")[..8])
        );
    }

    #[test]
    fn splitlines_breaks_on_python_separators_only_where_python_does() {
        assert_eq!(py_splitlines("a\n"), vec!["a"]);
        assert_eq!(py_splitlines(""), Vec::<&str>::new());
        assert_eq!(py_splitlines("\n"), vec![""]);
        assert_eq!(
            py_splitlines("a\x0bb\x0cc\x1cd\x1de\x1ef\x1fg"),
            vec!["a", "b", "c", "d", "e", "f\x1fg"]
        );
    }

    #[test]
    fn strip_removes_the_python_whitespace_set() {
        assert_eq!(py_strip("\x1f\t x \x1c"), "x");
    }

    #[test]
    fn suffix_follows_pathlib() {
        assert_eq!(py_suffix("foo."), "");
        assert_eq!(py_suffix("..py"), ".py");
        assert_eq!(py_suffix(".bashrc"), "");
        assert_eq!(py_suffix("a.b.py"), ".py");
        assert_eq!(py_suffix(".a.b"), ".b");
    }

    #[test]
    fn entropy_matches_the_python_values_bit_for_bit() {
        // CPython 3.12 `sec_gate._entropy`, with `sum()` compensated (Neumaier). The last vector differs from a
        // naive sum in the last place, so a naive accumulation fails here.
        assert_eq!(entropy("abcd").to_bits(), 2.0_f64.to_bits());
        assert_eq!(entropy("aaaa").to_bits(), (-0.0_f64).to_bits());
        assert_eq!(entropy("Zq3rT8vL2mN5pX7kB1wD"), 4.321928094887363);
        assert_eq!(entropy("0123456789abcdef0123"), 3.9219280948873627);
        assert_eq!(entropy("jIhKtJlgLKOmxgJeKdNnFI"), 3.970573095811685);
    }

    #[test]
    fn yaml_unsafe_load_needs_a_loader_before_the_close_paren() {
        let p = patterns();
        assert!(yaml_unsafe(p, "x = yaml.load(f)"));
        assert!(!yaml_unsafe(p, "x = yaml.load(f, Loader=SafeLoader)"));
        assert!(yaml_unsafe(p, "yaml.load(a) ; yaml.load(b, Loader=L)"));
        assert!(!yaml_unsafe(p, "yaml.load(a, Loader =L)"));
    }

    #[test]
    fn strict_dates_only() {
        assert_eq!(parse_iso_date("2024-02-29"), Some((2024, 2, 29)));
        assert_eq!(parse_iso_date("2023-02-29"), None);
        assert_eq!(parse_iso_date("2024-1-05"), None);
        assert_eq!(parse_iso_date("0000-01-01"), None);
    }

    #[test]
    fn civil_dates_from_day_counts() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(-1), (1969, 12, 31));
        assert_eq!(civil_from_days(20_000), (2024, 10, 4));
    }

    #[test]
    fn kev_words_are_found_in_keys_and_strings_only() {
        assert!(has_kev_word(&json!({"id": "x", "aliases": ["KEV-2024"]})));
        assert!(has_kev_word(&json!({"note": "actively Exploited"})));
        assert!(has_kev_word(
            &json!({"n": 1e5, "ok": true, "s": "kevlar-free"})
        ));
        assert!(!has_kev_word(&json!({"n": 12, "ok": true})));
    }

    fn write_state(error: &SeamError) -> Option<&str> {
        error.details().iter().find_map(|(key, value)| match value {
            Json::Str(state) if key == "write_state" => Some(state.as_str()),
            _ => None,
        })
    }

    fn plan(writes: Vec<GateWrite>) -> GatePlan {
        GatePlan {
            file: Some(GateFile {
                name: "T-1.security.json".into(),
                bytes: "{}".into(),
            }),
            writes,
            ..GatePlan::default()
        }
    }

    #[test]
    fn a_verdict_file_that_fails_after_the_commit_is_final() {
        let dir = tempfile::tempdir().expect("tempdir");
        // `verdicts` is a file, so the verdict file cannot be created under it.
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let committed = plan(vec![GateWrite::Notes {
            task_id: "T-1".into(),
            text: "{}".into(),
            updated_at: 1.0,
        }]);
        let error = write_plan_file(dir.path(), &committed, true).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("final"));
        assert_eq!(error.code(), ErrorCode::Internal);
        assert!(
            error.message().contains("the verdict is recorded"),
            "{}",
            error.message()
        );
    }

    #[test]
    fn a_verdict_file_that_fails_without_a_commit_is_not_started() {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let error =
            write_plan_file(dir.path(), &plan(Vec::new()), false).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("not_started"));
        assert_eq!(error.code(), ErrorCode::Dep);
    }

    fn no_task_request() -> GateIssueRequest {
        GateIssueRequest {
            gate: "security".into(),
            agent_id: "A10".into(),
            findings: Vec::new(),
            runs: Vec::new(),
            expires_s: 3600,
            extra: Vec::new(),
            simulate: false,
            per_target: Vec::new(),
            task_id: None,
            correlation_id: None,
            session: false,
            dryrun_fail: String::new(),
            now: 1_700_000_000.0,
        }
    }

    #[test]
    fn a_no_task_verdict_file_failure_is_not_started() {
        let dir = tempfile::tempdir().expect("tempdir");
        // `verdicts` is a file, so the verdict file cannot be created under it.
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let derived = plan(vec![GateWrite::Notes {
            task_id: "T-1".into(),
            text: "{}".into(),
            updated_at: 1.0,
        }]);
        let commits = committed(&no_task_request(), &derived);
        assert!(!commits, "the no-task path writes no store rows");
        let error = write_plan_file(dir.path(), &derived, commits).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("not_started"));
        assert_eq!(error.code(), ErrorCode::Dep);
    }

    #[test]
    fn github_token_with_example_comment_is_still_reported() {
        let dir = tempfile::tempdir().expect("tempdir");
        // A live-shaped token (`ghp_` + 36 alphanumerics) followed by a trailing comment. The placeholder test runs
        // on the whole line, so the comment's word `example` suppresses the token today.
        std::fs::write(
            dir.path().join("settings.env"),
            "TOKEN=\"ghp_abcdefghijklmnopqrstuvwxyzABCDEFGHIJ\"  # example\n",
        )
        .expect("write");
        let found = scan(dir.path()).expect("scan");
        assert!(
            found.findings.iter().any(|finding| {
                finding.kind == "secrets"
                    && finding.severity == "critical"
                    && finding.summary.starts_with("github-token:")
                    && finding.location.as_deref() == Some("settings.env:1")
            }),
            "no critical secrets finding for the token: {:?}",
            found
                .findings
                .iter()
                .map(|finding| format!("{}/{}/{}", finding.kind, finding.severity, finding.summary))
                .collect::<Vec<String>>()
        );
    }

    #[test]
    fn secret_in_file_over_scan_cap_is_not_silently_passed() {
        let dir = tempfile::tempdir().expect("tempdir");
        // The credential is on line 1. The rest pads the file past MAX_SCAN_BYTES, where the walk skips it silently.
        let mut body = String::from("password = \"Zq3rT8vL2mN5pX7kB1wD\"\n");
        body.push_str(&"a = 1\n".repeat(350_000));
        assert!(body.len() as u64 > MAX_SCAN_BYTES);
        std::fs::write(dir.path().join("big.env"), &body).expect("write");
        let found = scan(dir.path()).expect("scan");
        assert!(
            found.findings.iter().any(|finding| finding
                .location
                .as_deref()
                .is_some_and(|loc| loc.starts_with("big.env"))),
            "neither a finding nor a skip record names big.env: {:?}",
            found
                .findings
                .iter()
                .map(|finding| format!("{}/{}/{}", finding.kind, finding.severity, finding.summary))
                .collect::<Vec<String>>()
        );
    }

    #[test]
    fn a_skip_directory_above_the_root_hides_nothing() {
        let dir = tempfile::tempdir().expect("tempdir");
        let root = dir.path().join("build/.swarm/repo");
        std::fs::create_dir_all(root.join("build")).expect("tree");
        let line = "{\"password\": \"S3cretPassw0rd-Value-9x8y\"}\n";
        std::fs::write(root.join("app.json"), line).expect("write app.json");
        std::fs::write(root.join("build/out.json"), line).expect("write out.json");
        let found = scan(&root).expect("scan");
        let locations: Vec<&str> = found
            .findings
            .iter()
            .filter_map(|finding| finding.location.as_deref())
            .collect();
        assert_eq!(locations, ["app.json:1"]);
    }

    #[test]
    fn oversized_binary_in_scope_is_skipped_not_incomplete() {
        let dir = tempfile::tempdir().expect("tempdir");
        // 0xFF is never valid UTF-8, so a file that is not source or config is binary. Python skips it silently; the size
        // check must not turn it into a scan-incomplete finding.
        std::fs::write(dir.path().join("big.bin"), vec![0xFF_u8; 2_100_000])
            .expect("write big.bin");
        std::fs::write(dir.path().join("ok.py"), "x = 1\n").expect("write ok.py");
        let found = scan(dir.path()).expect("scan");
        assert!(
            found.findings.iter().all(|finding| {
                !finding.id.contains("scan-incomplete")
                    && !finding.summary.contains("scan-incomplete")
            }),
            "an oversized binary in-scope file was reported as scan-incomplete: {:?}",
            found
                .findings
                .iter()
                .map(|finding| format!("{}/{}/{}", finding.kind, finding.severity, finding.summary))
                .collect::<Vec<String>>()
        );
    }

    #[test]
    fn oversized_text_straddling_the_prefix_is_still_scan_incomplete() {
        let dir = tempfile::tempdir().expect("tempdir");
        // U+00E9 is two bytes (C3 A9) at bytes 8191 and 8192, so the first 8192 bytes end inside it. The file is valid
        // UTF-8 and over the cap: it must stay one scan-incomplete finding, not be skipped as binary.
        let mut body = "x".repeat(8191);
        body.push('é');
        body.push_str(&"a = 1\n".repeat(350_000));
        assert!(body.len() as u64 > MAX_SCAN_BYTES);
        assert!(std::str::from_utf8(&body.as_bytes()[..8192]).is_err());
        std::fs::write(dir.path().join("big.py"), &body).expect("write big.py");
        let found = scan(dir.path()).expect("scan");
        let incomplete: Vec<&str> = found
            .findings
            .iter()
            .filter(|finding| finding.summary.starts_with("scan-incomplete:"))
            .filter_map(|finding| finding.location.as_deref())
            .collect();
        assert_eq!(
            incomplete,
            vec!["big.py"],
            "expected one scan-incomplete finding naming big.py"
        );
    }

    /// True once `/proc/<pid>` is gone, or the process has exited and awaits reaping (state `Z` or `X`).
    fn process_has_exited(pid: u32) -> bool {
        match std::fs::read_to_string(format!("/proc/{pid}/stat")) {
            Err(_) => true,
            Ok(stat) => stat
                .rsplit_once(')')
                .and_then(|(_, rest)| rest.trim_start().chars().next())
                .is_some_and(|state| matches!(state, 'Z' | 'X')),
        }
    }

    #[test]
    fn audit_tool_exiting_zero_with_daemon_holding_pipe_completes_promptly() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("audit.sh");
        let pid_file = dir.path().join("daemon.pid");
        // The tool leaves a daemon behind that inherits both pipes and would hold them for 30 seconds. It records the
        // daemon's pid, prints one line and exits 0.
        std::fs::write(
            &script,
            format!(
                "#!/bin/sh\nsleep 30 &\necho $! > '{}'\necho audit-ok\nexit 0\n",
                pid_file.display()
            ),
        )
        .expect("write the fixture");
        let timeout: u64 = 5;
        let script_arg = script.to_str().expect("utf-8 path");
        let started = std::time::Instant::now();
        let run = super::run_audit(&["/bin/sh", script_arg], dir.path(), timeout);
        let elapsed = started.elapsed();
        let daemon: u32 = std::fs::read_to_string(&pid_file)
            .expect("the tool recorded the daemon pid")
            .trim()
            .parse()
            .expect("the recorded daemon pid is a number");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while !process_has_exited(daemon) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        let daemon_gone = process_has_exited(daemon);
        if !daemon_gone {
            // Do not leave the daemon running behind a failing test.
            let _ = std::process::Command::new("kill")
                .args(["-KILL", &daemon.to_string()])
                .status();
        }
        let bound = std::time::Duration::from_secs(timeout - 1);
        assert!(
            elapsed < bound,
            "the audit run returned after {elapsed:?}; it must return before the {timeout}s timeout"
        );
        let run = run.expect("the audit tool starts");
        let super::AuditRun::Done { code, stdout, .. } = run else {
            panic!("an audit tool that exited 0 must not be reported as timed out");
        };
        assert_eq!(code, Some(0));
        assert_eq!(stdout, b"audit-ok\n".to_vec());
        assert!(
            daemon_gone,
            "the daemon holding the pipe must be killed with the audit tool's process group"
        );
    }

    #[test]
    fn an_expired_suppression_reports_an_info_finding() {
        let dir = tempfile::TempDir::new().expect("tempdir");
        let path = dir.path().join("allow.json");
        std::fs::write(
            &path,
            r#"[{"id": "SEC-1", "justification": "old waiver", "expires": "2000-01-01"}]"#,
        )
        .expect("write the allow list");
        let finding = Finding::plain(
            "SEC-1".into(),
            "major",
            "secrets",
            "aws access key".into(),
            String::new(),
        );
        let (kept, suppressed) = apply_allow_list(vec![finding], path.to_str())
            .expect("an expired entry is not a decline");
        assert!(suppressed.is_empty(), "an expired entry suppresses nothing");
        let reported: Vec<&str> = kept
            .iter()
            .filter(|finding| finding.severity != "info")
            .map(|finding| finding.id.as_str())
            .collect();
        assert_eq!(
            reported,
            ["SEC-1"],
            "the finding the entry named stays reported"
        );
        let info: Vec<&Finding> = kept
            .iter()
            .filter(|finding| finding.severity == "info")
            .collect();
        assert_eq!(info.len(), 1, "one info finding names the expired entry");
        assert_eq!(info[0].id, fid(&["allow-list", "expired", "SEC-1"]));
        assert_eq!(info[0].kind, "allow-list");
        assert!(info[0].summary.contains("SEC-1") && info[0].summary.contains("2000-01-01"));
    }
}
