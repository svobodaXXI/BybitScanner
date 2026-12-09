"""Scanner-owned geometry cursor anchor and restart projection for Robot v0.1.

The Scanner GeometryModel uses a positional candle index inside the analysis window.
That raw index is not durable across a rolling-window reload. This module freezes an
anchor made from the Scanner geometry index plus the source candle timestamp, then
projects later closed 1m candle timestamps back into the same frozen index space.

No geometry is refit here and no trading action is performed.
"""

from __future__ import annotations

import math
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


CURSOR_VERSION = "1.0"
ONE_MINUTE_MS = 60_000


class ScannerGeometryCursorError(RuntimeError):
    """Raised when a Scanner cursor anchor cannot be trusted."""


def _source_interval_minutes(timeframe: str) -> int:
    normalized = str(timeframe).strip()
    if not normalized.isdigit():
        raise ScannerGeometryCursorError(
            "Robot v0.1 Scanner source timeframe must be an integer minute interval"
        )
    minutes = int(normalized)
    if minutes <= 0:
        raise ScannerGeometryCursorError(
            "Robot v0.1 Scanner source timeframe must be positive"
        )
    return minutes


def _finite_float(value: object, field: str) -> float:
    if isinstance(value, bool):
        raise ScannerGeometryCursorError(f"{field} is invalid")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ScannerGeometryCursorError(f"{field} is invalid") from exc
    if not math.isfinite(parsed):
        raise ScannerGeometryCursorError(f"{field} is invalid")
    return parsed


def project_frozen_geometry_to_robot_1m(
    geometry: Mapping[str, Any],
    *,
    source_timeframe: str,
) -> dict[str, Any]:
    """Re-express one frozen Scanner geometry in a 1m execution coordinate.

    This is an affine coordinate change, not a refit. At the Scanner anchor
    both line prices remain identical; each later Robot index advances one
    minute while the original Scanner geometry remains untouched.
    """

    if not isinstance(geometry, Mapping):
        raise ScannerGeometryCursorError("signal geometry must be a mapping")
    minutes = _source_interval_minutes(source_timeframe)

    current_raw = geometry.get("current_index")
    if (
        isinstance(current_raw, bool)
        or not isinstance(current_raw, int)
        or current_raw < 0
    ):
        raise ScannerGeometryCursorError(
            "signal geometry.current_index must be a non-negative integer"
        )
    current_index = current_raw

    projected = deepcopy(dict(geometry))
    for key in ("upper_line", "lower_line"):
        source_line = geometry.get(key)
        if not isinstance(source_line, Mapping):
            raise ScannerGeometryCursorError(f"signal geometry.{key} is missing")
        source_slope = _finite_float(source_line.get("slope"), f"{key}.slope")
        source_intercept = _finite_float(
            source_line.get("intercept"), f"{key}.intercept"
        )
        anchor_price = source_slope * current_index + source_intercept
        projected_slope = source_slope / minutes
        projected_intercept = anchor_price - projected_slope * current_index
        line = deepcopy(dict(source_line))
        line["slope"] = projected_slope
        line["intercept"] = projected_intercept
        projected[key] = line

    source_apex = geometry.get("apex")
    if not isinstance(source_apex, Mapping):
        raise ScannerGeometryCursorError("signal geometry.apex is missing")
    source_apex_index = _finite_float(source_apex.get("index"), "apex.index")
    projected_apex = deepcopy(dict(source_apex))
    projected_apex["index"] = (
        current_index + (source_apex_index - current_index) * minutes
    )
    projected["apex"] = projected_apex
    projected["current_index"] = current_index
    projected["robot_coordinate_timeframe"] = "1"
    projected["scanner_source_timeframe"] = str(source_timeframe).strip()
    return projected

