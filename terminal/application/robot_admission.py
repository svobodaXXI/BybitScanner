"""Durable Robot v0.1 candidate admission gate.

The gate is the boundary between the Scanner/Telegram candidate handoff and
Terminal SQLite Robot authority. It admits no candidate unless durable Robot
runtime state is ROBOT_RUNNING + READY. It never submits, retries, amends,
cancels, or closes an order.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Mapping
import time

from robot_candidate_store import approve_candidate, load_candidate
import robot_l_shape
from robot_state_machine import (
    TRIANGLE_PATTERNS, HEAD_SHOULDERS_PATTERNS, is_supported_pattern, triangle_pattern_directions,
)
from terminal.application.ikigai_box_first_grid import _box_reject
from terminal.domain.models import Category, PositionKey, PositionSide, Symbol, TradingAccountId
from terminal.persistence.source_terminal_events import (
    SourceTerminalEventError, load_terminal_identities, source_terminal_events_path,
)
from terminal.persistence.sqlite_store import (
    PersistenceError,
    RobotCandidateRecord,
    RobotCandidateStateRecord,
    SQLiteStore,
)


PAPER_ACCOUNT_ID = TradingAccountId("paper")
DEFAULT_DATABASE_PATH = Path(
    os.environ.get("BYBITSCANNER_PAPER_DB", "paper_runtime.sqlite3")
)

# Telegram callback_data is limited to 64 bytes and a Box source id is 73
# characters, so the owner button carries a 160-bit prefix of its digest.
BOX_PLAN_HANDLE_PREFIX = "bp-"
_BOX_PLAN_SOURCE_PREFIX = "box-plan-"
_BOX_PLAN_HANDLE_HEX = 40


def candidate_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    """Hash the immutable Scanner snapshot exactly as Autopilot identifies it."""
    text = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RobotAdmissionRejected(PersistenceError):
    """Raised when a candidate cannot cross the durable Robot admission gate."""


def box_plan_admission_handle(source_candidate_id: str) -> str:
    """Callback-safe handle naming exactly one immutable BOX_PLAN_ONLY source."""
    digest = str(source_candidate_id).removeprefix(_BOX_PLAN_SOURCE_PREFIX)
    if (not str(source_candidate_id).startswith(_BOX_PLAN_SOURCE_PREFIX) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        raise ValueError("invalid BOX_PLAN_ONLY candidate id")
    return BOX_PLAN_HANDLE_PREFIX + digest[:_BOX_PLAN_HANDLE_HEX]


def _box_plan_source_prefix(handle: str) -> str | None:
    digest = handle.removeprefix(BOX_PLAN_HANDLE_PREFIX)
    if (not handle.startswith(BOX_PLAN_HANDLE_PREFIX) or len(digest) != _BOX_PLAN_HANDLE_HEX
            or any(char not in "0123456789abcdef" for char in digest)):
        return None
    return _BOX_PLAN_SOURCE_PREFIX + digest


@dataclass(frozen=True, slots=True)
class RobotReentryAdmissionRequest:
    """Trusted strategy's verified linkage proposal, NOT a public JSON signal.

    Admission owns durable creation and the STOP proof recheck. Constructed
    only by canonical strategy adapters after closed-candle validation.
    The normal Robot candidate path is unchanged when this is omitted.
    """

    campaign_id: str
    direction: str
    frozen_thesis_sha256: str
    reserved_risk_usdt: Decimal
    original_risk_budget_usdt: Decimal | None = None
    previous_stop_exec_id: str | None = None
    confirmed_at_ms: int | None = None
    strategy_confirmation_proven: bool = False


def _reserve_reentry_with_canonical_candidate(
    store: SQLiteStore, record: RobotCandidateRecord,
    proposal: RobotReentryAdmissionRequest, *, now: int,
) -> None:
    """Participate in the caller's Robot Admission BEGIN IMMEDIATE; no orders."""
    if not isinstance(proposal, RobotReentryAdmissionRequest):
        raise RobotAdmissionRejected("reentry contract must originate from a trusted adapter")
    if proposal.previous_stop_exec_id is None:
        if proposal.original_risk_budget_usdt is None:
            raise RobotAdmissionRejected("original campaign risk budget missing")
        store.create_robot_reentry_campaign(
            account=record.trading_account_id, campaign_id=proposal.campaign_id,
            first_candidate_id=record.candidate_id,
            frozen_thesis_sha256=proposal.frozen_thesis_sha256,
            direction=proposal.direction,
            original_risk_budget_usdt=proposal.original_risk_budget_usdt,
            reserved_risk_usdt=proposal.reserved_risk_usdt,
            reserved_at_ms=now,
        )
    else:
        if proposal.confirmed_at_ms is None:
            raise RobotAdmissionRejected("post-STOP confirmation timestamp missing")
        store.reserve_robot_stop_reentry(
            account=record.trading_account_id, campaign_id=proposal.campaign_id,
            candidate_id=record.candidate_id,
            frozen_thesis_sha256=proposal.frozen_thesis_sha256,
            direction=proposal.direction,
            previous_stop_exec_id=proposal.previous_stop_exec_id,
            confirmed_at_ms=proposal.confirmed_at_ms,
            reserved_risk_usdt=proposal.reserved_risk_usdt,
            reserved_at_ms=now,
            strategy_confirmation_proven=proposal.strategy_confirmation_proven,
        )


def reserve_triangle_first_impulse(
    store: SQLiteStore, *, candidate_id: str, expected_revision: int,
    expected_ready_version: int, get_pinned_receipt, get_book, coverage_ready,
    tick_size: Decimal, clock_ms, max_book_age_ms: int = 1000, rejection=None,
    portfolio_facts=None,
):
    """Reserve direction and freeze protected quote in the owner transaction.

    This is a participant in the existing Admission transaction, NOT an
    independent admission or executor. The caller must commit its matching
    durable intent and existing order ownership atomically, or roll back.
    No candidate creation, risk override, order dispatch or activation here.
    """
    return _reserve_direction_bound_first_impulse(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        clock_ms=clock_ms, max_book_age_ms=max_book_age_ms, rejection=rejection,
        head_shoulders=False, portfolio_facts=portfolio_facts)


