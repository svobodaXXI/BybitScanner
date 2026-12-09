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
