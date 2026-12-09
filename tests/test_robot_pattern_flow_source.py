"""Independent Impulse Flow cannot become a Robot candidate or place orders.

The two-M1 proof remains a read-only entry-timing input, not a new pattern.
"""
import unittest
from decimal import Decimal

from pattern_robot_integration import is_robot_executable_signal
from terminal.application.robot_admission import scanner_candidate_admission_error
from terminal.market_data.impulse_producer import certified_snapshot
from terminal.market_data.impulse_observation import ObservedPrint


class PatternFlowSourceTests(unittest.TestCase):
    CLOSE = 1_800_000

    @classmethod
    def source(cls, *, drop_ws=False, late=False, wrong_kline=False,
               close_ms=None, id_prefix="", sequence_offset=0):
        c = cls.CLOSE if close_ms is None else close_ms
        trades = [
            ("pre", c - 120_100, 1, "Sell", "99", "1"),
            ("a", c - 119_000, 2, "Buy", "100", "1"),
            ("b", c - 118_000, 3, "Sell", "99", "1"),
            ("c", c - 59_000, 4, "Buy", "100", "2"),
            ("d", c - 58_000, 5, "Buy", "102", "2"),
            ("post", c + 100, 6, "Sell", "102", "1"),
        ]
        prints = tuple(
            ObservedPrint(
                id_prefix + tid, ts, seq + sequence_offset, side, Decimal(px), Decimal(size),
                c + 20_000 if late and tid == "d" else ts + 50,
            )
            for tid, ts, seq, side, px, size in trades[1:5]
            if not (drop_ws and tid == "c")
        )
        observation = {
            "symbol": "BTCUSDT", "generation": 3, "observed_frames": 4,
            "invalid_frames": 0, "order_authority": False,
            "continuity": "UNPROVEN", "gap_or_truncation": True,
            "prints": prints,
        }
        recent = {
            "retCode": 0, "time": c + 5,
            "result": {"category": "linear", "list": [
                {"execId": id_prefix + tid, "symbol": "BTCUSDT", "time": str(ts),
                 "seq": str(seq + sequence_offset), "side": side, "price": px, "size": size}
                for tid, ts, seq, side, px, size in trades
            ]},
        }
        def kline(start, o, h, l, cl, vol, turnover):
            return {
                "retCode": 0, "time": c + 5,
                "result": {"category": "linear", "symbol": "BTCUSDT",
                           "list": [[str(start), o, h, l, cl, vol, turnover]]},
            }
        previous = kline(c - 120_000, "100", "100", "99", "99", "2", "199")
        current = kline(c - 60_000, "100", "102", "100", "102",
                        "3" if wrong_kline else "4", "404")
        return observation, recent, previous, current

    @classmethod
    def fading_source(cls):
        """Complete Bybit-like facts but NO qualifying entry acceleration."""
        from dataclasses import replace

        observed, recent, previous, current = cls.source()
        observed["prints"] = tuple(
            replace(item, price=Decimal("100")) if item.trade_id == "d"
            else item for item in observed["prints"]
        )
        for row in recent["result"]["list"]:
            if row["execId"] == "d":
                row["price"] = "100"
        current["result"]["list"][0][1:7] = [
            "100", "100", "100", "100", "4", "400",
        ]
        return observed, recent, previous, current

    def test_source_only_certifies_facts_without_inventing_entry_signal(self):
        source = self.fading_source()
        self.assertIsNone(certified_snapshot(
            *source, closed_at_ms=self.CLOSE,
            decision_ms=self.CLOSE + 10,
        ))
        facts = certified_snapshot(
            *source, closed_at_ms=self.CLOSE,
            decision_ms=self.CLOSE + 10, source_only=True,
        )
        self.assertIsNotNone(facts)
        self.assertEqual(facts["flow_observation"]["direction"], None)
        self.assertFalse(
            facts["flow_observation"]["transition"].buy_wave_accelerating
        )
        self.assertEqual(facts["flow_source"]["print_count"], 4)
        self.assertTrue(facts["flow_source"]["source_complete"])
        self.assertEqual(len(facts["flow_source"]["print_facts_sha256"]), 64)
        self.assertFalse(is_robot_executable_signal(facts, timeframe="1"))
        # Missing source parity remains forbidden even for mere observations.
        bad = list(self.fading_source())
        bad[0]["prints"] = bad[0]["prints"][:-1]
        self.assertIsNone(certified_snapshot(
            *bad, closed_at_ms=self.CLOSE,
            decision_ms=self.CLOSE + 10, source_only=True,
        ))

    def test_two_certified_minutes_are_readonly_pattern_flow_evidence(self):
        item = certified_snapshot(
            *self.source(), closed_at_ms=self.CLOSE,
            decision_ms=self.CLOSE + 10,
        )
        self.assertIsNotNone(item)
        self.assertEqual(item["flow_observation"]["direction"], "LONG")
        self.assertEqual(item["flow_observation"]["known_at_ms"], self.CLOSE + 10)
        self.assertEqual(item["flow_source"]["scope"], "TWO_CLOSED_M1")
        self.assertEqual(item["flow_source"]["print_count"], 4)
        self.assertNotIn("pattern", item)
        self.assertNotIn("robot_handoff_ready", item)
        self.assertNotIn("candidate_id", item)
        self.assertFalse(is_robot_executable_signal(item, timeframe="1"))

    def test_600_prints_pass_whole_pattern_source_contract_without_lookahead(self):
        """Three-source truth at 600 trades, then same-candidate overlay binding."""
        from terminal.market_data.impulse_observation import PublicTradeObservation
        from tests.test_public_trade_impulse_observation import (
            frame, trade, recent_record, recent_response, closed_m1_response,
        )
        from robot_entry_flow_evidence import (
            CandidateBoundFlowEvidence, ExistingPatternEntryScope,
            match_existing_pattern_flow,
        )
        source = PublicTradeObservation("BTCUSDT")
        source.enable_certification_buffer()
        previous = [
            trade(f"p-{i}", 120_000 + i * 200,
                  "Buy" if i % 2 == 0 else "Sell", "100", "1",
                  sequence=i + 100)
            for i in range(300)
        ]
        current = [
            trade(f"c-{i}", 180_000 + i * 200, "Buy",
                  "100" if i == 0 else "102", "1", sequence=i + 400)
            for i in range(300)
        ]
        all_trades = (
            trade("before", 119_999, "Sell", "100", "1", sequence=90),
            *previous, *current,
            trade("after", 240_000, "Sell", "102", "1", sequence=700),
        )
        for start in range(0, len(all_trades), 90):
            self.assertTrue(source.observe(
                frame(*all_trades[start:start+90]),
                received_at_ms=241_000,
            ))
        rest = recent_response(*(recent_record(p) for p in reversed(all_trades)))
        rest["time"] = 241_000
        old_kline = closed_m1_response(
            start=120_000, open_px="100", high="100", low="100",
            close="100", volume="300", turnover="30000",
            server_time=241_000,
        )
        new_kline = closed_m1_response(
            start=180_000, open_px="100", high="102", low="100",
            close="102", volume="300", turnover="30598",
            server_time=241_000,
        )
        kwargs = {"closed_at_ms": 240_000, "decision_ms": 242_000}
        result = certified_snapshot(
            source.snapshot(), rest, old_kline, new_kline, **kwargs,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["flow_observation"]["direction"], "LONG")
        self.assertEqual(result["flow_source"]["print_count"], 600)
        self.assertEqual(len(result["flow_source"]["print_facts_sha256"]), 64)
        self.assertTrue(
            result["flow_observation"]["transition"].buy_wave_accelerating,
        )
        src = result["flow_source"]
        receipt = CandidateBoundFlowEvidence(
            candidate_id="wedge-exact-1", symbol="BTCUSDT",
            direction=result["flow_observation"]["direction"],
            state_revision=7, source_kind=src["kind"],
            closed_at_ms=src["closed_at_ms"], decision_ms=src["decision_ms"],
            print_facts_sha256=src["print_facts_sha256"],
            source_complete=src["source_complete"],
            receipt_cutoff_proven=src["receipt_cutoff_proven"],
            transport_generation_proven=src["transport_generation_proven"],
            transition=result["flow_observation"]["transition"],
        )
        scope = ExistingPatternEntryScope(
            "wedge-exact-1", "BTCUSDT", "Falling Wedge", "LONG",
            7, "APPROVED", "RETEST_DETECTED",
        )
        self.assertTrue(match_existing_pattern_flow(
            scope, receipt, now_ms=242_000,
        ))
        # No stale/foreign revision may authorize the original order.
        other = ExistingPatternEntryScope(
            "wedge-exact-1", "BTCUSDT", "Falling Wedge", "LONG",
            8, "APPROVED", "RETEST_DETECTED",
        )
        self.assertFalse(match_existing_pattern_flow(
            other, receipt, now_ms=242_000,
        ))
        # Removal of one real REST execution invalidates both the source
        # certificate and any derived entry-timing evidence.
        incomplete = dict(rest, result={
            "category": "linear",
            "list": [row for row in rest["result"]["list"]
                     if row["execId"] != "c-25"],
        })
        self.assertIsNone(certified_snapshot(
            source.snapshot(), incomplete, old_kline, new_kline, **kwargs,
        ))

    def test_reconnect_requires_two_fresh_minutes_before_certifying(self):
        """A corrupt old epoch cannot poison a new complete, causal tape."""
        from terminal.market_data.impulse_observation import PublicTradeObservation
        from tests.test_public_trade_impulse_observation import frame, trade

        source = PublicTradeObservation("BTCUSDT")
        source.enable_certification_buffer()

        def feed(item):
            self.assertTrue(source.observe(
                frame(trade(
                    item.trade_id, item.timestamp_ms, item.side,
                    str(item.price), str(item.quantity), sequence=item.sequence,
                )), received_at_ms=item.received_at_ms,
            ))

        old, recent, previous, current = self.source()
        # The first minute belongs exclusively to the old source generation.
        for item in old["prints"][:2]:
            feed(item)
        self.assertFalse(source.observe(frame(trade(
            "malformed", self.CLOSE - 117_000, side="UNKNOWN",
        )), received_at_ms=self.CLOSE - 116_950))
        old_generation = source.snapshot()["generation"]
        self.assertEqual(source.snapshot()["invalid_frames"], 1)
        source.mark_gap()

        # Independent REST and candle facts cannot bridge the missing WS
        # minute across a reconnect; only post-reconnect observations count.
        for item in old["prints"][2:]:
            feed(item)
        recent["time"] = self.CLOSE + 105
        self.assertIsNone(certified_snapshot(
            source.snapshot(), recent, previous, current,
            closed_at_ms=self.CLOSE, decision_ms=self.CLOSE + 110,
        ))

        # Collect a wholly new two-minute window with different IDs/times,
        # without resetting again or copying the discarded executions.
        next_close = self.CLOSE + 120_000
        fresh, recent, previous, current = self.source(
            close_ms=next_close, id_prefix="fresh-", sequence_offset=10,
        )
        recent["time"] = next_close + 105
        for item in fresh["prints"]:
            feed(item)
        result = certified_snapshot(
            source.snapshot(), recent, previous, current,
            closed_at_ms=next_close, decision_ms=next_close + 110,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["flow_source"]["generation"], old_generation + 1)
        self.assertTrue(result["flow_source"]["source_complete"])
        self.assertEqual(result["flow_source"]["print_count"], 4)
        self.assertEqual(result["flow_observation"]["direction"], "LONG")
        self.assertFalse(is_robot_executable_signal(result, timeframe="1"))

    def test_receive_before_exchange_event_cannot_certify_source(self):
        """Full REST/candle parity cannot rescue impossible receipt causality."""
        from dataclasses import replace

        observed, recent, previous, current = self.source()
        observed["prints"] = tuple(
            replace(item, received_at_ms=item.timestamp_ms - 1)
            if item.trade_id == "d" else item
            for item in observed["prints"]
        )
        self.assertIsNone(certified_snapshot(
            observed, recent, previous, current,
            closed_at_ms=self.CLOSE, decision_ms=self.CLOSE + 10,
        ))

    def test_partial_missing_late_or_mismatched_source_stays_unknown(self):
        for fault in ("drop_ws", "late", "wrong_kline"):
            with self.subTest(fault=fault):
                result = certified_snapshot(
                    *self.source(**{fault: True}),
                    closed_at_ms=self.CLOSE, decision_ms=self.CLOSE + 10,
                )
                self.assertIsNone(result)
        self.assertIsNone(certified_snapshot(
            *self.source(), closed_at_ms=self.CLOSE,
            decision_ms=self.CLOSE + 60_001,
        ))

    def test_old_standalone_impulse_pattern_not_executable_or_admissible(self):
        snapshot = {
            "pattern": "IMPULSE_FLOW", "symbol": "BTCUSDT",
            "robot_handoff_ready": True, "scanner_observational_only": False,
        }
        self.assertFalse(is_robot_executable_signal(snapshot, timeframe="1"))
        self.assertEqual(
            scanner_candidate_admission_error({
                "status": "AVAILABLE", "symbol": "BTCUSDT",
                "timeframe": "1", "signal_snapshot": snapshot,
            }),
            "Scanner candidate pattern is not supported by Robot",
        )



