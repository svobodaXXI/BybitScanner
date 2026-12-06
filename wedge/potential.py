"""
wedge.potential

?????? ???????????? ?????????? ????????.

?? ????????:
- ????????? ??????????????? ??????????;
- ???????? ????????;
- ?????? score.

??????? ???????? ?? ????????????? ??????
????????? ? ?? ????? ????????? ?????.
"""


def calculate_potential_move(
    pattern,
    geometry
):
    """
    ?????????? ????????????? ??? ????????? ? ?????????.

    ???????:

        start_width / reference_price * 100

    ??? Falling Wedge ??????????? UP.
    ??? Rising Wedge ??????????? DOWN.
    """

    if not isinstance(geometry, dict):
        return None

    pair_metrics = (
        geometry.get("pair_metrics")
        or {}
    )

    if pattern in ("Ascending Triangle", "Descending Triangle"):
        from math import isfinite

        sign = 1 if pattern == "Ascending Triangle" else -1
        family = "ascending_triangle" if sign == 1 else "descending_triangle"
        level_key = "resistance" if sign == 1 else "support"
        seq = pair_metrics.get("anchor_sequence") or {}
        if seq.get("family") != family or not seq.get("valid"):
            return None
        try:
            height = float(seq["first_wave_height"])
            level = float(seq[level_key])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not (isfinite(height) and isfinite(level) and height > 0 and level > 0):
            return None
        target = level+sign*height
        if target <= 0:
            return None
        percent = round(100.0 * height / level, 2)
        return dict(percent=percent, signed_percent=sign*percent,
                    direction="UP" if sign == 1 else "DOWN",
                    method="FIRST_WAVE_HEIGHT", first_wave_height=height,
                    geometric_target=target, **{level_key: level})

    start_width = pair_metrics.get(
        "start_width"
    )

    reference_price = pair_metrics.get(
        "reference_price"
    )

    if (
        start_width is None
        or reference_price is None
        or reference_price == 0
    ):
        return None

    potential_percent = (
        abs(float(start_width))
        / abs(float(reference_price))
        * 100.0
    )

    if pattern == "Falling Wedge":

        direction = "UP"
        signed_percent = potential_percent

    elif pattern == "Rising Wedge":

        direction = "DOWN"
        signed_percent = -potential_percent

    elif pattern == "Triangle Compression":

        # Breakout direction is not yet confirmed for a triangle, so the
        # potential is reported as a symmetric +/-X% around the current
        # price instead of a single signed value.
        direction = "SYMMETRIC"
        signed_percent = None

    else:

        return None

    return {
        "percent":
            round(
                potential_percent,
                2
            ),

        "signed_percent":
            round(
                signed_percent,
                2
            ) if signed_percent is not None else None,

        "direction":
            direction,

        "method":
            "STRUCTURE_START_WIDTH"
    }
