"""G-TRI-3: Triangle Compression anchors belong to the local post-impulse formation.

The universal anchor rule (DOCUMENTS/SCANNER_GEOMETRY_CURRENT_COURSE.md) now also
admits triangle pairs: first anchor = extreme ending the preceding impulse, second
anchor = next confirmed opposite-side pivot, plus the owner swing criterion.
Recovered owner cases come from tests/fixtures/geometry_gold/manifest_g_tri_2.json
(PR #479); the synthetic cases prove both impulse directions. No exchange, Scanner,
Telegram or Robot calls.
"""
import unittest

import pandas as pd

from geometry.pair_metrics import calculate_pair_metrics
from tests.geometry_gold import ROOT, run_geometry_gold

G_TRI_2_MANIFEST = ROOT / "tests" / "fixtures" / "geometry_gold" / "manifest_g_tri_2.json"


class RecoveredOwnerTriangleCasesTest(unittest.TestCase):
    def test_pre_impulse_anchors_rejected_and_mega_preserved(self):
        results = {result["symbol"]: result for result in run_geometry_gold(G_TRI_2_MANIFEST)}
        self.assertEqual(
            set(results),
            {"ARXUSDT", "KASUSDT", "LITUSDT", "MANAUSDT", "MEGAUSDT", "KERNELUSDT", "JASMYUSDT"},
        )
        failures = [result for result in results.values() if not result["passed"]]
        self.assertEqual(failures, [], failures)
        self.assertEqual(
            results["MEGAUSDT"]["observed"]["geometry_identity"], [119, 178, 131, 172, 119, 186]
        )


def _triangle_sequence(highs, lows, upper, lower, current_index=60):
    frame = pd.DataFrame([dict(high=104., low=101.) for _ in range(current_index + 1)])
    for point in highs:
        frame.loc[point["index"], "high"] = point["price"]
    for point in lows:
        frame.loc[point["index"], "low"] = point["price"]
    metrics = calculate_pair_metrics(
        {"line": upper}, {"line": lower}, current_index, highs=highs, lows=lows, candles=frame
    )
    return metrics["anchor_sequence"]


class TriangleImpulseDirectionSymmetryTest(unittest.TestCase):
    # After DOWN: terminal LOW10 first, next HIGH40 second, next LOW50 contracts.
    DOWN_UPPER = dict(slope=-.1, intercept=109., anchor_index=40, anchor_price=105., structure_span=20)
    DOWN_LOWER = dict(slope=.05, intercept=99.5, anchor_index=10, anchor_price=100., structure_span=40)

    def test_after_down_impulse_lower_anchor_first_is_valid(self):
        sequence = _triangle_sequence(
            highs=[dict(index=0, price=110.), dict(index=40, price=105.)],
            lows=[dict(index=10, price=100.), dict(index=50, price=102.)],
            upper=self.DOWN_UPPER, lower=self.DOWN_LOWER,
        )
        self.assertEqual(sequence["family"], "triangle")
        self.assertEqual((sequence["primary_anchor"], sequence["secondary_anchor"]), (10, 40))
        self.assertTrue(sequence["first_anchor_terminal"])
        self.assertTrue(sequence["swing_contraction_valid"])
        self.assertTrue(sequence["valid"])

    def test_after_down_impulse_skipped_opposite_pivot_is_rejected(self):
        # HIGH25 is the neighbouring opposite pivot; HIGH40 belongs to a later swing.
        sequence = _triangle_sequence(
            highs=[dict(index=0, price=110.), dict(index=25, price=103.), dict(index=40, price=105.)],
            lows=[dict(index=10, price=100.), dict(index=50, price=102.)],
            upper=self.DOWN_UPPER, lower=self.DOWN_LOWER,
        )
        self.assertEqual(sequence["expected_secondary_index"], 25)
        self.assertFalse(sequence["valid"])

    def test_after_up_impulse_upper_anchor_first_is_valid(self):
        sequence = _triangle_sequence(
            highs=[dict(index=10, price=110.), dict(index=50, price=106.)],
            lows=[dict(index=0, price=95.), dict(index=40, price=100.)],
            upper=dict(slope=-.1, intercept=111., anchor_index=10, anchor_price=110., structure_span=40),
            lower=dict(slope=.05, intercept=98., anchor_index=40, anchor_price=100., structure_span=20),
        )
        self.assertEqual(sequence["family"], "triangle")
        self.assertEqual((sequence["primary_anchor"], sequence["secondary_anchor"]), (10, 40))
        self.assertTrue(sequence["valid"])

    def test_after_up_impulse_lower_anchor_from_older_leg_is_rejected(self):
        # LOW5 precedes the impulse-ending HIGH30: as the chronological first anchor it
        # does not end its leg (LOW0 is lower), and HIGH30 is not its next high.
        sequence = _triangle_sequence(
            highs=[dict(index=15, price=104.5), dict(index=30, price=110.), dict(index=50, price=106.)],
            lows=[dict(index=0, price=95.), dict(index=5, price=97.), dict(index=20, price=99.)],
            upper=dict(slope=-.1, intercept=113., anchor_index=30, anchor_price=110., structure_span=20),
            lower=dict(slope=.05, intercept=96.75, anchor_index=5, anchor_price=97., structure_span=15),
        )
        self.assertEqual(sequence["family"], "triangle")
        self.assertEqual(sequence["primary_anchor"], 5)
        self.assertNotEqual(sequence["expected_secondary_index"], 30)
        self.assertFalse(sequence["valid"])


