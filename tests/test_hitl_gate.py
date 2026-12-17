"""HITL dispatch gate: refusal names open ids, answers persist to ledger and artifacts, timeout never resolves."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.atomic_file import write_text_atomic
from swarm.errors import ErrorCode
from swarm.hitl_gate import DispatchBlocked, HitlGate, check_dispatch, queue_presentation
from swarm.hitl_ledger import (
    HitlLedger,
    default_ledger,
    load_ledger,
    open_blocking_ids,
    render_markdown,
    save_json,
)


def _write_ledger(
    tmp_path: Path, ledger: HitlLedger | None = None
) -> tuple[HitlGate, Path, Path, HitlLedger]:
    led = default_ledger() if ledger is None else ledger
    md = tmp_path / "HITL_DECISIONS.md"
    js = tmp_path / "HITL_DECISIONS.json"
    save_json(led, js)
    write_text_atomic(md, render_markdown(led))
    return HitlGate(md, js), md, js, led


def test_gate_blocks_phase_with_open_blocking_ids(tmp_path: Path) -> None:
    gate, md, js, _led = _write_ledger(tmp_path)
    with pytest.raises(DispatchBlocked) as excinfo:
        gate.gate("PH-7", "PH-7.u1")
    err = excinfo.value
    assert err.code is ErrorCode.E_POLICY
    assert "BLOCKED_ON_HITL" in str(err)
    assert "PH-7.u1" in str(err)
    assert "HITL-01" in str(err) and "HITL-02" in str(err)
    assert err.details["blocking_ids"] == ["HITL-01", "HITL-02"]
    assert err.details["step_id"] == "PH-7.u1"
    # PH-8's blocking item is ANSWERED, so its gate passes.
    gate.gate("PH-8", "PH-8.u1")


def test_check_dispatch_directly_refuses_only_open_items(tmp_path: Path) -> None:
    _gate, _md, _js, led = _write_ledger(tmp_path)
    assert open_blocking_ids(led, "PH-7") == ["HITL-01", "HITL-02"]
    with pytest.raises(DispatchBlocked):
        check_dispatch(led, "PH-7", "step")
    check_dispatch(led, "PH-9", "step")


def test_record_answer_persists_ledger_and_artifacts_idempotently(tmp_path: Path) -> None:
    gate, md, js, _led = _write_ledger(tmp_path)
    artifact = tmp_path / "CONTEXT.md"
    artifact.write_text("# CONTEXT\n\nSome plan.\n", encoding="utf-8")
    updated = gate.record_answer("HITL-01", "wrap with catch_unwind", artifacts=[artifact])
    assert updated.status == "ANSWERED"
    assert updated.answer == "wrap with catch_unwind"
    reloaded = load_ledger(md, js)
    item = next(i for i in reloaded.items if i.id == "HITL-01")
    assert item.status == "ANSWERED"
    text = artifact.read_text(encoding="utf-8")
    assert "## HITL answers" in text
    assert "- HITL-01: wrap with catch_unwind" in text
    # Idempotent second call replaces the line rather than duplicating it.
    gate.record_answer("HITL-01", "wrap with catch_unwind", artifacts=[artifact])
    text2 = artifact.read_text(encoding="utf-8")
    assert text2.count("- HITL-01:") == 1
    # HITL-02 is still OPEN so PH-7 remains blocked; answering it clears the gate.
    with pytest.raises(DispatchBlocked):
        gate.gate("PH-7", "step")
    gate.record_answer("HITL-02", "dirty schedulers for I/O", artifacts=[artifact])
    gate.gate("PH-7", "step")
    assert gate.blocking("PH-7") == []


def test_on_timeout_leaves_item_open_and_unknown_raises(tmp_path: Path) -> None:
    gate, _md, _js, _led = _write_ledger(tmp_path)
    item = gate.on_timeout("HITL-02")
    assert item.status == "OPEN"
    assert item.answer is None
    with pytest.raises(ValueError):
        gate.on_timeout("HITL-404")


def test_queue_presentation_lists_open_blocking_items_only(tmp_path: Path) -> None:
    _gate, _md, _js, led = _write_ledger(tmp_path)
    items = queue_presentation(led)
    ids = [entry["id"] for entry in items]
    assert ids == ["HITL-01", "HITL-02"]
    assert all(entry["blocking_ids"] == [entry["id"]] for entry in items)
    assert all(entry["phase"] == "PH-7" for entry in items)


def test_artifact_answers_stay_under_section_and_replace_in_place(tmp_path: Path) -> None:
    gate, _md, _js, _led = _write_ledger(tmp_path)
    artifact = tmp_path / "PLAN.md"
    artifact.write_text(
        "# PLAN\n\n## HITL answers\n- HITL-02: old two\n\n## Next steps\n- keep\n",
        encoding="utf-8",
    )
    gate.record_answer("HITL-01", "one", artifacts=[artifact])
    text = artifact.read_text(encoding="utf-8")
    assert text.index("## HITL answers") < text.index("- HITL-01: one") < text.index("- HITL-02: old two")
    assert text.index("- HITL-02: old two") < text.index("## Next steps")
    gate.record_answer("HITL-02", "new two", artifacts=[artifact])
    updated = artifact.read_text(encoding="utf-8")
    assert updated.count("- HITL-02:") == 1
    assert "- HITL-02: new two" in updated
    assert "- HITL-02: old two" not in updated
    assert updated.index("- HITL-01: one") < updated.index("- HITL-02: new two")
    assert updated.index("- HITL-02: new two") < updated.index("## Next steps")


def test_artifact_exact_line_without_trailing_space_is_replaced(tmp_path: Path) -> None:
    gate, _md, _js, _led = _write_ledger(tmp_path)
    artifact = tmp_path / "PLAN.md"
    artifact.write_text("## HITL answers\n- HITL-01:\n", encoding="utf-8")
    gate.record_answer("HITL-01", "confirmed", artifacts=[artifact])
    text = artifact.read_text(encoding="utf-8")
    assert text.count("- HITL-01:") == 1
    assert "- HITL-01: confirmed" in text
