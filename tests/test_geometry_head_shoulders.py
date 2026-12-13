import json
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import unittest

import pandas as pd

from geometry.head_shoulders import (
    evaluate_head_shoulders, find_head_shoulders, build_head_shoulders_snapshot,
    build_head_shoulders_source, head_shoulders_neckline_price,
    head_shoulders_measured_projection,
    validate_head_shoulders_source,
)
from signal_geometry_snapshot import validate_snapshot
from scanner_geometry_cursor import project_latest_geometry_index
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

    def test_bounded_confirmations_preserve_original_source_cutoff(self):
        from geometry.head_shoulders import find_head_shoulders_confirmations

        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
                    columns = ["open", "high", "low", "close"]
                    previous_time = int(frame.iloc[52]["time"])
                    previous_ohlc = tuple(frame.iloc[52][columns])
                    now = int(frame.iloc[54]["time"])+300000
                    prefix = frame.iloc[:55].copy()

                    def collect(data=prefix, **changes):
                        args = dict(previous_source_time_ms=previous_time,
                                    previous_source_ohlc=previous_ohlc,
                                    now_ms=now, max_span=40)
                        args.update(changes)
                        return find_head_shoulders_confirmations(data, **args)

                    original = find_head_shoulders(frame, 53, max_span=40)
                    self.assertIsNotNone(original)
                    self.assertIsNone(find_head_shoulders(frame, 54, max_span=40))
                    self.assertEqual(collect(), (original,))
                    self.assertEqual(collect(prefix.iloc[:54]), (original,))
                    source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", original, prefix, now_ms=now)
                    self.assertIsNotNone(source)
                    self.assertEqual(source["scanner_source_candle_time_ms"],
                                     int(frame.iloc[53]["time"]))
                    self.assertEqual(source, build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", original, frame.iloc[:54],
                        now_ms=int(frame.iloc[53]["time"])+300000))
                    self.assertTrue(validate_head_shoulders_source(source))
                    self.assertEqual(collect(previous_source_time_ms=int(frame.iloc[53]["time"]),
                                             previous_source_ohlc=tuple(frame.iloc[53][columns])), ())
                    self.assertEqual(collect(previous_source_time_ms=int(frame.iloc[54]["time"]),
                                             previous_source_ohlc=tuple(frame.iloc[54][columns])), ())
                    self.assertIsNone(collect(previous_source_time_ms=None))
                    self.assertIsNone(collect(previous_source_time_ms=previous_time-200*300000))
                    self.assertIsNone(collect(previous_source_ohlc=(1, 2, 1, 2)))
                    self.assertIsNone(collect(now_ms=now-1))
                    self.assertIsNone(collect(prefix.drop(index=53)))
                    bad = prefix.copy()
                    bad.loc[54, "low"] = float("nan")
                    self.assertIsNone(collect(bad))
                    shifted = prefix.iloc[2:].reset_index(drop=True)
                    shifted_found = collect(shifted)
                    self.assertEqual(len(shifted_found), 1)
                    self.assertEqual(shifted_found[0]["current_index"], 51)
                    shifted_source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", shifted_found[0], shifted, now_ms=now)
                    self.assertEqual(source["scanner_formation_id"],
                                     shifted_source["scanner_formation_id"])
                    self.assertEqual(source["scanner_source_candle_time_ms"],
                                     shifted_source["scanner_source_candle_time_ms"])

    def test_shared_segmentation_same_side_and_ambiguous_bar(self):
        def p(i, price, side):
            return dict(index=i, price=price, type=side)
        highs = [p(3, 110, "high"), p(7, 111, "high"),
                 p(15, 120, "high"), p(20, 118, "high"), p(30, 115, "high")]
        lows = [p(11, 100, "low"), p(20, 99, "low"), p(25, 101, "low")]
        self.assertEqual([[p["index"] for _, p in seg]
                          for seg in swing_segments(highs, lows)], [[7, 11, 15], [25, 30]])


    def test_native_frozen_snapshot_all_six(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [i*300000 for i in range(len(frame))]
                    g = find_head_shoulders(frame, 53, max_span=40)
                    self.assertIsNotNone(g)
                    def build(f=frame, geom=g, now=54*300000, tf="5"):
                        return build_head_shoulders_snapshot(
                            "hs-source", "TESTUSDT", tf, geom, f, now_ms=now)
                    snapshot = build()
                    self.assertIsNotNone(snapshot)
                    self.assertEqual(len(snapshot["bars"]), 54)
                    self.assertEqual(len(snapshot["boundaries"]), 5)
                    neck = snapshot["boundaries"][0]
                    self.assertEqual(neck["kind"], "ray")
                    self.assertEqual(neck["anchors"], [
                        dict(bar_open_time_ms=g["anchors"][i]["index"]*300000,
                             price=g["anchors"][i]["price"]) for i in (1, 3)])
                    for i, segment in enumerate(snapshot["boundaries"][1:]):
                        self.assertEqual(segment["kind"], "segment")
                        self.assertEqual(segment["anchors"], [
                            dict(bar_open_time_ms=g["anchors"][j]["index"]*300000,
                                 price=g["anchors"][j]["price"]) for j in (i, i+1)])
                    encoded, digest = validate_snapshot(
                        snapshot, candidate_id="hs-source", symbol="TESTUSDT", timeframe="5")
                    self.assertTrue(encoded)
                    self.assertEqual(len(digest), 64)
                    with self.assertRaises(ValueError):
                        validate_snapshot(snapshot, candidate_id="wrong",
                                          symbol="TESTUSDT", timeframe="5")
                    self.assertEqual(snapshot, build(frame.iloc[:54]))
                    changed = frame.copy()
                    changed.loc[54:, ["open","high","low","close"]] = float("nan")
                    self.assertEqual(snapshot, build(changed))
                    self.assertIsNone(build(now=54*300000-1))
                    self.assertIsNone(build(tf="1"))
                    bad = frame.copy()
                    bad.loc[20, "time"] += 300000
                    self.assertIsNone(build(bad))
                    bad = deepcopy(g)
                    bad["neckline"]["slope"] += 1
                    self.assertIsNone(build(geom=bad))
                    bad = deepcopy(g)
                    bad["anchors"][2]["price"] += 1
                    self.assertIsNone(build(geom=bad))


    def test_source_identity_and_one_neckline_timestamp_projection(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
                    cutoff = 53
                    as_of = int(frame.iloc[cutoff]["time"]) + 300000
                    g = find_head_shoulders(frame, cutoff, max_span=40)
                    source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", g, frame, now_ms=as_of)
                    self.assertIsNotNone(source)
                    self.assertEqual(source["scanner_formation_id"], ":".join(
                        str(int(frame.iloc[i]["time"])) for i in (10,20,30,40,50)))
                    self.assertEqual(source["pattern"], "Head and Shoulders" if direction == "SHORT"
                                     else "Inverse Head and Shoulders")
                    self.assertNotIn("robot_handoff_ready", source)
                    self.assertNotIn("signal", source)
                    self.assertNotIn("apex", source["geometry"])
                    self.assertNotIn("upper_line", source["geometry"])
                    self.assertNotIn("lower_line", source["geometry"])
                    source_time = source["scanner_source_candle_time_ms"]
                    for elapsed in (0, 60000, 300000, 900000):
                        at = source_time + elapsed
                        self.assertEqual(project_latest_geometry_index(
                            source, latest_closed_candle_time_ms=at), cutoff+elapsed//60000)
                        self.assertAlmostEqual(head_shoulders_neckline_price(source, at),
                            150+slope*(cutoff-20+elapsed/300000))
                    self.assertIsNone(head_shoulders_neckline_price(source, source_time-100*300000))
                    shifted = frame.iloc[2:].reset_index(drop=True)
                    shifted_g = find_head_shoulders(shifted, cutoff-2, max_span=40)
                    shifted_source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", shifted_g, shifted, now_ms=as_of)
                    self.assertIsNotNone(shifted_source)
                    self.assertEqual(source["scanner_formation_id"], shifted_source["scanner_formation_id"])
                    self.assertEqual(source_time, shifted_source["scanner_source_candle_time_ms"])
                    self.assertEqual(head_shoulders_neckline_price(source, as_of),
                                     head_shoulders_neckline_price(shifted_source, as_of))
                    self.assertIsNone(build_head_shoulders_source(
                        "source-test", "TESTUSDT", "1", g, frame, now_ms=as_of))


    def test_native_archived_preceding_trend_context(self):
        root = Path(__file__).parent / "fixtures" / "geometry_gold"
        cases = [
            ("PENGSTOCKUSDT_5m_upper_ray_20261125.json", 97,
             [70,79,84,91,94], [44,47,49,58], "SHORT"),
            ("USUALUSDT_5m_adjacent_boundary_20261125.json", 180,
             [160,162,167,175,177], [136,143,149,154], "LONG"),
            ("ORCAUSDT_5m_strict_contact_20261106.json", 104,
             [76,79,90,100,101], [53,58,66,70], "SHORT"),
        ]
        for name, cutoff, indices, prior_indices, direction in cases:
            with self.subTest(name=name):
                obj = json.loads((root / name).read_text())
                # Compact ohlc_int fixtures have implicit O/H/L/C columns;
                # ordinary candles fixtures declare their own column order.
                if "ohlc_int" in obj and "columns" not in obj:
                    frame = pd.DataFrame(obj["ohlc_int"], columns=["open", "high", "low", "close"])
                else:
                    frame = pd.DataFrame(obj.get("ohlc_int", obj.get("candles")),
                                         columns=obj["columns"])
                if obj.get("price_scale"):
                    frame[["open","high","low","close"]] /= obj["price_scale"]
                g = find_head_shoulders(frame, cutoff, max_span=round((cutoff+1)*.6))
                self.assertIsNotNone(g)
                self.assertEqual(g["direction"], direction)
                self.assertEqual([p["index"] for p in g["anchors"]], indices)
                context = g["preceding_trend_context"]
                self.assertEqual(context["status"], "ALIGNED")
                self.assertEqual([p["index"] for p in context["anchors"]], prior_indices)
                self.assertEqual(g, find_head_shoulders(
                    frame.iloc[:cutoff+1], cutoff, max_span=round((cutoff+1)*.6)))

    def test_missing_trend_context_is_not_manufactured(self):
        for direction in ("SHORT", "LONG"):
            frame, anchors = synthetic(direction, 0)
            g = evaluate_head_shoulders(frame, 53, anchors, direction=direction)
            self.assertIsNotNone(g)
            self.assertEqual(g["preceding_trend_context"], {"status": "UNKNOWN", "anchors": []})


    def test_additional_archive_geometry_followup(self):
        """Offline replay of additional windows; no entry or invalidation policy."""
        root = Path(__file__).parent / "fixtures"
        # cutoff, ordered anchors, direction, trend, first later neck close,
        # first adverse head wick, first adverse shoulder wick, first neck wick.
        cases = {
            "geometry_gold/BSVUSDT_5m_false_box_20260928.json": [
                (81, [63,69,71,74,78], "LONG", "MIXED", 84,140,136,82),
                (148,[122,125,140,143,145], "LONG", "MIXED", 149,None,None,149),
            ],
            "geometry_gold/CPUSDT_5m_historical_first_impulse_20260923.json": [
                (78,[46,53,64,73,75], "SHORT","ALIGNED",80,114,87,80),
                (106,[75,82,87,97,103], "SHORT","MIXED",181,109,107,172),
                (164,[125,136,148,153,161], "SHORT","ALIGNED",165,198,188,165),
            ],
            "geometry_gold/RPLUSDT_5m_historical_first_impulse_20260923.json": [
                (97,[65,67,73,91,94],"LONG","MIXED",None,None,99,129),
                (174,[138,151,157,164,171],"LONG","MIXED",178,None,175,178),
            ],
            "geometry_locality/1000TOSHIUSDT_5m_window.json": [
                (92,[70,74,78,86,89],"SHORT","ALIGNED",None,124,97,None),
            ],
            "geometry_locality/1000XECUSDT_5m_window.json": [],
            "l_shape_currency/CAKEUSDT_5m_window.json": [
                (120,[95,103,107,112,117],"LONG","MIXED",127,134,132,122),
            ],
        }
        columns = ["open", "high", "low", "close"]
        for name, expected in cases.items():
            with self.subTest(name=name):
                obj = json.loads((root / name).read_text())
                self.assertEqual(str(obj["timeframe"]), "5")
                frame = pd.DataFrame(obj["candles"])
                self.assertTrue((frame["time"].diff().iloc[1:] == 300000).all())
                frame[columns] = frame[columns].astype(float)
                rows = [tuple(Fraction(str(v)) for v in row)
                        for row in frame[columns].itertuples(index=False, name=None)]
                actual = []
                for cutoff in range(9, len(frame)):
                    geometry = find_head_shoulders(
                        frame, cutoff, max_span=round((cutoff + 1) * .6))
                    if geometry is None:
                        continue
                    anchors = geometry["anchors"]
                    ids = [p["index"] for p in anchors]
                    prices = [Fraction(str(p["price"])) for p in anchors]
                    sign = 1 if geometry["direction"] == "SHORT" else -1
                    slope = (prices[3] - prices[1]) / (ids[3] - ids[1])
                    def neck(i):
                        return prices[1] + slope * (i - ids[1])
                    adverse = 1 if sign == 1 else 2
                    toward = 2 if sign == 1 else 1
                    later = range(cutoff + 1, len(rows))
                    close = next((i for i in later
                                  if sign * (rows[i][3] - neck(i)) < 0), None)
                    head = next((i for i in later
                                 if sign * (rows[i][adverse] - prices[2]) > 0), None)
                    shoulder = next((i for i in later
                                     if sign * (rows[i][adverse] - prices[4]) > 0), None)
                    wick = next((i for i in later
                                 if sign * (rows[i][toward] - neck(i)) < 0), None)
                    actual.append((cutoff, ids, geometry["direction"],
                                   geometry["preceding_trend_context"]["status"],
                                   close, head, shoulder, wick))
                    self.assertEqual(geometry, find_head_shoulders(
                        frame.iloc[:cutoff + 1], cutoff,
                        max_span=round((cutoff + 1) * .6)))
                self.assertEqual(actual, expected)


    def test_measured_move_from_frozen_neck_all_six(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
                    g = find_head_shoulders(frame, 53, max_span=40)
                    as_of = int(frame.iloc[53]["time"]) + 300000
                    source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", g, frame, now_ms=as_of)
                    before = deepcopy(source)
                    sign = 1 if direction == "SHORT" else -1
                    for offset in (0, 12345, 60000, 300000, 900000):
                        at = as_of + offset
                        projection = head_shoulders_measured_projection(source, at)
                        self.assertIsNotNone(projection)
                        neck = 150 + slope*(54-20+offset/300000)
                        self.assertAlmostEqual(projection["neckline_price"], neck)
                        self.assertAlmostEqual(projection["head_height"], 24)
                        self.assertAlmostEqual(projection["geometric_target"], neck-sign*24)
                        self.assertEqual(projection["at_ms"], at)
                        self.assertEqual(projection["direction"], direction)
                    self.assertEqual(source, before)
                    self.assertIsNone(head_shoulders_measured_projection(source, as_of-1))
                    bad = deepcopy(source)
                    bad["geometry"]["head_height"] += 1
                    self.assertIsNone(head_shoulders_measured_projection(bad, as_of))
                    bad = deepcopy(source)
                    bad["geometry_snapshot"]["boundaries"][2]["anchors"][1]["price"] += 1
                    self.assertIsNone(head_shoulders_measured_projection(bad, as_of))
                    bad = deepcopy(source)
                    bad["pattern"] = "Triangle Compression"
                    self.assertIsNone(head_shoulders_measured_projection(bad, as_of))
                    if slope < 0:
                        self.assertIsNone(head_shoulders_measured_projection(
                            source, as_of+1000*300000))


    def test_archived_measured_projection_at_close_timestamp(self):
        """Real frozen source parity; close-time geometry, not an entry rule."""
        root = Path(__file__).parent / "fixtures"
        # cut, actual five indices, direction, first later close on other
        # side at close-time, first adverse head wick, first subsequent
        # target touch, first adverse head wick after crossing.
        cases = {
            "geometry_gold/MANAUSDT_5m_triangle_pre_impulse_anchor_20261012.json": [
                (143,[117,123,130,137,140],"SHORT",144,None,None,None),
            ],
            "geometry_gold/LITUSDT_5m_triangle_pre_impulse_anchor_20261012.json": [
                (180,[133,136,150,172,177],"SHORT",181,None,None,None),
            ],
            "geometry_gold/RSRUSDT_5m_triangle_owner_reference_20261012.json": [
                (134,[60,83,104,122,131],"LONG",140,None,141,None),
            ],
            "geometry_gold/JASMYUSDT_5m_triangle_no_geometry_20261012.json": [
                (95,[46,50,53,76,92],"LONG",140,107,None,None),
            ],
            "geometry_gold/PENGSTOCKUSDT_5m_upper_ray_20261125.json": [
                (97,[70,79,84,91,94],"SHORT",108,None,None,None),
            ],
            "geometry_gold/USUALUSDT_5m_adjacent_boundary_20261125.json": [
                (180,[160,162,167,175,177],"LONG",183,186,None,186),
            ],
            "geometry_gold/ORCAUSDT_5m_strict_contact_20261106.json": [
                (104,[76,79,90,100,101],"SHORT",None,None,None,None),
            ],
            "geometry_gold/BSVUSDT_5m_false_box_20260928.json": [
                (81,[63,69,71,74,78],"LONG",82,140,107,140),
                (148,[122,125,140,143,145],"LONG",149,None,157,None),
            ],
            "geometry_gold/CPUSDT_5m_historical_first_impulse_20260923.json": [
                (78,[46,53,64,73,75],"SHORT",80,114,None,114),
                (106,[75,82,87,97,103],"SHORT",181,109,None,None),
                (164,[125,136,148,153,161],"SHORT",165,198,None,198),
            ],
            "geometry_gold/RPLUSDT_5m_historical_first_impulse_20260923.json": [
                (97,[65,67,73,91,94],"LONG",None,None,None,None),
                (174,[138,151,157,164,171],"LONG",178,None,181,None),
            ],
            "geometry_locality/1000TOSHIUSDT_5m_window.json": [
                (92,[70,74,78,86,89],"SHORT",None,124,None,None),
            ],
            "l_shape_currency/CAKEUSDT_5m_window.json": [
                (120,[95,103,107,112,117],"LONG",121,134,None,134),
            ],
        }
        columns = ["open", "high", "low", "close"]
        for name, entries in cases.items():
            obj = json.loads((root / name).read_text())
            self.assertEqual(str(obj["timeframe"]), "5")
            raw = obj.get("ohlc_int", obj.get("candles"))
            frame = (pd.DataFrame(raw) if isinstance(raw[0], dict) else
                     pd.DataFrame(raw, columns=obj.get("columns", columns)))
            scale = int(obj.get("price_scale", 1))
            rows = [tuple(Fraction(str(v))/scale for v in row)
                    for row in frame[columns].itertuples(index=False, name=None)]
            frame[columns] = frame[columns].astype(float)/scale
            if "time" not in frame:
                first = obj.get("first_open_ms", obj.get("first_open_time_ms"))
                self.assertIs(type(first), int)
                self.assertEqual(obj.get("step_ms", 300000), 300000)
                frame["time"] = [first + i*300000 for i in range(len(frame))]
            self.assertTrue((frame["time"].diff().iloc[1:] == 300000).all())
            self.assertTrue((frame["time"] % 300000 == 0).all())
            for cutoff, ids, direction, cross, head, hit, later_head in entries:
                with self.subTest(name=name, cutoff=cutoff):
                    g = find_head_shoulders(frame, cutoff, max_span=ids[-1]-ids[0])
                    self.assertIsNotNone(g)
                    self.assertEqual([p["index"] for p in g["anchors"]], ids)
                    self.assertEqual(g["direction"], direction)
                    as_of = int(frame["time"].iloc[cutoff])+300000
                    source = build_head_shoulders_source(
                        "archive-control", obj["symbol"], "5", g, frame, now_ms=as_of)
                    self.assertIsNotNone(source)
                    self.assertTrue(validate_head_shoulders_source(
                        json.loads(json.dumps(source))))
                    self.assertEqual(source, build_head_shoulders_source(
                        "archive-control", obj["symbol"], "5", g,
                        frame.iloc[:cutoff+1], now_ms=as_of))
                    before = deepcopy(source)
                    sign = 1 if direction == "SHORT" else -1
                    sides = (1,2,1,2,1) if sign == 1 else (2,1,2,1,2)
                    prices = [rows[i][side] for i, side in zip(ids, sides)]
                    slope = (prices[3]-prices[1])/(ids[3]-ids[1])
                    def neck(i):
                        return prices[1] + slope*(i-ids[1])
                    height = sign*(prices[2]-neck(ids[2]))
                    self.assertEqual(g["head_height"], float(height))
                    def check_projection(at_index):
                        at = int(frame["time"].iloc[0])+at_index*300000
                        projection = head_shoulders_measured_projection(source, at)
                        self.assertIsNotNone(projection)
                        self.assertEqual(projection["at_ms"], at)
                        self.assertEqual(projection["direction"], direction)
                        self.assertEqual(projection["neckline_price"], float(neck(at_index)))
                        self.assertEqual(projection["head_height"], float(height))
                        target = neck(at_index)-sign*height
                        self.assertEqual(projection["geometric_target"], float(target))
                        return target
                    check_projection(cutoff+1)
                    # Chart anchors use bar-open indices; the actual source
                    # becomes available only at the last bar's close time.
                    # Those are different coordinates for an inclined ray.
                    # This assertion is evidence, not an entry/expiry gate.
                    self.assertGreaterEqual(sign*(rows[cutoff][3]-neck(cutoff)), 0)
                    self.assertEqual(
                        sign*(rows[cutoff][3]-neck(cutoff+1)) < 0,
                        obj["symbol"] == "BSVUSDT" and cutoff == 148)
                    self.assertEqual(head_shoulders_neckline_price(
                        source, as_of-300000), float(neck(cutoff)))
                    self.assertEqual(head_shoulders_neckline_price(
                        source, as_of), float(neck(cutoff+1)))
                    close_only_crosses = [
                        i for i in range(ids[1], cutoff+1)
                        if sign*(rows[i][3]-neck(i)) >= 0
                        and sign*(rows[i][3]-neck(i+1)) < 0
                    ]
                    self.assertEqual(close_only_crosses, {
                        ("BSVUSDT",148): [143,146,147,148],
                        ("USUALUSDT",180): [179],
                    }.get((obj["symbol"],cutoff), []))
                    adverse, toward = (1,2) if sign == 1 else (2,1)
                    after = range(cutoff+1, len(rows))
                    actual_cross = next((i for i in after
                        if sign*(rows[i][3]-neck(i+1)) < 0), None)
                    actual_head = next((i for i in after
                        if sign*(rows[i][adverse]-prices[2]) > 0), None)
                    self.assertEqual((actual_cross, actual_head), (cross, head))
                    if cross is not None and (head is None or cross < head):
                        target = check_projection(cross+1)
                        # No credit for the crossing bar: extrema inside
                        # that candle may predate the chosen close time.
                        subsequent = range(cross+1,len(rows))
                        self.assertEqual(next((i for i in subsequent
                            if sign*(rows[i][toward]-target) <= 0), None), hit)
                        self.assertEqual(next((i for i in subsequent
                            if sign*(rows[i][adverse]-prices[2]) > 0), None), later_head)
                    self.assertEqual(source, before)


    def test_persisted_source_integrity_all_six(self):
        for direction in ("SHORT", "LONG"):
            for slope in (-.3, 0, .3):
                with self.subTest(direction=direction, slope=slope):
                    frame, _ = synthetic(direction, slope)
                    frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
                    g = find_head_shoulders(frame, 53, max_span=40)
                    as_of = int(frame.iloc[53]["time"]) + 300000
                    source = build_head_shoulders_source(
                        "source-test", "TESTUSDT", "5", g, frame, now_ms=as_of)
                    self.assertIsNotNone(source)
                    stored = json.loads(json.dumps(source))
                    original = deepcopy(stored)
                    self.assertTrue(validate_head_shoulders_source(stored))
                    self.assertTrue(validate_head_shoulders_source(dict(stored, unrelated_field=1)))
                    self.assertEqual(stored, original)
                    for key, value in (
                        ("scanner_formation_id", "wrong"),
                        ("scanner_source_candle_time_ms", as_of),
                        ("symbol", "OTHERUSDT"),
                        ("pattern", "Triangle Compression"),
                        ("timeframe", "1"),
                        ("scanner_source_timeframe", "1"),
                    ):
                        self.assertFalse(validate_head_shoulders_source(dict(stored, **{key: value})))
                    mutations = [
                        (("scanner_geometry_cursor", "geometry_index"), 1),
                        (("geometry", "head_height"), 1),
                        (("geometry", "preceding_trend_context", "status"), "ALIGNED"),
                        (("geometry_snapshot", "boundaries", 0, "anchors", 0, "price"), 1),
                        (("geometry_snapshot", "bars", 30, "high"), 0),
                        (("geometry_snapshot", "bars", 30, "open_time_ms"), as_of),
                    ]
                    for keys, value in mutations:
                        bad = deepcopy(stored)
                        node = bad
                        for key in keys[:-1]:
                            node = node[key]
                        node[keys[-1]] = value
                        self.assertFalse(validate_head_shoulders_source(bad), keys)
        self.assertFalse(validate_head_shoulders_source(None))
        self.assertFalse(validate_head_shoulders_source({}))


class HeadShouldersScannerProducerTests(unittest.TestCase):
    def _frame(self, direction):
        frame, _ = synthetic(direction, 0)
        frame = pd.concat([frame.iloc[[0]]] * 24 + [frame], ignore_index=True)
        frame["time"] = [(1000+i)*300000 for i in range(len(frame))]
        return frame

    def test_scanner_catchup_native_source_and_no_cold_history(self):
        from head_shoulders_scanner import advance_head_shoulders
        from pattern_robot_integration import is_robot_executable_signal

        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                frame = self._frame(direction)
                # Source confirmation is index 77; skip it between passes.
                first = frame.iloc[:78]
                initial = advance_head_shoulders(
                    "TESTUSDT", first, {}, now_ms=int(first.iloc[-1].time))
                self.assertIsNotNone(initial)
                state, ready, count = initial
                self.assertEqual((ready, count), ((), 0))
                second = frame.iloc[:80]
                now = int(second.iloc[-1].time)
                state, ready, count = advance_head_shoulders(
                    "TESTUSDT", second, state, now_ms=now)
                self.assertEqual(count, 1)
                source, = ready
                self.assertEqual(source["geometry"]["direction"], direction)
                self.assertEqual(source["scanner_source_candle_time_ms"], int(frame.iloc[77].time))
                self.assertTrue(is_robot_executable_signal(source, timeframe="5"))
                self.assertEqual(advance_head_shoulders(
                    "TESTUSDT", second, state, now_ms=now)[1], ready)
                self.assertEqual(advance_head_shoulders(
                    "TESTUSDT", second, {}, now_ms=now)[1], ())
                self.assertIsNone(advance_head_shoulders(
                    "TESTUSDT", second.drop(index=76), state, now_ms=now))
                self.assertIsNone(advance_head_shoulders(
                    "TESTUSDT", second, state, now_ms=now+300000))

    def test_scanner_rejects_consumed_close_and_preserves_pending_identity(self):
        from head_shoulders_scanner import advance_head_shoulders
        frame = self._frame("SHORT")
        first = frame.iloc[:78]
        state, _, _ = advance_head_shoulders(
            "TESTUSDT", first, {}, now_ms=int(first.iloc[-1].time))
        second = frame.iloc[:80].copy()
        second.loc[78, ["open", "high", "low", "close"]] = [149, 150, 148, 149]
        next_state, ready, count = advance_head_shoulders(
            "TESTUSDT", second, state, now_ms=int(second.iloc[-1].time))
        self.assertEqual((ready, count, next_state["pending"]), ((), 0, {}))

    def test_scanner_delivery_retry_reuses_frozen_source_and_other_memory(self):
        from unittest.mock import patch
        from head_shoulders_scanner import HeadShouldersScan
        frame = self._frame("SHORT")
        stored = {"unrelated": {"value": 1}}
        def save(value):
            stored.clear()
            stored.update(deepcopy(value))
        with patch("head_shoulders_scanner.load_memory", side_effect=lambda: deepcopy(stored)), \
                patch("head_shoulders_scanner.save_memory", side_effect=save), \
                patch("head_shoulders_scanner._publish", side_effect=[False, True]) as publish:
            first = HeadShouldersScan()
            self.assertEqual(first.process("TESTUSDT", frame.iloc[:78], timeframe="5",
                now_ms=int(frame.iloc[77].time)), (0, 0))
            first.flush()
            second = HeadShouldersScan()
            self.assertEqual(second.process("TESTUSDT", frame.iloc[:80], timeframe="5",
                now_ms=int(frame.iloc[79].time)), (1, 0))
            stored["unrelated"]["value"] = 2
            third = HeadShouldersScan()
            self.assertEqual(third.process("TESTUSDT", frame.iloc[:80], timeframe="5",
                now_ms=int(frame.iloc[79].time)), (0, 1))
            self.assertEqual(publish.call_args_list[0].args[0], publish.call_args_list[1].args[0])
            self.assertEqual(stored["unrelated"]["value"], 2)
            self.assertEqual(stored["head_shoulders_cursor:TESTUSDT:5"]["pending"], {})
