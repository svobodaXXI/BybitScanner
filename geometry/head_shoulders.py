"""Five-anchor H&S geometry primitive (#1640), not a Scanner signal.

The caller supplies one ordered consecutive swing tuple on a closed prefix.
Reuses existing pivot provenance and anchor-line fitting. Reversal context,
locality, shoulder similarity, signal publication and execution are separate
unfinished integration requirements. No order or TAKE authority.
"""
from fractions import Fraction
from math import isfinite

from .triangle_boundaries import PIVOT_RIGHT, local_alternation_pivots
from .trendline import fit_anchor_trendline


def evaluate_head_shoulders(candles, current_index, anchors, *, direction):
    """Validate supplied native five-swing geometry; return metrics or None."""
    if direction not in ("SHORT", "LONG") or type(current_index) is not int:
        return None
    if (candles is None or not 0 <= current_index < len(candles)
            or not {"open", "high", "low", "close"}.issubset(candles.columns)):
        return None
    if not isinstance(anchors, (list, tuple)) or len(anchors) != 5:
        return None
    sign = 1 if direction == "SHORT" else -1
    try:
        if any(not isinstance(p, dict) or type(p.get("index")) is not int
               or isinstance(p.get("price"), bool) for p in anchors):
            return None
        indices = [p["index"] for p in anchors]
        sides = ["high", "low", "high", "low", "high"] if sign == 1 else [
            "low", "high", "low", "high", "low"]
        if (indices[0] < 0 or indices[-1] + PIVOT_RIGHT > current_index
                or any(a >= b for a, b in zip(indices, indices[1:]))
                or any(p.get("type") != side for p, side in zip(anchors, sides))):
            return None
        frame = candles.iloc[:current_index + 1]
        rows = [tuple(float(x) for x in row) for row in
                frame[["open", "high", "low", "close"]].itertuples(index=False, name=None)]
        if any(not all(isfinite(x) and x > 0 for x in row)
               or row[2] > min(row[0], row[3]) or row[1] < max(row[0], row[3])
               for row in rows):
            return None
        prices = [Fraction(str(float(p["price"]))) for p in anchors]
        highs, lows = local_alternation_pivots(frame, current_index, include_equal=True)
        native = {
            side: {p["index"]: Fraction(str(float(p["price"]))) for p in points}
            for side, points in (("high", highs), ("low", lows))
        }
        if any(native[side].get(i) != price or i in native[
                "low" if side == "high" else "high"]
                for i, side, price in zip(indices, sides, prices)):
            return None
        # Exact anchored rational comparisons avoid a rounded neckline making
        # an equal contact look like a breach.
        a, b = indices[1], indices[3]
        p, q = prices[1], prices[3]
        slope = (q - p) / (b - a)
        def neck(i):
            return p + slope * (i - a)
        if neck(indices[0]) <= 0 or neck(current_index) <= 0:
            return None
        left, head, right = (sign * (prices[j] - neck(indices[j])) for j in (0, 2, 4))
        if (left <= 0 or right <= 0 or head <= max(left, right)
                or sign * (prices[2] - prices[0]) <= 0
                or sign * (prices[2] - prices[4]) <= 0):
            return None
        if any(sign * (Fraction(str(rows[i][3])) - neck(i)) < 0
               for i in range(a, current_index + 1)):
            return None
        line = fit_anchor_trendline([anchors[1], anchors[3]])
        if line is None or not all(isfinite(line[k]) for k in ("slope", "intercept")):
            return None
        return {
            "direction": direction,
            "anchors": [{"index": i, "price": float(price), "type": side}
                        for i, price, side in zip(indices, prices, sides)],
            "neckline": line,
            "head_height": float(head),
            "shoulder_depths": [float(left), float(right)],
            "head_prominence_fraction": float((head - max(left, right)) / head),
            "shoulder_mismatch_fraction": float(abs(left - right) / head),
            "left_span": indices[2] - indices[0],
            "right_span": indices[4] - indices[2],
            "current_index": current_index,
        }
    except (TypeError, ValueError, KeyError, ArithmeticError, IndexError):
        return None
