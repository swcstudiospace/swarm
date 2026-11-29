//! Audit-every-deny (R13, SPE-39176): the fail-closed rule that a denial of the crate's security
//! surfaces in an audit record naming the denying rule or capability.
//!
//! The audit plumbing this crate actually has, read before writing these tests:
//!
//! * [`Dispatcher`] keeps an in-memory audit log ([`Dispatcher::audit_log`]) and writes a record
//!   itself for the security denials it raises: a cross-agent call to a unique tool
//!   ([`AuditKind::CrossAgentRejected`]) and a shared-tool limit refusal ([`AuditKind::RateLimited`],
//!   for the window cap and the in-flight cap alike). An entry names the rule class, the tool, the
//!   caller and the owner — never the specific counter, which only the error text carries.
//! * [`AuditLogger`] is the file sink a caller drives: every [`AuditLogger::log`] call appends one
//!   JSON [`AuditEntry`] line (fsynced, owner-only file). Nothing in the crate logs to it on its
//!   own — in particular [`CapabilityTokenManager::authorize`] returns typed refusals without
//!   touching any audit sink, so deny-then-log for a capability check is the caller's composition.
//! * [`Redactor`] records every PII match it masks in the [`RedactionResult`] it returns, with the
//!   denying rule identified by `type_` and the reason text.
//!
//! These tests pin that real behavior: every security denial the dispatcher raises is logged;
//! routing/input failures are typed errors the audit log does not cover (pinned, so audit
//! completeness cannot be over-claimed); capability refusals are typed and fail closed and the
//! audit sink persists one record per denial once the caller logs them; and the PII filter's
//! record names the rule for every span it masks.

use std::collections::HashMap;
use std::sync::atomic::Ordering;
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use gsd_failure::ErrorCode;
use gsd_security::registry::OwnerScope;
use gsd_security::registry_dispatch::{
    AuditEntry as DispatchAuditRecord, AuditKind, DispatchError, Dispatcher, SharedLimits,
};
use gsd_security::{
    AuditEntry, AuditLogger, CapabilityTokenManager, PiiRule, RedactionResult, Redactor,
    SecurityConfig, SecurityError, SecurityResult,
};
use serde_json::Value;

/// The audit log must name the tool, the caller and the owner of every denial.
const OWNER: &str = "A24";
const CALLER: &str = "A05";
const TOOL: &str = "kpol_pss_check";
const SHARED_TOOL: &str = "shared_clock";

fn unique_registry() -> gsd_security::Registry {
    let mut reg = gsd_security::Registry::new();
    reg.register(gsd_security::Tool::new(TOOL, OWNER, OwnerScope::Unique))
        .expect("a conventional unique tool registers");
    reg
}

fn shared_registry() -> gsd_security::Registry {
    let mut reg = gsd_security::Registry::new();
    reg.register(gsd_security::Tool::new(
        SHARED_TOOL,
        "shared",
        OwnerScope::Shared,
    ))
    .expect("a conventional shared tool registers");
    reg
}

// ---- the dispatcher's built-in deny-then-log ------------------------------------------------------------------------------------------------------

