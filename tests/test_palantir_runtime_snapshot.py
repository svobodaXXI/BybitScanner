"""Read-only Palantir snapshot boundary; no running Robot or network."""
import contextlib
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools.github_diagnostic_runtime import _palantir_box_snapshot


class PalantirRuntimeSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("CREATE TABLE robot_candidates (trading_account_id TEXT, "
                        "approved_at_ms INTEGER, candidate_id TEXT, "
                        "signal_snapshot_json TEXT, status TEXT)")
        self.db.executemany(
            "INSERT INTO robot_candidates VALUES ('paper', ?, ?, ?, ?)",
            [(1, "a", '{"pattern":"IKIGAI_BOX"}', "APPROVED"),
             (2, "b", '{"pattern":"WEDGE"}', "APPROVED"),
             (3, "c", '{"pattern":"IKIGAI_BOX"}', "OPEN")])
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        self.store = SimpleNamespace(
            _connection=self.db,
            read_snapshot=lambda: contextlib.nullcontext(),
            get_robot_runtime_state=lambda account: object(),
            get_robot_autopilot_state=lambda account: object())

    def tearDown(self):
        self.db.close()

    def test_scoped_projection(self):
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            result = _palantir_box_snapshot(self.store)
        self.assertEqual(result, {"state": "OBSERVED", "pattern": "IKIGAI_BOX",
                                  "scanned": 3, "counts": {"APPROVED": 1, "OPEN": 1}})

    def test_real_candidate_decoder_validates_hash(self):
        import hashlib
        from terminal.persistence.sqlite_store import _robot_candidate_from_row
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("DROP TABLE robot_candidates")
        self.db.execute(
            "CREATE TABLE robot_candidates (candidate_id TEXT, trading_account_id TEXT, "
            "symbol TEXT, status TEXT, signal_snapshot_json TEXT, snapshot_sha256 TEXT, "
            "robot_state_json TEXT, state_revision INTEGER, approved_at_ms INTEGER, "
            "updated_at_ms INTEGER)")
        snapshot = '{"pattern":"IKIGAI_BOX"}'
        digest = hashlib.sha256(snapshot.encode()).hexdigest()
        self.db.execute(
            "INSERT INTO robot_candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("box-1", "paper", "BTCUSDT", "APPROVED", snapshot, digest,
             None, 0, 100, 100))
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        result = _palantir_box_snapshot(self.store)
        self.assertEqual(result["counts"], {"APPROVED": 1})
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("UPDATE robot_candidates SET snapshot_sha256=?", ("0" * 64,))
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        with self.assertRaises(Exception):
            _palantir_box_snapshot(self.store)

    def test_account_isolation_and_boundary_limit(self):
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute(
            "INSERT INTO robot_candidates VALUES ('live', 0, 'foreign', "
            "'{\"pattern\":\"IKIGAI_BOX\"}', 'APPROVED')")
        self.db.executemany(
            "INSERT INTO robot_candidates VALUES ('paper', ?, ?, ?, ?)",
            [(10 + i, "extra" + str(i), '{"pattern":"WEDGE"}', "APPROVED")
             for i in range(1997)])
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            result = _palantir_box_snapshot(self.store)
        self.assertEqual(result["scanned"], 2000)
        self.assertEqual(result["counts"], {"APPROVED": 1, "OPEN": 1})

    def test_missing_pattern_rejects_partial_aggregate(self):
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("UPDATE robot_candidates SET signal_snapshot_json='{}' "
                        "WHERE candidate_id='b'")
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            with self.assertRaisesRegex(ValueError, "classification unavailable"):
                _palantir_box_snapshot(self.store)

    def test_unavailable_runtime_fails_closed(self):
        self.store.get_robot_runtime_state = lambda account: None
        with self.assertRaises(ValueError):
            _palantir_box_snapshot(self.store)

    def test_over_limit_fails_closed_before_decode(self):
        self.db.execute("PRAGMA query_only=OFF")
        self.db.executemany(
            "INSERT INTO robot_candidates VALUES ('paper', ?, ?, ?, ?)",
            [(10 + i, "extra" + str(i), '{"pattern":"IKIGAI_BOX"}', "APPROVED")
             for i in range(1998)])
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        with self.assertRaisesRegex(ValueError, "safe bound"):
            _palantir_box_snapshot(self.store)


if __name__ == "__main__":
    unittest.main()
