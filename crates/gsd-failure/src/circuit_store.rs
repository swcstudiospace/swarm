//! Durable breaker store: atomic JSON persistence for [`crate::circuit::BreakerRecord`]s.
//!
//! A store owns one file of sorted breaker records. Saves write a sibling temporary file and
//! rename it over the target so a reader never observes a partial file. Loading a missing file
//! yields an empty list; a corrupt file is an error, never silently reset.

use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use crate::circuit::{BreakerConfig, BreakerRecord, BreakerRegistry};

/// Process-wide counter making every save's temporary filename unique to the call, even when
/// two threads in the same process save concurrently.
static SAVE_COUNTER: AtomicU64 = AtomicU64::new(0);

/// File-backed store of durable breaker records.
#[derive(Debug, Clone)]
pub struct BreakerStore {
    path: PathBuf,
}

impl BreakerStore {
    /// Creates a store backed by `path` (the file does not need to exist yet).
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }

    /// The file this store reads and writes.
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Loads every record. A missing file is an empty store; unreadable or invalid JSON is an error.
    pub fn load(&self) -> io::Result<Vec<BreakerRecord>> {
        match fs::read_to_string(&self.path) {
            Ok(text) => serde_json::from_str(&text)
                .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err)),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(Vec::new()),
            Err(err) => Err(err),
        }
    }

    /// Atomically persists `records` (sorted by key) to the store file.
    pub fn save_records(&self, records: &[BreakerRecord]) -> io::Result<()> {
        if let Some(parent) = self.path.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent)?;
            }
        }
        let mut sorted = records.to_vec();
        sorted.sort_by(|a, b| a.key.cmp(&b.key));
        let encoded = serde_json::to_vec_pretty(&sorted)
            .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
        let file_name = self
            .path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned())
            .unwrap_or_else(|| "breakers.json".to_string());
        let unique = SAVE_COUNTER.fetch_add(1, Ordering::Relaxed);
        let tmp = self
            .path
            .with_file_name(format!(".{file_name}.{}.{unique}.tmp", std::process::id()));
        let outcome = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp)
            .and_then(|mut f| f.write_all(&encoded))
            .and_then(|()| fs::rename(&tmp, &self.path));
        if outcome.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        outcome
    }

    /// Exports `registry` and atomically saves it.
    pub fn save(&self, registry: &BreakerRegistry) -> io::Result<()> {
        self.save_records(&registry.export_records())
    }

    /// Loads the store and builds a registry for `config`. Corrupt files fail closed.
    pub fn load_into(&self, config: BreakerConfig) -> io::Result<BreakerRegistry> {
        let records = self.load()?;
        Ok(BreakerRegistry::from_records(config, &records))
    }
}
