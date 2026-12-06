"""X3 template scorecard counters: hand-computed numbers match.

Fixture history (hand-computed, read the asserts as the worksheet):

- P1 cited (template.source_graph=corr-old-1), tasks T1/T2:
  T1 verdicts [review pass], no rework -> first-pass.
  T2 verdicts [review pass, quality pass], no rework -> first-pass.
  => P1 first_pass.
- P2 cited, task T3: verdicts [review pass] but rework_loops=1
  (one CHANGES_REQUESTED behind it) => reworked, NOT first-pass.
- P3 uncited, tasks T4/T5: T4 verdicts [review fail], no rework => failed;
  T5 has no verdict rows (unknown task) => P3 failed.
- P4 uncited, task T6 with no outcome row at all => unknown.

Groups:
- cited:   plans 2, with_outcomes 2, first_pass 1, reworked 1,
           first_pass_rate 1/2, rework_rate 1/2.
- uncited: plans 2, with_outcomes 1, first_pass 0, reworked 0,
           failed 1, unknown 1,
           first_pass_rate 0/1, rework_rate 0/1.
- totals:  plans 4, with_outcomes 3, first_pass 1, reworked 1,
           first_pass_rate 1/3, rework_rate 1/3.
"""

from conftest import ROOT  # noqa: F401  (puts the checkout on sys.path)

from swarm import template_stats as ts


def _plan(corr, tasks, cited_from=None):
    plan = {"correlation_id": corr, "tasks": [{"task_id": tid} for tid in tasks]}
    if cited_from is not None:
        plan["template"] = {"source_graph": cited_from, "shape": "waves-first"}
    return plan


P1 = _plan("corr-p1", ["T1", "T2"], cited_from="corr-old-1")
P2 = _plan("corr-p2", ["T3"], cited_from="corr-old-2")
P3 = _plan("corr-p3", ["T4", "T5"])
P4 = _plan("corr-p4", ["T6"])
PLANS = [P1, P2, P3, P4]

OUTCOMES = {
    "T1": {"rework_loops": 0, "rework_transitions": 0, "verdicts": [{"gate": "review", "verdict": "pass"}]},
    "T2": {
        "rework_loops": 0,
        "rework_transitions": 0,
        "verdicts": [{"gate": "review", "verdict": "pass"}, {"gate": "quality", "verdict": "pass"}],
    },
    "T3": {"rework_loops": 1, "rework_transitions": 1, "verdicts": [{"gate": "review", "verdict": "pass"}]},
    "T4": {"rework_loops": 0, "rework_transitions": 0, "verdicts": [{"gate": "review", "verdict": "fail"}]},
    "T5": {"rework_loops": 0, "rework_transitions": 0, "verdicts": []},
}


def test_citation_marks_the_cited_group():
    assert ts.group_of(P1) == "cited"
    assert ts.group_of(P2) == "cited"
    assert ts.group_of(P3) == "uncited"
    assert ts.group_of(P4) == "uncited"


def test_citation_shapes():
    assert ts.is_cited({"template": {"source_graph": "corr-x", "shape": "s"}})
    assert ts.is_cited({"template_source": "corr-x"})
    assert not ts.is_cited({})
    assert not ts.is_cited({"template": {"shape": "waves-first"}})  # no source
    assert not ts.is_cited({"template": {"source_graph": "  "}})  # blank source


def test_task_first_pass_rules():
    assert ts.task_first_pass(OUTCOMES["T1"]) is True
    assert ts.task_first_pass(OUTCOMES["T2"]) is True
    # Pass after a rework loop is reworked, never first-pass.
    assert ts.task_first_pass(OUTCOMES["T3"]) is False
    assert ts.task_first_pass(OUTCOMES["T4"]) is False
    # No verdict rows: unknown, not a pass.
    assert ts.task_first_pass(OUTCOMES["T5"]) is None


def test_transition_count_alone_marks_rework():
    outcome = {"rework_loops": 0, "rework_transitions": 2, "verdicts": [{"gate": "review", "verdict": "pass"}]}
    assert ts.task_reworked(outcome) is True
    assert ts.task_first_pass(outcome) is False


