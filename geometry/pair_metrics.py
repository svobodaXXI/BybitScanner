"""
geometry.pair_metrics

Диагностические метрики пары
upper / lower geometry candidates.

Модуль только измеряет свойства пары.

Не отвечает за:
- Validation Gate;
- Geometry Ranking;
- Pattern classification;
- trading Score;
- signals.
"""


from .compression import calculate_compression
from .envelope_metrics import evaluate_formation_body_fit, evaluate_strict_wedge_wicks


def line_value(
    line,
    index
):
    """
    Возвращает значение линии
    в указанном индексе.
    """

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


def calculate_convergence_metrics(
    upper,
    lower,
    common_start,
    current_index
):
    """
    Измеряет движение upper/lower линий
    на общем наблюдаемом участке.

    Все движения нормализуются
    относительно цены инструмента.

    Никаких reject или ranking
    здесь не выполняется.
    """

    common_span = (
        current_index
        - common_start
    )

    if common_span <= 0:
        return None

    upper_start_price = line_value(
        upper,
        common_start
    )

    lower_start_price = line_value(
        lower,
        common_start
    )

    if (
        upper_start_price is None
        or lower_start_price is None
    ):
        return None

    reference_price = (
        upper_start_price
        + lower_start_price
    ) / 2.0

    if reference_price == 0:
        return None

    upper_move_absolute = (
        abs(
            upper["slope"]
        )
        * common_span
    )

    lower_move_absolute = (
        abs(
            lower["slope"]
        )
        * common_span
    )

    upper_move_percent = (
        upper_move_absolute
        / abs(reference_price)
        * 100
    )

    lower_move_percent = (
        lower_move_absolute
        / abs(reference_price)
        * 100
    )

    smaller_move = min(
        upper_move_percent,
        lower_move_percent
    )

    larger_move = max(
        upper_move_percent,
        lower_move_percent
    )

    if smaller_move > 0:

        slope_ratio = (
            larger_move
            / smaller_move
        )

    else:

        slope_ratio = float("inf")

    convergence_delta_percent = (
        upper_move_percent
        - lower_move_percent
    )

    if larger_move > 0:

        slope_balance = (
            smaller_move
            / larger_move
        )

    else:

        slope_balance = 0.0

    convergence_strength = (
        max(
            convergence_delta_percent,
            0.0
        )
        * slope_balance
    )

    return {
        "reference_price":
            reference_price,

        "upper_move_percent":
            upper_move_percent,

        "lower_move_percent":
            lower_move_percent,

        "slope_ratio":
            slope_ratio,

        "slope_balance":
            slope_balance,

        "convergence_delta_percent":
            convergence_delta_percent,

        "convergence_strength":
            convergence_strength
    }


def _is_leg_extreme(
    side,
    price,
    origin_index,
    end_index,
    candles,
    same_points,
    end_price=None
):
    """
    True when `price` is the most extreme `side` price in the leg
    origin_index < index <= end_index. Uses candle highs/lows when
    available, otherwise the confirmed same-side pivots plus the
    second anchor's own price: its bar traded at least there, so an
    opposite-side pivot beyond `price` also means the leg passed it.
    """

    if candles is not None:

        try:
            values = [
                float(value)
                for value in candles[side].iloc[
                    origin_index + 1:end_index + 1
                ]
            ]
        except Exception:
            return False

    else:

        values = [
            float(point["price"])
            for point in (same_points or [])
            if (
                isinstance(point, dict)
                and point.get("index") is not None
                and point.get("price") is not None
                and origin_index < point["index"] <= end_index
            )
        ]

        if end_price is not None:
            values.append(float(end_price))

    if side == "high":
        return all(value <= price for value in values)

    return all(value >= price for value in values)


