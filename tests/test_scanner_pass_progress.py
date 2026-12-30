"""#449: Scanner progress must not claim ticker completion before MIRROR ends.

All tests run offline with frozen synthetic candles and a temporary progress
directory. No Scanner process, PAPER DB, Telegram or Bybit endpoints are opened.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

# Local config.py is gitignored and may contain secrets; use the canonical
# tracked-only import stubs rather than reading developer-specific credentials.
import tests.test_telegram_delivery  # noqa: F401

import main
from horn_scanner import PROGRESS_FILE


def _frame():
    return pd.DataFrame([
        {"time": 1000, "open": 1.0, "high": 1.01, "low": 0.99, "close": 1.0},
        {"time": 2000, "open": 1.0, "high": 1.02, "low": 0.98, "close": 1.0},
    ])


class ScannerProgressCompletionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.progress_file = Path(self.dir.name) / PROGRESS_FILE
        self.env = patch.dict(os.environ, {
            "BYBITSCANNER_HORN_EVIDENCE_DIR": self.dir.name,
            "BYBITSCANNER_IKIGAI_BOX_SIGNALS": "0",
            "BYBITSCANNER_HORN_OBSERVATION": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _run(self, *, symbols=None, checkpoint=None, mirror=None, observer=None):
        symbols = ["TESTUSDT"] if symbols is None else symbols
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(main, "get_symbols", return_value=symbols))
            stack.enter_context(patch.object(main, "MAX_SYMBOLS", None))
            stack.enter_context(patch.object(
                main, "analyze_symbol",
                return_value={"result": None, "data": _frame()},
            ))
            stack.enter_context(patch("l_shape_scanner.observe_l_shape", return_value=None))
            stack.enter_context(patch("mirror_scanner.mirror_observation_enabled", return_value=True))
            stack.enter_context(patch.object(
                main, "observe_mirror_symbol",
                side_effect=mirror if mirror is not None else lambda *_: (0, 0, 0),
            ))
            stack.enter_context(patch.object(main, "send_message"))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            main.run_scan_pass(control_checkpoint=checkpoint, progress_observer=observer)
        return json.loads(self.progress_file.read_text(encoding="utf-8"))

    def test_head_shoulders_owner_pause_skips_producer_without_stopping_scan(self):
        with patch("head_shoulders_scanner.HeadShouldersScan") as hs:
            final = self._run(mirror=lambda *_: (1, 1, 0))
        hs.assert_not_called()
        self.assertEqual(final["status"], "COMPLETE")
        self.assertEqual(final["head_shoulders_found"], 0)
        self.assertEqual(final["head_shoulders_sent"], 0)
        self.assertEqual(final["mirror_candidates"], 1)
        self.assertEqual(final["sent_to_telegram"], 1)

    def test_mirror_runs_before_a_symbol_can_be_marked_complete(self):
        events = []
        def inspect_mirror(symbol, snapshots):
            on_disk = json.loads(self.progress_file.read_text(encoding="utf-8"))
            events.append(("mirror", on_disk["symbols_done"], on_disk["status"],
                           on_disk["timeframes_done"], on_disk["mirror_candidates"]))
            self.assertEqual(set(snapshots), {"5"})
            return 1, 1, 0

        def progress(report):
            events.append(("progress", report["symbols_done"], report["status"],
                           report["timeframes_done"], report["mirror_candidates"]))

        final = self._run(mirror=inspect_mirror, observer=progress)
        self.assertEqual(events, [
            ("progress", 0, "RUNNING", 1, 0),
            ("mirror", 0, "RUNNING", 1, 0),
            ("progress", 1, "COMPLETE", 1, 1),
        ])
        self.assertEqual(final["symbols_done"], 1)
        self.assertEqual(final["symbols_total"], 1)
        self.assertEqual(final["timeframes_done"], 1)
        self.assertEqual(final["timeframes_total"], 1)
        self.assertEqual(final["sent_to_telegram"], 1)

    def test_two_symbols_never_count_an_unfinished_symbol(self):
        events = []
        mirrors = []
        def mirror(symbol, _snapshots):
            mirrors.append((symbol, json.loads(self.progress_file.read_text(encoding="utf-8"))["symbols_done"]))
            return 0, 0, 0
        final = self._run(
            symbols=["AAAUSDT", "BBBUSDT"],
            mirror=mirror,
            observer=lambda report: events.append((
                report["symbol"], report["timeframe"],
                report["symbols_done"], report["timeframes_done"], report["status"],
            )),
        )
        self.assertEqual(mirrors, [("AAAUSDT", 0), ("BBBUSDT", 1)])
        self.assertEqual(events, [
            ("AAAUSDT", "5", 0, 1, "RUNNING"),
            ("AAAUSDT", "5", 1, 1, "RUNNING"),
            ("BBBUSDT", "5", 1, 2, "RUNNING"),
            ("BBBUSDT", "5", 2, 2, "COMPLETE"),
        ])
        self.assertEqual(final["symbols_done"], 2)

    def test_owner_checkpoint_stops_without_complete_or_extra_heartbeat(self):
        events = []
        with patch.object(main, "observe_mirror_symbol") as mirror:
            snapshot = self._run(
                checkpoint=lambda: False,
                observer=events.append,
            )
        mirror.assert_not_called()
        self.assertEqual(events, [])
        self.assertEqual((snapshot["status"], snapshot["symbols_done"], snapshot["timeframes_done"]),
                         ("INTERRUPTED", 0, 0))

    def test_unhandled_mirror_error_never_marks_previous_pass_as_complete(self):
        previous = self._run()
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            self._run(mirror=lambda *_: (_ for _ in ()).throw(RuntimeError("synthetic failure")))
        pending = json.loads(self.progress_file.read_text(encoding="utf-8"))
        self.assertNotEqual(pending["scan_pass_id"], previous["scan_pass_id"])
        self.assertEqual(pending["status"], "RUNNING")
        self.assertEqual(pending["symbols_done"], 0)
        self.assertEqual(pending["timeframes_done"], 1)

    def test_no_symbols_proves_empty_complete_pass(self):
        snapshot = self._run(symbols=[])
        self.assertEqual(snapshot["status"], "COMPLETE")
        self.assertEqual((snapshot["symbols_done"], snapshot["timeframes_done"]), (0, 0))


class ScannerProgressReadOnlyProjectionTests(ScannerProgressCompletionTests):
    """No DB, owner call or network: exercise HTTP routing on a fake handler."""

    def _get_projection(self):
        from terminal.runtime.paper_http_server import PaperHttpHandler
        handler = PaperHttpHandler.__new__(PaperHttpHandler)
        handler.path = "/api/scanner/progress"
        responses = []
        handler._json_response = lambda status, payload: responses.append((status, payload))
        handler.do_GET()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_readonly_projection_carries_only_allowlisted_snapshot_not_runtime_proof(self):
        from horn_scanner import read_progress
        done = self._run()
        done["untrusted_private_token"] = "DO-NOT-DISCLOSE"
        self.progress_file.write_text(json.dumps(done), encoding="utf-8")
        projected = read_progress()
        self.assertNotIn("untrusted_private_token", projected)
        code, response = self._get_projection()
        self.assertEqual(code, 200)
        self.assertTrue(response["available"])
        self.assertEqual(response["scope"], "last_written_snapshot_only")
        self.assertEqual(response["progress"], projected)
        self.assertEqual(response["progress"]["status"], "COMPLETE")

    def test_historical_dual_progress_is_readable_but_m1_primary_is_rejected(self):
        from horn_scanner import read_progress
        original = self._run()
        historical = {**original, "timeframe": "1",
                      "timeframes_total": 2, "timeframes_done": 2}
        self.progress_file.write_text(json.dumps(historical), encoding="utf-8")
        self.assertEqual(read_progress()["timeframe"], "1")
        self.progress_file.write_text(json.dumps({**original, "timeframe": "1"}),
                                      encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "timeframe invalid"):
            read_progress()

    def test_no_progress_file_is_explicitly_unavailable(self):
        code, response = self._get_projection()
        self.assertEqual(code, 200)
        self.assertEqual(response["scope"], "last_written_snapshot_only")
        self.assertFalse(response["available"])
        self.assertIsNone(response["progress"])

    def test_legacy_or_corrupt_file_never_claims_completion(self):
        for value in ({"symbols_done": 1, "symbols_total": 1}, [],
                      {"status": "COMPLETE", "token": "SECRET"}):
            with self.subTest(value=value):
                self.progress_file.write_text(json.dumps(value), encoding="utf-8")
                code, response = self._get_projection()
                self.assertEqual(code, 503)
                self.assertEqual(response, {
                    "ok": False, "error": "scanner_progress_unavailable",
                })
        self.progress_file.write_bytes(b"z" * 100000)
        code, response = self._get_projection()
        self.assertEqual(code, 503)
        self.assertNotIn("z", str(response))

    def test_inconsistent_completion_and_boolean_counts_fail_closed(self):
        original = self._run()
        for change in ({"symbols_done": 0},
                       {"timeframes_done": True},
                       {"scan_pass_id": "unsafe/or/credential"},
                       {"symbol": "COIN?token=123"}):
            with self.subTest(change=change):
                self.progress_file.write_text(
                    json.dumps({**original, **change}), encoding="utf-8")
                code, response = self._get_projection()
                self.assertEqual(code, 503)
                self.assertEqual(response["error"], "scanner_progress_unavailable")


class ScannerCandleLookaheadTests(unittest.TestCase):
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

    def test_stop_after_first_symbol_does_not_consume_or_queue_another_symbol(self):
        from threading import Event
        from unittest.mock import Mock
        from analyzer.candles import ScannerCandleLookahead, load_scanner_candles

        bucket = 60_000_000
        frame = pd.DataFrame({"time": [bucket - 300_000 * i for i in range(199, -1, -1)]})
        fetched = Event()
        source = Mock()
        calls = []
        analyzed = []

        def fetch(state, symbol, limit):
            state.source = source
            calls.append(symbol)
            fetched.set()
            return bucket + 100, bucket + 300, frame

        def analyze(symbol, *, timeframe):
            analyzed.append(symbol)
            load_scanner_candles(symbol, timeframe, 200, bucket + 10,
                                 fallback=lambda *_: frame)
            self.assertTrue(fetched.wait(2))
            return {"symbol": symbol, "result": None, "data": None}

        with (
            patch.object(ScannerCandleLookahead, "_fetch", fetch),
            patch.object(main, "MAX_SYMBOLS", None),
            patch.object(main, "get_symbols", return_value=["AAAUSDT", "BBBUSDT", "CCCUSDT"]),
            patch.object(main, "analyze_symbol", side_effect=analyze),
            patch.object(main, "send_message"),
            patch("horn_scanner.horn_observation_enabled", return_value=False),
            patch("mirror_scanner.mirror_observation_enabled", return_value=False),
            patch("horn_scanner.write_progress"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            main.run_scan_pass(control_checkpoint=lambda: not analyzed)
        self.assertEqual(analyzed, ["AAAUSDT"])
        self.assertEqual(calls, ["BBBUSDT"])
        source.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
