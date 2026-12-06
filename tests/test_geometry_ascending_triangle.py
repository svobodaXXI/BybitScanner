"""#1627: causal geometry of a separate horizontal-resistance family."""
import numpy as np
import pandas as pd
import pytest

from geometry.ascending_triangle import build_ascending_triangle_pairs
from geometry.engine import analyze_ascending_triangle
from wedge.detector import evaluate_structure_freshness


def _candles(highs=(110, 110, 110), lows=(90, 97, 104)):
    indices = [0, 100, 120, 140, 160, 180, 200, 210]
    prices = [60, highs[0], lows[0], highs[1], lows[1],
              highs[2], lows[2], 108]
    close = np.interp(np.arange(211), indices, prices)
    return pd.DataFrame(dict(open=close, close=close, high=close+0.1,
                             low=close-0.1))


def _fresh(*args):
    return evaluate_structure_freshness(*args)["fresh"]


@pytest.mark.parametrize("highs", [(110, 110, 110), (110, 109.9, 110.1)])
def test_horizontal_contact_and_first_wave(highs):
    candles = _candles(highs=highs)
    pairs = list(build_ascending_triangle_pairs(candles, 205, 124))
    assert pairs
    upper, lower, _, _, seq = pairs[0]
    assert upper["line"]["slope"] == 0
    assert upper["line"]["intercept"] == pytest.approx(110.1)
    assert upper["line"]["second_price"] == pytest.approx(highs[1]+0.1)
    assert lower["line"]["slope"] > 0
    assert seq["primary_anchor"] == 100
    assert seq["secondary_anchor"] == 120
    assert seq["first_wave_height"] == pytest.approx(20.2)
    assert seq["low_to_resistance_widths"] == pytest.approx([20.2, 13.2, 6.2])


def test_common_engine_returns_only_valid_fresh_family():
    result = analyze_ascending_triangle(_candles(), 205, _fresh)
    assert result is not None
    assert result.validation["valid"]
    assert result.geometry_family == "ascending_triangle"
    seq = result.pair_metrics["anchor_sequence"]
    assert seq["valid"]
    assert seq["first_wave_height"] == pytest.approx(20.2)
    assert result.start_index == 100


@pytest.mark.parametrize("highs,lows", [
    ((110, 110, 110), (90, 90, 90)),
    ((110, 107, 104), (90, 94, 98)),
    ((110, 113, 116), (90, 97, 104)),
])
def test_other_families_do_not_become_ascending(highs, lows):
    assert not list(build_ascending_triangle_pairs(_candles(highs, lows), 205, 124))


def test_future_bars_cannot_confirm_second_low():
    candles = _candles()
    assert not list(build_ascending_triangle_pairs(candles, 161, 97))
    assert not list(build_ascending_triangle_pairs(candles.iloc[:162], 161, 97))
    assert list(build_ascending_triangle_pairs(candles, 205, 124))


def test_later_independent_shelf_is_not_hidden_by_older_episode():
    indices = [0, 100, 120, 140, 160, 180, 200, 220, 240,
               260, 280, 300, 320, 330]
    prices = [60, 110, 90, 110, 97, 110, 104, 140, 120,
              140, 127, 140, 134, 138]
    close = np.interp(np.arange(331), indices, prices)
    candles = pd.DataFrame(dict(open=close, close=close, high=close+0.1,
                                low=close-0.1))
    pairs = list(build_ascending_triangle_pairs(candles, 325, 196))
    assert {round(pair[4]["resistance"], 1) for pair in pairs} == {110.1, 140.1}
    result = analyze_ascending_triangle(candles, 325, _fresh)
    assert result is not None
    assert result.pair_metrics["anchor_sequence"]["resistance"] == pytest.approx(140.1)
