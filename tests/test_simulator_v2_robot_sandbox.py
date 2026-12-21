"""The *real* Robot coordinator runs only inside disposable SIMULATION scope."""
import unittest
from types import SimpleNamespace
from decimal import Decimal as D
from unittest.mock import MagicMock, patch

from research.historical_market_replay import Candle
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.robot_sandbox import (
    ConnectedSimulationRobot, IsolatedSimulationRobot, SimulationExecutionNotConnected, _BlockedExecutionPort,
)
from terminal.domain.models import TradingAccountId


def minute(index, close="100"):
    c = D(close)
    return Candle(
        start_ms=index * 60_000, interval_ms=60_000,
        open=c, high=c + 1, low=c - 1, close=c, volume=D("1"),
    )


class NativeRobotSandboxTests(unittest.TestCase):
    def test_independent_accounts_real_monitor_no_external_execution(self):
        first = VirtualReplaySession(
            simulation_run_id="first-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        second = VirtualReplaySession(
            simulation_run_id="second-run", symbol="BTCUSDT",
            initial_balance=D("500"),
        )
        with IsolatedSimulationRobot(first, tick_size=D("0.01")) as a:
            with IsolatedSimulationRobot(second, tick_size=D("0.01")) as b:
                self.assertEqual(a.account_id.value, "simulation:first-run")
                self.assertNotEqual(a.account_id, TradingAccountId("paper"))
                self.assertNotEqual(a.account_id, b.account_id)
                self.assertNotEqual(a._store_path, b._store_path)
                self.assertIsNone(a._store.get_robot_runtime_state(b.account_id))
                self.assertIsNone(b._store.get_robot_runtime_state(a.account_id))
                self.assertEqual(a._store.get_robot_runtime_state(a.account_id).mode,
                                 "ROBOT_STOPPED")
                self.assertIsNone(a.closed_m1_for_robot("BTCUSDT"))
                with self.assertRaisesRegex(RuntimeError, "no completed M1"):
                    a.tick()
                first.step(minute(0))
                second.step(minute(0, "80"))
                self.assertEqual(a.virtual_clock_ms(), 60_000)
                self.assertEqual(a.closed_m1_for_robot("BTCUSDT")["close"], 100.)
                self.assertEqual(b.closed_m1_for_robot("BTCUSDT")["close"], 80.)
                self.assertEqual(a.tick(), ())
                self.assertEqual(b.tick(), ())
                self.assertEqual(first.account.fills, ())
                self.assertEqual(second.account.fills, ())
                self.assertEqual(a._store.get_robot_runtime_state(a.account_id).mode,
                                 "ROBOT_STOPPED")
                with self.assertRaisesRegex(ValueError, "cross-symbol"):
                    a.closed_m1_for_robot("ETHUSDT")
                with self.assertRaises(SimulationExecutionNotConnected):
                    _BlockedExecutionPort().create_limit(object())
        with self.assertRaisesRegex(RuntimeError, "closed"):
            a.tick()

    def test_connected_causal_clock_and_book(self):
        from research.simulator_v2.virtual_exchange import BookState
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._closed = False
        robot._historical_event_clock_ms = None
        robot._historical_market = None
        robot._causal_ingress = None
        robot._tick_size = D("0.01")
        exchange = SimpleNamespace(execution_mode="HISTORICAL_L2", _l2_book=None)
        robot.session = SimpleNamespace(
            virtual_time_ms=60000, exchange=exchange,
            account=SimpleNamespace(symbol="BTCUSDT"),
        )
        self.assertEqual(robot.virtual_clock_ms(), 60000)
        self.assertIsNone(robot.market_book("BTCUSDT"))
        exchange._l2_book = BookState(
            "BTCUSDT", 60001, 60001, 1, 1,
            ((D("99"), D("2")),), ((D("100"), D("3")),))
        with self.assertRaises(SimulationExecutionNotConnected):
            robot.market_book("BTCUSDT")
        robot.advance_historical_event_clock(60001)
        self.assertEqual(robot.virtual_clock_ms(), 60001)
        self.assertEqual(robot.market_book("BTCUSDT").received_at_ms, 60001)
        with self.assertRaises(ValueError):
            robot.advance_historical_event_clock(60000)
        exchange.execution_mode = "OHLC"
        self.assertEqual(robot.virtual_clock_ms(), 60000)
        with self.assertRaises(SimulationExecutionNotConnected):
            robot.advance_historical_event_clock(60002)

    def test_historical_apply_fill_accepts_completed_cut_and_rejects_future(self):
        from research.simulator_v2.virtual_account import VirtualFill

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot.account_id = TradingAccountId("simulation:history")
        robot._store = MagicMock()
        robot._store.get_execution.return_value = None
        robot._store.get_position_projection.return_value = None
        robot._store.get_paper_limit.return_value = None
        robot._completed_market_ids = set()
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(execution_mode="HISTORICAL_L2"),
            account=SimpleNamespace(simulation_run_id="history", symbol="BTCUSDT"),
        )
        robot.virtual_clock_ms = lambda: 60_002
        completed = VirtualFill(
            "history", "BTCUSDT", "completed_fill", 60_001,
            "BUY", D("2"), D("100"), D("0.04"),
        )

        robot._apply_fill(completed, "entry_0123456789abcdef")

        robot._store.apply_execution_once.assert_called_once()
        future = VirtualFill(
            "history", "BTCUSDT", "future_fill", 60_003,
            "BUY", D("2"), D("100"), D("0.04"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical execution clock mismatch",
        ):
            robot._apply_fill(future, "entry_0123456789abcdef")
        self.assertEqual(robot._store.apply_execution_once.call_count, 1)

    def test_historical_entry_receipt_reaches_native_ledger_once(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from research.simulator_v2.virtual_exchange import OrderEvent

        applied = []
        processed = []
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._closed = False
        robot._source_candidate_id = "source"
        robot.account_id = TradingAccountId("simulation:history")
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(execution_mode="HISTORICAL_L2"),
            account=SimpleNamespace(
                simulation_run_id="history", symbol="BTCUSDT",
            ),
        )
        robot.virtual_clock_ms = lambda: 60_001
        robot.order_ownership = lambda: {"entry_0123456789abcdef": ("source", "ENTRY")}
        robot._apply_fill = lambda fill, order_id: applied.append((fill, order_id))
        robot._monitor = SimpleNamespace(
            process_authoritative_fill=lambda symbol: processed.append(symbol),
        )
        robot._drive_robot = lambda: processed.append("DRIVEN")
        fill = VirtualFill(
            "history", "BTCUSDT", "entry_0123456789abcdef_fill", 60_001,
            "BUY", D("2"), D("100"), D("0.04"),
        )
        event = OrderEvent(
            "entry_0123456789abcdef", "FILLED", 60_001, order_type="LIMIT",
        )

        robot.after_historical_events((fill,), (event,))

        self.assertEqual(applied, [(fill, "entry_0123456789abcdef")])
        self.assertEqual(processed, ["BTCUSDT", "DRIVEN"])

    def test_historical_take_uses_durable_exit_obligation_and_finalizer(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from research.simulator_v2.virtual_exchange import (
            BookState, HistoricalTakeSettlement, OrderEvent,
        )
        from terminal.domain.models import (
            ExecutionId, OrderId, PositionSide, Quantity,
        )

        fill = VirtualFill(
            "history", "BTCUSDT", "entry_0123456789abcdef_take_fill", 60_003,
            "SELL", D("2"), D("110"), D("0.044"),
        )
        book = BookState(
            "BTCUSDT", 60_002, 60_002, 7, 9,
            ((D("109"), D("3")),), ((D("110"), D("4")),),
        )
        evidence = HistoricalTakeSettlement(
            fill, "entry_0123456789abcdef", 60_003, D("111"), D("110"), book,
        )
        triggered = SimpleNamespace(
            obligation_id="obligation-1", order_id=OrderId("exit_0123456789abcdef"),
            exec_id=ExecutionId("exec_0123456789abcdef"), version=1,
        )
        dispatching = SimpleNamespace(
            obligation_id=triggered.obligation_id, order_id=triggered.order_id,
            exec_id=triggered.exec_id, version=2,
        )
        store = MagicMock()
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", take_price=D("110"),
        )
        store.get_protection_projection.return_value = SimpleNamespace(
            version=3, status="confirmed_active", pending_command_id=None,
            take_profit=D("110"),
        )
        store.get_position_projection.return_value = SimpleNamespace(
            side=PositionSide.LONG, quantity=Quantity(D("2")),
        )
        store.latch_paper_protection_obligation.return_value = (triggered, True)
        store.transition_paper_protection_obligation.return_value = dispatching
        store.get_execution.return_value = object()

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._closed = False
        robot._source_candidate_id = "source"
        robot.account_id = TradingAccountId("simulation:history")
        robot._store = store
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(
                execution_mode="HISTORICAL_L2",
                last_historical_take_settlement=evidence,
            ),
            account=SimpleNamespace(simulation_run_id="history", symbol="BTCUSDT"),
        )
        # Delivery may trail the exchange event within its completed bucket.
        robot.virtual_clock_ms = lambda: 60_004
        robot.order_ownership = lambda: {
            "entry_0123456789abcdef": ("source", "ENTRY"),
        }
        robot._apply_fill = MagicMock()
        robot._drive_robot = MagicMock()
        robot._monitor = MagicMock()
        event = OrderEvent(
            "entry_0123456789abcdef", "TAKE_FILLED", 60_003, order_type="TAKE",
        )

        with patch(
            "research.simulator_v2.robot_sandbox.finalize_box_protection_obligation"
        ) as finalize:
            robot.after_historical_events((fill,), (event,))

        store.reserve_box_order_identity.assert_called_once_with(
            "source", order_id=triggered.order_id, role="EXIT", slot=0,
        )
        robot._apply_fill.assert_called_once_with(
            fill, triggered.order_id.value, execution_id=triggered.exec_id,
        )
        finalize.assert_called_once_with(store, dispatching, store.get_open_robot_trade_for_symbol.return_value,
                                         now_ms=60_003)
        robot._monitor.process_authoritative_fill.assert_not_called()
        robot._drive_robot.assert_called_once_with()

        # Immutable source evidence is checked before any exit-ledger mutation.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_take_settlement = (
            __import__("dataclasses").replace(evidence, take_price=D("109"))
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical TAKE unproven: TAKE_PRICE",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

        # The durable OPEN trade, not the STOP-only projection, owns TAKE terms.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_take_settlement = evidence
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", take_price=D("109"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical TAKE unproven: TRADE_TAKE_PRICE",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

    def test_durable_impulse_intent_projects_one_protected_historical_limit(self):
        submitted = []
        expiries = []
        venue = SimpleNamespace(
            submit_protected_limit=lambda request, submitted_at_ms:
                submitted.append((request, submitted_at_ms)),
            set_historical_entry_expiry=lambda order_id, expires_at_ms:
                expiries.append((order_id, expires_at_ms)),
        )
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot.session = SimpleNamespace(exchange=venue)
        robot.virtual_clock_ms = lambda: 60_001
        committed = SimpleNamespace(robot_state={"execution": {
            "box_impulse_intent": {
                "order_id": "boxentry_0123456789abcdef",
                "side": "Buy", "quantity": "2", "price": "100",
                "stop_price": "95", "take_price": "110",
                "decision_ms": 60_001, "expires_at_ms": 62_000,
            },
        }})

        robot._submit_simulation_impulse_intent(committed)

        self.assertEqual(len(submitted), 1)
        request, stamp = submitted[0]
        self.assertEqual(stamp, 60_001)
        self.assertEqual(request.entry.order_id, "boxentry_0123456789abcdef")
        self.assertEqual(request.entry.side, "BUY")
        self.assertEqual(request.entry.quantity, D("2"))
        self.assertEqual(request.entry.limit_price, D("100"))
        self.assertEqual(request.stop_price, D("95"))
        self.assertEqual(request.take_price, D("110"))
        self.assertEqual(expiries, [("boxentry_0123456789abcdef", 62_000)])

    def test_duplicate_exit_receipt_preserves_real_sqlite_projection(self):
        from dataclasses import replace
        from research.simulator_v2.virtual_account import VirtualFill
        from terminal.domain.models import Category, PositionKey, Symbol
        from terminal.persistence.sqlite_store import ImmutableExecutionConflict

        session = VirtualReplaySession(
            simulation_run_id="dedup-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as isolated:
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot.session = session
            robot.account_id = isolated.account_id
            robot._store = isolated._store
            robot._completed_market_ids = set()
            key = PositionKey(robot.account_id, Category.LINEAR, Symbol("BTCUSDT"), 0)
            entry = VirtualFill("dedup-run", "BTCUSDT", "entry", 60000,
                                "BUY", D("3"), D("100"), D("0.1"))
            exit_fill = VirtualFill("dedup-run", "BTCUSDT", "exit", 120000,
                                    "SELL", D("2"), D("110"), D("0.2"))
            robot._apply_fill(entry, "entry-order")
            robot._apply_fill(exit_fill, "exit-order")
            before = robot._store.get_position_projection(key)
            self.assertEqual(before.quantity.value, D("1"))
            self.assertEqual(before.realized_pnl, D("20"))
            self.assertEqual(before.accumulated_fee, D("0.3"))
            robot._apply_fill(exit_fill, "exit-order")
            self.assertEqual(robot._store.get_position_projection(key), before)
            with self.assertRaises(ImmutableExecutionConflict):
                robot._apply_fill(replace(exit_fill, price=D("111")), "exit-order")
            self.assertEqual(robot._store.get_position_projection(key), before)

    def test_foreign_order_batch_rejected_before_native_journal_write(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from terminal.domain.models import Category, PositionKey, Symbol

        session = VirtualReplaySession(
            simulation_run_id="ownership-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as isolated:
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot._closed = False
            robot.account_id = isolated.account_id
            robot._store = isolated._store
            robot._source_candidate_id = "current"
            robot._completed_market_ids = set()
            robot.order_ownership = lambda **kwargs: {"owned": ("current", "ENTRY")}
            fills = tuple(VirtualFill(
                "ownership-run", "BTCUSDT", name, 60000,
                "BUY", D("1"), D("100"), D("0.1"),
            ) for name in ("owned-fill", "foreign-fill"))
            events = tuple(SimpleNamespace(order_id=name, kind="FILLED")
                           for name in ("owned", "foreign"))
            robot.session = SimpleNamespace(
                account=session.account,
                exchange=SimpleNamespace(last_minute_fills=fills,
                                         last_minute_order_events=events,
                                         execution_mode="OHLC"),
            )
            key = PositionKey(robot.account_id, Category.LINEAR, Symbol("BTCUSDT"), 0)
            with self.assertRaisesRegex(SimulationExecutionNotConnected, "ownership"):
                robot.after_committed_minute()
            self.assertIsNone(robot._store.get_position_projection(key))

    def test_invalid_or_duplicate_robot_is_not_connected(self):
        with self.assertRaises(ValueError):
            IsolatedSimulationRobot(
                VirtualReplaySession(
                    simulation_run_id="invalid", symbol="BTCUSDT",
                    initial_balance=D("100"),
                ), tick_size=D("0"),
            )
        self.assertEqual(
            [name for name in (
                "create_limit", "amend_limit", "cancel_limit", "create_stop",
                "amend_stop", "create_take", "amend_take", "full_close",
            ) if callable(getattr(_BlockedExecutionPort, name, None))],
            ["create_limit", "amend_limit", "cancel_limit", "create_stop",
             "amend_stop", "create_take", "amend_take", "full_close"],
        )


if __name__ == "__main__":
    unittest.main()
