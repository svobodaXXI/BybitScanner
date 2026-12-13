"""Pattern-specific closed-candle freshness evidence for PAPER_AUTO admission.

The Wedge proof (``scanner_geometry_cursor`` + ``robot_state_machine``) replays
closed 1m candles against a frozen cursor and apex. IKIGAI_BOX, L-shape and standalone MIRROR have
neither: their frozen terms are a TAKE price (Box) or a target/stop pair
(L-shape), and their lifecycle ends when price reaches them. This module proves
that, and only that, from authoritative closed candles of the pattern's own
source timeframe. Nothing is synthesised: a missing candle, a gap, an
unreadable term or a signal too old to cover fails closed (an exception here,
``None`` for the policy, which turns it into WAIT).

* IKIGAI_BOX (``DOCUMENTS/IKIGAI_BOX_STRATEGY_SPEC.md``, owner correction
  2026-09-29): stale/completed once a closed candle opening after the decision
  candle (``decision_time_ms`` is that candle's open time) printed
  ``high >= take`` (LONG) / ``low <= take`` (SHORT).
* L-shape (``robot_l_shape.invalidation_event``): stale once a closed candle
  after the breakout candle touched the frozen target or stop.
"""

from __future__ import annotations

import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping

import robot_l_shape
from scanner_geometry_cursor import load_scanner_catchup_closed_candles

KIND_BOX = "IKIGAI_BOX"
KIND_L_SHAPE = "L-shape"
KIND_MIRROR = "MIRROR"
KIND_HEAD_SHOULDERS = "HEAD_SHOULDERS"
_HEAD_SHOULDERS_PATTERNS = ("Head and Shoulders", "Inverse Head and Shoulders")

# A kline request is bounded; a signal older than this cannot be proven fresh.
MAX_LOOKBACK_CANDLES = 600
_MINUTE_MS = 60_000


class PatternFreshnessError(RuntimeError):
    """Freshness cannot be proven from the frozen terms or the candle evidence."""


def freshness_kind(signal_snapshot: Any) -> str | None:
    """The pattern kind handled here, or None (Wedge keeps the cursor/apex proof)."""
    if not isinstance(signal_snapshot, Mapping):
        return None
    if str(signal_snapshot.get("pattern", "")).strip() == KIND_BOX:
        return KIND_BOX
    if signal_snapshot.get("pattern") in _HEAD_SHOULDERS_PATTERNS:
        return KIND_HEAD_SHOULDERS
    if robot_l_shape.is_mirror_snapshot(signal_snapshot):
        return KIND_MIRROR
    if robot_l_shape.is_l_shape_snapshot(signal_snapshot):
        return KIND_L_SHAPE
    return None


def _decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise PatternFreshnessError(f"{name} is invalid")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PatternFreshnessError(f"{name} is invalid") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise PatternFreshnessError(f"{name} must be positive and finite")
    return parsed


