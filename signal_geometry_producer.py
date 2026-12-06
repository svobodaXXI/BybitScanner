"""Convert real Geometry Engine v2 two-anchor lines to frozen signal coordinates.

No line fitting, interpolation or chart-PNG reverse engineering.
Only use the very same OHLC dataframe returned by the Scanner analysis.
"""
import time
from signal_geometry_snapshot import validate_snapshot

TIMEFRAME_MS = {"1": 60000, "5": 300000, "15": 900000,
                "60": 3600000, "D": 86400000}

def build_wedge_geometry_snapshot(signal_id, symbol, timeframe, geometry, candles, *, now_ms=None):
    if not isinstance(geometry, dict) or not hasattr(candles, "itertuples"):
        return None
    try:
        tf_ms = TIMEFRAME_MS[str(timeframe)]
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        rows = []
        for row in candles.itertuples(index=False):
            rows.append({
                "open_time_ms": int(row.time),
                "open": float(row.open), "high": float(row.high),
                "low": float(row.low), "close": float(row.close),
            })
        # Bybit kline returns the still-forming candle last. Keep closed candles
        # only; an anchor on a dropped candle fails the index check below.
        while rows and rows[-1]["open_time_ms"] + tf_ms > now:
            rows.pop()
        if not rows:
            return None
        boundaries = []
        for kind in ("upper", "lower"):
            line = geometry.get(kind + "_line")
            if not isinstance(line, dict):
                return None
            family = geometry.get("geometry_family")
            flat = ((kind == "upper" and family == "ascending_triangle")
                    or (kind == "lower" and family == "descending_triangle"))
            if flat and line.get("model") == "horizontal":
                a = line.get("anchor_index")
                seq = (geometry.get("pair_metrics") or {}).get("anchor_sequence") or {}
                level_key, wick = ("resistance", "high") if kind == "upper" else ("support", "low")
                level = float(line["anchor_price"])
                contacts = line.get("horizontal_contacts")
                if (seq.get("family") != family or not seq.get("valid")
                        or type(a) is not int or not 0 <= a < len(rows)
                        or line.get("slope") != 0 or line.get("intercept") != level
                        or seq.get(level_key) != level or rows[a][wick] != level
                        or not isinstance(contacts, list) or len(contacts) < 2):
                    return None
                previous = -1
                for point in contacts:
                    i = point["index"]
                    if (type(i) is not int or not a <= i < len(rows) or i <= previous
                            or float(point["price"]) != rows[i][wick]):
                        return None
                    previous = i
                if contacts[0]["index"] != a:
                    return None
                boundaries.append({"boundary_id": kind, "kind": "horizontal-ray",
                                   "anchors": [{"bar_open_time_ms": rows[a]["open_time_ms"],
                                                "price": level}]})
                continue
            if line.get("model") != "anchor":
                return None  # Regression line has no proven two source anchors.
            a, z = line.get("anchor_index"), line.get("second_index")
            if type(a) is not int or type(z) is not int or not 0 <= a < z < len(rows):
                return None
            boundaries.append({
                "boundary_id": kind, "kind": "ray",
                "anchors": [
                    {"bar_open_time_ms": rows[index]["open_time_ms"], "price": line[field]}
                    for index, field in ((a, "anchor_price"), (z, "second_price"))
                ],
            })
        payload = {
            "schema_version": 1, "signal_id": str(signal_id),
            "symbol": str(symbol), "timeframe": str(timeframe),
            "bars": rows, "boundaries": boundaries,
        }
        validate_snapshot(payload, candidate_id=str(signal_id),
                          symbol=str(symbol), timeframe=str(timeframe))
        return payload
    except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
        return None

def build_box_geometry_snapshot(signal_id, symbol, timeframe, formation, candles):
    """Frozen native Fibonacci grid for Box Telegram Editor.

    Uses the detector's actual A/B wick prices and source-time closed candles;
    no reconstruction from current market bars, PNG, or Robot trading plan.
    """
    if formation is None or not hasattr(candles, "itertuples"):
        return None
    try:
        end = int(formation.as_of_index)
        a, b = int(formation.anchor_start_index), int(formation.anchor_end_index)
        if not 0 <= a < b <= end or end >= len(candles):
            return None
        rows = [{
            "open_time_ms": int(row.time),
            "open": float(row.open), "high": float(row.high),
            "low": float(row.low), "close": float(row.close),
        } for row in candles.iloc[:end + 1].itertuples(index=False)]
        times = [bar["open_time_ms"] for bar in rows]
        # The terminal Editor already renders native Fibonacci coefficients,
        # labels and shaded bands from these exact immutable FIRST-impulse
        # detector anchors. Separate horizontal rays lose that functionality.
        boundaries = [{
            "boundary_id": "box_fibonacci", "kind": "fibonacci",
            "anchors": [
                {"bar_open_time_ms": times[a], "price": float(formation.anchor_start_price)},
                {"bar_open_time_ms": times[b], "price": float(formation.anchor_end_price)},
            ],
        }]
        payload = {
            "schema_version": 1, "signal_id": str(signal_id),
            "symbol": str(symbol), "timeframe": str(timeframe),
            "bars": rows, "boundaries": boundaries,
        }
        validate_snapshot(payload, candidate_id=str(signal_id),
                          symbol=str(symbol), timeframe=str(timeframe))
        return payload
    except (ValueError, TypeError, OverflowError, AttributeError, IndexError):
        return None
