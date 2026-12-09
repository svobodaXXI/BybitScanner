"""Closed-candle double TOP/BOTTOM neckline confirmation, PAPER pattern primitive.

No orders and no alternative Robot engine. Signal only on the *last* fully
closed bar crossing a neck established by two distinct pivot extrema.
Both pivots and neckline must be formed strictly before the confirming bar.
A wick beyond the neck, an old confirmation, or unequal peaks cannot trigger.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Mapping, Sequence


@dataclass(frozen=True, slots=True)
class DoubleExtremum:
    pattern: str
    direction: str
    first_pivot_index: int
    neck_index: int
    second_pivot_index: int
    confirmed_index: int
    neckline: Decimal
    extreme: Decimal
    target: Decimal
    stop: Decimal


def _price(candle: Mapping[str, object], key: str) -> Decimal:
    try:
        value = candle[key]
        if isinstance(value, bool):
            raise ValueError
        number = Decimal(str(value))
        if number <= 0 or not number.is_finite():
            raise ValueError
        return number
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("invalid closed OHLC bar") from exc


def _double_pairs(highs, lows, direction, pivot_span, before_index,
                  max_extreme_difference_fraction, min_neck_depth_fraction):
    """Existing distinct pivot/depth rules; right neighbor must precede before_index."""
    prices = highs if direction == "SHORT" else lows
    opposite = lows if direction == "SHORT" else highs
    cmp_pivot = max if direction == "SHORT" else min
    pivots = [
        i for i in range(pivot_span, before_index - pivot_span)
        if prices[i] == cmp_pivot(prices[i - pivot_span:i + pivot_span + 1])
        and all(prices[i] != prices[j] for j in range(i - pivot_span, i + pivot_span + 1) if j != i)
    ]
    for second in reversed(pivots):
        if second + pivot_span >= before_index:
            continue
        for first in reversed([i for i in pivots if i + pivot_span + 1 < second]):
            extreme_a, extreme_b = prices[first], prices[second]
            if abs(extreme_a - extreme_b) / max(extreme_a, extreme_b) > max_extreme_difference_fraction:
                continue
            interior = range(first + 1, second)
            if not interior:
                continue
            neck_index = (min(interior, key=lambda j: lows[j])
                          if direction == "SHORT" else max(interior, key=lambda j: highs[j]))
            neck = opposite[neck_index]
            extreme = max(extreme_a, extreme_b) if direction == "SHORT" else min(extreme_a, extreme_b)
            depth = extreme - neck if direction == "SHORT" else neck - extreme
            if depth <= 0 or depth / extreme < min_neck_depth_fraction:
                continue
            yield first, neck_index, second, neck, extreme, depth


def detect_confirmed_double_extremum(
    closed_candles: Sequence[Mapping[str, object]], *,
    pivot_span: int = 1,
    max_extreme_difference_fraction: Decimal = Decimal("0.005"),
    min_neck_depth_fraction: Decimal = Decimal("0.003"),
) -> DoubleExtremum | None:
    """Use only CLOSED candle records; the caller excludes a forming bar.

    Two nonadjacent pivot peaks/troughs, an intervening opposite pivot and
    an independently closed neckline break constitute confirmation.
    A confirming close must cross the neck from its preceding close, not
    merely still be below/above it after an earlier break.
    """
    if not isinstance(pivot_span, int) or isinstance(pivot_span, bool) or pivot_span < 1:
        return None
    if (not max_extreme_difference_fraction.is_finite()
            or not min_neck_depth_fraction.is_finite()
            or not (Decimal("0") < max_extreme_difference_fraction < Decimal("0.1"))
            or not (Decimal("0") < min_neck_depth_fraction < Decimal("0.1"))):
        return None
    n = len(closed_candles)
    if n < 2 * pivot_span + 6:
        return None
    try:
        highs = [_price(c, "high") for c in closed_candles]
        lows = [_price(c, "low") for c in closed_candles]
        closes = [_price(c, "close") for c in closed_candles]
        if any(lo > hi or not lo <= close <= hi
               for lo, hi, close in zip(lows, highs, closes)):
            return None
    except (ValueError, TypeError):
        return None
    confirm = n - 1
    # A second extremum must be a proven pivot BEFORE the confirming candle.
    for direction in ("SHORT", "LONG"):
        for first, neck_index, second, neck, extreme, depth in _double_pairs(
            highs, lows, direction, pivot_span, confirm,
            max_extreme_difference_fraction, min_neck_depth_fraction,
        ):
            if direction == "SHORT":
                if not (closes[-2] >= neck and closes[-1] < neck):
                    continue
                stop = extreme
                target = neck - depth
            else:
                if not (closes[-2] <= neck and closes[-1] > neck):
                    continue
                stop = extreme
                target = neck + depth
            if target <= 0:
                continue
            return DoubleExtremum(
                pattern="Double Top" if direction == "SHORT" else "Double Bottom",
                direction=direction,
                first_pivot_index=first, neck_index=neck_index,
                second_pivot_index=second, confirmed_index=confirm,
                neckline=neck, extreme=extreme, target=target, stop=stop,
            )
    return None


def frozen_neckline_snapshot(
    symbol: str, timeframe: str, candles: Sequence[Mapping[str, object]],
) -> dict[str, object] | None:
    """Legacy neckline geometry snapshot (read-only auxiliary context).

    Retains historical STOP/target values for replay, but explicitly refuses
    standalone Robot admission or orders. New auxiliary context is produced
    separately by build_auxiliary_reversal_evidence with causal expiry.
    """
    if timeframe not in {"1", "5"} or not isinstance(symbol, str) or not symbol:
        return None
    found = detect_confirmed_double_extremum(candles)
    if found is None:
        return None
    try:
        import robot_l_shape
        last = candles[found.confirmed_index]
        open_time = last["time"]
        if isinstance(open_time, bool) or int(open_time) != open_time:
            return None
        open_ms = int(open_time)
        interval = int(timeframe) * 60_000
        if open_ms <= 0 or open_ms % interval:
            return None
        entry = _price(last, "close")
        stop = (_price(last, "high") if found.direction == "SHORT"
                else _price(last, "low"))
        target = found.target
        if not (target < entry < stop if found.direction == "SHORT"
                else stop < entry < target):
            return None
        gross_risk = abs(entry - stop)
        if gross_risk == 0:
            return None
        reward_risk = abs(entry - target) / gross_risk
        potential = abs(target - entry) / entry * Decimal("100")
        if potential < Decimal("0.8") or reward_risk < Decimal("2"):
            return None
        if robot_l_shape.net_reward_risk(
            found.direction, entry_price=entry,
            stop_price=stop, target_price=target,
        ) < Decimal("2"):
            return None
        return {
            "pattern": found.pattern, "symbol": symbol,
            "timeframe": timeframe, "scanner_source_timeframe": timeframe,
            # This is retained for immutable historical/visual inspection;
            # DT/DB is no longer a standalone Robot candidate.
            "scanner_observational_only": True,
            "robot_handoff_ready": False,
            "neckline_entry": {
                "direction": found.direction, "source_timeframe": timeframe,
                "breakout_time_ms": open_ms, "reference": str(entry),
                "target": str(target), "stop": str(stop),
                "structural_stop": str(stop), "stop_kind": "CONFIRMATION_EXTREME",
                "potential_percent": str(potential),
                "reward_risk": str(reward_risk),
                "neckline": str(found.neckline),
                "first_pivot_index": found.first_pivot_index,
                "second_pivot_index": found.second_pivot_index,
                "neck_index": found.neck_index,
                "confirmation": {
                    "timeframe": timeframe, "kind": "NECKLINE_BODY_CLOSE",
                    "close_time_ms": open_ms + interval, "close": str(entry),
                },
            },
        }
    except (TypeError, ValueError, ArithmeticError, KeyError,
            robot_l_shape.RobotLShapeError):
        return None


AUXILIARY_REVERSAL_VERSION = 1
# Only the current/next fully closed source window is relevant to a host.
AUXILIARY_MAX_AGE_BARS = 2
AUXILIARY_HOST_DIRECTIONS = {
    "Falling Wedge": "LONG", "Rising Wedge": "SHORT",
}


def build_auxiliary_reversal_evidence(
    symbol: str, timeframe: str, closed_candles: Sequence[Mapping[str, object]],
    *, now_ms: int,
) -> dict[str, object] | None:
    """Causal, immutable Double Top/Bottom observation; NEVER an entry plan.

    Caller supplies only completed, consecutive source-TF bars. For a host
    pattern to use this observation it must pass attach_auxiliary_reversal.
    No Robot candidate, price plan, stop or execution authority is returned.
    """
    if type(now_ms) is not int or now_ms <= 0 or timeframe not in {"1", "5"}:
        return None
    if not isinstance(symbol, str) or not symbol.endswith("USDT") or not symbol.isupper():
        return None
    if not isinstance(closed_candles, (tuple, list)):
        return None
    interval = int(timeframe) * 60_000
    last_open = None
    digest_bars = []
    try:
        for candle in closed_candles:
            opened = candle["time"]
            if type(opened) is not int or opened <= 0 or opened % interval:
                return None
            if last_open is not None and opened != last_open + interval:
                return None
            last_open = opened
            digest_bars.append({
                "time": opened,
                "high": str(_price(candle, "high")),
                "low": str(_price(candle, "low")),
                "close": str(_price(candle, "close")),
            })
        if last_open is None:
            return None
        closed_at = last_open + interval
        expires_at = closed_at + AUXILIARY_MAX_AGE_BARS * interval
        if not (closed_at <= now_ms < expires_at):
            return None
        found = detect_confirmed_double_extremum(closed_candles)
        if found is None or found.confirmed_index != len(closed_candles) - 1:
            return None
        source = json.dumps(
            {"symbol": symbol, "timeframe": timeframe, "bars": digest_bars},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")
        return {
            "version": AUXILIARY_REVERSAL_VERSION,
            "kind": "DOUBLE_REVERSAL_AUXILIARY",
            "source_id": "double-reversal:" + hashlib.sha256(source).hexdigest(),
            "symbol": symbol,
            "source_timeframe": timeframe,
            "pattern": found.pattern,
            "direction": found.direction,
            "confirmed_at_ms": closed_at,
            "expires_at_ms": expires_at,
            "neckline": str(found.neckline),
        }
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
        return None


def attach_auxiliary_reversal(
    host_snapshot: Mapping[str, object], evidence: Mapping[str, object] | None,
    *, now_ms: int,
) -> dict[str, object]:
    """Add a matching reversal *argument*, never a second trade or risk plan.

    The existing host pattern, direction and execution terms are unchanged.
    Unknown/stale/contradictory evidence contributes nothing. Exact source ID
    is persisted only as informational provenance; no admission shortcut.
    """
    result = dict(host_snapshot)
    if not isinstance(evidence, Mapping) or type(now_ms) is not int:
        return result
    pattern = result.get("pattern")
    host_symbol = result.get("symbol")
    host_tf = result.get("scanner_source_timeframe") or result.get("timeframe")
    if pattern == "IKIGAI_BOX":
        identity = result.get("identity")
        if not isinstance(identity, Mapping):
            return result
        host_symbol = identity.get("symbol")
        host_tf = identity.get("timeframe")
        direction = identity.get("direction")
    elif pattern == "L-shape":
        terms = result.get("l_shape")
        direction = terms.get("direction") if isinstance(terms, Mapping) else None
    elif pattern == "MIRROR":
        terms = result.get("mirror_entry")
        direction = terms.get("direction") if isinstance(terms, Mapping) else None
    else:
        direction = AUXILIARY_HOST_DIRECTIONS.get(pattern)
    source_id = evidence.get("source_id")
    confirmed_at, expires_at = evidence.get("confirmed_at_ms"), evidence.get("expires_at_ms")
    # Re-read evidence as untrusted context. An impossible TOP/LONG or
    # BOTTOM/SHORT pair and a forged long expiry must never be attached to
    # another pattern's immutable trading snapshot.
    expected_reversal_direction = {
        "Double Top": "SHORT", "Double Bottom": "LONG",
    }.get(evidence.get("pattern"))
    source_tf = str(evidence.get("source_timeframe"))
    if (pattern not in ("IKIGAI_BOX", "L-shape", "MIRROR", *AUXILIARY_HOST_DIRECTIONS)
            or evidence.get("version") != AUXILIARY_REVERSAL_VERSION
            or evidence.get("kind") != "DOUBLE_REVERSAL_AUXILIARY"
            or expected_reversal_direction is None
            or direction != expected_reversal_direction
            or evidence.get("direction") != expected_reversal_direction
            or host_symbol != evidence.get("symbol")
            or source_tf not in {"1", "5"}
            or str(host_tf) != source_tf
            or not isinstance(source_id, str)
            or len(source_id) != len("double-reversal:") + 64
            or not source_id.startswith("double-reversal:")
            or any(c not in "0123456789abcdef" for c in source_id[16:])
            or type(confirmed_at) is not int or type(expires_at) is not int
            or confirmed_at % (int(source_tf) * 60_000)
            or expires_at != confirmed_at + AUXILIARY_MAX_AGE_BARS * int(source_tf) * 60_000
            or not (0 < confirmed_at <= now_ms < expires_at)):
        return result
    result["auxiliary_reversal"] = dict(evidence)
    return result


def observe_box_level_double_extremum(
    snapshot: Mapping[str, object], symbol: str, timeframe: str,
    closed_candles: Sequence[Mapping[str, object]], *, now_ms: int,
) -> dict[str, object] | None:
    """Optional geometry facts, on the second pivot's first confirmed close.

    The caller owns exact durable host identity and raw source provenance.
    Reuses the existing double-extremum rules, not a second detector. Both
    pivot candle ranges must contain the same frozen extension exactly;
    no inferred zone width or intrabar ordering. A multi-level match is
    ambiguous. This is intentionally a sufficient observation, not a veto
    on other reversals. F1 contact after the decision candle is descriptive,
    not proof of actual TAKE, executable freshness, or order eligibility.
    """
    if (not isinstance(snapshot, Mapping) or type(now_ms) is not int
            or timeframe not in ("1", "5")
            or not isinstance(symbol, str) or not symbol.endswith("USDT")
            or not symbol.isupper() or not isinstance(closed_candles, (list, tuple))
            or len(closed_candles) < 8):
        return None
    interval = int(timeframe) * 60_000
    try:
        identity = snapshot["identity"]
        if (snapshot["pattern"] != "IKIGAI_BOX"
                or snapshot["environment"] != "PAPER"
                or snapshot["execution_authorized"] is not False
                or identity["symbol"] != symbol or identity["timeframe"] != timeframe
                or identity["venue"] != "bybit" or identity["market"] != "linear"):
            return None
        direction = identity["direction"]
        if direction not in ("LONG", "SHORT"):
            return None
        a, b = identity["a_time_ms"], identity["b_time_ms"]
        decision = snapshot["decision_time_ms"]
        if (any(type(t) is not int or t <= 0 or t % interval for t in (a, b, decision))
                or not a < b < decision):
            return None
        fib = snapshot["fibonacci"]
        if any(not isinstance(fib[k], str) for k in ("f1", "f1618", "f2618")):
            return None
        f1, f1618, f2618 = (_price(fib, k) for k in ("f1", "f1618", "f2618"))
        if not (f2618 < f1618 < f1 if direction == "LONG" else f1 < f1618 < f2618):
            return None
        times, highs, lows, closes = [], [], [], []
        digest_bars = []
        for bar in closed_candles:
            opened = bar["time"]
            if (type(opened) is not int or opened <= 0 or opened % interval
                    or (times and opened != times[-1] + interval)):
                return None
            o, h, lo, c = (_price(bar, k) for k in ("open", "high", "low", "close"))
            if not (lo <= o <= h and lo <= c <= h):
                return None
            times.append(opened)
            highs.append(h)
            lows.append(lo)
            closes.append(c)
            digest_bars.append([opened, str(o), str(h), str(lo), str(c)])
        confirmed = times[-1] + interval
        if not (decision in times and decision + interval <= confirmed <= now_ms
                < confirmed + AUXILIARY_MAX_AGE_BARS * interval):
            return None

        for first, neck_i, second, neck, extreme, _ in _double_pairs(
            highs, lows, direction, 1, len(times), Decimal("0.005"), Decimal("0.003"),
        ):
            # Exactly the first causal confirmation of the second pivot.
            if second + 1 != len(times) - 1 or times[first] <= b:
                continue
            if (any(c > neck for c in closes[second:]) if direction == "LONG"
                    else any(c < neck for c in closes[second:])):
                continue
            levels = [(name, level) for name, level in
                      (("F1.618", f1618), ("F2.618", f2618))
                      if all(lows[i] <= level <= highs[i] for i in (first, second))]
            if len(levels) != 1:
                continue
            level_name, level = levels[0]
            prices = lows if direction == "LONG" else highs
            facts = {
                "kind": "BOX_DOUBLE_LEVEL_CONTACT",
                "identity": dict(identity),
                "decision_time_ms": decision,
                "fibonacci": {k: fib[k] for k in ("f1", "f1618", "f2618")},
                "source_timeframe": timeframe,
                "level": level_name,
                "level_price": str(level),
                "pivot_open_times_ms": [times[first], times[second]],
                "pivot_prices": [str(prices[first]), str(prices[second])],
                "neck_open_time_ms": times[neck_i],
                "neckline": str(neck),
                "confirmed_at_ms": confirmed,
                "expires_at_ms": confirmed + AUXILIARY_MAX_AGE_BARS * interval,
                "f1_touched_after_decision": any(
                    (highs[i] >= f1 if direction == "LONG" else lows[i] <= f1)
                    for i, t in enumerate(times) if t > decision),
                "neckline_confirmed": False,
                "source_complete": False,
                "trading_authorized": False,
            }
            source = json.dumps({"facts": facts, "bars": digest_bars},
                                sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            facts["evidence_id"] = "box-double-contact:" + hashlib.sha256(
                source.encode("utf-8")).hexdigest()
            return facts
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
        return None
    return None
