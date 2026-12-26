"""Pure read-only persistent refusal detection regression tests."""

import unittest

from terminal.runtime.native_entry_refusal_monitor import persistent_native_entry_reasons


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


if __name__ == "__main__":
    unittest.main()
