"""Isolated REAL Robot coordinator bindings for a single virtual account.

This is the *dependency boundary*, not a second trading engine. The original
RobotBreakoutMonitor is reused with (1) a new disposable private SQLite
owned by one SIMULATION run, (2) the verified closed-M1 clock/feed and
(3) a fail-closed action port until the native multi-order virtual exchange
is fully integrated. Never connect PAPER/MAIN credentials, stores or clients.

The original Robot coordinator's persistence has PAPER-only Box guards.
This adapter does NOT bypass/relax them or claim Box is executable today.
"""
from __future__ import annotations

from decimal import Decimal
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Callable

from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.box_historical_market import HistoricalBoxMarketWindow
from research.simulator_v2.ikigai_observer import IkigaiObservation
from research.simulator_v2.ikigai_plan_preview import BoxSimulationPreview, BoxSimulationRiskTerms
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.protection_ingress import HistoricalProtectionIngress
from research.simulator_v2.virtual_account import VirtualFill
from research.simulator_v2.virtual_exchange import (
    LimitRequest, MarketRequest, ProtectedLimitRequest,
    RobotLimitRequest, RobotStopRequest,
)
from terminal.api.models import (
    CommandResult, CommandResultStatus, PaperLimitMutationResult,
    PaperStopMutationResult,
)
from terminal.application.ikigai_box_plan_persistence import persist_ikigai_box_plan
from terminal.application.box_protection_finalizer import (
    cancel_box_aggregate_close_limits,
    finalize_box_protection_obligation,
)
from terminal.application.robot_breakout_monitor import (
    DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS, RobotBreakoutMonitor,
)
from terminal.application.robot_protection_coverage import robot_protection_coverage_roles
from terminal.application.robot_protection_health import make_autopilot_protection_health
from terminal.application.robot_protection_owner import (
    evaluate_account_protection_crossing, dispatch_account_protection_obligation,
    attest_account_wedge_partial_for_protection, finalize_account_protection_obligation,
)
from terminal.application.robot_manual_close_proof import robot_owned_entry_fees
from terminal.domain.models import (
    Category, Execution, ExecutionDedupKey, ExecutionId, Notional, OrderId,
    OrderSide, PositionKey, PositionSide, Price, Quantity, Symbol,
    TradingAccountId,
)
from terminal.exchange.events import InstrumentSnapshot
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.persistence.sqlite_store import ImmutableExecutionConflict, PositionProjectionUpdate, SQLiteStore


# Modeled archive coverage only; native BOX admission uses the PAPER freshness policy.
SIMULATION_ENTRY_BOOK_MAX_AGE_MS = 2000


class SimulationExecutionNotConnected(RuntimeError):
    """Native Robot command cannot be executed until virtual ports are proven."""


class _BlockedExecutionPort:
    """Same native ActionExecutor method names, but NO real or fake mutation."""

    @staticmethod
    def _block(_request):
        raise SimulationExecutionNotConnected(
            "SIMULATION Robot exchange integration is not verified"
        )

    create_limit = _block
    amend_limit = _block
    cancel_limit = _block
    create_stop = _block
    amend_stop = _block
    create_take = _block
    amend_take = _block
    full_close = _block


class IsolatedSimulationRobot:
    """Binds the original coordinator to one run-scoped SIMULATION account.

    No process thread is started and no external path/executor can be injected.
    All SQLite state resides in a freshly created private temporary directory.
    When the context closes, only that owned temporary directory is cleaned.
    """

    def __init__(self, session: VirtualReplaySession, *, tick_size: Decimal):
        if not isinstance(session, VirtualReplaySession):
            raise TypeError("original virtual SIMULATION session required")
        if session.wedge_robot is not None:
            raise ValueError(
                "do not run independent Wedge Robot replay in parallel with native Robot"
            )
        if not isinstance(tick_size, Decimal) or not tick_size.is_finite() or tick_size <= 0:
            raise ValueError("explicit positive SIMULATION tick size required")
        if session.account.simulation_run_id != session.timeline.simulation_run_id:
            raise ValueError("SIMULATION account and timeline identity disagree")
        if session.account.symbol != session.timeline.symbol:
            raise ValueError("SIMULATION symbol identity disagree")

        self.session = session
        self.account_id = TradingAccountId(
            "simulation:" + session.account.simulation_run_id
        )
        self._tick_size = tick_size
        self._closed = False
        self._temporary = TemporaryDirectory(prefix="bybitscanner-simulation-robot-")
        self._store_path = Path(self._temporary.name) / "robot.sqlite3"
        self._store = None
        self._monitor = None
        try:
            self._store = SQLiteStore.open(self._store_path)
            self._store.initialize_robot_runtime_state(self.account_id, updated_at_ms=0)
            # Deliberately STOPPED. No admission, no PAPER executor, no network.
            self._monitor = RobotBreakoutMonitor(
                lambda: SQLiteStore.open(self._store_path),
                self.account_id,
                get_closed_candle=self.closed_m1_for_robot,
                action_executor=_BlockedExecutionPort(),
                tick_size_provider=self._native_tick_size,
                clock_ms=self.virtual_clock_ms,
                arm_entry_coverage=lambda _symbol: False,
                release_entry_coverage=lambda _symbol: None,
                incident_dir=Path(self._temporary.name) / "incidents",
            )
        except Exception:
            if self._monitor is not None:
                self._monitor.close()
            if self._store is not None:
                self._store.close()
            self._temporary.cleanup()
            raise

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("SIMULATION Robot sandbox is closed")

    def _native_tick_size(self, symbol: str) -> Decimal:
        self._require_open()
        if symbol != self.session.account.symbol:
            raise ValueError("cross-symbol SIMULATION Robot request")
        return self._tick_size

    def virtual_clock_ms(self) -> int:
        self._require_open()
        value = self.session.virtual_time_ms
        if value is None:
            raise RuntimeError("SIMULATION has no completed M1")
        return value

    def closed_m1_for_robot(self, symbol: str) -> dict[str, object] | None:
        self._require_open()
        if symbol != self.session.account.symbol:
            raise ValueError("cross-symbol Robot market feed")
        candle = self.session.last_committed_minute
        if candle is None:
            return None
        if candle.end_ms != self.session.virtual_time_ms:
            raise RuntimeError("SIMULATION source clock diverged")
        return {
            "time_ms": candle.end_ms - 60_000,
            "high": float(candle.high), "low": float(candle.low),
            "close": float(candle.close),
        }

    def tick(self) -> tuple[str, ...]:
        """Advance only the actual native Robot. No auto-thread or order IO."""
        self._require_open()
        self.virtual_clock_ms()
        return self._monitor.tick()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._monitor is not None:
                self._monitor.close()
        finally:
            try:
                if self._store is not None:
                    self._store.close()
            finally:
                self._temporary.cleanup()

    def __enter__(self):
        self._require_open()
        return self

    def __exit__(self, _type, _value, _tb):
        self.close()


class _SimulationActionExecutor:
    """Native Robot command port backed only by the run-private SQLite ledger."""

    def __init__(self, owner: "ConnectedSimulationRobot") -> None:
        self.owner = owner

    def create_limit(self, _request):
        raise SimulationExecutionNotConnected("non-Box LIMIT is outside this Box adapter")

    amend_limit = create_limit

    def create_wedge_entry(self, request, *, store, instrument):
        """Reuse the native LIMIT creator inside the private Admission owner."""
        owner = self.owner
        owner._require_open()
        account = owner.account_id
        now = owner.virtual_clock_ms()
        if (
            store is not owner._store
            or not account.value.startswith("simulation:")
            or not account.value.removeprefix("simulation:")
            or not store.in_robot_admission_transaction()
            or request.symbol != owner.session.account.symbol
            or instrument.symbol != request.symbol
            or instrument.category is not Category.LINEAR
        ):
            raise SimulationExecutionNotConnected("SIMULATION Wedge Admission context required")
        maximum, facts = owner._simulation_impulse_risk(
            store, account, now_ms=now, daily_marks=None,
        )
        if maximum is None or not maximum.is_finite() or maximum <= 0 or facts is not None:
            raise SimulationExecutionNotConnected("SIMULATION Wedge risk unavailable")
        snapshot = owner.session.account.snapshot(as_of_ms=now)
        ledger = store.get_paper_account(account)
        if ledger is None or ledger.equity_usdt != snapshot.balance:
            raise SimulationExecutionNotConnected("SIMULATION equity mismatch")
        from terminal.application.pretrade_guard import MutationGate, PreTradeGuard
        from terminal.application.paper_context import PaperCommandContextProvider
        from terminal.application.paper_order_entry import create_account_limit

        return create_account_limit(
            store=store, guard=PreTradeGuard(gate=MutationGate(mutations_enabled=True)),
            account_id=account, paper_account_id=account, request=request,
            context_provider=PaperCommandContextProvider(store, account, instrument),
            robot_entry=True, admission_transaction=True, created_at_ms=now,
        )

    def cancel_limit(self, request):
        order, changed = self.owner._store.cancel_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=hashlib.sha256(
                f"simulation-cancel\0{request.order_id}".encode()
            ).hexdigest(),
            order_id=OrderId(request.order_id),
            trading_account_id=self.owner.account_id,
            updated_at_ms=self.owner.virtual_clock_ms(),
        )
        venue = self.owner.session.exchange
        if (venue.execution_mode == "HISTORICAL_L2"
                and venue.pending is not None
                and venue._active_protection is not None
                and venue._active_protection.entry.order_id == order.order_id.value):
            venue.cancel_historical_wedge_remainder(
                order.order_id.value,
                cancelled_at_ms=self.owner.virtual_clock_ms(),
            )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "cancelled" if changed else "already_absent", order.order_id.value,
        )

    def _protection(self, leg: str, operation: str, request):
        key = PositionKey(
            self.owner.account_id, Category.LINEAR,
            Symbol(self.owner.session.account.symbol), 0,
        )
        self.owner._store.mutate_paper_protection_leg(
            client_action_id=request.client_action_id.value,
            request_fingerprint=hashlib.sha256(
                f"simulation-{leg}-{operation}\0{request.trigger_price}".encode()
            ).hexdigest(),
            operation=operation, position_key=key, leg=leg,
            trigger=request.trigger_price,
            updated_at_ms=self.owner.virtual_clock_ms(),
        )
        return PaperStopMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "created" if operation == "create" else "amended",
        )

    def create_stop(self, request):
        return self._protection("stop", "create", request)

    def amend_stop(self, request):
        return self._protection("stop", "amend", request)

    def create_take(self, request):
        return self._protection("take", "create", request)

    def amend_take(self, request):
        return self._protection("take", "amend", request)

    def full_close(self, _request):
        raise SimulationExecutionNotConnected(
            "native fail-closed emergency close is not a historical fill"
        )


