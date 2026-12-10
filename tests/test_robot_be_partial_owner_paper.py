"""Proof of the new internal once-only Wedge PAPER reduction through the real owner.

No automatic producer calls this method. It is not authorization to run a
Wedge/BE strategy on VPS. All executions are local in-memory market evidence.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import time
import unittest

from terminal.api.models import CommandResultStatus
from terminal.domain.models import (
    Category, OrderId, PositionKey, Symbol, TradingAccountId,
)
from terminal.runtime.paper_runtime import PaperRuntime
from tests.test_terminal_paper_runtime import (
    _runtime, _crossing_book, _open_robot_position_with_confirmed_protection,
    _set_admission,
)



def _assert_two_r_unprofitable_depth_does_not_dispatch(case, direction, book, dispatch):
    """Actual isolated owner, not a mock of the MARKET fill or protection."""
    from dataclasses import replace
    from terminal.domain.models import Price, Quantity
    from terminal.market_data.models import PriceLevel

    trade = case.runtime.store.get_robot_trade(case.trade_id)
    position = case.runtime.store.get_position_projection(case.key)
    protection = case.runtime.store.get_protection_projection(case.key)
    instrument = case.runtime._instrument_provider(case.symbol.value)
    before = case.runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(len(before), 1)
    partial = (position.quantity.value * Decimal("0.25") / instrument.quantity_step
               ).to_integral_value(rounding="ROUND_FLOOR") * instrument.quantity_step
    case.assertGreater(partial, Decimal(0))
    long = direction == "LONG"
    best = (book.bids if long else book.asks)[0].price.value
    loss_level = protection.stop_loss + (instrument.tick_size if long else -instrument.tick_size)
    sign = Decimal(1) if long else Decimal(-1)
    case.assertGreaterEqual(sign * (best - trade.average_entry),
                            2 * abs(trade.average_entry - trade.stop_price))
    case.assertGreater(sign * (loss_level - protection.stop_loss), Decimal(0))
    tiny = partial / 10
    levels = (PriceLevel(Price(best), Quantity(tiny)),
              PriceLevel(Price(loss_level), Quantity(partial)))
    thin = replace(book, **({"bids": levels} if long else {"asks": levels}),
                   available_depth=len(levels))
    expected_vwap = (best * tiny + loss_level * (partial - tiny)) / partial
    case.assertLess(sign * (expected_vwap - trade.average_entry), Decimal(0))

    insufficient = replace(book, **({"bids": levels[:1]} if long else {"asks": levels[:1]}),
                           available_depth=1)
    result = dispatch(insufficient)
    case.assertEqual(result.status, CommandResultStatus.BLOCKED)
    case.assertEqual(result.reason_code, "be_two_r_unproven")
    case.assertEqual(case.runtime.store.load_executions_for_symbol(case.account, case.symbol), before)
    case.assertNotIn("wedge_be_partial_intent",
                     case.runtime.store.get_robot_candidate(case.candidate_id).robot_state["execution"])
    case.assertEqual(case.runtime.store.get_position_projection(case.key), position)
    case.assertEqual(case.runtime.store.get_protection_projection(case.key), protection)

    result = dispatch(thin)
    after = case.runtime.store.load_executions_for_symbol(case.account, case.symbol)
    actual = case.runtime.store.get_robot_candidate(case.candidate_id).robot_state["execution"]
    net = None
    if len(after) == len(before) + 1:
        fill = after[-1]
        net = (sign * (fill.price.value - trade.average_entry) * fill.quantity.value
               - before[0].fee * fill.quantity.value / position.quantity.value - fill.fee)
    case.assertEqual(
        (result.status, len(after), "wedge_be_partial_intent" in actual),
        (CommandResultStatus.BLOCKED, len(before), False),
        f"{direction}: same-book unprofitable partial, expected VWAP={expected_vwap}, "
        f"actual partial net={net}, reason={result.reason_code}",
    )
    case.assertEqual(case.runtime.store.get_position_projection(case.key), position)
    case.assertEqual(case.runtime.store.get_protection_projection(case.key), protection)


def _assert_synthetic_catapult_preview_then_explicit_owner_close(case, direction):
    """Research preview is inert; separate simulated operator closes via native PAPER.

    This deliberately does NOT promote a CATAPULT_FULL strategy to Robot.
    The canonical authorized action here is MANUAL Robot Close-All, so Diary
    must say MANUAL, not an invented CATAPULT_FULL exit reason.
    """
    from dataclasses import replace
    from terminal.api.models import ClientActionId, CloseAllCommandRequest
    from research.simulator_v2.catapult_exit_study import (
        FrozenTrade, MarketReceipt, StudySettings, evaluate_exit,
    )

    runtime = case.runtime
    stored_trade = runtime.store.get_robot_trade(case.trade_id)
    position = runtime.store.get_position_projection(case.key)
    protection = runtime.store.get_protection_projection(case.key)
    fills_before = runtime.store.load_executions_for_symbol(
        case.account, case.symbol,
    )
    case.assertEqual(len(fills_before), 1)
    case.assertEqual(protection.status, "confirmed_active")
    case.assertEqual(protection.stop_loss, stored_trade.stop_price)
    case.assertEqual(protection.take_profit, stored_trade.take_price)
    book = runtime._streamed_book(case.symbol)
    case.assertIsNotNone(book)
    entry_fill_ms = fills_before[0].exchange_timestamp_ms
    decision_ms = book.received_at_ms + 20
    case.assertLess(entry_fill_ms, decision_ms - 500)

    frozen = FrozenTrade(
        trade_id=stored_trade.trade_id, direction=direction,
        regime="TREND_RETEST", filled_at_ms=entry_fill_ms,
        entry_price=stored_trade.average_entry,
        protective_stop=protection.stop_loss, initial_stop=stored_trade.stop_price,
        remaining_qty=position.quantity.value,
        entry_fee_for_remaining=fills_before[0].fee,
        protection_confirmed=True,
    )
    exit_price = (
        book.bids[0].price.value if direction == "LONG"
        else book.asks[0].price.value
    )
    observation = MarketReceipt(
        trade_id=stored_trade.trade_id, decision_at_ms=decision_ms,
        book_event_ms=decision_ms - 200,
        book_received_ms=decision_ms - 150,
        print_event_ms=decision_ms - 180,
        print_received_ms=decision_ms - 120,
        book_snapshot_delta_continuous=True,
        prints_covered=True,  # explicitly synthetic oracle, not real L2 proof
        mark_price=exit_price,
        best_price_since_fill=stored_trade.average_entry,
        best_price_event_ms=entry_fill_ms,
        best_price_received_ms=entry_fill_ms + 1,
        directional_print_delta_usdt=Decimal("0"),
        structure_invalidated=True,
        structure_event_ms=decision_ms - 190,
        structure_received_ms=decision_ms - 130,
        price_event_ms=decision_ms - 200,
        price_received_ms=decision_ms - 150,
    )
    config = StudySettings(
        timeouts_by_regime_ms=(
            ("PROBE", 5000), ("TREND_RETEST", 20000), ("EXHAUSTION", 7000),
        ),
        minimum_followthrough_r=Decimal("0.3"),
        opposition_notional_usdt=Decimal("200"),
        start_trailing_at_r=Decimal("1"),
        trailing_gap_r=Decimal("0.5"),
        partial_fraction=Decimal("0.25"),
        exit_fee_rate=Decimal("0.0006"),
        adverse_slippage_rate=Decimal("0.001"),
        max_data_age_ms=500,
    )
    stale = replace(
        observation, structure_event_ms=decision_ms - 2500,
        structure_received_ms=decision_ms - 2000,
    )
    case.assertEqual(evaluate_exit(frozen, stale, config).action, "INSUFFICIENT")
    preview = evaluate_exit(frozen, observation, config)
    case.assertEqual(preview.action, "FULL_EXIT_PREVIEW")
    case.assertEqual(preview.reason, "frozen structure invalidated")
    case.assertFalse(preview.trading_authorized)
    case.assertEqual(
        len(runtime.store.load_executions_for_symbol(case.account, case.symbol)), 1,
        "research exit proposals may not dispatch any market order",
    )
    case.assertEqual(runtime.store.get_protection_projection(case.key).stop_loss,
                     stored_trade.stop_price)

    # A distinct, explicit simulated owner instruction is required. This
    # exercises the ACTUAL existing PAPER matching, ledger and fee path.
    request = CloseAllCommandRequest(
        ClientActionId("synthetic-explicit-owner-close-" + direction.lower()),
    )
    response = runtime.robot_close_all(request)
    case.assertEqual(len(response.results), 1)
    case.assertEqual(response.results[0].status, CommandResultStatus.COMPLETED)
    after = runtime.store.get_position_projection(case.key)
    case.assertEqual(after.quantity.value, Decimal("0"))
    case.assertEqual(after.side.value, "Flat")
    final = runtime.store.get_robot_trade(case.trade_id)
    case.assertEqual(final.exit_reason, "MANUAL")
    case.assertIsNotNone(final.exit_time_ms)
    all_fills = runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(len(all_fills), 2)
    case.assertEqual(all_fills[1].quantity.value, position.quantity.value)
    case.assertEqual(
        all_fills[1].side.value, "Sell" if direction == "LONG" else "Buy",
    )
    sign = Decimal("1") if direction == "LONG" else Decimal("-1")
    expected_gross = (
        sign * (all_fills[1].price.value - final.average_entry)
        * all_fills[1].quantity.value
    )
    fees = sum((fill.fee for fill in all_fills), Decimal("0"))
    case.assertEqual(final.realized_pnl_usdt, expected_gross)
    case.assertEqual(final.fees_costs_usdt, fees)
    case.assertEqual(
        final.realized_pnl_pct,
        (expected_gross - fees)
        / (final.entry_quantity * final.average_entry) * Decimal("100"),
    )
    # Replaying the SAME owner request is not a second exit; legacy Close-All
    # may report an unresolved candidate after FLAT, which is not a success
    # claim for automatic catapult/reentry.
    runtime.robot_close_all(request)
    case.assertEqual(
        len(runtime.store.load_executions_for_symbol(case.account, case.symbol)), 2,
    )
    case.assertEqual(runtime.store.get_position_projection(case.key).quantity.value,
                     Decimal("0"))


def _assert_historical_autonomous_exit_keys(case, expected):
    """Use the same query-only snapshot contract as the canonical Diary."""
    import sqlite3
    from unittest.mock import patch
    from terminal.application.robot_manual_close_proof import (
        load_historical_robot_wedge_exit_execution_keys,
    )
    from terminal.persistence.sqlite_store import SQLiteStore

    connection = sqlite3.connect(case.db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        reader = SQLiteStore(connection, case.db, 1000)
        with patch.object(reader, "get_position_projection", side_effect=AssertionError(
            "historical attribution cannot use today's position",
        )):
            case.assertEqual(load_historical_robot_wedge_exit_execution_keys(
                reader, case.trade_id,
            ), expected)
            case.assertEqual(load_historical_robot_wedge_exit_execution_keys(
                reader, "missing-trade",
            ), ())
        # The actual Diary reader must classify those same immutable fills
        # as Robot-owned while leaving ordinary owner Market closes manual.
        from terminal.diary.scope_evidence import load_order_origins_from_connection
        from terminal.domain.models import Origin
        actions = {}
        origins = load_order_origins_from_connection(
            connection, account_id="paper", verified_exit_actions=actions,
        )
        expected_actions = ["WEDGE_PARTIAL"] if expected else []
        if expected and reader.get_robot_trade(case.trade_id).exit_reason == "CATAPULT_FULL":
            expected_actions = (["WEDGE_PARTIAL", "CATAPULT_REMAINDER"] if len(expected) == 2
                                else ["CATAPULT_FULL"])
        case.assertEqual(actions, dict(zip(expected, expected_actions)))
        for key in expected:
            case.assertIs(origins[key], Origin.ROBOT)
        manual_fills = connection.execute(
            """SELECT e.exec_id FROM executions e JOIN trading_commands c
               ON c.trading_account_id=e.trading_account_id AND c.exchange_order_id=e.order_id
               WHERE e.trading_account_id='paper' AND c.origin='terminal_manual'
                 AND c.controller='manual'"""
        ).fetchall()
        expected_ids = {key.exec_id.value for key in expected}
        for row in manual_fills:
            if row["exec_id"] not in expected_ids:
                key = next(k for k in origins if k.exec_id.value == row["exec_id"])
                case.assertIs(origins[key], Origin.TERMINAL_MANUAL)
        connection.rollback()
    finally:
        connection.close()


def _assert_remainder_catapult(case, direction, *, unknown=False, sufficient=False,
                              peer_pending=False):
    """Actual owner partial + STOP + autonomous residual execution.

    The fixture has no frozen geometry; inject only the typed observation,
    while pure observation tests separately cover the causal geometry.
    """
    from dataclasses import replace
    from unittest.mock import patch
    from robot_protection import WedgeCatapultObservation
    from robot_entry_flow_evidence import CandidateBoundFlowEvidence, FlowTransition
    from terminal.application.robot_manual_close_proof import load_historical_robot_catapult_close
    from terminal.api.models import CommandResult
    from tests.test_robot_paper_acceptance import _event_book

    runtime = case.runtime
    is_long = direction == "LONG"
    if peer_pending:
        peer, peer_trade = case._open_peer_for_obligation_test()
        peer_obligation = case._latch_peer_stop_without_depth(peer, peer_trade)
    if is_long:
        if sufficient:
            result = case.run_partial(
                book=_crossing_book(case.symbol.value, bid="65200", ask="65200.5"),
                candle_high=Decimal("65200"), candle_low=Decimal("64500"),
            )
        else:
            result = case.run_partial()
        profit_book = _crossing_book(case.symbol.value, bid="64800", ask="64800.5")
    else:
        result = case._partial(book=case._book(bid="63500", ask="63500.5")) if sufficient else case._partial()
        profit_book = case._book()
    case.assertEqual(result.status, CommandResultStatus.COMPLETED)
    case.assertEqual(runtime._robot_wedge_be_reconcile_partial(
        case.candidate_id, book=profit_book, worst_case_slippage_ticks=2,
    ).status, CommandResultStatus.COMPLETED)
    record = runtime.store.get_robot_candidate(case.candidate_id)
    position = runtime.store.get_position_projection(case.key)
    protection = runtime.store.get_protection_projection(case.key)
    previous = runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(len(previous), 2)
    if sufficient:
        case.assertIn("wedge_be_stop_sufficient", record.robot_state["execution"])
        case.assertNotIn("wedge_be_stop_intent", record.robot_state["execution"])
        case.assertEqual(protection.stop_loss, case.fixture_stop)
    else:
        case.assertIn("wedge_be_stop_intent", record.robot_state["execution"])
    closed_ms = (max(f.exchange_timestamp_ms for f in previous) // 60_000 + 3) * 60_000
    clock_ms = closed_ms + 5000
    receipt = CandidateBoundFlowEvidence(
        candidate_id=case.candidate_id, state_revision=record.state_revision,
        symbol=case.symbol.value, direction=direction,
        source_kind="BYBIT_TRIPLE_CLOSED_M1_CERTIFIED",
        closed_at_ms=closed_ms, decision_ms=closed_ms + 2000,
        print_facts_sha256="b" * 64, source_complete=True,
        receipt_cutoff_proven=True, transport_generation_proven=True,
        transition=FlowTransition(
            known_at_ms=closed_ms + 2000, current_delta_fraction=Decimal("-0.24" if is_long else "0.24"),
            current_price_change_bps=Decimal("-3" if is_long else "3"),
            buy_wave_accelerating=not is_long, sell_wave_accelerating=is_long,
            buy_impact_fading=False, sell_impact_fading=False,
            bid_refill_observed=None, ask_refill_observed=None,
            buy_absorption_candidate=None, sell_absorption_candidate=None,
        ),
    )
    candle = {"time_ms": closed_ms - 60_000, "high": "64800", "low": "63700"}
    def observation(candidate, flow, bar, book, *, partial, **facts):
        case.assertEqual(candidate.state_revision, record.state_revision)
        case.assertEqual(partial.remaining_quantity, position.quantity.value)
        case.assertEqual(facts["active_stop"], protection.stop_loss)
        case.assertEqual(flow, receipt)
        case.assertEqual(bar, candle)
        price = book.bids[0].price.value if is_long else book.asks[0].price.value
        sign = Decimal(1) if is_long else Decimal(-1)
        qty, avg = partial.remaining_quantity, partial.average_entry
        gross = sign * (price - avg) * qty
        fee = price * qty * facts["exit_fee_rate"]
        net = gross - partial.total_entry_fees - fee
        net += partial.realized_gross_pnl - partial.realized_exit_fees
        remainder_net = gross - fee - partial.total_entry_fees * qty / partial.original_quantity
        stop_net = (
            partial.realized_gross_pnl - partial.realized_exit_fees - partial.total_entry_fees
            + sign * (protection.stop_loss - avg) * qty
            - protection.stop_loss * qty * facts["exit_fee_rate"]
        )
        return WedgeCatapultObservation(
            candidate.candidate_id, candidate.state_revision, flow.closed_at_ms,
            book.received_at_ms, flow.print_facts_sha256, qty, price, net,
            remainder_net, stop_net,
        )
    runtime._wedge_be_auto_paper_enabled = True
    runtime._impulse_fade_paper_enabled = True
    case.assertFalse(runtime._wedge_remainder_catapult_paper_enabled)
    with patch("time.time", return_value=clock_ms / 1000), patch(
        "robot_protection.observe_wedge_remainder_catapult", side_effect=observation,
    ) as observe:
        book = (_crossing_book(case.symbol.value, bid="64800", ask="64800.5")
                if is_long else case._book())
        # Existing two flags alone must not activate this new policy.
        result = runtime._robot_wedge_be_auto_step(
            case.candidate_id, symbol=case.symbol.value, candle=candle, book=book, fade_receipt=receipt,
        )
        case.assertEqual(result.status, CommandResultStatus.COMPLETED)
        case.assertEqual(observe.call_count, 0)
        case.assertEqual(runtime.store.load_executions_for_symbol(case.account, case.symbol), previous)
        runtime._wedge_remainder_catapult_paper_enabled = True
        if unknown:
            unconfirmed = CommandResult("unknown-rem", CommandResultStatus.UNKNOWN, "unknown",
                                        "unconfirmed", None, True)
            with patch.object(runtime._robot_api, "full_close", return_value=unconfirmed) as send:
                result = runtime._robot_wedge_be_auto_step(
                    case.candidate_id, symbol=case.symbol.value, candle=candle, book=book, fade_receipt=receipt,
                )
                case.assertEqual(send.call_count, 1)
        else:
            result = runtime._robot_wedge_be_auto_step(
                case.candidate_id, symbol=case.symbol.value, candle=candle, book=book, fade_receipt=receipt,
            )
    candidate = runtime.store.get_robot_candidate(case.candidate_id)
    intent = candidate.robot_state["execution"]["wedge_catapult_intent"]
    case.assertEqual(intent["version"], 3 if sufficient else 2)
    if sufficient:
        case.assertEqual(intent["stop_sufficient"], record.robot_state["execution"]["wedge_be_stop_sufficient"])
        case.assertNotIn("stop_action_id", intent)
    case.assertEqual(intent["scope"], "REMAINDER")
    case.assertEqual(intent["remaining_quantity"], str(position.quantity.value))
    case.assertEqual(intent["partial_exec_id"], previous[1].dedup_key.exec_id.value)
    if unknown:
        case.assertEqual(result.status, CommandResultStatus.UNKNOWN)
        case.assertEqual(runtime.store.get_protection_projection(case.key), protection)
        case.assertEqual(runtime.store.get_position_projection(case.key), position)
        case.assertEqual(runtime.store.robot_symbol_quarantine_candidate_ids(
            case.account, case.symbol), (case.candidate_id,))
        with patch.object(runtime._robot_api, "full_close", side_effect=AssertionError("no repeat")) as send:
            replay = runtime._robot_catapult_recovery_without_book(case.candidate_id, case.symbol.value)
            case.assertEqual(replay.status, CommandResultStatus.UNKNOWN)
            case.assertEqual(send.call_count, 0)
        with patch("time.time", return_value=(clock_ms + 1000) / 1000):
            crossing = (_event_book(case.symbol.value, bid=protection.stop_loss - Decimal("0.5"),
                                    ask=protection.stop_loss) if is_long else
                        _event_book(case.symbol.value, bid=protection.stop_loss,
                                    ask=protection.stop_loss + Decimal("0.5")))
            obligation = runtime.evaluate_robot_protection_crossing(
                case.symbol.value, crossing, event_id="unknown-remainder-native-stop",
                received_at_ms=crossing.received_at_ms,
            )
            case.assertEqual(obligation.status, "RESOLVED")
    else:
        case.assertEqual(result.status, CommandResultStatus.COMPLETED)
    trade = runtime.store.get_robot_trade(case.trade_id)
    case.assertEqual(trade.exit_reason, "STOP" if unknown else "CATAPULT_FULL")
    case.assertEqual(runtime.store.robot_symbol_quarantine_candidate_ids(
        case.account, case.symbol), ())
    case.assertNotIn(case.symbol.value, runtime.store.robot_account_quarantines(case.account))
    case.assertEqual(runtime.store.get_position_projection(case.key).quantity.value, 0)
    fills = runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(len(fills), 3)
    exits = tuple(f for f in fills if f.side.value == ("Sell" if is_long else "Buy"))
    sign = Decimal(1) if is_long else Decimal(-1)
    gross = sum((sign * f.quantity.value * (f.price.value - trade.average_entry)
                 for f in exits), Decimal(0))
    case.assertEqual(sum(f.quantity.value for f in exits), trade.entry_quantity)
    case.assertEqual(trade.realized_pnl_usdt, gross)
    case.assertEqual(trade.fees_costs_usdt, sum(f.fee for f in fills))
    if not unknown:
        with patch.object(runtime.store, "get_position_projection",
                          side_effect=AssertionError("historical read must not use current position")):
            proof = load_historical_robot_catapult_close(runtime.store, case.trade_id)
        case.assertIsNotNone(proof)
        case.assertEqual(proof.realized_pnl_usdt, gross)
        case.assertEqual(proof.fees_costs_usdt, trade.fees_costs_usdt)
        # Reuse the canonical campaign cost reader after the actual partial
        # and residual fills, with only campaign membership supplied by
        # this isolated fixture. No new reservation or retry is authorized.
        with runtime.store.robot_admission_transaction():
            spent, exit_ms, last_stop_exec_id, contains_catapult = (
                runtime.store._prove_closed_reentry_campaign_spend(
                    case.account,
                    {"symbol": case.symbol.value, "direction": direction},
                    ({"candidate_id": case.candidate_id},),
                )
            )
        case.assertEqual(spent, max(Decimal("0"), sum(f.fee for f in fills) - gross))
        case.assertEqual(exit_ms, trade.exit_time_ms)
        case.assertIsNone(last_stop_exec_id)
        case.assertTrue(contains_catapult)
        case.assertEqual(runtime.store.get_robot_trade(case.trade_id), trade)
        case.assertEqual(runtime.store.load_executions_for_symbol(case.account, case.symbol), fills)
    new_keys = tuple(f.dedup_key for f in fills if f not in previous)
    case.assertEqual(len(new_keys), 1)
    _assert_historical_autonomous_exit_keys(
        case, (previous[1].dedup_key,) if unknown else (previous[1].dedup_key, *new_keys),
    )
    if peer_pending:
        case._assert_peer_stop_preserved_and_resumes(peer, peer_obligation)
    if sufficient:
        from terminal.diary.scoped_statistics_reporter import load_paper_source_snapshot
        snapshot = load_paper_source_snapshot(case.db.resolve(), include_wedge_evidence=True)
        proof = snapshot.robot_be_stops[previous[1].dedup_key]
        case.assertEqual(proof, {
            "kind": "NO_CHANGE",
            "partial_execution_id": previous[1].dedup_key.exec_id.value,
            "occurred_at_ms": record.robot_state["execution"]["wedge_be_stop_sufficient"]["observed_at_ms"],
            "stop_price": str(protection.stop_loss),
        })


def _assert_partial_then_close_all(case, direction, *, book, split=False):
    """Actual serialized PAPER close of the proven remainder, not a mock fill."""
    from dataclasses import replace
    from unittest.mock import patch
    from terminal.api.models import ClientActionId, CloseAllCommandRequest

    runtime = case.runtime
    trade = runtime.store.get_robot_trade(case.trade_id)
    position = runtime.store.get_position_projection(case.key)
    before = runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(len(before), 2)
    case.assertLess(position.quantity.value, trade.entry_quantity)
    protection = runtime.store.get_protection_projection(case.key)
    case.assertEqual(protection.status, "confirmed_active")
    instrument_provider = runtime._instrument_provider
    instrument = instrument_provider(case.symbol.value)
    max_qty = position.quantity.value
    if split:
        max_qty = (max_qty // (2 * instrument.quantity_step)) * instrument.quantity_step
        case.assertGreater(max_qty, Decimal(0))
    def bounded_instrument(symbol):
        return replace(instrument_provider(symbol), max_market_order_quantity=max_qty)

    request = CloseAllCommandRequest(ClientActionId("partial-then-close-all-" + direction.lower()))
    evidence = {case.symbol.value: book}
    # Instrument limit changes only inside this isolated fixture. The native
    # Close All loop must use its normal chunking and protection ownership.
    with patch.object(runtime, "_instrument_provider", side_effect=bounded_instrument):
        result = runtime.robot_close_all(request, evidence=evidence)
    case.assertEqual(len(result.results), 1)
    case.assertEqual(result.results[0].status, CommandResultStatus.COMPLETED)
    final = runtime.store.get_robot_trade(case.trade_id)
    fills = runtime.store.load_executions_for_symbol(case.account, case.symbol)
    case.assertEqual(final.exit_reason, "MANUAL")
    case.assertEqual(runtime.store.get_position_projection(case.key).quantity.value, Decimal(0))
    if split:
        case.assertGreater(len(fills), 3)
    else:
        case.assertEqual(len(fills), 3)
    # Equal PAPER millisecond timestamps are sorted by exec_id, not by
    # causal order. Identify new residual executions by immutable keys.
    previous_keys = {f.dedup_key for f in before}
    case.assertTrue(previous_keys <= {f.dedup_key for f in fills})
    residual = tuple(f for f in fills if f.dedup_key not in previous_keys)
    exits = (before[1], *residual)
    case.assertEqual(sum((f.quantity.value for f in exits), Decimal(0)), trade.entry_quantity)
    case.assertEqual(sum((f.quantity.value for f in residual), Decimal(0)), position.quantity.value)
    sign = Decimal(1) if direction == "LONG" else Decimal(-1)
    gross = sum((sign * f.quantity.value * (f.price.value - trade.average_entry)
                 for f in exits), Decimal(0))
    fees = sum((f.fee for f in fills), Decimal(0))
    case.assertEqual(final.realized_pnl_usdt, gross)
    case.assertEqual(final.fees_costs_usdt, fees)
    case.assertEqual(final.realized_pnl_pct,
                     (gross - fees) / (trade.entry_quantity * trade.average_entry) * 100)
    case.assertEqual(final.exit_price,
                     sum((f.quantity.value * f.price.value for f in exits), Decimal(0))
                     / trade.entry_quantity)
    case.assertEqual(runtime.store.get_position_projection(case.key).side.value, "Flat")
    runtime.robot_close_all(request, evidence=evidence)
    case.assertEqual(runtime.store.load_executions_for_symbol(case.account, case.symbol), fills)
    # The owner's manual residual chunks must remain manual even though the
    # earlier autonomous partial belongs to the Robot.
    _assert_historical_autonomous_exit_keys(case, (before[1].dedup_key,))


def _assert_paired_native_exit_economics(case, direction):
    """Same frozen synthetic lot; independent PAPER baseline STOP/TAKE vs exit.

    This is scenario sensitivity, NOT a causal historical backtest or a
    production CATAPULT_FULL dispatch. No market/venue receipts are implied.
    """
    import sqlite3

    from terminal.api.models import ClientActionId, CloseAllCommandRequest
    from tests.test_robot_paper_acceptance import _event_book
    from tests.test_terminal_paper_runtime import (
        MutableBookProvider, _runtime_with_provider,
    )

    original = case.runtime.store.get_robot_trade(case.trade_id)
    original_position = case.runtime.store.get_position_projection(case.key)
    entry_fills = case.runtime.store.load_executions_for_symbol(
        case.account, case.symbol,
    )
    case.assertEqual(len(entry_fills), 1)
    case.assertIsNone(original.exit_time_ms)
    case.assertGreater(original_position.quantity.value, Decimal("0"))

    # Fixed, synthetic hypothetical price paths. Each restored fork starts
    # with exactly the same entry fill, original stop, take, and coverage.
    branch_prices = {
        "STOP": (
            (Decimal("63999.5"), Decimal("64000"))
            if direction == "LONG" else
            (Decimal("64500"), Decimal("64500.5"))
        ),
        "TAKE": (
            (Decimal("65300"), Decimal("65300.5"))
            if direction == "LONG" else
            (Decimal("63399.5"), Decimal("63400"))
        ),
    }
    results = {}
    with tempfile.TemporaryDirectory() as folder:
        for leg, (bid, ask) in branch_prices.items():
            db = Path(folder) / (leg.lower() + ".sqlite3")
            # SQLite's online backup captures a consistent pre-exit snapshot;
            # simple filesystem copying would miss uncheckpointed WAL writes.
            with sqlite3.connect(case.db) as src, sqlite3.connect(db) as dst:
                src.backup(dst)
            live_book = _crossing_book(case.symbol.value, bid=bid, ask=ask)
            provider = MutableBookProvider(case.symbol.value, live_book)
            fork = _runtime_with_provider(db, provider)
            try:
                before_fills = fork.store.load_executions_for_symbol(
                    case.account, case.symbol,
                )
                case.assertEqual(before_fills, entry_fills)
                frozen = fork.store.get_robot_trade(case.trade_id)
                case.assertEqual(frozen.stop_price, original.stop_price)
                case.assertEqual(frozen.take_price, original.take_price)
                crossing = _event_book(
                    case.symbol.value, bid=bid, ask=ask,
                )
                outcome = fork.evaluate_robot_protection_crossing(
                    case.symbol.value, crossing,
                    event_id="paired-" + direction + "-" + leg,
                    received_at_ms=crossing.received_at_ms,
                )
                case.assertIsNotNone(outcome)
                case.assertEqual(outcome.status, "RESOLVED")
                case.assertEqual(outcome.winning_leg, leg)
                final = fork.store.get_robot_trade(case.trade_id)
                case.assertEqual(final.exit_reason, leg)
                case.assertIsNotNone(final.exit_time_ms)
                after = fork.store.get_position_projection(case.key)
                case.assertEqual(after.quantity.value, Decimal("0"))
                case.assertEqual(after.side.value, "Flat")
                fills = fork.store.load_executions_for_symbol(
                    case.account, case.symbol,
                )
                case.assertEqual(len(fills), 2)
                case.assertEqual(fills[1].quantity.value,
                                 original_position.quantity.value)
                total_fees = sum((x.fee for x in fills), Decimal("0"))
                case.assertEqual(final.fees_costs_usdt, total_fees)
                case.assertGreater(final.fees_costs_usdt, Decimal("0"))
                results[leg] = final.realized_pnl_usdt - total_fees
            finally:
                fork.close()

    # The owner's existing TEST-ONLY manual close simulates a hypothetical
    # immediate liquidation. Never turn the research preview into an order.
    request = CloseAllCommandRequest(
        ClientActionId("paired-explicit-owner-close-" + direction.lower()),
    )
    closed = case.runtime.robot_close_all(request)
    case.assertEqual(len(closed.results), 1)
    case.assertEqual(closed.results[0].status, CommandResultStatus.COMPLETED)
    final = case.runtime.store.get_robot_trade(case.trade_id)
    case.assertEqual(final.exit_reason, "MANUAL")
    case.assertIsNotNone(final.exit_time_ms)
    position = case.runtime.store.get_position_projection(case.key)
    case.assertEqual(position.quantity.value, Decimal("0"))
    case.assertEqual(position.side.value, "Flat")
    fills = case.runtime.store.load_executions_for_symbol(
        case.account, case.symbol,
    )
    case.assertEqual(len(fills), 2)
    total_fees = sum((x.fee for x in fills), Decimal("0"))
    case.assertEqual(final.fees_costs_usdt, total_fees)
    results["EARLY_EXIT"] = final.realized_pnl_usdt - total_fees

    # The same early exit helps if price subsequently hits STOP, but loses
    # the potential upside if the original untouched TAKE would have filled.
    case.assertLess(results["STOP"], results["EARLY_EXIT"])
    case.assertLess(results["EARLY_EXIT"], results["TAKE"])
    case.assertEqual(
        len(case.runtime.store.load_executions_for_symbol(
            case.account, case.symbol,
        )), 2,
    )


class RobotBePartialOwnerPaperTests(unittest.TestCase):
    fixture_stop = Decimal("64000")
    fixture_take = Decimal("65300")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "be.sqlite3"
        self.runtime = _runtime(self.db)
        self.addCleanup(self.runtime.close)
        self.account = TradingAccountId("paper")
        self.symbol = Symbol("BTCUSDT")
        self.candidate_id = "wedge-be-owner"
        self.trade_id = "robot-trade-wedge-be-owner"
        now_ms = int(time.time() * 1000)
        self.minute = (now_ms // 60000 - 2) * 60000
        # Entry fill is a past, immutable source-time execution; the later
        # closed M1 bar is available before the current fresh execution book.
        self.runtime._limit_executor.clock_ms = lambda: self.minute + 30000
        _open_robot_position_with_confirmed_protection(
            self.runtime, symbol=self.symbol.value,
            entry_price=Decimal("64250.5"), stop_price=self.fixture_stop,
            take_price=self.fixture_take, trade_id=self.trade_id,
            candidate_id=self.candidate_id,
        )
        candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
        fills = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(fills), 1)
        execution = {"limit_order_id": fills[0].order_id.value}
        self.runtime.store.save_robot_candidate_state(
            self.candidate_id, status="OPEN",
            robot_state={"phase": "OPEN", "direction": "LONG", "execution": execution},
            expected_revision=candidate.state_revision,
            updated_at_ms=int(time.time() * 1000),
        )
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="READY")
        self.key = PositionKey(self.account, Category.LINEAR, self.symbol, 0)
        self.initial = self.runtime.store.get_position_projection(self.key).quantity.value
        self.book = _crossing_book(self.symbol.value, bid="64800", ask="64800.5")

    def run_partial(self, **overrides):
        kwargs = dict(
            candle_open_ms=self.minute + 60000,
            candle_end_ms=self.minute + 120000,
            candle_high=Decimal("64800"), candle_low=Decimal("64600"),
            book=self.book,
        )
        kwargs.update(overrides)
        return self.runtime._robot_wedge_be_partial_once(self.candidate_id, **kwargs)

    def _fade_receipt(self, *, direction="LONG"):
        """Bound original OPEN trade and two fully AFTER-entry M1 windows."""
        from robot_entry_flow_evidence import CandidateBoundFlowEvidence, FlowTransition

        candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
        close_ms = self.minute + 180_000
        impact = FlowTransition(
            known_at_ms=close_ms + 2_000,
            current_delta_fraction=Decimal("0.24" if direction == "LONG" else "-0.24"),
            current_price_change_bps=Decimal("3" if direction == "LONG" else "-3"),
            buy_wave_accelerating=False, sell_wave_accelerating=False,
            buy_impact_fading=direction == "LONG",
            sell_impact_fading=direction == "SHORT",
            bid_refill_observed=None, ask_refill_observed=None,
            buy_absorption_candidate=None, sell_absorption_candidate=None,
        )
        return CandidateBoundFlowEvidence(
            candidate_id=self.candidate_id, state_revision=candidate.state_revision,
            symbol=self.symbol.value, direction=direction,
            source_kind="BYBIT_TRIPLE_CLOSED_M1_CERTIFIED",
            closed_at_ms=close_ms, decision_ms=close_ms + 2_000,
            print_facts_sha256="b" * 64,
            source_complete=True, receipt_cutoff_proven=True,
            transport_generation_proven=True, transition=impact,
        )

    def _catapult_case(self):
        from dataclasses import replace
        from robot_protection import WedgeCatapultObservation
        receipt = self._fade_receipt()
        receipt = replace(receipt, transition=replace(
            receipt.transition, sell_wave_accelerating=True, buy_impact_fading=False,
        ))
        clock_ms = receipt.closed_at_ms + 5_000
        candle = {"time_ms": receipt.closed_at_ms - 60_000,
                  "high": Decimal("64200"), "low": Decimal("64100")}
        self.runtime._impulse_fade_paper_enabled = True
        self.runtime._wedge_be_auto_paper_enabled = True
        # The existing helper's immutable snapshot intentionally contains no
        # geometry. The pure observation tests cover real frozen boundaries;
        # here inject only a typed decision, exercise actual owner/executor.
        def decision(candidate, flow, bar, book, **facts):
            self.assertEqual(candidate.candidate_id, self.candidate_id)
            self.assertEqual(facts["remaining_quantity"], self.initial)
            self.assertEqual(facts["active_stop"], Decimal("64000"))
            self.assertEqual(facts["active_take"], Decimal("65300"))
            self.assertEqual(flow, receipt)
            self.assertEqual(bar, candle)
            return WedgeCatapultObservation(
                candidate.candidate_id, candidate.state_revision, flow.closed_at_ms,
                book.received_at_ms, flow.print_facts_sha256,
                self.initial, book.bids[0].price.value, Decimal("-1"),
            )
        return receipt, clock_ms, candle, decision

    def test_catapult_v26_migration_preserves_historical_trade_and_protection(self):
        import sqlite3
        from terminal.persistence.schema import (
            SCHEMA_STATEMENTS, SCHEMA_V27_MIGRATION_STATEMENTS,
        )
        from terminal.persistence.sqlite_store import SQLiteStore

        # Isolated fixture only: construct the exact old schema, populate a
        # historical closed trade and its dependent protection obligation.
        with sqlite3.connect(":memory:", isolation_level=None) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            for statement in SCHEMA_STATEMENTS[:-len(SCHEMA_V27_MIGRATION_STATEMENTS)]:
                conn.execute(statement)
            conn.execute("PRAGMA user_version=26")
            conn.execute(
                "INSERT INTO robot_candidates VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("historical", "paper", "BTCUSDT", "CLOSED", "{}", "a"*64,
                 "{}", 1, 1000, 4000),
            )
            conn.execute(
                """INSERT INTO robot_trades (
                    trade_id,trading_account_id,candidate_id,symbol,direction,pattern,
                    source_timeframe,signal_time_ms,entry_time_ms,entry_path,actual_wv,
                    average_entry,stop_price,take_price,exit_time_ms,exit_price,exit_reason,
                    realized_pnl_usdt,realized_pnl_pct,fees_costs_usdt,version,created_at_ms,
                    updated_at_ms,entry_quantity,entry_position_version
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("historical-trade","paper","historical","BTCUSDT","LONG","Falling Wedge",
                 "1",1000,2000,"LIMIT","0.8","100","99","104",3000,"99","STOP",
                 "-4","-1.1","0.4",2,2000,3000,"4",7),
            )
            conn.execute(
                """INSERT INTO paper_protection_obligations (
                    obligation_id,trade_id,trading_account_id,symbol,protection_version,
                    winning_leg,trigger_price,observed_exit_price,observed_quantity,
                    market_event_id,source_received_at_ms,latched_at_ms,order_id,exec_id,
                    status,version,updated_at_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("historical-obligation","historical-trade","paper","BTCUSDT",1,
                 "STOP","99","99","4","event",3000,3000,"order","exec","RESOLVED",3,3000),
            )
            tables = ("robot_candidates", "robot_trades", "paper_protection_obligations")
            before = {name: conn.execute("SELECT * FROM " + name).fetchall() for name in tables}
            SQLiteStore._initialize_or_validate_schema(conn)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 27)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(before, {name: conn.execute("SELECT * FROM " + name).fetchall() for name in tables})
            SQLiteStore._initialize_or_validate_schema(conn)
            self.assertEqual(before, {name: conn.execute("SELECT * FROM " + name).fetchall() for name in tables})

    def test_remainder_catapult_backend_configuration_is_independent_default_off(self):
        from terminal.runtime.paper_http_server import (
            wedge_remainder_catapult_paper_enabled, create_configured_paper_runtime,
        )
        from terminal.market_data.pattern_flow_observer import (
            PATTERN_FLOW_PAPER_OPT_IN, IMPULSE_EARLY_PAPER_OPT_IN,
        )
        from unittest.mock import patch, MagicMock

        key = "BYBITSCANNER_ROBOT_WEDGE_REMAINDER_CATAPULT_PAPER_AUTO"
        source = {PATTERN_FLOW_PAPER_OPT_IN: "1", IMPULSE_EARLY_PAPER_OPT_IN: "1"}
        for env in ({}, source, {key: "1"}, source | {key: "true"},
                    source | {key: "0"}, {key: "1", PATTERN_FLOW_PAPER_OPT_IN: "1"}):
            self.assertFalse(wedge_remainder_catapult_paper_enabled(env))
        self.assertTrue(wedge_remainder_catapult_paper_enabled(source | {key: "1"}))
        factories = dict(
            credential_store_factory=MagicMock(), account_validator_factory=MagicMock(),
            live_account_store_factory=MagicMock(),
            active_account_preference_store_factory=MagicMock(),
            mode_account_preference_store_factory=MagicMock(),
        )
        with patch("terminal.runtime.paper_http_server.PaperRuntime") as owner:
            for enabled in (False, True):
                create_configured_paper_runtime(
                    self.db, book_provider=MagicMock(), instrument_snapshot=MagicMock(),
                    instrument_provider=MagicMock(), **factories,
                    wedge_remainder_catapult_paper_enabled=enabled,
                )
                self.assertIs(owner.call_args.kwargs["wedge_remainder_catapult_paper_enabled"], enabled)

    def test_long_remainder_catapult_exact_actual_fills_and_historical_proof(self):
        _assert_remainder_catapult(self, "LONG")

    def test_unknown_remainder_catapult_preserves_native_stop(self):
        _assert_remainder_catapult(self, "LONG", unknown=True)

    def test_catapult_real_paper_full_close_exact_fees_and_reason(self):
        from unittest.mock import patch
        receipt, clock_ms, candle, decision = self._catapult_case()
        with patch("time.time", return_value=clock_ms / 1000), patch(
            "robot_protection.observe_wedge_catapult", side_effect=decision,
        ):
            book = _crossing_book(self.symbol.value, bid="64150", ask="64150.5")
            result = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=candle,
                book=book, fade_receipt=receipt,
            )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        trade = self.runtime.store.get_robot_trade(self.trade_id)
        self.assertEqual(trade.exit_reason, "CATAPULT_FULL")
        self.assertEqual(self.runtime.store.get_position_projection(self.key).quantity.value, 0)
        fills = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(fills), 2)
        self.assertEqual(fills[-1].quantity.value, self.initial)
        self.assertEqual(trade.fees_costs_usdt, sum(f.fee for f in fills))
        self.assertEqual(trade.realized_pnl_usdt,
                         (fills[-1].price.value - trade.average_entry) * self.initial)

    def test_x2_observes_actual_settled_paper_catapult(self):
        self._assert_x2_observes_actual_paper_exit("CATAPULT_FULL")

    def test_x2_observes_actual_settled_paper_stop(self):
        self._assert_x2_observes_actual_paper_exit("STOP")

    def _assert_x2_observes_actual_paper_exit(self, exit_reason):
        # Reuse the isolated real owner fixture. Supply the immutable source
        # at candidate creation; never rewrite a persisted signal or mock
        # the historical closure proof, command, executions or economics.
        from unittest.mock import Mock, patch
        from tests.test_robot_breakout_monitor import _snapshot
        from scanner_geometry_cursor import build_scanner_geometry_cursor_anchor
        from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
        from terminal.persistence.sqlite_store import SQLiteStore
        from terminal.application.robot_manual_close_proof import (
            load_historical_robot_catapult_close,
        )

        case = RobotBePartialOwnerPaperTests(
            "test_catapult_real_paper_full_close_exact_fees_and_reason",
        )
        self.addCleanup(case.doCleanups)
        create = SQLiteStore.create_robot_candidate

        def create_with_native_source(store, **kwargs):
            if kwargs["candidate_id"] == case.candidate_id:
                snapshot = _snapshot(
                    symbol=case.symbol.value, apex_index=110,
                    reference_price=64250.5, start_width=1200,
                )
                snapshot["scanner_source_timeframe"] = "1"
                snapshot["geometry"]["start_index"] = 90
                snapshot["geometry"]["apex"]["price"] = 64000
                snapshot["geometry"]["upper_line"] = {"slope": -80, "intercept": 72800}
                snapshot["geometry"]["lower_line"] = {"slope": -20, "intercept": 66200}
                snapshot["scanner_geometry_cursor"] = build_scanner_geometry_cursor_anchor(
                    geometry_index=100, source_candle_time_ms=case.minute - 60000,
                    timeframe="1",
                )
                kwargs["signal_snapshot"] = snapshot
            return create(store, **kwargs)

        with patch.object(SQLiteStore, "create_robot_candidate", new=create_with_native_source):
            case.setUp()
        if exit_reason == "CATAPULT_FULL":
            receipt, clock_ms, candle, decision = case._catapult_case()
            # Synthetic typed decision; actual owner execution and settlement.
            with patch("time.time", return_value=clock_ms / 1000), patch(
                "robot_protection.observe_wedge_catapult", side_effect=decision,
            ):
                result = case.runtime._robot_wedge_be_auto_step(
                    case.candidate_id, symbol=case.symbol.value, candle=candle,
                    book=_crossing_book(case.symbol.value, bid="64150", ask="64150.5"),
                    fade_receipt=receipt,
                )
            self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        else:
            from tests.test_robot_paper_acceptance import _event_book

            clock_ms = case.minute + 185_000
            with patch("time.time", return_value=clock_ms / 1000):
                crossing = _event_book(case.symbol.value, bid=Decimal("63999.5"),
                                       ask=Decimal("64000"))
                result = case.runtime.evaluate_robot_protection_crossing(
                    case.symbol.value, crossing, event_id="x2-native-stop",
                    received_at_ms=crossing.received_at_ms,
                )
            self.assertIsNotNone(result)
            self.assertEqual(result.status, "RESOLVED")
            self.assertEqual(result.winning_leg, "STOP")
        store = case.runtime.store
        trade = store.get_robot_trade(case.trade_id)
        closed = store.get_robot_candidate(case.candidate_id)
        self.assertEqual(trade.exit_reason, exit_reason)
        self.assertEqual(closed.status, "CLOSED")
        self.assertEqual(closed.robot_state["wedge_monitoring"]["closed_trade_id"], trade.trade_id)
        self.assertEqual(closed.robot_state["wedge_monitoring"]["closed_exit_reason"], exit_reason)
        if exit_reason == "CATAPULT_FULL":
            self.assertIsNotNone(load_historical_robot_catapult_close(store, trade.trade_id))
        fills = store.load_executions_for_symbol(case.account, case.symbol)
        self.assertEqual(len(fills), 2)
        self.assertEqual(store.get_position_projection(case.key).quantity.value, 0)
        bars = tuple({
            "geometry_index": index, "closed": True, "timeframe": "1",
            "time_ms": case.minute - 60000 + (index - 100) * 60000,
            "high": 65451 if index == 105 else 64500,
            "low": 64100, "close": 64300,
        } for index in range(101, 106))
        self.assertGreater(bars[-1]["time_ms"], trade.exit_time_ms)
        fetch = Mock(return_value=bars)
        monitor = RobotBreakoutMonitor(
            lambda: SQLiteStore.open(case.db), case.account,
            get_closed_candle=lambda symbol: None,
            action_executor=Mock(),
            tick_size_provider=lambda symbol: Decimal("0.5"),
            clock_ms=lambda: clock_ms + 600000,
            get_wedge_observation_candles=fetch,
        )
        self.addCleanup(monitor.close)
        self.assertTrue(monitor._observe_one_expired_wedge())
        final = store.get_robot_candidate(case.candidate_id)
        self.assertEqual(final.status, "CLOSED")
        self.assertEqual(final.snapshot_sha256, closed.snapshot_sha256)
        self.assertEqual(final.robot_state["execution"], closed.robot_state["execution"])
        self.assertEqual(final.robot_state["wedge_monitoring"]["end_reason"], "WEDGE_POTENTIAL_REACHED")
        self.assertEqual(final.robot_state["wedge_monitoring"]["last_proven_index"], 105)
        self.assertEqual(store.get_robot_trade(case.trade_id), trade)
        self.assertEqual(store.load_executions_for_symbol(case.account, case.symbol), fills)
        self.assertEqual(store.get_position_projection(case.key).quantity.value, 0)
        self.assertFalse(monitor._observe_one_expired_wedge())
        fetch.assert_called_once()

    def test_historical_catapult_proof_reuses_exact_settled_economics(self):
        from dataclasses import replace
        from unittest.mock import patch
        from terminal.application.robot_manual_close_proof import (
            prove_historical_robot_catapult_close, prove_robot_catapult_close,
            load_historical_robot_catapult_close, robot_owned_entry_fees,
        )
        from terminal.domain.models import CommandId

        receipt, clock_ms, candle, decision = self._catapult_case()
        with patch("time.time", return_value=clock_ms / 1000), patch(
            "robot_protection.observe_wedge_catapult", side_effect=decision,
        ):
            book = _crossing_book(self.symbol.value, bid="64150", ask="64150.5")
            result = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=candle,
                book=book, fade_receipt=receipt,
            )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        store = self.runtime.store
        trade = store.get_robot_trade(self.trade_id)
        candidate = store.get_robot_candidate(self.candidate_id)
        intent = candidate.robot_state["execution"]["wedge_catapult_intent"]
        command = store.get_command(CommandId(intent["command_id"]))
        entry, exit_fill = store.load_executions_for_symbol(self.account, self.symbol)
        args = dict(trade=trade, candidate=candidate, command=command,
                    fill=exit_fill, entry_fees=entry.fee)
        proof = prove_historical_robot_catapult_close(**args)
        self.assertIsNotNone(proof)
        self.assertEqual(proof.realized_pnl_usdt, trade.realized_pnl_usdt)
        self.assertEqual(proof.fees_costs_usdt, trade.fees_costs_usdt)
        self.assertEqual(robot_owned_entry_fees(store, trade), entry.fee)
        self.assertEqual(load_historical_robot_catapult_close(store, trade.trade_id), proof)
        self.assertEqual(store.robot_symbol_quarantine_candidate_ids(self.account, self.symbol), ())
        self.assertNotIn(self.symbol.value, store.robot_account_quarantines(self.account))
        # A conflicting terminal receipt must not release the stored fence.
        with patch.object(store, "get_robot_trade", return_value=replace(
                trade, fees_costs_usdt=trade.fees_costs_usdt + 1)):
            self.assertEqual(store.robot_symbol_quarantine_candidate_ids(
                self.account, self.symbol), (self.candidate_id,))
        self.assertIsNone(load_historical_robot_catapult_close(store, "missing-trade"))
        _assert_historical_autonomous_exit_keys(self, (exit_fill.dedup_key,))
        from terminal.application.robot_manual_close_proof import load_historical_robot_wedge_exit_execution_keys
        with patch.object(store, "get_robot_candidate", return_value=replace(candidate, status="OPEN")):
            self.assertEqual(load_historical_robot_wedge_exit_execution_keys(store, self.trade_id), ())
        with patch.object(store, "get_position_projection", side_effect=AssertionError(
            "historical closure cannot depend on the current position",
        )):
            self.assertEqual(load_historical_robot_catapult_close(store, trade.trade_id), proof)
            self.assertEqual(store.robot_symbol_quarantine_candidate_ids(
                self.account, self.symbol), ())
            # Exercise the actual campaign cost reader against the same
            # committed trade and owned executions, with fixture membership
            # only. No mocked close proof or financial facts, no reservation.
            with store.robot_admission_transaction():
                spent, exit_ms, stop_exec, has_catapult = (
                    store._prove_closed_reentry_campaign_spend(
                        self.account,
                        {"symbol": self.symbol.value, "direction": trade.direction},
                        ({"candidate_id": self.candidate_id},),
                    )
                )
                self.assertEqual(spent, max(
                    Decimal("0"), sum(f.fee for f in (entry, exit_fill))
                    - (exit_fill.price.value - trade.average_entry) * self.initial,
                ))
                self.assertEqual(exit_ms, trade.exit_time_ms)
                self.assertIsNone(stop_exec)
                self.assertTrue(has_catapult)
        # Today's projection is not a historical input. The live finalizer
        # must still refuse an already closed trade even if currently FLAT.
        self.assertIsNone(prove_robot_catapult_close(
            **args, position=store.get_position_projection(self.key),
        ))
        for changed in (
            dict(trade=replace(trade, exit_reason="STOP")),
            dict(trade=replace(trade, realized_pnl_usdt=trade.realized_pnl_usdt + 1)),
            dict(trade=replace(trade, fees_costs_usdt=trade.fees_costs_usdt + 1)),
            dict(trade=replace(trade, exit_time_ms=trade.exit_time_ms + 1)),
            dict(candidate=replace(candidate, status="OPEN")),
            dict(candidate=replace(candidate, candidate_id="other-candidate")),
            dict(entry_fees=entry.fee + 1),
            dict(fill=entry),
            dict(command=None),
        ):
            with self.subTest(changed=list(changed)):
                self.assertIsNone(prove_historical_robot_catapult_close(
                    **{**args, **changed},
                ))
        self.assertEqual(store.get_robot_trade(self.trade_id), trade)
        self.assertEqual(store.get_robot_candidate(self.candidate_id), candidate)

    def test_catapult_unknown_restart_does_not_repeat_and_preserves_stop(self):
        from unittest.mock import patch
        from terminal.api.models import CommandResult
        receipt, clock_ms, candle, decision = self._catapult_case()
        unknown = CommandResult("catapult-unknown", CommandResultStatus.UNKNOWN,
                                "mutation_unknown", "unconfirmed", None, True)
        with patch("time.time", return_value=clock_ms / 1000), patch(
            "robot_protection.observe_wedge_catapult", side_effect=decision,
        ), patch.object(self.runtime._robot_api, "full_close", return_value=unknown) as send:
            book = _crossing_book(self.symbol.value, bid="64150", ask="64150.5")
            result = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=candle,
                book=book, fade_receipt=receipt,
            )
            self.assertEqual(result.status, CommandResultStatus.UNKNOWN)
            self.assertEqual(send.call_count, 1)
        intent = self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"]["wedge_catapult_intent"]
        self.assertEqual(self.runtime.store.get_robot_runtime_state(self.account).recovery_status,
                         "RECONCILIATION_REQUIRED")
        self.runtime.close()
        reopened = _runtime(self.db)
        self.addCleanup(reopened.close)
        reopened._wedge_be_auto_paper_enabled = True
        with patch.object(reopened._robot_api, "full_close", side_effect=AssertionError("no repeat")) as send:
            result = reopened._robot_catapult_recovery_without_book(self.candidate_id, self.symbol.value)
            self.assertEqual(result.status, CommandResultStatus.UNKNOWN)
            self.assertEqual(send.call_count, 0)
        self.assertEqual(reopened.store.get_robot_candidate(self.candidate_id).robot_state["execution"]["wedge_catapult_intent"], intent)
        self.assertEqual(reopened.store.get_protection_projection(self.key).stop_loss, self.fixture_stop)
        self.assertEqual(reopened.store.get_protection_projection(self.key).take_profit, self.fixture_take)
        self.assertEqual(len(reopened.store.load_executions_for_symbol(self.account, self.symbol)), 1)
        from terminal.api.models import ClientActionId, CloseAllCommandRequest
        # Continue the simulated clock after the durable UNKNOWN fence.
        # Returning to real wall time here can predate the synthetic close.
        with patch("time.time", return_value=(clock_ms + 1000) / 1000), patch.object(
            reopened._robot_api, "full_close",
            side_effect=AssertionError("competing Market close"),
        ) as send:
            response = reopened.robot_close_all(CloseAllCommandRequest(
                ClientActionId("catapult-unresolved-close-all"),
            ))
            self.assertEqual(send.call_count, 0)
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].reason_code, "robot_close_work_inflight")
        self.assertEqual(reopened.store.get_protection_projection(self.key).stop_loss, self.fixture_stop)
        self.assertEqual(len(reopened.store.load_executions_for_symbol(self.account, self.symbol)), 1)

        # The persisted UNKNOWN close also fences its exact symbol;
        # the existing global REQUIRED gate remains in force.
        with self.subTest("exact symbol quarantine after restart"):
            self.assertIn(
                self.candidate_id,
                reopened.store.robot_symbol_quarantine_candidate_ids(
                    self.account, self.symbol,
                ),
            )
        with self.subTest("account listing agrees with local quarantine"):
            self.assertIn(
                self.candidate_id,
                reopened.store.robot_account_quarantines(self.account).get(
                    self.symbol.value, (),
                ),
            )
        peer = Symbol("ETHUSDT" if self.symbol.value != "ETHUSDT" else "BTCUSDT")
        self.assertEqual(reopened.store.robot_symbol_quarantine_candidate_ids(
            self.account, peer), ())

    def test_dynamic_fade_uses_same_reduce_only_owner_and_tightens_stop_after_fill(self):
        from unittest.mock import patch

        receipt = self._fade_receipt()
        clock_ms = receipt.closed_at_ms + 5_000
        self.runtime._impulse_fade_paper_enabled = True
        self.runtime._wedge_be_auto_paper_enabled = True
        before = len(self.runtime.store.load_executions())
        with patch("time.time", return_value=clock_ms / 1000):
            book = _crossing_book(self.symbol.value, bid="64700", ask="64700.5")
            result = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=book, fade_receipt=receipt,
            )
            self.assertEqual(result.status, CommandResultStatus.COMPLETED)
            self.assertEqual(len(self.runtime.store.load_executions()), before + 1)
            candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
            execution = candidate.robot_state["execution"]
            self.assertTrue(execution["wedge_be_partial_intent"]["reduce_only_required"])
            self.assertEqual(
                execution["wedge_be_fade_source"]["source_sha256"],
                receipt.print_facts_sha256,
            )
            self.assertLess(book.bids[0].price.value, Decimal("64751.5"))
            remaining = self.runtime.store.get_position_projection(self.key)
            self.assertGreater(remaining.quantity.value, Decimal(0))
            self.assertLess(remaining.quantity.value, self.initial)
            self.assertEqual(
                self.runtime.store.get_protection_projection(self.key).stop_loss,
                Decimal("64000"),
            )
            recovered = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None, book=book,
            )
            self.assertEqual(recovered.status, CommandResultStatus.COMPLETED)
            protected = self.runtime.store.get_protection_projection(self.key)
            self.assertGreater(protected.stop_loss, Decimal("64000"))
            self.assertLess(protected.stop_loss, book.bids[0].price.value)
            self.assertEqual(protected.take_profit, Decimal("65300"))
            self.assertEqual(len(self.runtime.store.load_executions()), before + 1)
            repeated = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=book, fade_receipt=receipt,
            )
            self.assertEqual(repeated.status, CommandResultStatus.COMPLETED)
            self.assertEqual(len(self.runtime.store.load_executions()), before + 1)

        from tests.test_robot_paper_acceptance import _event_book
        from terminal.application.robot_breakeven_evidence import read_wedge_breakeven_evidence
        from terminal.diary.scoped_statistics_reporter import load_paper_source_snapshot

        # The public receipt is deliberately ordinary +2R only; the journal
        # must nevertheless preserve the actual applied fee-aware STOP.
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")
        with patch("time.time", return_value=(clock_ms + 1000) / 1000):
            crossing = _event_book(
                self.symbol.value, bid=protected.stop_loss - Decimal("0.5"),
                ask=protected.stop_loss,
            )
            result = self.runtime.evaluate_robot_protection_crossing(
                self.symbol.value, crossing, event_id="fade-then-native-stop",
                received_at_ms=crossing.received_at_ms,
            )
        self.assertEqual(result.status, "RESOLVED")
        trade = self.runtime.store.get_robot_trade(self.trade_id)
        self.assertEqual(trade.exit_reason, "STOP")
        fills = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(fills), before + 2)
        snapshot = load_paper_source_snapshot(self.db.resolve(), include_wedge_evidence=True)
        self.assertEqual(snapshot.robot_partial_reasons[fills[1].dedup_key], "IMPULSE_FADE")
        proof = snapshot.robot_be_stops[fills[1].dedup_key]
        self.assertEqual(proof["partial_execution_id"], fills[1].dedup_key.exec_id.value)
        self.assertEqual(Decimal(proof["previous_stop"]), self.fixture_stop)
        self.assertEqual(Decimal(proof["stop_price"]), protected.stop_loss)
        self.assertLessEqual(fills[1].exchange_timestamp_ms, proof["occurred_at_ms"])
        self.assertLessEqual(proof["occurred_at_ms"], trade.exit_time_ms)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")

    def test_fade_partial_then_manual_close_all(self):
        from unittest.mock import patch

        receipt = self._fade_receipt()
        self.runtime._impulse_fade_paper_enabled = True
        self.runtime._wedge_be_auto_paper_enabled = True
        with patch("time.time", return_value=(receipt.closed_at_ms + 5000) / 1000):
            book = _crossing_book(self.symbol.value, bid="64700", ask="64700.5")
            result = self.runtime._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=book, fade_receipt=receipt,
            )
            self.assertEqual(result.status, CommandResultStatus.COMPLETED)
            self.assertIn("wedge_be_fade_source", self.runtime.store.get_robot_candidate(
                self.candidate_id,
            ).robot_state["execution"])
            _assert_partial_then_close_all(self, "LONG", book=book)

    def test_dynamic_fade_rejects_unprofitable_or_insufficient_depth_before_intent(self):
        from dataclasses import replace
        from unittest.mock import patch
        from terminal.domain.models import Price, Quantity
        from terminal.market_data.models import PriceLevel

        receipt = self._fade_receipt()
        clock_ms = receipt.closed_at_ms + 5_000
        self.runtime._impulse_fade_paper_enabled = True
        self.runtime._wedge_be_auto_paper_enabled = True
        before = len(self.runtime.store.load_executions())
        step = self.runtime._instrument_provider(self.symbol.value).quantity_step
        partial = (
            self.initial * Decimal("0.25") / step
        ).to_integral_value(rounding="ROUND_FLOOR") * step
        tiny_best = PriceLevel(Price(Decimal("64700")), Quantity(partial / 10))
        loss_level = PriceLevel(Price(Decimal("64100")), Quantity(partial))
        with patch("time.time", return_value=clock_ms / 1000):
            book = _crossing_book(self.symbol.value, bid="64700", ask="64700.5")
            for bids in ((tiny_best,), (tiny_best, loss_level)):
                with self.subTest(depth=len(bids)):
                    thin = replace(book, bids=bids, available_depth=len(bids))
                    result = self.runtime._robot_wedge_be_auto_step(
                        self.candidate_id, symbol=self.symbol.value, candle=None,
                        book=thin, fade_receipt=receipt,
                    )
                    self.assertEqual(result.status, CommandResultStatus.BLOCKED)
                    self.assertEqual(result.reason_code, "be_fade_unproven")
                    self.assertEqual(len(self.runtime.store.load_executions()), before)
                    candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
                    self.assertNotIn("wedge_be_partial_intent", candidate.robot_state["execution"])
                    protection = self.runtime.store.get_protection_projection(self.key)
                    self.assertEqual(protection.stop_loss, Decimal("64000"))
                    self.assertEqual(protection.take_profit, Decimal("65300"))

    def test_monitor_routes_fade_to_real_owner_without_old_m1_trigger(self):
        from unittest.mock import patch

        receipt = self._fade_receipt()
        clock_ms = receipt.closed_at_ms + 5_000
        self.runtime._impulse_fade_paper_enabled = True
        monitor = self._enable_auto()
        monitor._impulse_fade_paper_enabled = True
        monitor._get_pattern_flow_evidence = lambda _record: receipt
        monitor._get_closed_candle = lambda _symbol: (_ for _ in ()).throw(
            AssertionError("dynamic fade must not need old +2R candle")
        )
        original_execs = len(self.runtime.store.load_executions())
        with patch("time.time", return_value=clock_ms / 1000):
            with patch.object(self.runtime, "_streamed_book", side_effect=lambda _s:
                              _crossing_book(self.symbol.value, bid="64700", ask="64700.5")):
                self.assertEqual(monitor.tick(), (self.candidate_id,))
                self.assertEqual(
                    len(self.runtime.store.load_executions()), original_execs + 1,
                )
                self.assertEqual(
                    self.runtime.store.get_protection_projection(self.key).stop_loss,
                    Decimal("64000"),
                )
                self.assertEqual(monitor.tick(), (self.candidate_id,))
                stop = self.runtime.store.get_protection_projection(self.key).stop_loss
                self.assertGreater(stop, Decimal("64000"))
                self.assertLess(stop, Decimal("64700"))
                self.assertEqual(monitor.tick(), (self.candidate_id,))
        self.assertEqual(len(self.runtime.store.load_executions()), original_execs + 1)

    def test_unqualified_fade_does_not_mask_original_plus_two_r(self):
        from dataclasses import replace
        from unittest.mock import patch

        receipt = self._fade_receipt()
        receipt = replace(receipt, transition=replace(
            receipt.transition, buy_impact_fading=False,
        ))
        now_ms = receipt.closed_at_ms + 5_000
        self.runtime._impulse_fade_paper_enabled = True
        monitor = self._enable_auto()
        monitor._impulse_fade_paper_enabled = True
        monitor._get_pattern_flow_evidence = lambda _record: receipt
        before = len(self.runtime.store.load_executions())
        with patch("time.time", return_value=now_ms / 1000):
            with patch.object(self.runtime, "_streamed_book", side_effect=lambda _s:
                              _crossing_book(self.symbol.value, bid="64800", ask="64800.5")):
                self.assertEqual(monitor.tick(), (self.candidate_id,))
                self.assertEqual(len(self.runtime.store.load_executions()), before + 1)
                execution = self.runtime.store.get_robot_candidate(
                    self.candidate_id,
                ).robot_state["execution"]
                self.assertIn("wedge_be_partial_intent", execution)
                self.assertNotIn("wedge_be_fade_source", execution)

    def test_invalid_fade_without_legacy_bar_never_forces_partial(self):
        from dataclasses import replace
        from unittest.mock import patch

        receipt = self._fade_receipt()
        receipt = replace(receipt, source_complete=False)
        self.runtime._impulse_fade_paper_enabled = True
        monitor = self._enable_auto()
        monitor._impulse_fade_paper_enabled = True
        monitor._get_pattern_flow_evidence = lambda _record: receipt
        monitor._get_closed_candle = lambda _symbol: None
        before = len(self.runtime.store.load_executions())
        with patch("time.time", return_value=(receipt.closed_at_ms + 5_000) / 1000):
            with patch.object(self.runtime, "_streamed_book", side_effect=lambda _s:
                              _crossing_book(self.symbol.value, bid="64800", ask="64800.5")):
                self.assertEqual(monitor.tick(), ())
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        execution = self.runtime.store.get_robot_candidate(
            self.candidate_id,
        ).robot_state["execution"]
        self.assertNotIn("wedge_be_partial_intent", execution)

    def test_dynamic_fade_invalid_source_cannot_dispatch_or_disarm_stop(self):
        from dataclasses import replace
        from unittest.mock import patch

        self.runtime._impulse_fade_paper_enabled = True
        self.runtime._wedge_be_auto_paper_enabled = True
        receipt = self._fade_receipt()
        before = len(self.runtime.store.load_executions())
        with patch("time.time", return_value=(receipt.closed_at_ms + 5_000) / 1000):
            book = _crossing_book(self.symbol.value, bid="64700", ask="64700.5")
            for bad in (
                replace(receipt, source_complete=False),
                replace(receipt, candidate_id="foreign"),
                replace(receipt, state_revision=receipt.state_revision + 1),
                replace(receipt, transition=replace(
                    receipt.transition, buy_impact_fading=False,
                )),
            ):
                with self.subTest(candidate=bad.candidate_id, rev=bad.state_revision):
                    outcome = self.runtime._robot_wedge_be_auto_step(
                        self.candidate_id, symbol=self.symbol.value, candle=None,
                        book=book, fade_receipt=bad,
                    )
                    self.assertEqual(outcome.status, CommandResultStatus.BLOCKED)
                    self.assertEqual(len(self.runtime.store.load_executions()), before)
                    record = self.runtime.store.get_robot_candidate(self.candidate_id)
                    self.assertNotIn(
                        "wedge_be_partial_intent", record.robot_state["execution"],
                    )
                    projection = self.runtime.store.get_protection_projection(self.key)
                    self.assertEqual(projection.stop_loss, Decimal("64000"))

    def test_paired_native_paper_stop_vs_early_exit_vs_take_long(self):
        _assert_paired_native_exit_economics(self, "LONG")

    def test_synthetic_full_exit_preview_then_explicit_paper_owner_close_long(self):
        _assert_synthetic_catapult_preview_then_explicit_owner_close(self, "LONG")

    def _open_peer_for_obligation_test(self):
        peer = Symbol("ETHUSDT")
        peer_id = "wedge-be-peer"
        peer_trade = "robot-trade-wedge-be-peer"
        _open_robot_position_with_confirmed_protection(
            self.runtime, symbol=peer.value,
            entry_price=Decimal("64250.5"), stop_price=self.fixture_stop,
            take_price=self.fixture_take, trade_id=peer_trade, candidate_id=peer_id,
        )
        record = self.runtime.store.get_robot_candidate(peer_id)
        fills = self.runtime.store.load_executions_for_symbol(self.account, peer)
        self.assertEqual(len(fills), 1)
        self.runtime.store.save_robot_candidate_state(
            peer_id, status="OPEN",
            robot_state={"phase": "OPEN", "direction": "LONG",
                         "execution": {"limit_order_id": fills[0].order_id.value}},
            expected_revision=record.state_revision,
            updated_at_ms=int(time.time() * 1000),
        )
        return peer, peer_trade

    def _latch_peer_stop_without_depth(self, peer, peer_trade):
        from dataclasses import replace
        from terminal.domain.models import Quantity
        key = PositionKey(self.account, Category.LINEAR, peer, 0)
        position = self.runtime.store.get_position_projection(key)
        book = _crossing_book(peer.value, bid="63999.5", ask="64000")
        thin = replace(book, bids=(replace(book.bids[0],
                       quantity=Quantity(position.quantity.value / 10)),))
        result = self.runtime.evaluate_robot_protection_crossing(
            peer.value, thin, event_id="peer-stop-no-depth",
            received_at_ms=thin.received_at_ms,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "DISPATCHING")
        self.assertEqual(result.trade_id, peer_trade)
        self.assertEqual(self.runtime.store.get_position_projection(key), position)
        self.assertEqual(
            self.runtime.store.get_robot_runtime_state(self.account).recovery_status, "READY")
        return result

    def _assert_peer_stop_preserved_and_resumes(self, peer, obligation, *, expected_fills=2):
        self.assertEqual(
            self.runtime.store.get_paper_protection_obligation_for_trade(obligation.trade_id),
            obligation,
        )
        book = _crossing_book(peer.value, bid="63999.5", ask="64000")
        result = self.runtime.evaluate_robot_protection_crossing(
            peer.value, book, event_id="peer-stop-retry",
            received_at_ms=book.received_at_ms,
        )
        self.assertEqual(result.status, "RESOLVED")
        self.assertEqual(result.obligation_id, obligation.obligation_id)
        self.assertEqual(result.exec_id, obligation.exec_id)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, peer)), expected_fills)

    def test_peer_pending_stop_does_not_block_independent_partial(self):
        peer, peer_trade = self._open_peer_for_obligation_test()
        obligation = self._latch_peer_stop_without_depth(peer, peer_trade)
        before = self.runtime.store.get_position_projection(self.key)
        protection = self.runtime.store.get_protection_projection(self.key)
        result = self.run_partial(
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"))
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        after = self.runtime.store.get_position_projection(self.key)
        self.assertLess(after.quantity.value, before.quantity.value)
        self.assertGreater(after.quantity.value, Decimal(0))
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol)), 2)
        self._assert_peer_stop_preserved_and_resumes(peer, obligation)

    def test_peer_pending_stop_does_not_block_independent_be_amendment(self):
        peer, peer_trade = self._open_peer_for_obligation_test()
        self.assertEqual(self.run_partial(
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5")
        ).status, CommandResultStatus.COMPLETED)
        obligation = self._latch_peer_stop_without_depth(peer, peer_trade)
        position = self.runtime.store.get_position_projection(self.key)
        before = self.runtime.store.get_protection_projection(self.key)
        result = self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id,
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            worst_case_slippage_ticks=2,
        )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        after = self.runtime.store.get_protection_projection(self.key)
        self.assertGreater(after.stop_loss, before.stop_loss)
        self.assertEqual(after.take_profit, before.take_profit)
        self.assertEqual(self.runtime.store.get_position_projection(self.key), position)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol)), 2)
        self._assert_peer_stop_preserved_and_resumes(peer, obligation)

    def test_peer_pending_stop_does_not_block_independent_remainder_proof(self):
        # Explicit autonomous scope does not relax the default restart proof.
        from terminal.application.robot_trade_ledger import prove_wedge_partial_remainder

        peer, peer_trade = self._open_peer_for_obligation_test()
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id,
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            worst_case_slippage_ticks=2,
        ).status, CommandResultStatus.COMPLETED)
        store = self.runtime.store
        trade = store.get_robot_trade(self.trade_id)
        position = store.get_position_projection(self.key)
        protection = store.get_protection_projection(self.key)
        tick_size = self.runtime._instrument_provider(self.symbol.value).tick_size

        def prove(*, autonomous=False):
            return prove_wedge_partial_remainder(
                store, trade, store.get_position_projection(self.key),
                store.get_protection_projection(self.key), tick_size=tick_size,
                autonomous_symbol_scope=autonomous,
            )

        expected = prove()
        obligation = self._latch_peer_stop_without_depth(peer, peer_trade)
        with self.assertRaisesRegex(RuntimeError, "exclusive ownership not proven"):
            prove()
        with self.subTest("peer obligation must not veto exact protected remainder"):
            try:
                observed = prove(autonomous=True)
            except RuntimeError as error:
                self.fail(f"Independent remainder proof blocked by peer STOP: {error}")
            self.assertEqual(observed, expected)
        self.assertEqual(store.get_position_projection(self.key), position)
        self.assertEqual(store.get_protection_projection(self.key), protection)
        self.assertEqual(len(store.load_executions_for_symbol(
            self.account, self.symbol)), 2)
        self._assert_peer_stop_preserved_and_resumes(peer, obligation)
        self.assertEqual(prove(), expected)

    def test_peer_pending_stop_does_not_block_autonomous_remainder_catapult(self):
        _assert_remainder_catapult(self, "LONG", peer_pending=True)

    def test_own_pending_stop_still_blocks_autonomous_remainder_proof(self):
        from terminal.application.robot_trade_ledger import prove_wedge_partial_remainder

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id,
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            worst_case_slippage_ticks=2,
        ).status, CommandResultStatus.COMPLETED)
        store = self.runtime.store
        trade = store.get_robot_trade(self.trade_id)
        position = store.get_position_projection(self.key)
        protection = store.get_protection_projection(self.key)
        kwargs = dict(tick_size=self.runtime._instrument_provider(self.symbol.value).tick_size,
                      autonomous_symbol_scope=True)
        prove_wedge_partial_remainder(store, trade, position, protection, **kwargs)
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaisesRegex(RuntimeError, "requires READY"):
            prove_wedge_partial_remainder(store, trade, position, protection, **kwargs)
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="READY")
        obligation = self._latch_peer_stop_without_depth(self.symbol, self.trade_id)
        with self.assertRaises(RuntimeError):
            prove_wedge_partial_remainder(store, trade, position, protection, **kwargs)
        self.assertEqual(store.get_position_projection(self.key), position)
        self.assertEqual(store.get_protection_projection(self.key), protection)
        self.assertEqual(len(store.load_executions_for_symbol(self.account, self.symbol)), 2)
        self._assert_peer_stop_preserved_and_resumes(self.symbol, obligation, expected_fills=3)

    def test_own_pending_stop_still_blocks_partial(self):
        obligation = self._latch_peer_stop_without_depth(self.symbol, self.trade_id)
        position = self.runtime.store.get_position_projection(self.key)
        protection = self.runtime.store.get_protection_projection(self.key)
        with self.assertRaisesRegex(RuntimeError, "BE active LIMIT, obligation or unresolved command"):
            self.run_partial(book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"))
        self.assertEqual(self.runtime.store.get_position_projection(self.key), position)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)
        self.assertNotIn("wedge_be_partial_intent",
                         self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"])
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 1)
        self._assert_peer_stop_preserved_and_resumes(self.symbol, obligation)

    def test_own_pending_stop_still_blocks_be_amendment(self):
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        obligation = self._latch_peer_stop_without_depth(self.symbol, self.trade_id)
        position = self.runtime.store.get_position_projection(self.key)
        protection = self.runtime.store.get_protection_projection(self.key)
        with self.assertRaisesRegex(RuntimeError, "BE remainder or live protection unproven"):
            self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id,
                book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
        self.assertEqual(self.runtime.store.get_position_projection(self.key), position)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)
        self.assertNotIn("wedge_be_stop_intent",
                         self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"])
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 2)
        self.assertEqual(self.runtime.store.get_paper_protection_obligation_for_trade(self.trade_id),
                         obligation)
        book = _crossing_book(self.symbol.value, bid="63999.5", ask="64000")
        result = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, book, event_id="own-stop-retry",
            received_at_ms=book.received_at_ms,
        )
        self.assertEqual(result.status, "RESOLVED")
        self.assertEqual(result.exec_id, obligation.exec_id)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 3)

    def test_global_required_still_blocks_both_be_actions(self):
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        before = self.runtime.store.get_robot_candidate(self.candidate_id)
        with self.assertRaisesRegex(RuntimeError, "BE Robot not READY"):
            self.run_partial()
        self.assertEqual(self.runtime.store.get_robot_candidate(self.candidate_id), before)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 1)
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="READY")
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        before = self.runtime.store.get_robot_candidate(self.candidate_id)
        protection = self.runtime.store.get_protection_projection(self.key)
        with self.assertRaisesRegex(RuntimeError, "BE STOP mutation requires READY PAPER Robot"):
            self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id,
                book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
        self.assertEqual(self.runtime.store.get_robot_candidate(self.candidate_id), before)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 2)

    def test_two_r_long_unprofitable_depth_blocks_before_intent(self):
        _assert_two_r_unprofitable_depth_does_not_dispatch(
            self, "LONG", self.book, lambda book: self.run_partial(book=book),
        )

    def test_exact_reduce_only_partial_preserves_stop_take_and_trade(self):
        initial = len(self.runtime.store.load_executions())
        result = self.run_partial()
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        after = self.runtime.store.get_position_projection(self.key)
        instrument = self.runtime._instrument_provider(self.symbol.value)
        partial = (
            self.initial * Decimal("0.25") / instrument.quantity_step
        ).to_integral_value(rounding="ROUND_FLOOR") * instrument.quantity_step
        self.assertEqual(after.quantity.value, self.initial - partial)
        self.assertEqual(len(self.runtime.store.load_executions()), initial + 1)
        protection = self.runtime.store.get_protection_projection(self.key)
        self.assertEqual(protection.stop_loss, Decimal("64000"))
        self.assertEqual(protection.take_profit, Decimal("65300"))
        self.assertIsNone(self.runtime.store.get_robot_trade(self.trade_id).exit_time_ms)
        record = self.runtime.store.get_robot_candidate(self.candidate_id)
        intent = record.robot_state["execution"]["wedge_be_partial_intent"]
        self.assertTrue(intent["reduce_only_required"])
        self.assertEqual(intent["partial_quantity"], str(partial))
        # The same candidate can never dispatch a second partial, even if a
        # caller replays a different quote/source event.
        second = self.run_partial()
        self.assertEqual(second.status, CommandResultStatus.UNKNOWN)
        self.assertEqual(len(self.runtime.store.load_executions()), initial + 1)

    def test_unconfirmed_m1_or_protection_collision_does_not_latch_or_execute(self):
        before = len(self.runtime.store.load_executions())
        result = self.run_partial(candle_high=Decimal("64700"))
        self.assertEqual(result.status, CommandResultStatus.BLOCKED)
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        record = self.runtime.store.get_robot_candidate(self.candidate_id)
        self.assertNotIn("wedge_be_partial_intent", record.robot_state["execution"])
        result = self.run_partial(candle_high=Decimal("65400"))
        self.assertEqual(result.status, CommandResultStatus.BLOCKED)
        self.assertEqual(len(self.runtime.store.load_executions()), before)

    def test_invalid_future_m1_rejected_before_any_intent(self):
        before = len(self.runtime.store.load_executions())
        with self.assertRaises(Exception):
            self.run_partial(
                candle_open_ms=self.minute + 120000,
                candle_end_ms=self.minute + 180000,
            )
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        self.assertNotIn(
            "wedge_be_partial_intent",
            self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"],
        )


    def test_long_partial_then_manual_close_all_accounts_whole_lot(self):
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id, book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            worst_case_slippage_ticks=2,
        ).status, CommandResultStatus.COMPLETED)
        _assert_partial_then_close_all(
            self, "LONG", book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
        )

    def test_long_partial_then_chunked_manual_close_all(self):
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        _assert_partial_then_close_all(
            self, "LONG", book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            split=True,
        )

    def test_interrupted_chunked_manual_close_keeps_native_stop_executable(self):
        from dataclasses import replace
        from unittest.mock import patch
        from terminal.api.models import ClientActionId, CloseAllCommandRequest, CommandResult
        from tests.test_robot_paper_acceptance import _event_book

        runtime = self.runtime
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        after_partial = runtime.store.get_position_projection(self.key)
        protection = runtime.store.get_protection_projection(self.key)
        before = runtime.store.load_executions_for_symbol(self.account, self.symbol)
        instrument_provider = runtime._instrument_provider
        instrument = instrument_provider(self.symbol.value)
        max_qty = (after_partial.quantity.value // (2 * instrument.quantity_step)) * instrument.quantity_step
        self.assertGreater(max_qty, Decimal(0))
        def bounded_instrument(symbol):
            return replace(instrument_provider(symbol), max_market_order_quantity=max_qty)

        original_close = runtime._robot_full_close
        unknown = CommandResult("unknown-residual-tail", CommandResultStatus.UNKNOWN, "unknown",
                                "unconfirmed", None, True)
        def interrupt_after_first(*args, **kwargs):
            if send.call_count == 1:
                return original_close(*args, **kwargs)
            return unknown

        request = CloseAllCommandRequest(ClientActionId("interrupt-chunked-residual"))
        book = _crossing_book(self.symbol.value, bid="64800", ask="64800.5")
        with patch.object(runtime, "_instrument_provider", side_effect=bounded_instrument), patch.object(
            runtime, "_robot_full_close", side_effect=interrupt_after_first,
        ) as send:
            response = runtime.robot_close_all(request, evidence={self.symbol.value: book})
            self.assertEqual(send.call_count, 2)
            self.assertEqual(response.results[0].status, CommandResultStatus.UNKNOWN)
        current = runtime.store.get_position_projection(self.key)
        self.assertEqual(current.quantity.value, after_partial.quantity.value - max_qty)
        self.assertEqual(runtime.store.get_protection_projection(self.key), protection)
        known = runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(known), len(before) + 1)
        with patch.object(runtime, "_robot_full_close",
                          side_effect=AssertionError("unknown residual replay")) as send:
            response = runtime.robot_close_all(request)
            self.assertEqual(send.call_count, 0)
        self.assertEqual(response.results[0].reason_code, "robot_close_work_inflight")

        clock_ms = max(int(time.time() * 1000), max(f.exchange_timestamp_ms for f in known)) + 100
        with patch("time.time", return_value=clock_ms / 1000):
            crossing = _event_book(self.symbol.value, bid=protection.stop_loss - Decimal("0.5"),
                                   ask=protection.stop_loss)
            outcome = runtime.evaluate_robot_protection_crossing(
                self.symbol.value, crossing, event_id="interrupted-residual-stop",
                received_at_ms=crossing.received_at_ms,
            )
            self.assertIsNotNone(outcome)
            self.assertEqual(outcome.status, "RESOLVED")
        trade = runtime.store.get_robot_trade(self.trade_id)
        all_fills = runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(all_fills), len(known) + 1)
        self.assertEqual(trade.exit_reason, "STOP")
        self.assertEqual(runtime.store.get_position_projection(self.key).quantity.value, Decimal(0))
        exits = tuple(f for f in all_fills if f.side.value == "Sell")
        self.assertEqual(sum((f.quantity.value for f in exits), Decimal(0)), trade.entry_quantity)
        self.assertEqual(trade.realized_pnl_usdt, sum(
            (f.quantity.value * (f.price.value - trade.average_entry) for f in exits), Decimal(0),
        ))
        self.assertEqual(trade.fees_costs_usdt, sum((f.fee for f in all_fills), Decimal(0)))
        self.assertEqual(trade.realized_pnl_pct, (trade.realized_pnl_usdt - trade.fees_costs_usdt)
                         / (trade.entry_quantity * trade.average_entry) * 100)

    def test_unknown_residual_close_chunk_never_redispatches(self):
        from unittest.mock import patch
        from terminal.api.models import ClientActionId, CloseAllCommandRequest, CommandResult

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        before = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        protection = self.runtime.store.get_protection_projection(self.key)
        position = self.runtime.store.get_position_projection(self.key)
        request = CloseAllCommandRequest(ClientActionId("unknown-residual-close"))
        unknown = CommandResult("unknown-residual", CommandResultStatus.UNKNOWN, "unknown",
                                "unconfirmed", None, True)
        with patch.object(self.runtime._robot_api, "full_close", return_value=unknown) as send:
            result = self.runtime.robot_close_all(request)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(result.results[0].status, CommandResultStatus.UNKNOWN)
        with patch.object(self.runtime._robot_api, "full_close",
                          side_effect=AssertionError("latched residual replay")) as send:
            result = self.runtime.robot_close_all(request)
            self.assertEqual(send.call_count, 0)
            self.assertEqual(result.results[0].reason_code, "robot_close_work_inflight")
        self.assertEqual(self.runtime.store.load_executions_for_symbol(self.account, self.symbol), before)
        self.assertEqual(self.runtime.store.get_position_projection(self.key), position)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)

    def test_unknown_partial_blocks_manual_close_all_before_dispatch(self):
        from unittest.mock import patch
        from terminal.api.models import ClientActionId, CloseAllCommandRequest, CommandResult

        unknown = CommandResult("unknown-partial", CommandResultStatus.UNKNOWN, "unknown",
                                "unconfirmed", None, True)
        with patch.object(self.runtime._robot_api, "full_close", return_value=unknown):
            self.assertEqual(self.run_partial().status, CommandResultStatus.UNKNOWN)
        with patch.object(self.runtime._robot_api, "full_close",
                          side_effect=AssertionError("unproven residual")) as send:
            response = self.runtime.robot_close_all(CloseAllCommandRequest(
                ClientActionId("unknown-partial-close-all"),
            ))
            self.assertEqual(send.call_count, 0)
        self.assertEqual(response.results[0].reason_code, "robot_close_work_inflight")
        self.assertEqual(self.runtime.store.get_position_projection(self.key).quantity.value, self.initial)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key).stop_loss, self.fixture_stop)
        self.assertEqual(len(self.runtime.store.load_executions_for_symbol(self.account, self.symbol)), 1)

    def test_partial_then_native_stop_closes_full_trade_with_all_fills_and_fees(self):
        """Authoritative STOP after a reduce-only partial must close only remaining lot.

        Campaign risk/Diary must receive the sum of BOTH exits, not just the
        last STOP event. Repeat event/restart must not double-book economics.
        """
        from tests.test_robot_paper_acceptance import _event_book
        from terminal.application.robot_breakeven_evidence import read_wedge_breakeven_evidence

        self.assertEqual(read_wedge_breakeven_evidence(self.db), "NONE")

        before = len(self.runtime.store.load_executions())
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")
        reconcile = self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id,
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            worst_case_slippage_ticks=2,
        )
        self.assertEqual(reconcile.status, CommandResultStatus.COMPLETED)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "CONFIRMED")
        protection = self.runtime.store.get_protection_projection(self.key)
        self.assertGreater(protection.stop_loss, Decimal("64000"))
        stop_bid = protection.stop_loss - Decimal("0.5")
        crossing = _event_book(
            self.symbol.value, bid=stop_bid, ask=protection.stop_loss,
        )
        # Force the actual fill to occur after the triggering quote rather
        # than depending on both operations landing in the same millisecond.
        executed_at_ms = crossing.received_at_ms + 10
        self.runtime._market_executor.clock_ms = lambda: executed_at_ms
        result = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, crossing,
            event_id="partial-then-native-stop",
            received_at_ms=crossing.received_at_ms,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "RESOLVED")
        trade = self.runtime.store.get_robot_trade(self.trade_id)
        self.assertEqual(trade.exit_reason, "STOP")
        self.assertEqual(trade.exit_time_ms, executed_at_ms)
        self.assertEqual(trade.updated_at_ms, executed_at_ms)
        self.assertEqual(result.updated_at_ms, executed_at_ms)
        position = self.runtime.store.get_position_projection(self.key)
        self.assertEqual(position.quantity.value, Decimal("0"))
        self.assertEqual(position.side.value, "Flat")
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "CONFIRMED")
        fills = self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol,
        )
        self.assertEqual(len(fills), before + 2)
        from terminal.diary.scoped_statistics_reporter import load_paper_source_snapshot
        snapshot = load_paper_source_snapshot(self.db.resolve(), include_wedge_evidence=True)
        self.assertEqual(snapshot.robot_partial_reasons[fills[1].dedup_key], "PLUS_TWO_R")
        proof = snapshot.robot_be_stops[fills[1].dedup_key]
        self.assertEqual(proof["partial_execution_id"], fills[1].dedup_key.exec_id.value)
        self.assertEqual(Decimal(proof["stop_price"]), protection.stop_loss)
        self.assertEqual(Decimal(proof["previous_stop"]), self.fixture_stop)
        self.assertLessEqual(fills[1].exchange_timestamp_ms, proof["occurred_at_ms"])
        self.assertLessEqual(proof["occurred_at_ms"], trade.exit_time_ms)
        self.assertEqual(
            sum((f.quantity.value for f in fills[1:]), Decimal("0")),
            self.initial,
        )
        expected_gross = sum(
            (fill.quantity.value * (fill.price.value - trade.average_entry)
             for fill in fills[1:]), Decimal("0"),
        )
        expected_fees = sum((fill.fee for fill in fills), Decimal("0"))
        self.assertEqual(trade.realized_pnl_usdt, expected_gross)
        self.assertEqual(trade.fees_costs_usdt, expected_fees)
        self.assertEqual(
            trade.realized_pnl_pct,
            (expected_gross - expected_fees)
            / (trade.entry_quantity * trade.average_entry) * Decimal("100"),
        )
        repeated = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, crossing,
            event_id="partial-then-native-stop",
            received_at_ms=crossing.received_at_ms,
        )
        self.assertIsNone(repeated)
        self.assertEqual(
            len(self.runtime.store.load_executions_for_symbol(
                self.account, self.symbol,
            )),
            before + 2,
        )

    def test_be_evidence_write_failure_never_undoes_or_replays_stop(self):
        from unittest.mock import patch
        from terminal.application.robot_breakeven_evidence import read_wedge_breakeven_evidence

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        save = self.runtime.store.save_robot_candidate_state

        def fail_only_outcome(*args, **kwargs):
            execution = kwargs["robot_state"]["execution"]
            if "applied" in execution.get("wedge_be_stop_intent", {}):
                raise RuntimeError("isolated evidence persistence failure")
            return save(*args, **kwargs)

        with patch.object(self.runtime.store, "save_robot_candidate_state", side_effect=fail_only_outcome):
            result = self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id, book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        protected = self.runtime.store.get_protection_projection(self.key)
        self.assertGreater(protected.stop_loss, self.fixture_stop)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")
        with patch.object(self.runtime, "_robot_amend_stop", side_effect=AssertionError("never replay STOP")):
            result = self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id, book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protected)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")

    def test_partial_unproven_stops_at_existing_protection_obligation(self):
        """An unknown/foreign partial cannot authorize remainder STOP dispatch."""
        from unittest.mock import patch
        from tests.test_robot_paper_acceptance import _event_book

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        protection = self.runtime.store.get_protection_projection(self.key)
        crossing = _event_book(
            self.symbol.value, bid=protection.stop_loss - Decimal("0.5"),
            ask=protection.stop_loss,
        )
        actual = self.runtime.store.get_command
        def contradict(command_id):
            command = actual(command_id)
            if command is not None and command.command_kind == "create_market":
                return None
            return command
        before = len(self.runtime.store.load_executions())
        with patch.object(self.runtime.store, "get_command", side_effect=contradict):
            result = self.runtime.evaluate_robot_protection_crossing(
                self.symbol.value, crossing,
                event_id="unproven-partial-stop",
                received_at_ms=crossing.received_at_ms,
            )
        self.assertIsNotNone(result)
        self.assertNotEqual(result.status, "RESOLVED")
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        self.assertIsNone(self.runtime.store.get_robot_trade(self.trade_id).exit_time_ms)
        self.assertGreater(
            self.runtime.store.get_position_projection(self.key).quantity.value,
            Decimal("0"),
        )
        # Restoring the original command proves that SAME durable STOP may
        # dispatch exactly once; no fresh trading intent is introduced.
        retry = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, crossing,
            event_id="unproven-partial-stop",
            received_at_ms=crossing.received_at_ms,
        )
        self.assertIsNotNone(retry)
        self.assertEqual(retry.status, "RESOLVED")
        self.assertEqual(len(self.runtime.store.load_executions()), before + 1)

    def test_verified_partial_tightens_stop_once_using_actual_execution_fees(self):
        initial_executions = len(self.runtime.store.load_executions())
        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        book_after_fill = _crossing_book(
            self.symbol.value, bid="64800", ask="64800.5",
        )
        response = self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id, book=book_after_fill,
            worst_case_slippage_ticks=2,
        )
        self.assertEqual(response.status, CommandResultStatus.COMPLETED)
        protection = self.runtime.store.get_protection_projection(self.key)
        self.assertGreater(protection.stop_loss, Decimal("64000"))
        self.assertLess(protection.stop_loss, Decimal("64800"))
        self.assertEqual(protection.take_profit, Decimal("65300"))
        self.assertIsNone(self.runtime.store.get_robot_trade(self.trade_id).exit_time_ms)
        persisted = self.runtime.store.get_robot_candidate(self.candidate_id)
        stop_intent = persisted.robot_state["execution"]["wedge_be_stop_intent"]
        self.assertEqual(str(protection.stop_loss), stop_intent["stop_price"])
        # Reconciliation is a durable projection read, not another STOP
        # command and absolutely not another partial market execution.
        repeated = self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id,
            book=_crossing_book(self.symbol.value, bid="64801", ask="64801.5"),
            worst_case_slippage_ticks=2,
        )
        self.assertEqual(repeated.status, CommandResultStatus.COMPLETED)
        self.assertEqual(
            self.runtime.store.get_protection_projection(self.key).stop_loss,
            protection.stop_loss,
        )
        self.assertEqual(
            len(self.runtime.store.load_executions()), initial_executions + 1,
        )

    def test_unknown_stop_result_does_not_replay_amendment(self):
        from unittest.mock import patch

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        from terminal.api.models import PaperStopMutationResult
        fake_unknown = PaperStopMutationResult(
            "fake-be-stop", CommandResultStatus.UNKNOWN, "unknown",
        )
        with patch.object(self.runtime, "_robot_amend_stop", return_value=fake_unknown) as amend:
            result = self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id,
                book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
            self.assertEqual(result.status, CommandResultStatus.UNKNOWN)
            self.assertEqual(amend.call_count, 1)
            result = self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id,
                book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                worst_case_slippage_ticks=2,
            )
            self.assertEqual(result.status, CommandResultStatus.UNKNOWN)
            self.assertEqual(amend.call_count, 1)
        protection = self.runtime.store.get_protection_projection(self.key)
        self.assertEqual(protection.stop_loss, Decimal("64000"))
        self.assertEqual(protection.take_profit, Decimal("65300"))

    def _enable_auto(self):
        self.runtime._wedge_be_auto_paper_enabled = True
        monitor = self.runtime._robot_breakout_monitor
        monitor._wedge_be_auto_paper_enabled = True
        monitor._get_closed_candle = lambda symbol: {
            "time_ms": self.minute + 60000,
            "high": 64800, "low": 64600, "close": 64800,
        } if symbol == self.symbol.value else None
        return monitor

    def test_wedge_auto_default_off_prevents_any_market_or_stop_command(self):
        from unittest.mock import patch

        monitor = self.runtime._robot_breakout_monitor
        original = len(self.runtime.store.load_executions())
        with patch.object(monitor, "_get_closed_candle", side_effect=AssertionError("auto disabled")):
            self.assertEqual(monitor.tick(), ())
        self.assertEqual(len(self.runtime.store.load_executions()), original)
        self.assertNotIn(
            "wedge_be_partial_intent",
            self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"],
        )

    def test_automatic_closed_m1_then_next_tick_reconciles_stop_once(self):
        from unittest.mock import patch

        monitor = self._enable_auto()
        initial_executions = len(self.runtime.store.load_executions())
        with patch.object(self.runtime, "_streamed_book", side_effect=lambda symbol:
                          _crossing_book(self.symbol.value, bid="64800", ask="64800.5")):
            self.assertEqual(monitor.tick(), (self.candidate_id,))
            self.assertEqual(len(self.runtime.store.load_executions()), initial_executions + 1)
            after_partial = self.runtime.store.get_protection_projection(self.key)
            self.assertEqual(after_partial.stop_loss, Decimal("64000"))
            self.assertEqual(monitor.tick(), (self.candidate_id,))
            protected = self.runtime.store.get_protection_projection(self.key)
            self.assertGreater(protected.stop_loss, Decimal("64000"))
            self.assertEqual(protected.take_profit, Decimal("65300"))
            self.assertEqual(monitor.tick(), (self.candidate_id,))
        self.assertEqual(len(self.runtime.store.load_executions()), initial_executions + 1)
        self.assertEqual(
            self.runtime.store.get_protection_projection(self.key).stop_loss,
            protected.stop_loss,
        )

    def test_auto_rejects_unclosed_or_stale_m1_without_dispatch(self):
        from unittest.mock import patch

        monitor = self._enable_auto()
        initial_executions = len(self.runtime.store.load_executions())
        with patch.object(self.runtime, "_streamed_book", side_effect=lambda symbol:
                          _crossing_book(self.symbol.value, bid="64800", ask="64800.5")):
            monitor._get_closed_candle = lambda _: {
                "time_ms": self.minute + 120000, "high": 64800,
                "low": 64600, "close": 64800,
            }
            self.assertEqual(monitor.tick(), ())
            monitor._get_closed_candle = lambda _: {
                "time_ms": self.minute - 300000, "high": 64800,
                "low": 64600, "close": 64800,
            }
            self.assertEqual(monitor.tick(), ())
        self.assertEqual(len(self.runtime.store.load_executions()), initial_executions)

    def test_auto_recovery_never_resubmits_unknown_partial(self):
        from unittest.mock import patch
        from terminal.api.models import CommandResult

        monitor = self._enable_auto()
        original = len(self.runtime.store.load_executions())
        unknown = CommandResult(
            "unknown-be", CommandResultStatus.UNKNOWN, "unknown", "owner outcome unknown",
            None, True,
        )
        with patch.object(self.runtime, "_streamed_book", side_effect=lambda symbol:
                          _crossing_book(self.symbol.value, bid="64800", ask="64800.5")):
            with patch.object(self.runtime._robot_api, "full_close", return_value=unknown) as send:
                self.assertEqual(monitor.tick(), ())
                self.assertEqual(send.call_count, 1)
                self.assertEqual(monitor.tick(), ())
                self.assertEqual(send.call_count, 1)
        self.assertEqual(len(self.runtime.store.load_executions()), original)
        self.assertIn(
            "wedge_be_partial_intent",
            self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"],
        )

    def test_reopened_runtime_never_resubmits_unknown_latched_partial(self):
        """Crash after durable intent but before command receipt: no retry."""
        from unittest.mock import patch
        from terminal.api.models import CommandResult

        monitor = self._enable_auto()
        unknown = CommandResult(
            "unknown-be", CommandResultStatus.UNKNOWN,
            "mutation_unknown", "partial command not proven", None, True,
        )
        with patch.object(
            self.runtime, "_streamed_book",
            side_effect=lambda symbol: _crossing_book(
                self.symbol.value, bid="64800", ask="64800.5",
            ),
        ), patch.object(
            self.runtime._robot_api, "full_close", return_value=unknown,
        ) as dispatch:
            self.assertEqual(monitor.tick(), ())
            self.assertEqual(dispatch.call_count, 1)
        immutable = dict(
            self.runtime.store.get_robot_candidate(self.candidate_id)
            .robot_state["execution"]["wedge_be_partial_intent"]
        )
        self.runtime.close()
        reopened = _runtime(self.db)
        self.addCleanup(reopened.close)
        reopened._wedge_be_auto_paper_enabled = True
        with patch.object(
            reopened._robot_api, "full_close",
            side_effect=AssertionError("durable BE intent must not resubmit"),
        ):
            state = reopened._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=_crossing_book(self.symbol.value, bid="64801", ask="64801.5"),
            )
        self.assertEqual(state.status, CommandResultStatus.UNKNOWN)
        self.assertEqual(
            reopened.store.get_robot_candidate(self.candidate_id)
            .robot_state["execution"]["wedge_be_partial_intent"],
            immutable,
        )
        self.assertEqual(
            reopened.store.get_protection_projection(self.key).stop_loss,
            Decimal("64000"),
        )
        self.assertEqual(
            len(reopened.store.load_executions_for_symbol(self.account, self.symbol)),
            1,
        )

    def test_restart_after_partial_rejects_unproven_intent(self):
        from terminal.application.robot_recovery import RobotRecoveryCoordinator

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        record = self.runtime.store.get_robot_candidate(self.candidate_id)
        state = dict(record.robot_state)
        execution = dict(state["execution"])
        intent = dict(execution["wedge_be_partial_intent"])
        intent["partial_quantity"] = str(self.initial)
        execution["wedge_be_partial_intent"] = intent
        state["execution"] = execution
        self.runtime.store.save_robot_candidate_state(
            self.candidate_id, status="OPEN", robot_state=state,
            expected_revision=record.state_revision, updated_at_ms=int(time.time() * 1000),
        )
        before = len(self.runtime.store.load_executions())
        result = RobotRecoveryCoordinator(
            self.runtime.store, self.account, clock_ms=lambda: int(time.time() * 1000),
        ).recover()
        self.assertFalse(result.admission_ready)
        self.assertEqual(result.runtime_state.recovery_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key).stop_loss,
                         Decimal("64000"))

    def test_reopened_runtime_resumes_filled_partial_to_tighter_stop_once(self):
        """Recovered filled partial gets STOP after independent READY proof."""
        from unittest.mock import patch

        self.assertEqual(self.run_partial().status, CommandResultStatus.COMPLETED)
        before = len(self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol,
        ))
        self.assertEqual(
            self.runtime.store.get_protection_projection(self.key).stop_loss,
            Decimal("64000"),
        )
        self.runtime.close()
        reopened = _runtime(self.db)
        self.addCleanup(reopened.close)
        from terminal.application.robot_recovery import RobotRecoveryCoordinator
        recovered = RobotRecoveryCoordinator(
            reopened.store, self.account, clock_ms=lambda: int(time.time() * 1000),
        ).recover()
        self.assertTrue(recovered.admission_ready, recovered.runtime_state.reason)
        reopened._wedge_be_auto_paper_enabled = True
        with patch.object(
            reopened._robot_api, "full_close",
            side_effect=AssertionError("filled BE must not issue a new partial"),
        ):
            result = reopened._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
            )
        self.assertEqual(result.status, CommandResultStatus.COMPLETED)
        protection = reopened.store.get_protection_projection(self.key)
        self.assertGreater(protection.stop_loss, Decimal("64000"))
        self.assertEqual(protection.take_profit, Decimal("65300"))
        self.assertEqual(
            len(reopened.store.load_executions_for_symbol(self.account, self.symbol)),
            before,
        )
        again = reopened._robot_wedge_be_auto_step(
            self.candidate_id, symbol=self.symbol.value, candle=None,
            book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
        )
        self.assertEqual(again.status, CommandResultStatus.COMPLETED)
        self.assertEqual(
            reopened.store.get_protection_projection(self.key).stop_loss,
            protection.stop_loss,
        )




class RobotBeSufficientStopOwnerPaperTests(unittest.TestCase):
    """Actual partial with already sufficient original protection, no amend."""

    fixture_stop = Decimal("64180")
    fixture_take = Decimal("65300")
    setUp = RobotBePartialOwnerPaperTests.setUp
    run_partial = RobotBePartialOwnerPaperTests.run_partial

    def test_sufficient_stop_catapult_long(self):
        _assert_remainder_catapult(self, "LONG", sufficient=True)

    def test_sufficient_stop_unknown_catapult_preserves_native_stop(self):
        _assert_remainder_catapult(self, "LONG", sufficient=True, unknown=True)

    def test_sufficient_stop_records_no_change_once(self):
        from unittest.mock import patch
        from terminal.application.robot_breakeven_evidence import read_wedge_breakeven_evidence

        book = _crossing_book(self.symbol.value, bid="65200", ask="65200.5")
        self.assertEqual(self.run_partial(
            book=book, candle_high=Decimal("65200"), candle_low=Decimal("64500"),
        ).status, CommandResultStatus.COMPLETED)
        protection = self.runtime.store.get_protection_projection(self.key)
        position = self.runtime.store.get_position_projection(self.key)
        self.assertEqual(protection.stop_loss, self.fixture_stop)
        fills = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(fills), 2)
        with patch.object(self.runtime, "_robot_amend_stop",
                          side_effect=AssertionError("sufficient STOP must not amend")) as amend:
            for _ in range(2):
                result = self.runtime._robot_wedge_be_reconcile_partial(
                    self.candidate_id,
                    book=_crossing_book(self.symbol.value, bid="64800", ask="64800.5"),
                    worst_case_slippage_ticks=2,
                )
                self.assertEqual(result.status, CommandResultStatus.COMPLETED)
                self.assertEqual(result.reason_code, "be_existing_stop_tighter")
                candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
                execution = candidate.robot_state["execution"]
                self.assertNotIn("wedge_be_stop_intent", execution)
                receipt = execution["wedge_be_stop_sufficient"]
                self.assertEqual(receipt["partial_command_id"],
                                 execution["wedge_be_partial_intent"]["command_id"])
                self.assertEqual(Decimal(receipt["stop_price"]), protection.stop_loss)
                self.assertEqual(receipt["position_version"], position.version)
                self.assertEqual(receipt["protection_version"], protection.version)
                self.assertGreaterEqual(receipt["observed_at_ms"], fills[1].exchange_timestamp_ms)
                if _ == 0:
                    first_revision, first_receipt = candidate.state_revision, receipt
                else:
                    self.assertEqual(candidate.state_revision, first_revision)
                    self.assertEqual(receipt, first_receipt)
            self.assertEqual(amend.call_count, 0)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), protection)
        self.assertEqual(self.runtime.store.get_position_projection(self.key), position)
        self.assertEqual(self.runtime.store.load_executions_for_symbol(self.account, self.symbol), fills)
        self.assertEqual(read_wedge_breakeven_evidence(self.db), "UNKNOWN")


class RobotBeShortOwnerPaperTests(unittest.TestCase):
    """SHORT mirror of the real PAPER owner path, not only math helpers."""

    fixture_stop = Decimal("64500")
    fixture_take = Decimal("63400")

    def setUp(self):
        from terminal.api.models import (
            ClientActionId, CommandResultStatus, LimitCommandRequest,
            PaperStopMutationRequest, TimeInForce, VolumeRequest, VolumeUnit,
        )
        from terminal.domain.models import OrderSide
        from terminal.runtime.paper_runtime import RobotPaperActionExecutor

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "be-short.sqlite3"
        self.runtime = _runtime(self.db)
        self.addCleanup(self.runtime.close)
        self.account = TradingAccountId("paper")
        self.symbol = Symbol("BTCUSDT")
        self.candidate_id = "wedge-be-short-owner"
        self.trade_id = "robot-trade-wedge-be-short-owner"
        now_ms = int(time.time() * 1000)
        self.minute = (now_ms // 60000 - 2) * 60000
        self.runtime._limit_executor.clock_ms = lambda: self.minute + 30000
        self.runtime._robot_command_dispatcher = lambda operation: operation(self.runtime)
        executor = RobotPaperActionExecutor(self.runtime)
        price = Decimal("64249.5")
        submitted = self.runtime._create_limit(
            LimitCommandRequest(
                ClientActionId(self.trade_id + "-limit"), self.symbol.value,
                OrderSide.SELL, VolumeRequest(VolumeUnit.USDT, Decimal("321")),
                price, price, TimeInForce.GTC,
            ), self.runtime._robot_context,
        )
        self.assertEqual(submitted.status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime.robot_match_symbol(self.symbol.value), 1)
        executor.create_stop(PaperStopMutationRequest(
            ClientActionId(self.trade_id + "-stop"), self.symbol.value, self.fixture_stop,
        ))
        executor.create_take(PaperStopMutationRequest(
            ClientActionId(self.trade_id + "-take"), self.symbol.value, self.fixture_take,
        ))
        self.runtime.store.create_robot_candidate(
            candidate_id=self.candidate_id, trading_account_id=self.account,
            symbol=self.symbol, status="APPROVED",
            signal_snapshot={"symbol": self.symbol.value, "pattern": "Rising Wedge"},
            approved_at_ms=1000, updated_at_ms=1000,
        )
        self.key = PositionKey(self.account, Category.LINEAR, self.symbol, 0)
        projection = self.runtime.store.get_position_projection(self.key)
        self.initial_quantity = projection.quantity.value
        self.runtime.store.create_robot_trade(
            trade_id=self.trade_id, trading_account_id=self.account,
            candidate_id=self.candidate_id, symbol=self.symbol, direction="SHORT",
            pattern="Rising Wedge", source_timeframe="1", signal_time_ms=900,
            entry_time_ms=1500, entry_path="LIMIT", actual_wv=Decimal("0.8"),
            average_entry=price, stop_price=self.fixture_stop,
            take_price=self.fixture_take, entry_quantity=self.initial_quantity,
            entry_position_version=projection.version, created_at_ms=1500,
        )
        candidate = self.runtime.store.get_robot_candidate(self.candidate_id)
        fills = self.runtime.store.load_executions_for_symbol(self.account, self.symbol)
        self.assertEqual(len(fills), 1)
        self.runtime.store.save_robot_candidate_state(
            self.candidate_id, status="OPEN",
            robot_state={
                "phase": "OPEN", "direction": "SHORT",
                "execution": {"limit_order_id": fills[0].order_id.value},
            },
            expected_revision=candidate.state_revision,
            updated_at_ms=int(time.time() * 1000),
        )
        _set_admission(self.runtime, mode="ROBOT_RUNNING", recovery_status="READY")

    def _book(self, *, bid="63700", ask="63700.5"):
        return _crossing_book(self.symbol.value, bid=bid, ask=ask)

    def _partial(self, *, book=None):
        return self.runtime._robot_wedge_be_partial_once(
            self.candidate_id, candle_open_ms=self.minute + 60000,
            candle_end_ms=self.minute + 120000,
            candle_high=Decimal("64000"), candle_low=Decimal("63650"),
            book=self._book() if book is None else book,
        )

    def _enable_auto(self):
        self.runtime._wedge_be_auto_paper_enabled = True
        monitor = self.runtime._robot_breakout_monitor
        monitor._wedge_be_auto_paper_enabled = True
        monitor._get_closed_candle = lambda symbol: {
            "time_ms": self.minute + 60000, "high": 64000,
            "low": 63650, "close": 63700,
        } if symbol == self.symbol.value else None
        return monitor

    def test_paired_native_paper_stop_vs_early_exit_vs_take_short(self):
        _assert_paired_native_exit_economics(self, "SHORT")

    def test_synthetic_full_exit_preview_then_explicit_paper_owner_close_short(self):
        _assert_synthetic_catapult_preview_then_explicit_owner_close(self, "SHORT")

    def test_short_closed_m1_partial_then_fee_aware_stop_once(self):
        from unittest.mock import patch
        from terminal.domain.models import PositionSide

        monitor = self._enable_auto()
        count_before = len(self.runtime.store.load_executions())
        with patch.object(self.runtime, "_streamed_book", side_effect=lambda _: self._book()):
            self.assertEqual(monitor.tick(), (self.candidate_id,))
            after_partial = self.runtime.store.get_position_projection(self.key)
            self.assertIs(after_partial.side, PositionSide.SHORT)
            self.assertLess(after_partial.quantity.value, self.initial_quantity)
            self.assertGreater(after_partial.quantity.value, Decimal(0))
            self.assertEqual(len(self.runtime.store.load_executions()), count_before + 1)
            self.assertEqual(
                self.runtime.store.get_protection_projection(self.key).stop_loss,
                Decimal("64500"),
            )
            self.assertEqual(monitor.tick(), (self.candidate_id,))
            tightened = self.runtime.store.get_protection_projection(self.key)
            self.assertLess(tightened.stop_loss, Decimal("64500"))
            self.assertGreater(tightened.stop_loss, Decimal("63700.5"))
            self.assertEqual(tightened.take_profit, Decimal("63400"))
            self.assertEqual(monitor.tick(), (self.candidate_id,))
        self.assertEqual(len(self.runtime.store.load_executions()), count_before + 1)
        self.assertEqual(
            self.runtime.store.get_protection_projection(self.key).stop_loss,
            tightened.stop_loss,
        )
        self.assertIsNone(self.runtime.store.get_robot_trade(self.trade_id).exit_time_ms)
        intent = self.runtime.store.get_robot_candidate(
            self.candidate_id,
        ).robot_state["execution"]["wedge_be_partial_intent"]
        self.assertTrue(intent["reduce_only_required"])

    def test_short_remainder_catapult_exact_actual_fills_and_historical_proof(self):
        _assert_remainder_catapult(self, "SHORT")

    def test_short_partial_then_manual_close_all_accounts_whole_lot(self):
        self.assertEqual(self._partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id, book=self._book(), worst_case_slippage_ticks=2,
        ).status, CommandResultStatus.COMPLETED)
        _assert_partial_then_close_all(self, "SHORT", book=self._book())

    def test_short_partial_then_native_stop_accounts_all_fills_once(self):
        """Synthetic SHORT partial -> fee-aware STOP -> FLAT, canonical Diary PnL."""
        from tests.test_robot_paper_acceptance import _event_book

        before = len(self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol,
        ))
        self.assertEqual(self._partial().status, CommandResultStatus.COMPLETED)
        reconciled = self.runtime._robot_wedge_be_reconcile_partial(
            self.candidate_id, book=self._book(), worst_case_slippage_ticks=2,
        )
        self.assertEqual(reconciled.status, CommandResultStatus.COMPLETED)
        protection = self.runtime.store.get_protection_projection(self.key)
        self.assertLess(protection.stop_loss, Decimal("64500"))
        self.assertGreater(protection.stop_loss, Decimal("63700.5"))
        self.assertEqual(protection.take_profit, Decimal("63400"))

        # The next book crosses the amended SHORT STOP; only the remainder
        # closes. A repeated source event must not double-book fills or fees.
        crossing = _event_book(
            self.symbol.value, bid=protection.stop_loss,
            ask=protection.stop_loss + Decimal("0.5"),
        )
        event_id = "short-partial-then-native-stop"
        outcome = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, crossing, event_id=event_id,
            received_at_ms=crossing.received_at_ms,
        )
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.status, "RESOLVED")
        trade = self.runtime.store.get_robot_trade(self.trade_id)
        self.assertEqual(trade.exit_reason, "STOP")
        self.assertIsNotNone(trade.exit_time_ms)
        position = self.runtime.store.get_position_projection(self.key)
        self.assertEqual(position.quantity.value, Decimal("0"))
        self.assertEqual(position.side.value, "Flat")
        fills = self.runtime.store.load_executions_for_symbol(
            self.account, self.symbol,
        )
        self.assertEqual(len(fills), before + 2)
        self.assertEqual(
            sum((fill.quantity.value for fill in fills[1:]), Decimal("0")),
            self.initial_quantity,
        )
        expected_gross = sum(
            ((trade.average_entry - fill.price.value) * fill.quantity.value
             for fill in fills[1:]), Decimal("0"),
        )
        expected_fees = sum((fill.fee for fill in fills), Decimal("0"))
        self.assertEqual(trade.realized_pnl_usdt, expected_gross)
        self.assertEqual(trade.fees_costs_usdt, expected_fees)
        self.assertEqual(
            trade.realized_pnl_pct,
            (expected_gross - expected_fees)
            / (trade.entry_quantity * trade.average_entry) * Decimal("100"),
        )
        repeated = self.runtime.evaluate_robot_protection_crossing(
            self.symbol.value, crossing, event_id=event_id,
            received_at_ms=crossing.received_at_ms,
        )
        self.assertIsNone(repeated)
        self.assertEqual(
            len(self.runtime.store.load_executions_for_symbol(
                self.account, self.symbol,
            )),
            before + 2,
        )

    def test_two_r_short_unprofitable_depth_blocks_before_intent(self):
        _assert_two_r_unprofitable_depth_does_not_dispatch(
            self, "SHORT", self._book(), lambda book: self._partial(book=book),
        )

    def test_short_retraced_quote_does_not_latch_or_execute(self):
        # Closed M1 low crossed +2R, but the current executable ask did not.
        before = len(self.runtime.store.load_executions())
        result = self._partial(book=self._book(bid="63800", ask="63800.5"))
        self.assertEqual(result.status, CommandResultStatus.BLOCKED)
        self.assertEqual(result.reason_code, "be_quote_retraced")
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        self.assertNotIn(
            "wedge_be_partial_intent",
            self.runtime.store.get_robot_candidate(self.candidate_id)
            .robot_state["execution"],
        )

    def test_short_filled_partial_restart_tightens_without_reorder(self):
        from unittest.mock import patch

        self.assertEqual(self._partial().status, CommandResultStatus.COMPLETED)
        count_before = len(self.runtime.store.load_executions())
        self.assertEqual(self.runtime.store.get_protection_projection(self.key).stop_loss,
                         Decimal("64500"))
        self.runtime.close()
        reopened = _runtime(self.db)
        self.addCleanup(reopened.close)
        from terminal.application.robot_recovery import RobotRecoveryCoordinator
        recovered = RobotRecoveryCoordinator(
            reopened.store, self.account, clock_ms=lambda: int(time.time() * 1000),
        ).recover()
        self.assertTrue(recovered.admission_ready, recovered.runtime_state.reason)
        reopened._wedge_be_auto_paper_enabled = True
        with patch.object(
            reopened._robot_api, "full_close",
            side_effect=AssertionError("filled SHORT partial must never resubmit"),
        ):
            outcome = reopened._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=self._book(),
            )
        self.assertEqual(outcome.status, CommandResultStatus.COMPLETED)
        stop = reopened.store.get_protection_projection(self.key).stop_loss
        self.assertLess(stop, Decimal("64500"))
        self.assertGreater(stop, Decimal("63700.5"))
        self.assertEqual(len(reopened.store.load_executions()), count_before)
        again = reopened._robot_wedge_be_auto_step(
            self.candidate_id, symbol=self.symbol.value, candle=None, book=self._book(),
        )
        self.assertEqual(again.status, CommandResultStatus.COMPLETED)
        self.assertEqual(reopened.store.get_protection_projection(self.key).stop_loss, stop)
        self.assertEqual(len(reopened.store.load_executions()), count_before)

class _OffTickProtectionRegression:
    """Real PAPER protection creation normalizes raw strategy terms at tick 0.5."""

    def test_off_tick_partial_restart_stop_and_second_restart(self):
        from unittest.mock import patch

        trade = self.runtime.store.get_robot_trade(self.trade_id)
        self.assertEqual(trade.stop_price, self.fixture_stop)
        self.assertEqual(trade.take_price, self.fixture_take)
        original = self.runtime.store.get_protection_projection(self.key)
        self.assertEqual(original.stop_loss, self.expected_stop)
        self.assertEqual(original.take_profit, self.expected_take)
        self.assertNotEqual(original.stop_loss, trade.stop_price)
        self.assertNotEqual(original.take_profit, trade.take_price)
        before = len(self.runtime.store.load_executions())
        self.assertEqual(self.partial().status, CommandResultStatus.COMPLETED)
        self.assertEqual(len(self.runtime.store.load_executions()), before + 1)
        self.assertEqual(self.runtime.store.get_protection_projection(self.key), original)
        self.runtime.close()

        reopened = _runtime(self.db)
        self.addCleanup(reopened.close)
        recovered = reopened._robot_recovery.recover()
        self.assertTrue(recovered.admission_ready, recovered.runtime_state.reason)
        reopened._wedge_be_auto_paper_enabled = True
        with patch.object(reopened._robot_api, "full_close",
                          side_effect=AssertionError("partial must never be repeated")):
            outcome = reopened._robot_wedge_be_auto_step(
                self.candidate_id, symbol=self.symbol.value, candle=None,
                book=self.fresh_book(),
            )
            self.assertEqual(outcome.status, CommandResultStatus.COMPLETED)
            protected = reopened.store.get_protection_projection(self.key)
            self.assertEqual(protected.take_profit, self.expected_take)
            if trade.direction == "LONG":
                self.assertGreater(protected.stop_loss, self.expected_stop)
            else:
                self.assertLess(protected.stop_loss, self.expected_stop)
            self.assertEqual(len(reopened.store.load_executions()), before + 1)
        reopened.close()
        final = _runtime(self.db)
        self.addCleanup(final.close)
        recovered = final._robot_recovery.recover()
        self.assertTrue(recovered.admission_ready, recovered.runtime_state.reason)
        self.assertEqual(final.store.get_protection_projection(self.key), protected)
        self.assertEqual(len(final.store.load_executions()), before + 1)
        frozen = final.store.get_robot_trade(self.trade_id)
        self.assertEqual((frozen.stop_price, frozen.take_price),
                         (self.fixture_stop, self.fixture_take))

    def test_genuinely_different_take_blocks_before_partial(self):
        from terminal.api.models import ClientActionId, PaperStopMutationRequest

        before = len(self.runtime.store.load_executions())
        changed = self.runtime._robot_amend_take(PaperStopMutationRequest(
            ClientActionId(self.trade_id + "-different-take"),
            self.symbol.value, self.expected_take + Decimal("0.5"),
        ))
        self.assertEqual(changed.status, CommandResultStatus.COMPLETED)
        with self.assertRaisesRegex(RuntimeError, "BE owned position and STOP/TAKE not proven"):
            self.partial()
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        execution = self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"]
        self.assertNotIn("wedge_be_partial_intent", execution)

    def test_genuinely_different_take_blocks_remainder_recovery(self):
        from terminal.api.models import ClientActionId, PaperStopMutationRequest

        self.assertEqual(self.partial().status, CommandResultStatus.COMPLETED)
        before = len(self.runtime.store.load_executions())
        changed = self.runtime._robot_amend_take(PaperStopMutationRequest(
            ClientActionId(self.trade_id + "-different-take-after-partial"),
            self.symbol.value, self.expected_take + Decimal("0.5"),
        ))
        self.assertEqual(changed.status, CommandResultStatus.COMPLETED)
        with self.assertRaisesRegex(RuntimeError, "BE remainder or live protection unproven"):
            self.runtime._robot_wedge_be_reconcile_partial(
                self.candidate_id, book=self.fresh_book(), worst_case_slippage_ticks=2,
            )
        recovery = self.runtime._robot_recovery.recover()
        self.assertFalse(recovery.admission_ready)
        self.assertEqual(len(self.runtime.store.load_executions()), before)
        execution = self.runtime.store.get_robot_candidate(self.candidate_id).robot_state["execution"]
        self.assertNotIn("wedge_be_stop_intent", execution)


class RobotBeSufficientStopShortTests(unittest.TestCase):
    fixture_stop = Decimal("64320")
    fixture_take = Decimal("63400")
    setUp = RobotBeShortOwnerPaperTests.setUp
    _book = RobotBeShortOwnerPaperTests._book
    _partial = RobotBeShortOwnerPaperTests._partial

    def test_sufficient_stop_catapult_short(self):
        _assert_remainder_catapult(self, "SHORT", sufficient=True)


class RobotBeOffTickLongTests(_OffTickProtectionRegression, unittest.TestCase):
    fixture_stop = Decimal("64000.1")
    fixture_take = Decimal("65300.1")
    expected_stop = Decimal("64000.5")
    expected_take = Decimal("65300.5")
    setUp = RobotBePartialOwnerPaperTests.setUp
    partial = RobotBePartialOwnerPaperTests.run_partial

    def fresh_book(self):
        return _crossing_book(self.symbol.value, bid="64800", ask="64800.5")


class RobotBeOffTickShortTests(_OffTickProtectionRegression, unittest.TestCase):
    fixture_stop = Decimal("64500.1")
    fixture_take = Decimal("63400.1")
    expected_stop = Decimal("64500")
    expected_take = Decimal("63400")
    setUp = RobotBeShortOwnerPaperTests.setUp
    partial = RobotBeShortOwnerPaperTests._partial
    _book = RobotBeShortOwnerPaperTests._book
    fresh_book = RobotBeShortOwnerPaperTests._book


if __name__ == "__main__":
    unittest.main()