class TriangleSingleFirstWaveTest(unittest.TestCase):
    """TRI-WAVE-1: A and B are adjacent opposite-type confirmed pivots; a confirmed
    pivot on A's side strictly between them splits the first wave (KERNEL L108-L152-H164)."""

    def test_after_down_impulse_low_between_a_and_b_is_rejected(self):
        # Valid TriangleImpulseDirectionSymmetryTest DOWN case plus LOW25 (103) inside 10->40.
        sequence = _triangle_sequence(
            highs=[dict(index=0, price=110.), dict(index=40, price=105.)],
            lows=[dict(index=10, price=100.), dict(index=25, price=103.), dict(index=50, price=102.)],
            upper=TriangleImpulseDirectionSymmetryTest.DOWN_UPPER,
            lower=TriangleImpulseDirectionSymmetryTest.DOWN_LOWER,
        )
        self.assertEqual(sequence["expected_secondary_index"], 40)
        self.assertTrue(sequence["first_anchor_terminal"])
        self.assertTrue(sequence["swing_contraction_valid"])
        self.assertTrue(sequence["impulse_leg_valid"])
        self.assertEqual(sequence["first_wave_split_index"], 25)
        self.assertFalse(sequence["first_wave_single"])
        self.assertFalse(sequence["valid"])

    def test_after_up_impulse_high_between_a_and_b_is_rejected(self):
        # Valid UP case (HIGH10 -> LOW40) plus HIGH25 (107) inside 10->40.
        sequence = _triangle_sequence(
            highs=[dict(index=10, price=110.), dict(index=25, price=107.), dict(index=50, price=106.)],
            lows=[dict(index=0, price=95.), dict(index=40, price=100.)],
            upper=dict(slope=-.1, intercept=111., anchor_index=10, anchor_price=110., structure_span=40),
            lower=dict(slope=.05, intercept=98., anchor_index=40, anchor_price=100., structure_span=20),
        )
        self.assertEqual(sequence["expected_secondary_index"], 40)
        self.assertTrue(sequence["first_anchor_terminal"])
        self.assertTrue(sequence["swing_contraction_valid"])
        self.assertEqual(sequence["first_wave_split_index"], 25)
        self.assertFalse(sequence["valid"])

    def test_adjacent_anchors_keep_single_wave(self):
        sequence = _triangle_sequence(
            highs=[dict(index=0, price=110.), dict(index=40, price=105.)],
            lows=[dict(index=10, price=100.), dict(index=50, price=102.)],
            upper=TriangleImpulseDirectionSymmetryTest.DOWN_UPPER,
            lower=TriangleImpulseDirectionSymmetryTest.DOWN_LOWER,
        )
        self.assertIsNone(sequence["first_wave_split_index"])
        self.assertTrue(sequence["first_wave_single"])
        self.assertTrue(sequence["valid"])


