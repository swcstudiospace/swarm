//! Two-project soak binary (Waves 9/23).
//!
//! Drives two isolated projects concurrently through the `gsd-server` `ProjectRegistry` and
//! checks the invariants the soak wave records as evidence: zero cross-project payload leakage,
//! no shared ticket store, stable memory, durable breaker records and a clean restart.
//!
//! Usage: `soak_two_projects [--iterations N]` (default 100). Prints one JSON object to stdout.
//! Exit codes: 0 ok, 1 invariant failure, 2 invalid arguments.

use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gsd_failure::{BreakerConfig, BreakerRecord, BreakerStore, CircuitState};
use gsd_pool::ChatRuntimeConfig;
use gsd_server::projects::{Project, ProjectConfig, ProjectRegistry, TicketStatus};
use serde_json::{json, Value};

/// Memory growth allowed between the start and end of a soak run (64 MiB).
const MAX_RSS_DELTA_BYTES: i64 = 64 * 1024 * 1024;
/// Upper bound on waiting for one ticket inside the soak loop.
const POLL_ATTEMPTS: usize = 2500;
/// Sleep between ticket polls.
const POLL_SLEEP_MS: u64 = 2;
/// Page size assumed for `/proc/self/statm` on Linux (4096 bytes).
const PAGE_BYTES: u64 = 4096;
/// Threads opened per project.
const THREADS_PER_PROJECT: usize = 4;

struct Args {
    iterations: usize,
}

fn parse_args() -> Result<Args, String> {
    let mut args = std::env::args().skip(1);
    let parse = |raw: &str| {
        raw.parse::<usize>()
            .map_err(|_| format!("invalid --iterations value {raw:?}"))
    };
    let iterations = std::iter::from_fn(|| {
        let arg = args.next()?;
        Some(if arg == "--iterations" {
            args.next()
                .ok_or_else(|| "--iterations requires a value".to_string())
                .and_then(|raw| parse(&raw))
        } else if let Some(raw) = arg.strip_prefix("--iterations=") {
            parse(raw)
        } else {
            Err(format!("unknown argument {arg:?}"))
        })
    })
    .try_fold(100, |_, value| value)?;
    if iterations == 0 {
        return Err("--iterations must be at least 1".to_string());
    }
    Ok(Args { iterations })
}

fn runtime_config() -> ChatRuntimeConfig {
    ChatRuntimeConfig {
        workers: 2,
        per_thread_queue: 8,
        dedupe_window: 64,
        max_threads: 8,
        warm_pool_size: 2,
        drop_grace_ms: 100,
    }
}

fn project_config() -> ProjectConfig {
    ProjectConfig {
        runtime: runtime_config(),
        breaker: BreakerConfig::default(),
        budget: None,
        max_projects: 8,
    }
}

fn rss_bytes() -> Option<u64> {
    let text = std::fs::read_to_string("/proc/self/statm").ok()?;
    let resident_pages = text.split_whitespace().nth(1)?.parse::<u64>().ok()?;
    Some(resident_pages.saturating_mul(PAGE_BYTES))
}

fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| u64::try_from(d.as_millis()).unwrap_or(u64::MAX))
}

struct ProjectRun {
    checked: usize,
    failures: usize,
    leaks: usize,
    errors: Vec<String>,
}

fn poll_until_terminal(
    project: &Project,
    thread: &str,
    msg_id: &str,
) -> Result<TicketStatus, String> {
    (0..POLL_ATTEMPTS)
        .find_map(|_| match project.poll(thread, msg_id) {
            Ok(TicketStatus::Pending | TicketStatus::Unknown) => {
                std::thread::sleep(Duration::from_millis(POLL_SLEEP_MS));
                None
            }
            Ok(status) => Some(Ok(status)),
            Err(err) => Some(Err(err.message())),
        })
        .unwrap_or_else(|| Err(format!("{msg_id} still pending after timeout")))
}

