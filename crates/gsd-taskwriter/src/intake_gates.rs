//! Intake gates for work-unit completion (phase 14.5, unit U11; N4-DESIGN §D3,
//! N5-GAPS-HITL §1 U6/U7, N2-DECOMPOSE §U11).
//!
//! Produced under the poteto-mode **investigation** playbook
//! (`skills/pstack-poteto-mode/playbooks/investigation.md` — the same playbook
//! N2-DECOMPOSE, N4-DESIGN, N5-GAPS-HITL and U08 used): read-only synthesis of
//! `swarm/gates.py`, `swarm/scan_status.py`, `swarm/taskstore.py`,
//! `swarm/tools/shared_handover.py` and `crates/gsd-taskwriter/src/ops.rs` into
//! pure intake rules. No store access, no I/O, no transaction: intake validates
//! the record U08 writes; it never writes task rows (prove by API shape — every
//! function takes `&str`/`i64`/slices and returns an enum, and this file imports
//! no store, pool, or `Tx` type).
//!
//! # The three evidence classes (N4 D3, N5 U6/U7 carried as implemented)
//!
//! * **E1** — prove-it-works artifact + digest: the output file exists at the
//!   declared `uri` with `digest == sha256(file)` (`shared_artifact_check`).
//! * **E2** — test evidence for changed behaviour: named test vectors cited for
//!   every behaviour change. N5 U6 is implemented, not parked: a unit with no
//!   behaviour change satisfies E2 with [`E2Evidence::NoBehaviourChange`],
//!   which cites the parity vectors it preserved — no empty-evidence
//!   attestation required.
//! * **E3** — deslop pass for code changes: `/deslop` clean before commit
//!   (poteto-mode non-negotiable workflow rule).
//!
//! N5 U7 is implemented, not parked: fuzzy matching is advisory only. An intake
//! pass requires explicit `AC`/`REQ`/`US` refs ([`has_explicit_ref`], mirroring
//! `_refs` in `swarm/tools/shared_handover.py`); a fuzzy-only match is a
//! finding, never a pass ([`intake_ref_check`]).
//!
//! Missing E1/E2/E3 evidence is filed as a finding with a `swarm/gates.py`
//! severity — never free-text chat ([`missing_evidence_finding`]).

use std::fmt;

/// Default escalation threshold: `tasks.max_attempts INTEGER DEFAULT 3`
/// (`swarm/taskstore.py:77`, `DEFAULT_MAX_ATTEMPTS = 3` at `:64`,
/// `NewTask::new` at `ops.rs:150`). Per-task override stays available via the
/// `max_attempts` column ([`escalate_after`]); the default is never raised
/// silently.
pub const DEFAULT_MAX_ATTEMPTS: i64 = 3;

/// Gate severities, the same five `swarm/gates.py` enforces
/// (`SEVERITIES = info/minor/major/critical/blocker`, `gates.py:13`).
/// Anything else parses to [`Severity::Unknown`], which fails closed
/// (see [`intake_verdict`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Severity {
    /// Informational; never blocks.
    Info,
    /// Non-blocking note (e.g. a dirty-deslop E3 with no shipped defect, N4 D3).
    Minor,
    /// Blocking floor: any finding at or above this fails intake.
    Major,
    /// Blocking.
    Critical,
    /// Blocking.
    Blocker,
    /// Not a gates severity. Never defaulted: [`intake_verdict`] refuses the
    /// whole call with `E-CONTRACT`, mirroring `gates.py:29-33`.
    Unknown,
}

impl std::str::FromStr for Severity {
    type Err = std::convert::Infallible;
    /// Parses a gates severity name. Unrecognised text (including `""`) yields
    /// [`Severity::Unknown`], which [`intake_verdict`] treats as fail-closed
    /// rather than guessing a rank.
    fn from_str(name: &str) -> Result<Self, Self::Err> {
        Ok(match name {
            "info" => Self::Info,
            "minor" => Self::Minor,
            "major" => Self::Major,
            "critical" => Self::Critical,
            "blocker" => Self::Blocker,
            _ => Self::Unknown,
        })
    }
}

impl Severity {
    /// Rank on the `gates.py` scale (`SEVERITIES.index`).
    fn rank(self) -> Option<usize> {
        match self {
            Self::Info => Some(0),
            Self::Minor => Some(1),
            Self::Major => Some(2),
            Self::Critical => Some(3),
            Self::Blocker => Some(4),
            Self::Unknown => None,
        }
    }
}

