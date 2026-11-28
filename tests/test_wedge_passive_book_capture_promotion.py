"""Regression tests for same-symbol passive Wedge book capture promotion.

Research-only WebSocket subscribe behavior; no Robot admission or trading.
"""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from decimal import Decimal
from types import SimpleNamespace
import unittest

from terminal.market_data.hub import MarketDataHub
from terminal.market_data.impulse_observation import ObservedPrint
from terminal.market_data.pattern_flow_observer import PatternFlowObserver


class _Registry:
    def get(self, symbol):
        return SimpleNamespace(symbol=symbol)


class _WebSocket:
    def __init__(self):
        self.messages = []
        self.fail = False

    def send(self, raw):
        if self.fail:
            raise OSError("simulated unavailable socket")
        self.messages.append(json.loads(raw))


def _hub(socket=None):
    hub = MarketDataHub(_Registry(), lambda *_: None)
    hub._ws = socket
    return hub


class PassiveBookCapturePromotionTests(unittest.TestCase):
    def test_promote_same_symbol_without_restarting_trade_source(self):
        socket = _WebSocket()
        hub = _hub(socket)
        passive = hub.subscribe_flow_only("BTCUSDT")
        source = passive.impulse_observation
        self.assertFalse(passive.capture_book)
        self.assertEqual(socket.messages[0]["args"], ["publicTrade.BTCUSDT"])

        upgraded = hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        self.assertIs(upgraded, passive)
        self.assertIs(upgraded.impulse_observation, source)
        self.assertTrue(upgraded.capture_book)
        self.assertEqual(len(socket.messages), 2)
        self.assertEqual(socket.messages[1]["op"], "subscribe")
        self.assertEqual(socket.messages[1]["args"], ["orderbook.200.BTCUSDT"])
        self.assertNotEqual(socket.messages[0]["req_id"], socket.messages[1]["req_id"])

        frame = {"topic": "orderbook.200.BTCUSDT", "type": "snapshot", "data": {"u": 1}}
        hub._dispatch(frame)
        self.assertEqual([entry[1] for entry in passive.book_frames], [frame])
        self.assertIs(hub.subscribe_flow_only("BTCUSDT", capture_book=True), passive)
        self.assertEqual(len(socket.messages), 2, "repeat must not duplicate L2 subscribe")

    def test_failed_upgrade_does_not_claim_book_capture_and_can_retry(self):
        socket = _WebSocket()
        hub = _hub(socket)
        passive = hub.subscribe_flow_only("BTCUSDT")
        socket.fail = True
        self.assertIs(hub.subscribe_flow_only("BTCUSDT", capture_book=True), passive)
        self.assertFalse(passive.capture_book)
        self.assertEqual(len(socket.messages), 1)
        socket.fail = False
        hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        self.assertTrue(passive.capture_book)
        self.assertEqual(socket.messages[-1]["args"], ["orderbook.200.BTCUSDT"])

    def test_rejected_book_subscription_ack_disables_capture_and_allows_retry(self):
        socket = _WebSocket()
        hub = _hub(socket)
        passive = hub.subscribe_flow_only("BTCUSDT")
        original_trade_source = passive.impulse_observation
        hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        passive.book_frames.append((1, {"type": "snapshot"}))

        hub._dispatch({
            "op": "subscribe",
            "req_id": socket.messages[1]["req_id"],
            "success": False,
        })
        self.assertFalse(passive.capture_book)
        self.assertEqual(list(passive.book_frames), [])
        self.assertIs(passive.impulse_observation, original_trade_source)

        self.assertIs(hub.subscribe_flow_only("BTCUSDT", capture_book=True), passive)
        self.assertTrue(passive.capture_book)
        self.assertEqual(
            [message["args"] for message in socket.messages],
            [
                ["publicTrade.BTCUSDT"],
                ["orderbook.200.BTCUSDT"],
                ["orderbook.200.BTCUSDT"],
            ],
        )

    def test_disconnected_upgrade_is_used_by_next_full_reconnect_subscribe(self):
        hub = _hub()
        passive = hub.subscribe_flow_only("BTCUSDT")
        self.assertIs(hub.subscribe_flow_only("BTCUSDT", capture_book=True), passive)
        self.assertTrue(passive.capture_book)
        self.assertEqual(passive.topics(), [
            "publicTrade.BTCUSDT", "orderbook.200.BTCUSDT",
        ])

    def test_positive_acks_are_independent_of_data_and_old_request(self):
        socket = _WebSocket()
        hub = _hub(socket)
        passive = hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        old_request = socket.messages[-1]["req_id"]
        hub.release_flow_only("BTCUSDT")
        passive = hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        current_request = socket.messages[-1]["req_id"]
        self.assertNotEqual(old_request, current_request)
        hub._dispatch({"op": "subscribe", "req_id": old_request, "success": True})
        self.assertEqual(hub.private_passive_wedge_snapshot(passive)["subscription_acks"], {})
        hub._dispatch({"topic": "publicTrade.BTCUSDT", "data": [
            {"i": "1", "s": "BTCUSDT", "T": 1000, "seq": 1,
             "S": "Buy", "p": "100", "v": "1"}]})
        self.assertEqual(hub.private_passive_wedge_snapshot(passive)["subscription_acks"], {})
        hub._dispatch({"op": "subscribe", "req_id": current_request, "success": True})
        receipt = hub.private_passive_wedge_snapshot(passive)
        self.assertEqual(set(receipt["subscription_acks"]),
                         {"publicTrade.BTCUSDT", "orderbook.200.BTCUSDT"})
        hub._send_flow_only(socket, passive)
        self.assertEqual(hub.private_passive_wedge_snapshot(passive)["subscription_acks"], {})
        hub._dispatch({"op": "subscribe", "req_id": current_request, "success": True})
        self.assertEqual(hub.private_passive_wedge_snapshot(passive)["subscription_acks"], {})

    def test_private_receipt_requires_ack_generation_and_contiguous_book(self):
        symbol = "BTCUSDT"
        book = "orderbook.200." + symbol
        trades = "publicTrade." + symbol

        def frame(uid, seq, stamp, kind):
            return (stamp, {"topic": book, "type": kind, "ts": stamp,
                            "cts": stamp, "data": {"s": symbol, "u": uid, "seq": seq}})

        def trade(identity, stamp, seq):
            return ObservedPrint(identity, stamp, seq, "Buy", Decimal("100"),
                                 Decimal("1"), received_at_ms=stamp)

        sample = {
            "book_frames": (frame(10, 100, 1000, "snapshot"),
                            frame(11, 102, 1010, "delta")),
            "tape": {"generation": 3, "invalid_frames": 0,
                     "prints": (trade("a", 990, 99), trade("b", 1020, 103))},
            "subscription_acks": {
                topic: {"request_id": "id", "received_at_ms": 900, "generation": 3}
                for topic in (book, trades)
            },
        }
        proof = PatternFlowObserver._passive_receipt(symbol, sample)
        self.assertIsNotNone(proof)
        self.assertEqual(proof["public_trade_completeness"], "UNPROVEN")
        self.assertEqual(len(proof["trade_bracket"]), 2)
        missing = dict(sample, subscription_acks={})
        self.assertIsNone(PatternFlowObserver._passive_receipt(symbol, missing))
        stale = dict(sample, tape=dict(sample["tape"], generation=4))
        self.assertIsNone(PatternFlowObserver._passive_receipt(symbol, stale))
        gap = dict(sample, book_frames=(sample["book_frames"][0],
                                       frame(12, 102, 1010, "delta")))
        self.assertIsNone(PatternFlowObserver._passive_receipt(symbol, gap))

    def test_existing_protected_context_is_never_replaced(self):
        socket = _WebSocket()
        hub = _hub(socket)
        protected = object()
        hub._contexts["BTCUSDT"] = protected
        self.assertIs(hub.subscribe_flow_only("BTCUSDT", capture_book=True), protected)
        self.assertEqual(socket.messages, [])
        self.assertEqual(hub._flow_only, {})