fn exercise_project(project: &Project, name: &str, iterations: usize, nonce: u64) -> ProjectRun {
    let mut run = ProjectRun {
        checked: 0,
        failures: 0,
        leaks: 0,
        errors: Vec::new(),
    };
    (0..THREADS_PER_PROJECT).for_each(|t| {
        if let Err(err) = project.open_thread(&format!("t{t}"), "coder") {
            run.failures += 1;
            run.errors
                .push(format!("{name}: open t{t}: {}", err.message()));
        }
    });
    let pid = std::process::id();
    (0..iterations).for_each(|i| {
        let thread = format!("t{}", i % THREADS_PER_PROJECT);
        let msg_id = format!("m-{name}-{i}");
        let payload = format!("canary-{name}-{pid}-{nonce}-{i}");
        if let Err(err) = project.submit(&thread, &msg_id, "soak", &payload) {
            run.failures += 1;
            run.errors
                .push(format!("{name}: submit {msg_id}: {}", err.message()));
            return;
        }
        match poll_until_terminal(project, &thread, &msg_id) {
            Ok(TicketStatus::Ok(got)) if got == payload => run.checked += 1,
            Ok(TicketStatus::Ok(got)) => {
                run.leaks += 1;
                run.errors.push(format!(
                    "{name}: payload mismatch for {msg_id}: expected {payload}, got {got}"
                ));
            }
            Ok(TicketStatus::Failed(err)) => {
                run.failures += 1;
                run.errors.push(format!("{name}: {msg_id} failed: {err}"));
            }
            Ok(TicketStatus::Cancelled) => {
                run.failures += 1;
                run.errors.push(format!("{name}: {msg_id} cancelled"));
            }
            Ok(ticket_status) => {
                run.failures += 1;
                run.errors.push(format!(
                    "{name}: {msg_id} unexpected status {ticket_status:?}"
                ));
            }
            Err(err) => {
                run.failures += 1;
                run.errors.push(format!("{name}: {msg_id}: {err}"));
            }
        }
    });
    run
}

