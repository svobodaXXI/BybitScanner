"""Shared in-memory and private archive Box L200 research reconstruction.

Keep native event AND host availability clocks; do not repair missing updates,
claim complete prints, or turn a descriptive observation into entry advice.
No file writer, network or trading side effect.
"""
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from robot_entry_flow_evidence import (
    FlowTransition, TakerPrint, existing_pattern_entry_scope,
)
from terminal.market_data.ikigai_box_reversal_research import BoxBoundAbsorption
from terminal.market_data.impulse_producer import certified_snapshot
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


@dataclass(frozen=True, slots=True)
class BoxL200PrintJoin:
    """Same-host observation with independently corroborated print interval.

    Native book reconstruction does not certify external delivery or fills.
    The live caller must still check the lease, host revision and freshness.
    """

    absorption: BoxBoundAbsorption
    print_transition: FlowTransition
    print_facts_sha256: str
    closed_at_ms: int
    source_complete: bool = field(default=False, init=False)
    trading_authorized: bool = field(default=False, init=False)


def join_box_l200_certified_prints(
    record, snapshot: dict, receipt: dict, recent_response: object,
    previous_kline: object, current_kline: object, *,
    closed_at_ms: int, decision_ms: int,
) -> BoxL200PrintJoin | None:
    """Corroborate the exact retained 20s L200 interval, not another tape.

    The caller owns live lease / original Box plan attestation and obtains
    REST responses in the same pass. Both calculations consume the SAME
    detached tape. Never turn partial overlap into complete 20s prints or
    use candle colour as entry authority. No I/O, cache or order side effect.
    """
    try:
        scope = existing_pattern_entry_scope(record)
        if (scope is None or scope.pattern != "IKIGAI_BOX"
                or record.trading_account_id.value != "paper"
                or record.signal_snapshot["environment"] != "PAPER"
                or record.signal_snapshot["execution_authorized"] is not False
                or record.signal_snapshot["identity"]["symbol"] != scope.symbol
                or record.signal_snapshot["plan"]["direction"] != scope.direction
                or not isinstance(record.snapshot_sha256, str)
                or len(record.snapshot_sha256) != 64
                or any(c not in "0123456789abcdef" for c in record.snapshot_sha256)
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= decision_ms):
            return None
        known = record.updated_at_ms
        tape, frames = snapshot["tape"], snapshot["book_frames"]
        if (tape["symbol"] != scope.symbol
                or type(tape["generation"]) is not int
                or receipt["trade_generation"] != tape["generation"]
                or receipt["subscription_acks"] != snapshot["subscription_acks"]
                or not isinstance(frames, tuple) or not 2 <= len(frames) <= 1024):
            return None
        first = _vendor_id(frames[0][1])
        if first is None or type(frames[0][0]) is not int:
            return None
        # Identical fixed-window selection as the passive capture writer.
        start = max(first[2], frames[0][0]) + 1
        end = start + 20_000
        if (type(closed_at_ms) is not int or type(decision_ms) is not int
                or not known < start
                or not closed_at_ms - 120_000 <= start < end <= closed_at_ms):
            return None
        cutoff = next((i for i, (_, frame) in enumerate(frames)
                       if (_vendor_id(frame) or (0, 0, 0, 0))[2] >= end), None)
        if cutoff is None:
            return None
        certified = certified_snapshot(
            tape, recent_response, previous_kline, current_kline,
            closed_at_ms=closed_at_ms, decision_ms=decision_ms, source_only=True,
        )
        if certified is None:
            return None
        source = certified["flow_source"]
        prints = tuple(asdict(item) for item in tape["prints"]
                       if start <= item.timestamp_ms < end)
        result = observe_l200_window(
            symbol=scope.symbol, direction=scope.direction, start=start,
            end=end, decision=decision_ms, known=known, receipt=receipt,
            frames=frames[:cutoff + 1], raw_prints=prints,
        )
        if result.observation is None:
            return None
        return BoxL200PrintJoin(
            BoxBoundAbsorption(
                scope.candidate_id, scope.state_revision, record.snapshot_sha256,
                scope.symbol, tape["generation"], decision_ms, result.observation,
            ),
            certified["flow_observation"]["transition"],
            source["print_facts_sha256"], closed_at_ms,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None
