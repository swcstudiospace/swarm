"""swarm.gate_evidence: gate-verdict evidence citations (X6 ledger audit spine).

Ledger-source citations carry seqs/entry ids; local-source citations carry
msg_ids plus the local-only mark; unknown provenance stays marked unknown
and is never upgraded.
"""

from swarm.gate_evidence import cite_gate_evidence, cite_gate_evidences

DIGEST = "sha256:" + "ab" * 32


def verdict(gate="quality", value="pass", task_id="T1-be"):
    return {"gate": gate, "verdict": value, "task_id": task_id, "findings": []}


def test_ledger_citations_carry_seqs():
    proof = {
        "source": "ledger",
        "events": [{"seq": 7}, {"seq": 8, "entry_id": "entry-1"}],
    }
    got = cite_gate_evidence(verdict(), proof, handover_digest=DIGEST)
    assert got["source"] == "ledger"
    assert got["local_only"] is False
    assert got["refs"] == [{"seq": 7}, {"seq": 8, "entry_id": "entry-1"}]
    assert got["gate"] == "quality" and got["verdict"] == "pass"
    assert got["task_id"] == "T1-be"
    assert got["handover_digest"] == DIGEST


def test_ledger_entry_id_without_seq_still_cites():
    proof = {"source": "ledger", "events": [{"entry_id": "entry-9"}]}
    got = cite_gate_evidence(verdict(gate="review"), proof)
    assert got["source"] == "ledger"
    assert got["refs"] == [{"entry_id": "entry-9"}]


def test_ledger_proof_without_ids_cites_nothing_but_stays_labeled():
    proof = {"source": "ledger", "events": [{"msg_id": "abc"}]}
    got = cite_gate_evidence(verdict(), proof)
    assert got["source"] == "ledger"
    assert got["refs"] == []
    assert "cites nothing" in got["note"]


def test_local_citations_carry_msg_ids_and_local_only_mark():
    proof = {"source": "local", "events": [{"msg_id": "aaa"}, {"msg_id": "bbb"}]}
    got = cite_gate_evidence(verdict(), proof, handover_digest=DIGEST)
    assert got["source"] == "local"
    assert got["local_only"] is True
    assert got["refs"] == [{"msg_id": "aaa"}, {"msg_id": "bbb"}]
    assert "local-only" in got["note"] and "chain intact" in got["note"]
    assert DIGEST in got["note"]  # provenance via the handover, never a log path


def test_local_citation_without_handover_is_unbound_not_path():
    proof = {"source": "local", "events": [{"msg_id": "aaa"}]}
    got = cite_gate_evidence(verdict(), proof)
    assert got["source"] == "local" and got["local_only"] is True
    assert got["handover_digest"] is None
    assert "unbound" in got["note"]


def test_unknown_stays_marked_when_source_missing():
    proof = {"events": [{"msg_id": "aaa"}, {"seq": 3}]}
    got = cite_gate_evidence(verdict(), proof)
    assert got["source"] == "unknown"
    assert got["refs"] == []  # present ids are never upgraded into a citation
    assert got["local_only"] is False
    assert "never upgraded" in got["note"]


def test_unknown_stays_marked_for_unrecognized_source_and_no_proof():
    for proof in ({"source": "substrate", "events": [{"seq": 1}]}, None, {}):
        got = cite_gate_evidence(verdict(), proof)
        assert got["source"] == "unknown"
        assert got["refs"] == []


def test_malformed_handover_digest_is_dropped():
    proof = {"source": "local", "events": [{"msg_id": "aaa"}]}
    got = cite_gate_evidence(verdict(), proof, handover_digest="events.jsonl")
    assert got["handover_digest"] is None


def test_batch_cites_every_verdict_against_one_proof():
    proof = {"source": "local", "events": [{"msg_id": "aaa"}]}
    rows = {"quality": verdict("quality"), "review": verdict("review", "fail")}
    got = cite_gate_evidences(rows, proof, handover_digest=DIGEST)
    assert set(got) == {"quality", "review"}
    assert all(c["source"] == "local" and c["local_only"] is True for c in got.values())
    assert got["review"]["verdict"] == "fail"
    assert got["quality"]["refs"] == [{"msg_id": "aaa"}]
