"""CR-HISTORICAL-BOX-CATCHUP-PARITY-001 addressed regression.

1. The pinned RAREUSDT scenario constants satisfy the production historical
   Admission and SIMULATION terms contracts without the external archive.
2. box_visual_replay records BOX_ACCEPTED geometry for a pinned historical
   Admission (observation close predates the admission minute), and a future
   observation still fails closed.
"""
import unittest
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from geometry.ikigai_box import IkigaiBoxFormation
from research.historical_market_replay import Candle
from research.simulator_v2.box_backtest import (
    HistoricalBoxAdmission, run_verified_box_chunks,
)
from research.simulator_v2.box_visual_replay import BoxVisualReplay
from research.simulator_v2.cache import _checksum, _rows
from research.simulator_v2.history import HistoryChunk
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2 import rareusdt_box_catchup_scenario as scenario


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


class RareusdtBoxCatchupPinTests(unittest.TestCase):
    def test_pinned_constants_satisfy_production_contracts(self):
        pin = HistoricalBoxAdmission(
            formation_id=scenario.FORMATION_ID,
            decision_time_ms=scenario.DECISION_MS,
            approved_at_ms=scenario.APPROVED_MS,
            admission_m1_ms=scenario.ADMISSION_M1_MS,
        )
        self.assertEqual(
            pin.formation_id,
            f"5m:SHORT:{scenario.A_MS}:{scenario.B_MS}",
        )
        self.assertEqual(scenario.ADMISSION_M1_MS % 60_000, 0)
        self.assertLessEqual(scenario.APPROVED_MS, scenario.ADMISSION_M1_MS)
        self.assertLess(
            scenario.ADMISSION_M1_MS, scenario.LATEST_CLOSED_BOUNDARY_MS,
        )
        for sha in (scenario.TRADE_SHA, scenario.BOOK_SHA):
            self.assertEqual(len(sha), 64)
            int(sha, 16)
        from research.simulator_v2 import rareusdt_box_catchup_l2_scenario as l2
        self.assertEqual(l2.TRADE_SHA, scenario.TRADE_SHA)
        self.assertEqual(l2.BOOK_SHA, scenario.BOOK_SHA)
        self.assertEqual(l2.FORMATION_ID, scenario.FORMATION_ID)
        self.assertEqual(l2.ADMISSION_M1_MS, scenario.ADMISSION_M1_MS)
        BoxSimulationRiskTerms(
            tick_size=D("0.000001"), working_quantity=D("18692"),
            quantity_step=D("1"), minimum_quantity=D("1"),
            maximum_notional_usdt=D("1000"), maximum_loss_usdt=D("300"),
            entry_fee_rate=D("0.0006"), exit_fee_rate=D("0.0006"),
            adverse_stop_slippage_per_unit=D("0"),
            additional_cost_allowance_usdt=D("0"),
        )

    def test_pinned_historical_admission_records_visual_geometry(self):
        candles = [candle(index) for index in range(32)] + [
            candle(32, op="100", high="100", low="93.5", close="94"),
            candle(33),
            candle(34, op="100", high="100", low="93.5", close="94"),
            candle(35), candle(36), candle(37),
        ]
        chunk = HistoryChunk(
            symbol="BTCUSDT", start_ms=0, end_ms=38 * 60_000,
            source_id="rareusdt-parity-source", candles=tuple(candles),
            sha256=_checksum(_rows(candles)),
        )
        session = VirtualReplaySession(
            simulation_run_id="rareusdt_parity", symbol="BTCUSDT",
            initial_balance=D("1000"), maker_fee_rate=D("0.0002"),
            taker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )

        def detector(frame):
            return formation() if len(frame) == 32 else None

        pin = HistoricalBoxAdmission(
            formation_id="1m:LONG:60000:120000",
            decision_time_ms=31 * 60_000,
            approved_at_ms=32 * 60_000 + 30_000,
            admission_m1_ms=34 * 60_000,
        )
        visual = BoxVisualReplay(
            run_id="rareusdt_parity", symbol="BTCUSDT",
            start_ms=0, end_ms=38 * 60_000,
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   side_effect=detector):
            result = run_verified_box_chunks(
                session, (chunk,), start_ms=0,
                end_inclusive_ms=37 * 60_000, terms=terms(),
                visual_recorder=visual,
                historical_admissions=(pin,),
            )
        replay = visual.document(
            source_id="rareusdt-parity-source",
            expected_fills=result.report.virtual_fills,
        )
        accepted, = [item for item in replay["events"]
                     if item["kind"] == "BOX_ACCEPTED"]
        self.assertEqual(accepted["time_ms"], 32 * 60_000)
        self.assertEqual(accepted["box_geometry"]["a_time_ms"], 60_000)
        self.assertEqual(accepted["box_geometry"]["b_time_ms"], 120_000)
        self.assertEqual(result.admitted_box_candidates, 1)

    def test_future_observation_still_fails_closed(self):
        visual = BoxVisualReplay(
            run_id="run", symbol="BTCUSDT", start_ms=0, end_ms=120_000,
        )
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 60_000,
        )
        observation = SimpleNamespace(
            simulation_run_id="run", symbol="BTCUSDT",
            available_at_ms=60_001,
        )
        with self.assertRaisesRegex(
            ValueError, "lacks current campaign identity",
        ):
            visual.record_admitted_box(robot, observation)


