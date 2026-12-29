"""Virtual-only next-M1-open execution: no external trading endpoints."""
import unittest
from decimal import Decimal

from research.historical_market_replay import Candle
from research.simulator_v2.timeline import MINUTE_MS
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.virtual_account import VirtualAccount
from research.simulator_v2.virtual_exchange import (
    MarketRequest,
    RobotStopRequest,
    VirtualExchange,
)

D = Decimal


def bar(index, opening="100", highest="110", lowest="90", closing="105"):
    return Candle(
        start_ms=index * MINUTE_MS, interval_ms=MINUTE_MS,
        open=D(opening), high=D(highest), low=D(lowest),
        close=D(closing), volume=D("10"),
    )


class VirtualExchangeTests(unittest.TestCase):
    def setup_exchange(self, initial=D("1000"), fee=D("0.001")):
        account = VirtualAccount(
            simulation_run_id="sim-1", symbol="BTCUSDT",
            initial_balance=initial,
        )
        return VirtualExchange(account=account, taker_fee_rate=fee)

    def test_order_only_fills_at_following_open_and_account_receives_receipt(self):
        exchange = self.setup_exchange()
        self.assertIsNone(exchange.on_closed_minute(bar(0)))
        self.assertEqual(exchange.virtual_time_ms, MINUTE_MS)
        order = MarketRequest(order_id="order-1", side="BUY", quantity=D("2"))
        exchange.submit(order, submitted_at_ms=MINUTE_MS)
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.pending, order)
        fill = exchange.on_closed_minute(bar(1, opening="102", highest="108", lowest="97"))
        self.assertEqual(fill.virtual_time_ms, 2 * MINUTE_MS)
        self.assertEqual(fill.price, D("102"))
        self.assertEqual(fill.fee, D("0.204"))
        self.assertEqual(fill.fill_id, "order-1_fill")
        self.assertEqual(exchange.account.fills, (fill,))
        self.assertIsNone(exchange.pending)
        account = exchange.account.snapshot(as_of_ms=2 * MINUTE_MS, mark_price=D("105"))
        self.assertEqual(account.position_quantity, D("2"))
        self.assertEqual(account.average_entry, D("102"))
        self.assertEqual(account.balance, D("999.796"))
        self.assertEqual(account.unrealized_pnl, D("6"))
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED", "FILLED"])

    def test_closed_position_and_net_pnl_reuse_existing_account(self):
        exchange = self.setup_exchange(fee=D("0"))
        exchange.on_closed_minute(bar(0))
        exchange.submit(MarketRequest("entry", "SELL", D("1")), submitted_at_ms=MINUTE_MS)
        exchange.on_closed_minute(bar(1, opening="100"))
        exchange.submit(MarketRequest("exit", "BUY", D("1")), submitted_at_ms=2 * MINUTE_MS)
        exchange.on_closed_minute(bar(2, opening="90"))
        report = exchange.account.snapshot(as_of_ms=3 * MINUTE_MS)
        self.assertEqual(report.position_quantity, D("0"))
        self.assertEqual(report.realized_gross_pnl, D("10"))
        self.assertEqual(report.balance, D("1010"))

    def test_no_holes_duplicates_or_same_candle_lookahead(self):
        exchange = self.setup_exchange()
        with self.assertRaises(ValueError):
            exchange.submit(MarketRequest("id1", "BUY", D("1")), submitted_at_ms=0)
        exchange.on_closed_minute(bar(0))
        exchange.submit(MarketRequest("id1", "BUY", D("1")), submitted_at_ms=MINUTE_MS)
        with self.assertRaises(ValueError):
            exchange.submit(MarketRequest("id2", "BUY", D("1")), submitted_at_ms=MINUTE_MS)
        with self.assertRaises(ValueError):
            exchange.on_closed_minute(bar(0))
        with self.assertRaises(ValueError):
            exchange.on_closed_minute(bar(2))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.virtual_time_ms, MINUTE_MS)
        exchange.on_closed_minute(bar(1))
        with self.assertRaises(ValueError):
            exchange.submit(MarketRequest("id1", "BUY", D("1")), submitted_at_ms=2 * MINUTE_MS)

    def test_cancellation_and_idempotent_order_identity(self):
        exchange = self.setup_exchange()
        exchange.on_closed_minute(bar(0))
        exchange.submit(MarketRequest("cancel1", "BUY", D("1")), submitted_at_ms=MINUTE_MS)
        exchange.cancel_pending("cancel1", cancelled_at_ms=MINUTE_MS)
        self.assertIsNone(exchange.on_closed_minute(bar(1)))
        self.assertEqual(exchange.account.fills, ())
        with self.assertRaises(ValueError):
            exchange.submit(MarketRequest("cancel1", "BUY", D("1")), submitted_at_ms=2 * MINUTE_MS)
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED", "CANCELLED"])

    def test_failed_fill_stops_clock_preserves_pending_and_can_cancel(self):
        exchange = self.setup_exchange(initial=D("1"), fee=D("0.1"))
        exchange.on_closed_minute(bar(0))
        request = MarketRequest("too-expensive", "BUY", D("1"))
        exchange.submit(request, submitted_at_ms=MINUTE_MS)
        with self.assertRaises(ValueError):
            exchange.on_closed_minute(bar(1, opening="100"))
        self.assertEqual(exchange.virtual_time_ms, MINUTE_MS)
        self.assertEqual(exchange.pending, request)
        self.assertEqual(exchange.account.fills, ())
        exchange.cancel_pending("too-expensive", cancelled_at_ms=MINUTE_MS)
        self.assertIsNone(exchange.on_closed_minute(bar(1)))

    def test_only_internal_virtual_decimal_orders_are_accepted(self):
        for args in (
            ("one", "BUY", D("0"), "SIMULATION"),
            ("two", "SELL", D("NaN"), "SIMULATION"),
            ("three", "BUY", D("1"), "PAPER"),
            ("four", "LONG", D("1"), "SIMULATION"),
            ("bad/order", "BUY", D("1"), "SIMULATION"),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                MarketRequest(*args)
        exchange = self.setup_exchange()
        self.assertFalse(hasattr(exchange, "api"))
        self.assertFalse(hasattr(exchange, "client"))
        with self.assertRaises(ValueError):
            VirtualExchange(account=exchange.account, taker_fee_rate=D("-0.01"))

    def test_historical_native_market_registration_is_causal_and_fills_by_sweep(self):
        # CR-HISTORICAL-L2-MULTI-ORDER-EXECUTION-001: registration stays
        # causal, and a queued native MARKET now executes on the next original
        # book by a shared-liquidity sweep instead of staying inert.
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            taker_fee_rate=D("0.001"), execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("2")),), ((D("100"), D("2")),))
        exchange.on_historical_book(book)
        order = MarketRequest("historical-market", "BUY", D("1"))
        for invalid in (stamp - 1, stamp + 2001):
            with self.assertRaises(ValueError):
                exchange.submit_robot_market(order, submitted_at_ms=invalid)
        self.assertEqual(exchange.events, ())
        exchange.submit_robot_market(order, submitted_at_ms=stamp)
        self.assertEqual(exchange.robot_markets, (order,))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED"])
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1501)
        self.assertEqual(exchange.robot_markets, (order,))
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED"])
        with self.assertRaises(ValueError):
            exchange.submit_robot_market(
                MarketRequest(order.order_id, "BUY", D("2")),
                submitted_at_ms=stamp + 1501)
        later = BookState("BTCUSDT", stamp + 2002, stamp + 2002, 2, 2,
                          book.bids, ((D("100"), D("1")), (D("102"), D("1"))))
        exchange.on_historical_book(later)
        (fill,) = exchange.account.fills
        self.assertEqual(fill.price, D("100"))
        self.assertEqual(fill.fee, D("0.1"))
        self.assertEqual(exchange.robot_markets, ())
        self.assertEqual(
            [e.kind for e in exchange.events], ["SUBMITTED", "FILLED"])
        with self.assertRaises(ValueError):
            exchange.submit_robot_market(order, submitted_at_ms=stamp + 2002)
        self.assertEqual(len(exchange.account.fills), 1)

    def test_historical_native_market_preview_depth_and_no_mutation(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            taker_fee_rate=D("0.001"), execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("2")),), ((D("100"), D("1")),))
        exchange.on_historical_book(book)
        order = MarketRequest("preview-market", "BUY", D("2"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        events = exchange.events
        before = exchange.account.snapshot(as_of_ms=stamp + 1, mark_price=D("100"))
        for at, asks in (
            (stamp + 1, ((D("100"), D("2")),)),
            (stamp + 2, ((D("100"), D("1")),)),
        ):
            with self.assertRaises(ValueError):
                exchange.preview_historical_robot_market(BookState(
                    "BTCUSDT", at, at, 2, 2, book.bids, asks,
                ))
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, ((D("100"), D("1")), (D("102"), D("1"))))
        fill = exchange.preview_historical_robot_market(later)
        self.assertEqual(fill.price, D("101"))
        self.assertEqual(fill.quantity, D("2"))
        self.assertEqual(fill.fee, D("0.202"))
        self.assertEqual(fill.virtual_time_ms, stamp + 2)
        self.assertEqual(exchange.events, events)
        self.assertEqual(exchange.robot_markets, (order,))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 1, mark_price=D("100")), before)

    def test_historical_sweep_plan_tracks_exact_levels_without_consumption(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            taker_fee_rate=D("0.001"), execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),),
                         ((D("100"), D("1")), (D("102"), D("3"))))
        exchange.on_historical_book(book)
        expected = (D("101"), ((D("100"), D("1")), (D("102"), D("1"))))
        for _ in range(2):
            self.assertEqual(exchange._l2_sweep_plan(
                side="BUY", quantity=D("2"), limit_price=None), expected)
        self.assertEqual(exchange._l2_sweep(
            side="BUY", quantity=D("2"), limit_price=None), D("101"))
        self.assertIsNone(exchange._l2_sweep_plan(
            side="BUY", quantity=D("2"), limit_price=D("100"),
            allow_unfilled_limit=True))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.events, ())

    def test_historical_partial_limit_sweep_is_opt_in(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            taker_fee_rate=D("0.001"), execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        exchange.on_historical_book(BookState(
            "BTCUSDT", stamp, stamp, 1, 1,
            ((D("99"), D("38")), (D("98"), D("200"))),
            ((D("100"), D("38")), (D("102"), D("200"))),
        ))
        for side, price in (("BUY", D("100")), ("SELL", D("99"))):
            args = dict(side=side, quantity=D("179"), limit_price=price,
                        allow_unfilled_limit=True)
            self.assertIsNone(exchange._l2_sweep_plan(**args))
            self.assertEqual(exchange._l2_sweep_plan(
                **args, allow_partial_limit=True),
                (price, ((price, D("38")),)))
        self.assertIsNone(exchange._l2_sweep_plan(
            side="BUY", quantity=D("179"), limit_price=D("99"),
            allow_unfilled_limit=True, allow_partial_limit=True))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.events, ())

    def test_box_projection_matches_partial_quotes_not_public_print(self):
        """Synthetic frozen intent; not Scanner/Admission or exit-lifecycle parity."""
        from dataclasses import replace
        from types import SimpleNamespace
        from robot_entry_flow_evidence import TakerPrint
        from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
        from terminal.domain.models import OrderSide, Price, Quantity, Symbol
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.paper.matching import match_limit_order

        for side in ("BUY", "SELL"):
            with self.subTest(side=side):
                exchange = VirtualExchange(
                    account=self.setup_exchange(initial=D("5000")).account,
                    execution_mode="HISTORICAL_L2",
                )
                exchange.enable_account_quote_protection()
                exchange.on_closed_minute(bar(0))
                stamp = MINUTE_MS + 10
                first = BookState(
                    "BTCUSDT", stamp, stamp, 1, 1,
                    ((D("99"), D("2")), (D("98"), D("20"))),
                    ((D("100"), D("2")), (D("102"), D("20"))),
                )
                exchange.on_historical_book(first)
                limit = D("100") if side == "BUY" else D("99")
                intent = {
                    "order_id": "box-first", "side": side.title(),
                    "quantity": "10", "price": str(limit),
                    "stop_price": "95" if side == "BUY" else "105",
                    "take_price": "110" if side == "BUY" else "90",
                    "decision_ms": stamp + 1, "expires_at_ms": stamp + 10,
                }
                adapter = SimpleNamespace(
                    session=SimpleNamespace(exchange=exchange),
                    virtual_clock_ms=lambda: stamp + 1,
                )
                committed = SimpleNamespace(robot_state={
                    "execution": {"box_impulse_intent": intent},
                })
                # Actual SIMULATION BOX intent-to-venue adapter; no admission asserted.
                with self.assertRaisesRegex(RuntimeError, "original source gate"):
                    ConnectedSimulationRobot._submit_simulation_impulse_intent(
                        adapter, committed)
                self.assertEqual(exchange.events, ())
                self.assertIsNone(exchange.pending)
                authorized = [False]
                ConnectedSimulationRobot._submit_simulation_impulse_intent(
                    adapter, committed, quote_eligible=lambda _: authorized[0],
                )
                denied = replace(first, available_at_ms=stamp + 2,
                                 engine_at_ms=stamp + 2, sequence=2, update_id=2)
                self.assertIsNone(exchange.on_historical_book(denied))
                self.assertEqual(exchange.pending.quantity, D("10"))
                print_through = TakerPrint(
                    "BTCUSDT", "through", stamp + 3,
                    "Sell" if side == "BUY" else "Buy",
                    D("99") if side == "BUY" else D("100"), D("1"),
                )
                self.assertIsNone(exchange.on_historical_trade(print_through))
                self.assertEqual(exchange.account.fills, ())
                authorized[0] = True
                quote = replace(first, available_at_ms=stamp + 4,
                                engine_at_ms=stamp + 4, sequence=3, update_id=3)
                normalized = NormalizedOrderBook(
                    symbol=Symbol(quote.symbol),
                    bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in quote.bids),
                    asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in quote.asks),
                    health=BookHealth.READY, received_at_ms=quote.available_at_ms,
                    available_depth=2, source_sequence=quote.sequence,
                    source_update_id=quote.update_id,
                    source_event_at_ms=quote.available_at_ms,
                    source_matching_engine_cts_ms=quote.engine_at_ms,
                )
                paper_match = match_limit_order(
                    normalized, side=OrderSide[side], limit_price=Price(limit),
                    remaining_quantity=Quantity(D("10")),
                )
                self.assertEqual(paper_match.filled_quantity.value, D("2"))
                self.assertEqual(paper_match.remaining_quantity.value, D("8"))
                fill = exchange.on_historical_book(quote)
                self.assertEqual(fill.quantity, paper_match.filled_quantity.value)
                self.assertEqual(fill.price, paper_match.vwap.value)
                self.assertEqual(exchange.pending.quantity, paper_match.remaining_quantity.value)
                self.assertEqual(exchange.active_protection.entry.quantity, D("2"))
                self.assertEqual(exchange._historical_entry_expiry, ("box-first", stamp + 10))
                self.assertEqual(exchange.events[-1].kind, "PARTIALLY_FILLED")
                # Repeated original quote and public prints cannot fill the remainder.
                self.assertIsNone(exchange.on_historical_book(quote))
                self.assertIsNone(exchange.on_historical_trade(replace(
                    print_through, trade_id="after-partial", event_ms=stamp + 5)))
                self.assertEqual(exchange.account.fills, (fill,))
                self.assertEqual(exchange.pending.quantity, D("8"))
                authorized[0] = False
                next_quote = replace(quote, available_at_ms=stamp + 6,
                                     engine_at_ms=stamp + 6, sequence=4, update_id=4)
                self.assertIsNone(exchange.on_historical_book(next_quote))
                authorized[0] = True
                next_quote = replace(next_quote, available_at_ms=stamp + 7,
                                     engine_at_ms=stamp + 7, sequence=5, update_id=5)
                second = exchange.on_historical_book(next_quote)
                self.assertEqual(second.quantity, D("2"))
                self.assertNotEqual(second.fill_id, fill.fill_id)
                self.assertEqual(exchange.active_protection.entry.quantity, D("4"))
                self.assertEqual(exchange.pending.quantity, D("6"))
                self.assertEqual(exchange._historical_entry_expiry, ("box-first", stamp + 10))
                self.assertIsNone(exchange.on_historical_book(next_quote))
                self.assertEqual(exchange.account.fills, (fill, second))
                with self.assertRaisesRegex(ValueError, "reconciled before expiry"):
                    exchange.on_historical_book(replace(
                        next_quote, available_at_ms=stamp + 11, engine_at_ms=stamp + 11,
                        sequence=6, update_id=6))
                self.assertEqual(exchange.pending.quantity, D("6"))

    def test_mixed_quote_owner_rejects_resting_trade_through_without_mutation(self):
        from robot_entry_flow_evidence import TakerPrint
        from research.simulator_v2.virtual_exchange import (
            LimitRequest, ProtectedLimitRequest,
        )
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState(
            "BTCUSDT", stamp, stamp, 1, 1,
            ((D("99"), D("3")),), ((D("101"), D("3")),),
        )
        exchange.on_historical_book(first)
        request = ProtectedLimitRequest(
            LimitRequest("mixed-resting", "BUY", D("1"), D("98")),
            D("95"), D("105"),
        )
        exchange.submit_protected_limit(request, submitted_at_ms=stamp + 1)
        next_book = BookState(
            "BTCUSDT", stamp + 2, stamp + 2, 2, 2,
            first.bids, first.asks,
        )
        print_through = TakerPrint(
            "BTCUSDT", "through", stamp + 2, "Sell", D("97"), D("1"),
        )
        before = exchange.events
        with self.assertRaisesRegex(ValueError, "passive entry chronology unproven"):
            exchange.on_historical_same_ms_inert_bucket(
                books=(next_book,), trades=(print_through,),
            )
        self.assertEqual(exchange.events, before)
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.pending, request.entry)
        self.assertEqual(exchange._l2_book, first)

    def _armed_wedge_quote(self, *, eligible=lambda _: True, side="SELL"):
        from research.simulator_v2.virtual_exchange import LimitRequest, ProtectedLimitRequest
        exchange = VirtualExchange(account=self.setup_exchange().account,
                                   execution_mode="HISTORICAL_L2")
        exchange.enable_account_quote_protection()
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("38")), (D("98"), D("200"))),
                          ((D("100"), D("38")), (D("102"), D("200"))))
        exchange.on_historical_book(first)
        request = ProtectedLimitRequest(
            LimitRequest("wedge-quote", side, D("179"),
                         D("99") if side == "SELL" else D("100")),
            D("105") if side == "SELL" else D("95"),
            D("90") if side == "SELL" else D("110"),
        )
        exchange.submit_protected_limit(request, submitted_at_ms=stamp + 1)
        exchange.arm_historical_wedge_quote_entry(
            request.entry.order_id, expires_at_ms=stamp + 10, quote_eligible=eligible)
        return exchange, first, stamp

    def test_wedge_quote_only_matches_new_book_partial_then_native_cancel(self):
        from dataclasses import replace
        from research.simulator_v2.virtual_exchange import TakerPrint
        for side in ("SELL", "BUY"):
            with self.subTest(side=side):
                exchange, first, stamp = self._armed_wedge_quote(side=side)
                self.assertEqual(exchange.account.fills, ())
                with self.assertRaises(ValueError):
                    exchange.match_historical_wedge_submission("wedge-quote")
                same = replace(first, available_at_ms=stamp + 1, engine_at_ms=stamp + 1,
                               update_id=2, sequence=2)
                self.assertIsNone(exchange.on_historical_book(same))
                through = TakerPrint("BTCUSDT", "through", stamp + 2,
                                     "Buy" if side == "SELL" else "Sell",
                                     D("100") if side == "SELL" else D("99"), D("1000"))
                self.assertIsNone(exchange.on_historical_trade(through))
                self.assertEqual(exchange.account.fills, ())
                book = replace(first, available_at_ms=stamp + 3, engine_at_ms=stamp + 3,
                               update_id=3, sequence=3)
                fill = exchange.on_historical_book(book)
                self.assertEqual(fill.virtual_time_ms, stamp + 3)
                self.assertEqual(fill.quantity, D("38"))
                self.assertEqual(fill.price, D("99") if side == "SELL" else D("100"))
                self.assertEqual(exchange.pending.quantity, D("141"))
                self.assertEqual(exchange.active_protection.entry.quantity, D("38"))
                self.assertEqual(exchange._l2_book, book)
                residual = exchange.native_l2_residual_for_book(book)
                self.assertEqual(residual[side], ((D("98") if side == "SELL" else D("102"), D("200")),))
                exchange.cancel_historical_wedge_remainder("wedge-quote", cancelled_at_ms=stamp + 3)
                self.assertIsNone(exchange.pending)
                self.assertEqual([e.kind for e in exchange.events],
                                 ["SUBMITTED", "PARTIALLY_FILLED", "CANCELLED"])

    def test_wedge_quote_only_owner_refusal_no_liquidity_and_original_expiry(self):
        from dataclasses import replace
        approved = [False]
        exchange, first, stamp = self._armed_wedge_quote(eligible=lambda _: approved[0])
        def quote(at, uid, **kwargs):
            return replace(first, available_at_ms=at, engine_at_ms=at,
                           update_id=uid, sequence=uid, **kwargs)
        self.assertIsNone(exchange.on_historical_book(quote(stamp + 2, 2)))
        approved[0] = True
        self.assertIsNone(exchange.on_historical_book(quote(
            stamp + 10, 3, bids=((D("98"), D("200")),))))
        self.assertIsNotNone(exchange.pending)
        self.assertIsNone(exchange.on_historical_book(quote(stamp + 11, 4)))
        self.assertIsNone(exchange.pending)
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED", "CANCELLED"])

    def test_wedge_quote_only_mixed_bucket_full_fill_at_deadline(self):
        from dataclasses import replace
        from research.simulator_v2.virtual_exchange import TakerPrint
        exchange, first, stamp = self._armed_wedge_quote()
        at = stamp + 10
        book = replace(first, available_at_ms=at, engine_at_ms=at,
                       update_id=2, sequence=2, bids=((D("99"), D("179")),))
        trade = TakerPrint("BTCUSDT", "mixed", at, "Buy", D("100"), D("1000"))
        exchange.on_historical_same_ms_inert_bucket(books=(book,), trades=(trade,))
        self.assertIsNone(exchange.pending)
        self.assertEqual(len(exchange.account.fills), 1)
        self.assertEqual(exchange.account.fills[0].quantity, D("179"))
        self.assertEqual(exchange.account.fills[0].virtual_time_ms, at)
        self.assertEqual(exchange.native_l2_residual_for_book(book)["SELL"], ())
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED", "FILLED"])

    def test_historical_wedge_partial_submission_and_cancel(self):
        from research.simulator_v2.virtual_exchange import (
            LimitRequest, ProtectedLimitRequest,
        )
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            taker_fee_rate=D("0.001"), execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        exchange.on_historical_book(BookState(
            "BTCUSDT", stamp, stamp, 1, 1,
            ((D("99"), D("38")), (D("98"), D("200"))),
            ((D("100"), D("38")), (D("102"), D("200"))),
        ))
        request = ProtectedLimitRequest(
            LimitRequest(order_id="wedge_partial_001", side="SELL",
                         quantity=D("179"), limit_price=D("99")),
            D("105"), D("90"),
        )
        exchange.submit_protected_limit(request, submitted_at_ms=stamp + 1)
        fill, event = exchange.match_historical_wedge_submission(
            request.entry.order_id)
        self.assertEqual(fill.quantity, D("38"))
        self.assertEqual(fill.price, D("99"))
        self.assertEqual(event.kind, "PARTIALLY_FILLED")
        self.assertEqual(exchange._pending[0].quantity, D("141"))
        self.assertEqual(exchange._active_protection.entry.quantity, D("38"))
        self.assertEqual(exchange._l2_book.bids, ((D("98"), D("200")),))
        exchange.cancel_historical_wedge_remainder(
            request.entry.order_id, cancelled_at_ms=stamp + 1)
        self.assertIsNone(exchange.pending)
        self.assertIsNone(exchange._pending_protection)
        self.assertEqual(exchange._active_protection.entry.quantity, D("38"))
        self.assertEqual(exchange.account.fills, (fill,))
        self.assertEqual([e.kind for e in exchange.events],
                         ["SUBMITTED", "PARTIALLY_FILLED", "CANCELLED"])

    def test_historical_wedge_unfilled_expiry_across_minute(self):
        from research.simulator_v2.virtual_exchange import (
            LimitRequest, ProtectedLimitRequest,
        )
        exchange = VirtualExchange(
            account=self.setup_exchange().account,
            execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = 2 * MINUTE_MS - 10
        bids, asks = ((D("99"), D("38")),), ((D("100"), D("38")),)
        exchange.on_historical_book(BookState(
            "BTCUSDT", stamp, stamp, 1, 1, bids, asks))
        request = ProtectedLimitRequest(
            LimitRequest(order_id="wedge_unfilled", side="BUY",
                         quantity=D("1"), limit_price=D("98")),
            D("95"), D("105"),
        )
        exchange.submit_protected_limit(request, submitted_at_ms=stamp + 1)
        self.assertIsNone(exchange.match_historical_wedge_submission(
            request.entry.order_id))
        expiry = stamp + 5000
        exchange.set_historical_entry_expiry(request.entry.order_id, expires_at_ms=expiry)
        exchange.on_closed_minute(bar(1))
        self.assertIsNotNone(exchange.pending)
        for seq, at in ((2, expiry), (3, expiry + 1)):
            self.assertIsNone(exchange.on_historical_book(BookState(
                "BTCUSDT", at, at, seq, seq, bids, asks)))
            if at == expiry:
                self.assertIsNotNone(exchange.pending)
        self.assertIsNone(exchange.pending)
        self.assertIsNone(exchange._pending_protection)
        self.assertIsNone(exchange._active_protection)
        self.assertFalse(exchange.account.fills)
        self.assertEqual([e.kind for e in exchange.events],
                         ["SUBMITTED", "CANCELLED"])

    def test_historical_residual_depth_rejects_reuse(self):
        levels = ((D("100"), D("1")), (D("102"), D("3")))
        consumed = ((D("100"), D("1")), (D("102"), D("1")))
        residual = VirtualExchange._l2_remaining_levels(levels, consumed)
        self.assertEqual(residual, ((D("102"), D("2")),))
        for invalid in (
            ((D("100"), D("1")),),
            ((D("102"), D("3")),),
            ((D("102"), D("1")), (D("102"), D("2"))),
            ((D("102"), D("0")),),
        ):
            with self.assertRaises(ValueError):
                VirtualExchange._l2_remaining_levels(residual, invalid)
        self.assertEqual(VirtualExchange._l2_remaining_levels(
            residual, ((D("102"), D("2")),)), ())
        self.assertEqual(levels, ((D("100"), D("1")), (D("102"), D("3"))))

    def test_native_book_records_residual_after_multiple_orders(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("3")),))
        exchange.on_historical_book(first)
        exchange.submit_robot_market(
            MarketRequest("native-depth-a", "BUY", D("1")), submitted_at_ms=stamp)
        exchange.submit_robot_market(
            MarketRequest("native-depth-b", "BUY", D("1")), submitted_at_ms=stamp)
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 2)
        original, residual = exchange._native_l2_residual
        self.assertEqual(original, current)
        self.assertEqual(residual["BUY"], ((D("101"), D("1")),))
        self.assertEqual(residual["SELL"], first.bids)
        self.assertEqual(current.asks, ((D("101"), D("3")),))
        self.assertEqual(exchange.native_l2_residual_for_book(current), residual)
        self.assertEqual(
            exchange.preview_native_residual_protection(
                book=current, side="SELL", quantity=D("2"),
            ), D("99"),
        )
        with self.assertRaisesRegex(ValueError, "exactly reduce"):
            exchange.preview_native_residual_protection(
                book=current, side="BUY", quantity=D("2"),
            )
        with self.assertRaisesRegex(ValueError, "not current book"):
            exchange.native_l2_residual_for_book(first)
        with self.assertRaisesRegex(ValueError, "not current book"):
            exchange.native_l2_residual_for_book(BookState(
                "BTCUSDT", stamp + 2, stamp + 2, 3, 3,
                first.bids, first.asks,
            ))

    def test_explicit_native_market_cancel_unblocks_same_book_protection(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("1")),))
        exchange.on_historical_book(first)
        for identity in ("native-filled", "native-unfilled"):
            exchange.submit_robot_market(
                MarketRequest(identity, "BUY", D("1")), submitted_at_ms=stamp,
            )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 1)
        self.assertEqual(tuple(item.order_id for item in exchange.robot_markets),
                         ("native-unfilled",))
        with self.assertRaisesRegex(ValueError, "reconciled orders"):
            exchange.execute_account_protection_close(
                order_id="protected-close", exec_id="protected-exec",
                side="SELL", quantity=D("1"), book=current,
            )
        # An order ID is not sufficient proof: immutable intent and exact
        # delivered book identity must both match before retiring the order.
        before_cancel = exchange.events
        for wrong_request, wrong_book in (
            (MarketRequest("native-unfilled", "BUY", D("2")), current),
            (MarketRequest("native-unfilled", "SELL", D("1")), current),
            (MarketRequest("native-unfilled", "BUY", D("1")), first),
        ):
            with self.assertRaisesRegex(ValueError, "exact current L2 evidence"):
                exchange.reconcile_cancelled_robot_market(
                    wrong_request, cancelled_at_ms=stamp + 1, book=wrong_book,
                )
            self.assertEqual(exchange.events, before_cancel)
            self.assertEqual(tuple(item.order_id for item in exchange.robot_markets),
                             ("native-unfilled",))
        exchange.reconcile_cancelled_robot_market(
            MarketRequest("native-unfilled", "BUY", D("1")),
            cancelled_at_ms=stamp + 1, book=current,
        )
        self.assertEqual(exchange.robot_markets, ())
        self.assertEqual(exchange.events[-1].kind, "CANCELLED")
        self.assertEqual(exchange.events[-1].order_id, "native-unfilled")
        with self.assertRaisesRegex(ValueError, "exact current L2 evidence"):
            exchange.reconcile_cancelled_robot_market(
                MarketRequest("native-unfilled", "BUY", D("1")),
            cancelled_at_ms=stamp + 1, book=current,
            )
        close = exchange.execute_account_protection_close(
            order_id="protected-close", exec_id="protected-exec",
            side="SELL", quantity=D("1"), book=current,
        )
        self.assertEqual(close.quantity, D("1"))
        self.assertEqual(len(exchange.account.fills), 2)

    def test_native_market_cancel_requires_exact_delivered_book_cut(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("3")),))
        exchange.on_historical_book(first)
        exchange.submit_robot_market(
            MarketRequest("pending-native-market", "BUY", D("1")),
            submitted_at_ms=stamp,
        )
        before = exchange.events
        with self.assertRaisesRegex(ValueError, "exact current L2 evidence"):
            exchange.reconcile_cancelled_robot_market(
                MarketRequest("pending-native-market", "BUY", D("1")),
                cancelled_at_ms=stamp, book=first,
            )
        self.assertEqual(exchange.events, before)
        self.assertEqual(len(exchange.robot_markets), 1)
        with self.assertRaisesRegex(ValueError, "exact current L2 evidence"):
            exchange.reconcile_cancelled_robot_market(
                MarketRequest("foreign-market", "BUY", D("1")),
                cancelled_at_ms=stamp + 1, book=first,
            )
        # A book with insufficient original depth leaves MARKET pending.
        next_book = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                              first.bids, ((D("101"), D("0.5")),))
        with self.assertRaisesRegex(ValueError, "does not prove sufficient executable depth"):
            exchange.on_historical_book(next_book)
        self.assertEqual(len(exchange.account.fills), 0)
        self.assertEqual(len(exchange.robot_markets), 1)

    def test_quote_owner_rejects_competing_native_stop_without_mutation(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("3")),))
        exchange.on_historical_book(first)
        before_events = exchange.events
        with self.assertRaisesRegex(ValueError, "second native STOP owner"):
            exchange.synchronize_robot_stop(
                RobotStopRequest("competing-stop", "LONG", D("98")),
                synchronized_at_ms=stamp,
            )
        self.assertIsNone(exchange.robot_stop)
        self.assertEqual(exchange.events, before_events)
        self.assertEqual(exchange.account.fills, ())

    def test_same_book_quote_close_uses_native_residual_and_is_idempotent(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("3")),))
        exchange.on_historical_book(first)
        exchange.submit_robot_market(
            MarketRequest("native-quote-entry", "BUY", D("1")),
            submitted_at_ms=stamp,
        )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 1)
        self.assertIsNone(exchange.pending)
        close = exchange.execute_account_protection_close(
            order_id="quote-close-1", exec_id="quote-exec-1",
            side="SELL", quantity=D("1"), book=current,
        )
        self.assertEqual(close.price, D("99"))
        self.assertEqual(exchange._l2_book.bids, ((D("99"), D("2")),))
        self.assertEqual(exchange._l2_book.asks, ((D("101"), D("2")),))
        self.assertEqual(len(exchange.account.fills), 2)
        self.assertIs(exchange.execute_account_protection_close(
            order_id="quote-close-1", exec_id="quote-exec-1",
            side="SELL", quantity=D("1"), book=current,
        ), close)
        self.assertEqual(len(exchange.account.fills), 2)
        with self.assertRaisesRegex(ValueError, "not current book"):
            exchange.native_l2_residual_for_book(current)

    def test_same_book_quote_close_refuses_unreconciled_native_order(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        exchange.enable_account_quote_protection()
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("1")),))
        exchange.on_historical_book(first)
        for suffix in ("a", "b"):
            exchange.submit_robot_market(
                MarketRequest("native-quote-" + suffix, "BUY", D("1")),
                submitted_at_ms=stamp,
            )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 1)
        self.assertIsNotNone(exchange.pending)
        with self.assertRaisesRegex(ValueError, "reconciled orders"):
            exchange.execute_account_protection_close(
                order_id="quote-close-2", exec_id="quote-exec-2",
                side="SELL", quantity=D("1"), book=current,
            )
        self.assertEqual(len(exchange.account.fills), 1)

    def test_native_book_does_not_reuse_exhausted_depth(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("2")),))
        exchange.on_historical_book(first)
        for suffix in ("a", "b", "c"):
            exchange.submit_robot_market(
                MarketRequest("native-exhaust-" + suffix, "BUY", D("1")),
                submitted_at_ms=stamp,
            )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 2)
        self.assertEqual(
            exchange.native_l2_residual_for_book(current)["BUY"], (),
        )
        self.assertIn("native-exhaust-c", exchange._robot_markets)

    def test_native_book_sell_depth_exhaustion_preserves_pending_order(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("2")),), ((D("101"), D("3")),))
        exchange.on_historical_book(first)
        for suffix in ("a", "b", "c"):
            exchange.submit_robot_market(
                MarketRequest("native-sell-exhaust-" + suffix, "SELL", D("1")),
                submitted_at_ms=stamp,
            )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 2)
        self.assertEqual(
            exchange.native_l2_residual_for_book(current)["SELL"], (),
        )
        self.assertEqual(
            exchange.native_l2_residual_for_book(current)["BUY"], first.asks,
        )
        self.assertIn("native-sell-exhaust-c", exchange._robot_markets)
        self.assertEqual(
            exchange.preview_native_residual_protection(
                book=current, side="BUY", quantity=D("2"),
            ), D("101"),
        )

    def test_native_residual_protection_refuses_exhausted_side(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("1")),), ((D("101"), D("2")),))
        exchange.on_historical_book(first)
        exchange.submit_robot_market(
            MarketRequest("native-exhausted-long", "BUY", D("2")),
            submitted_at_ms=stamp,
        )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        self.assertEqual(len(exchange.account.fills), 1)
        self.assertIsNone(exchange.preview_native_residual_protection(
            book=current, side="SELL", quantity=D("2"),
        ))
        self.assertEqual(len(exchange.account.fills), 1)

    def test_native_residual_preview_is_read_only_and_rejects_stale_book(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        first = BookState("BTCUSDT", stamp, stamp, 1, 1,
                          ((D("99"), D("3")),), ((D("101"), D("2")),))
        exchange.on_historical_book(first)
        exchange.submit_robot_market(
            MarketRequest("native-preview-long", "BUY", D("1")),
            submitted_at_ms=stamp,
        )
        current = BookState("BTCUSDT", stamp + 1, stamp + 1, 2, 2,
                            first.bids, first.asks)
        exchange.on_historical_book(current)
        before_fills = tuple(exchange.account.fills)
        before_depth = exchange.native_l2_residual_for_book(current)
        for _ in range(2):
            self.assertEqual(exchange.preview_native_residual_protection(
                book=current, side="SELL", quantity=D("1"),
            ), D("99"))
        self.assertEqual(tuple(exchange.account.fills), before_fills)
        self.assertEqual(exchange.native_l2_residual_for_book(current), before_depth)
        next_book = BookState("BTCUSDT", stamp + 2, stamp + 2, 3, 3,
                              first.bids, first.asks)
        exchange.on_historical_book(next_book)
        with self.assertRaisesRegex(ValueError, "not current book"):
            exchange.preview_native_residual_protection(
                book=current, side="SELL", quantity=D("1"),
            )

    def test_historical_market_protection_preview_both_sides(self):
        for side, stop, take in (("BUY", "98", "103"), ("SELL", "103", "98")):
            with self.subTest(side=side):
                exchange = VirtualExchange(
                    account=self.setup_exchange().account,
                    execution_mode="HISTORICAL_L2",
                )
                exchange.on_closed_minute(bar(0))
                stamp = MINUTE_MS + 10
                book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                                 ((D("99"), D("2")),), ((D("101"), D("2")),))
                exchange.on_historical_book(book)
                order = MarketRequest("protected-preview", side, D("1"))
                exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
                later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                                  book.bids, book.asks)
                for identity, sl, tp in (
                    ("wrong-id", stop, take),
                    (order.order_id, "100", take),
                    (order.order_id, stop, "100"),
                    (order.order_id, "NaN", take),
                ):
                    with self.assertRaises(ValueError):
                        exchange.preview_protected_historical_robot_market(
                            later, order_id=identity, stop_price=D(sl), take_price=D(tp))
                fill = exchange.preview_protected_historical_robot_market(
                    later, order_id=order.order_id, stop_price=D(stop), take_price=D(take))
                self.assertEqual(fill.price, D("101" if side == "BUY" else "99"))
                self.assertEqual(exchange.account.fills, ())
                self.assertEqual(exchange.robot_markets, (order,))
                self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED"])

    def test_historical_market_execution_commits_bracket_and_residual(self):
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),),
                         ((D("100"), D("1")), (D("102"), D("3"))))
        exchange.on_historical_book(book)
        order = MarketRequest("protected-execution", "BUY", D("2"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        with self.assertRaises(ValueError):
            exchange.execute_protected_historical_robot_market(
                later, order_id=order.order_id, stop_price=D("100"), take_price=D("105"))
        self.assertEqual(exchange.account.fills, ())
        self.assertEqual(exchange.robot_markets, (order,))
        fill = exchange.execute_protected_historical_robot_market(
            later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        self.assertEqual(fill.price, D("101"))
        self.assertEqual(exchange.account.fills, (fill,))
        self.assertEqual(exchange.robot_markets, ())
        self.assertEqual(exchange._active_protection.stop_price, D("98"))
        self.assertEqual(exchange._active_protection.take_price, D("105"))
        self.assertEqual(exchange._l2_book.asks, ((D("102"), D("2")),))
        self.assertEqual([e.kind for e in exchange.events], ["SUBMITTED", "FILLED"])
        with self.assertRaises(ValueError):
            exchange.execute_protected_historical_robot_market(
                later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        self.assertEqual(exchange.account.fills, (fill,))

    def test_historical_market_take_closes_position(self):
        from robot_entry_flow_evidence import TakerPrint
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),), ((D("100"), D("3")),))
        exchange.on_historical_book(book)
        order = MarketRequest("market-take", "BUY", D("1"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        entry = exchange.execute_protected_historical_robot_market(
            later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        exit_fill = exchange.on_historical_trade(TakerPrint(
            "BTCUSDT", "take-print", stamp + 3, "Buy", D("106"), D("2")))
        self.assertIsNotNone(exit_fill)
        self.assertEqual(exit_fill.price, D("105"))
        self.assertEqual(exit_fill.side, "SELL")
        self.assertEqual(exchange.account.fills, (entry, exit_fill))
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 3, mark_price=D("106")).position_quantity, D("0"))
        self.assertIsNone(exchange._active_protection)
        evidence = exchange.last_historical_take_settlement
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.receipt, exit_fill)
        self.assertEqual(evidence.entry_order_id, order.order_id)
        self.assertEqual(evidence.trigger_at_ms, stamp + 3)
        self.assertEqual(evidence.trigger_price, D("106"))
        self.assertEqual(evidence.take_price, D("105"))
        self.assertEqual(evidence.book, exchange._l2_book)
        self.assertEqual([e.kind for e in exchange.events],
                         ["SUBMITTED", "FILLED", "TAKE_FILLED"])

    def test_historical_market_stop_closes_on_later_book(self):
        from robot_entry_flow_evidence import TakerPrint
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),), ((D("100"), D("3")),))
        exchange.on_historical_book(book)
        order = MarketRequest("market-stop", "BUY", D("1"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        entry = exchange.execute_protected_historical_robot_market(
            later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        self.assertIsNone(exchange.on_historical_trade(TakerPrint(
            "BTCUSDT", "stop-print", stamp + 3, "Sell", D("97"), D("2"))))
        self.assertEqual(exchange.account.fills, (entry,))
        self.assertIsNone(exchange.last_historical_stop_settlement)
        settlement_book = BookState(
            "BTCUSDT", stamp + 4, stamp + 4, 3, 3,
            ((D("96"), D("3")),), ((D("97"), D("3")),))
        exit_fill = exchange.on_historical_book(settlement_book)
        evidence = exchange.last_historical_stop_settlement
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.receipt, exit_fill)
        self.assertEqual(evidence.entry_order_id, order.order_id)
        self.assertEqual(evidence.trigger_at_ms, stamp + 3)
        self.assertEqual(evidence.worst_print, D("97"))
        self.assertEqual(evidence.stop_price, D("98"))
        self.assertEqual(evidence.book, settlement_book)
        self.assertIsNotNone(exit_fill)
        self.assertEqual(exit_fill.price, D("96"))
        self.assertEqual(exchange.account.fills, (entry, exit_fill))
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 4, mark_price=D("96")).position_quantity, D("0"))
        self.assertIsNone(exchange._active_protection)
        self.assertIsNone(exchange._l2_pending_stop)
        self.assertEqual(exchange.events[-1].kind, "STOP_FILLED")

    def test_historical_market_stop_survives_settlement_delay(self):
        from robot_entry_flow_evidence import TakerPrint
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),), ((D("100"), D("3")),))
        exchange.on_historical_book(book)
        order = MarketRequest("market-stop", "BUY", D("1"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        entry = exchange.execute_protected_historical_robot_market(
            later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        self.assertIsNone(exchange.on_historical_trade(TakerPrint(
            "BTCUSDT", "stop-print", stamp + 3, "Sell", D("97"), D("2"))))
        self.assertEqual(exchange.account.fills, (entry,))
        self.assertIsNone(exchange.last_historical_stop_settlement)
        settlement_book = BookState(
            "BTCUSDT", stamp + 1004, stamp + 1004, 3, 3,
            ((D("96"), D("3")),), ((D("97"), D("3")),))
        exit_fill = exchange.on_historical_book(settlement_book)
        evidence = exchange.last_historical_stop_settlement
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.receipt, exit_fill)
        self.assertEqual(evidence.entry_order_id, order.order_id)
        self.assertEqual(evidence.trigger_at_ms, stamp + 3)
        self.assertEqual(evidence.worst_print, D("97"))
        self.assertEqual(evidence.stop_price, D("98"))
        self.assertEqual(evidence.book, settlement_book)
        self.assertIsNotNone(exit_fill)
        self.assertEqual(exit_fill.price, D("96"))
        self.assertEqual(exchange.account.fills, (entry, exit_fill))
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 1004, mark_price=D("96")).position_quantity, D("0"))
        self.assertIsNone(exchange._active_protection)
        self.assertIsNone(exchange._l2_pending_stop)
        self.assertEqual(exchange.events[-1].kind, "STOP_FILLED")

    def test_historical_market_stop_waits_for_sufficient_depth(self):
        from robot_entry_flow_evidence import TakerPrint
        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10
        book = BookState("BTCUSDT", stamp, stamp, 1, 1,
                         ((D("99"), D("3")),), ((D("100"), D("3")),))
        exchange.on_historical_book(book)
        order = MarketRequest("market-stop", "BUY", D("1"))
        exchange.submit_robot_market(order, submitted_at_ms=stamp + 1)
        later = BookState("BTCUSDT", stamp + 2, stamp + 2, 2, 2,
                          book.bids, book.asks)
        entry = exchange.execute_protected_historical_robot_market(
            later, order_id=order.order_id, stop_price=D("98"), take_price=D("105"))
        self.assertIsNone(exchange.on_historical_trade(TakerPrint(
            "BTCUSDT", "stop-print", stamp + 3, "Sell", D("97"), D("2"))))
        self.assertEqual(exchange.account.fills, (entry,))
        self.assertIsNone(exchange.last_historical_stop_settlement)
        shallow_book = BookState(
            "BTCUSDT", stamp + 500, stamp + 500, 3, 3,
            ((D("96"), D("0.5")),), ((D("97"), D("3")),))
        self.assertIsNone(exchange.on_historical_book(shallow_book))
        self.assertEqual(exchange.account.fills, (entry,))
        self.assertIsNone(exchange.last_historical_stop_settlement)
        self.assertTrue(exchange.l2_stop_pending)
        settlement_book = BookState(
            "BTCUSDT", stamp + 1004, stamp + 1004, 4, 4,
            ((D("96"), D("3")),), ((D("97"), D("3")),))
        exit_fill = exchange.on_historical_book(settlement_book)
        evidence = exchange.last_historical_stop_settlement
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.receipt, exit_fill)
        self.assertEqual(evidence.entry_order_id, order.order_id)
        self.assertEqual(evidence.trigger_at_ms, stamp + 3)
        self.assertEqual(evidence.worst_print, D("97"))
        self.assertEqual(evidence.stop_price, D("98"))
        self.assertEqual(evidence.book, settlement_book)
        self.assertIsNotNone(exit_fill)
        self.assertEqual(exit_fill.price, D("96"))
        self.assertEqual(exchange.account.fills, (entry, exit_fill))
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 1004, mark_price=D("96")).position_quantity, D("0"))
        self.assertIsNone(exchange._active_protection)
        self.assertIsNone(exchange._l2_pending_stop)
        self.assertEqual(exchange.events[-1].kind, "STOP_FILLED")

    def test_native_l2_stop_waits_and_clears_linked_orders(self):
        from robot_entry_flow_evidence import TakerPrint
        from research.simulator_v2.virtual_exchange import LimitRequest, RobotLimitRequest

        exchange = VirtualExchange(
            account=self.setup_exchange().account, execution_mode="HISTORICAL_L2",
        )
        exchange.on_closed_minute(bar(0))
        stamp = MINUTE_MS + 10

        def book(offset, sequence, bid, ask, depth="3"):
            return BookState("BTCUSDT", stamp + offset, stamp + offset,
                             sequence, sequence,
                             ((D(bid), D(depth)),), ((D(ask), D("3")),))

        exchange.on_historical_book(book(0, 1, "99", "100"))
        exchange.submit_robot_market(
            MarketRequest("native-entry", "BUY", D("1")), submitted_at_ms=stamp)
        entry = exchange.on_historical_book(book(1, 2, "99", "100"))
        self.assertIsNotNone(entry)
        linked = (
            RobotLimitRequest(LimitRequest("resting-entry", "BUY", D("1"), D("95")), False),
            RobotLimitRequest(LimitRequest("resting-take", "SELL", D("1"), D("105")), True),
        )
        exchange.synchronize_robot_limits(linked, synchronized_at_ms=stamp + 1)
        exchange.synchronize_robot_stop(
            RobotStopRequest("native-stop", "LONG", D("98")),
            synchronized_at_ms=stamp + 1)
        self.assertIsNone(exchange.on_historical_trade(TakerPrint(
            "BTCUSDT", "native-trigger", stamp + 2, "Sell", D("97"), D("2"))))
        self.assertIsNone(exchange.on_historical_book(book(500, 3, "96", "97", "0.5")))
        self.assertTrue(exchange.l2_stop_pending)
        self.assertEqual(exchange.account.fills, (entry,))
        self.assertEqual(exchange.robot_limits, linked)
        exit_fill = exchange.on_historical_book(book(1004, 4, "94", "95"))
        self.assertIsNotNone(exit_fill)
        self.assertEqual(exit_fill.quantity, D("1"))
        self.assertEqual(exchange.last_historical_stop_settlement.trigger_at_ms, stamp + 2)
        self.assertFalse(exchange.l2_stop_pending)
        self.assertEqual(exchange.robot_limits, ())
        self.assertIsNone(exchange.robot_stop)
        exchange.on_historical_book(book(1005, 5, "105", "106"))
        exchange.on_historical_book(book(1006, 6, "94", "95"))
        self.assertEqual(exchange.account.fills, (entry, exit_fill))
        self.assertEqual(exchange.account.snapshot(
            as_of_ms=stamp + 1006, mark_price=D("94")).position_quantity, D("0"))

    def test_native_robot_markets_fill_one_per_minute_and_stop_has_priority(self):
        exchange = self.setup_exchange(initial=D("10000"), fee=D("0.001"))
        exchange.on_closed_minute(bar(0))
        first = MarketRequest("robot-market-1", "BUY", D("1"))
        second = MarketRequest("robot-market-2", "BUY", D("1"))
        exchange.submit_robot_market(first, submitted_at_ms=MINUTE_MS)
        exchange.submit_robot_market(second, submitted_at_ms=MINUTE_MS)

        exchange.on_closed_minute(bar(
            1, opening="100", highest="104", lowest="99", closing="101",
        ))
        self.assertEqual([fill.fill_id for fill in exchange.last_minute_fills], [
            "robot-market-1_fill",
        ])
        self.assertEqual(exchange.robot_markets, (second,))
        exchange.synchronize_robot_stop(
            RobotStopRequest("robot-stop-1", "LONG", D("95")),
            synchronized_at_ms=2 * MINUTE_MS,
        )

        exchange.on_closed_minute(bar(
            2, opening="94", highest="96", lowest="90", closing="93",
        ))
        self.assertEqual([fill.fill_id for fill in exchange.last_minute_fills], [
            "robot-stop-1_fill",
        ])
        self.assertEqual(exchange.robot_markets, ())
        self.assertIsNone(exchange.robot_stop)
        snapshot = exchange.account.snapshot(as_of_ms=3 * MINUTE_MS, mark_price=D("94"))
        self.assertEqual(snapshot.position_quantity, D("0"))
        self.assertEqual(
            [(event.order_id, event.kind) for event in exchange.events],
            [
                ("robot-market-1", "SUBMITTED"),
                ("robot-market-2", "SUBMITTED"),
                ("robot-market-1", "FILLED"),
                ("robot-stop-1", "STOP_FILLED"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
