from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tests.test_telegram_delivery  # existing offline config/API stubs
import main
import signal_memory


class DualTimeframeScannerContractTests(unittest.TestCase):
    def test_scanner_lookahead_overlaps_only_next_symbol_and_keeps_order(self):
        from threading import Event
        import pandas as pd
        from analyzer.candles import (
            ScannerCandleLookahead, load_scanner_candles,
        )
        bucket = 60_000_000
        frame = pd.DataFrame({"time": [bucket - 300_000 * i for i in range(199, -1, -1)]})
        fetched = Event()
        calls = []

        def fetch(state, symbol, limit):
            calls.append(("prefetch", symbol, limit))
            fetched.set()
            return bucket + 100, bucket + 300, frame

        def fallback(symbol, timeframe, limit):
            calls.append(("ordinary", symbol, limit))
            return frame.copy()

        seen = []

        def analyze(symbol, *, timeframe):
            cutoff = bucket + (10 if symbol == "AAAUSDT" else 500)
            loaded = load_scanner_candles(symbol, timeframe, 200, cutoff, fallback=fallback)
            seen.append(loaded)
            if symbol == "AAAUSDT":
                self.assertTrue(fetched.wait(2), "next public read did not overlap current analysis")
            return {"symbol": symbol, "result": None, "data": None}

        with (
            patch.object(ScannerCandleLookahead, "_fetch", fetch),
            patch.object(main, "MAX_SYMBOLS", None),
            patch.object(main, "get_symbols", return_value=["AAAUSDT", "BBBUSDT"]),
            patch.object(main, "analyze_symbol", side_effect=analyze),
            patch.object(main, "send_message"),
            patch("horn_scanner.horn_observation_enabled", return_value=False),
            patch("mirror_scanner.mirror_observation_enabled", return_value=False),
            patch("horn_scanner.write_progress"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            main.run_scan_pass()
        self.assertEqual(len(seen), 2)
        self.assertIsNot(seen[0], frame)
        self.assertIs(seen[1], frame)
        self.assertEqual(calls, [("ordinary", "AAAUSDT", 200), ("prefetch", "BBBUSDT", 200)])

    def test_scanner_lookahead_refuses_old_crossed_gapped_or_failed_source(self):
        from concurrent.futures import Future
        from unittest.mock import Mock
        import pandas as pd
        from analyzer.candles import ScannerCandleLookahead
        bucket = 60_000_000
        frame = pd.DataFrame({"time": [bucket - 300_000 * i for i in range(199, -1, -1)]})
        gapped = frame.copy()
        gapped.loc[198, "time"] -= 300_000
        for label, sample, cutoff, wanted in (
            ("old", (bucket + 1, bucket + 100, frame), bucket + 3000, "AAAUSDT"),
            ("rollover", (bucket - 100, bucket + 100, frame), bucket + 500, "AAAUSDT"),
            ("future", (bucket + 600, bucket + 700, frame), bucket + 500, "AAAUSDT"),
            ("gap", (bucket + 100, bucket + 200, gapped), bucket + 500, "AAAUSDT"),
            ("empty", (bucket + 100, bucket + 200, frame.iloc[:0]), bucket + 500, "AAAUSDT"),
            ("wrong symbol", (bucket + 100, bucket + 200, frame), bucket + 500, "BBBUSDT"),
        ):
            with self.subTest(label=label):
                state = ScannerCandleLookahead()
                future = Future()
                future.set_result(sample)
                state.pending = (wanted, 200, future)
                fallback = Mock(return_value=frame.copy())
                try:
                    self.assertIs(state.load("AAAUSDT", "5", 200, cutoff, fallback), fallback.return_value)
                    fallback.assert_called_once_with("AAAUSDT", "5", 200)
                    self.assertIsNone(state.pending)
                    if label == "empty":
                        self.assertTrue(state.disabled)
                finally:
                    state.close()

    def test_each_symbol_runs_only_5m_discovery(self):
        calls: list[tuple[str, str]] = []
        progress = []

        def analyze(symbol, *, timeframe):
            calls.append((symbol, timeframe))
            return {"symbol": symbol, "result": None, "data": None}

        with patch.object(main, "MAX_SYMBOLS", None), \
                patch.object(main, "get_symbols", return_value=["AAAUSDT", "BBBUSDT"]), \
                patch.object(main, "analyze_symbol", side_effect=analyze), \
                patch.object(main, "send_message"), \
                contextlib.redirect_stdout(io.StringIO()):
            main.run_scan_pass(progress_observer=progress.append)

        self.assertEqual(calls, [
            ("AAAUSDT", "5"),
            ("BBBUSDT", "5"),
        ])

        self.assertEqual(
            [(p["timeframe"], p["symbols_done"], p["timeframes_done"],
              p["timeframes_total"], p["status"]) for p in progress],
            [("5", 1, 1, 2, "RUNNING"), ("5", 2, 2, 2, "COMPLETE")],
        )

    def test_ascending_and_legacy_share_diary_and_delivery_without_crossing_geometry(self):
        points = {"upper": [{"index": 10, "price": 110}],
                  "lower": [{"index": 20, "price": 95}]}
        legacy = {"pattern": "Falling Wedge", "timeframe": "5", "final_score": 80,
                  "scanner_formation_id": "legacy", "signal": {"approved": True}}
        ascending = {"pattern": "Ascending Triangle", "timeframe": "5", "final_score": 85,
                     "scanner_formation_id": "ascending", "signal": {"approved": True},
                     "geometry": {"candidate_points": points}}
        frame = object()
        source = {"symbol": "AAAUSDT", "data": None, "wedge_decision_candles": frame,
                  "result": legacy, "ascending_result": ascending,
                  "highs": ["legacy high"], "lows": ["legacy low"]}
        for executable in (False, True):
            with (
                self.subTest(executable=executable),
                patch.object(main, "MAX_SYMBOLS", None),
                patch.object(main.config, "TELEGRAM_TEST_MODE", False),
                patch.object(main, "get_symbols", return_value=["AAAUSDT"]),
                patch.object(main, "analyze_symbol", return_value=source),
                patch.object(main, "send_message"),
                patch("horn_scanner.horn_observation_enabled", return_value=False),
                patch("mirror_scanner.mirror_observation_enabled", return_value=False),
                patch("horn_scanner.write_progress"),
                patch("pattern_robot_integration.is_robot_executable_signal",
                      return_value=executable) as capability,
                patch.object(main, "record_scanner_diary_observation", autospec=True,
                             return_value=SimpleNamespace(setup_instance_id=None,
                                                          decision_event_id=None)) as diary,
                patch.object(main, "update_signal", return_value="NEW") as memory,
                patch.object(main, "record_telegram_delivery") as delivery,
                patch("analyzer.charts.create_chart") as chart,
                patch.object(main, "send_signal", return_value=True) as send,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main.run_scan_pass()
            capability.assert_called_once_with({**ascending, "symbol": "AAAUSDT"}, timeframe="5")
            patterns = ["Falling Wedge"] + (["Ascending Triangle"] if executable else [])
            self.assertEqual([c.kwargs["analysis_result"]["result"]["pattern"]
                              for c in diary.call_args_list], patterns)
            self.assertEqual([c.args[0]["pattern"] for c in memory.call_args_list], patterns)
            self.assertEqual([c.args[0]["pattern"] for c in send.call_args_list], patterns)
            self.assertEqual(delivery.call_count, len(patterns))
            if executable:
                self.assertEqual(diary.call_args.kwargs["analysis_result"]["highs"], points["upper"])
                self.assertEqual(diary.call_args.kwargs["analysis_result"]["lows"], points["lower"])
                chart.assert_called_once_with(frame, points["upper"], points["lower"], "AAAUSDT", ascending)
            else:
                chart.assert_not_called()

    def test_mirror_m1_is_auxiliary_only(self):
        primary = object()
        fine = object()
        raw = SimpleNamespace(iloc=[1, 2, 3])
        inputs = {"5": {"candles": primary, "wedge_result": None,
                        "horn_observation": None, "l_shape_observation": None}}
        with (
            patch("analyzer.candles.load_candles", return_value=raw) as load,
            patch("mirror_scanner.closed_rows", return_value=fine) as closed,
            patch("mirror_scanner.observe_mirror_levels",
                  return_value={"new_candidates": 1}) as observe,
            patch("mirror_scanner.send_mirror_notifications", return_value=1) as send,
        ):
            self.assertEqual(main.observe_mirror_symbol("AAAUSDT", inputs), (1, 1, 0))
            load.assert_called_once_with("AAAUSDT", "1", main.config.CANDLE_LIMIT)
            closed.assert_called_once_with([1, 2], "1")
            observe.assert_called_once_with(
                "AAAUSDT", primary, timeframe="5", wedge_result=None,
                horn_observation=None, l_shape_observation=None, fine_candles=fine,
            )
            send.assert_called_once_with(
                "AAAUSDT", "5", test_mode=main.config.TELEGRAM_TEST_MODE,
            )
            load.reset_mock()
            observe.reset_mock()
            send.reset_mock()
            self.assertEqual(main.observe_mirror_symbol("AAAUSDT", {"1": {}}), (0, 0, 0))
            load.assert_not_called()
            observe.assert_not_called()
            send.assert_not_called()

    def test_mirror_missing_auxiliary_m1_preserves_m5_discovery(self):
        inputs = {"5": {"candles": object(), "wedge_result": None,
                        "horn_observation": None, "l_shape_observation": None}}
        with (
            patch("analyzer.candles.load_candles", side_effect=OSError("unavailable")),
            patch("mirror_scanner.observe_mirror_levels", return_value=None) as observe,
        ):
            self.assertEqual(main.observe_mirror_symbol("AAAUSDT", inputs), (0, 0, 0))
            self.assertEqual(observe.call_count, 1)
            self.assertEqual(observe.call_args.kwargs["timeframe"], "5")
            self.assertIsNone(observe.call_args.kwargs["fine_candles"])

    def test_signal_memory_is_independent_by_symbol_timeframe_pattern_and_formation(self):
        signal = {
            "symbol": "AAAUSDT",
            "score": 80,
            "direction": "LONG",
            "pattern": "Falling Wedge",
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(
            signal_memory, "MEMORY_FILE", str(Path(folder) / "signals.json"),
        ):
            self.assertEqual(signal_memory.update_signal({
                **signal, "timeframe": "5", "formation_id": "A:B",
            }), "NEW")
            self.assertEqual(signal_memory.update_signal({
                **signal, "timeframe": "1", "formation_id": "A:B",
            }), "NEW")
            self.assertEqual(signal_memory.update_signal({
                **signal, "timeframe": "5", "formation_id": "C:D",
            }), "NEW")
            self.assertEqual(signal_memory.update_signal({
                **signal, "timeframe": "5", "formation_id": "A:B", "score": 86,
            }), "STRENGTHENING")

            memory = signal_memory.load_memory()

        self.assertIn("scanner:AAAUSDT:5:Falling Wedge:A:B", memory)
        self.assertIn("scanner:AAAUSDT:1:Falling Wedge:A:B", memory)
        self.assertIn("scanner:AAAUSDT:5:Falling Wedge:C:D", memory)
        self.assertEqual(
            memory["scanner:AAAUSDT:5:Falling Wedge:A:B"]["current_score"], 86,
        )
        self.assertEqual(
            memory["scanner:AAAUSDT:1:Falling Wedge:A:B"]["current_score"], 80,
        )
        self.assertEqual(
            memory["scanner:AAAUSDT:5:Falling Wedge:C:D"]["current_score"], 80,
        )


if __name__ == "__main__":
    unittest.main()