/// One intake finding: an id, a gates severity, and a human-readable summary.
/// Missing evidence is filed in this shape with a gates severity, never as
/// free-text chat.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IntakeFinding {
    /// Finding id, e.g. `intake/missing-e1`.
    pub id: String,
    /// Gates severity driving the verdict.
    pub severity: Severity,
    /// What is missing or wrong, with the evidence cited or named absent.
    pub summary: String,
}

impl IntakeFinding {
    /// Files a finding. Prefer [`missing_evidence_finding`] for missing E1/E2/E3.
    pub fn new(id: impl Into<String>, severity: Severity, summary: impl Into<String>) -> Self {
        Self {
            id: id.into(),
            severity,
            summary: summary.into(),
        }
    }
}

/// Intake verdict: `pass` or `fail`, computed with the identical rule the gate
/// scripts enforce.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Verdict {
    /// No finding at or above `major`.
    Pass,
    /// At least one finding at or above `major`.
    Fail,
}

/// Intake refusal: always `E-CONTRACT` (fail closed on an unknown severity —
/// `gates.py:29-33` raises rather than defaulting it).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IntakeError {
    /// Machine code, always `E-CONTRACT` here.
    pub code: &'static str,
    /// Names the offending finding; never a value.
    pub message: String,
}

impl fmt::Display for IntakeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for IntakeError {}

/// Computes the intake verdict over `findings`.
///
/// Byte-identical rule shape to the gate scripts:
/// `derive_verdict` fails on any finding at or above `major`
/// (`swarm/gates.py:36-40`: `BLOCKING_SEVERITY = "major"`, `:13`), and
/// `scan_status` fails when any finding is in
/// `BLOCKING_SEVERITIES = (blocker, major)`, otherwise `ok`
/// (`swarm/scan_status.py:15-37`); `incomplete_findings` emits a **major**
/// `scan/incomplete` so unscanned inputs fail closed (`scan_status.py:19-32`).
/// Same severities, same threshold, same fail-closed shape — one rule, three
/// call sites. An `unknown` severity is `E-CONTRACT` (fail closed, never
/// defaulted — `gates.py:29-33`).
pub fn intake_verdict(findings: &[IntakeFinding]) -> Result<Verdict, IntakeError> {
    for finding in findings {
        let Some(rank) = finding.severity.rank() else {
            return Err(IntakeError {
                code: "E-CONTRACT",
                message: format!("bad severity for finding {}", finding.id),
            });
        };
        // `SEVERITIES.index(BLOCKING_SEVERITY)` is 2; `rank >= idx` is fail.
        if rank >= Severity::Major.rank().expect("major has a rank") {
            return Ok(Verdict::Fail);
        }
    }
    Ok(Verdict::Pass)
}

/// The three evidence classes gating work-unit completion (N4 D3).
///
/// * [`EvidenceClass::E1`] — artifact + digest.
/// * [`EvidenceClass::E2`] — test vectors, or [`E2Evidence::NoBehaviourChange`]
///   for non-behaviour changes (N5 U6: "no behaviour changed, parity vectors
///   cited" is sufficient E2).
/// * [`EvidenceClass::E3`] — deslop pass.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EvidenceClass {
    /// E1 prove-it-works artifact: output file at `uri` with `digest`.
    E1 {
        /// Declared artifact uri.
        uri: String,
        /// `sha256:` + 64 hex, as the handover artifact rows carry it.
        digest: String,
    },
    /// E2 test evidence for changed (or explicitly unchanged) behaviour.
    E2(E2Evidence),
    /// E3 deslop pass: `/deslop` clean before commit.
    E3 {
        /// Whether `/deslop` was clean.
        deslop_clean: bool,
    },
}

/// E2 shapes (N5 U6 implemented): behaviour changes cite their test vectors;
/// non-behaviour changes (pure refactors, doc-only units) cite the parity
/// vectors they preserved instead of an empty attestation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum E2Evidence {
    /// Named test runs / vectors covering every behaviour change.
    BehaviourVectors(Vec<String>),
    /// No behaviour changed; the named parity vectors (e.g. INVENTORY-wave4
    /// §6 baselines) still hold, with the reason recorded.
    NoBehaviourChange {
        /// Parity vectors cited as preserved.
        parity_vectors: Vec<String>,
        /// Why the unit changes no behaviour.
        reason: String,
    },
}

