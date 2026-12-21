"""Shared in-memory and private archive Box L200 research reconstruction.

Keep native event AND host availability clocks; do not repair missing updates,
claim complete prints, or turn a descriptive observation into entry advice.
No file writer, network or trading side effect.
"""
import hashlib
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from fractions import Fraction

from robot_entry_flow_evidence import (
    FlowTransition, TakerPrint, aggregate_taker_prints, compare_flow_windows,
    existing_pattern_entry_scope, RecentPrintActivity, measure_recent_print_activity,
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


class _LateBookReceipt(_BookFault):
    """A fixed ingress timestamp exceeded the existing source delay bound."""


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
        self.late_receipt = False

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
            self.late_receipt = isinstance(error, _LateBookReceipt)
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
                or frame["topic"] != topic
                or data["s"] != symbol
                or frame["type"] != ("snapshot" if previous is None else "delta")):
            raise _BookFault("INVALID_RECEIPT")
        if received - stamp > 2000:
            raise _LateBookReceipt("INVALID_RECEIPT")
        # A quiet delta stream is not a missing update. Native live samples
        # have consecutive u across 2-4s of silence. Preserve strict update,
        # sequence and clock order; freshness belongs to the actual quote use.
        if previous is not None and (uid != previous[0]+1 or seq <= previous[1]
                or event < previous[2]
                or stamp < previous[3] or received < previous[4]):
            raise _BookFault("BOOK_CONTINUITY_UNPROVEN")
        previous = (uid, seq, event, stamp, received)
        if bids is None:
            bids = dict(_valid_side(data["b"], descending=True) or ())
            asks = dict(_valid_side(data["a"], descending=False) or ())
        else:
            for book, raw in ((bids, data["b"]), (asks, data["a"])):
                # A delta can remove 200 old levels and add 200 new ones.
                # The reconstructed side remains bounded to 200 below.
                if not isinstance(raw, list) or len(raw) > 400:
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

    def previous_causal_start(self, *, start: int, earliest: int) -> int | None:
        """Latest earlier native boundary if the nominal baseline arrived late.

        Select on clocks alone, not book levels, print side or entry outcome.
        A missing baseline cannot be recovered by moving further into the past.
        The normal window and absorption proofs still own all acceptance.
        """
        states = tuple(item for item in self.states if item.event_ms < start)
        if not states or states[-1].available_at_ms <= start:
            return None
        for i in range(len(states) - 1, 0, -1):
            cut = states[i].event_ms
            if cut < earliest:
                break
            prior = states[i - 1]
            if prior.event_ms < cut and prior.available_at_ms <= cut:
                return cut
        return None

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
            allow_sparse_updates=True,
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
class DisplayedLevelGrowth:
    price: Decimal
    baseline_notional: Decimal
    current_excess_notional: Decimal
    minimum_excess_notional: Decimal
    minimum_relative_to_baseline_median: Decimal
    observed_since_ms: int
    last_observed_ms: int


@dataclass(frozen=True, slots=True)
class DisplayedDepthGrowth:
    """Fixed-band displayed depth, not placement, execution or participant proof."""
    baseline_median_notional: Decimal
    active_level_count: int
    strongest: DisplayedLevelGrowth | None


def _measure_displayed_growth(states, *, side) -> DisplayedDepthGrowth | None:
    """Use only the already validated L200 states of the same native join.

    Freeze the initial five levels plus the initial spread; do not move the
    reference with the best quote. Loss of visible outer-band coverage makes
    the measurement unknown. Track continuous positive excess over the initial
    displayed quantity, resetting on any return to baseline. A restored level
    at its original size is not new density. Report the strongest minimum
    excess and its witnessed lifetime, without a significance threshold.
    """
    if not states or side not in ("bids", "asks"):
        return None
    initial = dict(getattr(states[0], side))
    is_bid = side == "bids"
    levels = sorted(initial, reverse=is_bid)[:5]
    if len(levels) != 5:
        return None
    edge = levels[-1]
    opposite = (min(p for p, _ in states[0].asks) if is_bid
                else max(p for p, _ in states[0].bids))
    baseline_median = sorted(p * initial[p] for p in levels)[2]
    active = {}
    for state in states[1:]:
        book = getattr(state, side)
        if not book or (min(p for p, _ in book) > edge if is_bid
                        else max(p for p, _ in book) < edge):
            return None
        updated = {}
        for price, quantity in book:
            if not (edge <= price < opposite if is_bid else opposite < price <= edge):
                continue
            excess = price * (quantity - initial.get(price, Decimal(0)))
            if excess <= 0:
                continue
            prior = active.get(price)
            since = prior.observed_since_ms if prior is not None else state.event_ms
            minimum = min(prior.minimum_excess_notional, excess) if prior else excess
            updated[price] = DisplayedLevelGrowth(
                price, price * initial.get(price, Decimal(0)), excess, minimum,
                minimum / baseline_median, since, state.event_ms,
            )
        active = updated
    strongest = max(active.values(), key=lambda item: (
        item.minimum_excess_notional, item.last_observed_ms-item.observed_since_ms,
        item.price,
    ), default=None)
    return DisplayedDepthGrowth(baseline_median, len(active), strongest)


