import json
from pathlib import Path
import unittest

import pandas as pd

from geometry.head_shoulders import evaluate_head_shoulders, find_head_shoulders
from geometry.swing_segments import swing_segments


def synthetic(direction, slope):
    sign = 1 if direction == "SHORT" else -1
    ids = [10, 20, 30, 40, 50]
    depths = [12, 0, 24, 0, 12]
    sides = ["high", "low", "high", "low", "high"] if sign == 1 else [
        "low", "high", "low", "high", "low"]
    def neck(i):
        return 150 + slope * (i - 20)
    prices = [neck(i) + sign * d for i, d in zip(ids, depths)]
    anchors = [dict(index=i, price=p, type=t) for i, p, t in zip(ids, prices, sides)]
    mid = [neck(0) + sign * 2] + [
        p + (-.5 if t == "high" else .5) for p, t in zip(prices, sides)
    ] + [neck(60) + sign * 2]
    knots = [0] + ids + [60]
    centers = []
    for a, b, x, y in zip(knots, knots[1:], mid, mid[1:]):
        centers.extend(x + (y - x) * (i - a) / (b - a) for i in range(a, b))
    centers.append(mid[-1])
    frame = pd.DataFrame([dict(open=c, high=c+.5, low=c-.5, close=c) for c in centers])
    return frame, anchors


class HeadShouldersGeometryTests(unittest.TestCase):
    def test_six_neckline_directions_and_frozen_prefix(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, anchors = synthetic(direction, slope)
                    g = evaluate_head_shoulders(frame, 53, anchors, direction=direction)
                    self.assertIsNotNone(g)
                    self.assertAlmostEqual(g["head_height"], 24)
                    self.assertAlmostEqual(g["neckline"]["slope"], slope)
                    self.assertEqual(g["shoulder_depths"], [12, 12])
                    self.assertEqual(g, evaluate_head_shoulders(
                        frame.iloc[:54], 53, anchors, direction=direction))
                    frame.loc[54:, ["open", "high", "low", "close"]] = 1.0
                    self.assertEqual(g, evaluate_head_shoulders(
                        frame, 53, anchors, direction=direction))

    def test_scaled_prices_and_mirror(self):
        frame, anchors = synthetic("SHORT", .3)
        g = evaluate_head_shoulders(frame, 53, anchors, direction="SHORT")
        scaled = evaluate_head_shoulders(frame * 10, 53,
            [dict(p, price=p["price"] * 10) for p in anchors], direction="SHORT")
        self.assertIsNotNone(scaled)
        self.assertAlmostEqual(scaled["head_height"], g["head_height"] * 10)
        mirror = 300 - frame
        mirror[["high", "low"]] = mirror[["low", "high"]].to_numpy()
        inv = evaluate_head_shoulders(mirror, 53, [
            dict(p, price=300-p["price"], type="low" if p["type"]=="high" else "high")
            for p in anchors], direction="LONG")
        self.assertIsNotNone(inv)
        self.assertAlmostEqual(inv["head_height"], g["head_height"])
        self.assertAlmostEqual(inv["neckline"]["slope"], -g["neckline"]["slope"])

    def test_reject_invalid_anchors_and_premature_close(self):
        frame, anchors = synthetic("SHORT", 0)
        self.assertIsNone(evaluate_head_shoulders(frame, 52, anchors, direction="SHORT"))
        self.assertIsNone(evaluate_head_shoulders(frame, 53, anchors, direction="LONG"))
        for j, changes in ((2, {"price": 162}), (3, {"index": 30}),
                           (1, {"price": float("nan")}), (4, {"price": 149}),
                           (1, {"type": "high"})):
            wrong = [dict(p) for p in anchors]
            wrong[j].update(changes)
            self.assertIsNone(evaluate_head_shoulders(frame, 53, wrong, direction="SHORT"))
        frame.loc[45, ["open", "high", "low", "close"]] = [149, 151, 148, 149]
        self.assertIsNone(evaluate_head_shoulders(frame, 53, anchors, direction="SHORT"))

    def test_real_archived_five_anchor_controls_not_reversal_acceptance(self):
        root = Path(__file__).parent / "fixtures" / "geometry_gold"
        cases = [
            ("MANAUSDT_5m_triangle_pre_impulse_anchor_20261012.json", 143,
             [117,123,130,137,140], "SHORT", .001635),
            ("LITUSDT_5m_triangle_pre_impulse_anchor_20261012.json", 180,
             [133,136,150,172,177], "SHORT", .13827777777777778),
            ("RSRUSDT_5m_triangle_owner_reference_20261012.json", 134,
             [60,83,104,122,131], "LONG", .00003951538461538463),
            ("JASMYUSDT_5m_triangle_no_geometry_20261012.json", 95,
             [46,50,53,76,92], "LONG", .00011061538461538435),
        ]
        for name, cutoff, indices, direction, height in cases:
            with self.subTest(name=name):
                obj = json.loads((root / name).read_text())
                frame = pd.DataFrame(obj.get("ohlc_int", obj.get("candles")), columns=obj["columns"])
                if obj.get("price_scale"):
                    frame[["open","high","low","close"]] /= obj["price_scale"]
                sides = ["high","low","high","low","high"] if direction=="SHORT" else [
                    "low","high","low","high","low"]
                anchors = [dict(index=i, price=frame.iloc[i][side], type=side)
                           for i, side in zip(indices, sides)]
                g = evaluate_head_shoulders(frame, cutoff, anchors, direction=direction)
                self.assertIsNotNone(g)
                self.assertAlmostEqual(g["head_height"], height)
                self.assertEqual(find_head_shoulders(frame, cutoff, max_span=indices[-1]-indices[0]), g)
                self.assertEqual(g, evaluate_head_shoulders(
                    frame.iloc[:cutoff+1], cutoff, anchors, direction=direction))


    def test_find_latest_all_six_and_no_rediscovery(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, anchors = synthetic(direction, slope)
                    expected = evaluate_head_shoulders(frame, 53, anchors, direction=direction)
                    self.assertIsNotNone(expected)
                    self.assertEqual(find_head_shoulders(frame, 53, max_span=40), expected)
                    self.assertIsNone(find_head_shoulders(frame, 52, max_span=40))
                    self.assertIsNone(find_head_shoulders(frame, 54, max_span=40))
                    self.assertIsNone(find_head_shoulders(frame, 53, max_span=39))
                    frame.loc[54:, ["open", "high", "low", "close"]] = float("nan")
                    self.assertEqual(find_head_shoulders(frame, 53, max_span=40), expected)

    def test_shared_segmentation_same_side_and_ambiguous_bar(self):
        def p(i, price, side):
            return dict(index=i, price=price, type=side)
        highs = [p(3, 110, "high"), p(7, 111, "high"),
                 p(15, 120, "high"), p(20, 118, "high"), p(30, 115, "high")]
        lows = [p(11, 100, "low"), p(20, 99, "low"), p(25, 101, "low")]
        self.assertEqual([[p["index"] for _, p in seg]
                          for seg in swing_segments(highs, lows)], [[7, 11, 15], [25, 30]])