fn run(args: &Args) -> Result<Value, String> {
    let nonce = now_unix_ms();
    let env_dir = std::env::var("SWARM_SOAK_BREAKER_DIR")
        .ok()
        .filter(|d| !d.trim().is_empty());
    let (breaker_dir, cleanup) = match env_dir {
        Some(dir) => (std::path::PathBuf::from(dir), false),
        None => (
            std::env::temp_dir().join(format!("gsd-soak-{}-{nonce}", std::process::id())),
            true,
        ),
    };
    std::fs::create_dir_all(&breaker_dir)
        .map_err(|e| format!("cannot create breaker dir {}: {e}", breaker_dir.display()))?;

    let rss_before = rss_bytes();
    let registry = ProjectRegistry::new(project_config()).map_err(|e| e.to_string())?;
    let alpha = registry.get_or_create("alpha").map_err(|e| e.message())?;
    let beta = registry.get_or_create("beta").map_err(|e| e.message())?;

    let (alpha_run, beta_run) = std::thread::scope(|scope| {
        let alpha_handle =
            scope.spawn(move || exercise_project(&alpha, "alpha", args.iterations, nonce));
        let beta_handle =
            scope.spawn(move || exercise_project(&beta, "beta", args.iterations, nonce));
        (
            alpha_handle.join().expect("alpha thread"),
            beta_handle.join().expect("beta thread"),
        )
    });

    let mut errors: Vec<String> = alpha_run
        .errors
        .iter()
        .chain(beta_run.errors.iter())
        .cloned()
        .collect();
    let mut leaks = alpha_run.leaks + beta_run.leaks;
    let failures = alpha_run.failures + beta_run.failures;
    let checked = alpha_run.checked + beta_run.checked;

    // No shared ticket store: each project poll of the other project's message is Unknown.
    [
        ("alpha", registry.get("alpha"), "beta"),
        ("beta", registry.get("beta"), "alpha"),
    ]
    .into_iter()
    .for_each(|(project_name, project, other)| {
        let Some(project) = project else {
            errors.push(format!("{project_name}: project missing from registry"));
            return;
        };
        match project.poll("t0", &format!("m-{other}-0")) {
            Ok(TicketStatus::Unknown) => {}
            Ok(status) => {
                leaks += 1;
                errors.push(format!(
                    "{project_name}: cross-project poll of {other} message returned {status:?}"
                ));
            }
            Err(err) => errors.push(format!(
                "{project_name}: cross-poll error {}",
                err.message()
            )),
        }
    });

    // Durable breaker store evidence: persist one record per project and reload it.
    let now_ms = now_unix_ms();
    let records: Vec<BreakerRecord> = ["alpha", "beta"]
        .into_iter()
        .filter_map(|name| {
            let Some(project) = registry.get(name) else {
                errors.push(format!("{name}: project missing before shutdown"));
                return None;
            };
            let summary = project.summary();
            Some(BreakerRecord {
                key: name.to_string(),
                state: summary.state,
                consecutive_failures: summary.consecutive_failures,
                failures_total: summary.failures_total,
                successes_total: summary.successes_total,
                rejections_total: summary.rejections_total,
                opened_at_unix_ms: if summary.state == CircuitState::Open {
                    Some(now_ms)
                } else {
                    None
                },
                updated_at_unix_ms: now_ms,
                seq: 1,
            })
        })
        .collect();
    let store = BreakerStore::new(breaker_dir.join("breakers.json"));
    store
        .save_records(&records)
        .map_err(|e| format!("breaker store save failed: {e}"))?;
    let loaded = store
        .load()
        .map_err(|e| format!("breaker store load failed: {e}"))?;
    let breaker_store_ok = loaded.len() == records.len()
        && loaded.iter().any(|r| r.key == "alpha")
        && loaded.iter().any(|r| r.key == "beta");
    if !breaker_store_ok {
        errors.push(format!(
            "breaker store reloaded {} records (expected {})",
            loaded.len(),
            records.len()
        ));
    }

    // Clean restart: drain the first registry, then run one task per project on a fresh one.
    let reports = registry.shutdown_all(Duration::from_secs(5));
    let mut restart_ok = reports.iter().any(|(name, _)| name == "alpha")
        && reports.iter().any(|(name, _)| name == "beta");
    if !restart_ok {
        errors.push(format!(
            "shutdown_all returned {} reports (expected alpha and beta)",
            reports.len()
        ));
    }
    match ProjectRegistry::new(project_config()) {
        Ok(fresh) => {
            ["alpha", "beta"].into_iter().for_each(|name| {
                let payload = format!("restart-{name}");
                let result = (|| -> Result<(), String> {
                    let project = fresh.get_or_create(name).map_err(|e| e.message())?;
                    project
                        .open_thread("restart", "coder")
                        .map_err(|e| e.message())?;
                    project
                        .submit("restart", "m-restart", "soak", &payload)
                        .map_err(|e| e.message())?;
                    match poll_until_terminal(&project, "restart", "m-restart")? {
                        TicketStatus::Ok(got) if got == payload => Ok(()),
                        other => Err(format!("{name}: restart task returned {other:?}")),
                    }
                })();
                if let Err(err) = result {
                    restart_ok = false;
                    errors.push(format!("restart {name}: {err}"));
                }
            });
            let _ = fresh.shutdown_all(Duration::from_secs(2));
        }
        Err(err) => {
            restart_ok = false;
            errors.push(format!("fresh registry failed to start: {err}"));
        }
    }

    let rss_after = rss_bytes();
    let rss_delta_bytes = match (rss_before, rss_after) {
        (Some(before), Some(after)) => {
            let after_i = i64::try_from(after).unwrap_or(i64::MAX);
            let before_i = i64::try_from(before).unwrap_or(i64::MAX);
            Some(after_i - before_i)
        }
        _ => None,
    };
    let memory_ok = rss_delta_bytes.is_none_or(|delta| delta < MAX_RSS_DELTA_BYTES);
    if !memory_ok {
        errors.push(format!(
            "rss grew by {} bytes (limit {MAX_RSS_DELTA_BYTES})",
            rss_delta_bytes.unwrap_or_default()
        ));
    }

    let ok = errors.is_empty()
        && leaks == 0
        && failures == 0
        && restart_ok
        && breaker_store_ok
        && memory_ok;
    if cleanup {
        let _ = std::fs::remove_dir_all(&breaker_dir);
    }
    let mut evidence = json!({
        "ok": ok,
        "iterations": args.iterations,
        "projects": ["alpha", "beta"],
        "messages_checked": checked,
        "cross_project_leaks": leaks,
        "failures": failures,
        "rss_delta_bytes": rss_delta_bytes,
        "restart_ok": restart_ok,
        "breaker_store_ok": breaker_store_ok,
    });
    if !errors.is_empty() {
        evidence["errors"] = json!(errors);
    }
    Ok(evidence)
}

fn main() -> ExitCode {
    let args = match parse_args() {
        Ok(args) => args,
        Err(err) => {
            eprintln!("soak_two_projects: {err}");
            return ExitCode::from(2);
        }
    };
    match run(&args) {
        Ok(evidence) => {
            let ok = evidence["ok"].as_bool().unwrap_or(false);
            println!("{evidence}");
            if ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        Err(err) => {
            eprintln!("soak_two_projects: {err}");
            ExitCode::from(1)
        }
    }
}