/// Every security denial the dispatcher raises — cross-agent rejection and both shared-tool limit
/// refusals — leaves exactly one audit record that names the tool, the caller and the owner, even
/// though the call itself failed.
#[test]
fn every_dispatcher_denial_writes_an_audit_record() {
    // Cross-agent call to a unique tool: denied, and the denial is the whole log.
    let dispatcher = Dispatcher::new(unique_registry());
    let error = dispatcher
        .dispatch(CALLER, TOOL, serde_json::json!({}))
        .expect_err("a cross-agent call to a unique tool is denied");
    assert!(
        matches!(error, DispatchError::Unauthorized { ref owner, .. } if owner == OWNER),
        "the denial names the owner, got {error:?}"
    );
    let log = dispatcher.audit_log();
    assert_eq!(log.len(), 1, "one denial, one record: {log:?}");
    assert_eq!(log[0].kind, AuditKind::CrossAgentRejected);
    assert_eq!(log[0].tool, TOOL);
    assert_eq!(log[0].caller, CALLER);
    assert_eq!(log[0].owner, OWNER, "the record names the denying owner");

    // Both shared-tool limit refusals, in one dispatcher: the in-flight cap first (the handler of
    // the first call blocks until released), then the window cap the two consumed slots set up.
    // `register_native` needs `&mut`, so the blocking handler is registered before the dispatcher
    // is shared.
    let entered = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let release = Arc::new((Mutex::new(false), Condvar::new()));
    let entered_cb = Arc::clone(&entered);
    let release_cb = Arc::clone(&release);
    let mut registered = Dispatcher::with_shared_limits(
        shared_registry(),
        SharedLimits {
            max_concurrent: 1,
            max_calls_per_window: 2,
            window: Duration::from_secs(60),
        },
    );
    registered.register_native(
        SHARED_TOOL,
        Box::new(move |_p: &Value| {
            entered_cb.store(true, Ordering::SeqCst);
            let (lock, cvar) = &*release_cb;
            let mut released = lock.lock().expect("the release lock locks");
            while !*released {
                released = cvar.wait(released).expect("the condvar waits");
            }
            Ok(serde_json::json!({"ok": true}))
        }),
    );
    let dispatcher = Arc::new(registered);

    let first = {
        let dispatcher = Arc::clone(&dispatcher);
        std::thread::spawn(move || dispatcher.dispatch("A01", SHARED_TOOL, serde_json::json!({})))
    };
    let deadline = Instant::now() + Duration::from_secs(10);
    while !entered.load(Ordering::SeqCst) {
        assert!(Instant::now() < deadline, "the handler never entered");
        std::thread::yield_now();
    }
    let in_flight_denial = dispatcher
        .dispatch(CALLER, SHARED_TOOL, serde_json::json!({}))
        .expect_err("a second concurrent call is refused by the in-flight cap");
    assert!(
        matches!(in_flight_denial, DispatchError::RateLimited { .. }),
        "got {in_flight_denial:?}"
    );
    {
        let (lock, cvar) = &*release;
        *lock.lock().expect("the release lock locks") = true;
        cvar.notify_all();
    }
    first
        .join()
        .expect("the first call thread joins")
        .expect("the first call succeeds once the slot frees");
    // Two calls consumed the two window slots, so the next call hits the window cap.
    let window_denial = dispatcher
        .dispatch(CALLER, SHARED_TOOL, serde_json::json!({}))
        .expect_err("a third call inside the window is rate limited");
    assert!(
        matches!(window_denial, DispatchError::RateLimited { .. }),
        "got {window_denial:?}"
    );

    let log = dispatcher.audit_log();
    assert_eq!(
        log.len(),
        3,
        "in-flight denial, the success, the window denial: {log:?}"
    );
    assert_eq!(
        log[0].kind,
        AuditKind::RateLimited,
        "the in-flight refusal is logged"
    );
    assert_eq!(log[0].caller, CALLER);
    assert_eq!(
        log[1].kind,
        AuditKind::DispatchedNative,
        "the allowed call is logged too"
    );
    assert_eq!(
        log[2].kind,
        AuditKind::RateLimited,
        "the window refusal is logged"
    );
    assert!(
        log.iter()
            .all(|entry| entry.tool == SHARED_TOOL && entry.owner == "shared"),
        "every record names the tool and the owner: {log:?}"
    );
}

/// The typed non-policy failures are not security denials and the audit log does not claim them:
/// an unknown tool and a non-object payload come back as typed errors with no record written.
/// Pinned so "every denial is audited" cannot be read wider than the crate means it.
#[test]
fn dispatcher_typed_non_policy_errors_write_no_audit_record() {
    let dispatcher = Dispatcher::new(unique_registry());
    let error = dispatcher
        .dispatch(CALLER, "kpol_missing", serde_json::json!({}))
        .expect_err("an unregistered tool is a typed NotFound");
    assert!(
        matches!(error, DispatchError::NotFound { .. }),
        "got {error:?}"
    );
    let error = dispatcher
        .dispatch(CALLER, TOOL, serde_json::json!([]))
        .expect_err("a non-object payload is a typed InvalidInput");
    assert!(
        matches!(error, DispatchError::InvalidInput { .. }),
        "got {error:?}"
    );
    assert!(
        dispatcher.audit_log().is_empty(),
        "routing and input failures are not audit-logged denials: {:?}",
        dispatcher.audit_log()
    );
}

// ---- capability checks: typed fail-closed refusals, and the caller-driven audit sink --------------------------------------------------------------

const TEST_SECRET: &str = "audit-every-deny test secret 0123456789abcdef";
const THREAD: &str = "thread-1";
const SCOPE: &str = "read";
const RESOURCE: &str = "repo:gsd-core";

