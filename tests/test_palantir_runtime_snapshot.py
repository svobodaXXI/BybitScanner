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
            get_robot_autopilot_state=lambda account: object(),
            summarize_recent_robot_auto_decisions=lambda account, **kwargs: {
                "sample_count": 2, "truncated": False, "counts": [
                    {"mode": "PAPER_AUTO", "outcome": "WAIT",
                     "reason_code": "SYMBOL_OWNED", "count": 2}]})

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
                                  "scanned_all_patterns": 3, "counts": {"APPROVED": 1, "OPEN": 1}})

    def test_recent_window_excludes_historical_rows(self):
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            result = _palantir_box_snapshot(self.store, since_ms=2, until_ms=4)
        self.assertEqual(result["scanned_all_patterns"], 3)
        self.assertEqual(result["counts"], {"APPROVED": 1, "OPEN": 1})

    def test_old_closed_excluded_but_old_open_retained(self):
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("UPDATE robot_candidates SET status='CLOSED' WHERE candidate_id='a'")
        self.db.execute("UPDATE robot_candidates SET status='CLOSED' WHERE candidate_id='b'")
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            result = _palantir_box_snapshot(self.store, since_ms=3, until_ms=4)
        self.assertEqual(result["scanned_all_patterns"], 1)
        self.assertEqual(result["counts"], {"OPEN": 1})

    def test_missing_paper_runtime_history_cannot_be_reported_as_zero(self):
        for missing in ("runtime", "autopilot"):
            with self.subTest(missing=missing):
                store = SimpleNamespace(
                    _connection=self.db,
                    read_snapshot=lambda: contextlib.nullcontext(),
                    get_robot_runtime_state=lambda account: None if missing == "runtime" else object(),
                    get_robot_autopilot_state=lambda account: None if missing == "autopilot" else object(),
                    summarize_recent_robot_auto_decisions=lambda *args, **kwargs: (
                        self.fail("admission must not be sampled without runtime history")))
                with self.assertRaisesRegex(ValueError, "runtime history unavailable"):
                    _palantir_box_snapshot(store, since_ms=2, until_ms=4)

    def test_admission_sampler_is_pattern_scoped(self):
        calls = []
        def sampled(account, **kwargs):
            calls.append(kwargs)
            return {"sample_count": 1, "truncated": False, "counts": [
                {"mode": "PAPER_AUTO", "outcome": "WAIT",
                 "reason_code": "SYMBOL_OWNED", "count": 1}]}
        self.store.summarize_recent_robot_auto_decisions = sampled
        def decode(row):
            import json
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            result = _palantir_box_snapshot(self.store, since_ms=2, until_ms=4)
        self.assertEqual(calls, [{"since_ms": 2, "until_ms": 4,
                                  "limit": 1000, "pattern": "IKIGAI_BOX"}])
        self.assertEqual(result["admission"]["scope"], "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT")
        self.assertEqual(result["admission"]["wait_reasons"], {"SYMBOL_OWNED": 1})

    def test_real_sqlite_sampler_filters_mixed_patterns_and_accounts(self):
        from terminal.domain.models import TradingAccountId
        from terminal.persistence.sqlite_store import SQLiteStore
        db = sqlite3.connect(":memory:")
        try:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE robot_auto_decisions (decision_id TEXT, "
                       "trading_account_id TEXT, evaluated_at_ms INTEGER, "
                       "pattern TEXT, mode TEXT, outcome TEXT, reason_code TEXT)")
            db.executemany("INSERT INTO robot_auto_decisions VALUES (?,?,?,?,?,?,?)", [
                ("a", "paper", 10, "IKIGAI_BOX", "PAPER_AUTO", "WAIT", "SYMBOL_OWNED"),
                ("b", "paper", 11, "WEDGE", "PAPER_AUTO", "WAIT", "PORTFOLIO_AGGREGATE_CAP"),
                ("c", "paper", 12, "IKIGAI_BOX", "SHADOW", "WAIT", "SYMBOL_OWNED"),
                ("d", "live", 13, "IKIGAI_BOX", "PAPER_AUTO", "WAIT", "SYMBOL_OWNED"),
                ("e", "paper", 14, "IKIGAI_BOX", "PAPER_AUTO", "WAIT", "SYMBOL_OWNED")])
            db.execute("PRAGMA query_only=ON")
            store = SimpleNamespace(_connection=db, _assert_owner=lambda: None)
            summary = SQLiteStore.summarize_recent_robot_auto_decisions(
                store, TradingAccountId("paper"), since_ms=10, until_ms=15,
                limit=1000, pattern="IKIGAI_BOX")
            from tools.palantir_query_contract import paper_wait_reason_summary
            projected = paper_wait_reason_summary(summary)
            self.assertEqual(summary["sample_count"], 3)
            self.assertEqual(projected["wait_reasons"], {"SYMBOL_OWNED": 2})
            self.assertEqual(projected["scope"], "IKIGAI_BOX_ALL_MODES_SAMPLED_PAPER_AUTO_WAIT")
            limited = SQLiteStore.summarize_recent_robot_auto_decisions(
                store, TradingAccountId("paper"), since_ms=10, until_ms=15,
                limit=2, pattern="IKIGAI_BOX")
            self.assertEqual(limited["sample_count"], 2)
            self.assertTrue(limited["truncated"])
            self.assertEqual(paper_wait_reason_summary(limited)["wait_reasons"],
                             {"SYMBOL_OWNED": 1})

            with self.assertRaises(ValueError):
                SQLiteStore.summarize_recent_robot_auto_decisions(
                    store, TradingAccountId("paper"), since_ms=10, until_ms=15,
                    pattern="WEDGE")
        finally:
            db.close()

    def test_other_patterns_cannot_hide_candidate_scan_overflow(self):
        import json
        self.db.execute("PRAGMA query_only=OFF")
        self.db.executemany(
            "INSERT INTO robot_candidates VALUES ('paper', ?, ?, ?, 'APPROVED')",
            [(10 + i, "other-" + str(i), '{"pattern":"WEDGE"}')
             for i in range(2000)])
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")

        def decode(row):
            return SimpleNamespace(
                signal_snapshot=json.loads(row["signal_snapshot_json"]),
                status=row["status"])
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            with self.assertRaisesRegex(ValueError, "safe bound"):
                _palantir_box_snapshot(self.store, since_ms=1, until_ms=2011)

    def test_invalid_window_rejected_before_database_read(self):
        for since, until in [(1, 1), (-1, 2), (1, 86_400_002),
                             (True, 5), (1, None)]:
            with self.subTest(since=since, until=until):
                with self.assertRaises(ValueError):
                    _palantir_box_snapshot(self.store, since_ms=since, until_ms=until)

    def test_signed_protocol_accepts_real_store_aggregate(self):
        import json
        from Crypto.PublicKey import ECC
        from tools import github_diagnostic_protocol as protocol

        def decode(row):
            return SimpleNamespace(signal_snapshot=json.loads(row["signal_snapshot_json"]),
                                   status=row["status"])
        issuer, responder = ECC.generate(curve="Ed25519"), ECC.generate(curve="Ed25519")
        now, audience = 1_800_000_000, "a" * 32
        request = {"version": 1, "operation": "palantir_box_summary",
                   "audience": audience, "request_id": "b" * 32,
                   "issued_at": now - 1, "expires_at": now + 60}
        wire = protocol.sign_request(request, issuer_key=issuer, audience=audience, now=now)
        with patch("terminal.persistence.sqlite_store._robot_candidate_from_row", decode):
            reply = protocol.process_request(
                wire, issuer_public=issuer.public_key(), responder_key=responder,
                audience=audience, clock=lambda: now, reserve=lambda rid, digest: True,
                fetch=lambda url: (_ for _ in ()).throw(AssertionError("unexpected network")),
                palantir_box_summary=lambda: _palantir_box_snapshot(
                    self.store, since_ms=1, until_ms=4))
        observed = protocol.verify_response(
            reply, expected_request=wire, issuer_public=issuer.public_key(),
            responder_public=responder.public_key(), audience=audience, now=now)
        self.assertEqual(observed["counts"], {"APPROVED": 1, "OPEN": 1})
        self.assertEqual(observed["scanned_all_patterns"], 3)
        self.assertNotIn("candidate_id", repr(observed))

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
        self.assertEqual(result["scanned_all_patterns"], 2000)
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
