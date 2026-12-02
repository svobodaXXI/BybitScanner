"""Pinned original L2 + taker data for the existing Box historical replay.

Exchange event/publication time is not local receive time. These observations
cannot establish the live ingress/continuity contract, authorize an impulse
entry, or replace the existing virtual exchange's execution model.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from robot_entry_flow_evidence import TakerPrint
from research.simulator_v2.history import MINUTE_MS
from research.simulator_v2.historical_orderbook import BookState, iter_pinned_orderbook
from research.simulator_v2.taker_flow_archive import pinned_taker_minutes
from research.simulator_v2.trade_range import TradeDayProof, _day_start

DAY_MS = 1440 * MINUTE_MS


@dataclass(frozen=True)
class HistoricalBoxSources:
    trade_archive_dir: Path
    orderbook_path: Path
    orderbook_sha256: str
    depth: int
    max_book_age_ms: int


@dataclass(frozen=True)
class HistoricalBoxMinute:
    closed_at_ms: int
    prints: tuple[TakerPrint, ...]
    book: BookState

    @property
    def book_age_ms(self) -> int:
        return self.closed_at_ms - self.book.available_at_ms


@dataclass(frozen=True)
class HistoricalBoxMarketWindow:
    symbol: str
    start_ms: int
    end_ms: int
    book_sha256: str
    trade_sha256: str
    depth: int
    max_book_age_ms: int
    minutes: tuple[HistoricalBoxMinute, ...]

    def provenance(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "start_ms": self.start_ms,
            "end_exclusive_ms": self.end_ms,
            "orderbook_sha256": self.book_sha256,
            "raw_trade_archive_sha256": self.trade_sha256,
            "orderbook_depth": self.depth,
            "minute_count": len(self.minutes),
            "print_count": sum(len(minute.prints) for minute in self.minutes),
            "max_observed_book_age_ms": max(minute.book_age_ms for minute in self.minutes),
            "book_age_limit_ms": self.max_book_age_ms,
            "clock": "EXCHANGE_EVENT_AND_PUBLICATION_TIME_ONLY",
            "receive_time_proven": False,
            "capture_completeness_proven": False,
            "liquidation_coverage_proven": False,
            "live_entry_evidence": False,
            "execution_effect": "NONE_EXISTING_OHLC_MODEL",
        }


def load_pinned_box_market_window(
    *, sources: HistoricalBoxSources, symbol: str, proofs: tuple[TradeDayProof, ...],
    start_ms: int, end_ms: int, latest_closed_boundary_ms: int,
) -> HistoricalBoxMarketWindow:
    """One selected UTC-day window; no cross-channel same-time order inference.

    Select the latest valid L2 message strictly before each closed M1 boundary.
    A later or tied L2 message is never used for that earlier decision. The
    explicit age bound controls only this archive join, not live book freshness.
    No missing minutes are filled. All requested cuts must have a usable book.
    """
    if (not isinstance(sources, HistoricalBoxSources)
            or type(sources.max_book_age_ms) is not int
            or not 0 < sources.max_book_age_ms <= MINUTE_MS
            or type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms < end_ms <= latest_closed_boundary_ms
            or start_ms % MINUTE_MS or end_ms % MINUTE_MS
            or start_ms // DAY_MS != (end_ms - 1) // DAY_MS):
        raise ValueError("one completed UTC-day Box market window and explicit book age required")
    selected = tuple(p for p in proofs
                     if _day_start(p.utc_day) <= start_ms < _day_start(p.utc_day) + DAY_MS)
    if len(selected) != 1:
        raise ValueError("exact raw trade day for Box window required")
    tape = pinned_taker_minutes(
        archive_dir=sources.trade_archive_dir, symbol=symbol, proofs=proofs,
        start_ms=start_ms, end_ms=end_ms,
        latest_closed_boundary_ms=latest_closed_boundary_ms,
    )
    states = iter_pinned_orderbook(
        sources.orderbook_path, symbol=symbol, depth=sources.depth,
        sha256=sources.orderbook_sha256, start_ms=start_ms,
        end_exclusive_ms=end_ms,
    )
    minutes = []
    last = None
    try:
        upcoming = next(states, None)
        for minute, prints in tape.items():
            cut = minute + MINUTE_MS
            while upcoming is not None and upcoming.available_at_ms < cut:
                last = upcoming
                upcoming = next(states, None)
            if last is None or not 0 < cut - last.available_at_ms <= sources.max_book_age_ms:
                raise ValueError("missing or stale original L2 before Box minute close")
            minutes.append(HistoricalBoxMinute(cut, prints, last))
    finally:
        states.close()
    return HistoricalBoxMarketWindow(
        symbol, start_ms, end_ms, sources.orderbook_sha256,
        selected[0].raw_archive_sha256, sources.depth,
        sources.max_book_age_ms, tuple(minutes),
    )