@dataclass(frozen=True, slots=True)
class BoxRecentPrintJoin:
    absorption: BoxBoundAbsorption
    print_transition: FlowTransition
    print_facts_sha256: str
    start_ms: int
    end_ms: int
    matched_prints: int
    # Optional descriptive measurement; not part of receipt identity or authorization.
    relative_print_activity: RecentPrintActivity | None = field(default=None, compare=False)
    bid_depth_growth: DisplayedDepthGrowth | None = field(default=None, compare=False)
    ask_depth_growth: DisplayedDepthGrowth | None = field(default=None, compare=False)
    source_kind: str = field(default="BYBIT_RECENT_TRADE_EXACT_OVERLAP", init=False)
    source_complete: bool = field(default=False, init=False)
    trading_authorized: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class OneSidedBoundary:
    """Exact directional neckline, not a synthetic opposite ray."""
    direction: str
    price: Fraction


def head_shoulders_boundary_query(source):
    """Prepare a read-only event-time query from one validated frozen source."""
    from geometry.head_shoulders import frozen_head_shoulders_neckline_query

    prepared = frozen_head_shoulders_neckline_query(source)
    if prepared is None:
        return None
    direction, neckline = prepared

    def bounds(at_ms):
        price = neckline(at_ms)
        return OneSidedBoundary(direction, price) if price is not None else None

    return bounds


@dataclass(frozen=True, slots=True)
class BoundaryCrossingObservation:
    """Observed directional print crossing followed by a two-sided L200 quote.

    Not a claim of sustained breakout, complete exchange coverage, passive
    execution or order authority. The owning adapter supplies its canonical
    frozen, pre-apex geometry at each native event time.
    """
    inside_print_at_ms: int
    outside_print_at_ms: int
    last_outside_print_at_ms: int
    directional_outside_prints: int
    book_event_at_ms: int
    book_available_at_ms: int
    # One-neck observations retain the exact rational price; no owner intent
    # or persistence adapter consumes that variant yet.
    boundary_at_end: Decimal | Fraction
    best_bid: Decimal
    best_ask: Decimal
    wave_accelerating: bool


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
    boundary_crossing: BoundaryCrossingObservation | None = None
    source_kind: str = field(default="BYBIT_RECENT_TRADE_EXACT_OVERLAP", init=False)
    source_complete: bool = field(default=False, init=False)
    trading_authorized: bool = field(default=False, init=False)


def native_ack_bound(ack, *, generation, anchor_ms, cutoff_ms):
    """Same-lease confirmation before use; pre-ACK snapshot needs send proof.

    The hub binds request ID to its current socket/lease. Older archive and
    test receipts without send evidence retain their original ACK-first rule.
    Never backdate the ACK or claim that a pre-ACK trading window was known.
    """
    received = ack["received_at_ms"]
    if (ack["generation"] != generation or type(received) is not int
            or not 0 <= received <= cutoff_ms):
        return False
    if "sent_at_ms" not in ack:
        return received <= anchor_ms
    sent = ack["sent_at_ms"]
    request = ack.get("request_id")
    return (isinstance(request, str) and request.startswith("f:")
            and type(sent) is int and 0 <= sent <= min(anchor_ms, received))


