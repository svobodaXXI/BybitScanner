"""PAPER option B: a partial first Box fill keeps the frozen STOP (owner, 2026-10-08).

HIMSUSDT 08.10.2026: P1 filled 1.17 @ 28.25 of a 4 x 2.21 grid (P1..P4 28.25 /
28.19 / 28.13 / 28.07, TAKE 28.64, frozen STOP 27.98, fees 0.0006). No STOP
beyond P4 reaches net 2:1 for that entry, so protection raised and the Robot
emergency-closed. The full planned grid still requires net RR >= 2; the actual
partial-fill RR may be lower and is recorded. Temporary SQLite only.
"""
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import robot_protection as rp
from terminal.application.ikigai_box_first_grid import build_box_first_grid_specs
from terminal.domain.models import (
    Category, PositionKey, PositionSide, Price, Quantity, Symbol, TradingAccountId,
)
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.paper.ikigai_box_plan import plan_ikigai_box
from terminal.runtime.paper_runtime import PaperRuntime
from tests.test_terminal_paper_runtime import StaticBookProvider, _instrument, _set_admission

ACCOUNT = TradingAccountId("paper")
HIMS_PRICES = ["28.25", "28.19", "28.13", "28.07"]
FEES = {"entry_fee_rate": "0.0006", "target_fee_rate": "0.0006", "stop_fee_rate": "0.0006"}


def hims_snapshot(*, direction="LONG", prices=None, take="28.64", stop="27.98", tick="0.01"):
    return {
        "pattern": "IKIGAI_BOX", "environment": "PAPER", "execution_authorized": False,
        "attempt": 1, "identity": {"symbol": "HIMSUSDT"},
        "plan": {
            "direction": direction, "limit_prices": prices or HIMS_PRICES,
            "limit_quantities": ["2.21"] * 4, "take_price": take, "stop_price": stop,
        },
        "inputs": {"tick_size": tick, **FEES},
    }


def stop_plan(snapshot, *, entry, quantity="1.17", existing_stop=None, direction="LONG"):
    return rp.build_box_stop_only_plan(
        {"candidate_id": "box-robot-hims", "status": "APPROVED", "signal_snapshot": snapshot},
        {"direction": direction},
        average_entry=D(entry), confirmed_position_quantity=D(quantity),
        existing_stop=D(existing_stop) if existing_stop else None,
    )


def net_rr(entry, stop, take="28.64", fee=D("0.0006")):
    entry, stop, take = D(entry), D(stop), D(take)
    return (take - entry - entry * fee - take * fee) / (entry - stop + entry * fee + stop * fee)


class BoxFirstFillStopTests(unittest.TestCase):
    def test_hims_partial_p1_fill_gets_the_frozen_stop_instead_of_failing(self):
        plan = stop_plan(hims_snapshot(), entry="28.25")
        self.assertEqual((plan.stop_price, plan.take_price), (D("27.98"), D("28.64")))
        self.assertEqual(plan.stop_request.trigger_price, D("27.98"))
        self.assertEqual(plan.stop_basis, "FROZEN_FIRST_FILL")
        self.assertEqual(plan.actual_fill_net_rr, net_rr("28.25", "27.98"))
        self.assertLess(plan.actual_fill_net_rr, 2)

    def test_later_box_topup_preserves_first_armed_stop_price(self):
        # AAVE regression: P4 fill must not reprice an existing STOP.
        snapshot = hims_snapshot()
        first = stop_plan(snapshot, entry="28.25")
        topup = stop_plan(snapshot, entry="28.19", quantity="6.63",
                          existing_stop=str(first.stop_price))
        self.assertEqual(topup.stop_price, first.stop_price)
        self.assertGreater(topup.actual_fill_net_rr, D("0"))

    def test_aave_real_fourth_fill_never_reprices_frozen_stop(self):
        # AAVE 2026-10-31: P4 at 135.35 was immediately stopped only because
        # the armed 135.44 STOP was wrongly tightened to 135.36.
        snapshot = {
            "pattern": "IKIGAI_BOX",
            "identity": {"symbol": "AAVEUSDT"},
            "plan": {
                "direction": "SHORT",
                "limit_prices": ["134.93", "135.07", "135.21", "135.35"],
                "limit_quantities": ["1"] * 4,
                "take_price": "134.04",
                "stop_price": "135.44",
            },
            "inputs": {
                "tick_size": "0.01",
                "entry_fee_rate": "0.0006",
                "target_fee_rate": "0.0006",
                "stop_fee_rate": "0.0006",
            },
        }
        candidate = {"candidate_id": "box-robot-aave",
                     "status": "OPEN", "signal_snapshot": snapshot}
        plan = rp.build_box_stop_only_plan(
            candidate, {"direction": "SHORT"},
            average_entry=D("135.14"), confirmed_position_quantity=D("4"),
            existing_stop=D("135.44"),
        )
        self.assertEqual(plan.stop_price, D("135.44"))
        self.assertEqual(plan.stop_request.trigger_price, D("135.44"))

    def test_the_strict_actual_fill_function_still_reports_the_shortfall(self):
        with self.assertRaises(rp.BoxActualFillRRUnsatisfied):
            rp.box_stop_for_actual_entry(hims_snapshot(), average_entry=D("28.25"))
        self.assertTrue(issubclass(rp.BoxActualFillRRUnsatisfied, rp.RobotProtectionError))

    def test_admissible_states_keep_the_existing_tightening(self):
        three = stop_plan(hims_snapshot(), entry="28.19", quantity="6.63")
        self.assertEqual((three.stop_price, three.stop_basis), (D("28.02"), "ACTUAL_FILL_RR"))
        self.assertGreaterEqual(three.actual_fill_net_rr, 2)
        full = stop_plan(hims_snapshot(), entry="28.16", quantity="8.84")
        self.assertEqual((full.stop_price, full.stop_basis), (D("27.98"), "ACTUAL_FILL_RR"))
        self.assertGreaterEqual(full.actual_fill_net_rr, 2)

    def test_an_already_active_stop_is_never_widened_back_to_the_frozen_stop(self):
        plan = stop_plan(hims_snapshot(), entry="28.25", existing_stop="28.02")
        self.assertEqual((plan.stop_price, plan.stop_basis), (D("28.02"), "FROZEN_FIRST_FILL"))

    def test_full_grid_below_net_two_to_one_still_fails_closed(self):
        # TAKE 28.40 leaves the planned full grid below net 2:1.
        weak = hims_snapshot(take="28.40")
        with self.assertRaises(rp.RobotProtectionError):
            rp.box_stop_for_actual_entry(weak, average_entry=D("28.16"))
        with self.assertRaisesRegex(rp.RobotProtectionError, "full grid"):
            stop_plan(weak, entry="28.25")

    def test_frozen_stop_must_be_tick_aligned_strictly_beyond_p4(self):
        for stop in ("27.985", "28.07"):
            with self.subTest(stop=stop), self.assertRaises(rp.RobotProtectionError):
                stop_plan(hims_snapshot(stop=stop), entry="28.25")

    def test_short_mirror(self):
        prices = ["28.25", "28.31", "28.37", "28.43"]
        short = hims_snapshot(direction="SHORT", prices=prices, take="27.86", stop="28.52")
        with self.assertRaises(rp.BoxActualFillRRUnsatisfied):
            rp.box_stop_for_actual_entry(short, average_entry=D("28.25"))
        plan = stop_plan(short, entry="28.25", direction="SHORT")
        self.assertEqual((plan.stop_price, plan.stop_basis), (D("28.52"), "FROZEN_FIRST_FILL"))
        self.assertLess(plan.actual_fill_net_rr, 2)

    def test_planner_still_rejects_a_grid_below_net_two_to_one(self):
        # ACTUSDT 08.10.2026: the full planned grid itself misses net RR >= 2.
        with self.assertRaisesRegex(ValueError, "net RR >= 2"):
            plan_ikigai_box(
                direction="LONG",
                limit_prices=tuple(D(p) for p in ("0.010297", "0.010290", "0.010283", "0.010276")),
                limit_quantities=(D("6075"),) * 4, working_quantity=D("24300"),
                frozen_f1=D("0.010348"), frozen_f1618=D("0.01028002"), tick_size=D("0.000001"),
                entry_fee_rate=D("0.0006"), target_fee_rate=D("0.0006"), stop_fee_rate=D("0.0006"),
                structural_stop=None, take_price=D("0.010341"),
            )