def build_scanner_geometry_cursor_anchor(
    *,
    geometry_index: int,
    source_candle_time_ms: int,
    timeframe: str,
) -> dict[str, object]:
    """Freeze the Scanner candle-index/timestamp relationship for one signal."""

    if isinstance(geometry_index, bool) or not isinstance(geometry_index, int) or geometry_index < 0:
        raise ScannerGeometryCursorError("geometry_index must be a non-negative integer")
    if (
        isinstance(source_candle_time_ms, bool)
        or not isinstance(source_candle_time_ms, int)
        or source_candle_time_ms <= 0
    ):
        raise ScannerGeometryCursorError("source_candle_time_ms must be a positive integer")
    normalized_timeframe = str(timeframe).strip()
    if normalized_timeframe != "1":
        raise ScannerGeometryCursorError("Robot v0.1 geometry cursor requires 1m timeframe")

    return {
        "version": CURSOR_VERSION,
        "timeframe": normalized_timeframe,
        "geometry_index": geometry_index,
        "source_candle_time_ms": source_candle_time_ms,
    }


def _anchor_values(signal_snapshot: Mapping[str, Any]) -> tuple[int, int]:
    if not isinstance(signal_snapshot, Mapping):
        raise ScannerGeometryCursorError("signal snapshot must be a mapping")
    anchor = signal_snapshot.get("scanner_geometry_cursor")
    if not isinstance(anchor, Mapping):
        raise ScannerGeometryCursorError("signal snapshot has no Scanner geometry cursor anchor")
    if anchor.get("version") != CURSOR_VERSION:
        raise ScannerGeometryCursorError("unsupported Scanner geometry cursor version")
    if str(anchor.get("timeframe", "")).strip() != "1":
        raise ScannerGeometryCursorError("Scanner geometry cursor timeframe is not 1m")

    geometry_index = anchor.get("geometry_index")
    source_time = anchor.get("source_candle_time_ms")
    if isinstance(geometry_index, bool) or not isinstance(geometry_index, int) or geometry_index < 0:
        raise ScannerGeometryCursorError("Scanner geometry cursor index is invalid")
    if isinstance(source_time, bool) or not isinstance(source_time, int) or source_time <= 0:
        raise ScannerGeometryCursorError("Scanner geometry cursor source time is invalid")
    return geometry_index, source_time


def _frozen_apex_index(signal_snapshot: Mapping[str, Any]) -> float:
    geometry = (
        signal_snapshot.get("robot_geometry")
        if isinstance(signal_snapshot, Mapping)
        else None
    )
    if geometry is None and isinstance(signal_snapshot, Mapping):
        geometry = signal_snapshot.get("geometry")
    apex = geometry.get("apex") if isinstance(geometry, Mapping) else None
    value = apex.get("index") if isinstance(apex, Mapping) else None
    if isinstance(value, bool):
        raise ScannerGeometryCursorError("frozen apex index is invalid")
    try:
        apex_index = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ScannerGeometryCursorError("frozen apex index is invalid") from exc
    if not math.isfinite(apex_index):
        raise ScannerGeometryCursorError("frozen apex index is invalid")
    return apex_index



