"""Atomic first Triangle impulse entry through canonical PAPER Admission/Limit owner.

The caller supplies only already available pinned flow, executable book,
coverage, instrument and daily marks. No second executor, exchange requests,
or autonomous candidate admission.
"""
from __future__ import annotations

from decimal import Decimal

from robot_entry_limit import (
    TRIANGLE_IMPULSE_LIMIT_MODE, WEDGE_IMPULSE_LIMIT_MODE,
    triangle_impulse_intent_matches_source, freeze_wedge_impulse_intent,
    L_SHAPE_IMPULSE_LIMIT_MODE, freeze_l_shape_impulse_intent,
)
from terminal.api.models import CommandResultStatus
from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit
from terminal.application.robot_admission import (
    PAPER_ACCOUNT_ID, reserve_triangle_first_impulse, read_wedge_impulse_reservation,
    read_l_shape_impulse_reservation,
)
from terminal.application.robot_reentry_adapter import REENTRY_ADVERSE_SLIPPAGE_FRACTION
from terminal.persistence.sqlite_store import PersistenceError

TRIANGLE_IMPULSE_ENTRY_PHASE = "TRIANGLE_IMPULSE_ENTRY"
WEDGE_IMPULSE_ENTRY_PHASE = "WEDGE_IMPULSE_ENTRY"
L_SHAPE_IMPULSE_ENTRY_PHASE = "L_SHAPE_IMPULSE_ENTRY"


class _RollbackEntry(PersistenceError):
    """Expected failure after reservation/order write: roll back the entire unit."""


def commit_triangle_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000,
):
    """Commit first risk reservation, real ENTRY and exact candidate link together.

    create_entry MUST be the canonical serialized PAPER LIMIT guard with
    explicit participation in this Admission transaction. The new durable
    mode remains fenced until its specific live-source matcher is wired.
    An unproven account commitment is never silently omitted from headroom.
    """
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=False)


def commit_wedge_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000,
):
    """Reuse the atomic native owner transaction and existing first-attempt risk.

    Not a runtime binding: the Wedge matcher/finalizer/restart must be wired
    before production can call this primitive.
    """
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=True)


def commit_l_shape_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000,
):
    """Atomic native first L-shape entry; runtime binding is a separate caller."""
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=False, l_shape=True)


