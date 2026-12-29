"""AXIS Rising Wedge through 25 October; pinned L2/trade data, SIMULATION only."""
import argparse
from itertools import chain
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from research.simulator_v2.causal_timeline import merge_market_events
from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay
from research.simulator_v2.historical_orderbook import iter_pinned_orderbook_events
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.taker_flow_archive import iter_pinned_taker_events
from research.simulator_v2.trade_range import import_local_trade_range, iter_pinned_trade_chunks
from research.simulator_v2.wedge_observer import WedgeScannerConfig
from terminal.market_data.instrument_registry import InstrumentRegistry

SYMBOL = "AXISUSDT"
TARGET = 1792878600000  # 2026-10-24 21:50 UTC
FIRST_DAY_END = 1792886400000  # 2026-10-25 00:00 UTC
DAY_END = 1792972800000  # 2026-10-26 00:00 UTC
REPLAY_END = 1792972740000  # 2026-10-25 23:59 UTC
TRADE_WINDOW_MS = 60 * 60_000  # bounded one-hour taker windows



def iter_hourly_taker_events(path, *, symbol, sha256, start_ms, end_ms):
    """Reuse pinned trade windows rather than materializing an entire day.

    Original archives may be reverse chronological. Each half-open window
    preserves the existing source validation and bounded trade budget.
    """
    day_ms = 24 * TRADE_WINDOW_MS
    if not 0 <= start_ms < end_ms or start_ms // day_ms != (end_ms - 1) // day_ms:
        raise ValueError("one UTC-day trade range required")
    cursor = start_ms
    while cursor < end_ms:
        boundary = min(end_ms, (cursor // TRADE_WINDOW_MS + 1) * TRADE_WINDOW_MS)
        yield from iter_pinned_taker_events(
            path, symbol=symbol, sha256=sha256,
            start_ms=cursor, end_ms=boundary,
        )
        cursor = boundary



def advance_historical_minute(robot, session, replay, candle, *, paper_auto_arrival=False,
                              target_ms=TARGET, pattern="Rising Wedge"):
    """The quote owner receives historical evidence BEFORE the Scanner close."""
    replay.advance_before(candle.end_ms)
    session.step(candle)
    robot.after_committed_minute()
    if not paper_auto_arrival:
        return None
    if candle.end_ms != target_ms + 300_000 or robot.current_candidate_id is not None:
        raise RuntimeError("unexpected historical PAPER_AUTO arrival boundary")
    matches = tuple(
        observation for observation in session.wedge_scanner.observations
        if observation.pattern == pattern
        and observation.source_candle_start_ms == target_ms
        and observation.scanner_filter_approved
    )
    if len(matches) != 1 or matches[0].available_at_ms != candle.end_ms:
        raise RuntimeError("scanner observation missing at causal handoff")
    print("MATCHES", 1, "AVAILABLE_AT", candle.end_ms, flush=True)
    arrivals = robot.observe_closed_wedge_paper_auto()
    print("PAPER_AUTO_ARRIVALS", arrivals, flush=True)
    if robot.current_candidate_id is None:
        return None
    candidate = robot._store.get_robot_candidate(robot.current_candidate_id)
    if (candidate is None or candidate.signal_snapshot.get("pattern") != pattern
            or candidate.signal_snapshot.get("scanner_source_candle_time_ms") != target_ms
            or not any(formation == matches[0].formation_id and outcome == "ALLOW"
                       for formation, outcome, _reason in arrivals)):
        raise RuntimeError("PAPER_AUTO target identity or decision disagrees")
    return candidate


def main():
    parser = argparse.ArgumentParser(description="Fail-closed local Rising Wedge L2 replay")
    parser.add_argument("--trade-sha256", required=True)
    parser.add_argument("--book-sha256", required=True)
    parser.add_argument("--trade-sha256-next")
    parser.add_argument("--book-sha256-next")
    parser.add_argument("--target-utc", default="2026-10-24T21:50Z")
    parser.add_argument("--pattern", choices=("Rising Wedge", "Falling Wedge"),
                        default="Rising Wedge")
    parser.add_argument("--archive-dir", type=Path, default=Path("historical-data") / SYMBOL)
    parser.add_argument("--initial-balance", type=D, default=D("1000"),
                        help="isolated starting capital; original reference defaults to 1000")
    parser.add_argument("--replay-end-ms", type=int,
                        help="optional minute-aligned exclusive bound within pinned archives")
    parser.add_argument("--quote-owner", action="store_true",
                        help="native account STOP/TAKE owner, execution-only regression")
    parser.add_argument("--paper-auto", action="store_true",
                        help="run-private canonical Scanner arrival, never direct APPROVED")
    args = parser.parse_args()
    if args.paper_auto and not args.quote_owner:
        parser.error("--paper-auto requires --quote-owner")
    if (args.trade_sha256_next is None) != (args.book_sha256_next is None):
        parser.error("next UTC day requires both pinned archives")
    try:
        target = datetime.strptime(args.target_utc, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        parser.error("--target-utc requires YYYY-MM-DDTHH:MMZ")
    if target.minute % 5 or (target.hour == 0 and target.minute < 5):
        parser.error("target must be an M5 start with same-day pre-roll")
    target_ms = int(target.timestamp()) * 1000
    day = target.date()
    next_day = day + timedelta(days=1)
    first_day_end = int(datetime.combine(next_day, datetime.min.time(), timezone.utc).timestamp()) * 1000
    follow_next_day = args.trade_sha256_next is not None
    day_end = first_day_end + (86_400_000 if follow_next_day else 0)
    replay_end = day_end - 60_000
    if args.replay_end_ms is not None:
        if (args.replay_end_ms % 60_000 or args.replay_end_ms > replay_end
                or (follow_next_day and args.replay_end_ms <= first_day_end)):
            parser.error("replay end must be a minute boundary within the selected archive days")
        replay_end = args.replay_end_ms
    if not args.initial_balance.is_finite() or args.initial_balance <= 0:
        parser.error("initial balance must be finite and positive")
    if target_ms + 300_000 >= replay_end:
        parser.error("target needs an archived followthrough interval")
    for value in (args.trade_sha256, args.book_sha256,
                  args.trade_sha256_next, args.book_sha256_next):
        if value is not None and re.fullmatch(r"[0-9a-f]{64}", value) is None:
            parser.error("original archive SHA-256 must be 64 lowercase hex characters")
    root = args.archive_dir
    print("TARGET", args.target_utc, args.pattern, flush=True)
    print("REPLAY_CONFIGURATION", {"initial_balance": str(args.initial_balance),
                                   "end_exclusive_ms": replay_end}, flush=True)
    print("HISTORICAL_PRIVATE_PAPER_AUTO" if args.paper_auto
          else "EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY", flush=True)
    print("PROTECTION_OWNER", "NATIVE_QUOTE" if args.quote_owner else "LEGACY_VENUE", flush=True)
    registry = InstrumentRegistry(requests.Session())
    registry.refresh()
    instrument = registry.get(SYMBOL)
    if instrument is None:
        raise RuntimeError("AXISUSDT instrument unavailable")
    from dataclasses import asdict
    print("INSTRUMENT_IDENTITY", asdict(instrument), flush=True)
    terms = replace(
        BoxSimulationRiskTerms(
            D("0.0001"), D("996"), D("1"), D("1"),
            D("300"), D("30"), D("0.0006"), D("0.0006"),
            D("0"), D("0"),
        ),
        tick_size=instrument.tick_size,
        quantity_step=instrument.quantity_step,
        minimum_quantity=instrument.min_order_quantity,
    )

    with TemporaryDirectory(prefix="axis-rising-wedge-") as directory:
        cache = Path(directory)
        proofs = import_local_trade_range(
            archive_dir=root, cache_dir=cache, symbol=SYMBOL,
            start_day=day - timedelta(days=1), days=3 if follow_next_day else 2,
            latest_closed_boundary_ms=day_end,
        )
        if (len(proofs) != (3 if follow_next_day else 2)
                or proofs[1].raw_archive_sha256 != args.trade_sha256
                or (follow_next_day and proofs[2].raw_archive_sha256 != args.trade_sha256_next)):
            raise RuntimeError("trade archive does not match pinned day")
        chunks = tuple(iter_pinned_trade_chunks(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=day_end,
        ))
        session = VirtualReplaySession(
            simulation_run_id="axis-rising-wedge", symbol=SYMBOL,
            initial_balance=args.initial_balance, execution_mode="HISTORICAL_L2",
            wedge_scanner_config=WedgeScannerConfig(
                window_bars=100, mode="hunter", min_score=0),
        )
        observation = None
        # The target source closes at TARGET+5m. In auto mode warm only
        # through the preceding M1, then deliver original L2 before arrival.
        warmup_end = target_ms + (240_000 if args.paper_auto else 300_000)
        for chunk in chunks:
            for candle in chunk.candles:
                if candle.end_ms > warmup_end:
                    break
                session.step(candle)
                matches = [
                    item for item in session.wedge_scanner.observations
                    if item.pattern == args.pattern
                    and item.source_candle_start_ms == target_ms
                    and item.scanner_filter_approved
                ]
                if matches:
                    if len(matches) != 1:
                        raise RuntimeError("ambiguous scanner observation")
                    observation = matches[0]
                    break
            if observation is not None:
                break
        if args.paper_auto:
            if observation is not None or session.virtual_time_ms != warmup_end:
                raise RuntimeError("historical PAPER_AUTO warmup boundary disagrees")
        else:
            if observation is None or session.virtual_time_ms != observation.available_at_ms:
                raise RuntimeError("scanner observation missing at causal handoff")
            print("MATCHES", 1, "AVAILABLE_AT", observation.available_at_ms, flush=True)

        # Join complete UTC-day iterators in source order. Never restart the
        # Robot, its account, or the causal driver at the day boundary.
        books = iter_pinned_orderbook_events(
            root / f"{day.isoformat()}_{SYMBOL}_ob200.data.zip",
            symbol=SYMBOL, depth=200, sha256=args.book_sha256,
            end_exclusive_ms=first_day_end if follow_next_day else replay_end,
        )
        trades = iter_hourly_taker_events(
            root / f"{SYMBOL}{day.isoformat()}.csv.gz",
            symbol=SYMBOL, sha256=args.trade_sha256,
            start_ms=target_ms - 300_000,
            end_ms=first_day_end if follow_next_day else replay_end,
        )
        if follow_next_day:
            books = chain(books, iter_pinned_orderbook_events(
                root / f"{next_day.isoformat()}_{SYMBOL}_ob200.data.zip",
                symbol=SYMBOL, depth=200, sha256=args.book_sha256_next,
                end_exclusive_ms=replay_end,
            ))
            trades = chain(trades, iter_hourly_taker_events(
                root / f"{SYMBOL}{next_day.isoformat()}.csv.gz",
                symbol=SYMBOL, sha256=args.trade_sha256_next,
                start_ms=first_day_end, end_ms=replay_end,
            ))
        events = merge_market_events(books, trades, tie_first="L2")
        if args.quote_owner:
            session.exchange.enable_account_quote_protection()
        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=terms, instrument=instrument,
        ) as robot:
            replay = HistoricalExecutionFlowReplay(
                events, end_ms=replay_end - 1, history=chunks,
                retain_decisions=False,
            )
            candidate = None
            if args.paper_auto:
                robot.arm_historical_paper_auto()
                replay.begin_before_admission(robot)
            else:
                candidate = robot.prepare_wedge_candidate(observation)
                print("CANDIDATE", candidate.candidate_id, flush=True)
                replay.begin(robot, observation)
            previous = None
            try:
                for chunk in chunks:
                    for candle in chunk.candles:
                        if warmup_end < candle.end_ms <= replay_end:
                            arrived = advance_historical_minute(
                                robot, session, replay, candle,
                                paper_auto_arrival=args.paper_auto and candidate is None,
                                target_ms=target_ms, pattern=args.pattern,
                            )
                            if args.paper_auto and candidate is None:
                                if arrived is None:
                                    print("FINAL NO_ADMISSION", flush=True)
                                    print("PROTECTION_HEALTH",
                                          robot.historical_simulation_protection_health(), flush=True)
                                    print("FILLS", session.account.fills, flush=True)
                                    return
                                candidate = arrived
                                print("CANDIDATE", candidate.candidate_id, flush=True)
                            row = robot._store.get_robot_candidate(candidate.candidate_id)
                            current = (row.status, (row.robot_state or {}).get("phase"))
                            if current != previous:
                                print("STATE", candle.end_ms, current, flush=True)
                                previous = current
                                if row.status == "CLOSED":
                                    print("CLOSED_ROBOT_TRADES", tuple(
                                        trade for trade in robot._store.load_robot_trades_with_events_since(
                                            robot.account_id, target_ms,
                                        ) if trade.candidate_id == candidate.candidate_id
                                    ), flush=True)
                                    print("CLOSED_POSITION", session.account.snapshot(
                                        as_of_ms=session.virtual_time_ms,
                                    ), flush=True)
                                    print("CLOSED_FILLS", session.account.fills, flush=True)
                                    if args.quote_owner:
                                        print("CLOSED_COVERAGE_ROLES",
                                              robot.robot_protection_coverage_roles(), flush=True)
                            # Small, durable progress receipt if the host stops early.
                            # Read-only diagnostics: no changes to event ordering,
                            # orders, Robot decisions, or replay lifecycle.
                            if candle.end_ms % (30 * 60_000) == 0:
                                print(
                                    "CHECKPOINT", candle.end_ms,
                                    "EVENTS", replay.processed,
                                    "FILLS", len(session.account.fills),
                                    "STATE", current,
                                    flush=True,
                                )
                if candidate is None:
                    raise RuntimeError("historical target arrival was not replayed")
                row = robot._store.get_robot_candidate(candidate.candidate_id)
                print("PROCESSED", replay.processed, flush=True)
                print("FILLS", session.account.fills, flush=True)
                print("VENUE_EVENTS", session.exchange.events[-20:], flush=True)
                print("FINAL", row.status, row.robot_state, flush=True)
                print("POSITION", session.account.snapshot(as_of_ms=session.virtual_time_ms), flush=True)
                print("ROBOT_TRADES", tuple(
                    trade for trade in robot._store.load_robot_trades_with_events_since(
                        robot.account_id, target_ms,
                    ) if trade.candidate_id == candidate.candidate_id
                ), flush=True)
                if args.quote_owner:
                    print("QUOTE_OWNER_INGRESS", robot.protection_ingress_recent(60), flush=True)
                    print("COVERAGE_ROLES", robot.robot_protection_coverage_roles(), flush=True)
                print("STOP_SETTLEMENT", session.exchange.last_historical_stop_settlement, flush=True)
                print("TAKE_SETTLEMENT", session.exchange.last_historical_take_settlement, flush=True)
            finally:
                replay.close()


if __name__ == "__main__":
    main()
