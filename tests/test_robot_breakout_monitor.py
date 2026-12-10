from contextlib import redirect_stdout
import os
from decimal import Decimal
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import robot_l_shape
import robot_protection
import robot_state_machine
from robot_failure_diagnostics import load_recent_robot_incidents
from scanner_geometry_cursor import build_scanner_geometry_cursor_anchor
from terminal.api.models import (
    ClientActionId, CommandResult, CommandResultStatus, PaperLimitCancelRequest,
    PaperLimitMutationResult, PaperStopMutationResult,
)
from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
from terminal.domain.models import (
    Category,
    Execution,
    ExecutionDedupKey,
    ExecutionId,
    Notional,
    OrderId,
    OrderSide,
    PositionKey,
    PositionSide,
    Price,
    Quantity,
    Symbol,
    TradingAccountId,
)
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.persistence.sqlite_store import ConcurrentUpdate, PositionProjectionUpdate, SQLiteStore
from tests.test_box_plan_persistence import snapshot as box_snapshot


ACCOUNT_ID = TradingAccountId("paper")
SYMBOL = "TESTUSDT"
T0_MS = 1_800_000


def _snapshot(
    *,
    symbol=SYMBOL,
    pattern="Falling Wedge",
    apex_index=130,
    current_index=100,
    anchor_index=None,
    # Structural STOP 95.9 is within the 1.5% non-Box limit of the initial
    # retest LIMIT (96.2-97.2); fills far below it are protected by the fallback.
    lower_touch_prices=(96.0, 97.0),
    upper_touch_prices=(150.0, 152.0),
    reference_price=100.0,
    start_width=20.0,
):
    anchor_index = current_index if anchor_index is None else anchor_index
    return {
        "symbol": symbol,
        "pattern": pattern,
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {"index": apex_index, "price": 90.0, "valid_intersection": True},
            "current_index": current_index,
            "touches": {
                "lower_touch_points": (
                    [{"price": price, "counted": True} for price in lower_touch_prices]
                    + [{"price": 1.0, "counted": False}]
                ),
                "upper_touch_points": (
                    [{"price": price, "counted": True} for price in upper_touch_prices]
                    + [{"price": 999.0, "counted": False}]
                ),
            },
            "pair_metrics": {
                "reference_price": reference_price,
                "start_width": start_width,
            },
        },
        "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
            geometry_index=anchor_index,
            source_candle_time_ms=T0_MS,
            timeframe="1",
        ),
    }


def _l_shape_snapshot(stop=98.8):
    # LIMIT is reference + 2 ticks = 100.2; STOP 98.8 is 1.4% away (< 1.5% limit).
    return {
        "symbol": SYMBOL,
        "pattern": "L-shape",
        "timeframe": "5",
        "scanner_source_timeframe": "5",
        "robot_handoff_ready": True,
        "l_shape": {
            "direction": "LONG",
            "source_timeframe": "5",
            "breakout_time_ms": T0_MS,
            "extreme_time_ms": T0_MS - 300_000,
            "reference": 100,
            "target": 110,
            "stop": stop,
            "stop_kind": "STRUCTURAL",
            "structural_stop": stop,
            "potential_percent": 10,
            "reward_risk": 2.5,
        },
    }



def _ready_book(price="95"):
    value = Decimal(price)
    return NormalizedOrderBook(
        symbol=Symbol(SYMBOL),
        bids=(PriceLevel(Price(value - Decimal("0.1")), Quantity(Decimal("100"))),),
        asks=(PriceLevel(Price(value), Quantity(Decimal("100"))),),
        health=BookHealth.READY,
        received_at_ms=4_000,
        available_depth=1,
    )


def _candle_at(index, *, high, low, close):
    return {
        "time_ms": T0_MS + (index - 100) * 60_000,
        "high": high,
        "low": low,
        "close": close,
    }


class _ScriptedCandleFeed:
    """Fake pull-based closed-candle provider: a per-symbol FIFO queue."""

    def __init__(self):
        self._queues: dict[str, list[dict]] = {}
        self.calls: list[str] = []

    def push(self, symbol, candle):
        self._queues.setdefault(symbol, []).append(candle)

    def __call__(self, symbol):
        self.calls.append(symbol)
        queue = self._queues.get(symbol)
        if not queue:
            return None
        return queue.pop(0)


class _FakeActionExecutor:
    """Records every submission and simulates fills directly against the
    store (1 WV == 1 unit of quantity), bypassing the real pretrade
    guard/execution engine -- that pipeline has its own dedicated coverage
    in tests/test_terminal_persistence.py and tests/test_terminal_execution_engine.py.
    This fake exists to test RobotBreakoutMonitor's orchestration only.
    """

    def __init__(self, store, account_id, clock):
        self.store = store
        self.account_id = account_id
        self.clock = clock
        self.limit_calls: list = []
        self.amend_calls: list = []
        self.cancel_calls: list = []
        self.market_calls: list = []
        self.protection_calls: list[tuple[str, object]] = []
        self._exec_counter = 0
        self._order_counter = 0
        self.fail_create_limit = False
        self.fail_create_stop = False
        # A real PaperRuntime.full_close() both completes and actually
        # flattens the authoritative position; these two knobs let tests
        # independently simulate an incomplete/rejected close (status) and a
        # completed-but-still-non-flat close (flattens), matching the two
        # distinct "do not terminalize prematurely" scenarios.
        self.full_close_status = CommandResultStatus.COMPLETED
        self.full_close_flattens = True

    def create_limit(self, request):
        if self.fail_create_limit:
            raise RuntimeError("boom: simulated execution failure")
        self.limit_calls.append(request)
        self._order_counter += 1
        order_id = OrderId(f"test-limit-{self._order_counter}")
        self.store.create_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=f"fp-{self._order_counter}",
            order_id=order_id,
            order_link_id=f"link-{self._order_counter}",
            trading_account_id=self.account_id,
            symbol=Symbol(request.symbol),
            side=request.side,
            price=request.limit_price,
            quantity=request.volume.amount,
            created_at_ms=self.clock(),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "created", order_id.value,
        )

    def amend_limit(self, request):
        self.amend_calls.append(request)
        order, changed = self.store.amend_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=(
                f"amend-fp-{request.order_id}-{request.limit_price}"
            ),
            order_id=OrderId(request.order_id),
            trading_account_id=self.account_id,
            price=request.limit_price,
            updated_at_ms=self.clock(),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value,
            CommandResultStatus.COMPLETED,
            "amended" if changed else "duplicate_action",
            order.order_id.value,
        )

    def cancel_limit(self, request):
        self.cancel_calls.append(request)
        order, changed = self.store.cancel_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=f"cancel-fp-{request.order_id}",
            order_id=OrderId(request.order_id),
            trading_account_id=self.account_id,
            updated_at_ms=self.clock(),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "cancelled" if changed else "already_absent", request.order_id,
        )

    def market(self, request):
        self.market_calls.append(request)
        self._apply_fill(
            request.symbol, request.side, request.volume.amount,
            request.sizing_reference_price,
            order_id=OrderId(f"test-market-{len(self.market_calls)}"),
        )
        return CommandResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED, "filled", "market filled",
        )

    def _protection(self, leg, operation, request):
        key = PositionKey(
            self.account_id, Category.LINEAR, Symbol(request.symbol), 0,
        )
        self.store.mutate_paper_protection_leg(
            client_action_id=request.client_action_id.value,
            request_fingerprint=(
                f"fake-protection-{leg}-{operation}-{request.trigger_price}"
            ),
            operation=operation,
            position_key=key,
            leg=leg,
            trigger=request.trigger_price,
            updated_at_ms=self.clock(),
        )
        return PaperStopMutationResult(
            request.client_action_id.value,
            CommandResultStatus.COMPLETED,
            "created" if operation == "create" else "amended",
        )

    def create_stop(self, request):
        if self.fail_create_stop:
            raise RuntimeError("boom: simulated protection submission failure")
        self.protection_calls.append(("create_stop", request))
        return self._protection("stop", "create", request)

    def amend_stop(self, request):
        self.protection_calls.append(("amend_stop", request))
        return self._protection("stop", "amend", request)

    def create_take(self, request):
        self.protection_calls.append(("create_take", request))
        return self._protection("take", "create", request)

    def amend_take(self, request):
        self.protection_calls.append(("amend_take", request))
        return self._protection("take", "amend", request)

    def full_close(self, request):
        self.protection_calls.append(("full_close", request))
        command_id = None
        if self.full_close_status == CommandResultStatus.COMPLETED:
            from terminal.application.command_identity import robot_emergency_close_identity
            command_id = robot_emergency_close_identity(
                request.client_action_id.value, request.symbol,
            ).command_id.value
            if self.full_close_flattens:
                self._flatten(request.symbol)
        return CommandResult(
            request.client_action_id.value, self.full_close_status, "closed", "full close",
            command_id,
        )

    def fill_resting_limit(self, order_id_str, symbol, side, quantity, price):
        self._apply_fill(symbol, side, quantity, price, order_id=OrderId(order_id_str), resting=True)

    def _flatten(self, symbol):
        key = PositionKey(self.account_id, Category.LINEAR, Symbol(symbol), 0)
        current = self.store.get_position_projection(key)
        if current is None or current.quantity.value <= 0:
            return
        self._exec_counter += 1
        self.store.apply_execution_once(
            Execution(
                dedup_key=ExecutionDedupKey(
                    self.account_id, Category.LINEAR, ExecutionId(f"exec-close-{self._exec_counter}"),
                ),
                order_id=OrderId(f"test-full-close-{self._exec_counter}"), symbol=Symbol(symbol),
                side=OrderSide.SELL, price=current.average_entry, quantity=current.quantity,
                fee=Decimal("0"), exchange_timestamp_ms=self.clock(),
            ),
            PositionProjectionUpdate(
                position_key=key, side=PositionSide.FLAT, quantity=Quantity(Decimal("0")),
                average_entry=None, realized_pnl=current.realized_pnl,
                accumulated_fee=current.accumulated_fee, engaged_notional=Notional(Decimal("0")),
                sync_state="synced", expected_version=current.version, updated_at_ms=self.clock(),
            ),
        )

    def _apply_fill(self, symbol, side, quantity, price, *, order_id, resting=False):
        self._exec_counter += 1
        key = PositionKey(self.account_id, Category.LINEAR, Symbol(symbol), 0)
        existing = self.store.get_position_projection(key)
        prior_quantity = existing.quantity.value if existing else Decimal("0")
        prior_notional = (
            existing.quantity.value * existing.average_entry.value
            if existing and existing.average_entry else Decimal("0")
        )
        new_quantity = prior_quantity + quantity
        new_average = (prior_notional + quantity * price) / new_quantity
        execution = Execution(
            dedup_key=ExecutionDedupKey(
                self.account_id, Category.LINEAR, ExecutionId(f"exec-{self._exec_counter}"),
            ),
            order_id=order_id, symbol=Symbol(symbol), side=side,
            price=Price(price), quantity=Quantity(quantity), fee=Decimal("0"),
            exchange_timestamp_ms=self.clock(),
        )
        projection = PositionProjectionUpdate(
            position_key=key,
            side=PositionSide.LONG if side == OrderSide.BUY else PositionSide.SHORT,
            quantity=Quantity(new_quantity), average_entry=Price(new_average),
            realized_pnl=Decimal("0"), accumulated_fee=Decimal("0"),
            engaged_notional=Notional(new_quantity * new_average),
            sync_state="synced",
            expected_version=existing.version if existing else None,
            updated_at_ms=self.clock(),
        )
        if resting:
            self.store.apply_paper_limit_execution_once(
                order_id, execution, projection, updated_at_ms=self.clock(),
            )
        else:
            self.store.apply_execution_once(execution, projection)


class _Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        self.value += 1
        return self.value

    def advance(self, delta_ms):
        self.value += delta_ms


