"""Historical Wedge source + shared native Admission preconditions.

The disposable SIMULATION ledger cannot be substituted for PAPER authority.
No live source receipt, runtime coverage or execution port is synthesized.
The original campaign policy is exercised within a rollback-only transaction.
"""
from contextlib import closing
from dataclasses import dataclass
import re
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from robot_entry_limit import RobotEntryLimitError, freeze_wedge_impulse_intent
from terminal.application.robot_admission import (
    read_wedge_impulse_reservation, read_simulation_wedge_reservation_preconditions,
)
from terminal.application.robot_reentry_adapter import automatic_reentry_proposal, proven_pattern_entry
from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit_and_portfolio
from terminal.application.paper_daily_equity import msk_day_start_ms
from terminal.market_data.passive_box_replay import RECENT_BOX_WINDOW_MS, RECENT_BOX_MAX_AGE_MS
from robot_state_machine import wedge_flow_bounds
from research.simulator_v2.historical_orderbook import BookState
from terminal.domain.models import Category, PositionKey, Price, Quantity, TradingAccountId
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.persistence.sqlite_store import SQLiteStore


@dataclass(frozen=True)
class ArchiveWedgeSourceProof:
    """Archive-only evidence from the hash-pinned causal sweep; NOT a live receipt."""
    account: TradingAccountId
    source_record: object
    candidate_id: str
    revision: int
    snapshot_sha256: str
    trade_sha256: str
    book_sha256: str
    symbol: str
    direction: str
    start_ms: int
    end_ms: int
    decision_ms: int
    book: BookState
    crossing: object
    transition: object
    print_count: int
    reverse_timestamp_ties_precheck: bool

    def matches(self, record, account, now):
        # Original archived candidate (not SIMULATION re-labelled PAPER) is
        # the frozen geometry source used by the already verified sweep.
        source = self.source_record
        bounds = wedge_flow_bounds(source, self.end_ms)
        current = wedge_flow_bounds(source, now)
        long = self.direction == "LONG"
        c, t, b = self.crossing, self.transition, self.book
        return (
            self.account == account == record.trading_account_id
            and source.candidate_id == record.candidate_id
            and source.symbol == record.symbol
            and source.snapshot_sha256 == record.snapshot_sha256
            and source.signal_snapshot == record.signal_snapshot
            and source.robot_state == record.robot_state
            and source.approved_at_ms == record.approved_at_ms
            and source.updated_at_ms == record.updated_at_ms
            and self.candidate_id == record.candidate_id
            and self.revision == record.state_revision
            and self.snapshot_sha256 == record.snapshot_sha256
            and all(re.fullmatch(r"[0-9a-f]{64}", digest) is not None
                    for digest in (self.snapshot_sha256, self.trade_sha256, self.book_sha256))
            and self.symbol == b.symbol == record.symbol.value
            and self.reverse_timestamp_ties_precheck is True
            and self.direction in ("LONG", "SHORT")
            and self.direction == record.robot_state["direction"]
            and self.end_ms - self.start_ms == RECENT_BOX_WINDOW_MS
            and record.updated_at_ms < self.start_ms < self.end_ms
                <= self.decision_ms == now <= self.end_ms + RECENT_BOX_MAX_AGE_MS
            and self.start_ms <= c.inside_print_at_ms < c.outside_print_at_ms
                <= c.last_outside_print_at_ms < c.book_event_at_ms < self.end_ms
            and c.book_event_at_ms <= c.book_available_at_ms <= b.available_at_ms < now
            and c.last_outside_print_at_ms <= b.engine_at_ms <= b.available_at_ms
            and now - b.available_at_ms <= 1000
            and 1 <= c.directional_outside_prints <= self.print_count
            and c.wave_accelerating is True and t.known_at_ms == now
            and (t.buy_wave_accelerating if long else t.sell_wave_accelerating) is True
            and bounds is not None and current is not None
            and c.boundary_at_end == bounds[1 if long else 0]
            and 0 < c.best_bid < c.best_ask and 0 < b.best_bid[0] < b.best_ask[0]
            and (c.best_bid > bounds[1] and b.best_bid[0] > current[1] if long else
                 c.best_ask < bounds[0] and b.best_ask[0] < current[0])
        )


class _RollbackHistoricalProbe(Exception):
    """Rollback any temporary campaign reservation on refusal."""


