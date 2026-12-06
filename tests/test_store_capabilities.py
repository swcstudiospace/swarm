"""Tests for swarm.store_capabilities (X1 store-aware degradation).

Covers: parsing per-store states from health replies, outcome-driven
transitions, recovery toward up, and the no-background-refresh
discipline. Standard library only (unittest, runs under pytest).
"""

from __future__ import annotations

import os
import threading
import unittest
from unittest import mock

from swarm import store_capabilities as sc


class _Isolated(unittest.TestCase):
    def setUp(self) -> None:
        sc.reset()

    def tearDown(self) -> None:
        sc.reset()


class ImportWithoutSubstrateTest(_Isolated):
    def test_importable_and_unknown_with_integration_off(self) -> None:
        env = {k: v for k, v in os.environ.items() if "SUBSTRATE" not in k}
        self.assertNotIn("SUBSTRATE_URL", env)
        got = sc.refresh(env, None)
        self.assertEqual(set(got), set(sc.FUNCTIONS))
        self.assertTrue(all(state == "unknown" for state in got.values()))

    def test_functions_tuple_matches_plan(self) -> None:
        self.assertEqual(sc.FUNCTIONS, ("index", "ledger", "cache", "memory", "docs", "embeddings", "anchor"))
        self.assertEqual(set(sc.STATES), {"up", "degraded", "down", "unknown"})


class ParseFromReplyTest(_Isolated):
    def test_dict_stores_section(self) -> None:
        reply = {
            "stores": {
                "index": "up",
                "ledger": "down",
                "cache": "degraded",
                "memory": "up",
                "docs": "down",
                "embeddings": "up",
                "anchor": "up",
            }
        }
        got = sc.refresh(None, reply)
        self.assertEqual(got["index"], "up")
        self.assertEqual(got["ledger"], "down")
        self.assertEqual(got["cache"], "degraded")
        self.assertEqual(got["memory"], "up")
        self.assertEqual(got["docs"], "down")

    def test_product_alias_names(self) -> None:
        reply = {
            "stores": {
                "Timescale": "healthy",
                "Greptime": "unavailable",
                "Dragonfly": "UP",
                "Hindsight": "ok",
                "LightRAG": "DOWN",
                "TEI": "ready",
                "devnet": "connected",
            }
        }
        got = sc.refresh(None, reply)
        self.assertEqual(
            got, {"index": "up", "ledger": "down", "cache": "up", "memory": "up", "docs": "down", "embeddings": "up", "anchor": "up"}
        )

    def test_list_form(self) -> None:
        reply = {"stores": [{"name": "Timescale", "status": "healthy"}, {"name": "lightrag", "state": "down"}]}
        got = sc.refresh(None, reply)
        self.assertEqual(got["index"], "up")
        self.assertEqual(got["docs"], "down")
        self.assertEqual(got["ledger"], "unknown")

    def test_nested_status_dicts(self) -> None:
        reply = {"stores": {"index": {"status": "up"}, "ledger": {"status": "unavailable"}}}
        got = sc.refresh(None, reply)
        self.assertEqual(got["index"], "up")
        self.assertEqual(got["ledger"], "down")

    def test_flat_reply(self) -> None:
        got = sc.refresh(None, {"index": "up", "ledger": "down"})
        self.assertEqual(got["index"], "up")
        self.assertEqual(got["ledger"], "down")
        self.assertEqual(got["cache"], "unknown")

    def test_frontier_check_shape(self) -> None:
        check = {"status": "drift", "fabric_ready": [], "local_ready": [], "health": {"stores": {"memory": "degraded"}}}
        got = sc.refresh(None, check)
        self.assertEqual(got["memory"], "degraded")
        self.assertEqual(got["index"], "unknown")

    def test_unrecognized_tokens_are_unknown(self) -> None:
        got = sc.refresh(None, {"stores": {"index": "mystery-flavor"}})
        self.assertEqual(got["index"], "unknown")

    def test_bool_values(self) -> None:
        got = sc.refresh(None, {"stores": {"index": True, "ledger": False}})
        self.assertEqual(got["index"], "up")
        self.assertEqual(got["ledger"], "down")

    def test_non_mapping_reply_is_all_unknown(self) -> None:
        for bad in (None, [], "up", 42):
            got = sc.refresh(None, bad)
            self.assertTrue(all(s == "unknown" for s in got.values()), bad)

    def test_partial_reply_leaves_rest_unknown(self) -> None:
        got = sc.refresh(None, {"stores": {"docs": "down"}})
        self.assertEqual(got["docs"], "down")
        self.assertEqual(got["memory"], "unknown")
        self.assertEqual(got["index"], "unknown")

    def test_refresh_resyncs_after_outcomes(self) -> None:
        sc.report_outcome("memory", False, "unreachable")
        sc.report_outcome("memory", False, "unreachable")
        self.assertEqual(sc.get("memory"), "down")
        sc.refresh(None, {"stores": {"memory": "up"}})
        self.assertEqual(sc.get("memory"), "up")


