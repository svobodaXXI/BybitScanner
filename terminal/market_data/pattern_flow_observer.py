"""Read-only market-flow overlay for already approved Robot pattern candidates.

One bounded public-data probe on the existing WebSocket, or reuse an
existing context. No Scanner signal, candidate,
order, admission or STOP/TAKE authority. REST reads stay off-owner.
Missing or uncertain data never creates independent IMPULSE_FLOW trading.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable, Mapping

from robot_entry_flow_evidence import (
    CandidateBoundFlowEvidence, FlowTransition, TakerPrint,
    aggregate_taker_prints, compare_flow_windows, existing_pattern_entry_scope,
    canonical_host_breakout_known_at_ms, observe_post_breakout_impulse_timing,
    PatternImpulseTimingResearch,
)
from robot_state_machine import TRIANGLE_PATTERNS
from terminal.domain.models import TradingAccountId
from terminal.market_data.impulse_observation import ObservedPrint
from terminal.market_data.liquidation_observation import (
    LiquidationLease, liquidation_archive_window,
)
from terminal.market_data.pattern_flow_shadow_evidence import window_digest
from terminal.market_data.research_l2_rest_anchor import _valid_side, _vendor_id
from terminal.market_data.private_box_host_evidence import inspect_private_box_receipts
from terminal.market_data.impulse_producer import certified_snapshot
from terminal.market_data.passive_box_replay import (
    BoxL200PrintJoin, BoxRecentPrintJoin, L200BookCursor,
    RECENT_BOX_MAX_AGE_MS, RECENT_BOX_WINDOW_MS, join_box_l200_certified_prints,
    recent_box_window, join_box_recent_prints,
    recent_triangle_window, join_triangle_recent_prints, triangle_recent_directions,
    native_boundary_window_actionable, native_fixed_window_actionable, native_ack_bound,
    native_box_liquidity_hint,
    native_window_failure_detail,
    recent_wedge_window, join_wedge_recent_prints, wedge_recent_directions,
    recent_l_shape_window, join_l_shape_recent_prints, l_shape_recent_directions,
    recent_mirror_window, join_mirror_recent_prints, mirror_recent_directions,
    recent_head_shoulders_window, join_head_shoulders_recent_prints,
    head_shoulders_recent_directions, head_shoulders_recent_scope,
)
from terminal.persistence.sqlite_store import SQLiteStore


LOGGER = logging.getLogger(__name__)

# Diagnostic only: a synchronous observer callback owns one refusal slot.
# The serialized owner already returns its reason to the off-owner dispatcher;
# do not add another owner callback, queue, database write or pin.
_BOUNDARY_REFUSAL_CONTEXT: ContextVar[tuple | None] = ContextVar(
    "native_boundary_refusal_context", default=None,
)


def note_boundary_owner_refusal(record, reason: str) -> None:
    """Retain the first canonical reason for the exact in-flight observer call."""
    context = _BOUNDARY_REFUSAL_CONTEXT.get()
    if (context is None or context[0] is not record or context[1]
            or type(reason) is not str or not 0 < len(reason) <= 64
            or not reason.startswith(("MONITOR_", "DISPATCH_", "OWNER_", "COMMIT_"))
            or not reason.isascii()
            or any(not (ch.isupper() or ch.isdigit() or ch == "_") for ch in reason)):
        return
    context[1].append(reason)


BASE_URL = "https://api.bybit.com"
_PAPER = TradingAccountId("paper")
MAX_CANDIDATES_PER_PASS = 1
_HEAD_SHOULDERS_PATTERNS = ("Head and Shoulders", "Inverse Head and Shoulders")
# One complete 20s recent window plus two existing 8s observer passes.
# Rotation is scheduling only, not a shorter market-evidence requirement.
NATIVE_PROBE_TURN_MS = RECENT_BOX_WINDOW_MS + 2 * 8_000
# Coalesce ingress bursts; bound off-ingress candidate/DB work independently
# of the existing eight-second shared REST request interval.
NATIVE_EVENT_MIN_IDLE_S = 1.0
BOX_ARCHIVE_SLOTS = 16
BOX_SAMPLE_MAX_BYTES = 8 * 1024 * 1024
NATIVE_REFUSAL_INTERVAL_MS = 60_000
NATIVE_REFUSAL_MAX_BYTES = 1024 * 1024
NATIVE_REFUSAL_MAX_BOOK_FRAMES = 256
NATIVE_REFUSAL_MAX_BOOK_LEVELS = 8192
PATTERN_FLOW_PAPER_OPT_IN = "BYBITSCANNER_ROBOT_PATTERN_FLOW_PAPER_AUTO"
IMPULSE_EARLY_PAPER_OPT_IN = "BYBITSCANNER_ROBOT_IMPULSE_EARLY_PAPER_AUTO"
BOX_LIQUIDATION_PAPER_OPT_IN = "BYBITSCANNER_BOX_LIQUIDATION_CAPTURE_PAPER"


def pattern_flow_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Explicit owner-approved PAPER opt-in; OFF for any other value."""
    values = os.environ if environ is None else environ
    return values.get(PATTERN_FLOW_PAPER_OPT_IN) == "1"