class NativeEntryPassPriorityTests(unittest.TestCase):
    def test_native_box_window_reaches_callback_before_legacy_rest(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver
        from tests.test_sustained_absorption import L200WindowTests

        record, detached, _, recent, window, now = L200WindowTests().recent_fixture()
        self.assertTrue(2000 <= now % 60000 <= 45000)
        ctx = SimpleNamespace(symbol=record.symbol.value)
        # A second existing candidate really has both closed-M1 windows,
        # so the old legacy-first scheduler would consume the REST pass.
        closed = now // 60000 * 60000
        tape, legacy_recent, previous, current = PatternFlowSourceTests.source(close_ms=closed)
        tape["symbol"] = "ETHUSDT"
        for row in legacy_recent["result"]["list"]:
            row["symbol"] = "ETHUSDT"
        for payload in (legacy_recent, previous, current):
            payload["time"] = now - 100
        for payload in (previous, current):
            payload["result"]["symbol"] = "ETHUSDT"
        self.assertIsNotNone(certified_snapshot(
            tape, legacy_recent, previous, current, closed_at_ms=closed, decision_ms=now))
        legacy = SimpleNamespace(
            candidate_id="legacy-ready", state_revision=1,
            symbol=SimpleNamespace(value="ETHUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "Falling Wedge"},
            robot_state={"phase": "RETEST_DETECTED", "direction": "LONG"},
        )
        legacy_ctx = SimpleNamespace(
            symbol="ETHUSDT", trades_subscription_state="SUBSCRIBED",
            trade_bootstrap_complete=True,
            impulse_observation=SimpleNamespace(snapshot=lambda: tape),
        )
        legacy_contexts = Mock(return_value=(legacy_ctx,))
        hub = SimpleNamespace(
            list_contexts=legacy_contexts,
            private_passive_wedge_snapshot=lambda context: detached,
        )
        rest = Mock()
        rest.verify = True
        def respond(url, *, params, **kwargs):
            if params["symbol"] == record.symbol.value:
                self.assertTrue(url.endswith("/recent-trade"))
                payload = recent
            elif url.endswith("/recent-trade"):
                payload = legacy_recent
            else:
                payload = previous if params["start"] == closed - 120000 else current
            return SimpleNamespace(
                status_code=200, raise_for_status=lambda: None, json=lambda: payload)
        rest.get.side_effect = respond
        observer = PatternFlowObserver(
            hub, rest, Path("unused"), clock_ms=lambda: now,
            get_candidates=lambda: (legacy, record), box_capture_path=Path("unused-box.json"),
        )
        callback = Mock(return_value=False)
        observer.bind_box_entry_callback(callback)
        try:
            with patch.object(observer, "_sync_flow_probe", return_value=(record, 2, ctx)), patch(
                    "terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                    return_value=((record, 2),)):
                observer.once(include_recent=True)
                callback.assert_called_once_with(record, 2)
                self.assertEqual(rest.get.call_count, 1)
                self.assertTrue(rest.get.call_args.args[0].endswith("/recent-trade"))
                legacy_contexts.assert_not_called()
                receipt = observer.get_box_recent(record)
                self.assertIsNotNone(receipt)
                self.assertEqual(receipt.end_ms, window[1])
                self.assertFalse(receipt.trading_authorized)

                # If no native REST request is possible, preserve legacy
                # opportunity instead of turning source absence into a veto.
                observer._last_recent_request_ms = None
                callback.reset_mock()
                rest.get.reset_mock()
                with patch.object(observer, "recent_once", return_value=False) as no_native:
                    self.assertEqual(observer.once(include_recent=True), 1)
                no_native.assert_called_once_with()
                legacy_contexts.assert_called_once_with()
                self.assertEqual(rest.get.call_count, 3)
                self.assertTrue(all(call.kwargs["params"]["symbol"] == "ETHUSDT"
                                    for call in rest.get.call_args_list))
                callback.assert_not_called()
        finally:
            observer.close()

    def test_open_wedge_management_and_native_entry_share_consecutive_passes(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver
        from terminal.market_data.passive_box_replay import join_box_recent_prints
        from tests.test_sustained_absorption import L200WindowTests

        fixture = L200WindowTests()
        first = fixture.recent_fixture(day_offset=-8000)
        second = fixture.recent_fixture()
        record, detached, cursor, recent, window, now = first
        self.assertIsNotNone(join_box_recent_prints(
            record, detached, cursor, recent, window=window, decision_ms=now))
        closed = now // 60000 * 60000
        self.assertTrue(2000 <= now - closed <= 37000)
        self.assertEqual(second[-1], now + 8000)
        tape, legacy_recent, previous, current = PatternFlowSourceTests.fading_source()
        self.assertEqual(closed, PatternFlowSourceTests.CLOSE)
        tape["symbol"] = "ETHUSDT"
        for row in legacy_recent["result"]["list"]:
            row["symbol"] = "ETHUSDT"
        for payload in (legacy_recent, previous, current):
            payload["time"] = now - 100
        for payload in (previous, current):
            payload["result"]["symbol"] = "ETHUSDT"
        self.assertIsNone(certified_snapshot(
            tape, legacy_recent, previous, current, closed_at_ms=closed, decision_ms=now))
        self.assertIsNotNone(certified_snapshot(
            tape, legacy_recent, previous, current, closed_at_ms=closed, decision_ms=now,
            source_only=True))
        opened = SimpleNamespace(candidate_id="open-wedge", state_revision=3,
            symbol=SimpleNamespace(value="ETHUSDT"), status="OPEN",
            signal_snapshot={"pattern": "Falling Wedge"},
            robot_state={"phase": "OPEN", "pattern": "Falling Wedge", "direction": "LONG"})
        context = SimpleNamespace(symbol="ETHUSDT", trades_subscription_state="SUBSCRIBED",
            trade_bootstrap_complete=True, impulse_observation=SimpleNamespace(snapshot=lambda: tape))
        active, clock = [first], [now]
        native_ctx = SimpleNamespace(symbol=record.symbol.value)
        hub = SimpleNamespace(list_contexts=lambda: (context,),
            private_passive_wedge_snapshot=lambda _: active[0][1])
        rest = Mock()
        rest.verify = True
        def respond(url, *, params, **kwargs):
            if params["symbol"] == record.symbol.value:
                self.assertTrue(url.endswith("/recent-trade"))
                payload = active[0][3]
            elif url.endswith("/recent-trade"):
                payload = legacy_recent
            else:
                payload = previous if params["start"] == closed - 120000 else current
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: payload)
        rest.get.side_effect = respond
        observer = PatternFlowObserver(hub, rest, Path("unused"), clock_ms=lambda: clock[0],
            get_candidates=lambda: (active[0][0], opened), box_capture_path=Path("unused-box.json"))
        callback = Mock(return_value=False)
        observer.bind_box_entry_callback(callback)
        try:
            with patch.object(observer, "_sync_flow_probe", side_effect=lambda _: (active[0][0], 2, native_ctx)), patch(
                    "terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                    side_effect=lambda *a, **k: ((active[0][0], 2),)):
                self.assertEqual(observer.once(include_recent=True), 1)
                callback.assert_not_called()
                self.assertEqual(rest.get.call_count, 3)
                self.assertTrue(all(call.kwargs["params"]["symbol"] == "ETHUSDT"
                                    for call in rest.get.call_args_list))
                receipt = observer.get(opened)
                self.assertIsNotNone(receipt)
                self.assertTrue(receipt.source_complete)
                self.assertEqual(receipt.direction, "LONG")
                self.assertEqual(receipt.state_revision, opened.state_revision)
                self.assertEqual(receipt.closed_at_ms, closed)
                self.assertFalse(receipt.transition.buy_wave_accelerating)
                # A new exact native window/host eight seconds later must not
                # lose its REST opportunity to the already attempted OPEN host.
                active[0] = second
                second[0].candidate_id = "next-native-box"
                clock[0] = second[-1]
                rest.get.reset_mock()
                self.assertEqual(observer.once(include_recent=True), 0)
                callback.assert_called_once_with(second[0], 2)
                rest.get.assert_called_once()
                self.assertTrue(rest.get.call_args.args[0].endswith("/recent-trade"))
                self.assertEqual(rest.get.call_args.kwargs["params"]["symbol"], record.symbol.value)
                self.assertIsNotNone(observer.get_box_recent(second[0]))
                self.assertIs(observer.get(opened), receipt)
                tape["generation"] += 1
                self.assertIsNone(observer.get(opened))
                tape["generation"] -= 1
                clock[0] = closed + 120001
                self.assertIsNone(observer.get(opened))
        finally:
            observer.close()

    def test_failed_native_rest_still_consumes_one_pass_budget(self):
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver
        from tests.test_sustained_absorption import L200WindowTests

        record, detached, _, _, _, now = L200WindowTests().recent_fixture()
        ctx = SimpleNamespace(symbol=record.symbol.value)
        legacy_contexts = Mock(return_value=())
        hub = SimpleNamespace(list_contexts=legacy_contexts,
                              private_passive_wedge_snapshot=lambda _: detached)
        rest = Mock()
        rest.verify = True
        rest.get.side_effect = TimeoutError("native request failed")
        observer = PatternFlowObserver(
            hub, rest, Path("unused"), clock_ms=lambda: now,
            get_candidates=lambda: (record,), box_capture_path=Path("unused-box.json"))
        callback = Mock(return_value=False)
        observer.bind_box_entry_callback(callback)
        try:
            with patch.object(observer, "_sync_flow_probe", return_value=(record, 2, ctx)), patch(
                    "terminal.market_data.pattern_flow_observer.read_box_capture_hosts",
                    return_value=((record, 2),)):
                observer.once(include_recent=True)
            rest.get.assert_called_once()
            legacy_contexts.assert_not_called()
            callback.assert_not_called()
            self.assertIsNone(observer.get_box_recent(record))
        finally:
            observer.close()


if __name__ == "__main__":
    unittest.main()
