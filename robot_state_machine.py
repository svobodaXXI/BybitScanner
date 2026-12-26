"""Pure Robot v0.1 breakout/retest lifecycle over frozen Scanner geometry.

This module consumes already-approved immutable Scanner snapshots and closed 1m
candles expressed in the frozen geometry index space. It never refits geometry
and performs no order execution, sizing, STOP/TAKE, or market-data transport.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any, Mapping


STATE_VERSION = "1.0"
PHASE_WAITING_BREAKOUT = "WAITING_BREAKOUT"
PHASE_WAITING_RETEST = "WAITING_RETEST"
PHASE_RETEST_DETECTED = "RETEST_DETECTED"
PHASE_EXPIRED_AT_APEX = "EXPIRED_AT_APEX"

DIRECTION_LONG = "LONG"
DIRECTION_SHORT = "SHORT"

EVENT_INITIALIZED = "INITIALIZED"
EVENT_NO_TRANSITION = "NO_TRANSITION"
EVENT_BREAKOUT = "BREAKOUT"
EVENT_RETEST = "RETEST"
EVENT_EXPIRED_AT_APEX = "EXPIRED_AT_APEX"
EVENT_IGNORED_STALE = "IGNORED_STALE_CANDLE"
EVENT_RESUMED_WITHOUT_REPLAY = "RESUMED_WITHOUT_REPLAY"
EVENT_TERMINAL = "TERMINAL_STATE"

_PATTERN_DIRECTION = {
    "Falling Wedge": DIRECTION_LONG,
    "Rising Wedge": DIRECTION_SHORT,
}
_TERMINAL_PHASES = {
    PHASE_RETEST_DETECTED,
    PHASE_EXPIRED_AT_APEX,
}


SUPPORTED_PATTERNS = frozenset(_PATTERN_DIRECTION)
# Pure lifecycle only: executable capability remains unchanged until owner integration.
TRIANGLE_PATTERN = "Triangle Compression"
ASCENDING_TRIANGLE_PATTERN = "Ascending Triangle"
DESCENDING_TRIANGLE_PATTERN = "Descending Triangle"
TRIANGLE_PATTERNS = frozenset((TRIANGLE_PATTERN, ASCENDING_TRIANGLE_PATTERN, DESCENDING_TRIANGLE_PATTERN))
HEAD_SHOULDERS_PATTERNS = frozenset(("Head and Shoulders", "Inverse Head and Shoulders"))


def triangle_pattern_directions(pattern: Any) -> tuple[str, ...]:
    """Fixed native family side; symmetric Triangle remains bidirectional."""
    if pattern == ASCENDING_TRIANGLE_PATTERN:
        return (DIRECTION_LONG,)
    if pattern == DESCENDING_TRIANGLE_PATTERN:
        return (DIRECTION_SHORT,)
    if pattern == TRIANGLE_PATTERN:
        return (DIRECTION_LONG, DIRECTION_SHORT)
    return ()


class RobotStateMachineError(RuntimeError):
    """Raised when lifecycle input cannot be trusted."""


def is_supported_pattern(pattern: Any) -> bool:
    """Whether Robot v0.1 has a breakout lifecycle for this Scanner pattern."""

    return str(pattern or "").strip() in SUPPORTED_PATTERNS


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise RobotStateMachineError(f"{field} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RobotStateMachineError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise RobotStateMachineError(f"{field} must be finite")
    return number


def _geometry_index(value: Any, field: str = "geometry_index") -> int:
    number = _finite_number(value, field)
    if not number.is_integer():
        raise RobotStateMachineError(f"{field} must be an integer index")
    return int(number)


def _snapshot_geometry(signal_snapshot: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(signal_snapshot, Mapping):
        raise RobotStateMachineError("signal snapshot must be a mapping")

    pattern = str(signal_snapshot.get("pattern", "")).strip()
    if pattern not in _PATTERN_DIRECTION and pattern not in TRIANGLE_PATTERNS:
        raise RobotStateMachineError(f"unsupported Robot v0.1 pattern: {pattern!r}")

    geometry = signal_snapshot.get("robot_geometry")
    if geometry is None:
        geometry = signal_snapshot.get("geometry")
    if not isinstance(geometry, Mapping):
        raise RobotStateMachineError("signal snapshot has no frozen Robot geometry")

    upper = geometry.get("upper_line")
    lower = geometry.get("lower_line")
    apex = geometry.get("apex")
    if not isinstance(upper, Mapping) or not isinstance(lower, Mapping):
        raise RobotStateMachineError("frozen boundary lines are missing")
    if not isinstance(apex, Mapping):
        raise RobotStateMachineError("frozen apex is missing")

    if apex.get("valid_intersection") is False:
        raise RobotStateMachineError("frozen apex is not a valid intersection")

    frozen = {
        "pattern": pattern,
        "direction": _PATTERN_DIRECTION.get(pattern),
        "upper_slope": _finite_number(upper.get("slope"), "upper_line.slope"),
        "upper_intercept": _finite_number(
            upper.get("intercept"), "upper_line.intercept"
        ),
        "lower_slope": _finite_number(lower.get("slope"), "lower_line.slope"),
        "lower_intercept": _finite_number(
            lower.get("intercept"), "lower_line.intercept"
        ),
        "apex_index": _finite_number(apex.get("index"), "apex.index"),
        "current_index": _geometry_index(
            geometry.get("current_index"), "geometry.current_index"
        ),
    }
    if pattern in TRIANGLE_PATTERNS:
        if pattern != TRIANGLE_PATTERN:
            _triangle_m5_projection(signal_snapshot)
        if frozen["upper_slope"] >= frozen["lower_slope"]:
            raise RobotStateMachineError("Triangle boundaries do not converge")
        index = frozen["current_index"]
        if index < frozen["apex_index"]:
            upper_price = frozen["upper_slope"] * index + frozen["upper_intercept"]
            lower_price = frozen["lower_slope"] * index + frozen["lower_intercept"]
            if not (math.isfinite(upper_price) and math.isfinite(lower_price)
                    and upper_price > lower_price > 0):
                raise RobotStateMachineError("Triangle boundaries are invalid")
        crossing = ((frozen["upper_intercept"] - frozen["lower_intercept"])
                    / (frozen["lower_slope"] - frozen["upper_slope"]))
        if not math.isclose(crossing, frozen["apex_index"], rel_tol=1e-8, abs_tol=1e-6):
            raise RobotStateMachineError("Triangle apex differs from frozen boundaries")
    return frozen


def boundary_price(
    signal_snapshot: Mapping[str, Any],
    *,
    side: str,
    geometry_index: int,
) -> float:
    """Evaluate one frozen Scanner line at a future geometry index."""

    frozen = _snapshot_geometry(signal_snapshot)
    index = _geometry_index(geometry_index)
    if side == "upper":
        return frozen["upper_slope"] * index + frozen["upper_intercept"]
    if side == "lower":
        return frozen["lower_slope"] * index + frozen["lower_intercept"]
    raise RobotStateMachineError(f"unknown boundary side: {side!r}")


def initialize_state(
    candidate: Mapping[str, Any], *, triangle_enabled: bool = False,
) -> tuple[dict[str, Any], str]:
    """Create lifecycle state for one approved immutable candidate."""

    if not isinstance(candidate, Mapping):
        raise RobotStateMachineError("candidate must be a mapping")
    if candidate.get("status") != "APPROVED":
        raise RobotStateMachineError("candidate must be APPROVED")
    if str(candidate.get("timeframe", "")).strip() != "1":
        raise RobotStateMachineError("Robot v0.1 breakout lifecycle requires 1m signal")

    snapshot = candidate.get("signal_snapshot")
    if (isinstance(snapshot, Mapping) and snapshot.get("pattern") in TRIANGLE_PATTERNS
            and triangle_enabled is not True):
        # Until the direction-bound Admission integration is complete,
        # legacy runtime callers must continue rejecting Triangle candidates.
        raise RobotStateMachineError("unsupported Robot v0.1 pattern: Triangle Compression")
    frozen = _snapshot_geometry(snapshot)
    current_index = frozen["current_index"]

    phase = PHASE_WAITING_BREAKOUT
    last_event = EVENT_INITIALIZED
    if current_index >= frozen["apex_index"]:
        phase = PHASE_EXPIRED_AT_APEX
        last_event = EVENT_EXPIRED_AT_APEX

    return {
        "state_version": STATE_VERSION,
        "phase": phase,
        "pattern": frozen["pattern"],
        "direction": frozen["direction"],
        "geometry_cursor": current_index,
        "breakout_index": None,
        "retest_index": None,
        "last_event": last_event,
    }, last_event


def _validate_flat_triangle_geometry(native: Mapping[str, Any], pattern: str) -> None:
    """Exact directional M5 first wave and frozen horizontal boundary, not a TAKE rule."""
    try:
        ascending = pattern == ASCENDING_TRIANGLE_PATTERN
        family = "ascending_triangle" if ascending else "descending_triangle"
        level_key = "resistance" if ascending else "support"
        if not isinstance(native, Mapping) or native.get("geometry_family") != family:
            raise ValueError("wrong family")
        flat = native["upper_line" if ascending else "lower_line"]
        sloped = native["lower_line" if ascending else "upper_line"]
        seq = native["pair_metrics"]["anchor_sequence"]
        level = _finite_number(seq[level_key], f"{family}.{level_key}")
        height = _finite_number(seq["first_wave_height"], f"{family}.first_wave_height")
        first, second = seq["first_wave_anchors"]
        i = _geometry_index(first["index"], f"{family}.first_wave_start")
        j = _geometry_index(second["index"], f"{family}.first_wave_end")
        end = _geometry_index(native["current_index"])
        a = _finite_number(first["price"], f"{family}.first_wave_start_price")
        b = _finite_number(second["price"], f"{family}.first_wave_end_price")
        slope = _finite_number(sloped["slope"], f"{family}.sloped_boundary")
        if (seq.get("family") != family or seq.get("valid") is not True
                or seq.get("first_wave_single") is not True
                or not 0 <= i < j <= end
                or not 0 < min(a, b) < max(a, b)
                or not (max(a, b) <= level if ascending else level <= min(a, b))
                or height <= 0 or not math.isclose(height, abs(a-b), rel_tol=1e-9)
                or (not ascending and level-height <= 0)
                or _finite_number(flat["slope"], f"{family}.flat_slope") != 0
                or _finite_number(flat["intercept"], f"{family}.flat_intercept") != level
                or not (slope > 0 if ascending else slope < 0)):
            raise ValueError("invalid native flat triangle geometry")
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RobotStateMachineError) as exc:
        raise RobotStateMachineError(f"{pattern} requires exact native M5 geometry") from exc


def _triangle_m5_projection(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the existing Scanner handoff without admission or order authority."""
    from scanner_geometry_cursor import (
        ScannerGeometryCursorError, build_scanner_geometry_cursor_anchor,
        project_frozen_geometry_to_robot_1m,
    )

    if (not isinstance(snapshot, Mapping) or snapshot.get("pattern") not in TRIANGLE_PATTERNS
            or str(snapshot.get("scanner_source_timeframe", "")) != "5"
            or snapshot.get("robot_handoff_ready") is not True):
        raise RobotStateMachineError("Triangle requires proven M5 Scanner handoff")
    native = snapshot.get("geometry")
    if snapshot.get("pattern") != TRIANGLE_PATTERN:
        _validate_flat_triangle_geometry(native, snapshot["pattern"])
    source_ms = snapshot.get("scanner_source_candle_time_ms")
    try:
        if type(source_ms) is not int or source_ms <= 0 or source_ms % 300_000:
            raise RobotStateMachineError("Triangle source M5 time is invalid")
        expected = project_frozen_geometry_to_robot_1m(native, source_timeframe="5")
        anchor = build_scanner_geometry_cursor_anchor(
            geometry_index=expected["current_index"],
            source_candle_time_ms=source_ms, timeframe="1",
        )
    except (ScannerGeometryCursorError, KeyError, TypeError, ValueError) as exc:
        raise RobotStateMachineError("Triangle M5 geometry handoff is invalid") from exc
    if (snapshot.get("robot_geometry") != expected
            or snapshot.get("scanner_geometry_cursor") != anchor):
        raise RobotStateMachineError("Triangle M5 projection or cursor differs from source")
    return expected


