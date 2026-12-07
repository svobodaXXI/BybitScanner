"""Five-anchor H&S geometry primitive (#1640), not a Scanner signal.

Find the latest five consecutive swings on a closed prefix, or validate a supplied tuple.
Reuses existing pivot provenance and anchor-line fitting. Reversal context,
locality, shoulder similarity, signal publication and execution are separate
unfinished integration requirements. No order or TAKE authority.
"""
from fractions import Fraction
from math import isfinite

from .triangle_boundaries import PIVOT_RIGHT, local_alternation_pivots
from .trendline import fit_anchor_trendline
from .swing_segments import swing_segments


def _evaluate_head_shoulders(candles, current_index, anchors, *, direction, pivots=None):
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
        highs, lows = (pivots if pivots is not None else
                       local_alternation_pivots(frame, current_index, include_equal=True))
        native = {
            side: {p["index"]: Fraction(str(float(p["price"]))) for p in points}
            for side, points in (("high", highs), ("low", lows))
        }
        if any(native[side].get(i) != price or i in native[
                "low" if side == "high" else "high"]
                for i, side, price in zip(indices, sides, prices)):
            return None
        # A supplied tuple must be consecutive in one unambiguous segment,
        # not a selection of otherwise genuine but skipped intermediate swings.
        if not any([point["index"] for _, point in segment[start:start + 5]] == indices
                   for segment in swing_segments(highs, lows)
                   for start in range(len(segment) - 4)):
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


def evaluate_head_shoulders(candles, current_index, anchors, *, direction):
    """Validate supplied consecutive native anchors against their closed prefix."""
    return _evaluate_head_shoulders(candles, current_index, anchors, direction=direction)


def find_head_shoulders(candles, current_index, *, max_span):
    """Latest newly confirmed five-swing candidate; no historical rediscovery.

    max_span is supplied by the owning geometry context, not a new pattern
    threshold. A caller must still establish trend, similarity and delivery
    policy. This is geometry only; never authorizes a signal or order.
    """
    if (type(current_index) is not int or type(max_span) is not int
            or max_span <= 0 or candles is None
            or not 0 <= current_index < len(candles)
            or not {"open", "high", "low", "close"}.issubset(candles.columns)):
        return None
    frame = candles.iloc[:current_index + 1]
    try:
        # Pivot routine drops missing values; refuse them before index identity
        # can shift. Full physical OHLC validation remains in the evaluator.
        if frame[["open", "high", "low", "close"]].isna().any().any():
            return None
        pivots = local_alternation_pivots(frame, current_index, include_equal=True)
        for segment in swing_segments(*pivots):
            if len(segment) < 5:
                continue
            tail = segment[-5:]
            anchors = [point for _, point in tail]
            if (anchors[-1]["index"] + PIVOT_RIGHT != current_index
                    or anchors[-1]["index"] - anchors[0]["index"] > max_span):
                continue
            direction = "SHORT" if tail[0][0] == "high" else "LONG"
            return _evaluate_head_shoulders(frame, current_index, anchors,
                                            direction=direction, pivots=pivots)
    except (TypeError, ValueError, KeyError, ArithmeticError, IndexError):
        return None
    return None


def build_head_shoulders_snapshot(signal_id, symbol, timeframe, geometry, candles, *, now_ms):
    """Use the existing Editor snapshot schema for exact native M5 evidence.

    No live reconstruction, target/stop policy or admission authority. Require
    the exact geometry of the newly confirmed closed source prefix.
    """
    from signal_geometry_snapshot import validate_snapshot

    if (str(timeframe) != "5" or type(now_ms) is not int
            or not isinstance(signal_id, str) or not signal_id
            or not isinstance(symbol, str) or not symbol
            or not isinstance(geometry, dict)):
        return None
    try:
        end = geometry["current_index"]
        anchors = geometry["anchors"]
        if (type(end) is not int or not 0 <= end < len(candles)
                or anchors[-1]["index"] + PIVOT_RIGHT != end):
            return None
        # The producer may only freeze the detector's exact, consecutive
        # anchors on the same closed candles; do not refit a supplied ray.
        if evaluate_head_shoulders(candles, end, anchors,
                                   direction=geometry["direction"]) != geometry:
            return None
        bars = []
        for row in candles.iloc[:end + 1].itertuples(index=False):
            timestamp = int(row.time)
            if (isinstance(row.time, bool) or timestamp != row.time
                    or timestamp < 0 or timestamp % 300000
                    or timestamp + 300000 > now_ms
                    or (bars and timestamp - bars[-1]["open_time_ms"] != 300000)):
                return None
            bars.append(dict(open_time_ms=timestamp, open=float(row.open),
                             high=float(row.high), low=float(row.low), close=float(row.close)))
        def source_anchor(point):
            return dict(bar_open_time_ms=bars[point["index"]]["open_time_ms"],
                        price=float(point["price"]))
        points = [source_anchor(p) for p in anchors]
        boundaries = [dict(boundary_id="head_shoulders_neckline", kind="ray",
                           anchors=[points[1], points[3]])]
        boundaries.extend(dict(boundary_id=f"head_shoulders_leg_{i+1}", kind="segment",
                               anchors=[points[i], points[i+1]]) for i in range(4))
        payload = dict(schema_version=1, signal_id=signal_id, symbol=symbol,
                       timeframe="5", bars=bars, boundaries=boundaries)
        validate_snapshot(payload, candidate_id=signal_id, symbol=symbol, timeframe="5")
        return payload
    except (TypeError, ValueError, KeyError, ArithmeticError, IndexError, AttributeError):
        return None
