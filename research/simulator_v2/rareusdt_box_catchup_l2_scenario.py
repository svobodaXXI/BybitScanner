"""Offline RAREUSDT autonomous BOX_CATCHUP on HISTORICAL_L2; no authority.

Delivers the pinned original ob200/taker RAREUSDT stream to the shared
VirtualExchange in HISTORICAL_L2 mode, performs the pinned historical
Admission through the native Robot coordinator and lets the production
monitor freeze the durable BOX_CATCHUP plan against the REAL last L2 book
before admission. Native multi-order execution then runs through the common
venue: MARKET/marketable LIMIT fills share one residual-depth journal, fills
register through the production coordinator ledger, and the aggregate
STOP triggers on original prints and settles by fresh post-trigger depth.

No PAPER/LIVE access, no network, no second execution engine.
"""
import argparse
from datetime import date
from decimal import Decimal as D
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from robot_entry_flow_evidence import normalize_bybit_taker_print

from research.simulator_v2.causal_timeline import merge_market_events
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


def _buckets(events):
    for stamp, group in groupby(events, key=lambda event: event.tick // 10):
        yield stamp, tuple(group)


def _chain(iterator, stamp, bucket):
    yield (stamp, bucket)
    yield from iterator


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_dir", type=Path)
    parser.add_argument("--tie-first", choices=("L2", "TRADE"), default="L2")
    args = parser.parse_args()
    root = args.archive_dir
    with TemporaryDirectory(prefix="rareusdt-box-l2-") as directory:
        cache = Path(directory)
        proofs = import_local_trade_range(
            archive_dir=root, cache_dir=cache, symbol=SYMBOL,
            start_day=DAY, days=1,
            latest_closed_boundary_ms=LATEST_CLOSED_BOUNDARY_MS,
        )
        if len(proofs) != 1 or proofs[0].raw_archive_sha256 != TRADE_SHA:
            raise ValueError("unexpected trade archive identity")
        events = merge_market_events(
            iter_pinned_orderbook_events(
                root / BOOK_PATH, symbol=SYMBOL, depth=200,
                sha256=BOOK_SHA, end_exclusive_ms=END),
            iter_pinned_taker_events(
                root / f"{SYMBOL}2026-11-23.csv.gz", symbol=SYMBOL,
                sha256=TRADE_SHA, start_ms=DAY_START_MS, end_ms=END),
            tie_first=args.tie_first,
        )
        chunks = iter_pinned_trade_chunks(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=LATEST_CLOSED_BOUNDARY_MS,
        )
        session = VirtualReplaySession(
            simulation_run_id="rareusdt-box-l2", symbol=SYMBOL,
            initial_balance=D("1000"), taker_fee_rate=D("0.0006"),
            maker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
            execution_mode="HISTORICAL_L2",
        )
        terms = BoxSimulationRiskTerms(
            D("0.000001"), D("18692"), D("1"), D("1"),
            D("1000"), D("300"), D("0.0006"), D("0.0006"),
            D("0"), D("0"))
        pending = _buckets(events)
        book = HistoricalBybitOrderBook(symbol=SYMBOL, depth=200)
        robot = None
        admitted = False
        closed = False
        report = {"namespace": "SIMULATION",
                  "contour": "HISTORICAL_L2_BOX_CATCHUP_NATIVE_EXECUTION",
                  "tie_first": args.tie_first}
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
                                robot.advance_historical_event_clock(stamp)
                            _deliver(session.exchange, bucket, book)
                            if admitted and not closed:
                                fills = session.account.fills[fills_index:]
                                venue_events = session.exchange.events
                                receipts = tuple(
                                    event for event in venue_events[events_index:]
                                    if event.kind in RECEIPT_KINDS)
                                if fills or receipts:
                                    robot.after_historical_events(fills, receipts)
                                    robot._synchronize_exchange()
                                fills_index = len(session.account.fills)
                                events_index = len(venue_events)
                                if any(event.kind in {"STOP_FILLED", "TAKE_FILLED"}
                                       for event in receipts):
                                    closed = True
                                if closed:
                                    break
                    except ValueError as error:
                        if "deferred native STOP" not in str(error):
                            raise
                        report["first_blocker"] = {
                            "cause": "ARCHIVE_BOOK_CADENCE_BELOW_STOP_SETTLEMENT_BUDGET",
                            "error": str(error),
                            "settlement_budget_ms": 250,
                        }
                        closed = True
                        break
                    session.step(candle)
                    if closed:
                        break
                    if candle.end_ms != ADMISSION_M1_MS or admitted:
                        continue
                    observation = next(
                        item for item in session.ikigai_scanner.observations
                        if item.formation_id == FORMATION_ID
                    )
                    robot = ConnectedSimulationRobot(
                        session, tick_size=terms.tick_size, terms=terms)
                    preview = robot.prepare_candidate(
                        observation,
                        decision_time_ms=DECISION_MS,
                        approved_at_ms=APPROVED_MS,
                    )
                    quote = robot.market_book(SYMBOL)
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
