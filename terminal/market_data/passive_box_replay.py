"""Shared in-memory and private archive Box L200 research reconstruction.

Keep native event AND host availability clocks; do not repair missing updates,
claim complete prints, or turn a descriptive observation into entry advice.
No file writer, network or trading side effect.
"""
import hashlib
from collections import deque
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from robot_entry_flow_evidence import (
    FlowTransition, TakerPrint, aggregate_taker_prints, compare_flow_windows,
    existing_pattern_entry_scope,
)
from terminal.market_data.ikigai_box_reversal_research import BoxBoundAbsorption
from terminal.market_data.impulse_producer import certified_snapshot
from terminal.market_data.impulse_observation import ObservedPrint, audit_recent_trade_overlap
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


class _BookFault(ValueError):
    pass


class L200BookCursor:
    """Bounded off-ingress reconstruction using native IDs, not synthetic snapshots.

    Advance with overlapping retained raw frames, or the next actual consecutive
    update after the previous witness. A missing update or invalid clock destroys
    the checkpoint. A new genuine snapshot can establish a new baseline.
    """

    def __init__(self, symbol: str, generation: int, known: int, *, epoch: int | None = None) -> None:
        self.symbol, self.generation, self.known = symbol, generation, known
        self.epoch = epoch
        self.reset()

    def reset(self) -> None:
        self.anchor = None
        self.last = None
        self.previous = None
        self.bids = self.asks = None
        self.states = deque(maxlen=1024)
        self.status = "NO_BASELINE"

    def advance(self, frames, *, decision: int) -> bool:
        if not isinstance(frames, (list, tuple)) or not 1 <= len(frames) <= 1024:
            self.reset()
            return False
        try:
            if frames[0][1]["type"] == "snapshot" and frames[0] is not self.anchor:
                self.reset()
                self.anchor = frames[0]
            if self.anchor is None:
                raise _BookFault("NO_BASELINE")
            start = next((i + 1 for i, row in enumerate(frames)
                          if row is self.last), 0)
            if self.last is not None and start == 0 and frames[0][1]["type"] == "snapshot":
                # A detached replacement cannot be treated as an overlap.
                raise _BookFault("BOOK_CONTINUITY_UNPROVEN")
            for row in frames[start:]:
                self._apply(row, decision)
            self.status = "OBSERVED_UNATTESTED"
            return True
        except _BookFault as error:
            self.reset()
            self.status = str(error)
            return False
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError):
            self.reset()
            self.status = "INVALID_RECEIPT"
            return False

    def _apply(self, row, decision):
        received, frame = row
        previous = self.previous
        bids, asks = self.bids, self.asks
        known, symbol = self.known, self.symbol
        topic = f"orderbook.200.{symbol}"
        identity = _vendor_id(frame)
        if identity is None:
            raise _BookFault("INVALID_RECEIPT")
        uid, seq, event, stamp = identity
        data = frame["data"]
        if (type(received) is not int or not known <= event <= stamp <= received <= decision
                or received-stamp > 2000 or frame["topic"] != topic
                or data["s"] != symbol
                or frame["type"] != ("snapshot" if previous is None else "delta")):
            raise _BookFault("INVALID_RECEIPT")
        if previous is not None and (uid != previous[0]+1 or seq <= previous[1]
                or not 0 <= event-previous[2] <= 2000
                or stamp < previous[3] or not 0 <= received-previous[4] <= 2000):
            raise _BookFault("BOOK_CONTINUITY_UNPROVEN")
        previous = (uid, seq, event, stamp, received)
        if bids is None:
            bids = dict(_valid_side(data["b"], descending=True) or ())
            asks = dict(_valid_side(data["a"], descending=False) or ())
        else:
            for book, raw in ((bids, data["b"]), (asks, data["a"])):
                if not isinstance(raw, list) or len(raw) > 200:
                    raise _BookFault("INVALID_RECEIPT")
                seen = set()
                for level in raw:
                    if (not isinstance(level, list) or len(level) != 2
                            or any(isinstance(v, bool) for v in level)):
                        raise _BookFault("INVALID_RECEIPT")
                    price, size = (Decimal(str(v)) for v in level)
                    if (not price.is_finite() or not size.is_finite()
                            or price <= 0 or size < 0 or price in seen):
                        raise _BookFault("INVALID_RECEIPT")
                    seen.add(price)
                    if size == 0:
                        book.pop(price, None)
                    else:
                        book[price] = size
        if not bids or not asks or max(bids) >= min(asks):
            raise _BookFault("INVALID_RECEIPT")
        if len(bids) > 200 or len(asks) > 200:
            # Do not invent a depth-trimming policy for a bounded archive.
            raise _BookFault("BOOK_DEPTH_UNPROVEN")

        self.previous, self.bids, self.asks = previous, bids, asks
        self.last = row
        self.states.append(ReconstructedBook(
            symbol, self.generation, uid, event, received,
            tuple(sorted(bids.items(), reverse=True)), tuple(sorted(asks.items())),
        ))

    def window(self, *, start: int, end: int, decision: int):
        """A last pre-window baseline and actual end witness are mandatory."""
        if not any(item.event_ms >= end and item.available_at_ms <= decision
                   for item in self.states):
            return "WINDOW_INCOMPLETE", ()
        states = tuple(item for item in self.states if item.event_ms < end)
        baseline = next((i for i in range(len(states)-1, -1, -1)
                         if states[i].event_ms < start), None)
        if baseline is None or states[baseline].available_at_ms > start:
            return "BASELINE_NOT_AVAILABLE", ()
        if any(item.available_at_ms > decision for item in states[baseline:]):
            return "INVALID_RECEIPT", ()
        return "OBSERVED_UNATTESTED", states[baseline:]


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

        cursor = L200BookCursor(symbol, generation, known)
        if not cursor.advance(frames, decision=decision):
            return PassiveBoxReplay("INVALID_RECEIPT" if cursor.status == "NO_BASELINE"
                                    else cursor.status)
        return _measure_l200_window(
            cursor, direction=direction, start=start, end=end, decision=decision,
            raw_prints=raw_prints, bracketed=bracketed,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError):
        return invalid


