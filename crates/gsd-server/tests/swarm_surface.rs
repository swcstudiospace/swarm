//! Swarm-surface round trip (PR-1, SPE-49769): dispatch validation at the
//! boundary, Task Store recording, state read-back, extended health, drain
//! refusal, and the fail-closed paths — all in-process over a scratch store.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
    Router,
};
use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::swarm_surface::{DispatchReq, SwarmConfig, SwarmSurface};
use gsd_server::{router_with_swarm, AcceptAllBudget, ServerConfig};
use serde_json::{json, Value};
use tower::ServiceExt;

const AGENTS_JSON: &str = r#"{
  "schema": "swarm.manifest.v1",
  "agents": [
    {"id": "A01", "capabilities": ["plan.schedule", "plan.decompose"]},
    {"id": "A05", "capabilities": ["code.write"]}
  ]
}"#;

fn pool() -> Arc<ChatPool> {
    let config = ChatRuntimeConfig {
        workers: 1,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 2,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    };
    Arc::new(ChatPool::new(config, Arc::new(AcceptAllBudget)).expect("pool starts"))
}

struct Scratch {
    dir: PathBuf,
    surface: Arc<SwarmSurface>,
    router: Router,
}

/// Keeps scratch directories distinct: parallel tests can read the same clock value.
static SCRATCH_SEQ: AtomicU64 = AtomicU64::new(0);

async fn scratch(max_in_flight: u32) -> Scratch {
    let dir = std::env::temp_dir().join(format!(
        "gsd-server-swarm-test-{}-{}",
        std::process::id(),
        SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::create_dir_all(&dir).expect("scratch dir");
    let agents_path = dir.join("agents.json");
    std::fs::write(&agents_path, AGENTS_JSON).expect("agents manifest");
    let config = SwarmConfig {
        store_path: dir.join("tasks.db"),
        agents_path,
        max_in_flight,
        drain_grace: Duration::from_millis(200),
    };
    let surface = SwarmSurface::open(config).await.expect("surface opens");
    let router = router_with_swarm(
        pool(),
        Some(Arc::new("test-token".to_string())),
        ServerConfig::default(),
        Some(surface.clone()),
    );
    Scratch {
        dir,
        surface,
        router,
    }
}

async fn call(
    router: Router,
    method: &str,
    uri: &str,
    body: Option<Value>,
    auth: bool,
) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    if auth {
        builder = builder.header("authorization", "Bearer test-token");
    }
    let body = match body {
        Some(value) => {
            builder = builder.header("content-type", "application/json");
            Body::from(value.to_string())
        }
        None => Body::empty(),
    };
    let request = builder.body(body).expect("request builds");
    let response = router.oneshot(request).await.expect("router responds");
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .expect("body collects");
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

async fn call_raw(router: Router, uri: &str, raw: &str) -> (StatusCode, Value) {
    let request = Request::builder()
        .method("POST")
        .uri(uri)
        .header("authorization", "Bearer test-token")
        .header("content-type", "application/json")
        .body(Body::from(raw.to_string()))
        .expect("request builds");
    let response = router.oneshot(request).await.expect("router responds");
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .expect("body collects");
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

fn dispatch_body(task_id: &str) -> Value {
    json!({
        "task_id": task_id,
        "correlation_id": "corr-test",
        "capability": "plan.schedule",
        "agent": "A01",
        "title": "surface test task",
        "acceptance": ["recorded in the store"]
    })
}

#[tokio::test]
async fn dispatch_records_task_and_get_reads_it_back() {
    let s = scratch(4).await;
    // Health carries the swarm slice while chat behaviour is unchanged.
    let (status, body) = call(s.router.clone(), "GET", "/health", None, false).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["status"], "ok");
    assert_eq!(body["swarm"]["dispatch"], "accepting");
    assert_eq!(body["swarm"]["max_in_flight"], 4);
    assert_eq!(body["swarm"]["drain_grace_s"], 0);

    // Auth applies to the swarm surface unchanged.
    let (status, _) = call(
        s.router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("SWU-http-1")),
        false,
    )
    .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    let (status, body) = call(
        s.router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("SWU-http-1")),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    assert_eq!(body["task_id"], "SWU-http-1");
    assert_eq!(body["state"], "PLANNED");

    let (status, body) = call(
        s.router.clone(),
        "GET",
        "/swarm/tasks/SWU-http-1",
        None,
        true,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "PLANNED");
    assert_eq!(body["correlation_id"], "corr-test");
    assert_eq!(body["agent_id"], "A01");
    assert_eq!(body["acceptance"], json!(["recorded in the store"]));

    // Duplicate dispatch is a typed conflict, not a silent success.
    let (status, body) = call(
        s.router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("SWU-http-1")),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["code"], "E_CONFLICT");

    // Unknown task reads as a typed 404.
    let (status, body) = call(s.router.clone(), "GET", "/swarm/tasks/SWU-nope", None, true).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["code"], "E_NOT_FOUND");
    let _ = std::fs::remove_dir_all(&s.dir);
}

