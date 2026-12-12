"""Universal wedge anchor rule (owner authority; see
DOCUMENTS/SCANNER_GEOMETRY_CURRENT_COURSE.md, "Universal wedge anchor rule").

One negative control (the recovered original BONK 0..198 window that produced
the wrong U81/L128 Rising Wedge) and one existing positive control (PONS, from
the already-frozen tests/fixtures/geometry_formation_fit/historical_cases.json
eleven-case fixture) reused rather than duplicated. No exchange, Scanner,
Telegram or Robot calls.
"""
import json
from pathlib import Path
import unittest

import pandas as pd

from geometry.engine import analyze_geometry
from pivots import find_pivots
from wedge import analyze_wedge
from wedge.analyzer import _freshness_predicate

BONK_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "geometry_universal_anchor"
    / "bonk_0_198.json"
)

FORMATION_FIT_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "geometry_formation_fit"
    / "historical_cases.json"
)


class BonkAnchorLocalityNegativeTest(unittest.TestCase):
    """The recovered original 1000BONKUSDT as-of 0..198 window must never
    again select U81/L128, END191 as a wedge: U81 is the terminal high of an
    unrelated preceding impulse (window peak is HIGH70), and L128 belongs to
    a later, separate recovery leg -- not the impulse's next confirmed
    opposite-side pivot (that is LOW85).
    """

    @classmethod
    def setUpClass(cls):
        payload = json.loads(BONK_FIXTURE.read_text(encoding="utf-8"))
        cls.frame = pd.DataFrame(payload["candles"], columns=payload["columns"])
        cls.highs, cls.lows = find_pivots(cls.frame.copy())

    def test_original_pivots_reproduced(self):
        # Same evidence the earlier diagnosis recorded: 16 confirmed HIGH and
        # 17 confirmed LOW pivots on the exact recovered as-of window.
        self.assertEqual(len(self.highs), 16)
        self.assertEqual(len(self.lows), 17)

    def test_wrong_u81_l128_pair_is_not_admitted(self):
        current_index = len(self.frame) - 1
        geometry = analyze_geometry(
            self.highs,
            self.lows,
            current_index=current_index,
            candles=self.frame,
            freshness_predicate=_freshness_predicate,
        )
        if geometry is not None:
            self.assertNotEqual(
                (geometry.upper_line["anchor_index"], geometry.lower_line["anchor_index"]),
                (81, 128),
            )

    def test_wrong_u81_l128_pair_is_not_emitted_as_a_wedge(self):
        current_index = len(self.frame) - 1
        result = analyze_wedge(
            self.highs,
            self.lows,
            current_index=current_index,
            candles=self.frame,
        )
        geometry = result.get("geometry")
        if geometry is not None:
            self.assertNotEqual(
                (geometry["upper_line"]["anchor_index"], geometry["lower_line"]["anchor_index"]),
                (81, 128),
            )
        if geometry is not None and (
            geometry["upper_line"]["anchor_index"], geometry["lower_line"]["anchor_index"]
        ) == (81, 128):
            self.fail("wrong U81/L128 pair reached the Wedge layer")
        self.assertNotEqual(result.get("pattern"), "Rising Wedge")


class FirstAnchorMustEndPrecedingImpulseTest(unittest.TestCase):
    """False-positive pair: anchors in the right order and the second anchor
    IS the next confirmed opposite-side pivot, but the first anchor does not
    end the preceding impulse -- a higher HIGH20 follows it inside the same
    leg LOW0 -> LOW40. Changing only HIGH20 into a lower high must make the
    same pair valid, so the terminal-extreme check is the discriminator.
    """

    def _anchor_sequence(self, high20_price, c_price=99.):
        # A = HIGH10 (100), B = LOW40 (95), C = next HIGH after B at 50.
        from geometry.pair_metrics import calculate_pair_metrics

        frame = pd.DataFrame([dict(high=98., low=96.) for _ in range(61)])
        frame.loc[0, "low"] = 90.
        frame.loc[10, "high"] = 100.
        frame.loc[20, "high"] = high20_price
        frame.loc[40, "low"] = 95.
        highs = [dict(index=10, price=100.), dict(index=20, price=high20_price)]
        if c_price is not None:
            frame.loc[50, "high"] = c_price
            highs.append(dict(index=50, price=c_price))
        lows = [dict(index=0, price=90.), dict(index=40, price=95.)]
        upper = {"line": dict(slope=.1, intercept=99., anchor_index=10,
                              anchor_price=100., structure_span=30)}
        lower = {"line": dict(slope=.2, intercept=87., anchor_index=40,
                              anchor_price=95., structure_span=20)}
        metrics = calculate_pair_metrics(upper, lower, 60, highs=highs, lows=lows, candles=frame)
        return metrics["anchor_sequence"]

    def test_first_anchor_not_ending_the_impulse_is_rejected(self):
        sequence = self._anchor_sequence(high20_price=105.)
        self.assertEqual(sequence["family"], "rising")
        self.assertEqual(sequence["primary_anchor"], 10)
        self.assertEqual(sequence["secondary_anchor"], 40)
        self.assertEqual(sequence["expected_secondary_index"], 40)
        self.assertEqual(sequence["impulse_origin_index"], 0)
        self.assertFalse(sequence["first_anchor_terminal"])
        self.assertFalse(sequence["valid"])

        control = self._anchor_sequence(high20_price=99.)
        self.assertTrue(control["first_anchor_terminal"])
        self.assertTrue(control["valid"])

    def test_owner_swing_criterion_decides_first_anchor(self):
        # abs(P[C] - P[B]) < abs(P[B] - P[A]) with |B - A| = 5.
        shorter = self._anchor_sequence(high20_price=99., c_price=99.)   # |C-B| = 4
        self.assertEqual(shorter["third_pivot_index"], 50)
        self.assertTrue(shorter["swing_contraction_valid"])
        self.assertTrue(shorter["valid"])

        longer = self._anchor_sequence(high20_price=99., c_price=101.)  # |C-B| = 6
        self.assertTrue(longer["first_anchor_terminal"])
        self.assertFalse(longer["swing_contraction_valid"])
        self.assertFalse(longer["valid"])

        unconfirmed = self._anchor_sequence(high20_price=99., c_price=None)
        self.assertIsNone(unconfirmed["third_pivot_index"])
        self.assertFalse(unconfirmed["valid"])

        # A rejected start does not end the search: the real selection still
        # takes another pool candidate that satisfies the rule, and with no
        # such candidate no wedge is confirmed.
        from tests.test_geometry_candidate_selection_freshness import _StubGeometry, _select
        wrong_start = _StubGeometry("wrong_start", 999.)
        wrong_start.pair_metrics["anchor_sequence"] = longer
        next_start = _StubGeometry("next_start", 1.)
        next_start.pair_metrics["anchor_sequence"] = shorter
        self.assertIs(_select([wrong_start, next_start]), next_start)
        self.assertIsNone(_select([wrong_start]))


class PonsUniversalAnchorPositiveControlTest(unittest.TestCase):
    """PONS is the one wedge (not triangle) case in the frozen eleven-case
    fixture whose already-selected anchors satisfy the universal rule
    exactly: first anchor U143 (a HIGH) is chronologically before L145, and
    L145 is the immediate next confirmed LOW pivot after 143 -- a genuine
    single local episode. The structural first anchors must remain unchanged;
    the strict boundary contact must follow the actual outer highs.
    """

    @classmethod
    def setUpClass(cls):
        cases = json.loads(FORMATION_FIT_FIXTURE.read_text(encoding="utf-8"))["cases"]
        case = cases["PONS"]
        cls.frame = pd.DataFrame(
            case["candles"], columns=["time", "open", "high", "low", "close", "volume"]
        )
        cls.expected = case["expected"]
        highs, lows = find_pivots(cls.frame.copy())
        cls.geometry = analyze_geometry(
            highs,
            lows,
            len(cls.frame) - 1,
            cls.frame,
            _freshness_predicate,
        )

    def test_pons_episode_unchanged_and_strict_upper_corrected(self):
        want = self.expected["geometry"]
        self.assertIsNotNone(self.geometry)
        self.assertEqual(self.geometry.upper_line["anchor_index"], want["anchors"][0])
        # The archived U143/178 reference is not strict: one wick and two
        # body crossings. Preserve the old fixture as evidence, not a target.
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        self.assertEqual(want["anchors"][1], 178)
        self.assertEqual(evaluate_strict_wedge_wicks(
            want["lines"][0], self.frame, "upper", want["end"], len(self.frame)-1
        ), [158, 167, 168])
        self.assertEqual(self.geometry.upper_line["second_index"], 167)
        self.assertEqual(self.geometry.upper_line["second_price"], self.frame.iloc[167].high)
        self.assertEqual(evaluate_strict_wedge_wicks(
            self.geometry.upper_line, self.frame, "upper", want["end"], len(self.frame)-1
        ), [])
        self.assertEqual(self.geometry.lower_line["anchor_index"], want["anchors"][2])
        self.assertEqual(self.geometry.lower_line["second_index"], want["anchors"][3])
        self.assertEqual(self.geometry.start_index, want["start"])
        self.assertEqual(self.geometry.end_index, want["end"])
        self.assertEqual(self.geometry.pair_metrics["geometry_mode"], want["mode"])

    def test_pons_anchor_sequence_is_the_immediate_next_opposite_pivot(self):
        anchor_sequence = self.geometry.pair_metrics["anchor_sequence"]
        self.assertEqual(anchor_sequence["family"], "falling")
        self.assertEqual(anchor_sequence["primary_anchor"], 143)
        self.assertEqual(anchor_sequence["secondary_anchor"], 145)
        self.assertEqual(anchor_sequence["expected_secondary_index"], 145)
        self.assertTrue(anchor_sequence["valid"])


