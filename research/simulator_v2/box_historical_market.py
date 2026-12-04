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


def observe_pinned_box_impulse_cut(
    *, trade_path: Path, trade_sha256: str, book_path: Path, book_sha256: str,
    symbol: str, direction: str, cut_ms: int,
) -> dict[str, object]:
    """Research-only features at one past cut, not a Robot entry receipt.

    Use the same two short flow windows and fixed-level absorption calculation
    as the live Box observer, without its unavailable host/REST/ACK evidence.
    Publication time is used for book availability and print event time is an
    explicitly optimistic simulation assumption. Missing prints stay UNKNOWN.
    No derived M1, invented exchange order, candidate or fill is needed.
    """
    from research.simulator_v2.taker_flow_archive import pinned_taker_window
    from terminal.market_data.passive_box_replay import RECENT_BOX_WINDOW_MS
    from terminal.market_data.sustained_absorption import (
        ReconstructedBook,
    )

    if direction not in ("LONG", "SHORT") or type(cut_ms) is not int:
        raise ValueError("fixed direction and exact historical cut required")
    start = cut_ms - RECENT_BOX_WINDOW_MS
    prints = pinned_taker_window(
        trade_path, symbol=symbol, sha256=trade_sha256,
        start_ms=start, end_ms=cut_ms,
    )
    result = _archived_cut_flow(
        prints, symbol=symbol, direction=direction, cut_ms=cut_ms,
        trade_sha256=trade_sha256, book_sha256=book_sha256,
    )
    if result["directional_wave"] is not True:
        return result

    # Same quote-age budget and fixed levels as the shared L200 measurement.
    # This zero is a local archive grouping, not a certified live generation.
    quote_age_ms = 2000
    warmup = start - quote_age_ms
    if warmup < 0 or warmup // DAY_MS != start // DAY_MS:
        return {**result, "status": "ARCHIVE_BOOK_UNPROVEN"}
    states = []
    iterator = iter_pinned_orderbook(
        book_path, symbol=symbol, depth=200, sha256=book_sha256,
        start_ms=warmup, end_exclusive_ms=cut_ms,
    )
    try:
        for state in iterator:
            item = ReconstructedBook(
                symbol, 0, state.update_id, state.engine_at_ms,
                state.available_at_ms, state.bids, state.asks,
            )
            if item.event_ms < start and item.available_at_ms <= start:
                states = [item]
            else:
                states.append(item)
            if len(states) > 1024:
                return {**result, "status": "ARCHIVE_BOOK_UNPROVEN"}
    finally:
        iterator.close()
    return _archived_cut_absorption(result, tuple(states), prints)


def _archived_cut_flow(prints, *, symbol, direction, cut_ms, trade_sha256, book_sha256):
    from robot_entry_flow_evidence import aggregate_taker_prints, compare_flow_windows
    from terminal.market_data.passive_box_replay import RECENT_BOX_WINDOW_MS

    start = cut_ms - RECENT_BOX_WINDOW_MS
    midpoint = start + RECENT_BOX_WINDOW_MS // 2
    first = tuple(p for p in prints if p.event_ms < midpoint)
    second = tuple(p for p in prints if p.event_ms >= midpoint)
    result = {
        "symbol": symbol, "direction": direction, "start_ms": start,
        "end_exclusive_ms": cut_ms,
        "raw_trade_archive_sha256": trade_sha256,
        "orderbook_requested_sha256": book_sha256,
        "first_prints": len(first), "second_prints": len(second),
        "directional_wave": None, "repeated_recovery": None,
        "book_evaluated": False,
        "clock": "ARCHIVE_BOOK_PUBLICATION_PRINT_EVENT_TIME_ASSUMED_AVAILABLE",
        "receive_time_proven": False, "capture_completeness_proven": False,
        "live_entry_evidence": False, "trading_authorized": False,
        "execution_effect": "NONE",
    }
    if not first or not second:
        return {**result, "status": "ARCHIVE_FLOW_UNKNOWN"}
    before = aggregate_taker_prints(first, symbol=symbol, start_ms=start, end_ms=midpoint)
    after = aggregate_taker_prints(second, symbol=symbol, start_ms=midpoint, end_ms=cut_ms)
    if before is None or after is None:
        return {**result, "status": "ARCHIVE_FLOW_UNKNOWN"}

    # The canonical directional-wave predicate uses previous/current signed
    # notional fractions, directional notional and current price-change sign.
    # Within-millisecond permutations cannot change notionals. Only the
    # current window's first/last price can change that sign. Test BOTH
    # extremes via the canonical comparator, not an invented print order.
    # This proves only the requested wave boolean, not other FlowTransition
    # fields or the live sequence. Absorption still receives the original
    # millisecond events and grants no tied cross-stream matching credit.
    from dataclasses import replace
    opens = tuple(p.price for p in second if p.event_ms == second[0].event_ms)
    closes = tuple(p.price for p in second if p.event_ms == second[-1].event_ms)
    extremes = (
        replace(after, start_price=max(opens), end_price=min(closes)),
        replace(after, start_price=min(opens), end_price=max(closes)),
    )
    waves = tuple(
        (flow.buy_wave_accelerating if direction == "LONG"
         else flow.sell_wave_accelerating)
        for flow in (compare_flow_windows(before, bound, decision_ms=cut_ms)
                     for bound in extremes)
    )
    if waves[0] != waves[1]:
        return {**result, "status": "ARCHIVE_PRINT_ORDER_UNKNOWN"}
    wave = waves[0]
    result["directional_wave"] = wave
    if not wave:
        return {**result, "status": "ARCHIVE_DIRECTION_NOT_CONFIRMED"}
    return result



