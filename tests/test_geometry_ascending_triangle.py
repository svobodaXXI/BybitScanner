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
