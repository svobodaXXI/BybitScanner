"""Account-scoped Robot quote protection: first crossing, durable latch, resume.

The serialized owning caller supplies the account ledger, position context and
execution dispatch port. Quote policy is independent of venue and pattern;
a latched obligation is not proof of execution or coverage health.
"""
from decimal import Decimal
import logging
from typing import Mapping

import robot_protection
from terminal.application.box_protection_finalizer import (
    cancel_box_aggregate_close_limits, finalize_box_protection_obligation,
)
from terminal.application.robot_manual_close_proof import (
    attest_wedge_residual_for_protection, load_proven_residual_market_fill,
)
from terminal.application.robot_trade_ledger import attest_wedge_partial
from terminal.domain.models import (
    Category, Execution, ExecutionDedupKey, OrderSide, PositionKey,
    PositionSide, Quantity, Symbol, TradingAccountId,
)
from terminal.market_data.models import NormalizedOrderBook
from terminal.persistence.sqlite_store import (
    PaperProtectionObligationRecord, RobotTradeRecord, SQLiteStore,
)

LOGGER = logging.getLogger(__name__)

def robot_protection_crossing_leg(
    side: PositionSide, stop_loss: Decimal | None, take_profit: Decimal | None,
    exit_market: Decimal,
) -> str | None:
    """First-qualifying winning leg for one valid executable-side quote.

    LONG: bid<=STOP / bid>=TAKE. SHORT: ask>=STOP / ask<=TAKE. STOP wins if a
    single observation qualifies both legs (invalid/crossed geometry is
    reported by latching STOP, never repaired here)."""
    stop_triggered = stop_loss is not None and (
        exit_market <= stop_loss if side is PositionSide.LONG else exit_market >= stop_loss
    )
    if stop_triggered:
        return "STOP"
    take_triggered = take_profit is not None and (
        exit_market >= take_profit if side is PositionSide.LONG else exit_market <= take_profit
    )
    return "TAKE" if take_triggered else None


def evaluate_account_protection_crossing(
    store: SQLiteStore, account: TradingAccountId,
    symbol: str, book: NormalizedOrderBook, *, event_id: str,
    received_at_ms: int, position_key_for_symbol, dispatch,
):
    """Route an immutable quote to the existing trade or unresolved obligation."""
    normalized = Symbol(symbol.strip().upper())
    trade = store.get_open_robot_trade_for_symbol(account, normalized)
    if trade is not None:
        obligation = store.get_paper_protection_obligation_for_trade(trade.trade_id)
        if obligation is not None and obligation.status != "RESOLVED":
            return dispatch(
                obligation, now_ms=received_at_ms, recovery_book=book,
            )
        return evaluate_fresh_protection_crossing(
            store, trade, book, event_id=event_id, received_at_ms=received_at_ms,
            position_key_for_symbol=position_key_for_symbol, dispatch=dispatch,
        )
    # No currently open Robot trade for this symbol -- but coverage
    # (robot_protection_coverage_symbols) keeps this symbol subscribed
    # whenever a durable obligation from an already-exited lifecycle is
    # still unresolved (e.g. crash between our own execution and
    # finalization). Resume it here instead of silently dropping it.
    for obligation in store.load_unresolved_paper_protection_obligations(
        account,
    ):
        if obligation.symbol == normalized:
            return dispatch(
                obligation, now_ms=received_at_ms, recovery_book=book,
            )
    return None


