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
    HistoricalBoxSources, load_pinned_box_market_window, observe_pinned_box_impulse_cut,
    sweep_pinned_box_impulse,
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

    def historical_cut(self, prints, *, book_sha="0" * 64):
        rows = [
            {"timestamp": str(D(BEGIN + offset) / 1000), "symbol": SYMBOL,
             "side": side, "size": size, "price": price, "trdMatchID": str(i)}
            for i, (offset, side, price, size) in enumerate(prints)
        ]
        path = write_archive(self.raw, list(reversed(rows)))
        return observe_pinned_box_impulse_cut(
            trade_path=path, trade_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            book_path=self.book, book_sha256=book_sha,
            symbol=SYMBOL, direction="SHORT", cut_ms=BEGIN + 20_000,
        )

    def test_sparse_exact_cut_keeps_missing_half_unknown_and_excludes_future(self):
        for prints, counts in (
            ([(20_000, "Sell", "99", "2")], (0, 0)),
            ([(19_000, "Buy", "101", "1"), (20_000, "Sell", "99", "2")], (0, 1)),
        ):
            with self.subTest(counts=counts):
                result = self.historical_cut(prints)
                self.assertEqual(result["status"], "ARCHIVE_FLOW_UNKNOWN")
                self.assertEqual((result["first_prints"], result["second_prints"]), counts)
                self.assertIsNone(result["directional_wave"])
                self.assertIs(result["book_evaluated"], False)
                self.assertIs(result["trading_authorized"], False)
        from research.simulator_v2.taker_flow_archive import pinned_taker_window
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            pinned_taker_window(
                self.trade_path, symbol=SYMBOL, sha256="0" * 64,
                start_ms=BEGIN, end_ms=BEGIN + 20_000,
            )

    def test_wrong_direction_and_ambiguous_print_order_do_not_create_receipt(self):
        result = self.historical_cut([
            (1000, "Buy", "101", "1"), (11_000, "Buy", "101", "2"),
            (19_000, "Buy", "102", "3"),
        ])
        self.assertEqual(result["status"], "ARCHIVE_DIRECTION_NOT_CONFIRMED")
        self.assertIs(result["directional_wave"], False)
        self.assertIs(result["book_evaluated"], False)
        result = self.historical_cut([
            (1000, "Buy", "101", "1"), (11_000, "Sell", "100", "3"),
            (11_000, "Sell", "99", "3"),
        ])
        self.assertEqual(result["status"], "ARCHIVE_PRINT_ORDER_UNKNOWN")
        self.assertIsNone(result["directional_wave"])

    def test_exact_cut_uses_shared_direction_and_fixed_level_recovery(self):
        prints = [
            (1100, "Buy", "101", "1"), (11_100, "Buy", "101", "1"),
            (14_100, "Sell", "100", "3"), (17_100, "Sell", "99", "3"),
        ]
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                frames = []
                # Quiet interval after the first recovery: no update IDs
                # were lost. Native measurement accepts this 6s pause.
                offsets = [t for t in range(-5000, 20_000, 1000)
                           if not 4000 <= t <= 8000]
                for i, offset in enumerate(offsets):
                    asks = [[str(p), "10"] for p in range(101, 106)] if i == 0 else []
                    bids = [["99", "10"]] if i == 0 else []
                    if offset == 2000:
                        asks = [["101", "9"]]
                    elif offset == 12_000:
                        asks = [["101", "9" if recovery else "8"]]
                    elif recovery and offset in (3000, 13_000):
                        asks = [["101", "10"]]
                    if offset == 14_000:
                        bids = [["100", "10"]]
                    elif offset == 17_000:
                        bids = [["100", "0"]]
                    stamp = BEGIN + offset
                    frames.append({
                        "topic": "orderbook.200.BTCUSDT",
                        "type": "snapshot" if i == 0 else "delta",
                        "ts": stamp, "cts": stamp,
                        "data": {"s": SYMBOL, "u": 10+i, "seq": 20+i,
                                 "b": bids, "a": asks},
                    })
                payload = "".join(json.dumps(frame) + "\n" for frame in frames).encode()
                self.book.write_bytes(payload)
                result = self.historical_cut(prints, book_sha=hashlib.sha256(payload).hexdigest())
                self.assertIs(result["directional_wave"], True)
                self.assertIs(result["book_evaluated"], True)
                self.assertEqual(result["book_gap_policy"], "NATIVE_SPARSE_CONSECUTIVE")
                self.assertIs(result["repeated_recovery"], recovery)
                self.assertEqual(result["status"], "ARCHIVE_FEATURES_MATCH" if recovery
                                 else "ARCHIVE_ABSORPTION_NOT_CONFIRMED")
                self.assertIs(result["receive_time_proven"], False)
                self.assertIs(result["capture_completeness_proven"], False)
                self.assertIs(result["live_entry_evidence"], False)
                self.assertIs(result["trading_authorized"], False)
                self.assertEqual(result["execution_effect"], "NONE")

                # The same positive/negative fixture, evaluated causally at
                # each observed market event, must retain the exact-cut policy.
                args = dict(
                    trade_path=self.trade_path,
                    trade_sha256=hashlib.sha256(self.trade_path.read_bytes()).hexdigest(),
                    book_path=self.book, book_sha256=hashlib.sha256(payload).hexdigest(),
                    symbol=SYMBOL, direction="SHORT", known_after_ms=BEGIN - 2000,
                    end_exclusive_ms=BEGIN + 21_000, p1=D("98"), p4=D("102"),
                )
                sweep = sweep_pinned_box_impulse(**args)
                self.assertEqual(sweep["book_gap_policy"], "NATIVE_SPARSE_CONSECUTIVE")
                self.assertEqual(sweep["print_count"], len(prints))
                self.assertEqual(sweep["sampled_cuts"], sum(sweep["status_counts"].values()))
                self.assertEqual(sweep["matching_cuts"] > 0, recovery)
                self.assertIs(sweep["trading_authorized"], False)
                for match in sweep["first_matching_cuts"]:
                    self.assertGreater(match["start_ms"], args["known_after_ms"])
                    self.assertLess(match["quote_available_at_ms"], match["end_exclusive_ms"])
                    exact = observe_pinned_box_impulse_cut(
                        **{k: args[k] for k in ("trade_path", "trade_sha256", "book_path",
                                               "book_sha256", "symbol", "direction")},
                        cut_ms=match["end_exclusive_ms"],
                    )
                    self.assertEqual(exact["status"], "ARCHIVE_FEATURES_MATCH")
                snapshot = {
                    "pattern": "IKIGAI_BOX", "identity": {"symbol": SYMBOL},
                    "decision_time_ms": args["known_after_ms"],
                    "plan": {
                        "direction": "SHORT", "limit_prices": ["98", "99", "100", "102"],
                        "limit_quantities": ["2"] * 4, "stop_price": "103",
                        "take_price": "90", "full_position": {"net_stop_loss": "25"},
                    },
                    "inputs": {
                        "tick_size": "0.1", "entry_fee_rate": "0.0006",
                        "stop_fee_rate": "0.0006", "target_fee_rate": "0.0006",
                    },
                }
                options = dict(frozen_snapshot=snapshot, normalized_quantity=D("2"),
                               remaining_loss_budget_usdt=D("20"))
                screened = sweep_pinned_box_impulse(**args, **options)
                self.assertNotIn("conditional_economics", sweep)
                self.assertEqual(screened["status_counts"], sweep["status_counts"])
                self.assertEqual(screened["matching_cuts"], sweep["matching_cuts"])
                economics = screened["conditional_economics"]
                self.assertEqual(economics["evaluated_cuts"], sweep["matching_cuts"])
                self.assertEqual(economics["status_counts"],
                                 {"ARCHIVE_CONDITIONAL_TERMS_MATCH": sweep["matching_cuts"]}
                                 if recovery else {})
                self.assertIs(economics["historical_budget_availability_proven"], False)
                if recovery:
                    self.assertEqual(economics["first_terms_match"],
                                     screened["first_matching_cuts"][0])
                    rejected = sweep_pinned_box_impulse(
                        **args, **{**options, "remaining_loss_budget_usdt": D("1")})
                    self.assertEqual(rejected["conditional_economics"]["status_counts"],
                                     {"ARCHIVE_RISK_REJECTED": sweep["matching_cuts"]})
                    self.assertIsNone(rejected["conditional_economics"]["first_terms_match"])
                    with self.assertRaisesRegex(ValueError, "matching frozen economics"):
                        sweep_pinned_box_impulse(**args, frozen_snapshot=snapshot)
                    with self.assertRaisesRegex(ValueError, "matching frozen economics"):
                        sweep_pinned_box_impulse(**{**args, "p1": D("97")}, **options)
                    outside = sweep_pinned_box_impulse(**{**args, "p1": D("101"), "p4": D("103")})
                    self.assertEqual(outside["matching_cuts"], 0)
                    self.assertEqual(outside["status_counts"]["ARCHIVE_OUTSIDE_FROZEN_ENVELOPE"],
                                     sweep["matching_cuts"])

                    # Extend the same original synthetic source beyond the
                    # decision; a later book can fill and a later SELL print
                    # strictly through TAKE closes the existing virtual bracket.
                    from research.simulator_v2.box_historical_market import (
                        replay_first_archived_box_impulse,
                    )
                    frames.append({
                        "topic": "orderbook.200.BTCUSDT", "type": "delta",
                        "ts": BEGIN + 21_000, "cts": BEGIN + 21_000,
                        "data": {"s": SYMBOL, "u": frames[-1]["data"]["u"] + 1,
                                 "seq": frames[-1]["data"]["seq"] + 1,
                                 "b": [["100", "10"]], "a": []},
                    })
                    payload = "".join(json.dumps(frame) + "\n" for frame in frames).encode()
                    self.book.write_bytes(payload)
                    book_sha = hashlib.sha256(payload).hexdigest()
                    self.historical_cut(
                        prints + [(22_000, "Sell", "89", "3")],
                        book_sha=book_sha,
                    )
                    replay_args = {
                        **args, "trade_sha256": hashlib.sha256(
                            self.trade_path.read_bytes()).hexdigest(),
                        "book_sha256": book_sha, "end_exclusive_ms": BEGIN + 23_000,
                        **options, "initial_balance": D("1000"),
                        "simulation_run_id": "archive_box_test",
                    }
                    replay = replay_first_archived_box_impulse(**replay_args)
                    self.assertEqual(replay["status"], "VIRTUAL_CLOSED_CONDITIONAL")
                    self.assertEqual(replay["exit_reason"], "TAKE_FILLED")
                    entry_fill, exit_fill = replay["virtual_fills"]
                    self.assertGreater(entry_fill["time_ms"], replay["decision_ms"])
                    self.assertEqual(exit_fill["time_ms"], BEGIN + 22_000)
                    self.assertEqual(exit_fill["price"], "90")
                    expected = ((D(entry_fill["price"]) - D(exit_fill["price"])) * D("2")
                                - D(entry_fill["fee"]) - D(exit_fill["fee"]))
                    self.assertEqual(D(replay["closed_net_pnl_usdt"]), expected)
                    self.assertIs(replay["actual_fill_proven"], False)
                    self.assertIs(replay["historical_admission_proven"], False)
                    self.assertIs(replay["loss_cap_exceeded"], False)
                    rejected_replay = replay_first_archived_box_impulse(
                        **{**replay_args, "remaining_loss_budget_usdt": D("1")})
                    self.assertEqual(rejected_replay["status"],
                                     "NO_SAMPLED_CONDITIONAL_TERMS_MATCH")
                    self.assertEqual(rejected_replay["virtual_fills"], [])
                    self.assertIsNone(rejected_replay["closed_net_pnl_usdt"])

    def test_archive_sparse_policy_keeps_fences_and_clears_stale_credit(self):
        from robot_entry_flow_evidence import TakerPrint
        from research.simulator_v2.box_historical_market import _archived_cut_absorption
        from terminal.market_data.sustained_absorption import ReconstructedBook

        # A first opposing print depletes the fixed level. The recovery
        # arrives after a 6s pause; no recovery credit may cross that pause.
        offsets = (-1000, 2000, 8000, 9000, 12_000, 13_000, 19_000)
        books = tuple(ReconstructedBook(
            SYMBOL, 0, i+10, BEGIN+t, BEGIN+t,
            # The shared native measurement requires five fixed bid levels.
            ((D("100"), D(q)),) + tuple((D(price), D("10")) for price in range(99, 95, -1)),
            ((D("102"), D("10")),),
        ) for i, (t, q) in enumerate(zip(offsets, ("10","6","10","10","6","10","10"))))
        prints = tuple(TakerPrint(SYMBOL, str(i), BEGIN+t, "Sell", D("100"), D("4"))
                       for i, t in enumerate((1000, 11_000)))

        def run(states, trades=prints):
            return _archived_cut_absorption({
                "symbol": SYMBOL, "direction": "LONG", "start_ms": BEGIN,
                "end_exclusive_ms": BEGIN + 20_000,
                "receive_time_proven": False, "capture_completeness_proven": False,
                "live_entry_evidence": False, "trading_authorized": False,
                "execution_effect": "NONE",
            }, states, trades)

        actual = run(books)
        self.assertEqual(actual["status"], "ARCHIVE_ABSORPTION_NOT_CONFIRMED")
        self.assertIs(actual["repeated_recovery"], False)
        self.assertIs(actual["trading_authorized"], False)
        self.assertIs(actual["capture_completeness_proven"], False)
        for invalid in (
            books[:2] + books[3:],  # skipped update ID, not quiet tape
            (replace(books[0], event_ms=BEGIN-2001, available_at_ms=BEGIN-2001),) + books[1:],
            books[:-1],  # stale closing quote
            books[:-1] + (replace(books[-1], available_at_ms=BEGIN+20_001),),
            books[:2] + (replace(books[2], event_ms=BEGIN+1000, available_at_ms=BEGIN+1000),) + books[3:],
        ):
            with self.subTest(states=invalid):
                self.assertEqual(run(invalid)["status"], "ARCHIVE_BOOK_UNPROVEN")
        self.assertEqual(run(books, (prints[0], prints[0]))["status"], "ARCHIVE_BOOK_UNPROVEN")

    def test_event_sweep_sparse_tape_keeps_unknown_and_validates_book(self):
        path = write_archive(self.raw, [{
            "timestamp": str(D(BEGIN + 21_000) / 1000), "symbol": SYMBOL,
            "side": "Buy", "size": "1", "price": "101", "trdMatchID": "only",
        }])
        frames = [
            {"topic": "orderbook.200.BTCUSDT",
             "type": "snapshot" if i == 0 else "delta",
             "ts": stamp, "cts": stamp,
             "data": {"s": SYMBOL, "u": 10+i, "seq": 20+i,
                      "b": [["100", "3"]], "a": [["101", "3"]]}}
            for i, stamp in enumerate((BEGIN, BEGIN + 22_000))
        ]
        payload = "".join(json.dumps(frame) + "\n" for frame in frames).encode()
        self.book.write_bytes(payload)
        args = dict(
            trade_path=path, trade_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            book_path=self.book, book_sha256=hashlib.sha256(payload).hexdigest(),
            symbol=SYMBOL, direction="SHORT", known_after_ms=BEGIN,
            end_exclusive_ms=BEGIN + 23_000, p1=D("99"), p4=D("102"),
        )
        result = sweep_pinned_box_impulse(**args)
        self.assertEqual(result["book_frames"], 2)
        self.assertEqual(result["sampled_cuts"], 2)
        self.assertEqual(result["status_counts"], {"ARCHIVE_FLOW_UNKNOWN": 2})
        self.assertEqual(result["matching_cuts"], 0)
        self.assertIs(result["capture_completeness_proven"], False)
        with self.assertRaisesRegex(ValueError, "SHA mismatch"):
            sweep_pinned_box_impulse(**{**args, "book_sha256": "0"*64})


    def test_wave_is_invariant_or_unknown_under_tied_print_permutations(self):
        from robot_entry_flow_evidence import TakerPrint
        from research.simulator_v2.box_historical_market import _archived_cut_flow
        from itertools import permutations

        def evaluate(rows, direction):
            prints = tuple(TakerPrint(SYMBOL, str(i), BEGIN + offset,
                                      side, D(price), D(size))
                           for i, (offset, side, price, size) in enumerate(rows))
            return _archived_cut_flow(
                prints, symbol=SYMBOL, direction=direction, cut_ms=BEGIN+20_000,
                trade_sha256="0"*64, book_sha256="0"*64,
            )

        for direction, side, opposite, opening, middle, closing in (
            ("LONG", "Buy", "Sell", ("98", "99"), ("100", "101"), ("102", "103")),
            ("SHORT", "Sell", "Buy", ("102", "103"), ("100", "101"), ("98", "99")),
        ):
            previous = [(1000, opposite, "100", "1"), (1000, opposite, "101", "1")]
            groups = [
                [(11_000, side, p, "3") for p in opening],
                [(15_000, side, p, "3") for p in middle],
                [(19_000, side, p, "3") for p in closing],
            ]
            for ordered in permutations(groups[1]):
                for endpoints in (groups[0]+groups[2], list(reversed(groups[0]))+list(reversed(groups[2]))):
                    result = evaluate(previous+endpoints[:2]+list(ordered)+endpoints[2:], direction)
                    self.assertIs(result["directional_wave"], True)
            wrong = previous + [(11_000, opposite, "100", "3"),
                                (19_000, opposite, "99", "3"),
                                (19_000, opposite, "101", "3")]
            result = evaluate(wrong, direction)
            self.assertIs(result["directional_wave"], False)
            self.assertEqual(result["status"], "ARCHIVE_DIRECTION_NOT_CONFIRMED")
            ambiguous = previous + [(15_000, side, "99", "3"),
                                    (15_000, side, "101", "3")]
            result = evaluate(ambiguous, direction)
            self.assertIsNone(result["directional_wave"])
            self.assertEqual(result["status"], "ARCHIVE_PRINT_ORDER_UNKNOWN")