@dataclass(frozen=True, slots=True)
class TriangleTargetingContext:
    """Two-sided frozen geometry at an explicitly supplied closed M1 cursor.

    Neither side is a signal to trade. No order, risk reservation, receipt
    or authorization is created by this immutable context.
    """

    geometry_index: int
    closed_at_ms: int
    upper_boundary: float
    lower_boundary: float
    apex_index: float


def triangle_targeting_context(
    signal_snapshot: Mapping[str, Any], *, geometry_index: int,
) -> TriangleTargetingContext:
    """Expose both targeting boundaries before any M1 breakout or retest.

    Caller owns the authoritative closed-M1 cursor and actual observation
    time. This function does not infer a direction, read current market data,
    require a candle crossing, or certify any L2/publicTrade window.
    """
    projected = _triangle_m5_projection(signal_snapshot)
    frozen = _snapshot_geometry(signal_snapshot)
    index = _geometry_index(geometry_index, "triangle.targeting_index")
    source_index = projected["current_index"]
    if not source_index + 4 <= index < frozen["apex_index"]:
        raise RobotStateMachineError("Triangle targeting cursor outside closed source/pre-apex interval")
    upper = boundary_price(signal_snapshot, side="upper", geometry_index=index)
    lower = boundary_price(signal_snapshot, side="lower", geometry_index=index)
    if not (math.isfinite(upper) and math.isfinite(lower) and upper > lower > 0):
        raise RobotStateMachineError("Triangle targeting boundaries are invalid")
    closed_at_ms = signal_snapshot["scanner_source_candle_time_ms"] + (
        index - source_index + 1
    ) * 60_000
    return TriangleTargetingContext(index, closed_at_ms, upper, lower, frozen["apex_index"])