class CountertrendStartOwnerTest(unittest.TestCase):
    def _soxx_frame(self):
        # SOXXUSDT M5, source-original:a26b8e14c03f76058e8d6e69.
        # Original 199-bar OHLC from EDITOR_ANCHORS_20261201_150545.zip.
        # Opens equal preceding closes in this exact window (checked against
        # the source); preserve the complete OHLC digest independently.
        import hashlib
        encoded = """13942,13908 13988,13908 14015,13975 13999,13963 13969,13953 13967,13928 13983,13931 13985,13956 13956,13935 13953,13919
13930,13908 13947,13924 13939,13939 13941,13918 13928,13870 13910,13870 13910,13891 13915,13895 13916,13895 13895,13875
13884,13872 13904,13881 13904,13887 13896,13887 13893,13875 13903,13882 13903,13867 13909,13877 13889,13839 13848,13840
13862,13839 13862,13843 13865,13833 13862,13833 13879,13860 13896,13864 13901,13865 13944,13856 13912,13796 13811,13739
13784,13754 13788,13770 13792,13775 13802,13785 13795,13781 13781,13770 13781,13764 13779,13756 13772,13763 13763,13763
13763,13763 13821,13763 13821,13806 13824,13809 13829,13810 13828,13795 13798,13790 13805,13794 13808,13794 13806,13778
13778,13773 13788,13774 13788,13788 13881,13785 13931,13869 13928,13911 13924,13911 13924,13924 13924,13896 13904,13870
13896,13868 13896,13875 13918,13885 13923,13911 13927,13917 13937,13898 13935,13910 13910,13885 13885,13846 13857,13831
13831,13798 13843,13795 13839,13810 13831,13825 13831,13816 13872,13816 13871,13854 13894,13828 13918,13894 13923,13885
13887,13850 13874,13850 13861,13829 13830,13780 13864,13793 13871,13834 13899,13866 13884,13837 13881,13853 13943,13848
13950,13928 13952,13930 13980,13930 14015,13966 14024,13991 14024,13980 14050,13998 14043,14027 14075,14039 14113,14070
14129,14093 14168,14119 14178,14151 14154,14118 14118,14091 14101,14076 14125,14077 14079,14003 14026,14002 14040,14010
14056,14004 14038,13990 14036,14016 14039,14006 14023,13998 14019,13989 13996,13965 13973,13949 13996,13960 14026,13996
14026,14012 14021,14015 14025,14021 14025,13985 14004,13986 13995,13973 13989,13959 13966,13936 13982,13962 13966,13947
13967,13947 13965,13934 13950,13928 13943,13928 13963,13931 13963,13932 13946,13903 13914,13873 13896,13873 13892,13855
13866,13841 13991,13827 13841,13802 13845,13798 13841,13780 13809,13739 13822,13775 13842,13804 13876,13840 13882,13848
13871,13847 13869,13841 13852,13823 13828,13804 13837,13810 13844,13826 13869,13844 13873,13856 13891,13870 13891,13874
13943,13872 13942,13900 13915,13874 13896,13875 13927,13896 13926,13902 13907,13886 13923,13884 13917,13894 13920,13911
13914,13884 13902,13880 13902,13880 13953,13879 13959,13903 13951,13934 13977,13943 13966,13942 14004,13936 14015,13982
14008,13990 13997,13968 13977,13973 13974,13941 13983,13930 14043,13958 14080,14022 14059,14035 14073,14007"""
        rows = [list(map(int, row.split(","))) for row in encoded.split()]
        self.assertEqual(len(rows), 199)
        self.assertEqual(hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest(),
                         "d35a677261a77ee9c94e66fa0ff08b49ed44ff5dd8e7ff89510c403e45942cf5")
        closes = [int(x) for x in """13908,13988,13988,13963,13967,13931,13983,13956,13935,13925,13924,13939,13939,13928,13870,13910,13895,13909,13895,13875,13881,13904,13887,13893,13882,13903,13881,13889,13842,13841,13844,13856,13833,13862,13868,13896,13868,13907,13811,13768,13784,13775,13792,13795,13781,13770,13779,13763,13763,13763,13763,13821,13813,13814,13828,13795,13794,13805,13806,13778,13774,13788,13788,13879,13922,13911,13924,13924,13904,13870,13885,13890,13914,13920,13927,13935,13910,13885,13846,13831,13798,13839,13830,13831,13816,13871,13865,13894,13905,13886,13855,13861,13830,13793,13859,13866,13884,13862,13860,13936,13938,13930,13971,14009,13995,13998,14039,14039,14070,14107,14119,14165,14154,14118,14095,14101,14079,14026,14013,14040,14014,14036,14032,14016,14008,13996,13965,13960,13996,14026,14019,14021,14025,13986,13991,13989,13962,13963,13966,13947,13958,13950,13928,13943,13963,13932,13909,13873,13877,13855,13856,13827,13807,13841,13780,13809,13822,13840,13876,13869,13851,13841,13824,13810,13837,13844,13859,13873,13891,13874,13936,13900,13875,13896,13902,13907,13886,13917,13911,13912,13890,13902,13880,13913,13934,13943,13954,13946,13995,14007,13990,13977,13974,13941,13980,14043,14045,14049,14042""".split(",")]
        opens = [13942] + closes[:-1]
        ohlc = [[o, h, l, c] for o, (h, l), c in zip(opens, rows, closes)]
        self.assertEqual(len(ohlc), 199)
        self.assertEqual(hashlib.sha256(json.dumps(ohlc, separators=(",", ":")).encode()).hexdigest(),
                         "36162b5f117b9ec0f41f17d2ed82aac2b0ccd01cb6b5aca2f836d3e0058fc41d")
        frame = pd.DataFrame(ohlc, columns=["open", "high", "low", "close"]) / 100
        frame["time"] = [1796060700000 + i * 300000 for i in range(len(frame))]
        # Editor OHLC has no volume; Geometry selection does not use it.
        frame["volume"] = 0.
        return frame

    def test_soxx_original_and_corrected_start(self):
        from geometry.pair_metrics import calculate_pair_metrics
        from geometry.trendline import fit_anchor_trendline
        original = self._soxx_frame()
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                frame = original.copy()
                if mirror:
                    frame["high"], frame["low"] = 300-original["low"], 300-original["high"]
                    frame["open"], frame["close"] = 300-original["open"], 300-original["close"]
                highs, lows = find_pivots(frame.copy())
                def candidate(side, first, second):
                    points = [dict(index=i, price=float(frame.iloc[i][side])) for i in (first,second)]
                    line = fit_anchor_trendline(points)
                    line["structure_span"] = second-first
                    return dict(line=line, points=points)
                def sequence(first, candles=frame, hs=highs, ls=lows):
                    if mirror:
                        upper, lower = candidate("high",155,194), candidate("low",first,189)
                    else:
                        upper, lower = candidate("high",first,189), candidate("low",155,194)
                    return calculate_pair_metrics(upper,lower,198,
                        highs=hs,lows=ls,candles=candles)["anchor_sequence"]
                old = sequence(151)
                self.assertTrue(old["first_anchor_terminal"], old)
                self.assertTrue(old["swing_contraction_valid"], old)
                self.assertEqual(old["countertrend_start_witness"],155)
                self.assertFalse(old["valid"], old)
                corrected = sequence(159)
                self.assertIsNone(corrected["countertrend_start_witness"])
                self.assertTrue(corrected["valid"], corrected)
                # With no candles the new proof is unavailable.
                self.assertIsNone(sequence(151, candles=None)["countertrend_start_witness"])
                # No confirmed contraction following the alternative B/C:
                # the new witness must not reject an unproved start.
                if mirror:
                    hs = [p for p in highs if p["index"] <= 155]
                    incomplete = sequence(151, hs=hs)
                else:
                    ls = [p for p in lows if p["index"] <= 155]
                    incomplete = sequence(151, ls=ls)
                self.assertIsNone(incomplete["countertrend_start_witness"])

    def test_apex_cap_change_preserves_frozen_controls(self):
        # Compare the actual revised pipeline with the same pipeline
        # without the narrowly proven distant-apex replacement.
        import geometry.engine as engine
        from unittest.mock import patch
        from wedge.detector import detect_structure
        def identity(geometry, frame):
            if geometry is None:
                return None
            return dict(
                anchors=[geometry.upper_line["anchor_index"],
                         geometry.upper_line["second_index"],
                         geometry.lower_line["anchor_index"],
                         geometry.lower_line["second_index"]],
                end=geometry.end_index,
                sequence=geometry.pair_metrics.get("anchor_sequence"),
                apex=geometry.validation["checks"]["apex_quality"],
                detected=detect_structure(geometry, candles=frame).get("detected"))
        frames = {"SOXX": self._soxx_frame()}
        cases = json.loads(FORMATION_FIT_FIXTURE.read_text(encoding="utf-8"))["cases"]
        for name in ("PONS", "POL", "AEVO", "INJ", "XRP", "HIMS", "QQQ", "CHIP"):
            frames[name] = pd.DataFrame(cases[name]["candles"],
                columns=["time","open","high","low","close","volume"])
        for name, frame in frames.items():
            hs, ls = find_pivots(frame.copy())
            with patch.object(engine, "_recover_countertrend_apex", return_value=[]):
                baseline = analyze_geometry(hs,ls,len(frame)-1,frame,_freshness_predicate)
            variant = analyze_geometry(hs,ls,len(frame)-1,frame,_freshness_predicate)
            print("APEX_CAP_SENSITIVITY", json.dumps(dict(
                symbol=name, baseline=identity(baseline,frame),
                variant=identity(variant,frame)), default=str, sort_keys=True))
            if name == "SOXX":
                self.assertIsNone(baseline)
                self.assertIsNotNone(variant)
                self.assertEqual(identity(variant,frame)["anchors"], [159,189,155,194])
                self.assertTrue(identity(variant,frame)["detected"])
                proof = variant.pair_metrics["countertrend_apex_recovery"]
                self.assertEqual((proof["rejected_start"], proof["replacement_start"]), (151,155))
                self.assertEqual(proof["original_apex_quality"]["reason"], "Apex extension too large")
                self.assertFalse(proof["original_apex_quality"]["valid"])
            else:
                self.assertEqual(identity(baseline,frame), identity(variant,frame), name)
                if name != "PONS":
                    self.assertIsNone(variant, name)
                else:
                    self.assertEqual(identity(variant,frame)["anchors"], [143,167,145,186])

    def test_apex_policy_preserves_independent_shape_gates(self):
        from geometry.validation import validate_geometry
        from geometry.apex import calculate_apex
        from geometry.compression import calculate_compression
        def validate(us, ls, width):
            upper = {"slope":us, "intercept":100+width}
            lower = {"slope":ls, "intercept":100.}
            return validate_geometry(upper, lower, calculate_apex(upper,lower),
                calculate_compression(upper,lower,0,100),
                {"upper_touches":2,"lower_touches":2}, 0, 100)
        # 10% compression with nearly parallel slopes still fails.
        parallel = validate(1.,1.01,10.)
        self.assertFalse(parallel["checks"]["apex_quality"]["valid"])
        self.assertEqual(parallel["checks"]["apex_quality"]["reason"],
                         "Trendlines almost parallel")
        self.assertFalse(parallel["valid"])
        # A converging wedge with <5% compression is still rejected.
        shallow = validate(1.,1.1,300.)
        self.assertFalse(shallow["checks"]["compression"]["valid"])
        self.assertFalse(shallow["valid"])
        # The default distance cap remains binding for ordinary wedges.
        distant = validate(1.,1.1,50.)
        self.assertFalse(distant["valid"])
        self.assertEqual(distant["checks"]["apex_quality"]["reason"],
                         "Apex extension too large")
        # The existing distance cap for triangles is untouched.
        triangle = validate(-.1,.1,100.)
        self.assertFalse(triangle["checks"]["apex_quality"]["valid"])
        self.assertEqual(triangle["checks"]["apex_quality"]["reason"],
                         "Apex extension too large")
        self.assertFalse(triangle["valid"])

    def test_native_soxx_selects_corrected_initial_anchors(self):
        # A/B acceptance alone does not establish native candidate generation
        # or selection. Exercise the real pipeline on the full owner window.
        import geometry.engine as engine
        from unittest.mock import patch
        frame = self._soxx_frame()
        highs, lows = find_pivots(frame.copy())
        expected = [159, 189, 155, 194]
        previous = [151, 189, 155, 194]
        traces = []
        native = engine.evaluate_candidate_pair
        def observe(u, l, *args, **kwargs):
            g = native(u, l, *args, **kwargs)
            keys = [u["line"]["anchor_index"],u["line"]["second_index"],
                    l["line"]["anchor_index"],l["line"]["second_index"]]
            if keys in (expected, previous):
                traces.append((keys, None if g is None else dict(
                    sequence=g.pair_metrics.get("anchor_sequence"),
                    validation=g.validation,
                    boundary=engine._is_boundary_structurally_valid(g),
                    fresh=engine._is_candidate_fresh(g, _freshness_predicate))))
            return g
        # Observe the real evidence, then prove no recovery is possible
        # without the rejected predecessor or with altered episode evidence.
        from copy import deepcopy
        recover = engine._recover_countertrend_apex
        def prove(deferred, comparisons):
            self.assertTrue(deferred)
            self.assertEqual(recover(deepcopy(deferred), []), [])
            mismatched = deepcopy(comparisons)
            for record in mismatched:
                record["geometry"].pair_metrics["anchor_sequence"]["third_pivot_index"] = -1
            self.assertEqual(recover(deepcopy(deferred), mismatched), [])
            return recover(deferred, comparisons)
        with patch.object(engine, "evaluate_candidate_pair", side_effect=observe), \
                patch.object(engine, "_recover_countertrend_apex", side_effect=prove):
            winner = engine.analyze_geometry(highs,lows,198,frame,_freshness_predicate)
        actual = None if winner is None else [
            winner.upper_line["anchor_index"],winner.upper_line["second_index"],
            winner.lower_line["anchor_index"],winner.lower_line["second_index"]]
        print("SOXX_NATIVE", dict(expected=expected, observed=actual, traces=traces))
        self.assertIsNotNone(actual)
        self.assertEqual(actual, expected)


