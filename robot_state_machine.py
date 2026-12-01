"""Pure Robot v0.1 breakout/retest lifecycle over frozen Scanner geometry.

This module consumes already-approved immutable Scanner snapshots and closed 1m
candles expressed in the frozen geometry index space. It never refits geometry
and performs no order execution, sizing, STOP/TAKE, or market-data transport.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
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
    if pattern not in _PATTERN_DIRECTION and pattern != TRIANGLE_PATTERN:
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
    if pattern == TRIANGLE_PATTERN:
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
    candidate: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    """Create lifecycle state for one approved immutable candidate."""

    if not isinstance(candidate, Mapping):
        raise RobotStateMachineError("candidate must be a mapping")
    if candidate.get("status") != "APPROVED":
        raise RobotStateMachineError("candidate must be APPROVED")
    if str(candidate.get("timeframe", "")).strip() != "1":
        raise RobotStateMachineError("Robot v0.1 breakout lifecycle requires 1m signal")

    snapshot = candidate.get("signal_snapshot")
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


def _validate_state(signal_snapshot: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(state, Mapping):
        raise RobotStateMachineError("state must be a mapping")
    if state.get("state_version") != STATE_VERSION:
        raise RobotStateMachineError("unsupported Robot state version")

    frozen = _snapshot_geometry(signal_snapshot)
    if state.get("pattern") != frozen["pattern"]:
        raise RobotStateMachineError("state pattern differs from frozen snapshot")
    if frozen["pattern"] == TRIANGLE_PATTERN:
        direction = state.get("direction")
        breakout = state.get("breakout_index")
        phase = state.get("phase")
        if direction is None:
            if breakout is not None or phase not in (PHASE_WAITING_BREAKOUT, PHASE_EXPIRED_AT_APEX):
                raise RobotStateMachineError("Triangle direction is not bound")
        else:
            if direction not in (DIRECTION_LONG, DIRECTION_SHORT) or phase == PHASE_WAITING_BREAKOUT:
                raise RobotStateMachineError("Triangle direction is invalid")
            index = _geometry_index(breakout, "triangle.breakout_index")
            cursor = _geometry_index(state.get("geometry_cursor"), "state.geometry_cursor")
            close = _finite_number(state.get("breakout_close"), "triangle.breakout_close")
            side = "upper" if direction == DIRECTION_LONG else "lower"
            level = boundary_price(signal_snapshot, side=side, geometry_index=index)
            if not (frozen["current_index"] < index <= cursor and index < frozen["apex_index"]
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
    triangle = frozen["pattern"] == TRIANGLE_PATTERN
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
            direction = DIRECTION_LONG if close > upper else DIRECTION_SHORT if close < lower else None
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

    if frozen["pattern"] == TRIANGLE_PATTERN and latest < frozen["apex_index"]:
        raise RobotStateMachineError("Triangle requires closed M1 replay after downtime")
    new_state["geometry_cursor"] = latest
    if latest >= frozen["apex_index"]:
        new_state["phase"] = PHASE_EXPIRED_AT_APEX
        new_state["last_event"] = EVENT_EXPIRED_AT_APEX
        return new_state, EVENT_EXPIRED_AT_APEX

    new_state["last_event"] = EVENT_RESUMED_WITHOUT_REPLAY
    return new_state, EVENT_RESUMED_WITHOUT_REPLAY