class L2BoxCatchupVenueBoundaryTests(unittest.TestCase):
    """CR-HISTORICAL-BOX-CATCHUP-PARITY-001: the first proven causes why the
    production BOX_CATCHUP grid cannot execute on HISTORICAL_L2 today."""

    def _exchange(self):
        from research.simulator_v2.virtual_account import VirtualAccount
        from research.simulator_v2.virtual_exchange import VirtualExchange
        account = VirtualAccount(
            simulation_run_id="l2_boundary", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        exchange = VirtualExchange(
            account=account, taker_fee_rate=D("0.001"),
            execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(candle(0))
        return exchange

    def test_robot_limit_and_stop_projection_require_delivered_l2_cut(self):
        from research.simulator_v2.virtual_exchange import (
            RobotLimitRequest, RobotStopRequest, LimitRequest,
        )
        exchange = self._exchange()
        request = RobotLimitRequest(
            LimitRequest("grid-1", "SELL", D("1"), D("100")),
            reduce_only=False,
        )
        with self.assertRaisesRegex(ValueError, "requires a delivered historical L2 cut"):
            exchange.synchronize_robot_limits(
                (request,), synchronized_at_ms=60_000)
        from research.simulator_v2.virtual_exchange import BookState
        exchange.on_historical_book(BookState(
            "BTCUSDT", 60_010, 60_010, 1, 1,
            ((D("99"), D("2")),), ((D("101"), D("2")),),
        ))
        exchange.synchronize_robot_limits(
            (request,), synchronized_at_ms=60_011)
        exchange.synchronize_robot_limits(
            (request,), synchronized_at_ms=60_012)
        self.assertEqual(exchange.account.fills, ())
        stop = RobotStopRequest("stop-1", "SHORT", D("101"))
        exchange.synchronize_robot_stop(stop, synchronized_at_ms=60_012)
        self.assertEqual(exchange.robot_stop, stop)

    def test_l2_sweeps_share_residual_depth(self):
        from research.simulator_v2.virtual_exchange import BookState
        exchange = self._exchange()
        book = BookState(
            "BTCUSDT", 60_010, 60_010, 1, 1,
            ((D("99"), D("2")),),
            ((D("101"), D("2")), (D("102"), D("1"))),
        )
        exchange.on_historical_book(book)
        first = exchange._l2_sweep_plan(
            side="BUY", quantity=D("2"), limit_price=None,
        )
        self.assertEqual(first[0], D("101"))
        residual = exchange._l2_remaining_levels(book.asks, first[1])
        self.assertEqual(residual, ((D("102"), D("1")),))
        second = exchange._l2_sweep_plan(
            side="BUY", quantity=D("1"), limit_price=None,
            remaining_levels=residual,
        )
        self.assertEqual(second[0], D("102"))
        with self.assertRaisesRegex(ValueError, "sufficient executable depth"):
            exchange._l2_sweep_plan(
                side="BUY", quantity=D("2"), limit_price=None,
                remaining_levels=residual,
            )
        self.assertEqual(book.asks[0], (D("101"), D("2")))
        self.assertEqual(exchange.account.fills, ())

    def test_native_l2_market_plan_consumes_shared_depth(self):
        from research.simulator_v2.virtual_exchange import BookState, MarketRequest
        exchange = self._exchange()
        book = BookState(
            "BTCUSDT", 60_010, 60_010, 1, 1,
            ((D("99"), D("2")),),
            ((D("101"), D("1")), (D("102"), D("1"))),
        )
        exchange.on_historical_book(book)
        for order_id in ("market-1", "market-2"):
            exchange.submit_robot_market(
                MarketRequest(order_id, "BUY", D("1")),
                submitted_at_ms=60_011,
            )
        later = BookState(
            "BTCUSDT", 60_012, 60_012, 2, 2,
            book.bids, book.asks,
        )
        planned, residual = exchange._plan_native_l2_book(later)
        self.assertEqual(tuple(
            (item[0].order_id, item[0].side, item[3]) for item in planned
        ), (
            ("market-1", "BUY", D("101")),
            ("market-2", "BUY", D("102")),
        ))
        self.assertEqual(residual, {"BUY": (), "SELL": book.bids})
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(len(exchange.robot_markets), 2)

    def test_historical_book_commits_native_fills_with_live_orders(self):
        from research.simulator_v2.virtual_exchange import (
            BookState, MarketRequest,
        )
        exchange = self._exchange()
        stamp = 60_000 + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("2")),), ((D("101"), D("2")),))
        exchange.on_historical_book(book)
        exchange.submit_robot_market(
            MarketRequest("native-1", "SELL", D("1")),
            submitted_at_ms=stamp + 1,
        )
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        exchange.on_historical_book(later)
        (fill,) = exchange.account.fills
        self.assertEqual(fill.price, D("99"))
        self.assertEqual(exchange.robot_markets, ())
        self.assertEqual(
            [e.kind for e in exchange.events], ["SUBMITTED", "FILLED"])


