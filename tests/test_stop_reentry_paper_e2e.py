"""#592: REAL PAPER matcher STOP -> fresh L-shape -> retry LIMIT -> TAKE.

Uses the pre-existing MIRROR E2E market/runtime harness and one authoritative
SQLite PAPER DB, including canonical Robot Admission, STOP execution,
protection obligations, existing Statistics/Diary, fees and restart fencing.
Only synthetic books/candles, no external API, LIVE, VPS or second engine.
"""
from __future__ import annotations

from decimal import Decimal
import os
import time
from unittest import mock
from types import SimpleNamespace

import pattern_freshness
import terminal.application.robot_autopilot_shadow as autopilot_shadow

import robot_candidate_store
import tests.test_telegram_delivery  # existing offline Scanner configuration stubs
import l_shape_scanner
import pandas as pd
import pytest
from tests.test_l_shape_detector import _long_shape
from terminal.application.robot_autopilot import OUTCOME_ALLOW
from terminal.application.robot_autopilot_shadow import (
    SOURCE_SCANNER, admit_arrived_auto_candidate,
)
from terminal.application.robot_control import start_robot
from terminal.diary.reentry import ReentryDiaryReader
from terminal.runtime.closed_candle_cache import CachedClosedCandleProvider
from terminal.runtime.scanner_process import run_scan_pass_in_child_process
from terminal.domain.models import Category, PositionKey, Symbol
from terminal.persistence.sqlite_store import SQLiteStore
from tests.test_mirror_standalone_paper_e2e import (
    ACCOUNT, FIVE, SYMBOL, MirrorStandaloneHarness, _RobotCandle,
)
from tests.test_robot_paper_acceptance import (
    _MutableBookProvider, _event_book, _start_robot_monitor, _wait_until,
)


