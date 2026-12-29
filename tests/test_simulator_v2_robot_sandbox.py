"""The *real* Robot coordinator runs only inside disposable SIMULATION scope."""
import unittest
from types import SimpleNamespace
from decimal import Decimal as D
from unittest.mock import MagicMock, patch

from research.historical_market_replay import Candle
from research.simulator_v2.session import VirtualReplaySession
from research.simulator_v2.protection_ingress import HistoricalProtectionIngress
from research.simulator_v2.robot_sandbox import (
    ConnectedSimulationRobot, IsolatedSimulationRobot, SimulationExecutionNotConnected, _BlockedExecutionPort,
)
from terminal.domain.models import Category, TradingAccountId
from terminal.exchange.events import InstrumentSnapshot


def minute(index, close="100"):
    c = D(close)
    return Candle(
        start_ms=index * 60_000, interval_ms=60_000,
        open=c, high=c + 1, low=c - 1, close=c, volume=D("1"),
    )


def _instrument(symbol):
    # Keep the isolated simulator fixture free of the HTTP runtime dependency.
    return InstrumentSnapshot(
        Category.LINEAR, symbol, "LinearPerpetual", "Trading",
        "ACCEPT", "USDT", "USDT", D("0.1"), D("1000000"),
        D("0.1"), D("0.001"), D("100"), D("50"),
        D("0.001"), D("5"),
    )


class OrderedHistoricalProtectionBoundaryTests(unittest.TestCase):
    def test_native_receipts_reconciled_before_quote_and_without_robot_drive(self):
        from research.simulator_v2.virtual_exchange import BookState

        book = BookState(
            "BTCUSDT", 100, 100, 1, 1,
            ((D("99"), D("2")),), ((D("101"), D("2")),),
        )
        robot = object.__new__(ConnectedSimulationRobot)
        robot._historical_wedge_entry_observer = None
        robot._historical_box_entry_observer = None
        robot._require_open = MagicMock()
        robot.session = SimpleNamespace(exchange=SimpleNamespace(_l2_book=book))
        robot.virtual_clock_ms = MagicMock(return_value=100)
        robot._historical_protection_ingress = HistoricalProtectionIngress(
            robot.virtual_clock_ms, ordered_quotes=True,
        )
        robot._historical_owner_book = None
        robot._historical_owner_generation = None
        robot._historical_owner_contiguous = False
        sequence = []
        robot.after_historical_events = MagicMock(
            side_effect=lambda fills, events, drive: sequence.append(
                ("receipts", fills, events, drive)
            )
        )
        robot.observe_historical_protection_book = MagicMock(
            side_effect=lambda state, source_generation: sequence.append(
                ("quote", state, source_generation)
            ) or "observed"
        )
        fill = SimpleNamespace(virtual_time_ms=100)
        event = SimpleNamespace(virtual_time_ms=100)
        self.assertEqual(robot.after_historical_book_with_protection(
            book, source_generation=1, fills=(fill,), events=(event,),
        ), "observed")
        self.assertEqual(sequence, [
            ("receipts", (fill,), (event,), False),
            ("quote", book, 1),
        ])

        stale = SimpleNamespace(virtual_time_ms=99)
        sequence.clear()
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "not current",
        ):
            robot.after_historical_book_with_protection(
                book, source_generation=1, fills=(stale,), events=(event,),
            )
        self.assertEqual(sequence, [])
        self.assertEqual(robot.protection_ingress_recent(1)["recent_samples"], 1)
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            robot.after_historical_book_with_protection(
                book, source_generation=1, fills=(fill,), events=(event,),
            )
        self.assertEqual(sequence, [])
        with self.assertRaisesRegex(RuntimeError, "continuity failed"):
            robot.protection_ingress_recent(1)


    def test_partial_receipt_is_owned_and_applied_before_quote(self):
        """Real ordered handler and receipt reconciliation; no synthetic drive."""
        from research.simulator_v2.virtual_exchange import BookState

        book = BookState(
            "BTCUSDT", 100, 100, 1, 1,
            ((D("99"), D("2")),), ((D("101"), D("2")),),
        )
        robot = object.__new__(ConnectedSimulationRobot)
        robot._historical_wedge_entry_observer = None
        robot._historical_box_entry_observer = None
        robot._require_open = MagicMock()
        robot._source_candidate_id = "candidate"
        robot._historical_quote_owner_observed = False
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(
                _l2_book=book, execution_mode="HISTORICAL_L2",
                account_quote_protection_enabled=True,
            ),
            account=SimpleNamespace(
                simulation_run_id="partial-owner", symbol="BTCUSDT",
            ),
        )
        robot.virtual_clock_ms = MagicMock(return_value=100)
        robot._historical_protection_ingress = HistoricalProtectionIngress(
            robot.virtual_clock_ms, ordered_quotes=True,
        )
        robot._historical_owner_book = None
        robot._historical_owner_generation = None
        robot._historical_owner_contiguous = False
        robot.order_ownership = MagicMock(
            return_value={"entry": ("candidate", "ENTRY")},
        )
        sequence = []
        robot._apply_fill = MagicMock(
            side_effect=lambda fill, order_id:
            sequence.append(("apply", order_id, fill.fill_id)),
        )
        robot._monitor = SimpleNamespace(
            process_authoritative_fill=lambda symbol:
            sequence.append(("monitor", symbol)),
        )
        robot._drive_robot = MagicMock(
            side_effect=AssertionError("unexpected drive"),
        )
        robot.observe_historical_protection_book = MagicMock(
            side_effect=lambda state, source_generation:
            sequence.append(("quote", state, source_generation)),
        )
        fill = SimpleNamespace(
            virtual_time_ms=100, fill_id="entry_fill",
            simulation_run_id="partial-owner", symbol="BTCUSDT",
        )
        event = SimpleNamespace(
            virtual_time_ms=100, kind="PARTIALLY_FILLED", order_id="entry",
        )
        robot.after_historical_book_with_protection(
            book, source_generation=1, fills=(fill,), events=(event,),
        )
        self.assertEqual(sequence, [
            ("apply", "entry", "entry_fill"),
            ("monitor", "BTCUSDT"),
            ("quote", book, 1),
        ])
        robot._drive_robot.assert_not_called()



