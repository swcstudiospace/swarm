//! State Store for GSD-Core
//!
//! Versioned, branchable, mergeable session state with conflict resolution.

pub mod correlation_ref;
pub mod handover_link;
pub mod session_create;
pub mod session_dispatch;
pub mod session_join;
pub mod session_teardown;
pub mod worktree_registry;

pub use session_create::{
    bind_thread, create_session, initial_snapshot, CreateError, CreateResult, ThreadBinding,
    MAX_THREADS_PER_SESSION, PHASE_KEY, TASK_KEY,
};
pub use session_dispatch::{
    admit_thread, dispatch_session, handoff_thread, DispatchError, DispatchResult,
};
pub use session_join::{
    cancel_channel, cancel_marker_key, collect_matrix_completions, collect_nexus_completions,
    CancelControl, CancelMarker, CancelSignal, CancelTiming, CompletionLedger, Emit,
    JoinCompletion, JoinContext, JoinError, JoinKey, JoinResult, StageEmit, TerminalReason,
    CANCEL_GRACE, TERMINAL_REASON_KEY,
};
pub use session_teardown::{
    teardown_thread, Amounts, Disposition, Placement, Teardown, TeardownError, TeardownReport,
    TeardownResult,
};
use std::sync::Arc;
pub use worktree_registry::{
    dry_run_worktree_reaper, reaper_report_event, ReaperDecision, ReaperEntry, ReaperReport,
    WorktreeError, WorktreeLifecycle, WorktreeProbe, WorktreeRecord, WorktreeRegistry,
    DELETION_FOLLOW_UP, DRY_RUN_ONLY, IDLE_THRESHOLD_SECS,
};

/// Result type for state store operations
pub type StateResult<T> = std::result::Result<T, StateError>;

