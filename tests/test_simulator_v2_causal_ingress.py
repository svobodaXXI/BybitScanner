import unittest

from research.simulator_v2.causal_ingress import CausalIngress
from research.simulator_v2.causal_timeline import MarketEvent


def trade(tick):
    return MarketEvent(tick, "TRADE", {
        "symbol": "AXISUSDT", "trdMatchID": str(tick),
        "side": "Buy", "price": "0.25", "size": "1",
    })


class CausalIngressTest(unittest.TestCase):
    def test_receipt_and_unproven_authority(self):
        ingress = CausalIngress("AXISUSDT")
        ingress.publish(trade(10001))
        snap = ingress.snapshot()
        self.assertEqual(ingress.clock_ms(), 1001)
        self.assertEqual(snap["tape"]["prints"][0].timestamp_ms, 1000)
        self.assertEqual(snap["tape"]["prints"][0].received_at_ms, 1001)
        self.assertEqual(snap["tape"]["continuity"], "UNPROVEN")
        self.assertFalse(snap["tape"]["order_authority"])
        self.assertEqual(snap["subscription_acks"], {})
        self.assertEqual(snap["trade_sequence_provenance"], "MODELED")

    def test_regression_blocks_further_publication(self):
        ingress = CausalIngress("AXISUSDT")
        ingress.publish(trade(10001))
        with self.assertRaises(ValueError):
            ingress.publish(trade(10000))
        with self.assertRaises(RuntimeError):
            ingress.snapshot()
        with self.assertRaises(RuntimeError):
            ingress.publish(trade(10002))

    def test_missing_book_baseline_blocks(self):
        ingress = CausalIngress("AXISUSDT")
        with self.assertRaises(ValueError):
            ingress.publish(MarketEvent(10000, "L2", {
                "topic": "orderbook.200.AXISUSDT", "ts": 1000,
                "type": "delta",
            }))

    def test_snapshot_is_detached(self):
        ingress = CausalIngress("AXISUSDT")
        frame = {"topic": "orderbook.200.AXISUSDT", "ts": 1000,
                 "type": "snapshot", "data": {"u": 1}}
        ingress.publish(MarketEvent(10000, "L2", frame))
        frame["data"]["u"] = 2
        snap = ingress.snapshot()
        snap["book_frames"][0][1]["data"]["u"] = 3
        self.assertEqual(ingress.snapshot()["book_frames"][0][1]["data"]["u"], 1)


if __name__ == "__main__":
    unittest.main()
