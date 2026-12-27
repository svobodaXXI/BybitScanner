from types import SimpleNamespace
import unittest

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

    def test_quote_owner_rejects_mixed_bucket_before_dispatch(self):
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
        trade = MarketEvent(10000, "TRADE", {
            "timestamp": "1.000", "symbol": "BTCUSDT",
            "trdMatchID": "trade-1", "price": "100",
            "size": "1", "side": "Buy",
        })
        replay = HistoricalExecutionFlowReplay((book, trade), end_ms=2000)
        replay.begin(robot, observation)
        with self.assertRaisesRegex(ValueError, "unambiguous L2 book"):
            replay.advance_before(2001)
        replay.close()
        self.assertNotIn(("OWNER",), calls)
        self.assertFalse(any(call[0] in ("VENUE", "BOOK", "TRADE", "DECIDE")
                             for call in calls))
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
