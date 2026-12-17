"""One isolated protected LIMIT, using existing native sizing and L2 exchange.

The caller supplies explicit SIMULATION instrument/WV assumptions. No live
receipts, broker, PAPER executor or historical-instrument attestation.
"""
from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib

from robot_entry_limit import _boundary_impulse_protection, RobotEntryLimitError
from robot_protection import RobotProtectionError, post_fill_net_rr
from retest_account_risk import position_worst_case_loss_usdt
from terminal.application.normalization import normalize_quantity, normalize_limit_price, NormalizationError
from terminal.application.pretrade_guard import (
    PreTradeIntent, WorkingVolumeIntent, OrderKind,
    _instrument_error, _requested_notional, _prices, _quantity_limit_error,
)
from terminal.application.robot_portfolio import CAP_RO, RO_USDT
from terminal.application.robot_reentry_adapter import REENTRY_ADVERSE_SLIPPAGE_FRACTION
from terminal.domain.models import Category, OrderSide
from terminal.exchange.events import InstrumentSnapshot
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.virtual_account import VirtualAccount
from research.simulator_v2.virtual_exchange import VirtualExchange, ProtectedLimitRequest, LimitRequest


@dataclass(frozen=True)
class SimulationWedgeTerms:
    instrument: InstrumentSnapshot
    one_wv_usdt: Decimal

    def __post_init__(self):
        if (not isinstance(self.instrument, InstrumentSnapshot)
                or not isinstance(self.one_wv_usdt, Decimal)
                or not self.one_wv_usdt.is_finite() or self.one_wv_usdt <= 0):
            raise ValueError("explicit SIMULATION instrument and 1 WV required")


def _normalize_first_wedge(record, terms, *, direction, price, tick_size, maximum,
                           loss_per_base):
    """Reuse exact production LIMIT 1-WV quantity rules; never downsize to pass."""
    instrument = terms.instrument
    side = OrderSide.BUY if direction == "LONG" else OrderSide.SELL
    intent = PreTradeIntent(record.symbol.value, side, OrderKind.LIMIT,
                            WorkingVolumeIntent(Decimal(1), terms.one_wv_usdt), price, price)
    if (instrument.tick_size != tick_size or instrument.quote_coin != "USDT"
            or instrument.settle_coin != "USDT" or instrument.contract_type != "LinearPerpetual"):
        raise ValueError("SIMULATION instrument does not match quote/linear contract")
    err = _instrument_error(instrument, intent, Category.LINEAR)
    if err is not None:
        raise ValueError(err.reason_code.value)
    notional = _requested_notional(intent.volume, price)
    reference, normalized = _prices(intent, instrument)
    if normalized != price or reference != price:
        raise ValueError("native LIMIT quote changed on normalization")
    _, quantity = normalize_quantity(notional, reference, instrument.quantity_step)
    err = _quantity_limit_error(quantity, reference, OrderKind.LIMIT, instrument)
    if err is not None:
        raise ValueError(err.reason_code.value)
    reserved = quantity * (loss_per_base + price * REENTRY_ADVERSE_SLIPPAGE_FRACTION)
    if (not reserved.is_finite() or not 0 < reserved <= maximum
            or quantity * price > Decimal(CAP_RO * RO_USDT)):
        raise ValueError("native normalized quantity exceeds campaign/account/exposure risk")
    return quantity, reserved, side.value.upper()