class RobotBreakoutMonitorTests(unittest.TestCase):
    def test_market_match_does_not_fence_proven_unstarted_box(self):
        from terminal.runtime.paper_runtime import PaperRuntime

        data = box_snapshot()
        data["identity"]["symbol"] = SYMBOL
        source, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=3002,
        )
        runtime = PaperRuntime.__new__(PaperRuntime)
        runtime.store = self.store
        runtime._paper_account_id = ACCOUNT_ID
        runtime._match_limits_only = Mock(return_value=0)
        runtime.evaluate_robot_protection_crossing = Mock(return_value=None)
        runtime.fence_robot_protection_continuity_loss = Mock()
        symbol, book = Symbol(SYMBOL), _ready_book()

        # Real store has a frozen handoff but no baseline or trading lineage.
        self.assertTrue(self.store.prove_box_never_started_flat(source.candidate_id))
        self.assertEqual(runtime._match_symbol(symbol, book, "early", None), 0)
        runtime._match_limits_only.assert_not_called()
        runtime.process_robot_market_event(
            SYMBOL, book, event_id="early-event", received_at_ms=4000,
        )
        runtime._match_limits_only.assert_called_once_with(
            symbol, book, "early-event", allowed_order_ids=set(),
        )
        runtime.fence_robot_protection_continuity_loss.assert_not_called()
        self.assertEqual(self.store.get_robot_candidate(candidate.candidate_id), candidate)
        self.assertEqual(self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY")

        # A missing baseline must NOT be waved through if a working order
        # exists on the symbol, even when the linked candidate looks unstarted.
        self.store.create_paper_limit(
            client_action_id="foreign-box-limit", request_fingerprint="foreign-box-fp",
            order_id=OrderId("foreign-box-limit"), order_link_id="foreign-box-link",
            trading_account_id=ACCOUNT_ID, symbol=symbol, side=OrderSide.BUY,
            price=Decimal("94"), quantity=Decimal("2"), created_at_ms=4001,
        )
        runtime._match_limits_only.reset_mock()
        self.assertEqual(runtime._match_symbol(symbol, book, "ambiguous", None), 0)
        runtime._match_limits_only.assert_not_called()
        runtime.fence_robot_protection_continuity_loss.assert_called_once_with(
            SYMBOL, "box_ownership_unproven_in_match_fallback",
        )
        runtime.fence_robot_protection_continuity_loss.reset_mock()
        runtime.process_robot_market_event(
            SYMBOL, book, event_id="ambiguous-event", received_at_ms=4002,
        )
        runtime.fence_robot_protection_continuity_loss.assert_called_once_with(
            SYMBOL, "box_ownership_unproven_before_limit_match",
        )
        runtime._match_limits_only.assert_called_once_with(
            symbol, book, "ambiguous-event", allowed_order_ids=set(),
        )

    def test_box_late_catchup_on_pristine_symbol_markets_crossed_slot_and_limits_rest(self):
        # AVNTUSDT/NEARUSDT shape: never traded on PAPER -- no projection row and
        # no executions -- is a provable FLAT base for the same catch-up path.
        data = box_snapshot()
        data["identity"]["symbol"] = SYMBOL
        key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertIsNone(self.store.get_position_projection(key))
        source, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id,
            symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256,
            approved_at_ms=3002,
        )
        self.clock.value = 4000
        book = _ready_book("93.5")
        self.monitor._get_market_book = lambda symbol: book
        self.monitor._market_preflight = lambda request, identity: SimpleNamespace(
            admitted=True,
            normalized_quantity=request.volume.amount / request.sizing_reference_price,
        )
        submitted = set()

        def submit_market(request, identity):
            if identity.command_id.value not in submitted:
                submitted.add(identity.command_id.value)
                self.executor._apply_fill(
                    request.symbol, request.side,
                    request.volume.amount / request.sizing_reference_price,
                    request.sizing_reference_price,
                    order_id=OrderId(f"paper-order-{identity.order_link_id}"),
                )
            return CommandResult(
                request.client_action_id.value, CommandResultStatus.COMPLETED,
                "completed", "market filled",
            )

        self.monitor._submit_market = submit_market

        # Tick 1: pristine baseline marker + frozen classification (P1 crossed).
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        baseline = self.store._connection.execute(
            "SELECT baseline_position_version, baseline_time_ms, baseline_execution_count "
            "FROM box_attempt_ownership WHERE candidate_id=?",
            (source.candidate_id,),
        ).fetchone()
        self.assertEqual(tuple(baseline), (1, 0, 0))
        catchup = self.store.get_robot_candidate(candidate.candidate_id).robot_state["execution"]["box_catchup"]
        self.assertEqual((catchup["market_slots"], catchup["limit_slots"]), ([1], [2, 3, 4]))

        # Tick 2: atomic ownership of P1 MARKET + P2..P4 resting LIMIT.
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        owned = self.store.load_box_order_ownership(source.candidate_id)
        self.assertEqual([(item.role, item.slot) for item in owned],
                         [("ENTRY", 1), ("ENTRY", 2), ("ENTRY", 3), ("ENTRY", 4)])
        resting = [self.store.get_paper_limit(item.order_id.value, ACCOUNT_ID)
                   for item in owned if item.slot in {2, 3, 4}]
        self.assertEqual([(order.price, order.quantity, order.status) for order in resting], [
            (Decimal("93.2"), Decimal("2"), "open"),
            (Decimal("92.4"), Decimal("2"), "open"),
            (Decimal("91.6"), Decimal("2"), "open"),
        ])

        # Tick 3: crossed P1 fills by MARKET for its frozen quantity; the first fill
        # creates the projection at version 1 = pristine 0 + 1. Same trade as the
        # FLAT-projection variant below.
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        opened = self.store.get_robot_trade(f"robot-trade-{candidate.candidate_id}")
        self.assertIsNotNone(opened)
        self.assertEqual((opened.entry_path, opened.entry_quantity, opened.average_entry),
                         ("MIXED", Decimal("2"), Decimal("93.5")))
        self.assertEqual((opened.stop_price, opened.take_price), (Decimal("90.65"), Decimal("99.2")))
        position = self.store.get_position_projection(key)
        self.assertEqual((position.side, position.quantity.value, position.version),
                         (PositionSide.LONG, Decimal("2"), 1))
        proof = self.store.prove_box_owned_position(source.candidate_id)
        self.assertEqual(proof.entry_by_slot, (Decimal("2"), Decimal(0), Decimal(0), Decimal(0)))

    def test_box_native_grid_does_not_depend_on_impulse_observer(self):
        """The Box remains on its native grid; reversal timing is research-only."""
        data = box_snapshot()
        data["identity"]["symbol"] = SYMBOL
        source, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id,
            symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256,
            approved_at_ms=3002,
        )
        self.clock.value = 4000
        self.monitor._get_market_book = lambda symbol: _ready_book("95")
        calls = []

        def unavailable_flow(record):
            calls.append(record.candidate_id)
            return None

        self.monitor.bind_pattern_flow_observer(unavailable_flow)
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        planned = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertIn("box_catchup", planned.robot_state["execution"])
        self.assertEqual(self.store.load_box_order_ownership(source.candidate_id), ())
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        self.assertEqual(len(self.store.load_box_order_ownership(source.candidate_id)), 4)
        self.assertEqual(calls, [])

    def test_box_mixed_catchup_market_then_slot_take_cancels_untouched_entries(self):
        data = box_snapshot()
        data["identity"]["symbol"] = SYMBOL
        self.store._connection.execute(
            """INSERT INTO position_projections (
                   trading_account_id, category, symbol, position_idx, side, quantity,
                   average_entry, realized_pnl, accumulated_fee, engaged_notional,
                   sync_state, version, updated_at_ms
               ) VALUES (?, ?, ?, 0, ?, '0', NULL, '0', '0', '0', 'synced', 1, ?)""",
            (ACCOUNT_ID.value, Category.LINEAR.value, SYMBOL, PositionSide.FLAT.value, 500),
        )
        source, _ = self.store.save_box_plan_only(snapshot=data, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id,
            symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256,
            approved_at_ms=3002,
        )
        self.clock.value = 4000
        book = _ready_book("93.5")
        self.monitor._get_market_book = lambda symbol: book

        def preflight(request, identity):
            return SimpleNamespace(
                admitted=True,
                normalized_quantity=request.volume.amount / request.sizing_reference_price,
            )

        submitted = set()

        def submit_market(request, identity):
            if identity.command_id.value not in submitted:
                submitted.add(identity.command_id.value)
                quantity = request.volume.amount / request.sizing_reference_price
                self.executor._apply_fill(
                    request.symbol,
                    request.side,
                    quantity,
                    request.sizing_reference_price,
                    order_id=OrderId(f"paper-order-{identity.order_link_id}"),
                )
            return CommandResult(
                request.client_action_id.value,
                CommandResultStatus.COMPLETED,
                "completed",
                "market filled",
            )

        self.monitor._market_preflight = preflight
        self.monitor._submit_market = submit_market

        # Freeze classification, then atomically own P1 MARKET + P2..P4 LIMIT.
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        planned = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(
            planned.robot_state["execution"]["box_catchup"]["market_slots"], [1],
        )
        self.assertEqual(
            planned.robot_state["execution"]["box_catchup"]["limit_slots"], [2, 3, 4],
        )
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))

        owned = self.store.load_box_order_ownership(source.candidate_id)
        self.assertEqual(
            [(item.role, item.slot) for item in owned],
            [("ENTRY", 1), ("ENTRY", 2), ("ENTRY", 3), ("ENTRY", 4)],
        )

        # Dispatch P1 MARKET, prove it, create shared STOP + paired slot EXIT,
        # then create the OPEN Robot trade only after immediate catch-up ends.
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        opened = self.store.get_robot_trade(f"robot-trade-{candidate.candidate_id}")
        self.assertIsNotNone(opened)
        self.assertEqual(opened.entry_path, "MIXED")
        self.assertEqual(opened.entry_quantity, Decimal("2"))
        self.assertEqual(opened.average_entry, Decimal("93.5"))
        self.assertEqual(opened.stop_price, Decimal("90.65"))
        self.assertEqual(opened.take_price, Decimal("99.2"))

        protection = self.store.get_protection_projection(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        )
        self.assertEqual(protection.stop_loss, Decimal("90.65"))
        self.assertIsNone(protection.take_profit)
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop"],
        )

        ownership = self.store.load_box_order_ownership(source.candidate_id)
        exit1 = next(item for item in ownership if item.role == "EXIT" and item.slot == 1)
        exit_order = self.store.get_paper_limit(exit1.order_id.value, ACCOUNT_ID)
        self.assertEqual(exit_order.price, Decimal("99.2"))
        self.assertEqual(exit_order.quantity, Decimal("2"))
        untouched = [
            item for item in ownership if item.role == "ENTRY" and item.slot in {2, 3, 4}
        ]
        self.assertEqual(
            [self.store.get_paper_limit(item.order_id.value, ACCOUNT_ID).price for item in untouched],
            [Decimal("93.2"), Decimal("92.4"), Decimal("91.6")],
        )

        # Frozen TAKE fills only the actually-owned P1 lot. The setup is now
        # realized, so untouched P2..P4 are cancelled and cannot re-enter.
        current = self.store.get_position_projection(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        )
        execution = Execution(
            ExecutionDedupKey(ACCOUNT_ID, Category.LINEAR, ExecutionId("box-take-p1")),
            exit1.order_id,
            Symbol(SYMBOL),
            OrderSide.SELL,
            Price(Decimal("99.2")),
            Quantity(Decimal("2")),
            Decimal("0"),
            self.clock(),
        )
        projection = PositionProjectionUpdate(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0),
            PositionSide.FLAT,
            Quantity(Decimal("0")),
            None,
            Decimal("11.4"),
            Decimal("0"),
            Notional(Decimal("0")),
            "synced",
            current.version,
            self.clock(),
        )
        self.assertEqual(
            self.store.apply_paper_limit_execution_once(
                exit1.order_id, execution, projection, updated_at_ms=self.clock(),
            ).value,
            "applied",
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            (candidate.candidate_id,),
        )

        closed = self.store.get_robot_trade(opened.trade_id)
        self.assertEqual(closed.exit_reason, "TAKE")
        self.assertEqual(closed.exit_price, Decimal("99.2"))
        self.assertEqual(closed.realized_pnl_usdt, Decimal("11.4"))
        self.assertEqual(self.store.get_robot_candidate(candidate.candidate_id).status, "CLOSED")
        self.assertEqual(
            [
                self.store.get_paper_limit(item.order_id.value, ACCOUNT_ID).status
                for item in untouched
            ],
            ["cancelled", "cancelled", "cancelled"],
        )

    def _prove_real_closed_box_stop_for_stale_take(self, *, reason="STOP"):
        """Canonical SQLiteStore: Box entry, resolved STOP, CLOSED trade/candidate.

        Preserve a stale OPEN snapshot from immediately before STOP won.
        No production SQLite rows are modified; this fixture is isolated.
        """
        raw = box_snapshot()
        raw["identity"]["symbol"] = SYMBOL
        source, _ = self.store.save_box_plan_only(
            snapshot=raw, created_at_ms=3001,
        )
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256,
            approved_at_ms=3002,
        )
        self.clock.value = 4000
        self.monitor._get_market_book = lambda symbol: _ready_book("95")
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        working = self.store.get_robot_candidate(candidate.candidate_id)
        entry_ids = tuple(working.robot_state["execution"]["limit_order_ids"])
        self.executor.fill_resting_limit(
            entry_ids[0], SYMBOL, OrderSide.BUY, Decimal("2"), Decimal("94"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            (candidate.candidate_id,),
        )
        stale_open = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(stale_open.status, "OPEN")
        trade_id = f"robot-trade-{candidate.candidate_id}"
        trade = self.store.get_robot_trade(trade_id)
        self.assertIsNotNone(trade)

        # The canonical STOP obligation is an independently durably latched
        # order with a stable exact execution identity.
        self.clock.value = 4900
        obligation, _ = self.store.latch_paper_protection_obligation(
            trade_id=trade_id, protection_version=1, winning_leg="STOP",
            trigger_price=trade.stop_price, observed_exit_price=Decimal("90"),
            observed_quantity=Decimal("2"), market_event_id=f"{SYMBOL}:50:51",
            source_generation=1, source_sequence=50, source_update_id=51,
            source_event_at_ms=4950, source_matching_engine_cts_ms=4949,
            observed_bid_price=Decimal("90"), observed_ask_price=Decimal("90.1"),
            source_received_at_ms=4960, latched_at_ms=4961,
        )
        self.store.reserve_box_order_identity(
            source.candidate_id, order_id=obligation.order_id, role="EXIT", slot=0,
        )
        # STOP has already settled before this stale TAKE callback: complete
        # every remaining active order owned by the exact Box source, including
        # a resting aggregate EXIT/TAKE (not only its four ENTRY limits).
        # A foreign active limit remains a negative case, never bypassed.
        owned_ids = {
            item.order_id.value for item in
            self.store.load_box_order_ownership(source.candidate_id)
        }
        self.assertTrue(set(entry_ids) <= owned_ids)
        for active in self.store.load_active_paper_limits(
            ACCOUNT_ID, Symbol(SYMBOL),
        ):
            oid = active.order_id.value
            self.assertIn(oid, owned_ids)
            self.store.cancel_paper_limit(
                client_action_id=f"test-stop-cancel-{oid}",
                request_fingerprint=f"test-fp-{oid}", order_id=active.order_id,
                trading_account_id=ACCOUNT_ID, updated_at_ms=4980,
            )
        self.assertFalse(self.store.load_active_paper_limits(
            ACCOUNT_ID, Symbol(SYMBOL),
        ))
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        old = self.store.get_position_projection(position_key)
        self.assertEqual(old.quantity.value, Decimal("2"))
        from terminal.domain.models import ExecutionDedupKey
        stop_at = 5000
        self.store.apply_execution_once(
            Execution(
                dedup_key=ExecutionDedupKey(
                    ACCOUNT_ID, Category.LINEAR, obligation.exec_id,
                ),
                order_id=obligation.order_id, symbol=Symbol(SYMBOL),
                side=OrderSide.SELL, price=Price(Decimal("90")),
                quantity=Quantity(Decimal("2")), fee=Decimal("0"),
                exchange_timestamp_ms=stop_at,
            ),
            PositionProjectionUpdate(
                position_key=position_key, side=PositionSide.FLAT,
                quantity=Quantity(Decimal("0")), average_entry=None,
                realized_pnl=Decimal("-8"), accumulated_fee=Decimal("0"),
                engaged_notional=Notional(Decimal("0")), sync_state="synced",
                expected_version=old.version, updated_at_ms=stop_at,
            ),
        )
        dispatched = self.store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="TRIGGERED",
            next_status="DISPATCHING", expected_version=obligation.version,
            updated_at_ms=stop_at+1,
        )
        self.store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="DISPATCHING",
            next_status="RESOLVED", expected_version=dispatched.version,
            updated_at_ms=stop_at+2,
        )
        # Match the canonical Box protection finalizer's immutable tuple
        # exactly. A rounded/stale fixture percentage would mask a bug.
        close_proof = self.store.prove_box_owned_position(source.candidate_id)
        self.assertIsNotNone(close_proof.average_exit)
        self.assertGreater(close_proof.entry_notional, Decimal("0"))
        close_pct = (
            (close_proof.realized_pnl - close_proof.accumulated_fee)
            / close_proof.entry_notional * Decimal("100")
        )
        self.store.close_robot_trade(
            trade_id, exit_time_ms=close_proof.last_execution_at_ms,
            exit_price=close_proof.average_exit, exit_reason=reason,
            realized_pnl_usdt=close_proof.realized_pnl,
            realized_pnl_pct=close_pct,
            fees_costs_usdt=close_proof.accumulated_fee,
            updated_at_ms=stop_at+3,
        )
        closed = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(closed.status, "CLOSED")
        proof = self.store.prove_box_owned_position(source.candidate_id)
        self.assertEqual(proof.remaining_quantity, Decimal("0"))
        self.assertEqual(proof.entry_quantity, proof.exit_quantity)
        self.assertIn(obligation.exec_id.value, proof.execution_ids)
        # Use the same real owner store when re-entering from stale memory.
        self.monitor._store = lambda: self.store
        return stale_open, source, proof, trade_id, obligation

    def _prove_real_closed_wedge_stop_for_stale_fill(self):
        """Existing Wedge monitor entry, authoritative STOP, immutable closed lot."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        created = self.store.get_robot_candidate("candidate-1")
        order_id = created.robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), ("candidate-1",))
        stale = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(stale.status, "OPEN")
        trade_id = "robot-trade-candidate-1"
        trade = self.store.get_robot_trade(trade_id)
        self.assertIsNotNone(trade)
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        position = self.store.get_position_projection(position_key)
        self.assertEqual(position.quantity.value, trade.entry_quantity)
        stop_at = max(self.clock() + 100, trade.entry_time_ms + 100)
        exit_price = trade.stop_price
        obligation, _ = self.store.latch_paper_protection_obligation(
            trade_id=trade_id,
            protection_version=self.store.get_protection_projection(position_key).version,
            winning_leg="STOP",
            trigger_price=trade.stop_price, observed_exit_price=exit_price,
            observed_quantity=trade.entry_quantity, market_event_id="wedge-stop-10",
            source_generation=1, source_sequence=10, source_update_id=11,
            source_event_at_ms=stop_at-10, source_matching_engine_cts_ms=stop_at-11,
            observed_bid_price=exit_price, observed_ask_price=exit_price + Decimal("0.1"),
            source_received_at_ms=stop_at-5, latched_at_ms=stop_at-4,
        )
        self.store.apply_execution_once(
            Execution(
                dedup_key=ExecutionDedupKey(ACCOUNT_ID, Category.LINEAR, obligation.exec_id),
                order_id=obligation.order_id, symbol=Symbol(SYMBOL),
                side=OrderSide.SELL, price=Price(exit_price),
                quantity=Quantity(trade.entry_quantity), fee=Decimal("0"),
                exchange_timestamp_ms=stop_at,
            ),
            PositionProjectionUpdate(
                position_key=position_key, side=PositionSide.FLAT,
                quantity=Quantity(Decimal("0")), average_entry=None,
                realized_pnl=(exit_price - trade.average_entry) * trade.entry_quantity,
                accumulated_fee=position.accumulated_fee,
                engaged_notional=Notional(Decimal("0")), sync_state="synced",
                expected_version=position.version, updated_at_ms=stop_at,
            ),
        )
        dispatching = self.store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="TRIGGERED",
            next_status="DISPATCHING", expected_version=obligation.version,
            updated_at_ms=stop_at+1,
        )
        self.store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="DISPATCHING",
            next_status="RESOLVED", expected_version=dispatching.version,
            updated_at_ms=stop_at+2,
        )
        gross = (exit_price - trade.average_entry) * trade.entry_quantity
        self.store.close_robot_trade(
            trade_id, exit_time_ms=stop_at, exit_price=exit_price, exit_reason="STOP",
            realized_pnl_usdt=gross,
            realized_pnl_pct=gross / (trade.average_entry * trade.entry_quantity) * 100,
            fees_costs_usdt=position.accumulated_fee,
            updated_at_ms=stop_at+3,
        )
        self.assertEqual(self.store.get_robot_candidate(stale.candidate_id).status, "CLOSED")
        # The monitor shares this isolated owner ledger during callback injection.
        self.monitor._store = lambda: self.store
        return stale, trade_id, obligation

    def _settled_emergency_unknown_receipt(self):
        """Reproduce the VPS CLOSED L-shape with a retained pre-dispatch intent."""
        from terminal.application.command_identity import robot_emergency_close_identity
        from terminal.domain.models import Controller, Origin
        from terminal.domain.states import CommandState
        from terminal.persistence.sqlite_store import CommandRecord

        candidate, _ = self.store.create_robot_candidate(
            candidate_id="candidate-emergency", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=_l_shape_snapshot(), approved_at_ms=1, updated_at_ms=1,
        )
        key = PositionKey(ACCOUNT_ID, Category.LINEAR, candidate.symbol, 0)
        entry_order = OrderId("emergency-entry")
        self.executor._apply_fill(
            SYMBOL, OrderSide.BUY, Decimal("40"), Decimal("3.7465"), order_id=entry_order,
        )
        first, = self.store.load_executions_for_order(ACCOUNT_ID, entry_order)
        position = self.store.get_position_projection(key)
        entry_at = first.exchange_timestamp_ms
        trade_id = "robot-trade-" + candidate.candidate_id
        self.store.create_robot_trade(
            trade_id=trade_id, trading_account_id=ACCOUNT_ID, candidate_id=candidate.candidate_id,
            symbol=candidate.symbol, direction="LONG", pattern="L-shape", source_timeframe="1",
            signal_time_ms=1, entry_time_ms=entry_at, entry_path="LIMIT", actual_wv=Decimal("0.6"),
            average_entry=first.price.value, stop_price=Decimal("3.72"), take_price=Decimal("3.82"),
            entry_quantity=first.quantity.value, entry_position_version=position.version,
            created_at_ms=entry_at+2,
        )
        candidate = self.store.get_robot_candidate(candidate.candidate_id)
        action = robot_protection.emergency_close_request(candidate.candidate_id, SYMBOL).client_action_id.value
        identity = robot_emergency_close_identity(action, SYMBOL)
        intent = {
            "candidate_id": candidate.candidate_id, "account_id": "paper", "symbol": SYMBOL,
            "direction": "LONG", "entry_path": "LIMIT", "entry_order_ids": [entry_order.value],
            "entry_execution_ids": [first.dedup_key.exec_id.value], "entry_quantity": "40",
            "average_entry": "3.7465", "entry_position_version": position.version,
            "client_action_id": action, "command_id": identity.command_id.value,
            "order_link_id": identity.order_link_id, "dispatch_outcome": "UNKNOWN",
        }
        attempted = entry_at+5
        candidate = self.store.save_robot_candidate_state(
            candidate.candidate_id, status="OPEN", expected_revision=candidate.state_revision,
            updated_at_ms=attempted, robot_state={"execution": {
                "emergency_close_pending": True, "emergency_close_attempted_at_ms": attempted,
                "emergency_close_intent": intent,
            }},
        )
        order = OrderId("paper-order-" + identity.order_link_id)
        self.store.persist_command_before_submit(CommandRecord(
            identity.command_id, identity.order_link_id, ACCOUNT_ID, Category.LINEAR,
            candidate.symbol, 0, "create_market", OrderSide.SELL,
            Notional(Decimal("149.86")), None, Quantity(Decimal("40")),
            Origin.TERMINAL_MANUAL, Controller.MANUAL, CommandState.ADMITTED, 1, None,
            attempted+1, attempted+1,
        ))
        for version, previous, following in (
            (1, CommandState.ADMITTED, CommandState.SUBMITTING),
            (2, CommandState.SUBMITTING, CommandState.ACKNOWLEDGED),
        ):
            self.store.transition_command_state(
                identity.command_id, previous, following, expected_version=version,
                reason="fixture", occurred_at_ms=attempted+version+1,
                exchange_order_id=order if following is CommandState.ACKNOWLEDGED else None,
            )
        exit_at = attempted+4
        last = Execution(
            ExecutionDedupKey(ACCOUNT_ID, Category.LINEAR, ExecutionId("exact-close")),
            order, candidate.symbol, OrderSide.SELL, Price(Decimal("3.73073")),
            Quantity(Decimal("40")), Decimal("0"), exit_at,
        )
        self.store.apply_execution_once(last, PositionProjectionUpdate(
            position_key=key, side=PositionSide.FLAT, quantity=Quantity(Decimal("0")),
            average_entry=None, realized_pnl=Decimal("-0.6308"), accumulated_fee=Decimal("0"),
            engaged_notional=Notional(Decimal("0")), sync_state="synced",
            expected_version=position.version, updated_at_ms=exit_at,
        ), command_id=identity.command_id)
        self.store.transition_command_state(
            identity.command_id, CommandState.ACKNOWLEDGED, CommandState.FILLED,
            expected_version=3, reason="fixture", occurred_at_ms=exit_at+1,
        )
        self.store.close_robot_trade(
            trade_id, exit_time_ms=exit_at, exit_price=last.price.value, exit_reason="MANUAL",
            realized_pnl_usdt=Decimal("-0.6308"), realized_pnl_pct=Decimal("-0.42"),
            fees_costs_usdt=Decimal("0"), updated_at_ms=exit_at+2,
        )
        return candidate, identity, key, first, last

    def test_closed_emergency_unknown_receipt_retires_only_derived_fence(self):
        candidate, identity, key, first, last = self._settled_emergency_unknown_receipt()
        before = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(before.status, "CLOSED")
        self.assertEqual(self.store.robot_account_quarantines(ACCOUNT_ID), {})
        reader = SQLiteStore.open_reader(self.db_path)
        try:
            self.assertEqual(reader.robot_account_quarantines(ACCOUNT_ID), {})
            with reader.read_snapshot():
                self.assertEqual(reader.robot_account_quarantines(ACCOUNT_ID), {})
        finally:
            reader.close()
        self.assertEqual(self.store.get_robot_candidate(candidate.candidate_id), before)
        # A later, independent fill must not resurrect the old marker.
        self.clock.value = last.exchange_timestamp_ms + 100
        self.executor._apply_fill(
            SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("4"), order_id=OrderId("new-lot"),
        )
        self.assertEqual(self.store.robot_symbol_quarantine_candidate_ids(ACCOUNT_ID, key.symbol), ())

    def test_closed_emergency_unknown_receipt_rejects_contradictory_evidence(self):
        from dataclasses import replace
        from terminal.domain.states import CommandState

        candidate, identity, key, first, last = self._settled_emergency_unknown_receipt()
        command = self.store.get_command(identity.command_id)
        position = self.store.get_position_projection(key)
        trade = self.store.get_robot_trade("robot-trade-" + candidate.candidate_id)
        expected = (candidate.candidate_id,)
        for method, value in (
            ("get_command", None),
            ("get_command", replace(command, current_state=CommandState.UNKNOWN)),
            ("get_command", replace(command, normalized_quantity=Quantity(Decimal("39")))),
            ("get_position_projection", replace(position, version=position.version+1)),
            ("get_position_projection", replace(position, sync_state="unknown")),
            ("get_robot_trade", replace(trade, exit_time_ms=last.exchange_timestamp_ms+1)),
            ("get_robot_trade", replace(trade, entry_quantity=Decimal("39"))),
            ("load_executions_for_symbol", (first, replace(last, order_id=OrderId("foreign-close")))),
            ("load_executions_for_symbol", (first, replace(last, quantity=Quantity(Decimal("39"))))),
            ("load_executions_for_symbol", (first, replace(first, exchange_timestamp_ms=first.exchange_timestamp_ms+1), last)),
        ):
            with self.subTest(method=method, value=value), patch.object(self.store, method, return_value=value):
                self.assertEqual(self.store.robot_symbol_quarantine_candidate_ids(ACCOUNT_ID, key.symbol), expected)

    def test_box_emergency_intent_quarantines_exact_symbol_across_status(self):
        """An unproven Box EXIT-0 is durable even if candidate becomes terminal."""
        raw = box_snapshot()
        raw["identity"]["symbol"] = SYMBOL
        source, _ = self.store.save_box_plan_only(snapshot=raw, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=3002,
        )
        intent = {
            "slot": 0, "symbol": SYMBOL, "order_id": "box-emergency-unknown",
            "quantity": "2", "side": "Sell",
        }
        state = {
            "phase": "BOX_ENTRY_READY", "direction": "LONG",
            "execution": {"box_emergency_close_intent": intent},
        }
        prepared = self.store.save_robot_candidate_state(
            candidate.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=candidate.state_revision, updated_at_ms=3003,
        )
        for status in ("APPROVED", "INVALIDATED"):
            self.assertEqual(
                self.store.get_robot_candidate(candidate.candidate_id).status, status,
            )
            self.assertEqual(
                self.store.robot_symbol_quarantine_candidate_ids(ACCOUNT_ID, Symbol(SYMBOL)),
                (candidate.candidate_id,),
            )
            self.assertEqual(
                self.store.robot_account_quarantines(ACCOUNT_ID),
                {SYMBOL: (candidate.candidate_id,)},
            )
            self.assertEqual(
                self.store.robot_symbol_quarantine_candidate_ids(
                    ACCOUNT_ID, Symbol("OTHERUSDT"),
                ), (),
            )
            self.assertEqual(
                self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
            )
            if status == "APPROVED":
                self.store.save_robot_candidate_state(
                    candidate.candidate_id, status="INVALIDATED", robot_state=state,
                    expected_revision=prepared.state_revision, updated_at_ms=3005,
                )

    def test_box_emergency_intent_malformed_does_not_disappear(self):
        """Bad Box dispatch evidence cannot be treated as safe non-execution."""
        from terminal.persistence.sqlite_store import PersistenceError
        raw = box_snapshot()
        raw["identity"]["symbol"] = SYMBOL
        source, _ = self.store.save_box_plan_only(snapshot=raw, created_at_ms=3001)
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id, symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=3002,
        )
        for index, malformed_intent in enumerate(("bad", None)):
            with self.subTest(malformed_intent=malformed_intent):
                fresh = self.store.get_robot_candidate(candidate.candidate_id)
                self.store.save_robot_candidate_state(
                    candidate.candidate_id, status="APPROVED",
                    robot_state={"execution": {
                        "box_emergency_close_intent": malformed_intent,
                    }},
                    expected_revision=fresh.state_revision, updated_at_ms=3003 + index,
                )
                with self.assertRaises(PersistenceError):
                    self.store.robot_symbol_quarantine_candidate_ids(
                        ACCOUNT_ID, Symbol(SYMBOL),
                    )

    def test_unresolved_stop_obligation_quarantines_only_owned_symbol(self):
        """An UNKNOWN protection close fences its symbol even if Robot is READY."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), ("candidate-1",))
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        projection = self.store.get_protection_projection(key)
        self.assertIsNotNone(projection)
        obligation, created = self.store.latch_paper_protection_obligation(
            trade_id=trade.trade_id, protection_version=projection.version,
            winning_leg="STOP", trigger_price=trade.stop_price,
            observed_exit_price=trade.stop_price, observed_quantity=trade.entry_quantity,
            market_event_id="unresolved-stop-evt", source_generation=1,
            source_sequence=1, source_update_id=1,
            source_event_at_ms=10100, source_matching_engine_cts_ms=10099,
            observed_bid_price=trade.stop_price,
            observed_ask_price=trade.stop_price + Decimal("0.1"),
            source_received_at_ms=10101, latched_at_ms=10102,
        )
        self.assertTrue(created)
        self.assertEqual(obligation.status, "TRIGGERED")
        self.assertEqual(
            self.store.robot_symbol_quarantine_candidate_ids(
                ACCOUNT_ID, Symbol(SYMBOL),
            ),
            ("candidate-1",),
        )
        self.assertEqual(
            self.store.robot_account_quarantines(ACCOUNT_ID),
            {SYMBOL: ("candidate-1",)},
        )
        self.assertEqual(
            self.store.robot_symbol_quarantine_candidate_ids(
                ACCOUNT_ID, Symbol("OTHERUSDT"),
            ),
            (),
        )
        other = self._create_candidate("other-b", symbol="OTHERUSDT")
        same = self._create_candidate("same-a2", symbol=SYMBOL, reference_price=101.0)
        self.assertIn(
            "ROBOT_SYMBOL_QUARANTINED",
            self.monitor._pre_entry_block_reason(same),
        )
        # No arbitrary cross-symbol block is added to this symbol predicate.
        # This does NOT authorize B if the account-wide risk is unproven.
        self.assertNotIn(
            "ROBOT_SYMBOL_QUARANTINED",
            self.monitor._pre_entry_block_reason(other) or "",
        )
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )

    def test_resolved_stop_does_not_leave_historical_symbol_quarantine(self):
        """The already-settled STOP remains in history, not in active fences."""
        stale, trade_id, obligation = self._prove_real_closed_wedge_stop_for_stale_fill()
        self.assertEqual(stale.status, "OPEN")
        self.assertEqual(
            self.store.get_paper_protection_obligation(obligation.obligation_id).status,
            "RESOLVED",
        )
        self.assertEqual(
            self.store.robot_symbol_quarantine_candidate_ids(
                ACCOUNT_ID, Symbol(SYMBOL),
            ),
            (),
        )
        self.assertEqual(self.store.robot_account_quarantines(ACCOUNT_ID), {})

    def test_stale_fill_callback_after_settled_stop_keeps_peer_ready(self):
        """True late Wedge OPEN attestation has no matching OPEN trade after STOP."""
        stale, trade_id, obligation = self._prove_real_closed_wedge_stop_for_stale_fill()
        peer = self._create_candidate("peer-b", symbol="OTHERUSDT")
        old_trade = self.store.get_robot_trade(trade_id)
        old_obligation = self.store.get_paper_protection_obligation(obligation.obligation_id)
        with patch.object(
            self.store, "load_robot_candidates_for_symbol", return_value=(stale,),
        ):
            self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), ())
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )
        self.assertEqual(self.store.get_robot_trade(trade_id), old_trade)
        self.assertEqual(
            self.store.get_paper_protection_obligation(obligation.obligation_id),
            old_obligation,
        )
        self.assertEqual(self.monitor.tick(), (peer.candidate_id,))
        self.assertEqual(self.store.get_robot_candidate(peer.candidate_id).status, "APPROVED")

    def test_stale_fill_callback_with_foreign_limit_still_fences_account(self):
        """Resolved STOP cannot hide a later competing LIMIT."""
        stale, _, _ = self._prove_real_closed_wedge_stop_for_stale_fill()
        order, _ = self.store.create_paper_limit(
            client_action_id="foreign-after-stop",
            request_fingerprint="foreign-after-stop",
            order_id=OrderId("foreign-after-stop"),
            order_link_id="foreign-after-stop-link",
            trading_account_id=ACCOUNT_ID, symbol=stale.symbol,
            side=OrderSide.BUY, price=Decimal("80"), quantity=Decimal("1"),
            created_at_ms=7000,
        )
        with patch.object(
            self.store, "load_robot_candidates_for_symbol", return_value=(stale,),
        ):
            self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), ())
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )
        self.assertEqual(
            self.store.get_paper_limit(order.order_id.value, ACCOUNT_ID).status, "open",
        )

    def test_stale_fill_callback_does_not_mask_unrelated_runtime_error(self):
        """A generic exception still fences, even with a perfectly settled STOP."""
        stale, _, _ = self._prove_real_closed_wedge_stop_for_stale_fill()
        with patch.object(
            self.store, "load_robot_candidates_for_symbol", return_value=(stale,),
        ), patch.object(
            self.monitor, "_refresh_open_trade_entry_attestation",
            side_effect=RuntimeError("shared ledger failure"),
        ):
            self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), ())
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )

    def test_closed_stop_before_stale_box_take_is_no_mutation(self):
        record, source, proof, trade_id, obligation = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        fresh = self.store.get_robot_candidate(record.candidate_id)
        settled = self.store.get_robot_trade(trade_id)
        stop = self.store.get_paper_protection_obligation_for_trade(trade_id)
        actual = self.store.get_execution(ExecutionDedupKey(
            ACCOUNT_ID, Category.LINEAR, stop.exec_id,
        ))
        position = self.store.get_position_projection(PositionKey(
            ACCOUNT_ID, Category.LINEAR, record.symbol, 0,
        ))
        expected = {
            "host": record.status == "OPEN" and fresh.status == "CLOSED"
                and fresh.snapshot_sha256 == record.snapshot_sha256
                and fresh.updated_at_ms >= record.updated_at_ms,
            "source": record.signal_snapshot.get("source_box_candidate_id") == source.candidate_id
                and source.status == "BOX_PLAN_ONLY",
            "flat_proof": proof.candidate_id == source.candidate_id
                and proof.entry_quantity == proof.exit_quantity
                and proof.remaining_quantity == 0,
            "trade": settled.exit_reason == "STOP"
                and settled.exit_time_ms == proof.last_execution_at_ms
                and settled.pattern == "IKIGAI_BOX",
            "obligation": stop.status == "RESOLVED"
                and stop.winning_leg == "STOP"
                and stop.exec_id.value in proof.execution_ids,
            "execution": actual is not None
                and actual.order_id == stop.order_id
                and actual.exchange_timestamp_ms == settled.exit_time_ms,
            "projection": position.side is PositionSide.FLAT
                and position.quantity.value == 0
                and position.sync_state == "synced"
                and position.version == proof.position_version,
            "no_open_trade": not any(x.symbol == record.symbol
                for x in self.store.load_open_robot_trades(ACCOUNT_ID)),
            "no_active_candidate": not self.store.load_active_robot_candidates_for_symbol(
                ACCOUNT_ID, record.symbol),
            "no_active_limit": not self.store.load_active_paper_limits(ACCOUNT_ID, record.symbol),
            "no_unfinished_command": not any(x.symbol == record.symbol
                for x in self.store.load_unfinished_commands()),
            "no_unresolved_obligation": not any(x.symbol == record.symbol
                for x in self.store.load_unresolved_paper_protection_obligations(ACCOUNT_ID)),
        }
        self.assertTrue(all(expected.values()), expected)
        before = (
            self.store.get_robot_candidate(record.candidate_id),
            self.store.get_robot_trade(trade_id),
            self.store.get_paper_protection_obligation(obligation.obligation_id),
            self.store.get_position_projection(PositionKey(
                ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0,
            )),
        )
        self.monitor._escalate_reconciliation = Mock()
        self.monitor._release_entry_coverage = Mock()
        with (patch.object(self.store, "cancel_paper_limit") as cancel,
              patch.object(self.store, "clear_paper_protection_for_flat") as clear):
            for _ in range(2):
                self.assertTrue(self.monitor._finalize_box_take_if_flat(
                    record, source, proof,
                ))
            cancel.assert_not_called()
            clear.assert_not_called()
        self.monitor._release_entry_coverage.assert_not_called()
        self.monitor._escalate_reconciliation.assert_not_called()
        after = (
            self.store.get_robot_candidate(record.candidate_id),
            self.store.get_robot_trade(trade_id),
            self.store.get_paper_protection_obligation(obligation.obligation_id),
            self.store.get_position_projection(PositionKey(
                ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0,
            )),
        )
        self.assertEqual(before, after)
        self.assertEqual(self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY")

    def test_stale_box_take_non_stop_close_retains_fence_without_side_effects(self):
        record, source, proof, trade_id, obligation = (
            self._prove_real_closed_box_stop_for_stale_take(reason="TAKE")
        )
        original = self.store.get_robot_trade(trade_id)
        self.monitor._escalate_reconciliation = Mock()
        with (patch.object(self.store, "cancel_paper_limit") as cancel,
              patch.object(self.store, "clear_paper_protection_for_flat") as clear):
            self.assertFalse(self.monitor._finalize_box_take_if_flat(
                record, source, proof,
            ))
            cancel.assert_not_called()
            clear.assert_not_called()
        self.monitor._escalate_reconciliation.assert_called_once()
        self.assertEqual(self.store.get_robot_trade(trade_id), original)

    def test_stale_box_take_wrong_stop_economics_retains_fence(self):
        """STOP winning-leg is not enough without the immutable close tuple."""
        from dataclasses import replace
        record, source, proof, trade_id, obligation = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        store = self.store
        trade = store.get_robot_trade(trade_id)
        self.assertEqual(trade.exit_price, proof.average_exit)
        self.assertEqual(trade.realized_pnl_usdt, proof.realized_pnl)
        self.assertEqual(trade.fees_costs_usdt, proof.accumulated_fee)
        self.assertEqual(
            trade.realized_pnl_pct,
            (proof.realized_pnl - proof.accumulated_fee)
            / proof.entry_notional * Decimal("100"),
        )

        incorrect = (
            ("exit_price", {"exit_price": trade.exit_price + Decimal("0.01")}),
            ("gross_pnl", {"realized_pnl_usdt": trade.realized_pnl_usdt + Decimal("0.01")}),
            ("fees", {"fees_costs_usdt": trade.fees_costs_usdt + Decimal("0.01")}),
            ("net_percent", {"realized_pnl_pct": trade.realized_pnl_pct + Decimal("0.01")}),
            ("missing_exit_price", {"exit_price": None}),
            ("missing_net_percent", {"realized_pnl_pct": None}),
            ("missing_gross_pnl", {"realized_pnl_usdt": None}),
            ("missing_fees", {"fees_costs_usdt": None}),
        )
        candidate_before = store.get_robot_candidate(record.candidate_id)
        obligation_before = store.get_paper_protection_obligation(obligation.obligation_id)
        self.monitor._escalate_reconciliation = Mock()
        with (patch.object(store, "cancel_paper_limit") as cancel,
              patch.object(store, "clear_paper_protection_for_flat") as clear):
            for name, delta in incorrect:
                with self.subTest(mismatch=name), patch.object(
                    store, "get_robot_trade",
                    return_value=replace(trade, **delta),
                ):
                    self.monitor._escalate_reconciliation.reset_mock()
                    self.assertFalse(self.monitor._finalize_box_take_if_flat(
                        record, source, proof,
                    ))
                    self.monitor._escalate_reconciliation.assert_called_once()
                    cancel.assert_not_called()
                    clear.assert_not_called()
        self.assertEqual(store.get_robot_trade(trade_id), trade)
        self.assertEqual(store.get_robot_candidate(record.candidate_id), candidate_before)
        self.assertEqual(
            store.get_paper_protection_obligation(obligation.obligation_id),
            obligation_before,
        )

    def test_stale_box_take_invalid_economic_proof_retains_fence(self):
        """Missing, negative, non-finite or unusable notional fails closed."""
        from dataclasses import replace
        record, source, proof, trade_id, _ = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        before = self.store.get_robot_trade(trade_id)
        invalid_proofs = (
            ("missing_average_exit", replace(proof, average_exit=None)),
            ("zero_average_exit", replace(proof, average_exit=Decimal("0"))),
            ("missing_entry_notional", replace(proof, entry_notional=None)),
            ("zero_entry_notional", replace(proof, entry_notional=Decimal("0"))),
            ("negative_entry_notional", replace(proof, entry_notional=Decimal("-1"))),
            ("infinite_entry_notional", replace(proof, entry_notional=Decimal("Infinity"))),
            ("missing_realized_pnl", replace(proof, realized_pnl=None)),
            ("nan_realized_pnl", replace(proof, realized_pnl=Decimal("NaN"))),
            ("missing_accumulated_fee", replace(proof, accumulated_fee=None)),
            ("negative_fee", replace(proof, accumulated_fee=Decimal("-0.01"))),
        )
        self.monitor._escalate_reconciliation = Mock()
        with (patch.object(self.store, "cancel_paper_limit") as cancel,
              patch.object(self.store, "clear_paper_protection_for_flat") as clear):
            for name, altered in invalid_proofs:
                with self.subTest(missing=name):
                    self.monitor._escalate_reconciliation.reset_mock()
                    self.assertFalse(self.monitor._finalize_box_take_if_flat(
                        record, source, altered,
                    ))
                    self.monitor._escalate_reconciliation.assert_called_once()
                    cancel.assert_not_called()
                    clear.assert_not_called()
        self.assertEqual(self.store.get_robot_trade(trade_id), before)

    def test_stale_box_take_incomplete_stop_evidence_retains_fence(self):
        """Only exact resolved STOP + same execution + synced FLAT is inert.

        All negative variations reuse the real SQLiteStore STOP scenario, but
        inject one missing/contradicting read at a time. No fake journal writes
        and no order/protection side effects are permitted.
        """
        from dataclasses import replace
        record, source, proof, trade_id, _ = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        store = self.store
        stop = store.get_paper_protection_obligation_for_trade(trade_id)
        self.assertIsNotNone(stop)
        cases = (
            ("missing_stop_obligation", "get_paper_protection_obligation_for_trade", None),
            ("unresolved_stop_obligation", "get_paper_protection_obligation_for_trade",
             replace(stop, status="DISPATCHING")),
            ("wrong_stop_leg", "get_paper_protection_obligation_for_trade",
             replace(stop, winning_leg="TAKE")),
            ("missing_matching_stop_execution", "get_execution", None),
            ("unproven_flat_projection", "get_position_projection", None),
            ("another_active_robot_owner", "load_active_robot_candidates_for_symbol",
             (record,)),
            ("unresolved_symbol_obligation", "load_unresolved_paper_protection_obligations",
             (stop,)),
            ("unfinished_symbol_command", "load_unfinished_commands",
             (SimpleNamespace(symbol=record.symbol),)),
        )
        before_trade = store.get_robot_trade(trade_id)
        before_candidate = store.get_robot_candidate(record.candidate_id)
        self.monitor._escalate_reconciliation = Mock()
        with (patch.object(store, "cancel_paper_limit") as cancel,
              patch.object(store, "clear_paper_protection_for_flat") as clear):
            for label, method, result in cases:
                with self.subTest(evidence=label), patch.object(
                    store, method, return_value=result,
                ):
                    self.monitor._escalate_reconciliation.reset_mock()
                    self.assertFalse(self.monitor._finalize_box_take_if_flat(
                        record, source, proof,
                    ))
                    self.monitor._escalate_reconciliation.assert_called_once()
                    cancel.assert_not_called()
                    clear.assert_not_called()
        from dataclasses import replace as copy_record
        bad_proof = copy_record(proof, remaining_quantity=Decimal("1"))
        self.monitor._escalate_reconciliation.reset_mock()
        with (patch.object(store, "cancel_paper_limit") as cancel,
              patch.object(store, "clear_paper_protection_for_flat") as clear):
            self.assertFalse(self.monitor._finalize_box_take_if_flat(
                record, source, bad_proof,
            ))
            self.monitor._escalate_reconciliation.assert_called_once()
            cancel.assert_not_called()
            clear.assert_not_called()
        self.assertEqual(store.get_robot_trade(trade_id), before_trade)
        self.assertEqual(store.get_robot_candidate(record.candidate_id), before_candidate)

    def test_completed_stop_does_not_clear_preexisting_required_fence(self):
        """No-mutation stale TAKE success is not operator reconciliation."""
        record, source, proof, _, _ = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING",
            recovery_status="RECONCILIATION_REQUIRED",
            reason="prior_protection_incident",
            expected_version=runtime.version,
            updated_at_ms=8000,
        )
        self.monitor._escalate_reconciliation = Mock()
        self.assertTrue(self.monitor._finalize_box_take_if_flat(
            record, source, proof,
        ))
        after = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(after.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(after.reason, "prior_protection_incident")
        self.monitor._escalate_reconciliation.assert_not_called()

    def test_stale_box_take_mismatched_source_or_active_limit_retains_fence(self):
        record, source, proof, trade_id, obligation = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        self.monitor._escalate_reconciliation = Mock()
        from dataclasses import replace
        wrong_source = replace(source, candidate_id="wrong-box-source")
        with (patch.object(self.store, "cancel_paper_limit") as cancel,
              patch.object(self.store, "clear_paper_protection_for_flat") as clear):
            self.assertFalse(self.monitor._finalize_box_take_if_flat(
                record, wrong_source, proof,
            ))
            cancel.assert_not_called()
            clear.assert_not_called()
        self.monitor._escalate_reconciliation.assert_called_once()
        self.monitor._escalate_reconciliation.reset_mock()
        # A still-live limit prevents the read-only STOP shortcut.
        self.store.create_paper_limit(
            client_action_id="foreign-stale-stop-limit",
            request_fingerprint="foreign-stale-stop-fp",
            order_id=OrderId("foreign-stale-stop-limit"),
            order_link_id="foreign-stale-stop-link",
            trading_account_id=ACCOUNT_ID, symbol=Symbol(SYMBOL),
            side=OrderSide.BUY, price=Decimal("89"),
            quantity=Decimal("1"), created_at_ms=5200,
        )
        with (patch.object(self.store, "cancel_paper_limit") as cancel,
              patch.object(self.store, "clear_paper_protection_for_flat") as clear):
            self.assertFalse(self.monitor._finalize_box_take_if_flat(
                record, source, proof,
            ))
            cancel.assert_not_called()
            clear.assert_not_called()
        self.monitor._escalate_reconciliation.assert_called_once()
    def test_box_entry_ready_runs_four_limit_grid_into_shared_trade(self):
        source_snapshot = {
            "contract_version": 1,
            "planner_version": "runtime-test",
            "pattern": "IKIGAI_BOX",
            "environment": "PAPER",
            "execution_authorized": False,
            "attempt": 1,
            "identity": {
                "venue": "bybit", "market": "linear", "symbol": SYMBOL,
                "timeframe": "5", "direction": "LONG",
                "a_time_ms": 1000, "b_time_ms": 2000,
            },
            "decision_time_ms": 3000,
            "anchors": {"a_price": "112.94498381877023", "b_price": "100"},
            "fibonacci": {"f1": "100", "f1618": "92", "f2618": "79.05501618122977"},
            "inputs": {
                "working_quantity": "8", "tick_size": "0.01",
                "entry_fee_rate": "0", "target_fee_rate": "0",
                "stop_fee_rate": "0", "structural_stop": None,
            },
            "plan": {
                "direction": "LONG",
                "limit_prices": ["94", "93.2", "92.4", "91.6"],
                "limit_quantities": ["2", "2", "2", "2"],
                "frozen_f1": "100", "frozen_f1618": "92",
                "take_price": "99.2", "grid_spacing": "0.8",
                "stop_price": "89.6", "stop_basis": "FULL_GRID_RR_CAP",
                "environment": "PAPER", "execution_authorized": False,
                "full_position": {
                    "quantity": "8", "average_entry": "92.8",
                    "net_target_profit": "51.2", "net_stop_loss": "25.6",
                    "reward_risk": "2",
                },
                "slices": [
                    {"quantity": "2", "average_entry": "94", "net_target_profit": "10.4",
                     "net_stop_loss": "8.8", "reward_risk": "1.181818181818181818181818182"},
                    {"quantity": "2", "average_entry": "93.2", "net_target_profit": "12",
                     "net_stop_loss": "7.2", "reward_risk": "1.666666666666666666666666667"},
                    {"quantity": "2", "average_entry": "92.4", "net_target_profit": "13.6",
                     "net_stop_loss": "5.6", "reward_risk": "2.428571428571428571428571429"},
                    {"quantity": "2", "average_entry": "91.6", "net_target_profit": "15.2",
                     "net_stop_loss": "4", "reward_risk": "3.8"},
                ],
                "partial_fill_loss_upper_bound": "25.6",
                "minimum_partial_fill_rr": "1.181818181818181818181818182",
            },
        }
        self.store._connection.execute(
            """INSERT INTO position_projections (
                   trading_account_id, category, symbol, position_idx, side, quantity,
                   average_entry, realized_pnl, accumulated_fee, engaged_notional,
                   sync_state, version, updated_at_ms
               ) VALUES (?, ?, ?, 0, ?, '0', NULL, '0', '0', '0', 'synced', 1, ?)""",
            (ACCOUNT_ID.value, Category.LINEAR.value, SYMBOL, PositionSide.FLAT.value, 500),
        )
        source, _ = self.store.save_box_plan_only(
            snapshot=source_snapshot, created_at_ms=3001,
        )
        candidate, _ = self.store.handoff_box_plan_to_robot(
            source.candidate_id,
            symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256,
            approved_at_ms=3002,
        )
        self.clock.value = 4000
        self.monitor._get_market_book = lambda symbol: _ready_book("95")

        # First tick durably freezes the current 0-MARKET / 4-LIMIT catch-up plan.
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))

        # No Box entry ownership is created until protection coverage is armed.
        self.arm_granted = False
        self.assertEqual(self.monitor.tick(), ())
        refused = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertNotIn("limit_order_ids", refused.robot_state.get("execution") or {})
        self.assertEqual(self.store.load_active_paper_limits(ACCOUNT_ID, Symbol(SYMBOL)), ())
        self.arm_granted = True

        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        self.assertEqual(self.armed_entry_coverage, [SYMBOL, SYMBOL])
        ready = self.store.get_robot_candidate(candidate.candidate_id)
        order_ids = ready.robot_state["execution"]["limit_order_ids"]
        self.assertEqual(len(order_ids), 4)
        self.assertEqual(
            [self.store.get_paper_limit(order_id, ACCOUNT_ID).price for order_id in order_ids],
            [Decimal("94"), Decimal("93.2"), Decimal("92.4"), Decimal("91.6")],
        )

        self.executor.fill_resting_limit(
            order_ids[0], SYMBOL, OrderSide.BUY, Decimal("2"), Decimal("94"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            (candidate.candidate_id,),
        )
        opened = self.store.get_robot_trade(f"robot-trade-{candidate.candidate_id}")
        self.assertIsNotNone(opened)
        self.assertEqual(opened.entry_quantity, Decimal("2"))
        self.assertEqual(opened.average_entry, Decimal("94"))
        self.assertEqual(opened.stop_price, Decimal("91.4"))
        self.assertEqual(opened.take_price, Decimal("99.2"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop"],
        )

        self.executor.fill_resting_limit(
            order_ids[1], SYMBOL, OrderSide.BUY, Decimal("2"), Decimal("93.2"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            (candidate.candidate_id,),
        )
        topped_up = self.store.get_robot_trade(opened.trade_id)
        self.assertEqual(topped_up.trade_id, opened.trade_id)
        self.assertEqual(topped_up.entry_quantity, Decimal("4"))
        self.assertEqual(topped_up.average_entry, Decimal("93.6"))
        self.assertEqual(topped_up.stop_price, Decimal("91.4"))
        self.assertEqual(topped_up.take_price, Decimal("99.2"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop"],
        )

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "terminal.db"
        self.incident_dir = Path(self.temp_dir.name) / "robot_incidents"
        self.store = SQLiteStore.open(self.db_path)
        # Default admission state for every pre-existing test in this module:
        # (ROBOT_RUNNING, READY), matching what RobotRecoveryCoordinator.recover()
        # would have already established before RobotBreakoutMonitor ever ticks
        # in production. Tests covering the PAUSE/STOP/RECONCILIATION_REQUIRED
        # admission gate override this explicitly via
        # self.store.update_robot_runtime_state(...).
        self.store.initialize_robot_runtime_state(ACCOUNT_ID, updated_at_ms=1)
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode="ROBOT_RUNNING", recovery_status="READY",
            reason=None, expected_version=1, updated_at_ms=1,
        )
        self.feed = _ScriptedCandleFeed()
        self.clock = _Clock()
        self.executor = _FakeActionExecutor(self.store, ACCOUNT_ID, self.clock)
        # Entry-coverage arm (RVL-R4): granted by default; tests flip it to refuse.
        self.arm_granted = True
        self.armed_entry_coverage: list[str] = []
        self.released_entry_coverage: list[str] = []
        self.monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path),
            ACCOUNT_ID,
            get_closed_candle=self.feed,
            action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            arm_entry_coverage=self._arm_entry_coverage,
            release_entry_coverage=self.released_entry_coverage.append,
            incident_dir=self.incident_dir,
        )

    def _arm_entry_coverage(self, symbol: str) -> bool:
        self.armed_entry_coverage.append(symbol)
        return self.arm_granted

    def tearDown(self):
        # tick() runs synchronously on this (the test) thread throughout, so
        # the monitor's own lazily-opened connection was cached on this same
        # thread -- close it before the temp directory cleanup, or an
        # unclosed sqlite3 connection can keep the file locked on Windows.
        self.monitor.close()
        self.store.close()
        self.temp_dir.cleanup()

    def _create_candidate(self, candidate_id="candidate-1", *, symbol=SYMBOL, **snapshot_kwargs):
        candidate, created = self.store.create_robot_candidate(
            candidate_id=candidate_id,
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(symbol),
            status="APPROVED",
            signal_snapshot=_snapshot(symbol=symbol, **snapshot_kwargs),
            approved_at_ms=1,
            updated_at_ms=1,
        )
        self.assertTrue(created)
        return candidate

    def _create_invalid_frozen_candidate(
        self, candidate_id="faulted-a", *, symbol="BADUSDT",
    ):
        # Genuine immutable, supported Wedge snapshot. Its frozen apex
        # fails at Robot initialization before any execution intent exists.
        snapshot = _snapshot(symbol=symbol)
        snapshot["geometry"]["apex"]["valid_intersection"] = False
        candidate, created = self.store.create_robot_candidate(
            candidate_id=candidate_id, trading_account_id=ACCOUNT_ID,
            symbol=Symbol(symbol), status="APPROVED",
            signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1,
        )
        self.assertTrue(created)
        return candidate

    def _drive_to_retest_detected(self, candidate_id="candidate-1", *, push_followup_candle=True):
        """Init, breakout, retest -- reaches RETEST_DETECTED (no LIMIT submitted yet)."""
        self.monitor.tick()  # initialize
        self.feed.push(SYMBOL, _candle_at(101, high=96, low=94, close=95))
        self.monitor.tick()  # NO_TRANSITION
        self.feed.push(SYMBOL, _candle_at(102, high=106, low=97, close=105))
        self.monitor.tick()  # BREAKOUT -> WAITING_RETEST
        self.feed.push(SYMBOL, _candle_at(103, high=101, low=95, close=98))
        self.monitor.tick()  # RETEST -> RETEST_DETECTED
        record = self.store.get_robot_candidate(candidate_id)
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_RETEST_DETECTED)
        if push_followup_candle:
            # RETEST_DETECTED's first-entry freshness gate reads one more
            # closed candle (well before the default apex_index=130) before
            # it will submit the initial LIMIT on the next tick.
            self.feed.push(SYMBOL, _candle_at(104, high=99, low=97, close=98))
        return record

    def _setup_impulse_early_wedge_owner(self):
        """Original APPROVED Wedge and real PAPER store, no retest candle."""
        from dataclasses import replace
        from robot_entry_flow_evidence import CandidateBoundFlowEvidence
        from tests.test_robot_entry_limit import PostBreakoutWedgeImpulseQuoteTests

        self._create_candidate()
        self.monitor.tick()
        self.feed.push(SYMBOL, _candle_at(101, high=96, low=94, close=95))
        self.monitor.tick()
        self.feed.push(SYMBOL, _candle_at(102, high=106, low=97, close=105))
        self.monitor.tick()
        host = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(host.robot_state["phase"], "WAITING_RETEST")
        self.clock.value = T0_MS + 3 * 60_000 + 100
        now = self.clock.value

        template = PostBreakoutWedgeImpulseQuoteTests.receipt()
        proof = replace(
            template, candidate_id=host.candidate_id,
            state_revision=host.state_revision,
            symbol=SYMBOL, closed_at_ms=now - 100,
            decision_ms=now - 90,
            transition=replace(template.transition, known_at_ms=now - 90),
        )
        # The closed M1 proof must be minute-aligned, known AFTER breakout.
        proof = replace(proof, closed_at_ms=(now // 60_000) * 60_000)
        self.monitor._get_pattern_flow_evidence = lambda _record: proof
        book = NormalizedOrderBook(
            symbol=Symbol(SYMBOL),
            bids=(PriceLevel(Price(Decimal("99.0")), Quantity(Decimal("10"))),),
            asks=(PriceLevel(Price(Decimal("99.1")), Quantity(Decimal("10"))),),
            health=BookHealth.READY, received_at_ms=now - 50,
            available_depth=1,
        )
        self.monitor._get_market_book = lambda _symbol: book
        self.monitor._impulse_early_paper_enabled = True

        def robot_create_limit(req):
            self.executor.limit_calls.append(req)
            self.executor._order_counter += 1
            oid = OrderId(f"test-impulse-{self.executor._order_counter}")
            self.store.create_paper_limit(
                client_action_id=req.client_action_id.value,
                request_fingerprint=f"verified-early-{self.executor._order_counter}",
                order_id=oid, order_link_id=f"test-impulse-link-{self.executor._order_counter}",
                trading_account_id=ACCOUNT_ID,
                symbol=Symbol(req.symbol), side=req.side,
                price=req.limit_price, quantity=req.volume.amount,
                created_at_ms=self.clock(), robot_entry=True,
            )
            return PaperLimitMutationResult(
                req.client_action_id.value, CommandResultStatus.COMPLETED,
                "created", oid.value,
            )

        self.executor.create_limit = robot_create_limit
        return host, proof

    def _setup_impulse_early_l_shape_owner(self):
        """Approved L-shape, no retest yet, original PAPER execution owner."""
        from dataclasses import replace
        from robot_entry_flow_evidence import CandidateBoundFlowEvidence
        from tests.test_robot_pattern_flow_overlay import certificate, transition

        snapshot = _l_shape_snapshot()
        candidate, created = self.store.create_robot_candidate(
            candidate_id="l-shape-early-1", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1,
        )
        self.assertTrue(created)
        self.assertEqual(self.monitor.tick(), (candidate.candidate_id,))
        host = self.store.get_robot_candidate(candidate.candidate_id)
        self.assertEqual(host.robot_state["phase"], "L_SHAPE_WAITING_RETEST")
        self.clock.value = T0_MS + 9 * 60_000 + 100
        now = self.clock.value
        closed = (now // 60_000) * 60_000
        proof = replace(
            certificate(), candidate_id=host.candidate_id,
            symbol=SYMBOL, state_revision=host.state_revision,
            closed_at_ms=closed, decision_ms=closed + 10,
            transition=transition(known_at_ms=closed + 10),
        )
        self.monitor._get_pattern_flow_evidence = lambda _: proof
        self.monitor._get_market_book = lambda _: NormalizedOrderBook(
            symbol=Symbol(SYMBOL),
            bids=(PriceLevel(Price(Decimal("101.0")), Quantity(Decimal("10"))),),
            asks=(PriceLevel(Price(Decimal("101.1")), Quantity(Decimal("10"))),),
            health=BookHealth.READY, received_at_ms=self.clock.value - 10,
            available_depth=1,
        )
        self.monitor._impulse_early_paper_enabled = True
        self.monitor._impulse_l_shape_paper_enabled = True

        def robot_create_limit(request):
            self.executor.limit_calls.append(request)
            self.executor._order_counter += 1
            ordinal = self.executor._order_counter
            oid = OrderId(f"test-lshape-impulse-{ordinal}")
            self.store.create_paper_limit(
                client_action_id=request.client_action_id.value,
                request_fingerprint=f"lshape-impulse-{ordinal}",
                order_id=oid, order_link_id=f"lshape-impulse-link-{ordinal}",
                trading_account_id=ACCOUNT_ID, symbol=Symbol(request.symbol),
                side=request.side, price=request.limit_price,
                quantity=request.volume.amount, created_at_ms=self.clock(),
                robot_entry=True,
            )
            return PaperLimitMutationResult(
                request.client_action_id.value, CommandResultStatus.COMPLETED,
                "created", oid.value,
            )

        self.executor.create_limit = robot_create_limit
        return host

    def test_first_release_does_not_submit_early_l_shape(self):
        host = self._setup_impulse_early_l_shape_owner()
        self.monitor._impulse_l_shape_paper_enabled = False
        self.monitor.tick()
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate(host.candidate_id)
        self.assertNotIn("impulse_entry_intent", record.robot_state.get("execution") or {})

    def test_l_shape_early_impulse_owner_fills_and_protects_without_fake_retest(self):
        host = self._setup_impulse_early_l_shape_owner()
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        record = self.store.get_robot_candidate(host.candidate_id)
        self.assertEqual(record.robot_state["phase"], "L_SHAPE_WAITING_RETEST")
        owned = record.robot_state["execution"]
        self.assertEqual(owned["entry_mode"], "IMPULSE_EARLY_LIMIT")
        self.assertFalse(owned["impulse_entry_intent"]["trading_authorized"])
        self.assertEqual(owned["impulse_entry_intent"]["quoted_price"], "101.1")
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(len(self.executor.limit_calls), 1)

        order_id = owned["limit_order_id"]
        self.assertEqual(
            self.store.get_robot_paper_limit_by_create_action(
                ACCOUNT_ID, Symbol(SYMBOL),
                owned["impulse_entry_intent"]["client_action_id"],
            ).order_id.value, order_id,
        )
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("101.1"),
        )
        self.assertEqual(self.monitor.process_authoritative_fill(SYMBOL), (host.candidate_id,))
        trade = self.store.get_robot_trade(f"robot-trade-{host.candidate_id}")
        self.assertEqual(trade.pattern, "L-shape")
        self.assertEqual(trade.entry_quantity, Decimal("1"))
        self.assertEqual(self.store.get_robot_candidate(host.candidate_id).status, "OPEN")
        self.assertEqual(
            {name for name, _ in self.executor.protection_calls},
            {"create_stop", "create_take"},
        )

    def test_l_shape_early_impulse_unknown_submit_never_retries(self):
        host = self._setup_impulse_early_l_shape_owner()
        attempts = []
        def lost_ack(request):
            attempts.append(request)
            raise RuntimeError("lost transport acknowledgement")
        self.executor.create_limit = lost_ack
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        state = self.store.get_robot_candidate(host.candidate_id).robot_state
        self.assertIn("impulse_entry_intent", state["execution"])
        self.assertNotIn("limit_order_id", state["execution"])
        self.monitor._impulse_early_paper_enabled = False
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(len(attempts), 1)
        self.assertFalse(self.executor.protection_calls)

    def test_l_shape_early_impulse_stale_unfilled_order_is_cancelled(self):
        import robot_entry_limit
        host = self._setup_impulse_early_l_shape_owner()
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        order_id = self.store.get_robot_candidate(host.candidate_id).robot_state[
            "execution"]["limit_order_id"]
        self.clock.advance(robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS + 200)
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        self.assertEqual(self.store.get_paper_limit(order_id, ACCOUNT_ID).status, "cancelled")
        self.assertEqual(self.store.get_robot_candidate(host.candidate_id).status, "INVALIDATED")
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertFalse(self.executor.protection_calls)

    def test_l_shape_early_owner_relinks_lost_cas_without_second_order(self):
        from terminal.persistence.sqlite_store import ConcurrentUpdate

        host = self._setup_impulse_early_l_shape_owner()
        store = self.monitor._store()
        original_save = store.save_robot_candidate_state
        saves = [0]
        def lost_order_link(*args, **kwargs):
            saves[0] += 1
            if saves[0] == 2:
                raise ConcurrentUpdate("order created, candidate link CAS unavailable")
            return original_save(*args, **kwargs)
        store.save_robot_candidate_state = lost_order_link
        try:
            self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        finally:
            store.save_robot_candidate_state = original_save
        candidate = self.store.get_robot_candidate(host.candidate_id)
        intent = candidate.robot_state["execution"]["impulse_entry_intent"]
        self.assertNotIn("limit_order_id", candidate.robot_state["execution"])
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertIsNotNone(self.store.get_robot_paper_limit_by_create_action(
            ACCOUNT_ID, Symbol(SYMBOL), intent["client_action_id"],
        ))
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        candidate = self.store.get_robot_candidate(host.candidate_id)
        self.assertIn("limit_order_id", candidate.robot_state["execution"])
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_l_shape_early_limit_uses_native_admission_epoch_and_wave_expiry(self):
        from terminal.runtime.paper_runtime import PaperRuntime
        import robot_entry_limit

        host = self._setup_impulse_early_l_shape_owner()
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        candidate = self.store.get_robot_candidate(host.candidate_id)
        order_id = candidate.robot_state["execution"]["limit_order_id"]
        # Native monitor records the current READY epoch before matching.
        self.assertEqual(self.monitor.tick(), ())
        # The real runtime keeps its account-id property read-only; exercise
        # only the actual gate methods with an explicit PAPER test context.
        owner = SimpleNamespace(
            store=self.store, _account_id=ACCOUNT_ID,
            _paper_account_id=ACCOUNT_ID,
        )
        owner._robot_linked_entry_limits = (
            lambda symbol: PaperRuntime._robot_linked_entry_limits(owner, symbol)
        )
        symbol = Symbol(SYMBOL)
        self.assertIn(order_id, owner._robot_linked_entry_limits(symbol))
        active = self.store.load_active_paper_limits(ACCOUNT_ID, symbol)
        now = self.clock.value
        self.assertNotIn(order_id, PaperRuntime._robot_entry_limit_ids_fenced_by_admission(
            owner, symbol, active, event_received_at_ms=now,
        ))
        self.assertIn(order_id, PaperRuntime._robot_entry_limit_ids_fenced_by_admission(
            owner, symbol, active,
            event_received_at_ms=now + robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS + 1,
        ))

    def test_l_shape_early_impulse_partial_fill_gets_native_protection(self):
        import robot_entry_limit
        host = self._setup_impulse_early_l_shape_owner()
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        order_id = self.store.get_robot_candidate(host.candidate_id).robot_state[
            "execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.5"), Decimal("101.1"),
        )
        self.clock.advance(robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS + 200)
        self.assertEqual(self.monitor.tick(), (host.candidate_id,))
        self.assertEqual(self.store.get_paper_limit(order_id, ACCOUNT_ID).status, "cancelled")
        self.assertEqual(self.store.get_robot_candidate(host.candidate_id).status, "OPEN")
        self.assertEqual(
            {name for name, _ in self.executor.protection_calls},
            {"create_stop", "create_take"},
        )

    def test_impulse_missing_receipt_and_rr_rejection_are_distinguishable(self):
        import robot_entry_limit
        host, proof = self._setup_impulse_early_wedge_owner()
        record = self.store.get_robot_candidate(host.candidate_id)
        original = record.state_revision
        with patch.object(self.monitor, "_get_pattern_flow_evidence", return_value=None):
            with redirect_stdout(io.StringIO()) as output:
                self.assertFalse(self.monitor._advance_impulse_early_limit(record))
        self.assertIn("reason=FLOW_RECEIPT_MISSING", output.getvalue())
        with patch.object(self.monitor, "_get_pattern_flow_evidence", return_value=proof):
            with patch.object(robot_entry_limit, "build_post_breakout_wedge_impulse_limit_research",
                              side_effect=robot_entry_limit.RobotEntryLimitError(
                                  "after-fee Wedge RR below post-fill owner floor")):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertFalse(self.monitor._advance_impulse_early_limit(record))
        self.assertIn("reason=NET_RR_BELOW_FLOOR", output.getvalue())
        self.assertEqual(self.store.get_robot_candidate(host.candidate_id).state_revision, original)
        self.assertFalse(self.executor.limit_calls)
        self.assertFalse(self.executor.protection_calls)

    def test_synthetic_source_parity_to_native_protected_wedge_fill(self):
        """Drive real source certification, host binding and native entry together.

        The market transport and fills are synthetic; the observer constructs
        the receipt itself, and the existing monitor and PAPER store own entry.
        No injected pre-certified evidence reaches the monitor.
        """
        from dataclasses import replace
        from terminal.market_data.pattern_flow_observer import PatternFlowObserver
        from tests.test_robot_pattern_flow_observer import _Context, _REST
        from tests.test_robot_pattern_flow_source import PatternFlowSourceTests

        host, _unused = self._setup_impulse_early_wedge_owner()
        closed = self.clock.value // 60_000 * 60_000
        self.clock.value = closed + 5_000
        observed, recent, previous, current = PatternFlowSourceTests.source(close_ms=closed)
        observed["symbol"] = SYMBOL
        for row in recent["result"]["list"]:
            row["symbol"] = SYMBOL
        for kline in (previous, current):
            kline["result"]["symbol"] = SYMBOL
        context = _Context(observed)
        context.symbol = SYMBOL
        rest = _REST(recent, previous, current)
        observer = PatternFlowObserver(
            SimpleNamespace(list_contexts=lambda: (context,)), rest, "unused",
            clock_ms=self.clock,
            get_candidates=lambda: self.store.load_robot_candidates_by_status(
                ACCOUNT_ID, ("APPROVED", "OPEN"),
            ),
        )
        initial_book = self.monitor._get_market_book(SYMBOL)
        self.monitor._get_market_book = lambda _: replace(
            initial_book, received_at_ms=self.clock.value - 50,
        )
        self.monitor._get_pattern_flow_evidence = None
        self.monitor.bind_pattern_flow_observer(observer.get)
        try:
            self.assertIsNone(observer.get(host))
            self.assertFalse(self.monitor._advance_impulse_early_limit(host))
            self.assertEqual(self.executor.limit_calls, [])
            with patch.object(PatternFlowSourceTests, "CLOSE", closed):
                self.assertEqual(observer.once(), 1)
            self.assertEqual(len(rest.requests), 3)
            receipt = observer.get(host)
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt.candidate_id, host.candidate_id)
            self.assertEqual(receipt.state_revision, host.state_revision)
            self.assertEqual(receipt.source_kind, "BYBIT_TRIPLE_CLOSED_M1_CERTIFIED")
            self.assertEqual(self.monitor.tick(), (host.candidate_id,))
            owned = self.store.get_robot_candidate(host.candidate_id)
            self.assertEqual(owned.robot_state["phase"], "WAITING_RETEST")
            execution = owned.robot_state["execution"]
            self.assertEqual(execution["entry_mode"], "IMPULSE_EARLY_LIMIT")
            self.assertEqual(len(self.executor.limit_calls), 1)
            self.executor.fill_resting_limit(
                execution["limit_order_id"], SYMBOL, OrderSide.BUY,
                Decimal("1"), Decimal("99.1"),
            )
            self.monitor.process_authoritative_fill(SYMBOL)
            opened = self.store.get_robot_candidate(host.candidate_id)
            self.assertEqual(opened.status, "OPEN")
            self.assertEqual(
                {name for name, _ in self.executor.protection_calls},
                {"create_stop", "create_take"},
            )
            self.assertEqual(len(self.executor.limit_calls), 1)
        finally:
            observer.close()

    def test_impulse_early_limit_executes_once_and_uses_native_stop_take(self):
        host, proof = self._setup_impulse_early_wedge_owner()
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        record = self.store.get_robot_candidate(host.candidate_id)
        self.assertEqual(record.robot_state["phase"], "WAITING_RETEST")
        owned = record.robot_state["execution"]
        self.assertEqual(owned["entry_mode"], "IMPULSE_EARLY_LIMIT")
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertIs(owned["impulse_entry_intent"]["trading_authorized"], False)
        order_id = owned["limit_order_id"]
        order = self.store.get_robot_paper_limit_by_create_action(
            ACCOUNT_ID, Symbol(SYMBOL), owned["impulse_entry_intent"]["client_action_id"],
        )
        self.assertEqual(order.order_id.value, order_id)
        self.assertEqual(order.price, Decimal("99.1"))
        self.assertEqual(order.status, "open")
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(len(self.executor.limit_calls), 1)

        # Authoritative PAPER fill uses original candidate / existing STOP+TAKE.
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("99.1"),
        )
        self.monitor.process_authoritative_fill(SYMBOL)
        record = self.store.get_robot_candidate(host.candidate_id)
        self.assertEqual(record.status, "OPEN")
        self.assertTrue(any(name == "create_stop" for name, _ in self.executor.protection_calls))
        self.assertTrue(any(name == "create_take" for name, _ in self.executor.protection_calls))
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_impulse_uncertain_dispatch_is_durable_and_never_retried(self):
        host, _proof = self._setup_impulse_early_wedge_owner()
        def lost_ack(_req):
            raise RuntimeError("transport outcome unknown")
        self.executor.create_limit = lost_ack
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        candidate = self.store.get_robot_candidate(host.candidate_id)
        self.assertIn("impulse_entry_intent", candidate.robot_state["execution"])
        self.assertNotIn("limit_order_id", candidate.robot_state["execution"])
        self.monitor._impulse_early_paper_enabled = False
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.monitor.tick(), ())
        self.assertIsNone(self.store.get_robot_paper_limit_by_create_action(
            ACCOUNT_ID, Symbol(SYMBOL),
            candidate.robot_state["execution"]["impulse_entry_intent"]["client_action_id"],
        ))

    def test_expired_impulse_limit_is_cancelled_without_new_trade(self):
        import robot_entry_limit

        host, _proof = self._setup_impulse_early_wedge_owner()
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        record = self.store.get_robot_candidate(host.candidate_id)
        order_id = record.robot_state["execution"]["limit_order_id"]
        self.clock.advance(robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS + 200)
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.status, "cancelled")
        record = self.store.get_robot_candidate(host.candidate_id)
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertFalse(self.executor.protection_calls)

    def test_expired_impulse_partial_fill_is_protected_by_original_owner(self):
        import robot_entry_limit

        host, _proof = self._setup_impulse_early_wedge_owner()
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        row = self.store.get_robot_candidate(host.candidate_id)
        order_id = row.robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.5"), Decimal("99.1"),
        )
        self.clock.advance(robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS + 200)
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        row = self.store.get_robot_candidate(host.candidate_id)
        self.assertEqual(row.status, "OPEN")
        self.assertEqual(
            self.store.get_paper_limit(order_id, ACCOUNT_ID).status, "cancelled",
        )
        self.assertTrue(any(k == "create_stop" for k, _ in self.executor.protection_calls))
        self.assertTrue(any(k == "create_take" for k, _ in self.executor.protection_calls))

    def test_impulse_order_is_correlated_after_lost_candidate_link(self):
        host, _proof = self._setup_impulse_early_wedge_owner()
        native_create = self.executor.create_limit
        self.executor.create_limit = native_create
        normal_save = self.monitor._store().save_robot_candidate_state
        # The durable first intent is saved; only the post-create link CAS
        # is unavailable. Next tick must correlate action without resubmission.
        saves = [0]
        def intermittent_save(*args, **kwargs):
            saves[0] += 1
            if saves[0] == 2:
                from terminal.persistence.sqlite_store import ConcurrentUpdate
                raise ConcurrentUpdate("simulated link conflict")
            return normal_save(*args, **kwargs)
        self.monitor._store().save_robot_candidate_state = intermittent_save
        try:
            self.assertEqual(self.monitor.tick(), ("candidate-1",))
        finally:
            self.monitor._store().save_robot_candidate_state = normal_save
        c = self.store.get_robot_candidate(host.candidate_id)
        self.assertNotIn("limit_order_id", c.robot_state["execution"])
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        c = self.store.get_robot_candidate(host.candidate_id)
        self.assertIn("limit_order_id", c.robot_state["execution"])
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_unsupported_pattern_without_state_is_invalidated_once_and_unblocks_recovery(self):
        from contextlib import redirect_stdout
        import io

        from terminal.application.robot_recovery import RobotRecoveryCoordinator

        self._create_candidate(pattern="Triangle Compression")

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.monitor.tick(), ("candidate-1",))
            self.assertEqual(self.monitor.tick(), ())

        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(record.robot_state["phase"], "INVALIDATED_UNSUPPORTED_PATTERN")
        self.assertEqual(record.robot_state["pattern"], "Triangle Compression")
        self.assertIn("unsupported Robot v0.1 pattern", record.robot_state["invalidated_reason"])
        self.assertEqual(output.getvalue().count("[ROBOT CANDIDATE INVALIDATED]"), 1)
        self.assertNotIn("[ROBOT CANDIDATE ERROR]", output.getvalue())

        # reconcile_restart only sees APPROVED candidates: recovery no longer fails.
        result = RobotRecoveryCoordinator(
            self.store, ACCOUNT_ID,
            latest_geometry_index_provider=lambda candidate_id, snapshot: 100,
            clock_ms=self.clock,
        ).recover()
        self.assertEqual(result.runtime_state.recovery_status, "READY")
        self.assertEqual(result.decisions, ())

    def test_supported_pattern_invalid_immutable_geometry_is_quarantined_when_inert(self):
        # The owner P1 scope now isolates deterministic invalid *frozen*
        # M1 candidates once canonical ledger proof establishes zero effect.
        self._create_candidate(apex_index="broken")
        self.assertEqual(self.monitor.tick(), ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(
            record.robot_state["paper_quarantine"]["reason"], "FROZEN_INIT_INVALID",
        )
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )
        self.assertEqual(self.store.load_executions_for_symbol(ACCOUNT_ID, record.symbol), ())

    def test_supported_pattern_transient_initialization_error_does_not_quarantine(self):
        # Same exception class is not itself proof that immutable source is
        # corrupted. An independently valid frozen signal stays APPROVED.
        self._create_candidate()
        with patch.object(
            robot_state_machine, "initialize_state",
            side_effect=robot_state_machine.RobotStateMachineError("transient state error"),
        ):
            self.assertEqual(self.monitor.tick(), ())
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertIsNone(record.robot_state)
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )

    def _seed_finished_history(self, count):
        """``count`` CLOSED/EXPIRED/INVALIDATED candidates on other symbols."""
        for index in range(count):
            candidate_id = f"finished-{index}"
            symbol = f"OLD{index}USDT"
            self.store.create_robot_candidate(
                candidate_id=candidate_id, trading_account_id=ACCOUNT_ID, symbol=Symbol(symbol),
                status="APPROVED", signal_snapshot=_snapshot(symbol=symbol),
                approved_at_ms=1, updated_at_ms=1,
            )
            kind = index % 3
            if kind == 0:
                self.store.create_robot_trade(
                    trade_id=f"trade-{candidate_id}", trading_account_id=ACCOUNT_ID,
                    candidate_id=candidate_id, symbol=Symbol(symbol), direction="LONG",
                    pattern="Falling Wedge", source_timeframe="1", signal_time_ms=1,
                    entry_time_ms=2, entry_path="LIMIT", actual_wv=Decimal("1"),
                    average_entry=Decimal("100"), stop_price=Decimal("90"),
                    take_price=Decimal("120"), entry_quantity=Decimal("1"),
                    entry_position_version=1, created_at_ms=2,
                )
                self.store.close_robot_trade(
                    f"trade-{candidate_id}", exit_time_ms=3, exit_price=Decimal("120"),
                    exit_reason="TAKE", realized_pnl_usdt=Decimal("20"),
                    realized_pnl_pct=Decimal("20"), fees_costs_usdt=Decimal("0"),
                    updated_at_ms=3,
                )
            else:
                self.store.save_robot_candidate_state(
                    candidate_id, status=("EXPIRED", "INVALIDATED")[kind - 1],
                    robot_state={"phase": "EXPIRED_AT_APEX"}, expected_revision=0,
                    updated_at_ms=2,
                )

    def test_tick_does_not_read_finished_candidates(self):
        self._create_candidate()
        self._seed_finished_history(100)
        statuses = {r.status for r in self.store.load_robot_candidates(ACCOUNT_ID)}
        self.assertEqual(statuses, {"APPROVED", "CLOSED", "EXPIRED", "INVALIDATED"})
        # Corrupt every finished snapshot: parsing any of them would now raise.
        self.store._connection.execute(
            "UPDATE robot_candidates SET signal_snapshot_json='not json' WHERE status!='APPROVED'"
        )
        with self.assertRaises(Exception):
            self.store.load_robot_candidates(ACCOUNT_ID)

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.monitor.tick(), ("candidate-1",))
        self.assertNotIn("ERROR", output.getvalue())
        self.assertIsNotNone(self.store.get_robot_candidate("candidate-1").robot_state)

    def test_load_robot_candidates_by_status_matches_full_read(self):
        self._create_candidate("candidate-1")
        self._create_candidate("candidate-2", symbol="OTHERUSDT")
        self._seed_finished_history(6)
        full = self.store.load_robot_candidates(ACCOUNT_ID)
        for statuses in (("APPROVED",), ("CLOSED", "EXPIRED"), ("OPEN",), ("INVALIDATED", "APPROVED")):
            with self.subTest(statuses=statuses):
                self.assertEqual(
                    self.store.load_robot_candidates_by_status(ACCOUNT_ID, statuses),
                    tuple(record for record in full if record.status in statuses),
                )
        with self.assertRaises(ValueError):
            self.store.load_robot_candidates_by_status(ACCOUNT_ID, ())
        with self.assertRaises(ValueError):
            self.store.load_robot_candidates_by_status(ACCOUNT_ID, ("DONE",))

    # --- Wedge retest LIMIT owner-approved >=1.5R take/stop filter -----------------------

    def _rr_check(self, direction, *, reference, extreme, entry="1000", env=None):
        """Call the pre-placement filter directly with a planned entry of ``entry``.

        Snapshot geometry gives stop = extreme -/+ 0.1 (1% from entry 1000) and
        take = reference +/- 0.9 * 10, so ``reference`` picks the ratio.
        """
        long_side = direction == "LONG"
        snapshot = _snapshot(
            pattern="Falling Wedge" if long_side else "Rising Wedge",
            lower_touch_prices=(extreme,) if long_side else (1.0,),
            upper_touch_prices=(1.0,) if long_side else (extreme,),
            reference_price=reference, start_width=10.0,
        )
        record = SimpleNamespace(
            candidate_id="candidate-rr", symbol=Symbol(SYMBOL), signal_snapshot=snapshot,
        )
        plan = SimpleNamespace(
            direction=direction, request=SimpleNamespace(limit_price=Decimal(entry)),
        )
        environment = {"ROBOT_MIN_ENTRY_RR": env} if env is not None else {}
        with patch.dict(os.environ, environment):
            if env is None:
                os.environ.pop("ROBOT_MIN_ENTRY_RR", None)
            with redirect_stdout(io.StringIO()):
                return self.monitor._entry_rr_skip(record, plan)

    def test_entry_rr_below_threshold_is_skipped_for_long_and_short(self):
        # LONG: entry 1000, stop 990 (1% risk), take = reference + 9 -> rr = reward% / 1%.
        long_skip = self._rr_check("LONG", reference=1005.0, extreme=990.1)  # take 1014 -> 1.4
        self.assertEqual(long_skip[0], "SKIPPED_POOR_RR")
        self.assertEqual(
            {key: Decimal(value) for key, value in long_skip[1].items()},
            {
                "entry_price": Decimal("1000"), "min_rr": Decimal("1.5"),
                "stop_price": Decimal("990"), "take_price": Decimal("1014"), "rr": Decimal("1.4"),
            },
        )
        # SHORT: entry 1000, stop 1010, take = reference - 9 -> 986 -> 1.4
        short_skip = self._rr_check("SHORT", reference=995.0, extreme=1009.9)
        self.assertEqual(short_skip[0], "SKIPPED_POOR_RR")
        self.assertEqual(
            tuple(Decimal(short_skip[1][key]) for key in ("stop_price", "take_price", "rr")),
            (Decimal("1010"), Decimal("986"), Decimal("1.4")),
        )

    def test_wedge_owner_1point5_floor_both_sides_and_exact_boundary(self):
        for direction, extreme, weak_reference, valid_reference in (
            ("LONG", 990.1, 1005.9, 1006.0),  # 1.49R and exactly 1.5R
            ("SHORT", 1009.9, 994.1, 994.0),
        ):
            with self.subTest(direction=direction):
                skipped = self._rr_check(direction, reference=weak_reference, extreme=extreme)
                self.assertEqual(skipped[0], "SKIPPED_POOR_RR")
                self.assertLess(Decimal(skipped[1]["rr"]), Decimal("1.5"))
                self.assertEqual(Decimal(skipped[1]["min_rr"]), Decimal("1.5"))
                self.assertIsNone(self._rr_check(
                    direction, reference=valid_reference, extreme=extreme,
                ))

    def test_environment_cannot_lower_owner_1point5_floor_but_can_raise_it(self):
        for raw in (None, "0", "1.4", "1.6", "abc", "-1", "11", "NaN", ""):
            with self.subTest(env=raw):
                skipped = self._rr_check("LONG", reference=1006.0, extreme=990.1, env=raw)
                if raw == "1.6":
                    self.assertEqual(skipped[0], "SKIPPED_POOR_RR")
                    self.assertEqual(Decimal(skipped[1]["min_rr"]), Decimal("1.6"))
                else:
                    self.assertIsNone(skipped)
        self.assertIsNone(self._rr_check("LONG", reference=1011.0, extreme=990.1, env="2"))
        stricter = self._rr_check("LONG", reference=1011.0, extreme=990.1, env="2.5")
        self.assertEqual(stricter[0], "SKIPPED_POOR_RR")
        self.assertEqual(Decimal(stricter[1]["min_rr"]), Decimal("2.5"))

    def test_owner_bbusdt_example_is_not_rejected_solely_for_rr_1point54(self):
        from robot_market_confirmation import risk_reward_ratio
        rr = risk_reward_ratio(
            "LONG", entry_price=Decimal("0.00891976"),
            stop_price=Decimal("0.008756"), take_price=Decimal("0.009172"),
        )
        self.assertGreater(rr, Decimal("1.5"))
        self.assertGreaterEqual(rr, robot_protection.wedge_min_entry_rr())
        # Other admission and protection gates remain independent.

    def test_entry_rr_unavailable_blocks_initial_entry(self):
        # A zero-width frozen target cannot yield a valid TAKE.
        snapshot = _snapshot(
            reference_price=100.0, start_width=0.0, lower_touch_prices=(99.0,),
        )
        record = SimpleNamespace(
            candidate_id="candidate-rr", symbol=Symbol(SYMBOL), signal_snapshot=snapshot,
        )
        plan = SimpleNamespace(direction="LONG", request=SimpleNamespace(limit_price=Decimal("100")))
        with redirect_stdout(io.StringIO()) as output:
            skipped = self.monitor._entry_rr_skip(record, plan)
        self.assertEqual(skipped[0], "SKIPPED_RR_UNAVAILABLE")
        self.assertEqual(skipped[1]["entry_price"], "100")
        self.assertEqual(skipped[1]["min_rr"], "1.5")
        self.assertIn("error", skipped[1])
        self.assertIn("[ROBOT ENTRY RR UNAVAILABLE]", output.getvalue())

    def test_uncomputable_initial_entry_never_places_limit_and_terminates(self):
        for index, snapshot_kwargs in enumerate(({"start_width": 0.0}, {"lower_touch_prices": ()})):
            with self.subTest(snapshot_kwargs=snapshot_kwargs):
                candidate_id = f"invalid-{index}"
                self._create_candidate(candidate_id, **snapshot_kwargs)
                # Drive one candidate at a time. No active other owner remains
                # after invalidation, so the next case can use the same symbol.
                self._drive_to_retest_detected(candidate_id)
                with redirect_stdout(io.StringIO()):
                    self.monitor.tick()
                record = self.store.get_robot_candidate(candidate_id)
                self.assertEqual(record.status, "INVALIDATED")
                self.assertEqual(self.executor.limit_calls, [])
                self.assertEqual(self.executor.protection_calls, [])
                execution = record.robot_state["execution"]
                self.assertEqual(execution["stopped_without_entry_reason"], "SKIPPED_RR_UNAVAILABLE")
                self.assertIn("error", execution["entry_rr_filter"])
                self.assertNotIn("limit_order_id", execution)
                self.assertEqual(self.monitor.tick(), ())

    def test_zero_rr_is_skipped_even_if_threshold_configured_to_zero(self):
        skipped = self._rr_check("LONG", reference=991.0, extreme=990.1, env="0")
        self.assertEqual(skipped[0], "SKIPPED_POOR_RR")
        self.assertEqual(Decimal(skipped[1]["rr"]), Decimal("0"))
        self.assertEqual(skipped[1]["min_rr"], "1.5")

    def test_poor_rr_candidate_places_no_limit_and_is_terminated_with_reason(self):
        # start_width=1 keeps the frozen take close: rr is about 1.9 (default fixture is above 10).
        self._create_candidate(start_width=1.0)
        self._drive_to_retest_detected()
        with patch.dict(os.environ, {"ROBOT_MIN_ENTRY_RR": "10"}), \
                redirect_stdout(io.StringIO()):
            self.monitor.tick()

        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        execution = record.robot_state["execution"]
        self.assertNotIn("limit_order_id", execution)
        self.assertEqual(execution["stopped_without_entry_reason"], "SKIPPED_POOR_RR")
        details = execution["entry_rr_filter"]
        self.assertEqual(details["min_rr"], "10")
        self.assertEqual(
            sorted(details), ["entry_price", "min_rr", "rr", "stop_price", "take_price"],
        )
        self.assertLess(Decimal(details["rr"]), Decimal("10"))

    def test_rr_equal_to_threshold_still_places_the_limit(self):
        self._create_candidate(start_width=2.0)
        record = self._drive_to_retest_detected()
        plan = self.monitor._build_initial_retest_limit_plan(record, record.robot_state)
        with patch.dict(os.environ, {"ROBOT_MIN_ENTRY_RR": "10"}), redirect_stdout(io.StringIO()):
            rr = self.monitor._entry_rr_skip(record, plan)[1]["rr"]

        with patch.dict(os.environ, {"ROBOT_MIN_ENTRY_RR": rr}):
            self.monitor.tick()

        self.assertEqual(len(self.executor.limit_calls), 1)
        execution = self.store.get_robot_candidate("candidate-1").robot_state["execution"]
        self.assertIn("limit_order_id", execution)
        self.assertNotIn("entry_rr_filter", execution)

    def test_lazily_initializes_missing_robot_state_without_reading_a_candle(self):
        self._create_candidate()

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.feed.calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.state_revision, 1)
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)

    def test_retest_detected_submits_limit_on_the_next_tick(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.assertEqual(self.executor.limit_calls, [])

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.limit_calls), 1)
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.robot_state["execution"]["limit_order_id"], "test-limit-1")
        self.assertEqual(self.armed_entry_coverage, [SYMBOL])
        self.assertEqual(self.released_entry_coverage, [])

    def test_existing_pattern_flow_can_defer_wedge_entry_without_new_signal(self):
        from robot_entry_flow_evidence import (
            CandidateBoundFlowEvidence, FlowTransition,
        )
        from dataclasses import replace
        self._create_candidate()
        record = self._drive_to_retest_detected(push_followup_candle=False)
        receipt_time = 1_800_000
        positive = FlowTransition(
            known_at_ms=receipt_time, current_delta_fraction=Decimal("0.5"),
            current_price_change_bps=Decimal("10"),
            buy_wave_accelerating=True, sell_wave_accelerating=False,
            sell_impact_fading=False, buy_impact_fading=False,
            bid_refill_observed=None, ask_refill_observed=None,
            sell_absorption_candidate=None, buy_absorption_candidate=None,
        )
        receipt = CandidateBoundFlowEvidence(
            candidate_id=record.candidate_id, symbol=record.symbol.value,
            direction="LONG", state_revision=record.state_revision,
            source_kind="BYBIT_TRIPLE_CLOSED_M1_CERTIFIED",
            closed_at_ms=receipt_time, decision_ms=receipt_time,
            print_facts_sha256="a" * 64,
            source_complete=True, receipt_cutoff_proven=True,
            transport_generation_proven=True, transition=positive,
        )
        # A foreign revision cannot place the existing candidate's order.
        self.monitor.bind_pattern_flow_observer(
            lambda _: replace(receipt, state_revision=receipt.state_revision - 1),
        )
        self.feed.push(SYMBOL, _candle_at(104, high=99, low=97, close=98))
        self.clock.value = receipt_time + 500
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.store.get_robot_candidate(record.candidate_id).status, "APPROVED")

        # A missing certified observation cannot restore an old-pattern
        # entry while flow opt-in is active. A valid SAME-ID receipt admits
        # the original LIMIT owner, not a new IMPULSE_FLOW strategy.
        self.monitor._get_pattern_flow_evidence = lambda _: None
        self.feed.push(SYMBOL, _candle_at(105, high=99, low=97, close=98))
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])
        self.monitor._get_pattern_flow_evidence = lambda _: receipt
        self.feed.push(SYMBOL, _candle_at(106, high=99, low=97, close=98))
        self.assertEqual(self.monitor.tick(), (record.candidate_id,))
        self.assertEqual(len(self.executor.limit_calls), 1)
        self.assertEqual(self.executor.limit_calls[0].symbol, SYMBOL)

    def test_compatible_pattern_flow_preserves_canonical_entry_limit(self):
        from robot_entry_flow_evidence import CandidateBoundFlowEvidence, FlowTransition
        self._create_candidate()
        record = self._drive_to_retest_detected()
        self.clock.value = 1_800_500
        transition = FlowTransition(
            known_at_ms=1_800_000, current_delta_fraction=Decimal("0.4"),
            current_price_change_bps=Decimal("8"),
            buy_wave_accelerating=True, sell_wave_accelerating=False,
            sell_impact_fading=False, buy_impact_fading=False,
            bid_refill_observed=None, ask_refill_observed=None,
            sell_absorption_candidate=None, buy_absorption_candidate=None,
        )
        receipt = CandidateBoundFlowEvidence(
            candidate_id=record.candidate_id, symbol=record.symbol.value,
            direction="LONG", state_revision=record.state_revision,
            source_kind="BYBIT_TRIPLE_CLOSED_M1_CERTIFIED",
            closed_at_ms=1_800_000, decision_ms=1_800_000,
            print_facts_sha256="b" * 64, source_complete=True,
            receipt_cutoff_proven=True, transport_generation_proven=True,
            transition=transition,
        )
        self.monitor.bind_pattern_flow_observer(lambda _: receipt)
        self.assertEqual(self.monitor.tick(), (record.candidate_id,))
        self.assertEqual(len(self.executor.limit_calls), 1)
        record = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(record.robot_state["execution"]["limit_order_id"], "test-limit-1")

    def test_l_shape_retest_flow_defers_only_before_first_canonical_limit(self):
        self.monitor._impulse_l_shape_paper_enabled = True
        snap = _l_shape_snapshot()
        record, _ = self.store.create_robot_candidate(
            candidate_id="lshape-flow-1", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=snap, approved_at_ms=1, updated_at_ms=1,
        )
        state, _ = robot_l_shape.initialize_state({
            "candidate_id": record.candidate_id, "status": "APPROVED",
            "timeframe": "5", "signal_snapshot": snap,
        })
        self.store.save_robot_candidate_state(
            record.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=record.state_revision, updated_at_ms=2,
        )
        self.feed.push(
            SYMBOL, {"time_ms": T0_MS + 60_000, "high": Decimal("101"),
                     "low": Decimal("99.5"), "close": Decimal("100.4")},
        )
        self.monitor.tick()
        record = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(record.robot_state["phase"], "RETEST_DETECTED")
        # First-release scope leaves native L-shape timing unchanged.
        self.monitor._impulse_l_shape_paper_enabled = False
        self.monitor.bind_pattern_flow_observer(lambda _: None)
        self.assertTrue(self.monitor._pattern_flow_allows_entry(record))
        self.monitor._get_pattern_flow_evidence = None
        self.monitor._impulse_l_shape_paper_enabled = True
        # Exact-ID mismatch cannot create the L-shape entry order.
        from robot_entry_flow_evidence import CandidateBoundFlowEvidence
        from tests.test_robot_pattern_flow_overlay import transition
        bad = CandidateBoundFlowEvidence(
            candidate_id="wrong-owner", symbol=record.symbol.value,
            direction="LONG", state_revision=record.state_revision,
            source_kind="BYBIT_TRIPLE_CLOSED_M1_CERTIFIED",
            closed_at_ms=1_800_000, decision_ms=1_800_010,
            print_facts_sha256="a" * 64, source_complete=True,
            receipt_cutoff_proven=True, transport_generation_proven=True,
            transition=transition(known_at_ms=1_800_010),
        )
        self.clock.value = 1_800_500
        self.monitor.bind_pattern_flow_observer(lambda _: bad)
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.store.get_robot_candidate(record.candidate_id).status,
                         "APPROVED")
        self.monitor._get_pattern_flow_evidence = lambda _: None
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])
        # Only the bound original L-shape receipt may unlock the existing
        # protected 1-WV LIMIT and its ordinary STOP/TAKE lifecycle.
        from dataclasses import replace
        self.monitor._get_pattern_flow_evidence = lambda _: replace(
            bad, candidate_id=record.candidate_id,
        )
        self.assertEqual(self.monitor.tick(), (record.candidate_id,))
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_resting_entry_limit_is_never_created_without_armed_coverage(self):
        # RVL-R4: a refused arm, or no bound arm at all, leaves the candidate pre-LIMIT.
        self._create_candidate()
        self._drive_to_retest_detected()
        self.arm_granted = False

        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.armed_entry_coverage, [SYMBOL])
        execution = self.store.get_robot_candidate("candidate-1").robot_state.get("execution") or {}
        self.assertNotIn("limit_order_id", execution)

        unbound = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path), ACCOUNT_ID,
            get_closed_candle=self.feed, action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"), clock_ms=self.clock,
        )
        try:
            self.assertEqual(unbound.tick(), ())
        finally:
            unbound.close()
        self.assertEqual(self.executor.limit_calls, [])

    def test_unfilled_entry_limit_reprices_same_order_after_five_closed_candles(self):
        # Reprice mechanics only: this fixture's boundary drops 5 points, so a
        # wider STOP limit is patched in (the 1.5% limit itself is covered by
        # test_reprice_beyond_stop_limit_keeps_original_entry).
        limit = patch.object(robot_protection, "MAX_STOP_DISTANCE", Decimal("0.10"))
        limit.start()
        self.addCleanup(limit.stop)
        self._create_candidate(apex_index=130, lower_touch_prices=(89.1,))
        self._drive_to_retest_detected()
        self.monitor.tick()  # initial LIMIT; freshness index=104
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]
        initial_order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(record.robot_state["execution"]["last_limit_index"], 104)

        self.feed.push(SYMBOL, _candle_at(108, high=99, low=97, close=98))
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertEqual(self.executor.amend_calls, [])
        self.assertEqual(
            self.store.get_paper_limit(order_id, ACCOUNT_ID).price,
            initial_order.price,
        )

        self.feed.push(SYMBOL, _candle_at(109, high=99, low=90, close=92))
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.amend_calls), 1)
        amend = self.executor.amend_calls[0]
        self.assertEqual(amend.order_id, order_id)
        self.assertEqual(amend.limit_price, Decimal("91.2"))
        amended = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(amended.order_id.value, order_id)
        self.assertEqual(amended.price, Decimal("91.2"))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.robot_state["execution"]["last_limit_index"], 109)
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_poor_rr_reprice_does_not_amend_or_cancel_original_entry(self):
        # At entry 97.2, frozen TAKE 110.8 and structural STOP 95.0
        # give 6.18R (>2). After reprice to 91.2 the same extreme is on the
        # wrong side; the 10% STOP fallback gives only 2.15R (< strict 10R).
        # Keep the original admissible order, never amend to rejected terms.
        limit = patch.object(robot_protection, "MAX_STOP_DISTANCE", Decimal("0.10"))
        limit.start()
        self.addCleanup(limit.stop)
        self._create_candidate(start_width=12.0, lower_touch_prices=(95.1,))
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]
        original_price = self.store.get_paper_limit(order_id, ACCOUNT_ID).price

        self.feed.push(SYMBOL, _candle_at(109, high=99, low=90, close=92))
        with patch.dict(os.environ, {"ROBOT_MIN_ENTRY_RR": "10"}), redirect_stdout(io.StringIO()) as output:
            advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertIn("SKIPPED_POOR_RR", output.getvalue())
        self.assertEqual(self.executor.amend_calls, [])
        self.assertEqual(self.executor.cancel_calls, [])
        still_resting = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(still_resting.price, original_price)
        self.assertEqual(still_resting.status, "open")
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["execution"]["last_limit_index"], 104)

    def test_reprice_with_structure_above_entry_uses_fallback_and_amends(self):
        # Initial LIMIT with structural STOP 95.9 is within 1.5%; after the
        # reprice to 91.2 the structure is above entry, so RR is planned with
        # the 1.5% fallback (91.2 * 0.985) and the reprice is not rejected.
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]

        self.feed.push(SYMBOL, _candle_at(109, high=99, low=90, close=92))
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.amend_calls), 1)
        self.assertEqual(self.executor.amend_calls[0].limit_price, Decimal("91.2"))
        self.assertEqual(self.store.get_paper_limit(order_id, ACCOUNT_ID).price, Decimal("91.2"))
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "APPROVED")

    def test_far_structural_stop_does_not_reject_initial_entry(self):
        # Structural STOP 79.9 is ~17% below the LIMIT: RR uses the 1.5%
        # fallback and the LIMIT is placed; distance alone never rejects.
        self._create_candidate(lower_touch_prices=(80.0, 82.0))
        self._drive_to_retest_detected()
        self.monitor.tick()

        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertIn("limit_order_id", record.robot_state["execution"])
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_entry_rr_uses_structural_stop_at_limit_and_fallback_beyond(self):
        # Entry 1000: structural STOP exactly 1.5% away is used as-is; one tick
        # farther, RR is planned with the 1.5% fallback. A strict threshold
        # exposes the planned STOP in the skip details.
        for direction, at_limit, beyond, expected_stop in (
            ("LONG", 985.1, 985.0, Decimal("985")),      # 985.0 / 984.9 -> 985.000
            ("SHORT", 1014.9, 1015.0, Decimal("1015")),  # 1015.0 / 1015.1 -> 1015.000
        ):
            with self.subTest(direction=direction):
                reference = 1100.0 if direction == "LONG" else 900.0
                self.assertIsNone(self._rr_check(direction, reference=reference, extreme=at_limit))
                self.assertIsNone(self._rr_check(direction, reference=reference, extreme=beyond))
                for extreme in (at_limit, beyond):
                    skipped = self._rr_check(
                        direction, reference=reference, extreme=extreme, env="10",
                    )
                    self.assertEqual(skipped[0], "SKIPPED_POOR_RR")
                    self.assertEqual(Decimal(skipped[1]["stop_price"]), expected_stop)

    def test_unavailable_rr_reprice_does_not_amend_original_entry(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]
        original_price = self.store.get_paper_limit(order_id, ACCOUNT_ID).price

        self.feed.push(SYMBOL, _candle_at(109, high=99, low=90, close=92))
        with patch.object(self.monitor, "_frozen_prices", side_effect=ValueError("bad snapshot")), \
                redirect_stdout(io.StringIO()) as output:
            advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertIn("[ROBOT ENTRY RR UNAVAILABLE]", output.getvalue())
        self.assertEqual(self.executor.amend_calls, [])
        self.assertEqual(self.executor.cancel_calls, [])
        self.assertEqual(self.store.get_paper_limit(order_id, ACCOUNT_ID).price, original_price)
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["execution"]["last_limit_index"], 104)

    def test_unfilled_entry_limit_cancels_and_expires_at_apex(self):
        self._create_candidate(apex_index=110)
        self._drive_to_retest_detected()
        self.monitor.tick()  # initial LIMIT at freshness index=104
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]

        self.feed.push(SYMBOL, _candle_at(110, high=95, low=89, close=91))
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.cancel_calls[0].order_id, order_id)
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.status, "cancelled")
        expired = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(expired.status, "EXPIRED")
        self.assertEqual(
            expired.robot_state["phase"],
            robot_state_machine.PHASE_EXPIRED_AT_APEX,
        )
        self.assertEqual(
            expired.robot_state["execution"]["cancelled_at_apex_index"],
            110,
        )

    def test_inactive_zero_fill_entry_limit_invalidates_instead_of_hanging(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        order_id = record.robot_state["execution"]["limit_order_id"]
        self.executor.cancel_limit(PaperLimitCancelRequest(
            ClientActionId("external-cancel-simulation"),
            SYMBOL,
            order_id,
        ))

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        invalidated = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(invalidated.status, "INVALIDATED")
        self.assertEqual(
            invalidated.robot_state["execution"]["stopped_without_entry_reason"],
            "ENTRY_LIMIT_INACTIVE_BEFORE_FILL",
        )
        self.assertIsNone(
            self.store.get_robot_trade("robot-trade-candidate-1")
        )

    def test_advance_failure_records_execution_error_diagnostics(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.executor.fail_create_limit = True

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        record = self.store.get_robot_candidate("candidate-1")
        execution = record.robot_state["execution"]
        self.assertIn("boom: simulated execution failure", execution["last_execution_error"])
        self.assertEqual(execution["attempt_count"], 1)
        self.assertIsInstance(execution["last_attempt_at_ms"], int)
        self.assertGreater(execution["last_attempt_at_ms"], 0)

        # A second consecutive failure increments rather than resets the count
        # (each attempt consumes one fresh closed candle for the RETEST_DETECTED
        # freshness gate before reaching create_limit()).
        self.feed.push(SYMBOL, _candle_at(105, high=99, low=97, close=98))
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.robot_state["execution"]["attempt_count"], 2)

        # Recovery still works once the underlying failure clears.
        self.executor.fail_create_limit = False
        self.feed.push(SYMBOL, _candle_at(106, high=99, low=97, close=98))
        advanced = self.monitor.tick()
        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.limit_calls), 1)

    # -- RETEST_DETECTED first-entry freshness gate (fail-closed on staleness) --
    #
    # robot_state_machine.process_closed_candle()/resume_without_replay() both
    # treat RETEST_DETECTED as terminal (_TERMINAL_PHASES), so nothing else
    # re-validates the frozen apex once retest is detected. These tests cover
    # the gate _advance_retest_detected() now runs, once, immediately before
    # the very first entry order for a candidate.

    def test_a_current_index_before_apex_allows_initial_limit_submission(self):
        self._create_candidate(apex_index=130)  # default; well past retest_index=103
        self._drive_to_retest_detected(push_followup_candle=False)
        self.feed.push(SYMBOL, _candle_at(104, high=99, low=97, close=98))

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.limit_calls), 1)
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_RETEST_DETECTED)
        self.assertEqual(record.robot_state["execution"]["limit_order_id"], "test-limit-1")

    def test_b_current_index_equal_to_apex_expires_without_submitting(self):
        self._create_candidate(apex_index=104)
        self._drive_to_retest_detected(push_followup_candle=False)
        self.feed.push(SYMBOL, _candle_at(104, high=99, low=97, close=98))

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "EXPIRED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)
        self.assertEqual(record.robot_state["geometry_cursor"], 104)

        # Terminal: a later tick never revisits or resubmits.
        self.feed.push(SYMBOL, _candle_at(105, high=99, low=97, close=98))
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.executor.limit_calls, [])

    def test_c_current_index_past_apex_expires_without_submitting(self):
        self._create_candidate(apex_index=104)
        self._drive_to_retest_detected(push_followup_candle=False)
        self.feed.push(SYMBOL, _candle_at(110, high=99, low=97, close=98))

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "EXPIRED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)

    def test_d_unavailable_or_invalid_candle_fails_closed_without_submitting(self):
        self._create_candidate(apex_index=130)
        self._drive_to_retest_detected(push_followup_candle=False)

        # No candle queued at all.
        advanced = self.monitor.tick()
        self.assertEqual(advanced, ())
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_RETEST_DETECTED)

        # A candle whose timestamp cannot project into the frozen index space
        # (misaligned to the 1m grid) must also fail closed, not raise/crash.
        self.feed.push(SYMBOL, {
            "time_ms": T0_MS + 30_000, "high": 99, "low": 97, "close": 98,
        })
        advanced = self.monitor.tick()
        self.assertEqual(advanced, ())
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_RETEST_DETECTED)

    def test_e_restart_with_stale_retest_detected_and_no_limit_order_id_expires_not_revives(self):
        """Simulates a process restart finding a durable RETEST_DETECTED
        candidate (no execution/limit_order_id) whose frozen apex has already
        passed while the process was down -- must expire on the first tick of
        the NEW monitor instance, never submit."""

        candidate, created = self.store.create_robot_candidate(
            candidate_id="candidate-1",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            status="APPROVED",
            signal_snapshot=_snapshot(apex_index=104, current_index=100),
            approved_at_ms=1,
            updated_at_ms=1,
        )
        self.assertTrue(created)
        self.store.save_robot_candidate_state(
            "candidate-1", status="APPROVED",
            robot_state={
                "state_version": robot_state_machine.STATE_VERSION,
                "phase": robot_state_machine.PHASE_RETEST_DETECTED,
                "pattern": "Falling Wedge",
                "direction": robot_state_machine.DIRECTION_LONG,
                "geometry_cursor": 103,
                "breakout_index": 102,
                "retest_index": 103,
                "last_event": robot_state_machine.EVENT_RETEST,
            },
            expected_revision=0, updated_at_ms=1,
        )
        self.feed.push(SYMBOL, _candle_at(110, high=99, low=97, close=98))

        # A brand-new monitor instance -- nothing carried over in memory.
        restarted = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path),
            ACCOUNT_ID,
            get_closed_candle=self.feed,
            action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            arm_entry_coverage=lambda symbol: True,
        )
        try:
            advanced = restarted.tick()
        finally:
            restarted.close()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "EXPIRED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)

    def test_match_resting_orders_is_invoked_with_the_candidate_symbol(self):
        match_calls: list[str] = []
        # tearDown() closes self.monitor unconditionally -- swap it for a
        # second monitor over the same store rather than leaving two live
        # monitor objects for this one test.
        self.monitor.close()
        self.monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path),
            ACCOUNT_ID,
            get_closed_candle=self.feed,
            action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            match_resting_orders=match_calls.append,
            arm_entry_coverage=lambda symbol: True,
        )
        self._create_candidate()
        self._drive_to_retest_detected()
        self.assertEqual(match_calls, [])

        self.monitor.tick()  # submits the initial LIMIT; no resting order to match yet
        self.assertEqual(match_calls, [])

        self.monitor.tick()  # polls the now-resting LIMIT: matches first
        self.assertEqual(match_calls, [SYMBOL])

    def _expire_x2_observation_candidate(self):
        snapshot = _snapshot(apex_index=104)
        snapshot["scanner_source_timeframe"] = "1"
        snapshot["geometry"]["start_index"] = 90
        self.store.create_robot_candidate(
            candidate_id="x2-candidate", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1,
        )
        self.monitor.tick()
        self.feed.push(SYMBOL, _candle_at(104, high=101, low=99, close=100))
        self.monitor.tick()
        record = self.store.get_robot_candidate("x2-candidate")
        self.assertEqual(record.status, "EXPIRED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)
        self.assertEqual(record.robot_state["wedge_monitoring"]["status"], "PENDING")
        return record

    @staticmethod
    def _x2_observation_bar(index, *, high=101):
        return {
            **_candle_at(index, high=high, low=99, close=100),
            "geometry_index": index, "closed": True, "timeframe": "1",
        }

    def test_x2_native_first_entry_apex_expiry_retains_source_and_no_entry_audit(self):
        self.monitor._wedge_native_first_entry = True
        snapshot = _snapshot(apex_index=104)
        snapshot["scanner_source_timeframe"] = "1"
        snapshot["geometry"]["start_index"] = 90
        self.store.create_robot_candidate(
            candidate_id="native-x2", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1,
        )
        self.monitor.tick()
        before = self.store.get_robot_candidate("native-x2")
        self.assertEqual(before.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)
        self.clock.value = T0_MS + 4 * 60_000
        self.monitor.tick()
        expired = self.store.get_robot_candidate("native-x2")
        self.assertEqual(expired.status, "EXPIRED")
        self.assertEqual(expired.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)
        self.assertEqual(expired.robot_state["geometry_cursor"], before.robot_state["geometry_cursor"])
        self.assertEqual(expired.robot_state["execution"]["stopped_without_entry_reason"],
                         "WEDGE_IMPULSE_APEX_REACHED")
        self.assertEqual(expired.robot_state["wedge_monitoring"]["status"], "PENDING")
        self.assertEqual(expired.robot_state["wedge_monitoring"]["snapshot_sha256"],
                         before.snapshot_sha256)
        self.assertEqual(expired.robot_state["wedge_monitoring"]["terminal_at_ms"],
                         expired.updated_at_ms)
        self.clock.value += 60_000
        self.monitor._get_wedge_observation_candles = Mock(return_value=tuple(
            self._x2_observation_bar(i) for i in range(101, 105)
        ))
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        observed = self.store.get_robot_candidate("native-x2")
        self.assertEqual(observed.status, "EXPIRED")
        self.assertEqual(observed.robot_state["execution"], expired.robot_state["execution"])
        self.assertGreater(observed.updated_at_ms, expired.updated_at_ms)
        self.assertEqual(observed.robot_state["wedge_monitoring"]["terminal_at_ms"],
                         expired.updated_at_ms)
        self.assertEqual(observed.robot_state["wedge_monitoring"]["last_proven_index"], 104)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_x2_native_first_entry_stop_is_not_apex_observation(self):
        self.monitor._wedge_native_first_entry = True
        snapshot = _snapshot(apex_index=104)
        snapshot["scanner_source_timeframe"] = "1"
        snapshot["geometry"]["start_index"] = 90
        self.store.create_robot_candidate(
            candidate_id="stopped-native", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1,
        )
        self.monitor.tick()
        before = self.store.get_robot_candidate("stopped-native")
        self.clock.value = T0_MS + 4 * 60_000
        with patch.object(self.monitor, "_read_admission_gate", return_value=(False, True)):
            self.assertTrue(self.monitor._advance_wedge_first_targeting(before))
        stopped = self.store.get_robot_candidate("stopped-native")
        self.assertEqual(stopped.status, "INVALIDATED")
        self.assertEqual(stopped.robot_state["execution"]["stopped_without_entry_reason"],
                         "ROBOT_STOPPED before Wedge impulse")
        self.assertNotIn("wedge_monitoring", stopped.robot_state)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_x2_default_public_source_reuses_canonical_closed_candle_loader(self):
        import sys
        import pandas as pd
        from scanner_geometry_cursor import load_scanner_catchup_closed_candles

        record = self._expire_x2_observation_candidate()
        # The production loader receives a normalized frame from its own
        # PublicRadarSource. Keep the network boundary synthetic and run the
        # actual canonical cursor loader and terminal observation replay.
        frame = pd.DataFrame([
            {"time": T0_MS + (i - 100) * 60000,
             "open": 100, "high": 120 if i == 105 else 101,
             "low": 99, "close": 100}
            for i in range(100, 107)
        ])
        source = Mock()
        source.candles.return_value = frame
        factory = Mock(return_value=source)
        self.monitor.close()
        self.monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path), ACCOUNT_ID,
            get_closed_candle=self.feed, action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            get_admission_catchup_candles=load_scanner_catchup_closed_candles,
        )
        with patch.dict(sys.modules, {"bybit_api": SimpleNamespace(
            PublicRadarSource=factory,
        )}):
            self.assertTrue(self.monitor._observe_one_expired_wedge())
        factory.assert_called_once_with()
        source.candles.assert_called_once_with(SYMBOL, "1", 20)
        complete = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(complete.status, "EXPIRED")
        self.assertEqual(complete.robot_state["wedge_monitoring"]["end_reason"],
                         "WEDGE_POTENTIAL_REACHED")
        self.assertEqual(complete.robot_state["wedge_monitoring"]["last_proven_index"], 105)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_stalled_x2_observation_does_not_block_trading_ticks(self):
        record = self._expire_x2_observation_candidate()
        fetching = threading.Event()
        release = threading.Event()
        tick_during_fetch = threading.Event()

        def stalled_fetch(*args):
            fetching.set()
            release.wait(timeout=5)
            return (self._x2_observation_bar(101),)

        def trading_tick():
            if fetching.is_set() and not release.is_set():
                tick_during_fetch.set()
            return ()

        self.monitor._get_wedge_observation_candles = stalled_fetch
        self.monitor._tick_interval_s = 0.02
        with patch.object(self.monitor, "tick", side_effect=trading_tick):
            try:
                self.monitor.start()
                self.assertTrue(fetching.wait(timeout=2))
                self.assertTrue(tick_during_fetch.wait(timeout=2))
                # Stop while the fetch is still outstanding; no stale write.
                self.monitor._stop.set()
            finally:
                release.set()
                self.monitor.close()
        self.assertEqual(self.store.get_robot_candidate(record.candidate_id), record)
        self.assertFalse(self.monitor._wedge_observation_thread.is_alive())

    def test_x2_runtime_revision_change_between_final_read_and_commit_blocks_write(self):
        record = self._expire_x2_observation_candidate()
        self.monitor._get_wedge_observation_candles = Mock(
            return_value=(self._x2_observation_bar(101),),
        )
        observation_store = self.monitor._store()
        real_save = observation_store.save_robot_candidate_state

        def stop_before_commit(*args, **kwargs):
            # A different SQLite connection changes the durable runtime
            # after the observer's final read, before its writer transaction.
            self._set_admission_state("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")
            return real_save(*args, **kwargs)

        with patch.object(observation_store, "save_robot_candidate_state",
                          side_effect=stop_before_commit) as save:
            self.assertFalse(self.monitor._observe_one_expired_wedge())
        save.assert_called_once()
        self.assertEqual(self.store.get_robot_candidate(record.candidate_id), record)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_x2_observes_new_expiry_without_order_owner_and_recovers_after_restart(self):
        # A historical/legacy expiry is not retroactively made an observation.
        self._create_candidate("old-candidate", apex_index=100, current_index=100)
        self.monitor.tick()
        legacy = self.store.get_robot_candidate("old-candidate")
        self.assertNotIn("wedge_monitoring", legacy.robot_state)

        record = self._expire_x2_observation_candidate()
        self.assertEqual(self.store.load_robot_candidates_by_status(
            ACCOUNT_ID, ("APPROVED", "OPEN"),
        ), ())
        fetch = Mock(return_value=tuple(
            self._x2_observation_bar(i) for i in range(101, 105)
        ))
        self.monitor._get_wedge_observation_candles = fetch
        self.assertEqual(self.monitor.tick(), ())  # ordinary order tick does not fetch
        fetch.assert_not_called()
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        pending = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(pending.status, "EXPIRED")
        self.assertEqual(pending.robot_state["wedge_monitoring"]["last_proven_index"], 104)
        self.assertEqual(pending.robot_state["wedge_monitoring"]["status"], "PENDING")

        # A fresh monitor instance sees the same durable pending identity.
        fetch.return_value = tuple(self._x2_observation_bar(
            i, high=120 if i == 105 else 101,
        ) for i in range(105, 107))
        self.monitor.close()
        self.monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path), ACCOUNT_ID,
            get_closed_candle=self.feed, action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"), clock_ms=self.clock,
            get_wedge_observation_candles=fetch,
        )
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        final = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(final.status, "EXPIRED")
        self.assertEqual(final.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)
        self.assertEqual(final.robot_state["geometry_cursor"], 104)
        self.assertEqual(final.robot_state["wedge_monitoring"]["last_proven_index"], 105)
        self.assertEqual(final.robot_state["wedge_monitoring"]["end_reason"], "WEDGE_POTENTIAL_REACHED")
        self.assertEqual(final.robot_state["wedge_monitoring"]["status"], "COMPLETE")
        self.assertEqual(final.snapshot_sha256, record.snapshot_sha256)
        self.assertFalse(self.monitor._observe_one_expired_wedge())
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args.args[2], 104)
        self.assertEqual(self.store.get_robot_candidate("old-candidate"), legacy)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.cancel_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_x2_expired_observation_rejects_gaps_and_ends_only_after_x2(self):
        record = self._expire_x2_observation_candidate()
        fetch = Mock(return_value=(self._x2_observation_bar(102),))
        self.monitor._get_wedge_observation_candles = fetch
        self.assertFalse(self.monitor._observe_one_expired_wedge())
        self.assertEqual(self.store.get_robot_candidate(record.candidate_id), record)
        # START=90, APEX=104, X2=118. Equality is still live.
        fetch.return_value = tuple(self._x2_observation_bar(i) for i in range(101, 119))
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        pending = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(pending.robot_state["wedge_monitoring"]["last_proven_index"], 118)
        self.assertEqual(pending.robot_state["wedge_monitoring"]["status"], "PENDING")
        fetch.return_value = (self._x2_observation_bar(119),)
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        final = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(final.status, "EXPIRED")
        self.assertEqual(final.robot_state["wedge_monitoring"]["end_reason"], "WEDGE_X2_EXCEEDED")
        self.assertEqual(self.executor.limit_calls, [])

    def _close_x2_wedge(self, candidate_id, exit_reason):
        # Isolated persistence fixture: the closure caller supplies the
        # canonical settled trade evidence, as in close_robot_trade's contract.
        snapshot = _snapshot(apex_index=104, symbol=candidate_id.upper()+"USDT")
        snapshot["scanner_source_timeframe"] = "1"
        snapshot["geometry"]["start_index"] = 90
        symbol = Symbol(snapshot["symbol"])
        self.store.create_robot_candidate(
            candidate_id=candidate_id, trading_account_id=ACCOUNT_ID,
            symbol=symbol, status="APPROVED", signal_snapshot=snapshot,
            approved_at_ms=1, updated_at_ms=1,
        )
        self.store.save_robot_candidate_state(
            candidate_id, status="APPROVED",
            robot_state={"phase": "RETEST_DETECTED", "geometry_cursor": 103,
                         "execution": {"limit_order_id": "original-limit"}},
            expected_revision=0, updated_at_ms=2,
        )
        trade_id = "trade-"+candidate_id
        self.store.create_robot_trade(
            trade_id=trade_id, trading_account_id=ACCOUNT_ID,
            candidate_id=candidate_id, symbol=symbol, direction="LONG",
            pattern="Falling Wedge", source_timeframe="1", signal_time_ms=1,
            entry_time_ms=2, entry_path="LIMIT", actual_wv=Decimal("1"),
            average_entry=Decimal("100"), stop_price=Decimal("90"),
            take_price=Decimal("118"), entry_quantity=Decimal("1"),
            entry_position_version=1, created_at_ms=2,
        )
        price = Decimal("90") if exit_reason == "STOP" else Decimal("118")
        gross = price - Decimal("100")
        close_args = dict(
            exit_time_ms=3, exit_price=price, exit_reason=exit_reason,
            realized_pnl_usdt=gross, realized_pnl_pct=gross,
            fees_costs_usdt=Decimal("0.1"), updated_at_ms=3,
        )
        trade, changed = self.store.close_robot_trade(trade_id, **close_args)
        self.assertTrue(changed)
        before = self.store.get_robot_candidate(candidate_id)
        self.assertEqual(self.store.close_robot_trade(trade_id, **close_args), (trade, False))
        self.assertEqual(self.store.get_robot_candidate(candidate_id), before)
        return trade, before

    def test_x2_retains_new_stop_source_without_changing_closed_trade(self):
        trade, closed = self._close_x2_wedge("stopped", "STOP")
        _, take_closed = self._close_x2_wedge("taken", "TAKE")
        self.assertEqual(closed.status, "CLOSED")
        marker = closed.robot_state["wedge_monitoring"]
        self.assertEqual(marker["closed_trade_id"], trade.trade_id)
        self.assertEqual(marker["closed_exit_time_ms"], trade.exit_time_ms)
        self.assertEqual(marker["closed_exit_reason"], "STOP")
        self.assertEqual(marker["snapshot_sha256"], closed.snapshot_sha256)
        self.assertNotIn("wedge_monitoring", take_closed.robot_state)
        self.assertEqual(self.store.load_robot_candidates_by_status(
            ACCOUNT_ID, ("APPROVED", "OPEN"),
        ), ())
        fetch = Mock(return_value=tuple(self._x2_observation_bar(
            i, high=120 if i == 105 else 101,
        ) for i in range(101, 107)))
        self.monitor._get_wedge_observation_candles = fetch
        self.assertTrue(self.monitor._observe_one_expired_wedge())
        final = self.store.get_robot_candidate(closed.candidate_id)
        self.assertEqual(final.status, "CLOSED")
        self.assertEqual(final.robot_state["execution"], closed.robot_state["execution"])
        self.assertEqual(final.robot_state["geometry_cursor"], 103)
        self.assertEqual(final.robot_state["wedge_monitoring"]["end_reason"], "WEDGE_POTENTIAL_REACHED")
        self.assertEqual(self.store.get_robot_trade(trade.trade_id), trade)
        self.assertEqual(self.store.get_robot_candidate(take_closed.candidate_id), take_closed)
        self.assertFalse(self.monitor._observe_one_expired_wedge())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_x2_retains_catapult_only_with_canonical_historical_close_proof(self):
        trade, closed = self._close_x2_wedge("catapulted", "CATAPULT_FULL")
        marker = closed.robot_state["wedge_monitoring"]
        self.assertEqual(marker["closed_trade_id"], trade.trade_id)
        self.assertEqual(marker["closed_exit_reason"], "CATAPULT_FULL")
        fetch = Mock(return_value=tuple(self._x2_observation_bar(
            i, high=120 if i == 105 else 101,
        ) for i in range(101, 107)))
        self.monitor._get_wedge_observation_candles = fetch
        # The isolated closure fixture deliberately lacks a real filled
        # catapult command. It must not be sufficient for observation.
        self.assertFalse(self.monitor._observe_one_expired_wedge())
        fetch.assert_not_called()
        self.assertEqual(self.store.get_robot_candidate(closed.candidate_id), closed)
        from terminal.application.robot_manual_close_proof import RobotManualCloseEvidence
        with patch(
            "terminal.application.robot_manual_close_proof.load_historical_robot_catapult_close",
            return_value=RobotManualCloseEvidence(
                trade.exit_time_ms, trade.exit_price, trade.realized_pnl_usdt,
                trade.realized_pnl_pct, trade.fees_costs_usdt,
            ),
        ) as proof:
            self.assertTrue(self.monitor._observe_one_expired_wedge())
            proof.assert_called_once_with(self.monitor._store(), trade.trade_id)
        final = self.store.get_robot_candidate(closed.candidate_id)
        self.assertEqual(final.status, "CLOSED")
        self.assertEqual(final.robot_state["wedge_monitoring"]["end_reason"], "WEDGE_POTENTIAL_REACHED")
        self.assertEqual(self.store.get_robot_trade(trade.trade_id), trade)
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])

    def test_candidate_expires_at_apex_without_submitting_a_limit(self):
        self._create_candidate(apex_index=100, current_index=100)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "EXPIRED")
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_EXPIRED_AT_APEX)
        self.assertEqual(self.executor.limit_calls, [])

        self.monitor.tick()
        self.assertEqual(self.feed.calls, [])

    def test_full_limit_fill_creates_protected_trade(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("97"))
        # Ground truth for the D2.3 ownership attestation: whatever the
        # authoritative position projection actually is right after the
        # fill, before _finalize_trade() reads it again for entry_quantity/
        # entry_position_version.
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        entry_projection = self.store.get_position_projection(position_key)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("1"))
        self.assertEqual(trade.average_entry, Decimal("97"))
        # D2.3 ownership attestation (owner-frozen convention): must be
        # exactly the authoritative projection's own quantity/version, not
        # any derived or re-guessed value.
        self.assertEqual(trade.entry_quantity, entry_projection.quantity.value)
        self.assertEqual(trade.entry_position_version, entry_projection.version)
        # Trade entry time must be the exact first immutable Robot fill time;
        # the monitor's later local clock is only the record creation time.
        owned_fills = self.store.load_executions_for_order(
            ACCOUNT_ID, OrderId(order_id),
        )
        self.assertTrue(owned_fills)
        self.assertEqual(
            trade.entry_time_ms,
            min(fill.exchange_timestamp_ms for fill in owned_fills),
        )
        self.assertGreaterEqual(trade.created_at_ms, trade.entry_time_ms)
        # structural_extreme = min(counted lower_touch_points) = 96.0; tick=0.1
        # -> candidate stop = 95.9; distance (97-95.9)/97 = 0.0113 <= 1.5% -> structural, not fallback.
        self.assertEqual(trade.stop_price, Decimal("95.9"))
        # reference=100, start_width=20 -> target=120 (Falling Wedge/LONG -> UP); take = 100 + 20*0.9 = 118.
        self.assertEqual(trade.take_price, Decimal("118"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

        # Once OPEN, the outer tick() loop skips this candidate entirely.
        self.monitor.tick()
        self.assertEqual(len(self.executor.protection_calls), 2)

    def test_existing_open_owner_blocks_first_limit_without_invalidating_candidate(self):
        self._create_candidate(candidate_id="owner")
        self._drive_to_retest_detected("owner")
        self.monitor.tick()
        owner_order_id = self.store.get_robot_candidate("owner").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            owner_order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        self.monitor.tick()
        self.assertEqual(self.store.get_robot_candidate("owner").status, "OPEN")

        self._create_candidate(candidate_id="candidate-2", reference_price=101.0)
        self._drive_to_retest_detected("candidate-2")
        prior_limit_count = len(self.executor.limit_calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertEqual(len(self.executor.limit_calls), prior_limit_count)
        blocked = self.store.get_robot_candidate("candidate-2")
        self.assertEqual(blocked.status, "APPROVED")
        self.assertNotIn("limit_order_id", blocked.robot_state.get("execution") or {})


    def test_second_same_symbol_candidate_never_gets_a_competing_working_entry(self):
        self._create_candidate(candidate_id="candidate-a")
        self._drive_to_retest_detected("candidate-a")
        self.monitor.tick()
        first = self.store.get_robot_candidate("candidate-a")
        self.assertEqual(first.robot_state["execution"]["limit_order_id"], "test-limit-1")

        candidate_b = self._create_candidate(
            candidate_id="candidate-b", reference_price=101.0,
        )
        # Seed candidate-b at the same already-proven RETEST_DETECTED point
        # without replaying the shared-symbol candle feed: candidate-a now
        # legitimately consumes that same latest candle too while maintaining
        # its working LIMIT, whereas production's provider is non-consuming.
        state_b = dict(first.robot_state)
        state_b.pop("execution", None)
        self.store.save_robot_candidate_state(
            candidate_b.candidate_id,
            status="APPROVED",
            robot_state=state_b,
            expected_revision=candidate_b.state_revision,
            updated_at_ms=self.clock(),
        )
        # Both same-symbol candidates observe the same latest closed candle in
        # production; the FIFO test feed needs one identical copy per reader.
        followup = _candle_at(105, high=99, low=97, close=98)
        self.feed.push(SYMBOL, followup)
        self.feed.push(SYMBOL, dict(followup))
        prior_limit_count = len(self.executor.limit_calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-b",))
        self.assertEqual(len(self.executor.limit_calls), prior_limit_count)
        blocked = self.store.get_robot_candidate("candidate-b")
        self.assertEqual(blocked.status, "INVALIDATED")
        self.assertIn(
            "FOREIGN_WORKING_ORDER_PRESENT_BEFORE_ROBOT_ENTRY",
            blocked.robot_state["execution"]["stopped_without_entry_reason"],
        )
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(
            (runtime.mode, runtime.recovery_status),
            ("ROBOT_RUNNING", "READY"),
        )

    def test_foreign_fill_race_is_never_adopted_or_blind_closed(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate(
            "candidate-1"
        ).robot_state["execution"]["limit_order_id"]

        # Simulate a manual fill landing after Robot submitted its LIMIT but
        # before Robot's own LIMIT fill is finalized. No monitor tick occurs
        # between the two fills: this is the narrow race the pre-entry gate
        # alone cannot prevent.
        self.executor._apply_fill(
            SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("80"),
            order_id=OrderId("manual-race-order"),
        )
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(self.executor.protection_calls, [])
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(
            (runtime.mode, runtime.recovery_status),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
        )
        self.assertIn("ROBOT_ENTRY_OWNERSHIP_MISMATCH", runtime.reason)
        projection = self.store.get_position_projection(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        )
        self.assertEqual(projection.quantity.value, Decimal("2"))
    def test_duplicate_owner_race_during_protection_failure_never_blind_closes(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))
        self.executor.fail_create_stop = True

        with patch.object(
            RobotBreakoutMonitor,
            "_active_other_owner_candidate_ids",
            side_effect=[(), ("candidate-owner",)],
        ):
            advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "APPROVED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertNotIn("full_close", [name for name, _ in self.executor.protection_calls])
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(
            (runtime.mode, runtime.recovery_status),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
        )
        self.assertIn("candidate-owner", runtime.reason)

    def test_batusdt_like_wrong_side_structural_extreme_falls_back_and_protects(self):
        """Regression for the real BATUSDT PAPER acceptance defect: the frozen
        structural extreme (lower_touch_points) can end up on the wrong side
        of -- or equal to -- the actual fill's average_entry by the time the
        LIMIT fills (retest slippage, later touches). structural_stop() must
        fall back to the 1.5% non-Box distance rather than raise, so the filled
        position still gets a valid STOP/TAKE and a robot_trade, instead of
        being left open and unprotected. The pre-entry limit check passed at
        the LIMIT price; only the actual fill moved the structure out."""
        # lower_touch_points min = 96.0 -- within 1.5% of the LIMIT, but above
        # the 81 fill price used below: "structural candidate on the wrong side".
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        # Post-fill fallback: entry * (1 - 1.5%) = 81 * 0.985 = 79.785, not
        # the (invalid, above-entry) structural candidate 96.0 - 0.1 = 95.9.
        self.assertEqual(trade.stop_price, Decimal("79.785"))
        self.assertLess(trade.stop_price, trade.average_entry)
        self.assertEqual(trade.take_price, Decimal("118"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.LONG)

    def test_post_fill_rr_below_two_keeps_protected_owned_trade_without_emergency_close(self):
        """Below-2R after a real fill is a recorded economics exception,
        NEVER evidence that proven STOP/TAKE failed. The exact fill remains an
        OPEN Robot trade (no phantom exit, no second Market command).
        """
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate(
            "candidate-1"
        ).robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81")
        )
        with patch.object(
            RobotBreakoutMonitor, "_frozen_prices",
            return_value=(Decimal("80"), Decimal("82")),
        ):
            self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_quantity, Decimal("1"))
        self.assertEqual(trade.average_entry, Decimal("81"))
        self.assertIsNone(trade.exit_time_ms)
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )
        exception = record.robot_state["execution"]["post_fill_policy_exception"]
        self.assertEqual(exception["reason"], "POST_FILL_NET_RR_BELOW_2")
        self.assertLess(Decimal(exception["actual_net_rr"]), Decimal("2"))
        self.assertEqual(
            self.store.get_position_projection(
                PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
            ).side,
            PositionSide.LONG,
        )
        self.monitor.tick()  # OPEN does not retry a Market close.
        self.assertNotIn("full_close", [n for n, _ in self.executor.protection_calls])

    def test_post_fill_low_rr_requires_confirmed_active_protection_not_just_prices(self):
        """A stale/unconfirmed STOP/TAKE projection must not create OPEN ownership."""
        from dataclasses import replace
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate(
            "candidate-1"
        ).robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81")
        )
        # The monitor owns a distinct thread-local SQLiteStore connection;
        # patching the fixture writer connection does not affect its reads.
        monitor_store = self.monitor._store()
        original = monitor_store.get_protection_projection

        def unconfirmed_after_submit(key):
            projection = original(key)
            if (projection is not None and projection.stop_loss is not None
                    and projection.take_profit is not None):
                return replace(projection, status="unknown")
            return projection

        with patch.object(
            RobotBreakoutMonitor, "_frozen_prices",
            return_value=(Decimal("80"), Decimal("82")),
        ), patch.object(
            monitor_store, "get_protection_projection",
            side_effect=unconfirmed_after_submit,
        ):
            self.monitor.tick()
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(
            self.store.get_robot_candidate("candidate-1").status,
            "INVALIDATED",
        )
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take", "full_close"],
        )

    def test_aioz_short_fee_aware_actual_fill_rr_regression(self):
        """Durable short fill and post-fill 1.5% fallback must not pass 2:1."""
        rr = robot_protection.post_fill_net_rr(
            "SHORT",
            average_entry=Decimal("0.09599739878"),
            quantity=Decimal("2618"),
            entry_fee=Decimal("0.150792714"),
            stop_price=Decimal("0.09743735976"),
            take_price=Decimal("0.09299934035"),
        )
        self.assertGreater(rr, Decimal("1.85"))
        self.assertLess(rr, Decimal("2"))

    def test_pre_plan_exception_after_fill_triggers_emergency_close(self):
        """Any ordinary exception in the post-fill region BEFORE
        build_protection_plan() is even reached (here: _frozen_prices()) must
        fail closed exactly like a plan-validation error does -- the whole
        derive-build-submit region is one fail-closed unit."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        with patch.object(
            RobotBreakoutMonitor, "_frozen_prices",
            side_effect=RuntimeError("boom: pre-plan derivation failure"),
        ):
            advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual([name for name, _ in self.executor.protection_calls], ["full_close"])
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)

    def test_submit_initial_protection_raises_triggers_emergency_close(self):
        """A raised exception during submission (not just a non-COMPLETED
        result) must also fail closed, never leave the fill open."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        self.executor.fail_create_stop = True
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual([name for name, _ in self.executor.protection_calls], ["full_close"])
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)

        incidents = load_recent_robot_incidents(incident_dir=self.incident_dir)
        matching = [
            item for item in incidents
            if item["incident_type"] == "ROBOT_PROTECTION_EMERGENCY_CLOSE"
            and item["candidate_id"] == "candidate-1"
            and item["stage"] == "initial_protection"
        ]
        self.assertEqual(len(matching), 1)
        incident = matching[0]
        self.assertEqual(incident["reason_code"], "INITIAL_PROTECTION_FAILURE")
        self.assertEqual(incident["symbol"], SYMBOL)
        self.assertEqual(incident["pattern"], "Falling Wedge")
        self.assertEqual(incident["error_class"], "RuntimeError")
        self.assertEqual(incident["selected_recovery_action"], "EMERGENCY_CLOSE")
        self.assertEqual(
            incident["facts"],
            {
                "age_ms": None,
                "deadline_at_ms": None,
                "intended_stop_crossed": None,
                "market_data_authoritative": None,
                "stop_proven": False,
                "take_proven": False,
            },
        )
        self.assertNotIn("simulated protection submission failure", str(incident))

    def _place_legacy_unfiltered_limit(self):
        """Seed an order admitted by the pre-RR version of the Robot.

        A restart can encounter such an already-executed order. Post-fill
        emergency-close tests must still cover that legacy exposure without
        permitting malformed *new* orders under the entry RR gate.
        """
        with patch.object(self.monitor, "_entry_rr_skip", return_value=None):
            self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        self.assertIn("limit_order_id", record.robot_state["execution"])
        return record.robot_state["execution"]["limit_order_id"]

    def test_protection_plan_failure_after_fill_closes_flat_without_robot_trade(self):
        """A filled Robot position whose initial protection plan cannot be
        built at all (here: frozen_take_90() rejects a degenerate zero-width
        signal, independent of the structural_stop fallback) must never sit
        open and unprotected waiting for a retry. Once the emergency close
        actually completes and the account authoritatively reads back FLAT,
        RobotBreakoutMonitor must create no robot_trade and invalidate the
        candidate so it can never re-enter the same setup."""
        self._create_candidate(start_width=0.0)  # target == reference -> frozen_take_90() rejects
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()  # reproduce an older, already-admitted order
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))
        advanced = self.monitor.tick()

        # The tick did act on this candidate (fail-closed emergency close +
        # invalidation is itself a durable state change), just not into OPEN.
        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["full_close"],
        )
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)
        self.assertIn("protection_failure", record.robot_state["execution"])
        self.assertEqual(
            record.robot_state["execution"]["emergency_close_outcome"],
            robot_protection.RECOVERY_CLOSED,
        )

        # INVALIDATED is terminal: the outer tick() loop must never revisit
        # this candidate, so it can never attempt to re-enter the same setup.
        self.feed.push(SYMBOL, _candle_at(105, high=99, low=97, close=98))
        second_advance = self.monitor.tick()
        self.assertEqual(second_advance, ())
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["full_close"],
        )

    def test_full_close_non_completed_leaves_candidate_recoverable(self):
        """An incomplete/rejected/unavailable close must never terminalize
        the candidate prematurely -- the position may still be open."""
        self._create_candidate(start_width=0.0)  # forces the same plan failure as above
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()  # reproduce an older, already-admitted order
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        self.executor.full_close_status = CommandResultStatus.REJECTED
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertTrue(record.robot_state["execution"]["emergency_close_pending"])
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.LONG)

    def test_full_close_completed_but_still_non_flat_leaves_candidate_recoverable(self):
        """A close that reports COMPLETED but the authoritative position
        somehow still reads back non-flat must also not terminalize --
        only a proven FLAT may invalidate the candidate."""
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()  # reproduce an older, already-admitted order
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        self.executor.full_close_flattens = False  # status stays COMPLETED
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertTrue(record.robot_state["execution"]["emergency_close_pending"])
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.LONG)

    def test_full_close_already_flat_without_exact_command_receipt_stays_fenced(self):
        """The API's COMPLETED/already_flat response has no actual Market command."""
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )

        def misleading_already_flat(request):
            self.executor._flatten(request.symbol)
            return CommandResult(
                request.client_action_id.value, CommandResultStatus.COMPLETED,
                "already_flat", "position is already flat",
            )

        with patch.object(self.executor, "full_close", side_effect=misleading_already_flat) as close:
            self.monitor.tick()
        self.assertEqual(close.call_count, 1)
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertTrue(record.robot_state["execution"]["emergency_close_pending"])
        self.assertEqual(
            self.store.robot_symbol_quarantine_candidate_ids(ACCOUNT_ID, Symbol(SYMBOL)),
            ("candidate-1",),
        )
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )

    def test_full_close_foreign_command_receipt_stays_fenced_even_if_flat(self):
        """COMPLETED for another command cannot retire this persisted intent."""
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )

        def foreign_command(request):
            self.executor._flatten(request.symbol)
            return CommandResult(
                request.client_action_id.value, CommandResultStatus.COMPLETED,
                "closed", "some other command completed", "cmd_foreign",
            )

        with patch.object(self.executor, "full_close", side_effect=foreign_command):
            self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertTrue(record.robot_state["execution"]["emergency_close_pending"])
        self.assertEqual(
            self.store.robot_symbol_quarantine_candidate_ids(ACCOUNT_ID, Symbol(SYMBOL)),
            ("candidate-1",),
        )

    def test_repeated_tick_during_pending_emergency_close_is_idempotent_and_no_new_entry(self):
        """Unknown close outcome holds the candidate; a repeated tick never
        sends another aggregate full_close, regardless of the stable label."""
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        self.executor.full_close_status = CommandResultStatus.REJECTED
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        intent = record.robot_state["execution"]["emergency_close_intent"]
        self.assertTrue(record.robot_state["execution"]["emergency_close_pending"])
        self.assertEqual(intent["entry_order_ids"], [order_id])
        self.assertEqual(intent["entry_quantity"], "1")
        self.assertEqual(intent["symbol"], SYMBOL)
        self.assertEqual(intent["account_id"], "paper")
        self.assertEqual(intent["dispatch_outcome"], "UNKNOWN")
        self.assertEqual(len(intent["entry_execution_ids"]), 1)
        self.assertEqual(len([x for x in self.executor.protection_calls if x[0] == "full_close"]), 1)

        # A later tick cannot repeat even if the transport would now succeed.
        self.executor.full_close_status = CommandResultStatus.COMPLETED
        self.monitor.tick()
        self.monitor.tick()
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "APPROVED")
        self.assertEqual(len([x for x in self.executor.protection_calls if x[0] == "full_close"]), 1)
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )
        self.assertEqual(
            self.store.get_position_projection(
                PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
            ).side, PositionSide.LONG,
        )

    def test_emergency_intent_is_durable_before_first_full_close(self):
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        original_close = self.executor.full_close

        def assert_prepared(request):
            persisted = self.store.get_robot_candidate("candidate-1")
            self.assertEqual(persisted.status, "APPROVED")
            execution = persisted.robot_state["execution"]
            self.assertTrue(execution["emergency_close_pending"])
            intent = execution["emergency_close_intent"]
            self.assertEqual(intent["client_action_id"], request.client_action_id.value)
            from terminal.application.command_identity import robot_emergency_close_identity
            identity = robot_emergency_close_identity(
                request.client_action_id.value, request.symbol,
            )
            self.assertEqual(intent["command_id"], identity.command_id.value)
            self.assertEqual(intent["order_link_id"], identity.order_link_id)
            self.assertEqual(intent["entry_order_ids"], [order_id])
            self.assertEqual(intent["entry_position_version"],
                             self.store.get_position_projection(
                                 PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
                             ).version)
            self.assertEqual(len(intent["entry_execution_ids"]), 1)
            return original_close(request)

        with patch.object(self.executor, "full_close", side_effect=assert_prepared) as close:
            self.monitor.tick()
        self.assertEqual(close.call_count, 1)
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "INVALIDATED")

    def test_emergency_close_transport_loss_remains_fenced_across_ticks(self):
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        with patch.object(
            self.executor, "full_close", side_effect=RuntimeError("unknown transport result"),
        ) as close:
            self.monitor.tick()
            self.monitor.tick()
            self.assertEqual(close.call_count, 1)
        candidate = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(candidate.status, "APPROVED")
        self.assertTrue(candidate.robot_state["execution"]["emergency_close_pending"])
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )

    def test_emergency_intent_persist_failure_prevents_close_dispatch(self):
        """A failed durable write cannot trigger any aggregate close."""
        self._create_candidate(start_width=0.0)
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )
        # Monitor keeps its own per-thread SQLiteStore connection.
        monitor_store = self.monitor._store()
        original_save = monitor_store.save_robot_candidate_state

        def fail_intent(candidate_id, **kwargs):
            if (kwargs["robot_state"].get("execution") or {}).get("emergency_close_intent"):
                raise RuntimeError("durable intent write failed")
            return original_save(candidate_id, **kwargs)

        with patch.object(monitor_store, "save_robot_candidate_state", side_effect=fail_intent):
            self.monitor.tick()
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls if name == "full_close"],
            [],
        )
        candidate = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(candidate.status, "APPROVED")
        self.assertNotIn("emergency_close_intent", candidate.robot_state["execution"])
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )

    def test_finalize_trade_fences_without_protection_when_entry_projection_is_missing(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate(
            "candidate-1"
        ).robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )

        store = self.monitor._store()
        with patch.object(store, "get_position_projection", return_value=None):
            advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(self.executor.protection_calls, [])
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(runtime.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertIn("ROBOT_ENTRY_OWNERSHIP_MISMATCH", runtime.reason)

    def test_finalize_trade_fences_without_protection_when_position_was_flattened(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate(
            "candidate-1"
        ).robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"),
        )

        # A foreign/manual close lands before Robot can adopt the fill.
        # Entry ownership is now ambiguous and must fence, not place
        # protection or issue another aggregate close.
        self.executor._flatten(SYMBOL)
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(
            self.store.get_robot_candidate("candidate-1").status,
            "APPROVED",
        )
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(self.executor.protection_calls, [])
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(runtime.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertIn("ROBOT_ENTRY_OWNERSHIP_MISMATCH", runtime.reason)
    def test_restart_after_partial_fill_finalizes_once_without_market_top_up(self):
        """A restart after authoritative partial fill but before ownership
        commit must recover through the same P0.3 subtractive path: cancel
        remainder, protect the proven fill, and create exactly one owner.
        No fresh candle or Market completion is required."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )

        # Simulate process restart after the fill is durable but before the
        # old monitor has observed/finalized it. The restarted coordinator
        # gets a fresh SQLite connection and no closed candle is queued.
        self.monitor.close()
        self.monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path),
            ACCOUNT_ID,
            get_closed_candle=self.feed,
            action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            arm_entry_coverage=lambda symbol: True,
        )
        feed_calls_before = len(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.feed.calls), feed_calls_before)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(trade.entry_quantity, Decimal("0.6"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

        # Once the candidate is OPEN, a further tick cannot create a second
        # trade, protection set, cancel, or entry mutation.
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(len(self.executor.protection_calls), 2)
        same_trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(same_trade, trade)

    def test_entry_evidence_can_aggregate_multiple_owned_limit_orders(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        first_order_id = record.robot_state["execution"]["limit_order_id"]

        second_order_id = "test-box-limit-2"
        self.store.create_paper_limit(
            client_action_id="test-box-entry-2",
            request_fingerprint="test-box-entry-2-fp",
            order_id=OrderId(second_order_id),
            order_link_id="test-box-entry-2-link",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            side=OrderSide.BUY,
            price=Decimal("80"),
            quantity=Decimal("0.6"),
            created_at_ms=self.clock(),
        )
        self.executor.fill_resting_limit(
            first_order_id, SYMBOL, OrderSide.BUY, Decimal("0.4"), Decimal("81"),
        )
        self.executor.fill_resting_limit(
            second_order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("80"),
        )

        evidence = self.monitor._prove_entry_evidence(
            record,
            {"limit_order_ids": [first_order_id, second_order_id]},
            entry_path="LIMIT",
        )

        self.assertEqual(
            tuple(order_id.value for order_id in evidence.order_ids),
            (first_order_id, second_order_id),
        )
        self.assertEqual(evidence.quantity, Decimal("1.0"))
        self.assertEqual(evidence.average_entry, Decimal("80.4"))
        projection = self.store.get_position_projection(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        )
        self.assertEqual(evidence.position_version, projection.version)
        expected_first_fill_ms = min(
            fill.exchange_timestamp_ms
            for order_id in (first_order_id, second_order_id)
            for fill in self.store.load_executions_for_order(
                ACCOUNT_ID, OrderId(order_id),
            )
        )
        self.assertEqual(evidence.first_execution_at_ms, expected_first_fill_ms)

    def test_owned_topup_refreshes_same_open_trade_attestation(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        first_order_id = record.robot_state["execution"]["limit_order_id"]

        second_order_id = "test-box-limit-2"
        self.store.create_paper_limit(
            client_action_id="test-box-entry-2",
            request_fingerprint="test-box-entry-2-fp",
            order_id=OrderId(second_order_id),
            order_link_id="test-box-entry-2-link",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            side=OrderSide.BUY,
            price=Decimal("80"),
            quantity=Decimal("0.6"),
            created_at_ms=self.clock(),
        )
        state = dict(record.robot_state)
        execution = dict(state["execution"])
        execution["limit_order_ids"] = [first_order_id, second_order_id]
        state["execution"] = execution
        self.store.save_robot_candidate_state(
            record.candidate_id,
            status="APPROVED",
            robot_state=state,
            expected_revision=record.state_revision,
            updated_at_ms=self.clock(),
        )

        self.executor.fill_resting_limit(
            first_order_id, SYMBOL, OrderSide.BUY, Decimal("0.4"), Decimal("81"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            ("candidate-1",),
        )
        initial_trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(initial_trade.entry_quantity, Decimal("0.4"))
        self.assertEqual(initial_trade.average_entry, Decimal("81"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

        self.executor.fill_resting_limit(
            second_order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("80"),
        )
        projection = self.store.get_position_projection(
            PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        )

        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            ("candidate-1",),
        )

        refreshed = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(refreshed.trade_id, initial_trade.trade_id)
        self.assertEqual(refreshed.entry_quantity, Decimal("1.0"))
        self.assertEqual(refreshed.average_entry, Decimal("80.4"))
        self.assertEqual(refreshed.entry_position_version, projection.version)
        self.assertEqual(refreshed.version, initial_trade.version + 1)
        self.assertEqual(refreshed.entry_time_ms, initial_trade.entry_time_ms)
        self.assertEqual(refreshed.entry_path, initial_trade.entry_path)
        self.assertEqual(refreshed.actual_wv, initial_trade.actual_wv)
        self.assertEqual(refreshed.stop_price, initial_trade.stop_price)
        self.assertEqual(refreshed.take_price, initial_trade.take_price)
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

    def test_event_driven_authoritative_fill_finalizes_without_periodic_tick_or_candle(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        feed_calls_before = len(self.feed.calls)

        advanced = self.monitor.process_authoritative_fill(SYMBOL)

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.feed.calls), feed_calls_before)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(trade.entry_quantity, Decimal("0.6"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

    def test_first_partial_fill_is_final_limit_trade_without_market_top_up(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        feed_calls_before = len(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.feed.calls), feed_calls_before)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.cancel_calls[0].order_id, order_id)
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.filled_quantity, Decimal("0.6"))
        self.assertEqual(self.executor.market_calls, [])

        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(trade.average_entry, Decimal("81"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        projection = self.store.get_position_projection(position_key)
        self.assertEqual(projection.quantity.value, Decimal("0.6"))
        self.assertEqual(trade.entry_quantity, Decimal("0.6"))

    def test_first_partial_fill_protection_failure_fails_closed_without_market_top_up(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self.executor.fail_create_stop = True
        feed_calls_before = len(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.feed.calls), feed_calls_before)
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual([name for name, _ in self.executor.protection_calls], ["full_close"])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)

    def test_unavailable_candle_leaves_state_untouched_and_does_not_crash(self):
        self._create_candidate()
        self.monitor.tick()  # initialize

        advanced = self.monitor.tick()  # feed has nothing queued -> None

        self.assertEqual(advanced, ())
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.state_revision, 1)
        self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)

    def test_concurrent_writer_is_absorbed_without_raising(self):
        record = self._create_candidate()
        state, _event = robot_state_machine.initialize_state({
            "candidate_id": record.candidate_id,
            "status": "APPROVED",
            "timeframe": "1",
            "signal_snapshot": record.signal_snapshot,
        })
        # Simulate another writer (e.g. RobotRecoveryCoordinator) already
        # having advanced this candidate's revision past what this stale
        # in-memory record reflects.
        self.store.save_robot_candidate_state(
            record.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=record.state_revision, updated_at_ms=2,
        )

        # _persist_state must swallow ConcurrentUpdate rather than raise.
        self.monitor._persist_state(record, state)

        current = self.store.get_robot_candidate(record.candidate_id)
        self.assertEqual(current.state_revision, 1)

    def test_invalid_frozen_candidate_isolated_before_independent_protected_box_stop(self):
        """Real SQLiteStore: invalid A is inert, B can fill and finish via STOP."""
        faulted = self._create_invalid_frozen_candidate()
        before = self.store.get_robot_candidate(faulted.candidate_id)
        self.assertEqual(self.monitor.tick(), (faulted.candidate_id,))
        after = self.store.get_robot_candidate(faulted.candidate_id)
        self.assertEqual(after.status, "INVALIDATED")
        self.assertEqual(
            after.robot_state["paper_quarantine"]["reason"], "FROZEN_INIT_INVALID",
        )
        self.assertEqual(after.snapshot_sha256, before.snapshot_sha256)
        self.assertEqual(after.signal_snapshot, before.signal_snapshot)
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )
        self.assertIsNone(
            self.store.get_robot_trade(f"robot-trade-{faulted.candidate_id}")
        )
        self.assertFalse(self.store.load_executions_for_symbol(
            ACCOUNT_ID, faulted.symbol,
        ))

        # The existing full Box lifecycle uses a different symbol, the same
        # serialized owner and true store writes: entry fill, STOP execution,
        # linked RESOLVED obligation and immutable closed PnL.
        stale_b, source_b, proof_b, trade_id_b, obligation_b = (
            self._prove_real_closed_box_stop_for_stale_take()
        )
        healthy_b = self.store.get_robot_trade(trade_id_b)
        self.assertEqual(healthy_b.exit_reason, "STOP")
        self.assertEqual(healthy_b.exit_price, proof_b.average_exit)
        self.assertEqual(healthy_b.realized_pnl_usdt, proof_b.realized_pnl)
        self.assertEqual(healthy_b.fees_costs_usdt, proof_b.accumulated_fee)
        self.assertEqual(
            self.store.get_paper_protection_obligation(
                obligation_b.obligation_id,
            ).status, "RESOLVED",
        )
        self.assertEqual(self.store.get_robot_candidate(stale_b.candidate_id).status, "CLOSED")
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id), after)
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )

        # A remains excluded even on subsequent ticks; there is no retry
        # of its malformed frozen geometry or fresh trade.
        self.monitor.tick()
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id), after)

    def test_invalid_frozen_with_foreign_active_limit_fences_account(self):
        """Unknown execution on A must never be called an inert candidate."""
        faulted = self._create_invalid_frozen_candidate()
        order, _ = self.store.create_paper_limit(
            client_action_id="fault-a-foreign-limit",
            request_fingerprint="fault-a-foreign-limit",
            order_id=OrderId("fault-a-foreign-limit"),
            order_link_id="fault-a-foreign-limit-link",
            trading_account_id=ACCOUNT_ID,
            symbol=faulted.symbol, side=OrderSide.BUY,
            price=Decimal("94"), quantity=Decimal("1"), created_at_ms=1,
        )
        self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id).status, "APPROVED")
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )
        self.assertEqual(
            self.store.get_paper_limit(order.order_id.value, ACCOUNT_ID).status,
            "open",
        )

    def test_invalid_frozen_unresolved_account_obligation_fences(self):
        """A seemingly flat symbol is not independent of unknown account risk."""
        faulted = self._create_invalid_frozen_candidate()
        monitor_store = self.monitor._store()
        with patch.object(
            monitor_store,
            "load_unresolved_paper_protection_obligations",
            return_value=(SimpleNamespace(symbol=Symbol("ELSEUSDT")),),
        ):
            self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id).status, "APPROVED")
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status,
            "RECONCILIATION_REQUIRED",
        )

    def test_invalid_frozen_cas_conflict_never_claims_quarantine(self):
        """A racing candidate update cannot be invalidated from stale proof."""
        faulted = self._create_invalid_frozen_candidate()
        monitor_store = self.monitor._store()
        with patch.object(
            monitor_store, "save_robot_candidate_state",
            side_effect=ConcurrentUpdate("other owner changed candidate"),
        ):
            self.assertEqual(self.monitor.tick(), ())
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id).status, "APPROVED")
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )

    def test_invalid_frozen_quarantine_write_failure_fences_account(self):
        """Quarantine write failure cannot be treated as local isolation."""
        faulted = self._create_invalid_frozen_candidate()
        peer = self._create_candidate("healthy-b", symbol="GOODUSDT")
        monitor_store = self.monitor._store()
        with patch.object(
            monitor_store, "save_robot_candidate_state",
            side_effect=OSError("injected quarantine write failure"),
        ):
            self.assertNotIn(faulted.candidate_id, self.monitor.tick())
        self.assertEqual(self.store.get_robot_candidate(faulted.candidate_id).status, "APPROVED")
        runtime = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.assertEqual(runtime.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertIn("ROBOT_FROZEN_INIT_QUARANTINE_PERSIST_UNPROVEN", runtime.reason)
        self.assertFalse(self.monitor._read_admission_gate()[0])
        self.assertIsNone(self.store.get_robot_trade(f"robot-trade-{peer.candidate_id}"))
        self.assertEqual(self.executor.limit_calls, [])

    def test_repeated_inert_candidate_fault_is_quarantined_without_stopping_peers(self):
        self._create_candidate("candidate-a", symbol=SYMBOL)
        self._create_candidate("candidate-b", symbol="OTHERUSDT")
        self.monitor.tick()  # Initialize both candidates without execution.
        original_advance = self.monitor._advance_one

        def failing_one(record):
            if record.candidate_id == "candidate-a":
                raise robot_state_machine.RobotStateMachineError("invalid frozen candidate state")
            return original_advance(record)

        with patch.object(self.monitor, "_advance_one", side_effect=failing_one):
            for _ in range(3):
                self.monitor.tick()

        quarantined = self.store.get_robot_candidate("candidate-a")
        healthy = self.store.get_robot_candidate("candidate-b")
        self.assertEqual(quarantined.status, "INVALIDATED")
        self.assertEqual(
            quarantined.robot_state["paper_quarantine"]["reason"],
            "REPEATED_CANDIDATE_ERROR",
        )
        self.assertEqual(healthy.status, "APPROVED")
        self.assertEqual(
            self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "READY",
        )

    def test_repeated_error_with_resting_limit_does_not_quarantine(self):
        self._create_candidate()
        self.monitor.tick()
        self.store.create_paper_limit(
            client_action_id="paper-candidate-test-limit",
            request_fingerprint="paper-candidate-test-limit",
            order_id=OrderId("paper-candidate-test-limit"),
            order_link_id="paper-candidate-test-link",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            side=OrderSide.BUY,
            price=Decimal("80"),
            quantity=Decimal("1"),
            created_at_ms=self.clock(),
        )
        with patch.object(
            self.monitor, "_advance_one",
            side_effect=robot_state_machine.RobotStateMachineError("stuck"),
        ):
            for _ in range(3):
                self.monitor.tick()
        candidate = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(candidate.status, "APPROVED")
        self.assertNotIn("paper_quarantine", candidate.robot_state)

    def test_repeated_error_with_execution_intent_does_not_quarantine(self):
        self._create_candidate()
        self.monitor.tick()
        record = self.store.get_robot_candidate("candidate-1")
        state = dict(record.robot_state)
        state["execution"] = {"late_market_intent": {"command_id": "pending"}}
        self.store.save_robot_candidate_state(
            record.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=record.state_revision, updated_at_ms=self.clock(),
        )
        with patch.object(
            self.monitor, "_advance_one",
            side_effect=robot_state_machine.RobotStateMachineError("stuck"),
        ):
            for _ in range(3):
                self.monitor.tick()
        candidate = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(candidate.status, "APPROVED")
        self.assertNotIn("paper_quarantine", candidate.robot_state)

    def test_two_candidates_on_different_symbols_are_independent(self):
        self._create_candidate("candidate-a", symbol=SYMBOL)
        self._create_candidate("candidate-b", symbol="OTHERUSDT")
        self.monitor.tick()  # initializes both

        self.feed.push(SYMBOL, _candle_at(101, high=106, low=97, close=105))
        # candidate-b's symbol gets no queued candle this tick -> unaffected.
        advanced = self.monitor.tick()

        self.assertEqual(set(advanced), {"candidate-a"})
        a = self.store.get_robot_candidate("candidate-a")
        b = self.store.get_robot_candidate("candidate-b")
        self.assertEqual(a.robot_state["phase"], robot_state_machine.PHASE_WAITING_RETEST)
        self.assertEqual(b.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)
        self.assertIn("OTHERUSDT", self.feed.calls)

    def test_start_and_close_do_not_tick_within_the_interval(self):
        monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(self.db_path),
            ACCOUNT_ID,
            get_closed_candle=self.feed,
            action_executor=self.executor,
            tick_size_provider=lambda symbol: Decimal("0.1"),
            clock_ms=self.clock,
            tick_interval_s=60.0,
            arm_entry_coverage=lambda symbol: True,
        )
        self._create_candidate()
        monitor.start()
        monitor.close()

        # The background thread must never tick before a full interval
        # elapses, so a short-lived caller (every existing test included)
        # never reaches a real market-data call.
        self.assertEqual(self.feed.calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertIsNone(record.robot_state)

    # -- PAUSE / STOP / RECONCILIATION_REQUIRED admission gate --
    #
    # RobotBreakoutMonitor is the sole owner of already-admitted APPROVED
    # candidates (module docstring), but until this gate it never consulted
    # robot_runtime_state at all: a PAUSED or even a fully ROBOT_STOPPED
    # robot could still submit new entry LIMIT/Market orders for candidates
    # approved before the pause/stop -- a real gap surfaced during live
    # PAPER acceptance (NEOUSDT/HAJIMIUSDT LIMIT orders appearing after
    # Robot was PAUSED). These tests cover the authoritative PAUSE=variant-B
    # contract: PAUSE/RECONCILIATION_REQUIRED block and cancel but stay
    # recoverable; ROBOT_STOPPED additionally gives terminal disposition to
    # pending pre-entry intent, per
    # AUTOPILOT_ROBOT_V0_1_RESTART_FROM_STOPPED_DECISION.md. Protection for
    # an already-filled/open position is never gated by any of this.

    def _set_admission_state(self, mode, recovery_status):
        current = self.store.get_robot_runtime_state(ACCOUNT_ID)
        self.store.update_robot_runtime_state(
            ACCOUNT_ID, mode=mode, recovery_status=recovery_status,
            reason=None, expected_version=current.version, updated_at_ms=self.clock(),
        )

    def test_pre_entry_guard_fences_unproven_emergency_symbol_not_sibling(self):
        self._create_candidate()
        self._create_candidate(candidate_id="candidate-peer", symbol="SOLUSDT")
        record = self.store.get_robot_candidate("candidate-1")
        old, _ = self.store.create_robot_candidate(
            candidate_id="old-uncertain", trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL), status="APPROVED",
            signal_snapshot={"symbol": SYMBOL, "pattern": "Falling Wedge", "old": True},
            approved_at_ms=1001, updated_at_ms=1001,
        )
        self.store.save_robot_candidate_state(
            old.candidate_id, status="INVALIDATED",
            robot_state={"execution": {"emergency_close_intent": {
                "candidate_id": old.candidate_id, "dispatch_outcome": "UNKNOWN",
            }}},
            expected_revision=0, updated_at_ms=1002,
        )
        reason = self.monitor._pre_entry_block_reason(record)
        self.assertIn("ROBOT_SYMBOL_QUARANTINED", reason)
        self.assertIn("old-uncertain", reason)
        peer = self.store.get_robot_candidate("candidate-peer")
        self.assertIsNone(self.monitor._pre_entry_block_reason(peer))

    def test_pre_entry_guard_allows_multiple_owned_limits_but_blocks_foreign(self):
        self._create_candidate()
        record = self.store.get_robot_candidate("candidate-1")
        for order_id in ("owned-1", "owned-2"):
            self.store.create_paper_limit(
                client_action_id=f"action-{order_id}",
                request_fingerprint=f"fp-{order_id}",
                order_id=OrderId(order_id),
                order_link_id=f"link-{order_id}",
                trading_account_id=ACCOUNT_ID,
                symbol=Symbol(SYMBOL),
                side=OrderSide.BUY,
                price=Decimal("80"),
                quantity=Decimal("1"),
                created_at_ms=self.clock(),
            )
        self.assertIsNone(self.monitor._pre_entry_block_reason(
            record,
            allowed_limit_order_ids=("owned-1", "owned-2"),
        ))

        self.store.create_paper_limit(
            client_action_id="action-foreign",
            request_fingerprint="fp-foreign",
            order_id=OrderId("foreign"),
            order_link_id="link-foreign",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            side=OrderSide.BUY,
            price=Decimal("79"),
            quantity=Decimal("1"),
            created_at_ms=self.clock(),
        )
        reason = self.monitor._pre_entry_block_reason(
            record,
            allowed_limit_order_ids=("owned-1", "owned-2"),
        )
        self.assertIn("FOREIGN_WORKING_ORDER_PRESENT_BEFORE_ROBOT_ENTRY", reason)
        self.assertIn("foreign", reason)

    def test_paused_with_no_working_order_never_submits_entry(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self._set_admission_state("ROBOT_RUNNING", "PAUSED")

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")
        self.assertNotIn("limit_order_id", record.robot_state.get("execution") or {})

    def test_pause_cancels_working_entry_limit_and_creates_no_position(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT while still READY
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.assertEqual(len(self.executor.limit_calls), 1)

        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.cancel_calls[0].order_id, order_id)
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual(self.executor.protection_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "APPROVED")  # recoverable, never invalidated by PAUSE
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertIsNone(self.store.get_position_projection(position_key))

        # A later tick while still PAUSED does not resubmit.
        self.monitor.tick()
        self.assertEqual(len(self.executor.limit_calls), 1)

    def test_paused_does_not_disturb_an_already_open_robot_position(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))
        self.monitor.tick()  # finalizes -> OPEN, STOP/TAKE submitted
        before = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(before.status, "OPEN")
        protection_before = list(self.executor.protection_calls)

        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        advanced = self.monitor.tick()

        # tick()'s own status=="APPROVED" filter skips this OPEN candidate
        # entirely -- PAUSE introduces no new suppression of it, and no new
        # one is needed: existing STOP/TAKE/protection/recovery ownership
        # for an OPEN position lives outside this monitor.
        self.assertEqual(advanced, ())
        after = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(after.status, "OPEN")
        self.assertEqual(after.state_revision, before.state_revision)
        self.assertEqual(after.robot_state, before.robot_state)
        self.assertEqual(self.executor.protection_calls, protection_before)

    def test_robot_stopped_before_any_entry_order_invalidates_the_candidate(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertIn("stopped_without_entry_reason", record.robot_state["execution"])

    def test_robot_stopped_cancels_and_invalidates_a_still_unfilled_working_entry_limit(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT while still READY
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]

        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(len(self.executor.cancel_calls), 1)
        self.assertEqual(self.executor.cancel_calls[0].order_id, order_id)
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.status, "cancelled")
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")

    def test_restart_after_stop_never_revives_an_invalidated_candidate(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")
        self.monitor.tick()  # invalidates candidate-1
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "INVALIDATED")

        # Restart: durable admission returns to (ROBOT_RUNNING, READY),
        # exactly what start_robot()/RobotRecoveryCoordinator.start() would
        # durably establish. This monitor never decides restart itself; it
        # only reacts to the same authoritative robot_runtime_state.
        self._set_admission_state("ROBOT_RUNNING", "READY")
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())  # tick()'s APPROVED-only filter permanently skips it
        self.assertEqual(self.executor.limit_calls, [])
        self.assertEqual(self.store.get_robot_candidate("candidate-1").status, "INVALIDATED")

        # Only a genuinely new candidate (a new explicit approval) creates
        # new work after restart. A different symbol keeps its signal
        # snapshot distinct from candidate-1's (durable admission dedupes
        # identical snapshots by content hash).
        self._create_candidate("candidate-2", symbol="OTHERUSDT")
        self.monitor.tick()
        record2 = self.store.get_robot_candidate("candidate-2")
        self.assertEqual(record2.status, "APPROVED")
        self.assertEqual(record2.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)

    def test_reconciliation_required_blocks_new_entry_submission(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self._set_admission_state("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ())
        self.assertEqual(self.executor.limit_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        # Never invalidated by RECONCILIATION_REQUIRED -- only ROBOT_STOPPED
        # gives terminal disposition; this candidate stays recoverable.
        self.assertEqual(record.status, "APPROVED")

    def test_reconciliation_required_does_not_block_protection_of_an_already_filled_entry(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()  # submits the initial LIMIT while still READY
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        # The fill already exists before reconciliation is required (e.g. it
        # filled, then something elsewhere triggered RECONCILIATION_REQUIRED
        # before this monitor's next tick) -- finalize/protection must still
        # run: RECONCILIATION_REQUIRED blocks only NEW entry risk.
        self._set_admission_state("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        self.assertIsNotNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

    def test_paused_partial_fill_finalizes_actual_quantity_instead_of_waiting_for_market_top_up(self):
        """A fill that exists before PAUSE is observed still finalizes the
        actual LIMIT-filled quantity immediately; PAUSE blocks only new risk.
        P0.3 removes the old wait/top-up phase entirely."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        calls_before = list(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.feed.calls, calls_before)
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )
        self.assertEqual(self.store.get_robot_runtime_state(ACCOUNT_ID).recovery_status, "PAUSED")

    def test_robot_stopped_partial_fill_finalizes_actual_quantity_never_orphaning_exposure(self):
        """ROBOT_STOPPED cannot invalidate a candidate that already has real
        exposure; P0.3 finalizes and protects that actual LIMIT fill instead."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")
        calls_before = list(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.feed.calls, calls_before)
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

    def test_paused_partial_fill_protection_failure_uses_fail_closed_emergency_close(self):
        """Protection failure after a partial fill still uses the existing
        fail-closed emergency close while PAUSED, with no Market top-up."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        self.executor.fail_create_stop = True

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual([name for name, _ in self.executor.protection_calls], ["full_close"])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(
            record.robot_state["execution"]["emergency_close_outcome"],
            robot_protection.RECOVERY_CLOSED,
        )
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)

    # -- Partial-fill protection must never depend on a new closed candle --
    #
    # AUTOPILOT_ROBOT_V0_1_RECOVERY_STATE_BATCH_DECISION.md Section 6's
    # 5-second STOP-not-proven window is a maximum recovery deadline, not a
    # retry interval -- it must never collapse into "wait for
    # RobotBreakoutMonitor's next tick_interval_s (60s in production)
    # opportunity, which itself may further depend on a new 1m candle
    # closing." structural_extreme/frozen_prices/structural_stop and
    # average_entry (the authoritative position projection) are all already
    # frozen/durable and need no live market data at all -- these tests
    # drive the finalize tick with NO candle queued (get_closed_candle()
    # returns None) to prove the immediate-protect path never reaches that
    # call at all.

    def test_paused_partial_fill_protects_immediately_with_no_closed_candle_available(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        calls_before = list(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )
        self.assertEqual(self.feed.calls, calls_before)

    def test_robot_stopped_partial_fill_protects_immediately_with_no_closed_candle_available(self):
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")
        calls_before = list(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.executor.market_calls, [])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-1")
        self.assertEqual(trade.actual_wv, Decimal("0.6"))
        self.assertEqual(self.feed.calls, calls_before)

    def test_paused_partial_fill_no_candle_and_protection_failure_emergency_closes_immediately(self):
        """No candle plus protection failure must emergency-close in the same
        observation pass after first fill; no wait and no Market completion."""
        self._create_candidate()
        self._drive_to_retest_detected()
        self.monitor.tick()
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("0.6"), Decimal("81"),
        )
        self._set_admission_state("ROBOT_RUNNING", "PAUSED")
        self.executor.fail_create_stop = True
        calls_before = list(self.feed.calls)

        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(self.feed.calls, calls_before)
        self.assertEqual(self.executor.market_calls, [])
        self.assertEqual([name for name, _ in self.executor.protection_calls], ["full_close"])
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(
            record.robot_state["execution"]["emergency_close_outcome"],
            robot_protection.RECOVERY_CLOSED,
        )
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))
        position_key = PositionKey(ACCOUNT_ID, Category.LINEAR, Symbol(SYMBOL), 0)
        self.assertEqual(self.store.get_position_projection(position_key).side, PositionSide.FLAT)

    def test_fail_closed_emergency_close_still_operates_when_robot_stopped(self):
        """CR-PAPER-PROTECTION-LIFECYCLE-001 (PR #89) fail-closed behavior
        must survive this gate unchanged: a fill whose protection plan
        raises still triggers submit_emergency_close()'s sanctioned full
        close, exactly as before, regardless of durable admission state."""
        self._create_candidate(lower_touch_prices=())  # no counted touches -> _structural_extreme raises
        self._drive_to_retest_detected()
        self._place_legacy_unfiltered_limit()  # reproduce an older, already-admitted order while still READY
        order_id = self.store.get_robot_candidate("candidate-1").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("81"))

        self._set_admission_state("ROBOT_STOPPED", "ROBOT_STOPPED")
        advanced = self.monitor.tick()

        self.assertEqual(advanced, ("candidate-1",))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls], ["full_close"],
        )
        record = self.store.get_robot_candidate("candidate-1")
        self.assertEqual(record.status, "INVALIDATED")
        self.assertEqual(
            record.robot_state["execution"]["emergency_close_outcome"],
            robot_protection.RECOVERY_CLOSED,
        )
        self.assertIsNone(self.store.get_robot_trade("robot-trade-candidate-1"))

    def test_structural_extreme_and_frozen_prices_for_short(self):
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor as M

        snapshot = _snapshot(pattern="Rising Wedge")
        extreme = M._structural_extreme(snapshot, robot_state_machine.DIRECTION_SHORT)
        self.assertEqual(extreme, Decimal("152"))  # max of counted upper_touch_points
        reference, target = M._frozen_prices(snapshot, robot_state_machine.DIRECTION_SHORT)
        self.assertEqual(reference, Decimal("100"))
        self.assertEqual(target, Decimal("80"))  # reference - start_width (DOWN)


    def test_l_shape_retest_fill_uses_shared_trade_and_frozen_protection(self):
        snapshot = _l_shape_snapshot()
        candidate, created = self.store.create_robot_candidate(
            candidate_id="candidate-lshape",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            status="APPROVED",
            signal_snapshot=snapshot,
            approved_at_ms=1,
            updated_at_ms=1,
        )
        self.assertTrue(created)
        state, _ = robot_l_shape.initialize_state({
            "candidate_id": candidate.candidate_id,
            "status": "APPROVED",
            "timeframe": "5",
            "signal_snapshot": snapshot,
        })
        self.store.save_robot_candidate_state(
            candidate.candidate_id,
            status="APPROVED",
            robot_state=state,
            expected_revision=candidate.state_revision,
            updated_at_ms=2,
        )

        self.feed.push(
            SYMBOL,
            {
                "time_ms": T0_MS + 60_000,
                "high": Decimal("101"),
                "low": Decimal("99.5"),
                "close": Decimal("100.4"),
            },
        )
        self.assertEqual(self.monitor.tick(), ("candidate-lshape",))
        detected = self.store.get_robot_candidate("candidate-lshape")
        self.assertEqual(
            detected.robot_state["phase"],
            robot_state_machine.PHASE_RETEST_DETECTED,
        )

        self.assertEqual(self.monitor.tick(), ("candidate-lshape",))
        admitted = self.store.get_robot_candidate("candidate-lshape")
        order_id = admitted.robot_state["execution"]["limit_order_id"]
        order = self.store.get_paper_limit(order_id, ACCOUNT_ID)
        self.assertEqual(order.price, Decimal("100.2"))
        self.assertEqual(order.quantity, Decimal("1"))

        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("100.2"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            ("candidate-lshape",),
        )

        opened = self.store.get_robot_candidate("candidate-lshape")
        self.assertEqual(opened.status, "OPEN")
        trade = self.store.get_robot_trade("robot-trade-candidate-lshape")
        self.assertIsNotNone(trade)
        self.assertEqual(trade.pattern, "L-shape")
        self.assertEqual(trade.source_timeframe, "5")
        self.assertEqual(trade.entry_path, "LIMIT")
        self.assertEqual(trade.actual_wv, Decimal("1"))
        self.assertEqual(trade.average_entry, Decimal("100.2"))
        self.assertEqual(trade.stop_price, Decimal("98.8"))
        self.assertEqual(trade.take_price, Decimal("110"))
        self.assertEqual(
            [name for name, _ in self.executor.protection_calls],
            ["create_stop", "create_take"],
        )

    def test_l_shape_far_stop_enters_and_protects_with_fallback(self):
        # Frozen L-shape STOP 96 is 4.2% from the 100.2 LIMIT: the entry is not
        # rejected; RR and protection use the 1.5% fallback 100.2 * 0.985.
        snapshot = _l_shape_snapshot(stop=96)
        candidate, _ = self.store.create_robot_candidate(
            candidate_id="candidate-lshape",
            trading_account_id=ACCOUNT_ID,
            symbol=Symbol(SYMBOL),
            status="APPROVED",
            signal_snapshot=snapshot,
            approved_at_ms=1,
            updated_at_ms=1,
        )
        state, _ = robot_l_shape.initialize_state({
            "candidate_id": candidate.candidate_id,
            "status": "APPROVED",
            "timeframe": "5",
            "signal_snapshot": snapshot,
        })
        self.store.save_robot_candidate_state(
            candidate.candidate_id,
            status="APPROVED",
            robot_state=state,
            expected_revision=candidate.state_revision,
            updated_at_ms=2,
        )
        self.feed.push(
            SYMBOL,
            {
                "time_ms": T0_MS + 60_000,
                "high": Decimal("101"),
                "low": Decimal("99.5"),
                "close": Decimal("100.4"),
            },
        )
        self.monitor.tick()  # RETEST_DETECTED
        self.monitor.tick()  # entry evaluation places the LIMIT

        order_id = self.store.get_robot_candidate("candidate-lshape").robot_state["execution"]["limit_order_id"]
        self.executor.fill_resting_limit(
            order_id, SYMBOL, OrderSide.BUY, Decimal("1"), Decimal("100.2"),
        )
        self.assertEqual(
            self.monitor.process_authoritative_fill(SYMBOL),
            ("candidate-lshape",),
        )
        trade = self.store.get_robot_trade("robot-trade-candidate-lshape")
        self.assertEqual(trade.average_entry, Decimal("100.2"))
        self.assertEqual(trade.stop_price, Decimal("100.2") * Decimal("0.985"))
        self.assertEqual(trade.take_price, Decimal("110"))


