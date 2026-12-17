from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tools.paper_recovery_proof import interrupted_stop_epoch
from terminal.application.robot_control import _INTERRUPTED_STOP_SYNC_REASON


class PortableRecoveryProofTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "paper runtime.sqlite3"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE robot_runtime_state (trading_account_id TEXT, mode TEXT,
                    recovery_status TEXT, reason TEXT, version INTEGER, updated_at_ms INTEGER);
                CREATE TABLE position_projections (trading_account_id TEXT, symbol TEXT,
                    side TEXT, quantity TEXT, sync_state TEXT);
                CREATE TABLE robot_trades (trading_account_id TEXT, exit_time_ms INTEGER, candidate_id TEXT);
                CREATE TABLE paper_limit_orders (trading_account_id TEXT, status TEXT);
                CREATE TABLE trading_commands (trading_account_id TEXT, current_state TEXT);
                CREATE TABLE paper_protection_obligations (trading_account_id TEXT, status TEXT);
                CREATE TABLE reconciliation_checkpoints (trading_account_id TEXT, completed_at_ms INTEGER);
                CREATE TABLE robot_candidates (trading_account_id TEXT, candidate_id TEXT, symbol TEXT,
                    status TEXT, approved_at_ms INTEGER);
                CREATE TABLE executions (trading_account_id TEXT, symbol TEXT, exchange_timestamp_ms INTEGER);
            """)
            conn.execute("INSERT INTO robot_runtime_state VALUES (?, ?, ?, ?, ?, ?)",
                         ("paper", "ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                          _INTERRUPTED_STOP_SYNC_REASON, 11, 1000))
            conn.execute("INSERT INTO robot_candidates VALUES ('paper','c1','SAGAUSDT','APPROVED',900)")

    def test_exact_epoch_and_read_only_database(self):
        before = hashlib.sha256(self.db.read_bytes()).digest()
        self.assertEqual(interrupted_stop_epoch(self.db), (
            "ROBOT_STOPPED", "RECONCILIATION_REQUIRED", _INTERRUPTED_STOP_SYNC_REASON, 11, 1000,
        ))
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), before)
        # Windows refuses removal if any proof or fixture handle stays open.
        self.db.unlink()
        self.assertFalse(self.db.exists())

    def test_filled_candidate_is_not_flat(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO executions VALUES ('paper','SAGAUSDT',900)")
        self.assertIsNone(interrupted_stop_epoch(self.db))

    def test_wrong_reason_is_not_an_interrupted_stop(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE robot_runtime_state SET reason='different timeout'")
        self.assertIsNone(interrupted_stop_epoch(self.db))

    def test_import_and_proof_without_linux_coordinator(self):
        # Simulate the Windows failure class: fcntl cannot be imported.
        code = """
import sys
from pathlib import Path
sys.modules['fcntl'] = None
sys.modules['tools.paper_maintenance'] = None
from tools.paper_recovery_proof import interrupted_stop_epoch
assert interrupted_stop_epoch(Path(sys.argv[1])) is not None
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.db)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
