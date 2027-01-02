"""Shared command context value; no runtime or exchange adapter."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from terminal.application.pretrade_guard import PreTradeContext
from terminal.domain.models import OrderSide
from terminal.exchange.events import InstrumentSnapshot, PositionEvent


@dataclass(frozen=True, slots=True)
class ServerCommandContext:
    pretrade: PreTradeContext
    instrument: InstrumentSnapshot
    position: PositionEvent
    one_wv_usdt: Decimal | None = None
    protection_command_side: OrderSide | None = None
