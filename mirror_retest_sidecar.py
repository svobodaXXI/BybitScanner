"""MIRROR-INTEGRATION-3: OBSERVE_ONLY sidecar over existing read interfaces.

Runs beside the PAPER runtime, never inside it:

* reads only through ``SQLiteStore.open_reader`` + ``read_snapshot`` (``query_only``,
  WAL; never takes the write lock and never waits for or calls the owner thread) —
  the same off-owner read path the A6 SHADOW observer uses;
* new Wedge candidates come from the durable Autopilot arrival audit
  (``load_robot_auto_decision_heads``) and the existing candidate envelopes
  (``robot_candidate_store.load_candidate``);
* the R0 account snapshot reuses ``paper_daily_equity_facts_in_transaction`` +
  ``robot_autopilot.daily_loss_gate_facts`` (the PAPER_AUTO gate facts, without
  runtime marks: open positions make it unavailable -> WAIT) and the existing
  open-trade / position / limit readers for obligations;
* closed candles come from a ``ClosedCandleSource`` (saved cache now; a live
  source is a separate runtime-acceptance step);
* journal writes go through the existing best-effort off-owner writer
  (``paper_runtime._BestEffortDiagnosticsWriter``): a full queue drops and counts.

Cost (MIRROR-INTEGRATION-6): an empty cycle costs one ``count_robot_auto_decisions`` on the
append-only audit; arrivals are re-read only when that count changed, and the R0 account snapshot
is read lazily, fresh, at most once per cycle and only when a decision in an active campaign needs it.

STOP/TAKE priority: a cycle is skipped entirely (no read at all) whenever the
caller's ``protection_busy()`` says protection work is pending or unhealthy, or
cannot answer. The daily-loss headroom is only an upper bound for R0, never a
permission: every decision stays WAIT/BLOCK, ``executable=False``,
``admission_allowed=False``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from geometry.naked_retest import PHASE_CAMPAIGN_ACTIVE, PHASE_WAITING_BREAKOUT, Boundary
from mirror_retest_observer import (
    AccountFacts,
    Observation,
    ObservationJournal,
    boundaries_from_candidate_snapshot,
    observe_closed_candle,
)
from retest_account_risk import position_worst_case_loss_usdt
from robot_candidate_store import load_candidate
from terminal.application.paper_daily_equity import msk_day_start_ms
from terminal.application.robot_autopilot import daily_loss_gate_enabled, daily_loss_gate_facts
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore
from terminal.runtime.paper_runtime import _BestEffortDiagnosticsWriter

WEDGE_PATTERNS = frozenset({"Rising Wedge", "Falling Wedge"})
COARSE_MS = 300_000
PAPER_FEE_RATE = Decimal("0.0006")   # documented PAPER per-side fee (paper_runtime.py plan fee)
OBSERVATION_QUEUE_LIMIT = 32
PROTECTION_RECHECK_EVERY = 10   # candidates between protection re-checks inside one cycle


class ClosedCandleSource(Protocol):
    def closed_candles(self, candidate_id: str, symbol: str, after_close_ms: int | None) -> Sequence[Mapping[str, Any]]:
        """Closed 5m candles with close time > ``after_close_ms`` (all when None), ascending."""


@dataclass(frozen=True)
class TrackedCandidate:
    candidate_id: str
    symbol: str
    formation_key: tuple[str, str]
    boundaries: tuple[Boundary, Boundary]


@dataclass
class SidecarMetrics:
    cycles: int = 0
    skipped_for_protection: int = 0
    read_failures: int = 0
    candidates_tracked: int = 0
    duplicates_ignored: int = 0
    candidates_unusable: int = 0
    observations_submitted: int = 0
    observations_dropped: int = 0
    fine_unavailable: int = 0
    arrival_reads: int = 0
    arrival_reads_skipped: int = 0
    account_reads: int = 0
    account_read_failures: int = 0


class _LazyAccountFacts:
    """``AccountFacts`` read only when a decision actually needs it, at most once per cycle.

    ``decide`` touches the account only for a state in an active campaign; empty
    cycles and cycles without such an event never pay for the R0 snapshot. The value
    is read fresh from the database at that moment and is never carried into another
    cycle, so no stale account data reaches a decision. A failed read gives the empty
    ``AccountFacts`` (R0 unknown -> WAIT), exactly as an eager failure did.
    """

    def __init__(self, load: Callable[[], AccountFacts], metrics: SidecarMetrics) -> None:
        self._load, self._metrics, self._value = load, metrics, None

    def _facts(self) -> AccountFacts:
        if self._value is None:
            self._metrics.account_reads += 1
            try:
                self._value = self._load()
            except Exception:
                self._metrics.account_read_failures += 1
                self._value = AccountFacts()
        return self._value

    @property
    def daily_gate(self):
        return self._facts().daily_gate

    @property
    def committed_worst_case_usdt(self):
        return self._facts().committed_worst_case_usdt


def _iso_ms(value: Any) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value)).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def read_new_wedge_arrivals(
    reader: SQLiteStore, account: TradingAccountId, *, after_ms: int,
) -> list[tuple[str, int]]:
    """``(candidate_ref, evaluated_at_ms)`` of Wedge arrivals audited after ``after_ms``."""

    heads = reader.load_robot_auto_decision_heads(account, keep_mode="PAPER_AUTO", keep_outcome="ALLOW")
    first: dict[str, int] = {}
    for record in heads:
        if record.pattern in WEDGE_PATTERNS and record.evaluated_at_ms > after_ms:
            first.setdefault(record.candidate_ref, record.evaluated_at_ms)
    return sorted(first.items(), key=lambda item: (item[1], item[0]))


def read_account_facts(
    reader: SQLiteStore, account: TradingAccountId, *, now_ms: int,
    environ: Mapping[str, str] | None = None,
    daily_marks: Callable[[], tuple[Mapping[str, Any], int]] | None = None,
    _portfolio_snapshot=None,
    _risk_candidates=None,
    _active_limits=None,
) -> AccountFacts:
    """Daily-loss gate facts and committed worst-case losses; unknown parts stay None (-> WAIT).

    The gate is the PAPER_AUTO one (``robot_autopilot_shadow._daily_loss_gate``): with ``daily_marks`` (the
    runtime's fresh mark snapshot, ``PaperRuntime._prepare_autopilot_daily_marks``) open positions are valued
    exactly as Autopilot values them; without it they make the gate unavailable (-> WAIT).
    """

    from terminal.application.robot_autopilot_shadow import _daily_loss_gate

    # The audit partition depends only on the explicit clock, not on account equity.
    # The authoritative daily-loss gate below still replays the full journal once.
    if type(now_ms) is not int:
        raise ValueError("explicit integer as_of_ms and non-negative max_mark_age_ms are required")
    business_date, _ = msk_day_start_ms(now_ms)
    decisions = reader.load_robot_auto_decisions_for_admission(
        account, candidate_ref="", source_identity="", policy_version="",
        business_date_msk=str(business_date))
    gate = _daily_loss_gate(
        reader, account, now_ms=now_ms, decisions=decisions,
        enabled=daily_loss_gate_enabled(os.environ if environ is None else environ),
        daily_marks=daily_marks,
        **({"_portfolio_snapshot": _portfolio_snapshot}
           if _portfolio_snapshot is not None else {}))

    committed = read_account_commitments(
        reader, account, _portfolio_snapshot=_portfolio_snapshot,
        _risk_candidates=_risk_candidates, _active_limits=_active_limits)
    return AccountFacts(daily_gate=gate, committed_worst_case_usdt=committed)


def read_account_commitments(
    reader, account, *, _portfolio_snapshot=None,
    _risk_candidates=None, _active_limits=None,
):
    """Collect authoritative loss commitments independently of the daily gate."""
    committed: list[Any] = []
    if _portfolio_snapshot is not None and _portfolio_snapshot.account != account:
        raise ValueError("portfolio snapshot account mismatch")
    trade_rows = (reader.load_open_robot_trades(account) if _portfolio_snapshot is None
                  else _portfolio_snapshot.open_robot_trades)
    trades = {trade.symbol.value: trade for trade in trade_rows}
    for position in reader.load_open_position_projections(account):
        trade = trades.get(position.position_key.symbol.value)
        if trade is None:
            committed.append(None)          # exposure without Robot STOP terms: unknown
            continue
        committed.append(position_worst_case_loss_usdt(
            direction=trade.direction, quantity=trade.entry_quantity, entry_price=trade.average_entry,
            stop_price=trade.stop_price, fee_rate=PAPER_FEE_RATE))
    candidates = (reader.load_robot_candidates_by_status(account, ("APPROVED", "OPEN"))
                  if _risk_candidates is None else tuple(_risk_candidates))
    if any(candidate.trading_account_id != account
           or candidate.status not in {"APPROVED", "OPEN"} for candidate in candidates):
        raise ValueError("risk candidate snapshot is invalid")
    # Within the existing owner Admission snapshot, one authoritative
    # account-wide read replaces N symbol reads. No caller-supplied rows or
    # cached risk inputs; off-owner observation retains its original path.
    limits_by_symbol = None
    if _active_limits is not None:
        limits_by_symbol = {}
        for order in _active_limits:
            if order.trading_account_id != account:
                raise ValueError("active LIMIT snapshot account mismatch")
            limits_by_symbol.setdefault(order.symbol.value, []).append(order)
    elif candidates and reader.in_robot_admission_transaction():
        limits_by_symbol = {}
        for order in reader.load_active_paper_limits_for_account(account):
            limits_by_symbol.setdefault(order.symbol.value, []).append(order)
    for candidate in candidates:
        orders = (reader.load_active_paper_limits(account, Symbol(candidate.symbol.value))
                  if limits_by_symbol is None else limits_by_symbol.get(candidate.symbol.value, ()))
        if orders:
            # Box retains the existing conservative whole-grid bound.
            # Standalone native entry risk uses the same durable proof as
            # the entry account guard; any other obligation stays unknown.
            snapshot = candidate.signal_snapshot or {}
            if snapshot.get("pattern") == "IKIGAI_BOX":
                plan = snapshot.get("plan")
                loss = ((plan or {}).get("full_position") or {}).get("net_stop_loss")
                committed.append(Decimal(str(loss)) if loss is not None else None)
            else:
                from terminal.application.triangle_impulse_entry import native_pending_entry_loss
                committed.append(native_pending_entry_loss(reader, candidate, orders[0])
                                 if len(orders) == 1 else None)
    return committed


@dataclass
class MirrorSidecar:
    database_path: Path
    account: TradingAccountId
    candidate_store_dir: Path
    candles: ClosedCandleSource
    journal: ObservationJournal
    protection_busy: Callable[[], bool]
    clock_ms: Callable[[], int]
    reader_factory: Callable[[Path], SQLiteStore] = SQLiteStore.open_reader
    writer: _BestEffortDiagnosticsWriter = field(
        default_factory=lambda: _BestEffortDiagnosticsWriter(OBSERVATION_QUEUE_LIMIT))
    metrics: SidecarMetrics = field(default_factory=SidecarMetrics)
    arrival_cursor_ms: int = 0
    tracked: dict[str, TrackedCandidate] = field(default_factory=dict)
    formations: set[tuple[str, str]] = field(default_factory=set)
    states: dict[str, dict] = field(default_factory=dict)
    candle_cursor: dict[str, int | None] = field(default_factory=dict)
    emitted: set[str] = field(default_factory=set)
    # Row count of the append-only Autopilot audit (UPDATE/DELETE are rejected by triggers) at the
    # last successful arrival read: an unchanged count proves there is no new arrival to read.
    audit_rows_seen: int | None = None

    def _protection_has_priority(self) -> bool:
        try:
            return self.protection_busy() is not False
        except Exception:
            return True

    def cycle(self) -> list[Observation]:
        """One bounded pass. Returns the observations produced (also submitted to the journal)."""

        self.metrics.cycles += 1
        if self._protection_has_priority():
            self.metrics.skipped_for_protection += 1
            return []
        try:
            reader = self.reader_factory(self.database_path)
            try:
                with reader.read_snapshot():
                    audit_rows = reader.count_robot_auto_decisions(self.account)
                    if audit_rows == self.audit_rows_seen:
                        arrivals = []                     # audit unchanged: nothing new to read
                        self.metrics.arrival_reads_skipped += 1
                    else:
                        arrivals = read_new_wedge_arrivals(reader, self.account, after_ms=self.arrival_cursor_ms)
                        self.metrics.arrival_reads += 1
            finally:
                reader.close()
        except Exception:
            self.metrics.read_failures += 1
            return []
        self.audit_rows_seen = audit_rows
        account = _LazyAccountFacts(self._read_account_facts, self.metrics)
        for ref, evaluated_at in arrivals:
            self.arrival_cursor_ms = max(self.arrival_cursor_ms, evaluated_at)
            self._track(ref)
        produced: list[Observation] = []
        for index, candidate in enumerate(list(self.tracked.values())):
            if index and index % PROTECTION_RECHECK_EVERY == 0 and self._protection_has_priority():
                self.metrics.skipped_for_protection += 1
                break                                    # protection work started: yield immediately
            produced.extend(self._advance(candidate, account))
        return produced

    def _read_account_facts(self) -> AccountFacts:
        reader = self.reader_factory(self.database_path)
        try:
            with reader.read_snapshot():
                return read_account_facts(reader, self.account, now_ms=self.clock_ms())
        finally:
            reader.close()

    def _track(self, ref: str) -> None:
        if ref in self.tracked:
            self.metrics.duplicates_ignored += 1
            return
        try:
            envelope = load_candidate(ref, store_dir=self.candidate_store_dir)
        except Exception:
            self.metrics.candidates_unusable += 1
            return
        snapshot = envelope.get("signal_snapshot") or {}
        created = _iso_ms(envelope.get("created_at"))
        key = (str(envelope.get("symbol")), str(snapshot.get("scanner_formation_id") or ref))
        if key in self.formations:
            self.metrics.duplicates_ignored += 1
            return
        boundaries = None if created is None or str(envelope.get("timeframe")) != "5" else (
            boundaries_from_candidate_snapshot(candidate_id=ref, created_at_ms=created, signal_snapshot=snapshot))
        if boundaries is None:
            self.metrics.candidates_unusable += 1
            return
        self.formations.add(key)
        self.tracked[ref] = TrackedCandidate(ref, str(envelope["symbol"]), key, boundaries)
        # Start at the 5m boundary at/before the candidate was known: nothing earlier is ever read.
        self.candle_cursor.setdefault(ref, created - created % COARSE_MS)
        self.metrics.candidates_tracked += 1

    def _advance(self, candidate: TrackedCandidate, account: AccountFacts) -> list[Observation]:
        cursor = self.candle_cursor.get(candidate.candidate_id)
        candles = self.candles.closed_candles(candidate.candidate_id, candidate.symbol, cursor)
        produced: list[Observation] = []
        for candle in candles:
            blocked = False
            fine = None
            if any((self.states.get(b.boundary_id) or {}).get("phase") == PHASE_CAMPAIGN_ACTIVE
                   for b in candidate.boundaries) and hasattr(self.candles, "fine_candles"):
                try:
                    fine = self.candles.fine_candles(candidate.symbol, candle)
                except Exception:
                    # Without 1m proof an ambiguous touch would end the campaign as UNPROVEN:
                    # hold the cursor and retry this candle on a later cycle instead.
                    self.metrics.fine_unavailable += 1
                    break
            for boundary in candidate.boundaries:
                state = self.states.get(boundary.boundary_id)
                if state is not None and state["phase"] not in (PHASE_WAITING_BREAKOUT, PHASE_CAMPAIGN_ACTIVE):
                    continue
                state, record = observe_closed_candle(
                    boundary, state, candle, symbol=candidate.symbol, account=account, fine_candles=fine)
                self.states[boundary.boundary_id] = state
                if record is not None and record.observation_id not in self.emitted:
                    self.emitted.add(record.observation_id)
                    produced.append(record)
                    self._submit(record)
                blocked = blocked or state.get("data_blocked") is True
            if blocked:
                # A gap is not consumed: hold the cursor until the missing candle arrives.
                break
            self.candle_cursor[candidate.candidate_id] = int(candle["close_time_ms"])
        return produced

    def _submit(self, record: Observation) -> None:
        if record.executable or record.admission_allowed:
            raise ValueError("only OBSERVE_ONLY records are ever submitted")
        if self.writer.submit(lambda record=record: self.journal.append([record])):
            self.metrics.observations_submitted += 1
        else:
            self.metrics.observations_dropped += 1


class CachedKlineSource:
    """Saved RETEST-4 kline cache (``<candidate_id>_5.json``): replay of real history."""

    def __init__(self, klines_dir: Path, *, up_to_ms: Callable[[], int] | None = None) -> None:
        self._dir, self._up_to = Path(klines_dir), up_to_ms
        self._cache: dict[str, list[dict]] = {}

    def closed_candles(self, candidate_id, symbol, after_close_ms):
        if candidate_id not in self._cache:
            path = self._dir / f"{candidate_id}_5.json"
            if not path.exists():
                self._cache[candidate_id] = []
            else:
                from tools.research_mirror_retest_4 import candles
                self._cache[candidate_id] = candles(json.loads(path.read_text()), COARSE_MS)
        limit = None if self._up_to is None else self._up_to()
        return [c for c in self._cache[candidate_id]
                if (after_close_ms is None or c["close_time_ms"] > after_close_ms)
                and (limit is None or c["close_time_ms"] <= limit)]