def _triangle_impulse_leg(
    side,
    anchor_index,
    anchor_price,
    secondary_price,
    same_points,
    opposite_points
):
    """
    TRI-START (Triangle Compression only): the coarse directional leg
    ending at the first anchor A must be larger than the next wave A->B.

    M = latest confirmed same-side pivot before A strictly beyond A's
    price (none: the analysed history starts the leg); O = the most
    extreme confirmed opposite-side pivot strictly between M and A.
    No O means A does not end a directional leg. Confirmed pivots only;
    plain comparison, no threshold. Returns (O index, valid).
    """

    def beyond(price):
        return price > anchor_price if side == "high" else price < anchor_price

    def points(source):
        return [
            (point["index"], float(point["price"]))
            for point in (source or [])
            if (
                isinstance(point, dict)
                and point.get("index") is not None
                and point.get("price") is not None
            )
        ]

    previous_beyond = [
        index
        for index, price in points(same_points)
        if index < anchor_index and beyond(price)
    ]

    leg_start = max(previous_beyond) if previous_beyond else None

    leg_opposite = [
        (index, price)
        for index, price in points(opposite_points)
        if (
            index < anchor_index
            and (leg_start is None or index > leg_start)
        )
    ]

    if not leg_opposite or secondary_price is None:
        return None, False

    origin_index, origin_price = (
        min(leg_opposite, key=lambda item: item[1])
        if side == "high"
        else max(leg_opposite, key=lambda item: item[1])
    )

    return origin_index, (
        abs(float(anchor_price) - origin_price)
        > abs(float(secondary_price) - float(anchor_price))
    )


def _confirmed_plateau_reversal(side, first, stop, candles, current_index):
    """Last contact of the first confirmed equal-price extremum plateau.

    Owner rule: use the latest equal low (mirrored equal high) in a
    contiguous plateau, not the earliest. This avoids leaving the later
    equal low below a rising lower ray, or the later equal high above a
    falling upper ray.

    Local evidence only: never inserts a structural pivot or creates a
    line anchor. The whole plateau and both strict neighborhoods must
    be closed, and confirmation must precede the next same-side swing.
    """
    from .triangle_boundaries import PIVOT_LEFT, PIVOT_RIGHT

    if candles is None or current_index is None or side not in ("high", "low"):
        return None
    if not 0 <= current_index < len(candles) or side not in candles.columns:
        return None
    from pivots import confirmed_equal_extrema
    values = candles[side].iloc[:current_index+1].to_numpy(dtype=float)
    # The complete plateau must begin inside the requested episode.
    for p in confirmed_equal_extrema(values, side, PIVOT_LEFT, PIVOT_RIGHT):
        j = p["index"]
        i = j
        while i > 0 and values[i-1] == values[j]:
            i -= 1
        if first <= i and j+PIVOT_RIGHT < stop:
            return j, p["price"]
    return None


def _countertrend_start_witness(side, a, pa, b, pb, same, opposite, candles, current_index):
    """A proved intermediate countertrend pivot, not a universal impulse-size gate.

    Reuse the coarse impulse origin. Only reject A when a prior more extreme
    same-side pivot, a weaker incoming leg, continuation to a new opposite
    extreme B, and a confirmed contracting B/C/D episode all agree.
    No witness (including incomplete history) leaves the legacy gate intact.
    """
    if candles is None or a is None or b is None or pa is None or pb is None:
        return None
    other = "low" if side == "high" else "high"
    sign = 1 if side == "high" else -1
    def points(source):
        return sorted((p["index"], float(p["price"])) for p in (source or [])
                      if p.get("index") is not None and p.get("price") is not None
                      and p["index"] <= current_index)
    sp, op = points(same), points(opposite)
    pa, pb = float(pa), float(pb)
    if (a, pa) not in sp or (b, pb) not in op:
        return None
    if not any(i < a and sign * (p - pa) > 0 for i, p in sp):
        return None
    if next((i for i, _ in op if i > a), None) != b:
        return None
    origin, _ = _triangle_impulse_leg(side, a, pa, pb, same, opposite)
    if origin is None:
        return None
    po = dict(op).get(origin)
    if po is None or not (abs(pa-po) < abs(pb-pa) and sign * (pb-po) < 0):
        return None
    c = next(((i,p) for i,p in sp if i > b), None)
    if c is None:
        return None
    d = next(((i,p) for i,p in op if i > c[0]), None)
    if not sign * (c[1]-pb) > 0:
        return None
    # The strict pivot detector deliberately excludes equal-price turns.
    # Only when its next opposite point cannot even witness a reversal,
    # use a closed, strictly bounded plateau before the next same-side
    # swing. Do not substitute for a real but non-contracting reversal.
    if d is None or not sign * (c[1]-d[1]) > 0:
        next_same = next((i for i,_ in sp if i > c[0]), current_index+1)
        stop = min(next_same, d[0] if d is not None else current_index+1)
        d = _confirmed_plateau_reversal(other, c[0]+1, stop, candles, current_index)
    if (d is None or not sign * (c[1]-d[1]) > 0
            or not abs(d[1]-c[1]) < abs(c[1]-pb)):
        return None
    _, dominates = _triangle_impulse_leg(other, b, pb, c[1], opposite, same)
    if not dominates:
        return None
    # The new impulse terminal B must be the actual extreme through C.
    if not _is_leg_extreme(other, pb, a, c[0], candles, opposite):
        return None
    try:
        if any(float(candles.iloc[i][s]) != p for i,p,s in
               ((a,pa,side),(origin,po,other),(b,pb,other),
                (c[0],c[1],side),(d[0],d[1],other))):
            return None
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return b


