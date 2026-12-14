"""
geometry.envelope_metrics

Extremum Envelope Metrics.

Оценивает, насколько upper / lower
границы геометрии соответствуют
внешней оболочке Pivot-экстремумов.

Дополнительно собирает reference-anchor
метрики:

Falling Wedge hypothesis:
- последний Pivot High перед
  минимальным Pivot Low.

Rising Wedge hypothesis:
- последний Pivot Low перед
  максимальным Pivot High.

Модуль только собирает диагностику.

Не отвечает за:
- Pattern Classification;
- Arc / Late Excursion recognition;
- Validation Gate;
- Geometry Ranking;
- trading Score;
- signals.
"""


from contextlib import contextmanager
from contextvars import ContextVar
import math

import numpy as np

from .candidate import DEFAULT_TOLERANCE_PERCENT
from confirmation import calculate_atr


# Strict-wick evidence is requested repeatedly for the same immutable line and
# CLOSED candle window while one geometry candidate grid is evaluated. Keep
# reuse explicitly decision-local: standalone callers retain the original
# behavior, concurrent scans cannot share values, and a later candle window
# never observes stale evidence from an earlier decision.
_strict_wick_cache = ContextVar("strict_wick_evaluation_cache", default=None)


@contextmanager
def strict_wick_evaluation_cache():
    """Reuse exact strict-wick results only inside one pattern decision."""
    current = _strict_wick_cache.get()
    if current is not None:
        yield
        return
    token = _strict_wick_cache.set({})
    try:
        yield
    finally:
        _strict_wick_cache.reset(token)


# ---------------------------------------------------------------------------
# DOCUMENTS/SCANNER_GEOMETRY_ATR_CONTAINMENT_DECISION.md — initial working
# defaults. Not calibrated against historical data yet.
# ---------------------------------------------------------------------------

# ATR(14) multiplier defining the containment tolerance band, in absolute
# price units (tolerance = CONTAINMENT_ATR_MULTIPLIER * ATR).
CONTAINMENT_ATR_MULTIPLIER = 0.15

# Structure split for the upper (always-strict) vs. lower
# (strict-early/flexible-late) containment regime: the first
# CONTAINMENT_STRICT_ZONE_RATIO share of the structure is the strict zone.
CONTAINMENT_STRICT_ZONE_RATIO = 0.6

ATR_PERIOD = 14


def line_value(
    line,
    index
):
    if line is None:
        return None

    slope = line.get(
        "slope"
    )

    intercept = line.get(
        "intercept"
    )

    if (
        slope is None
        or intercept is None
    ):
        return None

    return (
        float(slope)
        * float(index)
        + float(intercept)
    )


def deviation_percent(
    actual,
    predicted
):
    if (
        actual is None
        or predicted is None
        or predicted == 0
    ):
        return None

    return (
        abs(
            float(actual)
            - float(predicted)
        )
        / abs(float(predicted))
        * 100.0
    )


def outside_percent(
    actual,
    predicted,
    side
):
    if (
        actual is None
        or predicted is None
        or predicted == 0
    ):
        return None

    if side == "upper":

        delta = (
            float(actual)
            - float(predicted)
        )

    elif side == "lower":

        delta = (
            float(predicted)
            - float(actual)
        )

    else:

        return None

    return (
        delta
        / abs(float(predicted))
        * 100.0
    )