class RobotBoxSourceAccountFenceTests(unittest.TestCase):
    """A durable Box source belongs to the same Robot trading account."""

    def test_recovered_box_source_must_match_monitor_account(self):
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitorError

        monitor = object.__new__(RobotBreakoutMonitor)
        monitor._account_id = TradingAccountId("paper")
        source_id = "box-plan-original"
        record = SimpleNamespace(
            candidate_id="approved-box-child", symbol=Symbol(SYMBOL),
            signal_snapshot={"pattern": "IKIGAI_BOX", "source_box_candidate_id": source_id},
            robot_state={"source_box_candidate_id": source_id},
        )
        store = Mock()
        monitor._store = lambda: store

        for account in (TradingAccountId("other-paper"), TradingAccountId("paper")):
            source = SimpleNamespace(
                candidate_id=source_id, status="BOX_PLAN_ONLY",
                symbol=Symbol(SYMBOL), trading_account_id=account,
                signal_snapshot={"pattern": "IKIGAI_BOX", "identity": {"symbol": SYMBOL}},
            )
            store.get_robot_candidate.return_value = source
            with self.subTest(source_account=account):
                if account != monitor._account_id:
                    with self.assertRaisesRegex(
                        RobotBreakoutMonitorError, "Box source plan is unavailable or mismatched",
                    ):
                        monitor._box_source(record, {})
                else:
                    self.assertIs(monitor._box_source(record, {}), source)
                store.get_robot_candidate.assert_called_with(source_id)

        # Even a same-account plan never belongs to a different symbol.
        store.get_robot_candidate.return_value = SimpleNamespace(
            status="BOX_PLAN_ONLY", symbol=Symbol("OTHERUSDT"),
            trading_account_id=monitor._account_id,
            signal_snapshot={"pattern": "IKIGAI_BOX", "identity": {"symbol": "OTHERUSDT"}},
        )
        with self.assertRaises(RobotBreakoutMonitorError):
            monitor._box_source(record, {})



    def test_mutable_box_state_cannot_redirect_immutable_source(self):
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitorError

        monitor = object.__new__(RobotBreakoutMonitor)
        monitor._account_id = ACCOUNT_ID
        store = Mock()
        monitor._store = lambda: store
        source_id = "box-plan-original"
        record = SimpleNamespace(
            symbol=Symbol(SYMBOL),
            signal_snapshot={"pattern": "IKIGAI_BOX", "source_box_candidate_id": source_id},
            robot_state={"source_box_candidate_id": source_id},
        )
        original_source = SimpleNamespace(
            candidate_id=source_id, status="BOX_PLAN_ONLY",
            symbol=Symbol(SYMBOL), trading_account_id=ACCOUNT_ID,
            signal_snapshot={"pattern": "IKIGAI_BOX", "identity": {"symbol": SYMBOL}},
        )
        store.get_robot_candidate.return_value = original_source

        # A valid normal handoff still resolves the exact immutable source.
        self.assertIs(monitor._box_source(record, {}), original_source)
        self.assertIs(monitor._box_source(
            record, {"source_box_candidate_id": source_id},
        ), original_source)

        # Even another plan for the same account/symbol must never replace
        # the immutable snapshot's chosen source during replay or recovery.
        store.get_robot_candidate.reset_mock()
        record.robot_state = {"source_box_candidate_id": "box-plan-other"}
        with self.assertRaisesRegex(RobotBreakoutMonitorError, "conflicts with frozen"):
            monitor._box_source(record, {})
        store.get_robot_candidate.assert_not_called()

        record.robot_state = {"source_box_candidate_id": source_id}
        with self.assertRaisesRegex(RobotBreakoutMonitorError, "conflicts with frozen"):
            monitor._box_source(record, {"source_box_candidate_id": "box-plan-other"})
        store.get_robot_candidate.assert_not_called()

        # The source must remain an actual Box, not a different pattern
        # reusing the same account/symbol and source candidate ID.
        store.get_robot_candidate.return_value = SimpleNamespace(
            status="BOX_PLAN_ONLY", symbol=Symbol(SYMBOL),
            trading_account_id=ACCOUNT_ID,
            signal_snapshot={"pattern": "MIRROR", "identity": {"symbol": SYMBOL}},
        )
        with self.assertRaises(RobotBreakoutMonitorError):
            monitor._box_source(record, {})

        # A candidate without its frozen source identity is unprovable.
        record.signal_snapshot = {"pattern": "IKIGAI_BOX"}
        with self.assertRaisesRegex(RobotBreakoutMonitorError, "lacks source plan identity"):
            monitor._box_source(record, {})