def _hims_instrument(symbol):
    return replace(
        _instrument(), symbol=symbol, min_price=D("0.01"), tick_size=D("0.01"),
        min_order_quantity=D("0.01"), quantity_step=D("0.01"), min_notional_value=D("5"),
    )


def _p1_book(*, quantity="1.17"):
    now = int(time.time() * 1000)
    return NormalizedOrderBook(
        symbol=Symbol("HIMSUSDT"),
        bids=(PriceLevel(Price(D("28.24")), Quantity(D("5"))),),
        asks=(PriceLevel(Price(D("28.25")), Quantity(D(quantity))),),
        health=BookHealth.READY, received_at_ms=now, available_depth=1,
        source_generation=0, source_sequence=1, source_update_id=1,
        source_event_at_ms=now, source_matching_engine_cts_ms=None,
    )


class HimsOwnerThreadFillTests(unittest.TestCase):
    """The live failure path: owner-thread fill finalization on a partial P1 fill."""

    def setUp(self, *, direction="LONG", market_slots=()):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = PaperRuntime(
            Path(self.tmp.name) / "paper.sqlite3", book_provider=StaticBookProvider(),
            instrument_snapshot=_instrument(), instrument_provider=_hims_instrument,
        )
        self.addCleanup(self.runtime.close)
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="READY")
        store = self.runtime.store
        # f1 28.70 / f1.618 28.10 yields exactly the HIMS grid, TAKE and STOP.
        anchors = ({"anchor_a_price": "29.30", "anchor_b_price": "28.70",
                    "f1": "28.70", "f1618": "28.10", "f2618": "27.13"}
                   if direction == "LONG" else
                   {"anchor_a_price": "27.50", "anchor_b_price": "28.10",
                    "f1": "28.10", "f1618": "28.70", "f2618": "29.67"})
        source_id = self.runtime._prepare_ikigai_box_robot_plan("HIMSUSDT", "5", {
            "direction": direction, "a_time_ms": 1000, "b_time_ms": 2000,
            "decision_time_ms": 3000, **anchors,
        })
        self.source = store.get_robot_candidate(source_id)
        plan = self.source.signal_snapshot["plan"]
        if direction == "LONG":
            self.assertEqual(
                (plan["limit_prices"], plan["limit_quantities"], plan["take_price"], plan["stop_price"]),
                (HIMS_PRICES, ["2.21"] * 4, "28.64", "27.98"),
            )
        self.candidate, _ = store.handoff_box_plan_to_robot(
            source_id, symbol=self.source.symbol,
            expected_snapshot_sha256=self.source.snapshot_sha256,
            approved_at_ms=self.source.updated_at_ms + 1,
        )
        self.assertTrue(store.begin_box_attempt_ownership(source_id))
        specs = build_box_first_grid_specs(self.source, created_at_ms=int(time.time() * 1000))
        from terminal.application.ikigai_box_catchup import (
            build_box_market_plans, build_box_market_ownership_specs, durable_box_market_intent,
        )
        self.market_plans = ()
        if market_slots:
            tick = D(self.source.signal_snapshot["inputs"]["tick_size"])
            price = D(plan["limit_prices"][max(market_slots) - 1])
            bid, ask = ((price - tick, price) if direction == "LONG" else (price, price + tick))
            self.planning_book = replace(
                _p1_book(),
                bids=(PriceLevel(Price(bid), Quantity(D("20"))),),
                asks=(PriceLevel(Price(ask), Quantity(D("20"))),),
            )
            self.market_plans = build_box_market_plans(self.source, self.planning_book, slots=market_slots)
        specs = tuple(spec for spec in specs if spec.slot not in market_slots)
        store.create_box_mixed_entry_ownership(
            source_id, trading_account_id=ACCOUNT, symbol=self.source.symbol,
            market_orders=build_box_market_ownership_specs(self.market_plans),
            limit_orders=specs,
        )
        # The same durable state the monitor writes after exact mixed ownership.
        order_ids = [spec.order_id.value for spec in specs]
        state = dict(self.candidate.robot_state)
        state["execution"] = {
            "entry_mode": "BOX_CATCHUP", "source_box_candidate_id": source_id,
            "box_catchup": {"market_slots": list(market_slots),
                            "limit_slots": [spec.slot for spec in specs],
                            "market_intents": [durable_box_market_intent(p) for p in self.market_plans],
                            "limit_order_ids": order_ids, "book_received_at_ms": 1},
            "limit_order_ids": order_ids,
            "market_order_ids": [p.order_id.value for p in self.market_plans],
            "box_ownership_ready": True,
        }
        self.candidate = store.save_robot_candidate_state(
            self.candidate.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=self.candidate.state_revision, updated_at_ms=self.source.updated_at_ms + 2,
        )
        time.sleep(0.01)  # the fill must be later than the candidate's last write

    def test_partial_p1_fill_is_protected_with_the_frozen_stop_and_recorded(self):
        store = self.runtime.store
        book = _p1_book()
        self.runtime.process_robot_market_event(
            "HIMSUSDT", book, event_id="HIMSUSDT:1", received_at_ms=book.received_at_ms,
        )

        state = store.get_robot_runtime_state(ACCOUNT)
        self.assertEqual((state.mode, state.recovery_status), ("ROBOT_RUNNING", "READY"))
        key = PositionKey(ACCOUNT, Category.LINEAR, Symbol("HIMSUSDT"), 0)
        position = store.get_position_projection(key)
        self.assertEqual((position.side, position.quantity.value), (PositionSide.LONG, D("1.17")))
        self.assertEqual(store.get_protection_projection(key).stop_loss, D("27.98"))
        trade = store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol("HIMSUSDT"))
        self.assertIsNotNone(trade)
        self.assertEqual((trade.stop_price, trade.take_price, trade.average_entry, trade.entry_quantity),
                         (D("27.98"), D("28.64"), D("28.25"), D("1.17")))
        self.assertFalse(any(
            fill.side.value == "Sell"
            for fill in store.load_executions_for_symbol(ACCOUNT, Symbol("HIMSUSDT"))
        ))
        record = store.get_robot_candidate(self.candidate.candidate_id)
        self.assertEqual(record.status, "OPEN")
        first = record.robot_state["execution"]["box_first_fill_protection"]
        self.assertEqual(first["stop_basis"], "FROZEN_FIRST_FILL")
        self.assertEqual((first["stop_price"], first["average_entry"], first["entry_quantity"]),
                         ("27.98", "28.25", "1.17"))
        self.assertEqual(D(first["actual_fill_net_rr"]), net_rr("28.25", "27.98"))
        self.assertLess(D(first["actual_fill_net_rr"]), 2)
        self.assertNotIn("box_emergency_close_intent", record.robot_state["execution"])

    def test_busdt_style_stop_take_race_reconciles_only_matching_execution(self):
        # Recreate the exact historical race in a disposable test DB:
        # the real STOP execution exists, but another Box finalizer has
        # labelled the immutable close TAKE before obligation finalization.
        from tests.test_terminal_paper_runtime import _crossing_book
        store = self.runtime.store
        entry_book = _p1_book()
        self.runtime.process_robot_market_event(
            "HIMSUSDT", entry_book, event_id="HIMSUSDT:entry",
            received_at_ms=entry_book.received_at_ms,
        )
        crossed = _crossing_book("HIMSUSDT", bid="27.97", ask="27.98")
        crossed = replace(
            crossed,
            bids=(PriceLevel(Price(D("27.97")), Quantity(D("5"))),),
            asks=(PriceLevel(Price(D("27.98")), Quantity(D("5"))),),
        )
        obligation = self.runtime.evaluate_robot_protection_crossing(
            "HIMSUSDT", crossed, event_id="HIMSUSDT:stop",
            received_at_ms=crossed.received_at_ms,
        )
        self.assertIsNotNone(obligation)
        self.assertEqual(obligation.winning_leg, "STOP")
        self.assertEqual(obligation.status, "RESOLVED")
        trade = store.get_robot_trade(obligation.trade_id)
        self.assertEqual(trade.exit_reason, "STOP")
        # Only the test fixture may simulate pre-fix corruption via SQL.
        store._connection.execute(
            "UPDATE robot_trades SET exit_reason='TAKE' WHERE trade_id=?",
            (trade.trade_id,),
        )
        store._connection.execute(
            "UPDATE paper_protection_obligations SET status='DISPATCHING' "
            "WHERE obligation_id=?",
            (obligation.obligation_id,),
        )
        pending = store.get_paper_protection_obligation(obligation.obligation_id)
        recovered = self.runtime._dispatch_paper_protection_obligation(
            pending, now_ms=int(time.time() * 1000),
        )
        self.assertEqual(recovered.status, "RESOLVED")
        self.assertEqual(store.get_robot_trade(trade.trade_id).exit_reason, "STOP")
        self.assertEqual(
            store.get_robot_trade(trade.trade_id).realized_pnl_usdt,
            trade.realized_pnl_usdt,
        )
        self.assertEqual(
            store.get_robot_trade(trade.trade_id).fees_costs_usdt,
            trade.fees_costs_usdt,
        )

    def test_the_first_fill_record_is_not_overwritten_by_a_later_pass(self):
        store = self.runtime.store
        book = _p1_book()
        self.runtime.process_robot_market_event(
            "HIMSUSDT", book, event_id="HIMSUSDT:1", received_at_ms=book.received_at_ms,
        )
        before = store.get_robot_candidate(self.candidate.candidate_id).robot_state["execution"][
            "box_first_fill_protection"]
        again = _p1_book(quantity="0.5")
        self.runtime.process_robot_market_event(
            "HIMSUSDT", again, event_id="HIMSUSDT:2", received_at_ms=again.received_at_ms,
        )
        record = store.get_robot_candidate(self.candidate.candidate_id)
        self.assertEqual(record.robot_state["execution"]["box_first_fill_protection"], before)
        trade = store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol("HIMSUSDT"))
        self.assertEqual((trade.entry_quantity, trade.stop_price), (D("1.67"), D("27.98")))


