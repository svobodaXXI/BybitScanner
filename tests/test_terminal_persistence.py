import ast
import sqlite3
import tempfile
import unittest
from unittest import mock
from decimal import Decimal
from pathlib import Path

from terminal.domain.models import (
    Category,
    CommandId,
    Controller,
    Execution,
    ExecutionDedupKey,
    ExecutionId,
    Notional,
    OrderId,
    OrderSide,
    Origin,
    PositionKey,
    PositionSide,
    Price,
    Quantity,
    Symbol,
    TradingAccountId,
)
from terminal.domain.states import CommandState
from terminal.persistence.schema import (
    SCHEMA_V1_STATEMENTS, SCHEMA_V2_MIGRATION_STATEMENTS,
    SCHEMA_V3_MIGRATION_STATEMENTS, SCHEMA_V4_MIGRATION_STATEMENTS,
    SCHEMA_V5_MIGRATION_STATEMENTS,
    SCHEMA_V6_MIGRATION_STATEMENTS, SCHEMA_V7_MIGRATION_STATEMENTS,
    SCHEMA_V8_MIGRATION_STATEMENTS,
    SCHEMA_VERSION,
)
from terminal.persistence.sqlite_store import (
    CommandRecord,
    ConcurrentUpdate,
    DuplicateIdentity,
    ExecutionApplyResult,
    ImmutableExecutionConflict,
    PositionProjectionUpdate,
    ReconciliationCheckpointUpdate,
    SQLiteStore,
    PersistenceError,
    SchemaError,
)


class TerminalPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "terminal-test.sqlite3"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def open_store(self):
        return SQLiteStore.open(self.database_path, busy_timeout_ms=2500)

    def test_paper_limit_cancel_rechecks_action_after_transaction_boundary(self):
        from contextlib import contextmanager

        kwargs = dict(
            client_action_id="cancel-race", request_fingerprint="same-fingerprint",
            order_id=OrderId("missing-order"), trading_account_id=TradingAccountId("paper"),
            updated_at_ms=1000,
        )
        with self.open_store() as store, self.open_store() as competitor:
            transaction = SQLiteStore._transaction

            @contextmanager
            def interleaved(instance):
                if instance is store:
                    self.assertEqual(competitor.cancel_paper_limit(**kwargs), (None, False))
                with transaction(instance):
                    yield

            with mock.patch.object(SQLiteStore, "_transaction", interleaved):
                self.assertEqual(store.cancel_paper_limit(**kwargs), (None, False))
            with self.assertRaises(DuplicateIdentity):
                store.cancel_paper_limit(**dict(kwargs, request_fingerprint="different"))

    @staticmethod
    def drop_v24_autopilot_objects(connection):
        # Downgrade fixtures built from the current schema must drop *all*
        # newer objects before replaying an older-to-current migration chain.
        # v26 attempt lineage is append-only metadata in the canonical DB.
        connection.execute("DROP TABLE IF EXISTS robot_reentry_attempts")
        connection.execute("DROP TABLE IF EXISTS robot_reentry_campaigns")
        connection.execute("DROP TABLE IF EXISTS robot_auto_decisions")
        connection.execute("DROP TABLE IF EXISTS robot_autopilot_state")
        connection.execute("DROP TABLE IF EXISTS box_order_ownership")
        connection.execute("DROP TABLE IF EXISTS box_attempt_ownership")
        connection.execute("DROP TRIGGER IF EXISTS box_plan_no_update")

    def create_v1_database(self):
        connection = sqlite3.connect(self.database_path)
        for statement in SCHEMA_V1_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 1")
        connection.execute(
            """
            INSERT INTO trading_commands VALUES (
                'command-1', 'link-1', 'account-1', 'linear', 'BTCUSDT', 0,
                'create_market', 'Buy', '123.45', '65000.125', '0.001',
                'terminal_manual', 'manual', 'admitted', 1, NULL, 1000, 1000
            )
            """
        )
        connection.execute(
            """
            INSERT INTO command_state_history
                (command_id, previous_state, next_state, reason, occurred_at_ms)
            VALUES ('command-1', NULL, 'admitted', 'v1 seed', 1000)
            """
        )
        connection.execute(
            """
            INSERT INTO executions VALUES (
                'account-1', 'linear', 'exec-1', 'order-account-1', 'BTCUSDT',
                'Buy', '65000.125', '0.001', '-0.00005', 2000
            )
            """
        )
        connection.execute(
            """
            INSERT INTO position_projections VALUES (
                'account-1', 'linear', 'BTCUSDT', 0, 'Long', '0.001',
                '65000.125', '0.1', '-0.00005', '65.000125',
                'reconciliation_required', 1, 2000
            )
            """
        )
        connection.commit()
        connection.close()

    def create_v2_database(self):
        connection = sqlite3.connect(self.database_path)
        for statement in SCHEMA_V1_STATEMENTS + SCHEMA_V2_MIGRATION_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
        connection.close()

    def create_v3_database(self):
        connection = sqlite3.connect(self.database_path)
        for statement in (
            SCHEMA_V1_STATEMENTS
            + SCHEMA_V2_MIGRATION_STATEMENTS
            + SCHEMA_V3_MIGRATION_STATEMENTS
        ):
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 3")
        connection.commit()
        connection.close()

    def create_v5_database(self):
        connection = sqlite3.connect(self.database_path)
        for statement in (
            SCHEMA_V1_STATEMENTS
            + SCHEMA_V2_MIGRATION_STATEMENTS
            + SCHEMA_V3_MIGRATION_STATEMENTS
            + SCHEMA_V4_MIGRATION_STATEMENTS
            + SCHEMA_V5_MIGRATION_STATEMENTS
        ):
            connection.execute(statement)
        connection.execute(
            "INSERT INTO paper_limit_orders VALUES (?, ?, ?, ?, ?, ?, ?, 'GTC', 'open', ?, ?)",
            ("order-1", "link-paper-1", "paper", "BTCUSDT", "Buy", "64000", "0.005", 1000, 1000),
        )
        connection.execute(
            "INSERT INTO paper_limit_actions VALUES (?, 'create', ?, ?, ?)",
            ("create-1", "fingerprint-1", "order-1", 1000),
        )
        connection.execute("PRAGMA user_version = 5")
        connection.commit()
        connection.close()

    def create_v7_database(self):
        connection = sqlite3.connect(self.database_path)
        for statement in (
            SCHEMA_V1_STATEMENTS
            + SCHEMA_V2_MIGRATION_STATEMENTS
            + SCHEMA_V3_MIGRATION_STATEMENTS
            + SCHEMA_V4_MIGRATION_STATEMENTS
            + SCHEMA_V5_MIGRATION_STATEMENTS
            + SCHEMA_V6_MIGRATION_STATEMENTS
            + SCHEMA_V7_MIGRATION_STATEMENTS
        ):
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
        connection.close()

    def create_v8_database(self):
        self.create_v7_database()
        connection = sqlite3.connect(self.database_path)
        for statement in SCHEMA_V8_MIGRATION_STATEMENTS:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO paper_state_revisions (symbol, revision) VALUES ('BTCUSDT', 7)"
        )
        connection.execute("PRAGMA user_version = 8")
        connection.commit()
        connection.close()

    def command(
        self,
        *,
        command_id="command-1",
        order_link_id="link-1",
        account="account-1",
        state=CommandState.ADMITTED,
    ):
        return CommandRecord(
            command_id=CommandId(command_id),
            order_link_id=order_link_id,
            trading_account_id=TradingAccountId(account),
            category=Category.LINEAR,
            symbol=Symbol("BTCUSDT"),
            position_idx=0,
            command_kind="create_market",
            side=OrderSide.BUY,
            requested_notional=Notional(Decimal("123.450000000000000001")),
            normalized_price=Price(Decimal("65000.125000000000000001")),
            normalized_quantity=Quantity(Decimal("0.001234567890123456")),
            origin=Origin.TERMINAL_MANUAL,
            controller=Controller.MANUAL,
            current_state=state,
            version=1,
            exchange_order_id=None,
            created_at_ms=1000,
            updated_at_ms=1000,
        )

    def execution(self, *, exec_id="exec-1", account="account-1", fee="-0.00005"):
        return Execution(
            dedup_key=ExecutionDedupKey(
                TradingAccountId(account), Category.LINEAR, ExecutionId(exec_id)
            ),
            order_id=OrderId(f"order-{account}"),
            symbol=Symbol("BTCUSDT"),
            side=OrderSide.BUY,
            price=Price(Decimal("65000.125000000000000001")),
            quantity=Quantity(Decimal("0.001234567890123456")),
            fee=Decimal(fee),
            exchange_timestamp_ms=2000,
        )

    def projection(self, *, account="account-1", expected_version=None, quantity="0.001"):
        value = Decimal(quantity)
        return PositionProjectionUpdate(
            position_key=PositionKey(
                TradingAccountId(account), Category.LINEAR, Symbol("BTCUSDT"), 0
            ),
            side=PositionSide.LONG if value else PositionSide.FLAT,
            quantity=Quantity(value),
            average_entry=Price(Decimal("65000.125000000000000001")) if value else None,
            realized_pnl=Decimal("0.000000000000000001"),
            accumulated_fee=Decimal("-0.00005"),
            engaged_notional=Notional(Decimal("80.246913573024683912")),
            sync_state="reconciliation_required",
            expected_version=expected_version,
            updated_at_ms=2000,
        )

    def checkpoint_update(
        self,
        *,
        generation=1,
        outcome="converged",
        expected_version=1,
        started_at_ms=1900,
        exchange_snapshot_at_ms=2100,
        completed_at_ms=2200,
        updated_at_ms=2200,
    ):
        return ReconciliationCheckpointUpdate(
            position_key=self.projection().position_key,
            generation=generation,
            outcome=outcome,
            exchange_snapshot_at_ms=exchange_snapshot_at_ms,
            exchange_sequence=77,
            started_at_ms=started_at_ms,
            completed_at_ms=completed_at_ms,
            expected_version=expected_version,
            updated_at_ms=updated_at_ms,
        )

    def test_fresh_database_initializes_versioned_wal_schema(self):
        self.assertFalse(self.database_path.exists())
        with self.open_store() as store:
            settings = store.settings()
            self.assertEqual(settings.schema_version, SCHEMA_VERSION)
            self.assertEqual(settings.journal_mode, "wal")
            self.assertTrue(settings.foreign_keys)
            self.assertEqual(settings.busy_timeout_ms, 2500)
            self.assertEqual(settings.synchronous, 2)  # SQLite FULL
        self.assertTrue(self.database_path.exists())

    def test_paper_account_initialization_is_durable_and_idempotent(self):
        account_id = TradingAccountId("paper")

        with self.open_store() as store:
            created = store.initialize_paper_account(
                account_id,
                Decimal("5000"),
                updated_at_ms=1234,
            )
            self.assertEqual(created.initial_deposit_usdt, Decimal("5000"))
            self.assertEqual(created.equity_usdt, Decimal("5000"))
            self.assertEqual(created.version, 1)

            repeated = store.initialize_paper_account(
                account_id,
                Decimal("5000"),
                updated_at_ms=9999,
            )
            self.assertEqual(repeated, created)

        with self.open_store() as reopened:
            persisted = reopened.get_paper_account(account_id)
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted.initial_deposit_usdt, Decimal("5000"))
            self.assertEqual(persisted.equity_usdt, Decimal("5000"))
            self.assertEqual(persisted.updated_at_ms, 1234)

    def test_paper_account_initialization_rejects_deposit_mismatch(self):
        account_id = TradingAccountId("paper")

        with self.open_store() as store:
            store.initialize_paper_account(
                account_id,
                Decimal("5000"),
                updated_at_ms=1234,
            )
            with self.assertRaises(PersistenceError):
                store.initialize_paper_account(
                    account_id,
                    Decimal("6000"),
                    updated_at_ms=2000,
                )

            persisted = store.get_paper_account(account_id)
            self.assertEqual(persisted.initial_deposit_usdt, Decimal("5000"))
            self.assertEqual(persisted.equity_usdt, Decimal("5000"))

    def test_robot_runtime_defaults_stopped_and_uses_cas_updates(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            initial = store.initialize_robot_runtime_state(account, updated_at_ms=1000)
            self.assertEqual(initial.mode, "ROBOT_STOPPED")
            self.assertEqual(initial.recovery_status, "ROBOT_STOPPED")
            ready = store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                expected_version=1, updated_at_ms=1100,
            )
            self.assertEqual(ready.version, 2)
            with self.assertRaises(ConcurrentUpdate):
                store.update_robot_runtime_state(
                    account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                    expected_version=1, updated_at_ms=1200,
                )
            with self.assertRaisesRegex(ValueError, "unsupported Robot runtime state"):
                store.update_robot_runtime_state(
                    account, mode="ROBOT_STOPPED", recovery_status="READY", reason=None,
                    expected_version=ready.version, updated_at_ms=1200,
                )

        with self.open_store() as reopened:
            self.assertEqual(reopened.get_robot_runtime_state(account), ready)

    def test_v15_to_v16_migration_adds_paused_and_preserves_existing_row(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            store.initialize_robot_runtime_state(account, updated_at_ms=1000)
            store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                expected_version=1, updated_at_ms=1100,
            )

        # Simulate a real pre-v16 database: rebuild robot_runtime_state under
        # the old (no-PAUSED) CHECK constraint with an existing row, pinned at
        # user_version=15, then reopen through SQLiteStore to exercise the
        # actual v15->v16 rebuild-table migration rather than a fresh create.
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        connection.execute("DROP TABLE paper_protection_obligations")
        connection.execute("DROP TABLE robot_runtime_state")
        # scanner_runtime_state is v20-shaped from the fresh open_store()
        # above; drop it too, or the v19->v20 step later in the chain hits
        # "table scanner_runtime_state already exists" trying to recreate it.
        connection.execute("DROP TABLE scanner_runtime_state")
        # robot_trades is v18-shaped from the fresh open_store() above; strip
        # the v18-only columns so this genuinely looks like a v15 database
        # (otherwise the v17->v18 step later in the chain hits "duplicate
        # column name" trying to add them again).
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_quantity")
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_position_version")
        connection.execute(
            """
            CREATE TABLE robot_runtime_state (
                trading_account_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                recovery_status TEXT NOT NULL,
                reason TEXT,
                version INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                CHECK (mode IN ('ROBOT_STOPPED', 'ROBOT_RUNNING')),
                CHECK (recovery_status IN (
                    'ROBOT_STOPPED', 'RECONCILING', 'READY',
                    'RECONCILIATION_REQUIRED'
                )),
                CHECK (
                    (mode = 'ROBOT_STOPPED' AND recovery_status IN (
                        'ROBOT_STOPPED', 'RECONCILIATION_REQUIRED'
                    )) OR
                    (mode = 'ROBOT_RUNNING' AND recovery_status IN (
                        'RECONCILING', 'READY', 'RECONCILIATION_REQUIRED'
                    ))
                ),
                CHECK (version >= 1),
                CHECK (updated_at_ms >= 0)
            ) WITHOUT ROWID
            """
        )
        connection.execute(
            "INSERT INTO robot_runtime_state VALUES (?, 'ROBOT_RUNNING', 'READY', NULL, 2, 1100)",
            (account.value,),
        )
        connection.execute("PRAGMA user_version = 15")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            preserved = store.get_robot_runtime_state(account)
            self.assertEqual(preserved.mode, "ROBOT_RUNNING")
            self.assertEqual(preserved.recovery_status, "READY")
            self.assertEqual(preserved.version, 2)
            paused = store.update_robot_runtime_state(
                account, mode="ROBOT_RUNNING", recovery_status="PAUSED", reason=None,
                expected_version=preserved.version, updated_at_ms=1200,
            )
            self.assertEqual(paused.recovery_status, "PAUSED")
            with self.assertRaisesRegex(ValueError, "unsupported Robot runtime state"):
                store.update_robot_runtime_state(
                    account, mode="ROBOT_STOPPED", recovery_status="PAUSED", reason=None,
                    expected_version=paused.version, updated_at_ms=1300,
                )

    def test_robot_candidate_snapshot_is_immutable_and_state_is_cas_persisted(self):
        account = TradingAccountId("paper")
        snapshot = {"symbol": "BTCUSDT", "pattern": "Falling Wedge", "geometry": {"current_index": 10}}
        with self.open_store() as store:
            candidate, created = store.create_robot_candidate(
                candidate_id="candidate-1", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot=snapshot, approved_at_ms=1000, updated_at_ms=1000,
            )
            self.assertTrue(created)
            snapshot["symbol"] = "MUTATED"
            self.assertEqual(store.get_robot_candidate("candidate-1").signal_snapshot["symbol"], "BTCUSDT")
            repeated, created = store.create_robot_candidate(
                candidate_id="candidate-1", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot=candidate.signal_snapshot,
                approved_at_ms=1000, updated_at_ms=1000,
            )
            self.assertFalse(created)
            self.assertEqual(repeated.snapshot_sha256, candidate.snapshot_sha256)
            saved = store.save_robot_candidate_state(
                "candidate-1", status="APPROVED",
                robot_state={"phase": "WAITING_BREAKOUT", "geometry_cursor": 12},
                expected_revision=0, updated_at_ms=1200,
            )
            self.assertEqual(saved.state_revision, 1)
            with self.assertRaises(ConcurrentUpdate):
                store.save_robot_candidate_state(
                    "candidate-1", status="APPROVED", robot_state={"phase": "WAITING_BREAKOUT"},
                    expected_revision=0, updated_at_ms=1300,
                )
            expired = store.save_robot_candidate_state(
                "candidate-1", status="EXPIRED", robot_state={"phase": "EXPIRED_AT_APEX"},
                expected_revision=1, updated_at_ms=1400,
            )
            # A stale writer must see CAS failure, not an illegal transition.
            with self.assertRaises(ConcurrentUpdate):
                store.save_robot_candidate_state(
                    "candidate-1", status="APPROVED", robot_state={},
                    expected_revision=1, updated_at_ms=1500,
                )
            self.assertEqual(store.get_robot_candidate("candidate-1"), expired)
            with self.assertRaisesRegex(PersistenceError, "cannot move backwards"):
                store.save_robot_candidate_state(
                    "candidate-1", status="APPROVED", robot_state={"phase": "WAITING_BREAKOUT"},
                    expected_revision=expired.state_revision, updated_at_ms=1500,
                )

    def test_robot_trade_open_close_is_atomic_durable_and_idempotent(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            store.create_robot_candidate(
                candidate_id="candidate-trade", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot={"symbol": "BTCUSDT", "pattern": "Falling Wedge"},
                approved_at_ms=1000, updated_at_ms=1000,
            )
            trade, created = store.create_robot_trade(
                trade_id="trade-1", trading_account_id=account, candidate_id="candidate-trade",
                symbol=Symbol("BTCUSDT"), direction="LONG", pattern="Falling Wedge",
                source_timeframe="1", signal_time_ms=900, entry_time_ms=1500,
                entry_path="MIXED", actual_wv=Decimal("0.8"), average_entry=Decimal("100"),
                stop_price=Decimal("98"), take_price=Decimal("106"),
                entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1500,
            )
            self.assertTrue(created)
            self.assertEqual(store.get_robot_candidate("candidate-trade").status, "OPEN")
            closed, changed = store.close_robot_trade(
                "trade-1", exit_time_ms=2000, exit_price=Decimal("106"), exit_reason="TAKE",
                realized_pnl_usdt=Decimal("12.5"), realized_pnl_pct=Decimal("6"),
                fees_costs_usdt=Decimal("0.4"), updated_at_ms=2000,
            )
            self.assertTrue(changed)
            replay, changed = store.close_robot_trade(
                "trade-1", exit_time_ms=2000, exit_price=Decimal("106"), exit_reason="TAKE",
                realized_pnl_usdt=Decimal("12.5"), realized_pnl_pct=Decimal("6"),
                fees_costs_usdt=Decimal("0.4"), updated_at_ms=2000,
            )
            self.assertFalse(changed)
            self.assertEqual(replay, closed)
            self.assertEqual(store.get_robot_candidate("candidate-trade").status, "CLOSED")
            with self.assertRaises(ImmutableExecutionConflict):
                store.close_robot_trade(
                    "trade-1", exit_time_ms=2100, exit_price=Decimal("98"), exit_reason="STOP",
                    realized_pnl_usdt=Decimal("-4"), realized_pnl_pct=Decimal("-2"),
                    fees_costs_usdt=Decimal("0.4"), updated_at_ms=2100,
                )

        with self.open_store() as reopened:
            self.assertEqual(reopened.get_robot_trade("trade-1"), closed)

    def test_get_open_robot_trade_for_symbol_finds_exactly_one_non_flat_trade(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            self.assertIsNone(
                store.get_open_robot_trade_for_symbol(account, Symbol("BTCUSDT"))
            )
            store.create_robot_candidate(
                candidate_id="candidate-open", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot={"symbol": "BTCUSDT", "pattern": "Falling Wedge"},
                approved_at_ms=1000, updated_at_ms=1000,
            )
            trade, _ = store.create_robot_trade(
                trade_id="trade-open", trading_account_id=account, candidate_id="candidate-open",
                symbol=Symbol("BTCUSDT"), direction="LONG", pattern="Falling Wedge",
                source_timeframe="1", signal_time_ms=900, entry_time_ms=1500,
                entry_path="LIMIT", actual_wv=Decimal("0.8"), average_entry=Decimal("100"),
                stop_price=Decimal("98"), take_price=Decimal("106"),
                entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1500,
            )
            self.assertEqual(
                store.get_open_robot_trade_for_symbol(account, Symbol("BTCUSDT")), trade,
            )

            store.close_robot_trade(
                "trade-open", exit_time_ms=2000, exit_price=Decimal("106"), exit_reason="TAKE",
                realized_pnl_usdt=Decimal("12.5"), realized_pnl_pct=Decimal("6"),
                fees_costs_usdt=Decimal("0.4"), updated_at_ms=2000,
            )
            self.assertIsNone(
                store.get_open_robot_trade_for_symbol(account, Symbol("BTCUSDT"))
            )

    def test_get_open_robot_trade_for_symbol_fails_closed_on_ambiguous_attribution(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            for index in (1, 2):
                store.create_robot_candidate(
                    candidate_id=f"candidate-ambiguous-{index}", trading_account_id=account,
                    symbol=Symbol("ETHUSDT"), status="APPROVED",
                    signal_snapshot={"symbol": "ETHUSDT", "pattern": f"pattern-{index}"},
                    approved_at_ms=1000, updated_at_ms=1000,
                )
                store.create_robot_trade(
                    trade_id=f"trade-ambiguous-{index}", trading_account_id=account,
                    candidate_id=f"candidate-ambiguous-{index}", symbol=Symbol("ETHUSDT"),
                    direction="LONG", pattern=f"pattern-{index}", source_timeframe="1",
                    signal_time_ms=900, entry_time_ms=1500, entry_path="LIMIT",
                    actual_wv=Decimal("0.8"), average_entry=Decimal("100"),
                    stop_price=Decimal("98"), take_price=Decimal("106"),
                    entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1500,
                )
            self.assertIsNone(
                store.get_open_robot_trade_for_symbol(account, Symbol("ETHUSDT"))
            )

    def test_v1_migration_preserves_commands_executions_and_projection(self):
        self.create_v1_database()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            self.assertEqual(store.get_command(CommandId("command-1")).order_link_id, "link-1")
            self.assertEqual(
                store.get_execution(
                    ExecutionDedupKey(
                        TradingAccountId("account-1"),
                        Category.LINEAR,
                        ExecutionId("exec-1"),
                    )
                ).fee,
                Decimal("-0.00005"),
            )
            projection = store.get_position_projection(self.projection().position_key)
            self.assertEqual(projection.quantity.value, Decimal("0.001"))
            self.assertIsNone(store.get_reconciliation_checkpoint(self.projection().position_key))

    def test_v1_migration_failure_rolls_back_schema_and_preserves_data(self):
        self.create_v1_database()
        invalid_migration = (
            "CREATE TABLE reconciliation_checkpoints(temp_value TEXT)",
            "NOT VALID SQLITE",
        )

        with mock.patch(
            "terminal.persistence.sqlite_store.SCHEMA_V2_MIGRATION_STATEMENTS",
            invalid_migration,
        ):
            with self.assertRaisesRegex(SchemaError, "unavailable or corrupt"):
                self.open_store()

        connection = sqlite3.connect(self.database_path)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(
            connection.execute("SELECT order_link_id FROM trading_commands").fetchone()[0],
            "link-1",
        )
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0], 1)
        self.assertEqual(
            connection.execute("SELECT quantity FROM position_projections").fetchone()[0],
            "0.001",
        )
        self.assertIsNone(
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='reconciliation_checkpoints'"
            ).fetchone()
        )
        connection.close()

    def test_v2_to_v3_migration_is_transactional_and_creates_stage6_tables(self):
        self.create_v2_database()
        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
        connection = sqlite3.connect(self.database_path)
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        connection.close()
        self.assertTrue({
            "cleanup_runs", "cleanup_items", "protection_intents",
            "protection_projections",
        }.issubset(tables))

    def test_v2_to_v3_migration_failure_rolls_back_all_new_tables(self):
        self.create_v2_database()
        invalid = (SCHEMA_V3_MIGRATION_STATEMENTS[0], "NOT VALID SQLITE")
        with mock.patch(
            "terminal.persistence.sqlite_store.SCHEMA_V3_MIGRATION_STATEMENTS", invalid,
        ):
            with self.assertRaises(SchemaError):
                self.open_store()
        connection = sqlite3.connect(self.database_path)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertIsNone(connection.execute(
            "SELECT name FROM sqlite_master WHERE name='cleanup_runs'"
        ).fetchone())
        connection.close()

    def test_v3_to_v4_migration_creates_paper_accounts(self):
        self.create_v3_database()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)

        connection = sqlite3.connect(self.database_path)
        self.assertIsNotNone(
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='paper_accounts'"
            ).fetchone()
        )
        connection.close()

    def test_v3_to_v4_migration_failure_rolls_back_paper_accounts(self):
        self.create_v3_database()
        invalid = (SCHEMA_V4_MIGRATION_STATEMENTS[0], "NOT VALID SQLITE")

        with mock.patch(
            "terminal.persistence.sqlite_store.SCHEMA_V4_MIGRATION_STATEMENTS",
            invalid,
        ):
            with self.assertRaises(SchemaError):
                self.open_store()

        connection = sqlite3.connect(self.database_path)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertIsNone(
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='paper_accounts'"
            ).fetchone()
        )
        connection.close()

    def test_v5_to_v6_migration_preserves_limits_and_allows_amend_actions(self):
        self.create_v5_database()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            order = store.get_paper_limit("order-1", TradingAccountId("paper"))
            self.assertIsNotNone(order)
            amended, changed = store.amend_paper_limit(
                client_action_id="amend-1",
                request_fingerprint="fingerprint-amend-1",
                order_id=OrderId("order-1"),
                trading_account_id=TradingAccountId("paper"),
                price=Decimal("64100"),
                updated_at_ms=2000,
            )
            self.assertTrue(changed)
            self.assertEqual(amended.price, Decimal("64100"))

    def test_v7_to_current_migration_adds_durable_paper_state_revision(self):
        self.create_v7_database()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            self.assertEqual(store.get_paper_state_revision(
                TradingAccountId("paper"), Symbol("BTCUSDT"),
            ), 0)

    def test_v8_to_current_migration_preserves_paper_account_revision(self):
        self.create_v8_database()

        with self.open_store() as store:
            self.assertEqual(store.get_paper_state_revision(
                TradingAccountId("paper"), Symbol("BTCUSDT"),
            ), 7)

    def test_v14_to_current_migration_adds_robot_tables_transactionally(self):
        with self.open_store():
            pass
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        # A real v14 database has none of the v15+ tables either -- drop
        # scanner_runtime_state (now v20) too, or the v19->v20 step in this
        # same migration chain would try to recreate a table that (in this
        # simulated-downgrade fixture only) was never actually removed.
        for table in (
            "paper_protection_obligations", "robot_trades",
            "robot_candidates", "robot_runtime_state", "scanner_runtime_state",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("PRAGMA user_version = 14")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
        connection = sqlite3.connect(self.database_path)
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        connection.close()
        self.assertTrue({"robot_runtime_state", "robot_candidates", "robot_trades"}.issubset(tables))

    def test_v16_to_v17_migration_preserves_robot_data_and_creates_obligations_table(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            store.create_robot_candidate(
                candidate_id="candidate-v16", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot={"pattern": "Falling Wedge"},
                approved_at_ms=1000, updated_at_ms=1000,
            )
            store.create_robot_trade(
                trade_id="trade-v16", trading_account_id=account, candidate_id="candidate-v16",
                symbol=Symbol("BTCUSDT"), direction="LONG", pattern="Falling Wedge",
                source_timeframe="1", signal_time_ms=900, entry_time_ms=1000,
                entry_path="LIMIT", actual_wv=Decimal("1"), average_entry=Decimal("100"),
                stop_price=Decimal("98"), take_price=Decimal("104"),
                entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1000,
            )

        # Simulate a real pre-v17 database: drop the v17-only table and pin
        # user_version=16 so SQLiteStore exercises the actual v16->v17
        # migration rather than a fresh create.
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        connection.execute("DROP TABLE paper_protection_obligations")
        # scanner_runtime_state is v20-shaped from the fresh open_store()
        # above; drop it too, or the v19->v20 step later in the chain hits
        # "table scanner_runtime_state already exists" trying to recreate it.
        connection.execute("DROP TABLE scanner_runtime_state")
        # robot_trades is v18-shaped from the create_robot_trade() call above;
        # strip the v18-only columns so this genuinely looks like a v16
        # database (the row's own attestation is not what this test proves --
        # test_v17_to_v18_migration_preserves_robot_trades_with_null_attestation
        # owns that).
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_quantity")
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_position_version")
        connection.execute("PRAGMA user_version = 16")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            self.assertTrue(store.has_table("paper_protection_obligations"))
            preserved_candidate = store.get_robot_candidate("candidate-v16")
            preserved_trade = store.get_robot_trade("trade-v16")
            self.assertEqual(preserved_candidate.status, "OPEN")
            self.assertEqual(preserved_trade.average_entry, Decimal("100"))
            self.assertEqual(preserved_trade.stop_price, Decimal("98"))
            self.assertEqual(preserved_trade.take_price, Decimal("104"))
            self.assertIsNone(preserved_trade.exit_time_ms)

            latched, created = store.latch_paper_protection_obligation(
                trade_id="trade-v16", protection_version=1, winning_leg="STOP",
                trigger_price=Decimal("98"), observed_exit_price=Decimal("97.9"),
                observed_quantity=Decimal("1"), market_event_id="BTCUSDT:1:2",
                source_received_at_ms=1100,
                source_generation=0, source_sequence=1100, source_update_id=1100,
                source_event_at_ms=1100, source_matching_engine_cts_ms=None,
                observed_bid_price=Decimal("97.9"), observed_ask_price=Decimal("98.1"),
                latched_at_ms=1101,
            )
            self.assertTrue(created)
            self.assertEqual(latched.trade_id, "trade-v16")

    def test_v17_to_v18_migration_preserves_robot_trades_with_null_attestation(self):
        """D2.3 review-fix: entry_quantity/entry_position_version are new
        additive nullable columns. A real pre-v18 database has robot_trades
        rows with no attestation at all -- upgrading must preserve them
        exactly, with both new columns NULL, not fabricate or backfill a
        value the v17 data never proved."""
        account = TradingAccountId("paper")
        with self.open_store() as store:
            store.create_robot_candidate(
                candidate_id="candidate-v17", trading_account_id=account, symbol=Symbol("BTCUSDT"),
                status="APPROVED", signal_snapshot={"pattern": "Falling Wedge"},
                approved_at_ms=1000, updated_at_ms=1000,
            )
            store.create_robot_trade(
                trade_id="trade-v17", trading_account_id=account, candidate_id="candidate-v17",
                symbol=Symbol("BTCUSDT"), direction="LONG", pattern="Falling Wedge",
                source_timeframe="1", signal_time_ms=900, entry_time_ms=1000,
                entry_path="LIMIT", actual_wv=Decimal("1"), average_entry=Decimal("100"),
                stop_price=Decimal("98"), take_price=Decimal("104"),
                entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=1000,
            )

        # Simulate a real pre-v18 database: remove the v18-only columns and
        # pin user_version=17 so SQLiteStore exercises the actual v17->v18
        # migration rather than a fresh create.
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_quantity")
        connection.execute("ALTER TABLE robot_trades DROP COLUMN entry_position_version")
        # paper_protection_obligations is v19-shaped from the fresh
        # open_store() above; strip the v19-only columns too, or the
        # v18->v19 step in the migration chain this test triggers hits
        # "duplicate column name" against columns that already exist.
        for column in (
            "source_generation", "source_sequence", "source_update_id",
            "source_event_at_ms", "source_matching_engine_cts_ms",
            "observed_bid_price", "observed_ask_price",
        ):
            connection.execute(f"ALTER TABLE paper_protection_obligations DROP COLUMN {column}")
        # scanner_runtime_state is v20-shaped from the fresh open_store()
        # above; drop it too, or the v19->v20 step later in the chain hits
        # "table scanner_runtime_state already exists" trying to recreate it.
        connection.execute("DROP TABLE scanner_runtime_state")
        connection.execute("PRAGMA user_version = 17")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            preserved_trade = store.get_robot_trade("trade-v17")
            self.assertEqual(preserved_trade.average_entry, Decimal("100"))
            self.assertEqual(preserved_trade.stop_price, Decimal("98"))
            self.assertEqual(preserved_trade.take_price, Decimal("104"))
            self.assertIsNone(preserved_trade.exit_time_ms)
            self.assertIsNone(preserved_trade.entry_quantity)
            self.assertIsNone(preserved_trade.entry_position_version)
            self.assertEqual(
                store.get_robot_candidate("candidate-v17").status, "OPEN",
            )

    def test_v19_to_current_migration_adds_scanner_runtime_state_transactionally(self):
        with self.open_store():
            pass
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        connection.execute("DROP TABLE scanner_runtime_state")
        connection.execute("PRAGMA user_version = 19")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
        connection = sqlite3.connect(self.database_path)
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        connection.close()
        self.assertIn("scanner_runtime_state", tables)

    def test_v20_to_v21_migration_preserves_obligations_and_allows_emergency_close(self):
        account = TradingAccountId("paper")
        with self.open_store() as store:
            store.create_robot_candidate(
                candidate_id="candidate-v20",
                trading_account_id=account,
                symbol=Symbol("BTCUSDT"),
                status="APPROVED",
                signal_snapshot={"pattern": "Falling Wedge", "revision": 20},
                approved_at_ms=1000,
                updated_at_ms=1000,
            )
            store.create_robot_trade(
                trade_id="trade-v20",
                trading_account_id=account,
                candidate_id="candidate-v20",
                symbol=Symbol("BTCUSDT"),
                direction="LONG",
                pattern="Falling Wedge",
                source_timeframe="1",
                signal_time_ms=900,
                entry_time_ms=1000,
                entry_path="LIMIT",
                actual_wv=Decimal("1"),
                average_entry=Decimal("100"),
                stop_price=Decimal("98"),
                take_price=Decimal("104"),
                entry_quantity=Decimal("1"),
                entry_position_version=1,
                created_at_ms=1000,
            )
            preserved, created = store.latch_paper_protection_obligation(
                trade_id="trade-v20",
                protection_version=1,
                winning_leg="STOP",
                trigger_price=Decimal("98"),
                observed_exit_price=Decimal("97.9"),
                observed_quantity=Decimal("1"),
                market_event_id="BTCUSDT:v20",
                source_received_at_ms=1100,
                source_generation=1,
                source_sequence=10,
                source_update_id=10,
                source_event_at_ms=1099,
                source_matching_engine_cts_ms=None,
                observed_bid_price=Decimal("97.9"),
                observed_ask_price=Decimal("98"),
                latched_at_ms=1100,
            )
            self.assertTrue(created)

        # Rebuild only this table with the exact v20 winning-leg CHECK, then
        # pin user_version=20. This exercises the real v20->v21 table rebuild
        # instead of merely opening a fresh v21 schema.
        connection = sqlite3.connect(self.database_path)
        self.drop_v24_autopilot_objects(connection)
        current_sql = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='paper_protection_obligations'"
        ).fetchone()[0]
        legacy_sql = current_sql.replace(
            "paper_protection_obligations",
            "paper_protection_obligations_v20",
            1,
        ).replace(
            "CHECK (winning_leg IN ('STOP', 'TAKE', 'EMERGENCY_CLOSE'))",
            "CHECK (winning_leg IN ('STOP', 'TAKE'))",
        )
        self.assertNotEqual(current_sql, legacy_sql)
        connection.execute(legacy_sql)
        connection.execute(
            "INSERT INTO paper_protection_obligations_v20 "
            "SELECT * FROM paper_protection_obligations"
        )
        connection.execute("DROP TABLE paper_protection_obligations")
        connection.execute(
            "ALTER TABLE paper_protection_obligations_v20 "
            "RENAME TO paper_protection_obligations"
        )
        # This fixture starts from the current schema, so remove objects that
        # did not exist in v20 before replaying the real v20->current chain.
        connection.execute("DROP TABLE IF EXISTS box_order_ownership")
        connection.execute("DROP TABLE IF EXISTS box_attempt_ownership")
        connection.execute("DROP TRIGGER IF EXISTS box_plan_no_update")
        connection.execute("PRAGMA user_version = 20")
        connection.commit()
        connection.close()

        with self.open_store() as store:
            self.assertEqual(store.settings().schema_version, SCHEMA_VERSION)
            migrated = store.get_paper_protection_obligation(preserved.obligation_id)
            self.assertEqual(migrated, preserved)

            store.create_robot_candidate(
                candidate_id="candidate-v21-emergency",
                trading_account_id=account,
                symbol=Symbol("ETHUSDT"),
                status="APPROVED",
                signal_snapshot={"pattern": "Rising Wedge", "revision": 21},
                approved_at_ms=2000,
                updated_at_ms=2000,
            )
            store.create_robot_trade(
                trade_id="trade-v21-emergency",
                trading_account_id=account,
                candidate_id="candidate-v21-emergency",
                symbol=Symbol("ETHUSDT"),
                direction="SHORT",
                pattern="Rising Wedge",
                source_timeframe="1",
                signal_time_ms=1900,
                entry_time_ms=2000,
                entry_path="MARKET",
                actual_wv=Decimal("1"),
                average_entry=Decimal("200"),
                stop_price=Decimal("204"),
                take_price=Decimal("194"),
                entry_quantity=Decimal("1"),
                entry_position_version=1,
                created_at_ms=2000,
            )
            emergency, created = store.latch_paper_protection_obligation(
                trade_id="trade-v21-emergency",
                protection_version=1,
                winning_leg="EMERGENCY_CLOSE",
                trigger_price=Decimal("201"),
                observed_exit_price=Decimal("201"),
                observed_quantity=Decimal("1"),
                market_event_id="ETHUSDT:v21-emergency",
                source_received_at_ms=2100,
                source_generation=2,
                source_sequence=20,
                source_update_id=20,
                source_event_at_ms=2099,
                source_matching_engine_cts_ms=None,
                observed_bid_price=Decimal("200.9"),
                observed_ask_price=Decimal("201"),
                latched_at_ms=2100,
            )
            self.assertTrue(created)
            self.assertEqual(emergency.winning_leg, "EMERGENCY_CLOSE")

    def test_scanner_runtime_defaults_stopped_and_uses_cas_updates(self):
        account_id = TradingAccountId("paper")
        with self.open_store() as store:
            initial = store.initialize_scanner_runtime_state(account_id, updated_at_ms=1000)
            self.assertEqual(initial.mode, "SCANNER_STOPPED")
            self.assertEqual(initial.version, 1)

            running = store.update_scanner_runtime_state(
                account_id, mode="SCANNER_RUNNING",
                expected_version=initial.version, updated_at_ms=1001,
            )
            self.assertEqual(running.mode, "SCANNER_RUNNING")
            self.assertEqual(running.version, 2)

            with self.assertRaises(ConcurrentUpdate):
                store.update_scanner_runtime_state(
                    account_id, mode="SCANNER_PAUSED",
                    expected_version=initial.version, updated_at_ms=1002,
                )

    def test_paper_state_revision_is_durable_and_ignores_idempotent_or_noop_mutations(self):
        account_id = TradingAccountId("paper")
        symbol = Symbol("BTCUSDT")
        create_arguments = {
            "client_action_id": "create-revision-1",
            "request_fingerprint": "create-fingerprint-1",
            "order_id": OrderId("revision-order-1"),
            "order_link_id": "revision-link-1",
            "trading_account_id": account_id,
            "symbol": symbol,
            "side": OrderSide.BUY,
            "price": Decimal("64000"),
            "quantity": Decimal("0.01"),
            "created_at_ms": 1000,
        }

        with self.open_store() as store:
            _, created = store.create_paper_limit(**create_arguments)
            self.assertTrue(created)
            self.assertEqual(store.get_paper_state_revision(account_id, symbol), 1)

            _, duplicate = store.create_paper_limit(**create_arguments)
            self.assertFalse(duplicate)
            self.assertEqual(store.get_paper_state_revision(account_id, symbol), 1)

            _, changed = store.amend_paper_limit(
                client_action_id="noop-amend-1",
                request_fingerprint="noop-amend-fingerprint-1",
                order_id=OrderId("revision-order-1"),
                trading_account_id=account_id,
                price=Decimal("64000"),
                updated_at_ms=2000,
            )
            self.assertFalse(changed)
            self.assertEqual(store.get_paper_state_revision(account_id, symbol), 1)

        with self.open_store() as reopened:
            self.assertEqual(reopened.get_paper_state_revision(account_id, symbol), 1)

    def test_paper_limits_are_isolated_by_account_and_symbol(self):
        account_a = TradingAccountId("paper-a")
        account_b = TradingAccountId("paper-b")
        symbol = Symbol("BTCUSDT")

        with self.open_store() as store:
            for suffix, account in (("a", account_a), ("b", account_b)):
                store.create_paper_limit(
                    client_action_id=f"create-{suffix}",
                    request_fingerprint=f"fingerprint-{suffix}",
                    order_id=OrderId(f"order-{suffix}"),
                    order_link_id=f"link-{suffix}",
                    trading_account_id=account,
                    symbol=symbol,
                    side=OrderSide.BUY,
                    price=Decimal("64000"),
                    quantity=Decimal("1"),
                    created_at_ms=1000,
                )

            self.assertEqual(
                [item.order_id.value for item in store.load_active_paper_limits(
                    account_a, symbol,
                )],
                ["order-a"],
            )
            self.assertEqual(
                [item.order_id.value for item in store.load_active_paper_limits(
                    account_b, symbol,
                )],
                ["order-b"],
            )
            self.assertIsNone(store.get_paper_limit("order-b", account_a))

            with self.assertRaisesRegex(ValueError, "account does not match"):
                store.amend_paper_limit(
                    client_action_id="cross-amend",
                    request_fingerprint="cross-amend-fingerprint",
                    order_id=OrderId("order-b"),
                    trading_account_id=account_a,
                    price=Decimal("64100"),
                    updated_at_ms=2000,
                )
            with self.assertRaisesRegex(ValueError, "account does not match"):
                store.cancel_paper_limit(
                    client_action_id="cross-cancel",
                    request_fingerprint="cross-cancel-fingerprint",
                    order_id=OrderId("order-b"),
                    trading_account_id=account_a,
                    updated_at_ms=2000,
                )

            order_b = store.get_paper_limit("order-b", account_b)
            self.assertIsNotNone(order_b)
            self.assertEqual(order_b.price, Decimal("64000"))
            self.assertEqual(order_b.status, "open")

    def test_incompatible_schema_fails_closed_without_recreate(self):
        connection = sqlite3.connect(self.database_path)
        connection.execute("CREATE TABLE retained_marker(value TEXT)")
        connection.execute("PRAGMA user_version = 99")
        connection.commit()
        connection.close()

        with self.assertRaisesRegex(SchemaError, "unsupported"):
            self.open_store()

        connection = sqlite3.connect(self.database_path)
        self.assertIsNotNone(
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='retained_marker'"
            ).fetchone()
        )
        connection.close()

    def test_corrupt_database_fails_closed(self):
        self.database_path.write_bytes(b"not a sqlite database")
        with self.assertRaisesRegex(SchemaError, "unavailable or corrupt"):
            self.open_store()
        self.assertEqual(self.database_path.read_bytes(), b"not a sqlite database")

    def test_submit_eligibility_is_returned_only_after_durable_command_commit(self):
        command = self.command()
        with self.open_store() as store:
            eligibility = store.persist_command_before_submit(command)
            self.assertEqual(eligibility.command_id, command.command_id)
            self.assertEqual(eligibility.order_link_id, command.order_link_id)

        with self.open_store() as reopened:
            self.assertEqual(reopened.get_command(command.command_id), command)

    def test_duplicate_command_and_order_link_id_are_rejected(self):
        with self.open_store() as store:
            store.persist_command_before_submit(self.command())
            with self.assertRaises(DuplicateIdentity):
                store.persist_command_before_submit(self.command(order_link_id="link-2"))
            with self.assertRaises(DuplicateIdentity):
                store.persist_command_before_submit(
                    self.command(command_id="command-2", order_link_id="link-1")
                )

    def test_unfinished_and_unknown_command_survive_restart_without_resubmit(self):
        with self.open_store() as store:
            store.persist_command_before_submit(self.command())
            submitting = store.transition_command_state(
                CommandId("command-1"),
                CommandState.ADMITTED,
                CommandState.SUBMITTING,
                expected_version=1,
                reason="network attempt began",
                occurred_at_ms=1100,
            )
            store.transition_command_state(
                CommandId("command-1"),
                CommandState.SUBMITTING,
                CommandState.UNKNOWN,
                expected_version=submitting.version,
                reason="transport outcome unknown",
                occurred_at_ms=1200,
            )

        with self.open_store() as reopened:
            unfinished = reopened.load_unfinished_commands()
            self.assertEqual(len(unfinished), 1)
            self.assertIs(unfinished[0].current_state, CommandState.UNKNOWN)
            self.assertEqual(unfinished[0].order_link_id, "link-1")
            history = reopened.load_command_history(CommandId("command-1"))
            self.assertEqual(
                tuple(item.next_state for item in history),
                (
                    CommandState.ADMITTED,
                    CommandState.SUBMITTING,
                    CommandState.UNKNOWN,
                ),
            )
            self.assertIsNone(history[0].previous_state)
            self.assertFalse(hasattr(reopened, "submit"))
            self.assertFalse(hasattr(reopened, "resubmit"))

    def test_restart_excludes_amended_and_existing_final_states_only(self):
        def persist_path(store, suffix, states):
            command = self.command(
                command_id=f"command-{suffix}",
                order_link_id=f"link-{suffix}",
            )
            store.persist_command_before_submit(command)
            current = command
            for next_state in states:
                current = store.transition_command_state(
                    current.command_id,
                    current.current_state,
                    next_state,
                    expected_version=current.version,
                    reason=f"test transition to {next_state.value}",
                    occurred_at_ms=current.updated_at_ms + 1,
                )

        with self.open_store() as store:
            persist_path(
                store,
                "amended",
                (CommandState.SUBMITTING, CommandState.ACKNOWLEDGED, CommandState.AMENDED),
            )
            persist_path(
                store,
                "filled",
                (CommandState.SUBMITTING, CommandState.ACKNOWLEDGED, CommandState.FILLED),
            )
            persist_path(
                store,
                "cancelled",
                (
                    CommandState.SUBMITTING,
                    CommandState.ACKNOWLEDGED,
                    CommandState.CANCEL_PENDING,
                    CommandState.CANCELLED,
                ),
            )
            persist_path(store, "rejected", (CommandState.SUBMITTING, CommandState.REJECTED))
            persist_path(store, "failed", (CommandState.FAILED,))
            persist_path(store, "unknown", (CommandState.SUBMITTING, CommandState.UNKNOWN))
            persist_path(
                store,
                "reconciling",
                (CommandState.SUBMITTING, CommandState.UNKNOWN, CommandState.RECONCILING),
            )

        with self.open_store() as reopened:
            unfinished = reopened.load_unfinished_commands()
            self.assertEqual(
                {record.current_state for record in unfinished},
                {CommandState.UNKNOWN, CommandState.RECONCILING},
            )
            self.assertNotIn(
                CommandState.AMENDED,
                {record.current_state for record in unfinished},
            )

    def test_execution_is_applied_once_across_ws_rest_and_restart(self):
        execution = self.execution()
        with self.open_store() as store:
            self.assertIs(
                store.apply_execution_once(execution, self.projection()),
                ExecutionApplyResult.APPLIED,
            )
            projection = store.get_position_projection(self.projection().position_key)
            self.assertEqual(projection.version, 1)
            self.assertIs(
                store.apply_execution_once(
                    execution,
                    self.projection(expected_version=1, quantity="9"),
                ),
                ExecutionApplyResult.DUPLICATE,
            )
            self.assertEqual(
                store.get_position_projection(self.projection().position_key).quantity.value,
                Decimal("0.001"),
            )

        with self.open_store() as reopened:
            self.assertIs(
                reopened.apply_execution_once(
                    execution,
                    self.projection(expected_version=1, quantity="7"),
                ),
                ExecutionApplyResult.DUPLICATE,
            )
            self.assertEqual(
                reopened.get_position_projection(self.projection().position_key).version, 1
            )
            self.assertEqual(reopened.load_executions(), (execution,))

    def test_duplicate_execution_can_complete_correlation_without_economic_reapply(self):
        command = self.command()
        execution = self.execution()
        with self.open_store() as store:
            store.persist_command_before_submit(command)
            store.apply_execution_once(execution, self.projection())
            self.assertIsNone(store.get_command(command.command_id).exchange_order_id)
            self.assertIs(
                store.apply_execution_once(
                    execution,
                    self.projection(expected_version=1, quantity="9"),
                    command_id=command.command_id,
                ),
                ExecutionApplyResult.DUPLICATE,
            )
            self.assertEqual(
                store.get_command(command.command_id).exchange_order_id,
                execution.order_id,
            )
            self.assertEqual(
                store.get_position_projection(self.projection().position_key).quantity.value,
                Decimal("0.001"),
            )

    def test_same_exec_id_is_isolated_by_account_and_category_key(self):
        first = self.execution(exec_id="shared", account="account-1")
        second = self.execution(exec_id="shared", account="account-2")
        with self.open_store() as store:
            self.assertIs(
                store.apply_execution_once(first, self.projection(account="account-1")),
                ExecutionApplyResult.APPLIED,
            )
            self.assertIs(
                store.apply_execution_once(second, self.projection(account="account-2")),
                ExecutionApplyResult.APPLIED,
            )
            self.assertIsNotNone(store.get_execution(first.dedup_key))
            self.assertIsNotNone(store.get_execution(second.dedup_key))

        connection = sqlite3.connect(self.database_path)
        primary_key_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(executions)")
            if row[5] > 0
        }
        connection.close()
        self.assertEqual(
            primary_key_columns, {"trading_account_id", "category", "exec_id"}
        )

    def test_transaction_failure_rolls_back_execution_and_projection(self):
        command = self.command()
        execution = self.execution()
        with self.open_store() as store:
            store.persist_command_before_submit(command)
            with self.assertRaises(ConcurrentUpdate):
                store.apply_execution_once(
                    execution,
                    self.projection(expected_version=99),
                    command_id=command.command_id,
                )
            self.assertIsNone(store.get_execution(execution.dedup_key))
            self.assertIsNone(store.get_position_projection(self.projection().position_key))
            self.assertIsNone(store.get_command(command.command_id).exchange_order_id)

    def test_immutable_execution_conflict_does_not_change_projection(self):
        original = self.execution()
        conflict = self.execution(fee="0.9")
        with self.open_store() as store:
            store.apply_execution_once(original, self.projection())
            with self.assertRaises(ImmutableExecutionConflict):
                store.apply_execution_once(
                    conflict,
                    self.projection(expected_version=1, quantity="2"),
                )
            self.assertEqual(store.get_execution(original.dedup_key), original)
            self.assertEqual(
                store.get_position_projection(self.projection().position_key).quantity.value,
                Decimal("0.001"),
            )

    def test_decimal_fields_roundtrip_without_float_conversion(self):
        command = self.command()
        execution = self.execution()
        projection = self.projection()
        with self.open_store() as store:
            store.persist_command_before_submit(command)
            store.apply_execution_once(execution, projection, command_id=command.command_id)
            loaded_command = store.get_command(command.command_id)
            loaded_execution = store.get_execution(execution.dedup_key)
            loaded_projection = store.get_position_projection(projection.position_key)
            self.assertEqual(loaded_command.requested_notional, command.requested_notional)
            self.assertEqual(loaded_command.normalized_price, command.normalized_price)
            self.assertEqual(loaded_command.normalized_quantity, command.normalized_quantity)
            self.assertEqual(loaded_execution.price, execution.price)
            self.assertEqual(loaded_execution.quantity, execution.quantity)
            self.assertEqual(loaded_execution.fee, execution.fee)
            self.assertEqual(loaded_projection.realized_pnl, projection.realized_pnl)
            self.assertEqual(loaded_projection.accumulated_fee, projection.accumulated_fee)
            self.assertEqual(loaded_projection.engaged_notional, projection.engaged_notional)

    def test_authoritative_snapshot_and_checkpoint_commit_without_execution(self):
        key = self.projection().position_key
        with self.open_store() as store:
            self.assertIsNone(store.get_reconciliation_checkpoint(key))
            started = store.begin_reconciliation(
                key,
                generation=1,
                exchange_snapshot_at_ms=1900,
                exchange_sequence=70,
                started_at_ms=1900,
                expected_version=None,
                updated_at_ms=1900,
            )
            self.assertEqual(started.outcome, "in_progress")
            self.assertIsNone(started.completed_at_ms)
            self.assertIsNone(store.get_position_projection(key))
            self.assertEqual(store.load_executions(), ())

        with self.open_store() as reopened:
            unfinished = reopened.get_reconciliation_checkpoint(key)
            self.assertEqual(unfinished, started)
            projection, checkpoint = reopened.commit_authoritative_position_snapshot(
                self.projection(),
                self.checkpoint_update(),
            )
            self.assertEqual(projection.quantity.value, Decimal("0.001"))
            self.assertEqual(checkpoint.outcome, "converged")
            self.assertEqual(checkpoint.version, 2)
            self.assertEqual(reopened.load_executions(), ())

        with self.open_store() as recovered:
            self.assertEqual(
                recovered.get_reconciliation_checkpoint(key).outcome,
                "converged",
            )
            self.assertFalse(hasattr(recovered, "online"))
            self.assertFalse(hasattr(recovered, "submit_eligibility"))

    def test_external_snapshot_can_correct_stale_projection_and_then_flat(self):
        key = self.projection().position_key
        with self.open_store() as store:
            first = store.begin_reconciliation(
                key,
                generation=1,
                exchange_snapshot_at_ms=1900,
                exchange_sequence=None,
                started_at_ms=1900,
                expected_version=None,
                updated_at_ms=1900,
            )
            store.commit_authoritative_position_snapshot(
                self.projection(quantity="9.123456789012345678"),
                self.checkpoint_update(),
            )

            second = store.begin_reconciliation(
                key,
                generation=2,
                exchange_snapshot_at_ms=3000,
                exchange_sequence=80,
                started_at_ms=3000,
                expected_version=first.version + 1,
                updated_at_ms=3000,
            )
            corrected, _ = store.commit_authoritative_position_snapshot(
                self.projection(expected_version=1, quantity="0.25"),
                self.checkpoint_update(
                    generation=2,
                    expected_version=second.version,
                    started_at_ms=3000,
                    exchange_snapshot_at_ms=3100,
                    completed_at_ms=3200,
                    updated_at_ms=3200,
                ),
            )
            self.assertEqual(corrected.quantity.value, Decimal("0.25"))

            third = store.begin_reconciliation(
                key,
                generation=3,
                exchange_snapshot_at_ms=4000,
                exchange_sequence=90,
                started_at_ms=4000,
                expected_version=second.version + 1,
                updated_at_ms=4000,
            )
            flat, checkpoint = store.commit_authoritative_position_snapshot(
                self.projection(expected_version=2, quantity="0"),
                self.checkpoint_update(
                    generation=3,
                    expected_version=third.version,
                    started_at_ms=4000,
                    exchange_snapshot_at_ms=4100,
                    completed_at_ms=4200,
                    updated_at_ms=4200,
                ),
            )
            self.assertIs(flat.side, PositionSide.FLAT)
            self.assertEqual(flat.quantity.value, Decimal("0"))
            self.assertEqual(checkpoint.generation, 3)
            self.assertEqual(store.load_executions(), ())

    def test_snapshot_checkpoint_transaction_rolls_back_on_checkpoint_conflict(self):
        key = self.projection().position_key
        with self.open_store() as store:
            started = store.begin_reconciliation(
                key,
                generation=1,
                exchange_snapshot_at_ms=1900,
                exchange_sequence=70,
                started_at_ms=1900,
                expected_version=None,
                updated_at_ms=1900,
            )
            with self.assertRaises(ConcurrentUpdate):
                store.commit_authoritative_position_snapshot(
                    self.projection(),
                    self.checkpoint_update(expected_version=99),
                )
            self.assertIsNone(store.get_position_projection(key))
            self.assertEqual(store.get_reconciliation_checkpoint(key), started)

    def test_non_converged_checkpoint_survives_restart_as_recovery_evidence_only(self):
        key = self.projection().position_key
        with self.open_store() as store:
            store.begin_reconciliation(
                key,
                generation=1,
                exchange_snapshot_at_ms=1900,
                exchange_sequence=None,
                started_at_ms=1900,
                expected_version=None,
                updated_at_ms=1900,
            )
            store.commit_authoritative_position_snapshot(
                self.projection(),
                self.checkpoint_update(outcome="failed_inconsistent"),
            )

        with self.open_store() as reopened:
            checkpoint = reopened.get_reconciliation_checkpoint(key)
            self.assertEqual(checkpoint.outcome, "failed_inconsistent")
            self.assertFalse(hasattr(checkpoint, "trading_allowed"))
            self.assertFalse(hasattr(checkpoint, "online"))

    def test_reconciliation_generation_and_optimistic_versions_reject_stale_writers(self):
        key = self.projection().position_key
        with self.open_store() as store:
            first = store.begin_reconciliation(
                key,
                generation=1,
                exchange_snapshot_at_ms=1000,
                exchange_sequence=None,
                started_at_ms=1000,
                expected_version=None,
                updated_at_ms=1000,
            )
            with self.assertRaises(ConcurrentUpdate):
                store.begin_reconciliation(
                    key,
                    generation=1,
                    exchange_snapshot_at_ms=1100,
                    exchange_sequence=None,
                    started_at_ms=1100,
                    expected_version=first.version,
                    updated_at_ms=1100,
                )
            with self.assertRaises(ConcurrentUpdate):
                store.begin_reconciliation(
                    key,
                    generation=2,
                    exchange_snapshot_at_ms=1100,
                    exchange_sequence=None,
                    started_at_ms=1100,
                    expected_version=99,
                    updated_at_ms=1100,
                )
            self.assertEqual(store.get_reconciliation_checkpoint(key), first)

    def test_checkpoint_scope_must_match_projection(self):
        with self.open_store() as store:
            other_projection = self.projection(account="account-2")
            with self.assertRaisesRegex(ValueError, "scopes differ"):
                store.commit_authoritative_position_snapshot(
                    other_projection,
                    self.checkpoint_update(),
                )
            self.assertEqual(store.load_reconciliation_checkpoints(), ())