def _recent_pattern_window(record, snapshot, cursor, *, symbol, decision_ms, on_failure=None, on_detail=None):
    """Select a fresh causal past interval, without price selection or IO."""
    def reject(reason):
        if on_failure is not None:
            on_failure(reason)
        return None

    try:
        if not isinstance(cursor, L200BookCursor):
            return reject("window_cursor_type")
        tape, frames = snapshot["tape"], snapshot["book_frames"]
        if (cursor.symbol != symbol or cursor.known != record.updated_at_ms
                or tape["symbol"] != symbol or tape["generation"] != cursor.generation
                or tape["invalid_frames"] != 0 or tape["order_authority"] is not False
                or tape["continuity"] != "UNPROVEN"
                or type(cursor.epoch) is not int or cursor.epoch != snapshot["book_epoch"]
                or cursor.anchor is None or not frames or cursor.last is not frames[-1]
                or not isinstance(tape["prints"], tuple)):
            return reject("window_source_binding")
        if not tape["prints"]:
            return reject("window_empty_tape")
        for topic in (f"orderbook.200.{symbol}", f"publicTrade.{symbol}"):
            ack = snapshot["subscription_acks"][topic]
            if not native_ack_bound(ack, generation=cursor.generation,
                                    anchor_ms=cursor.anchor[0], cutoff_ms=decision_ms):
                return reject("window_ack_binding")
        prints = tape["prints"]
        if any(not isinstance(p, ObservedPrint) or type(p.received_at_ms) is not int
               or not p.timestamp_ms <= p.received_at_ms <= decision_ms for p in prints):
            return reject("window_print_clock")
        end = min(prints[-1].timestamp_ms, cursor.previous[2])
        start = end - RECENT_BOX_WINDOW_MS
        def interval_rejection(left, right):
            if not record.updated_at_ms < left < right <= decision_ms <= right + RECENT_BOX_MAX_AGE_MS:
                return ("window_stale" if decision_ms > right + RECENT_BOX_MAX_AGE_MS
                        else "window_interval_clock")
            if any(snapshot["subscription_acks"][topic]["received_at_ms"] > left
                   for topic in (f"orderbook.200.{symbol}", f"publicTrade.{symbol}")):
                return "window_ack_warmup"
            if prints[0].timestamp_ms >= left or prints[-1].timestamp_ms < right:
                return "window_print_bracket"
            midpoint = left + RECENT_BOX_WINDOW_MS // 2
            if not any(left <= p.timestamp_ms < midpoint for p in prints) or not any(
                    midpoint <= p.timestamp_ms < right for p in prints):
                return "window_print_halves"
            return None

        reason = interval_rejection(start, end)
        if reason is not None:
            return reject(reason)
        book_status, book_states = cursor.window(start=start, end=end, decision=decision_ms)
        if not book_states and book_status == "BASELINE_NOT_AVAILABLE":
            # The newest nominal cut may straddle a book update that had not
            # arrived at its start. Select exactly one earlier native boundary
            # using clocks only, then require the original complete proofs.
            # Do not search on print direction, absorption or price outcomes.
            earlier = cursor.previous_causal_start(
                start=start, earliest=decision_ms - RECENT_BOX_MAX_AGE_MS - RECENT_BOX_WINDOW_MS,
            )
            if earlier is None:
                fallback_detail = "detail_window_fallback_no_cut"
            else:
                earlier_end = earlier + RECENT_BOX_WINDOW_MS
                earlier_reason = interval_rejection(earlier, earlier_end)
                if earlier_reason is None:
                    earlier_status, earlier_books = cursor.window(
                        start=earlier, end=earlier_end, decision=decision_ms,
                    )
                    if earlier_books:
                        return earlier, earlier_end
                    fallback_detail = "detail_window_fallback_book_" + earlier_status.lower()
                else:
                    fallback_detail = "detail_window_fallback_interval_" + earlier_reason
            if on_detail is not None:
                on_detail(fallback_detail)
        if not book_states:
            return reject({
                "WINDOW_INCOMPLETE": "window_book_end_missing",
                "BASELINE_NOT_AVAILABLE": "window_book_baseline_missing",
                "INVALID_RECEIPT": "window_book_clock",
            }.get(book_status, "window_book_witness"))
        return start, end
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return reject("window_malformed")


def native_window_failure_detail(snapshot, cursor, *, decision_ms, reason):
    """Refine existing observer counters only; never change window selection."""
    if reason not in ("window_stale", "window_book_baseline_missing"):
        return None
    try:
        tape_end = snapshot["tape"]["prints"][-1].timestamp_ms
        book_end = cursor.previous[2]
        if reason == "window_stale":
            book_stale = decision_ms > book_end + RECENT_BOX_MAX_AGE_MS
            tape_stale = decision_ms > tape_end + RECENT_BOX_MAX_AGE_MS
            if book_stale and tape_stale:
                return "detail_window_stale_both"
            if book_stale:
                return "detail_window_stale_book"
            if tape_stale:
                return "detail_window_stale_tape"
            return "detail_window_stale_unclassified"
        start = min(tape_end, book_end) - RECENT_BOX_WINDOW_MS
        baseline = next((state for state in reversed(cursor.states)
                         if state.event_ms < start), None)
        if baseline is not None:
            if baseline.available_at_ms > start:
                return "detail_window_baseline_late"
            return "detail_window_baseline_unclassified"
        anchor = _vendor_id(cursor.anchor[1])
        if anchor is None:
            return "detail_window_baseline_unclassified"
        if anchor[2] < start:
            return "detail_window_baseline_history_evicted"
        return "detail_window_baseline_anchor_too_young"
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "detail_window_unavailable"


def _recent_print_transition(selected, *, symbol, start, end, decision_ms, on_windows=None):
    """Same local taker-window calculation before and after independent REST proof."""
    midpoint = start + RECENT_BOX_WINDOW_MS // 2
    windows = tuple(aggregate_taker_prints(
        tuple(TakerPrint(symbol, p.trade_id, p.timestamp_ms,
                         p.side, p.price, p.quantity)
              for p in selected if left <= p.timestamp_ms < right),
        symbol=symbol, start_ms=left, end_ms=right,
    ) for left, right in ((start, midpoint), (midpoint, end)))
    if any(w is None for w in windows):
        return None
    transition = compare_flow_windows(*windows, decision_ms=decision_ms)
    if on_windows is not None:
        on_windows(windows)
    return transition


