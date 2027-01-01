"""Controlled single-writer SQLite/WAL persistence for Terminal state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from terminal.protection_timing import protection_span
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Iterable, Iterator

from terminal.domain.models import (
    Category,
    CommandId,
    Controller,
    Execution,
    ExecutionDedupKey,
    ExecutionId,
    Notional,
    OrderId,
    OrderSide,
    Origin,
    PositionKey,
    PositionSide,
    Price,
    Quantity,
    Symbol,
    TradingAccountId,
)
from terminal.domain.states import COMMAND_TRANSITIONS, CommandState, transition_command

from .schema import (
    SCHEMA_STATEMENTS,
    SCHEMA_V2_MIGRATION_STATEMENTS,
    SCHEMA_V3_MIGRATION_STATEMENTS,
    SCHEMA_V4_MIGRATION_STATEMENTS,
    SCHEMA_V5_MIGRATION_STATEMENTS,
    SCHEMA_V6_MIGRATION_STATEMENTS,
    SCHEMA_V7_MIGRATION_STATEMENTS,
    SCHEMA_V8_MIGRATION_STATEMENTS,
    SCHEMA_V9_MIGRATION_STATEMENTS,
    SCHEMA_V10_MIGRATION_STATEMENTS,
    SCHEMA_V11_MIGRATION_STATEMENTS,
    SCHEMA_V12_MIGRATION_STATEMENTS,
    SCHEMA_V13_MIGRATION_STATEMENTS,
    SCHEMA_V14_MIGRATION_STATEMENTS,
    SCHEMA_V15_MIGRATION_STATEMENTS,
    SCHEMA_V16_MIGRATION_STATEMENTS,
    SCHEMA_V17_MIGRATION_STATEMENTS,
    SCHEMA_V18_MIGRATION_STATEMENTS,
    SCHEMA_V19_MIGRATION_STATEMENTS,
    SCHEMA_V20_MIGRATION_STATEMENTS,
    SCHEMA_V21_MIGRATION_STATEMENTS,
    SCHEMA_V22_MIGRATION_STATEMENTS,
    SCHEMA_V23_MIGRATION_STATEMENTS,
    SCHEMA_V24_MIGRATION_STATEMENTS,
    SCHEMA_V25_MIGRATION_STATEMENTS,
    SCHEMA_V26_MIGRATION_STATEMENTS,
    SCHEMA_V27_MIGRATION_STATEMENTS,
    SCHEMA_VERSION,
)


class PersistenceError(RuntimeError):
    """Base class for fail-closed persistence failures."""


class SchemaError(PersistenceError):
    """Raised for corrupt, unknown or incompatible schema state."""


class DuplicateIdentity(PersistenceError):
    """Raised when a command or correlation identity already exists."""


class ConcurrentUpdate(PersistenceError):
    """Raised when optimistic state no longer matches supplied evidence."""


class ShadowCommitStale(PersistenceError):
    """A SHADOW audit chunk was computed against state that has since changed (nothing written)."""


class ShadowCommitBusy(PersistenceError):
    """The write lock was not obtained within the short commit wait (nothing written)."""


SHADOW_COMMIT_MAX_ROWS = 2


def _validate_robot_auto_decision_fields(record: "RobotAutoDecisionRecord") -> None:
    """Field invariants shared by ``append_robot_auto_decision`` and the bounded SHADOW commit."""
    if (
        not record.decision_id.strip()
        or not record.candidate_ref.strip()
        or not record.pattern.strip()
        or not record.timeframe.strip()
        or not record.source_identity.strip()
        or not record.policy_version.strip()
        or not record.reason_code.strip()
    ):
        raise ValueError("Robot auto decision identity fields must be non-empty")
    if record.mode not in {"SHADOW", "PAPER_AUTO"}:
        raise ValueError("Robot auto decision requires SHADOW or PAPER_AUTO mode")
    if record.outcome not in ROBOT_AUTO_DECISION_OUTCOMES:
        raise ValueError("unsupported Robot auto decision outcome")
    if record.evaluated_at_ms < 0:
        raise ValueError("Robot auto decision timestamp must not be negative")
    if record.snapshot_sha256 is not None and (
        len(record.snapshot_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in record.snapshot_sha256)
    ):
        raise ValueError("Robot auto decision snapshot hash is invalid")


_AUTO_DECISION_INSERT = """INSERT INTO robot_auto_decisions (
    decision_id, trading_account_id, candidate_ref, pattern, symbol,
    timeframe, source_identity, snapshot_sha256, mode, policy_version,
    outcome, reason_code, evaluated_at_ms, resulting_candidate_id, facts_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

def _auto_decision_values(record: "RobotAutoDecisionRecord") -> tuple:
    return (
        record.decision_id, record.trading_account_id.value, record.candidate_ref, record.pattern,
        record.symbol.value, record.timeframe, record.source_identity, record.snapshot_sha256,
        record.mode, record.policy_version, record.outcome, record.reason_code,
        record.evaluated_at_ms, record.resulting_candidate_id, record.facts_json,
    )


# O(1) owner-side freshness check of a SHADOW chunk: Autopilot state (OFF/STOP/mode
# toggles), Robot runtime state and the audit tail. Compared with the values read in
# the snapshot the facts were computed from.
_SHADOW_COMMIT_MARKERS_SQL = """SELECT
    (SELECT json_array(version, updated_at_ms, mode) FROM robot_autopilot_state WHERE trading_account_id=:a),
    (SELECT json_array(version, updated_at_ms, mode, recovery_status) FROM robot_runtime_state WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(max(evaluated_at_ms), 0)) FROM robot_auto_decisions WHERE trading_account_id=:a)"""

# Everything the SHADOW facts are computed from, as ONE statement (one execute, one row):
# every UPDATE of these tables bumps version/state_revision/updated_at_ms (checked against
# the UPDATE statements in this module); append-only tables are covered by their count.
_SHADOW_FULL_MARKERS_SQL = _SHADOW_COMMIT_MARKERS_SQL + """,
    (SELECT json_array(count(*), coalesce(max(version), 0), coalesce(max(updated_at_ms), 0)) FROM paper_accounts WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(max(updated_at_ms), 0), coalesce(sum(updated_at_ms), 0),
        coalesce(sum(length(status)), 0), coalesce(sum(length(filled_quantity)), 0), coalesce(sum(length(price)), 0))
        FROM paper_limit_orders WHERE trading_account_id=:a),
    (SELECT json_array(count(*)) FROM box_order_ownership WHERE trading_account_id=:a),
    (SELECT json_array(count(*)) FROM executions WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(max(version), 0), coalesce(sum(version), 0), coalesce(max(updated_at_ms), 0))
        FROM position_projections WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(max(version), 0), coalesce(sum(version), 0), coalesce(max(updated_at_ms), 0))
        FROM trading_commands WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(sum(state_revision), 0), coalesce(max(updated_at_ms), 0))
        FROM robot_candidates WHERE trading_account_id=:a),
    (SELECT json_array(count(*), coalesce(sum(version), 0), coalesce(max(updated_at_ms), 0), coalesce(sum(exit_time_ms IS NULL), 0))
        FROM robot_trades WHERE trading_account_id=:a)"""


class ImmutableExecutionConflict(PersistenceError):
    """Raised when one execution identity is reused with different evidence."""


class ExecutionApplyResult(str, Enum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"
    PAPER_EXPOSURE_CAP = "paper_exposure_cap"
    PAPER_EXPOSURE_UNAVAILABLE = "paper_exposure_unavailable"


ROBOT_MODES = {"ROBOT_STOPPED", "ROBOT_RUNNING"}
ROBOT_RECOVERY_STATUSES = {
    "ROBOT_STOPPED", "RECONCILING", "READY", "RECONCILIATION_REQUIRED", "PAUSED",
}
ROBOT_CANDIDATE_STATUSES = {"BOX_PLAN_ONLY", "APPROVED", "OPEN", "CLOSED", "EXPIRED", "INVALIDATED"}
ROBOT_ENTRY_PATHS = {"LIMIT", "MARKET", "MIXED"}
ROBOT_DIRECTIONS = {"LONG", "SHORT"}
ROBOT_RUNTIME_STATE_PAIRS = {
    ("ROBOT_STOPPED", "ROBOT_STOPPED"),
    ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED"),
    ("ROBOT_RUNNING", "RECONCILING"),
    ("ROBOT_RUNNING", "READY"),
    ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
    ("ROBOT_RUNNING", "PAUSED"),
}
SCANNER_MODES = {"SCANNER_STOPPED", "SCANNER_RUNNING", "SCANNER_PAUSED"}
ROBOT_AUTOPILOT_MODES = {"OFF", "SHADOW", "PAPER_AUTO"}
ROBOT_AUTO_DECISION_OUTCOMES = {"ALLOW", "WAIT", "REJECT"}
ROBOT_CANDIDATE_TRANSITIONS = {
    "BOX_PLAN_ONLY": set(),
    "APPROVED": {"APPROVED", "EXPIRED", "INVALIDATED"},
    "OPEN": {"OPEN"},
    "CLOSED": {"CLOSED"},
    "EXPIRED": {"EXPIRED"},
    "INVALIDATED": {"INVALIDATED"},
}
ROBOT_EXIT_REASONS = {
    "STOP", "TAKE", "MANUAL", "TAKEOVER",
    "EMERGENCY_CLOSE", "EMERGENCY_PROTECTION_FAILURE", "CATAPULT_FULL",
}
PAPER_PROTECTION_WINNING_LEGS = {"STOP", "TAKE", "EMERGENCY_CLOSE"}
PAPER_PROTECTION_OBLIGATION_TRANSITIONS = {
    "TRIGGERED": {"DISPATCHING"},
    "DISPATCHING": {"RESOLVED"},
    "RESOLVED": set(),
}


@dataclass(frozen=True, slots=True)
class CommandRecord:
    command_id: CommandId
    order_link_id: str
    trading_account_id: TradingAccountId
    category: Category
    symbol: Symbol
    position_idx: int
    command_kind: str
    side: OrderSide
    requested_notional: Notional
    normalized_price: Price | None
    normalized_quantity: Quantity | None
    origin: Origin
    controller: Controller
    current_state: CommandState
    version: int
    exchange_order_id: OrderId | None
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.order_link_id, str) or not self.order_link_id.strip():
            raise ValueError("order_link_id must be a non-empty string")
        if not isinstance(self.command_kind, str) or not self.command_kind.strip():
            raise ValueError("command_kind must be a non-empty string")
        if self.category is not Category.LINEAR or self.position_idx != 0:
            raise ValueError("Manual v1 command requires linear One-Way position_idx=0")
        if self.version < 1:
            raise ValueError("command version must be positive")
        if self.created_at_ms < 0 or self.updated_at_ms < self.created_at_ms:
            raise ValueError("command timestamps are invalid")


@dataclass(frozen=True, slots=True)
class SubmitEligibility:
    """Proof returned only after command identity has durably committed."""

    command_id: CommandId
    order_link_id: str
    committed_version: int


@dataclass(frozen=True, slots=True)
class LiveMarketActionRecord:
    trading_account_id: TradingAccountId
    session_generation: int
    client_action_id: str
    request_fingerprint: str
    command_id: CommandId
    order_link_id: str
    dispatch_started: bool
    created_at_ms: int


class LiveLimitAcceptanceState(str, Enum):
    ARMED = "ARMED"
    EXHAUSTED = "EXHAUSTED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


@dataclass(frozen=True, slots=True)
class LiveLimitAcceptanceSessionRecord:
    acceptance_session_id: str
    trading_account_id: TradingAccountId
    environment: str
    symbol: Symbol
    capability: str
    state: LiveLimitAcceptanceState
    max_create_count: int
    aggregate_notional_ceiling: Decimal
    per_order_ceiling: Decimal
    reserved_count: int
    reserved_notional: Decimal
    opened_at_ms: int
    expires_at_ms: int
    authorized_build_sha: str
    database_identity: str
    operator_authorization_reference: str
    authorized_session_generation: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class LiveLimitRuntimeAttribution:
    build_sha: str
    process_instance_id: str
    process_started_at_ms: int
    process_id: int
    database_path: str
    database_identity: str
    schema_version: int
    host_identity: str


@dataclass(frozen=True, slots=True)
class LiveLimitActionRecord:
    acceptance_session_id: str
    trading_account_id: TradingAccountId
    environment: str
    capability: str
    session_generation: int
    symbol: Symbol
    operation: str
    client_action_id: str
    request_fingerprint: str
    command_id: CommandId
    order_link_id: str
    exchange_order_id: OrderId | None
    dispatch_state: str
    reconciliation_state: str
    reserved_count: int
    reserved_notional: Decimal
    runtime: LiveLimitRuntimeAttribution
    created_at_ms: int
    updated_at_ms: int
    outcome_disposition: str | None
    outcome_reason: str | None
    outcome_at_ms: int | None
    outcome_code: int | None


@dataclass(frozen=True, slots=True)
class LiveLimitAdmissionResult:
    action: LiveLimitActionRecord
    created: bool


@dataclass(frozen=True, slots=True)
class LiveLimitOperationRecord:
    acceptance_session_id: str
    trading_account_id: TradingAccountId
    session_generation: int
    symbol: Symbol
    client_action_id: str
    command_id: CommandId
    operation: str
    parent_client_action_id: str
    parent_order_link_id: str
    parent_exchange_order_id: OrderId
    request_fingerprint: str
    requested_price: Decimal | None
    requested_quantity: Decimal | None
    conservative_notional: Decimal | None
    dispatch_state: str
    reconciliation_state: str
    outcome_disposition: str | None
    outcome_reason: str | None
    outcome_code: int | None
    outcome_at_ms: int | None
    runtime: LiveLimitRuntimeAttribution
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class LiveLimitOperationAdmissionResult:
    operation: LiveLimitOperationRecord
    created: bool


@dataclass(frozen=True, slots=True)
class PositionProjectionUpdate:
    """Engine-supplied operational projection; never exchange authority."""

    position_key: PositionKey
    side: PositionSide
    quantity: Quantity
    average_entry: Price | None
    realized_pnl: Decimal
    accumulated_fee: Decimal
    engaged_notional: Notional
    sync_state: str
    expected_version: int | None
    updated_at_ms: int

    def __post_init__(self) -> None:
        _decimal_text(self.realized_pnl)
        _decimal_text(self.accumulated_fee)
        if not isinstance(self.sync_state, str) or not self.sync_state.strip():
            raise ValueError("sync_state must be a non-empty string")
        if self.expected_version is not None and self.expected_version < 1:
            raise ValueError("expected projection version must be positive")
        if self.updated_at_ms < 0:
            raise ValueError("projection timestamp must not be negative")
        if self.side is PositionSide.FLAT and self.quantity.value != 0:
            raise ValueError("flat projection must have zero quantity")
        if self.side is not PositionSide.FLAT and self.quantity.value <= 0:
            raise ValueError("open projection must have positive quantity")


@dataclass(frozen=True, slots=True)
class PositionProjectionRecord:
    position_key: PositionKey
    side: PositionSide
    quantity: Quantity
    average_entry: Price | None
    realized_pnl: Decimal
    accumulated_fee: Decimal
    engaged_notional: Notional
    sync_state: str
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class ReconciliationCheckpointUpdate:
    """Application-supplied reconciliation result; persistence adds no semantics."""

    position_key: PositionKey
    generation: int
    outcome: str
    exchange_snapshot_at_ms: int
    exchange_sequence: int | None
    started_at_ms: int
    completed_at_ms: int | None
    expected_version: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        if self.generation < 1:
            raise ValueError("reconciliation generation must be positive")
        if not isinstance(self.outcome, str) or not self.outcome.strip():
            raise ValueError("reconciliation outcome must be non-empty")
        if self.exchange_snapshot_at_ms < 0:
            raise ValueError("exchange snapshot timestamp must not be negative")
        if self.exchange_sequence is not None and self.exchange_sequence < 0:
            raise ValueError("exchange sequence must not be negative")
        if self.started_at_ms < 0:
            raise ValueError("reconciliation start timestamp must not be negative")
        if self.completed_at_ms is not None and self.completed_at_ms < self.started_at_ms:
            raise ValueError("reconciliation completion precedes its start")
        if self.expected_version < 1:
            raise ValueError("checkpoint expected version must be positive")
        if self.updated_at_ms < self.started_at_ms:
            raise ValueError("checkpoint update precedes reconciliation start")
        if self.completed_at_ms is not None and self.updated_at_ms < self.completed_at_ms:
            raise ValueError("checkpoint update precedes reconciliation completion")


@dataclass(frozen=True, slots=True)
class ReconciliationCheckpointRecord:
    position_key: PositionKey
    generation: int
    outcome: str
    exchange_snapshot_at_ms: int
    exchange_sequence: int | None
    started_at_ms: int
    completed_at_ms: int | None
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class CommandStateHistoryRecord:
    command_id: CommandId
    previous_state: CommandState | None
    next_state: CommandState
    reason: str
    occurred_at_ms: int


@dataclass(frozen=True, slots=True)
class StoreSettings:
    schema_version: int
    journal_mode: str
    foreign_keys: bool
    busy_timeout_ms: int
    synchronous: int


@dataclass(frozen=True, slots=True)
class PaperAccountRecord:
    trading_account_id: TradingAccountId
    initial_deposit_usdt: Decimal
    equity_usdt: Decimal
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class BoxOwnedPaperLimitSpec:
    slot: int
    client_action_id: str
    request_fingerprint: str
    order_id: OrderId
    order_link_id: str
    side: OrderSide
    price: Decimal
    quantity: Decimal
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class BoxOwnedPaperMarketSpec:
    slot: int
    order_id: OrderId


@dataclass(frozen=True, slots=True)
class BoxOrderOwnershipRecord:
    order_id: OrderId
    candidate_id: str
    role: str
    slot: int


@dataclass(frozen=True, slots=True)
class PaperLimitOrderRecord:
    order_id: OrderId
    order_link_id: str
    trading_account_id: TradingAccountId
    symbol: Symbol
    side: OrderSide
    price: Decimal
    quantity: Decimal
    filled_quantity: Decimal
    time_in_force: str
    status: str
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class CleanupRunRecord:
    cleanup_id: str
    position_key: PositionKey
    cause: str
    reconciliation_generation: int
    confirmed_at_ms: int
    status: str
    version: int
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class CleanupItemRecord:
    cleanup_id: str
    order_id: OrderId
    order_link_id: str | None
    cancel_command_id: CommandId
    cancel_order_link_id: str
    status: str
    version: int
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class ProtectionIntentRecord:
    command_id: CommandId
    position_key: PositionKey
    take_profit: Decimal | None
    stop_loss: Decimal | None
    tp_trigger_by: str
    sl_trigger_by: str
    status: str
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class ProtectionProjectionRecord:
    position_key: PositionKey
    status: str
    take_profit: Decimal | None
    stop_loss: Decimal | None
    trailing_stop: Decimal | None
    pending_command_id: CommandId | None
    version: int
    evidence_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class RobotRuntimeStateRecord:
    trading_account_id: TradingAccountId
    mode: str
    recovery_status: str
    reason: str | None
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class ScannerRuntimeStateRecord:
    trading_account_id: TradingAccountId
    mode: str
    reason: str | None
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class RobotAutopilotStateRecord:
    trading_account_id: TradingAccountId
    mode: str
    reason: str | None
    version: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class RobotAutoDecisionRecord:
    decision_id: str
    trading_account_id: TradingAccountId
    candidate_ref: str
    pattern: str
    symbol: Symbol
    timeframe: str
    source_identity: str
    snapshot_sha256: str | None
    mode: str
    policy_version: str
    outcome: str
    reason_code: str
    evaluated_at_ms: int
    resulting_candidate_id: str | None
    facts_json: str = "{}"


@dataclass(frozen=True, slots=True)
class RobotCandidateRecord:
    candidate_id: str
    trading_account_id: TradingAccountId
    symbol: Symbol
    status: str
    signal_snapshot: dict[str, object]
    snapshot_sha256: str
    robot_state: dict[str, object] | None
    state_revision: int
    approved_at_ms: int | None
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class RobotCandidatePortfolioView:
    """Portfolio-collector projection of one Robot candidate (A6, P0 RUN #3).

    Identity, status, Robot state and lineage as in ``RobotCandidateRecord``. The
    signal snapshot is the full, hash-verified snapshot only for a handoff participant
    (a candidate carrying ``source_box_candidate_id``, or one named as a source); for
    every other candidate it is empty, which is all the collector reads from it there.
    """

    candidate_id: str
    trading_account_id: TradingAccountId
    symbol: Symbol
    status: str
    signal_snapshot: dict[str, object]
    snapshot_sha256: str
    robot_state: dict[str, object] | None
    state_revision: int
    approved_at_ms: int | None
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class RobotCandidateStateRecord:
    """Lightweight active-candidate projection: no signal snapshot, no hash check."""

    candidate_id: str
    symbol: Symbol
    status: str
    robot_state: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class RobotTradeRecord:
    trade_id: str
    trading_account_id: TradingAccountId
    candidate_id: str
    symbol: Symbol
    direction: str
    pattern: str
    source_timeframe: str
    signal_time_ms: int
    entry_time_ms: int
    entry_path: str
    actual_wv: Decimal
    average_entry: Decimal
    stop_price: Decimal
    take_price: Decimal
    exit_time_ms: int | None
    exit_price: Decimal | None
    exit_reason: str | None
    realized_pnl_usdt: Decimal | None
    realized_pnl_pct: Decimal | None
    fees_costs_usdt: Decimal | None
    version: int
    created_at_ms: int
    updated_at_ms: int
    entry_quantity: Decimal | None
    entry_position_version: int | None


@dataclass(frozen=True, slots=True)
class RobotPristineTargetingProof:
    """Strict account-snapshot proof for the common never-mutated target."""

    candidate_id: str
    attempt_index: int | None
    reserved_risk_usdt: object | None


@dataclass(frozen=True, slots=True)
class PaperProtectionObligationRecord:
    obligation_id: str
    trade_id: str
    trading_account_id: TradingAccountId
    symbol: Symbol
    protection_version: int
    winning_leg: str
    trigger_price: Decimal
    observed_exit_price: Decimal
    observed_quantity: Decimal
    market_event_id: str
    source_received_at_ms: int
    source_generation: int | None
    source_sequence: int | None
    source_update_id: int | None
    source_event_at_ms: int | None
    source_matching_engine_cts_ms: int | None
    observed_bid_price: Decimal | None
    observed_ask_price: Decimal | None
    latched_at_ms: int
    order_id: OrderId
    exec_id: ExecutionId
    status: str
    version: int
    updated_at_ms: int


def _decimal_text(value: Decimal) -> str:
    if not isinstance(value, Decimal):
        raise TypeError("persistent decimal values must be Decimal")
    if not value.is_finite():
        raise ValueError("persistent decimal values must be finite")
    return str(value)


def _canonical_json(value: dict[str, object]) -> str:
    if not isinstance(value, dict):
        raise TypeError("Robot JSON value must be an object")
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def _optional_decimal_value(value: Decimal | None) -> str | None:
    return _decimal_text(value) if value is not None else None


def _load_decimal(value: str) -> Decimal:
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise SchemaError("invalid persisted Decimal value") from exc
    if not result.is_finite():
        raise SchemaError("persisted Decimal value must be finite")
    return result


def _robot_auto_decision_from_row(row: sqlite3.Row) -> RobotAutoDecisionRecord:
    return RobotAutoDecisionRecord(
        decision_id=row["decision_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        candidate_ref=row["candidate_ref"],
        pattern=row["pattern"],
        symbol=Symbol(row["symbol"]),
        timeframe=row["timeframe"],
        source_identity=row["source_identity"],
        snapshot_sha256=row["snapshot_sha256"],
        mode=row["mode"],
        policy_version=row["policy_version"],
        outcome=row["outcome"],
        reason_code=row["reason_code"],
        evaluated_at_ms=int(row["evaluated_at_ms"]),
        resulting_candidate_id=row["resulting_candidate_id"],
        facts_json=row["facts_json"],
    )


def _paper_limit_from_row(row: sqlite3.Row) -> PaperLimitOrderRecord:
    return PaperLimitOrderRecord(
        order_id=OrderId(row["order_id"]),
        order_link_id=row["order_link_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        symbol=Symbol(row["symbol"]),
        side=OrderSide(row["side"]),
        price=_load_decimal(row["price"]),
        quantity=_load_decimal(row["quantity"]),
        filled_quantity=_load_decimal(row["filled_quantity"]),
        time_in_force=row["time_in_force"],
        status=row["status"],
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _live_limit_session_from_row(row: sqlite3.Row) -> LiveLimitAcceptanceSessionRecord:
    return LiveLimitAcceptanceSessionRecord(
        acceptance_session_id=row["acceptance_session_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        environment=row["environment"],
        symbol=Symbol(row["symbol"]),
        capability=row["capability"],
        state=LiveLimitAcceptanceState(row["state"]),
        max_create_count=int(row["max_create_count"]),
        aggregate_notional_ceiling=_load_decimal(row["aggregate_notional_ceiling"]),
        per_order_ceiling=_load_decimal(row["per_order_ceiling"]),
        reserved_count=int(row["reserved_count"]),
        reserved_notional=_load_decimal(row["reserved_notional"]),
        opened_at_ms=int(row["opened_at_ms"]),
        expires_at_ms=int(row["expires_at_ms"]),
        authorized_build_sha=row["authorized_build_sha"],
        database_identity=row["database_identity"],
        operator_authorization_reference=row["operator_authorization_reference"],
        authorized_session_generation=int(row["authorized_session_generation"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _live_limit_action_from_row(row: sqlite3.Row) -> LiveLimitActionRecord:
    runtime = LiveLimitRuntimeAttribution(
        build_sha=row["build_sha"],
        process_instance_id=row["process_instance_id"],
        process_started_at_ms=int(row["process_started_at_ms"]),
        process_id=int(row["process_id"]),
        database_path=row["database_path"],
        database_identity=row["database_identity"],
        schema_version=int(row["schema_version"]),
        host_identity=row["host_identity"],
    )
    return LiveLimitActionRecord(
        acceptance_session_id=row["acceptance_session_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        environment=row["environment"],
        capability=row["capability"],
        session_generation=int(row["session_generation"]),
        symbol=Symbol(row["symbol"]),
        operation=row["operation"],
        client_action_id=row["client_action_id"],
        request_fingerprint=row["request_fingerprint"],
        command_id=CommandId(row["command_id"]),
        order_link_id=row["order_link_id"],
        exchange_order_id=(OrderId(row["exchange_order_id"])
                           if row["exchange_order_id"] is not None else None),
        dispatch_state=row["dispatch_state"],
        reconciliation_state=row["reconciliation_state"],
        reserved_count=int(row["reserved_count"]),
        reserved_notional=_load_decimal(row["reserved_notional"]),
        runtime=runtime,
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
        outcome_disposition=row["outcome_disposition"],
        outcome_reason=row["outcome_reason"],
        outcome_at_ms=(int(row["outcome_at_ms"])
                       if row["outcome_at_ms"] is not None else None),
        outcome_code=(int(row["outcome_code"])
                      if row["outcome_code"] is not None else None),
    )


def _live_limit_operation_from_row(row: sqlite3.Row) -> LiveLimitOperationRecord:
    return LiveLimitOperationRecord(
        acceptance_session_id=row["acceptance_session_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        session_generation=int(row["session_generation"]),
        symbol=Symbol(row["symbol"]),
        client_action_id=row["client_action_id"],
        command_id=CommandId(row["command_id"]),
        operation=row["operation"],
        parent_client_action_id=row["parent_client_action_id"],
        parent_order_link_id=row["parent_order_link_id"],
        parent_exchange_order_id=OrderId(row["parent_exchange_order_id"]),
        request_fingerprint=row["request_fingerprint"],
        requested_price=(_load_decimal(row["requested_price"])
                         if row["requested_price"] is not None else None),
        requested_quantity=(_load_decimal(row["requested_quantity"])
                            if row["requested_quantity"] is not None else None),
        conservative_notional=(_load_decimal(row["conservative_notional"])
                               if row["conservative_notional"] is not None else None),
        dispatch_state=row["dispatch_state"],
        reconciliation_state=row["reconciliation_state"],
        outcome_disposition=row["outcome_disposition"],
        outcome_reason=row["outcome_reason"],
        outcome_code=(int(row["outcome_code"])
                      if row["outcome_code"] is not None else None),
        outcome_at_ms=(int(row["outcome_at_ms"])
                       if row["outcome_at_ms"] is not None else None),
        runtime=LiveLimitRuntimeAttribution(
            row["build_sha"], row["process_instance_id"],
            int(row["process_started_at_ms"]), int(row["process_id"]),
            row["database_path"], row["database_identity"],
            int(row["schema_version"]), row["host_identity"],
        ),
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _robot_candidate_view_from_row(row: dict) -> RobotCandidatePortfolioView:
    try:
        state = json.loads(row["robot_state_json"]) if row["robot_state_json"] else None
        snapshot = json.loads(row["snapshot"]) if row["snapshot"] is not None else {}
    except (json.JSONDecodeError, TypeError) as exc:
        raise SchemaError("persisted Robot candidate JSON is corrupt") from exc
    if not isinstance(snapshot, dict) or (state is not None and not isinstance(state, dict)):
        raise SchemaError("persisted Robot candidate JSON must contain objects")
    if row["snapshot"] is not None and hashlib.sha256(
            _canonical_json(snapshot).encode("utf-8")).hexdigest() != row["snapshot_sha256"]:
        raise SchemaError("persisted Robot candidate snapshot hash mismatch")
    return RobotCandidatePortfolioView(
        candidate_id=row["candidate_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        symbol=Symbol(row["symbol"]), status=row["status"], signal_snapshot=snapshot,
        snapshot_sha256=row["snapshot_sha256"], robot_state=state,
        state_revision=int(row["state_revision"]),
        approved_at_ms=(int(row["approved_at_ms"]) if row["approved_at_ms"] is not None else None),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _robot_candidate_view_from_packed(
    row: list, account: TradingAccountId,
) -> RobotCandidatePortfolioView:
    """Decode the single packed portfolio result without reparsing every JSON cell."""
    try:
        state = row[5]
        snapshot_payload = row[9]
        # Only objects are embedded by SQL. Other JSON remains text so
        # JSON null cannot masquerade as an intentionally omitted snapshot.
        if isinstance(state, str):
            state = json.loads(state) if state else None
        snapshot = (json.loads(snapshot_payload) if isinstance(snapshot_payload, str)
                    else snapshot_payload if snapshot_payload is not None else {})
    except (IndexError, TypeError, json.JSONDecodeError) as exc:
        raise SchemaError("persisted Robot candidate projection is corrupt") from exc
    if not isinstance(snapshot, dict) or (state is not None and not isinstance(state, dict)):
        raise SchemaError("persisted Robot candidate JSON must contain objects")
    if snapshot_payload is not None and hashlib.sha256(
            _canonical_json(snapshot).encode("utf-8")).hexdigest() != row[4]:
        raise SchemaError("persisted Robot candidate snapshot hash mismatch")
    return RobotCandidatePortfolioView(
        candidate_id=row[0], trading_account_id=account,
        symbol=Symbol(row[2]), status=row[3], signal_snapshot=snapshot,
        snapshot_sha256=row[4], robot_state=state,
        state_revision=int(row[6]),
        approved_at_ms=(int(row[7]) if row[7] is not None else None),
        updated_at_ms=int(row[8]),
    )


def _robot_candidate_from_row(row: sqlite3.Row) -> RobotCandidateRecord:
    try:
        snapshot = json.loads(row["signal_snapshot_json"])
        state = json.loads(row["robot_state_json"]) if row["robot_state_json"] else None
    except (json.JSONDecodeError, TypeError) as exc:
        raise SchemaError("persisted Robot candidate JSON is corrupt") from exc
    if not isinstance(snapshot, dict) or (state is not None and not isinstance(state, dict)):
        raise SchemaError("persisted Robot candidate JSON must contain objects")
    canonical_snapshot = _canonical_json(snapshot)
    if hashlib.sha256(canonical_snapshot.encode("utf-8")).hexdigest() != row["snapshot_sha256"]:
        raise SchemaError("persisted Robot candidate snapshot hash mismatch")
    if row["status"] == "BOX_PLAN_ONLY":
        try:
            canonical, identity, symbol = _canonical_box_plan(snapshot)
        except (ValueError, TypeError) as exc:
            raise SchemaError("persisted Box plan violates its contract") from exc
        account = row["trading_account_id"]
        if (identity != row["candidate_id"] or symbol != row["symbol"]
                or not (account == "paper" or account.startswith("simulation:"))
                or canonical != canonical_snapshot
                or row["approved_at_ms"] is not None or state is not None
                or row["state_revision"] != 0):
            raise SchemaError("persisted Box plan identity or lifecycle mismatch")
    return RobotCandidateRecord(
        candidate_id=row["candidate_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        symbol=Symbol(row["symbol"]), status=row["status"], signal_snapshot=snapshot,
        snapshot_sha256=row["snapshot_sha256"], robot_state=state,
        state_revision=int(row["state_revision"]), approved_at_ms=(int(row["approved_at_ms"]) if row["approved_at_ms"] is not None else None),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _robot_candidate_state_from_row(row: sqlite3.Row) -> RobotCandidateStateRecord:
    try:
        state = json.loads(row["robot_state_json"]) if row["robot_state_json"] else None
    except (json.JSONDecodeError, TypeError) as exc:
        raise SchemaError("persisted Robot candidate JSON is corrupt") from exc
    if state is not None and not isinstance(state, dict):
        raise SchemaError("persisted Robot candidate JSON must contain objects")
    return RobotCandidateStateRecord(
        candidate_id=row["candidate_id"], symbol=Symbol(row["symbol"]),
        status=row["status"], robot_state=state,
    )


def _robot_trade_from_row(row: sqlite3.Row) -> RobotTradeRecord:
    optional_decimal = lambda value: _load_decimal(value) if value is not None else None
    return RobotTradeRecord(
        trade_id=row["trade_id"], trading_account_id=TradingAccountId(row["trading_account_id"]),
        candidate_id=row["candidate_id"], symbol=Symbol(row["symbol"]),
        direction=row["direction"], pattern=row["pattern"], source_timeframe=row["source_timeframe"],
        signal_time_ms=int(row["signal_time_ms"]), entry_time_ms=int(row["entry_time_ms"]),
        entry_path=row["entry_path"], actual_wv=_load_decimal(row["actual_wv"]),
        average_entry=_load_decimal(row["average_entry"]), stop_price=_load_decimal(row["stop_price"]),
        take_price=_load_decimal(row["take_price"]),
        exit_time_ms=int(row["exit_time_ms"]) if row["exit_time_ms"] is not None else None,
        exit_price=optional_decimal(row["exit_price"]), exit_reason=row["exit_reason"],
        realized_pnl_usdt=optional_decimal(row["realized_pnl_usdt"]),
        realized_pnl_pct=optional_decimal(row["realized_pnl_pct"]),
        fees_costs_usdt=optional_decimal(row["fees_costs_usdt"]), version=int(row["version"]),
        created_at_ms=int(row["created_at_ms"]), updated_at_ms=int(row["updated_at_ms"]),
        entry_quantity=optional_decimal(row["entry_quantity"]),
        entry_position_version=(
            int(row["entry_position_version"]) if row["entry_position_version"] is not None else None
        ),
    )


def _paper_protection_obligation_from_row(row: sqlite3.Row) -> PaperProtectionObligationRecord:
    return PaperProtectionObligationRecord(
        obligation_id=row["obligation_id"],
        trade_id=row["trade_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        symbol=Symbol(row["symbol"]),
        protection_version=int(row["protection_version"]),
        winning_leg=row["winning_leg"],
        trigger_price=_load_decimal(row["trigger_price"]),
        observed_exit_price=_load_decimal(row["observed_exit_price"]),
        observed_quantity=_load_decimal(row["observed_quantity"]),
        market_event_id=row["market_event_id"],
        source_received_at_ms=int(row["source_received_at_ms"]),
        source_generation=(
            int(row["source_generation"]) if row["source_generation"] is not None else None
        ),
        source_sequence=(
            int(row["source_sequence"]) if row["source_sequence"] is not None else None
        ),
        source_update_id=(
            int(row["source_update_id"]) if row["source_update_id"] is not None else None
        ),
        source_event_at_ms=(
            int(row["source_event_at_ms"]) if row["source_event_at_ms"] is not None else None
        ),
        source_matching_engine_cts_ms=(
            int(row["source_matching_engine_cts_ms"])
            if row["source_matching_engine_cts_ms"] is not None
            else None
        ),
        observed_bid_price=(
            _load_decimal(row["observed_bid_price"])
            if row["observed_bid_price"] is not None
            else None
        ),
        observed_ask_price=(
            _load_decimal(row["observed_ask_price"])
            if row["observed_ask_price"] is not None
            else None
        ),
        latched_at_ms=int(row["latched_at_ms"]),
        order_id=OrderId(row["order_id"]),
        exec_id=ExecutionId(row["exec_id"]),
        status=row["status"],
        version=int(row["version"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _stable_paper_protection_identities(trade_id: str) -> tuple[str, OrderId, ExecutionId]:
    digest = hashlib.sha256(f"paper-protection\0{trade_id}".encode("utf-8")).hexdigest()
    return (
        f"paper-protection-{digest}",
        OrderId(f"paper-protection-order-{digest}"),
        ExecutionId(f"paper-protection-exec-{digest}"),
    )


def _canonical_box_plan(snapshot: dict[str, object]) -> tuple[str, str, str]:
    """Validate JSON-only frozen inputs; Decimal values use canonical strings."""
    if not isinstance(snapshot, dict):
        raise ValueError("Box snapshot must be an object")
    expected = {"contract_version", "planner_version", "pattern", "environment",
                "execution_authorized", "attempt", "identity", "decision_time_ms",
                "anchors", "fibonacci", "inputs", "plan"}
    if set(snapshot) != expected:
        raise ValueError("Box snapshot fields do not match contract v1")
    if (snapshot["contract_version"] != 1 or type(snapshot["contract_version"]) is not int
            or snapshot["pattern"] != "IKIGAI_BOX" or snapshot["environment"] != "PAPER"
            or snapshot["execution_authorized"] is not False
            or type(snapshot["attempt"]) is not int or snapshot["attempt"] != 1
            or not isinstance(snapshot["planner_version"], str) or not snapshot["planner_version"].strip()):
        raise ValueError("Box plan must be a versioned non-executable PAPER first attempt")
    identity = snapshot["identity"]
    keys = {"venue", "market", "symbol", "timeframe", "direction", "a_time_ms", "b_time_ms"}
    if not isinstance(identity, dict) or set(identity) != keys:
        raise ValueError("invalid Box formation identity")
    for key in ("venue", "market", "symbol", "timeframe", "direction"):
        value = identity[key]
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("invalid Box identity text")
    if (identity["direction"] not in {"LONG", "SHORT"}
            or not identity["timeframe"].isdecimal() or int(identity["timeframe"]) <= 0
            or identity["timeframe"] != str(int(identity["timeframe"]))
            or identity["symbol"] != identity["symbol"].upper()
            or identity["venue"] != identity["venue"].lower()
            or identity["market"] != identity["market"].lower()):
        raise ValueError("Box identity must use canonical instrument/timeframe values")
    for value in (identity["a_time_ms"], identity["b_time_ms"], snapshot["decision_time_ms"]):
        if type(value) is not int or value < 0:
            raise ValueError("invalid Box source timestamp")
    if not identity["a_time_ms"] < identity["b_time_ms"] <= snapshot["decision_time_ms"]:
        raise ValueError("invalid Box anchor chronology")

    def fields(value, names):
        if not isinstance(value, dict) or set(value) != set(names.split()):
            raise ValueError("invalid Box snapshot field set")
        return value

    def decimal(value, *, zero=False):
        if not isinstance(value, str):
            raise ValueError("Box decimals must be strings")
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("invalid Box decimal") from exc
        if not number.is_finite() or (number < 0 if zero else number <= 0):
            raise ValueError("invalid Box decimal range")
        # No context-dependent Decimal.normalize() rounding.
        text = format(number, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if number == 0 else text

    data = json.loads(json.dumps(snapshot, allow_nan=False))
    for section, names in (("anchors", "a_price b_price"), ("fibonacci", "f1 f1618 f2618")):
        obj = fields(data[section], names)
        for key in obj:
            obj[key] = decimal(obj[key])
    inputs = fields(data["inputs"], "working_quantity tick_size entry_fee_rate target_fee_rate stop_fee_rate structural_stop")
    for key in inputs:
        if key == "structural_stop" and inputs[key] is None:
            continue
        inputs[key] = decimal(inputs[key], zero=key.endswith("fee_rate"))
        if key.endswith("fee_rate") and Decimal(inputs[key]) >= 1:
            raise ValueError("invalid Box fee rate")
    plan = fields(data["plan"], "direction limit_prices limit_quantities frozen_f1 frozen_f1618 take_price grid_spacing stop_price stop_basis full_position slices partial_fill_loss_upper_bound minimum_partial_fill_rr environment execution_authorized")
    if (plan["direction"] != identity["direction"] or plan["environment"] != "PAPER"
            or plan["execution_authorized"] is not False
            or plan["stop_basis"] not in {"STRUCTURAL", "FULL_GRID_RR_CAP"}):
        raise ValueError("invalid frozen Box plan")
    for key in ("limit_prices", "limit_quantities"):
        if not isinstance(plan[key], list) or len(plan[key]) != 4:
            raise ValueError("Box plan requires four slices")
        plan[key] = [decimal(value) for value in plan[key]]
    for key in ("frozen_f1", "frozen_f1618", "take_price", "grid_spacing", "stop_price",
                "partial_fill_loss_upper_bound", "minimum_partial_fill_rr"):
        plan[key] = decimal(plan[key])
    if not isinstance(plan["slices"], list) or len(plan["slices"]) != 4:
        raise ValueError("Box plan requires four exposures")
    for exposure in [plan["full_position"], *plan["slices"]]:
        fields(exposure, "quantity average_entry net_target_profit net_stop_loss reward_risk")
        for key in exposure:
            exposure[key] = decimal(exposure[key])
    if (plan["frozen_f1"] != data["fibonacci"]["f1"]
            or plan["frozen_f1618"] != data["fibonacci"]["f1618"]
            or data["anchors"]["b_price"] != data["fibonacci"]["f1"]):
        raise ValueError("Box frozen levels disagree")
    key = {"identity": identity, "account": "paper", "pattern": "IKIGAI_BOX", "attempt": 1}
    candidate_id = "box-plan-" + hashlib.sha256(_canonical_json(key).encode("utf-8")).hexdigest()
    return _canonical_json(data), candidate_id, identity["symbol"]


class SQLiteStore:
    """Synchronous store owned by one backend thread and writer."""

    def __init__(
        self, connection: sqlite3.Connection, path: Path, busy_timeout_ms: int,
        *, allow_simulation_box_accounts: bool = False,
    ):
        self._connection = connection
        self.path = path
        self._busy_timeout_ms = busy_timeout_ms
        self._allow_simulation_box_accounts = allow_simulation_box_accounts
        self._owner_thread = threading.get_ident()

    @classmethod
    def open(
        cls, path: str | Path, *, busy_timeout_ms: int = 5000,
        allow_simulation_box_accounts: bool = False,
    ) -> "SQLiteStore":
        database_path = Path(path)
        if not str(database_path):
            raise ValueError("an explicit database path is required")
        if busy_timeout_ms <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        if type(allow_simulation_box_accounts) is not bool:
            raise TypeError("allow_simulation_box_accounts must be bool")

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                database_path,
                timeout=busy_timeout_ms / 1000,
                isolation_level=None,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            connection.execute("PRAGMA synchronous = FULL")
            journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise SchemaError("database did not enter WAL mode")
            cls._initialize_or_validate_schema(connection)
            cls._ensure_robot_candidate_read_indexes(connection)
            cls._ensure_auto_decision_read_indexes(connection)
            cls._ensure_paper_ledger_read_indexes(connection)
            cls._ensure_robot_entry_orders(connection)
            return cls(
                connection, database_path, busy_timeout_ms,
                allow_simulation_box_accounts=allow_simulation_box_accounts,
            )
        except (sqlite3.DatabaseError, OSError) as exc:
            if connection is not None:
                connection.close()
            raise SchemaError("Terminal database is unavailable or corrupt") from exc
        except Exception:
            if connection is not None:
                connection.close()
            raise

    # Robot hot-path read access (P0 protection latency; same names and
    # definitions as main's schema v25 / PR #393). robot_candidates is a WITHOUT
    # ROWID table with multi-KB signal snapshots and no symbol/status index, so
    # per-symbol and active-status reads walk the whole candidate history.
    # Stable stays on schema 24: the indexes are created idempotently on open,
    # with no version bump (older builds ignore them), and a main that later
    # migrates to v25 finds them already present.
    # Include malformed non-plan snapshots in the partial index without
    # parsing them during index creation or writes. The actual portfolio read
    # still extracts the lineage and fails on malformed JSON as before.
    _PORTFOLIO_LINEAGE_EXPRESSION = "json_extract(signal_snapshot_json, '$.source_box_candidate_id')"
    _PORTFOLIO_LINEAGE_INDEX_PREDICATE = (
        "status <> 'BOX_PLAN_ONLY' AND CASE WHEN json_valid(signal_snapshot_json) THEN "
        + _PORTFOLIO_LINEAGE_EXPRESSION + " IS NOT NULL ELSE 1 END"
    )

    _ROBOT_CANDIDATE_READ_INDEXES = (
        ("robot_candidates_portfolio_linked",
         "robot_candidates(trading_account_id, candidate_id) WHERE "
         + _PORTFOLIO_LINEAGE_INDEX_PREDICATE),
        ("robot_candidates_account_symbol", "robot_candidates(trading_account_id, symbol)"),
        ("robot_candidates_account_status", "robot_candidates(trading_account_id, status)"),
        # Hot protection path: skip terminal signal history and an ORDER BY sort.
        ("robot_candidates_active_symbol",
         "robot_candidates(trading_account_id, symbol, approved_at_ms, candidate_id) "
         "WHERE status IN ('APPROVED', 'OPEN')"),
        # Partial index prevents each protected-book event from parsing all
        # historical candidates on a symbol. Only anomalous recovery markers
        # enter this tiny index; exact candidate evidence stays in the main row.
        # Extend the exact predicate without dropping existing indexes.
        # Existing stores acquire the new index on their normal open.
        ("robot_candidates_emergency_quarantine_v3",
         "robot_candidates(trading_account_id, symbol) "
         "WHERE robot_state_json IS NOT NULL AND ("
         "json_type(robot_state_json, '$.execution.emergency_close_pending') IS NOT NULL "
         "OR json_type(robot_state_json, '$.execution.emergency_close_intent') IS NOT NULL "
         "OR json_type(robot_state_json, '$.execution.box_emergency_close_intent') IS NOT NULL "
         "OR json_type(robot_state_json, '$.execution.wedge_catapult_intent') IS NOT NULL)"),
    )

    @staticmethod
    def _ensure_robot_candidate_read_indexes(connection: sqlite3.Connection) -> None:
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='robot_candidates'"
            )
        }
        missing = [
            (name, target)
            for name, target in SQLiteStore._ROBOT_CANDIDATE_READ_INDEXES
            if name not in present
        ]
        if not missing:
            return  # steady state: no write transaction on open
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name, target in missing:
                connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    # A6 owner-thread read access (P0 RUN #3 stall). robot_auto_decisions keeps a
    # multi-KB facts_json per row and grows with every WAIT reevaluation; this
    # covering index lets the A6 read set (first/latest decision per idea and
    # every SHADOW ALLOW) be found without walking the audit table. Created
    # idempotently on open with no version bump, like the candidate read indexes.
    _AUTO_DECISION_READ_INDEXES = (
        ("robot_auto_decisions_a6_heads",
         "robot_auto_decisions(trading_account_id, candidate_ref, source_identity, mode, "
         "policy_version, evaluated_at_ms, decision_id, outcome)"),
        # PAPER_AUTO admission must not scan the full immutable audit for these
        # two subsets. Match the existing predicates exactly, including invalid
        # non-null latches, so no admission fact or fail-closed behavior changes.
        ("robot_auto_decisions_shadow_allow",
         "robot_auto_decisions(trading_account_id, decision_id) "
         "WHERE mode='SHADOW' AND outcome='ALLOW'"),
        ("robot_auto_decisions_daily_latch",
         "robot_auto_decisions(trading_account_id, "
         "json_extract(facts_json, '$.daily_loss_gate.business_date_msk'), "
         "evaluated_at_ms, decision_id) WHERE mode='PAPER_AUTO' "
         "AND json_type(facts_json, '$.daily_loss_gate')='object' "
         "AND json_type(facts_json, '$.daily_loss_gate.latched') != 'null'"),
    )

    @staticmethod
    def _ensure_auto_decision_read_indexes(connection: sqlite3.Connection) -> None:
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='robot_auto_decisions'"
            )
        }
        missing = [
            (name, target)
            for name, target in SQLiteStore._AUTO_DECISION_READ_INDEXES
            if name not in present
        ]
        if not missing:
            return  # steady state: no write transaction on open
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name, target in missing:
                connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    # Admission repeatedly proves pristine targeting against the durable ledgers.
    # Restrict the existing exact reads by account/symbol or order identity; do
    # not skip terminal rows or change the execution/ownership proof.
    _PAPER_LEDGER_READ_INDEXES = (
        ("paper_limit_orders_account_symbol", "paper_limit_orders(trading_account_id, symbol)"),
        ("trading_commands_account_symbol", "trading_commands(trading_account_id, symbol)"),
        ("executions_account_symbol_time",
         "executions(trading_account_id, symbol, exchange_timestamp_ms)"),
        ("executions_account_order_proof",
         "executions(trading_account_id, order_id, symbol, quantity, exchange_timestamp_ms)"),
    )

    @staticmethod
    def _ensure_paper_ledger_read_indexes(connection: sqlite3.Connection) -> None:
        present = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name IN ('paper_limit_orders', 'trading_commands', 'executions')"
            )
        }
        missing = [
            (name, target)
            for name, target in SQLiteStore._PAPER_LEDGER_READ_INDEXES
            if name not in present
        ]
        if not missing:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name, target in missing:
                connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    # #608 Robot ENTRY origin and admission epoch. One row per PAPER LIMIT that
    # Robot created as an ENTRY, written in the same transaction as the LIMIT,
    # carrying the robot_runtime_state.version current at creation (the
    # admission epoch; versions only ever increase and are never reused). Created
    # idempotently on open with no version bump, like the read indexes above.
    # When the table is first created, active LIMITs that already carry Robot
    # evidence (Box ENTRY ownership, a Robot create-action prefix, or a reference
    # from a Robot candidate) are recorded as LEGACY with an unknown epoch, so
    # they can never fill without a fresh confirmation.
    _ROBOT_ENTRY_LEGACY_ACTION_PREFIXES = (
        "robot-retest-limit-", "robot-lshape-limit-", "robot-topup-limit-", "box-entry-",
    )

    @staticmethod
    def _ensure_robot_entry_orders(connection: sqlite3.Connection) -> None:
        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='robot_entry_orders'"
        ).fetchone()
        if present is not None:
            return  # steady state: no write transaction on open
        prefix_clause = " OR ".join(
            "a.client_action_id LIKE ?" for _ in SQLiteStore._ROBOT_ENTRY_LEGACY_ACTION_PREFIXES
        )
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS robot_entry_orders (
                    order_id TEXT PRIMARY KEY,
                    trading_account_id TEXT NOT NULL,
                    admission_version INTEGER,
                    origin TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    CHECK (origin IN ('ROBOT', 'LEGACY'))
                ) WITHOUT ROWID"""
            )
            connection.execute(
                f"""INSERT OR IGNORE INTO robot_entry_orders
                    SELECT o.order_id, o.trading_account_id, NULL, 'LEGACY', o.created_at_ms
                    FROM paper_limit_orders o
                    WHERE o.status IN ('open', 'partially_filled') AND (
                        EXISTS (SELECT 1 FROM box_order_ownership b
                                WHERE b.order_id = o.order_id AND b.role = 'ENTRY')
                        OR EXISTS (SELECT 1 FROM paper_limit_actions a
                                   WHERE a.order_id = o.order_id AND a.operation = 'create'
                                   AND ({prefix_clause}))
                        OR EXISTS (SELECT 1 FROM robot_candidates c
                                   WHERE c.trading_account_id = o.trading_account_id
                                   AND c.robot_state_json LIKE '%"' || o.order_id || '"%')
                    )""",
                tuple(f"{prefix}%" for prefix in SQLiteStore._ROBOT_ENTRY_LEGACY_ACTION_PREFIXES),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _initialize_or_validate_schema(connection: sqlite3.Connection) -> None:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 26:
            SQLiteStore._validate_required_tables(connection, version=26)
            SQLiteStore._migrate_v26_to_v27(connection)
            return
        if version == 25:
            SQLiteStore._validate_required_tables(connection, version=25)
            SQLiteStore._migrate_v25_to_v26(connection)
            return
        if version == 24:
            SQLiteStore._validate_required_tables(connection, version=24)
            SQLiteStore._migrate_v24_to_v25(connection)
            return
        if version == 23:
            SQLiteStore._validate_required_tables(connection, version=23)
            SQLiteStore._migrate_v23_to_v24(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 22:
            SQLiteStore._validate_required_tables(connection, version=22)
            SQLiteStore._migrate_v22_to_v23(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 21:
            SQLiteStore._validate_required_tables(connection, version=21)
            SQLiteStore._migrate_v21_to_v22(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 20:
            SQLiteStore._validate_required_tables(connection, version=20)
            SQLiteStore._migrate_v20_to_v21(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 19:
            SQLiteStore._validate_required_tables(connection, version=19)
            SQLiteStore._migrate_v19_to_v20(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 18:
            SQLiteStore._validate_required_tables(connection, version=18)
            SQLiteStore._migrate_v18_to_v19(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 17:
            SQLiteStore._validate_required_tables(connection, version=17)
            SQLiteStore._migrate_v17_to_v18(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 16:
            SQLiteStore._validate_required_tables(connection, version=16)
            SQLiteStore._migrate_v16_to_v17(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 15:
            SQLiteStore._validate_required_tables(connection, version=15)
            SQLiteStore._migrate_v15_to_v16(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 14:
            SQLiteStore._validate_required_tables(connection, version=14)
            SQLiteStore._migrate_v14_to_v15(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 13:
            SQLiteStore._validate_required_tables(connection, version=13)
            SQLiteStore._migrate_v13_to_v14(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 12:
            SQLiteStore._validate_required_tables(connection, version=12)
            SQLiteStore._migrate_v12_to_v13(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 11:
            SQLiteStore._validate_required_tables(connection, version=11)
            SQLiteStore._migrate_v11_to_v12(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 10:
            SQLiteStore._validate_required_tables(connection, version=10)
            SQLiteStore._migrate_v10_to_v11(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 9:
            SQLiteStore._validate_required_tables(connection, version=9)
            SQLiteStore._migrate_v9_to_v10(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 1:
            SQLiteStore._validate_required_tables(connection, version=1)
            SQLiteStore._migrate_v1_to_v2(connection)
            SQLiteStore._migrate_v2_to_v3(connection)
            SQLiteStore._migrate_v3_to_v4(connection)
            SQLiteStore._migrate_v4_to_v5(connection)
            SQLiteStore._migrate_v5_to_v6(connection)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 2:
            SQLiteStore._validate_required_tables(connection, version=2)
            SQLiteStore._migrate_v2_to_v3(connection)
            SQLiteStore._migrate_v3_to_v4(connection)
            SQLiteStore._migrate_v4_to_v5(connection)
            SQLiteStore._migrate_v5_to_v6(connection)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 3:
            SQLiteStore._validate_required_tables(connection, version=3)
            SQLiteStore._migrate_v3_to_v4(connection)
            SQLiteStore._migrate_v4_to_v5(connection)
            SQLiteStore._migrate_v5_to_v6(connection)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 4:
            SQLiteStore._validate_required_tables(connection, version=4)
            SQLiteStore._migrate_v4_to_v5(connection)
            SQLiteStore._migrate_v5_to_v6(connection)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 5:
            SQLiteStore._validate_required_tables(connection, version=5)
            SQLiteStore._migrate_v5_to_v6(connection)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 6:
            SQLiteStore._validate_required_tables(connection, version=6)
            SQLiteStore._migrate_v6_to_v7(connection)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 7:
            SQLiteStore._validate_required_tables(connection, version=7)
            SQLiteStore._migrate_v7_to_v8(connection)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version == 8:
            SQLiteStore._validate_required_tables(connection, version=8)
            SQLiteStore._migrate_v8_to_v9(connection)
            SQLiteStore._validate_required_tables(connection, version=SCHEMA_VERSION)
            return
        if version != 0:
            raise SchemaError(f"unsupported Terminal schema version: {version}")

        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if existing:
            raise SchemaError("unversioned database contains unknown tables")

        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_STATEMENTS:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v2_to_v3(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V3_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 3")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._validate_required_tables(connection, version=3)

    @staticmethod
    def _migrate_v3_to_v4(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V4_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 4")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v4_to_v5(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V5_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 5")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v5_to_v6(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V6_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 6")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v6_to_v7(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V7_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 7")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v7_to_v8(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V8_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 8")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_v8_to_v9(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V9_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 9")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v9_to_v10(connection)

    @staticmethod
    def _migrate_v9_to_v10(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V10_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 10")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v10_to_v11(connection)

    @staticmethod
    def _migrate_v10_to_v11(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V11_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 11")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v11_to_v12(connection)

    @staticmethod
    def _migrate_v11_to_v12(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V12_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 12")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v12_to_v13(connection)

    @staticmethod
    def _migrate_v12_to_v13(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V13_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 13")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v13_to_v14(connection)

    @staticmethod
    def _migrate_v13_to_v14(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V14_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 14")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v14_to_v15(connection)

    @staticmethod
    def _migrate_v14_to_v15(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V15_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 15")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v15_to_v16(connection)

    @staticmethod
    def _migrate_v15_to_v16(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V16_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 16")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v16_to_v17(connection)

    @staticmethod
    def _migrate_v16_to_v17(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V17_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 17")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v17_to_v18(connection)

    @staticmethod
    def _migrate_v17_to_v18(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V18_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 18")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v18_to_v19(connection)

    @staticmethod
    def _migrate_v18_to_v19(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V19_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 19")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v19_to_v20(connection)

    @staticmethod
    def _migrate_v19_to_v20(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V20_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 20")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v20_to_v21(connection)

    @staticmethod
    def _migrate_v20_to_v21(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V21_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 21")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v21_to_v22(connection)

    @staticmethod
    def _migrate_v21_to_v22(connection: sqlite3.Connection) -> None:
        # Rebuild the referenced parent without rewriting robot_trades' FK.
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA_V22_MIGRATION_STATEMENTS:
                connection.execute(statement)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise SchemaError("Box plan migration found a foreign key violation")
            connection.execute("PRAGMA user_version = 22")
            connection.execute("COMMIT")
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")
        SQLiteStore._migrate_v22_to_v23(connection)

    @staticmethod
    def _migrate_v22_to_v23(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V23_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 23")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v23_to_v24(connection)

    @staticmethod
    def _migrate_v23_to_v24(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V24_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 24")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

        SQLiteStore._migrate_v24_to_v25(connection)

    @staticmethod
    def _migrate_v24_to_v25(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V25_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 25")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v25_to_v26(connection)

    @staticmethod
    def _migrate_v25_to_v26(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V26_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 26")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        SQLiteStore._migrate_v26_to_v27(connection)

    @staticmethod
    def _migrate_v26_to_v27(connection: sqlite3.Connection) -> None:
        # Keep child protection obligations bound to the unchanged trade IDs,
        # as in the v22 parent-table migration. Only the canonical schema
        # migration may do this; never repair individual historical rows.
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Refuse unexpected schema extensions instead of dropping them.
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE tbl_name='robot_trades' "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            ).fetchone() is not None:
                raise SchemaError("Robot trade migration has unexpected schema objects")
            for statement in SCHEMA_V27_MIGRATION_STATEMENTS:
                connection.execute(statement)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise SchemaError("Robot trade migration found a foreign key violation")
            connection.execute("PRAGMA user_version = 27")
            connection.execute("COMMIT")
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")
        SQLiteStore._validate_required_tables(connection, version=27)

    @staticmethod
    def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA_V2_MIGRATION_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 2")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _validate_required_tables(connection: sqlite3.Connection, *, version: int) -> None:
        required = {
            "trading_commands",
            "command_state_history",
            "executions",
            "position_projections",
        }
        if version >= 2:
            required.add("reconciliation_checkpoints")
        if version >= 3:
            required.update({
                "cleanup_runs", "cleanup_items",
                "protection_intents", "protection_projections",
            })
        if version >= 4:
            required.add("paper_accounts")
        if version >= 5:
            required.update({"paper_limit_orders", "paper_limit_actions"})
        if version >= 8:
            required.add("paper_state_revisions")
        if version >= 10:
            required.add("paper_protection_actions")
        if version >= 11:
            required.add("live_market_actions")
        if version >= 12:
            required.update({"live_limit_acceptance_sessions", "live_limit_actions"})
        if version >= 14:
            required.add("live_limit_operations")
        if version >= 15:
            required.update({"robot_runtime_state", "robot_candidates", "robot_trades"})
        if version >= 17:
            required.add("paper_protection_obligations")
        if version >= 20:
            required.add("scanner_runtime_state")
        if version >= 23:
            required.update({"box_attempt_ownership", "box_order_ownership"})
        if version >= 24:
            required.update({"robot_autopilot_state", "robot_auto_decisions"})
        if version >= 26:
            required.update({"robot_reentry_campaigns", "robot_reentry_attempts"})
        actual = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if not required.issubset(actual):
            raise SchemaError("Terminal schema is incomplete")

    def close(self) -> None:
        self._assert_owner()
        self._connection.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def is_owned_by_current_thread(self) -> bool:
        return threading.get_ident() == self._owner_thread

    def _assert_owner(self) -> None:
        if not self.is_owned_by_current_thread():
            raise PersistenceError("SQLiteStore must be used by its owning writer thread")

    def _box_account_allowed(self, trading_account_id: TradingAccountId) -> bool:
        return (
            isinstance(trading_account_id, TradingAccountId)
            and (
                trading_account_id == TradingAccountId("paper")
            or (
                self._allow_simulation_box_accounts
                and trading_account_id.value.startswith("simulation:")
            )
            )
        )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._assert_owner()
        with protection_span("sqlite_begin"):
            self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            with protection_span("sqlite_rollback"):
                self._connection.execute("ROLLBACK")
            raise
        else:
            try:
                with protection_span("sqlite_commit"):
                    self._connection.execute("COMMIT")
            except Exception:
                if self._connection.in_transaction:
                    with protection_span("sqlite_rollback"):
                        self._connection.execute("ROLLBACK")
                raise

    def settings(self) -> StoreSettings:
        self._assert_owner()
        return StoreSettings(
            schema_version=int(self._connection.execute("PRAGMA user_version").fetchone()[0]),
            journal_mode=str(self._connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
            foreign_keys=bool(self._connection.execute("PRAGMA foreign_keys").fetchone()[0]),
            busy_timeout_ms=int(self._connection.execute("PRAGMA busy_timeout").fetchone()[0]),
            synchronous=int(self._connection.execute("PRAGMA synchronous").fetchone()[0]),
        )

    def schema_version(self) -> int:
        self._assert_owner()
        return int(self._connection.execute("PRAGMA user_version").fetchone()[0])

    def has_table(self, table_name: str) -> bool:
        self._assert_owner()
        if not isinstance(table_name, str) or not table_name.strip():
            raise ValueError("table_name must be non-empty")
        row = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name.strip(),),
        ).fetchone()
        return row is not None

    @property
    def normalized_path(self) -> str:
        """Stable absolute database path used in mutation provenance."""
        self._assert_owner()
        return str(self.path.resolve())

    @property
    def database_identity(self) -> str:
        """Non-secret digest identifying the normalized persistence path."""
        return hashlib.sha256(self.normalized_path.encode("utf-8")).hexdigest()

    def create_live_limit_acceptance_session(
        self, record: LiveLimitAcceptanceSessionRecord,
    ) -> LiveLimitAcceptanceSessionRecord:
        """Explicitly persist an operator-authorized session; never auto-arm one."""
        self._assert_owner()
        if record.state is not LiveLimitAcceptanceState.ARMED:
            raise ValueError("a new LIVE Limit acceptance session must be ARMED explicitly")
        if record.environment != "MAINNET" or record.capability != "LIVE_LIMIT_CREATE":
            raise ValueError("LIVE Limit acceptance requires MAINNET LIVE_LIMIT_CREATE scope")
        if record.max_create_count < 1:
            raise ValueError("max_create_count must be positive")
        _decimal_text(record.aggregate_notional_ceiling)
        _decimal_text(record.per_order_ceiling)
        _decimal_text(record.reserved_notional)
        if record.aggregate_notional_ceiling <= 0 or record.per_order_ceiling <= 0:
            raise ValueError("acceptance ceilings must be positive")
        if record.per_order_ceiling > record.aggregate_notional_ceiling:
            raise ValueError("per-order ceiling cannot exceed aggregate ceiling")
        if record.reserved_count != 0 or record.reserved_notional != 0:
            raise ValueError("a new acceptance session cannot begin with reservations")
        if record.opened_at_ms < 0 or record.expires_at_ms <= record.opened_at_ms:
            raise ValueError("acceptance session timestamps are invalid")
        if record.updated_at_ms < record.opened_at_ms:
            raise ValueError("acceptance session update timestamp is invalid")
        if record.authorized_session_generation < 1:
            raise ValueError("authorized session generation must be positive")
        if record.database_identity != self.database_identity:
            raise PersistenceError("acceptance session database identity mismatch")
        required = (
            record.acceptance_session_id, record.authorized_build_sha,
            record.operator_authorization_reference,
        )
        if any(not value.strip() for value in required):
            raise ValueError("acceptance session authorization fields must be non-empty")
        try:
            with self._transaction():
                self._connection.execute(
                    """UPDATE live_limit_acceptance_sessions
                       SET state='EXPIRED', updated_at_ms=?
                       WHERE state='ARMED' AND expires_at_ms<=?""",
                    (record.opened_at_ms, record.opened_at_ms),
                )
                conflict = self._connection.execute(
                    """SELECT 1 FROM live_limit_acceptance_sessions
                       WHERE trading_account_id=? AND environment=? AND symbol=?
                         AND capability=? AND state='ARMED' LIMIT 1""",
                    (record.trading_account_id.value, record.environment,
                     record.symbol.value, record.capability),
                ).fetchone()
                if conflict is not None:
                    raise PersistenceError("a conflicting LIVE Limit acceptance session is active")
                unresolved_action = self._connection.execute(
                    """SELECT 1 FROM live_limit_actions WHERE trading_account_id=?
                       AND environment=? AND symbol=? AND capability=?
                       AND (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                            OR reconciliation_state='REQUIRED') LIMIT 1""",
                    (record.trading_account_id.value, record.environment,
                     record.symbol.value, record.capability),
                ).fetchone()
                unresolved_operation = self._connection.execute(
                    """SELECT 1 FROM live_limit_operations WHERE trading_account_id=?
                       AND symbol=? AND (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                            OR reconciliation_state='REQUIRED') LIMIT 1""",
                    (record.trading_account_id.value, record.symbol.value),
                ).fetchone()
                if unresolved_action is not None or unresolved_operation is not None:
                    raise PersistenceError("unresolved LIVE Limit ownership blocks a new session")
                self._connection.execute(
                    """INSERT INTO live_limit_acceptance_sessions (
                        acceptance_session_id, trading_account_id, environment, symbol,
                        capability, state, max_create_count, aggregate_notional_ceiling,
                        per_order_ceiling, reserved_count, reserved_notional, opened_at_ms,
                        expires_at_ms, authorized_build_sha, database_identity,
                        operator_authorization_reference, authorized_session_generation,
                        updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '0', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record.acceptance_session_id, record.trading_account_id.value,
                        record.environment, record.symbol.value, record.capability,
                        record.state.value, record.max_create_count,
                        _decimal_text(record.aggregate_notional_ceiling),
                        _decimal_text(record.per_order_ceiling), record.opened_at_ms,
                        record.expires_at_ms, record.authorized_build_sha,
                        record.database_identity, record.operator_authorization_reference,
                        record.authorized_session_generation, record.updated_at_ms,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateIdentity("LIVE Limit acceptance session already exists") from exc
        loaded = self.get_live_limit_acceptance_session(
            record.acceptance_session_id, record.trading_account_id,
            record.environment, record.symbol, record.capability,
        )
        if loaded is None:
            raise PersistenceError("committed LIVE Limit acceptance session disappeared")
        return loaded

    def list_live_limit_acceptance_sessions(
        self, *, account_id: TradingAccountId | None = None,
        symbol: Symbol | None = None,
    ) -> tuple[LiveLimitAcceptanceSessionRecord, ...]:
        self._assert_owner()
        clauses = []
        parameters: list[object] = []
        if account_id is not None:
            clauses.append("trading_account_id=?")
            parameters.append(account_id.value)
        if symbol is not None:
            clauses.append("symbol=?")
            parameters.append(symbol.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            f"SELECT * FROM live_limit_acceptance_sessions{where} ORDER BY opened_at_ms DESC",
            tuple(parameters),
        ).fetchall()
        return tuple(_live_limit_session_from_row(row) for row in rows)

    def expire_live_limit_acceptance_sessions(self, *, occurred_at_ms: int) -> int:
        self._assert_owner()
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE live_limit_acceptance_sessions
                   SET state='EXPIRED', updated_at_ms=?
                   WHERE state='ARMED' AND expires_at_ms<=?""",
                (occurred_at_ms, occurred_at_ms),
            )
        return cursor.rowcount

    def revoke_live_limit_acceptance_session(
        self, *, acceptance_session_id: str, account_id: TradingAccountId,
        environment: str, symbol: Symbol, capability: str, occurred_at_ms: int,
    ) -> LiveLimitAcceptanceSessionRecord:
        self._assert_owner()
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE live_limit_acceptance_sessions
                   SET state='REVOKED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND environment=? AND symbol=? AND capability=? AND state='ARMED'""",
                (occurred_at_ms, acceptance_session_id, account_id.value,
                 environment, symbol.value, capability),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("only an ARMED acceptance session can be revoked")
        current = self.get_live_limit_acceptance_session(
            acceptance_session_id, account_id, environment, symbol, capability,
        )
        if current is None:
            raise PersistenceError("revoked acceptance session disappeared")
        return current

    def get_live_limit_acceptance_session(
        self, acceptance_session_id: str, account_id: TradingAccountId,
        environment: str, symbol: Symbol, capability: str,
    ) -> LiveLimitAcceptanceSessionRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM live_limit_acceptance_sessions
               WHERE acceptance_session_id=? AND trading_account_id=? AND environment=?
                 AND symbol=? AND capability=?""",
            (acceptance_session_id, account_id.value, environment, symbol.value, capability),
        ).fetchone()
        return _live_limit_session_from_row(row) if row is not None else None

    def select_live_limit_acceptance_session(
        self, *, account_id: TradingAccountId, environment: str, symbol: Symbol,
        capability: str, session_generation: int, client_action_id: str,
        occurred_at_ms: int,
    ) -> LiveLimitAcceptanceSessionRecord:
        """Resolve replay ownership first, otherwise require one eligible ARMED session."""
        self._assert_owner()
        self.expire_live_limit_acceptance_sessions(occurred_at_ms=occurred_at_ms)
        action_rows = self._connection.execute(
            """SELECT acceptance_session_id FROM live_limit_actions
               WHERE trading_account_id=? AND session_generation=? AND client_action_id=?
               ORDER BY created_at_ms DESC""",
            (account_id.value, session_generation, client_action_id),
        ).fetchall()
        if len(action_rows) > 1:
            raise PersistenceError("LIVE Limit client action identity is ambiguous across sessions")
        if action_rows:
            session_id = action_rows[0]["acceptance_session_id"]
            session = self.get_live_limit_acceptance_session(
                session_id, account_id, environment, symbol, capability,
            )
            if session is None:
                raise PersistenceError("LIVE Limit replay session scope is unavailable")
            return session
        rows = self._connection.execute(
            """SELECT * FROM live_limit_acceptance_sessions
               WHERE trading_account_id=? AND environment=? AND symbol=? AND capability=?
                 AND authorized_session_generation=? AND state='ARMED'
                 AND opened_at_ms<=? AND expires_at_ms>?
               ORDER BY opened_at_ms DESC""",
            (account_id.value, environment, symbol.value, capability,
             session_generation, occurred_at_ms, occurred_at_ms),
        ).fetchall()
        if len(rows) != 1:
            raise PersistenceError("exactly one eligible LIVE Limit acceptance session is required")
        return _live_limit_session_from_row(rows[0])

    def admit_live_limit_create(
        self, *, acceptance_session_id: str, environment: str, capability: str,
        session_generation: int, client_action_id: str, request_fingerprint: str,
        record: CommandRecord, reserved_notional: Decimal,
        runtime: LiveLimitRuntimeAttribution, occurred_at_ms: int,
    ) -> LiveLimitAdmissionResult:
        """Atomically own identity, budget and single-flight before dispatch is possible."""
        self._assert_owner()
        self._validate_live_limit_admission_inputs(
            environment=environment, capability=capability,
            session_generation=session_generation, client_action_id=client_action_id,
            request_fingerprint=request_fingerprint, record=record,
            reserved_notional=reserved_notional, runtime=runtime,
            occurred_at_ms=occurred_at_ms,
        )
        try:
            with self._transaction():
                existing_row = self._connection.execute(
                    """SELECT * FROM live_limit_actions WHERE acceptance_session_id=?
                       AND trading_account_id=? AND session_generation=?
                       AND client_action_id=?""",
                    (acceptance_session_id, record.trading_account_id.value,
                     session_generation, client_action_id),
                ).fetchone()
                if existing_row is not None:
                    existing = _live_limit_action_from_row(existing_row)
                    if existing.request_fingerprint != request_fingerprint:
                        raise DuplicateIdentity(
                            "client_action_id was reused with different LIVE Limit intent"
                        )
                    return LiveLimitAdmissionResult(existing, False)

                session_row = self._connection.execute(
                    """SELECT * FROM live_limit_acceptance_sessions
                       WHERE acceptance_session_id=? AND trading_account_id=?
                         AND environment=? AND symbol=? AND capability=?""",
                    (acceptance_session_id, record.trading_account_id.value,
                     environment, record.symbol.value, capability),
                ).fetchone()
                if session_row is None:
                    raise PersistenceError("LIVE Limit acceptance scope is unavailable or mismatched")
                session = _live_limit_session_from_row(session_row)
                if session.state is not LiveLimitAcceptanceState.ARMED:
                    raise PersistenceError("LIVE Limit acceptance session is not ARMED")
                if occurred_at_ms < session.opened_at_ms or occurred_at_ms >= session.expires_at_ms:
                    raise PersistenceError("LIVE Limit acceptance session is outside its time window")
                if runtime.build_sha != session.authorized_build_sha:
                    raise PersistenceError("LIVE Limit acceptance build mismatch")
                if runtime.database_identity != session.database_identity:
                    raise PersistenceError("LIVE Limit acceptance database mismatch")
                if session_generation != session.authorized_session_generation:
                    raise PersistenceError("LIVE Limit acceptance account session mismatch")
                unresolved = self._connection.execute(
                    """SELECT 1 FROM live_limit_actions
                       WHERE acceptance_session_id=? AND trading_account_id=?
                         AND environment=? AND symbol=? AND capability=?
                         AND (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                              OR reconciliation_state='REQUIRED') LIMIT 1""",
                    (acceptance_session_id, record.trading_account_id.value,
                     environment, record.symbol.value, capability),
                ).fetchone()
                if unresolved is not None:
                    raise PersistenceError("LIVE Limit acceptance session has an unresolved owner")
                if reserved_notional > session.per_order_ceiling:
                    raise PersistenceError("LIVE Limit per-order ceiling exceeded")
                new_count = session.reserved_count + 1
                new_notional = session.reserved_notional + reserved_notional
                if new_count > session.max_create_count:
                    raise PersistenceError("LIVE Limit acceptance create count exhausted")
                if new_notional > session.aggregate_notional_ceiling:
                    raise PersistenceError("LIVE Limit aggregate notional ceiling exceeded")

                self._insert_command(record, "durable LIVE Limit acceptance ownership")
                self._connection.execute(
                    """INSERT INTO live_limit_actions (
                        acceptance_session_id, trading_account_id, environment, capability,
                        session_generation, symbol, operation, client_action_id,
                        request_fingerprint, command_id, order_link_id, exchange_order_id,
                        dispatch_state, reconciliation_state, reserved_count,
                        reserved_notional, build_sha, process_instance_id,
                        process_started_at_ms, process_id, database_path, database_identity,
                        schema_version, host_identity, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, 'CREATE', ?, ?, ?, ?, NULL,
                              'OWNED', 'NOT_REQUIRED', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        acceptance_session_id, record.trading_account_id.value,
                        environment, capability, session_generation, record.symbol.value,
                        client_action_id, request_fingerprint, record.command_id.value,
                        record.order_link_id, _decimal_text(reserved_notional),
                        runtime.build_sha, runtime.process_instance_id,
                        runtime.process_started_at_ms, runtime.process_id,
                        runtime.database_path, runtime.database_identity,
                        runtime.schema_version, runtime.host_identity,
                        record.created_at_ms, record.updated_at_ms,
                    ),
                )
                next_state = (
                    LiveLimitAcceptanceState.EXHAUSTED.value
                    if new_count >= session.max_create_count else session.state.value
                )
                cursor = self._connection.execute(
                    """UPDATE live_limit_acceptance_sessions
                       SET reserved_count=?, reserved_notional=?, state=?, updated_at_ms=?
                       WHERE acceptance_session_id=? AND trading_account_id=?
                         AND environment=? AND symbol=? AND capability=?
                         AND state='ARMED' AND reserved_count=? AND reserved_notional=?""",
                    (new_count, _decimal_text(new_notional), next_state, occurred_at_ms,
                     acceptance_session_id, record.trading_account_id.value,
                     environment, record.symbol.value, capability,
                     session.reserved_count, _decimal_text(session.reserved_notional)),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentUpdate("LIVE Limit acceptance reservation changed concurrently")
        except sqlite3.IntegrityError as exc:
            raise DuplicateIdentity("LIVE Limit durable identity conflict") from exc
        action = self.get_live_limit_action(
            acceptance_session_id, record.trading_account_id,
            session_generation, client_action_id,
        )
        if action is None:
            raise PersistenceError("committed LIVE Limit action disappeared")
        return LiveLimitAdmissionResult(action, True)

    def _validate_live_limit_admission_inputs(
        self, *, environment: str, capability: str, session_generation: int,
        client_action_id: str, request_fingerprint: str, record: CommandRecord,
        reserved_notional: Decimal, runtime: LiveLimitRuntimeAttribution,
        occurred_at_ms: int,
    ) -> None:
        if environment != "MAINNET" or capability != "LIVE_LIMIT_CREATE":
            raise PersistenceError("LIVE Limit admission scope mismatch")
        if session_generation < 1 or record.current_state is not CommandState.ADMITTED:
            raise PersistenceError("LIVE Limit command/session state is not admissible")
        try:
            _decimal_text(reserved_notional)
        except (TypeError, ValueError):
            raise PersistenceError("LIVE Limit reserved notional is invalid") from None
        if record.command_kind != "create_limit" or reserved_notional <= 0:
            raise PersistenceError("LIVE Limit create request is invalid")
        if record.requested_notional.value != reserved_notional:
            raise PersistenceError("LIVE Limit reserved notional does not match command")
        if occurred_at_ms != record.updated_at_ms:
            raise PersistenceError("LIVE Limit admission timestamp mismatch")
        if any(not value.strip() for value in (
            client_action_id, request_fingerprint, runtime.build_sha,
            runtime.process_instance_id, runtime.host_identity,
        )):
            raise PersistenceError("LIVE Limit identity/provenance is incomplete")
        if runtime.process_started_at_ms < 0 or runtime.process_id <= 0:
            raise PersistenceError("LIVE Limit process provenance is invalid")
        if runtime.process_started_at_ms > occurred_at_ms:
            raise PersistenceError("LIVE Limit process start is after admission")
        if runtime.schema_version != SCHEMA_VERSION:
            raise PersistenceError("LIVE Limit schema version mismatch")
        if runtime.database_path != self.normalized_path:
            raise PersistenceError("LIVE Limit database path mismatch")
        if runtime.database_identity != self.database_identity:
            raise PersistenceError("LIVE Limit database identity mismatch")

    def _insert_command(self, record: CommandRecord, reason: str) -> None:
        self._connection.execute(
            """INSERT INTO trading_commands (
                command_id, order_link_id, trading_account_id, category, symbol,
                position_idx, command_kind, side, requested_notional,
                normalized_price, normalized_quantity, origin, controller,
                current_state, version, exchange_order_id, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record.command_id.value, record.order_link_id,
             record.trading_account_id.value, record.category.value,
             record.symbol.value, record.position_idx, record.command_kind,
             record.side.value, _decimal_text(record.requested_notional.value),
             _optional_decimal(record.normalized_price),
             _optional_decimal(record.normalized_quantity), record.origin.value,
             record.controller.value, record.current_state.value, record.version,
             None, record.created_at_ms, record.updated_at_ms),
        )
        self._connection.execute(
            """INSERT INTO command_state_history
               (command_id, previous_state, next_state, reason, occurred_at_ms)
               VALUES (?, NULL, ?, ?, ?)""",
            (record.command_id.value, record.current_state.value, reason, record.updated_at_ms),
        )

    def get_live_limit_action(
        self, acceptance_session_id: str, account_id: TradingAccountId,
        session_generation: int, client_action_id: str,
    ) -> LiveLimitActionRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM live_limit_actions WHERE acceptance_session_id=?
               AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
            (acceptance_session_id, account_id.value, session_generation, client_action_id),
        ).fetchone()
        return _live_limit_action_from_row(row) if row is not None else None

    def load_unresolved_live_limit_actions(
        self, account_id: TradingAccountId | None = None,
    ) -> tuple[LiveLimitActionRecord, ...]:
        """Load actions that must remain locked or require authoritative REST evidence."""
        self._assert_owner()
        clause = ""
        parameters: list[object] = []
        if account_id is not None:
            clause = " AND trading_account_id=?"
            parameters.append(account_id.value)
        rows = self._connection.execute(
            f"""SELECT * FROM live_limit_actions
                WHERE (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                       OR reconciliation_state='REQUIRED'){clause}
                ORDER BY created_at_ms, acceptance_session_id, client_action_id""",
            parameters,
        ).fetchall()
        return tuple(_live_limit_action_from_row(row) for row in rows)

    def record_live_limit_outcome(
        self, action: LiveLimitActionRecord, *, disposition: str,
        exchange_order_id: OrderId | None, reason: str, occurred_at_ms: int,
        outcome_code: int | None = None,
    ) -> LiveLimitActionRecord:
        """Atomically persist the sole adapter attempt outcome and command state."""
        self._assert_owner()
        if disposition not in {"acknowledged", "rejected", "unknown"}:
            raise ValueError("unsupported LIVE Limit outcome disposition")
        if not reason.strip():
            raise ValueError("LIVE Limit outcome reason must be non-empty")
        dispatch_state = {
            "acknowledged": "ACKNOWLEDGED",
            "rejected": "ACKNOWLEDGED",
            "unknown": "UNKNOWN",
        }[disposition]
        reconciliation_state = "RESOLVED" if disposition == "rejected" else "REQUIRED"
        command_state = {
            "acknowledged": CommandState.ACKNOWLEDGED,
            "rejected": CommandState.REJECTED,
            "unknown": CommandState.UNKNOWN,
        }[disposition]
        with self._transaction():
            persisted_row = self._connection.execute(
                """SELECT * FROM live_limit_actions WHERE acceptance_session_id=?
                   AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
                (action.acceptance_session_id, action.trading_account_id.value,
                 action.session_generation, action.client_action_id),
            ).fetchone()
            if persisted_row is None or _live_limit_action_from_row(persisted_row) != action:
                raise PersistenceError("LIVE Limit outcome identity no longer matches")
            command = self.get_command(action.command_id)
            if command is None or command.current_state is not CommandState.SUBMITTING:
                raise PersistenceError("LIVE Limit outcome command is not SUBMITTING")
            cursor = self._connection.execute(
                """UPDATE live_limit_actions SET dispatch_state=?, reconciliation_state=?,
                   exchange_order_id=?, outcome_disposition=?, outcome_reason=?,
                   outcome_at_ms=?, outcome_code=?, updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?
                     AND dispatch_state='DISPATCHING'""",
                (dispatch_state, reconciliation_state,
                 exchange_order_id.value if exchange_order_id else None,
                 disposition, reason, occurred_at_ms, outcome_code, occurred_at_ms,
                 action.acceptance_session_id, action.trading_account_id.value,
                 action.session_generation, action.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit action has no pending dispatch outcome")
            command_cursor = self._connection.execute(
                """UPDATE trading_commands SET current_state=?, version=version+1,
                   exchange_order_id=?, updated_at_ms=?
                   WHERE command_id=? AND current_state=? AND version=?""",
                (command_state.value,
                 exchange_order_id.value if exchange_order_id else None,
                 occurred_at_ms, command.command_id.value,
                 CommandState.SUBMITTING.value, command.version),
            )
            if command_cursor.rowcount != 1:
                raise ConcurrentUpdate("LIVE Limit command changed during outcome persistence")
            self._connection.execute(
                """INSERT INTO command_state_history
                   (command_id, previous_state, next_state, reason, occurred_at_ms)
                   VALUES (?, ?, ?, ?, ?)""",
                (command.command_id.value, CommandState.SUBMITTING.value,
                 command_state.value, reason, occurred_at_ms),
            )
        current = self.get_live_limit_action(
            action.acceptance_session_id, action.trading_account_id,
            action.session_generation, action.client_action_id,
        )
        if current is None:
            raise PersistenceError("persisted LIVE Limit outcome disappeared")
        return current

    def complete_live_limit_reconciliation(
        self, action: LiveLimitActionRecord, *, exchange_order_id: OrderId,
        occurred_at_ms: int,
    ) -> LiveLimitActionRecord:
        """Mark exchange-correlated evidence resolved without changing reservation."""
        self._assert_owner()
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE live_limit_actions SET dispatch_state='ACKNOWLEDGED',
                   reconciliation_state='RESOLVED', exchange_order_id=?, updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?
                     AND dispatch_state IN ('DISPATCHING','ACKNOWLEDGED','UNKNOWN')""",
                (exchange_order_id.value, occurred_at_ms, action.acceptance_session_id,
                 action.trading_account_id.value, action.session_generation,
                 action.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit reconciliation identity/state mismatch")
        current = self.get_live_limit_action(
            action.acceptance_session_id, action.trading_account_id,
            action.session_generation, action.client_action_id,
        )
        if current is None:
            raise PersistenceError("reconciled LIVE Limit action disappeared")
        return current

    def begin_live_limit_dispatch(
        self, action: LiveLimitActionRecord, *, runtime: LiveLimitRuntimeAttribution,
        occurred_at_ms: int,
    ) -> CommandRecord:
        """Persist the irreversible boundary; caller may dispatch only after this returns."""
        self._assert_owner()
        with self._transaction():
            persisted_row = self._connection.execute(
                """SELECT * FROM live_limit_actions WHERE acceptance_session_id=?
                   AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
                (action.acceptance_session_id, action.trading_account_id.value,
                 action.session_generation, action.client_action_id),
            ).fetchone()
            if persisted_row is None:
                raise PersistenceError("LIVE Limit action ownership is unavailable")
            persisted = _live_limit_action_from_row(persisted_row)
            if persisted != action or runtime != persisted.runtime:
                raise PersistenceError("LIVE Limit dispatch identity/runtime attribution mismatch")
            cursor = self._connection.execute(
                """UPDATE live_limit_actions
                   SET dispatch_state='DISPATCHING', reconciliation_state='REQUIRED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=? AND dispatch_state='OWNED'""",
                (occurred_at_ms, action.acceptance_session_id,
                 action.trading_account_id.value, action.session_generation,
                 action.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit action is not dispatchable")
            command = self.get_command(action.command_id)
            if command is None or command.current_state is not CommandState.ADMITTED:
                raise PersistenceError("LIVE Limit command is not dispatchable")
            command_cursor = self._connection.execute(
                """UPDATE trading_commands SET current_state=?, version=version+1, updated_at_ms=?
                   WHERE command_id=? AND current_state=? AND version=?""",
                (CommandState.SUBMITTING.value, occurred_at_ms, action.command_id.value,
                 CommandState.ADMITTED.value, command.version),
            )
            if command_cursor.rowcount != 1:
                raise ConcurrentUpdate("LIVE Limit command changed before dispatch")
            self._connection.execute(
                """INSERT INTO command_state_history
                   (command_id, previous_state, next_state, reason, occurred_at_ms)
                   VALUES (?, ?, ?, ?, ?)""",
                (action.command_id.value, CommandState.ADMITTED.value,
                 CommandState.SUBMITTING.value,
                 "LIVE Limit adapter dispatch durably started", occurred_at_ms),
            )
        command = self.get_command(action.command_id)
        if command is None:
            raise PersistenceError("LIVE Limit dispatch command disappeared")
        return command

    def mark_live_limit_unknown(
        self, action: LiveLimitActionRecord, *, occurred_at_ms: int,
    ) -> None:
        self._assert_owner()
        with self._transaction():
            command = self.get_command(action.command_id)
            allowed_command_states = {CommandState.SUBMITTING, CommandState.ACKNOWLEDGED}
            if command is None or command.current_state not in allowed_command_states:
                raise PersistenceError("LIVE Limit command cannot enter UNKNOWN")
            cursor = self._connection.execute(
                """UPDATE live_limit_actions SET dispatch_state='UNKNOWN',
                   reconciliation_state='REQUIRED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?
                     AND dispatch_state IN ('DISPATCHING','ACKNOWLEDGED')""",
                (occurred_at_ms, action.acceptance_session_id,
                 action.trading_account_id.value, action.session_generation,
                 action.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit action cannot enter UNKNOWN")
            command_cursor = self._connection.execute(
                """UPDATE trading_commands SET current_state=?, version=version+1,
                   updated_at_ms=? WHERE command_id=? AND current_state=? AND version=?""",
                (CommandState.UNKNOWN.value, occurred_at_ms, command.command_id.value,
                 command.current_state.value, command.version),
            )
            if command_cursor.rowcount != 1:
                raise ConcurrentUpdate("LIVE Limit command changed before UNKNOWN")
            self._connection.execute(
                """INSERT INTO command_state_history
                   (command_id, previous_state, next_state, reason, occurred_at_ms)
                   VALUES (?, ?, ?, ?, ?)""",
                (command.command_id.value, command.current_state.value,
                 CommandState.UNKNOWN.value,
                 "LIVE Limit outcome remains unknown after reconciliation",
                 occurred_at_ms),
            )

    def mark_live_limit_reconciled(
        self, action: LiveLimitActionRecord, *, exchange_order_id: OrderId,
        occurred_at_ms: int,
    ) -> None:
        """Record authoritative reconciliation without releasing acceptance budget."""
        self._assert_owner()
        with self._transaction():
            command = self.get_command(action.command_id)
            if command is None or command.current_state is not CommandState.SUBMITTING:
                raise PersistenceError("LIVE Limit command cannot be acknowledged")
            cursor = self._connection.execute(
                """UPDATE live_limit_actions SET dispatch_state='ACKNOWLEDGED',
                   reconciliation_state='RESOLVED', exchange_order_id=?, updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?
                     AND dispatch_state IN ('DISPATCHING','UNKNOWN')""",
                (exchange_order_id.value, occurred_at_ms, action.acceptance_session_id,
                 action.trading_account_id.value, action.session_generation,
                 action.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit action cannot be reconciled")
            command_cursor = self._connection.execute(
                """UPDATE trading_commands SET current_state=?, version=version+1,
                   exchange_order_id=?, updated_at_ms=?
                   WHERE command_id=? AND current_state=? AND version=?""",
                (CommandState.ACKNOWLEDGED.value, exchange_order_id.value,
                 occurred_at_ms, action.command_id.value,
                 CommandState.SUBMITTING.value, command.version),
            )
            if command_cursor.rowcount != 1:
                raise ConcurrentUpdate("LIVE Limit command changed during reconciliation")
            self._connection.execute(
                """INSERT INTO command_state_history
                   (command_id, previous_state, next_state, reason, occurred_at_ms)
                   VALUES (?, ?, ?, ?, ?)""",
                (action.command_id.value, CommandState.SUBMITTING.value,
                 CommandState.ACKNOWLEDGED.value,
                 "LIVE Limit order found by authoritative reconciliation",
                 occurred_at_ms),
            )

    def release_live_limit_pre_dispatch_failure(
        self, action: LiveLimitActionRecord, *, occurred_at_ms: int,
    ) -> None:
        """Release only when durable OWNED proves adapter dispatch never began."""
        self._assert_owner()
        with self._transaction():
            current = self._connection.execute(
                """SELECT dispatch_state, reserved_count, reserved_notional
                   FROM live_limit_actions WHERE acceptance_session_id=?
                     AND trading_account_id=? AND session_generation=?
                     AND client_action_id=?""",
                (action.acceptance_session_id, action.trading_account_id.value,
                 action.session_generation, action.client_action_id),
            ).fetchone()
            if current is None or current["dispatch_state"] != "OWNED":
                raise PersistenceError("reservation cannot be released after dispatch began")
            self._connection.execute(
                """UPDATE live_limit_actions SET dispatch_state='PRE_DISPATCH_FAILED',
                   reconciliation_state='RESOLVED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?""",
                (occurred_at_ms, action.acceptance_session_id,
                 action.trading_account_id.value, action.session_generation,
                 action.client_action_id),
            )
            session_row = self._connection.execute(
                """SELECT reserved_count, reserved_notional
                   FROM live_limit_acceptance_sessions
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND environment=? AND symbol=? AND capability=?""",
                (action.acceptance_session_id, action.trading_account_id.value,
                 action.environment, action.symbol.value, action.capability),
            ).fetchone()
            if session_row is None:
                raise PersistenceError("LIVE Limit acceptance session disappeared")
            next_count = int(session_row["reserved_count"]) - int(current["reserved_count"])
            next_notional = (
                _load_decimal(session_row["reserved_notional"])
                - _load_decimal(current["reserved_notional"])
            )
            cursor = self._connection.execute(
                """UPDATE live_limit_acceptance_sessions SET state='ARMED',
                   reserved_count=?, reserved_notional=?, updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND environment=? AND symbol=? AND capability=?
                     AND reserved_count>=?""",
                (next_count, _decimal_text(next_notional), occurred_at_ms,
                 action.acceptance_session_id,
                 action.trading_account_id.value, action.environment,
                 action.symbol.value, action.capability, int(current["reserved_count"])),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit reservation release failed")

    def find_owned_live_limit_action(
        self, *, account_id: TradingAccountId, session_generation: int,
        symbol: Symbol, order_id: OrderId | None, order_link_id: str | None,
    ) -> LiveLimitActionRecord:
        """Resolve exactly one exchange-confirmed parent action for risk operations."""
        self._assert_owner()
        if (order_id is None) == (order_link_id is None):
            raise ValueError("exactly one parent order identity is required")
        clause = "exchange_order_id=?" if order_id else "order_link_id=?"
        identity = order_id.value if order_id else order_link_id
        rows = self._connection.execute(
            f"""SELECT * FROM live_limit_actions WHERE trading_account_id=?
                AND session_generation=? AND symbol=? AND {clause}""",
            (account_id.value, session_generation, symbol.value, identity),
        ).fetchall()
        if len(rows) != 1:
            raise PersistenceError("target order is not uniquely owned by a LIVE Limit action")
        action = _live_limit_action_from_row(rows[0])
        if (
            action.exchange_order_id is None
            or action.dispatch_state != "ACKNOWLEDGED"
            or action.reconciliation_state != "RESOLVED"
        ):
            raise PersistenceError("target LIVE Limit ownership is not exchange-confirmed")
        return action

    def admit_live_limit_operation(
        self, *, parent: LiveLimitActionRecord, record: CommandRecord,
        operation: str, client_action_id: str, request_fingerprint: str,
        requested_price: Decimal | None, requested_quantity: Decimal | None,
        conservative_notional: Decimal | None,
        runtime: LiveLimitRuntimeAttribution, occurred_at_ms: int,
    ) -> LiveLimitOperationAdmissionResult:
        """Atomically own one amend/cancel identity before any adapter call."""
        self._assert_owner()
        if operation not in {"AMEND", "CANCEL"}:
            raise ValueError("unsupported LIVE Limit operation")
        if record.current_state is not CommandState.ADMITTED:
            raise PersistenceError("LIVE Limit operation command is not ADMITTED")
        if record.trading_account_id != parent.trading_account_id or record.symbol != parent.symbol:
            raise PersistenceError("LIVE Limit operation parent scope mismatch")
        if record.command_kind != operation.lower():
            raise PersistenceError("LIVE Limit operation command kind mismatch")
        if runtime.database_path != self.normalized_path or runtime.database_identity != self.database_identity:
            raise PersistenceError("LIVE Limit operation database provenance mismatch")
        if runtime.schema_version != SCHEMA_VERSION or runtime.process_started_at_ms > occurred_at_ms:
            raise PersistenceError("LIVE Limit operation runtime provenance mismatch")
        values = (client_action_id, request_fingerprint, runtime.build_sha,
                  runtime.process_instance_id, runtime.host_identity)
        if any(not value.strip() for value in values):
            raise PersistenceError("LIVE Limit operation identity/provenance is incomplete")
        if operation == "AMEND":
            if requested_price is None or requested_quantity is not None:
                raise PersistenceError("acceptance amend must be price-only")
            if conservative_notional is None:
                raise PersistenceError("acceptance amend notional is unavailable")
            _decimal_text(requested_price)
            _decimal_text(conservative_notional)
            if conservative_notional > parent.reserved_notional:
                raise PersistenceError("acceptance amend would increase reserved exposure")
        elif any(value is not None for value in (
            requested_price, requested_quantity, conservative_notional,
        )):
            raise PersistenceError("acceptance cancel cannot change price, quantity or exposure")
        try:
            with self._transaction():
                existing_row = self._connection.execute(
                    """SELECT * FROM live_limit_operations WHERE acceptance_session_id=?
                       AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
                    (parent.acceptance_session_id, parent.trading_account_id.value,
                     parent.session_generation, client_action_id),
                ).fetchone()
                if existing_row is not None:
                    existing = _live_limit_operation_from_row(existing_row)
                    if existing.request_fingerprint != request_fingerprint:
                        raise DuplicateIdentity(
                            "LIVE Limit operation identity was reused with different intent"
                        )
                    return LiveLimitOperationAdmissionResult(existing, False)
                parent_row = self._connection.execute(
                    """SELECT * FROM live_limit_actions WHERE acceptance_session_id=?
                       AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
                    (parent.acceptance_session_id, parent.trading_account_id.value,
                     parent.session_generation, parent.client_action_id),
                ).fetchone()
                if parent_row is None or _live_limit_action_from_row(parent_row) != parent:
                    raise PersistenceError("LIVE Limit parent ownership changed")
                session = self.get_live_limit_acceptance_session(
                    parent.acceptance_session_id, parent.trading_account_id,
                    parent.environment, parent.symbol, parent.capability,
                )
                if session is None:
                    raise PersistenceError("LIVE Limit acceptance session is unavailable")
                if (
                    session.authorized_build_sha != runtime.build_sha
                    or session.database_identity != runtime.database_identity
                    or session.authorized_session_generation != parent.session_generation
                ):
                    raise PersistenceError("LIVE Limit operation authorization mismatch")
                unresolved = self._connection.execute(
                    """SELECT 1 FROM live_limit_operations WHERE acceptance_session_id=?
                       AND trading_account_id=? AND parent_client_action_id=?
                       AND (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                            OR reconciliation_state='REQUIRED') LIMIT 1""",
                    (parent.acceptance_session_id, parent.trading_account_id.value,
                     parent.client_action_id),
                ).fetchone()
                if unresolved is not None:
                    raise PersistenceError("owned LIVE Limit order has an unresolved operation")
                self._insert_command(record, "durable LIVE Limit operation ownership")
                self._connection.execute(
                    """INSERT INTO live_limit_operations (
                        acceptance_session_id, trading_account_id, session_generation,
                        symbol, client_action_id, command_id, operation,
                        parent_client_action_id, parent_order_link_id,
                        parent_exchange_order_id, request_fingerprint, requested_price,
                        requested_quantity, conservative_notional, dispatch_state,
                        reconciliation_state, build_sha, process_instance_id,
                        process_started_at_ms, process_id, database_path, database_identity,
                        schema_version, host_identity, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OWNED',
                              'NOT_REQUIRED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (parent.acceptance_session_id, parent.trading_account_id.value,
                     parent.session_generation, parent.symbol.value, client_action_id,
                     record.command_id.value, operation, parent.client_action_id,
                     parent.order_link_id, parent.exchange_order_id.value,
                     request_fingerprint, _optional_decimal_value(requested_price),
                     _optional_decimal_value(requested_quantity),
                     _optional_decimal_value(conservative_notional), runtime.build_sha,
                     runtime.process_instance_id, runtime.process_started_at_ms,
                     runtime.process_id, runtime.database_path, runtime.database_identity,
                     runtime.schema_version, runtime.host_identity,
                     occurred_at_ms, occurred_at_ms),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateIdentity("LIVE Limit operation durable identity conflict") from exc
        current = self.get_live_limit_operation(
            parent.acceptance_session_id, parent.trading_account_id,
            parent.session_generation, client_action_id,
        )
        if current is None:
            raise PersistenceError("committed LIVE Limit operation disappeared")
        return LiveLimitOperationAdmissionResult(current, True)

    def get_live_limit_operation(
        self, acceptance_session_id: str, account_id: TradingAccountId,
        session_generation: int, client_action_id: str,
    ) -> LiveLimitOperationRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM live_limit_operations WHERE acceptance_session_id=?
               AND trading_account_id=? AND session_generation=? AND client_action_id=?""",
            (acceptance_session_id, account_id.value, session_generation, client_action_id),
        ).fetchone()
        return _live_limit_operation_from_row(row) if row is not None else None

    def find_live_limit_operation_by_identity(
        self, account_id: TradingAccountId, session_generation: int,
        client_action_id: str,
    ) -> LiveLimitOperationRecord | None:
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM live_limit_operations WHERE trading_account_id=?
               AND session_generation=? AND client_action_id=?""",
            (account_id.value, session_generation, client_action_id),
        ).fetchall()
        if len(rows) > 1:
            raise PersistenceError("LIVE Limit operation identity is ambiguous")
        return _live_limit_operation_from_row(rows[0]) if rows else None

    def load_unresolved_live_limit_operations(
        self, account_id: TradingAccountId | None = None,
    ) -> tuple[LiveLimitOperationRecord, ...]:
        self._assert_owner()
        clause = "" if account_id is None else " AND trading_account_id=?"
        parameters = () if account_id is None else (account_id.value,)
        rows = self._connection.execute(
            f"""SELECT * FROM live_limit_operations
                WHERE (dispatch_state IN ('OWNED','DISPATCHING','UNKNOWN')
                       OR reconciliation_state='REQUIRED'){clause}
                ORDER BY created_at_ms, client_action_id""",
            parameters,
        ).fetchall()
        return tuple(_live_limit_operation_from_row(row) for row in rows)

    def begin_live_limit_operation_dispatch(
        self, operation: LiveLimitOperationRecord, *,
        runtime: LiveLimitRuntimeAttribution, occurred_at_ms: int,
    ) -> CommandRecord:
        self._assert_owner()
        if runtime != operation.runtime:
            raise PersistenceError("LIVE Limit operation dispatch provenance mismatch")
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE live_limit_operations SET dispatch_state='DISPATCHING',
                   reconciliation_state='REQUIRED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=? AND dispatch_state='OWNED'""",
                (occurred_at_ms, operation.acceptance_session_id,
                 operation.trading_account_id.value, operation.session_generation,
                 operation.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit operation is not dispatchable")
            command = self.get_command(operation.command_id)
            if command is None or command.current_state is not CommandState.ADMITTED:
                raise PersistenceError("LIVE Limit operation command is not dispatchable")
            self._transition_command_in_transaction(
                command, CommandState.SUBMITTING,
                "LIVE Limit operation adapter dispatch durably started", occurred_at_ms,
            )
        current = self.get_command(operation.command_id)
        if current is None:
            raise PersistenceError("LIVE Limit operation command disappeared")
        return current

    def record_live_limit_operation_outcome(
        self, operation: LiveLimitOperationRecord, *, disposition: str,
        reason: str, outcome_code: int | None, occurred_at_ms: int,
    ) -> LiveLimitOperationRecord:
        self._assert_owner()
        if disposition not in {"acknowledged", "rejected", "unknown"}:
            raise ValueError("unsupported LIVE Limit operation outcome")
        state = "UNKNOWN" if disposition == "unknown" else "ACKNOWLEDGED"
        reconciliation = "RESOLVED" if disposition == "rejected" else "REQUIRED"
        command_state = {
            "acknowledged": CommandState.ACKNOWLEDGED,
            "rejected": CommandState.REJECTED,
            "unknown": CommandState.UNKNOWN,
        }[disposition]
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE live_limit_operations SET dispatch_state=?, reconciliation_state=?,
                   outcome_disposition=?, outcome_reason=?, outcome_code=?, outcome_at_ms=?,
                   updated_at_ms=? WHERE acceptance_session_id=? AND trading_account_id=?
                   AND session_generation=? AND client_action_id=? AND dispatch_state='DISPATCHING'""",
                (state, reconciliation, disposition, reason, outcome_code, occurred_at_ms,
                 occurred_at_ms, operation.acceptance_session_id,
                 operation.trading_account_id.value, operation.session_generation,
                 operation.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit operation outcome is not recordable")
            command = self.get_command(operation.command_id)
            if command is None or command.current_state is not CommandState.SUBMITTING:
                raise PersistenceError("LIVE Limit operation command is not SUBMITTING")
            self._transition_command_in_transaction(command, command_state, reason, occurred_at_ms)
        current = self.get_live_limit_operation(
            operation.acceptance_session_id, operation.trading_account_id,
            operation.session_generation, operation.client_action_id,
        )
        if current is None:
            raise PersistenceError("LIVE Limit operation outcome disappeared")
        return current

    def resolve_live_limit_operation(
        self, operation: LiveLimitOperationRecord, *, target_state: CommandState,
        reason: str, occurred_at_ms: int,
    ) -> LiveLimitOperationRecord:
        self._assert_owner()
        with self._transaction():
            command = self.get_command(operation.command_id)
            if command is None:
                raise PersistenceError("LIVE Limit operation command is unavailable")
            if command.current_state is not target_state:
                if CommandState.RECONCILING in COMMAND_TRANSITIONS[command.current_state]:
                    command = self._transition_command_in_transaction(
                        command, CommandState.RECONCILING,
                        "authoritative LIVE Limit operation reconciliation started",
                        occurred_at_ms,
                    )
                if target_state not in COMMAND_TRANSITIONS[command.current_state]:
                    raise PersistenceError("LIVE Limit operation evidence cannot resolve command")
                self._transition_command_in_transaction(command, target_state, reason, occurred_at_ms)
            cursor = self._connection.execute(
                """UPDATE live_limit_operations SET dispatch_state='ACKNOWLEDGED',
                   reconciliation_state='RESOLVED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?""",
                (occurred_at_ms, operation.acceptance_session_id,
                 operation.trading_account_id.value, operation.session_generation,
                 operation.client_action_id),
            )
            if cursor.rowcount != 1:
                raise PersistenceError("LIVE Limit operation reconciliation disappeared")
        return self.get_live_limit_operation(
            operation.acceptance_session_id, operation.trading_account_id,
            operation.session_generation, operation.client_action_id,
        )

    def mark_live_limit_operation_unknown(
        self, operation: LiveLimitOperationRecord, *, occurred_at_ms: int,
    ) -> LiveLimitOperationRecord:
        self._assert_owner()
        with self._transaction():
            command = self.get_command(operation.command_id)
            if command is None:
                raise PersistenceError("LIVE Limit operation command is unavailable")
            if command.current_state is not CommandState.UNKNOWN:
                self._transition_command_in_transaction(
                    command, CommandState.UNKNOWN,
                    "LIVE Limit operation remains ambiguous", occurred_at_ms,
                )
            self._connection.execute(
                """UPDATE live_limit_operations SET dispatch_state='UNKNOWN',
                   reconciliation_state='REQUIRED', updated_at_ms=?
                   WHERE acceptance_session_id=? AND trading_account_id=?
                     AND session_generation=? AND client_action_id=?""",
                (occurred_at_ms, operation.acceptance_session_id,
                 operation.trading_account_id.value, operation.session_generation,
                 operation.client_action_id),
            )
        return self.get_live_limit_operation(
            operation.acceptance_session_id, operation.trading_account_id,
            operation.session_generation, operation.client_action_id,
        )

    def _transition_command_in_transaction(
        self, command: CommandRecord, target: CommandState, reason: str,
        occurred_at_ms: int,
    ) -> CommandRecord:
        transition_command(command.current_state, target)
        cursor = self._connection.execute(
            """UPDATE trading_commands SET current_state=?, version=version+1, updated_at_ms=?
               WHERE command_id=? AND current_state=? AND version=?""",
            (target.value, occurred_at_ms, command.command_id.value,
             command.current_state.value, command.version),
        )
        if cursor.rowcount != 1:
            raise ConcurrentUpdate("command changed during LIVE Limit operation")
        self._connection.execute(
            """INSERT INTO command_state_history
               (command_id, previous_state, next_state, reason, occurred_at_ms)
               VALUES (?, ?, ?, ?, ?)""",
            (command.command_id.value, command.current_state.value,
             target.value, reason, occurred_at_ms),
        )
        updated = self.get_command(command.command_id)
        if updated is None:
            raise PersistenceError("LIVE Limit operation command disappeared")
        return updated

    def get_paper_account(
        self,
        trading_account_id: TradingAccountId,
    ) -> PaperAccountRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """
            SELECT trading_account_id, initial_deposit_usdt, equity_usdt,
                   version, updated_at_ms
            FROM paper_accounts
            WHERE trading_account_id = ?
            """,
            (trading_account_id.value,),
        ).fetchone()
        if row is None:
            return None
        return PaperAccountRecord(
            trading_account_id=TradingAccountId(row[0]),
            initial_deposit_usdt=Decimal(row[1]),
            equity_usdt=Decimal(row[2]),
            version=int(row[3]),
            updated_at_ms=int(row[4]),
        )

    def initialize_paper_account(
        self,
        trading_account_id: TradingAccountId,
        initial_deposit_usdt: Decimal,
        *,
        updated_at_ms: int,
    ) -> PaperAccountRecord:
        deposit_text = _decimal_text(initial_deposit_usdt)
        if initial_deposit_usdt <= 0:
            raise ValueError("paper initial deposit must be positive")
        if updated_at_ms < 0:
            raise ValueError("paper account timestamp must not be negative")

        existing = self.get_paper_account(trading_account_id)
        if existing is not None:
            if existing.initial_deposit_usdt != initial_deposit_usdt:
                raise PersistenceError(
                    "paper account already exists with a different initial deposit"
                )
            return existing

        with self._transaction():
            self._connection.execute(
                """
                INSERT INTO paper_accounts (
                    trading_account_id, initial_deposit_usdt, equity_usdt,
                    version, updated_at_ms
                ) VALUES (?, ?, ?, 1, ?)
                """,
                (
                    trading_account_id.value,
                    deposit_text,
                    deposit_text,
                    updated_at_ms,
                ),
            )

        return PaperAccountRecord(
            trading_account_id=trading_account_id,
            initial_deposit_usdt=initial_deposit_usdt,
            equity_usdt=initial_deposit_usdt,
            version=1,
            updated_at_ms=updated_at_ms,
        )

    def get_paper_state_revision(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> int:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT revision FROM paper_state_revisions WHERE trading_account_id = ? AND symbol = ?",
            (trading_account_id.value, symbol.value),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _advance_paper_state_revision(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO paper_state_revisions (trading_account_id, symbol, revision)
            VALUES (?, ?, 1)
            ON CONFLICT(trading_account_id, symbol)
            DO UPDATE SET revision = revision + 1
            """,
            (trading_account_id.value, symbol.value),
        )

    def mutate_paper_stop(
        self,
        *,
        client_action_id: str,
        request_fingerprint: str,
        operation: str,
        position_key: PositionKey,
        stop_loss: Decimal | None,
        updated_at_ms: int,
    ) -> tuple[ProtectionProjectionRecord | None, bool, bool]:
        return self.mutate_paper_protection_leg(
            client_action_id=client_action_id,
            request_fingerprint=request_fingerprint,
            operation=operation,
            position_key=position_key,
            leg="stop",
            trigger=stop_loss,
            updated_at_ms=updated_at_ms,
        )

    def mutate_paper_protection_leg(
        self,
        *,
        client_action_id: str,
        request_fingerprint: str,
        operation: str,
        position_key: PositionKey,
        leg: str,
        trigger: Decimal | None,
        updated_at_ms: int,
    ) -> tuple[ProtectionProjectionRecord | None, bool, bool]:
        """Apply one idempotent PAPER protection-leg mutation and revision atomically."""

        self._assert_owner()
        if leg not in {"stop", "take"}:
            raise ValueError("unsupported PAPER protection leg")
        column = "stop_loss" if leg == "stop" else "take_profit"
        action_operation = operation
        if operation not in {"create", "amend", "delete"}:
            raise ValueError("unsupported PAPER protection operation")
        if operation == "delete" and trigger is not None:
            raise ValueError("PAPER protection delete cannot carry a trigger")
        if operation != "delete" and trigger is None:
            raise ValueError("PAPER protection mutation requires a trigger")

        existing_action = self._connection.execute(
            """SELECT operation, request_fingerprint, trading_account_id, symbol
               FROM paper_protection_actions WHERE client_action_id = ?""",
            (client_action_id,),
        ).fetchone()
        if existing_action is not None:
            identity = (
                existing_action["operation"], existing_action["request_fingerprint"],
                existing_action["trading_account_id"], existing_action["symbol"],
            )
            expected = (
                action_operation, request_fingerprint,
                position_key.trading_account_id.value, position_key.symbol.value,
            )
            if identity != expected:
                raise DuplicateIdentity(
                    "client action identity already exists with different PAPER protection intent"
                )
            return self.get_protection_projection(position_key), False, True

        current = self.get_protection_projection(position_key)
        current_trigger = None if current is None else getattr(current, column)
        if operation == "create" and current_trigger is not None:
            raise PersistenceError(f"PAPER {leg.upper()} already exists")
        if operation == "amend" and current_trigger is None:
            raise PersistenceError(f"PAPER {leg.upper()} is missing")

        changed = (
            current_trigger is None
            if operation == "create"
            else current_trigger != trigger
            if operation == "amend"
            else current_trigger is not None
        )
        with self._transaction():
            if operation == "delete":
                sibling = None if current is None else (
                    current.take_profit if leg == "stop" else current.stop_loss
                )
                if changed and sibling is not None:
                    self._connection.execute(
                        f"""UPDATE protection_projections
                           SET {column}=NULL, status='confirmed_active', pending_command_id=NULL,
                               version=version+1, evidence_at_ms=?, updated_at_ms=?
                           WHERE trading_account_id=? AND category=? AND symbol=? AND position_idx=?""",
                        (
                            updated_at_ms, updated_at_ms,
                            position_key.trading_account_id.value, position_key.category.value,
                            position_key.symbol.value, position_key.position_idx,
                        ),
                    )
                elif changed and current is not None:
                    self._connection.execute(
                        """DELETE FROM protection_projections
                           WHERE trading_account_id=? AND category=? AND symbol=? AND position_idx=?""",
                        (
                            position_key.trading_account_id.value, position_key.category.value,
                            position_key.symbol.value, position_key.position_idx,
                        ),
                    )
            elif current is None:
                self._connection.execute(
                    """INSERT INTO protection_projections
                       (trading_account_id, category, symbol, position_idx, status,
                        take_profit, stop_loss, trailing_stop, pending_command_id,
                        version, evidence_at_ms, updated_at_ms)
                       VALUES (?, ?, ?, ?, 'confirmed_active', ?, ?, NULL, NULL, 1, ?, ?)""",
                    (
                        position_key.trading_account_id.value, position_key.category.value,
                        position_key.symbol.value, position_key.position_idx,
                        _decimal_text(trigger) if leg == "take" else None,
                        _decimal_text(trigger) if leg == "stop" else None,
                        updated_at_ms, updated_at_ms,
                    ),
                )
            elif changed:
                self._connection.execute(
                    f"""UPDATE protection_projections
                       SET {column}=?, status='confirmed_active', pending_command_id=NULL,
                           version=version+1, evidence_at_ms=?, updated_at_ms=?
                       WHERE trading_account_id=? AND category=? AND symbol=? AND position_idx=?""",
                    (
                        _decimal_text(trigger), updated_at_ms, updated_at_ms,
                        position_key.trading_account_id.value, position_key.category.value,
                        position_key.symbol.value, position_key.position_idx,
                    ),
                )
            self._connection.execute(
                "INSERT INTO paper_protection_actions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    client_action_id, action_operation, request_fingerprint,
                    position_key.trading_account_id.value, position_key.symbol.value,
                    updated_at_ms,
                ),
            )
            if changed:
                self._advance_paper_state_revision(
                    position_key.trading_account_id, position_key.symbol,
                )
        return self.get_protection_projection(position_key), changed, False

    def clear_paper_protection_for_flat(
        self, position_key: PositionKey,
    ) -> bool:
        """Remove stale PAPER protection only when durable position is already FLAT."""

        self._assert_owner()
        position = self.get_position_projection(position_key)
        if position is not None and (
            position.side is not PositionSide.FLAT or position.quantity.value != 0
        ):
            raise PersistenceError("cannot clear PAPER protection for an open position")
        if self.get_protection_projection(position_key) is None:
            return False
        with self._transaction():
            self._delete_protection_projection(position_key)
            self._advance_paper_state_revision(
                position_key.trading_account_id, position_key.symbol,
            )
        return True

    def _create_paper_limit(
        self, *, client_action_id: str, request_fingerprint: str,
        order_id: OrderId, order_link_id: str, trading_account_id: TradingAccountId,
        symbol: Symbol, side: OrderSide, price: Decimal, quantity: Decimal,
        created_at_ms: int, robot_entry: bool = False,
    ) -> tuple[PaperLimitOrderRecord, bool]:
        existing_action = self._connection.execute(
            "SELECT operation, request_fingerprint, order_id FROM paper_limit_actions WHERE client_action_id = ?",
            (client_action_id,),
        ).fetchone()
        if existing_action is not None:
            if existing_action[0] != "create" or existing_action[1] != request_fingerprint:
                raise DuplicateIdentity("client action identity was reused with different intent")
            existing = self.get_paper_limit(
                str(existing_action[2]), trading_account_id,
            )
            if existing is None:
                raise PersistenceError("durable create action references no PAPER limit")
            return existing, False
        record = PaperLimitOrderRecord(
            order_id, order_link_id, trading_account_id, symbol, side, price, quantity,
            Decimal("0"), "GTC", "open", created_at_ms, created_at_ms,
        )
        self._connection.execute(
            """INSERT INTO paper_limit_orders (
                order_id, order_link_id, trading_account_id, symbol, side, price,
                quantity, filled_quantity, time_in_force, status, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'GTC', 'open', ?, ?)""",
            (order_id.value, order_link_id, trading_account_id.value, symbol.value,
             side.value, _decimal_text(price), _decimal_text(quantity),
             created_at_ms, created_at_ms),
        )
        self._connection.execute(
            "INSERT INTO paper_limit_actions VALUES (?, 'create', ?, ?, ?)",
            (client_action_id, request_fingerprint, order_id.value, created_at_ms),
        )
        if robot_entry:
            # Origin and admission epoch, atomically with the LIMIT itself (#608).
            self._connection.execute(
                """INSERT INTO robot_entry_orders VALUES (
                    ?, ?, (SELECT version FROM robot_runtime_state WHERE trading_account_id = ?),
                    'ROBOT', ?)""",
                (order_id.value, trading_account_id.value, trading_account_id.value,
                 created_at_ms),
            )
        self._advance_paper_state_revision(trading_account_id, symbol)
        return record, True

    def create_paper_limit(
        self, *, client_action_id: str, request_fingerprint: str,
        order_id: OrderId, order_link_id: str, trading_account_id: TradingAccountId,
        symbol: Symbol, side: OrderSide, price: Decimal, quantity: Decimal,
        created_at_ms: int, robot_entry: bool = False,
        admission_transaction: bool = False,
    ) -> tuple[PaperLimitOrderRecord, bool]:
        self._assert_owner()
        if admission_transaction and (
                not robot_entry
                or not (
                    trading_account_id.value == "paper"
                    or (
                        self._allow_simulation_box_accounts is True
                        and trading_account_id.value.startswith("simulation:")
                        and bool(trading_account_id.value.removeprefix("simulation:"))
                    )
                )
                or not self.in_robot_admission_transaction()
                or not self._connection.in_transaction):
            raise PersistenceError("Robot PAPER entry requires active Admission transaction")
        context = nullcontext() if admission_transaction else self._transaction()
        with context:
            return self._create_paper_limit(
                robot_entry=robot_entry,
                client_action_id=client_action_id,
                request_fingerprint=request_fingerprint,
                order_id=order_id,
                order_link_id=order_link_id,
                trading_account_id=trading_account_id,
                symbol=symbol,
                side=side,
                price=price,
                quantity=quantity,
                created_at_ms=created_at_ms,
            )

    def create_box_owned_paper_limit(
        self, candidate_id: str, *, role: str, slot: int,
        client_action_id: str, request_fingerprint: str,
        order_id: OrderId, order_link_id: str, trading_account_id: TradingAccountId,
        symbol: Symbol, side: OrderSide, price: Decimal, quantity: Decimal,
        created_at_ms: int,
    ) -> tuple[PaperLimitOrderRecord, bool]:
        """Atomically bind Box ownership and persist the PAPER LIMIT.

        This is a storage primitive only: it does not admit BOX_PLAN_ONLY,
        calculate terms, submit protection, or enable Robot execution.
        """
        self._assert_owner()
        if not self._box_account_allowed(trading_account_id):
            raise ValueError("Box owned limit requires PAPER or isolated SIMULATION account")
        # Reuse the canonical Admission writer when the caller must commit
        # intent, ownership and the actual order as one atomic operation.
        context = (nullcontext() if self.in_robot_admission_transaction()
                   else self._transaction())
        with context:
            self._reserve_box_order_identity(
                candidate_id, order_id=order_id, role=role, slot=slot,
            )
            order, created = self._create_paper_limit(
                robot_entry=role == "ENTRY",
                client_action_id=client_action_id,
                request_fingerprint=request_fingerprint,
                order_id=order_id,
                order_link_id=order_link_id,
                trading_account_id=trading_account_id,
                symbol=symbol,
                side=side,
                price=price,
                quantity=quantity,
                created_at_ms=created_at_ms,
            )
            if order.order_id != order_id:
                raise DuplicateIdentity("Box create action points to another PAPER limit")
            return order, created

    def create_box_mixed_entry_ownership(
        self, candidate_id: str, *, trading_account_id: TradingAccountId,
        symbol: Symbol, market_orders: tuple[BoxOwnedPaperMarketSpec, ...],
        limit_orders: tuple[BoxOwnedPaperLimitSpec, ...],
    ) -> tuple[PaperLimitOrderRecord, ...]:
        """Atomically own all P1..P4 entries before any MARKET dispatch.

        MARKET order ids are deterministic future PAPER ids reserved before
        submission. Untouched slots become resting LIMITs in the same
        transaction. A conflict in any slot rolls back all four identities and
        every created LIMIT.
        """
        self._assert_owner()
        if not self._box_account_allowed(trading_account_id):
            raise ValueError("Box mixed ownership requires PAPER or isolated SIMULATION account")
        market_slots = {item.slot for item in market_orders}
        limit_slots = {item.slot for item in limit_orders}
        if (
            market_slots & limit_slots
            or market_slots | limit_slots != {1, 2, 3, 4}
            or len(market_slots) != len(market_orders)
            or len(limit_slots) != len(limit_orders)
        ):
            raise ValueError("Box mixed entry ownership must cover slots 1..4 exactly once")
        with self._transaction():
            for item in sorted(market_orders, key=lambda value: value.slot):
                self._reserve_box_order_identity(
                    candidate_id, order_id=item.order_id, role="ENTRY", slot=item.slot,
                )
            created_orders = []
            for item in sorted(limit_orders, key=lambda value: value.slot):
                self._reserve_box_order_identity(
                    candidate_id, order_id=item.order_id, role="ENTRY", slot=item.slot,
                )
                order, _ = self._create_paper_limit(
                    robot_entry=True,
                    client_action_id=item.client_action_id,
                    request_fingerprint=item.request_fingerprint,
                    order_id=item.order_id,
                    order_link_id=item.order_link_id,
                    trading_account_id=trading_account_id,
                    symbol=symbol,
                    side=item.side,
                    price=item.price,
                    quantity=item.quantity,
                    created_at_ms=item.created_at_ms,
                )
                if order.order_id != item.order_id:
                    raise DuplicateIdentity("Box create action points to another PAPER limit")
                created_orders.append(order)
            return tuple(created_orders)

    def create_box_owned_paper_grid(
        self, candidate_id: str, *, trading_account_id: TradingAccountId,
        symbol: Symbol, orders: tuple[BoxOwnedPaperLimitSpec, ...],
    ) -> tuple[PaperLimitOrderRecord, ...]:
        """Persist all four first-grid ENTRY LIMITs as one atomic unit.

        This storage primitive does not admit BOX_PLAN_ONLY or authorize
        execution. Any conflict rolls back both ownership and every LIMIT row.
        """
        self._assert_owner()
        if not self._box_account_allowed(trading_account_id):
            raise ValueError("Box grid requires PAPER or isolated SIMULATION account")
        if len(orders) != 4 or {item.slot for item in orders} != {1, 2, 3, 4}:
            raise ValueError("Box first grid requires exactly ENTRY slots 1..4")
        with self._transaction():
            created_orders = []
            for item in sorted(orders, key=lambda value: value.slot):
                self._reserve_box_order_identity(
                    candidate_id, order_id=item.order_id, role="ENTRY", slot=item.slot,
                )
                order, _ = self._create_paper_limit(
                    robot_entry=True,
                    client_action_id=item.client_action_id,
                    request_fingerprint=item.request_fingerprint,
                    order_id=item.order_id,
                    order_link_id=item.order_link_id,
                    trading_account_id=trading_account_id,
                    symbol=symbol,
                    side=item.side,
                    price=item.price,
                    quantity=item.quantity,
                    created_at_ms=item.created_at_ms,
                )
                if order.order_id != item.order_id:
                    raise DuplicateIdentity("Box create action points to another PAPER limit")
                created_orders.append(order)
            return tuple(created_orders)

    def cancel_paper_limit(
        self, *, client_action_id: str, request_fingerprint: str,
        order_id: OrderId, trading_account_id: TradingAccountId, updated_at_ms: int,
    ) -> tuple[PaperLimitOrderRecord | None, bool]:
        self._assert_owner()
        current = self._get_paper_limit_by_id(order_id.value)
        if current is not None and current.trading_account_id != trading_account_id:
            raise ValueError("PAPER limit account does not match active account")
        with self._transaction():
            action = self._connection.execute(
                "SELECT operation, request_fingerprint, order_id FROM paper_limit_actions WHERE client_action_id = ?",
                (client_action_id,),
            ).fetchone()
            if action is not None:
                if action[0] != "cancel" or action[1] != request_fingerprint:
                    raise DuplicateIdentity("client action identity was reused with different intent")
                return self.get_paper_limit(order_id.value, trading_account_id), False
            self._connection.execute(
                "INSERT INTO paper_limit_actions VALUES (?, 'cancel', ?, NULL, ?)",
                (client_action_id, request_fingerprint, updated_at_ms),
            )
            cursor = self._connection.execute(
                "UPDATE paper_limit_orders SET status = 'cancelled', updated_at_ms = ? WHERE order_id = ? AND trading_account_id = ? AND status IN ('open', 'partially_filled')",
                (updated_at_ms, order_id.value, trading_account_id.value),
            )
            if cursor.rowcount == 1:
                row = self._connection.execute(
                    "SELECT trading_account_id, symbol FROM paper_limit_orders WHERE order_id = ? AND trading_account_id = ?",
                    (order_id.value, trading_account_id.value),
                ).fetchone()
                if row is None:
                    raise PersistenceError("cancelled PAPER limit is unavailable")
                self._advance_paper_state_revision(
                    TradingAccountId(str(row[0])), Symbol(str(row[1])),
                )
        return self.get_paper_limit(order_id.value, trading_account_id), cursor.rowcount == 1

    def amend_paper_limit(
        self, *, client_action_id: str, request_fingerprint: str,
        order_id: OrderId, trading_account_id: TradingAccountId,
        price: Decimal, updated_at_ms: int,
    ) -> tuple[PaperLimitOrderRecord, bool]:
        self._assert_owner()
        action = self._connection.execute(
            "SELECT operation, request_fingerprint, order_id FROM paper_limit_actions WHERE client_action_id = ?",
            (client_action_id,),
        ).fetchone()
        if action is not None:
            if action[0] != "amend" or action[1] != request_fingerprint or action[2] != order_id.value:
                raise DuplicateIdentity("client action identity was reused with different intent")
            existing = self.get_paper_limit(order_id.value, trading_account_id)
            if existing is None:
                raise PersistenceError("durable amend action references no PAPER limit")
            return existing, False

        current = self._get_paper_limit_by_id(order_id.value)
        if current is not None and current.trading_account_id != trading_account_id:
            raise ValueError("PAPER limit account does not match active account")
        if current is None or current.status not in {"open", "partially_filled"}:
            raise PersistenceError("PAPER limit is missing or inactive")

        changed = current.price != price
        with self._transaction():
            if changed:
                cursor = self._connection.execute(
                    "UPDATE paper_limit_orders SET price = ?, updated_at_ms = ? WHERE order_id = ? AND trading_account_id = ? AND status IN ('open', 'partially_filled')",
                    (_decimal_text(price), updated_at_ms, order_id.value, trading_account_id.value),
                )
                if cursor.rowcount != 1:
                    raise PersistenceError("PAPER limit is missing or inactive")
            self._connection.execute(
                "INSERT INTO paper_limit_actions VALUES (?, 'amend', ?, ?, ?)",
                (client_action_id, request_fingerprint, order_id.value, updated_at_ms),
            )
            if changed:
                self._advance_paper_state_revision(
                    current.trading_account_id, current.symbol,
                )
        amended = self.get_paper_limit(order_id.value, trading_account_id)
        if amended is None:
            raise PersistenceError("amended PAPER limit is unavailable")
        return amended, changed

    def _get_paper_limit_by_id(self, order_id: str) -> PaperLimitOrderRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM paper_limit_orders WHERE order_id = ?", (order_id,),
        ).fetchone()
        return _paper_limit_from_row(row) if row is not None else None

    def get_paper_limit(
        self, order_id: str, trading_account_id: TradingAccountId,
    ) -> PaperLimitOrderRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM paper_limit_orders WHERE order_id = ? AND trading_account_id = ?",
            (order_id, trading_account_id.value),
        ).fetchone()
        return _paper_limit_from_row(row) if row is not None else None

    def get_robot_paper_limit_by_create_action(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
        client_action_id: str,
    ) -> PaperLimitOrderRecord | None:
        """Read-only correlation for an interrupted Robot LIMIT submit.

        Requires both the durable create-action identity and the native
        robot_entry_orders ownership marker; a normal/manual LIMIT must never
        be adopted. This method never retries the action or changes PAPER.
        """
        self._assert_owner()
        if not isinstance(client_action_id, str) or not client_action_id:
            raise ValueError("Robot create action identity is required")
        rows = self._connection.execute(
            """SELECT p.* FROM paper_limit_actions AS a
               JOIN paper_limit_orders AS p ON p.order_id = a.order_id
               JOIN robot_entry_orders AS e ON e.order_id = p.order_id
               WHERE a.client_action_id = ? AND a.operation = 'create'
                 AND p.trading_account_id = ? AND p.symbol = ?""",
            (client_action_id, trading_account_id.value, symbol.value),
        ).fetchall()
        if len(rows) > 1:
            raise PersistenceError("Robot create-action matches several PAPER orders")
        return _paper_limit_from_row(rows[0]) if rows else None

    def load_active_robot_entry_orders(
        self, trading_account_id: TradingAccountId, symbol: Symbol | None = None,
    ) -> dict[str, tuple[Symbol, int | None]]:
        """Active Robot ENTRY LIMITs: order id -> (symbol, admission epoch or None if unknown)."""
        self._assert_owner()
        query = (
            "SELECT o.order_id, o.symbol, m.admission_version FROM robot_entry_orders m "
            "JOIN paper_limit_orders o ON o.order_id = m.order_id "
            "WHERE o.trading_account_id = ? AND o.status IN ('open', 'partially_filled')"
        )
        params: tuple[object, ...] = (trading_account_id.value,)
        if symbol is not None:
            query += " AND o.symbol = ?"
            params += (symbol.value,)
        return {
            row[0]: (Symbol(row[1]), None if row[2] is None else int(row[2]))
            for row in self._connection.execute(query, params)
        }

    def load_active_paper_limits_for_account(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[PaperLimitOrderRecord, ...]:
        """All working PAPER LIMITs for post-flatten cancellation and proof.

        Account scoped, includes symbols without a current position, and
        retains the immutable source rows for normal cancel execution.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM paper_limit_orders
               WHERE trading_account_id = ? AND status IN ('open', 'partially_filled')
               ORDER BY symbol, created_at_ms, order_id""",
            (trading_account_id.value,),
        )
        return tuple(_paper_limit_from_row(row) for row in rows)

    def load_active_paper_limits(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> tuple[PaperLimitOrderRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            "SELECT * FROM paper_limit_orders WHERE trading_account_id = ? AND symbol = ? AND status IN ('open', 'partially_filled') ORDER BY created_at_ms, order_id",
            (trading_account_id.value, symbol.value),
        )
        return tuple(_paper_limit_from_row(row) for row in rows)

    def persist_command_before_submit(
        self,
        record: CommandRecord,
        *,
        reason: str = "admitted before exchange submission",
    ) -> SubmitEligibility:
        if record.current_state is not CommandState.ADMITTED:
            raise ValueError("submit eligibility requires an ADMITTED command")
        if not reason.strip():
            raise ValueError("command history reason must be non-empty")

        try:
            with self._transaction():
                self._connection.execute(
                    """
                    INSERT INTO trading_commands (
                        command_id, order_link_id, trading_account_id, category, symbol,
                        position_idx, command_kind, side, requested_notional,
                        normalized_price, normalized_quantity, origin, controller,
                        current_state, version, exchange_order_id, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.command_id.value,
                        record.order_link_id,
                        record.trading_account_id.value,
                        record.category.value,
                        record.symbol.value,
                        record.position_idx,
                        record.command_kind,
                        record.side.value,
                        _decimal_text(record.requested_notional.value),
                        _optional_decimal(record.normalized_price),
                        _optional_decimal(record.normalized_quantity),
                        record.origin.value,
                        record.controller.value,
                        record.current_state.value,
                        record.version,
                        record.exchange_order_id.value if record.exchange_order_id else None,
                        record.created_at_ms,
                        record.updated_at_ms,
                    ),
                )
                self._connection.execute(
                    """
                    INSERT INTO command_state_history (
                        command_id, previous_state, next_state, reason, occurred_at_ms
                    ) VALUES (?, NULL, ?, ?, ?)
                    """,
                    (record.command_id.value, record.current_state.value, reason, record.updated_at_ms),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateIdentity("command_id or order_link_id already exists") from exc

        return SubmitEligibility(record.command_id, record.order_link_id, record.version)

    def claim_live_market_action(
        self, record: CommandRecord, *, session_generation: int,
        client_action_id: str, request_fingerprint: str,
    ) -> tuple[LiveMarketActionRecord, bool]:
        """Atomically bind one logical LIVE action to one durable command identity."""
        self._assert_owner()
        existing = self.get_live_market_action(
            record.trading_account_id, session_generation, client_action_id,
        )
        if existing is not None:
            if existing.request_fingerprint != request_fingerprint:
                raise DuplicateIdentity("client_action_id was reused with different LIVE intent")
            return existing, False
        try:
            with self._transaction():
                self._connection.execute(
                    """INSERT INTO trading_commands (
                        command_id, order_link_id, trading_account_id, category, symbol,
                        position_idx, command_kind, side, requested_notional,
                        normalized_price, normalized_quantity, origin, controller,
                        current_state, version, exchange_order_id, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record.command_id.value, record.order_link_id,
                        record.trading_account_id.value, record.category.value,
                        record.symbol.value, record.position_idx, record.command_kind,
                        record.side.value, _decimal_text(record.requested_notional.value),
                        _optional_decimal(record.normalized_price),
                        _optional_decimal(record.normalized_quantity), record.origin.value,
                        record.controller.value, record.current_state.value, record.version,
                        None, record.created_at_ms, record.updated_at_ms,
                    ),
                )
                self._connection.execute(
                    "INSERT INTO command_state_history (command_id, previous_state, next_state, reason, occurred_at_ms) VALUES (?, NULL, ?, ?, ?)",
                    (record.command_id.value, record.current_state.value,
                     "durable LIVE client action claimed", record.updated_at_ms),
                )
                self._connection.execute(
                    "INSERT INTO live_market_actions VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                    (record.trading_account_id.value, session_generation, client_action_id,
                     request_fingerprint, record.command_id.value, record.order_link_id,
                     record.created_at_ms),
                )
        except sqlite3.IntegrityError:
            existing = self.get_live_market_action(
                record.trading_account_id, session_generation, client_action_id,
            )
            if existing is None or existing.request_fingerprint != request_fingerprint:
                raise DuplicateIdentity("LIVE action identity conflict")
            return existing, False
        return self.get_live_market_action(
            record.trading_account_id, session_generation, client_action_id,
        ), True

    def get_live_market_action(
        self, account_id: TradingAccountId, session_generation: int, client_action_id: str,
    ) -> LiveMarketActionRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM live_market_actions WHERE trading_account_id = ? AND session_generation = ? AND client_action_id = ?",
            (account_id.value, session_generation, client_action_id),
        ).fetchone()
        if row is None:
            return None
        return LiveMarketActionRecord(
            TradingAccountId(row["trading_account_id"]), int(row["session_generation"]),
            row["client_action_id"], row["request_fingerprint"],
            CommandId(row["command_id"]), row["order_link_id"],
            bool(row["dispatch_started"]), int(row["created_at_ms"]),
        )

    def find_live_market_action(
        self, account_id: TradingAccountId, client_action_id: str,
    ) -> LiveMarketActionRecord | None:
        """Find the original durable LIVE action across restarted sessions."""
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM live_market_actions
               WHERE trading_account_id = ? AND client_action_id = ?
               ORDER BY created_at_ms, session_generation LIMIT 1""",
            (account_id.value, client_action_id),
        ).fetchone()
        if row is None:
            return None
        return LiveMarketActionRecord(
            TradingAccountId(row["trading_account_id"]), int(row["session_generation"]),
            row["client_action_id"], row["request_fingerprint"],
            CommandId(row["command_id"]), row["order_link_id"],
            bool(row["dispatch_started"]), int(row["created_at_ms"]),
        )

    def load_unresolved_live_market_actions(
        self, account_id: TradingAccountId | None = None,
    ) -> tuple[LiveMarketActionRecord, ...]:
        """Load durable LIVE actions whose exchange outcome still needs REST evidence."""
        self._assert_owner()
        parameters: list[object] = [
            CommandState.SUBMITTING.value, CommandState.ACKNOWLEDGED.value,
            CommandState.UNKNOWN.value, CommandState.RECONCILING.value,
        ]
        account_clause = ""
        if account_id is not None:
            account_clause = " AND a.trading_account_id = ?"
            parameters.append(account_id.value)
        rows = self._connection.execute(
            f"""SELECT a.* FROM live_market_actions a
                JOIN trading_commands c ON c.command_id = a.command_id
                WHERE c.current_state IN (?, ?, ?, ?){account_clause}
                ORDER BY a.created_at_ms, a.trading_account_id, a.session_generation""",
            parameters,
        ).fetchall()
        return tuple(
            LiveMarketActionRecord(
                TradingAccountId(row["trading_account_id"]), int(row["session_generation"]),
                row["client_action_id"], row["request_fingerprint"],
                CommandId(row["command_id"]), row["order_link_id"],
                bool(row["dispatch_started"]), int(row["created_at_ms"]),
            )
            for row in rows
        )

    def begin_live_market_dispatch(self, action: LiveMarketActionRecord, *, occurred_at_ms: int) -> CommandRecord | None:
        """Claim the sole irreversible dispatch attempt and persist SUBMITTING atomically."""
        self._assert_owner()
        with self._transaction():
            cursor = self._connection.execute(
                "UPDATE live_market_actions SET dispatch_started = 1 WHERE trading_account_id = ? AND session_generation = ? AND client_action_id = ? AND dispatch_started = 0",
                (action.trading_account_id.value, action.session_generation, action.client_action_id),
            )
            if cursor.rowcount != 1:
                return None
            command = self.get_command(action.command_id)
            if command is None or command.current_state is not CommandState.ADMITTED:
                raise PersistenceError("claimed LIVE command is not dispatchable")
            self._connection.execute(
                "UPDATE trading_commands SET current_state = ?, version = ?, updated_at_ms = ? WHERE command_id = ? AND current_state = ? AND version = ?",
                (CommandState.SUBMITTING.value, command.version + 1, occurred_at_ms,
                 command.command_id.value, CommandState.ADMITTED.value, command.version),
            )
            self._connection.execute(
                "INSERT INTO command_state_history (command_id, previous_state, next_state, reason, occurred_at_ms) VALUES (?, ?, ?, ?, ?)",
                (command.command_id.value, CommandState.ADMITTED.value,
                 CommandState.SUBMITTING.value, "single LIVE mutation attempt durably started",
                 occurred_at_ms),
            )
        return self.get_command(action.command_id)

    def has_unresolved_live_market_action(
        self, account_id: TradingAccountId, session_generation: int,
    ) -> bool:
        self._assert_owner()
        row = self._connection.execute(
            """SELECT 1 FROM live_market_actions a
               JOIN trading_commands c ON c.command_id = a.command_id
               WHERE a.trading_account_id = ? AND a.session_generation = ?
                 AND c.current_state IN (?, ?, ?, ?)
               LIMIT 1""",
            (account_id.value, session_generation, CommandState.SUBMITTING.value,
             CommandState.ACKNOWLEDGED.value, CommandState.UNKNOWN.value,
             CommandState.RECONCILING.value),
        ).fetchone()
        return row is not None

    def transition_command_state(
        self,
        command_id: CommandId,
        expected_state: CommandState,
        next_state: CommandState,
        *,
        expected_version: int,
        reason: str,
        occurred_at_ms: int,
        exchange_order_id: OrderId | None = None,
    ) -> CommandRecord:
        transition_command(expected_state, next_state)
        if not reason.strip():
            raise ValueError("transition reason must be non-empty")

        with self._transaction():
            values: list[object] = [
                next_state.value,
                expected_version + 1,
                occurred_at_ms,
            ]
            order_sql = ""
            if exchange_order_id is not None:
                order_sql = ", exchange_order_id = ?"
                values.append(exchange_order_id.value)
            values.extend([command_id.value, expected_state.value, expected_version])
            cursor = self._connection.execute(
                f"""
                UPDATE trading_commands
                SET current_state = ?, version = ?, updated_at_ms = ?{order_sql}
                WHERE command_id = ? AND current_state = ? AND version = ?
                """,
                values,
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("command state/version no longer matches")
            self._connection.execute(
                """
                INSERT INTO command_state_history (
                    command_id, previous_state, next_state, reason, occurred_at_ms
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    command_id.value,
                    expected_state.value,
                    next_state.value,
                    reason,
                    occurred_at_ms,
                ),
            )
        record = self.get_command(command_id)
        if record is None:
            raise PersistenceError("committed command disappeared")
        return record

    def get_command(self, command_id: CommandId) -> CommandRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM trading_commands WHERE command_id = ?",
            (command_id.value,),
        ).fetchone()
        return _command_from_row(row) if row is not None else None

    def get_paper_command_by_order_link(
        self, trading_account_id: TradingAccountId, order_link_id: str,
    ) -> CommandRecord | None:
        """Read only the exact immutable command behind a PAPER execution link."""
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM trading_commands
               WHERE trading_account_id=? AND order_link_id=?""",
            (trading_account_id.value, order_link_id),
        ).fetchone()
        return _command_from_row(row) if row is not None else None

    def load_commands_for_symbol_since(
        self, account: TradingAccountId, symbol: Symbol, since_ms: int,
    ) -> tuple[CommandRecord, ...]:
        """Exact PAPER command history for a frozen entry-ownership proof.

        Historical terminal commands count too: the absence of unfinished
        commands alone does not prove no close was dispatched.
        """
        self._assert_owner()
        if account.value != "paper" or type(since_ms) is not int or since_ms < 0:
            raise ValueError("invalid PAPER command history scope")
        rows = self._connection.execute(
            """SELECT * FROM trading_commands
               WHERE trading_account_id=? AND symbol=? AND created_at_ms>=?
               ORDER BY created_at_ms, command_id""",
            (account.value, symbol.value, since_ms),
        ).fetchall()
        return tuple(_command_from_row(row) for row in rows)

    def load_unfinished_commands(self) -> tuple[CommandRecord, ...]:
        self._assert_owner()
        final_states = (
            CommandState.FILLED.value,
            CommandState.CANCELLED.value,
            CommandState.AMENDED.value,
            CommandState.REJECTED.value,
            CommandState.FAILED.value,
            CommandState.OWNER_ATTESTED_CLOSED.value,
        )
        rows = self._connection.execute(
            """
            SELECT * FROM trading_commands
            WHERE current_state NOT IN (?, ?, ?, ?, ?, ?)
            ORDER BY created_at_ms, command_id
            """,
            final_states,
        )
        return tuple(_command_from_row(row) for row in rows)

    def load_command_history(
        self, command_id: CommandId
    ) -> tuple[CommandStateHistoryRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT command_id, previous_state, next_state, reason, occurred_at_ms
            FROM command_state_history
            WHERE command_id = ?
            ORDER BY history_id
            """,
            (command_id.value,),
        )
        return tuple(
            CommandStateHistoryRecord(
                command_id=CommandId(row["command_id"]),
                previous_state=(
                    CommandState(row["previous_state"])
                    if row["previous_state"] is not None
                    else None
                ),
                next_state=CommandState(row["next_state"]),
                reason=row["reason"],
                occurred_at_ms=int(row["occurred_at_ms"]),
            )
            for row in rows
        )

    def apply_execution_once(
        self,
        execution: Execution,
        projection: PositionProjectionUpdate,
        *,
        command_id: CommandId | None = None,
        enforce_paper_open_cap: bool = False,
    ) -> ExecutionApplyResult:
        if execution.dedup_key.trading_account_id != projection.position_key.trading_account_id:
            raise ValueError("execution and projection account differ")
        if execution.dedup_key.category is not projection.position_key.category:
            raise ValueError("execution and projection category differ")
        if execution.symbol != projection.position_key.symbol:
            raise ValueError("execution and projection symbol differ")

        with self._transaction():
            existing = self._execution_row(execution.dedup_key)
            if existing is not None:
                if _execution_from_row(existing) != execution:
                    raise ImmutableExecutionConflict(
                        "execution identity already exists with different immutable evidence"
                    )
                if command_id is not None:
                    self._correlate_command_order(command_id, execution.order_id)
                return ExecutionApplyResult.DUPLICATE

            if enforce_paper_open_cap:
                blocked = self._paper_open_exposure_block(projection)
                if blocked is not None:
                    # No fill, no projection change. A simulator MARKET
                    # command's definitive rejection shares this transaction.
                    if command_id is not None:
                        command = self.get_command(command_id)
                        if (command is None
                                or command.trading_account_id != projection.position_key.trading_account_id
                                or command.symbol != execution.symbol
                                or command.side != execution.side
                                or command.current_state is not CommandState.SUBMITTING
                                or command.exchange_order_id is not None):
                            raise PersistenceError("PAPER exposure rejection command identity is unproven")
                        self._transition_command_in_transaction(
                            command, CommandState.REJECTED, blocked.value,
                            max(command.updated_at_ms, execution.exchange_timestamp_ms),
                        )
                    return blocked

            self._insert_execution(execution)
            self._write_projection(projection)
            self._clear_protection_after_confirmed_flat(projection)
            if command_id is not None:
                self._correlate_command_order(command_id, execution.order_id)
            self._advance_paper_state_revision(
                execution.dedup_key.trading_account_id, execution.symbol,
            )
        return ExecutionApplyResult.APPLIED

    def apply_paper_limit_execution_once(
        self,
        order_id: OrderId,
        execution: Execution,
        projection: PositionProjectionUpdate,
        *,
        updated_at_ms: int,
    ) -> ExecutionApplyResult:
        if execution.order_id != order_id:
            raise ValueError("execution order does not match PAPER limit")
        if execution.dedup_key.trading_account_id != projection.position_key.trading_account_id:
            raise ValueError("execution and projection account differ")
        if execution.dedup_key.category is not projection.position_key.category:
            raise ValueError("execution and projection category differ")
        if execution.symbol != projection.position_key.symbol:
            raise ValueError("execution and projection symbol differ")
        if execution.quantity.value <= 0:
            raise ValueError("PAPER limit execution quantity must be positive")

        with self._transaction():
            existing_execution = self._execution_row(execution.dedup_key)
            if existing_execution is not None:
                if _execution_from_row(existing_execution) != execution:
                    raise ImmutableExecutionConflict(
                        "execution identity already exists with different immutable evidence"
                    )
                return ExecutionApplyResult.DUPLICATE

            row = self._connection.execute(
                "SELECT * FROM paper_limit_orders WHERE order_id = ?",
                (order_id.value,),
            ).fetchone()
            if row is None:
                raise PersistenceError("PAPER limit is missing")

            order = _paper_limit_from_row(row)
            if order.status not in {"open", "partially_filled"}:
                raise PersistenceError("PAPER limit is inactive")
            if order.trading_account_id != execution.dedup_key.trading_account_id:
                raise ValueError("PAPER limit and execution account differ")
            if order.symbol != execution.symbol:
                raise ValueError("PAPER limit and execution symbol differ")
            if order.side is not execution.side:
                raise ValueError("PAPER limit and execution side differ")

            new_filled = order.filled_quantity + execution.quantity.value
            if new_filled > order.quantity:
                raise ValueError("PAPER limit execution exceeds remaining quantity")

            new_status = (
                "filled"
                if new_filled == order.quantity
                else "partially_filled"
            )

            blocked = self._paper_open_exposure_block(projection)
            if blocked is not None:
                return blocked  # resting order and partial-fill remainder unchanged

            self._insert_execution(execution)
            self._write_projection(projection)
            self._clear_protection_after_confirmed_flat(projection)

            cursor = self._connection.execute(
                """
                UPDATE paper_limit_orders
                SET filled_quantity = ?, status = ?, updated_at_ms = ?
                WHERE order_id = ?
                  AND filled_quantity = ?
                  AND status IN ('open', 'partially_filled')
                """,
                (
                    _decimal_text(new_filled),
                    new_status,
                    updated_at_ms,
                    order_id.value,
                    _decimal_text(order.filled_quantity),
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("PAPER limit fill state changed concurrently")
            self._advance_paper_state_revision(
                execution.dedup_key.trading_account_id, execution.symbol,
            )

        return ExecutionApplyResult.APPLIED

    def _paper_open_exposure_block(
        self, projection: PositionProjectionUpdate,
    ) -> ExecutionApplyResult | None:
        """PAPER only: exact post-fill entry notional, inside BEGIN IMMEDIATE.

        No pending/idea reservation is exposure. Do not let an unrelated
        unknown/over-cap position prevent a proven same-side reduction or
        full close; a reversal is not a reduction. Authoritative exchange
        facts and isolated simulation accounts do not use this guard.
        """
        key = projection.position_key
        if key.trading_account_id.value != "paper":
            return None
        if not self._connection.in_transaction:
            raise PersistenceError("PAPER exposure check requires writer transaction")
        if key.category is not Category.LINEAR or key.position_idx != 0:
            return ExecutionApplyResult.PAPER_EXPOSURE_UNAVAILABLE
        current = self.get_position_projection(key)
        if projection.expected_version != (current.version if current else None):
            raise ConcurrentUpdate("PAPER exposure projection version changed")
        if (current is not None and current.side in (PositionSide.LONG, PositionSide.SHORT)
                and current.quantity.value > 0
                and (projection.side is PositionSide.FLAT
                     or (projection.side is current.side
                         and 0 < projection.quantity.value < current.quantity.value))):
            return None

        from terminal.application.robot_portfolio import CAP_RO, RO_USDT
        def notional(item):
            qty = item.quantity.value
            amount = item.engaged_notional.value
            if (not qty.is_finite() or not amount.is_finite()
                    or qty < 0 or amount < 0):
                raise ValueError("invalid PAPER exposure")
            if item.side is PositionSide.FLAT:
                if qty != 0 or amount != 0:
                    raise ValueError("inconsistent FLAT exposure")
                return Decimal(0)
            if (item.side not in (PositionSide.LONG, PositionSide.SHORT)
                    or qty <= 0 or item.average_entry is None
                    or item.average_entry.value <= 0
                    or item.sync_state not in ("synced", "synchronized")
                    or amount <= 0 or amount != qty * item.average_entry.value):
                raise ValueError("unproven PAPER exposure")
            return amount

        try:
            # Validate the old row too, even though its exposure is replaced.
            if current is not None:
                notional(current)
            total = notional(projection)
            for row in self._connection.execute(
                    "SELECT * FROM position_projections WHERE trading_account_id=?",
                    (key.trading_account_id.value,)):
                item = _projection_from_row(row)
                if item.position_key == key:
                    continue
                if (item.position_key.category is not Category.LINEAR
                        or item.position_key.position_idx != 0):
                    raise ValueError("unsupported PAPER exposure scope")
                total += notional(item)
        except (ValueError, TypeError, ArithmeticError, PersistenceError):
            return ExecutionApplyResult.PAPER_EXPOSURE_UNAVAILABLE
        return (ExecutionApplyResult.PAPER_EXPOSURE_CAP
                if total > Decimal(CAP_RO * RO_USDT) else None)

    def _clear_protection_after_confirmed_flat(
        self, projection: PositionProjectionUpdate,
    ) -> None:
        if projection.side is PositionSide.FLAT:
            if projection.quantity.value != 0:
                raise ValueError("FLAT projection must have zero quantity")
            self._delete_protection_projection(projection.position_key)

    def _delete_protection_projection(self, position_key: PositionKey) -> None:
        self._connection.execute(
            """DELETE FROM protection_projections
               WHERE trading_account_id=? AND category=? AND symbol=? AND position_idx=?""",
            (
                position_key.trading_account_id.value, position_key.category.value,
                position_key.symbol.value, position_key.position_idx,
            ),
        )

    def _correlate_command_order(self, command_id: CommandId, order_id: OrderId) -> None:
        cursor = self._connection.execute(
            """
            UPDATE trading_commands
            SET exchange_order_id = COALESCE(exchange_order_id, ?)
            WHERE command_id = ?
              AND (exchange_order_id IS NULL OR exchange_order_id = ?)
            """,
            (order_id.value, command_id.value, order_id.value),
        )
        if cursor.rowcount != 1:
            raise ConcurrentUpdate("command/order correlation is missing or contradictory")

    def _insert_execution(self, execution: Execution) -> None:
        self._connection.execute(
            """
            INSERT INTO executions (
                trading_account_id, category, exec_id, order_id, symbol,
                side, price, quantity, fee, exchange_timestamp_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                execution.dedup_key.trading_account_id.value,
                execution.dedup_key.category.value,
                execution.dedup_key.exec_id.value,
                execution.order_id.value,
                execution.symbol.value,
                execution.side.value,
                _decimal_text(execution.price.value),
                _decimal_text(execution.quantity.value),
                _decimal_text(execution.fee),
                execution.exchange_timestamp_ms,
            ),
        )

    def _write_projection(self, update: PositionProjectionUpdate) -> None:
        key = update.position_key
        existing = self._connection.execute(
            """
            SELECT version FROM position_projections
            WHERE trading_account_id = ? AND category = ? AND symbol = ? AND position_idx = ?
            """,
            (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
        ).fetchone()

        if existing is None:
            if update.expected_version is not None:
                raise ConcurrentUpdate("projection expected to exist")
            new_version = 1
            self._connection.execute(
                """
                INSERT INTO position_projections (
                    trading_account_id, category, symbol, position_idx, side, quantity,
                    average_entry, realized_pnl, accumulated_fee, engaged_notional,
                    sync_state, version, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                _projection_values(update, new_version),
            )
            return

        current_version = int(existing["version"])
        if update.expected_version != current_version:
            raise ConcurrentUpdate("projection version no longer matches")
        new_version = current_version + 1
        cursor = self._connection.execute(
            """
            UPDATE position_projections
            SET side = ?, quantity = ?, average_entry = ?, realized_pnl = ?,
                accumulated_fee = ?, engaged_notional = ?, sync_state = ?,
                version = ?, updated_at_ms = ?
            WHERE trading_account_id = ? AND category = ? AND symbol = ?
              AND position_idx = ? AND version = ?
            """,
            (
                update.side.value,
                _decimal_text(update.quantity.value),
                _optional_decimal(update.average_entry),
                _decimal_text(update.realized_pnl),
                _decimal_text(update.accumulated_fee),
                _decimal_text(update.engaged_notional.value),
                update.sync_state,
                new_version,
                update.updated_at_ms,
                key.trading_account_id.value,
                key.category.value,
                key.symbol.value,
                key.position_idx,
                current_version,
            ),
        )
        if cursor.rowcount != 1:
            raise ConcurrentUpdate("projection changed concurrently")

    def _execution_row(self, key: ExecutionDedupKey) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT * FROM executions
            WHERE trading_account_id = ? AND category = ? AND exec_id = ?
            """,
            (key.trading_account_id.value, key.category.value, key.exec_id.value),
        ).fetchone()

    def get_execution(self, key: ExecutionDedupKey) -> Execution | None:
        self._assert_owner()
        row = self._execution_row(key)
        return _execution_from_row(row) if row is not None else None

    def load_executions(self) -> tuple[Execution, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT * FROM executions
            ORDER BY exchange_timestamp_ms, trading_account_id, category, exec_id
            """
        )
        return tuple(_execution_from_row(row) for row in rows)

    def load_executions_for_symbol(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> tuple[Execution, ...]:
        """Symbol-scoped fill history, oldest first, for lot reconstruction.

        ``ORDER BY exchange_timestamp_ms, exec_id`` gives a deterministic read
        order -- loading every account's executions to find one symbol's lot
        would not. ``exec_id`` is only that tie-breaker, not proof of actual
        execution order: ``robot_flat_closure.prove_flat_closure`` requires
        ``exchange_timestamp_ms`` itself to be strictly increasing and fails
        closed on any tied timestamp rather than trusting this lexical order.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT * FROM executions
            WHERE trading_account_id = ? AND symbol = ?
            ORDER BY exchange_timestamp_ms, exec_id
            """,
            (trading_account_id.value, symbol.value),
        )
        return tuple(_execution_from_row(row) for row in rows)

    def load_executions_for_order(
        self, trading_account_id: TradingAccountId, order_id: OrderId,
    ) -> tuple[Execution, ...]:
        """Immutable execution evidence for one exact durable order identity."""

        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT * FROM executions
            WHERE trading_account_id = ? AND order_id = ?
            ORDER BY exchange_timestamp_ms, exec_id
            """,
            (trading_account_id.value, order_id.value),
        )
        return tuple(_execution_from_row(row) for row in rows)

    def get_position_projection(
        self, key: PositionKey
    ) -> PositionProjectionRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """
            SELECT * FROM position_projections
            WHERE trading_account_id = ? AND category = ? AND symbol = ? AND position_idx = ?
            """,
            (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
        ).fetchone()
        return _projection_from_row(row) if row is not None else None

    def load_open_position_projections(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[PositionProjectionRecord, ...]:
        """Return one-way open net positions for exactly one account."""

        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT * FROM position_projections
            WHERE trading_account_id = ? AND category = ? AND position_idx = 0
            ORDER BY symbol
            """,
            (trading_account_id.value, Category.LINEAR.value),
        )
        projections = tuple(_projection_from_row(row) for row in rows)
        return tuple(
            item for item in projections
            if item.side is not PositionSide.FLAT and item.quantity.value > 0
        )

    def begin_reconciliation(
        self,
        position_key: PositionKey,
        *,
        generation: int,
        exchange_snapshot_at_ms: int,
        exchange_sequence: int | None,
        started_at_ms: int,
        expected_version: int | None,
        updated_at_ms: int,
    ) -> ReconciliationCheckpointRecord:
        """Durably mark a supplied scope/generation as unfinished recovery work."""

        if generation < 1:
            raise ValueError("reconciliation generation must be positive")
        if exchange_snapshot_at_ms < 0:
            raise ValueError("exchange snapshot timestamp must not be negative")
        if exchange_sequence is not None and exchange_sequence < 0:
            raise ValueError("exchange sequence must not be negative")
        if started_at_ms < 0 or updated_at_ms < started_at_ms:
            raise ValueError("reconciliation timestamps are invalid")
        if expected_version is not None and expected_version < 1:
            raise ValueError("checkpoint expected version must be positive")

        key = position_key
        with self._transaction():
            existing = self._connection.execute(
                """
                SELECT generation, version FROM reconciliation_checkpoints
                WHERE trading_account_id = ? AND category = ? AND symbol = ?
                  AND position_idx = ?
                """,
                (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
            ).fetchone()
            if existing is None:
                if expected_version is not None:
                    raise ConcurrentUpdate("checkpoint expected to exist")
                self._connection.execute(
                    """
                    INSERT INTO reconciliation_checkpoints (
                        trading_account_id, category, symbol, position_idx,
                        generation, outcome, exchange_snapshot_at_ms, exchange_sequence,
                        started_at_ms, completed_at_ms, version, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, 'in_progress', ?, ?, ?, NULL, 1, ?)
                    """,
                    (
                        key.trading_account_id.value,
                        key.category.value,
                        key.symbol.value,
                        key.position_idx,
                        generation,
                        exchange_snapshot_at_ms,
                        exchange_sequence,
                        started_at_ms,
                        updated_at_ms,
                    ),
                )
            else:
                current_generation = int(existing["generation"])
                current_version = int(existing["version"])
                if expected_version != current_version:
                    raise ConcurrentUpdate("checkpoint version no longer matches")
                if generation <= current_generation:
                    raise ConcurrentUpdate("reconciliation generation is stale")
                cursor = self._connection.execute(
                    """
                    UPDATE reconciliation_checkpoints
                    SET generation = ?, outcome = 'in_progress',
                        exchange_snapshot_at_ms = ?, exchange_sequence = ?,
                        started_at_ms = ?, completed_at_ms = NULL,
                        version = ?, updated_at_ms = ?
                    WHERE trading_account_id = ? AND category = ? AND symbol = ?
                      AND position_idx = ? AND generation = ? AND version = ?
                    """,
                    (
                        generation,
                        exchange_snapshot_at_ms,
                        exchange_sequence,
                        started_at_ms,
                        current_version + 1,
                        updated_at_ms,
                        key.trading_account_id.value,
                        key.category.value,
                        key.symbol.value,
                        key.position_idx,
                        current_generation,
                        current_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentUpdate("checkpoint changed concurrently")

        record = self.get_reconciliation_checkpoint(position_key)
        if record is None:
            raise PersistenceError("committed checkpoint disappeared")
        return record

    def commit_authoritative_position_snapshot(
        self,
        projection: PositionProjectionUpdate,
        checkpoint: ReconciliationCheckpointUpdate,
    ) -> tuple[PositionProjectionRecord, ReconciliationCheckpointRecord]:
        """Atomically persist an application-supplied snapshot and recovery outcome."""

        if projection.position_key != checkpoint.position_key:
            raise ValueError("projection and reconciliation checkpoint scopes differ")
        if checkpoint.completed_at_ms is None:
            raise ValueError("snapshot commit requires a completed reconciliation outcome")

        key = projection.position_key
        with self._transaction():
            self._write_projection(projection)
            cursor = self._connection.execute(
                """
                UPDATE reconciliation_checkpoints
                SET outcome = ?, exchange_snapshot_at_ms = ?, exchange_sequence = ?,
                    completed_at_ms = ?, version = ?, updated_at_ms = ?
                WHERE trading_account_id = ? AND category = ? AND symbol = ?
                  AND position_idx = ? AND generation = ? AND version = ?
                  AND started_at_ms = ?
                """,
                (
                    checkpoint.outcome.strip(),
                    checkpoint.exchange_snapshot_at_ms,
                    checkpoint.exchange_sequence,
                    checkpoint.completed_at_ms,
                    checkpoint.expected_version + 1,
                    checkpoint.updated_at_ms,
                    key.trading_account_id.value,
                    key.category.value,
                    key.symbol.value,
                    key.position_idx,
                    checkpoint.generation,
                    checkpoint.expected_version,
                    checkpoint.started_at_ms,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("checkpoint generation/version no longer matches")

        projection_record = self.get_position_projection(key)
        checkpoint_record = self.get_reconciliation_checkpoint(key)
        if projection_record is None or checkpoint_record is None:
            raise PersistenceError("committed reconciliation state disappeared")
        return projection_record, checkpoint_record

    def initialize_robot_runtime_state(
        self, trading_account_id: TradingAccountId, *, updated_at_ms: int,
    ) -> RobotRuntimeStateRecord:
        self._assert_owner()
        if updated_at_ms < 0:
            raise ValueError("Robot runtime timestamp must not be negative")
        with self._transaction():
            self._connection.execute(
                """INSERT OR IGNORE INTO robot_runtime_state VALUES (?, ?, ?, NULL, 1, ?)""",
                (trading_account_id.value, "ROBOT_STOPPED", "ROBOT_STOPPED", updated_at_ms),
            )
        return self.get_robot_runtime_state(trading_account_id)  # type: ignore[return-value]

    def get_robot_runtime_state(
        self, trading_account_id: TradingAccountId,
    ) -> RobotRuntimeStateRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM robot_runtime_state WHERE trading_account_id=?",
            (trading_account_id.value,),
        ).fetchone()
        if row is None:
            return None
        return RobotRuntimeStateRecord(
            TradingAccountId(row["trading_account_id"]), row["mode"], row["recovery_status"],
            row["reason"], int(row["version"]), int(row["updated_at_ms"]),
        )

    def update_robot_runtime_state(
        self, trading_account_id: TradingAccountId, *, mode: str, recovery_status: str,
        reason: str | None, expected_version: int, updated_at_ms: int,
    ) -> RobotRuntimeStateRecord:
        self._assert_owner()
        if (
            mode not in ROBOT_MODES or recovery_status not in ROBOT_RECOVERY_STATUSES
            or (mode, recovery_status) not in ROBOT_RUNTIME_STATE_PAIRS
        ):
            raise ValueError("unsupported Robot runtime state")
        if expected_version < 1 or updated_at_ms < 0:
            raise ValueError("invalid Robot runtime revision or timestamp")
        with self._transaction():
            self._update_robot_runtime_state_locked(
                trading_account_id, mode=mode, recovery_status=recovery_status,
                reason=reason, expected_version=expected_version, updated_at_ms=updated_at_ms,
            )
        return self.get_robot_runtime_state(trading_account_id)  # type: ignore[return-value]

    def _update_robot_runtime_state_locked(
        self, trading_account_id: TradingAccountId, *, mode: str, recovery_status: str,
        reason: str | None, expected_version: int, updated_at_ms: int,
    ) -> None:
        cursor = self._connection.execute(
            """UPDATE robot_runtime_state
               SET mode=?, recovery_status=?, reason=?, version=version+1, updated_at_ms=?
               WHERE trading_account_id=? AND version=? AND updated_at_ms<=?""",
            (mode, recovery_status, reason, updated_at_ms, trading_account_id.value,
             expected_version, updated_at_ms),
        )
        if cursor.rowcount != 1:
            raise ConcurrentUpdate("Robot runtime state changed or timestamp regressed")

    def initialize_robot_autopilot_state(
        self, trading_account_id: TradingAccountId, *, updated_at_ms: int,
    ) -> RobotAutopilotStateRecord:
        self._assert_owner()
        if updated_at_ms < 0:
            raise ValueError("Robot Autopilot timestamp must not be negative")
        with self._transaction():
            self._connection.execute(
                """INSERT OR IGNORE INTO robot_autopilot_state VALUES (?, 'OFF', NULL, 1, ?)""",
                (trading_account_id.value, updated_at_ms),
            )
        return self.get_robot_autopilot_state(trading_account_id)  # type: ignore[return-value]

    def get_robot_autopilot_state(
        self, trading_account_id: TradingAccountId,
    ) -> RobotAutopilotStateRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM robot_autopilot_state WHERE trading_account_id=?",
            (trading_account_id.value,),
        ).fetchone()
        if row is None:
            return None
        return RobotAutopilotStateRecord(
            TradingAccountId(row["trading_account_id"]), row["mode"], row["reason"],
            int(row["version"]), int(row["updated_at_ms"]),
        )

    def update_robot_autopilot_state(
        self, trading_account_id: TradingAccountId, *, mode: str,
        reason: str | None = None, expected_version: int, updated_at_ms: int,
    ) -> RobotAutopilotStateRecord:
        self._assert_owner()
        if mode not in ROBOT_AUTOPILOT_MODES:
            raise ValueError("unsupported Robot Autopilot mode")
        if expected_version < 1 or updated_at_ms < 0:
            raise ValueError("invalid Robot Autopilot revision or timestamp")
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE robot_autopilot_state
                   SET mode=?, reason=?, version=version+1, updated_at_ms=?
                   WHERE trading_account_id=? AND version=? AND updated_at_ms<=?""",
                (mode, reason, updated_at_ms, trading_account_id.value,
                 expected_version, updated_at_ms),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Robot Autopilot state changed or timestamp regressed")
        return self.get_robot_autopilot_state(trading_account_id)  # type: ignore[return-value]

    @contextmanager
    def robot_admission_transaction(self) -> Iterator[None]:
        """Serialize canonical Robot admission checks and durable creation."""
        with self._transaction():
            self._robot_admission_transaction = True
            try:
                yield
            finally:
                self._robot_admission_transaction = False

    def in_robot_admission_transaction(self) -> bool:
        self._assert_owner()
        return bool(getattr(self, "_robot_admission_transaction", False))

    @contextmanager
    def autopilot_decision_transaction(self) -> Iterator[None]:
        """Serialize Autopilot snapshot, audit and optional canonical admission.

        BEGIN IMMEDIATE also excludes other SQLite connections, not only this
        store's owner thread. No change to the general trading transaction API.
        """
        with self._transaction():
            self._autopilot_transaction = True
            self._robot_admission_transaction = True
            try:
                yield
            finally:
                self._autopilot_transaction = False
                self._robot_admission_transaction = False

    def _table_columns(self, table: str) -> tuple[str, ...]:
        cache = self.__dict__.setdefault("_table_columns_cache", {})
        if table not in cache:
            cache[table] = tuple(
                row[1] for row in self._connection.execute(f"PRAGMA table_info({table})"))
        return cache[table]

    def _aggregated_rows(self, table: str, source_sql: str, params: tuple) -> list[dict]:
        """Rows of ``source_sql`` (``SELECT * FROM table ...``) as dicts, fetched as ONE row.

        P0 RUN #3: a cursor hands the GIL back on every row, so with busy threads a
        per-row read of a few hundred rows waits seconds. SQLite builds one JSON array
        instead; keys, order and INTEGER/TEXT/NULL values equal ``dict(row)``. Only for
        tables without REAL/BLOB columns.
        """
        columns = self._table_columns(table)
        fields = ", ".join(f"'{name}', {name}" for name in columns)
        text = self._connection.execute(
            f"SELECT json_group_array(json_object({fields})) FROM ({source_sql})", params,
        ).fetchone()[0]
        return json.loads(text)

    def load_paper_portfolio_rows(
        self, account: TradingAccountId, *, simulation_replay: bool = False,
    ) -> dict[str, tuple[dict, ...]]:
        """Read account-scoped facts; caller holds the decision snapshot transaction."""
        self._assert_owner()
        if (type(simulation_replay) is not bool
                or (simulation_replay and (
                    not account.value.startswith("simulation:")
                    or not account.value.removeprefix("simulation:")
                    or not self._box_account_allowed(account)))
                or (not simulation_replay and account.value != "paper")):
            raise ValueError("portfolio collector requires PAPER or explicit isolated SIMULATION")
        tables = ("paper_limit_orders", "box_order_ownership", "executions",
                  "position_projections", "trading_commands")
        return {table: tuple(self._aggregated_rows(
            table, f"SELECT * FROM {table} WHERE trading_account_id=?", (account.value,),
        )) for table in tables}

    def append_robot_auto_decision(
        self, record: RobotAutoDecisionRecord,
    ) -> tuple[RobotAutoDecisionRecord, bool]:
        self._assert_owner()
        _validate_robot_auto_decision_fields(record)
        state = self.get_robot_autopilot_state(record.trading_account_id)
        if state is None or state.mode != record.mode:
            raise PersistenceError("Robot auto decision mode does not match durable Autopilot state")
        existing = self.get_robot_auto_decision(record.decision_id)
        if existing is not None:
            if existing != record:
                raise DuplicateIdentity("Robot auto decision identity conflicts with durable audit")
            return existing, False
        context = nullcontext() if getattr(self, "_autopilot_transaction", False) else self._transaction()
        with context:
            try:
                self._connection.execute(_AUTO_DECISION_INSERT, _auto_decision_values(record))
            except sqlite3.IntegrityError as exc:
                raise DuplicateIdentity("Robot auto decision identity conflicts with durable audit") from exc
        persisted = self.get_robot_auto_decision(record.decision_id)
        if persisted is None:
            raise PersistenceError("Robot auto decision disappeared after commit")
        return persisted, True

    def get_robot_auto_decision(self, decision_id: str) -> RobotAutoDecisionRecord | None:
        self._assert_owner()
        if not isinstance(decision_id, str) or not decision_id.strip():
            raise ValueError("decision_id must be non-empty")
        row = self._connection.execute(
            "SELECT * FROM robot_auto_decisions WHERE decision_id=?",
            (decision_id.strip(),),
        ).fetchone()
        return _robot_auto_decision_from_row(row) if row is not None else None

    def load_robot_auto_decision_heads(
        self, trading_account_id: TradingAccountId, *, keep_mode: str, keep_outcome: str,
    ) -> tuple[RobotAutoDecisionRecord, ...]:
        """A6 read set without the full audit history, in audit order.

        The first and the latest decision of every (candidate_ref, source_identity,
        mode, policy_version) idea plus every ``keep_mode``/``keep_outcome`` decision.
        For per-idea latest lookups, first-arrival order of ideas and the SHADOW ALLOW
        reservations this is the same as ``load_robot_auto_decisions``; it is not a
        replacement for audit counts (see ``count_robot_auto_decisions``).
        """
        self._assert_owner()
        account = trading_account_id.value
        # The outer read is by primary key (decision_id is unique); the account filter
        # lives in the subqueries, which only touch the covering heads index. The rows
        # arrive as one aggregated row and are put in audit order here.
        rows = self._aggregated_rows(
            "robot_auto_decisions",
            """SELECT * FROM robot_auto_decisions
               WHERE decision_id IN (
                   SELECT decision_id FROM (
                       SELECT decision_id,
                              ROW_NUMBER() OVER idea_first AS first_rank,
                              ROW_NUMBER() OVER idea_last AS last_rank
                       FROM robot_auto_decisions WHERE trading_account_id=?
                       WINDOW idea_first AS (
                                  PARTITION BY candidate_ref, source_identity, mode, policy_version
                                  ORDER BY evaluated_at_ms, decision_id),
                              idea_last AS (
                                  PARTITION BY candidate_ref, source_identity, mode, policy_version
                                  ORDER BY evaluated_at_ms DESC, decision_id DESC))
                   WHERE first_rank=1 OR last_rank=1
                   UNION
                   SELECT decision_id FROM robot_auto_decisions
                   WHERE trading_account_id=? AND mode=? AND outcome=?)""",
            (account, account, keep_mode, keep_outcome),
        )
        # Same order as ORDER BY evaluated_at_ms, decision_id (BINARY = code-point order).
        rows.sort(key=lambda row: (row["evaluated_at_ms"], row["decision_id"]))
        return tuple(_robot_auto_decision_from_row(row) for row in rows)

    @classmethod
    def open_reader(cls, path: str | Path, *, busy_timeout_ms: int = 5000) -> "SQLiteStore":
        """A read-only connection owned by the CALLING thread (A6 SHADOW snapshot reads).

        Never writes: no schema validation, no index creation, ``query_only``. Meant for
        short-lived use on a caller thread beside the owner's writer; it never takes the
        write lock, and a ``read_snapshot()`` never blocks the owner's writes (WAL).
        """
        database_path = Path(path)
        if not str(database_path):
            raise ValueError("an explicit database path is required")
        connection = sqlite3.connect(
            database_path, timeout=busy_timeout_ms / 1000, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            connection.execute("PRAGMA query_only = ON")
            return cls(connection, database_path, busy_timeout_ms)
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """One consistent WAL read snapshot (deferred BEGIN); never holds the write lock."""
        self._assert_owner()
        self._connection.execute("BEGIN")
        try:
            yield
        finally:
            self._connection.execute("ROLLBACK")

    def shadow_commit_markers(self, trading_account_id: TradingAccountId) -> tuple:
        """Autopilot state, Robot runtime state and audit tail: the O(1) commit-time freshness check."""
        self._assert_owner()
        return tuple(self._connection.execute(
            _SHADOW_COMMIT_MARKERS_SQL, {"a": trading_account_id.value}).fetchone())

    def shadow_full_markers(self, trading_account_id: TradingAccountId) -> tuple:
        """Markers of every input of the SHADOW facts, in one statement."""
        self._assert_owner()
        return tuple(self._connection.execute(
            _SHADOW_FULL_MARKERS_SQL, {"a": trading_account_id.value}).fetchone())

    def append_robot_auto_decisions_committed(
        self, records: Iterable["RobotAutoDecisionRecord"], *, expected: tuple, lock_wait_ms: int,
    ) -> int:
        """Bounded owner commit of at most two SHADOW audit rows computed off the owner thread.

        Same field invariants as ``append_robot_auto_decision`` (shared validation), same
        identity rules (an equal row is skipped, a conflicting id aborts the whole chunk).
        Fails closed with nothing written: ``ShadowCommitBusy`` if the write lock is not
        obtained within ``lock_wait_ms``; ``ShadowCommitStale`` if the Autopilot state, Robot
        runtime state or audit tail differ from ``expected`` (the durable mode check of the
        standard append is part of the Autopilot marker). SHADOW only; PAPER_AUTO keeps the
        standard path. Returns the number of rows inserted.
        """
        self._assert_owner()
        rows = tuple(records)
        if not rows or len(rows) > SHADOW_COMMIT_MAX_ROWS:
            raise ValueError(f"a SHADOW commit takes 1..{SHADOW_COMMIT_MAX_ROWS} decisions")
        account = rows[0].trading_account_id
        for record in rows:
            _validate_robot_auto_decision_fields(record)
            if record.mode != "SHADOW" or record.trading_account_id != account:
                raise ValueError("a bounded SHADOW commit takes SHADOW decisions of one account")
        self._connection.execute(f"PRAGMA busy_timeout = {int(lock_wait_ms)}")
        try:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise ShadowCommitBusy("the write lock was not obtained within the commit wait") from exc
        finally:
            self._connection.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
        try:
            markers = self.shadow_commit_markers(account)
            if markers != expected or json.loads(markers[0])[2] != "SHADOW":
                raise ShadowCommitStale("Autopilot/Robot state or the audit tail changed")
            inserted = 0
            for record in rows:
                try:
                    cursor = self._connection.execute(
                        _AUTO_DECISION_INSERT.replace("INSERT INTO", "INSERT OR IGNORE INTO"),
                        _auto_decision_values(record))
                except sqlite3.IntegrityError as exc:
                    raise DuplicateIdentity(
                        "Robot auto decision identity conflicts with durable audit") from exc
                if cursor.rowcount == 1:
                    inserted += 1
                    continue
                existing = self.get_robot_auto_decision(record.decision_id)
                if existing != record:
                    raise DuplicateIdentity("Robot auto decision identity conflicts with durable audit")
            # Each row is proven inside this transaction: inserted (rowcount 1) or an equal
            # row already there; the standard append's re-read adds nothing before COMMIT.
            self._connection.execute("COMMIT")
            return inserted
        except BaseException:
            if self._connection.in_transaction:
                self._connection.execute("ROLLBACK")
            raise

    def load_robot_auto_decisions_for_admission(
        self, trading_account_id: TradingAccountId, *, candidate_ref: str,
        source_identity: str, policy_version: str, business_date_msk: str,
    ) -> tuple[RobotAutoDecisionRecord, ...]:
        """PAPER_AUTO read set, inside the caller's admission transaction.

        Unlike A6 heads, no first-arrival ordering or other ideas' latest rows are
        needed. Keep the current idea's latest decision, every SHADOW ALLOW used
        by the portfolio, and the latest informative same-day PAPER_AUTO latch.
        A6 heads alone can lose a latch between an idea's first/latest rows.
        Null/missing latches carry no information; malformed non-null values are
        retained so _previous_latch still raises. Audit sequence uses COUNT(*).
        """
        self._assert_owner()
        account = trading_account_id.value
        rows = self._aggregated_rows(
            "robot_auto_decisions",
            """SELECT * FROM robot_auto_decisions WHERE decision_id IN (
                   SELECT decision_id FROM (
                       SELECT decision_id FROM robot_auto_decisions
                       WHERE trading_account_id=? AND candidate_ref=?
                         AND source_identity=? AND mode='PAPER_AUTO' AND policy_version=?
                       ORDER BY evaluated_at_ms DESC, decision_id DESC LIMIT 1)
                   UNION
                   SELECT decision_id FROM robot_auto_decisions
                   WHERE trading_account_id=? AND mode='SHADOW' AND outcome='ALLOW'
                   UNION
                   SELECT decision_id FROM (
                       SELECT decision_id FROM robot_auto_decisions
                       WHERE trading_account_id=? AND mode='PAPER_AUTO'
                         AND json_type(facts_json, '$.daily_loss_gate')='object'
                         AND json_extract(facts_json, '$.daily_loss_gate.business_date_msk')=?
                         AND json_type(facts_json, '$.daily_loss_gate.latched') != 'null'
                       ORDER BY evaluated_at_ms DESC, decision_id DESC LIMIT 1))""",
            (account, candidate_ref, source_identity, policy_version,
             account, account, business_date_msk),
        )
        rows.sort(key=lambda row: (row["evaluated_at_ms"], row["decision_id"]))
        return tuple(_robot_auto_decision_from_row(row) for row in rows)

    def summarize_recent_robot_auto_decisions(
        self, trading_account_id: TradingAccountId, *, since_ms: int,
        until_ms: int, limit: int = 1000,
        include_reentry_breakdown: bool = False, pattern: str | None = None,
    ) -> dict[str, object]:
        """Bounded observation, never an admission input or a full audit count.

        Default: read only small audit headers. The optional breakdown extracts
        one allowlisted reason from sampled PAPER_AUTO WAIT rows, never raw
        facts_json or complete decision records. The half-open interval is
        [since_ms, until_ms). When truncated, counts describe only the latest
        sampled rows; callers must not interpret them as interval totals.
        """
        self._assert_owner()
        if (trading_account_id.value != "paper"
                or type(since_ms) is not int or type(until_ms) is not int
                or not 0 <= since_ms < until_ms <= 2**63 - 1
                or until_ms - since_ms > 86_400_000
                or type(limit) is not int or not 1 <= limit <= 2000
                or type(include_reentry_breakdown) is not bool
                or (pattern is not None and pattern != 'IKIGAI_BOX')):
            raise ValueError("invalid bounded PAPER admission observation")
        # Fixed projections only; never interpolate caller-controlled text.
        columns = "evaluated_at_ms, mode, outcome, reason_code"
        if include_reentry_breakdown:
            columns += """, pattern,
                CASE WHEN mode='PAPER_AUTO' AND outcome='WAIT'
                    AND reason_code='REENTRY_THESIS_UNPROVEN'
                    THEN CASE WHEN json_valid(facts_json)
                        THEN CASE WHEN json_type(facts_json, '$.reentry_blocker')='text'
                            THEN json_extract(facts_json, '$.reentry_blocker') END
                    END END AS reentry_blocker"""
        rows = self._connection.execute(
            f"""SELECT {columns}
               FROM robot_auto_decisions
               WHERE trading_account_id=? AND evaluated_at_ms>=? AND evaluated_at_ms<?
               {"AND pattern=?" if pattern is not None else ""}
               ORDER BY evaluated_at_ms DESC, decision_id DESC LIMIT ?""",
            (trading_account_id.value, since_ms, until_ms, *([pattern] if pattern is not None else []), limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        rows = rows[:limit]
        counts: dict[tuple[str, str, str], int] = {}
        for row in rows:
            key = (row["mode"], row["outcome"], row["reason_code"])
            counts[key] = counts.get(key, 0) + 1
        summary = {
            "since_ms": since_ms, "until_ms": until_ms,
            "sample_count": len(rows), "truncated": truncated,
            "oldest_sample_ms": rows[-1]["evaluated_at_ms"] if rows else None,
            "latest_sample_ms": rows[0]["evaluated_at_ms"] if rows else None,
            "counts": [
                {"mode": mode, "outcome": outcome, "reason_code": reason, "count": count}
                for (mode, outcome, reason), count in sorted(counts.items())
            ],
        }
        if include_reentry_breakdown:
            # Closed output vocabulary: legacy, malformed and unrecognized
            # detail is UNKNOWN, never an inferred cause or raw error text.
            known = {
                "CAMPAIGN_ORIGIN_MISSING", "CONFIRMATION_NOT_POST_CLOSE",
                "LAST_ATTEMPT_TRADE_UNPROVEN", "LAST_TRADE_UNCLOSED",
                "STOP_EXECUTION_UNPROVEN", "FROZEN_LINEAGE_UNPROVEN",
                "CAMPAIGN_ATTEMPTS_EXHAUSTED", "PRIOR_EXIT_NOT_ELIGIBLE",
                "PRIOR_TRADE_UNRESOLVED", "UNLINKED_TRADE_AFTER_CAMPAIGN",
                "UNLINKED_PRIOR_TRADE", "SOURCE_UNVERIFIED",
                "CANDIDATE_PROOF_UNAVAILABLE", "UNCLASSIFIED",
            }
            breakdown: dict[tuple[str, str], int] = {}
            for row in rows:
                if (row["mode"], row["outcome"], row["reason_code"]) != (
                    "PAPER_AUTO", "WAIT", "REENTRY_THESIS_UNPROVEN",
                ):
                    continue
                detail = row["reentry_blocker"]
                key = (row["pattern"], detail if detail in known else "UNKNOWN")
                breakdown[key] = breakdown.get(key, 0) + 1
            summary["reentry_breakdown"] = [
                {"pattern": pattern, "blocker": blocker, "count": count}
                for (pattern, blocker), count in sorted(breakdown.items())
            ]
        return summary

    def count_robot_auto_decisions(self, trading_account_id: TradingAccountId) -> int:
        self._assert_owner()
        return int(self._connection.execute(
            "SELECT COUNT(*) FROM robot_auto_decisions WHERE trading_account_id=?",
            (trading_account_id.value,),
        ).fetchone()[0])

    def load_robot_auto_decisions(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[RobotAutoDecisionRecord, ...]:
        self._assert_owner()
        # Large facts_json payloads make SQLite's filtered/ordered read expensive
        # on the PAPER audit DB. Keep the sequential fetch and do the account
        # selection before constructing records; preserve the public audit order.
        rows = self._connection.execute(
            "SELECT * FROM robot_auto_decisions",
        ).fetchall()
        rows = [row for row in rows if row["trading_account_id"] == trading_account_id.value]
        rows.sort(key=lambda row: (row["evaluated_at_ms"], row["decision_id"]))
        return tuple(_robot_auto_decision_from_row(row) for row in rows)

    def initialize_scanner_runtime_state(
        self, trading_account_id: TradingAccountId, *, updated_at_ms: int,
    ) -> ScannerRuntimeStateRecord:
        self._assert_owner()
        if updated_at_ms < 0:
            raise ValueError("Scanner runtime timestamp must not be negative")
        with self._transaction():
            self._connection.execute(
                """INSERT OR IGNORE INTO scanner_runtime_state VALUES (?, ?, NULL, 1, ?)""",
                (trading_account_id.value, "SCANNER_STOPPED", updated_at_ms),
            )
        return self.get_scanner_runtime_state(trading_account_id)  # type: ignore[return-value]

    def get_scanner_runtime_state(
        self, trading_account_id: TradingAccountId,
    ) -> ScannerRuntimeStateRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM scanner_runtime_state WHERE trading_account_id=?",
            (trading_account_id.value,),
        ).fetchone()
        if row is None:
            return None
        return ScannerRuntimeStateRecord(
            TradingAccountId(row["trading_account_id"]), row["mode"],
            row["reason"], int(row["version"]), int(row["updated_at_ms"]),
        )

    def update_scanner_runtime_state(
        self, trading_account_id: TradingAccountId, *, mode: str,
        reason: str | None = None, expected_version: int, updated_at_ms: int,
    ) -> ScannerRuntimeStateRecord:
        self._assert_owner()
        if mode not in SCANNER_MODES:
            raise ValueError("unsupported Scanner runtime mode")
        if expected_version < 1 or updated_at_ms < 0:
            raise ValueError("invalid Scanner runtime revision or timestamp")
        with self._transaction():
            self._update_scanner_runtime_state_locked(
                trading_account_id, mode=mode, reason=reason,
                expected_version=expected_version, updated_at_ms=updated_at_ms,
            )
        return self.get_scanner_runtime_state(trading_account_id)  # type: ignore[return-value]

    def _update_scanner_runtime_state_locked(
        self, trading_account_id: TradingAccountId, *, mode: str, reason: str | None,
        expected_version: int, updated_at_ms: int,
    ) -> None:
        cursor = self._connection.execute(
            """UPDATE scanner_runtime_state
               SET mode=?, reason=?, version=version+1, updated_at_ms=?
               WHERE trading_account_id=? AND version=? AND updated_at_ms<=?""",
            (mode, reason, updated_at_ms, trading_account_id.value,
             expected_version, updated_at_ms),
        )
        if cursor.rowcount != 1:
            raise ConcurrentUpdate("Scanner runtime state changed or timestamp regressed")

    def _box_ownership_candidate(self, candidate_id: str) -> RobotCandidateRecord:
        candidate = self.get_robot_candidate(candidate_id)
        if (candidate is None or candidate.status != "BOX_PLAN_ONLY"
                or not self._box_account_allowed(candidate.trading_account_id)
                or candidate.signal_snapshot["identity"]["market"] != "linear"):
            raise PersistenceError("a frozen first-attempt PAPER linear Box plan is required")
        return candidate

    def begin_box_attempt_ownership(self, candidate_id: str) -> bool:
        """Attest a FLAT baseline, never admit a plan or mutate a trade.

        The journal is the only fill store. Its baseline digest and the position
        version allow later proof to reject missing/late evidence and mutations.
        A never-traded symbol (no projection row) is attested with the pristine
        marker, proven later as virtual version 0 (see box_ownership).
        """
        from terminal.paper.box_ownership import (
            LEGACY_UNSYNCED_STATE, PRISTINE_BASELINE_TIME_MS, PRISTINE_BASELINE_VERSION,
            journal_hash, legacy_flat_row_is_provably_clean,
        )

        # Reuse the canonical Admission writer when the caller must commit
        # intent, ownership and the actual order as one atomic operation.
        context = (nullcontext() if self.in_robot_admission_transaction()
                   else self._transaction())
        with context:
            candidate = self._box_ownership_candidate(candidate_id)
            if self._connection.execute(
                "SELECT 1 FROM box_attempt_ownership WHERE candidate_id=?", (candidate_id,),
            ).fetchone():
                return False
            key = PositionKey(candidate.trading_account_id, Category.LINEAR, candidate.symbol, 0)
            position = self.get_position_projection(key)
            fills = self.load_executions_for_symbol(candidate.trading_account_id, candidate.symbol)
            if position is None:
                self._require_pristine_box_symbol(candidate, fills)
                baseline_version, baseline_time_ms = PRISTINE_BASELINE_VERSION, PRISTINE_BASELINE_TIME_MS
            else:
                net = sum((f.quantity.value if f.side is OrderSide.BUY else -f.quantity.value
                           for f in fills), Decimal(0))
                # A pre-9f64db3 FLAT row still labelled unsynced is accepted only when its
                # own journal proves it clean and the symbol is quiet; it is never rewritten.
                legacy_clean = (
                    position.sync_state == LEGACY_UNSYNCED_STATE
                    and legacy_flat_row_is_provably_clean(position, fills)
                    and self._symbol_is_quiet_for_legacy_flat_box(candidate)
                )
                # updated_at_ms > 0 keeps a real FLAT baseline distinct from the pristine marker.
                if ((position.sync_state != "synced" and not legacy_clean)
                        or position.updated_at_ms <= 0
                        or position.side is not PositionSide.FLAT or position.quantity.value != 0
                        or position.average_entry is not None or net != 0
                        or any(f.exchange_timestamp_ms > position.updated_at_ms for f in fills)):
                    raise PersistenceError("Box ownership requires reconciled FLAT position and journal")
                baseline_version, baseline_time_ms = position.version, position.updated_at_ms
            self._connection.execute(
                "INSERT INTO box_attempt_ownership VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
                (candidate_id, candidate.trading_account_id.value,
                 candidate.symbol.value, baseline_version, baseline_time_ms,
                 len(fills), journal_hash(fills)),
            )
        return True

    def _symbol_is_quiet_for_legacy_flat_box(self, candidate: RobotCandidateRecord) -> bool:
        """No command, order, protection or Robot state is still live on the symbol.

        Command states outside the terminal list count as in flight, so an unknown
        or new state fails closed.
        """
        account, symbol = candidate.trading_account_id.value, candidate.symbol.value

        def present(sql: str) -> bool:
            return self._connection.execute(sql, (account, symbol)).fetchone() is not None

        return not (
            present("SELECT 1 FROM trading_commands WHERE trading_account_id=? AND symbol=? "
                    "AND current_state NOT IN ('filled', 'cancelled', 'rejected', 'failed')")
            or present("SELECT 1 FROM paper_limit_orders WHERE trading_account_id=? AND symbol=? "
                       "AND status NOT IN ('filled', 'cancelled')")
            or present("SELECT 1 FROM protection_projections WHERE trading_account_id=? AND symbol=?")
            or present("SELECT 1 FROM paper_protection_obligations WHERE trading_account_id=? "
                       "AND symbol=? AND status != 'RESOLVED'")
            or present("SELECT 1 FROM robot_trades WHERE trading_account_id=? AND symbol=? "
                       "AND exit_time_ms IS NULL")
            or present("SELECT 1 FROM robot_candidates WHERE trading_account_id=? AND symbol=? "
                       "AND status='OPEN'")
        )

    def _require_pristine_box_symbol(self, candidate: RobotCandidateRecord, fills) -> None:
        """Prove a missing projection means "never traded", not lost state.

        Any execution, other Box baseline, live order/command, protection or open
        Robot exposure on the symbol makes the missing row ambiguous.
        """
        account, symbol = candidate.trading_account_id.value, candidate.symbol.value

        def present(sql: str) -> bool:
            return self._connection.execute(sql, (account, symbol)).fetchone() is not None

        if (
            fills
            or present("SELECT 1 FROM box_attempt_ownership WHERE trading_account_id=? AND symbol=?")
            or present("SELECT 1 FROM paper_limit_orders WHERE trading_account_id=? AND symbol=? "
                       "AND status != 'cancelled'")
            or present("SELECT 1 FROM trading_commands WHERE trading_account_id=? AND symbol=? "
                       "AND current_state NOT IN ('cancelled', 'rejected', 'failed')")
            or present("SELECT 1 FROM protection_projections WHERE trading_account_id=? AND symbol=?")
            or present("SELECT 1 FROM robot_trades WHERE trading_account_id=? AND symbol=? "
                       "AND exit_time_ms IS NULL")
            or present("SELECT 1 FROM robot_candidates WHERE trading_account_id=? AND symbol=? "
                       "AND status='OPEN'")
        ):
            raise PersistenceError("Box ownership requires reconciled FLAT position and journal")

    def _reserve_box_order_identity(
        self, candidate_id: str, *, order_id: OrderId, role: str, slot: int,
    ) -> bool:
        if (role not in {"ENTRY", "EXIT"} or type(slot) is not int
                or slot not in (range(1, 5) if role == "ENTRY" else range(5))):
            raise ValueError("invalid Box order role/slot")
        candidate = self._box_ownership_candidate(candidate_id)
        if self._connection.execute(
            "SELECT 1 FROM box_attempt_ownership WHERE candidate_id=?", (candidate_id,),
        ).fetchone() is None:
            raise PersistenceError("Box ownership baseline is missing")
        existing = self._connection.execute(
            "SELECT * FROM box_order_ownership WHERE trading_account_id=? AND order_id=?",
            (candidate.trading_account_id.value, order_id.value),
        ).fetchone()
        if existing is not None:
            if (existing["candidate_id"], existing["role"], existing["slot"]) != (candidate_id, role, slot):
                raise DuplicateIdentity("Box order already belongs to another owner or role")
            return False
        # Prove current ownership before reserving additional identities.
        self._prove_box_owned_position(candidate_id)
        if (self._connection.execute("SELECT 1 FROM executions WHERE order_id=?", (order_id.value,)).fetchone()
                or self._connection.execute("SELECT 1 FROM paper_limit_orders WHERE order_id=?", (order_id.value,)).fetchone()
                or self._connection.execute(
                    "SELECT 1 FROM trading_commands WHERE exchange_order_id=? OR order_link_id=?",
                    (order_id.value, order_id.value),
                ).fetchone()):
            raise DuplicateIdentity("cannot adopt a pre-existing order or execution into Box ownership")
        try:
            self._connection.execute(
                "INSERT INTO box_order_ownership VALUES (?, ?, ?, ?, ?)",
                (candidate.trading_account_id.value, order_id.value,
                 candidate_id, role, slot),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateIdentity("Box grid slot already has a durable order identity") from exc
        return True

    def load_box_order_ownership(
        self, candidate_id: str,
    ) -> tuple[BoxOrderOwnershipRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            "SELECT order_id, candidate_id, role, slot "
            "FROM box_order_ownership WHERE candidate_id=? "
            "ORDER BY CASE role WHEN 'ENTRY' THEN 0 ELSE 1 END, slot, order_id",
            (candidate_id,),
        ).fetchall()
        result = [
            BoxOrderOwnershipRecord(
                OrderId(row["order_id"]), row["candidate_id"], row["role"], row["slot"],
            )
            for row in rows
        ]
        successor = self._box_latched_stop_shadow_owner(candidate_id)
        if successor is not None:
            result.append(BoxOrderOwnershipRecord(
                OrderId(successor["order_id"]), successor["candidate_id"],
                successor["role"], successor["slot"],
            ))
        return tuple(result)

    def reserve_box_order_identity(
        self, candidate_id: str, *, order_id: OrderId, role: str, slot: int,
    ) -> bool:
        """Bind an exact future order ID BEFORE submission or fill ingestion.

        ENTRY slots 1..4 are the frozen first grid. EXIT 1..4 are slice exits;
        EXIT 0 is an aggregate close. One identity per slot: no replenishment
        lifecycle or submission is implemented here. Existing orders cannot be
        adopted retrospectively, including an unfilled foreign order.
        """
        self._assert_owner()
        with self._transaction():
            return self._reserve_box_order_identity(
                candidate_id, order_id=order_id, role=role, slot=slot,
            )

    def prove_box_never_started_flat(self, candidate_id: str) -> bool:
        """Strict read-only evidence for a Box attempt never admitted to execution.

        Absence of a baseline alone is insufficient: refuse if any ownership,
        active order, fill or actual exposure exists. Never synthesize ownership.
        """
        self._assert_owner()
        with self._transaction():
            candidate = self._box_ownership_candidate(candidate_id)
            baseline = self._connection.execute(
                "SELECT 1 FROM box_attempt_ownership WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            if baseline is not None:
                return False
            if self.load_box_order_ownership(candidate_id):
                return False
            if self.load_active_paper_limits(
                candidate.trading_account_id, candidate.symbol,
            ):
                return False
            if any(
                command.trading_account_id == candidate.trading_account_id
                and command.symbol == candidate.symbol
                for command in self.load_unfinished_commands()
            ):
                return False
            # Symbol history from before this immutable plan existed cannot
            # belong to this attempt. Any fill at or after plan creation is
            # ambiguous without ownership and therefore still fails closed.
            if any(
                execution.exchange_timestamp_ms >= candidate.updated_at_ms
                for execution in self.load_executions_for_symbol(
                    candidate.trading_account_id, candidate.symbol,
                )
            ):
                return False
            position = self.get_position_projection(PositionKey(
                candidate.trading_account_id, Category.LINEAR, candidate.symbol, 0,
            ))
            return position is None or (
                position.side is PositionSide.FLAT
                and position.quantity.value == 0
            )

    def prove_box_owned_position(self, candidate_id: str):
        """Read one consistent journal/ownership/position view; no runtime action."""
        self._assert_owner()
        if self._connection.in_transaction:
            # Admission already owns its snapshot. A nested BEGIN IMMEDIATE
            # would fail and poison portfolio attestation for unrelated ideas.
            return self._prove_box_owned_position(candidate_id)
        with self.read_snapshot():
            return self._prove_box_owned_position(candidate_id)

    def _box_latched_stop_shadow_owner(
        self, source_candidate_id: str,
    ) -> dict[str, object] | None:
        """Read-only attribution for a latched STOP superseding unused EXIT-0.

        Immutable Box ownership and the original abandoned reservation remain
        untouched. A second EXIT-0 *execution identity* is accepted only when
        it is already the durable STOP obligation of this Box's sole open Robot
        trade, and the earlier reserved manual close demonstrably never made
        it into any order, command or execution journal. The STOP obligation
        is the durable, unique successor record (not mutable runtime state).
        """
        original = self._connection.execute(
            """SELECT order_id FROM box_order_ownership
               WHERE candidate_id=? AND role='EXIT' AND slot=0""",
            (source_candidate_id,),
        ).fetchone()
        if original is None:
            return None
        trade_row = self._connection.execute(
            """SELECT t.trade_id, t.candidate_id, t.trading_account_id, t.symbol
               FROM robot_trades t JOIN robot_candidates c
                 ON c.candidate_id=t.candidate_id
               WHERE t.pattern='IKIGAI_BOX'
                 AND c.status IN ('OPEN', 'CLOSED')
                 AND json_extract(c.signal_snapshot_json,
                                  '$.source_box_candidate_id')=?""",
            (source_candidate_id,),
        ).fetchall()
        if len(trade_row) != 1:
            return None
        trade = trade_row[0]
        obligation = self._connection.execute(
            """SELECT obligation_id, order_id, status, winning_leg FROM
               paper_protection_obligations
               WHERE trade_id=? AND trading_account_id=? AND symbol=?""",
            (trade["trade_id"], trade["trading_account_id"], trade["symbol"]),
        ).fetchone()
        if (
            obligation is None or obligation["status"] not in
            ("TRIGGERED", "DISPATCHING", "RESOLVED")
            or obligation["winning_leg"] not in
            ("STOP", "TAKE", "EMERGENCY_CLOSE")
            or obligation["order_id"] == original["order_id"]
        ):
            return None
        candidate = self.get_robot_candidate(trade["candidate_id"])
        execution = (candidate.robot_state or {}).get("execution") or {}
        intent = execution.get("box_manual_close_intent")
        if (
            not isinstance(intent, dict)
            or intent.get("order_id") != original["order_id"]
            or intent.get("slot") != 0
            or not isinstance(intent.get("command_id"), str)
            or not isinstance(intent.get("order_link_id"), str)
            or not intent["command_id"] or not intent["order_link_id"]
        ):
            return None
        old_order_id = original["order_id"]
        if (
            self._connection.execute(
                """SELECT 1 FROM trading_commands
                   WHERE command_id=? OR exchange_order_id=? OR order_link_id=?""",
                (intent["command_id"], old_order_id, intent["order_link_id"]),
            ).fetchone()
            or self._connection.execute(
                "SELECT 1 FROM executions WHERE order_id=?", (old_order_id,),
            ).fetchone()
            or self._connection.execute(
                "SELECT 1 FROM paper_limit_orders WHERE order_id=?", (old_order_id,),
            ).fetchone()
            or self._connection.execute(
                "SELECT 1 FROM box_order_ownership WHERE order_id=?",
                (obligation["order_id"],),
            ).fetchone()
        ):
            return None
        return {
            "order_id": obligation["order_id"],
            "candidate_id": source_candidate_id,
            "role": "EXIT",
            "slot": 0,
        }

    def prove_box_latched_stop_successor(
        self, source_candidate_id: str, order_id: OrderId,
    ) -> bool:
        """Proof only: do not modify/delete an immutable EXIT-0 reservation."""
        self._assert_owner()
        successor = self._box_latched_stop_shadow_owner(source_candidate_id)
        return bool(successor and successor["order_id"] == order_id.value)

    def _prove_box_owned_position(
        self, candidate_id: str, *, terminal_exit_at_ms=None,
        _terminal_ownership: tuple[BoxOrderOwnershipRecord, ...] | None = None,
    ):
        from terminal.paper.box_ownership import BoxOwnershipError, prove_box_exposure

        # The private terminal emergency proof has already read these exact
        # ownership rows (including the proven STOP successor) in this same
        # transaction. No other caller supplies rows; no cross-read cache.
        if _terminal_ownership is not None and (
                terminal_exit_at_ms is None or not self._connection.in_transaction):
            raise PersistenceError("terminal Box ownership requires the same snapshot")

        candidate = self._box_ownership_candidate(candidate_id)
        baseline = self._connection.execute(
            "SELECT * FROM box_attempt_ownership WHERE candidate_id=?", (candidate_id,),
        ).fetchone()
        if (baseline is None or baseline["symbol"] != candidate.symbol.value
                or baseline["trading_account_id"] != candidate.trading_account_id.value):
            raise BoxOwnershipError("Box ownership baseline is missing or conflicts with plan")
        if _terminal_ownership is None:
            ownership = list(self._connection.execute(
                "SELECT * FROM box_order_ownership WHERE candidate_id=?", (candidate_id,),
            ).fetchall())
            successor = self._box_latched_stop_shadow_owner(candidate_id)
            if successor is not None:
                ownership.append(successor)
        else:
            ownership = [
                {"order_id": item.order_id.value, "candidate_id": item.candidate_id,
                 "role": item.role, "slot": item.slot}
                for item in _terminal_ownership
            ]
        for owner in ownership:
            if any(fill.symbol != candidate.symbol or fill.dedup_key.category is not Category.LINEAR
                   for fill in self.load_executions_for_order(
                       candidate.trading_account_id, OrderId(owner["order_id"]))):
                raise BoxOwnershipError("owned order has foreign execution scope")
        key = PositionKey(candidate.trading_account_id, Category.LINEAR, candidate.symbol, 0)
        return prove_box_exposure(
            candidate, baseline, ownership,
            self.load_executions_for_symbol(candidate.trading_account_id, candidate.symbol),
            self.get_position_projection(key),
            terminal_exit_at_ms=terminal_exit_at_ms,
        )

    def save_box_plan_only(
        self, *, snapshot: dict[str, object], created_at_ms: int,
    ) -> tuple[RobotCandidateRecord, bool]:
        return self.save_box_plan_only_for_account(
            snapshot=snapshot,
            trading_account_id=TradingAccountId("paper"),
            created_at_ms=created_at_ms,
        )

    def save_box_plan_only_for_account(
        self, *, snapshot: dict[str, object],
        trading_account_id: TradingAccountId, created_at_ms: int,
    ) -> tuple[RobotCandidateRecord, bool]:
        """Persist an explicit frozen first-attempt plan; never calculate/admit it.

        Repeated identical snapshots return the original row. Identity excludes
        prices, calculation versions and observation time: conflicts never replan.

        The ordinary caller remains pinned to ``paper``.  Simulator callers may
        use only an explicit ``simulation:<run-id>`` account in their own SQLite
        file; no other account can use the Box plan-only persistence seam.
        """
        self._assert_owner()
        if (not isinstance(trading_account_id, TradingAccountId)
                or not self._box_account_allowed(trading_account_id)):
            raise ValueError("Box plan account must be PAPER or isolated SIMULATION")
        if type(created_at_ms) is not int or created_at_ms < 0:
            raise ValueError("invalid Box plan timestamp")
        snapshot_json, candidate_id, symbol = _canonical_box_plan(snapshot)
        digest = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        with self._transaction():
            existing = self.get_robot_candidate(candidate_id)
            if existing is not None:
                if (existing.status != "BOX_PLAN_ONLY"
                        or existing.trading_account_id != trading_account_id
                        or existing.symbol.value != symbol
                        or existing.snapshot_sha256 != digest):
                    raise DuplicateIdentity("Box formation already has a different frozen plan")
                return existing, False
            try:
                self._connection.execute(
                    "INSERT INTO robot_candidates VALUES (?, ?, ?, 'BOX_PLAN_ONLY', ?, ?, NULL, 0, NULL, ?)",
                    (candidate_id, trading_account_id.value, symbol,
                     snapshot_json, digest, created_at_ms),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateIdentity("Box plan conflicts with durable state") from exc
        return self.get_robot_candidate(candidate_id), True

    def handoff_box_plan_to_robot(
        self, source_candidate_id: str, *, symbol: Symbol,
        expected_snapshot_sha256: str, approved_at_ms: int,
        linked_mirror_parent_candidate_id: str | None = None,
        linked_mirror_parent_snapshot_sha256: str | None = None,
    ) -> tuple[RobotCandidateRecord, bool]:
        return self.handoff_box_plan_to_robot_for_account(
            source_candidate_id,
            trading_account_id=TradingAccountId("paper"), symbol=symbol,
            expected_snapshot_sha256=expected_snapshot_sha256,
            approved_at_ms=approved_at_ms,
            linked_mirror_parent_candidate_id=linked_mirror_parent_candidate_id,
            linked_mirror_parent_snapshot_sha256=linked_mirror_parent_snapshot_sha256,
        )

    def handoff_box_plan_to_robot_for_account(
        self, source_candidate_id: str, *, trading_account_id: TradingAccountId,
        symbol: Symbol, expected_snapshot_sha256: str, approved_at_ms: int,
        linked_mirror_parent_candidate_id: str | None = None,
        linked_mirror_parent_snapshot_sha256: str | None = None,
    ) -> tuple[RobotCandidateRecord, bool]:
        """Atomically persist a linked waiting candidate; never authorize execution."""
        self._assert_owner()
        if (not isinstance(trading_account_id, TradingAccountId)
                or not self._box_account_allowed(trading_account_id)):
            raise ValueError("Box handoff account must be PAPER or isolated SIMULATION")
        if type(approved_at_ms) is not int or approved_at_ms < 0:
            raise ValueError("invalid Box handoff timestamp")
        context = (nullcontext() if getattr(self, "_robot_admission_transaction", False)
                   else self._transaction())
        with context:
            source = self.get_robot_candidate(source_candidate_id)
            if source is None or source.status != "BOX_PLAN_ONLY":
                raise PersistenceError("immutable Box source plan is required")
            if source.trading_account_id != trading_account_id:
                raise DuplicateIdentity("Box handoff account conflicts with source plan")
            if source.symbol != symbol or source.snapshot_sha256 != expected_snapshot_sha256:
                raise DuplicateIdentity("Box handoff source symbol or snapshot conflicts")
            if approved_at_ms < max(source.updated_at_ms, source.signal_snapshot["decision_time_ms"]):
                raise ValueError("Box handoff predates frozen source plan")
            candidate_id = "box-robot-" + source_candidate_id.removeprefix("box-plan-")
            snapshot = {**source.signal_snapshot, "source_box_candidate_id": source_candidate_id}
            snapshot_json = _canonical_json(snapshot)
            digest = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
            existing = self.get_robot_candidate(candidate_id)
            if existing is not None:
                if (existing.status == "BOX_PLAN_ONLY"
                        or existing.trading_account_id != source.trading_account_id
                        or existing.symbol != symbol or existing.snapshot_sha256 != digest):
                    raise DuplicateIdentity("Box handoff identity conflicts with durable candidate")
                return existing, False
            state = {
                "state_version": "1.0", "phase": "BOX_ENTRY_READY",
                "pattern": "IKIGAI_BOX", "direction": snapshot["identity"]["direction"],
                "source_box_candidate_id": source_candidate_id,
                "execution_authorized": False,
            }
            if linked_mirror_parent_candidate_id is not None:
                if (
                    not linked_mirror_parent_candidate_id.strip()
                    or not isinstance(linked_mirror_parent_snapshot_sha256, str)
                    or len(linked_mirror_parent_snapshot_sha256) != 64
                ):
                    raise ValueError("invalid linked MIRROR parent identity")
                state.update({
                    "mirror_parent_candidate_id": linked_mirror_parent_candidate_id,
                    "mirror_parent_snapshot_sha256": linked_mirror_parent_snapshot_sha256,
                    "mirror_parent_direction": snapshot["identity"]["direction"],
                })
            try:
                self._connection.execute(
                    "INSERT INTO robot_candidates VALUES (?, ?, ?, 'APPROVED', ?, ?, ?, 1, ?, ?)",
                    (candidate_id, trading_account_id.value, symbol.value,
                     snapshot_json, digest,
                     _canonical_json(state), approved_at_ms, approved_at_ms),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateIdentity("Box handoff conflicts with durable state") from exc
            return self.get_robot_candidate(candidate_id), True

    def create_robot_candidate(
        self, *, candidate_id: str, trading_account_id: TradingAccountId, symbol: Symbol,
        status: str, signal_snapshot: dict[str, object], approved_at_ms: int,
        updated_at_ms: int,
    ) -> tuple[RobotCandidateRecord, bool]:
        self._assert_owner()
        if not candidate_id.strip() or status != "APPROVED":
            raise ValueError("new Robot candidate must be a named APPROVED candidate")
        if approved_at_ms < 0 or updated_at_ms < approved_at_ms:
            raise ValueError("invalid Robot candidate timestamps")
        snapshot_json = _canonical_json(signal_snapshot)
        snapshot_sha256 = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
        context = (nullcontext() if getattr(self, "_robot_admission_transaction", False)
                   else self._transaction())
        with context:
            existing = self._connection.execute(
                "SELECT * FROM robot_candidates WHERE candidate_id=?", (candidate_id,),
            ).fetchone()
            if existing is not None:
                record = _robot_candidate_from_row(existing)
                same = (
                    record.status != "BOX_PLAN_ONLY"
                    and record.trading_account_id == trading_account_id and record.symbol == symbol
                    and record.snapshot_sha256 == snapshot_sha256
                )
                if not same:
                    raise DuplicateIdentity("Robot candidate identity conflicts with durable snapshot")
                return record, False
            try:
                self._connection.execute(
                    """INSERT INTO robot_candidates VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)""",
                    (candidate_id, trading_account_id.value, symbol.value, status, snapshot_json,
                     snapshot_sha256, approved_at_ms, updated_at_ms),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateIdentity("Robot signal snapshot is already admitted") from exc
        return self.get_robot_candidate(candidate_id), True  # type: ignore[return-value]

    def _require_reentry_admission_writer(self, account: TradingAccountId) -> None:
        """All reentry reservations belong to the *existing* Robot transaction."""
        self._assert_owner()
        if not self.in_robot_admission_transaction() or not self._connection.in_transaction:
            raise PersistenceError("reentry requires canonical Robot admission transaction")
        runtime = self.get_robot_runtime_state(account)
        if runtime is None or runtime.mode != "ROBOT_RUNNING" or runtime.recovery_status != "READY":
            raise PersistenceError("Robot is not READY for a reentry reservation")

    def _prove_cancelled_initial_reservation_orders(
        self, candidate: RobotCandidateRecord, reserved_at_ms: int,
    ) -> tuple[set[str], str | None, int] | None:
        """Prove retired zero-filled Robot LIMIT ownership and cancellation.

        The caller also proves the full symbol inventory, revision accounting
        and absence of exposure/history inside the same Admission writer.
        """
        state = candidate.robot_state
        if candidate.status != "INVALIDATED" or not isinstance(state, dict):
            return None
        execution = state.get("execution")
        if not isinstance(execution, dict):
            return None
        account, symbol = candidate.trading_account_id, candidate.symbol
        pattern, phase = candidate.signal_snapshot.get("pattern"), state.get("phase")
        reason = execution.get("stopped_without_entry_reason")
        source_id = None
        create_action = None
        try:
            if pattern in ("Falling Wedge", "Rising Wedge") and phase == "RETEST_DETECTED":
                if (set(execution) != {
                        "entry_admission_version", "last_limit_index", "limit_order_id",
                        "stopped_without_entry_at_ms", "stopped_without_entry_reason"}
                        or reason not in (
                            "ENTRY_LIMIT_INACTIVE_BEFORE_FILL",
                            "ROBOT_STOPPED with unfilled resting entry LIMIT",
                            "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)",
                            "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)")):
                    return None
                retired_at = execution["stopped_without_entry_at_ms"]
                retest_index = state.get("retest_index")
                last_index = execution["last_limit_index"]
                if (type(retired_at) is not int
                        or not reserved_at_ms <= retired_at <= candidate.updated_at_ms
                        or type(retest_index) is not int or type(last_index) is not int
                        or last_index < retest_index):
                    return None
                from robot_entry_limit import _stable_client_action_id

                create_action = _stable_client_action_id(
                    candidate.candidate_id, retest_index).value
                order_ids = [execution["limit_order_id"]]
                direction = state.get("direction")
            elif pattern == "IKIGAI_BOX" and phase == "BOX_ENTRY_READY":
                if (set(execution) != {
                        "box_catchup", "box_ownership_ready", "entry_admission_version",
                        "entry_mode", "limit_order_ids", "market_order_ids", "mirror",
                        "source_box_candidate_id", "stopped_without_entry_reason"}
                        or reason != "ROBOT_STOPPED after Box pending entries were cancelled"
                        or execution["entry_mode"] != "BOX_CATCHUP"
                        or execution["box_ownership_ready"] is not True
                        or execution["market_order_ids"] != []):
                    return None
                source_id = execution["source_box_candidate_id"]
                if (not isinstance(source_id, str)
                        or source_id != candidate.signal_snapshot.get("source_box_candidate_id")):
                    return None
                source = self._box_ownership_candidate(source_id)
                if (source.trading_account_id != account or source.symbol != symbol
                        or {**source.signal_snapshot, "source_box_candidate_id": source_id}
                           != candidate.signal_snapshot):
                    return None
                plan = execution["box_catchup"]
                order_ids = execution["limit_order_ids"]
                if (not isinstance(plan, dict)
                        or plan.get("market_slots") != [] or plan.get("market_intents") != []
                        or plan.get("limit_slots") != [1, 2, 3, 4]
                        or plan.get("limit_order_ids") != order_ids
                        or not isinstance(order_ids, list) or len(order_ids) != 4
                        or not all(isinstance(oid, str) and oid for oid in order_ids)):
                    return None
                owners = self.load_box_order_ownership(source_id)
                if (len(owners) != 4 or
                        {(o.role, o.slot, o.order_id.value) for o in owners}
                        != {("ENTRY", i, oid) for i, oid in enumerate(order_ids, 1)}):
                    return None
                proof = self.prove_box_owned_position(source_id)
                if (proof.entry_quantity != 0 or proof.exit_quantity != 0
                        or proof.remaining_quantity != 0 or proof.execution_ids
                        or proof.position_version != 0):
                    return None
                retired_at = candidate.updated_at_ms
                direction = source.signal_snapshot["identity"]["direction"]
            else:
                return None
            if (direction not in ("LONG", "SHORT")
                    or not all(isinstance(oid, str) and oid for oid in order_ids)
                    or len(set(order_ids)) != len(order_ids)
                    or type(execution.get("entry_admission_version")) is not int
                    or execution["entry_admission_version"] <= 0):
                return None
            expected_side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
            revisions = 0
            for oid in order_ids:
                order = self.get_paper_limit(oid, account)
                if (order is None or order.symbol != symbol
                        or order.side is not expected_side
                        or order.status != "cancelled" or order.filled_quantity != 0
                        or order.quantity <= 0
                        or not reserved_at_ms <= order.created_at_ms <= order.updated_at_ms
                           <= retired_at):
                    return None
                marker = self._connection.execute(
                    "SELECT trading_account_id, origin, created_at_ms FROM robot_entry_orders "
                    "WHERE order_id=?", (oid,),
                ).fetchone()
                if (marker is None or marker["trading_account_id"] != account.value
                        or marker["origin"] not in ("ROBOT", "LEGACY")
                        or marker["created_at_ms"] != order.created_at_ms):
                    return None
                actions = self._connection.execute(
                    "SELECT client_action_id, operation, created_at_ms FROM paper_limit_actions "
                    "WHERE order_id=?", (oid,),
                ).fetchall()
                creates = [a for a in actions if a["operation"] == "create"]
                amends = [a for a in actions if a["operation"] == "amend"]
                if (len(creates) != 1 or len(actions) != 1 + len(amends)
                        or creates[0]["created_at_ms"] != order.created_at_ms
                        or (create_action is not None
                            and creates[0]["client_action_id"] != create_action)
                        or (source_id is not None and amends)
                        or any(not order.created_at_ms <= a["created_at_ms"] <= order.updated_at_ms
                               or not a["client_action_id"].startswith("robot-retest-reprice-")
                               for a in amends)):
                    return None
                # Cancellation stores NULL order_id: correlate the exact
                # symbol/order fingerprint to the terminal change timestamp.
                fingerprint = hashlib.sha256(
                    (symbol.value + "\x1f" + oid).encode("utf-8")).hexdigest()
                cancels = self._connection.execute(
                    "SELECT 1 FROM paper_limit_actions WHERE operation='cancel' "
                    "AND order_id IS NULL AND request_fingerprint=? AND created_at_ms=? LIMIT 2",
                    (fingerprint, order.updated_at_ms),
                ).fetchall()
                if len(cancels) != 1:
                    return None
                revisions += 2 + len(amends)
            return set(order_ids), source_id, revisions
        except (PersistenceError, KeyError, TypeError, ValueError, ArithmeticError):
            return None

    def _legacy_unfilled_retirement_receipt(
        self, candidate: RobotCandidateRecord, reserved_at_ms: int,
    ) -> bool:
        """Recognize exact historical pre-entry audit shapes, not order intents.

        Caller owns initial-attempt identity/chronology and the complete
        symbol inventory under the admission writer. Never use this alone.
        """
        state = candidate.robot_state
        if candidate.status != "INVALIDATED" or not isinstance(state, dict):
            return False
        execution = state.get("execution")
        if not isinstance(execution, dict):
            return False
        keys = set(execution)
        reason = execution.get("stopped_without_entry_reason")
        pattern, phase = candidate.signal_snapshot.get("pattern"), state.get("phase")
        stamp = execution.get("stopped_without_entry_at_ms")
        stamp_ok = (type(stamp) is int and reserved_at_ms <= stamp <= candidate.updated_at_ms)
        two_fields = {"stopped_without_entry_at_ms", "stopped_without_entry_reason"}

        # Admission catch-up marks a replay-discovered retest before any
        # submission. Frozen recovery preserves that marker when retiring
        # a proven never-traded Wedge. All symbol-ledger vetoes still apply.
        if (pattern in ("Falling Wedge", "Rising Wedge")
                and phase == "RETEST_DETECTED" and stamp_ok
                and keys == two_fields | {"entry_mode"}
                and execution["entry_mode"] == "LATE_ADMISSION_MARKET"
                and reason in (
                    "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)",
                    "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)",
                )):
            return True

        # The old L-shape retest monitor also handled standalone MIRROR.
        # This does not enable that strategy; it only reads terminal history.
        if (pattern in ("L-shape", "MIRROR") and phase == "RETEST_DETECTED"
                and keys == two_fields and stamp_ok
                and reason == "ROBOT_STOPPED before L-shape entry submission"):
            return True

        # Exact pre-submit RR rejection: the five numeric diagnostics are
        # not trading intent. Do not accept missing/unknown fields.
        if (pattern in ("L-shape", "MIRROR", "Double Top", "Double Bottom",
                        "Falling Wedge", "Rising Wedge")
                and phase == "RETEST_DETECTED" and stamp_ok
                and keys == two_fields | {"entry_rr_filter"}
                and reason == "SKIPPED_POOR_RR"):
            detail = execution["entry_rr_filter"]
            if (not isinstance(detail, dict)
                    or set(detail) != {"entry_price", "stop_price", "take_price", "rr", "min_rr"}
                    or not all(isinstance(value, str) for value in detail.values())):
                return False
            try:
                values = {key: Decimal(value) for key, value in detail.items()}
            except (InvalidOperation, ValueError, TypeError):
                return False
            return (all(value.is_finite() for value in values.values())
                    and all(values[key] > 0 for key in ("entry_price", "stop_price", "take_price", "min_rr"))
                    and values["rr"] < values["min_rr"])

        # Historical MIRROR diagnostics are not an entry authorization.
        # Only the exact observed pre-submit producer shapes qualify; the
        # caller still proves the entire symbol journal and ownership.
        if pattern == "MIRROR":
            if (phase == "L_SHAPE_INVALIDATED"
                    and keys == {"mirror_deferred_at_ms", "mirror_deferred_reason"}
                    and execution["mirror_deferred_reason"] == "mirror_error:CandleSourceUnavailable"):
                deferred_at = execution["mirror_deferred_at_ms"]
                return type(deferred_at) is int and reserved_at_ms <= deferred_at <= candidate.updated_at_ms

            if (phase == "RETEST_DETECTED" and keys == two_fields | {"mirror"}
                    and stamp_ok
                    and reason == "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid"):
                decision = execution["mirror"]
                if (not isinstance(decision, dict)
                        or set(decision) != {"strategy_id", "decision", "mode", "reason", "decided_at_ms"}
                        or decision["strategy_id"] != "MIRROR_RETEST"
                        or decision["decision"] != "BLOCKED"
                        or decision["mode"] != "STANDALONE"
                        or decision["reason"] != "mirror_formation_stop_exceeds_1p5_percent_or_invalid"):
                    return False
                decided_at = decision["decided_at_ms"]
                return type(decided_at) is int and reserved_at_ms <= decided_at <= stamp

        if pattern == "IKIGAI_BOX" and phase == "BOX_ENTRY_READY":
            native_stop = (keys == two_fields and stamp_ok
                           and reason == "ROBOT_STOPPED before Box impulse entry")
            # The existing reconciliation producer writes only the reason
            # and terminal CAS timestamp after proving never-started flat.
            never_started = (keys == {"stopped_without_entry_reason"}
                             and reason == "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT")
            # Historical reconciliation preserved the monitor's diagnostic-only
            # execution fields when it retired a never-started Box. Recognize
            # the exact observed failure receipt, not arbitrary intent fields.
            # The caller still proves the entire symbol journal and ownership.
            if (reason == "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT"
                    and keys == {"stopped_without_entry_reason", "mirror",
                                 "attempt_count", "last_attempt_at_ms",
                                 "last_execution_error", "paper_candidate_error"}):
                mirror = execution["mirror"]
                failure = execution["paper_candidate_error"]
                last_attempt = execution["last_attempt_at_ms"]
                attempts = execution["attempt_count"]
                error = "Box ownership requires reconciled FLAT position and journal"
                never_started = (
                    isinstance(mirror, dict)
                    and set(mirror) == {"strategy_id", "decision", "reason", "decided_at_ms"}
                    and mirror["strategy_id"] == "MIRROR_RETEST"
                    and mirror["decision"] == "NOT_ATTACHED"
                    and mirror["reason"] == "no_active_campaign"
                    and type(mirror["decided_at_ms"]) is int
                    and type(last_attempt) is int
                    and reserved_at_ms <= mirror["decided_at_ms"] <= last_attempt
                        <= candidate.updated_at_ms
                    and execution["last_execution_error"] == error
                    and isinstance(failure, dict)
                    and set(failure) == {"fingerprint", "consecutive"}
                    and failure["fingerprint"] == "PersistenceError:" + error
                    and type(attempts) is int
                    and type(failure["consecutive"]) is int
                    and 0 < failure["consecutive"] <= attempts
                )
            if native_stop or never_started:
                source_id = candidate.signal_snapshot.get("source_box_candidate_id")
                if not isinstance(source_id, str) or state.get("source_box_candidate_id") != source_id:
                    return False
                source = self.get_robot_candidate(source_id)
                return (source is not None and source.status == "BOX_PLAN_ONLY"
                        and source.trading_account_id == candidate.trading_account_id
                        and source.symbol == candidate.symbol
                        and source.updated_at_ms <= candidate.approved_at_ms
                        and candidate.signal_snapshot == {
                            **source.signal_snapshot, "source_box_candidate_id": source_id})
        return False

    def prove_never_submitted_initial_reservations(
        self, account: TradingAccountId, symbol: Symbol, *,
        confirmed_at_ms: int, now_ms: int, allow_proven_cancelled: bool = False,
    ) -> bool:
        """Initial-only reservation reuse, never a STOP retry or budget reset.

        Default remains strictly never-submitted. Canonical Admission may also
        request exact cancelled zero-fill LIMIT proof for a symbol without any
        trading history or unexplained mutation. The existing writer fences proof.
        """
        self._require_reentry_admission_writer(account)
        if (account.value != "paper" or type(confirmed_at_ms) is not int
                or type(now_ms) is not int or not 0 < confirmed_at_ms <= now_ms
                or type(allow_proven_cancelled) is not bool):
            return False
        params = (account.value, symbol.value)
        rows = self._connection.execute(
            """SELECT c.first_candidate_id, c.created_at_ms, a.candidate_id,
                      a.attempt_index, a.previous_stop_exec_id, a.reserved_at_ms
               FROM robot_reentry_campaigns c
               LEFT JOIN robot_reentry_attempts a
                 ON a.trading_account_id=c.trading_account_id
                AND a.campaign_id=c.campaign_id
               WHERE c.trading_account_id=? AND c.symbol=?""", params,
        ).fetchall()
        if not rows:
            return False
        last_terminal = 0
        cancelled_ids: set[str] = set()
        box_sources: set[str] = set()
        cancelled_revisions = 0
        for row in rows:
            if (row["attempt_index"] != 1
                    or row["candidate_id"] != row["first_candidate_id"]
                    or row["previous_stop_exec_id"] is not None
                    or row["reserved_at_ms"] != row["created_at_ms"]):
                return False
            candidate = self.get_robot_candidate(row["candidate_id"])
            if (candidate is None or candidate.trading_account_id != account
                    or candidate.symbol != symbol
                    or candidate.status not in {"INVALIDATED", "EXPIRED"}
                    or candidate.state_revision < 1
                    or not candidate.approved_at_ms <= row["reserved_at_ms"]
                       <= candidate.updated_at_ms < confirmed_at_ms
                    or not isinstance(candidate.robot_state, dict)):
                return False
            execution = candidate.robot_state.get("execution", {})
            if execution != {}:
                cancelled = (self._prove_cancelled_initial_reservation_orders(
                    candidate, row["reserved_at_ms"]) if allow_proven_cancelled else None)
                if cancelled is not None:
                    ids, source, revisions = cancelled
                    if cancelled_ids.intersection(ids) or (source is not None and source in box_sources):
                        return False
                    cancelled_ids.update(ids)
                    if source is not None:
                        box_sources.add(source)
                    cancelled_revisions += revisions
                    last_terminal = max(last_terminal, candidate.updated_at_ms)
                    continue
                # Legacy retirement producers also wrote diagnostic-only
                # receipts. These are never evidence of a fill or a fresh
                # budget by themselves; the full symbol journal below must
                # still prove that no trading history or ownership exists.
                if self._legacy_unfilled_retirement_receipt(candidate, row["reserved_at_ms"]):
                    last_terminal = max(last_terminal, candidate.updated_at_ms)
                    continue
                # Only exact audit-only receipts from existing pre-entry
                # retirement producers are evidence, never arbitrary reasons
                # or a missing trade row. Keep every historical journal veto.
                if (not isinstance(execution, dict)
                        or set(execution) != {"stopped_without_entry_at_ms", "stopped_without_entry_reason"}
                        or type(execution["stopped_without_entry_at_ms"]) is not int
                        or not row["reserved_at_ms"] <= execution["stopped_without_entry_at_ms"]
                           <= candidate.updated_at_ms):
                    return False
                pattern = candidate.signal_snapshot.get("pattern")
                phase = candidate.robot_state.get("phase")
                reason = execution["stopped_without_entry_reason"]
                wedge = pattern in ("Falling Wedge", "Rising Wedge")
                candle_retirement = reason in (
                    "L_SHAPE_TARGET_REACHED_BEFORE_ENTRY",
                    "L_SHAPE_STOP_REACHED_BEFORE_ENTRY",
                    "L_SHAPE_STOP_AND_TARGET_REACHED_BEFORE_ENTRY",
                )
                if wedge and reason == "WEDGE_IMPULSE_APEX_REACHED":
                    if (candidate.status, phase) not in (
                            ("INVALIDATED", "WAITING_BREAKOUT"),
                            ("EXPIRED", "EXPIRED_AT_APEX")):
                        return False
                elif candidate.status != "INVALIDATED":
                    return False
                elif wedge and phase in ("WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED"):
                    # Legacy frozen reconciliation/STOP retirement uses the
                    # existing PAPER owner producer. The exact two-field
                    # receipt is eligible only with ALL pristine journal vetoes.
                    if reason in (
                        "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)",
                        "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)",
                    ):
                        pass
                    elif not (phase == "WAITING_BREAKOUT"
                              and reason == "ROBOT_STOPPED before Wedge impulse"):
                        return False
                elif pattern == "L-shape" and phase == "L_SHAPE_WAITING_RETEST":
                    if not candle_retirement and reason != "ROBOT_STOPPED before L-shape impulse":
                        return False
                elif pattern == "MIRROR" and phase == "RETEST_DETECTED":
                    if reason == "MIRROR_FIRST_RETEST_BEFORE_FILL":
                        retest_ms = candidate.robot_state.get("mirror_first_retest_event_ms")
                        if (type(retest_ms) is not int
                                or not row["reserved_at_ms"] <= retest_ms
                                   <= execution["stopped_without_entry_at_ms"]):
                            return False
                    elif not candle_retirement and reason != "ROBOT_STOPPED before MIRROR impulse":
                        return False
                else:
                    return False
            last_terminal = max(last_terminal, candidate.updated_at_ms)

        positions = self._connection.execute(
            """SELECT * FROM position_projections
               WHERE trading_account_id=? AND symbol=?""", params,
        ).fetchall()
        if len(positions) > 1 or (cancelled_ids and positions):
            return False
        if positions:
            position = positions[0]
            if (position["category"] != "linear" or position["position_idx"] != 0
                    or position["side"] != PositionSide.FLAT.value
                    or _load_decimal(position["quantity"]) != 0
                    or str(position["sync_state"]).lower() != "synced"
                    or not last_terminal <= position["updated_at_ms"] <= now_ms):
                return False
        else:
            # PAPER creates projections lazily on execution/reconciliation.
            # Missing projection is admissible ONLY for a pristine symbol:
            # no prior PAPER mutation or reconciliation, plus the full durable
            # journal and ownership vetoes below. Never synthesize a FLAT row.
            if self.get_paper_state_revision(account, symbol) != cancelled_revisions:
                return False
            if self._connection.execute(
                """SELECT 1 FROM reconciliation_checkpoints
                   WHERE trading_account_id=? AND symbol=? LIMIT 1""", params,
            ).fetchone():
                return False

        # Do not infer zero-fill from an absent trade row or the active-order
        # projection. Historical commands/orders and executions also veto.
        for table in (
            "robot_trades", "trading_commands", "executions",
            "protection_projections", "paper_protection_obligations",
        ):
            if self._connection.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id=? AND symbol=? LIMIT 1",
                params,
            ).fetchone():
                return False
        # Exact historical inventory; no unrelated orders or Box baselines.
        for table, field, expected in (
            ("paper_limit_orders", "order_id", cancelled_ids),
            ("box_attempt_ownership", "candidate_id", box_sources),
        ):
            actual = {row[0] for row in self._connection.execute(
                f"SELECT {field} FROM {table} WHERE trading_account_id=? AND symbol=?", params)}
            if actual != expected:
                return False
        if cancelled_ids and self._connection.execute(
            "SELECT 1 FROM paper_protection_actions WHERE trading_account_id=? AND symbol=? LIMIT 1",
            params,
        ).fetchone() is not None:
            return False
        if self._connection.execute(
            """SELECT 1 FROM robot_candidates WHERE trading_account_id=? AND symbol=?
               AND status IN ('APPROVED','OPEN') LIMIT 1""", params,
        ).fetchone():
            return False
        return True

    def create_robot_reentry_campaign(
        self, *, account: TradingAccountId, campaign_id: str,
        first_candidate_id: str, frozen_thesis_sha256: str, direction: str,
        original_risk_budget_usdt: Decimal, reserved_risk_usdt: Decimal,
        reserved_at_ms: int,
    ) -> bool:
        """Register original admission as attempt 1, atomically with its candidate.

        The strategy supplies validated immutable thesis/risk from normal
        Admission; this function never authorizes a trade on its own.
        """
        self._require_reentry_admission_writer(account)
        if not isinstance(campaign_id, str) or not campaign_id.strip():
            raise PersistenceError("reentry campaign identity missing")
        if (not isinstance(frozen_thesis_sha256, str)
                or len(frozen_thesis_sha256) != 64
                or any(c not in "0123456789abcdef" for c in frozen_thesis_sha256)):
            raise PersistenceError("frozen thesis fingerprint is invalid")
        if direction not in ROBOT_DIRECTIONS:
            raise PersistenceError("reentry direction is invalid")
        if type(reserved_at_ms) is not int or reserved_at_ms < 0:
            raise PersistenceError("reentry reservation timestamp invalid")
        for value in (original_risk_budget_usdt, reserved_risk_usdt):
            if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
                raise PersistenceError("reentry risk amount is invalid")
        if reserved_risk_usdt > original_risk_budget_usdt:
            raise PersistenceError("initial attempt exceeds frozen risk budget")
        candidate = self.get_robot_candidate(first_candidate_id)
        if (candidate is None or candidate.trading_account_id != account
                or candidate.status != "APPROVED" or candidate.approved_at_ms > reserved_at_ms):
            raise PersistenceError("first admitted Robot candidate not proven")
        existing = self._connection.execute(
            "SELECT * FROM robot_reentry_campaigns WHERE trading_account_id=? AND campaign_id=?",
            (account.value, campaign_id),
        ).fetchone()
        if existing is not None:
            attempt = self._connection.execute(
                """SELECT * FROM robot_reentry_attempts
                   WHERE trading_account_id=? AND campaign_id=? AND attempt_index=1""",
                (account.value, campaign_id),
            ).fetchone()
            if (existing["first_candidate_id"] != first_candidate_id
                    or existing["symbol"] != candidate.symbol.value
                    or existing["direction"] != direction
                    or existing["frozen_thesis_sha256"] != frozen_thesis_sha256
                    or Decimal(existing["original_risk_budget_usdt"]) != original_risk_budget_usdt
                    or attempt is None or attempt["candidate_id"] != first_candidate_id
                    or Decimal(attempt["reserved_risk_usdt"]) != reserved_risk_usdt):
                raise PersistenceError("immutable reentry campaign identity conflicts")
            return False
        try:
            self._connection.execute(
                """INSERT INTO robot_reentry_campaigns
                   (trading_account_id,campaign_id,symbol,direction,first_candidate_id,
                    frozen_thesis_sha256,original_risk_budget_usdt,created_at_ms)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (account.value, campaign_id, candidate.symbol.value, direction,
                 first_candidate_id, frozen_thesis_sha256,
                 _decimal_text(original_risk_budget_usdt), reserved_at_ms),
            )
            self._connection.execute(
                """INSERT INTO robot_reentry_attempts
                   (trading_account_id,campaign_id,attempt_index,candidate_id,
                    reserved_risk_usdt,previous_stop_exec_id,reserved_at_ms)
                   VALUES (?,?,1,?,?,NULL,?)""",
                (account.value, campaign_id, first_candidate_id,
                 _decimal_text(reserved_risk_usdt), reserved_at_ms),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError("reentry campaign slot or candidate already reserved") from exc
        return True

    def _prove_closed_reentry_campaign_spend(
        self, account: TradingAccountId, campaign, rows,
    ) -> tuple[Decimal, int | None, str | None, bool]:
        """Read settled attempt costs in the existing campaign transaction.

        STOP and CATAPULT_FULL share actual loss-plus-fee accounting. The
        returned history is neither a reservation nor current FLAT proof.
        Only the existing STOP reservation path is executable for now.
        """
        self._require_reentry_admission_writer(account)
        direction = campaign["direction"]
        spent = Decimal("0")
        previous_exit_ms: int | None = None
        last_exec_id: str | None = None
        contains_catapult = False
        for row in rows:
            parent = self.get_robot_candidate(row["candidate_id"])
            trade = self._connection.execute(
                """SELECT * FROM robot_trades WHERE trading_account_id=? AND candidate_id=?""",
                (account.value, row["candidate_id"]),
            ).fetchone()
            if (parent is None or parent.status != "CLOSED" or trade is None
                    or trade["exit_reason"] not in ("STOP", "CATAPULT_FULL")
                    or trade["exit_time_ms"] is None
                    or trade["realized_pnl_usdt"] is None or trade["fees_costs_usdt"] is None
                    or trade["symbol"] != campaign["symbol"]
                    or trade["direction"] != direction):
                raise PersistenceError("prior attempt has no confirmed closed STOP or CATAPULT_FULL")
            if trade["exit_reason"] == "CATAPULT_FULL":
                from terminal.application.robot_manual_close_proof import (
                    load_historical_robot_catapult_close,
                )

                proof = load_historical_robot_catapult_close(self, trade["trade_id"])
                if proof is None:
                    raise PersistenceError("authoritative CATAPULT_FULL closure missing")
                # Only a verified historical close may contribute its costs.
                # This is NOT a STOP execution identity.
                contains_catapult = True
                last_exec_id = None
            else:
                obligation = self._connection.execute(
                    """SELECT * FROM paper_protection_obligations
                       WHERE trading_account_id=? AND trade_id=? AND winning_leg='STOP'
                         AND status='RESOLVED'""",
                    (account.value, trade["trade_id"]),
                ).fetchone()
                if obligation is None:
                    raise PersistenceError("authoritative STOP protection resolution missing")
                execution = self._connection.execute(
                    """SELECT 1 FROM executions WHERE trading_account_id=?
                       AND category='linear' AND exec_id=? AND order_id=? AND symbol=?""",
                    (account.value, obligation["exec_id"], obligation["order_id"],
                     campaign["symbol"]),
                ).fetchone()
                if execution is None:
                    raise PersistenceError("STOP execution was not durably reconciled")
                last_exec_id = obligation["exec_id"]
            realized = _load_decimal(trade["realized_pnl_usdt"])
            fees = _load_decimal(trade["fees_costs_usdt"])
            if not realized.is_finite() or not fees.is_finite() or fees < 0:
                raise PersistenceError("closed attempt financial facts incomplete")
            spent += max(Decimal("0"), fees - realized)
            previous_exit_ms = int(trade["exit_time_ms"])
        return spent, previous_exit_ms, last_exec_id, contains_catapult

    def reserve_robot_stop_reentry(
        self, *, account: TradingAccountId, campaign_id: str,
        candidate_id: str, frozen_thesis_sha256: str, direction: str,
        previous_stop_exec_id: str, confirmed_at_ms: int,
        reserved_risk_usdt: Decimal, reserved_at_ms: int,
        strategy_confirmation_proven: bool,
    ) -> bool:
        """Reserve a *new* logical entry, never execute it.

        This must run in the same BEGIN IMMEDIATE transaction as Robot
        candidate admission. Canonical execution/STOP/financial rows are the
        evidence; the Diary reads them, never re-writes them.
        """
        self._require_reentry_admission_writer(account)
        if (type(confirmed_at_ms) is not int or type(reserved_at_ms) is not int
                or confirmed_at_ms < 0 or reserved_at_ms < confirmed_at_ms):
            raise PersistenceError("closed-candle confirmation time unverified")
        if strategy_confirmation_proven is not True:
            raise PersistenceError("new pattern confirmation not proven")
        if (not isinstance(reserved_risk_usdt, Decimal)
                or not reserved_risk_usdt.is_finite() or reserved_risk_usdt <= 0):
            raise PersistenceError("retry risk not proven")
        campaign = self._connection.execute(
            "SELECT * FROM robot_reentry_campaigns WHERE trading_account_id=? AND campaign_id=?",
            (account.value, campaign_id),
        ).fetchone()
        if (campaign is None or campaign["direction"] != direction
                or campaign["frozen_thesis_sha256"] != frozen_thesis_sha256):
            raise PersistenceError("reentry campaign thesis/direction unverified")
        candidate = self.get_robot_candidate(candidate_id)
        if (candidate is None or candidate.trading_account_id != account
                or candidate.symbol.value != campaign["symbol"]
                or candidate.status != "APPROVED"
                or candidate.approved_at_ms < confirmed_at_ms):
            raise PersistenceError("new admitted candidate ownership unverified")
        rows = self._connection.execute(
            """SELECT * FROM robot_reentry_attempts
               WHERE trading_account_id=? AND campaign_id=?
               ORDER BY attempt_index""",
            (account.value, campaign_id),
        ).fetchall()
        if not rows or any(int(row["attempt_index"]) != i + 1 for i, row in enumerate(rows)):
            raise PersistenceError("reentry attempt genealogy unverified")
        for row in rows:
            if row["candidate_id"] == candidate_id:
                if (row["previous_stop_exec_id"] == previous_stop_exec_id
                        and Decimal(row["reserved_risk_usdt"]) == reserved_risk_usdt):
                    return False
                raise PersistenceError("candidate already reserved with different evidence")
        if len(rows) >= 3:
            raise PersistenceError("maximum of two STOP retries reached")
        if not isinstance(previous_stop_exec_id, str) or not previous_stop_exec_id:
            raise PersistenceError("previous STOP execution id missing")
        spent, previous_exit_ms, last_exec_id, contains_catapult = (
            self._prove_closed_reentry_campaign_spend(account, campaign, rows)
        )
        # The legacy reservation schema stores a STOP execution id. Do not
        # reinterpret that field or authorize CATAPULT_FULL reentry until the
        # shared post-close impulse/admission contract is available.
        if contains_catapult:
            raise PersistenceError("CATAPULT_FULL reentry requires shared impulse admission")
        if last_exec_id != previous_stop_exec_id:
            raise PersistenceError("previous STOP execution mismatches last attempt")
        if previous_exit_ms is None or confirmed_at_ms <= previous_exit_ms:
            raise PersistenceError("no newly confirmed closed candle after STOP")
        budget = _load_decimal(campaign["original_risk_budget_usdt"])
        if not budget.is_finite() or budget <= 0 or spent + reserved_risk_usdt > budget:
            raise PersistenceError("frozen cumulative reentry risk budget exhausted")
        symbol = campaign["symbol"]
        position = self._connection.execute(
            """SELECT side, quantity, sync_state FROM position_projections
               WHERE trading_account_id=? AND category='linear'
                 AND symbol=? AND position_idx=0""",
            (account.value, symbol),
        ).fetchone()
        if (position is None or position["side"] != PositionSide.FLAT.value
                or _load_decimal(position["quantity"]) != 0
                or str(position["sync_state"]).lower() != "synced"):
            raise PersistenceError("reentry symbol is not proven synchronized FLAT")
        if self._connection.execute(
            """SELECT 1 FROM protection_projections
               WHERE trading_account_id=? AND category='linear'
                 AND symbol=? AND pending_command_id IS NOT NULL LIMIT 1""",
            (account.value, symbol),
        ).fetchone():
            raise PersistenceError("pending STOP/TAKE protection command blocks reentry")
        for table, predicate in (
            ("robot_trades", "exit_time_ms IS NULL"),
            ("robot_candidates", "status IN ('APPROVED','OPEN') AND candidate_id<>?"),
            ("paper_limit_orders", "status IN ('open','partially_filled')"),
            ("paper_protection_obligations", "status<>'RESOLVED'"),
        ):
            params = (account.value, symbol, candidate_id) if table == "robot_candidates" else (
                account.value, symbol)
            if self._connection.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id=? AND symbol=? AND {predicate} LIMIT 1",
                params,
            ).fetchone():
                raise PersistenceError("existing or unresolved symbol exposure blocks reentry")
        try:
            self._connection.execute(
                """INSERT INTO robot_reentry_attempts
                   (trading_account_id,campaign_id,attempt_index,candidate_id,
                    reserved_risk_usdt,previous_stop_exec_id,reserved_at_ms)
                   VALUES (?,?,?,?,?,?,?)""",
                (account.value, campaign_id, len(rows) + 1, candidate_id,
                 _decimal_text(reserved_risk_usdt), previous_stop_exec_id,
                 reserved_at_ms),
            )
        except sqlite3.IntegrityError as exc:
            raise PersistenceError("concurrent or duplicate reentry reservation") from exc
        return True

    def get_robot_reentry_attempt_index(
        self, account: TradingAccountId, candidate_id: str,
    ) -> int | None:
        """Read only exact durable STOP-reentry attempt, never infer from symbol."""
        self._assert_owner()
        row = self._connection.execute(
            """SELECT attempt_index FROM robot_reentry_attempts
               WHERE trading_account_id=? AND candidate_id=?""",
            (account.value, candidate_id),
        ).fetchone()
        return int(row["attempt_index"]) if row is not None else None

    def get_robot_reentry_attempt_risk(
        self, account: TradingAccountId, candidate_id: str,
    ) -> Decimal | None:
        """Read the exact existing attempt reservation; never grant a new budget."""
        self._assert_owner()
        row = self._connection.execute(
            "SELECT reserved_risk_usdt FROM robot_reentry_attempts "
            "WHERE trading_account_id=? AND candidate_id=?",
            (account.value, candidate_id),
        ).fetchone()
        if row is None:
            return None
        amount = Decimal(row["reserved_risk_usdt"])
        if not amount.is_finite() or amount <= 0:
            raise PersistenceError("invalid existing reentry risk reservation")
        return amount

    def load_robot_reentry_campaign_trades(
        self, account: TradingAccountId, candidate_id: str,
    ) -> tuple[RobotTradeRecord, ...]:
        """Read only trades with the exact candidate's durable reentry campaign id."""
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT t.* FROM robot_trades t
               JOIN robot_reentry_attempts a
                 ON a.trading_account_id=t.trading_account_id
                AND a.candidate_id=t.candidate_id
               WHERE a.trading_account_id=?
                 AND a.campaign_id=(
                   SELECT campaign_id FROM robot_reentry_attempts
                   WHERE trading_account_id=? AND candidate_id=?
                 )
               ORDER BY t.entry_time_ms, t.trade_id""",
            (account.value, account.value, candidate_id),
        ).fetchall()
        return tuple(_robot_trade_from_row(row) for row in rows)

    def get_robot_candidate(self, candidate_id: str) -> RobotCandidateRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM robot_candidates WHERE candidate_id=?", (candidate_id,),
        ).fetchone()
        return _robot_candidate_from_row(row) if row is not None else None

    def load_robot_candidates_for_portfolio(
        self, trading_account_id: TradingAccountId, *, plan_only_status: str,
    ) -> tuple[RobotCandidatePortfolioView, ...]:
        """Candidates the PAPER portfolio collector can reach, in ``load_robot_candidates`` order.

        Every candidate except ``plan_only_status`` (Box plan) rows that nothing refers
        to: a plan row is kept when it is the handoff source of a candidate, owns a Box
        order, or has a trade. A plan row itself carries neither Robot state (schema
        CHECK) nor a handoff lineage (exact Box snapshot contract). Unreferenced frozen
        plans cannot change portfolio facts, and they are the bulk of the history.

        P0 RUN #3: the collector reads identity, status, Robot state and lineage, and
        compares full snapshots only across a handoff. So only handoff participants
        carry (and hash-verify) their snapshot; rows arrive as one packed result.
        Status ranges keep the reads on the (account, status) index.
        """
        self._assert_owner()
        account = trading_account_id.value
        # Only linked children (and malformed non-plan snapshots) need JSON
        # extraction to find lineage. A partial read index identifies those
        # rows without scanning/parsing every historical non-plan snapshot.
        # The real JSON value is still read from the same authoritative row.
        materialized = "MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35, 0) else ""
        columns = (
            "candidate_id, trading_account_id, symbol, status, snapshot_sha256, "
            "robot_state_json, state_revision, approved_at_ms, updated_at_ms"
        )
        lineage = self._PORTFOLIO_LINEAGE_EXPRESSION
        if plan_only_status == "BOX_PLAN_ONLY":
            linked_where = self._PORTFOLIO_LINEAGE_INDEX_PREDICATE
            linked_params = (account,)
        else:
            linked_where = "(status < ? OR status > ?)"
            linked_params = (account, plan_only_status, plan_only_status)
        # Keep the single packed result to avoid per-row GIL handoffs. A current
        # store has the exact partial lineage index; explicitly select it because
        # SQLite otherwise prefers the much larger account/status index on real
        # long-lived stores. A query-only reader of an older store still falls
        # back to the same scan and result without attempting a schema write.
        linked_index = "robot_candidates_portfolio_linked"
        linked_source = "robot_candidates"
        if plan_only_status == "BOX_PLAN_ONLY" and self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (linked_index,),
        ).fetchone() is not None:
            linked_source += f" INDEXED BY {linked_index}"
        # Embed valid state/snapshot JSON in the one outer array. Python then
        # parses the normal object projection once. Non-object or invalid
        # JSON remains text for the legacy decoder/validation semantics;
        # in particular SQL NULL and persisted JSON null must stay distinct.
        packed_columns = (
            "candidate_id, trading_account_id, symbol, status, snapshot_sha256, "
            "CASE WHEN robot_state_json IS NULL THEN NULL "
            "WHEN json_valid(robot_state_json) THEN CASE "
            "WHEN json_type(robot_state_json)='object' THEN json(robot_state_json) "
            "ELSE robot_state_json END ELSE robot_state_json END, "
            "state_revision, approved_at_ms, updated_at_ms, "
            "CASE WHEN snapshot IS NULL THEN NULL WHEN json_valid(snapshot) "
            "THEN CASE WHEN json_type(snapshot)='object' THEN json(snapshot) "
            "ELSE snapshot END ELSE snapshot END"
        )
        # The raw IS NOT NULL predicate preserves json_extract semantics even
        # for JSON accepted by json_extract but not by strict json_valid.
        packed = self._connection.execute(
            f"""WITH linked AS {materialized}(
                   SELECT candidate_id, {lineage} AS source_id
                   FROM {linked_source} WHERE trading_account_id=?
                     AND {linked_where} AND {lineage} IS NOT NULL),
               named_sources(candidate_id) AS {materialized}(
                   SELECT DISTINCT source_id FROM linked),
               reachable AS (
                   SELECT {columns}, CASE
                       WHEN candidate_id IN (SELECT candidate_id FROM linked)
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END AS snapshot
                   FROM robot_candidates WHERE trading_account_id=? AND status < ?
                   UNION ALL
                   SELECT {columns}, CASE
                       WHEN candidate_id IN (SELECT candidate_id FROM linked)
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END
                   FROM robot_candidates WHERE trading_account_id=? AND status > ?
                   UNION ALL
                   SELECT {columns}, CASE
                       WHEN {lineage} IS NOT NULL
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END
                   FROM robot_candidates
                   WHERE trading_account_id=? AND status=? AND candidate_id IN (
                       SELECT candidate_id FROM named_sources
                       UNION SELECT candidate_id FROM box_order_ownership WHERE trading_account_id=?
                       UNION SELECT candidate_id FROM robot_trades WHERE trading_account_id=?))
               SELECT json_group_array(json_array({packed_columns})) FROM reachable""",
            (*linked_params, account, plan_only_status, account, plan_only_status,
             account, plan_only_status, account, account),
        ).fetchone()[0]
        rows = json.loads(packed)
        # Same order as ORDER BY approved_at_ms, candidate_id (NULLs first, BINARY ids).
        rows.sort(key=lambda row: (row[7] is not None, row[7] or 0, row[0]))
        return tuple(_robot_candidate_view_from_packed(row, trading_account_id) for row in rows)

    def load_native_monitor_portfolio_candidates(
        self, trading_account_id: TradingAccountId, *,
        approved_candidates: Iterable[RobotCandidateRecord], plan_only_status: str,
        decision_candidate_refs: Iterable[str] = (),
    ) -> tuple[RobotCandidateRecord | RobotCandidatePortfolioView, ...]:
        """Exact candidate closure for the native monitor's bounded audit snapshot.

        ``approved_candidates`` must be the complete full-record APPROVED cohort
        read by the caller inside the same ``read_snapshot``. Reuse those rows;
        read only the remaining candidates which can affect portfolio facts:
        OPEN candidates, durable Robot state/ownership, Box lineage, Box order
        owners, open Robot trades, and candidates named by the supplied bounded
        SHADOW decisions. Retain every named source even if its status is invalid
        for a Box handoff, and keep the original read set for referenced Box plans
        (including closed trades). The lineage CTE still evaluates non-plan
        lineage and every non-null historical state is retained so ambiguous
        ownership cannot disappear.
        """
        self._assert_owner()
        approved = tuple(approved_candidates)
        approved_by_id = {candidate.candidate_id: candidate for candidate in approved}
        if (len(approved_by_id) != len(approved)
                or any(candidate.trading_account_id != trading_account_id
                       or candidate.status != "APPROVED" for candidate in approved)):
            raise ValueError("invalid same-snapshot APPROVED candidate cohort")
        if plan_only_status != "BOX_PLAN_ONLY":
            raise ValueError("native monitor candidate closure requires BOX_PLAN_ONLY")
        decision_refs = tuple(sorted(set(decision_candidate_refs)))
        if any(not isinstance(ref, str) or not ref for ref in decision_refs):
            raise ValueError("invalid bounded decision candidate reference")

        account = trading_account_id.value
        materialized = "MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35, 0) else ""
        columns = (
            "candidate_id, trading_account_id, symbol, status, snapshot_sha256, "
            "robot_state_json, state_revision, approved_at_ms, updated_at_ms"
        )
        lineage = self._PORTFOLIO_LINEAGE_EXPRESSION
        linked_index = "robot_candidates_portfolio_linked"
        linked_source = "robot_candidates"
        if self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (linked_index,),
        ).fetchone() is not None:
            linked_source += f" INDEXED BY {linked_index}"
        packed_columns = (
            "candidate_id, trading_account_id, symbol, status, snapshot_sha256, "
            "CASE WHEN robot_state_json IS NULL THEN NULL "
            "WHEN json_valid(robot_state_json) THEN CASE "
            "WHEN json_type(robot_state_json)='object' THEN json(robot_state_json) "
            "ELSE robot_state_json END ELSE robot_state_json END, "
            "state_revision, approved_at_ms, updated_at_ms, "
            "CASE WHEN snapshot IS NULL THEN NULL WHEN json_valid(snapshot) "
            "THEN CASE WHEN json_type(snapshot)='object' THEN json(snapshot) "
            "ELSE snapshot END ELSE snapshot END"
        )
        packed = self._connection.execute(
            f"""WITH linked AS {materialized}(
                   SELECT candidate_id, {lineage} AS source_id
                   FROM {linked_source} WHERE trading_account_id=?
                     AND {self._PORTFOLIO_LINEAGE_INDEX_PREDICATE}
                     AND {lineage} IS NOT NULL),
               named_sources(candidate_id) AS {materialized}(
                   SELECT DISTINCT source_id FROM linked),
               decision_roots(candidate_id) AS {materialized}(
                   SELECT value FROM json_each(?)),
               roots(candidate_id) AS {materialized}(
                   SELECT candidate_id FROM linked
                   UNION SELECT candidate_id FROM box_order_ownership
                         WHERE trading_account_id=?
                   UNION SELECT candidate_id FROM robot_trades
                         WHERE trading_account_id=? AND exit_time_ms IS NULL
                   UNION SELECT candidate_id FROM decision_roots),
               reachable AS (
                   SELECT {columns}, CASE
                       WHEN candidate_id IN (SELECT candidate_id FROM linked)
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END AS snapshot
                   FROM robot_candidates
                   WHERE trading_account_id=? AND (status < ? OR status > ?)
                     AND status!='APPROVED'
                     AND (status='OPEN' OR robot_state_json IS NOT NULL
                          OR candidate_id IN (SELECT candidate_id FROM roots)
                          OR candidate_id IN (SELECT candidate_id FROM named_sources))
                   UNION ALL
                   SELECT {columns}, CASE
                       WHEN {lineage} IS NOT NULL
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END
                   FROM robot_candidates
                   WHERE trading_account_id=? AND status=?
                     AND candidate_id IN (
                       SELECT candidate_id FROM named_sources
                       UNION SELECT candidate_id FROM box_order_ownership WHERE trading_account_id=?
                       UNION SELECT candidate_id FROM robot_trades WHERE trading_account_id=?))
               SELECT json_group_array(json_array({packed_columns})) FROM reachable""",
            (account, json.dumps(decision_refs), account, account, account,
             plan_only_status, plan_only_status,
             account, plan_only_status, account, account),
        ).fetchone()[0]
        rows = json.loads(packed)
        result: list[RobotCandidateRecord | RobotCandidatePortfolioView] = [
            _robot_candidate_view_from_packed(row, trading_account_id) for row in rows
        ]
        if any(candidate.candidate_id in approved_by_id for candidate in result):
            raise PersistenceError("native monitor candidate closure duplicated APPROVED rows")
        result.extend(approved)
        result.sort(key=lambda candidate: (
            candidate.approved_at_ms is not None,
            candidate.approved_at_ms or 0,
            candidate.candidate_id,
        ))
        return tuple(result)

    def load_robot_candidates(self, trading_account_id: TradingAccountId) -> tuple[RobotCandidateRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            "SELECT * FROM robot_candidates WHERE trading_account_id=? ORDER BY approved_at_ms, candidate_id",
            (trading_account_id.value,),
        )
        return tuple(_robot_candidate_from_row(row) for row in rows)

    def load_robot_candidates_for_box_source(
        self, trading_account_id: TradingAccountId, source_candidate_id: str,
    ) -> tuple[RobotCandidateRecord, ...]:
        """Exact non-plan lineage read for _box_plan_candidate, in full-read order.

        Keep every linked status and symbol: terminal or cross-symbol rows still
        affect invalidation/already-admitted/ownership. Only the matching records
        are materialized, with the same snapshot integrity checks as a full read.
        The caller holds the admission transaction; this is not a cached view.
        """
        self._assert_owner()
        # Reuse the portfolio lineage index. It includes malformed non-plan
        # snapshots so the exact JSON lookup still fails closed, rather than
        # silently omitting ambiguous history. Old readers keep the same query.
        source = "robot_candidates"
        predicate = ""
        if self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                ("robot_candidates_portfolio_linked",),
        ).fetchone() is not None:
            source += " INDEXED BY robot_candidates_portfolio_linked"
            predicate = " AND " + self._PORTFOLIO_LINEAGE_INDEX_PREDICATE
        rows = self._connection.execute(
            f"""SELECT * FROM {source}
               WHERE trading_account_id=? AND (status < ? OR status > ?)
                 {predicate}
                 AND {self._PORTFOLIO_LINEAGE_EXPRESSION}=?
               ORDER BY approved_at_ms, candidate_id""",
            (trading_account_id.value, "BOX_PLAN_ONLY", "BOX_PLAN_ONLY", source_candidate_id),
        )
        return tuple(_robot_candidate_from_row(row) for row in rows)

    def load_robot_candidates_by_id_prefix(
        self, trading_account_id: TradingAccountId, prefix: str,
    ) -> tuple[RobotCandidateRecord, ...]:
        """Every status of the account whose id starts with ``prefix``, in full-read order.

        Exactly ``[r for r in load_robot_candidates(account) if r.candidate_id.startswith(prefix)]``:
        BINARY ids order by code point, so ``[prefix, successor)`` is a primary-key range
        holding the prefixed ids and nothing else. Only those rows are materialized,
        with the same integrity checks as a full read. The unary ``+`` keeps the
        planner on that range: the (account, status) index would visit every row.
        """
        self._assert_owner()
        if not prefix or ord(prefix[-1]) >= 0x10FFFF:
            raise ValueError("invalid Robot candidate id prefix")
        successor = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        rows = self._connection.execute(
            """SELECT * FROM robot_candidates
               WHERE candidate_id >= ? AND candidate_id < ? AND +trading_account_id=?
               ORDER BY approved_at_ms, candidate_id""",
            (prefix, successor, trading_account_id.value),
        )
        return tuple(record for record in map(_robot_candidate_from_row, rows)
                     if record.candidate_id.startswith(prefix))

    def load_robot_candidates_by_status(
        self, trading_account_id: TradingAccountId, statuses: Iterable[str],
    ) -> tuple[RobotCandidateRecord, ...]:
        """Full candidate records (snapshot included) limited to ``statuses``.

        Same ordering and row parsing as ``load_robot_candidates``; finished
        history outside ``statuses`` is neither read nor parsed.
        """
        self._assert_owner()
        wanted = tuple(dict.fromkeys(statuses))
        if not wanted or any(status not in ROBOT_CANDIDATE_STATUSES for status in wanted):
            raise ValueError("invalid Robot candidate statuses")
        placeholders = ", ".join("?" for _ in wanted)
        rows = self._connection.execute(
            f"""SELECT * FROM robot_candidates
                WHERE trading_account_id=? AND status IN ({placeholders})
                ORDER BY approved_at_ms, candidate_id""",
            (trading_account_id.value, *wanted),
        )
        return tuple(_robot_candidate_from_row(row) for row in rows)

    def load_active_robot_candidate_states(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[RobotCandidateStateRecord, ...]:
        """Read-only: APPROVED/OPEN candidates without their signal snapshot.

        For hot owner-thread paths (protection coverage, per-event recovery):
        cost follows the active candidates, not the whole candidate history.
        Same ordering as ``load_robot_candidates``.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT candidate_id, symbol, status, robot_state_json FROM robot_candidates
               WHERE trading_account_id=? AND status IN ('APPROVED', 'OPEN')
               ORDER BY approved_at_ms, candidate_id""",
            (trading_account_id.value,),
        )
        return tuple(_robot_candidate_state_from_row(row) for row in rows)

    def robot_symbol_quarantine_candidate_ids(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> tuple[str, ...]:
        """Prove the durable scope of an unresolved post-fill emergency close.

        A legacy pending marker, an emergency dispatch intent (including Box
        EXIT-0), an unresolved Wedge catapult, or a canonical unresolved
        STOP/TAKE protection obligation fences the symbol.
        Terminal history is included: changing candidate status alone cannot
        erase an ambiguous close. A successful persisted close or an obligation
        reaching RESOLVED releases its own derived marker. Missing or foreign
        trade ownership fails closed. This is an entry fence, NEVER evidence
        permitting account-wide admission or relaxing portfolio-risk bounds.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT candidate_id, status, robot_state_json FROM robot_candidates
               WHERE trading_account_id=? AND symbol=? AND robot_state_json IS NOT NULL
                 AND (
                    json_type(robot_state_json, '$.execution.emergency_close_pending') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.emergency_close_intent') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.box_emergency_close_intent') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.wedge_catapult_intent') IS NOT NULL
                 )
               ORDER BY candidate_id""",
            (trading_account_id.value, symbol.value),
        )
        blocked = []
        for row in rows:
            state = json.loads(row["robot_state_json"])
            execution = state.get("execution") if isinstance(state, dict) else None
            if not isinstance(execution, dict):
                raise PersistenceError("Robot emergency close evidence is malformed")
            pending = execution.get("emergency_close_pending")
            if pending is not None and type(pending) is not bool:
                raise PersistenceError("Robot emergency close pending marker is malformed")
            intent = execution.get("emergency_close_intent")
            if intent is not None and not isinstance(intent, dict):
                raise PersistenceError("Robot emergency close intent is malformed")
            confirmed_closed = (
                row["status"] == "INVALIDATED"
                and pending is not True
                and execution.get("emergency_close_outcome")
                    == "CLOSED_EMERGENCY_PROTECTION_FAILURE"
            )
            if (pending is True or intent is not None) and not confirmed_closed:
                if not (
                    row["status"] == "CLOSED" and isinstance(intent, dict)
                    and self._closed_emergency_intent_terminal_proven(
                        trading_account_id, symbol, str(row["candidate_id"]), intent,
                    )
                ):
                    blocked.append(str(row["candidate_id"]))
            box_intent = execution.get("box_emergency_close_intent")
            if "box_emergency_close_intent" in execution:
                if (
                    type(box_intent) is not dict
                    or type(box_intent.get("slot")) is not int
                    or box_intent["slot"] != 0
                    or box_intent.get("symbol") != symbol.value
                    or not isinstance(box_intent.get("order_id"), str)
                    or not box_intent["order_id"]
                ):
                    raise PersistenceError("Robot Box emergency close intent is malformed")
                if not self._box_emergency_intent_terminal_proven(
                    trading_account_id, symbol, str(row["candidate_id"]), box_intent,
                ):
                    blocked.append(str(row["candidate_id"]))
            if "wedge_catapult_intent" in execution and not (
                row["status"] == "CLOSED"
                and self._closed_catapult_intent_terminal_proven(
                    trading_account_id, symbol, str(row["candidate_id"]),
                    execution["wedge_catapult_intent"],
                )
            ):
                blocked.append(str(row["candidate_id"]))
        # An authoritative STOP/TAKE close has its own persisted obligation.
        # Until RESOLVED it must also fence this exact symbol, including when
        # the Robot candidate status was already changed by another callback.
        # Never infer an absent obligation from a missing/foreign trade row.
        obligations = self._connection.execute(
            """SELECT o.obligation_id, t.candidate_id,
                      t.trading_account_id AS trade_account_id,
                      t.symbol AS trade_symbol
               FROM paper_protection_obligations AS o
               LEFT JOIN robot_trades AS t ON t.trade_id=o.trade_id
               WHERE o.trading_account_id=? AND o.symbol=? AND o.status!='RESOLVED'
               ORDER BY o.obligation_id""",
            (trading_account_id.value, symbol.value),
        )
        for row in obligations:
            if (
                row["candidate_id"] is None
                or row["trade_account_id"] != trading_account_id.value
                or row["trade_symbol"] != symbol.value
            ):
                raise PersistenceError(
                    "Robot protection obligation has ambiguous trade ownership"
                )
            blocked.append(str(row["candidate_id"]))
        return tuple(sorted(set(blocked)))

    def _closed_catapult_intent_terminal_proven(
        self, account: TradingAccountId, symbol: Symbol,
        candidate_id: str, intent: object,
    ) -> bool:
        from terminal.application.robot_manual_close_proof import (
            historical_catapult_fence_released,
        )

        if not self._connection.in_transaction:
            with self.read_snapshot():
                return self._closed_catapult_intent_terminal_proven(
                    account, symbol, candidate_id, intent)
        candidate = self.get_robot_candidate(candidate_id)
        return (candidate is not None and candidate.trading_account_id == account
                and candidate.symbol == symbol
                and historical_catapult_fence_released(self, candidate, intent))

    def _closed_emergency_intent_terminal_proven(
        self, account: TradingAccountId, symbol: Symbol,
        candidate_id: str, intent: dict[str, object],
    ) -> bool:
        """Retire a derived fence, never the UNKNOWN intent or trade history.

        Narrow PAPER case: one attested entry fill and the exact full-close
        command's one opposite fill, already recorded as a CLOSED trade.
        Later unrelated lifecycles must reconcile to the position watermark.
        No dispatch, repair, admission transition or economic reattribution.
        """
        from terminal.application.command_identity import robot_emergency_close_identity
        from robot_protection import emergency_close_request

        if not self._connection.in_transaction:
            with self.read_snapshot():
                return self._closed_emergency_intent_terminal_proven(
                    account, symbol, candidate_id, intent)
        candidate = self.get_robot_candidate(candidate_id)
        if (account.value != "paper" or candidate is None
                or candidate.trading_account_id != account or candidate.symbol != symbol
                or candidate.status != "CLOSED"
                or candidate.signal_snapshot.get("pattern") not in {
                    "Rising Wedge", "Falling Wedge", "L-shape", "MIRROR"}
                or candidate.robot_state is None):
            return False
        execution = candidate.robot_state.get("execution")
        if (not isinstance(execution, dict)
                or execution.get("emergency_close_intent") != intent
                or execution.get("emergency_close_pending") is not True
                or intent.get("dispatch_outcome") != "UNKNOWN"
                or intent.get("account_id") != account.value
                or intent.get("candidate_id") != candidate_id
                or intent.get("symbol") != symbol.value):
            return False
        attempted = execution.get("emergency_close_attempted_at_ms")
        direction = intent.get("direction")
        entry_path = intent.get("entry_path")
        version = intent.get("entry_position_version")
        orders = intent.get("entry_order_ids")
        execs = intent.get("entry_execution_ids")
        if (direction not in {"LONG", "SHORT"} or entry_path not in {"LIMIT", "MARKET"}
                or type(attempted) is not int or type(version) is not int or version < 1
                or not isinstance(orders, list) or len(orders) != 1
                or not isinstance(execs, list) or len(execs) != 1
                or any(type(x) is not str or not x for x in orders + execs)):
            return False
        try:
            quantity = Decimal(str(intent["entry_quantity"]))
            average = Decimal(str(intent["average_entry"]))
        except (KeyError, ValueError, InvalidOperation, TypeError):
            return False
        if not (quantity.is_finite() and average.is_finite() and quantity > 0 and average > 0):
            return False
        action = emergency_close_request(candidate_id, symbol.value).client_action_id.value
        identity = robot_emergency_close_identity(action, symbol.value)
        if (intent.get("client_action_id") != action
                or intent.get("command_id") != identity.command_id.value
                or intent.get("order_link_id") != identity.order_link_id):
            return False
        command = self.get_command(identity.command_id)
        entry_side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
        exit_side = OrderSide.SELL if direction == "LONG" else OrderSide.BUY
        if (command is None or command.trading_account_id != account
                or command.symbol != symbol or command.category is not Category.LINEAR
                or command.position_idx != 0 or command.command_kind != "create_market"
                or command.order_link_id != identity.order_link_id
                or command.current_state is not CommandState.FILLED
                or command.side is not exit_side or command.exchange_order_id is None
                or command.normalized_quantity is None
                or command.normalized_quantity.value != quantity
                or command.created_at_ms < attempted
                or command.exchange_order_id.value in orders):
            return False
        entry = self.load_executions_for_order(account, OrderId(orders[0]))
        closing = self.load_executions_for_order(account, command.exchange_order_id)
        if len(entry) != 1 or len(closing) != 1:
            return False
        first, last = entry[0], closing[0]
        if (first.dedup_key.exec_id.value != execs[0]
                or first.side is not entry_side or last.side is not exit_side
                or first.quantity.value != quantity or last.quantity.value != quantity
                or first.price.value != average
                or not first.exchange_timestamp_ms <= attempted <= command.created_at_ms
                        <= last.exchange_timestamp_ms <= command.updated_at_ms
                or first.exchange_timestamp_ms >= last.exchange_timestamp_ms):
            return False
        trade = self.get_robot_trade("robot-trade-" + candidate_id)
        if (trade is None or trade.candidate_id != candidate_id
                or trade.trading_account_id != account or trade.symbol != symbol
                or trade.direction != direction or trade.entry_path != entry_path
                or trade.pattern != candidate.signal_snapshot.get("pattern")
                or trade.entry_position_version != version or trade.entry_quantity != quantity
                or trade.average_entry != average or trade.entry_time_ms != first.exchange_timestamp_ms
                or trade.exit_time_ms != last.exchange_timestamp_ms
                or trade.exit_price != last.price.value
                or trade.exit_reason not in {"MANUAL", "EMERGENCY_CLOSE", "EMERGENCY_PROTECTION_FAILURE"}
                or trade.fees_costs_usdt != first.fee + last.fee
                or trade.realized_pnl_usdt != quantity * (
                    last.price.value - average if direction == "LONG" else average - last.price.value)):
            return False
        fills = self.load_executions_for_symbol(account, symbol)
        if any(f.dedup_key.category is not Category.LINEAR
               or f.dedup_key.trading_account_id != account or f.symbol != symbol
               for f in fills):
            return False
        if any(a.exchange_timestamp_ms >= b.exchange_timestamp_ms
               for a, b in zip(fills, fills[1:])):
            return False
        def net(items):
            return sum((f.quantity.value if f.side is OrderSide.BUY else -f.quantity.value
                        for f in items), Decimal(0))
        prior = [f for f in fills if f.exchange_timestamp_ms < first.exchange_timestamp_ms]
        window = [f for f in fills if first.exchange_timestamp_ms <= f.exchange_timestamp_ms
                  <= last.exchange_timestamp_ms]
        suffix = [f for f in fills if f.exchange_timestamp_ms > last.exchange_timestamp_ms]
        if (net(prior) != 0 or window != [first, last]
                or any(f.order_id.value in orders + [command.exchange_order_id.value] for f in suffix)):
            return False
        position = self.get_position_projection(PositionKey(account, Category.LINEAR, symbol, 0))
        remaining = net(suffix)
        side = PositionSide.LONG if remaining > 0 else PositionSide.SHORT if remaining < 0 else PositionSide.FLAT
        if (position is None or position.sync_state != "synced"
                or position.version != version + 1 + len(suffix)
                or position.updated_at_ms < (suffix[-1] if suffix else last).exchange_timestamp_ms
                or position.side is not side or position.quantity.value != abs(remaining)
                or (remaining == 0 and (position.average_entry is not None
                                        or position.engaged_notional.value != 0))):
            return False
        settled_at = last.exchange_timestamp_ms
        later_limits = {o.order_id.value for o in self.load_active_paper_limits(account, symbol)
                        if o.created_at_ms > settled_at and o.order_id.value not in orders}
        return not (
            any(c.approved_at_ms is None or c.approved_at_ms <= settled_at
                for c in self.load_active_robot_candidates_for_symbol(account, symbol))
            or any(o.order_id.value not in later_limits
                   for o in self.load_active_paper_limits(account, symbol))
            or any(oid not in later_limits for oid in self.load_active_robot_entry_orders(account, symbol))
            or any(c.trading_account_id == account and c.symbol == symbol
                   and (c.created_at_ms <= settled_at or c.command_id == identity.command_id
                        or c.order_link_id == identity.order_link_id)
                   for c in self.load_unfinished_commands())
            or any(o.symbol == symbol for o in self.load_unresolved_paper_protection_obligations(account))
            or any(t.symbol == symbol and (t.candidate_id == candidate_id or t.entry_time_ms <= settled_at)
                   for t in self.load_open_robot_trades(account))
        )

    def _box_emergency_intent_terminal_proven(
        self, account: TradingAccountId, symbol: Symbol,
        candidate_id: str, intent: dict[str, object],
    ) -> bool:
        """Release only the exact Box EXIT-0 after its own settled FLAT proof.

        This derives a symbol marker from existing immutable ownership; it
        never dispatches or repairs an order, nor opens account admission.
        Terminal candidate status alone is insufficient to erase UNKNOWN.
        """
        if not self._connection.in_transaction:
            with self.read_snapshot():
                return self._box_emergency_intent_terminal_proven(account, symbol, candidate_id, intent)
        candidate = self.get_robot_candidate(candidate_id)
        if (
            candidate is None or candidate.trading_account_id != account
            or candidate.symbol != symbol
            or candidate.status not in {"CLOSED", "INVALIDATED"}
            or candidate.signal_snapshot.get("pattern") != "IKIGAI_BOX"
        ):
            return False
        source_id = candidate.signal_snapshot.get("source_box_candidate_id")
        if not isinstance(source_id, str) or not source_id:
            return False
        source = self.get_robot_candidate(source_id)
        if (
            source is None or source.trading_account_id != account
            or source.symbol != symbol or source.status != "BOX_PLAN_ONLY"
            or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"
        ):
            return False
        order_id = str(intent["order_id"])
        ownership = self.load_box_order_ownership(source_id)
        owned_ids = {item.order_id.value for item in ownership}
        owned_exit = [
            item for item in ownership
            if item.role == "EXIT" and item.slot == 0 and item.order_id.value == order_id
        ]
        if len(owned_exit) != 1:
            return False
        fills = self.load_executions_for_order(account, OrderId(order_id))
        try:
            quantity = Decimal(str(intent["quantity"]))
        except (KeyError, ValueError, InvalidOperation, TypeError):
            return False
        if not (
            quantity.is_finite() and quantity > 0
            and len(fills) == 1 and fills[0].symbol == symbol
            and fills[0].dedup_key.trading_account_id == account
            and fills[0].quantity.value == quantity
            and fills[0].dedup_key.category is Category.LINEAR
            and fills[0].side.value == intent.get("side")
        ):
            return False
        exit_at = fills[0].exchange_timestamp_ms
        proof = self._prove_box_owned_position(
            source_id, terminal_exit_at_ms=exit_at, _terminal_ownership=ownership,
        )
        if not (
            proof.entry_quantity > 0 and proof.exit_quantity == proof.entry_quantity
            and proof.remaining_quantity == 0 and proof.last_execution_at_ms == exit_at
        ):
            return False
        position = self.get_position_projection(PositionKey(
            account, Category.LINEAR, symbol, 0,
        ))
        if not (
            position is not None and position.sync_state == "synced"
            and position.version == proof.position_version
            and position.updated_at_ms >= exit_at
        ):
            return False
        trade = self.get_robot_trade("robot-trade-" + candidate_id)
        if candidate.status == "CLOSED":
            if not (
                trade is not None and trade.candidate_id == candidate_id
                and trade.trading_account_id == account and trade.symbol == symbol
                and trade.exit_reason == "EMERGENCY_PROTECTION_FAILURE"
                and trade.exit_time_ms == fills[0].exchange_timestamp_ms
            ):
                return False
        elif trade is not None:
            # APPROVED->INVALIDATED follows a proven FLAT with no OPEN trade.
            return False
        # Current unrelated lifecycles must not resurrect a settled marker.
        # Old, owned or chronologically ambiguous working evidence still fences.
        settled_at = max(exit_at, candidate.updated_at_ms)
        active_limits = self.load_active_paper_limits(account, symbol)
        later_limit_ids = {
            item.order_id.value for item in active_limits
            if item.created_at_ms > settled_at and item.order_id.value not in owned_ids
        }
        return not (
            any(item.candidate_id == candidate_id
                or item.signal_snapshot.get("source_box_candidate_id") == source_id
                or item.approved_at_ms is None or item.approved_at_ms <= settled_at
                for item in self.load_active_robot_candidates_for_symbol(account, symbol))
            or any(item.order_id.value not in later_limit_ids for item in active_limits)
            or any(oid not in later_limit_ids
                   for oid in self.load_active_robot_entry_orders(account, symbol))
            or any(item.trading_account_id == account and item.symbol == symbol
                   and (item.created_at_ms <= settled_at
                        or item.command_id.value == intent.get("command_id")
                        or item.order_link_id == intent.get("order_link_id")
                        or (item.exchange_order_id is not None
                            and item.exchange_order_id.value in owned_ids))
                   for item in self.load_unfinished_commands())
            or any(item.symbol == symbol for item in
                   self.load_unresolved_paper_protection_obligations(account))
            or any(item.symbol == symbol and (
                       item.candidate_id == candidate_id or item.entry_time_ms <= settled_at
                   ) for item in self.load_open_robot_trades(account))
        )

    def robot_account_quarantines(
        self, trading_account_id: TradingAccountId,
    ) -> dict[str, tuple[str, ...]]:
        """Report durable emergency, catapult and unresolved protection symbol fences.

        Keep the listing aligned with the exact admission/fill predicate.
        This reports local scope, not a certificate of independent account risk.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT symbol FROM robot_candidates
               WHERE trading_account_id=? AND robot_state_json IS NOT NULL
                 AND (
                    json_type(robot_state_json, '$.execution.emergency_close_pending') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.emergency_close_intent') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.box_emergency_close_intent') IS NOT NULL
                    OR json_type(robot_state_json, '$.execution.wedge_catapult_intent') IS NOT NULL
                 )
               UNION
               SELECT symbol FROM paper_protection_obligations
               WHERE trading_account_id=? AND status!='RESOLVED'
               ORDER BY symbol""",
            (trading_account_id.value, trading_account_id.value),
        )
        result: dict[str, tuple[str, ...]] = {}
        for row in rows:
            symbol = Symbol(str(row["symbol"]))
            pending = self.robot_symbol_quarantine_candidate_ids(
                trading_account_id, symbol,
            )
            if pending:
                result[symbol.value] = pending
        return result

    def load_robot_candidates_for_symbol(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> tuple[RobotCandidateRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM robot_candidates
               WHERE trading_account_id=? AND symbol=?
               ORDER BY approved_at_ms, candidate_id""",
            (trading_account_id.value, symbol.value),
        )
        return tuple(_robot_candidate_from_row(row) for row in rows)

    def load_active_robot_candidates_for_symbol(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> tuple[RobotCandidateRecord, ...]:
        """Hot protection ingress: only candidates with executable lifecycle.

        Terminal history remains available through load_robot_candidates_for_symbol;
        closed/invalidated/expired snapshots must not be parsed on every quote.
        Same order and strict snapshot integrity validation for active rows.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM robot_candidates
               WHERE trading_account_id=? AND symbol=?
                 AND status IN ('APPROVED', 'OPEN')
               ORDER BY approved_at_ms, candidate_id""",
            (trading_account_id.value, symbol.value),
        )
        return tuple(_robot_candidate_from_row(row) for row in rows)

    def prove_approved_candidate_never_traded(
        self, candidate: RobotCandidateRecord,
    ) -> bool:
        """Owner-side, read-only proof for a frozen legacy APPROVED idea.

        Missing order identity is not nonexecution evidence. Check every
        durable command/limit/fill ledger since approval and all current
        symbol owners before an incident-scoped caller may invalidate it.
        A missing position row is permissible for a truly never-traded idea.
        """
        self._assert_owner()
        if (candidate.status != "APPROVED"
                or type(candidate.approved_at_ms) is not int
                or candidate.approved_at_ms <= 0):
            return False
        account = candidate.trading_account_id.value
        symbol = candidate.symbol.value
        approved_at = candidate.approved_at_ms
        row = self._connection.execute(
            "SELECT COUNT(*) FROM robot_candidates WHERE trading_account_id=? "
            "AND symbol=? AND (status IS NULL OR status IN ('APPROVED','OPEN'))",
            (account, symbol),
        ).fetchone()
        if row is None or row[0] != 1:
            return False
        for side, quantity, sync in self._connection.execute(
            "SELECT side, quantity, sync_state FROM position_projections "
            "WHERE trading_account_id=? AND symbol=?", (account, symbol),
        ):
            try:
                value = Decimal(str(quantity))
            except (InvalidOperation, ValueError, TypeError):
                return False
            if (side != "Flat" or not value.is_finite() or value != 0
                    or sync not in ("synced", "synchronized")):
                return False
        # Only a fully witnessed, *earlier* cancelled LIMIT may have a
        # partial fill without belonging to this newly approved candidate.
        # Compare durable timestamps and exact order-linked executions, never
        # infer nonexecution from the terminal "cancelled" status alone.
        for order_id, raw_filled, created_at, updated_at in self._connection.execute(
            "SELECT order_id, filled_quantity, created_at_ms, updated_at_ms "
            "FROM paper_limit_orders "
            "WHERE trading_account_id=? AND symbol=? AND status='cancelled'",
            (account, symbol),
        ):
            try:
                filled = Decimal(str(raw_filled))
            except (InvalidOperation, ValueError, TypeError):
                return False
            if not filled.is_finite() or filled < 0:
                return False
            if filled == 0:
                continue
            if (type(created_at) is not int or type(updated_at) is not int
                    or not 0 <= created_at <= updated_at < approved_at):
                return False
            executions = self._connection.execute(
                "SELECT symbol, quantity, exchange_timestamp_ms FROM executions "
                "WHERE trading_account_id=? AND order_id=?",
                (account, order_id),
            ).fetchall()
            if not executions:
                return False
            total = Decimal("0")
            for executed_symbol, raw_qty, executed_at in executions:
                try:
                    qty = Decimal(str(raw_qty))
                except (InvalidOperation, ValueError, TypeError):
                    return False
                if (executed_symbol != symbol or not qty.is_finite() or qty <= 0
                        or type(executed_at) is not int
                        or not created_at <= executed_at < approved_at):
                    return False
                total += qty
            if total != filled:
                return False
        for table, predicate, params in (
            ("robot_trades", "candidate_id=?", (candidate.candidate_id,)),
            ("executions", "symbol=? AND exchange_timestamp_ms>=?",
             (symbol, approved_at)),
            ("paper_limit_orders", "symbol=? AND "
             "(status IS NULL OR status NOT IN ('filled','cancelled') "
             "OR (created_at_ms>=? AND status!='cancelled'))",
             (symbol, approved_at)),
            ("trading_commands", "symbol=? AND "
             "(current_state IS NULL OR current_state NOT IN "
             "('filled','cancelled','amended','rejected','failed','owner_attested_closed') "
             "OR (created_at_ms>=? AND current_state NOT IN "
             "('cancelled','amended','rejected','failed')))",
             (symbol, approved_at)),
            ("paper_protection_obligations", "symbol=? AND "
             "(status IS NULL OR status!='RESOLVED')", (symbol,)),
            ("reconciliation_checkpoints", "symbol=? AND completed_at_ms IS NULL",
             (symbol,)),
        ):
            if self._connection.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id=? "
                f"AND ({predicate}) LIMIT 1", (account, *params),
            ).fetchone() is not None:
                return False
        return True

    def load_pristine_targeting_proofs(
        self, account: TradingAccountId,
    ) -> tuple[RobotPristineTargetingProof, ...]:
        """Batch the strict common subset of targeting/nonexecution proofs.

        Returned candidates have no durable symbol mutation at all.  This is
        deliberately narrower than ``prove_approved_candidate_never_traded``
        (which can accept fully witnessed old cancelled orders); callers must
        retain that canonical method as the fallback for every omitted row.
        The caller owns the admission transaction, so this is not a cache.
        """
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT c.candidate_id, a.attempt_index, a.reserved_risk_usdt
               FROM robot_candidates c
               LEFT JOIN robot_reentry_attempts a
                 ON a.trading_account_id=c.trading_account_id
                AND a.candidate_id=c.candidate_id
               WHERE c.trading_account_id=?
                 AND c.status='APPROVED'
                 AND typeof(c.approved_at_ms)='integer' AND c.approved_at_ms>0
                 AND (SELECT COUNT(*) FROM robot_candidates active
                      WHERE active.trading_account_id=c.trading_account_id
                        AND active.symbol=c.symbol
                        AND (active.status IS NULL OR active.status IN ('APPROVED','OPEN'))) = 1
                 AND NOT EXISTS (SELECT 1 FROM position_projections p
                     WHERE p.trading_account_id=c.trading_account_id AND p.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM paper_limit_orders l
                     WHERE l.trading_account_id=c.trading_account_id AND l.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM executions e
                     WHERE e.trading_account_id=c.trading_account_id AND e.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM trading_commands x
                     WHERE x.trading_account_id=c.trading_account_id AND x.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM paper_protection_obligations o
                     WHERE o.trading_account_id=c.trading_account_id AND o.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM reconciliation_checkpoints r
                     WHERE r.trading_account_id=c.trading_account_id AND r.symbol=c.symbol)
                 AND NOT EXISTS (SELECT 1 FROM protection_projections p
                     WHERE p.trading_account_id=c.trading_account_id
                       AND p.category='linear' AND p.symbol=c.symbol AND p.position_idx=0)
                 AND NOT EXISTS (SELECT 1 FROM robot_trades t
                     WHERE t.trading_account_id=c.trading_account_id
                       AND t.candidate_id=c.candidate_id)
                 AND NOT EXISTS (
                     SELECT 1 FROM robot_trades t
                     JOIN robot_reentry_attempts peer
                       ON peer.trading_account_id=t.trading_account_id
                      AND peer.candidate_id=t.candidate_id
                     WHERE a.campaign_id IS NOT NULL
                       AND peer.trading_account_id=a.trading_account_id
                       AND peer.campaign_id=a.campaign_id)
               ORDER BY c.approved_at_ms, c.candidate_id""",
            (account.value,),
        ).fetchall()
        proofs = []
        for row in rows:
            proofs.append(RobotPristineTargetingProof(
                candidate_id=row["candidate_id"],
                attempt_index=(None if row["attempt_index"] is None
                               else int(row["attempt_index"])),
                # Parse only for Wedge below.  A malformed risk on another
                # pattern must retain the canonical fallback's exact result.
                reserved_risk_usdt=row["reserved_risk_usdt"],
            ))
        return tuple(proofs)

    def save_robot_candidate_state(
        self, candidate_id: str, *, status: str, robot_state: dict[str, object],
        expected_revision: int, updated_at_ms: int,
    ) -> RobotCandidateRecord:
        self._assert_owner()
        if status not in ROBOT_CANDIDATE_STATUSES or expected_revision < 0 or updated_at_ms < 0:
            raise ValueError("invalid Robot candidate state update")
        state_json = _canonical_json(robot_state)
        context = (nullcontext() if getattr(self, "_robot_admission_transaction", False)
                   else self._transaction())
        with context:
            current = self._connection.execute(
                "SELECT status, state_revision FROM robot_candidates WHERE candidate_id=?", (candidate_id,),
            ).fetchone()
            if current is None:
                raise PersistenceError("Robot candidate does not exist")
            if current["state_revision"] != expected_revision:
                raise ConcurrentUpdate("Robot candidate state changed")
            if status not in ROBOT_CANDIDATE_TRANSITIONS[current["status"]]:
                raise PersistenceError("Robot candidate lifecycle cannot move backwards")
            cursor = self._connection.execute(
                """UPDATE robot_candidates
                   SET status=?, robot_state_json=?, state_revision=state_revision+1, updated_at_ms=?
                   WHERE candidate_id=? AND state_revision=? AND updated_at_ms<=?""",
                (status, state_json, updated_at_ms, candidate_id, expected_revision, updated_at_ms),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Robot candidate state changed or timestamp regressed")
        return self.get_robot_candidate(candidate_id)  # type: ignore[return-value]

    def create_robot_trade(
        self, *, trade_id: str, trading_account_id: TradingAccountId, candidate_id: str,
        symbol: Symbol, direction: str, pattern: str, source_timeframe: str,
        signal_time_ms: int, entry_time_ms: int, entry_path: str, actual_wv: Decimal,
        average_entry: Decimal, stop_price: Decimal, take_price: Decimal,
        entry_quantity: Decimal, entry_position_version: int,
        created_at_ms: int,
        recovery_state: dict[str, object] | None = None,
        recovery_expected_revision: int | None = None,
        recovery_closed_take: tuple[int, Decimal, Decimal, Decimal, Decimal] | None = None,
    ) -> tuple[RobotTradeRecord, bool]:
        """entry_quantity/entry_position_version are the owner-frozen D2.3
        ownership attestation (CR-PAPER-PROTECTION-LIFECYCLE-001): the
        Robot's own entry fill quantity and the position_projections.version
        watermark observed right after that entry finalized. Both are
        required here -- only pre-existing (v17) rows migrated before this
        attestation existed may lack them, and D2.3 dispatch fails closed on
        that absence rather than guessing."""
        self._assert_owner()
        # Legacy protected post-fill recovery is atomic: do not leave an OPEN
        # trade with a still-pending emergency marker, or vice versa, on crash.
        recovery = recovery_state is not None or recovery_expected_revision is not None
        if recovery:
            if (not isinstance(recovery_state, dict)
                    or type(recovery_expected_revision) is not int
                    or recovery_expected_revision < 0):
                raise ValueError("protected post-fill recovery needs state and CAS revision")
            execution = recovery_state.get("execution")
            if (not isinstance(execution, dict)
                    or "emergency_close_pending" in execution
                    or "emergency_close_intent" in execution
                    or not isinstance(execution.get("protected_postfill_recovery"), dict)):
                raise ValueError("protected post-fill recovery state is not terminalized")
            recovery_json = _canonical_json(recovery_state)
        else:
            recovery_json = None
        # Exact already-TAKE-closed legacy recovery: trade, final economics
        # and candidate CLOSED state must commit in the SAME CAS transaction.
        closed_values = (None, None, None, None, None, None)
        if recovery_closed_take is not None:
            if not recovery or len(recovery_closed_take) != 5:
                raise ValueError("closed TAKE recovery requires atomic CAS state")
            exit_at, exit_price, gross, net_pct, fees = recovery_closed_take
            if (type(exit_at) is not int or exit_at < entry_time_ms
                    or exit_at > created_at_ms or exit_price <= 0 or fees < 0):
                raise ValueError("invalid recovered TAKE economics")
            closed_values = (
                exit_at, _decimal_text(exit_price), "TAKE",
                _decimal_text(gross), _decimal_text(net_pct), _decimal_text(fees),
            )
        if not trade_id.strip() or direction not in ROBOT_DIRECTIONS or entry_path not in ROBOT_ENTRY_PATHS:
            raise ValueError("invalid Robot trade identity, direction or entry path")
        if (
            not pattern.strip() or not source_timeframe.strip() or signal_time_ms < 0
            or entry_time_ms < signal_time_ms or created_at_ms < entry_time_ms
        ):
            raise ValueError("invalid Robot trade source or timestamps")
        decimals = (actual_wv, average_entry, stop_price, take_price)
        for value in decimals:
            _decimal_text(value)
        if not (Decimal("0") < actual_wv <= Decimal("1")) or any(value <= 0 for value in decimals[1:]):
            raise ValueError("invalid Robot trade size or price")
        _decimal_text(entry_quantity)
        if entry_quantity <= 0:
            raise ValueError("invalid Robot trade entry quantity")
        if entry_position_version < 1:
            raise ValueError("invalid Robot trade entry position version")
        values = (
            trade_id, trading_account_id.value, candidate_id, symbol.value, direction, pattern,
            source_timeframe, signal_time_ms, entry_time_ms, entry_path,
            *(_decimal_text(value) for value in decimals),
            *closed_values, 1, created_at_ms, created_at_ms,
            _decimal_text(entry_quantity), entry_position_version,
        )
        with self._transaction():
            existing = self._connection.execute(
                "SELECT * FROM robot_trades WHERE trade_id=?", (trade_id,),
            ).fetchone()
            if existing is not None:
                record = _robot_trade_from_row(existing)
                same = (
                    record.trading_account_id == trading_account_id
                    and record.candidate_id == candidate_id and record.symbol == symbol
                    and record.direction == direction and record.pattern == pattern
                    and record.source_timeframe == source_timeframe
                    and record.signal_time_ms == signal_time_ms and record.entry_time_ms == entry_time_ms
                    and record.entry_path == entry_path and record.actual_wv == actual_wv
                    and record.average_entry == average_entry and record.stop_price == stop_price
                    and record.take_price == take_price
                    and record.entry_quantity == entry_quantity
                    and record.entry_position_version == entry_position_version
                    and (recovery_closed_take is None or (
                        record.exit_time_ms, record.exit_price, record.exit_reason,
                        record.realized_pnl_usdt, record.realized_pnl_pct,
                        record.fees_costs_usdt,
                    ) == (
                        recovery_closed_take[0], recovery_closed_take[1], "TAKE",
                        *recovery_closed_take[2:],
                    ))
                )
                if not same:
                    raise DuplicateIdentity("Robot trade identity conflicts with durable trade")
                return record, False
            candidate = self._connection.execute(
                "SELECT * FROM robot_candidates WHERE candidate_id=?", (candidate_id,),
            ).fetchone()
            if candidate is None:
                raise PersistenceError("Robot trade candidate does not exist")
            candidate_record = _robot_candidate_from_row(candidate)
            if (
                candidate_record.trading_account_id != trading_account_id
                or candidate_record.symbol != symbol
                or candidate_record.status != "APPROVED"
            ):
                raise PersistenceError("Robot trade candidate scope or lifecycle is not admissible")
            try:
                self._connection.execute(
                    "INSERT INTO robot_trades VALUES (" + ",".join("?" for _ in values) + ")", values,
                )
                if recovery:
                    status = "CLOSED" if recovery_closed_take is not None else "OPEN"
                    cursor = self._connection.execute(
                        """UPDATE robot_candidates
                           SET status=?, robot_state_json=?,
                               state_revision=state_revision+1, updated_at_ms=?
                           WHERE candidate_id=? AND status='APPROVED'
                             AND state_revision=? AND updated_at_ms<=?""",
                        (status, recovery_json, created_at_ms, candidate_id,
                         recovery_expected_revision, created_at_ms),
                    )
                else:
                    cursor = self._connection.execute(
                        """UPDATE robot_candidates SET status='OPEN', updated_at_ms=?
                           WHERE candidate_id=? AND status='APPROVED' AND updated_at_ms<=?""",
                        (created_at_ms, candidate_id, created_at_ms),
                    )
                if cursor.rowcount != 1:
                    raise ConcurrentUpdate("Robot candidate changed before trade creation")
            except sqlite3.IntegrityError as exc:
                raise PersistenceError("cannot create Robot trade from durable candidate") from exc
        return self.get_robot_trade(trade_id), True  # type: ignore[return-value]

    def get_robot_trade(self, trade_id: str) -> RobotTradeRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM robot_trades WHERE trade_id=?", (trade_id,),
        ).fetchone()
        return _robot_trade_from_row(row) if row is not None else None

    def refresh_open_robot_trade_entry_attestation(
        self, trade_id: str, *, trading_account_id: TradingAccountId,
        candidate_id: str, symbol: Symbol, average_entry: Decimal,
        entry_quantity: Decimal, entry_position_version: int, updated_at_ms: int,
    ) -> tuple[RobotTradeRecord, bool]:
        """Persist a caller-proven aggregate entry without changing trade terms."""
        self._assert_owner()
        average_text = _decimal_text(average_entry)
        quantity_text = _decimal_text(entry_quantity)
        if average_entry <= 0 or entry_quantity <= 0 or type(entry_position_version) is not int or entry_position_version < 1:
            raise ValueError("invalid Robot entry attestation")
        if type(updated_at_ms) is not int or updated_at_ms < 0:
            raise ValueError("invalid Robot entry attestation timestamp")
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM robot_trades WHERE trade_id=?", (trade_id,),
            ).fetchone()
            if row is None:
                raise PersistenceError("Robot trade does not exist")
            trade = _robot_trade_from_row(row)
            candidate = self.get_robot_candidate(candidate_id)
            if (
                trade.exit_time_ms is not None or candidate is None
                or candidate.status != "OPEN"
                or trade.trading_account_id != trading_account_id
                or trade.candidate_id != candidate_id or trade.symbol != symbol
                or candidate.trading_account_id != trading_account_id
                or candidate.symbol != symbol
            ):
                raise PersistenceError("Robot trade or candidate is not OPEN in the expected scope")
            if trade.entry_quantity is None or trade.entry_position_version is None:
                raise PersistenceError("Robot trade has no durable entry attestation")
            if (
                trade.average_entry == average_entry
                and trade.entry_quantity == entry_quantity
                and trade.entry_position_version == entry_position_version
            ):
                return trade, False
            if (entry_quantity < trade.entry_quantity
                    or entry_position_version <= trade.entry_position_version
                    or updated_at_ms < trade.updated_at_ms):
                raise ImmutableExecutionConflict("Robot entry attestation conflicts or regresses")
            cursor = self._connection.execute(
                """UPDATE robot_trades
                   SET average_entry=?, entry_quantity=?, entry_position_version=?,
                       updated_at_ms=?, version=version+1
                   WHERE trade_id=? AND version=? AND exit_time_ms IS NULL""",
                (average_text, quantity_text, entry_position_version,
                 updated_at_ms, trade_id, trade.version),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Robot trade changed before entry attestation refresh")
        return self.get_robot_trade(trade_id), True  # type: ignore[return-value]

    def refresh_open_box_trade_terms(
        self, trade_id: str, *, trading_account_id: TradingAccountId,
        candidate_id: str, symbol: Symbol, average_entry: Decimal,
        entry_quantity: Decimal, entry_position_version: int,
        stop_price: Decimal, updated_at_ms: int,
    ) -> tuple[RobotTradeRecord, bool]:
        """Refresh proven Box aggregate entry and STOP without widening risk."""
        self._assert_owner()
        for value in (average_entry, entry_quantity, stop_price):
            _decimal_text(value)
        if (
            average_entry <= 0 or entry_quantity <= 0 or stop_price <= 0
            or type(entry_position_version) is not int or entry_position_version < 1
            or type(updated_at_ms) is not int or updated_at_ms < 0
        ):
            raise ValueError("invalid Box trade refresh")
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM robot_trades WHERE trade_id=?", (trade_id,),
            ).fetchone()
            if row is None:
                raise PersistenceError("Robot trade does not exist")
            trade = _robot_trade_from_row(row)
            candidate = self.get_robot_candidate(candidate_id)
            if (
                trade.exit_time_ms is not None or trade.pattern != "IKIGAI_BOX"
                or candidate is None or candidate.status != "OPEN"
                or trade.trading_account_id != trading_account_id
                or trade.candidate_id != candidate_id or trade.symbol != symbol
                or candidate.trading_account_id != trading_account_id
                or candidate.symbol != symbol
                or trade.entry_quantity is None or trade.entry_position_version is None
            ):
                raise PersistenceError("Box trade or candidate is not OPEN in the expected scope")
            if trade.direction == "LONG" and stop_price < trade.stop_price:
                raise ImmutableExecutionConflict("LONG Box STOP cannot widen")
            if trade.direction == "SHORT" and stop_price > trade.stop_price:
                raise ImmutableExecutionConflict("SHORT Box STOP cannot widen")
            if (
                trade.average_entry == average_entry
                and trade.entry_quantity == entry_quantity
                and trade.entry_position_version == entry_position_version
                and trade.stop_price == stop_price
            ):
                return trade, False
            if (
                entry_quantity < trade.entry_quantity
                or entry_position_version <= trade.entry_position_version
                or updated_at_ms < trade.updated_at_ms
            ):
                raise ImmutableExecutionConflict("Box trade refresh conflicts or regresses")
            cursor = self._connection.execute(
                """UPDATE robot_trades
                   SET average_entry=?, entry_quantity=?, entry_position_version=?,
                       stop_price=?, updated_at_ms=?, version=version+1
                   WHERE trade_id=? AND version=? AND exit_time_ms IS NULL""",
                (
                    _decimal_text(average_entry), _decimal_text(entry_quantity),
                    entry_position_version, _decimal_text(stop_price), updated_at_ms,
                    trade_id, trade.version,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Box trade changed before refresh")
        return self.get_robot_trade(trade_id), True  # type: ignore[return-value]

    def close_robot_trade(
        self, trade_id: str, *, exit_time_ms: int, exit_price: Decimal, exit_reason: str,
        realized_pnl_usdt: Decimal, realized_pnl_pct: Decimal,
        fees_costs_usdt: Decimal | None, updated_at_ms: int,
    ) -> tuple[RobotTradeRecord, bool]:
        self._assert_owner()
        if exit_reason not in ROBOT_EXIT_REASONS:
            raise ValueError("unsupported Robot exit reason")
        for value in (exit_price, realized_pnl_usdt, realized_pnl_pct):
            _decimal_text(value)
        if fees_costs_usdt is not None:
            _decimal_text(fees_costs_usdt)
        if exit_price <= 0:
            raise ValueError("invalid Robot exit economics")
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM robot_trades WHERE trade_id=?", (trade_id,),
            ).fetchone()
            if row is None:
                raise PersistenceError("Robot trade does not exist")
            record = _robot_trade_from_row(row)
            proposed = (exit_time_ms, exit_price, exit_reason, realized_pnl_usdt,
                        realized_pnl_pct, fees_costs_usdt)
            current = (record.exit_time_ms, record.exit_price, record.exit_reason,
                       record.realized_pnl_usdt, record.realized_pnl_pct, record.fees_costs_usdt)
            if record.exit_time_ms is not None:
                if current != proposed:
                    raise ImmutableExecutionConflict("Robot trade already closed with different evidence")
                return record, False
            if exit_time_ms < record.entry_time_ms or updated_at_ms < record.created_at_ms:
                raise ValueError("invalid Robot close timestamps")
            self._connection.execute(
                """UPDATE robot_trades SET exit_time_ms=?, exit_price=?, exit_reason=?,
                   realized_pnl_usdt=?, realized_pnl_pct=?, fees_costs_usdt=?, version=version+1,
                   updated_at_ms=? WHERE trade_id=?""",
                (exit_time_ms, _decimal_text(exit_price), exit_reason,
                 _decimal_text(realized_pnl_usdt), _decimal_text(realized_pnl_pct),
                 _optional_decimal_value(fees_costs_usdt), updated_at_ms, trade_id),
            )
            cursor = self._connection.execute(
                """UPDATE robot_candidates SET status='CLOSED', updated_at_ms=?
                   WHERE candidate_id=? AND status='OPEN' AND updated_at_ms<=?""",
                (updated_at_ms, record.candidate_id, updated_at_ms),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Robot candidate changed before trade close")
        return self.get_robot_trade(trade_id), True  # type: ignore[return-value]

    def correct_box_take_race_from_proven_stop(
        self, *, trade_id: str, obligation_id: str,
        exit_time_ms: int, exit_price: Decimal, realized_pnl_usdt: Decimal,
        realized_pnl_pct: Decimal, fees_costs_usdt: Decimal,
        updated_at_ms: int,
    ) -> bool:
        """One narrowly proven Box STOP/TAKE race correction, never a general rewrite.

        Only the misclassified reason may change. All persisted economics and
        timestamps must EXACTLY agree with the independently reconstructed Box
        journal. The durable STOP obligation's own execution must exist and
        match the last exit. FLAT/zero is mandatory. All other conflicts fail.
        The obligation stays DISPATCHING until the caller separately finalizes.
        """
        self._assert_owner()
        with self._transaction():
            trade = self.get_robot_trade(trade_id)
            obligation = self.get_paper_protection_obligation(obligation_id)
            if (
                trade is None or obligation is None
                or trade.pattern != "IKIGAI_BOX"
                or trade.exit_reason != "TAKE"
                or trade.exit_time_ms != exit_time_ms
                or trade.exit_price != exit_price
                or trade.realized_pnl_usdt != realized_pnl_usdt
                or trade.realized_pnl_pct != realized_pnl_pct
                or trade.fees_costs_usdt != fees_costs_usdt
                or obligation.trade_id != trade_id
                or obligation.trading_account_id != trade.trading_account_id
                or obligation.symbol != trade.symbol
                or obligation.winning_leg != "STOP"
                or obligation.status != "DISPATCHING"
                or updated_at_ms < trade.updated_at_ms
                or updated_at_ms < obligation.updated_at_ms
            ):
                return False
            execution = self.get_execution(ExecutionDedupKey(
                trade.trading_account_id, Category.LINEAR, obligation.exec_id,
            ))
            if (
                execution is None or execution.symbol != trade.symbol
                or execution.order_id != obligation.order_id
                or execution.exchange_timestamp_ms != exit_time_ms
            ):
                return False
            position = self.get_position_projection(PositionKey(
                trade.trading_account_id, Category.LINEAR, trade.symbol, 0,
            ))
            if (
                position is None or position.side is not PositionSide.FLAT
                or position.quantity.value != Decimal("0")
            ):
                return False
            cursor = self._connection.execute(
                """UPDATE robot_trades
                   SET exit_reason='STOP', version=version+1, updated_at_ms=?
                   WHERE trade_id=? AND version=? AND exit_reason='TAKE'
                     AND exit_time_ms=? AND updated_at_ms<=?""",
                (updated_at_ms, trade_id, trade.version, exit_time_ms, updated_at_ms),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("Box STOP/TAKE race correction revision changed")
            return True

    def load_open_robot_trades(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[RobotTradeRecord, ...]:
        """Return every durable non-terminal Robot trade for one account."""

        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM robot_trades
               WHERE trading_account_id=? AND exit_time_ms IS NULL
               ORDER BY created_at_ms, trade_id""",
            (trading_account_id.value,),
        ).fetchall()
        return tuple(_robot_trade_from_row(row) for row in rows)

    def load_robot_trades_with_events_since(
        self, trading_account_id: TradingAccountId, since_ms: int,
    ) -> tuple[RobotTradeRecord, ...]:
        """Read-only: Robot trades opened or closed at or after ``since_ms``."""

        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM robot_trades
               WHERE trading_account_id=? AND (entry_time_ms>=? OR exit_time_ms>=?)
               ORDER BY entry_time_ms, trade_id""",
            (trading_account_id.value, since_ms, since_ms),
        ).fetchall()
        return tuple(_robot_trade_from_row(row) for row in rows)

    def get_open_robot_trade_for_symbol(
        self, trading_account_id: TradingAccountId, symbol: Symbol,
    ) -> RobotTradeRecord | None:
        """Single non-flat Robot trade for ``symbol``, or None if there is
        none or the attribution is ambiguous (more than one open trade for
        the same symbol) -- ambiguity fails closed rather than guessing which
        trade a quote's evidence belongs to."""
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM robot_trades
               WHERE trading_account_id=? AND symbol=? AND exit_time_ms IS NULL""",
            (trading_account_id.value, symbol.value),
        ).fetchall()
        if len(rows) != 1:
            return None
        return _robot_trade_from_row(rows[0])

    def get_paper_protection_obligation(
        self, obligation_id: str,
    ) -> PaperProtectionObligationRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM paper_protection_obligations WHERE obligation_id=?",
            (obligation_id,),
        ).fetchone()
        return _paper_protection_obligation_from_row(row) if row is not None else None

    def latch_paper_protection_obligation(
        self, *, trade_id: str, protection_version: int, winning_leg: str,
        trigger_price: Decimal, observed_exit_price: Decimal,
        observed_quantity: Decimal, market_event_id: str,
        source_received_at_ms: int,
        source_generation: int,
        source_sequence: int,
        source_update_id: int,
        source_event_at_ms: int,
        source_matching_engine_cts_ms: int | None,
        observed_bid_price: Decimal,
        observed_ask_price: Decimal,
        latched_at_ms: int,
    ) -> tuple[PaperProtectionObligationRecord, bool]:
        self._assert_owner()
        if not isinstance(trade_id, str) or not trade_id.strip():
            raise ValueError("trade_id must be non-empty")
        if protection_version < 1:
            raise ValueError("protection_version must be positive")
        if winning_leg not in PAPER_PROTECTION_WINNING_LEGS:
            raise ValueError("winning_leg must be STOP, TAKE, or EMERGENCY_CLOSE")
        for value in (
            trigger_price, observed_exit_price, observed_quantity,
            observed_bid_price, observed_ask_price,
        ):
            _decimal_text(value)
        if (
            trigger_price <= 0
            or observed_exit_price <= 0
            or observed_quantity <= 0
            or observed_bid_price <= 0
            or observed_ask_price <= 0
        ):
            raise ValueError("protection obligation prices/quantity must be positive")
        if not isinstance(market_event_id, str) or not market_event_id.strip():
            raise ValueError("market_event_id must be non-empty")
        if source_generation < 0 or source_sequence < 0 or source_update_id < 0:
            raise ValueError("protection obligation source identity is invalid")
        if source_event_at_ms < 0:
            raise ValueError("protection obligation source timestamp is invalid")
        if (
            source_matching_engine_cts_ms is not None
            and source_matching_engine_cts_ms < 0
        ):
            raise ValueError("protection obligation matching-engine timestamp is invalid")
        if source_received_at_ms < 0 or latched_at_ms < source_received_at_ms:
            raise ValueError("protection obligation timestamps are invalid")

        existing = self._connection.execute(
            "SELECT * FROM paper_protection_obligations WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        if existing is not None:
            return _paper_protection_obligation_from_row(existing), False

        trade = self._connection.execute(
            "SELECT trading_account_id, symbol, exit_time_ms FROM robot_trades WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        if trade is None:
            raise PersistenceError("Robot trade does not exist")
        if trade["exit_time_ms"] is not None:
            raise PersistenceError("Robot trade is already closed")

        obligation_id, order_id, exec_id = _stable_paper_protection_identities(trade_id)
        try:
            with self._transaction():
                existing = self._connection.execute(
                    "SELECT * FROM paper_protection_obligations WHERE trade_id=?",
                    (trade_id,),
                ).fetchone()
                if existing is not None:
                    return _paper_protection_obligation_from_row(existing), False
                self._connection.execute(
                    """INSERT INTO paper_protection_obligations (
                        obligation_id, trade_id, trading_account_id, symbol,
                        protection_version, winning_leg, trigger_price,
                        observed_exit_price, observed_quantity, market_event_id,
                        source_received_at_ms, latched_at_ms, order_id, exec_id,
                        status, version, updated_at_ms,
                        source_generation, source_sequence, source_update_id,
                        source_event_at_ms, source_matching_engine_cts_ms,
                        observed_bid_price, observed_ask_price
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        'TRIGGERED', 1, ?, ?, ?, ?, ?, ?, ?, ?
                    )""",
                    (
                        obligation_id, trade_id, trade["trading_account_id"], trade["symbol"],
                        protection_version, winning_leg, _decimal_text(trigger_price),
                        _decimal_text(observed_exit_price), _decimal_text(observed_quantity),
                        market_event_id.strip(), source_received_at_ms, latched_at_ms,
                        order_id.value, exec_id.value, latched_at_ms,
                        source_generation, source_sequence, source_update_id,
                        source_event_at_ms, source_matching_engine_cts_ms,
                        _decimal_text(observed_bid_price),
                        _decimal_text(observed_ask_price),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            existing = self._connection.execute(
                "SELECT * FROM paper_protection_obligations WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            if existing is not None:
                return _paper_protection_obligation_from_row(existing), False
            raise DuplicateIdentity(
                "PAPER protection obligation durable identity conflict"
            ) from exc

        created = self.get_paper_protection_obligation(obligation_id)
        if created is None:
            raise PersistenceError("latched PAPER protection obligation disappeared")
        return created, True

    def get_paper_protection_obligation_for_trade(
        self, trade_id: str,
    ) -> PaperProtectionObligationRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM paper_protection_obligations WHERE trade_id=?",
            (trade_id,),
        ).fetchone()
        return _paper_protection_obligation_from_row(row) if row is not None else None

    def load_unresolved_paper_protection_obligations(
        self, trading_account_id: TradingAccountId,
    ) -> tuple[PaperProtectionObligationRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            """SELECT * FROM paper_protection_obligations
               WHERE trading_account_id=? AND status!='RESOLVED'
               ORDER BY latched_at_ms, obligation_id""",
            (trading_account_id.value,),
        ).fetchall()
        return tuple(_paper_protection_obligation_from_row(row) for row in rows)

    def transition_paper_protection_obligation(
        self, obligation_id: str, *, expected_status: str, next_status: str,
        expected_version: int, updated_at_ms: int,
    ) -> PaperProtectionObligationRecord:
        self._assert_owner()
        if (
            expected_status not in PAPER_PROTECTION_OBLIGATION_TRANSITIONS
            or next_status not in PAPER_PROTECTION_OBLIGATION_TRANSITIONS[expected_status]
        ):
            raise ValueError("unsupported PAPER protection obligation transition")
        if expected_version < 1 or updated_at_ms < 0:
            raise ValueError("invalid PAPER protection obligation revision/timestamp")
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE paper_protection_obligations
                   SET status=?, version=version+1, updated_at_ms=?
                   WHERE obligation_id=? AND status=? AND version=? AND updated_at_ms<=?""",
                (
                    next_status, updated_at_ms, obligation_id,
                    expected_status, expected_version, updated_at_ms,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate(
                    "PAPER protection obligation state/version no longer matches"
                )
        current = self.get_paper_protection_obligation(obligation_id)
        if current is None:
            raise PersistenceError("PAPER protection obligation disappeared")
        return current

    def get_reconciliation_checkpoint(
        self, key: PositionKey
    ) -> ReconciliationCheckpointRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """
            SELECT * FROM reconciliation_checkpoints
            WHERE trading_account_id = ? AND category = ? AND symbol = ? AND position_idx = ?
            """,
            (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
        ).fetchone()
        return _checkpoint_from_row(row) if row is not None else None

    def load_reconciliation_checkpoints(self) -> tuple[ReconciliationCheckpointRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            """
            SELECT * FROM reconciliation_checkpoints
            ORDER BY trading_account_id, category, symbol, position_idx
            """
        )
        return tuple(_checkpoint_from_row(row) for row in rows)

    def _paper_shutdown_blocker_locked(self, account: TradingAccountId) -> str | None:
        """Durable quiescence predicate while the caller owns a writer transaction."""
        modes = self._connection.execute(
                "SELECT mode FROM robot_autopilot_state WHERE trading_account_id=?",
                (account.value,),
            ).fetchall()
        if len(modes) != 1 or modes[0][0] != "OFF":
            return "autopilot_not_durably_off"

        rows = self._connection.execute(
                "SELECT side, quantity, sync_state FROM position_projections "
                "WHERE trading_account_id=?",
                (account.value,),
            ).fetchall()
        try:
            if any(
                side is None or side != "Flat" or not Decimal(str(quantity)).is_finite()
                or Decimal(str(quantity)) != Decimal("0")
                or sync_state not in {"synced", "synchronized"}
                for side, quantity, sync_state in rows
            ):
                return "paper_position_not_flat_and_synced"
        except (ArithmeticError, TypeError, ValueError):
            return "paper_position_evidence_invalid"

        return self._paper_shutdown_nonposition_blocker_locked(account)

    def _paper_shutdown_nonposition_blocker_locked(self, account: TradingAccountId) -> str | None:
        # Every condition is account-scoped and fails closed for unknown
        # statuses; no terminal-state inference from coverage alone.
        checks = (
            ("robot_trades", "exit_time_ms IS NULL", "open_robot_trade"),
            ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')", "active_or_unknown_paper_limit"),
            ("trading_commands",
             "current_state IS NULL OR current_state NOT IN ('filled','cancelled','amended','rejected','failed','owner_attested_closed')",
             "unfinished_or_unknown_command"),
            ("paper_protection_obligations", "status IS NULL OR status!='RESOLVED'", "unresolved_protection_obligation"),
            ("reconciliation_checkpoints", "completed_at_ms IS NULL", "unfinished_reconciliation"),
        )
        for table, predicate, reason in checks:
            # Names/predicates are fixed source literals, never user data.
            row = self._connection.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id=? "
                f"AND ({predicate}) LIMIT 1",
                (account.value,),
            ).fetchone()
            if row is not None:
                return reason

        # A frozen APPROVED candidate without any post-approval fill or
        # Robot trade is not live exposure. Do not let historical inert
        # approvals permanently block maintenance, but require the same
        # strict identity and execution proof as the protected FLAT gate.
        # The owner HTTP shutdown gate separately re-proves Robot STOPPED,
        # Scanner STOPPED and empty in-process protection coverage.
        candidates = self._connection.execute(
            "SELECT candidate_id, symbol, status, approved_at_ms "
            "FROM robot_candidates WHERE trading_account_id=? "
            "AND (status IS NULL OR status NOT IN "
            "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED'))",
            (account.value,),
        ).fetchall()
        for candidate_id, symbol, status, approved_at in candidates:
            if (status != "APPROVED"
                    or not isinstance(candidate_id, str) or not candidate_id.strip()
                    or not isinstance(symbol, str) or not symbol.strip()
                    or type(approved_at) is not int or approved_at <= 0):
                return "active_robot_candidate"
            if self._connection.execute(
                "SELECT 1 FROM robot_trades "
                "WHERE trading_account_id=? AND candidate_id=? LIMIT 1",
                (account.value, candidate_id),
            ).fetchone() is not None:
                return "active_robot_candidate"
            if self._connection.execute(
                "SELECT 1 FROM executions WHERE trading_account_id=? "
                "AND symbol=? AND (exchange_timestamp_ms IS NULL "
                "OR exchange_timestamp_ms>=?) LIMIT 1",
                (account.value, symbol, approved_at),
            ).fetchone() is not None:
                return "active_robot_candidate"
        return None

    def reconcile_legacy_flat_paper_positions(
        self, account: TradingAccountId, *, updated_at_ms: int,
    ) -> tuple[str, ...]:
        """Repair only pre-sync-label PAPER FLAT rows from their own journal.

        Call on the serialized owner with shutdown coverage/worker guards held.
        The durable STOP predicate remains strict; no external snapshot is made
        up. All evidence is checked in one writer transaction before any write.
        A projection version is also an ownership fence: never rewrite a
        symbol that has an existing Box baseline, even a historical one.
        """
        from terminal.paper.box_ownership import (
            LEGACY_UNSYNCED_STATE, legacy_flat_row_is_provably_clean,
        )

        self._assert_owner()
        if account.value != "paper" or type(updated_at_ms) is not int:
            return ()
        with self._transaction():
            robot = self.get_robot_runtime_state(account)
            scanner = self.get_scanner_runtime_state(account)
            auto = self.get_robot_autopilot_state(account)
            if (robot is None or (robot.mode, robot.recovery_status) !=
                    ("ROBOT_STOPPED", "ROBOT_STOPPED")
                    or scanner is None or scanner.mode != "SCANNER_STOPPED"
                    or auto is None or auto.mode != "OFF"
                    or self._paper_shutdown_blocker_locked(account) !=
                    "paper_position_not_flat_and_synced"
                    or self._paper_shutdown_nonposition_blocker_locked(account) is not None):
                return ()

            updates = []
            rows = self._connection.execute(
                "SELECT * FROM position_projections WHERE trading_account_id=? ORDER BY symbol",
                (account.value,),
            ).fetchall()
            for row in rows:
                position = _projection_from_row(row)
                key = position.position_key
                if position.side is not PositionSide.FLAT or position.quantity.value != 0:
                    return ()
                if position.sync_state in {"synced", "synchronized"}:
                    continue
                if (position.sync_state != LEGACY_UNSYNCED_STATE
                        or key.category is not Category.LINEAR or key.position_idx != 0
                        or position.engaged_notional.value != 0
                        or updated_at_ms <= position.updated_at_ms
                        or self.get_reconciliation_checkpoint(key) is not None):
                    return ()
                for table in ("protection_projections", "box_attempt_ownership"):
                    if self._connection.execute(
                        f"SELECT 1 FROM {table} WHERE trading_account_id=? AND symbol=? LIMIT 1",
                        (account.value, key.symbol.value),
                    ).fetchone() is not None:
                        return ()
                fills = self.load_executions_for_symbol(account, key.symbol)
                if (not fills or any(
                        f.dedup_key.category is not Category.LINEAR
                        or f.exchange_timestamp_ms <= 0 or f.quantity.value <= 0
                        or f.side not in (OrderSide.BUY, OrderSide.SELL)
                        for f in fills)
                        or not legacy_flat_row_is_provably_clean(position, fills)):
                    return ()
                updates.append(PositionProjectionUpdate(
                    position_key=key, side=position.side, quantity=position.quantity,
                    average_entry=position.average_entry, realized_pnl=position.realized_pnl,
                    accumulated_fee=position.accumulated_fee,
                    engaged_notional=position.engaged_notional, sync_state="synced",
                    expected_version=position.version, updated_at_ms=updated_at_ms,
                ))

            for update in updates:
                self._write_projection(update)
            # If any unexpected durable condition survives, roll back repairs.
            if self._paper_shutdown_blocker_locked(account) is not None:
                raise PersistenceError("legacy PAPER FLAT recovery did not converge")
            return tuple(update.position_key.symbol.value for update in updates)

    def paper_shutdown_blocker(self, account: TradingAccountId) -> str | None:
        """One owner-thread, read-only durable quiescence proof for full PAPER stop.

        A healthy subscription is not proof of FLAT or no pending dispatch.
        BEGIN IMMEDIATE prevents another SQLite writer from changing the
        attestations *within* this check. No HTTP or external work under the
        reservation. Unknown rows or schema failures abort the caller's stop.
        This is not the exceptional, identity-bound JASMY handoff path.
        """
        self._assert_owner()
        with self._transaction():
            return self._paper_shutdown_blocker_locked(account)

    def recover_offline_paper_stop(
        self, account: TradingAccountId, *, expected_version: int,
        expected_updated_at_ms: int, updated_at_ms: int, prove_absent,
        execute: bool = False,
    ) -> tuple[RobotRuntimeStateRecord, ScannerRuntimeStateRecord]:
        """Repair a stale RUNNING/READY or PAUSED epoch after loss of its owner.

        Caller must hold the Windows lifecycle and exclusive listener fences.
        The existing full PAPER shutdown predicate is evaluated under the same
        writer reservation as both state transitions. No order, candidate,
        position or Autopilot write; inert approvals are preserved only when
        the canonical predicate proves them inert. Never recover REQUIRED.
        """
        self._assert_owner()
        if (account.value != "paper" or type(execute) is not bool
                or type(expected_version) is not int or expected_version < 1
                or type(expected_updated_at_ms) is not int or expected_updated_at_ms < 0
                or type(updated_at_ms) is not int or updated_at_ms <= expected_updated_at_ms):
            raise ValueError("invalid offline PAPER STOP identity")
        with self._transaction():
            robot = self.get_robot_runtime_state(account)
            scanner = self.get_scanner_runtime_state(account)
            if (robot is None or robot.mode != "ROBOT_RUNNING"
                    or robot.recovery_status not in {"READY", "PAUSED"}
                    or robot.reason is not None
                    or robot.version != expected_version
                    or robot.updated_at_ms != expected_updated_at_ms):
                raise ConcurrentUpdate("offline Robot epoch changed or not recoverable")
            if (scanner is None or scanner.mode not in SCANNER_MODES
                    or scanner.version < 1 or updated_at_ms <= scanner.updated_at_ms):
                raise PersistenceError("offline Scanner state unproven")
            blocker = self._paper_shutdown_blocker_locked(account)
            if blocker is not None:
                raise PersistenceError("offline PAPER STOP blocked: " + blocker)
            if prove_absent() is not True:
                raise PersistenceError("offline PAPER owner absence unproven")
            if not execute:
                return robot, scanner
            if scanner.mode != "SCANNER_STOPPED":
                self._update_scanner_runtime_state_locked(
                    account, mode="SCANNER_STOPPED", reason=None,
                    expected_version=scanner.version, updated_at_ms=updated_at_ms,
                )
            self._update_robot_runtime_state_locked(
                account, mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED", reason=None,
                expected_version=robot.version, updated_at_ms=updated_at_ms,
            )
            # Roll back both transitions if any proof or final epoch is lost.
            robot = self.get_robot_runtime_state(account)
            scanner = self.get_scanner_runtime_state(account)
            if (robot is None or (robot.mode, robot.recovery_status, robot.version) !=
                    ("ROBOT_STOPPED", "ROBOT_STOPPED", expected_version + 1)
                    or scanner is None or scanner.mode != "SCANNER_STOPPED"
                    or self._paper_shutdown_blocker_locked(account) is not None
                    or prove_absent() is not True):
                raise PersistenceError("offline PAPER STOP postcondition unproven")
            return robot, scanner

    def complete_interrupted_robot_stop(
        self, account: TradingAccountId, *, expected_reason: str,
        expected_version: int, expected_updated_at_ms: int, updated_at_ms: int,
    ) -> RobotRuntimeStateRecord:
        """Seal a lost pending-entry synchronization response from durable proof.

        This is not a second synchronization attempt.  The exact STOPPED /
        RECONCILIATION_REQUIRED epoch may become fully STOPPED only while one
        BEGIN IMMEDIATE snapshot proves frozen ingress and no PAPER ownership.
        """
        self._assert_owner()
        if (not expected_reason or expected_version < 1
                or expected_updated_at_ms < 0 or updated_at_ms <= expected_updated_at_ms):
            raise ValueError("invalid interrupted Robot STOP epoch")
        with self._transaction():
            rows = self._connection.execute(
                "SELECT mode, recovery_status, reason, version, updated_at_ms "
                "FROM robot_runtime_state WHERE trading_account_id=?",
                (account.value,),
            ).fetchall()
            expected = (
                "ROBOT_STOPPED", "RECONCILIATION_REQUIRED", expected_reason,
                expected_version, expected_updated_at_ms,
            )
            if len(rows) != 1 or tuple(rows[0]) != expected:
                raise ConcurrentUpdate("interrupted Robot STOP epoch changed")
            scanner = self._connection.execute(
                "SELECT mode FROM scanner_runtime_state WHERE trading_account_id=?",
                (account.value,),
            ).fetchall()
            if len(scanner) != 1 or tuple(scanner[0]) != ("SCANNER_STOPPED",):
                raise PersistenceError("interrupted Robot STOP scanner is not frozen")
            blocker = self._paper_shutdown_blocker_locked(account)
            if blocker is not None:
                raise PersistenceError("interrupted Robot STOP blocked: " + blocker)
            cursor = self._connection.execute(
                """UPDATE robot_runtime_state
                   SET recovery_status='ROBOT_STOPPED', reason=NULL,
                       version=version+1, updated_at_ms=?
                   WHERE trading_account_id=? AND mode='ROBOT_STOPPED'
                     AND recovery_status='RECONCILIATION_REQUIRED'
                     AND reason=? AND version=? AND updated_at_ms=?""",
                (updated_at_ms, account.value, expected_reason,
                 expected_version, expected_updated_at_ms),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("interrupted Robot STOP changed before completion")
        return self.get_robot_runtime_state(account)  # type: ignore[return-value]

    def create_cleanup_run(self, record: CleanupRunRecord) -> CleanupRunRecord:
        key = record.position_key
        try:
            with self._transaction():
                self._connection.execute(
                    """
                    INSERT INTO cleanup_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.cleanup_id, key.trading_account_id.value, key.category.value,
                        key.symbol.value, key.position_idx, record.cause,
                        record.reconciliation_generation, record.confirmed_at_ms,
                        record.status, record.version, record.created_at_ms, record.updated_at_ms,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            existing = self.get_cleanup_run(record.cleanup_id)
            if existing == record:
                return existing
            raise DuplicateIdentity("cleanup identity already exists") from exc
        return self.get_cleanup_run(record.cleanup_id) or record

    def get_cleanup_run(self, cleanup_id: str) -> CleanupRunRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM cleanup_runs WHERE cleanup_id = ?", (cleanup_id,)
        ).fetchone()
        return _cleanup_run_from_row(row) if row else None

    def update_cleanup_run(
        self, cleanup_id: str, *, expected_version: int, status: str, updated_at_ms: int,
    ) -> CleanupRunRecord:
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE cleanup_runs SET status=?, version=?, updated_at_ms=?
                   WHERE cleanup_id=? AND version=?""",
                (status, expected_version + 1, updated_at_ms, cleanup_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("cleanup run version no longer matches")
        result = self.get_cleanup_run(cleanup_id)
        if result is None:
            raise PersistenceError("cleanup run disappeared")
        return result

    def add_cleanup_item(self, record: CleanupItemRecord) -> CleanupItemRecord:
        try:
            with self._transaction():
                self._connection.execute(
                    "INSERT INTO cleanup_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.cleanup_id, record.order_id.value, record.order_link_id,
                        record.cancel_command_id.value, record.cancel_order_link_id,
                        record.status, record.version,
                        record.created_at_ms, record.updated_at_ms,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            existing = self.get_cleanup_item(record.cleanup_id, record.order_id)
            if existing == record:
                return existing
            raise DuplicateIdentity("cleanup item already exists") from exc
        return self.get_cleanup_item(record.cleanup_id, record.order_id) or record

    def get_cleanup_item(
        self, cleanup_id: str, order_id: OrderId,
    ) -> CleanupItemRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM cleanup_items WHERE cleanup_id=? AND order_id=?",
            (cleanup_id, order_id.value),
        ).fetchone()
        return _cleanup_item_from_row(row) if row else None

    def load_cleanup_items(self, cleanup_id: str) -> tuple[CleanupItemRecord, ...]:
        self._assert_owner()
        rows = self._connection.execute(
            "SELECT * FROM cleanup_items WHERE cleanup_id=? ORDER BY order_id", (cleanup_id,)
        )
        return tuple(_cleanup_item_from_row(row) for row in rows)

    def update_cleanup_item(
        self, cleanup_id: str, order_id: OrderId, *, expected_version: int,
        status: str, updated_at_ms: int,
    ) -> CleanupItemRecord:
        with self._transaction():
            cursor = self._connection.execute(
                """UPDATE cleanup_items SET status=?, version=?, updated_at_ms=?
                   WHERE cleanup_id=? AND order_id=? AND version=?""",
                (status, expected_version + 1, updated_at_ms, cleanup_id,
                 order_id.value, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("cleanup item version no longer matches")
        result = self.get_cleanup_item(cleanup_id, order_id)
        if result is None:
            raise PersistenceError("cleanup item disappeared")
        return result

    def persist_protection_intent(self, record: ProtectionIntentRecord) -> None:
        key = record.position_key
        with self._transaction():
            self._connection.execute(
                "INSERT INTO protection_intents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.command_id.value, key.trading_account_id.value, key.category.value,
                    key.symbol.value, key.position_idx, _optional_raw_decimal(record.take_profit),
                    _optional_raw_decimal(record.stop_loss), record.tp_trigger_by,
                    record.sl_trigger_by, record.status, record.created_at_ms, record.updated_at_ms,
                ),
            )

    def get_protection_intent(
        self, command_id: CommandId,
    ) -> ProtectionIntentRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            "SELECT * FROM protection_intents WHERE command_id=?", (command_id.value,)
        ).fetchone()
        return _protection_intent_from_row(row) if row else None

    def update_protection_intent_status(
        self, command_id: CommandId, *, status: str, updated_at_ms: int,
    ) -> ProtectionIntentRecord:
        with self._transaction():
            cursor = self._connection.execute(
                "UPDATE protection_intents SET status=?, updated_at_ms=? WHERE command_id=?",
                (status, updated_at_ms, command_id.value),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdate("protection intent does not exist")
        return self.get_protection_intent(command_id)  # type: ignore[return-value]

    def upsert_protection_projection(
        self, record: ProtectionProjectionRecord, *, expected_version: int | None,
    ) -> ProtectionProjectionRecord:
        key = record.position_key
        with self._transaction():
            existing = self._connection.execute(
                """SELECT version FROM protection_projections WHERE trading_account_id=?
                   AND category=? AND symbol=? AND position_idx=?""",
                (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
            ).fetchone()
            if existing is None:
                if expected_version is not None:
                    raise ConcurrentUpdate("protection projection expected to exist")
                self._connection.execute(
                    "INSERT INTO protection_projections VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                    (
                        key.trading_account_id.value, key.category.value, key.symbol.value,
                        key.position_idx, record.status, _optional_raw_decimal(record.take_profit),
                        _optional_raw_decimal(record.stop_loss),
                        _optional_raw_decimal(record.trailing_stop),
                        record.pending_command_id.value if record.pending_command_id else None,
                        record.evidence_at_ms, record.updated_at_ms,
                    ),
                )
            else:
                version = int(existing["version"])
                if expected_version != version:
                    raise ConcurrentUpdate("protection projection version no longer matches")
                self._connection.execute(
                    """UPDATE protection_projections SET status=?, take_profit=?, stop_loss=?,
                       trailing_stop=?, pending_command_id=?, version=?, evidence_at_ms=?, updated_at_ms=?
                       WHERE trading_account_id=? AND category=? AND symbol=? AND position_idx=? AND version=?""",
                    (
                        record.status, _optional_raw_decimal(record.take_profit),
                        _optional_raw_decimal(record.stop_loss),
                        _optional_raw_decimal(record.trailing_stop),
                        record.pending_command_id.value if record.pending_command_id else None,
                        version + 1, record.evidence_at_ms, record.updated_at_ms,
                        key.trading_account_id.value, key.category.value, key.symbol.value,
                        key.position_idx, version,
                    ),
                )
        result = self.get_protection_projection(key)
        if result is None:
            raise PersistenceError("protection projection disappeared")
        return result

    def get_protection_projection(
        self, key: PositionKey,
    ) -> ProtectionProjectionRecord | None:
        self._assert_owner()
        row = self._connection.execute(
            """SELECT * FROM protection_projections WHERE trading_account_id=?
               AND category=? AND symbol=? AND position_idx=?""",
            (key.trading_account_id.value, key.category.value, key.symbol.value, key.position_idx),
        ).fetchone()
        return _protection_projection_from_row(row) if row else None


def _optional_decimal(value: Price | Quantity | None) -> str | None:
    return None if value is None else _decimal_text(value.value)


def _optional_raw_decimal(value: Decimal | None) -> str | None:
    return None if value is None else _decimal_text(value)


def _position_key_from_row(row: sqlite3.Row) -> PositionKey:
    return PositionKey(
        TradingAccountId(row["trading_account_id"]), Category(row["category"]),
        Symbol(row["symbol"]), int(row["position_idx"]),
    )


def _cleanup_run_from_row(row: sqlite3.Row) -> CleanupRunRecord:
    return CleanupRunRecord(
        row["cleanup_id"], _position_key_from_row(row), row["cause"],
        int(row["reconciliation_generation"]), int(row["confirmed_at_ms"]),
        row["status"], int(row["version"]), int(row["created_at_ms"]),
        int(row["updated_at_ms"]),
    )


def _cleanup_item_from_row(row: sqlite3.Row) -> CleanupItemRecord:
    return CleanupItemRecord(
        row["cleanup_id"], OrderId(row["order_id"]), row["order_link_id"],
        CommandId(row["cancel_command_id"]), row["cancel_order_link_id"],
        row["status"], int(row["version"]),
        int(row["created_at_ms"]), int(row["updated_at_ms"]),
    )


def _protection_intent_from_row(row: sqlite3.Row) -> ProtectionIntentRecord:
    return ProtectionIntentRecord(
        CommandId(row["command_id"]), _position_key_from_row(row),
        _load_decimal(row["take_profit"]) if row["take_profit"] is not None else None,
        _load_decimal(row["stop_loss"]) if row["stop_loss"] is not None else None,
        row["tp_trigger_by"], row["sl_trigger_by"], row["status"],
        int(row["created_at_ms"]), int(row["updated_at_ms"]),
    )


def _protection_projection_from_row(row: sqlite3.Row) -> ProtectionProjectionRecord:
    return ProtectionProjectionRecord(
        _position_key_from_row(row), row["status"],
        _load_decimal(row["take_profit"]) if row["take_profit"] is not None else None,
        _load_decimal(row["stop_loss"]) if row["stop_loss"] is not None else None,
        _load_decimal(row["trailing_stop"]) if row["trailing_stop"] is not None else None,
        CommandId(row["pending_command_id"]) if row["pending_command_id"] else None,
        int(row["version"]), int(row["evidence_at_ms"]), int(row["updated_at_ms"]),
    )


def _command_from_row(row: sqlite3.Row) -> CommandRecord:
    return CommandRecord(
        command_id=CommandId(row["command_id"]),
        order_link_id=row["order_link_id"],
        trading_account_id=TradingAccountId(row["trading_account_id"]),
        category=Category(row["category"]),
        symbol=Symbol(row["symbol"]),
        position_idx=int(row["position_idx"]),
        command_kind=row["command_kind"],
        side=OrderSide(row["side"]),
        requested_notional=Notional(_load_decimal(row["requested_notional"])),
        normalized_price=(
            Price(_load_decimal(row["normalized_price"]))
            if row["normalized_price"] is not None
            else None
        ),
        normalized_quantity=(
            Quantity(_load_decimal(row["normalized_quantity"]))
            if row["normalized_quantity"] is not None
            else None
        ),
        origin=Origin(row["origin"]),
        controller=Controller(row["controller"]),
        current_state=CommandState(row["current_state"]),
        version=int(row["version"]),
        exchange_order_id=OrderId(row["exchange_order_id"]) if row["exchange_order_id"] else None,
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _execution_from_row(row: sqlite3.Row) -> Execution:
    return Execution(
        dedup_key=ExecutionDedupKey(
            TradingAccountId(row["trading_account_id"]),
            Category(row["category"]),
            ExecutionId(row["exec_id"]),
        ),
        order_id=OrderId(row["order_id"]),
        symbol=Symbol(row["symbol"]),
        side=OrderSide(row["side"]),
        price=Price(_load_decimal(row["price"])),
        quantity=Quantity(_load_decimal(row["quantity"])),
        fee=_load_decimal(row["fee"]),
        exchange_timestamp_ms=int(row["exchange_timestamp_ms"]),
    )


def _projection_values(update: PositionProjectionUpdate, version: int) -> tuple[object, ...]:
    key = update.position_key
    return (
        key.trading_account_id.value,
        key.category.value,
        key.symbol.value,
        key.position_idx,
        update.side.value,
        _decimal_text(update.quantity.value),
        _optional_decimal(update.average_entry),
        _decimal_text(update.realized_pnl),
        _decimal_text(update.accumulated_fee),
        _decimal_text(update.engaged_notional.value),
        update.sync_state,
        version,
        update.updated_at_ms,
    )


def _projection_from_row(row: sqlite3.Row) -> PositionProjectionRecord:
    return PositionProjectionRecord(
        position_key=PositionKey(
            TradingAccountId(row["trading_account_id"]),
            Category(row["category"]),
            Symbol(row["symbol"]),
            int(row["position_idx"]),
        ),
        side=PositionSide(row["side"]),
        quantity=Quantity(_load_decimal(row["quantity"])),
        average_entry=(
            Price(_load_decimal(row["average_entry"]))
            if row["average_entry"] is not None
            else None
        ),
        realized_pnl=_load_decimal(row["realized_pnl"]),
        accumulated_fee=_load_decimal(row["accumulated_fee"]),
        engaged_notional=Notional(_load_decimal(row["engaged_notional"])),
        sync_state=row["sync_state"],
        version=int(row["version"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _checkpoint_from_row(row: sqlite3.Row) -> ReconciliationCheckpointRecord:
    return ReconciliationCheckpointRecord(
        position_key=PositionKey(
            TradingAccountId(row["trading_account_id"]),
            Category(row["category"]),
            Symbol(row["symbol"]),
            int(row["position_idx"]),
        ),
        generation=int(row["generation"]),
        outcome=row["outcome"],
        exchange_snapshot_at_ms=int(row["exchange_snapshot_at_ms"]),
        exchange_sequence=(
            int(row["exchange_sequence"])
            if row["exchange_sequence"] is not None
            else None
        ),
        started_at_ms=int(row["started_at_ms"]),
        completed_at_ms=(
            int(row["completed_at_ms"])
            if row["completed_at_ms"] is not None
            else None
        ),
        version=int(row["version"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )
