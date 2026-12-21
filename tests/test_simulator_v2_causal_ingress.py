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

    def test_production_cursor_retains_overlap(self):
        from terminal.market_data.passive_box_replay import L200BookCursor
        ingress = CausalIngress("AXISUSDT")
        def book(uid, stamp, kind):
            return MarketEvent(stamp * 10, "L2", {
                "topic": "orderbook.200.AXISUSDT", "ts": stamp,
                "cts": stamp, "type": kind, "data": {
                    "s": "AXISUSDT", "u": uid, "seq": uid,
                    "b": [["0.24", "2"]], "a": [["0.25", "2"]],
                },
            })
        ingress.publish(book(1, 1000, "snapshot"))
        first = ingress._observer_snapshot()
        cursor = L200BookCursor("AXISUSDT", first["tape"]["generation"],
                               1000, epoch=first["book_epoch"])
        self.assertTrue(cursor.advance(first["book_frames"], decision=1000))
        ingress.publish(book(2, 1001, "delta"))
        second = ingress._observer_snapshot()
        self.assertIs(first["book_frames"][0], second["book_frames"][0])
        self.assertTrue(cursor.advance(second["book_frames"], decision=1001))
        self.assertEqual(cursor.previous[0], 2)
        self.assertEqual(len(cursor.states), 2)
        self.assertTrue(cursor.advance(second["book_frames"], decision=1001))
        self.assertEqual(len(cursor.states), 2)

    def test_virtual_subscription_production_checkpoint(self):
        from types import SimpleNamespace
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver
        ingress = CausalIngress("AXISUSDT")
        def book(uid, stamp, kind):
            return MarketEvent(stamp * 10, "L2", {
                "topic": "orderbook.200.AXISUSDT", "ts": stamp,
                "cts": stamp, "type": kind, "data": {
                    "s": "AXISUSDT", "u": uid, "seq": uid,
                    "b": [["0.24", "2"]], "a": [["0.25", "2"]],
                },
            })
        ingress.publish(book(1, 1000, "snapshot"))
        ingress.publish(trade(10010))
        lease = ingress.open_subscription()
        self.assertTrue(ingress.promote_subscription(lease))
        host = SimpleNamespace(symbol=SimpleNamespace(value="AXISUSDT"),
                               candidate_id="test", state_revision=1,
                               snapshot_sha256="test", updated_at_ms=1001)
        selected = (host, 1, lease)
        checkpoint = PatternFlowObserver._native_cursor_checkpoint
        self.assertIsNone(ingress.subscription_snapshot(lease))
        late = book(2, 1002, "delta")
        late.payload["cts"] = 1000
        ingress.publish(late)
        self.assertIsNone(ingress.subscription_snapshot(lease))
        ingress.publish(book(3, 1003, "delta"))
        first = ingress.subscription_snapshot(lease)
        self.assertEqual(first["tape"]["prints"], ())
        cached = checkpoint(selected, first, None, decision=1003)
        self.assertIsNotNone(cached)
        ingress.publish(book(4, 1004, "delta"))
        ingress.publish(trade(10041))
        second = ingress.subscription_snapshot(lease)
        updated = checkpoint(selected, second, cached, decision=1005)
        self.assertIsNotNone(updated)
        self.assertIs(updated[2], cached[2])
        self.assertEqual(updated[2].previous[0], 4)
        self.assertEqual(len(second["tape"]["prints"]), 1)
        self.assertTrue(ingress.close_subscription(lease))
        self.assertIsNone(checkpoint(selected, ingress.subscription_snapshot(lease),
                                     updated, decision=1005))
        self.assertIsNot(ingress.open_subscription(), lease)

    def test_snapshot_is_detached(self):
        ingress = CausalIngress("AXISUSDT")
        frame = {"topic": "orderbook.200.AXISUSDT", "ts": 1000,
                 "type": "snapshot", "cts": 999, "data": {
                     "s": "AXISUSDT", "u": 1, "seq": 1,
                     "b": [["0.24", "2"]], "a": [["0.25", "2"]]}}
        ingress.publish(MarketEvent(10000, "L2", frame))
        virtual = ingress.virtual_book_snapshot()
        self.assertEqual(virtual["data"]["u"], 1)
        self.assertEqual(virtual["data"]["b"], [["0.24", "2"]])
        self.assertEqual(virtual["simulation_provenance"]["source_cts"], 999)
        ingress.publish(trade(10011))
        later = ingress.virtual_book_snapshot()
        self.assertEqual(later["ts"], 1000)
        self.assertEqual(later["cts"], 999)
        self.assertEqual(later["simulation_provenance"]["source_ts"], 1000)
        self.assertEqual(later["data"], virtual["data"])
        frame["data"]["u"] = 2
        snap = ingress.snapshot()
        snap["book_frames"][0][1]["data"]["u"] = 3
        self.assertEqual(ingress.snapshot()["book_frames"][0][1]["data"]["u"], 1)


if __name__ == "__main__":
    unittest.main()
