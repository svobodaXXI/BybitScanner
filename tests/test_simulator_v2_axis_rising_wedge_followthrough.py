"""Bounded AXIS historical taker-window adapter regression."""
import unittest
from unittest.mock import patch

from research.simulator_v2.axis_rising_wedge_followthrough import (
    TARGET, TRADE_WINDOW_MS, advance_historical_minute, iter_hourly_taker_events,
)


class HourlyTakerWindowTests(unittest.TestCase):
    def test_partial_hour_and_boundary_keep_order_without_overlap(self):
        hour = TRADE_WINDOW_MS
        calls = []

        def fake_loader(path, *, symbol, sha256, start_ms, end_ms):
            calls.append((start_ms, end_ms))
            yield start_ms
            yield end_ms - 1

        with patch(
            "research.simulator_v2.axis_rising_wedge_followthrough.iter_pinned_taker_events",
            side_effect=fake_loader,
        ):
            rows = list(iter_hourly_taker_events(
                "archive", symbol="AXISUSDT", sha256="a" * 64,
                start_ms=hour + 10, end_ms=3 * hour + 20,
            ))
        self.assertEqual(calls, [
            (hour + 10, 2 * hour),
            (2 * hour, 3 * hour),
            (3 * hour, 3 * hour + 20),
        ])
        self.assertEqual(rows, [
            hour + 10, 2 * hour - 1,
            2 * hour, 3 * hour - 1,
            3 * hour, 3 * hour + 19,
        ])

    def test_reject_cross_day_before_reading_any_archive(self):
        day = 24 * TRADE_WINDOW_MS
        with patch(
            "research.simulator_v2.axis_rising_wedge_followthrough.iter_pinned_taker_events"
        ) as loader:
            with self.assertRaisesRegex(ValueError, "one UTC-day"):
                list(iter_hourly_taker_events(
                    "archive", symbol="AXISUSDT", sha256="a" * 64,
                    start_ms=day - 1, end_ms=day + 1,
                ))
            loader.assert_not_called()


class HistoricalAutoArrivalTests(unittest.TestCase):
    def test_owner_feed_and_committed_close_precede_native_arrival(self):
        self._verify_arrival(TARGET, "Rising Wedge")

    def test_falling_wedge_uses_same_owner_and_exact_target(self):
        self._verify_arrival(1793175300000, "Falling Wedge")

    def _verify_arrival(self, target_ms, pattern):
        from types import SimpleNamespace
        calls = []
        close = target_ms + 300_000
        observation = SimpleNamespace(
            pattern=pattern, source_candle_start_ms=target_ms,
            scanner_filter_approved=True, available_at_ms=close,
            formation_id="exact-source",
        )
        candle = SimpleNamespace(end_ms=close)
        session = SimpleNamespace(
            wedge_scanner=SimpleNamespace(observations=(observation,)),
            step=lambda minute: calls.append(("CLOSE", minute)),
        )
        replay = SimpleNamespace(
            advance_before=lambda boundary: calls.append(("OWNER_FEED", boundary)),
        )
        candidate = SimpleNamespace(
            candidate_id="private-candidate",
            signal_snapshot={"pattern": pattern,
                             "scanner_source_candle_time_ms": target_ms},
        )
        robot = SimpleNamespace(
            current_candidate_id=None,
            after_committed_minute=lambda: calls.append(("RECONCILE",)),
            _store=SimpleNamespace(get_robot_candidate=lambda ref: candidate),
        )

        def arrival():
            calls.append(("PAPER_AUTO",))
            robot.current_candidate_id = candidate.candidate_id
            return (("exact-source", "ALLOW", "ELIGIBLE"),)

        robot.observe_closed_wedge_paper_auto = arrival
        self.assertIs(advance_historical_minute(
            robot, session, replay, candle, paper_auto_arrival=True,
            target_ms=target_ms, pattern=pattern,
        ), candidate)
        self.assertEqual(calls, [
            ("OWNER_FEED", close), ("CLOSE", candle), ("RECONCILE",), ("PAPER_AUTO",),
        ])


class HistoricalComparisonOptionsTests(unittest.TestCase):
    def test_invalid_bounds_and_capital_fail_before_exchange_metadata(self):
        from research.simulator_v2.axis_rising_wedge_followthrough import main

        base = ["axis", "--trade-sha256", "a" * 64, "--book-sha256", "b" * 64]
        for extra in (
            ["--initial-balance", "0"],
            ["--initial-balance", "NaN"],
            ["--replay-end-ms", str(TARGET + 300_000)],
            ["--replay-end-ms", str(TARGET + 360_001)],
            ["--replay-end-ms", str(TARGET + 86_400_000)],
        ):
            with self.subTest(extra=extra), patch("sys.argv", base + extra), patch(
                "research.simulator_v2.axis_rising_wedge_followthrough.InstrumentRegistry",
            ) as registry:
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                registry.assert_not_called()

    def test_paper_comparison_rejects_retry_opt_in_before_archive_work(self):
        from tests.run_historical_paper_admission import main

        with patch.dict("os.environ", {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}), patch(
            "tests.run_historical_paper_admission.InstrumentRegistry",
        ) as registry:
            with self.assertRaisesRegex(RuntimeError, "STOP retry opt-in OFF"):
                main()
            registry.assert_not_called()


if __name__ == "__main__":
    unittest.main()
