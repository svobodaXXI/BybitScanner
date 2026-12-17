"""Pinned public-trade replay for one existing pattern candidate.

This adapter is SIMULATION evidence only.  It reuses the production flow
window/comparison primitives, preserves exact candidate/source identity and
fails closed when archive ordering cannot establish one unique transition.
It never constructs a live CandidateBoundFlowEvidence or authorizes PAPER.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path

from robot_entry_flow_evidence import (
    FlowTransition, FlowWindow, aggregate_taker_prints, compare_flow_windows,
)
from research.simulator_v2.taker_flow_archive import pinned_taker_window


@dataclass(frozen=True, slots=True)
class HistoricalPatternFlowDecision:
    candidate_id: str
    state_revision: int
    symbol: str
    direction: str
    start_ms: int
    decision_ms: int
    window_ms: int
    trade_sha256: str
    first_prints: int
    second_prints: int
    status: str
    transition: FlowTransition | None
    live_receipt_proven: bool = False
    transport_generation_proven: bool = False
    trading_authorized: bool = False


def _window_variants(window: FlowWindow, prints: tuple) -> tuple[FlowWindow, ...]:
    first_ms, last_ms = prints[0].event_ms, prints[-1].event_ms
    opens = tuple(sorted({item.price for item in prints if item.event_ms == first_ms}))
    closes = tuple(sorted({item.price for item in prints if item.event_ms == last_ms}))
    return tuple(
        replace(window, start_price=start, end_price=end)
        for start, end in product(opens, closes)
    )


def replay_pinned_pattern_flow(
    *, trade_path: Path, trade_sha256: str, candidate_id: str,
    state_revision: int, symbol: str, direction: str,
    start_ms: int, decision_ms: int, window_ms: int = 60_000,
) -> HistoricalPatternFlowDecision:
    """Replay two completed causal windows through the shared flow predicate.

    Public archive event time cannot prove local receipt time or WebSocket
    generation.  Even a positive directional wave therefore remains a
    simulation decision and cannot be submitted as live Robot evidence.
    """
    if (
        not isinstance(candidate_id, str) or not candidate_id
        or type(state_revision) is not int or state_revision < 0
        or not isinstance(symbol, str) or not symbol.endswith("USDT")
        or direction not in ("LONG", "SHORT")
        or type(start_ms) is not int or type(decision_ms) is not int
        or type(window_ms) is not int or window_ms <= 0
        or start_ms < 0 or start_ms % window_ms
        or decision_ms != start_ms + 2 * window_ms
        or not isinstance(trade_sha256, str) or len(trade_sha256) != 64
        or any(char not in "0123456789abcdef" for char in trade_sha256)
    ):
        raise ValueError("exact candidate, source and two aligned windows required")

    prints = pinned_taker_window(
        Path(trade_path), symbol=symbol, sha256=trade_sha256,
        start_ms=start_ms, end_ms=decision_ms,
    )
    split_ms = start_ms + window_ms
    first = tuple(item for item in prints if item.event_ms < split_ms)
    second = tuple(item for item in prints if item.event_ms >= split_ms)
    base = dict(
        candidate_id=candidate_id, state_revision=state_revision,
        symbol=symbol, direction=direction, start_ms=start_ms,
        decision_ms=decision_ms, window_ms=window_ms,
        trade_sha256=trade_sha256, first_prints=len(first),
        second_prints=len(second),
    )
    if not first or not second:
        return HistoricalPatternFlowDecision(
            **base, status="ARCHIVE_FLOW_UNKNOWN", transition=None,
        )

    previous = aggregate_taker_prints(
        first, symbol=symbol, start_ms=start_ms, end_ms=split_ms,
    )
    current = aggregate_taker_prints(
        second, symbol=symbol, start_ms=split_ms, end_ms=decision_ms,
    )
    transitions = {
        compare_flow_windows(before, after, decision_ms=decision_ms)
        for before, after in product(
            _window_variants(previous, first),
            _window_variants(current, second),
        )
    }
    if len(transitions) != 1:
        return HistoricalPatternFlowDecision(
            **base, status="ARCHIVE_PRINT_ORDER_UNKNOWN", transition=None,
        )
    transition = transitions.pop()
    directional = (
        transition.buy_wave_accelerating
        if direction == "LONG"
        else transition.sell_wave_accelerating
    )
    return HistoricalPatternFlowDecision(
        **base,
        status=(
            "ARCHIVE_DIRECTION_CONFIRMED"
            if directional else "ARCHIVE_DIRECTION_NOT_CONFIRMED"
        ),
        transition=transition,
    )
