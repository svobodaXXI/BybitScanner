import tempfile
import unittest
from pathlib import Path

from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore
from terminal.market_data.pattern_flow_observer import (
    read_active_pattern_candidates, read_box_capture_hosts,
)


class FlowAccountTest(unittest.TestCase):
    def test_live_rejected_before_database_access(self):
        path = Path("nonexistent-flow-test.sqlite3")
        live = TradingAccountId("live")
        with self.assertRaises(ValueError):
            read_active_pattern_candidates(path, account=live)
        with self.assertRaises(ValueError):
            read_box_capture_hosts(path, 1000, account=live)

    def test_empty_isolated_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "simulation.sqlite3"
            store = SQLiteStore.open(path, allow_simulation_box_accounts=True)
            account = TradingAccountId("simulation:flow-test")
            try:
                state = store.initialize_robot_runtime_state(account, updated_at_ms=0)
                store.update_robot_runtime_state(
                    account, mode="ROBOT_RUNNING", recovery_status="READY",
                    reason=None, expected_version=state.version, updated_at_ms=0)
                self.assertEqual(read_active_pattern_candidates(path, account=account), ())
                self.assertEqual(read_box_capture_hosts(path, 1000, account=account), ())
                self.assertEqual(read_box_capture_hosts(path, 1000), ())
            finally:
                store.close()