def reserve_head_shoulders_first_impulse(
    store: SQLiteStore, *, candidate_id: str, expected_revision: int,
    expected_ready_version: int, get_pinned_receipt, get_book, coverage_ready,
    tick_size: Decimal, clock_ms, max_book_age_ms: int = 1000, rejection=None,
    portfolio_facts=None,
):
    """Participate in the existing owner transaction; not an entry executor."""
    return _reserve_direction_bound_first_impulse(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        clock_ms=clock_ms, max_book_age_ms=max_book_age_ms, rejection=rejection,
        head_shoulders=True, portfolio_facts=portfolio_facts)


def _reserve_direction_bound_first_impulse(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, clock_ms,
    max_book_age_ms, rejection, head_shoulders, portfolio_facts,
):
    from robot_entry_limit import (
        freeze_triangle_impulse_intent, freeze_head_shoulders_impulse_intent, RobotEntryLimitError,
    )
    from terminal.application.robot_reentry_adapter import (
        triangle_first_impulse_campaign_proposal, head_shoulders_first_impulse_campaign_proposal,
    )
    patterns = ("Head and Shoulders", "Inverse Head and Shoulders") if head_shoulders else TRIANGLE_PATTERNS
    freeze = freeze_head_shoulders_impulse_intent if head_shoulders else freeze_triangle_impulse_intent
    campaign = head_shoulders_first_impulse_campaign_proposal if head_shoulders else triangle_first_impulse_campaign_proposal

    if not store.in_robot_admission_transaction():
        raise RobotAdmissionRejected("Triangle entry requires existing Admission transaction")
    runtime = store.get_robot_runtime_state(PAPER_ACCOUNT_ID)
    record = store.get_robot_candidate(candidate_id)
    if (runtime is None or runtime.mode != "ROBOT_RUNNING"
            or runtime.recovery_status != "READY"):
        return _box_reject(rejection, "COMMIT_RESERVATION_RUNTIME_NOT_READY")
    if type(expected_ready_version) is not int or runtime.version != expected_ready_version:
        return _box_reject(rejection, "COMMIT_RESERVATION_READY_VERSION")
    if (record is None or record.trading_account_id != PAPER_ACCOUNT_ID
            or record.status != "APPROVED" or record.state_revision != expected_revision
            or record.signal_snapshot.get("pattern") not in patterns):
        return _box_reject(rejection, "COMMIT_RESERVATION_CANDIDATE")
    if (not isinstance(record.robot_state, Mapping)
            or record.robot_state.get("execution") not in (None, {})):
        return _box_reject(rejection, "COMMIT_RESERVATION_STATE")
    if store.robot_symbol_quarantine_candidate_ids(PAPER_ACCOUNT_ID, record.symbol):
        return _box_reject(rejection, "COMMIT_RESERVATION_QUARANTINE")
    if store.get_robot_reentry_attempt_index(PAPER_ACCOUNT_ID, candidate_id) is not None:
        return _box_reject(rejection, "COMMIT_RESERVATION_ATTEMPT_EXISTS")
    if any(other.candidate_id != candidate_id for other in
           store.load_active_robot_candidates_for_symbol(PAPER_ACCOUNT_ID, record.symbol)):
        return _box_reject(rejection, "COMMIT_RESERVATION_SYMBOL_OWNED")
    key = PositionKey(PAPER_ACCOUNT_ID, Category.LINEAR, record.symbol, 0)
    position = store.get_position_projection(key)
    if (position is not None and (position.side is not PositionSide.FLAT
                                 or position.quantity.value != 0)):
        return _box_reject(rejection, "COMMIT_RESERVATION_POSITION_NOT_FLAT")
    if store.load_active_paper_limits(PAPER_ACCOUNT_ID, record.symbol):
        return _box_reject(rejection, "COMMIT_RESERVATION_ACTIVE_LIMIT")
    if store.get_protection_projection(key) is not None:
        return _box_reject(rejection, "COMMIT_RESERVATION_PROTECTION_PRESENT")
    if any(item.symbol == record.symbol for item in
           store.load_unresolved_paper_protection_obligations(PAPER_ACCOUNT_ID)):
        return _box_reject(rejection, "COMMIT_RESERVATION_PROTECTION_OBLIGATION")
    try:
        if coverage_ready(record.symbol.value) is not True:
            return _box_reject(rejection, "COMMIT_RESERVATION_COVERAGE")
        receipt, book = get_pinned_receipt(record), get_book(record.symbol.value)
        quote, intent = freeze(
            record, receipt, book, ready_version=runtime.version,
            tick_size=tick_size, now_ms=clock_ms(), max_book_age_ms=max_book_age_ms)
        allowed = ({"Head and Shoulders": ("SHORT",),
                    "Inverse Head and Shoulders": ("LONG",)}.get(
                        record.signal_snapshot.get("pattern"), ()) if head_shoulders else
                   triangle_pattern_directions(record.signal_snapshot.get("pattern")))
        if receipt.absorption.direction not in allowed:
            return _box_reject(rejection, "COMMIT_RESERVATION_DIRECTION")
        proposal = campaign(
            store, PAPER_ACCOUNT_ID, record=record, receipt=receipt, intent=intent,
            ready_version=runtime.version, now_ms=clock_ms())
        if proposal is None:
            return _box_reject(rejection, "COMMIT_RESERVATION_CAMPAIGN_UNPROVEN")
        if get_pinned_receipt(record) != receipt or get_book(record.symbol.value) != book:
            return _box_reject(rejection, "COMMIT_RESERVATION_SOURCE_CHANGED")
        if coverage_ready(record.symbol.value) is not True:
            return _box_reject(rejection, "COMMIT_RESERVATION_COVERAGE_CHANGED")
        if clock_ms() > intent["expires_at_ms"]:
            return _box_reject(rejection, "COMMIT_RESERVATION_EXPIRED")
    except RobotEntryLimitError as exc:
        logging.getLogger(__name__).info(
            "ROBOT_BOUNDARY_ENTRY_QUOTE_REFUSED reason=COMMIT_RESERVATION_QUOTE_UNPROVEN detail=%s",
            str(exc),
        )
        return _box_reject(rejection, exc.code or "COMMIT_RESERVATION_QUOTE_UNPROVEN")
    except PersistenceError:
        return _box_reject(rejection, "COMMIT_RESERVATION_PERSISTENCE_REFUSED")
    if head_shoulders and proposal.previous_stop_exec_id is not None:
        return _box_reject(rejection, "COMMIT_RESERVATION_RETRY_UNPROVEN")
    if proposal.previous_stop_exec_id is not None and (
            position is None or position.sync_state != "synced"
            or not store.prove_approved_candidate_never_traded(record)):
        return _box_reject(rejection, "COMMIT_RESERVATION_RETRY_UNPROVEN")
    # Explicitly deferred Triangle capital is checked in this same owner
    # transaction, after fresh source proof and before the campaign write.
    if "entry_capital_stage" in record.robot_state:
        if not _deferred_entry_capital_available(store, record, portfolio_facts):
            return _box_reject(rejection, "COMMIT_RESERVATION_ENTRY_CAPITAL")
    # Mutations begin only here. Errors MUST propagate to the caller's
    # transaction so the reservation and order intent cannot diverge.
    _reserve_reentry_with_canonical_candidate(
        store, record, proposal, now=intent["decision_ms"])
    return quote, intent, proposal


