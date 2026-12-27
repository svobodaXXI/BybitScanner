"""Offline RAREUSDT autonomous BOX_CATCHUP on HISTORICAL_L2; no authority.

Delivers the pinned original ob200/taker RAREUSDT stream to the shared
VirtualExchange in HISTORICAL_L2 mode, performs the pinned historical
Admission through the native Robot coordinator and lets the production
monitor freeze the durable BOX_CATCHUP plan against the REAL last L2 book
before admission. Native multi-order execution then runs through the common
venue: MARKET/marketable LIMIT fills share one residual-depth journal, fills
register through the production coordinator ledger, and the aggregate
STOP triggers on original prints and settles by fresh post-trigger depth.

No PAPER/LIVE access, no second execution engine. DOLOUSDT may fetch public M1 on cache miss.
"""
import argparse
from datetime import date
from decimal import Decimal as D
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from robot_entry_flow_evidence import normalize_bybit_taker_print

from research.simulator_v2.cache import iter_cached_m1_chunks
from research.simulator_v2.causal_timeline import (
    CausalIntervalTimer, iter_due_before, merge_market_events,
)
from research.simulator_v2.historical_orderbook import (
    HistoricalBybitOrderBook, iter_pinned_orderbook_events,
)
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.taker_flow_archive import iter_pinned_taker_events
from research.simulator_v2.trade_range import (
    import_local_trade_range, iter_pinned_trade_chunks,
)
from terminal.application.robot_breakout_monitor import (
    DEFAULT_TICK_INTERVAL_S as ROBOT_TICK_INTERVAL_S,
)

SYMBOL = "RAREUSDT"
DAY = date(2026, 11, 23)
TRADE_SHA = "cd06302720fb43032d87d363e6076c283af4103eb8729f672b2b9ae35c7e8f46"
BOOK_SHA = "48a9ae4fbe6de7b92002cf32084508973c4f770468020630e5637981f00d0629"
DAY_START_MS = 1795392000000
LATEST_CLOSED_BOUNDARY_MS = 1795478400000
END = LATEST_CLOSED_BOUNDARY_MS
ADMISSION_M1_MS = 1795408140000
DECISION_MS = 1795407600000
APPROVED_MS = 1795408126247
FORMATION_ID = "5m:SHORT:1795402200000:1795404000000"
BOOK_PATH = "2026-11-23_RAREUSDT_ob200.data.zip"
RECEIPT_KINDS = {"FILLED", "STOP_FILLED", "TAKE_FILLED"}
# Production Robot background-monitor cadence
# (terminal/application/robot_breakout_monitor.py DEFAULT_TICK_INTERVAL_S),
# expressed on the causal market-event clock.
ROBOT_TICK_INTERVAL_MS = int(ROBOT_TICK_INTERVAL_S * 1000)


