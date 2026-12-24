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


class CausalIntervalTimer:
    """Interval timer on the causal market-event clock (ms).

    Mirrors the NautilusTrader backtest timer semantics
    (crates/backtest/src/engine.rs ``advance_time_impl`` /
    ``run_timer_handlers_at``): the engine advances only to the next market
    event, and a timer whose due boundary has been reached fires once for
    that advance. The timer is anchored at ``start_ms`` and keeps its phase;
    dues elapsed during a long event gap collapse into one fire, matching a
    single ``advance_time`` to the newest event timestamp.
    """

    def __init__(self, *, start_ms: int, interval_ms: int):
        if type(start_ms) is not int or type(interval_ms) is not int:
            raise ValueError("causal timer bounds must be int ms")
        if interval_ms <= 0:
            raise ValueError("causal timer interval must be positive")
        self._next_due_ms = start_ms + interval_ms
        self._interval_ms = interval_ms

    @property
    def next_due_ms(self) -> int:
        return self._next_due_ms

    def pop_due(self, causal_ms: int) -> int | None:
        """Fire once if causal time reached the due boundary.

        Returns the fired due boundary, else None. Elapsed intermediate dues
        are skipped while preserving the anchor phase.
        """
        if type(causal_ms) is not int:
            raise ValueError("causal clock ms must be int")
        if causal_ms < self._next_due_ms:
            return None
        due = self._next_due_ms
        elapsed = causal_ms - due
        self._next_due_ms += (elapsed // self._interval_ms + 1) * self._interval_ms
        return due