def read_wedge_impulse_reservation(
    store: SQLiteStore, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, clock_ms,
    max_book_age_ms=1000, rejection=None, portfolio_facts=None, account=PAPER_ACCOUNT_ID,
):
    """Use the exact existing Wedge reservation, including proven STOP retries."""
    return _read_fixed_direction_impulse_reservation(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        clock_ms=clock_ms, max_book_age_ms=max_book_age_ms, rejection=rejection, l_shape=False,
        portfolio_facts=portfolio_facts, account=account)


def read_l_shape_impulse_reservation(
    store: SQLiteStore, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, clock_ms,
    max_book_age_ms=1000, rejection=None, portfolio_facts=None,
):
    """Reuse the exact admitted L-shape attempt, including proven STOP retries."""
    return _read_fixed_direction_impulse_reservation(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        clock_ms=clock_ms, max_book_age_ms=max_book_age_ms, rejection=rejection, l_shape=True,
        portfolio_facts=portfolio_facts)


def read_mirror_impulse_reservation(
    store: SQLiteStore, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, clock_ms,
    max_book_age_ms=1000, rejection=None, portfolio_facts=None,
):
    """Reuse the already admitted first attempt; MIRROR campaign gate is separate."""
    return _read_fixed_direction_impulse_reservation(
        store, candidate_id=candidate_id, expected_revision=expected_revision,
        expected_ready_version=expected_ready_version, get_pinned_receipt=get_pinned_receipt,
        get_book=get_book, coverage_ready=coverage_ready, tick_size=tick_size,
        clock_ms=clock_ms, max_book_age_ms=max_book_age_ms, rejection=rejection, l_shape=False,
        mirror=True, portfolio_facts=portfolio_facts)