class L2BoxCatchupDriveGateTests(unittest.TestCase):
    """DOLOUSDT P0 replay: the admitted candidate is re-driven on the causal
    production-cadence timer, so a fail-closed (retriable) MARKET registration
    rejection is retried at the next timer boundary (like the periodic
    background Robot monitor tick) instead of waiting for an unrelated fill."""

    def _fixtures(self, fills=(), events=()):
        session = SimpleNamespace(
            account=SimpleNamespace(fills=tuple(fills)),
            exchange=SimpleNamespace(events=tuple(events)),
        )
        robot = SimpleNamespace(
            calls=[],
            after_historical_events=lambda f, e: robot.calls.append(("receipts", f, e)),
            _synchronize_exchange=lambda: robot.calls.append(("sync",)),
            _drive_robot=lambda: robot.calls.append(("drive",)),
        )
        return session, robot

    @staticmethod
    def _event(kind):
        return SimpleNamespace(kind=kind)

    def test_timer_due_redrives_without_fills(self):
        from research.simulator_v2.rareusdt_box_catchup_l2_scenario import (
            _drive_admitted_robot,
        )
        session, robot = self._fixtures()
        result = _drive_admitted_robot(
            robot, session, 0, 0, timer_due_ms=61_000)
        self.assertEqual(result, (0, 0, ()))
        self.assertEqual(robot.calls, [("drive",), ("sync",)])

    def test_no_timer_due_and_no_receipts_does_not_redrive(self):
        from research.simulator_v2.rareusdt_box_catchup_l2_scenario import (
            _drive_admitted_robot,
        )
        session, robot = self._fixtures()
        result = _drive_admitted_robot(
            robot, session, 0, 0, timer_due_ms=None)
        self.assertEqual(result, (0, 0, ()))
        self.assertEqual(robot.calls, [])

    def test_receipts_still_take_the_immediate_path(self):
        from research.simulator_v2.rareusdt_box_catchup_l2_scenario import (
            _drive_admitted_robot,
        )
        fill = SimpleNamespace(side="SELL")
        stop = self._event("STOP_FILLED")
        session, robot = self._fixtures(fills=(fill,), events=(stop,))
        result = _drive_admitted_robot(
            robot, session, 0, 0, timer_due_ms=61_000)
        self.assertEqual(result, (1, 1, (stop,)))
        self.assertEqual(
            robot.calls, [("receipts", (fill,), (stop,)), ("sync",)])


class ScheduledRobotTickTest(unittest.TestCase):
    def test_clock_advances_before_monitor_and_sync(self):
        from research.simulator_v2.rareusdt_box_catchup_l2_scenario import (
            _run_scheduled_robot_tick,
        )
        calls = []
        robot = SimpleNamespace(
            advance_historical_event_clock=lambda ms: calls.append(("clock", ms)),
            _drive_robot=lambda: calls.append(("drive",)),
            _synchronize_exchange=lambda: calls.append(("sync",)),
        )
        _run_scheduled_robot_tick(robot, 60_000)
        self.assertEqual(
            calls, [("clock", 60_000), ("drive",), ("sync",)]
        )


if __name__ == "__main__":
    unittest.main()