def triangle_flow_bounds(record, event_ms: int):
    """Existing frozen geometry at an actual market-event time, not a candle signal.

    Use the canonical M1 coordinate of the currently forming candle; neither
    its close nor a direction/retest is required. Reject unobservable source
    history, a future-dependent state cursor, expired geometry or invalid
    projection. The market observer supplies the independent causal clock.
    This callback grants no execution or admission authority.
    """
    from decimal import Decimal
    from scanner_geometry_cursor import (
        ScannerGeometryCursorError, project_latest_geometry_index,
    )

    try:
        if (type(event_ms) is not int or event_ms <= 0
                or record.status != "APPROVED"
                or record.trading_account_id.value != "paper"
                or record.signal_snapshot.get("symbol") != record.symbol.value
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= event_ms):
            return None
        snapshot, state = record.signal_snapshot, record.robot_state
        if (snapshot.get("pattern") not in TRIANGLE_PATTERNS
                or state.get("phase") not in (
                    PHASE_WAITING_BREAKOUT, PHASE_WAITING_RETEST, PHASE_RETEST_DETECTED)
                or state.get("execution") not in (None, {})):
            return None
        frozen = _validate_state(snapshot, state)
        target = triangle_targeting_context(
            snapshot, geometry_index=state["geometry_cursor"],
        )
        source_ms = snapshot["scanner_source_candle_time_ms"]
        source_index = frozen["current_index"]
        if event_ms < target.closed_at_ms:
            return None
        # Reject the actual fractional apex time too, not only its M1 bucket.
        coordinate = Decimal(source_index) + (
            Decimal(event_ms - source_ms) / Decimal(60_000))
        if coordinate >= Decimal(str(target.apex_index)):
            return None
        index = project_latest_geometry_index(
            snapshot, latest_closed_candle_time_ms=event_ms // 60_000 * 60_000,
        )
        # Reuse the same frozen line evaluator as the closed-candle lifecycle.
        lower = Decimal(str(boundary_price(snapshot, side="lower", geometry_index=index)))
        upper = Decimal(str(boundary_price(snapshot, side="upper", geometry_index=index)))
        if not (lower.is_finite() and upper.is_finite() and 0 < lower < upper):
            return None
        return lower, upper
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError,
            RobotStateMachineError, ScannerGeometryCursorError):
        return None