def wedge_monitoring_window(
    signal_snapshot: Mapping[str, Any], *, after_geometry_index: int | None = None,
) -> tuple[int, Decimal]:
    """Frozen START + 2*(APEX-START), projected once into Robot M1.

    Derive both coordinates from the native Scanner geometry. Legacy
    robot_geometry may still contain START in native source units.
    This is observation context, not entry permission. An optional continuation
    cursor must come from the caller's durable, snapshot-bound pending replay.
    """
    if not isinstance(signal_snapshot, Mapping) or signal_snapshot.get("pattern") not in (
        "Falling Wedge", "Rising Wedge",
    ):
        raise ScannerGeometryCursorError("X2 requires a frozen Wedge snapshot")
    current, source_time = _anchor_values(signal_snapshot)
    geometry = signal_snapshot.get("geometry")
    if not isinstance(geometry, Mapping):
        raise ScannerGeometryCursorError("X2 native Scanner geometry is missing")
    if geometry.get("current_index") != current:
        raise ScannerGeometryCursorError("X2 native geometry differs from cursor anchor")
    apex = geometry.get("apex")
    if not isinstance(apex, Mapping) or apex.get("valid_intersection") is not True:
        raise ScannerGeometryCursorError("X2 frozen apex is invalid")
    start = _finite_float(geometry.get("start_index"), "X2 start_index")
    apex_index = _finite_float(apex.get("index"), "X2 apex.index")
    if not (start.is_integer() and 0 <= start <= current and apex_index > start):
        raise ScannerGeometryCursorError("X2 frozen START/APEX ordering is invalid")
    if signal_snapshot.get("scanner_source_candle_time_ms", source_time) != source_time:
        raise ScannerGeometryCursorError("X2 source time differs from cursor anchor")

    robot = signal_snapshot.get("robot_geometry")
    source_tf = signal_snapshot.get("scanner_source_timeframe")
    if robot is not None:
        if not isinstance(robot, Mapping) or robot.get("robot_coordinate_timeframe") != "1":
            raise ScannerGeometryCursorError("X2 projected geometry is invalid")
        robot_tf = robot.get("scanner_source_timeframe")
        if source_tf is not None and str(source_tf) != str(robot_tf):
            raise ScannerGeometryCursorError("X2 source timeframe differs from projection")
        source_tf = robot_tf
    minutes = _source_interval_minutes(source_tf)
    if robot is None and minutes != 1:
        raise ScannerGeometryCursorError("X2 higher-timeframe projection is missing")
    if robot is not None:
        expected = project_frozen_geometry_to_robot_1m(
            geometry, source_timeframe=str(minutes),
        )
        if any(robot.get(key) != expected[key] for key in ("current_index", "apex")):
            raise ScannerGeometryCursorError("X2 frozen projection differs from source")

    native_x2 = 2 * Decimal(str(apex.get("index"))) - Decimal(str(start))
    anchor = Decimal(current)
    source_end = current + minutes - 1
    horizon = anchor + (native_x2 - anchor) * minutes
    if after_geometry_index is not None:
        if (type(after_geometry_index) is not int
                or not source_end <= after_geometry_index <= horizon):
            raise ScannerGeometryCursorError("X2 continuation cursor is invalid")
        return after_geometry_index, horizon
    return source_end, horizon


def wedge_monitoring_x2_index(signal_snapshot: Mapping[str, Any]) -> Decimal:
    """Return only the X2 bound; the first value of the window is source close."""
    return wedge_monitoring_window(signal_snapshot)[1]


def wedge_monitoring_target(signal_snapshot: Mapping[str, Any]) -> Decimal:
    """Reuse the canonical full potential price, not the 90% TAKE."""
    from robot_protection import RobotProtectionError, wedge_frozen_reference_target

    pattern = signal_snapshot.get("pattern")
    if pattern not in ("Falling Wedge", "Rising Wedge"):
        raise ScannerGeometryCursorError("X2 requires a frozen Wedge snapshot")
    direction = "LONG" if pattern == "Falling Wedge" else "SHORT"
    try:
        reference, target = wedge_frozen_reference_target(signal_snapshot, direction)
    except RobotProtectionError as exc:
        raise ScannerGeometryCursorError("X2 frozen target is invalid") from exc
    if reference <= 0 or target == reference:
        raise ScannerGeometryCursorError("X2 frozen target is invalid")
    return target


def wedge_monitoring_end_reason(
    signal_snapshot: Mapping[str, Any], *, geometry_index: int,
    candle_high: object, candle_low: object,
) -> str | None:
    """Evaluate an authoritative closed M1 observation; never authorize entry.

    Equality at X2 remains within the time horizon. The price target is the
    full frozen Scanner potential, not the Robot's 90%-realization TAKE.
    Callers must establish closed-candle continuity before using this result.
    """
    source_end, horizon = wedge_monitoring_window(signal_snapshot)
    if (isinstance(geometry_index, bool) or not isinstance(geometry_index, int)
            or geometry_index < source_end):
        raise ScannerGeometryCursorError("X2 observation cursor is invalid")
    if Decimal(geometry_index) > horizon:
        return "WEDGE_X2_EXCEEDED"
    try:
        high = Decimal(str(candle_high))
        low = Decimal(str(candle_low))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ScannerGeometryCursorError("X2 candle range is invalid") from exc
    if not (high.is_finite() and low.is_finite() and 0 < low <= high):
        raise ScannerGeometryCursorError("X2 candle range is invalid")

    target = wedge_monitoring_target(signal_snapshot)
    if (high >= target if signal_snapshot["pattern"] == "Falling Wedge" else low <= target):
        return "WEDGE_POTENTIAL_REACHED"
    return None


