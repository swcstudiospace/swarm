//! Additive backend-route family for `swarm._native` (Slice 1 of PLAN-pyo3).
//!
//! Versioned intent: the backend family is `be/1` ([`BE_API_VERSION`]).
//! Additive only: every existing export is untouched.
//! Each item below documents its boundary contract (Python sign, Rust sign,
//! types, error map, ownership, GIL) in its doc comment.
//!
//! Parity: the pure functions mirror `swarm/tools/a05_tools.py`
//! (`openapi_path_params`, `route_collision`) and
//! `scripts/be_contract_conformance.py` (`norm_path`) byte-for-byte on
//! ASCII payloads, including every `INVALID_INPUT` branch. A Python
//! `INVALID_INPUT` result with `field` F and `message` M becomes
//! [`BridgeError::InvalidInput`] whose detail is `"F: M"`, raised as
//! `NativeInputError` (`E-INPUT`). Success payloads return plain values
//! with no `"state"` key, per the Slice 1 contract.
//!
//! Known ASCII-only divergences (same as the plan's parity fixtures, which
//! are ASCII): Python `\w` (Unicode word chars) in the Flask/chi/Express
//! passes and `str.strip`/`upper` (Unicode whitespace/case) are ported
//! with ASCII word chars and Rust `trim`/`to_uppercase`. Non-ASCII route
//! text may shape differently than the Python reference.
//!
//! Extractors: [`CheckedPath`] (any `str`) and [`CheckedRoute`] /
//! [`CheckedRouteList`] (`{method, path}` str maps) live here, not in
//! `conversion.rs`, because no graph-family shape fits route text
//! (`CheckedId` rejects `{`, `}`, `?`, `<`, `>`). Unlike the graph family
//! they impose no length/count caps: the Python reference is uncapped and
//! Slice 1 requires byte-for-byte parity on whatever it accepts. Wrong
//! types still fail as `TypeError` with the `E-INPUT` prefix, matching the
//! graph-family convention.
//!
//! Registry: [`be_family_version`] serves the `"be"` row so the owner of
//! `pyo3/module.rs` can wire it into `registry_version` (Slice 5 owns that
//! one-line change); `registry_lookup("be")` keeps returning `None` until
//! then, and every other family is unaffected.

use ::pyo3::exceptions::PyTypeError;
use ::pyo3::prelude::*;
use ::pyo3::types::{PyDict, PyList, PyString, PyTuple};

use crate::pyo3_errors::{guard, BridgeError};

/// Versioned intent for the backend family.
pub const BE_API_VERSION: &str = "be/1";

/// Placeholder registry row for the backend family. Pure, no I/O.
///
/// Returns `Some("be/1")` for `"be"` and `None` otherwise, so
/// `pyo3/module.rs::registry_version` can serve the row with
/// `"be" => crate::pyo3_be_routes::BE_API_VERSION`.
pub fn be_family_version(name: &str) -> Option<&'static str> {
    match name {
        "be" => Some(BE_API_VERSION),
        _ => None,
    }
}

/// Python `INVALID_INPUT` (field, message) as a typed Rust error.
fn invalid(op: &'static str, field: &str, message: &str) -> BridgeError {
    BridgeError::InvalidInput {
        op,
        detail: format!("{field}: {message}"),
    }
}

fn be_type_err(op: &'static str, expected: &str, actual: &str) -> PyErr {
    PyTypeError::new_err(format!(
        "E-INPUT: {op} failed: expected {expected}, got {actual}"
    ))
}

fn be_type_name(obj: &Bound<'_, PyAny>) -> String {
    obj.get_type()
        .name()
        .and_then(|name| name.to_str().map(|s| s.to_owned()))
        .unwrap_or_else(|_| "<unknown>".to_owned())
}

/// A checked route-template/path string: any `str` (`bytes`/`int`/`None`
/// rejected; lone surrogates fail UTF-8 extraction first).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckedPath(pub String);

impl<'a, 'py> FromPyObject<'a, 'py> for CheckedPath {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> Result<Self, Self::Error> {
        let op = "conversion";
        if obj.cast::<PyString>().is_err() {
            return Err(be_type_err(op, "str", &be_type_name(&obj)));
        }
        let value: String = obj.extract().map_err(|_| {
            BridgeError::InvalidInput {
                op,
                detail: "str is not valid UTF-8".to_owned(),
            }
            .to_pyerr()
        })?;
        Ok(CheckedPath(value))
    }
}