def _read_fixed_direction_impulse_reservation(
    store, *, candidate_id, expected_revision, expected_ready_version,
    get_pinned_receipt, get_book, coverage_ready, tick_size, clock_ms,
    max_book_age_ms, l_shape, mirror=False, rejection=None, portfolio_facts=None, account=PAPER_ACCOUNT_ID,
):
    from robot_entry_limit import (
        freeze_wedge_impulse_intent, freeze_l_shape_impulse_intent, RobotEntryLimitError,
        freeze_mirror_impulse_intent,
    )
    patterns = ("MIRROR",) if mirror else ("L-shape",) if l_shape else ("Falling Wedge", "Rising Wedge")
    phase = (robot_l_shape.PHASE_RETEST_DETECTED if mirror else
             robot_l_shape.PHASE_WAITING_RETEST if l_shape else "WAITING_BREAKOUT")
    freeze = (freeze_mirror_impulse_intent if mirror else
              freeze_l_shape_impulse_intent if l_shape else freeze_wedge_impulse_intent)
    if mirror and not robot_l_shape.mirror_standalone_enabled():
        return _box_reject(rejection, "COMMIT_RESERVATION_MIRROR_DISABLED")

    if account != PAPER_ACCOUNT_ID:
        if (
            not isinstance(account, TradingAccountId)
            or not account.value.startswith("simulation:")
            or not account.value.removeprefix("simulation:")
            or l_shape or mirror
            or portfolio_facts is not None
        ):
            raise RobotAdmissionRejected("Unsupported Wedge admission account or facts")

    if not store.in_robot_admission_transaction():
        raise RobotAdmissionRejected("Wedge entry requires existing Admission transaction")
    runtime = store.get_robot_runtime_state(account)
    record = store.get_robot_candidate(candidate_id)
    if (runtime is None or runtime.mode != "ROBOT_RUNNING"
            or runtime.recovery_status != "READY"):
        return _box_reject(rejection, "COMMIT_RESERVATION_RUNTIME_NOT_READY")
    if type(expected_ready_version) is not int or runtime.version != expected_ready_version:
        return _box_reject(rejection, "COMMIT_RESERVATION_READY_VERSION")
    if (record is None or record.trading_account_id != account
            or record.status != "APPROVED" or record.state_revision != expected_revision
            or record.signal_snapshot.get("pattern") not in patterns):
        return _box_reject(rejection, "COMMIT_RESERVATION_CANDIDATE")
    if (not isinstance(record.robot_state, Mapping)
            or record.robot_state.get("phase") != phase
            or record.robot_state.get("execution") not in (None, {})):
        return _box_reject(rejection, "COMMIT_RESERVATION_STATE")
    if store.robot_symbol_quarantine_candidate_ids(account, record.symbol):
        return _box_reject(rejection, "COMMIT_RESERVATION_QUARANTINE")
    if not store.prove_approved_candidate_never_traded(record):
        return _box_reject(rejection, "COMMIT_RESERVATION_LINEAGE_UNPROVEN")
    attempt = store.get_robot_reentry_attempt_index(account, candidate_id)
    retry = attempt in (2, 3)
    if attempt != 1 and not retry:
        return _box_reject(rejection, "COMMIT_RESERVATION_ATTEMPT_UNPROVEN")
    key = PositionKey(account, Category.LINEAR, record.symbol, 0)
    if store.load_active_paper_limits(account, record.symbol):
        return _box_reject(rejection, "COMMIT_RESERVATION_ACTIVE_LIMIT")
    if store.get_protection_projection(key) is not None:
        return _box_reject(rejection, "COMMIT_RESERVATION_PROTECTION_PRESENT")
    if not retry and store.load_robot_reentry_campaign_trades(account, candidate_id):
        return _box_reject(rejection, "COMMIT_RESERVATION_CAMPAIGN_ALREADY_TRADED")
    if l_shape or mirror or retry:
        if any(other.candidate_id != candidate_id for other in
               store.load_active_robot_candidates_for_symbol(account, record.symbol)):
            return _box_reject(rejection, "COMMIT_RESERVATION_SYMBOL_OWNED")
        position = store.get_position_projection(key)
        if (position is not None and (position.side is not PositionSide.FLAT
                                     or position.quantity.value != 0)):
            return _box_reject(rejection, "COMMIT_RESERVATION_POSITION_NOT_FLAT")
        if retry and (position is None or position.sync_state != "synced"):
            return _box_reject(rejection, "COMMIT_RESERVATION_RETRY_POSITION_UNPROVEN")
        if any(item.symbol == record.symbol for item in
               store.load_unresolved_paper_protection_obligations(account)):
            return _box_reject(rejection, "COMMIT_RESERVATION_PROTECTION_OBLIGATION")
    try:
        risk = store.get_robot_reentry_attempt_risk(account, candidate_id)
        if risk is None:
            return _box_reject(rejection, "COMMIT_RESERVATION_RISK_UNPROVEN")
        if coverage_ready(record.symbol.value) is not True:
            return _box_reject(rejection, "COMMIT_RESERVATION_COVERAGE")
        receipt, book = get_pinned_receipt(record), get_book(record.symbol.value)
        quote, intent = freeze(
            record, receipt, book, ready_version=runtime.version,
            tick_size=tick_size, now_ms=clock_ms(), max_book_age_ms=max_book_age_ms,
            **({"account": account.value} if not l_shape and not mirror else {}))
        if get_pinned_receipt(record) != receipt or get_book(record.symbol.value) != book:
            return _box_reject(rejection, "COMMIT_RESERVATION_SOURCE_CHANGED")
        if coverage_ready(record.symbol.value) is not True:
            return _box_reject(rejection, "COMMIT_RESERVATION_COVERAGE_CHANGED")
        if clock_ms() > intent["expires_at_ms"]:
            return _box_reject(rejection, "COMMIT_RESERVATION_EXPIRED")
        if retry:
            from terminal.application.robot_reentry_adapter import read_reserved_native_stop_retry
            if read_reserved_native_stop_retry(
                    store, account, record=record, flow_start_ms=intent["flow_start_ms"],
                    flow_end_ms=intent["flow_end_ms"], now_ms=clock_ms()) != risk:
                return _box_reject(rejection, "COMMIT_RESERVATION_RETRY_UNPROVEN")
        if "entry_capital_stage" in record.robot_state:
            if not _deferred_entry_capital_available(store, record, portfolio_facts, account=account):
                return _box_reject(rejection, "COMMIT_RESERVATION_ENTRY_CAPITAL")
        return quote, intent, risk
    except RobotEntryLimitError as exc:
        logging.getLogger(__name__).info(
            "ROBOT_BOUNDARY_ENTRY_QUOTE_REFUSED reason=COMMIT_RESERVATION_QUOTE_UNPROVEN detail=%s",
            str(exc),
        )
        return _box_reject(rejection, exc.code or "COMMIT_RESERVATION_QUOTE_UNPROVEN")
    except PersistenceError:
        return _box_reject(rejection, "COMMIT_RESERVATION_PERSISTENCE_REFUSED")


def _deferred_entry_capital_available(store, record, portfolio_facts, *, account=PAPER_ACCOUNT_ID):
    """Reuse facts collected earlier in this exact Admission transaction."""
    if portfolio_facts is None:
        from terminal.application.robot_portfolio import entry_capital_available
        return entry_capital_available(
            store, account, candidate_id=record.candidate_id,
            expected_revision=record.state_revision)
    from terminal.application.robot_portfolio import _entry_capital_from_facts
    return _entry_capital_from_facts(record, portfolio_facts)