class StopReentryPaperFillE2E(MirrorStandaloneHarness):
    def test_mirror_stop_then_fresh_lshape_limit_fill_take_diary_and_restart(self):
        # First campaign: a genuine Scanner MIRROR handoff confirmed by Nison
        # candles. Enable only for this isolated test; production default OFF.
        with mock.patch.dict(os.environ, {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}):
            tl = self.timeline
            self.assertEqual(self.scan(tl.breakout_open + 2 * FIVE)["new_candidates"], 1)
            arrived = self.scan(tl.t)
            self.assertEqual(len(arrived["standalone_handoffs"]), 1)
            first_id = arrived["standalone_handoffs"][0]

            closed_candle = _RobotCandle()
            book = _MutableBookProvider()
            book.set(SYMBOL, bid=Decimal("105.3"), ask=Decimal("105.4"))
            cache = CachedClosedCandleProvider(max_age_s=60)
            runtime, instrument = self.runtime(cache, book)
            # Production's catch-up cache is enabled by its original fetch
            # identity. Inject only the synthetic closed-candle feed for this
            # deterministic test; never disable freshness verification.
            cache._fetch = closed_candle
            try:
                self.assertEqual(start_robot(database_path=self.db).recovery_status, "READY")
                store = SQLiteStore.open(self.db)
                try:
                    auto = store.get_robot_autopilot_state(ACCOUNT)
                    store.update_robot_autopilot_state(
                        ACCOUNT, mode="PAPER_AUTO", expected_version=auto.version,
                        updated_at_ms=int(time.time() * 1000),
                    )
                    admission = admit_arrived_auto_candidate(
                        store, ACCOUNT, source=SOURCE_SCANNER, candidate_ref=first_id,
                        protection_healthy=lambda: True,
                        candidate_fresh=lambda *_: True,
                        candidate_store_dir=self.candidates,
                        clock_ms=lambda: int(time.time() * 1000),
                        daily_loss_gate_enabled=False,
                    )
                    self.assertEqual(admission.result.outcome, OUTCOME_ALLOW, admission.result)
                    self.assertEqual(store._connection.execute(
                        "SELECT COUNT(*) FROM robot_reentry_attempts"
                    ).fetchone()[0], 1)
                finally:
                    store.close()

                _start_robot_monitor(runtime)
                key = PositionKey(ACCOUNT, Category.LINEAR, Symbol(SYMBOL), 0)

                def candidate(cid):
                    return runtime.call(lambda owner: owner.store.get_robot_candidate(cid))

                def limit(cid):
                    record = candidate(cid)
                    order_id = ((record.robot_state or {}).get("execution") or {}).get("limit_order_id")
                    return runtime.call(
                        lambda owner: owner.store.get_paper_limit(order_id, ACCOUNT)
                    ) if order_id else None

                first_order = _wait_until(lambda: limit(first_id))
                self.assertEqual(first_order.price, Decimal("105.2") + 2 * instrument.tick_size)
                book.set(SYMBOL, bid=first_order.price - instrument.tick_size, ask=first_order.price)
                first_trade = _wait_until(lambda: runtime.call(
                    lambda owner: owner.store.get_open_robot_trade_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                ))
                self.assertEqual(first_trade.candidate_id, first_id)

                def protection():
                    p = runtime.call(lambda owner: owner.store.get_protection_projection(key))
                    return p if p and p.stop_loss and p.take_profit else None

                first_protection = _wait_until(protection)
                # A real market-book STOP closes the first protected PAPER trade;
                # no synthetic INSERT into robot_trades or executions is used.
                stop_bid = first_protection.stop_loss - instrument.tick_size
                stop_ask = first_protection.stop_loss
                book.set(SYMBOL, bid=stop_bid, ask=stop_ask)
                event = _event_book(SYMBOL, bid=stop_bid, ask=stop_ask)
                runtime.call(lambda owner: owner.process_robot_market_event(
                    SYMBOL, event, event_id="reentry-first-stop",
                    received_at_ms=event.received_at_ms,
                ))
                stopped = _wait_until(lambda: (lambda t: t if t and t.exit_time_ms else None)(
                    runtime.call(lambda owner: owner.store.get_robot_trade(first_trade.trade_id)),
                ))
                self.assertEqual(stopped.exit_reason, "STOP")
                self.assertEqual(candidate(first_id).status, "CLOSED")
                self.assertIsNone(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                    ACCOUNT, Symbol(SYMBOL),
                )))

                # Spawn the actual Scanner child. It persists the newly
                # detected post-STOP L-shape and relays its ID through the
                # production pipe to PaperRuntime's PAPER_AUTO dispatcher.
                # Real 5m exchange candles open on a strict grid. The prior
                # STOP can happen inside this candle; it becomes a valid
                # post-STOP confirmation only at the next aligned close.
                breakout_open = (stopped.exit_time_ms // FIVE) * FIVE
                self.assertLess(stopped.exit_time_ms, breakout_open + FIVE)
                candles = _long_shape().copy()
                candles["time"] = [
                    breakout_open - FIVE * (len(candles) - 1 - i)
                    for i in range(len(candles))
                ]
                runtime.call(lambda owner: owner.bind_autopilot_protection_health(
                    lambda: True
                ))
                dispatcher = runtime.call(
                    lambda owner: owner._dispatch_autopilot_shadow_scanner_candidate
                )
                book.set(SYMBOL, bid=Decimal("109.3"), ask=Decimal("109.4"))
                open_bar = candles.iloc[-1:].copy()
                open_bar["time"] += FIVE
                open_bar[["open", "high", "low", "close"]] = 9999.0
                scanner_frame = pd.concat([candles, open_bar], ignore_index=True)
                def scanner_candles(symbol, timeframe, limit, minimum=2):
                    return scanner_frame
                # Virtual closed-candle time: the STOP occurred during the
                # breakout bar; the new signal is eligible only AFTER its
                # 5m closing boundary, without sleeping five wall minutes.
                verified_now = breakout_open + FIVE + 1000
                # The whole deterministic PAPER replay must use the SAME
                # virtual clock as the candidate created by PAPER_AUTO.
                # SQLite properly rejects a monitor update whose timestamp
                # is older than admission.updated_at_ms. Narrowly patch
                # the test process wall clock after the original STOP; no
                # Robot/SQLite protection is relaxed or bypassed.
                fake_time = mock.patch("time.time", lambda: verified_now / 1000)
                fake_time.start()
                self.addCleanup(fake_time.stop)
                with mock.patch("analyzer.candles.load_candles", scanner_candles), \
                        mock.patch.dict(os.environ, {
                            "REENTRY_CHILD_CANDIDATES": str(self.candidates),
                            "REENTRY_CHILD_CHARTS": str(self.root),
                            "REENTRY_CHILD_BREAKOUT": str(breakout_open),
                            "REENTRY_CHILD_SYMBOL": SYMBOL,
                        }):
                    run_scan_pass_in_child_process(
                        target="tests.test_stop_reentry_child_ipc:_child_scan_lshape",
                        robot_candidate_observer=dispatcher,
                    )
                def admitted_retry():
                    decisions = runtime.call(
                        lambda owner: owner.store.load_robot_auto_decisions(ACCOUNT)
                    )
                    for d in reversed(decisions):
                        if d.resulting_candidate_id != first_id and d.outcome == OUTCOME_ALLOW:
                            return d.resulting_candidate_id
                    return None
                try:
                    new_id = _wait_until(admitted_retry)
                except AssertionError:
                    decisions = runtime.call(
                        lambda owner: owner.store.load_robot_auto_decisions(ACCOUNT)
                    )
                    summary = [(d.candidate_ref, d.outcome, d.reason_code)
                               for d in decisions]
                    self.fail(f"Scanner pipe delivered but PAPER_AUTO denied: {summary}")
                self.assertEqual(candidate(new_id).status, "APPROVED")
                rows = runtime.call(lambda owner: owner.store._connection.execute(
                    """SELECT attempt_index,candidate_id,previous_stop_exec_id
                       FROM robot_reentry_attempts ORDER BY attempt_index"""
                ).fetchall())
                self.assertEqual([(r[0], r[1]) for r in rows],
                                 [(1, first_id), (2, new_id)])
                self.assertIsNotNone(rows[1]["previous_stop_exec_id"])
                # Use real STOP resolution, actual Scanner→Admission lineage,
                # and the existing risk ledger. The following clocks test
                # chronology only, not a fabricated market-source certificate.
                from terminal.application.robot_reentry_adapter import read_reserved_native_stop_retry
                def prove_retry(owner):
                    store = owner.store
                    with store.robot_admission_transaction():
                        record = store.get_robot_candidate(new_id)
                        risk = store.get_robot_reentry_attempt_risk(ACCOUNT, new_id)
                        start = record.updated_at_ms + 1
                        end = start + 20_000
                        self.assertEqual(read_reserved_native_stop_retry(
                            store, ACCOUNT, record=record, flow_start_ms=start,
                            flow_end_ms=end, now_ms=end), risk)
                        self.assertIsNone(read_reserved_native_stop_retry(
                            store, ACCOUNT, record=record, flow_start_ms=stopped.exit_time_ms,
                            flow_end_ms=end, now_ms=end))
                        self.assertIsNone(read_reserved_native_stop_retry(
                            store, ACCOUNT, record=record, flow_start_ms=record.updated_at_ms,
                            flow_end_ms=end, now_ms=end))
                        self.assertIsNone(read_reserved_native_stop_retry(
                            store, ACCOUNT, record=record, flow_start_ms=start,
                            flow_end_ms=end, now_ms=end-1))
                        self.assertEqual(store.get_robot_reentry_attempt_index(ACCOUNT, new_id), 2)
                        self.assertEqual(store.get_robot_reentry_attempt_risk(ACCOUNT, new_id), risk)
                runtime.call(prove_retry)

                # Real L-shape Robot monitor must see its own new retest,
                # then submit a new one-WV LIMIT. No extra open position existed
                # at admission time and no direct order call is made here.
                closed_candle.set({
                    "time_ms": verified_now + 4,
                    "high": "109.5", "low": "109.1", "close": "109.3",
                })
                # The actual monitor consumes the owner-thread cache PEEK.
                # A source feed alone is insufficient; warm it off-owner as
                # the production candle ingress does before a monitor tick.
                cache.warm([SYMBOL])
                try:
                    second_order = _wait_until(lambda: limit(new_id))
                except AssertionError:
                    record = candidate(new_id)
                    diagnostics = runtime.call(lambda owner: (
                        owner._robot_breakout_monitor._thread.is_alive(),
                        owner._robot_breakout_monitor._get_closed_candle(SYMBOL),
                        owner.store.get_robot_runtime_state(ACCOUNT).mode,
                    ))
                    self.fail(
                        "L-shape monitor did not produce LIMIT: "
                        f"status={record.status} state={record.robot_state} "
                        f"cache={cache.metrics()} monitor={diagnostics}"
                    )
                self.assertNotEqual(first_order.order_id, second_order.order_id)
                self.assertEqual(second_order.filled_quantity, 0)
                # Simulate process loss while the SECOND (retry) LIMIT is
                # resting. Recovery must retain the same durable order/slot
                # and must never place an extra retry before any fill.
                pending_count = runtime.call(lambda owner: owner.store._connection.execute(
                    "SELECT COUNT(*) FROM paper_limit_orders "
                    "WHERE trading_account_id=? AND symbol=?",
                    (ACCOUNT.value, SYMBOL),
                ).fetchone()[0])
                runtime.close()
                runtime, _ = self.runtime(cache, book)
                _start_robot_monitor(runtime)
                reopened_order = _wait_until(lambda: limit(new_id))
                self.assertEqual(reopened_order.order_id, second_order.order_id)
                self.assertEqual(reopened_order.filled_quantity, 0)
                self.assertEqual(runtime.call(
                    lambda owner: owner.store._connection.execute(
                        "SELECT COUNT(*) FROM paper_limit_orders "
                        "WHERE trading_account_id=? AND symbol=?",
                        (ACCOUNT.value, SYMBOL),
                    ).fetchone()[0],
                ), pending_count)
                self.assertEqual(runtime.call(
                    lambda owner: owner.store._connection.execute(
                        "SELECT COUNT(*) FROM robot_reentry_attempts "
                        "WHERE trading_account_id=?",
                        (ACCOUNT.value,),
                    ).fetchone()[0],
                ), 2)
                # The post-restart Robot epoch must admit this exact order
                # before its first fill. Require a live, BUY-side LIMIT and
                # match against executable partial ask depth.
                from dataclasses import replace
                from terminal.market_data.models import PriceLevel
                from terminal.domain.models import Price, Quantity
                def admissible_order():
                    return runtime.call(lambda owner: (
                        lambda active, fenced: active if active is not None and
                        active.status == "open" and
                        active.order_id.value not in fenced else None
                    )(
                        owner.store.get_paper_limit(second_order.order_id.value, ACCOUNT),
                        owner._robot_entry_limit_ids_fenced_by_admission(
                            Symbol(SYMBOL),
                            owner.store.load_active_paper_limits(ACCOUNT, Symbol(SYMBOL)),
                        ),
                    ))
                actual_order = _wait_until(admissible_order)
                self.assertEqual(actual_order.side.value, "Buy")
                partial_qty = min(Decimal("0.1"), actual_order.quantity / 2)
                partial_book = replace(
                    _event_book(SYMBOL, bid=actual_order.price - instrument.tick_size,
                                ask=actual_order.price),
                    asks=(PriceLevel(Price(actual_order.price), Quantity(partial_qty)),),
                )
                matched = runtime.call(lambda owner: owner._match_limits_only(
                    Symbol(SYMBOL), partial_book, "retry-partial-fill-then-crash",
                    allowed_order_ids={actual_order.order_id.value},
                ))
                self.assertEqual(matched, 1)
                partial_order = limit(new_id)
                self.assertEqual(partial_order.status, "partially_filled")
                self.assertEqual(partial_order.filled_quantity, partial_qty)
                self.assertIsNone(runtime.call(
                    lambda owner: owner.store.get_open_robot_trade_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                ))
                runtime.close()
                book.set(SYMBOL, bid=actual_order.price + instrument.tick_size,
                         ask=actual_order.price + 2 * instrument.tick_size)
                runtime, _ = self.runtime(cache, book)
                _start_robot_monitor(runtime)
                second_trade = _wait_until(lambda: (
                    lambda t: t if t is not None and t.candidate_id == new_id else None
                )(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                    ACCOUNT, Symbol(SYMBOL),
                ))))
                self.assertEqual(second_trade.entry_quantity, partial_qty)
                self.assertEqual(limit(new_id).filled_quantity, partial_qty)
                self.assertEqual(limit(new_id).status, "cancelled")
                self.assertNotEqual(first_trade.trade_id, second_trade.trade_id)
                self.assertEqual((second_trade.pattern, second_trade.entry_path),
                                 ("L-shape", "LIMIT"))
                second_protection = _wait_until(protection)
                self.assertGreater(second_protection.take_profit, second_trade.average_entry)

                # Crash/restart WHILE retry #2 is OPEN and STOP/TAKE-armed:
                # the canonical PAPER DB must retain one trade, same STOP/TAKE,
                # same attempt slot and no duplicated entry execution.
                entry_executions = runtime.call(
                    lambda owner: owner.store.load_executions_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                )
                runtime.close()
                runtime, _ = self.runtime(closed_candle, book)
                recovered_trade = runtime.call(
                    lambda owner: owner.store.get_open_robot_trade_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                )
                self.assertIsNotNone(recovered_trade)
                self.assertEqual(recovered_trade.trade_id, second_trade.trade_id)
                recovered_protection = _wait_until(protection)
                self.assertEqual(recovered_protection.stop_loss, second_protection.stop_loss)
                self.assertEqual(recovered_protection.take_profit, second_protection.take_profit)
                self.assertEqual(
                    len(runtime.call(lambda owner: owner.store.load_executions_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ))),
                    len(entry_executions),
                )
                self.assertEqual(runtime.call(lambda owner: owner.store._connection.execute(
                    "SELECT count(*) FROM robot_reentry_attempts"
                ).fetchone()[0]), 2)

                # Canonical TAKE closes the retry; the Trading Diary derives
                # all financial values from real executions, not duplicates.
                exit_bid = second_protection.take_profit + instrument.tick_size
                exit_ask = exit_bid + instrument.tick_size
                book.set(SYMBOL, bid=exit_bid, ask=exit_ask)
                event2 = _event_book(SYMBOL, bid=exit_bid, ask=exit_ask)
                runtime.call(lambda owner: owner.process_robot_market_event(
                    SYMBOL, event2, event_id="reentry-second-take",
                    received_at_ms=event2.received_at_ms,
                ))
                taken = _wait_until(lambda: (lambda t: t if t and t.exit_time_ms else None)(
                    runtime.call(lambda owner: owner.store.get_robot_trade(second_trade.trade_id)),
                ))
                self.assertEqual(taken.exit_reason, "TAKE")
                self.assertEqual(candidate(new_id).status, "CLOSED")

                journal = ReentryDiaryReader(self.db).load()
                self.assertEqual(len(journal), 1)
                self.assertEqual([a.pattern for a in journal[0].attempts],
                                 ["MIRROR", "L-shape"])
                self.assertEqual([a.exit_reason for a in journal[0].attempts],
                                 ["STOP", "TAKE"])
                self.assertEqual(journal[0].filled_attempt_count, 2)
                self.assertIsNotNone(stopped.fees_costs_usdt)
                self.assertIsNotNone(taken.fees_costs_usdt)
                net_first = stopped.realized_pnl_usdt - stopped.fees_costs_usdt
                net_second = taken.realized_pnl_usdt - taken.fees_costs_usdt
                self.assertEqual(
                    [a.known_net_pnl_usdt for a in journal[0].attempts],
                    [net_first, net_second],
                )
                self.assertEqual(journal[0].known_net_pnl_usdt, net_first + net_second)
                self.assertLess(net_first, 0)
                self.assertGreater(net_second, 0)
                executions = runtime.call(
                    lambda owner: owner.store.load_executions_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                )
                self.assertGreaterEqual(len(executions), 4)
                self.assertEqual(
                    sum((fill.fee for fill in executions), Decimal("0")),
                    stopped.fees_costs_usdt + taken.fees_costs_usdt,
                )

                # Reboot from the SAME SQLite and confirm no repeat submission.
                runtime.close()
                runtime, _ = self.runtime(closed_candle, book)
                _start_robot_monitor(runtime)
                time.sleep(0.25)
                after = runtime.call(lambda owner: owner.store.load_executions_for_symbol(
                    ACCOUNT, Symbol(SYMBOL),
                ))
                self.assertEqual(len(after), len(executions))
                self.assertIsNone(runtime.call(lambda owner: owner.store.get_open_robot_trade_for_symbol(
                    ACCOUNT, Symbol(SYMBOL),
                )))
                self.assertEqual(candidate(new_id).status, "CLOSED")
            finally:
                runtime.close()


    def test_mirror_stop_then_fresh_wedge_retries_through_real_limit_and_protection(self):
        """Existing Robot monitor owns Wedge breakout/retest/LIMIT after a real STOP."""
        from scanner_geometry_cursor import build_scanner_geometry_cursor_anchor
        import robot_state_machine
        import robot_candidate_store
        from terminal.application.robot_autopilot_shadow import (
            SOURCE_SCANNER, admit_arrived_auto_candidate,
        )

        with mock.patch.dict(os.environ, {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}):
            tl = self.timeline
            self.assertEqual(self.scan(tl.breakout_open + 2 * FIVE)["new_candidates"], 1)
            arrivals = self.scan(tl.t)["standalone_handoffs"]
            self.assertEqual(len(arrivals), 1)
            first_id = arrivals[0]
            feed = _RobotCandle()
            cache = CachedClosedCandleProvider(max_age_s=60)
            cache._fetch = feed
            book = _MutableBookProvider()
            book.set(SYMBOL, bid=Decimal("105.3"), ask=Decimal("105.4"))
            runtime, instrument = self.runtime(cache, book)
            try:
                self.assertEqual(start_robot(database_path=self.db).recovery_status, "READY")
                with SQLiteStore.open(self.db) as store:
                    ap = store.get_robot_autopilot_state(ACCOUNT)
                    store.update_robot_autopilot_state(
                        ACCOUNT, mode="PAPER_AUTO", expected_version=ap.version,
                        updated_at_ms=int(time.time() * 1000),
                    )
                    initial = admit_arrived_auto_candidate(
                        store, ACCOUNT, source=SOURCE_SCANNER, candidate_ref=first_id,
                        protection_healthy=lambda: True, candidate_fresh=lambda *_: True,
                        candidate_store_dir=self.candidates,
                        clock_ms=lambda: int(time.time() * 1000),
                        daily_loss_gate_enabled=False,
                    )
                    self.assertEqual(initial.result.outcome, OUTCOME_ALLOW)
                _start_robot_monitor(runtime)

                def record(cid):
                    return runtime.call(lambda owner: owner.store.get_robot_candidate(cid))

                def order(cid):
                    state = (record(cid).robot_state or {}).get("execution") or {}
                    oid = state.get("limit_order_id")
                    return runtime.call(lambda owner: owner.store.get_paper_limit(oid, ACCOUNT)) if oid else None

                first_limit = _wait_until(lambda: order(first_id))
                book.set(SYMBOL, bid=first_limit.price - instrument.tick_size,
                         ask=first_limit.price)
                first_trade = _wait_until(lambda: runtime.call(
                    lambda owner: owner.store.get_open_robot_trade_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ),
                ))
                key = PositionKey(ACCOUNT, Category.LINEAR, Symbol(SYMBOL), 0)
                def protected():
                    projection = runtime.call(
                        lambda owner: owner.store.get_protection_projection(key),
                    )
                    return projection if projection and projection.stop_loss and projection.take_profit else None

                initial_protection = _wait_until(protected)
                stop_bid = initial_protection.stop_loss - instrument.tick_size
                book.set(SYMBOL, bid=stop_bid, ask=initial_protection.stop_loss)
                stop_book = _event_book(
                    SYMBOL, bid=stop_bid, ask=initial_protection.stop_loss,
                )
                runtime.call(lambda owner: owner.process_robot_market_event(
                    SYMBOL, stop_book, event_id="wedge-reentry-original-stop",
                    received_at_ms=stop_book.received_at_ms,
                ))
                stopped = _wait_until(lambda: (
                    lambda trade: trade if trade and trade.exit_time_ms else None
                )(runtime.call(lambda owner: owner.store.get_robot_trade(first_trade.trade_id))))
                self.assertEqual(stopped.exit_reason, "STOP")
                self.assertEqual(record(first_id).status, "CLOSED")

                # Freeze a fresh Wedge with its own closed 1m source cursor.
                # A small overlapping corridor is structurally compatible
                # with the original MIRROR STOP-to-TAKE thesis.
                source_open = (stopped.exit_time_ms // 60_000 + 1) * 60_000
                snapshot = {
                    "symbol": SYMBOL, "pattern": "Falling Wedge",
                    "geometry": {
                        "upper_line": {"slope": -0.1, "intercept": 115},
                        "lower_line": {"slope": -0.05, "intercept": 109},
                        "current_index": 100,
                        "apex": {"index": 120, "price": 103,
                                 "valid_intersection": True},
                        "touches": {
                            "lower_touch_points": [
                                {"price": 103.5, "counted": True},
                                {"price": 103.7, "counted": True},
                            ],
                            "upper_touch_points": [
                                {"price": 105.5, "counted": True},
                                {"price": 105.8, "counted": True},
                            ],
                        },
                        "pair_metrics": {"reference_price": 105, "start_width": 6},
                    },
                    "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                        geometry_index=100, source_candle_time_ms=source_open,
                        timeframe="1",
                    ),
                }
                verified_now = source_open + 5 * 60_000
                mock_clock = mock.patch("time.time", lambda: verified_now / 1000)
                mock_clock.start()
                self.addCleanup(mock_clock.stop)
                robot_candidate_store.create_signal_snapshot(
                    snapshot, timeframe="1", store_dir=self.candidates,
                    candidate_id="wedge-reentry-second",
                    created_at="2026-11-02T00:00:00+00:00",
                )
                admitted = runtime.call(lambda owner: admit_arrived_auto_candidate(
                    owner.store, ACCOUNT, source=SOURCE_SCANNER,
                    candidate_ref="wedge-reentry-second",
                    protection_healthy=lambda: True, candidate_fresh=lambda *_: True,
                    candidate_store_dir=self.candidates,
                    clock_ms=lambda: verified_now, daily_loss_gate_enabled=False,
                ))
                self.assertIsNotNone(admitted)
                self.assertEqual(admitted.result.outcome, OUTCOME_ALLOW, admitted.result)
                second_id = admitted.candidate.candidate_id
                attempts = runtime.call(lambda owner: owner.store._connection.execute(
                    "SELECT candidate_id,attempt_index FROM robot_reentry_attempts ORDER BY attempt_index",
                ).fetchall())
                self.assertEqual([tuple(item) for item in attempts], [
                    (first_id, 1), (second_id, 2),
                ])
                self.assertIsNone(runtime.call(lambda owner:
                    owner.store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol(SYMBOL))
                ))

                def phase(target):
                    current = record(second_id)
                    return current if (current.robot_state or {}).get("phase") == target else None
                _wait_until(lambda: phase(robot_state_machine.PHASE_WAITING_BREAKOUT))
                feed.set({
                    "time_ms": source_open + 2 * 60_000,
                    "high": 105.5, "low": 104.5, "close": 105.2,
                })
                cache.warm([SYMBOL])
                _wait_until(lambda: phase(robot_state_machine.PHASE_WAITING_RETEST))
                feed.set({
                    "time_ms": source_open + 3 * 60_000,
                    "high": 105.3, "low": 104.4, "close": 105.0,
                })
                cache.warm([SYMBOL])
                _wait_until(lambda: phase(robot_state_machine.PHASE_RETEST_DETECTED))
                retry_limit = _wait_until(lambda: order(second_id))
                self.assertNotEqual(retry_limit.order_id, first_limit.order_id)
                self.assertEqual(retry_limit.filled_quantity, 0)
                retry_bid = retry_limit.price - instrument.tick_size
                book.set(SYMBOL, bid=retry_bid, ask=retry_limit.price)
                # The isolated harness has no live WS hub. Feed this immutable
                # executable book through the production ordered owner path.
                fill_book = _event_book(
                    SYMBOL, bid=retry_bid, ask=retry_limit.price,
                )
                runtime.call(lambda owner: owner.process_robot_market_event(
                    SYMBOL, fill_book, event_id="wedge-reentry-second-fill",
                    received_at_ms=fill_book.received_at_ms,
                ))
                second_trade = runtime.call(lambda owner:
                    owner.store.get_open_robot_trade_for_symbol(
                        ACCOUNT, Symbol(SYMBOL),
                    ))
                if second_trade is None:
                    diagnostic = runtime.call(lambda owner: {
                        "candidate_status": owner.store.get_robot_candidate(second_id).status,
                        "candidate_state": owner.store.get_robot_candidate(second_id).robot_state,
                        "limit": str(owner.store.get_paper_limit(
                            retry_limit.order_id.value, ACCOUNT,
                        )),
                        "fenced_ids": sorted(owner._robot_entry_limit_ids_fenced_by_admission(
                            Symbol(SYMBOL),
                            owner.store.load_active_paper_limits(ACCOUNT, Symbol(SYMBOL)),
                        )),
                        "robot_state": str(owner.store.get_robot_runtime_state(ACCOUNT)),
                        "position": str(owner.store.get_position_projection(key)),
                    })
                    self.fail(f"new Wedge LIMIT was not filled: {diagnostic}")
                self.assertEqual(second_trade.pattern, "Falling Wedge")
                self.assertEqual(second_trade.entry_path, "LIMIT")
                self.assertNotEqual(second_trade.trade_id, first_trade.trade_id)
                second_protection = _wait_until(protected)
                self.assertLess(second_protection.stop_loss, second_trade.average_entry)
                self.assertGreater(second_protection.take_profit, second_trade.average_entry)
                self.assertEqual(runtime.call(lambda owner:
                    owner.store._connection.execute(
                        "SELECT COUNT(*) FROM robot_reentry_attempts",
                    ).fetchone()[0],
                ), 2)

                # A protected retry must also EXIT through the real matcher:
                # OPEN+STOP/TAKE alone is not a completed PAPER lifecycle.
                exit_bid = second_protection.take_profit + instrument.tick_size
                exit_ask = exit_bid + instrument.tick_size
                book.set(SYMBOL, bid=exit_bid, ask=exit_ask)
                take_book = _event_book(SYMBOL, bid=exit_bid, ask=exit_ask)
                runtime.call(lambda owner: owner.process_robot_market_event(
                    SYMBOL, take_book, event_id="wedge-reentry-second-take",
                    received_at_ms=take_book.received_at_ms,
                ))
                taken = _wait_until(lambda: (lambda trade:
                    trade if trade and trade.exit_time_ms else None
                )(runtime.call(lambda owner:
                    owner.store.get_robot_trade(second_trade.trade_id)
                )))
                self.assertEqual(taken.exit_reason, "TAKE")
                self.assertEqual(record(second_id).status, "CLOSED")
                self.assertIsNone(runtime.call(lambda owner:
                    owner.store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol(SYMBOL))
                ))

                diary = ReentryDiaryReader(self.db).load()
                self.assertEqual(len(diary), 1)
                self.assertEqual(
                    [attempt.pattern for attempt in diary[0].attempts],
                    ["MIRROR", "Falling Wedge"],
                )
                self.assertEqual(
                    [attempt.exit_reason for attempt in diary[0].attempts],
                    ["STOP", "TAKE"],
                )
                self.assertEqual(diary[0].filled_attempt_count, 2)
                self.assertIsNotNone(stopped.fees_costs_usdt)
                self.assertIsNotNone(taken.fees_costs_usdt)
                net_first = stopped.realized_pnl_usdt - stopped.fees_costs_usdt
                net_second = taken.realized_pnl_usdt - taken.fees_costs_usdt
                self.assertEqual(
                    [attempt.known_net_pnl_usdt for attempt in diary[0].attempts],
                    [net_first, net_second],
                )
                self.assertEqual(diary[0].known_net_pnl_usdt, net_first + net_second)
                executions = runtime.call(lambda owner:
                    owner.store.load_executions_for_symbol(ACCOUNT, Symbol(SYMBOL))
                )
                self.assertEqual(
                    sum((fill.fee for fill in executions), Decimal("0")),
                    stopped.fees_costs_usdt + taken.fees_costs_usdt,
                )

                # Reopen this same PAPER DB: neither a duplicate order nor a
                # third campaign attempt may arise from the settled retry.
                runtime.close()
                runtime, _ = self.runtime(cache, book)
                _start_robot_monitor(runtime)
                time.sleep(0.25)
                self.assertEqual(len(runtime.call(lambda owner:
                    owner.store.load_executions_for_symbol(ACCOUNT, Symbol(SYMBOL))
                )), len(executions))
                self.assertEqual(record(second_id).status, "CLOSED")
                self.assertIsNone(runtime.call(lambda owner:
                    owner.store.get_open_robot_trade_for_symbol(ACCOUNT, Symbol(SYMBOL))
                ))
                self.assertEqual(runtime.call(lambda owner:
                    owner.store._connection.execute(
                        "SELECT COUNT(*) FROM robot_reentry_attempts",
                    ).fetchone()[0]
                ), 2)
            finally:
                runtime.close()


