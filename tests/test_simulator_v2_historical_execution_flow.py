from contextlib import redirect_stderr
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research.simulator_v2.causal_timeline import MarketEvent
from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay


class _Exchange:
    execution_mode = "HISTORICAL_L2"
    account_quote_protection_enabled = False

    def __init__(self, calls):
        self.calls = calls
        self.events = ()

    def on_historical_same_ms_inert_bucket(self, *, books, trades):
        self.calls.append(("VENUE", books, trades))

    def on_historical_book(self, book):
        self.calls.append(("BOOK", book))

    def on_historical_trade_batch(self, trades):
        self.calls.append(("TRADE", trades))


class _Driver:
    def __init__(self, ingress, calls):
        self.ingress = ingress
        self.calls = calls
        self.rest = SimpleNamespace(observe=lambda event: None)

    def ingest(self, event):
        self.ingress.publish(event)
        self.calls.append(("INGEST", event.channel))

    def decide(self):
        now = self.ingress.clock_ms()
        self.calls.append(("DECIDE", now))
        return {"decision_ms": now}

    def close(self):
        self.calls.append(("CLOSE",))


class HistoricalExecutionFlowTests(unittest.TestCase):
    def test_complete_millisecond_bucket_reaches_venue_before_decision_cut(self):
        calls = []
        exchange = _Exchange(calls)
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_events = lambda fills, events: calls.append(
            ("RECEIPTS", fills, events)
        )
        observation = SimpleNamespace(symbol="BTCUSDT")
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        trade = MarketEvent(10000, "TRADE", {
            "timestamp": "1.000", "symbol": "BTCUSDT",
            "trdMatchID": "trade-1", "price": "100",
            "size": "1", "side": "Buy",
        })
        replay = HistoricalExecutionFlowReplay((book, trade), end_ms=2000)
        replay.begin(robot, observation)
        replay.advance_before(2001)
        replay.close()

        self.assertEqual(calls[0:2], [("INGEST", "L2"), ("INGEST", "TRADE")])
        self.assertEqual(calls[2][0], "VENUE")
        self.assertEqual(calls[2][1][0].available_at_ms, 1000)
        self.assertEqual(calls[2][2][0].event_ms, 1000)
        self.assertEqual(calls[3], ("DECIDE", 1001))
        self.assertEqual(replay.decisions, [{"decision_ms": 1001}])
        self.assertEqual(replay.processed, 2)

    def test_performance_is_opt_in_and_does_not_change_delivery(self):
        def run(enabled):
            calls = []
            exchange = _Exchange(calls)
            robot = SimpleNamespace(
                current_candidate_id="candidate",
                virtual_clock_ms=lambda: 1000,
                session=SimpleNamespace(exchange=exchange, account=SimpleNamespace(
                    symbol="BTCUSDT", fills=())),
            )
            robot.create_passive_flow_driver = (
                lambda ingress, *, history=None: _Driver(ingress, calls))
            robot.after_historical_events = lambda fills, events: None
            book = MarketEvent(10000, "L2", {
                "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
                "ts": 1000, "cts": 999,
                "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                         "b": [["99", "2"]], "a": [["100", "2"]]},
            })
            output = StringIO()
            with patch.dict("os.environ", {"REPLAY_PERFORMANCE": enabled}), redirect_stderr(output):
                replay = HistoricalExecutionFlowReplay((book,), end_ms=2000)
                replay.begin(robot, SimpleNamespace(symbol="BTCUSDT"))
                replay.advance_before(1001)
                replay.advance_wait_before(1500)
                replay.close()
                final_output = output.getvalue()
                replay.close()
                self.assertEqual(output.getvalue(), final_output)
            return [call[0] for call in calls], replay.decisions, replay.processed, output.getvalue()

        off = run("0")
        on = run("1")
        self.assertEqual(off[:3], on[:3])
        self.assertEqual(on[:3], (["INGEST", "BOOK", "DECIDE", "CLOSE"],
                                  [{"decision_ms": 1001}], 1))
        self.assertEqual(off[3], "")
        self.assertTrue(on[3].splitlines()[-1].startswith("[REPLAY L2]"))
        self.assertIn("progress=50.00%", on[3].splitlines()[-1])

    def test_opt_in_discards_decision_payload_but_counts_decisions(self):
        calls = []
        exchange = _Exchange(calls)
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_events = lambda fills, events: None
        observation = SimpleNamespace(symbol="BTCUSDT")
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        replay = HistoricalExecutionFlowReplay(
            (book,), end_ms=2000, retain_decisions=False,
        )
        replay(robot, observation)
        self.assertEqual(replay.decisions, [])
        self.assertEqual(replay.decision_count, 1)
        self.assertEqual(replay.processed, 1)
        self.assertIn(("CLOSE",), calls)

    def test_quote_owner_receives_book_before_decision_cut(self):
        calls = []
        exchange = _Exchange(calls)
        exchange.account_quote_protection_enabled = True
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda book, *, source_generation, fills, events:
            calls.append(("OWNER", book, source_generation, fills, events))
        )
        observation = SimpleNamespace(symbol="BTCUSDT")
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        replay = HistoricalExecutionFlowReplay((book,), end_ms=2000)
        replay.begin(robot, observation)
        replay.advance_before(2001)
        replay.close()
        self.assertEqual([call[0] for call in calls],
                         ["INGEST", "BOOK", "OWNER", "DECIDE", "CLOSE"])
        self.assertEqual(calls[2][1], calls[1][1])
        self.assertEqual(calls[2][3:], ((), ()))

    def test_quote_owner_preserves_fractional_print_after_original_quote(self):
        calls = []
        exchange = _Exchange(calls)
        exchange.account_quote_protection_enabled = True
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda *args, **kwargs: calls.append(("OWNER",))
        )
        observation = SimpleNamespace(symbol="BTCUSDT")
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        trade = MarketEvent(10001, "TRADE", {
            "timestamp": "1.0001", "symbol": "BTCUSDT",
            "trdMatchID": "trade-1", "price": "100",
            "size": "1", "side": "Buy",
        })
        replay = HistoricalExecutionFlowReplay((book, trade), end_ms=2000)
        replay.begin(robot, observation)
        robot.after_historical_book_with_protection = (
            lambda *args, **kwargs: calls.append(("OWNER", replay._ingress.clock_ms()))
        )
        replay.advance_before(2001)
        replay.close()
        self.assertEqual([call[0] for call in calls],
                         ["INGEST", "VENUE", "OWNER", "INGEST", "DECIDE", "CLOSE"])
        self.assertEqual(calls[2], ("OWNER", 1000))
        self.assertEqual(calls[4], ("DECIDE", 1001))
        self.assertEqual(replay.processed, 2)
        self.assertEqual(exchange.events, ())
        self.assertEqual(account.fills, ())

    def test_quote_owner_rejects_two_books_before_venue_mutation(self):
        calls = []
        exchange = _Exchange(calls)
        exchange.account_quote_protection_enabled = True
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda *args, **kwargs: calls.append(("OWNER",))
        )
        observation = SimpleNamespace(symbol="BTCUSDT")
        def book(update_id):
            return MarketEvent(10000, "L2", {
                "topic": "orderbook.200.BTCUSDT",
                "type": "snapshot" if update_id == 1 else "delta",
                "ts": 1000, "cts": 999,
                "data": {"s": "BTCUSDT", "u": update_id, "seq": update_id,
                         "b": [["99", "2"]], "a": [["100", "2"]]},
            })
        replay = HistoricalExecutionFlowReplay((book(1), book(2)), end_ms=2000)
        replay.begin(robot, observation)
        with self.assertRaisesRegex(ValueError, "unambiguous L2 book"):
            replay.advance_before(2001)
        replay.close()
        self.assertEqual([call[0] for call in calls],
                         ["INGEST", "INGEST", "CLOSE"])
        self.assertEqual(exchange.events, ())
        self.assertEqual(account.fills, ())

    def test_partial_native_receipt_reaches_owner_before_quote_decision(self):
        """A partial entry is still an owned fill, never an orphaned receipt."""
        calls = []
        exchange = _Exchange(calls)
        exchange.account_quote_protection_enabled = True
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        fill = SimpleNamespace(virtual_time_ms=1000, fill_id="partial_fill")
        event = SimpleNamespace(
            virtual_time_ms=1000, kind="PARTIALLY_FILLED", order_id="entry",
        )

        def commit_partial(book):
            calls.append(("BOOK", book))
            account.fills = (fill,)
            exchange.events = (event,)

        exchange.on_historical_book = commit_partial
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda book, *, source_generation, fills, events:
            calls.append(("OWNER", book, source_generation, fills, events))
        )
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        replay = HistoricalExecutionFlowReplay((book,), end_ms=2000)
        replay.begin(robot, SimpleNamespace(symbol="BTCUSDT"))
        replay.advance_before(2001)
        replay.close()
        self.assertEqual([call[0] for call in calls],
                         ["INGEST", "BOOK", "OWNER", "DECIDE", "CLOSE"])
        self.assertEqual(calls[2][3:], ((fill,), (event,)))

    def test_delivery_without_decision_preserves_partial_receipt_owner(self):
        """Coverage wait delivers owned fills without reentering Observer."""
        calls = []
        exchange = _Exchange(calls)
        exchange.account_quote_protection_enabled = True
        account = SimpleNamespace(symbol="BTCUSDT", fills=())
        fill = SimpleNamespace(virtual_time_ms=1000, fill_id="partial_fill")
        event = SimpleNamespace(
            virtual_time_ms=1000, kind="PARTIALLY_FILLED", order_id="entry",
        )

        def commit_partial(book):
            calls.append(("BOOK", book))
            account.fills = (fill,)
            exchange.events = (event,)

        exchange.on_historical_book = commit_partial
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 1000,
            session=SimpleNamespace(exchange=exchange, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda book, *, source_generation, fills, events:
            calls.append(("OWNER", book, source_generation, fills, events))
        )
        book = MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        })
        replay = HistoricalExecutionFlowReplay((book,), end_ms=2000)
        replay.begin(robot, SimpleNamespace(symbol="BTCUSDT"))
        replay._deliver(replay._next_bucket(), decide=False)
        self.assertEqual(replay._ingress.clock_ms(), 1001)
        self.assertEqual(replay.decision_count, 0)
        self.assertEqual(replay.processed, 1)
        replay.close()
        self.assertEqual([call[0] for call in calls],
                         ["INGEST", "BOOK", "OWNER", "CLOSE"])
        self.assertEqual(calls[2][3:], ((fill,), (event,)))

    def test_real_native_entry_and_quote_protection_share_one_replayed_book(self):
        """Real L2 venue, not a mocked BOOK callback: ENTRY then protected EXIT."""
        from decimal import Decimal
        from research.historical_market_replay import Candle
        from research.simulator_v2.virtual_account import VirtualAccount
        from research.simulator_v2.virtual_exchange import MarketRequest, VirtualExchange

        d = Decimal
        account = VirtualAccount(
            simulation_run_id="flow-native-quote", symbol="BTCUSDT",
            initial_balance=d("1000"),
        )
        venue = VirtualExchange(account=account, execution_mode="HISTORICAL_L2")
        venue.on_closed_minute(Candle(
            start_ms=0, interval_ms=60000, open=d("100"), high=d("101"),
            low=d("99"), close=d("100"), volume=d("10"),
        ))
        venue.enable_account_quote_protection()
        calls = []
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 60001,
            session=SimpleNamespace(exchange=venue, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        observation = SimpleNamespace(symbol="BTCUSDT")

        def owner(book, *, source_generation, fills, events):
            self.assertEqual(replay._ingress.clock_ms(), book.available_at_ms)
            calls.append(("OWNER", book.available_at_ms, len(fills)))
            if book.available_at_ms == 60001:
                self.assertEqual(fills, ())
                venue.submit_robot_market(
                    MarketRequest("flow-entry", "BUY", d("1")),
                    submitted_at_ms=book.available_at_ms,
                )
                return
            self.assertEqual(book.available_at_ms, 60002)
            self.assertEqual(
                len(fills), 1,
                f"venue_events={venue.events!r}; pending={venue.robot_markets!r}; "
                f"account_fills={account.fills!r}; book={book!r}",
            )
            self.assertEqual(events[0].order_id, "flow-entry")
            self.assertEqual(fills[0].fill_id, "flow-entry_fill")
            close = venue.execute_account_protection_close(
                order_id="flow-protected-exit", exec_id="flow-exit-execution",
                side="SELL", quantity=d("1"), book=book,
            )
            self.assertEqual(close.quantity, d("1"))
        robot.after_historical_book_with_protection = owner

        def book(stamp, update):
            return MarketEvent(stamp * 10, "L2", {
                "topic": "orderbook.200.BTCUSDT",
                "type": "snapshot" if update == 1 else "delta",
                "ts": stamp, "cts": stamp - 1,
                "data": {"s": "BTCUSDT", "u": update, "seq": update,
                         "b": [["99", "3"]], "a": [["101", "3"]]},
            })

        # Exact-time and fractional-time public prints do not execute in
        # quote-owner mode, even when their price crosses protection.
        def trade(tick, trade_id):
            return MarketEvent(tick, "TRADE", {
                "timestamp": str(d(tick) / 10000), "symbol": "BTCUSDT",
                "trdMatchID": trade_id, "price": "90",
                "size": "1", "side": "Sell",
            })

        replay = HistoricalExecutionFlowReplay(
            (book(60001, 1), trade(600010, "same-time"),
             book(60002, 2), trade(600021, "fractional")),
            end_ms=60003,
        )
        replay.begin(robot, observation)
        replay.advance_before(60004)
        replay.close()

        self.assertEqual([fill.quantity for fill in account.fills],
                         [d("1"), d("1")])
        self.assertEqual(account.fills[0].price, d("101"))
        self.assertEqual(account.fills[1].price, d("99"))
        self.assertEqual(account.snapshot(as_of_ms=60002).position_quantity, d("0"))
        self.assertEqual([event.kind for event in venue.events],
                         ["SUBMITTED", "FILLED", "PROTECTION_FILLED"])
        self.assertIn(("OWNER", 60002, 1), calls)

    def test_fractional_trade_before_m1_close_is_delivered_before_commit(self):
        """Real venue retains raw chronology; exact-boundary print is deferred."""
        from decimal import Decimal as D
        from research.historical_market_replay import Candle
        from research.simulator_v2.virtual_account import VirtualAccount
        from research.simulator_v2.virtual_exchange import VirtualExchange

        account = VirtualAccount(
            simulation_run_id="fractional-m1-boundary", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        venue = VirtualExchange(account=account, execution_mode="HISTORICAL_L2")
        venue.enable_account_quote_protection()
        def minute(start):
            return Candle(start_ms=start, interval_ms=60000, open=D("100"),
                          high=D("101"), low=D("99"), close=D("100"), volume=D("10"))
        venue.on_closed_minute(minute(0))
        calls = []
        robot = SimpleNamespace(
            current_candidate_id="candidate",
            virtual_clock_ms=lambda: 60000,
            session=SimpleNamespace(exchange=venue, account=account),
        )
        robot.create_passive_flow_driver = (
            lambda ingress, *, history=None: _Driver(ingress, calls))
        robot.after_historical_book_with_protection = (
            lambda *args, **kwargs: calls.append(("OWNER",)))
        book = MarketEvent(1199990, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 119999, "cts": 119998,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["101", "2"]]},
        })
        def trade(tick, trade_id):
            return MarketEvent(tick, "TRADE", {
                "timestamp": str(D(tick) / 10000), "symbol": "BTCUSDT",
                "trdMatchID": trade_id, "price": "100",
                "size": "1", "side": "Buy",
            })

        fractional = trade(1199999, "before-close")
        exact = trade(1200000, "at-close")
        self.assertEqual(fractional.available_ms, 120000)
        self.assertEqual(exact.available_ms, 120000)
        replay = HistoricalExecutionFlowReplay((book, fractional, exact), end_ms=120001)
        replay.begin(robot, SimpleNamespace(symbol="BTCUSDT"))
        try:
            replay.advance_before(120000)
            self.assertEqual(replay.processed, 2)
            self.assertEqual(calls, [
                ("INGEST", "L2"), ("OWNER",), ("INGEST", "TRADE"),
                ("DECIDE", 120000),
            ])
            venue.on_closed_minute(minute(60000))
            replay.advance_before(120001)
            self.assertEqual(replay.processed, 3)
            self.assertEqual(calls[-2:], [("INGEST", "TRADE"), ("DECIDE", 120001)])
            self.assertEqual(account.fills, ())
        finally:
            replay.close()

    def test_rejects_non_boolean_decision_retention(self):
        with self.assertRaisesRegex(TypeError, "retain_decisions"):
            HistoricalExecutionFlowReplay((), end_ms=2000, retain_decisions=0)

    def test_cut_rejects_late_event_from_completed_millisecond(self):
        from research.simulator_v2.causal_ingress import CausalIngress

        ingress = CausalIngress("BTCUSDT")
        ingress.publish(MarketEvent(10000, "L2", {
            "topic": "orderbook.200.BTCUSDT", "type": "snapshot",
            "ts": 1000, "cts": 999,
            "data": {"s": "BTCUSDT", "u": 1, "seq": 1,
                     "b": [["99", "2"]], "a": [["100", "2"]]},
        }))
        ingress.advance_decision_cut(1001)
        self.assertEqual(ingress.clock_ms(), 1001)
        with self.assertRaisesRegex(ValueError, "causal clock regression"):
            ingress.publish(MarketEvent(10005, "TRADE", {
                "symbol": "BTCUSDT", "trdMatchID": "late",
                "price": "100", "size": "1", "side": "Buy",
            }))


if __name__ == "__main__":
    unittest.main()