def _admit_box_plan_candidate(
    handle: str, *, database_path: Path | str | None, clock_ms,
    transaction_store: SQLiteStore | None = None,
    expected_snapshot_sha256: str | None = None,
    linked_mirror_parent_candidate_id: str | None = None,
    reentry: RobotReentryAdmissionRequest | None = None,
    trading_account_id: TradingAccountId = PAPER_ACCOUNT_ID,
) -> tuple[RobotCandidateRecord, bool]:
    """Owner admission of one frozen Box plan through the existing atomic handoff.

    The source stays immutable; only store.handoff_box_plan_to_robot() creates the
    linked APPROVED / BOX_ENTRY_READY candidate. A repeated tap returns it unchanged.
    """
    simulation = trading_account_id != PAPER_ACCOUNT_ID
    if simulation and (
        not trading_account_id.value.startswith("simulation:")
        or not trading_account_id.value.removeprefix("simulation:")
        or transaction_store is None
        or not transaction_store.in_robot_admission_transaction()
        or clock_ms is None
        or linked_mirror_parent_candidate_id is not None
    ):
        raise RobotAdmissionRejected("Invalid SIMULATION Box admission context")
    source_prefix = _box_plan_source_prefix(handle)
    if source_prefix is None:
        raise RobotAdmissionRejected("Scanner candidate is not admissible")
    now = clock_ms() if clock_ms is not None else int(time.time() * 1000)
    if not isinstance(now, int) or isinstance(now, bool) or now < 0:
        raise RobotAdmissionRejected("Robot admission clock returned invalid timestamp")

    owns_store = transaction_store is None
    store = transaction_store or SQLiteStore.open(
        Path(database_path) if database_path is not None else DEFAULT_DATABASE_PATH
    )
    if not owns_store and not store.in_robot_admission_transaction():
        raise RobotAdmissionRejected("Robot admission transaction is not active")
    context = store.robot_admission_transaction() if owns_store else nullcontext()
    try:
        with context:
            # FIX-4: exact reads instead of the whole candidate table. The prefix read
            # holds every id the handle can name (any status); the lineage read holds
            # every non-plan row naming this source (any status, any symbol).
            sources = store.load_robot_candidates_by_id_prefix(trading_account_id, source_prefix)
            if len(sources) != 1:
                raise RobotAdmissionRejected("Scanner candidate is not admissible")
            source = sources[0]
            error = box_plan_source_admission_error(source, trading_account_id=trading_account_id)
            if error is not None:
                raise RobotAdmissionRejected(error)
            if (expected_snapshot_sha256 is not None
                    and source.snapshot_sha256 != expected_snapshot_sha256):
                raise RobotAdmissionRejected("Robot candidate immutable snapshot changed")

            linked = [
                item for item in store.load_robot_candidates_for_box_source(
                    trading_account_id, source.candidate_id)
                if item.status != "BOX_PLAN_ONLY"
                and item.signal_snapshot.get("source_box_candidate_id") == source.candidate_id
            ]
            if len(linked) > 1:
                raise RobotAdmissionRejected("Robot candidate identity conflicts with durable state")
            if linked:
                if reentry is not None:
                    _reserve_reentry_with_canonical_candidate(
                        store, linked[0], reentry, now=now,
                    )
                return linked[0], False

            runtime = store.get_robot_runtime_state(trading_account_id)
            if runtime is None:
                raise RobotAdmissionRejected("Robot runtime state is unavailable")
            if runtime.mode != "ROBOT_RUNNING" or runtime.recovery_status != "READY":
                raise RobotAdmissionRejected("Robot admission is not ready")
            quarantined = store.robot_symbol_quarantine_candidate_ids(
                trading_account_id, source.symbol,
            )
            if quarantined:
                raise RobotAdmissionRejected(
                    "Robot symbol quarantined after unproven emergency close: "
                    + ",".join(quarantined)
                )
            direction = str((source.signal_snapshot.get("identity") or {}).get("direction", ""))
            parent = linked_mirror_parent_candidate(
                store,
                trading_account_id,
                source.symbol,
                direction,
                excluded_candidate_ids={source.candidate_id},
            )
            allowed_parent = (
                parent is not None
                and parent.candidate_id == linked_mirror_parent_candidate_id
            )
            owners = active_robot_owner_candidate_ids(store, trading_account_id, source.symbol)
            active_conflicts = [
                item.candidate_id
                for item in store.load_active_robot_candidate_states(trading_account_id)
                if item.symbol == source.symbol
                and item.candidate_id != source.candidate_id
                and item.status in {"APPROVED", "OPEN"}
            ]
            if (
                (owners or active_conflicts or linked_mirror_parent_candidate_id is not None)
                and not allowed_parent
            ):
                raise RobotAdmissionRejected(
                    "Robot symbol already has an active owner: "
                    + ",".join(sorted(set(owners) | set(active_conflicts)))
                )
            try:
                if simulation:
                    record, created = store.handoff_box_plan_to_robot_for_account(
                        source.candidate_id,
                        trading_account_id=trading_account_id,
                        symbol=source.symbol,
                        expected_snapshot_sha256=source.snapshot_sha256,
                        approved_at_ms=now,
                    )
                else:
                    record, created = store.handoff_box_plan_to_robot(
                        source.candidate_id,
                        symbol=source.symbol,
                        expected_snapshot_sha256=source.snapshot_sha256,
                        approved_at_ms=now,
                        linked_mirror_parent_candidate_id=(
                            parent.candidate_id if allowed_parent else None
                        ),
                        linked_mirror_parent_snapshot_sha256=(
                            parent.snapshot_sha256 if allowed_parent else None
                        ),
                    )
                if reentry is not None:
                    _reserve_reentry_with_canonical_candidate(
                        store, record, reentry, now=now,
                    )
                return record, created
            except (PersistenceError, ValueError) as exc:
                raise RobotAdmissionRejected(
                    "Robot candidate identity conflicts with durable state"
                ) from exc
    finally:
        if owns_store:
            store.close()


def active_robot_owner_candidate_ids(
    store: SQLiteStore,
    trading_account_id: TradingAccountId,
    symbol: Symbol,
    *,
    excluding_candidate_id: str | None = None,
    records: tuple[RobotCandidateStateRecord, ...] | None = None,
) -> tuple[str, ...]:
    """Return candidate ids that already own exposure on ``symbol``.

    Robot v0.1 PAPER uses one-way ``position_idx=0`` net positions. Ownership
    belongs to an OPEN lifecycle, or to an APPROVED lifecycle whose own entry
    LIMIT has authoritative non-zero fill evidence. Unfilled APPROVED
    candidates are not owners and remain recoverable.

    ``records`` lets a caller that already holds the active-state projection
    (e.g. one reconcile pass checking every covered symbol) reuse it instead
    of re-reading and re-parsing the whole active set per symbol; ownership
    semantics are identical either way.
    """
    owners: list[str] = []
    # Only APPROVED/OPEN can own exposure; skip snapshots and finished history.
    if records is None:
        records = store.load_active_robot_candidate_states(trading_account_id)
    for record in records:
        if record.symbol != symbol or record.candidate_id == excluding_candidate_id:
            continue
        if record.status == "OPEN":
            owners.append(record.candidate_id)
            continue
        if record.status != "APPROVED" or not isinstance(record.robot_state, Mapping):
            continue
        execution = record.robot_state.get("execution")
        if not isinstance(execution, Mapping):
            continue
        order_id = execution.get("limit_order_id")
        if not isinstance(order_id, str) or not order_id.strip():
            continue
        order = store.get_paper_limit(order_id, trading_account_id)
        if order is not None and order.filled_quantity > 0:
            owners.append(record.candidate_id)
    return tuple(sorted(set(owners)))


