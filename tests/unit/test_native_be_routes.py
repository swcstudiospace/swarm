"""Slice 1 parity: native `be_*` route helpers vs the Python reference.

Compares `swarm._native` (`crates/gsd-python/src/pyo3/be_routes.rs`)
against `swarm/tools/a05_tools.py` (`openapi_path_params`,
`route_collision`) and `scripts/be_contract_conformance.py` (`norm_path`)
on fixtures covering nested/unmatched/unclosed braces, `:name` vs
`{name}` shapes, Flask/chi/Express placeholder forms, trailing slashes
and query strings — including every `INVALID_INPUT` branch, which the
native side raises as `NativeInputError` whose message carries the same
`field: message` (`NativeInputError` is not a module attribute, so the
tests match on the wire string `E-INPUT: <op> failed: <field>: <message>`).
"""

from __future__ import annotations

import re

import pytest

from scripts import be_contract_conformance as bcc
from swarm.tools import a05_tools

native = pytest.importorskip("swarm._native")

NORM_CASES = [
    ("/users/:id", "/users/{}"),
    ("/users/{id}", "/users/{}"),
    ("/users/{id:[0-9]+}/posts", "/users/{}/posts"),
    ("/users/{id:int}", "/users/{}"),
    ("/users/<int:id>", "/users/{}"),
    ("/users/<id>", "/users/{}"),
    ("/users/?active=true", "/users"),
    ("/", "/"),
    ("", "/"),
    ("/a/b/", "/a/b"),
    ("/x/{a}/:b", "/x/{}/{}"),
    ("/u/{x}/", "/u/{}"),
]

PARAMS_SUCCESS = [
    ("/users/{id}", ["id"], 1, []),
    ("/a/{x}/{x}", ["x", "x"], 2, ["x"]),
    ("/{b}/{a}/{b}/{a}", ["b", "a", "b", "a"], 4, ["a", "b"]),
    ("/plain", [], 0, []),
]

PARAMS_INVALID = [
    ("users/{id}", "template", "template must start with '/'"),
    ("/a/{x{y}}", "template", "nested '{' in path template"),
    ("/a/{id", "template", "unclosed '{' in path template"),
    ("/a/id}", "template", "unmatched '}' in path template"),
    ("/a/{9lives}", "template", "invalid parameter name '9lives'"),
    ("/a/{}", "template", "invalid parameter name ''"),
]

COLLISION_ROUTES = [
    {"method": "get", "path": "/users/:id"},
    {"method": "GET", "path": "/users/{user_id} "},
    {"method": "post", "path": "/users/{user_id}"},
]
COLLISION_EXPECTED = ["GET /users/{} <- /users/:id, /users/{user_id}"]

COLLISION_INVALID = [
    (
        [{"method": "", "path": "/a"}],
        "routes",
        "route 0 needs a method and a path starting with '/'",
    ),
    (
        [{"method": "get", "path": "/ok"}, {"method": "get", "path": "nope"}],
        "routes",
        "route 1 needs a method and a path starting with '/'",
    ),
]


def test_be_api_version_is_be_1() -> None:
    assert native.be_api_version() == "be/1"


def test_existing_registry_rows_are_unchanged() -> None:
    assert native.registry_lookup("graph") == "graph/1"
    assert native.registry_lookup("nope") is None


def test_be_route_norm_matches_norm_path() -> None:
    for path, expected in NORM_CASES:
        assert native.be_route_norm(path) == bcc.norm_path(path) == expected


def test_be_openapi_path_params_matches_reference() -> None:
    for template, params, count, duplicates in PARAMS_SUCCESS:
        ref = a05_tools.openapi_path_params({"template": template})
        assert ref["state"] == "SUCCESS"
        got = native.be_openapi_path_params(template)
        assert got == {"params": params, "param_count": count, "duplicates": duplicates}
        assert {k: ref[k] for k in ("params", "param_count", "duplicates")} == got


def test_be_openapi_path_params_invalid_input_parity() -> None:
    for template, field, message in PARAMS_INVALID:
        ref = a05_tools.openapi_path_params({"template": template})
        assert ref == {"state": "INVALID_INPUT", "field": field, "message": message}
        wire = f"E-INPUT: be_openapi_path_params failed: {field}: {message}"
        with pytest.raises(Exception, match=re.escape(wire)):
            native.be_openapi_path_params(template)


def test_be_route_collision_matches_reference() -> None:
    ref = a05_tools.route_collision({"routes": COLLISION_ROUTES})
    assert ref["state"] == "SUCCESS"
    got = native.be_route_collision(COLLISION_ROUTES)
    assert got == {
        "routes_checked": 3,
        "collision_count": 1,
        "collisions": COLLISION_EXPECTED,
    }
    assert {k: ref[k] for k in ("routes_checked", "collision_count", "collisions")} == got


def test_be_route_collision_trailing_slash_shapes_collide() -> None:
    routes = [{"method": "get", "path": "/u/"}, {"method": "GET", "path": "/u"}]
    ref = a05_tools.route_collision({"routes": routes})
    assert ref["state"] == "SUCCESS"
    assert ref["collisions"] == ["GET /u <- /u/, /u"]
    assert native.be_route_collision(routes) == {
        "routes_checked": 2,
        "collision_count": 1,
        "collisions": ["GET /u <- /u/, /u"],
    }


def test_be_route_collision_invalid_input_parity() -> None:
    for routes, field, message in COLLISION_INVALID:
        ref = a05_tools.route_collision({"routes": routes})
        assert ref == {"state": "INVALID_INPUT", "field": field, "message": message}
        wire = f"E-INPUT: be_route_collision failed: {field}: {message}"
        with pytest.raises(Exception, match=re.escape(wire)):
            native.be_route_collision(routes)


def test_be_wrong_types_raise_type_error_with_e_input() -> None:
    with pytest.raises(TypeError, match=re.escape("E-INPUT")):
        native.be_route_norm(123)
    with pytest.raises(TypeError, match=re.escape("E-INPUT")):
        native.be_openapi_path_params(None)
    with pytest.raises(TypeError, match=re.escape("E-INPUT")):
        native.be_route_collision([{"method": "get", "path": 7}])
