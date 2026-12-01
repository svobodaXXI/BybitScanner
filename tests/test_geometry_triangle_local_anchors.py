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


if __name__ == "__main__":
    unittest.main()