def linked_mirror_parent_candidate(
    store: SQLiteStore,
    trading_account_id: TradingAccountId,
    symbol: Symbol,
    direction: str,
    *,
    excluded_candidate_ids: set[str] | frozenset[str] = frozenset(),
) -> RobotCandidateRecord | None:
    """Return the sole compatible Wedge exposure owner for a linked Box.

    This is deliberately narrower than ordinary symbol ownership.  A pending
    Box can share the existing reservation only with one APPROVED Wedge
    campaign owner in the same direction, before either candidate has opened
    exposure, and only when no other active idea competes for the symbol.
    Every other case stays on the normal SYMBOL_OWNED path.
    """
    # Linked Box admission is part of the existing MIRROR_RETEST overlay.
    # OFF must not bypass ordinary symbol ownership or reserve a shared RO.
    from mirror_retest_robot import mirror_robot_enabled

    if not mirror_robot_enabled():
        return None
    normalized = str(direction).strip().upper()
    if normalized not in {"LONG", "SHORT"}:
        return None
    if active_robot_owner_candidate_ids(store, trading_account_id, symbol):
        return None
    position = store.get_position_projection(
        PositionKey(trading_account_id, Category.LINEAR, symbol, 0)
    )
    if (
        position is not None
        and position.side is not PositionSide.FLAT
        and position.quantity.value > 0
    ):
        return None
    active = [
        item
        for item in store.load_active_robot_candidate_states(trading_account_id)
        if item.symbol == symbol
        and item.candidate_id not in excluded_candidate_ids
        and item.status in {"APPROVED", "OPEN"}
    ]
    if len(active) != 1:
        return None
    parent = store.get_robot_candidate(active[0].candidate_id)
    if (
        parent is None
        or parent.trading_account_id != trading_account_id
        or parent.symbol != symbol
        or parent.status != "APPROVED"
        or parent.signal_snapshot.get("pattern") not in {"Rising Wedge", "Falling Wedge"}
        or not isinstance(parent.robot_state, Mapping)
        or str(parent.robot_state.get("direction", "")).strip().upper() != normalized
    ):
        return None
    execution = parent.robot_state.get("execution")
    if isinstance(execution, Mapping):
        order_id = execution.get("limit_order_id")
        if isinstance(order_id, str) and order_id.strip():
            order = store.get_paper_limit(order_id, trading_account_id)
            if order is not None and order.status not in {"filled", "cancelled"}:
                return None
        if isinstance(execution.get("late_market_intent"), Mapping):
            return None
    return parent


def scanner_candidate_admission_error(candidate: Mapping[str, Any]) -> str | None:
    """Pure Scanner-candidate admissibility checks of ``admit_robot_candidate``.

    Returns the rejection message, or None when the immutable candidate may enter
    admission. Shared with the Autopilot SHADOW fact collector so both use exactly
    the same per-pattern rules (Wedge 1m/handoff geometry, L-shape frozen terms).
    An invalid symbol still raises ValueError, in the original order.
    """
    if candidate["status"] not in {"AVAILABLE", "APPROVED"}:
        return "Scanner candidate is not admissible"

    Symbol(str(candidate["symbol"]).strip())
    snapshot = candidate.get("signal_snapshot")
    if not isinstance(snapshot, dict):
        return "Scanner candidate snapshot is invalid"
    if (snapshot.get("pattern") == "IKIGAI_BOX"
            or candidate.get("status") == "BOX_PLAN_ONLY"):
        return "BOX_PLAN_ONLY cannot enter execution admission"
    # An old durable JSON candidate may still have status APPROVED and a
    # frozen neckline entry. Neither manual Admission nor PAPER_AUTO may
    # admit a *new* standalone double-extremum trade from that source.
    if str(snapshot.get("pattern", "")).strip() in robot_l_shape.DOUBLE_PATTERNS:
        return "Double Top/Bottom is auxiliary-only, not a Robot entry strategy"
    if snapshot.get("pattern") in HEAD_SHOULDERS_PATTERNS:
        from pattern_robot_integration import is_robot_executable_signal
        if (snapshot.get("symbol") != candidate.get("symbol")
                or not is_robot_executable_signal(snapshot, timeframe=str(candidate.get("timeframe", "")))):
            return "Scanner H&S requires proven M5 Robot targeting handoff"
        return None
    if snapshot.get("pattern") in TRIANGLE_PATTERNS:
        if str(candidate.get("timeframe", "")).strip() != "5":
            return "Scanner candidate pattern is not supported by Robot"
        from pattern_robot_integration import is_robot_executable_signal
        if (snapshot.get("symbol") != candidate.get("symbol")
                or not is_robot_executable_signal(snapshot, timeframe=str(candidate.get("timeframe", "")))):
            return "Scanner Triangle requires proven M5 Robot targeting handoff"
        return None
    is_l_shape = robot_l_shape.is_l_shape_snapshot(snapshot)
    if not is_l_shape and not is_supported_pattern(snapshot.get("pattern")):
        return "Scanner candidate pattern is not supported by Robot"

    source_timeframe = str(candidate.get("timeframe", "")).strip()
    if robot_l_shape.is_mirror_snapshot(snapshot) and not robot_l_shape.mirror_standalone_enabled():
        return "MIRROR standalone Robot is not enabled"
    if is_l_shape:
        if source_timeframe not in {"1", "5"}:
            return "L-shape Robot supports only 1m or 5m source timeframe"
        if snapshot.get("robot_handoff_ready") is not True:
            return "L-shape candidate has no Robot handoff"
        try:
            terms = robot_l_shape.frozen_terms(snapshot)
        except robot_l_shape.RobotLShapeError:
            return "Scanner candidate snapshot is invalid"
        if source_timeframe != terms.source_timeframe:
            return "L-shape source timeframe conflicts with frozen terms"
    elif source_timeframe != "1":
        if snapshot.get("robot_handoff_ready") is not True:
            return "Scanner candidate has no proven Robot 1m handoff"
        if not isinstance(snapshot.get("robot_geometry"), dict):
            return "Scanner candidate has no projected Robot geometry"
        cursor = snapshot.get("scanner_geometry_cursor")
        if (
            not isinstance(cursor, dict)
            or str(cursor.get("timeframe", "")).strip() != "1"
        ):
            return "Scanner candidate has no Robot 1m geometry cursor"
    return None


