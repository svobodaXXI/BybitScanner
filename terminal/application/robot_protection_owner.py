"""Account-scoped Robot quote protection: first crossing, durable latch, resume.

The serialized owning caller supplies the account ledger, position context and
execution dispatch port. Quote policy is independent of venue and pattern;
a latched obligation is not proof of execution or coverage health.
"""
from decimal import Decimal
from terminal.domain.models import PositionSide, Symbol, TradingAccountId
from terminal.market_data.models import NormalizedOrderBook
from terminal.persistence.sqlite_store import SQLiteStore

def robot_protection_crossing_leg(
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


def evaluate_account_protection_crossing(
    store: SQLiteStore, account: TradingAccountId,
    symbol: str, book: NormalizedOrderBook, *, event_id: str,
    received_at_ms: int, position_key_for_symbol, dispatch,
):
    """Route an immutable quote to the existing trade or unresolved obligation."""
    normalized = Symbol(symbol.strip().upper())
    trade = store.get_open_robot_trade_for_symbol(account, normalized)
    if trade is not None:
        obligation = store.get_paper_protection_obligation_for_trade(trade.trade_id)
        if obligation is not None and obligation.status != "RESOLVED":
            return dispatch(
                obligation, now_ms=received_at_ms, recovery_book=book,
            )
        return evaluate_fresh_protection_crossing(
            store, trade, book, event_id=event_id, received_at_ms=received_at_ms,
            position_key_for_symbol=position_key_for_symbol, dispatch=dispatch,
        )
    # No currently open Robot trade for this symbol -- but coverage
    # (robot_protection_coverage_symbols) keeps this symbol subscribed
    # whenever a durable obligation from an already-exited lifecycle is
    # still unresolved (e.g. crash between our own execution and
    # finalization). Resume it here instead of silently dropping it.
    for obligation in store.load_unresolved_paper_protection_obligations(
        account,
    ):
        if obligation.symbol == normalized:
            return dispatch(
                obligation, now_ms=received_at_ms, recovery_book=book,
            )
    return None


def evaluate_fresh_protection_crossing(
    store: SQLiteStore, trade, book: NormalizedOrderBook, *,
    event_id: str, received_at_ms: int, position_key_for_symbol, dispatch,
):
    """Latch the first qualifying executable quote before dispatching it."""
    position_key = position_key_for_symbol(trade.symbol.value)
    protection = store.get_protection_projection(position_key)
    if protection is None or (
        protection.stop_loss is None and protection.take_profit is None
    ):
        return None
    position = store.get_position_projection(position_key)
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
    leg = robot_protection_crossing_leg(
        position.side, protection.stop_loss, protection.take_profit, exit_market,
    )
    if leg is None:
        return None
    trigger_price = protection.stop_loss if leg == "STOP" else protection.take_profit
    record, _created = store.latch_paper_protection_obligation(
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
    return dispatch(
        record, now_ms=received_at_ms, recovery_book=book,
    )