class PlateauImpulseWitnessTest(unittest.TestCase):
    def test_qcom_equal_low_witness_is_causal_and_local(self):
        # QCOMUSDT M5 editor source-original:6c0dfeb1a57ea8a6dcdf0407.
        # Original bars digest 1b301b19ef7c4f1ea2e02fdbb1fc97de9bb29394c9ebcc952e7bf192eb93dc8b.
        # Owner drew low156, but actual preceding terminal low is 155.
        # Do not silently promote the drawn contact to a structural pivot.
        import hashlib
        from unittest.mock import patch
        from geometry.pair_metrics import _countertrend_start_witness, _confirmed_plateau_reversal
        from geometry.triangle_boundaries import local_alternation_pivots
        import geometry.engine as engine
        rows=[list(map(int,x.split(","))) for x in """17642,17674,17637,17656 17656,17745,17656,17738 17738,17774,17726,17763 17763,17763,17709,17709 17709,17709,17667,17672 17672,17684,17642,17664 17664,17733,17664,17733 17733,17741,17718,17735 17735,17755,17735,17752 17752,17752,17667,17671
17671,17732,17659,17719 17719,17729,17719,17720 17720,17720,17686,17686 17686,17729,17686,17729 17729,17733,17606,17606 17606,17662,17606,17651 17651,17669,17645,17645 17645,17662,17643,17643 17643,17653,17623,17623 17623,17623,17597,17604
17604,17632,17603,17623 17623,17662,17623,17643 17643,17650,17617,17617 17617,17629,17615,17620 17620,17634,17608,17608 17608,17650,17608,17650 17650,17653,17589,17589 17589,17596,17571,17571 17571,17571,17526,17528 17528,17546,17511,17524
17524,17524,17513,17513 17513,17513,17487,17487 17487,17488,17438,17439 17439,17477,17439,17477 17477,17479,17477,17479 17479,17487,17479,17480 17480,17524,17468,17468 17468,17476,17313,17363 17363,17363,17077,17095 17095,17143,16975,17069
17069,17104,17069,17080 17080,17103,17079,17083 17083,17107,17075,17096 17096,17106,17089,17099 17099,17106,17085,17086 17086,17092,17070,17070 17070,17126,17063,17073 17073,17073,17043,17048 17048,17078,17044,17064 17064,17070,17063,17070
17070,17076,17059,17076 17076,17101,17061,17101 17101,17101,17087,17098 17098,17119,17098,17117 17117,17156,17117,17156 17156,17156,17099,17099 17099,17110,17077,17110 17110,17129,17095,17129 17129,17129,17129,17129 17129,17129,17078,17080
17080,17080,17072,17072 17072,17072,17072,17072 17072,17072,17072,17072 17072,17156,17072,17156 17156,17254,17156,17211 17211,17219,17211,17219 17219,17222,17208,17222 17222,17222,17197,17209 17209,17209,17145,17145 17145,17150,17133,17135
17135,17166,17135,17146 17146,17146,17146,17146 17146,17152,17140,17144 17144,17169,17144,17169 17169,17169,17169,17169 17169,17178,17169,17169 17169,17177,17160,17161 17161,17161,17152,17152 17152,17152,17109,17109 17109,17110,17106,17110
17110,17110,17079,17079 17079,17096,17055,17088 17088,17099,17088,17099 17099,17099,17088,17088 17088,17100,17085,17100 17100,17134,17100,17134 17134,17138,17119,17132 17132,17160,17117,17160 17160,17176,17151,17172 17172,17180,17150,17175
17175,17175,17113,17120 17120,17127,17112,17127 17127,17127,17080,17080 17080,17080,17054,17058 17058,17101,17058,17101 17101,17101,17094,17094 17094,17094,17094,17094 17094,17094,17089,17089 17089,17108,17089,17108 17108,17167,17105,17167
17167,17167,17167,17167 17167,17176,17167,17174 17174,17187,17155,17187 17187,17273,17187,17246 17246,17262,17243,17260 17260,17260,17240,17245 17245,17302,17245,17302 17302,17302,17264,17274 17274,17300,17274,17300 17300,17326,17300,17324
17324,17324,17289,17289 17289,17336,17289,17336 17336,17371,17336,17371 17371,17371,17334,17334 17334,17334,17324,17327 17327,17327,17293,17293 17293,17334,17293,17328 17328,17328,17301,17301 17301,17301,17227,17227 17227,17227,17217,17217
17217,17263,17214,17214 17214,17231,17214,17231 17231,17261,17231,17253 17253,17271,17236,17244 17244,17246,17229,17237 17237,17250,17237,17250 17250,17250,17206,17206 17206,17216,17194,17194 17194,17232,17194,17232 17232,17242,17225,17242
17242,17257,17223,17223 17223,17253,17223,17244 17244,17244,17226,17226 17226,17230,17203,17214 17214,17217,17214,17217 17217,17217,17207,17217 17217,17217,17193,17194 17194,17194,17163,17189 17189,17195,17180,17195 17195,17195,17186,17192
17192,17206,17189,17196 17196,17196,17174,17177 17177,17181,17165,17172 17172,17180,17154,17180 17180,17183,17180,17180 17180,17180,17176,17180 17180,17180,17147,17147 17147,17147,17123,17123 17123,17157,17123,17157 17157,17157,17112,17112
17112,17123,17112,17112 17112,17112,17065,17065 17065,17082,17047,17047 17047,17080,17039,17080 17080,17081,17020,17027 17027,17027,16998,17012 17012,17077,17002,17077 17077,17104,17077,17092 17092,17119,17092,17119 17119,17126,17100,17109
17109,17109,17084,17086 17086,17114,17086,17091 17091,17091,17079,17079 17079,17079,17048,17048 17048,17072,17048,17070 17070,17070,17067,17067 17067,17067,17067,17067 17067,17112,17067,17106 17106,17110,17106,17110 17110,17110,17110,17110
17110,17178,17110,17170 17170,17172,17135,17135 17135,17135,17135,17135 17135,17135,17127,17127 17127,17127,17127,17127 17127,17142,17127,17142 17142,17145,17142,17145 17145,17168,17145,17168 17168,17168,17158,17167 17167,17193,17163,17193
17193,17193,17152,17164 17164,17177,17146,17175 17175,17175,17160,17160 17160,17200,17158,17200 17200,17222,17194,17222 17222,17222,17207,17217 17217,17229,17217,17229 17229,17229,17193,17197 17197,17234,17197,17231 17231,17245,17222,17237
17237,17237,17224,17224 17224,17224,17224,17224 17224,17224,17193,17193 17193,17193,17172,17172 17172,17177,17153,17173 17173,17232,17172,17232 17232,17264,17217,17217 17217,17231,17217,17221 17221,17223,17218,17222""".split()]
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         "be53f9ce9db9668cd6bd3929cc56bdc0086b22f2d0cd5af7b833168bd49e027e")
        frame=pd.DataFrame(rows,columns=["open","high","low","close"])/100
        frame["time"]=[1796060700000+i*300000 for i in range(len(frame))]
        frame["volume"]=0.
        hs,ls=find_pivots(frame.copy())
        self.assertEqual(float(frame.low.iloc[155]),169.98)
        self.assertEqual(float(frame.low.iloc[156]),170.02)
        self.assertEqual(list(frame.low.iloc[163:165]),[170.48,170.48])
        self.assertNotIn(163,[p["index"] for p in ls])
        self.assertNotIn(164,[p["index"] for p in ls])
        # The geometry-local raw pivot stream now exposes the later
        # plateau contact; the ordinary global stream stays unchanged.
        from geometry.candidate import build_candidate_lines
        from geometry.filter import filter_candidates
        from geometry.wedge_boundaries import build_strict_wedge_support_lines
        raw_h,raw_l=find_pivots(frame.copy(),min_change=0,include_equal=True)
        self.assertNotIn(163,[p["index"] for p in raw_l])
        self.assertIn(164,[p["index"] for p in raw_l])
        qh,ql=local_alternation_pivots(frame,198,include_equal=True)
        self.assertIn(164,[p["index"] for p in ql])
        self.assertNotIn(163,[p["index"] for p in ql])
        self.assertNotIn(164,[p["index"] for p in local_alternation_pivots(frame,198)[1]])
        self.assertNotIn(164,[p["index"] for p in local_alternation_pivots(frame,166,include_equal=True)[1]])
        upper=filter_candidates(build_candidate_lines(hs))
        lower=filter_candidates(build_candidate_lines(ls))
        _,extra=build_strict_wedge_support_lines(hs,ls,upper,lower,frame,198)
        self.assertTrue(any(c["anchor_index"]==155 and c["second_index"]==164
                            for c in extra))
        self.assertFalse(any(c["second_index"]==163 for c in extra))
        # A generated contact still has to pass the complete pair gates.
        # The owner's tie-break is the last equal extremum. Confirmation
        # only becomes available three closed candles after that contact.
        self.assertEqual(_confirmed_plateau_reversal("low",160,170,frame,198),(164,170.48))
        self.assertIsNone(_confirmed_plateau_reversal("low",160,170,frame,166))
        self.assertEqual(_confirmed_plateau_reversal("low",160,170,frame,167),(164,170.48))
        self.assertIsNone(_confirmed_plateau_reversal("low",160,167,frame,198))
        mirrored=pd.DataFrame({"high":300-frame.low})
        self.assertEqual(_confirmed_plateau_reversal("high",160,170,mirrored,198),(164,float(mirrored.high.iloc[164])))
        # In a rising lower ray the earlier equal low would leave the
        # later wick outside. In a falling upper ray the inverse applies.
        def ray(a,b,index):
            return a[1]+(b[1]-a[1])*(index-a[0])/(b[0]-a[0])
        origin=(155,float(frame.low.iloc[155]))
        early=(163,float(frame.low.iloc[163]))
        late=(164,float(frame.low.iloc[164]))
        self.assertGreater(ray(origin,early,164),late[1])
        self.assertLess(ray(origin,late,163),early[1])
        upper_origin=(155,300-origin[1])
        upper_early=(163,300-early[1])
        upper_late=(164,300-late[1])
        self.assertLess(ray(upper_origin,upper_early,164),upper_late[1])
        self.assertGreater(ray(upper_origin,upper_late,163),upper_early[1])
        args=("high",140,172.06,155,169.98,hs,ls,frame,198)
        with patch("geometry.pair_metrics._confirmed_plateau_reversal",return_value=None):
            self.assertIsNone(_countertrend_start_witness(*args))
        self.assertEqual(_countertrend_start_witness(*args),155)
        # A regular strict pivot remains the ordinary path; no fabricated
        # plateau evidence if the equal-price contact is broken.
        broken=frame.copy()
        broken.loc[164,"low"]=170.49
        self.assertIsNone(_confirmed_plateau_reversal("low",160,170,broken,198))
        def identity(g):
            if g is None:
                return None
            return dict(anchors=[g.upper_line["anchor_index"],g.upper_line["second_index"],
                        g.lower_line["anchor_index"],g.lower_line["second_index"]],
                        sequence=g.pair_metrics.get("anchor_sequence"),end=g.end_index)
        with patch("geometry.pair_metrics._confirmed_plateau_reversal",return_value=None):
            baseline=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        variant=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        print("QCOM_PLATEAU_NATIVE",json.dumps(dict(baseline=identity(baseline),variant=identity(variant)),
                                               default=str,sort_keys=True))
        self.assertEqual(find_pivots(frame.copy()),(hs,ls))
        # Separate the missing as-of support from post-formation price action.
        # H189 only becomes confirmed at decision 192 (three closed bars).
        # L187 is a raw confirmed support but is omitted by the 0.3% local
        # alternation filter; L194 is not yet confirmed.
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        from geometry.wedge_boundaries import build_strict_wedge_support_lines
        from geometry.triangle_boundaries import anchor_order_possible
        from wedge.detector import detect_structure
        decision=192
        prefix_frame=frame.iloc[:decision+1].copy()
        ph,pl=find_pivots(prefix_frame.copy())
        _,raw_lows=find_pivots(prefix_frame.copy(),min_change=0)
        _,local_lows=local_alternation_pivots(prefix_frame,decision)
        self.assertIn(187,[p["index"] for p in raw_lows])
        self.assertNotIn(187,[p["index"] for p in local_lows])
        self.assertNotIn(194,[p["index"] for p in raw_lows])
        self.assertIn(189,[p["index"] for p in ph])
        upper_pool=filter_candidates(build_candidate_lines(ph))
        lower_pool=filter_candidates(build_candidate_lines(pl))
        _,strict_pool=build_strict_wedge_support_lines(ph,pl,upper_pool,lower_pool,prefix_frame,decision)
        pick=lambda pool,a,b:next((c for c in pool if (c["anchor_index"],c["second_index"])==(a,b)),None)
        actual=pick(strict_pool,155,164)
        self.assertIsNotNone(actual)
        self.assertEqual(actual["strict_wedge_plateau_span_support"],187)
        target_upper=pick(upper_pool,159,189)
        self.assertIsNotNone(target_upper)
        plateau=next(p for p in ql if p["index"]==164)
        support=next(p for p in raw_lows if p["index"]==187)
        augmented=sorted([*local_lows,plateau,support],key=lambda p:p["index"])
        target_lower=pick(build_candidate_lines(augmented,min_line_span=1),155,164)
        self.assertIsNotNone(target_lower)
        self.assertEqual(target_lower["structure_span"],32)
        self.assertEqual([p["index"] for p in target_lower["points"]],[155,164,181,187])
        self.assertEqual(evaluate_strict_wedge_wicks(target_lower["line"],prefix_frame,
                         "lower",189,decision),[156])
        self.assertEqual(evaluate_strict_wedge_wicks(target_lower["line"],frame,
                         "lower",194,198),[156,192,193,194])
        target_lower["strict_wedge_support"]="lower"
        self.assertTrue(anchor_order_possible(target_upper["line"],target_lower["line"],ph,pl))
        evaluated=engine.evaluate_candidate_pair(target_upper,target_lower,highs=ph,lows=pl,
                                                 current_index=decision,candles=prefix_frame)
        # No injected candidate: compare the production path with the
        # single new support recovery disabled, then with it enabled.
        with patch("geometry.wedge_boundaries._extend_plateau_support",return_value=None):
            prefix_baseline=engine.analyze_geometry(ph,pl,decision,prefix_frame,_freshness_predicate)
        prefix_variant=engine.analyze_geometry(ph,pl,decision,prefix_frame,_freshness_predicate)
        self.assertIsNone(prefix_baseline)
        self.assertIsNotNone(prefix_variant)
        self.assertEqual(identity(prefix_variant)["anchors"],[159,189,155,164])
        self.assertEqual(prefix_variant.end_index,189)
        self.assertEqual(prefix_variant.pair_metrics["strict_wedge_plateau_span_support"],187)
        self.assertTrue(detect_structure(prefix_variant,candles=prefix_frame)["detected"])
        self.assertEqual(prefix_variant.pair_metrics["strict_wick_exception_index"],156)
        # A later confirmation cannot retroactively enter a shorter window.
        early=prefix_frame.iloc[:190].copy()
        eh,el=find_pivots(early.copy())
        _,early_strict=build_strict_wedge_support_lines(eh,el,
            filter_candidates(build_candidate_lines(eh)),filter_candidates(build_candidate_lines(el)),early,189)
        self.assertIsNone(pick(early_strict,155,164))
        self.assertEqual([p["index"] for p in actual["points"]],[155,164,181,187])
        self.assertIsNone(engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate))
        details=None if evaluated is None else dict(
            identity=identity(evaluated),validation=evaluated.validation,
            wick=evaluated.pair_metrics.get("strict_wick_exception_index"),
            boundary=engine._is_boundary_structurally_valid(evaluated),
            local=engine._is_candidate_local(evaluated,decision),
            fresh=engine._is_candidate_fresh(evaluated,_freshness_predicate),
            detected=detect_structure(evaluated,candles=prefix_frame).get("detected"))
        print("QCOM_PREFIX_SUPPORT",json.dumps(dict(decision=decision,
            upper_points=[p["index"] for p in target_upper["points"]],
            lower_points=[p["index"] for p in target_lower["points"]],
            direct=details,baseline=identity(prefix_baseline),
            with_raw_support=identity(prefix_variant)),default=str,sort_keys=True))

        if variant is not None:
            self.assertNotEqual((variant.upper_line["anchor_index"],variant.lower_line["anchor_index"]),(140,155))


