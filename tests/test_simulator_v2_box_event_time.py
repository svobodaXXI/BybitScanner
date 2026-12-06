"""Conditional single-bracket event-time replay, isolated from OHLC and PAPER."""
from decimal import Decimal as D
from unittest import TestCase

from robot_entry_flow_evidence import TakerPrint
from research.historical_market_replay import Candle
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.virtual_account import VirtualAccount
from research.simulator_v2.virtual_exchange import (
    LimitRequest, ProtectedLimitRequest, VirtualExchange,
)

M = 60_000
SYMBOL = "ICNTUSDT"


def minute(start):
    return Candle(start_ms=start, interval_ms=M, open=D("100"),
                  high=D("120"), low=D("80"), close=D("100"), volume=D("10"))


def book(at, bid="99.9", ask="100", size="10"):
    return BookState(symbol=SYMBOL, available_at_ms=at, engine_at_ms=at-1,
                     update_id=at, sequence=at,
                     bids=((D(bid), D(size)),), asks=((D(ask), D(size)),))


def trade(at, side, price):
    return TakerPrint(SYMBOL, f"trade_{at}_{side}_{price}", at, side, D(price), D("1"))


def venue():
    account = VirtualAccount(simulation_run_id="event_time", symbol=SYMBOL,
                             initial_balance=D("1000"))
    ex = VirtualExchange(account=account, execution_mode="HISTORICAL_L2")
    ex.on_closed_minute(minute(0))
    return ex


def submit(ex, *, side="BUY", order_id="entry1", at=M+11):
    plan = ProtectedLimitRequest(
        LimitRequest(order_id, side, D("2"), D("100")),
        D("98" if side == "BUY" else "102"),
        D("105" if side == "BUY" else "95"),
    )
    ex.submit_protected_limit(plan, submitted_at_ms=at)


class BoxEventTimeTests(TestCase):
    def test_long_cut_and_take_use_event_time_not_ohlc(self):
        ex = venue()
        ex.on_historical_book(book(M+10))
        submit(ex)
        self.assertIsNone(ex.active_protection)
        entry = ex.on_historical_book(book(M+20))
        self.assertEqual(entry.virtual_time_ms, M+20)
        self.assertEqual(entry.price, D("100"))
        self.assertEqual(entry.fee, D("0.12"))
        self.assertIsNotNone(ex.active_protection)
        self.assertIsNone(ex.on_closed_minute(minute(M)))
        self.assertIsNotNone(ex.active_protection)
        exit_fill = ex.on_historical_trade(trade(2*M+1, "Buy", "106"))
        self.assertEqual(exit_fill.virtual_time_ms, 2*M+1)
        self.assertEqual(exit_fill.price, D("105"))
        self.assertEqual(ex.account.snapshot(as_of_ms=2*M+1).realized_net_pnl,
                         D("9.838"))
        self.assertIsNone(ex.active_protection)

    def test_short_cut_and_deferred_stop(self):
        ex = venue()
        ex.on_historical_book(book(M+10, bid="100", ask="100.1"))
        submit(ex, side="SELL")
        entry = ex.on_historical_book(book(M+20, bid="100", ask="100.1"))
        self.assertEqual(entry.side, "SELL")
        self.assertIsNone(ex.on_historical_trade(trade(M+30, "Buy", "102")))
        self.assertTrue(ex.l2_stop_pending)
        stop = ex.on_historical_book(book(M+40, bid="101.9", ask="102.1"))
        self.assertEqual(stop.price, D("102.1"))
        self.assertEqual(stop.virtual_time_ms, M+40)
        self.assertFalse(ex.l2_stop_pending)
        self.assertEqual(ex.account.snapshot(as_of_ms=M+40).position_quantity, 0)
        self.assertLess(ex.account.snapshot(as_of_ms=M+40).realized_net_pnl, 0)

    def test_same_ms_and_insufficient_depth_are_not_fills(self):
        ex = venue()
        ex.on_historical_book(book(M+10))
        submit(ex)
        with self.assertRaisesRegex(ValueError, "submission millisecond"):
            ex.on_historical_book(book(M+11))
        self.assertIsNone(ex.on_historical_book(book(M+12, size="1")))
        self.assertEqual(ex.l2_unproven_entry_depth_count, 1)
        self.assertEqual(ex.account.snapshot(as_of_ms=M+12).position_quantity, 0)
        with self.assertRaisesRegex(ValueError, "marketable entry chronology"):
            ex.on_historical_same_ms_inert_bucket(
                books=(book(M+13),), trades=(trade(M+13, "Buy", "100"),))
        self.assertEqual(ex.account.snapshot(as_of_ms=M+13).position_quantity, 0)

    def test_stale_cut_and_already_crossed_stop_fail_closed(self):
        ex = venue()
        ex.on_historical_book(book(M+10))
        with self.assertRaisesRegex(ValueError, "fresh, flat"):
            submit(ex, at=M+2011)
        submit(ex)
        with self.assertRaisesRegex(ValueError, "at or beyond STOP"):
            ex.on_historical_book(book(M+20, bid="97", ask="97.1"))
        self.assertEqual(ex.account.snapshot(as_of_ms=M+20).position_quantity, 0)
        with self.assertRaisesRegex(ValueError, "unprotected historical entry"):
            ex.submit_limit(LimitRequest("unprotected", "BUY", D("1"), D("100")),
                            submitted_at_ms=M+21)