class ConnectedSimulationRobot:
    """Actual Box Robot coordinator on one private ledger and one exchange.

    This adapter owns no Box prices, sizing, STOP/TAKE policy or lifecycle
    transitions.  It translates the coordinator's durable orders to the
    shared ``VirtualExchange`` and translates its receipts back to the same
    coordinator ledger.
    """

    def __init__(
        self, session: VirtualReplaySession, *, tick_size: Decimal,
        terms: BoxSimulationRiskTerms,
        instrument: InstrumentSnapshot | None = None,
        historical_market: HistoricalBoxMarketWindow | None = None,
        historical_admission_preflight: Callable[[object, object], object] | None = None,
    ) -> None:
        if not isinstance(session, VirtualReplaySession):
            raise TypeError("native SIMULATION session required")
        if session.ikigai_scanner is None and session.wedge_scanner is None:
            raise TypeError("native SIMULATION Scanner required")
        if not isinstance(terms, BoxSimulationRiskTerms) or terms.tick_size != tick_size:
            raise ValueError("one explicit Box SIMULATION instrument profile required")
        if (historical_market is None) != (historical_admission_preflight is None):
            raise ValueError(
                "pinned historical L2 and Admission preflight must be supplied together"
            )
        if (
            historical_market is not None
            and historical_market.symbol != session.account.symbol
        ):
            raise ValueError("pinned historical market symbol disagrees with SIMULATION")
        self.session = session
        if instrument is not None and (
            not isinstance(instrument, InstrumentSnapshot)
            or instrument.symbol != session.account.symbol
            or instrument.category is not Category.LINEAR
            or instrument.tick_size != tick_size
            or instrument.quantity_step != terms.quantity_step
            or instrument.min_order_quantity != terms.minimum_quantity
        ):
            raise ValueError("SIMULATION instrument profile mismatch")
        self._instrument = instrument
        self.terms = terms
        self._historical_market = historical_market
        self._historical_admission_preflight = historical_admission_preflight
        self._causal_ingress = None
        self.account_id = TradingAccountId("simulation:" + session.account.simulation_run_id)
        self._tick_size = tick_size
        self._closed = False
        self._source_candidate_id: str | None = None
        self._source_candidate_ids: list[str] = []
        self._completed_market_ids: set[str] = set()
        self._historical_event_clock_ms: int | None = None
        self._historical_cancel_event_index = 0
        self._historical_wedge_entry_observer = None
        self._historical_box_entry_observer = None
        self._historical_quote_owner_observed = False
        self._historical_owner_book = None
        self._historical_owner_generation = None
        self._historical_owner_contiguous = False
        self._historical_protection_ingress = HistoricalProtectionIngress(
            self.virtual_clock_ms, ordered_quotes=True,
        )
        self._temporary = TemporaryDirectory(prefix="bybitscanner-simulation-box-")
        self._store_path = Path(self._temporary.name) / "simulation.sqlite3"
        self._store = SQLiteStore.open(
            self._store_path, allow_simulation_box_accounts=True,
        )
        self._store.initialize_paper_account(
            self.account_id, session.account.initial_balance,
            updated_at_ms=0,
        )
        runtime = self._store.initialize_robot_runtime_state(
            self.account_id, updated_at_ms=0,
        )
        self._store.update_robot_runtime_state(
            self.account_id, mode="ROBOT_RUNNING", recovery_status="READY",
            reason=None, expected_version=runtime.version, updated_at_ms=0,
        )
        self._executor = _SimulationActionExecutor(self)
        self._monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(
                self._store_path, allow_simulation_box_accounts=True,
            ), self.account_id,
            get_closed_candle=self.closed_m1_for_robot,
            action_executor=self._executor,
            tick_size_provider=lambda symbol: self._tick_size_for(symbol),
            clock_ms=self.virtual_clock_ms,
            get_market_book=self.market_book,
            market_preflight=self.market_preflight,
            submit_market=self.submit_market,
            arm_entry_coverage=self._simulation_entry_coverage_ready,
            release_entry_coverage=lambda _symbol: None,
            incident_dir=Path(self._temporary.name) / "incidents",
        )
        if self._instrument is not None:
            self._monitor.bind_wedge_native_first_entry()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("SIMULATION Robot adapter is closed")

    def robot_protection_coverage_roles(self) -> dict[str, str]:
        """Native durable coverage targets, not a protection-health certificate."""
        self._require_open()
        return robot_protection_coverage_roles(self._store, self.account_id)

    def protection_ingress_recent(self, window_s):
        """Processed native quote-owner events, not an Admission health proof."""
        self._require_open()
        return self._historical_protection_ingress.protection_ingress_recent(window_s)

    def _simulation_entry_coverage_ready(self, symbol: str) -> bool:
        if symbol != self.session.account.symbol:
            return False
        mode = self._store.get_robot_autopilot_state(self.account_id)
        if mode is not None and mode.mode == "PAPER_AUTO":
            # The newly enabled historical automatic route must not use the
            # old explicit execution-only symbol acknowledgement.
            return self.historical_simulation_protection_health() is True
        return True

    def _historical_coverage_status(self) -> bool | None:
        """Prove bounded modeled feed coverage for a new, flat SIMULATION arrival.

        No live receipt or archive capture-completeness claim. Occupied accounts
        require a separate continuity/recovery proof; never admit through them.
        """
        self._require_open()
        source = self._causal_ingress
        venue = self.session.exchange
        if self._historical_protection_ingress.continuity_failed:
            return False
        if source is not None and source.continuity_failed:
            return False
        if (source is None or not venue.account_quote_protection_enabled
                or source.current_pinned_book_sha256 is None):
            return None
        book = source.current_book_state
        if (book is None or book != self._historical_owner_book
                or book != venue._l2_book
                or source.current_book_generation != self._historical_owner_generation
                or not self._historical_owner_contiguous):
            return None
        age = self.virtual_clock_ms() - book.available_at_ms
        if not 0 <= age <= SIMULATION_ENTRY_BOOK_MAX_AGE_MS:
            return False
        if (self.robot_protection_coverage_roles()
                or venue.pending is not None or venue.active_protection is not None
                or venue.robot_limits or venue.robot_markets or venue.robot_stop is not None):
            return None
        if self.session.account.snapshot(
            as_of_ms=self.virtual_clock_ms(), mark_price=book.best_bid[0],
        ).position_quantity != 0:
            return None
        return True

    def historical_simulation_protection_health(self) -> bool | None:
        """Use the PAPER health policy on the private replay source and owner."""
        coverage = SimpleNamespace(
            is_healthy=self._historical_coverage_status,
            health=lambda: {
                "covered_symbols": (self.session.account.symbol,),
                "armed_symbols": (),
            },
        )
        return make_autopilot_protection_health(coverage, self)()

    def _historical_box_paired_exit(self):
        """Read the exact existing EXIT-1 and current protected lot from its owner."""
        venue = self.session.exchange
        plan = venue.active_protection
        if (not venue.account_quote_protection_enabled or plan is None
                or plan.entry.order_id != venue._historical_box_quote_order_id
                or venue.pending is not None
                or self._store.load_unresolved_paper_protection_obligations(self.account_id)):
            return None
        symbol = Symbol(self.session.account.symbol)
        active = self._store.load_active_paper_limits_for_account(self.account_id)
        if not active:
            return None
        trade = self._store.get_open_robot_trade_for_symbol(self.account_id, symbol)
        record = self._store.get_robot_candidate(trade.candidate_id) if trade else None
        owners = self._store.load_box_order_ownership(self._source_candidate_id)
        entry = self._store.get_paper_limit(plan.entry.order_id, self.account_id)
        order = active[0]
        if (len(active) != 1 or len(owners) != 2 or trade is None or trade.pattern != "IKIGAI_BOX"
                or record is None or record.status != "OPEN"
                or record.signal_snapshot.get("source_box_candidate_id") != self._source_candidate_id
                or entry is None or entry.status not in {"filled", "cancelled"}
                or not any(o.role == "ENTRY" and o.slot == 1 and o.order_id == entry.order_id for o in owners)
                or not any(o.role == "EXIT" and o.slot == 1 and o.order_id == order.order_id for o in owners)
                or order.symbol != symbol or order.side.name == plan.entry.side
                or order.price != trade.take_price or order.price != plan.take_price
                or order.quantity != entry.filled_quantity
                or trade.entry_quantity != entry.filled_quantity):
            raise SimulationExecutionNotConnected("historical BOX paired EXIT ownership mismatch")
        proof = self._store.prove_box_owned_position(self._source_candidate_id)
        key = PositionKey(self.account_id, Category.LINEAR, symbol, 0)
        position = self._store.get_position_projection(key)
        protection = self._store.get_protection_projection(key)
        if (proof.entry_quantity != entry.filled_quantity
                or proof.exit_quantity != order.filled_quantity
                or proof.remaining_quantity != order.quantity - order.filled_quantity
                or proof.remaining_quantity != plan.entry.quantity
                or position is None or position.quantity.value != proof.remaining_quantity
                or position.side is not (PositionSide.LONG if plan.entry.side == "BUY" else PositionSide.SHORT)
                or protection is None or protection.status != "confirmed_active"
                or protection.pending_command_id is not None
                or protection.stop_loss is None or protection.stop_loss != trade.stop_price
                or not (plan.stop_price <= protection.stop_loss < plan.take_price
                        if plan.entry.side == "BUY"
                        else plan.take_price < protection.stop_loss <= plan.stop_price)
                or protection.take_profit is not None):
            raise SimulationExecutionNotConnected("historical BOX paired EXIT exposure mismatch")
        return order, protection.stop_loss

    def observe_historical_protection_book(self, state: BookState, *, source_generation: int):
        """Native quote latch/resume; execution requires explicit venue opt-in.

        A direct quote observation alone is not a coverage or Admission proof.
        Without the opt-in the audit retains TRIGGERED obligations only.
        """
        self._require_open()
        if (
            self.session.exchange.execution_mode != "HISTORICAL_L2"
            or self.account_id.value != "simulation:" + self.session.account.simulation_run_id
            or getattr(self._store, "_allow_simulation_box_accounts", False) is not True
            or not isinstance(state, BookState)
            or state.symbol != self.session.account.symbol
            or type(source_generation) is not int or source_generation < 1
            or state.available_at_ms != self.virtual_clock_ms()
            or not 0 <= state.engine_at_ms <= state.available_at_ms
            or not state.bids or not state.asks
        ):
            raise SimulationExecutionNotConnected("historical quote owner evidence invalid")
        if self._causal_ingress is not None:
            if (state != self._causal_ingress.current_book_state
                    or source_generation != self._causal_ingress.current_book_generation):
                raise SimulationExecutionNotConnected("historical quote source mismatch")
        elif state != self.session.exchange._l2_book:
            raise SimulationExecutionNotConnected("historical quote was not delivered to venue")
        # Legacy trade-trigger receipts cannot settle a quote-owner obligation.
        self._historical_quote_owner_observed = True
        book = NormalizedOrderBook(
            symbol=Symbol(state.symbol),
            bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.bids),
            asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.asks),
            health=BookHealth.READY,
            received_at_ms=state.available_at_ms,
            available_depth=min(len(state.bids), len(state.asks)),
            source_generation=source_generation,
            source_sequence=state.sequence,
            source_update_id=state.update_id,
            source_event_at_ms=state.available_at_ms,
            source_matching_engine_cts_ms=state.engine_at_ms,
        )

        venue = self.session.exchange
        # PAPER processes the existing paired limit before quote protection.
        # Apply its receipt using the original EXIT-1 identity, never EXIT-0.
        paired_exit = self._historical_box_paired_exit()
        if paired_exit is not None:
            paired, stop_price = paired_exit
            fill = venue.execute_historical_box_paired_take(
                LimitRequest(paired.order_id.value, paired.side.name,
                             paired.quantity - paired.filled_quantity, paired.price),
                created_at_ms=paired.created_at_ms, stop_price=stop_price, book=state,
            )
            if fill is not None:
                self._apply_fill(fill, paired.order_id.value)
                self._monitor.process_authoritative_fill(state.symbol)

        def dispatch(obligation, *, now_ms, recovery_book):
            if not venue.account_quote_protection_enabled:
                return obligation
            # Only the single proven BOX impulse remainder may be retired by
            # the native aggregate-close owner. All other concurrent work stays blocked.
            pending = venue.pending
            if pending is not None:
                trade = self._store.get_robot_trade(obligation.trade_id)
                record = self._store.get_robot_candidate(trade.candidate_id) if trade else None
                order = self._store.get_paper_limit(pending.order_id, self.account_id)
                if (obligation.winning_leg != "STOP" or trade is None
                        or trade.pattern != "IKIGAI_BOX" or record is None
                        or record.signal_snapshot.get("source_box_candidate_id") != self._source_candidate_id
                        or venue.active_protection is None
                        or not self._historical_box_pending_owner_current(
                            record, order, protection_obligation=obligation)
                        or tuple(self._store.load_active_paper_limits_for_account(
                            self.account_id)) != (order,)):
                    return obligation

            def validate_book(symbol, candidate):
                if (candidate is None or candidate != book or symbol != book.symbol
                        or state.available_at_ms != self.virtual_clock_ms()
                        or venue._l2_book != state):
                    raise SimulationExecutionNotConnected("current venue quote required")
                return state.available_at_ms

            def execute(*, trading_account_id, symbol, side, quantity,
                        order_link_id, order_id, exec_id, book):
                validate_book(symbol, book)
                if (trading_account_id != self.account_id
                        or order_link_id != obligation.obligation_id
                        or order_id != obligation.order_id or exec_id != obligation.exec_id):
                    raise SimulationExecutionNotConnected("foreign protection execution")
                if pending is not None:
                    # dispatch_account_protection_obligation has now reserved EXIT-0
                    # and cancelled the owned ENTRY in the durable ledger.
                    cancelled = self._store.get_paper_limit(pending.order_id, self.account_id)
                    owners = self.order_ownership()
                    if (cancelled is None or cancelled.status != "cancelled"
                            or cancelled.updated_at_ms != now_ms
                            or cancelled.filled_quantity != quantity.value
                            or cancelled.quantity - cancelled.filled_quantity != pending.quantity
                            or cancelled.price != pending.limit_price or cancelled.side.name != pending.side
                            or owners.get(pending.order_id) != (self._source_candidate_id, "ENTRY")
                            or owners.get(order_id.value) != (self._source_candidate_id, "EXIT")
                            or self._store.load_active_paper_limits_for_account(self.account_id)):
                        raise SimulationExecutionNotConnected("native BOX cancellation not proven")
                    venue.reconcile_cancelled_historical_box_entry(
                        pending, filled_quantity=cancelled.filled_quantity, cancelled_at_ms=now_ms)
                receipt = venue.execute_account_protection_close(
                    order_id=order_id.value, exec_id=exec_id.value, side=side.name,
                    quantity=quantity.value, book=state,
                )
                self._apply_fill(receipt, order_id.value, execution_id=exec_id)

            def partial_reader(trade, **kwargs):
                return attest_account_wedge_partial_for_protection(self._store, trade, **kwargs)

            def finalize(record, trade, execution, *, now_ms):
                snapshot = self.session.account.snapshot(
                    as_of_ms=now_ms, mark_price=state.best_bid[0],
                )
                if snapshot.position_quantity != 0:
                    raise SimulationExecutionNotConnected("virtual exposure is not flat")
                return finalize_account_protection_obligation(
                    self._store, record, trade, execution, now_ms=now_ms,
                    entry_fees_reader=lambda row: robot_owned_entry_fees(self._store, row),
                    partial_reader=partial_reader,
                )

            return dispatch_account_protection_obligation(
                self._store, self.account_id, obligation, now_ms=now_ms,
                recovery_book=recovery_book, streamed_book=lambda _: None,
                market_executor=SimpleNamespace(validate_book=validate_book, execute=execute),
                partial_reader=partial_reader, finalize=finalize,
            )

        return evaluate_account_protection_crossing(
            self._store, self.account_id, state.symbol, book,
            event_id=f"{state.symbol}:{state.sequence}:{state.update_id}",
            received_at_ms=state.available_at_ms,
            position_key_for_symbol=lambda value: PositionKey(
                self.account_id, Category.LINEAR, Symbol(value), 0,
            ),
            dispatch=dispatch,
        )

    @property
    def can_admit(self) -> bool:
        """Whether the native one-symbol owner has completed its campaign."""
        self._require_open()
        if self._source_candidate_id is None:
            return True
        symbol = Symbol(self.session.account.symbol)
        if self._store.get_open_robot_trade_for_symbol(self.account_id, symbol) is not None:
            return False
        snapshot = self.session.account.snapshot(
            as_of_ms=self.virtual_clock_ms(), mark_price=self.session.last_committed_minute.close,
        )
        return (
            snapshot.position_quantity == 0
            and not self.session.exchange.robot_limits
            and not self.session.exchange.robot_markets
            and self.session.exchange.robot_stop is None
        )

    @property
    def current_candidate_id(self) -> str | None:
        """Read-only identity for the committed local replay journal."""
        return self._source_candidate_id

    @staticmethod
    def _virtual_stop_order_id(candidate_id: str) -> str:
        return "boxstop_" + hashlib.sha256(candidate_id.encode()).hexdigest()[:32]

    def order_ownership(self, *, include_virtual_stop: bool = False) -> dict[str, tuple[str, str]]:
        """Exact source campaign and role of each order in this isolated run."""
        owners: dict[str, tuple[str, str]] = {}
        for candidate_id in self._source_candidate_ids:
            items = [(item.order_id.value, item.role)
                     for item in self._store.load_box_order_ownership(candidate_id)]
            candidate = self._store.get_robot_candidate(candidate_id)
            if (candidate is not None
                    and candidate.signal_snapshot.get("pattern") in ("Falling Wedge", "Rising Wedge")):
                from terminal.application.triangle_impulse_entry import wedge_owned_order_identity_valid
                execution = candidate.robot_state.get("execution") or {}
                order_id = execution.get("limit_order_id")
                if isinstance(order_id, str) and order_id:
                    order = self._store.get_paper_limit(order_id, self.account_id)
                    if not wedge_owned_order_identity_valid(candidate, order, account=self.account_id):
                        raise SimulationExecutionNotConnected("unproven SIMULATION wedge order ownership")
                    items.append((order_id, "ENTRY"))
            # The virtual STOP receipt uses the same deterministic alias
            # as _synchronize_exchange, not the durable protection order ID.
            if include_virtual_stop:
                items.append((self._virtual_stop_order_id(candidate_id), "EXIT"))
            for order_id, role in items:
                owner = (candidate_id, role)
                if order_id in owners and owners[order_id] != owner:
                    raise ValueError("conflicting SIMULATION Box order ownership")
                owners[order_id] = owner
        return owners

    def ownership_roles(self) -> dict[str, str]:
        """All durable order roles across sequential campaigns in this run."""
        return {order_id: role for order_id, (_, role) in self.order_ownership().items()}

    def virtual_clock_ms(self) -> int:
        self._require_open()
        committed = self.session.virtual_time_ms
        if committed is None:
            raise RuntimeError("SIMULATION has no completed M1")
        if self._causal_ingress is not None:
            event = self._causal_ingress.clock_ms()
            return max(committed, event)
        if self.session.exchange.execution_mode == "HISTORICAL_L2":
            event = self._historical_event_clock_ms
            if event is not None:
                return max(committed, event)
        return committed

    def advance_historical_event_clock(self, at_ms: int) -> None:
        self._require_open()
        if self.session.exchange.execution_mode != "HISTORICAL_L2":
            raise SimulationExecutionNotConnected("event clock requires HISTORICAL_L2")
        if type(at_ms) is not int or at_ms < self.virtual_clock_ms():
            raise ValueError("historical Robot clock reversed or invalid")
        self._historical_event_clock_ms = at_ms

    def _tick_size_for(self, symbol: str) -> Decimal:
        if symbol != self.session.account.symbol:
            raise ValueError("cross-symbol SIMULATION Robot request")
        return self._tick_size

    def closed_m1_for_robot(self, symbol: str):
        self._tick_size_for(symbol)
        candle = self.session.last_committed_minute
        if candle is None:
            return None
        return {
            "time_ms": candle.end_ms - 60_000, "high": float(candle.high),
            "low": float(candle.low), "close": float(candle.close),
        }

    def market_book(self, symbol: str) -> NormalizedOrderBook | None:
        self._tick_size_for(symbol)
        if self._causal_ingress is not None:
            state = self._causal_ingress.current_book_state
            if state is None:
                return None
            now_ms = self.virtual_clock_ms()
            if state.symbol != symbol or state.available_at_ms > now_ms:
                raise SimulationExecutionNotConnected(
                    "causal L2 identity or event clock is invalid"
                )
            return NormalizedOrderBook(
                symbol=Symbol(symbol),
                bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.bids),
                asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.asks),
                health=BookHealth.READY,
                received_at_ms=state.available_at_ms,
                available_depth=min(len(state.bids), len(state.asks)),
                source_generation=self._causal_ingress.current_book_generation,
                source_sequence=state.sequence,
                source_update_id=state.update_id,
                source_event_at_ms=state.available_at_ms,
                source_matching_engine_cts_ms=state.engine_at_ms,
            )
        if self.session.exchange.execution_mode == "HISTORICAL_L2":
            state = self.session.exchange._l2_book
            now_ms = self.virtual_clock_ms()
            if state is None:
                return None
            if state.symbol != symbol or state.available_at_ms > now_ms:
                raise SimulationExecutionNotConnected("historical L2 book identity or time invalid")
            return NormalizedOrderBook(
                symbol=Symbol(symbol),
                bids=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.bids),
                asks=tuple(PriceLevel(Price(p), Quantity(q)) for p, q in state.asks),
                health=BookHealth.READY,
                received_at_ms=state.available_at_ms,
                available_depth=min(len(state.bids), len(state.asks)),
            )
        if self._historical_market is not None:
            now_ms = self.virtual_clock_ms()
            if not self._historical_market.start_ms <= now_ms < self._historical_market.end_ms:
                return None
            minute = next(
                (
                    item for item in reversed(self._historical_market.minutes)
                    if item.book.available_at_ms <= now_ms
                ),
                None,
            )
            if minute is None:
                return None
            state = minute.book
            if state.symbol != symbol or state.available_at_ms > now_ms:
                raise SimulationExecutionNotConnected(
                    "pinned historical L2 identity or causal time is invalid"
                )
            return NormalizedOrderBook(
                symbol=Symbol(symbol),
                bids=tuple(
                    PriceLevel(Price(price), Quantity(quantity))
                    for price, quantity in state.bids
                ),
                asks=tuple(
                    PriceLevel(Price(price), Quantity(quantity))
                    for price, quantity in state.asks
                ),
                health=BookHealth.READY,
                received_at_ms=state.available_at_ms,
                available_depth=min(len(state.bids), len(state.asks)),
            )

        # Legacy OHLC studies retain their existing deterministic model.  It is
        # deliberately unreachable from the pinned production-proof boundary.
        candle = self.session.last_committed_minute
        if candle is None:
            return None
        quantity = Quantity(Decimal("1000000000000"))
        price = Price(candle.close)
        return NormalizedOrderBook(
            symbol=Symbol(symbol), bids=(PriceLevel(price, quantity),),
            asks=(PriceLevel(price, quantity),), health=BookHealth.READY,
            received_at_ms=candle.end_ms, available_depth=1,
        )

    def _auto_market_preflight_required(self) -> bool:
        state = self._store.get_robot_autopilot_state(self.account_id)
        return state is not None and state.mode == "PAPER_AUTO"

    def market_preflight(self, request, identity):
        if (self._auto_market_preflight_required()
                and self._historical_admission_preflight is None):
            raise SimulationExecutionNotConnected(
                "historical PAPER_AUTO MARKET preflight unavailable"
            )
        if self._historical_admission_preflight is not None:
            result = self._historical_admission_preflight(request, identity)
            if type(getattr(result, "admitted", None)) is not bool:
                raise SimulationExecutionNotConnected(
                    "historical Admission preflight returned no authoritative decision"
                )
            return result
        return SimpleNamespace(
            admitted=True,
            normalized_quantity=request.volume.amount / request.sizing_reference_price,
        )

    def _market_order_id(self, command_id: str) -> str:
        for candidate in self._store.load_robot_candidates_by_status(
            self.account_id, ("APPROVED", "OPEN"),
        ):
            catchup = (candidate.robot_state or {}).get("execution", {}).get("box_catchup", {})
            for item in catchup.get("market_intents", ()):
                if item.get("command_id") == command_id:
                    return str(item["order_id"])
        raise RuntimeError("native Box MARKET identity is unavailable")

    def submit_market(self, request, identity):
        if (self._auto_market_preflight_required()
                and self._historical_admission_preflight is None):
            raise SimulationExecutionNotConnected(
                "historical PAPER_AUTO MARKET preflight unavailable"
            )
        order_id = self._market_order_id(identity.command_id.value)
        if order_id in self._completed_market_ids:
            return CommandResult(
                request.client_action_id.value, CommandResultStatus.COMPLETED,
                "completed", "historical next-open fill committed",
            )
        quantity = request.volume.amount / request.sizing_reference_price
        self.session.exchange.submit_robot_market(
            MarketRequest(order_id, request.side.name, quantity),
            submitted_at_ms=self.virtual_clock_ms(),
        )
        return CommandResult(
            request.client_action_id.value, CommandResultStatus.ACCEPTED_PENDING,
            "accepted_pending", "awaiting next closed historical M1",
        )

    def prepare_wedge_candidate(self, observation, *, source_only=False):
        """Freeze the Scanner snapshot, or retain the explicit execution-only path."""
        from copy import deepcopy
        from robot_state_machine import initialize_state
        from scanner_geometry_cursor import build_scanner_geometry_cursor_anchor
        from terminal.application.robot_reentry_adapter import proven_pattern_entry
        from terminal.application.robot_admission import (
            candidate_snapshot_sha256,
            _admit_scanner_candidate,
            RobotReentryAdmissionRequest,
        )
        from terminal.domain.models import Symbol

        self._require_open()
        if not self.can_admit:
            raise ValueError("SIMULATION symbol owner is busy")
        if self._source_candidate_id is not None:
            previous = self._store.get_robot_candidate(self._source_candidate_id)
            if previous is None or previous.status not in (
                "CLOSED", "INVALIDATED", "EXPIRED"
            ):
                raise ValueError("previous SIMULATION candidate is not terminal")
        now = self.virtual_clock_ms()
        if type(source_only) is not bool:
            raise TypeError("explicit source-only mode required")
        if source_only:
            scanner = self.session.wedge_scanner
            mode = self._store.get_robot_autopilot_state(self.account_id)
            if (scanner is None or observation not in scanner.observations
                    or observation.available_at_ms != now
                    or self.session.last_committed_minute is None
                    or self.session.last_committed_minute.end_ms != now
                    or mode is None or mode.mode != "PAPER_AUTO"):
                raise ValueError("Wedge source must be a committed PAPER_AUTO arrival")
        if (
            self.account_id.value != "simulation:" + observation.simulation_run_id
            or observation.symbol != self.session.account.symbol
            or observation.scanner_filter_approved is not True
            or observation.robot_geometry_ready is not True
            or not observation.formation_id
            or observation.available_at_ms != observation.source_candle_start_ms + 300_000
            or observation.available_at_ms > now
            or not isinstance(observation.scanner_geometry, dict)
            or not isinstance(observation.robot_geometry, dict)
        ):
            raise ValueError("invalid historical Wedge observation")

        snapshot = {
            "pattern": observation.pattern,
            "symbol": observation.symbol,
            "geometry": deepcopy(observation.scanner_geometry),
            "robot_geometry": deepcopy(observation.robot_geometry),
            "scanner_source_timeframe": "5",
            "scanner_source_candle_time_ms": observation.source_candle_start_ms,
            "robot_handoff_ready": True,
            "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                geometry_index=observation.robot_geometry["current_index"],
                source_candle_time_ms=observation.source_candle_start_ms,
                timeframe="1",
            ),
        }
        proof = proven_pattern_entry(snapshot, now_ms=now)
        if proof is None:
            raise ValueError("unproven historical Wedge")

        digest = candidate_snapshot_sha256(snapshot)
        if source_only:
            from robot_candidate_store import create_signal_snapshot, load_candidate
            from terminal.application.robot_admission import (
                historical_scanner_source_dir, isolated_historical_scanner_source,
            )
            from datetime import datetime, timezone

            directory = historical_scanner_source_dir(self._store)
            candidate_id = "simulation-scanner-" + digest
            if not isolated_historical_scanner_source(
                    self._store, directory, candidate_id, digest):
                raise ValueError("historical Scanner source directory is not private")
            if (directory / (candidate_id + ".json")).exists():
                envelope = load_candidate(candidate_id, store_dir=directory)
                if candidate_snapshot_sha256(envelope["signal_snapshot"]) != digest:
                    raise ValueError("historical Scanner source changed")
                return envelope
            return create_signal_snapshot(
                snapshot, timeframe="5", store_dir=directory, candidate_id=candidate_id,
                created_at=datetime.fromtimestamp(now / 1000, tz=timezone.utc).isoformat(),
            )
        candidate_id = "simulation-wedge-" + digest
        state, _ = initialize_state({
            "candidate_id": candidate_id,
            "status": "APPROVED",
            "timeframe": "1",
            "signal_snapshot": snapshot,
        })
        with self._store.robot_admission_transaction():
            row, created = _admit_scanner_candidate(
                candidate_id,
                candidate={
                    "status": "AVAILABLE",
                    "symbol": observation.symbol,
                    "timeframe": "5",
                    "signal_snapshot": snapshot,
                },
                trading_account_id=self.account_id,
                transaction_store=self._store,
                clock_ms=self.virtual_clock_ms,
                expected_snapshot_sha256=digest,
                mark_legacy_approved=False,
                reentry=RobotReentryAdmissionRequest(
                    campaign_id=candidate_id + "-campaign",
                    direction=proof.direction,
                    frozen_thesis_sha256=digest,
                    original_risk_budget_usdt=proof.risk_reservation_usdt,
                    reserved_risk_usdt=proof.risk_reservation_usdt,
                ),
            )
            if not created:
                raise ValueError("historical Wedge already admitted")
            self._store.save_robot_candidate_state(
                row.candidate_id,
                status="APPROVED",
                robot_state=state,
                expected_revision=row.state_revision,
                updated_at_ms=now,
            )
        self._source_candidate_id = candidate_id
        self._source_candidate_ids.append(candidate_id)
        return self._store.get_robot_candidate(candidate_id)

    def prepare_candidate(
        self, observation: IkigaiObservation, *,
        decision_time_ms: int | None = None,
        approved_at_ms: int | None = None,
        source_only: bool = False,
    ) -> BoxSimulationPreview:
        """Freeze a native BOX source; optionally defer admission to PAPER_AUTO.

        source_only is not an ALLOW, an order authorization or a replay shortcut.
        The default retains the explicitly execution-only regression behaviour.
        """
        self._require_open()
        if type(source_only) is not bool:
            raise TypeError("explicit source-only mode required")
        if source_only and (decision_time_ms is not None or approved_at_ms is not None):
            raise ValueError("PAPER_AUTO source cannot use forced historical admission")
        if self.session.ikigai_scanner is None:
            raise TypeError("native Ikigai Scanner SIMULATION session required")
        if not self.can_admit:
            raise ValueError("native symbol owner already has an active Box campaign")
        historical = decision_time_ms is not None or approved_at_ms is not None
        now_ms = self.virtual_clock_ms()
        if historical:
            if (
                type(decision_time_ms) is not int
                or type(approved_at_ms) is not int
                or not 0 <= decision_time_ms <= approved_at_ms <= now_ms
                or observation.available_at_ms > now_ms
            ):
                raise ValueError("invalid historical Box decision/admission times")
        else:
            # PAPER Scanner freezes a source from the last CLOSED source bar;
            # its decision_time_ms is that bar's OPEN, not its availability close.
            # Execution-only legacy callers retain the old timestamp so their
            # independent post-admission regression is not silently rewritten.
            decision_time_ms = (
                observation.available_at_ms
                - (300_000 if observation.timeframe == "5m" else 60_000)
                if source_only else observation.available_at_ms
            )
            approved_at_ms = observation.available_at_ms
        if source_only and (
            observation.available_at_ms != now_ms
            or observation.timeframe not in ("1m", "5m")
        ):
            raise ValueError("PAPER_AUTO source must arrive on its causal close")
        preview = self.session.preview_ikigai_grid(
            observation, self.terms,
            admission_at_ms=now_ms if historical else None,
        )
        formation = observation.formation
        source, _ = persist_ikigai_box_plan(
            self._store, preview.plan, planner_version="SIMULATOR_NATIVE_REUSE_V1",
            identity={
                "venue": "bybit", "market": "linear",
                "symbol": observation.symbol,
                "timeframe": observation.timeframe.removesuffix("m"),
                "direction": formation.direction,
                "a_time_ms": observation.source_a_ms,
                "b_time_ms": observation.source_b_ms,
            },
            decision_time_ms=decision_time_ms,
            anchor_a_price=Decimal(str(formation.anchor_start_price)),
            anchor_b_price=Decimal(str(formation.anchor_end_price)),
            frozen_f2618=Decimal(str(formation.fibonacci_2_618)),
            working_quantity=self.terms.working_quantity,
            tick_size=self.terms.tick_size,
            entry_fee_rate=self.terms.entry_fee_rate,
            target_fee_rate=self.terms.exit_fee_rate,
            stop_fee_rate=self.terms.exit_fee_rate,
            structural_stop=None, created_at_ms=approved_at_ms,
            trading_account_id=self.account_id,
        )
        if source_only:
            self._source_candidate_id = source.candidate_id
            if source.candidate_id not in self._source_candidate_ids:
                self._source_candidate_ids.append(source.candidate_id)
            return preview  # Source ONLY; PAPER_AUTO decision must be separate.
        from terminal.application.robot_admission import (
            _admit_box_plan_candidate,
            box_plan_admission_handle,
        )
        with self._store.robot_admission_transaction():
            _admit_box_plan_candidate(
                box_plan_admission_handle(source.candidate_id),
                database_path=None,
                clock_ms=lambda: approved_at_ms,
                transaction_store=self._store,
                expected_snapshot_sha256=source.snapshot_sha256,
                trading_account_id=self.account_id,
            )
        self._source_candidate_id = source.candidate_id
        if source.candidate_id not in self._source_candidate_ids:
            self._source_candidate_ids.append(source.candidate_id)
        return preview

    def arm_historical_paper_auto(self) -> None:
        """Enable only this run-private PAPER_AUTO state; never touch PAPER."""
        self._require_open()
        now = self.virtual_clock_ms()
        if (self._store.get_paper_account(self.account_id) is None
                or self._store.get_robot_runtime_state(self.account_id) is None
                or self.account_id.value != "simulation:" + self.session.account.simulation_run_id
                or getattr(self._store, "_allow_simulation_box_accounts", False) is not True):
            raise SimulationExecutionNotConnected("isolated PAPER_AUTO account unavailable")
        state = self._store.get_robot_autopilot_state(self.account_id)
        if state is None:
            state = self._store.initialize_robot_autopilot_state(
                self.account_id, updated_at_ms=0,
            )
        if state.mode == "PAPER_AUTO":
            return
        if state.mode != "OFF":
            raise SimulationExecutionNotConnected("historical PAPER_AUTO mode transition refused")
        self._store.update_robot_autopilot_state(
            self.account_id, mode="PAPER_AUTO", reason="historical-simulation",
            expected_version=state.version, updated_at_ms=now,
        )

    def _historical_box_candidate_fresh(self, symbol: str, snapshot: dict) -> bool | None:
        """Use the PAPER freshness predicate on the already committed Scanner bars."""
        import pattern_freshness

        scanner = self.session.ikigai_scanner
        if (scanner is None or symbol != self.session.account.symbol
                or snapshot.get("pattern") != "IKIGAI_BOX"):
            return None
        try:
            timeframe = str(snapshot["identity"]["timeframe"]) + "m"
            bars = scanner._bars[timeframe]
            source_open = snapshot["decision_time_ms"]
            interval = 300_000 if timeframe == "5m" else 60_000
            now = self.virtual_clock_ms()
            if (not bars or not any(c.start_ms == source_open for c in bars)
                    or bars[-1].end_ms > now):
                return None
            after = tuple({
                "closed": True, "timeframe": timeframe.removesuffix("m"),
                "time_ms": c.start_ms, "high": str(c.high),
                "low": str(c.low), "close": str(c.close),
            } for c in bars if c.start_ms >= source_open + interval)
            return pattern_freshness.pattern_candidate_fresh(
                snapshot, after, now_ms=now,
            )
        except (KeyError, ValueError, TypeError, ArithmeticError,
                pattern_freshness.PatternFreshnessError):
            return None

    def decide_staged_box_paper_auto(self, *, protection_healthy=None):
        """One canonical PAPER_AUTO arrival; a missing protection proof is WAIT."""
        from terminal.application.robot_autopilot_shadow import (
            SOURCE_BOX_PLAN, admit_arrived_auto_candidate,
            prepare_arrival_portfolio,
        )

        self._require_open()
        source_id = self.current_candidate_id
        if source_id is None:
            raise SimulationExecutionNotConnected("no historically frozen Box source")
        source = self._store.get_robot_candidate(source_id)
        if (source is None or source.trading_account_id != self.account_id
                or source.status != "BOX_PLAN_ONLY"
                or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"):
            raise SimulationExecutionNotConnected("historical Box source unproven")
        # No caller-supplied health callback may authorize an arrival.
        # The isolated, hash-pinned replay and actual owner-delivery proof are
        # evaluated by the same health gate as PAPER, not by a synthetic ALLOW.
        if protection_healthy is not None:
            raise SimulationExecutionNotConnected(
                "historical protection witness unavailable; arbitrary callback refused"
            )
        health = self.historical_simulation_protection_health
        prepared = prepare_arrival_portfolio(
            self._store_path, self.account_id, source=SOURCE_BOX_PLAN,
            candidate_ref=source_id, clock_ms=self.virtual_clock_ms,
            simulation_replay=True,
        )
        if prepared is None:
            return None
        try:
            return admit_arrived_auto_candidate(
                self._store, self.account_id, source=SOURCE_BOX_PLAN,
                candidate_ref=source_id, clock_ms=self.virtual_clock_ms,
                candidate_fresh=self._historical_box_candidate_fresh,
                protection_healthy=health, prepared_arrival=prepared,
                simulation_replay=True,
            )
        finally:
            prepared.close()

    def observe_closed_wedge_paper_auto(self):
        """Route new committed Wedge Scanner observations through canonical PAPER_AUTO."""
        from robot_state_machine import (
            initialize_state, replay_closed_candles, PHASE_EXPIRED_AT_APEX,
        )
        from terminal.application.robot_admission import (
            candidate_snapshot_sha256, historical_scanner_source_dir,
        )
        from terminal.application.robot_autopilot_shadow import (
            SOURCE_SCANNER, admit_arrived_auto_candidate, prepare_arrival_portfolio,
        )

        self._require_open()
        clock = self.virtual_clock_ms()
        scanner = self.session.wedge_scanner
        mode = self._store.get_robot_autopilot_state(self.account_id)
        if (scanner is None or self.session.last_committed_minute is None
                or self.session.last_committed_minute.end_ms != clock
                or mode is None or mode.mode != "PAPER_AUTO"):
            raise SimulationExecutionNotConnected("committed Wedge PAPER_AUTO arrival required")
        directory = historical_scanner_source_dir(self._store)
        results = []
        for observation in scanner.observations:
            if observation.available_at_ms != clock:
                continue
            if not self.can_admit:
                results.append((observation.formation_id, "WAIT", "SYMBOL_OWNED"))
                continue
            try:
                envelope = self.prepare_wedge_candidate(observation, source_only=True)
            except (ValueError, TypeError) as error:
                results.append((observation.formation_id, "SOURCE_REFUSED", type(error).__name__))
                continue
            source_id = envelope["candidate_id"]
            digest = candidate_snapshot_sha256(envelope["signal_snapshot"])

            def fresh(symbol, snapshot):
                # Exact source close: no later closed M1 exists. Reuse the
                # same initialize/replay/apex predicate as the PAPER owner.
                if (symbol != observation.symbol or self.virtual_clock_ms() != clock
                        or candidate_snapshot_sha256(snapshot) != digest):
                    return None
                state, _ = initialize_state({
                    "status": "APPROVED", "timeframe": "1", "signal_snapshot": snapshot,
                })
                replayed, _ = replay_closed_candles(snapshot, state, ())
                return replayed.get("phase") != PHASE_EXPIRED_AT_APEX

            prepared = prepare_arrival_portfolio(
                self._store_path, self.account_id, source=SOURCE_SCANNER,
                candidate_ref=source_id, candidate_store_dir=directory,
                clock_ms=self.virtual_clock_ms, simulation_replay=True,
            )
            if prepared is None:
                raise SimulationExecutionNotConnected("historical Scanner arrival not evaluated")
            try:
                decision = admit_arrived_auto_candidate(
                    self._store, self.account_id, source=SOURCE_SCANNER,
                    candidate_ref=source_id, candidate_store_dir=directory,
                    clock_ms=self.virtual_clock_ms, candidate_fresh=fresh,
                    protection_healthy=self.historical_simulation_protection_health,
                    prepared_arrival=prepared, simulation_replay=True,
                )
            finally:
                prepared.close()
            if decision is None:
                raise SimulationExecutionNotConnected("historical Scanner arrival not evaluated")
            results.append((observation.formation_id, decision.result.outcome,
                            decision.result.reason_code))
            if decision.candidate_created:
                self._source_candidate_id = decision.candidate.candidate_id
                self._source_candidate_ids.append(self._source_candidate_id)
                self._drive_robot()
                self._synchronize_exchange()
        return tuple(results)

    def observe_closed_box_paper_auto(self, *, protection_healthy=None):
        """Route every NEW committed BOX source through actual PAPER_AUTO.

        Call after each successful session.step(M1). No caller-chosen pattern,
        formation ID, approval time or ALLOW is accepted. A refused, invalid
        or occupied candidate never becomes a virtual exchange order.
        """
        self._require_open()
        if protection_healthy is not None:
            raise SimulationExecutionNotConnected(
                "historical protection witness unavailable; arbitrary callback refused"
            )
        clock = self.virtual_clock_ms()
        scanner = self.session.ikigai_scanner
        if scanner is None or self.session.last_committed_minute is None:
            raise SimulationExecutionNotConnected("committed native Box Scanner required")
        if self.session.last_committed_minute.end_ms != clock:
            raise SimulationExecutionNotConnected("historical closed-M1 clock diverged")
        state = self._store.get_robot_autopilot_state(self.account_id)
        if state is None or state.mode != "PAPER_AUTO":
            raise SimulationExecutionNotConnected("historical PAPER_AUTO not armed")
        fresh = tuple(
            observation for observation in scanner.observations
            if observation.available_at_ms == clock
        )
        results = []
        for observation in fresh:
            if not self.can_admit:
                results.append((observation.formation_id, "WAIT", "SYMBOL_OWNED"))
                continue
            try:
                self.prepare_candidate(observation, source_only=True)
            except (ValueError, TypeError) as error:
                # A non-admissible source never becomes an approved candidate.
                results.append((observation.formation_id, "SOURCE_REFUSED", type(error).__name__))
                continue
            decision = self.decide_staged_box_paper_auto(
                protection_healthy=protection_healthy,
            )
            if decision is None:
                raise SimulationExecutionNotConnected(
                    "historical PAPER_AUTO arrival not evaluated"
                )
            results.append((
                observation.formation_id,
                decision.result.outcome,
                decision.result.reason_code,
            ))
            if decision.candidate_created:
                self._drive_robot()
                self._synchronize_exchange()
        return tuple(results)

    def admit(
        self, observation: IkigaiObservation, *,
        decision_time_ms: int | None = None,
        approved_at_ms: int | None = None,
    ) -> BoxSimulationPreview:
        preview = self.prepare_candidate(
            observation, decision_time_ms=decision_time_ms,
            approved_at_ms=approved_at_ms,
        )
        self._drive_robot()
        self._synchronize_exchange()
        return preview

    def _simulation_impulse_instrument(self, record):
        from types import SimpleNamespace
        from terminal.application.normalization import floor_to_step

        if record.trading_account_id != self.account_id:
            raise ValueError("foreign SIMULATION candidate")

        book = self.market_book(record.symbol.value)
        if book is None or not book.bids or not book.asks:
            return None

        terms = self.terms
        price = max(book.bids[0].price.value, book.asks[0].price.value)
        if price <= 0:
            return None

        quantity = floor_to_step(
            min(terms.working_quantity, terms.maximum_notional_usdt / price),
            terms.quantity_step,
        )
        if quantity < terms.minimum_quantity:
            return None

        return SimpleNamespace(
            tick_size=terms.tick_size,
            quantity_step=terms.quantity_step,
            min_order_quantity=terms.minimum_quantity,
            max_order_quantity=quantity,
            min_price=terms.tick_size,
            max_price=terms.maximum_notional_usdt / terms.minimum_quantity,
            min_notional_value=Decimal("0"),
        )

    def _simulation_impulse_daily_gate(self, now_ms):
        """Daily-loss gate facts from this run's own real ledger facts.

        The PAPER owner reads the PAPER equity journal; the isolated
        SIMULATION account has none, so the same canonical gate constructor
        receives facts built from the virtual ledger's real snapshot under
        the reader's isolation guard (flat, no committed fills): the
        day-start baseline is the initial deposit and current equity is the
        real balance. Unproven facts stay unavailable and the shared
        account_risk_limit refuses; nothing is fabricated.
        """
        import os

        from terminal.application.paper_daily_equity import PaperDailyEquityFacts, msk_day_start_ms
        from terminal.application.robot_autopilot import daily_loss_gate_enabled, daily_loss_gate_facts

        business_date, day_start_ms = msk_day_start_ms(now_ms)
        snapshot = self.session.account.snapshot(as_of_ms=now_ms)
        baseline = current = change = change_pct = None
        available = False
        reason = "SIMULATION_ACCOUNT_UNAVAILABLE"
        if snapshot.initial_balance > 0 and snapshot.balance > 0 and snapshot.equity > 0:
            baseline = snapshot.initial_balance
            current = snapshot.equity
            change = current - baseline
            change_pct = change / baseline * Decimal(100)
            available = True
            reason = None
        equity = PaperDailyEquityFacts(
            self.account_id.value, business_date, day_start_ms, now_ms,
            baseline, current, change, change_pct, available, reason)
        return daily_loss_gate_facts(equity, (), enabled=daily_loss_gate_enabled(os.environ))

    def _simulation_impulse_risk(self, store, account, *, now_ms, daily_marks):
        self._require_open()
        venue = self.session.exchange
        if (
            store is not self._store
            or account != self.account_id
            or venue.execution_mode != "HISTORICAL_L2"
            or self._causal_ingress is None
            or now_ms != self.virtual_clock_ms()
            or daily_marks is not None
            or self.session.account.fills
            or venue.pending is not None
            or venue.active_protection is not None
            or venue.robot_limits
            or venue.robot_markets
            or venue.robot_stop is not None
            or store.load_active_paper_limits_for_account(account)
        ):
            return None, None

        snapshot = self.session.account.snapshot(as_of_ms=now_ms)
        if (
            snapshot.position_quantity != 0
            or not snapshot.balance.is_finite()
            or snapshot.balance <= 0
        ):
            return None, None

        from terminal.application.ikigai_box_first_grid import (
            simulation_box_impulse_account_limit_and_portfolio,
        )

        # One canonical risk decision with the PAPER owner: the same
        # read_account_facts obligations and account_risk_limit; only the
        # daily gate facts come from this run's isolated real ledger. The
        # explicit SIMULATION terms.maximum_loss_usdt is a plan-level
        # research assumption and no longer substitutes for the account
        # risk calculation.
        return simulation_box_impulse_account_limit_and_portfolio(
            self._store, self.account_id, now_ms=now_ms,
            daily_gate=self._simulation_impulse_daily_gate(now_ms),
        )

    def _submit_simulation_impulse_intent(self, committed, *, intent_key="box_impulse_intent",
                                          quote_eligible=None) -> None:
        """Project one durable native intent into the isolated virtual venue."""
        try:
            intent = committed.robot_state["execution"][intent_key]
            side = {"Buy": "BUY", "Sell": "SELL"}[intent["side"]]
            request = ProtectedLimitRequest(
                LimitRequest(
                    order_id=intent["order_id"], side=side,
                    quantity=Decimal(intent["quantity"]),
                    limit_price=Decimal(intent["price"]),
                ),
                stop_price=Decimal(intent["stop_price"]),
                take_price=Decimal(intent["take_price"]),
            )
            decision = intent["decision_ms"]
            expires = intent["expires_at_ms"]
        except (KeyError, TypeError, ValueError, ArithmeticError) as error:
            raise SimulationExecutionNotConnected(
                "durable SIMULATION Box intent is invalid"
            ) from error
        if (type(decision) is not int or type(expires) is not int
                or decision != self.virtual_clock_ms() or expires < decision):
            raise SimulationExecutionNotConnected(
                "durable SIMULATION Box intent clock is invalid"
            )
        venue = self.session.exchange
        if venue.account_quote_protection_enabled and not callable(quote_eligible):
            raise SimulationExecutionNotConnected("quote-owner entry requires original source gate")
        if quote_eligible is not None and not venue.account_quote_protection_enabled:
            raise SimulationExecutionNotConnected("historical quote entry requires quote owner")
        venue.submit_protected_limit(request, submitted_at_ms=decision)
        if quote_eligible is not None:
            venue.arm_historical_quote_entry(
                request.entry.order_id, expires_at_ms=expires, quote_eligible=quote_eligible,
                retain_box_partial=intent_key == "box_impulse_intent")
            return
        if intent_key == "wedge_impulse_intent":
            receipt = venue.match_historical_wedge_submission(
                request.entry.order_id)
            if receipt is not None:
                fill, event = receipt
                self.after_historical_events(
                    (fill,), (event,), drive=False,
                )
                if venue.pending is not None:
                    raise SimulationExecutionNotConnected(
                        "historical Wedge remainder was not retired")
                return
        venue.set_historical_entry_expiry(
            request.entry.order_id, expires_at_ms=expires,
        )

    def _commit_simulation_impulse(self, observer, record, ready_epoch):
        from terminal.application.ikigai_box_first_grid import (
            commit_simulation_box_impulse_entry,
        )

        def reject(reason):
            print("SIMULATION_IMPULSE_REFUSAL", reason)
            return False

        if record.trading_account_id != self.account_id:
            return reject("ACCOUNT")
        runtime = self._store.get_robot_runtime_state(self.account_id)
        if (runtime is None or runtime.version != ready_epoch
                or runtime.mode != "ROBOT_RUNNING"
                or runtime.recovery_status != "READY"):
            return reject("READY")
        if not observer.pin_box_recent_for_entry(record):
            return reject("PIN")
        retained = False
        try:
            instrument = self._simulation_impulse_instrument(record)
            if instrument is None:
                return reject("INSTRUMENT")
            reasons = []
            committed = commit_simulation_box_impulse_entry(
                self._store, account=self.account_id,
                candidate_id=record.candidate_id,
                expected_revision=record.state_revision,
                expected_ready_version=ready_epoch,
                get_receipt=observer.get_pinned_box_recent,
                get_book=self.market_book,
                instrument=instrument,
                coverage_ready=self._simulation_entry_coverage_ready,
                clock_ms=self.virtual_clock_ms,
                max_book_age_ms=DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS,
                risk_reader=self._simulation_impulse_risk,
                rejection=reasons,
            )
            if committed is None:
                return reject(reasons)
            if self.session.exchange.account_quote_protection_enabled:
                self._submit_simulation_impulse_intent(
                    committed, quote_eligible=lambda state: self._historical_box_quote_eligible(
                        observer, committed.candidate_id, ready_epoch, state))
                self._historical_box_entry_observer = observer
                retained = True
            else:
                self._submit_simulation_impulse_intent(committed)
            print(
                "SIMULATION_IMPULSE_ENTRY_COMMITTED",
                committed.robot_state["execution"]["box_impulse_intent"],
            )
            return True
        finally:
            if not retained:
                observer.release_box_entry_pin()

    def _commit_simulation_wedge(
        self, record, ready_epoch, *, instrument,
        get_pinned_receipt, coverage_ready, rejection=None,
    ):
        from terminal.application.triangle_impulse_entry import (
            commit_simulation_wedge_impulse_entry,
        )
        from terminal.exchange.events import InstrumentSnapshot

        self._require_open()
        if (
            record.trading_account_id != self.account_id
            or record.signal_snapshot.get("pattern")
                not in ("Falling Wedge", "Rising Wedge")
            or not isinstance(instrument, InstrumentSnapshot)
            or instrument.symbol != self.session.account.symbol
            or instrument.category is not Category.LINEAR
            or instrument.tick_size != self._tick_size
        ):
            raise SimulationExecutionNotConnected(
                "SIMULATION Wedge context mismatch"
            )

        return commit_simulation_wedge_impulse_entry(
            self._store,
            account=self.account_id,
            candidate_id=record.candidate_id,
            expected_revision=record.state_revision,
            expected_ready_version=ready_epoch,
            get_pinned_receipt=get_pinned_receipt,
            get_book=self.market_book,
            coverage_ready=coverage_ready,
            tick_size=self._tick_size,
            clock_ms=self.virtual_clock_ms,
            create_entry=lambda request: self._executor.create_wedge_entry(
                request, store=self._store, instrument=instrument,
            ),
            risk_reader=self._simulation_impulse_risk,
            rejection=rejection,
        )

    def _historical_quote_source_current(self, state):
        """Modeled source continuity, never live transport authority."""
        source = self._causal_ingress
        previous = self._historical_owner_book
        venue = self.session.exchange
        if (source is None or source.continuity_failed
                or self._historical_protection_ingress.continuity_failed
                or state != source.current_book_state
                or previous is None or previous != venue._l2_book
                or self._historical_owner_generation != source.current_book_generation
                or state.update_id != previous.update_id + 1
                or state.sequence <= previous.sequence
                or state.available_at_ms != self.virtual_clock_ms()):
            return False
        mode = self._store.get_robot_autopilot_state(self.account_id)
        return not (mode is not None and mode.mode == "PAPER_AUTO"
                    and source.current_pinned_book_sha256 is None)

    def _historical_box_quote_eligible(self, observer, candidate_id, ready_epoch, state):
        from terminal.application.ikigai_box_first_grid import (
            _box_impulse_entry_window_valid_for_account, box_impulse_event_price_valid,
        )

        if not self._historical_quote_source_current(state):
            return False
        runtime = self._store.get_robot_runtime_state(self.account_id)
        record = self._store.get_robot_candidate(candidate_id)
        pending = self.session.exchange.pending
        if (runtime is None or runtime.version != ready_epoch
                or runtime.mode != "ROBOT_RUNNING" or runtime.recovery_status != "READY"
                or record is None or record.trading_account_id != self.account_id
                or record.status not in {"APPROVED", "OPEN"} or pending is None
                or self._store.robot_symbol_quarantine_candidate_ids(
                    self.account_id, record.symbol)):
            return False
        order = self._store.get_paper_limit(pending.order_id, self.account_id)
        if not self._historical_box_pending_owner_current(record, order):
            return False
        if order.filled_quantity:
            from terminal.application.robot_protection_owner import robot_protection_crossing_leg

            key = PositionKey(self.account_id, Category.LINEAR, record.symbol, 0)
            protection = self._store.get_protection_projection(key)
            side = PositionSide.LONG if pending.side == "BUY" else PositionSide.SHORT
            exit_price = state.best_bid[0] if side is PositionSide.LONG else state.best_ask[0]
            if robot_protection_crossing_leg(
                side, protection.stop_loss, protection.take_profit, exit_price,
            ) is not None:
                return False  # protection wins over adding exposure on this quote
        now = self.virtual_clock_ms()
        return (
            _box_impulse_entry_window_valid_for_account(
                record, order, account=self.account_id, ready_version=ready_epoch,
                event_ms=state.available_at_ms, now_ms=now)
            and observer.box_impulse_source_current(record)
            and box_impulse_event_price_valid(record, self.market_book(state.symbol))
        )

    def _historical_box_pending_owner_current(self, record, order, *, protection_obligation=None):
        """Prove the exact remaining ENTRY and protected cumulative native exposure."""
        venue = self.session.exchange
        pending, active = venue.pending, venue.active_protection
        source_id = record.signal_snapshot.get("source_box_candidate_id")
        if (record.trading_account_id != self.account_id or pending is None
                or pending.order_id != venue._historical_box_quote_order_id
                or order is None or order.status not in {"open", "partially_filled"}
                or order.order_id.value != pending.order_id
                or order.quantity - order.filled_quantity != pending.quantity
                or order.price != pending.limit_price or order.side.name != pending.side
                or self.order_ownership().get(pending.order_id) != (source_id, "ENTRY")):
            return False
        if order.filled_quantity == 0:
            return record.status == "APPROVED" and order.status == "open" and active is None
        if (record.status != "OPEN" or order.status != "partially_filled"
                or active is None or active.entry.order_id != pending.order_id
                or active.entry.quantity != order.filled_quantity):
            return False
        proof = self._store.prove_box_owned_position(source_id)
        key = PositionKey(self.account_id, Category.LINEAR, record.symbol, 0)
        position = self._store.get_position_projection(key)
        protection = self._store.get_protection_projection(key)
        trade = self._store.get_open_robot_trade_for_symbol(self.account_id, record.symbol)
        side = PositionSide.LONG if pending.side == "BUY" else PositionSide.SHORT
        return (
            proof.entry_quantity == proof.remaining_quantity == order.filled_quantity
            and trade is not None and trade.candidate_id == record.candidate_id
            and trade.entry_quantity == order.filled_quantity
            and position is not None and position.side is side
            and position.quantity.value == order.filled_quantity
            and protection is not None and protection.status == "confirmed_active"
            and protection.pending_command_id is None and protection.stop_loss is not None
            and protection.stop_loss == trade.stop_price
            and tuple(self._store.load_unresolved_paper_protection_obligations(self.account_id))
                == (() if protection_obligation is None else (protection_obligation,))
            and tuple(owner.role for owner in self._store.load_box_order_ownership(source_id)) == ("ENTRY",)
        )

    def _historical_wedge_quote_eligible(self, observer, candidate_id, ready_epoch, state):
        """Modeled source/owner eligibility, never live transport authority."""
        from terminal.application.triangle_impulse_entry import wedge_owned_order_identity_valid

        if not self._historical_quote_source_current(state):
            return False
        venue = self.session.exchange
        runtime = self._store.get_robot_runtime_state(self.account_id)
        record = self._store.get_robot_candidate(candidate_id)
        if (runtime is None or runtime.version != ready_epoch
                or runtime.mode != "ROBOT_RUNNING" or runtime.recovery_status != "READY"
                or record is None or record.trading_account_id != self.account_id
                or record.status != "APPROVED" or venue.pending is None):
            return False
        order = self._store.get_paper_limit(venue.pending.order_id, self.account_id)
        if (not wedge_owned_order_identity_valid(record, order, account=self.account_id)
                or order.status != "open" or order.filled_quantity != 0):
            return False
        return observer.wedge_impulse_event_valid(
            record, self.market_book(state.symbol), ready_version=ready_epoch,
            now_ms=self.virtual_clock_ms())

    def _release_retired_historical_wedge_pin(self):
        observer = self._historical_wedge_entry_observer
        if observer is not None and self.session.exchange.pending is None:
            self._historical_wedge_entry_observer = None
            observer.release_wedge_entry_pin()

    def _release_retired_historical_box_pin(self):
        observer = self._historical_box_entry_observer
        if observer is not None and self.session.exchange.pending is None:
            self._historical_box_entry_observer = None
            observer.release_box_entry_pin()

    def _dispatch_simulation_wedge(self, observer, record, ready_epoch):
        if self._instrument is None or record.trading_account_id != self.account_id:
            return False
        if not observer.pin_wedge_recent_for_entry(record):
            return False
        retained = False
        try:
            reasons = []
            committed = self._commit_simulation_wedge(
                record, ready_epoch, instrument=self._instrument,
                get_pinned_receipt=observer.get_pinned_wedge_recent,
                coverage_ready=self._simulation_entry_coverage_ready,
                rejection=reasons,
            )
            if committed is None:
                print("SIMULATION_WEDGE_REFUSAL", reasons)
                return False
            self._source_candidate_id = committed.candidate_id
            if committed.candidate_id not in self._source_candidate_ids:
                self._source_candidate_ids.append(committed.candidate_id)
            if self.session.exchange.account_quote_protection_enabled:
                self._submit_simulation_impulse_intent(
                    committed, intent_key="wedge_impulse_intent",
                    quote_eligible=lambda state: self._historical_wedge_quote_eligible(
                        observer, committed.candidate_id, ready_epoch, state))
                self._historical_wedge_entry_observer = observer
                retained = True
            else:
                self._submit_simulation_impulse_intent(
                    committed, intent_key="wedge_impulse_intent")
            return True
        finally:
            if not retained:
                observer.release_wedge_entry_pin()

    def create_passive_flow_driver(self, ingress, *, history=None):
        """Bind the native observer to the isolated protected execution port."""
        self._require_open()
        from research.simulator_v2.simulation_flow_driver import SimulationFlowDriver

        if ingress.symbol != self.session.account.symbol:
            raise ValueError("SIMULATION flow symbol mismatch")

        if self._causal_ingress is not None and self._causal_ingress is not ingress:
            raise ValueError("SIMULATION causal ingress is already bound")
        self._causal_ingress = ingress

        def select_candidate_ids(*args, **kwargs):
            return tuple(
                record.candidate_id
                for record in self._store.load_robot_candidates(self.account_id)
                if record.status == "APPROVED"
                and (
                    (record.signal_snapshot.get("pattern") == "IKIGAI_BOX"
                     and (record.robot_state or {}).get("phase") == "BOX_ENTRY_READY")
                    or (self._instrument is not None
                        and record.signal_snapshot.get("pattern")
                        in ("Falling Wedge", "Rising Wedge"))
                )
                and not (record.robot_state or {}).get("execution")
            )

        driver = SimulationFlowDriver(
            ingress, self._store_path,
            select_candidate_ids=select_candidate_ids,
            box_capture_path=self._store_path.parent / "simulation-flow",
            simulation_account=self.account_id,
            history=history,
            wedge_owner_gate=(
                None if self._instrument is None else
                lambda record, epoch: self._dispatch_simulation_wedge(
                    driver.observer, record, epoch)
            ),
            owner_gate=lambda record, epoch: self._commit_simulation_impulse(
                driver.observer, record, epoch),
        )
        return driver

    def _drive_robot(self) -> None:
        def fingerprint():
            candidates = self._store.load_robot_candidates(self.account_id)
            limits = self._store.load_active_paper_limits(
                self.account_id, Symbol(self.session.account.symbol),
            )
            key = PositionKey(
                self.account_id, Category.LINEAR,
                Symbol(self.session.account.symbol), 0,
            )
            position = self._store.get_position_projection(key)
            protection = self._store.get_protection_projection(key)
            return (
                tuple((item.candidate_id, item.status, item.state_revision)
                      for item in candidates),
                tuple((item.order_id.value, item.status, item.filled_quantity)
                      for item in limits),
                position.version if position else None,
                protection.version if protection else None,
                len(self.session.exchange.events),
            )
        for _ in range(16):
            before = fingerprint()
            advanced = self._monitor.tick()
            if not advanced or fingerprint() == before:
                return
        raise RuntimeError("native Robot did not settle within bounded tick budget")

    def _apply_fill(
        self, fill: VirtualFill, order_id: str, *, execution_id: ExecutionId | None = None,
    ) -> None:
        if (fill.simulation_run_id != self.session.account.simulation_run_id
                or fill.symbol != self.session.account.symbol):
            raise SimulationExecutionNotConnected("foreign SIMULATION execution receipt")
        if (self.session.exchange.execution_mode == "HISTORICAL_L2"
                and fill.virtual_time_ms > self.virtual_clock_ms()):
            raise SimulationExecutionNotConnected("historical execution clock mismatch")
        execution = Execution(
            ExecutionDedupKey(
                self.account_id, Category.LINEAR,
                execution_id or ExecutionId(
                    "simulation-" + hashlib.sha256(fill.fill_id.encode()).hexdigest()
                ),
            ),
            OrderId(order_id), Symbol(fill.symbol),
            OrderSide.BUY if fill.side == "BUY" else OrderSide.SELL,
            Price(fill.price), Quantity(fill.quantity), fill.fee,
            fill.virtual_time_ms,
        )
        existing = self._store.get_execution(execution.dedup_key)
        if existing is not None:
            if existing != execution:
                raise ImmutableExecutionConflict(
                    "execution identity already exists with different immutable evidence"
                )
            return
        key = PositionKey(
            self.account_id, Category.LINEAR, Symbol(fill.symbol), 0,
        )
        current = self._store.get_position_projection(key)
        prior_signed = Decimal(0)
        prior_average = None
        realized = accumulated_fee = Decimal(0)
        expected_version = None
        if current is not None:
            prior_signed = current.quantity.value * (
                Decimal(1) if current.side is PositionSide.LONG
                else Decimal(-1) if current.side is PositionSide.SHORT else Decimal(0)
            )
            prior_average = current.average_entry.value if current.average_entry else None
            realized = current.realized_pnl
            accumulated_fee = current.accumulated_fee
            expected_version = current.version
        signed = fill.quantity if fill.side == "BUY" else -fill.quantity
        if not prior_signed or prior_signed * signed > 0:
            next_signed = prior_signed + signed
            average = (
                (prior_average or Decimal(0)) * abs(prior_signed)
                + fill.price * fill.quantity
            ) / abs(next_signed)
        else:
            if fill.quantity > abs(prior_signed):
                raise ValueError("native Robot receipt would reverse SIMULATION position")
            direction = Decimal(1) if prior_signed > 0 else Decimal(-1)
            realized += (fill.price - prior_average) * fill.quantity * direction
            next_signed = prior_signed + signed
            average = prior_average if next_signed else None
        accumulated_fee += fill.fee
        side = (
            PositionSide.LONG if next_signed > 0 else
            PositionSide.SHORT if next_signed < 0 else PositionSide.FLAT
        )
        projection = PositionProjectionUpdate(
            key, side, Quantity(abs(next_signed)),
            Price(average) if average is not None else None,
            realized, accumulated_fee,
            Notional(abs(next_signed) * (average or Decimal(0))),
            "synced", expected_version, fill.virtual_time_ms,
        )
        limit = self._store.get_paper_limit(order_id, self.account_id)
        if limit is None:
            self._store.apply_execution_once(execution, projection)
            self._completed_market_ids.add(order_id)
        else:
            self._store.apply_paper_limit_execution_once(
                OrderId(order_id), execution, projection,
                updated_at_ms=fill.virtual_time_ms,
            )

    def _register_partial_catchup_stop_trade(self, fill, position, protection):
        """Materialize only proven entry economics when STOP wins before OPEN.

        Native MARKET catch-up is synchronous in the coordinator, but our
        OHLC exchange commits one queued MARKET per subsequent minute. STOP
        can therefore preempt an unfinished catch-up. Do not complete pending
        entries, recalculate STOP or create new TAKE orders to get an OPEN row.
        """
        reason = "native Robot partial catch-up STOP ownership unproven"
        source_id = self._source_candidate_id
        symbol = Symbol(self.session.account.symbol)
        if (
            source_id is None or position is None or protection is None
            or protection.status != "confirmed_active"
            or protection.pending_command_id is not None
            or protection.stop_loss is None
            or position.side not in (PositionSide.LONG, PositionSide.SHORT)
            or fill.symbol != symbol.value
            or fill.simulation_run_id != self.session.account.simulation_run_id
            or fill.virtual_time_ms != self.virtual_clock_ms()
            or fill.fill_id != self._virtual_stop_order_id(source_id) + "_fill"
            or fill.quantity != position.quantity.value
            or fill.side != ("SELL" if position.side is PositionSide.LONG else "BUY")
            or (position.side is PositionSide.LONG and fill.price > protection.stop_loss)
            or (position.side is PositionSide.SHORT and fill.price < protection.stop_loss)
        ):
            raise SimulationExecutionNotConnected(reason)
        candidates = [
            record for record in self._store.load_robot_candidates_for_symbol(
                self.account_id, symbol,
            )
            if record.status in {"APPROVED", "OPEN"}
        ]
        if len(candidates) != 1:
            raise SimulationExecutionNotConnected(reason)
        record = candidates[0]
        state = record.robot_state or {}
        execution = state.get("execution") or {}
        catchup = execution.get("box_catchup") or {}
        market_ids = execution.get("market_order_ids") or []
        market_slots = catchup.get("market_slots") or []
        if (
            record.status != "APPROVED"
            or record.signal_snapshot.get("pattern") != "IKIGAI_BOX"
            or record.signal_snapshot.get("source_box_candidate_id") != source_id
            or state.get("phase") != "BOX_ENTRY_READY"
            or state.get("direction") != position.side.name
            or execution.get("entry_mode") != "BOX_CATCHUP"
            or execution.get("box_ownership_ready") is not True
            or not execution.get("box_first_fill_protection")
            or not isinstance(market_ids, list) or not isinstance(market_slots, list)
            or not 1 < len(market_ids) == len(market_slots) <= 4
            or len(set(market_ids)) != len(market_ids)
            or len(set(market_slots)) != len(market_slots)
            or any(type(slot) is not int or not 1 <= slot <= 4 for slot in market_slots)
        ):
            raise SimulationExecutionNotConnected(reason)
        source = self._monitor._box_source(record, execution)
        owners = self._store.load_box_order_ownership(source.candidate_id)
        owned_entries = {(item.slot, item.order_id.value) for item in owners
                         if item.role == "ENTRY"}
        if not set(zip(market_slots, market_ids)) <= owned_entries:
            raise SimulationExecutionNotConnected(reason)
        proof = self._store.prove_box_owned_position(source.candidate_id)
        filled_market = set(market_ids) & self._completed_market_ids
        if (
            not filled_market or filled_market == set(market_ids)
            or proof.entry_quantity <= 0 or proof.exit_quantity != 0
            or proof.remaining_quantity != fill.quantity
            or proof.position_version != position.version
            or proof.average_entry is None or position.average_entry is None
            or proof.average_entry != position.average_entry.value
            or proof.first_execution_at_ms is None
            or proof.last_execution_at_ms is None
            or proof.last_execution_at_ms >= fill.virtual_time_ms
            or any((proof.entry_by_slot[slot - 1] > 0) != (order_id in filled_market)
                   for slot, order_id in zip(market_slots, market_ids))
        ):
            raise SimulationExecutionNotConnected(reason)
        plan = source.signal_snapshot["plan"]
        quantities = plan.get("limit_quantities")
        if not isinstance(quantities, list) or len(quantities) != 4:
            raise SimulationExecutionNotConnected(reason)
        planned = sum((Decimal(str(item)) for item in quantities), Decimal(0))
        take = Decimal(str(plan["take_price"]))
        if (
            not planned.is_finite() or planned <= 0 or proof.entry_quantity > planned
            or not take.is_finite() or take <= 0
        ):
            raise SimulationExecutionNotConnected(reason)
        # Reuse the native store's candidate -> OPEN transition and exact
        # entry attestation. Creation time is NOW, entry time is the first
        # actual historical execution. Existing armed STOP is not altered.
        trade, _ = self._store.create_robot_trade(
            trade_id=f"robot-trade-{record.candidate_id}",
            trading_account_id=self.account_id, candidate_id=record.candidate_id,
            symbol=symbol, direction=position.side.name, pattern="IKIGAI_BOX",
            source_timeframe=str(
                record.signal_snapshot.get("identity", {}).get("timeframe", "5")
            ).strip() or "5",
            signal_time_ms=record.approved_at_ms,
            entry_time_ms=proof.first_execution_at_ms,
            entry_path="MARKET" if len(market_slots) == 4 else "MIXED",
            actual_wv=proof.entry_quantity / planned,
            average_entry=proof.average_entry, stop_price=protection.stop_loss,
            take_price=take, entry_quantity=proof.entry_quantity,
            entry_position_version=proof.position_version,
            created_at_ms=fill.virtual_time_ms,
        )
        return trade

    def _apply_stop_fill(self, fill: VirtualFill) -> None:
        """Use the shared production Box finalizer on virtual evidence."""

        if (fill.simulation_run_id != self.session.account.simulation_run_id
                or fill.symbol != self.session.account.symbol
                or fill.virtual_time_ms != self.virtual_clock_ms()):
            raise SimulationExecutionNotConnected("STOP receipt identity or clock mismatch")
        if self.session.exchange.execution_mode == "HISTORICAL_L2":
            raise SimulationExecutionNotConnected(
                "historical STOP requires original trigger and settlement evidence"
            )

        symbol = Symbol(self.session.account.symbol)
        trade = self._store.get_open_robot_trade_for_symbol(self.account_id, symbol)
        key = PositionKey(self.account_id, Category.LINEAR, symbol, 0)
        protection = self._store.get_protection_projection(key)
        position = self._store.get_position_projection(key)
        if trade is None:
            trade = self._register_partial_catchup_stop_trade(fill, position, protection)
        if (trade is None or protection is None or protection.stop_loss is None
                or position is None or position.side is PositionSide.FLAT
                or self._source_candidate_id is None):
            raise SimulationExecutionNotConnected(
                "native Robot STOP lacks durable trade/protection ownership"
            )
        minute = self.session.last_committed_minute
        if minute is None:
            raise SimulationExecutionNotConnected("STOP lacks closed historical M1")
        sequence = minute.end_ms // 60_000
        obligation, _ = self._store.latch_paper_protection_obligation(
            trade_id=trade.trade_id, protection_version=protection.version,
            winning_leg="STOP", trigger_price=protection.stop_loss,
            observed_exit_price=fill.price, observed_quantity=fill.quantity,
            market_event_id=(
                f"simulation:{self.session.account.simulation_run_id}:{minute.end_ms}"
            ),
            source_received_at_ms=minute.end_ms,
            source_generation=0, source_sequence=sequence,
            source_update_id=sequence, source_event_at_ms=minute.end_ms,
            source_matching_engine_cts_ms=None,
            observed_bid_price=fill.price, observed_ask_price=fill.price,
            latched_at_ms=minute.end_ms,
        )
        self._store.reserve_box_order_identity(
            self._source_candidate_id, order_id=obligation.order_id,
            role="EXIT", slot=0,
        )
        for owner in self._store.load_box_order_ownership(self._source_candidate_id):
            if owner.order_id == obligation.order_id:
                continue
            limit = self._store.get_paper_limit(owner.order_id.value, self.account_id)
            if limit is None or limit.status in {"filled", "cancelled"}:
                continue
            digest = hashlib.sha256(
                f"{self._source_candidate_id}\0simulation-stop-cancel\0{owner.order_id.value}".encode()
            ).hexdigest()[:32]
            self._store.cancel_paper_limit(
                client_action_id=f"box-close-cancel-{digest}",
                request_fingerprint=hashlib.sha256(
                    f"{symbol.value}\0{owner.order_id.value}".encode()
                ).hexdigest(),
                order_id=owner.order_id, trading_account_id=self.account_id,
                updated_at_ms=minute.end_ms,
            )
        obligation = self._store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="TRIGGERED",
            next_status="DISPATCHING", expected_version=obligation.version,
            updated_at_ms=minute.end_ms,
        )
        self._apply_fill(
            fill, obligation.order_id.value, execution_id=obligation.exec_id,
        )
        execution = self._store.get_execution(ExecutionDedupKey(
            self.account_id, Category.LINEAR, obligation.exec_id,
        ))
        if execution is None:
            raise SimulationExecutionNotConnected("virtual STOP execution was not durable")
        finalize_box_protection_obligation(
            self._store, obligation, trade, now_ms=minute.end_ms,
        )

    def _historical_exit_entry_fees(self, trade, fill, event):
        if trade.pattern == "IKIGAI_BOX":
            return None
        from terminal.application.robot_manual_close_proof import robot_owned_entry_fees

        candidate = self._store.get_robot_candidate(trade.candidate_id)
        state = (candidate.robot_state or {}).get("execution") or {} if candidate is not None else {}
        if (
            trade.pattern not in ("Falling Wedge", "Rising Wedge")
            or trade.trading_account_id != self.account_id
            or trade.candidate_id != self._source_candidate_id
            or candidate is None
            or candidate.trading_account_id != self.account_id
            or candidate.signal_snapshot.get("pattern") != trade.pattern
            or trade.entry_path != "LIMIT"
            or trade.entry_quantity != fill.quantity
            or state.get("limit_order_id") != event.order_id
            or any(key in state for key in (
                "wedge_be_partial_intent", "wedge_catapult_intent",
                "robot_close_all_manual_intent",
            ))
            or self._store.load_active_paper_limits_for_account(self.account_id)
        ):
            raise SimulationExecutionNotConnected("SIMULATION wedge exit proof unavailable")
        fees = robot_owned_entry_fees(self._store, trade)
        if fees is None:
            raise SimulationExecutionNotConnected("SIMULATION entry fees unproven")
        return fees

    def _finalize_historical_exit(self, obligation, trade, execution, fill, fees):
        if trade.pattern == "IKIGAI_BOX":
            finalize_box_protection_obligation(
                self._store, obligation, trade, now_ms=fill.virtual_time_ms,
            )
            return
        from terminal.application.robot_protection_owner import finalize_account_protection_obligation

        def reject_partial(*args, **kwargs):
            raise RuntimeError("SIMULATION partial lineage not connected")

        resolved = finalize_account_protection_obligation(
            self._store, obligation, trade, execution,
            now_ms=fill.virtual_time_ms,
            entry_fees_reader=lambda _: fees,
            partial_reader=reject_partial,
        )
        if resolved.status != "RESOLVED":
            raise SimulationExecutionNotConnected("SIMULATION protection unresolved")

    def _apply_historical_stop_fill(self, fill: VirtualFill, event) -> None:
        """Map original L2 STOP evidence onto the production exit ledger."""

        evidence = self.session.exchange.last_historical_stop_settlement
        symbol = Symbol(self.session.account.symbol)
        key = PositionKey(self.account_id, Category.LINEAR, symbol, 0)
        trade = self._store.get_open_robot_trade_for_symbol(self.account_id, symbol)
        protection = self._store.get_protection_projection(key)
        position = self._store.get_position_projection(key)
        expected_side = (
            "SELL" if position is not None and position.side is PositionSide.LONG
            else "BUY" if position is not None and position.side is PositionSide.SHORT
            else None
        )
        refusal = (
            "EVIDENCE_MISSING" if evidence is None else
            "EVIDENCE_RECEIPT" if evidence.receipt != fill else
            "ENTRY_ORDER_ID" if evidence.entry_order_id != event.order_id else
            "EVENT_KIND" if event.kind != "STOP_FILLED" else
            "FILL_ID" if fill.fill_id != event.order_id + "_stop_fill" else
            "EVENT_CLOCK" if event.virtual_time_ms != fill.virtual_time_ms else
            "TRIGGER_ORDER" if evidence.book.available_at_ms <= evidence.trigger_at_ms else
            "BOOK_FILL_CLOCK" if fill.virtual_time_ms != evidence.book.available_at_ms else
            "FUTURE_FILL" if fill.virtual_time_ms > self.virtual_clock_ms() else
            "RUN_ID" if fill.simulation_run_id != self.session.account.simulation_run_id else
            "FILL_SYMBOL" if fill.symbol != symbol.value else
            "BOOK_SYMBOL" if evidence.book.symbol != symbol.value else
            "POSITION_SIDE" if expected_side is None or fill.side != expected_side else
            "POSITION_QUANTITY" if position is None or fill.quantity != position.quantity.value else
            "OPEN_TRADE" if trade is None else
            "PROTECTION_MISSING" if protection is None else
            "PROTECTION_STATUS" if protection.status != "confirmed_active" else
            "PROTECTION_PENDING" if protection.pending_command_id is not None else
            "STOP_LOSS" if protection.stop_loss != evidence.stop_price else
            "TRADE_STOP_PRICE" if trade.stop_price != evidence.stop_price else
            "SOURCE_CANDIDATE" if self._source_candidate_id is None else
            None
        )
        if refusal is not None:
            raise SimulationExecutionNotConnected(
                f"historical STOP unproven: {refusal}"
            )
        fees = self._historical_exit_entry_fees(trade, fill, event)
        obligation, _ = self._store.latch_paper_protection_obligation(
            trade_id=trade.trade_id, protection_version=protection.version,
            winning_leg="STOP", trigger_price=evidence.stop_price,
            observed_exit_price=fill.price, observed_quantity=fill.quantity,
            market_event_id=(
                f"simulation:{self.session.account.simulation_run_id}:stop:"
                f"{evidence.entry_order_id}:{evidence.trigger_at_ms}"
            ),
            source_received_at_ms=evidence.book.available_at_ms,
            source_generation=0, source_sequence=evidence.book.sequence,
            source_update_id=evidence.book.update_id,
            source_event_at_ms=evidence.trigger_at_ms,
            source_matching_engine_cts_ms=evidence.book.engine_at_ms,
            observed_bid_price=evidence.book.best_bid[0],
            observed_ask_price=evidence.book.best_ask[0],
            latched_at_ms=fill.virtual_time_ms,
        )
        if trade.pattern == "IKIGAI_BOX":
            self._store.reserve_box_order_identity(
                self._source_candidate_id, order_id=obligation.order_id,
                role="EXIT", slot=0,
            )
            cancel_box_aggregate_close_limits(
                self._store, self._source_candidate_id, obligation.order_id,
                self.account_id, symbol, now_ms=fill.virtual_time_ms,
            )
        obligation = self._store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="TRIGGERED",
            next_status="DISPATCHING", expected_version=obligation.version,
            updated_at_ms=fill.virtual_time_ms,
        )
        self._apply_fill(
            fill, obligation.order_id.value, execution_id=obligation.exec_id,
        )
        execution = self._store.get_execution(ExecutionDedupKey(
            self.account_id, Category.LINEAR, obligation.exec_id,
        ))
        if execution is None:
            raise SimulationExecutionNotConnected(
                "historical STOP execution was not durable"
            )
        self._finalize_historical_exit(obligation, trade, execution, fill, fees)

    def _apply_historical_take_fill(self, fill: VirtualFill, event) -> None:
        """Map original L2 TAKE evidence onto the production exit ledger."""

        evidence = self.session.exchange.last_historical_take_settlement
        symbol = Symbol(self.session.account.symbol)
        key = PositionKey(self.account_id, Category.LINEAR, symbol, 0)
        trade = self._store.get_open_robot_trade_for_symbol(self.account_id, symbol)
        protection = self._store.get_protection_projection(key)
        position = self._store.get_position_projection(key)
        expected_side = (
            "SELL" if position is not None and position.side is PositionSide.LONG
            else "BUY" if position is not None and position.side is PositionSide.SHORT
            else None
        )
        refusal = (
            "EVIDENCE_MISSING" if evidence is None else
            "EVIDENCE_RECEIPT" if evidence.receipt != fill else
            "ENTRY_ORDER_ID" if evidence.entry_order_id != event.order_id else
            "EVENT_KIND" if event.kind != "TAKE_FILLED" else
            "FILL_ID" if fill.fill_id != event.order_id + "_take_fill" else
            "EVENT_CLOCK" if event.virtual_time_ms != fill.virtual_time_ms else
            "TRIGGER_CLOCK" if fill.virtual_time_ms != evidence.trigger_at_ms else
            "FUTURE_FILL" if fill.virtual_time_ms > self.virtual_clock_ms() else
            "RUN_ID" if fill.simulation_run_id != self.session.account.simulation_run_id else
            "FILL_SYMBOL" if fill.symbol != symbol.value else
            "BOOK_SYMBOL" if evidence.book.symbol != symbol.value else
            "BOOK_CAUSALITY" if evidence.book.available_at_ms > evidence.trigger_at_ms else
            "TAKE_PRICE" if evidence.take_price != fill.price else
            "POSITION_SIDE" if expected_side is None or fill.side != expected_side else
            "POSITION_QUANTITY" if position is None or fill.quantity != position.quantity.value else
            "OPEN_TRADE" if trade is None else
            "PROTECTION_MISSING" if protection is None else
            "PROTECTION_STATUS" if protection.status != "confirmed_active" else
            "PROTECTION_PENDING" if protection.pending_command_id is not None else
            "TRADE_TAKE_PRICE" if trade.take_price != evidence.take_price else
            "SOURCE_CANDIDATE" if self._source_candidate_id is None else
            None
        )
        if refusal is not None:
            raise SimulationExecutionNotConnected(
                f"historical TAKE unproven: {refusal}"
            )
        fees = self._historical_exit_entry_fees(trade, fill, event)
        obligation, _ = self._store.latch_paper_protection_obligation(
            trade_id=trade.trade_id, protection_version=protection.version,
            winning_leg="TAKE", trigger_price=evidence.take_price,
            observed_exit_price=fill.price, observed_quantity=fill.quantity,
            market_event_id=(
                f"simulation:{self.session.account.simulation_run_id}:take:"
                f"{evidence.entry_order_id}:{evidence.trigger_at_ms}"
            ),
            source_received_at_ms=evidence.book.available_at_ms,
            source_generation=0, source_sequence=evidence.book.sequence,
            source_update_id=evidence.book.update_id,
            source_event_at_ms=evidence.trigger_at_ms,
            source_matching_engine_cts_ms=evidence.book.engine_at_ms,
            observed_bid_price=evidence.book.best_bid[0],
            observed_ask_price=evidence.book.best_ask[0],
            latched_at_ms=fill.virtual_time_ms,
        )
        if trade.pattern == "IKIGAI_BOX":
            self._store.reserve_box_order_identity(
                self._source_candidate_id, order_id=obligation.order_id,
                role="EXIT", slot=0,
            )
        obligation = self._store.transition_paper_protection_obligation(
            obligation.obligation_id, expected_status="TRIGGERED",
            next_status="DISPATCHING", expected_version=obligation.version,
            updated_at_ms=fill.virtual_time_ms,
        )
        self._apply_fill(
            fill, obligation.order_id.value, execution_id=obligation.exec_id,
        )
        execution = self._store.get_execution(ExecutionDedupKey(
            self.account_id, Category.LINEAR, obligation.exec_id,
        ))
        if execution is None:
            raise SimulationExecutionNotConnected(
                "historical TAKE execution was not durable"
            )
        self._finalize_historical_exit(obligation, trade, execution, fill, fees)

    def after_historical_book_with_protection(
        self, state: BookState, *, source_generation: int,
        fills: tuple, events: tuple,
    ):
        """One ordered L2 owner boundary: receipts before original quote.

        This explicit opt-in entrypoint never drives the Robot between native
        receipts and quote protection. Venue execution remains fail-closed
        until concurrent-order reconciliation is implemented.
        """
        self._require_open()
        if (not isinstance(state, BookState)
                or state != self.session.exchange._l2_book
                or state.available_at_ms != self.virtual_clock_ms()
                or not isinstance(fills, tuple) or not isinstance(events, tuple)
                or len(fills) != len(events)
                or any(fill.virtual_time_ms != state.available_at_ms
                       or event.virtual_time_ms != state.available_at_ms
                       for fill, event in zip(fills, events))):
            raise SimulationExecutionNotConnected(
                "ordered historical book receipts are not current"
            )
        result = []

        def process_owner_boundary():
            self.after_historical_events(fills, events, drive=False)
            result.append(self.observe_historical_protection_book(
                state, source_generation=source_generation,
            ))

        ingress = self._historical_protection_ingress
        ingress.enqueue(
            (state.symbol, source_generation, state.sequence, state.update_id),
            process_owner_boundary,
        )
        ingress.drain()
        previous = self._historical_owner_book
        self._historical_owner_contiguous = (
            previous is not None
            and self._historical_owner_generation == source_generation
            and previous.update_id + 1 == state.update_id
            and previous.sequence < state.sequence
        )
        self._historical_owner_book = state
        self._historical_owner_generation = source_generation
        self._release_retired_historical_wedge_pin()
        self._release_retired_historical_box_pin()
        return result[0]

    def after_historical_events(self, fills: tuple, events: tuple, *, drive: bool = True) -> None:
        """Return causal historical ENTRY/TAKE receipts to the native ledger."""

        self._require_open()
        if (self.session.exchange.execution_mode != "HISTORICAL_L2"
                or not isinstance(fills, tuple) or not isinstance(events, tuple)
                or len(fills) != len(events)):
            raise SimulationExecutionNotConnected(
                "historical SIMULATION receipt batch is invalid"
            )
        if not fills:
            return
        if getattr(self, "_historical_quote_owner_observed", False) and (
            not self.session.exchange.account_quote_protection_enabled
            or any(event.kind not in ("FILLED", "PARTIALLY_FILLED") for event in events)
        ):
            raise SimulationExecutionNotConnected("quote-owner legacy exit receipts refused")
        owners = self.order_ownership()
        for fill, event in zip(fills, events):
            owner = owners.get(event.order_id)
            if (owner is None and event.kind == "STOP_FILLED"
                    and self._source_candidate_id is not None
                    and event.order_id == self._virtual_stop_order_id(
                        self._source_candidate_id)):
                # Aggregate native STOP receipt: the venue settles under the
                # projected stop alias, not a durable per-order identity.
                owner = (self._source_candidate_id, "STOP")
            expected_suffix = (
                "_fill" if event.kind in ("FILLED", "PARTIALLY_FILLED")
                else "_take_fill" if event.kind == "TAKE_FILLED"
                else "_stop_fill" if event.kind == "STOP_FILLED"
                else None
            )
            expected_fill_id = event.order_id + expected_suffix if expected_suffix is not None else None
            venue = self.session.exchange
            if (event.kind in ("FILLED", "PARTIALLY_FILLED")
                    and event.order_id == getattr(venue, "_historical_box_quote_order_id", None)):
                book = venue._l2_book
                if book is None or book.available_at_ms != fill.virtual_time_ms:
                    raise SimulationExecutionNotConnected("historical BOX fill quote unavailable")
                expected_fill_id = venue.historical_quote_fill_id(event.order_id, book)
            allowed_role = (
                "ENTRY" if event.kind in ("FILLED", "PARTIALLY_FILLED")
                else ("ENTRY", "EXIT") if event.kind == "TAKE_FILLED"
                else ("ENTRY", "STOP") if event.kind == "STOP_FILLED"
                else ()
            )
            if (owner is None or owner[0] != self._source_candidate_id
                    or owner[1] not in allowed_role or expected_suffix is None
                    or fill.fill_id != expected_fill_id
                    or event.virtual_time_ms != fill.virtual_time_ms
                    or fill.virtual_time_ms > self.virtual_clock_ms()
                    or fill.simulation_run_id != self.session.account.simulation_run_id
                    or fill.symbol != self.session.account.symbol):
                raise SimulationExecutionNotConnected(
                    "historical receipt ownership or identity is invalid"
                )
        for fill, event in zip(fills, events):
            if event.kind == "TAKE_FILLED":
                self._apply_historical_take_fill(fill, event)
            elif event.kind == "STOP_FILLED":
                self._apply_historical_stop_fill(fill, event)
            else:
                self._apply_fill(fill, event.order_id)
        if any(event.kind in ("FILLED", "PARTIALLY_FILLED") for event in events):
            self._monitor.process_authoritative_fill(self.session.account.symbol)
        self._release_retired_historical_wedge_pin()
        if drive:
            self._drive_robot()

    def after_committed_minute(self) -> None:
        """Return this minute's exchange receipts to the native Robot once."""
        self._require_open()
        fills = self.session.exchange.last_minute_fills
        events = self.session.exchange.last_minute_order_events
        if len(fills) != len(events):
            raise RuntimeError("SIMULATION exchange receipt mismatch")
        if fills and getattr(self, "_historical_quote_owner_observed", False):
            raise SimulationExecutionNotConnected("quote-owner close port unavailable; legacy receipts refused")
        if fills:
            owners = self.order_ownership(include_virtual_stop=True)
            for fill, event in zip(fills, events):
                owner = owners.get(event.order_id)
                if owner is None or owner[0] != self._source_candidate_id:
                    raise SimulationExecutionNotConnected(
                        "SIMULATION receipt lacks current campaign order ownership"
                    )
                if (fill.simulation_run_id != self.session.account.simulation_run_id
                        or fill.symbol != self.session.account.symbol):
                    raise SimulationExecutionNotConnected("foreign SIMULATION execution receipt")
                if event.kind == "STOP_FILLED" and (
                        owner[1] != "EXIT"
                        or event.order_id != self._virtual_stop_order_id(owner[0])):
                    raise SimulationExecutionNotConnected("SIMULATION STOP ownership mismatch")
            for fill, event in zip(fills, events):
                if event.kind == "STOP_FILLED":
                    self._apply_stop_fill(fill)
                else:
                    self._apply_fill(fill, event.order_id)
            if not any(event.kind == "STOP_FILLED" for event in events):
                self._monitor.process_authoritative_fill(self.session.account.symbol)
        self._drive_robot()
        self._synchronize_exchange()

    def _synchronize_exchange(self) -> None:
        if self._source_candidate_id is None:
            return
        venue = self.session.exchange
        if venue.execution_mode == "HISTORICAL_L2":
            events = venue.events
            for event in events[self._historical_cancel_event_index:]:
                if event.kind != "CANCELLED":
                    continue
                if event.order_id == venue._historical_box_quote_order_id:
                    cancelled = self._store.get_paper_limit(event.order_id, self.account_id)
                    if (cancelled is None or cancelled.status != "cancelled"
                            or cancelled.updated_at_ms != event.virtual_time_ms
                            or event.virtual_time_ms > self.virtual_clock_ms()
                            or self.order_ownership().get(event.order_id)
                                != (self._source_candidate_id, "ENTRY")):
                        raise SimulationExecutionNotConnected("historical BOX cancellation not proven")
                    continue
                candidate = self._store.get_robot_candidate(self._source_candidate_id)
                if (candidate is not None and candidate.status == "OPEN"
                        and (candidate.robot_state or {}).get("execution", {}).get("limit_order_id") == event.order_id
                        and venue._active_protection is not None
                        and venue._active_protection.entry.order_id == event.order_id
                        and not self._store.load_active_paper_limits_for_account(self.account_id)):
                    continue  # remainder retired after an authoritative partial fill
                if (candidate is None or candidate.signal_snapshot.get("pattern")
                        not in ("Falling Wedge", "Rising Wedge")
                        or candidate.status != "APPROVED"
                        or event.virtual_time_ms > self.virtual_clock_ms()):
                    raise SimulationExecutionNotConnected(
                        "historical Wedge cancellation ownership mismatch")
                active = self._store.load_active_paper_limits_for_account(self.account_id)
                if len(active) != 1 or active[0].order_id.value != event.order_id:
                    raise SimulationExecutionNotConnected(
                        "historical Wedge cancellation order mismatch")
                digest = hashlib.sha256(
                    f"{self._source_candidate_id}\\0historical-wedge-ttl\\0{event.order_id}".encode()
                ).hexdigest()[:32]
                self._store.cancel_paper_limit(
                    client_action_id=f"wedge-ttl-cancel-{digest}",
                    request_fingerprint=hashlib.sha256(
                        f"{self.account_id.value}\\0{event.order_id}\\0{event.virtual_time_ms}".encode()
                    ).hexdigest(),
                    order_id=OrderId(event.order_id),
                    trading_account_id=self.account_id,
                    updated_at_ms=event.virtual_time_ms,
                )
            self._historical_cancel_event_index = len(events)
            self._release_retired_historical_wedge_pin()
            self._release_retired_historical_box_pin()
        plan = venue._active_protection
        if (venue.execution_mode == "HISTORICAL_L2" and plan is not None
                and venue.pending is None and plan.entry.order_id == venue._historical_box_quote_order_id):
            order = self._store.get_paper_limit(plan.entry.order_id, self.account_id)
            trade = self._store.get_open_robot_trade_for_symbol(
                self.account_id, Symbol(self.session.account.symbol))
            obligations = self._store.load_unresolved_paper_protection_obligations(self.account_id)
            if (order is not None and order.status in {"cancelled", "filled"}
                    and self.order_ownership().get(plan.entry.order_id) == (self._source_candidate_id, "ENTRY")
                    and trade is not None and trade.pattern == "IKIGAI_BOX"
                    and len(obligations) == 1 and obligations[0].trade_id == trade.trade_id
                    and obligations[0].winning_leg == "STOP"
                    and obligations[0].status == "DISPATCHING"
                    and not self._store.load_active_paper_limits_for_account(self.account_id)):
                proof = self._store.prove_box_owned_position(self._source_candidate_id)
                if (proof.entry_quantity == order.filled_quantity == trade.entry_quantity
                        and proof.remaining_quantity == plan.entry.quantity):
                    return  # native STOP is latched; retry on the next original quote
            if self._historical_box_paired_exit() is not None:
                return  # exact EXIT-1 is matched on the ordered quote-owner boundary
        if venue.execution_mode == "HISTORICAL_L2" and plan is not None:
            candidate = self._store.get_robot_candidate(self._source_candidate_id)
            if (candidate is not None
                    and candidate.signal_snapshot.get("pattern")
                    in ("Falling Wedge", "Rising Wedge")):
                symbol = Symbol(self.session.account.symbol)
                key = PositionKey(self.account_id, Category.LINEAR, symbol, 0)
                trade = self._store.get_open_robot_trade_for_symbol(
                    self.account_id, symbol)
                position = self._store.get_position_projection(key)
                protection = self._store.get_protection_projection(key)
                state = (candidate.robot_state or {}).get("execution") or {}
                expected_side = (
                    PositionSide.LONG if plan.entry.side == "BUY"
                    else PositionSide.SHORT
                )
                if (
                    candidate.status != "OPEN"
                    or candidate.trading_account_id != self.account_id
                    or trade is None
                    or trade.candidate_id != self._source_candidate_id
                    or trade.entry_path != "LIMIT"
                    or trade.pattern != candidate.signal_snapshot.get("pattern")
                    or state.get("limit_order_id") != plan.entry.order_id
                    or trade.entry_quantity != plan.entry.quantity
                    or position is None
                    or position.side is not expected_side
                    or position.quantity.value != plan.entry.quantity
                    or protection is None
                    or protection.status != "confirmed_active"
                    or protection.pending_command_id is not None
                    or protection.stop_loss != plan.stop_price
                    or trade.stop_price != plan.stop_price
                    or trade.take_price != plan.take_price
                    or venue.pending is not None
                    or venue._pending_protection is not None
                    or venue._robot_limits
                    or venue._robot_markets
                    or venue._robot_stop is not None
                    or venue._l2_pending_native_stop is not None
                    or self._store.load_active_paper_limits_for_account(
                        self.account_id)
                    or any(name in state for name in (
                        "wedge_be_partial_intent",
                        "wedge_catapult_intent",
                        "robot_close_all_manual_intent",
                    ))
                ):
                    raise SimulationExecutionNotConnected(
                        "historical Wedge protection ownership mismatch")
                return
        if venue.execution_mode == "HISTORICAL_L2" and venue.pending is not None:
            candidate = self._store.get_robot_candidate(self._source_candidate_id)
            if (candidate is not None and candidate.signal_snapshot.get("pattern")
                    in ("Falling Wedge", "Rising Wedge")):
                active = self._store.load_active_paper_limits_for_account(self.account_id)
                if (candidate.status != "APPROVED" or len(active) != 1
                        or active[0].order_id.value != venue.pending.order_id):
                    raise SimulationExecutionNotConnected(
                        "historical Wedge pending ownership mismatch")
                return
        if (venue.execution_mode == "HISTORICAL_L2" and venue.pending is not None
                and venue.pending.order_id == venue._historical_box_quote_order_id):
            order = self._store.get_paper_limit(venue.pending.order_id, self.account_id)
            trade = self._store.get_open_robot_trade_for_symbol(
                self.account_id, Symbol(self.session.account.symbol))
            candidates = [record for record in self._store.load_robot_candidates(self.account_id)
                          if record.status in {"APPROVED", "OPEN"}
                          and record.signal_snapshot.get("source_box_candidate_id") == self._source_candidate_id]
            if order is not None and order.status == "cancelled":
                pending = venue.pending
                plan = venue.active_protection
                owners = self.order_ownership()
                active = self._store.load_active_paper_limits_for_account(self.account_id)
                if (
                    len(candidates) != 1
                    or candidates[0].status != "OPEN"
                    or trade is None
                    or trade.candidate_id != candidates[0].candidate_id
                    or plan is None
                    or plan.entry.order_id != pending.order_id
                    or plan.entry.quantity != order.filled_quantity
                    or trade.entry_quantity != order.filled_quantity
                    or order.filled_quantity <= 0
                    or order.quantity - order.filled_quantity != pending.quantity
                    or order.price != pending.limit_price
                    or order.side.name != pending.side
                    or order.updated_at_ms != self.virtual_clock_ms()
                    or owners.get(pending.order_id) != (self._source_candidate_id, "ENTRY")
                    or len(active) != 1
                    or owners.get(active[0].order_id.value) != (self._source_candidate_id, "EXIT")
                    or active[0].quantity != order.filled_quantity
                    or active[0].price != trade.take_price
                    or active[0].side.name == pending.side
                ):
                    raise SimulationExecutionNotConnected("historical BOX TTL ownership mismatch")
                venue.reconcile_cancelled_historical_box_entry(
                    pending, filled_quantity=order.filled_quantity,
                    cancelled_at_ms=order.updated_at_ms, ttl_expired=True,
                )
                self._release_retired_historical_box_pin()
                return
            if (len(candidates) != 1 or not self._historical_box_pending_owner_current(candidates[0], order)
                    or (trade is not None and trade.candidate_id != candidates[0].candidate_id)):
                raise SimulationExecutionNotConnected("historical BOX pending ownership mismatch")
            return  # do not register the same ENTRY as a second native venue order
        ownership = self._store.load_box_order_ownership(self._source_candidate_id)
        roles = {item.order_id.value: item.role for item in ownership}
        active = self._store.load_active_paper_limits(
            self.account_id, Symbol(self.session.account.symbol),
        )
        requests = tuple(RobotLimitRequest(
            LimitRequest(
                order.order_id.value, order.side.name,
                order.quantity - order.filled_quantity, order.price,
            ),
            reduce_only=roles.get(order.order_id.value) == "EXIT",
        ) for order in active)
        self.session.exchange.synchronize_robot_limits(
            requests, synchronized_at_ms=self.virtual_clock_ms(),
        )
        key = PositionKey(
            self.account_id, Category.LINEAR,
            Symbol(self.session.account.symbol), 0,
        )
        projection = self._store.get_position_projection(key)
        protection = self._store.get_protection_projection(key)
        stop = None
        if (projection is not None and projection.side is not PositionSide.FLAT):
            if venue.account_quote_protection_enabled:
                # The durable account quote owner is the only protective
                # executor in this opt-in mode. Never install a second native
                # STOP, and never treat an unconfirmed projection as protection.
                if (protection is None
                        or protection.status != "confirmed_active"
                        or protection.pending_command_id is not None
                        or protection.stop_loss is None):
                    raise SimulationExecutionNotConnected(
                        "quote owner requires confirmed durable protection"
                    )
            elif protection is not None and protection.stop_loss is not None:
                stop = RobotStopRequest(
                    self._virtual_stop_order_id(self._source_candidate_id),
                    projection.side.name, protection.stop_loss,
                )
        self.session.exchange.synchronize_robot_stop(
            stop, synchronized_at_ms=self.virtual_clock_ms(),
        )

    def close(self) -> None:
        if self._closed:
            return
        if self._historical_box_entry_observer is not None:
            self._historical_box_entry_observer.release_box_entry_pin()
            self._historical_box_entry_observer = None
        self._monitor.close()
        self._store.close()
        self._temporary.cleanup()
        self._closed = True

    def __enter__(self):
        self._require_open()
        return self

    def __exit__(self, _type, _value, _tb):
        self.close()