class OutcomeTransitionTest(_Isolated):
    def test_first_failure_degrades(self) -> None:
        sc.refresh(None, {"stores": {"memory": "up"}})
        self.assertEqual(sc.report_outcome("memory", False, "unreachable"), "degraded")
        self.assertEqual(sc.get("memory"), "degraded")

    def test_second_consecutive_failure_is_down(self) -> None:
        sc.report_outcome("memory", False, "unreachable")
        self.assertEqual(sc.report_outcome("memory", False, "timeout"), "down")

    def test_refused_and_error_follow_the_ladder(self) -> None:
        self.assertEqual(sc.report_outcome("docs", False, "refused"), "degraded")
        self.assertEqual(sc.report_outcome("docs", False, "error"), "down")
        self.assertEqual(sc.report_outcome("docs", False, "error"), "down")

    def test_busy_and_off_carry_no_signal(self) -> None:
        sc.refresh(None, {"stores": {"memory": "up"}})
        self.assertEqual(sc.report_outcome("memory", False, "busy"), "up")
        self.assertEqual(sc.report_outcome("memory", False, "off"), "up")
        sc.report_outcome("memory", False, "unreachable")
        self.assertEqual(sc.report_outcome("memory", False, "busy"), "degraded")
        self.assertEqual(sc.report_outcome("memory", False, "off"), "degraded")

    def test_bare_failure_without_kind_counts(self) -> None:
        self.assertEqual(sc.report_outcome("cache", False), "degraded")

    def test_unknown_function_is_noop(self) -> None:
        before = sc.for_planning()
        self.assertEqual(sc.report_outcome("nope", False, "unreachable"), "unknown")
        self.assertEqual(sc.for_planning(), before)

    def test_invalid_inputs_never_raise(self) -> None:
        self.assertEqual(sc.report_outcome(None, False, "unreachable"), "unknown")
        self.assertEqual(sc.report_outcome(123, False, "error"), "unknown")
        self.assertEqual(sc.report_outcome("memory", False, None), "degraded")
        self.assertEqual(sc.get(None), "unknown")
        self.assertEqual(sc.get("nope"), "unknown")


class RecoveryTest(_Isolated):
    def test_success_recovers_down_to_up(self) -> None:
        sc.report_outcome("memory", False, "unreachable")
        sc.report_outcome("memory", False, "unreachable")
        self.assertEqual(sc.get("memory"), "down")
        self.assertEqual(sc.report_outcome("memory", True, "ok"), "up")

    def test_success_recovers_degraded_to_up(self) -> None:
        sc.report_outcome("docs", False, "refused")
        self.assertEqual(sc.report_outcome("docs", True), "up")

    def test_success_from_unknown_to_up(self) -> None:
        self.assertEqual(sc.report_outcome("ledger", True, "ok"), "up")

    def test_success_resets_the_streak(self) -> None:
        sc.report_outcome("memory", False, "unreachable")
        sc.report_outcome("memory", True, "ok")
        # One later failure must degrade, not drop straight to down.
        self.assertEqual(sc.report_outcome("memory", False, "error"), "degraded")

    def test_unavailable_lists_only_degraded_and_down(self) -> None:
        sc.report_outcome("memory", False, "unreachable")
        sc.report_outcome("docs", False, "error")
        sc.report_outcome("docs", False, "error")
        self.assertEqual(sc.unavailable(), {"memory": "degraded", "docs": "down"})


class NoBackgroundRefreshTest(_Isolated):
    def test_calls_work_with_network_blocked(self) -> None:
        with mock.patch("socket.socket", side_effect=AssertionError("no network")):
            self.assertTrue(all(s == "unknown" for s in sc.refresh(None, None).values()))
            self.assertEqual(sc.report_outcome("memory", False, "unreachable"), "degraded")
            self.assertEqual(sc.for_planning()["memory"], "degraded")
            self.assertEqual(sc.labels()["memory"], "memory: degraded")
            self.assertEqual(sc.unavailable(), {"memory": "degraded"})

    def test_no_threads_spawned_by_repeated_calls(self) -> None:
        before = set(threading.enumerate())
        for _ in range(50):
            sc.refresh(None, {"stores": {"index": "up"}})
            sc.report_outcome("memory", False, "error")
            sc.report_outcome("memory", True, "ok")
            sc.for_planning()
            sc.labels()
        self.assertEqual(set(threading.enumerate()), before)

    def test_module_source_has_no_callout_or_timer_primitives(self) -> None:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "swarm", "store_capabilities.py"), encoding="utf-8") as fh:
            source = fh.read().lower()
        for token in ("substrate", "socket", "urllib", "http", "subprocess", "timer", "thread(", "sleep(", "poll"):
            self.assertNotIn(token, source, token)

    def test_labels_shape_for_status_and_handover(self) -> None:
        sc.refresh(None, {"stores": {"index": "up", "docs": "down"}})
        labels = sc.labels()
        self.assertEqual(set(labels), set(sc.FUNCTIONS))
        self.assertEqual(labels["docs"], "docs: down")
        planning = sc.for_planning()
        self.assertEqual(planning["docs"], "down")
        planning["docs"] = "up"  # caller copies must not move the map
        self.assertEqual(sc.get("docs"), "down")


if __name__ == "__main__":
    unittest.main()
