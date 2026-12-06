"""Family-specific candidate construction for «Поджатие» (#1627).

Reuse the native pivot and line generators. The horizontal resistance is
anchored to a real high; its other observed contacts are not fabricated
points on the ray. No change to legacy Triangle Compression or Wedge gates.
"""
from math import isfinite

from .candidate import (
    DEFAULT_MIN_LINE_SPAN, DEFAULT_TOLERANCE_PERCENT,
    build_candidate_lines,
)
from .triangle_boundaries import PIVOT_MIN_CHANGE, local_alternation_pivots
from .trendline import fit_anchor_trendline


def _swing_segments(highs, lows):
    """Collapse consecutive same-side extrema; never order an ambiguous bar."""
    events = sorted(
        [(p["index"], side, p) for side, points in
         (("high", highs), ("low", lows)) for p in points],
        key=lambda item: item[0],
    )
    segment = []
    for pos, (index, side, point) in enumerate(events):
        if ((pos and events[pos - 1][0] == index)
                or (pos + 1 < len(events) and events[pos + 1][0] == index)):
            if segment:
                yield segment
                segment = []
            continue
        if segment and segment[-1][0] == side:
            old = segment[-1][1]["price"]
            if ((side == "high" and point["price"] >= old)
                    or (side == "low" and point["price"] <= old)):
                segment[-1] = (side, point)
        else:
            segment.append((side, point))
    if segment:
        yield segment


def _horizontal_candidate(highs):
    anchor = highs[0]
    second = next((p for p in highs[1:]
                   if p["index"] - anchor["index"] >= DEFAULT_MIN_LINE_SPAN), None)
    if second is None:
        return None
    resistance = float(anchor["price"])
    errors = [abs(float(p["price"]) - resistance) for p in highs]
    line = fit_anchor_trendline([anchor, second])
    if line is None:
        return None
    # The second real contact retains its observed price. Unlike a diagonal
    # two-anchor ray it may differ from the horizontal level, within tolerance.
    line.update(
        model="horizontal", slope=0.0, intercept=resistance,
        points=len(highs), confirmations=len(highs)-1, support_ratio=1.0,
        structure_span=highs[-1]["index"]-anchor["index"],
        error_mean=sum(errors)/len(errors), error_max=max(errors),
        confirmation_error_percent=100.0*sum(errors[1:])/(resistance*(len(highs)-1)),
        horizontal_contacts=[dict(p) for p in highs],
    )
    return dict(points=highs, line=line, anchor_index=anchor["index"],
                second_index=second["index"], confirmations=len(highs)-1,
                support_ratio=1.0, structure_span=line["structure_span"])


def build_ascending_triangle_pairs(candles, current_index, max_span):
    """Yield (upper, lower, confirmed highs, confirmed lows, sequence).

    Only causal confirmed alternating swings, flat resistance and strictly
    rising lows. A shelf does not get a fresh START just because a later
    nested tail is shorter. The shared evaluator still owns final validity,
    candle containment, apex, support, freshness and ranking.
    """
    if (candles is None or current_index is None or max_span is None
            or not 0 <= current_index < len(candles)
            or not {"high", "low"}.issubset(candles.columns)):
        return
    prefix = candles.iloc[:current_index+1]
    if prefix[["high", "low"]].isna().any().any():
        return
    highs, lows = local_alternation_pivots(prefix, current_index, include_equal=True)
    for segment in _swing_segments(highs, lows):
        owned_until = -1
        for start_pos, (_, first) in enumerate(segment):
            if first["index"] < owned_until:
                continue
            episode_highs, episode_lows, episode = [], [], []
            resistance = None
            for side, point in segment[start_pos:]:
                index, price = point["index"], float(point["price"])
                if (index-first["index"] > max_span
                        or not isfinite(price) or price <= 0):
                    break
                if episode:
                    previous = float(episode[-1]["price"])
                    distance = price-previous if side == "high" else previous-price
                    if distance / previous < PIVOT_MIN_CHANGE:
                        break
                if side == "high":
                    if resistance is None:
                        resistance = price
                    if (abs(price-resistance)/resistance*100 > DEFAULT_TOLERANCE_PERCENT
                            or any(float(p["price"]) >= resistance for p in episode_lows)):
                        break
                    episode_highs.append(point)
                else:
                    if ((resistance is not None and price >= resistance)
                            or (episode_lows and price <= float(episode_lows[-1]["price"]))):
                        break
                    episode_lows.append(point)
                episode.append(point)
            if len(episode_highs) < 2 or len(episode_lows) < 2:
                continue
            upper = _horizontal_candidate(episode_highs)
            if upper is None:
                continue
            low_indices = [p["index"] for p in episode_lows]
            lower_lines = [
                candidate for candidate in build_candidate_lines(
                    episode_lows, min_confirmations=1)
                if candidate["line"]["slope"] > 0
                and [p["index"] for p in candidate["points"]] == low_indices
            ]
            if not lower_lines:
                continue
            first, second = episode[:2]
            height = abs(float(first["price"])-float(second["price"]))
            sequence = dict(
                family="ascending_triangle", valid=True,
                primary_anchor=first["index"], secondary_anchor=second["index"],
                expected_secondary_index=second["index"],
                swing_contraction_valid=True, first_wave_single=True,
                first_wave_height=height, resistance=resistance,
                first_wave_anchors=[dict(first), dict(second)],
                low_to_resistance_widths=[
                    resistance-float(p["price"]) for p in episode_lows
                ],
            )
            for lower in lower_lines:
                yield upper, lower, episode_highs, episode_lows, sequence
            # Suppress only the nested starts of this episode, not a
            # later independent shelf in the same alternating swing series.
            owned_until = episode[-1]["index"]
