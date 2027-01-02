"""Shared read-only account risk facts value object."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class AccountFacts:
    """Account inputs of R0; ``None`` means not supplied by an authoritative source (-> WAIT)."""

    daily_gate: Mapping[str, Any] | None = None
    committed_worst_case_usdt: Sequence[Any] | None = None


def _decimal(value: Any) -> Decimal | None:
    """Finite Decimal from str/int/Decimal, else None (bool and float are not accepted)."""

    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def position_worst_case_loss_usdt(
    *, direction: Any, quantity: Any, entry_price: Any, stop_price: Any, fee_rate: Any,
) -> Decimal | None:
    """Worst-case loss to STOP incl. both-side fees: ``q * (|entry - stop| + fee * (entry + stop))``.

    Returns None (unknown) for a missing protective stop, a stop on the wrong side
    of the entry, or any non-positive / malformed input.
    """

    qty, entry, stop, fee = (_decimal(item) for item in (quantity, entry_price, stop_price, fee_rate))
    if direction not in {"LONG", "SHORT"} or None in (qty, entry, stop, fee):
        return None
    if not (qty > 0 and entry > 0 and stop > 0 and fee >= 0):
        return None
    if (direction == "LONG" and stop >= entry) or (direction == "SHORT" and stop <= entry):
        return None
    return qty * (abs(entry - stop) + fee * (entry + stop))
