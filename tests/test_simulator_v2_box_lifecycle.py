"""Native Box Scanner -> Robot -> one SIMULATION exchange -> net PnL."""
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest.mock import patch

from geometry.ikigai_box import IkigaiBoxFormation
from research.historical_market_replay import Candle
from research.simulator_v2.ikigai_observer import IkigaiScannerConfig
from research.simulator_v2.ikigai_plan_preview import BoxSimulationRiskTerms
from research.simulator_v2.box_backtest import (
    HistoricalBoxAdmission, _campaign_reports, run_verified_box_chunks,
)
from research.simulator_v2.virtual_account import VirtualAccount, VirtualFill
from research.simulator_v2.box_visual_replay import BoxVisualReplay
from research.simulator_v2.cache import _checksum, _rows
from research.simulator_v2.history import HistoryChunk
from research.simulator_v2.historical_orderbook import BookState
from research.simulator_v2.box_historical_market import (
    HistoricalBoxMarketWindow, HistoricalBoxMinute,
)
from research.simulator_v2.robot_sandbox import (
    ConnectedSimulationRobot, SimulationExecutionNotConnected,
)
from research.simulator_v2.session import VirtualReplaySession
from terminal.domain.models import OrderSide, Symbol, TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore
from tests.test_box_plan_persistence import snapshot


def candle(index, *, op="100", high="101", low="99", close="100"):
    return Candle(
        start_ms=index * 60_000, interval_ms=60_000,
        open=D(op), high=D(high), low=D(low), close=D(close), volume=D("1"),
    )


def formation():
    return IkigaiBoxFormation(
        direction="LONG", impulse_start_index=1, impulse_end_index=2,
        box_start_index=3, box_end_index=7, second_start_index=8,
        as_of_index=31, anchor_start_index=1, anchor_end_index=2,
        anchor_start_price=112.94498381877023, anchor_end_price=100.,
        box_low=100., box_high=108., second_extreme=91.,
        fibonacci_1_0=100., fibonacci_1_618=92.,
        fibonacci_2_618=79.05501618122977,
    )


def terms():
    return BoxSimulationRiskTerms(
        tick_size=D("0.01"), working_quantity=D("8"),
        quantity_step=D("1"), minimum_quantity=D("1"),
        maximum_notional_usdt=D("1000"), maximum_loss_usdt=D("300"),
        entry_fee_rate=D("0.0002"), exit_fee_rate=D("0.0006"),
        adverse_stop_slippage_per_unit=D("0"),
        additional_cost_allowance_usdt=D("0"),
    )