def first_wave_extension_valid(upper_line, lower_line, highs, lows):
    """Recognize a confirmed extension of A->B, not an arbitrary skipped pivot.

    The chronological first anchor A is immutable. A later opposite anchor
    B can replace the nearest opposite pivot only if it strictly extends
    every earlier opposite contact, with an intervening confirmed counter
    pivot that never returns to A. Both anchors must be real confirmed
    pivots and the established coarse incoming leg must dominate A->B.
    The full evaluator additionally verifies the closed-candle extremes
    and the normal A/B/C contraction. No future pivots or new thresholds.
    """
    try:
        upper = (upper_line["anchor_index"], float(upper_line["anchor_price"]))
        lower = (lower_line["anchor_index"], float(lower_line["anchor_price"]))
    except (KeyError, TypeError, ValueError):
        return False
    if upper[0] == lower[0]:
        return False
    if upper[0] < lower[0]:
        a, b, side, same, opposite, sign = upper, lower, "high", highs, lows, -1
    else:
        a, b, side, same, opposite, sign = lower, upper, "low", lows, highs, 1
    same = same or []
    opposite = opposite or []
    def points(source):
        return [(p["index"], float(p["price"])) for p in source
                if isinstance(p, dict) and p.get("index") is not None
                and p.get("price") is not None]
    sp, op = points(same), points(opposite)
    if a not in sp or b not in op or sign * (b[1] - a[1]) <= 0:
        return False
    earlier = [(i, p) for i, p in op if a[0] < i < b[0]]
    if not earlier or any(sign * (b[1] - p) <= 0 for i, p in earlier):
        return False
    counter = [(i, p) for i, p in sp if a[0] < i < b[0]]
    if not any(min(i for i, _ in earlier) < i for i, _ in counter):
        return False
    if any(sign * (p - a[1]) <= 0 for _, p in counter):
        return False
    _, valid = _triangle_impulse_leg(side, a[0], a[1], b[1], same, opposite)
    return valid


def _confirmed_triangle_wick_extension(side, skipped, b, points, candles, end, current_index):
    """A dominant skipped outer contact and nested turns, replaced by a confirmed extreme.

    A triangle ray from the earlier contact cannot contain either wick,
    even at the horizontal limiting slope. Both bodies must stay inside
    that limit, and the new confirmed B must be the outer extreme.
    Not a general waiver for an isolated spike or a later unrelated swing.
    The caller has already established clean enclosing candidate rays.
    """
    from .triangle_boundaries import PIVOT_LEFT, PIVOT_RIGHT
    import math

    if not skipped or not 0 <= b-PIVOT_LEFT < b < b+PIVOT_RIGHT <= end <= current_index:
        return False
    col, sign = ("high", 1) if side == "upper" else ("low", -1)
    # The first outer contact must dominate all intermediate same-side
    # pivots. A smaller nested turn does not create a new outer boundary.
    # Prove impossibility against the most permissive horizontal limit.
    old = min(skipped, key=lambda p:p["index"])
    if any(p["index"] != old["index"] and sign*(float(p["price"])-float(old["price"])) >= 0
           for p in skipped):
        return False
    new = next((p for p in points if p["index"] == b), None)
    if new is None:
        return False
    try:
        i, price = old["index"], float(old["price"])
        new_price = float(new["price"])
        if not (0 <= i < b and math.isfinite(price) and math.isfinite(new_price)
                and price > 0 and sign*(new_price-price)>0):
            return False
        if float(candles[col].iloc[i]) != price or float(candles[col].iloc[b]) != new_price:
            return False
        # Independently verify the real closed 3/3 extreme, not merely a
        # candidate point. The neighboring excess is not a second pivot.
        neighborhood = candles[col].iloc[b-PIVOT_LEFT:b+PIVOT_RIGHT+1]
        if len(neighborhood) != PIVOT_LEFT+PIVOT_RIGHT+1 or any(
                not math.isfinite(float(v)) or sign*(new_price-float(v)) <= 0
                for j,v in enumerate(neighborhood,b-PIVOT_LEFT) if j != b):
            return False
        excess = []
        for j in range(i+1,end+1):
            row = candles.iloc[j]
            wick, o, c = float(row[col]), float(row.open), float(row.close)
            if not all(math.isfinite(v) and v>0 for v in (wick,o,c)):
                return False
            if sign*(o-price)>0 or sign*(c-price)>0:
                return False
            if sign*(wick-price)>0:
                excess.append(j)
        return excess == [b,b+1]
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return False