class TriangleImpulseLegTest(unittest.TestCase):
    """TRI-START: the coarse leg ending at A (from O, the opposite extreme since M) must
    exceed the next wave A->B. Here A = LOW10 at 100, B = HIGH40 at 110, C = LOW50 at 104."""

    UPPER = dict(slope=-.1, intercept=114., anchor_index=40, anchor_price=110., structure_span=20)
    LOWER = dict(slope=.05, intercept=99.5, anchor_index=10, anchor_price=100., structure_span=40)

    def _sequence(self, highs, lows):
        return _triangle_sequence(highs=highs, lows=lows, upper=self.UPPER, lower=self.LOWER)

    def test_rally_origin_after_a_micro_dip_is_rejected(self):
        # M = LOW0 (98) is beyond A; O = HIGH5 (101): leg 1 < wave A->B 10. Same shape as ARX 108->113->124.
        sequence = self._sequence(
            highs=[dict(index=5, price=101.), dict(index=40, price=110.)],
            lows=[dict(index=0, price=98.), dict(index=10, price=100.), dict(index=50, price=104.)],
        )
        self.assertTrue(sequence["first_anchor_terminal"])
        self.assertTrue(sequence["swing_contraction_valid"])
        self.assertEqual(sequence["impulse_leg_origin_index"], 5)
        self.assertFalse(sequence["impulse_leg_valid"])
        self.assertFalse(sequence["valid"])

    def test_dominant_incoming_leg_is_valid(self):
        # Same pivots, but O = HIGH5 at 112: leg 12 > wave 10.
        sequence = self._sequence(
            highs=[dict(index=5, price=112.), dict(index=40, price=110.)],
            lows=[dict(index=0, price=98.), dict(index=10, price=100.), dict(index=50, price=104.)],
        )
        self.assertEqual(sequence["impulse_leg_origin_index"], 5)
        self.assertTrue(sequence["impulse_leg_valid"])
        self.assertTrue(sequence["valid"])

    def test_equal_leg_and_wave_is_rejected(self):
        sequence = self._sequence(
            highs=[dict(index=5, price=110.), dict(index=40, price=110.)],
            lows=[dict(index=0, price=98.), dict(index=10, price=100.), dict(index=50, price=104.)],
        )
        self.assertFalse(sequence["impulse_leg_valid"])

    def test_without_m_the_leg_starts_at_the_analysed_history(self):
        # No earlier low beyond 100: O is the highest high before A (HIGH2 at 115).
        sequence = self._sequence(
            highs=[dict(index=2, price=115.), dict(index=5, price=101.), dict(index=40, price=110.)],
            lows=[dict(index=10, price=100.), dict(index=50, price=104.)],
        )
        self.assertEqual(sequence["impulse_leg_origin_index"], 2)
        self.assertTrue(sequence["impulse_leg_valid"])

    def test_no_opposite_pivot_between_m_and_a_is_rejected(self):
        # Insufficient history: no confirmed high before A at all.
        sequence = self._sequence(
            highs=[dict(index=40, price=110.)],
            lows=[dict(index=10, price=100.), dict(index=50, price=104.)],
        )
        self.assertIsNone(sequence["impulse_leg_origin_index"])
        self.assertFalse(sequence["impulse_leg_valid"])
        self.assertFalse(sequence["valid"])


