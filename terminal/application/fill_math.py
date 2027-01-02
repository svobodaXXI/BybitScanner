"""Canonical exact Decimal fill arithmetic, independent of adapters."""
from __future__ import annotations

from decimal import Decimal
from terminal.domain.models import PositionSide


def _signed_quantity(side: PositionSide, quantity: Decimal) -> Decimal:
    if side is PositionSide.LONG:
        return quantity
    if side is PositionSide.SHORT:
        return -quantity
    return Decimal("0")


def _average_after_fill(
    current: Decimal,
    current_average: Decimal | None,
    fill: Decimal,
    fill_price: Decimal,
    result: Decimal,
) -> Decimal | None:
    if result == 0:
        return None
    if current == 0 or current * fill > 0:
        if current == 0 or current_average is None:
            return fill_price
        return (
            abs(current) * current_average + abs(fill) * fill_price
        ) / abs(result)
    if current * result > 0:
        return current_average
    return fill_price


def _realized_pnl(
    current: Decimal,
    current_average: Decimal | None,
    fill: Decimal,
    fill_price: Decimal,
) -> Decimal:
    if current == 0 or current_average is None or current * fill >= 0:
        return Decimal("0")
    closed = min(abs(current), abs(fill))
    if current > 0:
        return closed * (fill_price - current_average)
    return closed * (current_average - fill_price)
