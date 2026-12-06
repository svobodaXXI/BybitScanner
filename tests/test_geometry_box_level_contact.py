"""Historical source contacts and synthetic mirror controls, not trade tests."""
import json
import unittest
from copy import deepcopy
from pathlib import Path

from geometry.double_extremum import (
    detect_confirmed_double_extremum, observe_box_level_double_extremum,
)

FIXTURES = Path(__file__).parent / "fixtures" / "geometry_gold"
STEP = 300_000


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8-sig"))


def host(payload, levels):
    # Caller-supplied historical reference identity, NOT a durable Robot record.
    return dict(pattern="IKIGAI_BOX", environment="PAPER", execution_authorized=False,
                identity=dict(venue="bybit", market="linear", symbol=payload["symbol"],
                              timeframe="5", direction=payload["direction"],
                              a_time_ms=payload["anchor_a_time_ms"],
                              b_time_ms=payload["anchor_b_time_ms"]),
                decision_time_ms=payload["decision_time_ms"],
                fibonacci=dict(zip(("f1", "f1618", "f2618"), levels)))


def observe(snapshot, bars, now=None):
    return observe_box_level_double_extremum(
        snapshot, snapshot["identity"]["symbol"], "5", bars,
        now_ms=bars[-1]["time"] + STEP if now is None else now,
    )


class BoxLevelContactTests(unittest.TestCase):
    def test_real_rplus_before_neckline_and_target(self):
        p = load("RPLUSDT_5m_historical_first_impulse_20260923.json")
        h = host(p, ("2.004", "2.01945", "2.04445"))
        bars = p["candles"]
        self.assertIsNone(observe(h, bars[:187]))
        e = observe(h, bars[:188])
        self.assertIsNotNone(e)
        self.assertEqual(e["level"], "F1.618")
        self.assertEqual(e["pivot_open_times_ms"], [bars[i]["time"] for i in (181, 186)])
        self.assertEqual(e["pivot_prices"], ["2.031", "2.027"])
        self.assertEqual(e["neckline"], "2.007")
        self.assertEqual(e["confirmed_at_ms"], bars[188]["time"])
        self.assertFalse(e["f1_touched_after_decision"])
        self.assertFalse(e["neckline_confirmed"])
        self.assertFalse(e["source_complete"])
        self.assertFalse(e["trading_authorized"])
        self.assertIsNone(observe(h, bars[:189]))
        legacy = detect_confirmed_double_extremum(bars[:189])
        self.assertEqual((legacy.first_pivot_index, legacy.second_pivot_index,
                          legacy.confirmed_index), (181, 186, 188))
        self.assertLess(float(bars[188]["low"]), 2.004)

    def test_real_cpu_is_not_a_level_contact(self):
        p = load("CPUSDT_5m_historical_first_impulse_20260923.json")
        h = host(p, ("0.01383", "0.01368786", "0.01345786"))
        self.assertTrue(all(observe(h, p["candles"][:end]) is None
                            for end in range(182, 201)))

    def test_source_time_and_host_mismatch(self):
        p = load("RPLUSDT_5m_historical_first_impulse_20260923.json")
        h = host(p, ("2.004", "2.01945", "2.04445"))
        bars = p["candles"][:188]
        close = bars[-1]["time"] + STEP
        self.assertIsNone(observe(h, bars, close - 1))
        self.assertIsNone(observe(h, bars, close + 2 * STEP))
        self.assertIsNone(observe(h, bars[:185] + bars[186:]))
        self.assertIsNone(observe(h, bars[:-1] + [dict(bars[-1], high="0")]))
        self.assertIsNone(observe(h, bars, close - STEP))
        self.assertIsNone(observe_box_level_double_extremum(
            h, "OTHERUSDT", "5", bars, now_ms=close))
        changed = deepcopy(h)
        changed["identity"]["b_time_ms"] = bars[181]["time"]
        changed["decision_time_ms"] = bars[182]["time"]
        self.assertIsNone(observe(changed, bars))
        self.assertEqual(observe(h, bars), observe(h, deepcopy(bars)))

    def test_synthetic_long_f2618_and_ambiguous_level(self):
        start = 3_000_000
        # Synthetic OHLC; A=110, B=100, F2.618=83.82.
        rows = [(109,110,108,109),(101,102,100,101),(87,88,85,86),
                (84.5,85,83.8,84.6),(85,87,84.5,86),(86,90,85,89),
                (89,89,85,85.5),(85,86,83.81,84.5),(84.6,87,84,86)]
        bars = [dict(time=start+i*STEP, **dict(zip(("open","high","low","close"),
                         map(str,row)))) for i,row in enumerate(rows)]
        h = host(dict(symbol="TESTUSDT", direction="LONG",
                      anchor_a_time_ms=start, anchor_b_time_ms=start+STEP,
                      decision_time_ms=start+2*STEP), ("100","93.82","83.82"))
        e = observe(h, bars)
        self.assertIsNotNone(e)
        self.assertEqual(e["level"], "F2.618")
        self.assertEqual(e["pivot_open_times_ms"], [bars[i]["time"] for i in (3,7)])
        self.assertFalse(e["trading_authorized"])
        ambiguous = deepcopy(bars)
        ambiguous[3]["high"] = ambiguous[7]["high"] = "94"
        self.assertIsNone(observe(h, ambiguous))


if __name__ == "__main__":
    unittest.main()
