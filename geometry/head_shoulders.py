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


def _preceding_trend_context(previous, left_shoulder, shoulder_side, sign):
    """Descriptive causal evidence; not an admission threshold.

    Compare the last two preceding extrema on each side in the same
    unambiguous segment and the left shoulder against the previous same-side
    extremum. Missing context is UNKNOWN, not a fabricated adverse trend.
    """
    same = [p for side, p in previous if side == shoulder_side][-2:]
    opposite = [p for side, p in previous if side != shoulder_side][-2:]
    evidence = sorted(same + opposite, key=lambda p: p["index"])
    status = "UNKNOWN"
    if len(same) == len(opposite) == 2:
        movements = (
            float(same[1]["price"]) - float(same[0]["price"]),
            float(opposite[1]["price"]) - float(opposite[0]["price"]),
            float(left_shoulder["price"]) - float(same[1]["price"]),
        )
        status = "ALIGNED" if all(sign * value > 0 for value in movements) else "MIXED"
    return {
        "status": status,
        "anchors": [{"index": p["index"], "price": float(p["price"]), "type": p["type"]}
                    for p in evidence],
    }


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
        matches = [(segment, start)
                   for segment in swing_segments(highs, lows)
                   for start in range(len(segment) - 4)
                   if [point["index"] for _, point in segment[start:start + 5]] == indices]
        if len(matches) != 1:
            return None
        segment, start = matches[0]
        prior = _preceding_trend_context(segment[:start], anchors[0], sides[0], sign)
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
            "preceding_trend_context": prior,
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


def find_head_shoulders_confirmations(
    candles, *, previous_source_time_ms, previous_source_ohlc, now_ms, max_span,
):
    """Recover confirmations on contiguous closed prefixes after a known cursor.

    Return a tuple (possibly empty), or None for unproven continuity. The
    caller owns the previous successfully processed source bar, max_span,
    deduplication, current eligibility and delivery time. No cold-start
    history discovery, entry replay or claim of historical availability.
    Each result retains its own original confirmation index; later candles
    must never be used to refit it or pretend it was published earlier.
    """
    columns = ["open", "high", "low", "close"]
    if (type(previous_source_time_ms) is not int
            or type(now_ms) is not int or type(max_span) is not int
            or max_span <= 0 or candles is None or len(candles) == 0
            or not set(["time", *columns]).issubset(candles.columns)
            or not isinstance(previous_source_ohlc, (list, tuple))
            or len(previous_source_ohlc) != 4):
        return None
    try:
        times = []
        for raw in candles["time"]:
            timestamp = int(raw)
            if (isinstance(raw, bool) or timestamp != raw or timestamp < 0
                    or timestamp % 300000 or timestamp + 300000 > now_ms
                    or (times and timestamp - times[-1] != 300000)):
                return None
            times.append(timestamp)
        rows = [tuple(float(x) for x in row) for row in
                candles[columns].itertuples(index=False, name=None)]
        if any(not all(isfinite(x) and x > 0 for x in row)
               or row[2] > min(row[0], row[3]) or row[1] < max(row[0], row[3])
               for row in rows):
            return None
        previous = times.index(previous_source_time_ms)
        if rows[previous] != tuple(float(x) for x in previous_source_ohlc):
            return None
        results = []
        for cutoff in range(previous + 1, len(times)):
            geometry = find_head_shoulders(candles, cutoff, max_span=max_span)
            if geometry is not None:
                results.append(geometry)
        return tuple(results)
    except (TypeError, ValueError, KeyError, ArithmeticError, IndexError, AttributeError):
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


