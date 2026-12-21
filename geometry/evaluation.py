"""
geometry.evaluation

Оценка пары геометрических кандидатов.

Модуль отвечает только за:
- сбор геометрической модели;
- расчёт Apex;
- расчёт Compression;
- анализ Touches;
- Validation;
- создание GeometryModel.

Не отвечает за:
- выбор лучшего кандидата;
- паттерны;
- Score;
- сигналы.
"""


from .apex import calculate_apex
from .compression import calculate_compression
from .touches import analyze_touches
from .validation import (
    validate_apex, validate_compression, validate_geometry, validate_slopes,
)
from .model import GeometryModel
from .pair_metrics import calculate_pair_metrics
from .envelope_metrics import (
    calculate_envelope_metrics, evaluate_strict_wedge_wicks, is_isolated_strict_wick,
    line_value, outside_percent,
)
from .candidate import DEFAULT_TOLERANCE_PERCENT
from .pre_pattern import detect_pre_pattern_impulse

def _triangle_outer_extreme_crossed(line, points, side, candles, end_index, current_index):
    """A later confirmed outer swing may not escape the initial triangle.

    Only an actual same-side structural pivot after the first anchor,
    beyond the first anchor AND outside the existing pivot tolerance,
    within the supported formation, is a construction disqualifier.
    Small excursions, post-END breakouts and candle-free replay are not
    reclassified by this check.
    """
    if candles is None or current_index is None or end_index is None:
        return False
    first = line.get("anchor_price")
    anchor = line.get("anchor_index")
    if first is None or anchor is None:
        return False
    from .triangle_boundaries import PIVOT_LEFT, PIVOT_RIGHT

    column, sign = ("high", 1) if side == "upper" else ("low", -1)
    if column not in candles.columns:
        return False
    for p in points or ():
        i, price = p.get("index"), p.get("price")
        if (i is None or price is None or not anchor < i <= end_index
                or i < PIVOT_LEFT
                or i + PIVOT_RIGHT > min(current_index, len(candles)-1)
                or sign*(float(price)-float(first)) <= 0):
            continue
        deviation = outside_percent(price, line_value(line, i), side)
        if deviation is None or deviation <= DEFAULT_TOLERANCE_PERCENT:
            continue
        if float(candles[column].iloc[i]) != float(price):
            continue
        # The source window must independently confirm the supplied pivot.
        neighborhood = candles[column].iloc[i-PIVOT_LEFT:i+PIVOT_RIGHT+1]
        if all(sign*(float(price)-float(value)) > 0
               for j, value in enumerate(neighborhood, i-PIVOT_LEFT) if j != i):
            return True
    return False


def _triangle_outer_witness_points(line, points, raw, opposite_raw, side):
    """Keep structural pivots and their confirmed outward same-swing extensions.

    An omitted raw extremum is evidence only when it extends an already
    outward structural pivot, with no confirmed opposite turn between them.
    It cannot become a new anchor or change the structural pivot lists.
    """
    points = list(points or ())
    known = {(p["index"], float(p["price"])) for p in points}
    anchor = line.get("anchor_index")
    first = line.get("anchor_price")
    if anchor is None or first is None:
        return points
    sign = 1 if side == "upper" else -1
    for previous, point in zip(raw, raw[1:]):
        pi, price = previous["index"], float(previous["price"])
        i, value = point["index"], float(point["price"])
        if (pi <= anchor or (pi, price) not in known
                or (i, value) in known
                or sign*(price-float(first)) <= 0
                or sign*(value-price) <= 0
                or any(pi < other["index"] < i for other in opposite_raw)):
            continue
        points.append(point)
    return points