def evaluate_boundary(
    line,
    points,
    side,
    start_index,
    current_index,
    tolerance_percent=DEFAULT_TOLERANCE_PERCENT
):
    if (
        line is None
        or not points
        or start_index is None
        or current_index is None
    ):
        return None

    evaluated = []
    support_indices = []
    outside_indices = []
    outside_values = []

    for point in points:

        if not isinstance(
            point,
            dict
        ):
            continue

        index = point.get(
            "index"
        )

        price = point.get(
            "price"
        )

        if (
            index is None
            or price is None
        ):
            continue

        if (
            index < start_index
            or index > current_index
        ):
            continue

        predicted = line_value(
            line,
            index
        )

        if predicted is None:
            continue

        error = deviation_percent(
            price,
            predicted
        )

        directed_outside = outside_percent(
            price,
            predicted,
            side
        )

        if (
            error is None
            or directed_outside is None
        ):
            continue

        evaluated.append(
            index
        )

        if (
            error
            <= tolerance_percent
        ):
            support_indices.append(
                index
            )

        if (
            directed_outside
            > tolerance_percent
        ):
            outside_indices.append(
                index
            )

            outside_values.append(
                directed_outside
            )

    support_count = len(
        support_indices
    )

    outside_count = len(
        outside_indices
    )

    evaluated_count = len(
        evaluated
    )

    if support_count >= 2:

        support_span = (
            max(support_indices)
            - min(support_indices)
        )

    else:

        support_span = 0

    support_ratio = (
        support_count
        / evaluated_count
        if evaluated_count
        else 0.0
    )

    outside_ratio = (
        outside_count
        / evaluated_count
        if evaluated_count
        else 0.0
    )

    max_outside_percent = (
        max(outside_values)
        if outside_values
        else 0.0
    )

    return {
        "evaluated_count":
            evaluated_count,

        "support_count":
            support_count,

        "support_ratio":
            support_ratio,

        "support_span":
            support_span,

        "outside_count":
            outside_count,

        "outside_ratio":
            outside_ratio,

        "max_outside_percent":
            max_outside_percent,

        "support_indices":
            support_indices,

        "outside_indices":
            outside_indices
    }


def find_minimum_low(
    lows,
    start_index,
    current_index
):
    candidates = []

    for point in lows or []:

        if not isinstance(
            point,
            dict
        ):
            continue

        index = point.get(
            "index"
        )

        price = point.get(
            "price"
        )

        if (
            index is None
            or price is None
        ):
            continue

        if (
            index < start_index
            or index > current_index
        ):
            continue

        candidates.append(
            point
        )

    if not candidates:
        return None

    return min(
        candidates,
        key=lambda point: point["price"]
    )


def find_maximum_high(
    highs,
    start_index,
    current_index
):
    candidates = []

    for point in highs or []:

        if not isinstance(
            point,
            dict
        ):
            continue

        index = point.get(
            "index"
        )

        price = point.get(
            "price"
        )

        if (
            index is None
            or price is None
        ):
            continue

        if (
            index < start_index
            or index > current_index
        ):
            continue

        candidates.append(
            point
        )

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda point: point["price"]
    )


def find_last_point_before(
    points,
    target_index,
    start_index
):
    candidates = []

    for point in points or []:

        if not isinstance(
            point,
            dict
        ):
            continue

        index = point.get(
            "index"
        )

        if index is None:
            continue

        if (
            index < start_index
            or index >= target_index
        ):
            continue

        candidates.append(
            point
        )

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda point: point["index"]
    )