/// A checked route entry: a map with `str` `method` and `path` values.
/// A non-map or non-`str` value is a `TypeError` (`E-INPUT`); a missing key
/// is `NativeInputError` (`E-INPUT`). The `not method or not
/// path.startswith('/')` shape check runs later, in [`route_collisions`],
/// so its `route {index} ...` message keeps the Python index.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckedRoute {
    pub method: String,
    pub path: String,
}

impl<'a, 'py> FromPyObject<'a, 'py> for CheckedRoute {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> Result<Self, Self::Error> {
        let op = "conversion";
        let dict = obj.cast::<PyDict>().map_err(|_| {
            be_type_err(op, "dict with method/path str values", &be_type_name(&obj))
        })?;
        let method_obj = dict
            .get_item("method")
            .map_err(|_| be_type_err(op, "dict with str keys", &be_type_name(&obj)))?
            .ok_or_else(|| {
                BridgeError::InvalidInput {
                    op,
                    detail: "route is missing \"method\"".to_owned(),
                }
                .to_pyerr()
            })?;
        let path_obj = dict
            .get_item("path")
            .map_err(|_| be_type_err(op, "dict with str keys", &be_type_name(&obj)))?
            .ok_or_else(|| {
                BridgeError::InvalidInput {
                    op,
                    detail: "route is missing \"path\"".to_owned(),
                }
                .to_pyerr()
            })?;
        let method: String = method_obj
            .extract()
            .map_err(|_| be_type_err(op, "str", &be_type_name(&method_obj)))?;
        let path: String = path_obj
            .extract()
            .map_err(|_| be_type_err(op, "str", &be_type_name(&path_obj)))?;
        Ok(CheckedRoute { method, path })
    }
}

/// A checked list/tuple of route entries, in order. Uncapped (parity).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckedRouteList(pub Vec<CheckedRoute>);

impl<'a, 'py> FromPyObject<'a, 'py> for CheckedRouteList {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> Result<Self, Self::Error> {
        let op = "conversion";
        if let Ok(list) = obj.cast::<PyList>() {
            let mut out = Vec::with_capacity(list.len());
            for item in list.iter() {
                out.push(item.extract::<CheckedRoute>()?);
            }
            return Ok(CheckedRouteList(out));
        }
        let tuple = obj
            .cast::<PyTuple>()
            .map_err(|_| be_type_err(op, "list[route] or tuple[route]", &be_type_name(&obj)))?;
        let mut out = Vec::with_capacity(tuple.len());
        for item in tuple.iter() {
            out.push(item.extract::<CheckedRoute>()?);
        }
        Ok(CheckedRouteList(out))
    }
}

/// ASCII word char (`[A-Za-z0-9_]`): the port of Python `\w` used by the
/// Flask/chi/Express passes. Non-ASCII word chars are treated as
/// non-word (documented divergence; fixtures are ASCII).
fn is_word(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

/// ASCII name start (`[A-Za-z_]`): the port of the colon-parameter head in
/// `_PARAM_FORM` (`:[A-Za-z_][A-Za-z0-9_]*`).
fn is_name_start(ch: char) -> bool {
    ch.is_ascii_alphabetic() || ch == '_'
}

/// Full-name check porting `_PARAM_NAME` (`[A-Za-z_][A-Za-z0-9_]*\Z`).
fn is_param_name(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(first) if is_name_start(first) => (),
        _ => return false,
    }
    chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
}

