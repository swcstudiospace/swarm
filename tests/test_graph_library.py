"""X3 graph-library tests: structural-nearest wins, none-found names the
dependency, and shapes never leak contents."""

import json

from swarm.graph_library import (
    MISSING_SUBSTRATE_SURFACE,
    GraphShape,
    band_of,
    find_template,
    read_archive,
    shape_of,
)


def _task(capability, agent_id, depth, depends_on=(), marker=""):
    return {
        "task_id": f"T-{capability}-{depth}{marker}",
        "capability": capability,
        "agent_id": agent_id,
        "title": f"SECRET-TITLE-{marker} do not leak",
        "depends_on": list(depends_on),
        "dag_depth": depth,
        "notes": {"secret": f"SECRET-NOTE-{marker}"},
    }


def _record(tasks, brief="SECRET-BRIEF do not leak"):
    return {"correlation_id": "corr-test", "pattern": "feature", "brief": brief, "tasks": tasks}


def test_structural_nearest_beats_textual_nearest():
    # The requester's words echo candidate A verbatim, but structure is what counts.
    query_text = "migrate the billing pipeline to idempotent workers"
    textual_twin = shape_of(
        _record(
            [_task("req.spec", "A02", 0, marker="A") for _ in range(1)] + [_task("docs.bundle", "A15", 1, marker="A") for _ in range(5)],
            brief=query_text,
        ),
        "textual-twin",
    )
    structural_twin = shape_of(
        _record(
            [_task("req.spec", "A02", 0, marker="B") for _ in range(2)]
            + [_task("design.blueprint", "A03", 1, marker="B")]
            + [_task("code.backend", "A05", 2, marker="B") for _ in range(3)],
            brief="something completely unrelated about garden sheds",
        ),
        "structural-twin",
    )
    result = find_template({"req": 2, "design": 1, "code": 3}, "m", shapes=[textual_twin, structural_twin])
    assert result.found is True
    assert result.shape is not None and result.shape.source == "structural-twin"


def test_empty_archive_none_found_names_dependency(tmp_path):
    assert read_archive(tmp_path) == []
    result = find_template({"req": 1}, "s", shapes=[])
    assert result.found is False
    assert result.shape is None
    assert result.detail["reason"] == "none-found"
    assert "substrate" in result.detail["dependency"].lower()
    assert result.detail["dependency"] == MISSING_SUBSTRATE_SURFACE


def test_no_contents_leak(tmp_path):
    plans = tmp_path / ".swarm" / "plans"
    plans.mkdir(parents=True)
    marker = "S3CR3T-contents-marker"
    record = _record([_task("req.spec", "A02", 0)], brief=f"brief {marker}")
    record["tasks"][0]["title"] = f"title {marker}"
    (plans / "one.json").write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / ".swarm" / "plans" / "bad.json").write_text("{not json", encoding="utf-8")
    shapes = read_archive(tmp_path)
    assert len(shapes) == 1  # malformed file skipped, fail-open
    assert marker not in repr(shapes[0])


def test_shape_fields_and_unknown_outcome():
    tasks = [
        _task("req.spec", "A02", 0),
        _task("design.blueprint", "A03", 1),
        _task("code.backend", "A05", 1),
        _task("code.backend", "A05", 2),
    ]
    shape = shape_of(_record(tasks), "src-1")
    assert isinstance(shape, GraphShape)
    assert shape.source == "src-1"
    assert shape.size == 4
    assert band_of(shape.size) == "s"
    assert dict(shape.archetypes) == {"req": 1, "design": 1, "code": 2}
    assert shape.wave_sizes == (1, 2, 1)
    assert shape.depth == 3
    # Plan records carry no outcome counters: marked unknown, never invented.
    assert shape.outcome == {"status": "unknown"}


def test_explicit_outcome_counters_adopted_not_invented():
    record = _record([_task("req.spec", "A02", 0)])
    record["outcome"] = {"passed": 9, "failed": 1}
    good = shape_of(record, "good")
    plain = shape_of(_record([_task("req.spec", "A02", 0)]), "plain")
    assert good.outcome == {"passed": 9, "failed": 1}
    result = find_template({"req": 1}, "xs", shapes=[plain, good])
    assert result.found is True
    assert result.shape is not None and result.shape.source == "good"
