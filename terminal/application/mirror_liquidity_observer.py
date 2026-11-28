"""Passive research receipt for a native standalone MIRROR first LIMIT fill.

No decision authority. Only detached, bounded scalars leave the owner path.
"""
from decimal import Decimal
import hashlib

from terminal.market_data.models import BookHealth
from terminal.persistence.sqlite_store import ExecutionApplyResult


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
    source = (book.source_generation, book.source_sequence, book.source_update_id)
    valid = (
        book.health is BookHealth.READY
        and type(decided) is int and decided <= book.received_at_ms
        and 0 <= age <= 2000
        and all(type(value) is int and value >= 0 for value in source)
        and bid is not None and ask is not None and 0 < bid < ask
        and entry == order.price
    )
    classification = "UNKNOWN"
    if valid:
        crossed = bid <= stop if direction == "LONG" else ask >= stop
        classification = "CROSS" if crossed else "ROOM"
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