class RobotBreakoutMonitorRealThreadTests(unittest.TestCase):
    """Post-closure regression test for the CR-ROBOT-BREAKOUT-MONITOR-001
    SQLiteStore thread-ownership bug (see DOCUMENTS/ROBOT_RUN_INDEX.md): the
    monitor previously accepted a SQLiteStore opened by the constructing
    thread and used it from its own background thread, which
    SQLiteStore._assert_owner() rejects on every real call. Every other test
    in this module calls .tick() synchronously and would not have caught
    this -- this test drives the real background thread through an actual
    tick interval instead.
    """

    def test_real_background_thread_ticks_using_its_own_store_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "terminal.db"
            setup_store = SQLiteStore.open(db_path)
            try:
                setup_store.create_robot_candidate(
                    candidate_id="candidate-thread",
                    trading_account_id=ACCOUNT_ID,
                    symbol=Symbol(SYMBOL),
                    status="APPROVED",
                    signal_snapshot=_snapshot(),
                    approved_at_ms=1,
                    updated_at_ms=1,
                )
            finally:
                setup_store.close()

            monitor = RobotBreakoutMonitor(
                lambda: SQLiteStore.open(db_path),
                ACCOUNT_ID,
                get_closed_candle=_ScriptedCandleFeed(),
                action_executor=_FakeActionExecutor(None, ACCOUNT_ID, _Clock()),
                tick_size_provider=lambda symbol: Decimal("0.1"),
                clock_ms=lambda: int(time.time() * 1000),
                tick_interval_s=0.05,
                arm_entry_coverage=lambda symbol: True,
            )
            monitor.start()
            try:
                deadline = time.monotonic() + 5.0
                record = None
                while time.monotonic() < deadline:
                    time.sleep(0.05)
                    verify_store = SQLiteStore.open(db_path)
                    try:
                        record = verify_store.get_robot_candidate("candidate-thread")
                    finally:
                        verify_store.close()
                    if record.robot_state is not None:
                        break
            finally:
                monitor.close()

            self.assertIsNotNone(record)
            self.assertIsNotNone(
                record.robot_state,
                "the real background thread never advanced the candidate -- "
                "this is exactly the SQLiteStore thread-ownership regression",
            )
            self.assertEqual(record.robot_state["phase"], robot_state_machine.PHASE_WAITING_BREAKOUT)
            self.assertGreaterEqual(record.state_revision, 1)




