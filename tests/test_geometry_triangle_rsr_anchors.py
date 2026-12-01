"""RSR-ANCHORS-4: exact owner Triangle Compression anchors on frozen RSRUSDT 5m.

Owner reference H144->H192 / L148->L178 (RSR-ANCHORS-2). H192 is a raw pivot the
global filter drops and L148->L178 has a single confirmation, so the reference is
reachable only through the Triangle-only T/Q lines plus R1 own-point support.
No exchange, Scanner, Telegram or Robot calls.
"""
import json
import unittest

import pandas as pd

from geometry.candidate import build_candidate_lines
from geometry.envelope_metrics import _with_own_points
from geometry.pair_metrics import calculate_pair_metrics
from geometry.triangle_boundaries import (
    anchor_order_possible,
    build_triangle_only_lines,
    local_alternation_pivots,
)
from pivots import find_pivots
from tests.geometry_gold import ROOT, _load_frame, load_manifest, run_geometry_gold

MANIFEST = ROOT / "tests" / "fixtures" / "geometry_gold" / "manifest_rsr_anchors.json"
DECISION_OPEN_MS = 1791798300000  # 2026-10-12 09:45 UTC
BREAKDOWN_OPEN_MS = 1791799200000  # 2026-10-12 10:00 UTC


def _case():
    return load_manifest(MANIFEST)["cases"][0]


def _full_frame():
    payload = json.loads((ROOT / _case()["fixture_ref"]).read_text(encoding="utf-8"))
    return pd.DataFrame(payload["candles"], columns=payload["columns"])


class RsrOwnerReferenceTest(unittest.TestCase):
    def test_exact_owner_identity_and_detection(self):
        (result,) = run_geometry_gold(MANIFEST)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["observed"]["geometry_identity"], [144, 192, 148, 178, 144, 192])
        self.assertTrue(result["observed"]["detected"])

    def test_post_decision_breakdown_is_not_used(self):
        full, frame = _full_frame(), _load_frame(_case())
        self.assertEqual(int(frame["time"].iloc[-1]), DECISION_OPEN_MS)
        self.assertEqual(int(full["time"].iloc[-1]), BREAKDOWN_OPEN_MS)
        self.assertEqual(len(full) - len(frame), 3)
        # Q pivots read candles only up to current_index, whatever follows.
        self.assertEqual(
            local_alternation_pivots(full, len(frame) - 1),
            local_alternation_pivots(frame, len(frame) - 1),
        )

    def test_global_pivots_unchanged_and_h192_is_local_only(self):
        frame = _load_frame(_case())
        highs, lows = find_pivots(frame.copy())
        local_highs, _ = local_alternation_pivots(frame, len(frame) - 1)
        self.assertEqual([p["index"] for p in highs][-3:], [175, 184, 188])
        self.assertIn(192, [p["index"] for p in local_highs])

    def test_extra_lines_are_triangle_only_and_triangle_sloped(self):
        frame = _load_frame(_case())
        highs, lows = find_pivots(frame.copy())
        upper, lower = build_triangle_only_lines(
            highs, lows, build_candidate_lines(highs), build_candidate_lines(lows),
            len(frame) - 1, candles=frame,
        )
        self.assertIn((144, 192), {(c["anchor_index"], c["second_index"]) for c in upper})
        self.assertIn((148, 178), {(c["anchor_index"], c["second_index"]) for c in lower})
        self.assertTrue(all(c["triangle_only"] for c in upper + lower))
        self.assertTrue(all(c["line"]["slope"] < 0 for c in upper))
        self.assertTrue(all(c["line"]["slope"] > 0 for c in lower))

    def test_r1_is_a_no_op_for_regular_candidates(self):
        frame = _load_frame(_case())
        highs, lows = find_pivots(frame.copy())
        for points in (highs, lows):
            for candidate in build_candidate_lines(points):
                self.assertEqual(_with_own_points(points, candidate), points)

    def test_anchor_order_precheck_matches_pair_metrics(self):
        # TRI-PERF-1: the pre-evaluation skip is exactly the secondary==expected
        # part of anchor_sequence.valid, so no skipped pair could be admitted.
        frame = _load_frame(_case())
        highs, lows = find_pivots(frame.copy())
        current = len(frame) - 1
        base_upper, base_lower = build_candidate_lines(highs), build_candidate_lines(lows)
        upper, lower = build_triangle_only_lines(
            highs, lows, base_upper, base_lower, current, candles=frame,
        )
        checked = skipped = 0
        for u in base_upper + upper:
            for w in base_lower + lower:
                if not (u.get("triangle_only") or w.get("triangle_only")):
                    continue
                if not (u["line"]["slope"] < 0 < w["line"]["slope"]):
                    continue
                metrics = calculate_pair_metrics(u, w, current, highs=highs, lows=lows, candles=frame)
                if metrics is None:
                    continue
                sequence = metrics["anchor_sequence"]
                expected = (
                    sequence["secondary_anchor"] is not None
                    and sequence["secondary_anchor"] == sequence["expected_secondary_index"]
                )
                possible = anchor_order_possible(u["line"], w["line"], highs, lows)
                self.assertEqual(possible, expected, (u["anchor_index"], w["anchor_index"]))
                checked += 1
                skipped += not possible
        self.assertGreater(skipped, 0)
        self.assertGreater(checked, skipped)


