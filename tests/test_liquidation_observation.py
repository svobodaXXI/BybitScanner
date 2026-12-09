import unittest
from dataclasses import replace

from terminal.market_data.liquidation_observation import (
    LiquidationLease, LiquidationObservation, LiquidationSubscription,
)


class LiquidationObservationTests(unittest.TestCase):
    def setUp(self):
        self.lease = LiquidationLease("BTCUSDT", "candidate-1", 2, 3)
        self.tape = LiquidationObservation(self.lease, 1000, capacity=3)

    def frame(self, side="Buy", **row_fields):
        row = dict(T=1050, s="BTCUSDT", S=side, v="0.01", p="10000.25")
        row.update(row_fields)
        return dict(topic="allLiquidation.BTCUSDT", type="snapshot", ts=1100,
                    data=[row])

    def snap(self, start=1000, end=1300, through=1400, lease=None):
        return self.tape.snapshot(lease or self.lease, start_ms=start,
                                  decision_ms=end, connected_through_ms=through)

    def test_native_side_and_strict_receipt_clock(self):
        self.assertTrue(self.tape.observe(self.lease, self.frame(), received_at_ms=1200))
        self.assertTrue(self.tape.observe(self.lease, self.frame("Sell"), received_at_ms=1300))
        result = self.snap()
        self.assertEqual(result["status"], "OBSERVED_EVENTS")
        event, = result["events"]
        self.assertEqual((event.position_side, event.forced_flow_side), ("Buy", "Sell"))
        self.assertEqual((event.timestamp_ms, event.frame_timestamp_ms,
                          event.received_at_ms, event.size, event.bankruptcy_price),
                         (1050, 1100, 1200, "0.01", "10000.25"))
        self.assertEqual(self.snap(end=1400)["events"][1].forced_flow_side, "Buy")
        self.assertFalse(result["source_complete"])
        self.assertFalse(result["trading_authorized"])

    def test_silence_and_uncovered_windows_are_unknown(self):
        self.assertEqual(self.snap()["reason"], "NO_OBSERVED_EVENTS")
        for result in (self.snap(start=999), self.snap(through=1299),
                       self.snap(lease=replace(self.lease, revision=3))):
            self.assertEqual(result["status"], "UNKNOWN")
            self.assertEqual(result["reason"], "COVERAGE_UNPROVEN")
            self.assertEqual(result["events"], ())

    def test_duplicate_rows_preserved_and_overflow_invalidates(self):
        frame = self.frame()
        frame["data"] *= 3
        self.assertTrue(self.tape.observe(self.lease, frame, received_at_ms=1200))
        self.assertEqual(len(self.snap()["events"]), 3)
        self.assertFalse(self.tape.observe(self.lease, self.frame(), received_at_ms=1250))
        self.assertEqual(self.snap()["reason"], "OVERFLOW")
        self.assertEqual(self.snap()["events"], ())

    def test_malformed_batch_is_atomic_and_invalidates_prior_evidence(self):
        self.assertTrue(self.tape.observe(self.lease, self.frame(), received_at_ms=1200))
        frame = self.frame()
        frame["data"].append(self.frame(v="NaN")["data"][0])
        self.assertFalse(self.tape.observe(self.lease, frame, received_at_ms=1250))
        self.assertEqual(self.snap()["reason"], "INVALID_EVENT")
        self.assertEqual(self.snap()["events"], ())

    def test_identity_disconnect_and_timestamp_invalidation(self):
        self.assertTrue(self.tape.observe(self.lease, self.frame(), received_at_ms=1200))
        self.assertFalse(self.tape.observe(replace(self.lease, generation=4),
                                           self.frame(), received_at_ms=1250))
        self.assertEqual(self.snap()["reason"], "LEASE_CHANGED")
        self.tape = LiquidationObservation(self.lease, 1000)
        self.tape.invalidate("DISCONNECTED")
        self.assertFalse(self.tape.observe(self.lease, self.frame(), received_at_ms=1250))
        self.assertEqual(self.snap()["reason"], "DISCONNECTED")
        self.tape = LiquidationObservation(self.lease, 1000)
        self.assertFalse(self.tape.observe(self.lease, self.frame(), received_at_ms=1099))
        self.assertEqual(self.snap()["reason"], "INVALID_FRAME")

    def test_bad_symbol_side_timestamp_and_price(self):
        for fields in (dict(s="ETHUSDT"), dict(S="buy"), dict(T=1101),
                       dict(v="0"), dict(p="1e1000"), dict(p=1), dict(T=True)):
            with self.subTest(fields=fields):
                tape = LiquidationObservation(self.lease, 1000)
                self.assertFalse(tape.observe(self.lease, self.frame(**fields),
                                              received_at_ms=1200))
                self.assertEqual(tape.snapshot(self.lease, start_ms=1000,
                    decision_ms=1300, connected_through_ms=1400)["reason"], "INVALID_EVENT")


class LiquidationSubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.lease = LiquidationLease("BTCUSDT", "candidate-1", 2, 3)
        self.socket = object()
        self.sub = LiquidationSubscription(self.lease, self.socket, 1000)
        self.request = self.sub.request_payload()
        self.ack = dict(op="subscribe", req_id=self.request["req_id"], success=True)
        self.frame = dict(topic="allLiquidation.BTCUSDT", type="snapshot", ts=1100,
                          data=[dict(T=1050, s="BTCUSDT", S="Buy",
                                     v="0.01", p="10000.25")])

    def snapshot(self, lease=None, socket=None):
        return self.sub.snapshot(
            lease or self.lease, socket or self.socket, start_ms=1050,
            decision_ms=1300, connected_through_ms=1400)

    def test_request_once_and_pre_ack_frames_excluded(self):
        self.assertEqual(self.request["args"], ["allLiquidation.BTCUSDT"])
        self.assertIsNone(self.sub.request_payload())
        self.assertFalse(self.sub.observe(self.lease, self.socket, self.frame,
                                          received_at_ms=1100))
        self.assertEqual(self.snapshot()["reason"], "ACK_PENDING")
        self.assertTrue(self.sub.acknowledge(self.lease, self.socket, self.ack,
                                             received_at_ms=1050))
        self.assertEqual(self.snapshot()["reason"], "NO_OBSERVED_EVENTS")
        self.assertTrue(self.sub.observe(self.lease, self.socket, self.frame,
                                         received_at_ms=1200))
        self.assertEqual(len(self.snapshot()["events"]), 1)
        self.assertFalse(self.snapshot()["trading_authorized"])

    def test_stale_ack_wrong_socket_and_changed_lease(self):
        for lease, socket, message in (
            (self.lease, object(), self.ack),
            (replace(self.lease, generation=4), self.socket, self.ack),
            (self.lease, self.socket, dict(self.ack, req_id="liq:old")),
        ):
            self.assertFalse(self.sub.acknowledge(lease, socket, message,
                                                  received_at_ms=1050))
        self.assertTrue(self.sub.acknowledge(self.lease, self.socket, self.ack,
                                             received_at_ms=1050))
        self.assertFalse(self.sub.observe(self.lease, object(), self.frame,
                                          received_at_ms=1200))
        self.assertEqual(self.snapshot(socket=object())["reason"], "COVERAGE_UNPROVEN")
        self.assertEqual(self.snapshot(lease=replace(self.lease, revision=3))["events"], ())

    def test_rejection_and_disconnect_never_rearm(self):
        self.assertFalse(self.sub.acknowledge(self.lease, self.socket,
            dict(self.ack, success=False), received_at_ms=1050))
        self.assertIsNone(self.sub.request_payload())
        self.assertFalse(self.sub.acknowledge(self.lease, self.socket, self.ack,
                                              received_at_ms=1050))
        self.assertEqual(self.snapshot()["status"], "UNKNOWN")
        self.sub = LiquidationSubscription(self.lease, self.socket, 1000)
        request = self.sub.request_payload()
        self.assertNotEqual(request["req_id"], self.request["req_id"])
        self.assertTrue(self.sub.acknowledge(self.lease, self.socket,
            dict(self.ack, req_id=request["req_id"]), received_at_ms=1050))
        self.assertTrue(self.sub.observe(self.lease, self.socket, self.frame,
                                         received_at_ms=1200))
        self.sub.invalidate("DISCONNECTED")
        self.assertEqual(self.snapshot()["reason"], "DISCONNECTED")
        self.assertEqual(self.snapshot()["events"], ())
        self.assertIsNone(self.sub.request_payload())


if __name__ == "__main__":
    unittest.main()