def wedge_flow_bounds(record, event_ms: int, *, account="paper"):
    """Frozen Wedge boundaries in the forming M1 slot, without a candle trigger."""
    from decimal import Decimal
    from scanner_geometry_cursor import (
        ScannerGeometryCursorError, build_scanner_geometry_cursor_anchor,
        project_frozen_geometry_to_robot_1m, project_latest_geometry_index,
    )

    try:
        snapshot, state = record.signal_snapshot, record.robot_state
        if (type(event_ms) is not int or event_ms <= 0
                or record.status != "APPROVED"
                or not isinstance(account, str)
                or not (account == "paper" or (
                    account.startswith("simulation:")
                    and len(account) > len("simulation:")
                ))
                or record.trading_account_id.value != account
                or snapshot.get("symbol") != record.symbol.value
                or snapshot.get("pattern") not in _PATTERN_DIRECTION
                or state.get("phase") != PHASE_WAITING_BREAKOUT
                or state.get("execution") not in (None, {})
                or state.get("breakout_index") is not None
                or state.get("retest_index") is not None
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= event_ms):
            return None
        frozen = _validate_state(snapshot, state)
        timeframe = snapshot.get("scanner_source_timeframe")
        source_ms = snapshot.get("scanner_source_candle_time_ms")
        if (timeframe not in ("1", "5")
                or type(source_ms) is not int or source_ms <= 0
                or source_ms % (int(timeframe) * 60_000)
                or snapshot.get("robot_handoff_ready") is not True):
            return None
        expected = project_frozen_geometry_to_robot_1m(
            snapshot["geometry"], source_timeframe=timeframe,
        )
        source_index = expected["current_index"]
        if (snapshot.get("robot_geometry") != expected
                or snapshot.get("scanner_geometry_cursor") != build_scanner_geometry_cursor_anchor(
                    geometry_index=source_index, source_candle_time_ms=source_ms, timeframe="1")
                or state["geometry_cursor"] < source_index
                or event_ms < source_ms + int(timeframe) * 60_000
                or event_ms < source_ms + (state["geometry_cursor"] - source_index + 1) * 60_000):
            return None
        coordinate = Decimal(source_index) + Decimal(event_ms - source_ms) / Decimal(60_000)
        if coordinate >= Decimal(str(frozen["apex_index"])):
            return None
        index = project_latest_geometry_index(
            snapshot, latest_closed_candle_time_ms=event_ms // 60_000 * 60_000,
        )
        lower = Decimal(str(boundary_price(snapshot, side="lower", geometry_index=index)))
        upper = Decimal(str(boundary_price(snapshot, side="upper", geometry_index=index)))
        if not (lower.is_finite() and upper.is_finite() and 0 < lower < upper):
            return None
        return lower, upper
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError,
            RobotStateMachineError, ScannerGeometryCursorError):
        return None