def calculate_reference_anchor_metrics(
    upper_line,
    lower_line,
    highs,
    lows,
    common_start,
    current_index,
    tolerance_percent
):
    """
    Диагностические reference-anchor метрики.

    Falling hypothesis:
    последний High перед минимальным Low.

    Rising hypothesis:
    последний Low перед максимальным High.
    """

    minimum_low = find_minimum_low(
        lows,
        common_start,
        current_index
    )

    maximum_high = find_maximum_high(
        highs,
        common_start,
        current_index
    )

    falling_reference_high = None
    rising_reference_low = None

    if minimum_low is not None:

        falling_reference_high = (
            find_last_point_before(
                highs,
                minimum_low["index"],
                common_start
            )
        )

    if maximum_high is not None:

        rising_reference_low = (
            find_last_point_before(
                lows,
                maximum_high["index"],
                common_start
            )
        )

    falling_metrics = {
        "minimum_low_index":
            (
                minimum_low.get("index")
                if minimum_low
                else None
            ),

        "reference_high_index":
            (
                falling_reference_high.get(
                    "index"
                )
                if falling_reference_high
                else None
            ),

        "upper_anchor_distance":
            None,

        "upper_reference_error_percent":
            None,

        "upper_reference_match":
            False
    }

    if falling_reference_high is not None:

        reference_index = (
            falling_reference_high[
                "index"
            ]
        )

        reference_price = (
            falling_reference_high[
                "price"
            ]
        )

        predicted = line_value(
            upper_line,
            reference_index
        )

        error = deviation_percent(
            reference_price,
            predicted
        )

        anchor_index = upper_line.get(
            "anchor_index"
        )

        if anchor_index is not None:

            falling_metrics[
                "upper_anchor_distance"
            ] = abs(
                anchor_index
                - reference_index
            )

        falling_metrics[
            "upper_reference_error_percent"
        ] = error

        falling_metrics[
            "upper_reference_match"
        ] = (
            error is not None
            and error
            <= tolerance_percent
        )

    rising_metrics = {
        "maximum_high_index":
            (
                maximum_high.get("index")
                if maximum_high
                else None
            ),

        "reference_low_index":
            (
                rising_reference_low.get(
                    "index"
                )
                if rising_reference_low
                else None
            ),

        "lower_anchor_distance":
            None,

        "lower_reference_error_percent":
            None,

        "lower_reference_match":
            False
    }

    if rising_reference_low is not None:

        reference_index = (
            rising_reference_low[
                "index"
            ]
        )

        reference_price = (
            rising_reference_low[
                "price"
            ]
        )

        predicted = line_value(
            lower_line,
            reference_index
        )

        error = deviation_percent(
            reference_price,
            predicted
        )

        anchor_index = lower_line.get(
            "anchor_index"
        )

        if anchor_index is not None:

            rising_metrics[
                "lower_anchor_distance"
            ] = abs(
                anchor_index
                - reference_index
            )

        rising_metrics[
            "lower_reference_error_percent"
        ] = error

        rising_metrics[
            "lower_reference_match"
        ] = (
            error is not None
            and error
            <= tolerance_percent
        )

    return {
        "falling":
            falling_metrics,

        "rising":
            rising_metrics
    }


