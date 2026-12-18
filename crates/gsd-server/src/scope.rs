//! Project isolation core (Wave 8): validated [`ProjectId`] with no implicit default, admission-
//! minted [`ProjectScope`] handles, canonical project roots that reject symlink escape, and typed
//! cross-project rejections.
//!
//! `ProjectId` intentionally implements no `Default`: an absent project identity is a compile-time
//! error, never a silent `"default"` fallback. A [`ProjectScope`] can only be minted through
//! [`ScopeAdmission::admit`]. Every path helper canonicalizes existing components and refuses
//! symlinks that escape the canonical base root.

use std::fmt;
use std::path::{Component, Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::projects::{valid_project_name, ProjectError};

/// Validated project identifier. No `Default` implementation on purpose.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct ProjectId(String);

impl ProjectId {
    /// Parses and validates a project id, returning `E-INPUT` on an unsafe name.
    pub fn parse(raw: &str) -> Result<Self, ProjectError> {
        if valid_project_name(raw) {
            Ok(Self(raw.to_string()))
        } else {
            Err(ProjectError::InvalidInput(
                "invalid project name".to_string(),
            ))
        }
    }

    /// The validated project name.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for ProjectId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl TryFrom<String> for ProjectId {
    type Error = ProjectError;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        Self::parse(&value)
    }
}

impl From<ProjectId> for String {
    fn from(value: ProjectId) -> Self {
        value.0
    }
}

/// Authority that mints [`ProjectScope`] handles. Cloneable and cheap; each registry owns one.
///
/// Intentionally has no `Default` and no public constructor: only [`crate::projects::ProjectRegistry`]
/// may create an admission authority and mint scopes. External callers obtain scopes from
/// `Project::scope()`.
#[derive(Debug, Clone, Copy)]
pub struct ScopeAdmission {
    _private: (),
}

impl ScopeAdmission {
    /// Creates a new admission authority (crate-only).
    pub(crate) fn new() -> Self {
        Self { _private: () }
    }

    /// Mints the scope handle for `project` (crate-only; called by `ProjectRegistry`).
    pub(crate) fn admit(&self, project: ProjectId) -> ProjectScope {
        ProjectScope {
            project,
            _minted: (),
        }
    }
}

/// Admission-minted handle authorizing access to exactly one project's resources.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectScope {
    project: ProjectId,
    _minted: (),
}

impl ProjectScope {
    /// The project this scope authorizes.
    pub fn project(&self) -> &ProjectId {
        &self.project
    }

    /// The project name as a string slice.
    pub fn project_name(&self) -> &str {
        self.project.as_str()
    }

    /// Returns true when `project` is the scope's project.
    pub fn authorizes(&self, project: &ProjectId) -> bool {
        &self.project == project
    }

    /// Typed cross-project rejection when `other` is not the scoped project.
    pub fn authorize(&self, other: &ProjectId) -> Result<(), ProjectError> {
        if self.authorizes(other) {
            Ok(())
        } else {
            Err(ProjectError::CrossProject {
                expected: self.project.as_str().to_string(),
                actual: other.as_str().to_string(),
            })
        }
    }

    /// Resolves the canonical project root under `base_root`, rejecting symlink escape.
    pub fn resolve_project_root(&self, base_root: &Path) -> Result<PathBuf, ProjectError> {
        resolve_project_root(base_root, &self.project)
    }

    /// Resolves a relative path under the canonical project root, rejecting absolute paths,
    /// parent traversal and symlink escapes.
    pub fn resolve_relative(
        &self,
        base_root: &Path,
        relative: &Path,
    ) -> Result<PathBuf, ProjectError> {
        let root = self.resolve_project_root(base_root)?;
        if relative.is_absolute() {
            return Err(ProjectError::ScopeEscape(
                "absolute paths are not allowed in a project scope".to_string(),
            ));
        }
        let mut current = root.clone();
        for component in relative.components() {
            match component {
                Component::CurDir => {}
                Component::Normal(part) => {
                    current.push(part);
                    match std::fs::symlink_metadata(&current) {
                        Ok(meta) if meta.file_type().is_symlink() => {
                            return Err(ProjectError::ScopeEscape(format!(
                                "path component {current:?} is a symlink"
                            )));
                        }
                        Ok(_) => {
                            let canonical = std::fs::canonicalize(&current).map_err(|err| {
                                ProjectError::ScopeEscape(format!(
                                    "cannot canonicalize {current:?}: {err}"
                                ))
                            })?;
                            if !canonical.starts_with(&root) {
                                return Err(ProjectError::ScopeEscape(format!(
                                    "path component {current:?} escapes project root {root:?}"
                                )));
                            }
                        }
                        Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
                        Err(err) => {
                            return Err(ProjectError::ScopeEscape(format!(
                                "cannot inspect {current:?}: {err}"
                            )));
                        }
                    }
                }
                Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                    return Err(ProjectError::ScopeEscape(format!(
                        "path {relative:?} escapes the project root"
                    )));
                }
            }
        }
        ensure_inside(&root, &current)
    }
}

fn ensure_inside(root: &Path, candidate: &Path) -> Result<PathBuf, ProjectError> {
    match std::fs::symlink_metadata(candidate) {
        Ok(meta) if meta.file_type().is_symlink() => Err(ProjectError::ScopeEscape(format!(
            "path {candidate:?} is a symlink"
        ))),
        Ok(_) => {
            let canonical = std::fs::canonicalize(candidate).map_err(|err| {
                ProjectError::ScopeEscape(format!("cannot canonicalize {candidate:?}: {err}"))
            })?;
            if !canonical.starts_with(root) {
                return Err(ProjectError::ScopeEscape(format!(
                    "path {candidate:?} escapes project root {root:?}"
                )));
            }
            Ok(canonical)
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(candidate.to_path_buf()),
        Err(err) => Err(ProjectError::ScopeEscape(format!(
            "cannot inspect {candidate:?}: {err}"
        ))),
    }
}

/// Canonicalizes `base_root` and resolves `project`'s directory, refusing symlinks and any
/// canonical path that escapes the base root.
pub fn resolve_project_root(
    base_root: &Path,
    project: &ProjectId,
) -> Result<PathBuf, ProjectError> {
    let root = std::fs::canonicalize(base_root).map_err(|err| {
        ProjectError::ScopeEscape(format!(
            "base root {base_root:?} cannot be canonicalized: {err}"
        ))
    })?;
    let candidate = root.join(project.as_str());
    match std::fs::symlink_metadata(&candidate) {
        Ok(meta) if meta.file_type().is_symlink() => Err(ProjectError::ScopeEscape(format!(
            "project root {candidate:?} is a symlink"
        ))),
        Ok(_) => {
            let canonical = std::fs::canonicalize(&candidate).map_err(|err| {
                ProjectError::ScopeEscape(format!(
                    "project root {candidate:?} cannot be canonicalized: {err}"
                ))
            })?;
            if !canonical.starts_with(&root) {
                return Err(ProjectError::ScopeEscape(format!(
                    "project root {candidate:?} escapes base root {root:?}"
                )));
            }
            Ok(canonical)
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(candidate),
        Err(err) => Err(ProjectError::ScopeEscape(format!(
            "project root {candidate:?} cannot be inspected: {err}"
        ))),
    }
}