def evaluate_candidate_pair(
    upper_candidate,
    lower_candidate,
    highs=None,
    lows=None,
    current_index=None,
    candles=None,
    atr_series=None,
    touch_cache=None,
    triangle_raw_pivots=None,
    ascending_sequence=None,
    admission_validation_only=False,
):
    """
    Оценивает пару линий
    верхнего и нижнего кандидата.

    Возвращает:

    GeometryModel
    """

    if (
        upper_candidate is None
        or lower_candidate is None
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

    upper_points = upper_candidate.get(
        "points",
        []
    )

    lower_points = lower_candidate.get(
        "points",
        []
    )

    if (
        not upper_points
        or not lower_points
    ):

        return None

    start_index = min(
        upper_points[0]["index"],
        lower_points[0]["index"]
    )

    end_index = max(
        upper_points[-1]["index"],
        lower_points[-1]["index"]
    )

    # Strict containment is a construction condition, not a ranking penalty.
    # One independently supported, body-contained wick is a lower-quality
    # exception. No tolerance for multiple crossings or a structural contact.
    # Falling = upper strict, rising = lower strict. The separate triangle
    # structural outer-extreme check uses the ordinary pivot tolerance.
    strict_side = None
    strict_wick_exception_index = None
    upper_slope = upper_line.get("slope", 0)
    lower_slope = lower_line.get("slope", 0)
    if upper_slope > 0 and lower_slope > 0:
        strict_side = "lower"
    elif upper_slope < 0 and lower_slope < 0:
        strict_side = "upper"

    triangle_outer_crossed = False
    if upper_slope < 0 < lower_slope:
        if triangle_raw_pivots is None and candles is not None and current_index is not None:
            from pivots import find_pivots
            from .triangle_boundaries import PIVOT_LEFT, PIVOT_RIGHT
            triangle_raw_pivots = find_pivots(
                candles.iloc[:current_index+1].reset_index(drop=True).copy(),
                left=PIVOT_LEFT, right=PIVOT_RIGHT, min_change=0)
        raw_highs, raw_lows = triangle_raw_pivots or ([], [])
        triangle_outer_crossed = (
            _triangle_outer_extreme_crossed(upper_line,
                _triangle_outer_witness_points(upper_line, highs, raw_highs, raw_lows, "upper"),
                "upper", candles, end_index, current_index)
            or _triangle_outer_extreme_crossed(lower_line,
                _triangle_outer_witness_points(lower_line, lows, raw_lows, raw_highs, "lower"),
                "lower", candles, end_index, current_index))

    if strict_side is not None and candles is not None:
        strict_line = upper_line if strict_side == "upper" else lower_line
        strict_breaches = evaluate_strict_wedge_wicks(
            strict_line, candles, strict_side, end_index, current_index
        )
        if strict_breaches is None or len(strict_breaches) > 1:
            return None
        if strict_breaches:
            index = strict_breaches[0]
            points = upper_points if strict_side == "upper" else lower_points
            if not is_isolated_strict_wick(
                strict_line, candles, strict_side, index, end_index, points
            ):
                return None
            strict_wick_exception_index = index

    #
    # Apex
    #

    apex = calculate_apex(
        upper_line,
        lower_line
    )

    #
    # Compression
    #

    compression = calculate_compression(
        upper_line,
        lower_line,
        start_index,
        end_index
    )

    # These three validation checks do not depend on touches, pair metrics or
    # envelope evidence. Every failed production model is rejected by Engine;
    # its sole invalid-model recovery permits only apex_quality, never one of
    # these failures. Diagnostic callers keep the complete legacy model.
    if admission_validation_only and not all(check.get("valid", False) for check in (
        validate_slopes(upper_line, lower_line),
        validate_apex(upper_line, lower_line, apex, start_index, end_index),
        validate_compression(compression),
    )):
        return None

    #
    # Touches
    #

    touches = analyze_touches(
        upper_line,
        lower_line,
        upper_points,
        lower_points,
        candles=candles,
        atr_series=atr_series,
        touch_cache=touch_cache,
    )

    #
    # Validation
    #

    validation = validate_geometry(
        upper_line,
        lower_line,
        apex,
        compression,
        touches,
        start_index,
        end_index
    )

    # Production admission rejects every invalid model except the exact
    # apex-quality-only case, which the Engine must retain for its bounded
    # distant-apex recovery comparison. Stop admission calls here before
    # the expensive pair/envelope evidence. The default remains diagnostic:
    # direct research/test callers can still inspect a complete invalid model.
    if admission_validation_only:
        failed_checks = validation.get("failed_checks", [])
        if failed_checks and failed_checks != ["apex_quality"]:
            return None

    #
    # Pair Metrics
    #

    pair_metrics = calculate_pair_metrics(
        upper_candidate,
        lower_candidate,
        current_index,
        highs=highs or [],
        lows=lows or [],
        candles=candles
    )

    if pair_metrics is None:
        return None

    if ascending_sequence is not None:
        family = ascending_sequence.get("family")
        if (not ascending_sequence.get("valid") or not (
                (family == "ascending_triangle" and upper_slope == 0 and lower_slope > 0)
                or (family == "descending_triangle" and upper_slope < 0 and lower_slope == 0))):
            return None
        pair_metrics["anchor_sequence"].update(ascending_sequence)
        # A horizontal line has no finite two-slope ratio. Preserve the
        # distinction from 0 without serializing non-standard JSON Infinity.
        pair_metrics["slope_ratio"] = None

    # Preserve geometry only as evidence for an independently valid
    # replacement. The engine routes this pair out of admission.
    if triangle_outer_crossed:
        pair_metrics["triangle_outer_extreme_crossed"] = True

    if upper_candidate.get("triangle_closed_wick") and lower_candidate.get("triangle_closed_wick"):
        pair_metrics["triangle_closed_wick"] = True

    if strict_wick_exception_index is not None:
        pair_metrics["strict_wick_exception_index"] = strict_wick_exception_index

    hull_side = upper_candidate.get("wedge_hull_support") or lower_candidate.get("wedge_hull_support")
    if hull_side:
        pair_metrics["wedge_hull_support"] = hull_side
        local_confirmation = next((c.get("wedge_hull_local_confirmation")
                                   for c in (upper_candidate, lower_candidate)
                                   if c.get("wedge_hull_local_confirmation") is not None), None)
        if local_confirmation is not None:
            pair_metrics["wedge_hull_local_confirmation"] = local_confirmation

    pre_pattern_impulse = (
        detect_pre_pattern_impulse(
            candles,
            start_index
        )
    )

    pair_metrics[
        "pre_pattern_impulse"
    ] = pre_pattern_impulse

    anchor_sequence = (
        pair_metrics.get(
            "anchor_sequence"
        )
        or {}
    )

    anchor_family = anchor_sequence.get(
        "family"
    )

    if anchor_family in (
        "rising",
        "falling"
    ):

        geometry_mode = (
            "CANONICAL"
            if anchor_sequence.get(
                "valid",
                False
            )
            else "EXPLORATORY"
        )

    elif anchor_family in ("triangle", "ascending_triangle", "descending_triangle"):

        geometry_mode = "EXPLORATORY"

    else:

        geometry_mode = "REJECT"

    pair_metrics[
        "geometry_mode"
    ] = geometry_mode

    envelope_metrics = calculate_envelope_metrics(
        upper_candidate,
        lower_candidate,
        highs or [],
        lows or [],
        current_index,
        candles=candles
    )

    candle_containment = (
        envelope_metrics.get(
            "candle_containment",
            {}
        )
        if envelope_metrics
        else {}
    ) or {}

    early_outside_run = max(
        candle_containment.get(
            "upper_early_max_run",
            0
        ),
        candle_containment.get(
            "lower_early_max_run",
            0
        )
    )

    if (
        geometry_mode == "CANONICAL"
        and early_outside_run >= 3
    ):
        geometry_mode = "EXPLORATORY"

        pair_metrics[
            "geometry_mode"
        ] = geometry_mode

        pair_metrics[
            "canonical_downgrade_reason"
        ] = (
            "early_multicandle_boundary_excursion"
        )

    # A rejected countertrend start may attest an existing same-episode
    # hull replacement, but cannot become an admitted candidate. Record
    # its pre-rejection mode under the same early-excursion rule.
    if anchor_sequence.get("countertrend_start_witness") is not None:
        pair_metrics["countertrend_comparison_mode"] = (
            "CANONICAL" if early_outside_run < 3 else "EXPLORATORY"
        )

    upper_envelope = (
        envelope_metrics.get("upper", {})
        if envelope_metrics
        else {}
    )

    lower_envelope = (
        envelope_metrics.get("lower", {})
        if envelope_metrics
        else {}
    )

    if (
        upper_envelope.get("support_count", 0) < 2
        or lower_envelope.get("support_count", 0) < 2
    ):
        return None

    #
    # Geometry Model Contract
    #

    return GeometryModel(

        upper_line=upper_line,

        lower_line=lower_line,

        apex=apex,

        compression=compression,

        touches=touches,

        validation=validation,

        start_index=start_index,

        end_index=end_index,

        current_index=current_index,

        candidate_points={

            "upper":
                upper_points,

            "lower":
                lower_points

        },

        pair_metrics=pair_metrics,

        envelope_metrics=envelope_metrics

    )