class StructuralFirstWaveExtensionTest(unittest.TestCase):
    def _owner_case(self, mirror=False):
        # Exact OHLC slice 104..198 of the frozen PIEVERSEUSDT M5
        # editor review. Indices below are relative to that slice.
        # Pivots were confirmed in the full 199-bar decision prefix.
        values = [
            [34352,34655,34026,34173],
            [34173,35368,34173,34980],
            [34980,35106,34605,34712],
            [34712,34981,34644,34774],
            [34774,34774,34219,34251],
            [34251,34493,34234,34392],
            [34392,34475,34067,34139],
            [34139,34164,34031,34072],
            [34072,34072,33736,33811],
            [33811,34045,33693,33864],
            [33864,33918,33755,33779],
            [33779,33827,33284,33346],
            [33346,33346,32615,32991],
            [32991,33546,32795,32985],
            [32985,33352,32863,33053],
            [33053,33120,32278,32450],
            [32450,32579,32149,32193],
            [32193,32213,31299,31625],
            [31625,32863,31602,32438],
            [32438,33851,32352,33132],
            [33132,33180,31905,32364],
            [32364,33055,31902,32185],
            [32185,32651,31884,31931],
            [31931,32232,31580,31677],
            [31677,32515,31635,31909],
            [31909,32964,31892,32886],
            [32886,32886,32076,32424],
            [32424,33264,32276,33134],
            [33134,34290,33047,33712],
            [33712,34554,33533,34320],
            [34320,34669,34027,34528],
            [34528,34539,33704,33883],
            [33883,34044,32940,33103],
            [33103,33609,32556,32819],
            [32819,33208,32687,32899],
            [32899,33302,32602,32721],
            [32721,32859,32450,32631],
            [32631,32974,32484,32768],
            [32768,32808,32346,32463],
            [32463,32616,32078,32185],
            [32185,33168,32185,33120],
            [33120,33120,32525,32739],
            [32739,32844,32363,32707],
            [32707,32856,32496,32559],
            [32559,32571,32162,32463],
            [32463,32668,32311,32632],
            [32632,32906,32464,32520],
            [32520,32529,32273,32392],
            [32392,32726,32353,32671],
            [32671,32936,32596,32862],
            [32862,33258,32784,33028],
            [33028,33216,32578,32614],
            [32614,32884,32556,32842],
            [32842,32967,32725,32751],
            [32751,33392,32676,33373],
            [33373,34197,33278,34104],
            [34104,34128,33498,33909],
            [33909,34344,33863,34224],
            [34224,34230,33756,33788],
            [33788,33821,33084,33216],
            [33216,33447,33075,33310],
            [33310,33310,33017,33113],
            [33113,33278,33024,33157],
            [33157,33474,33120,33189],
            [33189,33638,33107,33437],
            [33437,33484,33239,33352],
            [33352,33355,32896,32961],
            [32961,33066,32901,32915],
            [32915,32993,32202,32360],
            [32360,33597,32337,33374],
            [33374,33525,33269,33348],
            [33348,33354,32983,33100],
            [33100,33100,32783,32785],
            [32785,32852,32447,32494],
            [32494,32651,32482,32534],
            [32534,32608,32277,32306],
            [32306,32796,31825,32604],
            [32604,32866,32473,32534],
            [32534,32549,32267,32467],
            [32467,32664,32330,32555],
            [32555,32581,32335,32388],
            [32388,32400,32195,32215],
            [32215,32244,32024,32126],
            [32126,32364,32125,32177],
            [32177,32205,32025,32040],
            [32040,32120,31965,31979],
            [31979,32215,31940,32061],
            [32061,32172,31956,32013],
            [32013,32123,31924,31985],
            [31985,32139,31932,32079],
            [32079,32238,32040,32146],
            [32146,32231,32087,32100],
            [32100,32410,32076,32375],
            [32375,32436,32109,32113],
            [32113,32121,31668,31731],
        ]
        frame = pd.DataFrame(values, columns=["open", "high", "low", "close"]) / 10000
        hs = [(105, 3.5368), (123, 3.3851), (134, 3.4669), (144, 3.3168),
              (161, 3.4344), (168, 3.3638), (181, 3.2866)]
        ls = [(104, 3.4026), (121, 3.1299), (127, 3.158), (143, 3.2078),
              (156, 3.2556), (165, 3.3017), (172, 3.2202), (180, 3.1825),
              (192, 3.1924)]
        def points(pairs):
            return [dict(index=i-104, price=p) for i, p in pairs]
        def candidate(pairs):
            from geometry.trendline import fit_anchor_trendline
            pts = points(pairs)
            return dict(line=fit_anchor_trendline(pts), points=pts)
        if mirror:
            # Price reflection gives a symmetric synthetic control.
            frame = 7 - frame
            frame[["high", "low"]] = frame[["low", "high"]].to_numpy()
            reflect = lambda seq: [(i, 7-p) for i,p in seq]
            return (frame, points(reflect(ls)), points(reflect(hs)),
                    candidate(reflect([(121,3.1299),(192,3.1924)])),
                    candidate(reflect([(134,3.4669),(161,3.4344)])))
        return (frame, points(hs), points(ls),
                candidate([(134,3.4669),(161,3.4344)]),
                candidate([(121,3.1299),(192,3.1924)]))

    def test_native_pieverse_selects_owner_anchors(self):
        # Original full 199-bar decision prefix, not hand-supplied pivots.
        # Source: EDITOR_ANCHORS_20261201_150545.zip / PIEVERSEUSDT M5
        # source-original:4f19573b2c7be1ed8357b745; source bars SHA256
        # 4bdce66686cfc8a6f409a54f6dcb32cafd7873f547428aceb2f9658ae610f154.
        import hashlib
        import json
        from unittest.mock import patch
        from pivots import find_pivots
        import geometry.engine as engine
        from wedge.analyzer import _freshness_predicate
        prefix = [
            [38080,38236,37985,38096],
            [38096,38352,38044,38141],
            [38141,38238,37910,37961],
            [37961,37993,37005,37488],
            [37488,37921,37210,37622],
            [37622,37622,37041,37186],
            [37186,37260,36846,37113],
            [37113,37319,36982,37217],
            [37217,37340,36862,37099],
            [37099,37319,37061,37250],
            [37250,37271,37141,37198],
            [37198,37200,36715,36721],
            [36721,36843,36653,36739],
            [36739,36941,36637,36825],
            [36825,36878,36610,36695],
            [36695,36767,36415,36756],
            [36756,36838,36550,36675],
            [36675,36765,36458,36703],
            [36703,37065,36693,36901],
            [36901,37315,36659,37283],
            [37283,37310,36881,37055],
            [37055,37055,36757,36846],
            [36846,37107,36822,36940],
            [36940,37030,36809,36857],
            [36857,36857,36592,36632],
            [36632,36632,36409,36562],
            [36562,36800,36562,36722],
            [36722,36766,36601,36632],
            [36632,36775,36484,36761],
            [36761,36890,36576,36746],
            [36746,36750,36615,36648],
            [36648,36951,36626,36752],
            [36752,36823,36670,36770],
            [36770,36957,36760,36891],
            [36891,36957,36796,36933],
            [36933,36933,36737,36753],
            [36753,36860,36554,36594],
            [36594,36594,36424,36528],
            [36528,36713,36528,36629],
            [36629,36679,36462,36497],
            [36497,36601,36363,36381],
            [36381,36584,36352,36567],
            [36567,37013,36561,36879],
            [36879,36979,36771,36870],
            [36870,36900,36802,36822],
            [36822,36822,36714,36726],
            [36726,36990,36631,36764],
            [36764,36844,36639,36699],
            [36699,36740,36405,36515],
            [36515,36622,36498,36567],
            [36567,36583,36055,36324],
            [36324,36391,36199,36276],
            [36276,36363,36176,36286],
            [36286,36350,36153,36340],
            [36340,36447,36253,36430],
            [36430,36430,36200,36200],
            [36200,36285,36174,36260],
            [36260,36569,36244,36345],
            [36345,36387,36089,36184],
            [36184,36348,36123,36315],
            [36315,36321,36189,36291],
            [36291,36297,36132,36194],
            [36194,36331,36108,36290],
            [36290,36304,36162,36173],
            [36173,36353,36086,36294],
            [36294,36317,36069,36098],
            [36098,36129,35859,35972],
            [35972,35984,35656,35853],
            [35853,36019,35613,35613],
            [35613,35830,35613,35806],
            [35806,35816,35597,35608],
            [35608,35753,35528,35703],
            [35703,35714,35596,35637],
            [35637,35855,35588,35784],
            [35784,35811,35723,35758],
            [35758,35890,35710,35839],
            [35839,35895,35513,35556],
            [35556,35633,35355,35445],
            [35445,35497,35306,35439],
            [35439,35481,35231,35407],
            [35407,35475,35356,35372],
            [35372,35788,35372,35497],
            [35497,35669,35447,35505],
            [35505,35506,35091,35324],
            [35324,35582,35235,35416],
            [35416,35469,35172,35241],
            [35241,35569,35241,35427],
            [35427,35489,35270,35468],
            [35468,35651,35205,35218],
            [35218,35261,35011,35214],
            [35214,35275,35080,35137],
            [35137,35249,34945,35170],
            [35170,35556,35097,35497],
            [35497,35577,35258,35292],
            [35292,35680,35292,35550],
            [35550,35709,35256,35314],
            [35314,35529,35292,35421],
            [35421,35465,35134,35158],
            [35158,35735,35158,35505],
            [35505,35624,35395,35488],
            [35488,35560,35263,35502],
            [35502,35548,34810,35067],
            [35067,35137,34919,35028],
            [35028,35137,34204,34352],
        ]
        tail, _, _, _, _ = self._owner_case()
        rows = prefix + (tail * 10000).round().astype(int).values.tolist()
        self.assertEqual(len(rows), 199)
        self.assertEqual(hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest(),
                         "6c2f68b6bfb69dc3a2f9e3d260b6885eea811057795b4d322461c9f1bd90f9f2")
        frame = pd.DataFrame(rows, columns=["open","high","low","close"]) / 10000
        frame["time"] = [1796060400000 + i * 300000 for i in range(len(frame))]
        frame["volume"] = 0.
        highs, lows = find_pivots(frame.copy())
        expected = [134,161,121,192]
        native = engine.evaluate_candidate_pair
        trace = []
        def observe(u,l,*args,**kwargs):
            result = native(u,l,*args,**kwargs)
            keys = [u["line"]["anchor_index"],u["line"]["second_index"],
                    l["line"]["anchor_index"],l["line"]["second_index"]]
            if keys == expected:
                trace.append(None if result is None else dict(
                    sequence=result.pair_metrics.get("anchor_sequence"),
                    validation=result.validation,
                    end=result.end_index))
            return result
        with patch.object(engine, "evaluate_candidate_pair", side_effect=observe):
            winner = engine.analyze_geometry(highs,lows,198,frame,_freshness_predicate)
        actual = None if winner is None else [
            winner.upper_line["anchor_index"],winner.upper_line["second_index"],
            winner.lower_line["anchor_index"],winner.lower_line["second_index"]]
        print("PIEVERSE_NATIVE", dict(highs=highs,lows=lows,expected=expected,
                                     observed=actual,expected_pair_trace=trace))
        self.assertEqual(actual, expected)

    def test_owner_pieverse_contour_proof_and_mirror(self):
        from geometry.triangle_boundaries import anchor_order_possible
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                frame, highs, lows, upper, lower = self._owner_case(mirror)
                self.assertTrue(anchor_order_possible(upper["line"], lower["line"],
                                                      highs, lows))
                def sequence(candles):
                    return calculate_pair_metrics(upper, lower, 94, highs=highs,
                        lows=lows, candles=candles)["anchor_sequence"]
                seq = sequence(frame)
                self.assertTrue(seq["extended_first_wave"], seq)
                self.assertTrue(seq["extension_outer_contour_valid"], seq)
                self.assertTrue(seq["valid"], seq)
                self.assertFalse(sequence(None)["valid"])
                # Post-END breakout candles cannot change this proof.
                changed = frame.copy()
                changed.loc[89:, ["open","high","low","close"]] *= 2
                self.assertEqual(sequence(changed), seq)
                # Independent later structural contact is mandatory.
                h, l = highs, lows
                if mirror:
                    l = [p for p in lows if p["index"] <= 30]
                else:
                    h = [p for p in highs if p["index"] <= 30]
                rejected = calculate_pair_metrics(upper, lower, 94, highs=h,
                    lows=l, candles=frame)["anchor_sequence"]
                self.assertFalse(rejected["valid"], rejected)
                # The replacement boundary must itself enclose the episode.
                changed = frame.copy()
                if mirror:
                    changed.loc[57, "low"] -= .1
                else:
                    changed.loc[57, "high"] += .1
                self.assertFalse(sequence(changed)["valid"])

    def test_expressive_wave_without_contour_witness_is_not_skipped(self):
        from geometry.pair_metrics import first_wave_extension_valid
        # An extension and contraction alone do not prove an enclosing
        # replacement. The old draft accepted these pivot lists alone.
        highs = [dict(index=i, price=p) for i,p in
                 [(0, 120.),(20,108.),(40,110.),(55,109.)]]
        lows = [dict(index=i, price=p) for i,p in
                [(10,100.),(30,101.),(50,103.)]]
        upper = dict(slope=-.1, intercept=114., anchor_index=40,
                     anchor_price=110., structure_span=20)
        lower = dict(slope=.05, intercept=99.5, anchor_index=10,
                     anchor_price=100., structure_span=40)
        self.assertTrue(first_wave_extension_valid(upper, lower, highs, lows))
        seq = calculate_pair_metrics({"line":upper},{"line":lower},60,
                                      highs=highs,lows=lows)["anchor_sequence"]
        self.assertFalse(seq["valid"], seq)

    def test_kernel_later_lower_high_cannot_replace_earlier_outer_high(self):
        # Recovered KERNEL fixture: LOW108 -> HIGH164 skips higher contacts.
        from geometry.pair_metrics import first_wave_extension_valid
        highs = [dict(index=i, price=p) for i,p in
                 [(84,.0506),(118,.05052),(129,.05054),(142,.05063),
                  (157,.05049),(164,.05043),(180,.05024)]]
        lows = [dict(index=i, price=p) for i,p in
                [(96,.05009),(108,.04963),(152,.05027),(171,.05009),(186,.04985)]]
        self.assertFalse(first_wave_extension_valid(
            dict(anchor_index=164, anchor_price=.05043),
            dict(anchor_index=108, anchor_price=.04963), highs, lows))


