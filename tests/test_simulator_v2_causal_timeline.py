import unittest

from research.simulator_v2.causal_timeline import (
    MarketEvent, merge_market_events, trade_tick,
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


if __name__ == "__main__":
    unittest.main()