#[tokio::test]
async fn malformed_body_is_a_typed_recorded_refusal() {
    let s = scratch(4).await;
    // Unparseable JSON: the extractor default would be a plain-text 400;
    // the surface must answer with its typed {error, code} body instead,
    // and record the refusal like every other one.
    let (status, body) = call_raw(s.router.clone(), "/swarm/dispatch", "{").await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["code"], "E_INPUT");
    // Valid JSON missing required fields hits the same typed refusal.
    let (status, body) = call_raw(
        s.router.clone(),
        "/swarm/dispatch",
        r#"{"task_id": "SWU-raw-1"}"#,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["code"], "E_INPUT");
    assert!(s
        .surface
        .refusal_log()
        .iter()
        .any(|r| r.contains("E_INPUT")));
    assert_eq!(s.surface.health().await.refusals, 2);
    let _ = std::fs::remove_dir_all(&s.dir);
}

#[tokio::test]
async fn boundary_validation_refuses_and_records() {
    let s = scratch(4).await;
    // Capability the agent does not offer: refused at the boundary.
    let mut bad = dispatch_body("SWU-bad-1");
    bad["capability"] = json!("code.write");
    let (status, body) = call(s.router.clone(), "POST", "/swarm/dispatch", Some(bad), true).await;
    assert_eq!(status, StatusCode::FORBIDDEN);
    assert_eq!(body["code"], "E_POLICY");

    // Path-shaped task id: refused, never becomes a path.
    let (status, body) = call(
        s.router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("../escape")),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["code"], "E_INPUT");

    // Illegal FSM transition requested at dispatch: refused + recorded,
    // and no task is created.
    let mut bad = dispatch_body("SWU-bad-2");
    bad["initial_transition"] = json!("DONE");
    let (status, body) = call(s.router.clone(), "POST", "/swarm/dispatch", Some(bad), true).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["code"], "E_CONTRACT");
    let (status, _) = call(
        s.router.clone(),
        "GET",
        "/swarm/tasks/SWU-bad-2",
        None,
        true,
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert!(s
        .surface
        .refusal_log()
        .iter()
        .any(|r| r.contains("E_CONTRACT")));
    let _ = std::fs::remove_dir_all(&s.dir);
}

#[tokio::test]
async fn transition_helper_enforces_fsm_and_audits() {
    let s = scratch(4).await;
    let req: DispatchReq = serde_json::from_value(dispatch_body("SWU-fsm-1")).unwrap();
    s.surface.dispatch(&req).await.expect("dispatch records");
    // PLANNED -> DONE is illegal: refused and recorded.
    let err = s
        .surface
        .transition("SWU-fsm-1", "DONE", "test")
        .await
        .unwrap_err();
    assert_eq!(err.code, "E_CONTRACT");
    assert!(s
        .surface
        .refusal_log()
        .iter()
        .any(|r| r.contains("illegal transition PLANNED -> DONE")));
    // PLANNED -> CLAIMED is legal and lands.
    let task = s
        .surface
        .transition("SWU-fsm-1", "CLAIMED", "test claim")
        .await
        .expect("legal move");
    assert_eq!(task.state, "CLAIMED");
    assert_eq!(task.attempt, 1); // a claim consumes an attempt, as in `TaskStore.transition`
    let _ = std::fs::remove_dir_all(&s.dir);
}

#[tokio::test]
async fn drain_refuses_new_dispatch_with_recorded_reason() {
    let s = scratch(4).await;
    let reason = s.surface.begin_drain();
    assert!(reason.contains("draining"));
    let (status, body) = call(
        s.router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("SWU-drain-1")),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["code"], "E_DRAINING");
    assert!(s
        .surface
        .refusal_log()
        .iter()
        .any(|r| r.contains("E_DRAINING")));
    let (status, body) = call(s.router.clone(), "GET", "/health", None, false).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["swarm"]["dispatch"], "draining");
    // Drain completes promptly with nothing in flight.
    assert_eq!(s.surface.wait_drained().await, 0);
    let _ = std::fs::remove_dir_all(&s.dir);
}

#[tokio::test]
async fn capacity_bound_refuses_beyond_limit() {
    // A 1-slot surface: issue dispatches concurrently so the slot is
    // actually held while its siblings arrive. Every dispatch runs its
    // synchronous admission check on first poll, and the one admitted
    // dispatch then suspends inside the Task Store write (SQLite I/O)
    // while the rest observe `in_flight > max` and are refused — a
    // sequential single dispatch here never reaches the bound.
    let s = scratch(1).await;
    let reqs: Vec<DispatchReq> = (0..8)
        .map(|i| serde_json::from_value(dispatch_body(&format!("SWU-cap-{i}"))).unwrap())
        .collect();
    let mut handles = Vec::new();
    for r in &reqs {
        let surface = s.surface.clone();
        let r = r.clone();
        handles.push(tokio::spawn(async move { surface.dispatch(&r).await }));
    }
    let mut outcomes = Vec::new();
    for h in handles {
        outcomes.push(h.await.expect("dispatch task panicked"));
    }
    let ok = outcomes.iter().filter(|o| o.is_ok()).count();
    let refused = outcomes
        .iter()
        .filter_map(|o| o.as_ref().err())
        .filter(|e| e.code == "E_CAPACITY")
        .count();
    assert!(ok == 1, "exactly one dispatch fits");
    assert!(refused >= 1, "dispatches beyond the bound are refused");
    assert_eq!(ok + refused, 8, "no other refusal kind leaks in");
    assert_eq!(s.surface.health().await.max_in_flight, 1);
    assert!(
        s.surface
            .refusal_log()
            .iter()
            .any(|r| r.contains("E_CAPACITY")),
        "capacity refusals are recorded"
    );
    let _ = std::fs::remove_dir_all(&s.dir);
}