class BoxCatchupPrefillStopTests(unittest.TestCase):
    def _assert_stop_boundary(self, direction):
        HimsOwnerThreadFillTests.setUp(self, direction=direction)
        store = self.runtime.store
        symbol = self.source.symbol
        plan = self.source.signal_snapshot["plan"]
        stop = D(plan["stop_price"])
        tick = D(self.source.signal_snapshot["inputs"]["tick_size"])
        sign = D(1 if direction == "LONG" else -1)
        p4 = next(owner for owner in store.load_box_order_ownership(self.source.candidate_id)
                  if owner.role == "ENTRY" and owner.slot == 4)

        def book_at(price):
            bid, ask = ((price - tick, price) if direction == "LONG"
                        else (price, price + tick))
            return replace(_p1_book(),
                           bids=(PriceLevel(Price(bid), Quantity(D("1"))),),
                           asks=(PriceLevel(Price(ask), Quantity(D("1"))),))

        # Include the spread boundary: entry price is strictly valid, but
        # the opposite executable quote already triggers STOP on this event.
        for index, price in enumerate((stop, stop - sign * tick, stop + sign * tick)):
            with self.subTest(direction=direction, price=price):
                book = book_at(price)
                self.runtime.process_robot_market_event(
                    symbol.value, book, event_id=f"{symbol.value}:gap:{index}",
                    received_at_ms=book.received_at_ms,
                )
                self.assertEqual(store.load_executions_for_symbol(ACCOUNT, symbol), ())
                self.assertEqual(store.get_paper_limit(p4.order_id.value, ACCOUNT).filled_quantity, 0)
                self.assertIsNone(store.get_open_robot_trade_for_symbol(ACCOUNT, symbol))

        # A price improvement between P4 and STOP is valid (#1584).
        # Exercise the actual common matcher with only the P4 slot selected;
        # the ordinary owner-event tests above cover protection finalization.
        inside = stop + sign * 2 * tick
        p4_price = D(plan["limit_prices"][3])
        self.assertGreaterEqual(sign * (p4_price - inside), 0)
        book = book_at(inside)
        self.assertEqual(self.runtime._match_limits_only(
            symbol, book, f"{symbol.value}:inside",
            allowed_order_ids={p4.order_id.value},
        ), 1)
        fills = store.load_executions_for_order(ACCOUNT, p4.order_id)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].price.value, inside)

    def _assert_armed_stop_precedes_topup(self, direction):
        HimsOwnerThreadFillTests.setUp(self, direction=direction)
        store = self.runtime.store
        symbol = self.source.symbol
        plan = self.source.signal_snapshot["plan"]
        tick = D(self.source.signal_snapshot["inputs"]["tick_size"])
        long = direction == "LONG"
        key = PositionKey(ACCOUNT, Category.LINEAR, symbol, 0)
        p1 = D(plan["limit_prices"][0])

        def event(bid, ask, qty, sequence):
            return replace(_p1_book(),
                           bids=(PriceLevel(Price(bid), Quantity(qty)),),
                           asks=(PriceLevel(Price(ask), Quantity(qty)),),
                           source_sequence=sequence, source_update_id=sequence)

        initial = event(p1 - tick if long else p1,
                        p1 if long else p1 + tick, D("1.17"), 1)
        self.runtime.process_robot_market_event(
            symbol.value, initial, event_id=f"{symbol.value}:entry",
            received_at_ms=initial.received_at_ms,
        )
        trade = store.get_open_robot_trade_for_symbol(ACCOUNT, symbol)
        self.assertIsNotNone(trade)
        self.assertEqual(trade.entry_quantity, D("1.17"))
        stop = store.get_protection_projection(key).stop_loss
        self.assertIsNotNone(stop)
        self.assertEqual(stop, trade.stop_price)
        p4 = D(plan["limit_prices"][3])
        self.assertTrue(stop + tick <= p4 if long else stop - tick >= p4)
        entry_side = "Buy" if long else "Sell"
        before = tuple(f for f in store.load_executions_for_symbol(ACCOUNT, symbol)
                       if f.side.value == entry_side)
        time.sleep(0.01)
        crossed = event(stop if long else stop - tick,
                        stop + tick if long else stop, D("5"), 2)
        _, obligation = self.runtime.process_robot_market_event(
            symbol.value, crossed, event_id=f"{symbol.value}:stop",
            received_at_ms=crossed.received_at_ms,
        )
        after = tuple(f for f in store.load_executions_for_symbol(ACCOUNT, symbol)
                      if f.side.value == entry_side)
        self.assertEqual(after, before)
        self.assertIsNotNone(obligation)
        self.assertEqual((obligation.winning_leg, obligation.status), ("STOP", "RESOLVED"))
        self.assertEqual(store.get_position_projection(key).side, PositionSide.FLAT)
        closed = store.get_robot_trade(trade.trade_id)
        self.assertEqual((closed.exit_reason, closed.entry_quantity), ("STOP", D("1.17")))

    def test_long_armed_stop_precedes_marketable_topup(self):
        self._assert_armed_stop_precedes_topup("LONG")

    def test_short_armed_stop_precedes_marketable_topup(self):
        self._assert_armed_stop_precedes_topup("SHORT")

    def test_long_catchup_never_fills_at_or_below_stop(self):
        self._assert_stop_boundary("LONG")

    def test_short_catchup_never_fills_at_or_above_stop(self):
        self._assert_stop_boundary("SHORT")


