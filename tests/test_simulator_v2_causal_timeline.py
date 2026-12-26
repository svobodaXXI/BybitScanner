import unittest

from research.simulator_v2.causal_timeline import (
    CausalIntervalTimer, MarketEvent, merge_market_events, trade_tick,
    iter_due_before,
)


class CausalTimelineTest(unittest.TestCase):
    def test_exact_timestamp_and_availability(self):
        tick = trade_tick("1792837800.4241")
        self.assertEqual(tick, 17928378004241)
        self.assertEqual(MarketEvent(tick, "TRADE", None).available_ms,
                         1792837800425)
        self.assertEqual(MarketEvent(100, "L2", None).available_ms, 10)
        for value in ("NaN", "-1", "1.00001"):
            with self.assertRaises(ValueError):
                trade_tick(value)

    def test_both_tie_orders_preserve_source_order(self):
        books = [MarketEvent(10, "L2", "b1"), MarketEvent(20, "L2", "b2")]
        trades = [MarketEvent(10, "TRADE", "t1"),
                  MarketEvent(10, "TRADE", "t2"),
                  MarketEvent(11, "TRADE", "t3")]
        for policy, expected in (
            ("L2", ["b1", "t1", "t2", "t3", "b2"]),
            ("TRADE", ["t1", "t2", "b1", "t3", "b2"]),
        ):
            self.assertEqual(
                [e.payload for e in merge_market_events(books, trades, tie_first=policy)],
                expected,
            )

    def test_reject_regression_and_foreign_channel(self):
        for books in (
            [MarketEvent(20, "L2", None), MarketEvent(10, "L2", None)],
            [MarketEvent(10, "TRADE", None)],
        ):
            with self.assertRaises(ValueError):
                list(merge_market_events(books, [], tie_first="L2"))

    def test_explicit_tie_policy(self):
        with self.assertRaises(ValueError):
            list(merge_market_events([], [], tie_first="UNKNOWN"))


class CausalIntervalTimerTest(unittest.TestCase):
    """NautilusTrader-style backtest timer on the causal market-event clock."""

    def test_no_fire_before_due(self):
        timer = CausalIntervalTimer(start_ms=1_000, interval_ms=60_000)
        self.assertIsNone(timer.pop_due(60_999))
        self.assertEqual(timer.next_due_ms, 61_000)

    def test_fire_once_at_due_and_advance(self):
        timer = CausalIntervalTimer(start_ms=1_000, interval_ms=60_000)
        self.assertEqual(timer.pop_due(61_000), 61_000)
        self.assertEqual(timer.next_due_ms, 121_000)
        self.assertIsNone(timer.pop_due(120_999))
        self.assertEqual(timer.pop_due(121_000), 121_000)

    def test_elapsed_dues_preserve_every_scheduled_fire(self):
        timer = CausalIntervalTimer(start_ms=1_000, interval_ms=60_000)
        for due in range(61_000, 500_001, 60_000):
            self.assertEqual(timer.pop_due(500_000), due)
        self.assertIsNone(timer.pop_due(500_000))
        self.assertEqual(timer.next_due_ms, 541_000)

    def test_invalid_bounds(self):
        with self.assertRaises(ValueError):
            CausalIntervalTimer(start_ms=1_000, interval_ms=0)
        with self.assertRaises(ValueError):
            CausalIntervalTimer(start_ms="1_000", interval_ms=60_000)
        with self.assertRaises(ValueError):
            CausalIntervalTimer(start_ms=1_000, interval_ms=60_000).pop_due("x")


class CausalDispatcherTest(unittest.TestCase):
    def test_gap_drains_all_deadlines_before_market_event(self):
        timer = CausalIntervalTimer(start_ms=0, interval_ms=60_000)
        self.assertEqual(
            list(iter_due_before(timer, 180_000)),
            [60_000, 120_000],
        )
        self.assertEqual(timer.next_due_ms, 180_000)
        self.assertEqual(
            list(iter_due_before(timer, 180_001)),
            [180_000],
        )


if __name__ == "__main__":
    unittest.main()