fn manager(ttl_secs: u64) -> SecurityResult<CapabilityTokenManager> {
    let config = SecurityConfig {
        capability_token_ttl_secs: ttl_secs,
        ..SecurityConfig::new(TEST_SECRET, "unused: the manager never opens the audit log")?
    };
    CapabilityTokenManager::new(config)
}

/// One capability refusal: the typed error and the denial name the audit record carries.
struct Refusal {
    label: &'static str,
    outcome: SecurityError,
}

/// Drives every [`CapabilityTokenManager::authorize`] refusal path and returns one record per
/// denial. The expired-token path uses the shortest configured TTL (1 second) and a sleep past it.
fn capability_refusals() -> SecurityResult<Vec<Refusal>> {
    let mut refusals = Vec::new();

    let short_lived = manager(1)?;
    let token = short_lived.issue(THREAD, vec![SCOPE.to_string()], vec![RESOURCE.to_string()])?;
    // `exp` has second granularity and the validation reads `now > exp`, so a token issued in
    // second X with TTL 1 stays valid through second X+1; sleeping past 2 seconds lands strictly
    // beyond it however the issue lands inside its second.
    std::thread::sleep(Duration::from_millis(2100));
    refusals.push(Refusal {
        label: "token_expired",
        outcome: short_lived
            .authorize(&token, THREAD, SCOPE, Some(RESOURCE))
            .expect_err("a token past its TTL is refused"),
    });

    let manager = manager(600)?;
    let token = manager.issue(THREAD, vec![SCOPE.to_string()], vec![RESOURCE.to_string()])?;
    manager.authorize(&token, THREAD, SCOPE, Some(RESOURCE))?;
    manager.revoke(&token);
    refusals.push(Refusal {
        label: "token_revoked",
        outcome: manager
            .authorize(&token, THREAD, SCOPE, Some(RESOURCE))
            .expect_err("a revoked token is refused"),
    });
    refusals.push(Refusal {
        label: "foreign_thread",
        outcome: manager
            .authorize(&token, "thread-2", SCOPE, Some(RESOURCE))
            .expect_err("a token for another thread is refused"),
    });
    refusals.push(Refusal {
        label: "missing_scope",
        outcome: manager
            .authorize(&token, THREAD, "write", Some(RESOURCE))
            .expect_err("a token without the required scope is refused"),
    });
    refusals.push(Refusal {
        label: "missing_resource",
        outcome: manager
            .authorize(&token, THREAD, SCOPE, Some("repo:other"))
            .expect_err("a token without the required resource is refused"),
    });
    refusals.push(Refusal {
        label: "invalid_token",
        outcome: manager
            .authorize("not-a-jwt", THREAD, SCOPE, Some(RESOURCE))
            .expect_err("a token that does not decode is refused"),
    });
    Ok(refusals)
}

/// Every capability refusal is fail closed (typed, `E-POLICY`) and the audit sink persists one
/// record per denial naming the refusal — once the caller logs it. The crate itself writes
/// nothing: a refused `authorize` leaves the audit file empty, pinned here, because the manager
/// exposes no audit sink and deny-then-log for capability checks is the caller's composition.
#[test]
fn capability_refusals_are_fail_closed_and_the_audit_sink_records_each_denial() -> SecurityResult<()>
{
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("audit.log");
    let config = SecurityConfig::new(TEST_SECRET, path.to_string_lossy())?;
    let logger = AuditLogger::new(config)?;

    let refusals = capability_refusals()?;
    assert_eq!(refusals.len(), 6, "every refusal path the manager exposes");
    for refusal in &refusals {
        assert_eq!(
            refusal.outcome.error_code(),
            ErrorCode::Policy,
            "{} must fail closed as a policy refusal",
            refusal.label
        );
    }

    let read_log = || -> SecurityResult<Vec<Value>> {
        let text = std::fs::read_to_string(&path)?;
        Ok(text
            .lines()
            .filter(|line| !line.is_empty())
            .map(serde_json::from_str)
            .collect::<Result<Vec<_>, _>>()?)
    };
    assert!(
        read_log()?.is_empty(),
        "a refused authorize writes no audit record on its own"
    );

    for refusal in &refusals {
        logger.log(AuditEntry {
            id: format!("audit-{}", refusal.label),
            session_id: "session-1".to_string(),
            thread_id: THREAD.to_string(),
            action: "authorize".to_string(),
            resource: RESOURCE.to_string(),
            decision: "deny".to_string(),
            timestamp: 0,
            metadata: HashMap::from([("reason".to_string(), refusal.label.to_string())]),
        })?;
    }

    let records = read_log()?;
    assert_eq!(records.len(), refusals.len(), "one record per denial");
    for (record, refusal) in records.iter().zip(&refusals) {
        assert_eq!(record["decision"], "deny", "{}", refusal.label);
        assert_eq!(record["action"], "authorize", "{}", refusal.label);
        assert_eq!(record["thread_id"], THREAD, "{}", refusal.label);
        assert_eq!(record["resource"], RESOURCE, "{}", refusal.label);
        assert_eq!(
            record["metadata"]["reason"], refusal.label,
            "the record names the denying check"
        );
    }
    Ok(())
}

