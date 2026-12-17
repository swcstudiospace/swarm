//! Readiness vs liveness (`/ready`, `/health`) and the swarm transition route.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
    Router,
};
use gsd_failure::BreakerConfig;
use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::projects::{ProjectConfig, ProjectRegistry};
use gsd_server::swarm_surface::{SwarmConfig, SwarmSurface};
use gsd_server::{
    router_with_projects, router_with_projects_and_swarm, router_with_swarm, AcceptAllBudget,
    ServerConfig,
};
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
}

async fn scratch() -> Scratch {
    let dir = std::env::temp_dir().join(format!(
        "gsd-server-readiness-test-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).expect("scratch dir");
    let agents_path = dir.join("agents.json");
    std::fs::write(&agents_path, AGENTS_JSON).expect("agents manifest");
    let config = SwarmConfig {
        store_path: dir.join("tasks.db"),
        agents_path,
        max_in_flight: 4,
        drain_grace: Duration::from_millis(200),
    };
    let surface = SwarmSurface::open(config).await.expect("surface opens");
    Scratch { dir, surface }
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

fn dispatch_body(task_id: &str) -> Value {
    json!({
        "task_id": task_id,
        "correlation_id": "corr-test",
        "capability": "plan.schedule",
        "agent": "A01",
        "title": "transition test task",
        "acceptance": ["recorded in the store"]
    })
}

#[tokio::test]
async fn ready_is_200_without_auth_when_no_circuit_is_open() {
    let s = scratch().await;
    let router = router_with_swarm(
        pool(),
        Some(Arc::new("test-token".to_string())),
        ServerConfig::default(),
        Some(s.surface.clone()),
    );
    let (status, body) = call(router, "GET", "/ready", None, false).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["status"], "ready");
    assert_eq!(body["degraded"], false);
    assert_eq!(body["open_circuits"], json!([]));
    assert!(body["projects"].as_u64().unwrap() >= 1);
}

#[tokio::test]
async fn readiness_degrades_to_503_when_a_project_circuit_is_open_while_health_stays_200() {
    let s = scratch().await;
    let config = ProjectConfig {
        runtime: ChatRuntimeConfig {
            workers: 1,
            per_thread_queue: 1,
            dedupe_window: 4,
            max_threads: 1,
            warm_pool_size: 1,
            drop_grace_ms: 50,
        },
        breaker: BreakerConfig {
            failure_threshold: 1,
            cooldown: Duration::from_secs(60),
        },
        budget: None,
        ..ProjectConfig::default()
    };
    let registry = Arc::new(ProjectRegistry::new(config).expect("registry starts"));
    let router = router_with_projects_and_swarm(
        registry,
        None,
        ServerConfig::default(),
        Some(s.surface.clone()),
    );
    let (status, _) = call(
        router.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
        false,
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    // max_threads is 1: the second open hits Capacity, which counts as a failure and opens the circuit.
    let (status, _) = call(
        router.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t2", "subagent_type": "coder"})),
        false,
    )
    .await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS);

    let (status, body) = call(router.clone(), "GET", "/ready", None, false).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["status"], "degraded");
    assert_eq!(body["degraded"], true);
    assert_eq!(body["open_circuits"], json!(["p"]));

    let (status, body) = call(router, "GET", "/health", None, false).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["status"], "ok");
}

#[tokio::test]
async fn transition_route_validates_auth_and_applies_legal_moves() {
    let s = scratch().await;
    let router = router_with_swarm(
        pool(),
        Some(Arc::new("test-token".to_string())),
        ServerConfig::default(),
        Some(s.surface.clone()),
    );

    // Auth is required.
    let (status, _) = call(
        router.clone(),
        "POST",
        "/swarm/tasks/SWU-tr-1/transition",
        Some(json!({"to_state": "CLAIMED"})),
        false,
    )
    .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    // Dispatch a task so it exists in the store.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/swarm/dispatch",
        Some(dispatch_body("SWU-tr-1")),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    assert_eq!(body["state"], "PLANNED");

    // Unknown task -> 404 typed error.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/swarm/tasks/SWU-tr-missing/transition",
        Some(json!({"to_state": "CLAIMED"})),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["code"], "E_NOT_FOUND");

    // Legal moves: PLANNED -> CLAIMED -> IN_PROGRESS.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/swarm/tasks/SWU-tr-1/transition",
        Some(json!({"to_state": "CLAIMED", "reason": "test claim"})),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["task_id"], "SWU-tr-1");
    assert_eq!(body["state"], "CLAIMED");

    let (status, body) = call(
        router.clone(),
        "POST",
        "/swarm/tasks/SWU-tr-1/transition",
        Some(json!({"to_state": "IN_PROGRESS"})),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "IN_PROGRESS");

    // Illegal move: IN_PROGRESS -> PLANNED is refused with E_CONTRACT and changes nothing.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/swarm/tasks/SWU-tr-1/transition",
        Some(json!({"to_state": "PLANNED"})),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["code"], "E_CONTRACT");

    let (status, body) = call(router, "GET", "/swarm/tasks/SWU-tr-1", None, true).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "IN_PROGRESS");
    let _ = s.dir;
}

#[tokio::test]
async fn transition_route_is_503_when_router_has_no_swarm_surface() {
    let router = router_with_projects(
        Arc::new(
            ProjectRegistry::new(ProjectConfig {
                runtime: ChatRuntimeConfig::default(),
                breaker: BreakerConfig::default(),
                budget: None,
                ..ProjectConfig::default()
            })
            .expect("registry starts"),
        ),
        None,
        ServerConfig::default(),
    );
    let (status, body) = call(
        router,
        "POST",
        "/swarm/tasks/SWU-x/transition",
        Some(json!({"to_state": "CLAIMED"})),
        true,
    )
    .await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["code"], "E_UNAVAILABLE");
}