class TerminalPersistenceBoundaryTests(unittest.TestCase):
    def test_runtime_database_directory_is_ignored(self):
        root = Path(__file__).parents[1]
        ignore_lines = {
            line.strip()
            for line in (root / ".gitignore").read_text(encoding="utf-8").splitlines()
        }
        self.assertIn("runtime/terminal/", ignore_lines)
        self.assertFalse((root / "runtime" / "terminal" / "terminal.sqlite3").exists())

    def test_persistence_has_no_network_frontend_scanner_or_secret_imports(self):
        root = Path(__file__).parents[1] / "terminal" / "persistence"
        forbidden = {
            "pybit",
            "requests",
            "websocket",
            "fastapi",
            "flask",
            "config",
            "main",
            "scanner",
            "analyzer",
            "bybit_api",
            "notification",
            "telegram_bot",
        }
        imported = set()
        for path in root.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module.split(".")[0])
        self.assertTrue(forbidden.isdisjoint(imported), imported & forbidden)

    def test_import_does_not_create_runtime_database(self):
        runtime_database = (
            Path(__file__).parents[1] / "runtime" / "terminal" / "terminal.sqlite3"
        )
        self.assertFalse(runtime_database.exists())


if __name__ == "__main__":
    unittest.main()


class PaperShutdownDurableQuiescenceTests(unittest.TestCase):
    """Full backend stop must not confuse empty protection coverage with FLAT."""

    @staticmethod
    def fixture():
        connection = sqlite3.connect(":memory:", isolation_level=None)
        connection.executescript("""
            CREATE TABLE robot_autopilot_state (trading_account_id TEXT, mode TEXT);
            CREATE TABLE position_projections (
                trading_account_id TEXT, side TEXT, quantity TEXT, sync_state TEXT);
            CREATE TABLE robot_trades (
                trading_account_id TEXT, candidate_id TEXT, exit_time_ms INTEGER);
            CREATE TABLE robot_candidates (
                trading_account_id TEXT, candidate_id TEXT, symbol TEXT,
                status TEXT, approved_at_ms INTEGER);
            CREATE TABLE executions (
                trading_account_id TEXT, symbol TEXT, exchange_timestamp_ms INTEGER);
            CREATE TABLE paper_limit_orders (trading_account_id TEXT, status TEXT);
            CREATE TABLE trading_commands (trading_account_id TEXT, current_state TEXT);
            CREATE TABLE paper_protection_obligations (trading_account_id TEXT, status TEXT);
            CREATE TABLE reconciliation_checkpoints (
                trading_account_id TEXT, completed_at_ms INTEGER);
            INSERT INTO robot_autopilot_state VALUES ('paper', 'OFF');
            INSERT INTO position_projections VALUES ('paper', 'Flat', '0', 'synced');
        """)
        return SQLiteStore(connection, Path(":memory:"), 5000), connection

    def test_quiescent_paper_is_only_read_and_does_not_modify_db(self):
        store, db = self.fixture()
        try:
            before = db.total_changes
            self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
            self.assertEqual(db.total_changes, before)
        finally:
            store.close()

    def test_every_durable_blocker_rejects_full_shutdown(self):
        cases = (
            ("UPDATE robot_autopilot_state SET mode='PAPER_AUTO'",
             "autopilot_not_durably_off"),
            ("UPDATE position_projections SET side='Long', quantity='1'",
             "paper_position_not_flat_and_synced"),
            ("UPDATE position_projections SET side=NULL",
             "paper_position_not_flat_and_synced"),
            ("UPDATE position_projections SET sync_state='reconciliation_required'",
             "paper_position_not_flat_and_synced"),
            ("UPDATE position_projections SET quantity='NaN'",
             "paper_position_not_flat_and_synced"),
            ("INSERT INTO robot_trades (trading_account_id, exit_time_ms) VALUES ('paper', NULL)",
             "open_robot_trade"),
            ("INSERT INTO robot_candidates (trading_account_id, status) VALUES ('paper', 'OPEN')",
             "active_robot_candidate"),
            ("INSERT INTO robot_candidates (trading_account_id, status) VALUES ('paper', 'APPROVED')",
             "active_robot_candidate"),
            ("INSERT INTO robot_candidates (trading_account_id, status) VALUES ('paper', NULL)",
             "active_robot_candidate"),
            ("INSERT INTO robot_candidates (trading_account_id, status) VALUES ('paper', 'UNRECOGNIZED')",
             "active_robot_candidate"),
            ("INSERT INTO robot_candidates (trading_account_id, status) VALUES ('paper', '')",
             "active_robot_candidate"),
            ("INSERT INTO paper_limit_orders VALUES ('paper', 'partially_filled')",
             "active_or_unknown_paper_limit"),
            ("INSERT INTO paper_limit_orders VALUES ('paper', 'unrecognized')",
             "active_or_unknown_paper_limit"),
            ("INSERT INTO paper_limit_orders VALUES ('paper', NULL)",
             "active_or_unknown_paper_limit"),
            ("INSERT INTO trading_commands VALUES ('paper', 'dispatching')",
             "unfinished_or_unknown_command"),
            ("INSERT INTO trading_commands VALUES ('paper', NULL)",
             "unfinished_or_unknown_command"),
            ("INSERT INTO paper_protection_obligations VALUES ('paper', 'DISPATCHING')",
             "unresolved_protection_obligation"),
            ("INSERT INTO paper_protection_obligations VALUES ('paper', NULL)",
             "unresolved_protection_obligation"),
            ("INSERT INTO reconciliation_checkpoints VALUES ('paper', NULL)",
             "unfinished_reconciliation"),
        )
        for mutation, expected in cases:
            with self.subTest(mutation=mutation):
                store, db = self.fixture()
                try:
                    db.execute(mutation)
                    before = db.total_changes
                    self.assertEqual(
                        store.paper_shutdown_blocker(TradingAccountId("paper")),
                        expected,
                    )
                    self.assertEqual(db.total_changes, before)
                finally:
                    store.close()

    def test_proven_inert_approved_does_not_block_frozen_paper_shutdown(self):
        store, db = self.fixture()
        try:
            db.execute(
                "INSERT INTO robot_candidates VALUES ('paper', 'candidate-1', "
                "'FOOUSDT', 'APPROVED', 1000)"
            )
            # Earlier history on the same symbol is not a post-approval fill.
            db.execute("INSERT INTO executions VALUES ('paper', 'FOOUSDT', 999)")
            before = db.total_changes
            self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
            self.assertEqual(db.total_changes, before)
        finally:
            store.close()

    def test_approved_without_complete_immutable_evidence_remains_blocked(self):
        cases = (
            ("UPDATE robot_candidates SET candidate_id=NULL",),
            ("UPDATE robot_candidates SET symbol=''",),
            ("UPDATE robot_candidates SET approved_at_ms=NULL",),
            ("UPDATE robot_candidates SET approved_at_ms=0",),
            ("UPDATE robot_candidates SET approved_at_ms='unknown'",),
            ("INSERT INTO executions VALUES ('paper', 'FOOUSDT', 1000)",),
            ("INSERT INTO executions VALUES ('paper', 'FOOUSDT', NULL)",),
            ("INSERT INTO robot_trades VALUES ('paper', 'candidate-1', 2000)",),
        )
        for (mutation,) in cases:
            with self.subTest(mutation=mutation):
                store, db = self.fixture()
                try:
                    db.execute(
                        "INSERT INTO robot_candidates VALUES "
                        "('paper','candidate-1','FOOUSDT','APPROVED',1000)"
                    )
                    db.execute(mutation)
                    before = db.total_changes
                    self.assertEqual(
                        store.paper_shutdown_blocker(TradingAccountId("paper")),
                        "active_robot_candidate",
                    )
                    self.assertEqual(db.total_changes, before)
                finally:
                    store.close()

    def test_other_account_candidate_executions_are_not_paper_ownership(self):
        store, db = self.fixture()
        try:
            db.execute(
                "INSERT INTO robot_candidates VALUES "
                "('paper','candidate-1','FOOUSDT','APPROVED',1000)"
            )
            db.execute("INSERT INTO executions VALUES ('other', 'FOOUSDT', 2000)")
            self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
            db.execute(
                "INSERT INTO robot_candidates VALUES "
                "('other','candidate-2','BARUSDT','OPEN',1000)"
            )
            self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
        finally:
            store.close()

    def test_real_schema_converged_flat_from_authoritative_reconciliation_can_stop(self):
        # The canonical reconciler writes 'synchronized'; ordinary PAPER
        # execution writes 'synced'. Neither is an unfinished sync.
        with tempfile.TemporaryDirectory() as temp:
            with SQLiteStore.open(Path(temp) / "paper.sqlite3") as store:
                db = store._connection
                db.execute(
                    "INSERT INTO robot_autopilot_state "
                    "(trading_account_id, mode, version, updated_at_ms) "
                    "VALUES ('paper', 'OFF', 1, 1)"
                )
                db.execute(
                    "INSERT INTO position_projections "
                    "(trading_account_id, category, symbol, position_idx, side, "
                    "quantity, realized_pnl, accumulated_fee, engaged_notional, "
                    "sync_state, version, updated_at_ms) "
                    "VALUES ('paper','linear','JASMYUSDT',0,'Flat',"
                    "'0','0','0','0','synchronized',1,1)"
                )
                before = db.total_changes
                self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
                self.assertEqual(db.total_changes, before)
                db.execute("UPDATE position_projections SET sync_state='synced'")
                self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
                for not_converged in ("reconciliation_required", "unknown", ""):
                    with self.subTest(sync_state=not_converged):
                        db.execute(
                            "UPDATE position_projections SET sync_state=?",
                            (not_converged,),
                        )
                        self.assertEqual(
                            store.paper_shutdown_blocker(TradingAccountId("paper")),
                            "paper_position_not_flat_and_synced",
                        )

    def test_foreign_account_work_does_not_block_paper(self):
        store, db = self.fixture()
        try:
            db.execute("INSERT INTO trading_commands VALUES ('another-account','dispatching')")
            self.assertIsNone(store.paper_shutdown_blocker(TradingAccountId("paper")))
        finally:
            store.close()