/// State store errors
#[derive(Debug, thiserror::Error)]
pub enum StateError {
    #[error("Session not found: {0}")]
    SessionNotFound(String),
    #[error("Branch not found: {0}")]
    BranchNotFound(String),
    #[error("Checkpoint not found: {0}")]
    CheckpointNotFound(String),
    #[error("Conflict: {0}")]
    Conflict(String),
    #[error("Storage error: {0}")]
    Storage(String),
    #[error("Serialization error: {0}")]
    Serialization(#[from] gsd_serde::SerdeError),
    #[error("Backend error: {0}")]
    Backend(String),
    #[error("Conflict during merge: {0}")]
    MergeConflict(String),
    #[error("Other: {0}")]
    Other(String),
}

impl From<anyhow::Error> for StateError {
    fn from(e: anyhow::Error) -> Self {
        StateError::Other(e.to_string())
    }
}

/// State store configuration
#[derive(Debug, Clone)]
pub struct StateConfig {
    pub backend: BackendType,
    pub postgres_url: Option<String>,
    pub sqlite_path: Option<String>,
    pub s3_bucket: Option<String>,
    pub redis_url: Option<String>,
    pub checkpoint_interval_secs: u64,
    pub max_checkpoints: usize,
    pub enable_branching: bool,
}

impl Default for StateConfig {
    fn default() -> Self {
        Self {
            backend: BackendType::Sqlite,
            postgres_url: None,
            sqlite_path: Some("./gsd_state.db".to_string()),
            s3_bucket: None,
            redis_url: None,
            checkpoint_interval_secs: 60,
            max_checkpoints: 100,
            enable_branching: true,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BackendType {
    Postgres,
    Sqlite,
    S3,
    Redis,
    Memory,
}

/// State store trait for pluggable backends
#[async_trait::async_trait]
pub trait StateBackend: Send + Sync {
    async fn get_session(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
    ) -> StateResult<gsd_proto::gsd::v1::SessionState>;
    async fn put_session(&self, session: &gsd_proto::gsd::v1::SessionState) -> StateResult<()>;
    async fn delete_session(&self, session_id: &gsd_proto::gsd::v1::SessionId) -> StateResult<()>;
    async fn list_sessions(&self) -> StateResult<Vec<gsd_proto::gsd::v1::SessionId>>;
    async fn create_branch(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        branch: &gsd_proto::gsd::v1::Branch,
    ) -> StateResult<()>;
    async fn merge_branch(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        source: &str,
        target: &str,
    ) -> StateResult<()>;
    async fn create_checkpoint(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        checkpoint: &gsd_proto::gsd::v1::Checkpoint,
    ) -> StateResult<()>;
    async fn get_checkpoint(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        checkpoint_id: &str,
    ) -> StateResult<gsd_proto::gsd::v1::Checkpoint>;
    async fn list_checkpoints(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        limit: u32,
        offset: u32,
    ) -> StateResult<Vec<gsd_proto::gsd::v1::Checkpoint>>;
    async fn append_event(&self, event: &gsd_proto::gsd::v1::StateEvent) -> StateResult<()>;
    async fn watch_events(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
        since: Option<prost_types::Timestamp>,
    ) -> StateResult<Vec<gsd_proto::gsd::v1::StateEvent>>;
}

/// State store
pub struct StateStore {
    cache:
        Arc<dashmap::DashMap<String, Arc<parking_lot::RwLock<gsd_proto::gsd::v1::SessionState>>>>,
    metrics: Arc<StateMetrics>,
    /// Status surface for the worktree reaper: the latest dry-run [`ReaperReport`].
    ///
    /// Written by [`StateStore::publish_reaper_report`], read by
    /// [`StateStore::last_reaper_report`]. The per-entry verdicts also travel
    /// on the crate's event hook ([`StateBackend::append_event`]) via
    /// [`reaper_report_event`].
    last_reaper_report: Arc<parking_lot::RwLock<Option<Arc<ReaperReport>>>>,
}

impl StateStore {
    pub async fn new(_config: StateConfig) -> StateResult<Self> {
        Ok(Self {
            cache: Arc::new(dashmap::DashMap::new()),
            metrics: Arc::new(StateMetrics),
            last_reaper_report: Arc::new(parking_lot::RwLock::new(None)),
        })
    }

    pub async fn get_session(
        &self,
        session_id: &gsd_proto::gsd::v1::SessionId,
    ) -> StateResult<gsd_proto::gsd::v1::SessionState> {
        self.cache
            .get(&session_id.value)
            .map(|entry| entry.read().clone())
            .ok_or_else(|| StateError::SessionNotFound(session_id.value.clone()))
    }

    pub async fn put_session(&self, session: &gsd_proto::gsd::v1::SessionState) -> StateResult<()> {
        let key = session
            .session_id
            .as_ref()
            .ok_or_else(|| StateError::Other("SessionState.session_id is missing".to_string()))?
            .value
            .clone();
        self.cache
            .insert(key, Arc::new(parking_lot::RwLock::new(session.clone())));
        Ok(())
    }

    pub fn metrics(&self) -> &StateMetrics {
        &self.metrics
    }

    /// Publish a dry-run [`ReaperReport`] to the status surface.
    pub fn publish_reaper_report(&self, report: ReaperReport) {
        *self.last_reaper_report.write() = Some(Arc::new(report));
    }

    /// The latest published dry-run [`ReaperReport`], if any.
    pub fn last_reaper_report(&self) -> Option<Arc<ReaperReport>> {
        self.last_reaper_report.read().clone()
    }
}
pub struct StateMetrics;

#[cfg(test)]
mod tests {
    //! Characterization tests for the merge/conflict behavior that EXISTS in this crate.
    //!
    //! `StateBackend` declares `create_branch` and `merge_branch`, and `StateError` carries
    //! `MergeConflict` and `Conflict`, but no backend implements the trait and nothing in the
    //! workspace constructs those variants: the branch/merge path is a declared surface only, so
    //! it cannot be exercised and no conflict decision is invented here. What this crate actually
    //! implements is the [`StateStore`] session cache: a put stores one whole snapshot per session
    //! id, a second put under the same id replaces it last-write-wins (the de facto decision for
    //! two versions of one session), and distinct session ids are independent. These tests pin
    //! that behavior. The exercised dedup/merge path of the session join lives in `session_join`
    //! (`CompletionLedger`), which has its own tests.

    use super::*;
    use gsd_proto::gsd::v1::{SessionId, SessionState};

    fn session(id: &str, version: &str) -> SessionState {
        SessionState {
            session_id: Some(SessionId {
                value: id.to_string(),
            }),
            version: version.to_string(),
            ..Default::default()
        }
    }

    async fn stored_version(store: &StateStore, id: &str) -> String {
        store
            .get_session(&SessionId {
                value: id.to_string(),
            })
            .await
            .expect("session exists")
            .version
    }

    #[tokio::test]
    async fn a_put_snapshot_is_returned_by_get() {
        let store = StateStore::new(StateConfig::default())
            .await
            .expect("store builds");
        let state = session("s1", "v1");

        store
            .put_session(&state)
            .await
            .expect("put accepts a session");
        let got = store
            .get_session(&SessionId {
                value: "s1".to_string(),
            })
            .await
            .expect("a stored session is returned");
        assert_eq!(got, state);
    }

    #[tokio::test]
    async fn a_second_put_replaces_the_snapshot_last_write_wins() {
        let store = StateStore::new(StateConfig::default())
            .await
            .expect("store builds");
        store
            .put_session(&session("s1", "v1"))
            .await
            .expect("first put");
        store
            .put_session(&session("s1", "v2"))
            .await
            .expect("second put");

        // Two versions of one session do not conflict: the later write replaces the earlier one.
        assert_eq!(stored_version(&store, "s1").await, "v2");
    }

    #[tokio::test]
    async fn distinct_session_ids_hold_independent_snapshots() {
        let store = StateStore::new(StateConfig::default())
            .await
            .expect("store builds");
        store
            .put_session(&session("s1", "v1"))
            .await
            .expect("put s1");
        store
            .put_session(&session("s2", "v2"))
            .await
            .expect("put s2");
        store
            .put_session(&session("s1", "v1b"))
            .await
            .expect("put s1 again");

        // Divergent sessions never see each other's writes.
        assert_eq!(stored_version(&store, "s1").await, "v1b");
        assert_eq!(stored_version(&store, "s2").await, "v2");
    }

    #[tokio::test]
    async fn a_put_without_session_id_is_refused_and_stores_nothing() {
        let store = StateStore::new(StateConfig::default())
            .await
            .expect("store builds");
        let stateless = SessionState::default();

        match store.put_session(&stateless).await {
            Err(StateError::Other(message)) => {
                assert!(message.contains("session_id"), "{message} names the field");
            }
            other => panic!("expected Other naming session_id, got {other:?}"),
        }
        assert!(
            store
                .get_session(&SessionId {
                    value: String::new(),
                })
                .await
                .is_err(),
            "the refused put stored nothing"
        );
    }

    #[tokio::test]
    async fn get_of_an_unknown_session_names_the_session() {
        let store = StateStore::new(StateConfig::default())
            .await
            .expect("store builds");

        match store
            .get_session(&SessionId {
                value: "never-put".to_string(),
            })
            .await
        {
            Err(StateError::SessionNotFound(message)) => {
                assert!(message.contains("never-put"), "{message} names the session");
            }
            other => panic!("expected SessionNotFound, got {other:?}"),
        }
    }
}
