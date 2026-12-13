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


def _horizontal_candidate(contacts):
    anchor = contacts[0]
    second = next((p for p in contacts[1:]
                   if p["index"] - anchor["index"] >= DEFAULT_MIN_LINE_SPAN), None)
    if second is None:
        return None
    level = float(anchor["price"])
    errors = [abs(float(p["price"]) - level) for p in contacts]
    line = fit_anchor_trendline([anchor, second])
    if line is None:
        return None
    # The second real contact retains its observed price. Unlike a diagonal
    # two-anchor ray it may differ from the horizontal level, within tolerance.
    line.update(
        model="horizontal", slope=0.0, intercept=level,
        points=len(contacts), confirmations=len(contacts)-1, support_ratio=1.0,
        structure_span=contacts[-1]["index"]-anchor["index"],
        error_mean=sum(errors)/len(errors), error_max=max(errors),
        confirmation_error_percent=100.0*sum(errors[1:])/(level*(len(contacts)-1)),
        horizontal_contacts=[dict(p) for p in contacts],
    )
    return dict(points=contacts, line=line, anchor_index=anchor["index"],
                second_index=second["index"], confirmations=len(contacts)-1,
                support_ratio=1.0, structure_span=line["structure_span"])


def build_ascending_triangle_pairs(candles, current_index, max_span, *, direction="LONG"):
    """Yield (upper, lower, confirmed highs, confirmed lows, sequence).

    Only causal confirmed alternating swings: flat resistance/rising lows
    for LONG, flat support/falling highs for SHORT. A shelf does not get a fresh START just because a later
    nested tail is shorter. The shared evaluator still owns final validity,
    candle containment, apex, support, freshness and ranking.
    """
    if direction not in ("LONG", "SHORT"):
        return
    sign = 1 if direction == "LONG" else -1
    flat_side = "high" if sign == 1 else "low"
    family = "ascending_triangle" if sign == 1 else "descending_triangle"
    level_key = "resistance" if sign == 1 else "support"
    widths_key = "low_to_resistance_widths" if sign == 1 else "high_to_support_widths"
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
            flat, diagonal, episode = [], [], []
            level = None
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
                if side == flat_side:
                    if level is None:
                        level = price
                    if (abs(price-level)/level*100 > DEFAULT_TOLERANCE_PERCENT
                            or any(sign*(level-float(p["price"])) <= 0 for p in diagonal)):
                        break
                    flat.append(point)
                else:
                    if ((level is not None and sign*(level-price) <= 0)
                            or (diagonal and sign*(price-float(diagonal[-1]["price"])) <= 0)):
                        break
                    diagonal.append(point)
                episode.append(point)
            if len(flat) < 2 or len(diagonal) < 2:
                continue
            horizontal = _horizontal_candidate(flat)
            if horizontal is None:
                continue
            diagonal_indices = [p["index"] for p in diagonal]
            diagonal_lines = [
                candidate for candidate in build_candidate_lines(
                    diagonal, min_confirmations=1)
                if sign*candidate["line"]["slope"] > 0
                and [p["index"] for p in candidate["points"]] == diagonal_indices
            ]
            if not diagonal_lines:
                continue
            # Proximity to the frozen shelf is not directional contact.
            # The last flat-side extremum must reach the original level;
            # at most two intermediate extrema may fall short.
            # Retire this episode rather than rescue it via a nested START.
            owned_until = episode[-1]["index"]
            if (sign*(float(flat[-1]["price"])-level) < 0
                    or sum(sign*(float(p["price"])-level) < 0
                           for p in flat[1:-1]) > 2):
                continue
            first, second = episode[:2]
            height = abs(float(first["price"])-float(second["price"]))
            sequence = dict(
                family=family, valid=True,
                primary_anchor=first["index"], secondary_anchor=second["index"],
                expected_secondary_index=second["index"],
                swing_contraction_valid=True, first_wave_single=True,
                first_wave_height=height,
                first_wave_anchors=[dict(first), dict(second)],
            )
            sequence[level_key] = level
            sequence[widths_key] = [sign*(level-float(p["price"])) for p in diagonal]
            for sloped in diagonal_lines:
                if sign == 1:
                    yield horizontal, sloped, flat, diagonal, sequence
                else:
                    yield sloped, horizontal, diagonal, flat, sequence

def compression_frozen_reference_target(geometry, direction):
    """Return exact native flat level and first-wave target, or None.

    Both Scanner and Robot protection can consume these frozen source terms.
    This does not decide the trade direction, TAKE realization, risk or entry.
    The original detector stores its height as a binary-float subtraction;
    validate that provenance, then derive decimal economics from the two
    original prices instead of generic pair_metrics width or rounded percent.
    """
    from decimal import Decimal
    from collections.abc import Mapping

    if direction not in ("LONG", "SHORT") or not isinstance(geometry, Mapping):
        return None
    long = direction == "LONG"
    family = "ascending_triangle" if long else "descending_triangle"
    flat_side = "high" if long else "low"
    try:
        seq = geometry["pair_metrics"]["anchor_sequence"]
        if (geometry.get("geometry_family") != family
                or seq.get("family") != family or seq.get("valid") is not True
                or seq.get("first_wave_single") is not True):
            return None
        first, second = seq["first_wave_anchors"]
        if (first["index"] >= second["index"]
                or first["index"] != seq["primary_anchor"]
                or second["index"] != seq["secondary_anchor"]
                or {first["type"], second["type"]} != {"high", "low"}):
            return None
        flat, opposite = (first, second) if first["type"] == flat_side else (second, first)
        level = Decimal(str(seq["resistance" if long else "support"]))
        flat_price = Decimal(str(flat["price"]))
        other_price = Decimal(str(opposite["price"]))
        line = geometry["upper_line" if long else "lower_line"]
        if (not all(x.is_finite() and x > 0 for x in (level, flat_price, other_price))
                or Decimal(str(line["slope"])) != 0
                or Decimal(str(line["intercept"])) != level
                or flat_price != level
                or flat["index"] != line["anchor_index"]
                or not (other_price < level if long else other_price > level)):
            return None
        if float(seq["first_wave_height"]) != abs(float(flat_price) - float(other_price)):
            return None
        target = level + (level - other_price)
        if target <= 0 or not all(isfinite(float(x)) for x in (level, target)):
            return None
        return level, target
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None

