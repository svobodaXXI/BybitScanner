import unittest

import pandas as pd

from robot_state_machine import (
    RobotStateMachineError, boundary_price, replay_wedge_monitoring,
)

from scanner_geometry_cursor import (
    ScannerGeometryCursorError,
    ScannerGeometryCursorProvider,
    build_scanner_geometry_cursor_anchor,
    load_scanner_catchup_closed_candles,
    load_wedge_monitoring_page,
    project_frozen_geometry_to_robot_1m,
    project_latest_geometry_index,
    wedge_monitoring_x2_index,
    wedge_monitoring_end_reason,
)


def _snapshot(anchor=None, *, apex_index=220):
    result = {
        "symbol": "TESTUSDT",
        "pattern": "Falling Wedge",
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {"index": apex_index, "price": 90.0, "valid_intersection": True},
            "current_index": 199,
        },
    }
    if anchor is not None:
        result["scanner_geometry_cursor"] = anchor
    return result


def _frame(times):
    return pd.DataFrame(
        [
            {
                "time": time_ms,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1.0,
                "turnover": 1.0,
            }
            for time_ms in times
        ]
    )


class ScannerGeometryCursorTests(unittest.TestCase):
    def test_anchor_freezes_scanner_index_and_source_candle_time(self):
        anchor = build_scanner_geometry_cursor_anchor(
            geometry_index=199,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        )
        self.assertEqual(anchor["geometry_index"], 199)
        self.assertEqual(anchor["source_candle_time_ms"], 1_800_000)
        self.assertEqual(anchor["timeframe"], "1")

    def test_5m_geometry_projects_exactly_into_robot_1m_coordinate(self):
        source = {
            "upper_line": {"slope": -5.0, "intercept": 1100.0},
            "lower_line": {"slope": -2.5, "intercept": 600.0},
            "apex": {"index": 220.5, "price": 0.0, "valid_intersection": True},
            "current_index": 199,
            "pair_metrics": {"reference_price": 100.0, "start_width": 20.0},
        }

        projected = project_frozen_geometry_to_robot_1m(
            source, source_timeframe="5",
        )

        self.assertEqual(projected["current_index"], 199)
        self.assertEqual(projected["upper_line"]["slope"], -1.0)
        self.assertEqual(projected["lower_line"]["slope"], -0.5)
        self.assertEqual(projected["apex"]["index"], 306.5)
        self.assertEqual(projected["robot_coordinate_timeframe"], "1")
        self.assertEqual(projected["scanner_source_timeframe"], "5")

        # Anchor price is invariant.
        source_upper_now = -5.0 * 199 + 1100.0
        robot_upper_now = (
            projected["upper_line"]["slope"] * 199
            + projected["upper_line"]["intercept"]
        )
        self.assertEqual(robot_upper_now, source_upper_now)

        # Five 1m Robot steps equal one 5m Scanner step.
        source_upper_next = -5.0 * 200 + 1100.0
        robot_upper_after_five = (
            projected["upper_line"]["slope"] * 204
            + projected["upper_line"]["intercept"]
        )
        self.assertEqual(robot_upper_after_five, source_upper_next)

        # Projection never mutates the native Scanner geometry.
        self.assertEqual(source["upper_line"]["slope"], -5.0)
        self.assertEqual(source["apex"]["index"], 220.5)

    def test_real_at_wedge_uses_frozen_robot_1m_slope_only_once(self):
        # The verified ATUSDT 2026-10-31 snapshot already projects Scanner M5
        # slopes to Robot M1. Reprojecting it gives a false early breakout.
        snapshot = {
            "pattern": "Falling Wedge",
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=199,
                source_candle_time_ms=1793451300000,  # 12:55 UTC
                timeframe="1",
            ),
            "robot_geometry": {
                "current_index": 199,
                "robot_coordinate_timeframe": "1",
                "scanner_source_timeframe": "5",
                "upper_line": {
                    "slope": -1.3187500000000005e-05,
                    "intercept": 0.1296415,
                },
                "lower_line": {
                    "slope": -9.954022988505749e-06,
                    "intercept": 0.1277033793103448,
                },
                "apex": {"index": 599.3921350810972, "valid_intersection": True},
            },
        }
        index = project_latest_geometry_index(
            snapshot, latest_closed_candle_time_ms=1793452200000,
        )  # Last closed 13:10 UTC 1m candle
        self.assertEqual(index, 214)
        self.assertAlmostEqual(
            boundary_price(snapshot, side="upper", geometry_index=index),
            0.126819375, places=10,
        )
        self.assertAlmostEqual(
            boundary_price(snapshot, side="lower", geometry_index=index),
            0.125573218, places=9,
        )
        # PAPER fill 0.12681 alone is NOT above the boundary at index 214.
        self.assertLess(0.12681, boundary_price(
            snapshot, side="upper", geometry_index=index,
        ))

    def test_wedge_x2_projects_native_start_and_fractional_apex_once(self):
        from decimal import Decimal
        for minutes in (1, 5, 60):
            with self.subTest(minutes=minutes):
                snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
                    geometry_index=199, source_candle_time_ms=1_800_000,
                    timeframe="1",
                ), apex_index=220.25)
                source = snapshot["geometry"]
                source["start_index"] = 180
                source["pair_metrics"] = {"reference_price": 100, "start_width": 20}
                snapshot["scanner_source_timeframe"] = str(minutes)
                snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
                    source, source_timeframe=str(minutes),
                )
                self.assertEqual(snapshot["robot_geometry"]["start_index"], 180)
                horizon = Decimal(199) + Decimal("61.5") * minutes
                self.assertEqual(wedge_monitoring_x2_index(snapshot), horizon)
                self.assertIsNone(wedge_monitoring_end_reason(
                    snapshot, geometry_index=int(horizon), candle_high=119, candle_low=99,
                ))
                self.assertEqual(wedge_monitoring_end_reason(
                    snapshot, geometry_index=int(horizon) + 1, candle_high=119, candle_low=99,
                ), "WEDGE_X2_EXCEEDED")

    def test_wedge_monitoring_target_is_full_potential_both_directions(self):
        for pattern, before, touched in (
            ("Falling Wedge", (119, 99), (120, 99)),
            ("Rising Wedge", (101, 81), (101, 80)),
        ):
            with self.subTest(pattern=pattern):
                snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
                    geometry_index=199, source_candle_time_ms=1_800_000,
                    timeframe="1",
                ), apex_index=220)
                snapshot["pattern"] = pattern
                snapshot["scanner_source_timeframe"] = "1"
                snapshot["geometry"]["start_index"] = 180
                snapshot["geometry"]["pair_metrics"] = {
                    "reference_price": 100, "start_width": 20,
                }
                for index in (200, 220, 221, 260):
                    self.assertIsNone(wedge_monitoring_end_reason(
                        snapshot, geometry_index=index, candle_high=before[0], candle_low=before[1],
                    ))
                    self.assertEqual(wedge_monitoring_end_reason(
                        snapshot, geometry_index=index, candle_high=touched[0], candle_low=touched[1],
                    ), "WEDGE_POTENTIAL_REACHED")
                self.assertEqual(wedge_monitoring_end_reason(
                    snapshot, geometry_index=261, candle_high=before[0], candle_low=before[1],
                ), "WEDGE_X2_EXCEEDED")

    def test_wedge_x2_rejects_missing_or_inconsistent_frozen_evidence(self):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199, source_candle_time_ms=1_800_000, timeframe="1",
        ))
        snapshot["scanner_source_timeframe"] = "5"
        with self.assertRaises(ScannerGeometryCursorError):
            wedge_monitoring_x2_index(snapshot)
        snapshot["geometry"]["start_index"] = 180
        with self.assertRaises(ScannerGeometryCursorError):
            wedge_monitoring_x2_index(snapshot)
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe="5",
        )
        with self.assertRaises(ScannerGeometryCursorError):
            wedge_monitoring_end_reason(
                snapshot, geometry_index=200, candle_high=101, candle_low=99,
            )
        snapshot["robot_geometry"]["apex"]["index"] += 1
        with self.assertRaises(ScannerGeometryCursorError):
            wedge_monitoring_x2_index(snapshot)

    def test_projection_advances_in_frozen_index_space(self):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        ))
        self.assertEqual(
            project_latest_geometry_index(
                snapshot,
                latest_closed_candle_time_ms=2_100_000,
            ),
            204,
        )

    def test_projection_rejects_backward_or_unaligned_time(self):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        ))
        with self.assertRaisesRegex(ScannerGeometryCursorError, "predates"):
            project_latest_geometry_index(snapshot, latest_closed_candle_time_ms=1_740_000)
        with self.assertRaisesRegex(ScannerGeometryCursorError, "aligned"):
            project_latest_geometry_index(snapshot, latest_closed_candle_time_ms=1_830_000)

    def test_legacy_snapshot_fails_before_market_data_read(self):
        calls = []
        provider = ScannerGeometryCursorProvider(
            lambda symbol: calls.append(symbol) or 2_100_000
        )
        with self.assertRaisesRegex(ScannerGeometryCursorError, "no Scanner geometry cursor anchor"):
            provider("TESTUSDT", _snapshot())
        self.assertEqual(calls, [])

    def test_two_same_symbol_snapshots_keep_independent_index_spaces(self):
        latest = 2_400_000
        provider = ScannerGeometryCursorProvider(lambda symbol: latest)
        first = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=100,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        ))
        second = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=150,
            source_candle_time_ms=2_100_000,
            timeframe="1",
        ))
        self.assertEqual(provider("TESTUSDT", first), 110)
        self.assertEqual(provider("TESTUSDT", second), 155)

    def test_catchup_returns_exact_contiguous_closed_range_after_anchor(self):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        ))
        calls = []

        def loader(symbol, timeframe, limit, minimum=50):
            calls.append((symbol, timeframe, limit, minimum))
            return _frame([
                1_800_000,
                1_860_000,
                1_920_000,
                1_980_000,
                2_040_000,  # newest/forming; deliberately excluded
            ])

        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT",
            snapshot,
            candle_loader=loader,
        )

        self.assertEqual(calls, [("TESTUSDT", "1", 22, 2)])
        self.assertEqual([item["time_ms"] for item in candles], [1_860_000, 1_920_000, 1_980_000])
        self.assertEqual([item["geometry_index"] for item in candles], [200, 201, 202])
        self.assertTrue(all(item["closed"] is True for item in candles))
        self.assertTrue(all(item["timeframe"] == "1" for item in candles))

    def test_catchup_fails_closed_on_missing_minute(self):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199,
            source_candle_time_ms=1_800_000,
            timeframe="1",
        ))

        def loader(symbol, timeframe, limit, minimum=50):
            return _frame([
                1_800_000,
                1_860_000,
                1_980_000,  # 1_920_000 is missing
                2_040_000,
            ])

        with self.assertRaisesRegex(ScannerGeometryCursorError, "incomplete or non-contiguous"):
            load_scanner_catchup_closed_candles(
                "TESTUSDT",
                snapshot,
                candle_loader=loader,
            )

    def test_catchup_returns_only_latest_closed_candle_once_apex_is_reached(self):
        snapshot = _snapshot(
            build_scanner_geometry_cursor_anchor(
                geometry_index=199,
                source_candle_time_ms=1_800_000,
                timeframe="1",
            ),
            apex_index=202,
        )

        def loader(symbol, timeframe, limit, minimum=50):
            # Historical minutes are intentionally absent.  They are no longer
            # required once the latest proven closed candle itself reaches apex.
            return _frame([
                1_800_000,
                1_980_000,
                2_040_000,
            ])

        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT",
            snapshot,
            candle_loader=loader,
        )

        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0]["time_ms"], 1_980_000)
        self.assertEqual(candles[0]["geometry_index"], 202)

    def _x2_snapshot(self, minutes=1):
        snapshot = _snapshot(build_scanner_geometry_cursor_anchor(
            geometry_index=199, source_candle_time_ms=1_800_000,
            timeframe="1",
        ), apex_index=202)
        snapshot["scanner_source_timeframe"] = str(minutes)
        snapshot["geometry"]["start_index"] = 180
        snapshot["geometry"]["pair_metrics"] = {
            "reference_price": 100, "start_width": 20,
        }
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe=str(minutes),
        )
        return snapshot

    def test_x2_replay_preserves_intermediate_target_after_apex(self):
        snapshot = self._x2_snapshot()
        calls = []
        frame = _frame([1_800_000 + i * 60_000 for i in range(8)])
        frame.loc[4, "high"] = 120  # first target at index 203, AFTER apex 202

        def loader(symbol, timeframe, limit, minimum):
            calls.append((symbol, timeframe, limit, minimum))
            return frame

        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT", snapshot, candle_loader=loader, wedge_monitoring_only=True,
        )
        self.assertEqual(calls, [("TESTUSDT", "1", 27, 2)])
        self.assertEqual([c["geometry_index"] for c in candles], list(range(200, 206)))
        self.assertEqual(replay_wedge_monitoring(snapshot, candles), (
            203, "WEDGE_POTENTIAL_REACHED",
        ))
        self.assertEqual(replay_wedge_monitoring(snapshot, candles[:3]), (202, None))
        with self.assertRaisesRegex(RobotStateMachineError, "range is incomplete"):
            replay_wedge_monitoring(snapshot, candles[1:])
        wrong_time = dict(candles[0], time_ms=candles[1]["time_ms"])
        with self.assertRaisesRegex(RobotStateMachineError, "timestamp differs"):
            replay_wedge_monitoring(snapshot, [wrong_time])

    def test_x2_catchup_skips_native_m5_constituents_and_rejects_live_gap(self):
        snapshot = self._x2_snapshot(5)
        frame = _frame([1_800_000 + i * 60_000 for i in range(7)])
        frame.loc[3, "high"] = 120  # in already closed M5 source candle
        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT", snapshot, candle_loader=lambda *a, **k: frame,
            wedge_monitoring_only=True,
        )
        self.assertEqual([c["geometry_index"] for c in candles], [204])
        self.assertEqual(replay_wedge_monitoring(snapshot, candles), (204, None))
        gap = _frame([1_800_000 + i * 60_000 for i in (0, 4, 6, 7)])
        with self.assertRaisesRegex(ScannerGeometryCursorError, "incomplete or non-contiguous"):
            load_scanner_catchup_closed_candles(
                "TESTUSDT", snapshot, candle_loader=lambda *a, **k: gap,
                wedge_monitoring_only=True,
            )

    def test_x2_equality_is_live_and_strictly_later_time_is_terminal(self):
        snapshot = self._x2_snapshot()
        # X2=224; equality still requires all preceding observations.
        frame = _frame([1_800_000 + i * 60_000 for i in range(27)])
        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT", snapshot, candle_loader=lambda *a, **k: frame,
            wedge_monitoring_only=True,
        )
        self.assertEqual(replay_wedge_monitoring(snapshot, candles), (224, None))
        # A proven index strictly after X2 ends monitoring, even if an earlier
        # target is unknown. This is not permission to replay order events.
        late = _frame([1_800_000 + i * 60_000 for i in (26, 27)])
        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT", snapshot, candle_loader=lambda *a, **k: late,
            wedge_monitoring_only=True,
        )
        self.assertEqual(len(candles), 1)
        self.assertEqual(replay_wedge_monitoring(snapshot, candles), (
            225, "WEDGE_X2_EXCEEDED",
        ))

    def test_x2_resume_needs_only_proven_cursor_suffix_and_keeps_first_terminal(self):
        snapshot = self._x2_snapshot()
        calls = []
        # Source history before cursor 220 is no longer needed. X2=224.
        frame = _frame([1_800_000 + i * 60_000 for i in range(22, 28)])
        frame.loc[1, "high"] = 120  # 222, before strict expiry at 225

        def loader(symbol, timeframe, limit, minimum):
            calls.append(limit)
            return frame

        candles = load_scanner_catchup_closed_candles(
            "TESTUSDT", snapshot, candle_loader=loader,
            wedge_monitoring_only=True, after_geometry_index=220,
        )
        self.assertEqual(calls, [6])
        self.assertEqual([c["geometry_index"] for c in candles], list(range(221, 226)))
        self.assertEqual(replay_wedge_monitoring(
            snapshot, candles, after_geometry_index=220,
        ), (222, "WEDGE_POTENTIAL_REACHED"))
        with self.assertRaisesRegex(RobotStateMachineError, "range is incomplete"):
            replay_wedge_monitoring(snapshot, candles[1:], after_geometry_index=220)
        with self.assertRaisesRegex(ScannerGeometryCursorError, "continuation cursor"):
            load_scanner_catchup_closed_candles(
                "TESTUSDT", snapshot, candle_loader=loader,
                wedge_monitoring_only=True, after_geometry_index=225,
            )
        self.assertEqual(calls, [6])

    def test_x2_history_page_recovers_long_gap_without_skipping(self):
        snapshot = self._x2_snapshot()
        snapshot["geometry"]["apex"]["index"] = 900
        snapshot["robot_geometry"] = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe="1",
        )
        origin = 1_800_000
        # The newest archived kline is the witness for the 1297th closed bar.
        available = [origin + i * 60_000 for i in range(1299)]
        calls = []

        def loader(symbol, timeframe, limit, minimum, end_ms):
            calls.append((limit, end_ms))
            return _frame([t for t in available if t <= end_ms][-limit:])

        first = load_wedge_monitoring_page("TESTUSDT", snapshot, candle_loader=loader)
        cursor, reason = replay_wedge_monitoring(snapshot, first)
        self.assertEqual((cursor, reason), (1198, None))
        self.assertEqual(len(first), 999)
        second = load_wedge_monitoring_page(
            "TESTUSDT", snapshot, candle_loader=loader, after_geometry_index=cursor,
        )
        cursor, reason = replay_wedge_monitoring(snapshot, second, after_geometry_index=cursor)
        self.assertEqual((cursor, reason), (1496, None))
        self.assertEqual(len(second), 298)
        self.assertEqual(load_wedge_monitoring_page(
            "TESTUSDT", snapshot, candle_loader=loader, after_geometry_index=cursor,
        ), ())
        self.assertEqual(calls, [
            (1000, origin + 1000 * 60_000),
            (424, origin + 1423 * 60_000),
            (126, origin + 1423 * 60_000),
        ])

    def test_x2_history_page_rejects_missing_prefix_and_invalid_witness(self):
        snapshot = self._x2_snapshot()
        origin = 1_800_000
        for offsets in (
            (2, 3), (1, 3), (1, 1, 2), (2, 1), (1, 28), tuple(range(28)),
        ):
            with self.subTest(offsets=offsets):
                frame = _frame([origin + i * 60_000 for i in offsets])
                with self.assertRaisesRegex(ScannerGeometryCursorError, "X2 history page"):
                    load_wedge_monitoring_page(
                        "TESTUSDT", snapshot, candle_loader=lambda *a, **k: frame,
                    )
        # Equality is still live; only the real next kline closes the first
        # strictly later bar. No synthetic closure witness or terminal leap.
        frame = _frame([origin + i * 60_000 for i in range(1, 27)])
        page = load_wedge_monitoring_page(
            "TESTUSDT", snapshot, candle_loader=lambda *a, **k: frame,
        )
        self.assertEqual(replay_wedge_monitoring(snapshot, page), (224, None))
        frame = _frame([origin + i * 60_000 for i in (26, 27)])
        page = load_wedge_monitoring_page(
            "TESTUSDT", snapshot, candle_loader=lambda *a, **k: frame,
            after_geometry_index=224,
        )
        self.assertEqual(replay_wedge_monitoring(
            snapshot, page, after_geometry_index=224,
        ), (225, "WEDGE_X2_EXCEEDED"))

    def test_catchup_validates_snapshot_before_market_data_read(self):
        calls = []

        def loader(*args, **kwargs):
            calls.append((args, kwargs))
            return _frame([1_800_000, 1_860_000])

        with self.assertRaisesRegex(ScannerGeometryCursorError, "no Scanner geometry cursor anchor"):
            load_scanner_catchup_closed_candles(
                "TESTUSDT",
                _snapshot(),
                candle_loader=loader,
            )

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
