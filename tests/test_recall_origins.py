"""X2 hindsight write-back: origin-marked packs, render citations, re-consumption counts.

Advisory-only preserved: fetch_pack never raises and never gates dispatch;
entries without lane-origin metadata pack exactly as before (``{"kind", "text"}``).
"""

from swarm import recall


def _serve(monkeypatch, entries):
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", lambda tool, args, env=None, **kw: entries)


def test_origin_marker_attaches_origin_and_id(monkeypatch):
    _serve(
        monkeypatch,
        [
            {
                "id": "mem_lane_1",
                "kind": "fact",
                "scope": "graph:g1",
                "subject": "stale handover",
                "version": 1,
                "text": "rework loop caused by stale handover",
                "origin": "lane-writeback",
            },
            {"id": "mem_lane_2", "kind": "fact", "scope": "graph:g1", "text": "cache keys need a version suffix", "writer": "swarm-a05-be"},
            {"id": "mem_plain", "kind": "fact", "scope": "repo:acme/widgets", "text": "plain outcome text"},
        ],
    )
    out = recall.fetch_pack("T-1", "code.backend", None)
    assert out["source"] == "memory"
    marked, surfaced, plain = out["pack"]
    assert marked["origin"] == "lane-writeback" and marked["id"] == "mem_lane_1"
    assert surfaced["origin"] == "lane-writeback" and surfaced["id"] == "mem_lane_2"
    assert set(plain) == {"kind", "text"}


def test_non_origin_packs_unchanged(monkeypatch):
    # Today's wire shape (FakeSubstrate corpus: id/kind/subject/version/scope/text,
    # no lane-origin field anywhere) packs exactly as before.
    _serve(
        monkeypatch,
        [
            {
                "id": "mem_old",
                "kind": "decision",
                "subject": "db choice",
                "version": 3,
                "scope": "repo:acme/widgets",
                "text": "use postgres 16",
            },
            {"id": "mem_new_0", "kind": "fact", "scope": "repo:acme/widgets", "text": "retro note 0: cache warmed"},
        ],
    )
    out = recall.fetch_pack("T-1", "code.backend", None)
    assert all(set(item) == {"kind", "text"} for item in out["pack"])
    section = recall.render_section(out)
    assert "lane-writeback" not in section


def test_foreign_marker_and_writer_ignored(monkeypatch):
    _serve(
        monkeypatch,
        [
            {"id": "mem_x", "kind": "fact", "text": "rework happened", "origin": "something-else", "writer": "human"},
            {"kind": "fact", "text": "rework again", "origin": "lane-writeback"},
            {"id": 123, "kind": "fact", "text": "rework a third time", "writer": "swarm-a05-be"},
        ],
    )
    out = recall.fetch_pack("T-1", "code.backend", None)
    foreign, noid, nonstr = out["pack"]
    assert set(foreign) == {"kind", "text"}
    assert noid["origin"] == "lane-writeback" and "id" not in noid
    assert nonstr["origin"] == "lane-writeback" and "id" not in nonstr


def test_render_section_cites_origin_and_id():
    section = recall.render_section(
        {
            "pack": [
                {"kind": "rework-cause", "text": "stale handover", "origin": "lane-writeback", "id": "mem_lane_1"},
                {"kind": "outcome", "text": "plain outcome text"},
            ],
            "source": "memory",
        }
    )
    assert "- [rework-cause] stale handover (lane-writeback, mem_lane_1)" in section
    assert "- [outcome] plain outcome text\n" in section
    assert "the gate decides" in section  # advisory wording kept


def test_compare_counts_reconsumed_origin_items():
    rows = [
        {"notes_json": {"recall": {"present": True, "items": 2, "origin_items": 2}}, "rework_loops": 0},
        {"notes": {"recall": {"present": True, "items": 1, "origins": ["mem_lane_1"]}}, "rework_loops": 1},
        {"notes_json": {"recall": {"present": False, "items": 0}}, "rework_loops": 0},
    ]
    out = recall.compare(rows)
    assert out["origin_reconsumed"] == {"with_pack": 3, "without_pack": 0}
    assert out["with_pack"]["n"] == 2 and out["without_pack"]["n"] == 1


def test_compare_omits_origin_when_absent():
    assert recall.compare([]) == {
        "with_pack": {"rework_rate": 0.0, "first_pass_rate": 0.0, "n": 0},
        "without_pack": {"rework_rate": 0.0, "first_pass_rate": 0.0, "n": 0},
    }
    out = recall.compare(
        [
            {"notes_json": {"recall": {"present": True, "items": 1}}, "rework_loops": 0},
        ]
    )
    assert "origin_reconsumed" not in out
