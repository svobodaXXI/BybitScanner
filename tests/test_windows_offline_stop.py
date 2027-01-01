"""Offline Windows STOP recovery, isolated disposable PAPER database only."""
import os
from decimal import Decimal
from pathlib import Path
import socket
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from unittest.mock import Mock, patch

from terminal.domain.models import TradingAccountId, Symbol
from terminal.persistence.sqlite_store import SQLiteStore, PersistenceError, ConcurrentUpdate
from tools import windows_offline_stop as offline
from tools.runtime_intent import expected_database_identity


PAPER = TradingAccountId("paper")
BUILD = "a" * 40


class OfflineStopTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / "paper.sqlite"
        self.store = SQLiteStore.open(self.db)
        self.addCleanup(self.store.close)
        self.store.initialize_robot_runtime_state(PAPER, updated_at_ms=10)
        self.store.initialize_robot_autopilot_state(PAPER, updated_at_ms=10)
        self.store.initialize_scanner_runtime_state(PAPER, updated_at_ms=10)
        self.robot = self.store.update_robot_runtime_state(
            PAPER, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
            expected_version=1, updated_at_ms=20)
        self.scanner = self.store.update_scanner_runtime_state(
            PAPER, mode="SCANNER_RUNNING", expected_version=1, updated_at_ms=20)
        self.candidate, _ = self.store.create_robot_candidate(
            candidate_id="inert", trading_account_id=PAPER, symbol=Symbol("BTCUSDT"),
            status="APPROVED", signal_snapshot={"test": True},
            approved_at_ms=11, updated_at_ms=11)
        self.env = {"BYBITSCANNER_PAPER_DB": str(self.db)}
        self.identity = expected_database_identity(self.root, self.env)

    def invoke(self, **kw):
        args = dict(expected_version=2, expected_updated_at_ms=20,
                    updated_at_ms=30, prove_absent=Mock(return_value=True), execute=True)
        args.update(kw)
        return self.store.recover_offline_paper_stop(PAPER, **args)

    def assert_unchanged(self):
        self.assertEqual(self.store.get_robot_runtime_state(PAPER), self.robot)
        self.assertEqual(self.store.get_scanner_runtime_state(PAPER), self.scanner)
        self.assertEqual(self.store.get_robot_candidate("inert"), self.candidate)

    def test_preflight_is_nonmutating_and_inert_approval_preserved_on_recovery(self):
        self.assertEqual(self.invoke(execute=False), (self.robot, self.scanner))
        self.assert_unchanged()
        probe = Mock(return_value=True)
        robot, scanner = self.invoke(prove_absent=probe)
        self.assertEqual((robot.mode, robot.recovery_status, robot.version),
                         ("ROBOT_STOPPED", "ROBOT_STOPPED", 3))
        self.assertEqual((scanner.mode, scanner.version), ("SCANNER_STOPPED", 3))
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(self.store.get_robot_candidate("inert"), self.candidate)
        self.assertEqual(self.store.get_robot_autopilot_state(PAPER).mode, "OFF")
        with self.assertRaises(ConcurrentUpdate):
            self.invoke()  # old epoch cannot be replayed

    def test_wrong_epoch_and_absence_refuse_without_mutations(self):
        for args in (dict(expected_version=99), dict(expected_updated_at_ms=19),
                     dict(prove_absent=Mock(return_value=False))):
            with self.subTest(args=args), self.assertRaises(PersistenceError):
                self.invoke(**args)
            self.assert_unchanged()

    def test_process_reappearing_after_staged_transitions_rolls_back_both(self):
        with self.assertRaises(PersistenceError):
            self.invoke(prove_absent=Mock(side_effect=[True, False]))
        self.assert_unchanged()

    def test_offline_stop_refuses_open_trade_and_candidate(self):
        trade, _ = self.store.create_robot_trade(
            trade_id="open-trade", trading_account_id=PAPER, candidate_id="inert",
            symbol=Symbol("BTCUSDT"), direction="LONG", pattern="test",
            source_timeframe="1m", signal_time_ms=11, entry_time_ms=21,
            entry_path="MARKET", actual_wv=Decimal("1"), average_entry=Decimal("10"),
            stop_price=Decimal("9"), take_price=Decimal("11"),
            entry_quantity=Decimal("1"), entry_position_version=1, created_at_ms=21)
        with self.assertRaisesRegex(PersistenceError, "open_robot_trade"):
            self.invoke()
        self.assertEqual(self.store.get_robot_runtime_state(PAPER), self.robot)
        self.assertEqual(self.store.get_scanner_runtime_state(PAPER), self.scanner)
        self.assertEqual(self.store.get_robot_trade("open-trade"), trade)
        self.assertEqual(self.store.get_robot_candidate("inert").status, "OPEN")

    def test_autopilot_not_off_is_blocked_not_silently_disabled(self):
        self.store.update_robot_autopilot_state(
            PAPER, mode="PAPER_AUTO", expected_version=1, updated_at_ms=21)
        with self.assertRaisesRegex(PersistenceError, "autopilot_not_durably_off"):
            self.invoke()
        self.assert_unchanged()
        self.assertEqual(self.store.get_robot_autopilot_state(PAPER).mode, "PAPER_AUTO")

    def test_reconciliation_required_never_cleared(self):
        self.store.update_robot_runtime_state(
            PAPER, mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED",
            reason="unresolved history", expected_version=2, updated_at_ms=21)
        with self.assertRaises(ConcurrentUpdate):
            self.invoke(expected_version=3, expected_updated_at_ms=21)
        self.assertEqual(self.store.get_robot_runtime_state(PAPER).recovery_status,
                         "RECONCILIATION_REQUIRED")
        self.assertEqual(self.store.get_scanner_runtime_state(PAPER), self.scanner)

    def test_stronger_quiescence_rejects_unproven_approval_timestamp(self):
        # Exercise the actual canonical predicate, not a mocked refusal.
        self.store.create_robot_candidate(
            candidate_id="unproven", trading_account_id=PAPER, symbol=Symbol("ETHUSDT"),
            status="APPROVED", signal_snapshot={"test": False}, approved_at_ms=0, updated_at_ms=0)
        with self.assertRaisesRegex(PersistenceError, "active_robot_candidate"):
            self.invoke()
        self.assert_unchanged()

    def test_installed_root_and_db_identity_gate_before_writer(self):
        with patch.object(offline, "prove_checkout") as checkout, \
             patch.object(offline, "existing_store") as owner:
            with self.assertRaisesRegex(offline.OfflineStopBlocked, "IDENTITY_MISMATCH"):
                offline.recover(root=self.root, build=BUILD, database_identity="b"*64,
                                version=2, updated_ms=20, env=self.env)
        checkout.assert_not_called()
        owner.assert_not_called()
        self.assert_unchanged()

    def test_recovery_entrypoint_calls_real_store_under_native_fences(self):
        with patch.object(offline, "lifecycle_lock", return_value=nullcontext()) as lock, \
             patch.object(offline, "exclusive_ports", return_value=nullcontext()) as ports, \
             patch.object(offline, "prove_checkout") as checkout, \
             patch.object(offline, "prove_absent", return_value=True) as absent:
            options = dict(root=self.root, build=BUILD, database_identity=self.identity,
                           version=2, updated_ms=20, env=self.env, clock=lambda: 30)
            self.assertEqual(offline.recover(**options), "OFFLINE_PAPER_STOP=PROVEN_NOT_EXECUTED")
            self.assert_unchanged()
            self.assertIn("OFFLINE_PAPER_STOP=RESTORED", offline.recover(**options, execute=True))
            self.assertEqual(absent.call_count, 7)
            lock.assert_called_with(self.root)
            ports.assert_called_with()
            checkout.assert_called_with(self.root, BUILD)
        self.assertEqual(self.store.get_robot_runtime_state(PAPER).mode, "ROBOT_STOPPED")

    def test_no_database_creation_or_schema_migration(self):
        missing = self.root / "missing.sqlite"
        with self.assertRaises(sqlite3.OperationalError):
            with offline.existing_store(missing):
                self.fail("created database")
        self.assertFalse(missing.exists())
        wrong = self.root / "old.sqlite"
        with closing(sqlite3.connect(wrong)) as con:
            con.execute("PRAGMA user_version=1")
        with self.assertRaises(offline.OfflineStopBlocked):
            with offline.existing_store(wrong):
                self.fail("opened incompatible schema")
        with closing(sqlite3.connect(wrong)) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 1)


@unittest.skipUnless(os.name == "nt", "native Windows exclusive listener reservation")
class WindowsSocketFenceTests(unittest.TestCase):
    def test_exclusive_port_refuses_servers_and_is_released(self):
        with socket.socket() as seed:
            seed.bind(("127.0.0.1", 0))
            port = seed.getsockname()[1]
        with offline.exclusive_ports((port,)):
            with socket.socket() as contender:
                contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    contender.bind(("127.0.0.1", port))
        with socket.socket() as contender:
            contender.bind(("127.0.0.1", port))
            contender.listen()
            with self.assertRaises(offline.OfflineStopBlocked):
                with offline.exclusive_ports((port,)):
                    self.fail("occupied port was reserved")


if __name__ == "__main__":
    unittest.main()
