"""U29: WorkbookStep.depends_on — round-trip, validation, backfill, prose report."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from swarm.errors import SwarmError
from swarm.workbook import (
    WorkbookStep,
    backfill_depends_on_file,
    find_dependency_prose_candidates,
    format_prose_dependency_report,
    serialize_workbook,
    verify_workbook,
)


def _wb_bytes(steps):
    return json.dumps({"steps": steps}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load(steps):
    body = _wb_bytes(steps)
    ref = {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"}
    return verify_workbook(ref, fetch=lambda r: body)


def test_depends_on_round_trip():
    wb = _load([{"id": "a"}, {"id": "b", "depends_on": ["a"]}])
    assert wb.steps[0].depends_on == ()
    assert wb.steps[1].depends_on == ("a",)
    body = serialize_workbook(wb)
    again = verify_workbook(
        {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"},
        fetch=lambda r: body,
    )
    assert again.steps[1].depends_on == ("a",)
    assert b'"depends_on":["a"]' in body


def test_absent_depends_on_defaults_empty():
    wb = _load([{"id": "a", "guards": []}])
    assert wb.steps[0].depends_on == ()


def test_unknown_dependency_refused_naming_both():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "b", "depends_on": ["nope"]}])
    assert "unknown step" in str(ei.value)
    assert "b" in str(ei.value) and "nope" in str(ei.value)


def test_self_dependency_refused():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "a", "depends_on": ["a"]}])
    assert "itself" in str(ei.value) or "self" in str(ei.value)


def test_two_cycle_refused_with_deterministic_cycle_report():
    with pytest.raises(SwarmError) as ei:
        _load([{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}])
    assert "cycle" in str(ei.value)
    assert "a -> b -> a" in str(ei.value)


def test_longer_cycle_refused():
    with pytest.raises(SwarmError) as ei:
        _load([
            {"id": "a", "depends_on": ["c"]},
            {"id": "b", "depends_on": ["a"]},
            {"id": "c", "depends_on": ["b"]},
        ])
    assert "cycle" in str(ei.value)


def test_constructed_step_dependencies_validate_directly():
    from swarm.workbook import validate_step_dependencies

    validate_step_dependencies((WorkbookStep(id="a"), WorkbookStep(id="b", depends_on=("a",))))
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="b", depends_on=("ghost",)),))


def test_backfill_idempotent_second_run_byte_identical(tmp_path):
    path = tmp_path / "wb.json"
    path.write_bytes(_wb_bytes([{"id": "a"}, {"id": "b", "depends_on": ["a"]}]))
    assert backfill_depends_on_file(path) is True
    after_first = path.read_bytes()
    doc = json.loads(after_first)
    assert doc["steps"][0]["depends_on"] == []
    assert doc["steps"][1]["depends_on"] == ["a"]
    assert backfill_depends_on_file(path) is False
    assert path.read_bytes() == after_first


def test_backfill_bare_list_and_invalid_json(tmp_path):
    path = tmp_path / "wb.json"
    path.write_text(json.dumps([{"id": "a"}]))
    assert backfill_depends_on_file(path) is True
    assert json.loads(path.read_bytes()) == [{"id": "a", "depends_on": []}]
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(bad)


def test_prose_candidate_report_finds_planted_line_and_writes_nothing(tmp_path):
    path = tmp_path / "notes.md"
    original = "# Plan\nStep b depends on a.\nStep c is BLOCKED BY d.\nNothing here.\n"
    path.write_text(original)
    candidates = find_dependency_prose_candidates([path])
    assert [c["line"] for c in candidates] == [2, 3]
    report = format_prose_dependency_report(candidates)
    assert "notes.md:2:" in report and "depends on a" in report
    assert path.read_text() == original


def test_long_dependency_chain_does_not_hit_recursion_limit():
    from swarm.workbook import validate_step_dependencies

    steps = tuple(
        WorkbookStep(id=f"s{i}", depends_on=(f"s{i - 1}",) if i else ())
        for i in range(5000)
    )
    validate_step_dependencies(steps)  # must not raise RecursionError
    cyclic = (WorkbookStep(id="s0", depends_on=("s4999",)),) + steps[1:]
    with pytest.raises(SwarmError) as ei:
        validate_step_dependencies(cyclic)
    assert "cycle" in str(ei.value)


def test_duplicate_step_id_refused_even_when_shadowed_step_has_unknown_dep():
    from swarm.workbook import validate_step_dependencies

    with pytest.raises(SwarmError) as ei:
        validate_step_dependencies((
            WorkbookStep(id="a", depends_on=("ghost",)),
            WorkbookStep(id="a"),
        ))
    assert "duplicate" in str(ei.value)


@pytest.mark.parametrize("bad", ["a", {"a": 1}, ["a", 1], [None]])
def test_malformed_depends_on_types_refused_not_coerced(bad):
    with pytest.raises(SwarmError):
        _load([{"id": "a"}, {"id": "b", "depends_on": bad}])


def test_guards_scalar_and_non_string_entries_refused_not_coerced():
    wb = _load([{"id": "a", "guards": ["workbook.evidence-required"]}])
    assert wb.steps[0].guards == ("workbook.evidence-required",)
    for bad in ["workbook.evidence-required", 123, {"a": 1}, [123], [None]]:
        with pytest.raises(SwarmError):
            _load([{"id": "a", "guards": bad}])


def test_backfill_preserves_formatting_and_fails_loud_on_non_object(tmp_path):
    path = tmp_path / "wb.json"
    original = (
        '{\n  "steps": [\n    {\n      "id": "a",\n      "acceptance": "café"\n    },\n'
        '    {\n      "id": "b",\n      "depends_on": [\n        "a"\n      ]\n    }\n  ]\n}\n'
    )
    path.write_text(original, encoding="utf-8")
    assert backfill_depends_on_file(path) is True
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n") and "café" in text and "\\u00e9" not in text
    assert '\n  "steps"' in text and '"id": "a",\n      "acceptance": "café", "depends_on": []' in text
    assert json.loads(text)["steps"][0]["depends_on"] == []
    assert [p.name for p in tmp_path.iterdir()] == ["wb.json"]  # no temp leftovers
    bad = tmp_path / "bad.json"
    bad.write_text('{"steps": ["nope"]}')
    with pytest.raises(SwarmError):
        backfill_depends_on_file(bad)
    assert bad.read_text() == '{"steps": ["nope"]}'


def test_prose_scan_skips_symlinks_and_binary(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("x depends on y\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "real.md").write_text("real depends on it\n")
    (root / "bin.md").write_bytes(b"\xff\xfe depends on z\n")
    try:
        (root / "linkdir").symlink_to(outside, target_is_directory=True)
        (root / "link.md").symlink_to(outside / "secret.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    candidates = find_dependency_prose_candidates([root, root / "link.md"])
    assert [c["path"] for c in candidates] == [str(root / "real.md")]


def test_backfill_through_symlink_preserves_link_and_updates_target(tmp_path):
    real = tmp_path / "real.json"
    real.write_bytes(_wb_bytes([{"id": "a"}]))
    link = tmp_path / "link.json"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert backfill_depends_on_file(link) is True
    assert link.is_symlink()
    assert json.loads(real.read_bytes())["steps"][0]["depends_on"] == []
    assert json.loads(link.read_bytes())["steps"][0]["depends_on"] == []


def test_prose_scan_skips_explicit_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "pipe.md"
    try:
        os.mkfifo(fifo)
    except (OSError, AttributeError, NotImplementedError):
        pytest.skip("mkfifo unavailable")
    assert find_dependency_prose_candidates([fifo]) == []


def test_legacy_numeric_fields_coerced_not_rejected():
    wb = _load([
        {"id": "123", "tools": [123], "skills": [42], "checks": [7], "acceptance": 42},
        {"id": "b", "depends_on": ["123"]},
    ])
    assert wb.steps[0].id == "123"
    assert wb.steps[0].tools == ("123",)
    assert wb.steps[0].skills == ("42",)
    assert wb.steps[0].checks == ("7",)
    assert wb.steps[0].acceptance == "42"
    assert wb.steps[1].depends_on == ("123",)
    for bad_tools in ([None], [True], [1.5]):
        with pytest.raises(SwarmError):
            _load([{"id": "a", "tools": bad_tools}])
    with pytest.raises(SwarmError):
        _load([{"id": "a", "acceptance": True}])


def test_backfill_preserves_crlf_newlines(tmp_path):
    path = tmp_path / "wb.json"
    path.write_bytes(b'{\r\n  "steps": [\r\n    {"id": "a"}\r\n  ]\r\n}\r\n')
    assert backfill_depends_on_file(path) is True
    data = path.read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n")
    assert json.loads(data)["steps"][0]["depends_on"] == []


def test_backfill_refuses_fifo_and_symlink_to_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "pipe.json"
    try:
        os.mkfifo(fifo)
    except (OSError, AttributeError, NotImplementedError):
        pytest.skip("mkfifo unavailable")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(fifo)
    link = tmp_path / "link.json"
    try:
        link.symlink_to(fifo)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(link)


def test_backfill_refuses_symlink_escaping_parent_and_preserves_outside_file(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "wb.json"
    original = _wb_bytes([{"id": "a"}])
    secret.write_bytes(original)
    root = tmp_path / "root"
    root.mkdir()
    link = root / "wb.json"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(link)
    assert secret.read_bytes() == original
    assert link.is_symlink()


def test_backfill_refuses_oversized_file(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    monkeypatch.setattr(workbook_module, "_WORKBOOK_BACKFILL_MAX_BYTES", 8)
    path = tmp_path / "wb.json"
    original = _wb_bytes([{"id": "a"}])
    path.write_bytes(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_bytes() == original


def test_backfill_refuses_duplicate_steps_key(tmp_path):
    path = tmp_path / "wb.json"
    original = '{"steps": [{"id": "x"}], "steps": [{"id": "a"}]}'
    path.write_text(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_text() == original


def test_verify_refuses_duplicate_keys_and_deep_nesting_as_swarm_error():
    for body in [
        b'{"steps": [{"id": "x"}], "steps": [{"id": "a"}]}',
        b'{"steps": [{"id": "a", "id": "b"}]}',
        b'{"steps": [{"id": "a", "depends_on": [], "depends_on": []}]}',
    ]:
        ref = {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"}
        with pytest.raises(SwarmError):
            verify_workbook(ref, fetch=lambda r, b=body: b)
    deep = ("[" * 10000 + "]" * 10000).encode()
    ref = {"digest": hashlib.sha256(deep).hexdigest(), "handle": "wb"}
    with pytest.raises(SwarmError):
        verify_workbook(ref, fetch=lambda r: deep)


def test_backfill_refuses_deep_nesting_and_scan_rejects_mismatched(tmp_path):
    from swarm.workbook import _json_scan_value

    path = tmp_path / "wb.json"
    original = "[" * 10000 + "]" * 10000
    path.write_text(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_text() == original
    with pytest.raises(ValueError):
        _json_scan_value("[}]", 0)
    with pytest.raises(ValueError):
        _json_scan_value("{]", 0)


def test_backfill_refuses_symlinked_directory_component(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "wb.json"
    original = _wb_bytes([{"id": "a"}])
    secret.write_bytes(original)
    named = tmp_path / "named"
    named.mkdir()
    try:
        (named / "linkdir").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(named / "linkdir" / "wb.json")
    assert secret.read_bytes() == original


def test_prose_scan_refuses_explicit_path_through_symlinked_dir(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("x depends on y\n")
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "linkdir").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert find_dependency_prose_candidates([root / "linkdir" / "secret.md"]) == []
    assert find_dependency_prose_candidates([root / "linkdir"]) == []


def test_non_string_id_refused_and_scalar_legacy_fields_fail_loud():
    for bad_id in (0, 123, True, None):
        with pytest.raises(SwarmError):
            _load([{"id": bad_id}])
    for field_name in ("tools", "skills", "checks"):
        for bad in ("tool-name", 123, {"a": 1}):
            with pytest.raises(SwarmError):
                _load([{"id": "a", field_name: bad}])


def test_backfill_and_explicit_prose_traverse_deep_symlinked_ancestor_as_named(tmp_path):
    # Ancestors above the caller-named directory are traversed as named
    # (e.g. a symlinked system /tmp above the named root); the named
    # directory itself is pinned by inode identity.
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "sub" / "wb.json"
    (outside / "sub").mkdir(parents=True)
    original = _wb_bytes([{"id": "a"}])
    secret.write_bytes(original)
    (outside / "sub" / "secret.md").write_text("x depends on y\n")
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "linkdir").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert backfill_depends_on_file(root / "linkdir" / "sub" / "wb.json") is True
    assert json.loads(secret.read_bytes())["steps"][0]["depends_on"] == []
    assert [c["path"] for c in find_dependency_prose_candidates([root / "linkdir" / "sub" / "secret.md"])] == [str(root / "linkdir" / "sub" / "secret.md")]
    assert find_dependency_prose_candidates([root / "linkdir" / "sub"]) != []


def test_backfill_refuses_hardlink_to_outside_file(tmp_path):
    # F-46: a hardlink planted in the allowed parent to an outside
    # workbook passes type checks but has st_nlink > 1; refuse it.
    outside = tmp_path / "outside.json"
    original = _wb_bytes([{"id": "a"}])
    outside.write_bytes(original)
    root = tmp_path / "root"
    root.mkdir()
    planted = root / "wb.json"
    try:
        os.link(outside, planted)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks unavailable")
    with pytest.raises(SwarmError):
        backfill_depends_on_file(planted)
    assert outside.read_bytes() == original
    assert planted.read_bytes() == original


def test_empty_and_bool_id_refused():
    for steps in ([{"id": ""}], [{"id": False}], [{"id": "a", "depends_on": [""]}]):
        with pytest.raises(SwarmError):
            _load(steps)
    from swarm.workbook import validate_step_dependencies
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id=""),))


@pytest.mark.parametrize("bad", ["a b", "a b", "ab", "ab", "ab"])
def test_unicode_line_break_controls_refused_everywhere(bad):
    from swarm.workbook import Workbook, WorkbookRef, render_brief, validate_step_dependencies

    with pytest.raises(SwarmError):
        _load([{"id": bad}])
    with pytest.raises(SwarmError):
        _load([{"id": "a", "acceptance": bad}])
    with pytest.raises(SwarmError):
        _load([{"id": "a", "tools": [bad]}])
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a", acceptance=bad),))
    with pytest.raises(SwarmError):
        render_brief(Workbook(ref=WorkbookRef(digest="x", handle="wb"), steps=(WorkbookStep(id="a", tools=(bad,)),)), [])


def test_giant_tool_entry_refused():
    with pytest.raises(SwarmError):
        _load([{"id": "a", "tools": ["x" * 1025]}])


def test_prose_scan_skips_oversized_explicit_file(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    monkeypatch.setattr(workbook_module, "_WORKBOOK_BACKFILL_MAX_BYTES", 8)
    path = tmp_path / "big.md"
    path.write_text("x depends on y\n")
    assert find_dependency_prose_candidates([path]) == []


def test_prose_scan_skips_hardlink_to_outside_file(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("x depends on y\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "real.md").write_text("real depends on it\n")
    try:
        os.link(outside, root / "planted.md")
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks unavailable")
    candidates = find_dependency_prose_candidates([root])
    assert [c["path"] for c in candidates] == [str(root / "real.md")]


@pytest.mark.parametrize("const", ["NaN", "Infinity", "-Infinity"])
def test_strict_json_refuses_nonstandard_constants(tmp_path, const):
    for body in [
        f'{{"steps": [{{"id": "a", "x": {const}}}]}}'.encode(),
        f'{{"steps": [{{"id": "a"}}], "x": {const}}}'.encode(),
    ]:
        ref = {"digest": hashlib.sha256(body).hexdigest(), "handle": "wb"}
        with pytest.raises(SwarmError):
            verify_workbook(ref, fetch=lambda r, b=body: b)
    path = tmp_path / "wb.json"
    original = f'{{"steps": [{{"id": "a", "x": {const}}}]}}'
    path.write_text(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_text() == original


def test_backfill_open_failure_raises_swarm_error_not_type_error(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    monkeypatch.setattr(workbook_module, "_open_file_relative", lambda *a, **k: None)
    path = tmp_path / "wb.json"
    original = _wb_bytes([{"id": "a"}])
    path.write_bytes(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_bytes() == original


def test_backfill_replace_dir_open_failure_raises_swarm_error_not_type_error(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    original_open = workbook_module._open_directory_relative
    calls = []

    def fake_open(start_fd, parts):
        calls.append(parts)
        return original_open(start_fd, parts) if len(calls) == 1 else None

    monkeypatch.setattr(workbook_module, "_open_directory_relative", fake_open)
    path = tmp_path / "wb.json"
    original = _wb_bytes([{"id": "a"}])
    path.write_bytes(original)
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.read_bytes() == original


def test_backfill_tolerates_ctime_change_during_read(tmp_path, monkeypatch):
    path = tmp_path / "wb.json"
    path.write_bytes(_wb_bytes([{"id": "a"}]))
    path.chmod(0o644)
    real_read = os.read
    done = []

    def fake_read(fd, n):
        chunk = real_read(fd, n)
        if chunk and not done:
            done.append(True)
            path.chmod(0o600)  # bumps ctime, not mtime/size
        return chunk

    monkeypatch.setattr(os, "read", fake_read)
    assert backfill_depends_on_file(path) is True
    assert json.loads(path.read_bytes())["steps"][0]["depends_on"] == []


@pytest.mark.parametrize("bad", ["a\nStep forged", "a\rStep forged", "a\tb", "a\x00b", "a\x1bb", "a\x7fb"])
def test_control_characters_in_id_refused(bad):
    from swarm.workbook import validate_step_dependencies

    with pytest.raises(SwarmError):
        _load([{"id": bad}])
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id=bad),))
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a", depends_on=(bad,)),))


@pytest.mark.parametrize("bad", ["ok\nStep forged", "ok\rx", "ok\x00x", "ok\x7fx"])
def test_control_characters_in_acceptance_refused(bad):
    from swarm.workbook import validate_step_dependencies

    with pytest.raises(SwarmError):
        _load([{"id": "a", "acceptance": bad}])
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a", acceptance=bad),))


def test_backfill_tolerates_ctime_change_before_replace(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    path = tmp_path / "wb.json"
    path.write_bytes(_wb_bytes([{"id": "a"}]))
    path.chmod(0o644)
    real_entries = workbook_module._json_object_entries
    done = []

    def fake_entries(text, start):
        if not done:
            done.append(True)
            path.chmod(0o600)  # bumps ctime only, after identity is captured
        return real_entries(text, start)

    monkeypatch.setattr(workbook_module, "_json_object_entries", fake_entries)
    assert backfill_depends_on_file(path) is True
    assert json.loads(path.read_bytes())["steps"][0]["depends_on"] == []


@pytest.mark.parametrize("field_name", ["tools", "skills", "checks", "guards"])
def test_control_characters_in_list_fields_refused_everywhere(field_name):
    from swarm.workbook import Workbook, WorkbookRef, render_brief, validate_step_dependencies

    bad = "x\nStep forged: evil"
    with pytest.raises(SwarmError):
        _load([{"id": "a", field_name: [bad]}])
    step = WorkbookStep(id="a", **{field_name: (bad,)})
    with pytest.raises(SwarmError):
        validate_step_dependencies((step,))
    wb = Workbook(ref=WorkbookRef(digest="d", handle="h"), steps=(step,))
    with pytest.raises(SwarmError):
        render_brief(wb, [])


def test_non_string_acceptance_refused_in_validate_and_render():
    from swarm.workbook import Workbook, WorkbookRef, render_brief, validate_step_dependencies

    step = WorkbookStep(id="a", acceptance=123)  # type: ignore[arg-type]
    with pytest.raises(SwarmError):
        validate_step_dependencies((step,))
    wb = Workbook(ref=WorkbookRef(digest="d", handle="h"), steps=(step,))
    with pytest.raises(SwarmError):
        render_brief(wb, [])


def test_negative_and_huge_legacy_ints_refused():
    for bad in (-1, 10**21):
        with pytest.raises(SwarmError):
            _load([{"id": "a", "tools": [bad]}])
        with pytest.raises(SwarmError):
            _load([{"id": "a", "acceptance": bad}])


def test_json_object_entries_out_of_range_start_raises_value_error():
    from swarm.workbook import _json_array_element_spans, _json_object_entries

    with pytest.raises(ValueError):
        _json_object_entries("", 0)
    with pytest.raises(ValueError):
        _json_object_entries("{}", 2)
    with pytest.raises(ValueError):
        _json_array_element_spans("", 0)
    with pytest.raises(ValueError):
        _json_array_element_spans("[]", 2)


def test_pinned_directory_refuses_symlink_at_stop(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    linkdir = tmp_path / "linkdir"
    try:
        linkdir.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    from swarm.workbook import _open_pinned_directory

    with pytest.raises(OSError):
        fd = _open_pinned_directory(linkdir, stop_at=linkdir)
        os.close(fd)


@pytest.mark.parametrize("bad", ["a\u202eb", "a\u2066b", "a\u200eb", "a\u061cb"])
def test_bidi_controls_refused_everywhere(bad):
    from swarm.workbook import Workbook, WorkbookRef, render_brief, validate_step_dependencies

    with pytest.raises(SwarmError):
        _load([{"id": bad}])
    with pytest.raises(SwarmError):
        _load([{"id": "a", "acceptance": bad}])
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a", depends_on=(bad,)),))
    wb = Workbook(ref=WorkbookRef(digest="d", handle="h"), steps=(WorkbookStep(id="a", acceptance=bad),))
    with pytest.raises(SwarmError):
        render_brief(wb, [])


def test_oversized_id_acceptance_and_depends_on_refused_everywhere():
    from swarm.workbook import Workbook, WorkbookRef, render_brief, validate_step_dependencies

    big = "x" * 1025
    with pytest.raises(SwarmError):
        _load([{"id": big}])
    with pytest.raises(SwarmError):
        _load([{"id": "a", "acceptance": big}])
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a", acceptance=big),))
    with pytest.raises(SwarmError):
        validate_step_dependencies((WorkbookStep(id="a"), WorkbookStep(id="b", depends_on=(big,))))
    wb = Workbook(ref=WorkbookRef(digest="d", handle="h"), steps=(WorkbookStep(id="a", depends_on=(big,)),))
    with pytest.raises(SwarmError):
        render_brief(wb, [])
    with pytest.raises(SwarmError):
        render_brief(Workbook(ref=WorkbookRef(digest="d", handle="h"), steps=(WorkbookStep(id=""),)), [])


def test_prose_scan_skips_control_lines_and_report_escapes(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("good depends on it\nbad \x1b[31mdepends on it\n", encoding="utf-8")
    candidates = find_dependency_prose_candidates([path])
    assert [c["line"] for c in candidates] == [1]
    report = format_prose_dependency_report([{"path": "p\x1b.md", "line": 1, "text": "x\x1b depends on y"}])
    assert "\x1b" not in report and "\\u001b" in report


def test_failed_exchange_back_preserves_previous_content(tmp_path, monkeypatch):
    from swarm import workbook as workbook_module

    dir_fd = os.open(tmp_path, os.O_RDONLY)
    try:
        (tmp_path / "a.txt").write_text("a")
        (tmp_path / "b.txt").write_text("b")
        if not workbook_module._rename_exchange(dir_fd, "a.txt", "b.txt"):
            pytest.skip("RENAME_EXCHANGE unavailable")
        workbook_module._rename_exchange(dir_fd, "a.txt", "b.txt")
    finally:
        os.close(dir_fd)
    real_exchange = workbook_module._rename_exchange
    calls = []

    def fake_exchange(fd, a, b):
        calls.append(a)
        if len(calls) == 1:
            result = real_exchange(fd, a, b)
            corrupt_fd = os.open(a, os.O_WRONLY, dir_fd=fd)
            try:
                os.write(corrupt_fd, b"corrupted")
            finally:
                os.close(corrupt_fd)
            return result
        return False

    monkeypatch.setattr(workbook_module, "_rename_exchange", fake_exchange)
    path = tmp_path / "wb.json"
    path.write_bytes(_wb_bytes([{"id": "a"}]))
    with pytest.raises(SwarmError):
        backfill_depends_on_file(path)
    assert path.exists()
    assert list(tmp_path.glob("*.tmp"))