def _check_simulation_reservation(store, seeded, runtime, proof):
    """Reach real portfolio risk in the run-private transaction; no order port."""
    rejection = []
    audit = {"historical_source_valid": False, "shared_preconditions_passed": False,
             "campaign_risk_usdt": None, "portfolio_available": False,
             "portfolio_error": None, "native_account_headroom_usdt": None}
    try:
        with store.robot_admission_transaction():
            if not proof.matches(seeded, seeded.trading_account_id, proof.decision_ms):
                audit["blocker"] = "SIMULATION_ARCHIVE_SOURCE_INVALID"
                raise _RollbackHistoricalProbe
            audit["historical_source_valid"] = True
            # Reconstruct the original approval at its actual timestamp; a
            # future candle confirmation cannot retroactively mint attempt 1.
            snapshot = seeded.signal_snapshot
            source_close = snapshot["scanner_source_candle_time_ms"] + int(
                snapshot["scanner_source_timeframe"]) * 60_000
            audit.update(
                historical_approved_at_ms=seeded.approved_at_ms,
                source_candle_close_ms=source_close,
                approval_minus_source_close_ms=seeded.approved_at_ms - source_close,
                native_pattern_proven_at_approval=proven_pattern_entry(
                    snapshot, now_ms=seeded.approved_at_ms) is not None,
                native_pattern_proven_at_decision=proven_pattern_entry(
                    snapshot, now_ms=proof.decision_ms) is not None,
            )
            proposal = automatic_reentry_proposal(
                store, seeded.trading_account_id, candidate_id=seeded.candidate_id,
                symbol=seeded.symbol, snapshot=seeded.signal_snapshot,
                now_ms=seeded.approved_at_ms)
            if (proposal is None or proposal.previous_stop_exec_id is not None
                    or proposal.original_risk_budget_usdt is None):
                audit["blocker"] = "SIMULATION_INITIAL_CAMPAIGN_UNPROVEN"
                audit["blocker_detail"] = (
                    "SOURCE_CANDLE_NOT_CLOSED_AT_APPROVAL"
                    if seeded.approved_at_ms < source_close else "INITIAL_CAMPAIGN_NOT_PROVEN")
                raise _RollbackHistoricalProbe
            store.create_robot_reentry_campaign(
                account=seeded.trading_account_id, campaign_id=proposal.campaign_id,
                first_candidate_id=seeded.candidate_id,
                frozen_thesis_sha256=proposal.frozen_thesis_sha256, direction=proposal.direction,
                original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                reserved_risk_usdt=proposal.reserved_risk_usdt,
                reserved_at_ms=seeded.approved_at_ms)
            risk = read_simulation_wedge_reservation_preconditions(
                store, account=seeded.trading_account_id, candidate_id=seeded.candidate_id,
                expected_revision=seeded.state_revision, expected_ready_version=runtime.version,
                rejection=rejection)
            if risk is None:
                audit["blocker"] = rejection[0]
                raise _RollbackHistoricalProbe
            audit["shared_preconditions_passed"] = True
            audit["campaign_risk_usdt"] = str(risk)
            maximum, portfolio = _box_impulse_account_limit_and_portfolio(
                store, seeded.trading_account_id, now_ms=proof.decision_ms, daily_marks=None)
            audit["portfolio_available"] = portfolio.get("available") is True
            audit["portfolio_error"] = portfolio.get("data_error")
            audit["native_account_headroom_usdt"] = None if maximum is None else str(maximum)
            if maximum is None or not maximum.is_finite() or maximum <= 0:
                audit["blocker"] = "COMMIT_ACCOUNT_RISK"
                raise _RollbackHistoricalProbe
            # This slice has no native SIMULATION risk/intent/STOP-first executor.
            # Do not let a successful read produce an admission or orphan reserve.
            audit["blocker"] = "SIMULATION_ATOMIC_PROTECTED_EXECUTOR_UNBOUND"
            raise _RollbackHistoricalProbe
    except _RollbackHistoricalProbe:
        return audit