/// Port of the Flask pass of `norm_path`: `<(?:\w+:)?(\w+)>` -> `{name}`.
fn sub_flask(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '<' {
            if let Some((name, next)) = match_flask(&chars, i) {
                out.push('{');
                out.push_str(&name);
                out.push('}');
                i = next;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn match_flask(chars: &[char], start: usize) -> Option<(String, usize)> {
    let mut k = start + 1;
    while k < chars.len() && is_word(chars[k]) {
        k += 1;
    }
    let mut j = start + 1;
    if k > j && k < chars.len() && chars[k] == ':' {
        j = k + 1;
    }
    let begin = j;
    while j < chars.len() && is_word(chars[j]) {
        j += 1;
    }
    if j > begin && j < chars.len() && chars[j] == '>' {
        return Some((chars[begin..j].iter().collect(), j + 1));
    }
    None
}

/// Port of the chi pass of `norm_path`: `\{(\w+):[^}]*\}` -> `{name}`.
fn sub_chi(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '{' {
            if let Some((name, next)) = match_chi(&chars, i) {
                out.push('{');
                out.push_str(&name);
                out.push('}');
                i = next;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn match_chi(chars: &[char], start: usize) -> Option<(String, usize)> {
    let mut j = start + 1;
    let begin = j;
    while j < chars.len() && is_word(chars[j]) {
        j += 1;
    }
    if j == begin || j >= chars.len() || chars[j] != ':' {
        return None;
    }
    let name: String = chars[begin..j].iter().collect();
    j += 1;
    while j < chars.len() && chars[j] != '}' {
        j += 1;
    }
    if j >= chars.len() {
        return None;
    }
    Some((name, j + 1))
}

/// Port of the Express pass of `norm_path`: `:(\w+)` -> `{name}`.
/// Runs after the chi pass, exactly like the Python pipeline.
fn sub_express(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == ':' && i + 1 < chars.len() && is_word(chars[i + 1]) {
            let mut j = i + 1;
            while j < chars.len() && is_word(chars[j]) {
                j += 1;
            }
            out.push('{');
            for ch in &chars[i + 1..j] {
                out.push(*ch);
            }
            out.push('}');
            i = j;
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

/// Port of the anonymising pass of `norm_path`: `\{[^}]+\}` -> `{}`.
/// `+` (not `*`): a literal `{}` survives, like the Python original.
fn sub_anon(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '{' {
            let mut j = i + 1;
            while j < chars.len() && chars[j] != '}' {
                j += 1;
            }
            if j < chars.len() && j > i + 1 {
                out.push_str("{}");
                i = j + 1;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

/// Pure port of `be_contract_conformance.norm_path`. No PyO3 types, so
/// `cargo test` covers it without an interpreter.
///
/// - Ownership: the input is borrowed; the result is a fresh `String`.
/// - GIL: the caller releases it around this call.
pub fn norm_path(path: &str) -> String {
    let head = path.split('?').next().unwrap_or("");
    let trimmed = head.trim_end_matches('/');
    let mut out = if trimmed.is_empty() {
        "/".to_owned()
    } else {
        trimmed.to_owned()
    };
    out = sub_flask(&out);
    out = sub_chi(&out);
    out = sub_express(&out);
    sub_anon(&out)
}

/// Port of the `_PARAM_FORM` substitution of `a05_tools._route_shape`:
/// `\{[^{}/]*\}|:[A-Za-z_][A-Za-z0-9_]*` -> `{}`. Pure, no PyO3 types.
fn sub_param_form(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '{' {
            let mut j = i + 1;
            while j < chars.len() && chars[j] != '{' && chars[j] != '}' && chars[j] != '/' {
                j += 1;
            }
            if j < chars.len() && chars[j] == '}' {
                out.push_str("{}");
                i = j + 1;
                continue;
            }
            out.push(chars[i]);
            i += 1;
            continue;
        }
        if chars[i] == ':' && i + 1 < chars.len() && is_name_start(chars[i + 1]) {
            let mut j = i + 2;
            while j < chars.len() && (chars[j].is_ascii_alphanumeric() || chars[j] == '_') {
                j += 1;
            }
            out.push_str("{}");
            i = j;
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

/// Pure port of `a05_tools._route_shape`. No PyO3 types.
///
/// - Ownership: the input is borrowed; the result is a fresh `String`.
/// - GIL: the caller releases it around this call.
pub fn route_shape(path: &str) -> String {
    let shaped = sub_param_form(path);
    let trimmed = shaped.trim_end_matches('/');
    if trimmed.is_empty() {
        "/".to_owned()
    } else {
        trimmed.to_owned()
    }
}

/// Validated path parameters. Pure, no PyO3 types.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BePathParams {
    pub params: Vec<String>,
    pub duplicates: Vec<String>,
}

/// Pure port of `a05_tools.openapi_path_params` (the brace scanner).
/// Bad shape (missing `/`, nested/unmatched/unclosed braces, invalid
/// name) is `BridgeError::InvalidInput` carrying `"template: <message>"`,
/// exactly the Python `INVALID_INPUT` field and message.
///
/// - Ownership: the input is borrowed; the result owns its copies.
/// - GIL: the caller releases it around this call.
pub fn openapi_params(template: &str) -> Result<BePathParams, BridgeError> {
    let op = "be_openapi_path_params";
    if !template.starts_with('/') {
        return Err(invalid(op, "template", "template must start with '/'"));
    }
    let mut names: Vec<String> = Vec::new();
    let mut current: Option<String> = None;
    for ch in template.chars() {
        if ch == '{' {
            if current.is_some() {
                return Err(invalid(op, "template", "nested '{' in path template"));
            }
            current = Some(String::new());
        } else if ch == '}' {
            match current.take() {
                None => {
                    return Err(invalid(op, "template", "unmatched '}' in path template"));
                }
                Some(name) => {
                    if !is_param_name(&name) {
                        return Err(invalid(
                            op,
                            "template",
                            &format!("invalid parameter name '{name}'"),
                        ));
                    }
                    names.push(name);
                }
            }
        } else if let Some(cur) = current.as_mut() {
            cur.push(ch);
        }
    }
    if current.is_some() {
        return Err(invalid(op, "template", "unclosed '{' in path template"));
    }
    let mut duplicates: Vec<String> = names
        .iter()
        .filter(|name| names.iter().filter(|other| *other == *name).count() > 1)
        .cloned()
        .collect();
    duplicates.sort();
    duplicates.dedup();
    Ok(BePathParams {
        params: names,
        duplicates,
    })
}

/// Validated route-collision report. Pure, no PyO3 types.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BeCollisionReport {
    pub routes_checked: usize,
    pub collisions: Vec<String>,
}

/// Pure port of `a05_tools.route_collision`. Methods are trimmed and
/// uppercased, paths trimmed, shapes computed with [`route_shape`], and
/// groups kept in first-seen order (a linear table, not a hash map, so
/// multi-collision order matches the Python dict insertion order). A route
/// with an empty method or a path not starting with `/` is
/// `BridgeError::InvalidInput` carrying
/// `"routes: route {index} needs a method and a path starting with '/'"`.
///
/// - Ownership: the input is borrowed; the result owns its copies.
/// - GIL: the caller releases it around this call.
pub fn route_collisions(routes: &[CheckedRoute]) -> Result<BeCollisionReport, BridgeError> {
    let op = "be_route_collision";
    let mut groups: Vec<((String, String), Vec<String>)> = Vec::new();
    for (index, route) in routes.iter().enumerate() {
        let method = route.method.trim().to_uppercase();
        let path = route.path.trim().to_owned();
        if method.is_empty() || !path.starts_with('/') {
            return Err(invalid(
                op,
                "routes",
                &format!("route {index} needs a method and a path starting with '/'"),
            ));
        }
        let shape = route_shape(&path);
        match groups
            .iter_mut()
            .find(|((m, s), _)| *m == method && *s == shape)
        {
            Some((_, paths)) => paths.push(path),
            None => groups.push(((method, shape), vec![path])),
        }
    }
    let collisions: Vec<String> = groups
        .into_iter()
        .filter(|(_, paths)| paths.len() > 1)
        .map(|((method, shape), paths)| format!("{method} {shape} <- {}", paths.join(", ")))
        .collect();
    Ok(BeCollisionReport {
        routes_checked: routes.len(),
        collisions,
    })
}

/// Python: `be_api_version() -> str`
/// Rust: `fn be_api_version() -> &'static str`
/// Types: no arguments, returns `"be/1"`. Error map: none (infallible).
/// Ownership: a fresh `&'static str` copy. GIL: held, trivial work.
#[pyfunction(name = "be_api_version")]
fn be_api_version() -> &'static str {
    BE_API_VERSION
}

/// Python: `be_route_norm(path: str) -> str`
/// Rust: `fn be_route_norm(path: CheckedPath) -> PyResult<String>`
/// Types: any `str`. Error map: wrong type -> `TypeError` (`E-INPUT`).
/// Ownership: a fresh `str` copy. GIL: released (`detach`) around compute.
#[pyfunction(name = "be_route_norm")]
fn be_route_norm(py: Python<'_>, path: CheckedPath) -> PyResult<String> {
    py.detach(|| guard("be_route_norm", || Ok(norm_path(&path.0))))
        .map_err(|error| error.to_pyerr())
}

/// Python: `be_openapi_path_params(template: str) -> dict{params, param_count, duplicates}`
/// Rust: `fn be_openapi_path_params(template: CheckedPath) -> PyResult<Bound<PyDict>>`
/// Types: any `str`. Error map: bad shape -> `NativeInputError`
/// (`E-INPUT`, detail `"template: <message>"`); wrong type -> `TypeError`
/// (`E-INPUT`). Ownership: a fresh `dict`. GIL: released (`detach`)
/// around compute, held for arg/result conversion.
#[pyfunction(name = "be_openapi_path_params")]
fn be_openapi_path_params(py: Python<'_>, template: CheckedPath) -> PyResult<Bound<'_, PyDict>> {
    let params = py
        .detach(|| guard("be_openapi_path_params", || openapi_params(&template.0)))
        .map_err(|error| error.to_pyerr())?;
    let dict = PyDict::new(py);
    dict.set_item("params", &params.params)?;
    dict.set_item("param_count", params.params.len())?;
    dict.set_item("duplicates", &params.duplicates)?;
    Ok(dict)
}

/// Python: `be_route_collision(routes: list[{method, path}]) -> dict{routes_checked, collision_count, collisions}`
/// Rust: `fn be_route_collision(routes: CheckedRouteList) -> PyResult<Bound<PyDict>>`
/// Types: a `list`/`tuple` of maps with `str` `method`/`path`. Error map:
/// bad shape -> `NativeInputError` (`E-INPUT`, detail
/// `"routes: route {index} needs a method and a path starting with '/'"`);
/// wrong type -> `TypeError` (`E-INPUT`). Ownership: a fresh `dict`. GIL:
/// released (`detach`) around compute, held for arg/result conversion.
#[pyfunction(name = "be_route_collision")]
fn be_route_collision(py: Python<'_>, routes: CheckedRouteList) -> PyResult<Bound<'_, PyDict>> {
    let report = py
        .detach(|| guard("be_route_collision", || route_collisions(&routes.0)))
        .map_err(|error| error.to_pyerr())?;
    let dict = PyDict::new(py);
    dict.set_item("routes_checked", report.routes_checked)?;
    dict.set_item("collision_count", report.collisions.len())?;
    dict.set_item("collisions", report.collisions)?;
    Ok(dict)
}

/// Register every backend-family export. Called once from `_native`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(be_api_version, m)?)?;
    m.add_function(wrap_pyfunction!(be_route_norm, m)?)?;
    m.add_function(wrap_pyfunction!(be_openapi_path_params, m)?)?;
    m.add_function(wrap_pyfunction!(be_route_collision, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn norm_collapses_placeholders_and_strips_query() {
        assert_eq!(norm_path("/users/:id"), "/users/{}");
        assert_eq!(norm_path("/users/{id}"), "/users/{}");
        assert_eq!(norm_path("/users/{id:[0-9]+}/posts"), "/users/{}/posts");
        assert_eq!(norm_path("/users/<int:id>"), "/users/{}");
        assert_eq!(norm_path("/users/<id>"), "/users/{}");
        assert_eq!(norm_path("/users/?active=true"), "/users");
        assert_eq!(norm_path("/"), "/");
        assert_eq!(norm_path(""), "/");
        assert_eq!(norm_path("/a/b/"), "/a/b");
    }

    #[test]
    fn params_scanner_accepts_and_rejects_like_python() {
        let ok = openapi_params("/a/{x}/{x}").expect("valid template");
        assert_eq!(ok.params, vec!["x".to_owned(), "x".to_owned()]);
        assert_eq!(ok.duplicates, vec!["x".to_owned()]);
        let err = openapi_params("users/{id}").expect_err("needs leading slash");
        assert_eq!(
            err.wire(),
            "E-INPUT: be_openapi_path_params failed: template: template must start with '/'"
        );
        let err = openapi_params("/a/{id").expect_err("unclosed");
        assert_eq!(
            err.wire(),
            "E-INPUT: be_openapi_path_params failed: template: unclosed '{' in path template"
        );
    }

    #[test]
    fn collisions_group_case_insensitive_methods() {
        let routes = vec![
            CheckedRoute {
                method: "get".to_owned(),
                path: "/users/:id".to_owned(),
            },
            CheckedRoute {
                method: "GET".to_owned(),
                path: "/users/{user_id}".to_owned(),
            },
            CheckedRoute {
                method: "post".to_owned(),
                path: "/users/{user_id}".to_owned(),
            },
        ];
        let report = route_collisions(&routes).expect("valid routes");
        assert_eq!(report.routes_checked, 3);
        assert_eq!(
            report.collisions,
            vec!["GET /users/{} <- /users/:id, /users/{user_id}".to_owned()]
        );
        let bad = vec![CheckedRoute {
            method: "get".to_owned(),
            path: "users".to_owned(),
        }];
        let err = route_collisions(&bad).expect_err("path needs leading slash");
        assert_eq!(
            err.wire(),
            "E-INPUT: be_route_collision failed: routes: route 0 needs a method and a path starting with '/'"
        );
    }

    #[test]
    fn family_version_serves_the_be_row() {
        assert_eq!(BE_API_VERSION, "be/1");
        assert_eq!(be_family_version("be"), Some("be/1"));
        assert_eq!(be_family_version("graph"), None);
    }
}
