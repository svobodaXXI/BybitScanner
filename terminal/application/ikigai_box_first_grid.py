"""Build deterministic first-grid PAPER order specs from a frozen Box plan.

Pure application adapter only: no admission, persistence, execution or runtime calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib

from terminal.domain.models import OrderId, OrderSide
from terminal.persistence.sqlite_store import BoxOwnedPaperLimitSpec, RobotCandidateRecord


def _decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a frozen decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is invalid") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return result


def build_box_first_grid_specs(
    candidate: RobotCandidateRecord, *, created_at_ms: int,
) -> tuple[BoxOwnedPaperLimitSpec, ...]:
    """Translate one immutable BOX_PLAN_ONLY snapshot into four stable ENTRY specs."""
    if candidate.status != "BOX_PLAN_ONLY":
        raise ValueError("BOX_PLAN_ONLY candidate is required")
    if type(created_at_ms) is not int or created_at_ms < 0:
        raise ValueError("created_at_ms must be a non-negative integer")

    snapshot = candidate.signal_snapshot
    if (snapshot.get("pattern") != "IKIGAI_BOX"
            or snapshot.get("environment") != "PAPER"
            or snapshot.get("execution_authorized") is not False
            or snapshot.get("attempt") != 1):
        raise ValueError("non-executable PAPER Box first attempt is required")

    identity = snapshot.get("identity")
    plan = snapshot.get("plan")
    if not isinstance(identity, dict) or not isinstance(plan, dict):
        raise ValueError("Box identity and plan are required")
    symbol = identity.get("symbol")
    direction = identity.get("direction")
    if not isinstance(symbol, str) or not symbol or symbol != candidate.symbol.value:
        raise ValueError("Box symbol conflicts with candidate")
    if direction not in {"LONG", "SHORT"} or plan.get("direction") != direction:
        raise ValueError("Box direction conflicts with frozen plan")
    if plan.get("execution_authorized") is not False or plan.get("environment") != "PAPER":
        raise ValueError("frozen plan must remain non-executable PAPER")

    prices = plan.get("limit_prices")
    quantities = plan.get("limit_quantities")
    if not isinstance(prices, list) or not isinstance(quantities, list) or len(prices) != 4 or len(quantities) != 4:
        raise ValueError("Box first grid requires four frozen prices and quantities")

    side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
    specs = []
    for slot, (price_value, quantity_value) in enumerate(zip(prices, quantities), start=1):
        price = _decimal(price_value, "LIMIT price")
        quantity = _decimal(quantity_value, "LIMIT quantity")
        digest = hashlib.sha256(
            f"box-first-grid\0{candidate.candidate_id}\0{slot}".encode("utf-8")
        ).hexdigest()
        fingerprint = hashlib.sha256(
            f"{candidate.snapshot_sha256}\0{slot}\0{side.value}\0{price}\0{quantity}".encode("utf-8")
        ).hexdigest()
        specs.append(BoxOwnedPaperLimitSpec(
            slot=slot,
            client_action_id=f"box-entry-{digest}",
            request_fingerprint=fingerprint,
            order_id=OrderId(f"paper-box-entry-{digest}"),
            order_link_id=f"box-entry-{digest}",
            side=side,
            price=price,
            quantity=quantity,
            created_at_ms=created_at_ms,
        ))
    return tuple(specs)


# A different durable mode from BOX_CATCHUP. This is a proposed order intent,
# not the activation gate or the canonical owner's admission transaction.
BOX_IMPULSE_LIMIT_MODE = "BOX_IMPULSE_LIMIT_V1"


@dataclass(frozen=True, slots=True)
class BoxImpulseLimitIntent:
    source_candidate_id: str
    source_snapshot_sha256: str
    candidate_id: str
    state_revision: int
    snapshot_sha256: str
    generation: int
    flow_end_ms: int
    print_facts_sha256: str
    book_received_at_ms: int
    expires_at_ms: int
    order: BoxOwnedPaperLimitSpec
    stop_price: Decimal
    take_price: Decimal
    reserved_loss: Decimal
    net_rr: Decimal
    maximum_allowed_loss: Decimal


def build_box_impulse_limit_intent(
    record: RobotCandidateRecord, source: RobotCandidateRecord,
    receipt, book, *, quantity: Decimal, qty_step: Decimal,
    maximum_allowed_loss_usdt: Decimal, now_ms: int, max_book_age_ms: int,
) -> BoxImpulseLimitIntent | None:
    """One price-bounded LIMIT under the owner-approved vNext first-attempt terms.

    No persistence or execution. The caller must attest the exact fresh observer
    receipt, executable book, instrument bounds, portfolio reservation, READY
    epoch, FLAT/no ownership, coverage and current Admission atomically before
    creation. These supplied facts cannot themselves grant trading authority.
    Old four-slot order ids and old grid/recovery semantics remain unchanged.
    """
    import robot_protection
    from retest_account_risk import position_worst_case_loss_usdt
    from terminal.market_data.models import BookHealth, NormalizedOrderBook
    from terminal.market_data.passive_box_replay import (
        BoxRecentPrintJoin, RECENT_BOX_MAX_AGE_MS, RECENT_BOX_WINDOW_MS,
    )

    try:
        if (type(now_ms) is not int or type(max_book_age_ms) is not int
                or now_ms <= 0 or max_book_age_ms <= 0
                or any(not isinstance(v, Decimal) or not v.is_finite() or v <= 0
                       for v in (quantity, qty_step, maximum_allowed_loss_usdt))
                or quantity % qty_step
                or source.trading_account_id.value != "paper"
                or record.trading_account_id != source.trading_account_id
                or record.symbol != source.symbol or record.status != "APPROVED"
                or source.status != "BOX_PLAN_ONLY"
                or not source.candidate_id.startswith("box-plan-")
                or record.candidate_id != "box-robot-" + source.candidate_id.removeprefix("box-plan-")
                or record.signal_snapshot != {**source.signal_snapshot,
                    "source_box_candidate_id": source.candidate_id}
                or record.robot_state["phase"] != "BOX_ENTRY_READY"
                or record.robot_state["source_box_candidate_id"] != source.candidate_id
                or record.robot_state.get("mirror_parent_candidate_id") is not None
                or record.robot_state.get("execution") not in (None, {})
                or type(record.state_revision) is not int or record.state_revision < 1
                or type(record.updated_at_ms) is not int
                or type(record.approved_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= now_ms):
            return None
        # The original grid planner remains the sole source of frozen bounds,
        # direction, quantities and tick-normalized TAKE/STOP inputs.
        slots = build_box_first_grid_specs(source, created_at_ms=now_ms)
        direction = source.signal_snapshot["plan"]["direction"]
        if (record.robot_state["direction"] != direction
                or any(s.quantity != slots[0].quantity for s in slots)
                or quantity > slots[0].quantity):
            return None
        if not isinstance(receipt, BoxRecentPrintJoin):
            return None
        bound, flow = receipt.absorption, receipt.print_transition
        metric = bound.observation
        if (bound.candidate_id != record.candidate_id
                or bound.state_revision != record.state_revision
                or bound.snapshot_sha256 != record.snapshot_sha256
                or bound.symbol != record.symbol.value or metric.symbol != bound.symbol
                or type(bound.generation) is not int or bound.generation < 0
                or metric.generation != bound.generation or metric.direction != direction
                or receipt.source_complete is not False or receipt.trading_authorized is not False
                or metric.source_complete is not False or metric.trading_authorized is not False
                or receipt.end_ms - receipt.start_ms != RECENT_BOX_WINDOW_MS
                or not record.updated_at_ms < receipt.start_ms < receipt.end_ms
                <= bound.available_at_ms <= now_ms <= receipt.end_ms + RECENT_BOX_MAX_AGE_MS
                or flow.known_at_ms != bound.available_at_ms
                or metric.decision_ms != bound.available_at_ms
                or len(metric.windows) != 2
                or metric.windows[0].start_ms != receipt.start_ms
                or metric.windows[0].end_ms != metric.windows[1].start_ms
                or metric.windows[-1].end_ms != receipt.end_ms
                or type(receipt.matched_prints) is not int or receipt.matched_prints <= 0
                or not isinstance(receipt.print_facts_sha256, str)
                or len(receipt.print_facts_sha256) != 64
                or any(ch not in "0123456789abcdef" for ch in receipt.print_facts_sha256)
                or metric.adverse_quote_break is not False
                or metric.minimum_depth_notional <= 0
                or not metric.repeated_recovery_observed
                or not (flow.buy_wave_accelerating if direction == "LONG"
                        else flow.sell_wave_accelerating)):
            return None
        if (not isinstance(book, NormalizedOrderBook)
                or book.symbol != source.symbol or book.health is not BookHealth.READY
                or type(book.received_at_ms) is not int
                or not 0 <= now_ms - book.received_at_ms <= max_book_age_ms
                or not book.bids or not book.asks
                or book.bids[0].price.value >= book.asks[0].price.value):
            return None
        if any(stamp is not None and (type(stamp) is not int
                or not 0 <= stamp <= now_ms) for stamp in (
                    book.source_event_at_ms, book.source_matching_engine_cts_ms)):
            return None
        side = slots[0].side
        price = (book.asks[0].price.value if direction == "LONG"
                 else book.bids[0].price.value)
        inputs = source.signal_snapshot["inputs"]
        tick = _decimal(inputs["tick_size"], "frozen tick")
        if (not isinstance(price, Decimal) or not price.is_finite()
                or price <= 0 or price % tick):
            return None
        p1, p4 = slots[0].price, slots[3].price
        if not (p4 < price <= p1 if direction == "LONG" else p1 <= price < p4):
            return None
        stop = robot_protection.box_stop_for_actual_entry(
            source.signal_snapshot, average_entry=price,
        )
        rr = robot_protection.box_actual_fill_net_rr(
            source.signal_snapshot, average_entry=price, stop=stop,
        )
        take = _decimal(source.signal_snapshot["plan"]["take_price"], "frozen TAKE")
        # Conservatively use the greater frozen fee on both entry and STOP.
        # No invented slippage allowance or unlimited account-risk budget.
        fee_rates = tuple(Decimal(inputs[k]) for k in ("entry_fee_rate", "stop_fee_rate"))
        if any(not fee.is_finite() or not 0 <= fee < 1 for fee in fee_rates):
            return None
        loss = position_worst_case_loss_usdt(
            direction=direction, quantity=quantity, entry_price=price,
            stop_price=stop, fee_rate=max(fee_rates),
        )
        if rr < 2 or loss is None or loss <= 0 or loss > maximum_allowed_loss_usdt:
            return None
        # One stable identity for the first attempt, not one identity per poll.
        identity = hashlib.sha256(
            f"{BOX_IMPULSE_LIMIT_MODE}\0{source.candidate_id}\0{record.candidate_id}".encode()
        ).hexdigest()
        action_id = f"box-impulse-entry-{identity}"
        fingerprint = hashlib.sha256(
            f"{record.snapshot_sha256}\0{record.state_revision}\0{side.value}\0"
            f"{price}\0{quantity}\0{stop}\0{take}\0{receipt.print_facts_sha256}".encode()
        ).hexdigest()
        order = BoxOwnedPaperLimitSpec(
            slot=1, client_action_id=action_id, request_fingerprint=fingerprint,
            order_id=OrderId(f"paper-{action_id}"), order_link_id=action_id,
            side=side, price=price, quantity=quantity, created_at_ms=now_ms,
        )
        return BoxImpulseLimitIntent(
            source.candidate_id, source.snapshot_sha256, record.candidate_id,
            record.state_revision, record.snapshot_sha256, bound.generation,
            receipt.end_ms, receipt.print_facts_sha256, book.received_at_ms,
            min(receipt.end_ms + RECENT_BOX_MAX_AGE_MS,
                book.received_at_ms + max_book_age_ms),
            order, stop, take, loss, rr, maximum_allowed_loss_usdt,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError,
            robot_protection.RobotProtectionError):
        return None