class BoxCatchupMarketStopTests(unittest.TestCase):
    def _assert_market_boundary(self, direction):
        from terminal.api.models import CommandResultStatus
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
        from terminal.runtime.paper_runtime import _DirectRobotActionExecutor

        HimsOwnerThreadFillTests.setUp(self, direction=direction, market_slots=(1, 2))
        store = self.runtime.store
        symbol = self.source.symbol
        key = PositionKey(ACCOUNT, Category.LINEAR, symbol, 0)
        first, topup = self.market_plans
        tick = D(self.source.signal_snapshot["inputs"]["tick_size"])
        frozen_stop = D(self.source.signal_snapshot["plan"]["stop_price"])
        long = direction == "LONG"

        def crossed(stop, *, adverse=False):
            # Spread alone qualifies STOP, despite a still-valid entry quote;
            # also check the strictly adverse gap.
            exit_quote = stop - tick if long and adverse else stop + tick if adverse else stop
            bid, ask = ((exit_quote, stop + tick) if long else (stop - tick, exit_quote))
            return replace(_p1_book(),
                           bids=(PriceLevel(Price(bid), Quantity(D("20"))),),
                           asks=(PriceLevel(Price(ask), Quantity(D("20"))),),
                           source_sequence=2, source_update_id=2)

        def dispatch(plan, book):
            # Exercise the exact dispatch wiring and real PAPER API, with an
            # inline owner dispatcher (this temporary store belongs to the test).
            with patch.object(self.runtime, "_dispatch_robot_market_book", return_value=self.planning_book), \
                    patch.object(self.runtime, "_dispatch_robot_command", side_effect=lambda op: op(self.runtime)), \
                    patch.object(self.runtime, "_robot_execution_book", return_value=book):
                return self.runtime._dispatch_robot_market_submit(plan.request, plan.identity)

        for adverse in (False, True):
            with self.subTest(direction=direction, adverse=adverse):
                result = dispatch(first, crossed(frozen_stop, adverse=adverse))
                self.assertEqual(result.status, CommandResultStatus.BLOCKED)
                self.assertEqual(result.reason_code, "BOX_CATCHUP_MARKET_STOP_UNPROVEN")
                self.assertIsNone(store.get_command(first.identity.command_id))
                self.assertEqual(store.load_executions_for_symbol(ACCOUNT, symbol), ())

        # Canonical fresh market at the planning price is still executable.
        book = replace(self.planning_book, received_at_ms=int(time.time() * 1000))
        result = dispatch(first, book)
        self.assertEqual(result.status, CommandResultStatus.COMPLETED, result)
        fills = store.load_executions_for_order(ACCOUNT, first.order_id)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].quantity.value, first.quantity)
        self.assertEqual(fills[0].price.value, first.best_price)

        # The real existing monitor owns protection finalization; do not
        # fabricate an OPEN trade or a protection projection in the fixture.
        monitor = RobotBreakoutMonitor(
            lambda: store, ACCOUNT, get_closed_candle=lambda _symbol: None,
            action_executor=_DirectRobotActionExecutor(self.runtime),
            tick_size_provider=lambda _symbol: tick,
            clock_ms=lambda: int(time.time() * 1000),
            emergency_close_path=self.runtime._owner_emergency_close_path(book),
        )
        current = store.get_robot_candidate(self.candidate.candidate_id)
        self.assertTrue(monitor._sync_box_trade(current, current.robot_state["execution"]))
        trade = store.get_open_robot_trade_for_symbol(ACCOUNT, symbol)
        self.assertIsNotNone(trade)
        stop = store.get_protection_projection(key).stop_loss
        self.assertEqual(stop, trade.stop_price)

        # A completed stable identity remains an idempotent result, while a
        # different pending ENTRY cannot add quantity at the same STOP event.
        time.sleep(0.01)
        stop_book = crossed(stop)
        self.assertEqual(dispatch(first, stop_book).status, CommandResultStatus.COMPLETED)
        self.assertEqual(store.load_executions_for_order(ACCOUNT, first.order_id), fills)
        denied = dispatch(topup, stop_book)
        self.assertEqual(denied.status, CommandResultStatus.BLOCKED)
        self.assertIsNone(store.get_command(topup.identity.command_id))
        self.assertEqual(store.load_executions_for_order(ACCOUNT, topup.order_id), ())
        self.assertEqual(store.get_position_projection(key).quantity.value, first.quantity)
        _, obligation = self.runtime.process_robot_market_event(
            symbol.value, stop_book, event_id=f"{symbol.value}:market-stop",
            received_at_ms=stop_book.received_at_ms,
        )
        self.assertIsNotNone(obligation)
        self.assertEqual((obligation.winning_leg, obligation.status), ("STOP", "RESOLVED"))
        self.assertEqual(store.get_position_projection(key).side, PositionSide.FLAT)
        self.assertEqual(store.get_robot_trade(trade.trade_id).entry_quantity, first.quantity)

    def test_long_market_stop_prevents_first_entry_and_topup(self):
        self._assert_market_boundary("LONG")

    def test_short_market_stop_prevents_first_entry_and_topup(self):
        self._assert_market_boundary("SHORT")


