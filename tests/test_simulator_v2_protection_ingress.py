"""Isolated historical ingress contract: no fake coverage or healthy witness."""
import unittest
from terminal.application.robot_protection_health import make_autopilot_protection_health

from research.simulator_v2.protection_ingress import HistoricalProtectionIngress


class HistoricalProtectionIngressTests(unittest.TestCase):
    def setUp(self):
        self.now = [1000]
        self.ingress = HistoricalProtectionIngress(lambda: self.now[0], capacity=2)

    def test_fifo_distinct_events_and_recent_metrics(self):
        handled = []
        self.ingress.enqueue("first", lambda: handled.append("first"))
        self.ingress.enqueue("second", lambda: handled.append("second"))
        self.now[0] = 1012
        before = self.ingress.protection_ingress_recent(1)
        self.assertEqual(before["current_pending"], 2)
        self.assertEqual(before["recent_samples"], 0)
        self.assertEqual(before["recent_max_queue_latency_ms"], 12.0)
        self.ingress.drain()
        self.assertEqual(handled, ["first", "second"])
        after = self.ingress.protection_ingress_recent(1)
        self.assertEqual(after["current_pending"], 0)
        self.assertEqual(after["recent_samples"], 2)
        self.assertEqual(after["recent_max_queue_latency_ms"], 12.0)
        self.now[0] = 2100
        self.assertEqual(self.ingress.protection_ingress_recent(1)["recent_samples"], 0)

    def test_overflow_fences_all_later_processing(self):
        handled = []
        self.ingress.enqueue("a", lambda: handled.append("a"))
        self.ingress.enqueue("b", lambda: handled.append("b"))
        with self.assertRaises(RuntimeError):
            self.ingress.enqueue("c", lambda: handled.append("c"))
        self.assertTrue(self.ingress.continuity_failed)
        with self.assertRaises(RuntimeError):
            self.ingress.drain()
        self.assertEqual(handled, [])

    def test_duplicate_identity_fences_continuity(self):
        self.ingress.enqueue("a", lambda: None)
        with self.assertRaises(RuntimeError):
            self.ingress.enqueue("a", lambda: None)
        self.assertTrue(self.ingress.continuity_failed)

    def test_handler_exception_is_not_swallowed(self):
        def broken():
            raise ValueError("owner failed")
        self.ingress.enqueue("a", broken)
        with self.assertRaisesRegex(ValueError, "owner failed"):
            self.ingress.drain()
        self.assertTrue(self.ingress.continuity_failed)
        with self.assertRaises(RuntimeError):
            self.ingress.protection_ingress_recent(1)

    def test_clock_regression_fences_ingress(self):
        self.ingress.enqueue("a", lambda: None)
        self.now[0] = 999
        with self.assertRaises(RuntimeError):
            self.ingress.drain()
        self.assertTrue(self.ingress.continuity_failed)

    def test_non_proof_without_processing(self):
        self.ingress.enqueue("a", lambda: None)
        metrics = self.ingress.protection_ingress_recent(1)
        self.assertEqual(metrics["recent_samples"], 0)
        self.assertEqual(metrics["current_pending"], 1)

    def test_ordered_quotes_keep_only_high_water_and_reject_old_identity(self):
        ingress = HistoricalProtectionIngress(lambda: self.now[0], ordered_quotes=True)
        for seq in range(1, 200):
            self.now[0] += 1000
            ingress.enqueue(("BTCUSDT", 1, seq, seq), lambda: None)
            ingress.drain()
        self.assertEqual(len(ingress._seen), 0)
        self.assertLessEqual(len(ingress._recent), 61)
        self.assertEqual(ingress.protection_ingress_recent(1)["recent_samples"], 2)
        self.assertEqual(ingress.protection_ingress_recent(60)["recent_samples"], 61)
        ingress.enqueue(("BTCUSDT", 2, 1, 1), lambda: None)
        ingress.drain()
        with self.assertRaisesRegex(RuntimeError, "duplicate or reversed"):
            ingress.enqueue(("BTCUSDT", 1, 199, 199), lambda: None)
        self.assertTrue(ingress.continuity_failed)

    def test_ordered_quotes_reject_reversed_update_with_new_sequence(self):
        ingress = HistoricalProtectionIngress(lambda: self.now[0], ordered_quotes=True)
        ingress.enqueue(("BTCUSDT", 1, 10, 10), lambda: None)
        ingress.drain()
        with self.assertRaisesRegex(RuntimeError, "duplicate or reversed"):
            ingress.enqueue(("BTCUSDT", 1, 11, 9), lambda: None)
        self.assertTrue(ingress.continuity_failed)

    def test_ordered_quotes_fence_missing_owner_update(self):
        ingress = HistoricalProtectionIngress(lambda: self.now[0], ordered_quotes=True)
        ingress.enqueue(("BTCUSDT", 1, 10, 10), lambda: None)
        ingress.drain()
        with self.assertRaisesRegex(RuntimeError, "missing update"):
            ingress.enqueue(("BTCUSDT", 1, 12, 12), lambda: None)
        self.assertTrue(ingress.continuity_failed)

    def test_native_gate_uses_real_ingress_metrics_but_requires_coverage(self):
        # Synthetic coverage is deliberately restricted to this policy test.
        class Coverage:
            def is_healthy(self):
                return True

            def health(self):
                return {"covered_symbols": ("BTCUSDT",), "armed_symbols": ()}

        gate = make_autopilot_protection_health(Coverage(), self.ingress)
        self.assertIsNone(gate())
        self.ingress.enqueue("a", lambda: None)
        self.now[0] += 2001
        self.ingress.drain()
        self.assertIs(gate(), False)
        self.now[0] += 60_001
        self.ingress.enqueue("b", lambda: None)
        self.ingress.drain()
        self.assertIs(gate(), True)
        with self.assertRaises(RuntimeError):
            self.ingress.enqueue("b", lambda: None)
        self.assertIsNone(gate())


if __name__ == "__main__":
    unittest.main()