class NativeRobotSandboxTests(unittest.TestCase):
    def test_independent_accounts_real_monitor_no_external_execution(self):
        first = VirtualReplaySession(
            simulation_run_id="first-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        second = VirtualReplaySession(
            simulation_run_id="second-run", symbol="BTCUSDT",
            initial_balance=D("500"),
        )
        with IsolatedSimulationRobot(first, tick_size=D("0.01")) as a:
            with IsolatedSimulationRobot(second, tick_size=D("0.01")) as b:
                self.assertEqual(a.account_id.value, "simulation:first-run")
                self.assertNotEqual(a.account_id, TradingAccountId("paper"))
                self.assertNotEqual(a.account_id, b.account_id)
                self.assertNotEqual(a._store_path, b._store_path)
                self.assertIsNone(a._store.get_robot_runtime_state(b.account_id))
                self.assertIsNone(b._store.get_robot_runtime_state(a.account_id))
                self.assertEqual(a._store.get_robot_runtime_state(a.account_id).mode,
                                 "ROBOT_STOPPED")
                self.assertIsNone(a.closed_m1_for_robot("BTCUSDT"))
                with self.assertRaisesRegex(RuntimeError, "no completed M1"):
                    a.tick()
                first.step(minute(0))
                second.step(minute(0, "80"))
                self.assertEqual(a.virtual_clock_ms(), 60_000)
                self.assertEqual(a.closed_m1_for_robot("BTCUSDT")["close"], 100.)
                self.assertEqual(b.closed_m1_for_robot("BTCUSDT")["close"], 80.)
                self.assertEqual(a.tick(), ())
                self.assertEqual(b.tick(), ())
                self.assertEqual(first.account.fills, ())
                self.assertEqual(second.account.fills, ())
                self.assertEqual(a._store.get_robot_runtime_state(a.account_id).mode,
                                 "ROBOT_STOPPED")
                with self.assertRaisesRegex(ValueError, "cross-symbol"):
                    a.closed_m1_for_robot("ETHUSDT")
                with self.assertRaises(SimulationExecutionNotConnected):
                    _BlockedExecutionPort().create_limit(object())
        with self.assertRaisesRegex(RuntimeError, "closed"):
            a.tick()

    def test_wedge_simulation_account_isolation(self):
        session = VirtualReplaySession(
            simulation_run_id="wedge-isolation",
            symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as robot:
            self.assertEqual(robot.account_id.value, "simulation:wedge-isolation")
            self.assertIsNone(robot._store.get_robot_runtime_state(TradingAccountId("paper")))
            self.assertEqual(session.account.fills, ())

    def test_wedge_simulation_candidate_persistence(self):
        self._verify_wedge_lifecycle("STOP")

    def test_wedge_native_quote_owner_latches_and_resumes_without_execution(self):
        self._verify_wedge_lifecycle("QUOTE_OWNER_STOP")

    def test_wedge_native_quote_stop_executes_after_depth_recovers(self):
        self._verify_wedge_lifecycle("QUOTE_EXEC_STOP")

    def test_wedge_native_quote_take_executes_partial_entry_lot(self):
        self._verify_wedge_lifecycle("QUOTE_EXEC_TAKE", partial=True)

    def test_wedge_simulation_take_lifecycle(self):
        self._verify_wedge_lifecycle("TAKE")

    def test_historical_rising_wedge_adapter(self):
        self._verify_historical_wedge_adapter("Rising Wedge")

    def test_historical_wedge_adapter(self):
        self._verify_historical_wedge_adapter("Falling Wedge")

    def test_scanner_wedge_auto_wait_does_not_create_approved_candidate(self):
        self._verify_historical_wedge_adapter("Rising Wedge", auto=True)

    def test_scanner_wedge_auto_allow_uses_canonical_campaign(self):
        self._verify_historical_wedge_adapter("Rising Wedge", auto="ALLOW")

    def _verify_historical_wedge_adapter(self, pattern, *, auto=False):
        from terminal.domain.models import Symbol
        from dataclasses import replace as replace_fields
        from research.simulator_v2.causal_ingress import CausalIngress
        from research.simulator_v2.causal_timeline import MarketEvent
        from research.simulator_v2.virtual_exchange import BookState
        from tests.test_simulator_v2_box_lifecycle import terms, IkigaiScannerConfig

        from tests.test_sustained_absorption import L200WindowTests

        offset = 20_000 * 86_400_000
        raw, detached, _, recent, window, now = (
            L200WindowTests().recent_fixture(day_offset=offset)
        )
        session = VirtualReplaySession(
            simulation_run_id="wedge-candidate",
            symbol=raw.symbol.value,
            initial_balance=D("1000"),
            execution_mode="HISTORICAL_L2",
            ikigai_scanner_config=IkigaiScannerConfig(window_bars=50, timeframes=("1m",)),
        )
        instrument = _instrument(raw.symbol.value)
        risk_terms = replace_fields(
            terms(), tick_size=instrument.tick_size,
            quantity_step=instrument.quantity_step,
            minimum_quantity=instrument.min_order_quantity,
        )
        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=risk_terms, instrument=instrument,
        ) as robot:
            runtime = robot._store.get_robot_runtime_state(robot.account_id)
            self.assertEqual(runtime.mode, "ROBOT_RUNNING")
            self.assertEqual(runtime.recovery_status, "READY")
            snapshot = {
                "pattern": pattern,
                "geometry": {
                    "current_index": 100,
                    "upper_line": {"slope": -2, "intercept": 303},
                    "lower_line": {"slope": -1, "intercept": 200},
                    "apex": {
                        "index": 103,
                        "price": 97,
                        "valid_intersection": True,
                    },
                    "pair_metrics": {
                        "reference_price": "100",
                        "start_width": "10",
                    },
                    "touches": {
                        "lower_touch_points": [
                            {"index": 99, "price": "99", "counted": True},
                        ],
                        "upper_touch_points": [
                            {"index": 99, "price": "101", "counted": True},
                        ],
                    },
                },
                "symbol": raw.symbol.value,
            }
            from robot_state_machine import initialize_state
            from scanner_geometry_cursor import (
                project_frozen_geometry_to_robot_1m,
                build_scanner_geometry_cursor_anchor,
            )
            geometry = snapshot["geometry"]
            source_ms = offset + 1_500_000
            snapshot.update({
                "scanner_source_timeframe": "5",
                "scanner_source_candle_time_ms": source_ms,
                "robot_handoff_ready": True,
                "robot_geometry": project_frozen_geometry_to_robot_1m(
                    geometry, source_timeframe="5",
                ),
                "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                    geometry_index=100,
                    source_candle_time_ms=source_ms,
                    timeframe="1",
                ),
            })

            if auto == "ALLOW":
                # Deliver the original synthetic L2 cut before the M1 closes;
                # a successful admission must synchronize against a real venue cut.
                stamp = source_ms + 300_000 - 1
                session.exchange.on_historical_book(BookState(
                    raw.symbol.value, stamp, stamp, 1, 1,
                    ((D("99"), D("1000")),), ((D("101"), D("1000")),),
                ))
            session.step(minute((source_ms + 300_000) // 60_000 - 1))
            observation = SimpleNamespace(
                simulation_run_id="wedge-candidate",
                symbol=raw.symbol.value,
                pattern=pattern,
                formation_id="historical-wedge-test",
                scanner_filter_approved=True,
                robot_geometry_ready=True,
                source_candle_start_ms=source_ms,
                available_at_ms=source_ms + 300_000,
                scanner_geometry=geometry,
                robot_geometry=snapshot["robot_geometry"],
            )
            if auto:
                from robot_candidate_store import load_candidate
                from terminal.application.robot_admission import (
                    admit_robot_candidate, RobotAdmissionRejected,
                    candidate_snapshot_sha256, historical_scanner_source_dir,
                )
                session.wedge_scanner = SimpleNamespace(observations=(observation,))
                robot.arm_historical_paper_auto()
                envelope = robot.prepare_wedge_candidate(observation, source_only=True)
                source_id = envelope["candidate_id"]
                self.assertEqual(source_id, "simulation-scanner-" +
                                 candidate_snapshot_sha256(envelope["signal_snapshot"]))
                self.assertEqual(envelope["status"], "AVAILABLE")
                self.assertIsNone(robot.current_candidate_id)
                self.assertIsNone(robot._store.get_robot_candidate(source_id))
                with robot._store.robot_admission_transaction():
                    with self.assertRaises(RobotAdmissionRejected):
                        admit_robot_candidate(
                            source_id, transaction_store=robot._store,
                            trading_account_id=robot.account_id,
                            clock_ms=robot.virtual_clock_ms,
                            store_dir=robot._store_path.parent / "foreign",
                            expected_snapshot_sha256=candidate_snapshot_sha256(
                                envelope["signal_snapshot"]),
                            mark_legacy_approved=False,
                        )
                if auto == "ALLOW":
                    # The normal PAPER-only read refuses this private account.
                    from terminal.application.paper_daily_equity import (
                        paper_daily_equity_facts_in_transaction,
                    )
                    with robot._store.read_snapshot():
                        self.assertFalse(paper_daily_equity_facts_in_transaction(
                            robot._store, robot.account_id,
                            as_of_ms=observation.available_at_ms,
                            marks={}, max_mark_age_ms=0,
                        ).data_available)
                        equity = paper_daily_equity_facts_in_transaction(
                            robot._store, robot.account_id,
                            as_of_ms=observation.available_at_ms,
                            marks={}, max_mark_age_ms=0, simulation_replay=True,
                        )
                        self.assertTrue(equity.data_available, equity)
                        self.assertEqual(equity.baseline_equity_usdt, D("1000"))
                        self.assertEqual(equity.current_adjusted_equity_usdt, D("1000"))
                    # Policy plumbing unit test, NOT historical coverage proof.
                    import os
                    with patch.dict(os.environ, {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}):
                        with patch.object(robot, "historical_simulation_protection_health",
                                          return_value=True):
                            results = robot.observe_closed_wedge_paper_auto()
                    self.assertEqual(results[0][1], "ALLOW", results)
                    self.assertEqual(robot.current_candidate_id, source_id)
                    saved = robot._store.get_robot_candidate(source_id)
                    self.assertEqual(saved.status, "APPROVED")
                    self.assertEqual(saved.trading_account_id, robot.account_id)
                    self.assertEqual(robot._store.get_robot_reentry_attempt_index(
                        robot.account_id, source_id), 1)
                    self.assertEqual(load_candidate(
                        source_id, store_dir=historical_scanner_source_dir(robot._store),
                    )["status"], "AVAILABLE")
                    self.assertFalse(session.exchange.events)
                    return
                results = robot.observe_closed_wedge_paper_auto()
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0][1], "WAIT")
                self.assertIsNone(robot.current_candidate_id)
                self.assertIsNone(robot._store.get_robot_candidate(source_id))
                self.assertEqual(robot._store.count_robot_auto_decisions(robot.account_id), 1)
                self.assertEqual(load_candidate(
                    source_id, store_dir=historical_scanner_source_dir(robot._store),
                )["status"], "AVAILABLE")
                self.assertEqual(session.account.fills, ())
                self.assertFalse(session.exchange.events)
                return
            with patch.object(robot, "virtual_clock_ms",
                              return_value=observation.available_at_ms - 1):
                with self.assertRaises(ValueError):
                    robot.prepare_wedge_candidate(observation)
            self.assertIsNone(robot.current_candidate_id)
            with patch.object(robot, "virtual_clock_ms",
                              return_value=observation.available_at_ms):
                saved = robot.prepare_wedge_candidate(observation)
                self.assertEqual(saved.status, "APPROVED")
                self.assertEqual(saved.trading_account_id, robot.account_id)
                self.assertEqual(saved.candidate_id, robot.current_candidate_id)
                self.assertEqual(saved.signal_snapshot["geometry"], geometry)
                other_session = VirtualReplaySession(
                    simulation_run_id="wedge-isolation-peer",
                    symbol=raw.symbol.value,
                    initial_balance=D("1000"),
                    execution_mode="HISTORICAL_L2",
                    ikigai_scanner_config=IkigaiScannerConfig(
                        window_bars=50, timeframes=("1m",),
                    ),
                )
                other_session.step(
                    minute((source_ms + 300_000) // 60_000 - 1)
                )
                with ConnectedSimulationRobot(
                    other_session, tick_size=instrument.tick_size,
                    terms=risk_terms, instrument=instrument,
                ) as other:
                    self.assertNotEqual(robot.account_id, other.account_id)
                    self.assertNotEqual(robot._store_path, other._store_path)
                    self.assertIsNone(
                        other._store.get_robot_candidate(saved.candidate_id)
                    )
                    with self.assertRaises(ValueError):
                        robot.prepare_wedge_candidate(observation)
                self.assertTrue(robot._monitor._wedge_first_targeting(saved))
                retired_state = dict(saved.robot_state)
                retired_state["phase"] = "RETEST_DETECTED"
                robot._store.save_robot_candidate_state(
                    saved.candidate_id, status="APPROVED",
                    robot_state=retired_state, expected_revision=saved.state_revision,
                    updated_at_ms=observation.available_at_ms,
                )
                robot._monitor.tick()
                retired = robot._store.get_robot_candidate(saved.candidate_id)
                self.assertEqual(retired.status, "INVALIDATED")
                self.assertEqual(
                    retired.robot_state["execution"]["stopped_without_entry_reason"],
                    "WEDGE_LEGACY_UNOWNED_ENTRY_RETIRED",
                )
                self.assertEqual(session.account.fills, ())
                self.assertFalse(session.exchange.events)

    def test_wedge_unfilled_native_order_ownership(self):
        self._verify_wedge_lifecycle("UNFILLED")

    def test_wedge_partial_stop_lifecycle(self):
        self._verify_wedge_lifecycle("STOP", partial=True)

    def test_wedge_partial_take_lifecycle(self):
        self._verify_wedge_lifecycle("TAKE", partial=True)

    def _verify_wedge_lifecycle(self, exit_kind, *, partial=False):
        from terminal.domain.models import Symbol
        from dataclasses import replace as replace_fields
        from research.simulator_v2.causal_ingress import CausalIngress
        from research.simulator_v2.causal_timeline import MarketEvent
        from research.simulator_v2.virtual_exchange import BookState
        from tests.test_simulator_v2_box_lifecycle import terms, IkigaiScannerConfig

        from tests.test_sustained_absorption import L200WindowTests

        offset = 20_000 * 86_400_000
        raw, detached, _, recent, window, now = (
            L200WindowTests().recent_fixture(day_offset=offset)
        )
        session = VirtualReplaySession(
            simulation_run_id="wedge-candidate",
            symbol=raw.symbol.value,
            initial_balance=D("1000"),
            execution_mode="HISTORICAL_L2",
            ikigai_scanner_config=IkigaiScannerConfig(window_bars=50, timeframes=("1m",)),
        )
        if exit_kind.startswith("QUOTE_EXEC_"):
            session.exchange.enable_account_quote_protection()
        instrument = _instrument(raw.symbol.value)
        risk_terms = replace_fields(
            terms(), tick_size=instrument.tick_size,
            quantity_step=instrument.quantity_step,
            minimum_quantity=instrument.min_order_quantity,
        )
        with ConnectedSimulationRobot(
            session, tick_size=instrument.tick_size,
            terms=risk_terms, instrument=instrument,
        ) as robot:
            runtime = robot._store.get_robot_runtime_state(robot.account_id)
            self.assertEqual(runtime.mode, "ROBOT_RUNNING")
            self.assertEqual(runtime.recovery_status, "READY")
            snapshot = {
                "pattern": "Falling Wedge",
                "geometry": {
                    "current_index": 100,
                    "upper_line": {"slope": -2, "intercept": 303},
                    "lower_line": {"slope": -1, "intercept": 200},
                    "apex": {
                        "index": 103,
                        "price": 97,
                        "valid_intersection": True,
                    },
                    "pair_metrics": {
                        "reference_price": "100",
                        "start_width": "10",
                    },
                    "touches": {
                        "lower_touch_points": [
                            {"index": 99, "price": "99", "counted": True},
                        ],
                        "upper_touch_points": [
                            {"index": 99, "price": "101", "counted": True},
                        ],
                    },
                },
                "symbol": raw.symbol.value,
            }
            from robot_state_machine import initialize_state
            from scanner_geometry_cursor import (
                project_frozen_geometry_to_robot_1m,
                build_scanner_geometry_cursor_anchor,
            )
            geometry = snapshot["geometry"]
            source_ms = offset + 1_500_000
            snapshot.update({
                "scanner_source_timeframe": "5",
                "scanner_source_candle_time_ms": source_ms,
                "robot_handoff_ready": True,
                "robot_geometry": project_frozen_geometry_to_robot_1m(
                    geometry, source_timeframe="5",
                ),
                "scanner_geometry_cursor": build_scanner_geometry_cursor_anchor(
                    geometry_index=100,
                    source_candle_time_ms=source_ms,
                    timeframe="1",
                ),
            })
            state, _ = initialize_state({
                "status": "APPROVED",
                "timeframe": "1",
                "signal_snapshot": snapshot,
            })
            row, _ = robot._store.create_robot_candidate(
                candidate_id=raw.candidate_id,
                trading_account_id=robot.account_id,
                symbol=Symbol(raw.symbol.value),
                status="APPROVED",
                signal_snapshot=snapshot,
                approved_at_ms=raw.approved_at_ms,
                updated_at_ms=raw.approved_at_ms,
            )
            robot._store.save_robot_candidate_state(
                row.candidate_id,
                status="APPROVED",
                robot_state=state,
                expected_revision=row.state_revision,
                updated_at_ms=raw.approved_at_ms,
            )
            saved = robot._store.get_robot_candidate(row.candidate_id)
            self.assertEqual(saved.trading_account_id, robot.account_id)
            self.assertEqual(saved.signal_snapshot["pattern"], "Falling Wedge")
            self.assertEqual(saved.status, "APPROVED")
            self.assertEqual(saved.robot_state, state)

            from copy import deepcopy
            from tests.test_robot_pattern_flow_observer import _Context, _REST
            from terminal.market_data.pattern_flow_observer import PatternFlowObserver

            frames = deepcopy(detached["book_frames"])
            frames[-3][1]["data"]["b"] = [["101.5", "10"]]
            detached = {**detached, "book_frames": frames}
            ctx = _Context(detached["tape"])
            hub = SimpleNamespace(
                list_contexts=lambda: (ctx,),
                subscribe_flow_only=lambda _: ctx,
                release_flow_only=lambda _: None,
                promote_flow_research_book=lambda context, rolling=False: True,
                private_passive_wedge_snapshot=lambda _: detached,
                retain_box_flow_for_promotion=lambda context, expires_at_ms: True,
                release_box_flow_handoff=lambda _: None,
            )
            observer_clock = [now]
            observer = PatternFlowObserver(
                hub, _REST(recent, None, None), robot._store_path,
                clock_ms=lambda: observer_clock[0],
                get_candidates=lambda: (saved,),
                simulation_account=robot.account_id,
            )
            observer.bind_wedge_flow(lambda *args, **kwargs: None)
            self.assertEqual(observer.once(), 0)
            self.assertTrue(observer.recent_once())

            from terminal.application.robot_admission import candidate_snapshot_sha256

            with robot._store.robot_admission_transaction():
                robot._store.create_robot_reentry_campaign(
                    account=robot.account_id,
                    campaign_id="simulation-wedge-first-campaign",
                    first_candidate_id=saved.candidate_id,
                    frozen_thesis_sha256=candidate_snapshot_sha256(snapshot),
                    direction="LONG",
                    original_risk_budget_usdt=D("10"),
                    reserved_risk_usdt=D("10"),
                    reserved_at_ms=raw.approved_at_ms,
                )
            print("SIMULATION_WEDGE_CAMPAIGN_CREATED")

            ingress = CausalIngress(raw.symbol.value)
            driver = robot.create_passive_flow_driver(ingress)
            self.addCleanup(driver.close)

            closed_index = (now - 1) // 60_000 - 1
            session.step(minute(closed_index))
            self.assertLess(session.virtual_time_ms, now)

            depth = D("0.200") if partial else D("1000")
            stamp = now - 1
            payload = {
                "topic": "orderbook.200." + raw.symbol.value,
                "type": "snapshot", "ts": stamp, "cts": stamp,
                "data": {
                    "s": raw.symbol.value, "u": 1, "seq": 1,
                    "b": [["101.5", "1000"]],
                    "a": [["102", str(depth)], ["103", "1000"]],
                },
            }
            ingress.publish(MarketEvent(stamp * 10, "L2", payload))
            session.exchange.on_historical_book(BookState(
                raw.symbol.value, stamp, stamp, 1, 1,
                ((D("101.5"), D("1000")),),
                ((D("102"), depth), (D("103"), D("1000"))),
            ))
            if session.exchange.account_quote_protection_enabled:
                robot.after_historical_book_with_protection(
                    ingress.current_book_state, source_generation=ingress.current_book_generation,
                    fills=(), events=())
            ingress.advance_decision_cut(now)
            if exit_kind == "UNFILLED":
                venue = session.exchange
                with patch.object(venue, "match_historical_wedge_submission",
                                  return_value=None):
                    self.assertTrue(robot._dispatch_simulation_wedge(
                        observer, saved, runtime.version,
                    ))
                committed = robot._store.get_robot_candidate(saved.candidate_id)
                intent = committed.robot_state["execution"]["wedge_impulse_intent"]
                self.assertIsNotNone(venue.pending)
                self.assertEqual(venue.pending.order_id, intent["order_id"])
                self.assertEqual(len(robot._store.load_active_paper_limits_for_account(
                    robot.account_id)), 1)
                self.assertEqual(robot.robot_protection_coverage_roles(), {raw.symbol.value: "ENTRY_PENDING"})
                robot._synchronize_exchange()
                self.assertIsNotNone(venue.pending)
                self.assertEqual(venue.pending.order_id, intent["order_id"])
                self.assertFalse(venue._robot_limits)
                self.assertEqual(session.account.fills, ())
                return
            self.assertTrue(robot._dispatch_simulation_wedge(
                observer, saved, runtime.version,
            ))
            fill_ms = now
            if session.exchange.account_quote_protection_enabled:
                self.assertEqual(session.account.fills, ())
                self.assertIsNotNone(session.exchange.pending)
                fill_ms = now + 1
                observer_clock[0] = fill_ms
                ingress.publish(MarketEvent(fill_ms * 10, "L2", {
                    "topic": "orderbook.200." + raw.symbol.value,
                    "type": "delta", "ts": fill_ms, "cts": fill_ms,
                    "data": {"s": raw.symbol.value, "u": 2, "seq": 2,
                             "b": [["101.5", "1000"]], "a": [["102", str(depth)]]},
                }))
                book = ingress.current_book_state
                next_fill = session.exchange.on_historical_book(book)
                self.assertIsNotNone(next_fill)
                robot.after_historical_book_with_protection(
                    book, source_generation=ingress.current_book_generation,
                    fills=(next_fill,), events=(session.exchange.events[-1],))
                self.assertIsNone(robot._historical_wedge_entry_observer)
            self.assertFalse(robot._store.load_active_paper_limits_for_account(
                robot.account_id))
            committed = robot._store.get_robot_candidate(saved.candidate_id)
            intent = committed.robot_state["execution"]["wedge_impulse_intent"]
            self.assertEqual(saved.signal_snapshot["geometry"], snapshot["geometry"])
            venue = session.exchange
            self.assertEqual(len(session.account.fills), 1)
            fill = session.account.fills[0]
            self.assertEqual(fill.virtual_time_ms, fill_ms)
            expected = depth if partial else D(intent["quantity"])
            self.assertEqual(fill.quantity, expected)
            self.assertEqual(fill.price, D(intent["price"]))
            self.assertIsNone(venue.pending)
            self.assertEqual(venue._active_protection.entry.quantity, expected)
            self.assertEqual([e.kind for e in venue.events],
                ["SUBMITTED", "PARTIALLY_FILLED", "CANCELLED"] if partial
                else ["SUBMITTED", "FILLED"])
            if partial:
                robot.after_committed_minute()

            opened = robot._store.get_robot_candidate(saved.candidate_id)
            self.assertEqual(opened.status, "OPEN")
            self.assertEqual(robot.robot_protection_coverage_roles(), {raw.symbol.value: "EXPOSURE"})
            trade = robot._store.get_robot_trade(
                "robot-trade-" + saved.candidate_id
            )
            self.assertIsNotNone(trade)
            self.assertEqual(trade.entry_quantity, fill.quantity)
            self.assertEqual(trade.actual_wv, fill.quantity / D(intent["quantity"]))
            self.assertEqual(trade.entry_path, "LIMIT")
            print("SIMULATION_WEDGE_NATIVE_TRADE_OPEN", trade)
            from research.simulator_v2.virtual_exchange import TakerPrint

            if exit_kind.startswith("QUOTE_EXEC_"):
                from terminal.domain.models import ExecutionDedupKey
                leg = exit_kind.removeprefix("QUOTE_EXEC_")
                trigger = D(intent["stop_price"] if leg == "STOP" else intent["take_price"])
                crossed = trigger - D("0.1") if leg == "STOP" else trigger + D("0.1")
                # A qualifying last-price print cannot own the close in quote mode.
                self.assertIsNone(venue.on_historical_trade(TakerPrint(
                    raw.symbol.value, "external-owner-print", fill_ms + 1,
                    "Sell" if leg == "STOP" else "Buy", crossed, fill.quantity,
                )))
                self.assertEqual(session.account.fills, (fill,))

                def observe(stamp, uid, bid, depth, extra=False):
                    bids = [[str(bid), str(depth)]]
                    if extra:
                        bids.append([str(bid - D("0.1")), str(fill.quantity * 2)])
                    ingress.publish(MarketEvent(stamp * 10, "L2", {
                        "topic": "orderbook.200." + raw.symbol.value,
                        "type": "snapshot", "ts": stamp, "cts": stamp,
                        "data": {"s": raw.symbol.value, "u": uid, "seq": uid,
                                 "b": bids, "a": [[str(bid + D("0.1")), "1000"]]},
                    }))
                    state = ingress.current_book_state
                    self.assertIsNone(venue.on_historical_book(state))
                    # Exercise the same ordered receipt/quote boundary used by
                    # HistoricalExecutionFlowReplay, with the real durable Robot.
                    return robot.after_historical_book_with_protection(
                        state, source_generation=ingress.current_book_generation,
                        fills=(), events=(),
                    )

                first = observe(fill_ms + 10, 3, crossed, fill.quantity / 2)
                self.assertEqual(first.status, "DISPATCHING")
                self.assertEqual(first.winning_leg, leg)
                self.assertEqual(session.account.fills, (fill,))
                self.assertIsNone(robot._store.get_robot_trade(trade.trade_id).exit_time_ms)
                retreat = trigger + D("0.1") if leg == "STOP" else trigger - D("0.1")
                resolved = observe(fill_ms + 20, 4, retreat, fill.quantity / 2, extra=True)
                self.assertEqual(resolved.status, "RESOLVED")
                self.assertEqual(resolved.order_id, first.order_id)
                self.assertEqual(resolved.exec_id, first.exec_id)
                self.assertEqual(resolved.winning_leg, leg)
                exit_fill = session.account.fills[-1]
                self.assertEqual(len(session.account.fills), 2)
                self.assertEqual(exit_fill.quantity, fill.quantity)
                self.assertEqual(exit_fill.price, retreat - D("0.05"))
                execution = robot._store.get_execution(ExecutionDedupKey(
                    robot.account_id, Category.LINEAR, first.exec_id,
                ))
                self.assertEqual(execution.order_id, first.order_id)
                self.assertEqual(execution.price.value, exit_fill.price)
                closed = robot._store.get_robot_trade(trade.trade_id)
                self.assertEqual(closed.exit_reason, leg)
                self.assertEqual(closed.fees_costs_usdt, fill.fee + exit_fill.fee)
                self.assertEqual(robot._store.get_robot_candidate(saved.candidate_id).status, "CLOSED")
                self.assertEqual(robot.robot_protection_coverage_roles(), {})
                self.assertEqual(session.account.snapshot(
                    as_of_ms=fill_ms + 20, mark_price=retreat,
                ).position_quantity, D("0"))
                # Re-submission under the stable identity returns the same
                # receipt even after depth consumption, never an extra fill.
                self.assertEqual(venue.execute_account_protection_close(
                    order_id=first.order_id.value, exec_id=first.exec_id.value,
                    side="SELL", quantity=fill.quantity, book=ingress.current_book_state,
                ), exit_fill)
                self.assertEqual(len(session.account.fills), 2)
                self.assertIsNone(observe(fill_ms + 30, 5, retreat, fill.quantity))
                self.assertEqual(len(session.account.fills), 2)
                metrics = robot.protection_ingress_recent(1)
                self.assertEqual(metrics["recent_samples"], 5)
                self.assertEqual(metrics["current_pending"], 0)
                return

            if exit_kind == "QUOTE_OWNER_STOP":
                stop = D(intent["stop_price"])
                # Test the shared native owner on causal quotes only. Do not
                # feed these quotes to the legacy trade-trigger venue path.
                def observe(stamp, uid, bid, ask):
                    ingress.publish(MarketEvent(stamp * 10, "L2", {
                        "topic": "orderbook.200." + raw.symbol.value,
                        "type": "snapshot", "ts": stamp, "cts": stamp,
                        "data": {
                            "s": raw.symbol.value, "u": uid, "seq": uid,
                            "b": [[str(bid), "1000"]],
                            "a": [[str(ask), "1000"]],
                        },
                    }))
                    return robot.observe_historical_protection_book(
                        ingress.current_book_state,
                        source_generation=ingress.current_book_generation,
                    )

                self.assertIsNone(observe(fill_ms + 10, 2, stop + D("0.1"), stop + D("0.2")))
                first = observe(fill_ms + 20, 3, stop - D("0.1"), stop)
                self.assertEqual(first.status, "TRIGGERED")
                self.assertEqual(first.winning_leg, "STOP")
                self.assertEqual(first.trigger_price, stop)
                self.assertEqual(first.observed_exit_price, stop - D("0.1"))
                self.assertEqual(first.observed_quantity, fill.quantity)
                self.assertEqual(first.trading_account_id, robot.account_id)
                self.assertEqual(robot.robot_protection_coverage_roles(), {raw.symbol.value: "OBLIGATION"})
                retreat = observe(fill_ms + 30, 4, stop + D("0.1"), stop + D("0.2"))
                self.assertEqual(retreat, first)
                self.assertEqual(robot._store.load_unresolved_paper_protection_obligations(
                    robot.account_id), (first,))
                self.assertEqual(robot._store.load_unresolved_paper_protection_obligations(
                    TradingAccountId("paper")), ())
                self.assertEqual(session.account.fills, (fill,))
                self.assertIsNone(robot._store.get_robot_trade(trade.trade_id).exit_time_ms)

                # The shared dispatch boundary must not confuse an accepted
                # venue request with a durable execution, even after retreat.
                from terminal.application.robot_protection_owner import (
                    dispatch_account_protection_obligation,
                )
                from terminal.paper.executor import PaperMarketExecutor
                clock = [fill_ms + 30]
                validator = PaperMarketExecutor(
                    None, None, max_book_age_ms=1000, clock_ms=lambda: clock[0],
                )
                requests = []
                port = SimpleNamespace(
                    validate_book=validator.validate_book,
                    execute=lambda **request: requests.append(request),
                )

                def unexpected(*args, **kwargs):
                    self.fail("unproven protection must not finalize or attest a partial")

                book = robot.market_book(raw.symbol.value)
                def drive(account):
                    return dispatch_account_protection_obligation(
                        robot._store, account, first, now_ms=clock[0],
                        recovery_book=book, streamed_book=lambda _: None,
                        market_executor=port, partial_reader=unexpected,
                        finalize=unexpected,
                    )

                with self.assertRaisesRegex(ValueError, "another account"):
                    drive(TradingAccountId("paper"))
                clock[0] += 1001
                self.assertEqual(drive(robot.account_id), first)
                self.assertEqual(requests, [])
                clock[0] = book.received_at_ms
                pending = drive(robot.account_id)
                self.assertEqual(pending.status, "DISPATCHING")
                self.assertEqual(len(requests), 1)
                self.assertEqual(requests[0]["order_id"], first.order_id)
                self.assertEqual(requests[0]["exec_id"], first.exec_id)
                self.assertEqual(requests[0]["trading_account_id"], robot.account_id)
                self.assertEqual(requests[0]["quantity"].value, fill.quantity)
                self.assertEqual(session.account.fills, (fill,))
                self.assertIsNone(robot._store.get_robot_trade(trade.trade_id).exit_time_ms)
                return

            if exit_kind == "STOP":
                stop_ms = fill_ms + 100
                stop = D(intent["stop_price"])
                stop_bid = stop - D("0.1")
                stop_ask = stop
                fill_index = len(session.account.fills)
                event_index = len(venue.events)

                venue.on_historical_trade(TakerPrint(
                    raw.symbol.value, "wedge-stop-print",
                    stop_ms, "Sell", stop_bid, fill.quantity,
                ))
                settlement_ms = stop_ms + 1
                payload = {
                    "topic": "orderbook.200." + raw.symbol.value,
                    "type": "snapshot",
                    "ts": settlement_ms, "cts": settlement_ms,
                    "data": {
                        "s": raw.symbol.value, "u": 3, "seq": 3,
                        "b": [[str(stop_bid), "1000"]],
                        "a": [[str(stop_ask), "1000"]],
                    },
                }
                ingress.publish(MarketEvent(
                    settlement_ms * 10, "L2", payload,
                ))
                exit_fill = venue.on_historical_book(BookState(
                    raw.symbol.value, settlement_ms, settlement_ms, 3, 3,
                    ((stop_bid, D("1000")),),
                    ((stop_ask, D("1000")),),
                ))
            else:
                settlement_ms = fill_ms + 100
                take = D(intent["take_price"])
                stop_bid = take + D("0.1")
                fill_index = len(session.account.fills)
                event_index = len(venue.events)
                ingress.publish(MarketEvent(
                    settlement_ms * 10, "TRADE", {
                        "symbol": raw.symbol.value,
                        "trdMatchID": "wedge-take-print",
                        "side": "Buy",
                        "price": str(stop_bid),
                        "size": str(fill.quantity),
                    },
                ))
                self.assertEqual(robot.virtual_clock_ms(), settlement_ms)
                exit_fill = venue.on_historical_trade(TakerPrint(
                    raw.symbol.value, "wedge-take-print",
                    settlement_ms, "Buy", stop_bid, fill.quantity,
                ))
            self.assertIsNotNone(exit_fill)
            self.assertEqual(exit_fill.quantity, fill.quantity)
            fills = tuple(session.account.fills[fill_index:])
            events = tuple(
                event for event in venue.events[event_index:]
                if event.kind in {"FILLED", "STOP_FILLED", "TAKE_FILLED"}
            )
            self.assertEqual(len(fills), 1)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].kind, exit_kind + "_FILLED")
            robot.after_historical_events(fills, events)

            closed = robot._store.get_robot_trade(trade.trade_id)
            self.assertEqual(closed.exit_reason, exit_kind)
            self.assertEqual(closed.exit_price, exit_fill.price)
            if exit_kind == "STOP":
                self.assertLess(closed.realized_pnl_usdt, D("0"))
            else:
                self.assertGreater(closed.realized_pnl_usdt, D("0"))
                self.assertEqual(closed.exit_price, D(intent["take_price"]))
            self.assertEqual(
                robot._store.get_robot_candidate(saved.candidate_id).status,
                "CLOSED",
            )
            self.assertEqual(
                session.account.snapshot(
                    as_of_ms=settlement_ms, mark_price=stop_bid,
                ).position_quantity, D("0"),
            )
            self.assertFalse(
                robot._store.load_active_paper_limits_for_account(
                    robot.account_id
                )
            )
            self.assertEqual(robot.robot_protection_coverage_roles(), {})
            print("SIMULATION_WEDGE_" + exit_kind + "_CLOSED", closed)



    def test_connected_causal_clock_and_book(self):
        from research.simulator_v2.virtual_exchange import BookState
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._closed = False
        robot._historical_event_clock_ms = None
        robot._historical_market = None
        robot._causal_ingress = None
        robot._tick_size = D("0.01")
        exchange = SimpleNamespace(execution_mode="HISTORICAL_L2", _l2_book=None)
        robot.session = SimpleNamespace(
            virtual_time_ms=60000, exchange=exchange,
            account=SimpleNamespace(symbol="BTCUSDT"),
        )
        self.assertEqual(robot.virtual_clock_ms(), 60000)
        self.assertIsNone(robot.market_book("BTCUSDT"))
        exchange._l2_book = BookState(
            "BTCUSDT", 60001, 60001, 1, 1,
            ((D("99"), D("2")),), ((D("100"), D("3")),))
        with self.assertRaises(SimulationExecutionNotConnected):
            robot.market_book("BTCUSDT")
        robot.advance_historical_event_clock(60001)
        self.assertEqual(robot.virtual_clock_ms(), 60001)
        self.assertEqual(robot.market_book("BTCUSDT").received_at_ms, 60001)
        with self.assertRaises(ValueError):
            robot.advance_historical_event_clock(60000)
        exchange.execution_mode = "OHLC"
        self.assertEqual(robot.virtual_clock_ms(), 60000)
        with self.assertRaises(SimulationExecutionNotConnected):
            robot.advance_historical_event_clock(60002)

    def test_historical_apply_fill_accepts_completed_cut_and_rejects_future(self):
        from research.simulator_v2.virtual_account import VirtualFill

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot.account_id = TradingAccountId("simulation:history")
        robot._store = MagicMock()
        robot._store.get_execution.return_value = None
        robot._store.get_position_projection.return_value = None
        robot._store.get_paper_limit.return_value = None
        robot._completed_market_ids = set()
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(execution_mode="HISTORICAL_L2"),
            account=SimpleNamespace(simulation_run_id="history", symbol="BTCUSDT"),
        )
        robot.virtual_clock_ms = lambda: 60_002
        completed = VirtualFill(
            "history", "BTCUSDT", "completed_fill", 60_001,
            "BUY", D("2"), D("100"), D("0.04"),
        )

        robot._apply_fill(completed, "entry_0123456789abcdef")

        robot._store.apply_execution_once.assert_called_once()
        future = VirtualFill(
            "history", "BTCUSDT", "future_fill", 60_003,
            "BUY", D("2"), D("100"), D("0.04"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical execution clock mismatch",
        ):
            robot._apply_fill(future, "entry_0123456789abcdef")
        self.assertEqual(robot._store.apply_execution_once.call_count, 1)

    def test_historical_entry_receipt_reaches_native_ledger_once(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from research.simulator_v2.virtual_exchange import OrderEvent

        applied = []
        processed = []
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._historical_wedge_entry_observer = None
        robot._closed = False
        robot._source_candidate_id = "source"
        robot.account_id = TradingAccountId("simulation:history")
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(execution_mode="HISTORICAL_L2"),
            account=SimpleNamespace(
                simulation_run_id="history", symbol="BTCUSDT",
            ),
        )
        robot.virtual_clock_ms = lambda: 60_001
        robot.order_ownership = lambda: {"entry_0123456789abcdef": ("source", "ENTRY")}
        robot._apply_fill = lambda fill, order_id: applied.append((fill, order_id))
        robot._monitor = SimpleNamespace(
            process_authoritative_fill=lambda symbol: processed.append(symbol),
        )
        robot._drive_robot = lambda: processed.append("DRIVEN")
        fill = VirtualFill(
            "history", "BTCUSDT", "entry_0123456789abcdef_fill", 60_001,
            "BUY", D("2"), D("100"), D("0.04"),
        )
        event = OrderEvent(
            "entry_0123456789abcdef", "FILLED", 60_001, order_type="LIMIT",
        )

        robot.after_historical_events((fill,), (event,))

        self.assertEqual(applied, [(fill, "entry_0123456789abcdef")])
        self.assertEqual(processed, ["BTCUSDT", "DRIVEN"])

    def test_historical_take_uses_durable_exit_obligation_and_finalizer(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from research.simulator_v2.virtual_exchange import (
            BookState, HistoricalTakeSettlement, OrderEvent,
        )
        from terminal.domain.models import (
            ExecutionId, OrderId, PositionSide, Quantity,
        )

        fill = VirtualFill(
            "history", "BTCUSDT", "entry_0123456789abcdef_take_fill", 60_003,
            "SELL", D("2"), D("110"), D("0.044"),
        )
        book = BookState(
            "BTCUSDT", 60_002, 60_002, 7, 9,
            ((D("109"), D("3")),), ((D("110"), D("4")),),
        )
        evidence = HistoricalTakeSettlement(
            fill, "entry_0123456789abcdef", 60_003, D("111"), D("110"), book,
        )
        triggered = SimpleNamespace(
            obligation_id="obligation-1", order_id=OrderId("exit_0123456789abcdef"),
            exec_id=ExecutionId("exec_0123456789abcdef"), version=1,
        )
        dispatching = SimpleNamespace(
            obligation_id=triggered.obligation_id, order_id=triggered.order_id,
            exec_id=triggered.exec_id, version=2,
        )
        store = MagicMock()
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", pattern="IKIGAI_BOX", take_price=D("110"),
        )
        store.get_protection_projection.return_value = SimpleNamespace(
            version=3, status="confirmed_active", pending_command_id=None,
            take_profit=D("110"),
        )
        store.get_position_projection.return_value = SimpleNamespace(
            side=PositionSide.LONG, quantity=Quantity(D("2")),
        )
        store.latch_paper_protection_obligation.return_value = (triggered, True)
        store.transition_paper_protection_obligation.return_value = dispatching
        store.get_execution.return_value = object()

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._historical_wedge_entry_observer = None
        robot._closed = False
        robot._source_candidate_id = "source"
        robot.account_id = TradingAccountId("simulation:history")
        robot._store = store
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(
                execution_mode="HISTORICAL_L2",
                last_historical_take_settlement=evidence,
            ),
            account=SimpleNamespace(simulation_run_id="history", symbol="BTCUSDT"),
        )
        # Delivery may trail the exchange event within its completed bucket.
        robot.virtual_clock_ms = lambda: 60_004
        robot.order_ownership = lambda: {
            "entry_0123456789abcdef": ("source", "ENTRY"),
        }
        robot._apply_fill = MagicMock()
        robot._drive_robot = MagicMock()
        robot._monitor = MagicMock()
        event = OrderEvent(
            "entry_0123456789abcdef", "TAKE_FILLED", 60_003, order_type="TAKE",
        )

        with patch(
            "research.simulator_v2.robot_sandbox.finalize_box_protection_obligation"
        ) as finalize:
            robot.after_historical_events((fill,), (event,))

        store.reserve_box_order_identity.assert_called_once_with(
            "source", order_id=triggered.order_id, role="EXIT", slot=0,
        )
        robot._apply_fill.assert_called_once_with(
            fill, triggered.order_id.value, execution_id=triggered.exec_id,
        )
        finalize.assert_called_once_with(store, dispatching, store.get_open_robot_trade_for_symbol.return_value,
                                         now_ms=60_003)
        robot._monitor.process_authoritative_fill.assert_not_called()
        robot._drive_robot.assert_called_once_with()

        # Immutable source evidence is checked before any exit-ledger mutation.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_take_settlement = (
            __import__("dataclasses").replace(evidence, take_price=D("109"))
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical TAKE unproven: TAKE_PRICE",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

        # The durable OPEN trade, not the STOP-only projection, owns TAKE terms.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_take_settlement = evidence
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", pattern="IKIGAI_BOX", take_price=D("109"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical TAKE unproven: TRADE_TAKE_PRICE",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

    def test_historical_stop_uses_durable_exit_obligation_and_finalizer(self):
        import dataclasses

        from research.simulator_v2.virtual_account import VirtualFill
        from research.simulator_v2.virtual_exchange import (
            BookState, HistoricalStopSettlement, OrderEvent,
        )
        from terminal.domain.models import (
            ExecutionId, OrderId, PositionSide, Quantity,
        )

        fill = VirtualFill(
            "history", "BTCUSDT", "entry_0123456789abcdef_stop_fill", 60_003,
            "SELL", D("2"), D("99.5"), D("0.04"),
        )
        book = BookState(
            "BTCUSDT", 60_003, 60_002, 7, 9,
            ((D("99.5"), D("3")),), ((D("99.6"), D("4")),),
        )
        evidence = HistoricalStopSettlement(
            fill, "entry_0123456789abcdef", 60_000, D("99.4"), D("100"), book,
        )
        triggered = SimpleNamespace(
            obligation_id="obligation-1", order_id=OrderId("exit_0123456789abcdef"),
            exec_id=ExecutionId("exec_0123456789abcdef"), version=1,
        )
        dispatching = SimpleNamespace(
            obligation_id=triggered.obligation_id, order_id=triggered.order_id,
            exec_id=triggered.exec_id, version=2,
        )
        store = MagicMock()
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", pattern="IKIGAI_BOX", stop_price=D("100"),
        )
        store.get_protection_projection.return_value = SimpleNamespace(
            version=3, status="confirmed_active", pending_command_id=None,
            stop_loss=D("100"),
        )
        store.get_position_projection.return_value = SimpleNamespace(
            side=PositionSide.LONG, quantity=Quantity(D("2")),
        )
        store.latch_paper_protection_obligation.return_value = (triggered, True)
        store.transition_paper_protection_obligation.return_value = dispatching
        store.get_execution.return_value = object()

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._historical_wedge_entry_observer = None
        robot._closed = False
        robot._source_candidate_id = "source"
        robot.account_id = TradingAccountId("simulation:history")
        robot._store = store
        robot.session = SimpleNamespace(
            exchange=SimpleNamespace(
                execution_mode="HISTORICAL_L2",
                last_historical_stop_settlement=evidence,
            ),
            account=SimpleNamespace(simulation_run_id="history", symbol="BTCUSDT"),
        )
        robot.virtual_clock_ms = lambda: 60_004
        robot.order_ownership = lambda: {
            "entry_0123456789abcdef": ("source", "ENTRY"),
        }
        robot._apply_fill = MagicMock()
        robot._drive_robot = MagicMock()
        robot._monitor = MagicMock()
        event = OrderEvent(
            "entry_0123456789abcdef", "STOP_FILLED", 60_003, order_type="STOP",
        )

        with patch(
            "research.simulator_v2.robot_sandbox.finalize_box_protection_obligation"
        ) as finalize:
            robot.after_historical_events((fill,), (event,))

        store.latch_paper_protection_obligation.assert_called_once_with(
            trade_id="trade-1", protection_version=3,
            winning_leg="STOP", trigger_price=D("100"),
            observed_exit_price=D("99.5"), observed_quantity=D("2"),
            market_event_id=(
                "simulation:history:stop:entry_0123456789abcdef:60000"
            ),
            source_received_at_ms=60_003,
            source_generation=0, source_sequence=9, source_update_id=7,
            source_event_at_ms=60_000, source_matching_engine_cts_ms=60_002,
            observed_bid_price=D("99.5"), observed_ask_price=D("99.6"),
            latched_at_ms=60_003,
        )
        store.reserve_box_order_identity.assert_called_once_with(
            "source", order_id=triggered.order_id, role="EXIT", slot=0,
        )
        robot._apply_fill.assert_called_once_with(
            fill, triggered.order_id.value, execution_id=triggered.exec_id,
        )
        finalize.assert_called_once_with(
            store, dispatching,
            store.get_open_robot_trade_for_symbol.return_value,
            now_ms=60_003,
        )
        robot._monitor.process_authoritative_fill.assert_not_called()
        robot._drive_robot.assert_called_once_with()

        # Immutable source evidence is checked before any exit-ledger mutation.
        negatives = [
            (dataclasses.replace(evidence, receipt=object()), "EVIDENCE_RECEIPT"),
            (dataclasses.replace(evidence, entry_order_id="other"), "ENTRY_ORDER_ID"),
            (None, "EVIDENCE_MISSING"),
            (dataclasses.replace(evidence, trigger_at_ms=60_003), "TRIGGER_ORDER"),
        ]
        for broken, refusal in negatives:
            store.reset_mock()
            robot._apply_fill.reset_mock()
            robot.session.exchange.last_historical_stop_settlement = broken
            with self.assertRaisesRegex(
                SimulationExecutionNotConnected,
                f"historical STOP unproven: {refusal}",
            ):
                robot.after_historical_events((fill,), (event,))
            store.latch_paper_protection_obligation.assert_not_called()
            robot._apply_fill.assert_not_called()

        # The armed protection owns the STOP terms, not the receipt alone.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_stop_settlement = evidence
        store.get_protection_projection.return_value = SimpleNamespace(
            version=3, status="confirmed_active", pending_command_id=None,
            stop_loss=D("101"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical STOP unproven: STOP_LOSS",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

        # The durable OPEN trade, not the STOP-only projection, owns STOP terms.
        store.reset_mock()
        robot._apply_fill.reset_mock()
        robot.session.exchange.last_historical_stop_settlement = evidence
        store.get_protection_projection.return_value = SimpleNamespace(
            version=3, status="confirmed_active", pending_command_id=None,
            stop_loss=D("100"),
        )
        store.get_open_robot_trade_for_symbol.return_value = SimpleNamespace(
            trade_id="trade-1", pattern="IKIGAI_BOX", stop_price=D("101"),
        )
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected, "historical STOP unproven: TRADE_STOP_PRICE",
        ):
            robot.after_historical_events((fill,), (event,))
        store.latch_paper_protection_obligation.assert_not_called()
        robot._apply_fill.assert_not_called()

    def test_historical_stop_parity_hits_real_store_and_finalizer(self):
        import tempfile
        from pathlib import Path

        from robot_entry_flow_evidence import TakerPrint
        from research.historical_market_replay import Candle
        from research.simulator_v2.historical_orderbook import BookState
        from research.simulator_v2.timeline import MINUTE_MS
        from research.simulator_v2.virtual_account import VirtualAccount
        from research.simulator_v2.virtual_exchange import MarketRequest, VirtualExchange
        from terminal.domain.models import (
            Category, Execution, ExecutionDedupKey, ExecutionId, Notional,
            OrderId, OrderSide, PositionKey, PositionSide, Price, Quantity,
            Symbol,
        )
        from terminal.persistence.sqlite_store import (
            PositionProjectionUpdate, ProtectionProjectionRecord, SQLiteStore,
        )
        from tests.test_box_plan_persistence import snapshot as box_snapshot

        tmp = tempfile.TemporaryDirectory(prefix="bybitscanner-stop-parity-")
        self.addCleanup(tmp.cleanup)
        store = SQLiteStore.open(
            Path(tmp.name) / "simulation.sqlite3",
            allow_simulation_box_accounts=True,
        )
        self.addCleanup(store.close)
        account_id = TradingAccountId("simulation:history")
        store.initialize_robot_runtime_state(account_id, updated_at_ms=0)
        symbol = Symbol("BTCUSDT")
        key = PositionKey(account_id, Category.LINEAR, symbol, 0)

        raw = box_snapshot()
        raw["identity"]["symbol"] = symbol.value
        source, _ = store.save_box_plan_only_for_account(
            snapshot=raw, trading_account_id=account_id, created_at_ms=3001,
        )
        candidate, _ = store.handoff_box_plan_to_robot_for_account(
            source.candidate_id, trading_account_id=account_id, symbol=source.symbol,
            expected_snapshot_sha256=source.snapshot_sha256, approved_at_ms=3002,
        )
        self.assertTrue(store.begin_box_attempt_ownership(source.candidate_id))

        # Original L2 evidence: bracketed market entry, stop trigger print and
        # settlement book all pass through the real VirtualExchange handling.
        venue = VirtualExchange(
            account=VirtualAccount(
                simulation_run_id="history", symbol=symbol.value,
                initial_balance=D("1000"),
            ),
            execution_mode="HISTORICAL_L2",
        )
        venue.on_closed_minute(Candle(
            start_ms=0, interval_ms=MINUTE_MS, open=D("100"), high=D("110"),
            low=D("90"), close=D("105"), volume=D("10"),
        ))
        stamp = MINUTE_MS + 10
        entry_book = BookState(
            symbol.value, stamp, stamp, 1, 1,
            ((D("93"), D("3")),), ((D("94"), D("2")), (D("95"), D("3"))),
        )
        venue.on_historical_book(entry_book)
        order = MarketRequest("entry-0123456789abcdef", "BUY", D("2"))
        venue.submit_robot_market(order, submitted_at_ms=stamp + 1)
        execution_book = BookState(
            symbol.value, stamp + 2, stamp + 2, 2, 2,
            entry_book.bids, entry_book.asks,
        )
        entry_fill = venue.execute_protected_historical_robot_market(
            execution_book, order_id=order.order_id,
            stop_price=D("90"), take_price=D("99"),
        )
        self.assertEqual(entry_fill.price, D("94"))
        self.assertEqual(entry_fill.quantity, D("2"))
        # Original stop trigger print is held, not settled, by the exchange.
        self.assertIsNone(venue.on_historical_trade(TakerPrint(
            symbol.value, "stop-print", stamp + 3, "Sell", D("89"), D("2"),
        )))
        settlement_book = BookState(
            symbol.value, stamp + 4, stamp + 4, 3, 3,
            ((D("88.5"), D("3")),), ((D("89.5"), D("3")),),
        )
        exit_fill = venue.on_historical_book(settlement_book)
        self.assertIsNotNone(exit_fill)
        evidence = venue.last_historical_stop_settlement
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.receipt, exit_fill)
        self.assertEqual(evidence.entry_order_id, order.order_id)
        self.assertEqual(evidence.stop_price, D("90"))
        self.assertEqual(evidence.book, settlement_book)
        stop_event = venue.events[-1]
        self.assertEqual(stop_event.kind, "STOP_FILLED")
        self.assertEqual(stop_event.order_id, order.order_id)

        # Real native ledger mirrors the same proven entry economics.
        trade, _ = store.create_robot_trade(
            trade_id=f"robot-trade-{candidate.candidate_id}",
            trading_account_id=account_id, candidate_id=candidate.candidate_id,
            symbol=symbol, direction="LONG", pattern="IKIGAI_BOX",
            source_timeframe="5", signal_time_ms=3002, entry_time_ms=3100,
            entry_path="MARKET", actual_wv=D("0.25"),
            average_entry=entry_fill.price, stop_price=D("90"),
            take_price=D("99"), entry_quantity=entry_fill.quantity,
            entry_position_version=1, created_at_ms=3100,
        )
        self.assertTrue(store.reserve_box_order_identity(
            source.candidate_id, order_id=OrderId(order.order_id),
            role="ENTRY", slot=1,
        ))
        store.apply_execution_once(
            Execution(
                ExecutionDedupKey(
                    account_id, Category.LINEAR, ExecutionId("exec-entry-1"),
                ),
                OrderId(order.order_id), symbol, OrderSide.BUY,
                Price(entry_fill.price), Quantity(entry_fill.quantity),
                entry_fill.fee, 3100,
            ),
            PositionProjectionUpdate(
                key, PositionSide.LONG, Quantity(entry_fill.quantity),
                Price(entry_fill.price), D("0"), entry_fill.fee,
                Notional(entry_fill.price * entry_fill.quantity),
                "synced", None, 3100,
            ),
        )
        store.upsert_protection_projection(
            ProtectionProjectionRecord(
                position_key=key, status="confirmed_active",
                take_profit=D("99"), stop_loss=D("90"), trailing_stop=None,
                pending_command_id=None, version=1,
                evidence_at_ms=3100, updated_at_ms=3100,
            ),
            expected_version=None,
        )

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot._closed = False
        robot._source_candidate_id = source.candidate_id
        robot._source_candidate_ids = [source.candidate_id]
        robot._completed_market_ids = set()
        robot.account_id = account_id
        robot._store = store
        robot.session = SimpleNamespace(
            exchange=venue,
            account=SimpleNamespace(
                simulation_run_id="history", symbol=symbol.value,
            ),
        )
        robot.virtual_clock_ms = lambda: stamp + 4

        for oid, side, price, role, slot in (
            ("remaining-entry", OrderSide.BUY, D("85"), "ENTRY", 2),
            ("remaining-take", OrderSide.SELL, D("99"), "EXIT", 1),
            ("unrelated-limit", OrderSide.BUY, D("80"), None, None),
        ):
            if role is not None:
                self.assertTrue(store.reserve_box_order_identity(
                    source.candidate_id, order_id=OrderId(oid),
                    role=role, slot=slot,
                ))
            store.create_paper_limit(
                client_action_id=oid, request_fingerprint=oid,
                order_id=OrderId(oid), order_link_id=oid,
                trading_account_id=account_id, symbol=symbol,
                side=side, price=price, quantity=D("2"),
                created_at_ms=stamp + 2,
            )
            self.assertNotIn(
                store.get_paper_limit(oid, account_id).status,
                ("filled", "cancelled"),
            )

        robot._apply_historical_stop_fill(exit_fill, stop_event)

        for oid in ("remaining-entry", "remaining-take"):
            self.assertEqual(
                store.get_paper_limit(oid, account_id).status, "cancelled",
            )
        self.assertNotIn(
            store.get_paper_limit("unrelated-limit", account_id).status,
            ("filled", "cancelled"),
        )

        closed = store.get_robot_trade(trade.trade_id)
        self.assertIsNotNone(closed.exit_time_ms)
        self.assertEqual(closed.exit_reason, "STOP")
        self.assertEqual(closed.exit_price, exit_fill.price)
        self.assertEqual(closed.exit_time_ms, exit_fill.virtual_time_ms)
        self.assertEqual(
            closed.fees_costs_usdt, entry_fill.fee + exit_fill.fee,
        )
        flat = store.get_position_projection(key)
        self.assertIs(flat.side, PositionSide.FLAT)
        self.assertEqual(flat.quantity.value, D("0"))
        self.assertIsNone(store.get_protection_projection(key))
        self.assertIsNone(store.get_open_robot_trade_for_symbol(account_id, symbol))
        self.assertEqual(
            len(store.load_executions_for_symbol(account_id, symbol)), 2,
        )

        # Replay of the same original receipt stays fail-closed: the position
        # is FLAT and no third execution may enter the journal.
        with self.assertRaisesRegex(
            SimulationExecutionNotConnected,
            "historical STOP unproven: POSITION_SIDE",
        ):
            robot._apply_historical_stop_fill(exit_fill, stop_event)
        self.assertEqual(
            len(store.load_executions_for_symbol(account_id, symbol)), 2,
        )
    def test_box_commit_uses_paper_quote_age_policy_and_releases_pin_on_refusal(self):
        from terminal.application.robot_breakout_monitor import (
            DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS,
        )

        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot.account_id = TradingAccountId("simulation:box-age")
        robot._store = MagicMock()
        robot._store.get_robot_runtime_state.return_value = SimpleNamespace(
            version=3, mode="ROBOT_RUNNING", recovery_status="READY",
        )
        record = SimpleNamespace(
            trading_account_id=robot.account_id, candidate_id="box",
            state_revision=1,
        )
        robot._simulation_impulse_instrument = MagicMock(return_value=object())
        robot._submit_simulation_impulse_intent = MagicMock()
        observer = MagicMock()
        observer.pin_box_recent_for_entry.return_value = True
        with patch(
            "terminal.application.ikigai_box_first_grid.commit_simulation_box_impulse_entry",
            return_value=None,
        ) as commit:
            self.assertFalse(robot._commit_simulation_impulse(observer, record, 3))

        self.assertEqual(commit.call_count, 1)
        self.assertEqual(commit.call_args.kwargs["max_book_age_ms"],
                         DEFAULT_LATE_MARKET_MAX_BOOK_AGE_MS)
        robot._submit_simulation_impulse_intent.assert_not_called()
        observer.release_box_entry_pin.assert_called_once_with()

    def test_box_native_owner_keeps_partial_until_original_expiry_then_sizes_take(self):
        """Actual venue + isolated owner; source continuity and pin are synthetic."""
        from dataclasses import replace
        from research.simulator_v2.virtual_exchange import BookState
        from terminal.application.ikigai_box_first_grid import commit_simulation_box_impulse_entry
        from terminal.application.ikigai_box_catchup import (
            build_box_impulse_exit_spec, build_simulation_box_impulse_exit_spec,
        )
        from terminal.domain.models import PositionKey, Symbol
        from tests.test_simulator_v2_box_lifecycle import terms, IkigaiScannerConfig
        from tests.test_sustained_absorption import L200WindowTests

        for direction, scenario in ((d, case) for d in ("LONG", "SHORT")
                                    for case in ("TTL", "TTL_PARTIAL_TAKE", "TTL_PARTIAL_STOP", "STOP", "STOP_RETRY")):
            with self.subTest(direction=direction, scenario=scenario):
                original, frozen, receipt, book, now = L200WindowTests().impulse_entry_fixture(direction)
                session = VirtualReplaySession(
                    simulation_run_id="box-partial-" + direction.lower() + "-" + scenario.lower(), symbol=frozen.symbol.value,
                    initial_balance=D("5000"), execution_mode="HISTORICAL_L2",
                    ikigai_scanner_config=IkigaiScannerConfig(window_bars=50, timeframes=("1m",)),
                )
                session.step(minute((now - 1) // 60_000 - 1))
                instrument = replace(_instrument(frozen.symbol.value), tick_size=D("0.01"),
                                     quantity_step=D("0.1"), min_order_quantity=D("0.1"))
                risk_terms = replace(terms(), quantity_step=D("0.1"), minimum_quantity=D("0.1"))
                with ConnectedSimulationRobot(
                    session, tick_size=instrument.tick_size, terms=risk_terms, instrument=instrument,
                ) as robot:
                    robot.advance_historical_event_clock(now)
                    store, account = robot._store, robot.account_id
                    source, _ = store.save_box_plan_only_for_account(
                        snapshot=frozen.signal_snapshot, trading_account_id=account,
                        created_at_ms=frozen.updated_at_ms)
                    record, _ = store.handoff_box_plan_to_robot_for_account(
                        source.candidate_id, trading_account_id=account, symbol=source.symbol,
                        expected_snapshot_sha256=source.snapshot_sha256,
                        approved_at_ms=original.approved_at_ms)
                    pinned = replace(receipt, absorption=replace(
                        receipt.absorption, candidate_id=record.candidate_id,
                        state_revision=record.state_revision, snapshot_sha256=record.snapshot_sha256))
                    epoch = store.get_robot_runtime_state(account).version
                    reasons = []
                    committed = commit_simulation_box_impulse_entry(
                        store, account=account, candidate_id=record.candidate_id,
                        expected_revision=record.state_revision, expected_ready_version=epoch,
                        get_receipt=lambda _: pinned, get_book=lambda _: book,
                        instrument=instrument, coverage_ready=lambda _: True,
                        clock_ms=robot.virtual_clock_ms, max_book_age_ms=1000,
                        risk_reader=lambda *args, **kwargs: (D("10"), {}),
                        rejection=reasons)
                    self.assertIsNotNone(committed, reasons)
                    intent = committed.robot_state["execution"]["box_impulse_intent"]
                    expiry = intent["expires_at_ms"]
                    self.assertGreaterEqual(expiry, now + 2)
                    self.assertEqual(D(intent["quantity"]), D("2"))
                    robot._source_candidate_id = source.candidate_id
                    robot._source_candidate_ids.append(source.candidate_id)
                    key = PositionKey(account, Category.LINEAR, source.symbol, 0)
                    venue = session.exchange
                    venue.enable_account_quote_protection()
                    original_book = BookState(
                        source.symbol.value, now - 1, now - 1, 1, 1,
                        tuple((level.price.value, D("0.5")) for level in book.bids),
                        tuple((level.price.value, D("0.5")) for level in book.asks),
                    )
                    venue.on_historical_book(original_book)
                    observer = SimpleNamespace(box_impulse_source_current=lambda _: True)

                    def eligible(state):
                        # Test source boundary only; run the actual durable gate and matcher.
                        with patch.object(robot, "_historical_quote_source_current", return_value=True), \
                                patch.object(robot, "market_book", return_value=book):
                            return robot._historical_box_quote_eligible(
                                observer, record.candidate_id, epoch, state)

                    robot._submit_simulation_impulse_intent(committed, quote_eligible=eligible)
                    for index, timestamp in enumerate((now + 1, now + 2), 1):
                        robot.advance_historical_event_clock(timestamp)
                        quote = replace(
                            original_book, available_at_ms=timestamp, engine_at_ms=timestamp,
                            sequence=index + 1, update_id=index + 1)
                        fill = venue.on_historical_book(quote)
                        self.assertIsNotNone(fill)
                        self.assertEqual(fill.quantity, D("0.5"))
                        robot.after_historical_events((fill,), (venue.events[-1],), drive=False)
                        self.assertEqual(venue.active_protection.entry.quantity, D("0.5") * index)
                        self.assertEqual(venue.pending.quantity, D("2") - D("0.5") * index)
                        robot._synchronize_exchange()
                        order = store.get_paper_limit(intent["order_id"], account)
                        self.assertEqual(order.status, "partially_filled")
                        self.assertEqual(order.filled_quantity, D("0.5") * index)
                        self.assertEqual(store.get_robot_runtime_state(account).recovery_status, "READY")
                        protection = store.get_protection_projection(key)
                        self.assertEqual(protection.status, "confirmed_active")
                        self.assertIsNotNone(protection.stop_loss)
                        proof = store.prove_box_owned_position(source.candidate_id)
                        self.assertEqual(proof.remaining_quantity, D("0.5") * index)
                        self.assertEqual([o.role for o in store.load_box_order_ownership(source.candidate_id)],
                                         ["ENTRY"])
                        with self.assertRaises(ValueError):
                            build_box_impulse_exit_spec(source, proof, order, created_at_ms=timestamp)
                        with self.assertRaises(ValueError):
                            build_simulation_box_impulse_exit_spec(
                                store, source, proof, order, account=TradingAccountId("paper"),
                                created_at_ms=timestamp)

                    if not scenario.startswith("TTL"):
                        self.assertGreaterEqual(expiry, now + 3)
                        timestamp = now + 3
                        robot.advance_historical_event_clock(timestamp)
                        stop = D(intent["stop_price"])
                        bid, ask = ((stop, stop + D("0.01")) if direction == "LONG"
                                    else (stop - D("0.01"), stop))
                        depth = D("0.5") if scenario == "STOP_RETRY" else D("10")
                        crossing = replace(original_book, available_at_ms=timestamp,
                                           engine_at_ms=timestamp, sequence=4, update_id=4,
                                           bids=((bid, depth),), asks=((ask, depth),))
                        self.assertIsNone(venue.on_historical_book(crossing))
                        obligation = robot.after_historical_book_with_protection(
                            crossing, source_generation=1, fills=(), events=())
                        self.assertIsNotNone(obligation)
                        self.assertEqual(obligation.winning_leg, "STOP")
                        self.assertIsNone(venue.pending)
                        cancelled = store.get_paper_limit(intent["order_id"], account)
                        self.assertEqual(cancelled.status, "cancelled")
                        self.assertEqual(cancelled.filled_quantity, D("1"))
                        self.assertEqual(cancelled.updated_at_ms, timestamp)
                        self.assertFalse(store.load_active_paper_limits_for_account(account))
                        if scenario == "STOP_RETRY":
                            self.assertEqual(obligation.status, "DISPATCHING")
                            self.assertEqual(len(session.account.fills), 2)
                            self.assertEqual(store.get_position_projection(key).quantity.value, D("1"))
                            robot._synchronize_exchange()
                            timestamp += 1
                            robot.advance_historical_event_clock(timestamp)
                            crossing = replace(crossing, available_at_ms=timestamp,
                                               engine_at_ms=timestamp, sequence=5, update_id=5,
                                               bids=((bid, D("10")),), asks=((ask, D("10")),))
                            self.assertIsNone(venue.on_historical_book(crossing))
                            obligation = robot.after_historical_book_with_protection(
                                crossing, source_generation=1, fills=(), events=())
                        self.assertEqual(obligation.status, "RESOLVED")
                        self.assertEqual(len(session.account.fills), 3)
                        self.assertEqual(session.account.fills[-1].quantity, D("1"))
                        self.assertEqual(session.account.fills[-1].price, stop)
                        self.assertEqual(store.get_position_projection(key).quantity.value, D("0"))
                        self.assertIsNone(venue.active_protection)
                        trade = store.get_robot_trade(obligation.trade_id)
                        self.assertEqual(trade.exit_reason, "STOP")
                        self.assertEqual(trade.exit_time_ms, timestamp)
                        self.assertEqual([e.kind for e in venue.events
                                          if e.order_id == intent["order_id"]].count("CANCELLED"), 1)
                        robot._synchronize_exchange()
                        self.assertFalse(store.load_unresolved_paper_protection_obligations(account))
                        continue

                    robot.advance_historical_event_clock(expiry)
                    robot._monitor.process_authoritative_fill(source.symbol.value)
                    self.assertEqual(store.get_paper_limit(intent["order_id"], account).status,
                                     "partially_filled")
                    robot.advance_historical_event_clock(expiry + 1)
                    robot._monitor.process_authoritative_fill(source.symbol.value)
                    self.assertEqual(store.get_paper_limit(intent["order_id"], account).status, "cancelled")
                    exits = [o for o in store.load_box_order_ownership(source.candidate_id) if o.role == "EXIT"]
                    self.assertEqual(len(exits), 1)
                    exit_order = store.get_paper_limit(exits[0].order_id.value, account)
                    self.assertEqual(exit_order.quantity, D("1"))
                    self.assertEqual(exit_order.price, D(intent["take_price"]))
                    self.assertEqual(store.get_position_projection(key).quantity.value, D("1"))
                    self.assertEqual(store.get_robot_runtime_state(account).recovery_status, "READY")
                    robot._monitor.process_authoritative_fill(source.symbol.value)
                    self.assertEqual(len(store.load_box_order_ownership(source.candidate_id)), 2)

                    robot._synchronize_exchange()
                    self.assertIsNone(venue.pending)
                    self.assertEqual(venue.active_protection.entry.quantity, D("1"))
                    self.assertEqual([e.kind for e in venue.events
                                      if e.order_id == intent["order_id"]].count("CANCELLED"), 1)
                    timestamp = expiry + 2
                    robot.advance_historical_event_clock(timestamp)
                    take = D(intent["take_price"])
                    bid, ask = ((take, take + D("0.01")) if direction == "LONG"
                                else (take - D("0.01"), take))
                    partial = scenario.startswith("TTL_PARTIAL")
                    depth = D("0.5") if partial else D("10")
                    crossing = replace(original_book, available_at_ms=timestamp,
                                       engine_at_ms=timestamp, sequence=4, update_id=4,
                                       bids=((bid, depth),), asks=((ask, depth),))
                    self.assertIsNone(venue.on_historical_book(crossing))
                    obligation = robot.after_historical_book_with_protection(
                        crossing, source_generation=1, fills=(), events=())
                    self.assertIsNone(obligation)
                    if partial:
                        current = store.get_paper_limit(exit_order.order_id.value, account)
                        self.assertEqual(current.status, "partially_filled")
                        self.assertEqual(current.filled_quantity, D("0.5"))
                        self.assertEqual(store.get_position_projection(key).quantity.value, D("0.5"))
                        self.assertEqual(venue.active_protection.entry.quantity, D("0.5"))
                        self.assertEqual(len(session.account.fills), 3)
                        robot.observe_historical_protection_book(crossing, source_generation=1)
                        self.assertEqual(len(session.account.fills), 3)
                        robot._synchronize_exchange()
                        timestamp += 1
                        robot.advance_historical_event_clock(timestamp)
                        if scenario == "TTL_PARTIAL_STOP":
                            stop_price = D(intent["stop_price"])
                            bid, ask = ((stop_price, stop_price + D("0.01")) if direction == "LONG"
                                        else (stop_price - D("0.01"), stop_price))
                        crossing = replace(crossing, available_at_ms=timestamp,
                                           engine_at_ms=timestamp, sequence=5, update_id=5,
                                           bids=((bid, D("10")),), asks=((ask, D("10")),))
                        self.assertIsNone(venue.on_historical_book(crossing))
                        obligation = robot.after_historical_book_with_protection(
                            crossing, source_generation=1, fills=(), events=())
                    finished = store.get_paper_limit(exit_order.order_id.value, account)
                    self.assertEqual(len(session.account.fills), 4 if partial else 3)
                    self.assertEqual(store.get_position_projection(key).quantity.value, D("0"))
                    self.assertIsNone(venue.active_protection)
                    trade = store.get_robot_trade(f"robot-trade-{record.candidate_id}")
                    if scenario == "TTL_PARTIAL_STOP":
                        self.assertEqual(obligation.status, "RESOLVED")
                        self.assertEqual(obligation.winning_leg, "STOP")
                        self.assertEqual(finished.status, "cancelled")
                        self.assertEqual(finished.filled_quantity, D("0.5"))
                        self.assertEqual(trade.exit_reason, "STOP")
                    else:
                        self.assertIsNone(obligation)
                        self.assertEqual(finished.status, "filled")
                        self.assertEqual(finished.filled_quantity, D("1"))
                        self.assertEqual(trade.exit_reason, "TAKE")
                        self.assertEqual(session.account.fills[-1].price, take)
                        self.assertIsNone(store.get_paper_protection_obligation_for_trade(trade.trade_id))
                        self.assertEqual(len(store.load_box_order_ownership(source.candidate_id)), 2)
                    self.assertEqual(trade.exit_time_ms, timestamp)
                    robot._synchronize_exchange()
                    self.assertFalse(store.load_active_paper_limits_for_account(account))
                    self.assertFalse(store.load_unresolved_paper_protection_obligations(account))

    def test_durable_impulse_intent_projects_one_protected_historical_limit(self):
        submitted = []
        expiries = []
        venue = SimpleNamespace(
            account_quote_protection_enabled=False,
            submit_protected_limit=lambda request, submitted_at_ms:
                submitted.append((request, submitted_at_ms)),
            set_historical_entry_expiry=lambda order_id, expires_at_ms:
                expiries.append((order_id, expires_at_ms)),
        )
        robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
        robot.session = SimpleNamespace(exchange=venue)
        robot.virtual_clock_ms = lambda: 60_001
        committed = SimpleNamespace(robot_state={"execution": {
            "box_impulse_intent": {
                "order_id": "boxentry_0123456789abcdef",
                "side": "Buy", "quantity": "2", "price": "100",
                "stop_price": "95", "take_price": "110",
                "decision_ms": 60_001, "expires_at_ms": 62_000,
            },
        }})

        robot._submit_simulation_impulse_intent(committed)

        self.assertEqual(len(submitted), 1)
        request, stamp = submitted[0]
        self.assertEqual(stamp, 60_001)
        self.assertEqual(request.entry.order_id, "boxentry_0123456789abcdef")
        self.assertEqual(request.entry.side, "BUY")
        self.assertEqual(request.entry.quantity, D("2"))
        self.assertEqual(request.entry.limit_price, D("100"))
        self.assertEqual(request.stop_price, D("95"))
        self.assertEqual(request.take_price, D("110"))
        self.assertEqual(expiries, [("boxentry_0123456789abcdef", 62_000)])

    def test_duplicate_exit_receipt_preserves_real_sqlite_projection(self):
        from dataclasses import replace
        from research.simulator_v2.virtual_account import VirtualFill
        from terminal.domain.models import Category, PositionKey, Symbol
        from terminal.persistence.sqlite_store import ImmutableExecutionConflict

        session = VirtualReplaySession(
            simulation_run_id="dedup-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as isolated:
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot.session = session
            robot.account_id = isolated.account_id
            robot._store = isolated._store
            robot._completed_market_ids = set()
            key = PositionKey(robot.account_id, Category.LINEAR, Symbol("BTCUSDT"), 0)
            entry = VirtualFill("dedup-run", "BTCUSDT", "entry", 60000,
                                "BUY", D("3"), D("100"), D("0.1"))
            exit_fill = VirtualFill("dedup-run", "BTCUSDT", "exit", 120000,
                                    "SELL", D("2"), D("110"), D("0.2"))
            robot._apply_fill(entry, "entry-order")
            robot._apply_fill(exit_fill, "exit-order")
            before = robot._store.get_position_projection(key)
            self.assertEqual(before.quantity.value, D("1"))
            self.assertEqual(before.realized_pnl, D("20"))
            self.assertEqual(before.accumulated_fee, D("0.3"))
            robot._apply_fill(exit_fill, "exit-order")
            self.assertEqual(robot._store.get_position_projection(key), before)
            with self.assertRaises(ImmutableExecutionConflict):
                robot._apply_fill(replace(exit_fill, price=D("111")), "exit-order")
            self.assertEqual(robot._store.get_position_projection(key), before)

    def test_foreign_order_batch_rejected_before_native_journal_write(self):
        from research.simulator_v2.virtual_account import VirtualFill
        from terminal.domain.models import Category, PositionKey, Symbol

        session = VirtualReplaySession(
            simulation_run_id="ownership-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as isolated:
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot._closed = False
            robot.account_id = isolated.account_id
            robot._store = isolated._store
            robot._source_candidate_id = "current"
            robot._completed_market_ids = set()
            robot.order_ownership = lambda **kwargs: {"owned": ("current", "ENTRY")}
            fills = tuple(VirtualFill(
                "ownership-run", "BTCUSDT", name, 60000,
                "BUY", D("1"), D("100"), D("0.1"),
            ) for name in ("owned-fill", "foreign-fill"))
            events = tuple(SimpleNamespace(order_id=name, kind="FILLED")
                           for name in ("owned", "foreign"))
            robot.session = SimpleNamespace(
                account=session.account,
                exchange=SimpleNamespace(last_minute_fills=fills,
                                         last_minute_order_events=events,
                                         execution_mode="OHLC"),
            )
            key = PositionKey(robot.account_id, Category.LINEAR, Symbol("BTCUSDT"), 0)
            with self.assertRaisesRegex(SimulationExecutionNotConnected, "ownership"):
                robot.after_committed_minute()
            self.assertIsNone(robot._store.get_position_projection(key))

    def test_simulation_impulse_risk_uses_canonical_account_risk(self):
        from retest_account_risk import DECISION_OK, account_risk_limit

        session = VirtualReplaySession(
            simulation_run_id="risk-run", symbol="BTCUSDT",
            initial_balance=D("1000"),
        )
        with IsolatedSimulationRobot(session, tick_size=D("0.01")) as isolated:
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot._closed = False
            robot.session = session
            robot.account_id = isolated.account_id
            from terminal.persistence.sqlite_store import SQLiteStore
            from tempfile import TemporaryDirectory
            from pathlib import Path

            temporary = TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            robot._store = SQLiteStore.open(
                Path(temporary.name) / "risk.sqlite3",
                allow_simulation_box_accounts=True)
            self.addCleanup(robot._store.close)
            robot._store.initialize_robot_runtime_state(
                robot.account_id, updated_at_ms=0)
            robot._causal_ingress = object()
            robot.virtual_clock_ms = lambda: 60_000
            # Simulate only the venue-execution shape the isolation guard reads.
            robot.session = SimpleNamespace(
                account=session.account,
                exchange=SimpleNamespace(
                    execution_mode="HISTORICAL_L2", pending=None,
                    active_protection=None, robot_limits=(), robot_markets=(),
                    robot_stop=None,
                ),
            )

            maximum, portfolio = robot._simulation_impulse_risk(
                robot._store, robot.account_id, now_ms=60_000, daily_marks=None)

            self.assertIsNotNone(maximum)
            self.assertGreater(maximum, 0)
            self.assertIsNone(portfolio)  # SIMULATION capital stage is refused upstream
            gate = robot._simulation_impulse_daily_gate(60_000)
            expected = account_risk_limit(daily_gate=gate, committed_worst_case_usdt=[])
            self.assertEqual(expected.decision, DECISION_OK)
            self.assertEqual(maximum, expected.limit_usdt)

            # Isolation violations stay fail-closed before any fact is read.
            self.assertEqual(robot._simulation_impulse_risk(
                object(), robot.account_id, now_ms=60_000, daily_marks=None), (None, None))
            self.assertEqual(robot._simulation_impulse_risk(
                robot._store, TradingAccountId("paper"), now_ms=60_000,
                daily_marks=None), (None, None))

    def test_simulation_impulse_daily_gate_uses_real_ledger_facts(self):
        from retest_account_risk import (
            DECISION_OK, DECISION_WAIT, daily_loss_headroom_usdt,
        )
        from terminal.application.paper_daily_equity import PaperDailyEquityFacts
        from terminal.application.robot_autopilot import (
            DAILY_LOSS_BLOCK_PCT, daily_loss_gate_facts,
        )

        def build(balance):
            robot = ConnectedSimulationRobot.__new__(ConnectedSimulationRobot)
            robot.account_id = TradingAccountId("simulation:gate")
            robot.session = SimpleNamespace(account=SimpleNamespace(snapshot=lambda *, as_of_ms: SimpleNamespace(
                initial_balance=D("1000"), balance=D(balance), equity=D(balance))))
            return robot._simulation_impulse_daily_gate(60_000)

        ok_gate = build("1000")
        decision, _, headroom = daily_loss_headroom_usdt(ok_gate)
        self.assertEqual(decision, DECISION_OK)
        self.assertEqual(headroom, D("1000") * (-DAILY_LOSS_BLOCK_PCT / D(100)))

        # Unproven ledger facts stay unavailable; the shared risk limit
        # refuses instead of fabricating headroom.
        wait_gate = build("0")
        decision, reason, _ = daily_loss_headroom_usdt(wait_gate)
        self.assertEqual((decision, reason),
                         (DECISION_WAIT, "daily_gate_data_unavailable"))
        facts = PaperDailyEquityFacts(
            "simulation:gate", "1970-01-01", 0, 60_000, None, None, None, None,
            False, "SIMULATION_ACCOUNT_UNAVAILABLE")
        self.assertEqual(daily_loss_headroom_usdt(
            daily_loss_gate_facts(facts, (), enabled=True))[:2],
            (DECISION_WAIT, "daily_gate_data_unavailable"))

    def test_simulation_risk_matches_canonical_owner_on_identical_facts(self):
        import tempfile
        from pathlib import Path

        from mirror_retest_sidecar import read_account_facts
        from retest_account_risk import DECISION_OK, account_risk_limit
        from terminal.application.ikigai_box_first_grid import (
            _box_impulse_account_limit_and_portfolio,
            simulation_box_impulse_account_limit_and_portfolio,
        )
        from terminal.application.paper_daily_equity import (
            PaperDailyEquityFacts, msk_day_start_ms,
        )
        from terminal.application.robot_autopilot import daily_loss_gate_facts
        from terminal.domain.models import Symbol
        from terminal.persistence.sqlite_store import SQLiteStore
        ACCOUNT = TradingAccountId("paper")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SQLiteStore.open(Path(tmp.name) / "paper.sqlite3")
        self.addCleanup(store.close)
        store.initialize_paper_account(ACCOUNT, D("5000"), updated_at_ms=1)
        state = store.initialize_robot_runtime_state(ACCOUNT, updated_at_ms=1000)
        store.update_robot_runtime_state(
            ACCOUNT, mode="ROBOT_RUNNING", recovery_status="READY",
            reason=None, expected_version=state.version, updated_at_ms=1001)
        ap = store.initialize_robot_autopilot_state(ACCOUNT, updated_at_ms=1000)
        store.update_robot_autopilot_state(
            ACCOUNT, mode="SHADOW", expected_version=ap.version, updated_at_ms=1001)
        sim_account = TradingAccountId("simulation:risk-equivalence")
        sim_store = SQLiteStore.open(
            Path(tmp.name) / "simulation.sqlite3",
            allow_simulation_box_accounts=True)
        self.addCleanup(sim_store.close)
        sim_store.initialize_robot_runtime_state(
            sim_account, updated_at_ms=0)

        store.create_robot_candidate(
            candidate_id="plain", trading_account_id=ACCOUNT,
            symbol=Symbol("MANUSDT"), status="APPROVED",
            signal_snapshot={"id": "plain"}, approved_at_ms=1, updated_at_ms=1)

        # Identical facts, including the gate mapping the PAPER owner itself
        # consumed: both owners refuse identically (None limit).
        with store.robot_admission_transaction():
            facts = read_account_facts(store, ACCOUNT, now_ms=2000)
            paper_limit, _ = _box_impulse_account_limit_and_portfolio(
                store, ACCOUNT, now_ms=2000, daily_marks=None)
            sim_limit, sim_portfolio = simulation_box_impulse_account_limit_and_portfolio(
                sim_store, sim_account, now_ms=2000, daily_gate=facts.daily_gate)
        self.assertIsNone(paper_limit)
        self.assertEqual(sim_limit, paper_limit)
        self.assertIsNone(sim_portfolio)

        # Compare both owner paths with the actual PAPER ledger gate.
        from unittest.mock import patch
        now_ms = 1791925200000
        with patch.dict("os.environ", {}, clear=True):
            with store.robot_admission_transaction():
                actual = read_account_facts(store, ACCOUNT, now_ms=now_ms)
                paper_limit, _ = _box_impulse_account_limit_and_portfolio(
                    store, ACCOUNT, now_ms=now_ms, daily_marks=None)
            with sim_store.robot_admission_transaction():
                sim_limit, _ = simulation_box_impulse_account_limit_and_portfolio(
                    sim_store, sim_account, now_ms=now_ms,
                    daily_gate=actual.daily_gate)
            self.assertTrue(actual.daily_gate["data_available"])
            self.assertEqual(actual.committed_worst_case_usdt, [])
            self.assertIsNotNone(paper_limit)
            self.assertGreater(paper_limit, 0)
            self.assertEqual(sim_limit, paper_limit)

        # Identical available gate: the SIMULATION composition returns
        # exactly the canonical account_risk_limit on the same obligations.
        business_date, day_start_ms = msk_day_start_ms(2000)
        gate = daily_loss_gate_facts(PaperDailyEquityFacts(
            ACCOUNT.value, business_date, day_start_ms, 2000,
            D("5000"), D("5000"), D("0"), D("0"), True, None), (), enabled=True)
        with sim_store.robot_admission_transaction():
            sim_limit, _ = simulation_box_impulse_account_limit_and_portfolio(
                sim_store, sim_account, now_ms=2000, daily_gate=gate)
        expected = account_risk_limit(
            daily_gate=gate, committed_worst_case_usdt=facts.committed_worst_case_usdt)
        self.assertEqual(expected.decision, DECISION_OK)
        self.assertEqual(sim_limit, expected.limit_usdt)
        self.assertGreater(sim_limit, 0)

        # A latched daily loss refuses identically through the same limit.
        latched = dict(gate, latched=True)
        with sim_store.robot_admission_transaction():
            refused, _ = simulation_box_impulse_account_limit_and_portfolio(
                sim_store, sim_account, now_ms=2000, daily_gate=latched)
        self.assertIsNone(refused)
        self.assertNotEqual(account_risk_limit(
            daily_gate=latched, committed_worst_case_usdt=[]).decision, DECISION_OK)

    def test_invalid_or_duplicate_robot_is_not_connected(self):
        with self.assertRaises(ValueError):
            IsolatedSimulationRobot(
                VirtualReplaySession(
                    simulation_run_id="invalid", symbol="BTCUSDT",
                    initial_balance=D("100"),
                ), tick_size=D("0"),
            )
        self.assertEqual(
            [name for name in (
                "create_limit", "amend_limit", "cancel_limit", "create_stop",
                "amend_stop", "create_take", "amend_take", "full_close",
            ) if callable(getattr(_BlockedExecutionPort, name, None))],
            ["create_limit", "amend_limit", "cancel_limit", "create_stop",
             "amend_stop", "create_take", "amend_take", "full_close"],
        )


if __name__ == "__main__":
    unittest.main()
