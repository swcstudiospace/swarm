//! Project isolation core (Wave 8): ProjectId newtype (no implicit default), admission-minted
//! scopes, typed cross-project rejection, and canonical project roots rejecting symlink escape.

use std::os::unix::fs::symlink;
use std::path::PathBuf;

use gsd_server::projects::ProjectError;
use gsd_server::scope::{resolve_project_root, ProjectId};
use gsd_server::ProjectRegistry;

fn temp_dir(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "gsd-iso-{tag}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock after epoch")
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

#[test]
fn project_id_parse_accepts_safe_names_and_rejects_unsafe_ones() {
    assert_eq!(ProjectId::parse("alpha").expect("valid").as_str(), "alpha");
    assert_eq!(
        ProjectId::parse("a.b_c-1").expect("valid").to_string(),
        "a.b_c-1"
    );
    let too_long = "a".repeat(65);
    for bad in ["", ".", "..", "a/b", "a b", "a\\b", "é", too_long.as_str()] {
        match ProjectId::parse(bad) {
            Err(ProjectError::InvalidInput(message)) => assert_eq!(message, "invalid project name"),
            other => panic!("expected InvalidInput for {bad:?}, got {other:?}"),
        }
    }
    let via_try: ProjectId = "beta".to_string().try_into().expect("try_from parses");
    assert_eq!(via_try.as_str(), "beta");
    let raw = serde_json::to_string(&via_try).expect("serializes");
    let round: ProjectId = serde_json::from_str(&raw).expect("deserializes");
    assert_eq!(round, via_try);
    assert!(serde_json::from_str::<ProjectId>("\"../bad\"").is_err());
}

#[test]
fn admission_minted_scope_authorizes_only_its_project_with_typed_rejection() {
    let registry = ProjectRegistry::with_pool(
        std::sync::Arc::new(
            gsd_pool::ChatPool::new(
                gsd_pool::ChatRuntimeConfig::default(),
                std::sync::Arc::new(gsd_server::AcceptAllBudget),
            )
            .expect("pool"),
        ),
        gsd_failure::BreakerConfig::default(),
    );
    let alpha = ProjectId::parse("alpha").expect("valid");
    let beta = ProjectId::parse("beta").expect("valid");
    let scope = registry
        .get_or_create("alpha")
        .expect("alpha")
        .scope()
        .clone();
    assert_eq!(scope.project(), &alpha);
    assert_eq!(scope.project_name(), "alpha");
    assert!(scope.authorizes(&alpha));
    assert!(!scope.authorizes(&beta));
    assert!(scope.authorize(&alpha).is_ok());
    match scope.authorize(&beta) {
        Err(ProjectError::CrossProject { expected, actual }) => {
            assert_eq!(expected, "alpha");
            assert_eq!(actual, "beta");
        }
        other => panic!("expected CrossProject, got {other:?}"),
    }
    let err = ProjectError::CrossProject {
        expected: "alpha".to_string(),
        actual: "beta".to_string(),
    };
    assert!(err.message().starts_with("E-POLICY:"));
    assert!(err.message().contains("cross-project access denied"));
}

#[test]
fn registry_projects_carry_minted_scopes_per_project() {
    let registry = ProjectRegistry::with_pool(
        std::sync::Arc::new(
            gsd_pool::ChatPool::new(
                gsd_pool::ChatRuntimeConfig::default(),
                std::sync::Arc::new(gsd_server::AcceptAllBudget),
            )
            .expect("pool"),
        ),
        gsd_failure::BreakerConfig::default(),
    );
    let alpha = registry.get_or_create("alpha").expect("alpha");
    let beta = registry.get_or_create("beta").expect("beta");
    assert_eq!(alpha.scope().project_name(), "alpha");
    assert_eq!(beta.scope().project_name(), "beta");
    assert!(alpha.scope().authorize(alpha.scope().project()).is_ok());
    assert!(alpha
        .scope()
        .authorize(beta.scope().project())
        .unwrap_err()
        .message()
        .starts_with("E-POLICY:"));
}