def _archived_cut_absorption(result, states, prints):
    from terminal.market_data.passive_box_replay import RECENT_BOX_WINDOW_MS
    from terminal.market_data.sustained_absorption import AvailablePrint, observe_sustained_absorption

    symbol, direction = result["symbol"], result["direction"]
    start, cut_ms = result["start_ms"], result["end_exclusive_ms"]
    quote_age_ms = 2000
    result["book_evaluated"] = True
    obs = observe_sustained_absorption(
        tuple(states), tuple(AvailablePrint(p, 0, p.event_ms) for p in prints),
        symbol=symbol, direction=direction, generation=0, start_ms=start,
        end_ms=cut_ms, decision_ms=cut_ms, window_ms=RECENT_BOX_WINDOW_MS // 2,
        max_quote_age_ms=quote_age_ms, level_count=5,
    )
    if obs is None:
        return {**result, "status": "ARCHIVE_BOOK_UNPROVEN"}
    result["repeated_recovery"] = obs.repeated_recovery_observed
    result["adverse_quote_break"] = obs.adverse_quote_break
    result["minimum_depth_notional"] = str(obs.minimum_depth_notional)
    confirmed = (obs.repeated_recovery_observed and not obs.adverse_quote_break
                 and obs.minimum_depth_notional > 0)
    return {
        **result,
        "status": ("ARCHIVE_FEATURES_MATCH" if confirmed
                   else "ARCHIVE_ABSORPTION_NOT_CONFIRMED"),
    }


