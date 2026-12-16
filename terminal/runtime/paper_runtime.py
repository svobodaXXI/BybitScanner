"""Composed local PAPER trading runtime for the development Workspace."""

from __future__ import annotations

import os
import queue
import threading
import time
from datetime import datetime, timezone
from terminal.protection_timing import protection_span
from types import SimpleNamespace

import hashlib
import hmac
import logging
from uuid import uuid4
from decimal import Decimal
from pathlib import Path
from typing import Callable, Mapping

from terminal.api.rest import TerminalCommandApi
import robot_protection
from robot_state_machine import TRIANGLE_PATTERNS
from robot_entry_limit import IMPULSE_ENTRY_LIMIT_MAX_AGE_MS
from terminal.application.command_identity import (
    CommandIdentityCandidate, robot_emergency_close_identity,
)
from terminal.application.robot_trade_ledger import (
    attest_wedge_partial, prove_robot_open_trade_ledger, prove_wedge_partial_remainder,
    wedge_expected_protection_prices, attest_wedge_sufficient_stop,
)
from terminal.api.models import (
    ClientActionId, CloseAllCommandRequest, CloseAllCommandResponse, CommandResult, CommandResultStatus,
    FullCloseCommandRequest, LimitCommandRequest, PaperLimitAmendRequest, PaperLimitCancelRequest,
    PaperLimitMutationResult, PaperLimitOrderProjection, PaperOpenPositionProjection,
    PaperOpenPositionsResponse, PaperStopDeleteRequest, PaperStopMutationRequest,
    PaperStopMutationResult, RobotReconcileResponse, RobotSynchronizePendingEntriesResponse,
    TimeInForce, to_primitive,
    LiveMarketCommandRequest,
)
from terminal.application.robot_autopilot import daily_loss_gate_enabled
from terminal.application.paper_daily_equity import MarkPrice
from terminal.application.robot_autopilot_shadow import (
    DEFERRED_HANDOVER, SOURCE_BOX_PLAN, SOURCE_SCANNER, ShadowChunk, ShadowDeferredObserver,
    PreparedArrivalStale, admit_arrived_auto_candidate, commit_shadow_chunk, observe_shadow_candidate,
    owner_autopilot_mode, prepare_arrival_portfolio, resolve_autopilot_evidence_target,
)
from terminal.application.wedge_source_terminal_producer import WedgeTerminalProducerWorker
from mirror_retest_robot import build_runtime_policy as build_mirror_robot_policy
from terminal.application.robot_breakout_monitor import (
    DEFAULT_TICK_INTERVAL_S, DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS,
    EmergencyClosePath, INACTIVE_LIMIT_STATUSES, RobotBreakoutMonitor,
    RobotBreakoutMonitorError, robot_entry_order_ids,
)
from terminal.application.live_market_execution import LiveMarketMutationCoordinator, LiveMarketMutationGates
from terminal.application.live_execution import LiveExecutionCoordinator, LiveParityMutationGates
from terminal.application.live_limit_acceptance import (
    LiveLimitAcceptanceAdmin, LiveLimitAcceptanceService, RuntimeProcessIdentity,
)
from terminal.api.projections import project_protection
from terminal.application.protection import normalize_paper_protection_trigger
from terminal.application.execution_engine import ExecutionEngine
from terminal.application.pretrade_guard import MutationGate, PreTradeGuard
from terminal.application.normalization import floor_to_step, normalize_limit_price
from terminal.application.pretrade_guard import NotionalIntent, OrderKind, PreTradeIntent
from terminal.application.pretrade_guard import WorkingVolumeIntent
from terminal.application.trading_application import TradingApplication
from terminal.application.trading_accounts import (
    AccountSessionToken,
    TradingAccount,
    TradingAccountEnvironment,
    TradingAccountManager,
    TradingAccountProvider,
    TradingAccountStatus,
    paper_account_manager,
)
from terminal.application.live_account_reconciliation import (
    LiveAccountReconciler,
    LiveAccountReconciliationError,
)
from terminal.application.robot_admission import active_robot_owner_candidate_ids
from terminal.application.mirror_liquidity_observer import first_fill_receipt, prefill_classification
from terminal.application.robot_manual_close_proof import (
    manual_close_intent_links, prove_robot_manual_close,
    attest_wedge_residual_for_protection, load_wedge_residual_close_prefix,
    build_catapult_intent, build_remainder_catapult_intent,
    load_proven_residual_market_fill, prove_robot_catapult_close, robot_owned_entry_fees,
)
from terminal.application.paper_close_all_report import (
    paper_close_all_market_link, unproven, verified_manual_close,
    verified_robot_close,
)
from terminal.application.ikigai_box_plan_persistence import persist_ikigai_box_plan
from terminal.application.box_protection_finalizer import finalize_box_protection_obligation
from terminal.application.ikigai_box_catchup import (
    build_box_manual_close_market_plan,
    durable_box_market_intent,
    restore_box_market_plan,
)
from terminal.paper.ikigai_box_plan import (
    IkigaiBoxPlanRejected, approved_first_grid, plan_ikigai_box,
)
from terminal.application.robot_control import resume_robot_in_store, start_robot_in_store
from terminal.application.robot_recovery import (
    PAUSED, READY, RECONCILING, RECONCILIATION_REQUIRED, ROBOT_RUNNING,
    RobotRecoveryCoordinator,
)
from robot_flat_closure import CandidateOwnership, prove_flat_closure
from terminal.application.robot_nonrobot_close_proof import prove_nonrobot_robot_close
from robot_failure_diagnostics import record_robot_incident
import pattern_freshness
from scanner_geometry_cursor import (
    default_scanner_geometry_cursor_provider, latest_scanner_closed_candle,
    load_scanner_catchup_closed_candles, project_latest_geometry_index,
)
from terminal.runtime.closed_candle_cache import (
    CachedClosedCandleProvider, PreparedCatchupEvidence,
)
from terminal.domain.models import (
    Category, CommandId, Execution, ExecutionDedupKey, ExecutionId, OrderId, OrderSide, PositionKey,
    PositionSide, Quantity, Symbol, TradingAccountId,
)
from terminal.exchange.events import InstrumentSnapshot
from terminal.exchange.bybit_account_validation import BybitAccountValidator
from terminal.exchange.bybit_v5_adapter import BybitCredentials, BybitV5ReadAdapter
from terminal.exchange.bybit_v5_mutation_adapter import BybitEnvironment, BybitV5MutationAdapter
from terminal.market_data.book_provider import MarketBookProvider
from terminal.market_data.models import BookHealth, NormalizedOrderBook
from terminal.paper.executor import PaperLimitExecutor, PaperMarketExecutor
from terminal.persistence.sqlite_store import (
    ExecutionApplyResult, PaperProtectionObligationRecord, RobotTradeRecord,
    ScannerRuntimeStateRecord, SQLiteStore,
)
from terminal.persistence.credential_store import CredentialStore, StoredBybitAccount
from terminal.persistence.live_account_store import LiveAccountProjectionStore
from terminal.persistence.mode_account_preference import ModeAccountPreferenceStore
from terminal.persistence.active_account_preference import (
    ActiveAccountPreferenceError, ActiveAccountPreferenceStore,
)
from terminal.runtime.paper_context import (
    PaperCommandContextProvider,
    working_volume_usdt,
)


LOGGER = logging.getLogger(__name__)

class PaperCloseAllRejected(RuntimeError):
    """Owner-confirmed account-wide PAPER flatten cannot prove safe execution."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


DIAGNOSTICS_QUEUE_LIMIT = 32


class _BestEffortDiagnosticsWriter:
    """Off-owner FIFO for small diagnostic file writes (MDC-DIAG-1).

    The owner only enqueues; one daemon thread performs the IO. A full queue or
    any failure drops the record and counts it: never raised, never waited on.
    """

    def __init__(self, limit: int = DIAGNOSTICS_QUEUE_LIMIT) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=limit)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.dropped = 0

    def submit(self, write: Callable[[], object]) -> bool:
        try:
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(
                        target=self._run, name="robot-diagnostics-writer", daemon=True)
                    self._thread.start()
            self._queue.put_nowait(write)
            return True
        except Exception:
            self.dropped += 1
            return False

    def _run(self) -> None:
        while True:
            write = self._queue.get()
            try:
                write()
            except Exception:
                self.dropped += 1


_DIAGNOSTICS_WRITER = _BestEffortDiagnosticsWriter()
# Research must never occupy continuity-fence diagnostic queue slots.
# Reuse the bounded writer; its worker starts lazily on the first receipt.
_MIRROR_LIQUIDITY_RESEARCH_WRITER = _BestEffortDiagnosticsWriter()


def _live_working_volume_projection(
    wallet_balance_usdt: Decimal, source_positions: tuple[dict[str, object], ...],
) -> tuple[Decimal | None, list[dict[str, object]]]:
    try:
        one_wv = working_volume_usdt(wallet_balance_usdt)
    except (ArithmeticError, ValueError):
        one_wv = None
    positions = []
    for source in source_positions:
        position = dict(source)
        engaged_notional = None
        engaged_wv = None
        try:
            size = Decimal(str(position["size"]))
            average_entry = Decimal(str(position["average_entry"]))
            if size.is_finite() and average_entry.is_finite() and average_entry > 0:
                engaged_notional = abs(size * average_entry)
                if one_wv is not None:
                    engaged_wv = engaged_notional / one_wv
        except (ArithmeticError, KeyError, TypeError, ValueError):
            pass
        position["engaged_notional_usdt"] = str(engaged_notional) if engaged_notional is not None else None
        position["engaged_wv"] = str(engaged_wv) if engaged_wv is not None else None
        positions.append(position)
    return one_wv, positions


def _robot_protection_crossing_leg(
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


class PaperOnlyAdapter:
    """Fail closed if any non-PAPER mutation path is reached."""

    def _blocked(self):
        raise RuntimeError("live exchange mutations are unavailable in PAPER runtime")

    def create_market_order(self, **kwargs):
        self._blocked()

    def create_limit_order(self, **kwargs):
        self._blocked()

    def amend_order(self, **kwargs):
        self._blocked()

    def cancel_order(self, **kwargs):
        self._blocked()

    def set_trading_stop(self, **kwargs):
        self._blocked()


class _LiveOperationScopeProbe:
    """Classify the already-separated HTTP parity command without executing it."""

    def protection(self, _request):
        return "protection"

    def full_close(self, _request):
        return "full_close"


class RobotPaperActionExecutor:
    """Robot v0.1 PAPER execution port (terminal.application.robot_breakout_monitor.ActionExecutor).

    Reuses PaperRuntime's existing guard/store/ExecutionEngine exactly as the
    UI-facing methods do, through the ``_robot_*`` helpers below, but never
    calls PaperRuntime.require_paper_mutations() -- Robot's authority to
    submit PAPER orders is the durable robot_runtime_state admission gate
    (terminal.application.robot_recovery.RobotRecoveryCoordinator), never
    whichever account the Workspace UI currently has selected.

    RobotBreakoutMonitor calls every method here from its OWN background
    thread ("robot-breakout-monitor"), never from the thread that
    constructed PaperRuntime/its SQLiteStore. Every call is therefore routed
    through PaperRuntime._dispatch_robot_command(), which forwards to the
    runtime's bound command dispatcher (SerializedPaperRuntime.call() in
    production) so the actual store/TradingApplication/ExecutionEngine work
    always runs on PaperRuntime's single owning writer thread -- exactly like
    every other externally triggered mutation already does.
    """

    def __init__(self, runtime: "PaperRuntime") -> None:
        self._runtime = runtime

    def box_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_box_impulse_entry(record, ready_epoch)

    def triangle_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_triangle_impulse_entry(record, ready_epoch)

    def wedge_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_wedge_impulse_entry(record, ready_epoch)

    def l_shape_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_l_shape_impulse_entry(record, ready_epoch)

    def mirror_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_mirror_impulse_entry(record, ready_epoch)

    def head_shoulders_impulse_entry(self, record, ready_epoch):
        return self._runtime._dispatch_head_shoulders_impulse_entry(record, ready_epoch)

    def create_limit(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_create_limit(request))

    def amend_limit(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_amend_limit(request))

    def cancel_limit(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_cancel_limit(request))

    def market(self, request):
        # Execution evidence is read here, on the monitor thread, and handed
        # to the owner as an immutable book.
        evidence = self._runtime._dispatch_robot_market_book(request.symbol)
        return self._runtime._dispatch_robot_command(
            lambda runtime: runtime._robot_market(request, evidence=evidence)
        )

    def create_stop(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_create_stop(request))

    def amend_stop(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_amend_stop(request))

    def create_take(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_create_take(request))

    def amend_take(self, request):
        return self._runtime._dispatch_robot_command(lambda runtime: runtime._robot_amend_take(request))

    def full_close(self, request):
        # A stable API ClientActionId does NOT deduplicate TradingApplication
        # Market commands. Bind the monitor's precommitted command identity.
        identity = robot_emergency_close_identity(
            request.client_action_id.value, request.symbol,
        )
        evidence = self._runtime._dispatch_robot_market_book(request.symbol)
        return self._runtime._dispatch_robot_command(
            lambda runtime: runtime._robot_full_close(
                request, evidence=evidence, identity=identity,
            )
        )

    def wedge_be_step(self, candidate_id: str, symbol: str, candle, *, fade_receipt=None):
        # Fresh public book acquisition is OFF the SQLite owner; never fall
        # back to a synchronous exchange request from its single writer.
        evidence = self._runtime._dispatch_robot_market_book(symbol)
        if evidence is None:
            # Recovery of an already dispatched full exit depends only on
            # durable command/fill/FLAT proof, not another market quote.
            return self._runtime._dispatch_robot_command(
                lambda runtime: runtime._robot_catapult_recovery_without_book(candidate_id, symbol)
            )
        return self._runtime._dispatch_robot_command(
            lambda runtime: runtime._robot_wedge_be_auto_step(
                candidate_id, symbol=symbol, candle=candle, book=evidence,
                fade_receipt=fade_receipt,
            )
        )


class _DirectRobotActionExecutor:
    """Same-thread ActionExecutor binding for RobotBreakoutMonitor, used only
    by PaperRuntime.robot_synchronize_pending_entries() (pause_robot()/
    stop_robot()'s synchronous bridge -- AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md
    v1.3 Section 7).

    Unlike RobotPaperActionExecutor above (used by RobotBreakoutMonitor's own
    background thread), this calls PaperRuntime's ``_robot_*`` methods
    directly, with no ``_dispatch_robot_command``/``SerializedPaperRuntime.call``
    hop. robot_synchronize_pending_entries() itself already runs ON the
    single owning writer ("paper-runtime-owner") thread -- dispatching again
    from there would enqueue onto the same single-consumer request queue this
    very call is already occupying and wait for a response only that same
    (currently busy) thread could ever produce: a guaranteed deadlock, not
    merely a race.
    """

    def __init__(self, runtime: "PaperRuntime") -> None:
        self._runtime = runtime

    def create_limit(self, request):
        return self._runtime._robot_create_limit(request)

    def amend_limit(self, request):
        return self._runtime._robot_amend_limit(request)

    def cancel_limit(self, request):
        return self._runtime._robot_cancel_limit(request)

    def market(self, request):
        return self._runtime._robot_market(request)

    def create_stop(self, request):
        return self._runtime._robot_create_stop(request)

    def amend_stop(self, request):
        return self._runtime._robot_amend_stop(request)

    def create_take(self, request):
        return self._runtime._robot_create_take(request)

    def amend_take(self, request):
        return self._runtime._robot_amend_take(request)

    def full_close(self, request):
        identity = robot_emergency_close_identity(
            request.client_action_id.value, request.symbol,
        )
        return self._runtime._robot_full_close(request, identity=identity)


SCANNER_STOPPED = "SCANNER_STOPPED"
SCANNER_RUNNING = "SCANNER_RUNNING"
SCANNER_PAUSED = "SCANNER_PAUSED"

DEFAULT_SCANNER_SCAN_INTERVAL_S = 5.0
DEFAULT_SCANNER_START_TIMEOUT_S = 15.0


def _run_scanner_scan_pass(
    *,
    box_plan_preparer=None,
    control_checkpoint=None,
    robot_candidate_observer=None,
    child_started=None,
    stop_requested=None,
) -> None:
    """Run one Scanner pass in its own child process (PROCESS-ISOLATION-1)."""
    from terminal.runtime.scanner_process import run_scan_pass_in_child_process

    run_scan_pass_in_child_process(
        box_plan_preparer=box_plan_preparer,
        control_checkpoint=control_checkpoint,
        robot_candidate_observer=robot_candidate_observer,
        child_started=child_started,
        stop_requested=stop_requested,
        require_progress=True,
    )


_SCANNER_VALID_TRANSITIONS = {
    "pause_scanner": ({SCANNER_RUNNING}, SCANNER_PAUSED),
    "resume_scanner": ({SCANNER_PAUSED}, SCANNER_RUNNING),
    "stop_scanner": ({SCANNER_RUNNING, SCANNER_PAUSED}, SCANNER_STOPPED),
}


class ScannerControlRuntimeError(RuntimeError):
    """Raised when a Scanner lifecycle command cannot be safely applied."""


class ScannerControlRuntime:
    """Authoritative Scanner lifecycle coordinator (CR-SCANNER-CONTROL-RUNTIME-001).

    Durable RUNNING is committed only after the spawned child confirms its PID.
    STOP is polled by the parent-side child supervisor, so it remains effective
    even while Scanner code is stuck before its next cooperative checkpoint.
    """

    def __init__(
        self,
        store_factory: Callable[[], SQLiteStore],
        trading_account_id: TradingAccountId,
        *,
        scan_pass: Callable[..., None],
        clock_ms: Callable[[], int],
        scan_interval_s: float = DEFAULT_SCANNER_SCAN_INTERVAL_S,
        start_timeout_s: float = DEFAULT_SCANNER_START_TIMEOUT_S,
    ) -> None:
        self._store_factory = store_factory
        self._local = threading.local()
        self._account_id = trading_account_id
        self._scan_pass = scan_pass
        self._clock_ms = clock_ms
        self._scan_interval_s = scan_interval_s
        self._start_timeout_s = start_timeout_s
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._start_requested = threading.Event()
        self._start_inflight = threading.Event()
        self._start_cancelled = threading.Event()
        self._start_confirmed = threading.Event()
        self._start_result_lock = threading.Lock()
        self._start_state = None
        self._start_error = None
        self._command_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="scanner-control-runtime", daemon=True,
        )
        self._started = False

    def _store(self) -> SQLiteStore:
        store = getattr(self._local, "store", None)
        if store is None:
            store = self._store_factory()
            self._local.store = store
        return store

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        state = self._store().initialize_scanner_runtime_state(
            self._account_id, updated_at_ms=self._now_ms(),
        )
        if state.mode in (SCANNER_RUNNING, SCANNER_PAUSED):
            self._store().update_scanner_runtime_state(
                self._account_id, mode=SCANNER_STOPPED, reason="restart_recovery",
                expected_version=state.version,
                updated_at_ms=max(self._now_ms(), state.updated_at_ms),
            )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._start_cancelled.set()
        self._publish_start_result(error="scanner_runtime_closed")
        self._wake.set()
        if self._started and self._thread is not threading.current_thread():
            self._thread.join(timeout=12)
        self._close_local_store()

    def _close_local_store(self) -> None:
        store = getattr(self._local, "store", None)
        if store is not None:
            store.close()
            self._local.store = None

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._wake.wait(self._scan_interval_s)
                self._wake.clear()
                if self._stop.is_set():
                    break
                if not self._start_requested.is_set():
                    continue
                # Publish in-flight ownership before consuming START:
                # no observer may see both flags clear in the handoff gap.
                self._start_inflight.set()
                self._start_requested.clear()
                failure_reason = None
                try:
                    # One owner START retains RUNNING across successful passes.
                    # A narrowly typed, pre-progress Bybit read timeout may
                    # consume one retry under the already confirmed owner START.
                    # Every other failed child still ends the session.
                    from terminal.runtime.scanner_process import ScannerReadTimeout

                    retry_available = True
                    while not self._stop.is_set():
                        current = self._store().get_scanner_runtime_state(
                            self._account_id
                        )
                        if current is None:
                            break
                        if not self._start_confirmed.is_set():
                            # First child alone is permitted from STOPPED:
                            # RUNNING is committed only after PID confirmation.
                            if current.mode != SCANNER_STOPPED:
                                raise ScannerControlRuntimeError("invalid_initial_scanner_mode")
                        else:
                            if current.mode == SCANNER_STOPPED:
                                break
                            if current.mode == SCANNER_PAUSED:
                                self._stop.wait(0.2)
                                continue
                            if current.mode != SCANNER_RUNNING:
                                raise ScannerControlRuntimeError("unknown_scanner_mode")
                        try:
                            self._scan_pass(
                                control_checkpoint=self._control_checkpoint,
                                child_started=self._child_started,
                                stop_requested=self._child_stop_requested,
                            )
                        except ScannerReadTimeout:
                            if (not retry_available or self._start_state is None
                                    or self._start_error is not None):
                                raise
                            retry_available = False
                            print("[SCANNER CONTROL RUNTIME] bounded Bybit read timeout retry",
                                  flush=True)
                            # Recheck durable STOP/PAUSE at the top of the loop.
                            if self._stop.wait(self._scan_interval_s):
                                break
                            continue
                        retry_available = True
                        # Respect the configured interval between *completed*
                        # passes without starting another child during PAUSE.
                        if self._stop.wait(self._scan_interval_s):
                            break
                except Exception as error:
                    failure_reason = self._process_failure_reason(error)
                    print(f"[SCANNER CONTROL RUNTIME ERROR] error={error}")
                finally:
                    try:
                        if not self._start_confirmed.is_set():
                            reason = failure_reason or "child_ended_before_start"
                            self._record_stopped_reason(reason)
                            self._publish_start_result(error=reason)
                        current = self._store().get_scanner_runtime_state(
                            self._account_id
                        )
                        if current is not None and current.mode in (
                            SCANNER_RUNNING, SCANNER_PAUSED,
                        ):
                            self._store().update_scanner_runtime_state(
                                self._account_id,
                                mode=SCANNER_STOPPED,
                                reason=failure_reason,
                                expected_version=current.version,
                                updated_at_ms=self._now_ms(),
                            )
                    except Exception as stop_error:
                        self._publish_start_result(
                            error=f"scanner_state_error:{type(stop_error).__name__}"
                        )
                        print(
                            "[SCANNER CONTROL RUNTIME STOP ERROR] "
                            f"error={stop_error}"
                        )
                    finally:
                        self._start_inflight.clear()
        finally:
            self._close_local_store()

    def _child_started(self, pid: int) -> bool:
        if self._stop.is_set() or self._start_cancelled.is_set():
            self._publish_start_result(error="scanner_start_cancelled")
            return False
        try:
            current = self._store().get_scanner_runtime_state(self._account_id)
            if self._start_confirmed.is_set():
                # Subsequent passes use fresh children under the original
                # owner START; never overwrite an intervening STOP/PAUSE.
                if current is None or current.mode not in (
                    SCANNER_RUNNING, SCANNER_PAUSED,
                ):
                    return False
                return True
            if current is None or current.mode != SCANNER_STOPPED:
                raise ScannerControlRuntimeError(
                    "Scanner child started from a non-stopped durable state"
                )
            state = self._store().update_scanner_runtime_state(
                self._account_id,
                mode=SCANNER_RUNNING,
                reason=f"child_pid={pid}",
                expected_version=current.version,
                updated_at_ms=self._now_ms(),
            )
        except Exception as error:
            self._publish_start_result(
                error=f"scanner_start_state_error:{type(error).__name__}"
            )
            return False
        self._publish_start_result(state=state)
        return True

    def _child_stop_requested(self) -> bool:
        if self._stop.is_set() or self._start_cancelled.is_set():
            return True
        if not self._start_confirmed.is_set():
            return False
        state = self._store().get_scanner_runtime_state(self._account_id)
        return state is None or state.mode == SCANNER_STOPPED

    def _publish_start_result(self, *, state=None, error: str | None = None) -> None:
        with self._start_result_lock:
            if self._start_confirmed.is_set():
                return
            self._start_state = state
            self._start_error = error
            self._start_confirmed.set()

    def _record_stopped_reason(self, reason: str) -> None:
        current = self._store().get_scanner_runtime_state(self._account_id)
        if current is None or current.mode != SCANNER_STOPPED:
            return
        self._store().update_scanner_runtime_state(
            self._account_id,
            mode=SCANNER_STOPPED,
            reason=reason,
            expected_version=current.version,
            updated_at_ms=self._now_ms(),
        )

    @staticmethod
    def _process_failure_reason(error: Exception) -> str:
        text = str(error).strip()
        if text in {
            "first_progress_timeout",
            "scanner_start_cancelled",
            "scanner_stop_requested",
        }:
            return text
        return f"scanner_process_error:{type(error).__name__}"

    def _control_checkpoint(self) -> bool:
        """Block a live pass while PAUSED; return False when it must stop."""
        while not self._stop.is_set():
            state = self._store().get_scanner_runtime_state(self._account_id)
            if state is None or state.mode == SCANNER_STOPPED:
                return False
            if state.mode == SCANNER_RUNNING:
                return True
            self._stop.wait(0.2)
        return False

    def worker_quiescent(self) -> bool:
        """True only once the Scanner worker has reaped its current pass.

        A durable SCANNER_STOPPED row can precede child-supervisor teardown.
        The proof is a non-blocking Event read: never wait for the worker on
        the serialized PAPER owner thread (the child may need that owner).
        """
        from terminal.runtime.scanner_process import scanner_child_quiescent

        return (
            not self._start_inflight.is_set()
            and not self._start_requested.is_set()
            and scanner_child_quiescent()
        )

    def status(self) -> ScannerRuntimeStateRecord:
        store = self._store()
        state = store.get_scanner_runtime_state(self._account_id)
        if state is None:
            state = store.initialize_scanner_runtime_state(
                self._account_id, updated_at_ms=self._now_ms(),
            )
        return state

    def start_scanner(self) -> ScannerRuntimeStateRecord:
        with self._command_lock:
            current = self.status()
            if current.mode != SCANNER_STOPPED:
                raise ScannerControlRuntimeError(
                    f"start_scanner is invalid from Scanner mode {current.mode}"
                )
            if self._start_inflight.is_set() or self._start_requested.is_set():
                raise ScannerControlRuntimeError("Scanner control worker is still releasing its child")
            if not self._started or not self._thread.is_alive():
                raise ScannerControlRuntimeError("Scanner control worker is not available")
            with self._start_result_lock:
                self._start_state = None
                self._start_error = None
                self._start_confirmed.clear()
            self._start_cancelled.clear()
            self._start_requested.set()
            self._wake.set()
            if not self._start_confirmed.wait(self._start_timeout_s):
                self._start_cancelled.set()
                self._record_stopped_reason("scanner_start_timeout")
                raise ScannerControlRuntimeError("scanner_start_timeout")
            with self._start_result_lock:
                state, error = self._start_state, self._start_error
            if state is None:
                raise ScannerControlRuntimeError(error or "scanner_start_failed")
            return state

    def pause_scanner(self) -> ScannerRuntimeStateRecord:
        return self._transition("pause_scanner")

    def resume_scanner(self) -> ScannerRuntimeStateRecord:
        return self._transition("resume_scanner")

    def stop_scanner(self) -> ScannerRuntimeStateRecord:
        current = self.status()
        if current.mode == SCANNER_STOPPED:
            if self._start_inflight.is_set() or self._start_requested.is_set():
                self._start_cancelled.set()
                self._wake.set()
            return current
        return self._transition("stop_scanner")

    def _transition(self, command: str) -> ScannerRuntimeStateRecord:
        expected_modes, new_mode = _SCANNER_VALID_TRANSITIONS[command]
        current = self.status()
        if current.mode not in expected_modes:
            raise ScannerControlRuntimeError(
                f"{command} is invalid from Scanner mode {current.mode}"
            )
        state = self._store().update_scanner_runtime_state(
            self._account_id, mode=new_mode,
            expected_version=current.version, updated_at_ms=self._now_ms(),
        )
        if new_mode == SCANNER_STOPPED:
            self._wake.set()
        return state

    def _now_ms(self) -> int:
        value = self._clock_ms()
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ScannerControlRuntimeError(
                "Scanner control runtime clock returned invalid timestamp"
            )
        return value


class PaperRuntime:
    def __init__(
        self,
        database_path: Path,
        *,
        book_provider: MarketBookProvider,
        instrument_snapshot: InstrumentSnapshot,
        instrument_provider: Callable[[str], InstrumentSnapshot] | None = None,
        account_manager: TradingAccountManager | None = None,
        credential_store: CredentialStore | None = None,
        account_validator: BybitAccountValidator | None = None,
        live_account_store: LiveAccountProjectionStore | None = None,
        active_account_preference_store: ActiveAccountPreferenceStore | None = None,
        mode_account_preference_store: ModeAccountPreferenceStore | None = None,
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
        robot_latest_geometry_index_provider: Callable[[str], int] | None = None,
        robot_closed_candle_provider: Callable[[str], Mapping[str, object] | None] | None = None,
        robot_command_dispatcher: Callable[[Callable[["PaperRuntime"], object]], object] | None = None,
        robot_tick_interval_s: float = DEFAULT_TICK_INTERVAL_S,
        wedge_be_auto_paper_enabled: bool = False,
        impulse_fade_paper_enabled: bool = False,
        wedge_remainder_catapult_paper_enabled: bool = False,
        impulse_early_paper_enabled: bool = False,
        box_impulse_paper_enabled: bool = False,
    ) -> None:
        # Bound (if given) via this constructor argument, or later via
        # start_robot_monitor() once a real one exists -- see the class
        # docstring note on RobotBreakoutMonitor's thread ownership below.
        self._robot_command_dispatcher = robot_command_dispatcher
        if type(wedge_be_auto_paper_enabled) is not bool:
            raise ValueError("PAPER Wedge BE opt-in must be explicit bool")
        self._wedge_be_auto_paper_enabled = wedge_be_auto_paper_enabled
        if type(impulse_fade_paper_enabled) is not bool:
            raise ValueError("PAPER impulse fade opt-in must be explicit bool")
        self._impulse_fade_paper_enabled = impulse_fade_paper_enabled
        if type(wedge_remainder_catapult_paper_enabled) is not bool:
            raise ValueError("PAPER remainder catapult opt-in must be explicit bool")
        self._wedge_remainder_catapult_paper_enabled = wedge_remainder_catapult_paper_enabled
        if type(impulse_early_paper_enabled) is not bool:
            raise ValueError("PAPER early impulse opt-in must be explicit bool")
        self._impulse_early_paper_enabled = impulse_early_paper_enabled
        self._box_impulse_source_current = None
        if type(box_impulse_paper_enabled) is not bool:
            raise ValueError("Box impulse PAPER gate must be explicit bool")
        self._box_impulse_paper_enabled = box_impulse_paper_enabled
        self._box_impulse_observer = None
        self._triangle_impulse_observer = None
        self._box_impulse_coverage_ready = None
        # (arm, release) of RobotProtectionCoverageManager, bound by the composition
        # root before the monitor may create a resting entry LIMIT.
        self._robot_entry_coverage: tuple[
            Callable[[str], bool], Callable[[str], None]
        ] | None = None
        self._account_manager = account_manager or paper_account_manager()
        self._paper_account_id = TradingAccountId("paper")
        self._credential_store = credential_store
        self._account_validator = account_validator
        self._live_account_store = live_account_store
        self._active_account_preference_store = active_account_preference_store
        self._mode_account_preference_store = mode_account_preference_store
        self._live_market_mutations_enabled = live_market_mutations_enabled
        self._live_mainnet_authorized = live_mainnet_authorized
        self._live_parity_mutations_enabled = live_parity_mutations_enabled
        parity_scope = os.environ.get("LIVE_PARITY_MUTATION_SCOPE", "").strip().lower()
        if parity_scope not in {"", "protection", "full_close"}:
            parity_scope = ""
        self._live_parity_mutation_scope = parity_scope
        self._live_protection_mutations_enabled = (
            live_parity_mutations_enabled and parity_scope == "protection"
        )
        self._live_full_close_mutations_enabled = (
            live_parity_mutations_enabled and parity_scope == "full_close"
        )
        self._live_limit_mutations_enabled = live_limit_mutations_enabled
        self._live_market_acceptance_notional_ceiling = live_acceptance_notional_ceiling
        self._live_market_acceptance_single_flight = live_acceptance_single_flight
        self._live_limit_acceptance_notional_ceiling = live_limit_acceptance_notional_ceiling
        self._instrument_provider = instrument_provider or (lambda _symbol: instrument_snapshot)
        self._stored_bybit_accounts = list(credential_store.load()) if credential_store else []
        for stored in self._stored_bybit_accounts:
            self._account_manager.register_inactive(TradingAccount(
                TradingAccountId(stored.id), stored.display_name,
                TradingAccountProvider.BYBIT, TradingAccountEnvironment(stored.environment),
                TradingAccountStatus.DISCONNECTED,
            ))
        self._live_account_reconciler = (
            LiveAccountReconciler(
                self._account_manager,
                self._stored_bybit_account,
                account_validator,
                live_account_store,
                **({"adapter_factory": live_adapter_factory} if live_adapter_factory else {}),
            )
            if credential_store and account_validator and live_account_store
            else None
        )
        active_account = self._account_manager.active_account
        if (
            active_account.provider is not TradingAccountProvider.PAPER
            or active_account.environment is not TradingAccountEnvironment.PAPER
            or active_account.id != TradingAccountId("paper")
        ):
            raise RuntimeError("PAPER runtime requires the authoritative paper account")
        account_id = self._paper_account_id
        self._robot_incident_dir = Path(database_path).parent / "robot_incidents"
        # Opt-in research only; no change to admission or matching decisions.
        self._mirror_liquidity_observation = os.environ.get(
            "BYBITSCANNER_MIRROR_LIQUIDITY_OBSERVATION", ""
        ) == "1"
        # Coverage-loss fences this process created (symbol -> (prior status,
        # version, reason)) and the symbols whose recovery has been proven since.
        self._continuity_fence_origin: dict[str, tuple[str, int, str]] = {}
        self._continuity_recovered: set[str] = set()
        # Fenced symbols whose proven recovery waits only for off-owner candle evidence.
        self._continuity_release_deferred: set[str] = set()

        self.store = SQLiteStore.open(database_path)
        runtime_process_identity = RuntimeProcessIdentity.capture(
            deployment_identity=deployment_identity,
        )
        self._process_instance_id = runtime_process_identity.instance_id
        live_limit_acceptance = (
            LiveLimitAcceptanceService(
                self._account_manager, self.store, build_sha=live_limit_build_sha,
                process_identity=runtime_process_identity,
                writable_account_provider=self._is_stored_account_writable,
            )
            if live_limit_build_sha.strip() else None
        )
        self._live_limit_admin = LiveLimitAcceptanceAdmin(
            self._account_manager, self.store, build_sha=live_limit_build_sha,
            process_identity=runtime_process_identity,
            writable_account_provider=self._is_stored_account_writable,
            gates_provider=lambda: {
                "live_mainnet_authorized": self._live_mainnet_authorized,
                "live_limit_mutations_enabled": self._live_limit_mutations_enabled,
                "live_market_mutations_enabled": self._live_market_mutations_enabled,
                "live_parity_mutations_enabled": self._live_parity_mutations_enabled,
                "live_parity_mutation_scope": self._live_parity_mutation_scope,
                "live_protection_mutations_enabled": self._live_protection_mutations_enabled,
                "live_full_close_mutations_enabled": self._live_full_close_mutations_enabled,
                "live_market_acceptance_notional_ceiling": str(
                    self._live_market_acceptance_notional_ceiling
                ),
                "live_market_acceptance_single_flight": (
                    self._live_market_acceptance_single_flight
                ),
                "live_limit_acceptance_notional_ceiling": str(
                    self._live_limit_acceptance_notional_ceiling
                ),
                "live_limit_acceptance_service_available": live_limit_acceptance is not None,
            },
        )
        engine = ExecutionEngine(self.store)
        self._book_provider = book_provider
        # Owner-thread protection closes read only an already-streamed book:
        # LiveOrderBookProvider.get_book() may fall back to a blocking REST
        # request, which would stall the single owner (and protection ingress)
        # for up to its timeout. In-memory providers without a network
        # fallback expose only get_book().
        self._streamed_book = getattr(
            book_provider, "get_streamed_book", book_provider.get_book,
        )
        self._limit_executor = PaperLimitExecutor(
            engine,
            fee_rate=Decimal("0.0006"),
            clock_ms=lambda: int(time.time() * 1000),
        )
        self._last_processed_book_update_id: str | None = None

        self._market_executor = PaperMarketExecutor(
            book_provider,
            engine,
            max_book_age_ms=1000,
            fee_rate=Decimal("0.0006"),
            clock_ms=lambda: int(time.time() * 1000),
        )

        self.store.initialize_paper_account(
            account_id,
            Decimal("5000"),
            updated_at_ms=int(time.time() * 1000),
        )

        # Autopilot is independently durable and always defaults OFF. Stage A
        # creates no autonomous admission/execution path; this row only makes
        # restart semantics explicit for later SHADOW/PAPER_AUTO control.
        autopilot = self.store.initialize_robot_autopilot_state(
            account_id,
            updated_at_ms=int(time.time() * 1000),
        )
        # Restart is fail-closed: a persisted PAPER_AUTO never resumes by itself.
        if autopilot.mode == "PAPER_AUTO":
            self.store.update_robot_autopilot_state(
                account_id, mode="OFF", reason="restart_recovery",
                expected_version=autopilot.version,
                updated_at_ms=max(int(time.time() * 1000), autopilot.updated_at_ms),
            )
        # Autopilot SHADOW reads protection health from the coverage manager when
        # the HTTP runtime binds it; otherwise that fact is unknown (WAIT).
        self._autopilot_protection_health: Callable[[], bool] | None = None
        # AUTOPILOT-DAILY-GATE-1: PAPER_AUTO daily-loss gate (-10% / resume > -7%) is ON
        # unless the owner set the exact PAPER-only disable value; read once per start.
        # No runtime mark source is bound yet: an open position makes it unavailable (WAIT).
        self._autopilot_daily_loss_gate_enabled = daily_loss_gate_enabled(os.environ)
        if not self._autopilot_daily_loss_gate_enabled:
            print("[AUTOPILOT] PAPER daily-loss gate DISABLED by owner environment; "
                  "still computed and audited")
        # P0 RUN #3 (variant B): SHADOW is evaluated on the calling thread from a read
        # snapshot; the owner only runs ``commit_shadow_chunk`` (bounded check and commit).
        self._shadow_deferred = ShadowDeferredObserver(
            database_path, self._paper_account_id, self._commit_shadow_chunk_via_owner,
            protection_healthy=self._shadow_protection_health,
        )

        context_provider = PaperCommandContextProvider(
            store=self.store,
            account_id=account_id,
            instrument=instrument_snapshot,
            instrument_provider=instrument_provider,
            active_account_id_provider=lambda: self._account_manager.active_account_id,
        )
        # Robot v0.1 PAPER execution port: bound to the durable PAPER account
        # only, never to whichever account the Workspace UI currently has
        # selected (active_account_id_provider=None skips that fence in
        # PaperCommandContextProvider.context_for()). Robot's own authority to
        # trade is the durable robot_runtime_state admission gate
        # (RobotRecoveryCoordinator below), not UI account selection.
        self._robot_context = PaperCommandContextProvider(
            store=self.store,
            account_id=account_id,
            instrument=instrument_snapshot,
            instrument_provider=instrument_provider,
            active_account_id_provider=None,
        )

        application = TradingApplication(
            PreTradeGuard(
                gate=MutationGate(mutations_enabled=True),
                paper_reduce_only_below_min_notional=True,
            ),
            self.store,
            PaperOnlyAdapter(),
            engine,
            mutations_enabled=True,
            clock_ms=lambda: int(time.time() * 1000),
            paper_market_executor=self._market_executor,
        )

        self.api = TerminalCommandApi(application, context_provider)
        # Shares the same TradingApplication/ExecutionEngine as self.api --
        # only the context provider differs (UI-independent PAPER account).
        self._robot_api = TerminalCommandApi(application, self._robot_context)
        self._live_market = LiveMarketMutationCoordinator(
            self._account_manager, self.store,
            lambda account_id: live_mutation_adapter_factory(
                BybitCredentials(
                    self._stored_bybit_account(account_id.value).api_key,
                    self._stored_bybit_account(account_id.value).api_secret,
                ),
                environment=BybitEnvironment.MAINNET,
                mutations_enabled=live_market_mutations_enabled,
                live_authorized=live_mainnet_authorized,
            ),
            instrument_provider=self._instrument_provider,
            book_provider=self._book_provider,
            writable_account_provider=self._is_stored_account_writable,
            read_adapter_provider=lambda account_id: (live_adapter_factory or BybitV5ReadAdapter)(
                account_id,
                BybitCredentials(
                    self._stored_bybit_account(account_id.value).api_key,
                    self._stored_bybit_account(account_id.value).api_secret,
                ),
                testnet=False,
            ),
            projection_refresher=(
                self._live_account_reconciler.refresh
                if self._live_account_reconciler is not None else None
            ),
            gates=LiveMarketMutationGates(
                live_market_mutations_enabled, live_mainnet_authorized,
                live_acceptance_notional_ceiling, live_acceptance_single_flight,
            ),
        )
        self._live_execution = (
            LiveExecutionCoordinator(
                self._account_manager, self.store,
                lambda account_id: live_mutation_adapter_factory(
                    BybitCredentials(
                        self._stored_bybit_account(account_id.value).api_key,
                        self._stored_bybit_account(account_id.value).api_secret,
                    ),
                    environment=BybitEnvironment.MAINNET,
                    mutations_enabled=(live_parity_mutations_enabled or live_limit_mutations_enabled),
                    live_authorized=live_mainnet_authorized,
                ),
                read_adapter_provider=lambda account_id: (live_adapter_factory or BybitV5ReadAdapter)(
                    account_id,
                    BybitCredentials(
                        self._stored_bybit_account(account_id.value).api_key,
                        self._stored_bybit_account(account_id.value).api_secret,
                    ), testnet=False,
                ),
                instrument_provider=self._instrument_provider,
                live_account_store=self._live_account_store,
                writable_account_provider=self._is_stored_account_writable,
                live_limit_acceptance=live_limit_acceptance,
                gates=LiveParityMutationGates(
                    protection_mutations_enabled=self._live_protection_mutations_enabled,
                    full_close_mutations_enabled=self._live_full_close_mutations_enabled,
                    mainnet_authorized=live_mainnet_authorized,
                    limit_mutations_enabled=live_limit_mutations_enabled,
                    limit_acceptance_notional_ceiling=live_limit_acceptance_notional_ceiling,
                ),
                clock_ms=lambda: int(time.time() * 1000),
            ) if self._live_account_store is not None else None
        )
        self._guard = application.guard
        self._context = context_provider
        self._restore_preferred_account()
        self._live_market.recover_unresolved()
        if self._live_execution is not None:
            self._live_execution.recover_unresolved()
        self._robot_recovery = RobotRecoveryCoordinator(
            self.store,
            self._paper_account_id,
            latest_geometry_index_provider=(
                robot_latest_geometry_index_provider or self._robot_latest_geometry_index
            ),
            clock_ms=lambda: int(time.time() * 1000),
            instrument_provider=self._instrument_provider,
        )
        self._robot_recovery.recover()
        # RobotBreakoutMonitor runs on its own background thread
        # ("robot-breakout-monitor"), never the thread that constructed this
        # runtime (self.store's SQLiteStore owning thread). Its action
        # executor and match_resting_orders callable therefore both go
        # through _dispatch_robot_command()/_dispatch_robot_match_symbol(),
        # which forward to self._robot_command_dispatcher -- bound above from
        # the constructor argument, or later via start_robot_monitor(). Only
        # start the monitor once a dispatcher exists: without one, there is
        # no safe way to route its mutations back onto the owning thread.
        # Kept as an attribute (not just a local passed into the constructor
        # call below) so robot_synchronize_pending_entries() can build an
        # equivalent one-shot RobotBreakoutMonitor with the exact same
        # market-data source.
        # Default production provider: a cache so the one-shot monitors that run on
        # this (owner) thread read candles fetched by the background monitor
        # instead of blocking on REST. An injected plain callable is used as is.
        provider = robot_closed_candle_provider or CachedClosedCandleProvider()
        self.robot_closed_candle_cache = (
            provider if isinstance(provider, CachedClosedCandleProvider) else None
        )
        if self.robot_closed_candle_cache is not None:
            self.robot_closed_candle_cache.bind_owner_thread(self.store.is_owned_by_current_thread)
        self._robot_closed_candle_provider = provider
        # Owner-thread one-shot monitors read the warmed cache only: a miss is
        # "no closed candle yet", never an in-place kline request. Their fill /
        # protection paths do not read closed candles at all.
        self._owner_closed_candle = (
            self.robot_closed_candle_cache.peek
            if self.robot_closed_candle_cache is not None
            else provider
        )
        # RobotBreakoutMonitor enables admission catch-up only for the bare
        # latest_scanner_closed_candle; keep that when the cache wraps it.
        self._robot_admission_catchup_candles = (
            load_scanner_catchup_closed_candles
            if self.robot_closed_candle_cache is not None
            and self.robot_closed_candle_cache.fetch is latest_scanner_closed_candle
            else None
        )
        # Owner-thread one-shot monitors never call the kline loader above:
        # they read only evidence prepared off the owner (see
        # SerializedPaperRuntime.warm_robot_closed_candles).
        # Box and L-shape have no cursor/apex: their freshness evidence is their own
        # closed-candle range (pattern_freshness); Wedge keeps the existing fetch.
        self.robot_catchup_evidence = (
            PreparedCatchupEvidence(
                pattern_freshness.freshness_fetch(self._robot_admission_catchup_candles)
            )
            if self._robot_admission_catchup_candles is not None
            else None
        )
        self._robot_breakout_monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(database_path),
            self._paper_account_id,
            get_closed_candle=self._robot_closed_candle_provider,
            get_admission_catchup_candles=self._robot_admission_catchup_candles,
            get_head_shoulders_candles=(
                lambda symbol, snapshot: (
                    None if self.store.is_owned_by_current_thread()
                    else self.robot_catchup_evidence.fetch_head_shoulders(symbol, snapshot))
                if self.robot_catchup_evidence is not None else None
            ),
            action_executor=RobotPaperActionExecutor(self),
            tick_size_provider=lambda symbol: self._instrument_provider(symbol).tick_size,
            clock_ms=lambda: int(time.time() * 1000),
            match_resting_orders=self._dispatch_robot_match_symbol,
            get_market_book=self._dispatch_robot_market_book,
            market_preflight=self._dispatch_robot_market_preflight,
            submit_market=self._dispatch_robot_market_submit,
            tick_interval_s=robot_tick_interval_s,
            wedge_be_auto_paper_enabled=wedge_be_auto_paper_enabled,
            impulse_fade_paper_enabled=impulse_fade_paper_enabled,
            wedge_remainder_catapult_paper_enabled=wedge_remainder_catapult_paper_enabled,
            impulse_early_paper_enabled=impulse_early_paper_enabled,
            box_impulse_paper_enabled=box_impulse_paper_enabled,
            arm_entry_coverage=self._arm_robot_entry_coverage,
            release_entry_coverage=self._release_robot_entry_coverage,
            incident_dir=self._robot_incident_dir,
            # MIRROR RETEST overlay: None (off) unless BYBITSCANNER_MIRROR_RETEST_ROBOT=1.
            mirror_policy=build_mirror_robot_policy(
                database_path=database_path,
                account_id=self._paper_account_id,
                quantity_step=lambda symbol: self._instrument_provider(symbol).quantity_step,
                daily_marks=self._prepare_autopilot_daily_marks,
            ),
        )
        if self._robot_command_dispatcher is not None:
            self._robot_breakout_monitor.start()
        self._scanner_control = ScannerControlRuntime(
            lambda: SQLiteStore.open(database_path),
            self._paper_account_id,
            scan_pass=lambda **callbacks: _run_scanner_scan_pass(
                box_plan_preparer=self._dispatch_ikigai_box_plan_preparation,
                robot_candidate_observer=self._dispatch_autopilot_shadow_scanner_candidate,
                **callbacks,
            ),
            clock_ms=lambda: int(time.time() * 1000),
        )
        self._scanner_control.start()
        # A3-R6: proven Wedge source-terminal events (sidecar) on its own thread,
        # SHADOW only; candles/network never run on the PAPER owner.
        self._wedge_terminal_producer = WedgeTerminalProducerWorker(
            database_path, self._paper_account_id,
        )
        self._wedge_terminal_producer.start()

    def bind_robot_private_box_inspector(self, research_snapshot) -> None:
        """Attach read-only Box audit to the existing Robot before its start.

        The callback only reads an ALREADY opted-in protected hub witness.
        This does not activate capture, open a new market feed or affect orders.
        """
        if self._robot_command_dispatcher is not None:
            raise RuntimeError("Cannot bind private Box inspector after Robot start")
        if not callable(research_snapshot):
            raise TypeError("private Box snapshot callback must be callable")
        from terminal.market_data.private_box_host_evidence import (
            inspect_private_box_receipts, PrivateBoxReceiptEvidence,
        )

        def inspect(candidate_id: str) -> PrivateBoxReceiptEvidence:
            if not self.store.is_owned_by_current_thread():
                return PrivateBoxReceiptEvidence("UNKNOWN")
            return inspect_private_box_receipts(
                self.store.get_robot_candidate, research_snapshot,
                candidate_id=candidate_id, observed_at_ms=int(time.time() * 1000),
            )

        self._robot_breakout_monitor.bind_private_box_inspector(inspect)

    def inspect_robot_private_box_receipts(self, candidate_id: str):
        """Private owner-thread research call; not exposed by an HTTP route.

        The monitor thread may remain alive after durable Robot STOP. Require
        actual (ROBOT_RUNNING, READY) before reading any optional L2 witness;
        PAUSED, STOPPED or reconciliation are not research-authorized states.
        """
        from terminal.market_data.private_box_host_evidence import PrivateBoxReceiptEvidence

        if not self.store.is_owned_by_current_thread():
            return PrivateBoxReceiptEvidence("UNKNOWN")
        try:
            runtime = self.store.get_robot_runtime_state(self._paper_account_id)
            if (runtime is None or runtime.mode != ROBOT_RUNNING
                    or runtime.recovery_status != READY):
                return PrivateBoxReceiptEvidence("UNKNOWN")
        except Exception:
            return PrivateBoxReceiptEvidence("UNKNOWN")
        return self._robot_breakout_monitor.inspect_private_box(candidate_id)

    def bind_robot_pattern_flow_observer(
        self, observer, *, box_impulse_source_current=None, box_impulse_observer=None,
    ) -> None:
        """Bind read-only source evidence, never enable a new trading mode."""
        if self._robot_command_dispatcher is not None:
            raise RuntimeError("Cannot bind pattern flow after Robot monitor start")
        if box_impulse_source_current is not None and not callable(box_impulse_source_current):
            raise TypeError("Box impulse source validator must be callable")
        self._robot_breakout_monitor.bind_pattern_flow_observer(observer)
        self._box_impulse_source_current = box_impulse_source_current
        if self._box_impulse_paper_enabled and box_impulse_observer is not None:
            box_impulse_observer.bind_box_entry_callback(
                self._robot_breakout_monitor.on_box_impulse_observation,
            )
            self._box_impulse_observer = box_impulse_observer
        if box_impulse_observer is not None:
            # The existing PAPER flow binding is the composition boundary.
            # No new feature switch or separate activation for Triangle.
            from robot_state_machine import triangle_flow_bounds
            box_impulse_observer.bind_triangle_flow(
                triangle_flow_bounds, self._robot_breakout_monitor.on_triangle_impulse_observation,
            )
            box_impulse_observer.bind_wedge_flow(
                self._robot_breakout_monitor.on_wedge_impulse_observation)
            self._robot_breakout_monitor.bind_wedge_native_first_entry()
            box_impulse_observer.bind_l_shape_flow(
                self._robot_breakout_monitor.on_l_shape_impulse_observation)
            self._robot_breakout_monitor.bind_l_shape_native_first_entry()
            box_impulse_observer.bind_mirror_flow(
                self._robot_breakout_monitor.on_mirror_impulse_observation)
            self._robot_breakout_monitor.bind_mirror_native_first_entry()
            box_impulse_observer.bind_head_shoulders_flow(
                self._robot_breakout_monitor.on_head_shoulders_impulse_observation)
            self._triangle_impulse_observer = box_impulse_observer

    def start_robot_monitor(
        self, dispatcher: Callable[[Callable[["PaperRuntime"], object]], object],
        *, private_box_research_snapshot=None, private_box_capture=None,
        wedge_geometry_observer=None,
    ) -> None:
        """Bind the Robot command dispatcher and start ticking.

        Call this from the composition root once a real cross-thread
        dispatcher exists (SerializedPaperRuntime.call in production) --
        never before, and never with a same-thread/direct dispatcher for a
        runtime whose RobotBreakoutMonitor will actually tick in the
        background, or its mutations will hit the wrong SQLiteStore thread.
        """
        if self._robot_command_dispatcher is not None:
            raise RuntimeError("Robot command dispatcher is already bound")
        # Piggyback the EXISTING canonical Robot-start owner call; no extra
        # optional queue request, service, subscription or capture enablement.
        if private_box_research_snapshot is not None:
            try:
                self.bind_robot_private_box_inspector(private_box_research_snapshot)
            except Exception as error:
                # Research can fail without preventing protective Robot startup.
                LOGGER.warning(
                    "Optional private Box inspector disabled: %s",
                    type(error).__name__,
                )
        if private_box_capture is not None:
            try:
                self._robot_breakout_monitor.bind_private_box_capture(*private_box_capture)
            except Exception as error:
                LOGGER.warning("Optional private Box capture disabled: %s",
                               type(error).__name__)
        if wedge_geometry_observer is not None:
            try:
                self._robot_breakout_monitor.bind_wedge_geometry_observer(wedge_geometry_observer)
            except Exception as error:
                LOGGER.warning("Optional wedge geometry observer disabled: %s",
                               type(error).__name__)
        self._robot_command_dispatcher = dispatcher
        self._robot_breakout_monitor.start()

    def bind_robot_entry_coverage(
        self, arm: Callable[[str], bool], release: Callable[[str], None],
        *, box_impulse_ready=None,
    ) -> None:
        """Bind the synchronous protection-coverage arm used before entry LIMITs."""
        if box_impulse_ready is not None and not callable(box_impulse_ready):
            raise TypeError("Box impulse coverage attestation must be callable")
        self._robot_entry_coverage = (arm, release)
        self._box_impulse_coverage_ready = box_impulse_ready

    def _arm_robot_entry_coverage(self, symbol: str) -> bool:
        # Fail closed when unbound, and never arm from the owner thread: the
        # owner-thread one-shot monitors (robot_synchronize_pending_entries,
        # continuity recovery) must not create resting entry LIMITs at all.
        binding = self._robot_entry_coverage
        if binding is None or self.store.is_owned_by_current_thread():
            return False
        return binding[0](symbol) is True

    def _release_robot_entry_coverage(self, symbol: str) -> None:
        binding = self._robot_entry_coverage
        if binding is not None:
            binding[1](symbol)

    def _dispatch_ikigai_box_plan_preparation(
        self, symbol: str, timeframe: str, formation: Mapping[str, object],
    ) -> object:
        source_id = self._dispatch_robot_command(
            lambda runtime: runtime._prepare_ikigai_box_robot_plan(symbol, timeframe, formation)
        )
        self._observe_autopilot_with_prepared_evidence(SOURCE_BOX_PLAN, source_id)
        return source_id

    def _dispatch_autopilot_shadow_scanner_candidate(self, candidate_id: str) -> None:
        self._observe_autopilot_with_prepared_evidence(SOURCE_SCANNER, candidate_id)

    def _observe_autopilot_with_prepared_evidence(self, source: str, candidate_ref: str) -> None:
        """Keep blocked PAPER_AUTO callbacks off the serialized protection owner.

        SHADOW still evaluates and commits on its read-only deferred path.
        PAPER_AUTO starts expensive candle/mark preparation only after its
        off-owner protection-load gate has proved there is room for entry work.
        A saturated ingress is already a trading WAIT, not a reason to queue
        heavyweight discretionary work ahead of STOP/TAKE. Scanner retains
        the source candidate; no order or audit ALLOW is fabricated here.
        """
        # No owner round trip is needed for the SHADOW->PAPER_AUTO handover
        # decision. This also avoids fetching candles for SHADOW/OFF.
        if self._shadow_deferred.observe(source, candidate_ref) != DEFERRED_HANDOVER:
            return
        if self._shadow_protection_health() is False:
            # Proven unhealthy or overloaded: suppress this optional arrival
            # rather than spend the owner's next slot on an impossible entry.
            # No new entry is admitted, and no protection event is discarded.
            return
        try:
            self._prepare_autopilot_evidence(source, candidate_ref)
        except Exception as error:
            print(
                "[AUTOPILOT EVIDENCE PREPARATION ERROR] "
                f"source={source} candidate_ref={candidate_ref} "
                f"error_class={type(error).__name__}"
            )
        # Prepare the expensive canonical portfolio outside the protection
        # owner. Only a proven pre-mutation stale refusal permits one retry;
        # never retry an uncertain owner dispatch or fall back to a heavy owner read.
        for attempt in range(2):
            prepared = None
            try:
                prepared = prepare_arrival_portfolio(
                    self.store.path, self._paper_account_id,
                    source=source, candidate_ref=candidate_ref)
                if self._shadow_protection_health() is False:
                    return
                # A non-PAPER_AUTO snapshot still reaches the cheap owner
                # mode check (including SHADOW drop accounting). If PAPER_AUTO
                # appeared meanwhile, it requests preparation, never a heavy fallback.
                # Marks remain fresh: prepare them after the portfolio read.
                prepared_marks = (self._prepare_autopilot_daily_marks()
                                  if prepared is not None else None)
                self._dispatch_robot_command(
                    lambda runtime, portfolio=prepared, marks=prepared_marks:
                        runtime.observe_autopilot_candidate(
                            source, candidate_ref, handover=True, daily_marks=marks,
                            prepared_arrival=portfolio)
                )
                return
            except PreparedArrivalStale:
                if attempt or self._shadow_protection_health() is False:
                    LOGGER.info("AUTOPILOT_ARRIVAL_PORTFOLIO_STALE")
                    return
            except TimeoutError:
                print(
                    "[AUTOPILOT OBSERVATION TIMEOUT] "
                    f"source={source} candidate_ref={candidate_ref}"
                )
                return
            except Exception as error:
                LOGGER.warning("AUTOPILOT_ARRIVAL_PREPARATION_ERROR %s",
                               type(error).__name__)
                return
            finally:
                if prepared is not None:
                    prepared.close()

    def _autopilot_open_position_symbols(self, *, reader=None) -> tuple[str, ...]:
        """Complete PAPER position set for mark-price acquisition, not admission."""
        store = self.store if reader is None else reader
        return tuple(sorted({
            item.position_key.symbol.value
            for item in store.load_open_position_projections(self._paper_account_id)
        }))

    def _prepare_autopilot_daily_marks(self):
        """Off-owner fresh ticker snapshot; one request for all open positions.

        Missing price data is NOT substituted by bid/ask or a previous close.
        The daily-loss gate receives only a captured, time-bounded price map.
        """
        try:
            if self.store.is_owned_by_current_thread():
                # Preserve the existing same-thread dispatcher semantics.
                symbols = self._dispatch_robot_command(
                    lambda runtime: runtime._autopilot_open_position_symbols()
                )
            else:
                # The symbol list only selects public marks. The canonical
                # owner transaction re-reads current positions and rejects
                # missing/stale marks, including positions opened meanwhile.
                # Never queue this read behind a multi-second admission task.
                path = self.store.path
                if not path.is_file():
                    return ({}, 0)
                reader = SQLiteStore.open_reader(path, busy_timeout_ms=100)
                try:
                    symbols = self._autopilot_open_position_symbols(reader=reader)
                finally:
                    reader.close()
            if not symbols:
                return ({}, 5000)
            provider = getattr(self._book_provider, "get_mark_prices", None)
            if provider is None:
                return ({}, 0)
            marks = provider(symbols)
            if not isinstance(marks, Mapping) or set(marks) != set(symbols):
                return ({}, 0)
            if any(not isinstance(mark, MarkPrice) for mark in marks.values()):
                return ({}, 0)
            return (dict(marks), 5000)
        except Exception:
            return ({}, 0)

    def autopilot_shadow_deferred_metrics(self) -> dict[str, object]:
        """Any thread. Per-process SHADOW deferred counters; dropped > 0 = incomplete run."""
        return {**self._shadow_deferred.metrics(), "process_instance_id": self._process_instance_id}

    def _shadow_protection_health(self) -> bool | None:
        provider = self._autopilot_protection_health
        return None if provider is None else provider()

    def _commit_shadow_chunk_via_owner(self, chunk: ShadowChunk) -> str:
        return self._dispatch_robot_command(lambda runtime: runtime.commit_shadow_chunk(chunk))

    def commit_shadow_chunk(self, chunk: ShadowChunk) -> str:
        """Owner thread. Bounded freshness check and audit commit of <= 2 SHADOW rows; never evaluates."""
        return commit_shadow_chunk(
            self.store, chunk, protection_healthy=self._shadow_protection_health)

    def _prepare_autopilot_evidence(self, source: str, candidate_ref: str) -> None:
        evidence = self.robot_catchup_evidence
        prepare = getattr(evidence, "prepare", None)
        if prepare is None:
            return
        target = self._dispatch_robot_command(
            lambda runtime: runtime.autopilot_evidence_target(source, candidate_ref)
        )
        if target is not None:
            prepare([target])

    def autopilot_evidence_target(self, source: str, candidate_ref: str):
        """Owner thread. (symbol, snapshot) to prepare off-owner; PAPER_AUTO only."""
        return resolve_autopilot_evidence_target(
            self.store, self._paper_account_id,
            source=source, candidate_ref=str(candidate_ref),
        )

    def bind_autopilot_protection_health(self, provider: Callable[[], bool] | None) -> None:
        self._autopilot_protection_health = provider

    def observe_autopilot_candidate(
        self, source: str, candidate_ref: str, *, handover: bool = False,
        daily_marks=None, prepared_arrival=None,
    ):
        """Owner thread. Autopilot evaluation of one arrived candidate.

        OFF does nothing. SHADOW stays read-only for every trading object.
        PAPER_AUTO routes the same policy result through the canonical Robot
        admission boundary. A failure is logged and never reaches the Scanner
        pass or the Box plan freeze.

        ``handover``: the deferred SHADOW observer saw a non-SHADOW mode. If the
        mode became SHADOW meanwhile, the owner never runs the SHADOW evaluation;
        the arrival is counted as dropped. A PAPER_AUTO handover without a
        prepared portfolio must reprepare off-owner, not use the direct-call path.
        """
        state = self.store.get_robot_autopilot_state(self._paper_account_id)
        mode = state.mode if state is not None else "OFF"
        if handover and mode != "PAPER_AUTO":
            if mode == "SHADOW":
                self._shadow_deferred.record_drop(source, candidate_ref, "HANDOVER_MODE_SHADOW")
            return None
        try:
            if mode == "PAPER_AUTO":
                if handover and prepared_arrival is None:
                    raise PreparedArrivalStale("PAPER_AUTO handover needs prepared portfolio")
                return admit_arrived_auto_candidate(
                    self.store, self._paper_account_id,
                    source=source, candidate_ref=str(candidate_ref),
                    protection_healthy=self._autopilot_protection_health,
                    candidate_fresh=self._autopilot_candidate_fresh,
                    daily_loss_gate_enabled=getattr(self, "_autopilot_daily_loss_gate_enabled", True),
                    daily_marks=(lambda: daily_marks) if daily_marks is not None else None,
                    **({"prepared_arrival": prepared_arrival} if prepared_arrival is not None else {}),
                )
            return observe_shadow_candidate(
                self.store, self._paper_account_id,
                source=source, candidate_ref=str(candidate_ref),
                protection_healthy=self._autopilot_protection_health,
            )
        except PreparedArrivalStale:
            raise  # proven pre-mutation refusal; caller may reprepare once
        except Exception as error:
            print(
                f"[AUTOPILOT {mode} ERROR] "
                f"source={source} candidate_ref={candidate_ref} error_class={type(error).__name__}"
            )
            return None

    # Back-compatible name used by existing callers and tests.
    observe_autopilot_shadow_candidate = observe_autopilot_candidate

    def _autopilot_candidate_fresh(self, symbol: str, signal_snapshot) -> bool | None:
        """Owner thread. Prove from authoritative closed candles that an idea is live.

        Evidence is only what was prepared off the owner thread (no REST here) and
        is replayed through the existing Robot state machine: a setup that reached
        its apex is dead. A load that succeeded with no new closed candle is still
        proof the setup has not reached its apex. No evidence, an unsupported
        pattern or any failure means unproven -> None, which the policy turns into
        WAIT, never ALLOW.
        """
        import robot_state_machine

        if isinstance(signal_snapshot, Mapping) and signal_snapshot.get("pattern") in TRIANGLE_PATTERNS:
            # Geometry is a time-bounded aiming context only. Source M5 is
            # proven by the canonical handoff; actual L200/prints remain mandatory.
            try:
                if signal_snapshot.get("symbol") != symbol:
                    return None
                return robot_state_machine.triangle_snapshot_live_at(
                    signal_snapshot, int(time.time() * 1000))
            except Exception:
                return None
        evidence = self.robot_catchup_evidence
        if evidence is None or not isinstance(signal_snapshot, Mapping):
            return None
        try:
            candles = tuple(evidence(symbol, dict(signal_snapshot)))
        except Exception:
            return None
        if pattern_freshness.freshness_kind(signal_snapshot) is not None:
            # IKIGAI_BOX / L-shape: no apex lifecycle; stale once the frozen TAKE
            # (Box) or target/stop (L-shape) was reached by a closed candle.
            try:
                return pattern_freshness.pattern_candidate_fresh(signal_snapshot, candles)
            except Exception:
                return None
        try:
            state, _event = robot_state_machine.initialize_state({
                "status": "APPROVED",
                "timeframe": "1",
                "signal_snapshot": dict(signal_snapshot),
            })
            replayed, _events = robot_state_machine.replay_closed_candles(
                dict(signal_snapshot), state, candles,
            )
        except Exception:
            return None
        return replayed.get("phase") != robot_state_machine.PHASE_EXPIRED_AT_APEX

    def autopilot_state(self):
        return self.store.get_robot_autopilot_state(self._paper_account_id)

    def set_autopilot_mode(self, mode: str, *, confirm_paper_auto: bool = False):
        """Owner switch. OFF/SHADOW are free; PAPER_AUTO needs explicit confirmation.

        Enabling automation stays an owner action: nothing here turns it on by
        itself, and restart recovery still forces PAPER_AUTO back to OFF.
        """
        target = owner_autopilot_mode(
            mode, environment="PAPER" if self._paper_account_id.value == "paper" else "LIVE",
            confirm_paper_auto=confirm_paper_auto,
        )
        current = self.store.get_robot_autopilot_state(self._paper_account_id)
        if current is None:
            raise RuntimeError("Robot Autopilot state is unavailable")
        if current.mode == target:
            return current
        return self.store.update_robot_autopilot_state(
            self._paper_account_id, mode=target, reason="owner",
            expected_version=current.version,
            updated_at_ms=max(int(time.time() * 1000), current.updated_at_ms),
        )

    def _prepare_ikigai_box_robot_plan(
        self, symbol: str, timeframe: str, formation: Mapping[str, object],
    ) -> str:
        """Freeze one CONFIRMED Box as an immutable BOX_PLAN_ONLY source; never admit it.

        Admission (linked APPROVED / BOX_ENTRY_READY) happens only on the owner's
        ``🤖 Робот`` tap through terminal.application.robot_admission.
        """
        normalized_symbol = Symbol(symbol.strip().upper())
        normalized_timeframe = str(timeframe).strip()
        direction = str(formation.get("direction", "")).strip().upper()
        if direction not in {"LONG", "SHORT"} or not normalized_timeframe.isdecimal():
            raise ValueError("invalid Ikigai Box Robot formation identity")

        instrument = self._instrument_provider(normalized_symbol.value)
        paper_account = self.store.get_paper_account(self._paper_account_id)
        if paper_account is None:
            raise ValueError("paper account is not initialized")
        one_wv_usdt = working_volume_usdt(paper_account.equity_usdt)

        f1 = Decimal(str(formation["f1"]))
        f1618 = Decimal(str(formation["f1618"]))
        f2618 = Decimal(str(formation["f2618"]))
        fee_rate = Decimal("0.0006")
        # Every gate here is a Robot-admissibility rule; a failure is a planner
        # rejection, not a technical error. Persistence below stays outside.
        try:
            limit_prices, take_price = approved_first_grid(
                direction=direction,
                frozen_f1=f1,
                frozen_f1618=f1618,
                tick_size=instrument.tick_size,
            )
            average_grid_price = sum(limit_prices, Decimal("0")) / Decimal("4")
            raw_slice_quantity = one_wv_usdt / average_grid_price / Decimal("4")
            slice_quantity = floor_to_step(raw_slice_quantity, instrument.quantity_step)
            if slice_quantity <= 0:
                raise ValueError("1 WV is below the instrument minimum Box slice")
            working_quantity = slice_quantity * Decimal("4")
            if (
                slice_quantity < instrument.min_order_quantity
                or slice_quantity > instrument.max_order_quantity
            ):
                raise ValueError("Box slice quantity is outside instrument limits")
            if any(
                price < instrument.min_price or price > instrument.max_price
                for price in limit_prices
            ):
                raise ValueError("Box LIMIT price is outside instrument limits")
            if any(
                slice_quantity * price < instrument.min_notional_value
                for price in limit_prices
            ):
                raise ValueError("Box slice is below instrument minimum notional")
            plan = plan_ikigai_box(
                direction=direction,
                limit_prices=limit_prices,
                limit_quantities=(slice_quantity,) * 4,
                working_quantity=working_quantity,
                frozen_f1=f1,
                frozen_f1618=f1618,
                tick_size=instrument.tick_size,
                entry_fee_rate=fee_rate,
                target_fee_rate=fee_rate,
                stop_fee_rate=fee_rate,
                structural_stop=None,
                take_price=take_price,
            )
        except ValueError as exc:
            raise IkigaiBoxPlanRejected(str(exc)) from exc
        now_ms = int(time.time() * 1000)
        source, _created = persist_ikigai_box_plan(
            self.store,
            plan,
            planner_version="robot-v0.1",
            identity={
                "venue": "bybit",
                "market": "linear",
                "symbol": normalized_symbol.value,
                "timeframe": normalized_timeframe,
                "direction": direction,
                "a_time_ms": int(formation["a_time_ms"]),
                "b_time_ms": int(formation["b_time_ms"]),
            },
            decision_time_ms=int(formation["decision_time_ms"]),
            anchor_a_price=Decimal(str(formation["anchor_a_price"])),
            anchor_b_price=Decimal(str(formation["anchor_b_price"])),
            frozen_f2618=f2618,
            working_quantity=working_quantity,
            tick_size=instrument.tick_size,
            entry_fee_rate=fee_rate,
            target_fee_rate=fee_rate,
            stop_fee_rate=fee_rate,
            structural_stop=None,
            created_at_ms=now_ms,
        )
        return source.candidate_id

    def _dispatch_robot_command(self, operation: Callable[["PaperRuntime"], object]) -> object:
        if self._robot_command_dispatcher is None:
            raise RuntimeError("Robot command dispatcher is not bound")
        return self._robot_command_dispatcher(operation)

    def _dispatch_box_impulse_entry(self, record, ready_epoch):
        # Log only definitive refusals, outside the serialized owner and after
        # the existing handoff cleanup. Never retry an uncertain dispatch.
        rejection: list[str] = []
        result = self._dispatch_box_impulse_entry_once(record, ready_epoch, rejection)
        if result is None:
            LOGGER.info("ROBOT_BOX_ENTRY_REJECT reason=%s", rejection[0] if rejection else "UNKNOWN")
        return result

    def _dispatch_box_impulse_entry_once(self, record, ready_epoch, rejection):
        """Off-owner bounded handoff using the existing Robot execution port.

        The observer callback shares the monitor's idle guard. REST marks
        and subscription arming stay off-owner, and a missed deadline is
        a missed entry, not a queued MARKET or a fresh grid.
        """
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
        from terminal.application.ikigai_box_first_grid import _box_reject
        if (not self._box_impulse_paper_enabled or self.store.is_owned_by_current_thread()
                or self._robot_command_dispatcher is None):
            return _box_reject(rejection, "DISPATCH_GATE_OR_OWNER")
        observer = self._box_impulse_observer
        if observer is None or self._box_impulse_coverage_ready is None:
            return _box_reject(rejection, "DISPATCH_OBSERVER_OR_COVERAGE_UNBOUND")
        receipt = observer.get_box_recent(record)
        if receipt is None:
            return _box_reject(rejection, "DISPATCH_RECEIPT_LOST")
        metric, flow = receipt.absorption.observation, receipt.print_transition
        if metric.adverse_quote_break:
            return _box_reject(rejection, "DISPATCH_ADVERSE_QUOTE_BREAK")
        if not metric.repeated_recovery_observed:
            return _box_reject(rejection, "DISPATCH_NO_REPEATED_RECOVERY")
        if not (flow.buy_wave_accelerating if metric.direction == "LONG"
                else flow.sell_wave_accelerating):
            return _box_reject(rejection, "DISPATCH_NO_DIRECTIONAL_ACCELERATION")
        deadline = receipt.end_ms + RECENT_BOX_MAX_AGE_MS
        if not observer.pin_box_recent_for_entry(record):
            return _box_reject(rejection, "DISPATCH_PIN_REFUSED")
        symbol = record.symbol.value
        armed = False
        dispatch_started = False
        result = None
        try:
            marks = self._prepare_autopilot_daily_marks()
            if observer.get_pinned_box_recent(record) is None:
                return _box_reject(rejection, "DISPATCH_PIN_AFTER_MARKS_LOST")
            if not self._arm_robot_entry_coverage(symbol):
                return _box_reject(rejection, "DISPATCH_ARM_REFUSED")
            armed = True
            # A new full book is not immediately READY. Wait only within the
            # original certificate lifetime, off the serialized owner.
            while int(time.time() * 1000) <= deadline:
                if observer.get_pinned_box_recent(record) is None:
                    return _box_reject(rejection, "DISPATCH_PIN_AFTER_ARM_LOST")
                if self._box_impulse_coverage_ready(symbol) is True:
                    book = self._streamed_book(record.symbol)
                    if book is not None and book.health is BookHealth.READY:
                        break
                time.sleep(0.02)
            else:
                return _box_reject(rejection, "DISPATCH_COVERAGE_DEADLINE")
            dispatch_started = True
            result = self._dispatch_robot_command(lambda owner: owner._robot_commit_box_impulse_entry(
                record, ready_epoch, marks, rejection=rejection,
            ))
            dispatch_started = False  # definitive result, not an ambiguous owner failure
            return result
        finally:
            if result is None and not dispatch_started:
                observer.release_box_entry_pin()
                if armed:
                    self._release_robot_entry_coverage(symbol)
            # If dispatch raised, never retire a potentially committed arm.
            # The existing expiry fence and orphan-arm proof handle recovery.

    def _robot_commit_box_impulse_entry(self, record, ready_epoch, marks, *, rejection=None):
        """Serialized PAPER owner only, no network requests or coverage mutation."""
        from terminal.application.ikigai_box_first_grid import commit_box_impulse_entry, _box_reject
        if (not self._box_impulse_paper_enabled or self._box_impulse_observer is None
                or self._box_impulse_coverage_ready is None
                or self._shadow_protection_health() is not True):
            return _box_reject(rejection, "OWNER_GATE_OR_PROTECTION")
        instrument = self._instrument_provider(record.symbol.value)
        if (instrument.symbol != record.symbol.value or instrument.category is not Category.LINEAR
                or instrument.status != "Trading"):
            return _box_reject(rejection, "OWNER_INSTRUMENT_UNPROVEN")

        def coverage_ready(symbol):
            return (self._box_impulse_coverage_ready(symbol) is True
                    and self._shadow_protection_health() is True)

        return commit_box_impulse_entry(
            self.store, candidate_id=record.candidate_id,
            expected_revision=record.state_revision, expected_ready_version=ready_epoch,
            get_receipt=self._box_impulse_observer.get_pinned_box_recent,
            get_book=lambda symbol: self._streamed_book(Symbol(symbol)),
            instrument=instrument, coverage_ready=coverage_ready,
            daily_marks=lambda: marks, clock_ms=lambda: int(time.time() * 1000),
            max_book_age_ms=DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS, rejection=rejection,
        )

    def _dispatch_triangle_impulse_entry(self, record, ready_epoch):
        return self._dispatch_boundary_impulse_entry(record, ready_epoch, wedge=False)

    def _dispatch_wedge_impulse_entry(self, record, ready_epoch):
        return self._dispatch_boundary_impulse_entry(record, ready_epoch, wedge=True)

    def _dispatch_l_shape_impulse_entry(self, record, ready_epoch):
        return self._dispatch_boundary_impulse_entry(record, ready_epoch, wedge=False, l_shape=True)

    def _dispatch_mirror_impulse_entry(self, record, ready_epoch):
        return self._dispatch_boundary_impulse_entry(record, ready_epoch, wedge=False, mirror=True)

    def _dispatch_head_shoulders_impulse_entry(self, record, ready_epoch):
        return self._dispatch_boundary_impulse_entry(
            record, ready_epoch, wedge=False, head_shoulders=True)

    def _dispatch_boundary_impulse_entry(self, record, ready_epoch, *, wedge, l_shape=False,
                                         mirror=False, head_shoulders=False):
        """Report a definitive refusal only after the existing cleanup."""
        rejection: list[str] = []
        result = self._dispatch_boundary_impulse_entry_once(
            record, ready_epoch, wedge=wedge, l_shape=l_shape, mirror=mirror,
            head_shoulders=head_shoulders, rejection=rejection,
        )
        if result is None:
            LOGGER.info("ROBOT_BOUNDARY_ENTRY_REJECT reason=%s%s",
                        rejection[0] if rejection else "OWNER_RESULT_NONE",
                        f" coverage_operand={rejection[1]}" if len(rejection) > 1 else "")
        return result

    def _dispatch_boundary_impulse_entry_once(self, record, ready_epoch, *, wedge, l_shape=False,
                                              mirror=False, head_shoulders=False, rejection):
        """Same bounded off-owner promotion, marks and serialized entry as Box."""
        from terminal.market_data.passive_box_replay import RECENT_BOX_MAX_AGE_MS
        from terminal.application.ikigai_box_first_grid import _box_reject
        observer = self._triangle_impulse_observer
        if (observer is None or self._box_impulse_coverage_ready is None
                or self.store.is_owned_by_current_thread()
                or self._robot_command_dispatcher is None
                or record.trading_account_id != self._paper_account_id):
            return _box_reject(rejection, "DISPATCH_GATE_OR_OWNER")
        pin = (observer.pin_head_shoulders_recent_for_entry if head_shoulders else
               observer.pin_mirror_recent_for_entry if mirror else observer.pin_l_shape_recent_for_entry if l_shape else
               observer.pin_wedge_recent_for_entry if wedge else observer.pin_triangle_recent_for_entry)
        get_receipt = (observer.get_pinned_head_shoulders_recent if head_shoulders else
                       observer.get_pinned_mirror_recent if mirror else observer.get_pinned_l_shape_recent if l_shape else
                       observer.get_pinned_wedge_recent if wedge else observer.get_pinned_triangle_recent)
        release_pin = (observer.release_head_shoulders_entry_pin if head_shoulders else
                       observer.release_mirror_entry_pin if mirror else observer.release_l_shape_entry_pin if l_shape else
                       observer.release_wedge_entry_pin if wedge else observer.release_triangle_entry_pin)
        if not pin(record):
            return _box_reject(rejection, "DISPATCH_PIN_REFUSED")
        symbol = record.symbol.value
        armed = dispatch_started = False
        result = None
        try:
            receipt = get_receipt(record)
            if receipt is None:
                return _box_reject(rejection, "DISPATCH_RECEIPT_LOST")
            deadline = receipt.end_ms + RECENT_BOX_MAX_AGE_MS
            marks = self._prepare_autopilot_daily_marks()
            instrument = self._instrument_provider(symbol)
            if get_receipt(record) is None:
                return _box_reject(rejection, "DISPATCH_PIN_AFTER_MARKS_LOST")
            if not self._arm_robot_entry_coverage(symbol):
                return _box_reject(rejection, "DISPATCH_ARM_REFUSED")
            armed = True
            while int(time.time() * 1000) <= deadline:
                if get_receipt(record) is None:
                    return _box_reject(rejection, "DISPATCH_PIN_AFTER_ARM_LOST")
                if (self._box_impulse_coverage_ready(symbol) is True
                        and self._shadow_protection_health() is True):
                    book = self._streamed_book(record.symbol)
                    if book is not None and book.health is BookHealth.READY:
                        break
                time.sleep(0.02)
            else:
                return _box_reject(rejection, "DISPATCH_COVERAGE_DEADLINE")
            prepared = None
            hs_candles = None
            if head_shoulders:
                # The existing H&S lifecycle monitor already loads authoritative
                # M5 evidence. Never start a second REST fetch inside the
                # short native receipt lifetime. Missing proof stays fail-closed.
                peek = getattr(self.robot_catchup_evidence, "peek_head_shoulders", None)
                if not callable(peek):
                    return _box_reject(rejection, "DISPATCH_HS_FRESHNESS_UNAVAILABLE")
                try:
                    hs_candles = peek(symbol, record.signal_snapshot)
                except Exception:
                    return _box_reject(rejection, "DISPATCH_HS_FRESHNESS_UNAVAILABLE")
                if hs_candles is None:
                    return _box_reject(rejection, "DISPATCH_HS_FRESHNESS_UNAVAILABLE")
                if get_receipt(record) is None or int(time.time() * 1000) > deadline:
                    return _box_reject(rejection, "DISPATCH_HS_FRESHNESS_DEADLINE")
            if mirror:
                # The established MIRROR campaign replay may read candles;
                # prepare off-owner before the bounded atomic transaction.
                from robot_entry_limit import build_mirror_impulse_limit_research, RobotEntryLimitError
                try:
                    current_receipt = get_receipt(record)
                    quote = build_mirror_impulse_limit_research(
                        record, current_receipt, book, tick_size=instrument.tick_size,
                        now_ms=int(time.time() * 1000),
                        max_book_age_ms=DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS)
                    prepared = self._robot_breakout_monitor.prepare_mirror_impulse_campaign(record, quote)
                except RobotEntryLimitError:
                    return _box_reject(rejection, "DISPATCH_MIRROR_QUOTE_REFUSED")
                if prepared is None or get_receipt(record) != current_receipt or int(time.time() * 1000) > deadline:
                    return _box_reject(rejection, "DISPATCH_MIRROR_CAMPAIGN_OR_SOURCE")
            prepared_portfolio = getattr(observer, "_prepared_native_portfolio", None)
            if prepared_portfolio is None:
                return _box_reject(rejection, "DISPATCH_PORTFOLIO_UNAVAILABLE")

            def dispatch(operation):
                def invoke(owner):
                    with prepared_portfolio.bind(owner.store):
                        return operation(owner)
                return self._dispatch_robot_command(invoke)

            dispatch_started = True
            if head_shoulders:
                result = dispatch(
                    lambda owner: owner._robot_commit_head_shoulders_impulse_entry(
                        record, ready_epoch, marks, instrument, hs_candles=hs_candles,
                        rejection=rejection))
            elif mirror:
                result = dispatch(
                    lambda owner: owner._robot_commit_mirror_impulse_entry(
                        record, ready_epoch, marks, instrument, prepared_campaign=prepared,
                        rejection=rejection))
            else:
                result = dispatch(
                    lambda owner: (owner._robot_commit_l_shape_impulse_entry if l_shape else
                                   owner._robot_commit_wedge_impulse_entry if wedge
                                   else owner._robot_commit_triangle_impulse_entry)(
                        record, ready_epoch, marks, instrument, rejection=rejection))
            dispatch_started = False
            return result
        finally:
            if result is None and not dispatch_started:
                release_pin()
                if armed:
                    self._release_robot_entry_coverage(symbol)
            # Keep committed/uncertain ownership and its original deadline.
            # Coverage resync adopts the durable order or retires an orphan arm.

    def _robot_commit_triangle_impulse_entry(self, record, ready_epoch, marks, instrument, *, rejection=None):
        return self._robot_commit_boundary_impulse_entry(record, ready_epoch, marks, instrument, wedge=False, rejection=rejection)

    def _robot_commit_wedge_impulse_entry(self, record, ready_epoch, marks, instrument, *, rejection=None):
        return self._robot_commit_boundary_impulse_entry(record, ready_epoch, marks, instrument, wedge=True, rejection=rejection)

    def _robot_commit_l_shape_impulse_entry(self, record, ready_epoch, marks, instrument, *, rejection=None):
        return self._robot_commit_boundary_impulse_entry(
            record, ready_epoch, marks, instrument, wedge=False, l_shape=True, rejection=rejection)

    def _robot_commit_mirror_impulse_entry(self, record, ready_epoch, marks, instrument, *, prepared_campaign, rejection=None):
        return self._robot_commit_boundary_impulse_entry(
            record, ready_epoch, marks, instrument, wedge=False, mirror=True,
            prepared_campaign=prepared_campaign, rejection=rejection)

    def _robot_commit_head_shoulders_impulse_entry(self, record, ready_epoch, marks, instrument, *,
                                                   hs_candles=None, rejection=None):
        return self._robot_commit_boundary_impulse_entry(
            record, ready_epoch, marks, instrument, wedge=False, head_shoulders=True,
            hs_candles=hs_candles, rejection=rejection)

    def _robot_commit_boundary_impulse_entry(self, record, ready_epoch, marks, instrument, *, wedge,
                                            l_shape=False, mirror=False, head_shoulders=False,
                                            prepared_campaign=None, hs_candles=None, rejection=None):
        """Serialized PAPER owner: same PreTradeGuard and durable LIMIT creator.

        Instrument and marks must already be prepared off-owner. No REST,
        subscription mutation, or direct exchange transport in Admission.
        """
        from terminal.application.triangle_impulse_entry import (
            commit_triangle_impulse_entry, commit_wedge_impulse_entry, commit_l_shape_impulse_entry,
            commit_mirror_impulse_entry, commit_head_shoulders_impulse_entry,
        )

        from terminal.application.ikigai_box_first_grid import _box_reject

        observer = getattr(self, "_triangle_impulse_observer", None)
        coverage = self._box_impulse_coverage_ready
        if (self._account_id != self._paper_account_id or observer is None
                or coverage is None or self._shadow_protection_health() is not True
                or instrument.symbol != record.symbol.value
                or instrument.category is not Category.LINEAR or instrument.status != "Trading"):
            return _box_reject(rejection, "OWNER_GATE_OR_INSTRUMENT")
        hs_frontier = None
        if head_shoulders:
            stamp = int(time.time() * 1000)
            try:
                current = self.store.get_robot_candidate(record.candidate_id)
                if current != record or hs_candles is None:
                    return _box_reject(rejection, "OWNER_HS_FRESHNESS_UNAVAILABLE")
                if pattern_freshness.pattern_candidate_fresh(
                        current.signal_snapshot, hs_candles, now_ms=stamp) is not True:
                    return _box_reject(rejection, "OWNER_HS_FORMATION_TERMINAL")
                hs_frontier = stamp // 300000
            except Exception:
                return _box_reject(rejection, "OWNER_HS_FRESHNESS_UNAVAILABLE")
        context = PaperCommandContextProvider(
            store=self.store, account_id=self._paper_account_id, instrument=instrument,
        )
        commit = (commit_head_shoulders_impulse_entry if head_shoulders else
                  commit_mirror_impulse_entry if mirror else commit_l_shape_impulse_entry if l_shape else
                  commit_wedge_impulse_entry if wedge else commit_triangle_impulse_entry)
        coverage_operand = None
        capture_detail = rejection is not None and not rejection

        def coverage_ready(symbol):
            nonlocal coverage_operand
            # Observe the actual existing short-circuit evaluation. No extra
            # coverage/health sample, logging, or I/O on the owner thread.
            if head_shoulders and int(time.time() * 1000) // 300000 != hs_frontier:
                coverage_operand = "HS_CLOSED_FRONTIER_CHANGED"
                return False
            if coverage(symbol) is not True:
                coverage_operand = "SYMBOL_COVERAGE_NOT_TRUE"
                return False
            if self._shadow_protection_health() is not True:
                coverage_operand = "PROTECTION_HEALTH_NOT_TRUE"
                return False
            return True

        result = commit(
            self.store, candidate_id=record.candidate_id,
            expected_revision=record.state_revision, expected_ready_version=ready_epoch,
            get_pinned_receipt=(observer.get_pinned_head_shoulders_recent if head_shoulders else
                                observer.get_pinned_mirror_recent if mirror else observer.get_pinned_l_shape_recent if l_shape else
                                observer.get_pinned_wedge_recent if wedge
                                else observer.get_pinned_triangle_recent),
            get_book=lambda symbol: self._streamed_book(Symbol(symbol)),
            coverage_ready=coverage_ready,
            tick_size=instrument.tick_size, daily_marks=lambda: marks,
            clock_ms=lambda: int(time.time() * 1000),
            create_entry=lambda request: self._create_limit(
                request, context, robot_entry=True, admission_transaction=True),
            max_book_age_ms=DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS, rejection=rejection,
            **({"prepared_campaign": prepared_campaign} if mirror else {}),
        )
        if (result is None and capture_detail and rejection
                and rejection[0] in ("COMMIT_RESERVATION_COVERAGE",
                                     "COMMIT_RESERVATION_COVERAGE_CHANGED")
                and coverage_operand is not None):
            rejection.append(coverage_operand)
        return result

    def _dispatch_robot_match_symbol(self, symbol: str) -> int:
        return self._dispatch_robot_command(lambda runtime: runtime.robot_match_symbol(symbol))

    def _dispatch_robot_market_book(self, symbol: str):
        """Read-only market evidence for the Robot monitor.

        Read on the calling (monitor) thread, never routed through the
        serialized owner: a provider REST fallback must not hold the owner.
        On the owner itself only an already-streamed book is used.
        """
        normalized = Symbol(symbol.strip().upper())
        streamed = self._streamed_book(normalized)
        if streamed is not None or self.store.is_owned_by_current_thread():
            return streamed
        return self._book_provider.get_book(normalized)

    def _dispatch_robot_market_preflight(self, request, identity):
        return self._dispatch_robot_command(
            lambda runtime: runtime._robot_api.market_preflight(request, identity=identity)
        )

    def _dispatch_robot_market_submit(self, request, identity):
        evidence = self._dispatch_robot_market_book(request.symbol)
        return self._dispatch_robot_command(
            lambda runtime: runtime._submit_robot_market_on_owner(request, identity, evidence)
        )

    def _submit_robot_market_on_owner(self, request, identity, evidence):
        """Guard new owned Box catch-up exposure on the actual execution book."""
        book = self._robot_execution_book(request.symbol, evidence)
        action_id = request.client_action_id.value
        # The action namespace selects the stricter path; it is NOT ownership
        # proof. The background monitor also submits durable emergency EXIT-0
        # through this port; distinguish it by exact intent and EXIT ownership.
        if (action_id.startswith("box-market-")
                or (len(action_id) == 32 and all(ch in "0123456789abcdef" for ch in action_id))):
            from terminal.domain.states import CommandState

            command = self.store.get_command(identity.command_id)
            # Preserve the canonical stable-identity result for commands which
            # TradingApplication cannot dispatch again. An exact durable fill
            # also cannot acquire new exposure under its immutable execution id.
            may_dispatch = command is None or command.current_state in (
                CommandState.ADMITTED, CommandState.SUBMITTING,
            )
            settled_fill = None if command is None else self.store.get_execution(
                ExecutionDedupKey(self._paper_account_id, Category.LINEAR,
                                  ExecutionId(f"paper-exec-{identity.order_link_id}"))
            )
            already_filled = (settled_fill is not None
                              and settled_fill.order_id.value == f"paper-order-{identity.order_link_id}"
                              and settled_fill.symbol.value == request.symbol
                              and settled_fill.side is request.side)
            if may_dispatch and not already_filled:
                try:
                    valid = (
                        self._box_emergency_market_exit_valid(request, identity)
                        or self._box_catchup_market_entry_valid(request, identity, book)
                    )
                except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
                    valid = False
                if not valid:
                    return CommandResult(
                        action_id, CommandResultStatus.BLOCKED,
                        "BOX_CATCHUP_MARKET_STOP_UNPROVEN",
                        "Box entry ownership or executable STOP boundary is not proven",
                        command_id=command.command_id.value if command is not None else None,
                        reconciliation_required=command is not None,
                    )
        return self._robot_api.market(request, identity=identity, market_book=book)

    def _box_emergency_market_exit_valid(self, request, identity):
        """Recognize only the exact durable, owned emergency EXIT-0."""
        account = self._paper_account_id
        symbol = Symbol(request.symbol)
        matches = []
        for candidate in self.store.load_active_robot_candidates_for_symbol(account, symbol):
            execution = (candidate.robot_state or {}).get("execution") or {}
            raw = execution.get("box_emergency_close_intent")
            if isinstance(raw, Mapping) and raw.get("command_id") == identity.command_id.value:
                matches.append((candidate, restore_box_market_plan(raw)))
        if len(matches) != 1:
            return False
        candidate, plan = matches[0]
        source_id = candidate.signal_snapshot.get("source_box_candidate_id")
        if not isinstance(source_id, str) or not source_id:
            return False
        source = self.store.get_robot_candidate(source_id)
        if (source is None or source.status != "BOX_PLAN_ONLY"
                or source.trading_account_id != account or source.symbol != symbol
                or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                or candidate.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                or plan.slot != 0 or plan.identity != identity or plan.request != request
                or plan.order_id.value != f"paper-order-{identity.order_link_id}"):
            return False
        digest = hashlib.sha256(
            f"box-emergency-close\0{source_id}".encode("utf-8")
        ).hexdigest()[:32]
        direction = (source.signal_snapshot.get("identity") or {}).get("direction")
        if (direction not in ("LONG", "SHORT")
                or request.client_action_id.value != f"box-market-{digest}"
                or request.side is not (OrderSide.SELL if direction == "LONG" else OrderSide.BUY)):
            return False
        owners = self.store.load_box_order_ownership(source_id)
        if len([o for o in owners if o.role == "EXIT" and o.slot == 0
                and o.order_id == plan.order_id]) != 1:
            return False
        proof = self.store.prove_box_owned_position(source_id)
        return proof.remaining_quantity > 0 and plan.quantity == proof.remaining_quantity

    def _box_catchup_market_entry_valid(self, request, identity, book):
        """Prove the exact durable ENTRY slot, not a prefix or stale monitor plan."""
        symbol = Symbol(request.symbol)
        account = self._paper_account_id
        runtime = self.store.get_robot_runtime_state(account)
        if (runtime is None or runtime.mode != ROBOT_RUNNING
                or runtime.recovery_status != READY
                or self.store.robot_symbol_quarantine_candidate_ids(account, symbol)):
            return False
        candidates = []
        order_id = f"paper-order-{identity.order_link_id}"
        for candidate in self.store.load_active_robot_candidates_for_symbol(account, symbol):
            state = candidate.robot_state or {}
            execution = state.get("execution") or {}
            if (candidate.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                    or state.get("phase") != "BOX_ENTRY_READY"
                    or execution.get("entry_mode") != "BOX_CATCHUP"):
                continue
            catchup = execution.get("box_catchup") or {}
            for raw in catchup.get("market_intents", ()):
                if isinstance(raw, Mapping) and raw.get("command_id") == identity.command_id.value:
                    candidates.append((candidate, execution, catchup, restore_box_market_plan(raw)))
        if len(candidates) != 1:
            return False
        candidate, execution, catchup, plan = candidates[0]
        source_id = candidate.signal_snapshot.get("source_box_candidate_id")
        if (not isinstance(source_id, str) or not source_id
                or execution.get("source_box_candidate_id") != source_id
                or (candidate.robot_state or {}).get("source_box_candidate_id") not in (None, source_id)
                or not execution.get("box_ownership_ready")
                or plan.slot not in (1, 2, 3, 4)
                or plan.slot not in catchup.get("market_slots", ())
                or plan.identity != identity or plan.request != request
                or plan.order_id.value != order_id
                or order_id not in execution.get("market_order_ids", ())):
            return False
        source = self.store.get_robot_candidate(source_id)
        if (source is None or source.status != "BOX_PLAN_ONLY"
                or source.trading_account_id != account or source.symbol != symbol
                or source.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                or source.signal_snapshot.get("plan") != candidate.signal_snapshot.get("plan")):
            return False
        digest = hashlib.sha256(
            f"box-catchup-market\0{source_id}\0{plan.slot}".encode("utf-8")
        ).hexdigest()[:32]
        if (request.client_action_id.value != f"box-market-{digest}"
                or plan.quantity != Decimal(str(source.signal_snapshot["plan"]["limit_quantities"][plan.slot - 1]))):
            return False
        owners = self.store.load_box_order_ownership(source_id)
        if len([o for o in owners if o.role == "ENTRY" and o.slot == plan.slot
                and o.order_id.value == order_id]) != 1:
            return False
        proof = self.store.prove_box_owned_position(source_id)
        if (proof.entry_quantity > 0 and proof.remaining_quantity == 0
                or proof.entry_by_slot[plan.slot - 1] != 0):
            return False
        self._market_executor.validate_book(symbol, book)
        side, price_valid = self._box_catchup_entry_book_valid(candidate, symbol, book)
        return request.side is side and price_valid

    def _owner_emergency_close_path(
        self, event_book: NormalizedOrderBook | None = None,
    ) -> EmergencyClosePath:
        """In-place close callbacks for owner-thread Box monitors (initial STOP refused).

        Never routed through the owner queue (that would deadlock) and never the
        provider's REST fallback: the current streamed book, else the immutable
        event book the caller already holds. Failures become a non-COMPLETED
        result so the monitor keeps its durable RECONCILIATION_REQUIRED fence.
        """
        def market_book(symbol: str) -> NormalizedOrderBook | None:
            return self._robot_execution_book(symbol, event_book)

        def preflight(request, identity):
            try:
                return self._robot_api.market_preflight(request, identity=identity)
            except Exception as error:
                print(f"[ROBOT OWNER EMERGENCY CLOSE] preflight unavailable symbol={request.symbol}: {error}")
                return SimpleNamespace(admitted=False, normalized_quantity=None)

        def submit(request, identity):
            try:
                return self._robot_api.market(
                    request, identity=identity, market_book=market_book(request.symbol),
                )
            except Exception as error:
                print(f"[ROBOT OWNER EMERGENCY CLOSE] submit unavailable symbol={request.symbol}: {error}")
                return CommandResult(
                    request.client_action_id.value, CommandResultStatus.UNAVAILABLE,
                    "owner_emergency_close_unavailable", str(error),
                )

        return EmergencyClosePath(market_book, preflight, submit)

    def _robot_execution_book(
        self, symbol: str, evidence: NormalizedOrderBook | None = None,
    ) -> NormalizedOrderBook | None:
        """Owner-thread execution evidence for a Robot PAPER Market command.

        The current already-streamed book, else the immutable ``evidence`` the
        caller read off the owner thread. Never the provider's REST fallback;
        None makes TradingApplication fail before any command is persisted.
        """
        normalized = Symbol(symbol.strip().upper())
        book = self._streamed_book(normalized)
        if evidence is not None and evidence.symbol == normalized:
            if book is None:
                return evidence
            # A retained stream snapshot may be older than the handler's
            # independently fetched execution evidence. Keep fresh stream
            # precedence, but never discard a valid fallback for a stale book.
            try:
                self._market_executor.validate_book(normalized, book)
            except (RuntimeError, ValueError):
                try:
                    self._market_executor.validate_book(normalized, evidence)
                except (RuntimeError, ValueError):
                    pass  # Original executor will reject invalid evidence.
                else:
                    return evidence
        return book

    @property
    def _account_id(self) -> TradingAccountId:
        """Immutable PAPER persistence identity, independent of active session authority."""
        return self._paper_account_id

    def start_scanner(self) -> ScannerRuntimeStateRecord:
        return self._scanner_control.start_scanner()

    def pause_scanner(self) -> ScannerRuntimeStateRecord:
        return self._scanner_control.pause_scanner()

    def resume_scanner(self) -> ScannerRuntimeStateRecord:
        return self._scanner_control.resume_scanner()

    def stop_scanner(self) -> ScannerRuntimeStateRecord:
        return self._scanner_control.stop_scanner()

    def scanner_status(self) -> ScannerRuntimeStateRecord:
        return self._scanner_control.status()

    def scanner_worker_quiescent(self) -> bool:
        return self._scanner_control.worker_quiescent()

    def robot_admission_ready(self) -> bool:
        """Return durable Robot startup admission; never infer readiness locally."""
        return self._robot_recovery.admission_ready()

    def robot_shutdown_idle_guard(self):
        # Acquire on the HTTP thread: a busy monitor may itself be waiting on this owner.
        return self._robot_breakout_monitor.shutdown_idle_guard()

    def robot_runtime_state(self):
        return self.store.get_robot_runtime_state(self._paper_account_id)

    def paper_shutdown_blocker(self) -> str | None:
        # Called on the existing PAPER owner thread, with no external I/O.
        return self.store.paper_shutdown_blocker(self._paper_account_id)

    def robot_start(self):
        return start_robot_in_store(
            self.store,
            coordinator_factory=lambda: self._robot_recovery,
            clock_ms=lambda: int(time.time() * 1000),
        )

    def robot_resume(self):
        return resume_robot_in_store(self.store, clock_ms=lambda: int(time.time() * 1000))

    def account_catalog(self) -> dict[str, object]:
        return self._account_manager.catalog_projection()

    def mode_account_preferences(self) -> dict[str, str | None]:
        """Read independent display selections; never change trading authority."""
        store = self._mode_account_preference_store
        if store is None:
            raise RuntimeError("mode_account_preferences_unavailable")
        return {
            mode: (selected.value if (selected := store.load(mode)) is not None else None)
            for mode in ("TERMINAL", "AUTOPILOT")
        }

    def save_mode_account_preference(self, mode: str, account_id_text: str) -> dict[str, str]:
        """Persist only a known eligible selection; Robot remains PAPER-owned."""
        if mode not in ("TERMINAL", "AUTOPILOT"):
            raise ValueError("unsupported_account_mode")
        if mode == "AUTOPILOT" and account_id_text != self._paper_account_id.value:
            raise RuntimeError("autopilot_account_not_supported")
        account_id = TradingAccountId(account_id_text)
        account = self._account_manager.account(account_id)
        if not self._account_manager.is_activation_eligible(account_id):
            raise RuntimeError("account_activation_not_ready")
        if account.provider is TradingAccountProvider.BYBIT:
            if self._live_account_store is None:
                raise RuntimeError("live_account_snapshot_unavailable")
            snapshot = self._live_account_store.get(account_id_text)
            if (
                snapshot is None
                or snapshot.environment != account.environment.value
                or snapshot.read_only != (account.status is TradingAccountStatus.READ_ONLY)
            ):
                raise RuntimeError("live_account_snapshot_unavailable")
        store = self._mode_account_preference_store
        if store is None:
            raise RuntimeError("mode_account_preferences_unavailable")
        store.save(mode, account_id)
        return {"mode": mode, "account_id": account_id.value}

    def _stored_bybit_account(self, account_id: str) -> StoredBybitAccount:
        for stored in self._stored_bybit_accounts:
            if hmac.compare_digest(stored.id, account_id):
                return stored
        raise LookupError("stored Bybit account is unavailable")

    def refresh_live_account(self, account_id: str) -> dict[str, object]:
        if self._live_account_reconciler is None:
            raise RuntimeError("live_account_reconciliation_unavailable")
        snapshot = self._live_account_reconciler.refresh(account_id)
        self._live_market.recover_unresolved(TradingAccountId(account_id))
        if self._live_execution is not None:
            self._live_execution.recover_unresolved(TradingAccountId(account_id))
        return snapshot

    def live_account_summary(self, account_id: str) -> dict[str, object] | None:
        if self._live_account_reconciler is None:
            raise RuntimeError("live_account_reconciliation_unavailable")
        return self._live_account_reconciler.summary(account_id)

    def activate_account(
        self,
        account_id_text: str,
        expected_active_account_id_text: str,
        expected_session_generation: int,
    ) -> dict[str, object]:
        account_id = TradingAccountId(account_id_text)
        expected_token = AccountSessionToken(
            TradingAccountId(expected_active_account_id_text),
            expected_session_generation,
        )
        if self._account_manager.session_token != expected_token:
            raise RuntimeError("stale_account_session")
        target = self._account_manager.account(account_id)
        if not self._account_manager.is_activation_eligible(account_id):
            raise RuntimeError("account_activation_not_ready")
        if target.provider is TradingAccountProvider.BYBIT:
            if self._live_account_store is None:
                raise RuntimeError("live_account_snapshot_unavailable")
            snapshot = self._live_account_store.get(account_id_text)
            if (
                snapshot is None
                or snapshot.environment != target.environment.value
                or snapshot.read_only != (target.status is TradingAccountStatus.READ_ONLY)
            ):
                raise RuntimeError("live_account_snapshot_unavailable")
        if self._active_account_preference_store is not None:
            self._active_account_preference_store.save(account_id)
        token = self._account_manager.activate_if_current(account_id, expected_token)
        return {
            "active_account_id": token.active_account_id.value,
            "session_generation": token.generation,
            "status": target.status.value,
        }

    def _restore_preferred_account(self) -> None:
        store = self._active_account_preference_store
        if store is None:
            return
        try:
            preferred = store.load()
            if preferred is None:
                LOGGER.info("account_restore no_preference path=%s active=paper", store.path)
                return
            LOGGER.info(
                "account_restore preference_loaded account_id=%s path=%s",
                preferred.value, store.path,
            )
            if preferred == self._paper_account_id:
                LOGGER.info("account_restore paper_preference active=paper generation=1")
                return
            target = self._account_manager.account(preferred)
            if target.provider is not TradingAccountProvider.BYBIT:
                LOGGER.warning("account_restore fallback=paper reason=preferred_provider_not_bybit")
                return
            if self._live_account_reconciler is None:
                LOGGER.warning("account_restore fallback=paper reason=reconciliation_unavailable")
                return
            LOGGER.info("account_restore reconnect_started account_id=%s", preferred.value)
            snapshot = self._live_account_reconciler.refresh(preferred.value)
            LOGGER.info(
                "account_restore snapshot_ready account_id=%s status=%s refresh_generation=%s",
                preferred.value, snapshot["status"], snapshot["refresh_generation"],
            )
            current_token = self._account_manager.session_token
            activated = self.activate_account(
                preferred.value,
                current_token.active_account_id.value,
                current_token.generation,
            )
            LOGGER.info(
                "account_restore activation_success account_id=%s status=%s session_generation=%s",
                preferred.value, activated["status"], activated["session_generation"],
            )
        except (ActiveAccountPreferenceError, LookupError, RuntimeError) as exc:
            # Startup restoration is best effort and fail-closed: PAPER remains authority.
            LOGGER.warning(
                "account_restore fallback=paper reason=%s",
                str(exc) or type(exc).__name__,
            )
            return

    def workspace_account_projection(self, symbol: str) -> dict[str, object]:
        account = self._account_manager.active_account
        token = self._account_manager.session_token
        envelope: dict[str, object] = {
            "account_id": account.id.value,
            "provider": account.provider.value,
            "environment": account.environment.value,
            "status": account.status.value,
            "session_generation": token.generation,
            "read_only": False,
            "capabilities": {
                "market": account.provider is TradingAccountProvider.PAPER,
                "limit": account.provider is TradingAccountProvider.PAPER,
                "stop": account.provider is TradingAccountProvider.PAPER,
                "take": account.provider is TradingAccountProvider.PAPER,
                "full_close": account.provider is TradingAccountProvider.PAPER,
            },
        }
        if account.provider is TradingAccountProvider.PAPER:
            state = self.paper_state(symbol)
            positions = to_primitive(self.open_positions()).get("positions", [])
            return {
                **envelope,
                "projection_generation": state["state_revision"],
                "wallet_balance_usdt": state["equity_usdt"],
                "total_equity_usdt": state["equity_usdt"],
                "available_balance_usdt": state["equity_usdt"],
                "positions": positions,
                "orders": state["active_limit_orders"],
                "paper_state": state,
            }
        if self._live_account_store is None:
            raise RuntimeError("live_account_snapshot_unavailable")
        snapshot = self._live_account_store.get(account.id.value)
        if snapshot is None or snapshot.environment != account.environment.value:
            raise RuntimeError("live_account_snapshot_unavailable")
        one_wv, positions = _live_working_volume_projection(
            snapshot.wallet_balance_usdt, snapshot.positions,
        )
        return {
            **envelope,
            "read_only": snapshot.read_only,
            "capabilities": {
                "market": bool(
                    not snapshot.read_only
                    and account.environment is TradingAccountEnvironment.MAINNET
                    and account.status is TradingAccountStatus.READY
                    and self._live_market_mutations_enabled
                    and self._live_mainnet_authorized
                ),
                "limit": bool(
                    not snapshot.read_only and account.environment is TradingAccountEnvironment.MAINNET
                    and account.status is TradingAccountStatus.READY
                    and self._live_limit_mutations_enabled and self._live_mainnet_authorized
                ),
                "stop": bool(
                    not snapshot.read_only and account.environment is TradingAccountEnvironment.MAINNET
                    and account.status is TradingAccountStatus.READY
                    and self._live_protection_mutations_enabled and self._live_mainnet_authorized
                ),
                "take": bool(
                    not snapshot.read_only and account.environment is TradingAccountEnvironment.MAINNET
                    and account.status is TradingAccountStatus.READY
                    and self._live_protection_mutations_enabled and self._live_mainnet_authorized
                ),
                "full_close": bool(
                    not snapshot.read_only
                    and account.environment is TradingAccountEnvironment.MAINNET
                    and account.status is TradingAccountStatus.READY
                    and self._live_full_close_mutations_enabled and self._live_mainnet_authorized
                ),
            },
            "projection_generation": snapshot.refresh_generation,
            "wallet_balance_usdt": str(snapshot.wallet_balance_usdt),
            "total_equity_usdt": str(snapshot.total_equity_usdt),
            "available_balance_usdt": str(snapshot.available_balance_usdt),
            "one_wv_usdt": str(one_wv) if one_wv is not None else None,
            "positions": positions,
            "orders": list(snapshot.orders),
            "paper_state": None,
            "balance_source_fields": {
                "wallet_balance_usdt": "result.list[0].totalWalletBalance",
                "total_equity_usdt": "result.list[0].totalEquity",
                "available_balance_usdt": "result.list[0].totalAvailableBalance",
                "account_type": "UNIFIED",
                "unit": "USD",
            },
            "balance_provenance": dict(snapshot.balance_provenance or {}),
            "working_volume_source_fields": {
                "one_wv_usdt": "wallet_balance_usdt * 0.05, rounded down to 1 USDT",
                "engaged_notional_usdt": "abs(position.size * position.average_entry)",
                "engaged_wv": "engaged_notional_usdt / one_wv_usdt",
            },
        }

    def require_paper_mutations(self) -> None:
        active = self._account_manager.active_account
        if not (
            active.provider is TradingAccountProvider.PAPER
            and active.environment is TradingAccountEnvironment.PAPER
            and active.status is TradingAccountStatus.READY
        ):
            raise RuntimeError("live_mutations_disabled")

    def _fence_flat_robot_ledger_after_paper_execution(self, symbol: Symbol | str) -> None:
        """Hold admission if a filled PAPER mutation left Robot trade ownership stale.

        This is a common PAPER execution postcondition, not a Terminal/UI
        lifecycle hook. It never closes a trade, guesses exit economics or
        dispatches another order. Reconciliation must prove the exit separately.
        """
        normalized = symbol if isinstance(symbol, Symbol) else Symbol(symbol)
        trade = self.store.get_open_robot_trade_for_symbol(self._paper_account_id, normalized)
        if trade is None:
            return
        position = self.store.get_position_projection(PositionKey(
            self._paper_account_id, Category.LINEAR, normalized, 0,
        ))
        if (
            position is None or position.side is not PositionSide.FLAT
            or position.quantity.value != 0
        ):
            return
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        if state is None or state.mode != ROBOT_RUNNING:
            return
        if state.recovery_status in {RECONCILIATION_REQUIRED, RECONCILING}:
            return
        self.store.update_robot_runtime_state(
            self._paper_account_id,
            mode=ROBOT_RUNNING, recovery_status=RECONCILIATION_REQUIRED,
            reason=(
                "FLAT_ROBOT_TRADE_LEDGER_UNRESOLVED "
                f"symbol={normalized.value} trade_id={trade.trade_id}"
            ),
            expected_version=state.version,
            updated_at_ms=max(int(time.time() * 1000), state.updated_at_ms),
        )

    def market(self, request, *, evidence: NormalizedOrderBook | None = None):
        """Manual PAPER Market; all outcomes use the canonical PAPER owner.

        A confirmed net FLAT with an OPEN Robot trade holds admission, rather
        than pretending that the Robot trade was finalized by this execution.
        """
        self.require_paper_mutations()
        # Manual PAPER entry cannot adopt an unresolved Robot-owned symbol.
        # Existing Robot protection and explicit full_close use their separate
        # recovery paths; this gate only blocks a new manual Market mutation.
        normalized = (
            request.symbol if isinstance(request.symbol, Symbol)
            else Symbol(request.symbol.strip().upper())
        )
        if self.store.robot_symbol_quarantine_candidate_ids(
            self._paper_account_id, normalized,
        ):
            return CommandResult(
                request.client_action_id.value, CommandResultStatus.BLOCKED,
                "robot_symbol_quarantined",
                "unresolved Robot emergency/protection ownership on this symbol",
            )
        result = self.api.market(
            request, market_book=self._robot_execution_book(request.symbol, evidence),
        )
        self._fence_flat_robot_ledger_after_paper_execution(request.symbol)
        return result

    def _robot_market(self, request, *, evidence: NormalizedOrderBook | None = None):
        return self._robot_api.market(
            request, market_book=self._robot_execution_book(request.symbol, evidence),
        )

    def live_market(self, request: LiveMarketCommandRequest):
        return self._live_market.submit(request)

    def live_execute(self, account_id: str, session_generation: int, client_action_id: str, operation):
        if self._live_execution is None:
            raise RuntimeError("live_parity_unavailable")
        try:
            mutation_scope = operation(_LiveOperationScopeProbe())
        except Exception as exc:
            raise RuntimeError("live_parity_unavailable") from exc
        if mutation_scope == "protection":
            return self._live_execution.execute_protection(
                account_id, session_generation, client_action_id, operation,
            )
        if mutation_scope == "full_close":
            return self._live_execution.execute_full_close(
                account_id, session_generation, client_action_id, operation,
            )
        raise RuntimeError("live_parity_unavailable")

    def live_limit_create(self, account_id: str, session_generation: int, request):
        if self._live_execution is None:
            raise RuntimeError("live_parity_unavailable")
        return self._live_execution.execute_limit_create(account_id, session_generation, request)

    def live_limit_amend(self, account_id: str, session_generation: int, request):
        if self._live_execution is None:
            raise RuntimeError("live_parity_unavailable")
        return self._live_execution.execute_limit_amend(account_id, session_generation, request)

    def live_limit_cancel(self, account_id: str, session_generation: int, request):
        if self._live_execution is None:
            raise RuntimeError("live_parity_unavailable")
        return self._live_execution.execute_limit_cancel(account_id, session_generation, request)

    def live_limit_acceptance_diagnostics(self):
        return self._live_limit_admin.diagnostics()

    def arm_live_limit_acceptance(self, **values):
        return self._live_limit_admin.arm(**values)

    def revoke_live_limit_acceptance(self, **values):
        return self._live_limit_admin.revoke(**values)

    def _is_stored_account_writable(self, account_id: TradingAccountId) -> bool:
        stored = self._stored_bybit_account(account_id.value)
        return stored.environment == TradingAccountEnvironment.MAINNET.value and not stored.read_only

    def full_close(self, request, *, evidence: NormalizedOrderBook | None = None):
        self.require_paper_mutations()
        result = self.api.full_close(
            request, market_book=self._robot_execution_book(request.symbol, evidence),
        )
        self._fence_flat_robot_ledger_after_paper_execution(request.symbol)
        return result

    def manual_open_symbols(self) -> tuple[str, ...]:
        """Symbols of open PAPER positions, in close_all's order (cheap owner read)."""
        return tuple(
            position.position_key.symbol.value
            for position in self.store.load_open_position_projections(self._account_id)
        )

    def _robot_full_close(
        self, request, *, evidence: NormalizedOrderBook | None = None,
        identity: CommandIdentityCandidate | None = None,
    ):
        return self._robot_api.full_close(
            request, market_book=self._robot_execution_book(request.symbol, evidence),
            **({"identity": identity} if identity is not None else {}),
        )

    def add_bybit_account(self, display_name: str, api_key: str, api_secret: str) -> dict[str, object]:
        if not self._credential_store or not self._account_validator:
            raise RuntimeError("account_provisioning_unavailable")
        if not all(isinstance(value, str) and value.strip() for value in (display_name, api_key, api_secret)):
            raise ValueError("invalid_account_payload")
        display_name, api_key, api_secret = display_name.strip(), api_key.strip(), api_secret.strip()
        for stored in self._stored_bybit_accounts:
            if hmac.compare_digest(stored.api_key, api_key) and hmac.compare_digest(stored.api_secret, api_secret):
                if self._live_account_reconciler is not None:
                    try:
                        self.refresh_live_account(stored.id)
                    except LiveAccountReconciliationError:
                        pass
                return self._account_setup_result(stored.id, created=False)
        validated = self._account_validator.validate(BybitCredentials(api_key, api_secret))
        account_id = f"bybit-{uuid4().hex}"
        stored = StoredBybitAccount(
            account_id, display_name, validated.environment, api_key, api_secret,
            validated.read_only,
        )
        updated = (*self._stored_bybit_accounts, stored)
        self._credential_store.save(updated)
        self._account_manager.register_inactive(TradingAccount(
            TradingAccountId(account_id), display_name, TradingAccountProvider.BYBIT,
            TradingAccountEnvironment(validated.environment),
            TradingAccountStatus.DISCONNECTED,
        ))
        self._stored_bybit_accounts.append(stored)
        if self._live_account_reconciler is not None:
            try:
                self.refresh_live_account(account_id)
            except LiveAccountReconciliationError:
                pass
        return self._account_setup_result(account_id, created=True)

    def _account_setup_result(self, account_id_text: str, *, created: bool) -> dict[str, object]:
        account = self._account_manager.account(TradingAccountId(account_id_text))
        return {
            "account_id": account.id.value,
            "created": created,
            "account": {
                "id": account.id.value,
                "display_name": account.display_name,
                "provider": account.provider.value,
                "environment": account.environment.value,
                "status": account.status.value,
            },
        }

    def process_orderbook_update(self, notified_book_update_id: str) -> int:
        if not notified_book_update_id:
            raise ValueError("book_update_id must be non-empty")
        active_account = self._account_manager.active_account
        if not (
            active_account.id == self._paper_account_id
            and active_account.provider is TradingAccountProvider.PAPER
            and active_account.environment is TradingAccountEnvironment.PAPER
            and active_account.status is TradingAccountStatus.READY
        ):
            return 0
        notified_symbol = notified_book_update_id.split(":", 1)[0].strip().upper()
        if not notified_symbol:
            return 0
        current_update = self._book_provider.get_current_book_update(Symbol(notified_symbol))
        if current_update is None:
            return 0
        book_update_id, book = current_update
        if book_update_id == self._last_processed_book_update_id:
            return 0

        # Claim the authoritative snapshot before applying its orders. A queued
        # duplicate therefore cannot replay fills if one order raises midway.
        self._last_processed_book_update_id = book_update_id
        return self._match_symbol(book.symbol, book, book_update_id, self._context)

    def robot_match_symbol(self, symbol: str) -> int:
        """Match Robot-owned resting PAPER limit fills and stop/take protection
        for ``symbol``, independent of the Workspace UI's selected account and
        of which symbol the UI currently has live-streamed.

        Matches against the already-streamed book (Workspace buffer or the
        Robot entry/protection coverage context armed before the LIMIT was
        created), so a Robot candidate never depends on the operator viewing
        its symbol. Runs on the serialized owner, so it never falls back to
        provider REST: without a streamed book nothing matches now, and the
        coverage feed's own ordered events match the LIMIT instead.
        """
        normalized = Symbol(symbol.strip().upper())
        book = self._streamed_book(normalized)
        if book is None:
            return 0
        match_event_id = f"robot:{normalized.value}:{int(book.received_at_ms)}"
        return self._match_symbol(normalized, book, match_event_id, self._robot_context)

    def _match_limits_only(
        self,
        symbol: Symbol,
        book: NormalizedOrderBook,
        match_event_id: str,
        *,
        allowed_order_ids: set[str] | None = None,
    ) -> int:
        """Apply one immutable book event to resting PAPER LIMITs only.

        P0.4 uses this narrow helper before Robot ownership/protection
        finalization so the event-driven path never invokes the older generic
        PAPER protection close in ``_match_symbol``.
        """
        applied = 0
        fenced_entry_ids: frozenset[str] | None = None
        # Reuse the canonical entry-link traversal even when research is OFF.
        observed_entries = {} if self._account_id == self._paper_account_id else None
        active_orders = self.store.load_active_paper_limits(self._account_id, symbol)
        # An old manual or Box LIMIT can outlive a Robot close quarantine.
        # No LIMIT is intrinsically reduce-only: even an owned Box EXIT could
        # reverse the net position if an earlier STOP/EXIT-0 has succeeded with
        # its receipt still UNKNOWN. Only canonical protection and explicit
        # full_close paths can advance this symbol while it is quarantined.
        quarantined = bool(active_orders) and bool(
            self.store.robot_symbol_quarantine_candidate_ids(self._paper_account_id, symbol)
        )
        for order in active_orders:
            if allowed_order_ids is not None and order.order_id.value not in allowed_order_ids:
                continue
            if quarantined:
                continue
            if fenced_entry_ids is None:
                fenced_entry_ids = self._robot_entry_limit_ids_fenced_by_admission(
                    symbol, active_orders,
                    event_received_at_ms=book.received_at_ms, event_book=book,
                    **({"observed_entries": observed_entries} if observed_entries is not None else {}),
                )
            if order.order_id.value in fenced_entry_ids:
                continue
            linked = observed_entries.get(order.order_id.value) if observed_entries is not None else None
            if (order.filled_quantity == 0 and linked is not None
                    and (linked == "AMBIGUOUS_MIRROR" or
                         linked.signal_snapshot.get("pattern") == "MIRROR")):
                position = self.store.get_position_projection(
                    PositionKey(self._account_id, Category.LINEAR, symbol, 0)
                )
                if position is None or (position.side is PositionSide.FLAT and position.quantity.value == 0):
                    classification = "UNKNOWN"
                    if linked != "AMBIGUOUS_MIRROR":
                        try:
                            classification = prefill_classification(
                                linked, order, book,
                                instrument=self._instrument_provider(symbol.value),
                                now_ms=int(time.time() * 1000),
                            )
                        except Exception:
                            # Unavailable instrument evidence is not permission to fill.
                            pass
                    if classification in {"CROSS", "UNKNOWN"}:
                        self._observe_mirror_prefill_wait(linked, order, book, classification)
                        continue
            result = self._limit_executor.execute(
                order=order, book=book, match_event_id=match_event_id,
            )
            if result is not None and result.apply_result is ExecutionApplyResult.APPLIED:
                applied += 1
                if (observed_entries is not None and linked != "AMBIGUOUS_MIRROR"
                        and getattr(self, "_mirror_liquidity_observation", False)):
                    self._observe_mirror_first_fill(
                        observed_entries.get(order.order_id.value), order, book, result, match_event_id,
                    )
        return applied

    def _observe_mirror_prefill_wait(self, candidate, order, book, classification) -> None:
        """Best effort, bounded per-order/reason evidence, not a prevented fill count."""
        try:
            # No synchronous IO, no dependence on observer opt-in or writer availability.
            # Only a book with an apparently marketable entry-side quote is sampled.
            levels = book.asks if order.side is OrderSide.BUY else book.bids
            if not levels:
                return
            quote = levels[0].price.value
            if not (quote <= order.price if order.side is OrderSide.BUY else quote >= order.price):
                return
            key = (order.order_id.value, classification)
            seen = getattr(self, "_mirror_prefill_wait_seen", None)
            if seen is None:
                seen = self._mirror_prefill_wait_seen = {}
            if key in seen:
                return
            seen[key] = None
            if len(seen) > 256:
                seen.pop(next(iter(seen)))
            candidate_id = None if candidate == "AMBIGUOUS_MIRROR" else candidate.candidate_id
            symbol, received_at_ms = order.symbol.value, book.received_at_ms
            directory = self._robot_incident_dir / "liquidity_shield"
            facts = {"order_id": order.order_id.value, "classification": classification,
                     "marketable_quote_observed": True, "fill_counterfactual_proven": False}
            def write():
                record_robot_incident(
                    incident_type="MIRROR_LIQUIDITY_PREFILL_WAIT", stage="first_entry_wait",
                    reason_code=classification, symbol=symbol, pattern="MIRROR",
                    candidate_id=candidate_id, facts=facts, incident_dir=directory,
                    timestamp_ms=received_at_ms,
                )
            submit = (getattr(self, "_mirror_liquidity_diagnostic_submit", None)
                      or _MIRROR_LIQUIDITY_RESEARCH_WRITER.submit)
            submit(write)
        except Exception:
            pass

    def _observe_mirror_first_fill(self, candidate, order, book, result, match_event_id) -> None:
        """Best effort only; never await diagnostics or change a trading result."""
        try:
            facts = first_fill_receipt(candidate, order, book, result, match_event_id)
            if facts is None:
                return
            candidate_id = candidate.candidate_id
            symbol = order.symbol.value
            directory = self._robot_incident_dir / "liquidity_shield"
            def write():
                if not record_robot_incident(
                    incident_type="MIRROR_LIQUIDITY_OBSERVATION",
                    stage="first_entry_fill", reason_code=facts["classification"],
                    symbol=symbol, pattern="MIRROR", candidate_id=candidate_id,
                    facts=facts, incident_dir=directory,
                    timestamp_ms=facts["executed_at_ms"],
                ):
                    raise RuntimeError("liquidity observation write failed")
            submit = (getattr(self, "_mirror_liquidity_diagnostic_submit", None)
                      or _MIRROR_LIQUIDITY_RESEARCH_WRITER.submit)
            submit(write)
        except Exception:
            # Missing receipts are UNKNOWN when joined to the execution denominator.
            pass

    def _robot_linked_entry_limits(
        self, symbol: Symbol, *, observed_entries: dict | None = None,
    ) -> dict[str, object]:
        """ENTRY LIMIT id -> admission stamp, for live Robot candidates on ``symbol``.

        The stamp is the runtime-state version in which the monitor last
        re-evaluated the candidate's resting ENTRY (``entry_admission_version``).
        """
        linked: dict[str, object] = {}

        def note_owner(key, candidate):
            if observed_entries is None:
                return
            if key not in observed_entries:
                observed_entries[key] = candidate
                return
            previous = observed_entries[key]
            if (previous == "AMBIGUOUS_MIRROR"
                    or candidate.signal_snapshot.get("pattern") == "MIRROR"
                    or (previous is not None and previous.signal_snapshot.get("pattern") == "MIRROR")):
                observed_entries[key] = "AMBIGUOUS_MIRROR"
            else:
                observed_entries[key] = None

        for candidate in self.store.load_active_robot_candidates_for_symbol(
            self._paper_account_id, symbol,
        ):
            if candidate.robot_state is None:
                continue
            phase = candidate.robot_state.get("phase")
            execution = candidate.robot_state.get("execution") or {}
            stamp = execution.get("entry_admission_version")
            if ((getattr(candidate, "signal_snapshot", None) or {}).get("pattern") in TRIANGLE_PATTERNS
                    or phase in ("WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY")):
                if (candidate.status == "APPROVED" and (phase, execution.get("entry_mode")) in (
                        ("HEAD_SHOULDERS_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_LIMIT_V1"),
                        ("TRIANGLE_IMPULSE_ENTRY", "TRIANGLE_IMPULSE_LIMIT_V1"),
                        ("WEDGE_IMPULSE_ENTRY", "WEDGE_IMPULSE_LIMIT_V1"),
                        ("L_SHAPE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_LIMIT_V1"),
                        ("MIRROR_IMPULSE_ENTRY", "MIRROR_IMPULSE_LIMIT_V1"))):
                    order_id = execution.get("limit_order_id")
                    if isinstance(order_id, str) and order_id:
                        linked[order_id] = stamp
                        note_owner(order_id, candidate)
                continue
            if candidate.status == "APPROVED" and (
                phase == "RETEST_DETECTED"
                or (phase in ("WAITING_RETEST", "L_SHAPE_WAITING_RETEST")
                    and execution.get("entry_mode") == "IMPULSE_EARLY_LIMIT")
            ):
                order_id = execution.get("limit_order_id")
                if isinstance(order_id, str) and order_id.strip():
                    linked[order_id.strip()] = stamp
                    note_owner(order_id.strip(), candidate)
                continue
            if (
                phase != "BOX_ENTRY_READY"
                or candidate.signal_snapshot.get("pattern") != "IKIGAI_BOX"
            ):
                continue
            source_id = execution.get("source_box_candidate_id")
            if not isinstance(source_id, str) or not source_id.strip():
                source_id = candidate.robot_state.get("source_box_candidate_id")
            ownership = (
                self.store.load_box_order_ownership(source_id.strip())
                if isinstance(source_id, str) and source_id.strip()
                else ()
            )
            if ownership:
                for owner in ownership:
                    if owner.role == "ENTRY":
                        linked[owner.order_id.value] = stamp
                        note_owner(owner.order_id.value, candidate)
                continue
            # Pre-OFR-5 Box candidates linked their entry LIMIT ids directly
            # (same fallback as robot_protection_coverage_roles()).
            raw_order_ids = execution.get("limit_order_ids")
            if isinstance(raw_order_ids, (tuple, list)):
                for item in raw_order_ids:
                    if isinstance(item, str):
                        linked[item] = stamp
                        note_owner(item, candidate)
        return linked

    def _box_catchup_entry_book_valid(self, candidate, symbol, event_book):
        """Same frozen/armed STOP boundary for legacy LIMIT and MARKET entries."""
        candidate_state = candidate.robot_state or {}
        plan = candidate.signal_snapshot["plan"]
        direction = plan["direction"]
        stop = Decimal(str(plan["stop_price"]))
        if (direction not in ("LONG", "SHORT")
                or direction != candidate_state.get("direction")
                or not stop.is_finite() or stop <= 0):
            raise ValueError("invalid Box STOP")
        long = direction == "LONG"
        side = OrderSide.BUY if long else OrderSide.SELL
        key = PositionKey(self._paper_account_id, Category.LINEAR, symbol, 0)
        position = self.store.get_position_projection(key)
        if position is not None and position.side is not PositionSide.FLAT:
            protection = self.store.get_protection_projection(key)
            trade = self.store.get_open_robot_trade_for_symbol(
                self._paper_account_id, symbol)
            if (position.side is not (PositionSide.LONG if long else PositionSide.SHORT)
                    or protection is None or protection.status != "confirmed_active"
                    or protection.pending_command_id is not None
                    or protection.stop_loss is None):
                raise ValueError("existing Box STOP unproven")
            armed = protection.stop_loss
            if not armed.is_finite() or armed <= 0:
                raise ValueError("invalid armed Box STOP")
            stop = max(stop, armed) if long else min(stop, armed)
            if trade is not None:
                if (trade.candidate_id != candidate.candidate_id
                        or trade.direction != direction
                        or not trade.stop_price.is_finite() or trade.stop_price <= 0):
                    raise ValueError("existing Box trade STOP unproven")
                stop = (max(stop, trade.stop_price) if long
                        else min(stop, trade.stop_price))
        if (not isinstance(event_book, NormalizedOrderBook)
                or event_book.symbol != symbol or event_book.health is not BookHealth.READY):
            raise ValueError("Box match book unproven")
        # Do not add exposure on an event that already qualifies
        # the existing STOP engine, even if the entry quote is
        # still on the valid side of STOP because of the spread.
        # Missing/crossed opposite quotes cannot prove safe entry.
        if (not event_book.bids or not event_book.asks
                or event_book.bids[0].price.value >= event_book.asks[0].price.value):
            raise ValueError("Box two-sided match book unproven")
        exit_quote = (event_book.bids[0].price.value if long
                      else event_book.asks[0].price.value)
        stop_crossed = _robot_protection_crossing_leg(
            PositionSide.LONG if long else PositionSide.SHORT,
            stop, None, exit_quote,
        ) == "STOP"
        levels = event_book.asks if long else event_book.bids
        price_valid = not stop_crossed and all(
            level.price.value > stop if long else level.price.value < stop
            for level in levels
        )
        return side, price_valid

    def _robot_entry_limit_ids_fenced_by_admission(
        self, symbol: Symbol, active_orders, *, event_received_at_ms: int | None = None,
        observed_entries: dict | None = None,
        event_book: NormalizedOrderBook | None = None,
    ) -> frozenset[str]:
        """Robot ENTRY LIMIT ids that must not fill on this book event (#608).

        A Robot ENTRY is an active LIMIT recorded in ``robot_entry_orders`` (origin
        written with the LIMIT) or linked by a live Robot candidate. It fills only
        when all of these hold, otherwise it is fenced (fail-closed):

        * admission is (ROBOT_RUNNING, READY) now;
        * a live APPROVED/OPEN candidate owns it (no lost link, terminal
          candidate or failed cancel);
        * it belongs to the current admission epoch, robot_runtime_state.version:
          it was created in that version, or the monitor re-evaluated it in that
          version (``entry_admission_version``). Restart recovery, start from
          STOPPED, resume and every fence change the version, so an ENTRY from an
          earlier epoch -- or of unknown epoch (LEGACY) -- needs a fresh
          confirmation. No wall-clock time is involved.

        EXIT/TAKE LIMITs, STOP/TAKE protection and non-Robot LIMITs are never listed.
        """
        robot_entries = self.store.load_active_robot_entry_orders(self._account_id, symbol)
        linked = self._robot_linked_entry_limits(
            symbol, **({"observed_entries": observed_entries} if observed_entries is not None else {}),
        )
        if not robot_entries and not linked:
            return frozenset()
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        ready = (
            state is not None and state.mode == ROBOT_RUNNING and state.recovery_status == READY
        )
        # An admission epoch does not override durable symbol isolation.
        # Query only for otherwise-ready Robot entries; protection/EXIT orders
        # never pass through this fence.
        if ready and self.store.robot_symbol_quarantine_candidate_ids(
            self._paper_account_id, symbol,
        ):
            ready = False
        fenced: set[str] = set()
        # An old marketable impulse GTC is NOT a live momentum entry.
        # Admission and a candidate link alone must never reauthorize
        # price matching after the source wave's quote lifetime.
        stale_impulse_ids: set[str] = set()
        from terminal.application.ikigai_box_first_grid import (
            BOX_IMPULSE_LIMIT_MODE, box_impulse_entry_window_valid,
            box_impulse_event_price_valid,
        )
        active_by_id = {order.order_id.value: order for order in active_orders}
        for candidate in self.store.load_active_robot_candidates_for_symbol(
            self._paper_account_id, symbol,
        ):
            candidate_state = candidate.robot_state or {}
            execution = candidate_state.get("execution") or {}
            if not isinstance(execution, Mapping):
                continue
            if ((getattr(candidate, "signal_snapshot", None) or {}).get("pattern") in TRIANGLE_PATTERNS
                    or candidate_state.get("phase") in ("WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY")
                    or execution.get("entry_mode") in ("WEDGE_IMPULSE_LIMIT_V1", "L_SHAPE_IMPULSE_LIMIT_V1", "MIRROR_IMPULSE_LIMIT_V1", "HEAD_SHOULDERS_IMPULSE_LIMIT_V1")):
                from terminal.application.triangle_impulse_entry import (
                    triangle_impulse_entry_window_valid, wedge_impulse_entry_window_valid,
                    l_shape_impulse_entry_window_valid, mirror_impulse_entry_window_valid,
                    head_shoulders_impulse_entry_window_valid,
                )
                head_shoulders = (candidate_state.get("phase") == "HEAD_SHOULDERS_IMPULSE_ENTRY"
                                  or execution.get("entry_mode") == "HEAD_SHOULDERS_IMPULSE_LIMIT_V1")
                wedge = execution.get("entry_mode") == "WEDGE_IMPULSE_LIMIT_V1"
                l_shape = execution.get("entry_mode") == "L_SHAPE_IMPULSE_LIMIT_V1"
                mirror = execution.get("entry_mode") == "MIRROR_IMPULSE_LIMIT_V1"
                window_valid = (head_shoulders_impulse_entry_window_valid if head_shoulders else
                                mirror_impulse_entry_window_valid if mirror else l_shape_impulse_entry_window_valid if l_shape else
                                wedge_impulse_entry_window_valid if wedge else triangle_impulse_entry_window_valid)
                order_id = execution.get("limit_order_id")
                order = active_by_id.get(order_id)
                if order is not None:
                    observer = getattr(self, "_triangle_impulse_observer", None)
                    coverage = getattr(self, "_box_impulse_coverage_ready", None)
                    now = int(time.time() * 1000)
                    try:
                        intent = execution["head_shoulders_impulse_intent" if head_shoulders else
                                           "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                                           "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
                        owned = self.store.get_robot_paper_limit_by_create_action(
                            self._paper_account_id, symbol, intent["client_action_id"])
                        valid = (
                            ready and owned == order
                            and robot_entries.get(order_id) == (symbol, state.version)
                            # New closed M5 evidence has not been certified by
                            # this intent. Never extend the old source proof.
                            and (not head_shoulders or now // 300000 == intent["decision_ms"] // 300000)
                            and window_valid(
                                candidate, order, ready_version=state.version,
                                event_ms=event_received_at_ms, now_ms=now)
                            and callable(coverage) and coverage(symbol.value) is True
                            and self._shadow_protection_health() is True
                            and observer is not None
                            and (observer.head_shoulders_impulse_event_valid if head_shoulders else
                                 observer.mirror_impulse_event_valid if mirror else observer.l_shape_impulse_event_valid if l_shape else
                                 observer.wedge_impulse_event_valid if wedge else observer.triangle_impulse_event_valid)(
                                candidate, event_book, ready_version=state.version, now_ms=now)
                        )
                    except Exception:
                        valid = False
                    if not valid:
                        stale_impulse_ids.add(order_id)
                continue
            if (execution.get("entry_mode") == "BOX_CATCHUP"
                    and self._account_id == self._paper_account_id
                    and candidate_state.get("phase") == "BOX_ENTRY_READY"
                    and candidate.signal_snapshot.get("pattern") == "IKIGAI_BOX"):
                # Legacy catch-up LIMITs can improve across the intended STOP
                # on a price gap. Do not acquire exposure that cannot be
                # protected. Only the exact owned ENTRY orders are fenced;
                # the ordinary admission and protective exit paths still run.
                source_id = execution.get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    source_id = candidate_state.get("source_box_candidate_id")
                owners = (self.store.load_box_order_ownership(source_id.strip())
                          if isinstance(source_id, str) and source_id.strip() else ())
                entry_ids = {o.order_id.value for o in owners if o.role == "ENTRY"}
                if not owners:
                    # The older link fallback is not positive ownership proof.
                    declared = execution.get("limit_order_ids")
                    if isinstance(declared, (list, tuple)):
                        fenced.update(item for item in declared
                                      if isinstance(item, str) and item in linked
                                      and item in active_by_id)
                    continue
                entries = [active_by_id[item] for item in entry_ids
                           if item in active_by_id]
                if not entries or not ready:
                    continue
                try:
                    side, price_valid = self._box_catchup_entry_book_valid(
                        candidate, symbol, event_book,
                    )
                    fenced.update(order.order_id.value for order in entries
                                  if order.side is not side or not price_valid)
                except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
                    fenced.update(order.order_id.value for order in entries)
                continue
            if execution.get("entry_mode") == BOX_IMPULSE_LIMIT_MODE:
                # The real owned ENTRY identities, not arbitrary fields in
                # intent, define what this mode may fill. An old epoch or an
                # expired/gapped quote is never revived by generic Admission.
                source_id = candidate.signal_snapshot.get("source_box_candidate_id")
                owners = (self.store.load_box_order_ownership(source_id)
                          if isinstance(source_id, str) else ())
                entries = [o.order_id.value for o in owners if o.role == "ENTRY"]
                declared = execution.get("limit_order_ids")
                declared_ids = (
                    {item for item in declared if isinstance(item, str)}
                    if isinstance(declared, (list, tuple)) else set()
                )
                validator = getattr(self, "_box_impulse_source_current", None)
                try:
                    source_current = callable(validator) and validator(candidate) is True
                except Exception:
                    source_current = False
                for order_id in set(entries) | declared_ids:
                    order = active_by_id.get(order_id)
                    if order is not None and (
                        len(entries) != 1 or set(entries) != declared_ids
                        or not ready or not source_current
                        or not box_impulse_entry_window_valid(
                            candidate, order, ready_version=state.version,
                            event_ms=event_received_at_ms, now_ms=int(time.time() * 1000),
                        )
                        or not box_impulse_event_price_valid(candidate, event_book)
                    ):
                        stale_impulse_ids.add(order_id)
                continue
            if execution.get("entry_mode") != "IMPULSE_EARLY_LIMIT":
                continue
            order_id = execution.get("limit_order_id")
            if not isinstance(order_id, str) or not order_id:
                continue
            intent = execution.get("impulse_entry_intent")
            decision_ms = intent.get("decision_ms") if isinstance(intent, Mapping) else None
            if (type(event_received_at_ms) is not int
                    or type(decision_ms) is not int
                    or event_received_at_ms < decision_ms
                    or event_received_at_ms - decision_ms > IMPULSE_ENTRY_LIMIT_MAX_AGE_MS):
                stale_impulse_ids.add(order_id)
        for order in active_orders:
            order_id = order.order_id.value
            if order_id not in robot_entries and order_id not in linked:
                continue
            if order_id in stale_impulse_ids:
                fenced.add(order_id)
                continue
            created_epoch = robot_entries.get(order_id, (None, None))[1]
            if (
                ready
                and order_id in linked
                and state.version in (created_epoch, linked[order_id])
            ):
                continue
            fenced.add(order_id)
        return frozenset(fenced)

    def _robot_retire_unowned_entry_limits(self) -> tuple[list[str], list[str]]:
        """Cancel Robot ENTRY LIMITs no live candidate owns, through the existing cancel path.

        Returns (cancelled order ids, unresolved markers). A cancel that cannot be
        confirmed is reported so reconciliation stays fail-closed instead of
        leaving the order to fill later.
        """
        cancelled: list[str] = []
        unresolved: list[str] = []
        linked_by_symbol: dict[str, dict[str, object]] = {}
        robot_entries = self.store.load_active_robot_entry_orders(self._account_id)
        for order_id, (symbol, _epoch) in sorted(robot_entries.items()):
            linked = linked_by_symbol.get(symbol.value)
            if linked is None:
                linked = linked_by_symbol[symbol.value] = self._robot_linked_entry_limits(symbol)
            if order_id in linked:
                continue
            digest = hashlib.sha256(f"{order_id}\0sync-unowned-entry".encode("utf-8")).hexdigest()[:32]
            result = self._robot_cancel_limit(PaperLimitCancelRequest(
                ClientActionId(f"robot-sync-unowned-{digest}"), symbol.value, order_id,
            ))
            if result.status == CommandResultStatus.COMPLETED:
                cancelled.append(order_id)
            else:
                unresolved.append(f"unowned-entry-limit:{order_id}")
        return cancelled, unresolved

    def process_robot_market_event(
        self, symbol: str, book: NormalizedOrderBook, *, event_id: str, received_at_ms: int,
    ) -> tuple[tuple[str, ...], PaperProtectionObligationRecord | None]:
        """Process one exact Robot market event on the serialized owner thread.

        P0.4 sequence is intentionally single-pass and reuse-only: match the
        immutable event against resting entry LIMITs, immediately run P0.3's
        fill-only cancel/finalize/protect path, then evaluate the same event
        against the durable Robot protection engine. No periodic monitor tick
        or closed candle is required after authoritative fill observation.
        """
        normalized = Symbol(symbol.strip().upper())
        if book.symbol != normalized:
            raise ValueError("Robot market event symbol does not match book")
        with protection_span("state"):
            owned_limit_ids: set[str] = set()
            for candidate in self.store.load_active_robot_candidates_for_symbol(
                self._paper_account_id, normalized,
            ):
                if candidate.symbol != normalized or candidate.robot_state is None:
                    continue
                execution = candidate.robot_state.get("execution") or {}
                phase = candidate.robot_state.get("phase")
                if ((getattr(candidate, "signal_snapshot", None) or {}).get("pattern") in TRIANGLE_PATTERNS
                        or phase in ("WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY")):
                    if (candidate.status == "APPROVED" and (phase, execution.get("entry_mode")) in (
                            ("HEAD_SHOULDERS_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_LIMIT_V1"),
                            ("TRIANGLE_IMPULSE_ENTRY", "TRIANGLE_IMPULSE_LIMIT_V1"),
                            ("WEDGE_IMPULSE_ENTRY", "WEDGE_IMPULSE_LIMIT_V1"),
                        ("L_SHAPE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_LIMIT_V1"))):
                        order_id = execution.get("limit_order_id")
                        if isinstance(order_id, str) and order_id:
                            owned_limit_ids.add(order_id)
                    continue
                if candidate.status == "APPROVED" and (
                    phase in ("RETEST_DETECTED", "MIRROR_IMPULSE_ENTRY")
                    or (phase in ("WAITING_RETEST", "L_SHAPE_WAITING_RETEST")
                        and execution.get("entry_mode") == "IMPULSE_EARLY_LIMIT")
                ):
                    order_id = execution.get("limit_order_id")
                    # The first MIRROR target touch must terminate an UNFILLED
                    # entry even inside an OPEN candle. Closed-candle checks
                    # alone would let an old resting LIMIT fill after target.
                    # Persist the touch BEFORE cancel: failed cancels must be
                    # retried on every later event, not forgotten on reversal.
                    if candidate.signal_snapshot.get("pattern") == "MIRROR":
                        import robot_l_shape
                        from terminal.market_data.models import BookHealth

                        terms = robot_l_shape.frozen_terms(candidate.signal_snapshot)
                        state = dict(candidate.robot_state)
                        seen_at = state.get("mirror_first_retest_event_ms")
                        if not seen_at and book.health is BookHealth.READY:
                            executable = (book.bids[0].price.value if terms.direction == "LONG"
                                          and book.bids else
                                          book.asks[0].price.value if terms.direction == "SHORT"
                                          and book.asks else None)
                            crossed = (executable is not None and
                                       (executable >= terms.target if terms.direction == "LONG"
                                        else executable <= terms.target))
                            if crossed:
                                seen_at = received_at_ms
                                state["mirror_first_retest_event_ms"] = received_at_ms
                                self.store.save_robot_candidate_state(
                                    candidate.candidate_id, status="APPROVED", robot_state=state,
                                    expected_revision=candidate.state_revision,
                                    updated_at_ms=int(time.time() * 1000),
                                )
                                candidate = self.store.get_robot_candidate(candidate.candidate_id)
                        if seen_at:
                            order = (self.store.get_paper_limit(order_id, self._paper_account_id)
                                     if order_id else None)
                            if order is not None and order.status not in INACTIVE_LIMIT_STATUSES:
                                result = self._robot_cancel_limit(PaperLimitCancelRequest(
                                    ClientActionId("mirror-target-cancel-" + hashlib.sha256(
                                        candidate.candidate_id.encode("utf-8")).hexdigest()[:32]),
                                    normalized.value, order_id,
                                ))
                                if result.status != CommandResultStatus.COMPLETED:
                                    # Stop this event before any resting-entry matcher.
                                    raise RuntimeError("MIRROR target entry cancel could not be proved")
                            if order is not None and order.filled_quantity > 0:
                                # Preserve the filled exposure for existing
                                # Robot finalize/protection; cancel remainder only.
                                continue
                            state = dict(candidate.robot_state)
                            state["phase"] = robot_l_shape.PHASE_INVALIDATED
                            state["last_event"] = robot_l_shape.EVENT_INVALIDATED_TARGET
                            state["invalidated_reason"] = "MIRROR_FIRST_RETEST_BEFORE_FILL"
                            self.store.save_robot_candidate_state(
                                candidate.candidate_id, status="INVALIDATED", robot_state=state,
                                expected_revision=candidate.state_revision,
                                updated_at_ms=int(time.time() * 1000),
                            )
                            continue
                    if order_id:
                        owned_limit_ids.add(order_id)
                    continue
                if (
                    candidate.signal_snapshot.get("pattern") == "IKIGAI_BOX"
                    and candidate.status in {"APPROVED", "OPEN"}
                    and phase == "BOX_ENTRY_READY"
                ):
                    source_id = execution.get("source_box_candidate_id")
                    if not isinstance(source_id, str) or not source_id.strip():
                        source_id = candidate.robot_state.get("source_box_candidate_id")
                    if not isinstance(source_id, str) or not source_id.strip():
                        continue
                    try:
                        self.store.prove_box_owned_position(source_id.strip())
                    except Exception:
                        if self._box_waiting_for_first_ownership(candidate, source_id.strip()):
                            continue  # no orders to match; monitor owns initial baseline
                        self.fence_robot_protection_continuity_loss(
                            normalized.value, "box_ownership_unproven_before_limit_match",
                        )
                        continue
                    for owner in self.store.load_box_order_ownership(source_id.strip()):
                        if owner.role == "EXIT" and owner.slot == 0:
                            continue
                        order = self.store.get_paper_limit(
                            owner.order_id.value, self._paper_account_id,
                        )
                        if order is not None and order.status not in INACTIVE_LIMIT_STATUSES:
                            owned_limit_ids.add(owner.order_id.value)
        with protection_span("limit"):
            matched_fills = self._match_limits_only(
                normalized, book, event_id, allowed_order_ids=owned_limit_ids,
            )
        finalized: tuple[str, ...] = ()
        with protection_span("fill"):
            if matched_fills:
                monitor = RobotBreakoutMonitor(
                    lambda: self.store,
                    self._paper_account_id,
                    get_closed_candle=self._owner_closed_candle,
                    get_admission_catchup_candles=self.robot_catchup_evidence,
                    action_executor=_DirectRobotActionExecutor(self),
                    emergency_close_path=self._owner_emergency_close_path(book),
                    tick_size_provider=lambda item: self._instrument_provider(item).tick_size,
                    clock_ms=lambda: int(time.time() * 1000),
                    incident_dir=self._robot_incident_dir,
                )
                finalized = monitor.process_authoritative_fill(normalized.value)
        with protection_span("protection"):
            obligation = self.evaluate_robot_protection_crossing(
                normalized.value, book, event_id=event_id, received_at_ms=received_at_ms,
            )
        return finalized, obligation

    def fence_robot_protection_continuity_loss(
        self, symbol: str, reason: str,
    ) -> bool:
        """Durably close Robot admission when ordered protection evidence is lost.

        Market-data coverage is part of PAPER protection authority: once even
        one ordered event is known missing, a local STOP/TAKE can no longer be
        assumed to have remained untriggered. The fence is idempotent and
        intentionally independent of Workspace account selection.
        """
        normalized = symbol.strip().upper()
        if not normalized:
            raise ValueError("Robot protection coverage symbol is required")
        noted = self._take_continuity_evidence(normalized)
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        if state is None or state.mode != ROBOT_RUNNING:
            return False
        if state.recovery_status == RECONCILIATION_REQUIRED:
            return True
        fenced = self.store.update_robot_runtime_state(
            self._paper_account_id,
            mode=ROBOT_RUNNING,
            recovery_status=RECONCILIATION_REQUIRED,
            reason=(
                "ROBOT_PROTECTION_COVERAGE_LOST "
                f"symbol={normalized} reason={reason.strip() or 'unknown'}"
            ),
            expected_version=state.version,
            updated_at_ms=int(time.time() * 1000),
        )
        # Only a fence created here, from a normal READY/PAUSED state, may later
        # be released by release_robot_protection_continuity_fence. In-memory on
        # purpose: after a restart the durable fence stays operator-controlled.
        if state.recovery_status in {READY, PAUSED}:
            self._continuity_fence_origin[normalized] = (
                state.recovery_status, fenced.version, fenced.reason,
            )
            self._continuity_recovered.discard(normalized)
        self._record_continuity_fence(normalized, reason, state, fenced, noted)
        return True

    # ---- MDC-DIAG-1: best-effort evidence of the first continuity fence ----------------
    #
    # The durable fence reason lives only in robot_runtime_state.reason and is overwritten
    # by the next transition. The first transition into RECONCILIATION_REQUIRED therefore
    # keeps one bounded in-memory record and hands its incident file to an off-owner writer.
    # Nothing here decides, delays or can fail a fence, a recovery or an EMERGENCY_CLOSE.

    def note_continuity_evidence(self, symbol: str, evidence: Mapping[str, object]) -> None:
        """Owner thread, right before the fence of the same queued task. Memory only."""
        try:
            pending = self.__dict__.setdefault("_continuity_evidence_pending", {})
            pending.setdefault(symbol.strip().upper(), dict(evidence))
        except Exception:
            pass

    def _take_continuity_evidence(self, symbol: str) -> dict[str, object]:
        try:
            return dict(self.__dict__.get("_continuity_evidence_pending", {}).pop(symbol, None) or {})
        except Exception:
            return {}

    def _record_continuity_fence(self, symbol, reason, prior, fenced, noted) -> None:
        try:
            fenced_at_ms = int(time.time() * 1000)
            core = {
                "fence_id": f"continuity-fence-{fenced.version}",
                "fence_symbol": symbol,
                "continuity_reason": reason.strip() or "unknown",
                "prior_recovery_status": prior.recovery_status,
                "fence_version": fenced.version,
                "fenced_at_ms": fenced_at_ms,
                "fenced_at_utc": datetime.fromtimestamp(fenced_at_ms / 1000, timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            }
            extra = {
                str(key): value for key, value in (noted or {}).items()
                if value is None or isinstance(value, (bool, int, float, str))
            }
            record = {**extra, **core}
            self._continuity_fence_evidence = record
            incident_dir = self._robot_incident_dir

            def write() -> None:
                record_robot_incident(
                    incident_type="ROBOT_PROTECTION_CONTINUITY_FENCE",
                    stage="continuity_fence",
                    reason_code="MARKET_DATA_CONTINUITY_FENCE",
                    symbol=symbol,
                    facts=record,
                    selected_recovery_action="FENCE_ROBOT_ADMISSION",
                    incident_dir=incident_dir,
                    timestamp_ms=fenced_at_ms,
                )

            submit = getattr(self, "_diagnostic_submit", None) or _DIAGNOSTICS_WRITER.submit
            submit(write)
        except Exception:
            print("[ROBOT DIAGNOSTIC ERROR] continuity_fence_evidence_failed")

    def _continuity_fence_link(self, reason: str, event_id: str, book) -> dict[str, object]:
        """Facts linking an EMERGENCY_CLOSE to the fence that started its recovery."""
        try:
            fence = getattr(self, "_continuity_fence_evidence", None)
            fence = fence if isinstance(fence, Mapping) else {}
            return {
                "continuity_fence_id": fence.get("fence_id"),
                "continuity_fence_symbol": fence.get("fence_symbol"),
                "continuity_fence_reason": fence.get("continuity_reason"),
                "continuity_fence_at_ms": fence.get("fenced_at_ms"),
                "recovery_reason": reason,
                "recovery_event_id": event_id,
                "recovery_source_generation": getattr(book, "source_generation", None),
            }
        except Exception:
            return {}

    def robot_recovery_evidence_ready(self) -> bool:
        """True if a reconciliation pass can read every closed candle it needs, no fetch.

        Mirrors what ``RobotRecoveryCoordinator`` asks the cache for: the symbols of
        APPROVED candidates that go through the geometry-index provider. With no
        cache (injected plain provider) there is nothing to prepare.
        """
        cache = getattr(self, "robot_closed_candle_cache", None)
        if cache is None:
            return True
        return all(
            cache.peek(symbol) is not None
            for symbol in self._robot_recovery.symbols_needing_geometry_evidence()
        )

    def robot_continuity_release_deferred(self) -> bool:
        """True while a proven coverage-loss fence waits only for candle evidence."""
        return bool(self._continuity_release_deferred)

    def release_robot_protection_continuity_fence(
        self, symbol: str, *, ingress_healthy,
    ) -> bool:
        """Release the barrier raised by one coverage-loss event after proven recovery.

        Call only after recover_robot_protection_continuity_loss(symbol) returned
        True (this symbol has no unprotected or unknown Robot exposure). Releases
        only a fence this process created from READY/PAUSED for that same event
        and left untouched (same durable version and reason); any other
        RECONCILIATION_REQUIRED cause, including one that pre-dates the loss, or
        one from before a restart, is left to the operator. The fence is held
        while any protection ingress is unhealthy, then goes through the same
        evidence-based robot_reconcile and resumes to READY only if it was READY
        before; an owner PAUSE is preserved. Idempotent: no fence, no action.
        """
        normalized = symbol.strip().upper()
        self._continuity_recovered.add(normalized)
        if not ingress_healthy():
            return False
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        if (
            state is None
            or state.mode != ROBOT_RUNNING
            or state.recovery_status != RECONCILIATION_REQUIRED
        ):
            return False
        loss = self.robot_protection_continuity_loss()
        if loss is None:
            return False
        fence_symbol = loss[0]
        origin = self._continuity_fence_origin.get(fence_symbol)
        if (
            origin is None
            or fence_symbol not in self._continuity_recovered
            or (origin[1], origin[2]) != (state.version, state.reason)
        ):
            return False
        prior_status = origin[0]
        # Reconciliation reads each APPROVED candidate's latest closed candle from
        # the cache and never fetches on this owner thread. If that evidence has not
        # been prepared off-owner yet, running it would overwrite this fence's durable
        # reason with "closed candle cache unavailable" and lose the automatic
        # release. Keep the fence exactly as it is and let the coverage manager warm
        # the cache off-owner and retry; admission stays closed meanwhile.
        if not self.robot_recovery_evidence_ready():
            self._continuity_release_deferred.add(fence_symbol)
            return False
        self._continuity_release_deferred.discard(fence_symbol)
        reconciled = self.robot_reconcile()
        if not reconciled.success or reconciled.recovery_status != PAUSED:
            return False
        self._continuity_fence_origin.pop(fence_symbol, None)
        self._continuity_recovered.discard(fence_symbol)
        self._continuity_fence_evidence = None  # MDC-DIAG-1: that fence is over
        if prior_status == PAUSED:
            return True
        resumed = resume_robot_in_store(
            self.store, clock_ms=lambda: int(time.time() * 1000),
        )
        return resumed.mode == ROBOT_RUNNING and resumed.recovery_status == READY

    def recover_robot_protection_continuity_loss(
        self, symbol: str, book: NormalizedOrderBook, *, event_id: str,
        received_at_ms: int, reason: str,
    ) -> bool:
        """Resolve a known Robot protection feed gap on the first fresh snapshot.

        A missed ordered event makes local STOP/TAKE history unknowable. PAPER
        therefore does not infer that protection was safe from the latest price
        alone: admission is fenced, unfilled entry orders are cancelled, any
        already-proven Robot fill is finalized, and an unambiguously owned OPEN
        Robot position exits through the existing durable protection obligation
        machinery with EMERGENCY_CLOSE evidence.

        Returns True only when this symbol has no remaining unprotected or
        unknown Robot exposure. False leaves both the coverage health flag and
        durable Robot admission fence in place for retry or reconciliation.
        """
        normalized = Symbol(symbol.strip().upper())
        if book.symbol != normalized or not book.bids or not book.asks:
            return False
        if (
            book.source_generation is None
            or book.source_sequence is None
            or book.source_update_id is None
            or book.source_event_at_ms is None
        ):
            return False

        source_runtime = self.store.get_robot_runtime_state(self._paper_account_id)
        prior_recovery_status = (
            source_runtime.recovery_status
            if source_runtime is not None and source_runtime.mode == ROBOT_RUNNING
            else None
        )
        self.fence_robot_protection_continuity_loss(normalized.value, reason)

        def finish(recovered: bool) -> bool:
            if not recovered:
                return False
            # Only a continuity fence raised by this pass from a normal
            # RUNNING state may be cleared automatically. A pre-existing
            # RECONCILIATION_REQUIRED fence belongs to some other unresolved
            # ambiguity and must remain operator-controlled.
            if prior_recovery_status not in {READY, PAUSED}:
                return True

            reconciled = self.robot_reconcile()
            if not reconciled.success or reconciled.recovery_status != PAUSED:
                return False

            # Preserve an owner's deliberate PAUSE. READY before the transient
            # continuity loss means admission may reopen only after the same
            # evidence-based reconciliation pass has succeeded globally.
            if prior_recovery_status == PAUSED:
                return True
            resumed = resume_robot_in_store(
                self.store, clock_ms=lambda: int(time.time() * 1000),
            )
            return (
                resumed.mode == ROBOT_RUNNING
                and resumed.recovery_status == READY
            )

        monitor = RobotBreakoutMonitor(
            lambda: self.store,
            self._paper_account_id,
            get_closed_candle=self._owner_closed_candle,
            get_admission_catchup_candles=self.robot_catchup_evidence,
            action_executor=_DirectRobotActionExecutor(self),
            emergency_close_path=self._owner_emergency_close_path(),
            tick_size_provider=lambda item: self._instrument_provider(item).tick_size,
            clock_ms=lambda: int(time.time() * 1000),
            incident_dir=self._robot_incident_dir,
        )
        monitor.process_authoritative_fill(normalized.value)

        for candidate in self.store.load_active_robot_candidate_states(self._paper_account_id):
            if (
                candidate.symbol != normalized
                or candidate.status != "APPROVED"
                or candidate.robot_state is None
            ):
                continue
            execution = candidate.robot_state.get("execution") or {}
            # The active-state projection carries no signal snapshot.
            record = self.store.get_robot_candidate(candidate.candidate_id)
            if record is None:
                return False
            if record.signal_snapshot.get("pattern") == "IKIGAI_BOX":
                source_id = execution.get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    source_id = candidate.robot_state.get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    return False
                for owner in self.store.load_box_order_ownership(source_id.strip()):
                    order = self.store.get_paper_limit(
                        owner.order_id.value, self._paper_account_id,
                    )
                    if order is None or order.status in INACTIVE_LIMIT_STATUSES:
                        continue
                    digest = hashlib.sha256(
                        f"{candidate.candidate_id}\0coverage-loss-cancel\0{owner.order_id.value}".encode("utf-8")
                    ).hexdigest()[:32]
                    result = self._robot_cancel_limit(PaperLimitCancelRequest(
                        ClientActionId(f"robot-coverage-loss-{digest}"),
                        normalized.value,
                        owner.order_id.value,
                    ))
                    if result.status != CommandResultStatus.COMPLETED:
                        return False
                continue

            raw_order_id = execution.get("limit_order_id")
            if not isinstance(raw_order_id, str) or not raw_order_id.strip():
                continue
            order = self.store.get_paper_limit(raw_order_id, self._paper_account_id)
            if (
                order is None
                or order.status in INACTIVE_LIMIT_STATUSES
                or order.filled_quantity > 0
            ):
                continue
            digest = hashlib.sha256(
                f"{candidate.candidate_id}\0coverage-loss-cancel".encode("utf-8")
            ).hexdigest()[:32]
            result = self._robot_cancel_limit(PaperLimitCancelRequest(
                ClientActionId(f"robot-coverage-loss-{digest}"),
                normalized.value,
                raw_order_id,
            ))
            if result.status != CommandResultStatus.COMPLETED:
                return False

        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, normalized,
        )
        position_key = PositionKey(
            self._paper_account_id, Category.LINEAR, normalized, 0,
        )
        position = self.store.get_position_projection(position_key)

        if trade is None:
            return finish(
                position is None
                or position.side is PositionSide.FLAT
                or position.quantity.value == 0
            )

        existing = self.store.get_paper_protection_obligation_for_trade(trade.trade_id)
        if existing is not None and existing.status != "RESOLVED":
            resumed = self._dispatch_paper_protection_obligation(
                existing, now_ms=received_at_ms, recovery_book=book,
            )
            closed = self.store.get_robot_trade(trade.trade_id)
            return finish(
                resumed.status == "RESOLVED"
                and closed is not None
                and closed.exit_time_ms is not None
            )

        expected_side = (
            PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        )
        protection = self.store.get_protection_projection(position_key)
        if trade.pattern == "IKIGAI_BOX":
            candidate = self.store.get_robot_candidate(trade.candidate_id)
            source_id = (
                candidate.signal_snapshot.get("source_box_candidate_id")
                if candidate is not None else None
            )
            if not isinstance(source_id, str) or not source_id.strip():
                return False
            try:
                box_proof = self.store.prove_box_owned_position(source_id.strip())
            except Exception:
                return False
            ownership_ok = (
                position is not None
                and position.side is expected_side
                and box_proof.remaining_quantity > 0
                and position.quantity.value == box_proof.remaining_quantity
            )
        else:
            ownership_ok = (
                trade.entry_quantity is not None
                and trade.entry_quantity > 0
                and trade.entry_position_version is not None
                and position is not None
                and position.side is expected_side
                and position.quantity.value == trade.entry_quantity
                and position.version == trade.entry_position_version
            )
        if not ownership_ok or protection is None:
            return False

        observed_bid = book.bids[0].price.value
        observed_ask = book.asks[0].price.value
        exit_market = (
            observed_bid if expected_side is PositionSide.LONG else observed_ask
        )
        intended_stop_crossed = bool(
            protection.stop_loss is not None
            and (
                exit_market <= protection.stop_loss
                if expected_side is PositionSide.LONG
                else exit_market >= protection.stop_loss
            )
        )
        candidate = self.store.get_robot_candidate(trade.candidate_id)
        snapshot = (
            candidate.signal_snapshot
            if candidate is not None and isinstance(candidate.signal_snapshot, Mapping)
            else {}
        )
        record_robot_incident(
            incident_type="ROBOT_PROTECTION_EMERGENCY_CLOSE",
            stage="protection_recovery",
            reason_code="MARKET_DATA_CONTINUITY_LOST",
            symbol=normalized.value,
            timeframe=snapshot.get("timeframe"),
            pattern=snapshot.get("pattern"),
            candidate_id=trade.candidate_id,
            trade_id=trade.trade_id,
            facts={
                "stop_proven": protection.stop_loss is not None,
                "take_proven": protection.take_profit is not None,
                "market_data_authoritative": False,
                "intended_stop_crossed": intended_stop_crossed,
                "deadline_at_ms": None,
                "age_ms": None,
                "source_received_at_ms": received_at_ms,
                "source_event_at_ms": book.source_event_at_ms,
                **self._continuity_fence_link(reason, event_id, book),
            },
            selected_recovery_action="EMERGENCY_CLOSE",
            incident_dir=self._robot_incident_dir,
            timestamp_ms=received_at_ms,
        )
        obligation, _created = self.store.latch_paper_protection_obligation(
            trade_id=trade.trade_id,
            protection_version=protection.version,
            winning_leg="EMERGENCY_CLOSE",
            trigger_price=exit_market,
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
        resolved = self._dispatch_paper_protection_obligation(
            obligation, now_ms=received_at_ms, recovery_book=book,
        )
        closed = self.store.get_robot_trade(trade.trade_id)
        return finish(
            resolved.status == "RESOLVED"
            and closed is not None
            and closed.exit_time_ms is not None
            and closed.exit_reason == "EMERGENCY_CLOSE"
        )

    def _box_waiting_for_first_ownership(self, candidate, source_id: str) -> bool:
        """An unstarted frozen Box is not a lost protection owner."""
        try:
            state = candidate.robot_state
            if candidate.status != "APPROVED" or not isinstance(state, Mapping):
                return False
            execution = state.get("execution", {})
            if (
                not isinstance(execution, Mapping)
                or set(execution) - {
                    "source_box_candidate_id", "mirror", "last_execution_error",
                    "last_attempt_at_ms", "attempt_count", "paper_candidate_error",
                }
                or state.get("phase") != "BOX_ENTRY_READY"
                or state.get("execution_authorized") is not False
                or candidate.trading_account_id != self._paper_account_id
                or candidate.signal_snapshot.get("source_box_candidate_id") != source_id
                or state.get("source_box_candidate_id") != source_id
                or execution.get("source_box_candidate_id", source_id) != source_id
            ):
                return False
            source = self.store.get_robot_candidate(source_id)
            if (
                source is None
                or source.trading_account_id != self._paper_account_id
                or source.symbol != candidate.symbol
                or source.status != "BOX_PLAN_ONLY"
            ):
                return False
            account, symbol = self._paper_account_id, candidate.symbol
            if (
                self.store.get_robot_trade(f"robot-trade-{candidate.candidate_id}") is not None
                or self.store.get_open_robot_trade_for_symbol(account, symbol)
                or self.store.get_protection_projection(
                    PositionKey(account, Category.LINEAR, symbol, 0)
                ) is not None
                or any(item.symbol == symbol for item in
                       self.store.load_unresolved_paper_protection_obligations(account))
                or self.store.load_commands_for_symbol_since(account, symbol, source.updated_at_ms)
            ):
                return False
            # Existing strict proof: missing baseline, no ownership, no working
            # orders, no commands in flight, no new fills, and FLAT exposure.
            return self.store.prove_box_never_started_flat(source_id)
        except Exception:
            return False

    def _match_symbol(
        self,
        symbol: Symbol,
        book,
        match_event_id: str,
        context_provider: "PaperCommandContextProvider",
    ) -> int:
        if any(c.status in {"APPROVED", "OPEN"}
               and (c.robot_state or {}).get("phase") in ("TRIANGLE_IMPULSE_ENTRY", "WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY")
               for c in self.store.load_active_robot_candidates_for_symbol(self._paper_account_id, symbol)):
            # Use only the ordered Robot event pipeline, never the older
            # generic matcher/protection close for an owned Triangle.
            finalized, obligation = self.process_robot_market_event(
                symbol.value, book, event_id=match_event_id, received_at_ms=book.received_at_ms)
            return len(finalized) + int(obligation is not None)
        box_candidates = tuple(
            candidate
            for candidate in self.store.load_robot_candidates_for_symbol(
                self._paper_account_id, symbol,
            )
            if (
                candidate.status in {"APPROVED", "OPEN"}
                and candidate.robot_state is not None
                and candidate.robot_state.get("phase") == "BOX_ENTRY_READY"
                and candidate.signal_snapshot.get("pattern") == "IKIGAI_BOX"
            )
        )
        if box_candidates:
            if len(box_candidates) != 1:
                self.fence_robot_protection_continuity_loss(
                    symbol.value, "ambiguous_box_owners_in_match_fallback",
                )
                return 0
            candidate = box_candidates[0]
            execution = candidate.robot_state.get("execution") or {}
            source_id = execution.get("source_box_candidate_id")
            if not isinstance(source_id, str) or not source_id.strip():
                source_id = candidate.robot_state.get("source_box_candidate_id")
            if not isinstance(source_id, str) or not source_id.strip():
                self.fence_robot_protection_continuity_loss(
                    symbol.value, "box_source_missing_in_match_fallback",
                )
                return 0
            try:
                self.store.prove_box_owned_position(source_id.strip())
            except Exception:
                if self._box_waiting_for_first_ownership(candidate, source_id.strip()):
                    return 0  # never submit/fill from a missing baseline
                self.fence_robot_protection_continuity_loss(
                    symbol.value, "box_ownership_unproven_in_match_fallback",
                )
                return 0
            allowed = {
                owner.order_id.value
                for owner in self.store.load_box_order_ownership(source_id.strip())
                if not (owner.role == "EXIT" and owner.slot == 0)
            }
            applied = self._match_limits_only(
                symbol, book, match_event_id, allowed_order_ids=allowed,
            )
            if applied:
                monitor = RobotBreakoutMonitor(
                    lambda: self.store,
                    self._paper_account_id,
                    get_closed_candle=self._owner_closed_candle,
                    get_admission_catchup_candles=self.robot_catchup_evidence,
                    action_executor=_DirectRobotActionExecutor(self),
                    emergency_close_path=self._owner_emergency_close_path(),
                    tick_size_provider=lambda item: self._instrument_provider(item).tick_size,
                    clock_ms=lambda: int(time.time() * 1000),
                    incident_dir=self._robot_incident_dir,
                )
                monitor.process_authoritative_fill(symbol.value)
            self.evaluate_robot_protection_crossing(
                symbol.value,
                book,
                event_id=match_event_id,
                received_at_ms=int(book.received_at_ms),
            )
            return applied

        applied = self._match_limits_only(symbol, book, match_event_id)
        context = context_provider.context_for(symbol.value)
        protection = self.store.get_protection_projection(
            context.pretrade.position_key
        )
        if protection is None or (
            protection.stop_loss is None and protection.take_profit is None
        ):
            return applied
        position = self.store.get_position_projection(context.pretrade.position_key)
        if position is None or (
            position.side is PositionSide.FLAT or position.quantity.value == 0
        ):
            self.store.clear_paper_protection_for_flat(context.pretrade.position_key)
            return applied

        exit_market = (
            book.bids[0].price.value
            if position.side is PositionSide.LONG
            else book.asks[0].price.value
        )
        stop_triggered = protection.stop_loss is not None and (
            exit_market <= protection.stop_loss
            if position.side is PositionSide.LONG
            else exit_market >= protection.stop_loss
        )
        take_triggered = protection.take_profit is not None and (
            exit_market >= protection.take_profit
            if position.side is PositionSide.LONG
            else exit_market <= protection.take_profit
        )
        leg = "stop" if stop_triggered else "take" if take_triggered else None
        if leg is None:
            return applied

        digest = hashlib.sha256(
            (
                f"{context.pretrade.position_key.symbol.value}\0{protection.version}"
                f"\0{match_event_id}"
            ).encode("utf-8")
        ).hexdigest()
        side = (
            OrderSide.SELL
            if position.side is PositionSide.LONG
            else OrderSide.BUY
        )
        execution_book = self._streamed_book(symbol)
        if execution_book is None:
            raise RuntimeError("streamed PAPER protection book is unavailable")
        stop_result = self._market_executor.execute(
            trading_account_id=context.pretrade.position_key.trading_account_id,
            symbol=context.pretrade.position_key.symbol,
            side=side,
            quantity=Quantity(position.quantity.value),
            order_link_id=f"paper-{leg}-{digest}",
            order_id=OrderId(f"paper-{leg}-order-{digest}"),
            exec_id=ExecutionId(f"paper-{leg}-exec-{digest}"),
            book=execution_book,
        )
        if stop_result.apply_result is ExecutionApplyResult.APPLIED:
            applied += 1
        return applied

    def robot_protection_continuity_loss(self) -> tuple[str, str] | None:
        """Return the durable Robot protection continuity-loss reason, if any.

        Coverage-manager restart recovery must not depend on an in-memory
        unhealthy map surviving process restart. Only the explicit
        ROBOT_PROTECTION_COVERAGE_LOST runtime reason is exposed here; other
        reconciliation reasons remain owned by their existing recovery paths.
        """
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        prefix = "ROBOT_PROTECTION_COVERAGE_LOST symbol="
        if (
            state is None
            or state.mode != ROBOT_RUNNING
            or state.recovery_status != RECONCILIATION_REQUIRED
            or not isinstance(state.reason, str)
            or not state.reason.startswith(prefix)
        ):
            return None
        payload = state.reason[len(prefix):]
        symbol, sep, reason = payload.partition(" reason=")
        symbol = symbol.strip().upper()
        reason = reason.strip()
        if not sep or not symbol or not reason:
            return None
        return symbol, reason

    def _robot_latest_geometry_index(self, symbol: str, snapshot: Mapping[str, object]) -> int:
        cache = getattr(self, "robot_closed_candle_cache", None)
        if cache is None:
            # Initial construction runs before subscriptions/owner dispatch exist.
            # Preserve bootstrap recovery and explicitly injected non-cache providers.
            return default_scanner_geometry_cursor_provider()(symbol, snapshot)
        candle = cache.require_cached(symbol)
        return project_latest_geometry_index(
            snapshot, latest_closed_candle_time_ms=candle["time_ms"],
        )

    def robot_catchup_targets(self) -> tuple[tuple[str, dict[str, object]], ...]:
        """(symbol, signal snapshot) of APPROVED candidates still uninitialized.

        Read on the owner so the caller can fetch their admission catch-up
        candles off the owner before queueing pending-entry synchronization.
        """
        if self.robot_catchup_evidence is None:
            return ()
        targets = []
        for item in self.store.load_active_robot_candidate_states(self._paper_account_id):
            if item.status != "APPROVED" or item.robot_state is not None:
                continue
            record = self.store.get_robot_candidate(item.candidate_id)
            if record is not None and record.robot_state is None:
                targets.append((record.symbol.value, dict(record.signal_snapshot)))
        return tuple(targets)

    def robot_approved_candidate_symbols(self) -> tuple[str, ...]:
        """Symbols of APPROVED candidates (light read) for the candle cache warm-up."""
        return tuple(sorted({
            candidate.symbol.value
            for candidate in self.store.load_active_robot_candidate_states(self._paper_account_id)
            if candidate.status == "APPROVED"
        }))

    def robot_protection_coverage_roles(self) -> dict[str, str]:
        """Return the highest-severity lifecycle role for each covered symbol."""
        # Only OPEN/APPROVED rows matter; skip snapshots and finished history (hot path).
        candidates = self.store.load_active_robot_candidate_states(self._paper_account_id)
        roles = {
            candidate.symbol.value: "EXPOSURE"
            for candidate in candidates
            if candidate.status == "OPEN"
        }
        unresolved = self.store.load_unresolved_paper_protection_obligations(
            self._paper_account_id,
        )
        for obligation in unresolved:
            roles[obligation.symbol.value] = "OBLIGATION"

        # ENTRY_PENDING starts at the durable resting-LIMIT ownership boundary: a
        # linked entry LIMIT that is still active or already (partly) filled. Before
        # that nothing can fill, so pre-LIMIT book traffic is not protection-critical;
        # RobotProtectionCoverageManager.arm_entry_coverage() covers the symbol
        # before the LIMIT is created and hands over to this durable role.
        for candidate in candidates:
            if candidate.status != "APPROVED" or candidate.robot_state is None:
                continue
            phase = candidate.robot_state.get("phase")
            execution = candidate.robot_state.get("execution") or {}
            # This lightweight projection deliberately has no signal_snapshot.
            # Keep coverage for the durable Triangle entry phase and mode.
            if phase in ("TRIANGLE_IMPULSE_ENTRY", "WEDGE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_ENTRY", "MIRROR_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_ENTRY"):
                if (phase, execution.get("entry_mode")) not in (
                        ("HEAD_SHOULDERS_IMPULSE_ENTRY", "HEAD_SHOULDERS_IMPULSE_LIMIT_V1"),
                        ("TRIANGLE_IMPULSE_ENTRY", "TRIANGLE_IMPULSE_LIMIT_V1"),
                        ("WEDGE_IMPULSE_ENTRY", "WEDGE_IMPULSE_LIMIT_V1"),
                        ("L_SHAPE_IMPULSE_ENTRY", "L_SHAPE_IMPULSE_LIMIT_V1"),
                        ("MIRROR_IMPULSE_ENTRY", "MIRROR_IMPULSE_LIMIT_V1")):
                    continue
                order_ids = (execution.get("limit_order_id"),)
            elif phase == "RETEST_DETECTED" or (
                phase in ("WAITING_RETEST", "L_SHAPE_WAITING_RETEST")
                and execution.get("entry_mode") == "IMPULSE_EARLY_LIMIT"
            ):
                order_ids = (execution.get("limit_order_id"),)
            elif phase == "BOX_ENTRY_READY":
                source_id = execution.get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    source_id = candidate.robot_state.get("source_box_candidate_id")
                order_ids = ()
                if isinstance(source_id, str) and source_id.strip():
                    try:
                        box_proof = self.store.prove_box_owned_position(source_id.strip())
                    except Exception:
                        box_proof = None
                    if box_proof is not None and box_proof.remaining_quantity > 0:
                        roles[candidate.symbol.value] = "EXPOSURE"
                        continue
                    ownership = self.store.load_box_order_ownership(source_id.strip())
                    order_ids = tuple(
                        owner.order_id.value
                        for owner in ownership
                        if owner.role == "ENTRY"
                    )
                if not order_ids:
                    # Backward-compatible recovery for pre-OFR-5 Box
                    # candidates that durably linked the four entry LIMIT ids
                    # directly in execution state before slot ownership existed.
                    raw_order_ids = execution.get("limit_order_ids")
                    if isinstance(raw_order_ids, (tuple, list)):
                        order_ids = tuple(raw_order_ids)
            else:
                continue
            for order_id in order_ids:
                if not isinstance(order_id, str) or not order_id.strip():
                    continue
                order = self.store.get_paper_limit(order_id, self._paper_account_id)
                if order is not None and (
                    order.status not in INACTIVE_LIMIT_STATUSES
                    or order.filled_quantity > 0
                ):
                    roles.setdefault(candidate.symbol.value, "ENTRY_PENDING")
                    break
        return dict(sorted(roles.items()))

    def robot_protection_coverage_symbols(self) -> tuple[str, ...]:
        """Symbols needing independent ordered Robot market-data coverage."""
        return tuple(self.robot_protection_coverage_roles())

    def evaluate_robot_protection_crossing(
        self, symbol: str, book: NormalizedOrderBook, *, event_id: str, received_at_ms: int,
    ) -> PaperProtectionObligationRecord | None:
        """Durably latch the first qualifying STOP/TAKE crossing for the
        Robot trade owning ``symbol``, then drive it towards a real PAPER
        close (D2.3), independent of Workspace selection, UI active account,
        or Robot entry-admission state.

        A trade whose obligation is already latched skips straight to
        dispatch/resume using the CURRENT valid book -- a retreat after latch
        or a restart between latch and finalization must not require a fresh
        crossing to make progress (CR section 9/11). Returns None -- not an
        error -- for anything that is not yet (or no longer) actionable: no
        open Robot trade and no orphaned unresolved obligation for the
        symbol, ambiguous attribution (more than one open trade for the
        symbol), no confirmed protection, an already-flat position, or a
        quote that does not cross either leg.
        """
        normalized = Symbol(symbol.strip().upper())
        trade = self.store.get_open_robot_trade_for_symbol(self._paper_account_id, normalized)
        if trade is not None:
            obligation = self.store.get_paper_protection_obligation_for_trade(trade.trade_id)
            if obligation is not None and obligation.status != "RESOLVED":
                return self._dispatch_paper_protection_obligation(
                    obligation, now_ms=received_at_ms, recovery_book=book,
                )
            return self._evaluate_fresh_protection_crossing(
                trade, book, event_id=event_id, received_at_ms=received_at_ms,
            )
        # No currently open Robot trade for this symbol -- but coverage
        # (robot_protection_coverage_symbols) keeps this symbol subscribed
        # whenever a durable obligation from an already-exited lifecycle is
        # still unresolved (e.g. crash between our own execution and
        # finalization). Resume it here instead of silently dropping it.
        for obligation in self.store.load_unresolved_paper_protection_obligations(
            self._paper_account_id,
        ):
            if obligation.symbol == normalized:
                return self._dispatch_paper_protection_obligation(
                    obligation, now_ms=received_at_ms, recovery_book=book,
                )
        return None

    def _evaluate_fresh_protection_crossing(
        self, trade: RobotTradeRecord, book: NormalizedOrderBook, *, event_id: str,
        received_at_ms: int,
    ) -> PaperProtectionObligationRecord | None:
        """Latch (D2.1) and immediately attempt dispatch (D2.3) for a Robot
        trade that does not yet own a durable protection obligation."""
        context = self._robot_context.context_for(trade.symbol.value)
        position_key = context.pretrade.position_key
        protection = self.store.get_protection_projection(position_key)
        if protection is None or (
            protection.stop_loss is None and protection.take_profit is None
        ):
            return None
        position = self.store.get_position_projection(position_key)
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
        leg = _robot_protection_crossing_leg(
            position.side, protection.stop_loss, protection.take_profit, exit_market,
        )
        if leg is None:
            return None
        trigger_price = protection.stop_loss if leg == "STOP" else protection.take_profit
        record, _created = self.store.latch_paper_protection_obligation(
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
        return self._dispatch_paper_protection_obligation(
            record, now_ms=received_at_ms, recovery_book=book,
        )

    def _dispatch_paper_protection_obligation(
        self, obligation: PaperProtectionObligationRecord, *, now_ms: int,
        recovery_book: NormalizedOrderBook | None = None,
    ) -> PaperProtectionObligationRecord:
        """Idempotently drive one durable D2.1 obligation from
        TRIGGERED/DISPATCHING to RESOLVED (D2.3).

        Dispatches the real PAPER close through the shared PaperMarketExecutor
        using the obligation's own D2.1 stable order/exec identity, then
        finalizes the Robot trade only from proven execution evidence. Safe
        to call repeatedly for the same obligation -- new quotes, restart
        resume, duplicate delivery -- because it never re-executes an
        already-recorded stable exec (checked by identity before dispatch)
        and never advances a step it cannot prove; any ownership/lifecycle
        mismatch (manual close, replacement position) fails closed and
        leaves the obligation for reconciliation rather than guessing.

        Runs on the serialized owner, so it never waits on network I/O: the
        close executes against the current already-streamed book, or -- only
        for continuity recovery, whose stream may be down -- the authoritative
        ``recovery_book`` snapshot fetched off the owner thread. Without
        either, nothing executes and the obligation resumes on a later quote.
        """
        if obligation.status == "RESOLVED":
            return obligation
        trade = self.store.get_robot_trade(obligation.trade_id)
        if trade is None:
            LOGGER.error(
                "Robot protection obligation references a missing trade; "
                "obligation=%s trade_id=%s", obligation.obligation_id, obligation.trade_id,
            )
            return obligation
        dedup_key = ExecutionDedupKey(trade.trading_account_id, Category.LINEAR, obligation.exec_id)
        execution = self.store.get_execution(dedup_key)
        if execution is None:
            # A latched STOP/TAKE is retryable, but no Box EXIT cancellation or
            # DISPATCHING transition may precede fresh execution evidence.
            # Prefer the actual book delivered with this event to a potentially
            # stale owner-thread snapshot; enforce the executor's same 1000ms
            # clock/identity checks, with no network read on the owner thread.
            execution_book = None
            for candidate_book in (recovery_book, self._streamed_book(trade.symbol)):
                try:
                    self._market_executor.validate_book(trade.symbol, candidate_book)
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
            position = self.store.get_position_projection(position_key)
            expected_side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
            # Box has durable per-slot ownership and may legitimately have
            # position.version > entry_position_version after paired EXIT fills.
            # Prove its CURRENT remaining lot from the immutable Box journal.
            if trade.pattern == "IKIGAI_BOX":
                candidate = self.store.get_robot_candidate(trade.candidate_id)
                source_id = (
                    candidate.signal_snapshot.get("source_box_candidate_id")
                    if candidate is not None else None
                )
                if not isinstance(source_id, str) or not source_id.strip():
                    return obligation
                try:
                    box_proof = self.store.prove_box_owned_position(source_id.strip())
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
                    self.store.reserve_box_order_identity(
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
                    if not self.store.prove_box_latched_stop_successor(
                        source_id.strip(), obligation.order_id,
                    ):
                        LOGGER.exception(
                            "Robot STOP EXIT-0 ownership cannot be proven; "
                            "preserving obligation=%s", obligation.obligation_id,
                        )
                        return obligation

                # STOP/EMERGENCY_CLOSE wins the lifecycle. No resting Box entry
                # or paired TAKE may survive and later reverse the flat position.
                for owner in self.store.load_box_order_ownership(source_id.strip()):
                    if owner.order_id == obligation.order_id:
                        continue
                    limit = self.store.get_paper_limit(
                        owner.order_id.value, self._paper_account_id,
                    )
                    if limit is None or limit.status in INACTIVE_LIMIT_STATUSES:
                        continue
                    digest = hashlib.sha256(
                        f"{source_id}\0aggregate-close-cancel\0{owner.order_id.value}".encode("utf-8")
                    ).hexdigest()[:32]
                    self.store.cancel_paper_limit(
                        client_action_id=f"box-close-cancel-{digest}",
                        request_fingerprint=hashlib.sha256(
                            f"{trade.symbol.value}\0{owner.order_id.value}".encode("utf-8")
                        ).hexdigest(),
                        order_id=owner.order_id,
                        trading_account_id=self._paper_account_id,
                        updated_at_ms=now_ms,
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
                candidate = self.store.get_robot_candidate(trade.candidate_id)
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
                        self._attested_wedge_partial_for_protection(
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
                obligation = self.store.transition_paper_protection_obligation(
                    obligation.obligation_id,
                    expected_status="TRIGGERED",
                    next_status="DISPATCHING",
                    expected_version=obligation.version,
                    updated_at_ms=now_ms,
                )
            close_side = OrderSide.SELL if expected_side is PositionSide.LONG else OrderSide.BUY
            try:
                self._market_executor.execute(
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
            # execute() either raised (handled above) or applied the execution
            # durably (fresh or DUPLICATE) -- the row is guaranteed present.
            execution = self.store.get_execution(dedup_key)
        return self._finalize_paper_protection_obligation(obligation, trade, execution, now_ms=now_ms)

    def _robot_entry_fees(self, trade: RobotTradeRecord) -> Decimal | None:
        """Reuse the canonical owned-entry fee proof for live and settled lots."""
        return robot_owned_entry_fees(self.store, trade)

    def _attested_wedge_partial_for_protection(
        self, trade: RobotTradeRecord, *, remaining_quantity: Decimal,
        position=None, terminal_fill=None,
    ) -> robot_protection.AttestedPartialEconomics:
        candidate = self.store.get_robot_candidate(trade.candidate_id)
        state = (candidate.robot_state or {}).get("execution") or {} if candidate is not None else {}
        intent = state.get("robot_close_all_manual_intent")
        catapult = state.get("wedge_catapult_intent")
        if isinstance(catapult, Mapping) and catapult.get("version") in (2, 3):
            # Serialized PAPER Market cannot apply later in the background.
            # A latched, unapplied remainder exit must not disable native STOP.
            # Never attribute or replace an applied catapult execution.
            if load_proven_residual_market_fill(self.store, trade, catapult, protective=True) is not None:
                raise RuntimeError("Remainder catapult already has an execution")
            return attest_wedge_residual_for_protection(
                self.store, trade, candidate, position,
                remaining_quantity=remaining_quantity, terminal_fill=terminal_fill,
            )
        if isinstance(intent, Mapping) and "partial_command_id" in intent:
            return attest_wedge_residual_for_protection(
                self.store, trade, candidate, position,
                remaining_quantity=remaining_quantity, terminal_fill=terminal_fill,
            )
        return attest_wedge_partial(
            self.store, trade, remaining_quantity=remaining_quantity,
        )

    def _finalize_paper_protection_obligation(
        self, obligation: PaperProtectionObligationRecord, trade: RobotTradeRecord,
        execution: Execution, *, now_ms: int,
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
        position = self.store.get_position_projection(position_key)
        if position is None or position.side is not PositionSide.FLAT:
            # Our own exec is recorded but FLAT is not yet proven: leave
            # DISPATCHING for reconciliation rather than finalize from an
            # unproven position state.
            return obligation
        if trade.pattern == "IKIGAI_BOX":
            return finalize_box_protection_obligation(
                self.store, obligation, trade, now_ms=now_ms,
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
        entry_fees = self._robot_entry_fees(trade)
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
        candidate = self.store.get_robot_candidate(trade.candidate_id)
        execution_state = (
            candidate.robot_state.get("execution") or {}
            if candidate is not None and isinstance(candidate.robot_state, Mapping)
            else {}
        )
        if (isinstance(execution_state, Mapping)
                and "wedge_be_partial_intent" in execution_state):
            try:
                facts = self._attested_wedge_partial_for_protection(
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
        self.store.close_robot_trade(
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
            obligation = self.store.transition_paper_protection_obligation(
                obligation.obligation_id,
                expected_status="DISPATCHING",
                next_status="RESOLVED",
                expected_version=obligation.version,
                updated_at_ms=finalized_at_ms,
            )
        return obligation

    def paper_state(self, symbol: str) -> dict[str, object]:
        normalized_symbol = symbol.strip().upper()
        context = self.api._context.context_for(normalized_symbol)

        account_id = context.pretrade.selected_account_id
        account = self.store.get_paper_account(account_id)
        if account is None:
            raise ValueError("paper account is not initialized")

        projection = self.store.get_position_projection(
            context.pretrade.position_key
        )
        one_wv = working_volume_usdt(account.equity_usdt)
        engaged_notional = (
            projection.engaged_notional.value
            if projection is not None
            else Decimal("0")
        )
        position_quantity = (
            projection.quantity.value if projection is not None else Decimal("0")
        )
        average_entry = (
            projection.average_entry.value
            if projection is not None and projection.average_entry is not None
            else None
        )
        if position_quantity == 0:
            position_quantity = Decimal("0")
            engaged_notional = Decimal("0")
            average_entry = None
        protection = project_protection(
            self.store.get_protection_projection(context.pretrade.position_key)
        )
        protection_projection = to_primitive(protection)
        protection_projection["effective_quantity"] = (
            str(position_quantity)
            if (protection.stop_loss is not None or protection.take_profit is not None)
            and position_quantity > 0
            else None
        )

        return {
            "state_revision": self.store.get_paper_state_revision(
                account_id, Symbol(normalized_symbol),
            ),
            "account_id": account.trading_account_id.value,
            "symbol": normalized_symbol,
            "initial_deposit_usdt": str(account.initial_deposit_usdt),
            "equity_usdt": str(account.equity_usdt),
            "one_wv_usdt": str(one_wv),
            "position_side": (
                projection.side.value if projection is not None else "Flat"
            ),
            "position_quantity": (
                str(position_quantity)
            ),
            "average_entry": str(average_entry) if average_entry is not None else None,
            "engaged_notional_usdt": str(engaged_notional),
            "engaged_wv": (
                "0.0" if engaged_notional == 0 else str(engaged_notional / one_wv)
            ),
            "active_limit_orders": [
                {
                    "order_id": item.order_id.value,
                    "order_link_id": item.order_link_id,
                    "symbol": item.symbol.value,
                    "side": item.side.value,
                    "price": str(item.price),
                    "quantity": str(item.quantity),
                    "time_in_force": TimeInForce.GTC.value,
                }
                for item in self.store.load_active_paper_limits(
                    account_id, Symbol(normalized_symbol),
                )
            ],
            "protection": protection_projection,
        }

    def open_positions(self) -> PaperOpenPositionsResponse:
        account = self.store.get_paper_account(self._account_id)
        if account is None:
            raise ValueError("paper account is not initialized")
        one_wv = working_volume_usdt(account.equity_usdt)
        projected = []
        for item in self.store.load_open_position_projections(self._account_id):
            symbol = item.position_key.symbol
            # Link to durable Robot ledger, never guess from symbol or entry timing.
            robot_trade = self.store.get_open_robot_trade_for_symbol(self._account_id, symbol)
            instrument = self._context._instrument_for(symbol.value)
            # Read-only valuation on the owner: only an already-streamed book,
            # never the provider's REST fallback. Without a fresh one the
            # position is returned without a mark (current_price/PnL None).
            book = self._streamed_book(symbol)
            now_ms = int(time.time() * 1000)
            current_price = None
            unrealized_pnl = None
            if (
                book is not None
                and book.symbol == symbol
                and 0 <= now_ms - book.received_at_ms <= 1000
                and book.bids
                and book.asks
            ):
                current_price = (
                    book.bids[0].price.value + book.asks[0].price.value
                ) / Decimal("2")
                if item.average_entry is not None:
                    direction = Decimal("1") if item.side.value == "Long" else Decimal("-1")
                    unrealized_pnl = (
                        direction
                        * (current_price - item.average_entry.value)
                        * item.quantity.value
                    )
            projected.append(PaperOpenPositionProjection(
                symbol=item.position_key.symbol.value,
                position_side=item.side.value,
                position_quantity=item.quantity.value,
                average_entry=(
                    item.average_entry.value
                    if item.average_entry is not None
                    else None
                ),
                engaged_notional_usdt=item.engaged_notional.value,
                engaged_wv=item.engaged_notional.value / one_wv,
                current_price=current_price,
                unrealized_pnl=unrealized_pnl,
                tick_size=instrument.tick_size,
                robot_trade_id=robot_trade.trade_id if robot_trade is not None else None,
            ))
        return PaperOpenPositionsResponse(account.trading_account_id.value, tuple(projected))

    def close_all(
        self, request: CloseAllCommandRequest, *,
        evidence: Mapping[str, NormalizedOrderBook] | None = None,
        operator_paper_exit: bool = False,
    ) -> CloseAllCommandResponse:
        # Only the explicitly authorized account-wide PAPER emergency exit
        # bypasses the Workspace-selected account. Opening/manual trading and
        # ordinary close_all retain their existing active-account gate.
        # The Robot context is hard-bound to the PAPER trading account;
        # do not route this operation through any LIVE account/API.
        if operator_paper_exit:
            if self._paper_account_id != TradingAccountId("paper"):
                raise PaperCloseAllRejected("operator_close_paper_account_unavailable")
        else:
            self.require_paper_mutations()
        evidence = evidence or {}
        account_id = self._paper_account_id if operator_paper_exit else self._account_id
        command_api = self._robot_api if operator_paper_exit else self.api
        source_positions = self.store.load_open_position_projections(account_id)
        results = []
        for position in source_positions:
            symbol = position.position_key.symbol.value
            digest = hashlib.sha256(
                f"{request.client_action_id.value}\0{symbol}".encode("utf-8")
            ).hexdigest()[:32]
            # Reuse the PAPER Market engine's durable command/exec replay
            # identity on HTTP redelivery of the same account-wide Close-All.
            # Namespace it separately from Robot-owned Close-All so the two
            # routes cannot claim the same order identity for one action ID.
            market_digest = hashlib.sha256(
                (
                    "paper-account-close-all" + chr(0)
                    + request.client_action_id.value + chr(0) + symbol
                ).encode("utf-8")
            ).hexdigest()[:32]
            order_link_id = (
                f"tw_{market_digest}{sum(bytes.fromhex(market_digest)) & 0xF:x}"
            )
            results.append(command_api.full_close(
                FullCloseCommandRequest(ClientActionId(f"paper-close-all-{digest}"), symbol),
                market_book=self._robot_execution_book(symbol, evidence.get(symbol)),
                identity=CommandIdentityCandidate(
                    CommandId(f"cmd_{market_digest}"), order_link_id,
                ),
            ))
        refreshed = self.open_positions()
        return CloseAllCommandResponse(
            request.client_action_id.value, tuple(results), refreshed.positions,
        )

    def _paper_close_all_symbol_reports(
        self, request: CloseAllCommandRequest, positions_before,
        open_trades_before,
    ):
        """Economic proof only from the durable PAPER owner/store; no quote guesses."""
        account = self._paper_account_id
        robot_trades = {trade.symbol: trade for trade in open_trades_before}
        reports = []
        for before in positions_before:
            symbol = before.position_key.symbol
            robot_trade = robot_trades.get(symbol)
            owner = "ROBOT" if robot_trade is not None else "MANUAL"
            try:
                after = self.store.get_position_projection(before.position_key)
                if robot_trade is not None:
                    current = self.store.get_robot_trade(robot_trade.trade_id)
                    report = verified_robot_close(symbol.value, current, after)
                else:
                    link = paper_close_all_market_link(
                        request.client_action_id.value, symbol.value,
                    )
                    fill = self.store.get_execution(ExecutionDedupKey(
                        account, Category.LINEAR, ExecutionId("paper-exec-" + link),
                    ))
                    history = (
                        self.store.load_executions_for_symbol(account, symbol)
                        if fill is not None else ()
                    )
                    report = verified_manual_close(
                        symbol=symbol.value, before=before, after=after,
                        exit_fill=fill, fills=history, expected_link=link,
                        account_id=account,
                    )
            except Exception:
                # Diagnostics cannot turn an otherwise proven FLAT close into
                # invented economics, nor claim a nonexistent execution.
                report = unproven(symbol.value, owner, "economic_evidence_unavailable")
            reports.append(report)
        return tuple(reports)

    def _cancel_robot_entries_for_account_flatten(self, action_id: str) -> None:
        """Retire proven Robot ENTRY work, including still-working OPEN Box slots.

        Pending-entry synchronization handles APPROVED candidates only. An OPEN
        Box can retain unfilled ENTRY slots alongside protected exposure; these
        must be cancelled before reconciliation or Market flatten, without
        touching its protective EXIT LIMITs or STOP.
        """
        account = self._paper_account_id
        active_limits = {
            order.order_id.value: order
            for order in self.store.load_active_paper_limits_for_account(account)
        }
        entries = {
            order_id: symbol
            for order_id, (symbol, _epoch) in
            self.store.load_active_robot_entry_orders(account).items()
        }
        for candidate in self.store.load_active_robot_candidate_states(account):
            if candidate.status not in {"APPROVED", "OPEN"}:
                continue
            for order_id in self._robot_linked_entry_limits(candidate.symbol):
                if order_id not in active_limits:
                    continue
                prior_symbol = entries.setdefault(order_id, candidate.symbol)
                if prior_symbol != candidate.symbol:
                    raise PaperCloseAllRejected("robot_entry_limit_ownership_conflict")

        for order_id, symbol in sorted(entries.items()):
            order = self.store.get_paper_limit(order_id, account)
            if order is None or order.symbol != symbol:
                raise PaperCloseAllRejected("robot_entry_limit_identity_unproven")
            if order.status in INACTIVE_LIMIT_STATUSES:
                continue
            digest = hashlib.sha256(
                f"{action_id}\\0robot-entry\\0{order_id}".encode("utf-8")
            ).hexdigest()[:32]
            try:
                result = self._robot_cancel_limit(PaperLimitCancelRequest(
                    ClientActionId(f"paper-flatten-robot-entry-{digest}"),
                    symbol.value, order_id,
                ))
            except Exception as exc:
                raise PaperCloseAllRejected("robot_entry_limit_cancel_failed") from exc
            if result.status is not CommandResultStatus.COMPLETED:
                raise PaperCloseAllRejected("robot_entry_limit_cancel_unconfirmed")
            after = self.store.get_paper_limit(order_id, account)
            if after is None or after.status not in INACTIVE_LIMIT_STATUSES:
                raise PaperCloseAllRejected("robot_entry_limit_cancel_unconfirmed")

        if self.store.load_active_robot_entry_orders(account):
            raise PaperCloseAllRejected("robot_entry_limit_remaining_after_cancel")
        # Legacy entries can be linked by candidate state without a registry
        # row. Do not silently declare them safe on the second check.
        remaining = {
            order.order_id.value
            for order in self.store.load_active_paper_limits_for_account(account)
        }
        for candidate in self.store.load_active_robot_candidate_states(account):
            if candidate.status in {"APPROVED", "OPEN"} and (
                remaining.intersection(self._robot_linked_entry_limits(candidate.symbol))
            ):
                raise PaperCloseAllRejected("robot_entry_limit_remaining_after_cancel")

    def coordinated_paper_close_all(
        self, request: CloseAllCommandRequest, *,
        evidence: Mapping[str, NormalizedOrderBook] | None = None,
    ) -> CloseAllCommandResponse:
        """One owner-thread PAPER flatten, reusing existing Robot/manual close paths.

        Fail closed on unknown ownership or pending protection; never let the
        generic manual Close-All close a Robot-owned net position. Disable new
        Robot admissions first and preserve protective EXIT limits until FLAT.
        This does not automatically resume the Robot or PAPER_AUTO.
        """
        from terminal.application.robot_trade_ledger import prove_robot_open_trade_ledger

        # Explicit operator command targets the always-PAPER account; it
        # must not be vetoed by a different Workspace-selected UI account.
        if self._paper_account_id != TradingAccountId("paper"):
            raise PaperCloseAllRejected("operator_close_paper_account_unavailable")
        account_id = self._paper_account_id
        runtime = self.store.get_robot_runtime_state(account_id)
        if runtime is None:
            raise PaperCloseAllRejected("robot_runtime_state_unavailable")
        # PAPER_AUTO must not create fresh candidates when flatten is requested.
        autopilot = self.store.get_robot_autopilot_state(account_id)
        if autopilot is None:
            raise PaperCloseAllRejected("autopilot_state_unavailable")
        if autopilot.mode != "OFF":
            self.store.update_robot_autopilot_state(
                account_id, mode="OFF", reason="paper_close_all",
                expected_version=autopilot.version,
                updated_at_ms=max(int(time.time() * 1000), autopilot.updated_at_ms),
            )

        # Operator priority: a durable TRIGGERED STOP is already a closing
        # instruction. Execute it before Robot reconciliation, which can
        # otherwise deadlock while the obligation itself awaits a fresh book.
        # Never issue a second competing Market identity: the existing
        # obligation has the sole durable STOP execution identity.
        pending_stops = tuple(self.store.load_unresolved_paper_protection_obligations(account_id))
        if pending_stops:
            for obligation in pending_stops:
                if obligation.status not in {"TRIGGERED", "DISPATCHING"}:
                    raise PaperCloseAllRejected("operator_close_protection_state_unproven")
                current_book = (evidence or {}).get(obligation.symbol.value)
                resumed = self._dispatch_paper_protection_obligation(
                    obligation, now_ms=int(time.time() * 1000),
                    recovery_book=current_book,
                )
                if resumed.status != "RESOLVED":
                    raise PaperCloseAllRejected("operator_close_triggered_stop_unconfirmed")
            # An already-triggered STOP may have closed the last open lot.
            # Return success only after the authoritative account-wide proof.
            if (
                not self.store.load_open_position_projections(account_id)
                and not self.store.load_active_paper_limits_for_account(account_id)
                and not self.store.load_unresolved_paper_protection_obligations(account_id)
                and not self.store.load_open_robot_trades(account_id)
            ):
                # A resolved STOP and net FLAT are not sufficient if a
                # candidate can still enter, an ENTRY is in flight, or a
                # command has not reached its durable terminal state. Do not
                # bypass the canonical Close-All preflight or dispatch a
                # competing Market close to "repair" unknown ownership.
                if (
                    self.store.load_active_robot_candidate_states(account_id)
                    or self.store.load_active_robot_entry_orders(account_id)
                    or any(
                        item.trading_account_id == account_id
                        for item in self.store.load_unfinished_commands()
                    )
                ):
                    raise PaperCloseAllRejected(
                        "operator_close_post_stop_work_unresolved"
                    )
                return CloseAllCommandResponse(
                    request.client_action_id.value, (), (),
                )
            runtime = self.store.get_robot_runtime_state(account_id)

        if runtime.mode == "ROBOT_RUNNING":
            # Explicit owner Close-All is an exit-only PAPER authority, not a
            # request to resume Robot trading. READY becomes PAUSED; an
            # existing RECONCILIATION_REQUIRED fence already forbids entries
            # and must not prevent cancelling entries or closing proven lots.
            # Robot synchronization, owner/trade proof and Market execution
            # validation below remain mandatory before any close is accepted.
            if runtime.recovery_status == "READY":
                runtime = self.store.update_robot_runtime_state(
                    account_id, mode="ROBOT_RUNNING", recovery_status="PAUSED",
                    reason="paper_close_all", expected_version=runtime.version,
                    updated_at_ms=max(int(time.time() * 1000), runtime.updated_at_ms),
                )
            elif runtime.recovery_status not in (
                "PAUSED", "RECONCILIATION_REQUIRED", "RECONCILING",
            ):
                raise PaperCloseAllRejected("robot_recovery_state_unknown")
        elif runtime.mode != "ROBOT_STOPPED" or runtime.recovery_status not in (
            "ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
        ):
            raise PaperCloseAllRejected("robot_recovery_state_unknown")


        def fail(reason: str) -> None:
            # The durable PAUSED gate already prevents new Robot entries. If
            # Robot safety evidence is unresolved, additionally fence recovery.
            current = self.store.get_robot_runtime_state(account_id)
            if (
                current is not None and current.mode == "ROBOT_RUNNING"
                and current.recovery_status != "RECONCILIATION_REQUIRED"
            ):
                self.store.update_robot_runtime_state(
                    account_id, mode="ROBOT_RUNNING",
                    recovery_status="RECONCILIATION_REQUIRED",
                    reason="paper_close_all: " + reason,
                    expected_version=current.version,
                    updated_at_ms=max(int(time.time() * 1000), current.updated_at_ms),
                )
            raise PaperCloseAllRejected(reason)

        if runtime.mode == "ROBOT_RUNNING":
            try:
                self._cancel_robot_entries_for_account_flatten(
                    request.client_action_id.value,
                )
            except Exception:
                fail("robot_entry_limit_cancel_unconfirmed")
            try:
                sync = self.robot_synchronize_pending_entries()
            except Exception:
                fail("pending_robot_entry_sync_failed")
            if sync.unresolved_candidate_ids or sync.still_pending_protection:
                fail("pending_robot_entry_unresolved")
        else:
            if self.store.load_active_robot_entry_orders(account_id):
                raise PaperCloseAllRejected("stopped_robot_has_active_entry_orders")

        # An opposite-side Robot ENTRY is not necessarily an EXIT. Never
        # classify it by side or rely on the later flat-only LIMIT cleanup:
        # any surviving Robot ENTRY could fill when a Market close fails.
        if self.store.load_active_robot_entry_orders(account_id):
            fail("robot_entry_limit_remaining_after_sync")

        # Prove every Robot net position before the first Market dispatch.
        candidates = self.store.load_robot_candidates_by_status(account_id, ("OPEN",))
        trades = self.store.load_open_robot_trades(account_id)
        if not prove_robot_open_trade_ledger(candidates, trades).valid:
            fail("robot_trade_ledger_unproven")
        robot_symbols = {item.symbol for item in candidates}
        for symbol in robot_symbols:
            owners = active_robot_owner_candidate_ids(self.store, account_id, symbol)
            if len(owners) != 1 or not any(
                item.candidate_id == owners[0] for item in candidates
                if item.symbol == symbol
            ):
                fail("robot_owner_unproven")
        # A STOPPED Robot has no entry authority, but the owner still retains
        # PAPER exit authority for positively attested Robot-owned positions.
        # Do not require Robot start/resume just to close its exposure.
        if self.store.load_unresolved_paper_protection_obligations(account_id):
            fail("robot_protection_obligation_unresolved")

        positions = self.store.load_open_position_projections(account_id)
        initial_trades = tuple(trades)
        position_by_symbol = {item.position_key.symbol: item for item in positions}
        if any(symbol not in position_by_symbol for symbol in robot_symbols):
            fail("robot_open_trade_without_position")
        # The existing serialized PAPER owner excludes concurrent book updates.
        # Cancel only orders that could increase/open a net position. Preserve
        # opposite-side protective EXIT LIMITs while there is exposure.
        limits = self.store.load_active_paper_limits_for_account(account_id)
        for limit in limits:
            position = position_by_symbol.get(limit.symbol)
            opening = (
                position is None
                or (position.side is PositionSide.LONG and limit.side is OrderSide.BUY)
                or (position.side is PositionSide.SHORT and limit.side is OrderSide.SELL)
            )
            if not opening:
                continue
            digest = hashlib.sha256(
                (request.client_action_id.value + chr(0) + limit.order_id.value).encode("utf-8")
            ).hexdigest()[:32]
            try:
                result = self._robot_cancel_limit(PaperLimitCancelRequest(
                    ClientActionId(f"paper-flatten-entry-{digest}"),
                    limit.symbol.value, limit.order_id.value,
                ))
            except Exception:
                fail("paper_entry_limit_cancel_failed")
            if result.status is not CommandResultStatus.COMPLETED:
                fail("paper_entry_limit_cancel_unconfirmed")

        # No entry may refill the lot after preflight. The original Robot
        # close path maintains Box slot ownership, stable non-Box identities,
        # and actual trade economics. Only if it fully succeeds may the
        # ordinary PAPER manual path close the remaining (manual) symbols.
        robot_results: tuple[CommandResult, ...] = ()
        if candidates:
            robot_close = self.robot_close_all(request, evidence=evidence)
            robot_results = robot_close.results
            if any(item.status is not CommandResultStatus.COMPLETED for item in robot_results):
                fail("robot_owned_close_unconfirmed")
            if self.store.load_open_robot_trades(account_id):
                fail("robot_trade_close_unconfirmed")
            if any(
                item.position_key.symbol in robot_symbols
                for item in self.store.load_open_position_projections(account_id)
            ):
                fail("robot_position_close_unconfirmed")

        manual = self.close_all(
            request, evidence=evidence, operator_paper_exit=True,
        )
        combined = robot_results + manual.results

        # A Market result alone is not enough: leave pending EXIT limits
        # untouched unless the entire account is durably FLAT.
        if manual.positions or any(
            result.status is not CommandResultStatus.COMPLETED
            for result in combined
        ):
            return CloseAllCommandResponse(
                request.client_action_id.value, combined, manual.positions,
                self._paper_close_all_symbol_reports(request, positions, initial_trades),
            )
        if self.store.load_open_robot_trades(account_id):
            fail("robot_trade_ledger_still_open")
        if self.store.load_unresolved_paper_protection_obligations(account_id):
            fail("robot_protection_obligation_unresolved")

        # Now that PAPER is FLAT, cancel any leftover closing/EXIT limits so
        # no resting order can reopen exposure on a later market event.
        for limit in self.store.load_active_paper_limits_for_account(account_id):
            digest = hashlib.sha256(
                (request.client_action_id.value + chr(0) + limit.order_id.value).encode("utf-8")
            ).hexdigest()[:32]
            try:
                result = self._robot_cancel_limit(PaperLimitCancelRequest(
                    ClientActionId(f"paper-flatten-flat-{digest}"),
                    limit.symbol.value, limit.order_id.value,
                ))
            except Exception:
                fail("paper_flat_limit_cancel_failed")
            if result.status is not CommandResultStatus.COMPLETED:
                fail("paper_flat_limit_cancel_unconfirmed")
        if self.store.load_active_paper_limits_for_account(account_id):
            fail("paper_active_limits_remaining")
        return CloseAllCommandResponse(
            request.client_action_id.value, combined, self.open_positions().positions,
            self._paper_close_all_symbol_reports(request, positions, initial_trades),
        )

    def _fresh_box_close_book(
        self, symbol: Symbol, evidence: NormalizedOrderBook | None = None,
    ) -> NormalizedOrderBook | None:
        """Prefer fresh handler-thread evidence over a stale local stream.

        Validate with the SAME PAPER Market executor/clock before touching
        protective EXIT LIMITs. Never issue a REST read on the owner thread.
        """
        streamed = self._streamed_book(symbol)
        for book in (evidence, streamed):
            try:
                self._market_executor.validate_book(symbol, book)
            except (RuntimeError, ValueError):
                continue
            return book
        return None

    def _robot_close_box_candidate(
        self, candidate, *, evidence: NormalizedOrderBook | None = None,
    ) -> CommandResult:
        """Close one OPEN Box through durable EXIT-slot-0 ownership."""
        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, candidate.symbol,
        )
        if trade is None or trade.candidate_id != candidate.candidate_id:
            raise RuntimeError("OPEN Box candidate lacks its Robot trade")
        source_id = candidate.signal_snapshot.get("source_box_candidate_id")
        if not isinstance(source_id, str) or not source_id.strip():
            raise RuntimeError("OPEN Box candidate lacks source plan identity")
        source = self.store.get_robot_candidate(source_id.strip())
        if source is None or source.status != "BOX_PLAN_ONLY":
            raise RuntimeError("OPEN Box source plan is unavailable")
        proof = self.store.prove_box_owned_position(source.candidate_id)
        if proof.remaining_quantity <= 0:
            raise RuntimeError("OPEN Box has no owned exposure to close")

        # When evidence is missing/stale, keep all protective EXITs and STOP
        # intact. The old path cancelled EXITs before discovering Market could
        # not execute; the HTTP handler already supplies off-owner evidence.
        book = self._fresh_box_close_book(candidate.symbol, evidence)
        if book is None:
            return CommandResult(
                "box-close-book-" + candidate.candidate_id,
                CommandResultStatus.UNAVAILABLE,
                "box_close_fresh_book_unavailable",
                "PAPER Box Market close needs a book within the execution freshness limit",
                None, True,
            )
        execution = dict((candidate.robot_state or {}).get("execution") or {})
        raw_intent = execution.get("box_manual_close_intent")
        if isinstance(raw_intent, Mapping):
            plan = restore_box_market_plan(raw_intent)
        else:
            plan = build_box_manual_close_market_plan(
                source, book, quantity=proof.remaining_quantity,
            )
            preflight = self._robot_api.market_preflight(
                plan.request, identity=plan.identity,
            )
            if (
                not preflight.admitted
                or preflight.normalized_quantity != plan.quantity
            ):
                raise RuntimeError("Box manual close preflight did not preserve quantity")
            execution["box_manual_close_intent"] = durable_box_market_intent(plan)
            state = dict(candidate.robot_state or {})
            state["execution"] = execution
            candidate = self.store.save_robot_candidate_state(
                candidate.candidate_id,
                status="OPEN",
                robot_state=state,
                expected_revision=candidate.state_revision,
                updated_at_ms=int(time.time() * 1000),
            )

        expected_side = (
            OrderSide.SELL
            if trade.direction == "LONG"
            else OrderSide.BUY
        )
        if (
            plan.slot != 0
            or plan.quantity != proof.remaining_quantity
            or plan.request.symbol != candidate.symbol.value
            or plan.request.side is not expected_side
        ):
            raise RuntimeError("durable Box manual close conflicts with current owned lot")

        self.store.reserve_box_order_identity(
            source.candidate_id,
            order_id=plan.order_id,
            role="EXIT",
            slot=0,
        )
        now_ms = int(time.time() * 1000)
        for owner in self.store.load_box_order_ownership(source.candidate_id):
            if owner.order_id == plan.order_id:
                continue
            order = self.store.get_paper_limit(
                owner.order_id.value, self._paper_account_id,
            )
            if order is None or order.status in INACTIVE_LIMIT_STATUSES:
                continue
            digest = hashlib.sha256(
                f"{source.candidate_id}\0manual-close-cancel\0{owner.order_id.value}".encode("utf-8")
            ).hexdigest()[:32]
            self.store.cancel_paper_limit(
                client_action_id=f"box-manual-cancel-{digest}",
                request_fingerprint=hashlib.sha256(
                    f"{candidate.symbol.value}\0{owner.order_id.value}".encode("utf-8")
                ).hexdigest(),
                order_id=owner.order_id,
                trading_account_id=self._paper_account_id,
                updated_at_ms=now_ms,
            )

        result = self._robot_api.market(
            plan.request, identity=plan.identity, market_book=book,
        )
        if result.status is not CommandResultStatus.COMPLETED:
            return result

        closed_proof = self.store.prove_box_owned_position(source.candidate_id)
        if (
            closed_proof.remaining_quantity != 0
            or closed_proof.average_exit is None
            or closed_proof.last_execution_at_ms is None
            or closed_proof.entry_notional <= 0
        ):
            return CommandResult(
                plan.request.client_action_id.value,
                CommandResultStatus.UNKNOWN,
                "box_manual_close_unproven",
                "Box manual close requires reconciliation",
                getattr(result, "command_id", None),
                True,
            )
        realized_pct = (
            (closed_proof.realized_pnl - closed_proof.accumulated_fee)
            / closed_proof.entry_notional
            * Decimal("100")
        )
        self.store.close_robot_trade(
            trade.trade_id,
            exit_time_ms=closed_proof.last_execution_at_ms,
            exit_price=closed_proof.average_exit,
            exit_reason="MANUAL",
            realized_pnl_usdt=closed_proof.realized_pnl,
            realized_pnl_pct=realized_pct,
            fees_costs_usdt=closed_proof.accumulated_fee,
            updated_at_ms=max(now_ms, closed_proof.last_execution_at_ms),
        )
        self.store.clear_paper_protection_for_flat(
            PositionKey(
                self._paper_account_id, Category.LINEAR, candidate.symbol, 0,
            )
        )
        return result


    def _robot_catapult_recovery_without_book(self, candidate_id: str, symbol: str) -> CommandResult:
        candidate = self.store.get_robot_candidate(candidate_id)
        if (candidate is not None and candidate.status == "OPEN"
                and candidate.trading_account_id == self._paper_account_id
                and candidate.symbol.value == symbol
                and "wedge_catapult_intent" in ((candidate.robot_state or {}).get("execution") or {})):
            return self._robot_recover_catapult(candidate)
        return CommandResult(
            "be-book-" + candidate_id, CommandResultStatus.UNAVAILABLE,
            "be_book_missing", "BE requires a fresh streamed L2 book",
        )

    def _robot_wedge_be_auto_step(
        self, candidate_id: str, *, symbol: str,
        candle: Mapping[str, object] | None,
        book: NormalizedOrderBook,
        fade_receipt=None,
    ) -> CommandResult:
        """Owner-only resumed BE state machine; opt-in, PAPER-only, no replay.

        A completed durable partial is reconciled to one fee-aware STOP.
        A latched UNKNOWN or absent command NEVER dispatches again. New
        partials consume only an independently verified closed M1 candle.
        """
        if not self._wedge_be_auto_paper_enabled:
            return CommandResult(
                "be-disabled-" + candidate_id, CommandResultStatus.BLOCKED,
                "be_disabled", "Wedge BE PAPER automatic opt-in is disabled",
            )
        record = self.store.get_robot_candidate(candidate_id)
        if (
            record is None or record.status != "OPEN"
            or record.trading_account_id != self._paper_account_id
            or record.symbol.value != symbol
            or not isinstance(record.robot_state, Mapping)
            or record.signal_snapshot.get("pattern") not in ("Falling Wedge", "Rising Wedge")
        ):
            raise RuntimeError("BE owner handoff does not match OPEN Wedge")
        execution = record.robot_state.get("execution") or {}
        if not isinstance(execution, Mapping):
            raise RuntimeError("BE persisted execution is invalid")
        if "wedge_catapult_intent" in execution:
            return self._robot_recover_catapult(record)
        if "robot_close_all_manual_intent" in execution:
            return CommandResult(
                "be-manual-close-" + candidate_id, CommandResultStatus.UNKNOWN,
                "be_manual_close_latched", "Manual close requires reconciliation", None, True,
            )
        if "wedge_be_partial_intent" in execution:
            intent = execution["wedge_be_partial_intent"]
            if not isinstance(intent, Mapping):
                raise RuntimeError("BE prior partial intent is corrupt")
            command_id = intent.get("command_id")
            if not isinstance(command_id, str) or not command_id:
                raise RuntimeError("BE partial intent has no durable command ID")
            command = self.store.get_command(CommandId(command_id))
            if command is None or command.current_state.value != "filled":
                # Covers crash after CAS before submit, UNKNOWN/ACKNOWLEDGED
                # responses, or an owner that cannot yet prove the fill.
                return CommandResult(
                    str(intent.get("client_action_id", "be-pending")),
                    CommandResultStatus.UNKNOWN, "be_partial_unresolved",
                    "Reconcile original partial command, never resubmit",
                    command_id, True,
                )
            result = self._robot_wedge_be_reconcile_partial(
                candidate_id, book=book, worst_case_slippage_ticks=2,
            )
            # Do not evaluate a remainder exit on the same step that latches
            # or amends STOP. Require already settled, durable protection.
            if (self._wedge_remainder_catapult_paper_enabled
                    and self._impulse_fade_paper_enabled
                    and result.status is CommandResultStatus.COMPLETED
                    and (result.reason_code == "be_stop_already_confirmed"
                         or (result.reason_code == "be_existing_stop_tighter"
                             and "wedge_be_stop_sufficient" in execution))
                    and candle is not None and fade_receipt is not None):
                choice = self._robot_try_remainder_catapult(record, fade_receipt, candle, book)
                if choice is not None:
                    return choice
            return result
        if fade_receipt is not None and self._impulse_fade_paper_enabled:
            # Source and source_time are independently re-attested by the
            # same serialized owner after position/STOP/fees preflight.
            close_ms = getattr(fade_receipt, "closed_at_ms", None)
            if type(close_ms) is not int or close_ms < 180_000 or close_ms % 60_000:
                return CommandResult(
                    "be-fade-source-" + candidate_id, CommandResultStatus.BLOCKED,
                    "be_fade_source_invalid", "Unproven post-fill Wedge flow close",
                )
            fade_result = self._robot_wedge_be_partial_once(
                candidate_id, candle_open_ms=close_ms - 60_000,
                candle_end_ms=close_ms,
                candle_high=Decimal(0), candle_low=Decimal(0),
                book=book, fade_receipt=fade_receipt,
                catapult_candle=candle,
            )
            if (fade_result.status is not CommandResultStatus.BLOCKED
                    or fade_result.reason_code not in (
                        "be_fade_unproven", "be_fade_no_safe_stop"
                    )
                    or candle is None):
                return fade_result
            # No fade dispatch/intent was created. Preserve the legacy
            # closed-M1 +2R path when independently available.
        if candle is None:
            return CommandResult(
                "be-no-candle-" + candidate_id, CommandResultStatus.BLOCKED,
                "be_candle_unavailable", "BE needs a fully closed M1 bar",
            )
        timestamp = candle.get("time_ms")
        if type(timestamp) is not int or timestamp <= 0 or timestamp % 60_000:
            raise RuntimeError("BE M1 timestamp invalid")
        end_ms = timestamp + 60_000
        if not (0 <= book.received_at_ms - end_ms <= 90_000):
            raise RuntimeError("BE M1 evidence is forming, late or stale")
        try:
            high = Decimal(str(candle["high"]))
            low = Decimal(str(candle["low"]))
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise RuntimeError("BE source OHLC is invalid") from exc
        if not high.is_finite() or not low.is_finite() or low <= 0 or high < low:
            raise RuntimeError("BE source OHLC is invalid")
        return self._robot_wedge_be_partial_once(
            candidate_id, candle_open_ms=timestamp, candle_end_ms=end_ms,
            candle_high=high, candle_low=low, book=book,
        )

    def _robot_wedge_be_partial_once(
        self, candidate_id: str, *,
        candle_open_ms: int, candle_end_ms: int,
        candle_high: Decimal, candle_low: Decimal,
        book: NormalizedOrderBook, fade_receipt=None, catapult_candle=None,
    ) -> CommandResult:
        """Guarded one-shot Wedge partial on the serialized PAPER owner.

        FullCloseCommandRequest(quantity=...) uses the canonical
        ExactQuantityIntent -> reduce_only Market guard. This is deliberately
        not wired to a live producer: owner invocation must be explicit until
        causal replay and protected recovery have been accepted. The durable
        intent always precedes the ONLY dispatch attempt. On restart, an
        existing intent must be reconciled, never resubmitted.
        """
        # Robot-owned PAPER authority is the durable Robot runtime gate,
        # not the currently selected Terminal UI account.
        candidate = self.store.get_robot_candidate(candidate_id)
        if (
            candidate is None or candidate.status != "OPEN"
            or candidate.trading_account_id != self._paper_account_id
            or not isinstance(candidate.robot_state, Mapping)
            or candidate.signal_snapshot.get("pattern") not in ("Falling Wedge", "Rising Wedge")
        ):
            raise RuntimeError("BE requires one OPEN PAPER Wedge candidate")
        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, candidate.symbol,
        )
        if (
            trade is None or trade.candidate_id != candidate.candidate_id
            or trade.pattern != candidate.signal_snapshot.get("pattern")
            or trade.entry_quantity is None or trade.entry_quantity <= 0
            or trade.entry_position_version is None
            or trade.direction not in ("LONG", "SHORT")
        ):
            raise RuntimeError("BE trade ownership unproven")
        execution = dict(candidate.robot_state.get("execution") or {})
        if "wedge_catapult_intent" in execution:
            return self._robot_recover_catapult(candidate)
        if "robot_close_all_manual_intent" in execution:
            return CommandResult(
                "be-manual-close-" + candidate_id, CommandResultStatus.UNKNOWN,
                "be_manual_close_latched", "Manual close requires reconciliation", None, True,
            )
        if "wedge_be_partial_intent" in execution:
            return CommandResult(
                "be-latched-" + candidate.candidate_id,
                CommandResultStatus.UNKNOWN, "be_partial_latched",
                "Previously latched BE partial requires reconciliation, not retry",
                None, True,
            )
        runtime = self.store.get_robot_runtime_state(self._paper_account_id)
        if runtime is None or runtime.mode != ROBOT_RUNNING or runtime.recovery_status != READY:
            raise RuntimeError("BE Robot not READY")
        if active_robot_owner_candidate_ids(
            self.store, self._paper_account_id, candidate.symbol,
            excluding_candidate_id=candidate.candidate_id,
        ):
            raise RuntimeError("BE competing Robot candidate owner")
        if (
            self.store.load_active_paper_limits(self._paper_account_id, candidate.symbol)
            # A peer's latched exit cannot compete for this owned position.
            # The account-wide READY fence above still applies.
            or any(
                obligation.symbol == candidate.symbol
                for obligation in self.store.load_unresolved_paper_protection_obligations(
                    self._paper_account_id
                )
            )
            or any(
                cmd.trading_account_id == self._paper_account_id and cmd.symbol == candidate.symbol
                for cmd in self.store.load_unfinished_commands()
            )
        ):
            raise RuntimeError("BE active LIMIT, obligation or unresolved command")
        key = PositionKey(self._paper_account_id, Category.LINEAR, candidate.symbol, 0)
        position = self.store.get_position_projection(key)
        protection = self.store.get_protection_projection(key)
        side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        expected_stop, expected_take = wedge_expected_protection_prices(
            trade, tick_size=self._instrument_provider(candidate.symbol.value).tick_size,
        )
        if (
            position is None or position.side is not side
            or position.quantity.value != trade.entry_quantity
            or position.version != trade.entry_position_version
            or position.sync_state not in ("synced", "synchronized")
            or protection is None or protection.status != "confirmed_active"
            or protection.pending_command_id is not None
            or protection.stop_loss != expected_stop
            or protection.take_profit != expected_take
        ):
            raise RuntimeError("BE owned position and STOP/TAKE not proven")
        entries = robot_entry_order_ids(
            self.store, self._paper_account_id, candidate, execution,
            entry_path=trade.entry_path,
        )
        fills = tuple(
            fill for order_id in entries
            for fill in self.store.load_executions_for_order(self._paper_account_id, order_id)
        )
        if (
            not fills or any(f.fee < 0 for f in fills)
            or sum((f.quantity.value for f in fills), Decimal(0)) != trade.entry_quantity
            or len({f.dedup_key.exec_id.value for f in fills}) != len(fills)
        ):
            raise RuntimeError("BE exact entry fills unavailable")
        entry_side = OrderSide.BUY if trade.direction == "LONG" else OrderSide.SELL
        if (
            any(
                fill.dedup_key.trading_account_id != self._paper_account_id
                or fill.dedup_key.category is not Category.LINEAR
                or fill.symbol != candidate.symbol
                or fill.side is not entry_side
                or fill.order_id not in entries
                for fill in fills
            )
            or sum(
                (fill.price.value * fill.quantity.value for fill in fills),
                Decimal(0),
            ) / trade.entry_quantity != trade.average_entry
        ):
            raise RuntimeError("BE entry ownership, side or average price mismatch")
        self._market_executor.validate_book(candidate.symbol, book)
        levels = book.bids if trade.direction == "LONG" else book.asks
        if not levels:
            raise RuntimeError("BE executable quote unavailable")
        price = levels[0].price.value
        fade_choice = None
        if fade_receipt is not None and self._impulse_fade_paper_enabled:
            # Catapult and first BE partial share the same exact owner/fill/
            # protection preflight. No second trade executor or data feed.
            if (catapult_candle is not None
                    and "robot_close_all_manual_intent" not in execution
                    and not self.store.robot_symbol_quarantine_candidate_ids(
                        self._paper_account_id, candidate.symbol)
                    and self.store.get_paper_protection_obligation_for_trade(trade.trade_id) is None):
                instrument = self._instrument_provider(candidate.symbol.value)
                quantity = trade.entry_quantity
                if (quantity <= instrument.max_market_order_quantity
                        and quantity >= instrument.min_order_quantity
                        and instrument.quantity_step > 0
                        and quantity % instrument.quantity_step == 0):
                    choice = robot_protection.observe_wedge_catapult(
                        candidate, fade_receipt, catapult_candle, book,
                        first_entry_fill_ms=max(f.exchange_timestamp_ms for f in fills),
                        average_entry=trade.average_entry,
                        original_quantity=quantity,
                        remaining_quantity=position.quantity.value,
                        total_entry_fees=sum((f.fee for f in fills), Decimal(0)),
                        exit_fee_rate=self._market_executor.fee_rate,
                        active_stop=protection.stop_loss, active_take=protection.take_profit,
                        observed_at_ms=int(time.time() * 1000),
                        max_book_age_ms=self._market_executor.max_book_age_ms,
                    )
                    if choice is not None:
                        return self._robot_dispatch_catapult(candidate, trade, choice, book)

            # Exactly the same owner, admission, trade/fill and STOP/TAKE
            # preflight as +2R. Certifying a source is NOT trading authority.
            instrument = self._instrument_provider(candidate.symbol.value)
            tick = instrument.tick_size
            fee = self._market_executor.fee_rate
            if tick <= 0 or not price.is_finite() or price <= 0:
                raise RuntimeError("Wedge fade tick/quote unavailable")
            fade_choice = robot_protection.observe_wedge_impulse_fade_partial(
                candidate, fade_receipt,
                first_entry_fill_ms=max(f.exchange_timestamp_ms for f in fills),
                average_entry=trade.average_entry,
                original_quantity=trade.entry_quantity,
                remaining_quantity=position.quantity.value,
                quantity_step=instrument.quantity_step,
                total_entry_fees=sum((f.fee for f in fills), Decimal(0)),
                exit_fee_rate=fee,
                executable_price=price,
                active_stop=protection.stop_loss,
                active_take=protection.take_profit,
                observed_at_ms=book.received_at_ms,
                adverse_slippage_bps=tick * Decimal(2) * Decimal(10_000) / price,
            )
            if fade_choice is None:
                return CommandResult(
                    "be-fade-unproven-" + candidate.candidate_id,
                    CommandResultStatus.BLOCKED, "be_fade_unproven",
                    "No causal, profitable, owner-bound fading impulse",
                )
            partial = fade_choice.partial_quantity
        else:
            # Preserve the original +2R trigger and quantity proposal.
            risk = abs(trade.average_entry - trade.stop_price)
            if (
                (trade.direction == "LONG" and price < trade.average_entry + risk * 2)
                or (trade.direction == "SHORT" and price > trade.average_entry - risk * 2)
            ):
                return CommandResult(
                    "be-retraced-" + candidate.candidate_id,
                    CommandResultStatus.BLOCKED, "be_quote_retraced",
                    "Current executable price is no longer at +2R",
                )
            partial = robot_protection.plan_wedge_partial_at_two_r(
                trade.direction, pattern=trade.pattern,
                average_entry=trade.average_entry, initial_stop=trade.stop_price,
                active_stop=protection.stop_loss, active_take=protection.take_profit,
                original_quantity=trade.entry_quantity,
                remaining_quantity=position.quantity.value,
                quantity_step=self._instrument_provider(candidate.symbol.value).quantity_step,
                entry_fill_ms=max(f.exchange_timestamp_ms for f in fills),
                candle_open_ms=candle_open_ms, candle_end_ms=candle_end_ms,
                candle_high=candle_high, candle_low=candle_low,
                available_at_ms=book.received_at_ms,
            )
            if partial is None:
                return CommandResult(
                    "be-no-trigger-" + candidate.candidate_id,
                    CommandResultStatus.BLOCKED, "be_not_triggered",
                    "Closed M1 did not prove an unambiguous +2R partial",
                )
        # Both partial policies require executable profit and a feasible
        # fee-aware STOP before latching an irreversible partial intent.
        if fade_choice is None:
            instrument = self._instrument_provider(candidate.symbol.value)
            tick = instrument.tick_size
            fee = self._market_executor.fee_rate
            if tick <= 0 or not price.is_finite() or price <= 0:
                raise RuntimeError("Wedge +2R tick/quote unavailable")
        partial_mode = "fade" if fade_choice is not None else "two-r"
        unproven_code = "be_fade_unproven" if fade_choice is not None else "be_two_r_unproven"
        no_safe_stop_code = (
            "be_fade_no_safe_stop" if fade_choice is not None else "be_two_r_no_safe_stop"
        )
        remaining = position.quantity.value - partial
        # Preview the exact same PAPER matcher with the same book and
        # quantity as the reduce-only dispatch below. Top-of-book is
        # insufficient when the partial must consume several levels.
        from terminal.paper.matching import (
            PaperBookUnavailable, PaperInsufficientLiquidity, match_market_order,
        )

        try:
            match = match_market_order(
                book, side=OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY,
                quantity=Quantity(partial),
            )
        except (PaperBookUnavailable, PaperInsufficientLiquidity):
            return CommandResult(
                f"be-{partial_mode}-depth-" + candidate.candidate_id,
                CommandResultStatus.BLOCKED, unproven_code,
                "Incomplete executable depth for the exact partial quantity",
            )
        vwap = match.vwap.value
        adverse_price = (
            vwap - tick * 2 if trade.direction == "LONG"
            else vwap + tick * 2
        )
        if adverse_price <= 0:
            raise RuntimeError("BE partial adverse exit price is invalid")
        gross = (
            (adverse_price - trade.average_entry) * partial
            if trade.direction == "LONG"
            else (trade.average_entry - adverse_price) * partial
        )
        entry_fees = sum((f.fee for f in fills), Decimal(0))
        adverse_exit_fee = adverse_price * partial * fee
        conservative_net = (
            gross - entry_fees * partial / trade.entry_quantity
            - adverse_exit_fee
        )
        if conservative_net <= 0:
            return CommandResult(
                f"be-{partial_mode}-net-" + candidate.candidate_id,
                CommandResultStatus.BLOCKED, unproven_code,
                "Partial is not profitable after sweeping depth, fees and adverse ticks",
            )
        if fade_choice is not None:
            from dataclasses import replace

            fade_choice = replace(
                fade_choice, quote_price=vwap,
                estimated_partial_net_usdt=conservative_net,
            )
        # Strict preflight: after a WORSE partial fill, the unchanged
        # remaining STOP must still be tighten-able to net BE. Actual
        # post-fill execution prices/fees are re-attested before amendment.
        try:
            robot_protection.fee_aware_break_even_stop(
                trade.direction, average_entry=trade.average_entry,
                original_quantity=trade.entry_quantity,
                closed_quantity=partial,
                remaining_quantity=remaining,
                realized_gross_pnl=gross,
                total_entry_fees=entry_fees,
                realized_exit_fees=adverse_exit_fee,
                stop_exit_fee_rate=fee, tick_size=tick,
                current_stop=protection.stop_loss,
                executable_price=price,
                worst_case_slippage_ticks=2,
            )
        except robot_protection.RobotProtectionError:
            return CommandResult(
                f"be-{partial_mode}-no-safe-stop-" + candidate.candidate_id,
                CommandResultStatus.BLOCKED, no_safe_stop_code,
                "Even a conservative fill cannot protect the remainder at net BE",
            )
        if (
            (trade.direction == "LONG" and not (protection.stop_loss < price < protection.take_profit))
            or (trade.direction == "SHORT" and not (protection.take_profit < price < protection.stop_loss))
        ):
            raise RuntimeError("BE fresh quote crosses original STOP/TAKE")
        intent = robot_protection.build_wedge_be_partial_intent(
            account_id=self._paper_account_id.value, trade_id=trade.trade_id,
            candidate_id=candidate.candidate_id, symbol=candidate.symbol.value,
            direction=trade.direction, original_quantity=trade.entry_quantity,
            remaining_quantity=position.quantity.value, partial_quantity=partial,
            executable_price=price, trigger_candle_end_ms=candle_end_ms,
        )
        state = dict(candidate.robot_state)
        execution["wedge_be_partial_intent"] = intent
        if fade_choice is not None:
            # Durable provenance is adjacent to, not part of, the immutable
            # partial intent; the existing restore method stays compatible.
            execution["wedge_be_fade_source"] = {
                "version": 1, "candidate_id": fade_choice.candidate_id,
                "source_revision": fade_choice.source_revision,
                "source_sha256": fade_choice.source_sha256,
                "closed_at_ms": fade_receipt.closed_at_ms,
                "decision_ms": fade_receipt.decision_ms,
                "partial_quantity": str(partial),
                "estimated_partial_net_usdt": str(
                    fade_choice.estimated_partial_net_usdt
                ),
            }
        state["execution"] = execution
        self.store.save_robot_candidate_state(
            candidate.candidate_id, status="OPEN", robot_state=state,
            expected_revision=candidate.state_revision,
            updated_at_ms=max(candidate.updated_at_ms, int(time.time() * 1000)),
        )
        # A later UNKNOWN result is never replayed. Guard classifies this
        # exact quantity as REDUCE and sets reduce_only=True at execution.
        return self._robot_api.full_close(
            FullCloseCommandRequest(
                ClientActionId(intent["client_action_id"]),
                candidate.symbol.value, quantity=partial,
            ),
            identity=CommandIdentityCandidate(
                CommandId(intent["command_id"]), intent["order_link_id"],
            ),
            market_book=book,
        )


    def _robot_try_remainder_catapult(self, candidate, receipt, candle, book):
        """Read-only preflight of a settled remainder; dispatch only exact owner lot."""
        if not (self._wedge_remainder_catapult_paper_enabled and self._impulse_fade_paper_enabled):
            return None
        fresh = self.store.get_robot_candidate(candidate.candidate_id)
        if fresh is None or fresh.status != "OPEN" or fresh.state_revision != candidate.state_revision:
            return None
        execution = fresh.robot_state.get("execution") or {}
        if ("wedge_be_partial_intent" not in execution
                or not ("wedge_be_stop_intent" in execution
                        or "wedge_be_stop_sufficient" in execution)
                or "wedge_catapult_intent" in execution
                or "robot_close_all_manual_intent" in execution):
            return None
        trade = self.store.get_open_robot_trade_for_symbol(self._paper_account_id, fresh.symbol)
        if (trade is None or trade.candidate_id != fresh.candidate_id
                or self.store.robot_symbol_quarantine_candidate_ids(self._paper_account_id, fresh.symbol)
                or self.store.get_paper_protection_obligation_for_trade(trade.trade_id) is not None):
            return None
        runtime = self.store.get_robot_runtime_state(self._paper_account_id)
        if runtime is None or runtime.mode != ROBOT_RUNNING or runtime.recovery_status != READY:
            return None
        key = PositionKey(self._paper_account_id, Category.LINEAR, fresh.symbol, 0)
        position = self.store.get_position_projection(key)
        protection = self.store.get_protection_projection(key)
        instrument = self._instrument_provider(fresh.symbol.value)
        try:
            facts = prove_wedge_partial_remainder(
                self.store, trade, position, protection, tick_size=instrument.tick_size,
                autonomous_symbol_scope=True,
            )
            self._market_executor.validate_book(fresh.symbol, book)
            if "wedge_be_stop_intent" not in execution:
                attest_wedge_sufficient_stop(
                    trade, fresh, facts, active_stop=protection.stop_loss,
                    exit_fee_rate=self._market_executor.fee_rate,
                    not_after_ms=receipt.closed_at_ms, position=position,
                    protection=protection, tick_size=instrument.tick_size,
                )
        except (RuntimeError, ValueError, TypeError, ArithmeticError, AttributeError, KeyError):
            return None
        qty = facts.remaining_quantity
        if (instrument.quantity_step <= 0 or qty < instrument.min_order_quantity
                or qty > instrument.max_market_order_quantity or qty % instrument.quantity_step != 0):
            return None
        choice = robot_protection.observe_wedge_remainder_catapult(
            fresh, receipt, candle, book, partial=facts,
            first_entry_fill_ms=facts.first_entry_ms, average_entry=trade.average_entry,
            original_quantity=trade.entry_quantity, remaining_quantity=qty,
            total_entry_fees=facts.total_entry_fees, exit_fee_rate=self._market_executor.fee_rate,
            active_stop=protection.stop_loss, active_take=protection.take_profit,
            observed_at_ms=int(time.time() * 1000),
            max_book_age_ms=self._market_executor.max_book_age_ms,
        )
        if choice is None:
            return None
        return self._robot_dispatch_catapult(fresh, trade, choice, book, remainder_stop=protection.stop_loss)

    def _robot_dispatch_catapult(self, candidate, trade, choice, book, *, remainder_stop=None) -> CommandResult:
        """One latched reduce-only dispatch on the existing serialized PAPER owner."""
        state = dict(candidate.robot_state)
        execution = dict(state.get("execution") or {})
        if any(key in execution for key in ("wedge_catapult_intent", "robot_close_all_manual_intent")):
            raise RuntimeError("catapult competing close intent")
        if remainder_stop is None:
            if "wedge_be_partial_intent" in execution:
                raise RuntimeError("unsplit catapult cannot close a partial lot")
            intent = build_catapult_intent(trade=trade, candidate=candidate, observation=choice)
        else:
            if not (self._wedge_remainder_catapult_paper_enabled
                    and self._impulse_fade_paper_enabled
                    and "wedge_be_partial_intent" in execution):
                raise RuntimeError("remainder catapult is not authorized")
            intent = build_remainder_catapult_intent(
                store=self.store, trade=trade, candidate=candidate, observation=choice,
                active_stop=remainder_stop, exit_fee_rate=self._market_executor.fee_rate,
            )
        execution["wedge_catapult_intent"] = intent
        state["execution"] = execution
        self.store.save_robot_candidate_state(
            candidate.candidate_id, status="OPEN", robot_state=state,
            expected_revision=candidate.state_revision,
            updated_at_ms=max(candidate.updated_at_ms, int(time.time() * 1000)),
        )
        # No resubmit after this durable CAS, even if dispatch raises or
        # returns UNKNOWN. Retain the existing protection until proven flat.
        try:
            self._robot_api.full_close(
                FullCloseCommandRequest(
                    ClientActionId(intent["client_action_id"]),
                    candidate.symbol.value, quantity=choice.full_quantity,
                ),
                identity=CommandIdentityCandidate(CommandId(intent["command_id"]),
                                                  intent["order_link_id"]),
                market_book=book,
            )
        except Exception:
            pass
        return self._robot_recover_catapult(candidate)

    def _robot_finalize_catapult(self, candidate) -> bool:
        fresh = self.store.get_robot_candidate(candidate.candidate_id)
        if fresh is None or fresh.status != "OPEN":
            return False
        execution = (fresh.robot_state or {}).get("execution") or {}
        intent = execution.get("wedge_catapult_intent")
        if not isinstance(intent, Mapping):
            return False
        trade = self.store.get_open_robot_trade_for_symbol(self._paper_account_id, fresh.symbol)
        if trade is None or trade.candidate_id != fresh.candidate_id:
            return False
        try:
            command = self.store.get_command(CommandId(intent["command_id"]))
            fill = self.store.get_execution(ExecutionDedupKey(
                self._paper_account_id, Category.LINEAR,
                ExecutionId("paper-exec-" + intent["order_link_id"]),
            ))
        except (KeyError, TypeError, ValueError):
            return False
        key = PositionKey(self._paper_account_id, Category.LINEAR, fresh.symbol, 0)
        proof = prove_robot_catapult_close(
            trade=trade, candidate=fresh, position=self.store.get_position_projection(key),
            command=command, fill=fill, entry_fees=self._robot_entry_fees(trade), store=self.store,
        )
        if proof is None:
            return False
        self.store.close_robot_trade(
            trade.trade_id, exit_time_ms=proof.exit_time_ms, exit_price=proof.exit_price,
            exit_reason="CATAPULT_FULL", realized_pnl_usdt=proof.realized_pnl_usdt,
            realized_pnl_pct=proof.realized_pnl_pct, fees_costs_usdt=proof.fees_costs_usdt,
            updated_at_ms=max(int(time.time() * 1000), proof.exit_time_ms, fresh.updated_at_ms),
        )
        self.store.clear_paper_protection_for_flat(key)
        return True

    def _robot_recover_catapult(self, candidate) -> CommandResult:
        """Prove original execution or fence admission; never redispatch."""
        try:
            finalized = self._robot_finalize_catapult(candidate)
        except Exception:
            LOGGER.exception("Catapult ledger finalization failed candidate=%s", candidate.candidate_id)
            finalized = False
        if finalized:
            return CommandResult("catapult-" + candidate.candidate_id,
                                 CommandResultStatus.COMPLETED, "catapult_full_proven",
                                 "Original full close and flat position proven")
        runtime = self.store.get_robot_runtime_state(self._paper_account_id)
        if runtime is not None and runtime.mode == ROBOT_RUNNING and runtime.recovery_status == READY:
            self.store.update_robot_runtime_state(
                self._paper_account_id, mode=ROBOT_RUNNING, recovery_status=RECONCILIATION_REQUIRED,
                reason="wedge_catapult_unresolved", expected_version=runtime.version,
                updated_at_ms=max(runtime.updated_at_ms, int(time.time() * 1000)),
            )
        return CommandResult("catapult-" + candidate.candidate_id, CommandResultStatus.UNKNOWN,
                             "catapult_unresolved", "Original close requires reconciliation",
                             None, True)

    def _robot_wedge_be_reconcile_partial(
        self, candidate_id: str, *,
        book: NormalizedOrderBook,
        worst_case_slippage_ticks: int,
    ) -> CommandResult:
        """Reconcile the ONE durable partial and tighten STOP after exact fill.

        No partial order is submitted here. A previously persisted STOP intent
        is checked against confirmed projection, never blindly resubmitted.
        Source/owner ambiguity leaves the old armed STOP/TAKE unchanged.
        """
        # Robot-owned PAPER authority is the durable Robot runtime gate,
        # not the currently selected Terminal UI account.
        candidate = self.store.get_robot_candidate(candidate_id)
        if (
            candidate is None or candidate.status != "OPEN"
            or candidate.trading_account_id != self._paper_account_id
            or not isinstance(candidate.robot_state, Mapping)
        ):
            raise RuntimeError("BE reconciliation lacks OPEN PAPER candidate")
        robot_state = self.store.get_robot_runtime_state(self._paper_account_id)
        if (
            robot_state is None or robot_state.mode != ROBOT_RUNNING
            or robot_state.recovery_status != READY
        ):
            raise RuntimeError("BE STOP mutation requires READY PAPER Robot")
        execution = dict(candidate.robot_state.get("execution") or {})
        intent = execution.get("wedge_be_partial_intent")
        if not isinstance(intent, Mapping):
            raise RuntimeError("BE has no durable partial intent")
        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, candidate.symbol,
        )
        if (
            trade is None or trade.candidate_id != candidate.candidate_id
            or trade.entry_quantity is None or trade.entry_quantity <= 0
            or trade.pattern not in ("Falling Wedge", "Rising Wedge")
            or candidate.signal_snapshot.get("pattern") != trade.pattern
        ):
            raise RuntimeError("BE trade identity is no longer proven")
        robot_protection.restore_wedge_be_partial_intent(
            intent, account_id=self._paper_account_id.value,
            trade_id=trade.trade_id, candidate_id=candidate.candidate_id,
            symbol=candidate.symbol.value, direction=trade.direction,
            original_quantity=trade.entry_quantity,
            remaining_quantity=trade.entry_quantity,
        )
        key = PositionKey(self._paper_account_id, Category.LINEAR, candidate.symbol, 0)
        projection = self.store.get_protection_projection(key)
        position = self.store.get_position_projection(key)
        expected_side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        expected_stop, expected_take = wedge_expected_protection_prices(
            trade, tick_size=self._instrument_provider(candidate.symbol.value).tick_size,
        )
        if (
            position is None or position.side is not expected_side
            or position.sync_state not in ("synced", "synchronized")
            or position.quantity.value != (
                trade.entry_quantity - Decimal(str(intent["partial_quantity"]))
            )
            or projection is None or projection.status != "confirmed_active"
            or projection.pending_command_id is not None or projection.stop_loss is None
            or projection.take_profit != expected_take
            or self.store.load_active_paper_limits(self._paper_account_id, candidate.symbol)
            or any(
                cmd.trading_account_id == self._paper_account_id and cmd.symbol == candidate.symbol
                for cmd in self.store.load_unfinished_commands()
            )
            or (
                trade.direction == "LONG" and projection.stop_loss < expected_stop
            ) or (
                trade.direction == "SHORT" and projection.stop_loss > expected_stop
            )
            # A peer's latched exit cannot compete for this owned position.
            # The account-wide READY fence above still applies.
            or any(
                obligation.symbol == candidate.symbol
                for obligation in self.store.load_unresolved_paper_protection_obligations(
                    self._paper_account_id
                )
            )
            or active_robot_owner_candidate_ids(
                self.store, self._paper_account_id, candidate.symbol,
                excluding_candidate_id=candidate.candidate_id,
            )
        ):
            raise RuntimeError("BE remainder or live protection unproven")
        # Confirm the already saved one-shot STOP before checking new quote.
        stop_intent = execution.get("wedge_be_stop_intent")
        if isinstance(stop_intent, Mapping):
            target = Decimal(str(stop_intent.get("stop_price")))
            if not target.is_finite() or target <= 0:
                raise RuntimeError("BE saved STOP target invalid")
            if (
                (trade.direction == "LONG" and projection.stop_loss >= target)
                or (trade.direction == "SHORT" and projection.stop_loss <= target)
            ):
                return CommandResult(
                    str(stop_intent["client_action_id"]),
                    CommandResultStatus.COMPLETED, "be_stop_already_confirmed",
                    "Durable STOP target is confirmed on remaining position",
                )
            return CommandResult(
                str(stop_intent.get("client_action_id", "be-stop-pending")),
                CommandResultStatus.UNKNOWN, "be_stop_latched",
                "STOP amendment outcome requires reconciliation; no replay",
                None, True,
            )
        if stop_intent is not None:
            raise RuntimeError("BE persisted STOP intent malformed")
        command = self.store.get_command(CommandId(intent["command_id"]))
        if (
            command is None
            or command.current_state.value != "filled"
            or command.trading_account_id != self._paper_account_id
            or command.symbol != candidate.symbol
            or command.order_link_id != intent["order_link_id"]
            or command.command_kind != "create_market"
            or command.side is not (OrderSide.SELL if trade.direction == "LONG" else OrderSide.BUY)
            or command.normalized_quantity is None
            or command.normalized_quantity.value != Decimal(intent["partial_quantity"])
        ):
            return CommandResult(
                str(intent["client_action_id"]), CommandResultStatus.UNKNOWN,
                "be_exit_unproven", "Partial command not exactly filled; no new action",
                None, True,
            )
        entry_orders = robot_entry_order_ids(
            self.store, self._paper_account_id, candidate, execution,
            entry_path=trade.entry_path,
        )
        entry_fills = tuple(
            fill for oid in entry_orders
            for fill in self.store.load_executions_for_order(self._paper_account_id, oid)
        )
        exit_order_id = OrderId("paper-order-" + str(intent["order_link_id"]))
        exit_fills = self.store.load_executions_for_order(
            self._paper_account_id, exit_order_id,
        )
        facts = robot_protection.summarize_attested_robot_partial(
            trade.direction, trading_account_id=self._paper_account_id,
            symbol=candidate.symbol, entry_order_ids=tuple(oid.value for oid in entry_orders),
            partial_order_id=exit_order_id.value,
            entry_executions=entry_fills, partial_executions=exit_fills,
            actual_remaining_quantity=position.quantity.value,
        )
        if (
            facts.original_quantity != trade.entry_quantity
            or facts.average_entry != trade.average_entry
            or facts.closed_quantity != Decimal(intent["partial_quantity"])
            or facts.latest_partial_fill_ms <= int(intent["trigger_candle_end_ms"])
            or projection.stop_loss is None
        ):
            raise RuntimeError("BE exit quantity, economics or source time conflicts")
        # The future post-fill L2 quote must be fresh and between active
        # protections. A pre-fill book cannot justify a new STOP order.
        self._market_executor.validate_book(candidate.symbol, book)
        if book.received_at_ms < facts.latest_partial_fill_ms:
            raise RuntimeError("BE latest book predates partial fill")
        levels = book.bids if trade.direction == "LONG" else book.asks
        if not levels:
            raise RuntimeError("BE post-fill book has no executable quote")
        price = levels[0].price.value
        if (
            (trade.direction == "LONG" and not (projection.stop_loss < price < expected_take))
            or (trade.direction == "SHORT" and not (expected_take < price < projection.stop_loss))
        ):
            raise RuntimeError("BE quote no longer within armed protections")
        proposed_stop = robot_protection.fee_aware_break_even_stop(
            trade.direction, average_entry=facts.average_entry,
            original_quantity=facts.original_quantity,
            closed_quantity=facts.closed_quantity,
            remaining_quantity=facts.remaining_quantity,
            realized_gross_pnl=facts.realized_gross_pnl,
            total_entry_fees=facts.total_entry_fees,
            realized_exit_fees=facts.realized_exit_fees,
            stop_exit_fee_rate=self._market_executor.fee_rate,
            tick_size=self._instrument_provider(candidate.symbol.value).tick_size,
            current_stop=projection.stop_loss, executable_price=price,
            worst_case_slippage_ticks=worst_case_slippage_ticks,
        )
        if proposed_stop == projection.stop_loss:
            # NO_CHANGE is not an amendment. Preserve the exact owner-observed
            # sufficient protection once, without an artificial STOP action.
            # Failure to record optional evidence never changes armed protection.
            if "wedge_be_stop_sufficient" not in execution:
                try:
                    instrument = self._instrument_provider(candidate.symbol.value)
                    settled = prove_wedge_partial_remainder(
                        self.store, trade, position, projection, tick_size=instrument.tick_size,
                        autonomous_symbol_scope=True,
                    )
                    observed_at_ms = int(time.time() * 1000)
                    if (
                        settled == facts
                        and position.version == trade.entry_position_version + 1
                        and facts.latest_partial_fill_ms <= book.received_at_ms <= observed_at_ms
                        and type(projection.evidence_at_ms) is int
                        and 0 < projection.evidence_at_ms <= observed_at_ms
                        and type(projection.version) is int and projection.version >= 1
                    ):
                        execution["wedge_be_stop_sufficient"] = {
                            "version": 1,
                            "partial_command_id": intent["command_id"],
                            "stop_price": str(projection.stop_loss),
                            "take_price": str(projection.take_profit),
                            "position_version": position.version,
                            "protection_version": projection.version,
                            "protection_evidence_at_ms": projection.evidence_at_ms,
                            "observed_at_ms": observed_at_ms,
                            "quote_price": str(price),
                            "tick_size": str(instrument.tick_size),
                            "exit_fee_rate": str(self._market_executor.fee_rate),
                            "slippage_ticks": worst_case_slippage_ticks,
                        }
                        state = dict(candidate.robot_state)
                        state["execution"] = execution
                        self.store.save_robot_candidate_state(
                            candidate.candidate_id, status="OPEN", robot_state=state,
                            expected_revision=candidate.state_revision,
                            updated_at_ms=max(candidate.updated_at_ms, observed_at_ms),
                        )
                except Exception:
                    LOGGER.exception("Wedge BE sufficient STOP evidence unavailable")
            return CommandResult(
                str(intent["client_action_id"]), CommandResultStatus.COMPLETED,
                "be_existing_stop_tighter", "Original STOP already protects at least as much",
            )
        digest = hashlib.sha256(
            (str(intent["client_action_id"]) + "\x00be-stop\x00" + str(proposed_stop)).encode()
        ).hexdigest()[:32]
        action_id = "robot-be-stop-" + digest
        state = dict(candidate.robot_state)
        execution["wedge_be_stop_intent"] = {
            "client_action_id": action_id,
            "stop_price": str(proposed_stop),
            "partial_command_id": intent["command_id"],
        }
        state["execution"] = execution
        latched = self.store.save_robot_candidate_state(
            candidate.candidate_id, status="OPEN", robot_state=state,
            expected_revision=candidate.state_revision,
            updated_at_ms=max(candidate.updated_at_ms, int(time.time() * 1000)),
        )
        result = self._robot_amend_stop(
            PaperStopMutationRequest(
                ClientActionId(action_id), candidate.symbol.value, proposed_stop,
            )
        )
        # The existing action row also records no-op amendments. Preserve
        # only the missing non-no-op owner outcome in the same candidate
        # intent. Evidence failure must NEVER undo or replay an armed STOP.
        # A crash between the action commit and this evidence CAS is UNKNOWN.
        if (result.status is CommandResultStatus.COMPLETED
                and result.reason_code == "amended"
                and result.client_action_id == action_id):
            try:
                confirmed = self.store.get_protection_projection(key)
                current = self.store.get_position_projection(key)
                if (confirmed is not None and current is not None
                        and confirmed.status == "confirmed_active"
                        and confirmed.pending_command_id is None
                        and confirmed.stop_loss == proposed_stop
                        and confirmed.take_profit == projection.take_profit
                        and confirmed.version == projection.version + 1
                        and current == position):
                    execution["wedge_be_stop_intent"]["applied"] = {
                        "version": 1,
                        "previous_stop": str(projection.stop_loss),
                        "position_version": current.version,
                        "protection_version": confirmed.version,
                        "evidence_at_ms": confirmed.evidence_at_ms,
                    }
                    self.store.save_robot_candidate_state(
                        candidate.candidate_id, status="OPEN", robot_state=state,
                        expected_revision=latched.state_revision,
                        updated_at_ms=max(latched.updated_at_ms, int(time.time() * 1000)),
                    )
            except Exception:
                LOGGER.exception("Wedge BE outcome evidence unavailable")
        return CommandResult(
            action_id, result.status,
            "be_stop_amended" if result.status is CommandResultStatus.COMPLETED else "be_stop_unproven",
            "STOP amendment requested on exact remaining position",
            None, result.status is not CommandResultStatus.COMPLETED,
        )

    def _robot_wedge_manual_close_progress(self, candidate, trade) -> int:
        """Prove the exact remaining lot and every prior settled close chunk.

        An unresolved partial or latched residual chunk is never resent.
        This read-only proof is used before the first or next owner chunk.
        """
        execution = candidate.robot_state["execution"]
        partial = execution["wedge_be_partial_intent"]
        prior, facts, fills = load_wedge_residual_close_prefix(
            self.store, trade, candidate,
        )
        key = PositionKey(trade.trading_account_id, Category.LINEAR, trade.symbol, 0)
        position = self.store.get_position_projection(key)
        protection = self.store.get_protection_projection(key)
        remaining = facts.remaining_quantity - sum((f.quantity.value for f in fills), Decimal(0))
        side = PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
        if (
            remaining <= 0 or position is None or position.side is not side
            or position.sync_state not in ("synced", "synchronized")
            or position.quantity.value != remaining
            or position.version != trade.entry_position_version + 1 + len(fills)
            or position.average_entry is None or position.average_entry.value != trade.average_entry
            or position.updated_at_ms != (fills[-1] if fills else prior).exchange_timestamp_ms
        ):
            raise RuntimeError("Robot residual close position lineage unproven")
        tick_size = self._instrument_provider(trade.symbol.value).tick_size
        if not fills:
            prove_wedge_partial_remainder(self.store, trade, position, protection, tick_size=tick_size)
        else:
            expected_stop, expected_take = wedge_expected_protection_prices(trade, tick_size=tick_size)
            stop_intent = execution.get("wedge_be_stop_intent")
            if stop_intent is not None:
                if (not isinstance(stop_intent, Mapping)
                        or stop_intent.get("partial_command_id") != partial["command_id"]):
                    raise RuntimeError("Robot residual close STOP intent unproven")
                expected_stop = Decimal(str(stop_intent["stop_price"]))
            if (
                protection is None or protection.status != "confirmed_active"
                or protection.pending_command_id is not None
                or protection.stop_loss != expected_stop or protection.take_profit != expected_take
                or self.store.load_active_paper_limits(trade.trading_account_id, trade.symbol)
                or self.store.load_unresolved_paper_protection_obligations(trade.trading_account_id)
                or any(c.trading_account_id == trade.trading_account_id and c.symbol == trade.symbol
                       for c in self.store.load_unfinished_commands())
            ):
                raise RuntimeError("Robot residual close protection unproven")
        return len(fills)

    def _robot_prepare_manual_close(
        self, candidate, request: FullCloseCommandRequest,
        identity: CommandIdentityCandidate, *, chunk_index: int = 0,
    ) -> tuple[FullCloseCommandRequest, CommandIdentityCandidate]:
        """Latch the exact non-Box close identity before any Market dispatch.

        CR-ROBOT-CLOSE-ALL-MAX-QTY-001: a position whose confirmed quantity
        exceeds the instrument's own maximum Market order quantity closes as
        an ordered sequence of chunks instead of one order. ``chunk_index``
        selects which chunk this call latches/reuses. Chunk 0 performs the
        original one-time attestation against the trade's entry, unchanged
        from before chunking existed. A later chunk only extends the
        already-attested sequence -- it never re-attests entry_quantity or
        entry_position_version, since the position has legitimately moved by
        this same close's own prior chunks, not by anything else.

        A subsequent confirmation or restart reuses each chunk's first
        durable intent, never a new execution identity for the same chunk
        while this candidate remains OPEN. A pre-chunking (single-link)
        intent from an older build is read as an already-latched chunk 0 and
        extended from there, never re-derived.
        """
        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, candidate.symbol,
        )
        if (
            trade is None or trade.candidate_id != candidate.candidate_id
            or trade.pattern == "IKIGAI_BOX"
            or trade.entry_quantity is None or trade.entry_quantity <= 0
            or trade.entry_position_version is None
        ):
            raise RuntimeError("Robot manual close lacks one attested OPEN trade")
        fresh = self.store.get_robot_candidate(candidate.candidate_id)
        if fresh is None or fresh.status != "OPEN":
            raise RuntimeError("Robot manual close candidate is not OPEN")
        state = dict(fresh.robot_state or {})
        execution = dict(state.get("execution") or {})
        # A latched autonomous full close cannot be replaced by a second
        # manual close identity while its exact command/fill is unresolved.
        if "wedge_catapult_intent" in execution:
            raise RuntimeError("Robot catapult close requires reconciliation")
        partial = execution.get("wedge_be_partial_intent")
        partial_binding = {}
        if "wedge_be_partial_intent" in execution:
            if self._robot_wedge_manual_close_progress(fresh, trade) != chunk_index:
                raise RuntimeError("Robot residual close may not replay an existing chunk")
            partial_binding = {"partial_command_id": partial["command_id"]}
        intent = execution.get("robot_close_all_manual_intent")
        if isinstance(intent, Mapping):
            if (
                intent.get("trade_id") != trade.trade_id
                or intent.get("candidate_id") != fresh.candidate_id
                or intent.get("symbol") != trade.symbol.value
                or intent.get("entry_quantity") != str(trade.entry_quantity)
                or intent.get("entry_position_version") != trade.entry_position_version
            ):
                raise RuntimeError("durable Robot manual close intent conflicts with trade")
            chunks = intent.get("chunks")
            if chunks is None:
                legacy_link = intent.get("order_link_id")
                if (
                    not isinstance(intent.get("client_action_id"), str)
                    or not isinstance(intent.get("command_id"), str)
                    or not isinstance(legacy_link, str)
                ):
                    raise RuntimeError("Robot manual close intent is corrupt")
                chunks = [{
                    "client_action_id": intent["client_action_id"],
                    "command_id": intent["command_id"],
                    "order_link_id": legacy_link,
                }]
            elif not isinstance(chunks, list):
                raise RuntimeError("Robot manual close intent is corrupt")
            if chunk_index < len(chunks):
                existing = chunks[chunk_index]
                if (
                    not isinstance(existing, Mapping)
                    or not isinstance(existing.get("client_action_id"), str)
                    or not isinstance(existing.get("command_id"), str)
                    or not isinstance(existing.get("order_link_id"), str)
                ):
                    raise RuntimeError("Robot manual close intent is corrupt")
                return (
                    FullCloseCommandRequest(
                        ClientActionId(existing["client_action_id"]), trade.symbol.value,
                        quantity=request.quantity,
                    ),
                    CommandIdentityCandidate(
                        CommandId(existing["command_id"]), existing["order_link_id"],
                    ),
                )
            if chunk_index != len(chunks):
                raise RuntimeError("Robot manual close chunk sequence is out of order")
            execution["robot_close_all_manual_intent"] = {
                "trade_id": trade.trade_id,
                "candidate_id": fresh.candidate_id,
                "symbol": trade.symbol.value,
                "entry_quantity": str(trade.entry_quantity),
                "entry_position_version": trade.entry_position_version,
                **partial_binding,
                "chunks": [*chunks, {
                    "client_action_id": request.client_action_id.value,
                    "command_id": identity.command_id.value,
                    "order_link_id": identity.order_link_id,
                }],
            }
            state["execution"] = execution
            self.store.save_robot_candidate_state(
                fresh.candidate_id, status="OPEN", robot_state=state,
                expected_revision=fresh.state_revision,
                updated_at_ms=int(time.time() * 1000),
            )
            return request, identity
        if intent is not None:
            raise RuntimeError("Robot manual close intent is corrupt")
        if chunk_index != 0:
            raise RuntimeError("Robot manual close chunk sequence must start at 0")
        position = self.store.get_position_projection(PositionKey(
            self._paper_account_id, Category.LINEAR, trade.symbol, 0,
        ))
        side = (
            PositionSide.LONG if trade.direction == "LONG"
            else PositionSide.SHORT if trade.direction == "SHORT" else None
        )
        if (
            side is None or position is None or position.side is not side
            or (not partial_binding and (position.quantity.value != trade.entry_quantity
                                        or position.version != trade.entry_position_version))
        ):
            raise RuntimeError("Robot manual close position attestation differs from trade")
        execution["robot_close_all_manual_intent"] = {
            "trade_id": trade.trade_id,
            "candidate_id": fresh.candidate_id,
            "symbol": trade.symbol.value,
            "entry_quantity": str(trade.entry_quantity),
            "entry_position_version": trade.entry_position_version,
            **partial_binding,
            "chunks": [{
                "client_action_id": request.client_action_id.value,
                "command_id": identity.command_id.value,
                "order_link_id": identity.order_link_id,
            }],
        }
        state["execution"] = execution
        self.store.save_robot_candidate_state(
            fresh.candidate_id, status="OPEN", robot_state=state,
            expected_revision=fresh.state_revision,
            updated_at_ms=int(time.time() * 1000),
        )
        return request, identity

    def _robot_finalize_nonrobot_close(self, candidate, trade, position) -> bool:
        """Resolve an already-filled PAPER close without inventing Robot intent.

        The proof binds exactly one active Robot lot to one durable non-Robot
        FILLED Market command, its immutable execution, and the final Flat.
        Never sends an order, revises a fill, or infers closure from Flat alone.
        """
        account = self._paper_account_id
        symbol = trade.symbol
        active_owners = tuple(
            item for item in self.store.load_robot_candidates_for_symbol(account, symbol)
            if item.status in {"APPROVED", "OPEN"}
        )
        open_trades = tuple(
            item for item in self.store.load_open_robot_trades(account)
            if item.symbol == symbol
        )
        unique_open_owner = (
            len(active_owners) == 1
            and active_owners[0].candidate_id == candidate.candidate_id
            and active_owners[0].status == "OPEN"
            and len(open_trades) == 1
            and open_trades[0].trade_id == trade.trade_id
        )
        has_competing_work = (
            bool(self.store.load_active_paper_limits(account, symbol))
            or any(
                item.symbol == symbol
                for item in self.store.load_unresolved_paper_protection_obligations(account)
            )
            or any(
                item.symbol == symbol and item.trading_account_id == account
                for item in self.store.load_unfinished_commands()
            )
        )
        if not unique_open_owner or has_competing_work:
            return False
        try:
            entry_order_ids = robot_entry_order_ids(
                self.store, account, candidate,
                (candidate.robot_state or {}).get("execution") or {},
                entry_path=trade.entry_path,
            )
        except RobotBreakoutMonitorError:
            return False
        history = self.store.load_executions_for_symbol(account, symbol)
        if not history:
            return False
        last_order_id = history[-1].order_id.value
        if not last_order_id.startswith("paper-order-tw_"):
            return False
        command = self.store.get_paper_command_by_order_link(
            account, last_order_id[len("paper-order-"):],
        )
        proof = prove_nonrobot_robot_close(
            trade=trade, candidate=candidate, position=position,
            executions=history, command=command,
            entry_order_ids=tuple(item.value for item in entry_order_ids),
            entry_fees=self._robot_entry_fees(trade),
            unique_open_owner=unique_open_owner,
            has_competing_work=has_competing_work,
        )
        if proof is None:
            return False
        self.store.close_robot_trade(
            trade.trade_id,
            exit_time_ms=proof.exit_time_ms,
            exit_price=proof.exit_price, exit_reason="MANUAL",
            realized_pnl_usdt=proof.realized_pnl_usdt,
            realized_pnl_pct=proof.realized_pnl_pct,
            fees_costs_usdt=proof.fees_costs_usdt,
            updated_at_ms=max(
                int(time.time() * 1000), proof.exit_time_ms,
                trade.created_at_ms, candidate.updated_at_ms,
            ),
        )
        self.store.clear_paper_protection_for_flat(PositionKey(
            account, Category.LINEAR, symbol, 0,
        ))
        return True

    def _robot_finalize_manual_close(self, candidate) -> bool:
        """Finalize one MANUAL Robot trade only from its persisted PAPER fill(s)."""
        fresh = self.store.get_robot_candidate(candidate.candidate_id)
        if fresh is None or fresh.status != "OPEN":
            return False
        execution_state = (fresh.robot_state or {}).get("execution") or {}
        intent = execution_state.get("robot_close_all_manual_intent")
        if not isinstance(intent, Mapping):
            return False
        links = manual_close_intent_links(intent)
        if links is None:
            return False
        trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, fresh.symbol,
        )
        if trade is None or trade.candidate_id != fresh.candidate_id:
            return False
        position_key = PositionKey(
            self._paper_account_id, Category.LINEAR, fresh.symbol, 0,
        )
        position = self.store.get_position_projection(position_key)
        fills = tuple(
            self.store.get_execution(ExecutionDedupKey(
                self._paper_account_id, Category.LINEAR,
                ExecutionId("paper-exec-" + link),
            ))
            for link in links
        )
        entry_fees = (
            self._robot_entry_fees(trade)
            if all(fill is not None for fill in fills) else None
        )
        proof = prove_robot_manual_close(
            trade=trade, candidate=fresh, position=position,
            fills=fills, entry_fees=entry_fees, store=self.store,
        )
        if proof is None:
            return False
        self.store.close_robot_trade(
            trade.trade_id,
            exit_time_ms=proof.exit_time_ms,
            exit_price=proof.exit_price,
            exit_reason="MANUAL",
            realized_pnl_usdt=proof.realized_pnl_usdt,
            realized_pnl_pct=proof.realized_pnl_pct,
            fees_costs_usdt=proof.fees_costs_usdt,
            updated_at_ms=max(int(time.time() * 1000), proof.exit_time_ms),
        )
        self.store.clear_paper_protection_for_flat(position_key)
        return True

    def robot_close_all(
        self, request: CloseAllCommandRequest, *,
        evidence: Mapping[str, NormalizedOrderBook] | None = None,
    ) -> CloseAllCommandResponse:
        """Market-close exclusively Robot-owned open positions (close_all_now()).

        Unlike close_all(), which is account-wide, this filters strictly to
        symbols with an OPEN robot_candidates row for this account, per
        AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md v1.2 Section 4 Scope:
        manual/non-robot positions on the same PAPER account are never
        checked, cancelled, or closed by this method. If any close cannot be
        authoritatively confirmed as filled, the durable Robot admission gate
        is handed to RECONCILIATION_REQUIRED for manual resolution, per
        Section 4 -- this method never itself changes admission mode
        otherwise.

        Robot safety authority (v1.6 Section 9): deliberately never calls
        require_paper_mutations() and never executes through self.api --
        both are gated on whichever account the Workspace UI currently has
        selected, which must never be able to block Robot's own close of its
        own exposure. Uses self._robot_api (bound to self._robot_context,
        the same UI-independent PAPER context RobotPaperActionExecutor/
        _DirectRobotActionExecutor already use) instead. This does not
        change *command legality*: close_all_now()'s own durable-state
        legality check already ran in terminal.application.robot_control
        before this method is ever reached; this method only reuses the
        existing Robot-scoped execution path, never a second one.
        """
        # Full, hash-validated OPEN records: Box routing needs the immutable
        # signal snapshot and the Box close needs robot_state/state_revision,
        # none of which the lightweight active-state projection carries.
        open_candidates = sorted(
            self.store.load_robot_candidates_by_status(self._account_id, ("OPEN",)),
            key=lambda item: item.symbol.value,
        )
        # A PAPER symbol has one net position. If ownership is ambiguous,
        # never send multiple aggregate MARKET closes against that net lot.
        # Reuse the same durable ownership proof used by robot_reconcile().
        # All checks run on the serialized PAPER owner before any dispatch.
        unproven_owner_symbols = set()
        candidate_symbols = {item.symbol for item in open_candidates}
        try:
            for symbol in candidate_symbols:
                owners = active_robot_owner_candidate_ids(
                    self.store, self._account_id, symbol,
                )
                if len(owners) != 1 or any(
                    item.candidate_id != owners[0]
                    for item in open_candidates if item.symbol == symbol
                ):
                    unproven_owner_symbols.add(symbol.value)
        except Exception:
            # An unavailable ownership read is not evidence that dispatch is
            # safe; hold ALL closes until the existing reconcile path proves it.
            unproven_owner_symbols.update(symbol.value for symbol in candidate_symbols)

        # Candidate state alone is not durable trade ownership. A restart
        # can leave an OPEN candidate without a matching non-terminal Robot
        # trade, or an orphan trade without an OPEN candidate. Neither permits
        # a net-symbol close: the same ledger invariant is enforced by
        # RobotRecoveryCoordinator before publishing READY on restart.
        # This check is read-only and takes place before the first Market order.
        ledger_unproven = False
        orphan_trade_ids: tuple[str, ...] = ()
        ledger_read_failed = False
        try:
            ledger = prove_robot_open_trade_ledger(
                open_candidates,
                self.store.load_open_robot_trades(self._account_id),
            )
            ledger_unproven = not ledger.valid
            orphan_trade_ids = ledger.orphan_trade_ids
        except Exception:
            ledger_unproven = True
            ledger_read_failed = True

        # A still-working Robot ENTRY LIMIT could refill the same net position
        # after our Market close. An unresolved STOP/TAKE obligation could
        # independently submit a competing close. Fail closed before ANY Market
        # dispatch, rather than pretending the whole campaign is atomic.
        # These existing owner-store reads do not cancel or mutate any order.
        conflicting_work_symbols: set[str] = set()
        residual_progress: dict[str, int] = {}
        if candidate_symbols and not unproven_owner_symbols:
            try:
                active_entries = self.store.load_active_robot_entry_orders(self._account_id)
                obligations = self.store.load_unresolved_paper_protection_obligations(
                    self._account_id
                )
                for symbol in candidate_symbols:
                    if any(
                        "wedge_catapult_intent" in ((item.robot_state or {}).get("execution") or {})
                        for item in open_candidates if item.symbol == symbol
                    ):
                        # Whole-campaign preflight, before any second Market
                        # intent; explicit reconciliation may finalize a
                        # proven flat catapult, never blindly resubmit it.
                        conflicting_work_symbols.add(symbol.value)
                        continue
                    if (
                        any(item_symbol == symbol for item_symbol, _ in active_entries.values())
                        or any(item.symbol == symbol for item in obligations)
                    ):
                        conflicting_work_symbols.add(symbol.value)
                        continue
                    candidate = next(item for item in open_candidates if item.symbol == symbol)
                    execution = (candidate.robot_state or {}).get("execution") or {}
                    if "wedge_be_partial_intent" in execution:
                        try:
                            trade = self.store.get_open_robot_trade_for_symbol(self._paper_account_id, symbol)
                            if trade is None or trade.candidate_id != candidate.candidate_id:
                                raise RuntimeError("Robot residual close trade unproven")
                            residual_progress[symbol.value] = self._robot_wedge_manual_close_progress(candidate, trade)
                        except Exception:
                            conflicting_work_symbols.add(symbol.value)
                            continue
                    # Historical/Box entry LIMITs may predate robot_entry_orders.
                    # The runtime's existing linked-entry lookup identifies
                    # their ownership; unrelated manual and Box EXIT limits
                    # must not block a Robot close.
                    linked_entry_ids = self._robot_linked_entry_limits(symbol)
                    if linked_entry_ids and any(
                        order.order_id.value in linked_entry_ids
                        for order in self.store.load_active_paper_limits(
                            self._account_id, symbol,
                        )
                    ):
                        conflicting_work_symbols.add(symbol.value)
            except Exception:
                # An unavailable pending-work read is not proof that dispatch
                # is safe. Avoid a partial close until reconciliation succeeds.
                conflicting_work_symbols.update(
                    symbol.value for symbol in candidate_symbols
                )

        # If even one target symbol is ambiguous, do not partially dispatch.
        ownership_blocked = bool(unproven_owner_symbols)
        pending_work_blocked = bool(conflicting_work_symbols)
        results = []
        any_unconfirmed = ownership_blocked or pending_work_blocked or ledger_unproven
        for candidate in open_candidates:
            symbol = candidate.symbol.value
            digest = hashlib.sha256(
                f"{request.client_action_id.value}\0{symbol}".encode("utf-8")
            ).hexdigest()[:32]
            is_box = candidate.signal_snapshot.get("pattern") == "IKIGAI_BOX"
            try:
                if ownership_blocked or ledger_unproven or pending_work_blocked:
                    reason = (
                        "robot_owner_unproven" if ownership_blocked
                        else "robot_trade_ownership_unproven" if ledger_unproven
                        else "robot_close_work_inflight"
                    )
                    message = (
                        "Robot ownership requires reconciliation" if ownership_blocked
                        else "Robot trade ledger requires reconciliation" if ledger_unproven
                        else "Robot entry or protection work requires reconciliation"
                    )
                    result = CommandResult(
                        f"robot-close-all-{digest}",
                        CommandResultStatus.UNAVAILABLE,
                        reason, message, None, True,
                    )
                elif is_box:
                    result = self._robot_close_box_candidate(
                        candidate, evidence=(evidence or {}).get(symbol),
                    )
                else:
                    # The existing PAPER Market engine already guarantees
                    # stable order/exec identity replay. Bind it to the same
                    # operator action + symbol instead of generating a fresh
                    # order on ambiguous HTTP retry.
                    client_action_id = ClientActionId(f"robot-close-all-{digest}")
                    # Cap chunk ZERO before latching its durable identity or
                    # dispatching the first Market order. Otherwise an oversized
                    # position fails above_maximum_quantity before the chunk loop.
                    instrument = self._instrument_provider(symbol)
                    position_key = PositionKey(
                        self._account_id, Category.LINEAR, candidate.symbol, 0,
                    )
                    position = self.store.get_position_projection(position_key)
                    if position is None or position.quantity.value <= 0:
                        raise RuntimeError("Robot close quantity cannot be confirmed")
                    first_quantity = min(
                        position.quantity.value, instrument.max_market_order_quantity,
                    )
                    step = instrument.quantity_step
                    if step <= 0:
                        raise RuntimeError("invalid instrument quantity step")
                    first_quantity = (first_quantity // step) * step
                    if first_quantity <= 0:
                        raise RuntimeError("Robot close chunk below quantity step")
                    first_index = residual_progress.get(symbol, 0)
                    first_digest = digest if first_index == 0 else hashlib.sha256(
                        f"{request.client_action_id.value}\0{symbol}\0chunk{first_index}".encode("utf-8")
                    ).hexdigest()[:32]
                    first_command_id = f"cmd_{digest}" if first_index == 0 else f"cmd_{digest}_{first_index}"
                    order_link_id = f"tw_{first_digest}{sum(bytes.fromhex(first_digest)) & 0xF:x}"
                    manual_request, manual_identity = self._robot_prepare_manual_close(
                        candidate,
                        FullCloseCommandRequest(
                            client_action_id, symbol, quantity=first_quantity,
                        ),
                        CommandIdentityCandidate(
                            CommandId(first_command_id), order_link_id,
                        ),
                        chunk_index=first_index,
                    )
                    if self._robot_finalize_manual_close(candidate):
                        # A previous HTTP delivery filled every chunk of this
                        # exact durable intent; prove it without submitting
                        # another order.
                        result = CommandResult(
                            manual_request.client_action_id.value,
                            CommandResultStatus.COMPLETED,
                            "robot_manual_close_proven",
                            "Robot trade closed from durable PAPER execution",
                        )
                    else:
                        close_evidence = (evidence or {}).get(symbol)
                        evidence_kwargs = (
                            {"evidence": close_evidence} if close_evidence is not None else {}
                        )
                        result = self._robot_full_close(
                            manual_request, identity=manual_identity, **evidence_kwargs,
                        )
                        # CR-ROBOT-CLOSE-ALL-MAX-QTY-001: full_close() caps a
                        # chunk at the confirmed position quantity; PreTradeGuard
                        # separately caps it at the instrument's own maximum
                        # Market order quantity. A position larger than that
                        # maximum is therefore never fully closed by the chunk
                        # above alone -- keep submitting further bounded chunks
                        # of this SAME close while the position stays open and
                        # every chunk keeps completing; stop at the first chunk
                        # that does not (existing fail-closed escalation below
                        # is unchanged either way).
                        if result.status == CommandResultStatus.COMPLETED:
                            instrument = self._instrument_provider(symbol)
                            position_key = PositionKey(
                                self._account_id, Category.LINEAR, candidate.symbol, 0,
                            )
                            chunk_index = first_index + 1
                            # Bounded defensively; a real sequence is a handful
                            # of chunks at most (position / instrument maximum).
                            while chunk_index < 1000:
                                position = self.store.get_position_projection(position_key)
                                remaining = (
                                    position.quantity.value if position is not None
                                    else Decimal(0)
                                )
                                if remaining <= 0:
                                    break
                                chunk_quantity = (
                                    remaining if remaining <= instrument.max_market_order_quantity
                                    else instrument.max_market_order_quantity
                                )
                                step = instrument.quantity_step
                                if step > 0:
                                    chunk_quantity = (chunk_quantity // step) * step
                                if chunk_quantity <= 0:
                                    result = CommandResult(
                                        manual_request.client_action_id.value,
                                        CommandResultStatus.UNAVAILABLE,
                                        "close_chunk_below_quantity_step",
                                        "remaining quantity does not reach one quantity-step chunk",
                                        None, True,
                                    )
                                    break
                                chunk_digest = hashlib.sha256(
                                    f"{request.client_action_id.value}\0{symbol}"
                                    f"\0chunk{chunk_index}".encode("utf-8")
                                ).hexdigest()[:32]
                                chunk_link = (
                                    f"tw_{chunk_digest}"
                                    f"{sum(bytes.fromhex(chunk_digest)) & 0xF:x}"
                                )
                                chunk_request, chunk_identity = self._robot_prepare_manual_close(
                                    candidate,
                                    FullCloseCommandRequest(
                                        client_action_id, symbol, quantity=chunk_quantity,
                                    ),
                                    CommandIdentityCandidate(
                                        CommandId(f"cmd_{digest}_{chunk_index}"), chunk_link,
                                    ),
                                    chunk_index=chunk_index,
                                )
                                result = self._robot_full_close(
                                    chunk_request, identity=chunk_identity, **evidence_kwargs,
                                )
                                if result.status != CommandResultStatus.COMPLETED:
                                    break
                                chunk_index += 1
                        if (
                            result.status == CommandResultStatus.COMPLETED
                            and not self._robot_finalize_manual_close(candidate)
                        ):
                            result = CommandResult(
                                manual_request.client_action_id.value,
                                CommandResultStatus.UNKNOWN,
                                "robot_manual_close_unproven",
                                "PAPER close needs trade-ledger reconciliation",
                                getattr(result, "command_id", None),
                                True,
                            )
            except Exception as error:
                result = CommandResult(
                    f"robot-close-all-{digest}",
                    CommandResultStatus.UNAVAILABLE,
                    "box_close_failed" if is_box else "close_failed",
                    type(error).__name__,
                    None,
                    True,
                )
            results.append(result)
            if result.status != CommandResultStatus.COMPLETED:
                LOGGER.warning(
                    "Robot Close All unconfirmed symbol=%s status=%s reason_code=%s",
                    symbol, result.status.value, result.reason_code,
                )
                any_unconfirmed = True
        # Orphan trades have no OPEN candidate to generate a normal close
        # result. Surface their unresolved identities using existing result
        # fields, without sending a Market order or claiming a clean no-op.
        for trade_id in orphan_trade_ids:
            digest = hashlib.sha256(
                f"{request.client_action_id.value}\\0orphan-trade\\0{trade_id}".encode("utf-8")
            ).hexdigest()[:32]
            results.append(CommandResult(
                f"robot-close-all-{digest}",
                CommandResultStatus.UNAVAILABLE,
                "robot_trade_ownership_unproven",
                "Robot trade ledger requires reconciliation",
                None, True,
            ))
        if ledger_read_failed and not open_candidates:
            results.append(CommandResult(
                request.client_action_id.value,
                CommandResultStatus.UNAVAILABLE,
                "robot_trade_ownership_unproven",
                "Robot trade ledger is unavailable",
                None, True,
            ))
        # COMPLETED alone is insufficient evidence of FLAT: an already-flat
        # API result, stale command outcome or incomplete close can leave a
        # Robot-owned position open. Reuse the inventory read already required
        # by the existing response, without resubmitting any order.
        refreshed = None
        inventory_error = None
        try:
            refreshed = self.open_positions()
        except Exception as exc:
            # The response would have failed anyway. Preserve the Robot
            # admission fence before allowing the original failure to propagate.
            any_unconfirmed = True
            inventory_error = exc
        if refreshed is not None:
            remaining_symbols = {
                position.symbol for position in refreshed.positions
                if position.position_quantity > 0
            }
            if any(
                candidate.symbol.value in remaining_symbols
                for candidate in open_candidates
            ):
                any_unconfirmed = True
        if any_unconfirmed:
            runtime = self.store.get_robot_runtime_state(self._account_id)
            if runtime is not None and runtime.mode == "ROBOT_RUNNING":
                self.store.update_robot_runtime_state(
                    self._account_id,
                    mode="ROBOT_RUNNING",
                    recovery_status="RECONCILIATION_REQUIRED",
                    reason="close_all_now could not confirm a Robot-owned position close",
                    expected_version=runtime.version,
                    updated_at_ms=int(time.time() * 1000),
                )
        if inventory_error is not None:
            # Preserve the existing failure type rather than claiming
            # a successful Close-All with unknown inventory.
            raise inventory_error
        return CloseAllCommandResponse(
            request.client_action_id.value, tuple(results), refreshed.positions,
        )

    def robot_synchronize_pending_entries(self) -> RobotSynchronizePendingEntriesResponse:
        """Synchronously reconcile pending (``APPROVED``, not yet ``OPEN``)
        Robot candidates against the durable admission state, for
        ``pause_robot()``/``stop_robot()`` to call as part of their own
        command (AUTOPILOT_ROBOT_V0_1_ROBOT_CONTROL_DECISION.md v1.3 Section
        7): cancels a still-working/unfilled entry LIMIT, finalizes and
        protects any partially-filled quantity immediately (never left
        waiting on a Market top-up while blocked), and -- when durable mode
        is already ``ROBOT_STOPPED`` at the time this runs -- terminalizes a
        zero-exposure candidate.

        Reuses ``RobotBreakoutMonitor.tick()`` verbatim (the exact same
        admission-gate decision and ``_finalize_trade()``/
        ``_fail_closed_unprotected_fill()`` machinery the periodic background
        monitor already uses) via a throwaway, never-started monitor
        instance bound to this runtime's own store connection and
        ``_DirectRobotActionExecutor`` -- calling the real, background-thread
        monitor's ``tick()`` here would deadlock the single-consumer
        owner-thread request queue this method itself already runs on (see
        ``_DirectRobotActionExecutor``'s docstring).

        Does not itself change durable admission mode: the caller
        (``pause_robot()``/``stop_robot()``) already committed that
        transition before calling this, and is responsible for escalating to
        ``RECONCILIATION_REQUIRED`` if ``unresolved_candidate_ids`` is
        non-empty -- this method only reports what it observed.

        Robot safety authority (v1.6 Section 9): deliberately never calls
        require_paper_mutations(). This is Robot's own synchronous safety
        reconciliation and must keep working under PAUSED/RECONCILIATION_REQUIRED
        regardless of whichever account the Workspace UI currently has
        selected -- the ``_DirectRobotActionExecutor`` below already routes
        every mutation through the UI-independent ``_robot_*`` helpers, so
        this method needs no gate of its own. This is not a blanket allow
        rule: pause_robot()/stop_robot()'s own durable-state legality check
        already ran before this method was ever reached.
        """
        before = {
            item.candidate_id: item
            for item in self.store.load_active_robot_candidate_states(self._account_id)
            if item.status == "APPROVED"
        }

        # Owner thread: closed candles come only from the cache warmed off the
        # owner (a miss means "no candle yet"), catch-up only from prepared
        # evidence -- never a kline request.
        monitor = RobotBreakoutMonitor(
            lambda: self.store,
            self._account_id,
            get_closed_candle=self._owner_closed_candle,
            get_admission_catchup_candles=self.robot_catchup_evidence,
            action_executor=_DirectRobotActionExecutor(self),
            emergency_close_path=self._owner_emergency_close_path(),
            tick_size_provider=lambda symbol: self._instrument_provider(symbol).tick_size,
            clock_ms=lambda: int(time.time() * 1000),
            incident_dir=self._robot_incident_dir,
            box_impulse_paper_enabled=self._box_impulse_paper_enabled,
        )
        monitor.tick()

        # Robot-created ENTRY LIMITs that no live candidate owns (link lost between
        # submit and persist, terminal candidate, earlier failed cancel) are never
        # matched (see _robot_entry_limit_ids_fenced_by_admission); retire them here,
        # before the per-candidate pass, so a pre-entry Wedge can be proven order-free.
        cancelled_order_ids, unresolved_candidate_ids = self._robot_retire_unowned_entry_limits()
        finalized_candidate_ids: list[str] = []
        terminalized_candidate_ids: list[str] = []
        still_pending_protection: list[str] = []

        # Only candidates that were APPROVED at the start of this safety
        # pass can contribute to its result. Resolve those rows by primary key
        # after the monitor tick instead of scanning/deserializing all Robot
        # candidate history on the owner thread.
        for candidate_id, prior in before.items():
            record = self.store.get_robot_candidate(candidate_id)
            if record is None:
                unresolved_candidate_ids.append(candidate_id)
                continue

            if record.status == "OPEN":
                finalized_candidate_ids.append(record.candidate_id)
                continue
            if record.status == "INVALIDATED":
                terminalized_candidate_ids.append(record.candidate_id)
                continue
            if record.status != "APPROVED":
                continue

            execution = (record.robot_state or {}).get("execution") or {}
            if record.signal_snapshot.get("pattern") == "IKIGAI_BOX":
                source_id = execution.get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    source_id = (record.robot_state or {}).get("source_box_candidate_id")
                if not isinstance(source_id, str) or not source_id.strip():
                    unresolved_candidate_ids.append(record.candidate_id)
                    continue

                unresolved_box_limit = False
                for owner in self.store.load_box_order_ownership(source_id.strip()):
                    if owner.role != "ENTRY":
                        continue
                    order = self.store.get_paper_limit(
                        owner.order_id.value, self._account_id,
                    )
                    if order is None or order.status in INACTIVE_LIMIT_STATUSES:
                        continue
                    digest = hashlib.sha256(
                        f"{record.candidate_id}\0sync-pending-cancel\0{owner.order_id.value}".encode("utf-8")
                    ).hexdigest()[:32]
                    result = self._robot_cancel_limit(PaperLimitCancelRequest(
                        ClientActionId(f"robot-sync-box-{digest}"),
                        record.symbol.value,
                        owner.order_id.value,
                    ))
                    if result.status != CommandResultStatus.COMPLETED:
                        unresolved_box_limit = True
                    else:
                        cancelled_order_ids.append(owner.order_id.value)
                if unresolved_box_limit:
                    unresolved_candidate_ids.append(record.candidate_id)
                    continue

                try:
                    proof = self.store.prove_box_owned_position(source_id.strip())
                except Exception:
                    # A linked, never-started Box can lack its immutable
                    # baseline. Only retire after proving *no* owned orders,
                    # symbol fills, working orders or exposure; otherwise
                    # preserve fail-closed reconciliation.
                    try:
                        never_started = (
                            record.robot_state.get("phase") == "BOX_ENTRY_READY"
                            and self.store.prove_box_never_started_flat(source_id.strip())
                        )
                    except Exception:
                        never_started = False
                    if not never_started:
                        unresolved_candidate_ids.append(record.candidate_id)
                        continue
                    state = dict(record.robot_state or {})
                    box_execution = dict(state.get("execution") or {})
                    box_execution["stopped_without_entry_reason"] = (
                        "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT"
                    )
                    state["execution"] = box_execution
                    try:
                        self.store.save_robot_candidate_state(
                            record.candidate_id,
                            status="INVALIDATED",
                            robot_state=state,
                            expected_revision=record.state_revision,
                            updated_at_ms=int(time.time() * 1000),
                        )
                    except Exception:
                        unresolved_candidate_ids.append(record.candidate_id)
                        continue
                    terminalized_candidate_ids.append(record.candidate_id)
                    continue
                if proof.remaining_quantity > 0:
                    still_pending_protection.append(record.candidate_id)
                    continue

                runtime_state = self.store.get_robot_runtime_state(self._account_id)
                if (
                    runtime_state is not None
                    and runtime_state.mode == "ROBOT_STOPPED"
                    and record.status == "APPROVED"
                ):
                    state = dict(record.robot_state or {})
                    box_execution = dict(state.get("execution") or {})
                    box_execution["stopped_without_entry_reason"] = (
                        "ROBOT_STOPPED after Box pending entries were cancelled"
                    )
                    state["execution"] = box_execution
                    self.store.save_robot_candidate_state(
                        record.candidate_id,
                        status="INVALIDATED",
                        robot_state=state,
                        expected_revision=record.state_revision,
                        updated_at_ms=int(time.time() * 1000),
                    )
                    terminalized_candidate_ids.append(record.candidate_id)
                continue

            order_id = execution.get("limit_order_id")
            prior_order_id = ((prior.robot_state or {}).get("execution") or {}).get("limit_order_id")
            if order_id:
                order = self.store.get_paper_limit(order_id, self._account_id)
                if order is not None and order.status not in INACTIVE_LIMIT_STATUSES:
                    unresolved_candidate_ids.append(record.candidate_id)
                    continue
                if prior_order_id and order is not None and order.status == "cancelled":
                    cancelled_order_ids.append(order_id)

            # Still APPROVED with no active working order: either genuinely
            # resolved-and-safe (zero fill, nothing left to protect) or a
            # partial fill whose immediate finalize could not complete this
            # pass (e.g. no closed candle available yet). Never a failure by
            # itself -- no new-entry risk was left uncancelled either way --
            # but real, non-flat exposure is surfaced so the caller can make
            # it visible rather than silently asserting everything is clean.
            position_key = PositionKey(self._account_id, Category.LINEAR, record.symbol, 0)
            projection = self.store.get_position_projection(position_key)
            if projection is not None and projection.quantity.value > 0:
                still_pending_protection.append(record.candidate_id)
                continue

            if (self._terminalize_stopped_pre_entry_wedge(record, prior)
                    or self._terminalize_frozen_incident_never_traded(record)):
                terminalized_candidate_ids.append(record.candidate_id)

        return RobotSynchronizePendingEntriesResponse(
            tuple(cancelled_order_ids), tuple(finalized_candidate_ids),
            tuple(terminalized_candidate_ids), tuple(still_pending_protection),
            tuple(unresolved_candidate_ids),
        )

    _PRE_ENTRY_WEDGE_PHASES = frozenset({"WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED"})

    def _terminalize_stopped_pre_entry_wedge(self, record, prior) -> bool:
        """End a never-traded Wedge only under proven frozen admission.

        Normal ROBOT_STOPPED is already entry-fenced. During the canonical
        REQUIRED -> RECONCILING pass, allow the same terminalization only when
        Scanner is durably STOPPED and Autopilot durably OFF. Both paths then
        require symbol-scoped no-order, no-fill, no-command, no-trade, no-
        obligation and Flat evidence below. A caller timeout is not proof.
        """
        runtime_state = self.store.get_robot_runtime_state(self._account_id)
        if runtime_state is None:
            return False
        if runtime_state.mode != "ROBOT_STOPPED":
            if (runtime_state.mode, runtime_state.recovery_status) != (
                "ROBOT_RUNNING", "RECONCILING",
            ):
                return False
            scanner = self.store.get_scanner_runtime_state(self._account_id)
            autopilot = self.store.get_robot_autopilot_state(self._account_id)
            if (scanner is None or scanner.mode != "SCANNER_STOPPED"
                    or autopilot is None or autopilot.mode != "OFF"):
                return False
        state = record.robot_state or {}
        if (
            record.status != "APPROVED"
            or prior.robot_state is None
            or state.get("phase") not in self._PRE_ENTRY_WEDGE_PHASES
            or record.approved_at_ms is None
        ):
            return False
        symbol = record.symbol
        if self.store.load_active_paper_limits(self._account_id, symbol):
            return False
        if any(execution.exchange_timestamp_ms >= record.approved_at_ms
               for execution in self.store.load_executions_for_symbol(self._account_id, symbol)):
            return False
        if any(command.trading_account_id == self._account_id and command.symbol == symbol
               for command in self.store.load_unfinished_commands()):
            return False
        if self.store.get_open_robot_trade_for_symbol(self._account_id, symbol) is not None:
            return False
        if any(obligation.symbol == symbol for obligation in
               self.store.load_unresolved_paper_protection_obligations(self._account_id)):
            return False
        execution = dict(state.get("execution") or {})
        now_ms = int(time.time() * 1000)
        execution["stopped_without_entry_at_ms"] = now_ms
        execution["stopped_without_entry_reason"] = (
            "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)"
            if runtime_state.mode == "ROBOT_RUNNING" else
            "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)"
        )
        self.store.save_robot_candidate_state(
            record.candidate_id,
            status="INVALIDATED",
            robot_state={**state, "execution": execution},
            expected_revision=record.state_revision,
            updated_at_ms=now_ms,
        )
        return True

    # Bounded 2026-11-03 flat-recovery incident, never a general cancel-all.
    _FROZEN_INCIDENT_APPROVALS = frozenset({
        "1000FLOKIUSDT", "BNCUSDT", "HEMIUSDT", "INUSDT",
        "PLAYSOUTUSDT", "RUNEUSDT",
    })
    _FROZEN_INCIDENT_APPROVAL_CUTOFF_MS = 1793703654000  # 03 Nov 14:00:54 MSK snapshot

    def _terminalize_frozen_incident_never_traded(self, record) -> bool:
        """Retire only a pre-incident inert idea during canonical frozen reconcile.

        This is not a generic APPROVED-candidate cancellation. The owner Store
        independently proves no fill, non-cancelled new LIMIT, completed Market
        command, other Robot ownership, unresolved obligation or real exposure.
        """
        if (record.status != "APPROVED"
                or record.symbol.value not in self._FROZEN_INCIDENT_APPROVALS
                or type(record.approved_at_ms) is not int
                or not (0 < record.approved_at_ms <= self._FROZEN_INCIDENT_APPROVAL_CUTOFF_MS)):
            return False
        runtime = self.store.get_robot_runtime_state(self._account_id)
        scanner = self.store.get_scanner_runtime_state(self._account_id)
        autopilot = self.store.get_robot_autopilot_state(self._account_id)
        if (runtime is None
                or (runtime.mode, runtime.recovery_status)
                   != ("ROBOT_RUNNING", "RECONCILING")
                or scanner is None or scanner.mode != "SCANNER_STOPPED"
                or autopilot is None or autopilot.mode != "OFF"):
            return False
        if not self.store.prove_approved_candidate_never_traded(record):
            return False
        state = dict(record.robot_state or {})
        execution = dict(state.get("execution") or {})
        execution["stopped_without_entry_at_ms"] = int(time.time() * 1000)
        execution["stopped_without_entry_reason"] = (
            "FROZEN_20261103_RECONCILING: proved no entry in immutable PAPER ledgers"
        )
        state["execution"] = execution
        self.store.save_robot_candidate_state(
            record.candidate_id, status="INVALIDATED", robot_state=state,
            expected_revision=record.state_revision,
            updated_at_ms=execution["stopped_without_entry_at_ms"],
        )
        return True

    def _robot_reconciliation_required_state(self, reason: str):
        state = self.store.get_robot_runtime_state(self._paper_account_id)
        if state is None or state.mode != ROBOT_RUNNING:
            raise RuntimeError("Robot runtime state is unavailable during reconciliation")
        if state.recovery_status == RECONCILIATION_REQUIRED:
            return state
        if state.recovery_status != RECONCILING:
            raise RuntimeError(
                f"Robot reconciliation lost admission-closed state: {state.recovery_status}"
            )
        return self.store.update_robot_runtime_state(
            self._paper_account_id, mode=ROBOT_RUNNING,
            recovery_status=RECONCILIATION_REQUIRED, reason=reason,
            expected_version=state.version, updated_at_ms=int(time.time() * 1000),
        )

    @staticmethod
    def _robot_candidate_ownership(candidate, open_trade_candidate_ids: frozenset[str]):
        """Project a durable candidate row onto the pure predicate's input.

        Read only from the candidate's own persisted execution state. Emergency
        identity is never reconstructed from a PAPER market order_link_id: that
        id is random per dispatch and proves nothing about ownership. A field
        that is present but malformed becomes None, which leaves a partial
        marker that the predicate rejects.
        """
        execution: Mapping[str, object] = {}
        state = candidate.robot_state
        if isinstance(state, Mapping):
            value = state.get("execution")
            if isinstance(value, Mapping):
                execution = value

        def _text(key: str) -> str | None:
            value = execution.get(key)
            return value if isinstance(value, str) and value.strip() else None

        def _timestamp(key: str) -> int | None:
            value = execution.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        return CandidateOwnership(
            candidate_id=candidate.candidate_id,
            status=candidate.status,
            limit_order_id=_text("limit_order_id"),
            emergency_attempted_at_ms=_timestamp("emergency_close_attempted_at_ms"),
            emergency_closed_at_ms=_timestamp("emergency_closed_at_ms"),
            emergency_outcome=_text("emergency_close_outcome"),
            has_open_trade=candidate.candidate_id in open_trade_candidate_ids,
        )

    def _prove_robot_flat_closure(self, trade, position):
        """Gather this symbol's durable rows and ask the pure predicate."""
        open_trade = self.store.get_open_robot_trade_for_symbol(
            self._paper_account_id, trade.symbol,
        )
        open_trade_candidate_ids = (
            frozenset({open_trade.candidate_id}) if open_trade is not None else frozenset()
        )
        candidates = tuple(
            self._robot_candidate_ownership(candidate, open_trade_candidate_ids)
            for candidate in self.store.load_robot_candidates_for_symbol(
                self._paper_account_id, trade.symbol,
            )
        )
        has_unresolved_obligation = any(
            obligation.trade_id == trade.trade_id
            for obligation in self.store.load_unresolved_paper_protection_obligations(
                self._paper_account_id
            )
        )
        return prove_flat_closure(
            trade=trade,
            position=position,
            executions=self.store.load_executions_for_symbol(
                self._paper_account_id, trade.symbol,
            ),
            candidates=candidates,
            open_trade_candidate_ids=open_trade_candidate_ids,
            has_unresolved_obligation=has_unresolved_obligation,
        )

    def robot_reconcile(self) -> RobotReconcileResponse:
        """Evidence-based exit from ``RECONCILIATION_REQUIRED`` (P0.5).

        Admission stays closed for the entire pass: RobotRecoveryCoordinator
        first moves REQUIRED -> RECONCILING and deliberately holds it there.
        We then reuse the existing pending-entry Option A pass, resume durable
        protection obligations from their stable execution identities, and
        prove every surviving OPEN Robot trade still owns exactly the
        authoritative position/protection it attested at entry. Nothing in
        this method invents an exit, PnL, fee, fill, or ownership fact.
        """
        source = self.store.get_robot_runtime_state(self._paper_account_id)
        if (
            source is None
            or source.mode != ROBOT_RUNNING
            or source.recovery_status != RECONCILIATION_REQUIRED
        ):
            raise RuntimeError(
                "reconcile_robot is legal only from "
                "(ROBOT_RUNNING, RECONCILIATION_REQUIRED)"
            )

        empty_sync = RobotSynchronizePendingEntriesResponse((), (), (), (), ())
        sync = empty_sync
        closed_trade_ids: list[str] = []
        unresolved_candidate_ids: set[str] = set()
        unresolved_trade_ids: set[str] = set()
        unresolved_obligation_ids: set[str] = set()

        def response(success: bool, state, reason: str | None) -> RobotReconcileResponse:
            return RobotReconcileResponse(
                success, state.mode, state.recovery_status,
                sync.cancelled_order_ids, sync.finalized_candidate_ids,
                sync.terminalized_candidate_ids, tuple(sorted(set(closed_trade_ids))),
                tuple(sorted(unresolved_candidate_ids)),
                tuple(sorted(unresolved_trade_ids)),
                tuple(sorted(unresolved_obligation_ids)), reason,
            )

        def fail(reason: str) -> RobotReconcileResponse:
            state = self._robot_reconciliation_required_state(reason)
            return response(False, state, state.reason or reason)

        # An already FILLED, protected legacy Market entry does not need a
        # newly fetched closed candle to establish its past execution.
        # Restore its accounting while the original REQUIRED fence is held,
        # then let the normal reconcile prove the entire OPEN-trade ledger.
        # No trading command, STOP/TAKE mutation or admission transition here.
        protected_orphans = []
        for item in self.store.load_active_robot_candidate_states(self._paper_account_id):
            if item.status != "APPROVED" or not isinstance(item.robot_state, Mapping):
                continue
            execution = item.robot_state.get("execution")
            if (isinstance(execution, Mapping)
                    and execution.get("emergency_close_pending") is True
                    and str(execution.get("protection_failure", "")).startswith(
                        "POST_FILL_NET_RR_BELOW_2 rr="
                    )):
                protected_orphans.append(item.candidate_id)
        if protected_orphans:
            monitor = RobotBreakoutMonitor(
                lambda: self.store,
                self._paper_account_id,
                get_closed_candle=self._owner_closed_candle,
                action_executor=_DirectRobotActionExecutor(self),
                tick_size_provider=lambda symbol: self._instrument_provider(symbol).tick_size,
                clock_ms=lambda: int(time.time() * 1000),
            )
            for candidate_id in protected_orphans:
                record = self.store.get_robot_candidate(candidate_id)
                try:
                    restored = (
                        record is not None
                        and monitor.recover_protected_legacy_postfill(record)
                    )
                except Exception as error:
                    LOGGER.warning(
                        "Legacy protected orphan proof blocked candidate=%s error=%s",
                        candidate_id, type(error).__name__,
                    )
                    restored = False
                if not restored:
                    return response(
                        False, source,
                        "PROTECTED_POSTFILL_OWNER_PROOF_UNPROVEN: " + candidate_id,
                    )

        prepared = self._robot_recovery.reconcile_required()
        if prepared.runtime_state.recovery_status != RECONCILING:
            return response(
                False, prepared.runtime_state,
                prepared.runtime_state.reason or "Robot recovery policy could not reconcile safely",
            )

        try:
            sync = self.robot_synchronize_pending_entries()
            unresolved_candidate_ids.update(sync.unresolved_candidate_ids)
            unresolved_candidate_ids.update(sync.still_pending_protection)
            if unresolved_candidate_ids:
                return fail(
                    "reconcile_robot could not prove pending Robot entry safety: "
                    + ",".join(sorted(unresolved_candidate_ids))
                )

            # Duplicate-owner ambiguity is a pre-dispatch hard gate. An
            # already-latched protection obligation is still capable of a net
            # close, so checking ownership only after resuming obligations
            # would be too late. Never dispatch any close until every active
            # symbol proves at most one Robot owner.
            candidates = self.store.load_active_robot_candidate_states(self._paper_account_id)
            # A protection obligation can dispatch an irreversible PAPER close.
            # Before dispatch, prove that every durable OPEN Robot trade still
            # has a corresponding active owner with the same symbol. Include
            # APPROVED for the attested legacy-entry recovery path: its
            # triggered obligation must remain recoverable before the candidate
            # is terminalized. Terminal/missing/mismatched owners never qualify.
            active_by_id = {
                item.candidate_id: item.symbol
                for item in candidates if item.status in {"APPROVED", "OPEN"}
            }
            for trade in self.store.load_open_robot_trades(self._paper_account_id):
                if active_by_id.get(trade.candidate_id) != trade.symbol:
                    unresolved_trade_ids.add(trade.trade_id)
            if unresolved_trade_ids:
                return fail(
                    "reconcile_robot found OPEN trade without matching active candidate "
                    "before protection dispatch: "
                    + ",".join(sorted(unresolved_trade_ids))
                )
            symbols = sorted({
                item.symbol for item in candidates if item.status in {"APPROVED", "OPEN"}
            }, key=lambda item: item.value)
            for symbol in symbols:
                owners = active_robot_owner_candidate_ids(
                    self.store, self._paper_account_id, symbol,
                )
                if len(owners) > 1:
                    unresolved_candidate_ids.update(owners)
            if unresolved_candidate_ids:
                return fail(
                    "DUPLICATE_ROBOT_OWNER during reconcile_robot: "
                    + ",".join(sorted(unresolved_candidate_ids))
                )

            now_ms = int(time.time() * 1000)
            for obligation in self.store.load_unresolved_paper_protection_obligations(
                self._paper_account_id
            ):
                before = self.store.get_robot_trade(obligation.trade_id)
                self._dispatch_paper_protection_obligation(obligation, now_ms=now_ms)
                after = self.store.get_robot_trade(obligation.trade_id)
                if (
                    before is not None and before.exit_time_ms is None
                    and after is not None and after.exit_time_ms is not None
                ):
                    closed_trade_ids.append(after.trade_id)

            remaining_obligations = self.store.load_unresolved_paper_protection_obligations(
                self._paper_account_id
            )
            unresolved_obligation_ids.update(
                item.obligation_id for item in remaining_obligations
            )
            if unresolved_obligation_ids:
                return fail(
                    "reconcile_robot has unresolved protection obligation(s): "
                    + ",".join(sorted(unresolved_obligation_ids))
                )

            # Full, hash-validated OPEN records: the Box proof below needs the immutable
            # signal snapshot, which the lightweight active-state projection lacks.
            candidates = self.store.load_robot_candidates_by_status(
                self._paper_account_id, ("OPEN",),
            )
            ledger = prove_robot_open_trade_ledger(
                candidates, self.store.load_open_robot_trades(self._paper_account_id),
            )
            if not ledger.valid:
                unresolved_candidate_ids.update(ledger.invalid_candidate_ids)
                unresolved_trade_ids.update(ledger.invalid_trade_ids)
                return fail(
                    "reconcile_robot cannot prove OPEN Robot candidate/trade ledger: "
                    + "candidates=" + ",".join(ledger.invalid_candidate_ids)
                    + " trades=" + ",".join(ledger.invalid_trade_ids)
                )
            for candidate in candidates:
                if candidate.status != "OPEN":
                    continue
                trade = self.store.get_open_robot_trade_for_symbol(
                    self._paper_account_id, candidate.symbol,
                )
                if trade is None or trade.candidate_id != candidate.candidate_id:
                    unresolved_candidate_ids.add(candidate.candidate_id)
                    continue
                position_key = PositionKey(
                    self._paper_account_id, Category.LINEAR, candidate.symbol, 0,
                )
                position = self.store.get_position_projection(position_key)
                expected_side = (
                    PositionSide.LONG if trade.direction == "LONG" else PositionSide.SHORT
                )
                if position is not None and position.side is PositionSide.FLAT:
                    if trade.pattern == "IKIGAI_BOX":
                        source_id = candidate.signal_snapshot.get("source_box_candidate_id")
                        if not isinstance(source_id, str) or not source_id.strip():
                            unresolved_trade_ids.add(trade.trade_id)
                            continue
                        try:
                            box_proof = self.store.prove_box_owned_position(source_id.strip())
                        except Exception:
                            unresolved_trade_ids.add(trade.trade_id)
                            continue
                        if (
                            box_proof.remaining_quantity != 0
                            or box_proof.exit_quantity <= 0
                            or box_proof.average_exit is None
                            or box_proof.last_execution_at_ms is None
                            or box_proof.entry_notional <= 0
                        ):
                            unresolved_trade_ids.add(trade.trade_id)
                            continue

                        obligation = self.store.get_paper_protection_obligation_for_trade(
                            trade.trade_id
                        )
                        if obligation is not None:
                            exit_reason = obligation.winning_leg
                        else:
                            execution = (candidate.robot_state or {}).get("execution") or {}
                            if isinstance(execution.get("box_emergency_close_intent"), Mapping):
                                exit_reason = "EMERGENCY_PROTECTION_FAILURE"
                            elif sum(box_proof.exit_by_slot, Decimal("0")) == box_proof.entry_quantity:
                                exit_reason = "TAKE"
                            else:
                                unresolved_trade_ids.add(trade.trade_id)
                                continue
                        if exit_reason not in {
                            "STOP", "TAKE", "EMERGENCY_CLOSE",
                            "EMERGENCY_PROTECTION_FAILURE",
                        }:
                            unresolved_trade_ids.add(trade.trade_id)
                            continue

                        realized_pct = (
                            (box_proof.realized_pnl - box_proof.accumulated_fee)
                            / box_proof.entry_notional
                            * Decimal("100")
                        )
                        _, newly_closed = self.store.close_robot_trade(
                            trade.trade_id,
                            exit_time_ms=box_proof.last_execution_at_ms,
                            exit_price=box_proof.average_exit,
                            exit_reason=exit_reason,
                            realized_pnl_usdt=box_proof.realized_pnl,
                            realized_pnl_pct=realized_pct,
                            fees_costs_usdt=box_proof.accumulated_fee,
                            updated_at_ms=max(now_ms, box_proof.last_execution_at_ms),
                        )
                        self.store.clear_paper_protection_for_flat(position_key)
                        if newly_closed:
                            closed_trade_ids.append(trade.trade_id)
                        continue

                    # A Close-All intent was committed before its Market fill.
                    # Resume only the exact proven execution; never dispatch
                    # a replacement close during operator reconciliation.
                    if self._robot_finalize_catapult(candidate):
                        closed_trade_ids.append(trade.trade_id)
                        continue
                    if self._robot_finalize_manual_close(candidate):
                        closed_trade_ids.append(trade.trade_id)
                        continue

                    # Generic PAPER commands can flatten a Robot lot without
                    # a previously committed Robot-specific manual intent.
                    # Require independent command/fill/entry ownership proof.
                    if self._robot_finalize_nonrobot_close(candidate, trade, position):
                        closed_trade_ids.append(trade.trade_id)
                        continue

                    # Non-Box aggregate emergency-close recovery retains the
                    # existing flat-closure predicate.
                    evidence = self._prove_robot_flat_closure(trade, position)
                    if evidence is not None:
                        _, newly_closed = self.store.close_robot_trade(
                            trade.trade_id,
                            exit_time_ms=evidence.exit_time_ms,
                            exit_price=evidence.exit_price,
                            exit_reason=evidence.exit_reason,
                            realized_pnl_usdt=evidence.realized_pnl_usdt,
                            realized_pnl_pct=evidence.realized_pnl_pct,
                            fees_costs_usdt=evidence.fees_costs_usdt,
                            updated_at_ms=evidence.exit_time_ms,
                        )
                        if newly_closed:
                            closed_trade_ids.append(trade.trade_id)
                        continue
                    unresolved_trade_ids.add(trade.trade_id)
                    continue
                if trade.pattern == "IKIGAI_BOX":
                    source_id = candidate.signal_snapshot.get("source_box_candidate_id")
                    if not isinstance(source_id, str) or not source_id.strip():
                        unresolved_trade_ids.add(trade.trade_id)
                        continue
                    try:
                        box_proof = self.store.prove_box_owned_position(source_id.strip())
                    except Exception:
                        unresolved_trade_ids.add(trade.trade_id)
                        continue
                    if (
                        position is None
                        or position.quantity.value <= 0
                        or position.side is not expected_side
                        or box_proof.remaining_quantity != position.quantity.value
                    ):
                        unresolved_trade_ids.add(trade.trade_id)
                        continue
                    protection = self.store.get_protection_projection(position_key)
                    if protection is None:
                        unresolved_trade_ids.add(trade.trade_id)
                        continue
                    instrument = self._instrument_provider(trade.symbol.value)
                    closing_side = (
                        OrderSide.SELL
                        if expected_side is PositionSide.LONG
                        else OrderSide.BUY
                    )
                    expected_stop = normalize_limit_price(
                        trade.stop_price, instrument.tick_size, closing_side,
                    )
                    if (
                        protection.stop_loss != expected_stop
                        or protection.take_profit is not None
                    ):
                        unresolved_trade_ids.add(trade.trade_id)
                        continue

                    frozen_quantities = candidate.signal_snapshot.get("plan", {}).get(
                        "limit_quantities"
                    )
                    if not isinstance(frozen_quantities, list) or len(frozen_quantities) != 4:
                        unresolved_trade_ids.add(trade.trade_id)
                        continue
                    ownership = self.store.load_box_order_ownership(source_id.strip())
                    exits_by_slot = {
                        owner.slot: owner.order_id
                        for owner in ownership
                        if owner.role == "EXIT" and owner.slot in {1, 2, 3, 4}
                    }
                    paired_ok = True
                    for slot, frozen_quantity in enumerate(frozen_quantities, start=1):
                        planned = Decimal(str(frozen_quantity))
                        if (
                            box_proof.entry_by_slot[slot - 1] == planned
                            and box_proof.exit_by_slot[slot - 1] == 0
                        ):
                            order_id = exits_by_slot.get(slot)
                            order = (
                                self.store.get_paper_limit(order_id.value, self._paper_account_id)
                                if order_id is not None else None
                            )
                            if (
                                order is None
                                or order.status in INACTIVE_LIMIT_STATUSES
                                or order.quantity != planned
                                or order.price != trade.take_price
                            ):
                                paired_ok = False
                                break
                    if not paired_ok:
                        unresolved_trade_ids.add(trade.trade_id)
                    continue

                execution_state = (candidate.robot_state or {}).get("execution") or {}
                if isinstance(execution_state, Mapping) and "wedge_catapult_intent" in execution_state:
                    unresolved_trade_ids.add(trade.trade_id)
                    continue
                if (isinstance(execution_state, Mapping)
                        and "wedge_be_partial_intent" in execution_state):
                    try:
                        prove_wedge_partial_remainder(
                            self.store, trade, position,
                            self.store.get_protection_projection(position_key),
                            tick_size=self._instrument_provider(trade.symbol.value).tick_size,
                        )
                    except Exception:
                        unresolved_trade_ids.add(trade.trade_id)
                    # Explicit reconciliation remains PAUSED; no STOP/TAKE
                    # mutation or second partial may be performed here.
                    continue

                if (
                    position is None
                    or position.quantity.value <= 0
                    or trade.entry_quantity is None
                    or trade.entry_position_version is None
                    or position.side is not expected_side
                    or position.quantity.value != trade.entry_quantity
                    or position.version != trade.entry_position_version
                ):
                    unresolved_trade_ids.add(trade.trade_id)
                    continue
                protection = self.store.get_protection_projection(position_key)
                if protection is None:
                    unresolved_trade_ids.add(trade.trade_id)
                    continue

                instrument = self._instrument_provider(trade.symbol.value)
                closing_side = (
                    OrderSide.SELL
                    if expected_side is PositionSide.LONG
                    else OrderSide.BUY
                )
                expected_stop = normalize_limit_price(
                    trade.stop_price, instrument.tick_size, closing_side,
                )
                expected_take = normalize_limit_price(
                    trade.take_price, instrument.tick_size, closing_side,
                )
                if (
                    protection.stop_loss != expected_stop
                    or protection.take_profit != expected_take
                ):
                    unresolved_trade_ids.add(trade.trade_id)

            if unresolved_candidate_ids or unresolved_trade_ids:
                identities = sorted(unresolved_candidate_ids | unresolved_trade_ids)
                return fail(
                    "reconcile_robot cannot prove Robot ownership/protection for: "
                    + ",".join(identities)
                )

            current = self.store.get_robot_runtime_state(self._paper_account_id)
            if current is None or current.mode != ROBOT_RUNNING:
                raise RuntimeError("Robot runtime state disappeared during reconciliation")
            if current.recovery_status == RECONCILIATION_REQUIRED:
                return response(
                    False, current,
                    current.reason or "Robot reconciliation re-entered RECONCILIATION_REQUIRED",
                )
            if current.recovery_status != RECONCILING:
                raise RuntimeError(
                    f"Robot reconciliation cannot complete from {current.recovery_status}"
                )
            paused = self.store.update_robot_runtime_state(
                self._paper_account_id, mode=ROBOT_RUNNING, recovery_status=PAUSED,
                reason=None, expected_version=current.version,
                updated_at_ms=int(time.time() * 1000),
            )
            return response(True, paused, None)
        except Exception as exc:
            reason = str(exc).strip() or type(exc).__name__
            try:
                return fail(f"reconcile_robot failed closed: {reason}")
            except Exception:
                raise RuntimeError(
                    "reconcile_robot failed and durable RECONCILIATION_REQUIRED "
                    "could not be preserved"
                ) from exc

    def create_limit(self, request: LimitCommandRequest) -> PaperLimitMutationResult:
        self.require_paper_mutations()
        return self._create_limit(request, self._context)

    def _robot_create_limit(self, request: LimitCommandRequest) -> PaperLimitMutationResult:
        # Every Robot LIMIT created here is an ENTRY (Box writes its own through
        # Box ownership); the store records origin and admission epoch with it.
        return self._create_limit(request, self._robot_context, robot_entry=True)

    def _create_limit(
        self, request: LimitCommandRequest, context_provider: PaperCommandContextProvider,
        *, robot_entry: bool = False, admission_transaction: bool = False,
    ) -> PaperLimitMutationResult:
        symbol = request.symbol.strip().upper()
        if request.time_in_force is not TimeInForce.GTC:
            raise ValueError("PAPER Limit supports GTC only")
        context = context_provider.context_for(symbol)
        volume = (
            NotionalIntent(request.volume.amount)
            if request.volume.unit.value == "usdt"
            else WorkingVolumeIntent(request.volume.amount, context.one_wv_usdt)
        )
        decision = self._guard.evaluate(
            PreTradeIntent(
                symbol, request.side, OrderKind.LIMIT, volume,
                request.sizing_reference_price, request.limit_price,
            ),
            context.pretrade,
        )
        if not decision.admitted:
            code = decision.reason_code.value if decision.reason_code else "blocked"
            return PaperLimitMutationResult(
                request.client_action_id.value, CommandResultStatus.BLOCKED, code, None,
            )
        admitted = decision.request
        assert admitted is not None and admitted.normalized_limit_price is not None
        if not robot_entry and self.store.robot_symbol_quarantine_candidate_ids(
            self._paper_account_id, Symbol(symbol),
        ):
            return PaperLimitMutationResult(
                request.client_action_id.value, CommandResultStatus.BLOCKED,
                "robot_symbol_quarantined", None,
            )
        fingerprint = _fingerprint(
            symbol, request.side.value, str(request.volume.amount), request.volume.unit.value,
            str(admitted.normalized_limit_price), request.time_in_force.value,
        )
        order_id = OrderId(f"paper-limit-{admitted.identity.order_link_id}")
        order, created = self.store.create_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=fingerprint,
            order_id=order_id,
            order_link_id=admitted.identity.order_link_id,
            trading_account_id=self._account_id,
            symbol=Symbol(symbol), side=request.side,
            price=admitted.normalized_limit_price,
            quantity=admitted.final_quantity,
            created_at_ms=int(time.time() * 1000),
            robot_entry=robot_entry,
            **({"admission_transaction": True} if admission_transaction else {}),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "created" if created else "duplicate_action", order.order_id.value,
        )

    def cancel_limit(self, request: PaperLimitCancelRequest) -> PaperLimitMutationResult:
        self.require_paper_mutations()
        return self._cancel_limit(request)

    def _robot_cancel_limit(self, request: PaperLimitCancelRequest) -> PaperLimitMutationResult:
        return self._cancel_limit(request)

    def _cancel_limit(self, request: PaperLimitCancelRequest) -> PaperLimitMutationResult:
        symbol = request.symbol.strip().upper()
        existing = self.store.get_paper_limit(request.order_id, self._account_id)
        if existing is not None and existing.symbol.value != symbol:
            raise ValueError("order symbol does not match")
        fingerprint = _fingerprint(symbol, request.order_id)
        order, changed = self.store.cancel_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=fingerprint,
            order_id=OrderId(request.order_id),
            trading_account_id=self._account_id,
            updated_at_ms=int(time.time() * 1000),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "cancelled" if changed and order is not None and order.status == "cancelled" else "already_absent",
            request.order_id,
        )

    def amend_limit(self, request: PaperLimitAmendRequest) -> PaperLimitMutationResult:
        self.require_paper_mutations()
        return self._amend_limit(request, self._context)

    def _robot_amend_limit(
        self, request: PaperLimitAmendRequest,
    ) -> PaperLimitMutationResult:
        return self._amend_limit(request, self._robot_context, robot_amend=True)

    def _amend_limit(
        self,
        request: PaperLimitAmendRequest,
        context_provider: PaperCommandContextProvider,
        *, robot_amend: bool = False,
    ) -> PaperLimitMutationResult:
        symbol = request.symbol.strip().upper()
        existing = self.store.get_paper_limit(request.order_id, self._account_id)
        if existing is None or existing.status != "open":
            raise ValueError("PAPER limit is missing or inactive")
        if existing.symbol.value != symbol:
            raise ValueError("order symbol does not match")
        if not robot_amend and self.store.robot_symbol_quarantine_candidate_ids(
            self._paper_account_id, Symbol(symbol),
        ):
            return PaperLimitMutationResult(
                request.client_action_id.value, CommandResultStatus.BLOCKED,
                "robot_symbol_quarantined", existing.order_id.value,
            )
        context = context_provider.context_for(symbol)
        normalized_price = normalize_limit_price(
            request.limit_price, context.pretrade.instrument.tick_size, existing.side,
        )
        decision = self._guard.evaluate(
            PreTradeIntent(
                symbol, existing.side, OrderKind.LIMIT,
                NotionalIntent(existing.quantity * normalized_price), normalized_price,
                request.limit_price,
            ),
            context.pretrade,
        )
        if not decision.admitted:
            code = decision.reason_code.value if decision.reason_code else "blocked"
            return PaperLimitMutationResult(
                request.client_action_id.value, CommandResultStatus.BLOCKED, code,
                existing.order_id.value,
            )
        admitted = decision.request
        assert admitted is not None and admitted.normalized_limit_price is not None
        fingerprint = _fingerprint(
            symbol, request.order_id, str(admitted.normalized_limit_price),
        )
        amended, changed = self.store.amend_paper_limit(
            client_action_id=request.client_action_id.value,
            request_fingerprint=fingerprint,
            order_id=existing.order_id,
            trading_account_id=self._account_id,
            price=admitted.normalized_limit_price,
            updated_at_ms=int(time.time() * 1000),
        )
        return PaperLimitMutationResult(
            request.client_action_id.value, CommandResultStatus.COMPLETED,
            "amended" if changed else "duplicate_action", amended.order_id.value,
        )

    def create_stop(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("stop", "create", request)

    def amend_stop(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("stop", "amend", request)

    def delete_stop(self, request: PaperStopDeleteRequest) -> PaperStopMutationResult:
        return self._delete_protection("stop", request)

    def create_take(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("take", "create", request)

    def amend_take(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("take", "amend", request)

    def _robot_create_stop(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("stop", "create", request, context_provider=self._robot_context)

    def _robot_amend_stop(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("stop", "amend", request, context_provider=self._robot_context)

    def _robot_create_take(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("take", "create", request, context_provider=self._robot_context)

    def _robot_amend_take(self, request: PaperStopMutationRequest) -> PaperStopMutationResult:
        return self._mutate_protection("take", "amend", request, context_provider=self._robot_context)

    def delete_take(self, request: PaperStopDeleteRequest) -> PaperStopMutationResult:
        return self._delete_protection("take", request)

    def _delete_protection(
        self, leg: str, request: PaperStopDeleteRequest,
    ) -> PaperStopMutationResult:
        self.require_paper_mutations()
        symbol = request.symbol.strip().upper()
        context = self._context.context_for(symbol)
        fingerprint = _fingerprint(symbol, "delete") if leg == "stop" else _fingerprint(symbol, leg, "delete")
        _, changed, replayed = self.store.mutate_paper_protection_leg(
            client_action_id=request.client_action_id.value,
            request_fingerprint=fingerprint,
            operation="delete",
            position_key=context.pretrade.position_key,
            leg=leg,
            trigger=None,
            updated_at_ms=int(time.time() * 1000),
        )
        return PaperStopMutationResult(
            request.client_action_id.value,
            CommandResultStatus.COMPLETED,
            "duplicate_action" if replayed else "deleted" if changed else "already_absent",
        )

    def _mutate_protection(
        self, leg: str, operation: str, request: PaperStopMutationRequest,
        *, context_provider: PaperCommandContextProvider | None = None,
    ) -> PaperStopMutationResult:
        if context_provider is None:
            self.require_paper_mutations()
            context_provider = self._context
        symbol = request.symbol.strip().upper()
        context = context_provider.context_for(symbol)
        normalized = normalize_paper_protection_trigger(
            context.position, context.instrument, request.trigger_price, leg,
        )
        fingerprint = (
            _fingerprint(symbol, operation, str(normalized))
            if leg == "stop"
            else _fingerprint(symbol, leg, operation, str(normalized))
        )
        _, changed, replayed = self.store.mutate_paper_protection_leg(
            client_action_id=request.client_action_id.value,
            request_fingerprint=fingerprint,
            operation=operation,
            position_key=context.pretrade.position_key,
            leg=leg,
            trigger=normalized,
            updated_at_ms=int(time.time() * 1000),
        )
        return PaperStopMutationResult(
            request.client_action_id.value,
            CommandResultStatus.COMPLETED,
            ("duplicate_action" if replayed or not changed
             else {"create": "created", "amend": "amended"}[operation]),
        )

    def close(self) -> None:
        producer_stopped = self._wedge_terminal_producer.close()
        self._robot_breakout_monitor.close()
        self._scanner_control.close()
        self.store.close()
        if self._live_account_store is not None:
            self._live_account_store.close()
        if not producer_stopped:
            # Everything else is closed; do not report this shutdown as clean.
            raise RuntimeError("Wedge terminal producer did not stop within its close timeout")


def _fingerprint(*values: str) -> str:
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()