class ArchivedBoxImpulseTermsTests(TestCase):
    def preview(self, direction="LONG", price="98", budget="20", quantity="2",
                **cut_updates):
        from research.simulator_v2.box_historical_market import (
            preview_archived_box_impulse_terms,
        )
        long = direction == "LONG"
        snapshot = {
            "pattern": "IKIGAI_BOX", "identity": {"symbol": SYMBOL},
            "decision_time_ms": BEGIN,
            "plan": {
                "direction": direction,
                "limit_prices": ["100", "99", "98", "97"] if long
                                else ["100", "101", "102", "103"],
                "limit_quantities": ["2"] * 4,
                "stop_price": "96" if long else "104",
                "take_price": "104.5" if long else "95.5",
                "full_position": {"net_stop_loss": "25"},
            },
            "inputs": {
                "tick_size": "0.1", "entry_fee_rate": "0.0006",
                "target_fee_rate": "0.0006", "stop_fee_rate": "0.0006",
            },
        }
        cut = {
            "symbol": SYMBOL, "direction": direction,
            "status": "ARCHIVE_FEATURES_MATCH", "directional_wave": True,
            "repeated_recovery": True, "adverse_quote_break": False,
            "minimum_depth_notional": "100", "start_ms": BEGIN + 1,
            "end_exclusive_ms": BEGIN + 20_001, "quote_available_at_ms": BEGIN + 20_000,
            "quote_price": price, "live_entry_evidence": False,
            "trading_authorized": False, "execution_effect": "NONE",
            **cut_updates,
        }
        return preview_archived_box_impulse_terms(
            snapshot=snapshot, cut=cut, quantity=D(quantity),
            maximum_allowed_loss_usdt=D(budget),
        )

    def test_native_rr_rejection_and_conditional_terms_in_both_directions(self):
        for direction, better in (("LONG", "98"), ("SHORT", "102")):
            with self.subTest(direction=direction):
                rejected = self.preview(direction, price="100")
                self.assertEqual(rejected["status"], "ARCHIVE_RR_REJECTED")
                valid = self.preview(direction, price=better)
                self.assertEqual(valid["status"], "ARCHIVE_CONDITIONAL_TERMS_MATCH")
                self.assertGreaterEqual(D(valid["net_rr"]), D("2"))
                self.assertLessEqual(D(valid["loss_bound_usdt"]), D("20"))
                self.assertIs(valid["trading_authorized"], False)
                self.assertIs(valid["live_entry_evidence"], False)
                self.assertEqual(valid["execution_effect"], "NONE")

    def test_budget_and_frozen_envelope_remain_binding(self):
        self.assertEqual(self.preview(budget="1")["status"], "ARCHIVE_RISK_REJECTED")
        self.assertEqual(self.preview(price="97")["status"],
                         "ARCHIVE_OUTSIDE_FROZEN_ENVELOPE")
        self.assertEqual(self.preview(quantity="2.1")["status"], "ARCHIVE_TERMS_UNPROVEN")
        self.assertEqual(self.preview(price="98.01")["status"], "ARCHIVE_TERMS_UNPROVEN")

    def test_unknown_or_future_market_evidence_does_not_produce_terms(self):
        for changes in (
            {"symbol": "OTHERUSDT"}, {"directional_wave": None},
            {"repeated_recovery": False}, {"minimum_depth_notional": "0"},
            {"quote_available_at_ms": BEGIN + 20_001},
            {"start_ms": BEGIN}, {"trading_authorized": True},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.preview(**changes)["status"], "ARCHIVE_TERMS_UNPROVEN")