class RecoveredStructuralStartTest(unittest.TestCase):
    def test_owner_stonk_alternating_anchors_use_same_context_in_pair_gate(self):
        from geometry.engine import _pivot_keys, _uses_recovered_start, _recovered_impulse_valid
        from geometry.trendline import fit_anchor_trendline

        # Exact confirmed raw pivot prices from owner-reviewed STONKUSDT
        # 1m frozen signal. Use the actual 199-bar high/low prefix.
        highs = [3012,3011,2924,2911,2912,2926,2939,2949,2944,2950,2953,2945,2940,2945,2942,2914,2920,2930,2928,2922,2932,2930,2929,2944,2927,2935,2929,2933,2928,2932,2933,2941,2939,2937,2937,2928,2942,2938,2943,2968,2955,2951,2955,2950,2946,2947,2943,2951,2957,2944,2946,2946,2954,2953,2957,2953,2956,2961,2959,2958,2955,2948,2956,2952,2952,2952,2952,2954,2973,2980,2979,2977,2977,2970,2976,2966,2963,2965,2965,2959,2971,2971,2971,2962,2970,2969,2965,2965,2969,2943,2944,2947,2959,2952,2945,2944,2940,2939,2938,2923,2923,2927,2931,2932,2933,2927,2927,2922,2922,2931,2930,2910,2911,2914,2925,2927,2936,2940,2928,2915,2917,2919,2921,2918,2924,2920,2920,2917,2911,2917,2917,2920,2927,2927,2924,2921,2925,2921,2915,2918,2918,2916,2919,2923,2930,2923,2922,2924,2929,2927,2920,2925,2925,2928,2923,2927,2920,2933,2936,2930,2928,2926,2931,2930,2927,2923,2925,2928,2929,2927,2927,2920,2920,2922,2927,2930,2927,2929,2931,2927,2925,2925,2923,2920,2931,2933,2933,2929,2925,2927,2929,2930,2930,2929,2921,2921,2922,2922,2919]
        lows = [3009,2870,2882,2898,2897,2901,2922,2934,2936,2940,2942,2938,2933,2937,2907,2904,2907,2916,2916,2920,2918,2915,2920,2905,2912,2917,2920,2925,2921,2921,2927,2926,2928,2928,2927,2927,2924,2935,2930,2930,2943,2943,2944,2944,2944,2940,2941,2938,2941,2936,2939,2944,2944,2952,2945,2943,2950,2956,2957,2955,2945,2944,2946,2946,2949,2949,2949,2947,2954,2964,2964,2970,2963,2964,2964,2963,2957,2954,2956,2954,2959,2966,2960,2955,2960,2961,2961,2961,2932,2936,2937,2941,2936,2940,2936,2938,2937,2934,2918,2907,2919,2919,2923,2926,2923,2922,2921,2919,2918,2918,2909,2909,2904,2905,2914,2924,2926,2927,2911,2910,2911,2911,2915,2909,2918,2919,2917,2906,2906,2909,2911,2910,2918,2920,2921,2918,2918,2915,2911,2908,2911,2908,2915,2918,2923,2918,2920,2920,2920,2919,2920,2917,2921,2923,2923,2920,2920,2920,2930,2926,2919,2921,2926,2925,2917,2917,2923,2925,2921,2921,2918,2920,2918,2918,2922,2927,2927,2923,2927,2924,2925,2919,2919,2920,2920,2925,2929,2925,2915,2924,2927,2928,2928,2920,2918,2920,2918,2919,2919]
        frame = pd.DataFrame({"high": [x / 100000 for x in highs],
                              "low": [x / 100000 for x in lows]})
        self.assertEqual(len(frame), 199)
        gh, gl = find_pivots(frame.copy())
        lh, ll = local_alternation_pivots(frame, 198)
        global_keys = (_pivot_keys(gh), _pivot_keys(gl))
        local_keys = (_pivot_keys(lh), _pivot_keys(ll))
        self.assertNotIn((117, 0.0294), global_keys[0])
        self.assertNotIn((112, 0.02904), global_keys[1])
        self.assertIn((117, 0.0294), local_keys[0])
        self.assertIn((112, 0.02904), local_keys[1])

        # Owner's two initial ray contacts; the second lower contact is
        # a drawn wick, not promoted to a structural pivot.
        upper = fit_anchor_trendline([{"index": 117, "price": 0.0294},
                                      {"index": 158, "price": 0.02936}])
        lower = fit_anchor_trendline([{"index": 112, "price": 0.02904},
                                      {"index": 128, "price": 0.02906}])
        self.assertFalse(anchor_order_possible(upper, lower, gh, gl))
        self.assertTrue(_uses_recovered_start(upper, lower, global_keys, local_keys))
        self.assertTrue(anchor_order_possible(upper, lower, lh, ll))
        self.assertTrue(_recovered_impulse_valid(upper, lower, lh, ll))
        metrics = calculate_pair_metrics({"line": upper}, {"line": lower},
                                         198, highs=lh, lows=ll, candles=frame)
        self.assertTrue(metrics["anchor_sequence"]["valid"], metrics["anchor_sequence"])

        # Keep normal globally confirmed starts on their original path.
        regular_upper = {"anchor_index": 104, "anchor_price": 0.02933}
        regular_lower = {"anchor_index": 99, "anchor_price": 0.02907}
        self.assertFalse(_uses_recovered_start(regular_upper, regular_lower,
                                              global_keys, local_keys))
        self.assertFalse(_uses_recovered_start(upper, {"anchor_index": 111,
            "anchor_price": 0.02909}, global_keys, local_keys))


if __name__ == "__main__":
    unittest.main()