def evaluate_fresh_protection_crossing(
    store: SQLiteStore, trade, book: NormalizedOrderBook, *,
    event_id: str, received_at_ms: int, position_key_for_symbol, dispatch,
):
    """Latch the first qualifying executable quote before dispatching it."""
    position_key = position_key_for_symbol(trade.symbol.value)
    protection = store.get_protection_projection(position_key)
    if protection is None or (
        protection.stop_loss is None and protection.take_profit is None
    ):
        return None
    position = store.get_position_projection(position_key)
    if position is None or (
        position.side is PositionSide.FLAT or position.quantity.value == 0
    ):
        return None
    if not book.bids or not book.asks:
        return None
    if (
        book.source_generation is None
        or book.source_sequence is None
        or book.source_update_id is None
        or book.source_event_at_ms is None
    ):
        return None
    observed_bid = book.bids[0].price.value
    observed_ask = book.asks[0].price.value
    exit_market = (
        observed_bid
        if position.side is PositionSide.LONG
        else observed_ask
    )
    leg = robot_protection_crossing_leg(
        position.side, protection.stop_loss, protection.take_profit, exit_market,
    )
    if leg is None:
        return None
    trigger_price = protection.stop_loss if leg == "STOP" else protection.take_profit
    record, _created = store.latch_paper_protection_obligation(
        trade_id=trade.trade_id,
        protection_version=protection.version,
        winning_leg=leg,
        trigger_price=trigger_price,
        observed_exit_price=exit_market,
        observed_quantity=position.quantity.value,
        market_event_id=event_id,
        source_received_at_ms=received_at_ms,
        source_generation=book.source_generation,
        source_sequence=book.source_sequence,
        source_update_id=book.source_update_id,
        source_event_at_ms=book.source_event_at_ms,
        source_matching_engine_cts_ms=book.source_matching_engine_cts_ms,
        observed_bid_price=observed_bid,
        observed_ask_price=observed_ask,
        latched_at_ms=received_at_ms,
    )
    # The authoritative crossing event is itself valid execution evidence.
    # Do not wait for a separate streamed snapshot: it may be missing or
    # stale while the STOP has already triggered (API3 PAPER incident).
    return dispatch(
        record, now_ms=received_at_ms, recovery_book=book,
    )