def build_head_shoulders_source(signal_id, symbol, timeframe, geometry, candles, *, now_ms):
    """Native source facts for the existing Scanner-to-Robot handoff.

    The one-neckline family has no wedge apex. This adapter does not invent
    a second line or mark a signal approved/executable. Quality and trading
    owners must complete the common capability, admission and lifecycle path.
    """
    from copy import deepcopy
    from scanner_geometry_cursor import (
        ScannerGeometryCursorError, build_scanner_geometry_cursor_anchor,
    )

    snapshot = build_head_shoulders_snapshot(
        signal_id, symbol, timeframe, geometry, candles, now_ms=now_ms)
    if snapshot is None:
        return None
    try:
        index = geometry["current_index"]
        source_time = snapshot["bars"][-1]["open_time_ms"]
        anchor_times = [snapshot["bars"][p["index"]]["open_time_ms"]
                        for p in geometry["anchors"]]
        direction = geometry["direction"]
        return {
            "symbol": symbol,
            "pattern": "Head and Shoulders" if direction == "SHORT"
                       else "Inverse Head and Shoulders",
            "timeframe": "5",
            "scanner_source_timeframe": "5",
            "scanner_source_candle_time_ms": source_time,
            "scanner_formation_id": ":".join(map(str, anchor_times)),
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=index, source_candle_time_ms=source_time, timeframe="1"),
            "geometry": deepcopy(geometry),
            "geometry_snapshot": snapshot,
        }
    except (ScannerGeometryCursorError, KeyError, TypeError, ValueError, IndexError):
        return None


def validate_head_shoulders_source(source):
    """Revalidate persisted source facts using only the original frozen bars.

    Intended for an immutable source integrity boundary, not a per-print
    operation. This proves internal geometric consistency, not external
    source authenticity, current market evidence, admission or execution.
    Other Scanner envelope fields remain the responsibility of their owners.
    """
    from pandas import DataFrame
    from signal_geometry_snapshot import canonical_bytes, validate_snapshot

    try:
        if not isinstance(source, dict):
            return False
        snapshot = source["geometry_snapshot"]
        symbol = source["symbol"]
        signal_id = snapshot["signal_id"]
        validate_snapshot(snapshot, candidate_id=signal_id, symbol=symbol, timeframe="5")
        bars = snapshot["bars"]
        frame = DataFrame(bars).rename(columns={"open_time_ms": "time"})
        # The frozen source cutoff is the last original M5 bar's close.
        # This is not a new wall-clock attestation or historical event receipt.
        cutoff_ms = bars[-1]["open_time_ms"] + 300000
        rebuilt = build_head_shoulders_source(
            signal_id, symbol, source["timeframe"], source["geometry"],
            frame, now_ms=cutoff_ms)
        if rebuilt is None:
            return False
        return canonical_bytes({key: source[key] for key in rebuilt}) == canonical_bytes(rebuilt)
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError):
        return False


def head_shoulders_source_eligible(source):
    """Owner-approved M5 geometry/availability gate, not entry authority.

    Reuse the common locality ceiling on the actual frozen source prefix.
    Shoulder mismatch, slope and preceding trend are descriptive; no score
    or unapproved similarity threshold is introduced.
    """
    from geometry.engine import GEOMETRY_MAX_STRUCTURE_SPAN_RATIO

    if not validate_head_shoulders_source(source):
        return False
    geometry = source["geometry"]
    anchors = geometry["anchors"]
    bars = source["geometry_snapshot"]["bars"]
    max_span = round(len(bars) * GEOMETRY_MAX_STRUCTURE_SPAN_RATIO)
    if anchors[-1]["index"] - anchors[0]["index"] > max_span:
        return False
    available = bars[-1]["open_time_ms"] + 300000
    projection = head_shoulders_exact_measured_projection(source, available)
    if projection is None:
        return False
    close = Fraction(str(bars[-1]["close"]))
    neck = projection["neckline_price"]
    return close <= neck if geometry["direction"] == "LONG" else close >= neck


def _neckline_fraction(source, at_ms):
    """Exact immutable E2/E4 ray in source timestamp coordinates."""
    if type(at_ms) is not int:
        return None
    ray = source["geometry_snapshot"]["boundaries"][0]
    if ray["boundary_id"] != "head_shoulders_neckline" or ray["kind"] != "ray":
        return None
    a, b = ray["anchors"]
    start, end = a["bar_open_time_ms"], b["bar_open_time_ms"]
    if (type(start) is not int or type(end) is not int
            or not 0 <= start < end <= at_ms
            or (end-start) % 300000):
        return None
    p, q = (Fraction(str(x["price"])) for x in (a, b))
    if p <= 0 or q <= 0:
        return None
    return p + (q-p) * Fraction(at_ms-start, end-start)