def sweep_pinned_box_impulse(
    *, trade_path: Path, trade_sha256: str, book_path: Path, book_sha256: str,
    symbol: str, direction: str, known_after_ms: int, end_exclusive_ms: int,
    p1, p4,
) -> dict[str, object]:
    """Sample every distinct archive print/publication timestamp in one day.

    One millisecond after each event timestamp all events at that timestamp
    are available under the declared archive policy. Within-timestamp cross
    channel ordering is not invented. This is a market feature sweep at
    event cuts, not an exhaustive simulation of the live observer's clock,
    REST bracket, candidate lifetime, risk, order queue or executions.
    """
    from bisect import bisect_left
    from collections import Counter, deque
    from decimal import Decimal
    from heapq import merge
    from itertools import groupby
    from research.simulator_v2.taker_flow_archive import pinned_taker_window
    from terminal.market_data.passive_box_replay import RECENT_BOX_WINDOW_MS
    from terminal.market_data.sustained_absorption import ReconstructedBook

    if (direction not in ("LONG", "SHORT")
            or type(known_after_ms) is not int or type(end_exclusive_ms) is not int
            or not 0 <= known_after_ms < end_exclusive_ms
            or known_after_ms // DAY_MS != (end_exclusive_ms - 1) // DAY_MS
            or any(not isinstance(p, Decimal) or not p.is_finite() or p <= 0
                   for p in (p1, p4))
            or not (p4 < p1 if direction == "LONG" else p1 < p4)):
        raise ValueError("one UTC-day sweep and frozen directional P1/P4 required")

    prints = pinned_taker_window(
        trade_path, symbol=symbol, sha256=trade_sha256,
        start_ms=known_after_ms, end_ms=end_exclusive_ms,
    )
    times = tuple(p.event_ms for p in prints)
    stream = iter_pinned_orderbook(
        book_path, symbol=symbol, depth=200, sha256=book_sha256,
        start_ms=known_after_ms, end_exclusive_ms=end_exclusive_ms,
    )
    # Retain one extra state so overflow cannot silently look complete.
    recent = deque(maxlen=1025)
    counts, matches = Counter(), []
    candidate_count = book_count = cut_count = 0
    try:
        events = merge(
            ((b.available_at_ms, b) for b in stream),
            ((p.event_ms, None) for p in prints),
            key=lambda event: event[0],
        )
        for stamp, group in groupby(events, key=lambda event: event[0]):
            for _, state in group:
                if state is not None:
                    book_count += 1
                    recent.append(ReconstructedBook(
                        symbol, 0, state.update_id, state.engine_at_ms,
                        state.available_at_ms, state.bids, state.asks,
                    ))
            cut = stamp + 1
            start = cut - RECENT_BOX_WINDOW_MS
            if cut >= end_exclusive_ms or start <= known_after_ms:
                continue
            cut_count += 1
            if cut_count > 1_000_000:
                raise ValueError("historical Box sweep decision budget exceeded")
            warmup = start - 2000
            while recent and recent[0].available_at_ms < warmup:
                recent.popleft()
            left, right = bisect_left(times, start), bisect_left(times, cut)
            if right - left > 1000:
                counts["ARCHIVE_FLOW_BUDGET_EXCEEDED"] += 1
                continue
            selected = prints[left:right]
            result = _archived_cut_flow(
                selected, symbol=symbol, direction=direction, cut_ms=cut,
                trade_sha256=trade_sha256, book_sha256=book_sha256,
            )
            if result["directional_wave"] is not True:
                counts[result["status"]] += 1
                continue
            if len(recent) > 1024 or not recent:
                counts["ARCHIVE_BOOK_UNPROVEN"] += 1
                continue
            states = []
            for item in recent:
                if item.event_ms < start and item.available_at_ms <= start:
                    states = [item]
                else:
                    states.append(item)
            result = _archived_cut_absorption(result, tuple(states), selected)
            status = result["status"]
            if status != "ARCHIVE_FEATURES_MATCH":
                counts[status] += 1
                continue
            latest = recent[-1]
            # Do not infer the live max-book-age parameter; 2s is the
            # existing research quote-age bound, not a runtime assertion.
            price = latest.asks[0][0] if direction == "LONG" else latest.bids[0][0]
            inside = p4 < price <= p1 if direction == "LONG" else p1 <= price < p4
            if not 0 < cut - latest.available_at_ms <= 2000:
                counts["ARCHIVE_QUOTE_STALE"] += 1
            elif not inside:
                counts["ARCHIVE_OUTSIDE_FROZEN_ENVELOPE"] += 1
            else:
                counts["ARCHIVE_FEATURES_AND_ENVELOPE_MATCH"] += 1
                candidate_count += 1
                if len(matches) < 100:
                    matches.append({**result, "quote_price": str(price),
                                    "quote_available_at_ms": latest.available_at_ms})
    finally:
        stream.close()
    return {
        "symbol": symbol, "direction": direction,
        "known_after_ms": known_after_ms, "end_exclusive_ms": end_exclusive_ms,
        "p1": str(p1), "p4": str(p4),
        "raw_trade_archive_sha256": trade_sha256, "orderbook_sha256": book_sha256,
        "print_count": len(prints), "book_frames": book_count,
        "sampled_cuts": cut_count, "status_counts": dict(sorted(counts.items())),
        "matching_cuts": candidate_count, "first_matching_cuts": matches,
        "matching_cuts_truncated": candidate_count > len(matches),
        "sampling": "EACH_DISTINCT_ARCHIVE_EVENT_TIMESTAMP_PLUS_ONE_MS",
        "clock": "ARCHIVE_BOOK_PUBLICATION_PRINT_EVENT_TIME_ASSUMED_AVAILABLE",
        "receive_time_proven": False, "capture_completeness_proven": False,
        "live_entry_evidence": False, "trading_authorized": False,
        "execution_effect": "NONE",
    }
