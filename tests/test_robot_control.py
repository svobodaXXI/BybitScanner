from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from terminal.application.robot_control import (
    RobotControlRejected,
    close_all_now,
    complete_interrupted_stop_after_sync_failure,
    get_robot_runtime_status,
    pause_robot,
    reconcile_robot,
    request_maintenance_reconciliation,
    resume_robot,
    start_robot,
    stop_robot,
)
from terminal.domain.models import Symbol, TradingAccountId
from terminal.persistence.sqlite_store import ConcurrentUpdate, SQLiteStore

ACCOUNT_ID = TradingAccountId("paper")


def _snapshot():
    return {
        "symbol": "TESTUSDT",
        "pattern": "Falling Wedge",
        "geometry": {
            "upper_line": {"slope": -1.0, "intercept": 200.0},
            "lower_line": {"slope": -0.5, "intercept": 145.0},
            "apex": {"index": 110, "price": 90.0, "valid_intersection": True},
            "current_index": 100,
        },
    }


class RobotControlCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "paper.sqlite3"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _set_state(self, *, mode, recovery_status, reason=None):
        store = SQLiteStore.open(self.db_path)
        try:
            runtime = store.get_robot_runtime_state(ACCOUNT_ID)
            if runtime is None:
                runtime = store.initialize_robot_runtime_state(ACCOUNT_ID, updated_at_ms=1000)
            return store.update_robot_runtime_state(
                ACCOUNT_ID, mode=mode, recovery_status=recovery_status, reason=reason,
                expected_version=runtime.version, updated_at_ms=1001,
            )
        finally:
            store.close()

    def _open_candidate(self, *, candidate_id="candidate-open"):
        store = SQLiteStore.open(self.db_path)
        try:
            candidate, _ = store.create_robot_candidate(
                candidate_id=candidate_id,
                trading_account_id=ACCOUNT_ID,
                symbol=Symbol("TESTUSDT"),
                status="APPROVED",
                signal_snapshot=_snapshot(),
                approved_at_ms=1000,
                updated_at_ms=1001,
            )
            store.create_robot_trade(
                trade_id=f"trade-{candidate_id}",
                trading_account_id=ACCOUNT_ID,
                candidate_id=candidate.candidate_id,
                symbol=Symbol("TESTUSDT"),
                direction="LONG",
                pattern="Falling Wedge",
                source_timeframe="1",
                signal_time_ms=10,
                entry_time_ms=20,
                entry_path="MARKET",
                actual_wv=Decimal("1"),
                average_entry=Decimal("100"),
                stop_price=Decimal("98"),
                take_price=Decimal("103"),
                entry_quantity=Decimal("1"),
                entry_position_version=1,
                created_at_ms=1002,
            )
        finally:
            store.close()

    def _read_state(self):
        store = SQLiteStore.open(self.db_path)
        try:
            return store.get_robot_runtime_state(ACCOUNT_ID)
        finally:
            store.close()

    # -- start_robot --------------------------------------------------

    def test_start_robot_from_never_initialized_reaches_running_ready(self):
        result = start_robot(database_path=self.db_path, clock_ms=lambda: 2000)
        self.assertEqual(result.mode, "ROBOT_RUNNING")
        self.assertEqual(result.recovery_status, "READY")

    def test_start_robot_from_stopped_stopped_reaches_running_ready(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        result = start_robot(database_path=self.db_path, clock_ms=lambda: 2000)
        self.assertEqual(result.mode, "ROBOT_RUNNING")
        self.assertEqual(result.recovery_status, "READY")

    def test_start_robot_rejected_from_stopped_reconciliation_required(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            start_robot(database_path=self.db_path, clock_ms=lambda: 2000)
        self.assertEqual(self._read_state().recovery_status, "RECONCILIATION_REQUIRED")

    def test_start_robot_rejected_from_running_ready(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            start_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    def test_start_robot_rejected_from_running_paused(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        with self.assertRaises(RobotControlRejected):
            start_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    # -- pause_robot --------------------------------------------------

    @staticmethod
    def _clean_synchronize_post(url, payload):
        return {
            "ok": True, "cancelled_order_ids": [], "finalized_candidate_ids": [],
            "terminalized_candidate_ids": [], "still_pending_protection": [],
            "unresolved_candidate_ids": [],
        }

    def _unresolved_synchronize_post(self, url, payload):
        return {
            "ok": True, "cancelled_order_ids": [], "finalized_candidate_ids": [],
            "terminalized_candidate_ids": [], "still_pending_protection": [],
            "unresolved_candidate_ids": ["candidate-1"],
        }

    def _still_pending_protection_synchronize_post(self, url, payload):
        return {
            "ok": True, "cancelled_order_ids": [], "finalized_candidate_ids": [],
            "terminalized_candidate_ids": [], "still_pending_protection": ["candidate-1"],
            "unresolved_candidate_ids": [],
        }

    @staticmethod
    def _rejecting_synchronize_post(url, payload):
        raise RobotControlRejected(f"PAPER backend rejected synchronize_pending_entries: {{}}")

    def test_pause_robot_from_running_ready_reaches_paused(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        result = pause_robot(
            database_path=self.db_path, clock_ms=lambda: 2000,
            http_post=self._clean_synchronize_post,
        )
        self.assertEqual(result.mode, "ROBOT_RUNNING")
        self.assertEqual(result.recovery_status, "PAUSED")

    def test_pause_robot_does_not_affect_open_position(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        self._open_candidate()
        pause_robot(
            database_path=self.db_path, clock_ms=lambda: 2000,
            http_post=self._clean_synchronize_post,
        )
        store = SQLiteStore.open(self.db_path)
        try:
            candidate = store.get_robot_candidate("candidate-open")
        finally:
            store.close()
        self.assertEqual(candidate.status, "OPEN")

    def test_pause_robot_synchronously_cancels_pending_entries_before_reporting_success(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return self._clean_synchronize_post(url, payload)

        result = pause_robot(database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post)
        self.assertEqual(result.recovery_status, "PAUSED")
        self.assertEqual(len(calls), 1)
        url, payload = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8765/api/robot/synchronize-pending-entries")
        self.assertEqual(payload, {})

    def test_pause_robot_escalates_and_rejects_when_cancellation_unresolved(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._unresolved_synchronize_post,
            )
        # Fail-closed: escalated to RECONCILIATION_REQUIRED, never silently
        # left reporting a clean PAUSED success.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_pause_robot_escalates_and_rejects_when_backend_unreachable(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")

        def unreachable(url, payload):
            raise ConnectionError("backend not running")

        with self.assertRaises(RobotControlRejected):
            pause_robot(database_path=self.db_path, clock_ms=lambda: 2000, http_post=unreachable)
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_pause_robot_escalates_and_rejects_when_protection_unproven(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._still_pending_protection_synchronize_post,
            )
        # A real partial fill (still_pending_protection) is already exposure
        # -- fail-closed exactly like an unresolved cancellation, never a
        # silently-clean PAUSED success over unproven protection ownership.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_pause_robot_escalates_and_rejects_when_backend_rejects_synchronization(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._rejecting_synchronize_post,
            )
        # A backend-rejected (non-200/ok=false) synchronization response
        # raises RobotControlRejected from http_post itself -- must still
        # escalate to RECONCILIATION_REQUIRED, not bypass escalation just
        # because the failure already arrives as RobotControlRejected.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_pause_robot_rejected_from_running_paused(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    def test_pause_robot_rejected_from_running_reconciliation_required(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    def test_pause_robot_rejected_from_stopped(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        with self.assertRaises(RobotControlRejected):
            pause_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    # -- resume_robot ---------------------------------------------------

    def test_resume_robot_from_running_paused_reaches_ready(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        result = resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)
        self.assertEqual(result.mode, "ROBOT_RUNNING")
        self.assertEqual(result.recovery_status, "READY")

    def test_resume_robot_does_not_affect_open_position(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        self._open_candidate()
        resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)
        store = SQLiteStore.open(self.db_path)
        try:
            candidate = store.get_robot_candidate("candidate-open")
        finally:
            store.close()
        self.assertEqual(candidate.status, "OPEN")

    def test_resume_robot_rejected_from_running_ready(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    def test_resume_robot_rejected_from_running_reconciliation_required(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    def test_resume_robot_rejected_from_stopped_stopped(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        with self.assertRaises(RobotControlRejected):
            resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    def test_resume_robot_rejected_from_stopped_reconciliation_required(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            resume_robot(database_path=self.db_path, clock_ms=lambda: 2000)

    # -- stop_robot -----------------------------------------------------

    def test_stop_robot_from_running_ready_reaches_stopped(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        result = stop_robot(
            database_path=self.db_path, clock_ms=lambda: 2000,
            http_post=self._clean_synchronize_post,
        )
        self.assertEqual(result.mode, "ROBOT_STOPPED")
        self.assertEqual(result.recovery_status, "ROBOT_STOPPED")

    def test_stop_robot_from_running_paused_reaches_stopped(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        result = stop_robot(
            database_path=self.db_path, clock_ms=lambda: 2000,
            http_post=self._clean_synchronize_post,
        )
        self.assertEqual(result.mode, "ROBOT_STOPPED")
        self.assertEqual(result.recovery_status, "ROBOT_STOPPED")

    def test_stop_robot_synchronously_terminalizes_pending_entries_before_reporting_success(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return self._clean_synchronize_post(url, payload)

        result = stop_robot(database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post)
        self.assertEqual(result.mode, "ROBOT_STOPPED")
        self.assertEqual(len(calls), 1)
        url, payload = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8765/api/robot/synchronize-pending-entries")

    def test_stop_robot_escalates_and_rejects_when_cancellation_unresolved(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._unresolved_synchronize_post,
            )
        # Fail-closed: escalated to (ROBOT_STOPPED, RECONCILIATION_REQUIRED)
        # -- durable mode already committed to ROBOT_STOPPED stays that way,
        # never silently asserting pending intent is fully gone.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_STOPPED")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_stop_robot_escalates_and_rejects_when_backend_unreachable(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")

        def unreachable(url, payload):
            raise ConnectionError("backend not running")

        with self.assertRaises(RobotControlRejected):
            stop_robot(database_path=self.db_path, clock_ms=lambda: 2000, http_post=unreachable)
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_STOPPED")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_interrupted_stop_completion_uses_exact_epoch_and_no_http_replay(self):
        store = SQLiteStore.open(self.db_path)
        try:
            store.initialize_robot_autopilot_state(ACCOUNT_ID, updated_at_ms=900)
            store.initialize_scanner_runtime_state(ACCOUNT_ID, updated_at_ms=900)
        finally:
            store.close()
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        posts = []

        def timeout(url, payload):
            posts.append((url, payload))
            raise RobotControlRejected("Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): Read timed out. (read timeout=15.0)")

        with self.assertRaises(RobotControlRejected):
            stop_robot(database_path=self.db_path, clock_ms=lambda: 2000, http_post=timeout)
        failed = self._read_state()
        epoch = (failed.mode, failed.recovery_status, failed.reason,
                 failed.version, failed.updated_at_ms)
        self.assertEqual(failed.reason, "stop_robot could not confirm pending Robot entries were reconciled (PAPER backend rejected synchronize-pending-entries at http://127.0.0.1:8765/api/robot/synchronize-pending-entries): Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): Read timed out. (read timeout=15.0)")
        completed = complete_interrupted_stop_after_sync_failure(
            expected_epoch=epoch, database_path=self.db_path, clock_ms=lambda: 3000,
        )
        self.assertEqual((completed.mode, completed.recovery_status, completed.reason),
                         ("ROBOT_STOPPED", "ROBOT_STOPPED", None))
        self.assertEqual(len(posts), 1)

    def test_interrupted_stop_completion_rejects_state_drift_and_active_owner(self):
        for defect in ("state_drift", "active_owner"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "paper.sqlite3"
                store = SQLiteStore.open(path)
                try:
                    store.initialize_robot_autopilot_state(ACCOUNT_ID, updated_at_ms=900)
                    store.initialize_scanner_runtime_state(ACCOUNT_ID, updated_at_ms=900)
                    runtime = store.initialize_robot_runtime_state(ACCOUNT_ID, updated_at_ms=1000)
                    store.update_robot_runtime_state(
                        ACCOUNT_ID, mode="ROBOT_RUNNING", recovery_status="READY", reason=None,
                        expected_version=runtime.version, updated_at_ms=1001,
                    )
                finally:
                    store.close()
                with self.assertRaises(RobotControlRejected):
                    stop_robot(
                        database_path=path, clock_ms=lambda: 2000,
                        http_post=lambda *_a: (_ for _ in ()).throw(RobotControlRejected(
                            "Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): Read timed out. (read timeout=15.0)")),
                    )
                store = SQLiteStore.open(path)
                try:
                    failed = store.get_robot_runtime_state(ACCOUNT_ID)
                    epoch = (failed.mode, failed.recovery_status, failed.reason,
                             failed.version, failed.updated_at_ms)
                    if defect == "state_drift":
                        store.update_robot_runtime_state(
                            ACCOUNT_ID, mode=failed.mode,
                            recovery_status=failed.recovery_status, reason=failed.reason,
                            expected_version=failed.version, updated_at_ms=failed.updated_at_ms + 1,
                        )
                    else:
                        candidate, _ = store.create_robot_candidate(
                            candidate_id="late-owner", trading_account_id=ACCOUNT_ID,
                            symbol=Symbol("LATEUSDT"), status="APPROVED",
                            signal_snapshot={**_snapshot(), "symbol": "LATEUSDT"},
                            approved_at_ms=2100, updated_at_ms=2100,
                        )
                        store.create_robot_trade(
                            trade_id="late-trade", trading_account_id=ACCOUNT_ID,
                            candidate_id=candidate.candidate_id, symbol=Symbol("LATEUSDT"),
                            direction="LONG", pattern="Falling Wedge", source_timeframe="1",
                            signal_time_ms=2100, entry_time_ms=2100, entry_path="MARKET",
                            actual_wv=Decimal("1"), average_entry=Decimal("1"),
                            stop_price=Decimal("0.9"), take_price=Decimal("1.1"),
                            entry_quantity=Decimal("1"), entry_position_version=1,
                            created_at_ms=2100,
                        )
                finally:
                    store.close()
                with self.assertRaises(RobotControlRejected):
                    complete_interrupted_stop_after_sync_failure(
                        expected_epoch=epoch, database_path=path, clock_ms=lambda: 3000,
                    )

    def test_stop_robot_escalates_and_rejects_when_protection_unproven(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._still_pending_protection_synchronize_post,
            )
        # Durable mode already committed to ROBOT_STOPPED stays that way,
        # but a real partial fill left unproven-protected escalates to
        # RECONCILIATION_REQUIRED rather than reporting a clean STOP.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_STOPPED")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_stop_robot_escalates_and_rejects_when_backend_rejects_synchronization(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=self._rejecting_synchronize_post,
            )
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_STOPPED")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_stop_robot_rejected_when_position_open_from_ready(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        self._open_candidate()
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "READY")

    def test_stop_robot_rejected_when_position_open_from_paused(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        self._open_candidate()
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "PAUSED")

    def test_stop_robot_rejects_flat_orphan_trade_without_mutating_runtime(self):
        # APPROVED is not OPEN candidate ownership, but the durable Robot
        # trade remains OPEN; net Flat must not allow monolithic safe-stop.
        for mode in ("READY", "PAUSED"):
            with self.subTest(mode=mode):
                self._set_state(mode="ROBOT_RUNNING", recovery_status=mode)
                if mode == "READY":
                    self._open_candidate(candidate_id="stale-flat-trade")
                with self.assertRaisesRegex(RobotControlRejected, "OPEN Robot trades remain"):
                    stop_robot(
                        database_path=self.db_path, clock_ms=lambda: 2000,
                        http_post=lambda url, payload: self.fail("must not reach backend"),
                    )
                state = self._read_state()
                self.assertEqual((state.mode, state.recovery_status), ("ROBOT_RUNNING", mode))

    def test_stop_robot_rejected_from_reconciliation_required(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    def test_stop_robot_rejected_from_stopped(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        with self.assertRaises(RobotControlRejected):
            stop_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    # -- close_all_now ---------------------------------------------------

    def test_close_all_now_from_running_ready_posts_to_backend(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return {"ok": True, "results": []}

        result = close_all_now(
            database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
        )
        self.assertEqual(result, {"ok": True, "results": []})
        self.assertEqual(len(calls), 1)
        url, payload = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8765/api/robot/close-all-now")
        self.assertIn("client_action_id", payload)

    def test_close_all_explicit_id_is_stable_across_redelivery(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        sent = []
        for timestamp in (2000, 9999):
            close_all_now(
                database_path=self.db_path, clock_ms=lambda: timestamp,
                client_action_id="robot-close-all-cb-fixed",
                http_post=lambda url, payload: sent.append((url, payload)) or {"ok": True},
            )
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(
            sent[0][1]["client_action_id"],
            "robot-close-all-cb-fixed",
        )

    def test_close_all_default_id_remains_time_derived(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        sent = []
        close_all_now(
            database_path=self.db_path, clock_ms=lambda: 2345,
            http_post=lambda url, payload: sent.append(payload) or {"ok": True},
        )
        self.assertEqual(sent[0], {"client_action_id": "robot-close-all-2345"})

    def test_close_all_explicit_action_id_must_be_valid(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaisesRegex(ValueError, "client_action_id"):
            close_all_now(
                database_path=self.db_path, clock_ms=lambda: 2000,
                client_action_id="bad" + chr(10) + "newline",
                http_post=lambda url, payload: self.fail("must not reach backend"),
            )

    def test_close_all_now_from_running_paused_posts_to_backend(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        result = close_all_now(
            database_path=self.db_path, clock_ms=lambda: 2000,
            http_post=lambda url, payload: {"ok": True, "results": []},
        )
        self.assertEqual(result, {"ok": True, "results": []})

    def test_close_all_now_uses_custom_backend_url(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        calls = []
        close_all_now(
            database_path=self.db_path, clock_ms=lambda: 2000,
            backend_url="http://127.0.0.1:9999",
            http_post=lambda url, payload: calls.append(url) or {"ok": True},
        )
        self.assertEqual(calls, ["http://127.0.0.1:9999/api/robot/close-all-now"])

    def test_close_all_now_rejected_from_stopped(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        with self.assertRaises(RobotControlRejected):
            close_all_now(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    def test_close_all_now_rejected_from_reconciliation_required(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaises(RobotControlRejected):
            close_all_now(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )

    def test_close_all_now_wraps_backend_unreachable_as_rejected(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")

        def unreachable(url, payload):
            raise ConnectionError("backend not running")

        with self.assertRaisesRegex(RobotControlRejected, "could not reach the PAPER backend"):
            close_all_now(database_path=self.db_path, clock_ms=lambda: 2000, http_post=unreachable)

    def test_close_all_now_propagates_backend_rejection(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")

        def rejecting(url, payload):
            raise RobotControlRejected("PAPER backend rejected close_all_now: {'ok': False}")

        with self.assertRaises(RobotControlRejected):
            close_all_now(database_path=self.db_path, clock_ms=lambda: 2000, http_post=rejecting)

    # -- reconcile_robot ------------------------------------------------

    def test_reconcile_robot_only_from_running_required_posts_to_backend(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return {
                "ok": True, "success": True, "mode": "ROBOT_RUNNING",
                "recovery_status": "PAUSED", "reason": None,
            }

        result = reconcile_robot(
            database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
        )
        self.assertTrue(result["success"])
        self.assertEqual(calls, [("http://127.0.0.1:8765/api/robot/reconcile", {})])

    def test_reconcile_robot_rejected_from_every_other_control_state(self):
        for mode, status in (
            ("ROBOT_RUNNING", "READY"),
            ("ROBOT_RUNNING", "PAUSED"),
            ("ROBOT_STOPPED", "ROBOT_STOPPED"),
            ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED"),
        ):
            self._set_state(mode=mode, recovery_status=status)
            with self.assertRaises(RobotControlRejected):
                reconcile_robot(
                    database_path=self.db_path, clock_ms=lambda: 2000,
                    http_post=lambda url, payload: self.fail("must not reach backend"),
                )

    def test_reconcile_robot_wraps_backend_unreachable(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")

        def unreachable(url, payload):
            raise ConnectionError("backend down")

        with self.assertRaisesRegex(RobotControlRejected, "could not reach the PAPER backend"):
            reconcile_robot(
                database_path=self.db_path, clock_ms=lambda: 2000, http_post=unreachable,
            )

    def test_reconcile_robot_rejects_incomplete_backend_result(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        with self.assertRaisesRegex(RobotControlRejected, "evidence incomplete"):
            reconcile_robot(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: {
                    "ok": False, "success": False, "reason": "evidence incomplete",
                },
            )

    # -- request_maintenance_reconciliation ------------------------------

    def test_request_maintenance_reconciliation_from_paused_transitions_then_delegates(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        calls = []

        def fake_post(url, payload):
            # By the time reconcile_robot() posts, our own PAUSED ->
            # RECONCILIATION_REQUIRED transition must already be durably
            # committed -- this is the delegation contract, not just a
            # same-process illusion.
            mid_flight = self._read_state()
            calls.append((url, payload, mid_flight.mode, mid_flight.recovery_status))
            return {
                "ok": True, "success": True, "mode": "ROBOT_RUNNING",
                "recovery_status": "PAUSED", "reason": None,
            }

        result = request_maintenance_reconciliation(
            database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
        )
        self.assertTrue(result["success"])
        self.assertEqual(len(calls), 1)
        url, payload, mid_mode, mid_recovery = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8765/api/robot/reconcile")
        self.assertEqual(payload, {})
        self.assertEqual(mid_mode, "ROBOT_RUNNING")
        self.assertEqual(mid_recovery, "RECONCILIATION_REQUIRED")

    def test_request_maintenance_reconciliation_rejected_from_ready(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="READY")
        with self.assertRaises(RobotControlRejected):
            request_maintenance_reconciliation(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )
        # Never opens admission by transitioning away from READY as a
        # side effect of a rejected maintenance request.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "READY")

    def test_request_maintenance_reconciliation_rejected_from_stopped(self):
        self._set_state(mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED")
        with self.assertRaises(RobotControlRejected):
            request_maintenance_reconciliation(
                database_path=self.db_path, clock_ms=lambda: 2000,
                http_post=lambda url, payload: self.fail("must not reach the backend"),
            )
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_STOPPED")
        self.assertEqual(state.recovery_status, "ROBOT_STOPPED")

    def test_request_maintenance_reconciliation_retries_from_reconciliation_required(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="RECONCILIATION_REQUIRED")
        before = self._read_state()
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return {
                "ok": True, "success": True, "mode": "ROBOT_RUNNING",
                "recovery_status": "PAUSED", "reason": None,
            }

        result = request_maintenance_reconciliation(
            database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
        )
        self.assertTrue(result["success"])
        self.assertEqual(len(calls), 1)
        # A retry from an already-in-progress RECONCILIATION_REQUIRED must
        # delegate directly -- no redundant transition, no version bump.
        state = self._read_state()
        self.assertEqual(state.version, before.version)
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    def test_request_maintenance_reconciliation_fails_closed_on_concurrent_update(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            self.fail("must not reach reconcile_robot after a failed transition")

        with patch.object(
            SQLiteStore, "update_robot_runtime_state",
            side_effect=ConcurrentUpdate("Robot runtime state changed or timestamp regressed"),
        ):
            with self.assertRaises(ConcurrentUpdate):
                request_maintenance_reconciliation(
                    database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
                )
        self.assertEqual(calls, [])
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "PAUSED")

    def test_request_maintenance_reconciliation_flat_stale_trade_stays_unresolved(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            # Mirrors the real backend's response for a flat position whose
            # robot_trade ledger row is still open with no attributable
            # protection-obligation evidence to close it from (the 0GUSDT
            # shape) -- reconcile_robot() must never invent an exit fact.
            return {
                "ok": False, "success": False, "mode": "ROBOT_RUNNING",
                "recovery_status": "RECONCILIATION_REQUIRED",
                "reason": "reconcile_robot cannot prove Robot ownership/protection for: "
                "trade-flat-stale-orphan",
                "unresolved_trade_ids": ["trade-flat-stale-orphan"],
                "unresolved_candidate_ids": [], "closed_trade_ids": [],
            }

        with self.assertRaises(RobotControlRejected):
            request_maintenance_reconciliation(
                database_path=self.db_path, clock_ms=lambda: 2000, http_post=fake_post,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "http://127.0.0.1:8765/api/robot/reconcile")
        # Fail closed: durable state stays RECONCILIATION_REQUIRED, and
        # nothing in this application layer touches the ledger row itself.
        state = self._read_state()
        self.assertEqual(state.mode, "ROBOT_RUNNING")
        self.assertEqual(state.recovery_status, "RECONCILIATION_REQUIRED")

    # -- get_robot_runtime_status ---------------------------------------

    def test_get_robot_runtime_status_returns_none_when_never_initialized(self):
        self.assertIsNone(get_robot_runtime_status(database_path=self.db_path))

    def test_get_robot_runtime_status_reflects_live_state_without_transition(self):
        self._set_state(mode="ROBOT_RUNNING", recovery_status="PAUSED")
        status = get_robot_runtime_status(database_path=self.db_path)
        self.assertEqual(status.mode, "ROBOT_RUNNING")
        self.assertEqual(status.recovery_status, "PAUSED")
        # A second read is side-effect-free (no version bump).
        again = get_robot_runtime_status(database_path=self.db_path)
        self.assertEqual(again.version, status.version)


if __name__ == "__main__":
    unittest.main()