/// Files missing E1/E2/E3 evidence as a finding with a gates severity — never
/// free-text chat. Missing evidence always blocks: the severity is `major`,
/// the same floor `scan/incomplete` uses to fail closed
/// (`swarm/scan_status.py:19-32`).
pub fn missing_evidence_finding(class: &str, detail: &str) -> IntakeFinding {
    IntakeFinding::new(
        format!("intake/missing-{class}"),
        Severity::Major,
        format!("missing {class} evidence: {detail}"),
    )
}

/// Checks one [`EvidenceClass`], returning the blocking finding when its
/// evidence is absent or malformed, or `None` when the class passes.
pub fn check_evidence(class: &EvidenceClass) -> Option<IntakeFinding> {
    match class {
        EvidenceClass::E1 { uri, digest } => {
            if uri.is_empty() || digest.is_empty() {
                return Some(missing_evidence_finding(
                    "e1",
                    "artifact uri or digest not declared",
                ));
            }
            if !is_sha256_digest(digest) {
                return Some(IntakeFinding::new(
                    "intake/missing-e1",
                    Severity::Major,
                    "artifact digest is not sha256:<64 hex>",
                ));
            }
            None
        }
        EvidenceClass::E2(evidence) => match evidence {
            E2Evidence::BehaviourVectors(vectors) => {
                if vectors.is_empty() {
                    Some(missing_evidence_finding(
                        "e2",
                        "behaviour changed but no test vector cited",
                    ))
                } else {
                    None
                }
            }
            // N5 U6: "no behaviour changed, parity vectors cited" is
            // sufficient E2; only an uncited claim is a finding.
            E2Evidence::NoBehaviourChange { parity_vectors, .. } => {
                if parity_vectors.is_empty() {
                    Some(missing_evidence_finding(
                        "e2",
                        "no-behaviour-change claim cites no parity vector",
                    ))
                } else {
                    None
                }
            }
        },
        EvidenceClass::E3 { deslop_clean } => {
            if *deslop_clean {
                None
            } else {
                // N4 D3: E3 is a workflow rule, not a machine-checked gate —
                // a dirty deslop with no shipped defect is `minor` (advisory);
                // the defect, if one ships, carries its own severity.
                Some(IntakeFinding::new(
                    "intake/deslop-dirty",
                    Severity::Minor,
                    "deslop not clean; advisory unless a defect shipped",
                ))
            }
        }
    }
}

/// Whether `text` carries an explicit acceptance reference. Mirrors `_refs`
/// (`swarm/tools/shared_handover.py:712-714`): an `AC`/`REQ`/`US` tag followed
/// by a number (`AC3`, `REQ-12`, `US 7`). Intake passes require this; fuzzy
/// matching never substitutes for it (N5 U7).
pub fn has_explicit_ref(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let (tag_len, mut j) = if matches_tag(bytes, i, "AC") {
            (2, i + 2)
        } else if matches_tag(bytes, i, "REQ") {
            (3, i + 3)
        } else if matches_tag(bytes, i, "US") {
            (2, i + 2)
        } else {
            i += 1;
            continue;
        };
        // Optional separator (`-`, `_`, space) between tag and number.
        if j < bytes.len() && (bytes[j] == b'-' || bytes[j] == b'_' || bytes[j] == b' ') {
            j += 1;
        }
        let digits = j;
        while j < bytes.len() && bytes[j].is_ascii_digit() {
            j += 1;
        }
        if j > digits {
            return true;
        }
        i += tag_len;
    }
    false
}

/// Case-insensitive ASCII tag match with a non-alphanumeric boundary before it.
fn matches_tag(bytes: &[u8], at: usize, tag: &str) -> bool {
    let tag = tag.as_bytes();
    if bytes.len() < at + tag.len() {
        return false;
    }
    if at > 0 && bytes[at - 1].is_ascii_alphanumeric() {
        return false;
    }
    bytes[at..at + tag.len()].eq_ignore_ascii_case(tag)
}