def _native_acceleration_diagnostic(record, direction, windows, selected, transition,
                                    on_stage, *, crossing_probe=None):
    """Bounded descriptive counters, never a substitute acceleration predicate.

    Mask bits: 1=sign, 2=fraction growth, 4=notional growth, 8=price move.
    Each evaluated direction has one mask (or unknown); only failed masks
    are refined. The optional local fraction-only crossing is unattested.
    """
    if on_stage is None:
        return
    try:
        pattern = {
            "Triangle Compression": "triangle", "Falling Wedge": "falling_wedge",
            "Rising Wedge": "rising_wedge", "IKIGAI_BOX": "box",
            "L-shape": "l_shape", "MIRROR": "mirror",
        }.get(record.signal_snapshot.get("pattern"), "unknown")
        direction_label = {"LONG": "long", "SHORT": "short"}.get(direction, "unknown")
        prefix = f"accel_{pattern}_{direction_label}_"
        if len(windows) != 1 or direction_label == "unknown" or transition is None:
            on_stage(prefix + "unknown")
            return
        previous, current = windows[0]
        before, now = previous.delta_fraction, current.delta_fraction
        if before is None or now is None:
            on_stage(prefix + "unknown")
            return
        long = direction == "LONG"
        sign = now > 0 if long else now < 0
        growth = now > before if long else now < before
        notional = (current.buy_notional_usdt > previous.buy_notional_usdt if long
                    else current.sell_notional_usdt > previous.sell_notional_usdt)
        price = current.price_change_bps
        move = price > 0 if long else price < 0
        mask = (int(not sign) + 2 * int(not growth) + 4 * int(not notional)
                + 8 * int(not move))
        canonical = transition.buy_wave_accelerating if long else transition.sell_wave_accelerating
        if (mask == 0) != (canonical is True):
            on_stage(prefix + "unknown")
            return
        on_stage(prefix + f"mask_{mask}")
        if mask == 0:
            return
        if price == 0:
            on_stage(prefix + "flat_price")
            if sum(current.start_ms <= p.timestamp_ms < current.end_ms
                   for p in selected) == 1:
                on_stage(prefix + "single_print")
        if mask == 2:
            if before == now == (1 if long else -1):
                on_stage(prefix + "saturated_only")
            if crossing_probe is not None:
                # The shared helper is read-only. Its result has no receipt
                # authority and is deliberately never returned to the caller.
                on_stage(prefix + ("fraction_only_local_crossing_book"
                                   if crossing_probe() is not None
                                   else "fraction_only_local_crossing_unproven"))
    except Exception:
        # Diagnostic failure must not change the canonical gate or result.
        return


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
        transition = _recent_print_transition(selected, symbol=symbol, start=start,
                                              end=end, decision_ms=decision_ms)
        if transition is None:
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
            print_transition=transition,
            print_facts_sha256=digest, start_ms=start, end_ms=end,
            matched_prints=audit.matched_count,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None