class PlaysoutOwnerAnchorEvidenceTest(unittest.TestCase):
    def test_owner_playsout_rising_wedge_native_boundary(self):
        # source-original:0322c59f26967bac0305b7e7
        # Original archive bars SHA 4870b90b8c3ca9a1683788546655c6d5dd9f888dc5635b2be97ec7f9d2d8544b
        import hashlib
        import json
        import pandas as pd
        from pivots import find_pivots
        from geometry import engine
        from geometry.candidate import build_candidate_lines
        from geometry.filter import filter_candidates
        from geometry.triangle_boundaries import local_alternation_pivots
        from geometry.wedge_boundaries import build_wedge_hull_support_lines, wedge_hull_pair_allowed
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        from wedge.analyzer import _freshness_predicate
        from wedge.detector import detect_structure
        rows=[list(map(int,x.split(","))) for x in """6661,6661,6617,6655 6655,6655,6655,6655 6655,6655,6622,6636 6636,6636,6617,6617 6617,6646,6617,6646 6646,6646,6588,6603 6603,6630,6603,6606 6606,6606,6585,6605 6605,6616,6594,6596 6596,6596,6587,6587
6587,6588,6573,6574 6574,6581,6572,6572 6572,6581,6560,6560 6560,6563,6560,6562 6562,6577,6555,6577 6577,6577,6570,6570 6570,6578,6567,6567 6567,6581,6563,6581 6581,6581,6552,6552 6552,6554,6552,6554
6554,6579,6553,6579 6579,6579,6562,6567 6567,6590,6567,6576 6576,6576,6576,6576 6576,6576,6565,6570 6570,6573,6556,6556 6556,6622,6556,6612 6612,6620,6606,6620 6620,6620,6609,6609 6609,6609,6609,6609
6609,6609,6600,6600 6600,6622,6600,6614 6614,6642,6614,6619 6619,6634,6615,6615 6615,6644,6615,6617 6617,6646,6617,6622 6622,6622,6622,6622 6622,6635,6622,6635 6635,6698,6635,6679 6679,6710,6679,6710
6710,6710,6667,6667 6667,6712,6667,6712 6712,6723,6645,6645 6645,6663,6645,6659 6659,6659,6627,6627 6627,6627,6627,6627 6627,6690,6627,6690 6690,6695,6615,6632 6632,6650,6623,6628 6628,6659,6623,6646
6646,6666,6621,6662 6662,6690,6662,6690 6690,6698,6671,6671 6671,6698,6671,6676 6676,6708,6665,6665 6665,6702,6665,6665 6665,6712,6665,6675 6675,6705,6675,6685 6685,6699,6682,6696 6696,6710,6673,6678
6678,6696,6673,6696 6696,6705,6680,6680 6680,6685,6676,6676 6676,6676,6646,6647 6647,6657,6647,6656 6656,6656,6620,6620 6620,6640,6620,6640 6640,6641,6640,6641 6641,6676,6641,6676 6676,6690,6640,6651
6651,6668,6637,6668 6668,6668,6637,6642 6642,6676,6642,6676 6676,6676,6659,6664 6664,6664,6600,6608 6608,6638,6608,6638 6638,6671,6628,6646 6646,6646,6626,6626 6626,6626,6606,6606 6606,6660,6606,6660
6660,6660,6630,6643 6643,6661,6615,6661 6661,6661,6628,6628 6628,6676,6628,6676 6676,6676,6660,6660 6660,6660,6660,6660 6660,6682,6660,6662 6662,6702,6662,6670 6670,6712,6670,6682 6682,6790,6682,6790
6790,6824,6776,6781 6781,6805,6769,6796 6796,6809,6736,6754 6754,6817,6754,6802 6802,6802,6773,6780 6780,6780,6780,6780 6780,6841,6769,6793 6793,6793,6735,6743 6743,6769,6717,6717 6717,6735,6643,6643
6643,6686,6643,6681 6681,6681,6643,6643 6643,6675,6589,6592 6592,6655,6592,6626 6626,6669,6614,6652 6652,6674,6617,6629 6629,6664,6629,6664 6664,6664,6664,6664 6664,6673,6649,6673 6673,6682,6627,6655
6655,6659,6632,6654 6654,6658,6605,6605 6605,6634,6584,6634 6634,6634,6584,6584 6584,6606,6583,6606 6606,6634,6590,6632 6632,6632,6611,6623 6623,6629,6601,6605 6605,6609,6605,6608 6608,6623,6597,6623
6623,6623,6593,6613 6613,6632,6613,6632 6632,6657,6631,6656 6656,6656,6616,6646 6646,6659,6622,6659 6659,6659,6641,6643 6643,6666,6607,6666 6666,6711,6647,6697 6697,6746,6697,6741 6741,6741,6715,6716
6716,6746,6716,6745 6745,6745,6683,6744 6744,6746,6703,6746 6746,6931,6744,6871 6871,6917,6820,6834 6834,6848,6828,6828 6828,6844,6781,6781 6781,6827,6777,6810 6810,6810,6753,6761 6761,6786,6748,6762
6762,6767,6760,6767 6767,6790,6760,6760 6760,6760,6722,6740 6740,6759,6740,6759 6759,6759,6759,6759 6759,6759,6759,6759 6759,6825,6759,6825 6825,6825,6825,6825 6825,6825,6785,6785 6785,6807,6767,6767
6767,6791,6766,6766 6766,6766,6764,6764 6764,6837,6764,6837 6837,6837,6790,6835 6835,6835,6775,6832 6832,6850,6803,6803 6803,6807,6792,6792 6792,6878,6792,6878 6878,6878,6824,6852 6852,6852,6822,6822
6822,6822,6814,6814 6814,6814,6795,6795 6795,6795,6795,6795 6795,6876,6795,6842 6842,6938,6826,6857 6857,6879,6803,6852 6852,6852,6794,6795 6795,6795,6781,6781 6781,6821,6781,6821 6821,6840,6792,6840
6840,6841,6840,6841 6841,6879,6841,6853 6853,6907,6842,6847 6847,6879,6847,6866 6866,6866,6853,6853 6853,6853,6853,6853 6853,6865,6826,6826 6826,6830,6826,6829 6829,6875,6829,6841 6841,6913,6841,6877
6877,6877,6872,6872 6872,6880,6872,6880 6880,6967,6880,6945 6945,6957,6911,6911 6911,6911,6911,6911 6911,6911,6900,6900 6900,6900,6900,6900 6900,6900,6886,6886 6886,6909,6858,6892 6892,6892,6852,6860
6860,6860,6860,6860 6860,6860,6860,6860 6860,6860,6860,6860 6860,6860,6845,6845 6845,6853,6822,6853 6853,6853,6851,6851 6851,6866,6851,6866 6866,6866,6866,6866 6866,6870,6842,6870""".split()]
        self.assertEqual(len(rows),199)
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         "d7cf586baa0bd38c9fd94bfaab94170ccabf7c8bc3957077cffa8b221f60db94")
        f=pd.DataFrame(rows,columns=["open","high","low","close"])/1000000
        f["time"]=[1796064600000+i*300000 for i in range(len(f))]
        f["volume"]=0.
        hs,ls=find_pivots(f.copy())
        rh,rl=find_pivots(f.copy(),min_change=0)
        qh,ql=local_alternation_pivots(f,198)
        self.assertIn(164,[p["index"] for p in rh])
        self.assertNotIn(164,[p["index"] for p in hs])
        def pick(pool,a,b):
            return next((c for c in pool if (c["anchor_index"],c["second_index"])==(a,b)),None)
        u=filter_candidates(build_candidate_lines(hs))
        l=filter_candidates(build_candidate_lines(ls))
        hu,hl=build_wedge_hull_support_lines(hs,ls,u,l,f,198)
        upper=pick(build_candidate_lines(qh),133,182)
        lower=pick(l,142,194)
        def identity(g):
            if g is None:
                return None
            return dict(anchors=[g.upper_line["anchor_index"],g.upper_line["second_index"],
                        g.lower_line["anchor_index"],g.lower_line["second_index"]],
                        end=g.end_index,sequence=g.pair_metrics.get("anchor_sequence"),
                        mode=g.pair_metrics.get("geometry_mode"),validation=g.validation["valid"],
                        local=engine._is_candidate_local(g,198),
                        fresh=engine._is_candidate_fresh(g,_freshness_predicate),
                        detected=detect_structure(g,candles=f)["detected"])
        self.assertIsNotNone(upper)
        self.assertIsNotNone(lower)
        self.assertIsNone(pick(u,133,182))
        self.assertEqual([p["index"] for p in upper["points"]],[133,164,182])
        self.assertEqual(evaluate_strict_wedge_wicks(upper["line"],f,"upper",194,198),[])
        self.assertEqual(evaluate_strict_wedge_wicks(lower["line"],f,"lower",194,198),[])
        restored=next(c for c in hu if (c["anchor_index"],c["second_index"])==(133,182)
                      and c.get("wedge_hull_local_confirmation")==164)
        self.assertEqual([p["index"] for p in restored["points"]],[133,164,182])
        self.assertTrue(wedge_hull_pair_allowed(restored,lower,hs,ls,f,198))
        from unittest.mock import patch
        from geometry.wedge_boundaries import prefer_recovered_wedge_hulls
        original=engine.build_wedge_hull_support_lines
        def legacy_only(*args,**kwargs):
            a,b=original(*args,**kwargs)
            return tuple([c for c in pool if c.get("wedge_hull_local_confirmation") is None]
                         for pool in (a,b))
        from geometry import evaluation
        with patch.object(engine,"build_wedge_hull_support_lines",side_effect=legacy_only):
            with patch.object(evaluation,"_triangle_outer_extreme_crossed",return_value=False):
                baseline=engine.analyze_geometry(hs,ls,198,f,_freshness_predicate)
            rejected=engine.analyze_geometry(hs,ls,198,f,_freshness_predicate)
        self.assertEqual(identity(baseline)["anchors"],[133,172,142,194])
        self.assertTrue(rejected is None or identity(rejected)["anchors"] != [133,172,142,194])
        winner=engine.analyze_geometry(hs,ls,198,f,_freshness_predicate)
        self.assertEqual(identity(winner)["anchors"],[133,182,142,194])
        self.assertEqual(winner.pair_metrics["wedge_hull_local_confirmation"],164)
        self.assertEqual(winner.end_index,194)
        self.assertEqual(winner.pair_metrics["anchor_sequence"]["family"],"rising")
        self.assertTrue(identity(winner)["detected"])
        self.assertTrue(identity(winner)["fresh"])
        self.assertTrue(identity(winner)["validation"])
        self.assertTrue(identity(winner)["local"])
        self.assertEqual(identity(winner)["mode"],"CANONICAL")
        # No predecessor and no candles: this alternative cannot create
        # a new episode merely because its geometry looks better.
        candidate=dict(geometry=winner,fresh=True,strict_wick_exception=False,
                       mode_priority=1,body_breaches=0,score=0)
        self.assertEqual(prefer_recovered_wedge_hulls([candidate],f),[])
        self.assertEqual(prefer_recovered_wedge_hulls([candidate],None),[])
        print("PLAYSOUT_NATIVE_RESTORATION",json.dumps(
            dict(baseline=identity(baseline),winner=identity(winner)),
            default=str,sort_keys=True))