def box_plan_source_admission_error(
    source: RobotCandidateRecord, trading_account_id: TradingAccountId = PAPER_ACCOUNT_ID,
) -> str | None:
    """Pure source checks of the owner Box admission (shared with Autopilot SHADOW)."""
    if (source.status != "BOX_PLAN_ONLY"
            or source.trading_account_id != trading_account_id
            or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"
            or source.signal_snapshot.get("identity", {}).get("symbol") != source.symbol.value):
        return "Scanner candidate is not admissible"
    return None


def _reject_source_terminal_snapshot(
    store: SQLiteStore, candidate_id: str, snapshot_sha256: str, trading_account_id=PAPER_ACCOUNT_ID) -> None:
    """Fail closed: a proven source-terminal (EXPIRED/INVALIDATED) snapshot is never admitted.

    A missing sidecar proves nothing and admits; an unreadable, foreign or
    inconsistent one cannot be trusted, so a new admission is refused.
    """
    path = getattr(store, "path", None)
    if path is None:
        return
    try:
        identities = load_terminal_identities(
            source_terminal_events_path(path), trading_account_id.value,
        )
    except SourceTerminalEventError:
        raise RobotAdmissionRejected("Source-terminal events are unavailable") from None
    if identities is not None and (candidate_id, snapshot_sha256) in identities:
        raise RobotAdmissionRejected("Scanner candidate snapshot is proven terminal")


def historical_scanner_source_dir(store: SQLiteStore) -> Path:
    """Scanner handoff files belong to the same disposable database directory."""
    return store.path.resolve().parent / "historical-scanner-candidates"


def isolated_historical_scanner_source(store, store_dir, candidate_id, digest=None):
    if store is None or store_dir is None:
        return False
    expected = historical_scanner_source_dir(store)
    if Path(store_dir).resolve() != expected or expected.is_symlink():
        return False
    prefix = "simulation-scanner-"
    ref = str(candidate_id)
    suffix = ref.removeprefix(prefix)
    return (
        ref.startswith(prefix) and len(suffix) == 64
        and all(char in "0123456789abcdef" for char in suffix)
        and not (expected / (ref + ".json")).is_symlink()
        and (digest is None or suffix == digest)
    )


def admit_robot_candidate(
    candidate_id: str,
    *,
    approval: Mapping[str, Any] | None = None,
    database_path: Path | str | None = None,
    store_dir: Path | str | None = None,
    clock_ms=None,
    transaction_store: SQLiteStore | None = None,
    expected_snapshot_sha256: str | None = None,
    mark_legacy_approved: bool = True,
    linked_mirror_parent_candidate_id: str | None = None,
    reentry: RobotReentryAdmissionRequest | None = None,
    trading_account_id: TradingAccountId = PAPER_ACCOUNT_ID,
) -> tuple[RobotCandidateRecord, bool]:
    """Admit one approved Scanner candidate into authoritative SQLite state.

    Existing durable admission is returned idempotently. A new candidate is
    admitted only while the durable Robot runtime is ROBOT_RUNNING + READY.
    A ``bp-`` handle names an immutable Ikigai Box plan (SQLite only, no JSON envelope).
    """

    # Replay may use the same canonical admission only on a private
    # SIMULATION store with a virtual clock and no live Scanner writes.
    if trading_account_id != PAPER_ACCOUNT_ID and (
        not isinstance(trading_account_id, TradingAccountId)
        or not trading_account_id.value.startswith("simulation:")
        or not trading_account_id.value.removeprefix("simulation:")
        or transaction_store is None
        or getattr(transaction_store, "_allow_simulation_box_accounts", False) is not True
        or not transaction_store._box_account_allowed(trading_account_id)
        or not transaction_store.in_robot_admission_transaction()
        or clock_ms is None
        or mark_legacy_approved
        or linked_mirror_parent_candidate_id is not None
        or (not str(candidate_id).startswith(BOX_PLAN_HANDLE_PREFIX)
            and (expected_snapshot_sha256 is None
                 or not isolated_historical_scanner_source(
                     transaction_store, store_dir, candidate_id,
                     expected_snapshot_sha256)))
    ):
        raise RobotAdmissionRejected(
            "SIMULATION Box admission requires isolated transaction"
            if str(candidate_id).startswith(BOX_PLAN_HANDLE_PREFIX)
            else "SIMULATION Scanner admission requires isolated transaction"
        )

    if str(candidate_id).startswith(BOX_PLAN_HANDLE_PREFIX):
        return _admit_box_plan_candidate(
            str(candidate_id), database_path=database_path, clock_ms=clock_ms,
            transaction_store=transaction_store,
            expected_snapshot_sha256=expected_snapshot_sha256,
            linked_mirror_parent_candidate_id=linked_mirror_parent_candidate_id,
            reentry=reentry,
            trading_account_id=trading_account_id,
        )

    candidate = load_candidate(candidate_id, store_dir=store_dir)
    return _admit_scanner_candidate(
        candidate_id, candidate=candidate,
        trading_account_id=trading_account_id,
        approval=approval, database_path=database_path,
        store_dir=store_dir, clock_ms=clock_ms,
        transaction_store=transaction_store,
        expected_snapshot_sha256=expected_snapshot_sha256,
        mark_legacy_approved=mark_legacy_approved,
        reentry=reentry,
    )


