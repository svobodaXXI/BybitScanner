"""#1627: causal geometry of a separate horizontal-resistance family."""
import unittest

import numpy as np
import pandas as pd

from geometry.ascending_triangle import build_ascending_triangle_pairs
from geometry.engine import analyze_ascending_triangle
from wedge.analyzer import analyze_ascending
from wedge.detector import evaluate_structure_freshness
from wedge.potential import calculate_potential_move


def _candles(highs=(110, 110, 110), lows=(90, 97, 104)):
    indices = [0, 100, 120, 140, 160, 180, 200, 210]
    prices = [60, highs[0], lows[0], highs[1], lows[1],
              highs[2], lows[2], 108]
    close = np.interp(np.arange(211), indices, prices)
    return pd.DataFrame(dict(open=close, close=close, high=close+0.1,
                             low=close-0.1))


def _fresh(*args):
    return evaluate_structure_freshness(*args)["fresh"]


class AscendingTriangleTest(unittest.TestCase):
    def test_horizontal_contact_and_first_wave(self):
        for highs in [(110, 110, 110), (110, 109.9, 110.1)]:
            with self.subTest(highs=highs):
                pairs = list(build_ascending_triangle_pairs(_candles(highs), 205, 124))
                self.assertTrue(pairs)
                upper, lower, _, _, seq = pairs[0]
                self.assertEqual(upper["line"]["slope"], 0)
                self.assertAlmostEqual(upper["line"]["intercept"], 110.1)
                # Proven minimum line span selects the 140 contact.
                self.assertEqual(upper["line"]["second_index"], 140)
                self.assertAlmostEqual(upper["line"]["second_price"], highs[1]+0.1)
                self.assertGreater(lower["line"]["slope"], 0)
                self.assertEqual(seq["primary_anchor"], 100)
                self.assertEqual(seq["secondary_anchor"], 120)
                self.assertAlmostEqual(seq["first_wave_height"], 20.2)
                np.testing.assert_allclose(seq["low_to_resistance_widths"], [20.2, 13.2, 6.2])

    def test_last_flat_extremum_must_reach_frozen_level(self):
        # The final confirmed extremum misses the original horizontal level
        # by less than the generic proximity tolerance. It must not be
        # rescued by a nested start or by treating proximity as contact.
        long = _candles(highs=(110, 110, 109.9))
        short = pd.DataFrame(dict(open=220-long.open, close=220-long.close,
                                  high=220-long.low, low=220-long.high))
        for direction, frame in (("LONG", long), ("SHORT", short)):
            with self.subTest(direction=direction):
                self.assertFalse(list(build_ascending_triangle_pairs(
                    frame, 205, 124, direction=direction)))
                self.assertIsNone(analyze_ascending_triangle(
                    frame, 205, _fresh, direction=direction))

    def test_intermediate_flat_shortfalls_are_bounded(self):
        for missed in (0, 1, 2, 3):
            highs = [110] + [109.9]*missed + [110]*(4-missed)
            lows = [80, 85, 90, 95, 100]
            prices = [60]
            for high, low in zip(highs, lows):
                prices.extend((high, low))
            prices.append(108)
            indices = [0] + list(range(160, 341, 20)) + [350]
            close = np.interp(np.arange(351), indices, prices)
            long = pd.DataFrame(dict(open=close, close=close, high=close+0.1,
                                     low=close-0.1))
            short = pd.DataFrame(dict(open=220-long.open, close=220-long.close,
                                      high=220-long.low, low=220-long.high))
            for direction, frame in (("LONG", long), ("SHORT", short)):
                with self.subTest(direction=direction, missed=missed):
                    pairs = list(build_ascending_triangle_pairs(
                        frame, 345, 208, direction=direction))
                    self.assertEqual(bool(pairs), missed <= 2)
                    if pairs:
                        self.assertEqual(pairs[0][4]["primary_anchor"], 160)

    def test_common_engine_returns_only_valid_fresh_family(self):
        result = analyze_ascending_triangle(_candles(), 205, _fresh)
        self.assertIsNotNone(result)
        self.assertTrue(result.validation["valid"])
        self.assertEqual(result.geometry_family, "ascending_triangle")
        seq = result.pair_metrics["anchor_sequence"]
        self.assertTrue(seq["valid"])
        self.assertAlmostEqual(seq["first_wave_height"], 20.2)
        self.assertEqual(result.start_index, 100)

    def test_other_families_do_not_become_ascending(self):
        for highs, lows in [
            ((110, 110, 110), (90, 90, 90)),
            ((110, 107, 104), (90, 94, 98)),
            ((110, 113, 116), (90, 97, 104)),
        ]:
            with self.subTest(highs=highs, lows=lows):
                self.assertFalse(list(build_ascending_triangle_pairs(_candles(highs, lows), 205, 124)))

    def test_future_bars_cannot_confirm_second_low(self):
        candles = _candles()
        self.assertFalse(list(build_ascending_triangle_pairs(candles, 161, 97)))
        self.assertFalse(list(build_ascending_triangle_pairs(candles.iloc[:162], 161, 97)))
        self.assertTrue(list(build_ascending_triangle_pairs(candles, 205, 124)))

    def test_later_independent_shelf_is_not_hidden_by_older_episode(self):
        indices = [0, 100, 120, 140, 160, 180, 200, 220, 240,
                   260, 280, 300, 320, 330]
        prices = [60, 110, 90, 110, 97, 110, 104, 140, 120,
                  140, 127, 140, 134, 138]
        close = np.interp(np.arange(331), indices, prices)
        candles = pd.DataFrame(dict(open=close, close=close, high=close+0.1,
                                    low=close-0.1))
        pairs = list(build_ascending_triangle_pairs(candles, 325, 196))
        self.assertEqual({round(pair[4]["resistance"], 1) for pair in pairs}, {110.1, 140.1})
        result = analyze_ascending_triangle(candles, 325, _fresh)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result.pair_metrics["anchor_sequence"]["resistance"], 140.1)

    def test_native_pattern_result_and_frozen_projection(self):
        result = analyze_ascending(_candles(), 205)
        self.assertEqual(result["pattern"], "Ascending Triangle")
        self.assertEqual(result["potential"]["method"], "FIRST_WAVE_HEIGHT")
        self.assertAlmostEqual(result["potential"]["geometric_target"], 130.3)
        self.assertEqual(result["potential"]["percent"], round(20.2/110.1*100, 2))
        self.assertIsNone(calculate_potential_move("Ascending Triangle", {"pair_metrics": {}}))

    def test_compression_frozen_target_integrity_both_directions(self):
        from copy import deepcopy
        from decimal import Decimal
        import json
        from geometry.ascending_triangle import compression_frozen_reference_target

        long = _candles()
        short = pd.DataFrame(dict(open=220-long.open, close=220-long.close,
                                  high=220-long.low, low=220-long.high))
        for direction, frame, pattern, line_key, level_key in (
            ("LONG", long, "Ascending Triangle", "upper_line", "resistance"),
            ("SHORT", short, "Descending Triangle", "lower_line", "support"),
        ):
            with self.subTest(direction=direction):
                result = analyze_ascending(frame, 205, direction=direction)
                geometry = json.loads(json.dumps(result["geometry"],
                                                 default=lambda value: value.item()))
                sequence = geometry["pair_metrics"]["anchor_sequence"]
                level = Decimal(str(sequence[level_key]))
                first, second = sequence["first_wave_anchors"]
                height = abs(Decimal(str(first["price"])) - Decimal(str(second["price"])))
                target = level + height if direction == "LONG" else level - height
                self.assertEqual(compression_frozen_reference_target(geometry, direction),
                                 (level, target))
                self.assertEqual(result["potential"]["geometric_target"], float(target))
                # Generic Wedge metrics cannot override the actual flat level
                # or first wave, even when they differ.
                alternate = deepcopy(geometry)
                alternate["pair_metrics"].update(reference_price=1, start_width=1)
                self.assertEqual(compression_frozen_reference_target(alternate, direction),
                                 (level, target))
                self.assertEqual(calculate_potential_move(pattern, alternate),
                                 result["potential"])
                opposite = "SHORT" if direction == "LONG" else "LONG"
                self.assertIsNone(compression_frozen_reference_target(geometry, opposite))
                for key, value in (("first_wave_height", float(height)+1),
                                   (level_key, float(level)+1),
                                   ("first_wave_single", False)):
                    broken = deepcopy(geometry)
                    broken["pair_metrics"]["anchor_sequence"][key] = value
                    self.assertIsNone(compression_frozen_reference_target(broken, direction))
                    self.assertIsNone(calculate_potential_move(pattern, broken))
                broken = deepcopy(geometry)
                broken[line_key]["intercept"] += 1
                self.assertIsNone(compression_frozen_reference_target(broken, direction))
                broken = deepcopy(geometry)
                broken["pair_metrics"]["anchor_sequence"]["first_wave_anchors"].reverse()
                self.assertIsNone(compression_frozen_reference_target(broken, direction))

    def test_real_native_snapshot_has_horizontal_resistance(self):
        import json
        from signal_geometry_producer import build_wedge_geometry_snapshot
        candles = _candles(highs=(110, 109.9, 110.1))
        candles["time"] = (np.arange(len(candles))+1)*300_000
        result = analyze_ascending(candles, 205)
        self.assertEqual(result["pattern"], "Ascending Triangle")
        # A zero upper slope must not leak Infinity into durable JSON.
        json.dumps(result, allow_nan=False, default=lambda value: value.item())
        snapshot = build_wedge_geometry_snapshot(
            "ascending-test", "TESTUSDT", "5", result["geometry"], candles,
            now_ms=int(candles.iloc[205]["time"])+300_000,
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["boundaries"][0]["kind"], "horizontal-ray")
        self.assertEqual(snapshot["boundaries"][0]["anchors"], [
            {"bar_open_time_ms": int(candles.iloc[100]["time"]), "price": 110.1},
        ])
        self.assertEqual(snapshot["boundaries"][1]["kind"], "ray")

    def test_short_mirror_uses_same_causal_engine_and_snapshot(self):
        import json
        from signal_geometry_producer import build_wedge_geometry_snapshot
        from scanner_geometry_cursor import project_frozen_geometry_to_robot_1m

        long = _candles()
        # Synthetic reflection solely for a mirrored geometry contract test.
        short = pd.DataFrame(dict(open=220-long.open, close=220-long.close,
                                  high=220-long.low, low=220-long.high))
        short["time"] = (np.arange(len(short))+1)*300_000
        self.assertFalse(list(build_ascending_triangle_pairs(short, 161, 97, direction="SHORT")))
        self.assertFalse(list(build_ascending_triangle_pairs(short, 205, 124)))
        pairs = list(build_ascending_triangle_pairs(short, 205, 124, direction="SHORT"))
        self.assertTrue(pairs)
        upper, lower, highs, lows, seq = pairs[0]
        self.assertEqual(seq["family"], "descending_triangle")
        self.assertEqual((seq["primary_anchor"], seq["secondary_anchor"]), (100, 120))
        self.assertAlmostEqual(seq["support"], 109.9)
        self.assertAlmostEqual(seq["first_wave_height"], 20.2)
        np.testing.assert_allclose(seq["high_to_support_widths"], [20.2, 13.2, 6.2])
        self.assertLess(upper["line"]["slope"], 0)
        self.assertEqual(lower["line"]["slope"], 0)
        self.assertEqual(lower["line"]["second_index"], 140)
        result = analyze_ascending(short, 205, direction="SHORT")
        self.assertEqual(result["pattern"], "Descending Triangle")
        self.assertEqual(result["potential"]["direction"], "DOWN")
        self.assertAlmostEqual(result["potential"]["geometric_target"], 89.7)
        self.assertEqual(result["potential"]["signed_percent"], -round(20.2/109.9*100, 2))
        geometry = result["geometry"]
        json.dumps(geometry, allow_nan=False, default=lambda value: value.item())
        projected = project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5")
        self.assertEqual(projected["lower_line"]["slope"], 0)
        self.assertAlmostEqual(projected["lower_line"]["intercept"], 109.9)
        snapshot = build_wedge_geometry_snapshot(
            "descending-test", "TESTUSDT", "5", geometry, short,
            now_ms=int(short.iloc[205]["time"])+300_000)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["boundaries"][0]["kind"], "ray")
        self.assertEqual(snapshot["boundaries"][1]["kind"], "horizontal-ray")
        self.assertEqual(snapshot["boundaries"][1]["anchors"][0]["bar_open_time_ms"],
                         int(short.iloc[100]["time"]))
        self.assertAlmostEqual(snapshot["boundaries"][1]["anchors"][0]["price"], 109.9)

    def test_short_archived_jasmy_closed_prefix(self):
        """Retrospective earlier prefix, not the owner's rejected original cutoff."""
        import json
        from pathlib import Path
        from geometry.evaluation import evaluate_candidate_pair
        from signal_geometry_producer import build_wedge_geometry_snapshot

        path = Path(__file__).parent / "fixtures" / "geometry_gold" / (
            "JASMYUSDT_5m_triangle_no_geometry_20261012.json")
        source = json.loads(path.read_text(encoding="utf-8"))
        frame = pd.DataFrame(source["candles"], columns=source["columns"])
        cutoff = 102
        prefix = frame.iloc[:cutoff+1].copy()

        def identities(candles):
            return [(u["anchor_index"], u["second_index"],
                     l["anchor_index"], l["second_index"])
                    for u, l, _, _, _ in build_ascending_triangle_pairs(
                        candles, cutoff, round(len(prefix)*0.60), direction="SHORT")]

        identity = (50, 99, 53, 96)
        self.assertIn(identity, identities(prefix))
        self.assertEqual(identities(prefix), identities(frame))
        pairs = list(build_ascending_triangle_pairs(
            prefix, cutoff, round(len(prefix)*0.60), direction="SHORT"))
        upper, lower, highs, lows, seq = next(
            pair for pair in pairs
            if (pair[0]["anchor_index"], pair[0]["second_index"],
                pair[1]["anchor_index"], pair[1]["second_index"]) == identity)
        self.assertEqual(seq["family"], "descending_triangle")
        self.assertAlmostEqual(seq["support"], 0.004984)
        self.assertAlmostEqual(seq["first_wave_height"], 0.000112)
        self.assertEqual([p["index"] for p in seq["first_wave_anchors"]], [50, 53])
        evaluated = evaluate_candidate_pair(
            upper, lower, highs=highs, lows=lows,
            current_index=cutoff, candles=prefix, ascending_sequence=seq)
        winner = analyze_ascending_triangle(prefix, cutoff, _fresh, direction="SHORT")
        repeated = analyze_ascending_triangle(frame, cutoff, _fresh, direction="SHORT")
        # Freeze the actual archived rejection, not just candidate construction.
        self.assertIsNotNone(evaluated)
        self.assertEqual(evaluated.validation["failed_checks"], ["slopes"])
        self.assertIsNone(winner)
        self.assertIsNone(repeated)
        self.assertEqual(winner is None, repeated is None)
        if winner is not None:
            self.assertEqual(winner.to_dict(), repeated.to_dict())
            self.assertTrue(winner.validation["valid"])
            self.assertEqual(winner.geometry_family, "descending_triangle")
            result = analyze_ascending(prefix, cutoff, direction="SHORT")
            self.assertEqual(result["pattern"], "Descending Triangle")
            self.assertLess(result["potential"]["signed_percent"], 0)
            snapshot = build_wedge_geometry_snapshot(
                "short-real-m5", source["symbol"], "5", result["geometry"], frame,
                now_ms=int(prefix.iloc[-1]["time"])+300_000)
            self.assertIsNotNone(snapshot)
            self.assertEqual(len(snapshot["bars"]), cutoff+1)
            self.assertEqual(snapshot["boundaries"][1]["kind"], "horizontal-ray")
        print("DESCENDING_REAL_M5", json.dumps({
            "symbol": source["symbol"], "decision_index": cutoff,
            "constructed_anchors": identity, "support": seq["support"],
            "first_wave_height": seq["first_wave_height"],
            "pair_validation": evaluated.validation if evaluated is not None else None,
            "admitted_geometry": winner is not None,
            "winner_start": winner.start_index if winner is not None else None,
        }, default=lambda value: value.item(), sort_keys=True))

    def test_short_archived_cake_closed_prefix(self):
        """Real archived OHLC at an earlier causal cutoff; not a trade receipt."""
        import json
        from pathlib import Path
        from geometry.evaluation import evaluate_candidate_pair
        from signal_geometry_producer import build_wedge_geometry_snapshot

        path = (Path(__file__).parent / "fixtures" / "l_shape_currency"
                / "CAKEUSDT_5m_window.json")
        source = json.loads(path.read_text(encoding="utf-8"))
        frame = pd.DataFrame(source["candles"])
        cutoff = 125
        prefix = frame.iloc[:cutoff+1].copy()
        span = round(len(prefix)*0.60)
        def candidates(candles):
            return list(build_ascending_triangle_pairs(
                candles, cutoff, span, direction="SHORT"))
        def identity(pair):
            u, l = pair[:2]
            return (u["anchor_index"], u["second_index"],
                    l["anchor_index"], l["second_index"])
        pairs = candidates(prefix)
        self.assertEqual([identity(p) for p in pairs],
                         [identity(p) for p in candidates(frame)])
        expected = (91, 122, 80, 117)
        self.assertIn(expected, [identity(p) for p in pairs])
        upper, lower, highs, lows, seq = next(
            p for p in pairs if identity(p) == expected)
        self.assertAlmostEqual(seq["support"], 2.665)
        self.assertAlmostEqual(seq["first_wave_height"], 0.061)
        self.assertEqual([p["index"] for p in seq["first_wave_anchors"]], [80, 91])
        evaluated = evaluate_candidate_pair(
            upper, lower, highs=highs, lows=lows,
            current_index=cutoff, candles=prefix, ascending_sequence=seq)
        winner = analyze_ascending_triangle(prefix, cutoff, _fresh, direction="SHORT")
        repeated = analyze_ascending_triangle(frame, cutoff, _fresh, direction="SHORT")
        self.assertEqual(winner is None, repeated is None)
        self.assertIsNotNone(winner)
        self.assertIsNotNone(repeated)
        self.assertEqual((winner.upper_line["anchor_index"], winner.upper_line["second_index"],
                          winner.lower_line["anchor_index"], winner.lower_line["second_index"]), expected)
        if winner is not None:
            self.assertEqual(winner.to_dict(), repeated.to_dict())
            self.assertTrue(winner.validation["valid"])
            result = analyze_ascending(prefix, cutoff, direction="SHORT")
            self.assertEqual(result["pattern"], "Descending Triangle")
            self.assertLess(result["potential"]["signed_percent"], 0)
            snapshot = build_wedge_geometry_snapshot(
                "short-real-cake", source["symbol"], "5", result["geometry"], frame,
                now_ms=int(prefix.iloc[-1]["time"])+300_000)
            self.assertIsNotNone(snapshot)
            self.assertEqual(len(snapshot["bars"]), cutoff+1)
            self.assertEqual(snapshot["boundaries"][1]["kind"], "horizontal-ray")
        print("DESCENDING_REAL_M5_CAKE", json.dumps({
            "symbol": source["symbol"], "decision_index": cutoff,
            "constructed_anchors": expected, "support": seq["support"],
            "first_wave_height": seq["first_wave_height"],
            "pair_validation": evaluated.validation if evaluated is not None else None,
            "admitted_geometry": winner is not None,
            "winner_start": winner.start_index if winner is not None else None,
        }, default=lambda value: value.item(), sort_keys=True))

    def test_existing_real_m5_prefixes_construct_causal_candidates(self):
        """Actual archived OHLC, not a reconstruction of a historical signal.

        The discovered windows are regression controls for the previously
        observed full evaluation, not owner-approved ascending exemplars.
        Preserve the rejected case and the exact native M5 → M1 handoff.
        """
        import json
        from pathlib import Path
        from time import perf_counter
        from geometry.evaluation import evaluate_candidate_pair
        from scanner_geometry_cursor import (build_scanner_geometry_cursor_anchor,
                                             project_frozen_geometry_to_robot_1m)
        from signal_geometry_producer import build_wedge_geometry_snapshot

        root = Path(__file__).resolve().parent / "fixtures" / "geometry_gold"
        cases = [
            ("EIGENUSDT_5m_early_impulse_20261124.json", 137, (95, 128, 91, 134), True),
            ("CLUSDT_5m_strict_lower_20261112.json", 192, (140, 189, 138, 169), True),
            ("KERNELUSDT_5m_triangle_split_first_wave_20261012.json", 141, (84, 118, 108, 138), False),
        ]
        for filename, cutoff, identity, admitted in cases:
            with self.subTest(fixture=filename, cutoff=cutoff):
                source = json.loads((root / filename).read_text(encoding="utf-8"))
                if "ohlc_int" in source:
                    frame = pd.DataFrame(source["ohlc_int"], columns=["open","high","low","close"])
                    frame = frame / source["price_scale"]
                else:
                    frame = pd.DataFrame(source["candles"], columns=source["columns"])
                    if "time" not in frame and "price_scale" in source:
                        frame[["open","high","low","close"]] = frame[["open","high","low","close"]] / source["price_scale"]
                if "time" not in frame:
                    first_open = source.get("first_open_ms", source.get("first_open_time_ms"))
                    frame["time"] = [first_open + i * 300_000 for i in range(len(frame))]
                prefix = frame.iloc[:cutoff+1].copy()
                pairs = list(build_ascending_triangle_pairs(prefix, cutoff, round(len(prefix)*0.60)))

                def anchors(pair):
                    upper, lower = pair[:2]
                    return (upper["anchor_index"], upper["second_index"],
                            lower["anchor_index"], lower["second_index"])

                self.assertIn(identity, [anchors(pair) for pair in pairs])
                # Feeding later candles to the constructor must give the
                # same candidate identities at the historical closed cutoff.
                self.assertEqual([anchors(pair) for pair in pairs],
                    [anchors(pair) for pair in build_ascending_triangle_pairs(
                        frame, cutoff, round(len(prefix)*0.60))])
                upper, lower, highs, lows, seq = next(p for p in pairs if anchors(p) == identity)
                first, second = seq["first_wave_anchors"]
                self.assertEqual(seq["first_wave_height"], abs(float(first["price"])-float(second["price"])))
                evaluated = evaluate_candidate_pair(
                    upper, lower, highs=highs, lows=lows,
                    current_index=cutoff, candles=prefix, ascending_sequence=seq,
                )
                start = perf_counter()
                winner = analyze_ascending_triangle(prefix, cutoff, _fresh)
                elapsed_ms = round((perf_counter()-start)*1000, 3)
                self.assertEqual(winner is not None, admitted)
                if winner is not None:
                    self.assertEqual((winner.upper_line["anchor_index"], winner.upper_line["second_index"],
                                      winner.lower_line["anchor_index"], winner.lower_line["second_index"]), identity)
                    self.assertTrue(winner.validation["valid"])
                    self.assertTrue(winner.pair_metrics["anchor_sequence"]["valid"])
                    self.assertTrue(_fresh(winner.start_index, winner.end_index,
                                           winner.apex["index"], cutoff))
                    geometry = winner.to_dict()
                    projected = project_frozen_geometry_to_robot_1m(geometry, source_timeframe="5")
                    self.assertEqual(projected["upper_line"]["slope"], 0)
                    self.assertAlmostEqual(projected["upper_line"]["intercept"], seq["resistance"])
                    self.assertAlmostEqual(projected["lower_line"]["slope"], winner.lower_line["slope"]/5)
                    self.assertAlmostEqual(projected["apex"]["index"], cutoff + (winner.apex["index"]-cutoff)*5)
                    self.assertEqual(projected["pair_metrics"]["anchor_sequence"]["first_wave_height"], seq["first_wave_height"])
                    source_time = int(prefix.iloc[-1]["time"])
                    cursor = build_scanner_geometry_cursor_anchor(geometry_index=cutoff,
                        source_candle_time_ms=source_time, timeframe="1")
                    self.assertEqual(cursor["source_candle_time_ms"], source_time)
                    snapshot = build_wedge_geometry_snapshot("real-m5", source["symbol"], "5", geometry,
                        frame, now_ms=source_time+300_000)
                    self.assertIsNotNone(snapshot)
                    self.assertEqual(len(snapshot["bars"]), cutoff+1)
                    self.assertEqual(snapshot["boundaries"][0]["kind"], "horizontal-ray")
                    self.assertEqual(snapshot["boundaries"][0]["anchors"][0]["bar_open_time_ms"],
                                     int(frame.iloc[identity[0]]["time"]))
                    self.assertAlmostEqual(snapshot["boundaries"][0]["anchors"][0]["price"], seq["resistance"])
                print("ASCENDING_REAL_M5", json.dumps({
                    "symbol": source["symbol"], "decision_index": cutoff,
                    "constructed_anchors": identity,
                    "resistance": seq["resistance"], "first_wave_height": seq["first_wave_height"],
                    "pair_validation": evaluated.validation if evaluated is not None else None,
                    "admitted_geometry": winner is not None,
                    "winner_start": winner.start_index if winner is not None else None,
                    "elapsed_ms": elapsed_ms,
                }, default=lambda value: value.item(), sort_keys=True))