def _refuse_stop(*_args, **_kwargs):
    raise rp.RobotProtectionError("simulated initial STOP refusal")


class HimsStopRefusalOwnerThreadCloseTests(HimsOwnerThreadFillTests):
    """STOP refusal on the owner thread: close in the same event, not NO_CLOSE_PATH.

    Inherits only the fixture; the two inherited tests are skipped here.
    """

    test_partial_p1_fill_is_protected_with_the_frozen_stop_and_recorded = None
    test_the_first_fill_record_is_not_overwritten_by_a_later_pass = None

    def setUp(self):
        super().setUp()
        # No streamed book: the owner may only use the event's own immutable book.
        self.runtime._streamed_book = lambda symbol: None

    def _sells(self):
        return [fill for fill in self.runtime.store.load_executions_for_symbol(
            ACCOUNT, Symbol("HIMSUSDT")) if fill.side.value == "Sell"]

    def _commands(self):
        return self.runtime.store._connection.execute(
            "SELECT COUNT(*) FROM trading_commands WHERE symbol='HIMSUSDT'").fetchone()[0]

    def _background_pass(self, fresh_book):
        # What the 60 s background monitor does: dispatcher hop, REST-free book source.
        self.runtime._robot_command_dispatcher = lambda operation: operation(self.runtime)
        self.runtime._streamed_book = lambda symbol: fresh_book
        monitor = self.runtime._robot_breakout_monitor
        monitor.process_authoritative_fill("HIMSUSDT")
        monitor.tick()

    def test_refused_initial_stop_is_closed_in_the_same_owner_event(self):
        store = self.runtime.store
        book = _p1_book()
        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self.runtime.process_robot_market_event(
                "HIMSUSDT", book, event_id="HIMSUSDT:1", received_at_ms=book.received_at_ms,
            )

        sells = self._sells()
        self.assertEqual([(fill.quantity.value, fill.price.value) for fill in sells],
                         [(D("1.17"), D("28.24"))])
        key = PositionKey(ACCOUNT, Category.LINEAR, Symbol("HIMSUSDT"), 0)
        self.assertEqual(store.get_position_projection(key).side, PositionSide.FLAT)
        record = store.get_robot_candidate(self.candidate.candidate_id)
        self.assertEqual(record.status, "INVALIDATED")
        execution = record.robot_state["execution"]
        self.assertEqual(execution["protection_failure"], "RobotProtectionError")
        self.assertEqual(execution["box_emergency_close_intent"]["slot"], 0)
        self.assertEqual(D(execution["box_emergency_close_intent"]["quantity"]), D("1.17"))
        self.assertEqual(
            sorted(order.status for order in (
                store.get_paper_limit(item.order_id.value, ACCOUNT)
                for item in store.load_box_order_ownership(self.source.candidate_id)
                if item.role == "ENTRY")),
            ["cancelled"] * 4,
        )
        state = store.get_robot_runtime_state(ACCOUNT)
        self.assertEqual((state.mode, state.recovery_status), ("ROBOT_RUNNING", "READY"))
        self.assertNotIn("NO_CLOSE_PATH", state.reason or "")
        self.assertIsNone(store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol("HIMSUSDT")))

    def test_background_monitor_never_sends_a_second_close(self):
        book = _p1_book()
        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self.runtime.process_robot_market_event(
                "HIMSUSDT", book, event_id="HIMSUSDT:1", received_at_ms=book.received_at_ms,
            )
        before = (len(self._sells()), self._commands())
        self.assertEqual(before[0], 1)

        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self._background_pass(_p1_book())

        self.assertEqual((len(self._sells()), self._commands()), before)

    def test_owner_close_without_valid_evidence_keeps_the_fence_and_closes_exactly_once_later(self):
        store = self.runtime.store
        stale = replace(_p1_book(), received_at_ms=int(time.time() * 1000) - 10_000)
        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self.runtime.process_robot_market_event(
                "HIMSUSDT", stale, event_id="HIMSUSDT:1", received_at_ms=stale.received_at_ms,
            )

        key = PositionKey(ACCOUNT, Category.LINEAR, Symbol("HIMSUSDT"), 0)
        self.assertEqual(self._sells(), [])
        self.assertEqual(store.get_position_projection(key).side, PositionSide.LONG)
        state = store.get_robot_runtime_state(ACCOUNT)
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertIn("ROBOT_BOX_EMERGENCY_CLOSE_PENDING", state.reason)
        intent = store.get_robot_candidate(self.candidate.candidate_id).robot_state[
            "execution"]["box_emergency_close_intent"]

        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self._background_pass(_p1_book())
            self._background_pass(_p1_book())

        sells = self._sells()
        self.assertEqual(len(sells), 1)
        self.assertEqual(store.get_position_projection(key).side, PositionSide.FLAT)
        self.assertEqual(sells[0].order_id.value, intent["order_id"])

    def test_committed_emergency_exit_is_not_replaced_by_later_successful_stop(self):
        """After no-dispatch failure, finish EXIT-0 once; never strand an OPEN Box."""
        store = self.runtime.store
        symbol = Symbol("HIMSUSDT")
        stale = replace(_p1_book(), received_at_ms=int(time.time() * 1000) - 10_000)
        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self.runtime.process_robot_market_event(
                "HIMSUSDT", stale, event_id="HIMSUSDT:1",
                received_at_ms=stale.received_at_ms,
            )
        record = store.get_robot_candidate(self.candidate.candidate_id)
        intent = record.robot_state["execution"]["box_emergency_close_intent"]
        self.assertEqual(store.get_robot_runtime_state(ACCOUNT).recovery_status,
                         "RECONCILIATION_REQUIRED")
        self.assertEqual(self._sells(), [])
        self.assertEqual(store.robot_symbol_quarantine_candidate_ids(
            ACCOUNT, symbol), (record.candidate_id,))

        # STOP would succeed now; a committed EXIT-0 must take precedence.
        with patch.object(rp, "build_box_stop_only_plan",
                          wraps=rp.build_box_stop_only_plan) as build_stop:
            self._background_pass(_p1_book())
            commands_after = self._commands()
            self._background_pass(_p1_book())
        self.assertEqual(build_stop.call_count, 0)
        self.assertEqual(len(self._sells()), 1)
        self.assertEqual(self._sells()[0].order_id.value, intent["order_id"])
        self.assertEqual(self._commands(), commands_after)
        self.assertEqual(store.get_position_projection(
            PositionKey(ACCOUNT, Category.LINEAR, symbol, 0)).side,
            PositionSide.FLAT)
        self.assertEqual(store.get_robot_candidate(record.candidate_id).status,
                         "INVALIDATED")
        self.assertIsNone(store.get_open_robot_trade_for_symbol(ACCOUNT, symbol))
        self.assertEqual(store.robot_symbol_quarantine_candidate_ids(
            ACCOUNT, symbol), ())

    def test_committed_emergency_exit_rejects_wrong_side_after_restart(self):
        """Even a valid command digest cannot authorize the wrong EXIT direction."""
        store = self.runtime.store
        symbol = Symbol("HIMSUSDT")
        stale = replace(_p1_book(), received_at_ms=int(time.time() * 1000) - 10_000)
        with patch.object(rp, "build_box_stop_only_plan", _refuse_stop):
            self.runtime.process_robot_market_event(
                "HIMSUSDT", stale, event_id="HIMSUSDT:1",
                received_at_ms=stale.received_at_ms,
            )
        record = store.get_robot_candidate(self.candidate.candidate_id)
        state = dict(record.robot_state)
        execution = dict(state["execution"])
        wrong_side = dict(execution["box_emergency_close_intent"])
        wrong_side["side"] = "Buy"  # Box LONG must only close with Sell.
        execution["box_emergency_close_intent"] = wrong_side
        state["execution"] = execution
        store.save_robot_candidate_state(
            record.candidate_id, status="APPROVED", robot_state=state,
            expected_revision=record.state_revision,
            updated_at_ms=max(int(time.time() * 1000), record.updated_at_ms + 1),
        )
        self._background_pass(_p1_book())
        self.assertEqual(self._sells(), [])
        self.assertEqual(store.get_position_projection(
            PositionKey(ACCOUNT, Category.LINEAR, symbol, 0)).side,
            PositionSide.LONG)
        self.assertEqual(store.robot_symbol_quarantine_candidate_ids(
            ACCOUNT, symbol), (record.candidate_id,))