def _timestamp(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PatternFreshnessError(f"{name} is invalid")
    return value


def _interval_ms(timeframe: Any) -> int:
    text = str(timeframe).strip()
    if not text.isdecimal() or int(text) <= 0:
        raise PatternFreshnessError("source timeframe must be a positive minute interval")
    return int(text) * _MINUTE_MS


class _Terms:
    """What the freshness proof needs: the timeline anchor and the end condition."""

    __slots__ = ("kind", "timeframe", "interval_ms", "first_open_ms", "direction", "levels")

    def __init__(self, kind, timeframe, interval_ms, first_open_ms, direction, levels):
        self.kind = kind
        self.timeframe = timeframe
        self.interval_ms = interval_ms
        # Open time of the first candle that counts as "after the signal".
        self.first_open_ms = first_open_ms
        self.direction = direction
        # Box: (take,). L-shape: (target, stop).
        self.levels = levels


def _box_terms(snapshot: Mapping[str, Any]) -> _Terms:
    identity = snapshot.get("identity")
    plan = snapshot.get("plan")
    if not isinstance(identity, Mapping) or not isinstance(plan, Mapping):
        raise PatternFreshnessError("Box identity and plan are required")
    direction = str(plan.get("direction", "")).strip().upper()
    if direction not in ("LONG", "SHORT") or direction != str(identity.get("direction", "")).strip().upper():
        raise PatternFreshnessError("Box direction is invalid")
    timeframe = str(identity.get("timeframe", "")).strip()
    interval = _interval_ms(timeframe)
    decision_time = _timestamp(snapshot.get("decision_time_ms"), "decision_time_ms")
    if decision_time % interval:
        raise PatternFreshnessError("Box decision time is not aligned to its candle grid")
    take = _decimal(plan.get("take_price"), "plan.take_price")
    # decision_time_ms is the OPEN time of the last closed candle the Scanner used
    # (ikigai_box_scanner.box_robot_formation: closed.iloc[as_of_index]["time"]); that
    # candle was already vetted by box_first_grid_already_completed, and the plan is
    # created while the next candle is forming. Only candles opening after it are
    # post-signal evidence, so the decision candle itself is never re-judged.
    return _Terms(KIND_BOX, timeframe, interval, decision_time + interval, direction, (take,))


def _l_shape_terms(snapshot: Mapping[str, Any]) -> _Terms:
    try:
        frozen = robot_l_shape.frozen_terms(snapshot)
    except robot_l_shape.RobotLShapeError as exc:
        raise PatternFreshnessError("L-shape frozen terms are invalid") from exc
    interval = _interval_ms(frozen.source_timeframe)
    if frozen.breakout_time_ms % interval:
        raise PatternFreshnessError("L-shape breakout time is not aligned to its candle grid")
    return _Terms(
        KIND_L_SHAPE, frozen.source_timeframe, interval, frozen.breakout_time_ms + interval,
        frozen.direction, (frozen.target, frozen.stop),
    )


def _head_shoulders_terms(snapshot: Mapping[str, Any]) -> _Terms:
    from geometry.head_shoulders import head_shoulders_source_eligible

    if not head_shoulders_source_eligible(snapshot):
        raise PatternFreshnessError("H&S frozen source eligibility is unproven")
    geometry = snapshot["geometry"]
    source_open = _timestamp(snapshot["scanner_source_candle_time_ms"], "H&S source open")
    head = _decimal(geometry["anchors"][2]["price"], "H&S head")
    return _Terms(KIND_HEAD_SHOULDERS, "5", 300000, source_open + 300000,
                  geometry["direction"], (head,))


def _terms(snapshot: Mapping[str, Any]) -> _Terms:
    kind = freshness_kind(snapshot)
    if kind == KIND_HEAD_SHOULDERS:
        return _head_shoulders_terms(snapshot)
    if kind == KIND_BOX:
        return _box_terms(snapshot)
    if kind in (KIND_L_SHAPE, KIND_MIRROR):
        # Both have frozen target/stop and a closed-candle terminal condition.
        # For MIRROR breakout_time_ms is the confirming candle OPEN, so its
        # successor is the first post-confirmation candle to inspect.
        return _l_shape_terms(snapshot)
    raise PatternFreshnessError("pattern has no closed-candle freshness proof here")


def _closed_row(row: Any, terms: _Terms) -> dict[str, object]:
    try:
        time_ms = int(row["time"])
        high, low, close = float(row["high"]), float(row["low"]), float(row["close"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise PatternFreshnessError("closed candle evidence is invalid") from exc
    if time_ms <= 0 or not all(math.isfinite(v) for v in (high, low, close)) or low > high:
        raise PatternFreshnessError("closed candle evidence is invalid")
    return {
        "closed": True, "timeframe": terms.timeframe, "time_ms": time_ms,
        "high": high, "low": low, "close": close,
    }


def load_pattern_closed_candles(
    symbol: str,
    signal_snapshot: Mapping[str, Any],
    *,
    candle_loader: Callable[..., Any] | None = None,
    now_ms: int | None = None,
) -> tuple[dict[str, object], ...]:
    """Closed candles of the source timeframe strictly after the signal, contiguous.

    One bounded request. The newest returned kline is treated as still forming
    (the Scanner recovery convention) and dropped. An empty tuple means the load
    succeeded and no candle has closed since the signal: not a completion.
    """
    symbol_value = str(symbol).strip()
    if not symbol_value:
        raise PatternFreshnessError("symbol is required")
    terms = _terms(signal_snapshot)
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if terms.kind == KIND_HEAD_SHOULDERS and symbol_value != signal_snapshot.get("symbol"):
        raise PatternFreshnessError("H&S source symbol mismatch")
    if now < terms.first_open_ms:
        raise PatternFreshnessError("signal is in the future")
    wanted = (now - terms.first_open_ms) // terms.interval_ms + 3
    if wanted > MAX_LOOKBACK_CANDLES:
        raise PatternFreshnessError("signal is too old to prove freshness in one request")

    if candle_loader is None:
        from analyzer.candles import load_candles

        candle_loader = load_candles
    frame = candle_loader(symbol_value, terms.timeframe, max(3, wanted), minimum=2)
    if frame is None or len(frame) < 2 or not {"time", "high", "low", "close"}.issubset(frame.columns):
        raise PatternFreshnessError("closed candle evidence is unavailable")

    if terms.kind == KIND_HEAD_SHOULDERS:
        # Exact source parity and current closed frontier. A stale cached
        # response, missing source bar or correction cannot renew targeting.
        source = signal_snapshot["geometry_snapshot"]["bars"][-1]
        columns = ("open", "high", "low", "close")
        try:
            if "open" not in frame.columns:
                raise PatternFreshnessError("H&S source OHLC unavailable")
            raw_times = list(frame["time"])
            times = [int(value) for value in raw_times]
            if (any(isinstance(raw, bool) or raw != stamp or stamp % terms.interval_ms
                    for raw, stamp in zip(raw_times, times))
                    or times != sorted(set(times))):
                raise PatternFreshnessError("H&S source clock invalid")
            source_index = times.index(source["open_time_ms"])
            if any(_decimal(frame.iloc[source_index][key], key) != _decimal(source[key], key)
                   for key in columns):
                raise PatternFreshnessError("H&S source candle changed")
            frontier = now // terms.interval_ms * terms.interval_ms
            if times[-1] != frontier:
                raise PatternFreshnessError("H&S latest candle is unavailable")
        except (ValueError, KeyError, TypeError, ArithmeticError, IndexError) as exc:
            raise PatternFreshnessError("H&S source continuity is unproven") from exc
    closed = [_closed_row(frame.iloc[position], terms) for position in range(len(frame) - 1)]
    times = [candle["time_ms"] for candle in closed]
    if times != sorted(set(times)):
        raise PatternFreshnessError("closed candle evidence is unordered or duplicated")
    # The evidence must reach the signal: the newest closed bar cannot predate the bar before it.
    if times[-1] < terms.first_open_ms - terms.interval_ms:
        raise PatternFreshnessError("closed candle evidence does not reach the signal time")
    after = [candle for candle in closed if candle["time_ms"] >= terms.first_open_ms]
    expected = list(range(terms.first_open_ms, terms.first_open_ms + len(after) * terms.interval_ms,
                          terms.interval_ms))
    if [candle["time_ms"] for candle in after] != expected:
        raise PatternFreshnessError("closed candle range after the signal is incomplete")
    return tuple(after)


def pattern_candidate_fresh(
    signal_snapshot: Mapping[str, Any], candles: tuple[Mapping[str, Any], ...],
    *, now_ms: int | None = None,
) -> bool:
    """False once the frozen end condition was reached, True if it provably was not.

    Raises ``PatternFreshnessError`` for an unsupported pattern, unreadable frozen
    terms or candles that are not the contiguous post-signal range.
    """
    terms = _terms(signal_snapshot)
    expected_time = terms.first_open_ms
    hs = terms.kind == KIND_HEAD_SHOULDERS
    if hs:
        from geometry.head_shoulders import frozen_head_shoulders_neckline_query

        now = int(time.time() * 1000) if now_ms is None else now_ms
        if type(now) is not int or now < expected_time:
            raise PatternFreshnessError("H&S freshness clock invalid")
        frontier = now // terms.interval_ms * terms.interval_ms
        if len(candles) != (frontier - expected_time) // terms.interval_ms:
            raise PatternFreshnessError("H&S closed evidence does not reach current frontier")
        query = frozen_head_shoulders_neckline_query(signal_snapshot)
        if query is None:
            raise PatternFreshnessError("H&S frozen neckline unavailable")
        _, neck_at = query
        bars = signal_snapshot["geometry_snapshot"]["bars"]
        first_anchor = bars[signal_snapshot["geometry"]["anchors"][0]["index"]]["open_time_ms"]
        # The original analysed closed-window length is the context, not a
        # newly assigned timer. Once E1 rolls out, the frozen idea is no longer
        # local to that context. Never refit or refresh the formation.
        context_lost = first_anchor < frontier - len(bars) * terms.interval_ms
        terminal = context_lost
    for candle in candles:
        if (not isinstance(candle, Mapping) or candle.get("closed") is not True
                or str(candle.get("timeframe", "")).strip() != terms.timeframe
                or candle.get("time_ms") != expected_time):
            raise PatternFreshnessError("candles are not the contiguous post-signal range")
        expected_time += terms.interval_ms
        high = _decimal(candle.get("high"), "candle.high")
        low = _decimal(candle.get("low"), "candle.low")
        if low > high:
            raise PatternFreshnessError("candle low exceeds high")
        if terms.kind == KIND_BOX:
            (take,) = terms.levels
            if (high >= take) if terms.direction == "LONG" else (low <= take):
                return False
        elif hs:
            from fractions import Fraction

            close = _decimal(candle.get("close"), "candle.close")
            if not low <= close <= high:
                raise PatternFreshnessError("H&S candle close outside range")
            neck = neck_at(expected_time)
            (head,) = terms.levels
            if neck is None:
                terminal = True
            elif terms.direction == "LONG":
                terminal = terminal or low < head or Fraction(close) > neck
            else:
                terminal = terminal or high > head or Fraction(close) < neck
        elif robot_l_shape.invalidation_event(signal_snapshot, candle) is not None:
            return False
    return not terminal if hs else True


def freshness_fetch(
    wedge_fetch: Callable[[str, Mapping[str, Any]], tuple],
    *,
    pattern_fetch: Callable[[str, Mapping[str, Any]], tuple] = load_pattern_closed_candles,
) -> Callable[[str, Mapping[str, Any]], tuple]:
    """Route Box / L-shape / MIRROR to shared evidence; Wedge keeps its fetch."""

    def fetch(symbol: str, signal_snapshot: Mapping[str, Any]) -> tuple:
        if freshness_kind(signal_snapshot) is None:
            return wedge_fetch(symbol, signal_snapshot)
        return pattern_fetch(symbol, signal_snapshot)

    return fetch
