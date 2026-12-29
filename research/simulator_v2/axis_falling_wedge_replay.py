"""Pinned local AXIS Falling Wedge replay; isolated HISTORICAL_L2 only."""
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
TARGET = 1793175300000  # 2026-10-28 08:15 UTC
DAY_END = 1793232000000
REPLAY_END = 1793186160000  # 11:16 UTC, after the observed apex
TRADE_SHA = "26865d4c1d0c6c768db5b62015f50ba1e8a683468bf5da7824332b53d8ba1d1d"
BOOK_SHA = "5a80810aa206ace65a995799a115a21915f9b03d1aa8dcb3a263eda952c36a38"


def iter_axis_market_events(root):
    """Shared pinned historical input for execution parity."""
    return merge_market_events(
        iter_pinned_orderbook_events(
            root / "2026-10-28_AXISUSDT_ob200.data.zip",
            symbol=SYMBOL, depth=200, sha256=BOOK_SHA,
            end_exclusive_ms=REPLAY_END,
        ),
        iter_pinned_taker_events(
            root / "AXISUSDT2026-10-28.csv.gz",
            symbol=SYMBOL, sha256=TRADE_SHA,
            start_ms=TARGET - 300000, end_ms=REPLAY_END,
        ),
        tie_first="L2",
    )


def find_axis_observation(session, chunks):
    """Recover the original Scanner observation at its causal handoff."""
    observation = None
    for chunk in chunks:
        for candle in chunk.candles:
            if candle.end_ms > TARGET + 300000:
                break
            session.step(candle)
            matches = [
                item for item in session.wedge_scanner.observations
                if item.pattern == "Falling Wedge"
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
    if observation is None or session.virtual_time_ms != observation.available_at_ms:
        raise RuntimeError("scanner observation missing at causal handoff")
    return observation


def main():
    root = Path("historical-data") / SYMBOL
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

    with TemporaryDirectory(prefix="axis-falling-wedge-") as directory:
        cache = Path(directory)
        proofs = import_local_trade_range(
            archive_dir=root, cache_dir=cache, symbol=SYMBOL,
            start_day=date(2026, 10, 27), days=2,
            latest_closed_boundary_ms=DAY_END,
        )
        if len(proofs) != 2 or proofs[1].raw_archive_sha256 != TRADE_SHA:
            raise RuntimeError("trade archive does not match pinned day")
        chunks = tuple(iter_pinned_trade_chunks(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=DAY_END,
        ))
        session = VirtualReplaySession(
            simulation_run_id="axis-falling-wedge", symbol=SYMBOL,
            initial_balance=D("1000"), execution_mode="HISTORICAL_L2",
            wedge_scanner_config=WedgeScannerConfig(
                window_bars=100, mode="hunter", min_score=0),
        )
        observation = find_axis_observation(session, chunks)
        print("MATCHES", 1, "AVAILABLE_AT", observation.available_at_ms, flush=True)

        events = iter_axis_market_events(root)
        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=terms, instrument=instrument,
        ) as robot:
            candidate = robot.prepare_wedge_candidate(observation)
            print("CANDIDATE", candidate.candidate_id, flush=True)
            replay = HistoricalExecutionFlowReplay(
                events, end_ms=REPLAY_END - 1, history=chunks,
            )
            replay.begin(robot, observation)
            previous = None
            try:
                for chunk in chunks:
                    for candle in chunk.candles:
                        if observation.available_at_ms < candle.end_ms <= REPLAY_END:
                            replay.advance_before(candle.end_ms)
                            session.step(candle)
                            robot.after_committed_minute()
                            row = robot._store.get_robot_candidate(candidate.candidate_id)
                            current = (row.status, (row.robot_state or {}).get("phase"))
                            if current != previous:
                                print("STATE", candle.end_ms, current, flush=True)
                                previous = current
                row = robot._store.get_robot_candidate(candidate.candidate_id)
                print("PROCESSED", replay.processed, flush=True)
                print("FILLS", session.account.fills, flush=True)
                print("VENUE_EVENTS", session.exchange.events[-20:], flush=True)
                print("FINAL", row.status, row.robot_state, flush=True)
            finally:
                replay.close()


if __name__ == "__main__":
    main()