def recent_box_window(record, snapshot, cursor, *, decision_ms, on_failure=None, on_detail=None):
    scope = _box_scope(record, decision_ms)
    if scope is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=scope.symbol, decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail,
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
    # Reuse the already corroborated source interval. A missing comparison
    # is not an entry veto and cannot change the established receipt digest.
    activity = None
    try:
        tape = tuple(TakerPrint(joined.symbol, p.trade_id, p.timestamp_ms,
                                p.side, p.price, p.quantity)
                     for p in snapshot["tape"]["prints"]
                     if joined.start_ms <= p.timestamp_ms < joined.end_ms)
        activity = measure_recent_print_activity(
            tape, symbol=joined.symbol, start_ms=joined.start_ms,
            end_ms=joined.end_ms, decision_ms=joined.available_at_ms,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        pass
    bid_growth = ask_growth = None
    try:
        _, states = cursor.window(start=joined.start_ms, end=joined.end_ms,
                                  decision=joined.available_at_ms)
        bid_growth = _measure_displayed_growth(states, side="bids")
        ask_growth = _measure_displayed_growth(states, side="asks")
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        pass
    return BoxRecentPrintJoin(
        BoxBoundAbsorption(joined.candidate_id, joined.state_revision,
                           joined.snapshot_sha256, joined.symbol, joined.generation,
                           joined.available_at_ms, joined.absorption),
        joined.print_transition, joined.print_facts_sha256,
        joined.start_ms, joined.end_ms, joined.matched_prints,
        relative_print_activity=activity,
        bid_depth_growth=bid_growth, ask_depth_growth=ask_growth,
    )


def _triangle_recent_symbol(record, direction, decision_ms):
    """Observation scope only; the Triangle adapter owns geometry validation.

    Before the candle-derived breakout, both directions can be evaluated from
    the same detached source. An already bound opposite direction is rejected.
    """
    try:
        from robot_state_machine import STATE_VERSION, TRIANGLE_PATTERN, TRIANGLE_PATTERNS, triangle_pattern_directions, triangle_flow_bounds
        snapshot, state = record.signal_snapshot, record.robot_state
        symbol = record.symbol.value
        phase = state["phase"]
        if (type(decision_ms) is not int or direction not in ("LONG", "SHORT")
                or record.status != "APPROVED"
                or record.trading_account_id.value != "paper"
                or snapshot["pattern"] not in TRIANGLE_PATTERNS
                or direction not in triangle_pattern_directions(snapshot["pattern"])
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
        if (snapshot["pattern"] != TRIANGLE_PATTERN
                and triangle_flow_bounds(record, decision_ms) is None):
            return None
        return symbol
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def triangle_recent_directions(record, *, decision_ms):
    """Eligible observation directions only, not a directional entry permit."""
    return tuple(direction for direction in ("LONG", "SHORT")
                 if _triangle_recent_symbol(record, direction, decision_ms) is not None)


def recent_triangle_window(record, snapshot, cursor, *, direction, decision_ms, on_failure=None, on_detail=None):
    """Select an exact short past interval without requiring an M1 close."""
    symbol = _triangle_recent_symbol(record, direction, decision_ms)
    if symbol is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=symbol, decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail,
    )


def _wedge_recent_scope(record, decision_ms):
    """Only unowned pre-breakout Wedges, with their original fixed direction."""
    from robot_state_machine import wedge_flow_bounds
    try:
        direction = {"Falling Wedge": "LONG", "Rising Wedge": "SHORT"}.get(
            record.signal_snapshot.get("pattern"))
        symbol = record.symbol.value
        digest = record.snapshot_sha256
        if (direction is None or record.robot_state.get("direction") != direction
                or not isinstance(symbol, str) or not symbol.isalnum()
                or not symbol.endswith("USDT")
                or not isinstance(record.candidate_id, str) or not record.candidate_id
                or type(record.state_revision) is not int or record.state_revision < 0
                or not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
                or wedge_flow_bounds(record, decision_ms) is None):
            return None
        return symbol, direction
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def wedge_recent_directions(record, *, decision_ms):
    scope = _wedge_recent_scope(record, decision_ms)
    return (scope[1],) if scope is not None else ()


def recent_wedge_window(record, snapshot, cursor, *, decision_ms, on_failure=None, on_detail=None):
    scope = _wedge_recent_scope(record, decision_ms)
    if scope is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=scope[0], decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail,
    )


def join_wedge_recent_prints(record, snapshot, cursor, recent_response, *,
                             window, decision_ms):
    """Reuse the native recent overlap and crossing proof, not candle breakout."""
    from robot_state_machine import wedge_flow_bounds
    scope = _wedge_recent_scope(record, decision_ms)
    if scope is None:
        return None
    joined = _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=scope[0],
        direction=scope[1], window=window, decision_ms=decision_ms,
    )
    if joined is None:
        return None
    return replace(joined, boundary_crossing=_observe_boundary_crossing(
        joined, snapshot, cursor, bounds_at_ms=lambda stamp: wedge_flow_bounds(record, stamp),
    ))


def _l_shape_recent_scope(record, decision_ms):
    return _fixed_direction_recent_scope(record, decision_ms, mirror=False)


def _mirror_recent_scope(record, decision_ms):
    return _fixed_direction_recent_scope(record, decision_ms, mirror=True)


def _fixed_direction_recent_scope(record, decision_ms, *, mirror):
    """Exact first-entry targeting provenance, never candle entry authority."""
    from robot_entry_flow_evidence import canonical_host_breakout_known_at_ms
    from robot_l_shape import PHASE_WAITING_RETEST, PHASE_RETEST_DETECTED, initialize_state
    try:
        frozen, state = record.signal_snapshot, record.robot_state
        symbol, digest = record.symbol.value, record.snapshot_sha256
        if (type(decision_ms) is not int
                or record.status != "APPROVED"
                or record.trading_account_id.value != "paper"
                or frozen.get("pattern") != ("MIRROR" if mirror else "L-shape")
                or frozen.get("symbol") != symbol
                or state.get("phase") != (PHASE_RETEST_DETECTED if mirror else PHASE_WAITING_RETEST)
                or state.get("execution") not in (None, {})
                or (mirror and state.get("mirror_first_retest_event_ms"))
                or (not mirror and state.get("retest_time_ms") is not None)
                or not isinstance(symbol, str) or not symbol.isalnum()
                or not symbol.endswith("USDT")
                or not isinstance(record.candidate_id, str) or not record.candidate_id
                or type(record.state_revision) is not int or record.state_revision < 0
                or not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int):
            return None
        known = canonical_host_breakout_known_at_ms(record)
        if known is None or not 0 < known <= record.approved_at_ms <= record.updated_at_ms <= decision_ms:
            return None
        if mirror:
            # MIRROR already has a closed Scanner confirmation. Preserve the
            # exact original target; it is not permission to submit an order.
            canonical, _ = initialize_state({
                "status": "APPROVED", "signal_snapshot": frozen,
            })
            if any(state.get(key) != value for key, value in canonical.items()):
                return None
            if canonical["retest_time_ms"] != known:
                return None
        return symbol, state["direction"]
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def l_shape_recent_directions(record, *, decision_ms):
    scope = _l_shape_recent_scope(record, decision_ms)
    return (scope[1],) if scope is not None else ()