def test_plan_statuses_match_the_worksheet():
    assert ts.plan_status(P1, OUTCOMES) == "first_pass"
    assert ts.plan_status(P2, OUTCOMES) == "reworked"
    assert ts.plan_status(P3, OUTCOMES) == "failed"  # T4 fail beats T5 unknown
    assert ts.plan_status(P4, OUTCOMES) == "unknown"  # T6 has no row
    assert ts.plan_status({"correlation_id": "empty", "tasks": []}, OUTCOMES) == "unknown"


def test_summarize_matches_hand_computed_counters():
    result = ts.summarize(PLANS, OUTCOMES)
    cited = result["groups"]["cited"]
    assert cited["plans"] == 2
    assert cited["with_outcomes"] == 2
    assert cited["first_pass"] == 1
    assert cited["reworked"] == 1
    assert cited["failed"] == 0
    assert cited["unknown"] == 0
    assert cited["first_pass_rate"] == 1 / 2
    assert cited["rework_rate"] == 1 / 2

    uncited = result["groups"]["uncited"]
    assert uncited["plans"] == 2
    assert uncited["with_outcomes"] == 1
    assert uncited["first_pass"] == 0
    assert uncited["reworked"] == 0
    assert uncited["failed"] == 1
    assert uncited["unknown"] == 1
    assert uncited["first_pass_rate"] == 0 / 1
    assert uncited["rework_rate"] == 0 / 1

    assert result["plans"] == 4
    assert result["with_outcomes"] == 3
    assert result["first_pass_rate"] == 1 / 3
    assert result["rework_rate"] == 1 / 3


def test_summarize_empty_archive_has_no_rates():
    result = ts.summarize([], {})
    for group in result["groups"].values():
        assert group["plans"] == 0
        assert group["first_pass_rate"] is None
        assert group["rework_rate"] is None
    assert result["first_pass_rate"] is None
    assert result["rework_rate"] is None


class _FakeStore:
    """Read-only Task Store double: rows, transition histories, latest verdicts."""

    def __init__(self):
        self.rows = {
            "T1": {"rework_loops": 0},
            "T3": {"rework_loops": 1},
        }
        self.histories = {
            "T1": [{"to_state": "IN_REVIEW"}],
            "T3": [{"to_state": "CHANGES_REQUESTED"}, {"to_state": "IN_PROGRESS"}],
        }
        self.verdicts = {
            "T1": {"review": {"verdict": "pass"}},
            "T3": {"review": {"verdict": "pass"}},
        }

    def get(self, task_id):
        if task_id not in self.rows:
            raise KeyError(task_id)
        return self.rows[task_id]

    def history(self, task_id):
        return self.histories[task_id]

    def latest_verdicts(self, task_id):
        return self.verdicts[task_id]


def test_collect_outcome_uses_verdict_and_transition_reads():
    first = ts.collect_outcome(_FakeStore(), "T1")
    assert first == {"task_id": "T1", "rework_loops": 0, "rework_transitions": 0, "verdicts": [{"gate": "review", "verdict": "pass"}]}
    reworked = ts.collect_outcome(_FakeStore(), "T3")
    assert reworked["rework_loops"] == 1
    assert reworked["rework_transitions"] == 1
    assert ts.task_first_pass(reworked) is False
    # Missing task: no row invented, the plan stays unknown.
    assert ts.collect_outcome(_FakeStore(), "T-gone") is None


def test_summarize_store_matches_the_worksheet_subset():
    plans = [_plan("corr-p1", ["T1"]), _plan("corr-p2", ["T3"])]
    plans[0]["template"] = {"source_graph": "corr-old-1", "shape": "waves-first"}
    plans[1]["template"] = {"source_graph": "corr-old-2", "shape": "waves-first"}
    result = ts.summarize_store(_FakeStore(), plans)
    cited = result["groups"]["cited"]
    assert (cited["plans"], cited["first_pass"], cited["reworked"]) == (2, 1, 1)
    assert cited["first_pass_rate"] == 1 / 2
    assert cited["rework_rate"] == 1 / 2