def execute_first_wedge_virtual_fill(
    store, record, *, terms, account, runtime_version, source_revision, source_state_ms,
    archive_book, decision_ms, expires_ms, tick_size, maximum, loss_per_base,
    price, protection, min_rr, future_groups,
):
    """Persist a private SIMULATION intent before the existing virtual submit.

    Events come only from the same hash-validated sweep iterator. Stop after
    the first fully protected fill or causal refusal. The enclosing
    transaction is rollback-only; no PAPER lifecycle records are invented.
    """
    if (not store.in_robot_admission_transaction()
            or record.trading_account_id != account or not account.value.startswith("simulation:")
            or store.get_robot_candidate(record.candidate_id) != record
            or not source_state_ms == record.updated_at_ms < decision_ms <= expires_ms):
        raise ValueError("isolated candidate/clock changed")
    result = {"namespace": "SIMULATION", "instrument_assumption": asdict(terms.instrument),
              "one_wv_usdt_assumption": str(terms.one_wv_usdt), "entry_protected": False,
              "native_paper_trade_or_receipts": False}
    direction = record.robot_state["direction"]
    try:
        quantity, reserved, side = _normalize_first_wedge(
            record, terms, direction=direction, price=price, tick_size=tick_size,
            maximum=maximum, loss_per_base=loss_per_base)
    except (ValueError, NormalizationError, ArithmeticError) as error:
        return {**result, "blocker": "SIMULATION_NORMALIZED_LIMIT_REFUSED", "reason": str(error)}
    result.update(normalized_quantity=str(quantity), reserved_loss_usdt=str(reserved))
    run_id = account.value.removeprefix("simulation:")
    order_id = "wedge_" + hashlib.sha256(
        f"{run_id}:{record.candidate_id}:{source_revision}:{decision_ms}".encode()).hexdigest()[:32]
    closing_side = OrderSide.SELL if direction == "LONG" else OrderSide.BUY
    stop = normalize_limit_price(protection.stop_price, tick_size, closing_side)
    take = normalize_limit_price(protection.take_price, tick_size, closing_side)
    if not all(terms.instrument.min_price <= leg <= terms.instrument.max_price for leg in (stop, take)):
        return {**result, "blocker": "SIMULATION_PROTECTION_TICK_RANGE_REFUSED"}
    try:
        bracket = ProtectedLimitRequest(LimitRequest(order_id, side, quantity, price), stop, take)
        normalized_rr = post_fill_net_rr(
            direction, average_entry=price, quantity=quantity,
            entry_fee=price * quantity * Decimal("0.0006"), stop_price=stop,
            take_price=take, exit_fee_rate=Decimal("0.0006"))
        normalized_loss = position_worst_case_loss_usdt(
            direction=direction, quantity=quantity, entry_price=price,
            stop_price=stop, fee_rate=Decimal("0.0006"))
        if (normalized_rr < min_rr or normalized_loss is None
                or normalized_loss + quantity * price * REENTRY_ADVERSE_SLIPPAGE_FRACTION > maximum):
            raise ValueError("normalized protection exceeds risk or RR floor")
    except (ValueError, ArithmeticError, RobotProtectionError) as error:
        return {**result, "blocker": "SIMULATION_PROTECTION_TICK_RANGE_REFUSED", "reason": str(error)}
    intent = {"run_id": run_id, "order_id": order_id, "source_revision": source_revision,
              "source_state_ms": source_state_ms, "local_revision": record.state_revision,
              "ready_version": runtime_version, "snapshot_sha256": record.snapshot_sha256,
              "decision_ms": decision_ms, "expires_ms": expires_ms,
              "price": str(price), "quantity": str(quantity), "reserved_loss_usdt": str(reserved),
              "maximum_loss_usdt": str(maximum), "stop": str(bracket.stop_price),
              "take": str(bracket.take_price)}
    saved = store.save_robot_candidate_state(
        record.candidate_id, status="APPROVED",
        robot_state={**record.robot_state, "simulation_entry_intent": intent},
        expected_revision=record.state_revision, updated_at_ms=decision_ms)
    if saved.robot_state["simulation_entry_intent"] != intent:
        raise RuntimeError("private SIMULATION intent was not persisted")
    result["intent"] = intent
    deposit = store.get_paper_account(account).initial_deposit_usdt
    virtual = VirtualAccount(simulation_run_id=run_id, symbol=record.symbol.value, initial_balance=deposit)
    exchange = VirtualExchange(account=virtual, execution_mode="HISTORICAL_L2")
    exchange.on_historical_book(archive_book)
    exchange.submit_protected_limit(bracket, submitted_at_ms=decision_ms)
    last_book = archive_book
    try:
        for stamp, group in future_groups:
            if stamp > expires_ms:
                break
            payloads = tuple(payload for _, payload in group)
            books = tuple(payload for payload in payloads if isinstance(payload, BookState))
            trades = tuple(payload for payload in payloads if not isinstance(payload, BookState))
            for book in books:
                if (book.update_id != last_book.update_id + 1
                        or book.engine_at_ms < last_book.engine_at_ms):
                    raise ValueError("L2 archive gap after Admission cut")
                last_book = book
            if store.get_robot_candidate(record.candidate_id) != saved:
                raise ValueError("private intent changed before virtual fill")
            if books and trades:
                exchange.on_historical_same_ms_inert_bucket(books, trades)
            elif trades:
                exchange.on_historical_trade_batch(trades)
            else:
                for book in books:
                    if exchange.on_historical_book(book) is not None:
                        break
            if virtual.fills:
                break
    except ValueError as error:
        # The private run is discarded; never export a partial/ambiguous fill
        # as an admitted protected position.
        return {**result, "blocker": "SIMULATION_FILL_CHRONOLOGY_UNPROVEN",
                "reason": str(error), "discarded_private_run": True}
    result["order_events"] = [asdict(event) for event in exchange.events]
    if not virtual.fills:
        return {**result, "blocker": "SIMULATION_NO_PROVEN_FILL_IN_WAVE",
                "discarded_private_run": True}
    fill, = virtual.fills
    snapshot = virtual.snapshot(as_of_ms=fill.virtual_time_ms, mark_price=fill.price)
    active = exchange.active_protection
    try:
        actual, _, _ = _boundary_impulse_protection(
            record, direction, fill.price, tick_size, wedge=True)
        native_rr = post_fill_net_rr(
            direction, average_entry=fill.price, quantity=fill.quantity,
            entry_fee=fill.fee, stop_price=actual.stop_price,
            take_price=actual.take_price, exit_fee_rate=Decimal("0.0006"))
        rr = post_fill_net_rr(direction, average_entry=fill.price, quantity=fill.quantity,
                              entry_fee=fill.fee, stop_price=bracket.stop_price,
                              take_price=bracket.take_price, exit_fee_rate=Decimal("0.0006"))
        loss = position_worst_case_loss_usdt(
            direction=direction, quantity=fill.quantity, entry_price=fill.price,
            stop_price=bracket.stop_price, fee_rate=Decimal("0.0006"))
        actual_reserved = loss + fill.quantity * fill.price * REENTRY_ADVERSE_SLIPPAGE_FRACTION
        if (active != bracket or exchange.pending is not None or exchange.l2_stop_pending
                or fill.quantity != quantity or abs(snapshot.position_quantity) != quantity
                or not decision_ms < fill.virtual_time_ms <= expires_ms
                or (normalize_limit_price(actual.stop_price, tick_size, closing_side),
                    normalize_limit_price(actual.take_price, tick_size, closing_side))
                   != (bracket.stop_price, bracket.take_price)
                or native_rr < min_rr or rr < min_rr or not 0 < actual_reserved <= maximum
                or fill.quantity * fill.price > Decimal(CAP_RO * RO_USDT)):
            raise ValueError("native post-fill protection or risk differs from frozen bracket")
    except (ValueError, ArithmeticError, TypeError, RobotProtectionError, RobotEntryLimitError) as error:
        return {**result, "blocker": "SIMULATION_POST_FILL_PROTECTION_UNPROVEN",
                "reason": str(error), "discarded_private_run": True}
    return {**result, "entry_protected": True, "blocker": None, "virtual_fill": asdict(fill),
            "virtual_position_quantity": str(snapshot.position_quantity),
            "active_virtual_stop": str(active.stop_price), "active_virtual_take": str(active.take_price),
            "post_fill_net_rr": str(rr), "post_fill_reserved_loss_usdt": str(actual_reserved)}