def recent_l_shape_window(record, snapshot, cursor, *, decision_ms, on_failure=None, on_detail=None):
    scope = _l_shape_recent_scope(record, decision_ms)
    if scope is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=scope[0], decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail,
    )


def join_l_shape_recent_prints(record, snapshot, cursor, recent_response, *,
                               window, decision_ms):
    """Reuse exact recent L200/print overlap after the original Scanner setup.

    The known breakout is provenance only. No synthetic second breakout,
    retest candle, direction override or trading authority is introduced.
    """
    scope = _l_shape_recent_scope(record, decision_ms)
    if scope is None:
        return None
    return _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=scope[0],
        direction=scope[1], window=window, decision_ms=decision_ms,
    )


def mirror_recent_directions(record, *, decision_ms):
    scope = _mirror_recent_scope(record, decision_ms)
    return (scope[1],) if scope is not None else ()


def recent_mirror_window(record, snapshot, cursor, *, decision_ms, on_failure=None, on_detail=None):
    scope = _mirror_recent_scope(record, decision_ms)
    if scope is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(
        record, snapshot, cursor, symbol=scope[0], decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail,
    )


def join_mirror_recent_prints(record, snapshot, cursor, recent_response, *,
                              window, decision_ms):
    """Reuse the exact recent L200/print join for a confirmed MIRROR target."""
    scope = _mirror_recent_scope(record, decision_ms)
    if scope is None:
        return None
    return _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=scope[0],
        direction=scope[1], window=window, decision_ms=decision_ms,
    )


def _observe_boundary_crossing(joined, snapshot, cursor, *, bounds_at_ms):
    """Exact source crossing from an independently matched receipt."""
    return _boundary_crossing_facts(
        snapshot, cursor, direction=joined.absorption.direction,
        start=joined.start_ms, end=joined.end_ms, decision_ms=joined.available_at_ms,
        transition=joined.print_transition, bounds_at_ms=bounds_at_ms,
    )


