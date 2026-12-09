"""Fail-closed PAPER proof of a Robot-owned non-Box manual Market close.

The Robot candidate carries the durable close intent BEFORE dispatch. A
restart can prove the exact execution identity, final FLAT projection, original
entry attestation, fee attribution and realized economics without re-sending
a Market order or inventing historical fills.

CR-ROBOT-CLOSE-ALL-MAX-QTY-001: a position whose confirmed quantity exceeds
the instrument's own maximum Market order quantity cannot close in one
order. The intent then carries an ORDERED list of chunk order_link_ids
(``order_link_ids``) instead of a single one; this proof requires every
listed chunk to have its own confirmed fill, requires their quantities to
sum to exactly ``trade.entry_quantity`` (no more, no less -- a short or
over-filled chunk sequence is never silently accepted), and requires the
position version to have advanced by exactly one durable step per chunk.
Realized economics use the quantity-weighted exit price across every chunk.
A single-chunk close (today's only shape) is the ``len(fills) == 1`` case of
the same proof, byte-identical in outcome to before this file changed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import uuid
from decimal import Decimal, InvalidOperation
from typing import Mapping, Sequence

from terminal.domain.models import (
    Category, CommandId, Controller, Execution, ExecutionDedupKey, ExecutionId,
    OrderId, OrderSide, Origin, PositionSide,
)
from terminal.domain.states import CommandState
from terminal.application.command_identity import CommandIdentityFactory


@dataclass(frozen=True, slots=True)
class RobotManualCloseEvidence:
    exit_time_ms: int
    exit_price: Decimal
    realized_pnl_usdt: Decimal
    realized_pnl_pct: Decimal
    fees_costs_usdt: Decimal


def manual_close_intent_links(intent: Mapping) -> tuple[str, ...] | None:
    """Ordered chunk order_link_ids from a durable close intent.

    Accepts either the current ordered-``chunks`` schema (CR-ROBOT-CLOSE-ALL-
    MAX-QTY-001, one dict per Market chunk) or the pre-chunking single-link
    schema (an in-flight candidate recorded by an older build), never a
    malformed mix of both.
    """
    chunks = intent.get("chunks")
    singular = intent.get("order_link_id")
    if chunks is not None:
        if singular is not None:
            return None
        if (
            not isinstance(chunks, Sequence) or isinstance(chunks, (str, bytes))
            or not chunks
        ):
            return None
        links: list[str] = []
        for chunk in chunks:
            if not isinstance(chunk, Mapping):
                return None
            link = chunk.get("order_link_id")
            if not isinstance(link, str):
                return None
            links.append(link)
        return tuple(links)
    if isinstance(singular, str):
        return (singular,)
    return None


def load_proven_residual_market_fill(store, trade, chunk, *, protective=False) -> Execution | None:
    """Exact local PAPER Market execution, not transport status alone.

    Only the protection path may inspect an unresolved command: an immutable
    applied fill proves its economic effect, and an absent fill proves nothing
    about command completion. The caller must additionally prove the exact
    current position revision before closing. Manual dispatch stays strict.
    """
    link = chunk["order_link_id"]
    command_id = chunk["command_id"]
    if (not isinstance(link, str) or not link.startswith("tw_") or len(link) != 36
            or not isinstance(command_id, str) or not command_id
            or trade.trading_account_id.value != "paper"
            or trade.direction not in ("LONG", "SHORT")):
        raise RuntimeError("Robot residual Market identity unproven")
    command = store.get_command(CommandId(command_id))
    order_id = OrderId("paper-order-" + link)
    key = ExecutionDedupKey(
        trade.trading_account_id, Category.LINEAR, ExecutionId("paper-exec-" + link),
    )
    fill = store.get_execution(key)
    order_fills = store.load_executions_for_order(trade.trading_account_id, order_id)
    side = OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY
    if command is None:
        if protective and fill is None and not order_fills:
            return None
        raise RuntimeError("Robot residual Market command unproven")
    if (
        command.command_id.value != command_id
        or command.trading_account_id != trade.trading_account_id
        or command.category is not Category.LINEAR or command.position_idx != 0
        or command.symbol != trade.symbol or command.command_kind != "create_market"
        or command.side is not side or command.order_link_id != link
        or command.origin is not Origin.TERMINAL_MANUAL
        or command.controller is not Controller.MANUAL
        or command.normalized_quantity is None
        or command.normalized_quantity.value <= 0
        or command.exchange_order_id not in (None, order_id)
    ):
        raise RuntimeError("Robot residual Market command identity unproven")
    if protective and fill is None and not order_fills and command.current_state is not CommandState.FILLED:
        return None
    if (
        fill is None
        or (command.current_state is CommandState.FILLED and command.exchange_order_id != order_id)
        or (command.current_state is not CommandState.FILLED and (
            not protective or command.current_state not in (
                CommandState.SUBMITTING, CommandState.ACKNOWLEDGED,
                CommandState.UNKNOWN, CommandState.RECONCILING,
            )
        ))
        or command.normalized_quantity.value != fill.quantity.value
        or fill.dedup_key != key or fill.order_id != order_id
        or fill.symbol != trade.symbol or fill.side is not side
        or fill.quantity.value <= 0 or fill.price.value <= 0
        or not fill.fee.is_finite() or fill.fee < 0
        or order_fills != (fill,)
    ):
        raise RuntimeError("Robot residual Market fill unproven")
    return fill


def attest_wedge_manual_close_partial(store, trade, candidate, *, historical_closed=False):
    """Reuse the existing immutable partial proof, without requiring current FLAT."""
    from terminal.application.robot_trade_ledger import attest_wedge_partial

    partial = candidate.robot_state["execution"]["wedge_be_partial_intent"]
    fill = load_proven_residual_market_fill(store, trade, partial)
    facts = attest_wedge_partial(
        store, trade, remaining_quantity=trade.entry_quantity - fill.quantity.value,
        historical_closed=historical_closed,
    )
    if (facts.closed_quantity != fill.quantity.value
            or facts.latest_partial_fill_ms != fill.exchange_timestamp_ms):
        raise RuntimeError("Robot residual close partial lineage unproven")
    return fill, facts


def load_wedge_residual_close_prefix(store, trade, candidate, *, protective=False):
    """Prove the original Robot partial and the ordered residual executions.

    A protective exit may win over one trailing, still unexecuted local
    Market intent. No command is cleared, replayed or marked complete here.
    """
    execution = candidate.robot_state["execution"]
    partial = execution["wedge_be_partial_intent"]
    prior, facts = attest_wedge_manual_close_partial(store, trade, candidate)
    intent = execution.get("robot_close_all_manual_intent")
    if intent is None:
        return prior, facts, ()
    if (
        not isinstance(intent, Mapping)
        or intent.get("trade_id") != trade.trade_id
        or intent.get("candidate_id") != candidate.candidate_id
        or intent.get("symbol") != trade.symbol.value
        or intent.get("entry_quantity") != str(trade.entry_quantity)
        or intent.get("entry_position_version") != trade.entry_position_version
        or intent.get("partial_command_id") != partial["command_id"]
        or not isinstance(intent.get("chunks"), list)
        or not intent["chunks"] or intent.get("order_link_id") is not None
    ):
        raise RuntimeError("Robot residual close intent unproven")
    seen_links = {partial["order_link_id"]}
    seen_commands = {partial["command_id"]}
    fills = []
    for index, chunk in enumerate(intent["chunks"]):
        link, command_id = chunk["order_link_id"], chunk["command_id"]
        if link in seen_links or command_id in seen_commands:
            raise RuntimeError("Robot residual close identity reused")
        seen_links.add(link)
        seen_commands.add(command_id)
        fill = load_proven_residual_market_fill(store, trade, chunk, protective=protective)
        if fill is None:
            if not protective or index != len(intent["chunks"]) - 1:
                raise RuntimeError("Robot residual close prefix is incomplete")
            break
        if fill.exchange_timestamp_ms < (fills[-1] if fills else prior).exchange_timestamp_ms:
            raise RuntimeError("Robot residual close time conflicts")
        fills.append(fill)
    return prior, facts, tuple(fills)


def attest_wedge_residual_for_protection(store, trade, candidate, position, *,
                                         remaining_quantity, terminal_fill=None):
    """Prove current exposure or terminal FLAT from the exact applied prefix."""
    prior, facts, fills = load_wedge_residual_close_prefix(
        store, trade, candidate, protective=True,
    )
    quantity = sum((f.quantity.value for f in fills), Decimal(0))
    remaining = facts.remaining_quantity - quantity
    last_ms = (fills[-1] if fills else prior).exchange_timestamp_ms
    version = trade.entry_position_version + 1 + len(fills)
    if (
        position is None or remaining <= 0 or remaining != remaining_quantity
        or position.sync_state not in ("synced", "synchronized")
        or position.position_key.trading_account_id != trade.trading_account_id
        or position.position_key.symbol != trade.symbol
        or position.position_key.category is not Category.LINEAR
        or position.position_key.position_idx != 0
    ):
        raise RuntimeError("Robot residual protection exposure unproven")
    if terminal_fill is None:
        side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        if (position.side is not side or position.quantity.value != remaining
                or position.version != version or position.updated_at_ms != last_ms
                or position.average_entry is None or position.average_entry.value != trade.average_entry):
            raise RuntimeError("Robot residual protection position unproven")
    elif (
        position.side is not PositionSide.FLAT or position.quantity.value != 0
        or position.version != version + 1
        or position.updated_at_ms != terminal_fill.exchange_timestamp_ms
        or terminal_fill.quantity.value != remaining
        or terminal_fill.dedup_key in {f.dedup_key for f in (prior, *fills)}
        or terminal_fill.exchange_timestamp_ms < last_ms
        or terminal_fill.exchange_timestamp_ms <= facts.latest_partial_fill_ms
    ):
        raise RuntimeError("Robot residual protection terminal execution unproven")
    sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
    return replace(
        facts, closed_quantity=facts.closed_quantity + quantity,
        remaining_quantity=remaining,
        realized_gross_pnl=facts.realized_gross_pnl + sum(
            (sign * f.quantity.value * (f.price.value - trade.average_entry) for f in fills),
            Decimal(0),
        ),
        realized_exit_fees=facts.realized_exit_fees + sum((f.fee for f in fills), Decimal(0)),
        latest_partial_fill_ms=last_ms,
    )


def prove_robot_manual_close(
    *, trade, candidate, position, fills: Sequence[Execution] | None,
    entry_fees: Decimal | None, store=None,
) -> RobotManualCloseEvidence | None:
    """Return verified close economics, or None on any missing/mismatched fact.

    ``fills`` must be given in the same order as the intent's chunk links.
    """
    if trade is None or candidate is None or position is None or not fills:
        return None
    state = candidate.robot_state
    if not isinstance(state, Mapping):
        return None
    execution = state.get("execution")
    if not isinstance(execution, Mapping):
        return None
    intent = execution.get("robot_close_all_manual_intent")
    if not isinstance(intent, Mapping):
        return None
    if "wedge_be_partial_intent" not in execution:
        if "partial_command_id" in intent:
            return None
        return _prove_owned_full_close(trade, candidate, position, fills, entry_fees, intent)
    # A previous Robot partial is not itself a manual close. Include it only
    # after independently verifying its exact command/fill and frozen identity.
    try:
        partial = execution["wedge_be_partial_intent"]
        if (store is None or intent.get("partial_command_id") != partial["command_id"]
                or position.sync_state not in ("synced", "synchronized")):
            return None
        prior, facts, residual = load_wedge_residual_close_prefix(store, trade, candidate)
        if (residual != tuple(fills) or entry_fees != facts.total_entry_fees):
            return None
        return _prove_owned_full_close(
            trade, candidate, position, fills, entry_fees, intent,
            prior_partial=(partial["order_link_id"], prior),
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def _prove_owned_full_close(trade, candidate, position, fills, entry_fees, intent,
                            *, prior_partial=None):
    """Live finalization additionally requires the exact current FLAT projection."""
    if trade.exit_time_ms is not None or candidate.status != "OPEN":
        return None
    evidence = _owned_full_close_economics(
        trade, candidate, fills, entry_fees, intent, prior_partial=prior_partial,
    )
    if evidence is None:
        return None
    if (
        position.position_key.trading_account_id != trade.trading_account_id
        or position.position_key.symbol != trade.symbol
        or position.position_key.category is not Category.LINEAR
        or position.position_key.position_idx != 0
        or position.side is not PositionSide.FLAT
        or position.quantity.value != 0
        # Exactly one aggregate PAPER execution per registered chunk.
        or position.version != trade.entry_position_version + len(fills) + int(prior_partial is not None)
        or position.updated_at_ms != evidence.exit_time_ms
    ):
        return None
    return evidence


def _owned_full_close_economics(trade, candidate, fills, entry_fees, intent,
                                *, prior_partial=None):
    """Immutable lot identity, exact fills and economics, not FLAT proof."""
    if trade.pattern == "IKIGAI_BOX":
        return None
    links = manual_close_intent_links(intent)
    if links is None or len(links) != len(fills):
        return None
    if prior_partial is not None:
        link, fill = prior_partial
        links = (link, *links)
        fills = (fill, *fills)
        if len(set(links)) != len(links):
            return None
    for link in links:
        if not link.startswith("tw_") or len(link) != 36:
            return None
    if (
        intent.get("trade_id") != trade.trade_id
        or intent.get("candidate_id") != candidate.candidate_id
        or intent.get("symbol") != trade.symbol.value
        or candidate.symbol != trade.symbol
        or trade.candidate_id != candidate.candidate_id
        or trade.entry_quantity is None
        or trade.entry_quantity <= 0
        or trade.entry_position_version is None
        or intent.get("entry_position_version") != trade.entry_position_version
    ):
        return None
    try:
        frozen_quantity = Decimal(str(intent.get("entry_quantity")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if frozen_quantity != trade.entry_quantity:
        return None
    closing_side = (
        OrderSide.SELL if trade.direction == "LONG"
        else OrderSide.BUY if trade.direction == "SHORT"
        else None
    )
    if closing_side is None:
        return None
    total_quantity = Decimal(0)
    weighted_price = Decimal(0)
    total_fill_fees = Decimal(0)
    last_timestamp = None
    previous_timestamp = trade.entry_time_ms
    for link, fill in zip(links, fills):
        if (
            fill is None
            or fill.dedup_key.trading_account_id != trade.trading_account_id
            or fill.dedup_key.category is not Category.LINEAR
            or fill.dedup_key.exec_id.value != "paper-exec-" + link
            or fill.order_id.value != "paper-order-" + link
            or fill.symbol != trade.symbol
            or fill.side is not closing_side
            or fill.quantity.value <= 0
            # Chunks close in the order they were submitted: each fill must
            # not predate the previous one (or the trade's own entry for the
            # first chunk). Equal timestamps are accepted (same matching tick).
            or fill.exchange_timestamp_ms < previous_timestamp
            or not fill.price.value.is_finite() or fill.price.value <= 0
            or not fill.fee.is_finite() or fill.fee < 0
        ):
            return None
        total_quantity += fill.quantity.value
        weighted_price += fill.quantity.value * fill.price.value
        total_fill_fees += fill.fee
        previous_timestamp = fill.exchange_timestamp_ms
        last_timestamp = fill.exchange_timestamp_ms
    # The whole chunk sequence must account for exactly the attested lot --
    # not a partial sequence (still-open risk) and never more (double fill).
    if total_quantity != trade.entry_quantity:
        return None
    if (
        entry_fees is None
        or not isinstance(entry_fees, Decimal)
        or not entry_fees.is_finite()
        or entry_fees < 0
        or trade.average_entry <= 0
        or trade.entry_quantity * trade.average_entry <= 0
    ):
        return None
    exit_price = weighted_price / total_quantity
    if prior_partial is not None:
        # Weighted exit_price is the whole-lot average, but compute actual
        # gross directly from fills to avoid rounding the average first.
        sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
        gross = sum((sign * f.quantity.value * (f.price.value - trade.average_entry)
                     for f in fills), Decimal(0))
    else:
        gross = (
            total_quantity * (exit_price - trade.average_entry)
            if trade.direction == "LONG"
            else total_quantity * (trade.average_entry - exit_price)
        )
    fees = entry_fees + total_fill_fees
    net_pct = (gross - fees) / (trade.entry_quantity * trade.average_entry) * Decimal("100")
    return RobotManualCloseEvidence(
        exit_time_ms=last_timestamp,
        exit_price=exit_price,
        realized_pnl_usdt=gross,
        realized_pnl_pct=net_pct,
        fees_costs_usdt=fees,
    )


def build_catapult_intent(*, trade, candidate, observation):
    """One deterministic identity per PAPER Wedge lot; no execution authority."""
    from robot_protection import WedgeCatapultObservation
    if (not isinstance(observation, WedgeCatapultObservation)
            or trade.trading_account_id.value != "paper"
            or candidate.trading_account_id != trade.trading_account_id
            or candidate.status != "OPEN" or trade.exit_time_ms is not None
            or candidate.candidate_id != trade.candidate_id
            or candidate.symbol != trade.symbol
            or trade.pattern not in ("Falling Wedge", "Rising Wedge")
            or candidate.signal_snapshot.get("pattern") != trade.pattern
            or trade.direction != ("LONG" if trade.pattern == "Falling Wedge" else "SHORT")
            or observation.candidate_id != candidate.candidate_id
            or observation.state_revision != candidate.state_revision
            or trade.entry_position_version is None or trade.entry_position_version < 1
            or trade.entry_quantity is None or trade.entry_quantity <= 0
            or observation.full_quantity != trade.entry_quantity
            or observation.projected_remaining_net_usdt is not None
            or observation.projected_stop_net_usdt is not None
            or observation.projected_net_usdt > 0):
        raise ValueError("unproven catapult lot or observation")
    return _catapult_identity(trade, observation.state_revision,
                              observation.closed_at_ms, observation.book_received_at_ms,
                              observation.source_sha256, observation.executable_vwap,
                              observation.projected_net_usdt)


def _remainder_catapult_fields(trade, candidate, prior, facts, *, closed_ms, vwap, active_stop, exit_fee_rate):
    """Rebuild the exact remainder and projected economics from owned facts."""
    execution = candidate.robot_state["execution"]
    partial = execution["wedge_be_partial_intent"]
    stop = execution.get("wedge_be_stop_intent")
    qty = facts.remaining_quantity
    if (
        trade.trading_account_id.value != "paper"
        or candidate.trading_account_id != trade.trading_account_id
        or candidate.candidate_id != trade.candidate_id or candidate.symbol != trade.symbol
        or trade.pattern not in ("Falling Wedge", "Rising Wedge")
        or candidate.signal_snapshot.get("pattern") != trade.pattern
        or trade.direction != ("LONG" if trade.pattern == "Falling Wedge" else "SHORT")
        or trade.entry_position_version is None or trade.entry_position_version < 1
        or facts.original_quantity != trade.entry_quantity or facts.average_entry != trade.average_entry
        or not 0 < qty < trade.entry_quantity or facts.closed_quantity + qty != trade.entry_quantity
        or not 0 <= exit_fee_rate < 1
        or not vwap.is_finite() or vwap <= 0 or not active_stop.is_finite() or active_stop <= 0
        or not (vwap > active_stop if trade.direction == "LONG" else vwap < active_stop)
        or facts.latest_partial_fill_ms >= closed_ms - 120_000
        or "robot_close_all_manual_intent" in execution
    ):
        raise ValueError("unproven catapult remainder identity")
    if stop is not None:
        if (stop["partial_command_id"] != partial["command_id"]
                or not isinstance(stop["client_action_id"], str) or not stop["client_action_id"]
                or Decimal(str(stop["stop_price"])) != active_stop):
            raise ValueError("unproven amended catapult STOP")
        stop_fields = {"stop_action_id": stop["client_action_id"]}
    else:
        from terminal.application.robot_trade_ledger import attest_wedge_sufficient_stop
        stop_fields = {"stop_sufficient": attest_wedge_sufficient_stop(
            trade, candidate, facts, active_stop=active_stop,
            exit_fee_rate=exit_fee_rate, not_after_ms=closed_ms,
        )}
    sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
    gross = sign * (vwap - trade.average_entry) * qty
    fee = vwap * qty * exit_fee_rate
    net = gross - facts.total_entry_fees - fee
    net += facts.realized_gross_pnl - facts.realized_exit_fees
    remaining_net = gross - fee - facts.total_entry_fees * qty / trade.entry_quantity
    stop_net = (
        facts.realized_gross_pnl - facts.realized_exit_fees - facts.total_entry_fees
        + sign * (active_stop - trade.average_entry) * qty - active_stop * qty * exit_fee_rate
    )
    if net <= stop_net:
        raise ValueError("catapult remainder does not improve modeled STOP economics")
    return net, {
        "scope": "REMAINDER",
        "partial_command_id": partial["command_id"],
        "partial_exec_id": prior.dedup_key.exec_id.value,
        "partial_fill_ms": facts.latest_partial_fill_ms,
        "remaining_quantity": str(qty),
        "remaining_position_version": trade.entry_position_version + 1,
        **stop_fields,
        "active_stop": str(active_stop),
        "exit_fee_rate": str(exit_fee_rate),
        "projected_remaining_net_usdt": str(remaining_net),
        "projected_stop_net_usdt": str(stop_net),
    }


def build_remainder_catapult_intent(*, store, trade, candidate, observation,
                                   active_stop, exit_fee_rate):
    """One deterministic close identity, bound to the proven earlier partial."""
    from robot_protection import WedgeCatapultObservation
    if (not isinstance(observation, WedgeCatapultObservation)
            or candidate.status != "OPEN" or trade.exit_time_ms is not None
            or observation.candidate_id != candidate.candidate_id
            or observation.state_revision != candidate.state_revision):
        raise ValueError("unproven remainder observation")
    prior, facts = attest_wedge_manual_close_partial(store, trade, candidate)
    net, fields = _remainder_catapult_fields(
        trade, candidate, prior, facts, closed_ms=observation.closed_at_ms,
        vwap=observation.executable_vwap, active_stop=active_stop, exit_fee_rate=exit_fee_rate,
    )
    if (
        observation.full_quantity != facts.remaining_quantity
        or observation.projected_net_usdt != net
        or observation.projected_remaining_net_usdt != Decimal(fields["projected_remaining_net_usdt"])
        or observation.projected_stop_net_usdt != Decimal(fields["projected_stop_net_usdt"])
    ):
        raise ValueError("remainder observation economics conflict")
    return _catapult_identity(
        trade, observation.state_revision, observation.closed_at_ms,
        observation.book_received_at_ms, observation.source_sha256,
        observation.executable_vwap, net, remainder=fields,
    )


def _catapult_identity(trade, revision, closed_ms, book_ms, source, vwap, net, *, remainder=None):
    ids = ("paper", trade.trade_id, trade.candidate_id, trade.symbol.value)
    if (any(not isinstance(x, str) or not x or "\x00" in x for x in ids)
            or type(revision) is not int or revision < 0
            or type(closed_ms) is not int or closed_ms <= 0 or closed_ms % 60_000
            or type(book_ms) is not int or book_ms < closed_ms
            or not isinstance(source, str) or len(source) != 64
            or any(ch not in "0123456789abcdef" for ch in source.lower())
            or not vwap.is_finite() or vwap <= 0 or not net.is_finite()
            or (remainder is None and net > 0)):
        raise ValueError("invalid catapult provenance")
    domain = "robot-wedge-catapult-v1" if remainder is None else "robot-wedge-remainder-catapult-v1"
    digest = hashlib.sha256("\x00".join((domain, *ids)).encode()).hexdigest()[:32]
    identity = CommandIdentityFactory(lambda: uuid.UUID(hex=digest)).create()
    return {
        "version": 1 if remainder is None else (3 if "stop_sufficient" in remainder else 2),
        "exit_reason": "CATAPULT_FULL", "account_id": "paper",
        **(remainder or {}),
        "trade_id": trade.trade_id, "candidate_id": trade.candidate_id,
        "symbol": trade.symbol.value, "direction": trade.direction,
        "entry_quantity": str(trade.entry_quantity),
        "entry_position_version": trade.entry_position_version,
        "source_revision": revision, "closed_at_ms": closed_ms,
        "book_received_at_ms": book_ms, "source_sha256": source,
        "executable_vwap": str(vwap), "projected_net_usdt": str(net),
        "client_action_id": "robot-wedge-catapult-" + digest,
        "command_id": identity.command_id.value, "order_link_id": identity.order_link_id,
    }


def _verified_catapult_intent(*, trade, candidate, command, fill):
    """Verify immutable catapult identity and its exact filled command."""
    try:
        if (trade.trading_account_id.value != "paper"
                or candidate.trading_account_id != trade.trading_account_id
                or trade.pattern not in ("Falling Wedge", "Rising Wedge")
                or candidate.signal_snapshot.get("pattern") != trade.pattern
                or trade.direction != ("LONG" if trade.pattern == "Falling Wedge" else "SHORT")):
            return None
        execution = candidate.robot_state["execution"]
        intent = execution["wedge_catapult_intent"]
        if ("robot_close_all_manual_intent" in execution
                or "wedge_be_partial_intent" in execution):
            return None
        rebuilt = _catapult_identity(
            trade, intent["source_revision"], intent["closed_at_ms"],
            intent["book_received_at_ms"], intent["source_sha256"],
            Decimal(intent["executable_vwap"]), Decimal(intent["projected_net_usdt"]),
        )
        if (dict(intent) != rebuilt
                or candidate.state_revision < intent["source_revision"] + 1):
            return None
        link = intent["order_link_id"]
        side = OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY
        if (command.command_id.value != intent["command_id"]
                or command.current_state is not CommandState.FILLED
                # TradingApplication._create_record persists even Robot-owned
                # PAPER Market commands as TERMINAL_MANUAL/MANUAL. Ownership
                # comes from the independently rebuilt trade-specific intent
                # and exact command/fill IDs, not this legacy transport label.
                or command.controller is not Controller.MANUAL
                or command.origin is not Origin.TERMINAL_MANUAL
                or command.trading_account_id != trade.trading_account_id
                or command.category is not Category.LINEAR or command.position_idx != 0
                or command.symbol != trade.symbol or command.command_kind != "create_market"
                or command.side is not side or command.order_link_id != link
                or command.normalized_quantity.value != trade.entry_quantity
                or command.exchange_order_id != OrderId("paper-order-" + link)
                or fill.exchange_timestamp_ms < intent["book_received_at_ms"]
                or fill.price.value != Decimal(intent["executable_vwap"])):
            return None
        return intent
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _verified_remainder_catapult(store, trade, candidate, command, fill, *, historical=False):
    """Exact immutable v2 intent and both settled executions, not a new order."""
    execution = candidate.robot_state["execution"]
    intent = execution["wedge_catapult_intent"]
    prior, facts = attest_wedge_manual_close_partial(
        store, trade, candidate, historical_closed=historical,
    )
    vwap = Decimal(intent["executable_vwap"])
    net, fields = _remainder_catapult_fields(
        trade, candidate, prior, facts, closed_ms=intent["closed_at_ms"],
        vwap=vwap, active_stop=Decimal(intent["active_stop"]),
        exit_fee_rate=Decimal(intent["exit_fee_rate"]),
    )
    rebuilt = _catapult_identity(
        trade, intent["source_revision"], intent["closed_at_ms"],
        intent["book_received_at_ms"], intent["source_sha256"], vwap, net, remainder=fields,
    )
    if (
        dict(intent) != rebuilt or candidate.state_revision < intent["source_revision"] + 1
        or command is None or command.command_id.value != intent["command_id"]
        or fill is None or fill != load_proven_residual_market_fill(store, trade, intent)
        or fill.quantity.value != facts.remaining_quantity
        or fill.price.value != vwap
        or fill.exchange_timestamp_ms < intent["book_received_at_ms"]
        or fill.dedup_key == prior.dedup_key
    ):
        raise ValueError("unproven remainder catapult fill")
    return intent, prior, facts


def prove_robot_catapult_close(*, trade, candidate, position, command, fill,
                               entry_fees, store=None):
    """Live finalization: exact command, fill AND synchronized FLAT projection."""
    try:
        if candidate.robot_state["execution"]["wedge_catapult_intent"].get("version") in (2, 3):
            if store is None or position.sync_state not in ("synced", "synchronized"):
                return None
            intent, prior, facts = _verified_remainder_catapult(
                store, trade, candidate, command, fill,
            )
            if entry_fees != facts.total_entry_fees:
                return None
            return _prove_owned_full_close(
                trade, candidate, position, (fill,), entry_fees, intent,
                prior_partial=(candidate.robot_state["execution"]["wedge_be_partial_intent"]["order_link_id"], prior),
            )
        intent = _verified_catapult_intent(
            trade=trade, candidate=candidate, command=command, fill=fill,
        )
        if intent is None or position.sync_state not in ("synced", "synchronized"):
            return None
        return _prove_owned_full_close(
            trade, candidate, position, (fill,), entry_fees, intent,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def robot_owned_entry_fees(store, trade) -> Decimal | None:
    """Canonical fees of the attested Robot entry orders, not symbol-wide fees."""
    from terminal.application.robot_breakout_monitor import (
        RobotBreakoutMonitorError, robot_entry_order_ids,
    )

    candidate = store.get_robot_candidate(trade.candidate_id)
    if (candidate is None or candidate.robot_state is None
            or trade.entry_path not in {"LIMIT", "MARKET"}
            or trade.entry_quantity is None):
        return None
    try:
        order_ids = robot_entry_order_ids(
            store, trade.trading_account_id, candidate,
            candidate.robot_state.get("execution") or {}, entry_path=trade.entry_path,
        )
    except RobotBreakoutMonitorError:
        return None
    entry_side = OrderSide.BUY if trade.direction == "LONG" else OrderSide.SELL
    fills = tuple(
        fill
        for order_id in order_ids
        for fill in store.load_executions_for_order(trade.trading_account_id, order_id)
    )
    if (not fills
            or any(fill.symbol != trade.symbol or fill.side is not entry_side for fill in fills)
            or sum((fill.quantity.value for fill in fills), Decimal("0")) != trade.entry_quantity):
        return None
    return sum((fill.fee for fill in fills), Decimal("0"))


def prove_historical_robot_catapult_close(*, trade, candidate, command, fill,
                                          entry_fees, store=None):
    """Re-attest a canonical settled PAPER trade, not today's position.

    Inputs must be durable records from the existing owner ledger. The original
    atomic close transaction supplies the terminal CLOSED/exit attestation;
    immutable command, fill and economics must independently agree. This
    cannot prove current FLAT or authorize a new order. A later Admission
    transaction must prove current ownership/FLAT and all fresh entry gates.
    """
    try:
        if (candidate.status != "CLOSED" or trade.exit_reason != "CATAPULT_FULL"
                or trade.exit_time_ms is None
                or trade.exit_time_ms < trade.entry_time_ms
                or trade.updated_at_ms < trade.exit_time_ms
                or candidate.updated_at_ms < trade.updated_at_ms):
            return None
        prior_partial = None
        if candidate.robot_state["execution"]["wedge_catapult_intent"].get("version") in (2, 3):
            if store is None:
                return None
            intent, prior, facts = _verified_remainder_catapult(
                store, trade, candidate, command, fill, historical=True,
            )
            if entry_fees != facts.total_entry_fees:
                return None
            prior_partial = (candidate.robot_state["execution"]["wedge_be_partial_intent"]["order_link_id"], prior)
        else:
            intent = _verified_catapult_intent(
                trade=trade, candidate=candidate, command=command, fill=fill,
            )
            if intent is None:
                return None
        evidence = _owned_full_close_economics(
            trade, candidate, (fill,), entry_fees, intent, prior_partial=prior_partial,
        )
        if evidence is None or (
            evidence.exit_time_ms, evidence.exit_price,
            evidence.realized_pnl_usdt, evidence.realized_pnl_pct,
            evidence.fees_costs_usdt,
        ) != (
            trade.exit_time_ms, trade.exit_price,
            trade.realized_pnl_usdt, trade.realized_pnl_pct,
            trade.fees_costs_usdt,
        ):
            return None
        return evidence
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def load_historical_robot_catapult_close(store, trade_id: str):
    """Read the exact settled close and owned entry fees from the owner ledger.

    No current projection lookup, order dispatch, persistence or caller-supplied
    fees. A consumer must independently establish current Admission authority.
    """
    from terminal.domain.models import CommandId, ExecutionDedupKey, ExecutionId

    try:
        trade = store.get_robot_trade(trade_id)
        if trade is None or trade.exit_reason != "CATAPULT_FULL":
            return None
        candidate = store.get_robot_candidate(trade.candidate_id)
        if candidate is None or candidate.status != "CLOSED":
            return None
        intent = candidate.robot_state["execution"]["wedge_catapult_intent"]
        command = store.get_command(CommandId(intent["command_id"]))
        fill = store.get_execution(ExecutionDedupKey(
            trade.trading_account_id, Category.LINEAR,
            ExecutionId("paper-exec-" + intent["order_link_id"]),
        ))
        return prove_historical_robot_catapult_close(
            trade=trade, candidate=candidate, command=command, fill=fill,
            entry_fees=robot_owned_entry_fees(store, trade), store=store,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def historical_catapult_fence_released(store, candidate, intent) -> bool:
    """Retire only an exactly settled PAPER close marker, not entry authority.

    Native protection can win after an unapplied catapult. Its resolved
    obligation and immutable fill must agree with the original lot and
    economics; an unfinished competing Market command still fences it.
    """
    try:
        if (not isinstance(intent, dict) or candidate.status != "CLOSED"
                or candidate.trading_account_id.value != "paper"
                or candidate.robot_state["execution"]["wedge_catapult_intent"] != intent):
            return False
        trade = store.get_robot_trade(intent["trade_id"])
        if (trade is None or trade.candidate_id != candidate.candidate_id
                or trade.trading_account_id != candidate.trading_account_id
                or trade.symbol != candidate.symbol
                or trade.pattern not in ("Falling Wedge", "Rising Wedge")
                or candidate.signal_snapshot.get("pattern") != trade.pattern
                or trade.direction != ("LONG" if trade.pattern == "Falling Wedge" else "SHORT")
                or trade.exit_time_ms is None or trade.exit_time_ms < trade.entry_time_ms
                or trade.updated_at_ms < trade.exit_time_ms
                or candidate.updated_at_ms < trade.updated_at_ms):
            return False
        if trade.exit_reason == "CATAPULT_FULL":
            return load_historical_robot_catapult_close(store, trade.trade_id) is not None
        if trade.exit_reason not in ("STOP", "TAKE"):
            return False
        # The serialized PAPER native close may settle the lot instead.
        # Rebuild the original catapult identity, including partial facts.
        qty = trade.entry_quantity
        entry_fees = robot_owned_entry_fees(store, trade)
        gross = Decimal(0)
        fees = entry_fees
        remainder = None
        net = Decimal(intent["projected_net_usdt"])
        vwap = Decimal(intent["executable_vwap"])
        if intent["version"] in (2, 3):
            prior, facts = attest_wedge_manual_close_partial(
                store, trade, candidate, historical_closed=True,
            )
            net, remainder = _remainder_catapult_fields(
                trade, candidate, prior, facts, closed_ms=intent["closed_at_ms"],
                vwap=vwap, active_stop=Decimal(intent["active_stop"]),
                exit_fee_rate=Decimal(intent["exit_fee_rate"]),
            )
            qty = facts.remaining_quantity
            if entry_fees != facts.total_entry_fees:
                return False
            gross = facts.realized_gross_pnl
            fees = facts.total_entry_fees + facts.realized_exit_fees
        elif (intent["version"] != 1
              or "wedge_be_partial_intent" in candidate.robot_state["execution"]):
            return False
        if (qty is None or qty <= 0 or fees is None
                or "robot_close_all_manual_intent" in candidate.robot_state["execution"]
                or candidate.state_revision < intent["source_revision"] + 1
                or intent != _catapult_identity(
                    trade, intent["source_revision"], intent["closed_at_ms"],
                    intent["book_received_at_ms"], intent["source_sha256"],
                    vwap, net, remainder=remainder,
                )):
            return False
        command = store.get_command(CommandId(intent["command_id"]))
        if (store.get_paper_command_by_order_link(trade.trading_account_id,
                                                intent["order_link_id"]) != command
                or (command is not None and (
                    command.current_state not in (CommandState.CANCELLED, CommandState.REJECTED,
                                                  CommandState.FAILED)
                    or command.normalized_quantity is None
                    or command.normalized_quantity.value != qty))
                or load_proven_residual_market_fill(store, trade, intent, protective=True) is not None):
            return False
        obligation = store.get_paper_protection_obligation_for_trade(trade.trade_id)
        if (obligation is None or obligation.status != "RESOLVED"
                or obligation.trading_account_id != trade.trading_account_id
                or obligation.symbol != trade.symbol or obligation.winning_leg != trade.exit_reason
                or obligation.observed_quantity != qty):
            return False
        fill = store.get_execution(ExecutionDedupKey(
            trade.trading_account_id, Category.LINEAR, obligation.exec_id,
        ))
        side = OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY
        if (fill is None or fill.order_id != obligation.order_id
                or fill.symbol != trade.symbol or fill.side is not side
                or fill.quantity.value != qty or fill.fee < 0
                or fill.exchange_timestamp_ms != trade.exit_time_ms
                or fill.exchange_timestamp_ms < intent["book_received_at_ms"]
                or fill.price.value != trade.exit_price
                or store.load_executions_for_order(trade.trading_account_id, obligation.order_id) != (fill,)):
            return False
        sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
        gross = sign * qty * (fill.price.value - trade.average_entry) + gross
        fees += fill.fee
        return (gross == trade.realized_pnl_usdt and fees == trade.fees_costs_usdt
                and (gross - fees) / (trade.entry_quantity * trade.average_entry) * 100
                    == trade.realized_pnl_pct)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return False


def load_historical_robot_wedge_exit_execution_keys(store, trade_id: str) -> tuple[ExecutionDedupKey, ...]:
    """Exact autonomous Market exit keys of one CLOSED PAPER Wedge.

    Reuse the canonical immutable partial/full-close proofs; this read-only
    adapter returns their exact input identities for Diary attribution. It
    grants no current-position, reentry or trading authority. A caller must
    use its existing query-only snapshot and reject ambiguous claims.
    Ordinary manual, emergency and native STOP/TAKE exits are not promoted.
    """
    try:
        trade = store.get_robot_trade(trade_id)
        if (trade is None or trade.trading_account_id.value != "paper"
                or trade.pattern not in ("Falling Wedge", "Rising Wedge")
                or trade.exit_time_ms is None or not trade.exit_reason):
            return ()
        candidate = store.get_robot_candidate(trade.candidate_id)
        if (candidate is None or candidate.status != "CLOSED"
                or candidate.trading_account_id != trade.trading_account_id
                or candidate.symbol != trade.symbol
                or candidate.signal_snapshot.get("pattern") != trade.pattern):
            return ()
        execution = candidate.robot_state["execution"]
        keys = []
        if "wedge_be_partial_intent" in execution:
            partial, _ = attest_wedge_manual_close_partial(
                store, trade, candidate, historical_closed=True,
            )
            keys.append(partial.dedup_key)
        if trade.exit_reason == "CATAPULT_FULL":
            # Never attribute based on the saved reason alone. Reuse the
            # original historical proof, including both fills for v2.
            if load_historical_robot_catapult_close(store, trade_id) is None:
                return ()
            intent = execution["wedge_catapult_intent"]
            fill = load_proven_residual_market_fill(store, trade, intent)
            if fill.dedup_key in keys:
                return ()
            keys.append(fill.dedup_key)
        return tuple(keys)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return ()
