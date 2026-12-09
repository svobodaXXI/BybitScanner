"""Historical visual references: actual Bybit candles, reconstructed rays only.

Source: owner ArcGold_20261204_011052.json, SHA256
4ef38269539a9778582c20770793db40b7ea3e8e246823bcc087464e8070ec7d.
See #647 comment 7393935819. Freeze indices below are explicit counterfactual
test inputs; screenshots cannot attest native candidate or ray availability.
No trading, receipt, admission, or PAPER effectiveness claim.
"""
import hashlib
import unittest

import pandas as pd
from geometry.naked_breakout_return import observe_external_wedge_arc
from geometry.reversal_patterns import is_smooth_arc

HOME = (
    "8557,8566,8548,8552;8552,8554,8438,8538;8538,8542,8530,8541;"
    "8541,8541,8515,8518;8518,8518,8476,8498;8498,8504,8490,8502;"
    "8502,8521,8498,8512;8512,8535,8511,8535;8535,8538,8524,8532;"
    "8532,8579,8527,8569;8569,8570,8544,8544;8544,8557,8534,8538;"
    "8538,8554,8534,8539;8539,8539,8519,8519;8519,8522,8501,8503;"
    "8503,8507,8495,8495;8495,8495,8466,8472;8472,8492,8466,8478;"
    "8478,8483,8432,8460;8460,8472,8449,8461;8461,8467,8444,8459;"
    "8459,8474,8444,8472;8472,8476,8462,8467;8467,8467,8431,8440;"
    "8440,8446,8436,8437;8437,8440,8305,8374;8374,8382,8347,8376;"
    "8376,8391,8364,8376;8376,8378,8349,8359;8359,8408,8348,8399;"
    "8399,8404,8363,8375;8375,8376,8362,8362;8362,8392,8362,8391;"
    "8391,8419,8386,8413;8413,8527,8413,8522;8522,8547,8519,8533;"
    "8533,8633,8526,8619;8619,8623,8586,8612;8612,8622,8594,8621;"
    "8621,8621,8594,8610;8610,8656,8608,8620;8620,8620,8587,8593;"
    "8593,8593,8540,8552;8552,8553,8481,8486;8486,8511,8485,8501;"
    "8501,8501,8461,8475;8475,8487,8467,8482;8482,8492,8448,8459;"
    "8459,8460,8443,8447;8447,8448,8423,8434;8434,8443,8432,8442;"
    "8442,8442,8424,8438;8438,8438,8424,8433;8433,8441,8431,8434;"
    "8434,8460,8433,8446;8446,8448,8429,8429;8429,8443,8425,8434;"
    "8434,8440,8426,8432;8432,8464,8431,8454;8454,8477,8442,8444;"
    "8444,8460,8433,8438;8438,8451,8435,8451;8451,8451,8430,8444;"
    "8444,8450,8420,8420;8420,8422,8406,8417;8417,8418,8412,8415;"
    "8415,8442,8414,8434;8434,8434,8422,8430;8430,8430,8412,8416;"
    "8416,8416,8386,8400;8400,8400,8375,8378;8378,8384,8368,8380;"
    "8380,8384,8374,8377;8377,8381,8363,8372;8372,8376,8344,8360;"
    "8360,8360,8274,8311;8311,8311,8266,8282;8282,8331,8282,8320;"
    "8320,8343,8313,8335;8335,8380,8332,8361;8361,8361,8344,8344;"
    "8344,8348,8338,8345;8345,8364,8345,8360;8360,8376,8350,8350;"
    "8350,8354,8342,8342;8342,8348,8331,8334;8334,8345,8323,8333;"
    "8333,8346,8326,8341;8341,8341,8321,8330;8330,8351,8320,8339;"
    "8339,8342,8318,8328;8328,8332,8303,8303;8303,8316,8303,8311;"
    "8311,8311,8298,8306;8306,8310,8289,8289;8289,8294,8282,8282;"
    "8282,8302,8281,8292;8292,8319,8281,8307;8307,8307,8272,8272;"
    "8272,8283,8272,8279;8279,8292,8279,8282;8282,8291,8277,8288;"
    "8288,8330,8288,8328;8328,8328,8300,8313;8313,8323,8302,8302;"
    "8302,8308,8298,8298;8298,8301,8269,8273;8273,8295,8259,8270;"
    "8270,8270,8212,8223;8223,8224,8188,8203;8203,8210,8187,8188;"
    "8188,8230,8180,8216;8216,8265,8203,8260;8260,8305,8254,8291;"
    "8291,8291,8267,8267;8267,8294,8267,8288;8288,8290,8276,8276;"
    "8276,8283,8256,8260;8260,8302,8251,8287;8287,8289,8262,8262;"
    "8262,8265,8258,8263;8263,8264,8258,8258;8258,8259,8242,8254;"
    "8254,8382,8254,8375;8375,8383,8340,8340;8340,8352,8335,8342;"
    "8342,8351,8332,8349;8349,8419,8345,8391;8391,8409,8378,8380;"
    "8380,8398,8376,8397;8397,8473,8391,8470;8470,8631,8443,8624;"
    "8624,8802,8624,8786"
)
NBIS = (
    "18938,18949,18907,18907;18907,18916,18874,18888;18888,18930,18888,18895;"
    "18895,19004,18880,18978;18978,18982,18945,18952;18952,18954,18887,18920;"
    "18920,18951,18893,18911;18911,18958,18890,18947;18947,19056,18675,18803;"
    "18803,19464,18771,19259;19259,19576,19091,19355;19355,19509,18993,19023;"
    "19023,19050,18765,18979;18979,19042,18865,18949;18949,19206,18919,19141;"
    "19141,19367,19112,19176;19176,19380,19161,19373;19373,19445,19173,19182;"
    "19182,19432,19162,19407;19407,19464,19270,19406;19406,19517,19230,19246;"
    "19246,19273,19099,19181;19181,19188,19051,19108;19108,19178,19076,19176;"
    "19176,19289,19153,19271;19271,19317,19214,19317;19317,19317,19104,19111;"
    "19111,19175,19088,19141;19141,19141,18949,18980;18980,19048,18947,18987"
)


