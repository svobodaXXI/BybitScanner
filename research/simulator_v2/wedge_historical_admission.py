"""Fail-closed historical Wedge -> native Admission diagnostic.

The disposable SIMULATION ledger cannot be substituted for PAPER authority.
No live source receipt, runtime coverage, execution port or risk reservation
is synthesized. This establishes the actual native rejection boundary.
"""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from robot_entry_limit import RobotEntryLimitError, freeze_wedge_impulse_intent
from terminal.application.robot_admission import read_wedge_impulse_reservation
from terminal.domain.models import Category, PositionKey, Price, Quantity, TradingAccountId
from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
from terminal.persistence.sqlite_store import SQLiteStore


def probe_historical_wedge_admission(record, archive_book, *, decision_ms, tick_size):
    """Call the unchanged production gate in a private SIMULATION transaction.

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
            after = inventory()
            if before != after:
                raise RuntimeError("refused Admission mutated isolated ledger")
            # Independent production quote gate: prove that even beyond account
            # routing the missing native receipt is not accepted. No intent write.
            try:
                freeze_wedge_impulse_intent(
                    seeded, None, book, ready_version=runtime.version,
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
                "inventory_before": before,
                "inventory_after": after,
                "admission_authorized": False,
                "execution_effect": "NONE",
            }
