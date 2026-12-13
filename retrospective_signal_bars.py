"""Server-verified, closed-candle continuation for owner retrospective reviews.

This read-only Bybit public-data query never alters the archived signal, opens a
new market stream, accesses PAPER DB, or creates a Robot trading candidate.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import time


from signal_geometry_snapshot import canonical_bytes, validate_snapshot

TF_MS = {"1": 60_000, "5": 300_000, "15": 900_000, "60": 3_600_000, "D": 86_400_000}
MAX_EXTENSION_BARS = 1000
EDITOR_STEP_BARS = 20


class RetrospectiveBarsError(ValueError):
    pass


def extension_digest(bars: list[dict]) -> str:
    return hashlib.sha256(canonical_bytes(bars)).hexdigest()


def validate_extension(snapshot: dict, bars: list[dict], as_of_ms: int) -> list[dict]:
    """Validate immutable chronological OHLC, closure, and original seam.

    The source archive remains immutable. Caller must separately establish the
    market-data provenance of these post-source candles before persisting.
    """
    if (not isinstance(snapshot, dict) or
            str(snapshot.get("timeframe")) not in TF_MS or
            not isinstance(snapshot.get("bars"), list) or not snapshot["bars"]):
        raise RetrospectiveBarsError("unsupported_source_timeframe")
    if type(as_of_ms) is not int or as_of_ms < 0:
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    period = TF_MS[str(snapshot["timeframe"])]
    original_last = snapshot["bars"][-1]["open_time_ms"]
    if not isinstance(bars, list) or not 1 <= len(bars) <= MAX_EXTENSION_BARS:
        raise RetrospectiveBarsError("invalid_retrospective_window")
    if (as_of_ms <= original_last or as_of_ms != original_last + len(bars) * period):
        raise RetrospectiveBarsError("noncontiguous_retrospective_window")
    normalized = []
    for offset, item in enumerate(bars, 1):
        if not isinstance(item, dict) or set(item) != {
            "open_time_ms", "open", "high", "low", "close",
        }:
            raise RetrospectiveBarsError("invalid_retrospective_ohlc")
        if type(item["open_time_ms"]) is not int or (
            item["open_time_ms"] != original_last + offset * period
        ):
            raise RetrospectiveBarsError("noncontiguous_retrospective_window")
        try:
            prices = [float(item[field]) for field in ("open", "high", "low", "close")]
        except (TypeError, ValueError, OverflowError):
            raise RetrospectiveBarsError("invalid_retrospective_ohlc") from None
        import math
        op, hi, lo, close = prices
        if any(not math.isfinite(v) or v <= 0 for v in prices) or (
            lo > min(op, close) or hi < max(op, close) or lo > hi
        ):
            raise RetrospectiveBarsError("invalid_retrospective_ohlc")
        normalized.append({
            "open_time_ms": item["open_time_ms"], "open": op, "high": hi,
            "low": lo, "close": close,
        })
    extended = {**snapshot, "bars": [*snapshot["bars"], *normalized]}
    try:
        validate_snapshot(
            extended, candidate_id=snapshot["signal_id"],
            symbol=snapshot["symbol"], timeframe=snapshot["timeframe"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RetrospectiveBarsError("invalid_extended_snapshot") from exc
    return normalized


def fetch_closed_extension(
    snapshot: dict, *, as_of_ms: int | None = None, after_ms: int | None = None,
    session=None, now_ms: int | None = None,
) -> tuple[int, list[dict]]:
    """Fetch only closed, contiguous continuation candles from Bybit linear REST.

    Each owner click advances a bounded 20-candle review window. An explicit
    as_of_ms still verifies the saved contiguous snapshot. No gaps or fabricated bars.
    """
    try:
        period = TF_MS[str(snapshot["timeframe"])]
        last = snapshot["bars"][-1]["open_time_ms"]
        validate_snapshot(
            snapshot, candidate_id=snapshot["signal_id"],
            symbol=snapshot["symbol"], timeframe=snapshot["timeframe"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RetrospectiveBarsError("invalid_source_snapshot") from exc
    current = int(time.time() * 1000) if now_ms is None else now_ms
    last_closed_open = (current // period - 1) * period
    if as_of_ms is not None and after_ms is not None:
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    if as_of_ms is None:
        previous = last if after_ms is None else after_ms
        if (type(previous) is not int or previous < last
                or (previous - last) % period != 0):
            raise RetrospectiveBarsError("invalid_retrospective_cutoff")
        maximum = min(MAX_EXTENSION_BARS, 2000 - len(snapshot["bars"]))
        if maximum <= 0 or previous >= last + maximum * period:
            raise RetrospectiveBarsError("retrospective_range_too_large")
        cutoff = min(last_closed_open, previous + EDITOR_STEP_BARS * period,
                     last + maximum * period)
        if cutoff <= previous:
            raise RetrospectiveBarsError("no_new_closed_retrospective_bars")
    else:
        cutoff = as_of_ms
    if (type(cutoff) is not int or cutoff > last_closed_open or cutoff <= last
            or (cutoff - last) % period != 0):
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    count = (cutoff - last) // period
    if count > MAX_EXTENSION_BARS or len(snapshot["bars"]) + count > 2000:
        raise RetrospectiveBarsError("retrospective_range_too_large")
    try:
        import requests  # only during an explicit server-side market-data fetch
    except ImportError as exc:
        raise RetrospectiveBarsError("retrospective_history_unavailable") from exc
    try:
        http = session or requests
        response = http.get(
            "https://api.bybit.com/v5/market/kline",
            params={
                "category": "linear", "symbol": snapshot["symbol"],
                "interval": str(snapshot["timeframe"]),
                "start": last + period, "end": cutoff,
                "limit": count,
            },
            timeout=8,
        )
        response.raise_for_status()
        value = response.json()
        raw = value.get("result", {}).get("list", [])
        if value.get("retCode") != 0 or len(raw) != count:
            raise RetrospectiveBarsError("retrospective_history_incomplete")
        bars = []
        for item in raw:
            if not isinstance(item, list) or len(item) < 5:
                raise RetrospectiveBarsError("retrospective_history_invalid")
            bars.append({
                "open_time_ms": int(item[0]),
                **{field: float(Decimal(str(item[index])))
                   for index, field in enumerate(("open", "high", "low", "close"), start=1)},
            })
        bars.sort(key=lambda b: b["open_time_ms"])
        return cutoff, validate_extension(snapshot, bars, cutoff)
    except RetrospectiveBarsError:
        raise
    except (requests.RequestException, TypeError, ValueError, KeyError,
            InvalidOperation, OverflowError, AttributeError) as exc:
        raise RetrospectiveBarsError("retrospective_history_unavailable") from exc


def validate_prefix(snapshot: dict, bars: list[dict], from_ms: int) -> list[dict]:
    """Validate an already verified preceding window, without mutating source."""
    try:
        period = TF_MS[str(snapshot["timeframe"])]
        first = snapshot["bars"][0]["open_time_ms"]
        if (type(from_ms) is not int or from_ms < 0 or first % period != 0
                or not isinstance(bars, list) or not 1 <= len(bars) <= MAX_EXTENSION_BARS
                or len(bars) + len(snapshot["bars"]) > 2000
                or from_ms + len(bars) * period != first):
            raise RetrospectiveBarsError("invalid_preceding_window")
        normalized = []
        for offset, bar in enumerate(bars):
            if (not isinstance(bar, dict) or set(bar) != {
                    "open_time_ms", "open", "high", "low", "close",
                } or type(bar["open_time_ms"]) is not int
                    or bar["open_time_ms"] != from_ms + offset * period
                    or any(type(bar[field]) not in (int, float)
                           for field in ("open", "high", "low", "close"))):
                raise RetrospectiveBarsError("invalid_preceding_ohlc")
            normalized.append({"open_time_ms": bar["open_time_ms"],
                               **{field: float(bar[field]) for field in ("open", "high", "low", "close")}})
        validate_snapshot(
            {**snapshot, "bars": [*normalized, *snapshot["bars"]]},
            candidate_id=snapshot["signal_id"], symbol=snapshot["symbol"],
            timeframe=snapshot["timeframe"],
        )
        return normalized
    except RetrospectiveBarsError:
        raise
    except (KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
        raise RetrospectiveBarsError("invalid_extended_snapshot") from exc


def fetch_closed_prefix(
    snapshot: dict, *, from_ms: int | None = None, before_ms: int | None = None,
    session=None, now_ms: int | None = None,
) -> tuple[int, list[dict]]:
    """Read verified contiguous closed OHLC preceding an immutable source.

    Return the complete prefix through the candle immediately before the
    original first bar. A later request can extend the prefix or recheck an
    exact saved start; no original candle is replaced or synthesized.
    """
    try:
        interval = str(snapshot["timeframe"])
        period = TF_MS[interval]
        first = snapshot["bars"][0]["open_time_ms"]
        validate_snapshot(
            snapshot, candidate_id=snapshot["signal_id"],
            symbol=snapshot["symbol"], timeframe=snapshot["timeframe"],
        )
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise RetrospectiveBarsError("invalid_source_snapshot") from exc
    current = int(time.time() * 1000) if now_ms is None else now_ms
    if first % period != 0 or first > current or first < period:
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    maximum = min(MAX_EXTENSION_BARS, 2000 - len(snapshot["bars"]), first // period)
    if maximum <= 0:
        raise RetrospectiveBarsError("retrospective_range_too_large")
    if from_ms is not None and before_ms is not None:
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    if from_ms is None:
        previous = first if before_ms is None else before_ms
        if (type(previous) is not int or previous > first
                or previous < 0 or (first - previous) % period != 0):
            raise RetrospectiveBarsError("invalid_retrospective_cutoff")
        if previous <= first - maximum * period:
            raise RetrospectiveBarsError("retrospective_range_too_large")
        start = max(first - maximum * period, previous - 100 * period)
    else:
        start = from_ms
    if (type(start) is not int or start < 0 or start >= first
            or (first - start) % period != 0):
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    count = (first - start) // period
    if count > maximum:
        raise RetrospectiveBarsError("retrospective_range_too_large")
    _, bars = _fetch_verified_market_bars(
        symbol=snapshot["symbol"], interval=interval, after_ms=start - period,
        count=count, session=session, require_identity=True,
    )
    return start, validate_prefix(snapshot, bars, start)


def fetch_closed_trade_timeframe(
    snapshot: dict, *, interval: str, after_ms: int,
    session=None, now_ms: int | None = None,
) -> tuple[int, list[dict]]:
    """Bounded read-only historical candles for a verified archived trade signal.

    Uses the editor's public Bybit source and 20-closed-bar step. Unlike the
    immutable detector snapshot, this is a selectable display timeframe only.
    It never manufactures M1 from M5 or modifies the original geometry.
    """
    try:
        validate_snapshot(
            snapshot, candidate_id=snapshot["signal_id"],
            symbol=snapshot["symbol"], timeframe=snapshot["timeframe"],
        )
        first = snapshot["bars"][0]["open_time_ms"]
        last = snapshot["bars"][-1]["open_time_ms"]
        symbol = snapshot["symbol"]
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise RetrospectiveBarsError("invalid_source_snapshot") from exc
    intervals = {**TF_MS, "240": 14_400_000}
    if interval not in intervals:
        raise RetrospectiveBarsError("unsupported_trade_timeframe")
    period = intervals[interval]
    current = int(time.time() * 1000) if now_ms is None else now_ms
    if (type(after_ms) is not int or after_ms % period != 0
            or after_ms < (first // period) * period - 40 * period
            or after_ms > current or last > current):
        raise RetrospectiveBarsError("invalid_retrospective_cutoff")
    last_closed = (current // period - 1) * period
    count = min(EDITOR_STEP_BARS, (last_closed - after_ms) // period)
    if count <= 0:
        raise RetrospectiveBarsError("no_new_closed_retrospective_bars")
    cutoff = after_ms + count * period
    return _fetch_verified_market_bars(
        symbol=symbol, interval=interval, after_ms=after_ms, count=count, session=session,
    )


def fetch_closed_episode_market_window(
    *, symbol: str, opened_at_ms: int, closed_at_ms: int,
    now_ms: int, session=None, interval: str | None = None,
    from_ms: int | None = None, to_ms: int | None = None,
) -> dict:
    """Read-only public market context for an already proven closed episode.

    The legacy default retains its original +/-8 native bars. Explicit pages
    request an inclusive, native-aligned absolute-time range of closed OHLC.
    Never substitute a coarser interval or synthesize missing prices.
    """
    import re
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{3,30}", symbol)
            or any(type(value) is not int for value in (opened_at_ms, closed_at_ms, now_ms))
            or not 0 <= opened_at_ms <= closed_at_ms <= now_ms):
        raise RetrospectiveBarsError("invalid_episode_market_window")
    intervals = {**TF_MS, "240": 14_400_000}
    if interval is not None and (not isinstance(interval, str) or interval not in intervals):
        raise RetrospectiveBarsError("unsupported_trade_timeframe")
    if from_ms is not None or to_ms is not None:
        if (interval is None or type(from_ms) is not int or type(to_ms) is not int
                or not 0 <= from_ms <= to_ms <= now_ms):
            raise RetrospectiveBarsError("invalid_episode_market_range")
        period = intervals[interval]
        if from_ms % period or to_ms % period:
            raise RetrospectiveBarsError("invalid_episode_market_range")
        count = (to_ms - from_ms) // period + 1
        if count > 500:
            raise RetrospectiveBarsError("episode_market_window_too_large")
        if to_ms + period > now_ms:
            raise RetrospectiveBarsError("no_closed_episode_market_bars")
        cutoff, bars = _fetch_verified_market_bars(
            symbol=symbol, interval=interval, after_ms=from_ms - period,
            count=count, session=session, require_identity=True,
        )
        return {
            "market_source": "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC",
            "interval": interval, "bars": bars, "last_open_ms": cutoff,
            "range_from_ms": from_ms, "range_to_ms": to_ms,
            "complete_through_close": from_ms <= closed_at_ms // period * period <= cutoff,
        }
    selected = ([(interval, intervals[interval])] if interval is not None
                else sorted(intervals.items(), key=lambda item: item[1]))
    for interval, period in selected:
        entry = opened_at_ms // period * period
        exit_open = closed_at_ms // period * period
        first = max(0, entry - 8 * period)
        last = min(exit_open + 8 * period, (now_ms // period - 1) * period)
        count = (last - first) // period + 1
        if count > 500:
            continue
        if count <= 0:
            raise RetrospectiveBarsError("no_closed_episode_market_bars")
        cutoff, bars = _fetch_verified_market_bars(
            symbol=symbol, interval=interval, after_ms=first - period,
            count=count, session=session, require_identity=True,
        )
        return {
            "market_source": "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC",
            "interval": interval, "bars": bars, "last_open_ms": cutoff,
            "complete_through_close": cutoff >= exit_open,
        }
    raise RetrospectiveBarsError("episode_market_window_too_large")


def _fetch_verified_market_bars(
    *, symbol: str, interval: str, after_ms: int, count: int,
    session=None, require_identity: bool = False,
) -> tuple[int, list[dict]]:
    period = {**TF_MS, "240": 14_400_000}[interval]
    cutoff = after_ms + count * period
    try:
        import requests
    except ImportError as exc:
        raise RetrospectiveBarsError("retrospective_history_unavailable") from exc
    try:
        response = (session or requests).get(
            "https://api.bybit.com/v5/market/kline",
            params={
                "category": "linear", "symbol": symbol, "interval": interval,
                "start": after_ms + period, "end": cutoff, "limit": count,
            },
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        result = payload.get("result", {})
        if require_identity and (result.get("symbol") != symbol or result.get("category") != "linear"):
            raise RetrospectiveBarsError("retrospective_history_invalid")
        raw = result.get("list", [])
        if payload.get("retCode") != 0 or len(raw) != count:
            raise RetrospectiveBarsError("retrospective_history_incomplete")
        parsed = []
        for item in raw:
            if not isinstance(item, list) or len(item) < 5:
                raise RetrospectiveBarsError("retrospective_history_invalid")
            parsed.append({
                "open_time_ms": int(item[0]),
                **{field: float(Decimal(str(item[index])))
                   for index, field in enumerate(("open", "high", "low", "close"), 1)},
            })
        parsed.sort(key=lambda bar: bar["open_time_ms"])
        import math
        for offset, bar in enumerate(parsed, 1):
            op, hi, lo, close = (bar[name] for name in ("open", "high", "low", "close"))
            if (bar["open_time_ms"] != after_ms + offset * period
                    or any(not math.isfinite(v) or v <= 0 for v in (op, hi, lo, close))
                    or lo > min(op, close) or hi < max(op, close) or lo > hi):
                raise RetrospectiveBarsError("invalid_retrospective_ohlc")
        return cutoff, parsed
    except RetrospectiveBarsError:
        raise
    except (requests.RequestException, TypeError, ValueError, KeyError,
            InvalidOperation, OverflowError, AttributeError) as exc:
        raise RetrospectiveBarsError("retrospective_history_unavailable") from exc