def bars(raw, scale, start, step):
    result = []
    for i, record in enumerate(raw.split(";")):
        o, h, lo, c = [int(x) / scale for x in record.split(",")]
        result.append(dict(open_time_ms=start + i * step,
                           close_time_ms=start + (i + 1) * step,
                           open=o, high=h, low=lo, close=c, closed=True))
    return result


HOME_BARS = bars(HOME, 10**6, 1786467780000, 60_000)
NBIS_BARS = bars(NBIS, 100, 1786452300000, 300_000)
HOME_RAY = dict(source_id="visual-HOME-20260811", frozen_at_index=14,
                anchor_index=0, anchor_price=0.008501550863124723,
                slope_per_bar=-3.4892618343373176e-7)
NBIS_RAY = dict(source_id="visual-NBIS-20260811", frozen_at_index=8,
                anchor_index=0, anchor_price=189.68919392002758,
                slope_per_bar=0.019002233483228836)


class ExternalWedgeArcTests(unittest.TestCase):
    def home(self, i, data=HOME_BARS, ray=HOME_RAY):
        return observe_external_wedge_arc(data, boundary=ray, direction="LONG",
                                          as_of_index=i)

    def test_exact_source_and_legacy_shape_parity(self):
        self.assertEqual(hashlib.sha256(HOME.encode()).hexdigest(),
                         "d437192fe749aae39cc7e1b8b59deaaf0a704d02ddb2abbe161dd53ca99e6c5b")
        self.assertEqual(hashlib.sha256(NBIS.encode()).hexdigest(),
                         "968bf7c2cd45c685aa80f41657c6059eb4faaf1311f8f0e27ef618a65dc3dfa2")
        monotonic = pd.DataFrame({"low": [1., 2., 3., 4.]})
        self.assertTrue(is_smooth_arc(monotonic, 3))
        self.assertFalse(is_smooth_arc(monotonic, 3, require_decline=True))
        actual_turn = pd.DataFrame({"low": [4., 3., 3., 4.]})
        self.assertTrue(is_smooth_arc(actual_turn, 3, require_decline=True))

    def test_home_two_external_turns_before_return_without_distance_gate(self):
        for start, extreme, turn, ret, price in (
                (15, 25, 30, 34, .008305),
                (45, 111, 112, 130, .008180)):
            with self.subTest(start=start):
                self.assertEqual(self.home(start).phase, "EXCURSION")
                before = self.home(extreme)
                self.assertEqual((before.phase, before.extreme_index, before.turn_index),
                                 ("EXCURSION", extreme, None))
                observation = self.home(turn)
                self.assertEqual((observation.phase, observation.excursion_index,
                                  observation.extreme_index, observation.turn_index),
                                 ("TURN", start, extreme, turn))
                self.assertEqual(observation.extreme_price, price)
                self.assertEqual(observation.turn_close_time_ms,
                                 HOME_BARS[turn]["close_time_ms"])
                self.assertFalse(observation.strategy_confirmed)
                self.assertIsNone(observation.return_index)
                end = self.home(ret)
                self.assertEqual((end.phase, end.turn_index, end.return_index),
                                 ("EDGE_RETURN", turn, ret))
                self.assertIsNone(self.home(ret + 1))
        self.assertEqual(self.home(19).phase, "TURN")
        self.assertIsNone(self.home(25).turn_index)  # newer extreme resets evidence

    def test_nbis_upper_arc_and_distinct_excursions(self):
        def observe(i):
            return observe_external_wedge_arc(NBIS_BARS, boundary=NBIS_RAY,
                                              direction="SHORT", as_of_index=i)
        self.assertEqual((observe(12).phase, observe(12).excursion_index),
                         ("EDGE_RETURN", 9))
        self.assertIsNone(observe(13))
        before = observe(20)
        self.assertIsNone(before.turn_index)
        turn = observe(21)
        self.assertEqual((turn.phase, turn.excursion_index, turn.extreme_index,
                          turn.extreme_price, turn.turn_index),
                         ("TURN", 14, 20, 195.17, 21))
        self.assertFalse(turn.strategy_confirmed)
        self.assertEqual(observe(28).return_index, 28)
        self.assertIsNone(observe(29))

    def test_causal_prefix_frozen_ray_and_invalid_source(self):
        self.assertEqual(self.home(30), self.home(30, HOME_BARS[:31]))
        future = HOME_BARS[:31] + [{"closed": False}]
        self.assertEqual(self.home(30), self.home(30, future))
        self.assertIsNone(self.home(30, ray={**HOME_RAY, "frozen_at_index": 20}))
        for invalid in ({"closed": False}, {"open_time_ms": 1}, {"high": 0}):
            broken = [dict(x) for x in HOME_BARS]
            broken[25].update(invalid)
            self.assertIsNone(self.home(30, broken))
        for invalid in ({"source_id": ""}, {"anchor_index": 15},
                        {"anchor_price": float("nan")}, {"slope_per_bar": True}):
            self.assertIsNone(self.home(30, ray={**HOME_RAY, **invalid}))


if __name__ == "__main__":
    unittest.main()