class PythOwnerAnchorEvidenceTest(unittest.TestCase):
    def test_exact_pyth_clean_triangle_anchor_boundary(self):
        # source-original:07b874ed9fd5d18474b35cc4, owner corrected
        # Falling Wedge to Triangle. Frozen bars SHA
        # 8013f8517a2f53a3f8c57a1571686e4e06aa9297573ef0bb44fde5275c47ec53
        import hashlib
        import json
        from pivots import find_pivots
        from geometry.candidate import build_candidate_lines
        from geometry.triangle_boundaries import local_alternation_pivots
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        from geometry.pair_metrics import first_wave_extension_valid, _extension_has_outer_contour_evidence
        from geometry.engine import analyze_geometry, _is_boundary_structurally_valid
        from geometry.evaluation import evaluate_candidate_pair
        from wedge.analyzer import _freshness_predicate
        rows=[list(map(int,x.split(","))) for x in """4641,4643,4623,4629 4629,4636,4621,4624 4624,4629,4619,4627 4627,4627,4616,4621 4621,4635,4621,4626 4626,4649,4626,4648 4648,4706,4643,4665 4665,4668,4653,4653 4653,4706,4641,4691 4691,4701,4672,4672
4672,4677,4656,4671 4671,4684,4665,4667 4667,4685,4665,4685 4685,4699,4684,4693 4693,4693,4679,4679 4679,4682,4672,4674 4674,4682,4671,4673 4673,4680,4663,4667 4667,4668,4658,4658 4658,4661,4640,4644
4644,4653,4643,4648 4648,4654,4647,4652 4652,4653,4637,4643 4643,4647,4636,4639 4639,4642,4635,4642 4642,4653,4641,4650 4650,4654,4646,4652 4652,4666,4646,4659 4659,4659,4645,4649 4649,4656,4635,4639
4639,4645,4628,4630 4630,4631,4614,4627 4627,4638,4626,4637 4637,4637,4629,4634 4634,4636,4622,4624 4624,4624,4615,4618 4618,4622,4614,4620 4620,4624,4610,4623 4623,4629,4617,4620 4620,4620,4546,4564
4564,4592,4564,4590 4590,4594,4583,4589 4589,4592,4574,4585 4585,4586,4556,4559 4559,4566,4546,4556 4556,4559,4511,4534 4534,4539,4509,4525 4525,4534,4510,4515 4515,4537,4511,4535 4535,4545,4514,4518
4518,4535,4517,4532 4532,4542,4518,4518 4518,4525,4493,4493 4493,4507,4475,4488 4488,4509,4487,4509 4509,4509,4490,4504 4504,4504,4493,4497 4497,4499,4485,4485 4485,4486,4472,4486 4486,4486,4477,4481
4481,4484,4460,4467 4467,4471,4457,4463 4463,4478,4463,4478 4478,4487,4466,4466 4466,4469,4423,4442 4442,4446,4429,4434 4434,4461,4434,4461 4461,4462,4445,4456 4456,4475,4456,4475 4475,4532,4475,4526
4526,4538,4517,4537 4537,4550,4535,4550 4550,4550,4542,4545 4545,4573,4545,4568 4568,4582,4568,4573 4573,4575,4554,4575 4575,4583,4571,4572 4572,4594,4571,4587 4587,4587,4574,4586 4586,4586,4560,4560
4560,4574,4553,4557 4557,4561,4551,4561 4561,4564,4543,4545 4545,4562,4540,4561 4561,4573,4546,4548 4548,4565,4545,4545 4545,4564,4545,4555 4555,4563,4537,4554 4554,4572,4548,4569 4569,4591,4566,4586
4586,4608,4586,4592 4592,4596,4577,4580 4580,4587,4560,4565 4565,4566,4531,4533 4533,4536,4503,4506 4506,4529,4503,4521 4521,4542,4517,4540 4540,4543,4514,4520 4520,4527,4492,4510 4510,4510,4492,4497
4497,4498,4481,4481 4481,4481,4469,4470 4470,4493,4462,4493 4493,4498,4478,4485 4485,4495,4479,4493 4493,4510,4484,4492 4492,4506,4481,4506 4506,4516,4483,4487 4487,4499,4483,4487 4487,4514,4487,4510
4510,4516,4505,4506 4506,4527,4503,4527 4527,4531,4522,4528 4528,4554,4527,4552 4552,4562,4551,4560 4560,4577,4553,4559 4559,4561,4531,4531 4531,4551,4531,4534 4534,4539,4530,4537 4537,4547,4536,4540
4540,4570,4533,4535 4535,4543,4533,4543 4543,4544,4535,4536 4536,4542,4534,4537 4537,4546,4532,4534 4534,4537,4528,4533 4533,4542,4531,4532 4532,4545,4530,4535 4535,4540,4527,4528 4528,4535,4519,4534
4534,4542,4527,4530 4530,4530,4510,4519 4519,4526,4517,4518 4518,4521,4505,4506 4506,4514,4506,4508 4508,4519,4507,4518 4518,4541,4518,4535 4535,4536,4510,4510 4510,4512,4501,4503 4503,4503,4495,4502
4502,4503,4497,4500 4500,4500,4483,4490 4490,4497,4486,4495 4495,4497,4489,4496 4496,4502,4492,4499 4499,4506,4499,4499 4499,4505,4490,4492 4492,4497,4485,4492 4492,4500,4489,4489 4489,4493,4483,4483
4483,4485,4463,4474 4474,4483,4471,4477 4477,4496,4477,4492 4492,4506,4492,4492 4492,4497,4485,4493 4493,4506,4493,4499 4499,4505,4492,4505 4505,4512,4504,4507 4507,4528,4507,4528 4528,4531,4514,4528
4528,4537,4525,4537 4537,4540,4528,4530 4530,4530,4518,4519 4519,4521,4506,4509 4509,4524,4509,4524 4524,4527,4508,4509 4509,4509,4495,4501 4501,4512,4499,4511 4511,4520,4505,4520 4520,4528,4520,4523
4523,4523,4514,4520 4520,4538,4511,4532 4532,4535,4521,4521 4521,4521,4512,4517 4517,4521,4508,4509 4509,4509,4493,4497 4497,4506,4492,4505 4505,4516,4504,4516 4516,4521,4509,4509 4509,4516,4506,4512
4512,4523,4508,4518 4518,4520,4511,4515 4515,4515,4508,4510 4510,4518,4502,4508 4508,4508,4502,4507 4507,4507,4495,4496 4496,4496,4489,4495 4495,4496,4481,4486 4486,4486,4477,4482 4482,4484,4470,4480
4480,4481,4468,4480 4480,4481,4469,4472 4472,4487,4472,4483 4483,4486,4467,4467 4467,4467,4461,4463 4463,4468,4449,4460 4460,4473,4460,4466 4466,4487,4464,4487 4487,4521,4487,4511""".split()]
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         "960d570749825b9217e6614fb7ece3f793d9db7a0f1182e5502e2419b99b737a")
        frame=pd.DataFrame(rows,columns=["open","high","low","close"])/100000
        frame["time"]=[1795974300000+i*300000 for i in range(len(frame))]
        frame["volume"]=0.
        # At 174 both owner second contacts are confirmed; no later
        # supporting contacts or subsequent breakdown may enter the prefix.
        cut=174
        prefix=frame.iloc[:cut+1].copy()
        hs,ls=find_pivots(prefix.copy())
        qh,ql=local_alternation_pivots(prefix,cut)
        self.assertNotIn(171,[p["index"] for p in hs])
        self.assertIn(171,[p["index"] for p in qh])
        def pick(points,a,b):
            return next(c for c in build_candidate_lines(points)
                        if (c["anchor_index"],c["second_index"])==(a,b))
        upper=pick(qh,90,171)
        lower=pick(ls,64,150)
        self.assertEqual(evaluate_strict_wedge_wicks(upper["line"],prefix,"upper",171,cut),[])
        self.assertEqual(evaluate_strict_wedge_wicks(lower["line"],prefix,"lower",171,cut),[])
        self.assertTrue(first_wave_extension_valid(upper["line"],lower["line"],hs,ls))
        self.assertFalse(_extension_has_outer_contour_evidence(upper,lower,hs,ls,prefix,cut))
        direct=evaluate_candidate_pair(upper,lower,hs,ls,cut,prefix)
        def identity(g):
            if g is None:
                return None
            return dict(anchors=[g.upper_line["anchor_index"],g.upper_line["second_index"],
                        g.lower_line["anchor_index"],g.lower_line["second_index"]],
                        end=g.end_index,sequence=g.pair_metrics.get("anchor_sequence"),
                        validation=g.validation,boundary=_is_boundary_structurally_valid(g))
        full_h,full_l=find_pivots(frame.copy())
        baseline=analyze_geometry(hs,ls,cut,prefix,_freshness_predicate)
        full_baseline=analyze_geometry(full_h,full_l,198,frame,_freshness_predicate)
        # Exact source: only wicks 90/91 exceed H77. No body does.
        # This is not the existing sustained-body contour exception.
        old_high=float(frame.high.iloc[77])
        self.assertEqual([i for i in range(78,172) if frame.high.iloc[i]>old_high],[90,91])
        self.assertFalse(any(max(frame.open.iloc[i],frame.close.iloc[i])>old_high
                             for i in range(78,172)))
        self.assertTrue(direct.validation["valid"])
        self.assertFalse(direct.pair_metrics["anchor_sequence"]["valid"])
        # Test-only counterfactual for this exact owner pair. Do not waive
        # any other geometry gate or inject a candidate into the pool.
        from unittest.mock import patch
        def exact_pair_only(u,l,h,lows,candles,current_index):
            if (u["line"]["anchor_index"],u["line"]["second_index"],
                    l["line"]["anchor_index"],l["line"]["second_index"]) == (90,171,64,150):
                return True
            return _extension_has_outer_contour_evidence(u,l,h,lows,candles,current_index)
        with patch("geometry.pair_metrics._extension_has_outer_contour_evidence",
                   side_effect=exact_pair_only):
            counterfactual=analyze_geometry(hs,ls,cut,prefix,_freshness_predicate)
            full_counterfactual=analyze_geometry(full_h,full_l,198,frame,_freshness_predicate)
        from geometry import engine
        from wedge.detector import evaluate_structure_freshness
        self.assertFalse(engine._is_candidate_local(direct,cut))
        self.assertTrue(engine._is_candidate_local(direct,177))
        self.assertTrue(evaluate_structure_freshness(64,171,220.07235421166232,177)["fresh"])
        self.assertFalse(evaluate_structure_freshness(64,171,220.07235421166232,198)["fresh"])
        # The first prefix was too short for the unchanged locality gate;
        # the full source window was stale. Trace the actual generated pair
        # at admissible intermediate decisions, without injecting lines or
        # changing locality, freshness, sequence (other than the exact
        # counterfactual contour proof), mode or ranking.
        intermediate=[]
        target=(90,171,64,150)
        for k in (177,185,192):
            f=frame.iloc[:k+1].copy()
            h,l=find_pivots(f.copy())
            trace=[]
            real_eval=engine.evaluate_candidate_pair
            def observe(u,v,*args,**kwargs):
                g=real_eval(u,v,*args,**kwargs)
                if (u.get("anchor_index"),u.get("second_index"),
                        v.get("anchor_index"),v.get("second_index"))==target:
                    trace.append(dict(geometry=identity(g),
                        local=engine._is_candidate_local(g,k) if g else None,
                        fresh=engine._is_candidate_fresh(g,_freshness_predicate) if g else None,
                        mode=g.pair_metrics.get("geometry_mode") if g else None,
                        score=engine.rank_geometry(g) if g else None))
                return g
            with patch("geometry.pair_metrics._extension_has_outer_contour_evidence",
                       side_effect=exact_pair_only), patch.object(engine,"evaluate_candidate_pair",
                       side_effect=observe):
                winner=engine.analyze_geometry(h,l,k,f,_freshness_predicate)
            intermediate.append(dict(decision=k,target_evaluations=trace,winner=identity(winner)))
        print("PYTH_OWNER_NATIVE",json.dumps(dict(
            prefix=identity(baseline), direct=identity(direct),full=identity(full_baseline),
            counterfactual=identity(counterfactual),full_counterfactual=identity(full_counterfactual)),
            default=str,sort_keys=True))
        print("PYTH_INTERMEDIATE_TRACE",json.dumps(intermediate,default=str,sort_keys=True))


if __name__ == "__main__":
    unittest.main()
