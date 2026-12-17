//! Multi-project routes: isolation, circuit-breaker lifecycle, reset and auth.

use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{HeaderMap, Request, StatusCode},
    Router,
};
use gsd_failure::BreakerConfig;
use gsd_pool::ChatRuntimeConfig;
use gsd_server::projects::{ProjectConfig, ProjectRegistry};
use gsd_server::{router_with_projects, ServerConfig};
use serde_json::{json, Value};
use tower::ServiceExt;

async fn call_full(
    app: Router,
    method: &str,
    uri: &str,
    body: Option<Value>,
) -> (StatusCode, HeaderMap, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    let body = match body {
        Some(v) => {
            builder = builder.header("content-type", "application/json");
            Body::from(v.to_string())
        }
        None => Body::empty(),
    };
    let resp = app
        .oneshot(builder.body(body).expect("request builds"))
        .await
        .expect("router responds");
    let status = resp.status();
    let headers = resp.headers().clone();
    let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
        .await
        .expect("body collects");
    (
        status,
        headers,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

async fn call(app: Router, method: &str, uri: &str, body: Option<Value>) -> (StatusCode, Value) {
    let (status, _, value) = call_full(app, method, uri, body).await;
    (status, value)
}

/// Polls a project-scoped ticket until it leaves `pending` (bounded).
async fn result_of(app: &Router, project: &str, thread: &str, msg: &str) -> Value {
    for _ in 0..100 {
        let (status, v) = call(
            app.clone(),
            "GET",
            &format!("/v1/projects/{project}/threads/{thread}/messages/{msg}/result"),
            None,
        )
        .await;
        if status == StatusCode::OK {
            return v;
        }
        assert_eq!(status, StatusCode::ACCEPTED, "unexpected status {status}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!("ticket {project}/{thread}/{msg} never completed");
}

fn registry_with(max_threads: usize, threshold: u32, cooldown_ms: u64) -> Arc<ProjectRegistry> {
    let config = ProjectConfig {
        runtime: ChatRuntimeConfig {
            workers: 1,
            per_thread_queue: 4,
            dedupe_window: 8,
            max_threads,
            warm_pool_size: 1,
            drop_grace_ms: 50,
        },
        breaker: BreakerConfig {
            failure_threshold: threshold,
            cooldown: Duration::from_millis(cooldown_ms),
        },
        budget: None,
        ..ProjectConfig::default()
    };
    Arc::new(ProjectRegistry::new(config).expect("registry starts"))
}

#[tokio::test]
async fn projects_are_isolated_and_listed() {
    let app = router_with_projects(registry_with(4, 5, 1000), None, ServerConfig::default());
    for project in ["alpha", "beta"] {
        let (status, _) = call(
            app.clone(),
            "POST",
            &format!("/v1/projects/{project}/threads"),
            Some(json!({"id": "t1", "subagent_type": "coder"})),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED, "open {project}");
        let (status, body) = call(
            app.clone(),
            "POST",
            &format!("/v1/projects/{project}/threads/t1/messages"),
            Some(json!({"msg_id": "m1", "session_id": "s", "payload": format!("hello-{project}")})),
        )
        .await;
        assert_eq!(status, StatusCode::ACCEPTED, "submit {project}");
        assert_eq!(body["outcome"], "Enqueued");
    }
    assert_eq!(
        result_of(&app, "alpha", "t1", "m1").await["payload"],
        "hello-alpha"
    );
    assert_eq!(
        result_of(&app, "beta", "t1", "m1").await["payload"],
        "hello-beta"
    );

    // Deleting the thread in alpha leaves beta untouched.
    let (status, _) = call(app.clone(), "DELETE", "/v1/projects/alpha/threads/t1", None).await;
    assert_eq!(status, StatusCode::OK);
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/beta/threads/t1/messages",
        Some(json!({"msg_id": "m2", "session_id": "s", "payload": "still-beta"})),
    )
    .await;
    assert_eq!(status, StatusCode::ACCEPTED);
    assert_eq!(
        result_of(&app, "beta", "t1", "m2").await["payload"],
        "still-beta"
    );

    let (status, body) = call(app, "GET", "/v1/projects", None).await;
    assert_eq!(status, StatusCode::OK);
    let names: Vec<&str> = body["projects"]
        .as_array()
        .expect("array")
        .iter()
        .map(|p| p["name"].as_str().unwrap_or(""))
        .collect();
    assert!(names.contains(&"alpha"), "names: {names:?}");
    assert!(names.contains(&"beta"), "names: {names:?}");
    assert!(names.contains(&"default"), "names: {names:?}");
}

#[tokio::test]
async fn invalid_project_name_is_rejected_and_unknown_projects_are_created() {
    let app = router_with_projects(registry_with(4, 5, 1000), None, ServerConfig::default());
    let (status, body) = call(
        app.clone(),
        "POST",
        "/v1/projects/bad!name/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert_eq!(body["error"], "invalid project name");

    // Read-only lookups never create a project: an unknown name is 404.
    let (status, body) = call(app.clone(), "GET", "/v1/projects/fresh/circuit", None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["error"], "unknown project");
    // Opening a thread is the mutating path that creates the project.
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/fresh/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, body) = call(app.clone(), "GET", "/v1/projects/fresh/circuit", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "closed");
    let (status, body) = call(app, "GET", "/v1/projects", None).await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["projects"]
        .as_array()
        .unwrap()
        .iter()
        .any(|p| p["name"] == "fresh"));
}

#[tokio::test]
async fn project_registry_caps_project_count() {
    let config = ProjectConfig {
        runtime: ChatRuntimeConfig {
            workers: 1,
            per_thread_queue: 4,
            dedupe_window: 8,
            max_threads: 4,
            warm_pool_size: 1,
            drop_grace_ms: 50,
        },
        breaker: BreakerConfig::default(),
        budget: None,
        max_projects: 2,
    };
    let registry = Arc::new(ProjectRegistry::new(config).expect("registry starts"));
    let app = router_with_projects(registry, None, ServerConfig::default());
    // The default project already occupies one of the two slots.
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/p1/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, body) = call(
        app.clone(),
        "POST",
        "/v1/projects/p2/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(body["error"], "too many projects");
    // Unknown project reads stay 404 and allocate nothing.
    let (status, body) = call(app, "GET", "/v1/projects/p2/circuit", None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    assert_eq!(body["error"], "unknown project");
}

#[tokio::test]
async fn circuit_breaker_opens_denies_half_opens_and_closes() {
    let app = router_with_projects(registry_with(1, 2, 120), None, ServerConfig::default());
    let open = |id: &str| {
        let app = app.clone();
        let body = json!({"id": id, "subagent_type": "coder"});
        async move { call(app, "POST", "/v1/projects/p/threads", Some(body)).await }
    };

    let (status, _) = open("t1").await;
    assert_eq!(status, StatusCode::CREATED);

    // max_threads is 1: the next two opens hit Capacity and trip the breaker.
    let (status, _) = open("t2").await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS);
    let (status, _) = open("t3").await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS);

    let (status, body) = call(app.clone(), "GET", "/v1/projects/p/circuit", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "open");
    assert_eq!(body["failures_total"], 2);

    // The circuit refuses new work with 503 + Retry-After.
    let (status, headers, body) = call_full(
        app.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t4", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert!(headers.get("retry-after").is_some(), "missing Retry-After");
    assert!(body["error"]
        .as_str()
        .unwrap_or("")
        .contains("circuit breaker open"));
    assert!(body["retry_after_ms"].as_u64().is_some());

    tokio::time::sleep(Duration::from_millis(150)).await;
    // Half-open trial admitted on an existing thread; the pool accepts the submit
    // and the breaker records the success, closing the circuit.
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/p/threads/t1/messages",
        Some(json!({"msg_id": "m1", "session_id": "s", "payload": "after-cooldown"})),
    )
    .await;
    assert_eq!(status, StatusCode::ACCEPTED);
    let (status, body) = call(app, "GET", "/v1/projects/p/circuit", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["state"], "closed");
}

#[tokio::test]
async fn circuit_reset_closes_and_zeroes_counters() {
    let app = router_with_projects(registry_with(1, 1, 60_000), None, ServerConfig::default());
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t2", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS);
    let (_, body) = call(app.clone(), "GET", "/v1/projects/p/circuit", None).await;
    assert_eq!(body["state"], "open");

    let (status, body) = call(app.clone(), "POST", "/v1/projects/p/circuit/reset", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["reset"], true);
    let (_, body) = call(app, "GET", "/v1/projects/p/circuit", None).await;
    assert_eq!(body["state"], "closed");
    assert_eq!(body["failures_total"], 0);
    assert_eq!(body["rejections_total"], 0);
}

#[tokio::test]
async fn project_routes_require_bearer_when_token_set() {
    let registry = registry_with(4, 5, 1000);
    let app = router_with_projects(
        registry,
        Some(Arc::new("secret".to_string())),
        ServerConfig::default(),
    );
    let (status, body) = call(app.clone(), "GET", "/v1/projects", None).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
    assert_eq!(body["error"], "unauthorized");

    let req = Request::builder()
        .method("GET")
        .uri("/v1/projects")
        .header("authorization", "Bearer secret")
        .body(Body::empty())
        .unwrap();
    let resp = app.oneshot(req).await.unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
}

#[tokio::test]
async fn deleting_a_project_thread_closes_it_for_reopen() {
    let app = router_with_projects(registry_with(4, 5, 1000), None, ServerConfig::default());
    let (status, _) = call(
        app.clone(),
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, body) = call(app.clone(), "DELETE", "/v1/projects/p/threads/t1", None).await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["removed"].is_array());
    assert!(body["signalled"].is_array());
    // The project-scoped DELETE closes the thread, so the id can be opened again.
    let (status, _) = call(
        app,
        "POST",
        "/v1/projects/p/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
}

#[tokio::test]
async fn shutdown_all_drains_every_project() {
    let registry = registry_with(4, 5, 1000);
    let app = router_with_projects(registry.clone(), None, ServerConfig::default());
    let (status, _) = call(
        app,
        "POST",
        "/v1/projects/p1/threads",
        Some(json!({"id": "t1", "subagent_type": "coder"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let reports = registry.shutdown_all(Duration::from_millis(50));
    let names: Vec<&str> = reports.iter().map(|(name, _)| name.as_str()).collect();
    assert!(names.contains(&"default"));
    assert!(names.contains(&"p1"));
    assert_eq!(reports.len(), 2);
}
