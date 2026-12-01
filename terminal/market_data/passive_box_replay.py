"""Shared in-memory and private archive Box L200 research reconstruction.

Keep native event AND host availability clocks; do not repair missing updates,
claim complete prints, or turn a descriptive observation into entry advice.
No file writer, network or trading side effect.
"""
from dataclasses import dataclass
from decimal import Decimal

from robot_entry_flow_evidence import TakerPrint
from terminal.market_data.research_l2_rest_anchor import _valid_side, _vendor_id
from terminal.market_data.sustained_absorption import (
    AbsorptionObservation, AvailablePrint, ReconstructedBook,
    observe_sustained_absorption,
)


@dataclass(frozen=True, slots=True)
class PassiveBoxReplay:
    status: str
    observation: AbsorptionObservation | None = None
    trade_interval_bracketed: bool = False


def replay_passive_box(payload: dict) -> PassiveBoxReplay:
    """Use precisely the recorded window, or report why it is unproven."""
    invalid = PassiveBoxReplay("INVALID_RECEIPT")
    try:
        if (payload["schema"] != "PAPER_BOX_PASSIVE_L200_V1"
                or payload["depth"] != 200
                or payload["source_complete"] is not False
                or payload["trading_authorized"] is not False):
            return invalid
        # The archive contract remains unchanged, including JSON list types.
        if (not isinstance(payload["book_frames"], list)
                or not isinstance(payload["prints"], list)):
            return invalid
        known = max(payload["approved_at_ms"], payload["candidate_updated_at_ms"])
        return observe_l200_window(
            symbol=payload["symbol"], direction=payload["direction"],
            start=payload["start_ms"], end=payload["end_ms"],
            decision=payload["captured_at_ms"], known=known,
            receipt=payload["passive_receipt"], frames=payload["book_frames"],
            raw_prints=payload["prints"],
        )
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError):
        return invalid


def observe_l200_window(
    *, symbol: str, direction: str, start: int, end: int, decision: int,
    known: int, receipt: dict, frames: tuple | list, raw_prints: tuple | list,
) -> PassiveBoxReplay:
    """Shared bounded reconstruction from a retained in-memory L200 window.

    The caller must bind the native frames, prints and receipt to one actual
    candidate and transport generation. No archive slot, file I/O or JSON
    round trip is needed. The fixed 20s observation retains the existing
    research semantics; even a valid result is not a completeness certificate
    or trading authorization.
    """
    invalid = PassiveBoxReplay("INVALID_RECEIPT")
    try:
        if (any(type(v) is not int for v in (start, end, decision, known))
                or not 0 <= known < start < end <= decision or end-start != 20_000):
            return invalid
        generation = receipt["trade_generation"]
        bracketed = receipt["trade_interval_bracketed"]
        if (type(generation) is not int or generation < 0
                or type(bracketed) is not bool
                or receipt["book_update_ids_contiguous"] is not True
                or receipt["public_trade_completeness"] != "UNPROVEN"):
            return invalid
        if (not isinstance(frames, (list, tuple)) or not 2 <= len(frames) <= 1024
                or not isinstance(raw_prints, (list, tuple)) or not 1 <= len(raw_prints) <= 1000):
            return invalid
        acks = receipt["subscription_acks"]
        topic = f"orderbook.200.{symbol}"
        for name in (topic, f"publicTrade.{symbol}"):
            ack = acks[name]
            if (ack["generation"] != generation
                    or type(ack["received_at_ms"]) is not int
                    or not 0 <= ack["received_at_ms"] <= frames[0][0]):
                return invalid

        states = []
        previous = None
        for index, (received, frame) in enumerate(frames):
            identity = _vendor_id(frame)
            if identity is None:
                return invalid
            uid, seq, event, stamp = identity
            data = frame["data"]
            if (type(received) is not int or not known <= event <= stamp <= received <= decision
                    or received-stamp > 2000 or frame["topic"] != topic
                    or data["s"] != symbol
                    or frame["type"] != ("snapshot" if index == 0 else "delta")):
                return invalid
            if previous is not None and (uid != previous[0]+1 or seq <= previous[1]
                    or not 0 <= event-previous[2] <= 2000
                    or stamp < previous[3] or not 0 <= received-previous[4] <= 2000):
                return PassiveBoxReplay("BOOK_CONTINUITY_UNPROVEN")
            previous = (uid, seq, event, stamp, received)
            if index == 0:
                bids = dict(_valid_side(data["b"], descending=True) or ())
                asks = dict(_valid_side(data["a"], descending=False) or ())
            else:
                for book, raw in ((bids, data["b"]), (asks, data["a"])):
                    if not isinstance(raw, list) or len(raw) > 200:
                        return invalid
                    seen = set()
                    for level in raw:
                        if (not isinstance(level, list) or len(level) != 2
                                or any(isinstance(v, bool) for v in level)):
                            return invalid
                        price, size = (Decimal(str(v)) for v in level)
                        if (not price.is_finite() or not size.is_finite()
                                or price <= 0 or size < 0 or price in seen):
                            return invalid
                        seen.add(price)
                        if size == 0:
                            book.pop(price, None)
                        else:
                            book[price] = size
            if not bids or not asks or max(bids) >= min(asks):
                return invalid
            if len(bids) > 200 or len(asks) > 200:
                # Do not invent a depth-trimming policy for a bounded archive.
                return PassiveBoxReplay("BOOK_DEPTH_UNPROVEN")
            if event < end:
                states.append(ReconstructedBook(
                    symbol, generation, uid, event, received,
                    tuple(sorted(bids.items(), reverse=True)), tuple(sorted(asks.items())),
                ))
        if previous[2] < end:
            return PassiveBoxReplay("WINDOW_INCOMPLETE")
        baseline = next((i for i in range(len(states)-1, -1, -1)
                         if states[i].event_ms < start), None)
        if baseline is None or states[baseline].available_at_ms > start:
            return PassiveBoxReplay("BASELINE_NOT_AVAILABLE")
        prints = []
        last_sequence = -1
        for raw in raw_prints:
            seq = raw["sequence"]
            if type(seq) is not int or seq < last_sequence or seq < 0:
                return invalid
            last_sequence = seq
            prints.append(AvailablePrint(
                TakerPrint(symbol, raw["trade_id"], raw["timestamp_ms"], raw["side"],
                           Decimal(str(raw["price"])), Decimal(str(raw["quantity"]))),
                generation, raw["received_at_ms"],
            ))
        observation = observe_sustained_absorption(
            tuple(states[baseline:]), tuple(prints), symbol=symbol, direction=direction,
            generation=generation, start_ms=start, end_ms=end, decision_ms=decision,
            window_ms=10_000, max_quote_age_ms=2000, level_count=5,
        )
        if observation is None:
            return PassiveBoxReplay("CAUSAL_REPLAY_UNPROVEN")
        return PassiveBoxReplay("OBSERVED_UNATTESTED", observation, bracketed)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError):
        return invalid