/// Enforces the N5 U7 rule: fuzzy match is advisory only — an intake pass
/// requires explicit `AC`/`REQ`/`US` refs. A fuzzy-only match (or no refs at
/// all) is a finding, never a pass. The severity is `major` so the verdict
/// fails closed until the refs are named.
pub fn intake_ref_check(text: &str, fuzzy_hit: bool) -> Result<(), IntakeFinding> {
    if has_explicit_ref(text) {
        return Ok(());
    }
    if fuzzy_hit {
        return Err(IntakeFinding::new(
            "intake/fuzzy-only-refs",
            Severity::Major,
            "fuzzy match is advisory only; name explicit AC/REQ/US refs",
        ));
    }
    Err(missing_evidence_finding("refs", "no AC/REQ/US ref cited"))
}

/// Whether `attained` failed attempts escalate under `max_attempts` (q4).
/// Enforcement site: `attempt > task["max_attempts"]` ⇒
/// `E-TIMEOUT max_attempts exceeded` (`swarm/taskstore.py:1021-1024`).
/// `max_attempts` is the task row's own column (per-task override path);
/// callers pass [`DEFAULT_MAX_ATTEMPTS`] only when the row carries no
/// override — the default is never raised silently.
///
/// A negative `max_attempts` is rejected as `E-CONTRACT` (explicit reject,
/// never a silent clamp): without the check every attempt would escalate
/// (`attained > negative` is always true for `attained >= 0`), turning a
/// corrupt row into an escalation storm.
pub fn escalate_after(attained: i64, max_attempts: i64) -> Result<bool, IntakeError> {
    if max_attempts < 0 {
        return Err(IntakeError {
            code: "E-CONTRACT",
            message: format!("negative max_attempts for escalation: {max_attempts}"),
        });
    }
    Ok(attained > max_attempts)
}

/// [`escalate_after`] with the schema default (`tasks.max_attempts INTEGER
/// DEFAULT 3`).
pub fn escalate_after_default(attained: i64) -> Result<bool, IntakeError> {
    escalate_after(attained, DEFAULT_MAX_ATTEMPTS)
}

/// The U08 record shape intake validates: the task id, the correlation id the
/// writer bound once at create, and the row's `max_attempts` override.
/// Borrowed only — intake reads these, it holds no `Tx` and performs no I/O.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IntakeRecord<'a> {
    /// Task id, under the same `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` rule
    /// [`WriterOp`](crate::ops::WriterOp) enforces.
    pub task_id: &'a str,
    /// Correlation id bound by `set_correlation_id`; empty is the legacy
    /// id-less case (accepted-but-flagged, never backfilled, never rejected
    /// at intake).
    pub correlation_id: &'a str,
    /// The row's `max_attempts` column (per-task override of
    /// [`DEFAULT_MAX_ATTEMPTS`]).
    pub max_attempts: i64,
}

/// The validated record. Intake validates; the writer flags and stores.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ValidatedIntake<'a> {
    /// Bound record, ready for evidence checks.
    Ready(IntakeRecord<'a>),
    /// Legacy id-less unit: admitted, flagged with a debt note by the writer
    /// — never rejected here, never backfilled afterwards (N4 D1).
    LegacyFlagged(IntakeRecord<'a>),
}

/// Validates the U08 record shape without touching the store: the task id must
/// match the writer's id rule, the row's `max_attempts` override must be
/// `>= 0` (a negative row would escalate every attempt — see
/// [`escalate_after`]), and the correlation id must fit the opaque
/// bound (non-empty, `<= 128` chars, the `CorrelationId` newtype bound U08
/// shares with gsd-observability); an empty correlation id is the legacy
/// accepted-but-flagged path, not a refusal. Pure: no I/O, no transaction —
/// intake never writes task rows.
pub fn validate_intake_record<'a>(
    record: &IntakeRecord<'a>,
) -> Result<ValidatedIntake<'a>, IntakeError> {
    if !valid_task_id(record.task_id) {
        return Err(IntakeError {
            code: "E-CONTRACT",
            message: format!("bad task id for intake {}", record.task_id),
        });
    }
    if record.max_attempts < 0 {
        return Err(IntakeError {
            code: "E-CONTRACT",
            message: format!(
                "negative max_attempts for intake {}: {}",
                record.task_id, record.max_attempts
            ),
        });
    }
    if record.correlation_id.is_empty() {
        return Ok(ValidatedIntake::LegacyFlagged(*record));
    }
    if record.correlation_id.len() > crate::correlation::MAX_CORRELATION_ID_LEN {
        return Err(IntakeError {
            code: "E-CONTRACT",
            message: "correlation id over 128 chars".to_string(),
        });
    }
    Ok(ValidatedIntake::Ready(*record))
}

