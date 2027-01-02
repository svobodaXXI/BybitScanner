"""A3 focused acceptance: disposable SQLite databases, no services/orders submitted."""
import hashlib
import json
from dataclasses import replace
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from terminal.application.robot_autopilot_shadow import observe_shadow_candidate, SOURCE_SCANNER
from terminal.application.robot_portfolio import (
    collect_portfolio_facts, entry_capital_available, TARGETING_CAPITAL_STAGE,
)
from terminal.domain.models import OrderId, OrderSide, Symbol
from terminal.persistence.sqlite_store import SQLiteStore, SchemaError
from terminal.persistence.schema import (
    SCHEMA_STATEMENTS, SCHEMA_V25_MIGRATION_STATEMENTS,
    SCHEMA_V26_MIGRATION_STATEMENTS, SCHEMA_V27_MIGRATION_STATEMENTS, SCHEMA_VERSION,
)
from tests.test_robot_autopilot_shadow import _Db, _wedge, _l_shape, ACCOUNT


class PortfolioTests(unittest.TestCase):
    def test_prepared_native_version_fence_across_threads(self):
        from terminal.application.robot_portfolio import PreparedNativePortfolio
        from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit_and_portfolio
        self.candidate("prepared", "BTCUSDT")
        def prepare():
            c = sqlite3.connect(self.store.path.resolve().as_uri() + "?mode=ro",
                                uri=True, isolation_level=None, check_same_thread=False)
            c.execute("PRAGMA query_only=ON")
            version = c.execute("PRAGMA data_version").fetchone()[0]
            return PreparedNativePortfolio(c, self.store.path, version, (), ())
        with ThreadPoolExecutor(max_workers=1) as pool:
            prepared = pool.submit(prepare).result()
        try:
            with prepared.bind(self.store):
                self.assertFalse(prepared.current(self.store, self.store._connection.total_changes))
                with self.store.robot_admission_transaction():
                    self.assertTrue(prepared.current(self.store, self.store._connection.total_changes))
            self.candidate("changed", "ETHUSDT")
            with prepared.bind(self.store), self.store.robot_admission_transaction(), patch.object(
                    self.store, "load_native_monitor_portfolio_candidates",
                    side_effect=AssertionError("heavy fallback")):
                self.assertEqual(_box_impulse_account_limit_and_portfolio(
                    self.store, ACCOUNT, now_ms=1797343200000,
                    daily_marks=lambda: ({}, 5000)), (None, {}))
            prepared.close()
            with prepared.bind(self.store), self.store.robot_admission_transaction():
                self.assertFalse(prepared.current(self.store, self.store._connection.total_changes))
        finally:
            prepared.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = _Db(self.root)
        self.store = self.db.store
        self.addCleanup(self.store.close)

    def facts(self):
        with self.store.autopilot_decision_transaction():
            return collect_portfolio_facts(self.store, ACCOUNT)

    def candidate(self, ref, symbol, execution=None):
        self.store.create_robot_candidate(candidate_id=ref, trading_account_id=ACCOUNT,
            symbol=Symbol(symbol), status="APPROVED", signal_snapshot={"id": ref},
            approved_at_ms=1, updated_at_ms=1)
        if execution is not None:
            self.store._connection.execute("UPDATE robot_candidates SET robot_state_json=?, state_revision=1 WHERE candidate_id=?",
                                           (json.dumps({"execution": execution}), ref))

    def limit(self, ref, symbol="MANUSDT", quantity="125"):
        self.store.create_paper_limit(client_action_id=ref, request_fingerprint=ref,
            order_id=OrderId(ref), order_link_id=ref, trading_account_id=ACCOUNT,
            symbol=Symbol(symbol), side=OrderSide.BUY, price=Decimal(1),
            quantity=Decimal(quantity), created_at_ms=1)

    def fill(self, ref, quantity, symbol="MANUSDT", stamp=1, side="Buy"):
        self.store._connection.execute("INSERT INTO executions VALUES ('paper','linear',?,?,?,?,?,?,?,?)",
            (f"exec-{ref}-{stamp}", ref, symbol, side, '1', str(quantity), '0', stamp))

    def position(self, quantity, symbol="MANUSDT", side="Long", sync="synced"):
        self.store._connection.execute("INSERT OR REPLACE INTO position_projections VALUES ('paper','linear',?,0,?,?,?,'0','0',?,?,1,10)",
            (symbol, side, str(quantity), '1', str(quantity), sync))

    def command(self, ref, symbol, *, state="submitting", updated_at_ms=5,
                kind="create_market", exchange_order_id=None):
        self.store._connection.execute(
            """INSERT INTO trading_commands (
                command_id, order_link_id, trading_account_id, category, symbol, position_idx,
                command_kind, side, requested_notional, normalized_price, normalized_quantity,
                origin, controller, current_state, version, exchange_order_id,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, 'paper', 'linear', ?, 0, ?, 'Buy', '250', NULL, '1',
                      'terminal_manual', 'manual', ?, 2, ?, ?, ?)""",
            (ref, "link-" + ref, symbol, kind, state, exchange_order_id,
             updated_at_ms - 1, updated_at_ms),
        )

    def observe(self, ref="next", symbol="NEWUSDT"):
        _wedge(self.db.candidates, ref, symbol=symbol)
        return self.db.observe(ref, health=lambda: True)

    def test_portfolio_link_index_preserves_legacy_reader_and_malformed_boundary(self):
        self.candidate("plain", "MANUSDT")
        self.candidate("corrupt", "MANUSDT")
        conn = self.store._connection
        conn.execute("DROP INDEX robot_candidates_portfolio_linked")
        # Simulate an existing, unreachable historical Box plan with invalid JSON.
        # It never belonged to the portfolio read set.
        conn.execute(
            """INSERT INTO robot_candidates (
                candidate_id, trading_account_id, symbol, status,
                signal_snapshot_json, snapshot_sha256, robot_state_json,
                state_revision, approved_at_ms, updated_at_ms
            ) VALUES ('unused-plan', ?, 'MANUSDT', 'BOX_PLAN_ONLY',
                      'bad json', ?, NULL, 0, NULL, 1)""",
            (ACCOUNT.value, "f" * 64),
        )
        def read():
            return self.store.load_robot_candidates_for_portfolio(
                ACCOUNT, plan_only_status="BOX_PLAN_ONLY")

        expected = read()  # existing read-only stores need no new index
        self.assertEqual({view.candidate_id for view in expected}, {"plain", "corrupt"})
        SQLiteStore._ensure_robot_candidate_read_indexes(conn)
        traced = []
        conn.set_trace_callback(traced.append)
        try:
            with patch.object(json, "loads", wraps=json.loads) as loads:
                self.assertEqual(read(), expected)
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(loads.call_count, 1)
        self.assertTrue(any(
            "INDEXED BY robot_candidates_portfolio_linked" in statement
            for statement in traced
        ))
        # Corrupt non-plan data must still fail closed, not disappear from
        # the indexed lineage lookup or prevent the index from being created.
        conn.execute("DROP INDEX robot_candidates_portfolio_linked")
        conn.execute("UPDATE robot_candidates SET signal_snapshot_json='bad json' "
                     "WHERE candidate_id='corrupt'")
        with self.assertRaises(sqlite3.OperationalError):
            read()
        SQLiteStore._ensure_robot_candidate_read_indexes(conn)
        with self.assertRaises(sqlite3.OperationalError):
            read()

    def test_box_source_read_reuses_lineage_index_without_changing_proof(self):
        conn = self.store._connection
        for ref, symbol, stamp, source in (
            ("linked-late", "MANUSDT", 3, "box-source"),
            ("linked-other-symbol", "OTHERUSDT", 2, "box-source"),
            ("other-source", "MANUSDT", 1, "other"),
        ):
            self.store.create_robot_candidate(
                candidate_id=ref, trading_account_id=ACCOUNT,
                symbol=Symbol(symbol), status="APPROVED",
                signal_snapshot={"id": ref, "source_box_candidate_id": source},
                approved_at_ms=stamp, updated_at_ms=stamp)
        self.candidate("plain", "MANUSDT")
        conn.execute("UPDATE robot_candidates SET status='INVALIDATED' "
                     "WHERE candidate_id='linked-other-symbol'")
        conn.execute(
            """INSERT INTO robot_candidates (
                candidate_id, trading_account_id, symbol, status,
                signal_snapshot_json, snapshot_sha256, robot_state_json,
                state_revision, approved_at_ms, updated_at_ms
            ) VALUES ('unused-plan', ?, 'MANUSDT', 'BOX_PLAN_ONLY',
                      'bad json', ?, NULL, 0, NULL, 1)""",
            (ACCOUNT.value, "f" * 64),
        )

        def read():
            return self.store.load_robot_candidates_for_box_source(ACCOUNT, "box-source")

        conn.execute("DROP INDEX robot_candidates_portfolio_linked")
        expected = read()
        self.assertEqual([r.candidate_id for r in expected],
                         ["linked-other-symbol", "linked-late"])
        SQLiteStore._ensure_robot_candidate_read_indexes(conn)
        traced = []
        conn.set_trace_callback(traced.append)
        try:
            self.assertEqual(read(), expected)
        finally:
            conn.set_trace_callback(None)
        self.assertTrue(any("INDEXED BY robot_candidates_portfolio_linked" in statement
                            for statement in traced))
        conn.execute("UPDATE robot_candidates SET signal_snapshot_json='bad json' "
                     "WHERE candidate_id='plain'")
        with self.assertRaises(sqlite3.OperationalError):
            read()
        conn.execute("DROP INDEX robot_candidates_portfolio_linked")
        with self.assertRaises(sqlite3.OperationalError):
            read()

    def test_portfolio_reachable_json_null_is_not_an_omitted_snapshot(self):
        self.candidate("plain", "MANUSDT")
        conn = self.store._connection
        def read():
            return self.store.load_robot_candidates_for_portfolio(
                ACCOUNT, plan_only_status="BOX_PLAN_ONLY")
        self.assertEqual(read()[0].signal_snapshot, {})
        # A corrupt plan is irrelevant until another candidate names it.
        conn.execute(
            """INSERT INTO robot_candidates (
                candidate_id, trading_account_id, symbol, status,
                signal_snapshot_json, snapshot_sha256, robot_state_json,
                state_revision, approved_at_ms, updated_at_ms
            ) VALUES ('null-plan', ?, 'MANUSDT', 'BOX_PLAN_ONLY',
                      'null', ?, NULL, 0, NULL, 1)""",
            (ACCOUNT.value, "f" * 64),
        )
        self.assertEqual(read()[0].signal_snapshot, {})
        self.store.create_robot_candidate(
            candidate_id="child", trading_account_id=ACCOUNT,
            symbol=Symbol("MANUSDT"), status="APPROVED",
            signal_snapshot={"source_box_candidate_id": "null-plan"},
            approved_at_ms=1, updated_at_ms=1)
        with self.assertRaisesRegex(SchemaError, "must contain objects"):
            read()
        conn.execute("DROP INDEX robot_candidates_portfolio_linked")
        with self.assertRaisesRegex(SchemaError, "must contain objects"):
            read()

    def test_owner_risk_batches_active_limits_without_per_symbol_reads(self):
        from mirror_retest_sidecar import read_account_facts

        self.candidate("risk-candidate", "MANUSDT")
        self.candidate("other-risk-candidate", "OTHERUSDT")
        for has_order in (False, True):
            with self.subTest(has_order=has_order):
                if has_order:
                    # A non-native working order remains an unknown commitment.
                    self.limit("risk-order", symbol="MANUSDT")
                with self.store.read_snapshot():
                    expected = read_account_facts(self.store, ACCOUNT, now_ms=2000)
                with self.store.robot_admission_transaction():
                    with patch.object(self.store, "load_active_paper_limits",
                                      side_effect=AssertionError("per-symbol LIMIT read")), patch.object(
                            self.store, "load_active_paper_limits_for_account",
                            wraps=self.store.load_active_paper_limits_for_account) as read:
                        actual = read_account_facts(self.store, ACCOUNT, now_ms=2000)
                        read.assert_called_once_with(ACCOUNT)
                    self.assertEqual(actual, expected)
                    self.assertEqual(actual.committed_worst_case_usdt, [None] if has_order else [])

    def test_box_owner_reuses_one_transaction_portfolio_snapshot_for_risk(self):
        from mirror_retest_sidecar import read_account_facts
        from terminal.application.ikigai_box_first_grid import (
            _box_impulse_account_limit_and_portfolio,
        )

        self.candidate("same-snapshot", "SNAPUSDT")
        with self.store.read_snapshot():
            expected = read_account_facts(self.store, ACCOUNT, now_ms=2000)

        methods = (
            "get_paper_account", "load_paper_portfolio_rows",
            "load_open_robot_trades", "load_robot_candidates_by_status",
            "load_active_paper_limits_for_account",
        )
        wrapped = {name: patch.object(
            self.store, name, wraps=getattr(self.store, name)) for name in methods}
        mocks = []
        with wrapped[methods[0]] as first, wrapped[methods[1]] as second, \
                wrapped[methods[2]] as third, wrapped[methods[3]] as fourth, \
                wrapped[methods[4]] as fifth, self.store.robot_admission_transaction():
            mocks = [first, second, third, fourth, fifth]
            limit, portfolio = _box_impulse_account_limit_and_portfolio(
                self.store, ACCOUNT, now_ms=2000, daily_marks=lambda: ({}, 5000))

        self.assertIsNone(limit)  # unavailable daily epoch remains fail-closed
        self.assertTrue(portfolio["available"], portfolio.get("data_error"))
        self.assertEqual([mock.call_count for mock in mocks], [1, 1, 1, 1, 1])
        with self.store.robot_admission_transaction():
            approved = self.store.load_robot_candidates_by_status(ACCOUNT, ("APPROVED",))
            snapshots = []
            collect_portfolio_facts(
                self.store, ACCOUNT, auto_decisions=(), robot_candidates=approved,
                _verified_robot_candidates=approved, _read_snapshot_out=snapshots)
            actual = read_account_facts(
                self.store, ACCOUNT, now_ms=2000,
                _portfolio_snapshot=snapshots[0], _risk_candidates=approved,
                _active_limits=())
        self.assertEqual(actual, expected)

    def test_open_exposure_guard_serializes_limits_and_preserves_closes(self):
        from terminal.application.execution_engine import ExecutionEngine
        from terminal.domain.models import Quantity, Price, ExecutionId
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.paper.executor import PaperLimitExecutor, PaperMarketExecutor, PaperOpenExposureBlocked
        from terminal.persistence.sqlite_store import ExecutionApplyResult

        class BookProvider:
            def get_book(self, symbol):
                level = PriceLevel(Price(Decimal(1)), Quantity(Decimal(10000)))
                return NormalizedOrderBook(symbol, (level,), (level,), BookHealth.READY, 20, 1)

        provider = BookProvider()
        engine = ExecutionEngine(self.store)
        market = PaperMarketExecutor(provider, engine, 1000, clock_ms=lambda: 20)
        limits = PaperLimitExecutor(engine, clock_ms=lambda: 20)

        def trade(ref, symbol, side, qty):
            return market.execute(trading_account_id=ACCOUNT, symbol=Symbol(symbol), side=side,
                quantity=Quantity(Decimal(qty)), order_link_id=ref,
                order_id=OrderId(ref), exec_id=ExecutionId(ref))
        def match(ref, symbol, event):
            order = self.store.get_paper_limit(ref, ACCOUNT)
            return limits.execute(order=order, book=provider.get_book(Symbol(symbol)),
                                  match_event_id=event)
        def exposure():
            return sum(p.engaged_notional.value for p in self.store.load_open_position_projections(ACCOUNT))

        self.assertIs(trade("first", "AAAUSDT", OrderSide.BUY, "4500").apply_result,
                      ExecutionApplyResult.APPLIED)
        self.limit("l1", "BBBUSDT", "250")
        self.limit("l2", "CCCUSDT", "250")
        self.assertEqual(exposure(), Decimal(4500))
        self.assertIs(match("l1", "BBBUSDT", "one").apply_result, ExecutionApplyResult.APPLIED)
        self.assertEqual(exposure(), Decimal(4750))
        self.assertIs(match("l2", "CCCUSDT", "two").apply_result,
                      ExecutionApplyResult.PAPER_EXPOSURE_CAP)
        self.assertEqual(self.store.get_paper_limit("l2", ACCOUNT).filled_quantity, 0)
        self.assertEqual(exposure(), Decimal(4750))
        with self.assertRaises(PaperOpenExposureBlocked):
            trade("blocked", "DDDUSDT", OrderSide.SELL, "1")
        self.assertEqual(exposure(), Decimal(4750))
        self.assertIs(trade("close", "BBBUSDT", OrderSide.SELL, "250").apply_result,
                      ExecutionApplyResult.APPLIED)
        self.assertEqual(exposure(), Decimal(4500))
        self.assertIs(match("l2", "CCCUSDT", "three").apply_result, ExecutionApplyResult.APPLIED)
        self.assertEqual(exposure(), Decimal(4750))

    def test_partial_parallel_fills_and_restart_share_exact_open_exposure(self):
        from terminal.application.execution_engine import ExecutionEngine
        from terminal.domain.models import Quantity, Price, ExecutionId
        from terminal.market_data.models import BookHealth, NormalizedOrderBook, PriceLevel
        from terminal.paper.executor import PaperLimitExecutor, PaperMarketExecutor
        from terminal.persistence.sqlite_store import ExecutionApplyResult

        class BookProvider:
            def get_book(self, symbol):
                level = PriceLevel(Price(Decimal(1)), Quantity(Decimal(10000)))
                return NormalizedOrderBook(symbol, (level,), (level,), BookHealth.READY, 20, 1)

        provider = BookProvider()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.sqlite3"
            with SQLiteStore.open(path) as store:
                market = PaperMarketExecutor(provider, ExecutionEngine(store), 1000, clock_ms=lambda: 20)
                self.assertIs(market.execute(trading_account_id=ACCOUNT, symbol=Symbol("BASEUSDT"),
                    side=OrderSide.BUY, quantity=Quantity(Decimal(4500)), order_link_id="base",
                    order_id=OrderId("base"), exec_id=ExecutionId("base")).apply_result,
                    ExecutionApplyResult.APPLIED)
                for i in range(2):
                    ref = f"pending-{i}"
                    store.create_paper_limit(client_action_id=ref, request_fingerprint=ref,
                        order_id=OrderId(ref), order_link_id=ref, trading_account_id=ACCOUNT,
                        symbol=Symbol(f"PART{i}USDT"), side=OrderSide.BUY, price=Decimal(1),
                        quantity=Decimal(500), created_at_ms=21)
            barrier = threading.Barrier(2)
            def match(index):
                with SQLiteStore.open(path) as store:
                    order = store.get_paper_limit(f"pending-{index}", ACCOUNT)
                    level = PriceLevel(Price(Decimal(1)), Quantity(Decimal(250)))
                    book = NormalizedOrderBook(order.symbol, (level,), (level,), BookHealth.READY, 22, 1)
                    executor = PaperLimitExecutor(ExecutionEngine(store), clock_ms=lambda: 22)
                    barrier.wait(timeout=10)
                    return executor.execute(order=order, book=book, match_event_id="parallel").apply_result
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(match, (0, 1)))
            self.assertCountEqual(results, [ExecutionApplyResult.APPLIED, ExecutionApplyResult.PAPER_EXPOSURE_CAP])
            with SQLiteStore.open(path) as store:
                positions = store.load_open_position_projections(ACCOUNT)
                self.assertEqual(sum(p.engaged_notional.value for p in positions), Decimal(4750))
                orders = [store.get_paper_limit(f"pending-{i}", ACCOUNT) for i in range(2)]
                self.assertCountEqual([o.filled_quantity for o in orders], [Decimal(250), Decimal(0)])
                winner = next(o for o in orders if o.filled_quantity)
                executor = PaperLimitExecutor(ExecutionEngine(store), clock_ms=lambda: 23)
                denied = executor.execute(order=winner, book=provider.get_book(winner.symbol),
                                          match_event_id="after-restart")
                self.assertIs(denied.apply_result, ExecutionApplyResult.PAPER_EXPOSURE_CAP)
                self.assertEqual(store.get_paper_limit(winner.order_id.value, ACCOUNT).filled_quantity, Decimal(250))
                self.assertEqual(sum(p.engaged_notional.value for p in store.load_open_position_projections(ACCOUNT)), Decimal(4750))

    def test_market_cap_rejection_is_durable_without_fill(self):
        from terminal.api.models import ClientActionId, MarketCommandRequest, VolumeRequest, VolumeUnit, CommandResultStatus
        from terminal.domain.models import Quantity, OrderId, ExecutionId
        from terminal.domain.states import CommandState
        from tests.test_terminal_paper_runtime import _runtime

        with tempfile.TemporaryDirectory() as directory:
            runtime = _runtime(Path(directory) / "paper.sqlite3")
            try:
                # The actual PAPER executor, not a forged projection.
                market = runtime._market_executor
                market.execute(trading_account_id=ACCOUNT, symbol=Symbol("ETHUSDT"),
                    side=OrderSide.BUY, quantity=Quantity(Decimal("0.073")),
                    order_link_id="cap-seed", order_id=OrderId("cap-seed"),
                    exec_id=ExecutionId("cap-seed"))
                before = runtime.store.load_executions()
                result = runtime.api.market(MarketCommandRequest(
                    ClientActionId("cap-blocked"), "BTCUSDT", OrderSide.BUY,
                    VolumeRequest(VolumeUnit.USDT, Decimal("321")),
                    Decimal("64250"), "Percent", Decimal("0.5")))
                self.assertIsNot(result.status, CommandResultStatus.COMPLETED)
                self.assertIsNotNone(result.command_id)
                from terminal.domain.models import CommandId
                command = runtime.store.get_command(CommandId(result.command_id))
                self.assertIs(command.current_state, CommandState.REJECTED)
                self.assertIsNone(command.exchange_order_id)
                self.assertEqual(runtime.store.load_executions(), before)
                self.assertEqual(runtime.store.load_unfinished_commands(), ())
            finally:
                runtime.close()

    def test_boundary_zero_18_19_20_and_audited_allow(self):
        for count in (0, 18, 19, 20):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                db = _Db(Path(directory))
                try:
                    for i in range(count):
                        db.store.create_robot_candidate(candidate_id=f"r-{i}", trading_account_id=ACCOUNT,
                            symbol=Symbol(f"S{i}USDT"), status="APPROVED", signal_snapshot={"i": i},
                            approved_at_ms=1, updated_at_ms=1)
                    _wedge(db.candidates, "new", symbol="NEWUSDT")
                    observed = db.observe("new", health=lambda: True)
                    self.assertEqual(observed.result.outcome, "ALLOW" if count < 19 else "WAIT")
                    self.assertEqual(observed.result.reason_code, "ELIGIBLE" if count < 19 else "PORTFOLIO_AGGREGATE_CAP")
                    facts = json.loads(observed.decision.facts_json)["portfolio_facts"]
                    self.assertEqual((facts["occupied_ro"], facts["occupied_usdt"]), (count, count * 250))
                    self.assertEqual(set(facts["deferred_controls"].values()), {"NOT_EVALUATED"})
                    if count == 18:
                        self.assertEqual(collect_portfolio_facts(db.store, ACCOUNT)["occupied_ro"], 19)
                        print("A3 proof: 18 RO + SHADOW ALLOW = 19 RO / 4750 USDT; reason=ELIGIBLE")
                finally:
                    db.store.close()

    def test_explicit_targeting_capital_and_atomic_headroom(self):
        def target(ref, symbol, *, marker=True):
            record, _ = self.store.create_robot_candidate(
                candidate_id=ref, trading_account_id=ACCOUNT, symbol=Symbol(symbol),
                status="APPROVED", signal_snapshot={"pattern": "Triangle Compression", "symbol": symbol},
                approved_at_ms=10, updated_at_ms=10)
            state = {"pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT"}
            if marker:
                state["entry_capital_stage"] = {
                    "stage": TARGETING_CAPITAL_STAGE, "snapshot_sha256": record.snapshot_sha256}
            return self.store.save_robot_candidate_state(
                ref, status="APPROVED", robot_state=state,
                expected_revision=record.state_revision, updated_at_ms=10)

        first = target("target-first", "FIRSTUSDT")
        second = target("target-second", "SECONDUSDT")
        target("legacy", "LEGACYUSDT", marker=False)
        for i in range(17):
            self.candidate(f"old-{i}", f"OLD{i}USDT")
        facts = self.facts()
        self.assertEqual(facts["occupied_ro"], 18)
        self.assertEqual({r["candidate_id"] for r in facts["targeting_ideas"]},
                         {first.candidate_id, second.candidate_id})
        self.assertIn("FIRSTUSDT", facts["owned_symbols"])
        def allows(record):
            return entry_capital_available(self.store, ACCOUNT,
                candidate_id=record.candidate_id, expected_revision=record.state_revision)
        self.assertFalse(allows(first))  # never outside owner transaction
        def commit_first():
            self.assertTrue(allows(first))
            order, created = self.store.create_paper_limit(
                client_action_id="owned", request_fingerprint="owned",
                order_id=OrderId("owned"), order_link_id="owned",
                trading_account_id=ACCOUNT, symbol=first.symbol,
                side=OrderSide.BUY, price=Decimal(1), quantity=Decimal(1),
                created_at_ms=11, robot_entry=True, admission_transaction=True)
            self.assertTrue(created)

            self.store.save_robot_candidate_state(
                first.candidate_id, status="APPROVED",
                robot_state={**first.robot_state,
                             "execution": {"limit_order_id": order.order_id.value}},
                expected_revision=first.state_revision, updated_at_ms=11)
            self.assertTrue(allows(second))  # pending ownership elsewhere does not consume exposure

        with self.assertRaisesRegex(RuntimeError, "abort entry"):
            with self.store.robot_admission_transaction():
                commit_first()
                raise RuntimeError("abort entry")
        self.assertEqual(self.store.get_robot_candidate(first.candidate_id), first)
        self.assertEqual(self.store.load_active_paper_limits(ACCOUNT, first.symbol), ())
        self.assertEqual(self.facts()["occupied_ro"], 18)
        with self.store.robot_admission_transaction():
            commit_first()
        self.assertEqual(self.facts()["occupied_ro"], 19)
        with self.store.robot_admission_transaction():
            self.assertTrue(allows(second))
        # A foreign working order is not erased by a targeting marker.
        self.limit("foreign", "SECONDUSDT")
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertNotIn(second.candidate_id,
                         {r["candidate_id"] for r in facts.get("targeting_ideas", ())})
        self.assertEqual(facts["occupied_ro"], 21)
        with self.store.robot_admission_transaction():
            self.assertFalse(allows(second))

    def test_201_targeting_candidates_batch_pristine_proof_is_exact_and_bounded(self):
        approved = []
        for index in range(201):
            symbol = f"BATCH{index}USDT"
            record, _ = self.store.create_robot_candidate(
                candidate_id=f"batch-{index}", trading_account_id=ACCOUNT,
                symbol=Symbol(symbol), status="APPROVED",
                signal_snapshot={"pattern": "Triangle Compression", "symbol": symbol},
                approved_at_ms=index + 1, updated_at_ms=index + 1,
            )
            approved.append(self.store.save_robot_candidate_state(
                record.candidate_id, status="APPROVED",
                expected_revision=record.state_revision, updated_at_ms=index + 1,
                robot_state={
                    "pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT",
                    "entry_capital_stage": {
                        "stage": TARGETING_CAPITAL_STAGE,
                        "snapshot_sha256": record.snapshot_sha256,
                    },
                },
            ))
        approved = tuple(approved)
        candidates = self.store.load_native_monitor_portfolio_candidates(
            ACCOUNT, approved_candidates=approved, plan_only_status="BOX_PLAN_ONLY")

        def collect(*, batch):
            statements = []
            self.store._connection.set_trace_callback(statements.append)
            started = time.perf_counter()
            try:
                context = (patch.object(self.store, "load_pristine_targeting_proofs",
                                        return_value=()) if not batch else
                           patch.object(self.store, "prove_approved_candidate_never_traded",
                                        side_effect=AssertionError(
                                            "batch-proven candidate was probed again")))
                with context:
                    facts = collect_portfolio_facts(
                        self.store, ACCOUNT, auto_decisions=(),
                        robot_candidates=candidates,
                        _verified_robot_candidates=approved)
            finally:
                self.store._connection.set_trace_callback(None)
            return facts, len(statements), (time.perf_counter() - started) * 1000

        collect(batch=True)  # warm SQLite pages, Python imports and both code paths
        legacy_runs = [collect(batch=False) for _ in range(3)]
        batched_runs = [collect(batch=True) for _ in range(3)]
        legacy, legacy_statements, _ = legacy_runs[-1]
        batched, batched_statements, _ = batched_runs[-1]
        legacy_ms = sorted(run[2] for run in legacy_runs)[1]
        batched_ms = sorted(run[2] for run in batched_runs)[1]
        self.assertEqual(batched, legacy)
        self.assertTrue(batched["available"], batched.get("data_error"))
        self.assertEqual(len(batched["targeting_ideas"]), 201)
        self.assertEqual(batched["occupied_ro"], 0)
        self.assertLess(batched_statements * 4, legacy_statements)
        print("P0 Box batch proof: 201 APPROVED; SQL statements "
              f"{legacy_statements} -> {batched_statements}; warm median "
              f"{legacy_ms:.2f} ms -> {batched_ms:.2f} ms")


    def test_native_monitor_selection_reuses_proven_capital_and_exact_near_entry(self):
        from terminal.application.robot_portfolio import select_native_monitor_candidates

        def target(ref, symbol, stamp):
            record, _ = self.store.create_robot_candidate(
                candidate_id=ref, trading_account_id=ACCOUNT, symbol=Symbol(symbol),
                status="APPROVED", signal_snapshot={"pattern": "Triangle Compression",
                "symbol": symbol}, approved_at_ms=stamp, updated_at_ms=stamp)
            return self.store.save_robot_candidate_state(
                ref, status="APPROVED", expected_revision=record.state_revision,
                updated_at_ms=stamp, robot_state={
                    "pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT",
                    "entry_capital_stage": {"stage": TARGETING_CAPITAL_STAGE,
                                            "snapshot_sha256": record.snapshot_sha256},
                })

        first = target("first", "FIRSTUSDT", 10)
        near = target("near", "NEARUSDT", 20)
        blocked = target("blocked", "BLOCKEDUSDT", 30)
        self.limit("foreign", "BLOCKEDUSDT")
        records = (blocked, near, first)
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertEqual(select_native_monitor_candidates(records, facts), ("first", "near"))
        evidence = (near.candidate_id, near.state_revision, near.snapshot_sha256)
        self.assertEqual(select_native_monitor_candidates(
            records, facts, near_entry=(evidence,)), ("near", "first"))
        self.assertEqual(select_native_monitor_candidates(
            records, facts, near_entry=(("near", near.state_revision + 1,
                                         near.snapshot_sha256),)), ("first", "near"))
        self.assertEqual(select_native_monitor_candidates(
            (replace(first, state_revision=first.state_revision + 1), near), facts), ("near",))
        self.assertEqual(select_native_monitor_candidates(records, {"available": False}), ())
        # Match the existing exact-cap staging policy; no new entry permission.
        self.assertEqual(select_native_monitor_candidates(
            records, {**facts, "open_exposure_usdt": "4750"}), ("first", "near"))
        self.assertEqual(select_native_monitor_candidates(
            records, {**facts, "open_exposure_usdt": "4750.01"}), ())
        self.assertEqual(self.store.get_robot_candidate(first.candidate_id), first)
        self.assertEqual(self.store.get_robot_candidate(near.candidate_id), near)

    def test_native_monitor_snapshot_rechecks_observer_records_without_writes(self):
        from terminal.application.robot_portfolio import read_native_monitor_selection

        first, _ = self.store.create_robot_candidate(
            candidate_id="first", trading_account_id=ACCOUNT, symbol=Symbol("FIRSTUSDT"),
            status="APPROVED", signal_snapshot={"pattern": "Triangle Compression", "symbol": "FIRSTUSDT"},
            approved_at_ms=10, updated_at_ms=10)
        second, _ = self.store.create_robot_candidate(
            candidate_id="second", trading_account_id=ACCOUNT, symbol=Symbol("SECONDUSDT"),
            status="APPROVED", signal_snapshot={"pattern": "Triangle Compression", "symbol": "SECONDUSDT"},
            approved_at_ms=20, updated_at_ms=20)
        records = (second, first)
        before = self.db.footprint()
        self.assertEqual(read_native_monitor_selection(self.store.path, records),
                         ("first", "second"))
        self.assertEqual(self.db.footprint(), before)
        self.assertEqual(self.store.get_robot_candidate(first.candidate_id), first)
        self.assertEqual(read_native_monitor_selection(
            self.root / "missing.sqlite3", records), ())
        self.assertFalse((self.root / "missing.sqlite3").exists())

        changed = self.store.save_robot_candidate_state(
            second.candidate_id, status="APPROVED", robot_state={"phase": "WAITING_BREAKOUT"},
            expected_revision=second.state_revision, updated_at_ms=21)
        self.assertEqual(read_native_monitor_selection(self.store.path, records), ("first",))
        self.assertEqual(read_native_monitor_selection(
            self.store.path, (changed, first),
            near_entry=((changed.candidate_id, changed.state_revision,
                         changed.snapshot_sha256),)), ("second", "first"))
        state = self.store.get_robot_runtime_state(ACCOUNT)
        self.store.update_robot_runtime_state(
            ACCOUNT, mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED", reason=None,
            expected_version=state.version, updated_at_ms=1002)
        self.assertEqual(read_native_monitor_selection(self.store.path, (first, changed)), ())

    def test_native_monitor_incomplete_mirror_lineage_retains_legacy_projection(self):
        from terminal.application.robot_portfolio import (
            read_native_monitor_selection, select_native_monitor_candidates,
        )

        symbol = Symbol("LABUSDT")
        parent, _ = self.store.create_robot_candidate(
            candidate_id="parent", trading_account_id=ACCOUNT, symbol=symbol,
            status="APPROVED", signal_snapshot={"pattern": "Falling Wedge"},
            approved_at_ms=10, updated_at_ms=10)
        parent = self.store.save_robot_candidate_state(
            "parent", status="APPROVED", expected_revision=parent.state_revision,
            updated_at_ms=10, robot_state={"direction": "LONG"})
        child, _ = self.store.create_robot_candidate(
            candidate_id="child", trading_account_id=ACCOUNT, symbol=symbol,
            status="APPROVED", signal_snapshot={"pattern": "IKIGAI_BOX"},
            approved_at_ms=20, updated_at_ms=20)
        child = self.store.save_robot_candidate_state(
            "child", status="APPROVED", expected_revision=child.state_revision,
            updated_at_ms=20, robot_state={
                "mirror_parent_candidate_id": parent.candidate_id,
                "mirror_parent_snapshot_sha256": parent.snapshot_sha256,
                "mirror_parent_direction": "LONG",
            })
        records = (parent, child)
        with self.store.read_snapshot():
            full = collect_portfolio_facts(
                self.store, ACCOUNT, auto_decisions=(),
                robot_candidates=self.store.load_robot_candidates_for_portfolio(
                    ACCOUNT, plan_only_status="BOX_PLAN_ONLY"))
        self.assertTrue(full["available"], full.get("data_error"))
        self.assertEqual(full["occupied_ro"], 2)
        expected = select_native_monitor_candidates(records, full)
        self.assertEqual(expected, ("parent", "child"))
        self.assertEqual(read_native_monitor_selection(self.store.path, records), expected)

        from terminal.application.ikigai_box_first_grid import _box_impulse_account_limit_and_portfolio

        published = []
        self.assertEqual(read_native_monitor_selection(
            self.store.path, records, on_prepared=published.append), expected)
        prepared = published[-1]
        self.assertIsNotNone(prepared)
        try:
            self.assertEqual(prepared.approved, records)
            with self.store.robot_admission_transaction():
                canonical = self.store.load_native_monitor_portfolio_candidates(
                    ACCOUNT, approved_candidates=records, plan_only_status="BOX_PLAN_ONLY")
                before = _box_impulse_account_limit_and_portfolio(
                    self.store, ACCOUNT, now_ms=5000, daily_marks=lambda: ({}, 5000))
            self.assertEqual(prepared.candidates, canonical)
            self.assertTrue(before[1]["available"], before[1].get("data_error"))
            with prepared.bind(self.store), self.store.robot_admission_transaction():
                with patch.object(self.store, "load_native_monitor_portfolio_candidates",
                                  side_effect=AssertionError("heavy owner fallback")):
                    after = _box_impulse_account_limit_and_portfolio(
                        self.store, ACCOUNT, now_ms=5000, daily_marks=lambda: ({}, 5000))
            self.assertEqual(after, before)
        finally:
            prepared.close()

    def test_native_monitor_retains_invalid_status_named_source_for_integrity_check(self):
        self.candidate("named-source", "LABUSDT")
        source = self.store.get_robot_candidate("named-source")
        self.store.save_robot_candidate_state(
            source.candidate_id, status="INVALIDATED", robot_state={},
            expected_revision=source.state_revision, updated_at_ms=2)
        child, _ = self.store.create_robot_candidate(
            candidate_id="child", trading_account_id=ACCOUNT, symbol=Symbol("LABUSDT"),
            status="APPROVED",
            signal_snapshot={"source_box_candidate_id": "named-source"},
            approved_at_ms=3, updated_at_ms=3)
        # An invalid-status source is still subject to the old reader's hash
        # validation even if it cannot be a legitimate Box plan.
        self.store._connection.execute(
            "UPDATE robot_candidates SET robot_state_json=NULL, state_revision=0, "
            "snapshot_sha256=? WHERE candidate_id='named-source'", ("f" * 64,))
        with self.store.read_snapshot():
            with self.assertRaises(SchemaError):
                self.store.load_robot_candidates_for_portfolio(
                    ACCOUNT, plan_only_status="BOX_PLAN_ONLY")
            with self.assertRaises(SchemaError):
                self.store.load_native_monitor_portfolio_candidates(
                    ACCOUNT, approved_candidates=(child,), plan_only_status="BOX_PLAN_ONLY")

    def test_native_monitor_compact_snapshot_equals_full_history_and_reuses_approved(self):
        def target(ref, symbol, stamp):
            record, _ = self.store.create_robot_candidate(
                candidate_id=ref, trading_account_id=ACCOUNT, symbol=Symbol(symbol),
                status="APPROVED", signal_snapshot={
                    "pattern": "Triangle Compression", "symbol": symbol,
                }, approved_at_ms=stamp, updated_at_ms=stamp)
            return self.store.save_robot_candidate_state(
                ref, status="APPROVED", expected_revision=record.state_revision,
                updated_at_ms=stamp, robot_state={
                    "pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT",
                    "entry_capital_stage": {
                        "stage": TARGETING_CAPITAL_STAGE,
                        "snapshot_sha256": record.snapshot_sha256,
                    },
                })

        approved = (target("target-a", "TARGETAUSDT", 10),
                    target("target-b", "TARGETBUSDT", 20))
        history = []
        for index in range(250):
            snapshot = json.dumps(
                {"id": f"closed-{index}"}, ensure_ascii=False,
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
            history.append((
                f"closed-{index}", ACCOUNT.value, f"OLD{index}USDT", "CLOSED",
                snapshot, hashlib.sha256(snapshot.encode("utf-8")).hexdigest(),
                (json.dumps({"execution": {"limit_order_id": "historical-order"}})
                 if index == 0 else None),
                1 if index == 0 else 0, 1, 1,
            ))
        self.store._connection.executemany(
            "INSERT INTO robot_candidates VALUES (?,?,?,?,?,?,?,?,?,?)", history)

        with self.store.read_snapshot():
            full_candidates = self.store.load_robot_candidates_for_portfolio(
                ACCOUNT, plan_only_status="BOX_PLAN_ONLY")
            compact_candidates = self.store.load_native_monitor_portfolio_candidates(
                ACCOUNT, approved_candidates=approved,
                plan_only_status="BOX_PLAN_ONLY")
            full = collect_portfolio_facts(
                self.store, ACCOUNT, robot_candidates=full_candidates,
                auto_decisions=())
            with patch.object(
                    self.store, "get_robot_candidate",
                    side_effect=AssertionError("same-snapshot APPROVED row was reread")):
                compact = collect_portfolio_facts(
                    self.store, ACCOUNT, robot_candidates=compact_candidates,
                    auto_decisions=(), _verified_robot_candidates=approved)
        self.assertEqual(compact, full)
        self.assertTrue(compact["available"], compact.get("data_error"))
        self.assertEqual(len(full_candidates), 252)
        self.assertEqual(
            {candidate.candidate_id for candidate in compact_candidates},
            {"closed-0", "target-a", "target-b"},
        )
        self.assertIs(
            next(candidate for candidate in compact_candidates
                 if candidate.candidate_id == "target-a"),
            approved[0],
        )

        stale = replace(approved[0], state_revision=approved[0].state_revision + 1)
        refused = collect_portfolio_facts(
            self.store, ACCOUNT, robot_candidates=compact_candidates,
            auto_decisions=(), _verified_robot_candidates=(stale, approved[1]))
        self.assertFalse(refused["available"])
        self.assertEqual(refused["data_error"], "verified candidate snapshot is inconsistent")

        self.store._connection.execute("DROP INDEX robot_candidates_emergency_quarantine_v3")
        self.store._connection.execute(
            "UPDATE robot_candidates SET robot_state_json='bad json', state_revision=1 "
            "WHERE candidate_id='closed-1'")
        with self.assertRaises(SchemaError):
            self.store.load_native_monitor_portfolio_candidates(
                ACCOUNT, approved_candidates=approved,
                plan_only_status="BOX_PLAN_ONLY")

    def test_native_box_deferred_capital_uses_atomic_owner_entry(self):
        from types import SimpleNamespace
        from terminal.application.robot_autopilot_shadow import (
            SOURCE_SCANNER, admit_arrived_auto_candidate,
        )
        from terminal.application.robot_portfolio import stage_native_box_targeting
        from terminal.runtime.paper_runtime import PaperRuntime
        from tests.test_sustained_absorption import L200WindowTests
        from tests.test_terminal_paper_runtime import MutableBookProvider, _instrument, _set_admission

        original, source, receipt, book, now = L200WindowTests().impulse_entry_fixture()
        instrument = replace(_instrument(), tick_size=Decimal("0.01"),
                             quantity_step=Decimal("0.1"), min_order_quantity=Decimal("0.1"))
        facts = SimpleNamespace(
            daily_gate={"enabled": True, "latched": False, "data_available": True,
                        "baseline_equity_usdt": "5000", "current_adjusted_equity_usdt": "5000",
                        "block_pct": "-1"},
            committed_worst_case_usdt=(),
        )
        # The entire synthetic flow window must follow staging. Do not
        # re-label a pre-stage receipt as current by revision alone.
        clock = [receipt.start_ms - 1]
        self.assertGreaterEqual(clock[0], original.approved_at_ms)
        with tempfile.TemporaryDirectory() as directory, patch(
                "time.time", side_effect=lambda: (clock[0] + 0.1) / 1000), patch(
                "terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            runtime = PaperRuntime(
                Path(directory) / "paper.sqlite3", book_provider=MutableBookProvider(original.symbol.value, book),
                instrument_snapshot=instrument, instrument_provider=lambda _: instrument,
                box_impulse_paper_enabled=True,
            )
            try:
                _set_admission(runtime, mode="ROBOT_RUNNING", recovery_status="READY")
                store = runtime.store
                saved, _ = store.save_box_plan_only(snapshot=source.signal_snapshot, created_at_ms=3001)
                record, _ = store.handoff_box_plan_to_robot(
                    saved.candidate_id, symbol=saved.symbol,
                    expected_snapshot_sha256=saved.snapshot_sha256,
                    approved_at_ms=original.approved_at_ms)
                def other(i):
                    snapshot = {"i": i}
                    # Preserve even invalid non-plan and missing-source links:
                    # the collector, not the read optimization, rejects lineage.
                    if i == 1:
                        snapshot["source_box_candidate_id"] = "other-0"
                    elif i == 2:
                        snapshot["source_box_candidate_id"] = "missing-source"
                    return store.create_robot_candidate(
                        candidate_id=f"other-{i}", trading_account_id=ACCOUNT,
                        symbol=Symbol(f"OTHER{i}USDT"), status="APPROVED",
                        signal_snapshot=snapshot, approved_at_ms=1, updated_at_ms=1)[0]
                for i in range(18):
                    other(i)
                # Compare against the actual pre-change query, including
                # immutable Box lineage and historical candidate order.
                from terminal.persistence.sqlite_store import _robot_candidate_view_from_row
                views = store.load_robot_candidates_for_portfolio(ACCOUNT, plan_only_status="BOX_PLAN_ONLY")
                account, plan = ACCOUNT.value, "BOX_PLAN_ONLY"
                legacy_rows = json.loads(store._connection.execute(
                    """WITH named_sources(candidate_id) AS (
                   SELECT json_extract(signal_snapshot_json, '$.source_box_candidate_id')
                   FROM robot_candidates
                   WHERE trading_account_id=? AND (status < ? OR status > ?)),
               reachable AS (
                   SELECT * FROM robot_candidates
                   WHERE trading_account_id=? AND (status < ? OR status > ?)
                   UNION ALL
                   SELECT * FROM robot_candidates
                   WHERE trading_account_id=? AND status=? AND candidate_id IN (
                       SELECT candidate_id FROM named_sources
                       UNION SELECT candidate_id FROM box_order_ownership WHERE trading_account_id=?
                       UNION SELECT candidate_id FROM robot_trades WHERE trading_account_id=?))
               SELECT json_group_array(json_object(
                   'candidate_id', candidate_id, 'trading_account_id', trading_account_id,
                   'symbol', symbol, 'status', status, 'snapshot_sha256', snapshot_sha256,
                   'robot_state_json', robot_state_json, 'state_revision', state_revision,
                   'approved_at_ms', approved_at_ms, 'updated_at_ms', updated_at_ms,
                   'snapshot', CASE
                       WHEN json_extract(signal_snapshot_json, '$.source_box_candidate_id') IS NOT NULL
                         OR candidate_id IN (SELECT candidate_id FROM named_sources)
                       THEN signal_snapshot_json END))
               FROM reachable""",
                    (account, plan, plan, account, plan, plan, account, plan, account, account),
                ).fetchone()[0])
                legacy_rows.sort(key=lambda row: (
                    row["approved_at_ms"] is not None, row["approved_at_ms"] or 0,
                    row["candidate_id"]))
                self.assertEqual(views, tuple(_robot_candidate_view_from_row(row)
                                              for row in legacy_rows))
                with patch.object(sqlite3, "sqlite_version_info", (3, 34, 0)):
                    self.assertEqual(views, store.load_robot_candidates_for_portfolio(
                        ACCOUNT, plan_only_status="BOX_PLAN_ONLY"))
                by_id = {view.candidate_id: view for view in views}
                self.assertEqual(by_id[saved.candidate_id].signal_snapshot, saved.signal_snapshot)
                self.assertEqual(by_id[record.candidate_id].signal_snapshot, record.signal_snapshot)
                self.assertEqual(by_id["other-0"].signal_snapshot, {"i": 0})
                self.assertEqual(by_id["other-1"].signal_snapshot,
                                 {"i": 1, "source_box_candidate_id": "other-0"})
                self.assertEqual(by_id["other-2"].signal_snapshot,
                                 {"i": 2, "source_box_candidate_id": "missing-source"})
                self.assertEqual(by_id["other-3"].signal_snapshot, {})
                approved_records = store.load_robot_candidates_by_status(
                    ACCOUNT, ("APPROVED",))
                native_candidates = store.load_native_monitor_portfolio_candidates(
                    ACCOUNT, approved_candidates=approved_records,
                    plan_only_status="BOX_PLAN_ONLY")
                native_by_id = {candidate.candidate_id: candidate
                                for candidate in native_candidates}
                self.assertEqual(native_by_id[saved.candidate_id].signal_snapshot,
                                 saved.signal_snapshot)
                self.assertEqual(native_by_id[record.candidate_id], record)
                self.assertEqual(
                    collect_portfolio_facts(
                        store, ACCOUNT, robot_candidates=native_candidates,
                        auto_decisions=(), _verified_robot_candidates=approved_records),
                    collect_portfolio_facts(
                        store, ACCOUNT, robot_candidates=views, auto_decisions=()),
                )
                self.assertEqual(collect_portfolio_facts(store, ACCOUNT, auto_decisions=())["occupied_ro"], 19)
                monitor = runtime._robot_breakout_monitor
                self.assertTrue(monitor._advance_box_entry_ready(record))
                staged = store.get_robot_candidate(record.candidate_id)
                self.assertEqual(staged.state_revision, record.state_revision + 1)
                self.assertEqual(staged.snapshot_sha256, record.snapshot_sha256)
                portfolio = collect_portfolio_facts(store, ACCOUNT, auto_decisions=())
                self.assertTrue(portfolio["available"], portfolio.get("data_error"))
                self.assertEqual(portfolio["occupied_ro"], 18)
                self.assertIn(record.symbol.value, portfolio["owned_symbols"])
                self.assertIn(staged.candidate_id, {r["candidate_id"] for r in portfolio["targeting_ideas"]})
                self.assertIsNone(stage_native_box_targeting(store, ACCOUNT, staged, now_ms=now))
                with patch.object(monitor, "_box_impulse_paper_enabled", False):
                    self.assertFalse(monitor._advance_box_entry_ready(staged))
                self.assertEqual(store.get_robot_candidate(staged.candidate_id), staged)
                self.assertEqual(store.load_box_order_ownership(saved.candidate_id), ())

                clock[0] = now
                self.assertLess(staged.updated_at_ms, receipt.start_ms)
                epoch = store.get_robot_runtime_state(ACCOUNT).version
                runtime._box_impulse_observer = SimpleNamespace(get_pinned_box_recent=lambda _: receipt)
                runtime._box_impulse_coverage_ready = lambda _: True
                runtime._box_impulse_source_current = lambda _: True
                runtime._autopilot_protection_health = lambda: True
                # Old revision must fail even with headroom.
                self.assertIsNone(runtime._robot_commit_box_impulse_entry(staged, epoch, ({}, 5000)))
                self.assertEqual(store.load_box_order_ownership(saved.candidate_id), ())
                receipt = replace(receipt, absorption=replace(
                    receipt.absorption, state_revision=staged.state_revision))
                other(18)
                # The 19 unexecuted campaigns no longer block a valid owned
                # LIMIT. Its actual fill still faces the atomic exposure gate.
                # The exact compact read set preserves the whole portfolio
                # result, including original immutable Box source lineage.
                with store.read_snapshot():
                    full = collect_portfolio_facts(store, ACCOUNT, auto_decisions=())
                    compact = collect_portfolio_facts(store, ACCOUNT, auto_decisions=(),
                        robot_candidates=store.load_robot_candidates_for_portfolio(
                            ACCOUNT, plan_only_status="BOX_PLAN_ONLY"))
                self.assertEqual(full, compact)
                # Lost pristine proof remains a refusal even when the same
                # transaction-local portfolio supplies both risk and capital.
                with patch.object(store, "prove_approved_candidate_never_traded", return_value=False), \
                        patch.object(store, "load_robot_candidates_for_portfolio",
                                     side_effect=AssertionError("owner read inert history")), \
                        patch.object(store, "load_native_monitor_portfolio_candidates",
                                     wraps=store.load_native_monitor_portfolio_candidates) as reads:
                    rejection = []
                    self.assertIsNone(runtime._robot_commit_box_impulse_entry(
                        staged, epoch, ({}, 5000), rejection=rejection))
                    self.assertEqual(rejection, ["COMMIT_CAPITAL"])
                    self.assertEqual(reads.call_count, 1)
                self.assertEqual(store.load_box_order_ownership(saved.candidate_id), ())
                self.assertEqual(store.load_active_paper_limits(ACCOUNT, record.symbol), ())
                for index in range(201):
                    symbol = f"WARMTARGET{index}USDT"
                    target, _ = store.create_robot_candidate(
                        candidate_id=f"warm-target-{index}", trading_account_id=ACCOUNT,
                        symbol=Symbol(symbol), status="APPROVED",
                        signal_snapshot={"pattern": "Triangle Compression", "symbol": symbol},
                        approved_at_ms=index + 10, updated_at_ms=index + 10,
                    )
                    store.save_robot_candidate_state(
                        target.candidate_id, status="APPROVED",
                        expected_revision=target.state_revision, updated_at_ms=index + 10,
                        robot_state={
                            "pattern": "Triangle Compression", "phase": "WAITING_BREAKOUT",
                            "entry_capital_stage": {
                                "stage": TARGETING_CAPITAL_STAGE,
                                "snapshot_sha256": target.snapshot_sha256,
                            },
                        },
                    )
                with patch.object(
                        store, "load_pristine_targeting_proofs", return_value=()), patch(
                            "terminal.application.ikigai_box_first_grid.build_box_impulse_limit_intent",
                            return_value=None):
                    started = time.perf_counter()
                    self.assertIsNone(runtime._robot_commit_box_impulse_entry(
                        staged, epoch, ({}, 5000)))
                    legacy_elapsed_ms = (time.perf_counter() - started) * 1000
                with patch(
                        "terminal.application.ikigai_box_first_grid.build_box_impulse_limit_intent",
                        return_value=None):
                    started = time.perf_counter()
                    self.assertIsNone(runtime._robot_commit_box_impulse_entry(
                        staged, epoch, ({}, 5000)))
                    optimized_elapsed_ms = (time.perf_counter() - started) * 1000
                arrival_dir = Path(directory) / "mixed-arrival-candidates"
                _wedge(arrival_dir, "mixed-owner-arrival", symbol="MIXEDUSDT",
                       timeframe="invalid")
                autopilot = store.get_robot_autopilot_state(ACCOUNT)
                store.update_robot_autopilot_state(
                    ACCOUNT, mode="PAPER_AUTO", expected_version=autopilot.version,
                    updated_at_ms=clock[0])
                started = time.perf_counter()
                arrival = admit_arrived_auto_candidate(
                    store, ACCOUNT, source=SOURCE_SCANNER,
                    candidate_ref="mixed-owner-arrival",
                    candidate_store_dir=arrival_dir, clock_ms=lambda: clock[0],
                    protection_healthy=lambda: True,
                    candidate_fresh=lambda *_: True,
                    daily_marks=lambda: ({}, 5000),
                )
                arrival_elapsed_ms = (time.perf_counter() - started) * 1000
                self.assertEqual((arrival.result.outcome, arrival.result.reason_code),
                                 ("REJECT", "CANDIDATE_INVALID"))
                with patch.object(store, "load_robot_candidates",
                                  side_effect=AssertionError("native commit read full history")), \
                        patch.object(store, "load_robot_candidates_for_portfolio",
                                     side_effect=AssertionError("owner read inert history")), \
                        patch.object(store, "load_native_monitor_portfolio_candidates",
                                     wraps=store.load_native_monitor_portfolio_candidates) as reads:
                    started = time.perf_counter()
                    final_rejection = []
                    committed = runtime._robot_commit_box_impulse_entry(
                        staged, epoch, ({}, 5000), rejection=final_rejection)
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    self.assertEqual(reads.call_count, 1)
                self.assertIsNotNone(committed, final_rejection)
                self.assertLess(arrival_elapsed_ms + elapsed_ms, 5000)
                print("P0 Box warm end-to-end: "
                      f"{len(store.load_robot_candidates_by_status(ACCOUNT, ('APPROVED',)))} "
                      f"APPROVED; legacy replay {legacy_elapsed_ms:.2f} ms -> "
                      f"batch replay {optimized_elapsed_ms:.2f} ms; "
                      f"mixed arrival {arrival_elapsed_ms:.2f} ms + "
                      f"real commit {elapsed_ms:.2f} ms")
                self.assertEqual(len(store.load_box_order_ownership(saved.candidate_id)), 1)
                self.assertEqual(len(store.load_active_paper_limits(ACCOUNT, record.symbol)), 1)
                portfolio = collect_portfolio_facts(store, ACCOUNT, auto_decisions=())
                self.assertTrue(portfolio["available"], portfolio.get("data_error"))
                self.assertEqual(portfolio["occupied_ro"], 20)
                self.assertEqual(Decimal(portfolio["open_exposure_usdt"]), 0)
                self.assertGreater(Decimal(portfolio["working_limit_remaining_notional_usdt"]), 0)
                self.assertNotIn(staged.candidate_id, {r["candidate_id"] for r in portfolio.get("targeting_ideas", ())})
            finally:
                runtime.close()

    def test_owner_exact_candidate_closure_is_atomic_against_concurrent_change(self):
        from types import SimpleNamespace
        from terminal.application.ikigai_box_first_grid import (
            _box_impulse_account_limit_and_portfolio,
        )

        record, _ = self.store.create_robot_candidate(
            candidate_id="active", trading_account_id=ACCOUNT,
            symbol=Symbol("ACTIVEUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "Triangle Compression"},
            approved_at_ms=10, updated_at_ms=10,
        )
        facts = SimpleNamespace(
            daily_gate={"enabled": True, "latched": False, "data_available": True,
                        "baseline_equity_usdt": "5000",
                        "current_adjusted_equity_usdt": "5000", "block_pct": "-1"},
            committed_worst_case_usdt=(),
        )
        attempted = threading.Event()

        def close_candidate():
            with SQLiteStore.open(self.store.path) as writer:
                attempted.set()
                return writer.save_robot_candidate_state(
                    record.candidate_id, status="INVALIDATED", robot_state={},
                    expected_revision=record.state_revision, updated_at_ms=20,
                )

        original = self.store.load_native_monitor_portfolio_candidates
        with ThreadPoolExecutor(max_workers=1) as pool, patch(
                "terminal.application.paper_account_risk.read_account_facts", return_value=facts):
            future = None

            def overlap(*args, **kwargs):
                nonlocal future
                future = pool.submit(close_candidate)
                self.assertTrue(attempted.wait(5))
                self.assertFalse(future.done())
                return original(*args, **kwargs)

            with patch.object(
                    self.store, "load_native_monitor_portfolio_candidates",
                    side_effect=overlap), self.store.robot_admission_transaction():
                limit, portfolio = _box_impulse_account_limit_and_portfolio(
                    self.store, ACCOUNT, now_ms=100, daily_marks=lambda: ({}, 100))
                self.assertIsNotNone(limit)
                self.assertEqual(portfolio["occupied_ro"], 1)
                self.assertFalse(future.done())

            changed = future.result(timeout=5)
            self.assertEqual(changed.status, "INVALIDATED")
            with self.store.robot_admission_transaction():
                _, current = _box_impulse_account_limit_and_portfolio(
                    self.store, ACCOUNT, now_ms=101, daily_marks=lambda: ({}, 101))
            self.assertEqual(current["occupied_ro"], 0)

    @patch.dict("os.environ", {"BYBITSCANNER_MIRROR_RETEST_ROBOT": "1"})
    def test_linked_box_shares_only_a_funded_wedge_reservation(self):
        from terminal.application.robot_autopilot import evaluate_auto_admission
        from terminal.application.robot_autopilot_shadow import _Candidate, _fresh_facts
        from terminal.application.robot_portfolio import stage_native_wedge_targeting

        for deferred, other_ro, expected in (
                (False, 18, "ELIGIBLE"),
                (True, 18, "ELIGIBLE"),
                (True, 19, "ELIGIBLE")):
            with self.subTest(deferred=deferred, other_ro=other_ro), tempfile.TemporaryDirectory() as directory:
                db = _Db(Path(directory), autopilot="PAPER_AUTO")
                store = db.store
                try:
                    symbol = Symbol("LABUSDT")
                    parent, _ = store.create_robot_candidate(
                        candidate_id="wedge-parent", trading_account_id=ACCOUNT,
                        symbol=symbol, status="APPROVED",
                        signal_snapshot={"pattern": "Falling Wedge", "symbol": symbol.value},
                        approved_at_ms=1100, updated_at_ms=1100,
                    )
                    parent = store.save_robot_candidate_state(
                        parent.candidate_id, status="APPROVED",
                        robot_state={"pattern": "Falling Wedge", "direction": "LONG",
                                     "phase": "WAITING_BREAKOUT"},
                        expected_revision=parent.state_revision, updated_at_ms=1100,
                    )
                    with store.robot_admission_transaction():
                        self.assertTrue(store.create_robot_reentry_campaign(
                            account=ACCOUNT, campaign_id="parent-campaign",
                            first_candidate_id=parent.candidate_id, direction="LONG",
                            frozen_thesis_sha256="a" * 64,
                            original_risk_budget_usdt=Decimal("10"),
                            reserved_risk_usdt=Decimal("10"), reserved_at_ms=1100,
                        ))
                    if deferred:
                        parent = stage_native_wedge_targeting(
                            store, ACCOUNT, parent, now_ms=1200)
                        self.assertIsNotNone(parent)
                    for i in range(other_ro):
                        store.create_robot_candidate(
                            candidate_id=f"other-{i}", trading_account_id=ACCOUNT,
                            symbol=Symbol(f"S{i}USDT"), status="APPROVED",
                            signal_snapshot={"i": i}, approved_at_ms=1100, updated_at_ms=1100,
                        )
                    box = _Candidate(
                        ref="new-box", pattern="IKIGAI_BOX", symbol=symbol, timeframe="5",
                        source_identity="new-box", snapshot_sha256="b" * 64,
                        valid=True, executable=True, invalidated=False, already_admitted=False,
                        own_ids=frozenset({"new-box"}),
                        snapshot={"identity": {"direction": "LONG"}},
                    )
                    with store.autopilot_decision_transaction():
                        facts = _fresh_facts(
                            store, ACCOUNT, mode="PAPER_AUTO", candidate=box, decisions=(),
                            protection_healthy=lambda: True, candidate_fresh=lambda *_: True,
                            now_ms=2000, daily_loss_gate_enabled=False,
                        )
                        self.assertEqual(facts.linked_mirror_parent_candidate_id, parent.candidate_id)
                        self.assertFalse(facts.symbol_owned)
                        self.assertEqual(facts.portfolio_facts["occupied_ro"],
                                         other_ro + (0 if deferred else 1))
                        self.assertEqual(facts.portfolio_facts["new_reserve_ro"], int(deferred))
                        self.assertEqual(Decimal(facts.portfolio_facts["open_exposure_usdt"]), 0)
                        result = evaluate_auto_admission(facts)
                        self.assertEqual(result.reason_code, expected)
                        self.assertEqual(result.outcome,
                                         "ALLOW" if expected == "ELIGIBLE" else "WAIT")
                    self.assertEqual(store.load_active_paper_limits(ACCOUNT, symbol), ())
                finally:
                    store.close()

    def test_two_small_manual_limits_reserve_two_ro(self):
        self.limit("a"); self.limit("b")
        self.assertEqual(self.facts()["occupied_ro"], 2)
        self.assertEqual(self.observe(symbol="MANUSDT").result.reason_code, "SYMBOL_OWNED")

    def test_partial_manual_limit_and_position_share_one_reserve(self):
        self.limit("a")
        self.fill("a", 50)
        self.position(50)
        self.store._connection.execute("UPDATE paper_limit_orders SET filled_quantity='50',status='partially_filled'")
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertEqual(facts["occupied_ro"], 1)
        self.assertEqual(facts["reservations"][0]["identity"], "manual-order:a")

    def test_box_four_parts_and_partial_fills_are_one_ro(self):
        self.candidate("box", "BOXUSDT")
        self.store._connection.execute("INSERT INTO box_attempt_ownership VALUES ('box','paper','BOXUSDT',1,1,0,0,?)", ("0" * 64,))
        for i in range(4):
            ref = f"slot-{i}"
            self.limit(ref, "BOXUSDT", "62.5")
            self.store._connection.execute("INSERT INTO box_order_ownership VALUES ('paper',?,'box','ENTRY',?)", (ref, i + 1))
        self.fill("slot-0", 20, "BOXUSDT")
        self.fill("slot-1", 20, "BOXUSDT")
        self.position(40, "BOXUSDT")
        self.store._connection.execute("UPDATE paper_limit_orders SET filled_quantity='20',status='partially_filled' WHERE order_id IN ('slot-0','slot-1')")
        self.assertEqual(self.facts()["occupied_ro"], 1)

    def test_box_handoff_order_owner_requires_verified_lineage(self):
        source, robot = "box-plan-source", "box-robot-source"
        self.candidate(source, "BOXUSDT")
        self.candidate(robot, "BOXUSDT", {"limit_order_id": "slot"})
        original = {"id": "frozen-source"}
        snapshot = {**original, "source_box_candidate_id": source}
        source_record = replace(
            self.store.get_robot_candidate(source),
            status="BOX_PLAN_ONLY", signal_snapshot=original, robot_state=None,
            state_revision=0, approved_at_ms=None,
        )
        robot_record = replace(
            self.store.get_robot_candidate(robot),
            signal_snapshot=snapshot,
            robot_state={
                "execution": {"limit_order_id": "slot"},
                "source_box_candidate_id": source,
            },
        )
        self.store._connection.execute(
            "INSERT INTO box_attempt_ownership VALUES (?,?,?,?,?,?,?,?)",
            (source, "paper", "BOXUSDT", 1, 1, 0, 0, "0" * 64))
        self.limit("slot", "BOXUSDT")
        self.store._connection.execute(
            "INSERT INTO box_order_ownership VALUES ('paper','slot',?,'ENTRY',1)",
            (source,))
        # Exercise collector ownership without forging immutable Box rows in
        # SQLite: persistence validates their entire canonical Box contract.
        with patch.object(self.store, "load_robot_candidates",
                          return_value=(source_record, robot_record)):
            facts = self.facts()
        self.assertTrue(facts["available"], facts.get("data_error"))
        self.assertEqual(facts["occupied_ro"], 1)
        self.assertEqual(facts["reservations"][0]["identity"], "robot:" + robot)

        # A snapshot link alone is insufficient; Robot state must also agree.
        unlinked_robot = replace(robot_record, robot_state={
            "execution": {"limit_order_id": "slot"},
        })
        with patch.object(self.store, "load_robot_candidates",
                          return_value=(source_record, unlinked_robot)):
            facts = self.facts()
        self.assertFalse(facts["available"])
        self.assertEqual(facts["data_error"], "order ownership is ambiguous")

    def test_robot_limit_filled_and_pending_share_candidate(self):
        self.candidate("w", "MANUSDT", {"limit_order_id": "a"})
        self.limit("a"); self.fill("a", 50); self.position(50)
        self.store._connection.execute("UPDATE paper_limit_orders SET filled_quantity='50',status='partially_filled'")
        self.assertEqual(self.facts()["occupied_ro"], 1)

    def test_manual_position_without_orders_counts_and_blocks_symbol(self):
        self.position(100)
        self.assertEqual(self.facts()["occupied_ro"], 1)
        self.assertEqual(self.observe(symbol="MANUSDT").result.reason_code, "SYMBOL_OWNED")

    def test_large_manual_snapshot_rounds_up_notional(self):
        self.position(251)
        self.assertEqual(self.facts()["occupied_ro"], 2)

    def test_unproven_overlap_waits_instead_of_double_counting(self):
        self.limit("a"); self.position(50)
        self.assertFalse(self.facts()["available"])
        self.assertEqual(self.observe().result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

    def test_partial_reduction_of_multiple_manual_ideas_is_unknown(self):
        self.fill("a", 100, stamp=1); self.fill("b", 100, stamp=2)
        self.fill("close", 50, stamp=3, side="Sell"); self.position(150)
        self.assertFalse(self.facts()["available"])

    def test_full_closure_releases_previous_ambiguous_manual_lots(self):
        self.fill("a", 100, stamp=1); self.fill("b", 100, stamp=2)
        self.fill("close", 50, stamp=3, side="Sell")
        self.fill("close", 150, stamp=4, side="Sell")
        self.position(0, side="Flat")
        self.assertEqual(self.facts()["occupied_ro"], 0)

    def test_historical_flat_unreconciled_projection_is_zero_exposure(self):
        self.position(0, side="Flat", sync="reconciliation_required")
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertEqual(facts["occupied_ro"], 0)
        self.assertEqual(
            facts["historical_flat_records"],
            [{"symbol": "MANUSDT", "sync_state": "reconciliation_required", "version": 1,
              "updated_at_ms": 10, "proof": "flat_zero_quantity_zero_engaged_notional"}],
        )

    def test_later_synced_flat_snapshot_supersedes_stale_market_submission(self):
        self.command("stale-celo", "CELOUSDT", updated_at_ms=5)
        self.position(0, symbol="CELOUSDT", side="Flat", sync="synced")
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertEqual(facts["occupied_ro"], 0)
        self.assertEqual(facts["superseded_commands"][0]["command_id"], "stale-celo")
        self.assertEqual(
            facts["superseded_commands"][0]["proof"],
            "later_synced_flat_zero_exposure",
        )

    def _seed_unproven_emergency(self, *, symbol="SOONUSDT", candidate_id="old-soon",
                                 marker="intent", completed=False):
        old, _ = self.store.create_robot_candidate(
            candidate_id=candidate_id, trading_account_id=ACCOUNT,
            symbol=Symbol(symbol), status="APPROVED",
            signal_snapshot={"symbol": symbol, "pattern": "Rising Wedge",
                             "test_identity": candidate_id},
            approved_at_ms=1, updated_at_ms=1,
        )
        execution = {}
        if marker == "intent":
            execution["emergency_close_intent"] = {
                "candidate_id": candidate_id, "dispatch_outcome": "UNKNOWN",
            }
        else:
            execution["emergency_close_pending"] = True
        if completed:
            execution["emergency_close_outcome"] = "CLOSED_EMERGENCY_PROTECTION_FAILURE"
        self.store.save_robot_candidate_state(
            candidate_id, status="INVALIDATED",
            robot_state={"execution": execution},
            expected_revision=old.state_revision, updated_at_ms=2,
        )

    def test_nonflat_quarantine_cannot_be_treated_as_ordinary_ro_reservation(self):
        # This net SHORT has no proven STOP or trade owner. The existing 19-RO
        # capacity calculation is not a bound on an unresolved emergency exit.
        self.position(990, symbol="SOONUSDT", side="Short")
        self.assertTrue(self.facts()["available"])  # previous accounting alone
        self._seed_unproven_emergency()
        facts = self.facts()
        self.assertFalse(facts["available"])
        self.assertEqual(facts["quarantined_symbols"], ["SOONUSDT"])
        self.assertEqual(facts["unproven_emergency_candidates"], [
            {"symbol": "SOONUSDT", "candidate_ids": ["old-soon"]},
        ])
        self.assertEqual(
            facts["data_error"], "unproven emergency close prevents account risk attestation",
        )
        observed = self.observe(symbol="ETHUSDT")
        self.assertEqual(observed.result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

        # Same durable risk boundary survives SQLiteStore restart.
        with SQLiteStore.open(self.root / "paper.sqlite3") as reopened:
            after = collect_portfolio_facts(reopened, ACCOUNT)
        self.assertFalse(after["available"])
        self.assertEqual(after["quarantined_symbols"], ["SOONUSDT"])

    def test_unknown_emergency_without_projection_is_not_inferred_flat(self):
        self._seed_unproven_emergency(marker="pending")
        facts = self.facts()
        self.assertFalse(facts["available"])
        self.assertEqual(facts["quarantined_symbols"], ["SOONUSDT"])
        self.assertEqual(
            self.store.robot_account_quarantines(ACCOUNT),
            {"SOONUSDT": ("old-soon",)},
        )

    def test_persisted_completed_emergency_marker_does_not_hold_portfolio(self):
        self._seed_unproven_emergency(completed=True)
        facts = self.facts()
        self.assertTrue(facts["available"])
        self.assertEqual(facts["quarantined_symbols"], [])
        self.assertEqual(facts["occupied_ro"], 0)
        self.assertEqual(self.store.robot_account_quarantines(ACCOUNT), {})

    def test_quarantine_read_index_includes_catapult_and_preserves_history_fences(self):
        index = "robot_candidates_emergency_quarantine_v3"
        self._seed_unproven_emergency(marker="pending")
        old, _ = self.store.create_robot_candidate(
            candidate_id="old-box-exit", trading_account_id=ACCOUNT,
            symbol=Symbol("BOXUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "IKIGAI_BOX", "symbol": "BOXUSDT"},
            approved_at_ms=1, updated_at_ms=1)
        self.store.save_robot_candidate_state(
            old.candidate_id, status="INVALIDATED", expected_revision=old.state_revision,
            updated_at_ms=2, robot_state={"execution": {"box_emergency_close_intent": {
                "slot": 0, "symbol": "BOXUSDT", "order_id": "unproven-exit"}}})
        malformed, _ = self.store.create_robot_candidate(
            candidate_id="old-catapult", trading_account_id=ACCOUNT,
            symbol=Symbol("CATAPULTUSDT"), status="APPROVED",
            signal_snapshot={"pattern": "Falling Wedge", "symbol": "CATAPULTUSDT"},
            approved_at_ms=1, updated_at_ms=1)
        self.store.save_robot_candidate_state(
            malformed.candidate_id, status="INVALIDATED",
            expected_revision=malformed.state_revision, updated_at_ms=2,
            robot_state={"execution": {"wedge_catapult_intent": None}})
        expected = {"BOXUSDT": ("old-box-exit",), "SOONUSDT": ("old-soon",),
                    "CATAPULTUSDT": ("old-catapult",)}
        for i in range(600):
            row, _ = self.store.create_robot_candidate(
                candidate_id=f"history-{i}", trading_account_id=ACCOUNT,
                symbol=Symbol(f"HIST{i % 40}USDT"), status="APPROVED",
                signal_snapshot={"pattern": "Triangle Compression", "index": i},
                approved_at_ms=1, updated_at_ms=1)
            self.store.save_robot_candidate_state(
                row.candidate_id, status="EXPIRED", expected_revision=row.state_revision,
                updated_at_ms=2, robot_state={"phase": "EXPIRED"})
        def steps(store):
            count = 0
            def tick():
                nonlocal count
                count += 1
                return 0
            store._connection.set_progress_handler(tick, 1)
            try:
                self.assertEqual(store.robot_account_quarantines(ACCOUNT), expected)
            finally:
                store._connection.set_progress_handler(None, 0)
            return count
        indexed = steps(self.store)
        self.store._connection.execute(f"DROP INDEX {index}")
        unindexed = steps(self.store)
        self.assertGreater(unindexed, indexed * 3)
        version = self.store._connection.execute("PRAGMA user_version").fetchone()[0]
        with SQLiteStore.open(self.store.path) as reopened:
            self.assertEqual(reopened._connection.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertLess(steps(reopened), unindexed // 3)
            self.assertFalse(collect_portfolio_facts(reopened, ACCOUNT)["available"])

    def test_malformed_pending_marker_does_not_certify_risk(self):
        old, _ = self.store.create_robot_candidate(
            candidate_id="bad-marker", trading_account_id=ACCOUNT,
            symbol=Symbol("SOONUSDT"), status="APPROVED",
            signal_snapshot={"symbol": "SOONUSDT", "test": "bad"},
            approved_at_ms=1, updated_at_ms=1,
        )
        self.store.save_robot_candidate_state(
            old.candidate_id, status="INVALIDATED",
            robot_state={"execution": {"emergency_close_pending": "unknown"}},
            expected_revision=old.state_revision, updated_at_ms=2,
        )
        facts = self.facts()
        self.assertFalse(facts["available"])
        self.assertEqual(
            facts["data_error"], "PAPER portfolio facts are incomplete or inconsistent",
        )

    def test_unresolved_market_submission_without_later_snapshot_waits(self):
        self.command("stale-og", "OGUSDT", updated_at_ms=5)
        observed = self.observe()
        self.assertEqual(observed.result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")
        audited = json.loads(observed.decision.facts_json)["portfolio_facts"]
        self.assertEqual(
            audited["data_error"],
            "unfinished command lacks a later authoritative flat snapshot: OGUSDT (1)",
        )
        self.assertEqual(audited["unresolved_commands"][0]["command_id"], "stale-og")

    def test_synced_flat_does_not_supersede_other_unfinished_command_classes(self):
        self.command("unknown", "CELOUSDT", state="unknown", updated_at_ms=5)
        self.position(0, symbol="CELOUSDT", side="Flat", sync="synced")
        self.assertEqual(self.observe().result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

    def test_terminal_shadow_does_not_guess_unknown_manual_overlap(self):
        self.observe("selected", "MANUSDT")
        self.candidate("selected", "MANUSDT")
        self.store._connection.execute("UPDATE robot_candidates SET status='INVALIDATED'")
        self.position(50)
        self.assertFalse(self.facts()["available"])

    def test_missing_fill_evidence_and_unreconciled_projection_wait(self):
        self.limit("a")
        self.store._connection.execute("UPDATE paper_limit_orders SET filled_quantity='50',status='partially_filled'")
        self.assertEqual(self.observe().result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

    def test_missing_account_waits(self):
        self.store._connection.execute("DELETE FROM paper_accounts")
        self.assertEqual(self.observe().result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

    def test_failed_collector_read_waits(self):
        with patch.object(self.store, "load_paper_portfolio_rows", side_effect=sqlite3.OperationalError("offline")):
            self.assertEqual(self.observe().result.reason_code, "PORTFOLIO_DATA_UNAVAILABLE")

    def test_repeat_returns_original_facts_and_pattern_contention_waits(self):
        first = self.observe("w", "SAMEUSDT")
        again = self.db.observe("w", health=lambda: False, now=9999)
        self.assertFalse(again.created)
        self.assertEqual(first.facts, again.facts)
        self.assertEqual(first.result, again.result)
        _l_shape(self.db.candidates, "l", symbol="SAMEUSDT")
        self.assertEqual(self.db.observe("l", health=lambda: True).result.reason_code, "SYMBOL_OWNED")
        self.assertEqual(self.facts()["occupied_ro"], 1)

    def test_restart_and_off_do_not_release_virtual_reserve(self):
        self.observe("first")
        state = self.store.get_robot_autopilot_state(ACCOUNT)
        self.store.update_robot_autopilot_state(ACCOUNT, mode="OFF", expected_version=state.version, updated_at_ms=2000)
        with SQLiteStore.open(self.root / "paper.sqlite3") as reopened:
            self.assertEqual(collect_portfolio_facts(reopened, ACCOUNT)["occupied_ro"], 1)

    def test_nineteen_shadow_allows_exhaust_capacity_without_guessing_release(self):
        trading_tables = ("paper_limit_orders", "executions", "trading_commands", "robot_trades")
        before = {
            table: self.store._connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in trading_tables
        }
        outcomes = []
        for index in range(20):
            observed = self.observe(f"shadow-{index}", f"SHADOW{index}USDT")
            outcomes.append((observed.result.outcome, observed.result.reason_code))
        self.assertEqual(outcomes[:19], [("ALLOW", "ELIGIBLE")] * 19)
        self.assertEqual(outcomes[19], ("WAIT", "PORTFOLIO_AGGREGATE_CAP"))
        facts = self.facts()
        self.assertEqual((facts["occupied_ro"], facts["occupied_usdt"]), (19, 4750))
        self.assertEqual(
            len([r for r in facts["reservations"] if r["identity"].startswith("shadow:")]),
            19,
        )
        after = {
            table: self.store._connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in trading_tables
        }
        self.assertEqual(before, after)

    def test_shadow_handoff_lookup_does_not_rescan_candidates_per_audit_row(self):
        """Critical PAPER owner path: historical SHADOW rows cannot multiply candidate scans."""
        for n in range(12):
            self.assertEqual(self.observe(f"history-{n}", f"H{n}USDT").result.outcome, "ALLOW")
        self.candidate("owned", "OWNUSDT")
        row = self.store.get_robot_candidate("owned")
        lookups = []

        class TrackedSnapshot(dict):
            def get(self, key, default=None):
                if key == "source_box_candidate_id":
                    lookups.append(key)
                return super().get(key, default)

        with patch.object(
            self.store, "load_robot_candidates",
            return_value=(replace(row, signal_snapshot=TrackedSnapshot(row.signal_snapshot)),),
        ):
            facts = self.facts()

        self.assertTrue(facts["available"], facts.get("data_error"))
        self.assertEqual(facts["occupied_ro"], 13)
        self.assertLessEqual(len(lookups), 4,
                             "SHADOW decisions must share an indexed handoff view")

    def test_real_handoff_replaces_virtual_and_terminal_flat_releases(self):
        self.observe("selected", "SELUSDT")
        self.candidate("selected", "SELUSDT")
        self.assertEqual(self.facts()["occupied_ro"], 1)
        self.store._connection.execute("UPDATE robot_candidates SET status='INVALIDATED' WHERE candidate_id='selected'")
        self.assertEqual(self.facts()["occupied_ro"], 0)

    def test_terminal_candidate_with_working_order_keeps_reservation(self):
        self.observe("selected", "MANUSDT")
        self.candidate("selected", "MANUSDT", {"limit_order_id": "a"}); self.limit("a")
        self.store._connection.execute("UPDATE robot_candidates SET status='INVALIDATED' WHERE candidate_id='selected'")
        self.assertEqual(self.facts()["occupied_ro"], 1)

    def test_parallel_same_symbol_and_last_slot_are_serialized(self):
        for same_symbol in (True, False):
            with self.subTest(same_symbol=same_symbol), tempfile.TemporaryDirectory() as directory:
                db = _Db(Path(directory))
                for i in range(18):
                    db.store.create_robot_candidate(candidate_id=f"r-{i}", trading_account_id=ACCOUNT,
                        symbol=Symbol(f"S{i}USDT"), status="APPROVED", signal_snapshot={"i": i}, approved_at_ms=1, updated_at_ms=1)
                for i in range(2):
                    _wedge(db.candidates, f"w-{i}", symbol="NEWUSDT" if same_symbol else f"NEW{i}USDT")
                db.store.close()
                barrier = threading.Barrier(2)
                def run(index):
                    with SQLiteStore.open(Path(directory) / "paper.sqlite3") as store:
                        barrier.wait(timeout=10)
                        return observe_shadow_candidate(store, ACCOUNT, source=SOURCE_SCANNER,
                            candidate_ref=f"w-{index}", protection_healthy=lambda: True,
                            candidate_store_dir=db.candidates, clock_ms=lambda: 5000).result
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(run, (0, 1)))
                self.assertEqual(sorted(r.outcome for r in results), ["ALLOW", "WAIT"])
                self.assertIn("SYMBOL_OWNED" if same_symbol else "PORTFOLIO_AGGREGATE_CAP", [r.reason_code for r in results])

    def test_off_and_paper_auto_skip_collector_callbacks_and_writes(self):
        for mode in ("OFF", "PAPER_AUTO"):
            state = self.store.get_robot_autopilot_state(ACCOUNT)
            self.store.update_robot_autopilot_state(ACCOUNT, mode=mode, expected_version=state.version, updated_at_ms=2000)
            before = self.store._connection.total_changes
            with patch.object(self.store, "load_paper_portfolio_rows", side_effect=AssertionError("collector called")):
                self.assertIsNone(observe_shadow_candidate(self.store, ACCOUNT, source=SOURCE_SCANNER,
                    candidate_ref="missing", protection_healthy=lambda: self.fail("callback called")))
            self.assertEqual(self.store._connection.total_changes, before)

    def test_allow_changes_only_audit(self):
        tables = [r[0] for r in self.store._connection.execute("SELECT name FROM sqlite_master WHERE type='table'") if r[0] != "robot_auto_decisions"]
        before = {t: self.store._connection.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
        self.assertEqual(self.observe().result.outcome, "ALLOW")
        after = {t: self.store._connection.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
        self.assertEqual(before, after)

    def test_v24_additive_migration_preserves_rows_and_immutable_triggers(self):
        path = self.root / 'legacy.sqlite3'
        connection = sqlite3.connect(path)
        for statement in SCHEMA_STATEMENTS[:-(len(SCHEMA_V25_MIGRATION_STATEMENTS) + len(SCHEMA_V26_MIGRATION_STATEMENTS) + len(SCHEMA_V27_MIGRATION_STATEMENTS))]:
            connection.execute(statement)
        connection.execute("PRAGMA user_version=24")
        connection.execute("INSERT INTO robot_autopilot_state VALUES ('paper','SHADOW',NULL,1,1)")
        connection.execute("INSERT INTO robot_auto_decisions VALUES ('old','paper','c','Wedge','XUSDT','1','src',NULL,'SHADOW','old','WAIT','PORTFOLIO_POLICY_UNSET',1,NULL)")
        connection.commit(); connection.close()
        with SQLiteStore.open(path) as migrated:
            record = migrated.get_robot_auto_decision('old')
            self.assertEqual(record.facts_json, '{}')
            self.assertEqual(record.reason_code, 'PORTFOLIO_POLICY_UNSET')
            self.assertEqual(migrated.settings().schema_version, SCHEMA_VERSION)
            for sql in ("UPDATE robot_auto_decisions SET facts_json='{\"x\":1}'", "DELETE FROM robot_auto_decisions"):
                with self.assertRaises(sqlite3.IntegrityError):
                    migrated._connection.execute(sql)


if __name__ == '__main__':
    unittest.main()