def dispatch_account_protection_obligation(
    store: SQLiteStore, account: TradingAccountId,
    obligation: PaperProtectionObligationRecord, *, now_ms: int,
    recovery_book: NormalizedOrderBook | None = None,
    streamed_book, market_executor, partial_reader, finalize,
) -> PaperProtectionObligationRecord:
    """Drive the durable owner on its serialized thread, using an execution port.

    The port is synchronous and idempotent for the stable order/exec identity;
    it validates the actual book and persists execution before returning.
    An acknowledgement without that durable execution cannot finalize a trade.
    No market submission is allowed until ownership and fresh book are proven.
    """
    if obligation.trading_account_id != account:
        raise ValueError("protection obligation belongs to another account")
    if obligation.status == "RESOLVED":
        return obligation
    trade = store.get_robot_trade(obligation.trade_id)
    if trade is None:
        LOGGER.error(
            "Robot protection obligation references a missing trade; "
            "obligation=%s trade_id=%s", obligation.obligation_id, obligation.trade_id,
        )
        return obligation
    if trade.trading_account_id != account or trade.symbol != obligation.symbol:
        return obligation
    dedup_key = ExecutionDedupKey(trade.trading_account_id, Category.LINEAR, obligation.exec_id)
    execution = store.get_execution(dedup_key)
    if execution is None:
        # A latched STOP/TAKE is retryable, but no Box EXIT cancellation or
        # DISPATCHING transition may precede fresh execution evidence.
        # Prefer the actual book delivered with this event to a potentially
        # stale owner-thread snapshot; enforce the executor's same 1000ms
        # clock/identity checks, with no network read on the owner thread.
        execution_book = None
        for candidate_book in (recovery_book, streamed_book(trade.symbol)):
            try:
                market_executor.validate_book(trade.symbol, candidate_book)
            except (RuntimeError, ValueError):
                continue
            execution_book = candidate_book
            break
        if execution_book is None:
            LOGGER.warning(
                "Robot protection close lacks fresh execution book; preserving "
                "obligation and Box EXIT work for retry; obligation=%s symbol=%s",
                obligation.obligation_id, trade.symbol.value,
            )
            return obligation
        if trade.exit_time_ms is not None:
            # The lifecycle already ended without our stable exec -- a
            # manual/replacement close won the race. Never attribute a
            # fill we did not make; leave the obligation for reconciliation.
            LOGGER.error(
                "Robot protection obligation trade already closed without "
                "our stable exec -- leaving for reconciliation; "
                "obligation=%s trade_id=%s", obligation.obligation_id, trade.trade_id,
            )
            return obligation
        position_key = PositionKey(trade.trading_account_id, Category.LINEAR, trade.symbol, 0)
        position = store.get_position_projection(position_key)
        expected_side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        # Box has durable per-slot ownership and may legitimately have
        # position.version > entry_position_version after paired EXIT fills.
        # Prove its CURRENT remaining lot from the immutable Box journal.
        if trade.pattern == "IKIGAI_BOX":
            candidate = store.get_robot_candidate(trade.candidate_id)
            source_id = (
                candidate.signal_snapshot.get("source_box_candidate_id")
                if candidate is not None else None
            )
            if not isinstance(source_id, str) or not source_id.strip():
                return obligation
            try:
                box_proof = store.prove_box_owned_position(source_id.strip())
            except Exception:
                return obligation
            if (
                position is None
                or position.side is not expected_side
                or box_proof.remaining_quantity <= 0
                or position.quantity.value != box_proof.remaining_quantity
            ):
                return obligation
            try:
                store.reserve_box_order_identity(
                    source_id.strip(),
                    order_id=obligation.order_id,
                    role="EXIT",
                    slot=0,
                )
            except Exception:
                # EXIT-0 may already be immutably reserved by a manual
                # Market close that never reached command persistence.
                # Accept only the STOP's own latched durable identity as
                # an additional virtual EXIT-0 owner, and only after the
                # store proves the old identity was NEVER submitted.
                # No ownership row is deleted, overwritten or adopted.
                if not store.prove_box_latched_stop_successor(
                    source_id.strip(), obligation.order_id,
                ):
                    LOGGER.exception(
                        "Robot STOP EXIT-0 ownership cannot be proven; "
                        "preserving obligation=%s", obligation.obligation_id,
                    )
                    return obligation

            cancel_box_aggregate_close_limits(
                store, source_id.strip(), obligation.order_id,
                account, trade.symbol, now_ms=now_ms,
            )
        # A Wedge with a proven reduce-only partial has a smaller LOT and
        # a later position revision; original entry-version equality is no
        # longer valid. Prove the original entry + exact partial instead.
        # All other strategies and unpartially-filled Wedges retain D2.3.
        else:
            if (trade.entry_position_version is None
                    or trade.entry_quantity is None
                    or trade.entry_quantity <= 0
                    or position is None or position.side is not expected_side):
                return obligation
            candidate = store.get_robot_candidate(trade.candidate_id)
            execution_state = (
                candidate.robot_state.get("execution") or {}
                if candidate is not None
                and isinstance(candidate.robot_state, Mapping) else {}
            )
            has_partial = (
                isinstance(execution_state, Mapping)
                and "wedge_be_partial_intent" in execution_state
            )
            if has_partial:
                if position.sync_state not in ("synced", "synchronized"):
                    return obligation
                try:
                    partial_reader(
                        trade, remaining_quantity=position.quantity.value,
                        position=position,
                    )
                except (RuntimeError, ValueError, TypeError, robot_protection.RobotProtectionError):
                    LOGGER.exception(
                        "Robot Wedge partial STOP/TAKE close lacks exact fill lineage; "
                        "obligation=%s trade_id=%s", obligation.obligation_id, trade.trade_id,
                    )
                    return obligation
            elif (position.quantity.value != trade.entry_quantity
                    or position.version != trade.entry_position_version):
                return obligation
        if obligation.status == "TRIGGERED":
            obligation = store.transition_paper_protection_obligation(
                obligation.obligation_id,
                expected_status="TRIGGERED",
                next_status="DISPATCHING",
                expected_version=obligation.version,
                updated_at_ms=now_ms,
            )
        close_side = OrderSide.SELL if expected_side is PositionSide.LONG else OrderSide.BUY
        try:
            market_executor.execute(
                trading_account_id=trade.trading_account_id,
                symbol=trade.symbol,
                side=close_side,
                quantity=Quantity(position.quantity.value),
                order_link_id=obligation.obligation_id,
                order_id=obligation.order_id,
                exec_id=obligation.exec_id,
                book=execution_book,
            )
        except (RuntimeError, ValueError):
            LOGGER.exception(
                "Robot protection close dispatch failed; will resume from "
                "current book on the next quote/restart; obligation=%s",
                obligation.obligation_id,
            )
            return obligation
        # Re-read by stable identity; a return value is not ledger evidence.
        execution = store.get_execution(dedup_key)
    if execution is None:
        # A venue acknowledgement is not proof of durable execution.
        return obligation
    return finalize(obligation, trade, execution, now_ms=now_ms)