class OpOwnerGeometryEvidenceTest(unittest.TestCase):
    """Two distinct original editor windows; offline diagnosis, no gate waiver."""
    def _frame(self, packed, digest, start, scale=100000):
        import base64
        import hashlib
        import struct
        import zlib
        from itertools import accumulate
        # Lossless signed integer deltas of scaled OHLC, exact source rows.
        raw=zlib.decompress(base64.b64decode(packed))
        values=list(accumulate(struct.unpack("<"+"h"*(len(raw)//2),raw)))
        rows=[values[i:i+4] for i in range(0,len(values),4)]
        self.assertEqual(len(rows),199)
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),digest)
        f=pd.DataFrame(rows,columns=["open","high","low","close"])/scale
        f["time"]=[start+i*300000 for i in range(len(f))]
        f["volume"]=0.
        return f

    def _identity(self,g,f):
        from geometry import engine
        from wedge.detector import detect_structure
        if g is None:
            return None
        return dict(anchors=[g.upper_line["anchor_index"],g.upper_line["second_index"],
                    g.lower_line["anchor_index"],g.lower_line["second_index"]],
                    end=g.end_index,sequence=g.pair_metrics.get("anchor_sequence"),
                    mode=g.pair_metrics.get("geometry_mode"),validation=g.validation["valid"],
                    local=engine._is_candidate_local(g,len(f)-1),
                    fresh=engine._is_candidate_fresh(g,_freshness_predicate),
                    detected=detect_structure(g,candles=f)["detected"])

    def test_corrected_op_falling_wedge_candidate_boundary(self):
        # source-original:b5acb79ca6e10ed00c8445a1; source bars SHA
        # 6546fdfe743f5ce55174d935c5979c0a5cbffdfb122f2158ecf13e35ac9a1b94.
        f=self._frame(
            "eNo1lEtPU1EUhTe0t5RCH5S2lPJUAa3Et0bFaOLERBOd+AP8Aw6MMwf+F+dGJ2pUEuNbNIL4FkVRQaE+QNEfsF33u9cO7so53efstdde+8x0r7E5L5pZyWY9LczYDw+EdXvum4UV++plYZP98Ywwaz+9JDxo435IWNX5XuFae+PD4GtvEibsjheEZXvhzRb+Jr1d3/447v+9OfvOfRt1rov7Zn2A/Q/eIxzWul/YrXPrhYHd8xTr557k3vfeR/xn7xbusgnfK0zbvNeErbZAfQO6z+L4hL41e8v/dXvi26lvkv0DdtUPC3fYY+oKlDfBuTn4HbHLvp86Jrwi7LGXviE+34o+z6i3ov0Mer4nb5utoGvKluHdrP+b0f0j9VZtGl0K+j/ULWkN8tXsC9ildYuww5bQzewu96e07mDdQN+kLcI3kB6hfnn7hL5disvHuhSIX4JHm60SX1CeCnX89Sy4iM4hnyLxi54Dl+PzZ/2kvkV76kPc02C/WXEVeK3Ap0OYpw9R/qJ9Y79LmKZvy/Av2TtfQ1wDPjn1LRf3r0Y9D/BVk3wTnmsX3yo+W6WOPtU5iC/mwIR0Dflvin1S1bmwrhZ7RP6MfJwhz+/Y9wvEtYhvAv6r8M1q3YEOv71NOCSeYZ/G7L7vRIeb3GviE/IdUf+3cP419yc0N2nq+MZ6MPZ5Svc1Udcv+BSlW9jXo3YJf43IH6H/tmuO9sN/hjybVU8P5y7gtwH5axA/PvQ9+PmVjwo7NZ8BcfPoNCBeo8zjJ/jUxWMk9meZvt2i3pR8E547Y6f9FDymmb9R9Xkk9m8WHV6iR0nxIe5Rf8bowxXqqovPDvhO845sUL4yfYvybtW89MHvGr4+Zuf9OL54gp9O2Dn81G63OVdVviF4THkdn4+jd7tdZL4qmsewvp12g3xVzYfF+dfRnxl8WRaGfd6mPMPsv+OepHQqots89ezTO7OLvk1QT5v6G5DnMzqF8f3M/xT9Tus9CeAzxzvUKp064bEA/5r2y+gTzWVB8xDg51ny5cQriPlE/lugb9lY77ze5cin87wbec1JiXMN4oqKD1hHvu4UZunPT/w7pDxr6eej+D2L3sPddp39Fr1z0Zx/jed3CV698ks3dUU8kronYf8AWJ+QKw==",
            "874cd0272253a31b62cdfa6deaaded7464a764e0f21f67f610cf4ea0b85c14db",1795919100000)
        from geometry import engine
        from geometry.candidate import build_candidate_lines
        from geometry.filter import filter_candidates
        from geometry.triangle_boundaries import local_alternation_pivots
        from geometry.wedge_boundaries import build_strict_wedge_support_lines
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        target=(147,190,153,179)
        def pick(pool,a,b):
            return next((c for c in pool if (c["anchor_index"],c["second_index"])==(a,b)),None)
        trace=[]
        for k in (193,198):
            p=f.iloc[:k+1].copy()
            h,l=find_pivots(p.copy())
            qh,ql=local_alternation_pivots(p,k)
            u,v=filter_candidates(build_candidate_lines(h)),filter_candidates(build_candidate_lines(l))
            su,sv=build_strict_wedge_support_lines(h,l,u,v,p,k)
            upper=pick(build_candidate_lines(qh),147,190)
            lower=pick(build_candidate_lines(ql,min_line_span=1),153,179)
            self.assertIsNotNone(upper)
            self.assertIsNotNone(lower)
            self.assertIsNone(pick(u,147,190))
            self.assertIsNone(pick(v,153,179))
            self.assertEqual(evaluate_strict_wedge_wicks(upper["line"],p,"upper",k,k),[])
            self.assertEqual(evaluate_strict_wedge_wicks(lower["line"],p,"lower",k,k),[])
            direct=engine.evaluate_candidate_pair(upper,lower,highs=h,lows=l,current_index=k,candles=p)
            from unittest.mock import patch
            from geometry.triangle_boundaries import build_short_extension_lines
            from geometry.wedge_boundaries import recover_non_strict_full_span
            short=build_short_extension_lines(l,"low",k,p)
            recovered=recover_non_strict_full_span(short,v,"lower",p,k)
            actual=pick(recovered,153,179)
            with patch.object(engine,"recover_non_strict_full_span",return_value=[]):
                baseline=self._identity(engine.analyze_geometry(h,l,k,p,_freshness_predicate),p)
            winner=self._identity(engine.analyze_geometry(h,l,k,p,_freshness_predicate),p)
            if k==193:
                self.assertIsNone(actual)
                self.assertEqual(winner,baseline)
            else:
                self.assertIsNotNone(actual)
                self.assertEqual(actual["structure_span"],41)
                self.assertEqual(actual["wedge_full_span_contact"],"lower")
                self.assertEqual(baseline["anchors"],[147,190,153,194])
                self.assertEqual(winner["anchors"],list(target))
                self.assertEqual(winner["mode"],"CANONICAL")
                self.assertEqual(winner["sequence"]["family"],"falling")
                self.assertTrue(all(winner[key] for key in ("detected","fresh","local","validation")))
                self.assertEqual(recover_non_strict_full_span(short,[],"lower",p,k),[])
                self.assertEqual(recover_non_strict_full_span(short,v,"lower",None,k),[])
            trace.append(dict(decision=k,upper_support=[x["index"] for x in upper["points"]],
                              lower_support=[x["index"] for x in lower["points"]],
                              strict_upper=pick(su,147,190) is not None,
                              strict_lower=pick(sv,153,179) is not None,
                              direct=self._identity(direct,p),baseline=baseline,native=winner))
        print("OP_CORRECTED_TRACE",json.dumps(trace,default=str,sort_keys=True))

    def test_other_op_false_positive_native_boundary(self):
        # source-original:cc1c65ddcffd3a0c3e525806; source bars SHA
        # 2d74d1606f07997bdbe9ba60eb633f0e8eb5abed5453d7f7207e3277caba9441.
        f=self._frame(
            "eNpNVNtuElEU3TMMMANlLmU6QLG11kuaNF7ig/oP/qhfYox3Y9RqJbZCaUuB0pbGxJftOmv2gy8szuzrWmfvE/db8lkDEfHki9aAicw0Ae7KK30KXJF9XQMGMtBVYEWOFCBV+Hvuj7zXBn5j+akd4C3gBjCTc82AN+Ub/Xfhvwts4nvEOhPiXeS/ze+H9MtkrCvAugy1yXwD3QLW5FQrwB6+56z7hvVTfA+BDeT12dcV43fkLfvqym/2E8qS/KqyYJ2mnNFeRR/u3JGRxc+0xbwlNgy3wKvFuifsq4I67uTLsfG5oL2Hc491h7QL8vvUb2n+f7XK/BMt+H2udeZbaEz7FfsqwGuN+i8Y74NfyHxnrFfgHmL2d0EdPNMrkmue16Gji2+DV8l3wvMm9OgDc/AojJ+z34Bfj/wPNKX+p9SxY9g0nXzUd3WeyEt9SP85+xPEJ/Q/5hwEyJ8z7oRxOfKk7OeIfOvIU6XfJfkEdi8h8kWmY5fxl/Rz81XqOeU9un5C8r1kf6HF15A/pX1GfQLo4VudmDpNGZdCnx7z7Vv+BfuvoE+x+yjvZWT6L9mXB/sq7+WcOtTAz/X5SD7oDvNMtQ1cRR8B7VPG5cDM5qvKuqXu7p47xAl5VcC7RvuccxDIH9uLGeMjzIeL7yN/l35Lq3NtczllnNu/ku8h+3f7tWn6lbzGvH+3jwn9lrbPY/o3wL9Jnc5s3wa0d+1eU5vzB+B9h/qc0u70iulf6p2AR/Yf3z7sXfpdk4eH9yGi/Yq8I/TTIJ+F6XFu/RxwfiObW7H3oI15Luf0K/UvYE9Zd0x8Li/0Gf0+Mt89+a7b9p6V8zbSdWAL8TXWLfe1sHlPoHPEfdpjXM/23cO75/G+P+l91h/wHctgD+we28w/5rsQ2vvWwhw3bf6cDtvI85j1fvCdi8FzgzxfM08hv8hzB3WEczfiucC+19jXkP4d5AvJc8j9Tmw+2vieM36Pc+vLO96/4N3wbZ9XeF7Yvsx5L3Wrk0GH3N6Tts2ByD+kJI0f",
            "cd01f53a54979cea34bcfdafe47f6374631d28526f0cc0b37441b14bba9f344d",1796002200000)
        from geometry import engine, evaluation
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks, outside_percent, line_value
        from unittest.mock import patch
        h,l=find_pivots(f.copy())
        # Historical owner-negative original geometry, not a claim that
        # every possible later pattern on this ticker is invalid.
        slope=(.06914-.0692)/(142-107)
        old_upper=dict(anchor_index=107,anchor_price=.0692,second_index=142,
                       slope=slope,intercept=.0692-slope*107)
        breaches=evaluate_strict_wedge_wicks(old_upper,f,"upper",183,198)
        self.assertIn(156,breaches)
        p=next(x for x in h if x["index"]==156)
        self.assertEqual(p["price"],.06957)
        gate=evaluation._triangle_outer_extreme_crossed
        self.assertTrue(gate(old_upper,h,"upper",f,183,198))
        self.assertFalse(gate(old_upper,h,"upper",f,155,198))
        self.assertFalse(gate(old_upper,h,"upper",f,156,158))
        self.assertTrue(gate(old_upper,h,"upper",f,156,159))
        self.assertFalse(gate(old_upper,[dict(p,price=.06956)],"upper",f,183,198))
        self.assertFalse(gate(old_upper,h,"upper",None,183,198))
        mirrored=f.copy()
        mirrored["low"]=.14-f["high"]
        lower=dict(old_upper,anchor_price=.14-old_upper["anchor_price"],
                   slope=-slope,intercept=.14-old_upper["intercept"])
        reflected=[dict(x,price=.14-x["price"]) for x in h]
        self.assertTrue(gate(lower,reflected,"lower",mirrored,183,198))
        with patch.object(evaluation,"_triangle_outer_extreme_crossed",return_value=False):
            baseline=self._identity(engine.analyze_geometry(h,l,198,f,_freshness_predicate),f)
        self.assertEqual(baseline["anchors"],[107,142,102,183])
        winner=self._identity(engine.analyze_geometry(h,l,198,f,_freshness_predicate),f)
        # Moving the second contact cannot rescue the same invalid episode.
        self.assertTrue(winner is None or not winner["detected"]
                        or winner["sequence"]["family"]!="triangle"
                        or (winner["anchors"][0],winner["anchors"][2])!=(107,102))
        # The alternative selected by the previous native run used the
        # actual candle 170 as its ray contact. It need not survive the
        # global pivot filter; the escaping pivot 156 does.
        later_price=float(f["high"].iloc[170])
        self.assertAlmostEqual(later_price,.06903,places=10)
        later_slope=(later_price-.0692)/(170-107)
        later_line=dict(old_upper,second_index=170,slope=later_slope,
                        intercept=.0692-later_slope*107)
        self.assertTrue(gate(later_line,h,"upper",f,183,198))
        print("OP_FALSE_POSITIVE_TRACE",json.dumps(dict(old_upper_breaches=breaches,
              outer_pivot=p,excess_percent=outside_percent(p["price"],line_value(old_upper,156),"upper"),
              baseline=baseline,native=winner),default=str,sort_keys=True))


    def test_alch_owner_false_positive_native_boundary(self):
        # source-original:af6f6be2fc6db9bdb237d100; source bars SHA
        # e3721e563fb46d3b5b8a57e098daca7b67e16fb14c63838bdb491b6b37c98141.
        f=self._frame(
            "eNpVVO1uFDEMdDbJZu+Dq1pVVPzg/R+Cl0EICRBtod376G6PC854km7vx1nZOPaMPfaX9Vb2eSvld8pO/zuZYJO8ZMHZbJRj9mq9nov9IGNe4/yao9pbucf5Sp7ylVqncTzsjHgrjT8gz2vumKfD+QwbGKf4BeSbYIu/0M/w/EPcqHHL/Z38xLnTe/O3X6/vk9qBeIU8nOJLi3hr5bUinh7vZliRA3B5zedwnpn/gu+J/AbF28PvyPuZeA13IL8Sz/hfeH9p+a2OFb/h9KxPwRPxfWL8A85OMnBF9e/ZByFez3eBOCPrVfHY/d8s9OsWvKT1fYQt9RsY13Dfw67Iu/AM5BEXcXbUgWf/C39Z1Mmp7gyX6cGxT4F1j4w7NDwP0GnPPon8Rt+Euuw0X8F5I9/zJ/jZu6R5NvDbI15PXQXWq/A3nZ5aPxL1Z3o/wSbOxU4eGW9i3U0fjvVdK/7Nom4iPxrP+K6O3/DuTn7lj/B/5pxZv5PmTajzEXlim4sj62h9q/pxjB81f098Efye8w58J+p+4rxVfGfimd7Voeoo8d21/MnXizmQxvvM+TpTXy+8N7xd0/8If9/m2ObMsb5CvfXURZ0j3/wszlb1d0sctq9MJ5/lK/v+0Ppq9dgTzx51CuxjaPMy0//AvCfoKlKv0viZfsp+K/XcsM6e+aXxvFB3xqfi3XIe6r7t2F/HeSr7tkO/x9aP2odu0YfyfkX+yz3wdj+2ei/3kOe9a/utzvvbngrcr8t9FzgflZeD339yzIvv",
            "2fc4ee9abe84258845c8d390e373d5c62ab8df1f22c400a5a504981283c674b4",1796003100000)
        from geometry import engine, evaluation
        from geometry.envelope_metrics import outside_percent, line_value
        from unittest.mock import patch
        h,l=find_pivots(f.copy())
        rh,rl=find_pivots(f.copy(),min_change=0)
        def ray(a,b,p,q):
            slope=(q-p)/(b-a)
            return dict(anchor_index=a,second_index=b,anchor_price=p,
                        slope=slope,intercept=p-slope*a)
        upper=ray(153,194,.02734,.02723)
        lower=ray(157,189,.027,.02714)
        hp=next(p for p in rh if p["index"]==186)
        lp=next(p for p in l if p["index"]==165)
        gate=evaluation._triangle_outer_extreme_crossed
        self.assertNotIn(186,[p["index"] for p in h])
        self.assertTrue(gate(upper,rh,"upper",f,194,198))
        self.assertTrue(gate(lower,l,"lower",f,194,198))
        self.assertFalse(gate(upper,h,"upper",f,194,198))
        actual_lower=ray(150,189,.02689,.02714)
        self.assertFalse(gate(actual_lower,l,"lower",f,194,198))
        witness=evaluation._triangle_outer_witness_points
        enhanced=witness(upper,h,rh,rl,"upper")
        self.assertEqual({p["index"] for p in enhanced}-{p["index"] for p in h},{186})
        self.assertTrue(gate(upper,enhanced,"upper",f,194,198))
        self.assertFalse(gate(upper,enhanced,"upper",f,186,188))
        self.assertTrue(gate(upper,enhanced,"upper",f,186,189))
        self.assertNotIn(186,[p["index"] for p in witness(
            upper,h,rh,rl+[dict(index=180,price=.027)],"upper")])
        self.assertNotIn(186,[p["index"] for p in witness(
            upper,[p for p in h if p["index"]!=175],rh,rl,"upper")])
        # Mirror the same real extremum sequence and preserve its direction.
        reflect=lambda points:[dict(p,price=.055-p["price"]) for p in points]
        mirrored=f.copy()
        mirrored["low"]=.055-f["high"]
        mirrored_line=ray(153,194,.055-.02734,.055-.02723)
        mirrored_witness=witness(mirrored_line,reflect(h),reflect(rh),reflect(rl),"lower")
        self.assertIn(186,[p["index"] for p in mirrored_witness])
        self.assertTrue(gate(mirrored_line,mirrored_witness,"lower",mirrored,194,198))
        with patch.object(evaluation,"_triangle_outer_extreme_crossed",return_value=False):
            baseline=self._identity(engine.analyze_geometry(h,l,198,f,_freshness_predicate),f)
        winner=self._identity(engine.analyze_geometry(h,l,198,f,_freshness_predicate),f)
        print("ALCH_OWNER_FALSE_POSITIVE_TRACE",json.dumps(dict(
            baseline=baseline,native=winner,
            upper_excess=outside_percent(hp["price"],line_value(upper,186),"upper"),
            lower_excess=outside_percent(lp["price"],line_value(lower,165),"lower")),
            default=str,sort_keys=True))
        self.assertTrue(winner is None or not winner["detected"],
                        "Owner rejected this frozen formation; inspect any remaining native signal")


    def test_owner_triangle_prefix_vana_arc(self):
        # Original owner-reviewed editor windows, no future pivots.
        # VANA source-original:67d6d661b2a1695d55c52a28
        # bars SHA a7f07d617f87aa95be72c2a12d0110a4170d7f78bdb48c56ffb0217010949ed6
        vana=self._frame(
            "eJxtVLtuE1EQHe/bj/VDDnFiQBAlQtQ0NHwAEgUNBR/FD1BTQE/BN9BSBpBAIJOHE9uxYzsJaDj33Nn1IrHFHt3HzNxz5tzbulWXldbFfUfq/qlcEDOZE916BgzlTANgTZYac/9aE/w7iBtwPLc8fzTEP5AZ41uy0BbjJ1oD9oA9YCw3luec+wV1PE40Ii6s7pr7YqynVleY/5pYk7HmHN9wHOJ8Li7BPh//2/L5+TryxpX4GBjbesy4pTY4vjI9rlh3KCMdct7rExn/OsYJx8em22nJM63wKPLmMtWu8XT7tuVEtzn+aXVnzFdD3ZD7fR8S60OAPiRWPyYuud5F3rzCI0R8RCzqTTmOTMfU9MmA7hwN5O2w3pj5xNYT8AutT3Wbr1XqCHh3mPea+9y5gkp+kbd6gP++fNU9YBv6dDh/Sh4t1IuNp+/LBfM7vQo/+D7P6SPXPxe3hbg+5wufzU2fwheX5NsEJsY7qfgiKnmMiIH8oi7uHE364iP1HMgPvcv1gu+mbz3zT/Qfvwj86Pbdl288tyC/VHR0/uiaDiHjFqzr6uem1z3W9eM+4neBT+WdPgc+kvf6DPhSXuk+8LF80CfU9zX55WW9Q/K+I1+oVxP1m+R1qA/E32vfh2Oed4C4HfrpjPEd+KZtfDPq6u+P07fB+m/0BfOOyaMNXkmFVwgU9u2c2EZ/2+yD71cT+bwvvU/rqOPH/r7GWPd9uqSvOujHba6PqMeunbd4b8Ky/yt7N2bmt7Xdd183NV0z83tUvoNL1smsz+5+FPe4Zn5KZXNvAvQ74fyEfBPzQWbvg+Obs+5Yt7g+pf4B3qWQ80vma2Hexe3gPe2Lfx8jO7fXYfMeNMT7PjBdYjuf93XBf834HPv8u7D659yt0n/zkpfjP5Tv9N2efLb3aMR8B/JJHzL/Efb9BbJNjZI=",
            "c247bdda6112d9c91e6fe832991ffa713ade5b178695b5ea1376309ea76ca688",1795917600000,10000)
        # ARC source-original:1d32d8371980d042b7fdc746
        # bars SHA 6f091c3eea36f176b4a88af137b41811a1c8f65a63139cbd736f92989d5337cd
        arc=self._frame(
            "eJxVVMtuE1EM9bwyj7waWiqKKEKs+A+EYMVv8Qd8A1vEggW/wAqJFU8JIhFKIU0ymYRJudjHZ1LIItYd28f28eNZlUkd+mK/ixDrfyxnwV6JLEOpMpV1yFWWKnvQb2BXqp/pT2QajlRek58hVTmQVRjAbxcilZHaJSpz2UIfSQP8U/kSjvH+jXek+oz6BPk08E9Ub36Zxs2A2+IdM5++/IJdoXrHv4R/j3ix+ifwrxGnp36e14ZxHSfXd46432nX8bIjHy3qjuQP3hX5qdS//C/fDXncIR/R+B7P/TseLL+c9STgc8U6W+TdU/wBec7x3XnoyzwMWb/5Xdd+TYBbI85E+zAmjqAfS9hH5G2ofa6Q55Q8L2CXkr9E6yhhP8f3Yl/fivVsEMf6nCNuQz/HL/Y4S9bh9um+/g34Hih+RLs+6pyzTrcX7WvMujPm5bzXwD8gD6L1ZuTZ66mZ9wJxCs6N7OdnyzpaxMnIf9cni19ArhF/qPn5XFwQ1/sxUvyR+H7ErNPiPZBX4cY/eeXyIdyUq30R9qXHPC1uj/PT9aHbr4L5RZxD52PLvvqedXOR0t72tOI8VYhzDvyEc2/9jvG+hLS4LtfM5wfyfikPwxOVj+V5eKTynrwJdzEXL4BbyGfgHsrTcF9sn1+j7kr3x/S35Cv2+0hmqDuRd8At5T14K5RXgX4Kv4n6HcN/xn0+Qz2xvOU+z+EX6XeLO1Z+h/ju83pHPoXbxC04PxWkz3+psmKfnN+GdjPgjxX/AO9z5NVXnnxvfT9itTskf1aH3bsR+G94Z7bAsbk0eSIfwynnowTeCnNuc1OAjwXeqfLh99H7YvqUfU2Yp8/tDu8++3x1B2vuR8t9+gZ9xPvRzVvCO1twX+1u+b1tyYfPTco56+5gto/XcH7s7v0F06SOPg==",
            "1a8f5c8aa1426ea9706162e7d84eff468791b6b73fd6a3b06405a0522f536c92",1796003100000)
        from geometry import engine
        from geometry.candidate import build_candidate_lines
        from geometry.filter import filter_candidates
        from geometry.triangle_boundaries import build_triangle_only_lines, local_alternation_pivots
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        # Owner placed VANA at bar 121 with bar 120's high; actual
        # confirmed high is 120, not a synthetic anchor at 121.
        self.assertEqual(float(vana["high"].iloc[120]),.5433)
        self.assertEqual(float(vana["high"].iloc[121]),.5407)
        for symbol,f,target,decisions in (
                ("VANA",vana,(120,182,125,187),(189,190,194,198)),
                ("ARC",arc,(133,194,136,187),(196,197,198))):
            a,b,c,d=target
            for k in decisions:
                p=f.iloc[:k+1].copy()
                h,l=find_pivots(p.copy())
                qh,ql=local_alternation_pivots(p,k)
                u,v=filter_candidates(build_candidate_lines(h)),filter_candidates(build_candidate_lines(l))
                tu,tv=build_triangle_only_lines(h,l,u,v,k,p)
                def pick(pool,i,j):
                    return next((x for x in pool if (x["anchor_index"],x["second_index"])==(i,j)),None)
                upper=pick(u+tu,a,b)
                lower=pick(v+tv,c,d)
                direct=None
                if upper is not None and lower is not None:
                    # Use candidate-local structural context only for
                    # this direct comparison, not for native selection.
                    direct=engine.evaluate_candidate_pair(upper,lower,highs=qh,lows=ql,current_index=k,candles=p)
                # Observe the real selection path without changing any verdict.
                from unittest.mock import patch
                eval_pair,rank=engine.evaluate_candidate_pair,engine.rank_geometry
                preserve=engine._preserve_corrective_episode
                prefer=engine.prefer_recovered_wedge_hulls
                native_trace=[]
                def line_ids(upper,lower):
                    return tuple(line.get(key) for line in (upper,lower)
                                 for key in ("anchor_index","second_index"))
                def target_geometry(g):
                    return g is not None and line_ids(g.upper_line,g.lower_line)==target
                def traced_eval(upper,lower,*args,**kwargs):
                    result=eval_pair(upper,lower,*args,**kwargs)
                    if line_ids(upper["line"],lower["line"])==target:
                        pm=getattr(result,"pair_metrics",{}) or {}
                        native_trace.append(dict(stage="evaluation",
                            identity=self._identity(result,p),
                            outer_extreme_crossed=pm.get("triangle_outer_extreme_crossed"),
                            boundary=engine._is_boundary_structurally_valid(result) if result is not None else None,
                            actual_highs=[x["index"] for x in kwargs["highs"]],
                            actual_lows=[x["index"] for x in kwargs["lows"]]))
                    return result
                def traced_rank(g):
                    score=rank(g)
                    if target_geometry(g):
                        native_trace.append(dict(stage="rank",score=score))
                    return score
                def capture(stage,pool):
                    for candidate in pool:
                        if target_geometry(candidate["geometry"]):
                            native_trace.append(dict(stage=stage,
                                **{key:candidate.get(key) for key in
                                   ("mode_priority","strict_wick_exception","body_breaches","score","fresh")}))
                def traced_preserve(pool,*args,**kwargs):
                    capture("fresh_pool",pool)
                    result=preserve(pool,*args,**kwargs)
                    capture("after_episode",result)
                    return result
                def traced_prefer(pool,*args,**kwargs):
                    result=prefer(pool,*args,**kwargs)
                    capture("final_pool",result)
                    return result
                with patch.object(engine,"evaluate_candidate_pair",traced_eval), \
                     patch.object(engine,"rank_geometry",traced_rank), \
                     patch.object(engine,"_preserve_corrective_episode",traced_preserve), \
                     patch.object(engine,"prefer_recovered_wedge_hulls",traced_prefer):
                    winner=engine.analyze_geometry(h,l,k,p,_freshness_predicate)
                if (symbol == "VANA" and k >= 190) or (symbol == "ARC" and k >= 197):
                    self.assertIsNotNone(winner, (symbol, k))
                    self.assertEqual(line_ids(winner.upper_line,winner.lower_line),target,(symbol,k))
                    self.assertEqual(winner.pair_metrics["anchor_sequence"]["family"],"triangle")
                print("OWNER_TRIANGLE_NATIVE_TRACE",json.dumps(dict(
                    symbol=symbol,decision=k,target=target,trace=native_trace),
                    default=str,sort_keys=True))
                print("OWNER_TRIANGLE_PREFIX",json.dumps(dict(
                    symbol=symbol,decision=k,target=target,
                    native=self._identity(winner,p),direct=self._identity(direct,p),
                    direct_boundary=engine._is_boundary_structurally_valid(direct) if direct is not None else None,
                    upper_generated=upper is not None,lower_generated=lower is not None,
                    upper_support=[x["index"] for x in upper["points"]] if upper is not None else [],
                    lower_support=[x["index"] for x in lower["points"]] if lower is not None else [],
                    upper_wicks=evaluate_strict_wedge_wicks(upper["line"],p,"upper",max(b,d),k) if upper is not None and k>=max(b,d) else None,
                    lower_wicks=evaluate_strict_wedge_wicks(lower["line"],p,"lower",max(b,d),k) if lower is not None and k>=max(b,d) else None,
                    global_pivots=dict(high=[x["index"] for x in h],low=[x["index"] for x in l]),
                    local_pivots=dict(high=[x["index"] for x in qh],low=[x["index"] for x in ql])),
                    default=str,sort_keys=True))


class StrictWickRoundoffTest(unittest.TestCase):
    def test_strict_wick_roundoff_boundary_and_closed_end(self):
        import math
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks

        line = {"anchor_index": 1, "slope": 0.125, "intercept": 1.0}
        projected = 1.125
        unit = math.ulp(projected)
        # At index 1 the original bound is exactly 12.5 ULP:
        # 4 * (ulp(.125) + ulp(1) + ulp(actual) + ulp(1.125)).
        for side, sign in (("upper", 1), ("lower", -1)):
            for offset, expected in ((12, []), (13, [1])):
                with self.subTest(side=side, offset=offset):
                    price = projected + sign * offset * unit
                    frame = pd.DataFrame({
                        "high": [1.0, price, 100.0],
                        "low": [1.0, price, 0.001],
                    })
                    self.assertEqual(evaluate_strict_wedge_wicks(
                        line, frame, side, 1, 2), expected)
                    self.assertIsNone(evaluate_strict_wedge_wicks(
                        line, frame, side, 1, 0))
            for invalid in (0.0, -1.0, float("nan"), float("inf")):
                frame = pd.DataFrame({"high": [1.0, invalid], "low": [1.0, invalid]})
                self.assertIsNone(evaluate_strict_wedge_wicks(
                    line, frame, side, 1, 1))
            for invalid in (None, float("nan"), float("inf")):
                for key in ("slope", "intercept"):
                    self.assertIsNone(evaluate_strict_wedge_wicks(
                        {**line, key: invalid}, frame, side, 1, 1))



class BodyZoneBatchParityTest(unittest.TestCase):
    def test_exact_tolerance_zone_and_scalar_fallback(self):
        import math
        from unittest.mock import patch
        from geometry import envelope_metrics as em

        upper = lower = {"slope": 0.0, "intercept": 1.0}
        above = math.nextafter(1.125, math.inf)
        below = math.nextafter(0.875, -math.inf)
        values = [2.0, 1.125, above, below, 0.875, below, above]
        expected = {
            "start_index": 0, "end_index": 6, "midpoint_index": 3,
            "atr_multiplier": 0.125, "strict_zone_ratio": 0.5,
            "upper_body_breach_indices": [2, 6],
            "lower_body_breach_early_indices": [3],
            "lower_body_breach_late_indices": [5],
        }
        for dtype in ("float64", object):
            with self.subTest(dtype=dtype):
                frame = pd.DataFrame({
                    "open": pd.Series(values, dtype=dtype),
                    "close": pd.Series([2.0, 1.125, 1.0, 1.0, 0.875,
                                        below, above], dtype=dtype),
                })
                frame.__dict__["_scanner_atr_cache"] = {
                    "_scanner_atr_period_14": pd.Series([math.nan] + [1.0]*6)
                }
                with patch.object(em, "line_value", wraps=em.line_value) as scalar:
                    actual = em.evaluate_body_zone_breaches(
                        upper, lower, frame, 0, 6, atr_multiplier=0.125,
                        strict_zone_ratio=0.5)
                self.assertEqual(expected, actual)
                if dtype == "float64":
                    scalar.assert_not_called()
                else:
                    self.assertGreater(scalar.call_count, 0)

        # Python max/min with a NaN first operand differs from the reversed
        # order. The non-finite OHLC case must keep the original scalar path.
        frame = pd.DataFrame({"open": [math.nan, 2.0], "close": [2.0, math.nan]})
        frame.__dict__["_scanner_atr_cache"] = {
            "_scanner_atr_period_14": pd.Series([0.0, 0.0])
        }
        result = em.evaluate_body_zone_breaches(upper, lower, frame, 0, 1)
        self.assertEqual(result["upper_body_breach_indices"], [1])
        self.assertEqual(result["lower_body_breach_early_indices"], [])
        self.assertEqual(result["lower_body_breach_late_indices"], [])

class ContainmentPerformanceDiagnosticTest(unittest.TestCase):
    """Temporary same-run before/after proof on frozen archived windows."""

    def test_profile_closed_geometry_on_existing_archives(self):
        import math
        import time
        from contextlib import ExitStack
        from unittest.mock import patch
        from geometry import engine, evaluation, envelope_metrics, pair_metrics, wedge_boundaries
        from geometry.envelope_metrics import line_value
        from statistics import median

        import numpy as np
        fast_hits = [0]
        baseline = envelope_metrics.evaluate_candle_containment

        def variant(
            upper_line,
            lower_line,
            candles,
            start_index,
            current_index,
            tolerance_percent=0.15
        ):
            """
            ????????? ???????? ????? ???????????? envelope ?????.
        
            Pivot envelope ? candle containment ????????
            ???????????? ?????????.
        
            ??????? ???????:
                high ?? ?????? ??????????? ?????????? ???? upper_line.
        
            ?????? ???????:
                low ?? ?????? ??????????? ?????????? ???? lower_line.
            """
        
            if (
                candles is None
                or upper_line is None
                or lower_line is None
                or start_index is None
                or current_index is None
            ):
                return None
        
            try:
                candle_count = len(candles)
            except Exception:
                return None
        
            if candle_count <= 0:
                return None
        
            start = max(
                0,
                int(start_index)
            )
        
            end = min(
                int(current_index),
                candle_count - 1
            )
        
            if end < start:
                return None
        
            try:
                high_values = candles["high"].to_numpy(copy=False)
                low_values = candles["low"].to_numpy(copy=False)
            except Exception:
                return None
        
            evaluated_indices = []
        
            upper_outside_indices = []
            lower_outside_indices = []
        
            upper_outside_values = []
            lower_outside_values = []
        
            fully_below_lower_indices = []
            fully_above_upper_indices = []
        
            coeff = (upper_line.get("slope"), upper_line.get("intercept"),
                     lower_line.get("slope"), lower_line.get("intercept")) if (
                         type(upper_line) is dict and type(lower_line) is dict) else ()
            fallback = lambda: baseline(upper_line, lower_line, candles,
                                        start_index, current_index, tolerance_percent)
            if not (len(coeff) == 4 and all((type(v) in (float, np.float64)
                         or (type(v) is int and v.bit_length() <= 53))
                        and math.isfinite(v) for v in coeff)
                    and type(tolerance_percent) is float
                    and math.isfinite(tolerance_percent)
                    and all(type(v) is np.ndarray and v.dtype == np.dtype("float64")
                            and v.ndim == 1 and len(v) > end
                            for v in (high_values, low_values))):
                return fallback()
            h, l = high_values[start:end + 1], low_values[start:end + 1]
            if not (np.isfinite(h).all() and np.isfinite(l).all()):
                return fallback()
            ix = np.arange(start, end + 1, dtype=np.float64)
            us, ui, ls, li = map(float, coeff)
            with np.errstate(all="ignore"):
                u = us * ix + ui
                lower = ls * ix + li
                if not (np.isfinite(u).all() and np.isfinite(lower).all()
                        and (u != 0).all() and (lower != 0).all()):
                    return fallback()
                upper_pct = (h - u) / np.abs(u) * 100.0
                lower_pct = (lower - l) / np.abs(lower) * 100.0
                below_pct = (lower - h) / np.abs(lower) * 100.0
                above_pct = (l - u) / np.abs(u) * 100.0
            fast_hits[0] += 1
            evaluated_indices = list(range(start, end + 1))
            um, lm = upper_pct > tolerance_percent, lower_pct > tolerance_percent
            upper_outside_indices = (np.flatnonzero(um) + start).tolist()
            lower_outside_indices = (np.flatnonzero(lm) + start).tolist()
            upper_outside_values = upper_pct[um].tolist()
            lower_outside_values = lower_pct[lm].tolist()
            fully_below_lower_indices = (np.flatnonzero(below_pct > tolerance_percent) + start).tolist()
            fully_above_upper_indices = (np.flatnonzero(above_pct > tolerance_percent) + start).tolist()
        
            evaluated_count = len(
                evaluated_indices
            )
        
            outside_union = sorted(
                set(
                    upper_outside_indices
                    +
                    lower_outside_indices
                )
            )
        
            severe_union = sorted(
                set(
                    fully_below_lower_indices
                    +
                    fully_above_upper_indices
                )
            )
        
            midpoint = start + ((end - start) // 2)
        
            upper_early_indices = [
                index
                for index in upper_outside_indices
                if index <= midpoint
            ]
        
            lower_early_indices = [
                index
                for index in lower_outside_indices
                if index <= midpoint
            ]
        
            upper_late_indices = [
                index
                for index in upper_outside_indices
                if index > midpoint
            ]
        
            lower_late_indices = [
                index
                for index in lower_outside_indices
                if index > midpoint
            ]
        
            def _max_consecutive_run(indices):
                if not indices:
                    return 0
        
                ordered = sorted(set(indices))
                best = 1
                current = 1
        
                for previous, current_index in zip(
                    ordered,
                    ordered[1:]
                ):
                    if current_index == previous + 1:
                        current += 1
                        best = max(best, current)
                    else:
                        current = 1
        
                return best
        
            return {
                "tolerance_percent":
                    tolerance_percent,
        
                "evaluated_count":
                    evaluated_count,
        
                "outside_count":
                    len(outside_union),
        
                "outside_ratio":
                    (
                        len(outside_union)
                        / evaluated_count
                        if evaluated_count
                        else 0.0
                    ),
        
                "outside_indices":
                    outside_union,
        
                "upper_outside_count":
                    len(upper_outside_indices),
        
                "upper_outside_indices":
                    upper_outside_indices,
        
                "upper_max_outside_percent":
                    (
                        max(upper_outside_values)
                        if upper_outside_values
                        else 0.0
                    ),
        
                "lower_outside_count":
                    len(lower_outside_indices),
        
                "lower_outside_indices":
                    lower_outside_indices,
        
                "lower_max_outside_percent":
                    (
                        max(lower_outside_values)
                        if lower_outside_values
                        else 0.0
                    ),
        
                "fully_below_lower_count":
                    len(fully_below_lower_indices),
        
                "fully_below_lower_indices":
                    fully_below_lower_indices,
        
                "fully_above_upper_count":
                    len(fully_above_upper_indices),
        
                "fully_above_upper_indices":
                    fully_above_upper_indices,
        
                "severe_outside_count":
                    len(severe_union),
        
                "severe_outside_indices":
                    severe_union,
        
                "severe_outside_ratio":
                    (
                        len(severe_union)
                        / evaluated_count
                        if evaluated_count
                        else 0.0
                    ),
        
                "midpoint_index":
                    midpoint,
        
                "upper_early_outside_count":
                    len(upper_early_indices),
        
                "lower_early_outside_count":
                    len(lower_early_indices),
        
                "upper_early_max_run":
                    _max_consecutive_run(
                        upper_early_indices
                    ),
        
                "lower_early_max_run":
                    _max_consecutive_run(
                        lower_early_indices
                    ),
        
                "upper_late_max_run":
                    _max_consecutive_run(
                        upper_late_indices
                    ),
        
                "lower_late_max_run":
                    _max_consecutive_run(
                        lower_late_indices
                    )
            }

        optimized = variant
        modules = tuple(m for m in (envelope_metrics, engine, evaluation, pair_metrics, wedge_boundaries)
                        if getattr(m, "evaluate_candle_containment", None) is baseline)
        self.assertIn(envelope_metrics, modules)
        cases = json.loads(FORMATION_FIT_FIXTURE.read_text(encoding="utf-8"))["cases"]
        bonk = json.loads(BONK_FIXTURE.read_text(encoding="utf-8"))
        frames = [("BONK", pd.DataFrame(bonk["candles"], columns=bonk["columns"]))]
        for name in ("PONS", "AZTEC", "HIMS"):
            frames.append((name, pd.DataFrame(
                cases[name]["candles"],
                columns=["time", "open", "high", "low", "close", "volume"],
            )))

        def execute(frame, fn, trace=None):
            data = frame.copy()
            highs, lows = find_pivots(data.copy())
            def checked(*args, **kwargs):
                answer = fn(*args, **kwargs)
                trace.append(answer)
                return answer
            with ExitStack() as stack:
                for module in modules:
                    stack.enter_context(patch.object(
                        module, "evaluate_candle_containment",
                        checked if trace is not None else fn))
                t0 = time.perf_counter()
                result = analyze_geometry(highs, lows, len(data) - 1, data,
                                          _freshness_predicate)
                elapsed = time.perf_counter() - t0
            return elapsed, json.dumps(None if result is None else result.to_dict(),
                                       default=str, sort_keys=True)

        for name, frame in frames:
            before_trace, after_trace = [], []
            hit_start = fast_hits[0]
            _, expected = execute(frame, baseline, before_trace)
            _, actual = execute(frame, optimized, after_trace)
            self.assertEqual(expected, actual, name)
            self.assertEqual(before_trace, after_trace, name)
            self.assertTrue(before_trace, name)
            self.assertGreater(fast_hits[0], hit_start, name)
            times = {"before": [], "after": []}
            for repeat in range(3):
                order = (("before", baseline), ("after", optimized))
                if repeat % 2:
                    order = tuple(reversed(order))
                for label, fn in order:
                    elapsed, outcome = execute(frame, fn)
                    self.assertEqual(expected, outcome, name)
                    times[label].append(elapsed)
            print("CONTAINMENT_VARIANT", name, "containment_calls", len(before_trace),
                  "before", times["before"], "after", times["after"],
                  "median_speedup", median(times["before"])/median(times["after"]),
                  "fast_calls", fast_hits[0] - hit_start,
                  "complete_model_and_call_trace_equal", True, flush=True)

        # Direct exact boundary and fallback controls, including zero and
        # negative projected rays and non-finite candles.
        for value in (0., -1., 1., 1.125, math.nan, math.inf,
                      math.nextafter(1.125, 0.), math.nextafter(1.125, 2.)):
            for dtype in ("float64", object):
                frame = pd.DataFrame({"high": pd.Series([1., value, 2., .5], dtype=dtype),
                                      "low": pd.Series([.5, value, 1., .25], dtype=dtype)})
                for intercept in (0., 1., -1., math.inf, None):
                    upper = {"slope": .125, "intercept": intercept}
                    lower = {"slope": 0., "intercept": .5}
                    for start, end in ((0, 3), (1, 2), (-1, 10), (3, 2)):
                        for tolerance in (0., .15, 12.5):
                            args = (upper, lower, frame, start, end, tolerance)
                            self.assertEqual(baseline(*args), variant(*args))
        print("CONTAINMENT_EDGE_PARITY", True, flush=True)

if __name__ == "__main__":
    unittest.main()