def _extension_has_outer_contour_evidence(upper_candidate, lower_candidate,
                                          highs, lows, candles, current_index):
    """Prove the earlier B cannot enclose this episode, not merely a worse fit.

    Hold the opposite boundary fixed. A converging upper ray cannot be
    steeper than the lower ray; a converging lower ray cannot be flatter
    than the upper ray. For a triangle the moved side also has its own
    required slope sign. The limiting slope is therefore the most outward
    possible ray through the skipped pivot, NOT a published boundary.
    A later structural contact within a multi-body breach run beyond that
    limit proves every admissible ray through the skipped pivot fails.
    For triangles, a confirmed replacement extreme with two adjacent
    excess wicks and no excess body can also disprove that limiting ray.
    Require the proposed two real rays to enclose all candles to their
    actual supporting END. No candle evidence, no exception to A/B.
    """
    if candles is None:
        return False
    upper, lower = upper_candidate["line"], lower_candidate["line"]
    try:
        ui, li = upper["anchor_index"], lower["anchor_index"]
        us, ls = upper["slope"], lower["slope"]
        end = max(p["index"] for candidate in (upper_candidate, lower_candidate)
                  for p in (candidate.get("points") or []))
    except (KeyError, TypeError, ValueError):
        return False
    if not (us < ls and ((us < 0 and ls < 0) or (0 < us and 0 < ls)
                         or (us < 0 < ls))):
        return False
    if end > current_index:
        return False
    if any(evaluate_strict_wedge_wicks(line, candles, side, end, current_index) != []
           for side, line in (("upper", upper), ("lower", lower))):
        return False
    if li < ui:
        side, a, b, points = "upper", li, ui, highs or []
        limit = 0 if us < 0 < ls else ls
    else:
        side, a, b, points = "lower", ui, li, lows or []
        limit = 0 if us < 0 < ls else us
    # Must contain a subsequent confirmed structural contact, not just
    # the new B or an isolated wick. Keep the existing ATR body measure.
    later = {p["index"] for p in points if b < p["index"] <= end}
    skipped = [p for p in points if a < p["index"] < b]
    if not later or not skipped:
        return False
    for p in skipped:
        i, price = p["index"], float(p["price"])
        bound = dict(anchor_index=i, slope=limit, intercept=price-limit*i)
        bound_upper, bound_lower = (bound, lower) if side == "upper" else (upper, bound)
        fit = evaluate_formation_body_fit(bound_upper, bound_lower, candles, end)
        if fit is None or not any(
                last >= max(first, b+1)+1
                and any(max(first, b+1) <= k <= last for k in later)
                for first, last in fit[side]["breach_runs"]):
            # Only triangles: the horizontal limiting ray also fails
            # when a confirmed replacement extreme and its adjacent
            # closed wick both exceed it. Keep the existing sustained-body
            # route unchanged, including its wedge behavior.
            return (us < 0 < ls
                    and first_wave_extension_valid(upper, lower, highs, lows)
                    and _confirmed_triangle_wick_extension(
                        side, skipped, b, points, candles, end, current_index))
    return True


