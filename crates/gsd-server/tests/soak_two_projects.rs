//! Integration test for the two-project soak binary: runs the real executable and checks its
//! recorded JSON evidence and exit codes.

use std::process::Command;

use serde_json::Value;

const BIN: &str = env!("CARGO_BIN_EXE_soak_two_projects");

#[test]
fn soak_binary_reports_clean_two_project_run() {
    let dir = std::env::temp_dir().join(format!("gsd-soak-test-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let output = Command::new(BIN)
        .args(["--iterations", "25"])
        .env("SWARM_SOAK_BREAKER_DIR", &dir)
        .output()
        .expect("soak binary runs");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success(),
        "soak failed: status={:?} stdout={stdout} stderr={stderr}",
        output.status
    );
    let evidence: Value = serde_json::from_str(stdout.trim()).expect("stdout is JSON");
    assert_eq!(evidence["ok"], true, "{evidence}");
    assert_eq!(evidence["iterations"], 25);
    assert_eq!(evidence["messages_checked"], 50);
    assert_eq!(evidence["cross_project_leaks"], 0);
    assert_eq!(evidence["failures"], 0);
    assert_eq!(evidence["restart_ok"], true);
    assert_eq!(evidence["breaker_store_ok"], true);
    assert_eq!(evidence["projects"], serde_json::json!(["alpha", "beta"]));
    assert!(
        dir.join("breakers.json").exists(),
        "breaker store file written"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn soak_binary_rejects_zero_iterations() {
    let output = Command::new(BIN)
        .args(["--iterations", "0"])
        .output()
        .expect("soak binary runs");
    assert_eq!(output.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("at least 1"), "{stderr}");
}

#[test]
fn soak_binary_rejects_unknown_argument() {
    let output = Command::new(BIN)
        .args(["--bogus"])
        .output()
        .expect("soak binary runs");
    assert_eq!(output.status.code(), Some(2));
}