def evaluate_candle_containment(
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

    # Keep the original scalar evaluation for non-native or invalid inputs.
    coeff = (upper_line.get("slope"), upper_line.get("intercept"),
             lower_line.get("slope"), lower_line.get("intercept")) if (
                 type(upper_line) is dict and type(lower_line) is dict) else ()
    batched = False
    if (len(coeff) == 4 and all((type(v) in (float, np.float64)
                 or (type(v) is int and v.bit_length() <= 53))
                and math.isfinite(v) for v in coeff)
            and type(tolerance_percent) is float
            and math.isfinite(tolerance_percent)
            and all(type(v) is np.ndarray and v.dtype == np.dtype("float64")
                    and v.ndim == 1 and len(v) > end
                    for v in (high_values, low_values))):
        h, l = high_values[start:end + 1], low_values[start:end + 1]
        if np.isfinite(h).all() and np.isfinite(l).all():
            ix = np.arange(start, end + 1, dtype=np.float64)
            us, ui, ls, li = map(float, coeff)
            with np.errstate(all="ignore"):
                u = us * ix + ui
                lower = ls * ix + li
                if (np.isfinite(u).all() and np.isfinite(lower).all()
                        and (u != 0).all() and (lower != 0).all()):
                    upper_pct = (h - u) / np.abs(u) * 100.0
                    lower_pct = (lower - l) / np.abs(lower) * 100.0
                    below_pct = (lower - h) / np.abs(lower) * 100.0
                    above_pct = (l - u) / np.abs(u) * 100.0
                    evaluated_indices = list(range(start, end + 1))
                    um, lm = upper_pct > tolerance_percent, lower_pct > tolerance_percent
                    upper_outside_indices = (np.flatnonzero(um) + start).tolist()
                    lower_outside_indices = (np.flatnonzero(lm) + start).tolist()
                    upper_outside_values = upper_pct[um].tolist()
                    lower_outside_values = lower_pct[lm].tolist()
                    fully_below_lower_indices = (np.flatnonzero(below_pct > tolerance_percent) + start).tolist()
                    fully_above_upper_indices = (np.flatnonzero(above_pct > tolerance_percent) + start).tolist()
                    batched = True

    if not batched:
        for index in range(
            start,
            end + 1
        ):

            try:
                high = float(high_values[index])
                low = float(low_values[index])
            except Exception:
                continue

            upper_value = line_value(
                upper_line,
                index
            )

            lower_value = line_value(
                lower_line,
                index
            )

            if (
                upper_value is None
                or lower_value is None
            ):
                continue

            evaluated_indices.append(
                index
            )

            upper_outside = outside_percent(
                high,
                upper_value,
                "upper"
            )

            lower_outside = outside_percent(
                low,
                lower_value,
                "lower"
            )

            if (
                upper_outside is not None
                and upper_outside
                > tolerance_percent
            ):
                upper_outside_indices.append(
                    index
                )

                upper_outside_values.append(
                    upper_outside
                )

            if (
                lower_outside is not None
                and lower_outside
                > tolerance_percent
            ):
                lower_outside_indices.append(
                    index
                )

                lower_outside_values.append(
                    lower_outside
                )

            high_below_lower = outside_percent(
                high,
                lower_value,
                "lower"
            )

            if (
                high_below_lower is not None
                and high_below_lower
                > tolerance_percent
            ):
                fully_below_lower_indices.append(
                    index
                )

            low_above_upper = outside_percent(
                low,
                upper_value,
                "upper"
            )

            if (
                low_above_upper is not None
                and low_above_upper
                > tolerance_percent
            ):
                fully_above_upper_indices.append(
                    index
                )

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


def evaluate_body_zone_breaches(
    upper_line,
    lower_line,
    candles,
    start_index,
    current_index,
    atr_multiplier=CONTAINMENT_ATR_MULTIPLIER,
    strict_zone_ratio=CONTAINMENT_STRICT_ZONE_RATIO,
    atr_period=ATR_PERIOD
):
    """
    Direction-neutral raw candle-body breach detection against both
    trendlines, using an ATR-derived tolerance instead of a fixed
    percentage, and splitting the structure into an early/late zone by
    `strict_zone_ratio` instead of a fixed 50/50 midpoint.

    Reused, pattern-aware interpretation (which side is "always strict"
    vs. "strict-early/flexible-late", and any reversal-pattern exception)
    is owned by the Wedge Layer (see wedge/integrity.py), not here. This
    function only reports raw per-side, per-zone body-breach indices.

    A "body breach" compares the candle's body edge (max/min of open and
    close), not its wick, against the trendline, per
    DOCUMENTS/SCANNER_GEOMETRY_ATR_CONTAINMENT_DECISION.md Sections 3-5.

    Returns None when required inputs are unavailable, mirroring
    evaluate_candle_containment().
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

    start = max(0, int(start_index))
    end = min(int(current_index), candle_count - 1)

    if end < start:
        return None

    atr_series = None
    atr_cache_key = f"_scanner_atr_period_{int(atr_period)}"

    try:
        atr_cache = candles.__dict__.setdefault(
            "_scanner_atr_cache",
            {}
        )
        atr_series = atr_cache.get(atr_cache_key)

        if atr_series is None:
            atr_series = calculate_atr(candles, period=atr_period)
            atr_cache[atr_cache_key] = atr_series
    except Exception:
        atr_series = None

    try:
        open_values = candles["open"].to_numpy(copy=False)
        close_values = candles["close"].to_numpy(copy=False)
        atr_values = (
            atr_series.to_numpy(copy=False)
            if atr_series is not None
            else None
        )
    except Exception:
        return None

    midpoint = start + round((end - start) * strict_zone_ratio)

    upper_body_breach_indices = []
    lower_body_breach_early_indices = []
    lower_body_breach_late_indices = []

    # Batch ordinary float64 arrays and native numeric rays.
    # Preserve the original scalar path for all other inputs.
    coeff = (upper_line.get("slope"), upper_line.get("intercept"),
             lower_line.get("slope"), lower_line.get("intercept")) if (
                 type(upper_line) is dict and type(lower_line) is dict) else ()
    if (len(coeff) == 4 and all((type(v) in (float, np.float64)
                 or (type(v) is int and v.bit_length() <= 53))
                and math.isfinite(v) for v in coeff)
            and type(atr_multiplier) is float
            and abs(midpoint) <= 2**53
            and all(type(v) is np.ndarray and v.dtype == np.dtype("float64")
                    and v.ndim == 1 and len(v) > end
                    for v in (open_values, close_values, atr_values))):
        o, c = open_values[start:end + 1], close_values[start:end + 1]
        if np.isfinite(o).all() and np.isfinite(c).all():
            ix = np.arange(start, end + 1, dtype=np.float64)
            us, ui, ls, li = map(float, coeff)
            with np.errstate(all="ignore"):
                u = us * ix + ui
                l = ls * ix + li
                tolerance = atr_multiplier * atr_values[start:end + 1]
                upper = (np.maximum(o, c) - u) > tolerance
                lower = (l - np.minimum(o, c)) > tolerance
            upper_body_breach_indices = (np.flatnonzero(upper) + start).tolist()
            lower_body_breach_early_indices = (np.flatnonzero(lower & (ix <= midpoint)) + start).tolist()
            lower_body_breach_late_indices = (np.flatnonzero(lower & (ix > midpoint)) + start).tolist()
            return {
                "start_index": start, "end_index": end, "midpoint_index": midpoint,
                "atr_multiplier": atr_multiplier, "strict_zone_ratio": strict_zone_ratio,
                "upper_body_breach_indices": upper_body_breach_indices,
                "lower_body_breach_early_indices": lower_body_breach_early_indices,
                "lower_body_breach_late_indices": lower_body_breach_late_indices,
            }

    for index in range(start, end + 1):

        try:
            open_price = float(open_values[index])
            close_price = float(close_values[index])
        except Exception:
            continue

        body_high = max(open_price, close_price)
        body_low = min(open_price, close_price)

        upper_value = line_value(upper_line, index)
        lower_value = line_value(lower_line, index)

        if upper_value is None or lower_value is None:
            continue

        atr_value = None

        if atr_values is not None:
            try:
                candidate = atr_values[index]
                if candidate == candidate:  # NaN check without importing math/numpy
                    atr_value = float(candidate)
            except Exception:
                atr_value = None

        if atr_value is None:
            continue

        tolerance = atr_multiplier * atr_value

        if (body_high - upper_value) > tolerance:
            upper_body_breach_indices.append(index)

        if (lower_value - body_low) > tolerance:
            if index <= midpoint:
                lower_body_breach_early_indices.append(index)
            else:
                lower_body_breach_late_indices.append(index)

    return {
        "start_index": start,
        "end_index": end,
        "midpoint_index": midpoint,
        "atr_multiplier": atr_multiplier,
        "strict_zone_ratio": strict_zone_ratio,
        "upper_body_breach_indices": upper_body_breach_indices,
        "lower_body_breach_early_indices": lower_body_breach_early_indices,
        "lower_body_breach_late_indices": lower_body_breach_late_indices,
    }


def evaluate_strict_wedge_wicks(line, candles, side, end_index, current_index):
    """Measure only the strict side from its own anchor through formation END.

    No price tolerance: allow only floating-point arithmetic roundoff.
    None means evidence unavailable; never represents a measured clean line.
    Breakout candles after END cannot change a frozen formation.
    """
    if candles is None:
        return None
    start = line.get("anchor_index")
    if (not isinstance(start, int) or not isinstance(end_index, int)
            or start < 0 or end_index < start or end_index >= len(candles)
            or (current_index is not None and end_index > current_index)):
        return None
    if side not in ("upper", "lower"):
        return None
    try:
        slope = float(line["slope"])
        intercept = float(line["intercept"])
        values = candles["high" if side == "upper" else "low"].to_numpy(copy=False)
        if not math.isfinite(intercept):
            return None
        cache = _strict_wick_cache.get()
        cache_key = None
        if cache is not None and math.isfinite(slope):
            cache_key = (
                id(candles), side, start, end_index, current_index,
                slope, intercept,
            )
            cached = cache.get(cache_key)
            if cached is not None and cached[0] is candles:
                return list(cached[1])
        intercept_ulp = math.ulp(intercept)
        breaches = []
        for i in range(start, end_index + 1):
            actual = float(values[i])
            # Same multiply/add as line_value; coefficients are already floats.
            product = slope * float(i)
            projected = product + intercept
            if not (math.isfinite(actual) and math.isfinite(projected)
                    and math.isfinite(product)):
                return None
            if actual <= 0 or projected <= 0:
                return None
            # Preserve the exact operation order of the roundoff bound.
            epsilon = 4 * (math.ulp(product) + intercept_ulp
                           + math.ulp(actual) + math.ulp(projected))
            delta = actual - projected if side == "upper" else projected - actual
            if delta > epsilon:
                breaches.append(i)
        if cache_key is not None:
            cache[cache_key] = (candles, tuple(breaches))
        return breaches
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, IndexError):
        return None


def is_isolated_strict_wick(line, candles, side, index, end_index, points):
    """One interior wick, body contained, independently supported line.

    The caller has already measured exactly one strict-side excursion.
    Require the two actual line contacts and at least one additional
    confirmed clean support from the native candidate. Never use the
    anomalous candle as a contact or as the formation end. No new ATR or
    price-distance threshold; support uses the existing candidate rule.
    """
    try:
        start = line["anchor_index"]
        second = line["second_index"]
        if not start < index < end_index or index == second:
            return False
        row = candles.iloc[index]
        o, c = float(row.open), float(row.close)
        projected = line_value(line, index)
        if not all(math.isfinite(v) and v > 0 for v in (o, c, projected)):
            return False
        body = max(o, c) if side == "upper" else min(o, c)
        product = float(line["slope"]) * index
        epsilon = 4 * (math.ulp(product) + math.ulp(float(line["intercept"]))
                       + math.ulp(body) + math.ulp(projected))
        delta = body - projected if side == "upper" else projected - body
        if delta > epsilon:
            return False
        # Keep the structural pivot list intact. The exceptional wick may
        # not itself be part of the candidate's confirmed support.
        support = {p["index"] for p in points}
        if index in support or not {start, second}.issubset(support):
            return False
        return len({i for i in support if start <= i <= end_index}) >= 3
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, IndexError):
        return False


def evaluate_formation_body_fit(upper_line, lower_line, candles, end_index):
    """Body evidence for each boundary on its own primary-anchor..END interval.

    Reuses the ATR body evaluator; full-window diagnostic/zone metrics stay
    unchanged. No pivot evidence is needed and post-END bars cannot form a run.
    None means unavailable, not a measured clean envelope (optional candle API).
    """
    upper_start = (upper_line or {}).get("anchor_index")
    lower_start = (lower_line or {}).get("anchor_index")
    if upper_start is None or lower_start is None or end_index is None:
        return None
    breaches = evaluate_body_zone_breaches(
        upper_line, lower_line, candles, min(upper_start, lower_start), end_index
    )
    if breaches is None:
        return None
    result = {}
    for side, start, indices in (
        ("upper", upper_start, breaches["upper_body_breach_indices"]),
        ("lower", lower_start, breaches["lower_body_breach_early_indices"]
         + breaches["lower_body_breach_late_indices"]),
    ):
        indices = [index for index in indices if start <= index <= end_index]
        runs = []
        for index in indices:
            if runs and index == runs[-1][1] + 1:
                runs[-1][1] = index
            else:
                runs.append([index, index])
        result[side] = {
            "start_index": start,
            "end_index": end_index,
            "body_breach_indices": indices,
            "breach_runs": runs,
            "max_consecutive_breaches": max(
                (last - first + 1 for first, last in runs), default=0
            ),
        }
    return result


def _with_own_points(
    points,
    candidate
):
    """Global pivots plus candidate points at indices not already present."""

    points = list(points or [])

    known = {
        point.get("index")
        for point in points
        if isinstance(point, dict)
    }

    for point in candidate.get("points") or []:
        if (
            isinstance(point, dict)
            and point.get("index") is not None
            and point["index"] not in known
        ):
            known.add(point["index"])
            points.append(point)

    return points


def calculate_envelope_metrics(
    upper_candidate,
    lower_candidate,
    highs,
    lows,
    current_index,
    tolerance_percent=DEFAULT_TOLERANCE_PERCENT,
    candles=None
):
    if (
        upper_candidate is None
        or lower_candidate is None
        or current_index is None
    ):
        return None

    upper_line = upper_candidate.get(
        "line"
    )

    lower_line = lower_candidate.get(
        "line"
    )

    if (
        upper_line is None
        or lower_line is None
    ):
        return None

    upper_anchor = upper_line.get(
        "anchor_index"
    )

    lower_anchor = lower_line.get(
        "anchor_index"
    )

    if (
        upper_anchor is None
        or lower_anchor is None
    ):
        return None

    common_start = max(
        upper_anchor,
        lower_anchor
    )

    if current_index <= common_start:
        return None

    #
    # R1 (RSR-ANCHORS-4): support counts the candidate's own confirmed
    # points too. For regular candidates they already belong to the global
    # pivots (no change); a Triangle-only line built from local pivots keeps
    # the support its generator confirmed. Same index counted once; the
    # minimum support threshold is unchanged.
    #

    # A recovered mandatory control ray has exactly two confirmed
    # contacts. Count them over its own frozen formation interval, not
    # the shared interval that omits its first contact. The engine
    # requires clean containment and same-episode predecessor proof
    # before allowing this exceptional candidate to replace anything.
    # Ordinary boundaries retain the existing shared-window metrics.
    upper_control = upper_candidate.get("strict_wedge_control_contact")
    lower_control = lower_candidate.get("strict_wedge_control_contact")
    control_end = max((p["index"] for p in
                       (upper_candidate.get("points") or []) +
                       (lower_candidate.get("points") or [])), default=current_index)
    upper = evaluate_boundary(
        upper_line,
        _with_own_points(highs, upper_candidate),
        "upper",
        upper_anchor if upper_control is not None else common_start,
        control_end if upper_control is not None else current_index,
        tolerance_percent
    )

    lower = evaluate_boundary(
        lower_line,
        _with_own_points(lows, lower_candidate),
        "lower",
        lower_anchor if lower_control is not None else common_start,
        control_end if lower_control is not None else current_index,
        tolerance_percent
    )

    if (
        upper is None
        or lower is None
    ):
        return None

    reference_anchor = (
        calculate_reference_anchor_metrics(
            upper_line,
            lower_line,
            highs,
            lows,
            common_start,
            current_index,
            tolerance_percent
        )
    )

    candle_containment = (
        evaluate_candle_containment(
            upper_line,
            lower_line,
            candles,
            common_start,
            current_index
        )
    )

    body_zone_breaches = (
        evaluate_body_zone_breaches(
            upper_line,
            lower_line,
            candles,
            common_start,
            current_index
        )
    )

    # Formation END has the same owner/definition as evaluate_candidate_pair:
    # the last supporting pivot from either existing candidate, never current.
    points = (upper_candidate.get("points") or []) + (lower_candidate.get("points") or [])
    formation_end = max((point["index"] for point in points), default=None)
    formation_body_fit = evaluate_formation_body_fit(
        upper_line, lower_line, candles, formation_end
    )

    return {
        "formation_body_fit": formation_body_fit,
        "common_start":
            common_start,

        "current_index":
            current_index,

        "tolerance_percent":
            tolerance_percent,

        "upper":
            upper,

        "lower":
            lower,

        "candle_containment":
            candle_containment,

        "body_zone_breaches":
            body_zone_breaches,

        "reference_anchor":
            reference_anchor
    }