def probe_historical_wedge_admission(record, archive_book, *, decision_ms, tick_size, trade_sha256, book_sha256,
                                     window, crossing, transition, print_count, reverse_timestamp_ties_precheck):
    """Exercise live-source refusal and shared SIMULATION reservation preconditions.

    The initial candidate/runtime are explicitly reconstructed simulation
    inputs, not evidence of actual historical PAPER readiness or ownership.
    """
    if (archive_book.symbol != record.symbol.value
            or not record.approved_at_ms <= archive_book.available_at_ms < decision_ms
            or not isinstance(tick_size, Decimal) or not tick_size.is_finite()
            or tick_size <= 0):
        raise ValueError("invalid causal Wedge simulation input")
    account = TradingAccountId("simulation:" + uuid4().hex)
    # The archive has a publication timestamp, not a live receipt/coverage.
    book = NormalizedOrderBook(
        record.symbol,
        tuple(PriceLevel(Price(p), Quantity(q)) for p, q in archive_book.bids),
        tuple(PriceLevel(Price(p), Quantity(q)) for p, q in archive_book.asks),
        BookHealth.NOT_READY, archive_book.available_at_ms,
        min(len(archive_book.bids), len(archive_book.asks)),
    )
    paper = TradingAccountId("paper")
    with TemporaryDirectory(prefix="wedge-historical-admission-") as root:
        with closing(SQLiteStore.open(Path(root) / "simulation.sqlite3")) as store:
            runtime = store.initialize_robot_runtime_state(
                account, updated_at_ms=record.approved_at_ms)
            runtime = store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                expected_version=runtime.version, updated_at_ms=record.approved_at_ms)
            seeded, created = store.create_robot_candidate(
                candidate_id=record.candidate_id, trading_account_id=account,
                symbol=record.symbol, status="APPROVED",
                signal_snapshot=record.signal_snapshot,
                approved_at_ms=record.approved_at_ms,
                updated_at_ms=record.approved_at_ms)
            if not created or seeded.snapshot_sha256 != record.snapshot_sha256:
                raise RuntimeError("SIMULATION source identity diverged")
            seeded = store.save_robot_candidate_state(
                seeded.candidate_id, status="APPROVED", robot_state=record.robot_state,
                expected_revision=seeded.state_revision, updated_at_ms=record.approved_at_ms)
            # Explicit research-only account at day origin, not reconstructed PAPER.
            # Use canonical ledger initialization; the production risk path must
            # not treat absent or foreign account facts as unlimited headroom.
            _, day_start = msk_day_start_ms(decision_ms)
            store.initialize_paper_account(account, Decimal("1000"),
                                           updated_at_ms=max(0, day_start - 1))
            proof = ArchiveWedgeSourceProof(
                account, record, seeded.candidate_id, seeded.state_revision, seeded.snapshot_sha256,
                trade_sha256, book_sha256, seeded.symbol.value, seeded.robot_state["direction"],
                window[0], window[1], decision_ms, archive_book, crossing, transition, print_count,
                reverse_timestamp_ties_precheck)
            key = PositionKey(account, Category.LINEAR, seeded.symbol, 0)
            def inventory():
                return {
                    "active_limits": len(store.load_active_paper_limits(account, seeded.symbol)),
                    "executions": len(store.load_executions()),
                    "open_trades": len(store.load_open_robot_trades(account)),
                    "position_present": store.get_position_projection(key) is not None,
                    "protection_present": store.get_protection_projection(key) is not None,
                    "protection_obligations": len(
                        store.load_unresolved_paper_protection_obligations(account)),
                    "reentry_attempt_present": store.get_robot_reentry_attempt_index(
                        account, seeded.candidate_id) is not None,
                    "candidate_unchanged": store.get_robot_candidate(seeded.candidate_id) == seeded,
                    "paper_runtime_present": store.get_robot_runtime_state(paper) is not None,
                    "paper_candidates": len(store.load_robot_candidates(paper)),
                }
            rejection = []
            before = inventory()
            source_reads = []
            def get_receipt(_record):
                source_reads.append("receipt")
                return None  # the production join rejected the archive
            def get_book(symbol):
                source_reads.append("book")
                if symbol != seeded.symbol.value:
                    raise ValueError("cross-symbol historical request")
                return book
            with store.robot_admission_transaction():
                result = read_wedge_impulse_reservation(
                    store, candidate_id=seeded.candidate_id,
                    expected_revision=seeded.state_revision,
                    expected_ready_version=runtime.version,
                    get_pinned_receipt=get_receipt, get_book=get_book,
                    coverage_ready=lambda _symbol: False,
                    tick_size=tick_size, clock_ms=lambda: decision_ms,
                    rejection=rejection)
                if result is not None or not rejection:
                    raise RuntimeError("historical probe unexpectedly passed native Admission")
            simulation_audit = _check_simulation_reservation(store, seeded, runtime, proof)
            after = inventory()
            if before != after:
                raise RuntimeError("refused Admission mutated isolated ledger")
            # Independent production quote gate: the historical proof itself
            # is not an acceptable live receipt. No intent write.
            try:
                freeze_wedge_impulse_intent(
                    seeded, proof, book, ready_version=runtime.version,
                    tick_size=tick_size, now_ms=decision_ms)
            except RobotEntryLimitError as error:
                quote_refusal = str(error)
            else:
                raise RuntimeError("archive unexpectedly froze a native impulse intent")
            return {
                "scope": "ISOLATED_NATIVE_ADMISSION_REFUSAL_PROBE",
                "decision_ms": decision_ms,
                "account_kind": "SIMULATION",
                "simulation_ready": runtime.mode == "ROBOT_RUNNING" and runtime.recovery_status == "READY",
                "simulation_candidate_revision": seeded.state_revision,
                "simulation_candidate_and_runtime_seeded": True,
                "historical_runtime_proven": False,
                "historical_lineage_proven": False,
                "native_admission_rejection": rejection[0],
                "native_source_reads": source_reads,
                "native_quote_refusal": quote_refusal,
                "archive_book_health_for_live_gate": book.health.value,
                "archive_book_available_ms": book.received_at_ms,
                "simulation_tick_size_assumption": str(tick_size),
                "simulation_initial_deposit_assumption": "1000",
                "simulation_reservation_check": simulation_audit,
                "inventory_before": before,
                "inventory_after": after,
                "admission_authorized": False,
                "execution_effect": "NONE",
            }
