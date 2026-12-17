from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, call

from tools import windows_interrupted_stop as recovery


class WindowsInterruptedStopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "local-paper-state"
        self.state.mkdir()
        self.db = self.state / "paper_runtime.sqlite3"
        self.db.touch()
        self.done = (*recovery.STOPPED, 12, recovery.EPOCH[4] + 1)

    def _mock(self, name, **kwargs):
        fixture = patch.object(recovery, name, **kwargs)
        mocked = fixture.start()
        self.addCleanup(fixture.stop)
        return mocked

    def _scenario(self):
        self._mock("_host_root", return_value=self.root)
        frozen = self._mock("_frozen")
        complete = self._mock("complete_interrupted_stop_after_sync_failure", return_value=SimpleNamespace(
            mode=self.done[0], recovery_status=self.done[1], reason=self.done[2], version=self.done[3],
            updated_at_ms=self.done[4]))
        stop = self._mock("_graceful_stop")
        self._mock("probe_listener_pids", return_value=())
        return frozen, complete, stop

    def test_preflight_has_no_mutation_or_receipt(self):
        frozen, complete, stop = self._scenario()
        self.assertIn("PREFLIGHT_PROVEN", recovery.recover())
        frozen.assert_called_once_with(self.root, self.db, recovery.EPOCH)
        complete.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(list(self.state.iterdir()), [self.db])

    def test_success_is_exactly_one_canonical_completion_and_two_graceful_stops(self):
        frozen, complete, stop = self._scenario()
        def assert_receipt(*args, **kwargs):
            self.assertTrue(recovery._receipt_path(self.state, "invoked").is_file())
            return complete.return_value
        complete.side_effect = assert_receipt
        self.assertIn("STOP_CONTINUATION_COMPLETE", recovery.recover(execute=True))
        complete.assert_called_once_with(expected_epoch=recovery.EPOCH, database_path=self.db)
        self.assertEqual(stop.call_args_list, [call(self.root, recovery.BACKEND), call(self.root, recovery.TELEGRAM)])
        self.assertEqual(len(frozen.call_args_list), 3)
        for phase in recovery.PHASES:
            self.assertTrue(recovery._receipt_path(self.state, phase).is_file())
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "no replay"):
            recovery.recover(execute=True)
        self.assertEqual(complete.call_count, 1)
        self.assertEqual(stop.call_count, 2)

    def test_failed_preflight_creates_no_receipt_and_does_not_mutate(self):
        frozen, complete, stop = self._scenario()
        frozen.side_effect = recovery.RecoveryBlocked("proof")
        with self.assertRaises(recovery.RecoveryBlocked):
            recovery.recover(execute=True)
        complete.assert_not_called()
        stop.assert_not_called()
        self.assertFalse(any(self.state.glob(recovery.JOURNAL_PREFIX + "*")))

    def test_drift_after_intent_blocks_completion_and_replay(self):
        frozen, complete, stop = self._scenario()
        frozen.side_effect = [None, recovery.RecoveryBlocked("epoch changed")]
        with self.assertRaises(recovery.RecoveryBlocked):
            recovery.recover(execute=True)
        complete.assert_not_called()
        stop.assert_not_called()
        self.assertTrue(recovery._receipt_path(self.state, "invoked").exists())
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "no replay"):
            recovery.recover(execute=True)

    def test_unknown_completion_never_shuts_down_or_replays(self):
        _, complete, stop = self._scenario()
        complete.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            recovery.recover(execute=True)
        stop.assert_not_called()
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "no replay"):
            recovery.recover(execute=True)
        self.assertEqual(complete.call_count, 1)

    def test_unknown_backend_shutdown_never_shuts_telegram_or_replays(self):
        _, complete, stop = self._scenario()
        stop.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            recovery.recover(execute=True)
        stop.assert_called_once_with(self.root, recovery.BACKEND)
        self.assertTrue(recovery._receipt_path(self.state, "stop-completed").exists())
        self.assertFalse(recovery._receipt_path(self.state, "backend-exited").exists())
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "no replay"):
            recovery.recover(execute=True)
        self.assertEqual(complete.call_count, 1)

    def test_existing_empty_or_conflicting_receipt_blocks(self):
        _, complete, stop = self._scenario()
        recovery._receipt_path(self.state, "invoked").touch()
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "no replay"):
            recovery.recover(execute=True)
        complete.assert_not_called()
        stop.assert_not_called()

    def test_receipt_is_exclusive_never_overwritten(self):
        recovery._record(self.state, "invoked", recovery.EPOCH)
        path = recovery._receipt_path(self.state, "invoked")
        before = path.read_bytes()
        with self.assertRaises(FileExistsError):
            recovery._record(self.state, "invoked", self.done)
        self.assertEqual(path.read_bytes(), before)

    def test_exact_chain_and_creation_time(self):
        expected = dict(recovery.CHAINS[recovery.BACKEND])
        chain = self._mock("resolve_legacy_chain", return_value=tuple(expected))
        tokens = self._mock("_process_tokens", return_value=expected)
        recovery._chain(self.root, recovery.BACKEND)
        tokens.return_value = {**expected, next(iter(expected)): "different"}
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "creation time changed"):
            recovery._chain(self.root, recovery.BACKEND)
        chain.return_value = (1, 2, 3)
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "chain changed"):
            recovery._chain(self.root, recovery.BACKEND)

    def test_backend_identity_changes_and_nonempty_build_fail_closed(self):
        health = dict(ok=True, component="paper_backend", mode="paper", paper_live_safe=True,
                      robot_admission_ready=False, process_instance_id=recovery.INSTANCE,
                      build_sha="", database_identity=recovery.DB_ID)
        http = self._mock("_http", return_value=health)
        recovery._health(recovery.BACKEND)
        for key, value in (("build_sha", recovery.CHECKOUT), ("database_identity", "wrong"),
                           ("process_instance_id", "wrong"), ("mode", "live"),
                           ("robot_admission_ready", True), ("paper_live_safe", False)):
            with self.subTest(key=key):
                http.return_value = {**health, key: value}
                with self.assertRaises(recovery.RecoveryBlocked):
                    recovery._health(recovery.BACKEND)

    def test_frozen_proof_fails_on_any_missing_safety_evidence(self):
        self._mock("_owner_health")
        self._mock("_robot_state")
        full = self._mock("interrupted_stop_epoch", return_value=recovery.EPOCH)
        quiet = self._mock("prove_legacy_paper_quiescence")
        fields = {"ok": True, "trading_account_id": {"value": "paper"}}
        replies = {
            "/api/robot/autopilot": {**fields, "mode": "OFF"},
            "/api/scanner/status": {**fields, "mode": "SCANNER_STOPPED", "worker_quiescent": True},
            "/api/robot/protection-health": {"ok": True, "healthy": True, "covered_symbols": [],
                "armed_symbols": [], "coverage_roles": {}, "unhealthy_symbols": {}},
        }
        http = self._mock("_http", side_effect=lambda _, path: replies[path])
        recovery._frozen(self.root, self.db, recovery.EPOCH)
        quiet.assert_called_once_with(self.db)
        for path, key, value in (("/api/robot/autopilot", "mode", "PAPER_AUTO"),
                                 ("/api/scanner/status", "worker_quiescent", False),
                                 ("/api/robot/protection-health", "armed_symbols", ["SAGAUSDT"]),
                                 ("/api/robot/protection-health", "healthy", False)):
            with self.subTest(key=key):
                before = replies[path][key]
                replies[path][key] = value
                with self.assertRaises(recovery.RecoveryBlocked):
                    recovery._frozen(self.root, self.db, recovery.EPOCH)
                replies[path][key] = before
        full.return_value = None
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "full FLAT"):
            recovery._frozen(self.root, self.db, recovery.EPOCH)

    def test_shutdown_only_graceful_canonical_endpoint(self):
        owner = self._mock("_owner_health")
        http = self._mock("_http", return_value={"ok": True, "shutdown": "scheduled"})
        wait = self._mock("_wait_exited")
        recovery._graceful_stop(self.root, recovery.BACKEND)
        owner.assert_called_once_with(self.root, recovery.BACKEND)
        http.assert_called_once_with(recovery.BACKEND, "/api/runtime/shutdown", payload={"database_identity": recovery.DB_ID})
        wait.assert_called_once_with(recovery.BACKEND)
        http.return_value = {"ok": False}
        with self.assertRaises(recovery.RecoveryBlocked):
            recovery._graceful_stop(self.root, recovery.TELEGRAM)
        self.assertEqual(wait.call_count, 1)

    def test_windows_process_creation_token_actual_read_only(self):
        if recovery.os.name != "nt":
            self.skipTest("Windows process-token API only")
        pid = recovery.os.getpid()
        tokens = recovery._process_tokens((pid,))
        self.assertEqual(set(tokens), {pid})
        self.assertRegex(tokens[pid], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{7}Z$")

    def test_linux_host_rejected_without_git_or_mutation(self):
        if recovery.os.name == "nt":
            self.skipTest("Linux-only rejection check")
        git = self._mock("_git")
        with self.assertRaisesRegex(recovery.RecoveryBlocked, "Windows owner PC only"):
            recovery._host_root()
        git.assert_not_called()