@pytest.mark.parametrize("case", (
    "pristine", "stale_confirmation", "missing_flat", "missing_flat_revision",
    "missing_flat_no_execution_key", "execution_intent", "null_execution",
    "cancelled_limit", "active_limit", "other_approved",
    "missing_flat_native_apex", "native_apex", "native_apex_expired",
    "native_apex_unknown_reason", "native_apex_order_intent",
    "native_apex_bad_time", "native_apex_wrong_pattern", "native_apex_wrong_phase",
    "native_apex_cancelled_limit", "native_apex_stale_confirmation",
    "native_apex_x2_observed", "native_apex_x2_bad_time",
    "native_apex_x2_missing_time", "native_apex_x2_foreign_snapshot",
    "native_apex_x2_stale_confirmation", "native_apex_x2_order_intent",
))
def test_initial_reservation_requires_pristine_terminal_proof(tmp_path, case):
    """Only never-submitted terminal initial reservations release a fresh entry."""
    from terminal.application.robot_reentry_adapter import (
        automatic_reentry_proposal, ReentryProposalRejected,
    )
    from terminal.domain.models import TradingAccountId, OrderId, OrderSide
    from tests.test_stop_reentry_adapter import lshape, wedge

    account = TradingAccountId("paper")
    symbol = Symbol("LABUSDT")
    with SQLiteStore.open(tmp_path / "paper.sqlite3") as store:
        store.initialize_paper_account(account, Decimal("5000"), updated_at_ms=1)
        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=2)
        store.update_robot_runtime_state(
            account, mode="ROBOT_RUNNING", recovery_status="READY",
            reason=None, expected_version=runtime.version, updated_at_ms=3,
        )
        native_apex = "native_apex" in case
        old_snapshot = lshape(breakout_ms=120_000)
        if native_apex and case != "native_apex_wrong_pattern":
            old_snapshot = wedge(close_open_ms=120_000)
            old_snapshot["geometry"]["apex"]["index"] = 13
        first = store.create_robot_candidate(
            candidate_id="first", trading_account_id=account,
            symbol=symbol, status="APPROVED", signal_snapshot=old_snapshot,
            approved_at_ms=200_000, updated_at_ms=200_000,
        )
        with store.robot_admission_transaction():
            proposal = automatic_reentry_proposal(
                store, account, candidate_id="first", symbol=symbol,
                snapshot=old_snapshot, now_ms=200_000,
            )
            assert proposal is not None
            assert store.create_robot_reentry_campaign(
                account=account, campaign_id=proposal.campaign_id,
                first_candidate_id="first", direction=proposal.direction,
                frozen_thesis_sha256=proposal.frozen_thesis_sha256,
                original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                reserved_risk_usdt=proposal.reserved_risk_usdt,
                reserved_at_ms=200_000,
            )
        current = store.get_robot_candidate("first")
        terminal_state = {"phase": "INVALIDATED"}
        if case != "missing_flat_no_execution_key":
            terminal_state["execution"] = (
                {"limit_order_id": "unresolved-intent"} if case == "execution_intent"
                else None if case == "null_execution" else {}
            )
        terminal_status = "INVALIDATED"
        if native_apex:
            terminal_state = {
                "phase": "WAITING_BREAKOUT",
                "execution": {
                    "stopped_without_entry_at_ms": 300_000,
                    "stopped_without_entry_reason": "WEDGE_IMPULSE_APEX_REACHED",
                },
            }
            if case == "native_apex_expired" or "native_apex_x2" in case:
                terminal_status = "EXPIRED"
                terminal_state["phase"] = "EXPIRED_AT_APEX"
                if "native_apex_x2" in case:
                    terminal_state["wedge_monitoring"] = {
                        "version": 1, "status": "PENDING",
                        "snapshot_sha256": current.snapshot_sha256,
                        "terminal_at_ms": 300_000,
                    }
                    if case == "native_apex_x2_bad_time":
                        terminal_state["wedge_monitoring"]["terminal_at_ms"] = 299_999
                    elif case == "native_apex_x2_missing_time":
                        del terminal_state["wedge_monitoring"]["terminal_at_ms"]
                    elif case == "native_apex_x2_foreign_snapshot":
                        terminal_state["wedge_monitoring"]["snapshot_sha256"] = "0" * 64
                    elif case == "native_apex_x2_order_intent":
                        terminal_state["execution"]["limit_order_id"] = "unresolved-intent"
            elif case == "native_apex_unknown_reason":
                terminal_state["execution"]["stopped_without_entry_reason"] = "UNKNOWN"
            elif case == "native_apex_order_intent":
                terminal_state["execution"]["limit_order_id"] = "unresolved-intent"
            elif case == "native_apex_bad_time":
                terminal_state["execution"]["stopped_without_entry_at_ms"] = 199_999
            elif case == "native_apex_wrong_phase":
                terminal_state["phase"] = "RETEST_DETECTED"
        store.save_robot_candidate_state(
            "first", status=terminal_status, robot_state=terminal_state,
            expected_revision=current.state_revision, updated_at_ms=300_000,
        )
        if "native_apex_x2" in case:
            expired = store.get_robot_candidate("first")
            observed = dict(expired.robot_state)
            observed["wedge_monitoring"] = {
                **observed["wedge_monitoring"], "last_proven_index": 15,
                "end_reason": None,
            }
            store.save_robot_candidate_state(
                "first", status="EXPIRED", robot_state=observed,
                expected_revision=expired.state_revision, updated_at_ms=400_000,
            )
        if case in {"cancelled_limit", "active_limit", "native_apex_cancelled_limit"}:
            store.create_paper_limit(
                client_action_id="old-create", request_fingerprint="create",
                order_id=OrderId("old-limit"), order_link_id="old-link",
                trading_account_id=account, symbol=symbol, side=OrderSide.BUY,
                price=Decimal("100"), quantity=Decimal("1"), created_at_ms=250_000,
            )
            if case in {"cancelled_limit", "native_apex_cancelled_limit"}:
                store.cancel_paper_limit(
                    client_action_id="old-cancel", request_fingerprint="cancel",
                    order_id=OrderId("old-limit"), trading_account_id=account,
                    updated_at_ms=290_000,
                )
        if case == "other_approved":
            store.create_robot_candidate(
                candidate_id="other", trading_account_id=account, symbol=symbol,
                status="APPROVED", signal_snapshot=lshape(breakout_ms=240_000),
                approved_at_ms=300_000, updated_at_ms=300_000,
            )
        if case == "missing_flat_revision":
            with store.robot_admission_transaction():
                store._advance_paper_state_revision(account, symbol)
        if not case.startswith("missing_flat"):
            # Fixture only, matching the existing isolated STOP-reentry tests.
            store._connection.execute(
                """INSERT INTO position_projections (
                   trading_account_id,category,symbol,position_idx,side,quantity,
                   average_entry,realized_pnl,accumulated_fee,engaged_notional,
                   sync_state,version,updated_at_ms)
                   VALUES ('paper','linear','LABUSDT',0,'Flat','0',NULL,
                           '0','0','0','synced',1,300000)"""
            )
        terminal = store.get_robot_candidate("first")
        assert terminal.status == terminal_status
        assert not store.load_executions_for_symbol(account, symbol)
        assert not store.load_commands_for_symbol_since(account, symbol, 0)
        assert not store.load_robot_reentry_campaign_trades(account, "first")
        assert store.get_robot_reentry_attempt_index(account, "first") == 1
        snapshot = lshape(breakout_ms=240_000 if case in
                          {"stale_confirmation", "native_apex_stale_confirmation",
                           "native_apex_x2_stale_confirmation"} else 360_000)
        if case not in {"pristine", "missing_flat", "missing_flat_no_execution_key",
                        "missing_flat_native_apex", "native_apex", "native_apex_expired",
                        "native_apex_x2_observed"}:
            with pytest.raises(ReentryProposalRejected) as error, store.robot_admission_transaction():
                automatic_reentry_proposal(
                    store, account, candidate_id="second", symbol=symbol,
                    snapshot=snapshot, now_ms=420_000,
                )
            assert error.value.reason_code == "LAST_ATTEMPT_TRADE_UNPROVEN"
            assert store.get_robot_candidate("second") is None
        else:
            with store.robot_admission_transaction():
                proposal = automatic_reentry_proposal(
                    store, account, candidate_id="second", symbol=symbol,
                    snapshot=snapshot, now_ms=420_000,
                )
                assert proposal is not None
                assert proposal.previous_stop_exec_id is None
                assert proposal.original_risk_budget_usdt is not None
                store.create_robot_candidate(
                    candidate_id="second", trading_account_id=account, symbol=symbol,
                    status="APPROVED", signal_snapshot=snapshot,
                    approved_at_ms=420_000, updated_at_ms=420_000,
                )
                assert store.create_robot_reentry_campaign(
                    account=account, campaign_id=proposal.campaign_id,
                    first_candidate_id="second", direction=proposal.direction,
                    frozen_thesis_sha256=proposal.frozen_thesis_sha256,
                    original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                    reserved_risk_usdt=proposal.reserved_risk_usdt,
                    reserved_at_ms=420_000,
                )
            assert store.get_robot_reentry_attempt_index(account, "second") == 1
            assert store.get_robot_candidate("first") == terminal
        assert store.get_robot_reentry_attempt_index(account, "first") == 1


