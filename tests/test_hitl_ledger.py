"""HITL ledger: render/parse round trip, validation, gate and answer recording."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_ledger import (
    DEFAULT_PHASES,
    HitlBlockedError,
    HitlLedger,
    answer,
    default_ledger,
    gate,
    load_ledger,
    open_blocking_count,
    open_blocking_ids,
    parse_markdown,
    render_markdown,
    save_json,
    validate,
)


def test_default_ledger_has_14_items_and_validates_cleanly():
    ledger = default_ledger()
    assert len(ledger.items) == 14
    assert sorted(ledger.phase_blockers) == sorted(DEFAULT_PHASES)
    assert validate(ledger, list(DEFAULT_PHASES)) == []
    ids = {item.id for item in ledger.items}
    assert ids == {f"HITL-{n:02d}" for n in range(1, 15)}
    blocking = sorted(item.id for item in ledger.items if item.blocking)
    assert blocking == ["HITL-01", "HITL-02", "HITL-03", "HITL-04", "HITL-05", "HITL-06"]
    assert open_blocking_ids(ledger) == ["HITL-01", "HITL-02"]
    assert open_blocking_count(ledger) == 2


def test_render_parse_round_trip_preserves_items_and_gates(tmp_path: Path):
    ledger = default_ledger()
    md = tmp_path / "ledger.md"
    rendered = render_markdown(ledger)
    md.write_text(rendered, encoding="utf-8")
    parsed = parse_markdown(md.read_text(encoding="utf-8"))
    assert validate(parsed, list(DEFAULT_PHASES)) == []
    assert parsed.phase_blockers == ledger.phase_blockers
    before = {item.id: item for item in ledger.items}
    after = {item.id: item for item in parsed.items}
    assert set(before) == set(after)
    for key, original in before.items():
        copy = after[key]
        assert copy.phase == original.phase
        assert copy.header == original.header
        assert copy.question == original.question
        assert copy.why == original.why
        assert copy.default == original.default
        assert copy.blocking == original.blocking
        assert copy.status == original.status
        assert copy.answer == original.answer
        assert [(o.label, o.description) for o in copy.options] == [
            (o.label, o.description) for o in original.options
        ]


def test_json_companion_round_trip(tmp_path: Path):
    ledger = default_ledger()
    json_path = tmp_path / "ledger.json"
    md_path = tmp_path / "absent.md"
    save_json(ledger, json_path)
    loaded = load_ledger(md_path, json_path)
    assert loaded.phase_blockers == ledger.phase_blockers
    assert [(i.id, i.status, i.answer, i.blocking) for i in loaded.items] == [
        (i.id, i.status, i.answer, i.blocking) for i in ledger.items
    ]
    assert validate(loaded, list(DEFAULT_PHASES)) == []


def test_validate_flags_missing_phase_unknown_blocker_and_duplicates():
    ledger = default_ledger()
    del ledger.phase_blockers["PH-9"]
    problems = validate(ledger, list(DEFAULT_PHASES))
    assert any("PH-9" in p and "phase_blockers" in p for p in problems)

    ledger = default_ledger()
    ledger.phase_blockers["PH-8"].append("HITL-99")
    problems = validate(ledger, list(DEFAULT_PHASES))
    assert any("unknown blocker id HITL-99" in p for p in problems)

    ledger = default_ledger()
    ledger.phase_blockers["PH-8"].append("HITL-10")
    problems = validate(ledger, list(DEFAULT_PHASES))
    assert any("HITL-10" in p and "not marked blocking" in p for p in problems)

    ledger = default_ledger()
    ledger.items.append(ledger.items[0])
    problems = validate(ledger, list(DEFAULT_PHASES))
    assert any("duplicate item id" in p for p in problems)


def test_gate_blocks_on_open_blocking_items_until_answered():
    ledger = default_ledger()
    with pytest.raises(HitlBlockedError) as excinfo:
        gate(ledger, "PH-7")
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert excinfo.value.details["ids"] == ["HITL-01", "HITL-02"]
    assert "HITL-01" in str(excinfo.value)

    answer(ledger, "HITL-01", "wrapped in catch_unwind")
    with pytest.raises(HitlBlockedError) as excinfo:
        gate(ledger, "PH-7")
    assert excinfo.value.details["ids"] == ["HITL-02"]

    answer(ledger, "HITL-02", "normal only for pure bounded calls")
    gate(ledger, "PH-7")  # unblocked
    assert open_blocking_count(ledger) == 0
    assert open_blocking_ids(ledger, "PH-7") == []
    # Answered phases pass.
    for phase in ("PH-8", "PH-9", "PH-10", "PH-11"):
        gate(ledger, phase)


def test_gate_unknown_phase_is_an_input_error():
    ledger = default_ledger()
    with pytest.raises(SwarmError) as excinfo:
        gate(ledger, "PH-999")
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_answer_rejects_unknown_id_and_empty_text():
    ledger = default_ledger()
    with pytest.raises(ValueError):
        answer(ledger, "HITL-404", "x")
    with pytest.raises(ValueError):
        answer(ledger, "HITL-01", "   ")


def test_repo_ledger_files_validate_when_present():
    root = Path(__file__).resolve().parents[1]
    md = root / ".planning" / "HITL_DECISIONS.md"
    js = root / ".planning" / "HITL_DECISIONS.json"
    if not md.exists():
        pytest.skip(".planning/HITL_DECISIONS.md not present in this checkout")
    ledger = load_ledger(md, js if js.exists() else None)
    assert len(ledger.items) == 14
    assert set(ledger.phase_blockers) >= set(DEFAULT_PHASES)
    assert validate(ledger, list(DEFAULT_PHASES)) == []


def test_empty_ledger_is_valid_without_known_phases():
    assert validate(HitlLedger()) == []
