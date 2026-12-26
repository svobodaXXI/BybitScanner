"""Bounded AXIS historical taker-window adapter regression."""
import unittest
from unittest.mock import patch

from research.simulator_v2.axis_rising_wedge_followthrough import (
    TRADE_WINDOW_MS, iter_hourly_taker_events,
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


if __name__ == "__main__":
    unittest.main()