def impulse_early_paper_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Early PAPER entries need TWO explicit gates; source-only is insufficient.

    The enabled policy is still subordinate to native Robot admission, the
    source certificate, protection coverage and actual order preflight.
    """
    values = os.environ if environ is None else environ
    return (pattern_flow_enabled(values)
            and values.get(IMPULSE_EARLY_PAPER_OPT_IN) == "1")



def source_coverage_audit(
    candidates: tuple, contexts: tuple, *, now_ms: int,
) -> dict[str, object]:
    """Read-only, aggregate pre-REST coverage for ALL executable Robot families.

    Diagnostics only: neither a market subscription nor two observed windows
    can prove complete prints. Counts NEVER authorize an entry or PAPER.
    No raw trade, candidate identity, symbol or private payload is returned.
    """
    if type(now_ms) is not int or now_ms < 120_000:
        raise ValueError("source coverage clock must be an integer >= 120000")
    closed = now_ms // 60_000 * 60_000
    subscribed = {ctx.symbol: ctx for ctx in contexts}
    counts = {
        "approved_exact_scope": 0,
        "missing_subscription": 0,
        "unready_subscription": 0,
        "invalid_observation": 0,
        "missing_two_closed_minutes": 0,
        "window_present_needs_rest_parity": 0,
        "buffer_at_limit": 0,
    }
    for candidate in candidates:
        scope = existing_pattern_entry_scope(candidate)
        if scope is None:
            continue
        counts["approved_exact_scope"] += 1
        context = subscribed.get(scope.symbol)
        if context is None:
            counts["missing_subscription"] += 1
            continue
        if (context.trades_subscription_state != "SUBSCRIBED"
                or context.trade_bootstrap_complete is not True):
            counts["unready_subscription"] += 1
            continue
        observed = context.impulse_observation.snapshot()
        prints = observed.get("prints") if isinstance(observed, dict) else None
        if (not isinstance(observed, dict)
                or observed.get("symbol") != scope.symbol
                or type(observed.get("generation")) is not int
                or type(observed.get("invalid_frames")) is not int
                or observed["invalid_frames"] != 0
                or not isinstance(prints, tuple)):
            counts["invalid_observation"] += 1
            continue
        capacity = observed.get("buffer_capacity", 512)
        if type(capacity) is not int or capacity not in (512, 1000):
            counts["invalid_observation"] += 1
            continue
        if len(prints) >= capacity:
            # Capacity is a warning, not a claim of source completeness.
            # The opt-in exact window can hold 1000, but REST must still
            # independently bracket both minutes with its own <=1000 page.
            counts["buffer_at_limit"] += 1
        previous = any(
            closed - 120_000 <= getattr(p, "timestamp_ms", -1) < closed - 60_000
            for p in prints
        )
        current = any(
            closed - 60_000 <= getattr(p, "timestamp_ms", -1) < closed
            for p in prints
        )
        if not previous or not current:
            counts["missing_two_closed_minutes"] += 1
        else:
            # Actual admission still needs exact REST and M1 parity, receipt
            # cutoff and same-generation proof. This is NOT source-complete.
            counts["window_present_needs_rest_parity"] += 1
    return {
        "status": "SOURCE_COVERAGE_DIAGNOSTIC_ONLY",
        "scope": "APPROVED_CANONICAL_PATTERN_ENTRY_CANDIDATES",
        "counts": counts,
        "source_complete": False,
        "trading_authorized": False,
    }


def read_approved_pattern_candidates(database_path: Path) -> tuple:
    """Read approved candidates from immutable, query-only SQLite connection.

    Crucially, SQLiteStore.open() is NOT used here: that can create indexes.
    No mutations, owner callbacks, runtime locks or schema changes.
    """
    path = Path(database_path)
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True,
        timeout=1, isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=1000")
        store = SQLiteStore(connection, path, 1000)
        return store.load_robot_candidates_by_status(account, ("APPROVED",))
    finally:
        connection.close()



def _validate_flow_account(account):
    if not isinstance(account, TradingAccountId) or not (
            account == _PAPER or (account.value.startswith("simulation:")
                                  and len(account.value) > len("simulation:"))):
        raise ValueError("unsupported passive flow account")


def read_active_pattern_candidates(database_path: Path, *, account=_PAPER) -> tuple:
    """Query-only source for the SAME Robot APPROVED and OPEN host IDs."""
    _validate_flow_account(account)
    path = Path(database_path)
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True,
        timeout=1, isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=1000")
        store = SQLiteStore(connection, path, 1000)
        return store.load_robot_candidates_by_status(account, ("APPROVED", "OPEN"))
    finally:
        connection.close()


def read_box_capture_hosts(database_path: Path, now_ms: int, *, candidate_id: str | None = None, account=_PAPER) -> tuple:
    """Exact eligible Box hosts and READY epoch from one query-only snapshot."""
    _validate_flow_account(account)
    path = Path(database_path)
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True,
        timeout=1, isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        store = SQLiteStore(connection, path, 1000)
        with store.read_snapshot():
            state = store.get_robot_runtime_state(account)
            if (state is None or state.mode != "ROBOT_RUNNING"
                    or state.recovery_status != "READY"):
                return ()
            records = (store.load_robot_candidates_by_status(account, ("APPROVED",))
                       if candidate_id is None else (store.get_robot_candidate(candidate_id),))
            return tuple(
                (record, state.version)
                for record in records
                if record is not None and record.trading_account_id == account
                and record.candidate_id.startswith("box-robot-")
                and inspect_private_box_receipts(
                    store.get_robot_candidate, lambda _: None,
                    candidate_id=record.candidate_id, observed_at_ms=now_ms,
                    **({} if account == _PAPER else {"simulation_account": account.value}),
                ).status == "NO_RECEIPT"
            )
    finally:
        connection.close()


def read_triangle_flow_hosts(database_path: Path, now_ms: int, *, candidate_id: str) -> tuple:
    return _read_boundary_flow_hosts(
        database_path, now_ms, candidate_id=candidate_id, directions=triangle_recent_directions)


def read_wedge_flow_hosts(database_path: Path, now_ms: int, *, candidate_id: str, account=_PAPER) -> tuple:
    return _read_boundary_flow_hosts(
        database_path, now_ms, candidate_id=candidate_id, directions=wedge_recent_directions, account=account)


def read_l_shape_flow_hosts(database_path: Path, now_ms: int, *, candidate_id: str) -> tuple:
    return _read_boundary_flow_hosts(
        database_path, now_ms, candidate_id=candidate_id, directions=l_shape_recent_directions)


def read_mirror_flow_hosts(database_path: Path, now_ms: int, *, candidate_id: str) -> tuple:
    return _read_boundary_flow_hosts(
        database_path, now_ms, candidate_id=candidate_id, directions=mirror_recent_directions)


def read_head_shoulders_flow_hosts(database_path: Path, now_ms: int, *, candidate_id: str) -> tuple:
    return _read_boundary_flow_hosts(
        database_path, now_ms, candidate_id=candidate_id, directions=head_shoulders_recent_directions)


def _read_boundary_flow_hosts(database_path, now_ms, *, candidate_id, directions, account=_PAPER):
    """Exact approved account host and READY epoch from a query-only snapshot."""
    _validate_flow_account(account)
    if account != _PAPER and directions is not wedge_recent_directions:
        raise ValueError("unsupported simulation boundary reader")
    path = Path(database_path)
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True,
        timeout=1, isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        store = SQLiteStore(connection, path, 1000)
        with store.read_snapshot():
            runtime = store.get_robot_runtime_state(account)
            if (runtime is None or runtime.mode != "ROBOT_RUNNING"
                    or runtime.recovery_status != "READY"):
                return ()
            record = store.get_robot_candidate(candidate_id)
            if (record is None or record.trading_account_id != account
                    or not directions(record, decision_ms=now_ms,
                        **({} if account == _PAPER else {"account": account.value}))):
                return ()
            return ((record, runtime.version),)
    finally:
        connection.close()


def _open_wedge_flow_scope(record) -> bool:
    """Causal OPEN source observation only; no authority over its actual trade."""
    try:
        state, snapshot = record.robot_state, record.signal_snapshot
        return (
            record.status == "OPEN"
            and isinstance(state, Mapping) and isinstance(snapshot, Mapping)
            and snapshot.get("pattern") in ("Falling Wedge", "Rising Wedge")
            and state.get("direction") == (
                "LONG" if snapshot["pattern"] == "Falling Wedge" else "SHORT"
            )
            and state.get("pattern", snapshot.get("pattern")) == snapshot.get("pattern")
            and state.get("phase") in ("OPEN", "WAITING_RETEST", "RETEST_DETECTED")
            and isinstance(record.candidate_id, str) and bool(record.candidate_id)
            and type(record.state_revision) is int and record.state_revision >= 0
            and isinstance(record.symbol.value, str)
            and record.symbol.value.endswith("USDT")
        )
    except (AttributeError, KeyError, TypeError):
        return False


# Sub-minute observation only. These local windows are intentionally NOT
# equivalent to independent REST+closed-M1 certification or entry authority.
EARLY_PREVIEW_WINDOW_MS = 15_000
EARLY_PREVIEW_MAX_LAST_RECEIPT_AGE_MS = 5_000


@dataclass(frozen=True, slots=True)
class EarlyPatternFlowPreview:
    candidate_id: str
    state_revision: int
    symbol: str
    direction: str
    known_at_ms: int
    transport_generation: int
    transition: FlowTransition
    gap_or_truncation: bool
    source_complete: bool = False
    trading_authorized: bool = False
    window_sha256: str = ""  # raw-tape binding, not source-completeness proof



# Previewing a warming candidate is NOT canonical entry eligibility. Only
# wedges and the L-shape have established passive pre-retest states.
_PRE_RETEST_PREVIEW_PHASES = {
    "Falling Wedge": ("WAITING_BREAKOUT", "WAITING_RETEST"),
    "Rising Wedge": ("WAITING_BREAKOUT", "WAITING_RETEST"),
    "L-shape": ("L_SHAPE_WAITING_RETEST",),
}


def _early_preview_identity(record) -> tuple[str, int, str, str] | None:
    """Verify existing frozen host identity without extending entry scope."""
    scope = existing_pattern_entry_scope(record)
    if scope is not None:
        return (scope.candidate_id, scope.state_revision,
                scope.symbol, scope.direction)
    try:
        snapshot, state = record.signal_snapshot, record.robot_state
        if (record.status != "APPROVED"
                or not isinstance(snapshot, Mapping)
                or not isinstance(state, Mapping)):
            return None
        pattern = snapshot.get("pattern")
        if state.get("phase") not in _PRE_RETEST_PREVIEW_PHASES.get(pattern, ()):
            return None
        direction = state.get("direction")
        expected = {
            "Falling Wedge": "LONG",
            "Rising Wedge": "SHORT",
        }.get(pattern)
        if pattern == "L-shape":
            terms = snapshot.get("l_shape")
            if not isinstance(terms, Mapping):
                return None
            expected = terms.get("direction")
        candidate_id, revision = record.candidate_id, record.state_revision
        symbol = record.symbol.value
        if (direction not in ("LONG", "SHORT")
                or direction != expected
                or not isinstance(candidate_id, str) or not candidate_id
                or type(revision) is not int or revision < 0
                or not isinstance(symbol, str) or not symbol.isalnum()
                or not symbol.endswith("USDT")):
            return None
        return (candidate_id, revision, symbol, direction)
    except (AttributeError, TypeError, ValueError):
        return None


class PatternFlowObserver:
    """Source-complete two-minute evidence cache bound to existing pattern IDs."""

    def __init__(
        self, hub, rest_session, database_path: Path,
        *, clock_ms: Callable[[], int] | None = None,
        get_candidates: Callable[[], tuple] | None = None,
        wedge_capture_path: Path | None = None,
        box_capture_path: Path | None = None,
        native_refusal_capture_path: Path | None = None,
        capture_only: bool = False,
        simulation_account: TradingAccountId | None = None,
    ) -> None:
        self._hub = hub
        self._flow_account = _PAPER if simulation_account is None else simulation_account
        _validate_flow_account(self._flow_account)
        if simulation_account is not None and self._flow_account == _PAPER:
            raise ValueError("explicit simulation account required")
        self._rest = rest_session
        self._db_path = Path(database_path)
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
        self._get_candidates = get_candidates or (
            lambda: read_active_pattern_candidates(self._db_path) if simulation_account is None
            else read_active_pattern_candidates(self._db_path, account=self._flow_account)
        )
        self._lock = threading.Lock()
        # A certificate is usable only while its originating observation
        # object AND transport generation are still the live source.
        # Never let a reconnect, release or same-symbol replacement reuse it.
        self._receipts: dict[str, tuple[CandidateBoundFlowEvidence, object, int]] = {}
        self._attempted: set[tuple[str, int, int]] = set()
        # Preserve management progress across minute fences; one cursor, not a new budget.
        self._last_management_attempt: str | None = None
        self._stop = threading.Event()
        self._native_wakeup = threading.Event()
        self._native_wakeup_bound = False
        self._thread = threading.Thread(
            target=self._run, name="robot-pattern-flow-readonly", daemon=True,
        )
        self._started = False
        self._flow_probe_symbol: str | None = None
        self._native_probe_turn: tuple | None = None
        # Explicit canonical selection owns the cohort. No default expansion.
        self._native_monitor_selector = None
        self._native_pool: dict[str, tuple] = {}
        # Reuse the existing complete-window warm-up allowance before
        # retiring an unchanged lease that cannot establish a valid cursor.
        self._native_pool_unready_since: dict[str, int] = {}
        # A fixed late receipt cannot improve by replaying the same frame.
        # Bound early lease retirement per symbol across candidate rotations.
        self._native_pool_late_recovery: dict[str, int] = {}
        # Scheduling history only; never admission evidence or a guessed ETA.
        self._native_pool_served: dict[str, int] = {}
        self._native_pool_started: dict[str, int] = {}
        self._native_pool_actionable: set[tuple] = set()
        self._native_pool_last: str | None = None
        # Strictly monotonic round-robin queue position per candidate. Wall
        # clock cannot order same-pass selections, and candidate_id sort
        # order would then permanently privilege arbitrary candidates.
        self._native_pool_turn: dict[str, int] = {}
        self._native_turn_counter = 0
        self._native_activity: dict[str, tuple[int, bool | None]] = {}
        self._native_activity_candidates: tuple[str, ...] = ()
        self._native_stage_counts: dict[str, int] = {}
        self._native_stage_log_ms: int | None = None
        self._native_refusal_path = None if capture_only else native_refusal_capture_path
        self._native_refusal_last_ms: int | None = None
        self._native_refusal_pending: tuple | None = None
        self._native_refusal_crossing_last_ms: int | None = None
        self._native_refusal_crossing_saved = False
        self._native_refusal_existing_checked = False
        self._native_refusal_build = os.environ.get("BYBITSCANNER_BUILD_SHA", "UNKNOWN")
        self._wedge_capture_path = wedge_capture_path
        # In trading mode research may observe only the already chosen Box.
        self._box_capture_path = box_capture_path
        # Single observer writer, lazily recovered from immutable slots.
        self._box_archive_index: tuple[set[str], list[Path]] | None = None
        self._box_liquidation_archive_index: tuple[set[str], list[Path]] | None = None
        self._box_liquidation_enabled = (
            not capture_only and box_capture_path is not None
            and os.environ.get(BOX_LIQUIDATION_PAPER_OPT_IN) == "1"
        )
        self._liquidation_host: tuple | None = None
        # Private opt-in recorder only: no certified flow or Robot advice.
        self._capture_only = capture_only
        # Same owner-approved dual opt-in as the canonical PAPER entry.
        # Capture-only and legacy source-only modes retain their old ordering.
        self._prioritize_early_wedge = not capture_only and impulse_early_paper_enabled()
        self._capture_host_key: tuple | None = None
        # One optional Box observation; never part of the legacy entry receipt.
        self._box_l200: tuple | None = None
        self._box_cursor: tuple | None = None
        self._box_recent: tuple | None = None
        self._box_entry_pin: tuple | None = None
        self._box_entry_callback = None
        # The Triangle adapter binds its canonical frozen geometry before start.
        # This is the same single observer/lease and REST cadence, not a new
        # subscription worker or an independent trading policy.
        self._triangle_bounds = None
        self._triangle_callback = None
        self._wedge_callback = None
        self._l_shape_callback = None
        self._mirror_callback = None
        self._head_shoulders_callback = None
        self._boundary_selected: tuple | None = None
        self._boundary_recent: tuple | None = None
        self._boundary_entry_pin: tuple | None = None
        self._last_recent_request_ms: int | None = None

    def _read_box_hosts(self, path, now, **kwargs):
        if self._flow_account == _PAPER:
            return read_box_capture_hosts(path, now, **kwargs)
        return read_box_capture_hosts(path, now, account=self._flow_account, **kwargs)

    def bind_native_monitor_selection(self, select_candidate_ids) -> None:
        """Bind the owner-selected ordered cohort; never reserve capital here."""
        if (self._started or self._capture_only or self._native_monitor_selector is not None
                or not callable(select_candidate_ids)):
            raise RuntimeError("native monitor selection cannot be bound")
        self._native_monitor_selector = select_candidate_ids

    def bind_box_entry_callback(self, callback) -> None:
        """Explicit pre-start binding to the existing PAPER Robot monitor."""
        if self._started or self._capture_only or self._box_entry_callback is not None:
            raise RuntimeError("Box entry callback cannot be bound")
        if not callable(callback):
            raise TypeError("Box entry callback must be callable")
        self._box_entry_callback = callback

    def bind_triangle_flow(self, bounds_at_ms, callback) -> None:
        """Bind the existing Triangle owner adapter before observer startup.

        bounds_at_ms(record, event_ms) returns canonical frozen (lower, upper)
        Decimals or None; callback(record, READY epoch) only notifies the owner.
        No order can be created or authorized by this source.
        """
        if self._started or self._capture_only or self._triangle_callback is not None:
            raise RuntimeError("Triangle flow cannot be bound")
        if not callable(bounds_at_ms) or not callable(callback):
            raise TypeError("Triangle geometry and owner callback required")
        self._triangle_bounds = bounds_at_ms
        self._triangle_callback = callback

    def bind_wedge_flow(self, callback) -> None:
        """Bind the owner notification only; no order authority in the source."""
        if self._started or self._capture_only or self._wedge_callback is not None:
            raise RuntimeError("Wedge flow cannot be bound")
        if not callable(callback):
            raise TypeError("Wedge owner callback required")
        self._wedge_callback = callback

    def bind_l_shape_flow(self, callback) -> None:
        """Bind the owner notification on the same selected recent-flow lease."""
        if self._started or self._capture_only or self._l_shape_callback is not None:
            raise RuntimeError("L-shape flow cannot be bound")
        if not callable(callback):
            raise TypeError("L-shape owner callback required")
        self._l_shape_callback = callback

    def bind_mirror_flow(self, callback) -> None:
        """Bind MIRROR to the same selected lease, not an order executor."""
        if self._started or self._capture_only or self._mirror_callback is not None:
            raise RuntimeError("MIRROR flow cannot be bound")
        if not callable(callback):
            raise TypeError("MIRROR owner callback required")
        self._mirror_callback = callback

    def bind_head_shoulders_flow(self, callback) -> None:
        """Bind the owner notification on the existing native lease."""
        if self._started or self._capture_only or self._head_shoulders_callback is not None:
            raise RuntimeError("H&S flow cannot be bound")
        if not callable(callback):
            raise TypeError("H&S owner callback required")
        self._head_shoulders_callback = callback

    def _release_flow_probe(self, symbol: str) -> None:
        """Detach the optional witness, never a protected subscription."""
        self._boundary_selected = None
        self._clear_box_cursor()
        self._stop_box_liquidations()
        if self._capture_only:
            end = getattr(self._hub, "end_protected_research_capture", None)
            if end is not None:
                end(symbol)
        release = getattr(self._hub, "release_flow_only", None)
        if release is not None:
            release(symbol)

    def _sync_flow_probe(self, candidates: tuple) -> tuple | None:
        """Warm one APPROVED candidate, including before its first retest.

        Source warming alone grants no flow proof or order authority. When
        another candidate takes priority, release ONLY our passive topic.
        """
        subscribe = getattr(self._hub, "subscribe_flow_only", None)
        release = getattr(self._hub, "release_flow_only", None)
        if subscribe is None or release is None:
            return
        self._boundary_selected = None
        native = not self._capture_only and any(callback is not None for callback in (
            self._box_entry_callback, self._triangle_callback, self._wedge_callback,
            self._l_shape_callback, self._mirror_callback, self._head_shoulders_callback))
        now = self._clock()
        if native:
            # Never rotate the passive source during its original protected
            # handoff. The matcher and owner still control its actual expiry.
            with self._lock:
                boundary_pin = self._boundary_entry_pin
                box_pin = self._box_entry_pin
            pinned_context = None
            if (boundary_pin is not None
                    and now <= boundary_pin[1][0][0].end_ms + RECENT_BOX_MAX_AGE_MS):
                pinned_context = boundary_pin[1][1]
            elif box_pin is not None and now <= box_pin[0].end_ms + RECENT_BOX_MAX_AGE_MS:
                pinned_context = box_pin[1]
            if pinned_context is not None:
                if self._native_monitor_selector is not None:
                    # Keep already owned peer cursors current without rotating
                    # leases, publishing a second receipt or renewing the pin.
                    self._sync_native_pool(candidates, now, pinned_context=pinned_context)
                return None
        if native and self._native_monitor_selector is not None:
            return self._sync_native_pool(candidates, now)
        allowed = {
            "Falling Wedge", "Rising Wedge", "L-shape", "MIRROR",
            "IKIGAI_BOX",
        }
        if not self._capture_only and self._triangle_callback is not None:
            allowed.update(TRIANGLE_PATTERNS)
        if not self._capture_only and self._head_shoulders_callback is not None:
            allowed.update(_HEAD_SHOULDERS_PATTERNS)
        # Prefer the exact canonical entry phase over earlier warm-up.
        chosen = None
        priority = None
        ranked = []
        for record in candidates:
            if self._capture_only:
                # Record only approved, still pre-breakout Wedges. Never
                # consume the OPEN/retest priority reserved for Robot flow.
                if ((self._box_capture_path is not None and self._wedge_capture_path is None)
                        or record.status != "APPROVED"
                        or record.signal_snapshot.get("pattern")
                        not in ("Falling Wedge", "Rising Wedge")
                        or (record.robot_state or {}).get("phase") != "WAITING_BREAKOUT"):
                    continue
            elif (record.status not in ("APPROVED", "OPEN")
                    or record.signal_snapshot.get("pattern") not in allowed
                    or (record.status == "OPEN" and not _open_wedge_flow_scope(record))):
                continue
            symbol = record.symbol.value
            state = record.robot_state or {}
            phase = state.get("phase")
            pattern = record.signal_snapshot.get("pattern")
            # Wedges can stay WAITING_BREAKOUT for multiple M1; warming only
            # after breakout loses the entire initial impulse window. L-shape
            # uses a DISTINCT state name, not Wedge's WAITING_RETEST.
            # These phases warm data ONLY; REST certification and entry
            # remain restricted to exact durable approved-entry scope.
            warmable = {
                "Falling Wedge": ("WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED", "OPEN"),
                "Rising Wedge": ("WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED", "OPEN"),
                "L-shape": ("L_SHAPE_WAITING_RETEST", "RETEST_DETECTED"),
                "MIRROR": ("RETEST_DETECTED",),
                "IKIGAI_BOX": ("BOX_ENTRY_READY",),
                **{family: ("WAITING_BREAKOUT", "WAITING_RETEST", "RETEST_DETECTED")
                   for family in TRIANGLE_PATTERNS},
                **{family: ("WAITING_BREAKOUT",) for family in _HEAD_SHOULDERS_PATTERNS},
            }
            if phase not in warmable[pattern]:
                continue
            triangle = pattern in TRIANGLE_PATTERNS
            if triangle and not self._triangle_scope(record, self._clock()):
                continue
            breakout_ms = (
                canonical_host_breakout_known_at_ms(record)
                if self._prioritize_early_wedge
                and pattern in ("Falling Wedge", "Rising Wedge")
                and phase == "WAITING_RETEST" else None
            )
            early = breakout_ms is not None and breakout_ms <= self._clock()
            native_scope = native and bool(self._boundary_scope(record, now))
            score = (
                -2 if _open_wedge_flow_scope(record)
                else -1 if early
                else 0 if triangle or native_scope or existing_pattern_entry_scope(record) is not None else 1,
                str(record.candidate_id),
            )
            if native:
                ranked.append((score, record))
            if priority is None or score < priority:
                chosen, priority = record, score
        # Preserve OPEN Wedge fade and proven early-Wedge priority. At an
        # approved equal-priority tier, the lexical first candidate must
        # not monopolize the one shared passive lease indefinitely.
        if native and chosen is not None and priority[0] >= 0:
            tier = priority[0]
            peers = sorted(
                ((score[1], record.symbol.value, record) for score, record in ranked
                 if score[0] == tier),
                key=lambda item: item[:2],
            )
            previous = self._native_probe_turn
            current = None
            if previous is not None and previous[0] == tier:
                current = next((item for item in peers if item[:2] == previous[1]), None)
            if (current is not None and
                    0 <= now - previous[2] < NATIVE_PROBE_TURN_MS):
                chosen = current[2]
            else:
                after = previous[1] if previous is not None and previous[0] == tier else None
                next_host = next((item for item in peers if after is None or item[:2] > after), peers[0])
                chosen = next_host[2]
                self._native_probe_turn = (tier, next_host[:2], now)
        elif native:
            self._native_probe_turn = None
        box_epoch = None
        # Existing Wedge/trading flow always wins. A Box may use only the
        # idle capture-only slot, and the original protected Box witness
        # remains independent. No full context or protected lease is created.
        if (self._capture_only and chosen is None
                and self._box_capture_path is not None and not self._box_capture_path.exists()):
            try:
                hosts = self._read_box_hosts(self._db_path, self._clock())
            except Exception:
                hosts = ()  # also releases any prior Box lease below
            if hosts:
                chosen, box_epoch = min(hosts, key=lambda pair: pair[0].candidate_id)
        symbol = chosen.symbol.value if chosen is not None else None
        if self._capture_only:
            # A same-symbol APPROVED host can replace its predecessor while
            # the passive book still starts at the predecessor's snapshot.
            # A new host must obtain its own post-approval book snapshot.
            # Release/recreate ONLY the passive research lease; leave all
            # protected SymbolContexts and Robot admission untouched.
            key = (
                chosen.candidate_id, chosen.state_revision,
                chosen.updated_at_ms, chosen.snapshot_sha256, box_epoch,
            ) if chosen is not None else None
            if key != self._capture_host_key and self._flow_probe_symbol is not None:
                self._release_flow_probe(self._flow_probe_symbol)
                self._flow_probe_symbol = None
            self._capture_host_key = key
        if symbol != self._flow_probe_symbol:
            if self._flow_probe_symbol is not None:
                self._release_flow_probe(self._flow_probe_symbol)
            self._flow_probe_symbol = None
        if symbol is not None:
            capture = (
                self._wedge_capture_path is not None
                and chosen.status == "APPROVED"
                and chosen.signal_snapshot.get("pattern") in ("Falling Wedge", "Rising Wedge")
                and (chosen.robot_state or {}).get("phase") == "WAITING_BREAKOUT"
            )
            if box_epoch is not None:
                context = subscribe(symbol, capture_book=True)
                if context is not None:
                    self._flow_probe_symbol = symbol
                    if getattr(context, "capture_book", False):
                        self._save_box_capture(chosen, box_epoch, context)
                return
            # In active mode subscribe to the trading tape exactly as if
            # research were disabled. Add L200 only through the existing
            # isolated research promotion (separate ACK on reconnect).
            context = (
                subscribe(symbol, capture_book=True)
                if capture and self._capture_only else subscribe(symbol)
            )
            if (capture and self._capture_only and context is not None
                    and not getattr(context, "capture_book", False)):
                # Existing protected SymbolContext is immutable as a Robot
                # book owner. Attach only a raw ingress witness, without new
                # WebSocket topics or reconstructed book snapshots.
                attach = getattr(self._hub, "begin_protected_research_capture", None)
                context = attach(symbol) if attach is not None else None
            if context is not None:
                self._flow_probe_symbol = symbol
                if capture:
                    if self._capture_only:
                        self._save_wedge_capture(chosen, context)
                    else:
                        try:
                            if self._hub.promote_flow_research_book(context):
                                self._save_wedge_capture(chosen, context)
                        except Exception:
                            # Optional L2 failure must not block trading flow.
                            pass
                if not self._capture_only:
                    if self._boundary_scope(chosen, self._clock()):
                        self._stop_box_liquidations()
                        self._boundary_selected = self._observe_selected_boundary(chosen, context)
                        return self._boundary_selected
                    selected = self._observe_selected_box(chosen, context)
                    if selected is None:
                        self._stop_box_liquidations()
                    if selected is None and getattr(context, "rolling_book", False):
                        # A same-symbol non-Box host cannot inherit this
                        # optional rolling mode; do not subscribe a new topic.
                        self._hub.promote_flow_research_book(context)
                    return selected
        self._stop_box_liquidations()
        return None

    def _next_native_turn(self) -> int:
        self._native_turn_counter += 1
        return self._native_turn_counter

    def _native_stage(self, stage: str, count: int = 1) -> None:
        # Fixed internal labels, observer-thread only. No raw market payload,
        # candidate identity, additional REST, SQLite or owner work.
        if self._native_monitor_selector is not None:
            self._native_stage_counts[stage] = self._native_stage_counts.get(stage, 0) + count

    def _sample_native_window_failure(self, symbol, snapshot, decision, reason):
        if self._native_monitor_selector is None:
            return
        try:
            samples = getattr(self, "_native_window_samples", None)
            if samples is None:
                samples = self._native_window_samples = []
            if len(samples) >= 16:
                return
            tape = snapshot["tape"]
            prints = tape["prints"]
            acks = snapshot["subscription_acks"]
            samples.append({
                "symbol": symbol,
                "reason": reason,
                "decision_ms": decision,
                "generation": tape["generation"],
                "lease_started_ms": self._native_pool_started.get(symbol),
                "trade_ack_ms": acks.get(f"publicTrade.{symbol}", {}).get("received_at_ms"),
                "book_ack_ms": acks.get(f"orderbook.200.{symbol}", {}).get("received_at_ms"),
                "print_count": len(prints),
                "first_trade_ms": prints[0].timestamp_ms if prints else None,
                "last_trade_ms": prints[-1].timestamp_ms if prints else None,
            })
        except Exception:
            # Diagnostics must not affect entry decisions.
            return

    def _log_native_stages(self, now: int) -> None:
        if self._native_monitor_selector is None:
            return
        if self._native_stage_log_ms is None:
            self._native_stage_log_ms = now
        if now - self._native_stage_log_ms < 60_000:
            return
        # Publish immutable interval snapshots; readers never touch live counters.
        try:
            history = getattr(self, "_native_stage_history", ())
            interval = (self._native_stage_log_ms, now,
                        tuple(sorted(self._native_stage_counts.items())))
            self._native_stage_history = (*history[-59:], interval)
        except Exception:
            pass  # Diagnostics must not affect entry decisions.
        LOGGER.info("Native PAPER entry stages: %s", json.dumps(self._native_stage_counts, sort_keys=True))
        samples = getattr(self, "_native_window_samples", [])
        if samples:
            LOGGER.info("Native PAPER window failures: %s", json.dumps(samples, sort_keys=True))
            samples.clear()
        self._native_stage_counts.clear()
        self._native_stage_log_ms = now

    @staticmethod
    def _native_crossing_witness(payload) -> bool:
        return (isinstance(payload, dict)
                and payload.get("schema") == "PAPER_NATIVE_REFUSAL_WITNESS_V1"
                and payload.get("trading_authorized") is False
                and payload.get("source_complete") is False
                and isinstance(payload.get("diagnostic_labels"), (list, tuple))
                and "boundary_trigger_crossing_absent" in payload["diagnostic_labels"]
                and isinstance(payload.get("prints"), list) and bool(payload["prints"])
                and isinstance(payload.get("signal_snapshot"), dict) and bool(payload["signal_snapshot"])
                and isinstance(payload.get("robot_state"), dict))

    def _native_refusal_due(self, decision: int, *, crossing: bool = False) -> bool:
        if self._native_refusal_path is None or self._native_refusal_crossing_saved:
            return False
        pending = self._native_refusal_pending
        if pending is not None:
            if not crossing or "boundary_trigger_crossing_absent" in pending[0]["diagnostic_labels"]:
                return False
        last = self._native_refusal_crossing_last_ms if crossing else self._native_refusal_last_ms
        return last is None or decision - last >= NATIVE_REFUSAL_INTERVAL_MS

    def _remember_native_refusal(self, host, epoch, detached, cursor, *,
                                 decision, window, reason, labels, directions) -> None:
        """One detached observation, never admission evidence or a second probe."""
        # Rate-limit attempts as well as successes; no retry on failed IO.
        self._native_refusal_last_ms = decision
        if "boundary_trigger_crossing_absent" in labels:
            self._native_refusal_crossing_last_ms = decision
        try:
            start, end = window
            tape = detached["tape"]
            status, states = cursor.window(start=start, end=end, decision=decision)
            book = states[-1] if states else None
            frames = detached["book_frames"]
            raw_anchor_retained = bool(
                frames and frames[0] is cursor.anchor and frames[-1] is cursor.last)
            meta = {
                "schema": "PAPER_NATIVE_REFUSAL_WITNESS_V1",
                "authority": "OBSERVATION_ONLY",
                "source_complete": False, "trading_authorized": False,
                "build_sha": self._native_refusal_build,
                "candidate_id": host.candidate_id, "state_revision": host.state_revision,
                "candidate_updated_at_ms": host.updated_at_ms,
                "snapshot_sha256": host.snapshot_sha256,
                "symbol": host.symbol.value, "pattern": host.signal_snapshot.get("pattern"),
                "ready_epoch": epoch, "decision_ms": decision,
                "start_ms": start, "end_ms": end,
                "directions": tuple(directions), "reason": reason,
                "diagnostic_labels": tuple(labels),
                "diagnostic_labels_may_be_truncated": len(labels) >= 32,
                "trade_generation": tape["generation"], "book_epoch": detached["book_epoch"],
                "gap_or_truncation": tape.get("gap_or_truncation"),
                "invalid_frames": tape.get("invalid_frames"),
                "subscription_acks": detached["subscription_acks"],
                "cursor_window_status": status,
                "cursor_last_book": None if book is None else {
                    "event_ms": book.event_ms, "available_at_ms": book.available_at_ms,
                    "best_bid": str(book.bids[0][0]), "best_ask": str(book.asks[0][0]),
                },
                "raw_book_anchor_retained": raw_anchor_retained,
                "raw_book_frame_count": len(frames),
            }
            # Keep the already detached references, not the live context or cursor.
            # Serialization and IO happen after the ordinary trading pass.
            self._native_refusal_pending = (meta, detached, host.signal_snapshot,
                                            host.robot_state)
        except Exception:
            pass  # Observation cannot influence the scheduling result.

    def _flush_native_refusal(self) -> None:
        pending, self._native_refusal_pending = self._native_refusal_pending, None
        if pending is None or self._stop.is_set():
            return
        path = self._native_refusal_path
        temporary = None
        try:
            if path is None or path.is_symlink() or (path.exists() and not path.is_file()):
                return
            # Preserve a usable first crossing refusal across restarts of the
            # same build. Check the existing bounded slot only on the writer path.
            if not self._native_refusal_existing_checked:
                if path.exists():
                    with path.open("rb") as source:
                        existing = source.read(NATIVE_REFUSAL_MAX_BYTES + 1)
                    if len(existing) <= NATIVE_REFUSAL_MAX_BYTES:
                        try:
                            previous = json.loads(existing)
                        except (ValueError, UnicodeError):
                            previous = None
                        if (self._native_crossing_witness(previous)
                                and previous.get("build_sha") == self._native_refusal_build):
                            self._native_refusal_crossing_saved = True
                self._native_refusal_existing_checked = True
            if self._native_refusal_crossing_saved:
                return
            meta, detached, signal, robot = pending
            prints = tuple(p for p in detached["tape"]["prints"]
                           if meta["start_ms"] <= p.timestamp_ms < meta["end_ms"])
            meta["window_print_count"] = len(prints)
            frames = detached["book_frames"]
            # The cursor may have retained an older baseline than the raw ring.
            # Never synthesize one, silently crop it, or claim replay completeness.
            retain_book = (meta["raw_book_anchor_retained"]
                           and len(frames) <= NATIVE_REFUSAL_MAX_BOOK_FRAMES
                           and sum(len(f["data"]["b"]) + len(f["data"]["a"])
                                   for _, f in frames) <= NATIVE_REFUSAL_MAX_BOOK_LEVELS)
            payload = {**meta, "raw_book_frames": frames if retain_book else None,
                       "prints": [asdict(p) for p in prints],
                       "signal_snapshot": signal, "robot_state": robot,
                       "raw_book_status": "RETAINED_UNATTESTED" if retain_book else "OMITTED"}
            raw = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
            if len(raw) > NATIVE_REFUSAL_MAX_BYTES:
                payload["raw_book_frames"] = None
                payload["raw_book_status"] = "OMITTED_BYTE_CAP"
                raw = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
            if len(raw) > NATIVE_REFUSAL_MAX_BYTES:
                payload = {**meta, "raw_book_status": "OMITTED_BYTE_CAP",
                           "prints": None, "payload_status": "METADATA_ONLY"}
                raw = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
            if len(raw) > NATIVE_REFUSAL_MAX_BYTES:
                return
            # One bounded private slot: ordinary latest refusal until the first
            # usable crossing refusal. All legacy immutable slots stay intact.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(raw)
            if not self._stop.is_set():
                os.replace(temporary, path)
                self._native_refusal_crossing_saved = self._native_crossing_witness(payload)
        except Exception:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _sync_native_pool(self, candidates: tuple, now: int, *, pinned_context=None) -> tuple | None:
        """Warm selected sources independently; use one existing REST/owner pass.

        Cohort selection is external to this observer. No implicit admission.
        Bounded fair native-source rotation (owner CR 2026-12-22): only proven
        actionable or near-entry hosts keep a source past the warm-up turn;
        every other warmed lease rotates out and rejoins the fairness queue.
        Near-entry retention leaves a rotating seat under contention unless
        actionable or open-management hosts already consume all capacity.
        """
        capacity = self._hub.flow_only_capacity
        self._native_activity_candidates = ()
        self._native_stage("pool_pass")
        try:
            ids = tuple(self._native_monitor_selector(candidates))
        except Exception:
            self._native_stage("selector_exception")
            ids = ()
        self._native_stage("selector_ids", len(ids))
        by_id = {record.candidate_id: record for record in candidates
                 if record.status == "APPROVED"}
        selected = {}
        # OPEN Wedge management normally uses its protected full context.
        # If absent, preserve the legacy passive source opportunity ahead of
        # new entries. This never grants a native entry receipt.
        open_hosts = tuple(r for r in candidates if _open_wedge_flow_scope(r))
        if open_hosts:
            protected = {context.symbol for context in self._hub.list_contexts()}
            last = self._last_management_attempt
            missing = sorted(
                (r for r in open_hosts if r.symbol.value not in protected),
                key=lambda r: (last is not None and r.candidate_id <= last,
                               r.candidate_id),
            )
            if missing:
                record = missing[0]
                selected[record.symbol.value] = record, False
        eligible = {}
        for identity in ids:
            if not isinstance(identity, str) or identity not in by_id:
                continue
            record = by_id[identity]
            symbol = record.symbol.value
            box = (self._box_entry_callback is not None and self._box_capture_path is not None
                   and record.signal_snapshot.get("pattern") == "IKIGAI_BOX"
                   and (record.robot_state or {}).get("phase") == "BOX_ENTRY_READY")
            if (symbol not in selected and symbol not in eligible
                    and (box or self._boundary_scope(record, now))):
                eligible[symbol] = record, box
        self._native_stage("eligible", len(eligible))
        if pinned_context is None:
            self._native_pool_late_recovery = {
                symbol: stamp for symbol, stamp in self._native_pool_late_recovery.items()
                if now - stamp < NATIVE_PROBE_TURN_MS
            }
            # Owner CR (2026-12-22): only proven actionable or near-entry
            # hosts are retained past warm-up. A merely active incumbent no
            # longer holds its slot; sparse/unknown hosts still yield to one
            # positively active unwatched peer, and evicted leases rejoin the
            # fairness queue at the back instead of keeping a source.
            self._native_pool_served = {
                cid: stamp for cid, stamp in self._native_pool_served.items()
                if cid in by_id
            }
            self._native_pool_turn = {
                cid: stamp for cid, stamp in self._native_pool_turn.items()
                if cid in by_id
            }
            self._native_activity = {symbol: hint for symbol, hint in self._native_activity.items()
                                     if symbol in eligible}
            # Only a positively active, unwatched peer can take an early
            # sparse slot. Unknown peers retain the ordinary rotation rule.
            fresh_unwatched = {
                symbol for symbol, hint in self._native_activity.items()
                if symbol not in self._native_pool
                and hint[1] is True and 0 <= now - hint[0] < NATIVE_PROBE_TURN_MS
            }
            early_sparse = set()

            # CR revision 1.1: BOX_ENTRY_READY alone must not monopolize all
            # passive slots. Retain exact actionable hosts first, then bound
            # optional Box retention by the remaining capacity. The excess
            # Boxes use the existing warm-up and monotonic rotation rules.
            actionable = set()
            near_entry = []
            for symbol, (record, box) in eligible.items():
                prior = self._native_pool.get(symbol)
                if prior is None or not self._same_recent_host(record, prior[0]):
                    continue
                if prior[0] in self._native_pool_actionable:
                    actionable.add(symbol)
                elif box:
                    near_entry.append((symbol, record))
            contested = len(selected) + len(eligible) > capacity
            retention_limit = max(
                0, capacity - len(selected) - len(actionable) - int(contested))
            retained_boxes = {
                symbol for symbol, _ in sorted(
                    near_entry, key=lambda item: self._native_pool_turn.get(
                        item[1].candidate_id, -1))[:retention_limit]
            }

            def rank(item):
                symbol, (record, _) = item
                prior = self._native_pool.get(symbol)
                same = prior is not None and self._same_recent_host(record, prior[0])
                hint = self._native_activity.get(symbol)
                active = (hint[1] if hint is not None
                          and 0 <= now - hint[0] < NATIVE_PROBE_TURN_MS else None)
                started = self._native_pool_started.get(symbol, now)
                age = now - started
                last_turn = self._native_pool_served.get(record.candidate_id, now)
                # With a slow observer pass, a lease can reach its rotation
                # deadline without a single inspection starting after the
                # minimum warm-up. Allow one such inspection of an already
                # proven cursor, not an extension of evidence freshness.
                # Selection updates last_turn below, so this cannot repeat.
                missed_warm_turn = (
                    same and prior[2] is not None and active is None
                    and age >= NATIVE_PROBE_TURN_MS
                    and 0 <= last_turn - started < RECENT_BOX_WINDOW_MS
                )
                if symbol in actionable:
                    tier = 0
                elif symbol in retained_boxes:
                    tier = 0
                elif same and (0 <= age < NATIVE_PROBE_TURN_MS or missed_warm_turn):
                    tier = 1
                else:
                    # Fresh peers get a fair turn after warm-up.
                    tier = 2
                # Ordinary rotating peers retain monotonic fairness.
                activity_rank = (0 if active is True and prior is None else
                                 3 if active is False else 2)
                return (tier, self._native_pool_turn.get(record.candidate_id, -1),
                        activity_rank)

            ranks = {symbol: rank((symbol, pair)) for symbol, pair in eligible.items()}
            ranked = sorted(eligible, key=ranks.__getitem__)
            cohort = ranked[:max(0, capacity - len(selected))]
            # Apply the early-sparse exception as one paired replacement,
            # outside the ordinary fairness queue. Never demote all sparse
            # incumbents merely because one active peer is waiting. If a
            # positive peer already has an ordinary seat, no extra seat is
            # needed. Keep exact actionable/near-entry and open hosts intact.
            if fresh_unwatched and fresh_unwatched.isdisjoint(cohort):
                peer = next((symbol for symbol in ranked if symbol in fresh_unwatched), None)
                if peer is not None:
                    for symbol in reversed(cohort):
                        if ranks[symbol][0] != 1:
                            continue
                        prior = self._native_pool[symbol]
                        hint = self._native_activity.get(symbol)
                        if (hint is None or hint[1] is not False
                                or not 0 <= now - hint[0] < NATIVE_PROBE_TURN_MS
                                or now - self._native_pool_started.get(symbol, now) < RECENT_BOX_WINDOW_MS
                                or prior[2] is None):
                            continue
                        # A previous sparse hint alone cannot evict a warm
                        # host. Recheck this exact lease's current WS tape.
                        try:
                            detached = self._hub.private_passive_wedge_snapshot(prior[1])
                            live = self._native_live_activity(
                                detached, prior[2][2], self._clock())
                        except Exception:
                            live = None
                        if live is False:
                            cohort.remove(symbol)
                            cohort.append(peer)
                            early_sparse.add(symbol)
                            break
            for symbol in cohort:
                pair = eligible[symbol]
                selected[symbol] = pair
                self._native_pool_served[pair[0].candidate_id] = now
                self._native_pool_turn[pair[0].candidate_id] = \
                    self._next_native_turn()
        else:
            # A pinned handoff may only advance already-owned peer cursors.
            for symbol, pair in eligible.items():
                prior = self._native_pool.get(symbol)
                if (prior is not None and self._same_recent_host(pair[0], prior[0])
                        and len(selected) < capacity):
                    selected[symbol] = pair
        if pinned_context is None:
            for symbol in tuple(self._native_pool):
                previous = self._native_pool[symbol]
                record = selected.get(symbol, (None, False))[0]
                if record is None or not self._same_recent_host(record, previous[0]):
                    released = self._hub.release_flow_only(symbol)
                    if released and symbol in early_sparse:
                        self._native_stage("early_sparse_rotation")
                    # A rotated-out lease joins the back of the fairness
                    # queue; its monotonically increasing turn stamp cannot
                    # outrank peers still waiting for this cycle.
                    self._native_pool_turn[previous[0][0]] = \
                        self._next_native_turn()
                    del self._native_pool[symbol]
                    self._native_pool_unready_since.pop(symbol, None)
                    self._native_pool_started.pop(symbol, None)
        self._native_stage("selected", len(selected))
        ready = []
        deferred_boxes = []
        for symbol, (record, box) in selected.items():
            previous = self._native_pool.get(symbol)
            if pinned_context is not None and (
                    symbol == pinned_context.symbol or previous is None
                    or not self._same_recent_host(record, previous[0])):
                continue
            try:
                stalled_since = self._native_pool_unready_since.get(symbol)
                if (pinned_context is None and previous is not None
                        and stalled_since is not None
                        and now - stalled_since >= NATIVE_PROBE_TURN_MS):
                    # Only an unproven lease is retired. A healthy cursor,
                    # even without a trade trigger, keeps its warm source.
                    self._native_pool_unready_since.pop(symbol, None)
                    if self._hub.retire_unproven_flow_only(previous[1]):
                        self._native_stage("retired_unproven")
                        del self._native_pool[symbol]
                        previous = None
                context = (previous[1] if pinned_context is not None
                           else self._hub.subscribe_flow_only(symbol))
                if context is None:
                    self._native_stage("context_unavailable")
                    continue
                identity = (record.candidate_id, record.state_revision,
                            record.snapshot_sha256, record.updated_at_ms)
                cached = previous[2] if previous is not None and previous[1] is context else None
                if previous is None or previous[1] is not context:
                    self._native_pool_started[symbol] = now
                # Record ownership before promotion so a failed ACK/read is
                # still released when the candidate leaves the selected cohort.
                self._native_pool[symbol] = identity, context, None
                if _open_wedge_flow_scope(record):
                    self._native_pool_unready_since.pop(symbol, None)
                    continue  # Existing closed-M1 management path only.
                self._native_pool_unready_since.setdefault(symbol, now)
                lease = (self._resolve_selected_box(record, context) if box
                         else self._observe_selected_boundary(record, context))
                if lease is None:
                    self._native_stage("host_or_promotion_unproven")
                    continue
                detached = self._hub.private_passive_wedge_snapshot(context)
                # Receipt timestamps may advance during the cohort walk or
                # during detachment. Bind each immutable snapshot to its own
                # actual post-detach clock, never to the start of the pass.
                decision = self._clock()
                failures = []
                checkpoint = self._native_cursor_checkpoint(
                    lease, detached, cached, decision=decision, on_failure=failures.append)
                for failure in failures:
                    self._native_stage(failure)
                self._native_pool[symbol] = identity, context, checkpoint
                if checkpoint is None:
                    # An already-late frame cannot become fresh on retry.
                    # Retire only the exact unprotected lease, at most once
                    # per existing warm-up turn, and rewarm on a later pass.
                    last_recovery = self._native_pool_late_recovery.get(symbol)
                    if (pinned_context is None and "cursor_late_receipt" in failures
                            and (last_recovery is None
                                 or decision - last_recovery >= NATIVE_PROBE_TURN_MS)
                            and self._hub.retire_unproven_flow_only(context)):
                        self._native_pool_late_recovery[symbol] = decision
                        self._native_pool_unready_since.pop(symbol, None)
                        self._native_pool_started.pop(symbol, None)
                        self._native_activity.pop(symbol, None)
                        del self._native_pool[symbol]
                        self._native_stage("retired_late_receipt")
                    continue
                self._native_pool_unready_since.pop(symbol, None)
                self._native_stage("cursor_ready")
                if pinned_context is not None:
                    continue
                host, _, _ = lease
                cursor = checkpoint[2]
                # Consume the already detached, generation-fenced WS tape.
                # REST probing sees only unwatched peers and cannot keep
                # renewing a healthy incumbent's activity hint.
                active = self._native_live_activity(detached, cursor, decision)
                if active is not None:
                    self._native_activity[symbol] = decision, active
                    self._native_stage("activity_live_fresh" if active else "activity_live_sparse")
                pattern = host.signal_snapshot.get("pattern")

                def on_window_failure(reason):
                    self._native_stage(reason)
                    self._sample_native_window_failure(symbol, detached, decision, reason)
                    detail = native_window_failure_detail(
                        detached, cursor, decision_ms=decision, reason=reason)
                    if detail is not None:
                        self._native_stage(detail)

                if box:
                    window = recent_box_window(
                        host, detached, cursor, decision_ms=decision,
                        on_failure=on_window_failure, on_detail=self._native_stage,
                        **({} if self._flow_account == _PAPER else {'simulation_account': self._flow_account.value}))
                elif pattern in TRIANGLE_PATTERNS:
                    directions = self._boundary_scope(host, decision)
                    if directions:
                        window = recent_triangle_window(
                            host, detached, cursor, direction=directions[0],
                            decision_ms=decision, on_failure=on_window_failure, on_detail=self._native_stage)
                    else:
                        self._native_stage("window_scope_unproven")
                        window = None
                elif pattern == "L-shape":
                    window = recent_l_shape_window(
                        host, detached, cursor, decision_ms=decision,
                        on_failure=on_window_failure, on_detail=self._native_stage)
                elif pattern in _HEAD_SHOULDERS_PATTERNS:
                    window = recent_head_shoulders_window(
                        host, detached, cursor, decision_ms=decision,
                        on_failure=on_window_failure, on_detail=self._native_stage)
                elif pattern == "MIRROR":
                    window = recent_mirror_window(
                        host, detached, cursor, decision_ms=decision,
                        on_failure=on_window_failure, on_detail=self._native_stage)
                else:
                    window = recent_wedge_window(
                        host, detached, cursor, decision_ms=decision,
                        on_failure=on_window_failure, on_detail=self._native_stage,
                        **self._wedge_account_kwargs(host))
                if window is None:
                    self._native_stage("window_unproven")
                    continue
                self._native_stage("window_ready")
                ordinary_due = self._native_refusal_due(decision)
                crossing_due = self._native_refusal_due(decision, crossing=True)
                labels = [] if ordinary_due or crossing_due else None

                def observe_stage(stage):
                    self._native_stage(stage)
                    if len(labels) < 32:
                        labels.append(stage)

                on_stage = self._native_stage if labels is None else observe_stage
                reason = None
                directions = ()
                if pattern in _HEAD_SHOULDERS_PATTERNS:
                    scope = head_shoulders_recent_scope(host, decision_ms=decision)
                    if scope is not None:
                        directions = (scope[1],)
                    if scope is None or not native_boundary_window_actionable(
                            host, detached, cursor, directions=directions,
                            window=window, decision_ms=decision, bounds_at_ms=scope[2],
                            on_failure=on_stage, on_acceleration=on_stage):
                        reason = "boundary_trigger_absent"
                elif pattern in TRIANGLE_PATTERNS or pattern in ("Falling Wedge", "Rising Wedge"):
                    directions = self._boundary_scope(host, decision)
                    if not native_boundary_window_actionable(
                            host, detached, cursor, directions=directions,
                            window=window, decision_ms=decision,
                            bounds_at_ms=lambda stamp: self._boundary_bounds(host, stamp),
                            on_failure=on_stage, on_acceleration=on_stage):
                        reason = "boundary_trigger_absent"
                elif not native_fixed_window_actionable(
                        host, detached, window=window, decision_ms=decision,
                        on_acceleration=on_stage,
                        **({} if self._flow_account == _PAPER else {'simulation_account': self._flow_account.value})):
                    reason = "fixed_trigger_absent"
                if reason is not None:
                    self._native_stage(reason)
                    if labels is not None:
                        crossing = "boundary_trigger_crossing_absent" in labels
                        if (crossing_due if crossing else ordinary_due):
                            self._remember_native_refusal(
                                host, lease[1], detached, cursor, decision=decision,
                                window=window, reason=reason, labels=labels, directions=directions)
                    continue
                self._native_stage("actionable")
                if box and self._flow_account == _PAPER:
                    hint = native_box_liquidity_hint(
                        host, detached, cursor, window=window, decision_ms=decision)
                    self._native_stage(hint or "box_liquidity_unproven")
                    if hint in ("box_liquidity_adverse_quote_break",
                                "box_liquidity_no_repeated_recovery"):
                        # This exact local window cannot satisfy the existing
                        # owner predicates. Prefer other ready peers; retain
                        # the original opportunity if none exists. Reevaluate
                        # every pass, never cache a negative scheduling hint.
                        deferred_boxes.append((lease, checkpoint, box))
                        continue
                ready.append((lease, checkpoint, box))
            except Exception:
                self._native_stage("pool_exception")
                continue  # Unproven source cannot consume a native request.
        if pinned_context is not None:
            return None  # No second handoff or REST attempt while the pin lives.
        self._native_pool_actionable = {
            checkpoint[0][:4] for _, checkpoint, _ in ready
        }
        # A locally refused BOX is not actionable for lease retention. If no
        # other peer is ready, keep its original REST opportunity and full
        # recheck. The existing round-robin still owns ordering within a tier.
        if not ready:
            ready = deferred_boxes
        if not ready:
            # Probe only eligible, not currently watched symbols. An idle
            # REST slot may discover a liquid peer without evicting a warm or
            # actionable incumbent or authorizing any entry.
            self._native_activity_candidates = tuple(s for s in eligible if s not in selected)
            self._stop_box_liquidations()
            return None
        # Fair opportunity among ready members of the selected cohort; a
        # cold/unavailable member cannot delay a ready peer. Existing global
        # handoff, REST cadence and final proof remain in recent_once().
        last = next((i for i, item in enumerate(ready)
                     if item[0][0].candidate_id == self._native_pool_last), -1)
        lease, checkpoint, box = ready[(last + 1) % len(ready)]
        host, epoch, context = lease
        # Selection only warms the source. Advance the turn only when a
        # native REST attempt actually consumes the shared request slot.
        self._clear_box_cursor()
        self._box_cursor = checkpoint
        self._boundary_selected = None if box else lease
        if box:
            self._sync_box_liquidations(host, epoch, context)
        else:
            self._stop_box_liquidations()
        # The selected source is ready for its existing trading pass. The
        # optional archive must not consume the short certificate's lifetime.
        return lease

    @staticmethod
    def _native_live_activity(snapshot, cursor, decision: int) -> bool | None:
        """Scheduling hint from an already verified local lease, never entry proof.

        Full post-ACK warm-up is required for negative evidence. A truncated
        prefix is unknown rather than sparse. No REST, subscription, cursor
        mutation or speculative completeness claim.
        """
        try:
            tape = snapshot["tape"]
            prints = tape["prints"]
            start = decision - RECENT_BOX_WINDOW_MS
            if (tape["generation"] != cursor.generation
                    or tape["symbol"] != cursor.symbol
                    or tape["invalid_frames"] != 0
                    or not isinstance(prints, tuple)
                    or any(snapshot["subscription_acks"][topic]["received_at_ms"] > start
                           for topic in (f"orderbook.200.{cursor.symbol}",
                                         f"publicTrade.{cursor.symbol}"))):
                return None
            if any(not isinstance(p, ObservedPrint)
                   or type(p.received_at_ms) is not int
                   or not 0 <= p.timestamp_ms <= p.received_at_ms <= decision
                   for p in prints):
                return None
            if not prints or decision - prints[-1].timestamp_ms > RECENT_BOX_MAX_AGE_MS:
                return False
            if prints[0].timestamp_ms >= start:
                return None
            midpoint = start + RECENT_BOX_WINDOW_MS // 2
            return (any(start <= p.timestamp_ms < midpoint for p in prints)
                    and any(midpoint <= p.timestamp_ms < decision for p in prints))
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            return None

    def _probe_native_activity(self) -> None:
        """One scheduling-only probe, using the existing idle recent-trade slot."""
        now = self._clock()
        if (self._native_monitor_selector is None or self._stop.is_set()
                or not self._native_activity_candidates
                or (self._last_recent_request_ms is not None
                    and now - self._last_recent_request_ms < 8_000)):
            return
        symbol = min(self._native_activity_candidates,
                     key=lambda s: self._native_activity.get(s, (-1, None))[0])
        previous = self._native_activity.get(symbol)
        if previous is not None and 0 <= now - previous[0] < NATIVE_PROBE_TURN_MS:
            return
        active = None
        limit = 1000
        self._native_stage("activity_probe")
        try:
            response = self._json("/v5/market/recent-trade", params={
                "category": "linear", "symbol": symbol, "limit": limit,
            })
            end = response["time"]
            decision = self._clock()
            result = response["result"]
            rows = result["list"]
            if (type(response["retCode"]) is not int or response["retCode"] != 0
                    or type(end) is not int or not now - 2000 <= end <= decision
                    or decision - end > RECENT_BOX_MAX_AGE_MS
                    or result["category"] != "linear" or not isinstance(rows, list)
                    or len(rows) > limit):
                raise ValueError("unproven activity response")
            stamps = []
            for row in rows:
                stamp = row["time"]
                if (row["symbol"] != symbol or not isinstance(stamp, str)
                        or not stamp.isascii() or not stamp.isdecimal()
                        or not 0 <= int(stamp) <= end):
                    raise ValueError("unproven activity row")
                stamps.append(int(stamp))
            start = end - RECENT_BOX_WINDOW_MS
            midpoint = start + RECENT_BOX_WINDOW_MS // 2
            fresh = bool(stamps and decision - max(stamps) <= RECENT_BOX_MAX_AGE_MS)
            both_halves = (any(start <= t < midpoint for t in stamps)
                           and any(midpoint <= t < end for t in stamps))
            if fresh and len(stamps) == limit and min(stamps) >= start:
                # The recent-trade limit can hide the prefix of a liquid
                # symbol's window. Observed activity in both halves is enough
                # for scheduling only; an absent half is unknown, not sparse.
                # Native window/receipt proof remains unchanged.
                active = True if both_halves else None
            else:
                active = bool(fresh and min(stamps) < start and both_halves)
        except Exception:
            pass  # An unavailable hint is never negative evidence or a veto.
        self._native_activity[symbol] = self._clock(), active
        self._native_stage("activity_fresh" if active is True else
                           "activity_sparse" if active is False else "activity_unproven")

    def _box_capture_target(self, record, *, liquidation_join: bool = False) -> Path | None:
        """Bounded private archive; preserve the legacy first sample unchanged.

        Active-flow samples are keyed by candidate, not state revision.
        Recover the index once per observer lifetime from the fixed slots.
        Malformed, oversized or duplicate existing evidence fails closed.
        Capture-only mode retains its original one-shot contract.
        """
        first = self._box_capture_path
        if first is None:
            return None
        if self._capture_only:
            return None if liquidation_join or first.exists() else first
        index_attr = "_box_archive_index"
        schema = "PAPER_BOX_PASSIVE_L200_V1"
        if liquidation_join:
            first = first.with_name(f"{first.stem}.liquidation{first.suffix}")
            index_attr = "_box_liquidation_archive_index"
            schema = "PAPER_BOX_LIQUIDATION_JOIN_V1"
        candidate_id = record.candidate_id
        if not isinstance(candidate_id, str) or not candidate_id:
            return None
        if getattr(self, index_attr) is None:
            # Fail closed for this observer lifetime on corrupt inventory;
            # do not repeatedly parse large files on the flow loop.
            setattr(self, index_attr, (set(), []))
            seen: set[str] = set()
            free: list[Path] = []
            slots = [first] + [
                first.with_name(f"{first.stem}.{i:02d}{first.suffix}")
                for i in range(1, BOX_ARCHIVE_SLOTS)
            ]
            for slot in slots:
                if not slot.exists():
                    if slot.is_symlink():
                        return None
                    free.append(slot)
                    continue
                if (slot.is_symlink() or not slot.is_file()
                        or slot.stat().st_size > BOX_SAMPLE_MAX_BYTES):
                    return None
                with slot.open("rb") as source:
                    raw = source.read(BOX_SAMPLE_MAX_BYTES + 1)
                if len(raw) > BOX_SAMPLE_MAX_BYTES:
                    return None
                existing = json.loads(raw)
                identity = existing.get("candidate_id")
                if (existing.get("schema") != schema
                        or not isinstance(identity, str) or not identity
                        or identity in seen):
                    return None
                seen.add(identity)
            setattr(self, index_attr, (seen, free))
        seen, free = getattr(self, index_attr)
        return free[0] if free and candidate_id not in seen else None

    def _stop_box_liquidations(self) -> None:
        previous, self._liquidation_host = self._liquidation_host, None
        if previous is not None:
            try:
                self._hub.end_passive_liquidation_capture(previous[0], previous[1])
            except Exception:
                pass  # Optional observation never blocks existing flow.

    def _sync_box_liquidations(self, host, epoch, context) -> None:
        if not self._box_liquidation_enabled:
            return
        try:
            generation = context.impulse_observation.snapshot()["generation"]
            lease = LiquidationLease(
                host.symbol.value, host.candidate_id, host.state_revision, generation)
            key = (host.candidate_id, host.state_revision, host.snapshot_sha256,
                   host.updated_at_ms, epoch)
            previous = self._liquidation_host
            if (previous is not None and
                    (previous[0] is not context or previous[1:] != (lease, key))):
                self._stop_box_liquidations()
            self._liquidation_host = context, lease, key
            # The hub deduplicates requests and fences ACK/replacement.
            self._hub.begin_passive_liquidation_capture(context, lease)
        except Exception:
            self._stop_box_liquidations()

    def _observe_selected_box(self, chosen, context) -> tuple | None:
        """Research may promote only the selected, already-owned passive lease."""
        lease = self._resolve_selected_box(chosen, context)
        if lease is not None:
            self._sync_box_liquidations(*lease)
            self._save_box_capture(*lease)
        return lease

    def _resolve_selected_box(self, chosen, context) -> tuple | None:
        """Resolve the same exact host without singleton archive side effects."""
        if (self._box_capture_path is None
                or chosen.status != "APPROVED"
                or chosen.signal_snapshot.get("pattern") != "IKIGAI_BOX"
                or (chosen.robot_state or {}).get("phase") != "BOX_ENTRY_READY"):
            return
        try:
            # The existing Box research opt-in bounds source warming, not
            # the number of files left in its immutable archive.
            for host, epoch in self._read_box_hosts(self._db_path, self._clock(), candidate_id=chosen.candidate_id):
                if (host.candidate_id == chosen.candidate_id
                        and host.symbol == chosen.symbol
                        and host.state_revision == chosen.state_revision
                        and host.updated_at_ms == chosen.updated_at_ms
                        and host.snapshot_sha256 == chosen.snapshot_sha256):
                    if self._hub.promote_flow_research_book(context, rolling=True):
                        return host, epoch, context
                    return None
        except Exception:
            # An optional research failure must not interrupt trading flow.
            return

    def _triangle_scope(self, record, now):
        if self._triangle_bounds is None:
            return ()
        try:
            directions = triangle_recent_directions(record, decision_ms=now)
            if not directions:
                return ()
            lower, upper = self._triangle_bounds(record, now)
            if (not isinstance(lower, Decimal) or not isinstance(upper, Decimal)
                    or not lower.is_finite() or not upper.is_finite()
                    or not 0 < lower < upper):
                return ()
            return directions
        except Exception:
            return ()

    @staticmethod
    def _same_recent_host(record, key):
        return (record.candidate_id, record.state_revision, record.snapshot_sha256,
                record.updated_at_ms) == key[:4]

    def _boundary_scope(self, record, now):
        if record.signal_snapshot.get("pattern") in _HEAD_SHOULDERS_PATTERNS:
            return (head_shoulders_recent_directions(record, decision_ms=now)
                    if self._head_shoulders_callback is not None else ())
        if record.signal_snapshot.get("pattern") in TRIANGLE_PATTERNS:
            return self._triangle_scope(record, now)
        if record.signal_snapshot.get("pattern") == "L-shape":
            return (l_shape_recent_directions(record, decision_ms=now)
                    if self._l_shape_callback is not None else ())
        if record.signal_snapshot.get("pattern") == "MIRROR":
            return (mirror_recent_directions(record, decision_ms=now)
                    if self._mirror_callback is not None else ())
        if self._wedge_callback is not None:
            return wedge_recent_directions(record, decision_ms=now, **self._wedge_account_kwargs(record))
        return ()

    def _boundary_bounds(self, record, stamp):
        if record.signal_snapshot.get("pattern") in TRIANGLE_PATTERNS:
            return self._triangle_bounds(record, stamp)
        from robot_state_machine import wedge_flow_bounds
        return wedge_flow_bounds(record, stamp, **self._wedge_account_kwargs(record))

    def _wedge_account_kwargs(self, record):
        if (self._flow_account != _PAPER
                and record.signal_snapshot.get("pattern") in ("Falling Wedge", "Rising Wedge")):
            return {"account": self._flow_account.value}
        return {}

    def _boundary_reader_kwargs(self, record):
        return {"account": self._flow_account} if self._wedge_account_kwargs(record) else {}

    @staticmethod
    def _boundary_reader(record):
        pattern = record.signal_snapshot.get("pattern")
        if pattern in _HEAD_SHOULDERS_PATTERNS:
            return read_head_shoulders_flow_hosts
        if pattern == "L-shape":
            return read_l_shape_flow_hosts
        if pattern == "MIRROR":
            return read_mirror_flow_hosts
        return (read_triangle_flow_hosts if pattern in TRIANGLE_PATTERNS
                else read_wedge_flow_hosts)

    def _observe_selected_boundary(self, chosen, context):
        if not self._boundary_scope(chosen, self._clock()):
            return None
        try:
            for host, epoch in self._boundary_reader(chosen)(
                    self._db_path, self._clock(), candidate_id=chosen.candidate_id,
                    **self._boundary_reader_kwargs(chosen)):
                key = (chosen.candidate_id, chosen.state_revision,
                       chosen.snapshot_sha256, chosen.updated_at_ms)
                if (host.symbol == chosen.symbol and self._same_recent_host(host, key)
                        and self._boundary_scope(host, self._clock())
                        and self._hub.promote_flow_research_book(context, rolling=True)):
                    return host, epoch, context
        except Exception:
            return None
        return None

    def _current_boundary_host(self, key, selected):
        for host, epoch in self._boundary_reader(selected)(
                self._db_path, self._clock(), candidate_id=key[0],
                **self._boundary_reader_kwargs(selected)):
            if (host.signal_snapshot.get("pattern") == selected.signal_snapshot.get("pattern")
                    and self._same_recent_host(host, key) and epoch == key[4]
                    and self._boundary_scope(host, self._clock())):
                return host, epoch
        return None

    def _clear_box_cursor(self) -> None:
        # A single cursor follows the chosen Box or boundary-flow lease.
        self._box_cursor = None
        with self._lock:
            self._box_l200 = None
            self._box_recent = None
            self._boundary_recent = None

    def _advance_box_cursor(self, selected, detached, *, decision: int) -> L200BookCursor | None:
        """Selected owner-facing cursor; retain original receipt invalidation."""
        previous = self._box_cursor
        checkpoint = self._native_cursor_checkpoint(selected, detached, previous, decision=decision)
        if checkpoint is None:
            self._clear_box_cursor()
            return None
        if previous is None or previous[0] != checkpoint[0] or previous[1] is not checkpoint[1]:
            self._clear_box_cursor()
        self._box_cursor = checkpoint
        return checkpoint[2]

    @staticmethod
    def _native_cursor_checkpoint(selected, detached, cached, *, decision: int,
                                  on_failure=None) -> tuple | None:
        """One independently fenced host/context cursor; no receipt mutation."""
        def reject(reason):
            if on_failure is not None:
                on_failure(reason)
            return None

        if selected is None or detached is None:
            return reject("cursor_snapshot_unavailable")
        host, epoch, context = selected
        try:
            tape = detached["tape"]
            frames = detached["book_frames"]
            acks = detached["subscription_acks"]
            generation, book_epoch = tape["generation"], detached["book_epoch"]
            symbol = host.symbol.value
            if (tape["symbol"] != symbol or tape["invalid_frames"] != 0
                    or type(generation) is not int or type(book_epoch) is not int
                    or not frames):
                return reject("cursor_frames_or_tape_unproven")
            for topic in (f"orderbook.200.{symbol}", f"publicTrade.{symbol}"):
                ack = acks.get(topic)
                if (ack is None or ack["generation"] != generation
                        or type(ack["received_at_ms"]) is not int):
                    return reject("cursor_ack_unproven")
            key = (host.candidate_id, host.state_revision, host.snapshot_sha256,
                   host.updated_at_ms, epoch, generation, book_epoch, acks)
            if cached is None or cached[0] != key or cached[1] is not context:
                cursor = L200BookCursor(symbol, generation, host.updated_at_ms,
                                       epoch=book_epoch)
            else:
                cursor = cached[2]
            if not cursor.advance(frames, decision=decision) or cursor.anchor is None:
                if cursor.late_receipt:
                    return reject("cursor_late_receipt")
                reason = {
                    "NO_BASELINE": "cursor_no_baseline",
                    "BOOK_CONTINUITY_UNPROVEN": "cursor_continuity_unproven",
                    "INVALID_RECEIPT": "cursor_invalid_receipt",
                }.get(cursor.status, "cursor_reconstruction_unproven")
                return reject(reason)
            if any(not native_ack_bound(ack, generation=generation,
                                        anchor_ms=cursor.anchor[0], cutoff_ms=decision)
                   for ack in acks.values()):
                return reject("cursor_snapshot_before_ack")
            return key, context, cursor
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
            return reject("cursor_malformed")

    def _observe_box_join(self, selected, record, before, recent, previous, current,
                          *, closed: int, decision: int) -> None:
        """Use the already selected lease and same REST responses; no extra polling."""
        if selected is None:
            return
        host, epoch, context = selected
        try:
            if (host.candidate_id != record.candidate_id
                    or host.state_revision != record.state_revision
                    or host.snapshot_sha256 != record.snapshot_sha256
                    or host.updated_at_ms != record.updated_at_ms):
                return
            detached = self._hub.private_passive_wedge_snapshot(context)
            if detached is None:
                return
            tape = detached["tape"]
            if (tape["generation"] != before["generation"]
                    or tape["invalid_frames"] != 0
                    or tuple(p for p in tape["prints"] if p.timestamp_ms < closed)
                    != tuple(p for p in before["prints"] if p.timestamp_ms < closed)):
                return
            decision = self._clock()
            cursor = self._advance_box_cursor(selected, detached, decision=decision)
            if cursor is None:
                return
            joined = join_box_l200_certified_prints(
                record, detached, None, recent, previous, current,
                closed_at_ms=closed, decision_ms=decision, cursor=cursor,
            )
            if joined is None or self._stop.is_set():
                return
            # Exact durable host + READY epoch after the calculation.
            if not any(
                ready == epoch and item.candidate_id == host.candidate_id
                and item.state_revision == host.state_revision
                and item.updated_at_ms == host.updated_at_ms
                and item.snapshot_sha256 == host.snapshot_sha256
                for item, ready in self._read_box_hosts(self._db_path, self._clock(), candidate_id=host.candidate_id)
            ):
                return
            latest = self._hub.private_passive_wedge_snapshot(context)
            if (latest is None or latest["tape"]["generation"] != tape["generation"]
                    or latest["tape"]["invalid_frames"] != 0
                    or latest["subscription_acks"] != detached["subscription_acks"]
                    or latest["book_epoch"] != detached["book_epoch"]
                    or not any(row is cursor.last for row in latest["book_frames"])
                    or tuple(p for p in latest["tape"]["prints"] if p.timestamp_ms < closed)
                    != tuple(p for p in tape["prints"] if p.timestamp_ms < closed)):
                return
            with self._lock:
                self._box_l200 = (joined, context, cursor.last, detached["book_epoch"],
                                  detached["subscription_acks"], host.updated_at_ms,
                                  tuple(p for p in tape["prints"]
                                        if joined.closed_at_ms - 120_000 <= p.timestamp_ms < closed))
            LOGGER.info("ROBOT_BOX_L200_JOIN status=OBSERVED_UNATTESTED")
        except Exception:
            # Optional evidence never interrupts the original certified flow.
            return

    def get_box_l200(self, record) -> BoxL200PrintJoin | None:
        """Bounded descriptive observation; not an entry authorization."""
        with self._lock:
            cached = self._box_l200
        if cached is None or self._stop.is_set():
            return None
        joined, context, witness, book_epoch, acks, updated, certified_prints = cached
        bound = joined.absorption
        try:
            scope = existing_pattern_entry_scope(record)
            now = self._clock()
            if (scope is None or scope.pattern != "IKIGAI_BOX"
                    or record.trading_account_id.value != "paper"
                    or scope.candidate_id != bound.candidate_id
                    or scope.state_revision != bound.state_revision
                    or scope.symbol != bound.symbol or scope.direction != bound.observation.direction
                    or record.updated_at_ms != updated
                    or record.snapshot_sha256 != bound.snapshot_sha256
                    or not bound.available_at_ms <= now <= joined.closed_at_ms + 120_000):
                return None
            current = self._hub.private_passive_wedge_snapshot(context)
            if (current is None or current["tape"]["generation"] != bound.generation
                    or current["tape"]["invalid_frames"] != 0
                    or current["subscription_acks"] != acks
                    or current["book_epoch"] != book_epoch
                    or not any(row is witness for row in current["book_frames"])
                    or tuple(p for p in current["tape"]["prints"]
                             if joined.closed_at_ms - 120_000 <= p.timestamp_ms < joined.closed_at_ms)
                    != certified_prints):
                return None
            return joined
        except Exception:
            return None

    @staticmethod
    def _window_prints(snapshot, start: int, end: int) -> tuple:
        return tuple((p, p.received_at_ms) for p in snapshot["tape"]["prints"]
                     if start <= p.timestamp_ms < end)

    def _current_box_host(self, key):
        """Read the exact existing approved host; never choose another symbol."""
        for host, epoch in self._read_box_hosts(self._db_path, self._clock(), candidate_id=key[0]):
            if (host.candidate_id, host.state_revision, host.snapshot_sha256,
                    host.updated_at_ms, epoch) == key[:5]:
                return host, epoch
        return None

    @staticmethod
    def _recent_source_matches(snapshot, *, generation, epoch, acks, witness,
                               start, end, prints, on_failure=None) -> bool:
        def reject(reason):
            if on_failure is not None:
                on_failure({"reason": reason})
            return False

        if snapshot is None:
            return reject("SOURCE_MISSING")
        if snapshot["tape"]["generation"] != generation:
            return reject("SOURCE_GENERATION")
        if snapshot["tape"]["invalid_frames"] != 0:
            return reject("SOURCE_INVALID_FRAMES")
        if snapshot["book_epoch"] != epoch:
            return reject("SOURCE_BOOK_EPOCH")
        if snapshot["subscription_acks"] != acks:
            return reject("SOURCE_ACKS")
        if not any(row is witness for row in snapshot["book_frames"]):
            return reject("SOURCE_WITNESS_MISSING")
        if PatternFlowObserver._window_prints(snapshot, start, end) != prints:
            return reject("SOURCE_WINDOW_PRINTS")
        return True

    def _recent_boundary_once(self) -> bool:
        """One exact overlap request for the already selected boundary lease."""
        cached = self._box_cursor
        selected = self._boundary_selected
        if cached is None or selected is None or self._stop.is_set():
            return False
        chosen, _, _ = selected
        pattern = chosen.signal_snapshot.get("pattern")
        triangle = pattern in TRIANGLE_PATTERNS
        l_shape = pattern == "L-shape"
        mirror = pattern == "MIRROR"
        head_shoulders = pattern in _HEAD_SHOULDERS_PATTERNS
        callback = (self._head_shoulders_callback if head_shoulders else
                    self._triangle_callback if triangle else self._l_shape_callback
                    if l_shape else self._mirror_callback if mirror else self._wedge_callback)
        if callback is None:
            self._native_stage("boundary_callback_unbound")
            return False
        key, context, _ = cached
        try:
            now = self._clock()
            if (self._last_recent_request_ms is not None
                    and now - self._last_recent_request_ms < 8_000):
                self._native_stage("boundary_rest_cadence")
                return False
            host_and_epoch = self._current_boundary_host(key, chosen)
            if host_and_epoch is None:
                self._native_stage("boundary_host_changed")
                self._clear_box_cursor()
                return False
            host, ready_epoch = host_and_epoch
            selected = host, ready_epoch, context
            detached = self._hub.private_passive_wedge_snapshot(context)
            cursor = self._advance_box_cursor(selected, detached, decision=self._clock())
            if cursor is None:
                self._native_stage("boundary_cursor_lost")
                return False
            directions = self._boundary_scope(host, self._clock())
            if not directions:
                return False
            window = (
                recent_triangle_window(host, detached, cursor, direction=directions[0],
                                       decision_ms=self._clock())
                if triangle else recent_head_shoulders_window(
                    host, detached, cursor, decision_ms=self._clock())
                if head_shoulders else recent_l_shape_window(
                    host, detached, cursor, decision_ms=self._clock())
                if l_shape else recent_mirror_window(
                    host, detached, cursor, decision_ms=self._clock())
                if mirror else recent_wedge_window(
                    host, detached, cursor, decision_ms=self._clock(),
                    **self._wedge_account_kwargs(host))
            )
            if window is None:
                self._native_stage("boundary_window_lost")
                return False
            start, end = window
            prints = self._window_prints(detached, start, end)
            witness, epoch = cursor.last, detached["book_epoch"]
            acks = detached["subscription_acks"]
            if self._native_monitor_selector is not None:
                self._native_pool_last = host.candidate_id
            self._native_stage("boundary_rest_attempt")
            recent = self._json("/v5/market/recent-trade", params={
                "category": "linear", "symbol": host.symbol.value, "limit": 1000,
            })
            decision = self._clock()
            if triangle:
                joined = tuple(join_triangle_recent_prints(
                    host, detached, cursor, recent, direction=direction,
                    window=window, decision_ms=decision,
                    bounds_at_ms=lambda stamp: self._triangle_bounds(host, stamp),
                ) for direction in directions)
            elif head_shoulders:
                joined = (join_head_shoulders_recent_prints(
                    host, detached, cursor, recent, window=window, decision_ms=decision),)
            elif l_shape:
                joined = (join_l_shape_recent_prints(
                    host, detached, cursor, recent, window=window, decision_ms=decision),)
            elif mirror:
                joined = (join_mirror_recent_prints(
                    host, detached, cursor, recent, window=window, decision_ms=decision),)
            else:
                joined = (join_wedge_recent_prints(
                    host, detached, cursor, recent, window=window, decision_ms=decision,
                    **self._wedge_account_kwargs(host)),)
            results = tuple(result for result in joined
                            if result is not None and (l_shape or mirror or result.boundary_crossing is not None))
            if not results or self._stop.is_set():
                self._native_stage("boundary_join_unproven")
                return False
            if (self._current_boundary_host(key, chosen) is None
                    or not self._recent_source_matches(
                        self._hub.private_passive_wedge_snapshot(context),
                        generation=cursor.generation, epoch=epoch, acks=acks, witness=witness,
                        start=start, end=end, prints=prints)):
                self._native_stage("boundary_source_changed")
                self._clear_box_cursor()
                return False
            if self._clock() > end + RECENT_BOX_MAX_AGE_MS:
                self._native_stage("boundary_receipt_expired")
                return False
            with self._lock:
                if self._stop.is_set():
                    return False
                self._boundary_recent = (results, context, key[:5], epoch, acks, witness, prints)
            # Notify only while the same exact receipt is still usable.
            failures = []
            if not self._get_boundary_recent(host, on_failure=failures.append):
                self._native_stage("boundary_tail_unproven")
                # Only this pre-owner refusal is reported. Use the actual
                # evaluated predicates, not a second snapshot or clock sample.
                LOGGER.info(
                    "ROBOT_BOUNDARY_TAIL_REJECT candidate_id=%s revision=%s snapshot_sha256=%s "
                    "pattern=%s window_start_ms=%s window_end_ms=%s rest_join_ms=%s failures=%s",
                    host.candidate_id, host.state_revision, host.snapshot_sha256,
                    pattern, start, end, decision, json.dumps(failures, separators=(",", ":")),
                )
                return False
            self._notify_boundary_owner(callback, host, ready_epoch)
            return True
        except Exception as error:
            self._native_stage("boundary_attempt_exception")
            LOGGER.debug("Boundary recent source unavailable: %s", type(error).__name__)
            return False

    def _notify_boundary_owner(self, callback, host, ready_epoch) -> None:
        """Observe the existing boolean outcome and its exact refusal, if supplied."""
        reasons: list[str] = []
        token = _BOUNDARY_REFUSAL_CONTEXT.set((host, reasons))
        try:
            self._native_stage("boundary_owner_notified")
            outcome = callback(host, ready_epoch)
            self._native_stage("boundary_owner_committed" if outcome is True else
                               "boundary_owner_refused" if outcome is False else
                               "boundary_owner_outcome_unproven")
            if outcome is False:
                self._native_stage(
                    "boundary_reject_" + (reasons[0].lower() if reasons else "unproven"))
        except Exception as error:
            self._native_stage("boundary_owner_exception")
            LOGGER.warning("Boundary flow owner unavailable: %s", type(error).__name__)
        finally:
            _BOUNDARY_REFUSAL_CONTEXT.reset(token)

    def _boundary_receipts_current(self, record, cached, *, on_failure=None) -> tuple:
        """Check original host and native live tail on one retained lease."""
        def reject(reason, **facts):
            if on_failure is not None:
                on_failure({"reason": reason, **facts})

        if cached is None or self._stop.is_set():
            reject("CACHE_OR_STOP")
            return ()
        results, context, key, epoch, acks, witness, prints = cached
        try:
            now = self._clock()
            directions = self._boundary_scope(record, now)
            if not directions or not self._same_recent_host(record, key):
                reject("HOST_OR_SCOPE", now_ms=now)
                return ()
            current = self._hub.private_passive_wedge_snapshot(context)
            valid = []
            hs_scope = (head_shoulders_recent_scope(record, decision_ms=now)
                        if record.signal_snapshot.get("pattern") in _HEAD_SHOULDERS_PATTERNS else None)
            for result in results:
                direction = result.absorption.direction
                if (result.candidate_id != record.candidate_id
                        or result.symbol != record.symbol.value
                        or result.pattern != record.signal_snapshot.get("pattern")
                        or direction not in directions):
                    reject("RECEIPT_IDENTITY_OR_DIRECTION", now_ms=now)
                    continue
                if not result.available_at_ms <= now <= result.end_ms + RECENT_BOX_MAX_AGE_MS:
                    reject("RECEIPT_CLOCK", now_ms=now, available_at_ms=result.available_at_ms,
                           end_ms=result.end_ms)
                    continue
                if not self._recent_source_matches(
                        current, generation=result.generation, epoch=epoch, acks=acks,
                        witness=witness, start=result.start_ms, end=result.end_ms, prints=prints,
                        on_failure=on_failure):
                    continue
                if not self._recent_native_tail_current(
                        current, witness=witness, symbol=result.symbol, now=now,
                        on_failure=on_failure):
                    continue
                # A known later print back inside/opposite invalidates the
                # crossing. Do not ignore a late source fact or invent a new one.
                returned = False
                for p in current["tape"]["prints"]:
                    if p.timestamp_ms < result.end_ms:
                        continue
                    if result.pattern in ("L-shape", "MIRROR"):
                        from robot_l_shape import frozen_terms
                        terms = frozen_terms(record.signal_snapshot)
                        if (not p.timestamp_ms <= p.received_at_ms <= now
                                or not (terms.reference < p.price < terms.target
                                        if direction == "LONG"
                                        else terms.target < p.price < terms.reference)):
                            returned = True
                            break
                        continue
                    if result.pattern in _HEAD_SHOULDERS_PATTERNS:
                        boundary = hs_scope[2](p.timestamp_ms) if hs_scope is not None else None
                        if (boundary is None or boundary.direction != direction
                                or not p.timestamp_ms <= p.received_at_ms <= now
                                or (p.price <= boundary.price if direction == "LONG"
                                    else p.price >= boundary.price)):
                            returned = True
                            break
                        continue
                    lower, upper = self._boundary_bounds(record, p.timestamp_ms)
                    if (not p.timestamp_ms <= p.received_at_ms <= now
                            or not isinstance(lower, Decimal) or not isinstance(upper, Decimal)
                            or not lower.is_finite() or not upper.is_finite()
                            or not 0 < lower < upper
                            or (p.price <= upper if direction == "LONG" else p.price >= lower)):
                        returned = True
                        break
                if not returned:
                    valid.append(result)
                else:
                    reject("LATER_PRINT_RETURN_OR_INVALID", now_ms=now,
                           print_ms=p.timestamp_ms, received_ms=p.received_at_ms,
                           end_ms=result.end_ms)
            return tuple(valid)
        except Exception:
            reject("RECEIPT_CHECK_EXCEPTION")
            return ()

    def _get_boundary_recent(self, record, *, on_failure=None) -> tuple:
        with self._lock:
            cached = self._boundary_recent
        return self._boundary_receipts_current(record, cached, on_failure=on_failure)

    def get_wedge_recent(self, record) -> tuple:
        """Live Wedge receipt; no REST, DB writes or order authority."""
        if record.signal_snapshot.get("pattern") not in ("Falling Wedge", "Rising Wedge"):
            return ()
        return self._get_boundary_recent(record)

    def get_l_shape_recent(self, record) -> tuple:
        if record.signal_snapshot.get("pattern") != "L-shape":
            return ()
        return self._get_boundary_recent(record)

    def get_head_shoulders_recent(self, record) -> tuple:
        if record.signal_snapshot.get("pattern") not in _HEAD_SHOULDERS_PATTERNS:
            return ()
        return self._get_boundary_recent(record)

    def get_mirror_recent(self, record) -> tuple:
        if record.signal_snapshot.get("pattern") != "MIRROR":
            return ()
        return self._get_boundary_recent(record)

    def _triangle_receipts_current(self, record, cached) -> tuple:
        # Keep the existing Triangle execution pin family-specific.
        if record.signal_snapshot.get("pattern") not in TRIANGLE_PATTERNS:
            return ()
        return self._boundary_receipts_current(record, cached)

    def get_triangle_recent(self, record) -> tuple:
        """Live exact-host Triangle receipt, with no REST, DB writes or order authority."""
        if record.signal_snapshot.get("pattern") not in TRIANGLE_PATTERNS:
            return ()
        return self._get_boundary_recent(record)

    def pin_triangle_recent_for_entry(self, record) -> bool:
        if record.signal_snapshot.get("pattern") not in TRIANGLE_PATTERNS:
            return False
        return self._pin_boundary_recent_for_entry(record)

    def pin_wedge_recent_for_entry(self, record) -> bool:
        if record.signal_snapshot.get("pattern") not in ("Falling Wedge", "Rising Wedge"):
            return False
        return self._pin_boundary_recent_for_entry(record)

    def pin_l_shape_recent_for_entry(self, record) -> bool:
        if record.signal_snapshot.get("pattern") != "L-shape":
            return False
        return self._pin_boundary_recent_for_entry(record)

    def pin_head_shoulders_recent_for_entry(self, record) -> bool:
        if record.signal_snapshot.get("pattern") not in _HEAD_SHOULDERS_PATTERNS:
            return False
        return self._pin_boundary_recent_for_entry(record)

    def pin_mirror_recent_for_entry(self, record) -> bool:
        if record.signal_snapshot.get("pattern") != "MIRROR":
            return False
        return self._pin_boundary_recent_for_entry(record)

    def _pin_boundary_recent_for_entry(self, record) -> bool:
        """Retain one original directional wave through protected promotion.

        Reuse the same hub lease as Box. Ambiguous direction, stale tail or an
        existing pin cannot create another order or extend the wave deadline.
        """
        with self._lock:
            cached = self._boundary_recent
            if self._boundary_entry_pin is not None or self._box_entry_pin is not None:
                return False
        results = self._boundary_receipts_current(record, cached)
        if len(results) != 1:
            return False
        result, = results
        if result.pattern in ("L-shape", "MIRROR"):
            # The Scanner already found the setup. Do not require a fictitious
            # second breakout; the quote owner still checks live price and risk.
            wave = (result.print_transition.buy_wave_accelerating
                    if result.absorption.direction == "LONG"
                    else result.print_transition.sell_wave_accelerating)
        else:
            wave = result.boundary_crossing.wave_accelerating
        if wave is not True:
            return False
        _, context, *rest = cached
        pinned = ((result,), context, *rest)
        if not self._hub.retain_box_flow_for_promotion(
                context, expires_at_ms=result.end_ms + RECENT_BOX_MAX_AGE_MS):
            return False
        if self._boundary_receipts_current(record, pinned) != (result,):
            self._hub.release_box_flow_handoff(context)
            return False
        # Freeze the original host too: after the canonical owner persists an
        # intent its revision changes, but the live source must remain the SAME.
        from copy import deepcopy
        original = deepcopy(record)
        with self._lock:
            self._boundary_entry_pin = (original, pinned)
        return True

    def get_pinned_triangle_recent(self, record):
        if record.signal_snapshot.get("pattern") not in TRIANGLE_PATTERNS:
            return None
        return self._get_pinned_boundary_recent(record)

    def get_pinned_wedge_recent(self, record):
        if record.signal_snapshot.get("pattern") not in ("Falling Wedge", "Rising Wedge"):
            return None
        return self._get_pinned_boundary_recent(record)

    def get_pinned_l_shape_recent(self, record):
        if record.signal_snapshot.get("pattern") != "L-shape":
            return None
        return self._get_pinned_boundary_recent(record)

    def get_pinned_head_shoulders_recent(self, record):
        if record.signal_snapshot.get("pattern") not in _HEAD_SHOULDERS_PATTERNS:
            return None
        return self._get_pinned_boundary_recent(record)

    def get_pinned_mirror_recent(self, record):
        if record.signal_snapshot.get("pattern") != "MIRROR":
            return None
        return self._get_pinned_boundary_recent(record)

    def _get_pinned_boundary_recent(self, record):
        """One original pre-commit receipt, including after planned promotion."""
        with self._lock:
            pin = self._boundary_entry_pin
        if pin is None:
            return None
        original, cached = pin
        if (record.signal_snapshot != original.signal_snapshot
                or record.symbol != original.symbol
                or not self._same_recent_host(record, cached[2])):
            return None
        results = self._boundary_receipts_current(original, cached)
        return results[0] if len(results) == 1 else None

    def triangle_impulse_source_current(self, record, *, ready_version) -> bool:
        return self._boundary_impulse_source_current(record, ready_version=ready_version, wedge=False)

    def wedge_impulse_source_current(self, record, *, ready_version) -> bool:
        return self._boundary_impulse_source_current(record, ready_version=ready_version, wedge=True)

    def l_shape_impulse_source_current(self, record, *, ready_version) -> bool:
        return self._boundary_impulse_source_current(
            record, ready_version=ready_version, wedge=False, l_shape=True)

    def mirror_impulse_source_current(self, record, *, ready_version) -> bool:
        return self._boundary_impulse_source_current(
            record, ready_version=ready_version, wedge=False, mirror=True)

    def head_shoulders_impulse_source_current(self, record, *, ready_version) -> bool:
        return self._boundary_impulse_source_current(
            record, ready_version=ready_version, wedge=False, head_shoulders=True)

    def _boundary_impulse_source_current(self, record, *, ready_version, wedge, l_shape=False,
                                         mirror=False, head_shoulders=False) -> bool:
        """Check committed entry against its ORIGINAL pin, never a new wave."""
        from robot_entry_limit import (
            TRIANGLE_IMPULSE_LIMIT_MODE, WEDGE_IMPULSE_LIMIT_MODE,
            triangle_impulse_intent_matches_source, wedge_impulse_intent_matches_source,
            L_SHAPE_IMPULSE_LIMIT_MODE, l_shape_impulse_intent_matches_source,
            MIRROR_IMPULSE_LIMIT_MODE, mirror_impulse_intent_matches_source,
            HEAD_SHOULDERS_IMPULSE_LIMIT_MODE, head_shoulders_impulse_intent_matches_source,
        )
        mode = HEAD_SHOULDERS_IMPULSE_LIMIT_MODE if head_shoulders else (
            MIRROR_IMPULSE_LIMIT_MODE if mirror else L_SHAPE_IMPULSE_LIMIT_MODE if l_shape else (
                WEDGE_IMPULSE_LIMIT_MODE if wedge else TRIANGLE_IMPULSE_LIMIT_MODE))
        patterns = _HEAD_SHOULDERS_PATTERNS if head_shoulders else (
            ("MIRROR",) if mirror else ("L-shape",) if l_shape else (
                ("Falling Wedge", "Rising Wedge") if wedge else TRIANGLE_PATTERNS))
        with self._lock:
            pin = self._boundary_entry_pin
        if pin is None:
            return False
        original, cached = pin
        try:
            account = self._flow_account.value if wedge else "paper"
            if account != "paper" and (not account.startswith("simulation:")
                    or not account.removeprefix("simulation:")):
                return False
            execution = record.robot_state["execution"]
            intent = execution["head_shoulders_impulse_intent" if head_shoulders else
                               "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                               "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
            if (original.signal_snapshot.get("pattern") not in patterns
                    or record.status not in {"APPROVED", "OPEN"}
                    or record.trading_account_id.value != account
                    or original.trading_account_id.value != account
                    or record.candidate_id != original.candidate_id
                    or record.snapshot_sha256 != original.snapshot_sha256
                    or record.signal_snapshot != original.signal_snapshot
                    or record.symbol != original.symbol
                    or record.state_revision <= original.state_revision
                    or execution["entry_mode"] != mode
                    or record.robot_state["direction"] != intent["direction"]
                    or ready_version != cached[2][4]
                    or execution["entry_admission_version"] != ready_version
                    or self._clock() > intent["expires_at_ms"]):
                return False
            results = self._boundary_receipts_current(original, cached)
            validator = (head_shoulders_impulse_intent_matches_source if head_shoulders else
                         mirror_impulse_intent_matches_source if mirror else l_shape_impulse_intent_matches_source if l_shape else
                         wedge_impulse_intent_matches_source if wedge else triangle_impulse_intent_matches_source)
            return len(results) == 1 and validator(
                intent, original, results[0], ready_version=ready_version,
                **({"simulation_account": account} if account != "paper" else {}))
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            return False

    def triangle_impulse_event_valid(self, record, book, *, ready_version, now_ms) -> bool:
        return self._boundary_impulse_event_valid(
            record, book, ready_version=ready_version, now_ms=now_ms, wedge=False)

    def wedge_impulse_event_valid(self, record, book, *, ready_version, now_ms) -> bool:
        return self._boundary_impulse_event_valid(
            record, book, ready_version=ready_version, now_ms=now_ms, wedge=True)

    def l_shape_impulse_event_valid(self, record, book, *, ready_version, now_ms) -> bool:
        return self._boundary_impulse_event_valid(
            record, book, ready_version=ready_version, now_ms=now_ms, wedge=False, l_shape=True)

    def mirror_impulse_event_valid(self, record, book, *, ready_version, now_ms) -> bool:
        return self._boundary_impulse_event_valid(
            record, book, ready_version=ready_version, now_ms=now_ms, wedge=False, mirror=True)

    def head_shoulders_impulse_event_valid(self, record, book, *, ready_version, now_ms) -> bool:
        return self._boundary_impulse_event_valid(
            record, book, ready_version=ready_version, now_ms=now_ms, wedge=False, head_shoulders=True)

    def _boundary_impulse_event_valid(self, record, book, *, ready_version, now_ms, wedge,
                                      l_shape=False, mirror=False, head_shoulders=False) -> bool:
        """Check original wave AND executable event against frozen live bounds."""
        from terminal.market_data.models import BookHealth, NormalizedOrderBook
        try:
            if not self._boundary_impulse_source_current(
                    record, ready_version=ready_version, wedge=wedge, l_shape=l_shape,
                    mirror=mirror, head_shoulders=head_shoulders):
                return False
            with self._lock:
                pin = self._boundary_entry_pin
            if pin is None:
                return False
            original, _ = pin
            intent = record.robot_state["execution"]["head_shoulders_impulse_intent" if head_shoulders else
                "mirror_impulse_intent" if mirror else "l_shape_impulse_intent" if l_shape else
                "wedge_impulse_intent" if wedge else "triangle_impulse_intent"]
            if (not isinstance(book, NormalizedOrderBook)
                    or book.symbol != record.symbol or book.health is not BookHealth.READY
                    or not book.bids or not book.asks
                    or type(now_ms) is not int or type(book.received_at_ms) is not int
                    or not intent["decision_ms"] <= book.received_at_ms <= now_ms <= intent["expires_at_ms"]
                    or now_ms - book.received_at_ms > 1000):
                return False
            for stamp in (book.source_event_at_ms, book.source_matching_engine_cts_ms):
                if stamp is not None and (type(stamp) is not int
                        or not intent["flow_end_ms"] <= stamp <= now_ms):
                    return False
            if l_shape or mirror:
                from robot_l_shape import frozen_terms
                terms = frozen_terms(original.signal_snapshot)
                bid, ask = book.bids[0].price.value, book.asks[0].price.value
                stop, take = Decimal(intent["stop_price"]), Decimal(intent["take_price"])
                if terms.direction != intent["direction"] or not 0 < bid < ask:
                    return False
                return (max(terms.reference, stop) < bid < ask < take
                        if terms.direction == "LONG"
                        else take < bid < ask < min(terms.reference, stop))
            if head_shoulders:
                scope = head_shoulders_recent_scope(original, decision_ms=now_ms)
                if scope is None:
                    return False
                at_event, current = scope[2](book.received_at_ms), scope[2](now_ms)
                if at_event is None or current is None or scope[1] != intent["direction"]:
                    return False
                bid, ask = book.bids[0].price.value, book.asks[0].price.value
                stop, take = Decimal(intent["stop_price"]), Decimal(intent["take_price"])
                return (max(at_event.price, current.price, stop) < bid < ask < take
                        if scope[1] == "LONG" else
                        take < bid < ask < min(at_event.price, current.price, stop))
            at_event = self._boundary_bounds(original, book.received_at_ms)
            current = self._boundary_bounds(original, now_ms)
            if at_event is None or current is None:
                return False
            bid, ask = book.bids[0].price.value, book.asks[0].price.value
            stop, take = Decimal(intent["stop_price"]), Decimal(intent["take_price"])
            if not 0 < bid < ask:
                return False
            if intent["direction"] == "LONG":
                return max(at_event[1], current[1], stop) < bid < ask < take
            return take < bid < ask < min(at_event[0], current[0], stop)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RuntimeError):
            return False

    def release_triangle_entry_pin(self) -> None:
        self._release_boundary_entry_pin(TRIANGLE_PATTERNS)

    def release_wedge_entry_pin(self) -> None:
        self._release_boundary_entry_pin(("Falling Wedge", "Rising Wedge"))

    def release_l_shape_entry_pin(self) -> None:
        self._release_boundary_entry_pin(("L-shape",))

    def release_head_shoulders_entry_pin(self) -> None:
        self._release_boundary_entry_pin(_HEAD_SHOULDERS_PATTERNS)

    def release_mirror_entry_pin(self) -> None:
        self._release_boundary_entry_pin(("MIRROR",))

    def _release_boundary_entry_pin(self, patterns=None) -> None:
        """Release only the selected passive handoff, never protected coverage."""
        with self._lock:
            pin = self._boundary_entry_pin
            if (pin is not None and patterns is not None
                    and pin[0].signal_snapshot.get("pattern") not in patterns):
                return
            self._boundary_entry_pin = None
        if pin is not None:
            self._hub.release_box_flow_handoff(pin[1][1])

    def recent_once(self) -> bool:
        """One short-window read on the already selected opt-in Box lease.

        No new candidate selection, subscription, candle request or order.
        The existing eight-second observer loop is the only caller. Reuse the
        existing recent-trade request cadence fence; never queue catch-up reads.
        """
        if self._boundary_selected is not None:
            return self._recent_boundary_once()
        if self._capture_only or self._box_capture_path is None or self._stop.is_set():
            return False
        cached = self._box_cursor
        if cached is None:
            return False
        key, context, _ = cached
        try:
            now = self._clock()
            if (self._last_recent_request_ms is not None
                    and now - self._last_recent_request_ms < 8_000):
                return False
            host_and_epoch = self._current_box_host(key)
            if host_and_epoch is None:
                self._clear_box_cursor()
                return False
            host, ready_epoch = host_and_epoch
            selected = host, ready_epoch, context
            detached = self._hub.private_passive_wedge_snapshot(context)
            cursor = self._advance_box_cursor(selected, detached, decision=self._clock())
            if cursor is None:
                return False
            scope = {} if self._flow_account == _PAPER else {"simulation_account": self._flow_account.value}
            window = recent_box_window(host, detached, cursor, decision_ms=self._clock(), **scope)
            if window is None:
                return False
            start, end = window
            prints = self._window_prints(detached, start, end)
            witness, epoch = cursor.last, detached["book_epoch"]
            acks = detached["subscription_acks"]
            if self._native_monitor_selector is not None:
                self._native_pool_last = host.candidate_id
            recent = self._json("/v5/market/recent-trade", params={
                "category": "linear", "symbol": host.symbol.value, "limit": 1000,
            })
            decision = self._clock()
            result = join_box_recent_prints(
                host, detached, cursor, recent, window=window, decision_ms=decision, **scope,
            )
            if result is None or self._stop.is_set():
                return False
            # Freeze only bounded in-memory research evidence before the
            # existing host/source recheck. Entry must not wait for archive IO.
            frozen_liquidation = None
            if self._box_liquidation_enabled and self._flow_account == _PAPER:
                frozen_liquidation = self._freeze_box_liquidation_join(
                    host, ready_epoch, context, result, cursor, detached,
                    decision=decision, key=key, epoch=epoch, acks=acks,
                    witness=witness, prints=prints)
            if self._current_box_host(key) is None:
                self._clear_box_cursor()
                return False
            if not self._recent_source_matches(
                self._hub.private_passive_wedge_snapshot(context),
                generation=cursor.generation, epoch=epoch, acks=acks, witness=witness,
                start=start, end=end, prints=prints,
            ):
                self._clear_box_cursor()
                return False
            if self._clock() > end + RECENT_BOX_MAX_AGE_MS:
                return False
            with self._lock:
                if self._stop.is_set():
                    return False
                self._box_recent = (result, context, key[:5], epoch, acks, witness, prints)
            LOGGER.info("ROBOT_BOX_RECENT_JOIN status=OBSERVED_UNATTESTED")
            # Notify the existing canonical monitor before optional archive IO.
            # This callback is absent in default/capture-only operation.
            callback = self._box_entry_callback
            if callback is not None:
                try:
                    callback(host, ready_epoch)
                except Exception as error:
                    LOGGER.warning("Box impulse owner step unavailable: %s", type(error).__name__)
            if frozen_liquidation is not None:
                self._save_box_liquidation_join(
                    host, ready_epoch, result, frozen_liquidation,
                    decision=decision, epoch=epoch, acks=acks)
            return True
        except Exception as error:
            LOGGER.debug("Box recent source unavailable: %s", type(error).__name__)
            return False

    def _freeze_box_liquidation_join(
        self, host, ready_epoch, context, result, cursor, detached, *,
        decision, key, epoch, acks, witness, prints,
    ) -> tuple | None:
        """Freeze the causal prefix while the selected passive lease exists.

        No archive discovery, serialization, DB read or file IO here. The
        caller still rechecks the exact durable host and book/print source
        before notifying the trading monitor. Optional failure never delays
        the entry for a retry or changes its eligibility.
        """
        try:
            active = self._liquidation_host
            if (active is None or active[0] is not context
                    or active[2] != key[:5] or active[1].generation != cursor.generation):
                return
            lease = active[1]
            index = self._box_liquidation_archive_index
            if index is not None and (host.candidate_id in index[0] or not index[1]):
                return
            start, end = result.start_ms, result.end_ms
            snapshot = self._hub.private_liquidation_snapshot(
                context, lease, start_ms=start, decision_ms=end)
            now = self._clock()
            evidence = liquidation_archive_window(
                snapshot, lease, host_snapshot_sha256=host.snapshot_sha256,
                host_known_at_ms=max(host.updated_at_ms, host.approved_at_ms),
                ready_epoch=ready_epoch, start_ms=start, end_ms=end,
                captured_at_ms=now)
            # Do not consume a candidate's only companion slot before ACK
            # covers the complete interval. Covered silence remains UNKNOWN.
            if (evidence["status"] != "OBSERVED_EVENTS"
                    and evidence["reason"] != "NO_OBSERVED_EVENTS"):
                return
            if not (type(evidence["acknowledged_at_ms"]) is int
                    and host.updated_at_ms <= evidence["acknowledged_at_ms"] <= start):
                return
            _, states = cursor.window(start=start, end=end, decision=decision)
            if not states:
                return

            def retained_prints(source):
                return tuple(p for p in source["tape"]["prints"]
                             if start <= p.timestamp_ms < end
                             or start <= p.received_at_ms < end)

            raw_prints = retained_prints(detached)
            if self._stop.is_set() or self._liquidation_host is not active:
                return
            current = self._hub.private_passive_wedge_snapshot(context)
            if (not self._recent_source_matches(
                    current, generation=cursor.generation, epoch=epoch,
                    acks=acks, witness=witness, start=start, end=end, prints=prints)
                    or retained_prints(current) != raw_prints
                    or self._hub.private_liquidation_snapshot(
                        context, lease, start_ms=start, decision_ms=end) != snapshot):
                return
            return evidence, states, raw_prints
        except Exception as error:
            LOGGER.debug("Box liquidation companion freeze skipped: %s", type(error).__name__)
            return None

    def _save_box_liquidation_join(
        self, host, ready_epoch, result, frozen, *, decision, epoch, acks,
    ) -> None:
        """Publish a validated historical prefix, not a current-host receipt.

        The synchronous entry may advance the candidate revision or promote
        its passive lease. Those later changes cannot erase an already
        observed window. No archive proves entry, fill or source completeness.
        """
        try:
            if self._stop.is_set():
                return
            path = self._box_capture_target(host, liquidation_join=True)
            if path is None:
                return
            evidence, states, raw_prints = frozen
            start, end = result.start_ms, result.end_ms
            bbo = [{"update_id": row.update_id, "event_ms": row.event_ms,
                    "received_at_ms": row.available_at_ms,
                    "bid": row.bids[0][0], "ask": row.asks[0][0]}
                   for row in states]
            payload = json.dumps({
                "schema": "PAPER_BOX_LIQUIDATION_JOIN_V1",
                "candidate_id": host.candidate_id,
                "state_revision": host.state_revision,
                "snapshot_sha256": host.snapshot_sha256,
                "candidate_updated_at_ms": host.updated_at_ms,
                "ready_epoch": ready_epoch, "symbol": host.symbol.value,
                "start_ms": start, "end_ms": end, "decision_ms": decision,
                "captured_at_ms": evidence["captured_at_ms"],
                "book_epoch": epoch, "subscription_acks": acks,
                "book_and_print_join": asdict(result),
                "book_bbo": bbo, "prints": [asdict(p) for p in raw_prints],
                "liquidation_window": evidence, "source_complete": False,
                "trading_authorized": False,
            }, default=str, separators=(",", ":")).encode("utf-8")
            self._publish_box_archive(
                host, path, payload, lambda: not self._stop.is_set(),
                liquidation_join=True)
        except Exception as error:
            LOGGER.debug("Box liquidation companion skipped: %s", type(error).__name__)

    def get_box_recent(self, record) -> BoxRecentPrintJoin | None:
        """Fresh same-host observation, never admission or a trading signal."""
        with self._lock:
            cached = self._box_recent
        if cached is None or self._stop.is_set():
            return None
        result, context, host_key, epoch, acks, witness, prints = cached
        bound = result.absorption
        try:
            scope = existing_pattern_entry_scope(record)
            now = self._clock()
            if (scope is None or scope.pattern != "IKIGAI_BOX"
                    or record.trading_account_id.value != self._flow_account.value
                    or scope.candidate_id != bound.candidate_id
                    or scope.state_revision != bound.state_revision
                    or scope.symbol != bound.symbol or scope.direction != bound.observation.direction
                    or record.updated_at_ms != host_key[3]
                    or record.snapshot_sha256 != bound.snapshot_sha256
                    or not bound.available_at_ms <= now <= result.end_ms + RECENT_BOX_MAX_AGE_MS):
                return None
            if not self._recent_source_matches(
                self._hub.private_passive_wedge_snapshot(context),
                generation=bound.generation, epoch=epoch, acks=acks, witness=witness,
                start=result.start_ms, end=result.end_ms, prints=prints,
            ):
                return None
            return result
        except Exception:
            return None

    def _pinned_box_source_current(self, cached) -> bool:
        """Check exact certificate and native tail after the original witness.

        No REST, subscription, DB read or mutation on the matching owner.
        A new snapshot, missing native delta, stale clock, lost lease or late
        print invalidates the original impulse; never renew its deadline.
        """
        try:
            result, context, _host_key, epoch, acks, witness, prints = cached
            now = self._clock()
            if self._stop.is_set() or not result.absorption.available_at_ms <= now <= (
                    result.end_ms + RECENT_BOX_MAX_AGE_MS):
                return False
            current = self._hub.private_passive_wedge_snapshot(context)
            if not self._recent_source_matches(
                current, generation=result.absorption.generation, epoch=epoch,
                acks=acks, witness=witness, start=result.start_ms,
                end=result.end_ms, prints=prints,
            ):
                return False
            return self._recent_native_tail_current(
                current, witness=witness, symbol=result.absorption.symbol, now=now)
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, StopIteration):
            return False

    @staticmethod
    def _recent_native_tail_current(current, *, witness, symbol, now, on_failure=None) -> bool:
        """Shared native L200 tail check for the original pinned wave."""
        def reject(reason, **facts):
            if on_failure is not None:
                on_failure({"reason": reason, "now_ms": now, **facts})
            return False

        try:
            frames = current["book_frames"]
            first = next(i for i, row in enumerate(frames) if row is witness)
            prior = None
            for received, frame in frames[first:]:
                ids = _vendor_id(frame)
                if (ids is None or frame.get("topic") != f"orderbook.200.{symbol}"
                        or frame["data"].get("s") != symbol
                        or type(received) is not int):
                    return reject("L200_FRAME_IDENTITY")
                u, seq, cts, stamp = ids
                if not 0 <= cts <= stamp <= received <= now:
                    return reject("L200_FRAME_CLOCK", cts_ms=cts, stamp_ms=stamp, received_ms=received)
                if prior is not None and (
                    frame.get("type") != "delta" or u != prior[0] + 1
                    or seq <= prior[1] or cts < prior[2] or stamp < prior[3]
                    or received < prior[4]
                ):
                    return reject("L200_SEQUENCE_OR_ORDER", prior_u=prior[0], u=u,
                                  prior_seq=prior[1], seq=seq, received_ms=received,
                                  prior_received_ms=prior[4])
                prior = u, seq, cts, stamp, received
            if prior is None:
                return reject("L200_TAIL_EMPTY")
            if not 0 <= now - prior[4] <= 2000:
                return reject("L200_TAIL_CLOCK", received_ms=prior[4], age_ms=now-prior[4])
            return True
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, StopIteration):
            return reject("L200_TAIL_UNPROVEN")

    def pin_box_recent_for_entry(self, record) -> bool:
        """Off-owner preparation: retain the exact observation through coverage arm.

        This pin never grants order authority, never extends the original
        certificate and never substitutes another candidate's source.
        """
        result = self.get_box_recent(record)
        with self._lock:
            cached = self._box_recent
            if self._boundary_entry_pin is not None:
                return False
        if result is None or cached is None or cached[0] is not result:
            return False
        if not self._pinned_box_source_current(cached):
            return False
        context = cached[1]
        if not self._hub.retain_box_flow_for_promotion(
                context, expires_at_ms=result.end_ms + RECENT_BOX_MAX_AGE_MS):
            return False
        if not self._pinned_box_source_current(cached):
            self._hub.release_box_flow_handoff(context)
            return False
        with self._lock:
            self._box_entry_pin = cached
        return True

    def get_pinned_box_recent(self, record) -> BoxRecentPrintJoin | None:
        """Read the exact pre-entry pin, including after planned promotion."""
        with self._lock:
            cached = self._box_entry_pin
        if cached is None:
            return None
        result, _, host_key, *_ = cached
        try:
            if (record.candidate_id, record.state_revision, record.snapshot_sha256,
                    record.updated_at_ms) != host_key[:4]:
                return None
            if (record.status != "APPROVED" or record.trading_account_id.value != self._flow_account.value
                    or record.robot_state.get("phase") != "BOX_ENTRY_READY"
                    or record.robot_state.get("execution") not in (None, {})):
                return None
            return result if self._pinned_box_source_current(cached) else None
        except (AttributeError, TypeError, KeyError):
            return None

    def box_impulse_source_current(self, record) -> bool:
        """Validate a committed intent against its ORIGINAL in-process pin.

        The planned durable candidate revision changed once on commit. Do not
        call the original APPROVED revision getter or certify a fresh wave
        for an already-owned order. Restart loses the pin, hence blocks entry.
        """
        with self._lock:
            cached = self._box_entry_pin
        if cached is None:
            return False
        result, _, host_key, *_ = cached
        try:
            execution = record.robot_state["execution"]
            intent = execution["box_impulse_intent"]
            if (record.trading_account_id.value != self._flow_account.value
                    or record.status not in {"APPROVED", "OPEN"}
                    or record.signal_snapshot["pattern"] != "IKIGAI_BOX"
                    or execution["entry_mode"] != "BOX_IMPULSE_LIMIT_V1"
                    or record.candidate_id != host_key[0]
                    or record.snapshot_sha256 != host_key[2]
                    or record.symbol.value != result.absorption.symbol
                    or intent["candidate_id"] != host_key[0]
                    or intent["candidate_revision"] != host_key[1]
                    or intent["snapshot_sha256"] != host_key[2]
                    or intent["entry_admission_version"] != host_key[4]
                    or intent["generation"] != result.absorption.generation
                    or intent["flow_end_ms"] != result.end_ms
                    or intent["print_facts_sha256"] != result.print_facts_sha256
                    or not result.absorption.available_at_ms <= intent["decision_ms"]
                    <= intent["expires_at_ms"] <= result.end_ms + RECENT_BOX_MAX_AGE_MS
                    or self._clock() > intent["expires_at_ms"]):
                return False
            return self._pinned_box_source_current(cached)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    def release_box_entry_pin(self) -> None:
        """Off-owner cleanup after a failed handoff; never release protection."""
        with self._lock:
            cached = self._box_entry_pin
            self._box_entry_pin = None
        if cached is not None:
            self._hub.release_box_flow_handoff(cached[1])

    @staticmethod
    def _passive_receipt(symbol: str, snapshot: dict | None, *,
                         require_trade_bracket: bool = True) -> dict | None:
        """Describe the locally retained interval, never exchange completeness."""
        if snapshot is None:
            return None
        frames, tape = snapshot["book_frames"], snapshot["tape"]
        acks = snapshot["subscription_acks"]
        topics = (f"orderbook.200.{symbol}", f"publicTrade.{symbol}")
        if (len(frames) < 2 or not tape["prints"] or tape["invalid_frames"] != 0
                or any(topic not in acks or acks[topic]["generation"] != tape["generation"]
                       or acks[topic]["received_at_ms"] > frames[0][0] for topic in topics)):
            return None
        prior = None
        for index, (received, frame) in enumerate(frames):
            identity = _vendor_id(frame)
            if (identity is None or frame.get("topic") != topics[0]
                    or frame["data"].get("s") != symbol
                    or frame.get("type") != ("snapshot" if index == 0 else "delta")):
                return None
            u, seq, cts, ts = identity
            if not cts <= ts <= received:
                return None
            if prior is not None and not (u == prior[0] + 1 and seq > prior[1]
                                         and cts >= prior[2] and ts >= prior[3]
                                         and received >= prior[4]):
                return None
            prior = (u, seq, cts, ts, received)
        # Retained prints must bracket the interval; Bybit cross-sequences
        # are not gap-free print counters. REST parity remains independent.
        prints = tape["prints"]
        if any(type(p.received_at_ms) is not int or p.timestamp_ms > p.received_at_ms
               for p in prints):
            return None
        bracketed = (prints[0].received_at_ms <= frames[0][0]
                     and prints[-1].received_at_ms >= frames[-1][0])
        if require_trade_bracket and not bracketed:
            return None
        return {"subscription_acks": acks, "trade_generation": tape["generation"],
                "book_update_ids_contiguous": True, "trade_interval_bracketed": bracketed,
                "trade_bracket": [asdict(prints[0]), asdict(prints[-1])] if bracketed else None,
                "public_trade_completeness": "UNPROVEN"}

    @staticmethod
    def _box_book_payload_valid(frames: tuple, *, start_ms: int, direction: str) -> bool:
        """Reject structurally unreplayable books before consuming the one-shot file."""
        if direction not in ("LONG", "SHORT"):
            return False
        baseline = frames[0][1]["data"]
        bids = _valid_side(baseline.get("b"), descending=True)
        asks = _valid_side(baseline.get("a"), descending=False)
        if (not bids or not asks or len(bids) > 200 or len(asks) > 200
                or bids[0][0] >= asks[0][0]):
            return False
        book = {"b": dict(bids), "a": dict(asks)}
        passive = "b" if direction == "LONG" else "a"
        baseline_depth = len(book[passive])
        for _, frame in frames[1:]:
            for side in ("b", "a"):
                raw = frame["data"].get(side)
                if not isinstance(raw, list) or len(raw) > 200:
                    return False
                seen = set()
                for level in raw:
                    if (not isinstance(level, list) or len(level) != 2
                            or any(isinstance(value, bool) for value in level)):
                        return False
                    price, size = map(lambda value: Decimal(str(value)), level)
                    if (not price.is_finite() or not size.is_finite()
                            or price <= 0 or size < 0 or price in seen):
                        return False
                    seen.add(price)
                    if size == 0:
                        book[side].pop(price, None)
                    else:
                        book[side][price] = size
            if (not book["b"] or not book["a"]
                    or len(book["b"]) > 200 or len(book["a"]) > 200
                    or max(book["b"]) >= min(book["a"])):
                return False
            if _vendor_id(frame)[2] < start_ms:
                baseline_depth = len(book[passive])
        # Replay freezes five levels from the LAST pre-start state. A
        # subsequent reduction in depth is evidence, not a rejection gate.
        return baseline_depth >= 5

    def _save_box_capture(self, record, ready_epoch: int, context) -> None:
        """Immutable L200 research sample, distinct from protected L1000.

        Keep the first snapshot and the fixed 20-second interval starting
        after its actual receipt. A fragment or unavailable pre-window
        baseline must never occupy a sample slot.
        No inferred fill, complete source or entry authority.
        """
        if self._stop.is_set():
            return
        try:
            path = self._box_capture_target(record)
            if path is None:
                return
            snapshot = self._hub.private_passive_wedge_snapshot(context)
            if snapshot is None:
                return
            frames = snapshot["book_frames"]
            if len(frames) < 2:
                return
            first = _vendor_id(frames[0][1])
            if first is None:
                return
            # The post-approval/post-revision snapshot is the baseline,
            # not an event observed before the immutable host was knowable.
            known = max(record.approved_at_ms, record.updated_at_ms)
            if first[2] < known or frames[0][0] < known:
                return
            # Fix the start from the first snapshot alone, before looking
            # at trades or recovery. Never backdate host availability.
            start = max(first[2], frames[0][0]) + 1
            end = start + 20_000
            cutoff = next((i for i, (_, frame) in enumerate(frames)
                           if (_vendor_id(frame) or (0, 0, 0, 0))[2] >= end), None)
            if cutoff is None:
                return
            prefix = frames[:cutoff + 1]
            receipt = self._passive_receipt(record.symbol.value,
                                            dict(snapshot, book_frames=prefix),
                                            require_trade_bracket=False)
            if receipt is None or not self._box_book_payload_valid(
                    prefix, start_ms=start,
                    direction=record.signal_snapshot["identity"]["direction"]):
                return
            now = self._clock()
            previous = None
            for received, frame in prefix:
                identity = _vendor_id(frame)
                if (not known <= identity[2] <= identity[3] <= received <= now
                        or received - identity[3] > 2000
                        or (previous is not None and (
                            received - previous[0] > 2000
                            or identity[2] - previous[1] > 2000))):
                    return
                previous = (received, identity[2])
            # The native metric uses the LAST pre-start book, including
            # any intervening deltas. A late pre-start delta invalidates
            # this fixed window; do not drop it or move the window.
            baseline = next(
                (row for row in reversed(prefix) if _vendor_id(row[1])[2] < start),
                None,
            )
            if (baseline is None or baseline[0] > start
                    or start - _vendor_id(baseline[1])[2] > 2000):
                return
            tape = snapshot["tape"]
            prints = tuple(p for p in tape["prints"] if start <= p.timestamp_ms < end)
            if not prints or any(not p.timestamp_ms <= p.received_at_ms <= now
                                 for p in prints):
                return

            def still_authorized():
                if self._stop.is_set():
                    return False
                current = self._hub.private_passive_wedge_snapshot(context)
                if (current is None or current["tape"]["generation"] != tape["generation"]
                        or current["subscription_acks"] != snapshot["subscription_acks"]
                        or not current["book_frames"]
                        or current["book_frames"][0] is not frames[0]):
                    return False
                return any(
                    epoch == ready_epoch and item.candidate_id == record.candidate_id
                    and item.state_revision == record.state_revision
                    and item.updated_at_ms == record.updated_at_ms
                    and item.snapshot_sha256 == record.snapshot_sha256
                    for item, epoch in self._read_box_hosts(self._db_path, self._clock(), candidate_id=record.candidate_id)
                )

            payload = json.dumps({
                "schema": "PAPER_BOX_PASSIVE_L200_V1",
                "candidate_id": record.candidate_id,
                "state_revision": record.state_revision,
                "snapshot_sha256": record.snapshot_sha256,
                "approved_at_ms": record.approved_at_ms,
                "candidate_updated_at_ms": record.updated_at_ms,
                "symbol": record.symbol.value,
                "direction": record.signal_snapshot["identity"]["direction"],
                "captured_at_ms": now,
                "start_ms": start, "end_ms": end, "depth": 200,
                "book_frames": prefix,
                "prints": [asdict(p) for p in prints],
                "passive_receipt": receipt,
                "source_complete": False, "trading_authorized": False,
            }, default=str, separators=(",", ":")).encode("utf-8")
            self._publish_box_archive(record, path, payload, still_authorized)
        except Exception as error:
            LOGGER.warning("Box passive capture skipped: %s", type(error).__name__)

    def _publish_box_archive(self, record, path, payload, still_authorized, *,
                             liquidation_join: bool = False) -> None:
        """Shared bounded, immutable, off-ingress archive publication."""
        if len(payload) > BOX_SAMPLE_MAX_BYTES or not still_authorized():
            return
        index_attr = ("_box_liquidation_archive_index" if liquidation_join
                      else "_box_archive_index")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(payload)
            if still_authorized():
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    setattr(self, index_attr, None)
                else:
                    index = getattr(self, index_attr)
                    if index is not None:
                        seen, free = index
                        seen.add(record.candidate_id)
                        free.remove(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _save_wedge_capture(self, record, context) -> None:
        path = self._wedge_capture_path
        if path is None or not getattr(context, "capture_book", False):
            return
        try:
            snapshot = getattr(self._hub, "private_passive_wedge_snapshot", lambda _: None)(context)
            frames = snapshot["book_frames"] if snapshot is not None else tuple(context.book_frames)
            tape = snapshot["tape"] if snapshot is not None else context.impulse_observation.snapshot()
            if (len(frames) < 2 or not tape["prints"]
                    or tape.get("invalid_frames") != 0
                    or not context.book_frames or context.book_frames[0] is not frames[0]
                    # A book's snapshot can be from an earlier APPROVED
                    # candidate on the same symbol. Never attribute that
                    # earlier book state to this host or keep its deltas.
                    or type(record.updated_at_ms) is not int
                    or frames[0][0] < record.updated_at_ms
                    or frames[0][1].get("type") != "snapshot"
                    or any(left[0] > right[0]
                           for left, right in zip(frames, frames[1:]))):
                return
            since_ms = frames[0][0]
            until_ms = frames[-1][0]
            prints = [
                asdict(item) for item in tape["prints"]
                if item.received_at_ms is not None and since_ms <= item.received_at_ms <= until_ms
            ]
            if not prints or not any(
                current.candidate_id == record.candidate_id
                and current.state_revision == record.state_revision
                and current.updated_at_ms == record.updated_at_ms
                and current.snapshot_sha256 == record.snapshot_sha256
                and current.symbol.value == record.symbol.value
                and current.status == "APPROVED"
                and (current.robot_state or {}).get("phase") == "WAITING_BREAKOUT"
                for current in self._get_candidates()
            ):
                return
            evidence = {
                "schema": "PAPER_WEDGE_PRE_BREAKOUT_CAPTURE_V1",
                "captured_at_ms": self._clock(),
                "candidate_id": record.candidate_id,
                "state_revision": record.state_revision,
                "candidate_updated_at_ms": record.updated_at_ms,
                "snapshot_sha256": record.snapshot_sha256,
                "symbol": record.symbol.value,
                "signal_snapshot": record.signal_snapshot,
                "robot_state": record.robot_state,
                "trade_generation": tape["generation"],
                "passive_receipt": self._passive_receipt(record.symbol.value, snapshot),
                "source_complete": False,
                "trading_authorized": False,
                "book_frames": frames,
                "prints": prints,
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False,
            ) as output:
                temporary = Path(output.name)
                try:
                    json.dump(evidence, output, default=str, separators=(",", ":"))
                    output.close()
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            LOGGER.warning("Wedge diagnostic capture skipped: %s", type(error).__name__)

    def start(self) -> None:
        if self._started:
            raise RuntimeError("pattern flow observer is already started")
        bind = getattr(self._hub, "bind_native_flow_wakeup", None)
        if self._native_monitor_selector is not None and callable(bind):
            bind(self._native_wakeup)
            self._native_wakeup_bound = True
        self._started = True
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._native_wakeup.set()
        if self._native_wakeup_bound:
            self._hub.unbind_native_flow_wakeup(self._native_wakeup)
        if self._started and self._thread is not threading.current_thread():
            self._thread.join(timeout=18)
        if self._flow_probe_symbol is not None:
            self._release_flow_probe(self._flow_probe_symbol)
            self._flow_probe_symbol = None
        for symbol in tuple(self._native_pool):
            self._hub.release_flow_only(symbol)
        self._native_pool.clear()
        self._native_pool_unready_since.clear()
        self._native_pool_late_recovery.clear()
        self._native_pool_served.clear()
        self._native_pool_turn.clear()
        self._native_turn_counter = 0
        self._native_pool_started.clear()
        self._native_pool_actionable.clear()
        self._native_activity.clear()
        self._native_activity_candidates = ()
        # Never close a requests.Session while the observer is still using it.
        if not self._thread.is_alive():
            self._release_boundary_entry_pin()
            self._rest.close()

    def early_preview(self, record) -> EarlyPatternFlowPreview | None:
        """Read-only 15s/15s observed taker transition before M1 closure.

        No REST, new subscription, owner callback, candidate mutation or
        trade authority. A bounded observed tape is not source-complete;
        missing prints are not silently reconstructed.
        """
        identity = _early_preview_identity(record)
        now_ms = self._clock()
        if identity is None or type(now_ms) is not int or now_ms < 2 * EARLY_PREVIEW_WINDOW_MS:
            return None
        candidate_id, revision, symbol, direction = identity
        list_contexts = getattr(self._hub, "list_flow_contexts", None)
        if list_contexts is None:
            list_contexts = getattr(self._hub, "list_contexts", None)
        if not callable(list_contexts):
            return None
        context = next((ctx for ctx in list_contexts()
                        if ctx.symbol == symbol), None)
        if (context is None or context.trades_subscription_state != "SUBSCRIBED"
                or context.trade_bootstrap_complete is not True):
            return None
        snapshot = context.impulse_observation.snapshot()
        if (not isinstance(snapshot, dict)
                or snapshot.get("symbol") != symbol
                or type(snapshot.get("generation")) is not int
                or type(snapshot.get("invalid_frames")) is not int
                or snapshot["invalid_frames"] != 0
                or snapshot.get("order_authority") is not False
                or snapshot.get("continuity") != "UNPROVEN"
                or not isinstance(snapshot.get("prints"), tuple)):
            return None

        middle = now_ms - EARLY_PREVIEW_WINDOW_MS
        start = middle - EARLY_PREVIEW_WINDOW_MS
        prior, current = [], []
        seen = set()
        last_event_ms = -1
        last_current_receipt_ms = -1
        for item in snapshot["prints"]:
            if not isinstance(item, ObservedPrint):
                return None
            if not start <= item.timestamp_ms < now_ms:
                continue
            receipt = item.received_at_ms
            # Require observed-before-decision local receipt and nonfuture
            # exchange time. Clock uncertainty fails closed.
            if (type(receipt) is not int or not item.timestamp_ms <= receipt <= now_ms
                    or item.trade_id in seen or item.timestamp_ms < last_event_ms):
                return None
            seen.add(item.trade_id)
            last_event_ms = item.timestamp_ms
            trade = TakerPrint(
                symbol, item.trade_id, item.timestamp_ms,
                item.side, item.price, item.quantity,
            )
            if item.timestamp_ms < middle:
                prior.append(trade)
            else:
                current.append(trade)
                last_current_receipt_ms = max(last_current_receipt_ms, receipt)
        if (not prior or not current or
                now_ms - last_current_receipt_ms > EARLY_PREVIEW_MAX_LAST_RECEIPT_AGE_MS):
            return None

        previous_window = aggregate_taker_prints(
            tuple(prior), symbol=symbol, start_ms=start, end_ms=middle,
        )
        current_window = aggregate_taker_prints(
            tuple(current), symbol=symbol, start_ms=middle, end_ms=now_ms,
        )
        if previous_window is None or current_window is None:
            return None
        transition = compare_flow_windows(
            previous_window, current_window, decision_ms=now_ms,
        )
        try:
            tape_digest = window_digest(snapshot["prints"], now_ms)
        except ValueError:
            tape_digest = ""  # descriptive preview remains non-authoritative
        return EarlyPatternFlowPreview(
            candidate_id=candidate_id,
            state_revision=revision,
            symbol=symbol, direction=direction,
            known_at_ms=now_ms, transport_generation=snapshot["generation"],
            transition=transition,
            gap_or_truncation=snapshot.get("gap_or_truncation") is not False,
            window_sha256=tape_digest,
        )

    def get(self, record) -> CandidateBoundFlowEvidence | None:
        """Only live same-epoch evidence; no REST or SQLite on Robot tick."""
        with self._lock:
            cached = self._receipts.get(record.candidate_id)
        if cached is None:
            return None
        evidence, source, generation = cached
        now_ms = self._clock()
        if (type(now_ms) is not int or now_ms < evidence.decision_ms
                or now_ms - evidence.closed_at_ms > 120_000):
            return None
        list_contexts = getattr(
            self._hub, "list_flow_contexts", self._hub.list_contexts,
        )
        # Passive/full promotions retain the SAME PublicTradeObservation.
        # Reconnect, release or replacement invalidate its lineage.
        context = next((
            c for c in list_contexts()
            if c.symbol == evidence.symbol and c.impulse_observation is source
        ), None)
        if (context is None
                or context.trades_subscription_state != "SUBSCRIBED"
                or context.trade_bootstrap_complete is not True):
            return None
        snapshot = source.snapshot()
        if (snapshot.get("generation") != generation
                or snapshot.get("invalid_frames") != 0):
            return None
        return evidence

    def research_timing(self, record) -> PatternImpulseTimingResearch | None:
        """Read already-certified early flow only; no trading/REST/DB authority.

        The original approved host must itself establish the post-breakout
        time. A missing certified source yields WAIT_SOURCE, not a market entry.
        """
        breakout = canonical_host_breakout_known_at_ms(record)
        if breakout is None:
            return None
        now_ms = self._clock()
        return observe_post_breakout_impulse_timing(
            record, self.get(record),
            breakout_known_at_ms=breakout, decision_ms=now_ms,
        )

    def reentry_research(
        self, record, proposal, *, previous_stop_at_ms: int,
    ) -> PatternImpulseTimingResearch | None:
        """Research the next impulse using ONLY this host's cached receipt.

        The caller must supply the canonical, previously attested STOP retry
        proposal. Neither an observer nor this result may reserve an attempt,
        enter PAPER, modify STOP/TAKE, or infer an executable fill. This path
        performs no REST, SQLite, subscription or owner-thread mutation.
        """
        from terminal.application.robot_reentry_adapter import (
            observe_post_stop_campaign_renewal,
        )

        breakout_ms = canonical_host_breakout_known_at_ms(record)
        if breakout_ms is None:
            return None
        return observe_post_stop_campaign_renewal(
            proposal, record, self.get(record),
            previous_stop_at_ms=previous_stop_at_ms,
            breakout_known_at_ms=breakout_ms,
            decision_ms=self._clock(),
        )

    def _json(self, endpoint: str, *, params: dict) -> dict:
        if endpoint == "/v5/market/recent-trade":
            self._last_recent_request_ms = self._clock()
        if getattr(self._rest, "verify", True) is False:
            raise ValueError("unverified REST TLS")
        response = self._rest.get(
            BASE_URL + endpoint, params=params, timeout=(2, 4),
            allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Bybit REST did not return HTTP 200")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("malformed Bybit REST response")
        return value

    def source_coverage(self) -> dict[str, object]:
        """Offline/read-only diagnostic of missing source, without subscriptions."""
        list_contexts = getattr(
            self._hub, "list_flow_contexts", self._hub.list_contexts,
        )
        return source_coverage_audit(
            tuple(self._get_candidates()), tuple(list_contexts()),
            now_ms=self._clock(),
        )

    def once(self, *, include_recent: bool = False) -> int:
        """One bounded observer pass; return legacy certification count.

        A due OPEN Wedge management certificate gets one existing closed-M1
        opportunity before native entry. Otherwise the native entry uses the
        existing recent-trade budget first. Legacy-only callers are unchanged.
        """
        previous_request = self._last_recent_request_ms
        now = self._clock()
        if type(now) is not int or now < 180_000:
            return 0
        # A committed handoff is never renewed. After its original expiry,
        # release only the passive retained source; protected coverage owns
        # cancellation/fill/STOP/TAKE independently.
        with self._lock:
            pin = self._boundary_entry_pin
            box_pin = self._box_entry_pin
        if pin is not None and now > pin[1][0][0].end_ms + RECENT_BOX_MAX_AGE_MS:
            self._release_boundary_entry_pin()
        # A committed or uncertain BOX handoff also retains its original
        # pin. Leaving the expired object in memory blocks every subsequent
        # boundary pin even after the hub has expired the passive lease.
        if box_pin is not None and now > box_pin[0].end_ms + RECENT_BOX_MAX_AGE_MS:
            self.release_box_entry_pin()
        if self._capture_only:
            # Diagnostic topic/files only: no REST reads, certification,
            # cached entry evidence or Robot binding.
            self._sync_flow_probe(tuple(self._get_candidates()))
            return 0
        closed = now // 60_000 * 60_000
        with self._lock:
            # Drop old candidates proactively: the Robot may never call get()
            # for closed/invalidated IDs. Do not hold source objects forever.
            self._receipts = {
                cid: cached for cid, cached in self._receipts.items()
                if 0 <= now - cached[0].closed_at_ms <= 120_000
            }
        legacy_window = 2_000 <= now - closed <= 45_000
        if (not legacy_window and not any(callback is not None for callback in (
                self._box_entry_callback, self._triangle_callback, self._wedge_callback,
                self._l_shape_callback, self._mirror_callback, self._head_shoulders_callback))):
            if include_recent:
                self.recent_once()
            return 0

        candidates = tuple(self._get_candidates())
        self._native_activity_candidates = ()
        selected = self._sync_flow_probe(candidates)
        try:
            selected_box = selected if self._boundary_selected is None else None
            # Keep the cursor warm even when the once-per-M1 REST attempt has
            # already happened. No added REST requests or owner-thread work.
            if selected is not None:
                try:
                    detached = self._hub.private_passive_wedge_snapshot(selected[2])
                    self._advance_box_cursor(selected, detached, decision=self._clock())
                except Exception:
                    self._clear_box_cursor()
            else:
                self._clear_box_cursor()
            native_attempt = include_recent and (
                self._boundary_selected is not None
                or (selected_box is not None and self._box_entry_callback is not None)
            )
            if native_attempt and legacy_window:
                # Existing OPEN Wedge FADING serves actual position management,
                # not another entry. Give an unattempted management host the
                # existing closed-M1 pass before competing native entry. The
                # original per-host/revision/window attempt fence remains binding.
                management = tuple(record for record in candidates
                    if _open_wedge_flow_scope(record)
                    and (record.candidate_id, record.state_revision, closed) not in self._attempted)
                if management:
                    count = self._certify_closed_window(management, closed, selected_box)
                    if previous_request != self._last_recent_request_ms:
                        return count
            if native_attempt:
                # The native 20s certificate expires much sooner than a legacy
                # closed-M1 observation. Even an unsuccessful native REST read
                # consumes this pass's existing recent-trade budget. If the
                # source is not yet ready and no read occurred, allow legacy.
                self.recent_once()
                if previous_request != self._last_recent_request_ms:
                    return 0
            if not legacy_window:
                if include_recent and not native_attempt:
                    self.recent_once()
                return 0
            count = self._certify_closed_window(candidates, closed, selected_box)
            if (include_recent and not native_attempt
                    and previous_request == self._last_recent_request_ms):
                self.recent_once()
            return count
        finally:
            if (include_recent and selected is None
                    and previous_request == self._last_recent_request_ms):
                self._probe_native_activity()
            # Preserve the same optional archive validation and bounded writer,
            # but only after the selected pool member's trading/management pass.
            if (self._native_monitor_selector is not None and selected is not None
                    and not self._stop.is_set()):
                host, epoch, context = selected
                if host.signal_snapshot.get("pattern") == "IKIGAI_BOX":
                    self._save_box_capture(host, epoch, context)
                elif host.signal_snapshot.get("pattern") in ("Falling Wedge", "Rising Wedge"):
                    self._save_wedge_capture(host, context)
            self._flush_native_refusal()


    def _certify_closed_window(self, candidates, closed, selected_box) -> int:
        """Existing bounded legacy certification; no independent REST loop."""
        if (self._native_monitor_selector is not None
                and self._last_recent_request_ms is not None
                and self._clock() - self._last_recent_request_ms < 8_000):
            return 0  # Do not consume a host attempt before its shared slot is due.
        list_contexts = getattr(
            self._hub, "list_flow_contexts", self._hub.list_contexts,
        )
        contexts = {context.symbol: context for context in list_contexts()}
        eligible = []
        for record in candidates:
            # The selected native L-shape/MIRROR host uses recent overlap, not an
            # additional pair of closed-minute REST requests.
            if (self._boundary_selected is not None
                    and self._boundary_selected[0].candidate_id == record.candidate_id
                    and record.signal_snapshot.get("pattern") in ("L-shape", "MIRROR")):
                continue
            # Also observe a PROVEN host breakout before the old retest
            # entry phase, without changing its Robot order authorization.
            # No guessed Box/foreign breakout timestamps are admitted.
            entry_scope = existing_pattern_entry_scope(record)
            breakout_ms = canonical_host_breakout_known_at_ms(record)
            if (_open_wedge_flow_scope(record)
                    or entry_scope is not None
                    or (breakout_ms is not None and breakout_ms <= closed)):
                if record.symbol.value in contexts:
                    eligible.append(record)

        # Rotate only OPEN Wedge slots; preserve the relative position of
        # other legacy candidates and the existing per-window attempt fence.
        # A stable cohort larger than the per-minute capacity must not reset
        # to its earliest members every minute.
        last = self._last_management_attempt
        management = iter(sorted(
            (record for record in eligible if _open_wedge_flow_scope(record)),
            key=lambda record: (last is not None and record.candidate_id <= last,
                                record.candidate_id),
        ))
        eligible = [next(management) if _open_wedge_flow_scope(record) else record
                    for record in eligible]
        attempts = 0
        for record in eligible:
            if self._stop.is_set() or attempts >= MAX_CANDIDATES_PER_PASS:
                break
            key = (record.candidate_id, record.state_revision, closed)
            if key in self._attempted:
                continue
            self._attempted = {k for k in self._attempted if k[2] >= closed - 60_000}
            self._attempted.add(key)
            if _open_wedge_flow_scope(record):
                self._last_management_attempt = record.candidate_id
            attempts += 1
            def outcome(reason: str) -> None:
                # One attempt per candidate/revision/window, fixed codes only.
                LOGGER.warning(
                    "ROBOT_IMPULSE_SOURCE candidate_id=%s revision=%s reason=%s",
                    record.candidate_id, record.state_revision, reason,
                )
            context = contexts[record.symbol.value]
            # This method is available on real PublicTradeObservation, and
            # only when this opt-in observer was explicitly created. Never
            # increase the default ingress buffer in the normal PAPER path.
            enable_window = getattr(
                context.impulse_observation, "enable_certification_buffer", None,
            )
            if enable_window is not None:
                enable_window()
            if (context.trades_subscription_state != "SUBSCRIBED"
                    or context.trade_bootstrap_complete is not True):
                outcome("SUBSCRIPTION_NOT_READY")
                continue
            before = context.impulse_observation.snapshot()
            # Hub SymbolContext.generation is not the publicTrade cursor.
            # Only PublicTradeObservation's own before/after generation
            # comparison proves absence of a reconnect during REST reads.
            if before.get("invalid_frames") != 0:
                outcome("INVALID_FRAMES")
                continue
            # Without BOTH closed-minute prints, independent parity cannot
            # succeed. Avoid network calls and ingress pressure entirely.
            prints = before.get("prints")
            if (not isinstance(prints, tuple)
                    or not any(closed - 120_000 <= p.timestamp_ms < closed - 60_000
                               for p in prints)
                    or not any(closed - 60_000 <= p.timestamp_ms < closed
                               for p in prints)):
                outcome("TWO_CLOSED_MINUTES_MISSING")
                continue
            try:
                recent = self._json("/v5/market/recent-trade", params={
                    "category": "linear", "symbol": record.symbol.value, "limit": 1000,
                })
                previous = self._json("/v5/market/kline", params={
                    "category": "linear", "symbol": record.symbol.value,
                    "interval": "1", "start": closed - 120_000,
                    "end": closed - 60_001, "limit": 1,
                })
                current = self._json("/v5/market/kline", params={
                    "category": "linear", "symbol": record.symbol.value,
                    "interval": "1", "start": closed - 60_000,
                    "end": closed - 1, "limit": 1,
                })
                decision = self._clock()
                after = context.impulse_observation.snapshot()
                # A changed generation, removed old print, or newly discovered
                # pre-close print invalidates the pre-fetch source snapshot.
                original = {p.trade_id: p for p in before.get("prints", ())
                            if p.timestamp_ms < closed}
                observed = {p.trade_id: p for p in after.get("prints", ())
                            if p.timestamp_ms < closed}
                if (context.trades_subscription_state != "SUBSCRIBED"
                        or context.trade_bootstrap_complete is not True
                        or after.get("generation") != before.get("generation")
                        or after.get("invalid_frames") != before.get("invalid_frames")
                        or original != observed):
                    outcome("SOURCE_CHANGED_DURING_CERTIFICATION")
                    continue
                self._observe_box_join(selected_box, record, before, recent, previous, current,
                                       closed=closed, decision=decision)
                # OPEN Wedge needs certified FADING facts, not a fresh
                # standalone acceleration/entry signal.
                open_wedge = _open_wedge_flow_scope(record)
                result = certified_snapshot(
                    before, recent, previous, current,
                    closed_at_ms=closed, decision_ms=decision,
                    source_only=open_wedge,
                )
                if result is None:
                    outcome("CERTIFICATE_OR_DIRECTION_REJECTED")
                    continue
                source = result["flow_source"]
                observed_flow = result["flow_observation"]
                transition = observed_flow["transition"]
                if not isinstance(transition, FlowTransition):
                    outcome("TRANSITION_UNPROVEN")
                    continue
                receipt = CandidateBoundFlowEvidence(
                    candidate_id=record.candidate_id,
                    symbol=record.symbol.value,
                    direction=(
                        record.robot_state["direction"]
                        if open_wedge else observed_flow["direction"]
                    ),
                    state_revision=record.state_revision,
                    source_kind=source["kind"],
                    closed_at_ms=source["closed_at_ms"],
                    decision_ms=source["decision_ms"],
                    print_facts_sha256=source["print_facts_sha256"],
                    source_complete=source["source_complete"],
                    receipt_cutoff_proven=source["receipt_cutoff_proven"],
                    transport_generation_proven=source["transport_generation_proven"],
                    transition=transition,
                )
                # Evidence is advisory until the Robot independently checks
                # exact candidate/revision/direction and normal entry gates.
                with self._lock:
                    self._receipts[record.candidate_id] = (
                        receipt, context.impulse_observation,
                        before["generation"],
                    )
                outcome("CERTIFIED")
                return 1
            except Exception as error:
                outcome("SOURCE_ATTEMPT_ERROR")
                LOGGER.warning(
                    "Pattern flow read-only source unavailable: %s",
                    type(error).__name__,
                )
                continue
        return 0

    def _wait_for_pass(self, delay: float) -> bool:
        """Wake a single existing pass early on passive print ingress.

        A wake is only a scheduling hint: re-read exact candidates and market
        facts in once(). Retain the shared REST cadence and a bounded idle
        interval after each pass; never queue receipts or catch-up work.
        """
        if not self._native_wakeup_bound:
            return not self._stop.wait(delay)
        started = time.monotonic()
        deadline = started + delay
        if not self._native_wakeup.wait(delay):
            return not self._stop.is_set()
        while not self._stop.is_set():
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                break
            age = (8_000 if self._last_recent_request_ms is None
                   else self._clock() - self._last_recent_request_ms)
            wait = (remaining if age < 0 else
                    max(started + NATIVE_EVENT_MIN_IDLE_S - now,
                        (8_000 - age) / 1000, 0.0))
            if wait <= 0:
                self._native_stage("event_wakeup")
                break
            if self._stop.wait(min(remaining, wait)):
                return False
        # Coalesce all ingress up to this pass; its fresh detached snapshot
        # includes any print delivered before clear(). Later events wake again.
        self._native_wakeup.clear()
        return not self._stop.is_set()

    def _run(self) -> None:
        delay = 8.0
        while self._wait_for_pass(delay):
            started = time.monotonic()
            delay = 8.0
            try:
                self.once(include_recent=True)
                self._log_native_stages(self._clock())
                if self._native_monitor_selector is not None:
                    elapsed = time.monotonic() - started
                    if 0 <= elapsed < 8.0:
                        # Keep the original nominal pass cadence, not eight
                        # seconds PLUS work. The shared REST slot may be later.
                        delay = 8.0 - elapsed
                        if self._last_recent_request_ms is not None:
                            age = self._clock() - self._last_recent_request_ms
                            if age < 0:
                                delay = 8.0
                            else:
                                delay = max(delay, (8_000 - age) / 1000)
                    # An overrun or failed pass retains the full idle delay;
                    # never accumulate missed turns or run a catch-up burst.
            except Exception as error:
                LOGGER.warning(
                    "Pattern flow observer skipped: %s", type(error).__name__,
                )