class ImpulseNativeMarketMatcherAgeFenceTests(unittest.TestCase):
    """Native owner must NEVER execute a stale GTC from a completed impulse."""

    def test_ready_robot_matches_only_within_exact_quote_lifetime(self):
        import robot_entry_limit
        from terminal.runtime.paper_runtime import PaperRuntime

        order_id = OrderId("robot-impulse-order-1")
        candidate = SimpleNamespace(
            status="APPROVED", robot_state={
                "phase": "WAITING_RETEST",
                "execution": {
                    "entry_mode": "IMPULSE_EARLY_LIMIT",
                    "limit_order_id": order_id.value,
                    "impulse_entry_intent": {"decision_ms": 180_000},
                    "entry_admission_version": 5,
                },
            },
        )
        account = TradingAccountId("paper")
        runtime = SimpleNamespace(
            _paper_account_id=account, _account_id=account,
            store=SimpleNamespace(
                load_active_robot_entry_orders=lambda _account, _symbol: {
                    order_id.value: (Symbol(SYMBOL), 5),
                },
                load_active_robot_candidates_for_symbol=lambda _account, _symbol: (candidate,),
                get_robot_runtime_state=lambda _account: SimpleNamespace(
                    mode="ROBOT_RUNNING", recovery_status="READY", version=5,
                ),
                robot_symbol_quarantine_candidate_ids=lambda _account, _symbol: (),
            ),
            _robot_linked_entry_limits=lambda _symbol: {order_id.value: 5},
        )
        active = (SimpleNamespace(order_id=order_id),)
        match = lambda at: PaperRuntime._robot_entry_limit_ids_fenced_by_admission(
            runtime, Symbol(SYMBOL), active, event_received_at_ms=at,
        )
        self.assertEqual(match(179_999), frozenset({order_id.value}))
        self.assertEqual(match(180_000), frozenset())
        runtime.store.robot_symbol_quarantine_candidate_ids = lambda _account, _symbol: ("quarantined",)
        self.assertEqual(match(180_000), frozenset({order_id.value}))
        runtime.store.robot_symbol_quarantine_candidate_ids = lambda _account, _symbol: ()
        self.assertEqual(match(
            180_000 + robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS
        ), frozenset())
        self.assertEqual(match(
            180_001 + robot_entry_limit.IMPULSE_ENTRY_LIMIT_MAX_AGE_MS
        ), frozenset({order_id.value}))
        self.assertEqual(match(None), frozenset({order_id.value}))
        candidate.robot_state["execution"]["impulse_entry_intent"] = {}
        self.assertEqual(match(180_001), frozenset({order_id.value}))


