"""AXIS Rising Wedge through 25 October; pinned L2/trade data, SIMULATION only."""
import argparse
from itertools import chain
import re
from dataclasses import replace
from datetime import date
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



def advance_historical_minute(robot, session, replay, candle, *, paper_auto_arrival=False):
    """The quote owner receives historical evidence BEFORE the Scanner close."""
    replay.advance_before(candle.end_ms)
    session.step(candle)
    robot.after_committed_minute()
    if not paper_auto_arrival:
        return None
    if candle.end_ms != TARGET + 300_000 or robot.current_candidate_id is not None:
        raise RuntimeError("unexpected historical PAPER_AUTO arrival boundary")
    matches = tuple(
        observation for observation in session.wedge_scanner.observations
        if observation.pattern == "Rising Wedge"
        and observation.source_candle_start_ms == TARGET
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
    if (candidate is None or candidate.signal_snapshot.get("pattern") != "Rising Wedge"
            or candidate.signal_snapshot.get("scanner_source_candle_time_ms") != TARGET
            or not any(formation == matches[0].formation_id and outcome == "ALLOW"
                       for formation, outcome, _reason in arrivals)):
        raise RuntimeError("PAPER_AUTO target identity or decision disagrees")
    return candidate


def main():
    parser = argparse.ArgumentParser(description="Fail-closed local Rising Wedge L2 replay")
    parser.add_argument("--trade-sha256", required=True)
    parser.add_argument("--book-sha256", required=True)
    parser.add_argument("--trade-sha256-next", required=True)
    parser.add_argument("--book-sha256-next", required=True)
    parser.add_argument("--archive-dir", type=Path, default=Path("historical-data") / SYMBOL)
    parser.add_argument("--quote-owner", action="store_true",
                        help="native account STOP/TAKE owner, execution-only regression")
    parser.add_argument("--paper-auto", action="store_true",
                        help="run-private canonical Scanner arrival, never direct APPROVED")
    args = parser.parse_args()
    if args.paper_auto and not args.quote_owner:
        parser.error("--paper-auto requires --quote-owner")
    for value in (args.trade_sha256, args.book_sha256,
                  args.trade_sha256_next, args.book_sha256_next):
        if re.fullmatch(r"[0-9a-f]{64}", value) is None:
            parser.error("original archive SHA-256 must be 64 lowercase hex characters")
    root = args.archive_dir
    print("HISTORICAL_PRIVATE_PAPER_AUTO" if args.paper_auto
          else "EXECUTION_ONLY_NOT_PAPER_AUTO_PARITY", flush=True)
    print("PROTECTION_OWNER", "NATIVE_QUOTE" if args.quote_owner else "LEGACY_VENUE", flush=True)
    registry = InstrumentRegistry(requests.Session())
    registry.refresh()
    instrument = registry.get(SYMBOL)
    if instrument is None:
        raise RuntimeError("AXISUSDT instrument unavailable")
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
            start_day=date(2026, 10, 23), days=3,
            latest_closed_boundary_ms=DAY_END,
        )
        if (len(proofs) != 3
                or proofs[1].raw_archive_sha256 != args.trade_sha256
                or proofs[2].raw_archive_sha256 != args.trade_sha256_next):
            raise RuntimeError("trade archive does not match pinned day")
        chunks = tuple(iter_pinned_trade_chunks(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=DAY_END,
        ))
        session = VirtualReplaySession(
            simulation_run_id="axis-rising-wedge", symbol=SYMBOL,
            initial_balance=D("1000"), execution_mode="HISTORICAL_L2",
            wedge_scanner_config=WedgeScannerConfig(
                window_bars=100, mode="hunter", min_score=0),
        )
        observation = None
        # The target source closes at TARGET+5m. In auto mode warm only
        # through the preceding M1, then deliver original L2 before arrival.
        warmup_end = TARGET + (240_000 if args.paper_auto else 300_000)
        for chunk in chunks:
            for candle in chunk.candles:
                if candle.end_ms > warmup_end:
                    break
                session.step(candle)
                matches = [
                    item for item in session.wedge_scanner.observations
                    if item.pattern == "Rising Wedge"
                    and item.source_candle_start_ms == TARGET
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
        books = chain(
            iter_pinned_orderbook_events(
                root / "2026-10-24_AXISUSDT_ob200.data.zip",
                symbol=SYMBOL, depth=200, sha256=args.book_sha256,
                end_exclusive_ms=FIRST_DAY_END,
            ),
            iter_pinned_orderbook_events(
                root / "2026-10-25_AXISUSDT_ob200.data.zip",
                symbol=SYMBOL, depth=200, sha256=args.book_sha256_next,
                end_exclusive_ms=REPLAY_END,
            ),
        )
        trades = chain(
            iter_hourly_taker_events(
                root / "AXISUSDT2026-10-24.csv.gz",
                symbol=SYMBOL, sha256=args.trade_sha256,
                start_ms=TARGET - 300000, end_ms=FIRST_DAY_END,
            ),
            iter_hourly_taker_events(
                root / "AXISUSDT2026-10-25.csv.gz",
                symbol=SYMBOL, sha256=args.trade_sha256_next,
                start_ms=FIRST_DAY_END, end_ms=REPLAY_END,
            ),
        )
        events = merge_market_events(books, trades, tie_first="L2")
        if args.quote_owner:
            session.exchange.enable_account_quote_protection()
        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=terms, instrument=instrument,
        ) as robot:
            replay = HistoricalExecutionFlowReplay(
                events, end_ms=REPLAY_END - 1, history=chunks,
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
                        if warmup_end < candle.end_ms <= REPLAY_END:
                            arrived = advance_historical_minute(
                                robot, session, replay, candle,
                                paper_auto_arrival=args.paper_auto and candidate is None,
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
                if args.quote_owner:
                    print("QUOTE_OWNER_INGRESS", robot.protection_ingress_recent(60), flush=True)
                    print("COVERAGE_ROLES", robot.robot_protection_coverage_roles(), flush=True)
                print("STOP_SETTLEMENT", session.exchange.last_historical_stop_settlement, flush=True)
                print("TAKE_SETTLEMENT", session.exchange.last_historical_take_settlement, flush=True)
            finally:
                replay.close()


if __name__ == "__main__":
    main()