def _measure_l200_window(cursor: L200BookCursor, *, direction: str,
                         start: int, end: int, decision: int, raw_prints,
                         bracketed: bool = False) -> PassiveBoxReplay:
    invalid = PassiveBoxReplay("INVALID_RECEIPT")
    try:
        if (not cursor.known < start < end <= decision or end - start != 20_000
                or not isinstance(raw_prints, (tuple, list)) or not 1 <= len(raw_prints) <= 1000):
            return invalid
        symbol, generation = cursor.symbol, cursor.generation
        status, states = cursor.window(start=start, end=end, decision=decision)
        if not states:
            return PassiveBoxReplay(status)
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
            states, tuple(prints), symbol=symbol, direction=direction,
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
    record, snapshot: dict, receipt: dict | None, recent_response: object,
    previous_kline: object, current_kline: object, *,
    closed_at_ms: int, decision_ms: int, cursor: L200BookCursor | None = None,
) -> BoxL200PrintJoin | None:
    """Corroborate the exact retained 20s L200 interval, not another tape.

    The caller owns live lease / original Box plan attestation and obtains
    REST responses in the same pass. Both calculations consume the SAME
    detached tape. Never turn partial overlap into complete 20s prints or
    use candle colour as entry authority. No I/O, cache or order side effect.
    """
    try:
        scope = _box_scope(record, decision_ms)
        if scope is None:
            return None
        known = record.updated_at_ms
        tape, frames = snapshot["tape"], snapshot["book_frames"]
        if (tape["symbol"] != scope.symbol
                or type(tape["generation"]) is not int
                or not isinstance(frames, tuple) or not 1 <= len(frames) <= 1024
                or type(closed_at_ms) is not int or type(decision_ms) is not int):
            return None
        if cursor is None:
            if (receipt is None or receipt["trade_generation"] != tape["generation"]
                    or receipt["subscription_acks"] != snapshot["subscription_acks"]
                    or len(frames) < 2):
                return None
            first = _vendor_id(frames[0][1])
            if first is None or type(frames[0][0]) is not int:
                return None
            # Preserve the fixed research-archive window.
            start = max(first[2], frames[0][0]) + 1
            end = start + 20_000
            cutoff = next((i for i, (_, frame) in enumerate(frames)
                           if (_vendor_id(frame) or (0, 0, 0, 0))[2] >= end), None)
            if cutoff is None:
                return None
        else:
            # Latest complete 20s of the already certified M1 pair; no
            # selecting a favourable window from the retained history.
            if (not isinstance(cursor, L200BookCursor)
                    or cursor.symbol != scope.symbol or cursor.known != known
                    or cursor.generation != tape["generation"]
                    or type(cursor.epoch) is not int or cursor.epoch != snapshot["book_epoch"]
                    or cursor.anchor is None or cursor.last is not frames[-1]):
                return None
            for topic in (f"orderbook.200.{scope.symbol}", f"publicTrade.{scope.symbol}"):
                ack = snapshot["subscription_acks"][topic]
                if (ack["generation"] != cursor.generation
                        or type(ack["received_at_ms"]) is not int
                        or not 0 <= ack["received_at_ms"] <= cursor.anchor[0]):
                    return None
            end = closed_at_ms
            start = end - 20_000
        if not known < start or not closed_at_ms - 120_000 <= start < end <= closed_at_ms:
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
        if cursor is None:
            result = observe_l200_window(
                symbol=scope.symbol, direction=scope.direction, start=start,
                end=end, decision=decision_ms, known=known, receipt=receipt,
                frames=frames[:cutoff + 1], raw_prints=prints,
            )
        else:
            result = _measure_l200_window(
                cursor, direction=scope.direction, start=start, end=end,
                decision=decision_ms, raw_prints=prints,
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


# Reuse the existing 20s/two-half observation and 5s preview freshness.
# These are source-observation limits, not calibrated trading thresholds.
RECENT_BOX_WINDOW_MS = 20_000
RECENT_BOX_MAX_AGE_MS = 5_000


def _box_scope(record, decision_ms):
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
        return scope
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class BoxRecentPrintJoin:
    absorption: BoxBoundAbsorption
    print_transition: FlowTransition
    print_facts_sha256: str
    start_ms: int
    end_ms: int
    matched_prints: int
    source_kind: str = field(default="BYBIT_RECENT_TRADE_EXACT_OVERLAP", init=False)
    source_complete: bool = field(default=False, init=False)
    trading_authorized: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class PatternRecentPrintJoin:
    """Candidate-bound L200/print observation, never admission or a fill proof.

    The caller owns frozen geometry, the current host/lease recheck after REST,
    and independent READY book, risk and protected execution. Direction of the
    observation is not a Robot state transition.
    """
    candidate_id: str
    state_revision: int
    snapshot_sha256: str
    symbol: str
    pattern: str
    generation: int
    book_epoch: int
    available_at_ms: int
    absorption: AbsorptionObservation
    print_transition: FlowTransition
    print_facts_sha256: str
    start_ms: int
    end_ms: int
    matched_prints: int
    source_kind: str = field(default="BYBIT_RECENT_TRADE_EXACT_OVERLAP", init=False)
    source_complete: bool = field(default=False, init=False)
    trading_authorized: bool = field(default=False, init=False)


def _recent_pattern_window(record, snapshot, cursor, *, symbol, decision_ms):
    """Select the latest bracketed past interval, without price selection or IO."""
    try:
        if not isinstance(cursor, L200BookCursor):
            return None
        tape, frames = snapshot["tape"], snapshot["book_frames"]
        if (cursor.symbol != symbol or cursor.known != record.updated_at_ms
                or tape["symbol"] != symbol or tape["generation"] != cursor.generation
                or tape["invalid_frames"] != 0 or tape["order_authority"] is not False
                or tape["continuity"] != "UNPROVEN"
                or type(cursor.epoch) is not int or cursor.epoch != snapshot["book_epoch"]
                or cursor.anchor is None or not frames or cursor.last is not frames[-1]
                or not isinstance(tape["prints"], tuple) or not tape["prints"]):
            return None
        for topic in (f"orderbook.200.{symbol}", f"publicTrade.{symbol}"):
            ack = snapshot["subscription_acks"][topic]
            if (ack["generation"] != cursor.generation
                    or type(ack["received_at_ms"]) is not int
                    or not 0 <= ack["received_at_ms"] <= cursor.anchor[0]):
                return None
        prints = tape["prints"]
        if any(not isinstance(p, ObservedPrint) or type(p.received_at_ms) is not int
               or not p.timestamp_ms <= p.received_at_ms <= decision_ms for p in prints):
            return None
        end = min(prints[-1].timestamp_ms, cursor.previous[2])
        start = end - RECENT_BOX_WINDOW_MS
        if not record.updated_at_ms < start < end <= decision_ms <= end + RECENT_BOX_MAX_AGE_MS:
            return None
        if prints[0].timestamp_ms >= start or prints[-1].timestamp_ms < end:
            return None
        midpoint = start + RECENT_BOX_WINDOW_MS // 2
        if not any(start <= p.timestamp_ms < midpoint for p in prints) or not any(
                midpoint <= p.timestamp_ms < end for p in prints):
            return None
        if not cursor.window(start=start, end=end, decision=decision_ms)[1]:
            return None
        return start, end
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def _join_pattern_recent_prints(record, snapshot, cursor, recent_response, *,
                                symbol, direction, window, decision_ms):
    """REST-bracketed exact print overlap + causal L200, no M1 dependency.

    The caller must fence the detached source across REST and reject late
    changes to this window. Exact overlap is not an exchange completeness
    claim; no entry or risk authority is provided.
    """
    try:
        if _recent_pattern_window(record, snapshot, cursor, symbol=symbol,
                                  decision_ms=decision_ms) != window or window is None:
            return None
        start, end = window
        if (type(recent_response.get("time")) is not int
                or not end <= recent_response["time"] <= decision_ms):
            return None
        # The REST bracket itself must be known by the response time.
        rows = recent_response["result"]["list"]
        if not isinstance(rows, list) or not 2 <= len(rows) <= 1000:
            return None
        if any(not isinstance(row["time"], str) or not row["time"].isascii()
               or not row["time"].isdecimal()
               or int(row["time"]) > recent_response["time"] for row in rows):
            return None
        tape = snapshot["tape"]
        audit = audit_recent_trade_overlap(tape, recent_response,
                                           start_ms=start, end_ms=end)
        if audit.status != "EXACT_OVERLAP_MATCH":
            return None
        selected = tuple(p for p in tape["prints"] if start <= p.timestamp_ms < end)
        midpoint = start + RECENT_BOX_WINDOW_MS // 2
        windows = tuple(aggregate_taker_prints(
            tuple(TakerPrint(symbol, p.trade_id, p.timestamp_ms,
                             p.side, p.price, p.quantity)
                  for p in selected if left <= p.timestamp_ms < right),
            symbol=symbol, start_ms=left, end_ms=right,
        ) for left, right in ((start, midpoint), (midpoint, end)))
        if any(w is None for w in windows):
            return None
        result = _measure_l200_window(
            cursor, direction=direction, start=start, end=end,
            decision=decision_ms, raw_prints=tuple(asdict(p) for p in selected),
            bracketed=True,
        )
        if result.observation is None:
            return None
        digest = hashlib.sha256("\n".join(
            f"{p.trade_id}|{p.timestamp_ms}|{p.sequence}|{p.side}|{p.price}|{p.quantity}"
            for p in selected).encode("utf-8")).hexdigest()
        return PatternRecentPrintJoin(
            candidate_id=record.candidate_id, state_revision=record.state_revision,
            snapshot_sha256=record.snapshot_sha256, symbol=symbol,
            pattern=record.signal_snapshot["pattern"], generation=cursor.generation,
            book_epoch=cursor.epoch, available_at_ms=decision_ms,
            absorption=result.observation,
            print_transition=compare_flow_windows(*windows, decision_ms=decision_ms),
            print_facts_sha256=digest, start_ms=start, end_ms=end,
            matched_prints=audit.matched_count,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None



def recent_box_window(record, snapshot, cursor, *, decision_ms):
    scope = _box_scope(record, decision_ms)
    if scope is None:
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=scope.symbol, decision_ms=decision_ms,
    )


def join_box_recent_prints(record, snapshot, cursor, recent_response, *,
                           window, decision_ms):
    scope = _box_scope(record, decision_ms)
    if scope is None:
        return None
    joined = _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=scope.symbol,
        direction=scope.direction, window=window, decision_ms=decision_ms,
    )
    if joined is None:
        return None
    return BoxRecentPrintJoin(
        BoxBoundAbsorption(joined.candidate_id, joined.state_revision,
                           joined.snapshot_sha256, joined.symbol, joined.generation,
                           joined.available_at_ms, joined.absorption),
        joined.print_transition, joined.print_facts_sha256,
        joined.start_ms, joined.end_ms, joined.matched_prints,
    )


def _triangle_recent_symbol(record, direction, decision_ms):
    """Observation scope only; the Triangle adapter owns geometry validation.

    Before the candle-derived breakout, both directions can be evaluated from
    the same detached source. An already bound opposite direction is rejected.
    """
    try:
        from robot_state_machine import STATE_VERSION
        snapshot, state = record.signal_snapshot, record.robot_state
        symbol = record.symbol.value
        phase = state["phase"]
        if (type(decision_ms) is not int or direction not in ("LONG", "SHORT")
                or record.status != "APPROVED"
                or record.trading_account_id.value != "paper"
                or snapshot["pattern"] != "Triangle Compression"
                or snapshot.get("symbol", symbol) != symbol
                or state["pattern"] != snapshot["pattern"]
                or state["state_version"] != STATE_VERSION
                or phase not in ("WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED")
                or (state.get("direction") is not None if phase == "WAITING_BREAKOUT"
                    else state.get("direction") != direction)
                or state.get("execution") not in (None, {})
                or not isinstance(symbol, str) or not symbol.isalnum()
                or not symbol.endswith("USDT")
                or not isinstance(record.candidate_id, str) or not record.candidate_id
                or type(record.state_revision) is not int or record.state_revision < 0
                or not isinstance(record.snapshot_sha256, str)
                or len(record.snapshot_sha256) != 64
                or any(c not in "0123456789abcdef" for c in record.snapshot_sha256)
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= decision_ms):
            return None
        return symbol
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def recent_triangle_window(record, snapshot, cursor, *, direction, decision_ms):
    """Select an exact short past interval without requiring an M1 close."""
    symbol = _triangle_recent_symbol(record, direction, decision_ms)
    if symbol is None:
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=symbol, decision_ms=decision_ms,
    )


def join_triangle_recent_prints(record, snapshot, cursor, recent_response, *,
                                direction, window, decision_ms):
    """Measure the same source as Box, without Box levels or entry predicates."""
    symbol = _triangle_recent_symbol(record, direction, decision_ms)
    if symbol is None:
        return None
    return _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=symbol,
        direction=direction, window=window, decision_ms=decision_ms,
    )