// ---- the PII filter records every denied span with its rule ---------------------------------------------------------------------------------------

/// Every PII match the [`Redactor`] masks is recorded in the returned [`RedactionResult`] with the
/// denying rule identified (`type_` is the rule's description) and the reason text, and the
/// masked output really hides the matched text.
#[test]
fn pii_filter_records_every_denied_span_with_its_rule() {
    let rules = vec![
        PiiRule {
            pattern: "hunter[0-9]{2}".to_string(),
            replacement: "[SSN]".to_string(),
            description: "social_security_number".to_string(),
        },
        PiiRule {
            pattern: "[0-9]{4}-[0-9]{4}-[0-9]{4}".to_string(),
            replacement: "[CARD]".to_string(),
            description: "card_number".to_string(),
        },
    ];
    let redactor = Redactor::new(rules).expect("both patterns compile");

    let input = "ssn hunter11 and card 1234-5678-9012 end";
    let RedactionResult { output, redactions } = redactor.redact(input);
    assert_eq!(
        redactions.len(),
        2,
        "one record per masked span: {redactions:?}"
    );
    let first = &redactions[0];
    let second = &redactions[1];
    assert_eq!(&input[first.start as usize..first.end as usize], "hunter11");
    assert_eq!(
        first.type_, "social_security_number",
        "the record names the rule"
    );
    assert_eq!(first.reason, "PII redaction");
    assert_eq!(
        &input[second.start as usize..second.end as usize],
        "1234-5678-9012"
    );
    assert_eq!(second.type_, "card_number", "the record names the rule");
    assert_eq!(second.reason, "PII redaction");
    assert_eq!(
        output, "ssn [SSN] and card [CARD] end",
        "the masked text hides the spans"
    );

    // Overlapping matches: the denying rule recorded is the one that wins (first start, then the
    // longer match) — the record identifies the rule that actually masked the span.
    let overlap = Redactor::new(vec![
        PiiRule {
            pattern: "abcdef".to_string(),
            replacement: "[X]".to_string(),
            description: "short_rule".to_string(),
        },
        PiiRule {
            pattern: "abcdefghij".to_string(),
            replacement: "[Y]".to_string(),
            description: "long_rule".to_string(),
        },
    ])
    .expect("both patterns compile");
    let result = overlap.redact("prefix abcdefghij suffix");
    assert_eq!(result.redactions.len(), 1);
    assert_eq!(
        result.redactions[0].type_, "long_rule",
        "the longer match wins and is the rule named"
    );
    assert_eq!(result.output, "prefix [Y] suffix");

    // No match: no record, text unchanged.
    let clean = redactor.redact("nothing sensitive here");
    assert_eq!(clean.redactions.len(), 0, "no denial, no record");
    assert_eq!(clean.output, "nothing sensitive here");

    // The names-only rule: a record never carries the matched value.
    let rendered = format!("{redactions:?}");
    assert!(
        !rendered.contains("hunter11") && !rendered.contains("1234-5678-9012"),
        "records carry offsets and rule names, never the denied value: {rendered}"
    );
}

/// Compile-time shape check for the record types these tests pin: the dispatcher's audit record
/// and the file sink's entry are distinct types with the same intent.
#[test]
fn audit_record_types_are_distinct() {
    let dispatch_record = DispatchAuditRecord {
        kind: AuditKind::CrossAgentRejected,
        tool: TOOL.to_string(),
        caller: CALLER.to_string(),
        owner: OWNER.to_string(),
    };
    assert_eq!(dispatch_record.tool, TOOL);
}
