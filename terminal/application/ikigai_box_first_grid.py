"""Build deterministic first-grid PAPER order specs from a frozen Box plan.

Pure application adapter only: no admission, persistence, execution or runtime calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib

from terminal.domain.models import OrderId, OrderSide
from terminal.persistence.sqlite_store import BoxOwnedPaperLimitSpec, RobotCandidateRecord


def _decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a frozen decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is invalid") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return result


def build_box_first_grid_specs(
    candidate: RobotCandidateRecord, *, created_at_ms: int,
) -> tuple[BoxOwnedPaperLimitSpec, ...]:
    """Translate one immutable BOX_PLAN_ONLY snapshot into four stable ENTRY specs."""
    if candidate.status != "BOX_PLAN_ONLY":
        raise ValueError("BOX_PLAN_ONLY candidate is required")
    if type(created_at_ms) is not int or created_at_ms < 0:
        raise ValueError("created_at_ms must be a non-negative integer")

    snapshot = candidate.signal_snapshot
    if (snapshot.get("pattern") != "IKIGAI_BOX"
            or snapshot.get("environment") != "PAPER"
            or snapshot.get("execution_authorized") is not False
            or snapshot.get("attempt") != 1):
        raise ValueError("non-executable PAPER Box first attempt is required")

    identity = snapshot.get("identity")
    plan = snapshot.get("plan")
    if not isinstance(identity, dict) or not isinstance(plan, dict):
        raise ValueError("Box identity and plan are required")
    symbol = identity.get("symbol")
    direction = identity.get("direction")
    if not isinstance(symbol, str) or not symbol or symbol != candidate.symbol.value:
        raise ValueError("Box symbol conflicts with candidate")
    if direction not in {"LONG", "SHORT"} or plan.get("direction") != direction:
        raise ValueError("Box direction conflicts with frozen plan")
    if plan.get("execution_authorized") is not False or plan.get("environment") != "PAPER":
        raise ValueError("frozen plan must remain non-executable PAPER")

    prices = plan.get("limit_prices")
    quantities = plan.get("limit_quantities")
    if not isinstance(prices, list) or not isinstance(quantities, list) or len(prices) != 4 or len(quantities) != 4:
        raise ValueError("Box first grid requires four frozen prices and quantities")

    side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
    specs = []
    for slot, (price_value, quantity_value) in enumerate(zip(prices, quantities), start=1):
        price = _decimal(price_value, "LIMIT price")
        quantity = _decimal(quantity_value, "LIMIT quantity")
        digest = hashlib.sha256(
            f"box-first-grid\0{candidate.candidate_id}\0{slot}".encode("utf-8")
        ).hexdigest()
        fingerprint = hashlib.sha256(
            f"{candidate.snapshot_sha256}\0{slot}\0{side.value}\0{price}\0{quantity}".encode("utf-8")
        ).hexdigest()
        specs.append(BoxOwnedPaperLimitSpec(
            slot=slot,
            client_action_id=f"box-entry-{digest}",
            request_fingerprint=fingerprint,
            order_id=OrderId(f"paper-box-entry-{digest}"),
            order_link_id=f"box-entry-{digest}",
            side=side,
            price=price,
            quantity=quantity,
            created_at_ms=created_at_ms,
        ))
    return tuple(specs)


# A different durable mode from BOX_CATCHUP. This is a proposed order intent,
# not the activation gate or the canonical owner's admission transaction.
BOX_IMPULSE_LIMIT_MODE = "BOX_IMPULSE_LIMIT_V1"


@dataclass(frozen=True, slots=True)
class BoxImpulseLimitIntent:
    source_candidate_id: str
    source_snapshot_sha256: str
    candidate_id: str
    state_revision: int
    snapshot_sha256: str
    generation: int
    flow_end_ms: int
    print_facts_sha256: str
    book_received_at_ms: int
    expires_at_ms: int
    order: BoxOwnedPaperLimitSpec
    stop_price: Decimal
    take_price: Decimal
    reserved_loss: Decimal
    net_rr: Decimal
    maximum_allowed_loss: Decimal


def _box_impulse_stop_not_crossed(direction: str, book, stop: Decimal) -> bool:
    """Same executable exit-side STOP boundary at intent and owned LIMIT match."""
    if not stop.is_finite() or stop <= 0:
        return False
    if direction == "LONG":
        quote = book.bids[0].price.value
        return quote.is_finite() and quote > stop
    if direction == "SHORT":
        quote = book.asks[0].price.value
        return quote.is_finite() and 0 < quote < stop
    return False


def _box_reject(rejection: list[str] | None, reason: str) -> None:
    # Record only the first failed existing gate, without logging or I/O on owner.
    if rejection is not None and not rejection:
        rejection.append(reason)
    return None


def build_box_impulse_limit_intent(
    record: RobotCandidateRecord, source: RobotCandidateRecord,
    receipt, book, *, quantity: Decimal, qty_step: Decimal,
    maximum_allowed_loss_usdt: Decimal, now_ms: int, max_book_age_ms: int,
    rejection: list[str] | None = None,
) -> BoxImpulseLimitIntent | None:
    from terminal.application.robot_admission import PAPER_ACCOUNT_ID

    return _build_box_impulse_limit_intent_for_account(
        record, source, receipt, book,
        account=PAPER_ACCOUNT_ID,
        quantity=quantity, qty_step=qty_step,
        maximum_allowed_loss_usdt=maximum_allowed_loss_usdt,
        now_ms=now_ms, max_book_age_ms=max_book_age_ms,
        rejection=rejection,
    )


def _build_box_impulse_limit_intent_for_account(
    record: RobotCandidateRecord, source: RobotCandidateRecord,
    receipt, book, *, account, quantity: Decimal, qty_step: Decimal,
    maximum_allowed_loss_usdt: Decimal, now_ms: int, max_book_age_ms: int,
    rejection: list[str] | None = None,
) -> BoxImpulseLimitIntent | None:
    """One price-bounded LIMIT under the owner-approved vNext first-attempt terms.

    No persistence or execution. The caller must attest the exact fresh observer
    receipt, executable book, instrument bounds, portfolio reservation, READY
    epoch, FLAT/no ownership, coverage and current Admission atomically before
    creation. These supplied facts cannot themselves grant trading authority.
    Old four-slot order ids and old grid/recovery semantics remain unchanged.
    """
    import robot_protection
    from retest_account_risk import position_worst_case_loss_usdt
    from terminal.market_data.models import BookHealth, NormalizedOrderBook
    from terminal.market_data.passive_box_replay import (
        BoxRecentPrintJoin, RECENT_BOX_MAX_AGE_MS, RECENT_BOX_WINDOW_MS,
    )

    try:
        if (type(now_ms) is not int or type(max_book_age_ms) is not int
                or now_ms <= 0 or max_book_age_ms <= 0
                or any(not isinstance(v, Decimal) or not v.is_finite() or v <= 0
                       for v in (quantity, qty_step, maximum_allowed_loss_usdt))
                or quantity % qty_step
                or source.trading_account_id != account
                or record.trading_account_id != source.trading_account_id
                or record.symbol != source.symbol or record.status != "APPROVED"
                or source.status != "BOX_PLAN_ONLY"
                or not source.candidate_id.startswith("box-plan-")
                or record.candidate_id != "box-robot-" + source.candidate_id.removeprefix("box-plan-")
                or record.signal_snapshot != {**source.signal_snapshot,
                    "source_box_candidate_id": source.candidate_id}
                or record.robot_state["phase"] != "BOX_ENTRY_READY"
                or record.robot_state["source_box_candidate_id"] != source.candidate_id
                or record.robot_state.get("mirror_parent_candidate_id") is not None
                or record.robot_state.get("execution") not in (None, {})
                or type(record.state_revision) is not int or record.state_revision < 1
                or type(record.updated_at_ms) is not int
                or type(record.approved_at_ms) is not int
                or not 0 <= record.approved_at_ms <= record.updated_at_ms <= now_ms):
            return _box_reject(rejection, "INTENT_INPUT_OR_IDENTITY")
        # The original grid planner remains the sole source of frozen bounds,
        # direction, quantities and tick-normalized TAKE/STOP inputs.
        slots = build_box_first_grid_specs(source, created_at_ms=now_ms)
        direction = source.signal_snapshot["plan"]["direction"]
        if (record.robot_state["direction"] != direction
                or any(s.quantity != slots[0].quantity for s in slots)
                or quantity > slots[0].quantity):
            return _box_reject(rejection, "INTENT_PLAN_QUANTITY")
        if not isinstance(receipt, BoxRecentPrintJoin):
            return _box_reject(rejection, "INTENT_RECEIPT_MISSING")
        bound, flow = receipt.absorption, receipt.print_transition
        metric = bound.observation
        if (
            bound.candidate_id != record.candidate_id
            or bound.state_revision != record.state_revision
            or bound.snapshot_sha256 != record.snapshot_sha256
            or bound.symbol != record.symbol.value
            or metric.symbol != bound.symbol
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_IDENTITY")
        if (
            type(bound.generation) is not int
            or bound.generation < 0
            or metric.generation != bound.generation
            or metric.direction != direction
        ):
            return _box_reject(
                rejection, "INTENT_RECEIPT_PROOF_GENERATION_DIRECTION",
            )
        if (
            receipt.source_complete is not False
            or receipt.trading_authorized is not False
            or metric.source_complete is not False
            or metric.trading_authorized is not False
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_AUTHORITY")
        if (
            receipt.end_ms - receipt.start_ms != RECENT_BOX_WINDOW_MS
            or not record.updated_at_ms < receipt.start_ms < receipt.end_ms
            <= bound.available_at_ms <= now_ms
            <= receipt.end_ms + RECENT_BOX_MAX_AGE_MS
            or flow.known_at_ms != bound.available_at_ms
            or metric.decision_ms != bound.available_at_ms
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_CLOCK")
        if (
            len(metric.windows) != 2
            or metric.windows[0].start_ms != receipt.start_ms
            or metric.windows[0].end_ms != metric.windows[1].start_ms
            or metric.windows[-1].end_ms != receipt.end_ms
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_WINDOWS")
        if (
            type(receipt.matched_prints) is not int
            or receipt.matched_prints <= 0
            or not isinstance(receipt.print_facts_sha256, str)
            or len(receipt.print_facts_sha256) != 64
            or any(
                ch not in "0123456789abcdef"
                for ch in receipt.print_facts_sha256
            )
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_PRINTS")
        if metric.adverse_quote_break is not False:
            return _box_reject(
                rejection, "INTENT_RECEIPT_PROOF_ADVERSE_QUOTE_BREAK",
            )
        if metric.minimum_depth_notional <= 0:
            return _box_reject(
                rejection, "INTENT_RECEIPT_PROOF_MINIMUM_DEPTH",
            )
        if not metric.repeated_recovery_observed:
            return _box_reject(
                rejection, "INTENT_RECEIPT_PROOF_REPEATED_RECOVERY",
            )
        if not (
            flow.buy_wave_accelerating
            if direction == "LONG"
            else flow.sell_wave_accelerating
        ):
            return _box_reject(rejection, "INTENT_RECEIPT_PROOF_ACCELERATION")
        if (not isinstance(book, NormalizedOrderBook)
                or book.symbol != source.symbol or book.health is not BookHealth.READY
                or type(book.received_at_ms) is not int
                or not 0 <= now_ms - book.received_at_ms <= max_book_age_ms
                or not book.bids or not book.asks
                or book.bids[0].price.value >= book.asks[0].price.value):
            return _box_reject(rejection, "INTENT_BOOK_UNREADY")
        if any(stamp is not None and (type(stamp) is not int
                or not 0 <= stamp <= now_ms) for stamp in (
                    book.source_event_at_ms, book.source_matching_engine_cts_ms)):
            return _box_reject(rejection, "INTENT_BOOK_CLOCK")
        side = slots[0].side
        price = (book.asks[0].price.value if direction == "LONG"
                 else book.bids[0].price.value)
        inputs = source.signal_snapshot["inputs"]
        tick = _decimal(inputs["tick_size"], "frozen tick")
        if (not isinstance(price, Decimal) or not price.is_finite()
                or price <= 0 or price % tick):
            return _box_reject(rejection, "INTENT_PRICE_TICK")
        p1, p4 = slots[0].price, slots[3].price
        if not (p4 < price <= p1 if direction == "LONG" else p1 <= price < p4):
            return _box_reject(rejection, "INTENT_PRICE_OUTSIDE_GRID")
        stop = robot_protection.box_stop_for_actual_entry(
            source.signal_snapshot, average_entry=price,
        )
        if not _box_impulse_stop_not_crossed(direction, book, stop):
            return _box_reject(rejection, "INTENT_STOP_CROSSED")
        rr = robot_protection.box_actual_fill_net_rr(
            source.signal_snapshot, average_entry=price, stop=stop,
        )
        take = _decimal(source.signal_snapshot["plan"]["take_price"], "frozen TAKE")
        # Conservatively use the greater frozen fee on both entry and STOP.
        # No invented slippage allowance or unlimited account-risk budget.
        fee_rates = tuple(Decimal(inputs[k]) for k in ("entry_fee_rate", "stop_fee_rate"))
        if any(not fee.is_finite() or not 0 <= fee < 1 for fee in fee_rates):
            return _box_reject(rejection, "INTENT_FEE_INVALID")
        loss = position_worst_case_loss_usdt(
            direction=direction, quantity=quantity, entry_price=price,
            stop_price=stop, fee_rate=max(fee_rates),
        )
        if rr < 2 or loss is None or loss <= 0 or loss > maximum_allowed_loss_usdt:
            return _box_reject(rejection, "INTENT_RR_OR_RISK")
        # One stable identity for the first attempt, not one identity per poll.
        identity = hashlib.sha256(
            f"{BOX_IMPULSE_LIMIT_MODE}\0{source.candidate_id}\0{record.candidate_id}".encode()
        ).hexdigest()
        action_id = f"box-impulse-entry-{identity}"
        fingerprint = hashlib.sha256(
            f"{record.snapshot_sha256}\0{record.state_revision}\0{side.value}\0"
            f"{price}\0{quantity}\0{stop}\0{take}\0{receipt.print_facts_sha256}".encode()
        ).hexdigest()
        order = BoxOwnedPaperLimitSpec(
            slot=1, client_action_id=action_id, request_fingerprint=fingerprint,
            order_id=OrderId(f"paper-{action_id}"), order_link_id=action_id,
            side=side, price=price, quantity=quantity, created_at_ms=now_ms,
        )
        return BoxImpulseLimitIntent(
            source.candidate_id, source.snapshot_sha256, record.candidate_id,
            record.state_revision, record.snapshot_sha256, bound.generation,
            receipt.end_ms, receipt.print_facts_sha256, book.received_at_ms,
            min(receipt.end_ms + RECENT_BOX_MAX_AGE_MS,
                book.received_at_ms + max_book_age_ms),
            order, stop, take, loss, rr, maximum_allowed_loss_usdt,
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError,
            robot_protection.RobotProtectionError):
        return _box_reject(rejection, "INTENT_INVALID_FACTS")


def _box_impulse_account_limit(
    store, account, *, now_ms, daily_marks, portfolio_out: list[dict] | None = None,
):
    limit, portfolio = _box_impulse_account_limit_and_portfolio(
        store, account, now_ms=now_ms, daily_marks=daily_marks)
    if portfolio_out is not None:
        portfolio_out.append(portfolio)
    return limit


def _box_impulse_account_risk_inputs(store, account):
    """Shared PAPER/SIMULATION fact collection for the Box impulse account risk.

    One canonical portfolio collector and the same fail-closed active-LIMIT
    ownership check back both owners; no parallel risk inputs. Returns
    ``(portfolio, read_snapshot, candidates, active)``. ``portfolio`` is None
    when the facts are not ready or an unknown working LIMIT cannot be
    bounded; ``read_snapshot`` is None only when the prepared owner snapshot
    is stale, so callers keep the original ``(None, {})`` refusal shape.
    """
    from terminal.application.robot_portfolio import collect_portfolio_facts, paper_open_exposure_ready

    # Admission already owns BEGIN IMMEDIATE. Reuse the exact native-monitor
    # closure under that same transaction instead of rebuilding every inert
    # historical candidate on the serialized PAPER owner. The complete
    # APPROVED cohort is both the closure seed and the collector's verified
    # snapshot; OPEN/stateful/lineage/order/trade participants remain loaded
    # by the canonical fail-closed closure.
    prepared = getattr(store, "_prepared_native_portfolio", None)
    if prepared is not None:
        snapshot, changes = prepared
        if not snapshot.current(store, changes):
            return None, None, None, None
        approved, candidates = snapshot.approved, snapshot.candidates
    else:
        approved = store.load_robot_candidates_by_status(account, ("APPROVED",))
        candidates = store.load_native_monitor_portfolio_candidates(
            account, approved_candidates=approved, plan_only_status="BOX_PLAN_ONLY")
    read_snapshot = []
    portfolio = collect_portfolio_facts(
        store, account, auto_decisions=(),
        robot_candidates=candidates,
        _verified_robot_candidates=approved,
        _read_snapshot_out=read_snapshot)
    if not paper_open_exposure_ready(portfolio):
        return None, portfolio, None, None
    active = store.load_active_paper_limits_for_account(account)
    candidates = approved
    if active:
        candidates += store.load_robot_candidates_by_status(account, ("OPEN",))
        owners = set()
        for candidate in candidates:
            if candidate.signal_snapshot.get("pattern") != "IKIGAI_BOX":
                continue
            source_id = candidate.signal_snapshot.get("source_box_candidate_id")
            if not isinstance(source_id, str):
                continue
            owners.update(o.order_id.value for o in store.load_box_order_ownership(source_id))
        from terminal.application.triangle_impulse_entry import native_pending_entry_loss
        for order in active:
            if order.order_id.value in owners:
                continue
            matches = [candidate for candidate in candidates if candidate.symbol == order.symbol]
            if len(matches) != 1 or native_pending_entry_loss(store, matches[0], order) is None:
                return None, portfolio, None, None
    return portfolio, read_snapshot, candidates, active


def _box_impulse_account_limit_and_portfolio(store, account, *, now_ms, daily_marks):
    """Reuse the existing account headroom and portfolio collectors.

    Pending Box and exactly owned standalone boundary LIMITs are bounded.
    Unknown working LIMITs cannot be silently omitted from commitments.
    Existing candidate reservations establish identity, not executed exposure.
    Retain the loss commitment checks; actual exposure is fenced on fill.
    """
    from mirror_retest_sidecar import read_account_facts
    from retest_account_risk import DECISION_OK, account_risk_limit

    portfolio, read_snapshot, candidates, active = _box_impulse_account_risk_inputs(store, account)
    if read_snapshot is None:
        return None, portfolio if portfolio is not None else {}
    facts = read_account_facts(
        store, account, now_ms=now_ms, daily_marks=daily_marks,
        _portfolio_snapshot=read_snapshot[0], _risk_candidates=candidates,
        _active_limits=active)
    risk = account_risk_limit(daily_gate=facts.daily_gate,
                              committed_worst_case_usdt=facts.committed_worst_case_usdt)
    return (risk.limit_usdt if risk.decision == DECISION_OK else None), portfolio


def simulation_box_impulse_account_limit_and_portfolio(store, account, *, now_ms, daily_gate):
    """Canonical SIMULATION composition of the same account risk calculation.

    The identical ``read_account_facts`` obligations and
    ``retest_account_risk.account_risk_limit`` decision as the PAPER owner;
    only the daily-loss gate facts are the caller's own isolated real account
    facts (the SIMULATION sandbox builds them from its virtual ledger).
    Unavailable gate facts refuse through the same ``account_risk_limit``;
    nothing is fabricated.

    The PAPER-only ``robot_portfolio`` collector is intentionally untouched:
    it hard-requires the PAPER account row. The sandbox's risk-reader
    isolation guard (no committed fills, no working LIMITs/protection) and
    the commit's existing ``COMMIT_NONFLAT`` / ``COMMIT_EXISTING_LIMIT_OR_PROTECTION``
    checks prove the equivalent flat state of the isolated ledger, and
    ``read_account_facts`` stays fail-closed for any unproven obligation.
    """
    from mirror_retest_sidecar import read_account_facts
    from retest_account_risk import DECISION_OK, account_risk_limit

    candidates = store.load_robot_candidates_by_status(account, ("APPROVED", "OPEN"))
    facts = read_account_facts(
        store, account, now_ms=now_ms, daily_marks=None,
        _risk_candidates=candidates)
    risk = account_risk_limit(daily_gate=daily_gate,
                              committed_worst_case_usdt=facts.committed_worst_case_usdt)
    return (risk.limit_usdt if risk.decision == DECISION_OK else None), None


def commit_box_impulse_entry(
    store, *, candidate_id: str, expected_revision: int, expected_ready_version: int,
    get_receipt, get_book, instrument, coverage_ready, daily_marks, clock_ms,
    max_book_age_ms: int, rejection: list[str] | None = None,
) -> RobotCandidateRecord | None:
    """Atomic owner-side standalone Box entry, including already admitted STOP retries.

    Caller must select the approved standalone mode and arm protection first.
    Callbacks read only already-available in-process facts; no network IO.
    No legacy grid fallback, no dispatch/retry on an existing intent.
    """
    from terminal.application.robot_admission import PAPER_ACCOUNT_ID

    return _commit_box_impulse_entry_for_account(
        store, account=PAPER_ACCOUNT_ID,
        candidate_id=candidate_id,
        expected_revision=expected_revision,
        expected_ready_version=expected_ready_version,
        get_receipt=get_receipt, get_book=get_book,
        instrument=instrument, coverage_ready=coverage_ready,
        daily_marks=daily_marks, clock_ms=clock_ms,
        max_book_age_ms=max_book_age_ms, rejection=rejection,
    )


def commit_simulation_box_impulse_entry(
    store, *, account, candidate_id, expected_revision,
    expected_ready_version, get_receipt, get_book, instrument,
    coverage_ready, clock_ms, max_book_age_ms, risk_reader,
    rejection=None,
):
    from terminal.application.robot_admission import PAPER_ACCOUNT_ID

    if (account == PAPER_ACCOUNT_ID
            or not account.value.startswith("simulation:")
            or not account.value.removeprefix("simulation:")
            or getattr(store, "_allow_simulation_box_accounts", False) is not True
            or not store._box_account_allowed(account)
            or not callable(risk_reader)):
        raise ValueError("isolated SIMULATION account required")

    return _commit_box_impulse_entry_for_account(
        store, account=account, candidate_id=candidate_id,
        expected_revision=expected_revision,
        expected_ready_version=expected_ready_version,
        get_receipt=get_receipt, get_book=get_book,
        instrument=instrument, coverage_ready=coverage_ready,
        daily_marks=None, clock_ms=clock_ms,
        max_book_age_ms=max_book_age_ms, rejection=rejection,
        risk_reader=risk_reader,
    )


def _commit_box_impulse_entry_for_account(
    store, *, account, candidate_id: str, expected_revision: int, expected_ready_version: int,
    get_receipt, get_book, instrument, coverage_ready, daily_marks, clock_ms,
    max_book_age_ms: int, rejection: list[str] | None = None,
    risk_reader=None,
) -> RobotCandidateRecord | None:
    """Atomic owner-side standalone Box entry, including already admitted STOP retries.

    Caller must select the approved standalone mode and arm protection first.
    Callbacks read only already-available in-process facts; no network IO.
    No legacy grid fallback, no dispatch/retry on an existing intent.
    """
    from terminal.application.normalization import floor_to_step
    from terminal.application.robot_admission import PAPER_ACCOUNT_ID
    from terminal.domain.models import Category, PositionKey, PositionSide
    from terminal.persistence.sqlite_store import PersistenceError

    if store.in_robot_admission_transaction():
        raise ValueError("Box impulse entry owns its admission transaction")
    simulation = account != PAPER_ACCOUNT_ID
    if risk_reader is None:
        if simulation:
            raise ValueError("isolated SIMULATION risk reader required")
        # Resolve at call time so the canonical PAPER collector remains the
        # patchable/runtime-owned boundary instead of an import-time snapshot.
        risk_reader = _box_impulse_account_limit_and_portfolio
    if simulation and (
            not account.value.startswith("simulation:")
            or not account.value.removeprefix("simulation:")
            or getattr(store, "_allow_simulation_box_accounts", False) is not True
            or not store._box_account_allowed(account)
            or risk_reader is _box_impulse_account_limit_and_portfolio):
        raise ValueError("isolated SIMULATION account required")
    with store.robot_admission_transaction():
        record = store.get_robot_candidate(candidate_id)
        runtime = store.get_robot_runtime_state(account)
        if (record is None or record.trading_account_id != account
                or record.status != "APPROVED" or record.state_revision != expected_revision
                or runtime is None or runtime.mode != "ROBOT_RUNNING"
                or runtime.recovery_status != "READY" or runtime.version != expected_ready_version
                or not isinstance(record.robot_state, dict)
                or record.robot_state.get("phase") != "BOX_ENTRY_READY"
                or record.robot_state.get("execution") not in (None, {})
                or record.robot_state.get("mirror_parent_candidate_id") is not None
                or store.robot_symbol_quarantine_candidate_ids(account, record.symbol)):
            return _box_reject(rejection, "COMMIT_CANDIDATE_OR_READY")
        source_id = record.signal_snapshot.get("source_box_candidate_id")
        if not isinstance(source_id, str):
            return _box_reject(rejection, "COMMIT_SOURCE_ID")
        source = store.get_robot_candidate(source_id)
        if source is None or source.status != "BOX_PLAN_ONLY":
            return _box_reject(rejection, "COMMIT_SOURCE_PLAN")
        if store.load_box_order_ownership(source_id):
            return _box_reject(rejection, "COMMIT_SOURCE_OWNED")
        if any(c.candidate_id != candidate_id for c in
               store.load_active_robot_candidates_for_symbol(account, record.symbol)):
            return _box_reject(rejection, "COMMIT_SYMBOL_OWNED")
        key = PositionKey(account, Category.LINEAR, record.symbol, 0)
        position = store.get_position_projection(key)
        if (position is not None and (position.side is not PositionSide.FLAT
                                     or position.quantity.value != 0)):
            return _box_reject(rejection, "COMMIT_NONFLAT")
        if (store.load_active_paper_limits(account, record.symbol)
                or store.get_protection_projection(key) is not None
                or any(o.symbol == record.symbol for o in
                       store.load_unresolved_paper_protection_obligations(account))):
            return _box_reject(rejection, "COMMIT_EXISTING_LIMIT_OR_PROTECTION")
        attempt = store.get_robot_reentry_attempt_index(account, candidate_id)
        if attempt not in (None, 1, 2, 3):
            return _box_reject(rejection, "COMMIT_ATTEMPT_INDEX")
        retry = attempt in (2, 3)
        if simulation and (
                retry or "entry_capital_stage" in record.robot_state):
            return _box_reject(rejection, "SIMULATION_CAPITAL_OR_RETRY_UNPROVEN")
        if retry and (position is None or position.sync_state != "synced"
                      or not store.prove_approved_candidate_never_traded(record)):
            return _box_reject(rejection, "COMMIT_RETRY_FLAT_PROOF")
        if coverage_ready(record.symbol.value) is not True:
            return _box_reject(rejection, "COMMIT_COVERAGE_UNREADY")
        maximum, portfolio = risk_reader(
            store, account, now_ms=clock_ms(), daily_marks=daily_marks,
        )
        if maximum is None:
            return _box_reject(rejection, "COMMIT_ACCOUNT_RISK")
        # The existing account collector reserves the full legacy grid's
        # planned loss while this genuine ENTRY remains working. Do not
        # exceed that conservative existing accounting bound or the exact
        # immutable campaign reservation if one already exists.
        plan = source.signal_snapshot["plan"]
        maximum = min(maximum, _decimal(plan["full_position"]["net_stop_loss"], "grid risk"))
        reserved = store.get_robot_reentry_attempt_risk(account, candidate_id)
        if reserved is not None:
            maximum = min(maximum, reserved)
        if instrument.tick_size != _decimal(source.signal_snapshot["inputs"]["tick_size"], "tick"):
            return _box_reject(rejection, "COMMIT_TICK_MISMATCH")
        quantity = floor_to_step(min(_decimal(plan["limit_quantities"][0], "slice"),
                                     instrument.max_order_quantity), instrument.quantity_step)
        if quantity < instrument.min_order_quantity:
            return _box_reject(rejection, "COMMIT_QUANTITY_MIN")
        if "entry_capital_stage" in record.robot_state:
            from terminal.application.robot_portfolio import _entry_capital_from_facts
            # The account check above already collected these exact durable
            # facts under this BEGIN IMMEDIATE; no writes intervened. Reuse
            # them only here, never across transactions or from a caller cache.
            # Retain exact identity and the canonical fail-closed predicate.
            if (store.get_robot_candidate(candidate_id) != record
                    or not _entry_capital_from_facts(record, portfolio)):
                return _box_reject(rejection, "COMMIT_CAPITAL")
        receipt, book = get_receipt(record), get_book(record.symbol.value)
        if simulation:
            intent = _build_box_impulse_limit_intent_for_account(
                record, source, receipt, book, account=account,
                quantity=quantity, qty_step=instrument.quantity_step,
                maximum_allowed_loss_usdt=maximum, now_ms=clock_ms(),
                max_book_age_ms=max_book_age_ms, rejection=rejection,
            )
        else:
            # Preserve the canonical PAPER boundary and its fail-closed
            # patch/adapter seam.  Only SIMULATION needs the account-general
            # builder; PAPER continues through the public contract.
            intent = build_box_impulse_limit_intent(
                record, source, receipt, book,
                quantity=quantity, qty_step=instrument.quantity_step,
                maximum_allowed_loss_usdt=maximum, now_ms=clock_ms(),
                max_book_age_ms=max_book_age_ms, rejection=rejection,
            )
        if intent is None:
            return _box_reject(rejection, "COMMIT_INTENT_UNPROVEN")
        spec = intent.order
        if (not instrument.min_price <= spec.price <= instrument.max_price
                or spec.price * spec.quantity < instrument.min_notional_value
                or coverage_ready(record.symbol.value) is not True
                or get_receipt(record) != receipt
                or get_book(record.symbol.value) != book):
            return _box_reject(rejection, "COMMIT_FINAL_MARKET_OR_COVERAGE")
        if clock_ms() > intent.expires_at_ms:
            return _box_reject(rejection, "COMMIT_DEADLINE")
        if retry:
            from terminal.application.robot_reentry_adapter import read_reserved_native_stop_retry
            # The frozen source plan's attempt=1 is its immutable schema,
            # not the logical campaign attempt. Never reopen the old source
            # or reserve another attempt here. Require fresh flow after the
            # new plan's actual confirmation, Admission and reservation.
            if (reserved is None or read_reserved_native_stop_retry(
                    store, account, record=record, flow_start_ms=receipt.start_ms,
                    flow_end_ms=receipt.end_ms, now_ms=clock_ms()) != reserved):
                return _box_reject(rejection, "COMMIT_RETRY_LINEAGE")
        # Existing FLAT journal baseline, single real ENTRY identity and
        # candidate intent share the very same BEGIN IMMEDIATE. No synthetic
        # slots. An exception rolls back all three, including the risk record.
        store.begin_box_attempt_ownership(source_id)
        proof = store.prove_box_owned_position(source_id)
        if proof.entry_quantity != 0 or proof.remaining_quantity != 0:
            raise PersistenceError("Box impulse baseline is not pristine FLAT")
        order, created = store.create_box_owned_paper_limit(
            source_id, role="ENTRY", slot=1, client_action_id=spec.client_action_id,
            request_fingerprint=spec.request_fingerprint, order_id=spec.order_id,
            order_link_id=spec.order_link_id, trading_account_id=account,
            symbol=record.symbol, side=spec.side, price=spec.price, quantity=spec.quantity,
            created_at_ms=spec.created_at_ms,
        )
        if not created or order.order_id != spec.order_id:
            raise PersistenceError("Box impulse entry already exists")
        durable = {
            "source_candidate_id": source_id, "source_snapshot_sha256": intent.source_snapshot_sha256,
            "candidate_id": intent.candidate_id, "candidate_revision": intent.state_revision,
            "snapshot_sha256": intent.snapshot_sha256, "generation": intent.generation,
            "flow_end_ms": intent.flow_end_ms, "print_facts_sha256": intent.print_facts_sha256,
            "book_received_at_ms": intent.book_received_at_ms, "decision_ms": spec.created_at_ms,
            "expires_at_ms": intent.expires_at_ms, "entry_admission_version": runtime.version,
            "order_id": spec.order_id.value, "client_action_id": spec.client_action_id,
            "request_fingerprint": spec.request_fingerprint, "side": spec.side.value,
            "price": str(spec.price), "quantity": str(spec.quantity),
            "stop_price": str(intent.stop_price), "take_price": str(intent.take_price),
            "reserved_loss": str(intent.reserved_loss), "net_rr": str(intent.net_rr),
            "maximum_allowed_loss": str(intent.maximum_allowed_loss),
        }
        execution = {
            "entry_mode": BOX_IMPULSE_LIMIT_MODE, "source_box_candidate_id": source_id,
            "limit_order_ids": [spec.order_id.value], "box_ownership_ready": True,
            "box_impulse_intent": durable,
            "entry_admission_version": runtime.version,
        }
        now = clock_ms()
        if now > intent.expires_at_ms or coverage_ready(record.symbol.value) is not True:
            raise PersistenceError("Box impulse evidence expired before commit")
        return store.save_robot_candidate_state(
            candidate_id, status="APPROVED",
            robot_state={**record.robot_state, "execution": execution},
            expected_revision=record.state_revision, updated_at_ms=now,
        )


def box_impulse_entry_window_valid(record, order, *, ready_version, event_ms, now_ms):
    from terminal.application.robot_admission import PAPER_ACCOUNT_ID

    return _box_impulse_entry_window_valid_for_account(
        record, order, account=PAPER_ACCOUNT_ID,
        ready_version=ready_version,
        event_ms=event_ms, now_ms=now_ms,
    )


def _box_impulse_entry_window_valid_for_account(record, order, *, account, ready_version, event_ms, now_ms):
    """Durable, non-renewable first-entry fence; never applies to EXIT orders.

    A new READY epoch cannot revive the old wave even if the generic admission
    stamp is refreshed. The event and the actual processing clock must both
    belong to the immutable short quote lifetime.
    """
    try:
        execution = record.robot_state["execution"]
        intent = execution["box_impulse_intent"]
        decision, expires = intent["decision_ms"], intent["expires_at_ms"]
        return (
            execution["entry_mode"] == BOX_IMPULSE_LIMIT_MODE
            and record.status in {"APPROVED", "OPEN"}
            and record.trading_account_id == account
            and record.signal_snapshot["pattern"] == "IKIGAI_BOX"
            and record.robot_state["phase"] == "BOX_ENTRY_READY"
            and intent["candidate_id"] == record.candidate_id
            and intent["snapshot_sha256"] == record.snapshot_sha256
            and intent["source_candidate_id"] == record.signal_snapshot["source_box_candidate_id"]
            and execution["limit_order_ids"] == [order.order_id.value]
            and intent["order_id"] == order.order_id.value
            and order.trading_account_id == record.trading_account_id
            and order.symbol == record.symbol
            and order.side.value == intent["side"]
            and order.price == _decimal(intent["price"], "entry price")
            and order.quantity == _decimal(intent["quantity"], "entry quantity")
            and all(type(v) is int for v in (ready_version, event_ms, now_ms, decision, expires,
                                             intent["entry_admission_version"]))
            and ready_version == intent["entry_admission_version"]
            and decision == order.created_at_ms
            and 0 <= decision <= event_ms <= now_ms <= expires
        )
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return False


def box_impulse_event_price_valid(record, book):
    """Require the frozen entry envelope and the durable reserved STOP on this book."""
    from terminal.market_data.models import BookHealth, NormalizedOrderBook
    try:
        plan = record.signal_snapshot["plan"]
        direction = plan["direction"]
        p1, p4 = (_decimal(plan["limit_prices"][index], "target boundary")
                  for index in (0, 3))
        if (not isinstance(book, NormalizedOrderBook) or book.health is not BookHealth.READY
                or book.symbol != record.symbol or not book.bids or not book.asks
                or book.bids[0].price.value >= book.asks[0].price.value):
            return False
        # The post-fill Box lifecycle retains this reserved STOP as its
        # minimum protection (never widens it on price improvement).
        intent = record.robot_state["execution"]["box_impulse_intent"]
        stop = _decimal(intent["stop_price"], "reserved impulse STOP")
        if not _box_impulse_stop_not_crossed(direction, book, stop):
            return False
        if direction == "LONG":
            return p4 < book.asks[0].price.value <= p1
        if direction == "SHORT":
            return p1 <= book.bids[0].price.value < p4
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        pass
    return False
