"""Native Box Scanner -> Robot -> one SIMULATION exchange -> net PnL."""
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest.mock import patch

from geometry.ikigai_box import IkigaiBoxFormation
from research.historical_market_replay import Candle
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.box_backtest import (
    BoxBacktestResult, HistoricalBoxAdmission, _campaign_reports, _count_take_exits, run_verified_box_chunks,
)
from research.simulator_v2.virtual_account import VirtualAccount, VirtualFill
from research.simulator_v2.box_visual_replay import BoxVisualReplay
from research.simulator_v2.cache import _checksum, _rows
from research.simulator_v2.causal_ingress import CausalIngress
from research.simulator_v2.causal_timeline import MarketEvent
from research.simulator_v2.history import HistoryChunk
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.box_historical_market import (
    HistoricalBoxMarketWindow, HistoricalBoxMinute,
)
from research.simulator_v2.robot_sandbox import (
    ConnectedSimulationRobot, SimulationExecutionNotConnected,
)
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.simulation_flow_driver import SimulationFlowDriver
from terminal.application.robot_protection_coverage import robot_protection_coverage_roles
from terminal.domain.models import OrderSide, Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore
from tests.test_box_plan_persistence import snapshot


def candle(index, *, op="100", high="101", low="99", close="100"):
    return Candle(
        start_ms=index * 60_000, interval_ms=60_000,
        open=D(op), high=D(high), low=D(low), close=D(close), volume=D("1"),
    )


def formation():
    return IkigaiBoxFormation(
        direction="LONG", impulse_start_index=1, impulse_end_index=2,
        box_start_index=3, box_end_index=7, second_start_index=8,
        as_of_index=31, anchor_start_index=1, anchor_end_index=2,
        anchor_start_price=112.94498381877023, anchor_end_price=100.,
        box_low=100., box_high=108., second_extreme=91.,
        fibonacci_1_0=100., fibonacci_1_618=92.,
        fibonacci_2_618=79.05501618122977,
    )


def terms():
    return BoxSimulationRiskTerms(
        tick_size=D("0.01"), working_quantity=D("8"),
        quantity_step=D("1"), minimum_quantity=D("1"),
        maximum_notional_usdt=D("1000"), maximum_loss_usdt=D("300"),
        entry_fee_rate=D("0.0002"), exit_fee_rate=D("0.0006"),
        adverse_stop_slippage_per_unit=D("0"),
        additional_cost_allowance_usdt=D("0"),
    )