class BoxImpulseOwnerThreadLifecycleTests(unittest.TestCase):
    def test_real_paper_impulse_partial_fill_stop_cancel_and_take(self):
        self._exercise_impulse_lifecycle(restart=False, exit_leg="TAKE")

    def test_real_paper_impulse_restart_retires_old_entry_and_preserves_take(self):
        self._exercise_impulse_lifecycle(restart=True, exit_leg="TAKE")

    def test_real_paper_impulse_restart_preserves_stop_and_closes_exact_remainder(self):
        self._exercise_impulse_lifecycle(restart=True, exit_leg="STOP")

    def _exercise_impulse_lifecycle(self, *, restart, exit_leg):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from terminal.domain.models import Category, PositionKey, PositionSide, Price, Quantity
        from terminal.runtime.paper_runtime import PaperRuntime
        from tests.test_terminal_paper_runtime import MutableBookProvider, _instrument, _set_admission

        from tests.test_sustained_absorption import L200WindowTests

        original, source, receipt, book, now = L200WindowTests().impulse_entry_fixture()
        account = original.trading_account_id
        symbol = original.symbol
        clock = [now]
        instrument = replace(
            _instrument(), tick_size=D("0.01"), quantity_step=D("0.1"),
            min_order_quantity=D("0.1"),
        )
        provider = MutableBookProvider(symbol.value, book)
        facts = SimpleNamespace(
            daily_gate={"enabled": True, "latched": False, "data_available": True,
                        "baseline_equity_usdt": "5000", "current_adjusted_equity_usdt": "5000",
                        "block_pct": "-1"},
            committed_worst_case_usdt=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
                "time.time", side_effect=lambda: (clock[0] + 0.1) / 1000), patch(
                "terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            runtime = PaperRuntime(
                Path(directory) / "paper.sqlite3", book_provider=provider,
                instrument_snapshot=instrument, instrument_provider=lambda _: instrument,
                box_impulse_paper_enabled=True,
            )
            try:
                _set_admission(runtime, mode="ROBOT_RUNNING", recovery_status="READY")
                store = runtime.store
                saved, _ = store.save_box_plan_only(snapshot=source.signal_snapshot, created_at_ms=3001)
                record, _ = store.handoff_box_plan_to_robot(
                    saved.candidate_id, symbol=saved.symbol,
                    expected_snapshot_sha256=saved.snapshot_sha256,
                    approved_at_ms=original.approved_at_ms,
                )
                self.assertEqual(original, record)
                epoch = store.get_robot_runtime_state(account).version
                runtime._box_impulse_observer = SimpleNamespace(get_pinned_box_recent=lambda _: receipt)
                runtime._box_impulse_coverage_ready = lambda _: True
                runtime._box_impulse_source_current = lambda _: True
                runtime._autopilot_protection_health = lambda: True
                committed = runtime._robot_commit_box_impulse_entry(record, epoch, ({}, 5000))
                self.assertIsNotNone(committed)
                intent = committed.robot_state["execution"]["box_impulse_intent"]
                entry_id = intent["order_id"]
                stop = D(intent["stop_price"])
                take = D(intent["take_price"])
                key = PositionKey(account, Category.LINEAR, symbol, 0)
                self.assertEqual(len(store.load_box_order_ownership(source.candidate_id)), 1)

                def event(sequence, bid, ask, qty):
                    update = replace(
                        book, received_at_ms=clock[0], source_generation=0,
                        source_sequence=sequence, source_update_id=sequence,
                        source_event_at_ms=clock[0],
                        bids=(replace(book.bids[0], price=Price(D(bid)), quantity=Quantity(D(qty))),),
                        asks=(replace(book.asks[0], price=Price(D(ask)), quantity=Quantity(D(qty))),),
                    )
                    provider.set_book(symbol.value, update)
                    return runtime.process_robot_market_event(
                        symbol.value, update, event_id=f"{symbol.value}:{sequence}",
                        received_at_ms=clock[0],
                    )

                clock[0] += 1
                event(1, "92.39", "92.4", "0.7")
                position = store.get_position_projection(key)
                self.assertEqual((position.side, position.quantity.value), (PositionSide.LONG, D("0.7")))
                self.assertGreaterEqual(store.get_protection_projection(key).stop_loss, stop)
                trade = store.get_open_robot_trade_for_symbol(account, symbol)
                self.assertIsNotNone(trade)
                self.assertEqual(trade.entry_quantity, D("0.7"))
                self.assertEqual(store.get_paper_limit(entry_id, account).filled_quantity, D("0.7"))

                if restart:
                    # Reopen the actual same SQLite file; do not inject a new
                    # READY epoch, source pin, or simulated position/order.
                    clock[0] += 1
                    runtime.close()
                    runtime = PaperRuntime(
                        Path(directory) / "paper.sqlite3", book_provider=provider,
                        instrument_snapshot=instrument, instrument_provider=lambda _: instrument,
                        box_impulse_paper_enabled=True,
                    )
                    store = runtime.store
                    self.assertIsNone(runtime._box_impulse_source_current)
                    self.assertEqual(store.get_position_projection(key).quantity.value, D("0.7"))
                    self.assertGreaterEqual(store.get_protection_projection(key).stop_loss, stop)
                    # Even before wall-clock expiry a lost original pin cannot
                    # fill the remaining entry after restart.
                    self.assertLess(clock[0], intent["expires_at_ms"])
                    event(2, "92.39", "92.4", "5")
                    self.assertEqual(store.get_position_projection(key).quantity.value, D("0.7"))

                clock[0] = intent["expires_at_ms"] + 1
                runtime._box_impulse_source_current = lambda _: False
                event(3, "92.39", "92.4", "5")
                self.assertEqual(store.get_position_projection(key).quantity.value, D("0.7"))
                runtime.robot_synchronize_pending_entries()
                entry = store.get_paper_limit(entry_id, account)
                self.assertEqual(entry.status, "cancelled")
                self.assertEqual(entry.filled_quantity, D("0.7"))
                owners = store.load_box_order_ownership(source.candidate_id)
                exits = [o for o in owners if o.role == "EXIT"]
                self.assertEqual(len(exits), 1)
                target = store.get_paper_limit(exits[0].order_id.value, account)
                self.assertEqual((target.quantity, target.price), (D("0.7"), take))
                self.assertGreaterEqual(store.get_protection_projection(key).stop_loss, stop)

                clock[0] += 1
                if exit_leg == "TAKE":
                    event(4, str(take), str(take + D("0.01")), "5")
                else:
                    actual_stop = store.get_protection_projection(key).stop_loss
                    event(4, str(actual_stop - D("0.01")), str(actual_stop), "5")
                self.assertEqual(store.get_position_projection(key).quantity.value, 0)
                closed = store.get_robot_trade(trade.trade_id)
                self.assertEqual(closed.exit_reason, exit_leg)
                self.assertEqual(store.get_robot_candidate(record.candidate_id).status, "CLOSED")
                self.assertEqual(store.load_active_paper_limits(account, symbol), ())
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
