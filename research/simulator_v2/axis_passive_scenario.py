"""Offline AXISUSDT causal execution experiment; no PAPER or exchange authority."""
import argparse
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from research.simulator_v2.box_backtest import run_cached_box_trade_range
from research.simulator_v2.trade_range import (
    import_local_trade_range, iter_pinned_trade_chunks,
)
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.historical_orderbook import iter_pinned_orderbook_events
from research.simulator_v2.taker_flow_archive import iter_pinned_taker_events
from research.simulator_v2.causal_timeline import merge_market_events
from research.simulator_v2.historical_execution_flow import HistoricalExecutionFlowReplay

SYMBOL = "AXISUSDT"
DAY = date(2026, 10, 24)
TRADE_SHA = "dbf84d64cc2ba5eaa045ebb6a28f62535dcecceaccc5801232a14fe5ebfa4611"
BOOK_SHA = "db2f0aed3e745e7cfed5b03ce93d70a2d27d920838f837979b695ee01e1a21db"
START = 1792837800000
END = 1792846200000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_dir", type=Path)
    parser.add_argument("--tie-first", choices=("L2", "TRADE"), required=True)
    args = parser.parse_args()
    root = args.archive_dir
    with TemporaryDirectory(prefix="axis-passive-") as directory:
        cache = Path(directory)
        proofs = import_local_trade_range(
            archive_dir=root, cache_dir=cache, symbol=SYMBOL,
            start_day=DAY, days=1, latest_closed_boundary_ms=1792886400000,
        )
        if len(proofs) != 1 or proofs[0].raw_archive_sha256 != TRADE_SHA:
            raise ValueError("unexpected trade archive identity")
        events = merge_market_events(
            iter_pinned_orderbook_events(
                root / "2026-10-24_AXISUSDT_ob200.data.zip", symbol=SYMBOL,
                depth=200, sha256=BOOK_SHA, end_exclusive_ms=END),
            iter_pinned_taker_events(
                root / "AXISUSDT2026-10-24.csv.gz", symbol=SYMBOL,
                sha256=TRADE_SHA, start_ms=START, end_ms=END),
            tie_first=args.tie_first,
        )
        chunks = tuple(iter_pinned_trade_chunks(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=1792886400000,
        ))
        replay = HistoricalExecutionFlowReplay(events, end_ms=END, history=chunks)
        result = run_cached_box_trade_range(
            cache_dir=cache, symbol=SYMBOL, proofs=proofs,
            latest_closed_boundary_ms=1792886400000,
            simulation_run_id="axis-passive", initial_balance=D("1000"),
            start_ms=START, end_inclusive_ms=END-60000,
            scanner_config=IkigaiScannerConfig(timeframes=("5m",)),
            terms=BoxSimulationRiskTerms(
                D("0.0001"), D("996"), D("1"), D("1"),
                D("300"), D("30"), D("0.0006"), D("0.0006"),
                D("0"), D("0")),
            historical_execution=replay,
            execution_mode="HISTORICAL_L2",
        )
        if not replay.decisions or result.admitted_box_candidates != 1:
            raise RuntimeError("native execution candidate was not observed")
        print(json.dumps({
            "namespace": "SIMULATION", "tie_first": args.tie_first,
            "source_candidate_id": replay.candidate_id,
            "processed_events": replay.processed,
            "decisions": replay.decisions,
            "result": result.to_payload(),
        }, default=str, sort_keys=True))


if __name__ == "__main__":
    main()