def attest_account_wedge_partial_for_protection(
    store: SQLiteStore, trade: RobotTradeRecord, *, remaining_quantity: Decimal,
    position=None, terminal_fill=None,
) -> robot_protection.AttestedPartialEconomics:
    candidate = store.get_robot_candidate(trade.candidate_id)
    state = (candidate.robot_state or {}).get("execution") or {} if candidate is not None else {}
    intent = state.get("robot_close_all_manual_intent")
    catapult = state.get("wedge_catapult_intent")
    if isinstance(catapult, Mapping) and catapult.get("version") in (2, 3):
        # Serialized PAPER Market cannot apply later in the background.
        # A latched, unapplied remainder exit must not disable native STOP.
        # Never attribute or replace an applied catapult execution.
        if load_proven_residual_market_fill(store, trade, catapult, protective=True) is not None:
            raise RuntimeError("Remainder catapult already has an execution")
        return attest_wedge_residual_for_protection(
            store, trade, candidate, position,
            remaining_quantity=remaining_quantity, terminal_fill=terminal_fill,
        )
    if isinstance(intent, Mapping) and "partial_command_id" in intent:
        return attest_wedge_residual_for_protection(
            store, trade, candidate, position,
            remaining_quantity=remaining_quantity, terminal_fill=terminal_fill,
        )
    return attest_wedge_partial(
        store, trade, remaining_quantity=remaining_quantity,
    )


