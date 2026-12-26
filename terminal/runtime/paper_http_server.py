"""Minimal local HTTP runtime for PAPER Trading Workspace development."""

from __future__ import annotations

import io
import json
import hmac
import logging
import logging.handlers
import os
import queue
import socket
import ssl
import sys
import threading
import math
import time
from terminal.protection_timing import capture_callback, protection_span
from terminal.runtime.incident_telemetry import report_incident, start_incident_telemetry
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Mapping
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

import requests
import socks
import websocket

from terminal.api.models import (
    CloseAllCommandRequest,
    AmendCommandRequest,
    CancelCommandRequest,
    ClientActionId,
    CommandResult,
    CommandResultStatus,
    FullCloseCommandRequest,
    LimitCommandRequest,
    LiveMarketCommandRequest,
    MarketCommandRequest,
    PaperLimitCancelRequest,
    PaperLimitAmendRequest,
    PaperStopDeleteRequest,
    PaperStopMutationRequest,
    ProtectionCommandRequest,
    TimeInForce,
    VolumeRequest,
    VolumeUnit,
    to_primitive,
)
from terminal.domain.models import OrderSide
from terminal.domain.models import Price, Quantity, Symbol, TradingAccountId
from terminal.diary.models import DiaryEnvironment
from terminal.diary.episode_context import (
    attach_verified_original_geometry, project_episode_d2_context_read_only,
    project_exact_candidate_archive_geometry,
    project_exact_mirror_original_geometry,
    project_exact_box_plan_geometry,
)
from terminal.diary.presentation import project_trade_episode_list
from terminal.diary.service import TradeEpisodeReadService
from terminal.diary.setup_runtime import decision_store_path, project_setup_store
from terminal.diary.statistics_endpoint import project_active_account_statistics
from terminal.diary.scoped_statistics_archive import (
    StatisticsScopeError, load_latest_scoped_statistics_read_only,
)
from terminal.diary.scoped_statistics_reporter import load_paper_source_snapshot
from terminal.diary.campaign_lineage import (
    CampaignLineageUnproven, project_selected_paper_campaign, project_selected_campaign_context,
)
from terminal.diary.wedge_lineage import (
    WedgeLineageUnproven, attach_verified_wedge_signals, project_selected_paper_wedge,
)
from terminal.diary.robot_pattern_lineage import attach_verified_robot_pattern_signals
from terminal.diary.ticker_finrez import (
    EpisodeFactsNotFound, EpisodeFactsSourceChanged,
    attach_verified_entry_notional_returns, attach_verified_episode_patterns,
    custom_period_bounds_ms, project_paper_closed_episode_facts,
    project_paper_closed_episode_market_locator, project_paper_ticker_pnl,
)
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.market_data.hub import MarketDataHub, SymbolContext
from terminal.market_data.client_projection import ClientMarketProjection, StaleProjectionError
from terminal.market_data.instrument_registry import InstrumentRegistry
from terminal.market_data.workspace_stream import (
    WorkspaceStreamBackpressure, WorkspaceStreamBroker, WorkspaceStreamError,
    websocket_accept, websocket_text_frame,
)
from terminal.market_data.workspace_controller import WorkspaceController
from terminal.market_data.workspace_errors import (
    InactiveWorkspace,
    UnsupportedWorkspaceInstrument,
    WorkspaceCandidateNotReady,
    WorkspaceInstrumentBootstrapFailure,
    WorkspaceSemanticError,
    UpstreamWorkspaceMarketDataFailure,
)
from terminal.application.robot_breakout_monitor import DEFAULT_TICK_INTERVAL_S as DEFAULT_ROBOT_TICK_INTERVAL_S
from terminal.runtime.paper_runtime import PaperRuntime, PaperCloseAllRejected, ScannerControlRuntimeError
from terminal.exchange.bybit_account_validation import AccountValidationError, BybitAccountValidator
from terminal.exchange.bybit_v5_mutation_adapter import BybitV5MutationAdapter
from terminal.persistence.credential_store import (
    CredentialStoreError, create_credential_store, credential_store_path,
)
from terminal.persistence.live_account_store import LiveAccountProjectionStore
from terminal.persistence.active_account_preference import ActiveAccountPreferenceStore
from terminal.persistence.mode_account_preference import ModeAccountPreferenceStore, ModeAccountPreferenceError
from terminal.application.live_account_reconciliation import LiveAccountReconciliationError
from terminal.application.runtime_intent import RuntimeIntent, RuntimeIntentReconciler
from terminal.application.robot_control import ROBOT_CLOSE_ALL_ALLOWED_STATES, RobotControlRejected, stop_robot


LOGGER = logging.getLogger(__name__)


HOST = "127.0.0.1"
PORT = 8765
HEALTH_IDENTITY_FIELDS = ("database_identity", "process_instance_id", "build_sha")
OPERATOR_DIAGNOSTICS_PATH = "/api/operator/live-limit-acceptance"
OPERATOR_ARM_PATH = "/api/operator/live-limit-acceptance/arm"
OPERATOR_REVOKE_PATH = "/api/operator/live-limit-acceptance/revoke"
OPERATOR_ARM_FIELDS = {
    "acceptance_session_id", "account_id", "environment", "symbol", "capability",
    "max_create_count", "aggregate_notional_ceiling", "per_order_ceiling",
    "expires_at_ms", "operator_authorization_reference", "authorized_build_sha",
    "authorized_database_identity", "authorized_session_generation",
}
OPERATOR_REVOKE_FIELDS = {
    "acceptance_session_id", "account_id", "environment", "symbol", "capability",
}
MARKET_FIELDS = {
    "client_action_id",
    "symbol",
    "side",
    "volume",
    "sizing_reference_price",
    "slippage_type",
    "slippage_value",
}
LIVE_MARKET_FIELDS = MARKET_FIELDS | {"account_id", "session_generation"}
LIVE_AUTHORITY_FIELDS = {"account_id", "session_generation"}
VOLUME_FIELDS = {"unit", "amount"}
FULL_CLOSE_FIELDS = {"client_action_id", "symbol"}
CLOSE_ALL_FIELDS = {"client_action_id"}
ROBOT_SYNCHRONIZE_PENDING_ENTRIES_FIELDS: set[str] = set()
ROBOT_RECONCILE_FIELDS: set[str] = set()
LIMIT_FIELDS = {
    "client_action_id", "symbol", "side", "volume", "sizing_reference_price",
    "limit_price", "time_in_force",
}
LIMIT_CANCEL_FIELDS = {"client_action_id", "symbol", "order_id"}
LIMIT_AMEND_FIELDS = {"client_action_id", "symbol", "order_id", "limit_price"}
STOP_MUTATION_FIELDS = {"client_action_id", "symbol", "trigger_price"}
LIVE_LIMIT_FIELDS = LIMIT_FIELDS | LIVE_AUTHORITY_FIELDS
LIVE_LIMIT_AMEND_FIELDS = LIMIT_AMEND_FIELDS | LIVE_AUTHORITY_FIELDS
LIVE_LIMIT_CANCEL_FIELDS = LIMIT_CANCEL_FIELDS | LIVE_AUTHORITY_FIELDS
LIVE_PROTECTION_FIELDS = {
    "client_action_id", "account_id", "session_generation", "symbol",
    "take_profit", "stop_loss", "tp_trigger_by", "sl_trigger_by",
}
LIVE_FULL_CLOSE_FIELDS = FULL_CLOSE_FIELDS | LIVE_AUTHORITY_FIELDS
ACCOUNT_CREATE_FIELDS = {"display_name", "api_key", "api_secret"}
ACCOUNT_ACTIVATE_FIELDS = {"expected_active_account_id", "expected_session_generation"}
MODE_ACCOUNT_FIELDS = {"mode", "account_id"}
PAPER_UNSAFE_LIVE_FLAGS = (
    "live_market_mutations_enabled", "live_mainnet_authorized",
    "live_market_acceptance_single_flight", "live_parity_mutations_enabled",
    "live_limit_mutations_enabled",
)
PAPER_UNSAFE_LIVE_CEILINGS = (
    "live_market_acceptance_notional_ceiling", "live_limit_acceptance_notional_ceiling",
)


def _paper_live_safe(live_gates: object, operator_token: object) -> bool:
    """True only when the running runtime's effective LIVE gates are all off."""
    try:
        return bool(
            all(live_gates.get(key) is False for key in PAPER_UNSAFE_LIVE_FLAGS)
            and all(Decimal(str(live_gates.get(key))) == 0 for key in PAPER_UNSAFE_LIVE_CEILINGS)
            and operator_token == ""
        )
    except (AttributeError, ArithmeticError, TypeError, ValueError):
        return False


def _scanner_acceptance_ready() -> bool:
    """True only when this process's Scanner config is the full acceptance config."""
    try:
        import config
    except Exception:
        return False
    return (
        getattr(config, "MAX_SYMBOLS", False) is None
        and getattr(config, "TELEGRAM_TEST_MODE", None) is False
        and getattr(config, "TELEGRAM_ENABLED", None) is True
        and os.environ.get("BYBITSCANNER_IKIGAI_BOX_SIGNALS") == "1"
    )


def _account_route_id(path: str, action: str) -> str | None:
    prefix = "/api/accounts/"
    suffix = f"/{action}"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    account_id = path[len(prefix):-len(suffix)]
    if (
        not account_id or "/" in account_id
        or (action != "activate" and not account_id.startswith("bybit-"))
        or (action == "activate" and account_id != "paper" and not account_id.startswith("bybit-"))
    ):
        return None
    return account_id
ACCOUNT_DESCRIPTOR_FIELDS = {"id", "display_name", "provider", "environment", "status"}


def safe_account_catalog(value: object) -> dict[str, object]:
    """Validate and allow-list the credential-free account transport shape."""
    if not isinstance(value, dict):
        raise ValueError("account catalog must be an object")
    active_account_id = value.get("active_account_id")
    generation = value.get("session_generation")
    accounts = value.get("accounts")
    if (
        not isinstance(active_account_id, str)
        or not active_account_id
        or isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
        or not isinstance(accounts, list)
        or not accounts
    ):
        raise ValueError("invalid account catalog authority")
    projected_accounts: list[dict[str, str]] = []
    for account in accounts:
        if not isinstance(account, dict) or not ACCOUNT_DESCRIPTOR_FIELDS.issubset(account):
            raise ValueError("invalid account descriptor")
        projected = {field: account[field] for field in ACCOUNT_DESCRIPTOR_FIELDS}
        if any(not isinstance(item, str) or not item for item in projected.values()):
            raise ValueError("invalid account descriptor value")
        projected_accounts.append(projected)
    if active_account_id not in {account["id"] for account in projected_accounts}:
        raise ValueError("active account is absent from catalog")
    return {
        "active_account_id": active_account_id,
        "session_generation": generation,
        "accounts": projected_accounts,
    }
def _diary_trade_list(runtime: PaperRuntime) -> dict[str, object]:
    """Read active-account Diary episodes without creating a second execution engine."""
    catalog = safe_account_catalog(runtime.account_catalog())
    active_account_id = catalog["active_account_id"]
    active_account = next(
        account
        for account in catalog["accounts"]
        if account["id"] == active_account_id
    )
    environment = (
        DiaryEnvironment.PAPER
        if active_account["environment"] == "PAPER"
        else DiaryEnvironment.LIVE
    )
    episodes = TradeEpisodeReadService(
        runtime.store,
        trading_account_id=TradingAccountId(active_account_id),
        environment=environment,
    ).list_episodes()
    return {
        "active_account_id": active_account_id,
        "session_generation": catalog["session_generation"],
        "environment": environment.value,
        "trades": project_trade_episode_list(
            episodes,
            now_ms=int(time.time() * 1000),
        ),
    }


def _robot_position_markers(runtime: PaperRuntime, symbol: str, trade_id: str, now_ms: int) -> dict[str, object]:
    """Reuse Telegram's exact execution/limit markers for one proven OPEN Robot trade.

    An immutable trade ID must still be the single current Robot association
    for the selected PAPER position. Never attribute by ticker proximity alone.
    """
    from robot_position_view import load_position_view, mirror_position_labels

    account = TradingAccountId("paper")
    active_trade = runtime.store.get_open_robot_trade_for_symbol(account, Symbol(symbol))
    if active_trade is None or active_trade.trade_id != trade_id:
        return {"ok": False, "error": "unproven_robot_position"}
    view = load_position_view(
        runtime.store, symbol, trade_id=trade_id, account=account, now_ms=now_ms,
    )
    if (view is None or not view.is_open or not view.is_robot
            or view.trade.trade_id != trade_id or view.quantity is None
            or view.quantity <= 0):
        return {"ok": False, "error": "unproven_robot_position"}
    candidate_id = getattr(view.trade, "candidate_id", None)
    origin_proven = isinstance(candidate_id, str) and bool(candidate_id)
    mirror_labels = mirror_position_labels(view) if origin_proven else None
    return {
        "ok": True, "account_id": "paper",
        "source": "robot_position_view.TradeMarker",
        "symbol": symbol, "trade_id": trade_id,
        # Provenance comes from the SAME immutable open Robot trade as the markers.
        # Never guess the originating signal from a symbol or manual Diary row.
        "origin": ({
            "pattern": getattr(view, "pattern", None),
            "candidate_id": view.trade.candidate_id,
            "signal_timeframe_minutes": (
                getattr(view, "chart_candle_minutes", None)
                if getattr(view, "signal_snapshot", None) else None
            ),
            "mirror_campaign": getattr(view, "mirror_campaign", False),
            "mirror_level_source": getattr(view, "mirror_level_source", None),
            "mirror_pattern": getattr(view, "mirror_pattern", None),
            "mirror_origin_label": mirror_labels[0] if mirror_labels else None,
            "mirror_role_label": (mirror_labels[1] or None) if mirror_labels else None,
            "reentry_attempt_index": getattr(view, "reentry_attempt_index", None),
        } if origin_proven else None),
        "markers": [
            {
                "time_ms": marker.time_ms, "price": str(marker.price),
                "side": marker.side, "filled": marker.filled,
            }
            for marker in view.markers
        ],
    }