class NativeBoxSimulationLifecycleTests(unittest.TestCase):
    def test_execution_model_matches_report_scenario(self):
        cases = (
            ("NATIVE_BOX_HISTORICAL_L2_EXECUTION_SIMULATION",
             "SIMULATION_HISTORICAL_L2_EXECUTION_NOT_REAL_BYBIT_FILLS"),
            ("NATIVE_BOX_PASSIVE_OBSERVATION_SIMULATION",
             "SIMULATION_PASSIVE_OBSERVATION_NO_EXECUTIONS"),
            ("ORIGINAL_IKIGAI_BOX_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION",
             "SIMULATION_OHLC_ONE_BOX_FILL_PER_CLOSED_M1_STOP_FIRST_NOT_REAL_BYBIT_FILLS"),
        )
        for scenario, expected in cases:
            with self.subTest(scenario=scenario):
                report = SimpleNamespace(
                    scenario_type=scenario,
                    to_payload=lambda: {"scenario_type": scenario},
                )
                result = BoxBacktestResult(
                    report=report, requested_start_ms=0,
                    requested_end_inclusive_ms=0, scanner_box_observations=0,
                    admitted_box_candidates=0, entry_fills=0,
                    stop_exits=0, take_exits=0,
                )
                self.assertEqual(result.to_payload()["execution_model"], expected)

    def test_take_report_counts_legacy_and_historical_receipts_once(self):
        roles = {"entry": "ENTRY", "exit": "EXIT"}
        events = tuple(SimpleNamespace(kind=kind, order_id=order_id) for kind, order_id in (
            ("FILLED", "entry"), ("TAKE_FILLED", "entry"),
            ("FILLED", "exit"), ("STOP_FILLED", "entry"),
            ("TAKE_FILLED", "foreign"),
        ))
        self.assertEqual(_count_take_exits(events, roles), 2)

    def test_trade_wakeup_reopens_only_proven_causal_cut(self):
        now = [10_000]
        published, observed, passes = [], [], []
        driver = object.__new__(SimulationFlowDriver)
        driver.ingress = SimpleNamespace(
            clock_ms=lambda: now[0], publish=published.append,
        )
        driver.rest = SimpleNamespace(observe=observed.append, requests=[])
        driver.notifications = []
        driver.owner_outcomes = []
        driver.observer = SimpleNamespace(
            _last_recent_request_ms=None,
            _native_stage_counts={},
            once=lambda *, include_recent: (
                passes.append((now[0], include_recent)) or 0
            ),
        )
        driver._next_pass = None
        driver._last_pass_ms = None
        driver._trade_wakeup = False

        self.assertIsNotNone(driver.decide())
        now[0] = 10_500
        driver.ingest(SimpleNamespace(channel="L2"))
        self.assertIsNone(driver.decide())

        now[0] = 11_000
        driver.ingest(SimpleNamespace(channel="TRADE"))
        self.assertIsNotNone(driver.decide())

        now[0] = 12_000
        driver.observer._last_recent_request_ms = 11_999
        driver.ingest(SimpleNamespace(channel="TRADE"))
        self.assertIsNone(driver.decide())

        now[0] = 19_000
        self.assertIsNotNone(driver.decide())
        self.assertEqual(passes, [(10_000, True), (11_000, True), (19_000, True)])
        self.assertEqual(
            [event.channel for event in published], ["L2", "TRADE", "TRADE"],
        )
        self.assertEqual(observed, published)

    def test_campaign_accounting_uses_native_account_deltas(self):
        account = VirtualAccount(
            simulation_run_id="box_accounting", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )

        def mark(t, price):
            return account.snapshot(as_of_ms=t, mark_price=D(price))

        def fill(t, side, price, fee):
            account.append(VirtualFill(
                simulation_run_id="box_accounting", symbol="BTCUSDT",
                fill_id=f"fill_{t}", virtual_time_ms=t, side=side,
                quantity=D("1"), price=D(price), fee=D(fee),
            ))

        first = mark(0, "100")
        fill(1, "BUY", "100", ".06")
        fill(2, "SELL", "90", ".054")
        second = mark(3, "100")
        fill(4, "SELL", "100", ".06")
        fill(5, "BUY", "90", ".054")
        empty = mark(6, "100")
        last = mark(7, "100")
        fill(8, "BUY", "100", ".06")
        final = mark(9, "102")
        rows = _campaign_reports(
            [("first", first), ("second", second),
             ("empty", empty), ("last", last)], final,
        )
        self.assertEqual([r["source_candidate_id"] for r in rows],
                         ["first", "second", "empty", "last"])
        self.assertEqual([r["position_status"] for r in rows],
                         ["FLAT", "FLAT", "NO_EXECUTIONS", "OPEN_AT_END"])
        self.assertEqual([r["virtual_fills"] for r in rows], [2, 2, 0, 1])
        self.assertEqual([D(r["total_net_pnl"]) for r in rows],
                         [D("-10.114"), D("9.886"), D("0"), D("1.94")])
        self.assertEqual(sum(D(r["fees"]) for r in rows), final.fees)
        self.assertEqual(sum(D(r["realized_net_pnl"]) for r in rows),
                         final.realized_net_pnl)
        self.assertEqual(sum(D(r["total_net_pnl"]) for r in rows),
                         final.total_net_pnl)
        self.assertEqual(sum(r["virtual_fills"] for r in rows), final.applied_fills)
        with self.assertRaises(ValueError):
            _campaign_reports([("bad", second)], final)
        with self.assertRaises(ValueError):
            _campaign_reports([], final)

    def test_simulation_box_account_requires_explicit_private_store_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore.open(Path(directory) / "ordinary.sqlite3")
            try:
                with self.assertRaisesRegex(ValueError, "isolated SIMULATION"):
                    store.save_box_plan_only_for_account(
                        snapshot=snapshot(),
                        trading_account_id=TradingAccountId("simulation:forbidden"),
                        created_at_ms=3001,
                    )
            finally:
                store.close()

    def _detected_session(self, run_id, *, last_candle=None):
        session = VirtualReplaySession(
            simulation_run_id=run_id, symbol="BTCUSDT",
            initial_balance=D("1000"),
            taker_fee_rate=D("0.0006"), maker_fee_rate=D("0.0002"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            for index in range(31):
                session.step(candle(index))
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=formation()):
            session.step(last_candle if last_candle is not None else candle(31))
        return session

    def test_closed_historical_box_auto_uses_every_scanner_signal_no_forced_admission(self):
        session = self._detected_session("historical_auto_all_signals")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.arm_historical_paper_auto()
            decisions = robot.observe_closed_box_paper_auto()
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0], (
                observation.formation_id, "WAIT", "PROTECTION_HEALTH_UNKNOWN",
            ))
            source = robot._store.get_robot_candidate(robot.current_candidate_id)
            self.assertEqual(source.status, "BOX_PLAN_ONLY")
            self.assertEqual(
                source.signal_snapshot["decision_time_ms"],
                observation.available_at_ms - 60_000,
            )
            self.assertEqual(robot.observe_closed_box_paper_auto(), decisions)
            self.assertEqual(robot._store.count_robot_auto_decisions(robot.account_id), 1)
            self.assertEqual(
                [c for c in robot._store.load_robot_candidates(robot.account_id)
                 if c.status in ("APPROVED", "OPEN")], [],
            )
            self.assertEqual(session.account.fills, ())
            self.assertFalse(session.exchange.events)

    def test_quote_owner_receives_l2_before_native_paper_auto_arrival(self):
        from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay

        session = VirtualReplaySession(
            simulation_run_id="causal_pre_admission", symbol="BTCUSDT",
            initial_balance=D("1000"), execution_mode="HISTORICAL_L2",
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            for index in range(31):
                session.step(candle(index))
        close = 32 * 60_000
        session.exchange.enable_account_quote_protection()

        def book(stamp, uid):
            return MarketEvent(stamp * 10, "L2", {
                "topic": "orderbook.200.BTCUSDT",
                "type": "snapshot" if uid == 1 else "delta",
                "ts": stamp, "cts": stamp - 1,
                "data": {"s": "BTCUSDT", "u": uid, "seq": uid,
                         "b": [["99", "5"]], "a": [["100", "7"]]},
            })

        replay = HistoricalExecutionFlowReplay(
            (book(close - 2, 1), book(close - 1, 2), book(close + 1, 3)),
            end_ms=close + 2,
        )
        with ConnectedSimulationRobot(session, tick_size=D("0.01"), terms=terms()) as robot:
            robot.arm_historical_paper_auto()
            replay.begin_before_admission(robot)
            try:
                replay.advance_before(close)
                self.assertIsNone(robot.current_candidate_id)
                self.assertIsNone(replay.candidate_id)
                self.assertEqual(replay.decision_count, 0)
                self.assertEqual(robot.protection_ingress_recent(1)["recent_samples"], 2)
                self.assertEqual(robot.market_book("BTCUSDT").received_at_ms, close - 1)
                self.assertFalse(session.exchange.events)
                self.assertEqual(robot.robot_protection_coverage_roles(), {})

                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=formation()):
                    session.step(candle(31))
                decisions = robot.observe_closed_box_paper_auto()
                self.assertEqual(len(decisions), 1)
                self.assertEqual(decisions[0][1:], ("WAIT", "PROTECTION_HEALTH_UNKNOWN"))
                self.assertIsNotNone(robot.current_candidate_id)
                self.assertEqual(robot._store.get_robot_candidate(
                    robot.current_candidate_id).status, "BOX_PLAN_ONLY")
                replay.advance_before(close + 2)
                self.assertEqual(replay.candidate_id, robot.current_candidate_id)
                self.assertEqual(robot.protection_ingress_recent(1)["recent_samples"], 3)
                self.assertFalse(session.exchange.events)
                self.assertFalse(session.account.fills)
            finally:
                replay.close()

    def test_pinned_l2_owner_coverage_gates_isolated_auto_without_external_callback(self):
        import hashlib
        import json
        from research.simulator_v2.historical_orderbook import iter_pinned_orderbook_events
        from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay

        session = VirtualReplaySession(
            simulation_run_id="pinned_pre_admission", symbol="BTCUSDT",
            initial_balance=D("1000"), execution_mode="HISTORICAL_L2",
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            for index in range(31):
                session.step(candle(index))
        close = 32 * 60_000
        session.exchange.enable_account_quote_protection()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.data"
            frames = [
                {"topic": "orderbook.200.BTCUSDT",
                 "type": "snapshot" if uid == 1 else "delta",
                 "ts": stamp, "cts": stamp - 1,
                 "data": {"s": "BTCUSDT", "u": uid, "seq": uid,
                          "b": [["99", "5"]], "a": [["100", "7"]]}}
                for stamp, uid in ((close - 2, 1), (close - 1, 2))
            ]
            raw = ("\n".join(json.dumps(frame) for frame in frames) + "\n").encode()
            path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            replay = HistoricalExecutionFlowReplay(
                iter_pinned_orderbook_events(
                    path, symbol="BTCUSDT", depth=200, sha256=sha,
                    end_exclusive_ms=close,
                ), end_ms=close + 60_000,
            )
            with ConnectedSimulationRobot(session, tick_size=D("0.01"), terms=terms()) as robot:
                robot.arm_historical_paper_auto()
                self.assertIsNone(robot.historical_simulation_protection_health())
                self.assertFalse(robot._simulation_entry_coverage_ready("BTCUSDT"))
                replay.begin_before_admission(robot)
                try:
                    replay.advance_before(close - 1)
                    self.assertIsNone(robot.historical_simulation_protection_health())
                    replay.advance_before(close)
                    self.assertIs(robot.historical_simulation_protection_health(), True)
                    self.assertTrue(robot._simulation_entry_coverage_ready("BTCUSDT"))
                    self.assertFalse(robot._simulation_entry_coverage_ready("ETHUSDT"))

                    with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                               return_value=formation()):
                        session.step(candle(31))
                    observation = session.ikigai_scanner.observations[-1]
                    robot.prepare_candidate(observation, source_only=True)
                    decision = robot.decide_staged_box_paper_auto()
                    self.assertIsNotNone(decision)
                    # The other native Admission/risk checks remain authoritative.
                    self.assertNotEqual(decision.result.reason_code, "PROTECTION_HEALTH_UNKNOWN")
                    self.assertFalse(session.exchange.events)
                    self.assertFalse(session.account.fills)

                    with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                               return_value=None):
                        session.step(candle(32))
                    self.assertIs(robot.historical_simulation_protection_health(), False)
                    self.assertFalse(robot._simulation_entry_coverage_ready("BTCUSDT"))
                finally:
                    replay.close()

    def test_historical_l2_precedes_closed_scanner_m1_and_native_book_is_original(self):
        session = VirtualReplaySession(
            simulation_run_id="causal_native_book", symbol="BTCUSDT",
            initial_balance=D("1000"), execution_mode="HISTORICAL_L2",
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )
        session.step(candle(0))
        original = BookState(
            symbol="BTCUSDT", available_at_ms=60_096,
            engine_at_ms=60_094, update_id=1, sequence=1,
            bids=((D("99"), D("5")),),
            asks=((D("100"), D("7")),),
        )
        session.exchange.on_historical_book(original)
        session.step(candle(1))
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            observed = robot.market_book("BTCUSDT")
            self.assertEqual(observed.received_at_ms, original.available_at_ms)
            self.assertEqual(observed.bids[0].price.value, D("99"))
            self.assertEqual(observed.asks[0].price.value, D("100"))
            self.assertEqual(session.account.fills, ())
            self.assertEqual(session.exchange.events, ())

    def test_historical_auto_refuses_synthetic_protection_before_any_write(self):
        session = self._detected_session("historical_health_refusal")
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.arm_historical_paper_auto()
            before = robot._store.load_robot_candidates(robot.account_id)
            with self.assertRaisesRegex(
                SimulationExecutionNotConnected,
                "arbitrary callback refused",
            ):
                robot.observe_closed_box_paper_auto(
                    protection_healthy=lambda: True,
                )
            self.assertEqual(
                robot._store.load_robot_candidates(robot.account_id), before,
            )
            self.assertEqual(
                robot._store.count_robot_auto_decisions(robot.account_id), 0,
            )
            self.assertEqual(session.account.fills, ())
            self.assertEqual(session.exchange.events, ())
            self.assertEqual(session.exchange.robot_limits, ())

    def test_direct_historical_admission_rejects_synthetic_health_without_decision(self):
        session = self._detected_session("historical_direct_health_refusal")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.arm_historical_paper_auto()
            robot.prepare_candidate(observation, source_only=True)
            before = robot._store.load_robot_candidates(robot.account_id)
            with self.assertRaisesRegex(
                SimulationExecutionNotConnected,
                "arbitrary callback refused",
            ):
                robot.decide_staged_box_paper_auto(
                    protection_healthy=lambda: True,
                )
            self.assertEqual(
                robot._store.load_robot_candidates(robot.account_id), before,
            )
            self.assertEqual(
                robot._store.count_robot_auto_decisions(robot.account_id), 0,
            )
            self.assertFalse(session.exchange.events)
            self.assertFalse(session.account.fills)
            decision = robot.decide_staged_box_paper_auto()
            self.assertEqual(
                (decision.result.outcome, decision.result.reason_code),
                ("WAIT", "PROTECTION_HEALTH_UNKNOWN"),
            )

    def test_native_box_source_only_never_shortcuts_paper_auto(self):
        session = self._detected_session("box_source_only_auto")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.prepare_candidate(observation, source_only=True)
            source = robot._store.get_robot_candidate(robot.current_candidate_id)
            self.assertIsNotNone(source)
            self.assertEqual(source.status, "BOX_PLAN_ONLY")
            self.assertEqual(
                source.signal_snapshot["decision_time_ms"],
                observation.available_at_ms - 60_000,
            )
            self.assertEqual(
                [c for c in robot._store.load_robot_candidates(robot.account_id)
                 if c.status in ("APPROVED", "OPEN")], [],
            )
            self.assertEqual(session.account.fills, ())
            self.assertEqual(session.exchange.events, ())
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertEqual(session.exchange.robot_markets, ())
            self.assertIsNone(session.exchange.robot_stop)
            robot.arm_historical_paper_auto()
            with self.assertRaisesRegex(
                SimulationExecutionNotConnected, "MARKET preflight unavailable"
            ):
                robot.market_preflight(None, None)
            with self.assertRaisesRegex(
                SimulationExecutionNotConnected, "MARKET preflight unavailable"
            ):
                robot.submit_market(None, None)
            decision = robot.decide_staged_box_paper_auto()
            self.assertIsNotNone(decision)
            self.assertEqual(decision.result.outcome, "WAIT")
            self.assertEqual(decision.result.reason_code, "PROTECTION_HEALTH_UNKNOWN")
            self.assertIsNone(decision.candidate)
            self.assertEqual(robot._store.count_robot_auto_decisions(robot.account_id), 1)
            self.assertEqual(session.account.fills, ())
            with self.assertRaisesRegex(ValueError, "forced historical admission"):
                robot.prepare_candidate(
                    observation, source_only=True,
                    decision_time_ms=observation.available_at_ms,
                    approved_at_ms=observation.available_at_ms,
                )

    def test_historical_notice_reaches_canonical_owner_guard_without_mutation(self):
        session = self._detected_session("historical_owner_guard")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.prepare_candidate(observation)
            record = next(
                item for item in robot._store.load_robot_candidates(robot.account_id)
                if item.status == "APPROVED"
            )
            runtime = robot._store.get_robot_runtime_state(robot.account_id)
            before = robot._store.get_robot_candidate(record.candidate_id)
            ingress = CausalIngress("BTCUSDT")
            driver = robot.create_passive_flow_driver(ingress)
            event_ms = session.virtual_time_ms + 1
            ingress.publish(MarketEvent(
                event_ms * 10, "L2", {
                    "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
                    "ts": event_ms, "cts": event_ms - 1,
                    "data": {
                        "s": "BTCUSDT", "u": 1, "seq": 7,
                        "b": [["92.39", "10"]], "a": [["92.4", "11"]],
                    },
                },
            ))
            causal_book = robot.market_book("BTCUSDT")
            self.assertEqual(causal_book.received_at_ms, event_ms)
            self.assertEqual(causal_book.source_sequence, 7)
            self.assertEqual(causal_book.source_update_id, 1)
            self.assertEqual(causal_book.source_event_at_ms, event_ms)
            self.assertEqual(
                causal_book.source_matching_engine_cts_ms, event_ms - 1,
            )
            self.assertEqual(causal_book.asks[0].price.value, D("92.4"))
            try:
                self.assertFalse(driver._notify(record, runtime.version))
                self.assertEqual(driver.owner_outcomes, [False])
                self.assertEqual(driver.notifications, [((record, runtime.version), {})])
            finally:
                driver.close()

            self.assertEqual(
                robot._store.get_robot_candidate(record.candidate_id), before,
            )
            self.assertEqual(
                robot._store.load_box_order_ownership(robot.current_candidate_id), (),
            )
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertEqual(session.exchange.robot_markets, ())
            self.assertIsNone(session.exchange.robot_stop)

    def test_pinned_l2_and_admission_ports_are_atomic_and_causal(self):
        session = self._detected_session("pinned_market_ports")
        now_ms = session.virtual_time_ms
        state = BookState(
            symbol="BTCUSDT", available_at_ms=now_ms - 10,
            engine_at_ms=now_ms - 11, update_id=17, sequence=23,
            bids=((D("99.9"), D("12")), (D("99.8"), D("8"))),
            asks=((D("100.1"), D("7")), (D("100.2"), D("9"))),
        )
        window = HistoricalBoxMarketWindow(
            symbol="BTCUSDT", start_ms=now_ms - 60_000,
            end_ms=now_ms + 60_000, book_sha256="a" * 64,
            trade_sha256="b" * 64, depth=50, max_book_age_ms=100,
            minutes=(HistoricalBoxMinute(
                closed_at_ms=now_ms, prints=(), book=state,
            ),),
        )
        with self.assertRaisesRegex(ValueError, "must be supplied together"):
            ConnectedSimulationRobot(
                session, tick_size=D("0.01"), terms=terms(),
                historical_market=window,
            )

        decisions = []
        denied = SimpleNamespace(admitted=False, normalized_quantity=None)

        def preflight(request, identity):
            decisions.append((request, identity))
            return denied

        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
            historical_market=window,
            historical_admission_preflight=preflight,
        ) as robot:
            book = robot.market_book("BTCUSDT")
            self.assertEqual(book.received_at_ms, now_ms - 10)
            self.assertEqual(
                [(level.price.value, level.quantity.value) for level in book.bids],
                [(D("99.9"), D("12")), (D("99.8"), D("8"))],
            )
            self.assertEqual(
                [(level.price.value, level.quantity.value) for level in book.asks],
                [(D("100.1"), D("7")), (D("100.2"), D("9"))],
            )
            request, identity = object(), object()
            self.assertIs(robot.market_preflight(request, identity), denied)
            self.assertEqual(decisions, [(request, identity)])

    def test_native_market_order_side_translates_domain_enum_to_virtual_side(self):
        for side in (OrderSide.BUY, OrderSide.SELL):
            with self.subTest(side=side):
                session = self._detected_session("market_side_" + side.name.lower())
                with ConnectedSimulationRobot(
                    session, tick_size=D("0.01"), terms=terms(),
                ) as robot:
                    order_id = "market-" + side.name.lower()
                    request = SimpleNamespace(
                        side=side,
                        volume=SimpleNamespace(amount=D("100")),
                        sizing_reference_price=D("100"),
                        client_action_id=SimpleNamespace(value="market-test"),
                    )
                    identity = SimpleNamespace(
                        command_id=SimpleNamespace(value="market-command"),
                    )
                    # Identity lookup is exercised in the native lifecycle;
                    # isolate the actual command-to-virtual-exchange boundary.
                    with patch.object(robot, "_market_order_id", return_value=order_id):
                        robot.submit_market(request, identity)
                    pending, = session.exchange.robot_markets
                    self.assertEqual(pending.order_id, order_id)
                    self.assertEqual(pending.side, side.name)
                    self.assertEqual(pending.quantity, D("1"))
                    self.assertEqual(len(session.account.fills), 0)

    def test_p1_p4_take_fees_net_pnl_and_remaining_grid_semantics(self):
        session = self._detected_session("native_box_cycle")
        observation = session.ikigai_scanner.observations[-1]
        batches = []
        visual = BoxVisualReplay(
            run_id="native_box_cycle", symbol="BTCUSDT", start_ms=31 * 60_000,
            end_ms=45 * 60_000, on_events=batches.extend,
        )

        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            self.assertEqual(robot.robot_protection_coverage_roles(), {})
            preview = robot.admit(observation)
            self.assertEqual(robot.robot_protection_coverage_roles(), {"BTCUSDT": "ENTRY_PENDING"})
            visual.record_admitted_box(robot, observation)
            visual.record(session, robot, session.last_committed_minute)
            self.assertEqual(preview.plan.limit_prices,
                             tuple(map(D, ("94", "93.2", "92.4", "91.6"))))
            self.assertEqual(len(session.exchange.robot_limits), 4)

            # Closed OHLC cannot prove several venue fills' intra-bar order.
            # The exchange therefore commits one adverse layer per later M1;
            # every untouched P2..P4 remains GTC beside the paired TAKE.
            entry_minutes = (
                candle(32, op="100", high="100", low="93.5", close="94"),
                candle(33, op="94", high="94.5", low="93.19", close="93.5"),
                candle(34, op="93.5", high="94", low="92.39", close="92.8"),
                candle(35, op="92.5", high="93", low="91.59", close="92"),
            )
            first_stop = None
            for index, minute in enumerate(entry_minutes, start=1):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(minute)
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)
                if index == 1:
                    self.assertEqual(robot.robot_protection_coverage_roles(), {"BTCUSDT": "EXPOSURE"})
                    for other in ("paper", "simulation:other-run"):
                        self.assertEqual(robot_protection_coverage_roles(
                            robot._store, TradingAccountId(other),
                        ), {})
                    projected = session.exchange.robot_limits
                    self.assertEqual(sum(not item.reduce_only for item in projected), 3)
                    self.assertEqual(sum(item.reduce_only for item in projected), 1)
                    first_stop = session.exchange.robot_stop.stop_price
            self.assertEqual([fill.price for fill in session.account.fills],
                             list(preview.plan.limit_prices))
            self.assertEqual(len(session.exchange.robot_limits), 4)
            self.assertTrue(all(item.reduce_only for item in session.exchange.robot_limits))
            self.assertEqual(session.exchange.robot_stop.stop_price, first_stop)

            # Paired TAKEs follow the same conservative one-fill-per-M1 rule.
            # Native Robot finalizes only after the fourth actual exit receipt.
            for index in range(36, 40):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(candle(index, op="95", high="100", low="94", close="99"))
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)

            final = session.account.snapshot(
                as_of_ms=session.virtual_time_ms, mark_price=D("99"),
            )
            entry_notional = sum(
                price * D("2") for price in preview.plan.limit_prices
            )
            exit_notional = preview.plan.take_price * D("8")
            expected_fees = (entry_notional + exit_notional) * D("0.0002")
            expected_gross = sum(
                (preview.plan.take_price - price) * D("2")
                for price in preview.plan.limit_prices
            )
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_gross_pnl, expected_gross)
            self.assertEqual(final.fees, expected_fees)
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)

            self.assertEqual(robot.robot_protection_coverage_roles(), {})

            # A completed campaign releases the same native one-symbol owner;
            # the isolated ledger and exchange are reused for a later signal.
            next_formation = replace(
                formation(), impulse_start_index=9, impulse_end_index=10,
                box_start_index=11, box_end_index=15, second_start_index=16,
                as_of_index=40, anchor_start_index=9, anchor_end_index=10,
            )
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=next_formation):
                session.step(candle(40))
            next_observation = session.ikigai_scanner.observations[-1]
            robot.admit(next_observation)
            visual.record_admitted_box(robot, next_observation)
            self.assertEqual(len(session.exchange.robot_limits), 4)
            self.assertEqual(len(robot._source_candidate_ids), 2)
            visual.record(session, robot, session.last_committed_minute)
            # Second campaign: real virtual entry and protective STOP.
            for minute in (
                candle(41, op="100", high="100", low="93.5", close="94"),
                candle(42, op="94", high="95", low="90", close="91"),
            ):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(minute)
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)
            self.assertTrue(robot.can_admit)
            replay = visual.document(source_id="verified-test-source", expected_fills=10)
            self.assertEqual(batches, replay["events"])
            first, second = (
                f"SIMULATION:native_box_cycle:IKIGAI_BOX:{candidate_id}"
                for candidate_id in robot._source_candidate_ids
            )
            actions = [item for item in replay["events"] if item["kind"] != "CANDLE_CLOSED"]
            self.assertEqual({item["trade_id"] for item in actions}, {first, second})
            for trade_id, entries, exits, reason in ((first, 4, 4, "TAKE"), (second, 1, 1, "STOP")):
                campaign = [item for item in actions if item["trade_id"] == trade_id]
                accepted, = [item for item in campaign if item["kind"] == "BOX_ACCEPTED"]
                source = observation if trade_id == first else next_observation
                self.assertEqual(campaign[0], accepted)
                self.assertEqual(accepted["time_ms"], source.available_at_ms)
                self.assertEqual(accepted["box_geometry"]["formation_id"], source.formation_id)
                self.assertEqual(accepted["box_geometry"]["a_time_ms"], source.source_a_ms)
                self.assertEqual(accepted["box_geometry"]["b_time_ms"], source.source_b_ms)
                self.assertEqual(sum(item["kind"] == "ENTRY_SIGNAL" for item in campaign), 4)
                self.assertEqual(sum(item["kind"] == "ENTRY_FILLED" for item in campaign), entries)
                self.assertEqual([item["reason"] for item in campaign if item["kind"] == "EXIT_FILLED"],
                                 [reason] * exits)

    def test_stop_preempts_partially_filled_market_catchup_before_open(self):
        session = self._detected_session(
            "partial_catchup_stop",
            last_candle=candle(31, op="100", high="101", low="92", close="92.3"),
        )
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.admit(observation)
            for index in (32, 33):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(candle(index, op="92.3", high="92.5",
                                        low="92.2", close="92.3"))
                robot.after_committed_minute()

            self.assertEqual(len(robot._completed_market_ids), 2)
            self.assertEqual(len(session.exchange.robot_markets), 1)
            symbol = Symbol("BTCUSDT")
            self.assertIsNone(robot._store.get_open_robot_trade_for_symbol(
                robot.account_id, symbol,
            ))
            stop = session.exchange.robot_stop.stop_price
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(34, op="92.3", high="92.5",
                                    low=str(stop - D("0.1")), close=str(stop)))

            fill, = session.exchange.last_minute_fills
            with self.assertRaisesRegex(SimulationExecutionNotConnected,
                                        "partial catch-up STOP ownership unproven"):
                robot._apply_stop_fill(replace(fill, quantity=fill.quantity + D("1")))
            self.assertIsNone(robot._store.get_open_robot_trade_for_symbol(
                robot.account_id, symbol,
            ))
            robot.after_committed_minute()
            final = session.account.snapshot(as_of_ms=session.virtual_time_ms, mark_price=stop)
            expected_gross = (stop - D("92.3")) * D("4")
            expected_fees = (D("92.3") + stop) * D("4") * D("0.0006")
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(len(session.account.fills), 3)
            self.assertEqual(session.exchange.robot_markets, ())
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)
            trade, = robot._store.load_robot_trades_with_events_since(robot.account_id, 0)
            self.assertEqual(trade.exit_reason, "STOP")
            self.assertEqual(trade.entry_quantity, D("4"))
            self.assertEqual(trade.fees_costs_usdt, expected_fees)
            self.assertEqual(trade.entry_time_ms, 33 * 60_000)
            self.assertEqual(trade.exit_time_ms, 35 * 60_000)
            self.assertEqual(robot._store.get_paper_protection_obligation_for_trade(
                trade.trade_id,
            ).status, "RESOLVED")

    def test_first_fill_native_stop_fees_and_net_pnl(self):
        session = self._detected_session("native_box_stop")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.admit(observation)
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(32, op="100", high="100", low="93.5", close="94"))
            robot.after_committed_minute()
            frozen_stop = session.exchange.robot_stop.stop_price
            self.assertEqual(sum(not item.reduce_only for item in session.exchange.robot_limits), 3)

            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(33, op="94", high="95", low="90", close="91"))
            robot.after_committed_minute()

            final = session.account.snapshot(
                as_of_ms=session.virtual_time_ms, mark_price=D("91"),
            )
            expected_gross = (frozen_stop - D("94")) * D("2")
            expected_fees = (
                D("94") * D("2") * D("0.0002")
                + frozen_stop * D("2") * D("0.0006")
            )
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_gross_pnl, expected_gross)
            self.assertEqual(final.fees, expected_fees)
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)
            trade = robot._store.load_robot_trades_with_events_since(
                robot.account_id, 0,
            )[0]
            self.assertEqual(trade.exit_reason, "STOP")
            self.assertEqual(trade.fees_costs_usdt, expected_fees)

    def test_explicit_historical_admission_preserves_durable_times(self):
        session = self._detected_session("historical_box_times")
        observation = session.ikigai_scanner.observations[-1]
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            session.step(candle(32))
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            with self.assertRaisesRegex(ValueError, "stale Box"):
                robot.admit(observation)
            robot.admit(
                observation,
                decision_time_ms=31 * 60_000,
                approved_at_ms=32 * 60_000 + 30_000,
            )
            records = robot._store.load_robot_candidates(robot.account_id)
            source = next(item for item in records
                          if item.candidate_id == robot.current_candidate_id)
            admitted = next(item for item in records
                            if item.candidate_id != robot.current_candidate_id)
            self.assertEqual(source.signal_snapshot["decision_time_ms"],
                             31 * 60_000)
            self.assertEqual(admitted.approved_at_ms,
                             32 * 60_000 + 30_000)
            self.assertEqual(
                admitted.signal_snapshot["source_box_candidate_id"],
                source.candidate_id,
            )

    def test_verified_runner_delays_known_historical_admission(self):
        candles = [candle(index) for index in range(32)] + [
            candle(32, op="100", high="100", low="93.5", close="94"),
            candle(33),
            candle(34, op="100", high="100", low="93.5", close="94"),
            candle(35), candle(36), candle(37),
        ]
        chunk = HistoryChunk(
            symbol="BTCUSDT", start_ms=0, end_ms=38 * 60_000,
            source_id="historical-admission-source", candles=tuple(candles),
            sha256=_checksum(_rows(candles)),
        )
        session = VirtualReplaySession(
            simulation_run_id="historical_admission", symbol="BTCUSDT",
            initial_balance=D("1000"), maker_fee_rate=D("0.0002"),
            taker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )

        def detector(frame):
            if len(frame) == 32:
                return formation()
            if len(frame) == 37:
                return replace(
                    formation(), anchor_start_index=2, anchor_end_index=3,
                )
            return None

        pin = HistoricalBoxAdmission(
            formation_id="1m:LONG:60000:120000",
            decision_time_ms=31 * 60_000,
            approved_at_ms=32 * 60_000 + 30_000,
            admission_m1_ms=34 * 60_000,
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   side_effect=detector):
            result = run_verified_box_chunks(
                session, (chunk,), start_ms=0,
                end_inclusive_ms=37 * 60_000, terms=terms(),
                historical_admissions=(pin,),
            )
        campaign, = result.campaign_reports
        self.assertEqual(len(session.ikigai_scanner.observations), 2)
        self.assertEqual(result.scanner_box_observations, 1)
        self.assertEqual(result.admitted_box_candidates, 1)
        self.assertEqual(campaign["admitted_at_ms"], 34 * 60_000)
        self.assertEqual(result.entry_fills, 1)
        entry_fill, = [
            fill for fill in session.account.fills if fill.side == "BUY"
        ]
        self.assertEqual(entry_fill.virtual_time_ms, 35 * 60_000)
        self.assertEqual(entry_fill.quantity, D("2"))

    def test_verified_chunk_runner_uses_same_native_cycle(self):
        candles = [candle(index) for index in range(32)] + [
            candle(32, op="100", high="100", low="93.5", close="94"),
            candle(33, op="94", high="94.5", low="93.19", close="93.5"),
            candle(34, op="93.5", high="94", low="92.39", close="92.8"),
            candle(35, op="92.5", high="93", low="91.59", close="92"),
            *(candle(index, op="95", high="100", low="94", close="99")
              for index in range(36, 40)),
        ]
        chunk = HistoryChunk(
            symbol="BTCUSDT", start_ms=0, end_ms=40 * 60_000,
            source_id="verified-test-source", candles=tuple(candles),
            sha256=_checksum(_rows(candles)),
        )
        session = VirtualReplaySession(
            simulation_run_id="box_runner", symbol="BTCUSDT",
            initial_balance=D("1000"), maker_fee_rate=D("0.0002"),
            taker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )

        def detector(frame):
            return formation() if len(frame) == 32 else None

        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   side_effect=detector):
            visual = BoxVisualReplay(
                run_id="box_runner", symbol="BTCUSDT",
                start_ms=0, end_ms=40 * 60_000,
            )
            result = run_verified_box_chunks(
                session, (chunk,), start_ms=0,
                end_inclusive_ms=39 * 60_000, terms=terms(),
                visual_recorder=visual,
            )
        self.assertEqual(result.scanner_box_observations, 1)
        self.assertEqual(result.admitted_box_candidates, 1)
        self.assertEqual(result.entry_fills, 4)
        self.assertEqual(result.take_exits, 4)
        self.assertEqual(result.stop_exits, 0)
        self.assertEqual(result.report.virtual_fills, 8)
        self.assertEqual(result.report.final_position_quantity, D("0"))
        self.assertEqual(result.to_payload()["requested_minutes"], 40)
        campaign, = result.to_payload()["campaign_reports"]
        self.assertEqual(campaign["virtual_fills"], 8)
        self.assertEqual(campaign["position_status"], "FLAT")
        self.assertEqual(D(campaign["total_net_pnl"]), result.report.total_net_pnl)
        self.assertEqual(D(campaign["fees"]), result.report.total_fees)
        replay = result.replay_document
        self.assertEqual(replay["market_data_source"],
                         "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M")
        geometry, = [item for item in replay["events"] if item["kind"] == "BOX_ACCEPTED"]
        self.assertEqual(geometry["time_ms"], 32 * 60_000)
        self.assertEqual(geometry["trade_id"].split(":")[-1], campaign["source_candidate_id"])
        self.assertEqual(geometry["box_geometry"], {
            "formation_id": "1m:LONG:60000:120000",
            "timeframe": "1m", "a_time_ms": 60000, "b_time_ms": 120000,
            "a_price": formation().anchor_start_price,
            "b_price": formation().anchor_end_price,
            "f1": formation().fibonacci_1_0,
            "f1618": formation().fibonacci_1_618,
            "f2618": formation().fibonacci_2_618,
        })
        self.assertEqual({item["trade_id"] for item in replay["events"]
                          if item["kind"] != "CANDLE_CLOSED"}, {geometry["trade_id"]})
        self.assertEqual(sum(item["kind"] == "ENTRY_FILLED"
                             for item in replay["events"]), 4)
        self.assertEqual(sum(item["kind"] == "EXIT_FILLED"
                             for item in replay["events"]), 4)


if __name__ == "__main__":
    unittest.main()
