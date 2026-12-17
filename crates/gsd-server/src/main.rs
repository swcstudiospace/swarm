//! Standalone HTTP server over [`gsd_pool::ChatPool`].
//!
//! Binds `127.0.0.1:$GSD_SERVER_PORT` (default `7878`) and serves the routes
//! defined by [`gsd_server::router_with_token`]. A non-empty
//! `GSD_SERVER_TOKEN` is required: the binary fails fast without one rather
//! than serving unauthenticated, since [`AcceptAllBudget`](gsd_server::AcceptAllBudget)
//! is only safe behind bearer auth. This binary reads no signing keys and
//! no key material of any kind; the only environment variables it reads are
//! the listen port and the bearer token.

use std::sync::Arc;
use std::time::Duration;

use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::{router_with_swarm, AcceptAllBudget, ServerConfig, SwarmConfig, SwarmSurface};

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
    let pool = Arc::new(ChatPool::new(config, Arc::new(AcceptAllBudget))?);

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
        router_with_swarm(
            pool.clone(),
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
    // Shut the pool down with a short grace so running messages can finish
    // (or are reported), then log the report counts field-wise before exit.
    let report = pool.shutdown(Duration::from_secs(5));
    tracing::info!(
        flushed = report.flushed.len(),
        dropped = report.dropped.len(),
        abandoned = report.abandoned.len(),
        cancelled = report.cancelled.len(),
        "gsd-server pool drained on shutdown"
    );
    Ok(())
}