def _buckets(events):
    for stamp, group in groupby(events, key=lambda event: event.tick // 10):
        yield stamp, tuple(group)


class _PendingBucketIterator:
    def __init__(self, source):
        self.source = iter(source)
        self.pending = None

    def __iter__(self):
        return self

    def __next__(self):
        if self.pending is not None:
            item = self.pending
            self.pending = None
            return item
        return next(self.source)


def _chain(iterator, stamp, bucket):
    result = (
        iterator if isinstance(iterator, _PendingBucketIterator)
        else _PendingBucketIterator(iterator)
    )
    if result.pending is not None:
        raise RuntimeError("historical bucket pushback already occupied")
    result.pending = (stamp, bucket)
    return result


def _deliver(venue, bucket, book):
    books, trades = [], []
    for event in bucket:
        if event.channel == "L2":
            books.append(book.apply(event.payload))
        else:
            trades.append(normalize_bybit_taker_print(
                event.payload, layout="PUBLIC_TRADE_ARCHIVE"))
    if books and trades:
        venue.on_historical_same_ms_inert_bucket(
            books=tuple(books), trades=tuple(trades))
    elif books:
        for state in books:
            venue.on_historical_book(state)
    else:
        venue.on_historical_trade_batch(tuple(trades))


def _run_scheduled_robot_tick(robot, due_ms):
    """Run the monitor at its scheduled causal timestamp."""
    robot.advance_historical_event_clock(due_ms)
    robot._drive_robot()
    robot._synchronize_exchange()


def _drive_admitted_robot(robot, session, fills_index, events_index, *,
                          timer_due_ms):
    """Deliver receipts and re-drive the admitted candidate after one bucket.

    Fills/receipts are processed immediately; otherwise the candidate is
    re-driven only on the causal production-cadence timer, like the periodic
    background Robot monitor tick (NautilusTrader backtest timer semantics on
    the causal market-event clock). A previously rejected (fail-closed,
    retriable) MARKET registration is therefore retried at the next timer
    boundary instead of waiting for an unrelated fill. Returns the updated
    (fills_index, events_index, receipts).
    """
    fills = session.account.fills[fills_index:]
    venue_events = session.exchange.events
    receipts = tuple(
        event for event in venue_events[events_index:]
        if event.kind in RECEIPT_KINDS)
    if fills or receipts:
        robot.after_historical_events(fills, receipts)
        robot._synchronize_exchange()
    elif timer_due_ms is not None:
        robot._drive_robot()
        robot._synchronize_exchange()
    return len(session.account.fills), len(venue_events), receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_dir", type=Path)
    parser.add_argument("--tie-first", choices=("L2", "TRADE"), default="L2")
    parser.add_argument("--episode", choices=("RAREUSDT", "DOLOUSDT"), default="RAREUSDT")
    args = parser.parse_args()
    if args.episode == "DOLOUSDT":
        symbol = "DOLOUSDT"
        day = date(2026, 11, 29)
        trade_sha = "ebbcf61b619c035e8aec378523cdebd5f0e59bdd894517fead141d4edfccf0d6"
        book_sha = "417fdb7660e1c2444ebd250d1fa6b9e498c047dfdd730f1ffa84871cdd559d27"
        day_start = 1795910400000
        end = day_start + 86400000
        approved = 1795959205403
        admission = ((approved + 59999) // 60000) * 60000
        decision = 1795958700000
        formation = "5m:SHORT:1795951500000:1795954500000"
        tick, quantity = "0.00001", "14240"
    else:
        symbol, day, trade_sha, book_sha = SYMBOL, DAY, TRADE_SHA, BOOK_SHA
        day_start, end = DAY_START_MS, END
        approved, admission, decision = APPROVED_MS, ADMISSION_M1_MS, DECISION_MS
        formation = FORMATION_ID
        tick, quantity = "0.000001", "18692"
    root = args.archive_dir
    with TemporaryDirectory(prefix=f"{symbol.lower()}-box-l2-") as directory:
        cache = Path(directory)
        if args.episode == "DOLOUSDT":
            chunks = tuple(iter_cached_m1_chunks(
                cache_dir=root / "official-m1-cache", symbol=symbol,
                start_ms=day_start, end_ms=end,
                latest_closed_boundary_ms=end,
            ))
        else:
            proofs = import_local_trade_range(
                archive_dir=root, cache_dir=cache, symbol=symbol,
                start_day=day, days=1,
                latest_closed_boundary_ms=end,
            )
            if len(proofs) != 1 or proofs[0].raw_archive_sha256 != trade_sha:
                raise ValueError("unexpected trade archive identity")
            chunks = iter_pinned_trade_chunks(
                cache_dir=cache, symbol=symbol, proofs=proofs,
                latest_closed_boundary_ms=end,
            )
        events = merge_market_events(
            iter_pinned_orderbook_events(
                root / f"{day.isoformat()}_{symbol}_ob200.data.zip", symbol=symbol, depth=200,
                sha256=book_sha, end_exclusive_ms=end),
            iter_pinned_taker_events(
                root / f"{symbol}{day.isoformat()}.csv.gz", symbol=symbol,
                sha256=trade_sha, start_ms=day_start, end_ms=end),
            tie_first=args.tie_first,
        )
        session = VirtualReplaySession(
            simulation_run_id=f"{symbol.lower()}-box-l2", symbol=symbol,
            initial_balance=D("1000"), taker_fee_rate=D("0.0006"),
            maker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
            execution_mode="HISTORICAL_L2",
        )
        terms = BoxSimulationRiskTerms(
            D(tick), D(quantity), D("1"), D("1"),
            D("1000"), D("300"), D("0.0006"), D("0.0006"),
            D("0"), D("0"))
        pending = _buckets(events)
        book = HistoricalBybitOrderBook(symbol=symbol, depth=200)
        robot = None
        admitted = False
        closed = False
        timer = None
        report = {"namespace": "SIMULATION",
                  "contour": "HISTORICAL_L2_BOX_CATCHUP_NATIVE_EXECUTION",
                  "tie_first": args.tie_first,
                  "m1_source": "BYBIT_PUBLIC_V5_M1" if args.episode == "DOLOUSDT" else "TRADE_DERIVED_M1"}
        if args.episode == "DOLOUSDT":
            report["m1_sha256"] = [chunk.sha256 for chunk in chunks]
        try:
            for chunk in chunks:
                for candle in chunk.candles:
                    try:
                        while True:
                            item = next(pending, None)
                            if item is None:
                                break
                            stamp, bucket = item
                            if stamp >= candle.end_ms:
                                pending = _chain(pending, stamp, bucket)
                                break
                            if admitted:
                                for due in iter_due_before(timer, stamp):
                                    _run_scheduled_robot_tick(robot, due)
                                robot.advance_historical_event_clock(stamp)
                            _deliver(session.exchange, bucket, book)
                            if admitted and not closed:
                                fills_index, events_index, receipts = (
                                    _drive_admitted_robot(
                                        robot, session, fills_index, events_index,
                                        timer_due_ms=None))
                                if any(event.kind in {"STOP_FILLED", "TAKE_FILLED"}
                                       for event in receipts):
                                    closed = True
                                if closed:
                                    break
                    except ValueError as error:
                        if "deferred native STOP" not in str(error):
                            raise
                        report["first_blocker"] = {
                            "cause": "HISTORICAL_STOP_CAUSAL_EVIDENCE_INVALID",
                            "error": str(error),
                        }
                        closed = True
                        break
                    if admitted and not closed:
                        for due in iter_due_before(timer, candle.end_ms):
                            _run_scheduled_robot_tick(robot, due)
                    session.step(candle)
                    if admitted and not closed:
                        due = timer.pop_due(candle.end_ms)
                        if due is not None:
                            _run_scheduled_robot_tick(robot, due)
                    if closed:
                        break
                    if candle.end_ms != admission or admitted:
                        continue
                    observation = next(
                        item for item in session.ikigai_scanner.observations
                        if item.formation_id == formation
                    )
                    robot = ConnectedSimulationRobot(
                        session, tick_size=terms.tick_size, terms=terms)
                    preview = robot.prepare_candidate(
                        observation,
                        decision_time_ms=decision,
                        approved_at_ms=approved,
                    )
                    quote = robot.market_book(symbol)
                    report["classification_book"] = {
                        "best_bid": str(quote.bids[0].price.value),
                        "best_ask": str(quote.asks[0].price.value),
                        "received_at_ms": quote.received_at_ms,
                    }
                    report["plan"] = {
                        "limit_prices": [str(p) for p in preview.plan.limit_prices],
                        "limit_quantities": [str(q) for q in preview.plan.limit_quantities],
                        "take_price": str(preview.plan.take_price),
                    }
                    robot._drive_robot()
                    record = next(
                        item for item in robot._store.load_robot_candidates(
                            robot.account_id)
                        if item.status == "APPROVED"
                    )
                    execution = (record.robot_state or {}).get("execution", {})
                    report["durable_catchup_plan"] = {
                        "entry_mode": execution.get("entry_mode"),
                        "market_slots": (execution.get("box_catchup") or {}).get("market_slots"),
                        "limit_slots": (execution.get("box_catchup") or {}).get("limit_slots"),
                        "box_ownership_ready": execution.get("box_ownership_ready"),
                    }
                    robot._synchronize_exchange()
                    fills_index = len(session.account.fills)
                    events_index = len(session.exchange.events)
                    timer = CausalIntervalTimer(
                        start_ms=admission, interval_ms=ROBOT_TICK_INTERVAL_MS)
                    admitted = True
                if closed:
                    break
            report["virtual_fills"] = [
                {"time_ms": fill.virtual_time_ms, "side": fill.side,
                 "price": str(fill.price), "quantity": str(fill.quantity),
                 "fee": str(fill.fee)}
                for fill in session.account.fills
            ]
            report["venue_receipts"] = [
                {"kind": event.kind, "time_ms": event.virtual_time_ms,
                 "order_id": event.order_id}
                for event in session.exchange.events
                if event.kind in RECEIPT_KINDS
            ]
            if robot is not None:
                trades = robot._store.load_robot_trades_with_events_since(
                    robot.account_id, 0)
                report["trades"] = [
                    {"trade_id": trade.trade_id, "exit_reason": trade.exit_reason,
                     "entry_time_ms": trade.entry_time_ms,
                     "exit_time_ms": trade.exit_time_ms,
                     "entry_quantity": str(trade.entry_quantity),
                     "fees_costs_usdt": str(trade.fees_costs_usdt)}
                    for trade in trades
                ]
            final = session.account.snapshot(
                as_of_ms=session.virtual_time_ms,
                mark_price=session.last_committed_minute.close,
            )
            exchange = session.exchange
            settlement = exchange.last_historical_stop_settlement
            report["stop_settlement"] = (
                {
                    "trigger_at_ms": settlement.trigger_at_ms,
                    "settled_at_ms": settlement.receipt.virtual_time_ms,
                    "latency_ms": (
                        settlement.receipt.virtual_time_ms - settlement.trigger_at_ms
                    ),
                }
                if settlement is not None else None
            )
            report["remaining_orders"] = {
                "robot_limits": len(exchange.robot_limits),
                "robot_markets": len(exchange.robot_markets),
                "robot_stop": exchange.robot_stop is not None,
                "pending": exchange.pending is not None,
                "active_protection": exchange.active_protection is not None,
                "l2_stop_pending": exchange.l2_stop_pending,
            }
            report["final"] = {
                "position_quantity": str(final.position_quantity),
                "realized_net_pnl": str(final.realized_net_pnl),
                "fees": str(final.fees),
            }
        finally:
            if robot is not None:
                robot.close()
        print(json.dumps(report, default=str, sort_keys=True))


if __name__ == "__main__":
    main()
