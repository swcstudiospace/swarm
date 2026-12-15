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

use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::{router_with_token, AcceptAllBudget};

#[tokio::main(flavor = "multi_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    // The smallest valid pool: one worker, matching the pool lifecycle test's
    // own config. A deployment that needs more threads edits this literal.
    let config = ChatRuntimeConfig {
        workers: 1,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 2,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    };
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
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", port)).await?;
    tracing::info!(port, "gsd-server listening");
    axum::serve(listener, router_with_token(pool, Some(Arc::new(token)))).await?;
    Ok(())
}