def calculate_pair_metrics(
    upper_candidate,
    lower_candidate,
    current_index,
    highs=None,
    lows=None,
    candles=None
):
    """
    Собирает диагностические
    pair-level метрики.

    Метрики сходимости берутся
    из production compression engine.

    Не выполняет hard reject,
    кроме невозможности корректно
    вычислить сам набор метрик.
    """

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

    common_span = (
        current_index
        - common_start
    )

    if common_span <= 0:
        return None

    anchor_distance = abs(
        upper_anchor
        - lower_anchor
    )

    anchor_balance = (
        1.0
        - min(
            anchor_distance
            / max(
                common_span,
                1
            ),
            1.0
        )
    )

    upper_structure_span = (
        upper_line.get(
            "structure_span",
            0
        )
    )

    lower_structure_span = (
        lower_line.get(
            "structure_span",
            0
        )
    )

    shared_structure_span = min(
        upper_structure_span,
        lower_structure_span
    )

    pair_compression = calculate_compression(
        upper_line,
        lower_line,
        common_start,
        current_index
    )

    if pair_compression is None:
        return None

    signed_start_width = (
        line_value(
            upper_line,
            common_start
        )
        -
        line_value(
            lower_line,
            common_start
        )
    )

    signed_current_width = (
        line_value(
            upper_line,
            current_index
        )
        -
        line_value(
            lower_line,
            current_index
        )
    )

    boundary_order_valid = (
        signed_start_width > 0
        and signed_current_width > 0
    )

    boundary_crossed = (
        signed_start_width > 0
        and signed_current_width <= 0
    )

    true_converging = (
        boundary_order_valid
        and signed_current_width
        < signed_start_width
    )

    convergence_metrics = (
        calculate_convergence_metrics(
            upper_line,
            lower_line,
            common_start,
            current_index
        )
    )

    if convergence_metrics is None:
        return None

    #
    # Anchor Sequence
    #

    upper_slope = upper_line.get(
        "slope",
        0
    )

    lower_slope = lower_line.get(
        "slope",
        0
    )

    anchor_family = "unknown"
    primary_anchor = None
    secondary_anchor = None
    expected_secondary_index = None
    sequence_valid = False
    extended_first_wave = False
    extension_outer_contour_valid = None
    countertrend_start_witness = None

    if (
        upper_slope > 0
        and lower_slope > 0
    ):

        anchor_family = "rising"

    elif (
        upper_slope < 0
        and lower_slope < 0
    ):

        anchor_family = "falling"

    elif (
        upper_slope < 0
        and lower_slope > 0
    ):

        anchor_family = "triangle"

    if anchor_family in (
        "rising",
        "falling",
        "triangle"
    ):

        #
        # Universal wedge anchor rule (owner authority; see
        # DOCUMENTS/SCANNER_GEOMETRY_CURRENT_COURSE.md): the first
        # anchor is the extreme ending the preceding directional
        # impulse, the second anchor is the next meaningful, confirmed
        # pivot on the opposite side of that SAME local episode.
        # Rising vs falling shape must never decide which anchor came
        # first -- only the anchors' own chronological order does.
        #
        # G-TRI-3: Triangle Compression uses the same local-episode rule.
        # A triangle anchored on a pivot from before the impulse-ending
        # extreme (owner cases KAS/LIT/MANA, PR #478/#479) is not a local
        # formation; the anchors' chronological order still decides the
        # impulse direction, so no lower-before-upper ban is introduced.
        #

        opposite_points = []
        same_points = []
        primary_side = None
        primary_price = None
        secondary_price = None

        if upper_anchor < lower_anchor:

            # Preceding impulse UP: terminal HIGH (upper anchor) first,
            # next confirmed LOW (lower anchor) second.

            primary_anchor = upper_anchor
            secondary_anchor = lower_anchor
            opposite_points = lows
            same_points = highs
            primary_side = "high"
            primary_price = upper_line.get("anchor_price")
            secondary_price = lower_line.get("anchor_price")

        elif lower_anchor < upper_anchor:

            # Preceding impulse DOWN: terminal LOW (lower anchor)
            # first, next confirmed HIGH (upper anchor) second.

            primary_anchor = lower_anchor
            secondary_anchor = upper_anchor
            opposite_points = highs
            same_points = lows
            primary_side = "low"
            primary_price = lower_line.get("anchor_price")
            secondary_price = upper_line.get("anchor_price")

        # Equal anchor indices: no chronological first anchor exists;
        # primary_anchor stays None and the pair fails below.

        if primary_anchor is not None:

            next_opposite = sorted(
                point["index"]
                for point in (opposite_points or [])
                if (
                    isinstance(point, dict)
                    and point.get("index") is not None
                    and point["index"] > primary_anchor
                )
            )

            expected_secondary_index = (
                next_opposite[0]
                if next_opposite
                else None
            )

        # Default: the next confirmed opposite-side pivot. A later B is
        # allowed only with shared evidence of an extending first wave.
        if (secondary_anchor != expected_secondary_index
                and first_wave_extension_valid(upper_line, lower_line, highs, lows)):
            extended_first_wave = True

        # Do not let a later pivot mask an earlier, more extreme candle.
        # Pivots establish the extension; closed candle prices attest it.
        extension_terminal = not extended_first_wave or _is_leg_extreme(
            "low" if primary_side == "high" else "high",
            float(secondary_price), primary_anchor, secondary_anchor,
            candles, opposite_points
        )
        if extended_first_wave:
            extension_outer_contour_valid = _extension_has_outer_contour_evidence(
                upper_candidate, lower_candidate, highs, lows, candles, current_index
            )
            # The proposed extension is not the expected structural B
            # until its terminal extreme and enclosing contour are proven.
            if extension_terminal and extension_outer_contour_valid:
                expected_secondary_index = secondary_anchor

        # The first anchor must END the preceding impulse: the impulse leg
        # starts at the last confirmed opposite-side pivot before it and
        # reverses into the second anchor, so no price on the first
        # anchor's side within that leg may exceed it. Strict price
        # comparison only -- no new threshold. Without a confirmed origin
        # the impulse is not established and the pair fails closed.
        # NOT covered: whether that leg is the directional impulse or only
        # a counter-trend swing (e.g. a lower high after a higher peak);
        # separating them needs an owner-defined swing criterion.

        impulse_origin_index = None
        first_anchor_terminal = False

        if (
            primary_anchor is not None
            and secondary_anchor is not None
            and primary_price is not None
        ):

            earlier_opposite = [
                point["index"]
                for point in (opposite_points or [])
                if (
                    isinstance(point, dict)
                    and point.get("index") is not None
                    and point["index"] < primary_anchor
                )
            ]

            if earlier_opposite:

                impulse_origin_index = max(earlier_opposite)

                first_anchor_terminal = _is_leg_extreme(
                    primary_side,
                    float(primary_price),
                    impulse_origin_index,
                    secondary_anchor,
                    candles,
                    same_points,
                    end_price=secondary_price
                )

        # Owner criterion for first anchor A (second anchor B, C = the next
        # confirmed pivot on A's side after B):
        #     abs(P[C] - P[B]) < abs(P[B] - P[A])
        # i.e. the second wave B->C is shorter than the first wave A->B.
        # This compares wave lengths only; it is NOT a ban on C passing
        # A's price (whether A ended the impulse is the separate
        # first_anchor_terminal check above). Otherwise A did
        # not end the impulse and is the wrong start; other pairs in the
        # pool are still evaluated under the same rule. Unconfirmed C:
        # the wedge is not confirmed.

        third_pivot_index = None
        swing_contraction_valid = False

        if (
            secondary_anchor is not None
            and primary_price is not None
            and secondary_price is not None
        ):

            later_same = sorted(
                (point["index"], float(point["price"]))
                for point in (same_points or [])
                if (
                    isinstance(point, dict)
                    and point.get("index") is not None
                    and point.get("price") is not None
                    and point["index"] > secondary_anchor
                )
            )

            if later_same:

                third_pivot_index, third_price = later_same[0]

                swing_contraction_valid = (
                    abs(third_price - float(secondary_price))
                    < abs(float(secondary_price) - float(primary_price))
                )

        # TRI-START: a triangle's first anchor must end the coarse
        # directional leg (not merely the micro-leg from the last opposite
        # pivot), so a rally's origin cannot pose as the end of a DOWN
        # impulse. Wedges are unchanged.

        impulse_leg_origin_index = None
        impulse_leg_valid = True

        if anchor_family == "triangle":

            impulse_leg_valid = False

            if (
                primary_anchor is not None
                and primary_price is not None
            ):

                impulse_leg_origin_index, impulse_leg_valid = _triangle_impulse_leg(
                    primary_side,
                    primary_anchor,
                    float(primary_price),
                    secondary_price,
                    same_points,
                    opposite_points
                )

        # A/B/C alone can accept a small countertrend leg inside the
        # preceding directional impulse. Reject only a proven continuation
        # and already confirmed subsequent contracting episode, not all
        # wedges whose coarse incoming leg is shorter than A->B.
        if (anchor_family in ("rising", "falling")
                and first_anchor_terminal and swing_contraction_valid
                and not extended_first_wave):
            countertrend_start_witness = _countertrend_start_witness(
                primary_side, primary_anchor, primary_price, secondary_anchor,
                secondary_price, same_points, opposite_points, candles, current_index
            )

        # TRI-WAVE-1: a triangle's first wave A->B is one swing -- A and B
        # are adjacent opposite-type confirmed pivots, so no confirmed pivot
        # on A's side lies strictly between them (owner case KERNELUSDT 5m:
        # LOW152 splits LOW108 -> HIGH164). Confirmed pivots only, no
        # threshold. Wedges are unchanged.

        first_wave_split_index = None
        first_wave_single = True

        if anchor_family == "triangle":

            first_wave_single = False

            if (
                primary_anchor is not None
                and secondary_anchor is not None
            ):

                split = sorted(
                    point["index"]
                    for point in (same_points or [])
                    if (
                        isinstance(point, dict)
                        and point.get("index") is not None
                        and primary_anchor < point["index"] < secondary_anchor
                    )
                )

                first_wave_split_index = split[0] if split else None
                first_wave_single = not split

        sequence_valid = (
            secondary_anchor is not None
            and secondary_anchor
            == expected_secondary_index
            and first_anchor_terminal
            and swing_contraction_valid
            and impulse_leg_valid
            and (first_wave_single or extended_first_wave)
            and extension_terminal
            and (not extended_first_wave or extension_outer_contour_valid)
        )
        # Only a candidate that passed every preexisting sequence gate can
        # supply countertrend comparison evidence. The witness is not admission.
        if not sequence_valid:
            countertrend_start_witness = None
        sequence_valid = sequence_valid and countertrend_start_witness is None

    else:

        impulse_origin_index = None
        first_anchor_terminal = None
        third_pivot_index = None
        swing_contraction_valid = None
        impulse_leg_origin_index = None
        impulse_leg_valid = None
        first_wave_split_index = None
        first_wave_single = None

    anchor_sequence = {
        "family":
            anchor_family,

        "primary_anchor":
            primary_anchor,

        "secondary_anchor":
            secondary_anchor,

        "expected_secondary_index":
            expected_secondary_index,

        "impulse_origin_index":
            impulse_origin_index,

        "first_anchor_terminal":
            first_anchor_terminal,

        "third_pivot_index":
            third_pivot_index,

        "swing_contraction_valid":
            swing_contraction_valid,

        "impulse_leg_origin_index":
            impulse_leg_origin_index,

        "impulse_leg_valid":
            impulse_leg_valid,

        "first_wave_split_index":
            first_wave_split_index,

        "first_wave_single":
            first_wave_single,

        "countertrend_start_witness":
            countertrend_start_witness,

        "extended_first_wave":
            extended_first_wave,

        "extension_outer_contour_valid":
            extension_outer_contour_valid,

        "valid":
            sequence_valid
    }

    return {
        "common_start":
            common_start,

        "common_span":
            common_span,

        "anchor_distance":
            anchor_distance,

        "anchor_balance":
            anchor_balance,

        "shared_structure_span":
            shared_structure_span,

        "start_width":
            pair_compression.get(
                "start_width"
            ),

        "current_width":
            pair_compression.get(
                "end_width"
            ),

        "compression_percent":
            pair_compression.get(
                "compression_percent"
            ),

        "is_converging":
            pair_compression.get(
                "is_compressing",
                False
            ),

        "signed_start_width":
            signed_start_width,

        "signed_current_width":
            signed_current_width,

        "boundary_order_valid":
            boundary_order_valid,

        "boundary_crossed":
            boundary_crossed,

        "true_converging":
            true_converging,

        "anchor_sequence":
            anchor_sequence,

        **convergence_metrics
    }