def _admit_scanner_candidate(
    candidate_id: str,
    *,
    candidate: Mapping[str, Any],
    trading_account_id: TradingAccountId,
    approval: Mapping[str, Any] | None = None,
    database_path: Path | str | None = None,
    store_dir: Path | str | None = None,
    clock_ms=None,
    transaction_store: SQLiteStore | None = None,
    expected_snapshot_sha256: str | None = None,
    mark_legacy_approved: bool = True,
    reentry: RobotReentryAdmissionRequest | None = None,
) -> tuple[RobotCandidateRecord, bool]:
    if trading_account_id != PAPER_ACCOUNT_ID and (
        not trading_account_id.value.startswith("simulation:")
        or not trading_account_id.value.removeprefix("simulation:")
        or transaction_store is None
        or not transaction_store.in_robot_admission_transaction()
        or clock_ms is None
        or mark_legacy_approved
    ):
        raise RobotAdmissionRejected("Invalid SIMULATION Scanner admission context")
    error = scanner_candidate_admission_error(candidate)
    if error is not None:
        raise RobotAdmissionRejected(error)
    symbol = Symbol(str(candidate["symbol"]).strip())
    snapshot = candidate["signal_snapshot"]
    snapshot_sha256 = candidate_snapshot_sha256(snapshot)
    if (expected_snapshot_sha256 is not None
            and snapshot_sha256 != expected_snapshot_sha256):
        raise RobotAdmissionRejected("Robot candidate immutable snapshot changed")
    is_l_shape = robot_l_shape.is_l_shape_snapshot(snapshot)
    is_triangle = snapshot.get("pattern") in TRIANGLE_PATTERNS
    is_head_shoulders = snapshot.get("pattern") in HEAD_SHOULDERS_PATTERNS
    if is_head_shoulders and reentry is not None:
        raise RobotAdmissionRejected("H&S direction and campaign require actual impulse")
    if is_triangle and reentry is not None:
        raise RobotAdmissionRejected("Triangle direction and campaign require actual impulse")

    resolved_database_path = (
        Path(database_path) if database_path is not None else DEFAULT_DATABASE_PATH
    )
    now = clock_ms() if clock_ms is not None else int(time.time() * 1000)
    if not isinstance(now, int) or isinstance(now, bool) or now < 0:
        raise RobotAdmissionRejected("Robot admission clock returned invalid timestamp")

    owns_store = transaction_store is None
    store = transaction_store or SQLiteStore.open(resolved_database_path)
    if not owns_store and not store.in_robot_admission_transaction():
        raise RobotAdmissionRejected("Robot admission transaction is not active")
    if not owns_store and mark_legacy_approved:
        raise ValueError("external Robot admission transaction must defer legacy approval")
    context = store.robot_admission_transaction() if owns_store else nullcontext()
    try:
        with context:
            existing = store.get_robot_candidate(candidate_id)
            if existing is not None:
                if existing.status == "BOX_PLAN_ONLY":
                    raise RobotAdmissionRejected("BOX_PLAN_ONLY cannot enter execution admission")
                if (
                    existing.trading_account_id != trading_account_id
                    or existing.symbol != symbol
                    or (expected_snapshot_sha256 is not None
                        and existing.snapshot_sha256 != expected_snapshot_sha256)
                ):
                    raise RobotAdmissionRejected(
                        "Robot candidate identity conflicts with durable state"
                    )
                record, created = existing, False
            else:
                runtime = store.get_robot_runtime_state(trading_account_id)
                if runtime is None:
                    raise RobotAdmissionRejected("Robot runtime state is unavailable")
                if runtime.mode != "ROBOT_RUNNING" or runtime.recovery_status != "READY":
                    raise RobotAdmissionRejected("Robot admission is not ready")
                quarantined = store.robot_symbol_quarantine_candidate_ids(
                    trading_account_id, symbol,
                )
                if quarantined:
                    raise RobotAdmissionRejected(
                        "Robot symbol quarantined after unproven emergency close: "
                        + ",".join(quarantined)
                    )
                _reject_source_terminal_snapshot(store, candidate_id, snapshot_sha256, trading_account_id)

                owners = active_robot_owner_candidate_ids(
                    store, trading_account_id, symbol, excluding_candidate_id=candidate_id,
                )
                if owners:
                    raise RobotAdmissionRejected(
                        "Robot symbol already has an active exposure owner: " + ",".join(owners)
                    )

                triangle_state = None
                if is_head_shoulders:
                    from robot_state_machine import initialize_head_shoulders_targeting, RobotStateMachineError
                    try:
                        triangle_state = initialize_head_shoulders_targeting({
                            "status": "APPROVED", "signal_snapshot": snapshot,
                        })
                        if now < snapshot["scanner_source_candle_time_ms"] + 300000:
                            raise RobotAdmissionRejected("H&S source is not closed")
                    except RobotStateMachineError as error:
                        raise RobotAdmissionRejected("H&S targeting is unproven") from error
                    if store.load_active_robot_candidates_for_symbol(trading_account_id, symbol):
                        raise RobotAdmissionRejected("H&S symbol already has active candidate")
                if is_triangle:
                    from robot_state_machine import initialize_triangle_from_m5, triangle_snapshot_live_at, RobotStateMachineError
                    try:
                        if not triangle_snapshot_live_at(snapshot, now):
                            raise RobotAdmissionRejected("Triangle apex reached")
                        triangle_state, _ = initialize_triangle_from_m5({
                            "status": "APPROVED", "signal_snapshot": snapshot,
                        })
                    except RobotStateMachineError as error:
                        raise RobotAdmissionRejected("Triangle targeting is unproven") from error
                    if store.load_active_robot_candidates_for_symbol(trading_account_id, symbol):
                        raise RobotAdmissionRejected("Triangle symbol already has active candidate")
                record, created = store.create_robot_candidate(
                    candidate_id=candidate_id,
                    trading_account_id=trading_account_id,
                    symbol=symbol,
                    status="APPROVED",
                    signal_snapshot=snapshot,
                    approved_at_ms=now,
                    updated_at_ms=now,
                )
                if created and triangle_state is not None:
                    from terminal.application.robot_portfolio import TARGETING_CAPITAL_STAGE
                    triangle_state["entry_capital_stage"] = {
                        "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": record.snapshot_sha256,
                    }
                    record = store.save_robot_candidate_state(
                        candidate_id, status="APPROVED", robot_state=triangle_state,
                        expected_revision=record.state_revision, updated_at_ms=now,
                    )
                if created and is_l_shape:
                    state, _event = robot_l_shape.initialize_state({
                        "candidate_id": candidate_id,
                        "status": "APPROVED",
                        "signal_snapshot": snapshot,
                    })
                    record = store.save_robot_candidate_state(
                        candidate_id,
                        status="APPROVED",
                        robot_state=state,
                        expected_revision=record.state_revision,
                        updated_at_ms=now,
                    )
            if reentry is not None:
                _reserve_reentry_with_canonical_candidate(store, record, reentry, now=now)
    finally:
        if owns_store:
            store.close()

    # Legacy JSON is only the Scanner handoff envelope. Its approval marker is
    # updated after authoritative SQLite admission and remains idempotent.
    if mark_legacy_approved:
        approve_candidate(
            candidate_id,
            approval=approval,
            store_dir=store_dir,
        )
    return record, created
