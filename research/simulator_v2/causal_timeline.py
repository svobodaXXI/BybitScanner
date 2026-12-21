"""SIMULATION-only ordering of historical market events.

Ticks are 100 microseconds. Archive timestamps are not host receipt evidence.
Equal cross-channel timestamps require an explicit modeled ordering.
"""
from dataclasses import dataclass
from decimal import Decimal
from heapq import merge
from typing import Iterable, Iterator, Literal

Channel = Literal["L2", "TRADE"]


@dataclass(frozen=True)
class MarketEvent:
    tick: int
    channel: Channel
    payload: object

    def __post_init__(self):
        if type(self.tick) is not int or self.tick < 0:
            raise ValueError("invalid causal tick")
        if self.channel not in ("L2", "TRADE"):
            raise ValueError("invalid market channel")

    @property
    def available_ms(self) -> int:
        # Never expose a fractional-ms event at an earlier integer clock.
        return (self.tick + 9) // 10


def trade_tick(timestamp: str) -> int:
    stamp = Decimal(timestamp) * 10000
    if not stamp.is_finite() or stamp < 0 or stamp != stamp.to_integral_value():
        raise ValueError("unsupported archive timestamp precision")
    return int(stamp)


def merge_market_events(
    books: Iterable[MarketEvent],
    trades: Iterable[MarketEvent],
    *,
    tie_first: Channel,
) -> Iterator[MarketEvent]:
    """Preserve each source's order; do not infer actual cross-channel order."""
    if tie_first not in ("L2", "TRADE"):
        raise ValueError("explicit tie policy required")

    def checked(events, channel):
        last = -1
        for index, event in enumerate(events):
            if event.channel != channel or event.tick < last:
                raise ValueError("foreign channel or regressing archive time")
            last = event.tick
            yield (event.tick, int(channel != tie_first), index, event)

    for _, _, _, event in merge(checked(books, "L2"), checked(trades, "TRADE")):
        yield event