class ImpulseEntryProtectionCoverageTests(unittest.TestCase):
    """Protect the real early entry even though its phase is not RETEST_DETECTED."""

    def test_native_runtime_roles_keep_early_limit_coverage(self):
        from terminal.runtime.paper_runtime import PaperRuntime

        record = SimpleNamespace(
            status="APPROVED", symbol=Symbol(SYMBOL),
            robot_state={
                "phase": "WAITING_RETEST",
                "execution": {
                    "entry_mode": "IMPULSE_EARLY_LIMIT",
                    "limit_order_id": "native-impulse-limit-1",
                },
            },
        )
        order = SimpleNamespace(status="open", filled_quantity=Decimal("0"))
        runtime = object.__new__(PaperRuntime)
        runtime._paper_account_id = ACCOUNT_ID
        runtime.store = SimpleNamespace(
            load_active_robot_candidate_states=lambda _acct: (record,),
            load_unresolved_paper_protection_obligations=lambda _acct: (),
            get_paper_limit=lambda _oid, _acct: order,
        )
        self.assertEqual(
            runtime.robot_protection_coverage_roles(), {SYMBOL: "ENTRY_PENDING"},
        )
        order.status = "cancelled"
        self.assertEqual(runtime.robot_protection_coverage_roles(), {})
        order.filled_quantity = Decimal("0.5")
        self.assertEqual(
            runtime.robot_protection_coverage_roles(), {SYMBOL: "ENTRY_PENDING"},
        )
        record.status = "OPEN"
        self.assertEqual(runtime.robot_protection_coverage_roles(), {SYMBOL: "EXPOSURE"})