def initialize_head_shoulders_targeting(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Inert M5 aiming state, never a candle-derived execution permission."""
    from geometry.head_shoulders import head_shoulders_source_eligible

    if not isinstance(candidate, Mapping) or candidate.get("status") != "APPROVED":
        raise RobotStateMachineError("H&S candidate is not approved")
    snapshot = candidate.get("signal_snapshot")
    if (not isinstance(snapshot, dict)
            or snapshot.get("pattern") not in HEAD_SHOULDERS_PATTERNS
            or snapshot.get("robot_handoff_ready") is not True
            or not head_shoulders_source_eligible(snapshot)):
        raise RobotStateMachineError("H&S targeting source is unproven")
    return {"pattern": snapshot["pattern"], "phase": PHASE_WAITING_BREAKOUT,
            "direction": None, "state_version": STATE_VERSION, "breakout_index": None}


def initialize_triangle_from_m5(candidate: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """Stage the candle context; skip all M1 constituents of the closed M5 bar."""
    if not isinstance(candidate, Mapping) or candidate.get("status") != "APPROVED":
        raise RobotStateMachineError("Triangle candidate is not approved")
    snapshot = candidate.get("signal_snapshot")
    expected = _triangle_m5_projection(snapshot)
    state, event = initialize_state(
        {**candidate, "timeframe": "1"}, triangle_enabled=True,
    )
    last_source_m1 = expected["current_index"] + 4
    state["geometry_cursor"] = last_source_m1
    if last_source_m1 >= expected["apex"]["index"]:
        state["phase"] = PHASE_EXPIRED_AT_APEX
        state["last_event"] = EVENT_EXPIRED_AT_APEX
        event = EVENT_EXPIRED_AT_APEX
    return state, event


def triangle_snapshot_live_at(snapshot: Mapping[str, Any], event_ms: int) -> bool:
    """Frozen M5 targeting lifetime, not a directional trade signal."""
    from decimal import Decimal
    if type(event_ms) is not int or event_ms <= 0:
        raise RobotStateMachineError("Triangle targeting clock is invalid")
    projected = _triangle_m5_projection(snapshot)
    source_ms = snapshot["scanner_source_candle_time_ms"]
    if event_ms < source_ms + 300_000:
        raise RobotStateMachineError("Triangle source M5 is not closed")
    coordinate = Decimal(projected["current_index"]) + Decimal(event_ms-source_ms)/Decimal(60_000)
    if coordinate >= Decimal(str(projected["apex"]["index"])):
        return False
    triangle_targeting_context(snapshot, geometry_index=int(coordinate))
    return True


def _validate_state(signal_snapshot: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(state, Mapping):
        raise RobotStateMachineError("state must be a mapping")
    if state.get("state_version") != STATE_VERSION:
        raise RobotStateMachineError("unsupported Robot state version")

    frozen = _snapshot_geometry(signal_snapshot)
    if state.get("pattern") != frozen["pattern"]:
        raise RobotStateMachineError("state pattern differs from frozen snapshot")
    if frozen["pattern"] in TRIANGLE_PATTERNS:
        direction = state.get("direction")
        source_end = frozen["current_index"]
        if signal_snapshot.get("scanner_source_timeframe") == "5":
            source_end += 4
        cursor = _geometry_index(state.get("geometry_cursor"), "state.geometry_cursor")
        if cursor < source_end:
            raise RobotStateMachineError("Triangle cursor predates closed source candle")
        breakout = state.get("breakout_index")
        phase = state.get("phase")
        if direction is None:
            if breakout is not None or phase not in (PHASE_WAITING_BREAKOUT, PHASE_EXPIRED_AT_APEX):
                raise RobotStateMachineError("Triangle direction is not bound")
        else:
            allowed = triangle_pattern_directions(frozen["pattern"])
            if direction not in allowed or phase == PHASE_WAITING_BREAKOUT:
                raise RobotStateMachineError("Triangle direction is invalid")
            index = _geometry_index(breakout, "triangle.breakout_index")
            cursor = _geometry_index(state.get("geometry_cursor"), "state.geometry_cursor")
            close = _finite_number(state.get("breakout_close"), "triangle.breakout_close")
            side = "upper" if direction == DIRECTION_LONG else "lower"
            level = boundary_price(signal_snapshot, side=side, geometry_index=index)
            if not (source_end < index <= cursor and index < frozen["apex_index"]
                    and close > 0 and (close > level if direction == DIRECTION_LONG else close < level)):
                raise RobotStateMachineError("Triangle breakout direction proof is invalid")
            if phase == PHASE_RETEST_DETECTED:
                retest = _geometry_index(state.get("retest_index"), "triangle.retest_index")
                extreme = _finite_number(state.get("retest_extreme"), "triangle.retest_extreme")
                retest_close = _finite_number(state.get("retest_close"), "triangle.retest_close")
                level = boundary_price(signal_snapshot, side=side, geometry_index=retest)
                if not (index < retest <= cursor and retest < frozen["apex_index"]
                        and extreme > 0 and retest_close > 0
                        and (extreme <= level < retest_close if direction == DIRECTION_LONG
                             else retest_close < level <= extreme)):
                    raise RobotStateMachineError("Triangle retest proof is invalid")
        frozen["direction"] = direction
    elif state.get("direction") != frozen["direction"]:
        raise RobotStateMachineError("state direction differs from frozen snapshot")

    phase = state.get("phase")
    if phase not in {
        PHASE_WAITING_BREAKOUT,
        PHASE_WAITING_RETEST,
        PHASE_RETEST_DETECTED,
        PHASE_EXPIRED_AT_APEX,
    }:
        raise RobotStateMachineError("invalid Robot lifecycle phase")

    _geometry_index(state.get("geometry_cursor"), "state.geometry_cursor")
    return frozen


def triangle_retest_context(
    signal_snapshot: Mapping[str, Any], state: Mapping[str, Any],
) -> tuple[str, float]:
    """Read verified candle retest as context, never as entry authority."""
    frozen = _validate_state(signal_snapshot, state)
    if frozen["pattern"] not in TRIANGLE_PATTERNS or state["phase"] != PHASE_RETEST_DETECTED:
        raise RobotStateMachineError("Triangle confirmed retest context is unavailable")
    return frozen["direction"], _finite_number(state.get("retest_extreme"), "triangle.retest_extreme")


def process_closed_candle(
    signal_snapshot: Mapping[str, Any],
    state: Mapping[str, Any],
    candle: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    """Advance the lifecycle by exactly one authoritative closed 1m candle.

    ``geometry_index`` must be expressed in the same index space as the frozen
    Scanner GeometryModel. Older/replayed candles are ignored idempotently.
    """

    frozen = _validate_state(signal_snapshot, state)
    if not isinstance(candle, Mapping):
        raise RobotStateMachineError("candle must be a mapping")
    if candle.get("closed") is not True:
        raise RobotStateMachineError("only authoritative closed candles are accepted")
    if str(candle.get("timeframe", "")).strip() != "1":
        raise RobotStateMachineError("only 1m candles are accepted")

    new_state = deepcopy(dict(state))
    if new_state["phase"] in _TERMINAL_PHASES:
        return new_state, EVENT_TERMINAL

    index = _geometry_index(candle.get("geometry_index"))
    cursor = _geometry_index(new_state.get("geometry_cursor"), "state.geometry_cursor")
    if index <= cursor:
        return new_state, EVENT_IGNORED_STALE

    high = _finite_number(candle.get("high"), "candle.high")
    low = _finite_number(candle.get("low"), "candle.low")
    close = _finite_number(candle.get("close"), "candle.close")
    if low > high:
        raise RobotStateMachineError("candle low exceeds high")
    triangle = frozen["pattern"] in TRIANGLE_PATTERNS
    if triangle and not (0 < low <= close <= high):
        raise RobotStateMachineError("Triangle candle OHLC is invalid")
    if triangle and index < frozen["apex_index"] and index != cursor + 1:
        raise RobotStateMachineError("Triangle requires contiguous closed M1 evidence")

    new_state["geometry_cursor"] = index

    if index >= frozen["apex_index"]:
        new_state["phase"] = PHASE_EXPIRED_AT_APEX
        new_state["last_event"] = EVENT_EXPIRED_AT_APEX
        return new_state, EVENT_EXPIRED_AT_APEX

    if new_state["phase"] == PHASE_WAITING_BREAKOUT:
        if triangle:
            upper = boundary_price(signal_snapshot, side="upper", geometry_index=index)
            lower = boundary_price(signal_snapshot, side="lower", geometry_index=index)
            if not (upper > lower > 0):
                raise RobotStateMachineError("Triangle boundaries are invalid")
            allowed = triangle_pattern_directions(frozen["pattern"])
            direction = (DIRECTION_LONG if close > upper and DIRECTION_LONG in allowed else
                         DIRECTION_SHORT if close < lower and DIRECTION_SHORT in allowed else None)
            if direction is None:
                new_state["last_event"] = EVENT_NO_TRANSITION
                return new_state, EVENT_NO_TRANSITION
            frozen["direction"] = direction
            new_state["direction"] = direction
            new_state["breakout_close"] = close
        boundary_side = "upper" if frozen["direction"] == DIRECTION_LONG else "lower"
        boundary = boundary_price(
            signal_snapshot,
            side=boundary_side,
            geometry_index=index,
        )
        broke_out = (
            close > boundary
            if frozen["direction"] == DIRECTION_LONG
            else close < boundary
        )
        if broke_out:
            new_state["phase"] = PHASE_WAITING_RETEST
            new_state["breakout_index"] = index
            new_state["last_event"] = EVENT_BREAKOUT
            return new_state, EVENT_BREAKOUT

        new_state["last_event"] = EVENT_NO_TRANSITION
        return new_state, EVENT_NO_TRANSITION

    if new_state["phase"] == PHASE_WAITING_RETEST:
        boundary_side = "upper" if frozen["direction"] == DIRECTION_LONG else "lower"
        boundary = boundary_price(
            signal_snapshot,
            side=boundary_side,
            geometry_index=index,
        )
        touched = (
            low <= boundary
            if frozen["direction"] == DIRECTION_LONG
            else high >= boundary
        )
        if triangle:
            touched = touched and (close > boundary if frozen["direction"] == DIRECTION_LONG
                                   else close < boundary)
        if touched:
            new_state["phase"] = PHASE_RETEST_DETECTED
            new_state["retest_index"] = index
            if triangle:
                new_state["retest_extreme"] = low if frozen["direction"] == DIRECTION_LONG else high
                new_state["retest_close"] = close
            new_state["last_event"] = EVENT_RETEST
            return new_state, EVENT_RETEST

        new_state["last_event"] = EVENT_NO_TRANSITION
        return new_state, EVENT_NO_TRANSITION

    raise RobotStateMachineError("unreachable Robot lifecycle phase")


def replay_closed_candles(
    signal_snapshot: Mapping[str, Any],
    state: Mapping[str, Any],
    candles: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Replay authoritative closed candles through the existing transition function.

    This is deliberately only an orchestration helper: all lifecycle semantics,
    validation, stale-candle idempotency, frozen-boundary checks, and apex expiry
    remain owned by ``process_closed_candle``. Replay stops as soon as the state
    reaches a terminal lifecycle phase so later evidence cannot mutate a completed
    retest or an expired setup.
    """

    new_state = deepcopy(dict(state))
    events: list[str] = []
    for candle in candles:
        new_state, event = process_closed_candle(signal_snapshot, new_state, candle)
        events.append(event)
        if new_state.get("phase") in _TERMINAL_PHASES:
            break
    return new_state, tuple(events)


def resume_without_replay(
    signal_snapshot: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    latest_geometry_index: int,
) -> tuple[dict[str, Any], str]:
    """Advance the cursor after downtime without evaluating missed candles."""

    frozen = _validate_state(signal_snapshot, state)
    new_state = deepcopy(dict(state))
    if new_state["phase"] in _TERMINAL_PHASES:
        return new_state, EVENT_TERMINAL

    latest = _geometry_index(latest_geometry_index, "latest_geometry_index")
    cursor = _geometry_index(new_state["geometry_cursor"], "state.geometry_cursor")
    if latest < cursor:
        raise RobotStateMachineError("resume cursor cannot move backwards")
    if latest == cursor:
        return new_state, EVENT_IGNORED_STALE

    if frozen["pattern"] in TRIANGLE_PATTERNS and latest < frozen["apex_index"]:
        raise RobotStateMachineError("Triangle requires closed M1 replay after downtime")
    new_state["geometry_cursor"] = latest
    if latest >= frozen["apex_index"]:
        new_state["phase"] = PHASE_EXPIRED_AT_APEX
        new_state["last_event"] = EVENT_EXPIRED_AT_APEX
        return new_state, EVENT_EXPIRED_AT_APEX

    new_state["last_event"] = EVENT_RESUMED_WITHOUT_REPLAY
    return new_state, EVENT_RESUMED_WITHOUT_REPLAY
