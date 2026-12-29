"""Bounded local BOX feature discovery; never run admission or PAPER.

Archive size/prior closed-candle notional are only screening heuristics.
A feature match is not a trade, economic proof, or live source authority.
Current public tick metadata is explicitly modeled for old archive geometry.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import re

DAY_MS = 86400000
WINDOW_MS = 34 * 60000
KNOWN_NEGATIVE_DAYS = {("RAREUSDT", "2026-11-23"), ("DOLOUSDT", "2026-11-29")}
BOOK_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})_([A-Z0-9]+USDT)_ob200\.data\.zip")


def paired_archives(root: Path):
    pairs = []
    for book in root.glob("*/*_ob200.data.zip"):
        match = BOOK_NAME.fullmatch(book.name)
        if not match or book.is_symlink() or not book.is_file():
            continue
        day, symbol = match.groups()
        if book.parent.name != symbol or (symbol, day) in KNOWN_NEGATIVE_DAYS:
            continue
        trade = book.parent / f"{symbol}{day}.csv.gz"
        if trade.is_file() and not trade.is_symlink():
            pairs.append((trade.stat().st_size, symbol, day, trade, book))
    return sorted(pairs, key=lambda x: (-x[0], x[1], x[2]))


def file_hash(path):
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def offline_cache_miss(*args, **kwargs):
    raise FileNotFoundError("local official M1 cache unavailable")


def load_day(trade, symbol, day, start, end, cache_dir):
    from research.simulator_v2.cache import iter_cached_m1_chunks
    from research.simulator_v2.trade_range import import_local_trade_range, iter_pinned_trade_chunks
    try:
        chunks = tuple(iter_cached_m1_chunks(
            cache_dir=trade.parent / "official-m1-cache", symbol=symbol,
            start_ms=start, end_ms=end, latest_closed_boundary_ms=end,
            fetch_candles=offline_cache_miss,
        ))
        return chunks, "CACHED_OFFICIAL_M1"
    except FileNotFoundError:
        proofs = import_local_trade_range(
            archive_dir=trade.parent, cache_dir=cache_dir, symbol=symbol,
            start_day=date.fromisoformat(day), days=1, latest_closed_boundary_ms=end,
        )
        return tuple(iter_pinned_trade_chunks(
            cache_dir=cache_dir, symbol=symbol, proofs=proofs,
            latest_closed_boundary_ms=end,
        )), "TRADE_DERIVED_M1"


def source_candidates(chunks, symbol, day, tick, end):
    from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
    from research.simulator_v2.session import VirtualReplaySession
    from terminal.paper.ikigai_box_plan import approved_first_grid

    session = VirtualReplaySession(
        simulation_run_id=f"box-screen-{symbol}-{day}", symbol=symbol,
        initial_balance=Decimal("5000"), execution_mode="HISTORICAL_L2",
        taker_fee_rate=Decimal("0.0006"), maker_fee_rate=Decimal("0.0006"),
        ikigai_scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
    )
    from collections import deque
    recent = deque(maxlen=30)
    seen, candidates = set(), []
    for chunk in chunks:
        for candle in chunk.candles:
            session.step(candle)
            recent.append(candle.close * candle.volume)
            for observation in session.ikigai_scanner.observations:
                if observation.formation_id in seen:
                    continue
                seen.add(observation.formation_id)
                assert observation.available_at_ms == session.virtual_time_ms
                if observation.available_at_ms + WINDOW_MS > end:
                    continue
                form = observation.formation
                try:
                    prices, _ = approved_first_grid(
                        direction=form.direction,
                        frozen_f1=Decimal(str(form.fibonacci_1_0)),
                        frozen_f1618=Decimal(str(form.fibonacci_1_618)),
                        tick_size=tick,
                    )
                except ValueError:
                    continue
                candidates.append((sum(recent, Decimal(0)), observation, prices))
    # Prior activity only, deterministic tie break. No exit outcome ranking.
    return sorted(candidates, key=lambda x: (-x[0], x[1].available_at_ms, x[1].formation_id))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_root", type=Path)
    parser.add_argument("--max-days", type=int, default=6, choices=range(1, 9))
    parser.add_argument("--max-sweeps", type=int, default=6, choices=range(1, 9))
    args = parser.parse_args()
    pairs = paired_archives(args.archive_root)
    print("PAIR_INVENTORY", [(symbol, day, size) for size, symbol, day, _, _ in pairs], flush=True)
    if not pairs:
        return

    # Same read-only public instrument registry as the historical PAPER runner.
    # No account credentials, private API, runtime, or actual orders.
    import requests
    from terminal.market_data.instrument_registry import InstrumentRegistry
    from research.simulator_v2.box_historical_market import sweep_pinned_box_impulse
    with requests.Session() as http:
        registry = InstrumentRegistry(http)
        registry.refresh()
    attempted = 0
    with TemporaryDirectory(prefix="box-source-screen-") as directory:
        for _, symbol, day, trade, book in pairs[:args.max_days]:
            if attempted >= args.max_sweeps:
                break
            instrument = registry.get(symbol)
            if instrument is None:
                print("SKIP", symbol, day, "CURRENT_TICK_UNAVAILABLE", flush=True)
                continue
            tick = instrument.tick_size
            start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)
            end = start + DAY_MS
            try:
                chunks, m1_source = load_day(
                    trade, symbol, day, start, end, Path(directory) / symbol / day,
                )
                candidates = source_candidates(chunks, symbol, day, tick, end)
            except (ValueError, FileNotFoundError) as error:
                print("SKIP", symbol, day, str(error), flush=True)
                continue
            print("SOURCE_COUNT", symbol, day, m1_source, len(candidates), flush=True)
            if not candidates:
                continue
            # At most one source per day in this bounded discovery pass.
            activity, obs, prices = candidates[0]
            cut = obs.available_at_ms
            trade_sha, book_sha = file_hash(trade), file_hash(book)
            print("SCREEN_SOURCE", {
                "symbol": symbol, "day": day, "formation_id": obs.formation_id,
                "source_close_ms": cut, "direction": obs.formation.direction,
                "p1": str(prices[0]), "p4": str(prices[-1]),
                "tick_size_current_modeled": str(tick), "prior_notional_proxy": str(activity),
                "m1_source": m1_source, "m1_sha256": [c.sha256 for c in chunks],
                "trade_sha256": trade_sha, "book_sha256": book_sha,
            }, flush=True)
            attempted += 1
            try:
                result = sweep_pinned_box_impulse(
                    trade_path=trade, trade_sha256=trade_sha, book_path=book, book_sha256=book_sha,
                    symbol=symbol, direction=obs.formation.direction,
                    known_after_ms=cut, end_exclusive_ms=cut + WINDOW_MS,
                    p1=prices[0], p4=prices[-1],
                )
            except ValueError as error:
                print("SCREEN_UNPROVEN", symbol, day, str(error), flush=True)
                continue
            matches = result.pop("first_matching_cuts")
            print("SCREEN_RESULT", result, flush=True)
            if result["matching_cuts"]:
                print("FIRST_MATCH", matches[0], flush=True)
                print("FEATURE_MATCH_ONLY_NO_TRADING_AUTHORITY", flush=True)
                return
    print("NO_FEATURE_MATCH_IN_BOUNDED_SAMPLE", attempted, flush=True)


if __name__ == "__main__":
    main()
