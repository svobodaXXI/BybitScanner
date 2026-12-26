"""Isolated historical ingress contract: no fake coverage or healthy witness."""
import unittest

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


if __name__ == "__main__":
    unittest.main()