def frozen_head_shoulders_neckline_query(source):
    """Validate once and detach the exact one-neck ray from its source.

    Return (direction, query) for observations no earlier than source
    availability. Expiry, admission and current market authority are not
    established by this geometry helper.
    """
    from copy import deepcopy

    if not validate_head_shoulders_source(source):
        return None
    direction = source["geometry"]["direction"]
    cutoff = source["scanner_source_candle_time_ms"] + 300000
    frozen = {"geometry_snapshot": {"boundaries": [
        deepcopy(source["geometry_snapshot"]["boundaries"][0])
    ]}}

    def query(at_ms):
        if type(at_ms) is not int or at_ms < cutoff:
            return None
        price = _neckline_fraction(frozen, at_ms)
        return price if price is not None and price > 0 else None

    return direction, query


def head_shoulders_neckline_price(source, at_ms):
    """Exact source-ray price in timestamp coordinates, never a refit.

    The timestamp must not predate the second neckline contact. Caller owns
    the executable event, freshness, and expiration checks.
    """
    try:
        price = _neckline_fraction(source, at_ms)
        if price is None:
            return None
        value = float(price)
        return value if value > 0 and isfinite(value) else None
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def head_shoulders_exact_measured_projection(source, at_ms):
    """Geometric measured move from the frozen neck at a given timestamp.

    Input is the already validated frozen source, not a live receipt. Measure
    head height vertically at E3, translate that height to the supplied time.
    No rounding to ticks, STOP, TAKE, fill, lifecycle or entry authority.
    """
    try:
        direction = source["geometry"]["direction"]
        if direction not in ("SHORT", "LONG") or type(at_ms) is not int:
            return None
        sign = 1 if direction == "SHORT" else -1
        if source["pattern"] != ("Head and Shoulders" if sign == 1
                                 else "Inverse Head and Shoulders"):
            return None
        snapshot = source["geometry_snapshot"]
        source_time = source["scanner_source_candle_time_ms"]
        if (source["scanner_source_timeframe"] != "5" or snapshot["timeframe"] != "5"
                or type(source_time) is not int
                or snapshot["bars"][-1]["open_time_ms"] != source_time
                or at_ms < source_time + 300000):
            return None
        ray, _, incoming, outgoing, _ = snapshot["boundaries"]
        if (incoming["boundary_id"] != "head_shoulders_leg_2"
                or outgoing["boundary_id"] != "head_shoulders_leg_3"
                or incoming["kind"] != "segment" or outgoing["kind"] != "segment"):
            return None
        a, b = ray["anchors"]
        left, head = incoming["anchors"]
        repeated_head, right = outgoing["anchors"]
        if left != a or right != b or head != repeated_head:
            return None
        ta, th, tb = (p["bar_open_time_ms"] for p in (a, head, b))
        if not (type(th) is int and ta < th < tb and (th-ta) % 300000 == 0):
            return None
        p, q, h = (Fraction(str(x["price"])) for x in (a, b, head))
        if min(p, q, h) <= 0:
            return None
        head_neck = p + (q-p)*Fraction(th-ta, tb-ta)
        height = sign*(h-head_neck)
        neck = _neckline_fraction(source, at_ms)
        if neck is None or neck <= 0 or height <= 0:
            return None
        # The detector's stored height must describe this same frozen E3.
        if float(height) != source["geometry"]["head_height"]:
            return None
        target = neck - sign*height
        if target <= 0:
            return None
        values = [float(x) for x in (neck, height, target)]
        if not all(isfinite(x) and x > 0 for x in values):
            return None
        return dict(direction=direction, at_ms=at_ms, neckline_price=neck,
                    head_height=height, geometric_target=target)
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError):
        return None


def head_shoulders_measured_projection(source, at_ms):
    """Preserve the existing descriptive float projection for geometry consumers."""
    result = head_shoulders_exact_measured_projection(source, at_ms)
    if result is None:
        return None
    return {**result, **{key: float(result[key]) for key in
            ("neckline_price", "head_height", "geometric_target")}}
