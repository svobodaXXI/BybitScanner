"""Read-only PAPER position view for the Telegram position card and chart.

``load_position_view`` gathers one symbol's durable position, Robot trade,
frozen candidate snapshot and execution evidence from the Terminal store.
``format_position_card`` renders the Telegram caption. Neither function
mutates trading state; the same view serves an open position and a closed
Robot trade (the close post reuses it via ``trade_id``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from terminal.domain.models import (
    Category, OrderId, PositionKey, PositionSide, Symbol, TradingAccountId,
)


PAPER_ACCOUNT_ID = TradingAccountId("paper")
CAPTION_LIMIT = 1024
EXECUTION_WINDOW_MS = 5_000
RESTING_LIMIT_STATUSES = frozenset({"open", "partially_filled"})
NOT_ROBOT_LINE = "Позиция не от робота — график недоступен"
ENTRY_BEFORE_CHART_LINE = "Вход раньше окна графика"
MINUS_SIGN = "−"
# Position chart: candles of the Robot signal's timeframe from the entry (plus a margin)
# to now, within Bybit's kline limit.
CHART_TIMEFRAMES_MINUTES = frozenset({1, 3, 5, 15, 30, 60})
CHART_DEFAULT_CANDLE_MINUTES = 5
CHART_MIN_CANDLES = 120
CHART_MIN_CANDLES_1M = 300
CHART_MAX_CANDLES = 1000
CHART_ENTRY_MARGIN_CANDLES = 24
# Values actually written: STOP/TAKE (winning protection leg) and EMERGENCY_CLOSE
# (flat closure); anything else is shown raw.
EXIT_REASON_LABELS = {
    "STOP": "по стопу",
    "TAKE": "по тейку",
    "EMERGENCY_CLOSE": "аварийное закрытие",
}

# Read-only closed-trade captions use the executed host pattern, never a
# guessed pattern from the ticker. Wedge names agree with chart_clean.py.
CLOSED_PATTERN_LABELS_RU = {
    "Falling Wedge": "Нисходящий клин",
    "Rising Wedge": "Восходящий клин",
    "Triangle Compression": "Треугольник",
    "IKIGAI_BOX": "Коробка Икигаи",
    "Ikigai Box": "Коробка Икигаи",
    "L-shape": "Г-образная",
    "Double Top": "Двойная вершина",
    "Double Bottom": "Двойное дно",
    "MIRROR": "Зеркало",
}


def _closed_pattern_ru(pattern: Any) -> str:
    original = str(pattern or "").strip()
    if not original:
        return "Паттерн не указан"
    if original in CLOSED_PATTERN_LABELS_RU:
        return CLOSED_PATTERN_LABELS_RU[original]
    # A pre-localized source may already provide the proper Russian label.
    if all(char.isascii() for char in original):
        return "Неизвестный паттерн"
    return original


def exit_reason_label(reason: Any) -> str:
    text = str(reason or "").strip()
    return EXIT_REASON_LABELS.get(text, text or "—")


@dataclass(frozen=True)
class TradeMarker:
    time_ms: int
    price: Decimal
    side: str  # "Buy" / "Sell"
    filled: bool  # False = resting limit order not yet executed


@dataclass(frozen=True)
class PositionView:
    symbol: str
    direction: str  # "LONG" / "SHORT"
    is_open: bool
    quantity: Decimal | None
    average_entry: Decimal | None
    stop_price: Decimal | None
    take_price: Decimal | None
    pattern: str | None
    sync_state: str | None = None
    trade: Any = None  # RobotTradeRecord when the position belongs to the Robot
    signal_snapshot: Mapping[str, Any] | None = None
    markers: tuple[TradeMarker, ...] = ()
    last_price: Decimal | None = None
    entry_before_chart: bool = False  # the entry is older than the fetched candle window
    # Chart timeframe: the Robot signal's timeframe (5 for a manual position). The single
    # source for both the candle request and the renderer.
    chart_candle_minutes: int = CHART_DEFAULT_CANDLE_MINUTES
    # Sum of fee over the executions drawn as filled markers (entry + exit legs);
    # None when no execution evidence was found.
    fees_usdt: Decimal | None = None
    # Metadata for a PROVEN Robot trade; never derived from ticker proximity.
    mirror_campaign: bool = False
    mirror_timeframe: str | None = None
    mirror_level_source: str | None = None
    mirror_pattern: str | None = None
    mirror_retest_confirmed: bool = False
    mirror_boundary: Mapping[str, Any] | None = None
    reentry_attempt_index: int | None = None

    @property
    def is_robot(self) -> bool:
        return self.trade is not None

    @property
    def entry_time_ms(self) -> int | None:
        return self.trade.entry_time_ms if self.trade is not None else None

    @property
    def exit_time_ms(self) -> int | None:
        return self.trade.exit_time_ms if self.trade is not None else None

    @property
    def exit_price(self) -> Decimal | None:
        return self.trade.exit_price if self.trade is not None else None


def with_last_price(view: PositionView, price: Any) -> PositionView:
    return replace(view, last_price=_decimal(price))


def _timeframe_minutes(value: Any) -> int | None:
    try:
        minutes = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return minutes if minutes in CHART_TIMEFRAMES_MINUTES else None


def signal_chart_candle_minutes(signal_snapshot: Any) -> int:
    """Chart timeframe = the Robot signal's timeframe; 5 when missing or unsupported.

    Source: ``scanner_source_timeframe``, then ``robot_geometry.scanner_source_timeframe``.
    """

    if isinstance(signal_snapshot, Mapping):
        geometry = signal_snapshot.get("robot_geometry")
        for value in (
            signal_snapshot.get("scanner_source_timeframe"),
            geometry.get("scanner_source_timeframe") if isinstance(geometry, Mapping) else None,
        ):
            minutes = _timeframe_minutes(value)
            if minutes is not None:
                return minutes
    return CHART_DEFAULT_CANDLE_MINUTES


def chart_candle_limit(
    entry_time_ms: int | None, now_ms: int, candle_minutes: int = CHART_DEFAULT_CANDLE_MINUTES,
) -> tuple[int, bool]:
    """Candles to request so the entry is on the chart, and whether it still is not.

    limit = min(1000, max(min_candles, ceil(minutes since entry / candle_minutes) + 24)),
    min_candles = 300 for 1m and 120 otherwise. The entry is outside even the largest
    window when its candle is 1000+ candles back (~16.7 h on 1m, ~83 h on 5m).
    """

    min_candles = CHART_MIN_CANDLES_1M if candle_minutes == 1 else CHART_MIN_CANDLES
    if entry_time_ms is None:
        return min_candles, False
    candle_ms = candle_minutes * 60_000
    candles_since_entry = -(-max(0, now_ms - entry_time_ms) // candle_ms)  # ceil
    limit = min(
        CHART_MAX_CANDLES,
        max(min_candles, candles_since_entry + CHART_ENTRY_MARGIN_CANDLES),
    )
    # The window holds the current candle and the CHART_MAX_CANDLES - 1 before it.
    entry_outside = now_ms // candle_ms - entry_time_ms // candle_ms >= CHART_MAX_CANDLES
    return limit, entry_outside


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    try:
        number = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _direction_from_side(side: Any) -> str:
    value = str(getattr(side, "value", side)).strip().upper()
    return value if value in {"LONG", "SHORT"} else value or "—"


def _is_open_projection(projection) -> bool:
    if projection is None or projection.side is PositionSide.FLAT:
        return False
    quantity = _decimal(projection.quantity)
    return quantity is not None and quantity != 0


def _trade_executions(store, account, trade, limit_order_id: str, *, now_ms: int) -> tuple:
    if trade.entry_path == "LIMIT" and limit_order_id:
        executions = tuple(store.load_executions_for_order(account, OrderId(limit_order_id)))
        if trade.exit_time_ms is None:
            return executions
        # The closing fill is a separate order: take the closing-side executions at exit time.
        closing_side = "Sell" if trade.direction == "LONG" else "Buy"
        return executions + tuple(
            item for item in store.load_executions_for_symbol(account, trade.symbol)
            if abs(item.exchange_timestamp_ms - trade.exit_time_ms) <= EXECUTION_WINDOW_MS
            and item.side.value == closing_side
        )
    start = trade.entry_time_ms - EXECUTION_WINDOW_MS
    end = (trade.exit_time_ms if trade.exit_time_ms is not None else now_ms) + EXECUTION_WINDOW_MS
    return tuple(
        item for item in store.load_executions_for_symbol(account, trade.symbol)
        if start <= item.exchange_timestamp_ms <= end
    )


def _trade_markers(
    store, account, trade, candidate, *, now_ms: int,
) -> tuple[tuple[TradeMarker, ...], Decimal | None]:
    """Markers for the chart and the summed fee of the same filled executions."""

    state = candidate.robot_state if candidate is not None else None
    execution = state.get("execution") if isinstance(state, Mapping) else None
    limit_order_id = execution.get("limit_order_id") if isinstance(execution, Mapping) else None
    limit_order_id = str(limit_order_id).strip() if limit_order_id else ""

    executions = _trade_executions(store, account, trade, limit_order_id, now_ms=now_ms)
    markers = [
        TradeMarker(item.exchange_timestamp_ms, item.price.value, item.side.value, True)
        for item in executions
    ]
    fees = sum((item.fee for item in executions), Decimal(0)) if executions else None

    if limit_order_id:
        limit = store.get_paper_limit(limit_order_id, account)
        if limit is not None and limit.status in RESTING_LIMIT_STATUSES:
            markers.append(TradeMarker(limit.created_at_ms, limit.price, limit.side.value, False))
    return tuple(markers), fees


def load_position_view(
    store,
    symbol: str,
    *,
    trade_id: str | None = None,
    account: TradingAccountId = PAPER_ACCOUNT_ID,
    now_ms: int | None = None,
) -> PositionView | None:
    """Return the open position for ``symbol`` (or one Robot trade by id).

    Returns ``None`` when there is no open position and no ``trade_id``.
    """

    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    sym = Symbol(str(symbol).strip().upper())
    key = PositionKey(account, Category.LINEAR, sym, 0)
    projection = store.get_position_projection(key)

    if trade_id is not None:
        trade = store.get_robot_trade(trade_id)
        if trade is None or trade.symbol != sym:
            return None
    else:
        if not _is_open_projection(projection):
            return None
        trade = store.get_open_robot_trade_for_symbol(account, sym)

    is_open = trade.exit_time_ms is None if trade is not None else True
    position_open = is_open and _is_open_projection(projection)

    if position_open:
        direction = _direction_from_side(projection.side)
        quantity = _decimal(projection.quantity)
        average_entry = _decimal(projection.average_entry)
    else:
        direction = trade.direction
        quantity = trade.entry_quantity
        average_entry = trade.average_entry

    stop_price = take_price = None
    if position_open:
        protection = store.get_protection_projection(key)
        if protection is not None:
            stop_price = _decimal(protection.stop_loss)
            take_price = _decimal(protection.take_profit)
    if trade is not None:
        stop_price = stop_price if stop_price is not None else trade.stop_price
        take_price = take_price if take_price is not None else trade.take_price

    candidate = snapshot = None
    markers: tuple[TradeMarker, ...] = ()
    fees = None
    pattern = None
    mirror = None
    reentry_index = None
    if trade is not None:
        direction = trade.direction
        pattern = trade.pattern
        candidate = store.get_robot_candidate(trade.candidate_id)
        snapshot = candidate.signal_snapshot if candidate is not None else None
        state = candidate.robot_state if candidate is not None else None
        execution = state.get("execution") if isinstance(state, Mapping) else None
        mirror_meta = execution.get("mirror") if isinstance(execution, Mapping) else None
        # MIRROR metadata can also record a rejected/non-attached decision.
        # Only the exact ATTACHED attestation identifies a MIRROR trade.
        mirror = (mirror_meta if isinstance(mirror_meta, Mapping)
                  and mirror_meta.get("decision") == "ATTACHED" else None)
        # Canonical reentry genealogy, not a guessed same-symbol/send counter.
        lookup = getattr(store, "get_robot_reentry_attempt_index", None)
        if callable(lookup):
            reentry_index = lookup(account, trade.candidate_id)
        markers, fees = _trade_markers(store, account, trade, candidate, now_ms=now_ms)
        # Draw past filled executions only when both candidate IDs belong to
        # the same persisted STOP-reentry campaign. No ticker-based joins.
        if isinstance(mirror, Mapping) and reentry_index is not None:
            siblings = store.load_robot_reentry_campaign_trades(account, trade.candidate_id)
            prior_markers = []
            for earlier in siblings:
                if (earlier.trade_id == trade.trade_id
                        or earlier.symbol != trade.symbol
                        or earlier.entry_time_ms >= trade.entry_time_ms
                        or earlier.exit_time_ms is None
                        or earlier.exit_time_ms > trade.entry_time_ms):
                    continue
                previous_candidate = store.get_robot_candidate(earlier.candidate_id)
                previous_markers, _ = _trade_markers(
                    store, account, earlier, previous_candidate, now_ms=earlier.exit_time_ms)
                prior_markers.extend(item for item in previous_markers if item.filled)
            if prior_markers:
                # Exact duplicate fill evidence can be returned by overlapping
                # windows; retain a single visible triangle for that fact.
                unique = {(m.time_ms, m.price, m.side, m.filled): m
                          for m in (*prior_markers, *markers)}
                markers = tuple(sorted(unique.values(), key=lambda m: (m.time_ms, m.side)))

    return PositionView(
        symbol=sym.value,
        direction=direction,
        is_open=is_open,
        quantity=quantity,
        average_entry=average_entry,
        stop_price=stop_price,
        take_price=take_price,
        pattern=pattern,
        sync_state=str(projection.sync_state) if projection is not None else None,
        trade=trade,
        signal_snapshot=snapshot,
        markers=markers,
        fees_usdt=fees,
        mirror_campaign=isinstance(mirror, Mapping),
        mirror_timeframe=str(mirror["mirror_timeframe"]) if isinstance(mirror, Mapping)
                         and mirror.get("mirror_timeframe") else None,
        mirror_level_source=str(mirror["mirror_level_source"]) if isinstance(mirror, Mapping)
                            and mirror.get("mirror_level_source") else None,
        mirror_pattern=str(mirror["mirror_pattern"]) if isinstance(mirror, Mapping)
                       and mirror.get("mirror_pattern") else None,
        mirror_retest_confirmed=isinstance(mirror, Mapping)
                                and mirror.get("retest_confirmed") is True,
        mirror_boundary=mirror.get("boundary") if isinstance(mirror, Mapping)
                        and isinstance(mirror.get("boundary"), Mapping) else None,
        reentry_attempt_index=reentry_index,
        chart_candle_minutes=signal_chart_candle_minutes(snapshot),
    )


def format_price(value: Any, significant: int = 6) -> str:
    number = _decimal(value)
    if number is None:
        return "—"
    if number == 0:
        return "0"
    places = max(0, significant - 1 - number.adjusted())
    rounded = number.quantize(Decimal(1).scaleb(-places))
    return format(rounded.normalize(), "f")


def _format_quantity(value: Any) -> str:
    number = _decimal(value)
    return "—" if number is None else format(number.normalize(), "f")


def _signed_usdt(value: Decimal) -> str:
    sign = "+" if value >= 0 else "-"
    return f"{sign}{format_price(abs(value))} USDT"


def format_trade_result(view: PositionView) -> str:
    """Show only proven net PnL and separately the whole entry+exit commission.

    realized_pnl_usdt is gross. The view fee aggregation covers all executions;
    an unknown fee must never silently be treated as zero.
    """
    trade = view.trade
    gross = trade.realized_pnl_usdt
    fees = view.fees_usdt
    if gross is None or fees is None:
        return "Итог: — (комиссия: —)"
    net = gross - fees
    notional = (
        trade.entry_quantity * trade.average_entry
        if trade.entry_quantity is not None and trade.average_entry is not None else None
    )
    net_percent = f"{net / notional * 100:+.2f}%" if notional else "—"
    return f"Итог: {_signed_usdt(net)} ({net_percent}) (комиссия: {format_price(fees)} USDT)"


def _signed_2dp(value: Decimal, suffix: str) -> str:
    sign = "+" if value >= 0 else MINUS_SIGN
    return f"{sign}{abs(value):.2f}{suffix}"


def _unrealized_pnl(view: PositionView) -> tuple[Decimal, Decimal] | None:
    if None in (view.last_price, view.average_entry, view.quantity) or view.average_entry == 0:
        return None
    sign = Decimal(-1) if view.direction == "SHORT" else Decimal(1)
    move = (view.last_price - view.average_entry) * sign
    return move * abs(view.quantity), move / view.average_entry * 100


def mirror_position_labels(view: PositionView) -> tuple[str, str] | None:
    """Use only attached campaign facts; a host MIRROR without proof is unknown."""
    if not view.mirror_campaign and view.pattern != "MIRROR":
        return None
    from telegram_labels import mirror_origin_label, mirror_role_label

    source = view.mirror_level_source if view.mirror_campaign else None
    pattern = view.mirror_pattern if view.mirror_campaign else None
    return (
        mirror_origin_label(source, pattern),
        mirror_role_label(source, retest_confirmed=view.mirror_retest_confirmed),
    )


def format_position_card(view: PositionView) -> str:
    mirror_labels = mirror_position_labels(view)
    pattern_label = mirror_labels[0] if mirror_labels else _closed_pattern_ru(view.pattern)
    if mirror_labels and view.pattern and view.pattern != "MIRROR":
        pattern_label += f" · {_closed_pattern_ru(view.pattern)}"
    notional = (
        abs(view.quantity) * view.average_entry
        if view.quantity is not None and view.average_entry is not None
        else None
    )
    volume_text = (
        f"{_format_quantity(view.quantity)} ({notional:.2f} USDT)"
        if notional is not None
        else _format_quantity(view.quantity)
    )
    if view.is_open:
        # Preserve the open-position presentation and its live PnL semantics.
        lines = [
            f"{view.symbol} · {view.direction}",
            "",
            "Статус: открыта",
            f"Объём: {volume_text}",
            f"Средний вход: {format_price(view.average_entry)}",
        ]
        pnl = _unrealized_pnl(view)
        lines.append(
            f"PnL: ≈ {_signed_2dp(pnl[0], ' USDT')} ({_signed_2dp(pnl[1], '%')})"
            if pnl is not None else "PnL: —"
        )
    else:
        # The next two lines after the ticker must be the Russian host
        # pattern and proven net outcome; no redundant "закрыта" status.
        lines = [
            f"{view.symbol} · {view.direction}",
            pattern_label,
            format_trade_result(view) if view.trade is not None else "Итог: — (комиссия: —)",
            f"Объём: {volume_text}",
            f"Средний вход: {format_price(view.average_entry)}",
        ]
    lines += [
        f"SL: {format_price(view.stop_price)}",
        f"TP: {format_price(view.take_price)}",
    ]
    if view.is_open:
        lines.append(f"Паттерн: {pattern_label if mirror_labels else view.pattern or '—'}")
    if mirror_labels and mirror_labels[1]:
        lines.append(mirror_labels[1])

    if view.entry_before_chart:
        lines.append(ENTRY_BEFORE_CHART_LINE)
    if not view.is_robot:
        lines.append(NOT_ROBOT_LINE)
    return "\n".join(lines)[:CAPTION_LIMIT]
