//! Standalone HTTP server over [`gsd_pool::ChatPool`].
//!
//! Binds `127.0.0.1:$GSD_SERVER_PORT` (default `7878`) and serves the routes
//! defined by [`gsd_server::router_with_projects_and_swarm`]. A non-empty
//! `GSD_SERVER_TOKEN` is required: the binary fails fast without one rather
//! than serving unauthenticated, since [`AcceptAllBudget`](gsd_server::AcceptAllBudget)
//! is only safe behind bearer auth. This binary reads no signing keys and
//! no key material of any kind. Environment variables read:
//! `GSD_SERVER_PORT`, `GSD_SERVER_TOKEN`, `GSD_SERVER_WORKER_THREADS`,
//! `GSD_POOL_WORKERS`, `GSD_SERVER_MAX_IN_FLIGHT`,
//! `GSD_CIRCUIT_FAILURE_THRESHOLD` (default 5, >= 1),
//! `GSD_CIRCUIT_COOLDOWN_MS` (default 30000), plus the `SWARM_*` variables
//! read by [`SwarmConfig::from_env`].

use std::sync::Arc;
use std::time::Duration;

use gsd_failure::BreakerConfig;
use gsd_pool::ChatRuntimeConfig;
use gsd_server::projects::{ProjectConfig, ProjectRegistry};
use gsd_server::{router_with_projects_and_swarm, ServerConfig, SwarmConfig, SwarmSurface};

/// Upper bound on `--worker-threads` / `GSD_SERVER_WORKER_THREADS`.
const MAX_WORKER_THREADS: usize = 512;

/// Reads a positive integer setting: CLI `--<flag> N` wins over the env var.
fn setting(flag: &str, env: &str) -> Result<Option<usize>, String> {
    let args: Vec<String> = std::env::args().collect();
    let raw = match args.iter().position(|a| a == flag) {
        Some(i) => Some(
            args.get(i + 1)
                .cloned()
                .ok_or_else(|| format!("{flag} requires a value"))?,
        ),
        None => std::env::var(env).ok(),
    };
    raw.map(|v| {
        v.parse::<usize>()
            .ok()
            .filter(|n| *n >= 1)
            .ok_or_else(|| format!("invalid {flag}/{env} {v:?}: expected an integer >= 1"))
    })
    .transpose()
}

/// Reads a non-negative integer setting: CLI `--<flag> N` wins over the env var.
fn setting_u64(flag: &str, env: &str) -> Result<Option<u64>, String> {
    let args: Vec<String> = std::env::args().collect();
    let raw = match args.iter().position(|a| a == flag) {
        Some(i) => Some(
            args.get(i + 1)
                .cloned()
                .ok_or_else(|| format!("{flag} requires a value"))?,
        ),
        None => std::env::var(env).ok(),
    };
    raw.map(|v| {
        v.parse::<u64>()
            .map_err(|_| format!("invalid {flag}/{env} {v:?}: expected an integer >= 0"))
    })
    .transpose()
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let threads = setting("--worker-threads", "GSD_SERVER_WORKER_THREADS")?
        .unwrap_or_else(|| std::thread::available_parallelism().map_or(1, |n| n.get()));
    if threads > MAX_WORKER_THREADS {
        return Err(format!("worker threads {threads} exceeds cap {MAX_WORKER_THREADS}").into());
    }
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(threads)
        .thread_name("gsd-server")
        .enable_all()
        .build()?
        .block_on(run(threads))
}