def finalize_account_protection_obligation(
    store, obligation: PaperProtectionObligationRecord, trade: RobotTradeRecord,
    execution: Execution, *, now_ms: int, entry_fees_reader, partial_reader,
) -> PaperProtectionObligationRecord:
    """Call close_robot_trade() from proven execution/position evidence
    and resolve the obligation, only once FLAT is itself proven.

    Deterministic from durable evidence alone (the obligation's own
    recorded execution plus the trade's own recorded entry), so a restart
    between execution and finalization reproduces the exact same close
    evidence and close_robot_trade()'s own idempotent replay guard
    (matching evidence -> no-op) makes this safe to repeat.
    """
    position_key = PositionKey(trade.trading_account_id, Category.LINEAR, trade.symbol, 0)
    position = store.get_position_projection(position_key)
    if position is None or position.side is not PositionSide.FLAT:
        # Our own exec is recorded but FLAT is not yet proven: leave
        # DISPATCHING for reconciliation rather than finalize from an
        # unproven position state.
        return obligation
    if trade.pattern == "IKIGAI_BOX":
        return finalize_box_protection_obligation(
            store, obligation, trade, now_ms=now_ms,
        )

    if trade.entry_quantity is None:
        # Reached only if an exec was somehow recorded for a trade
        # lacking the ownership attestation (e.g. resuming a lifecycle
        # dispatched before this gate existed): missing attestation
        # fails closed here too, not only at the pre-execute gate.
        LOGGER.error(
            "Robot protection finalize cannot prove entry attestation; "
            "leaving for reconciliation; obligation=%s trade_id=%s",
            obligation.obligation_id, trade.trade_id,
        )
        return obligation
    exit_price = execution.price.value
    exit_quantity = execution.quantity.value
    entry_fees = entry_fees_reader(trade)
    if entry_fees is None:
        # Unproven entry correlation keeps the previous exit-only total
        # rather than guessing; the close itself must still finalize.
        LOGGER.error(
            "Robot protection finalize cannot prove entry fees; recording exit fee only; "
            "obligation=%s trade_id=%s",
            obligation.obligation_id, trade.trade_id,
        )
        entry_fees = Decimal("0")
    fees_costs_usdt = entry_fees + execution.fee
    expected_side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
    sign = Decimal(1) if expected_side is PositionSide.LONG else Decimal(-1)
    realized_pnl_usdt = sign * exit_quantity * (exit_price - trade.average_entry)
    candidate = store.get_robot_candidate(trade.candidate_id)
    execution_state = (
        candidate.robot_state.get("execution") or {}
        if candidate is not None and isinstance(candidate.robot_state, Mapping)
        else {}
    )
    if (isinstance(execution_state, Mapping)
            and "wedge_be_partial_intent" in execution_state):
        try:
            facts = partial_reader(
                trade, remaining_quantity=exit_quantity, position=position,
                terminal_fill=execution,
            )
            residual_intent = execution_state.get("robot_close_all_manual_intent")
            residual_close = isinstance(residual_intent, Mapping) and "partial_command_id" in residual_intent
            if (execution.order_id != obligation.order_id
                    or execution.dedup_key.exec_id != obligation.exec_id
                    or execution.symbol != trade.symbol
                    or execution.dedup_key.trading_account_id != trade.trading_account_id
                    or execution.side is not (
                        OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY
                    )
                    or execution.exchange_timestamp_ms < facts.latest_partial_fill_ms
                    or (not residual_close and execution.exchange_timestamp_ms == facts.latest_partial_fill_ms)
                    or trade.entry_quantity != facts.closed_quantity + exit_quantity):
                raise RuntimeError("Wedge final STOP execution contradicts partial lineage")
            realized_pnl_usdt += facts.realized_gross_pnl
            fees_costs_usdt = (
                facts.total_entry_fees + facts.realized_exit_fees + execution.fee
            )
        except (RuntimeError, ValueError, TypeError, robot_protection.RobotProtectionError):
            LOGGER.exception(
                "Wedge aggregate partial+STOP PnL proof unavailable; "
                "preserving unresolved obligation=%s trade_id=%s",
                obligation.obligation_id, trade.trade_id,
            )
            return obligation
    # Owner-frozen convention (CR-PAPER-PROTECTION-LIFECYCLE-001 section 12):
    # actual_entry_notional_usdt is the attested Robot-owned entry
    # quantity (trade.entry_quantity, proven -- not merely assumed --
    # equal to the aggregate at dispatch time by the ownership gate
    # above) times the actual average entry price; never the closing
    # execution/aggregate quantity, and never actual_wv, which is a WV
    # fraction, not a USDT notional.
    actual_entry_notional_usdt = trade.entry_quantity * trade.average_entry
    if actual_entry_notional_usdt <= 0:
        LOGGER.error(
            "Robot protection close cannot prove a positive entry notional; "
            "leaving for reconciliation; obligation=%s trade_id=%s",
            obligation.obligation_id, trade.trade_id,
        )
        return obligation
    realized_pnl_pct = (
        (realized_pnl_usdt - fees_costs_usdt) / actual_entry_notional_usdt * 100
    )
    # The crossing receipt precedes execution on the owner thread.
    # A settled ledger cannot be updated before its own immutable fill.
    finalized_at_ms = max(now_ms, execution.exchange_timestamp_ms)
    store.close_robot_trade(
        trade.trade_id,
        exit_time_ms=execution.exchange_timestamp_ms,
        exit_price=exit_price,
        exit_reason=obligation.winning_leg,
        realized_pnl_usdt=realized_pnl_usdt,
        realized_pnl_pct=realized_pnl_pct,
        fees_costs_usdt=fees_costs_usdt,
        updated_at_ms=finalized_at_ms,
    )
    if obligation.status == "DISPATCHING":
        obligation = store.transition_paper_protection_obligation(
            obligation.obligation_id,
            expected_status="DISPATCHING",
            next_status="RESOLVED",
            expected_version=obligation.version,
            updated_at_ms=finalized_at_ms,
        )
    return obligation

