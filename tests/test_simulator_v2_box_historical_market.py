"""Historical inputs remain separate from OHLC execution and live authority."""
from dataclasses import replace
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from research.simulator_v2.box_backtest import run_cached_box_trade_range
from research.simulator_v2.box_historical_market import (
    HistoricalBoxSources, load_pinned_box_market_window,
)
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.trade_range import import_local_trade_range
from tests.test_simulator_v2_box_lifecycle import terms
from tests.test_simulator_v2_trade_archive import END, START, UTC_DAY, records, write_archive

M = 60_000
SYMBOL = "BTCUSDT"
BEGIN = START + 120 * M


def write_book(path, *, stale=False, gap=False):
    frames = []
    for i, stamp in enumerate((BEGIN - 1, BEGIN + M - (500 if stale else 5),
                               BEGIN + M, BEGIN + 2 * M - 5, BEGIN + 3 * M - 5)):
        frames.append({
            "topic": "orderbook.50.BTCUSDT",
            "type": "snapshot" if i == 0 else "delta",
            "ts": stamp, "cts": stamp - 1,
            "data": {"s": SYMBOL, "u": 10 + i + (1 if gap and i else 0),
                     "seq": 20 + i, "b": [["100", str(i + 1)]],
                     "a": [["101", "3"]]},
        })
    payload = "".join(json.dumps(frame) + "\n" for frame in frames).encode()
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


class HistoricalBoxMarketTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.raw = root / "raw"
        self.raw.mkdir()
        self.trade_path = write_archive(self.raw, list(reversed(records())))
        self.cache = root / "cache"
        self.proofs = import_local_trade_range(
            archive_dir=self.raw, cache_dir=self.cache, symbol=SYMBOL,
            start_day=UTC_DAY, days=1, latest_closed_boundary_ms=END,
        )
        self.book = root / "book.jsonl"
        self.sources = HistoricalBoxSources(
            self.raw, self.book, write_book(self.book), 50, 100,
        )

    def load(self, sources=None):
        return load_pinned_box_market_window(
            sources=sources or self.sources, symbol=SYMBOL, proofs=self.proofs,
            start_ms=BEGIN, end_ms=BEGIN + 3*M, latest_closed_boundary_ms=END,
        )

    def test_strictly_prior_book_and_original_taker_sides(self):
        window = self.load()
        self.assertEqual(len(window.minutes), 3)
        self.assertEqual([m.book_age_ms for m in window.minutes], [5, 5, 5])
        self.assertEqual(window.minutes[0].book.update_id, 11)
        self.assertEqual(window.minutes[1].book.update_id, 13)
        self.assertEqual([p.side for p in window.minutes[0].prints], ["Buy", "Sell"])
        self.assertEqual(window.minutes[0].prints[0].size_base, D("1"))
        self.assertEqual(window.provenance()["print_count"], 6)
        for key in ("receive_time_proven", "capture_completeness_proven",
                    "liquidation_coverage_proven", "live_entry_evidence"):
            self.assertIs(window.provenance()[key], False)

    def test_missing_stale_tampered_or_gap_source_blocks(self):
        with self.assertRaisesRegex(ValueError, "SHA mismatch"):
            self.load(replace(self.sources, orderbook_sha256="0"*64))
        stale = write_book(self.book, stale=True)
        with self.assertRaisesRegex(ValueError, "missing or stale"):
            self.load(replace(self.sources, orderbook_sha256=stale))
        gap = write_book(self.book, gap=True)
        with self.assertRaisesRegex(ValueError, "update ID gap"):
            self.load(replace(self.sources, orderbook_sha256=gap))
        write_book(self.book)
        self.trade_path.unlink()
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            self.load()

    def test_existing_box_runner_reports_only_same_window_provenance(self):
        args = dict(
            cache_dir=self.cache, symbol=SYMBOL, proofs=self.proofs,
            latest_closed_boundary_ms=END, initial_balance=D("1000"),
            simulation_run_id="history_market",
            start_ms=BEGIN, end_inclusive_ms=BEGIN + 2*M,
            scanner_config=IkigaiScannerConfig(window_bars=50, timeframes=("1m",)),
            terms=terms(),
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            baseline = run_cached_box_trade_range(**args)
            joined = run_cached_box_trade_range(**args, historical_sources=self.sources)
        self.assertEqual(joined.report.virtual_fills, baseline.report.virtual_fills)
        self.assertEqual(joined.report.total_net_pnl, baseline.report.total_net_pnl)
        self.assertEqual(joined.to_payload()["execution_model"],
                         baseline.to_payload()["execution_model"])
        self.assertNotIn("historical_market", baseline.to_payload())
        evidence = joined.to_payload()["historical_market"]
        self.assertEqual(evidence["minute_count"], 3)
        self.assertEqual(evidence["execution_effect"], "NONE_EXISTING_OHLC_MODEL")
        self.assertEqual(evidence["raw_trade_archive_sha256"],
                         self.proofs[0].raw_archive_sha256)
        self.assertIs(evidence["live_entry_evidence"], False)
