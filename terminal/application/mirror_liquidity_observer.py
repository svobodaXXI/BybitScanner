"""Passive research receipt for a native standalone MIRROR first LIMIT fill.

No decision authority. Only detached, bounded scalars leave the owner path.
"""
from decimal import Decimal
import hashlib
from collections.abc import Mapping

import robot_l_shape
from terminal.application.normalization import normalize_limit_price
from terminal.domain.models import OrderSide

from terminal.market_data.models import BookHealth
from terminal.persistence.sqlite_store import ExecutionApplyResult


def classify_planned_stop(book, *, symbol, direction, stop, decided, now_ms):
    """Same immutable book, closing side, existing two-second evidence limit."""
    bid = book.bids[0].price.value if book.bids else None
    ask = book.asks[0].price.value if book.asks else None
    source = (book.source_generation, book.source_sequence, book.source_update_id)
    if not (
        book.symbol == symbol and book.health is BookHealth.READY
        and type(decided) is int and type(now_ms) is int
        and type(book.received_at_ms) is int
        and decided <= book.received_at_ms <= now_ms
        and now_ms - book.received_at_ms <= 2000
        and all(type(value) is int and value >= 0 for value in source)
        and bid is not None and ask is not None and 0 < bid < ask
    ):
        return "UNKNOWN"
    crossed = bid <= stop if direction == "LONG" else ask >= stop
    return "CROSS" if crossed else "ROOM"


def prefill_classification(candidate, order, book, *, instrument, now_ms):
    """Only native standalone MIRROR first entry; no order/protection mutation.

    Recompute the frozen formation stop with the existing buffer and closing
    side normalization. This is NOT a guarantee of the eventual postfill STOP.
    None means not in scope; invalid evidence on a scoped entry is UNKNOWN.
    """
    if (candidate is None or candidate.status != "APPROVED"
            or candidate.signal_snapshot.get("pattern") != "MIRROR"
            or order.filled_quantity != 0
            or order.trading_account_id.value != "paper"):
        return None
    try:
        execution = (candidate.robot_state or {}).get("execution") or {}
        plan = execution.get("mirror")
        if not isinstance(plan, Mapping):
            return "UNKNOWN"
        if plan.get("mode") != "STANDALONE":
            # A native MIRROR first entry has no other supported mode.
            # An unknown mode is invalid evidence, not an out-of-scope order.
            return "UNKNOWN"
        if (candidate.trading_account_id != order.trading_account_id
                or candidate.symbol != order.symbol
                or execution.get("limit_order_id") != order.order_id.value
                or plan.get("decision") != "ATTACHED"
                or instrument.symbol != order.symbol.value):
            return "UNKNOWN"
        terms = robot_l_shape.frozen_terms(candidate.signal_snapshot)
        direction = terms.direction
        if (plan.get("campaign_direction") != direction
                or order.side is not (OrderSide.BUY if direction == "LONG" else OrderSide.SELL)):
            return "UNKNOWN"
        raw = robot_l_shape.preferred_stop(
            candidate.signal_snapshot, terms, tick_size=instrument.tick_size,
        )
        entry = Decimal(str(plan.get("entry_price")))
        if (Decimal(str(plan.get("stop_price"))) != raw or entry != order.price
                or not entry.is_finite() or entry <= 0):
            return "UNKNOWN"
        stop = normalize_limit_price(
            raw, instrument.tick_size,
            OrderSide.SELL if direction == "LONG" else OrderSide.BUY,
        )
        if (not instrument.min_price <= stop <= instrument.max_price
                or not (stop < entry if direction == "LONG" else entry < stop)):
            return "UNKNOWN"
        return classify_planned_stop(
            book, symbol=order.symbol, direction=direction, stop=stop,
            decided=plan.get("decided_at_ms"), now_ms=now_ms,
        )
    except (ValueError, TypeError, ArithmeticError, AttributeError, KeyError):
        return "UNKNOWN"


def first_fill_receipt(candidate, order, book, result, match_event_id):
    """Return research facts, or None for a noneligible/unlinked execution.

    UNKNOWN is not ROOM. This is a planned STOP comparison, not a forecast
    of actual STOP execution or a proof of counterfactual savings.
    """
    if candidate is None or result.apply_result is not ExecutionApplyResult.APPLIED:
        return None
    if (candidate.status != "APPROVED" or candidate.signal_snapshot.get("pattern") != "MIRROR"
            or candidate.trading_account_id.value != "paper"
            or order.trading_account_id != candidate.trading_account_id
            or order.symbol != candidate.symbol or book.symbol != order.symbol
            or order.filled_quantity != 0 or result.order_id != order.order_id):
        return None
    execution = (candidate.robot_state or {}).get("execution") or {}
    plan = execution.get("mirror") or {}
    if (execution.get("limit_order_id") != order.order_id.value
            or plan.get("mode") != "STANDALONE" or plan.get("decision") != "ATTACHED"):
        return None
    event = result.execution_event
    if (event.exec_id != result.exec_id or event.order_id != order.order_id
            or event.trading_account_id != order.trading_account_id
            or event.symbol != order.symbol.value or event.side != order.side):
        return None
    direction = plan.get("campaign_direction")
    decided = plan.get("decided_at_ms")
    entry = Decimal(str(plan.get("entry_price")))
    stop = Decimal(str(plan.get("stop_price")))
    if not (entry.is_finite() and stop.is_finite() and entry > 0 and stop > 0):
        return None
    if not ((direction == "LONG" and order.side.value == "Buy" and stop < entry)
            or (direction == "SHORT" and order.side.value == "Sell" and entry < stop)):
        return None
    bid = book.bids[0].price.value if book.bids else None
    ask = book.asks[0].price.value if book.asks else None
    age = event.executed_at_ms - book.received_at_ms
    classification = (
        classify_planned_stop(book, symbol=order.symbol, direction=direction,
                              stop=stop, decided=decided, now_ms=event.executed_at_ms)
        if entry == order.price else "UNKNOWN"
    )
    return {
        "classification": classification,
        "account": "paper",
        "candidate_revision": candidate.state_revision,
        "snapshot_sha256": candidate.snapshot_sha256,
        "order_id": order.order_id.value,
        "exec_id": result.exec_id.value,
        "match_event_sha256": hashlib.sha256(match_event_id.encode("utf-8")).hexdigest(),
        "direction": direction,
        "planned_entry": str(entry),
        "planned_stop": str(stop),
        "decided_at_ms": decided,
        "order_price": str(order.price),
        "order_quantity": str(order.quantity),
        "matched_qty": str(result.match.filled_quantity.value),
        "matched_vwap": str(result.match.vwap.value),
        "executed_at_ms": event.executed_at_ms,
        "received_at_ms": book.received_at_ms,
        "receipt_age_ms": age,
        "source_generation": book.source_generation,
        "source_sequence": book.source_sequence,
        "source_update_id": book.source_update_id,
        "source_event_at_ms": book.source_event_at_ms,
        "source_matching_engine_cts_ms": book.source_matching_engine_cts_ms,
        "book_health": book.health.value,
        "best_bid": str(bid) if bid is not None else None,
        "best_ask": str(ask) if ask is not None else None,
        "available_depth": book.available_depth,
    }