class ImpulseEarlyWedgeResearchOwnerTests(unittest.TestCase):
    """Protected Robot's owner observes early timing but never places an order."""

    @staticmethod
    def harness(*, paper=True, with_flow=True, admitted=True):
        from tests.test_robot_entry_limit import PostBreakoutWedgeImpulseQuoteTests

        fixture = PostBreakoutWedgeImpulseQuoteTests
        holder = object.__new__(RobotBreakoutMonitor)
        holder._account_id = TradingAccountId("paper" if paper else "live")
        holder._impulse_early_paper_enabled = False
        holder._wedge_native_first_entry = False
        holder._get_pattern_flow_evidence = (
            (lambda _r: fixture.receipt()) if with_flow else None
        )
        holder._get_market_book = lambda _s: fixture.book()
        holder._tick_size_provider = lambda _s: Decimal("0.01")
        holder._clock_ms = lambda: 180_100
        holder._late_market_max_book_age_ms = 1_000
        holder._read_admission_gate = lambda: (admitted, False)
        holder._active_other_owner_candidate_ids = lambda _r: ()
        holder._pre_entry_block_reason = lambda _r: None
        saved = []
        holder._store = lambda: SimpleNamespace(
            save_robot_candidate_state=lambda *args, **kwargs:
                saved.append(dict(kwargs["robot_state"])),
        )
        holder._get_closed_candle = lambda _s: None
        holder._action_executor = None  # Unexpected order dispatch must crash.
        return holder, fixture.host(), saved

    def test_wedge_monitor_persists_one_pre_retest_proposal_without_order(self):
        from robot_entry_limit import verify_frozen_post_breakout_impulse_quote

        owner, host, saved = self.harness()
        self.assertTrue(owner._advance_one(host))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["phase"], "WAITING_RETEST")
        self.assertEqual(saved[0]["breakout_index"], host.robot_state["breakout_index"])
        self.assertNotIn("execution", saved[0])
        quote = saved[0]["impulse_entry_research"]
        self.assertIs(quote["trading_authorized"], False)
        self.assertTrue(verify_frozen_post_breakout_impulse_quote(host, quote))
        host.robot_state = saved[0]
        host.state_revision += 1
        self.assertTrue(verify_frozen_post_breakout_impulse_quote(host, quote))
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(len(saved), 1)

    def test_no_paper_admission_flow_or_book_never_persists_proposal(self):
        for opts in (
            {"paper": False},
            {"with_flow": False},
            {"admitted": False},
        ):
            with self.subTest(opts=opts):
                owner, host, saved = self.harness(**opts)
                self.assertFalse(owner._advance_one(host))
                self.assertEqual(saved, [])
        owner, host, saved = self.harness()
        owner._get_market_book = lambda _s: None
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])

    def test_optional_source_outage_and_cas_failure_do_not_quarantine(self):
        owner, host, saved = self.harness()
        def broken_source(_record):
            raise RuntimeError("temporary ws disconnected")
        owner._get_pattern_flow_evidence = broken_source
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])

        owner, host, saved = self.harness()
        def conflicting_save(**_kwargs):
            raise RuntimeError("concurrent candidate revision")
        owner._store = lambda: SimpleNamespace(
            save_robot_candidate_state=conflicting_save,
        )
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])

    def test_foreign_position_and_book_uncertainty_never_prepare(self):
        owner, host, saved = self.harness()
        owner._active_other_owner_candidate_ids = lambda _r: ("foreign-owner",)
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])
        owner, host, saved = self.harness()
        owner._pre_entry_block_reason = lambda _r: "FOREIGN_POSITION"
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])
        owner, host, saved = self.harness()
        owner._get_market_book = lambda _s: None
        self.assertFalse(owner._advance_one(host))
        self.assertEqual(saved, [])



