"""Pure read-only persistent refusal detection regression tests."""

import unittest

from terminal.runtime.native_entry_refusal_monitor import persistent_native_entry_reasons, native_entry_agent_snapshot


class PersistentNativeEntryReasonTests(unittest.TestCase):
    def test_requires_three_contiguous_intervals_with_three_events_each(self):
        history = (
            (0, 60_000, (("window_unproven", 3), ("other", 9))),
            (60_000, 120_000, (("window_unproven", 4),)),
            (120_000, 180_000, (("window_unproven", 5), ("other", 9))),
        )
        self.assertEqual(persistent_native_entry_reasons(history), [
            {"reason": "window_unproven", "intervals": 3,
             "total_count": 12, "start_ms": 0, "end_ms": 180_000}
        ])
        self.assertEqual(history[0][2][0], ("window_unproven", 3))

    def test_missing_interval_or_sparse_event_resets(self):
        base = ((0, 60_000, (("blocked", 3),)),
                (60_000, 120_000, (("blocked", 3),)))
        self.assertEqual(persistent_native_entry_reasons(base), [])
        self.assertEqual(persistent_native_entry_reasons(
            base + ((180_000, 240_000, (("blocked", 3),)),)), [])
        self.assertEqual(persistent_native_entry_reasons(
            base + ((120_000, 180_000, (("blocked", 2),)),)), [])
        self.assertEqual(persistent_native_entry_reasons(
            base + ((120_000, 180_000, ()),)), [])

    def test_only_latest_three_intervals_and_sorted_reasons(self):
        history = ((0, 60_000, (("stale", 100),)),) + tuple(
            (60_000 * i, 60_000 * (i + 1), (("z", 3), ("a", 4)))
            for i in range(1, 4)
        )
        self.assertEqual([x["reason"] for x in
                          persistent_native_entry_reasons(history)], ["a", "z"])

    def test_invalid_thresholds_fail_closed(self):
        with self.assertRaises(ValueError):
            persistent_native_entry_reasons((), consecutive=0)


    def test_agent_snapshot_top_reasons_persistence_and_freshness(self):
        history = tuple(
            (i * 60_000, (i + 1) * 60_000,
             (("window_unproven", i + 3), ("other", 1)))
            for i in range(3)
        )
        result = native_entry_agent_snapshot(history, now_ms=190_000)
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["window"]["age_ms"], 10_000)
        self.assertEqual(result["top_reasons"][0], {"reason": "window_unproven", "count": 12})
        self.assertEqual(result["persistent_reasons"][0]["total_count"], 12)
        self.assertEqual(result["evidence_limitations"], [])
        self.assertEqual(native_entry_agent_snapshot(history, now_ms=400_000)["status"], "STALE")

    def test_agent_snapshot_preserves_rare_exact_boundary_reasons(self):
        history = ((0, 60_000, tuple((f"stage_{i}", 100) for i in range(12))
                    + (("boundary_owner_refused", 3),
                       ("boundary_reject_commit_reservation_quote_unproven", 1),
                       ("boundary_reject_monitor_executor_or_busy", 1))),)
        result = native_entry_agent_snapshot(history, now_ms=60_001)
        self.assertEqual(result["boundary_refusal_reasons"], [
            {"reason": "commit_reservation_quote_unproven", "count": 1},
            {"reason": "monitor_executor_or_busy", "count": 1},
        ])
        self.assertEqual(result["boundary_refusal_unattributed"], 1)
        self.assertIn("boundary_refusals_without_reason", result["evidence_limitations"])
        self.assertEqual(len(result["top_reasons"]), 10)
        self.assertNotIn("boundary_reject_commit_reservation_quote_unproven",
                         [row["reason"] for row in result["top_reasons"]])

    def test_agent_snapshot_empty_gapped_and_bounded(self):
        self.assertEqual(native_entry_agent_snapshot((), now_ms=0)["status"],
                         "NO_COMPLETED_INTERVALS")
        history = (
            (0, 60_000, (("a", 3),)),
            (120_000, 180_000, (("a", 3),)),
            (180_000, 240_000, (("a", 3),)),
        )
        result = native_entry_agent_snapshot(history, now_ms=240_000)
        self.assertEqual(result["window"]["gaps"], 1)
        self.assertIn("interval_gaps", result["evidence_limitations"])
        self.assertEqual(result["persistent_reasons"], [])
        many = tuple((i * 60_000, (i + 1) * 60_000,
                      tuple((f"reason_{j}", 1) for j in range(20)))
                     for i in range(70))
        result = native_entry_agent_snapshot(many, now_ms=70 * 60_000)
        self.assertEqual(result["window"]["completed_intervals"], 60)
        self.assertEqual(len(result["top_reasons"]), 10)


if __name__ == "__main__":
    unittest.main()