class BoxPassiveResearchTests(unittest.TestCase):
    def _record(self, *, pattern="IKIGAI_BOX", phase="BOX_ENTRY_READY"):
        return SimpleNamespace(
            candidate_id="box-robot-123" if pattern == "IKIGAI_BOX" else "wedge-1",
            state_revision=1, approved_at_ms=1000, updated_at_ms=1000,
            snapshot_sha256="a" * 64, status="APPROVED",
            symbol=SimpleNamespace(value="BTCUSDT" if pattern == "IKIGAI_BOX" else "ETHUSDT"),
            robot_state={"phase": phase},
            signal_snapshot={"pattern": pattern, "identity": {"direction": "LONG"}},
        )

    def test_box_only_uses_idle_passive_slot_and_releases_on_host_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            socket = _WebSocket()
            hub = _hub(socket)
            box = self._record()
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=True,
                box_capture_path=path / "box.json", clock_ms=lambda: 30000,
            )
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)) as hosts:
                observer._sync_flow_probe(())
                self.assertEqual(socket.messages[0]["args"],
                                 ["publicTrade.BTCUSDT", "orderbook.200.BTCUSDT"])
                self.assertEqual(len(hub._flow_only), 1)
                observer._sync_flow_probe(())
                self.assertEqual(len(socket.messages), 1)
                hosts.return_value = ()
                observer._sync_flow_probe(())
                self.assertEqual(socket.messages[-1]["op"], "unsubscribe")
                self.assertEqual(hub._flow_only, {})
                self.assertEqual(hub._contexts, {})

    def test_box_does_not_use_enabled_trading_flow_or_displace_wedge(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            hub = _hub(_WebSocket())
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=False,
                box_capture_path=path / "box.json",
            )
            self.assertIsNone(observer._box_capture_path)
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=True,
                box_capture_path=path / "box.json", wedge_capture_path=path / "wedge.json",
                clock_ms=lambda: 30000,
            )
            wedge = self._record(pattern="Falling Wedge", phase="WAITING_BREAKOUT")
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts") as hosts:
                observer._sync_flow_probe((wedge,))
                hosts.assert_not_called()
                self.assertEqual(set(hub._flow_only), {"ETHUSDT"})

    def test_box_saves_only_first_full_window_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            box = self._record()
            symbol = box.symbol.value
            topic = "orderbook.200." + symbol
            frames = tuple(
                (stamp, {"topic": topic, "type": "snapshot" if i == 0 else "delta",
                         "ts": stamp, "cts": stamp,
                         "data": {"s": symbol, "u": 100+i, "seq": 200+i,
                                  "b": [["99", "1"]] if i == 0 else [],
                                  "a": [["101", "1"]] if i == 0 else []}})
                for i, stamp in enumerate(range(1100, 22101, 1000))
            )
            trade = ObservedPrint("a", 2100, 201, "Sell", Decimal("100"),
                                  Decimal("1"), received_at_ms=2101)
            sample = {
                "book_frames": frames[:2],
                "tape": {"generation": 3, "invalid_frames": 0, "prints": (trade,)},
                "subscription_acks": {
                    name: {"request_id": "id", "received_at_ms": 1050, "generation": 3}
                    for name in (topic, "publicTrade." + symbol)
                },
            }
            hub = SimpleNamespace(private_passive_wedge_snapshot=lambda _: sample)
            output = path / "box.json"
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=True,
                box_capture_path=output, clock_ms=lambda: 30000,
            )
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)) as hosts:
                observer._save_box_capture(box, 2, object())
                self.assertFalse(output.exists())
                bad_first = (frames[0][0], {**frames[0][1],
                    "data": {**frames[0][1]["data"], "b": []}})
                sample["book_frames"] = (bad_first,) + frames[1:]
                observer._save_box_capture(box, 2, object())
                self.assertFalse(output.exists())
                sample["book_frames"] = frames
                hosts.return_value = ((box, 3),)
                observer._save_box_capture(box, 2, object())
                self.assertFalse(output.exists())
                hosts.return_value = ((box, 2),)
                observer._save_box_capture(box, 2, object())
                data = json.loads(output.read_text())
                self.assertEqual(data["schema"], "PAPER_BOX_PASSIVE_L200_V1")
                self.assertEqual(data["end_ms"] - data["start_ms"], 20000)
                self.assertFalse(data["source_complete"])
                self.assertFalse(data["trading_authorized"])
                self.assertFalse(data["passive_receipt"]["trade_interval_bracketed"])
                original = output.read_bytes()
                sample["book_frames"] = ()
                observer._save_box_capture(box, 2, object())
                self.assertEqual(output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