class NativeEntryPassInterleaveTests(unittest.TestCase):
    def test_native_entry_between_steps_skips_stale_record_and_preserves_idle_guard(self):
        import threading

        monitor = object.__new__(RobotBreakoutMonitor)
        monitor._tick_pass_lock = threading.Lock()
        monitor._tick_lock = threading.Lock()
        monitor._started = True
        monitor._stop = threading.Event()
        monitor._account_id = ACCOUNT_ID
        monitor._box_impulse_paper_enabled = True
        monitor._wedge_native_first_entry = False
        peer = SimpleNamespace(candidate_id="peer", status="APPROVED",
                               trading_account_id=ACCOUNT_ID,
                               signal_snapshot={"pattern": "Triangle Compression"},
                               robot_state={}, state_revision=1)
        host = SimpleNamespace(candidate_id="box", status="APPROVED",
                               trading_account_id=ACCOUNT_ID,
                               signal_snapshot={"pattern": "IKIGAI_BOX"},
                               robot_state={"phase": "BOX_ENTRY_READY"}, state_revision=1)
        current = {row.candidate_id: row for row in (peer, host)}
        handoffs = []

        def commit(record, epoch):
            handoffs.append((record.candidate_id, epoch))
            current[record.candidate_id] = SimpleNamespace(
                **{**vars(record), "state_revision": 2})
            return current[record.candidate_id]

        monitor._action_executor = SimpleNamespace(box_impulse_entry=commit)
        steps = []

        def advance(record):
            steps.append(record.candidate_id)
            # Even a valid handoff cannot interleave with an active step.
            self.assertFalse(monitor.on_box_impulse_observation(host, 7))
            return True

        monitor._advance_one = advance

        def candidates(*_):
            yield peer
            # The complete pass remains non-idle even between action locks.
            with self.assertRaisesRegex(RuntimeError, "robot_entry_tick_busy"):
                with monitor.shutdown_idle_guard():
                    self.fail("shutdown interleaved with pass")
            self.assertTrue(monitor.on_box_impulse_observation(host, 7))
            yield host

        monitor._store = lambda: SimpleNamespace(
            load_robot_candidates_by_status=candidates,
            get_robot_candidate=current.get,
        )
        self.assertEqual(monitor.tick(), ("peer",))
        self.assertEqual(steps, ["peer"])
        self.assertEqual(handoffs, [("box", 7)])
        with monitor.shutdown_idle_guard():
            self.assertFalse(monitor.on_box_impulse_observation(host, 7))
        self.assertEqual(handoffs, [("box", 7)])


    def test_failed_fresh_read_does_not_abort_peer_step_or_record_execution_fault(self):
        import threading

        monitor = object.__new__(RobotBreakoutMonitor)
        monitor._tick_pass_lock = threading.Lock()
        monitor._tick_lock = threading.Lock()
        monitor._wedge_native_first_entry = False
        monitor._account_id = ACCOUNT_ID
        first = SimpleNamespace(candidate_id="first", status="APPROVED",
                                signal_snapshot={}, robot_state={})
        peer = SimpleNamespace(candidate_id="peer", status="APPROVED",
                               signal_snapshot={}, robot_state={})

        def read(candidate_id):
            if candidate_id == first.candidate_id:
                raise RuntimeError("fresh read unavailable")
            return peer

        monitor._store = lambda: SimpleNamespace(
            load_robot_candidates_by_status=lambda *_: (first, peer),
            get_robot_candidate=read,
        )
        monitor._advance_one = Mock(return_value=True)
        monitor._record_execution_error = Mock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(monitor.tick(), ("peer",))
        monitor._advance_one.assert_called_once_with(peer)
        monitor._record_execution_error.assert_not_called()


if __name__ == "__main__":
    unittest.main()