def _commit_boundary_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, daily_marks,
    clock_ms, create_entry, max_book_age_ms, wedge, l_shape=False,
):
    patterns = ("L-shape",) if l_shape else (
        ("Falling Wedge", "Rising Wedge") if wedge else ("Triangle Compression",))
    mode = L_SHAPE_IMPULSE_LIMIT_MODE if l_shape else (
        WEDGE_IMPULSE_LIMIT_MODE if wedge else TRIANGLE_IMPULSE_LIMIT_MODE)
    phase = L_SHAPE_IMPULSE_ENTRY_PHASE if l_shape else (
        WEDGE_IMPULSE_ENTRY_PHASE if wedge else TRIANGLE_IMPULSE_ENTRY_PHASE)
    intent_key = "l_shape_impulse_intent" if l_shape else (
        "wedge_impulse_intent" if wedge else "triangle_impulse_intent")
    if store.in_robot_admission_transaction():
        raise ValueError("Boundary impulse entry owns its Admission transaction")
    account = PAPER_ACCOUNT_ID
    try:
        with store.robot_admission_transaction():
            record = store.get_robot_candidate(candidate_id)
            if (record is None or record.trading_account_id != account
                    or record.status != "APPROVED" or record.state_revision != expected_revision
                    or record.signal_snapshot.get("pattern") not in patterns):
                return None
            # Reuse the current conservative account-risk collector. It
            # refuses unknown/unbounded pending obligations (including
            # non-Box working LIMITs) rather than inventing spare capacity.
            maximum = _box_impulse_account_limit(
                store, account, now_ms=clock_ms(), daily_marks=daily_marks)
            if maximum is None or not maximum.is_finite() or maximum <= 0:
                return None
            book = get_book(record.symbol.value)
            reserve = (read_l_shape_impulse_reservation if l_shape else
                       read_wedge_impulse_reservation if wedge else reserve_triangle_first_impulse)
            reserved = reserve(
                store, candidate_id=candidate_id, expected_revision=expected_revision,
                expected_ready_version=expected_ready_version,
                get_pinned_receipt=get_pinned_receipt, get_book=lambda _: book,
                coverage_ready=coverage_ready, tick_size=tick_size, clock_ms=clock_ms,
                max_book_age_ms=max_book_age_ms,
            )
            if reserved is None:
                return None
            quote, intent, proposal = reserved
            receipt = get_pinned_receipt(record)
            def source_current():
                if not (clock_ms() <= intent["expires_at_ms"]
                        and coverage_ready(record.symbol.value) is True
                        and get_book(record.symbol.value) == book
                        and get_pinned_receipt(record) == receipt):
                    return False
                if wedge or l_shape:
                    freeze = freeze_l_shape_impulse_intent if l_shape else freeze_wedge_impulse_intent
                    # Reconstruct the identical original quote from retained facts.
                    # Never move its original decision clock or deadline.
                    from robot_entry_limit import RobotEntryLimitError
                    try:
                        return (freeze(
                            record, receipt, book, ready_version=expected_ready_version,
                            tick_size=tick_size, now_ms=intent["decision_ms"],
                            max_book_age_ms=max_book_age_ms) == (quote, intent)
                            and store.get_robot_reentry_attempt_index(account, candidate_id) == 1
                            and store.get_robot_reentry_attempt_risk(account, candidate_id) == proposal)
                    except (RobotEntryLimitError, PersistenceError):
                        return False
                return triangle_impulse_intent_matches_source(
                    intent, record, receipt, ready_version=expected_ready_version)
            if (not source_current()
                    or store.get_robot_paper_limit_by_create_action(
                        account, record.symbol, intent["client_action_id"]) is not None):
                raise _RollbackEntry("Triangle source/action no longer pristine")
            # This creates the actual normalized quantity and native Robot
            # ENTRY origin marker in the SAME uncommitted transaction.
            result = create_entry(quote.request)
            if (getattr(result, "status", None) is not CommandResultStatus.COMPLETED
                    or getattr(result, "reason_code", None) == "duplicate_action"
                    or not getattr(result, "order_id", None)):
                raise _RollbackEntry("Triangle native LIMIT guard rejected")
            order = store.get_robot_paper_limit_by_create_action(
                account, record.symbol, intent["client_action_id"])
            if (order is None or order.order_id.value != result.order_id
                    or order.trading_account_id != account or order.symbol != record.symbol
                    or order.side != quote.request.side or order.price != quote.quoted_price
                    or order.quantity <= 0 or order.filled_quantity != 0
                    or order.status != "open"
                    or not intent["decision_ms"] <= order.created_at_ms <= clock_ms()
                       <= intent["expires_at_ms"]
                    or store.load_active_robot_entry_orders(account, record.symbol).get(
                        order.order_id.value) != (record.symbol, expected_ready_version)):
                raise _RollbackEntry("Triangle owned normalized LIMIT not proven")
            risk = order.quantity * (
                quote.worst_loss_per_base_usdt
                + quote.quoted_price * REENTRY_ADVERSE_SLIPPAGE_FRACTION)
            maximum = min(maximum, proposal if wedge or l_shape else proposal.reserved_risk_usdt)
            if not risk.is_finite() or not 0 < risk <= maximum or not source_current():
                raise _RollbackEntry("Triangle normalized risk or source no longer admissible")
            intent.update(order_id=order.order_id.value, quantity=str(order.quantity),
                          reserved_loss=str(risk), maximum_allowed_loss=str(maximum))
            execution = {
                "entry_mode": mode,
                "entry_admission_version": expected_ready_version,
                intent_key: intent,
                "limit_order_id": order.order_id.value,
            }
            # No invented candle breakout/retest; the direction is bound by
            # the original intrabar receipt, in its own owned execution phase.
            return store.save_robot_candidate_state(
                record.candidate_id, status="APPROVED", expected_revision=record.state_revision,
                updated_at_ms=clock_ms(), robot_state={
                    **record.robot_state,
                    "phase": phase,
                    "direction": quote.direction, "execution": execution,
                },
            )
    except _RollbackEntry:
        return None


