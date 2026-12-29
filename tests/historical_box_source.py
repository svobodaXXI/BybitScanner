"""Pinned BOX source for the isolated historical PAPER comparison.

The previous RAREUSDT BOX_CATCHUP run used forced admission; its result is
not the native impulse/PAPER_AUTO reference. Recover the original Scanner
close again, not its later forced approval time.
"""
from decimal import Decimal
from pathlib import Path

from research.simulator_v2.causal_timeline import merge_market_events
from research.simulator_v2.historical_orderbook import iter_pinned_orderbook_events
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.rareusdt_box_catchup_l2_scenario import (
    SYMBOL, DAY, DAY_START_MS, END, ADMISSION_M1_MS, FORMATION_ID,
    TRADE_SHA, BOOK_SHA, BOOK_PATH,
)
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.taker_flow_archive import iter_pinned_taker_events
from research.simulator_v2.trade_range import (
    import_local_trade_range, iter_pinned_trade_chunks,
)

# Bounded initial comparison. Do not extend the window to manufacture an exit.
REPLAY_END = ADMISSION_M1_MS + 30 * 60_000
INITIAL_BALANCE = Decimal("5000")


def recover_box_source(archive_root, cache):
    root = Path(archive_root) / SYMBOL
    proofs = import_local_trade_range(
        archive_dir=root, cache_dir=Path(cache), symbol=SYMBOL,
        start_day=DAY, days=1, latest_closed_boundary_ms=END,
    )
    if len(proofs) != 1 or proofs[0].raw_archive_sha256 != TRADE_SHA:
        raise ValueError("Pinned BOX trade archive mismatch")
    chunks = tuple(iter_pinned_trade_chunks(
        cache_dir=Path(cache), symbol=SYMBOL, proofs=proofs,
        latest_closed_boundary_ms=END,
    ))
    session = VirtualReplaySession(
        simulation_run_id="rare-native-box-parity", symbol=SYMBOL,
        initial_balance=INITIAL_BALANCE, execution_mode="HISTORICAL_L2",
        taker_fee_rate=Decimal("0.0006"), maker_fee_rate=Decimal("0.0006"),
        ikigai_scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
    )
    for chunk in chunks:
        for candle in chunk.candles:
            if candle.end_ms > ADMISSION_M1_MS:
                raise ValueError("Pinned BOX not observed before original admission")
            session.step(candle)
            for observation in session.ikigai_scanner.observations:
                if observation.formation_id == FORMATION_ID:
                    if observation.available_at_ms != session.virtual_time_ms:
                        raise ValueError("BOX source not recovered on its close")
                    return session, observation, chunks
    raise ValueError("Pinned BOX observation unavailable")


def iter_box_market_events(root):
    root = Path(root)
    return merge_market_events(
        iter_pinned_orderbook_events(
            root / BOOK_PATH, symbol=SYMBOL, depth=200,
            sha256=BOOK_SHA, end_exclusive_ms=REPLAY_END,
        ),
        iter_pinned_taker_events(
            root / f"{SYMBOL}{DAY.isoformat()}.csv.gz", symbol=SYMBOL,
            sha256=TRADE_SHA, start_ms=DAY_START_MS, end_ms=REPLAY_END,
        ),
        tie_first="L2",
    )


def stage_box_source(robot, observation):
    robot.prepare_candidate(observation, source_only=True)
    source = robot._store.get_robot_candidate(robot.current_candidate_id)
    if (source is None or source.status != "BOX_PLAN_ONLY"
            or source.trading_account_id != robot.account_id
            or source.symbol.value != SYMBOL
            or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"
            or robot.virtual_clock_ms() != observation.available_at_ms):
        raise ValueError("Unproven isolated BOX plan")
    return source


def transfer_box_plan(runtime, source, *, database_path, source_close_ms):
    """Only copy immutable source facts, never an approved candidate or order."""
    db = Path(database_path).resolve(strict=True)
    if (db.name != "paper.sqlite3"
            or not db.parent.name.startswith("historical-paper-")
            or runtime.store.path.resolve() != db
            or not runtime.store.is_owned_by_current_thread()
            or runtime._paper_account_id.value != "paper"
            or not source.trading_account_id.value.startswith("simulation:")
            or source.status != "BOX_PLAN_ONLY"
            or source.symbol.value != SYMBOL):
        raise ValueError("Isolated BOX source and owner required")
    saved, created = runtime.store.save_box_plan_only(
        snapshot=source.signal_snapshot, created_at_ms=source_close_ms,
    )
    if (not created or saved.candidate_id != source.candidate_id
            or saved.snapshot_sha256 != source.snapshot_sha256
            or saved.signal_snapshot != source.signal_snapshot
            or saved.status != "BOX_PLAN_ONLY"):
        raise ValueError("Transferred BOX plan identity mismatch")
    return saved.candidate_id, saved.snapshot_sha256
