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


def _probe_observed_wedge_admission(
    observed_source, source, archive_book, *, decision_ms, tick_size,
    window, crossing, transition, print_count, trade_sha256, book_sha256,
    reverse_timestamp_ties_precheck, execution_terms=None, future_groups=None,
):
    """Only invoked after pinned archive sweep and native boundary predicate.

    No native source receipt or intent is issued. A new private ledger imports
    the observed *state*, not the historical revision counter. Both identities
    are retained separately. The whole admission diagnostic rolls back.
    """
    import re
    from robot_state_machine import wedge_flow_bounds
    from terminal.application.robot_admission import read_simulation_wedge_reservation_preconditions
    from terminal.application.robot_reentry_adapter import automatic_reentry_proposal
    from terminal.application.robot_portfolio import _entry_capital_from_facts
    from terminal.application.paper_daily_equity import msk_day_start_ms
    from terminal.market_data.passive_box_replay import (
        RECENT_BOX_WINDOW_MS, RECENT_BOX_MAX_AGE_MS,
    )
    from research.simulator_v2.wedge_historical_market import _record
    from research.simulator_v2.wedge_simulation_portfolio import read_simulation_first_wedge_risk

    if _record(observed_source) != source:
        raise ValueError("observed candidate changed before simulation")
    start, end = window
    direction = source.robot_state["direction"]
    long = direction == "LONG"
    at_end = wedge_flow_bounds(source, end)
    current = wedge_flow_bounds(source, decision_ms)
    c, b = crossing, archive_book
    valid = (
        isinstance(tick_size, Decimal) and tick_size.is_finite() and tick_size > 0
        and all(re.fullmatch(r"[0-9a-f]{64}", digest) is not None
                for digest in (trade_sha256, book_sha256))
        and source.symbol.value == b.symbol
        and direction in ("LONG", "SHORT")
        and end - start == RECENT_BOX_WINDOW_MS
        and source.updated_at_ms < start < end <= decision_ms <= end + RECENT_BOX_MAX_AGE_MS
        and c is not None and transition is not None
        and start <= c.inside_print_at_ms < c.outside_print_at_ms
            <= c.last_outside_print_at_ms < c.book_event_at_ms < end
        and c.book_event_at_ms <= c.book_available_at_ms <= b.available_at_ms < decision_ms
        and c.last_outside_print_at_ms <= b.engine_at_ms <= b.available_at_ms
        and decision_ms - b.available_at_ms <= 1000
        and 1 <= c.directional_outside_prints <= print_count
        and c.wave_accelerating is True and transition.known_at_ms == decision_ms
        and (transition.buy_wave_accelerating if long else transition.sell_wave_accelerating) is True
        and reverse_timestamp_ties_precheck is True
        and at_end is not None and current is not None
        and c.boundary_at_end == at_end[1 if long else 0]
        and 0 < c.best_bid < c.best_ask and 0 < b.best_bid[0] < b.best_ask[0]
        and (c.best_bid > at_end[1] and b.best_bid[0] > current[1] if long else
             c.best_ask < at_end[0] and b.best_ask[0] < current[0])
    )
    audit = {
        "scope": "OBSERVED_ARCHIVE_NATIVE_PRECONDITIONS_ROLLBACK_ONLY",
        "source_revision": source.state_revision,
        "source_state_available_ms": source.updated_at_ms,
        "source_snapshot_sha256": source.snapshot_sha256,
        "trade_sha256": trade_sha256, "book_sha256": book_sha256,
        "decision_ms": decision_ms, "archive_source_valid": bool(valid),
        "host_receipts_proven": False, "admission_authorized": False,
        "execution_effect": "NONE",
    }
    if not valid:
        return {**audit, "blocker": "SIMULATION_ARCHIVE_SOURCE_INVALID"}
    account = TradingAccountId("simulation:" + uuid4().hex)
    paper = TradingAccountId("paper")

    class RollbackProbe(Exception):
        pass

    with TemporaryDirectory(prefix="wedge-observed-admission-") as root:
        with closing(SQLiteStore.open(Path(root) / "simulation.sqlite3")) as store:
            known = source.updated_at_ms
            runtime = store.initialize_robot_runtime_state(account, updated_at_ms=known)
            runtime = store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                expected_version=runtime.version, updated_at_ms=known)
            seeded, created = store.create_robot_candidate(
                candidate_id=source.candidate_id, trading_account_id=account,
                symbol=source.symbol, status="APPROVED", signal_snapshot=source.signal_snapshot,
                approved_at_ms=source.approved_at_ms, updated_at_ms=known)
            if not created or seeded.snapshot_sha256 != source.snapshot_sha256:
                raise RuntimeError("SIMULATION source identity diverged")
            seeded = store.save_robot_candidate_state(
                seeded.candidate_id, status="APPROVED", robot_state=source.robot_state,
                expected_revision=seeded.state_revision, updated_at_ms=known)
            _, day_start = msk_day_start_ms(known)
            if day_start <= 0:
                return {**audit, "blocker": "SIMULATION_INITIAL_ACCOUNT_TIME_UNPROVEN"}
            store.initialize_paper_account(account, Decimal("1000"), updated_at_ms=day_start - 1)
            key = PositionKey(account, Category.LINEAR, seeded.symbol, 0)
            audit.update(simulation_candidate_revision=seeded.state_revision,
                         simulation_deposit_assumption="1000",
                         simulation_tick_size_assumption=str(tick_size))
            try:
                with store.robot_admission_transaction():
                    proposal = automatic_reentry_proposal(
                        store, account, candidate_id=seeded.candidate_id, symbol=seeded.symbol,
                        snapshot=seeded.signal_snapshot, now_ms=source.approved_at_ms)
                    if (proposal is None or proposal.previous_stop_exec_id is not None
                            or proposal.reserved_risk_usdt != Decimal(observed_source["reserved_risk"])):
                        audit["blocker"] = "SIMULATION_INITIAL_CAMPAIGN_UNPROVEN"
                        raise RollbackProbe
                    store.create_robot_reentry_campaign(
                        account=account, campaign_id=proposal.campaign_id,
                        first_candidate_id=seeded.candidate_id,
                        frozen_thesis_sha256=proposal.frozen_thesis_sha256,
                        direction=proposal.direction,
                        original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                        reserved_risk_usdt=proposal.reserved_risk_usdt,
                        reserved_at_ms=known)
                    rejections = []
                    risk = read_simulation_wedge_reservation_preconditions(
                        store, account=account, candidate_id=seeded.candidate_id,
                        expected_revision=seeded.state_revision, expected_ready_version=runtime.version,
                        rejection=rejections)
                    if risk is None:
                        audit["blocker"] = rejections[0]
                        raise RollbackProbe
                    audit["campaign_risk_usdt"] = str(risk)
                    limit, facts = read_simulation_first_wedge_risk(
                        store, account, observed_source=observed_source, now_ms=decision_ms)
                    audit.update(portfolio_available=facts.get("available"),
                                 portfolio_error=facts.get("data_error"),
                                 account_risk_limit_usdt=None if limit is None else str(limit.limit_usdt))
                    if limit is None or limit.decision != "OK" or limit.limit_usdt is None:
                        audit["blocker"] = "COMMIT_ACCOUNT_RISK"
                        raise RollbackProbe
                    capital = _entry_capital_from_facts(seeded, facts)
                    audit["entry_capital_proven"] = capital
                    if not capital:
                        audit["blocker"] = "COMMIT_RESERVATION_ENTRY_CAPITAL"
                        raise RollbackProbe
                    maximum = min(risk, limit.limit_usdt)
                    audit["maximum_loss_usdt"] = str(maximum)
                    # Reuse the native price/protection economics, without
                    # presenting the historical book as a live READY receipt.
                    from robot_entry_limit import _boundary_impulse_protection
                    from robot_protection import RobotProtectionError
                    from retest_account_risk import position_worst_case_loss_usdt
                    from terminal.application.normalization import normalize_limit_price
                    from terminal.application.robot_reentry_adapter import REENTRY_ADVERSE_SLIPPAGE_FRACTION
                    from terminal.domain.models import OrderSide
                    price = b.best_ask[0] if long else b.best_bid[0]
                    side = OrderSide.BUY if long else OrderSide.SELL
                    try:
                        if normalize_limit_price(price, tick_size, side) != price:
                            raise RobotEntryLimitError("archive quote off instrument tick")
                        protection, net_rr, min_rr = _boundary_impulse_protection(
                            seeded, direction, price, tick_size, wedge=True)
                        loss = position_worst_case_loss_usdt(
                            direction=direction, quantity=Decimal(1), entry_price=price,
                            stop_price=protection.stop_price, fee_rate=Decimal("0.0006"))
                        if net_rr < min_rr or loss is None or loss <= 0:
                            raise RobotEntryLimitError("archive quote native RR or loss refused")
                    except (RobotEntryLimitError, RobotProtectionError, ValueError, ArithmeticError):
                        audit["blocker"] = "SIMULATION_QUOTE_ECONOMICS_REFUSED"
                        raise RollbackProbe
                    audit["quote_preview"] = {
                        "price": str(price), "stop": str(protection.stop_price),
                        "take": str(protection.take_price), "net_rr": str(net_rr),
                        "min_net_rr": str(min_rr), "loss_per_base": str(loss),
                        "max_quantity_before_instrument_normalization": str(
                            maximum / (loss + price * REENTRY_ADVERSE_SLIPPAGE_FRACTION)),
                    }
                    # No assumed instrument metadata is derived from price
                    # prints. Only an explicit SIMULATION terms object opts
                    # into the private virtual exchange; PAPER remains off.
                    if execution_terms is None:
                        audit["blocker"] = "SIMULATION_EXPLICIT_INSTRUMENT_AND_WV_REQUIRED"
                        raise RollbackProbe
                    from research.simulator_v2.wedge_virtual_entry import execute_first_wedge_virtual_fill
                    virtual_result = execute_first_wedge_virtual_fill(
                        store, seeded, terms=execution_terms, account=account,
                        runtime_version=runtime.version, source_revision=source.state_revision,
                        source_state_ms=known, archive_book=b, decision_ms=decision_ms,
                        expires_ms=end + RECENT_BOX_MAX_AGE_MS, tick_size=tick_size,
                        maximum=maximum, loss_per_base=loss, price=price,
                        protection=protection, min_rr=min_rr, future_groups=future_groups)
                    audit["virtual_execution"] = virtual_result
                    audit["blocker"] = virtual_result["blocker"]
                    if virtual_result["entry_protected"]:
                        audit["execution_effect"] = "PROTECTED_VIRTUAL_ENTRY"
                    raise RollbackProbe
            except RollbackProbe:
                pass
            audit["inventory_after"] = {
                "reentry_attempt_present": store.get_robot_reentry_attempt_index(account, seeded.candidate_id) is not None,
                "active_limits": len(store.load_active_paper_limits(account, seeded.symbol)),
                "executions": len(store.load_executions()),
                "open_trades": len(store.load_open_robot_trades(account)),
                "position_present": store.get_position_projection(key) is not None,
                "protection_present": store.get_protection_projection(key) is not None,
                "protection_obligations": len(store.load_unresolved_paper_protection_obligations(account)),
                "paper_candidates": len(store.load_robot_candidates(paper)),
                "candidate_unchanged": store.get_robot_candidate(seeded.candidate_id) == seeded,
            }
            if any(value for name, value in audit["inventory_after"].items()
                   if name != "candidate_unchanged") or not audit["inventory_after"]["candidate_unchanged"]:
                raise RuntimeError("observed diagnostic left an execution side effect")
            return audit
