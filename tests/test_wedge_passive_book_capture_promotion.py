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

    def test_active_research_reconnect_book_ack_is_isolated_from_trades(self):
        socket = _WebSocket()
        hub = _hub(socket)
        passive = hub.subscribe_flow_only("BTCUSDT")
        source = passive.impulse_observation
        self.assertTrue(hub.promote_flow_research_book(passive))
        self.assertEqual([m["args"] for m in socket.messages], [
            ["publicTrade.BTCUSDT"], ["orderbook.200.BTCUSDT"]])
        hub._send_flow_only(socket, passive)
        trade, book = socket.messages[-2:]
        self.assertEqual(trade["args"], ["publicTrade.BTCUSDT"])
        self.assertEqual(book["args"], ["orderbook.200.BTCUSDT"])
        hub._dispatch({"op": "subscribe", "req_id": trade["req_id"], "success": True})
        generation = source.snapshot()["generation"]
        hub._dispatch({"op": "subscribe", "req_id": book["req_id"], "success": False})
        self.assertTrue(passive.trade_bootstrap_complete)
        self.assertEqual(passive.trades_subscription_state, "SUBSCRIBED")
        self.assertEqual(source.snapshot()["generation"], generation)
        self.assertFalse(passive.capture_book)
        self.assertTrue(hub.promote_flow_research_book(passive))
        self.assertIs(passive.impulse_observation, source)
        hub.release_flow_only("BTCUSDT")
        self.assertFalse(hub.promote_flow_research_book(passive))
        self.assertEqual(hub._flow_only, {})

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

    def test_active_flow_box_research_never_selects_a_symbol_or_displaces_wedge(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            hub = _hub(_WebSocket())
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=False,
                box_capture_path=path / "box.json",
            )
            box = self._record()
            wedge = self._record(pattern="Falling Wedge", phase="WAITING_BREAKOUT")
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)) as hosts:
                observer._sync_flow_probe(())
                hosts.assert_not_called()
                self.assertEqual(hub._flow_only, {})
                # Compare existing ordering with the research-enabled path.
                observer._sync_flow_probe((box, wedge))
                baseline = PatternFlowObserver(_hub(_WebSocket()), None, path / "paper.db")
                baseline._sync_flow_probe((box, wedge))
                self.assertEqual(observer._flow_probe_symbol, baseline._flow_probe_symbol)
                observer._sync_flow_probe((box,))
                passive = hub._flow_only["BTCUSDT"]
                self.assertTrue(passive.research_book_only)
                source = passive.impulse_observation
                self.assertEqual(hub._ws.messages[-1]["args"], ["orderbook.200.BTCUSDT"])
                hosts.side_effect = OSError("research unavailable")
                observer._sync_flow_probe((box,))
                self.assertIs(hub._flow_only["BTCUSDT"], passive)
                self.assertIs(passive.impulse_observation, source)
                observer._sync_flow_probe((wedge,))
                self.assertEqual(set(hub._flow_only), {"ETHUSDT"})
                self.assertFalse(hub._flow_only["ETHUSDT"].capture_book)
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

    def test_only_rolling_box_lease_retains_native_suffix_on_overflow(self):
        for rolling in (False, True):
            with self.subTest(rolling=rolling):
                socket = _WebSocket()
                hub = _hub(socket)
                context = hub.subscribe_flow_only("BTCUSDT")
                self.assertTrue(hub.promote_flow_research_book(context, rolling=rolling))
                topic = "orderbook.200.BTCUSDT"
                hub._dispatch({"topic": topic, "type": "snapshot"})
                epoch = context.book_epoch
                for index in range(1025):
                    hub._dispatch({"topic": topic, "type": "delta", "index": index})
                if rolling:
                    self.assertEqual(len(context.book_frames), 1024)
                    self.assertEqual(context.book_frames[0][1]["type"], "delta")
                    self.assertEqual(context.book_frames[-1][1]["index"], 1024)
                    self.assertEqual(context.book_epoch, epoch)
                else:
                    self.assertEqual(len(context.book_frames), 0)
                    self.assertGreater(context.book_epoch, epoch)
                hub._dispatch({"topic": topic, "type": "snapshot"})
                self.assertEqual(len(context.book_frames), 1)
                self.assertGreater(context.book_epoch, epoch)
                self.assertEqual(len(socket.messages), 2)
                self.assertEqual(hub._contexts, {})
                hub.release_flow_only("BTCUSDT")

    def test_box_entry_pin_survives_only_bounded_protected_promotion(self):
        socket = _WebSocket()
        full = SimpleNamespace(symbol="BTCUSDT", public_orderbook=SimpleNamespace(depth=1000))
        registry = SimpleNamespace(get=lambda symbol: SimpleNamespace(
            symbol=symbol, tick_size=Decimal("0.01")))
        hub = MarketDataHub(registry, lambda *_: full)
        hub._ws = socket
        with patch("terminal.market_data.hub.time.time", return_value=100.0) as clock:
            passive = hub.subscribe_flow_only("BTCUSDT")
            self.assertTrue(hub.promote_flow_research_book(passive, rolling=True))
            for message in socket.messages[:]:
                hub._dispatch({"op": "subscribe", "req_id": message["req_id"], "success": True})
            topic = passive.book_topic
            hub._dispatch({"topic": topic, "type": "snapshot"})
            witness = passive.book_frames[0]
            self.assertTrue(hub.retain_box_flow_for_promotion(passive, expires_at_ms=105000))
            self.assertIs(hub.subscribe("BTCUSDT"), full)
            self.assertIs(full.impulse_observation, passive.impulse_observation)
            self.assertNotIn("BTCUSDT", hub._flow_only)
            self.assertEqual(socket.messages[-1]["args"], ["orderbook.1000.BTCUSDT"])
            self.assertEqual(len(socket.messages), 3)  # two original topics + protected book
            self.assertIsNone(hub.subscribe_flow_only("ETHUSDT"))
            clock.return_value = 101.0
            hub._dispatch({"topic": topic, "type": "delta"})
            read = hub.private_passive_wedge_snapshot(passive)
            self.assertIsNotNone(read)
            self.assertIs(read["book_frames"][0], witness)
            self.assertEqual(len(read["book_frames"]), 2)
            clock.return_value = 105.001
            self.assertIsNone(hub.private_passive_wedge_snapshot(passive))
            self.assertEqual(len(socket.messages), 3)  # owner read never sends
            hub._dispatch({"topic": topic, "type": "delta"})
            self.assertIsNone(hub._box_handoff)
            self.assertEqual(socket.messages[-1]["op"], "unsubscribe")
            self.assertEqual(socket.messages[-1]["args"], [topic])
            self.assertIs(hub._contexts["BTCUSDT"], full)
            self.assertIs(full.impulse_observation, passive.impulse_observation)

    def test_selected_box_source_warms_even_if_archive_has_no_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            socket = _WebSocket()
            hub = _hub(socket)
            box = self._record()
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", box_capture_path=path / "box.json",
                clock_ms=lambda: 30000,
            )
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)), \
                 patch.object(observer, "_box_capture_target", return_value=None):
                selected = observer._sync_flow_probe((box,))
                self.assertIsNotNone(selected)
                self.assertIs(selected[2], hub._flow_only["BTCUSDT"])
                self.assertEqual(socket.messages[-1]["args"], ["orderbook.200.BTCUSDT"])
                self.assertFalse((path / "box.json").exists())
                self.assertEqual(hub._contexts, {})
                observer._sync_flow_probe(())
                self.assertEqual(hub._flow_only, {})

    def test_active_wedge_research_ack_isolated_on_initial_subscribe_and_reconnect(self):
        for pattern in ("Falling Wedge", "Rising Wedge"):
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                socket = _WebSocket()
                hub = _hub(socket)
                wedge = self._record(pattern=pattern, phase="WAITING_BREAKOUT")
                observer = PatternFlowObserver(
                    hub, None, path / "paper.db",
                    wedge_capture_path=path / "wedge.json",
                )
                with patch.object(observer, "_save_wedge_capture") as save:
                    observer._sync_flow_probe((wedge,))
                    passive = hub._flow_only["ETHUSDT"]
                    source = passive.impulse_observation
                    self.assertTrue(passive.research_book_only)
                    self.assertEqual([m["args"] for m in socket.messages], [
                        ["publicTrade.ETHUSDT"], ["orderbook.200.ETHUSDT"],
                    ])
                    save.assert_called_once_with(wedge, passive)
                    for reconnect in (False, True):
                        if reconnect:
                            hub._send_flow_only(socket, passive)
                        trade, book = socket.messages[-2:]
                        hub._dispatch({"op": "subscribe", "req_id": trade["req_id"],
                                       "success": True})
                        generation = source.snapshot()["generation"]
                        hub._dispatch({"op": "subscribe", "req_id": book["req_id"],
                                       "success": False})
                        self.assertTrue(passive.trade_bootstrap_complete)
                        self.assertEqual(passive.trades_subscription_state, "SUBSCRIBED")
                        self.assertEqual(source.snapshot()["generation"], generation)
                        self.assertFalse(passive.capture_book)
                        observer._sync_flow_probe((wedge,))
                        self.assertIs(hub._flow_only["ETHUSDT"], passive)
                        self.assertIs(passive.impulse_observation, source)
                        self.assertTrue(passive.capture_book)
                    self.assertEqual(hub._contexts, {})
                    self.assertEqual(len(hub._flow_only), 1)
                    self.assertFalse((path / "wedge.json").exists())

    def test_active_wedge_research_never_promotes_protected_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            socket = _WebSocket()
            hub = _hub(socket)
            protected = object()
            hub._contexts["ETHUSDT"] = protected
            wedge = self._record(pattern="Falling Wedge", phase="WAITING_BREAKOUT")
            observer = PatternFlowObserver(
                hub, None, path / "paper.db",
                wedge_capture_path=path / "wedge.json",
            )
            with patch.object(observer, "_save_wedge_capture") as save:
                observer._sync_flow_probe((wedge,))
                save.assert_not_called()
            self.assertIs(hub._contexts["ETHUSDT"], protected)
            self.assertEqual(socket.messages, [])
            self.assertEqual(hub._flow_only, {})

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
                                  "b": [[str(p), "1"] for p in range(99, 94, -1)]
                                  if i == 0 else [],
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
                thin_first = (frames[0][0], {**frames[0][1],
                    "data": {**frames[0][1]["data"], "b": [["99", "1"]]}})
                sample["book_frames"] = (thin_first,) + frames[1:]
                observer._save_box_capture(box, 2, object())
                self.assertFalse(output.exists())
                crossed = (frames[1][0], {**frames[1][1],
                    "data": {**frames[1][1]["data"], "b": [["102", "1"]]}})
                sample["book_frames"] = (frames[0], crossed) + frames[2:]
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
                from terminal.market_data.passive_box_replay import replay_passive_box
                self.assertEqual(replay_passive_box(data).status, "OBSERVED_UNATTESTED")
                original = output.read_bytes()
                sample["book_frames"] = ()
                observer._save_box_capture(box, 2, object())
                self.assertEqual(output.read_bytes(), original)


    def test_active_box_archive_keeps_legacy_sample_and_stops_at_sixteen(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            output = path / "box.json"
            box = self._record()
            sample = {}
            clock = [30000]
            hub = SimpleNamespace(private_passive_wedge_snapshot=lambda _: sample)

            def observer(capture_only=False):
                return PatternFlowObserver(
                    hub, None, path / "paper.db", capture_only=capture_only,
                    box_capture_path=output, clock_ms=lambda: clock[0],
                )

            def prepare(i):
                offset = i * 30000
                box.candidate_id = f"box-robot-{i}"
                box.approved_at_ms = box.updated_at_ms = 1000 + offset
                clock[0] = 30000 + offset
                topic = "orderbook.200.BTCUSDT"
                sample.update(
                    book_frames=tuple(
                        (stamp + offset, {
                            "topic": topic, "type": "snapshot" if j == 0 else "delta",
                            "ts": stamp + offset, "cts": stamp + offset,
                            "data": {"s": "BTCUSDT", "u": 100+j, "seq": 200+j,
                                     "b": [[str(p), "1"] for p in range(99, 94, -1)]
                                     if j == 0 else [],
                                     "a": [["101", "1"]] if j == 0 else []},
                        }) for j, stamp in enumerate(range(1100, 22101, 1000))
                    ),
                    tape={"generation": 3, "invalid_frames": 0, "prints": (
                        ObservedPrint(str(i), 1500+offset, 200, "Sell",
                                      Decimal("99"), Decimal("0.5"),
                                      received_at_ms=1500+offset),
                    )},
                    subscription_acks={
                        name: {"request_id": "id", "received_at_ms": 1050+offset,
                               "generation": 3}
                        for name in (topic, "publicTrade.BTCUSDT")
                    },
                )

            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)):
                prepare(0)
                observer(capture_only=True)._save_box_capture(box, 2, object())
                original = output.read_bytes()
                active = observer()
                for i in range(16):
                    prepare(i)
                    if i == 8:
                        active = observer()  # reconstruct durable index
                    active._save_box_capture(box, 2, object())
                    box.state_revision += 1
                    active._save_box_capture(box, 2, object())
                    self.assertEqual(len(list(path.glob("box*.json"))), i+1)
                self.assertEqual(output.read_bytes(), original)
                files = sorted(path.glob("box*.json"))
                before = {p.name: p.read_bytes() for p in files}
                self.assertEqual(len(files), 16)
                for p in files:
                    data = json.loads(p.read_bytes())
                    self.assertEqual(replay_passive_box(data).status, "OBSERVED_UNATTESTED")
                self.assertEqual(len({json.loads(v)["candidate_id"] for v in before.values()}), 16)
                self.assertLessEqual(sum(map(len, before.values())), 128 * 1024 * 1024)
                prepare(16)
                active._save_box_capture(box, 2, object())
                observer()._save_box_capture(box, 2, object())
                self.assertEqual({p.name: p.read_bytes() for p in path.glob("box*.json")}, before)

    def test_active_box_archive_fails_closed_on_invalid_inventory(self):
        from terminal.market_data.pattern_flow_observer import BOX_SAMPLE_MAX_BYTES
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            output = path / "box.json"
            box = self._record()
            for malformed in (True, False):
                if malformed:
                    output.write_bytes(b"not json")
                else:
                    with output.open("wb") as stream:
                        stream.truncate(BOX_SAMPLE_MAX_BYTES + 1)
                observer = PatternFlowObserver(
                    _hub(_WebSocket()), None, path / "paper.db",
                    box_capture_path=output,
                )
                observer._save_box_capture(box, 2, object())
                self.assertIsNone(observer._box_capture_target(box))
                self.assertEqual(list(path.glob("box*.json")), [output])

    def test_delayed_snapshot_yields_causal_replay_but_late_delta_is_rejected(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            box = self._record()
            frames = tuple(
                (stamp+40, {"topic": "orderbook.200.BTCUSDT",
                            "type": "snapshot" if i == 0 else "delta",
                            "ts": stamp, "cts": stamp,
                            "data": {"s": "BTCUSDT", "u": 100+i, "seq": 200+i,
                                     "b": [[str(p), "1"] for p in range(99, 94, -1)]
                                     if i == 0 else [],
                                     "a": [["101", "1"]] if i == 0 else []}})
                for i, stamp in enumerate(range(1100, 22101, 1000))
            )
            trade = ObservedPrint("a", 1500, 200, "Sell", Decimal("99"),
                                  Decimal("0.5"), received_at_ms=1540)
            sample = {
                "book_frames": frames,
                "tape": {"generation": 3, "invalid_frames": 0, "prints": (trade,)},
                "subscription_acks": {
                    name: {"request_id": "id", "received_at_ms": 1050, "generation": 3}
                    for name in ("orderbook.200.BTCUSDT", "publicTrade.BTCUSDT")
                },
            }
            hub = SimpleNamespace(private_passive_wedge_snapshot=lambda _: sample)
            output = path / "box.json"
            observer = PatternFlowObserver(
                hub, None, path / "paper.db", capture_only=True,
                box_capture_path=output, clock_ms=lambda: 30000,
            )
            with patch("terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                       return_value=((box, 2),)):
                # Delta event precedes start (1141), but receipt is late.
                # Preserve contiguous IDs rather than make a gap the reason.
                late = (1170, {"topic": "orderbook.200.BTCUSDT", "type": "delta",
                               "ts": 1130, "cts": 1130,
                               "data": {"s": "BTCUSDT", "u": 101, "seq": 201,
                                        "b": [], "a": []}})
                sample["book_frames"] = (frames[0], late) + tuple(
                    (received, {**frame, "data": {**frame["data"],
                        "u": frame["data"]["u"]+1, "seq": frame["data"]["seq"]+1}})
                    for received, frame in frames[1:]
                )
                observer._save_box_capture(box, 2, object())
                self.assertFalse(output.exists())
                sample["book_frames"] = frames
                observer._save_box_capture(box, 2, object())
                payload = json.loads(output.read_text())
                self.assertEqual(payload["start_ms"], 1141)
                self.assertEqual(payload["end_ms"], 21141)
                self.assertEqual(payload["book_frames"][0][0], 1140)
                replay = replay_passive_box(payload)
                self.assertEqual(replay.status, "OBSERVED_UNATTESTED")
                self.assertEqual(len(replay.observation.windows), 2)
                self.assertFalse(replay.observation.trading_authorized)


class BoxPassiveReplayTests(unittest.TestCase):
    def test_native_delta_cardinality_is_not_book_depth(self):
        from terminal.market_data.passive_box_replay import L200BookCursor
        for removed, added, expected in (
            (112, 113, "BOOK_DEPTH_UNPROVEN"),
            (113, 113, "OBSERVED_UNATTESTED"),
            (200, 200, "OBSERVED_UNATTESTED"),
            (200, 201, "INVALID_RECEIPT"),
            (112, 112, "OBSERVED_UNATTESTED"),
        ):
            with self.subTest(removed=removed, added=added):
                cursor = L200BookCursor("BTCUSDT", 1, 900)
                def frame(stamp, uid, kind, bids, asks):
                    return (stamp, {
                        "topic": "orderbook.200.BTCUSDT", "type": kind,
                        "ts": stamp, "cts": stamp,
                        "data": {"s": "BTCUSDT", "u": uid, "seq": uid,
                                 "b": bids, "a": asks},
                    })
                self.assertTrue(cursor.advance([frame(
                    1000, 1, "snapshot", [["99", "1"]],
                    [[str(p), "1"] for p in range(101, 301)],
                )], decision=1000))
                delta = ([[str(p), "0"] for p in range(101, 101+removed)]
                         + [[str(p), "1"] for p in range(301, 301+added)])
                accepted = cursor.advance([frame(
                    1100, 2, "delta", [], delta,
                )], decision=1100)
                self.assertEqual(cursor.status, expected)
                self.assertEqual(accepted, expected == "OBSERVED_UNATTESTED")
                if accepted:
                    self.assertEqual(len(cursor.asks), 200)

    def sample(self):
        symbol = "BTCUSDT"
        topic = "orderbook.200." + symbol
        frames = []
        for i, stamp in enumerate(range(1000, 22001, 1000)):
            bids = ([["99", "1"], ["98", "1"], ["97", "1"],
                     ["96", "1"], ["95", "1"]] if i == 0
                    else [["99", "0.5"]] if stamp in (2000, 12000)
                    else [["99", "1"]] if stamp in (3000, 13000) else [])
            asks = [["101", "1"]] if i == 0 else []
            frames.append([stamp, {
                "topic": topic, "type": "snapshot" if i == 0 else "delta",
                "ts": stamp, "cts": stamp,
                "data": {"s": symbol, "u": 100+i, "seq": 200+i,
                         "b": bids, "a": asks},
            }])
        return {
            "schema": "PAPER_BOX_PASSIVE_L200_V1", "depth": 200,
            "symbol": symbol, "direction": "LONG", "source_complete": False,
            "trading_authorized": False, "approved_at_ms": 900,
            "candidate_updated_at_ms": 900, "start_ms": 1001, "end_ms": 21001,
            "captured_at_ms": 23000, "book_frames": frames,
            "prints": [
                {"trade_id": str(i), "timestamp_ms": stamp, "sequence": i,
                 "side": "Sell", "price": "99", "quantity": "0.5",
                 "received_at_ms": stamp}
                for i, stamp in enumerate((1500, 11500), 1)
            ],
            "passive_receipt": {
                "trade_generation": 3, "trade_interval_bracketed": False,
                "book_update_ids_contiguous": True, "public_trade_completeness": "UNPROVEN",
                "subscription_acks": {
                    name: {"generation": 3, "received_at_ms": 950}
                    for name in (topic, "publicTrade." + symbol)
                },
            },
        }

    def test_exact_window_reuses_native_recovery_without_authority(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        result = replay_passive_box(self.sample())
        self.assertEqual(result.status, "OBSERVED_UNATTESTED")
        self.assertFalse(result.trade_interval_bracketed)
        observation = result.observation
        self.assertTrue(observation.repeated_recovery_observed)
        self.assertFalse(observation.adverse_quote_break)
        self.assertEqual([w.compatible_recovery_notional for w in observation.windows],
                         [Decimal("49.5"), Decimal("49.5")])
        self.assertFalse(observation.source_complete)
        self.assertFalse(observation.trading_authorized)

    def test_equal_exchange_time_receipt_order_preserves_pressure_not_credit(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        # LAUSDT failure shape: the print and delta share exchange time;
        # the print actually reaches the host before the book update.
        for received in (2011, 2040, 2050):
            with self.subTest(received=received):
                payload = self.sample()
                payload["book_frames"][1][0] = 2040
                payload["prints"][0].update(
                    timestamp_ms=2000, received_at_ms=received,
                )
                result = replay_passive_box(payload)
                self.assertEqual(result.status, "OBSERVED_UNATTESTED")
                observation = result.observation
                first, second = observation.windows
                self.assertEqual(first.opposing_notional, Decimal("49.5"))
                self.assertEqual(first.compatible_print_notional, Decimal("0"))
                self.assertEqual(first.compatible_recovery_notional, Decimal("0"))
                self.assertEqual(second.compatible_recovery_notional, Decimal("49.5"))
                self.assertFalse(observation.repeated_recovery_observed)
                self.assertFalse(observation.source_complete)
                self.assertFalse(observation.trading_authorized)

    def test_distinct_exchange_times_still_reject_receipt_inversion(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        for stamp, received in ((1999, 2050), (2001, 2011)):
            with self.subTest(stamp=stamp, received=received):
                payload = self.sample()
                payload["book_frames"][1][0] = 2040
                payload["prints"][0].update(
                    timestamp_ms=stamp, received_at_ms=received,
                )
                result = replay_passive_box(payload)
                self.assertEqual(result.status, "CAUSAL_REPLAY_UNPROVEN")
                self.assertIsNone(result.observation)

    def test_late_snapshot_receipt_is_not_backdated(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        payload = self.sample()
        payload["book_frames"][0][0] = 1005
        result = replay_passive_box(payload)
        # CR-DECISION-TIME-CAUSAL-WINDOW-001: a pre-window snapshot may be
        # received by the decision; its actual receipt clock is preserved,
        # never backdated to the window start.
        self.assertEqual(result.status, "OBSERVED_UNATTESTED")
        self.assertIsNotNone(result.observation)
        # A receipt after the decision remains future data and fails closed.
        payload = self.sample()
        payload["book_frames"][0][0] = 23001
        result = replay_passive_box(payload)
        self.assertEqual(result.status, "INVALID_RECEIPT")
        self.assertIsNone(result.observation)

    def test_gap_and_missing_terminal_frame_are_not_repaired(self):
        from terminal.market_data.passive_box_replay import replay_passive_box
        payload = self.sample()
        del payload["book_frames"][2]
        self.assertEqual(replay_passive_box(payload).status, "BOOK_CONTINUITY_UNPROVEN")
        payload = self.sample()
        payload["book_frames"].pop()
        self.assertEqual(replay_passive_box(payload).status, "WINDOW_INCOMPLETE")


class PassiveLiquidationHubTests(unittest.TestCase):
    def setUp(self):
        from terminal.market_data.liquidation_observation import LiquidationLease

        self.socket = _WebSocket()
        self.hub = _hub(self.socket)
        self.flow = self.hub.subscribe_flow_only("BTCUSDT", capture_book=True)
        self.lease = LiquidationLease(
            "BTCUSDT", "candidate-1", 2,
            self.flow.impulse_observation.snapshot()["generation"])
        self.trade_request = self.socket.messages[0]
        self.frame = {"topic": "allLiquidation.BTCUSDT", "type": "snapshot",
                      "ts": 1100, "data": [
                          {"T": 1050, "s": "BTCUSDT", "S": "Buy",
                           "v": "0.01", "p": "10000.25"}]}

    def ack(self, request, success=True, clock=1.0):
        with patch("terminal.market_data.hub.time.time", return_value=clock):
            self.hub._dispatch({"op": "subscribe", "req_id": request["req_id"],
                                "success": success})

    def begin(self):
        self.ack(self.trade_request)
        with patch("terminal.market_data.hub.time.time", return_value=1.01):
            return self.hub.begin_passive_liquidation_capture(self.flow, self.lease)

    def sample(self):
        with patch("terminal.market_data.hub.time.time", return_value=1.4):
            return self.hub.private_liquidation_snapshot(
                self.flow, self.lease, start_ms=1050, decision_ms=1300)

    def deliver(self, clock):
        with patch("terminal.market_data.hub.time.time", return_value=clock):
            self.hub._dispatch(self.frame)

    def test_explicit_opt_in_and_ack_fenced_ingress(self):
        self.assertEqual(len(self.socket.messages), 1)
        self.assertFalse(self.hub.begin_passive_liquidation_capture(self.flow, self.lease))
        self.assertIsNone(self.sample())
        self.assertTrue(self.begin())
        request = self.socket.messages[-1]
        self.assertEqual(request["args"], ["allLiquidation.BTCUSDT"])
        self.assertNotEqual(request["req_id"], self.trade_request["req_id"])
        self.assertFalse(self.hub.begin_passive_liquidation_capture(self.flow, self.lease))
        self.assertEqual(len(self.socket.messages), 2)
        self.deliver(1.02)
        self.assertEqual(self.sample()["reason"], "ACK_PENDING")
        self.ack(request, clock=1.05)
        self.deliver(1.2)
        self.deliver(1.3)
        result = self.sample()
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0].forced_flow_side, "Sell")
        self.assertFalse(result["source_complete"])
        self.assertFalse(result["trading_authorized"])
        self.assertTrue(self.flow.trade_bootstrap_complete)
        self.assertTrue(self.flow.capture_book)

    def test_archive_preserves_causal_receipt_clock_and_unknown_coverage(self):
        from terminal.market_data.liquidation_observation import liquidation_archive_window

        self.assertTrue(self.begin())
        self.ack(self.socket.messages[-1], clock=1.05)
        self.deliver(1.2)
        self.deliver(1.3)
        snapshot = self.sample()
        args = dict(host_snapshot_sha256="a" * 64, host_known_at_ms=1000,
                    ready_epoch=2, start_ms=1050, end_ms=1300, captured_at_ms=1400)
        result = liquidation_archive_window(snapshot, self.lease, **args)
        self.assertEqual(result["status"], "OBSERVED_EVENTS")
        self.assertEqual(result["window_clock"], "RECEIVE_TIME_MS")
        self.assertEqual(result["lease"]["candidate_id"], "candidate-1")
        self.assertEqual(result["snapshot_sha256"], "a" * 64)
        self.assertEqual(result["ready_epoch"], 2)
        self.assertEqual(result["events"][0]["received_at_ms"], 1200)
        self.assertEqual(len(result["events"]), 1)
        self.assertFalse(result["source_complete"])
        self.assertFalse(result["trading_authorized"])
        json.dumps(result)

        for invalid in (None, {**snapshot, "decision_ms": 1301},
                        {**snapshot, "lease": None},
                        {**snapshot, "source_complete": True},
                        {**snapshot, "events": snapshot["events"] * 8193}):
            with self.subTest(invalid=invalid is None):
                evidence = liquidation_archive_window(invalid, self.lease, **args)
                self.assertEqual(evidence["status"], "UNKNOWN")
                self.assertEqual(evidence["events"], [])
        empty = liquidation_archive_window(
            {**snapshot, "status": "UNKNOWN", "events": (),
             "reason": "NO_OBSERVED_EVENTS"}, self.lease, **args)
        self.assertEqual(empty["reason"], "NO_OBSERVED_EVENTS")
        self.assertEqual(empty["status"], "UNKNOWN")
        with self.assertRaises(ValueError):
            liquidation_archive_window(snapshot, self.lease,
                                        **{**args, "captured_at_ms": 1299})

    def test_optional_ack_rejection_does_not_change_trade_book_readiness(self):
        self.assertTrue(self.begin())
        self.flow.book_frames.append((1000, {"type": "snapshot"}))
        acks = dict(self.flow.subscription_acks)
        self.ack(self.socket.messages[-1], success=False, clock=1.05)
        self.assertEqual(self.flow.subscription_acks, acks)
        self.assertTrue(self.flow.trade_bootstrap_complete)
        self.assertTrue(self.flow.capture_book)
        self.assertEqual(len(self.flow.book_frames), 1)
        self.deliver(1.2)
        self.assertEqual(self.sample()["status"], "UNKNOWN")
        self.assertFalse(self.hub.begin_passive_liquidation_capture(self.flow, self.lease))

    def test_release_and_reconnect_invalidate_old_tape(self):
        from terminal.market_data.liquidation_observation import LiquidationLease

        self.assertTrue(self.begin())
        old_request = self.socket.messages[-1]
        self.ack(old_request, clock=1.05)
        self.deliver(1.2)
        self.assertEqual(len(self.sample()["events"]), 1)
        self.flow.reset_receipts()
        self.flow.impulse_observation.mark_gap()
        self.assertIsNone(self.sample())
        new_socket = _WebSocket()
        self.hub._ws = new_socket
        self.hub._send_flow_only(new_socket, self.flow)
        self.assertEqual(len(new_socket.messages), 1)
        self.assertNotIn("allLiquidation.BTCUSDT", new_socket.messages[0]["args"])
        self.socket = new_socket
        self.lease = LiquidationLease(
            "BTCUSDT", "candidate-1", 2,
            self.flow.impulse_observation.snapshot()["generation"])
        self.trade_request = new_socket.messages[0]
        self.assertTrue(self.begin())
        new_request = new_socket.messages[-1]
        self.assertNotEqual(old_request["req_id"], new_request["req_id"])
        self.ack(old_request, clock=1.05)
        self.assertEqual(self.sample()["reason"], "ACK_PENDING")
        self.ack(new_request, clock=1.05)
        self.assertEqual(self.sample()["reason"], "NO_OBSERVED_EVENTS")
        self.assertTrue(self.hub.release_flow_only("BTCUSDT"))
        self.assertEqual(new_socket.messages[-2]["args"],
                         ["publicTrade.BTCUSDT", "orderbook.200.BTCUSDT"])
        self.assertEqual(new_socket.messages[-1]["args"], ["allLiquidation.BTCUSDT"])
        self.assertIsNone(self.sample())

    def test_same_symbol_candidate_replacement_requires_unsubscribe_ack(self):
        from dataclasses import replace

        self.assertTrue(self.begin())
        old_request = self.socket.messages[-1]
        self.ack(old_request, clock=1.05)
        self.deliver(1.2)
        next_lease = replace(self.lease, candidate_id="candidate-2", revision=3)
        self.assertFalse(self.hub.end_passive_liquidation_capture(self.flow, next_lease))
        self.assertTrue(self.hub.end_passive_liquidation_capture(self.flow, self.lease))
        release = self.socket.messages[-1]
        self.assertEqual(release["op"], "unsubscribe")
        self.assertEqual(release["args"], ["allLiquidation.BTCUSDT"])
        self.assertEqual(self.sample()["reason"], "CANDIDATE_ENDED")
        self.assertEqual(self.sample()["events"], ())
        self.assertTrue(self.hub.end_passive_liquidation_capture(self.flow, self.lease))
        self.assertEqual(self.socket.messages[-1], release)
        self.assertFalse(self.hub.begin_passive_liquidation_capture(self.flow, next_lease))
        for req_id, success in (("liq-release:old", True), (release["req_id"], False)):
            self.hub._dispatch({"op": "unsubscribe", "req_id": req_id,
                                "success": success})
            self.assertFalse(self.hub.begin_passive_liquidation_capture(
                self.flow, next_lease))
        self.hub._dispatch({"op": "unsubscribe", "req_id": release["req_id"],
                            "success": True})
        self.assertIsNone(self.sample())
        with patch("terminal.market_data.hub.time.time", return_value=1.25):
            self.assertTrue(self.hub.begin_passive_liquidation_capture(
                self.flow, next_lease))
        request = self.socket.messages[-1]
        self.assertNotEqual(request["req_id"], old_request["req_id"])
        self.lease = next_lease
        self.ack(old_request, clock=1.26)
        self.assertEqual(self.sample()["reason"], "ACK_PENDING")
        self.ack(request, clock=1.26)
        with patch("terminal.market_data.hub.time.time", return_value=1.4):
            result = self.hub.private_liquidation_snapshot(
                self.flow, next_lease, start_ms=1260, decision_ms=1400)
        self.assertEqual(result["reason"], "NO_OBSERVED_EVENTS")
        self.assertTrue(self.flow.trade_bootstrap_complete)
        self.assertTrue(self.flow.capture_book)

    def test_send_failure_is_not_trade_or_book_failure(self):
        self.ack(self.trade_request)
        self.socket.fail = True
        with patch("terminal.market_data.hub.time.time", return_value=1.01):
            self.assertFalse(self.hub.begin_passive_liquidation_capture(self.flow, self.lease))
        self.assertTrue(self.flow.trade_bootstrap_complete)
        self.assertTrue(self.flow.capture_book)
        self.assertEqual(self.sample()["status"], "UNKNOWN")
        self.socket.fail = False
        self.assertTrue(self.hub.release_flow_only("BTCUSDT"))
        self.assertEqual(self.socket.messages[-2]["args"],
                         ["publicTrade.BTCUSDT", "orderbook.200.BTCUSDT"])
        self.assertEqual(self.socket.messages[-1]["args"], ["allLiquidation.BTCUSDT"])


if __name__ == "__main__":
    unittest.main()
