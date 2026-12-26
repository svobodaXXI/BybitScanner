"""Bounded owner-only ENTRY refusal notification tests."""

import unittest
from native_entry_telegram_alerts import NativeEntryAlertTracker, format_native_entry_alert


def snapshot(end, *reasons):
    return {"ok": True, "intervals": [{"end_ms": end}],
            "persistent_reasons": [
                {"reason": name, "total_count": count, "end_ms": end}
                for name, count in reasons
            ]}


class NativeEntryTelegramAlertTests(unittest.TestCase):
    def test_baseline_new_reason_and_no_repeat(self):
        tracker = NativeEntryAlertTracker()
        self.assertEqual(tracker.new_reasons(snapshot(180_000, ("a", 9))), ())
        self.assertEqual(tracker.new_reasons(snapshot(240_000, ("a", 12), ("b", 9))),
                         (("b", 9),))
        self.assertEqual(tracker.new_reasons(snapshot(300_000, ("a", 15), ("b", 12))), ())
        self.assertEqual(tracker.new_reasons(snapshot(300_000, ("c", 9))), ())

    def test_disappearance_rearms_reason(self):
        tracker = NativeEntryAlertTracker()
        tracker.new_reasons(snapshot(180_000))
        self.assertEqual(tracker.new_reasons(snapshot(240_000, ("a", 9))), (("a", 9),))
        self.assertEqual(tracker.new_reasons(snapshot(300_000)), ())
        self.assertEqual(tracker.new_reasons(snapshot(360_000, ("a", 9))), (("a", 9),))

    def test_bad_payload_does_not_consume_new_reason(self):
        tracker = NativeEntryAlertTracker()
        tracker.new_reasons(snapshot(180_000))
        self.assertEqual(tracker.new_reasons({"ok": False}), ())
        self.assertEqual(tracker.new_reasons({"ok": True, "intervals": [],
                                              "persistent_reasons": []}), ())
        self.assertEqual(tracker.new_reasons(snapshot(240_000, ("a", 9))), (("a", 9),))

    def test_bounded_and_formatted(self):
        tracker = NativeEntryAlertTracker()
        tracker.new_reasons(snapshot(180_000))
        reasons = tracker.new_reasons(snapshot(240_000, *[(f"r{i}", 9) for i in range(20)]))
        self.assertEqual(len(reasons), 8)
        self.assertIn("Робот PAPER", format_native_entry_alert(reasons))
        self.assertEqual(tracker.new_reasons(snapshot(300_000, ("r19", 9))), ())


if __name__ == "__main__":
    unittest.main()
