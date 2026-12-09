"""Single Stage 5 orchestration entry point for manual order mutations."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Callable

from terminal.application.command_identity import CommandIdentityCandidate, CommandIdentityFactory
from terminal.application.execution_engine import ExecutionEngine
from terminal.application.execution_port import ExecutionPort
from terminal.application.normalization import floor_to_step, normalize_limit_price
from terminal.application.pretrade_guard import (
    AdmittedPreTradeRequest,
    OrderKind,
    PreTradeContext,
    PreTradeDecision,
    PreTradeGuard,
    PreTradeIntent,
)
from terminal.domain.models import (
    Category, Controller, ExecutionId, Notional, OrderId, OrderSide, Origin, Price, Quantity, Symbol,
    TradingAccountId,
)
from terminal.domain.states import CommandState
from terminal.exchange.bybit_v5_mutation_adapter import (
    MutationDisposition, MutationKind, MutationOutcome,
)
from terminal.exchange.events import InstrumentSnapshot, OrderEvent
from terminal.persistence.sqlite_store import CommandRecord, SQLiteStore
from terminal.persistence.sqlite_store import ProtectionIntentRecord, ProtectionProjectionRecord
from terminal.application.models import ProtectionState
from terminal.market_data.models import NormalizedOrderBook
from terminal.paper.executor import PaperMarketExecutor, PaperOpenExposureBlocked
from terminal.application.protection import (
    ManualProtectionIntent, ProtectionApplicationResult, validate_manual_protection,
)


class ApplicationMutationsDisabled(RuntimeError):
    pass


# Default for ``market_book``: the PAPER Market executor reads its own book
# provider (manual Workspace orders). Robot callers instead pass explicit
# evidence -- possibly None -- and the provider is never consulted.
PROVIDER_BOOK = object()


@dataclass(frozen=True, slots=True)
class AmendIntent:
    trading_account_id: TradingAccountId
    symbol: str
    side: OrderSide
    instrument: InstrumentSnapshot
    current_order: OrderEvent
    order_id: str | None = None
    order_link_id: str | None = None
    resulting_total_quantity: Decimal | None = None
    changed_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CancelIntent:
    trading_account_id: TradingAccountId
    symbol: str
    side: OrderSide
    current_order: OrderEvent
    order_id: str | None = None
    order_link_id: str | None = None
    identity: CommandIdentityCandidate | None = None


@dataclass(frozen=True, slots=True)
class ApplicationResult:
    decision: PreTradeDecision | None
    command: CommandRecord | None
    outcome: MutationOutcome | None


@dataclass(slots=True)
class TradingApplication:
    guard: PreTradeGuard
    store: SQLiteStore
    adapter: ExecutionPort
    execution_engine: ExecutionEngine
    mutations_enabled: bool = False
    identity_factory: CommandIdentityFactory = field(default_factory=CommandIdentityFactory)
    clock_ms: Callable[[], int] = field(default=lambda: int(time.time() * 1000))
    paper_market_executor: PaperMarketExecutor | None = None

    def prepare(
        self, intent: PreTradeIntent, context: PreTradeContext,
        *, identity: CommandIdentityCandidate | None = None,
    ) -> tuple[PreTradeDecision, CommandRecord | None]:
        """Run canonical admission/normalization and create identity without persistence."""
        self._require_enabled()
        decision = self.guard.evaluate(intent, context)
        if not decision.admitted:
            return decision, None
        request = decision.request
        assert request is not None
        if identity is not None:
            request = replace(request, identity=identity)
            decision = replace(decision, request=request)
        return decision, self._create_record(request)

    def submit(
        self, intent: PreTradeIntent, context: PreTradeContext,
        *, identity: CommandIdentityCandidate | None = None,
        market_book: NormalizedOrderBook | None | object = PROVIDER_BOOK,
    ) -> ApplicationResult:
        decision, prepared = self.prepare(intent, context, identity=identity)
        if not decision.admitted:
            return ApplicationResult(decision, None, None)
        request = decision.request
        assert request is not None
        assert prepared is not None

        if identity is not None and (
            self.paper_market_executor is None or request.order_kind is not OrderKind.MARKET
        ):
            raise ValueError("stable command identity is supported only for PAPER Market submission")

        existing = self.store.get_command(prepared.command_id) if identity is not None else None
        if existing is not None:
            self._validate_stable_market_replay(existing, prepared)
            if existing.current_state not in (CommandState.ADMITTED, CommandState.SUBMITTING):
                # FILLED is an idempotent completed replay. Any other state is
                # intentionally not re-dispatched: ACKNOWLEDGED/UNKNOWN/etc.
                # already represent durable post-dispatch or ambiguous evidence
                # and must be reconciled rather than guessed into a second fill.
                return ApplicationResult(decision, existing, None)
        paper_market = (
            self.paper_market_executor is not None and request.order_kind is OrderKind.MARKET
        )
        if paper_market and market_book is not PROVIDER_BOOK:
            # Caller-supplied execution evidence is proven before anything is
            # made durable: missing/stale/mismatched evidence leaves no
            # SUBMITTING command behind and can never become a fill.
            self.paper_market_executor.validate_book(Symbol(request.symbol), market_book)
        if existing is not None:
            if existing.current_state is CommandState.ADMITTED:
                command = self.store.transition_command_state(
                    existing.command_id,
                    CommandState.ADMITTED,
                    CommandState.SUBMITTING,
                    expected_version=existing.version,
                    reason="stable PAPER Market mutation attempt durably resumed",
                    occurred_at_ms=self.clock_ms(),
                )
            else:
                command = existing
        else:
            command = self._persist_submitting(prepared)

        if paper_market:
            try:
                paper = self.paper_market_executor.execute(
                    trading_account_id=request.trading_account_id,
                    symbol=Symbol(request.symbol),
                    side=request.side,
                    quantity=Quantity(request.final_quantity),
                    order_link_id=request.identity.order_link_id,
                    order_id=OrderId(f"paper-order-{request.identity.order_link_id}"),
                    exec_id=ExecutionId(f"paper-exec-{request.identity.order_link_id}"),
                    **({} if market_book is PROVIDER_BOOK else {"book": market_book}),
                )
            except PaperOpenExposureBlocked as error:
                # The same writer transaction rejected this command without
                # recording a fill; never manufacture an ACK or execution.
                rejected = self.store.get_command(command.command_id)
                if rejected is None or rejected.current_state is not CommandState.REJECTED:
                    raise
                outcome = MutationOutcome(
                    MutationKind.CREATE, MutationDisposition.REJECTED,
                    order_link_id=request.identity.order_link_id, reason=str(error),
                )
                return ApplicationResult(decision, rejected, outcome)
            outcome = MutationOutcome(
                MutationKind.CREATE,
                MutationDisposition.ACKNOWLEDGED,
                order_id=paper.order_id.value,
                order_link_id=request.identity.order_link_id,
                reason="paper market order executed",
            )
            acknowledged = self.execution_engine.ingest_mutation_outcome(
                command, outcome, occurred_at_ms=self.clock_ms()
            )
            resolved = self.execution_engine.resolve_command(
                acknowledged,
                order_evidence=(),
                execution_evidence=(paper.execution_event,),
                occurred_at_ms=self.clock_ms(),
            )
            return ApplicationResult(decision, resolved, outcome)

        outcome = self._create(request)
        resolved = self.execution_engine.ingest_mutation_outcome(
            command, outcome, occurred_at_ms=self.clock_ms()
        )
        return ApplicationResult(decision, resolved, outcome)

    @staticmethod
    def _validate_stable_market_replay(
        existing: CommandRecord, prepared: CommandRecord,
    ) -> None:
        """Fail closed if one stable identity is replayed with different intent."""
        comparable_existing = (
            existing.command_id,
            existing.order_link_id,
            existing.trading_account_id,
            existing.category,
            existing.symbol,
            existing.position_idx,
            existing.command_kind,
            existing.side,
            existing.requested_notional,
            existing.normalized_price,
            existing.normalized_quantity,
            existing.origin,
            existing.controller,
        )
        comparable_prepared = (
            prepared.command_id,
            prepared.order_link_id,
            prepared.trading_account_id,
            prepared.category,
            prepared.symbol,
            prepared.position_idx,
            prepared.command_kind,
            prepared.side,
            prepared.requested_notional,
            prepared.normalized_price,
            prepared.normalized_quantity,
            prepared.origin,
            prepared.controller,
        )
        if comparable_existing != comparable_prepared:
            raise ValueError("stable PAPER Market identity conflicts with durable command evidence")

    def amend(self, intent: AmendIntent) -> ApplicationResult:
        self._require_enabled()
        record, quantity, price = self.prepare_amend(intent)
        command = self._persist_submitting(record)
        order_id, link_id = _selected_identity(intent.order_id, intent.order_link_id)
        outcome = self.adapter.amend_order(
            symbol=intent.symbol, order_id=order_id, order_link_id=link_id,
            qty=quantity, price=price,
        )
        resolved = self.execution_engine.ingest_mutation_outcome(
            command, outcome, occurred_at_ms=self.clock_ms()
        )
        return ApplicationResult(None, resolved, outcome)

    def prepare_amend(
        self, intent: AmendIntent,
    ) -> tuple[CommandRecord, Decimal | None, Decimal | None]:
        """Normalize an amend and create correlation without persistence or dispatch."""
        self._require_enabled()
        _validate_scope(intent.trading_account_id, intent.symbol, intent.current_order)
        order_id, link_id = _selected_identity(intent.order_id, intent.order_link_id)
        _validate_selected_order_identity(intent.current_order, order_id, link_id)
        quantity = _normalized_amend_quantity(intent)
        price = _normalized_amend_price(intent)
        if quantity is None and price is None:
            raise ValueError("amend requires qty and/or price")
        identity = self.identity_factory.create()
        now = self.clock_ms()
        record = CommandRecord(
            command_id=identity.command_id, order_link_id=identity.order_link_id,
            trading_account_id=intent.trading_account_id, category=Category.LINEAR,
            symbol=Symbol(intent.symbol), position_idx=0, command_kind="amend",
            side=intent.side, requested_notional=Notional(Decimal("0")),
            normalized_price=Price(price) if price is not None else None,
            normalized_quantity=Quantity(quantity) if quantity is not None else None,
            origin=Origin.TERMINAL_MANUAL, controller=Controller.MANUAL,
            current_state=CommandState.ADMITTED, version=1, exchange_order_id=None,
            created_at_ms=now, updated_at_ms=now,
        )
        return record, quantity, price

    def set_protection(
        self, intent: ManualProtectionIntent,
    ) -> ProtectionApplicationResult:
        self._require_enabled()
        validate_manual_protection(intent)
        existing_projection = self.store.get_protection_projection(intent.position_key)
        if (
            existing_projection is not None
            and existing_projection.pending_command_id is not None
            and existing_projection.status in {
                ProtectionState.SUBMITTING.value,
                ProtectionState.PENDING_CONFIRMATION.value,
                ProtectionState.UNKNOWN.value,
            }
        ):
            raise ValueError("unresolved protection mutation requires reconciliation")
        identity = self.identity_factory.create()
        now = self.clock_ms()
        price = intent.take_profit or intent.stop_loss
        record = CommandRecord(
            command_id=identity.command_id, order_link_id=identity.order_link_id,
            trading_account_id=intent.position_key.trading_account_id,
            category=intent.position_key.category, symbol=intent.position_key.symbol,
            position_idx=intent.position_key.position_idx, command_kind="protection",
            side=intent.side, requested_notional=Notional(Decimal("0")),
            normalized_price=Price(price) if price is not None else None,
            normalized_quantity=None, origin=Origin.TERMINAL_MANUAL,
            controller=Controller.MANUAL, current_state=CommandState.ADMITTED,
            version=1, exchange_order_id=None, created_at_ms=now, updated_at_ms=now,
        )
        eligibility = self.store.persist_command_before_submit(record)
        self.store.persist_protection_intent(ProtectionIntentRecord(
            identity.command_id, intent.position_key, intent.take_profit, intent.stop_loss,
            intent.tp_trigger_by, intent.sl_trigger_by, ProtectionState.SUBMITTING.value,
            now, now,
        ))
        submitting = self.store.transition_command_state(
            eligibility.command_id, CommandState.ADMITTED, CommandState.SUBMITTING,
            expected_version=eligibility.committed_version,
            reason="protection mutation attempt durably started", occurred_at_ms=self.clock_ms(),
        )
        current_projection = existing_projection
        projection = self.store.upsert_protection_projection(
            ProtectionProjectionRecord(
                intent.position_key, ProtectionState.SUBMITTING.value,
                intent.position.take_profit, intent.position.stop_loss,
                intent.position.trailing_stop, identity.command_id,
                current_projection.version if current_projection else 1,
                intent.position.updated_at_ms, self.clock_ms(),
            ),
            expected_version=current_projection.version if current_projection else None,
        )
        outcome = self.adapter.set_trading_stop(
            symbol=intent.position_key.symbol.value, take_profit=intent.take_profit,
            stop_loss=intent.stop_loss, tp_trigger_by=intent.tp_trigger_by,
            sl_trigger_by=intent.sl_trigger_by,
        )
        command = self.execution_engine.ingest_mutation_outcome(
            submitting, outcome, occurred_at_ms=self.clock_ms(),
        )
        if command.current_state is CommandState.ACKNOWLEDGED:
            state = ProtectionState.PENDING_CONFIRMATION
        elif command.current_state is CommandState.UNKNOWN:
            state = ProtectionState.UNKNOWN
        elif any(value is not None and value != 0 for value in (
            intent.position.take_profit, intent.position.stop_loss,
            intent.position.trailing_stop,
        )):
            state = ProtectionState.UNKNOWN
        else:
            state = ProtectionState.FAILED_UNPROTECTED
        self.store.update_protection_intent_status(
            identity.command_id, status=state.value, updated_at_ms=self.clock_ms(),
        )
        projection = self.store.upsert_protection_projection(
            ProtectionProjectionRecord(
                intent.position_key, state.value, projection.take_profit,
                projection.stop_loss, projection.trailing_stop,
                identity.command_id if state in {
                    ProtectionState.PENDING_CONFIRMATION, ProtectionState.UNKNOWN,
                } else None,
                projection.version, projection.evidence_at_ms, self.clock_ms(),
            ), expected_version=projection.version,
        )
        return ProtectionApplicationResult(identity.command_id.value, state, projection)

    def cancel(self, intent: CancelIntent) -> ApplicationResult:
        self._require_enabled()
        record = self.prepare_cancel(intent)
        order_id, link_id = _selected_identity(intent.order_id, intent.order_link_id)
        command = self._persist_submitting(record)
        outcome = self.adapter.cancel_order(
            symbol=intent.symbol, order_id=order_id, order_link_id=link_id,
        )
        resolved = self.execution_engine.ingest_mutation_outcome(
            command, outcome, occurred_at_ms=self.clock_ms()
        )
        return ApplicationResult(None, resolved, outcome)

    def prepare_cancel(self, intent: CancelIntent) -> CommandRecord:
        """Validate a cancel and create correlation without persistence or dispatch."""
        self._require_enabled()
        _validate_scope(intent.trading_account_id, intent.symbol, intent.current_order)
        order_id, link_id = _selected_identity(intent.order_id, intent.order_link_id)
        _validate_selected_order_identity(intent.current_order, order_id, link_id)
        identity = intent.identity or self.identity_factory.create()
        now = self.clock_ms()
        record = CommandRecord(
            command_id=identity.command_id, order_link_id=identity.order_link_id,
            trading_account_id=intent.trading_account_id, category=Category.LINEAR,
            symbol=Symbol(intent.symbol), position_idx=0, command_kind="cancel",
            side=intent.side, requested_notional=Notional(Decimal("0")),
            normalized_price=None, normalized_quantity=None,
            origin=Origin.TERMINAL_MANUAL, controller=Controller.MANUAL,
            current_state=CommandState.ADMITTED, version=1, exchange_order_id=None,
            created_at_ms=now, updated_at_ms=now,
        )
        return record

    def _require_enabled(self) -> None:
        if not self.mutations_enabled:
            raise ApplicationMutationsDisabled("TradingApplication mutations are disabled")

    def _persist_submitting(self, record: CommandRecord) -> CommandRecord:
        eligibility = self.store.persist_command_before_submit(record)
        return self.store.transition_command_state(
            eligibility.command_id, CommandState.ADMITTED, CommandState.SUBMITTING,
            expected_version=eligibility.committed_version,
            reason="single mutation attempt durably started", occurred_at_ms=self.clock_ms(),
        )

    def _create_record(self, request: AdmittedPreTradeRequest) -> CommandRecord:
        now = self.clock_ms()
        return CommandRecord(
            command_id=request.identity.command_id, order_link_id=request.identity.order_link_id,
            trading_account_id=request.trading_account_id, category=request.category,
            symbol=Symbol(request.symbol), position_idx=request.position_idx,
            command_kind=f"create_{request.order_kind.value}", side=request.side,
            requested_notional=Notional(request.requested_notional),
            normalized_price=(Price(request.normalized_limit_price)
                              if request.normalized_limit_price is not None else None),
            normalized_quantity=Quantity(request.final_quantity),
            origin=Origin.TERMINAL_MANUAL, controller=Controller.MANUAL,
            current_state=CommandState.ADMITTED, version=1, exchange_order_id=None,
            created_at_ms=now, updated_at_ms=now,
        )

    def _create(self, request: AdmittedPreTradeRequest) -> MutationOutcome:
        common = dict(
            symbol=request.symbol, side=request.side.value, qty=request.final_quantity,
            order_link_id=request.identity.order_link_id,
        )
        if request.order_kind is OrderKind.MARKET:
            assert request.slippage is not None
            return self.adapter.create_market_order(
                **common, reduce_only=request.reduce_only,
                slippage_tolerance_type=request.slippage.tolerance_type.value,
                slippage_tolerance=request.slippage.value,
            )
        assert request.normalized_limit_price is not None
        return self.adapter.create_limit_order(
            **common, price=request.normalized_limit_price, reduce_only=False,
        )


def _selected_identity(order_id: str | None, order_link_id: str | None):
    if int(bool(order_id)) + int(bool(order_link_id)) != 1:
        raise ValueError("exactly one order identity is required")
    return order_id, order_link_id


def _validate_scope(account: TradingAccountId, symbol: str, order: OrderEvent) -> None:
    if (
        order.trading_account_id != account or order.category is not Category.LINEAR
        or order.symbol != symbol.upper() or order.position_idx != 0
    ):
        raise ValueError("fresh order account/symbol scope does not match")


def _validate_selected_order_identity(
    order: OrderEvent, order_id: str | None, order_link_id: str | None,
) -> None:
    if order_id is not None and order.order_id.value != order_id:
        raise ValueError("selected orderId does not match fresh order state")
    if order_link_id is not None and order.order_link_id != order_link_id:
        raise ValueError("selected orderLinkId does not match fresh order state")


def _normalized_amend_quantity(intent: AmendIntent) -> Decimal | None:
    value = intent.resulting_total_quantity
    if value is None:
        return None
    normalized = floor_to_step(value, intent.instrument.quantity_step)
    if normalized != value:
        raise ValueError("resulting total quantity is not normalized to quantity step")
    if normalized <= intent.current_order.cumulative_filled_quantity:
        raise ValueError("resulting total quantity must exceed already-filled quantity")
    if not (intent.instrument.min_order_quantity <= normalized <= intent.instrument.max_order_quantity):
        raise ValueError("resulting total quantity is outside instrument limits")
    return normalized


def _normalized_amend_price(intent: AmendIntent) -> Decimal | None:
    value = intent.changed_price
    if value is None:
        return None
    normalized = normalize_limit_price(value, intent.instrument.tick_size, intent.side)
    if normalized != value:
        raise ValueError("changed price is not normalized to tick size")
    if not (intent.instrument.min_price <= normalized <= intent.instrument.max_price):
        raise ValueError("changed price is outside instrument limits")
    return normalized