def wedge_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=True)


def triangle_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False)


def l_shape_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False, l_shape=True)


def _boundary_owned_order_identity_valid(record, order, *, wedge, l_shape=False) -> bool:
    """Durable identity, independent of whether the source is still live.

    Required for cancellation and protection even after restart/expiry.
    """
    try:
        execution = record.robot_state["execution"]
        intent = execution["l_shape_impulse_intent" if l_shape else
                           "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
        mode = L_SHAPE_IMPULSE_LIMIT_MODE if l_shape else (
            WEDGE_IMPULSE_LIMIT_MODE if wedge else TRIANGLE_IMPULSE_LIMIT_MODE)
        if l_shape:
            from robot_l_shape import frozen_terms
            if (record.signal_snapshot["pattern"] != "L-shape"
                    or frozen_terms(record.signal_snapshot).direction != record.robot_state["direction"]):
                return False
        return (
            record.trading_account_id == PAPER_ACCOUNT_ID
            and record.signal_snapshot["pattern"] in (("L-shape",) if l_shape else (
                ("Falling Wedge", "Rising Wedge") if wedge else ("Triangle Compression",)))
            and (not wedge or record.robot_state["direction"] ==
                 {"Falling Wedge": "LONG", "Rising Wedge": "SHORT"}[record.signal_snapshot["pattern"]])
            and record.robot_state["phase"] == (L_SHAPE_IMPULSE_ENTRY_PHASE if l_shape else
                WEDGE_IMPULSE_ENTRY_PHASE if wedge else TRIANGLE_IMPULSE_ENTRY_PHASE)
            and execution["entry_mode"] == mode
            and intent["version"] == mode
            and intent["candidate_id"] == record.candidate_id
            and intent["snapshot_sha256"] == record.snapshot_sha256
            and intent["symbol"] == record.symbol.value
            and intent["direction"] == record.robot_state["direction"]
            and intent["direction"] in ("LONG", "SHORT")
            and intent["side"] == ("Buy" if intent["direction"] == "LONG" else "Sell")
            and order.trading_account_id == PAPER_ACCOUNT_ID
            and order.symbol == record.symbol
            and execution["limit_order_id"] == intent["order_id"] == order.order_id.value
            and order.side.value == intent["side"]
            and order.price == Decimal(intent["price"]) > 0
            and order.quantity == Decimal(intent["quantity"]) > 0
            and 0 <= order.filled_quantity <= order.quantity
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return False


def wedge_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    return _boundary_impulse_entry_window_valid(
        record, order, ready_version=ready_version, event_ms=event_ms, now_ms=now_ms, wedge=True)


def triangle_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    return _boundary_impulse_entry_window_valid(
        record, order, ready_version=ready_version, event_ms=event_ms, now_ms=now_ms, wedge=False)


def l_shape_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    return _boundary_impulse_entry_window_valid(
        record, order, ready_version=ready_version, event_ms=event_ms, now_ms=now_ms,
        wedge=False, l_shape=True)


def _boundary_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms, wedge, l_shape=False):
    """No new epoch, partial fill or expired wave may authorize another fill."""
    try:
        if not _boundary_owned_order_identity_valid(record, order, wedge=wedge, l_shape=l_shape):
            return False
        execution = record.robot_state["execution"]
        intent = execution["l_shape_impulse_intent" if l_shape else
                           "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
        decision, expires = intent["decision_ms"], intent["expires_at_ms"]
        return (
            record.status == "APPROVED" and order.status == "open"
            and order.filled_quantity == 0
            and all(type(v) is int for v in (
                ready_version, event_ms, now_ms, decision, expires,
                intent["entry_admission_version"], intent["flow_end_ms"]))
            and execution["entry_admission_version"] == intent["entry_admission_version"] == ready_version
            and expires == intent["flow_end_ms"] + RECENT_BOX_MAX_AGE_MS
            and 0 <= decision <= order.created_at_ms <= event_ms <= now_ms <= expires
            and 0 < Decimal(intent["reserved_loss"]) <= Decimal(intent["maximum_allowed_loss"])
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return False