class NativeBoxSimulationLifecycleTests(unittest.TestCase):
    def test_historical_xrpusdt_box_pair_frozen_thesis_sensitivity(self):
        # Archived SIMULATION replay, 2026-09-11 UTC, source
        # BYBIT_PUBLIC_TRADES_RANGE_a03bff4bb5b8fe1759c1dacbe1d5cde1.
        # Only the two SHORT geometries are historical; instrument/risk terms
        # below are explicit hypothetical scenarios, not a replay of fills.
        from research.simulator_v2.ikigai_observer import IkigaiObservation
        from research.simulator_v2.ikigai_plan_preview import preview_box_plan
        from terminal.application.robot_reentry_thesis import verified_same_thesis

        def frozen(b, b_ms, available_ms, profile):
            a = D("1.314")
            b = D(b)
            f = replace(
                formation(), direction="SHORT",
                anchor_start_price=float(a), anchor_end_price=float(b),
                fibonacci_1_0=float(b),
                fibonacci_1_618=float(b + (b - a) * D(".618")),
                fibonacci_2_618=float(b + (b - a) * D("1.618")),
            )
            a_ms = 1789129800000
            observed = IkigaiObservation(
                "historical_thesis_sensitivity", "XRPUSDT", "5m", available_ms,
                f"5m:SHORT:{a_ms}:{b_ms}", f, a_ms, b_ms,
            )
            plan = preview_box_plan(observed, terms=profile).plan
            return {
                "pattern": "IKIGAI_BOX",
                "identity": {"direction": "SHORT"},
                "plan": {
                    "direction": plan.direction,
                    "stop_price": str(plan.stop_price),
                    "take_price": str(plan.take_price),
                    "full_position": {"average_entry": str(plan.full_position.average_entry)},
                },
            }

        def same(previous, current):
            # Synthetic candidate identity; no claim of historical snapshot hash.
            return verified_same_thesis(
                previous_candidate_id="historical_pair_fixture",
                previous_snapshot_sha256="a" * 64,
                previous_snapshot=previous, new_snapshot=current,
                direction="SHORT",
            )

        checked = 0
        for tick in (D(".00001"), D(".0001"), D(".001")):
            for fee in (D(".0002"), D(".0004"), D(".0006"), D(".0008"), D(".001")):
                with self.subTest(tick=tick, fee=fee):
                    profile = replace(
                        terms(), tick_size=tick, entry_fee_rate=fee,
                        exit_fee_rate=fee,
                    )
                    previous = frozen("1.3658", 1789130700000, 1789134600000, profile)
                    current = frozen("1.3707", 1789131000000, 1789135200000, profile)
                    self.assertTrue(same(previous, current))
                    checked += 1
                    if tick == D(".0001") and fee == D(".0006"):
                        self.assertEqual(D(previous["plan"]["stop_price"]), D("1.4052"))
                        self.assertEqual(D(current["plan"]["full_position"]["average_entry"]), D("1.4024"))
                        self.assertEqual(D(current["plan"]["take_price"]), D("1.3743"))
                    # A different valid price corridor cannot inherit this STOP.
                    disjoint = {
                        **current,
                        "plan": {
                            **current["plan"], "take_price": "2",
                            "stop_price": "2.2",
                            "full_position": {"average_entry": "2.1"},
                        },
                    }
                    self.assertFalse(same(previous, disjoint))
        self.assertEqual(checked, 15)

    def test_historical_m1_thesis_filter_paired_research(self):
        """Geometric filter only, not canonical full Admission or risk budgets."""
        import json
        from research.simulator_v2.ikigai_plan_preview import preview_box_plan
        from research.simulator_v2.report import run_verified_chunks
        from terminal.application.robot_reentry_thesis import verified_same_thesis

        series = json.loads(
            (Path(__file__).parent / "fixtures" / "box_reentry_m1_20261211.json").read_text(
                encoding="utf-8"
            )
        )["series"]
        xrp = json.loads(
            (Path(__file__).parent / "fixtures" / "box_reentry_xrp_m1_20260910_11.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(xrp["source_id"], "BYBIT_PUBLIC_TRADES_RANGE_a03bff4bb5b8fe1759c1dacbe1d5cde1")
        self.assertEqual([len(rows) for rows in xrp["chunks"]], [1440, 1440])
        datasets = [
            (symbol, [rows], "owner_BOX_20261211_M1_" + symbol,
             int(rows[0][0]), None)
            for symbol, rows in series.items()
        ]
        datasets.append(("XRPUSDT", xrp["chunks"], xrp["source_id"],
                         1789084800000, (
                             "bd93691025f84c8c0c9073c6d93c60c38211024653acf8c920477b63a83a9d48",
                             "b7471acc703bc410161eadc1eaa3c8d3866b605ec634485599614cc17446a5e0",
                         )))
        for symbol, daily_rows, source_id, start_ms, expected_hashes in datasets:
            chunks = []
            for rows in daily_rows:
                candles = tuple(Candle(
                    start_ms=int(row[0]), interval_ms=60_000,
                    open=D(row[1]), high=D(row[2]), low=D(row[3]),
                    close=D(row[4]), volume=D(row[5]),
                ) for row in rows)
                chunk = HistoryChunk(
                    symbol=symbol, start_ms=candles[0].start_ms,
                    end_ms=candles[-1].end_ms, source_id=source_id,
                    candles=candles, sha256=_checksum(_rows(candles)),
                )
                chunks.append(chunk)
            hashes = tuple(chunk.sha256 for chunk in chunks)
            if expected_hashes is not None:
                self.assertEqual(hashes, expected_hashes)
                self.assertEqual(tuple(p["m1_sha256"] for p in xrp["archive_proofs"]), hashes)
            else:
                self.assertEqual(sum(len(chunk.candles) for chunk in chunks), 600)
            # Explicit research assumptions; the earlier XRP report did not
            # serialize its original risk profile. No claim of exact PnL reproduction.
            tick = D(".00001") if symbol == "AZTECUSDT" else D(".0001")
            qty = {"ARXUSDT": D("1000"), "AZTECUSDT": D("16000"), "XRPUSDT": D("160")}[symbol]
            profile = replace(
                terms(), tick_size=tick, working_quantity=qty,
                maximum_notional_usdt=D("250"), maximum_loss_usdt=D("10"),
                entry_fee_rate=D(".0006") if symbol == "XRPUSDT" else D(".0002"),
            )

            def run(filtered):
                session = VirtualReplaySession(
                    simulation_run_id=symbol.lower() + ("_filtered" if filtered else "_baseline"),
                    symbol=symbol, initial_balance=D("1000"),
                    maker_fee_rate=D(".0002"), taker_fee_rate=D(".0006"),
                    ikigai_scanner_config=IkigaiScannerConfig(
                        window_bars=300, timeframes=("5m",) if symbol == "XRPUSDT" else ("1m", "5m"),
                    ),
                )
                latest_stop = {}
                closed = set()
                counts = dict(observed=0, busy=0, invalid_plan=0, admitted=0,
                              post_stop=0, incompatible=0, rejected=0, stop=0, take=0,
                              unclassified_close=0)
                incompatible = []
                close_evidence = []
                post_stop_evidence = []
                admission_evidence = []
                starts = []
                with ConnectedSimulationRobot(session, tick_size=tick, terms=profile) as robot:
                    def on_close(active, bar):
                        # XRP first day is strictly scanner warmup.
                        if bar.start_ms < start_ms:
                            return
                        robot.after_committed_minute()
                        source = robot.current_candidate_id
                        if source and source not in closed and robot.can_admit:
                            records = robot._store.load_robot_candidates_for_box_source(
                                robot.account_id, source,
                            )
                            by_id = {record.candidate_id: record for record in records}
                            trades = [
                                trade for trade in robot._store.load_robot_trades_with_events_since(
                                    robot.account_id, 0,
                                ) if trade.candidate_id in by_id
                            ]
                            self.assertLessEqual(len(trades), 1)
                            owners = robot.order_ownership(include_virtual_stop=True)
                            receipts = [
                                event for event in active.exchange.events
                                if owners.get(event.order_id, (None, None))[0] == source
                                and event.kind in {"FILLED", "STOP_FILLED"}
                            ]
                            trade = trades[0] if trades else None
                            # Flat before first fill is not a closed campaign.
                            if trade is not None or receipts:
                                close_evidence.append({
                                    "source": source,
                                    "candidate_statuses": [(rec.candidate_id, rec.status) for rec in records],
                                    "trade_id": trade.trade_id if trade else None,
                                    "trade_exit_reason": trade.exit_reason if trade else None,
                                    "trade_exit_ms": trade.exit_time_ms if trade else None,
                                    "receipts": [(event.order_id, event.kind, owners[event.order_id][1],
                                                  event.virtual_time_ms) for event in receipts],
                                })
                                if trade is not None:
                                    self.assertIsNotNone(trade.exit_time_ms)
                                    record = by_id[trade.candidate_id]
                                    if trade.exit_reason == "STOP":
                                        latest_stop[trade.direction] = (record, trade.exit_time_ms)
                                        counts["stop"] += 1
                                    elif trade.exit_reason == "TAKE":
                                        latest_stop.pop(trade.direction, None)
                                        counts["take"] += 1
                                    else:
                                        counts["unclassified_close"] += 1
                                elif receipts:
                                    # Missing native terminal identity cannot
                                    # be treated as a proven STOP/TAKE.
                                    counts["unclassified_close"] += 1
                                closed.add(source)
                        for obs in active.ikigai_scanner.observations:
                            if obs.available_at_ms != bar.end_ms:
                                continue
                            counts["observed"] += 1
                            if not robot.can_admit:
                                counts["busy"] += 1
                                continue
                            try:
                                plan = preview_box_plan(obs, terms=profile).plan
                            except ValueError:
                                counts["invalid_plan"] += 1
                                continue
                            prior = latest_stop.get(plan.direction)
                            if prior is not None:
                                record, stop_at = prior
                                counts["post_stop"] += 1
                                # Compare only the canonical frozen corridor;
                                # this is not a full campaign Admission emulation.
                                current = {
                                    "pattern": "IKIGAI_BOX",
                                    "identity": {"direction": plan.direction},
                                    "plan": {
                                        "direction": plan.direction,
                                        "stop_price": str(plan.stop_price),
                                        "take_price": str(plan.take_price),
                                        "full_position": {"average_entry": str(plan.full_position.average_entry)},
                                    },
                                }
                                compatible = (obs.available_at_ms > stop_at and verified_same_thesis(
                                    previous_candidate_id=record.candidate_id,
                                    previous_snapshot_sha256=record.snapshot_sha256,
                                    previous_snapshot=record.signal_snapshot,
                                    new_snapshot=current, direction=plan.direction,
                                ))
                                post_stop_evidence.append({
                                    "formation_id": obs.formation_id,
                                    "observed_at_ms": obs.available_at_ms,
                                    "prior_candidate_id": record.candidate_id,
                                    "prior_stop_at_ms": stop_at,
                                    "compatible": compatible,
                                })
                                if not compatible:
                                    counts["incompatible"] += 1
                                    incompatible.append(obs.formation_id)
                                    if filtered:
                                        counts["rejected"] += 1
                                        continue
                            before = active.account.snapshot(as_of_ms=bar.end_ms, mark_price=bar.close)
                            robot.admit(obs)
                            starts.append((robot.current_candidate_id, before))
                            admission_evidence.append({
                                "source": robot.current_candidate_id,
                                "formation_id": obs.formation_id,
                                "available_at_ms": obs.available_at_ms,
                                "direction": plan.direction,
                            })
                            counts["admitted"] += 1

                    report = run_verified_chunks(session, chunks, on_committed_m1=on_close)
                    final = session.account.snapshot(as_of_ms=chunks[-1].end_ms,
                                                     mark_price=chunks[-1].candles[-1].close)
                    economics = _campaign_reports(starts, final)
                    self.assertEqual(
                        {row["source_candidate_id"] for row in economics
                         if row["position_status"] == "FLAT" and row["virtual_fills"]},
                        {row["source"] for row in close_evidence},
                        "executed flat campaigns must have terminal evidence",
                    )
                    self.assertEqual(sum(D(row["total_net_pnl"]) for row in economics), final.total_net_pnl)
                    self.assertEqual(sum(D(row["fees"]) for row in economics), final.fees)
                    self.assertEqual(counts["observed"], counts["busy"] + counts["invalid_plan"]
                                     + counts["rejected"] + counts["admitted"])
                    return dict(counts, pnl=str(final.total_net_pnl), fees=str(final.fees),
                                drawdown_pct=str(report.max_drawdown_percent),
                                fills=final.applied_fills, position=str(final.position_quantity),
                                incompatible_ids=incompatible, campaigns=list(economics),
                                close_evidence=close_evidence,
                                post_stop_evidence=post_stop_evidence,
                                admission_evidence=admission_evidence,
                                chunk_sha256=hashes)

            baseline, filtered = run(False), run(True)
            self.assertEqual(baseline["observed"], filtered["observed"])
            self.assertEqual(baseline["chunk_sha256"], filtered["chunk_sha256"])
            self.assertEqual(baseline["rejected"], 0)
            self.assertEqual(filtered["rejected"], filtered["incompatible"])
            print("BOX_REENTRY_AB " + json.dumps({
                "symbol": symbol, "minutes": sum(len(chunk.candles) for chunk in chunks),
                "warmup_minutes": (start_ms - chunks[0].start_ms) // 60_000,
                "baseline": baseline, "filtered": filtered,
                "terms": {"tick": str(tick), "quantity": str(qty),
                    "entry_fee": str(profile.entry_fee_rate), "exit_fee": ".0006",
                    "maker_fee": ".0002", "taker_fee": ".0006", "loss_ceiling": "10"},
                "delta_pnl": str(D(filtered["pnl"]) - D(baseline["pnl"])),
            }, sort_keys=True), flush=True)

    def test_campaign_accounting_uses_native_account_deltas(self):
        account = VirtualAccount(
            simulation_run_id="box_accounting", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )

        def mark(t, price):
            return account.snapshot(as_of_ms=t, mark_price=D(price))

        def fill(t, side, price, fee):
            account.append(VirtualFill(
                simulation_run_id="box_accounting", symbol="BTCUSDT",
                fill_id=f"fill_{t}", virtual_time_ms=t, side=side,
                quantity=D("1"), price=D(price), fee=D(fee),
            ))

        first = mark(0, "100")
        fill(1, "BUY", "100", ".06")
        fill(2, "SELL", "90", ".054")
        second = mark(3, "100")
        fill(4, "SELL", "100", ".06")
        fill(5, "BUY", "90", ".054")
        empty = mark(6, "100")
        last = mark(7, "100")
        fill(8, "BUY", "100", ".06")
        final = mark(9, "102")
        rows = _campaign_reports(
            [("first", first), ("second", second),
             ("empty", empty), ("last", last)], final,
        )
        self.assertEqual([r["source_candidate_id"] for r in rows],
                         ["first", "second", "empty", "last"])
        self.assertEqual([r["position_status"] for r in rows],
                         ["FLAT", "FLAT", "NO_EXECUTIONS", "OPEN_AT_END"])
        self.assertEqual([r["virtual_fills"] for r in rows], [2, 2, 0, 1])
        self.assertEqual([D(r["total_net_pnl"]) for r in rows],
                         [D("-10.114"), D("9.886"), D("0"), D("1.94")])
        self.assertEqual(sum(D(r["fees"]) for r in rows), final.fees)
        self.assertEqual(sum(D(r["realized_net_pnl"]) for r in rows),
                         final.realized_net_pnl)
        self.assertEqual(sum(D(r["total_net_pnl"]) for r in rows),
                         final.total_net_pnl)
        self.assertEqual(sum(r["virtual_fills"] for r in rows), final.applied_fills)
        with self.assertRaises(ValueError):
            _campaign_reports([("bad", second)], final)
        with self.assertRaises(ValueError):
            _campaign_reports([], final)

    def test_simulation_box_account_requires_explicit_private_store_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore.open(Path(directory) / "ordinary.sqlite3")
            try:
                with self.assertRaisesRegex(ValueError, "isolated SIMULATION"):
                    store.save_box_plan_only_for_account(
                        snapshot=snapshot(),
                        trading_account_id=TradingAccountId("simulation:forbidden"),
                        created_at_ms=3001,
                    )
            finally:
                store.close()

    def _detected_session(self, run_id, *, last_candle=None):
        session = VirtualReplaySession(
            simulation_run_id=run_id, symbol="BTCUSDT",
            initial_balance=D("1000"),
            taker_fee_rate=D("0.0006"), maker_fee_rate=D("0.0002"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            for index in range(31):
                session.step(candle(index))
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=formation()):
            session.step(last_candle if last_candle is not None else candle(31))
        return session

    def test_pinned_l2_and_admission_ports_are_atomic_and_causal(self):
        session = self._detected_session("pinned_market_ports")
        now_ms = session.virtual_time_ms
        state = BookState(
            symbol="BTCUSDT", available_at_ms=now_ms - 10,
            engine_at_ms=now_ms - 11, update_id=17, sequence=23,
            bids=((D("99.9"), D("12")), (D("99.8"), D("8"))),
            asks=((D("100.1"), D("7")), (D("100.2"), D("9"))),
        )
        window = HistoricalBoxMarketWindow(
            symbol="BTCUSDT", start_ms=now_ms - 60_000,
            end_ms=now_ms + 60_000, book_sha256="a" * 64,
            trade_sha256="b" * 64, depth=50, max_book_age_ms=100,
            minutes=(HistoricalBoxMinute(
                closed_at_ms=now_ms, prints=(), book=state,
            ),),
        )
        with self.assertRaisesRegex(ValueError, "must be supplied together"):
            ConnectedSimulationRobot(
                session, tick_size=D("0.01"), terms=terms(),
                historical_market=window,
            )

        decisions = []
        denied = SimpleNamespace(admitted=False, normalized_quantity=None)

        def preflight(request, identity):
            decisions.append((request, identity))
            return denied

        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
            historical_market=window,
            historical_admission_preflight=preflight,
        ) as robot:
            book = robot.market_book("BTCUSDT")
            self.assertEqual(book.received_at_ms, now_ms - 10)
            self.assertEqual(
                [(level.price.value, level.quantity.value) for level in book.bids],
                [(D("99.9"), D("12")), (D("99.8"), D("8"))],
            )
            self.assertEqual(
                [(level.price.value, level.quantity.value) for level in book.asks],
                [(D("100.1"), D("7")), (D("100.2"), D("9"))],
            )
            request, identity = object(), object()
            self.assertIs(robot.market_preflight(request, identity), denied)
            self.assertEqual(decisions, [(request, identity)])

    def test_native_market_order_side_translates_domain_enum_to_virtual_side(self):
        for side in (OrderSide.BUY, OrderSide.SELL):
            with self.subTest(side=side):
                session = self._detected_session("market_side_" + side.name.lower())
                with ConnectedSimulationRobot(
                    session, tick_size=D("0.01"), terms=terms(),
                ) as robot:
                    order_id = "market-" + side.name.lower()
                    request = SimpleNamespace(
                        side=side,
                        volume=SimpleNamespace(amount=D("100")),
                        sizing_reference_price=D("100"),
                        client_action_id=SimpleNamespace(value="market-test"),
                    )
                    identity = SimpleNamespace(
                        command_id=SimpleNamespace(value="market-command"),
                    )
                    # Identity lookup is exercised in the native lifecycle;
                    # isolate the actual command-to-virtual-exchange boundary.
                    with patch.object(robot, "_market_order_id", return_value=order_id):
                        robot.submit_market(request, identity)
                    pending, = session.exchange.robot_markets
                    self.assertEqual(pending.order_id, order_id)
                    self.assertEqual(pending.side, side.name)
                    self.assertEqual(pending.quantity, D("1"))
                    self.assertEqual(len(session.account.fills), 0)

    def test_p1_p4_take_fees_net_pnl_and_remaining_grid_semantics(self):
        session = self._detected_session("native_box_cycle")
        observation = session.ikigai_scanner.observations[-1]
        batches = []
        visual = BoxVisualReplay(
            run_id="native_box_cycle", symbol="BTCUSDT", start_ms=31 * 60_000,
            end_ms=45 * 60_000, on_events=batches.extend,
        )

        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            preview = robot.admit(observation)
            visual.record_admitted_box(robot, observation)
            visual.record(session, robot, session.last_committed_minute)
            self.assertEqual(preview.plan.limit_prices,
                             tuple(map(D, ("94", "93.2", "92.4", "91.6"))))
            self.assertEqual(len(session.exchange.robot_limits), 4)

            # Closed OHLC cannot prove several venue fills' intra-bar order.
            # The exchange therefore commits one adverse layer per later M1;
            # every untouched P2..P4 remains GTC beside the paired TAKE.
            entry_minutes = (
                candle(32, op="100", high="100", low="93.5", close="94"),
                candle(33, op="94", high="94.5", low="93.19", close="93.5"),
                candle(34, op="93.5", high="94", low="92.39", close="92.8"),
                candle(35, op="92.5", high="93", low="91.59", close="92"),
            )
            first_stop = None
            for index, minute in enumerate(entry_minutes, start=1):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(minute)
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)
                if index == 1:
                    projected = session.exchange.robot_limits
                    self.assertEqual(sum(not item.reduce_only for item in projected), 3)
                    self.assertEqual(sum(item.reduce_only for item in projected), 1)
                    first_stop = session.exchange.robot_stop.stop_price
            self.assertEqual([fill.price for fill in session.account.fills],
                             list(preview.plan.limit_prices))
            self.assertEqual(len(session.exchange.robot_limits), 4)
            self.assertTrue(all(item.reduce_only for item in session.exchange.robot_limits))
            self.assertEqual(session.exchange.robot_stop.stop_price, first_stop)

            # Paired TAKEs follow the same conservative one-fill-per-M1 rule.
            # Native Robot finalizes only after the fourth actual exit receipt.
            for index in range(36, 40):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(candle(index, op="95", high="100", low="94", close="99"))
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)

            final = session.account.snapshot(
                as_of_ms=session.virtual_time_ms, mark_price=D("99"),
            )
            entry_notional = sum(
                price * D("2") for price in preview.plan.limit_prices
            )
            exit_notional = preview.plan.take_price * D("8")
            expected_fees = (entry_notional + exit_notional) * D("0.0002")
            expected_gross = sum(
                (preview.plan.take_price - price) * D("2")
                for price in preview.plan.limit_prices
            )
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_gross_pnl, expected_gross)
            self.assertEqual(final.fees, expected_fees)
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)

            # A completed campaign releases the same native one-symbol owner;
            # the isolated ledger and exchange are reused for a later signal.
            next_formation = replace(
                formation(), impulse_start_index=9, impulse_end_index=10,
                box_start_index=11, box_end_index=15, second_start_index=16,
                as_of_index=40, anchor_start_index=9, anchor_end_index=10,
            )
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=next_formation):
                session.step(candle(40))
            next_observation = session.ikigai_scanner.observations[-1]
            robot.admit(next_observation)
            visual.record_admitted_box(robot, next_observation)
            self.assertEqual(len(session.exchange.robot_limits), 4)
            self.assertEqual(len(robot._source_candidate_ids), 2)
            visual.record(session, robot, session.last_committed_minute)
            # Second campaign: real virtual entry and protective STOP.
            for minute in (
                candle(41, op="100", high="100", low="93.5", close="94"),
                candle(42, op="94", high="95", low="90", close="91"),
            ):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(minute)
                robot.after_committed_minute()
                visual.record(session, robot, session.last_committed_minute)
            self.assertTrue(robot.can_admit)
            replay = visual.document(source_id="verified-test-source", expected_fills=10)
            self.assertEqual(batches, replay["events"])
            first, second = (
                f"SIMULATION:native_box_cycle:IKIGAI_BOX:{candidate_id}"
                for candidate_id in robot._source_candidate_ids
            )
            actions = [item for item in replay["events"] if item["kind"] != "CANDLE_CLOSED"]
            self.assertEqual({item["trade_id"] for item in actions}, {first, second})
            for trade_id, entries, exits, reason in ((first, 4, 4, "TAKE"), (second, 1, 1, "STOP")):
                campaign = [item for item in actions if item["trade_id"] == trade_id]
                accepted, = [item for item in campaign if item["kind"] == "BOX_ACCEPTED"]
                source = observation if trade_id == first else next_observation
                self.assertEqual(campaign[0], accepted)
                self.assertEqual(accepted["time_ms"], source.available_at_ms)
                self.assertEqual(accepted["box_geometry"]["formation_id"], source.formation_id)
                self.assertEqual(accepted["box_geometry"]["a_time_ms"], source.source_a_ms)
                self.assertEqual(accepted["box_geometry"]["b_time_ms"], source.source_b_ms)
                self.assertEqual(sum(item["kind"] == "ENTRY_SIGNAL" for item in campaign), 4)
                self.assertEqual(sum(item["kind"] == "ENTRY_FILLED" for item in campaign), entries)
                self.assertEqual([item["reason"] for item in campaign if item["kind"] == "EXIT_FILLED"],
                                 [reason] * exits)

    def test_stop_preempts_partially_filled_market_catchup_before_open(self):
        session = self._detected_session(
            "partial_catchup_stop",
            last_candle=candle(31, op="100", high="101", low="92", close="92.3"),
        )
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.admit(observation)
            for index in (32, 33):
                with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                           return_value=None):
                    session.step(candle(index, op="92.3", high="92.5",
                                        low="92.2", close="92.3"))
                robot.after_committed_minute()

            self.assertEqual(len(robot._completed_market_ids), 2)
            self.assertEqual(len(session.exchange.robot_markets), 1)
            symbol = Symbol("BTCUSDT")
            self.assertIsNone(robot._store.get_open_robot_trade_for_symbol(
                robot.account_id, symbol,
            ))
            stop = session.exchange.robot_stop.stop_price
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(34, op="92.3", high="92.5",
                                    low=str(stop - D("0.1")), close=str(stop)))

            fill, = session.exchange.last_minute_fills
            with self.assertRaisesRegex(SimulationExecutionNotConnected,
                                        "partial catch-up STOP ownership unproven"):
                robot._apply_stop_fill(replace(fill, quantity=fill.quantity + D("1")))
            self.assertIsNone(robot._store.get_open_robot_trade_for_symbol(
                robot.account_id, symbol,
            ))
            robot.after_committed_minute()
            final = session.account.snapshot(as_of_ms=session.virtual_time_ms, mark_price=stop)
            expected_gross = (stop - D("92.3")) * D("4")
            expected_fees = (D("92.3") + stop) * D("4") * D("0.0006")
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(len(session.account.fills), 3)
            self.assertEqual(session.exchange.robot_markets, ())
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)
            trade, = robot._store.load_robot_trades_with_events_since(robot.account_id, 0)
            self.assertEqual(trade.exit_reason, "STOP")
            self.assertEqual(trade.entry_quantity, D("4"))
            self.assertEqual(trade.fees_costs_usdt, expected_fees)
            self.assertEqual(trade.entry_time_ms, 33 * 60_000)
            self.assertEqual(trade.exit_time_ms, 35 * 60_000)
            self.assertEqual(robot._store.get_paper_protection_obligation_for_trade(
                trade.trade_id,
            ).status, "RESOLVED")

    def test_first_fill_native_stop_fees_and_net_pnl(self):
        session = self._detected_session("native_box_stop")
        observation = session.ikigai_scanner.observations[-1]
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            robot.admit(observation)
            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(32, op="100", high="100", low="93.5", close="94"))
            robot.after_committed_minute()
            frozen_stop = session.exchange.robot_stop.stop_price
            self.assertEqual(sum(not item.reduce_only for item in session.exchange.robot_limits), 3)

            with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                       return_value=None):
                session.step(candle(33, op="94", high="95", low="90", close="91"))
            robot.after_committed_minute()

            final = session.account.snapshot(
                as_of_ms=session.virtual_time_ms, mark_price=D("91"),
            )
            expected_gross = (frozen_stop - D("94")) * D("2")
            expected_fees = (
                D("94") * D("2") * D("0.0002")
                + frozen_stop * D("2") * D("0.0006")
            )
            self.assertEqual(final.position_quantity, D("0"))
            self.assertEqual(final.realized_gross_pnl, expected_gross)
            self.assertEqual(final.fees, expected_fees)
            self.assertEqual(final.realized_net_pnl, expected_gross - expected_fees)
            self.assertEqual(session.exchange.robot_limits, ())
            self.assertIsNone(session.exchange.robot_stop)
            self.assertTrue(robot.can_admit)
            trade = robot._store.load_robot_trades_with_events_since(
                robot.account_id, 0,
            )[0]
            self.assertEqual(trade.exit_reason, "STOP")
            self.assertEqual(trade.fees_costs_usdt, expected_fees)

    def test_explicit_historical_admission_preserves_durable_times(self):
        session = self._detected_session("historical_box_times")
        observation = session.ikigai_scanner.observations[-1]
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   return_value=None):
            session.step(candle(32))
        with ConnectedSimulationRobot(
            session, tick_size=D("0.01"), terms=terms(),
        ) as robot:
            with self.assertRaisesRegex(ValueError, "stale Box"):
                robot.admit(observation)
            robot.admit(
                observation,
                decision_time_ms=31 * 60_000,
                approved_at_ms=32 * 60_000 + 30_000,
            )
            records = robot._store.load_robot_candidates(robot.account_id)
            source = next(item for item in records
                          if item.candidate_id == robot.current_candidate_id)
            admitted = next(item for item in records
                            if item.candidate_id != robot.current_candidate_id)
            self.assertEqual(source.signal_snapshot["decision_time_ms"],
                             31 * 60_000)
            self.assertEqual(admitted.approved_at_ms,
                             32 * 60_000 + 30_000)
            self.assertEqual(
                admitted.signal_snapshot["source_box_candidate_id"],
                source.candidate_id,
            )

    def test_verified_runner_delays_known_historical_admission(self):
        candles = [candle(index) for index in range(32)] + [
            candle(32, op="100", high="100", low="93.5", close="94"),
            candle(33),
            candle(34, op="100", high="100", low="93.5", close="94"),
            candle(35), candle(36), candle(37),
        ]
        chunk = HistoryChunk(
            symbol="BTCUSDT", start_ms=0, end_ms=38 * 60_000,
            source_id="historical-admission-source", candles=tuple(candles),
            sha256=_checksum(_rows(candles)),
        )
        session = VirtualReplaySession(
            simulation_run_id="historical_admission", symbol="BTCUSDT",
            initial_balance=D("1000"), maker_fee_rate=D("0.0002"),
            taker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )

        def detector(frame):
            if len(frame) == 32:
                return formation()
            if len(frame) == 37:
                return replace(
                    formation(), anchor_start_index=2, anchor_end_index=3,
                )
            return None

        pin = HistoricalBoxAdmission(
            formation_id="1m:LONG:60000:120000",
            decision_time_ms=31 * 60_000,
            approved_at_ms=32 * 60_000 + 30_000,
            admission_m1_ms=34 * 60_000,
        )
        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   side_effect=detector):
            result = run_verified_box_chunks(
                session, (chunk,), start_ms=0,
                end_inclusive_ms=37 * 60_000, terms=terms(),
                historical_admissions=(pin,),
            )
        campaign, = result.campaign_reports
        self.assertEqual(len(session.ikigai_scanner.observations), 2)
        self.assertEqual(result.scanner_box_observations, 1)
        self.assertEqual(result.admitted_box_candidates, 1)
        self.assertEqual(campaign["admitted_at_ms"], 34 * 60_000)
        self.assertEqual(result.entry_fills, 1)
        entry_fill, = [
            fill for fill in session.account.fills if fill.side == "BUY"
        ]
        self.assertEqual(entry_fill.virtual_time_ms, 35 * 60_000)
        self.assertEqual(entry_fill.quantity, D("2"))

    def test_verified_chunk_runner_uses_same_native_cycle(self):
        candles = [candle(index) for index in range(32)] + [
            candle(32, op="100", high="100", low="93.5", close="94"),
            candle(33, op="94", high="94.5", low="93.19", close="93.5"),
            candle(34, op="93.5", high="94", low="92.39", close="92.8"),
            candle(35, op="92.5", high="93", low="91.59", close="92"),
            *(candle(index, op="95", high="100", low="94", close="99")
              for index in range(36, 40)),
        ]
        chunk = HistoryChunk(
            symbol="BTCUSDT", start_ms=0, end_ms=40 * 60_000,
            source_id="verified-test-source", candles=tuple(candles),
            sha256=_checksum(_rows(candles)),
        )
        session = VirtualReplaySession(
            simulation_run_id="box_runner", symbol="BTCUSDT",
            initial_balance=D("1000"), maker_fee_rate=D("0.0002"),
            taker_fee_rate=D("0.0006"),
            ikigai_scanner_config=IkigaiScannerConfig(
                window_bars=50, timeframes=("1m",),
            ),
        )

        def detector(frame):
            return formation() if len(frame) == 32 else None

        with patch("research.simulator_v2.ikigai_observer.detect_ikigai_box",
                   side_effect=detector):
            visual = BoxVisualReplay(
                run_id="box_runner", symbol="BTCUSDT",
                start_ms=0, end_ms=40 * 60_000,
            )
            result = run_verified_box_chunks(
                session, (chunk,), start_ms=0,
                end_inclusive_ms=39 * 60_000, terms=terms(),
                visual_recorder=visual,
            )
        self.assertEqual(result.scanner_box_observations, 1)
        self.assertEqual(result.admitted_box_candidates, 1)
        self.assertEqual(result.entry_fills, 4)
        self.assertEqual(result.take_exits, 4)
        self.assertEqual(result.stop_exits, 0)
        self.assertEqual(result.report.virtual_fills, 8)
        self.assertEqual(result.report.final_position_quantity, D("0"))
        self.assertEqual(result.to_payload()["requested_minutes"], 40)
        campaign, = result.to_payload()["campaign_reports"]
        self.assertEqual(campaign["virtual_fills"], 8)
        self.assertEqual(campaign["position_status"], "FLAT")
        self.assertEqual(D(campaign["total_net_pnl"]), result.report.total_net_pnl)
        self.assertEqual(D(campaign["fees"]), result.report.total_fees)
        replay = result.replay_document
        self.assertEqual(replay["market_data_source"],
                         "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M")
        geometry, = [item for item in replay["events"] if item["kind"] == "BOX_ACCEPTED"]
        self.assertEqual(geometry["time_ms"], 32 * 60_000)
        self.assertEqual(geometry["trade_id"].split(":")[-1], campaign["source_candidate_id"])
        self.assertEqual(geometry["box_geometry"], {
            "formation_id": "1m:LONG:60000:120000",
            "timeframe": "1m", "a_time_ms": 60000, "b_time_ms": 120000,
            "a_price": formation().anchor_start_price,
            "b_price": formation().anchor_end_price,
            "f1": formation().fibonacci_1_0,
            "f1618": formation().fibonacci_1_618,
            "f2618": formation().fibonacci_2_618,
        })
        self.assertEqual({item["trade_id"] for item in replay["events"]
                          if item["kind"] != "CANDLE_CLOSED"}, {geometry["trade_id"]})
        self.assertEqual(sum(item["kind"] == "ENTRY_FILLED"
                             for item in replay["events"]), 4)
        self.assertEqual(sum(item["kind"] == "EXIT_FILLED"
                             for item in replay["events"]), 4)


if __name__ == "__main__":
    unittest.main()