class FreshPrimaryAdmissionE2E(MirrorStandaloneHarness):
    def test_fresh_entry_after_unsubmitted_terminal_candidate_through_paper_auto(self):
        from scanner_geometry_cursor import build_scanner_geometry_cursor_anchor

        with mock.patch.dict(os.environ, {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}):
            tl = self.timeline
            self.scan(tl.breakout_open + 2 * FIVE)
            arrivals = self.scan(tl.t)["standalone_handoffs"]
            self.assertEqual(len(arrivals), 1)
            first_id = arrivals[0]
            book = _MutableBookProvider()
            book.set(SYMBOL, bid=Decimal("105.3"), ask=Decimal("105.4"))
            runtime, _ = self.runtime(_RobotCandle(), book)
            try:
                self.assertEqual(start_robot(database_path=self.db).recovery_status, "READY")
                with SQLiteStore.open(self.db) as store:
                    now = int(time.time() * 1000)
                    ap = store.get_robot_autopilot_state(ACCOUNT)
                    store.update_robot_autopilot_state(
                        ACCOUNT, mode="PAPER_AUTO", expected_version=ap.version,
                        updated_at_ms=now,
                    )
                    def admit(cid, at):
                        return admit_arrived_auto_candidate(
                            store, ACCOUNT, source=SOURCE_SCANNER, candidate_ref=cid,
                            protection_healthy=lambda: True, candidate_fresh=lambda *_: True,
                            candidate_store_dir=self.candidates, clock_ms=lambda: at,
                            daily_loss_gate_enabled=False,
                        )
                    first = admit(first_id, now)
                    self.assertEqual(first.result.outcome, OUTCOME_ALLOW, first.result)
                    original = store.get_robot_candidate(first_id)
                    key = PositionKey(ACCOUNT, Category.LINEAR, Symbol(SYMBOL), 0)
                    self.assertIsNone(store.get_position_projection(key))
                    self.assertEqual(store.get_paper_state_revision(ACCOUNT, Symbol(SYMBOL)), 0)
                    # Fixture terminates the admitted candidate before the
                    # monitor runs. No order, command, projection or fill is fabricated.
                    terminal_ms = now + 1
                    terminal = store.save_robot_candidate_state(
                        first_id, status="INVALIDATED",
                        robot_state=dict(original.robot_state, phase="INVALIDATED"),
                        expected_revision=original.state_revision,
                        updated_at_ms=terminal_ms,
                    )
                    self.assertEqual(terminal.status, "INVALIDATED")
                    source_open = (terminal_ms // 60_000 + 1) * 60_000
                    verified_now = source_open + 60_000 + 1000
                    snapshot = {
                        "symbol": SYMBOL, "pattern": "Falling Wedge",
                        "geometry": {
                            "upper_line": {"slope": -0.1, "intercept": 115},
                            "lower_line": {"slope": -0.05, "intercept": 109},
                            "current_index": 100,
                            "apex": {"index": 120, "price": 103, "valid_intersection": True},
                            "touches": {
                                "lower_touch_points": [
                                    {"price": 103.5, "counted": True},
                                    {"price": 103.7, "counted": True},
                                ],
                                "upper_touch_points": [
                                    {"price": 105.5, "counted": True},
                                    {"price": 105.8, "counted": True},
                                ],
                            },
                            "pair_metrics": {"reference_price": 105, "start_width": 6},
                        },
                        "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                            geometry_index=100, source_candle_time_ms=source_open, timeframe="1",
                        ),
                    }
                    second_id = "fresh-primary-after-terminal"
                    robot_candidate_store.create_signal_snapshot(
                        snapshot, timeframe="1", store_dir=self.candidates,
                        candidate_id=second_id, created_at="2026-11-02T00:00:00+00:00",
                    )
                    with mock.patch("time.time", lambda: verified_now / 1000):
                        second = admit(second_id, verified_now)
                    self.assertEqual(second.result.outcome, OUTCOME_ALLOW, second.result)
                    self.assertEqual(second.candidate.candidate_id, second_id)
                    self.assertEqual(store.get_robot_candidate(first_id), terminal)
                    attempts = store._connection.execute(
                        """SELECT candidate_id, campaign_id, attempt_index, previous_stop_exec_id
                           FROM robot_reentry_attempts ORDER BY reserved_at_ms"""
                    ).fetchall()
                    self.assertEqual(len(attempts), 2)
                    self.assertEqual([(r["candidate_id"], r["attempt_index"], r["previous_stop_exec_id"])
                                      for r in attempts], [(first_id, 1, None), (second_id, 1, None)])
                    self.assertNotEqual(attempts[0]["campaign_id"], attempts[1]["campaign_id"])
                    self.assertIsNone(store.get_position_projection(key))
                    self.assertFalse(store.load_executions_for_symbol(ACCOUNT, Symbol(SYMBOL)))
            finally:
                runtime.close()

