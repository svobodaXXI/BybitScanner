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
    def test_owner_first_wave_examples(self):
        from geometry.triangle_boundaries import anchor_order_possible
        from geometry.pair_metrics import first_wave_extension_valid

        # Exact confirmed filtered pivot prices from frozen owner-corrected
        # PIEVERSEUSDT / PYTHUSDT 5m windows. These are pair-level fixtures,
        # not claims of successful end-to-end Scanner replay.
        cases = (
            ("PIEVERSE", [(19, 3.7315), (105, 3.5368), (123, 3.3851),
                          (134, 3.4669), (144, 3.3168), (161, 3.4344)],
             [(104, 3.4026), (121, 3.1299), (127, 3.158), (143, 3.2078),
              (192, 3.1924)], 121, 134, 161, 192),
            ("PYTH", [(13, .04699), (63, .04487), (77, .04594), (84, .04573),
                       (90, .04608), (97, .04543), (171, .04538)],
             [(53, .04475), (64, .04423), (83, .0454), (102, .04462),
              (150, .04463)], 64, 90, 171, 150),
        )
        for name, hs, ls, a, b, u2, l2 in cases:
            for mirror in (False, True):
                with self.subTest(symbol=name, mirror=mirror):
                    def line(points, start, end):
                        p, q = dict(points)[start], dict(points)[end]
                        slope = (q-p)/(end-start)
                        return dict(anchor_index=start, anchor_price=p,
                                    slope=slope, intercept=p-slope*start,
                                    structure_span=end-start)
                    upper, lower = line(hs, b, u2), line(ls, a, l2)
                    highs = [dict(index=i, price=p) for i, p in hs]
                    lows = [dict(index=i, price=p) for i, p in ls]
                    if mirror:
                        # Price reflection preserves wave lengths and chronology.
                        ceiling = 2*max(p for _, p in hs)
                        def reflected(points):
                            return [dict(index=p["index"], price=ceiling-p["price"])
                                    for p in points]
                        def reflected_line(value):
                            return dict(value, anchor_price=ceiling-value["anchor_price"],
                                        slope=-value["slope"], intercept=ceiling-value["intercept"])
                        highs, lows = reflected(lows), reflected(highs)
                        upper, lower = reflected_line(lower), reflected_line(upper)
                    self.assertTrue(first_wave_extension_valid(upper, lower, highs, lows))
                    self.assertTrue(anchor_order_possible(upper, lower, highs, lows))
                    seq = calculate_pair_metrics({"line": upper}, {"line": lower},
                        198, highs=highs, lows=lows)["anchor_sequence"]
                    self.assertEqual(seq["expected_secondary_index"], b)
                    self.assertTrue(seq["extended_first_wave"])
                    self.assertTrue(seq["valid"], seq)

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
