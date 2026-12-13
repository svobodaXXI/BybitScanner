"""Source-time Wedge decision/Editor archive must never use a forming candle."""

import unittest
from unittest.mock import patch

import pandas as pd

import tests.test_telegram_delivery  # tracked-only Scanner import stubs
from analyzer import core


NOW_MS = 1_800_000_150_000


def _frame(timeframe="5", *, last_closed=False):
    step = int(timeframe) * 60_000
    last_open = (NOW_MS // step) * step
    times = [last_open - (59 - i) * step for i in range(60)]
    if last_closed:
        times[-1] -= step
        times = [times[0] - step] + times[:-1]
    return pd.DataFrame({
        "time": times,
        "open": [100.0] * 60,
        "high": [101.0] * 60,
        "low": [99.0] * 60,
        "close": [100.0] * 60,
        "volume": [1.0] * 60,
        "turnover": [1.0] * 60,
    })


class ScannerWedgeClosedCandleCutoffTests(unittest.TestCase):
    def _early_result(self, frame, timeframe="5"):
        with patch.object(core, "load_candles", return_value=frame), \
             patch.object(core, "find_pivots", return_value=([], [])) as pivots, \
             patch.object(core.time, "time_ns", return_value=NOW_MS * 1_000_000):
            result = core.analyze_symbol("TESTUSDT", timeframe=timeframe)
        return result, pivots.call_args.args[0]

    def test_forming_candle_is_excluded_before_pivot_search_for_both_timeframes(self):
        for timeframe in ("1", "5"):
            with self.subTest(timeframe=timeframe):
                frame = _frame(timeframe)
                result, examined = self._early_result(frame, timeframe)
                self.assertEqual(len(examined), 59)
                self.assertEqual(examined.iloc[-1]["time"], frame.iloc[-2]["time"])
                # Other Scanner observers still receive their original fetched frame.
                self.assertIs(result["data"], frame)

    def test_in_progress_candle_cannot_change_confirmed_pivot_input(self):
        frame = _frame()
        changed = frame.copy()
        changed.loc[59, ["high", "low", "close"]] = [900.0, 0.1, 800.0]
        _, first = self._early_result(frame)
        _, second = self._early_result(changed)
        pd.testing.assert_frame_equal(first, second)

    def test_wedge_evaluation_and_editor_source_share_closed_decision_frame(self):
        frame = _frame()
        pivots = [{"index": i, "price": 100.0} for i in (2, 10, 20, 30)]
        geometry = {
            "upper_line": {"anchor_index": 10},
            "lower_line": {"anchor_index": 2},
        }
        with patch.object(core, "load_candles", return_value=frame), \
             patch.object(core, "find_pivots", return_value=(pivots, pivots)), \
             patch.object(core, "analyze_wedge", return_value={
                 "geometry": geometry, "pattern": "Rising Wedge",
             }) as wedge, \
             patch.object(core, "confirm_signal", return_value={}), \
             patch.object(core, "calculate_final_score", return_value=0), \
             patch.object(core, "evaluate_quality", return_value={}), \
             patch.object(core, "evaluate_signal", return_value={}), \
             patch.object(core, "create_signal_payload", return_value={}), \
             patch.object(core, "project_frozen_geometry_to_robot_1m", return_value={}), \
             patch.object(core, "build_scanner_geometry_cursor_anchor", return_value={}), \
             patch.object(core, "create_chart"), \
             patch.object(core, "create_report"), \
             patch.object(core.time, "time_ns", return_value=NOW_MS * 1_000_000):
            result = core.analyze_symbol("TESTUSDT", timeframe="5")
        decided = wedge.call_args.kwargs["candles"]
        self.assertEqual(wedge.call_args.kwargs["current_index"], len(decided) - 1)
        self.assertEqual(len(decided), 59)
        pd.testing.assert_frame_equal(decided, result["wedge_decision_candles"])
        self.assertIs(result["data"], frame)
        self.assertEqual(result["result"]["scanner_source_candle_time_ms"],
                         int(decided.iloc[-1]["time"]))


    def test_equal_high_family_uses_closed_m5_even_without_legacy_pivots(self):
        frame = _frame()
        geometry = {"upper_line": {"anchor_index": 10},
                    "lower_line": {"anchor_index": 20}}
        with patch.object(core, "load_candles", return_value=frame), \
             patch.object(core, "find_pivots", return_value=([], [])), \
             patch.object(core, "analyze_ascending", return_value={
                 "pattern": "Ascending Triangle", "geometry": geometry,
             }) as ascending, \
             patch.object(core, "confirm_signal", return_value={}), \
             patch.object(core, "calculate_final_score", return_value=70), \
             patch.object(core, "evaluate_quality", return_value={}), \
             patch.object(core, "evaluate_signal", return_value={"approved": True}), \
             patch.object(core, "create_signal_payload", return_value={}), \
             patch.object(core, "project_frozen_geometry_to_robot_1m", return_value={}), \
             patch.object(core, "build_scanner_geometry_cursor_anchor", return_value={}), \
             patch.object(core, "create_chart") as chart, \
             patch.object(core.time, "time_ns", return_value=NOW_MS * 1_000_000):
            result = core.analyze_symbol("TESTUSDT", timeframe="5")
        self.assertIsNone(result["result"])
        self.assertEqual(result["ascending_result"]["pattern"], "Ascending Triangle")
        self.assertTrue(result["ascending_result"]["robot_handoff_ready"])
        self.assertFalse(result["ascending_result"]["scanner_observational_only"])
        self.assertEqual(ascending.call_count, 2)
        decided, index = ascending.call_args_list[0].args
        self.assertEqual(ascending.call_args_list[1].kwargs, {"direction": "SHORT"})
        self.assertIsNone(result["descending_result"])
        self.assertEqual(index, 58)
        pd.testing.assert_frame_equal(decided, result["wedge_decision_candles"])
        chart.assert_not_called()  # rendered only on the ordinary delivery edge

    def test_ascending_native_scanner_filter_and_frozen_targeting(self):
        # Real detector, score, confirmation, filter and cursor. Only market
        # input and configuration are controlled. Archived OHLC lacks volume,
        # so NaN means unavailable, never a fabricated volume confirmation.
        import json
        from pathlib import Path
        from tests.test_geometry_ascending_triangle import _candles
        from signal_geometry_producer import build_wedge_geometry_snapshot

        synthetic = _candles()
        synthetic["time"] = (pd.RangeIndex(len(synthetic))+1)*300_000
        synthetic["volume"] = 1.0
        cases = [("SYNTHETIC", synthetic, 205, True)]
        root = Path(__file__).resolve().parent / "fixtures" / "geometry_gold"
        for filename, cutoff in [
            ("EIGENUSDT_5m_early_impulse_20261124.json", 137),
            ("CLUSDT_5m_strict_lower_20261112.json", 192),
        ]:
            source = json.loads((root / filename).read_text(encoding="utf-8"))
            if "ohlc_int" in source:
                frame = pd.DataFrame(source["ohlc_int"], columns=["open","high","low","close"])
            else:
                frame = pd.DataFrame(source["candles"], columns=source["columns"])
            frame[["open","high","low","close"]] /= source["price_scale"]
            first_open = source.get("first_open_ms", source.get("first_open_time_ms"))
            frame["time"] = first_open + pd.RangeIndex(len(frame))*300_000
            frame["volume"] = float("nan")
            cases.append((source["symbol"], frame, cutoff, False))

        for symbol, frame, cutoff, synthetic_case in cases:
            with self.subTest(symbol=symbol), patch.object(core, "MODE", "hunter"), patch.object(core, "MIN_SCORE", 60):
                prefix = frame.iloc[:cutoff+1].copy()
                result = core._ascending_result(symbol, "5", prefix)
                if synthetic_case:
                    self.assertIsNotNone(result)
                    self.assertTrue(result["signal"]["approved"])
                    self.assertEqual(result["confirmation"]["direction"], "WAIT")
                if result is None:
                    print("ASCENDING_SCANNER_FILTER", json.dumps({
                        "symbol": symbol, "geometry_classified": False,
                    }))
                    continue
                self.assertEqual(result["pattern"], "Ascending Triangle")
                self.assertTrue(result["robot_handoff_ready"])
                self.assertFalse(result["scanner_observational_only"])
                self.assertIsNotNone(result["scanner_formation_id"])
                self.assertEqual(result["scanner_source_candle_time_ms"], int(prefix.iloc[-1]["time"]))
                self.assertEqual(result["robot_geometry"]["upper_line"]["slope"], 0)
                self.assertEqual(result["scanner_geometry_cursor"]["geometry_index"], cutoff)
                self.assertIsNotNone(build_wedge_geometry_snapshot(
                    "scanner-filter", symbol, "5", result["geometry"], prefix,
                    now_ms=int(prefix.iloc[-1]["time"])+300_000))
                if not synthetic_case:
                    self.assertFalse(result["confirmation"]["volume"])
                print("ASCENDING_SCANNER_FILTER", json.dumps({
                    "symbol": symbol, "geometry_classified": True,
                    "volume_available": synthetic_case, "score": result["final_score"],
                    "quality": result["quality"]["quality"],
                    "signal_approved": result["signal"]["approved"],
                    "confirmation_direction": result["confirmation"]["direction"],
                    "formation_id": result["scanner_formation_id"],
                    "robot_handoff_ready": result["robot_handoff_ready"],
                }, default=lambda value: value.item(), sort_keys=True))

    def test_short_native_scanner_filter_and_frozen_targeting(self):
        from tests.test_geometry_ascending_triangle import _candles
        from signal_geometry_producer import build_wedge_geometry_snapshot

        long = _candles()
        short = pd.DataFrame(dict(open=220-long.open, close=220-long.close,
                                  high=220-long.low, low=220-long.high))
        short["time"] = (pd.RangeIndex(len(short))+1)*300_000
        short["volume"] = 1.0
        prefix = short.iloc[:206].copy()
        with patch.object(core, "MODE", "hunter"), patch.object(core, "MIN_SCORE", 60):
            result = core._ascending_result("TESTUSDT", "5", prefix, direction="SHORT")
        self.assertIsNotNone(result)
        self.assertEqual(result["pattern"], "Descending Triangle")
        self.assertTrue(result["signal"]["approved"])
        self.assertEqual(result["confirmation"]["direction"], "WAIT")
        self.assertTrue(result["robot_handoff_ready"])
        self.assertFalse(result["scanner_observational_only"])
        self.assertEqual(result["robot_geometry"]["lower_line"]["slope"], 0)
        self.assertEqual(result["scanner_geometry_cursor"]["geometry_index"], 205)
        self.assertEqual(result["scanner_source_candle_time_ms"], int(prefix.iloc[-1]["time"]))
        self.assertEqual(result["scanner_formation_id"],
                         f"{int(prefix.iloc[120]['time'])}:{int(prefix.iloc[100]['time'])}")
        snapshot = build_wedge_geometry_snapshot(
            "short-filter", "TESTUSDT", "5", result["geometry"], short,
            now_ms=int(prefix.iloc[-1]["time"])+300_000)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["boundaries"][1]["kind"], "horizontal-ray")
        self.assertEqual(len(snapshot["bars"]), 206)
        self.assertIsNone(core._ascending_result("TESTUSDT", "1", prefix, direction="SHORT"))

    def test_short_cake_real_scanner_filter_and_frozen_targeting(self):
        import json
        from pathlib import Path
        from signal_geometry_producer import build_wedge_geometry_snapshot
        source = json.loads((Path(__file__).parent / "fixtures" / "l_shape_currency"
                             / "CAKEUSDT_5m_window.json").read_text(encoding="utf-8"))
        frame = pd.DataFrame(source["candles"])
        # This archive carries OHLC only; do not fabricate volume confirmation.
        frame["volume"] = float("nan")
        cutoff = 125
        prefix = frame.iloc[:cutoff+1].copy()
        with patch.object(core, "MODE", "hunter"), patch.object(core, "MIN_SCORE", 60):
            result = core._ascending_result("CAKEUSDT", "5", prefix, direction="SHORT")
        self.assertIsNotNone(result)
        self.assertEqual(result["pattern"], "Descending Triangle")
        self.assertTrue(result["robot_handoff_ready"])
        self.assertFalse(result["scanner_observational_only"])
        self.assertEqual(result["scanner_formation_id"],
                         f"{int(prefix.iloc[91]['time'])}:{int(prefix.iloc[80]['time'])}")
        self.assertEqual(result["scanner_source_candle_time_ms"], int(prefix.iloc[-1]["time"]))
        self.assertEqual(result["scanner_geometry_cursor"]["geometry_index"], cutoff)
        self.assertEqual(result["robot_geometry"]["lower_line"]["slope"], 0)
        self.assertAlmostEqual(result["robot_geometry"]["lower_line"]["intercept"], 2.665)
        self.assertFalse(result["confirmation"]["volume"])
        snapshot = build_wedge_geometry_snapshot(
            "short-cake-filter", "CAKEUSDT", "5", result["geometry"], frame,
            now_ms=int(prefix.iloc[-1]["time"])+300_000)
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot["bars"]), cutoff+1)
        self.assertEqual(snapshot["boundaries"][1]["kind"], "horizontal-ray")
        print("DESCENDING_SCANNER_FILTER", json.dumps({
            "symbol": "CAKEUSDT", "score": result["final_score"],
            "quality": result["quality"]["quality"],
            "signal_approved": result["signal"]["approved"],
            "confirmation_direction": result["confirmation"]["direction"],
            "formation_id": result["scanner_formation_id"],
            "robot_handoff_ready": result["robot_handoff_ready"],
        }, default=lambda value: value.item(), sort_keys=True))

    def test_fully_closed_latest_bar_is_retained(self):
        frame = _frame()
        cutoff = int(frame.iloc[-1]["time"]) + 5 * 60_000
        with patch.object(core, "load_candles", return_value=frame), \
             patch.object(core, "find_pivots", return_value=([], [])) as pivots, \
             patch.object(core.time, "time_ns", return_value=cutoff * 1_000_000):
            core.analyze_symbol("TESTUSDT", timeframe="5")
        self.assertEqual(len(pivots.call_args.args[0]), 60)


    def test_gold_pons_strict_upper_rejects_historical_crossing(self):
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        from tests.geometry_gold import _analyze, _load_frame, load_manifest, run_case

        case = next(c for c in load_manifest()["cases"]
                    if c["case_id"] == "PONS-formation-fit-positive-anchor")
        closed = _load_frame(case)
        start, old_second, end = 143, 178, 186
        first_high = float(closed.iloc[start]["high"])
        old_slope = (float(closed.iloc[old_second]["high"]) - first_high) / (old_second - start)
        old_line = {"anchor_index": start, "second_index": old_second,
                    "slope": old_slope, "intercept": first_high - old_slope * start}
        self.assertEqual(evaluate_strict_wedge_wicks(
            old_line, closed, "upper", end, len(closed) - 1), [158, 167, 168])
        _, _, geometry = _analyze(closed)
        self.assertIsNotNone(geometry)
        self.assertEqual(evaluate_strict_wedge_wicks(
            geometry.upper_line, closed, "upper", geometry.end_index, len(closed) - 1), [])
        result = run_case(case)
        self.assertTrue(result["passed"], result["errors"])


    def test_gold_real_engine_ignores_forming_candle(self):
        """Run the actual Pivot -> Geometry Engine -> Wedge path on a frozen Gold window."""
        from tests.geometry_gold import _analyze, _load_frame, geometry_identity, load_manifest

        case = next(c for c in load_manifest()["cases"]
                    if c["case_id"] == "PONS-formation-fit-positive-anchor")
        closed = _load_frame(case)
        _, _, baseline = _analyze(closed)
        self.assertEqual(geometry_identity(baseline),
                         case["expectation"]["geometry_identity"])

        interval_ms = int(closed["time"].iloc[-1] - closed["time"].iloc[-2])
        self.assertEqual(interval_ms, int(case["timeframe"]) * 60_000)
        decision_as_of_ms = int(closed["time"].iloc[-1]) + interval_ms

        for extreme in (False, True):
            with self.subTest(extreme=extreme):
                forming = closed.iloc[[-1]].copy()
                forming.loc[:, "time"] = decision_as_of_ms
                if extreme:
                    forming.loc[:, "high"] = float(closed["high"].max()) * 3
                    forming.loc[:, "low"] = float(closed["low"].min()) / 3
                fetched = pd.concat([closed, forming], ignore_index=True)
                with patch.object(core, "load_candles", return_value=fetched), \
                     patch.object(core, "confirm_signal", return_value={}), \
                     patch.object(core, "calculate_final_score", return_value=0), \
                     patch.object(core, "evaluate_quality", return_value={}), \
                     patch.object(core, "evaluate_signal", return_value={}), \
                     patch.object(core, "create_signal_payload", return_value={}), \
                     patch.object(core, "project_frozen_geometry_to_robot_1m", return_value={}), \
                     patch.object(core, "create_chart"), \
                     patch.object(core, "create_report"), \
                     patch.object(core.time, "time_ns",
                                  return_value=decision_as_of_ms * 1_000_000):
                    actual = core.analyze_symbol(case["symbol"], timeframe=case["timeframe"])

                pd.testing.assert_frame_equal(actual["wedge_decision_candles"], closed)
                self.assertIs(actual["data"], fetched)
                geometry = actual["result"]["geometry"]
                actual_identity = [
                    int(geometry["upper_line"]["anchor_index"]),
                    int(geometry["upper_line"]["second_index"]),
                    int(geometry["lower_line"]["anchor_index"]),
                    int(geometry["lower_line"]["second_index"]),
                    int(geometry["start_index"]),
                    int(geometry["end_index"]),
                ]
                self.assertEqual(actual_identity, case["expectation"]["geometry_identity"])
                # Keep the real Scanner-to-Robot cursor tied to the closed decision bar.
                source_time = int(closed["time"].iloc[-1])
                self.assertEqual(actual["result"]["scanner_source_candle_time_ms"], source_time)
                self.assertEqual(actual["result"]["scanner_geometry_cursor"], {
                    "version": "1.0", "timeframe": "1",
                    "geometry_index": len(closed) - 1,
                    "source_candle_time_ms": source_time,
                })
                self.assertTrue(actual["result"]["robot_handoff_ready"])


    def test_forming_bar_cannot_supply_third_right_pivot(self):
        """A near-edge pivot must not borrow its third confirmation from an open bar."""
        from pivots import find_pivots

        for timeframe in ("1", "5"):
            with self.subTest(timeframe=timeframe):
                fetched = _frame(timeframe)
                edge_index = len(fetched) - 4
                fetched.loc[edge_index, "high"] = 110.0

                raw_highs, _ = find_pivots(fetched.copy())
                self.assertIn(edge_index, [p["index"] for p in raw_highs])

                with patch.object(core, "load_candles", return_value=fetched), \
                     patch.object(core.time, "time_ns",
                                  return_value=NOW_MS * 1_000_000):
                    result = core.analyze_symbol("TESTUSDT", timeframe=timeframe)

                self.assertNotIn(edge_index, [p["index"] for p in result["highs"]])
                self.assertIs(result["data"], fetched)


    def test_auxiliary_double_reversal_uses_exact_host_decision_frame(self):
        from main import _wedge_auxiliary_reversal_evidence

        top = [
            (100, 98, 99), (104, 99, 103), (110, 102, 108),
            (105, 100, 102), (103, 95, 98), (105, 99, 103),
            (109.8, 102, 107), (106, 98, 101), (103, 94, 94.5),
        ]
        for timeframe in ("1", "5"):
            step = int(timeframe) * 60_000
            for direction in ("SHORT", "LONG"):
                with self.subTest(timeframe=timeframe, direction=direction):
                    values = top if direction == "SHORT" else [
                        (210 - lo, 210 - hi, 210 - close) for hi, lo, close in top
                    ]
                    closed = pd.DataFrame([
                        {"time": (100 + i) * step, "high": hi, "low": lo,
                         "open": close, "close": close}
                        for i, (hi, lo, close) in enumerate(values)
                    ])
                    last_open = int(closed.iloc[-1]["time"])
                    now_ms = last_open + step
                    host = {"data": closed, "wedge_decision_candles": closed,
                            "result": {"scanner_source_candle_time_ms": last_open}}
                    expected = _wedge_auxiliary_reversal_evidence(
                        "TESTUSDT", timeframe, host, now_ms=now_ms)
                    self.assertIsNotNone(expected)
                    self.assertEqual(expected["pattern"],
                                     "Double Top" if direction == "SHORT" else "Double Bottom")
                    self.assertEqual(expected["direction"], direction)
                    self.assertEqual(expected["confirmed_at_ms"], now_ms)
                    # A fetched later candle cannot replace the host's source,
                    # even if it has since closed during processing.
                    later = closed.iloc[[-1]].copy()
                    later.loc[:, "time"] = now_ms
                    fetched = pd.concat([closed, later], ignore_index=True)
                    self.assertEqual(_wedge_auxiliary_reversal_evidence(
                        "TESTUSDT", timeframe, {**host, "data": fetched},
                        now_ms=now_ms + step), expected)
                    # If the neckline crossing is outside the actual host
                    # decision frame, it is not evidence for that host.
                    earlier = {**host, "wedge_decision_candles": closed.iloc[:-1],
                               "result": {"scanner_source_candle_time_ms": last_open - step}}
                    self.assertIsNone(_wedge_auxiliary_reversal_evidence(
                        "TESTUSDT", timeframe, earlier, now_ms=now_ms))
                    for invalid in (
                        {**host, "wedge_decision_candles": None},
                        {**host, "result": {}},
                        {**host, "result": {"scanner_source_candle_time_ms": last_open - step}},
                    ):
                        self.assertIsNone(_wedge_auxiliary_reversal_evidence(
                            "TESTUSDT", timeframe, invalid, now_ms=now_ms))


if __name__ == "__main__":
    unittest.main()