def _robot_day_summary(runtime: PaperRuntime, now_ms: int) -> dict[str, object]:
    """Read only the canonical PAPER Robot ledger; no Diary/manual attribution guesses."""
    day_ms = 24 * 60 * 60 * 1000
    msk_offset_ms = 3 * 60 * 60 * 1000
    day_start_ms = ((now_ms + msk_offset_ms) // day_ms) * day_ms - msk_offset_ms
    rows = runtime.store.load_robot_trades_with_events_since(
        TradingAccountId("paper"), day_start_ms,
    )
    closed = [
        trade for trade in rows
        if trade.exit_time_ms is not None
        and day_start_ms <= trade.exit_time_ms <= now_ms
    ]
    net = Decimal("0")
    incomplete = 0
    for trade in closed:
        gross, fees = trade.realized_pnl_usdt, trade.fees_costs_usdt
        if (
            gross is None or fees is None
            or not gross.is_finite() or not fees.is_finite() or fees < 0
            or trade.entry_quantity is None
        ):
            incomplete += 1
        else:
            net += gross - fees
    return {
        "account_id": "paper",
        "source": "robot_trades",
        "day_start_ms": day_start_ms,
        "closed_trades": len(closed),
        "trades_without_pnl": incomplete,
        "net_pnl_usdt": None if incomplete else str(net),
    }


STOP_DELETE_FIELDS = {"client_action_id", "symbol"}
WORKSPACE_SYMBOL_FIELDS = {"symbol"}
NATIVE_KLINE_INTERVALS = ("1", "5", "15", "60", "D")
BYBIT_WEBSOCKET_CONNECT_TIMEOUT = 10.0
INITIAL_WORKSPACE_READINESS_TIMEOUT = 30.0
SUPPORTED_KLINE_INTERVALS = ("15s", *NATIVE_KLINE_INTERVALS)


class RobotRouteLegalityError(RuntimeError):
    """Direct Robot HTTP route is illegal for the durable Robot state."""


def _require_robot_route_legality(runtime: PaperRuntime, command: str) -> None:
    state = runtime.store.get_robot_runtime_state(TradingAccountId("paper"))
    if state is None:
        raise RobotRouteLegalityError("Robot runtime state is unavailable")
    pair = (state.mode, state.recovery_status)
    allowed = {
        "close_all_now": ROBOT_CLOSE_ALL_ALLOWED_STATES,
        "synchronize_pending_entries": {
            ("ROBOT_RUNNING", "PAUSED"),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
            ("ROBOT_STOPPED", "ROBOT_STOPPED"),
            ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED"),
        },
        "reconcile_robot": {
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
        },
    }.get(command)
    if allowed is None or pair not in allowed:
        raise RobotRouteLegalityError(
            f"{command} is illegal from ({state.mode}, {state.recovery_status})"
        )


def _execute_robot_route(runtime: PaperRuntime, command: str, operation):
    _require_robot_route_legality(runtime, command)
    return operation()


RUNTIME_INTENT_FIELDS = {"intent"}
AUTOPILOT_MODE_FIELDS = {"mode"}
AUTOPILOT_MODE_OPTIONAL_FIELDS = frozenset({"confirm_paper_auto"})
AUTOPILOT_OWNER_TOKEN_ENV = "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN"
AUTOPILOT_OWNER_TOKEN_HEADER = "X-BybitScanner-Autopilot-Owner-Token"
RUNTIME_SHUTDOWN_FIELDS = {"database_identity"}


class BackendRuntimeIntentPorts:
    """RuntimeIntentReconciler ports bound to the canonical in-process backend.

    Every read and command runs on the serialized PAPER owner thread via
    ``runtime.call``; nothing here makes an HTTP request or owns state.
    """

    def __init__(self, runtime, protection_coverage, *, operator_token: object) -> None:
        self._runtime = runtime
        self._protection = protection_coverage
        self._operator_token = operator_token

    def paper_live_safe(self):
        diagnostics = self._runtime.call(
            lambda runtime: runtime.live_limit_acceptance_diagnostics()
        )
        return _paper_live_safe(diagnostics.get("live_gates"), self._operator_token)

    def scanner_acceptance_ready(self):
        return _scanner_acceptance_ready()

    def robot_state(self):
        state = self._runtime.call(lambda runtime: runtime.robot_runtime_state())
        return None if state is None else (state.mode, state.recovery_status)

    def protection_healthy(self):
        health = self._protection.health()
        if not isinstance(health, Mapping):
            return None
        unhealthy = health.get("unhealthy_symbols")
        if health.get("healthy") is True and isinstance(unhealthy, Mapping) and not unhealthy:
            return True
        return False

    def scanner_state(self):
        return self._runtime.call(lambda runtime: runtime.scanner_status()).mode

    def start_robot(self):
        warm = getattr(self._runtime, "warm_robot_closed_candles", None)
        if warm is not None:
            warm()
        # START runs durable recovery before returning. A generic 15-second
        # owner wait can expire while the already-dispatched mutation is still
        # completing (16-18 seconds observed on VPS). Keep the wait bounded
        # and local to this intent; never replay an uncertain command.
        return self._runtime.call(lambda runtime: runtime.robot_start(), timeout=60.0)

    def resume_robot(self):
        return self._runtime.call(lambda runtime: runtime.robot_resume())

    def reconcile_robot(self):
        warm = getattr(self._runtime, "warm_robot_closed_candles", None)
        if warm is not None:
            try:
                warm()
            except Exception:
                LOGGER.warning("Robot candle cache warm-up failed", exc_info=True)
        result = self._runtime.call(lambda runtime: runtime.robot_reconcile())
        if result.success is not True:
            raise RuntimeError(result.reason or "reconcile_robot did not complete safely")
        return result

    def start_scanner(self):
        return self._runtime.call(lambda runtime: runtime.start_scanner())

    def resume_scanner(self):
        return self._runtime.call(lambda runtime: runtime.resume_scanner())


class PublicTradeBuffer:
    def __init__(
        self,
        symbol: str = "BTCUSDT",
        maxlen: int = 500,
        *,
        tick_size: Decimal = Decimal("0.00001"),
        aggregation_window_ms: int = 50,
        book_descriptor_provider: Callable[[], dict | None] | None = None,
        raw_trade_consumer: Callable[[list[dict]], None] | None = None,
    ) -> None:
        if tick_size <= 0 or aggregation_window_ms < 0:
            raise ValueError("invalid public-trade aggregation settings")
        self.symbol = symbol
        self._trades: deque[dict] = deque(maxlen=maxlen)
        self._active: dict | None = None
        self._tick_size = tick_size
        self._aggregation_window_ms = aggregation_window_ms
        self._book_descriptor_provider = book_descriptor_provider
        self._raw_trade_consumer = raw_trade_consumer
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="bybit-public-trades",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def apply_message(self, message: dict) -> str:
        if message.get("topic") != f"publicTrade.{self.symbol}":
            return "IGNORED"
        data = message.get("data")
        if not isinstance(data, list):
            return "IGNORED"
        normalized = []
        received_at_ms = int(time.time() * 1000)
        for index, trade in enumerate(data):
            if not isinstance(trade, dict):
                continue
            side = trade.get("S")
            price = trade.get("p")
            quantity = trade.get("v")
            if side not in ("Buy", "Sell") or price is None or quantity is None:
                continue
            try:
                timestamp = int(trade.get("T") or time.time() * 1000)
                seq = int(trade.get("seq") or timestamp * 1000 + index)
            except (TypeError, ValueError):
                continue
            normalized.append({
                "id": str(trade.get("i") or f"{timestamp}-{seq}-{index}"),
                "seq": seq, "timestamp": timestamp, "symbol": self.symbol,
                "side": "BUY" if side == "Buy" else "SELL",
                "price": str(price), "quantity": str(quantity),
                "received_at_ms": received_at_ms,
            })
        if not normalized:
            return "IGNORED"
        self.add_trades(normalized)
        return "APPLIED"

    def snapshot_after(self, after: int) -> list[dict]:
        with self._lock:
            self._flush_expired_locked(int(time.time() * 1000))
            return [
                trade.copy()
                for trade in self._trades
                if int(trade["seq"]) > after
            ]

    def add_trades(self, trades: list[dict]) -> None:
        ordered = sorted(
            trades,
            key=lambda item: (int(item["timestamp"]), int(item["seq"])),
        )
        if self._raw_trade_consumer is not None:
            self._raw_trade_consumer(ordered)
        with self._lock:
            for trade in ordered:
                self._add_trade_locked(trade)

    def flush(self) -> None:
        with self._lock:
            self._flush_active_locked()

    def _add_trade_locked(self, trade: dict) -> None:
        timestamp = int(trade["timestamp"])
        received_at_ms = int(trade.get("received_at_ms") or time.time() * 1000)
        trade_seq = int(trade["seq"])
        side = str(trade["side"])
        price = Decimal(str(trade["price"]))
        quantity = Decimal(str(trade["quantity"]))
        if side not in ("BUY", "SELL") or price <= 0 or quantity <= 0:
            return

        active = self._active
        if active is not None and (
            active["side"] != side
            or timestamp - int(active["ended_at_ms"]) > self._aggregation_window_ms
        ):
            self._flush_active_locked()
            active = None

        if active is None:
            self._active = {
                "id": f"cumulative-{side.lower()}-{trade['id']}",
                "seq": int(trade["seq"]),
                "symbol": self.symbol,
                "side": side,
                "started_at_ms": timestamp,
                "ended_at_ms": timestamp,
                "first_trade_seq": trade_seq,
                "last_trade_seq": trade_seq,
                "backend_first_received_at_ms": received_at_ms,
                "backend_last_received_at_ms": received_at_ms,
                "trade_count": 0,
                "total_quantity": Decimal("0"),
                "total_notional_usdt": Decimal("0"),
                "first_execution_price": price,
                "last_execution_price": price,
                "min_execution_price": price,
                "max_execution_price": price,
                "trade_ids": [],
            }
            active = self._active

        active["seq"] = max(int(active["seq"]), int(trade["seq"]))
        active["ended_at_ms"] = timestamp
        active["last_trade_seq"] = trade_seq
        active["backend_last_received_at_ms"] = received_at_ms
        active["trade_count"] += 1
        active["total_quantity"] += quantity
        active["total_notional_usdt"] += price * quantity
        active["last_execution_price"] = price
        active["min_execution_price"] = min(active["min_execution_price"], price)
        active["max_execution_price"] = max(active["max_execution_price"], price)
        active["trade_ids"].append(str(trade["id"]))

    def _flush_expired_locked(self, now_ms: int) -> None:
        if self._active is not None and (
            now_ms - int(self._active["ended_at_ms"])
            >= self._aggregation_window_ms
        ):
            self._flush_active_locked()

    def _flush_active_locked(self) -> None:
        if self._active is None:
            return
        active = self._active
        finalized_at_ms = int(time.time() * 1000)
        book_correlation = None
        if self._book_descriptor_provider is not None:
            book_descriptor = self._book_descriptor_provider()
            if book_descriptor is not None:
                book_correlation = {
                    "basis": "LATEST_BACKEND_KNOWN_AT_FINALIZATION",
                    **book_descriptor,
                }
        low = active["min_execution_price"]
        high = active["max_execution_price"]
        swept_ticks = int(
            ((high - low) / self._tick_size).to_integral_value(
                rounding=ROUND_CEILING,
            )
        ) + 1
        self._trades.append({
            **active,
            "total_quantity": str(active["total_quantity"]),
            "total_notional_usdt": str(active["total_notional_usdt"]),
            "first_execution_price": str(active["first_execution_price"]),
            "last_execution_price": str(active["last_execution_price"]),
            "min_execution_price": str(low),
            "max_execution_price": str(high),
            "sweep_low_price": str(low),
            "sweep_high_price": str(high),
            "swept_price_range": str(high - low),
            "swept_ticks": swept_ticks,
            "tick_size": str(self._tick_size),
            "aggregation_window_ms": self._aggregation_window_ms,
            "finalized_at_ms": finalized_at_ms,
            "book_correlation": book_correlation,
        })
        self._active = None

    def _run(self) -> None:
        while not self._stop.is_set():
            ws = None
            try:
                ws = websocket.create_connection(
                    "wss://stream.bybit.com/v5/public/linear",
                    timeout=10,
                )

                ws.send(json.dumps({
                    "op": "subscribe",
                    "args": [f"publicTrade.{self.symbol}"],
                }))

                while not self._stop.is_set():
                    raw = ws.recv()
                    message = json.loads(raw)

                    self.apply_message(message)

            except Exception:
                if not self._stop.is_set():
                    time.sleep(1.5)
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass


class PublicOrderBookBuffer:
    def __init__(self, symbol: str = "BTCUSDT", depth: int = 50) -> None:
        self.symbol = symbol
        self.depth = depth
        self._bids: dict[str, str] = {}
        self._asks: dict[str, str] = {}
        self._state = "DISCONNECTED"
        self._timestamp = 0
        self._matching_engine_cts = None
        self._received_at = 0
        self._update_id = 0
        self._sequence = 0
        self._version = 0
        self._last_message_type: str | None = None
        self._update_consumer: Callable[[str], None] | None = None
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="bybit-public-orderbook",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

    def mark_connecting(self) -> None:
        self._clear("CONNECTING")

    def mark_disconnected(self) -> None:
        self._clear("DISCONNECTED")

    def snapshot_after(
        self,
        after_version: int,
        timeout: float = 15.0,
    ) -> dict:
        with self._condition:
            self._condition.wait_for(
                lambda: self._version > after_version or self._stop.is_set(),
                timeout=timeout,
            )
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._condition:
            return self._snapshot_locked()

    def wait_until_ready(self, timeout: float) -> bool:
        with self._condition:
            self._condition.wait_for(
                lambda: (
                    (self._state == "READY" and bool(self._bids) and bool(self._asks))
                    or self._stop.is_set()
                ),
                timeout=timeout,
            )
            return self._state == "READY" and bool(self._bids) and bool(self._asks)

    def set_update_consumer(self, consumer: Callable[[str], None] | None) -> None:
        with self._condition:
            self._update_consumer = consumer

    def apply_message(self, message: dict) -> str:
        if message.get("topic") != f"orderbook.{self.depth}.{self.symbol}":
            return "IGNORED"

        message_type = message.get("type")
        data = message.get("data")
        if message_type not in ("snapshot", "delta") or not isinstance(data, dict):
            return "IGNORED"

        try:
            update_id = int(data["u"])
            sequence = int(data.get("seq") or 0)
            timestamp = int(message.get("ts") or time.time() * 1000)
            raw_cts = data.get("cts", message.get("cts"))
            matching_engine_cts = int(raw_cts) if raw_cts is not None else None
            bids = self._levels(data.get("b"))
            asks = self._levels(data.get("a"))
        except (KeyError, TypeError, ValueError):
            return "IGNORED"

        with self._condition:
            if message_type == "snapshot":
                self._bids = bids
                self._asks = asks
            else:
                if self._state != "READY":
                    return "IGNORED"
                if update_id <= self._update_id:
                    return "IGNORED"
                self._apply_delta(self._bids, bids)
                self._apply_delta(self._asks, asks)

            self._trim_locked()
            self._state = "READY"
            self._timestamp = timestamp
            self._matching_engine_cts = matching_engine_cts
            self._received_at = int(time.time() * 1000)
            self._update_id = update_id
            self._sequence = sequence
            self._last_message_type = message_type
            self._version += 1
            book_update_id = f"{self.symbol}:{sequence}:{update_id}"
            update_consumer = self._update_consumer
            self._condition.notify_all()

        if update_consumer is not None:
            try:
                update_consumer(book_update_id)
            except Exception:
                LOGGER.exception(
                    "PAPER order-book notification failed; book_update_id=%s",
                    book_update_id,
                )
        return "APPLIED"

    @staticmethod
    def _levels(raw_levels: object) -> dict[str, str]:
        if not isinstance(raw_levels, list):
            raise ValueError("order-book levels must be a list")

        levels: dict[str, str] = {}
        for raw_level in raw_levels:
            if not isinstance(raw_level, list) or len(raw_level) != 2:
                raise ValueError("invalid order-book level")
            price = str(raw_level[0])
            size = str(raw_level[1])
            parsed_price = Decimal(price)
            parsed_size = Decimal(size)
            if not parsed_price.is_finite() or parsed_price <= 0:
                raise ValueError("invalid order-book price")
            if not parsed_size.is_finite() or parsed_size < 0:
                raise ValueError("invalid order-book size")
            levels[price] = size
        return levels

    @staticmethod
    def _apply_delta(target: dict[str, str], updates: dict[str, str]) -> None:
        for price, size in updates.items():
            if Decimal(size) == 0:
                target.pop(price, None)
            else:
                target[price] = size

    def _trim_locked(self) -> None:
        self._bids = dict(sorted(
            self._bids.items(),
            key=lambda item: Decimal(item[0]),
            reverse=True,
        )[:self.depth])
        self._asks = dict(sorted(
            self._asks.items(),
            key=lambda item: Decimal(item[0]),
        )[:self.depth])

    def _clear(self, state: str) -> None:
        with self._condition:
            self._clear_locked(state)

    def _clear_locked(self, state: str) -> None:
        self._bids.clear()
        self._asks.clear()
        self._state = state
        self._timestamp = int(time.time() * 1000)
        self._received_at = self._timestamp
        self._matching_engine_cts = None
        self._update_id = 0
        self._sequence = 0
        self._last_message_type = None
        self._version += 1
        self._condition.notify_all()

    def _snapshot_locked(self) -> dict:
        return {
            "symbol": self.symbol,
            "bids": [
                {"price": price, "size": size}
                for price, size in self._bids.items()
            ],
            "asks": [
                {"price": price, "size": size}
                for price, size in self._asks.items()
            ],
            "timestamp": self._timestamp,
            "matchingEngineCts": self._matching_engine_cts,
            "receivedAt": self._received_at,
            "updateId": self._update_id,
            "sequence": self._sequence,
            "messageType": self._last_message_type,
            "state": self._state,
            "source": "BYBIT_LINEAR_WS",
            "version": self._version,
            "bestBid": next(iter(self._bids), None),
            "bestAsk": next(iter(self._asks), None),
        }

    def latest_descriptor(self) -> dict | None:
        """Return an immutable scalar descriptor of the latest READY book."""
        with self._condition:
            if self._state != "READY" or not self._bids or not self._asks:
                return None
            return {
                "book_version": self._version,
                "update_id": self._update_id,
                "sequence": self._sequence,
                "exchange_ts_ms": self._timestamp,
                "matching_engine_cts_ms": self._matching_engine_cts,
                "backend_received_at_ms": self._received_at,
                "best_bid": next(iter(self._bids)),
                "best_ask": next(iter(self._asks)),
            }

    def _run(self) -> None:
        topic = f"orderbook.{self.depth}.{self.symbol}"
        while not self._stop.is_set():
            ws = None
            self._clear("CONNECTING")
            try:
                ws = websocket.create_connection(
                    "wss://stream.bybit.com/v5/public/linear",
                    timeout=10,
                )
                ws.send(json.dumps({"op": "subscribe", "args": [topic]}))

                while not self._stop.is_set():
                    message = json.loads(ws.recv())
                    self.apply_message(message)
            except Exception:
                if not self._stop.is_set():
                    snapshot = self.snapshot()
                    LOGGER.exception(
                        "Bybit order-book worker failed; symbol=%s state=%s "
                        "update_id=%s sequence=%s",
                        self.symbol,
                        snapshot["state"],
                        snapshot["updateId"],
                        snapshot["sequence"],
                    )
                    self._clear("DISCONNECTED")
                    time.sleep(1.5)
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass


class PublicTradeKlineBuffer:
    """Build bounded UTC-aligned 15-second OHLC from raw executions."""

    def __init__(self, symbol: str, *, history_limit: int = 1000,
                 tick_size: Decimal = Decimal("0.00001")) -> None:
        self.symbol = symbol
        self.interval = "15s"
        self.history_limit = history_limit
        self.tick_size = tick_size
        self._candles: deque[dict] = deque(maxlen=history_limit)
        self._version = 0
        self._received_at = 0
        self._condition = threading.Condition()
        self._stop = threading.Event()

    def add_trades(self, trades: list[dict]) -> None:
        with self._condition:
            changed = False
            for trade in sorted(trades, key=lambda item: int(item["timestamp"])):
                timestamp = int(trade["timestamp"])
                price = Decimal(str(trade["price"]))
                if timestamp <= 0 or not price.is_finite() or price <= 0:
                    continue
                start_time = timestamp // 15000 * 15000
                current = self._candles[-1] if self._candles else None
                if current is None or start_time > current["startTime"]:
                    self._candles.append({
                        "startTime": start_time, "open": str(price),
                        "high": str(price), "low": str(price),
                        "close": str(price),
                    })
                elif start_time == current["startTime"]:
                    current["high"] = str(max(Decimal(current["high"]), price))
                    current["low"] = str(min(Decimal(current["low"]), price))
                    current["close"] = str(price)
                else:
                    continue
                changed = True
                self._received_at = max(self._received_at, timestamp)
            if changed:
                self._version += 1
                self._condition.notify_all()

    def start(self) -> None:
        return

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

    def snapshot_after(self, after_version: int, timeout: float = 15.0) -> dict:
        with self._condition:
            self._condition.wait_for(
                lambda: self._version > after_version or self._stop.is_set(),
                timeout=timeout,
            )
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._condition:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {
            "symbol": self.symbol, "interval": self.interval,
            "tickSize": str(self.tick_size),
            "candles": [item.copy() for item in self._candles],
            "receivedAt": self._received_at,
            "state": "READY" if self._candles else "CONNECTING",
            "source": "BYBIT_PUBLIC_TRADES", "version": self._version,
        }


class PublicKlineBuffer:
    """Poll one native Bybit kline interval and expose live snapshots."""

    def __init__(
        self,
        symbol: str = "BTCUSDT",
        *,
        interval: str = "5",
        history_limit: int = 1000,
        tick_size: Decimal = Decimal("0.00001"),
        poll_interval: float = 1.0,
        session: requests.Session | None = None,
    ) -> None:
        if (
            interval not in NATIVE_KLINE_INTERVALS
            or not 1 <= history_limit <= 1000
            or not tick_size.is_finite()
            or tick_size <= 0
        ):
            raise ValueError("invalid public-kline settings")
        self.symbol = symbol
        self.interval = interval
        self.history_limit = history_limit
        self.tick_size = tick_size
        self._poll_interval = poll_interval
        self._session = session or create_bybit_rest_session()
        self._candles: list[dict] = []
        self._state = "CONNECTING"
        self._received_at = 0
        self._version = 0
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="bybit-public-klines", daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

    def snapshot_after(self, after_version: int, timeout: float = 15.0) -> dict:
        with self._condition:
            self._condition.wait_for(
                lambda: self._version > after_version or self._stop.is_set(),
                timeout=timeout,
            )
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._condition:
            return self._snapshot_locked()

    def refresh(self) -> None:
        response = self._session.get(
            "https://api.bybit.com/v5/market/kline",
            params={
                "category": "linear", "symbol": self.symbol,
                "interval": self.interval, "limit": self.history_limit,
            },
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("retCode") != 0:
            raise RuntimeError("Bybit kline request failed")
        result = payload.get("result")
        raw_candles = result.get("list") if isinstance(result, dict) else None
        if not isinstance(raw_candles, list) or not raw_candles:
            raise RuntimeError("Bybit kline response is invalid")
        candles = [self._normalize_candle(item) for item in raw_candles]
        candles.sort(key=lambda item: item["startTime"])
        if len({item["startTime"] for item in candles}) != len(candles):
            raise RuntimeError("Bybit kline response contains duplicate intervals")
        with self._condition:
            self._candles = candles[-self.history_limit:]
            self._state = "READY"
            self._received_at = int(time.time() * 1000)
            self._version += 1
            self._condition.notify_all()

    @staticmethod
    def _normalize_candle(raw: object) -> dict:
        if not isinstance(raw, list) or len(raw) < 5:
            raise RuntimeError("Bybit kline item is invalid")
        try:
            start_time = int(raw[0])
            prices = tuple(Decimal(str(value)) for value in raw[1:5])
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise RuntimeError("Bybit kline item is invalid") from exc
        open_price, high_price, low_price, close_price = prices
        if (
            start_time <= 0
            or any(not price.is_finite() or price <= 0 for price in prices)
            or high_price < max(open_price, close_price)
            or low_price > min(open_price, close_price)
        ):
            raise RuntimeError("Bybit kline item is invalid")
        return {
            "startTime": start_time, "open": str(open_price),
            "high": str(high_price), "low": str(low_price),
            "close": str(close_price),
        }

    def _snapshot_locked(self) -> dict:
        return {
            "symbol": self.symbol, "interval": self.interval,
            "tickSize": str(self.tick_size),
            "candles": [candle.copy() for candle in self._candles],
            "receivedAt": self._received_at, "state": self._state,
            "source": "BYBIT_LINEAR_REST", "version": self._version,
        }

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:
                if not self._stop.is_set():
                    LOGGER.exception(
                        "Bybit kline worker failed; symbol=%s interval=%s",
                        self.symbol, self.interval,
                    )
                    with self._condition:
                        self._state = "DEGRADED"
                        self._version += 1
                        self._condition.notify_all()
            self._stop.wait(self._poll_interval)


class LiveOrderBookProvider:
    def __init__(
        self,
        buffer: PublicOrderBookBuffer,
        *,
        rest_session: requests.Session | None = None,
        hub: "MarketDataHub | None" = None,
    ) -> None:
        self._buffer = buffer
        self._lock = threading.RLock()
        self._rest_session = rest_session
        self._hub = hub

    def set_buffer(self, buffer: PublicOrderBookBuffer) -> None:
        with self._lock:
            self._buffer = buffer

    def get_book(self, symbol: Symbol) -> NormalizedOrderBook | None:
        current = self.get_current_book_update(symbol)
        if current is not None:
            return current[1]
        if self._rest_session is None:
            return None
        return self._load_rest_book(symbol)

    def get_mark_prices(self, symbols: tuple[str, ...]):
        """Read real Bybit ticker markPrice for every open PAPER position off-owner."""
        from terminal.application.paper_daily_equity import MarkPrice

        required = frozenset(symbols)
        if not required:
            return {}
        if self._rest_session is None or any(not symbol.isalnum() for symbol in required):
            return {}
        try:
            response = self._rest_session.get(
                "https://api.bybit.com/v5/market/tickers",
                params={"category": "linear"}, timeout=4,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("retCode") != 0:
                return {}
            observed_at_ms = payload.get("time")
            now_ms = int(time.time() * 1000)
            if type(observed_at_ms) is not int or not 0 <= now_ms - observed_at_ms <= 5000:
                return {}
            tickers = payload.get("result", {}).get("list")
            if not isinstance(tickers, list):
                return {}
            marks = {}
            for item in tickers:
                if not isinstance(item, dict) or item.get("symbol") not in required:
                    continue
                symbol = item["symbol"]
                if symbol in marks:
                    return {}
                price = Decimal(str(item["markPrice"]))
                if not price.is_finite() or price <= 0:
                    return {}
                marks[symbol] = MarkPrice(price, observed_at_ms)
            return marks if marks.keys() == required else {}
        except (AttributeError, InvalidOperation, KeyError, TypeError,
                ValueError, requests.RequestException):
            return {}

    def get_streamed_book(self, symbol: Symbol) -> NormalizedOrderBook | None:
        """Current READY book from an already-streamed buffer, never REST.

        Checks the Workspace buffer, then any MarketDataHub context already
        subscribed for ``symbol`` (e.g. Robot protection coverage). Never
        subscribes and never performs network I/O, so the serialized PAPER
        owner can use it for protection closes without blocking.
        """
        current = self.get_current_book_update(symbol)
        if current is not None:
            return current[1]
        if self._hub is None:
            return None
        for context in self._hub.list_contexts():
            if context.symbol == symbol.value:
                return _normalized_book_from_snapshot(
                    symbol.value,
                    context.public_orderbook.snapshot(),
                    source_generation=context.reconnect_count,
                )
        return None

    def _load_rest_book(self, symbol: Symbol) -> NormalizedOrderBook | None:
        try:
            response = self._rest_session.get(
                "https://api.bybit.com/v5/market/orderbook",
                params={"category": "linear", "symbol": symbol.value, "limit": 50},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            result = payload.get("result") if payload.get("retCode") == 0 else None
            if not isinstance(result, dict) or result.get("s") != symbol.value:
                return None
            bids = tuple(
                PriceLevel(Price(Decimal(level[0])), Quantity(Decimal(level[1])))
                for level in result.get("b", [])
            )
            asks = tuple(
                PriceLevel(Price(Decimal(level[0])), Quantity(Decimal(level[1])))
                for level in result.get("a", [])
            )
            if not bids or not asks:
                return None
            return NormalizedOrderBook(
                symbol=symbol,
                bids=bids,
                asks=asks,
                health=BookHealth.READY,
                received_at_ms=int(time.time() * 1000),
                available_depth=min(len(bids), len(asks)),
            )
        except (
            IndexError, InvalidOperation, KeyError, TypeError, ValueError,
            requests.RequestException,
        ):
            return None

    def get_current_book_update(
        self, symbol: Symbol,
    ) -> tuple[str, NormalizedOrderBook] | None:
        with self._lock:
            buffer = self._buffer
        payload = buffer.snapshot()
        if payload["state"] != "READY" or payload["symbol"] != symbol.value:
            return None
        try:
            bids = tuple(
                _book_level(level["price"], level["size"]) for level in payload["bids"]
            )
            asks = tuple(
                _book_level(level["price"], level["size"]) for level in payload["asks"]
            )
        except (KeyError, TypeError, ValueError):
            return None
        if not bids or not asks:
            return None
        book = NormalizedOrderBook(
            symbol=symbol,
            bids=bids,
            asks=asks,
            health=BookHealth.READY,
            received_at_ms=int(payload["receivedAt"]),
            available_depth=min(len(bids), len(asks)),
        )
        return (
            f"{symbol.value}:{int(payload['sequence'])}:{int(payload['updateId'])}",
            book,
        )


@dataclass(frozen=True)
class _BookUpdateNotification:
    book_update_id: str


SLOW_OWNER_TASK_WARNING_MS = 200.0
# Minimum spacing of deferred continuity-fence release retries (each warms candles).
DEFERRED_RELEASE_RETRY_INTERVAL_S = 10.0

# Autopilot admission gate (#448 S2). Owner-tunable; any breach is WAIT, never ALLOW.
AUTOPILOT_INGRESS_WINDOW_S = 60.0
AUTOPILOT_MAX_QUEUE_LATENCY_MS = 2000.0
AUTOPILOT_MAX_PROCESSING_MS = 2000.0
AUTOPILOT_MAX_PENDING_FRACTION = 0.5


BOOK_UPDATE_TASK_LABEL = "process_orderbook_update"


def _owner_task_label(operation: Callable[[object], None]) -> str:
    if isinstance(operation, str):
        return operation
    target = getattr(operation, "func", operation)  # unwrap functools.partial
    return getattr(target, "__qualname__", None) or type(target).__qualname__


@dataclass(frozen=True)
class _OwnerTask:
    operation: Callable[[object], None]
    enqueued_at: float
    symbol: str
    coverage_role: str
    event_id: str = ""


# Wakes the owner thread when protection work is pending; carries no work itself.
_PROTECTION_WAKE = object()

# MDC-DIAG-1: the ingress snapshot kept with the first continuity fence.
_CONTINUITY_INGRESS_FIELDS = (
    "capacity", "current_pending", "high_watermark", "max_queue_latency_ms",
    "max_processing_ms", "slowest_task_label", "slowest_task_ms",
    "last_symbol", "last_overflow_symbol",
)


def _fence_with_evidence(runtime, symbol: str, reason: str, evidence) -> bool:
    """Owner task: note diagnostics best-effort, then the unchanged fence call."""
    if evidence:
        note = getattr(runtime, "note_continuity_evidence", None)
        if note is not None:
            try:
                note(symbol, evidence)
            except Exception:
                pass
    return runtime.fence_robot_protection_continuity_loss(symbol, reason)


class ProtectionIngressOverflow(RuntimeError):
    """Raised when bounded Robot protection ingress cannot admit another
    event without coalescing or dropping it.

    Never caught-and-ignored: the only correct response is to surface
    unhealthy/continuity-lost protection coverage, not to claim healthy
    coverage while quietly discarding evidence.
    """


def make_autopilot_protection_health(
    coverage,
    runtime,
    *,
    window_s: float = AUTOPILOT_INGRESS_WINDOW_S,
    max_queue_latency_ms: float = AUTOPILOT_MAX_QUEUE_LATENCY_MS,
    max_processing_ms: float = AUTOPILOT_MAX_PROCESSING_MS,
    max_pending_fraction: float = AUTOPILOT_MAX_PENDING_FRACTION,
):
    """Autopilot protection-health source: coverage health AND recent ingress load.

    True only with healthy coverage and a calm recent ingress window; False on
    overload; None (-> WAIT, PROTECTION_HEALTH_UNKNOWN) when a required metric is
    missing or invalid, or when the window has no sample while symbols are covered. Read-only: it never touches protection, admission or
    manual lifecycle, only the Autopilot policy input.
    """

    def number(value, *, positive=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value < 0 or (positive and value == 0):
            return None
        return value

    def provider():
        try:
            if not coverage.is_healthy():
                return False
            read = getattr(runtime, "protection_ingress_recent", None)
            metrics = read(window_s) if callable(read) else None
            if not isinstance(metrics, Mapping):
                return None
            capacity = number(metrics.get("capacity"), positive=True)
            pending = number(metrics.get("current_pending"))
            samples = number(metrics.get("recent_samples"))
            latency = number(metrics.get("recent_max_queue_latency_ms"))
            processing = number(metrics.get("recent_max_processing_ms"))
            if None in (capacity, pending, samples, latency, processing):
                return None
        except Exception:
            return None
        if pending >= capacity * max_pending_fraction:
            return False
        if latency > max_queue_latency_ms or processing > max_processing_ms:
            return False
        if samples == 0:
            # No ingress sample is proof of calm only while nothing is covered:
            # a covered or armed symbol streams ordered events through ingress,
            # so a silent window there is unproven freshness (UNKNOWN).
            try:
                health = coverage.health()
                covered = health.get("covered_symbols")
                armed = health.get("armed_symbols")
            except Exception:
                return None
            if not isinstance(covered, (tuple, list, set, frozenset)):
                return None
            if not isinstance(armed, (tuple, list, set, frozenset)):
                return None
            if covered or armed:
                return None
        return True

    return provider


class SerializedPaperRuntime:
    def __init__(self, factory, *, protection_ingress_capacity: int = 64) -> None:
        if protection_ingress_capacity <= 0:
            raise ValueError("protection_ingress_capacity must be positive")
        self._requests: queue.Queue = queue.Queue()
        # A successful final shutdown proof seals *future* owner operations.
        # Admission and the seal share this lock, so queued-but-not-yet-run
        # requests cannot slip through the gap between proof and exit.
        self._shutdown_gate = threading.Lock()
        self._shutdown_sealed = False
        self._book_update_lock = threading.Lock()
        self._latest_book_update_id: str | None = None
        self._book_update_pending = False
        # Bounds only the Robot protection admission path (enqueue()/
        # _OwnerTask): every accepted event stays ordered and distinct
        # (never coalesced), but once this many are admitted and not yet
        # processed, a further enqueue() fails closed instead of growing
        # self._requests without bound. call()/enqueue_book_update's
        # Workspace coalescing path are untouched by this limit.
        #
        # Admitted protection tasks wait in their own FIFO, not behind
        # ordinary work: the owner drains every already-admitted protection
        # task before it starts any call()/book update, so a protection event
        # waits for at most the one ordinary task already running.
        self._protection_ingress_capacity = protection_ingress_capacity
        self._protection_ingress_lock = threading.Lock()
        self._protection_tasks: deque[_OwnerTask] = deque()
        self._protection_wake_pending = False
        self._protection_ingress_pending = 0
        self._protection_ingress_high_watermark = 0
        self._protection_ingress_max_queue_latency_ms = 0.0
        self._protection_ingress_max_processing_ms = 0.0
        # Time-bounded ingress samples; count caps must not shorten the safety window.
        self._protection_ingress_recent: deque[tuple[float, float, float]] = deque()
        # Slowest owner request of any kind since start: (ms, kind, label source).
        # Written only by the owner thread as one tuple; the label is resolved lazily.
        self._slowest_owner_task: tuple[float, str | None, object] = (0.0, None, None)
        self._owner_diagnostics_disabled = False
        self._candle_cache = None  # the owned runtime's CachedClosedCandleProvider, if any
        self._catchup_evidence = None  # the owned runtime's PreparedCatchupEvidence, if any
        self._evidence_book_provider = None  # the owned runtime's book provider, if any
        self._shadow_deferred_metrics = None  # the owned runtime's SHADOW deferred counters, if any
        self._protection_ingress_last_symbol: str | None = None
        self._protection_ingress_last_role: str | None = None
        self._protection_ingress_last_overflow_symbol: str | None = None
        self._protection_ingress_last_overflow_role: str | None = None
        self._ready = threading.Event()
        self._initialization_error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            args=(factory,),
            name="paper-runtime-owner",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait()
        if self._initialization_error is not None:
            raise RuntimeError("PAPER runtime initialization failed") from self._initialization_error

    def call(self, operation, timeout: float = 15.0):
        completed = threading.Event()
        response: dict[str, object] = {}
        with self._shutdown_gate:
            if self._shutdown_sealed:
                raise RuntimeError("PAPER shutdown sealed; new owner work refused")
            if not self._thread.is_alive():
                raise RuntimeError("PAPER runtime owner is unavailable")
            self._requests.put((operation, completed, response))
        if not completed.wait(timeout):
            raise TimeoutError("PAPER runtime operation timed out")
        error = response.get("error")
        if isinstance(error, BaseException):
            raise error
        return response.get("result")

    def seal_shutdown(self) -> None:
        """Only the owner thread may seal after proving full PAPER quiescence.

        Refuse if protected ingress arrived during the proof. All later owner
        calls, including ones queued behind the proof callback, must fail.
        The normal close() sentinel remains legal after sealing.
        """
        if threading.get_ident() != self._thread.ident:
            raise RuntimeError("shutdown seal requires PAPER owner thread")
        with self._shutdown_gate:
            with self._protection_ingress_lock:
                if self._protection_ingress_pending:
                    raise RuntimeError("protection ingress pending during shutdown proof")
                self._shutdown_sealed = True

    def start_robot_monitor(self, *, private_box_research_snapshot=None,
                            private_box_capture=None, wedge_geometry_observer=None) -> None:
        """Bind self.call as the owned PaperRuntime's Robot command dispatcher
        and start RobotBreakoutMonitor's background thread.

        Call once, after __init__ returns (the owner thread's dispatch loop
        is guaranteed running by then) -- never during construction, since
        the factory runs before this object's own __init__ has returned and
        nothing is pulling the request queue yet.
        """
        self.call(lambda runtime: runtime.start_robot_monitor(
            self.call, private_box_research_snapshot=private_box_research_snapshot,
            private_box_capture=private_box_capture,
            wedge_geometry_observer=wedge_geometry_observer,
        ))

    def enqueue_book_update(self, book_update_id: str) -> None:
        if not book_update_id:
            raise ValueError("book_update_id must be non-empty")
        with self._shutdown_gate:
            if self._shutdown_sealed:
                raise RuntimeError("PAPER shutdown sealed; book update refused")
            if not self._thread.is_alive():
                raise RuntimeError("PAPER runtime owner is unavailable")
            with self._book_update_lock:
                self._latest_book_update_id = book_update_id
                if self._book_update_pending:
                    return
                self._book_update_pending = True
            self._requests.put(_BookUpdateNotification(book_update_id))

    def enqueue(
        self,
        operation: Callable[[object], None],
        *,
        symbol: str = "",
        coverage_role: str = "UNKNOWN",
        event_id: str = "",
    ) -> None:
        """Submit ``operation`` to the serialized owner without waiting for it.

        Unlike ``enqueue_book_update``, every admitted call is a distinct
        queued item: nothing is coalesced or overwritten, so ordered
        admission (e.g. Robot protection crossing evidence) survives a burst
        intact. Unlike ``call()``, the caller never blocks on the owner
        thread -- required so a market-data thread can never stall behind
        PAPER runtime/SQLite work.

        Bounded: once ``protection_ingress_capacity`` admitted tasks are
        pending, this raises ``ProtectionIngressOverflow`` instead of
        growing ``self._requests`` without limit. Callers must treat that as
        a fail-closed continuity-loss signal, never a silent drop -- this
        method never coalesces, drops, or blocks to paper over overload.
        """
        normalized_symbol = symbol.strip().upper()
        normalized_role = coverage_role.strip().upper() or "UNKNOWN"
        with self._shutdown_gate:
            if self._shutdown_sealed:
                raise RuntimeError("PAPER shutdown sealed; ingress refused")
            if not self._thread.is_alive():
                raise RuntimeError("PAPER runtime owner is unavailable")
            with self._protection_ingress_lock:
                if self._protection_ingress_pending >= self._protection_ingress_capacity:
                    self._protection_ingress_last_overflow_symbol = normalized_symbol or None
                    self._protection_ingress_last_overflow_role = normalized_role
                    report_incident(
                        "INGRESS_OVERFLOW", event_id=event_id,
                        capacity=self._protection_ingress_capacity,
                        pending=self._protection_ingress_pending,
                        symbol=normalized_symbol, role=normalized_role,
                    )
                    raise ProtectionIngressOverflow(
                        "Robot protection ingress is saturated "
                        f"(capacity={self._protection_ingress_capacity}, "
                        f"symbol={normalized_symbol or 'UNKNOWN'}, role={normalized_role})"
                    )
                self._protection_ingress_pending += 1
                self._protection_ingress_high_watermark = max(
                    self._protection_ingress_high_watermark,
                    self._protection_ingress_pending,
                )
                self._protection_ingress_last_symbol = normalized_symbol or None
                self._protection_ingress_last_role = normalized_role
                if self._protection_ingress_pending in (
                    max(1, self._protection_ingress_capacity // 2),
                    self._protection_ingress_capacity,
                ):
                    report_incident(
                        "INGRESS_WATERMARK", event_id=event_id,
                        pending=self._protection_ingress_pending,
                        capacity=self._protection_ingress_capacity,
                        symbol=normalized_symbol, role=normalized_role,
                    )
                self._protection_tasks.append(_OwnerTask(
                    operation,
                    time.perf_counter(),
                    normalized_symbol,
                    normalized_role,
                    event_id,
                ))
                wake = not self._protection_wake_pending
                self._protection_wake_pending = True
            if wake:
                self._requests.put(_PROTECTION_WAKE)

    def enqueue_continuity_fence(self, operation: Callable[[object], None]) -> None:
        """Submit a safety fence without re-entering saturated market-event ingress.

        The owner drains all previously admitted protection tasks before this
        request. Honor the same shutdown admission gate as normal enqueue().
        """
        with self._shutdown_gate:
            if self._shutdown_sealed:
                raise RuntimeError("PAPER shutdown sealed; continuity fence refused")
            if not self._thread.is_alive():
                raise RuntimeError("PAPER runtime owner is unavailable")
            self._requests.put((operation, threading.Event(), {}))

    def fetch_manual_evidence(self, symbols) -> dict[str, object]:
        """Execution-time books for manual PAPER commands, read OFF the owner.

        Called on the HTTP handler thread before it queues owner work: the
        streamed book when one exists, otherwise the provider's REST read,
        symbols in parallel. A failed or missing read simply yields no entry;
        the owner then fails closed rather than fetching.
        """
        provider = self._evidence_book_provider
        unique = sorted({str(symbol).strip().upper() for symbol in symbols if symbol})
        if provider is None or not unique:
            return {}

        streamed = getattr(provider, "get_streamed_book", None)

        def read(symbol: str):
            try:
                key = Symbol(symbol)
                book = streamed(key) if streamed is not None else None
                # A stream can be present yet too old for the PAPER Market
                # executor's 1000ms limit. Refresh OFF the owner thread,
                # rather than sending a stale non-None book and never trying
                # the existing provider fallback.
                now_ms = int(time.time() * 1000)
                if (
                    book is not None
                    and book.symbol == key
                    and 0 <= now_ms - book.received_at_ms <= 1000
                ):
                    return symbol, book
                return symbol, provider.get_book(key)
            except Exception:
                LOGGER.warning("manual PAPER evidence read failed symbol=%s", symbol, exc_info=True)
                return symbol, None

        with ThreadPoolExecutor(
            max_workers=min(8, len(unique)), thread_name_prefix="manual-evidence",
        ) as pool:
            return {symbol: book for symbol, book in pool.map(read, unique) if book is not None}

    def warm_robot_closed_candles(self) -> None:
        """Fetch closed candles for APPROVED candidates on the calling thread.

        Called by Robot command handlers before they queue owner work that
        synchronizes pending entries, so that work reads cached candles
        instead of blocking the owner thread on REST.
        """
        cache = self._candle_cache
        if cache is not None:
            symbols = self.call(lambda runtime: runtime.robot_approved_candidate_symbols())
            cache.warm(symbols)
        # Admission catch-up klines for still-uninitialized candidates are
        # fetched here as well; the owner only consumes prepared evidence.
        evidence = self._catchup_evidence
        if evidence is not None:
            evidence.prepare(self.call(lambda runtime: runtime.robot_catchup_targets()))

    def protection_ingress_metrics(self) -> dict[str, object]:
        cache = self._candle_cache
        candle_cache = (
            cache.metrics() if cache is not None
            else {"candle_cache_hits": 0, "candle_cache_misses_owner": 0}
        )
        slowest_ms, slowest_kind, slowest_source = self._slowest_owner_task
        slowest_label = (
            _owner_task_label(slowest_source) if slowest_source is not None else None
        )
        with self._protection_ingress_lock:
            return {
                "capacity": self._protection_ingress_capacity,
                "current_pending": self._protection_ingress_pending,
                "high_watermark": self._protection_ingress_high_watermark,
                "max_queue_latency_ms": self._protection_ingress_max_queue_latency_ms,
                "max_processing_ms": self._protection_ingress_max_processing_ms,
                "slowest_task_kind": slowest_kind,
                "slowest_task_label": slowest_label,
                "slowest_task_ms": slowest_ms,
                **candle_cache,
                "last_symbol": self._protection_ingress_last_symbol,
                "last_role": self._protection_ingress_last_role,
                "last_overflow_symbol": self._protection_ingress_last_overflow_symbol,
                "last_overflow_role": self._protection_ingress_last_overflow_role,
            }

    def autopilot_shadow_deferred_metrics(self) -> dict[str, object] | None:
        """Read off the owner (the counters have their own lock); None without a runtime."""
        metrics = self._shadow_deferred_metrics
        return None if metrics is None else metrics()

    def protection_ingress_recent(self, window_s: float) -> dict[str, object]:
        """Recent-window protection ingress load for the Autopilot admission gate.

        The lifetime maxima in protection_ingress_metrics() never decay and the
        owner has drained its backlog whenever an admission runs, so only
        completed samples inside ``window_s`` plus the age of the oldest
        still-queued task describe the load an admission would join.
        """
        now = time.monotonic()
        now_perf = time.perf_counter()
        with self._protection_ingress_lock:
            retention_cutoff = now - AUTOPILOT_INGRESS_WINDOW_S
            while (
                self._protection_ingress_recent
                and self._protection_ingress_recent[0][0] < retention_cutoff
            ):
                self._protection_ingress_recent.popleft()
            samples = [item for item in self._protection_ingress_recent if now - item[0] <= window_s]
            queued_wait_ms = (
                (now_perf - self._protection_tasks[0].enqueued_at) * 1000
                if self._protection_tasks else 0.0
            )
            return {
                "capacity": self._protection_ingress_capacity,
                "current_pending": self._protection_ingress_pending,
                "recent_samples": len(samples),
                "recent_max_queue_latency_ms": max(
                    [queued_wait_ms, *(item[1] for item in samples)]),
                "recent_max_processing_ms": max([0.0, *(item[2] for item in samples)]),
            }

    def close(self) -> None:
        if not self._thread.is_alive():
            return
        completed = threading.Event()
        self._requests.put((None, completed, {}))
        completed.wait(15)
        self._thread.join(timeout=15)

    def _observe_owner_task(
        self, kind: str, label_source: object, processing_ms: float, detail: str = "",
        *, event_id: str = "", ingress_queue_latency_ms: float = 0.0,
        ingress_pending: int = 0, symbol: str = "", role: str = "",
    ) -> None:
        """Owner thread only. Cheap unless the task is slow or the slowest so far.

        Diagnostics must never take down the owner thread: the first failure is
        logged once and disables them for the rest of the process.
        """
        if self._owner_diagnostics_disabled:
            return
        try:
            if processing_ms > self._slowest_owner_task[0]:
                self._slowest_owner_task = (processing_ms, kind, label_source)
            if processing_ms > SLOW_OWNER_TASK_WARNING_MS:
                LOGGER.warning(
                    "Slow PAPER owner task: kind=%s task=%s processing_ms=%.1f queue_depth=%d%s",
                    kind, _owner_task_label(label_source), processing_ms,
                    self._requests.qsize(), detail,
                )
                report_incident(
                    "OWNER_SLOW", event_id=event_id,
                    task_kind=kind, task_label=_owner_task_label(label_source),
                    processing_ms=processing_ms, queue_depth=self._requests.qsize(),
                    ingress_queue_latency_ms=ingress_queue_latency_ms,
                    ingress_pending=ingress_pending, symbol=symbol, role=role,
                )
        except Exception:
            self._owner_diagnostics_disabled = True
            LOGGER.exception("PAPER owner diagnostics failed; disabling")

    def _drain_protection_tasks(self, runtime) -> None:
        """Owner thread only. Run every protection task admitted so far, in
        admission order. Tasks admitted during the drain post a fresh wake and
        run before the next ordinary request, so ordinary work still advances
        one request per drain round and neither class can starve the other."""
        with self._protection_ingress_lock:
            self._protection_wake_pending = False
            batch = list(self._protection_tasks)
            self._protection_tasks.clear()
        for task in batch:
            self._run_protection_task(runtime, task)

    def _run_protection_task(self, runtime, task: _OwnerTask) -> None:
        started_at = time.perf_counter()
        queue_latency_ms = (started_at - task.enqueued_at) * 1000
        trace = None
        try:
            with capture_callback() as trace:
                task.operation(runtime)
        except BaseException:
            LOGGER.exception("PAPER owner task failed")
        finally:
            processing_ms = (time.perf_counter() - started_at) * 1000
            with self._protection_ingress_lock:
                self._protection_ingress_pending -= 1
                pending = self._protection_ingress_pending
                self._protection_ingress_max_queue_latency_ms = max(
                    self._protection_ingress_max_queue_latency_ms,
                    queue_latency_ms,
                )
                self._protection_ingress_max_processing_ms = max(
                    self._protection_ingress_max_processing_ms,
                    processing_ms,
                )
                completed_at = time.monotonic()
                retention_cutoff = completed_at - AUTOPILOT_INGRESS_WINDOW_S
                while (
                    self._protection_ingress_recent
                    and self._protection_ingress_recent[0][0] < retention_cutoff
                ):
                    self._protection_ingress_recent.popleft()
                self._protection_ingress_recent.append(
                    (completed_at, queue_latency_ms, processing_ms))
            timing_detail = ""
            if processing_ms > SLOW_OWNER_TASK_WARNING_MS and trace is not None:
                try:
                    timing_detail = " protection_timing=" + json.dumps(
                        trace.report(task.event_id, processing_ms), separators=(",", ":"),
                    )
                except Exception:
                    timing_detail = " protection_timing=unavailable"
            self._observe_owner_task(
                "protection", task.operation, processing_ms,
                f" queue_latency_ms={queue_latency_ms:.1f} protection_pending={pending}"
                f" symbol={task.symbol or 'UNKNOWN'} role={task.coverage_role}" + timing_detail
                if processing_ms > SLOW_OWNER_TASK_WARNING_MS else "",
                event_id=task.event_id, ingress_queue_latency_ms=queue_latency_ms,
                ingress_pending=pending, symbol=task.symbol, role=task.coverage_role,
            )

    def _run(self, factory) -> None:
        runtime = None
        try:
            runtime = factory()
        except BaseException as exc:
            self._initialization_error = exc
            self._ready.set()
            return
        self._candle_cache = getattr(runtime, "robot_closed_candle_cache", None)
        self._catchup_evidence = getattr(runtime, "robot_catchup_evidence", None)
        self._evidence_book_provider = getattr(runtime, "_book_provider", None)
        self._shadow_deferred_metrics = getattr(runtime, "autopilot_shadow_deferred_metrics", None)
        self._ready.set()
        try:
            while True:
                request = self._requests.get()
                # Strict priority: protection admitted before this point runs
                # before the ordinary request just dequeued. A final seal is
                # legal only with no outstanding protection ingress.
                self._drain_protection_tasks(runtime)
                if request is _PROTECTION_WAKE:
                    continue
                if self._shutdown_sealed:
                    if isinstance(request, _BookUpdateNotification):
                        with self._book_update_lock:
                            self._book_update_pending = False
                        continue
                    operation, completed, response = request
                    if operation is None:
                        completed.set()
                        return
                    response["error"] = RuntimeError(
                        "PAPER shutdown sealed; queued owner work refused")
                    completed.set()
                    continue
                if isinstance(request, _BookUpdateNotification):
                    with self._book_update_lock:
                        book_update_id = (
                            self._latest_book_update_id or request.book_update_id
                        )
                        self._book_update_pending = False
                    started_at = time.perf_counter()
                    try:
                        runtime.process_orderbook_update(book_update_id)
                    except BaseException:
                        LOGGER.exception(
                            "PAPER Limit update processing failed; book_update_id=%s",
                            book_update_id,
                        )
                    self._observe_owner_task(
                        "book_update", BOOK_UPDATE_TASK_LABEL,
                        (time.perf_counter() - started_at) * 1000,
                    )
                    continue
                operation, completed, response = request
                if operation is None:
                    completed.set()
                    return
                started_at = time.perf_counter()
                try:
                    response["result"] = operation(runtime)
                except BaseException as exc:
                    response["error"] = exc
                finally:
                    processing_ms = (time.perf_counter() - started_at) * 1000
                    completed.set()
                self._observe_owner_task("call", operation, processing_ms)
        finally:
            runtime.close()


def configure_bybit_proxy_environment() -> str:
    """Apply the optional Bybit proxy to this process and its child processes."""
    if "BYBITSCANNER_BYBIT_PROXY" in os.environ:
        proxy = os.environ["BYBITSCANNER_BYBIT_PROXY"].strip()
        if proxy:
            os.environ["ALL_PROXY"] = proxy
            os.environ["all_proxy"] = proxy
        else:
            os.environ.pop("ALL_PROXY", None)
            os.environ.pop("all_proxy", None)
        return proxy
    return os.environ.get("ALL_PROXY", os.environ.get("all_proxy", "")).strip()


def validate_bybit_proxy(proxy: str, *, timeout: float = 3.0) -> None:
    if not proxy:
        return
    parsed = urlparse(proxy)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if parsed.scheme not in {"socks5", "socks5h"} or not parsed.hostname or not port:
        raise RuntimeError(
            "BYBITSCANNER_BYBIT_PROXY must be a socks5:// or socks5h:// URL with a port"
        )
    try:
        with socket.create_connection((parsed.hostname, port), timeout=timeout):
            return
    except OSError as exc:
        raise RuntimeError(
            f"Configured Bybit SOCKS proxy is unavailable at {parsed.hostname}:{port}"
        ) from exc


def create_bybit_websocket_connection(url: str, *, timeout: float):
    proxy = configure_bybit_proxy_environment()
    if not proxy:
        return websocket.create_connection(url, timeout=timeout)
    parsed = urlparse(proxy)
    target = urlparse(url)
    proxy_socket = socks.socksocket()
    proxy_socket.set_proxy(
        socks.SOCKS5,
        parsed.hostname,
        parsed.port,
        rdns=parsed.scheme == "socks5h",
        username=unquote(parsed.username) if parsed.username else None,
        password=unquote(parsed.password) if parsed.password else None,
    )
    proxy_socket.settimeout(BYBIT_WEBSOCKET_CONNECT_TIMEOUT)
    active_socket = proxy_socket
    try:
        proxy_socket.connect((target.hostname, target.port or 443))
        active_socket = ssl.create_default_context().wrap_socket(
            proxy_socket, server_hostname=target.hostname,
        )
        connection = websocket.create_connection(
            url, timeout=BYBIT_WEBSOCKET_CONNECT_TIMEOUT, socket=active_socket,
        )
        connection.settimeout(timeout)
        return connection
    except BaseException:
        active_socket.close()
        raise


def create_bybit_rest_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    proxy = configure_bybit_proxy_environment()
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    return session


@dataclass
class MarketDataSession:
    symbol: str
    public_orderbook: PublicOrderBookBuffer
    public_trades: PublicTradeBuffer
    public_klines: dict[str, object]
    generation: int = 0

    def wait_until_ready(self, timeout: float) -> bool:
        return self.public_orderbook.wait_until_ready(timeout)

    def close(self) -> None:
        self.public_orderbook.set_update_consumer(None)
        self.public_orderbook.close()
        self.public_trades.close()
        for buffer in self.public_klines.values():
            buffer.close()


class WorkspaceMarketDataManager:
    def __init__(self, instruments: InstrumentRegistry, provider: LiveOrderBookProvider,
                 runtime: SerializedPaperRuntime, initial: MarketDataSession, *,
                 hub: MarketDataHub | None = None,
                 session_factory: Callable[[str, Decimal], MarketDataSession] | None = None,
                 readiness_timeout: float = 15.0,
                 initial_readiness_timeout: float | None = None) -> None:
        self._instruments = instruments
        self._provider = provider
        self._runtime = runtime
        self._active = initial
        self._hub = hub
        self._generation = 1
        self._active.generation = self._generation
        self._session_factory = session_factory or create_market_data_session
        self._readiness_timeout = readiness_timeout
        self._initial_readiness_timeout = (
            readiness_timeout
            if initial_readiness_timeout is None
            else initial_readiness_timeout
        )
        self._lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self._controller = (
            WorkspaceController(hub, initial, self._activate_hub_context)
            if hub is not None else None
        )
        self._workspace_streams = WorkspaceStreamBroker(
            self.client_projection, self.client_instrument,
        )

    _WORKSPACE_LISTENER = "workspace"

    def _activate_hub_context(
        self, previous: SymbolContext, replacement: SymbolContext,
    ) -> None:
        """Install the coalescing Workspace consumer via the shared fan-out.

        Uses add/remove_update_listener rather than set_update_consumer
        directly, so an independent consumer on the same buffer (e.g. Robot
        protection coverage) is never clobbered by a Workspace symbol switch.
        """
        try:
            replacement.add_update_listener(
                self._WORKSPACE_LISTENER, self._runtime.enqueue_book_update,
            )
            self._provider.set_buffer(replacement.public_orderbook)
            previous.remove_update_listener(self._WORKSPACE_LISTENER)
        except Exception:
            replacement.remove_update_listener(self._WORKSPACE_LISTENER)
            self._provider.set_buffer(previous.public_orderbook)
            previous.add_update_listener(
                self._WORKSPACE_LISTENER, self._runtime.enqueue_book_update,
            )
            raise

    def switch(self, symbol: str) -> MarketDataSession:
        if self._controller is not None:
            return self._controller.switch(symbol, self._readiness_timeout)
        if not isinstance(symbol, str) or not symbol.strip():
            raise UnsupportedWorkspaceInstrument(
                "Unsupported Workspace instrument",
                requested_symbol=symbol if isinstance(symbol, str) else None,
                active_symbol=self._active.symbol,
            )
        normalized = symbol.strip().upper()
        with self._switch_lock:
            with self._lock:
                if normalized == self._active.symbol:
                    return self._active
                try:
                    tick_size = self._instruments.get(normalized).tick_size
                except UnsupportedWorkspaceInstrument as exc:
                    if exc.active_symbol is None:
                        raise UnsupportedWorkspaceInstrument(
                            str(exc), requested_symbol=normalized,
                            active_symbol=self._active.symbol,
                        ) from exc
                    raise
                except LookupError as exc:
                    raise UnsupportedWorkspaceInstrument(
                        f"Unsupported Workspace instrument: {normalized}",
                        requested_symbol=normalized, active_symbol=self._active.symbol,
                    ) from exc
            try:
                replacement = self._session_factory(normalized, tick_size)
            except Exception as exc:
                raise WorkspaceInstrumentBootstrapFailure(
                    f"Workspace instrument bootstrap failed: {normalized}",
                    requested_symbol=normalized, active_symbol=self._active.symbol,
                ) from exc
            try:
                ready = replacement.wait_until_ready(self._readiness_timeout)
            except Exception as exc:
                replacement.close()
                raise UpstreamWorkspaceMarketDataFailure(
                    "Workspace candidate readiness failed at the upstream boundary",
                    requested_symbol=normalized, active_symbol=self._active.symbol,
                ) from exc
            if not ready:
                replacement.close()
                raise WorkspaceCandidateNotReady(
                    "Workspace candidate did not reach composite readiness",
                    requested_symbol=normalized, active_symbol=self._active.symbol,
                )
            with self._lock:
                previous = self._active
                try:
                    replacement.public_orderbook.set_update_consumer(
                        self._runtime.enqueue_book_update,
                    )
                    self._provider.set_buffer(replacement.public_orderbook)
                    previous.public_orderbook.set_update_consumer(None)
                except Exception as exc:
                    replacement.public_orderbook.set_update_consumer(None)
                    self._provider.set_buffer(previous.public_orderbook)
                    previous.public_orderbook.set_update_consumer(
                        self._runtime.enqueue_book_update,
                    )
                    replacement.close()
                    raise UpstreamWorkspaceMarketDataFailure(
                        "Workspace activation failed at the market-data boundary",
                        requested_symbol=normalized, active_symbol=previous.symbol,
                    ) from exc
                self._generation += 1
                replacement.generation = self._generation
                self._active = replacement
            if self._hub is None:
                previous.close()
            return replacement

    def get_active(self, symbol: str) -> tuple[MarketDataSession, int]:
        if self._controller is not None:
            return self._controller.get_active(symbol)
        normalized = symbol.strip().upper()
        with self._lock:
            if normalized != self._active.symbol:
                raise InactiveWorkspace(
                    "Requested instrument is not the active Workspace",
                    requested_symbol=normalized, active_symbol=self._active.symbol,
                )
            return self._active, self._generation

    def is_current(self, session: MarketDataSession, generation: int) -> bool:
        if self._controller is not None:
            return self._controller.is_current(session, generation)
        with self._lock:
            return self._active is session and self._generation == generation

    def client_projection(self, symbol: str) -> ClientMarketProjection:
        context, generation = self.get_active(symbol)
        return ClientMarketProjection(
            context, generation, is_current=self.is_current,
        )

    def client_instrument(self, symbol: str) -> dict[str, str]:
        instrument = self._instruments.get(symbol)
        return {
            "symbol": instrument.symbol,
            "tick_size": str(instrument.tick_size),
            "quantity_step": str(instrument.quantity_step),
            "min_quantity": str(instrument.min_order_quantity),
            "min_notional": str(instrument.min_notional_value),
            "price_precision": str(max(0, -instrument.tick_size.normalize().as_tuple().exponent)),
            "quantity_precision": str(max(0, -instrument.quantity_step.normalize().as_tuple().exponent)),
        }

    @property
    def workspace_streams(self) -> WorkspaceStreamBroker:
        return self._workspace_streams

    @property
    def instruments(self) -> list[dict[str, str]]:
        return self._instruments.api_projection()

    @property
    def workspace_state(self) -> object:
        if self._controller is None:
            return None
        return self._controller.state()

    @property
    def workspace_diagnostics(self) -> dict[str, object]:
        if self._controller is None:
            with self._lock:
                active = self._active
                generation = self._generation
            book = active.public_orderbook
            book_snapshot = book.snapshot() if hasattr(book, "snapshot") else {}
            ready = (
                book_snapshot.get("state") == "READY"
                if book_snapshot else bool(getattr(book, "ready", False))
            )
            diagnostic = {
                "requested_symbol": active.symbol,
                "active_symbol": active.symbol,
                "active_generation": generation,
                "switch_state": "READY",
                "pending_symbol": None,
                "last_error": None,
                "readiness": {
                    "ready": ready,
                    "book_ready": ready,
                },
                "upstream": None,
            }
        else:
            diagnostic = self._controller.diagnostics()
        return {**diagnostic, "streams": self._workspace_streams.diagnostics()}

    def ensure_initial_ready(self) -> MarketDataSession:
        if self._controller is not None:
            return self._controller.ensure_initial_ready(
                self._initial_readiness_timeout,
            )
        if not self._active.wait_until_ready(self._initial_readiness_timeout):
            raise TimeoutError("Initial market data did not become READY")
        return self._active

    def close(self) -> None:
        if self._hub is not None:
            if self._controller is not None:
                self._controller.close()
            self._hub.close()
        else:
            with self._lock:
                active = self._active
            active.close()


def create_market_data_session(symbol: str, tick_size: Decimal,
                               runtime: SerializedPaperRuntime | None = None) -> MarketDataSession:
    public_orderbook = PublicOrderBookBuffer(symbol, depth=1000)
    trade_klines = PublicTradeKlineBuffer(symbol, history_limit=1000, tick_size=tick_size)
    public_klines = {
        interval: PublicKlineBuffer(
            symbol, interval=interval, history_limit=1000,
            tick_size=tick_size, session=create_bybit_rest_session(),
        )
        for interval in NATIVE_KLINE_INTERVALS
    }
    public_klines["15s"] = trade_klines
    public_trades = PublicTradeBuffer(
        symbol, tick_size=tick_size, aggregation_window_ms=50,
        book_descriptor_provider=public_orderbook.latest_descriptor,
        raw_trade_consumer=trade_klines.add_trades,
    )
    public_trades.start()
    for public_kline in public_klines.values():
        public_kline.start()
    if runtime is not None:
        public_orderbook.set_update_consumer(runtime.enqueue_book_update)
    public_orderbook.start()
    return MarketDataSession(symbol, public_orderbook, public_trades, public_klines)


def create_symbol_context(symbol: str, tick_size: Decimal) -> SymbolContext:
    public_orderbook = PublicOrderBookBuffer(symbol, depth=1000)
    trade_klines = PublicTradeKlineBuffer(symbol, history_limit=1000, tick_size=tick_size)
    public_klines = {
        interval: PublicKlineBuffer(
            symbol, interval=interval, history_limit=1000,
            tick_size=tick_size, session=create_bybit_rest_session(),
        )
        for interval in NATIVE_KLINE_INTERVALS
    }
    public_klines["15s"] = trade_klines
    public_trades = PublicTradeBuffer(
        symbol, tick_size=tick_size, aggregation_window_ms=50,
        book_descriptor_provider=public_orderbook.latest_descriptor,
        raw_trade_consumer=trade_klines.add_trades,
    )
    for public_kline in public_klines.values():
        public_kline.start()
    return SymbolContext(symbol, public_orderbook, public_trades, public_klines)


# Immutable PriceLevel per exact (price, size) wire strings. A 1000-level book
# changes only a few levels per push, so rebuilding and re-validating every
# Decimal/Price/Quantity/PriceLevel per event dominated owner and ingress CPU.
# The values are frozen and compared by value, so a reused instance is identical
# to a fresh one. Only exact strings are cached (Decimal("1.0") and
# Decimal("1.00") stay distinct); anything else, and every invalid level, takes
# the original construction path and raises exactly as before. Bounded: cleared
# when full. Plain dict operations are atomic under the GIL.
_BOOK_LEVEL_CACHE: dict[tuple[str, str], PriceLevel] = {}
_BOOK_LEVEL_CACHE_LIMIT = 50_000


def _book_level(price, size) -> PriceLevel:
    if type(price) is not str or type(size) is not str:
        return PriceLevel(Price(Decimal(price)), Quantity(Decimal(size)))
    key = (price, size)
    level = _BOOK_LEVEL_CACHE.get(key)
    if level is None:
        level = PriceLevel(Price(Decimal(price)), Quantity(Decimal(size)))
        if len(_BOOK_LEVEL_CACHE) >= _BOOK_LEVEL_CACHE_LIMIT:
            _BOOK_LEVEL_CACHE.clear()
        _BOOK_LEVEL_CACHE[key] = level
    return level


def _normalized_book_from_snapshot(
    symbol: str, payload: dict, *, source_generation: int | None = None,
) -> NormalizedOrderBook | None:
    """Build a NormalizedOrderBook from one PublicOrderBookBuffer.snapshot().

    Returns None for anything not immediately usable as crossing evidence
    (not READY, wrong symbol, or a malformed/empty side) rather than raising,
    so one bad quote cannot interrupt Robot protection coverage.
    """
    if payload.get("state") != "READY" or payload.get("symbol") != symbol:
        return None
    try:
        bids = tuple(
            _book_level(level["price"], level["size"]) for level in payload["bids"]
        )
        asks = tuple(
            _book_level(level["price"], level["size"]) for level in payload["asks"]
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if not bids or not asks:
        return None
    return NormalizedOrderBook(
        symbol=Symbol(symbol),
        bids=bids,
        asks=asks,
        health=BookHealth.READY,
        received_at_ms=int(payload["receivedAt"]),
        available_depth=min(len(bids), len(asks)),
        source_generation=source_generation,
        source_sequence=int(payload["sequence"]),
        source_update_id=int(payload["updateId"]),
        source_event_at_ms=int(payload["timestamp"]),
        source_matching_engine_cts_ms=(
            int(payload["matchingEngineCts"])
            if payload.get("matchingEngineCts") is not None
            else None
        ),
    )


class RobotProtectionCoverageManager:
    """Keep independent MarketDataHub coverage for Robot entry/protection.

    Coverage includes durable pre-entry LIMIT lifecycles that may receive a
    first fill plus non-flat Robot-owned PAPER trades / unresolved protection
    obligations. It is independent of Workspace selection and forwards every
    ordered book update to the serialized PAPER owner for first-fill handling
    and durable crossing evaluation in one pass.

    Every individual update is admitted through SerializedPaperRuntime.enqueue
    (never the coalescing enqueue_book_update path), so a retreat between two
    quotes cannot erase evidence the owner has not evaluated yet. resync() is
    a subscription-set watchdog only -- it decides which symbols need a live
    feed, never the crossing decision itself, which process_orderbook_update's
    sibling evaluate_robot_protection_crossing() makes on the owner thread.
    """

    _LISTENER = "robot-protection"

    def __init__(
        self, hub: MarketDataHub, runtime: SerializedPaperRuntime, *,
        resync_interval_s: float = 5.0,
        recovery_session: requests.Session | None = None,
    ) -> None:
        if resync_interval_s <= 0:
            raise ValueError("resync_interval_s must be positive")
        self._hub = hub
        self._runtime = runtime
        self._resync_interval_s = resync_interval_s
        self._recovery_session = recovery_session or create_bybit_rest_session()
        self._lock = threading.Lock()
        self._covered: dict[str, SymbolContext] = {}
        self._roles: dict[str, str] = {}
        # Explicit fail-closed continuity state: a symbol lands here the
        # moment its protection evidence could not be admitted (overflow or
        # any other admission failure), and only leaves once admission for
        # that symbol succeeds again. Never cleared by silently continuing.
        self._unhealthy: dict[str, str] = {}
        # A recovery may not overtake the ordered barrier for the continuity
        # revision it is meant to reconcile. Revisions also prevent an older
        # recovery callback from clearing a newer disconnect of the same symbol.
        self._continuity_revision: dict[str, int] = {}
        self._disconnect_barrier_pending: dict[str, int] = {}
        self._recovery_inflight: set[str] = set()
        # Proven-recovered fences whose release waits for off-owner candle evidence.
        self._release_retry: set[str] = set()
        self._release_retry_not_before = 0.0
        # Temporary ENTRY_PENDING arms taken before a resting entry LIMIT exists
        # (arm_entry_coverage). resync() keeps them covered and ends each one in
        # the pass that first sees the symbol's durable coverage role.
        self._armed: set[str] = set()
        # Pre-LIMIT handover may legitimately take several watchdog cycles.
        # Only an aged, idle and owner-unclaimed arm is eligible for reaping.
        self._armed_since: dict[str, float] = {}
        self._entry_arm_min_age_s = max(60.0, 2.0 * resync_interval_s)
        # Serializes subscription changes between resync() and arm_entry_coverage().
        self._subscription_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="robot-protection-coverage", daemon=True,
        )

    def start(self) -> None:
        self.resync()
        self._thread.start()

    def is_healthy(self) -> bool:
        """False whenever any covered symbol's most recent admission attempt
        was refused (overflow or otherwise) -- never claim healthy coverage
        while continuity was actually lost."""
        with self._lock:
            return not self._unhealthy

    def health(self) -> dict[str, object]:
        with self._lock:
            health = {
                "healthy": not self._unhealthy,
                "covered_symbols": tuple(sorted(self._covered)),
                "coverage_roles": dict(self._roles),
                "armed_symbols": tuple(sorted(self._armed)),
                "unhealthy_symbols": dict(self._unhealthy),
            }
        if hasattr(self._runtime, "protection_ingress_metrics"):
            health["ingress"] = self._runtime.protection_ingress_metrics()
        if hasattr(self._runtime, "protection_ingress_recent"):
            # Reuse the Autopilot admission window for a read-only proof of
            # drained ingress after an overload. Lifetime high-water marks
            # never decay and must not be mistaken for current queue pressure.
            health["ingress_recent"] = self._runtime.protection_ingress_recent(
                AUTOPILOT_INGRESS_WINDOW_S
            )
        if hasattr(self._runtime, "autopilot_shadow_deferred_metrics"):
            health["autopilot_shadow_deferred"] = self._runtime.autopilot_shadow_deferred_metrics()
        return health

    def _retire_orphan_entry_arms(self) -> None:
        """Reap pre-LIMIT subscriptions after a failed entry without losing coverage.

        An arm is provisional until a resting LIMIT becomes durable. If the
        submission failed or its caller exited before release_entry_coverage(),
        the websocket continues filling the protection owner queue forever.
        Only the Robot monitor is allowed to create arms, so its idle guard
        excludes the arm->LIMIT race while the owner proves that no durable
        work needs the subscription. Unknown proofs leave every arm intact.
        """
        with self._lock:
            now = time.monotonic()
            arms = frozenset(
                symbol for symbol in self._armed
                if (symbol in self._armed_since
                    and now - self._armed_since[symbol] >= self._entry_arm_min_age_s)
            )
        if not arms:
            return
        try:
            guard = self._runtime.call(lambda owner: owner.robot_shutdown_idle_guard())
            with guard:
                def _prove(owner):
                    account = TradingAccountId("paper")
                    durable = set(owner.robot_protection_coverage_symbols())
                    busy = set(durable)
                    for position in owner.store.load_open_position_projections(account):
                        busy.add(position.position_key.symbol.value)
                    for obligation in owner.store.load_unresolved_paper_protection_obligations(account):
                        busy.add(obligation.symbol.value)
                    for command in owner.store.load_unfinished_commands():
                        symbol = getattr(getattr(command, "symbol", None), "value", None)
                        if not isinstance(symbol, str) or not symbol:
                            return None
                        busy.add(symbol)
                    for symbol in arms - busy:
                        if owner.store.load_active_paper_limits(account, Symbol(symbol)):
                            busy.add(symbol)
                    return arms - busy

                orphans = self._runtime.call(_prove)
                if orphans is None:
                    return
                # Do not unsubscribe here: resync() performs the normal
                # listener teardown after it re-reads all durable coverage.
                with self._subscription_lock:
                    with self._lock:
                        self._armed.difference_update(orphans)
                        for symbol in orphans:
                            self._armed_since.pop(symbol, None)
        except Exception:
            # Monitor busy or incomplete evidence: retain protection arms.
            # A later watchdog pass retries without touching the Robot fence.
            return

    def _disconnect_recovery_targets_locked(self) -> set[str]:
        # A failed pre-dispatch caller can release its arm before OR after the
        # ordered disconnect barrier executes. The lost feed still needs its
        # canonical recovery callback; dropping its context/unhealthy record
        # here would strand the durable fence without a recovery source.
        # This is subscription retention, not entry or reconciliation authority.
        return {
            symbol for symbol, reason in self._unhealthy.items()
            if symbol in self._covered and reason.startswith("websocket_disconnect:")
        }

    def resync(self, *, shutdown_strict: bool = False) -> None:
        """Reconcile subscriptions with the owner's current coverage targets.

        Safe to call repeatedly (startup/restart and periodic watchdog); adds
        coverage for newly-admitted symbols and releases it only once the
        owner no longer reports the symbol as needing coverage.
        """
        # Undo only entry arms that lost their pre-LIMIT caller. The
        # authoritative protection subscriptions for trades/orders remain.
        if not shutdown_strict:
            self._retire_orphan_entry_arms()

        def _coverage_state(runtime):
            symbols = runtime.robot_protection_coverage_symbols()
            roles = (
                runtime.robot_protection_coverage_roles()
                if hasattr(runtime, "robot_protection_coverage_roles")
                else {symbol: "UNKNOWN" for symbol in symbols}
            )
            durable_loss = (
                runtime.robot_protection_continuity_loss()
                if hasattr(runtime, "robot_protection_continuity_loss")
                else None
            )
            return symbols, roles, durable_loss

        try:
            symbols, roles, durable_loss = self._runtime.call(_coverage_state)
        except Exception:
            LOGGER.exception("Robot protection coverage resync failed to read coverage targets")
            if shutdown_strict:
                raise
            return
        durable = {symbol.strip().upper() for symbol in symbols if symbol and symbol.strip()}
        if durable_loss is not None:
            durable_symbol, durable_reason = durable_loss
            if durable_symbol in durable:
                with self._lock:
                    if durable_symbol not in self._unhealthy:
                        self._unhealthy[durable_symbol] = durable_reason
                        self._continuity_revision[durable_symbol] = (
                            self._continuity_revision.get(durable_symbol, 0) + 1
                        )
                    elif durable_symbol not in self._continuity_revision:
                        # A restarted manager imports durable loss without an
                        # in-memory generation. Give that existing fence one
                        # local revision so canonical recovery can own it.
                        self._continuity_revision[durable_symbol] = 1
        with self._lock:
            wanted = durable | self._armed
            if not shutdown_strict:
                wanted |= self._disconnect_recovery_targets_locked()
            self._roles = {
                symbol: str(
                    roles.get(symbol, "ENTRY_PENDING" if symbol in self._armed else "UNKNOWN")
                ).strip().upper() or "UNKNOWN"
                for symbol in wanted
            }
            unhealthy = dict(self._unhealthy)
            unhealthy_revisions = {
                symbol: self._continuity_revision.setdefault(symbol, 1)
                for symbol in unhealthy
            }
        for symbol, reason in unhealthy.items():
            if symbol in wanted:
                with self._lock:
                    if symbol in self._disconnect_barrier_pending:
                        continue
                self._enqueue_runtime_fence(
                    symbol, reason, revision=unhealthy_revisions[symbol],
                )
                self._recover_unhealthy_symbol(symbol, reason)
        with self._subscription_lock:
            with self._lock:
                # Gap-free hand-over: an arm ends in the same pass that sees its
                # durable role, so the symbol never leaves ``wanted`` in between.
                self._armed -= durable
                for symbol in durable:
                    self._armed_since.pop(symbol, None)
                wanted = durable | self._armed
                if not shutdown_strict:
                    wanted |= self._disconnect_recovery_targets_locked()
                current = set(self._covered)
                to_add = wanted - current
                to_drop = current - wanted
            for symbol in sorted(to_add):
                try:
                    self._attach(symbol)
                except Exception:
                    self._mark_unhealthy(
                        symbol, "subscribe_failed", self._continuity_evidence(symbol))
                    LOGGER.exception("Robot protection coverage subscribe failed; symbol=%s", symbol)
            for symbol in sorted(to_drop):
                if shutdown_strict:
                    # Do not report quiescence if unsubscribe/discard fails halfway.
                    with self._lock:
                        context = self._covered.get(symbol)
                    if context is not None:
                        context.remove_update_listener(self._LISTENER)
                        context.remove_disconnect_listener(self._LISTENER)
                        self._hub.discard(context)
                    with self._lock:
                        self._covered.pop(symbol, None)
                        self._unhealthy.pop(symbol, None)
                        self._roles.pop(symbol, None)
                    continue
                with self._lock:
                    # A disconnect or a fresh arm can arrive after to_drop
                    # was computed. Recheck under the same lock as the
                    # disconnect callback before destroying recovery evidence.
                    if (symbol in self._armed
                            or symbol in self._disconnect_recovery_targets_locked()):
                        self._roles.setdefault(symbol, "UNKNOWN")
                        continue
                    context = self._covered.pop(symbol, None)
                    self._unhealthy.pop(symbol, None)
                    self._roles.pop(symbol, None)
                if context is None:
                    continue
                context.remove_update_listener(self._LISTENER)
                context.remove_disconnect_listener(self._LISTENER)
                self._hub.discard(context)

    def _attach(self, symbol: str) -> None:
        context = self._hub.subscribe(symbol)
        context.add_update_listener(self._LISTENER, self._listener_for(symbol))
        context.add_disconnect_listener(
            self._LISTENER, self._disconnect_listener_for(symbol),
        )
        with self._lock:
            self._covered[symbol] = context

    def box_impulse_coverage_ready(self, symbol: str) -> bool:
        """Read-only proof of attached healthy protection, including pending arm."""
        normalized = symbol.strip().upper()
        with self._lock:
            return (not self._stop.is_set() and normalized in self._covered
                    and normalized in self._roles and not self._unhealthy)

    def arm_entry_coverage(self, symbol: str) -> bool:
        """Synchronously cover ``symbol`` before a resting entry LIMIT is created.

        Called from the Robot monitor thread, never the owner thread, and makes no
        owner call. Returns True only once this symbol's update and disconnect
        listeners are attached; False means the caller must not create the LIMIT.
        Idempotent. The arm survives resync() until resync() first observes the
        symbol's durable coverage role, or until release_entry_coverage().
        """
        normalized = symbol.strip().upper()
        if not normalized or self._stop.is_set():
            return False
        with self._subscription_lock:
            with self._lock:
                covered = normalized in self._covered
            if not covered:
                try:
                    self._attach(normalized)
                except Exception:
                    LOGGER.exception(
                        "Robot entry coverage arm failed; no entry LIMIT; symbol=%s", normalized,
                    )
                    return False
            with self._lock:
                self._armed.add(normalized)
                self._armed_since.setdefault(normalized, time.monotonic())
                self._roles.setdefault(normalized, "ENTRY_PENDING")
        return True

    def release_entry_coverage(self, symbol: str) -> None:
        """End an arm whose entry LIMIT was not created; resync() drops the feed."""
        with self._lock:
            normalized = symbol.strip().upper()
            self._armed.discard(normalized)
            self._armed_since.pop(normalized, None)

    @contextmanager
    def shutdown_idle_guard(self):
        """Exclude Robot ticks and subscription changes across the final proof.

        Never acquire the monitor guard on the owner thread: its worker may
        itself be waiting for the owner.
        """
        guard = self._runtime.call(lambda runtime: runtime.robot_shutdown_idle_guard())
        with guard:
            with self._subscription_lock:
                yield

    def retire_shutdown_entry_arms(self, database_identity: str) -> dict[str, object]:
        """Shutdown only: prove no future entry ownership before retiring temporary arms."""
        guard = self._runtime.call(lambda runtime: runtime.robot_shutdown_idle_guard())
        # Never acquire the monitor guard on the owner thread (monitor calls that owner).
        with guard:
            with self._subscription_lock:
                def retire(runtime):
                    identity = runtime.live_limit_acceptance_diagnostics()["database_identity"]
                    if not isinstance(identity, str) or not hmac.compare_digest(identity, database_identity):
                        raise RobotRouteLegalityError("database_identity_mismatch")
                    state = runtime.robot_runtime_state()
                    if state is None or (state.mode, state.recovery_status) != (
                        "ROBOT_STOPPED", "ROBOT_STOPPED",
                    ) or runtime.scanner_status().mode != "SCANNER_STOPPED":
                        raise RobotRouteLegalityError("runtime_still_required")
                    # Retiring entry arms is a shutdown mutation, not just a
                    # stopped-Robot check. Another controller may have
                    # re-enabled PAPER_AUTO after Scanner STOP: prove durable
                    # Autopilot OFF on this same serialized owner callback.
                    account = TradingAccountId("paper")
                    autopilot = runtime.store.get_robot_autopilot_state(account)
                    if autopilot is None or autopilot.mode != "OFF":
                        raise RobotRouteLegalityError("autopilot_not_durably_off")
                    if runtime.robot_protection_coverage_symbols():
                        raise RobotRouteLegalityError("durable_protection_required")
                    if runtime.store.load_active_robot_candidate_states(account):
                        raise RobotRouteLegalityError("robot_entry_ownership_unresolved")
                    with self._lock:
                        arms = set(self._armed)
                    # Include unlinked working orders / fills: a missing durable role
                    # does not prove an arm is orphaned after an interrupted submission.
                    if any(runtime.store.load_active_paper_limits(account, Symbol(symbol)) for symbol in arms):
                        raise RobotRouteLegalityError("temporary_arm_has_working_order")
                    if any(position.position_key.symbol.value in arms for position in
                           runtime.store.load_open_position_projections(account)):
                        raise RobotRouteLegalityError("temporary_arm_has_exposure")
                    return arms
                # Owner calls may finish after a timeout. Keep that queued callback
                # read-only; mutate arms only after a confirmed reply, while guarded.
                arms = self._runtime.call(retire)
                with self._lock:
                    self._armed.difference_update(arms)
                    for symbol in arms:
                        self._armed_since.pop(symbol, None)
                self.resync(shutdown_strict=True)
                return self.health()

    def _load_authoritative_recovery_snapshot(
        self, symbol: str, context: SymbolContext,
    ) -> tuple[str, NormalizedOrderBook] | None:
        """Load one fresh Bybit REST order-book snapshot for continuity recovery."""
        try:
            response = self._recovery_session.get(
                "https://api.bybit.com/v5/market/orderbook",
                params={"category": "linear", "symbol": symbol, "limit": 50},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            result = payload.get("result") if payload.get("retCode") == 0 else None
            if not isinstance(result, dict) or result.get("s") != symbol:
                return None
            bids = tuple(
                PriceLevel(Price(Decimal(level[0])), Quantity(Decimal(level[1])))
                for level in result.get("b", [])
            )
            asks = tuple(
                PriceLevel(Price(Decimal(level[0])), Quantity(Decimal(level[1])))
                for level in result.get("a", [])
            )
            sequence = int(result["seq"])
            update_id = int(result["u"])
            event_at_ms = int(result["ts"])
            matching_engine_cts_ms = (
                int(result["cts"]) if result.get("cts") is not None else None
            )
            if (
                not bids or not asks or sequence < 0 or update_id < 0
                or event_at_ms <= 0
            ):
                return None
            book = NormalizedOrderBook(
                symbol=Symbol(symbol),
                bids=bids,
                asks=asks,
                health=BookHealth.READY,
                received_at_ms=int(time.time() * 1000),
                available_depth=min(len(bids), len(asks)),
                source_generation=context.reconnect_count,
                source_sequence=sequence,
                source_update_id=update_id,
                source_event_at_ms=event_at_ms,
                source_matching_engine_cts_ms=matching_engine_cts_ms,
            )
            return f"{symbol}:rest-recovery:{sequence}:{update_id}", book
        except (
            IndexError, InvalidOperation, KeyError, TypeError, ValueError,
            requests.RequestException,
        ):
            return None

    def _recover_unhealthy_symbol(self, symbol: str, reason: str) -> bool:
        """Actively recover continuity loss without waiting for a WS snapshot."""
        with self._lock:
            if symbol in self._recovery_inflight:
                return False
            if (
                self._unhealthy.get(symbol) != reason
                or symbol in self._disconnect_barrier_pending
            ):
                return False
            context = self._covered.get(symbol)
            if context is None:
                return False
            revision = self._continuity_revision.setdefault(symbol, 1)
            self._recovery_inflight.add(symbol)
        try:
            snapshot = self._load_authoritative_recovery_snapshot(symbol, context)
            if snapshot is None:
                LOGGER.error(
                    "Robot protection authoritative recovery snapshot unavailable; "
                    "symbol=%s reason=%s",
                    symbol, reason,
                )
                return False
            event_id, book = snapshot
            def _recover_on_owner(runtime):
                recovered = bool(runtime.recover_robot_protection_continuity_loss(
                    symbol,
                    book,
                    event_id=event_id,
                    received_at_ms=book.received_at_ms,
                    reason=reason,
                ))
                if recovered:
                    if self._mark_healthy(symbol, revision):
                        self._release_continuity_fence(runtime, symbol)
                return recovered

            return bool(self._runtime.call(_recover_on_owner))
        except Exception:
            LOGGER.exception(
                "Robot protection continuity recovery failed; symbol=%s reason=%s",
                symbol, reason,
            )
            return False
        finally:
            with self._lock:
                self._recovery_inflight.discard(symbol)

    def _listener_for(self, symbol: str) -> Callable[[str], None]:
        return lambda book_update_id: self._on_update(symbol, book_update_id)

    def _disconnect_listener_for(self, symbol: str) -> Callable[[int, str], None]:
        return lambda generation, reason: self._on_disconnect(
            symbol, generation, reason,
        )

    def _on_disconnect(self, symbol: str, generation: int, reason: str) -> None:
        """Enqueue an ordered continuity barrier after old-generation events."""
        with self._lock:
            if symbol not in self._covered:
                return
            coverage_role = self._roles.get(symbol, "UNKNOWN")
            continuity_reason = f"websocket_disconnect:{reason or 'UNKNOWN'}"
            revision = self._continuity_revision.get(symbol, 0) + 1
            self._continuity_revision[symbol] = revision
            self._disconnect_barrier_pending[symbol] = revision
            self._unhealthy[symbol] = continuity_reason
        evidence = self._continuity_evidence(
            symbol, source_generation=generation, coverage_role=coverage_role)

        def _fence_after_prior_events(runtime):
            return _fence_with_evidence(runtime, symbol, continuity_reason, evidence)

        try:
            self._runtime.enqueue(
                _fence_after_prior_events,
                symbol=symbol,
                coverage_role=coverage_role,
            )
            # Admission to protection FIFO is the ordering boundary. From now
            # on its barrier runs before any ordinary watchdog recovery, while
            # a fresh WS snapshot admitted later remains correctly ordered.
            with self._lock:
                if self._disconnect_barrier_pending.get(symbol) == revision:
                    self._disconnect_barrier_pending.pop(symbol, None)
        except ProtectionIngressOverflow:
            with self._lock:
                if self._disconnect_barrier_pending.get(symbol) == revision:
                    self._disconnect_barrier_pending.pop(symbol, None)
            LOGGER.error(
                "Robot protection disconnect barrier ingress overflow; "
                "symbol=%s generation=%s reason=%s",
                symbol, generation, continuity_reason,
            )
        except Exception:
            with self._lock:
                if self._disconnect_barrier_pending.get(symbol) == revision:
                    self._disconnect_barrier_pending.pop(symbol, None)
            LOGGER.exception(
                "Robot protection disconnect barrier admission failed; "
                "symbol=%s generation=%s reason=%s",
                symbol, generation, continuity_reason,
            )

    def _on_update(self, symbol: str, book_update_id: str) -> None:
        with self._lock:
            context = self._covered.get(symbol)
            coverage_role = self._roles.get(symbol, "UNKNOWN")
        if context is None:
            return
        payload = context.public_orderbook.snapshot()
        book = _normalized_book_from_snapshot(
            symbol,
            payload,
            source_generation=context.reconnect_count,
        )
        if book is None:
            return
        expected_event_id = f"{symbol}:{book.source_sequence}:{book.source_update_id}"
        if book_update_id != expected_event_id:
            self._mark_unhealthy(symbol, "event_identity_mismatch", self._continuity_evidence(
                symbol, source_generation=book.source_generation, coverage_role=coverage_role,
                event_id=book_update_id, snapshot_event_id=expected_event_id))
            LOGGER.error(
                "Robot protection book identity mismatch; symbol=%s "
                "listener_event=%s snapshot_event=%s",
                symbol,
                book_update_id,
                expected_event_id,
            )
            return
        received_at_ms = book.received_at_ms
        message_type = payload.get("messageType")
        with self._lock:
            continuity_reason = self._unhealthy.get(symbol)
            continuity_revision = self._continuity_revision.get(symbol, 0)
            barrier_pending = symbol in self._disconnect_barrier_pending
        if continuity_reason is not None and message_type != "snapshot":
            return
        if continuity_reason is not None and barrier_pending:
            return
        def _evaluate_ordered_event(runtime):
            # The immutable event was admitted before any later disconnect
            # barrier. Owner-queue latency must not retroactively invalidate
            # valid old-generation evidence by rereading reconnect_count.
            if continuity_reason is not None:
                with protection_span("recovery"):
                    recovered = runtime.recover_robot_protection_continuity_loss(
                        symbol,
                        book,
                        event_id=book_update_id,
                        received_at_ms=received_at_ms,
                        reason=continuity_reason,
                    )
                    if recovered:
                        if self._mark_healthy(symbol, continuity_revision):
                            self._release_continuity_fence(runtime, symbol)
                    return recovered
            return runtime.process_robot_market_event(
                symbol, book, event_id=book_update_id, received_at_ms=received_at_ms,
            )

        try:
            self._runtime.enqueue(
                _evaluate_ordered_event,
                symbol=symbol,
                coverage_role=coverage_role,
                event_id=book_update_id,
            )
        except ProtectionIngressOverflow:
            self._mark_unhealthy(symbol, "ingress_overflow", self._continuity_evidence(
                symbol, source_generation=book.source_generation, coverage_role=coverage_role,
                event_id=book_update_id))
            metrics = (
                self._runtime.protection_ingress_metrics()
                if hasattr(self._runtime, "protection_ingress_metrics")
                else {}
            )
            LOGGER.error(
                "Robot protection ingress overflow -- coverage is unhealthy; "
                "symbol=%s role=%s event=%s metrics=%s",
                symbol, coverage_role, book_update_id, metrics,
            )
            return
        except Exception:
            self._mark_unhealthy(symbol, "admission_failed", self._continuity_evidence(
                symbol, source_generation=book.source_generation, coverage_role=coverage_role,
                event_id=book_update_id))
            LOGGER.exception(
                "Robot protection coverage admission failed; symbol=%s event=%s",
                symbol, book_update_id,
            )
            return
    def _enqueue_runtime_fence(
        self, symbol: str, reason: str, evidence: Mapping[str, object] | None = None,
        *, revision: int | None = None,
    ) -> None:
        try:
            def fence(runtime):
                if revision is not None:
                    with self._lock:
                        if (
                            self._continuity_revision.get(symbol) != revision
                            or self._unhealthy.get(symbol) != reason
                        ):
                            return False
                return _fence_with_evidence(runtime, symbol, reason, evidence)

            submit_fence = getattr(self._runtime, "enqueue_continuity_fence", None)
            if submit_fence is not None:
                submit_fence(fence)
            else:
                # Compatibility for existing isolated mock runtime contracts.
                self._runtime.enqueue(fence)
        except Exception:
            LOGGER.exception(
                "Robot protection coverage could not durably fence admission; "
                "will retry; symbol=%s reason=%s",
                symbol, reason,
            )

    def _mark_unhealthy(
        self, symbol: str, reason: str, evidence: Mapping[str, object] | None = None,
    ) -> None:
        with self._lock:
            revision = (
                self._continuity_revision.get(symbol, 0) + 1
            )
            self._continuity_revision[symbol] = revision
            self._unhealthy[symbol] = reason
        self._enqueue_runtime_fence(symbol, reason, evidence, revision=revision)

    def _continuity_evidence(self, symbol: str, **known: object) -> dict[str, object]:
        """MDC-DIAG-1: bounded facts for the fence about to be queued; never raises.

        Captured here, off the owner, when continuity is lost: the owner keeps only
        the first fence's copy and writes it through its background diagnostics writer.
        """
        try:
            evidence: dict[str, object] = {"evidence_captured_at_ms": int(time.time() * 1000)}
            evidence.update({key: value for key, value in known.items() if value is not None})
            try:
                metrics = self._runtime.protection_ingress_metrics()
                for key in _CONTINUITY_INGRESS_FIELDS:
                    evidence["ingress_" + key] = metrics.get(key)
            except Exception:
                evidence["ingress_metrics"] = "UNAVAILABLE"
            return evidence
        except Exception:
            return {}  # the fail-closed fence that follows must never depend on this

    def _mark_healthy(self, symbol: str, revision: int) -> bool:
        with self._lock:
            if (
                self._continuity_revision.get(symbol) != revision
                or symbol in self._disconnect_barrier_pending
            ):
                return False
            self._unhealthy.pop(symbol, None)
            return True

    def _release_continuity_fence(self, runtime, symbol: str) -> None:
        """Owner thread only, after a proven recovery. The runtime releases only
        the barrier this coverage-loss event created, and only while every
        covered symbol's ingress is healthy.

        Reconciliation may scan durable entry/exit ownership for seconds.
        Never start that optional heavy pass while ordered STOP/TAKE events
        are already backed up behind this owner. The existing coverage
        watchdog retries after the ingress drains. A deferred release keeps
        the original durable admission fence intact.
        """
        measure = getattr(self._runtime, "protection_ingress_metrics", None)
        if callable(measure):
            try:
                metrics = measure()
                pending = metrics.get("current_pending")
                capacity = metrics.get("capacity")
                if (type(pending) is int and type(capacity) is int
                        and capacity > 0 and pending >= max(2, capacity // 8)):
                    with self._lock:
                        self._release_retry.add(symbol)
                    return
            except Exception:
                # Metrics are advisory. The canonical Robot reconciliation
                # remains evidence-gated; do not alter trading on an invalid
                # telemetry read.
                pass
        try:
            runtime.release_robot_protection_continuity_fence(
                symbol, ingress_healthy=self.is_healthy,
            )
        except Exception:
            LOGGER.exception(
                "Robot protection continuity fence release failed; symbol=%s", symbol,
            )
        # The runtime defers the release (fence untouched, admission closed) while a
        # reconciliation would need closed-candle evidence that was not prepared off
        # the owner thread; retry it from the coverage thread after warming the cache.
        deferred = False
        try:
            deferred = bool(runtime.robot_continuity_release_deferred())
        except Exception:
            LOGGER.exception("Robot continuity release deferral check failed")
        with self._lock:
            if deferred:
                self._release_retry.add(symbol)
            else:
                self._release_retry.discard(symbol)

    def _retry_deferred_fence_releases(self) -> None:
        """Coverage thread, never the owner: warm candles, then retry on the owner."""
        with self._lock:
            pending = sorted(self._release_retry)
        if not pending:
            return
        now = time.monotonic()
        if now < self._release_retry_not_before:
            return
        self._release_retry_not_before = now + DEFERRED_RELEASE_RETRY_INTERVAL_S
        warm = getattr(self._runtime, "warm_robot_closed_candles", None)
        if warm is not None:
            try:
                warm()
            except Exception:
                LOGGER.warning("Robot candle cache warm-up failed", exc_info=True)
        for symbol in pending:
            try:
                self._runtime.call(
                    lambda runtime, symbol=symbol: self._release_continuity_fence(runtime, symbol)
                )
            except Exception:
                LOGGER.exception(
                    "Robot continuity fence deferred release failed; symbol=%s", symbol,
                )

    def _run(self) -> None:
        while not self._stop.wait(self._resync_interval_s):
            self.resync()
            try:
                self._retry_deferred_fence_releases()
            except Exception:
                LOGGER.exception("Robot continuity fence release retry failed")

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
        with self._lock:
            covered = dict(self._covered)
            self._covered.clear()
            self._recovery_inflight.clear()
            self._disconnect_barrier_pending.clear()
        for symbol, context in covered.items():
            context.remove_update_listener(self._LISTENER)
            context.remove_disconnect_listener(self._LISTENER)
            self._hub.discard(context)


class PaperHttpHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/diary/simulator-bridge/facts":
            # Bound read-only export, not a general device-accessible PAPER API.
            # An owner-authenticated request must first have been DELIVERED
            # to this exact paired device; no bearer token can select a ticker,
            # account, revision, episode, arbitrary file or private Bybit data.
            from terminal.diary.simulator_launch_relay import (
                RelayForbidden, RelayInvalid,
            )
            relay = getattr(self.server, "simulator_launch_relay", None)
            if relay is None:
                self._json_response(503, {"ok": False, "error": "simulator_bridge_disabled"})
                return
            params = parse_qs(parsed.query, keep_blank_values=True)
            if (set(params) != {"device_id", "request_id"}
                    or any(len(v) != 1 for v in params.values())):
                self._json_response(400, {"ok": False, "error": "invalid_simulator_fact_request"})
                return
            try:
                facts = relay.authorized_facts_payload(
                    device=params["device_id"][0],
                    token=self.headers.get("X-BybitScanner-Simulator-Device-Token", ""),
                    request_id=params["request_id"][0],
                )
            except RelayForbidden:
                self._json_response(403, {"ok": False, "error": "simulator_device_unauthorized"})
                return
            except RelayInvalid:
                self._json_response(404, {"ok": False, "error": "episode_fact_request_unavailable"})
                return
            self._json_response(200, json.loads(facts))
            return

        if parsed.path == "/api/diary/simulator-bridge/poll":
            # A paired local device initiates an outbound GET. No Nginx owner
            # credentials or trading secrets are shared with the device.
            from terminal.diary.simulator_launch_relay import (
                RelayForbidden, RelayInvalid,
            )
            relay = getattr(self.server, "simulator_launch_relay", None)
            if relay is None:
                self._json_response(503, {"ok": False, "error": "simulator_bridge_disabled"})
                return
            try:
                params = parse_qs(parsed.query, keep_blank_values=True)
                if (set(params) != {"device_id", "viewer_running"}
                        or any(len(values) != 1 for values in params.values())
                        or params["viewer_running"][0] not in {"0", "1"}):
                    raise RelayInvalid("invalid_simulator_device")
                event = relay.poll(
                    device=params["device_id"][0],
                    token=self.headers.get("X-BybitScanner-Simulator-Device-Token", ""),
                    viewer_running=params["viewer_running"][0] == "1",
                )
            except RelayForbidden:
                self._json_response(403, {"ok": False, "error": "simulator_device_unauthorized"})
                return
            except RelayInvalid:
                self._json_response(400, {"ok": False, "error": "invalid_simulator_device"})
                return
            self._json_response(200, {"ok": True, **event})
            return

        if parsed.path == OPERATOR_DIAGNOSTICS_PATH:
            if not self._operator_authorized():
                self._json_response(403, {"ok": False, "error": "operator_unauthorized"})
                return
            try:
                diagnostics = self.server.runtime.call(
                    lambda runtime: runtime.live_limit_acceptance_diagnostics()
                )
            except Exception:
                self._json_response(503, {"ok": False, "error": "operator_diagnostics_unavailable"})
                return
            self._json_response(200, {"ok": True, **diagnostics})
            return

        if parsed.path == "/api/robot/native-entry-agent-snapshot":
            observer = getattr(self.server, "native_entry_monitoring_observer", None)
            if observer is None:
                self._json_response(503, {"ok": False, "error": "native_entry_monitoring_disabled"})
                return
            from terminal.runtime.native_entry_refusal_monitor import native_entry_agent_snapshot
            try:
                history = getattr(observer, "_native_stage_history", ())
                snapshot = native_entry_agent_snapshot(history, now_ms=int(time.time() * 1000))
            except Exception:
                self._json_response(503, {"ok": False, "error": "native_entry_snapshot_unavailable"})
                return
            self._json_response(200, {"ok": True, **snapshot})
            return

        if parsed.path == "/api/robot/native-entry-monitoring":
            observer = getattr(self.server, "native_entry_monitoring_observer", None)
            if observer is None:
                self._json_response(503, {"ok": False, "error": "native_entry_monitoring_disabled"})
                return
            from terminal.runtime.native_entry_refusal_monitor import persistent_native_entry_reasons
            history = getattr(observer, "_native_stage_history", ())
            persistent = persistent_native_entry_reasons(history)
            self._json_response(200, {
                "ok": True,
                "persistent_reasons": persistent,
                "intervals": [
                    {"start_ms": start, "end_ms": end, "counts": dict(counts)}
                    for start, end, counts in history
                ],
            })
            return

        if parsed.path == "/api/robot/wedge-breakeven-evidence":
            # Fixed redacted proof on the existing local backend; run the
            # bounded query-only read outside the serialized trading owner.
            from terminal.application.robot_breakeven_evidence import read_wedge_breakeven_evidence
            try:
                build_sha = self.server.runtime.call(
                    lambda runtime: runtime.live_limit_acceptance_diagnostics()["build_sha"]
                )
                result = read_wedge_breakeven_evidence(self.server.diary_source_db_path)
            except Exception:
                self._json_response(503, {"ok": False, "error": "breakeven_evidence_unavailable"})
                return
            self._json_response(200, {"ok": True, "build_sha": build_sha, "result": result})
            return

        if parsed.path == "/api/robot/protection-health":
            try:
                health = self.server.robot_protection_coverage.health()
            except Exception:
                self._json_response(
                    503,
                    {"ok": False, "error": "robot_protection_health_unavailable"},
                )
                return
            self._json_response(200, {"ok": True, **health})
            return

        if parsed.path == "/api/health":
            # Only the serialized owner can answer, and only an allow-listed
            # subset of its existing runtime attribution leaves the owner thread.
            # Robot admission and acceptance safety are reported as booleans only;
            # NOT ready/safe is still a healthy owner.
            operator_token = getattr(self.server, "operator_token", "")

            def _health_identity(runtime):
                diagnostics = runtime.live_limit_acceptance_diagnostics()
                return {
                    **{key: diagnostics[key] for key in HEALTH_IDENTITY_FIELDS},
                    "robot_admission_ready": runtime.robot_admission_ready() is True,
                    "paper_live_safe": _paper_live_safe(
                        diagnostics.get("live_gates"), operator_token,
                    ),
                }

            try:
                identity = self.server.runtime.call(_health_identity)
            except Exception:
                self._json_response(503, {"ok": False, "error": "paper_runtime_unavailable"})
                return
            self._json_response(
                200,
                {
                    "ok": True, "component": "paper_backend", "mode": "paper", **identity,
                    "scanner_acceptance_ready": _scanner_acceptance_ready(),
                },
            )
            return

        if parsed.path == "/api/robot/position-markers":
            query = parse_qs(parsed.query)
            symbols, trade_ids = query.get("symbol", []), query.get("trade_id", [])
            symbol = symbols[0] if len(symbols) == 1 else ""
            trade_id = trade_ids[0] if len(trade_ids) == 1 else ""
            if not (6 <= len(symbol) <= 32 and symbol.endswith("USDT")
                    and symbol.isascii() and symbol.isupper() and symbol.isalnum()
                    and 1 <= len(trade_id) <= 128 and trade_id.isascii()
                    and all(c.isalnum() or c in "-_" for c in trade_id)):
                self._json_response(400, {"ok": False, "error": "invalid_marker_request"})
                return
            try:
                result = self.server.runtime.call(
                    lambda runtime: _robot_position_markers(
                        runtime, symbol, trade_id, int(time.time() * 1000),
                    )
                )
            except Exception:
                LOGGER.exception("Robot position markers unavailable")
                self._json_response(503, {"ok": False, "error": "robot_markers_unavailable"})
                return
            self._json_response(200 if result["ok"] else 404, result)
            return

        if parsed.path == "/api/robot/day-summary":
            try:
                now_ms = int(time.time() * 1000)
                projection = self.server.runtime.call(
                    lambda runtime: _robot_day_summary(runtime, now_ms)
                )
            except Exception:
                LOGGER.exception("Robot day summary projection unavailable")
                self._json_response(503, {"ok": False, "error": "robot_day_summary_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/robot/state":
            try:
                state = self.server.runtime.call(lambda runtime: runtime.robot_runtime_state())
            except Exception:
                self._json_response(503, {"ok": False, "error": "robot_state_unavailable"})
                return
            if state is None:
                self._json_response(503, {"ok": False, "error": "robot_state_unavailable"})
                return
            self._json_response(200, {"ok": True, **to_primitive(state)})
            return

        if parsed.path == "/api/robot/autopilot":
            try:
                state = self.server.runtime.call(lambda runtime: runtime.autopilot_state())
            except Exception:
                self._json_response(503, {"ok": False, "error": "autopilot_unavailable"})
                return
            self._json_response(200, {"ok": True, **to_primitive(state)})
            return

        if parsed.path == "/api/scanner/status":
            try:
                def scanner_snapshot(runtime):
                    state = runtime.scanner_status()
                    observer = getattr(runtime, "scanner_worker_quiescent", None)
                    settled = observer() if callable(observer) else None
                    return state, settled

                result, settled = self.server.runtime.call(scanner_snapshot)
            except Exception:
                self._json_response(503, {"ok": False, "error": "scanner_control_unavailable"})
                return
            snapshot = {"ok": True, **to_primitive(result)}
            # Legacy/test runtimes without this observation retain their
            # existing response shape. Modern runtimes expose a real bool.
            if type(settled) is bool:
                snapshot["worker_quiescent"] = settled
            # Passive read-only view of EXISTING hub subscriptions only.
            # Never subscribe, invoke PAPER owner for market data, or infer
            # complete taker flow / Impulse order admission from this status.
            hub = getattr(getattr(self.server, "market_data", None), "_hub", None)
            read_impulse = getattr(hub, "impulse_source_diagnostics", None)
            if callable(read_impulse):
                try:
                    snapshot["impulse_source"] = read_impulse()
                except Exception:
                    LOGGER.exception("Passive Scanner Impulse source status unavailable")
                    snapshot["impulse_source"] = {
                        "scope": "EXISTING_HUB_SUBSCRIPTIONS_ONLY",
                        "state": "UNAVAILABLE",
                        "source_complete": False,
                        "trading_authorized": False,
                    }
            self._json_response(200, snapshot)
            return

        if parsed.path == "/api/scanner/progress":
            # #449: last-written child progress is read-only filesystem
            # evidence, NEVER a request through the serialized PAPER owner.
            # Neither a completed old file nor a RUNNING snapshot proves
            # current process liveness or safe STOP/deploy.
            try:
                from horn_scanner import read_progress

                snapshot = read_progress()
            except (OSError, ValueError):
                self._json_response(503, {
                    "ok": False, "error": "scanner_progress_unavailable",
                })
                return
            self._json_response(200, {
                "ok": True, "available": snapshot is not None,
                "scope": "last_written_snapshot_only",
                "progress": snapshot,
            })
            return

        if parsed.path == "/api/scanner/mirror-levels":
            # Read-only projection of the Scanner's durable MIRROR state files; it never
            # touches the PAPER owner thread or the PAPER DB.
            try:
                from mirror_scanner import project_mirror_levels

                include_waiting = parse_qs(parsed.query).get("include_waiting", ["0"])[0] == "1"
                projection = project_mirror_levels(include_waiting=include_waiting)
            except Exception:
                LOGGER.exception("Scanner MIRROR levels projection failed")
                self._json_response(503, {"ok": False, "error": "mirror_levels_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/instruments":
            self._json_response(200, {"ok": True, "instruments": self.server.market_data.instruments})
            return

        if parsed.path == "/api/accounts":
            try:
                catalog = safe_account_catalog(
                    self.server.runtime.call(lambda runtime: runtime.account_catalog())
                )
            except (RuntimeError, TimeoutError, TypeError, ValueError):
                self._json_response(503, {"ok": False, "error": "account_catalog_unavailable"})
                return
            self._json_response(200, {"ok": True, **catalog})
            return

        if parsed.path == "/api/accounts/mode-preferences":
            try:
                preferences = self.server.runtime.call(
                    lambda runtime: runtime.mode_account_preferences()
                )
            except Exception:
                self._json_response(503, {"ok": False, "error": "mode_account_preferences_unavailable"})
                return
            self._json_response(200, {"ok": True, "preferences": preferences})
            return

        if parsed.path == "/api/diary/trades":
            try:
                projection = self.server.runtime.call(_diary_trade_list)
            except Exception:
                LOGGER.exception("Trading Diary trades projection failed")
                self._json_response(
                    503,
                    {"ok": False, "error": "diary_trades_unavailable"},
                )
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/setups":
            try:
                projection = project_setup_store(self.server.diary_setup_store_path)
            except Exception:
                LOGGER.exception("Trading Diary setups projection failed")
                self._json_response(
                    503,
                    {"ok": False, "error": "diary_setups_unavailable"},
                )
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/ticker-finrez":
            # Read-only PAPER execution/attribution projection. This backend is
            # never a source of MAIN-account history or unscoped robot PnL.
            params = parse_qs(parsed.query, keep_blank_values=True)
            custom = params.get("period") == ["CUSTOM"]
            required = {"account_id", "owner", "period"}
            if custom:
                required |= {"date_from", "date_to"}
            if (set(params) != required
                    or any(len(values) != 1 for values in params.values())
                    or params["period"][0] not in {"TODAY", "DAY", "WEEK", "MONTH", "YEAR", "ALL", "CUSTOM"}
                    or params["owner"][0] not in {"MANUAL", "ROBOT"}):
                self._json_response(400, {"ok": False, "error": "finrez_scope_required"})
                return
            if params["account_id"][0] != "paper":
                self._json_response(404, {"ok": False, "error": "finrez_scope_unavailable"})
                return
            now_ms = int(time.time() * 1000)
            range_args = {}
            if custom:
                range_args = {"date_from": params["date_from"][0], "date_to": params["date_to"][0]}
                try:
                    custom_period_bounds_ms(now_ms=now_ms, **range_args)
                except ValueError:
                    self._json_response(400, {"ok": False, "error": "finrez_range_invalid"})
                    return
            try:
                snapshot = load_paper_source_snapshot(
                    self.server.diary_source_db_path,
                    include_wedge_evidence=params["owner"][0] == "ROBOT",
                )
                projection = project_paper_ticker_pnl(
                    snapshot, account_id="paper", owner=params["owner"][0],
                    period=params["period"][0], now_ms=now_ms, **range_args,
                )
                projection = attach_verified_entry_notional_returns(snapshot, projection)
                projection = attach_verified_episode_patterns(
                    snapshot, projection,
                    d2_path=getattr(self.server, "diary_setup_store_path", None),
                )
                projection = attach_verified_wedge_signals(snapshot, projection)
                projection = attach_verified_robot_pattern_signals(snapshot, projection)
            except (StatisticsScopeError, ValueError):
                self._json_response(503, {"ok": False, "error": "finrez_evidence_unavailable"})
                return
            except Exception:
                LOGGER.exception("Ticker Finrez projection unavailable")
                self._json_response(503, {"ok": False, "error": "finrez_evidence_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path in {"/api/diary/episode-facts", "/api/diary/episode-candles"}:
            market_context = parsed.path == "/api/diary/episode-candles"
            # Exactly one selected closed PAPER episode. Read-only evidence
            # from the same source snapshot as the Finrez episode index;
            # never dispatch to Scanner/Robot or query a private exchange API.
            params = parse_qs(parsed.query, keep_blank_values=True)
            required = {"account_id", "owner", "trade_episode_id", "source_revision"}
            allowed = required | ({"interval", "from_ms", "to_ms"} if market_context else set())
            if (not required <= set(params) <= allowed
                    or any(len(v) != 1 for v in params.values())
                    or params["owner"][0] not in {"ROBOT", "MANUAL"}):
                self._json_response(400, {"ok": False, "error": "episode_facts_scope_required"})
                return
            interval = params["interval"][0] if "interval" in params else None
            if interval is not None and interval not in {"1", "5", "15", "60", "240", "D"}:
                self._json_response(400, {"ok": False, "error": "unsupported_trade_timeframe"})
                return
            market_range = {}
            if market_context and ("from_ms" in params or "to_ms" in params):
                if (interval is None or not {"from_ms", "to_ms"} <= set(params)
                        or any(not 1 <= len(params[key][0]) <= 16
                               or not params[key][0].isascii()
                               or not params[key][0].isdecimal()
                               for key in ("from_ms", "to_ms"))):
                    self._json_response(400, {"ok": False, "error": "invalid_episode_market_range"})
                    return
                market_range = {key: int(params[key][0]) for key in ("from_ms", "to_ms")}
            if params["account_id"][0] != "paper":
                self._json_response(404, {"ok": False, "error": "episode_facts_scope_unavailable"})
                return
            episode_id, revision = params["trade_episode_id"][0], params["source_revision"][0]
            if (len(episode_id) != 27 or not episode_id.startswith("te_")
                    or any(char not in "0123456789abcdef" for char in episode_id[3:])
                    or not 1 <= len(revision) <= 20 or not revision.isascii()
                    or not revision.isdecimal() or revision[0] == "0"):
                self._json_response(400, {"ok": False, "error": "episode_facts_identity_invalid"})
                return
            try:
                snapshot = (load_paper_source_snapshot(
                    self.server.diary_source_db_path, include_wedge_evidence=False,
                ) if market_context else load_paper_source_snapshot(
                    self.server.diary_source_db_path, include_wedge_evidence=True,
                    include_optional_campaign_evidence=params["owner"][0] == "ROBOT",
                ))
                project_episode = (project_paper_closed_episode_market_locator if market_context
                                   else project_paper_closed_episode_facts)
                projection = project_episode(
                    snapshot, account_id="paper", owner=params["owner"][0],
                    trade_episode_id=episode_id, source_revision=int(revision),
                    now_ms=int(time.time() * 1000),
                )
                if market_context:
                    from retrospective_signal_bars import (
                        RetrospectiveBarsError, fetch_closed_episode_market_window,
                    )
                    try:
                        market = fetch_closed_episode_market_window(
                            symbol=projection["symbol"],
                            opened_at_ms=projection["opened_at_ms"],
                            closed_at_ms=projection["closed_at_ms"],
                            now_ms=int(time.time() * 1000),
                            interval=interval, **market_range,
                        )
                    except RetrospectiveBarsError as exc:
                        if interval is not None and str(exc) in {
                            "episode_market_window_too_large", "no_closed_episode_market_bars",
                            "invalid_episode_market_range",
                        }:
                            self._json_response(422, {"ok": False, "error": str(exc)})
                            return
                        self._json_response(503, {"ok": False, "error": "episode_market_history_unavailable"})
                        return
                    self._json_response(200, {
                        "ok": True, "schema": "BYBITSCANNER_CLOSED_EPISODE_MARKET_V1",
                        "account_id": projection["account_id"], "owner": projection["owner"],
                        "trade_episode_id": projection["trade_episode_id"],
                        "source_revision": projection["source_revision"],
                        "symbol": projection["symbol"], "side": projection["side"],
                        "opened_at_ms": projection["opened_at_ms"],
                        "closed_at_ms": projection["closed_at_ms"], **market,
                    })
                    return
                campaign_context = project_selected_campaign_context(snapshot, projection)
                if campaign_context is not None:
                    projection["campaign_context"] = campaign_context
                # The optional D2 setup/decision database is independent from
                # PAPER. It is read only by exact episode ID, never initialized.
                # Its lack of a link is explicitly NOT proof of a Robot signal.
                d2_context = project_episode_d2_context_read_only(
                    getattr(self.server, "diary_setup_store_path", None),
                    trade_episode_id=episode_id, account_id="paper",
                    symbol=projection["symbol"], side=projection["side"],
                    opening_controller=projection["execution_allocations"][0]["controller"],
                )
                projection["setup_context"] = attach_verified_original_geometry(
                    d2_context, symbol=projection["symbol"],
                    opened_at_ms=projection["opened_at_ms"],
                )
                candidate_geometry = project_exact_candidate_archive_geometry(
                    snapshot, projection, d2_context,
                )
                if candidate_geometry is not None:
                    projection["candidate_geometry"] = candidate_geometry
                else:
                    mirror_geometry = project_exact_mirror_original_geometry(snapshot, projection, d2_context)
                    if mirror_geometry is not None:
                        projection["mirror_original_geometry"] = mirror_geometry
                    box_geometry = project_exact_box_plan_geometry(snapshot, projection, d2_context)
                    if box_geometry is not None:
                        projection["box_plan_geometry"] = box_geometry
                from terminal.diary.episode_context import project_wedge_revision_history
                revisions = project_wedge_revision_history(self.server.diary_source_db_path, projection)
                if revisions is not None:
                    projection["geometry_revisions"] = revisions
            except EpisodeFactsSourceChanged:
                self._json_response(409, {"ok": False, "error": "episode_facts_source_changed"})
                return
            except EpisodeFactsNotFound:
                self._json_response(404, {"ok": False, "error": "episode_not_in_scope"})
                return
            except (StatisticsScopeError, ValueError):
                self._json_response(503, {"ok": False, "error": "episode_facts_evidence_unavailable"})
                return
            except Exception:
                LOGGER.exception("Closed episode facts projection unavailable")
                self._json_response(503, {"ok": False, "error": "episode_facts_evidence_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/campaign-lineage":
            # Proven, read-only Robot campaign genealogy only. Does not
            # claim to provide historical decisions, geometry or candles.
            params = parse_qs(parsed.query, keep_blank_values=True)
            if (set(params) != {"account_id", "owner", "trade_episode_id", "source_revision"}
                    or any(len(v) != 1 for v in params.values())
                    or params["owner"][0] not in {"ROBOT", "MANUAL"}):
                self._json_response(400, {"ok": False, "error": "campaign_lineage_scope_required"})
                return
            if params["account_id"][0] != "paper" or params["owner"][0] != "ROBOT":
                self._json_response(404, {"ok": False, "error": "campaign_lineage_scope_unavailable"})
                return
            episode_id, revision = params["trade_episode_id"][0], params["source_revision"][0]
            if (len(episode_id) != 27 or not episode_id.startswith("te_")
                    or any(char not in "0123456789abcdef" for char in episode_id[3:])
                    or not 1 <= len(revision) <= 20 or not revision.isascii()
                    or not revision.isdecimal() or revision[0] == "0"):
                self._json_response(400, {"ok": False, "error": "campaign_lineage_identity_invalid"})
                return
            try:
                snapshot = load_paper_source_snapshot(
                    self.server.diary_source_db_path, include_campaign_evidence=True,
                    include_wedge_evidence=True,
                )
                projection = project_selected_paper_campaign(
                    snapshot, account_id="paper", owner="ROBOT",
                    trade_episode_id=episode_id, source_revision=int(revision),
                )
            except CampaignLineageUnproven:
                # Missing entry ownership / historical reentry is not a
                # fabricated empty campaign or a plausible ticker-based join.
                self._json_response(409, {"ok": False, "error": "campaign_lineage_unproven"})
                return
            except (StatisticsScopeError, ValueError):
                self._json_response(503, {"ok": False, "error": "campaign_lineage_source_unavailable"})
                return
            except Exception:
                LOGGER.exception("Verified campaign lineage unavailable")
                self._json_response(503, {"ok": False, "error": "campaign_lineage_source_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/wedge-lineage":
            # Exact-ID, read-only Robot Wedge episode proof. Same source
            # transaction provides fills, origins, candidate state and orders.
            params = parse_qs(parsed.query, keep_blank_values=True)
            if (set(params) != {"account_id", "owner", "trade_episode_id", "source_revision"}
                    or any(len(v) != 1 for v in params.values())
                    or params["owner"][0] not in {"ROBOT", "MANUAL"}):
                self._json_response(400, {"ok": False, "error": "wedge_lineage_scope_required"})
                return
            if params["account_id"][0] != "paper" or params["owner"][0] != "ROBOT":
                self._json_response(404, {"ok": False, "error": "wedge_lineage_scope_unavailable"})
                return
            episode_id, revision = params["trade_episode_id"][0], params["source_revision"][0]
            if (len(episode_id) != 27 or not episode_id.startswith("te_")
                    or any(char not in "0123456789abcdef" for char in episode_id[3:])
                    or not 1 <= len(revision) <= 20 or not revision.isascii()
                    or not revision.isdecimal() or revision[0] == "0"):
                self._json_response(400, {"ok": False, "error": "wedge_lineage_identity_invalid"})
                return
            try:
                snapshot = load_paper_source_snapshot(
                    self.server.diary_source_db_path, include_wedge_evidence=True,
                )
                projection = project_selected_paper_wedge(
                    snapshot, account_id="paper", owner="ROBOT",
                    trade_episode_id=episode_id, source_revision=int(revision),
                )
            except WedgeLineageUnproven:
                # Includes changed source revision, absent ownership and
                # ambiguous lineage. Never guess from symbol or timestamps.
                self._json_response(409, {"ok": False, "error": "wedge_lineage_unproven"})
                return
            except (StatisticsScopeError, ValueError):
                self._json_response(503, {"ok": False, "error": "wedge_lineage_source_unavailable"})
                return
            except Exception:
                LOGGER.exception("Verified Wedge lineage unavailable")
                self._json_response(503, {"ok": False, "error": "wedge_lineage_source_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/scoped-statistics":
            # This endpoint never creates or fills the archive; the separate
            # read-only source reporter owns materialization after owner approval.
            params = parse_qs(parsed.query, keep_blank_values=True)
            if set(params) != {"account_id", "owner"} or any(len(v) != 1 for v in params.values()):
                self._json_response(400, {"ok": False, "error": "statistics_scope_required"})
                return
            account_id, owner = params["account_id"][0], params["owner"][0]
            # This PAPER backend is not an authority for independently hosted
            # MAIN history. No account fallback, no cross-account reports.
            if account_id != "paper" or owner not in {"MANUAL", "ROBOT"}:
                self._json_response(404, {"ok": False, "error": "statistics_scope_unavailable"})
                return
            archive_path = os.environ.get("BYBITSCANNER_DIARY_ARCHIVE_DB", "").strip()
            if not archive_path:
                self._json_response(503, {"ok": False, "error": "statistics_archive_unavailable"})
                return
            try:
                projection = load_latest_scoped_statistics_read_only(
                    archive_path, account_id=account_id, owner=owner,
                )
            except StatisticsScopeError:
                self._json_response(503, {"ok": False, "error": "statistics_archive_unavailable"})
                return
            if projection is None:
                self._json_response(503, {"ok": False, "error": "statistics_scope_not_materialized"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/diary/statistics":
            try:
                factor_store_path = getattr(self.server, "diary_factor_store_path", None)
                if factor_store_path is None:
                    factor_store_path = self.server.diary_setup_store_path
                projection = self.server.runtime.call(
                    lambda runtime: project_active_account_statistics(
                        runtime.store,
                        account_catalog=safe_account_catalog(runtime.account_catalog()),
                        factor_store_path=factor_store_path,
                    )
                )
            except Exception:
                LOGGER.exception("Trading Diary statistics projection failed")
                self._json_response(
                    503,
                    {"ok": False, "error": "diary_statistics_unavailable"},
                )
                return
            self._json_response(200, {"ok": True, **projection})
            return

        if parsed.path == "/api/workspace/owner-training-examples":
            # Read-only, pattern-filtered OWNER charts. Never trading source.
            from owner_signal_proposal import (
                OwnerSignalProposalError, list_owner_chart_training_examples,
            )
            params = parse_qs(parsed.query)
            patterns = params.get("pattern", [])
            if set(params) != {"pattern"} or len(patterns) != 1:
                self._json_response(400, {"ok": False, "error": "owner_pattern_required"})
                return
            try:
                examples = list_owner_chart_training_examples(patterns[0])
            except OwnerSignalProposalError as exc:
                self._json_response(400, {"ok": False, "error": str(exc)})
                return
            except (OSError, ValueError):
                self._json_response(503, {"ok": False, "error": "owner_examples_unavailable"})
                return
            self._json_response(200, {
                "ok": True, "category": "OWNER_CHART_UNVERIFIED",
                "pattern": patterns[0], "examples": examples,
                "training_authorized": False,
            })
            return

        if parsed.path == "/api/workspace/signal-geometry/candles":
            # Opt-in trade chart, separate from immutable source geometry and
            # PAPER execution evidence. Owner-authenticated, public closed OHLC.
            import re
            from signal_archive import load_frozen_signal_geometry
            from geometry_feedback_store import source_revision
            from retrospective_signal_bars import (
                RetrospectiveBarsError, extension_digest, fetch_closed_trade_timeframe,
            )
            params = parse_qs(parsed.query, keep_blank_values=True)
            if (set(params) != {"signal_id", "interval", "after_ms"}
                    or any(len(v) != 1 for v in params.values())
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", params["signal_id"][0])
                    or params["interval"][0] not in {"1", "5", "15", "60", "240", "D"}
                    or not re.fullmatch(r"[0-9]{1,16}", params["after_ms"][0])):
                self._json_response(400, {"ok": False, "error": "invalid_trade_candle_request"})
                return
            snapshot = load_frozen_signal_geometry(params["signal_id"][0])
            if snapshot is None:
                self._json_response(404, {"ok": False, "error": "source_geometry_not_found"})
                return
            try:
                as_of_ms, bars = fetch_closed_trade_timeframe(
                    snapshot, interval=params["interval"][0],
                    after_ms=int(params["after_ms"][0]),
                )
            except RetrospectiveBarsError as exc:
                error = str(exc)
                status = 503 if error in {
                    "retrospective_history_unavailable", "retrospective_history_incomplete",
                    "retrospective_history_invalid",
                } else 409
                self._json_response(status, {"ok": False, "error": error})
                return
            self._json_response(200, {
                "ok": True, "signal_id": params["signal_id"][0],
                "source_revision": source_revision(snapshot),
                "interval": params["interval"][0], "as_of_ms": as_of_ms,
                "bars_sha256": extension_digest(bars), "bars": bars,
            })
            return

        if parsed.path == "/api/workspace/signal-geometry/preceding":
            # Owner-authenticated public historical OHLC; the source archive
            # stays immutable. Bind the request and response to its revision.
            import re
            from signal_archive import load_frozen_signal_geometry
            from geometry_feedback_store import source_revision
            from retrospective_signal_bars import (
                RetrospectiveBarsError, extension_digest, fetch_closed_prefix,
            )
            params = parse_qs(parsed.query, keep_blank_values=True)
            if (not {"signal_id", "source_revision"}.issubset(params)
                    or set(params) - {"signal_id", "source_revision", "before_ms", "from_ms"}
                    or {"before_ms", "from_ms"}.issubset(params)
                    or any(len(v) != 1 for v in params.values())
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", params["signal_id"][0])
                    or not re.fullmatch(r"[a-f0-9]{64}", params["source_revision"][0])
                    or any(not re.fullmatch(r"[0-9]{1,16}", params[name][0])
                           for name in ("before_ms", "from_ms") if name in params)):
                self._json_response(400, {"ok": False, "error": "invalid_preceding_request"})
                return
            signal_id = params["signal_id"][0]
            snapshot = load_frozen_signal_geometry(signal_id)
            if snapshot is None:
                self._json_response(404, {"ok": False, "error": "source_geometry_not_found"})
                return
            revision = source_revision(snapshot)
            if revision != params["source_revision"][0]:
                self._json_response(409, {"ok": False, "error": "source_snapshot_revision_conflict"})
                return
            try:
                from_ms, bars = fetch_closed_prefix(
                    snapshot, **({"from_ms": int(params["from_ms"][0])} if "from_ms" in params
                                 else {"before_ms": int(params["before_ms"][0]) if "before_ms" in params else None}),
                )
            except RetrospectiveBarsError as exc:
                error = str(exc)
                status = 503 if error in {
                    "retrospective_history_unavailable", "retrospective_history_incomplete",
                    "retrospective_history_invalid",
                } else 409
                self._json_response(status, {"ok": False, "error": error})
                return
            self._json_response(200, {
                "ok": True, "signal_id": signal_id, "source_revision": revision,
                "symbol": snapshot["symbol"], "timeframe": str(snapshot["timeframe"]),
                "from_ms": from_ms, "bars_sha256": extension_digest(bars), "bars": bars,
            })
            return

        if parsed.path == "/api/workspace/signal-geometry/continuation":
            # Explicit owner-initiated historical extension; archival source
            # stays immutable, only fully closed Bybit candles are returned.
            import re
            from signal_archive import load_frozen_signal_geometry
            from retrospective_signal_bars import (
                RetrospectiveBarsError, extension_digest, fetch_closed_extension,
            )
            params = parse_qs(parsed.query)
            ids = params.get("signal_id", [])
            after = params.get("after_ms", [])
            if (set(params) - {"signal_id", "after_ms"} or len(ids) != 1
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", ids[0])
                    or len(after) > 1
                    or (after and not re.fullmatch(r"[0-9]{1,16}", after[0]))):
                self._json_response(400, {"ok": False, "error": "invalid_continuation_request"})
                return
            snapshot = load_frozen_signal_geometry(ids[0])
            if snapshot is None:
                self._json_response(404, {"ok": False, "error": "source_geometry_not_found"})
                return
            try:
                as_of_ms, extra = fetch_closed_extension(
                    snapshot, after_ms=int(after[0]) if after else None,
                )
            except RetrospectiveBarsError as exc:
                self._json_response(409 if str(exc) != "retrospective_history_unavailable" else 503,
                                    {"ok": False, "error": str(exc)})
                return
            self._json_response(200, {
                "ok": True,
                "signal_id": ids[0],
                "source_revision": __import__("geometry_feedback_store").source_revision(snapshot),
                "as_of_ms": as_of_ms,
                "bars_sha256": extension_digest(extra),
                "bars": extra,
            })
            return

        if parsed.path == "/api/workspace/signal-geometry":
            # Read-only exact immutable source evidence, behind the same
            # Nginx owner-auth gate as the other /api/workspace/ routes.
            # Backend remains loopback-only; never expose :8765 publicly.
            import re
            from signal_archive import load_frozen_signal_geometry, load_original_signal
            ids = parse_qs(parsed.query).get("signal_id", [])
            if (len(ids) != 1 or
                    not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", ids[0])):
                self._json_response(400, {"ok": False, "error": "signal_id_required"})
                return
            snapshot = load_frozen_signal_geometry(ids[0])
            if snapshot is None:
                self._json_response(404, {"ok": False, "error": "signal_geometry_not_found"})
                return
            from geometry_feedback_store import bars_digest, latest_review, source_revision
            try:
                review = latest_review(ids[0], snapshot=snapshot)
            except Exception:
                LOGGER.exception("Geometry feedback lookup failed")
                self._json_response(503, {"ok": False, "error": "geometry_review_unavailable"})
                return
            meta = load_original_signal([ids[0]]) or {}
            digest = source_revision(snapshot)
            response = {
                "ok": True, "snapshot": snapshot,
                "original_pattern": meta.get("pattern"),
                "snapshot_revision": digest,
                "bars_sha256": bars_digest(snapshot),
                "latest_review": review,
            }
            # Source labels are read-only; never substitute them for the
            # original pattern used in review identity or Wedge lineage.
            if "mirror_origin" in snapshot or ids[0].startswith(("mirror-origin:", "mirror-first:")):
                from telegram_labels import mirror_origin_label, mirror_role_label

                origin = snapshot.get("mirror_origin") or {}
                response["mirror_origin_label"] = mirror_origin_label(
                    origin.get("source"), origin.get("pattern"),
                )
                response["mirror_role_label"] = mirror_role_label(
                    origin.get("source"), retest_confirmed=origin.get("retest_confirmed") is True,
                ) or None
            side = {"Falling Wedge": "LONG", "Rising Wedge": "SHORT"}.get(meta.get("pattern"))
            path = getattr(self.server, "diary_source_db_path", None)
            if (path is not None and side is not None
                    and meta.get("candidate_id") == ids[0]
                    and meta.get("geometry_sha256") == digest
                    and meta.get("symbol") == snapshot.get("symbol")):
                from terminal.diary.episode_context import project_source_wedge_revisions
                revisions = project_source_wedge_revisions(
                    path, {"signal_id": ids[0], "sha256": digest, "snapshot": snapshot},
                    symbol=snapshot["symbol"], side=side, through_ms=int(time.time()*1000),
                )
                if revisions is not None:
                    response["geometry_revisions"] = revisions
            self._json_response(200, response)
            return

        if parsed.path == "/api/workspace/account":
            symbols = parse_qs(parsed.query).get("symbol", [])
            if len(symbols) != 1:
                self._json_response(400, {"ok": False, "error": "symbol_required"})
                return
            try:
                projection = self.server.runtime.call(
                    lambda runtime: runtime.workspace_account_projection(symbols[0])
                )
            except Exception:
                self._json_response(503, {"ok": False, "error": "workspace_account_unavailable"})
                return
            self._json_response(200, {"ok": True, **projection})
            return

        account_summary_id = _account_route_id(parsed.path, "summary")
        if account_summary_id is not None:
            try:
                summary = self.server.runtime.call(
                    lambda runtime: runtime.live_account_summary(account_summary_id)
                )
            except (LookupError, ValueError):
                self._json_response(404, {"ok": False, "error": "account_not_found"})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "account_summary_unavailable"})
                return
            self._json_response(200, {"ok": True, "summary": summary})
            return

        if parsed.path == "/api/workspace/state":
            self._json_response(200, {
                "ok": True,
                "workspace": self.server.market_data.workspace_diagnostics,
            })
            return

        if parsed.path == "/api/workspace/stream":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]
            interval = query.get("interval", ["5"])[0]
            stream_id = query.get("stream_id", [None])[0]
            after_raw = query.get("after_sequence", [None])[0]
            try:
                after_sequence = int(after_raw) if after_raw is not None else None
            except ValueError:
                self._json_response(400, {"ok": False, "error": "invalid_resume_sequence"})
                return
            websocket_key = self.headers.get("Sec-WebSocket-Key", "").strip()
            if (
                self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in self.headers.get("Connection", "").lower()
                or self.headers.get("Sec-WebSocket-Version") != "13"
                or not websocket_key
            ):
                self._json_response(426, {"ok": False, "error": "websocket_upgrade_required"})
                return
            try:
                opened = self.server.market_data.workspace_streams.open(
                    symbol, interval, stream_id=stream_id, after_sequence=after_sequence,
                )
            except WorkspaceSemanticError as exc:
                self._workspace_error_response(exc)
                return
            except WorkspaceStreamError:
                self._json_response(503, {"ok": False, "error": "workspace_not_ready"})
                return

            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", websocket_accept(websocket_key))
            self.end_headers()
            self.connection.settimeout(5.0)
            heartbeat_at = time.monotonic() + 10.0
            session = opened.session
            try:
                session.enqueue(opened.events)
                while True:
                    for event in session.drain():
                        self.wfile.write(websocket_text_frame(event))
                    self.wfile.flush()
                    events = session.poll()
                    if events:
                        session.enqueue(events)
                    elif time.monotonic() >= heartbeat_at:
                        session.enqueue((session.heartbeat(),))
                        heartbeat_at = time.monotonic() + 10.0
                    time.sleep(0.02)
            except (WorkspaceStreamBackpressure, StaleProjectionError, TimeoutError):
                self.server.market_data.workspace_streams.drop(session.stream_id)
                self.close_connection = True
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.server.market_data.workspace_streams.detach(session.stream_id)
                self.close_connection = True
                return
            except OSError:
                self.server.market_data.workspace_streams.drop(session.stream_id)
                self.close_connection = True
                return

        if parsed.path == "/api/client-market-projection/stream":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]
            kind = query.get("kind", ["book"])[0]
            interval = query.get("interval", ["5"])[0]
            if kind not in {"book", "trades", "candles"}:
                self._json_response(400, {"ok": False, "error": "unsupported_projection_kind"})
                return
            try:
                projection = self.server.market_data.client_projection(symbol)
                source = (
                    projection.context.public_orderbook if kind == "book"
                    else projection.context.public_klines.get(interval) if kind == "candles"
                    else projection.context.public_trades
                )
            except LookupError:
                self._json_response(409, {"ok": False, "error": "inactive_workspace_symbol"})
                return
            if source is None:
                self._json_response(400, {"ok": False, "error": "unsupported_projection_interval"})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            source_version = -1
            try:
                while True:
                    if kind == "trades":
                        event = projection.trades_event()
                        time.sleep(0.03)
                    else:
                        snapshot = source.snapshot_after(source_version)
                        source_version = int(snapshot.get("version", source_version))
                        event = (
                            projection.book_event()
                            if kind == "book" else projection.candles_event(interval)
                        )
                    if event is None:
                        self.wfile.write(b":keepalive\n\n")
                    else:
                        body = json.dumps(event, separators=(",", ":"))
                        self.wfile.write(f"data:{body}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except StaleProjectionError:
                self.close_connection = True
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        if parsed.path == "/api/public-trades/stream":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]

            try:
                market, generation = self.server.market_data.get_active(symbol)
            except LookupError:
                self._json_response(
                    409,
                    {"ok": False, "error": "inactive_workspace_symbol"},
                )
                return
            public_trades = market.public_trades

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            seen_ids: set[str] = set()

            try:
                while True:
                    if not self.server.market_data.is_current(market, generation):
                        self.close_connection = True
                        return
                    trades = public_trades.snapshot_after(0)
                    if not self.server.market_data.is_current(market, generation):
                        self.close_connection = True
                        return

                    fresh = [
                        trade
                        for trade in trades
                        if trade["id"] not in seen_ids
                    ]

                    if fresh:
                        for trade in fresh:
                            seen_ids.add(trade["id"])

                        if len(seen_ids) > 1000:
                            current_ids = {
                                trade["id"]
                                for trade in trades
                            }
                            seen_ids.intersection_update(current_ids)

                        payload = json.dumps(
                            {"symbol": market.symbol, "generation": generation, "trades": fresh},
                            separators=(",", ":"),
                        )

                        self.wfile.write(
                            f"data:{payload}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()

                    time.sleep(0.03)

            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
            ):
                return

        if parsed.path == "/api/public-orderbook/stream":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]

            try:
                market, generation = self.server.market_data.get_active(symbol)
            except LookupError:
                self._json_response(
                    409,
                    {"ok": False, "error": "inactive_workspace_symbol"},
                )
                return
            public_orderbook = market.public_orderbook

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            version = -1
            try:
                while True:
                    payload = public_orderbook.snapshot_after(version)
                    if not self.server.market_data.is_current(market, generation):
                        self.close_connection = True
                        return
                    next_version = int(payload["version"])
                    if next_version > version:
                        version = next_version
                        body = json.dumps(
                            {**payload, "generation": generation}, separators=(",", ":"),
                        )
                        self.wfile.write(f"data:{body}\n\n".encode("utf-8"))
                    else:
                        self.wfile.write(b":keepalive\n\n")
                    self.wfile.flush()
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
            ):
                return

        if parsed.path == "/api/public-klines/stream":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]
            interval = query.get("interval", ["5"])[0]
            try:
                market, generation = self.server.market_data.get_active(symbol)
            except LookupError:
                market = None
            if market is None or interval not in SUPPORTED_KLINE_INTERVALS or interval not in market.public_klines:
                self._json_response(
                    400, {"ok": False, "error": "unsupported_kline_stream"},
                )
                return
            public_kline = market.public_klines[interval]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            version = -1
            try:
                while True:
                    payload = public_kline.snapshot_after(version)
                    if not self.server.market_data.is_current(market, generation):
                        return
                    next_version = int(payload["version"])
                    if next_version > version:
                        version = next_version
                        body = json.dumps(
                            {**payload, "generation": generation}, separators=(",", ":"),
                        )
                        self.wfile.write(f"data:{body}\n\n".encode("utf-8"))
                    else:
                        self.wfile.write(b":keepalive\n\n")
                    self.wfile.flush()
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
            ):
                return

        if parsed.path == "/api/public-trades":
            query = parse_qs(parsed.query)
            symbol = query.get("symbol", ["BTCUSDT"])[0]

            try:
                market, generation = self.server.market_data.get_active(symbol)
            except LookupError:
                self._json_response(
                    409,
                    {
                        "ok": False,
                        "error": "inactive_workspace_symbol",
                    },
                )
                return

            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                self._json_response(
                    400,
                    {
                        "ok": False,
                        "error": "invalid_after",
                    },
                )
                return

            trades = market.public_trades.snapshot_after(after)
            if not self.server.market_data.is_current(market, generation):
                self._json_response(
                    409,
                    {"ok": False, "error": "inactive_workspace_symbol"},
                )
                return

            self._json_response(
                200,
                {
                    "ok": True,
                    "symbol": market.symbol,
                    "generation": generation,
                    "trades": trades,
                },
            )
            return

        if parsed.path == "/api/paper-state":
            query = parse_qs(parsed.query)
            symbols = query.get("symbol", [])
            if len(symbols) != 1:
                self._json_response(
                    400,
                    {
                        "ok": False,
                        "error": "symbol_required",
                    },
                )
                return

            symbol = symbols[0]
            try:
                state = self.server.runtime.call(
                    lambda runtime: runtime.paper_state(symbol)
                )
            except Exception:
                self._json_response(
                    400,
                    {
                        "ok": False,
                        "error": "invalid_paper_state_request",
                    },
                )
                return

            self._json_response(
                200,
                {
                    "ok": True,
                    **state,
                },
            )
            return

        if parsed.path == "/api/open-positions":
            try:
                inventory = self.server.runtime.call(
                    lambda runtime: runtime.open_positions()
                )
            except Exception:
                self._json_response(
                    503,
                    {"ok": False, "error": "open_positions_unavailable"},
                )
                return
            self._json_response(
                200,
                {"ok": True, **to_primitive(inventory)},
            )
            return

        self._json_response(
            404,
            {
                "ok": False,
                "error": "not_found",
            },
        )

    def _manual_evidence(self, symbol: str) -> dict[str, object]:
        """Handler-thread read of a manual command's execution book (never the owner)."""
        fetch = getattr(self.server.runtime, "fetch_manual_evidence", None)
        if fetch is None:
            return {}
        book = fetch([symbol]).get(str(symbol).strip().upper())
        return {"evidence": book} if book is not None else {}

    def _manual_close_all_evidence(self) -> dict[str, object]:
        fetch = getattr(self.server.runtime, "fetch_manual_evidence", None)
        if fetch is None:
            return {}
        symbols = self.server.runtime.call(lambda runtime: runtime.manual_open_symbols())
        books = fetch(symbols)
        return {"evidence": books} if books else {}

    def _warm_robot_closed_candles(self) -> None:
        # pause/stop/reconcile synchronize pending entries on the owner thread;
        # fetch their candles here first. Failures are ignored: an owner-thread
        # cache miss still falls back to the previous in-place fetch.
        warm = getattr(self.server.runtime, "warm_robot_closed_candles", None)
        if warm is None:
            return
        try:
            warm()
        except Exception:
            LOGGER.warning("Robot candle cache warm-up failed", exc_info=True)

    def _prepare_simulator_facts(self, episode_id: str, owner: str, revision: int) -> dict:
        from terminal.diary.simulator_launch_relay import RelayUnavailable
        try:
            return self._project_simulator_facts(episode_id, owner, revision)
        except (EpisodeFactsSourceChanged, EpisodeFactsNotFound):
            raise
        except Exception:
            LOGGER.exception("Paired episode facts unavailable")
            raise RelayUnavailable("episode_facts_evidence_unavailable") from None

    def _project_simulator_facts(self, episode_id: str, owner: str, revision: int) -> dict:
        # Freeze exact verified evidence at owner request time, not device poll time.
        snapshot = load_paper_source_snapshot(
            self.server.diary_source_db_path, include_wedge_evidence=True,
            include_optional_campaign_evidence=owner == "ROBOT",
        )
        projection = project_paper_closed_episode_facts(
            snapshot, account_id="paper", owner=owner,
            trade_episode_id=episode_id, source_revision=revision,
            now_ms=int(time.time() * 1000),
        )
        campaign_context = project_selected_campaign_context(snapshot, projection)
        if campaign_context is not None:
            projection["campaign_context"] = campaign_context
        # The paired device receives the same exact-ID, read-only D2
        # and immutable archived signal geometry as the owner export.
        # No fallback ticker/time correlation or geometry refitting.
        d2_context = project_episode_d2_context_read_only(
            getattr(self.server, "diary_setup_store_path", None),
            trade_episode_id=episode_id, account_id="paper",
            symbol=projection["symbol"], side=projection["side"],
            opening_controller=projection["execution_allocations"][0]["controller"],
        )
        projection["setup_context"] = attach_verified_original_geometry(
            d2_context, symbol=projection["symbol"],
            opened_at_ms=projection["opened_at_ms"],
        )
        candidate_geometry = project_exact_candidate_archive_geometry(
            snapshot, projection, d2_context,
        )
        if candidate_geometry is not None:
            projection["candidate_geometry"] = candidate_geometry
        else:
            mirror_geometry = project_exact_mirror_original_geometry(snapshot, projection, d2_context)
            if mirror_geometry is not None:
                projection["mirror_original_geometry"] = mirror_geometry
            box_geometry = project_exact_box_plan_geometry(snapshot, projection, d2_context)
            if box_geometry is not None:
                projection["box_plan_geometry"] = box_geometry
        from terminal.diary.episode_context import project_wedge_revision_history
        revisions = project_wedge_revision_history(self.server.diary_source_db_path, projection)
        if revisions is not None:
            projection["geometry_revisions"] = revisions
        return {"ok": True, **projection}

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path in {
            "/api/diary/simulator-bridge/request",
            "/api/diary/simulator-bridge/status",
            "/api/diary/simulator-bridge/pair",
            "/api/diary/simulator-bridge/pair-code",
            "/api/diary/simulator-bridge/pair-claim",
            "/api/diary/simulator-bridge/ack",
        }:
            # Owner-facing routes rely on existing Nginx owner authentication
            # AND pinned same-origin browser checks. Device ACK has its own
            # independent token and never receives PAPER or operator authority.
            from terminal.diary.simulator_launch_relay import (
                RelayForbidden, RelayInvalid, RelayUnavailable,
            )
            relay = getattr(self.server, "simulator_launch_relay", None)
            if relay is None:
                self._json_response(503, {"ok": False, "error": "simulator_bridge_disabled"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 320:
                    raise RelayInvalid("invalid_simulator_bridge_payload_size")
                if path.endswith("/request"):
                    payload = self._payload(
                        {"episode_id"}, frozenset({"owner", "source_revision"}),
                    )
                    result = relay.enqueue(
                        payload["episode_id"],
                        owner=payload.get("owner"),
                        source_revision=payload.get("source_revision"),
                        prepare_facts=self._prepare_simulator_facts,
                        request_origin=self.headers.get("Origin", ""),
                        fetch_site=self.headers.get("Sec-Fetch-Site", ""),
                    )
                elif path.endswith("/status"):
                    payload = self._payload({"request_id"})
                    result = relay.status(
                        payload["request_id"],
                        request_origin=self.headers.get("Origin", ""),
                        fetch_site=self.headers.get("Sec-Fetch-Site", ""),
                    )
                elif path.endswith("/pair"):
                    # Legacy owner-authenticated flow; do not use in new UI.
                    payload = self._payload({"device_id"})
                    result = relay.pairing_credentials(
                        device_id=payload["device_id"],
                        request_origin=self.headers.get("Origin", ""),
                        fetch_site=self.headers.get("Sec-Fetch-Site", ""),
                    )
                elif path.endswith("/pair-code"):
                    # Owner-authenticated by the existing /api/ Nginx gate.
                    payload = self._payload({"device_id"})
                    result = relay.issue_pair_code(
                        device_id=payload["device_id"],
                        request_origin=self.headers.get("Origin", ""),
                        fetch_site=self.headers.get("Sec-Fetch-Site", ""),
                    )
                elif path.endswith("/pair-claim"):
                    # Only exact no-cookie Nginx route; code grants no PAPER
                    # reads or commands and expires in 90 seconds.
                    if (self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site")
                            or self.headers.get("X-BybitScanner-Local-Pair-Claim") != "v1"
                            or self.headers.get("Content-Type") != "application/json"):
                        raise RelayForbidden("untrusted_local_pair_claim")
                    payload = self._payload({"device_id", "code"})
                    result = relay.claim_pair_code(
                        device_id=payload["device_id"], code=payload["code"],
                        origin=self.headers.get("Origin", ""),
                        fetch_site=self.headers.get("Sec-Fetch-Site", ""),
                    )
                else:
                    payload = self._payload({"device_id", "request_id", "launched"})
                    result = relay.acknowledge(
                        device=payload["device_id"],
                        token=self.headers.get("X-BybitScanner-Simulator-Device-Token", ""),
                        request_id=payload["request_id"], launched=payload["launched"],
                    )
            except EpisodeFactsSourceChanged:
                self._json_response(409, {"ok": False, "error": "episode_facts_source_changed"})
                return
            except EpisodeFactsNotFound:
                self._json_response(404, {"ok": False, "error": "episode_not_in_scope"})
                return
            except RelayForbidden:
                self._json_response(403, {"ok": False, "error": "simulator_bridge_unauthorized"})
                return
            except RelayUnavailable as exc:
                self._json_response(503, {"ok": False, "error": str(exc)})
                return
            except (RelayInvalid, ValueError, TypeError, KeyError,
                    json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_simulator_bridge_request"})
                return
            self._json_response(200, {"ok": True, **result})
            return

        if path == "/api/workspace/owner-unscanned-signal":
            # Standalone, untrusted owner chart evidence in the existing
            # append-only proposal archive. No Scanner or Robot admission.
            from owner_signal_proposal import (
                MAX_REQUEST_BYTES, OwnerSignalProposalError,
                OwnerSignalProposalConflict, record_owner_chart_proposal,
            )
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_REQUEST_BYTES:
                    raise OwnerSignalProposalError("invalid_owner_chart_size")
                payload = self._payload({
                    "schema_version", "source_kind", "symbol", "timeframe",
                    "pattern", "bars", "proposed_boundaries", "idempotency_key",
                }, frozenset({"note", "direction", "formation_movement", "wedge_subtype"}))
                proposal = record_owner_chart_proposal(payload)
            except OwnerSignalProposalConflict as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except (OwnerSignalProposalError, ValueError, TypeError,
                    json.JSONDecodeError) as exc:
                self._json_response(400, {"ok": False, "error": str(exc)})
                return
            except Exception:
                LOGGER.exception("Owner unscanned signal archival failed")
                self._json_response(503, {"ok": False, "error": "owner_chart_unavailable"})
                return
            self._json_response(200, {"ok": True, "proposal": proposal})
            return

        if path == "/api/workspace/owner-signal-proposal":
            # Browser-authenticated owner proposal only; never Robot admission,
            # candidate persistence, PAPER mutation, or strategy authority.
            from owner_signal_proposal import (
                MAX_REQUEST_BYTES, OwnerSignalProposalError,
                OwnerSignalProposalConflict, record_owner_signal_proposal,
            )
            from signal_archive import load_frozen_signal_geometry
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_REQUEST_BYTES:
                    raise OwnerSignalProposalError("invalid_proposal_size")
                payload = self._payload({
                    "schema_version", "signal_id", "snapshot_revision",
                    "bars_sha256", "pattern", "proposed_boundaries",
                    "idempotency_key",
                }, frozenset({"note", "context_as_of_ms", "context_bars_sha256",
                              "context_from_ms", "context_prefix_sha256"}))
                source = payload.get("signal_id")
                import re
                if (not isinstance(source, str) or
                        not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", source)):
                    raise OwnerSignalProposalError("invalid_source_signal")
                snapshot = load_frozen_signal_geometry(source)
                if snapshot is None:
                    self._json_response(404, {"ok": False, "error": "source_geometry_not_found"})
                    return
                preceding = None
                if "context_from_ms" in payload or "context_prefix_sha256" in payload:
                    from geometry_feedback_store import bars_digest, source_revision
                    from retrospective_signal_bars import RetrospectiveBarsError, fetch_closed_prefix
                    if (payload["snapshot_revision"] != source_revision(snapshot)
                            or payload["bars_sha256"] != bars_digest(snapshot)):
                        raise OwnerSignalProposalConflict("source_snapshot_revision_conflict")
                    if ("context_from_ms" not in payload or "context_prefix_sha256" not in payload
                            or type(payload["context_from_ms"]) is not int
                            or not isinstance(payload["context_prefix_sha256"], str)
                            or not re.fullmatch(r"[a-f0-9]{64}", payload["context_prefix_sha256"])):
                        raise OwnerSignalProposalError("invalid_preceding_context")
                    try:
                        _, preceding = fetch_closed_prefix(
                            snapshot, from_ms=payload["context_from_ms"],
                        )
                    except RetrospectiveBarsError as exc:
                        raise OwnerSignalProposalError(str(exc)) from exc
                extension = None
                if "context_as_of_ms" in payload:
                    from retrospective_signal_bars import (
                        RetrospectiveBarsError, fetch_closed_extension,
                    )
                    try:
                        _, extension = fetch_closed_extension(
                            snapshot, as_of_ms=payload["context_as_of_ms"],
                        )
                    except RetrospectiveBarsError as exc:
                        raise OwnerSignalProposalError(str(exc)) from exc
                proposal = record_owner_signal_proposal(
                    payload, snapshot, review_bars=extension, preceding_bars=preceding,
                )
            except OwnerSignalProposalConflict as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except (OwnerSignalProposalError, ValueError, TypeError, json.JSONDecodeError) as exc:
                self._json_response(400, {"ok": False, "error": str(exc)})
                return
            except Exception:
                LOGGER.exception("Owner signal proposal validation failed")
                self._json_response(503, {"ok": False, "error": "owner_proposal_unavailable"})
                return
            self._json_response(200, {"ok": True, "proposal": proposal})
            return
        if path == "/api/workspace/geometry-feedback":
            # Isolated append-only owner annotations, never PAPER trading state.
            from geometry_feedback_store import (
                GeometryFeedbackConflict, GeometryFeedbackError, MAX_REQUEST_BYTES,
                record_review,
            )
            from signal_archive import load_frozen_signal_geometry
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_REQUEST_BYTES:
                    raise GeometryFeedbackError("invalid_review_size")
                payload = self._payload({
                    "schema_version", "signal_id", "snapshot_revision", "bars_sha256",
                    "label", "corrected_boundaries", "idempotency_key",
                }, frozenset({"note", "context_as_of_ms", "context_bars_sha256", "corrected_pattern"}))
                signal_id = payload.get("signal_id")
                import re
                if not isinstance(signal_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", signal_id):
                    raise GeometryFeedbackError("invalid_signal_id")
                snapshot = load_frozen_signal_geometry(signal_id)
                if snapshot is None:
                    self._json_response(404, {"ok": False, "error": "signal_geometry_not_found"})
                    return
                extension = None
                if "context_as_of_ms" in payload:
                    from retrospective_signal_bars import (
                        RetrospectiveBarsError, fetch_closed_extension,
                    )
                    try:
                        _, extension = fetch_closed_extension(
                            snapshot, as_of_ms=payload["context_as_of_ms"],
                        )
                    except RetrospectiveBarsError as exc:
                        raise GeometryFeedbackError(str(exc)) from exc
                review = record_review(payload, snapshot, review_bars=extension)
            except GeometryFeedbackConflict as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except (GeometryFeedbackError, ValueError, TypeError, json.JSONDecodeError) as exc:
                self._json_response(400, {"ok": False, "error": str(exc)})
                return
            except Exception:
                LOGGER.exception("Geometry feedback persistence failed")
                self._json_response(503, {"ok": False, "error": "geometry_feedback_unavailable"})
                return
            self._json_response(200, {"ok": True, "review": review})
            return
        if path in {OPERATOR_ARM_PATH, OPERATOR_REVOKE_PATH}:
            if not self._operator_authorized():
                self._json_response(403, {"ok": False, "error": "operator_unauthorized"})
                return
            try:
                if path == OPERATOR_ARM_PATH:
                    payload = self._payload(OPERATOR_ARM_FIELDS)
                    result = self.server.runtime.call(lambda runtime: runtime.arm_live_limit_acceptance(
                        acceptance_session_id=payload["acceptance_session_id"],
                        account_id=payload["account_id"], environment=payload["environment"],
                        symbol=payload["symbol"], capability=payload["capability"],
                        max_create_count=_operator_integer(payload["max_create_count"]),
                        aggregate_notional_ceiling=_decimal(payload["aggregate_notional_ceiling"]),
                        per_order_ceiling=_decimal(payload["per_order_ceiling"]),
                        expires_at_ms=_operator_integer(payload["expires_at_ms"]),
                        operator_authorization_reference=payload["operator_authorization_reference"],
                        authorized_build_sha=payload["authorized_build_sha"],
                        authorized_database_identity=payload["authorized_database_identity"],
                        authorized_session_generation=_operator_integer(
                            payload["authorized_session_generation"]
                        ),
                    ))
                else:
                    payload = self._payload(OPERATOR_REVOKE_FIELDS)
                    result = self.server.runtime.call(lambda runtime: runtime.revoke_live_limit_acceptance(
                        **payload
                    ))
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_operator_payload"})
                return
            except Exception:
                self._json_response(409, {"ok": False, "error": "operator_request_rejected"})
                return
            self._json_response(200, {"ok": True, "session": to_primitive(result)})
            return
        if path == "/api/accounts/mode-preferences":
            try:
                payload = self._payload(MODE_ACCOUNT_FIELDS)
                result = self.server.runtime.call(
                    lambda runtime: runtime.save_mode_account_preference(
                        payload["mode"], payload["account_id"]
                    )
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_mode_account_payload"})
                return
            except LookupError:
                self._json_response(404, {"ok": False, "error": "account_not_found"})
                return
            except RuntimeError as exc:
                error = str(exc)
                if error not in {
                    "autopilot_account_not_supported", "account_activation_not_ready",
                    "live_account_snapshot_unavailable",
                }:
                    error = "mode_account_preference_rejected"
                self._json_response(409, {"ok": False, "error": error})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "mode_account_preferences_unavailable"})
                return
            self._json_response(200, {"ok": True, **result})
            return

        account_activate_id = _account_route_id(urlparse(self.path).path, "activate")
        if account_activate_id is not None:
            try:
                payload = self._payload(ACCOUNT_ACTIVATE_FIELDS)
                result = self.server.runtime.call(
                    lambda runtime: runtime.activate_account(
                        account_activate_id,
                        payload["expected_active_account_id"],
                        payload["expected_session_generation"],
                    )
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_account_switch_payload"})
                return
            except LookupError:
                self._json_response(404, {"ok": False, "error": "account_not_found"})
                return
            except RuntimeError as exc:
                error = str(exc)
                if error not in {
                    "account_activation_not_ready", "live_account_snapshot_unavailable",
                    "stale_account_session",
                }:
                    error = "account_activation_failed"
                self._json_response(409, {"ok": False, "error": error})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "account_activation_failed"})
                return
            self._json_response(200, {"ok": True, **result})
            return

        if urlparse(self.path).path == "/api/live/market":
            try:
                payload = self._payload(LIVE_MARKET_FIELDS)
                volume = payload["volume"]
                if not isinstance(volume, dict) or set(volume) != VOLUME_FIELDS:
                    raise ValueError("invalid volume fields")
                request = LiveMarketCommandRequest(
                    ClientActionId(payload["client_action_id"]), payload["account_id"],
                    payload["session_generation"], payload["symbol"], OrderSide(payload["side"]),
                    VolumeRequest(VolumeUnit(volume["unit"]), _decimal(volume["amount"])),
                    _decimal(payload["sizing_reference_price"]), payload["slippage_type"],
                    _decimal(payload["slippage_value"]),
                )
                result = self.server.runtime.call(lambda runtime: runtime.live_market(request))
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, to_primitive(_validation_error()))
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "live_market_unavailable"})
                return
            status_code = 200 if result.status not in {CommandResultStatus.BLOCKED, CommandResultStatus.REJECTED} else 409
            self._json_response(status_code, {"ok": result.status not in {CommandResultStatus.BLOCKED}, **to_primitive(result)})
            return

        live_parity_paths = {
            "/api/live/limit", "/api/live/limit/amend", "/api/live/limit/cancel",
            "/api/live/stop", "/api/live/stop/amend", "/api/live/stop/delete",
            "/api/live/take", "/api/live/take/amend", "/api/live/take/delete",
            "/api/live/full-close",
        }
        if urlparse(self.path).path in live_parity_paths:
            try:
                fields = {
                    "/api/live/limit": LIVE_LIMIT_FIELDS,
                    "/api/live/limit/amend": LIVE_LIMIT_AMEND_FIELDS,
                    "/api/live/limit/cancel": LIVE_LIMIT_CANCEL_FIELDS,
                    "/api/live/stop": LIVE_PROTECTION_FIELDS,
                    "/api/live/stop/amend": LIVE_PROTECTION_FIELDS,
                    "/api/live/stop/delete": LIVE_PROTECTION_FIELDS,
                    "/api/live/take": LIVE_PROTECTION_FIELDS,
                    "/api/live/take/amend": LIVE_PROTECTION_FIELDS,
                    "/api/live/take/delete": LIVE_PROTECTION_FIELDS,
                    "/api/live/full-close": LIVE_FULL_CLOSE_FIELDS,
                }[urlparse(self.path).path]
                payload = self._payload(fields)
                account_id = payload["account_id"]
                session_generation = payload["session_generation"]
                path = urlparse(self.path).path
                if path == "/api/live/limit":
                    volume = payload["volume"]
                    if not isinstance(volume, dict) or set(volume) != VOLUME_FIELDS:
                        raise ValueError("invalid volume fields")
                    request = LimitCommandRequest(
                        ClientActionId(payload["client_action_id"]), payload["symbol"],
                        OrderSide(payload["side"]),
                        VolumeRequest(VolumeUnit(volume["unit"]), _decimal(volume["amount"])),
                        _decimal(payload["sizing_reference_price"]),
                        _decimal(payload["limit_price"]), TimeInForce(payload["time_in_force"]),
                    )
                    action = lambda api: api.limit(request)
                elif path == "/api/live/limit/amend":
                    request = AmendCommandRequest(
                        ClientActionId(payload["client_action_id"]), payload["symbol"],
                        order_id=payload["order_id"], changed_price=_decimal(payload["limit_price"]),
                    )
                    action = lambda api: api.amend(request)
                elif path == "/api/live/limit/cancel":
                    request = CancelCommandRequest(
                        ClientActionId(payload["client_action_id"]), payload["symbol"],
                        order_id=payload["order_id"],
                    )
                    action = lambda api: api.cancel(request)
                elif path.startswith("/api/live/stop") or path.startswith("/api/live/take"):
                    request = ProtectionCommandRequest(
                        ClientActionId(payload["client_action_id"]), payload["symbol"],
                        _optional_decimal(payload["take_profit"]),
                        _optional_decimal(payload["stop_loss"]),
                        payload["tp_trigger_by"], payload["sl_trigger_by"],
                    )
                    action = lambda api: api.protection(request)
                else:
                    request = FullCloseCommandRequest(
                        ClientActionId(payload["client_action_id"]), payload["symbol"],
                    )
                    action = lambda api: api.full_close(request)
                if path == "/api/live/limit":
                    result = self.server.runtime.call(
                        lambda runtime: runtime.live_limit_create(account_id, session_generation, request)
                    )
                elif path == "/api/live/limit/amend":
                    result = self.server.runtime.call(
                        lambda runtime: runtime.live_limit_amend(
                            account_id, session_generation, request,
                        )
                    )
                elif path == "/api/live/limit/cancel":
                    result = self.server.runtime.call(
                        lambda runtime: runtime.live_limit_cancel(
                            account_id, session_generation, request,
                        )
                    )
                else:
                    result = self.server.runtime.call(
                        lambda runtime: runtime.live_execute(
                            account_id, session_generation, payload["client_action_id"], action,
                        )
                    )
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, to_primitive(_validation_error()))
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "live_parity_unavailable"})
                return
            status_code = 200 if result.status not in {
                CommandResultStatus.BLOCKED, CommandResultStatus.REJECTED,
                CommandResultStatus.UNAVAILABLE, CommandResultStatus.VALIDATION_ERROR,
            } else 409
            self._json_response(status_code, {"ok": status_code == 200, **to_primitive(result)})
            return

        # Workspace-facing PAPER mutation gate, keyed to whichever account the
        # Workspace UI currently has selected. Deliberately excludes the two
        # /api/robot/* routes below: Robot safety authority (v1.6 Section 9,
        # CR-ROBOT-SAFETY-P0-001 P0.1) must never depend on Workspace account
        # selection. Direct Robot HTTP routes below re-check their own durable
        # Robot state legality inside the serialized owner call before invoking
        # any Robot mutation method.
        mutation_paths = {
            "/api/market", "/api/limit", "/api/limit/amend", "/api/limit/cancel",
            "/api/stop", "/api/stop/amend", "/api/stop/delete",
            "/api/take", "/api/take/amend", "/api/take/delete",
            "/api/full-close", "/api/close-all",
        }
        if urlparse(self.path).path in mutation_paths:
            try:
                self.server.runtime.call(lambda runtime: runtime.require_paper_mutations())
            except Exception:
                self._json_response(409, {"ok": False, "error": "live_mutations_disabled"})
                return

        account_refresh_id = _account_route_id(urlparse(self.path).path, "refresh")
        if account_refresh_id is not None:
            try:
                summary = self.server.runtime.call(
                    lambda runtime: runtime.refresh_live_account(account_refresh_id),
                    timeout=30.0,
                )
            except (LookupError, ValueError):
                self._json_response(404, {"ok": False, "error": "account_not_found"})
                return
            except LiveAccountReconciliationError:
                self._json_response(502, {"ok": False, "error": "live_account_reconciliation_failed"})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "live_account_reconciliation_unavailable"})
                return
            self._json_response(200, {"ok": True, "summary": summary})
            return

        if self.path == "/api/accounts":
            try:
                payload = self._payload(ACCOUNT_CREATE_FIELDS)
                result = self.server.runtime.call(lambda runtime: runtime.add_bybit_account(
                    payload["display_name"], payload["api_key"], payload["api_secret"],
                ))
            except AccountValidationError:
                self._json_response(422, {"ok": False, "error": "bybit_validation_failed"})
                return
            except CredentialStoreError:
                self._json_response(503, {"ok": False, "error": "credential_storage_failed"})
                return
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_account_payload"})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "account_provisioning_unavailable"})
                return
            self._json_response(201 if result["created"] else 200, {"ok": True, **result})
            return

        if self.path == "/api/workspace/symbol":
            try:
                payload = self._payload(WORKSPACE_SYMBOL_FIELDS)
                market = self.server.market_data.switch(payload["symbol"])
            except WorkspaceSemanticError as exc:
                self._workspace_error_response(exc)
                return
            self._json_response(200, {
                "ok": True,
                "symbol": market.symbol,
                "generation": market.generation,
            })
            return

        if self.path == "/api/close-all":
            try:
                payload = self._payload(CLOSE_ALL_FIELDS)
                request = CloseAllCommandRequest(ClientActionId(payload["client_action_id"]))
                evidence = self._manual_close_all_evidence()
                result = self.server.runtime.call(
                    lambda runtime: runtime.coordinated_paper_close_all(request, **evidence)
                )
            except PaperCloseAllRejected as exc:
                # A specific safety refusal is not a validation error or a
                # successful flatten. Operator sees the exact blocking gate.
                self._json_response(409, {"ok": False, "error": exc.reason})
                return
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                self._json_response(400, to_primitive(_validation_error()))
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "paper_close_all_unavailable"})
                return
            # HTTP 200 must prove account FLAT, not just that a Market command
            # was accepted. Keep the same result and position DTO on failures.
            success = (
                not result.positions
                and all(item.status is CommandResultStatus.COMPLETED for item in result.results)
            )
            self._json_response(
                200 if success else 409,
                {"ok": success, **to_primitive(result)},
            )
            return

        if self.path == "/api/robot/stop":
            # Reuse the canonical stop_robot() command from Telegram/VPS Manager
            # rather than introducing another durable transition. Execute on
            # this HTTP handler thread, NEVER through runtime.call: the command
            # synchronously POSTs back to this ThreadingHTTPServer so its
            # pending-entry reconciliation can run on the PAPER owner thread.
            try:
                self._payload(set())
                database_path = self.server.runtime.call(
                    lambda runtime: runtime.store.normalized_path
                )
                if not isinstance(database_path, str) or not database_path:
                    raise RuntimeError("canonical_paper_database_unavailable")
                backend_url = f"http://127.0.0.1:{self.server.server_address[1]}"

                def post_pending_reconcile(url, payload):
                    response = requests.post(url, json=payload, timeout=15)
                    body = response.json()
                    if response.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
                        raise RobotControlRejected("synchronize_pending_entries_rejected")
                    return body

                stop_robot(
                    database_path=database_path,
                    backend_url=backend_url,
                    http_post=post_pending_reconcile,
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_robot_stop"})
                return
            except RobotControlRejected as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                LOGGER.exception("Canonical Robot stop unavailable")
                self._json_response(503, {"ok": False, "error": "robot_stop_unavailable"})
                return
            try:
                state = self.server.runtime.call(lambda runtime: runtime.robot_runtime_state())
            except Exception:
                self._json_response(503, {"ok": False, "error": "robot_stop_postcondition_unknown"})
                return
            if state is None or (state.mode, state.recovery_status) != ("ROBOT_STOPPED", "ROBOT_STOPPED"):
                self._json_response(409, {"ok": False, "error": "robot_stop_not_converged"})
                return
            self._json_response(200, {"ok": True, "robot": "ROBOT_STOPPED"})
            return

        if self.path == "/api/robot/close-all-now":
            try:
                payload = self._payload(CLOSE_ALL_FIELDS)
                request = CloseAllCommandRequest(ClientActionId(payload["client_action_id"]))
                result = self.server.runtime.call(
                    lambda runtime: _execute_robot_route(
                        runtime,
                        "close_all_now",
                        lambda: runtime.robot_close_all(request),
                    )
                )
            except RobotRouteLegalityError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {"ok": True, **to_primitive(result)})
            return

        if self.path == "/api/robot/synchronize-pending-entries":
            try:
                self._payload(ROBOT_SYNCHRONIZE_PENDING_ENTRIES_FIELDS)
                self._warm_robot_closed_candles()
                result = self.server.runtime.call(
                    lambda runtime: _execute_robot_route(
                        runtime,
                        "synchronize_pending_entries",
                        runtime.robot_synchronize_pending_entries,
                    )
                )
            except RobotRouteLegalityError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {"ok": True, **to_primitive(result)})
            return

        if self.path == "/api/robot/reconcile":
            try:
                self._payload(ROBOT_RECONCILE_FIELDS)
                self._warm_robot_closed_candles()
                result = self.server.runtime.call(
                    lambda runtime: _execute_robot_route(
                        runtime, "reconcile_robot", runtime.robot_reconcile,
                    )
                )
            except RobotRouteLegalityError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "robot_reconcile_unavailable"})
                return
            payload = to_primitive(result)
            if not result.success:
                self._json_response(409, {"ok": False, **payload})
                return
            self._json_response(200, {"ok": True, **payload})
            return

        if self.path == "/api/runtime/retire-entry-coverage":
            try:
                claimed = self._payload(RUNTIME_SHUTDOWN_FIELDS)["database_identity"]
                if not isinstance(claimed, str) or not claimed:
                    raise ValueError("database_identity must be a non-empty string")
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_runtime_shutdown"})
                return
            try:
                protection = self.server.robot_protection_coverage.retire_shutdown_entry_arms(claimed)
            except RobotRouteLegalityError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "entry_coverage_retirement_unavailable"})
                return
            self._json_response(200, {"ok": True, "protection": protection})
            return

        if self.path == "/api/runtime/shutdown":
            try:
                claimed = self._payload(RUNTIME_SHUTDOWN_FIELDS)["database_identity"]
                if not isinstance(claimed, str) or not claimed:
                    raise ValueError("database_identity must be a non-empty string")
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_runtime_shutdown"})
                return
            coverage = getattr(self.server, "robot_protection_coverage", None)
            # call() may time out while its queued callback is still alive.
            # Serialize cancellation with the *last*, irreversible owner seal.
            # The waiter cancels before releasing the monitor/subscription guard.
            commit_lock = threading.Lock()
            cancelled = False
            sealed = False

            def _shutdown_evidence(runtime):
                nonlocal sealed
                # All owner operations before this callback are drained first.
                # With the monitor tick + subscription guard held externally,
                # inspect durable and current protection evidence together.
                identity = runtime.live_limit_acceptance_diagnostics()["database_identity"]
                if not isinstance(identity, str) or not hmac.compare_digest(identity, claimed):
                    return "database_identity_mismatch"
                robot = runtime.robot_runtime_state()
                scanner = runtime.scanner_status().mode
                # Durable STOPPED is published before Scanner child teardown.
                # The canonical backend has a non-blocking worker proof; legacy
                # test/pre-upgrade runtimes lacking it keep their prior behavior.
                worker_probe = getattr(runtime, "scanner_worker_quiescent", None)
                worker_settled = (
                    worker_probe() if callable(worker_probe)
                    else worker_probe if worker_probe is not None else True
                )
                durable_blocker = runtime.paper_shutdown_blocker()
                protection = coverage.health()
                # Preserve the existing durable refusal code; do not hide it
                # behind the generic runtime-still-required response.
                if isinstance(durable_blocker, str) and durable_blocker:
                    return "runtime_still_required:" + durable_blocker
                if (
                    durable_blocker is not None
                    or worker_settled is not True
                    or robot is None
                    or (robot.mode, robot.recovery_status) != ("ROBOT_STOPPED", "ROBOT_STOPPED")
                    or scanner != "SCANNER_STOPPED"
                    or not isinstance(protection, Mapping)
                    or protection.get("healthy") is not True
                    # Absence or malformed evidence is not empty coverage.
                    # The owner coverage manager returns tuples, while the
                    # JSON projection uses lists. Both exact empty shapes are
                    # valid; unknown or malformed evidence remains blocked.
                    or protection.get("covered_symbols") not in ((), [])
                    or protection.get("armed_symbols") not in ((), [])
                    or protection.get("coverage_roles") != {}
                    or protection.get("unhealthy_symbols") != {}
                ):
                    return "runtime_still_required"
                # Atomic with owner-call admission. Reject every later owner
                # request (even one already queued behind this proof) before
                # responding success and scheduling serve_forever() exit.
                with commit_lock:
                    if cancelled:
                        return "runtime_shutdown_cancelled"
                    self.server.runtime.seal_shutdown()
                    sealed = True
                return None

            try:
                if coverage is None:
                    raise RuntimeError("protection coverage is unavailable")
                with coverage.shutdown_idle_guard():
                    try:
                        blocked = self.server.runtime.call(_shutdown_evidence)
                    finally:
                        with commit_lock:
                            cancelled = True
            except Exception:
                if not sealed:
                    self._json_response(503, {"ok": False, "error": "runtime_shutdown_unavailable"})
                    return
                # A seal that won the race must always proceed to server exit,
                # even if the waiter timed out or guard teardown raised.
                blocked = None
            if blocked is not None:
                self._json_response(409, {"ok": False, "error": blocked})
                return
            try:
                self._json_response(200, {"ok": True, "shutdown": "scheduled"})
            finally:
                # The seal is irreversible for this process; even if the
                # socket reply fails, continue shutdown rather than leaving
                # a sealed backend running indefinitely.
                threading.Thread(
                    target=self.server.shutdown, name="paper-runtime-shutdown", daemon=True,
                ).start()
            return

        if self.path == "/api/robot/autopilot":
            # A8: OFF/SHADOW are open to the local owner UI. PAPER_AUTO needs the
            # dedicated owner token (403) and an explicit boolean confirmation
            # (400 malformed, 409 absent/false). Nothing here enables it by itself.
            try:
                payload = self._payload(AUTOPILOT_MODE_FIELDS, AUTOPILOT_MODE_OPTIONAL_FIELDS)
                mode = payload["mode"]
                confirm = payload.get("confirm_paper_auto", False)
                if not isinstance(mode, str):
                    raise ValueError("mode must be a string")
            except (ValueError, TypeError, json.JSONDecodeError):
                # Without a parsable request the target mode is unknown.
                self._json_response(400, {"ok": False, "error": "invalid_autopilot_mode"})
                return
            paper_auto = mode.strip().upper() == "PAPER_AUTO"
            # Authorization comes first so an unauthorized caller learns nothing
            # about confirmation handling.
            if paper_auto and not self._autopilot_owner_authorized():
                self._json_response(403, {"ok": False, "error": "autopilot_owner_required"})
                return
            if not isinstance(confirm, bool):
                self._json_response(400, {"ok": False, "error": "invalid_autopilot_confirmation"})
                return
            if paper_auto:
                if confirm is not True:
                    self._json_response(
                        409, {"ok": False, "error": "paper_auto_confirmation_required"})
                    return
            try:
                state = self.server.runtime.call(
                    lambda runtime: runtime.set_autopilot_mode(
                        mode, confirm_paper_auto=confirm))
            except ValueError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "autopilot_unavailable"})
                return
            self._json_response(200, {"ok": True, **to_primitive(state)})
            return

        if self.path == "/api/runtime/intent":
            try:
                raw_intent = self._payload(RUNTIME_INTENT_FIELDS)["intent"]
                if not isinstance(raw_intent, str):
                    raise ValueError("intent must be a string")
                intent = RuntimeIntent(raw_intent)
            except (ValueError, TypeError, json.JSONDecodeError):
                self._json_response(400, {"ok": False, "error": "invalid_runtime_intent"})
                return
            lock = getattr(self.server, "runtime_intent_lock", None)
            coverage = getattr(self.server, "robot_protection_coverage", None)
            if lock is None or coverage is None:
                self._json_response(503, {"ok": False, "error": "runtime_intent_unavailable"})
                return
            try:
                ports = BackendRuntimeIntentPorts(
                    self.server.runtime, coverage,
                    operator_token=getattr(self.server, "operator_token", ""),
                )
                with lock:
                    result = RuntimeIntentReconciler(ports).reconcile(intent)
            except Exception:
                LOGGER.exception("runtime intent reconciliation failed")
                self._json_response(503, {"ok": False, "error": "runtime_intent_unavailable"})
                return
            self._json_response(200 if result.ok else 409, {
                "ok": result.ok,
                "intent": result.intent.value,
                "changed": list(result.changed),
                "final": dict(result.final),
                "blocked_by": list(result.blocked_by),
            })
            return

        if self.path in {
            "/api/scanner/start", "/api/scanner/pause",
            "/api/scanner/resume", "/api/scanner/stop",
        }:
            command = {
                "/api/scanner/start": lambda runtime: runtime.start_scanner(),
                "/api/scanner/pause": lambda runtime: runtime.pause_scanner(),
                "/api/scanner/resume": lambda runtime: runtime.resume_scanner(),
                "/api/scanner/stop": lambda runtime: runtime.stop_scanner(),
            }[self.path]
            try:
                result = self.server.runtime.call(command)
            except ScannerControlRuntimeError as exc:
                self._json_response(409, {"ok": False, "error": str(exc)})
                return
            except Exception:
                self._json_response(503, {"ok": False, "error": "scanner_control_unavailable"})
                return
            self._json_response(200, {"ok": True, **to_primitive(result)})
            return

        if self.path == "/api/limit/amend":
            try:
                payload = self._payload(LIMIT_AMEND_FIELDS)
                request = PaperLimitAmendRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"],
                    payload["order_id"], _decimal(payload["limit_price"]),
                )
                result, state = self.server.runtime.call(
                    lambda runtime: (
                        runtime.amend_limit(request),
                        runtime.paper_state(request.symbol),
                    )
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path == "/api/limit":
            try:
                payload = self._payload(LIMIT_FIELDS)
                volume = payload["volume"]
                if not isinstance(volume, dict) or set(volume) != VOLUME_FIELDS:
                    raise ValueError("invalid volume fields")
                request = LimitCommandRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"],
                    OrderSide(payload["side"]),
                    VolumeRequest(VolumeUnit(volume["unit"]), _decimal(volume["amount"])),
                    _decimal(payload["sizing_reference_price"]),
                    _decimal(payload["limit_price"]), TimeInForce(payload["time_in_force"]),
                )
                result, state = self.server.runtime.call(
                    lambda runtime: (
                        runtime.create_limit(request),
                        runtime.paper_state(request.symbol),
                    )
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path == "/api/limit/cancel":
            try:
                payload = self._payload(LIMIT_CANCEL_FIELDS)
                request = PaperLimitCancelRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"],
                    payload["order_id"],
                )
                result, state = self.server.runtime.call(
                    lambda runtime: (
                        runtime.cancel_limit(request),
                        runtime.paper_state(request.symbol),
                    )
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path == "/api/full-close":
            try:
                payload = self._payload(FULL_CLOSE_FIELDS)
                request = FullCloseCommandRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"]
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            evidence = self._manual_evidence(request.symbol)
            result, state = self.server.runtime.call(
                lambda runtime: (
                    runtime.full_close(request, **evidence),
                    runtime.paper_state(request.symbol),
                )
            )
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path in {"/api/stop", "/api/stop/amend", "/api/take", "/api/take/amend"}:
            try:
                payload = self._payload(STOP_MUTATION_FIELDS)
                request = PaperStopMutationRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"],
                    _decimal(payload["trigger_price"]),
                )
                operation = {
                    "/api/stop": PaperRuntime.create_stop,
                    "/api/stop/amend": PaperRuntime.amend_stop,
                    "/api/take": PaperRuntime.create_take,
                    "/api/take/amend": PaperRuntime.amend_take,
                }[self.path]
                result, state = self.server.runtime.call(
                    lambda runtime: (
                        operation(runtime, request),
                        runtime.paper_state(request.symbol),
                    )
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path in {"/api/stop/delete", "/api/take/delete"}:
            try:
                payload = self._payload(STOP_DELETE_FIELDS)
                request = PaperStopDeleteRequest(
                    ClientActionId(payload["client_action_id"]), payload["symbol"],
                )
                result, state = self.server.runtime.call(
                    lambda runtime: (
                        (runtime.delete_stop(request)
                         if self.path == "/api/stop/delete"
                         else runtime.delete_take(request)),
                        runtime.paper_state(request.symbol),
                    )
                )
            except Exception:
                self._json_response(400, to_primitive(_validation_error()))
                return
            self._json_response(200, {
                **to_primitive(result),
                "paper_state": {"ok": True, **state},
            })
            return

        if self.path != "/api/market":
            self._json_response(404, {"ok": False, "error": "not_found"})
            return

        try:
            request = self._market_request()
        except Exception:
            self._json_response(400, to_primitive(_validation_error()))
            return

        evidence = self._manual_evidence(request.symbol)
        result, state = self.server.runtime.call(
            lambda runtime: (
                runtime.market(request, **evidence),
                runtime.paper_state(request.symbol),
            )
        )
        self._json_response(200, {
            **to_primitive(result),
            "paper_state": {"ok": True, **state},
        })

    def _market_request(self) -> MarketCommandRequest:
        payload = self._payload(MARKET_FIELDS)
        volume = payload["volume"]
        if not isinstance(volume, dict) or set(volume) != VOLUME_FIELDS:
            raise ValueError("invalid volume fields")
        return MarketCommandRequest(
            ClientActionId(payload["client_action_id"]),
            payload["symbol"],
            OrderSide(payload["side"]),
            VolumeRequest(VolumeUnit(volume["unit"]), _decimal(volume["amount"])),
            _decimal(payload["sizing_reference_price"]),
            payload["slippage_type"],
            _decimal(payload["slippage_value"]),
        )

    def _payload(self, fields: set[str], optional: frozenset[str] = frozenset()) -> dict:
        content_length = int(self.headers.get("Content-Length", ""))
        if content_length <= 0:
            raise ValueError("request body is required")
        payload = json.loads(
            self.rfile.read(content_length).decode("utf-8"),
            parse_float=Decimal,
        )
        if not isinstance(payload, dict) or set(payload) - optional != fields:
            raise ValueError("invalid request fields")
        return payload

    def _operator_authorized(self) -> bool:
        expected = getattr(self.server, "operator_token", "")
        supplied = self.headers.get("X-BybitScanner-Operator-Token", "")
        return bool(len(expected) >= 32 and supplied and hmac.compare_digest(expected, supplied))

    def _autopilot_owner_authorized(self) -> bool:
        """A8: PAPER_AUTO needs the dedicated owner secret (>= 32 chars), constant-time."""
        expected = getattr(self.server, "autopilot_owner_token", "")
        supplied = self.headers.get(AUTOPILOT_OWNER_TOKEN_HEADER, "")
        return bool(len(expected) >= 32 and supplied and hmac.compare_digest(expected, supplied))

    def _json_response(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _workspace_error_response(self, error: WorkspaceSemanticError) -> None:
        status = (
            400 if isinstance(error, UnsupportedWorkspaceInstrument)
            else 409 if isinstance(error, InactiveWorkspace)
            else 404 if error.code == "unknown_stream"
            else 503
        )
        request_id = self.headers.get("X-Request-ID", "").strip() or uuid4().hex
        self._json_response(status, {
            "ok": False,
            "error": error.code,
            "workspace_error": error.envelope(request_id=request_id),
        })

    def log_message(self, format: str, *args) -> None:
        return


def wedge_remainder_catapult_paper_enabled(environ=None) -> bool:
    """Independent default-off PAPER opt-in; existing flow gates stay required."""
    from terminal.market_data.pattern_flow_observer import impulse_early_paper_enabled

    values = os.environ if environ is None else environ
    return (values.get("BYBITSCANNER_ROBOT_WEDGE_REMAINDER_CATAPULT_PAPER_AUTO") == "1"
            and impulse_early_paper_enabled(values))


def create_configured_paper_runtime(
    database_path: Path, *, book_provider, instrument_snapshot, instrument_provider,
    credential_store_factory=create_credential_store,
    account_validator_factory=BybitAccountValidator,
    live_account_store_factory=LiveAccountProjectionStore,
    active_account_preference_store_factory=ActiveAccountPreferenceStore,
    mode_account_preference_store_factory=ModeAccountPreferenceStore,
    live_adapter_factory=None,
    live_mutation_adapter_factory=BybitV5MutationAdapter,
    live_market_mutations_enabled: bool = False,
    live_mainnet_authorized: bool = False,
    live_acceptance_notional_ceiling: Decimal = Decimal("0"),
    live_acceptance_single_flight: bool = False,
    live_parity_mutations_enabled: bool = False,
    live_limit_mutations_enabled: bool = False,
    live_limit_acceptance_notional_ceiling: Decimal = Decimal("0"),
    live_limit_build_sha: str = "",
    deployment_identity: str = "local",
    account_manager=None,
    robot_closed_candle_provider=None,
    robot_latest_geometry_index_provider=None,
    robot_tick_interval_s: float = DEFAULT_ROBOT_TICK_INTERVAL_S,
    wedge_be_auto_paper_enabled: bool = False,
    impulse_early_paper_enabled: bool = False,
    impulse_fade_paper_enabled: bool = False,
    wedge_remainder_catapult_paper_enabled: bool = False,
    box_impulse_paper_enabled: bool = False,
) -> PaperRuntime:
    return PaperRuntime(
        database_path,
        book_provider=book_provider,
        instrument_snapshot=instrument_snapshot,
        instrument_provider=instrument_provider,
        credential_store=credential_store_factory(credential_store_path(database_path)),
        account_validator=account_validator_factory(),
        live_account_store=live_account_store_factory(
            database_path.with_suffix(".live_accounts.sqlite3")
        ),
        active_account_preference_store=active_account_preference_store_factory(
            database_path.with_suffix(".active_account.json")
        ),
        mode_account_preference_store=mode_account_preference_store_factory(
            database_path.with_suffix(".mode_account_preferences.json")
        ),
        live_adapter_factory=live_adapter_factory,
        live_mutation_adapter_factory=live_mutation_adapter_factory,
        live_market_mutations_enabled=live_market_mutations_enabled,
        live_mainnet_authorized=live_mainnet_authorized,
        live_acceptance_notional_ceiling=live_acceptance_notional_ceiling,
        live_acceptance_single_flight=live_acceptance_single_flight,
        live_parity_mutations_enabled=live_parity_mutations_enabled,
        live_limit_mutations_enabled=live_limit_mutations_enabled,
        live_limit_acceptance_notional_ceiling=live_limit_acceptance_notional_ceiling,
        live_limit_build_sha=live_limit_build_sha,
        deployment_identity=deployment_identity,
        account_manager=account_manager,
        robot_closed_candle_provider=robot_closed_candle_provider,
        robot_latest_geometry_index_provider=robot_latest_geometry_index_provider,
        robot_tick_interval_s=robot_tick_interval_s,
        wedge_be_auto_paper_enabled=wedge_be_auto_paper_enabled,
        impulse_early_paper_enabled=impulse_early_paper_enabled,
        impulse_fade_paper_enabled=impulse_fade_paper_enabled,
        wedge_remainder_catapult_paper_enabled=wedge_remainder_catapult_paper_enabled,
        box_impulse_paper_enabled=box_impulse_paper_enabled,
    )


CONSOLE_LOG_QUEUE_SIZE = 10_000


class _DropWhenFullQueueHandler(logging.handlers.QueueHandler):
    """Never blocks the logging thread: a full queue drops the record."""

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def _install_console_log_queue(level, fmt: str, *, stream=None,
                               queue_size: int = CONSOLE_LOG_QUEUE_SIZE) -> logging.handlers.QueueListener:
    """A3-R8: loggers (incl. the PAPER owner) only enqueue into a bounded queue; the
    QueueListener's daemon thread is the only console writer. A blocked console
    (2026-10-12: owner stuck in WriteConsoleW) then stalls only that thread."""
    log_queue: queue.Queue = queue.Queue(maxsize=queue_size)
    console = logging.StreamHandler(stream)
    console.setFormatter(logging.Formatter(fmt))
    root = logging.getLogger()
    root.handlers[:] = [_DropWhenFullQueueHandler(log_queue)]
    root.setLevel(level)
    listener = logging.handlers.QueueListener(log_queue, console)
    listener.start()
    return listener


class _QueuedConsoleText(io.TextIOBase):
    """Route print()/stderr text through the existing bounded console queue."""

    def __init__(self, logger_name: str, level: int) -> None:
        super().__init__()
        self._logger = logging.getLogger(logger_name)
        self._logger.setLevel(level)
        self._level = level
        self._pending = ""
        self._lock = threading.Lock()

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def write(self, text) -> int:
        text = str(text)
        with self._lock:
            *lines, self._pending = (self._pending + text).split("\n")
        for line in lines:
            self._emit(line)
        return len(text)

    def flush(self) -> None:
        with self._lock:
            line, self._pending = self._pending, ""
        self._emit(line)

    def _emit(self, line: str) -> None:
        line = line.rstrip("\r")
        if line:
            self._logger.log(self._level, line)


def _route_console_text_to_log_queue() -> None:
    """Keep the real stderr on the queue listener; enqueue later text writes."""
    sys.stdout = _QueuedConsoleText("console.stdout", logging.INFO)
    sys.stderr = _QueuedConsoleText("console.stderr", logging.WARNING)


def _paper_flow_hub(instruments, *, enabled: bool):
    # Eight passive slots validated on VPS public sources (2026-12-08).
    # Source capacity only; capture-only stays at one.
    return MarketDataHub(
        instruments, create_symbol_context,
        connection_factory=create_bybit_websocket_connection,
        flow_only_capacity=8 if enabled else 1,
    )


def _paper_flow_observer(hub, database_path, *, enabled: bool,
                         wedge_capture: bool, box_capture: bool):
    from terminal.market_data.pattern_flow_observer import PatternFlowObserver
    if not (enabled or wedge_capture or box_capture):
        return None
    observer = PatternFlowObserver(
        hub, create_bybit_rest_session(), database_path,
        wedge_capture_path=(database_path.with_suffix(".wedge-pre-breakout.json")
                            if wedge_capture else None),
        box_capture_path=(database_path.with_suffix(".box-l2-passive.json")
                          if box_capture else None),
        # Bounded passive refusal witness, not a new trading/legacy capture gate.
        # An explicit owner OFF is retained on ordinary releases.
        native_refusal_capture_path=(database_path.with_suffix(".native-refusal.json")
            if enabled and os.environ.get("BYBITSCANNER_NATIVE_REFUSAL_CAPTURE_PAPER", "1") == "1"
            else None),
        capture_only=not enabled,
    )
    if enabled:
        from terminal.application.robot_portfolio import read_native_monitor_selection
        last_selection = None
        def publish_prepared(snapshot):
            with observer._prepared_native_lock:
                previous = getattr(observer, "_prepared_native_portfolio", None)
                if observer._prepared_native_closed:
                    if snapshot is not None:
                        snapshot.close()
                    return
                observer._prepared_native_portfolio = snapshot
            if previous is not None:
                previous.close()
        observer._prepared_native_lock = threading.RLock()
        observer._prepared_native_closed = False
        close_observer = observer.close
        def close_with_prepared():
            try:
                close_observer()
            finally:
                with observer._prepared_native_lock:
                    observer._prepared_native_closed = True
                    previous = getattr(observer, "_prepared_native_portfolio", None)
                    observer._prepared_native_portfolio = None
                if previous is not None:
                    previous.close()
        observer.close = close_with_prepared
        def select_native(candidates):
            nonlocal last_selection
            records = tuple(candidates)
            with observer._prepared_native_lock:
                snapshot = getattr(observer, "_prepared_native_portfolio", None)
                cached = last_selection
                if (not observer._prepared_native_closed and snapshot is not None
                        and cached is not None and cached[0] == records
                        and cached[1] is snapshot):
                    with snapshot.lock:
                        try:
                            if (snapshot.connection is not None
                                    and not snapshot.connection.in_transaction
                                    and snapshot.connection.execute(
                                        "PRAGMA data_version").fetchone()[0] == snapshot.version):
                                return cached[2]
                        except Exception:
                            pass  # Re-read off-owner; Admission remains fail-closed.
            # The existing reader publishes one exact version witness for
            # selection and subsequent atomic Admission.
            selected = read_native_monitor_selection(
                database_path, records, on_prepared=publish_prepared)
            with observer._prepared_native_lock:
                snapshot = getattr(observer, "_prepared_native_portfolio", None)
                last_selection = (records, snapshot, selected) if snapshot is not None else None
            return selected
        observer.bind_native_monitor_selection(select_native)
    return observer


def main() -> None:
    _install_console_log_queue(
        os.environ.get("BYBITSCANNER_LOG_LEVEL", "INFO").upper(),
        "%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    _route_console_text_to_log_queue()
    database_path = Path(os.environ.get("BYBITSCANNER_PAPER_DB", "paper_runtime.sqlite3"))
    port = int(os.environ.get("BYBITSCANNER_PAPER_PORT", str(PORT)))

    # Port ownership is the process-level backend singleton barrier. Acquire it
    # before any network, persistence, runtime, or recovery side effect.
    server = ThreadingHTTPServer((HOST, port), PaperHttpHandler)
    try:
        # Logging evidence begins only AFTER the port-ownership barrier.
        # File rotation/pruning happens on a dedicated daemon, never the owner.
        start_incident_telemetry()
        validate_bybit_proxy(configure_bybit_proxy_environment())
        rest_session = create_bybit_rest_session()
        instruments = InstrumentRegistry(rest_session)
        instruments.refresh()
        instrument_snapshot = instruments.get("ONGUSDT")
        from terminal.market_data.pattern_flow_observer import (
            pattern_flow_enabled, impulse_early_paper_enabled,
        )
        robot_pattern_flow_enabled = pattern_flow_enabled()
        hub = _paper_flow_hub(instruments, enabled=robot_pattern_flow_enabled)
        initial_market = hub.subscribe("ONGUSDT")
        hub.start()
        book_provider = LiveOrderBookProvider(
            initial_market.public_orderbook,
            rest_session=rest_session,
            hub=hub,
        )
        # Independent opt-ins: passive source alone does NOT enable new entries.
        runtime = SerializedPaperRuntime(lambda: create_configured_paper_runtime(
            database_path,
            book_provider=book_provider,
            instrument_snapshot=instrument_snapshot,
            instrument_provider=lambda symbol: instruments.get(symbol),
            live_market_mutations_enabled=os.environ.get("LIVE_MARKET_MUTATIONS_ENABLED", "").lower() == "true",
            live_mainnet_authorized=os.environ.get("LIVE_MAINNET_AUTHORIZED", "").lower() == "true",
            live_acceptance_notional_ceiling=Decimal(os.environ.get("LIVE_MARKET_ACCEPTANCE_NOTIONAL_CEILING", "0")),
            live_acceptance_single_flight=os.environ.get("LIVE_MARKET_ACCEPTANCE_SINGLE_FLIGHT", "").lower() == "true",
            live_parity_mutations_enabled=os.environ.get("LIVE_PARITY_MUTATIONS_ENABLED", "").lower() == "true",
            live_limit_mutations_enabled=os.environ.get("LIVE_LIMIT_MUTATIONS_ENABLED", "").lower() == "true",
            live_limit_acceptance_notional_ceiling=Decimal(
                os.environ.get("LIVE_LIMIT_ACCEPTANCE_NOTIONAL_CEILING", "0")
            ),
            live_limit_build_sha=os.environ.get("BYBITSCANNER_BUILD_SHA", ""),
            deployment_identity=os.environ.get("BYBITSCANNER_DEPLOYMENT_IDENTITY", "local"),
            # Wedge fee-aware BE is part of normal PAPER Robot position management.
            # No separate owner env flag or VPS Manager activation action.
            # Actual trading still requires canonical protected PAPER admission/start.
            wedge_be_auto_paper_enabled=True,
            impulse_early_paper_enabled=impulse_early_paper_enabled(),
            # Dynamic fade belongs to the same explicitly opted-in Wedge release.
            impulse_fade_paper_enabled=impulse_early_paper_enabled(),
            wedge_remainder_catapult_paper_enabled=wedge_remainder_catapult_paper_enabled(),
            # Separate default-OFF PAPER activation. A missing source when
            # explicitly enabled blocks new standalone Box entries.
            box_impulse_paper_enabled=os.environ.get("BYBITSCANNER_BOX_IMPULSE_LIMIT_PAPER") == "1",
        ))
        initial_market.add_update_listener(
            WorkspaceMarketDataManager._WORKSPACE_LISTENER, runtime.enqueue_book_update,
        )
        market_data = WorkspaceMarketDataManager(
            instruments,
            book_provider,
            runtime,
            initial_market,
            hub=hub,
            initial_readiness_timeout=INITIAL_WORKSPACE_READINESS_TIMEOUT,
        )
        market_data.ensure_initial_ready()
        robot_protection_coverage = RobotProtectionCoverageManager(hub, runtime)
        robot_protection_coverage.start()
        # The monitor may only create a resting entry LIMIT after arming coverage,
        # so bind the arm and start coverage before the monitor starts ticking.
        runtime.call(lambda owned: owned.bind_robot_entry_coverage(
            robot_protection_coverage.arm_entry_coverage,
            robot_protection_coverage.release_entry_coverage,
            box_impulse_ready=robot_protection_coverage.box_impulse_coverage_ready,
        ))
        runtime.call(lambda owned: owned.bind_autopilot_protection_health(
            make_autopilot_protection_health(robot_protection_coverage, runtime),
        ))
        # An internal, read-only observer of EXISTING hub subscriptions only.
        # Zero extra WebSocket subscriptions, candidates or order authority.
        # It reads APPROVED candidate identities from SQLite mode=ro; REST
        # certification runs off the serialized PAPER owner. The Robot's
        # canonical pre-entry gates remain the sole trade authority.
        # DEFAULT OFF: even passive flow evidence can DEFER a real entry.
        # It must never alter PAPER decisions without an independent,
        # owner-approved activation. OFF creates no session/thread/DB reads.
        pattern_flow_observer = _paper_flow_observer(
            hub, database_path, enabled=robot_pattern_flow_enabled,
            wedge_capture=os.environ.get("BYBITSCANNER_WEDGE_CAPTURE_PAPER") == "1",
            box_capture=os.environ.get("BYBITSCANNER_BOX_PASSIVE_CAPTURE_PAPER") == "1",
        )
        if robot_pattern_flow_enabled:
            # The existing PAPER gate and canonical owner binding are unchanged.
            runtime.call(lambda owned: owned.bind_robot_pattern_flow_observer(
                pattern_flow_observer.get,
                box_impulse_source_current=pattern_flow_observer.box_impulse_source_current,
                box_impulse_observer=pattern_flow_observer,
            ))
        # One canonical Robot-start request also binds optional PRIVATE Box
        # inspection; no extra owner RPC, capture, subscription or public API.
        from terminal.market_data.private_box_host_evidence import PrivateBoxCapture
        # Owner-authorized (#1253) ONE private sample. Lifecycle is the existing
        # PAPER Robot monitor; no extra process, subscription or start command.
        # Source changes have no effect until separately authorized installation.
        from geometry.wedge_runtime_observer import WedgeRuntimeObserver
        runtime.start_robot_monitor(
            wedge_geometry_observer=WedgeRuntimeObserver(hub, database_path),
            private_box_research_snapshot=hub.private_protected_research_snapshot,
            private_box_capture=(PrivateBoxCapture(hub),
                                 database_path.with_suffix(".box-l2-private.json")),
        )
        if pattern_flow_observer is not None:
            pattern_flow_observer.start()

        server.operator_token = os.environ.get("BYBITSCANNER_OPERATOR_TOKEN", "").strip()
        server.autopilot_owner_token = os.environ.get(AUTOPILOT_OWNER_TOKEN_ENV, "").strip()
        from terminal.diary.simulator_launch_relay import (
            SimulatorLaunchRelay, RelayInvalid,
        )
        try:
            server.simulator_launch_relay = SimulatorLaunchRelay.from_environment()
        except RelayInvalid:
            # An invalid optional research relay must never prevent the
            # protected PAPER runtime from starting or force a STOP.
            LOGGER.warning("Optional simulator launch relay disabled: configuration invalid")
            server.simulator_launch_relay = None
        server.runtime = runtime
        server.market_data = market_data
        server.robot_protection_coverage = robot_protection_coverage
        server.native_entry_monitoring_observer = (
            pattern_flow_observer if robot_pattern_flow_enabled else None
        )
        server.runtime_intent_lock = threading.Lock()
        server.diary_source_db_path = database_path.resolve()
        server.diary_setup_store_path = decision_store_path(database_path)
        server.diary_factor_store_path = server.diary_setup_store_path

        try:
            print(f"PAPER HTTP runtime listening on http://{HOST}:{port}")
            print("Bybit public market data streams: active workspace symbol (initial ONGUSDT)")
            server.serve_forever()
        finally:
            if pattern_flow_observer is not None:
                pattern_flow_observer.close()
            robot_protection_coverage.close()
            market_data.close()
            runtime.close()
    finally:
        server.server_close()


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("decimal value is invalid")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("decimal value must be finite")
    return result


def _operator_integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("operator integer value is invalid")
    parsed = Decimal(value)
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise ValueError("operator integer value must be finite and integral")
    return int(parsed)


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _validation_error() -> CommandResult:
    return CommandResult(
        "",
        CommandResultStatus.VALIDATION_ERROR,
        "validation_error",
        "command request is invalid",
    )


if __name__ == "__main__":
    main()