def _boundary_crossing_facts(snapshot, cursor, *, direction, start, end,
                             decision_ms, transition, bounds_at_ms, on_failure=None):
    """Shared local crossing facts, without independently attested receipt authority."""
    def reject(reason):
        if on_failure is not None:
            on_failure(reason)
        return None

    try:
        if not callable(bounds_at_ms) or direction not in ("LONG", "SHORT"):
            return reject("boundary_trigger_input_unproven")

        # Keep the existing two-ray validation strict. Only an explicitly
        # typed, same-direction neckline can select the one-sided contract.
        long = direction == "LONG"
        one_sided = None

        def bounds(stamp):
            nonlocal one_sided
            value = bounds_at_ms(stamp)
            single = isinstance(value, OneSidedBoundary)
            if one_sided is not None and single != one_sided:
                raise ValueError("changed frozen boundary kind")
            one_sided = single
            if single:
                if (value.direction != direction or not isinstance(value.price, Fraction)
                        or value.price <= 0):
                    raise ValueError("unproven frozen neckline")
                return value
            lower, upper = value
            if (not isinstance(lower, Decimal) or not isinstance(upper, Decimal)
                    or not lower.is_finite() or not upper.is_finite()
                    or not 0 < lower < upper):
                raise ValueError("unproven frozen bounds")
            return lower, upper

        def trigger(value):
            if isinstance(value, OneSidedBoundary):
                return value.price
            return value[1] if long else value[0]
        side = "Buy" if long else "Sell"
        inside_at = first_outside = last_outside = None
        directional_count = 0
        for p in snapshot["tape"]["prints"]:
            if not start <= p.timestamp_ms < end:
                continue
            value = bounds(p.timestamp_ms)
            if isinstance(value, OneSidedBoundary):
                inside = p.price <= value.price if long else p.price >= value.price
            else:
                lower, upper = value
                inside = lower <= p.price <= upper
            if inside:
                # A return into the pattern invalidates the earlier crossing.
                inside_at = p.timestamp_ms
                first_outside = last_outside = None
                directional_count = 0
                continue
            boundary = trigger(value)
            if not (p.price > boundary if long else p.price < boundary):
                inside_at = first_outside = last_outside = None
                directional_count = 0
                continue
            if inside_at is None or inside_at >= p.timestamp_ms:
                continue
            if first_outside is None:
                if p.side != side:
                    # Do not infer the crossing from a later same-side trade.
                    inside_at = None
                    continue
                first_outside = p.timestamp_ms
            last_outside = p.timestamp_ms
            directional_count += int(p.side == side)

        if first_outside is None or last_outside is None:
            return reject("boundary_trigger_crossing_absent")
        _, states = cursor.window(start=start, end=end,
                                  decision=decision_ms)
        if not states:
            return reject("boundary_trigger_book_unproven")
        book = states[-1]
        # An outside print alone is not enough: a strictly later complete
        # two-sided book must also have cleared the same frozen boundary.
        if (book.event_ms <= last_outside
                or end - book.event_ms > 2000):
            return reject("boundary_trigger_book_unproven")
        bid, ask = book.bids[0][0], book.asks[0][0]
        book_boundary = trigger(bounds(book.event_ms))
        end_boundary = trigger(bounds(end))
        if not (bid > max(book_boundary, end_boundary) if long
                else ask < min(book_boundary, end_boundary)):
            return reject("boundary_trigger_book_unproven")
        return BoundaryCrossingObservation(
            inside_at, first_outside, last_outside, directional_count,
            book.event_ms, book.available_at_ms, end_boundary,
            bid, ask, transition.buy_wave_accelerating if long
            else transition.sell_wave_accelerating,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return reject("boundary_trigger_input_unproven")


def native_fixed_window_actionable(record, snapshot, *, window, decision_ms, on_acceleration=None):
    """Cheap necessary acceleration check for selected fixed-direction hosts.

    Use the original scope and taker transition. No proof of absorption,
    REST parity, price envelope or execution is implied. The canonical
    intent still checks all of them.
    """
    try:
        pattern = record.signal_snapshot.get("pattern")
        if pattern == "IKIGAI_BOX":
            box = _box_scope(record, decision_ms)
            scope = (box.symbol, box.direction) if box is not None else None
        elif pattern == "L-shape":
            scope = _l_shape_recent_scope(record, decision_ms)
        elif pattern == "MIRROR":
            scope = _mirror_recent_scope(record, decision_ms)
        else:
            return False
        if scope is None or window is None:
            return False
        symbol, direction = scope
        start, end = window
        selected = tuple(p for p in snapshot["tape"]["prints"] if start <= p.timestamp_ms < end)
        windows = []
        transition = _recent_print_transition(selected, symbol=symbol,
            start=start, end=end, decision_ms=decision_ms,
            on_windows=windows.append if on_acceleration is not None else None)
        _native_acceleration_diagnostic(record, direction, windows, selected, transition,
                                        on_acceleration)
        if transition is None:
            return False
        return (transition.buy_wave_accelerating if direction == "LONG"
                else transition.sell_wave_accelerating if direction == "SHORT" else False) is True
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return False


def native_boundary_window_actionable(record, snapshot, cursor, *, directions,
                                      window, decision_ms, bounds_at_ms, on_failure=None, on_acceleration=None):
    """Scheduling precheck ONLY: no certificate, no REST, no entry authorization.

    A boundary entry already requires both the local acceleration and
    crossing. Do not spend the shared REST pass on a window that cannot
    satisfy those same necessary conditions. Final join still requires
    independent exact overlap and all owner gates.

    On a rejected window report one fixed diagnostic label. For multiple
    directions prefer unproven inputs, then the deepest reached predicate.
    A successful direction suppresses all failure labels.
    """
    failures = []

    def reject(reason):
        if on_failure is not None:
            on_failure(reason)
        return False

    try:
        if window is None:
            return reject("boundary_trigger_input_unproven")
        start, end = window
        selected = tuple(p for p in snapshot["tape"]["prints"] if start <= p.timestamp_ms < end)
        windows = []
        transition = _recent_print_transition(selected, symbol=record.symbol.value,
            start=start, end=end, decision_ms=decision_ms,
            on_windows=windows.append if on_acceleration is not None else None)
        if transition is None:
            for direction in directions:
                _native_acceleration_diagnostic(record, direction, windows, selected, transition,
                                                on_acceleration)
            return reject("boundary_trigger_input_unproven")
        for direction in directions:
            accelerating = (transition.buy_wave_accelerating if direction == "LONG"
                            else transition.sell_wave_accelerating if direction == "SHORT" else False)
            _native_acceleration_diagnostic(
                record, direction, windows, selected, transition, on_acceleration,
                crossing_probe=lambda: _boundary_crossing_facts(
                    snapshot, cursor, direction=direction, start=start, end=end,
                    decision_ms=decision_ms, transition=transition, bounds_at_ms=bounds_at_ms))
            if accelerating is not True:
                failures.append("boundary_trigger_acceleration_absent")
                continue
            crossing = _boundary_crossing_facts(snapshot, cursor, direction=direction,
                start=start, end=end, decision_ms=decision_ms, transition=transition,
                bounds_at_ms=bounds_at_ms, on_failure=failures.append)
            if crossing is not None and crossing.wave_accelerating is True:
                return True
        for reason in ("boundary_trigger_input_unproven",
                       "boundary_trigger_book_unproven",
                       "boundary_trigger_crossing_absent",
                       "boundary_trigger_acceleration_absent"):
            if reason in failures:
                return reject(reason)
        return reject("boundary_trigger_input_unproven")
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return reject("boundary_trigger_input_unproven")


def head_shoulders_recent_scope(record, *, decision_ms):
    """Exact inert H&S source scope; not a runtime selection or entry permit."""
    from robot_state_machine import STATE_VERSION
    from terminal.application.robot_admission import candidate_snapshot_sha256

    try:
        frozen, state = record.signal_snapshot, record.robot_state
        symbol = record.symbol.value
        direction = {"Head and Shoulders": "SHORT",
                     "Inverse Head and Shoulders": "LONG"}.get(frozen.get("pattern"))
        if (type(decision_ms) is not int or direction is None
                or record.status != "APPROVED" or record.trading_account_id.value != "paper"
                or not isinstance(symbol, str) or not symbol.isalnum()
                or not symbol.endswith("USDT") or frozen.get("symbol") != symbol
                or not isinstance(record.candidate_id, str) or not record.candidate_id
                or type(record.state_revision) is not int or record.state_revision < 0
                or state.get("pattern") != frozen["pattern"]
                or state.get("state_version") != STATE_VERSION
                or state.get("phase") != "WAITING_BREAKOUT"
                or state.get("direction") is not None
                or state.get("execution") not in (None, {})
                or type(record.approved_at_ms) is not int
                or type(record.updated_at_ms) is not int
                or type(frozen.get("scanner_source_candle_time_ms")) is not int
                or not 0 < frozen["scanner_source_candle_time_ms"] + 300000
                       <= record.approved_at_ms <= record.updated_at_ms <= decision_ms
                or record.snapshot_sha256 != candidate_snapshot_sha256(frozen)):
            return None
        bounds = head_shoulders_boundary_query(frozen)
        if bounds is None:
            return None
        at_decision = bounds(decision_ms)
        if at_decision is None or at_decision.direction != direction:
            return None
        return symbol, direction, bounds
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def head_shoulders_recent_directions(record, *, decision_ms):
    scope = head_shoulders_recent_scope(record, decision_ms=decision_ms)
    return (scope[1],) if scope is not None else ()


def recent_head_shoulders_window(record, snapshot, cursor, *, decision_ms, on_failure=None, on_detail=None):
    scope = head_shoulders_recent_scope(record, decision_ms=decision_ms)
    if scope is None:
        if on_failure is not None:
            on_failure("window_scope_unproven")
        return None
    return _recent_pattern_window(record, snapshot, cursor, symbol=scope[0],
                                  decision_ms=decision_ms, on_failure=on_failure, on_detail=on_detail)


def join_head_shoulders_recent_prints(record, snapshot, cursor, recent_response, *,
                                      window, decision_ms):
    """Read-only exact candidate/neckline join; never an entry or expiry permit."""
    try:
        scope = head_shoulders_recent_scope(record, decision_ms=decision_ms)
        if scope is None:
            return None
        symbol, direction, bounds = scope
        joined = _join_pattern_recent_prints(
            record, snapshot, cursor, recent_response, symbol=symbol,
            direction=direction, window=window, decision_ms=decision_ms)
        if joined is None:
            return None
        crossing = _observe_boundary_crossing(joined, snapshot, cursor, bounds_at_ms=bounds)
        if crossing is None or crossing.wave_accelerating is not True:
            return None
        return replace(joined, boundary_crossing=crossing)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def join_triangle_recent_prints(record, snapshot, cursor, recent_response, *,
                                direction, window, decision_ms, bounds_at_ms=None):
    """Measure the same source as Box, without Box levels or entry predicates.

    An optional canonical geometry query adds observed print/book crossing
    facts to the SAME receipt. Missing geometry or crossing stays None.
    """
    symbol = _triangle_recent_symbol(record, direction, decision_ms)
    if symbol is None:
        return None
    joined = _join_pattern_recent_prints(
        record, snapshot, cursor, recent_response, symbol=symbol,
        direction=direction, window=window, decision_ms=decision_ms,
    )
    if joined is None or bounds_at_ms is None:
        return joined
    return replace(joined, boundary_crossing=_observe_boundary_crossing(
        joined, snapshot, cursor, bounds_at_ms=bounds_at_ms,
    ))