/// The writer's id rule (`ops.rs` `WriterOp`): leading alnum, then
/// alnum/`_`/`-`/`.`, at most 128 chars, no `..`.
fn valid_task_id(id: &str) -> bool {
    if id.is_empty() || id.len() > 128 {
        return false;
    }
    let bytes = id.as_bytes();
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    if id.contains("..") {
        return false;
    }
    bytes
        .iter()
        .all(|b| b.is_ascii_alphanumeric() || *b == b'_' || *b == b'-' || *b == b'.')
}

/// Whether `digest` has the handover artifact shape `sha256:` + 64 hex.
fn is_sha256_digest(digest: &str) -> bool {
    const PREFIX: &str = "sha256:";
    let Some(hex) = digest.strip_prefix(PREFIX) else {
        return false;
    };
    hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn finding(severity: Severity) -> IntakeFinding {
        IntakeFinding::new("t", severity, "s")
    }

    #[test]
    fn e1_passes_with_artifact_and_digest() {
        let class = EvidenceClass::E1 {
            uri: "results/u11.json".to_string(),
            digest: format!("sha256:{}", "ab".repeat(32)),
        };
        assert!(check_evidence(&class).is_none());
    }

    #[test]
    fn e2_passes_with_test_vectors() {
        let class = EvidenceClass::E2(E2Evidence::BehaviourVectors(vec![
            "parity_verdict_rule".to_string()
        ]));
        assert!(check_evidence(&class).is_none());
    }

    #[test]
    fn e2_no_behaviour_change_passes_with_parity_vectors_cited() {
        // N5 U6 implemented: parity vectors cited, no attestation form needed.
        let class = EvidenceClass::E2(E2Evidence::NoBehaviourChange {
            parity_vectors: vec!["INVENTORY-wave4 §6 baselines".to_string()],
            reason: "doc-only unit, no behaviour changed".to_string(),
        });
        assert!(check_evidence(&class).is_none());
    }

    #[test]
    fn e3_passes_when_deslop_clean() {
        assert!(check_evidence(&EvidenceClass::E3 { deslop_clean: true }).is_none());
    }

    #[test]
    fn missing_evidence_files_severity_correct_findings() {
        // E1 missing digest, E2 empty vectors, E2 uncited no-change claim:
        // all `major`, so the verdict fails closed like `scan/incomplete`.
        let cases = [
            EvidenceClass::E1 {
                uri: "results/u11.json".to_string(),
                digest: String::new(),
            },
            EvidenceClass::E1 {
                uri: "results/u11.json".to_string(),
                digest: "md5:abc".to_string(),
            },
            EvidenceClass::E2(E2Evidence::BehaviourVectors(vec![])),
            EvidenceClass::E2(E2Evidence::NoBehaviourChange {
                parity_vectors: vec![],
                reason: "claims no change, cites nothing".to_string(),
            }),
        ];
        for class in &cases {
            let found = check_evidence(class).expect("missing evidence is a finding");
            assert_eq!(found.severity, Severity::Major, "{}", found.id);
        }
        // Refs without explicit AC/REQ/US are findings too (N5 U7).
        let refs = intake_ref_check("looks related", false).expect_err("no refs is a finding");
        assert_eq!(refs.severity, Severity::Major);
    }

    #[test]
    fn verdict_rule_parity_vectors() {
        // Mirrors gates.py derive_verdict + scan_status: pass below major,
        // fail at major and above, E-CONTRACT on unknown.
        assert_eq!(intake_verdict(&[]), Ok(Verdict::Pass));
        assert_eq!(
            intake_verdict(&[finding(Severity::Info)]),
            Ok(Verdict::Pass)
        );
        assert_eq!(
            intake_verdict(&[finding(Severity::Minor)]),
            Ok(Verdict::Pass)
        );
        assert_eq!(
            intake_verdict(&[finding(Severity::Major)]),
            Ok(Verdict::Fail)
        );
        assert_eq!(
            intake_verdict(&[finding(Severity::Critical)]),
            Ok(Verdict::Fail)
        );
        assert_eq!(
            intake_verdict(&[finding(Severity::Blocker)]),
            Ok(Verdict::Fail)
        );
        assert_eq!(
            intake_verdict(&[finding(Severity::Minor), finding(Severity::Major)]),
            Ok(Verdict::Fail)
        );
        let err = intake_verdict(&[finding(Severity::Unknown)]).expect_err("unknown is E-CONTRACT");
        assert_eq!(err.code, "E-CONTRACT");
    }

    #[test]
    fn escalation_defaults_to_3_with_override_path() {
        assert_eq!(DEFAULT_MAX_ATTEMPTS, 3);
        assert_eq!(escalate_after_default(3), Ok(false));
        assert_eq!(escalate_after_default(4), Ok(true));
        // Per-task override via the max_attempts column: a higher row value
        // holds longer, a lower one escalates sooner.
        assert_eq!(escalate_after(4, 5), Ok(false));
        assert_eq!(escalate_after(6, 5), Ok(true));
        assert_eq!(escalate_after(2, 1), Ok(true));
    }

    #[test]
    fn escalation_rejects_negative_max_attempts() {
        // A negative row would escalate every attempt (attained > negative
        // is always true), so it is an explicit E-CONTRACT reject — never
        // a silent clamp to the default.
        for attained in [0, 1, 3] {
            let err = escalate_after(attained, -1).expect_err("negative rejects");
            assert_eq!(err.code, "E-CONTRACT");
            let err = escalate_after(attained, i64::MIN).expect_err("negative rejects");
            assert_eq!(err.code, "E-CONTRACT");
        }
        // Zero is valid (any attempt escalates) and stays a plain bool.
        assert_eq!(escalate_after(0, 0), Ok(false));
        assert_eq!(escalate_after(1, 0), Ok(true));
    }

    #[test]
    fn fuzzy_match_is_advisory_only() {
        // N5 U7 implemented: explicit refs pass with or without a fuzzy hit;
        // a fuzzy-only match is a finding, never a pass.
        assert!(intake_ref_check("covers AC11 and REQ-2", true).is_ok());
        assert!(intake_ref_check("covers US 7", false).is_ok());
        let fuzzy =
            intake_ref_check("looks related to intake", true).expect_err("fuzzy-only is a finding");
        assert_eq!(fuzzy.id, "intake/fuzzy-only-refs");
        assert_eq!(fuzzy.severity, Severity::Major);
        assert_eq!(intake_verdict(&[fuzzy]), Ok(Verdict::Fail));
    }

    #[test]
    fn intake_validates_u08_shape_and_never_rejects_legacy() {
        let record = IntakeRecord {
            task_id: "T-884",
            correlation_id: "74c21365-b306-464b-bed8-4a60f55c495a",
            max_attempts: 3,
        };
        assert_eq!(
            validate_intake_record(&record),
            Ok(ValidatedIntake::Ready(record))
        );
        // Legacy id-less: accepted-but-flagged, never rejected at intake.
        let legacy = IntakeRecord {
            task_id: "T-885",
            correlation_id: "",
            max_attempts: 3,
        };
        assert_eq!(
            validate_intake_record(&legacy),
            Ok(ValidatedIntake::LegacyFlagged(legacy))
        );
        // Bad id shape and over-long correlation refuse as E-CONTRACT.
        let bad_id = IntakeRecord {
            task_id: "../escape",
            correlation_id: "x",
            max_attempts: 3,
        };
        assert_eq!(
            validate_intake_record(&bad_id).expect_err("bad id").code,
            "E-CONTRACT"
        );
        let overlong = "a".repeat(129);
        let long = IntakeRecord {
            task_id: "T-886",
            correlation_id: &overlong,
            max_attempts: 3,
        };
        assert_eq!(
            validate_intake_record(&long).expect_err("long id").code,
            "E-CONTRACT"
        );
        // Negative max_attempts refuses as E-CONTRACT: the row would
        // escalate every attempt (see escalate_after).
        let negative = IntakeRecord {
            task_id: "T-887",
            correlation_id: "x",
            max_attempts: -1,
        };
        assert_eq!(
            validate_intake_record(&negative)
                .expect_err("negative max_attempts")
                .code,
            "E-CONTRACT"
        );
    }

    #[test]
    fn severity_parses_gates_names_and_refuses_nothing() {
        use std::str::FromStr as _;
        assert_eq!(Severity::from_str("major"), Ok(Severity::Major));
        assert_eq!(Severity::from_str(""), Ok(Severity::Unknown));
    }
}