@pytest.mark.parametrize(("family", "phase", "reason", "case"), (
    ("mirror", "RETEST_DETECTED", "ROBOT_STOPPED before L-shape entry submission", "valid"),
    ("lshape", "RETEST_DETECTED", "ROBOT_STOPPED before L-shape entry submission", "valid"),
    ("mirror", "RETEST_DETECTED", "ROBOT_STOPPED before L-shape entry submission", "intent"),
    ("mirror", "WAITING_BREAKOUT", "ROBOT_STOPPED before L-shape entry submission", "wrong_phase"),
    ("wedge", "RETEST_DETECTED", "SKIPPED_POOR_RR", "valid"),
    ("wedge", "RETEST_DETECTED", "SKIPPED_POOR_RR", "intent"),
    ("wedge", "RETEST_DETECTED", "SKIPPED_POOR_RR", "bad_rr"),
    ("wedge", "RETEST_DETECTED", "SKIPPED_POOR_RR", "cancelled_limit"),
    ("mirror", "RETEST_DETECTED", "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid", "valid"),
    ("mirror", "RETEST_DETECTED", "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid", "intent"),
    ("mirror", "RETEST_DETECTED", "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid", "bad_mirror_decision"),
    ("mirror", "RETEST_DETECTED", "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid", "bad_mirror_timestamp"),
    ("mirror", "RETEST_DETECTED", "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid", "cancelled_limit"),
    ("mirror", "L_SHAPE_INVALIDATED", "mirror_error:CandleSourceUnavailable", "valid"),
    ("mirror", "L_SHAPE_INVALIDATED", "mirror_error:CandleSourceUnavailable", "intent"),
    ("mirror", "L_SHAPE_INVALIDATED", "mirror_error:CandleSourceUnavailable", "bad_deferred_time"),
    ("mirror", "L_SHAPE_INVALIDATED", "mirror_error:CandleSourceUnavailable", "unknown_deferred_reason"),
    ("mirror", "RETEST_DETECTED", "mirror_error:CandleSourceUnavailable", "wrong_phase"),
    ("lshape", "RETEST_DETECTED", "SKIPPED_POOR_RR", "valid"),
    ("lshape", "RETEST_DETECTED", "SKIPPED_POOR_RR", "intent"),
    ("lshape", "RETEST_DETECTED", "SKIPPED_POOR_RR", "bad_rr"),
    ("lshape", "RETEST_DETECTED", "SKIPPED_POOR_RR", "bad_rr_detail"),
    ("lshape", "RETEST_DETECTED", "SKIPPED_POOR_RR", "cancelled_limit"),
    ("double", "RETEST_DETECTED", "SKIPPED_POOR_RR", "valid"),
    ("box", "BOX_ENTRY_READY", "ROBOT_STOPPED before Box impulse entry", "valid"),
    ("box", "BOX_ENTRY_READY", "ROBOT_STOPPED before Box impulse entry", "intent"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "valid"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "foreign_source"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_valid"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_bad_clock"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_wrong_error"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_bad_count"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_attached"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_intent"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_foreign_source"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_active_limit"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_cancelled_limit"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_revision"),
    ("box", "BOX_ENTRY_READY", "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT", "diagnostic_stale_confirmation"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "valid"),
    ("mirror", "RETEST_DETECTED", "L_SHAPE_TARGET_REACHED_BEFORE_ENTRY", "valid"),
    ("mirror", "RETEST_DETECTED", "L_SHAPE_STOP_REACHED_BEFORE_ENTRY", "valid"),
    ("mirror", "RETEST_DETECTED", "L_SHAPE_STOP_AND_TARGET_REACHED_BEFORE_ENTRY", "valid"),
    ("mirror", "RETEST_DETECTED", "ROBOT_STOPPED before MIRROR impulse", "valid"),
    ("lshape", "L_SHAPE_WAITING_RETEST", "L_SHAPE_TARGET_REACHED_BEFORE_ENTRY", "valid"),
    ("lshape", "L_SHAPE_WAITING_RETEST", "ROBOT_STOPPED before L-shape impulse", "valid"),
    ("wedge", "WAITING_BREAKOUT", "ROBOT_STOPPED before Wedge impulse", "valid"),
    ("wedge", "WAITING_RETEST", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "valid"),
    ("wedge", "WAITING_BREAKOUT", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "valid"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "valid"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_valid"),
    ("wedge", "RETEST_DETECTED", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "late_valid"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_intent"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_wrong_mode"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_bad_receipt_time"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_cancelled_limit"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_active_limit"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_stale_confirmation"),
    ("wedge", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_revision"),
    ("wedge", "WAITING_RETEST", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_wrong_phase"),
    ("lshape", "RETEST_DETECTED", "FROZEN_RECONCILING before Wedge entry (no order, fill or exposure)", "late_wrong_pattern"),
    ("wedge", "RETEST_DETECTED", "UNKNOWN", "late_unknown_reason"),
    ("wedge", "RETEST_DETECTED", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "intent"),
    ("wedge", "WAITING_RETEST", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "cancelled_limit"),
    ("wedge", "WAITING_RETEST", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "bad_receipt_time"),
    ("wedge", "BOX_ENTRY_READY", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "wrong_phase"),
    ("mirror", "RETEST_DETECTED", "ROBOT_STOPPED before Wedge entry (no order, fill or exposure)", "foreign_reason"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "missing_retest"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "future_retest"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "bad_receipt_time"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "stale_confirmation"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "intent"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "cancelled_limit"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "active_limit"),
    ("mirror", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "expired_status"),
    ("mirror", "WAITING_BREAKOUT", "MIRROR_FIRST_RETEST_BEFORE_FILL", "wrong_phase"),
    ("lshape", "RETEST_DETECTED", "MIRROR_FIRST_RETEST_BEFORE_FILL", "wrong_pattern"),
    ("mirror", "RETEST_DETECTED", "UNKNOWN", "unknown_reason"),
    ("mirror", "RETEST_DETECTED", "WEDGE_IMPULSE_APEX_REACHED", "foreign_reason"),
))
def test_native_pre_entry_receipt_preserves_pristine_proof(tmp_path, family, phase, reason, case):
    """Native audit-only retirement is not an execution or a STOP budget reset."""
    from terminal.application.robot_reentry_adapter import (
        automatic_reentry_proposal, ReentryProposalRejected,
    )
    from terminal.domain.models import TradingAccountId, OrderId, OrderSide
    from tests.test_stop_reentry_adapter import lshape, mirror, wedge

    account, symbol = TradingAccountId("paper"), Symbol("LABUSDT")
    from tests.test_stop_reentry_box_handoff import compatible_retry_box_plan
    old_snapshot = {"mirror": mirror, "lshape": lshape, "wedge": wedge,
                    "double": lshape, "box": compatible_retry_box_plan}[family]()
    if family == "double":
        old_snapshot["pattern"] = "Double Top"
    if family == "box":
        old_snapshot["decision_time_ms"] = 600_000
    reserved_ms, retired_ms, now_ms = 1_100_000, 1_200_000, 1_320_000
    with SQLiteStore.open(tmp_path / "paper.sqlite3") as store:
        store.initialize_paper_account(account, Decimal("5000"), updated_at_ms=1)
        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=2)
        store.update_robot_runtime_state(
            account, mode="ROBOT_RUNNING", recovery_status="READY",
            reason=None, expected_version=runtime.version, updated_at_ms=3,
        )
        if family == "box":
            source, _ = store.save_box_plan_only(snapshot=old_snapshot, created_at_ms=600_001)
            first, created = store.handoff_box_plan_to_robot(
                source.candidate_id, symbol=symbol,
                expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=reserved_ms)
        else:
            first, created = store.create_robot_candidate(
                candidate_id="first", trading_account_id=account,
                symbol=symbol, status="APPROVED", signal_snapshot=old_snapshot,
                approved_at_ms=reserved_ms, updated_at_ms=reserved_ms,
            )
        assert created
        with store.robot_admission_transaction():
            # Historical Double attempts exist but may no longer be proposed
            # by the current adapter. Seed the historical reservation only.
            original = automatic_reentry_proposal(
                store, account, candidate_id=first.candidate_id, symbol=symbol,
                snapshot=lshape() if family == "double" else old_snapshot, now_ms=reserved_ms,
            )
            assert original is not None
            assert store.create_robot_reentry_campaign(
                account=account, campaign_id=original.campaign_id,
                first_candidate_id=first.candidate_id, direction=original.direction,
                frozen_thesis_sha256=original.frozen_thesis_sha256,
                original_risk_budget_usdt=original.original_risk_budget_usdt,
                reserved_risk_usdt=original.reserved_risk_usdt, reserved_at_ms=reserved_ms,
            )

        execution = {
            "stopped_without_entry_at_ms": retired_ms,
            "stopped_without_entry_reason": reason,
        }
        if case.startswith("late_"):
            execution["entry_mode"] = (
                "UNKNOWN" if case == "late_wrong_mode" else "LATE_ADMISSION_MARKET"
            )
        if reason == "MIRROR mirror_formation_stop_exceeds_1p5_percent_or_invalid":
            execution["mirror"] = {
                "strategy_id": "MIRROR_RETEST",
                "decision": "ATTACHED" if case == "bad_mirror_decision" else "BLOCKED",
                "mode": "STANDALONE",
                "reason": "mirror_formation_stop_exceeds_1p5_percent_or_invalid",
                "decided_at_ms": retired_ms + 1 if case == "bad_mirror_timestamp" else retired_ms - 1,
            }
        if reason == "mirror_error:CandleSourceUnavailable":
            execution = {
                "mirror_deferred_at_ms": reserved_ms - 1 if case == "bad_deferred_time" else retired_ms - 1,
                "mirror_deferred_reason": "unknown" if case == "unknown_deferred_reason" else reason,
            }
        if reason == "SKIPPED_POOR_RR":
            execution["entry_rr_filter"] = {
                "entry_price": "100", "stop_price": "99", "take_price": "101",
                "rr": "3" if case == "bad_rr" else "0.9", "min_rr": "2",
            }
            if case == "bad_rr_detail":
                execution["entry_rr_filter"]["order_id"] = "unknown"
        if reason == "RECONCILED_NEVER_STARTED_BOX_NO_BASELINE_FLAT":
            del execution["stopped_without_entry_at_ms"]
        if case.startswith("diagnostic_"):
            error = "Box ownership requires reconciled FLAT position and journal"
            execution.update({
                "attempt_count": 413,
                "last_attempt_at_ms": retired_ms + 1 if case == "diagnostic_bad_clock" else retired_ms - 1,
                "last_execution_error": "unknown" if case == "diagnostic_wrong_error" else error,
                "paper_candidate_error": {
                    "consecutive": 414 if case == "diagnostic_bad_count" else 413,
                    "fingerprint": "PersistenceError:" + error,
                },
                "mirror": {
                    "strategy_id": "MIRROR_RETEST",
                    "decision": "ATTACHED" if case == "diagnostic_attached" else "NOT_ATTACHED",
                    "reason": "no_active_campaign",
                    "decided_at_ms": reserved_ms + 1,
                },
            })
            if case == "diagnostic_intent":
                execution["limit_order_id"] = "unresolved-intent"
        state = {**(first.robot_state or {}), "phase": phase, "execution": execution}
        if case in ("foreign_source", "diagnostic_foreign_source"):
            state["source_box_candidate_id"] = "foreign"
        if reason == "MIRROR_FIRST_RETEST_BEFORE_FILL" and case != "missing_retest":
            state["mirror_first_retest_event_ms"] = (
                retired_ms + 1 if case == "future_retest" else retired_ms - 1
            )
        if case in ("bad_receipt_time", "late_bad_receipt_time"):
            execution["stopped_without_entry_at_ms"] = reserved_ms - 1
        if case in ("intent", "late_intent"):
            execution["limit_order_id"] = "unresolved-intent"
        terminal = store.save_robot_candidate_state(
            first.candidate_id, status="EXPIRED" if case == "expired_status" else "INVALIDATED",
            robot_state=state, expected_revision=first.state_revision, updated_at_ms=retired_ms,
        )
        if case in ("late_revision", "diagnostic_revision"):
            with store.robot_admission_transaction():
                store._advance_paper_state_revision(account, symbol)
        if case in ("cancelled_limit", "active_limit", "late_cancelled_limit", "late_active_limit",
                    "diagnostic_active_limit", "diagnostic_cancelled_limit"):
            store.create_paper_limit(
                client_action_id="old-create", request_fingerprint="create",
                order_id=OrderId("old-limit"), order_link_id="old-link",
                trading_account_id=account, symbol=symbol, side=OrderSide.BUY,
                price=Decimal("100"), quantity=Decimal("1"), created_at_ms=reserved_ms + 1,
            )
            if case in ("cancelled_limit", "late_cancelled_limit", "diagnostic_cancelled_limit"):
                store.cancel_paper_limit(
                    client_action_id="old-cancel", request_fingerprint="cancel",
                    order_id=OrderId("old-limit"), trading_account_id=account,
                    updated_at_ms=retired_ms - 1,
                )
        snapshot = lshape(breakout_ms=1_140_000 if case in (
            "stale_confirmation", "late_stale_confirmation", "diagnostic_stale_confirmation"
        ) else 1_260_000)
        with store.robot_admission_transaction():
            if case not in ("valid", "late_valid", "diagnostic_valid"):
                with pytest.raises(ReentryProposalRejected) as error:
                    automatic_reentry_proposal(
                        store, account, candidate_id="second", symbol=symbol,
                        snapshot=snapshot, now_ms=now_ms,
                    )
                assert error.value.reason_code == "LAST_ATTEMPT_TRADE_UNPROVEN"
                assert store.get_robot_candidate("second") is None
            else:
                proposed = automatic_reentry_proposal(
                    store, account, candidate_id="second", symbol=symbol,
                    snapshot=snapshot, now_ms=now_ms,
                )
                assert proposed is not None
                assert proposed.campaign_id != original.campaign_id
                assert proposed.previous_stop_exec_id is None
                assert proposed.original_risk_budget_usdt == proposed.reserved_risk_usdt * 3
                store.create_robot_candidate(
                    candidate_id="second", trading_account_id=account,
                    symbol=symbol, status="APPROVED", signal_snapshot=snapshot,
                    approved_at_ms=now_ms, updated_at_ms=now_ms,
                )
                assert store.create_robot_reentry_campaign(
                    account=account, campaign_id=proposed.campaign_id,
                    first_candidate_id="second", direction=proposed.direction,
                    frozen_thesis_sha256=proposed.frozen_thesis_sha256,
                    original_risk_budget_usdt=proposed.original_risk_budget_usdt,
                    reserved_risk_usdt=proposed.reserved_risk_usdt, reserved_at_ms=now_ms,
                )
                assert store.get_robot_reentry_attempt_index(account, "second") == 1
        assert store.get_robot_candidate(first.candidate_id) == terminal
        assert store.get_robot_reentry_attempt_index(account, first.candidate_id) == 1
        assert not store.load_executions_for_symbol(account, symbol)

@pytest.mark.parametrize(("family", "case"), (
    ("box", "valid"),
    ("box", "active"),
    ("box", "wrong_cancel"),
    ("box", "foreign_order"),
    ("box", "market_intent"),
    ("box", "stale_confirmation"),
    ("wedge", "valid"),
    ("wedge", "amended"),
    ("wedge", "noop_amend"),
    ("wedge", "foreign_order"),
    ("wedge", "unknown_owner"),
    ("wedge", "wrong_cancel"),
    ("wedge", "active"),
))
def test_retired_initial_cancelled_orders_prove_zero_fill_without_reset(tmp_path, monkeypatch, family, case):
    import hashlib
    from robot_entry_limit import _stable_client_action_id, _stable_reprice_action_id
    from terminal.application.ikigai_box_first_grid import build_box_first_grid_specs
    from terminal.application.robot_reentry_adapter import (
        automatic_reentry_proposal, ReentryProposalRejected,
    )
    from terminal.domain.models import TradingAccountId, OrderId, OrderSide
    from tests.test_stop_reentry_adapter import lshape, wedge
    from tests.test_stop_reentry_box_handoff import compatible_retry_box_plan

    monkeypatch.setenv("BYBITSCANNER_STOP_REENTRY_AUTO", "1")
    account, symbol = TradingAccountId("paper"), Symbol("LABUSDT")
    reserved, retired, now = 1_100_000, 1_200_000, 1_320_000
    with SQLiteStore.open(tmp_path / "paper.sqlite3") as store:
        store.initialize_paper_account(account, Decimal("5000"), updated_at_ms=1)
        runtime = store.initialize_robot_runtime_state(account, updated_at_ms=2)
        runtime = store.update_robot_runtime_state(
            account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
            expected_version=runtime.version, updated_at_ms=3,
        )
        if family == "box":
            box_snapshot = compatible_retry_box_plan()
            # M5 confirmation at 900_000 precedes reservation at 1_100_000.
            box_snapshot["decision_time_ms"] = 600_000
            source, _ = store.save_box_plan_only(
                snapshot=box_snapshot, created_at_ms=600_001)
            first, _ = store.handoff_box_plan_to_robot(
                source.candidate_id, symbol=symbol,
                expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=reserved)
            snapshot = source.signal_snapshot
        else:
            snapshot = wedge()
            first, _ = store.create_robot_candidate(
                candidate_id="old-wedge", trading_account_id=account,
                symbol=symbol, status="APPROVED", signal_snapshot=snapshot,
                approved_at_ms=reserved, updated_at_ms=reserved)
        with store.robot_admission_transaction():
            original = automatic_reentry_proposal(
                store, account, candidate_id=first.candidate_id, symbol=symbol,
                snapshot=snapshot, now_ms=reserved)
            assert original is not None
            assert store.create_robot_reentry_campaign(
                account=account, campaign_id=original.campaign_id,
                first_candidate_id=first.candidate_id, direction=original.direction,
                frozen_thesis_sha256=original.frozen_thesis_sha256,
                original_risk_budget_usdt=original.original_risk_budget_usdt,
                reserved_risk_usdt=original.reserved_risk_usdt, reserved_at_ms=reserved)
        if family == "box":
            assert store.begin_box_attempt_ownership(source.candidate_id)
            specs = build_box_first_grid_specs(source, created_at_ms=reserved + 10)
            for spec in specs:
                store.create_box_owned_paper_limit(
                    source.candidate_id, role="ENTRY", slot=spec.slot,
                    client_action_id=spec.client_action_id,
                    request_fingerprint=spec.request_fingerprint, order_id=spec.order_id,
                    order_link_id=spec.order_link_id, trading_account_id=account,
                    symbol=symbol, side=spec.side, price=spec.price, quantity=spec.quantity,
                    created_at_ms=spec.created_at_ms)
            ids = [spec.order_id.value for spec in specs]
            state = {**first.robot_state, "execution": {
                "box_catchup": {"market_slots": [], "market_intents": [],
                                "limit_slots": [1, 2, 3, 4], "limit_order_ids": ids},
                "box_ownership_ready": True, "entry_admission_version": runtime.version,
                "entry_mode": "BOX_CATCHUP", "limit_order_ids": ids,
                "market_order_ids": ["unknown-market"] if case == "market_intent" else [],
                "mirror": {}, "source_box_candidate_id": source.candidate_id,
                "stopped_without_entry_reason":
                    "ROBOT_STOPPED after Box pending entries were cancelled",
            }}
        else:
            ids = ["old-wedge-limit"]
            oid = OrderId(ids[0])
            store.create_paper_limit(
                client_action_id=_stable_client_action_id(first.candidate_id, 120).value,
                request_fingerprint="create", order_id=oid, order_link_id="old-wedge-link",
                trading_account_id=account, symbol=symbol, side=OrderSide.BUY,
                price=Decimal("100"), quantity=Decimal("1"),
                created_at_ms=reserved + 10, robot_entry=case != "unknown_owner")
            if case in ("amended", "noop_amend"):
                store.amend_paper_limit(
                    client_action_id=_stable_reprice_action_id(first.candidate_id, oid.value, 125).value,
                    request_fingerprint="amend", order_id=oid, trading_account_id=account,
                    price=Decimal("101" if case == "amended" else "100"),
                    updated_at_ms=reserved + 20)
            state = {"phase": "RETEST_DETECTED", "direction": "LONG", "retest_index": 120,
                     "execution": {"entry_admission_version": runtime.version,
                                   "last_limit_index": 125, "limit_order_id": oid.value,
                                   "stopped_without_entry_at_ms": retired,
                                   "stopped_without_entry_reason": "ENTRY_LIMIT_INACTIVE_BEFORE_FILL"}}

        for i, oid in enumerate(ids):
            if case == "active" and i == len(ids) - 1:
                continue
            fingerprint = hashlib.sha256((symbol.value + "\x1f" + oid).encode()).hexdigest()
            store.cancel_paper_limit(
                client_action_id=f"cancel-{i}", request_fingerprint=(
                    "unproven" if case == "wrong_cancel" and i == 0 else fingerprint),
                order_id=OrderId(oid), trading_account_id=account,
                updated_at_ms=retired - 10 + i)
        terminal = store.save_robot_candidate_state(
            first.candidate_id, status="INVALIDATED", robot_state=state,
            expected_revision=first.state_revision, updated_at_ms=retired)
        if case == "foreign_order":
            store.create_paper_limit(
                client_action_id="foreign-create", request_fingerprint="foreign",
                order_id=OrderId("foreign"), order_link_id="foreign-link",
                trading_account_id=account, symbol=symbol, side=OrderSide.BUY,
                price=Decimal("90"), quantity=Decimal("1"), created_at_ms=reserved + 20)
            store.cancel_paper_limit(
                client_action_id="foreign-cancel", request_fingerprint="foreign",
                order_id=OrderId("foreign"), trading_account_id=account, updated_at_ms=retired - 1)
        valid = case in ("valid", "amended")
        fresh = lshape(breakout_ms=1_140_000 if case == "stale_confirmation" else 1_260_000)
        with store.robot_admission_transaction():
            assert not store.prove_never_submitted_initial_reservations(
                account, symbol, confirmed_at_ms=1_260_000, now_ms=now)
            if valid:
                proposal = automatic_reentry_proposal(
                    store, account, candidate_id="fresh", symbol=symbol, snapshot=fresh, now_ms=now)
                assert proposal is not None and proposal.campaign_id != original.campaign_id
                assert proposal.previous_stop_exec_id is None
                assert proposal.original_risk_budget_usdt == proposal.reserved_risk_usdt * 3
                store.create_robot_candidate(
                    candidate_id="fresh", trading_account_id=account, symbol=symbol,
                    status="APPROVED", signal_snapshot=fresh,
                    approved_at_ms=now, updated_at_ms=now)
                assert store.create_robot_reentry_campaign(
                    account=account, campaign_id=proposal.campaign_id, first_candidate_id="fresh",
                    direction=proposal.direction, frozen_thesis_sha256=proposal.frozen_thesis_sha256,
                    original_risk_budget_usdt=proposal.original_risk_budget_usdt,
                    reserved_risk_usdt=proposal.reserved_risk_usdt, reserved_at_ms=now)
                assert store.get_robot_reentry_attempt_index(account, "fresh") == 1
            else:
                with pytest.raises(ReentryProposalRejected) as error:
                    automatic_reentry_proposal(
                        store, account, candidate_id="fresh", symbol=symbol, snapshot=fresh, now_ms=now)
                assert error.value.reason_code == "LAST_ATTEMPT_TRADE_UNPROVEN"
                assert store.get_robot_candidate("fresh") is None
        assert store.get_robot_candidate(first.candidate_id) == terminal
        assert store.get_robot_reentry_attempt_index(account, first.candidate_id) == 1
        assert not store.load_executions_for_symbol(account, symbol)
