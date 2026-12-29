"""Isolated MARKET and GTC LIMIT fill adapter for historical SIMULATION only.

Market fills use the following M1 OPEN after submission. Limit orders remain
pending until the next closed M1 proves *strict trade-through* (or the next
OPEN is already marketable). A trade-through is an explicit deterministic
OHLC fill assumption, NOT proof of venue queue priority or real execution.
An already-marketable next-M1 OPEN fills at that observed OPEN; a strict
intrabar trade-through fills at LIMIT. This is an OHLC assumption, not venue
queue evidence. Marketable OPEN uses taker fees; intrabar LIMIT uses maker fees.

The legacy single-order seam remains for Wedge.  The native Robot seam may
hold several already-owned GTC LIMITs for one symbol (Box P1..P4 and their
paired exits); it still makes no strategy, sizing or protection decision.
Full fills, one-way position, no leverage, partial fills or real trading
endpoints. Optional HISTORICAL_L2 mode reuses original archived books/trades
for conditional single-bracket matching; no live queue or fill proof.
Protected STOP/TAKE execute pessimistically on ambiguous closed M1 candles:
STOP takes precedence over TAKE and gap STOP executes at OPEN. When entry and
STOP hit in one bar, both receipts commit atomically. Intrabar TAKE on an
entry candle is deferred (its order relative to entry is unprovable).
Robot owns entry eligibility and price policy; exchange owns fill assumptions.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from decimal import Decimal

from research.historical_market_replay import Candle
from robot_entry_flow_evidence import TakerPrint
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.timeline import MINUTE_MS
from research.simulator_v2.virtual_account import VirtualAccount, VirtualFill, IDENTITY


@dataclass(frozen=True)
class MarketRequest:
    """Already-admitted instruction; this adapter makes no trading decision."""

    order_id: str
    side: str
    quantity: Decimal
    namespace: str = "SIMULATION"

    def __post_init__(self) -> None:
        if self.namespace != "SIMULATION":
            raise ValueError("only internal SIMULATION orders are permitted")
        if not isinstance(self.order_id, str) or not IDENTITY.fullmatch(self.order_id):
            raise ValueError("invalid virtual order identity")
        if self.side not in ("BUY", "SELL"):
            raise ValueError("invalid virtual side")
        if (
            not isinstance(self.quantity, Decimal)
            or not self.quantity.is_finite()
            or self.quantity <= 0
        ):
            raise ValueError("positive finite Decimal quantity required")


@dataclass(frozen=True)
class LimitRequest:
    """Already-admitted SIMULATION-only full-size GTC LIMIT, not Robot policy."""

    order_id: str
    side: str
    quantity: Decimal
    limit_price: Decimal
    namespace: str = "SIMULATION"

    def __post_init__(self) -> None:
        # Reuse MarketRequest identity, side, size and namespace validation.
        MarketRequest(self.order_id, self.side, self.quantity, self.namespace)
        if (not isinstance(self.limit_price, Decimal)
                or not self.limit_price.is_finite()
                or self.limit_price <= 0):
            raise ValueError("positive finite Decimal LIMIT price required")


@dataclass(frozen=True)
class ProtectedLimitRequest:
    """Explicit research-only STOP/TAKE bracket bound to one GTC entry.

    Robot controls the price calculations before constructing this request.
    No strategy or RR logic belongs in the virtual exchange.
    """
    entry: LimitRequest
    stop_price: Decimal
    take_price: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.entry, LimitRequest):
            raise TypeError("exact virtual LIMIT request required")
        for price in (self.stop_price, self.take_price):
            if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                raise ValueError("finite positive protective prices required")
        entry = self.entry.limit_price
        if self.entry.side == "BUY":
            valid = self.stop_price < entry < self.take_price
        else:
            valid = self.take_price < entry < self.stop_price
        if not valid:
            raise ValueError("STOP/TAKE must straddle entry on protective sides")


@dataclass(frozen=True)
class RobotLimitRequest:
    """One native Robot-owned GTC LIMIT projected into the virtual venue."""

    entry: LimitRequest
    reduce_only: bool

    def __post_init__(self) -> None:
        if not isinstance(self.entry, LimitRequest) or type(self.reduce_only) is not bool:
            raise TypeError("exact Robot LIMIT and reduce-only flag required")


@dataclass(frozen=True)
class RobotStopRequest:
    """Current native Robot STOP projection; quantity follows actual position."""

    order_id: str
    position_side: str
    stop_price: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not IDENTITY.fullmatch(self.order_id):
            raise ValueError("invalid virtual STOP identity")
        if self.position_side not in ("LONG", "SHORT"):
            raise ValueError("virtual STOP needs LONG or SHORT position side")
        if (not isinstance(self.stop_price, Decimal)
                or not self.stop_price.is_finite() or self.stop_price <= 0):
            raise ValueError("positive finite virtual STOP required")


@dataclass(frozen=True)
class OrderEvent:
    order_id: str
    kind: str  # SUBMITTED, AMENDED, CANCELLED, FILLED
    virtual_time_ms: int
    namespace: str = "SIMULATION"
    order_type: str = "MARKET"


@dataclass(frozen=True)
class HistoricalStopSettlement:
    receipt: VirtualFill
    entry_order_id: str
    trigger_at_ms: int
    worst_print: Decimal
    stop_price: Decimal
    book: BookState


@dataclass(frozen=True)
class HistoricalTakeSettlement:
    receipt: VirtualFill
    entry_order_id: str
    trigger_at_ms: int
    trigger_price: Decimal
    take_price: Decimal
    book: BookState


class VirtualExchange:
    """Single-run local exchange adapter, with no network or filesystem IO.

    Treat on_closed_minute() as the first step for each newly closed candle,
    then allow Robot to submit() using that candle's virtual close timestamp.
    A new order cannot fill on that same candle. A failed account append leaves
    the exchange's minute cursor and pending order unchanged, so the exact
    failed minute may be retried after the cause is fixed.
    """

    def __init__(
        self, *, account: VirtualAccount,
        taker_fee_rate: Decimal = Decimal("0.0006"),
        maker_fee_rate: Decimal = Decimal("0.0002"),
        execution_mode: str = "OHLC_M1",
    ) -> None:
        if execution_mode not in ("OHLC_M1", "HISTORICAL_L2"):
            raise ValueError("explicit OHLC_M1 or HISTORICAL_L2 required")
        if not isinstance(account, VirtualAccount):
            raise TypeError("a dedicated SIMULATION VirtualAccount is required")
        if (
            not isinstance(taker_fee_rate, Decimal)
            or not taker_fee_rate.is_finite()
            or taker_fee_rate < 0
            or taker_fee_rate >= 1
        ):
            raise ValueError("invalid virtual taker fee rate")
        if (not isinstance(maker_fee_rate, Decimal)
                or not maker_fee_rate.is_finite()
                or maker_fee_rate < 0 or maker_fee_rate >= 1):
            raise ValueError("invalid virtual maker fee rate")
        self.account = account
        self.taker_fee_rate = taker_fee_rate
        self.maker_fee_rate = maker_fee_rate
        self._last_close_ms: int | None = None
        self._pending: tuple[MarketRequest | LimitRequest, int] | None = None
        self._seen_order_ids: set[str] = set()
        self._events: list[OrderEvent] = []
        self._pending_protection: ProtectedLimitRequest | None = None
        self._active_protection: ProtectedLimitRequest | None = None
        self.execution_mode = execution_mode
        self._l2_book: BookState | None = None
        self._l2_event_at_ms: int | None = None
        self._l2_event_kind: str | None = None
        self._l2_underdepth_order_ids: set[str] = set()
        self._l2_pending_stop: tuple[int, Decimal] | None = None
        self._l2_pending_native_stop: tuple[int, Decimal] | None = None
        self._last_historical_stop_settlement: HistoricalStopSettlement | None = None
        self._last_historical_take_settlement: HistoricalTakeSettlement | None = None
        self._l2_deferred_stop_count = 0
        self._last_minute_fills: tuple[VirtualFill, ...] = ()
        self._last_minute_order_events: tuple[OrderEvent, ...] = ()
        self._robot_limits: dict[str, tuple[RobotLimitRequest, int]] = {}
        self._robot_markets: dict[str, tuple[MarketRequest, int]] = {}
        self._robot_stop: RobotStopRequest | None = None
        self._account_quote_protection = False
        self._account_quote_closes: dict[str, tuple[str, VirtualFill]] = {}
        # Execution depth remaining after native orders on the original book.
        self._native_l2_residual: tuple[BookState, dict[str, tuple]] | None = None
        self._historical_quote_entry = None
        self._historical_box_quote_order_id = None

    @property
    def account_quote_protection_enabled(self) -> bool:
        return self._account_quote_protection

    def enable_account_quote_protection(self) -> None:
        """Select external account-owner protection before any orders or fills."""
        if (self.execution_mode != "HISTORICAL_L2" or self._events
                or self.account.fills or self.pending is not None
                or self._robot_stop is not None or self._active_protection is not None):
            raise ValueError("quote protection mode must precede venue orders")
        self._account_quote_protection = True

    def execute_historical_box_paired_take(
        self, request: LimitRequest, *, created_at_ms: int, stop_price: Decimal, book: BookState,
    ) -> VirtualFill | None:
        """Match a ledger-attested EXIT-1 on the ordered account quote boundary.

        The durable limit remains the sole order owner; do not install a
        second venue scheduler or a market TAKE obligation.
        """
        from dataclasses import replace
        from terminal.domain.models import OrderSide, Price, Quantity, Symbol
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.paper.matching import match_limit_order

        plan = self._active_protection
        if (self.execution_mode != "HISTORICAL_L2" or not self._account_quote_protection
                or plan is None or plan.entry.order_id != self._historical_box_quote_order_id
                or not isinstance(request, LimitRequest) or request.order_id == plan.entry.order_id
                or request.quantity != plan.entry.quantity
                or request.side == plan.entry.side or request.limit_price != plan.take_price
                or not isinstance(stop_price, Decimal) or not stop_price.is_finite()
                or not (plan.stop_price <= stop_price < plan.take_price if request.side == "SELL"
                        else plan.take_price < stop_price <= plan.stop_price)
                or self.pending is not None or self._robot_stop is not None
                or self._l2_pending_stop is not None or self._l2_pending_native_stop is not None
                or book != self._l2_book or self._l2_event_kind != "BOOK"
                or self._l2_event_at_ms != book.available_at_ms
                or type(created_at_ms) is not int):
            raise ValueError("historical BOX paired TAKE ownership unproven")
        at = book.available_at_ms
        if at <= created_at_ms:
            return None
        position = self.account.snapshot(as_of_ms=at, mark_price=request.limit_price).position_quantity
        if position != (request.quantity if request.side == "SELL" else -request.quantity):
            raise ValueError("historical BOX paired TAKE exposure mismatch")
        if (book.best_bid[0] <= stop_price if request.side == "SELL"
                else book.best_ask[0] >= stop_price):
            return None  # STOP is owned by the account quote protection path.
        seen = getattr(self, "_historical_box_paired_take_cut", None)
        if seen is not None and seen[0] == request.order_id:
            if book == seen[1]:
                return None
            if (book.sequence <= seen[1].sequence or book.update_id <= seen[1].update_id
                    or at < seen[1].available_at_ms):
                raise ValueError("historical BOX paired TAKE quote regressed")
        elif request.order_id in self._seen_order_ids:
            raise ValueError("historical BOX paired TAKE identity already used")
        if self.account.fills and self.account.fills[-1].virtual_time_ms >= at:
            return None  # never reuse an entry execution millisecond
        normalized = NormalizedOrderBook(
            symbol=Symbol(book.symbol),
            bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in book.bids),
            asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in book.asks),
            health=BookHealth.READY, received_at_ms=at,
            available_depth=min(len(book.bids), len(book.asks)),
            source_sequence=book.sequence, source_update_id=book.update_id,
            source_event_at_ms=at, source_matching_engine_cts_ms=book.engine_at_ms,
        )
        match = match_limit_order(
            normalized, side=OrderSide[request.side], limit_price=Price(request.limit_price),
            remaining_quantity=Quantity(request.quantity),
        )
        if match is None:
            self._historical_box_paired_take_cut = (request.order_id, book)
            return None
        residual = {"BUY": book.asks, "SELL": book.bids}
        residual[request.side] = self._l2_remaining_levels(
            residual[request.side], tuple((f.price.value, f.quantity.value) for f in match.fills))
        digest = hashlib.sha256(
            f"{request.order_id}\\0{book.sequence}\\0{book.update_id}".encode()
        ).hexdigest()
        fill = self._l2_receipt(
            "box-take-" + digest, event_at_ms=at, side=request.side,
            quantity=match.filled_quantity.value, price=match.vwap.value,
            fee_rate=self.maker_fee_rate, suffix="",
        )
        remaining = match.remaining_quantity.value
        self.account.append(fill)
        self._active_protection = (
            replace(plan, entry=replace(plan.entry, quantity=remaining), stop_price=stop_price)
            if remaining else None
        )
        self._historical_box_paired_take_cut = (request.order_id, book)
        self._seen_order_ids.add(request.order_id)
        self._native_l2_residual = (book, residual)
        self._events.append(OrderEvent(
            request.order_id, "PAIRED_TAKE_PARTIAL" if remaining else "PAIRED_TAKE_FILLED",
            at, order_type="LIMIT",
        ))
        return fill

    def execute_account_protection_close(
        self, *, order_id: str, exec_id: str, side: str, quantity: Decimal,
        book: BookState,
    ) -> VirtualFill:
        """Synchronous full reduce-only MARKET, authorized by the account owner.

        Replay by immutable identity returns its original receipt, not another
        sweep. Native fills on the same book consume a shared residual-depth
        journal. Unreconciled orders remain blocked; this method never
        cancels them or assumes their ownership.
        """
        if not self._account_quote_protection:
            raise ValueError("external quote protection mode is not enabled")
        MarketRequest(order_id, side, quantity)
        if not isinstance(exec_id, str) or not IDENTITY.fullmatch(exec_id):
            raise ValueError("invalid protection execution identity")
        prior = self._account_quote_closes.get(order_id)
        if prior is not None:
            if (prior[0] != exec_id or prior[1].side != side
                    or prior[1].quantity != quantity):
                raise ValueError("protection execution identity conflict")
            return prior[1]
        if (order_id in self._seen_order_ids
                or any(identity == exec_id for identity, _ in self._account_quote_closes.values())):
            raise ValueError("protection execution identity already used")
        if (not isinstance(book, BookState) or book != self._l2_book
                or book.symbol != self.account.symbol
                or self._l2_event_kind != "BOOK" or self._l2_event_at_ms != book.available_at_ms
                or not book.bids or not book.asks
                or self.pending is not None or self._l2_pending_stop is not None
                or self._l2_pending_native_stop is not None
                or not self.account.fills
                or self.account.fills[-1].virtual_time_ms > book.available_at_ms):
            raise ValueError("current unused quote and reconciled orders required")
        same_book_fill = (
            self.account.fills[-1].virtual_time_ms == book.available_at_ms
        )
        if same_book_fill:
            # Same-book native receipts may have consumed the visible quote.
            # Only the exact committed residual is eligible for a full close.
            remaining_depth = self.native_l2_residual_for_book(book)
        else:
            remaining_depth = {
                "BUY": book.asks, "SELL": book.bids,
            }
        position = self.account.snapshot(
            as_of_ms=book.available_at_ms, mark_price=book.best_bid[0],
        ).position_quantity
        if not position or quantity != abs(position) or (
            side != ("SELL" if position > 0 else "BUY")
        ):
            raise ValueError("protection close must exactly reduce current exposure")
        plan = self._l2_sweep_plan(
            side=side, quantity=quantity, limit_price=None, allow_unfilled_stop=True,
            remaining_levels=remaining_depth[side],
        )
        if plan is None:
            raise ValueError("protection close has insufficient historical depth")
        residual = self._l2_remaining_levels(remaining_depth[side], plan[1])
        receipt = self._l2_receipt(
            "quote-" + hashlib.sha256(exec_id.encode()).hexdigest(),
            event_at_ms=book.available_at_ms, side=side, quantity=quantity,
            price=plan[0], fee_rate=self.taker_fee_rate, suffix="_fill",
        )
        # Both sides must reflect earlier native fills, not just this close.
        # Otherwise a later reader could observe already consumed liquidity.
        remaining_book = BookState(
            book.symbol, book.available_at_ms, book.engine_at_ms,
            book.update_id, book.sequence,
            residual if side == "SELL" else remaining_depth["SELL"],
            residual if side == "BUY" else remaining_depth["BUY"],
        ) if residual else None
        self.account.append(receipt)
        self._account_quote_closes[order_id] = (exec_id, receipt)
        self._seen_order_ids.add(order_id)
        self._active_protection = None
        self._robot_stop = None
        self._l2_book = remaining_book
        # A protection sweep consumes this book's execution authority. Never
        # expose its pre-close native residual as available to another owner.
        self._native_l2_residual = None
        self._events.append(OrderEvent(
            order_id, "PROTECTION_FILLED", book.available_at_ms, order_type="MARKET",
        ))
        return receipt

    @property
    def virtual_time_ms(self) -> int | None:
        return self._last_close_ms

    @property
    def pending(self) -> MarketRequest | LimitRequest | None:
        if self._pending is not None:
            return self._pending[0]
        if self._robot_markets:
            return next(iter(self._robot_markets.values()))[0]
        if self._robot_limits:
            return next(iter(self._robot_limits.values()))[0].entry
        return None

    @property
    def events(self) -> tuple[OrderEvent, ...]:
        return tuple(self._events)

    @property
    def active_protection(self) -> ProtectedLimitRequest | None:
        return self._active_protection

    @property
    def last_historical_stop_settlement(self) -> HistoricalStopSettlement | None:
        return self._last_historical_stop_settlement

    @property
    def last_historical_take_settlement(self) -> HistoricalTakeSettlement | None:
        return self._last_historical_take_settlement

    @property
    def l2_stop_pending(self) -> bool:
        return self._l2_pending_stop is not None or self._l2_pending_native_stop is not None

    @property
    def l2_unproven_entry_depth_count(self) -> int:
        return len(self._l2_underdepth_order_ids)

    @property
    def last_minute_fills(self) -> tuple[VirtualFill, ...]:
        return self._last_minute_fills

    @property
    def last_minute_order_events(self) -> tuple[OrderEvent, ...]:
        return self._last_minute_order_events

    @property
    def robot_limits(self) -> tuple[RobotLimitRequest, ...]:
        return tuple(item[0] for item in self._robot_limits.values())

    @property
    def robot_markets(self) -> tuple[MarketRequest, ...]:
        return tuple(item[0] for item in self._robot_markets.values())

    @property
    def robot_stop(self) -> RobotStopRequest | None:
        return self._robot_stop

    def submit_robot_market(
        self, request: MarketRequest, *, submitted_at_ms: int,
    ) -> None:
        """Queue a native Robot MARKET for the next historical M1 OPEN."""
        if self.execution_mode == "HISTORICAL_L2":
            self._register_historical_robot_market(request, submitted_at_ms=submitted_at_ms)
            return
        if self.execution_mode != "OHLC_M1":
            raise ValueError("native Robot MARKET requires OHLC_M1")
        if not isinstance(request, MarketRequest):
            raise TypeError("MarketRequest required")
        if (self._last_close_ms is None or submitted_at_ms != self._last_close_ms
                or self._pending is not None or self._active_protection is not None):
            raise ValueError("Robot MARKET requires latest committed native-Robot M1")
        if request.order_id in self._seen_order_ids:
            if request.order_id in self._robot_markets:
                return
            raise ValueError("native Robot MARKET identity already retired")
        self._seen_order_ids.add(request.order_id)
        self._robot_markets[request.order_id] = (request, submitted_at_ms)
        self._events.append(OrderEvent(
            request.order_id, "SUBMITTED", submitted_at_ms, order_type="MARKET",
        ))

    def _register_historical_robot_market(
        self, request: MarketRequest, *, submitted_at_ms: int,
    ) -> None:
        """Register one native Robot MARKET intent for a later L2 sweep fill.

        Multi-order native mode (Box catch-up grid beside resting LIMITs and
        an aggregate STOP) is supported: coexistence and non-flat exposure are
        allowed. Fill chronology stays strict: a MARKET fills only on a book
        strictly after submission, so no same-millisecond marker is needed.
        """
        if not isinstance(request, MarketRequest):
            raise TypeError("MarketRequest required")
        existing = self._robot_markets.get(request.order_id)
        if existing is not None:
            if existing[0] != request:
                raise ValueError("native Robot MARKET identity conflict")
            return
        if (type(submitted_at_ms) is not int
                or self._l2_event_at_ms is None
                or submitted_at_ms < self._l2_event_at_ms
                or (self._last_close_ms is not None
                    and submitted_at_ms < self._last_close_ms)
                or self._l2_book is None
                or not 0 <= submitted_at_ms - self._l2_book.available_at_ms <= 2000
                or self._pending is not None or self._active_protection is not None
                or self._l2_pending_stop is not None
                or self._l2_pending_native_stop is not None
                or request.order_id in self._seen_order_ids):
            raise ValueError("causal historical MARKET registration required")
        self._seen_order_ids.add(request.order_id)
        self._robot_markets[request.order_id] = (request, submitted_at_ms)
        self._events.append(OrderEvent(
            request.order_id, "SUBMITTED", submitted_at_ms, order_type="MARKET",
        ))

    def reconcile_cancelled_robot_market(
        self, request: MarketRequest, *, cancelled_at_ms: int, book: BookState,
    ) -> None:
        """Apply an owner-confirmed MARKET cancellation against an exact L2 cut.

        This is not a cancellation request or proof of exchange acknowledgement:
        the caller must already possess the durable cancellation confirmation.
        A matching order ID alone cannot retire a different pending intent.
        """
        pending = (
            self._robot_markets.get(request.order_id)
            if isinstance(request, MarketRequest) else None
        )
        if (self.execution_mode != "HISTORICAL_L2"
                or pending is None or pending[0] != request
                or not isinstance(book, BookState)
                or book != self._l2_book
                or book.symbol != self.account.symbol
                or type(cancelled_at_ms) is not int
                or self._l2_event_at_ms is None
                or self._l2_event_kind != "BOOK"
                or cancelled_at_ms != self._l2_event_at_ms
                or cancelled_at_ms != book.available_at_ms
                or cancelled_at_ms <= pending[1]):
            raise ValueError("native MARKET cancellation requires exact current L2 evidence")
        del self._robot_markets[request.order_id]
        self._events.append(OrderEvent(
            request.order_id, "CANCELLED", cancelled_at_ms, order_type="MARKET",
        ))

    def synchronize_robot_limits(
        self, requests: tuple[RobotLimitRequest, ...], *, synchronized_at_ms: int,
    ) -> None:
        """Mirror the native Robot's durable active-order projection.

        Orders absent from the new projection are cancelled; unchanged orders
        retain their original submission minute and therefore cannot be made
        artificially younger or older by repeated Robot reconciliation.
        """
        if self._pending is not None or self._active_protection is not None:
            raise ValueError("legacy and native Robot exchange modes cannot mix")
        if self.execution_mode == "HISTORICAL_L2":
            if (self._l2_event_at_ms is None
                    or type(synchronized_at_ms) is not int
                    or synchronized_at_ms < self._l2_event_at_ms
                    or not isinstance(requests, tuple)):
                raise ValueError(
                    "Robot LIMIT sync requires a delivered historical L2 cut")
        elif self.execution_mode == "OHLC_M1":
            if (self._last_close_ms is None
                    or synchronized_at_ms != self._last_close_ms
                    or not isinstance(requests, tuple)):
                raise ValueError("Robot LIMIT sync requires latest committed M1")
        else:
            raise ValueError("unsupported native Robot execution mode")
        incoming: dict[str, RobotLimitRequest] = {}
        for item in requests:
            if not isinstance(item, RobotLimitRequest):
                raise TypeError("RobotLimitRequest tuple required")
            if item.entry.order_id in incoming:
                raise ValueError("duplicate native Robot LIMIT identity")
            incoming[item.entry.order_id] = item
        for order_id, (prior, _submitted) in self._robot_limits.items():
            current = incoming.get(order_id)
            if current is not None and current != prior:
                raise ValueError("native Robot LIMIT changed without durable amendment")
        if any(order_id in self._seen_order_ids and order_id not in self._robot_limits
               for order_id in incoming):
            raise ValueError("native Robot order identity already retired")
        next_limits: dict[str, tuple[RobotLimitRequest, int]] = {}
        for order_id, item in incoming.items():
            if order_id in self._robot_limits:
                next_limits[order_id] = self._robot_limits[order_id]
            else:
                if order_id in self._seen_order_ids:
                    raise ValueError("native Robot order identity already retired")
                next_limits[order_id] = (item, synchronized_at_ms)
                self._seen_order_ids.add(order_id)
                self._events.append(OrderEvent(
                    order_id, "SUBMITTED", synchronized_at_ms, order_type="LIMIT",
                ))
        for order_id in self._robot_limits.keys() - next_limits.keys():
            self._events.append(OrderEvent(
                order_id, "CANCELLED", synchronized_at_ms, order_type="LIMIT",
            ))
        self._robot_limits = next_limits

    def synchronize_robot_stop(
        self, request: RobotStopRequest | None, *, synchronized_at_ms: int,
    ) -> None:
        # The account quote owner is the sole protective exit authority.
        # A second native STOP would create competing close obligations.
        if self._account_quote_protection and request is not None:
            raise ValueError("quote owner forbids a second native STOP owner")
        if self.execution_mode == "HISTORICAL_L2":
            if self._pending is not None or self._active_protection is not None:
                raise ValueError("legacy and native Robot exchange modes cannot mix")
            if (self._l2_event_at_ms is None
                    or not isinstance(synchronized_at_ms, int)
                    or synchronized_at_ms < self._l2_event_at_ms):
                raise ValueError(
                    "Robot STOP sync requires a delivered historical L2 cut")
            if request is None:
                if self._l2_pending_native_stop is not None or self._l2_pending_stop is not None:
                    raise ValueError("causal native STOP synchronization required")
                position = self.account.snapshot(
                    as_of_ms=synchronized_at_ms,
                    mark_price=self._l2_book.best_bid[0],
                ).position_quantity
                if position != 0:
                    raise ValueError("cannot remove STOP from open L2 exposure")
            elif not isinstance(request, RobotStopRequest):
                raise TypeError("RobotStopRequest or None required")
            self._robot_stop = request
            return
        if self.execution_mode != "OHLC_M1":
            raise ValueError("native Robot STOP sync requires OHLC_M1")
        if self._pending is not None or self._active_protection is not None:
            raise ValueError("legacy and native Robot exchange modes cannot mix")
        if self._last_close_ms is None or synchronized_at_ms != self._last_close_ms:
            raise ValueError("Robot STOP sync requires latest committed M1")
        self._robot_stop = request

    @staticmethod
    def _limit_resolution(request: LimitRequest, minute: Candle) -> tuple[Decimal, Decimal] | None:
        buy = request.side == "BUY"
        marketable = minute.open <= request.limit_price if buy else minute.open >= request.limit_price
        through = minute.low < request.limit_price if buy else minute.high > request.limit_price
        if not (marketable or through):
            return None
        return minute.open if marketable else request.limit_price, Decimal(1 if marketable else 0)

    def _match_native_robot(
        self, minute: Candle,
    ) -> tuple[list[VirtualFill], list[OrderEvent]]:
        receipts: list[VirtualFill] = []
        events: list[OrderEvent] = []
        snapshot = self.account.snapshot(
            as_of_ms=minute.start_ms, mark_price=minute.open,
        )
        position = snapshot.position_quantity
        stop = self._robot_stop
        if position and stop is not None:
            is_long = position > 0
            if (stop.position_side == "LONG") != is_long:
                raise ValueError("native Robot STOP side conflicts with virtual position")
            hit = minute.low <= stop.stop_price if is_long else minute.high >= stop.stop_price
            if hit:
                gap = minute.open <= stop.stop_price if is_long else minute.open >= stop.stop_price
                price = minute.open if gap else stop.stop_price
                receipts.append(VirtualFill(
                    self.account.simulation_run_id, self.account.symbol,
                    stop.order_id + "_fill", minute.end_ms,
                    "SELL" if is_long else "BUY", abs(position), price,
                    price * abs(position) * self.taker_fee_rate,
                ))
                events.append(OrderEvent(
                    stop.order_id, "STOP_FILLED", minute.end_ms, order_type="STOP",
                ))
                self._robot_stop = None
                self._robot_limits = {}
                self._robot_markets = {}
                return receipts, events

        if self._robot_markets:
            order_id, (request, submitted_at) = next(iter(self._robot_markets.items()))
            if submitted_at > minute.start_ms:
                raise ValueError("native Robot MARKET cannot fill before submission")
            receipts.append(VirtualFill(
                self.account.simulation_run_id, self.account.symbol,
                order_id + "_fill", minute.end_ms, request.side, request.quantity,
                minute.open, minute.open * request.quantity * self.taker_fee_rate,
            ))
            events.append(OrderEvent(
                order_id, "FILLED", minute.end_ms, order_type="MARKET",
            ))
            self._robot_markets.pop(order_id)
            # Closed OHLC cannot prove a chronology for several queued Robot
            # actions.  As with crossed grid LIMITs, commit only one fill per
            # M1 and leave the rest pending for a later historical OPEN.
            return receipts, events

        eligible_entries: list[tuple[str, RobotLimitRequest, Decimal, Decimal]] = []
        eligible_exits: list[tuple[str, RobotLimitRequest, Decimal, Decimal]] = []
        for order_id, (owned, submitted_at) in self._robot_limits.items():
            if submitted_at > minute.start_ms:
                raise ValueError("native Robot LIMIT cannot execute before submission")
            resolution = self._limit_resolution(owned.entry, minute)
            if resolution is None:
                continue
            price, marketable = resolution
            target = eligible_exits if owned.reduce_only else eligible_entries
            target.append((order_id, owned, price, marketable))

        # P1..P4 are adverse layers: a LONG buys high-to-low, a SHORT sells
        # low-to-high.  This is venue ordering only; prices came from Robot.
        eligible_entries.sort(
            key=lambda item: item[2], reverse=(eligible_entries[0][1].entry.side == "BUY")
            if eligible_entries else False,
        )
        # A closed OHLC bar proves that every crossed level was visited, but
        # not a venue fill chronology for several resting orders.  Commit at
        # most the first adverse grid layer per M1 and leave the rest GTC.
        # This is conservative, causal, and gives the native ownership journal
        # one strictly later closed-market event for every subsequent layer.
        selected = eligible_entries[:1]
        if not selected:
            # Never award a TAKE on a candle that also established/top-upped
            # exposure: OHLC cannot prove TAKE happened after that entry.
            eligible_exits.sort(key=lambda item: item[0])
            selected = eligible_exits[:1]
        projected = position
        for order_id, owned, price, marketable in selected:
            request = owned.entry
            quantity = request.quantity
            signed = quantity if request.side == "BUY" else -quantity
            if owned.reduce_only:
                if not projected or projected * signed >= 0:
                    raise ValueError("reduce-only Robot LIMIT cannot add exposure")
                quantity = min(quantity, abs(projected))
                signed = quantity if request.side == "BUY" else -quantity
            projected += signed
            fee_rate = self.taker_fee_rate if marketable else self.maker_fee_rate
            receipts.append(VirtualFill(
                self.account.simulation_run_id, self.account.symbol,
                order_id + "_fill", minute.end_ms, request.side, quantity, price,
                price * quantity * fee_rate,
            ))
            events.append(OrderEvent(
                order_id, "FILLED", minute.end_ms, order_type="LIMIT",
            ))
            self._robot_limits.pop(order_id, None)
            if owned.reduce_only and projected == 0:
                break
        return receipts, events

    def submit(self, request: MarketRequest, *, submitted_at_ms: int) -> None:
        if self.execution_mode != "OHLC_M1":
            raise ValueError("unprotected historical entry forbidden")
        if not isinstance(request, MarketRequest):
            raise TypeError("MarketRequest required")
        self._submit(request, submitted_at_ms=submitted_at_ms)

    def submit_limit(self, request: LimitRequest, *, submitted_at_ms: int) -> None:
        if self.execution_mode != "OHLC_M1":
            raise ValueError("unprotected historical entry forbidden")
        if not isinstance(request, LimitRequest):
            raise TypeError("LimitRequest required")
        self._submit(request, submitted_at_ms=submitted_at_ms)

    def submit_protected_limit(
        self, request: ProtectedLimitRequest, *, submitted_at_ms: int,
    ) -> None:
        """Bind STOP+TAKE to the GTC entry before the first possible fill."""
        if not isinstance(request, ProtectedLimitRequest):
            raise TypeError("ProtectedLimitRequest required")
        if self.execution_mode == "HISTORICAL_L2":
            self._submit_historical_protected_limit(request, submitted_at_ms=submitted_at_ms)
            return
        if self._last_close_ms is None:
            raise ValueError("a closed virtual M1 is required before protected entry")
        position = self.account.snapshot(
            as_of_ms=self._last_close_ms,
            mark_price=request.entry.limit_price,
        ).position_quantity
        if position != 0:
            raise ValueError("cannot submit protected entry while a virtual position is open")
        self._submit(request.entry, submitted_at_ms=submitted_at_ms)
        self._pending_protection = request

    def _submit(
        self, request: MarketRequest | LimitRequest, *, submitted_at_ms: int,
    ) -> None:
        if self._last_close_ms is None or submitted_at_ms != self._last_close_ms:
            raise ValueError("submit requires the latest fully closed M1 time")
        if self._pending is not None or self._active_protection is not None:
            raise ValueError("pending order or protected position already owns virtual symbol")
        if request.order_id in self._seen_order_ids:
            raise ValueError("virtual order ID already used")
        self._pending = (request, submitted_at_ms)
        self._seen_order_ids.add(request.order_id)
        kind = "LIMIT" if isinstance(request, LimitRequest) else "MARKET"
        self._events.append(OrderEvent(
            request.order_id, "SUBMITTED", submitted_at_ms, order_type=kind,
        ))

    def _submit_historical_protected_limit(
        self, request: ProtectedLimitRequest, *, submitted_at_ms: int,
    ) -> None:
        """Submit at a causal archive cut, never retroactively at M1 close."""
        if (type(submitted_at_ms) is not int or self._l2_event_at_ms is None
                or submitted_at_ms <= self._l2_event_at_ms
                or (self._last_close_ms is not None and submitted_at_ms < self._last_close_ms)
                or self._l2_book is None
                or not 0 < submitted_at_ms - self._l2_book.available_at_ms <= 2000
                or self.pending is not None or self._active_protection is not None
                or self._l2_pending_stop is not None
                or request.entry.order_id in self._seen_order_ids):
            raise ValueError("fresh, flat historical archive cut required")
        if self.account.snapshot(as_of_ms=submitted_at_ms,
                                 mark_price=request.entry.limit_price).position_quantity != 0:
            raise ValueError("historical protected entry requires flat account")
        self._pending = (request.entry, submitted_at_ms)
        self._pending_protection = request
        self._historical_box_quote_order_id = None
        self._seen_order_ids.add(request.entry.order_id)
        self._events.append(OrderEvent(request.entry.order_id, "SUBMITTED",
                                       submitted_at_ms, order_type="LIMIT"))
        self._l2_event_at_ms = submitted_at_ms
        self._l2_event_kind = "SUBMIT"

    def arm_historical_wedge_quote_entry(
        self, order_id: str, *, expires_at_ms: int, quote_eligible,
    ) -> None:
        self.arm_historical_quote_entry(
            order_id, expires_at_ms=expires_at_ms, quote_eligible=quote_eligible)

    def arm_historical_quote_entry(
        self, order_id: str, *, expires_at_ms: int, quote_eligible, retain_box_partial=False,
    ) -> None:
        """Arm one isolated quote-owner entry; external source/owner gate is mandatory.

        Public prints can carry source evidence but cannot settle this LIMIT.
        A subsequent eligible received book is matched by the PAPER matcher.
        """
        if (not self._account_quote_protection
                or self._historical_quote_entry is not None
                or self._active_protection is not None
                or self._pending_protection is None
                or self._l2_event_kind != "SUBMIT"
                or not callable(quote_eligible)):
            raise ValueError("isolated quote entry requires owner authorization")
        self.set_historical_entry_expiry(order_id, expires_at_ms=expires_at_ms)
        self._historical_quote_entry = (order_id, quote_eligible)
        if retain_box_partial:
            self._historical_box_quote_order_id = order_id

    def historical_quote_fill_id(self, order_id: str, book: BookState) -> str:
        """One bounded identity per original BOX quote; legacy Wedge stays unchanged."""
        if order_id == self._historical_box_quote_order_id:
            digest = hashlib.sha256(
                f"{order_id}\0{book.sequence}\0{book.update_id}".encode()
            ).hexdigest()
            return "box-fill-" + digest
        return order_id + "_fill"

    def _match_historical_quote_entry(self, book: BookState) -> VirtualFill | None:
        """Match one new original L2 quote with the existing PAPER matcher."""
        from dataclasses import replace
        from terminal.domain.models import OrderSide, Price, Quantity, Symbol
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.paper.matching import match_limit_order

        order_id, eligible = self._historical_quote_entry
        prior = self._active_protection
        box = order_id == self._historical_box_quote_order_id
        if (self._pending is None or self._pending_protection is None
                or (prior is not None and not box)
                or self._pending[0].order_id != order_id
                or self._historical_entry_expiry is None
                or self._historical_entry_expiry[0] != order_id
                or self._robot_limits or self._robot_markets or self._robot_stop is not None):
            raise ValueError("historical quote entry ownership unproven")
        entry, submitted = self._pending
        at = book.available_at_ms
        if prior is not None and (
            prior.entry.order_id != order_id or prior.entry.side != entry.side
            or prior.entry.limit_price != entry.limit_price
            or prior.stop_price != self._pending_protection.stop_price
            or prior.take_price != self._pending_protection.take_price
            or self.account.snapshot(as_of_ms=at, mark_price=entry.limit_price).position_quantity
                != (prior.entry.quantity if entry.side == "BUY" else -prior.entry.quantity)
        ):
            raise ValueError("historical BOX partial exposure mismatch")
        if box and self._l2_book is not None and (
            book.sequence <= self._l2_book.sequence or book.update_id <= self._l2_book.update_id
        ):
            if book == self._l2_book:
                return None  # preserve residual depth and never execute a repeated quote
            raise ValueError("historical BOX quote identity regressed")
        expires = self._historical_entry_expiry[1]
        if at > expires:
            raise ValueError("historical quote entry expiry must precede matching")
        match = None
        if at > submitted and eligible(book) is True:
            normalized = NormalizedOrderBook(
                symbol=Symbol(book.symbol),
                bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in book.bids),
                asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in book.asks),
                health=BookHealth.READY, received_at_ms=at,
                available_depth=min(len(book.bids), len(book.asks)),
                source_sequence=book.sequence, source_update_id=book.update_id,
                source_event_at_ms=at, source_matching_engine_cts_ms=book.engine_at_ms,
            )
            match = match_limit_order(
                normalized, side=OrderSide[entry.side], limit_price=Price(entry.limit_price),
                remaining_quantity=Quantity(entry.quantity))
        if match is None:
            self._l2_book = book
            self._l2_event_at_ms = at
            self._l2_event_kind = "BOOK"
            self._native_l2_residual = None
            return None
        price = match.vwap.value
        quantity = match.filled_quantity.value
        protection = self._pending_protection
        if entry.side == "BUY":
            valid = protection.stop_price < min(price, book.best_bid[0]) and (
                protection.take_price > max(price, book.best_bid[0]))
        else:
            valid = protection.take_price < min(price, book.best_ask[0]) and (
                protection.stop_price > max(price, book.best_ask[0]))
        if not valid:
            raise ValueError("historical quote entry protection does not straddle execution")
        residual = {"BUY": book.asks, "SELL": book.bids}
        residual[entry.side] = self._l2_remaining_levels(
            residual[entry.side], tuple((f.price.value, f.quantity.value) for f in match.fills))
        total_quantity = quantity + (prior.entry.quantity if prior is not None else Decimal(0))
        active = replace(protection, entry=replace(entry, quantity=total_quantity))
        partial = not match.fully_filled
        fill = self._l2_receipt(
            self.historical_quote_fill_id(order_id, book),
            event_at_ms=at, side=entry.side, quantity=quantity,
            price=price, fee_rate=self.taker_fee_rate, suffix="")
        self.account.append(fill)
        self._active_protection = active
        self._l2_book = book  # original quote remains the protection event
        self._l2_event_at_ms = at
        self._l2_event_kind = "BOOK"
        self._native_l2_residual = (book, residual)
        if partial:
            remainder = replace(entry, quantity=match.remaining_quantity.value)
            self._pending = (remainder, at)
            self._pending_protection = replace(protection, entry=remainder)
        else:
            self._pending = None
            self._pending_protection = None
            self._historical_entry_expiry = None
            self._historical_quote_entry = None
        self._events.append(OrderEvent(
            order_id, "PARTIALLY_FILLED" if partial else "FILLED", at, order_type="LIMIT"))
        return fill

    def match_historical_wedge_submission(
        self, order_id: str,
    ) -> tuple[VirtualFill, OrderEvent] | None:
        from dataclasses import replace

        if (self.execution_mode != "HISTORICAL_L2"
                or self._account_quote_protection
                or self._pending is None
                or self._pending_protection is None
                or self._active_protection is not None
                or self._l2_event_kind != "SUBMIT"
                or self._historical_quote_entry is not None
                or self._l2_book is None):
            raise ValueError("isolated historical Wedge submission required")
        entry, stamp = self._pending
        if entry.order_id != order_id or stamp != self._l2_event_at_ms:
            raise ValueError("Wedge submission identity mismatch")
        plan = self._l2_sweep_plan(
            side=entry.side, quantity=entry.quantity,
            limit_price=entry.limit_price,
            allow_unfilled_limit=True, allow_partial_limit=True,
        )
        if plan is None:
            return None
        price, consumed = plan
        quantity = sum(q for _, q in consumed)
        protection = self._pending_protection
        book = self._l2_book
        if entry.side == "BUY":
            valid = (protection.stop_price < min(price, book.best_bid[0])
                     and protection.take_price > max(price, book.best_bid[0]))
        else:
            valid = (protection.take_price < min(price, book.best_ask[0])
                     and protection.stop_price > max(price, book.best_ask[0]))
        if not valid:
            raise ValueError("historical Wedge protection does not straddle execution")
        levels = book.asks if entry.side == "BUY" else book.bids
        residual = self._l2_remaining_levels(levels, consumed)
        if not residual:
            raise ValueError("historical Wedge exhausts visible side")
        remaining_book = replace(
            book,
            asks=residual if entry.side == "BUY" else book.asks,
            bids=residual if entry.side == "SELL" else book.bids,
        )
        active = replace(protection, entry=replace(entry, quantity=quantity))
        partial = quantity < entry.quantity
        fill = self._l2_receipt(
            order_id, event_at_ms=stamp, side=entry.side,
            quantity=quantity, price=price,
            fee_rate=self.taker_fee_rate, suffix="_fill",
        )
        event = OrderEvent(
            order_id, "PARTIALLY_FILLED" if partial else "FILLED",
            stamp, order_type="LIMIT",
        )
        self.account.append(fill)
        self._active_protection = active
        self._l2_book = remaining_book
        if partial:
            remainder = replace(entry, quantity=entry.quantity - quantity)
            self._pending = (remainder, stamp)
            self._pending_protection = replace(protection, entry=remainder)
        else:
            self._pending = None
            self._pending_protection = None
        self._events.append(event)
        return fill, event

    def cancel_historical_wedge_remainder(
        self, order_id: str, *, cancelled_at_ms: int,
    ) -> None:
        if (self.execution_mode != "HISTORICAL_L2"
                or self._pending is None
                or self._pending_protection is None
                or self._active_protection is None
                or self._pending[0].order_id != order_id
                or self._active_protection.entry.order_id != order_id
                or self._l2_event_kind != ("BOOK" if self._historical_quote_entry is not None else "SUBMIT")
                or cancelled_at_ms != self._l2_event_at_ms
                or cancelled_at_ms != self._pending[1]
                or not self._events
                or self._events[-1].kind != "PARTIALLY_FILLED"
                or self._events[-1].order_id != order_id):
            raise ValueError("historical Wedge remainder identity or chronology unproven")
        self._retire_historical_entry(order_id, cancelled_at_ms=cancelled_at_ms)

    def reconcile_cancelled_historical_box_entry(
        self, remaining: LimitRequest, *, filled_quantity: Decimal, cancelled_at_ms: int,
        ttl_expired: bool = False,
    ) -> None:
        """Project an attested native cancellation at a quote or original TTL."""
        if (self.execution_mode != "HISTORICAL_L2"
                or not self.account_quote_protection_enabled
                or self._pending is None or self._pending[0] != remaining
                or remaining.order_id != self._historical_box_quote_order_id
                or self._historical_quote_entry is None
                or self._historical_quote_entry[0] != remaining.order_id
                or self._pending_protection is None
                or self._pending_protection.entry != remaining
                or self._active_protection is None
                or self._active_protection.entry.order_id != remaining.order_id
                or self._active_protection.entry.quantity != filled_quantity
                or filled_quantity <= 0
                or (not ttl_expired and (self._l2_event_kind != "BOOK"
                    or cancelled_at_ms != self._l2_event_at_ms))
                or (ttl_expired and (self._historical_entry_expiry is None
                    or self._historical_entry_expiry[0] != remaining.order_id
                    or cancelled_at_ms <= self._historical_entry_expiry[1]
                    or (self._l2_event_at_ms is not None
                        and cancelled_at_ms < self._l2_event_at_ms)))
                or cancelled_at_ms < self._pending[1]
                or self._robot_limits or self._robot_markets):
            raise ValueError("historical BOX cancellation identity or chronology unproven")
        self._retire_historical_entry(remaining.order_id, cancelled_at_ms=cancelled_at_ms)

    def _retire_historical_entry(self, order_id: str, *, cancelled_at_ms: int) -> None:
        self._pending = None
        self._pending_protection = None
        self._historical_quote_entry = None
        self._historical_entry_expiry = None
        self._events.append(OrderEvent(
            order_id, "CANCELLED", cancelled_at_ms, order_type="LIMIT",
        ))

    def amend_limit(
        self, request: LimitRequest, *, amended_at_ms: int,
    ) -> None:
        """Change only price of a currently pending GTC LIMIT, not ownership."""
        if not isinstance(request, LimitRequest):
            raise TypeError("LimitRequest required")
        if self._pending_protection is not None:
            raise ValueError("protected LIMIT reprice requires new native Robot risk proof")
        if (self._last_close_ms is None or amended_at_ms != self._last_close_ms
                or self._pending is None
                or not isinstance(self._pending[0], LimitRequest)):
            raise ValueError("only a pending LIMIT may be amended at a closed M1")
        old, submitted_at_ms = self._pending
        if ((request.order_id, request.side, request.quantity, request.namespace)
                != (old.order_id, old.side, old.quantity, old.namespace)):
            raise ValueError("LIMIT amendment must preserve identity, side and quantity")
        if request.limit_price == old.limit_price:
            return
        self._pending = (request, submitted_at_ms)
        self._events.append(OrderEvent(
            request.order_id, "AMENDED", amended_at_ms, order_type="LIMIT",
        ))

    def cancel_pending(self, order_id: str, *, cancelled_at_ms: int) -> None:
        if self.execution_mode == "HISTORICAL_L2":
            raise ValueError("historical cancellation requires a causal event-time contract")
        if (
            self._pending is None or self._pending[0].order_id != order_id
            or self._last_close_ms is None or cancelled_at_ms != self._last_close_ms
        ):
            raise ValueError("only the current pending virtual order may be cancelled")
        prior = self._pending[0]
        self._pending = None
        self._pending_protection = None
        self._events.append(OrderEvent(
            order_id, "CANCELLED", cancelled_at_ms,
            order_type="LIMIT" if isinstance(prior, LimitRequest) else "MARKET",
        ))

    @staticmethod
    def _protective_exit(
        request: ProtectedLimitRequest, minute: Candle, *, entry_candle: bool,
    ) -> tuple[str, Decimal] | None:
        """Pessimistic OHLC resolution with STOP priority, never false TAKE.

        A same-bar intrabar TAKE might have occurred before the LIMIT entry,
        so do NOT award it. STOP is considered hit even during entry candle.
        """
        is_long = request.entry.side == "BUY"
        stop_gap = (
            minute.open <= request.stop_price if is_long
            else minute.open >= request.stop_price
        )
        stop_hit = (
            minute.low <= request.stop_price if is_long
            else minute.high >= request.stop_price
        )
        if stop_hit:
            return "STOP", minute.open if stop_gap else request.stop_price
        if entry_candle:
            return None
        take_hit = (
            minute.high >= request.take_price if is_long
            else minute.low <= request.take_price
        )
        if take_hit:
            return "TAKE", request.take_price
        return None

    def _exit_fill(
        self, request: ProtectedLimitRequest, minute: Candle,
        reason: str, price: Decimal,
    ) -> VirtualFill:
        return VirtualFill(
            simulation_run_id=self.account.simulation_run_id,
            symbol=self.account.symbol,
            fill_id=request.entry.order_id + "_" + reason.lower() + "_fill",
            virtual_time_ms=minute.end_ms,
            side="SELL" if request.entry.side == "BUY" else "BUY",
            quantity=request.entry.quantity,
            price=price,
            fee=price * request.entry.quantity * self.taker_fee_rate,
        )

    def _historical_wedge_submission_inert(
        self, stamp: int, trades: tuple[TakerPrint, ...],
    ) -> bool:
        if (self._l2_event_at_ms != stamp
                or self._l2_event_kind != "SUBMIT"
                or self._active_protection is None
                or self._pending is not None
                or self._pending_protection is not None
                or self._l2_pending_stop is not None
                or self._l2_pending_native_stop is not None
                or self._robot_limits or self._robot_markets
                or self._robot_stop is not None):
            return False
        plan = self._active_protection
        order_id = plan.entry.order_id
        fills = self.account.fills
        if not fills:
            return False
        fill = fills[-1]
        if (fill.fill_id != order_id + "_fill"
                or fill.virtual_time_ms != stamp
                or fill.quantity != plan.entry.quantity
                or fill.side != plan.entry.side):
            return False
        long = plan.entry.side == "BUY"
        return not any(
            (t.price <= plan.stop_price if long
             else t.price >= plan.stop_price)
            or ((t.side == "Buy" and t.price > plan.take_price)
                if long else
                (t.side == "Sell" and t.price < plan.take_price))
            for t in trades
        )

    def _require_l2_event(
        self, at_ms: int, *, kind: str,
        submission_trades: tuple[TakerPrint, ...] | None = None,
    ) -> None:
        if self.execution_mode != "HISTORICAL_L2":
            raise ValueError("historical L2 events require explicit HISTORICAL_L2 mode")
        if type(at_ms) is not int or at_ms < 0:
            raise ValueError("invalid historical event time")
        if self._last_close_ms is not None and at_ms < self._last_close_ms:
            raise ValueError("historical event precedes committed virtual M1")
        if self._l2_event_at_ms is not None and at_ms < self._l2_event_at_ms:
            raise ValueError("historical market event time reversed")
        if self._l2_event_at_ms == at_ms and self._l2_event_kind == "SUBMIT":
            if (self._pending is not None
                    and isinstance(self._pending[0], LimitRequest)
                    and self._pending[1] == at_ms
                    and self._pending_protection is not None
                    and self._active_protection is None
                    and self._l2_pending_stop is None
                    and self._l2_pending_native_stop is None
                    and not self._robot_limits
                    and not self._robot_markets
                    and self._robot_stop is None
                    and self.account.snapshot(
                        as_of_ms=at_ms,
                        mark_price=self._pending[0].limit_price,
                    ).position_quantity == 0):
                return
            if (submission_trades is not None
                    and self._historical_wedge_submission_inert(
                        at_ms, submission_trades)):
                return
            raise ValueError("market event at submission millisecond is unproven")
        if (self._l2_event_at_ms == at_ms and self._l2_event_kind != kind):
            raise ValueError("cross-channel trade/book order ambiguous at same millisecond")
        if (kind == "TRADE" and self._l2_event_at_ms == at_ms):
            raise ValueError("same-millisecond taker print order is unproven")

    def on_historical_same_ms_inert_bucket(
        self, *, books: tuple[BookState, ...], trades: tuple[TakerPrint, ...],
    ) -> None:
        """Commit mixed timestamps only when execution is order-independent.

        Trade and book archives do not establish an exchange-level order for
        equal millisecond timestamps. A non-triggering trade needs no virtual
        execution action; it still reaches the Scanner through the original
        pinned taker tape at the M1 close. Never skip a potential fill.
        """
        if (not isinstance(books, tuple) or not isinstance(trades, tuple)
                or not books or not trades or len(books) > 2000
                or len(trades) > 2000):
            raise ValueError("bounded mixed L2/taker group required")
        stamp = books[0].available_at_ms
        if (any(not isinstance(book, BookState)
                or book.available_at_ms != stamp or book.symbol != self.account.symbol
                for book in books)
                or any(not isinstance(trade, TakerPrint)
                       or trade.event_ms != stamp or trade.symbol != self.account.symbol
                       for trade in trades)
                or len({trade.trade_id for trade in trades}) != len(trades)):
            raise ValueError("invalid original mixed-millisecond L2/taker events")
        self._require_l2_event(stamp, kind="BOOK")
        if self._account_quote_protection:
            # The external quote owner is the only STOP/TAKE authority.
            # Native public-print execution is disabled in this mode. With
            # no legacy resting entry or deferred print-triggered STOP, a
            # single book can therefore execute exactly as if delivered
            # alone, even when it fills a native order. The caller must
            # reconcile its receipts and deliver the original owner quote.
            if (len(books) != 1 or self._l2_pending_stop is not None
                    or self._l2_pending_native_stop is not None):
                raise ValueError("quote protection requires per-book owner delivery")
            if self._pending is None or self._historical_quote_entry is not None:
                self.on_historical_book(books[0])
                return
            # Legacy resting LIMITs can still trade through; retain the
            # existing conservative mixed-bucket preflight for those orders.
            if (self._active_protection is not None or self._robot_limits
                    or self._robot_markets or self._robot_stop is not None):
                raise ValueError("mixed quote-owner entry authority is unproven")
        if self._l2_pending_stop is not None:
            raise ValueError(f"same-ms L2/taker deferred STOP chronology unproven at {stamp}")
        native = (self._robot_limits or self._robot_markets
                  or self._robot_stop is not None
                  or self._l2_pending_native_stop is not None)
        if native:
            # Book stream order at one millisecond is proven (consecutive
            # update IDs); print order is not. Prints therefore never fill
            # native orders here; they only trigger/hold the aggregate STOP.
            fills_before = len(self.account.fills)
            if self._l2_pending_native_stop is not None:
                self._settle_native_stop(books[0])
            if self._l2_pending_native_stop is None:
                for book in books:
                    self._commit_native_l2_book(book)
                fills_happened = len(self.account.fills) > fills_before
                triggered = [
                    trade for trade in trades
                    if self._native_stop_triggered_by(trade)
                ]
                if triggered:
                    if fills_happened:
                        raise ValueError(
                            f"same-ms native fill/STOP chronology unproven at {stamp}")
                    worst = (
                        min(triggered, key=lambda t: t.price)
                        if self._robot_stop.position_side == "LONG"
                        else max(triggered, key=lambda t: t.price)
                    )
                    self._l2_pending_native_stop = (stamp, worst.price)
                    self._events.append(OrderEvent(
                        self._robot_stop.order_id, "STOP_TRIGGER_DEFERRED",
                        stamp, order_type="STOP",
                    ))
            else:
                worst = (
                    min(trades, key=lambda t: t.price)
                    if self._robot_stop.position_side == "LONG"
                    else max(trades, key=lambda t: t.price)
                )
                self._hold_native_stop_print(worst)
            self._l2_book = books[-1]
            self._l2_event_at_ms = stamp
            self._l2_event_kind = "BOOK"
            return
        exposure = self.account.snapshot(
            as_of_ms=stamp, mark_price=trades[0].price,
        ).position_quantity
        if exposure and self._active_protection is None:
            raise ValueError(f"same-ms L2/taker unprotected exposure at {stamp}")
        if self._active_protection is not None:
            plan = self._active_protection
            long = plan.entry.side == "BUY"
            stop_price = plan.stop_price
            if any(
                (t.price <= stop_price if long else t.price >= stop_price)
                or ((t.side == "Buy" and t.price > plan.take_price) if long
                    else (t.side == "Sell" and t.price < plan.take_price))
                for t in trades
            ):
                raise ValueError(f"same-ms L2/taker protected exit chronology unproven at {stamp}")
        if self._pending is not None:
            request, submitted = self._pending
            if not isinstance(request, LimitRequest):
                raise ValueError("historical L2 requires protected LIMIT")
            if stamp > submitted:
                if any(
                    (book.best_ask[0] <= request.limit_price if request.side == "BUY"
                     else book.best_bid[0] >= request.limit_price)
                    for book in books
                ):
                    raise ValueError(f"same-ms L2/taker marketable entry chronology unproven at {stamp}")
                if any(
                    ((t.side == "Sell" and t.price < request.limit_price)
                     if request.side == "BUY"
                     else (t.side == "Buy" and t.price > request.limit_price))
                    for t in trades
                ):
                    raise ValueError(f"same-ms L2/taker passive entry chronology unproven at {stamp}")
        # Both possible channel orders leave the virtual account unchanged.
        # Apply only original book deltas; the same trades are independently
        # observed by the Scanner at the committed M1 close, not discarded.
        for book in books:
            if self.on_historical_book(book) is not None:
                raise ValueError("inert mixed-millisecond preflight invariant broken")

    def _l2_hold_triggered_stop(self, trade: TakerPrint) -> None:
        """Preserve the original first trigger and worst subsequent print."""
        if self._l2_pending_stop is None or self._active_protection is None:
            raise ValueError("no triggered historical STOP to hold")
        start, worst = self._l2_pending_stop
        is_long = self._active_protection.entry.side == "BUY"
        self._l2_pending_stop = (
            start, min(worst, trade.price) if is_long else max(worst, trade.price),
        )
        self._l2_event_at_ms = trade.event_ms
        self._l2_event_kind = "TRADE"

    def _l2_settle_triggered_stop(self, book: BookState) -> VirtualFill | None:
        """One post-trigger book may settle STOP, never using a future candle.

        Only a causally later quote consistent with the worst recorded
        trade can settle; elapsed time alone does not expire STOP. Otherwise keep
        waiting or fail closed. Settlement is conditional simulated execution.
        """
        if self._l2_pending_stop is None or self._active_protection is None:
            raise ValueError("no historical STOP settlement pending")
        trigger_ms, worst_print = self._l2_pending_stop
        elapsed = book.available_at_ms - trigger_ms
        if elapsed <= 0:
            raise ValueError("deferred L2 STOP requires a post-trigger book")
        plan = self._active_protection
        is_long = plan.entry.side == "BUY"
        if ((is_long and book.best_bid[0] > worst_print)
                or (not is_long and book.best_ask[0] < worst_print)):
            return None
        prior = self._l2_book
        self._l2_book = book
        try:
            price = self._l2_sweep(
                side="SELL" if is_long else "BUY",
                quantity=plan.entry.quantity, limit_price=None,
                allow_unfilled_stop=True,
            )
        finally:
            self._l2_book = prior
        if price is None:
            return None
        receipt = self._l2_receipt(
            plan.entry.order_id, event_at_ms=book.available_at_ms,
            side="SELL" if is_long else "BUY",
            quantity=plan.entry.quantity,
            price=price, fee_rate=self.taker_fee_rate,
            suffix="_stop_fill",
        )
        evidence = HistoricalStopSettlement(
            receipt, plan.entry.order_id, trigger_ms, worst_print,
            plan.stop_price, book,
        )
        self.account.append(receipt)
        self._last_historical_stop_settlement = evidence
        self._active_protection = None
        self._l2_pending_stop = None
        self._events.append(OrderEvent(
            plan.entry.order_id, "STOP_FILLED",
            book.available_at_ms, order_type="STOP",
        ))
        return receipt

    def _l2_sweep(
        self, *, side: str, quantity: Decimal, limit_price: Decimal | None,
        allow_unfilled_limit: bool = False,
        allow_unfilled_stop: bool = False,
    ) -> Decimal | None:
        plan = self._l2_sweep_plan(
            side=side, quantity=quantity, limit_price=limit_price,
            allow_unfilled_limit=allow_unfilled_limit,
            allow_unfilled_stop=allow_unfilled_stop,
        )
        return None if plan is None else plan[0]

    def native_l2_residual_for_book(
        self, book: BookState,
    ) -> dict[str, tuple[tuple[Decimal, Decimal], ...]]:
        """Read-only remaining execution depth for the exact committed book.

        This does not authorize another fill: the quote owner must separately
        reconcile native receipts, pending orders, and protection obligations.
        """
        evidence = self._native_l2_residual
        if (not isinstance(book, BookState) or evidence is None
                or book != evidence[0] or book != self._l2_book
                or self._l2_event_kind != "BOOK"
                or self._l2_event_at_ms != book.available_at_ms):
            raise ValueError("native residual depth is not current book evidence")
        return {
            "BUY": tuple(evidence[1]["BUY"]),
            "SELL": tuple(evidence[1]["SELL"]),
        }

    def preview_native_residual_protection(
        self, *, book: BookState, side: str, quantity: Decimal,
    ) -> Decimal | None:
        """Price a full protection sweep on *remaining* native depth only.

        Read-only evidence, not execution authority. No partial STOP/TAKE,
        mutation, or fallback to the original quote on exhausted depth.
        """
        MarketRequest("native-residual-preview", side, quantity)
        depth = self.native_l2_residual_for_book(book)
        position = self.account.snapshot(
            as_of_ms=book.available_at_ms, mark_price=book.best_bid[0],
        ).position_quantity
        if not position or quantity != abs(position) or (
            side != ("SELL" if position > 0 else "BUY")
        ):
            raise ValueError("residual protection must exactly reduce exposure")
        # Reuse the same full-size-only sweep model as native execution.
        # This is a preview only: no depth is consumed or order submitted.
        plan = self._l2_sweep_plan(
            side=side, quantity=quantity, limit_price=None,
            allow_unfilled_stop=True, remaining_levels=depth[side],
        )
        return None if plan is None else plan[0]

    @staticmethod
    def _l2_remaining_levels(
        levels: tuple[tuple[Decimal, Decimal], ...],
        consumed: tuple[tuple[Decimal, Decimal], ...],
    ) -> tuple[tuple[Decimal, Decimal], ...]:
        """Compute residual depth before committing any execution state."""
        remaining = dict(levels)
        for price, quantity in consumed:
            if (price not in remaining or not quantity.is_finite()
                    or quantity <= 0 or quantity > remaining[price]):
                raise ValueError("historical L2 consumption exceeds available depth")
            remaining[price] -= quantity
        return tuple((price, remaining[price]) for price, _ in levels
                     if remaining[price] > 0)

    def _l2_sweep_plan(
        self, *, side: str, quantity: Decimal, limit_price: Decimal | None,
        allow_unfilled_limit: bool = False,
        allow_partial_limit: bool = False,
        allow_unfilled_stop: bool = False,
        remaining_levels: tuple[tuple[Decimal, Decimal], ...] | None = None,
    ) -> tuple[Decimal, tuple[tuple[Decimal, Decimal], ...]] | None:
        """Full-size-only research model; market STOP remains strictly fail-closed.

        A GTC LIMIT may partially fill in reality. If available depth within
        its price cannot prove a *full* fill, this virtual model leaves it
        pending and records uncertainty; it must never invent a partial fill.
        """
        book = self._l2_book
        if book is None:
            raise ValueError("no historical L2 snapshot for virtual execution")
        levels = (
            remaining_levels if remaining_levels is not None
            else book.asks if side == "BUY" else book.bids
        )
        remaining = quantity
        cost = Decimal(0)
        consumed: list[tuple[Decimal, Decimal]] = []
        for price, available in levels:
            if (limit_price is not None and
                    ((side == "BUY" and price > limit_price)
                     or (side == "SELL" and price < limit_price))):
                break
            used = min(remaining, available)
            if used > 0:
                consumed.append((price, used))
            cost += used * price
            remaining -= used
            if remaining == 0:
                return cost / quantity, tuple(consumed)
        if allow_partial_limit and limit_price is not None and consumed:
            filled = sum(q for _, q in consumed)
            return sum(p * q for p, q in consumed) / filled, tuple(consumed)
        if limit_price is not None and (
            (side == "BUY" and book.best_ask[0] > limit_price)
            or (side == "SELL" and book.best_bid[0] < limit_price)
        ):
            return None
        if allow_unfilled_stop or (allow_unfilled_limit and limit_price is not None):
            return None
        raise ValueError("historical L2 does not prove sufficient executable depth")

    def _plan_native_l2_book(self, book: BookState):
        """Plan executable native orders against one original book delta.

        Shared-liquidity journal (HftBacktest-style residual depth): every
        planned order sweeps the same residual side depth, so several MARKET
        and marketable LIMIT instructions cannot reuse one visible level.
        """
        position = self.account.snapshot(
            as_of_ms=book.available_at_ms, mark_price=book.best_bid[0],
        ).position_quantity
        if self._l2_pending_native_stop is not None:
            raise ValueError("native L2 protection must be resolved first")
        depth = {"BUY": book.asks, "SELL": book.bids}
        orders = [
            (request, submitted, False, None)
            for request, submitted in self._robot_markets.values()
        ]
        orders.extend(
            (owned.entry, submitted, owned.reduce_only, owned.entry.limit_price)
            for owned, submitted in self._robot_limits.values()
        )
        planned = []
        previous = self._l2_book
        self._l2_book = book
        try:
            for request, submitted, reduce_only, limit in orders:
                if book.available_at_ms <= submitted:
                    continue
                quantity = request.quantity
                sign = 1 if request.side == "BUY" else -1
                if reduce_only:
                    # A TAKE is registered only when it closes the whole open
                    # position; a partial TAKE is never invented.
                    if not position or position * sign >= 0:
                        continue
                    if quantity != abs(position):
                        continue
                elif position * sign < 0:
                    raise ValueError("native L2 entry cannot reverse exposure")
                # A MARKET whose full size was visible in the original book
                # but consumed by earlier orders cannot reuse that depth.
                # Preserve the existing fail-closed error when even the
                # original book never proved executable depth.
                if (limit is None
                        and sum((q for _, q in depth[request.side]), Decimal(0)) < quantity
                        and sum((q for _, q in (
                            book.asks if request.side == "BUY" else book.bids
                        )), Decimal(0)) >= quantity):
                    continue
                plan = self._l2_sweep_plan(
                    side=request.side, quantity=quantity,
                    limit_price=limit, allow_unfilled_limit=limit is not None,
                    remaining_levels=depth[request.side],
                )
                if plan is None:
                    continue
                depth[request.side] = self._l2_remaining_levels(
                    depth[request.side], plan[1],
                )
                # A resting LIMIT executes at its limit price (maker); only a
                # MARKET settles at the proven sweep VWAP (taker).
                fill_price = plan[0] if limit is None else request.limit_price
                planned.append((request, submitted, reduce_only, fill_price))
                position += sign * quantity
        finally:
            self._l2_book = previous
        return tuple(planned), depth

    def _commit_native_l2_book(self, book: BookState) -> VirtualFill | None:
        """Commit planned native fills and publish the new book state.

        Every fill is an original-receipt candidate: FILLED for entries,
        TAKE_FILLED with settlement evidence for a full-position exit. The
        caller owns causal ordering and settlement of the aggregate STOP.
        """
        planned, residual_depth = self._plan_native_l2_book(book)
        receipt = None
        prepared = []
        for request, _submitted, reduce_only, fill_price in planned:
            is_market = request.order_id in self._robot_markets
            fee_rate = self.taker_fee_rate if is_market else self.maker_fee_rate
            if reduce_only:
                suffix, kind, order_type = "_take_fill", "TAKE_FILLED", "LIMIT"
            else:
                suffix, kind, order_type = "_fill", "FILLED", (
                    "MARKET" if is_market else "LIMIT")
            fill = self._l2_receipt(
                request.order_id, event_at_ms=book.available_at_ms,
                side=request.side, quantity=request.quantity, price=fill_price,
                fee_rate=fee_rate, suffix=suffix,
            )
            prepared.append((request, reduce_only, is_market, kind, order_type, fill))
        if prepared:
            self.account.append_many(tuple(item[-1] for item in prepared))
        for request, reduce_only, is_market, kind, order_type, fill in prepared:
            self._events.append(OrderEvent(
                request.order_id, kind, book.available_at_ms,
                order_type=order_type,
            ))
            if reduce_only:
                self._last_historical_take_settlement = HistoricalTakeSettlement(
                    fill, request.order_id, book.available_at_ms,
                    book.best_bid[0] if request.side == "SELL" else book.best_ask[0],
                    request.limit_price, book,
                )
                del self._robot_limits[request.order_id]
            elif is_market:
                del self._robot_markets[request.order_id]
            else:
                del self._robot_limits[request.order_id]
            receipt = fill
        self._l2_book = book
        self._l2_event_at_ms = book.available_at_ms
        self._l2_event_kind = "BOOK"
        # Record execution evidence separately from the original trigger quote.
        # Do not expose it to protection execution until ordered receipt delivery
        # and cancellation ownership are established.
        self._native_l2_residual = (book, residual_depth)
        return receipt

    def _hold_native_stop_print(self, trade) -> None:
        """Preserve the original first trigger and worst subsequent print."""
        if self._l2_pending_native_stop is None or self._robot_stop is None:
            raise ValueError("no triggered native STOP to hold")
        start, worst = self._l2_pending_native_stop
        is_long = self._robot_stop.position_side == "LONG"
        self._l2_pending_native_stop = (
            start, min(worst, trade.price) if is_long else max(worst, trade.price),
        )
        self._l2_event_at_ms = trade.event_ms
        self._l2_event_kind = "TRADE"

    def _trigger_native_stop(self, trade) -> None:
        """Defer the aggregate STOP to a fresh post-trigger book."""
        if self._robot_stop is None or self._l2_pending_native_stop is not None:
            raise ValueError("native STOP trigger state is invalid")
        self._l2_pending_native_stop = (trade.event_ms, trade.price)
        self._events.append(OrderEvent(
            self._robot_stop.order_id, "STOP_TRIGGER_DEFERRED",
            trade.event_ms, order_type="STOP",
        ))
        self._l2_event_at_ms = trade.event_ms
        self._l2_event_kind = "TRADE"

    def _native_stop_triggered_by(self, trade) -> bool:
        stop = self._robot_stop
        if stop is None or self._l2_pending_native_stop is not None:
            return False
        position = self.account.snapshot(
            as_of_ms=trade.event_ms, mark_price=trade.price,
        ).position_quantity
        if not position:
            return False
        is_long = position > 0
        if (stop.position_side == "LONG") != is_long:
            raise ValueError("native Robot STOP side conflicts with virtual position")
        return (
            trade.price <= stop.stop_price
            if is_long else trade.price >= stop.stop_price
        )

    def _settle_native_stop(self, book: BookState) -> VirtualFill | None:
        """A proven post-trigger book settles the aggregate STOP.

        The exit sweeps the full open position at the fresh book's depth,
        never worse than the worst recorded trigger print, and clears the
        whole native order set, exactly like the OHLC STOP receipt path.
        """
        if self._l2_pending_native_stop is None or self._robot_stop is None:
            raise ValueError("no pending native STOP to settle")
        trigger_ms, worst_print = self._l2_pending_native_stop
        elapsed = book.available_at_ms - trigger_ms
        if elapsed <= 0:
            raise ValueError(
                "deferred native STOP requires a post-trigger book"
                f" (trigger={trigger_ms} book={book.available_at_ms} elapsed={elapsed})"
            )
        stop = self._robot_stop
        is_long = stop.position_side == "LONG"
        if ((is_long and book.best_bid[0] > worst_print)
                or (not is_long and book.best_ask[0] < worst_print)):
            return None
        position = self.account.snapshot(
            as_of_ms=book.available_at_ms, mark_price=worst_print,
        ).position_quantity
        if not position or (position > 0) != is_long:
            raise ValueError("native STOP settlement conflicts with exposure")
        quantity = abs(position)
        previous = self._l2_book
        self._l2_book = book
        try:
            price = self._l2_sweep(
                side="SELL" if is_long else "BUY",
                quantity=quantity, limit_price=None,
                allow_unfilled_stop=True,
            )
        finally:
            self._l2_book = previous
        if price is None:
            return None
        receipt = self._l2_receipt(
            stop.order_id, event_at_ms=book.available_at_ms,
            side="SELL" if is_long else "BUY", quantity=quantity, price=price,
            fee_rate=self.taker_fee_rate, suffix="_stop_fill",
        )
        self._last_historical_stop_settlement = HistoricalStopSettlement(
            receipt, stop.order_id, trigger_ms, worst_print,
            stop.stop_price, book,
        )
        self.account.append(receipt)
        self._robot_limits = {}
        self._robot_markets = {}
        self._robot_stop = None
        self._l2_pending_native_stop = None
        self._events.append(OrderEvent(
            stop.order_id, "STOP_FILLED", book.available_at_ms, order_type="STOP",
        ))
        return receipt

    def _on_native_historical_trade(self, trade):
        """STOP trigger/hold only: passive native LIMITs fill on book deltas."""
        if self._l2_pending_native_stop is not None:
            self._hold_native_stop_print(trade)
            return None
        if self._native_stop_triggered_by(trade):
            self._trigger_native_stop(trade)
            return None
        self._l2_event_at_ms = trade.event_ms
        self._l2_event_kind = "TRADE"
        return None

    def preview_historical_robot_market(self, book: BookState) -> VirtualFill:
        """Price one registered intent without committing exposure or book state."""
        if (not isinstance(book, BookState)
                or book.symbol != self.account.symbol
                or len(self._robot_markets) != 1
                or self._robot_limits or self._robot_stop is not None
                or self._pending is not None or self._active_protection is not None):
            raise ValueError("isolated historical MARKET preview required")
        self._require_l2_event(book.available_at_ms, kind="BOOK")
        order_id, (request, submitted_at_ms) = next(iter(self._robot_markets.items()))
        if book.available_at_ms <= submitted_at_ms:
            raise ValueError("historical MARKET preview requires later book")
        previous = self._l2_book
        self._l2_book = book
        try:
            price = self._l2_sweep(
                side=request.side, quantity=request.quantity, limit_price=None,
            )
        finally:
            self._l2_book = previous
        if price is None:
            raise ValueError("historical MARKET depth unproven")
        return self._l2_receipt(
            order_id, event_at_ms=book.available_at_ms,
            side=request.side, quantity=request.quantity, price=price,
            fee_rate=self.taker_fee_rate, suffix="_fill",
        )

    def preview_protected_historical_robot_market(
        self, book: BookState, *, order_id: str,
        stop_price: Decimal, take_price: Decimal,
    ) -> VirtualFill:
        """Validate caller-owned protection against modeled execution, without fill."""
        if order_id not in self._robot_markets:
            raise ValueError("protection must identify registered native MARKET")
        for price in (stop_price, take_price):
            if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
                raise ValueError("finite positive protective prices required")
        fill = self.preview_historical_robot_market(book)
        request, _ = self._robot_markets[order_id]
        if request.side == "BUY":
            valid = (stop_price < min(fill.price, book.best_bid[0])
                     and take_price > max(fill.price, book.best_bid[0]))
        else:
            valid = (take_price < min(fill.price, book.best_ask[0])
                     and stop_price > max(fill.price, book.best_ask[0]))
        if not valid:
            raise ValueError("historical MARKET protection must straddle execution and exit quote")
        return fill

    def execute_protected_historical_robot_market(
        self, book: BookState, *, order_id: str,
        stop_price: Decimal, take_price: Decimal,
    ) -> VirtualFill:
        """Isolated bracket execution; not a production Admission receipt."""
        fill = self.preview_protected_historical_robot_market(
            book, order_id=order_id, stop_price=stop_price, take_price=take_price,
        )
        request, _ = self._robot_markets[order_id]
        if self._l2_pending_stop is not None or self._pending_protection is not None:
            raise ValueError("conflicting historical protection")
        if self.account.snapshot(
            as_of_ms=book.available_at_ms, mark_price=fill.price,
        ).position_quantity != 0:
            raise ValueError("historical MARKET execution requires flat account")
        # Reuse the existing bracket exit engine. The entry price here is the
        # modeled executed VWAP, not a resting LIMIT instruction.
        protection = ProtectedLimitRequest(
            LimitRequest(order_id=order_id, side=request.side,
                         quantity=request.quantity, limit_price=fill.price),
            stop_price, take_price,
        )
        previous = self._l2_book
        self._l2_book = book
        try:
            plan = self._l2_sweep_plan(
                side=request.side, quantity=request.quantity, limit_price=None,
            )
        finally:
            self._l2_book = previous
        if plan is None or plan[0] != fill.price:
            raise ValueError("historical MARKET execution plan mismatch")
        levels = book.asks if request.side == "BUY" else book.bids
        residual = self._l2_remaining_levels(levels, plan[1])
        # Do not publish an empty-sided synthetic book to the exit engine.
        # Full exhaustion requires a later independently reconstructed book.
        if not residual:
            raise ValueError("historical MARKET exhausts visible side")
        remaining_book = BookState(
            book.symbol, book.available_at_ms, book.engine_at_ms,
            book.update_id, book.sequence,
            residual if request.side == "SELL" else book.bids,
            residual if request.side == "BUY" else book.asks,
        )
        event = OrderEvent(order_id, "FILLED", book.available_at_ms, order_type="MARKET")
        self.account.append(fill)
        del self._robot_markets[order_id]
        self._active_protection = protection
        self._l2_book = remaining_book
        self._l2_event_at_ms = book.available_at_ms
        self._l2_event_kind = "BOOK"
        self._events.append(event)
        return fill

    def _l2_receipt(
        self, order_id: str, *, event_at_ms: int, side: str,
        quantity: Decimal, price: Decimal, fee_rate: Decimal, suffix: str,
    ) -> VirtualFill:
        return VirtualFill(
            self.account.simulation_run_id, self.account.symbol,
            order_id + suffix, event_at_ms, side, quantity, price,
            price * quantity * fee_rate,
        )

    def set_historical_entry_expiry(self, order_id, *, expires_at_ms):
        if (self.execution_mode != "HISTORICAL_L2"
                or self._pending is None
                or self._pending[0].order_id != order_id
                or type(expires_at_ms) is not int
                or expires_at_ms < self._pending[1]
                or getattr(self, "_historical_entry_expiry", None) is not None):
            raise ValueError("historical entry expiry unproven")
        self._historical_entry_expiry = (order_id, expires_at_ms)

    def _expire_historical_entry(self, event_ms):
        fence = getattr(self, "_historical_entry_expiry", None)
        if fence is None:
            return
        order_id, expires = fence
        if self._pending is None:
            self._historical_entry_expiry = None
            self._historical_quote_entry = None
            return
        if self._pending[0].order_id != order_id:
            raise ValueError("historical entry expiry ownership mismatch")
        if event_ms <= expires:
            return
        if self._historical_quote_entry is not None and self._active_protection is not None:
            raise ValueError("historical partial entry must be reconciled before expiry")
        self._pending = None
        self._pending_protection = None
        self._historical_entry_expiry = None
        self._historical_quote_entry = None
        self._events.append(OrderEvent(
            order_id, "CANCELLED", event_ms, order_type="LIMIT",
        ))

    def on_historical_book(self, book: BookState) -> VirtualFill | None:
        """Marketable protected LIMIT on caller-validated time-ordered L2.

        This does not claim resting queue priority. Book events never fill a
        passive LIMIT merely because the best bid/ask touches its price.
        """
        if not isinstance(book, BookState) or book.symbol != self.account.symbol:
            raise ValueError("original same-symbol L2 book state required")
        self._require_l2_event(book.available_at_ms, kind="BOOK")
        if self._account_quote_closes and book.available_at_ms <= max(
            receipt.virtual_time_ms for _, receipt in self._account_quote_closes.values()
        ):
            raise ValueError("quote close depth cannot be republished")
        if self._account_quote_protection and (self._robot_limits or self._robot_markets):
            position = self.account.snapshot(
                as_of_ms=book.available_at_ms, mark_price=book.best_bid[0],
            ).position_quantity
            if position:
                raise ValueError("quote protection requires ordered concurrent venue work")
        self._expire_historical_entry(book.available_at_ms)
        if self._historical_quote_entry is not None:
            return self._match_historical_quote_entry(book)
        if (self._robot_limits or self._robot_markets or self._robot_stop is not None
                or self._l2_pending_native_stop is not None):
            if self._l2_pending_native_stop is not None:
                receipt = self._settle_native_stop(book)
                self._l2_book = book
                self._l2_event_at_ms = book.available_at_ms
                self._l2_event_kind = "BOOK"
                return receipt
            return self._commit_native_l2_book(book)
        if self._pending is not None and not isinstance(self._pending[0], LimitRequest):
            raise ValueError("historical L2 does not support OHLC MARKET fill")
        if self._l2_pending_stop is not None:
            receipt = self._l2_settle_triggered_stop(book)
            self._l2_book = book
            self._l2_event_at_ms = book.available_at_ms
            self._l2_event_kind = "BOOK"
            return receipt
        receipt = None
        next_pending = self._pending
        next_pending_protection = self._pending_protection
        next_protection = self._active_protection
        if next_pending is not None:
            request, submitted_at_ms = next_pending
            if book.available_at_ms == submitted_at_ms:
                raise ValueError("historical entry cannot use submission millisecond")
            if book.available_at_ms > submitted_at_ms:
                previous = self._l2_book
                self._l2_book = book
                try:
                    price = self._l2_sweep(
                        side=request.side, quantity=request.quantity,
                        limit_price=request.limit_price,
                        allow_unfilled_limit=True,
                    )
                    if price is None and (
                        (request.side == "BUY"
                         and book.best_ask[0] <= request.limit_price)
                        or (request.side == "SELL"
                            and book.best_bid[0] >= request.limit_price)
                    ):
                        if request.order_id not in self._l2_underdepth_order_ids:
                            self._l2_underdepth_order_ids.add(request.order_id)
                            self._events.append(OrderEvent(
                                request.order_id, "DEPTH_UNPROVEN",
                                book.available_at_ms, order_type="LIMIT",
                            ))
                finally:
                    self._l2_book = previous
                if price is not None:
                    if next_pending_protection is None:
                        raise ValueError("unprotected L2 LIMIT entry is forbidden")
                    stop = next_pending_protection.stop_price
                    if (book.best_bid[0] <= stop if request.side == "BUY"
                            else book.best_ask[0] >= stop):
                        raise ValueError("historical entry at or beyond STOP is unproven")
                    receipt = self._l2_receipt(
                        request.order_id, event_at_ms=book.available_at_ms,
                        side=request.side, quantity=request.quantity,
                        price=price, fee_rate=self.taker_fee_rate, suffix="_fill",
                    )
                    self.account.append(receipt)
                    next_protection = next_pending_protection
                    next_pending = None
                    next_pending_protection = None
        self._l2_book = book
        self._l2_event_at_ms = book.available_at_ms
        self._l2_event_kind = "BOOK"
        self._pending = next_pending
        self._pending_protection = next_pending_protection
        self._active_protection = next_protection
        if receipt is not None:
            self._events.append(OrderEvent(
                receipt.fill_id.removesuffix("_fill"), "FILLED",
                book.available_at_ms, order_type="LIMIT",
            ))
        return receipt

    def on_historical_trade_batch(
        self, trades: tuple[TakerPrint, ...],
    ) -> VirtualFill | None:
        """Treat same-millisecond public executions as an unordered group.

        Bybit archive rows can share exact exchange timestamps. Trade IDs and
        CSV row order do NOT establish the sequence of those fills. Commit
        only an outcome which is independent of the group's internal order;
        otherwise fail closed without mutating the account.
        """
        if (not isinstance(trades, tuple) or not 0 < len(trades) <= 2000
                or any(not isinstance(t, TakerPrint) for t in trades)):
            raise ValueError("bounded original taker-print batch required")
        stamp = trades[0].event_ms
        if (any(t.event_ms != stamp or t.symbol != self.account.symbol
                for t in trades)
                or len({t.trade_id for t in trades}) != len(trades)):
            raise ValueError("mixed or duplicate same-millisecond taker prints")
        if len(trades) == 1:
            return self.on_historical_trade(trades[0])
        self._require_l2_event(stamp, kind="TRADE", submission_trades=trades)
        self._expire_historical_entry(stamp)
        if self._historical_quote_entry is not None:
            if (self._active_protection is not None
                    and self._historical_quote_entry[0] != self._historical_box_quote_order_id):
                raise ValueError("historical partial entry must be reconciled before further events")
            self._l2_event_at_ms = stamp
            self._l2_event_kind = "TRADE"
            return None
        if self._account_quote_protection and (
            self._active_protection is not None or self._robot_stop is not None
            or self._robot_limits or self._robot_markets
        ):
            self._l2_event_at_ms = stamp
            self._l2_event_kind = "TRADE"
            return None
        if self._l2_book is None or stamp < self._l2_book.available_at_ms:
            raise ValueError("book state unavailable at historical trade time")
        if (self._robot_limits or self._robot_markets or self._robot_stop is not None
                or self._l2_pending_native_stop is not None):
            # Same-millisecond print order is unproven, so prints never fill
            # native orders; they only trigger/hold the aggregate STOP, which
            # is order-independent within the batch (worst print wins).
            if self._l2_pending_native_stop is not None:
                worst = (
                    min(trades, key=lambda t: t.price)
                    if self._robot_stop.position_side == "LONG"
                    else max(trades, key=lambda t: t.price)
                )
                self._hold_native_stop_print(worst)
                return None
            triggered = [
                trade for trade in trades
                if self._native_stop_triggered_by(trade)
            ]
            if triggered:
                worst = (
                    min(triggered, key=lambda t: t.price)
                    if self._robot_stop.position_side == "LONG"
                    else max(triggered, key=lambda t: t.price)
                )
                self._trigger_native_stop(worst)
                return None
            self._l2_event_at_ms = stamp
            self._l2_event_kind = "TRADE"
            return None
        if self._l2_pending_stop is not None:
            is_long = self._active_protection.entry.side == "BUY"
            worst = (
                min(trades, key=lambda t: t.price) if is_long
                else max(trades, key=lambda t: t.price)
            )
            self._l2_hold_triggered_stop(worst)
            return None
        qualifying: list[TakerPrint] = []
        if self._active_protection is not None:
            plan = self._active_protection
            is_long = plan.entry.side == "BUY"
            stop_price = plan.stop_price
            stops = [
                t for t in trades if
                (t.price <= stop_price if is_long else t.price >= stop_price)
            ]
            takes = [
                t for t in trades if (
                    (t.side == "Buy" and t.price > plan.take_price) if is_long else
                    (t.side == "Sell" and t.price < plan.take_price)
                )
            ]
            if stops and takes:
                raise ValueError("same-millisecond STOP/TAKE order is unproven")
            qualifying = stops or takes
            # For a STOP, select the most adverse observed trade. The virtual
            # book still determines executable price (or blocks stale depth).
            if stops:
                qualifying = [
                    min(stops, key=lambda t: t.price) if is_long
                    else max(stops, key=lambda t: t.price)
                ]
        elif self._pending is not None:
            request, submitted_at = self._pending
            if not isinstance(request, LimitRequest):
                raise ValueError("historical L2 requires protected LIMIT")
            if stamp > submitted_at:
                qualifying = [
                    t for t in trades
                    if ((request.side == "BUY" and t.side == "Sell"
                         and t.price < request.limit_price)
                        or (request.side == "SELL" and t.side == "Buy"
                            and t.price > request.limit_price))
                ]
            if qualifying:
                if self._pending_protection is None:
                    raise ValueError("unprotected L2 LIMIT entry is forbidden")
                plan = self._pending_protection
                is_long = request.side == "BUY"
                if any(
                    ((t.price <= plan.stop_price or t.price >= plan.take_price)
                     if is_long else
                     (t.price >= plan.stop_price or t.price <= plan.take_price))
                    for t in trades
                ):
                    raise ValueError("same-millisecond entry/exit order is unproven")
        if qualifying:
            return self.on_historical_trade(qualifying[0])
        # No price in this unordered batch can change the virtual account.
        # The batch is nevertheless consumed as one timestamped event.
        self._l2_event_at_ms = stamp
        self._l2_event_kind = "TRADE"
        return None

    def on_historical_trade(self, trade: TakerPrint) -> VirtualFill | None:
        """Trade-through of resting LIMIT, or trade-triggered protected exit.

        No trade/bar HIGH/LOW touch can fill a resting LIMIT; price must be
        strictly through, on the actual aggressive side, after submission.
        STOP is a trade-price trigger and fills by fresh opposite book depth.
        TAKE is a full-size maker trade-through assumption; neither resting
        entry nor TAKE establishes real queue priority or available fill size.
        No OHLC STOP-first shortcut.
        """
        if not isinstance(trade, TakerPrint) or trade.symbol != self.account.symbol:
            raise ValueError("original same-symbol taker execution required")
        self._require_l2_event(trade.event_ms, kind="TRADE", submission_trades=(trade,))
        self._expire_historical_entry(trade.event_ms)
        if self._historical_quote_entry is not None:
            if (self._active_protection is not None
                    and self._historical_quote_entry[0] != self._historical_box_quote_order_id):
                raise ValueError("historical partial entry must be reconciled before further events")
            self._l2_event_at_ms = trade.event_ms
            self._l2_event_kind = "TRADE"
            return None
        if self._account_quote_protection and (
            self._active_protection is not None or self._robot_stop is not None
            or self._robot_limits or self._robot_markets
        ):
            self._l2_event_at_ms = trade.event_ms
            self._l2_event_kind = "TRADE"
            return None
        if self._l2_book is None or trade.event_ms < self._l2_book.available_at_ms:
            raise ValueError("book state unavailable at historical trade time")
        if (self._robot_limits or self._robot_markets or self._robot_stop is not None
                or self._l2_pending_native_stop is not None):
            return self._on_native_historical_trade(trade)
        if self._l2_pending_stop is not None:
            self._l2_hold_triggered_stop(trade)
            return None
        receipt = None
        event = None
        next_pending = self._pending
        next_pending_protection = self._pending_protection
        next_protection = self._active_protection
        if next_protection is not None:
            plan = next_protection
            is_long = plan.entry.side == "BUY"
            stop_price = plan.stop_price
            stop_hit = trade.price <= stop_price if is_long else trade.price >= stop_price
            take_through = (
                (trade.side == "Buy" and trade.price > plan.take_price) if is_long
                else (trade.side == "Sell" and trade.price < plan.take_price)
            )
            if stop_hit:
                # A last trade can precede dissemination of the corresponding
                # book delta. Never fill from a contradictory/stale PRE-trade
                # book; wait for a fresh POST-trigger book with proven depth.
                if (trade.event_ms - self._l2_book.available_at_ms > 250
                        or (is_long and self._l2_book.best_bid[0] > trade.price)
                        or (not is_long and self._l2_book.best_ask[0] < trade.price)):
                    self._l2_pending_stop = (trade.event_ms, trade.price)
                    self._l2_deferred_stop_count += 1
                    self._events.append(OrderEvent(
                        plan.entry.order_id, "STOP_TRIGGER_DEFERRED",
                        trade.event_ms, order_type="STOP",
                    ))
                    self._l2_event_at_ms = trade.event_ms
                    self._l2_event_kind = "TRADE"
                    return None
                side = "SELL" if is_long else "BUY"
                price = self._l2_sweep(
                    side=side, quantity=plan.entry.quantity, limit_price=None,
                )
                fee_rate = self.taker_fee_rate
                reason = "STOP"
            elif take_through:
                side = "SELL" if is_long else "BUY"
                price = plan.take_price
                fee_rate = self.maker_fee_rate
                reason = "TAKE"
            else:
                price = None
            if price is not None:
                receipt = self._l2_receipt(
                    plan.entry.order_id, event_at_ms=trade.event_ms,
                    side=side, quantity=plan.entry.quantity, price=price,
                    fee_rate=fee_rate, suffix="_" + reason.lower() + "_fill",
                )
                event = OrderEvent(
                    plan.entry.order_id, reason + "_FILLED", trade.event_ms,
                    order_type=reason,
                )
                take_evidence = (
                    HistoricalTakeSettlement(
                        receipt, plan.entry.order_id, trade.event_ms,
                        trade.price, plan.take_price, self._l2_book,
                    )
                    if reason == "TAKE" else None
                )
                self.account.append(receipt)
                if take_evidence is not None:
                    self._last_historical_take_settlement = take_evidence
                next_protection = None
        elif next_pending is not None:
            request, submitted_at_ms = next_pending
            if not isinstance(request, LimitRequest):
                raise ValueError("historical L2 requires protected LIMIT")
            if (trade.event_ms > submitted_at_ms and
                    ((request.side == "BUY" and trade.side == "Sell"
                      and trade.price < request.limit_price)
                     or (request.side == "SELL" and trade.side == "Buy"
                         and trade.price > request.limit_price))):
                if next_pending_protection is None:
                    raise ValueError("unprotected L2 LIMIT entry is forbidden")
                stop = next_pending_protection.stop_price
                if (trade.price <= stop if request.side == "BUY" else trade.price >= stop):
                    raise ValueError("historical entry/STOP chronology unproven")
                receipt = self._l2_receipt(
                    request.order_id, event_at_ms=trade.event_ms,
                    side=request.side, quantity=request.quantity,
                    price=request.limit_price, fee_rate=self.maker_fee_rate,
                    suffix="_fill",
                )
                event = OrderEvent(
                    request.order_id, "FILLED", trade.event_ms, order_type="LIMIT",
                )
                self.account.append(receipt)
                next_protection = next_pending_protection
                next_pending_protection = None
                next_pending = None
        self._l2_event_at_ms = trade.event_ms
        self._l2_event_kind = "TRADE"
        self._pending = next_pending
        self._pending_protection = next_pending_protection
        self._active_protection = next_protection
        if event is not None:
            self._events.append(event)
        return receipt

    def on_closed_minute(self, minute: Candle) -> VirtualFill | None:
        """Atomically match a closed M1 without reading future minutes.

        Protected positions use STOP-first matching. A same-candle entry+STOP
        is an atomic batch in the existing VirtualAccount, never a naked fill.
        """
        if not isinstance(minute, Candle) or minute.interval_ms != MINUTE_MS:
            raise ValueError("only closed M1 Candle is supported")
        if minute.start_ms % MINUTE_MS:
            raise ValueError("M1 candle must use UTC minute boundaries")
        if self._last_close_ms is not None and minute.start_ms != self._last_close_ms:
            raise ValueError("M1 gap, overlap or duplicate at virtual exchange")

        if self.execution_mode == "HISTORICAL_L2":
            # A triggered STOP remains pending across candle boundaries.
            # M1 drives only chart/Scanner time; fills already happened at
            # original trade/book event timestamps. Never call OHLC matching.
            if (self._l2_event_at_ms is not None
                    and self._l2_event_at_ms >= minute.end_ms):
                raise ValueError("historical L2 event exceeds current M1 close")
            self._last_close_ms = minute.end_ms
            self._last_minute_fills = ()
            self._last_minute_order_events = ()
            return None

        receipts: list[VirtualFill] = []
        new_events: list[OrderEvent] = []
        next_pending = self._pending
        next_pending_protection = self._pending_protection
        next_active_protection = self._active_protection

        if self._robot_limits or self._robot_markets or self._robot_stop is not None:
            if next_pending is not None or next_active_protection is not None:
                raise ValueError("legacy and native Robot exchange modes cannot mix")
            receipts, new_events = self._match_native_robot(minute)
        elif next_active_protection is not None:
            if next_pending is not None:
                raise ValueError("protected position and pending entry cannot coexist")
            resolution = self._protective_exit(
                next_active_protection, minute, entry_candle=False,
            )
            if resolution is not None:
                reason, price = resolution
                receipts.append(
                    self._exit_fill(next_active_protection, minute, reason, price)
                )
                new_events.append(OrderEvent(
                    next_active_protection.entry.order_id,
                    reason + "_FILLED", minute.end_ms, order_type=reason,
                ))
                next_active_protection = None
        elif next_pending is not None:
            request, submitted_at_ms = next_pending
            kind: str | None = None
            price: Decimal | None = None
            fee_rate = self.taker_fee_rate
            if isinstance(request, MarketRequest):
                if submitted_at_ms != minute.start_ms:
                    raise ValueError("pending MARKET cannot skip its next M1 opening")
                price, kind = minute.open, "MARKET"
            else:
                if submitted_at_ms > minute.start_ms:
                    raise ValueError("LIMIT cannot execute before submission")
                buy = request.side == "BUY"
                marketable_open = (
                    minute.open <= request.limit_price if buy
                    else minute.open >= request.limit_price
                )
                trade_through = (
                    minute.low < request.limit_price if buy
                    else minute.high > request.limit_price
                )
                if marketable_open or trade_through:
                    price, kind = (minute.open if marketable_open else request.limit_price), "LIMIT"
                    fee_rate = (
                        self.taker_fee_rate if marketable_open
                        else self.maker_fee_rate
                    )
            if kind is not None:
                assert price is not None
                receipts.append(VirtualFill(
                    simulation_run_id=self.account.simulation_run_id,
                    symbol=self.account.symbol,
                    fill_id=f"{request.order_id}_fill",
                    virtual_time_ms=minute.end_ms,
                    side=request.side, quantity=request.quantity,
                    price=price, fee=price * request.quantity * fee_rate,
                ))
                new_events.append(OrderEvent(
                    request.order_id, "FILLED", minute.end_ms, order_type=kind,
                ))
                if next_pending_protection is not None:
                    if not isinstance(request, LimitRequest) or next_pending_protection.entry != request:
                        raise ValueError("STOP/TAKE bracket differs from pending LIMIT")
                    resolution = self._protective_exit(
                        next_pending_protection, minute, entry_candle=True,
                    )
                    if resolution is not None:
                        reason, exit_price = resolution
                        receipts.append(self._exit_fill(
                            next_pending_protection, minute, reason, exit_price,
                        ))
                        new_events.append(OrderEvent(
                            request.order_id, reason + "_FILLED", minute.end_ms,
                            order_type=reason,
                        ))
                    else:
                        next_active_protection = next_pending_protection
                    next_pending_protection = None
                next_pending = None

        if receipts:
            # If both the entry and its STOP trigger in the same M1, either
            # both are accounted for, or the entire minute remains uncommitted.
            self.account.append_many(tuple(receipts))
        self._last_close_ms = minute.end_ms
        self._pending = next_pending
        self._pending_protection = next_pending_protection
        self._active_protection = next_active_protection
        self._events.extend(new_events)
        self._last_minute_fills = tuple(receipts)
        self._last_minute_order_events = tuple(new_events)
        return receipts[-1] if receipts else None
