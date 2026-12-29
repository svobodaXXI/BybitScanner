"""Atomic first Triangle impulse entry through canonical PAPER Admission/Limit owner.

The caller supplies only already available pinned flow, executable book,
coverage, instrument and daily marks. No second executor, exchange requests,
or autonomous candidate admission.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from robot_entry_limit import (
    TRIANGLE_IMPULSE_LIMIT_MODE, WEDGE_IMPULSE_LIMIT_MODE,
    triangle_impulse_intent_matches_source, freeze_wedge_impulse_intent,
    L_SHAPE_IMPULSE_LIMIT_MODE, freeze_l_shape_impulse_intent,
    MIRROR_IMPULSE_LIMIT_MODE, freeze_mirror_impulse_intent,
    HEAD_SHOULDERS_IMPULSE_LIMIT_MODE, head_shoulders_impulse_intent_matches_source,
)
from robot_state_machine import TRIANGLE_PATTERN, TRIANGLE_PATTERNS, triangle_pattern_directions
from terminal.api.models import CommandResultStatus
from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit, _box_reject
from terminal.application.robot_admission import (
    PAPER_ACCOUNT_ID, reserve_triangle_first_impulse, read_wedge_impulse_reservation,
    read_l_shape_impulse_reservation, read_mirror_impulse_reservation,
    reserve_head_shoulders_first_impulse,
)
from terminal.application.robot_reentry_adapter import REENTRY_ADVERSE_SLIPPAGE_FRACTION
from terminal.persistence.sqlite_store import PersistenceError

TRIANGLE_IMPULSE_ENTRY_PHASE = "TRIANGLE_IMPULSE_ENTRY"
WEDGE_IMPULSE_ENTRY_PHASE = "WEDGE_IMPULSE_ENTRY"
L_SHAPE_IMPULSE_ENTRY_PHASE = "L_SHAPE_IMPULSE_ENTRY"
MIRROR_IMPULSE_ENTRY_PHASE = "MIRROR_IMPULSE_ENTRY"
HEAD_SHOULDERS_IMPULSE_ENTRY_PHASE = "HEAD_SHOULDERS_IMPULSE_ENTRY"
_HEAD_SHOULDERS_DIRECTIONS = {"Head and Shoulders": "SHORT", "Inverse Head and Shoulders": "LONG"}


@dataclass(frozen=True)
class PreparedMirrorCampaign:
    """Off-owner existing campaign decision and exact prior-attempt facts."""
    candidate_id: str
    revision: int
    snapshot_sha256: str
    siblings_and_trades: tuple
    attachment: Mapping


def _mirror_campaign_facts(store, record):
    import mirror_retest_robot as mirror
    siblings = store.load_robot_candidates_for_symbol(PAPER_ACCOUNT_ID, record.symbol)
    return tuple((item, store.get_robot_trade(f"robot-trade-{item.candidate_id}")
                  if mirror.is_attached((item.robot_state or {}).get("execution"))
                  else None) for item in siblings)


def prepare_mirror_impulse_campaign(store, record, quote, *, decide):
    """Use the existing MIRROR replay/risk policy OFF the writer transaction.

    The caller must pass the actual native quote, not the old reference LIMIT.
    Any change to sibling ownership or attached trade facts invalidates it.
    No second campaign or network request is created inside Admission.
    """
    import mirror_retest_robot as mirror
    if store.in_robot_admission_transaction():
        raise ValueError("MIRROR campaign preparation cannot run inside Admission")
    try:
        if (record.trading_account_id != PAPER_ACCOUNT_ID or record.status != "APPROVED"
                or record.signal_snapshot.get("pattern") != "MIRROR"
                or store.get_robot_candidate(record.candidate_id) != record):
            return None
        before = _mirror_campaign_facts(store, record)
        attachment = decide(record, quote)
        if (not isinstance(attachment, Mapping)
                or attachment.get("decision") != mirror.ATTACHED
                or _mirror_campaign_facts(store, record) != before
                or store.get_robot_candidate(record.candidate_id) != record):
            return None
        return PreparedMirrorCampaign(record.candidate_id, record.state_revision,
                                      record.snapshot_sha256, before, deepcopy(attachment))
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return None


def _mirror_campaign_current(store, record, quote, intent, prepared, *, now_ms):
    """Pure durable recheck. Never replays candles or reads external risk here."""
    import mirror_retest_robot as mirror
    try:
        if not isinstance(prepared, PreparedMirrorCampaign):
            return False
        decision = prepared.attachment
        stamp = decision["decided_at_ms"]
        state = decision["state"]
        return (
            (prepared.candidate_id, prepared.revision, prepared.snapshot_sha256)
            == (record.candidate_id, record.state_revision, record.snapshot_sha256)
            and store.get_robot_candidate(record.candidate_id) == record
            and decision["strategy_id"] == mirror.STRATEGY_ID
            and decision["decision"] == mirror.ATTACHED and decision["mode"] == "STANDALONE"
            and decision["campaign_direction"] == quote.direction
            and isinstance(decision["campaign_id"], str) and bool(decision["campaign_id"])
            and state["phase"] == mirror.PHASE_CAMPAIGN_ACTIVE
            and not state.get("data_blocked")
            and type(stamp) is int and type(now_ms) is int
            and intent["flow_available_at_ms"] <= stamp <= now_ms <= intent["expires_at_ms"]
            and stamp // mirror.COARSE_MS == now_ms // mirror.COARSE_MS
            and Decimal(decision["entry_price"]) == quote.quoted_price
            and Decimal(decision["stop_price"]) == quote.stop_price
            and Decimal(decision["target_price"]) == quote.take_price
            and all(Decimal(decision[key]).is_finite() and Decimal(decision[key]) > 0
                    for key in ("one_wv_usdt", "r0_usdt", "worst_case_usdt", "budget_cap_usdt"))
            and _mirror_campaign_facts(store, record) == prepared.siblings_and_trades
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return False


class _RollbackEntry(PersistenceError):
    """Expected failure after reservation/order write: roll back the entire unit."""


def commit_triangle_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000, rejection=None,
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
        max_book_age_ms=max_book_age_ms, wedge=False, rejection=rejection)


def commit_wedge_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000, rejection=None,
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
        max_book_age_ms=max_book_age_ms, wedge=True, rejection=rejection)


def commit_l_shape_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000, rejection=None,
):
    """Atomic native first L-shape entry; runtime binding is a separate caller."""
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=False, l_shape=True, rejection=rejection)


def commit_mirror_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, prepared_campaign, max_book_age_ms=1000, rejection=None,
):
    """Atomic first MIRROR order with both existing risk contracts."""
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=False, mirror=True,
        prepared_campaign=prepared_campaign, rejection=rejection)


def commit_head_shoulders_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    daily_marks, clock_ms, create_entry, max_book_age_ms=1000, rejection=None,
):
    """Atomic H&S first entry primitive; runtime/fill binding still separate."""
    return _commit_boundary_impulse_entry(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=daily_marks, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=False, head_shoulders=True, rejection=rejection)


def commit_simulation_wedge_impulse_entry(
    store, *, account, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size,
    clock_ms, create_entry, risk_reader, max_book_age_ms=1000, rejection=None,
):
    if account == PAPER_ACCOUNT_ID:
        return _box_reject(rejection, "COMMIT_SIMULATION_ACCOUNT")
    return _commit_boundary_impulse_entry(
        store, account=account, risk_reader=risk_reader,
        candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version,
        get_pinned_receipt=get_pinned_receipt, get_book=get_book,
        coverage_ready=coverage_ready, tick_size=tick_size,
        daily_marks=None, clock_ms=clock_ms, create_entry=create_entry,
        max_book_age_ms=max_book_age_ms, wedge=True, rejection=rejection)


def _commit_boundary_impulse_entry(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, daily_marks,
    clock_ms, create_entry, max_book_age_ms, wedge, l_shape=False, mirror=False,
    prepared_campaign=None, rejection=None, head_shoulders=False,
    account=PAPER_ACCOUNT_ID, risk_reader=None,
):
    patterns = tuple(_HEAD_SHOULDERS_DIRECTIONS) if head_shoulders else (
        ("MIRROR",) if mirror else ("L-shape",) if l_shape else (
            ("Falling Wedge", "Rising Wedge") if wedge else TRIANGLE_PATTERNS))
    mode = HEAD_SHOULDERS_IMPULSE_LIMIT_MODE if head_shoulders else (
        MIRROR_IMPULSE_LIMIT_MODE if mirror else L_SHAPE_IMPULSE_LIMIT_MODE if l_shape else (
            WEDGE_IMPULSE_LIMIT_MODE if wedge else TRIANGLE_IMPULSE_LIMIT_MODE))
    phase = HEAD_SHOULDERS_IMPULSE_ENTRY_PHASE if head_shoulders else (
        MIRROR_IMPULSE_ENTRY_PHASE if mirror else L_SHAPE_IMPULSE_ENTRY_PHASE if l_shape else (
            WEDGE_IMPULSE_ENTRY_PHASE if wedge else TRIANGLE_IMPULSE_ENTRY_PHASE))
    intent_key = "head_shoulders_impulse_intent" if head_shoulders else (
        "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else (
            "wedge_impulse_intent" if wedge else "triangle_impulse_intent"))
    if store.in_robot_admission_transaction():
        raise ValueError("Boundary impulse entry owns its Admission transaction")
    simulation = account != PAPER_ACCOUNT_ID
    if simulation:
        if (not wedge or l_shape or mirror or head_shoulders
                or not account.value.startswith("simulation:")
                or not account.value.removeprefix("simulation:")
                or getattr(store, "_allow_simulation_box_accounts", False) is not True
                or risk_reader is None):
            return _box_reject(rejection, "COMMIT_SIMULATION_ACCOUNT")
    elif risk_reader is not None:
        return _box_reject(rejection, "COMMIT_PAPER_RISK_OVERRIDE")
    try:
        with store.robot_admission_transaction():
            record = store.get_robot_candidate(candidate_id)
            if (record is None or record.trading_account_id != account
                    or record.status != "APPROVED" or record.state_revision != expected_revision
                    or record.signal_snapshot.get("pattern") not in patterns):
                return _box_reject(rejection, "COMMIT_CANDIDATE_OR_REVISION")
            # Reuse the current conservative account-risk collector. It
            # refuses unknown/unbounded pending obligations (including
            # non-Box working LIMITs) rather than inventing spare capacity.
            portfolio_facts = []
            if simulation:
                maximum, facts = risk_reader(
                    store, account, now_ms=clock_ms(), daily_marks=daily_marks)
                if facts is not None:
                    return _box_reject(rejection, "COMMIT_SIMULATION_FACTS")
            else:
                maximum = _box_impulse_account_limit(
                    store, account, now_ms=clock_ms(), daily_marks=daily_marks,
                    portfolio_out=portfolio_facts, rejection=rejection)
            if maximum is None or not maximum.is_finite() or maximum <= 0:
                return _box_reject(rejection, "COMMIT_ACCOUNT_RISK")
            book = get_book(record.symbol.value)
            reserve = (reserve_head_shoulders_first_impulse if head_shoulders else
                       read_mirror_impulse_reservation if mirror else read_l_shape_impulse_reservation if l_shape else
                       read_wedge_impulse_reservation if wedge else reserve_triangle_first_impulse)
            try:
                reserved = reserve(
                    store, candidate_id=candidate_id, expected_revision=expected_revision,
                    expected_ready_version=expected_ready_version,
                    get_pinned_receipt=get_pinned_receipt, get_book=lambda _: book,
                    coverage_ready=coverage_ready, tick_size=tick_size, clock_ms=clock_ms,
                    max_book_age_ms=max_book_age_ms, rejection=rejection,
                    portfolio_facts=(portfolio_facts[0] if portfolio_facts else None),
                    **({'account': account} if simulation else {}),
                )
            except PersistenceError as error:
                if wedge or l_shape or mirror:
                    raise
                # A canonical Triangle reservation can refuse a STOP retry.
                # Roll back the complete owner transaction, never leave an
                # attempted reservation or uncertain order behind.
                _box_reject(rejection, "COMMIT_TRIANGLE_RESERVATION_ROLLBACK")
                raise _RollbackEntry("Triangle campaign reservation refused") from error
            if reserved is None:
                return _box_reject(rejection, "COMMIT_RESERVATION_REFUSED")
            quote, intent, proposal = reserved
            attempt_index = store.get_robot_reentry_attempt_index(account, candidate_id)
            receipt = get_pinned_receipt(record)
            def source_current():
                if not (clock_ms() <= intent["expires_at_ms"]
                        and coverage_ready(record.symbol.value) is True
                        and get_book(record.symbol.value) == book
                        and get_pinned_receipt(record) == receipt):
                    return False
                if mirror and not _mirror_campaign_current(
                        store, record, quote, intent, prepared_campaign, now_ms=clock_ms()):
                    return False
                if wedge or l_shape or mirror:
                    freeze = (freeze_mirror_impulse_intent if mirror else
                              freeze_l_shape_impulse_intent if l_shape else freeze_wedge_impulse_intent)
                    # Reconstruct the identical original quote from retained facts.
                    # Never move its original decision clock or deadline.
                    from robot_entry_limit import RobotEntryLimitError
                    try:
                        return (freeze(
                            record, receipt, book, ready_version=expected_ready_version,
                            tick_size=tick_size, now_ms=intent["decision_ms"],
                            max_book_age_ms=max_book_age_ms,
                            **({"account": account.value}
                               if wedge else {})) == (quote, intent)
                            and (attempt_index == 1 or attempt_index in (2, 3))
                            and store.get_robot_reentry_attempt_index(account, candidate_id) == attempt_index
                            and store.get_robot_reentry_attempt_risk(account, candidate_id) == proposal)
                    except (RobotEntryLimitError, PersistenceError):
                        return False
                matcher = (head_shoulders_impulse_intent_matches_source if head_shoulders
                           else triangle_impulse_intent_matches_source)
                return (
                    (not head_shoulders or proposal.previous_stop_exec_id is None)
                    and attempt_index in ((2, 3) if proposal.previous_stop_exec_id is not None else (1,))
                    and store.get_robot_reentry_attempt_index(account, candidate_id) == attempt_index
                    and store.get_robot_reentry_attempt_risk(account, candidate_id) == proposal.reserved_risk_usdt
                    and matcher(intent, record, receipt, ready_version=expected_ready_version))
            if (not source_current()
                    or store.get_robot_paper_limit_by_create_action(
                        account, record.symbol, intent["client_action_id"]) is not None):
                _box_reject(rejection, "COMMIT_SOURCE_OR_ACTION_CHANGED")
                raise _RollbackEntry("Triangle source/action no longer pristine")
            # This creates the actual normalized quantity and native Robot
            # ENTRY origin marker in the SAME uncommitted transaction.
            result = create_entry(quote.request)
            if (getattr(result, "status", None) is not CommandResultStatus.COMPLETED
                    or getattr(result, "reason_code", None) == "duplicate_action"
                    or not getattr(result, "order_id", None)):
                _box_reject(rejection, "COMMIT_LIMIT_GUARD_REFUSED")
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
                _box_reject(rejection, "COMMIT_NORMALIZED_LIMIT_UNPROVEN")
                raise _RollbackEntry("Triangle owned normalized LIMIT not proven")
            risk = order.quantity * (
                quote.worst_loss_per_base_usdt
                + quote.quoted_price * REENTRY_ADVERSE_SLIPPAGE_FRACTION)
            maximum = min(maximum, proposal if wedge or l_shape or mirror else proposal.reserved_risk_usdt)
            if mirror:
                # The existing MIRROR policy prices 1 WV and adverse STOP
                # execution. The normalized quantity must not exceed its
                # authorized notional or its original campaign risk.
                from mirror_retest_robot import STOP_SLIPPAGE_FRACTION
                attachment = prepared_campaign.attachment
                if order.quantity * quote.quoted_price > Decimal(attachment["one_wv_usdt"]):
                    _box_reject(rejection, "COMMIT_MIRROR_VOLUME")
                    raise _RollbackEntry("MIRROR normalized order exceeds campaign volume")
                mirror_loss = order.quantity * (
                    quote.worst_loss_per_base_usdt + quote.stop_price * STOP_SLIPPAGE_FRACTION)
                risk = max(risk, mirror_loss)
                maximum = min(maximum, Decimal(attachment["worst_case_usdt"]))
            if not risk.is_finite() or not 0 < risk <= maximum or not source_current():
                _box_reject(rejection, "COMMIT_NORMALIZED_RISK_OR_SOURCE")
                raise _RollbackEntry("Triangle normalized risk or source no longer admissible")
            intent.update(order_id=order.order_id.value, quantity=str(order.quantity),
                          reserved_loss=str(risk), maximum_allowed_loss=str(maximum))
            execution = {
                "entry_mode": mode,
                "entry_admission_version": expected_ready_version,
                intent_key: intent,
                "limit_order_id": order.order_id.value,
            }
            if mirror:
                execution["mirror"] = deepcopy(dict(prepared_campaign.attachment))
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
        return _box_reject(rejection, "COMMIT_ROLLBACK")


def wedge_owned_order_identity_valid(record, order, *, account=PAPER_ACCOUNT_ID) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=True, account=account)


def triangle_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False)


def l_shape_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False, l_shape=True)


def mirror_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False, mirror=True)


def head_shoulders_owned_order_identity_valid(record, order) -> bool:
    return _boundary_owned_order_identity_valid(record, order, wedge=False, head_shoulders=True)


def _boundary_owned_order_identity_valid(record, order, *, wedge, l_shape=False, mirror=False,
                                         head_shoulders=False, account=PAPER_ACCOUNT_ID) -> bool:
    """Durable identity, independent of whether the source is still live.

    Required for cancellation and protection even after restart/expiry.
    """
    try:
        if account != PAPER_ACCOUNT_ID and (
                not wedge or l_shape or mirror or head_shoulders
                or not account.value.startswith("simulation:")
                or not account.value.removeprefix("simulation:")):
            return False
        execution = record.robot_state["execution"]
        intent = execution["head_shoulders_impulse_intent" if head_shoulders else
                           "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                           "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
        mode = HEAD_SHOULDERS_IMPULSE_LIMIT_MODE if head_shoulders else (
            MIRROR_IMPULSE_LIMIT_MODE if mirror else L_SHAPE_IMPULSE_LIMIT_MODE if l_shape else (
                WEDGE_IMPULSE_LIMIT_MODE if wedge else TRIANGLE_IMPULSE_LIMIT_MODE))
        if head_shoulders:
            from robot_protection import head_shoulders_frozen_protection_terms, frozen_take_90, structural_stop
            pattern = record.signal_snapshot["pattern"]
            direction = _HEAD_SHOULDERS_DIRECTIONS.get(pattern)
            if (direction is None or record.robot_state["pattern"] != pattern
                    or record.robot_state["direction"] != direction
                    or type(intent["crossing_at_ms"]) is not int
                    or not intent["flow_start_ms"] <= intent["crossing_at_ms"] < intent["flow_end_ms"]):
                return False
            extreme, reference, target = head_shoulders_frozen_protection_terms(
                record.signal_snapshot, direction, crossing_at_ms=intent["crossing_at_ms"])
            if (Decimal(intent["structural_extreme"]) != extreme
                    or Decimal(intent["frozen_reference"]) != reference
                    or Decimal(intent["frozen_target"]) != target
                    or Decimal(intent["take_price"]) != frozen_take_90(
                        direction, frozen_signal_reference_price=reference, frozen_scanner_target_price=target)
                    or Decimal(intent["stop_price"]) != structural_stop(
                        direction, average_entry=Decimal(intent["price"]),
                        structural_extreme=extreme, tick_size=Decimal(intent["tick_size"]))):
                return False
        if l_shape or mirror:
            from robot_l_shape import frozen_terms
            if (record.signal_snapshot["pattern"] != ("MIRROR" if mirror else "L-shape")
                    or frozen_terms(record.signal_snapshot).direction != record.robot_state["direction"]):
                return False
        if mirror:
            import mirror_retest_robot as mirror_policy
            attachment = execution["mirror"]
            if (not mirror_policy.is_attached(execution)
                    or attachment["mode"] != "STANDALONE"
                    or attachment["campaign_direction"] != intent["direction"]
                    or Decimal(attachment["entry_price"]) != Decimal(intent["price"])
                    or Decimal(attachment["stop_price"]) != Decimal(intent["stop_price"])
                    or Decimal(attachment["target_price"]) != Decimal(intent["take_price"])):
                return False
        return (
            record.trading_account_id == account
            and record.signal_snapshot["pattern"] in (tuple(_HEAD_SHOULDERS_DIRECTIONS) if head_shoulders else
                ("MIRROR",) if mirror else ("L-shape",) if l_shape else (
                    ("Falling Wedge", "Rising Wedge") if wedge else TRIANGLE_PATTERNS))
            and (record.signal_snapshot["pattern"] not in TRIANGLE_PATTERNS - {TRIANGLE_PATTERN}
                 or (record.robot_state["pattern"] == record.signal_snapshot["pattern"]
                     and record.robot_state["direction"] in triangle_pattern_directions(record.signal_snapshot["pattern"])))
            and (not wedge or record.robot_state["direction"] ==
                 {"Falling Wedge": "LONG", "Rising Wedge": "SHORT"}[record.signal_snapshot["pattern"]])
            and record.robot_state["phase"] == (HEAD_SHOULDERS_IMPULSE_ENTRY_PHASE if head_shoulders else
                MIRROR_IMPULSE_ENTRY_PHASE if mirror else L_SHAPE_IMPULSE_ENTRY_PHASE if l_shape else
                WEDGE_IMPULSE_ENTRY_PHASE if wedge else TRIANGLE_IMPULSE_ENTRY_PHASE)
            and execution["entry_mode"] == mode
            and intent["version"] == mode
            and intent["candidate_id"] == record.candidate_id
            and intent["snapshot_sha256"] == record.snapshot_sha256
            and intent["symbol"] == record.symbol.value
            and intent["direction"] == record.robot_state["direction"]
            and intent["direction"] in ("LONG", "SHORT")
            and intent["side"] == ("Buy" if intent["direction"] == "LONG" else "Sell")
            and order.trading_account_id == account
            and order.symbol == record.symbol
            and execution["limit_order_id"] == intent["order_id"] == order.order_id.value
            and order.side.value == intent["side"]
            and order.price == Decimal(intent["price"]) > 0
            and order.quantity == Decimal(intent["quantity"]) > 0
            and 0 <= order.filled_quantity <= order.quantity
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
        return False


def native_pending_entry_loss(store, record, order) -> Decimal | None:
    """Conservative full-order risk for an exactly owned standalone native LIMIT.

    Pending risk survives source expiry: only actual cancellation/fill removes
    the obligation. No manual order, ambiguous owner, or unknown risk is adopted.
    """
    from retest_account_risk import position_worst_case_loss_usdt

    try:
        pattern = record.signal_snapshot["pattern"]
        policy = (
            (triangle_owned_order_identity_valid, "triangle_impulse_intent")
            if pattern in TRIANGLE_PATTERNS
            else {
                "Falling Wedge": (wedge_owned_order_identity_valid, "wedge_impulse_intent"),
                "Rising Wedge": (wedge_owned_order_identity_valid, "wedge_impulse_intent"),
                "L-shape": (l_shape_owned_order_identity_valid, "l_shape_impulse_intent"),
                **{name: (head_shoulders_owned_order_identity_valid, "head_shoulders_impulse_intent")
                   for name in _HEAD_SHOULDERS_DIRECTIONS},
            }.get(pattern)
        )
        if (policy is None or record.status != "APPROVED" or order.status != "open"
                or order.filled_quantity != 0 or not policy[0](record, order)):
            return None
        execution = record.robot_state["execution"]
        intent = execution[policy[1]]
        epoch = intent["entry_admission_version"]
        if (type(epoch) is not int or epoch < 0
                or execution["entry_admission_version"] != epoch
                or store.load_active_robot_entry_orders(PAPER_ACCOUNT_ID, record.symbol).get(
                    order.order_id.value) != (record.symbol, epoch)
                or store.get_robot_paper_limit_by_create_action(
                    PAPER_ACCOUNT_ID, record.symbol, intent["client_action_id"]) != order
                or store.get_robot_reentry_attempt_index(PAPER_ACCOUNT_ID, record.candidate_id)
                    not in ((1,) if pattern in _HEAD_SHOULDERS_DIRECTIONS else (1, 2, 3))):
            return None
        loss = position_worst_case_loss_usdt(
            direction=intent["direction"], quantity=Decimal(1),
            entry_price=order.price, stop_price=intent["stop_price"],
            fee_rate=Decimal("0.0006"))
        reserved = Decimal(intent["reserved_loss"])
        maximum = Decimal(intent["maximum_allowed_loss"])
        campaign = store.get_robot_reentry_attempt_risk(PAPER_ACCOUNT_ID, record.candidate_id)
        if (loss is None or loss != Decimal(intent["worst_loss_per_base_usdt"])
                or not reserved.is_finite() or not maximum.is_finite()
                or not isinstance(campaign, Decimal) or not campaign.is_finite()
                or reserved != order.quantity * (
                    loss + order.price * REENTRY_ADVERSE_SLIPPAGE_FRACTION)
                or not 0 < reserved <= maximum <= campaign):
            return None
        return reserved
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, PersistenceError):
        return None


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


def mirror_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    return _boundary_impulse_entry_window_valid(
        record, order, ready_version=ready_version, event_ms=event_ms, now_ms=now_ms,
        wedge=False, mirror=True)


def head_shoulders_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    return _boundary_impulse_entry_window_valid(
        record, order, ready_version=ready_version, event_ms=event_ms, now_ms=now_ms,
        wedge=False, head_shoulders=True)


def _boundary_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms, wedge,
                                         l_shape=False, mirror=False, head_shoulders=False):
    """No new epoch, partial fill or expired wave may authorize another fill."""
    try:
        if not _boundary_owned_order_identity_valid(record, order, wedge=wedge, l_shape=l_shape,
                                                    mirror=mirror, head_shoulders=head_shoulders):
            return False
        execution = record.robot_state["execution"]
        intent = execution["head_shoulders_impulse_intent" if head_shoulders else
                           "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                           "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
        decision, expires = intent["decision_ms"], intent["expires_at_ms"]
        return (
            record.status == "APPROVED" and order.status == "open"
            and (not mirror or not record.robot_state.get("mirror_first_retest_event_ms"))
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