async fn run(threads: usize) -> Result<(), Box<dyn std::error::Error>> {
    // Pool workers default to the runtime thread count so submit-side
    // parallelism matches request-side parallelism.
    let workers = setting("--pool-workers", "GSD_POOL_WORKERS")?.unwrap_or(threads);
    let config = ChatRuntimeConfig {
        workers,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 2 * workers.max(1),
        warm_pool_size: 1,
        drop_grace_ms: 100,
    };
    let mut server_config = ServerConfig::default();
    if let Some(n) = setting("--max-in-flight", "GSD_SERVER_MAX_IN_FLIGHT")? {
        server_config.max_in_flight = n;
    }
    server_config.validate()?;
    let failure_threshold = setting(
        "--circuit-failure-threshold",
        "GSD_CIRCUIT_FAILURE_THRESHOLD",
    )?
    .unwrap_or(5);
    let failure_threshold = u32::try_from(failure_threshold)
        .map_err(|_| format!("GSD_CIRCUIT_FAILURE_THRESHOLD {failure_threshold} exceeds u32"))?;
    if failure_threshold == 0 {
        return Err(
            "GSD_CIRCUIT_FAILURE_THRESHOLD/--circuit-failure-threshold must be >= 1".into(),
        );
    }
    let cooldown_ms =
        setting_u64("--circuit-cooldown-ms", "GSD_CIRCUIT_COOLDOWN_MS")?.unwrap_or(30_000);
    let project_config = ProjectConfig {
        runtime: config,
        breaker: BreakerConfig {
            failure_threshold,
            cooldown: Duration::from_millis(cooldown_ms),
        },
        budget: None,
        ..ProjectConfig::default()
    };
    let registry = Arc::new(ProjectRegistry::new(project_config)?);

    let port: u16 = match std::env::var("GSD_SERVER_PORT") {
        Ok(value) => value
            .parse()
            .map_err(|e| format!("invalid GSD_SERVER_PORT {value:?}: {e}"))?,
        Err(std::env::VarError::NotPresent) => 7878,
        Err(e) => return Err(Box::<dyn std::error::Error>::from(e)),
    };
    // The standalone binary always requires bearer auth: fail fast when the
    // token is unset or empty instead of serving unauthenticated.
    let token = std::env::var("GSD_SERVER_TOKEN")
        .ok()
        .filter(|s| !s.is_empty());
    let Some(token) = token else {
        return Err("GSD_SERVER_TOKEN must be set to a non-empty value".into());
    };
    // Swarm surface (PR-1): SWARM_* config, fail-closed — a server that
    // cannot open the Task Store or the agents manifest does not start,
    // rather than accepting dispatches it cannot record.
    let swarm_config = SwarmConfig::from_env()?;
    let drain_grace = swarm_config.drain_grace;
    let swarm = SwarmSurface::open(swarm_config).await?;
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", port)).await?;
    tracing::info!(port, threads, workers, "gsd-server listening");
    axum::serve(
        listener,
        router_with_projects_and_swarm(
            Arc::clone(&registry),
            Some(Arc::new(token)),
            server_config,
            Some(swarm.clone()),
        ),
    )
    .with_graceful_shutdown(async move {
        let _ = tokio::signal::ctrl_c().await;
        // Drain begins: new swarm dispatches are refused with a recorded
        // reason; in-flight dispatches finish or hit the grace bound.
        let reason = swarm.begin_drain();
        tracing::info!(reason, "swarm surface draining");
        let remaining = swarm.wait_drained().await;
        if remaining > 0 {
            tracing::warn!(
                remaining,
                grace_s = drain_grace.as_secs(),
                "swarm drain grace elapsed with dispatches still in flight;                  they are cancelled cooperatively by shutdown"
            );
        }
    })
    .await?;
    // Serve has drained in-flight requests and stopped accepting new ones.
    // Shut every project's pool down with a short grace so running messages can
    // finish (or are reported), then log each report's counts before exit.
    registry
        .shutdown_all(Duration::from_secs(5))
        .into_iter()
        .for_each(|(name, report)| {
            tracing::info!(
                project = %name,
                flushed = report.flushed.len(),
                dropped = report.dropped.len(),
                abandoned = report.abandoned.len(),
                cancelled = report.cancelled.len(),
                "gsd-server pool drained on shutdown"
            );
        });
    Ok(())
}