#[test]
fn canonical_project_root_rejects_symlink_escape_and_accepts_real_dirs() {
    let base = temp_dir("root");
    let outside = temp_dir("outside");
    std::fs::create_dir_all(base.join("alpha")).expect("alpha dir");
    std::fs::create_dir_all(outside.join("alpha")).expect("outside alpha");
    symlink(&outside, base.join("escape")).expect("symlink escape");
    symlink(outside.join("alpha"), base.join("linked")).expect("symlink linked");
    let registry = ProjectRegistry::with_pool(
        std::sync::Arc::new(
            gsd_pool::ChatPool::new(
                gsd_pool::ChatRuntimeConfig::default(),
                std::sync::Arc::new(gsd_server::AcceptAllBudget),
            )
            .expect("pool"),
        ),
        gsd_failure::BreakerConfig::default(),
    );

    let alpha = registry
        .get_or_create("alpha")
        .expect("alpha")
        .scope()
        .clone();
    let resolved = alpha
        .resolve_project_root(&base)
        .expect("inside root resolves");
    assert_eq!(
        resolved,
        std::fs::canonicalize(base.join("alpha")).expect("canonical alpha")
    );
    let fresh = registry
        .get_or_create("fresh")
        .expect("fresh")
        .scope()
        .clone();
    assert_eq!(
        fresh
            .resolve_project_root(&base)
            .expect("missing dir resolves"),
        std::fs::canonicalize(&base)
            .expect("canonical base")
            .join("fresh")
    );

    for name in ["escape", "linked"] {
        let id = ProjectId::parse(name).expect("valid name");
        let err = resolve_project_root(&base, &id).expect_err("symlink must be rejected");
        assert!(err.message().starts_with("E-POLICY:"));
        assert!(err.message().contains("scope path escape"));
    }
    let err = resolve_project_root(
        &base.join("missing-base"),
        &ProjectId::parse("alpha").unwrap(),
    )
    .expect_err("missing base root refused");
    assert!(err.message().starts_with("E-POLICY:"));
    let _ = std::fs::remove_dir_all(&base);
    let _ = std::fs::remove_dir_all(&outside);
}

#[test]
fn resolve_relative_rejects_parent_absolute_and_symlink_escape() {
    let base = temp_dir("rel");
    let outside = temp_dir("rel-outside");
    std::fs::create_dir_all(base.join("alpha")).expect("alpha");
    std::fs::create_dir_all(base.join("alpha/sub")).expect("alpha sub");
    symlink(&outside, base.join("alpha/link")).expect("symlink");
    let registry = ProjectRegistry::with_pool(
        std::sync::Arc::new(
            gsd_pool::ChatPool::new(
                gsd_pool::ChatRuntimeConfig::default(),
                std::sync::Arc::new(gsd_server::AcceptAllBudget),
            )
            .expect("pool"),
        ),
        gsd_failure::BreakerConfig::default(),
    );
    let scope = registry
        .get_or_create("alpha")
        .expect("alpha")
        .scope()
        .clone();
    let canonical_alpha = std::fs::canonicalize(base.join("alpha")).expect("canonical");

    assert_eq!(
        scope
            .resolve_relative(&base, std::path::Path::new("sub/file.txt"))
            .expect("missing file under existing dir resolves"),
        canonical_alpha.join("sub/file.txt")
    );
    for bad in ["../escape", "sub/../../escape", "/etc/passwd"] {
        let err = scope
            .resolve_relative(&base, std::path::Path::new(bad))
            .expect_err("escape rejected");
        assert!(
            err.message().starts_with("E-POLICY:"),
            "{bad}: {}",
            err.message()
        );
    }
    let err = scope
        .resolve_relative(&base, std::path::Path::new("link/file.txt"))
        .expect_err("symlink rejected");
    assert!(err.message().contains("scope path escape"));
    let _ = std::fs::remove_dir_all(&base);
    let _ = std::fs::remove_dir_all(&outside);
}
