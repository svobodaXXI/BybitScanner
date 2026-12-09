"""Issue #420: frozen Box grid chart tests (no runtime / network)."""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import robot_position_chart as chart
from robot_position_chart import PositionChartError, render_position_chart
from tests.test_robot_position_card import _candles, _trade, _view, CANDLES_START_MS, FIVE_MIN_MS
from geometry.ikigai_box_chart import (
    fibonacci_visual_levels, TERMINAL_BAND_RGB, TERMINAL_BAND_ALPHA,
)


def box_snapshot(direction="LONG"):
    if direction == "LONG":
        f1, f1618, f2618 = "100", "80", "47.64"
        entries = ["85", "83", "81", "79"]
        take = "98"
    else:
        f1, f1618, f2618 = "100", "120", "152.36"
        entries = ["115", "117", "119", "121"]
        take = "102"
    return {
        "pattern": "IKIGAI_BOX",
        "identity": {"direction": direction},
        "fibonacci": {"f1": f1, "f1618": f1618, "f2618": f2618},
        "plan": {
            "frozen_f1": f1, "frozen_f1618": f1618,
            "limit_prices": entries, "take_price": take,
        },
    }


class FrozenBoxChartTests(unittest.TestCase):
    def test_frozen_levels_are_identical_after_reload(self):
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                snapshot = box_snapshot(direction)
                view = _view(pattern="IKIGAI_BOX", direction=direction,
                             signal_snapshot=snapshot, trade=_trade(pattern="IKIGAI_BOX"))
                actual = chart._frozen_box_levels(view)
                self.assertEqual(
                    actual,
                    tuple(zip(
                        map(Decimal, (snapshot["fibonacci"]["f1"],
                                      snapshot["fibonacci"]["f1618"],
                                      snapshot["fibonacci"]["f2618"], *snapshot["plan"]["limit_prices"])),
                        ("F1.0", "F1.618", "F2.618", "P1", "P2", "P3", "P4"),
                    )),
                )
                self.assertEqual(chart._frozen_box_levels(view), actual)

    def _levels(self, snapshot, direction):
        view = _view(pattern="IKIGAI_BOX", direction=direction, signal_snapshot=snapshot,
                     trade=_trade(pattern="IKIGAI_BOX"))
        return chart._frozen_box_levels(view)

    def test_real_tick_rounded_plans_with_p3_beyond_f1618_are_drawn(self):
        # Stored PAPER plans (APEXUSDT LONG, IMXUSDT SHORT): P3 sits beyond F1.618, P4 further.
        cases = {
            "LONG": ("0.2212", "0.2170594", "0.2103594", ["0.218", "0.2175", "0.217", "0.2165"], "0.2207"),
            "SHORT": ("0.1709", "0.1729394", "0.1762394", ["0.1725", "0.1728", "0.1731", "0.1734"], "0.1712"),
        }
        for direction, (f1, f1618, f2618, entries, take) in cases.items():
            with self.subTest(direction=direction):
                snapshot = {
                    "pattern": "IKIGAI_BOX", "identity": {"direction": direction},
                    "fibonacci": {"f1": f1, "f1618": f1618, "f2618": f2618},
                    "plan": {"frozen_f1": f1, "frozen_f1618": f1618,
                             "limit_prices": entries, "take_price": take},
                }
                self.assertEqual([label for _, label in self._levels(snapshot, direction)],
                                 ["F1.0", "F1.618", "F2.618", "P1", "P2", "P3", "P4"])

    def test_p4_not_beyond_f1618_or_wrong_direction_fails_closed(self):
        for direction in ("LONG", "SHORT"):
            with self.subTest(direction=direction):
                snapshot = box_snapshot(direction)
                snapshot["plan"]["limit_prices"][3] = snapshot["fibonacci"]["f1618"]
                with self.assertRaises(PositionChartError):
                    self._levels(snapshot, direction)
        with self.assertRaises(PositionChartError):
            self._levels(box_snapshot("LONG"), "SHORT")
        broken = box_snapshot("LONG")
        broken["identity"] = "LONG"
        with self.assertRaises(PositionChartError):
            self._levels(broken, "LONG")

    def test_open_box_draws_frozen_grid_and_entry_stop_take(self):
        view = _view(pattern="IKIGAI_BOX", signal_snapshot=box_snapshot(),
                     trade=_trade(pattern="IKIGAI_BOX"))
        labels = []
        def visible(ax, price, label, color, style):
            labels.append(label)
            return original_visible(ax, price, label, color, style)
        def remote(ax, price, label, color, limits, index):
            labels.append(label)
            return original_remote(ax, price, label, color, limits, index)
        original_visible = chart._draw_level
        original_remote = chart._draw_offscreen_level
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(chart, "_draw_level", side_effect=visible), \
                    patch.object(chart, "_draw_offscreen_level", side_effect=remote):
                render_position_chart(view, _candles(20), Path(directory) / "box.png")
        self.assertEqual(labels[:7], ["F1.0", "F1.618", "F2.618", "P1", "P2", "P3", "P4"])
        self.assertEqual(labels[-3:], ["Entry", "SL", "TP"])

    def test_shared_native_grid_for_open_and_closed_both_directions(self):
        from matplotlib.patches import Rectangle
        for direction, first in (("LONG", "110"), ("SHORT", "90")):
            for closed in (False, True):
                with self.subTest(direction=direction, closed=closed):
                    snapshot = box_snapshot(direction)
                    # Consistent exact A/B and recorded F-levels, with ordered plan.
                    levels = dict(fibonacci_visual_levels(float(first), 100))
                    snapshot["fibonacci"].update(
                        f1618=str(levels[1.618]), f2618=str(levels[2.618]))
                    snapshot["plan"].update(
                        frozen_f1618=str(levels[1.618]),
                        limit_prices=(["95", "94.5", "94", "93"] if direction == "LONG"
                                      else ["105", "105.5", "106", "107"]))
                    snapshot["anchors"] = {"a_price": first, "b_price": "100"}
                    snapshot["identity"].update(symbol="SAGAUSDT", timeframe="5",
                        a_time_ms=CANDLES_START_MS, b_time_ms=CANDLES_START_MS+FIVE_MIN_MS)
                    snapshot["decision_time_ms"] = CANDLES_START_MS+2*FIVE_MIN_MS
                    trade = _trade(pattern="IKIGAI_BOX", direction=direction,
                        entry_time_ms=CANDLES_START_MS+4*FIVE_MIN_MS,
                        average_entry=Decimal("95" if direction == "LONG" else "105"),
                        exit_time_ms=CANDLES_START_MS+16*FIVE_MIN_MS if closed else None,
                        exit_price=Decimal("100") if closed else None)
                    view = _view(pattern="IKIGAI_BOX", direction=direction,
                                 signal_snapshot=snapshot, trade=trade, is_open=not closed)
                    candles = _candles(20)
                    candles[["open", "high", "low", "close"]] *= 3900
                    with tempfile.TemporaryDirectory() as directory:
                        with patch.object(chart, "draw_fibonacci_grid", wraps=chart.draw_fibonacci_grid) as painter:
                            path = render_position_chart(view, candles, Path(directory)/"box.png")
                            self.assertTrue(path.exists())
                            painter.assert_called_once()
                            ax, native, start, end = painter.call_args.args
                            self.assertEqual(native, fibonacci_visual_levels(float(first),100))
                            self.assertEqual((start,end),(0,19))
                            bands = [p for p in ax.patches if isinstance(p, Rectangle)
                                     and p.get_zorder() == 0.5]
                            self.assertEqual(len(bands), len(native)-1)
                            for index, band in enumerate(bands):
                                rgb = TERMINAL_BAND_RGB[index % len(TERMINAL_BAND_RGB)]
                                self.assertEqual(band.get_facecolor(),
                                    (*[v/255 for v in rgb], TERMINAL_BAND_ALPHA))
                            self.assertIn("сохранённый план", ax.get_title())
                    if closed:
                        from dataclasses import replace
                        invalid_trade = _trade(pattern="IKIGAI_BOX", direction=direction,
                            entry_time_ms=trade.entry_time_ms,
                            exit_time_ms=trade.entry_time_ms-1, exit_price=Decimal("100"))
                        invalid = replace(view, trade=invalid_trade)
                        self.assertIsNone(chart._frozen_box_visual_grid(
                            invalid, chart._frozen_box_levels(invalid), candles["time"].to_numpy()))

    def test_missing_or_inconsistent_anchors_never_invent_native_grid(self):
        snapshot = box_snapshot()
        view = _view(pattern="IKIGAI_BOX", signal_snapshot=snapshot,
                     trade=_trade(pattern="IKIGAI_BOX"))
        times = _candles(20)["time"].to_numpy()
        levels = chart._frozen_box_levels(view)
        self.assertIsNone(chart._frozen_box_visual_grid(view, levels, times))
        snapshot["anchors"] = {"a_price":"110", "b_price":"100"}
        snapshot["identity"].update(symbol="SAGAUSDT", timeframe="5",
            a_time_ms=CANDLES_START_MS, b_time_ms=CANDLES_START_MS+FIVE_MIN_MS)
        snapshot["decision_time_ms"] = CANDLES_START_MS+2*FIVE_MIN_MS
        # Recorded 80/47.64 conflicts with A=110/B=100.
        self.assertIsNone(chart._frozen_box_visual_grid(view, levels, times))

    def test_unproven_open_box_never_invents_grid(self):
        view = _view(pattern="IKIGAI_BOX", signal_snapshot={"pattern": "IKIGAI_BOX"},
                     trade=_trade(pattern="IKIGAI_BOX"))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(PositionChartError):
                render_position_chart(view, _candles(20), Path(directory) / "invalid.png")

    def test_non_box_does_not_draw_box_grid(self):
        shown, remote = [], []
        original_visible = chart._draw_level
        original_remote = chart._draw_offscreen_level
        def visible(ax, price, label, color, style):
            shown.append(label)
            return original_visible(ax, price, label, color, style)
        def distant(ax, price, label, color, limits, index):
            remote.append(label)
            return original_remote(ax, price, label, color, limits, index)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(chart, "_draw_level", side_effect=visible), \
                    patch.object(chart, "_draw_offscreen_level", side_effect=distant):
                render_position_chart(_view(), _candles(20), Path(directory) / "wedge.png")
        self.assertEqual(sorted(shown + remote), ["Entry", "SL", "TP"])


if __name__ == "__main__":
    unittest.main()
