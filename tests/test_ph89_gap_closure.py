"""Phase 8/9 gap-closure regression pins (SPE-45050).

Two verifier-requested corrections that already hold on the current tree, pinned so a
regression fails loudly:

* Ph8 C17 / F-03: ``plan/decompose.md`` U5.3 maps fuel exhaustion without a deadline to
  E-INTERNAL, with a configured deadline to E-TIMEOUT, and the measured CapacityRefused
  memory-cap path to E-CAPACITY (A10 fuel ruling, D-P5-12/D-P5-18).
* Ph9 C26, oracle side: the Python scheduler maps an unknown or missing priority to P2
  (``scripts/swarm_run.py`` ``order_ready``). The old host ``Priority`` path still rejects
  unknown input (packet P, separate file lease) — this test covers the oracle only.
"""

import importlib.util
import sys

from conftest import ROOT


def _swarm_run():
    spec = importlib.util.spec_from_file_location(
        "swarm_run_gap_closure_under_test", ROOT / "scripts" / "swarm_run.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_order_ready_maps_unknown_priority_to_p2():
    mod = _swarm_run()
    rows = [
        {"task_id": "t-p3", "priority": "P3", "dag_depth": 0, "created_at": 1},
        {"task_id": "t-unknown", "priority": "ZZ", "dag_depth": 0, "created_at": 2},
        {"task_id": "t-p1", "priority": "P1", "dag_depth": 0, "created_at": 3},
        {"task_id": "t-missing", "dag_depth": 0, "created_at": 4},
        {"task_id": "t-p2", "priority": "P2", "dag_depth": 0, "created_at": 5},
    ]
    order = [t["task_id"] for t in mod.order_ready(rows)]
    assert order[0] == "t-p1"
    assert order[-1] == "t-p3"
    # Unknown, missing and P2 priorities share the P2 rank and keep creation order.
    assert order[1:-1] == ["t-unknown", "t-missing", "t-p2"]


def test_decompose_u53_fuel_mapping_matches_a10_ruling():
    text = (ROOT / "plan" / "decompose.md").read_text(encoding="utf-8")
    u53 = text.split("**U5.3", 1)[1].split("**U5.4", 1)[0]
    assert "without a deadline maps to E-INTERNAL" in u53
    assert "with a configured deadline maps to E-TIMEOUT" in u53
    assert "CapacityRefused" in u53 and "E-CAPACITY" in u53