def project_latest_geometry_index(
    signal_snapshot: Mapping[str, Any],
    *,
    latest_closed_candle_time_ms: int,
) -> int:
    """Map a later closed 1m candle timestamp into frozen Scanner index space."""

    geometry_index, source_time = _anchor_values(signal_snapshot)
    if (
        isinstance(latest_closed_candle_time_ms, bool)
        or not isinstance(latest_closed_candle_time_ms, int)
        or latest_closed_candle_time_ms <= 0
    ):
        raise ScannerGeometryCursorError("latest closed candle time is invalid")
    if latest_closed_candle_time_ms < source_time:
        raise ScannerGeometryCursorError("latest closed candle predates Scanner cursor anchor")

    elapsed = latest_closed_candle_time_ms - source_time
    if elapsed % ONE_MINUTE_MS != 0:
        raise ScannerGeometryCursorError("closed candle time is not aligned to Scanner 1m index space")

    return geometry_index + elapsed // ONE_MINUTE_MS


def latest_scanner_closed_candle_time_ms(symbol: str) -> int:
    """Load Scanner 1m candles and conservatively return the latest proven closed bar.

    Bybit's newest kline may still be forming. The second-newest sorted kline is
    therefore used as the recovery evidence. Any unavailable/invalid evidence
    raises and leaves Robot recovery fail-closed.
    """

    from analyzer.candles import load_candles

    frame = load_candles(symbol, "1", 3, minimum=2)
    if frame is None or len(frame) < 2 or "time" not in frame.columns:
        raise ScannerGeometryCursorError("Scanner closed 1m candle evidence is unavailable")
    try:
        value = int(frame.iloc[-2]["time"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ScannerGeometryCursorError("Scanner closed 1m candle time is invalid") from exc
    if value <= 0:
        raise ScannerGeometryCursorError("Scanner closed 1m candle time is invalid")
    return value


def latest_scanner_closed_candle(symbol: str) -> dict[str, object] | None:
    """Load Scanner 1m candles and return the latest proven closed OHLC bar.

    Mirrors ``latest_scanner_closed_candle_time_ms``'s conservative
    second-newest-kline evidence, but returns the OHLC values a lifecycle
    consumer needs instead of only the timestamp. Unlike that function this
    returns ``None`` (never raises) on any unavailable/invalid evidence, so a
    periodic caller can simply retry on its next tick.
    """

    from analyzer.candles import load_candles

    frame = load_candles(symbol, "1", 3, minimum=2)
    if frame is None or len(frame) < 2:
        return None
    if not {"time", "high", "low", "close"}.issubset(frame.columns):
        return None
    row = frame.iloc[-2]
    try:
        time_ms = int(row["time"])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
    except (TypeError, ValueError, OverflowError):
        return None
    if time_ms <= 0:
        return None
    return {"time_ms": time_ms, "high": high, "low": low, "close": close}


def _state_candle_from_row(
    signal_snapshot: Mapping[str, Any],
    row,
) -> dict[str, object]:
    try:
        time_ms = int(row["time"])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ScannerGeometryCursorError("catch-up candle evidence is invalid") from exc
    if time_ms <= 0 or not all(math.isfinite(value) for value in (high, low, close)):
        raise ScannerGeometryCursorError("catch-up candle evidence is invalid")
    if low > high:
        raise ScannerGeometryCursorError("catch-up candle low exceeds high")
    geometry_index = project_latest_geometry_index(
        signal_snapshot,
        latest_closed_candle_time_ms=time_ms,
    )
    return {
        "closed": True,
        "timeframe": "1",
        "time_ms": time_ms,
        "geometry_index": geometry_index,
        "high": high,
        "low": low,
        "close": close,
    }


def load_scanner_catchup_closed_candles(
    symbol: str,
    signal_snapshot: Mapping[str, Any],
    *,
    candle_loader=None,
    wedge_monitoring_only: bool = False,
    after_geometry_index: int | None = None,
) -> tuple[dict[str, object], ...]:
    """Return authoritative closed M1 evidence for entry catch-up or observation.

    The explicit Wedge observation route extends the history through X2, skips
    all constituents of the already closed source candle and does not infer a
    terminal event merely because APEX was reached. It does not grant entry
    authority. Existing order/admission replay retains its pre-apex contract.

    The immutable Scanner cursor anchor is validated before any market-data read.
    One bounded Scanner candle request is made, sized only far enough to cover the
    frozen apex plus the currently-forming bar.  The newest returned kline is
    conservatively treated as forming, matching the existing Scanner recovery
    convention.

    If the latest proven closed candle already reaches/passes the frozen apex,
    only that candle is returned: replaying older lifecycle events cannot change
    the terminal EXPIRED_AT_APEX outcome.  Otherwise every minute strictly after
    the Scanner anchor through the latest proven closed candle must be present in
    exact chronological order; any gap, duplicate, misalignment, or malformed OHLC
    evidence fails closed.
    """

    symbol_value = str(symbol).strip()
    if not symbol_value:
        raise ScannerGeometryCursorError("symbol is required")

    anchor_index, source_time = _anchor_values(signal_snapshot)
    apex_index = _frozen_apex_index(signal_snapshot)
    if wedge_monitoring_only:
        replay_start, horizon = wedge_monitoring_window(
            signal_snapshot, after_geometry_index=after_geometry_index,
        )
        wedge_monitoring_target(signal_snapshot)
        # Native source timestamp is the first M1 constituent, not its close.
        # Resume at the last proven observation when supplied.
        source_time += (replay_start - anchor_index) * ONE_MINUTE_MS
        anchor_index = replay_start
    elif after_geometry_index is not None:
        raise ScannerGeometryCursorError("X2 continuation is observation-only")

    if candle_loader is None:
        from analyzer.candles import load_candles

        candle_loader = load_candles

    if wedge_monitoring_only:
        # At equality X2 is still live; the first integer strictly beyond it
        # proves time expiry. A bounded request is enough; a truncated live
        # history is UNKNOWN, never evidence that the target was not reached.
        steps = max(0, math.floor(horizon) + 1 - anchor_index)
        limit = min(1000, max(3, steps + 1))
    else:
        steps_to_apex = max(0, math.ceil(apex_index - anchor_index))
        limit = max(3, steps_to_apex + 1)
    frame = candle_loader(symbol_value, "1", limit, minimum=2)
    required_columns = {"time", "high", "low", "close"}
    if frame is None or len(frame) < 2 or not required_columns.issubset(frame.columns):
        raise ScannerGeometryCursorError("Scanner catch-up candle evidence is unavailable")

    latest_row = frame.iloc[-2]
    latest_candle = _state_candle_from_row(signal_snapshot, latest_row)
    latest_time = int(latest_candle["time_ms"])
    latest_geometry_index = int(latest_candle["geometry_index"])

    if wedge_monitoring_only:
        if latest_geometry_index < anchor_index:
            raise ScannerGeometryCursorError("X2 source candle is not proven closed")
        # Preserve a complete suffix even beyond X2 to identify a preceding
        # potential touch. A missing suffix can prove only time expiry.
    elif latest_geometry_index >= apex_index:
        return (latest_candle,)
    if latest_time == source_time:
        return ()

    rows = []
    times = []
    for position in range(len(frame) - 1):
        row = frame.iloc[position]
        try:
            time_ms = int(row["time"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ScannerGeometryCursorError("catch-up candle time is invalid") from exc
        if source_time < time_ms <= latest_time:
            rows.append(row)
            times.append(time_ms)

    expected_count = (latest_time - source_time) // ONE_MINUTE_MS
    if (len(times) != expected_count
            or any(t != source_time + i * ONE_MINUTE_MS
                   for i, t in enumerate(times, start=1))):
        if wedge_monitoring_only and Decimal(latest_geometry_index) > horizon:
            return (latest_candle,)
        raise ScannerGeometryCursorError(
            "catch-up closed candle range is incomplete or non-contiguous"
        )

    return tuple(_state_candle_from_row(signal_snapshot, row) for row in rows)


def load_wedge_monitoring_page(
    symbol: str,
    signal_snapshot: Mapping[str, Any],
    *,
    candle_loader,
    after_geometry_index: int | None = None,
) -> tuple[dict[str, object], ...]:
    """Recover one contiguous X2 suffix page from a bounded history request.

    The caller supplies the existing historical source accepting end_ms.
    The final returned kline is only a closure witness, never an observation.
    Earlier rows may precede the cursor when the requested end is in the
    future. Never jump over a missing suffix, even beyond X2.
    """
    symbol_value = str(symbol).strip()
    if not symbol_value:
        raise ScannerGeometryCursorError("symbol is required")
    anchor, anchor_time = _anchor_values(signal_snapshot)
    cursor, horizon = wedge_monitoring_window(
        signal_snapshot, after_geometry_index=after_geometry_index,
    )
    wedge_monitoring_target(signal_snapshot)
    if cursor > horizon:
        return ()
    cursor_time = anchor_time + (cursor - anchor) * ONE_MINUTE_MS
    steps = math.floor(horizon) + 1 - cursor
    limit = min(1000, steps + 1)
    end_ms = cursor_time + limit * ONE_MINUTE_MS
    frame = candle_loader(symbol_value, "1", limit, minimum=2, end_ms=end_ms)
    if frame is None or not {"time", "high", "low", "close"}.issubset(frame.columns):
        raise ScannerGeometryCursorError("X2 history page is unavailable")
    if len(frame) > limit:
        raise ScannerGeometryCursorError("X2 history page exceeds requested size")

    suffix = []
    previous_time = None
    for position in range(len(frame)):
        row = frame.iloc[position]
        try:
            raw_time = row["time"]
            stamp = int(raw_time)
            if raw_time != stamp:
                raise ValueError("noninteger timestamp")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ScannerGeometryCursorError("X2 history page timestamp is invalid") from exc
        if (stamp <= 0 or stamp > end_ms
                or (stamp - cursor_time) % ONE_MINUTE_MS
                or (previous_time is not None and stamp <= previous_time)):
            raise ScannerGeometryCursorError("X2 history page order or bound is invalid")
        previous_time = stamp
        if stamp <= cursor_time:
            continue
        if stamp != cursor_time + (len(suffix) + 1) * ONE_MINUTE_MS:
            raise ScannerGeometryCursorError("X2 history page is non-contiguous")
        suffix.append(row)

    return tuple(
        _state_candle_from_row(signal_snapshot, row)
        for row in suffix[:-1]
    )


class ScannerGeometryCursorProvider:
    """Translate current closed-candle time into one candidate's frozen index space."""

    def __init__(self, latest_closed_candle_time_provider) -> None:
        self._latest_closed_candle_time_provider = latest_closed_candle_time_provider

    def __call__(self, symbol: str, signal_snapshot: Mapping[str, Any]) -> int:
        symbol_value = str(symbol).strip()
        if not symbol_value:
            raise ScannerGeometryCursorError("symbol is required")
        # Validate the immutable Scanner anchor before any market-data/network read.
        _anchor_values(signal_snapshot)
        latest_time = self._latest_closed_candle_time_provider(symbol_value)
        return project_latest_geometry_index(
            signal_snapshot,
            latest_closed_candle_time_ms=latest_time,
        )


def default_scanner_geometry_cursor_provider() -> ScannerGeometryCursorProvider:
    return ScannerGeometryCursorProvider(latest_scanner_closed_candle_time_ms)
