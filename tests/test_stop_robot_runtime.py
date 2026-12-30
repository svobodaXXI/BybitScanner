"""Unified owner runtime shutdown with fake HTTP, Robot state and clock; no real process."""

from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import io
import json
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
from decimal import Decimal
import subprocess
import unittest
from unittest import mock

from terminal.application.robot_control import (
    RobotControlRejected, _INTERRUPTED_STOP_SYNC_REASON,
)
import tools.legacy_runtime_process as legacy
from tools.legacy_runtime_process import LegacyOwnerUnproven, ProcessInfo, select_legacy_chain
import tools.stop_robot_runtime as shutdown
from terminal.application.robot_breakout_monitor import RobotBreakoutMonitor
from terminal.runtime.paper_runtime import PaperRuntime
from terminal.runtime.paper_http_server import PaperHttpHandler, RobotProtectionCoverageManager
from terminal.domain.models import TradingAccountId
from tools.runtime_intent import expected_database_identity

ROOT = Path(__file__).resolve().parents[1]
BACKEND = "http://127.0.0.1:8765"
TELEGRAM = "http://127.0.0.1:8766"
IDENTITY = expected_database_identity(ROOT, {})

STOPPED = ("ROBOT_STOPPED", "ROBOT_STOPPED")
READY = ("ROBOT_RUNNING", "READY")
PAUSED = ("ROBOT_RUNNING", "PAUSED")
RECON = ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")
STOPPED_REQUIRED = ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED")


class FakeRuntime:
    def __init__(self, *, robot=READY, backend=True, telegram=True):
        self.robot = robot
        self.backend_alive = backend
        self.telegram_alive = telegram
        self.backend_health = {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "database_identity": IDENTITY, "process_instance_id": "fake-paper-process",
            "build_sha": "legacy-build",
        }
        self.telegram_health = {"component": "telegram_monitoring", "status": "ready",
                                "database_identity": IDENTITY}
        self.scanner_mode = "SCANNER_RUNNING"
        self.scanner_worker_quiescent = True
        self.robot_ownership_open = True
        self.autopilot_mode = "OFF"
        self.autopilot_off_reply = (200, {
            "ok": True, "mode": "OFF", "trading_account_id": {"value": "paper"},
        })
        self.protection = {
            "ok": True, "healthy": True, "covered_symbols": [], "coverage_roles": {},
            "armed_symbols": [], "unhealthy_symbols": {},
        }
        self.retire_reply = (409, {"ok": False, "error": "durable_protection_required"})
        self.legacy_paper_blocker = "legacy durable evidence not configured"
        self.legacy_evidence_checks = 0
        self.shutdown_replies = {}
        self.reconcile_reply = (200, {"ok": True, "success": True})
        self.reconcile_state = PAUSED
        self.synchronize_reply = (
            200, {"ok": True, "unresolved_candidate_ids": [], "still_pending_protection": []},
        )
        self.robot_epoch_value = None
        self.exit_after_polls = {"telegram": 1, "backend": 1}
        self.calls = []
        self.now = 0.0

    def get(self, url, timeout):
        if url == BACKEND + "/api/health":
            if not self.backend_alive:
                raise shutdown.Unreachable("refused")
            return 200, dict(self.backend_health)
        if url == BACKEND + "/api/robot/protection-health":
            return 200, dict(self.protection)
        if url == BACKEND + "/api/scanner/status":
            return 200, {
                "ok": True, "mode": self.scanner_mode,
                "worker_quiescent": self.scanner_worker_quiescent,
            }
        if url == BACKEND + "/api/robot/autopilot":
            return 200, {
                "ok": True, "mode": self.autopilot_mode,
                "trading_account_id": {"value": "paper"},
            }
        if url == TELEGRAM + "/health":
            if not self.telegram_alive:
                raise shutdown.Unreachable("refused")
            return 200, dict(self.telegram_health)
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, payload, timeout):
        if url == BACKEND + "/api/robot/autopilot":
            self.calls.append("autopilot:off")
            assert payload == {"mode": "OFF"}
            if isinstance(self.autopilot_off_reply, Exception):
                raise self.autopilot_off_reply
            status, body = self.autopilot_off_reply
            if status == 200 and body.get("ok") is True:
                self.autopilot_mode = body.get("mode", self.autopilot_mode)
            return status, body
        if url == BACKEND + "/api/robot/reconcile":
            self.calls.append("robot:reconcile")
            assert payload == {}
            assert timeout == shutdown.MUTATION_TIMEOUT_S
            # Even a lost response may follow a committed recovery transition.
            self.robot = self.reconcile_state
            if isinstance(self.reconcile_reply, Exception):
                raise self.reconcile_reply
            return self.reconcile_reply
        if url == BACKEND + "/api/robot/synchronize-pending-entries":
            self.calls.append("robot:synchronize-pending-entries")
            assert payload == {}
            assert timeout == shutdown.MUTATION_TIMEOUT_S
            if isinstance(self.synchronize_reply, Exception):
                raise self.synchronize_reply
            status, body = self.synchronize_reply
            if (status == 200 and body.get("ok") is True
                    and isinstance(body.get("unresolved_candidate_ids"), list)
                    and not body.get("unresolved_candidate_ids")
                    and isinstance(body.get("still_pending_protection"), list)
                    and not body.get("still_pending_protection")):
                self.robot = STOPPED
            return status, body
        if url == BACKEND + "/api/scanner/stop":
            self.calls.append("scanner:stop")
            self.scanner_mode = "SCANNER_STOPPED"
            return 200, {"ok": True, "mode": "SCANNER_STOPPED"}
        if url == BACKEND + "/api/runtime/retire-entry-coverage":
            self.calls.append("protection:retire-entry-arms")
            self._check_identity(payload)
            return self.retire_reply
        if url == TELEGRAM + "/shutdown":
            self.calls.append("telegram:shutdown")
            self._check_identity(payload)
            reply = self.shutdown_replies.get("telegram", (200, {"ok": True}))
            if reply[0] == 200:
                self.telegram_alive = False
            return reply
        if url == BACKEND + "/api/runtime/shutdown":
            self.calls.append("backend:shutdown")
            self._check_identity(payload)
            reply = self.shutdown_replies.get("backend", (200, {"ok": True}))
            if reply[0] == 200:
                self.backend_alive = False
            return reply
        raise AssertionError(f"unexpected POST {url}")

    @staticmethod
    def _check_identity(payload):
        assert payload == {"database_identity": IDENTITY}, payload

    def stop_robot(self):
        self.calls.append("robot:stop")
        if self.robot not in (READY, PAUSED):
            raise RobotControlRejected("stop_robot is illegal")
        self.robot = STOPPED

    def pause_robot(self):
        self.calls.append("robot:pause")
        if self.robot != READY:
            raise RobotControlRejected("pause_robot is illegal")
        self.robot = PAUSED

    def sleep(self, seconds):
        self.now += seconds

    def probe_listener(self, host, port):
        assert host == "127.0.0.1"
        if port == 8765:
            return (700,) if self.backend_alive else ()
        if port == 8766:
            return (701,) if self.telegram_alive else ()
        raise AssertionError(f"unexpected listener probe {host}:{port}")

    legacy_chains = None

    def resolve_legacy(self, kind, host, port, root):
        self.calls.append(f"resolve:{kind}:{host}:{port}")
        chains = self.legacy_chains or {}
        if kind not in chains:
            raise LegacyOwnerUnproven("no proven owner")
        return chains[kind]

    def terminate_legacy(self, pids):
        self.calls.append(f"terminate:{list(pids)}")
        chains = self.legacy_chains or {}
        if tuple(pids) == chains.get("telegram"):
            self.telegram_alive = False
        if tuple(pids) == chains.get("backend"):
            self.backend_alive = False

    def prove_legacy_paper_quiescence(self):
        self.legacy_evidence_checks += 1
        if self.legacy_paper_blocker is not None:
            raise shutdown.SafeStopError(self.legacy_paper_blocker)

    def orchestrator(self, *, dual_orphan_handoff=None,
                     complete_interrupted_stop_fn=None, legacy_supported=True):
        return shutdown.RuntimeShutdown(
            root=ROOT, env={}, get=self.get, post=self.post,
            robot_state=lambda: self.robot,
            robot_epoch=lambda: self.robot_epoch_value,
            open_robot_ownership=lambda: self.robot_ownership_open,
            stop_robot_fn=self.stop_robot,
            pause_robot_fn=self.pause_robot,
            sleep=self.sleep, monotonic=lambda: self.now,
            legacy_resolver=self.resolve_legacy, listener_probe=self.probe_listener,
            legacy_terminator=self.terminate_legacy,
            legacy_paper_quiescence=self.prove_legacy_paper_quiescence,
            legacy_paper_guard=lambda: nullcontext(), legacy_supported=legacy_supported,
            complete_interrupted_stop_fn=complete_interrupted_stop_fn,
            dual_orphan_handoff=dual_orphan_handoff,
        )


class FullShutdownTests(unittest.TestCase):
    def test_interrupted_stop_continuation_never_replays_robot_or_sync_post(self):
        runtime = FakeRuntime(robot=STOPPED_REQUIRED)
        build_sha = "b" * 40
        runtime.backend_health.update({"build_sha": build_sha, "paper_live_safe": True})
        runtime.scanner_mode = "SCANNER_STOPPED"
        runtime.robot_ownership_open = False
        runtime.legacy_paper_blocker = None
        epoch = (*STOPPED_REQUIRED,
                 "stop_robot could not reach synchronize-pending-entries", 41, 1000)
        finalized = []

        def finish(actual):
            self.assertEqual(actual, epoch)
            finalized.append(actual)
            runtime.robot = STOPPED

        owner = runtime.orchestrator(
            complete_interrupted_stop_fn=finish, legacy_supported=False,
        )
        instance = owner.require_interrupted_stop_resume_ready(build_sha, epoch)
        result = owner.continue_interrupted_stop_after_sync_failure(
            build_sha, instance, epoch,
        )
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(finalized, [epoch])
        self.assertEqual(runtime.calls, ["backend:shutdown", "telegram:shutdown"])

    def test_interrupted_stop_state_drift_blocks_before_completion(self):
        runtime = FakeRuntime(robot=STOPPED)
        build_sha = "b" * 40
        runtime.backend_health.update({"build_sha": build_sha, "paper_live_safe": True})
        runtime.scanner_mode = "SCANNER_STOPPED"
        runtime.robot_ownership_open = False
        runtime.legacy_paper_blocker = None
        epoch = (*STOPPED_REQUIRED, "lost sync", 41, 1000)
        finalizer = mock.Mock()
        result = runtime.orchestrator(
            complete_interrupted_stop_fn=finalizer, legacy_supported=False,
        ).continue_interrupted_stop_after_sync_failure(
            build_sha, "fake-paper-process", epoch,
        )
        self.assertFalse(result.ok)
        finalizer.assert_not_called()
        self.assertEqual(runtime.calls, [])

    def test_all_freezes_autopilot_before_scanner_and_robot(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.autopilot_mode, "OFF")
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])
        self.assertIn("autopilot:off", result.steps)

    def test_unproven_autopilot_account_blocks_stop_before_any_mutation(self):
        for account in ({"value": "live"}, None, {"value": "PAPER"}):
            with self.subTest(account=account):
                runtime = FakeRuntime(robot=READY)
                runtime.autopilot_mode = "OFF"
                get = runtime.get

                def foreign_account(url, timeout):
                    status, body = get(url, timeout)
                    if url == BACKEND + "/api/robot/autopilot":
                        body["trading_account_id"] = account
                    return status, body

                runtime.get = foreign_account
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertIn("Autopilot state unproven", result.message)
                self.assertEqual(runtime.calls, [])
                self.assertEqual(runtime.scanner_mode, "SCANNER_RUNNING")
                self.assertEqual(runtime.robot, READY)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_autopilot_off_ack_requires_paper_owner_before_scanner_stop(self):
        for account in ({"value": "live"}, None):
            with self.subTest(account=account):
                runtime = FakeRuntime(robot=READY)
                runtime.autopilot_mode = "PAPER_AUTO"
                runtime.autopilot_off_reply = (200, {
                    "ok": True, "mode": "OFF", "trading_account_id": account,
                })
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertIn("Autopilot OFF rejected or unconfirmed", result.message)
                self.assertEqual(runtime.calls, ["autopilot:off"])
                self.assertEqual(runtime.scanner_mode, "SCANNER_RUNNING")
                self.assertEqual(runtime.robot, READY)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_autopilot_account_drift_after_scanner_blocks_robot_shutdown(self):
        runtime = FakeRuntime(robot=READY)
        get = runtime.get

        def changed_account(url, timeout):
            status, body = get(url, timeout)
            if (url == BACKEND + "/api/robot/autopilot"
                    and runtime.scanner_mode == "SCANNER_STOPPED"):
                body["trading_account_id"] = {"value": "live"}
            return status, body

        runtime.get = changed_account
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Autopilot OFF post-Scanner state unproven", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_all_does_not_stop_scanner_or_protection_on_rejected_autopilot_off(self):
        for reply in ((409, {"ok": False, "error": "rejected"}),
                      RuntimeError("unknown dispatch outcome")):
            with self.subTest(reply=reply):
                runtime = FakeRuntime(robot=READY)
                runtime.autopilot_mode = "PAPER_AUTO"
                runtime.autopilot_off_reply = reply
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls, ["autopilot:off"])
                self.assertTrue(runtime.backend_alive)
                self.assertEqual(runtime.scanner_mode, "SCANNER_RUNNING")
                self.assertEqual(runtime.robot, READY)

    def test_full_stop_waits_for_scanner_child_before_robot_or_backend(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_worker_quiescent = False
        original_sleep = runtime.sleep
        observed_robot = []

        def finish_child_after_two_polls(seconds):
            observed_robot.append(runtime.robot)
            original_sleep(seconds)
            if runtime.now >= 1.0:
                runtime.scanner_worker_quiescent = True

        runtime.sleep = finish_child_after_two_polls
        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(len(observed_robot), 2)
        self.assertTrue(all(state == READY for state in observed_robot))
        self.assertEqual(runtime.calls, [
            "scanner:stop", "robot:stop", "backend:shutdown",
            "telegram:shutdown",
        ])

    def test_unsettled_scanner_child_blocks_robot_and_backend_shutdown(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_worker_quiescent = False

        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("child is still active", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_malformed_scanner_worker_evidence_blocks_shutdown(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_worker_quiescent = None

        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("worker quiescence evidence is malformed", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_scanner_ack_without_stopped_postcondition_keeps_robot_and_backend(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        original_post = runtime.post

        def premature_ack(url, payload, timeout):
            if url == BACKEND + "/api/scanner/stop":
                runtime.calls.append("scanner:stop")
                # Backend acknowledged a request, but the Scanner is still
                # running: no Robot, protection, backend or Telegram shutdown.
                return 200, {"ok": True, "mode": "SCANNER_STOPPED"}
            return original_post(url, payload, timeout)

        runtime.post = premature_ack
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Scanner is not proven STOPPED", result.message)
        self.assertEqual(runtime.calls, ["autopilot:off", "scanner:stop"])
        self.assertEqual(runtime.scanner_mode, "SCANNER_RUNNING")
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_autopilot_reenabled_during_scanner_stop_blocks_robot_shutdown(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        original_post = runtime.post

        def reenable_after_scanner_stop(url, payload, timeout):
            result = original_post(url, payload, timeout)
            if url == BACKEND + "/api/scanner/stop":
                runtime.autopilot_mode = "PAPER_AUTO"
            return result

        runtime.post = reenable_after_scanner_stop
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Autopilot OFF post-Scanner state unproven", result.message)
        self.assertEqual(runtime.calls, ["autopilot:off", "scanner:stop"])
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_scanner_reactivated_after_stop_blocks_before_robot_mutation(self):
        runtime = FakeRuntime(robot=READY)
        original_get = runtime.get

        def scanner_restarted_during_autopilot_reproof(url, timeout):
            if (url == BACKEND + "/api/robot/autopilot"
                    and runtime.scanner_mode == "SCANNER_STOPPED"):
                # Scanner STOP has already been acknowledged; an independent
                # owner starts it again before the Robot boundary.
                runtime.scanner_mode = "SCANNER_RUNNING"
            return original_get(url, timeout)

        runtime.get = scanner_restarted_during_autopilot_reproof
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Scanner is not proven STOPPED", result.message)
        self.assertEqual(runtime.robot, READY)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_ingress_reactivation_after_robot_stop_blocks_backend_shutdown(self):
        for changed in ("scanner", "autopilot"):
            with self.subTest(changed=changed):
                runtime = FakeRuntime(robot=READY)
                original_get = runtime.get
                seen_protection = False

                def drift_after_robot_stop(url, timeout):
                    nonlocal seen_protection
                    if url == BACKEND + "/api/robot/protection-health" and not seen_protection:
                        seen_protection = True
                        if changed == "scanner":
                            runtime.scanner_mode = "SCANNER_RUNNING"
                        else:
                            runtime.autopilot_mode = "PAPER_AUTO"
                    return original_get(url, timeout)

                runtime.get = drift_after_robot_stop
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertTrue(seen_protection)
                self.assertEqual(runtime.robot, STOPPED)
                self.assertEqual(runtime.calls, ["scanner:stop", "robot:stop"])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                self.assertNotIn("backend:shutdown", runtime.calls)
                self.assertNotIn("telegram:shutdown", runtime.calls)

    def test_scanner_only_does_not_change_autopilot(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        result = runtime.orchestrator().run("scanner")
        self.assertTrue(result.ok)
        self.assertEqual(runtime.autopilot_mode, "PAPER_AUTO")
        self.assertEqual(runtime.calls, ["scanner:stop"])

    def test_full_stop_accepts_canonically_paused_scanner(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_mode = "SCANNER_PAUSED"
        runtime.autopilot_mode = "PAPER_AUTO"

        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])
        self.assertEqual(runtime.scanner_mode, "SCANNER_STOPPED")
        self.assertEqual(runtime.autopilot_mode, "OFF")
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_scanner_scope_accepts_canonically_paused_scanner(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_mode = "SCANNER_PAUSED"
        runtime.autopilot_mode = "PAPER_AUTO"

        result = runtime.orchestrator().run("scanner")

        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.scanner_mode, "SCANNER_STOPPED")
        self.assertEqual(runtime.robot, READY)
        self.assertEqual(runtime.autopilot_mode, "PAPER_AUTO")
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_partial_stop_skips_already_stopped_scanner(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_mode = "SCANNER_STOPPED"
        runtime.autopilot_mode = "PAPER_AUTO"

        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "autopilot:off", "robot:stop", "backend:shutdown", "telegram:shutdown",
        ])
        self.assertNotIn("scanner:stop", result.steps)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_scanner_only_is_noop_when_already_stopped(self):
        runtime = FakeRuntime(robot=READY)
        runtime.scanner_mode = "SCANNER_STOPPED"
        runtime.autopilot_mode = "PAPER_AUTO"

        result = runtime.orchestrator().run("scanner")

        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.calls, [])
        self.assertEqual(runtime.robot, READY)
        self.assertEqual(runtime.autopilot_mode, "PAPER_AUTO")
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_unproven_scanner_phase_blocks_before_stop_or_robot_mutation(self):
        for value in ("SCANNER_STARTING", "", None):
            with self.subTest(mode=value):
                runtime = FakeRuntime(robot=READY)
                runtime.scanner_mode = value

                result = runtime.orchestrator().run("all")

                self.assertFalse(result.ok)
                self.assertIn("Scanner is not in a legal stoppable state", result.message)
                self.assertEqual(runtime.calls, [])
                self.assertEqual(runtime.robot, READY)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_scanner_only_reactivation_blocks_false_stopped_success(self):
        runtime = FakeRuntime(robot=READY)
        owner = runtime.orchestrator()

        def concurrent_restart():
            # Scanner STOP has already returned when the Robot state is read.
            runtime.scanner_mode = "SCANNER_RUNNING"
            return READY

        owner._robot_state = concurrent_restart
        result = owner.run("scanner")
        self.assertFalse(result.ok)
        self.assertIn("Scanner is not proven STOPPED", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_scanner_only_protected_runtime_rechecks_before_success(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.protection["covered_symbols"] = ["BTCUSDT"]
        original_get = runtime.get

        def concurrent_restart_during_protection_read(url, timeout):
            if url == BACKEND + "/api/robot/protection-health":
                runtime.scanner_mode = "SCANNER_RUNNING"
            return original_get(url, timeout)

        runtime.get = concurrent_restart_during_protection_read
        result = runtime.orchestrator().run("scanner")
        self.assertFalse(result.ok)
        self.assertIn("Scanner is not proven STOPPED", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_full_stop_orders_scanner_robot_telegram_backend(self):
        for robot in (READY, PAUSED):
            with self.subTest(robot=robot):
                runtime = FakeRuntime(robot=robot)
                result = runtime.orchestrator().run("all")
                self.assertTrue(result.ok, result.message)
                self.assertTrue(result.runtime_stopped)
                self.assertEqual(runtime.calls, [
                    "scanner:stop", "robot:stop", "backend:shutdown", "telegram:shutdown",
                ])
                self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_already_stopped_robot_is_not_stopped_again(self):
        runtime = FakeRuntime(robot=STOPPED)
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok)
        self.assertEqual(runtime.calls, ["scanner:stop", "backend:shutdown", "telegram:shutdown"])

    def test_absent_processes_with_stopped_robot_are_idempotent_success(self):
        for robot in (STOPPED, None):
            with self.subTest(robot=robot):
                runtime = FakeRuntime(robot=robot, backend=False, telegram=False)
                result = runtime.orchestrator().run("all")
                self.assertTrue(result.ok)
                self.assertEqual(runtime.calls, [])

    def test_absent_backend_with_live_telegram_shuts_telegram_only(self):
        runtime = FakeRuntime(robot=STOPPED, backend=False)
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok)
        self.assertEqual(runtime.calls, ["telegram:shutdown"])

    def test_unreachable_health_with_live_backend_listener_is_never_absent(self):
        runtime = LegacyEntryCoverageBridgeTests.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 63, "high_watermark": 64},
        })
        original_get = runtime.get
        health_calls = 0

        def delayed_health(url, timeout):
            nonlocal health_calls
            if url == BACKEND + "/api/health":
                health_calls += 1
                if health_calls == 1:
                    raise shutdown.Unreachable("owner queue timeout")
            return original_get(url, timeout)

        runtime.get = delayed_health
        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(health_calls, 2)
        self.assertIn("resolve:backend:127.0.0.1:8765", runtime.calls)
        self.assertIn("backend:legacy-starvation-terminate", result.steps)
        self.assertFalse(runtime.backend_alive)

    def test_unreachable_health_with_unowned_live_listener_blocks_false_absence(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.legacy_chains = {}
        original_get = runtime.get

        def dead_health(url, timeout):
            if url == BACKEND + "/api/health":
                raise shutdown.Unreachable("timeout")
            return original_get(url, timeout)

        runtime.get = dead_health
        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("listener is alive but exact ownership cannot be proven", result.message)
        self.assertTrue(runtime.backend_alive)

    def test_release_reprobes_transient_initial_health_before_sealing_stop(self):
        runtime = FakeRuntime(robot=READY)
        original_get = runtime.get
        attempts = 0

        def transient_health(url, timeout):
            nonlocal attempts
            if url == BACKEND + "/api/health":
                attempts += 1
                if attempts == 1:
                    raise shutdown.Unreachable("initial timeout")
            return original_get(url, timeout)

        runtime.get = transient_health
        result = runtime.orchestrator().run(
            "all", before_mutation=lambda: runtime.calls.append("STOP_INTENT") or True,
        )
        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.calls, [
            "resolve:backend:127.0.0.1:8765", "STOP_INTENT",
            "scanner:stop", "robot:stop", "backend:shutdown", "telegram:shutdown",
        ])

    def test_release_unproven_initial_health_does_not_seal_or_mutate(self):
        runtime = FakeRuntime(robot=READY)
        original_get = runtime.get
        attempts = 0

        def unavailable_health(url, timeout):
            nonlocal attempts
            if url == BACKEND + "/api/health":
                attempts += 1
                raise shutdown.Unreachable("timeout")
            return original_get(url, timeout)

        runtime.get = unavailable_health
        seal = mock.Mock(return_value=True)
        result = runtime.orchestrator().run("all", before_mutation=seal)
        self.assertFalse(result.ok)
        self.assertEqual(attempts, 2)
        seal.assert_not_called()
        self.assertEqual(runtime.calls, ["resolve:backend:127.0.0.1:8765"] * 2)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_release_absent_backend_with_active_robot_never_seals_stop(self):
        for state in (READY, RECON):
            with self.subTest(state=state):
                runtime = FakeRuntime(robot=state, backend=False)
                seal = mock.Mock(return_value=True)
                result = runtime.orchestrator().run("all", before_mutation=seal)
                self.assertFalse(result.ok)
                self.assertIn("PAPER backend is unavailable to stop it", result.message)
                seal.assert_not_called()
                self.assertEqual(runtime.calls, [])
                self.assertTrue(runtime.telegram_alive)

    def test_release_identity_mismatch_and_unsealed_intent_never_mutate(self):
        for wrong_identity in (True, False):
            with self.subTest(wrong_identity=wrong_identity):
                runtime = FakeRuntime(robot=READY)
                if wrong_identity:
                    runtime.backend_health["database_identity"] = "foreign"
                seal = mock.Mock(return_value=False)
                result = runtime.orchestrator().run("all", before_mutation=seal)
                self.assertFalse(result.ok)
                self.assertEqual(seal.call_count, 0 if wrong_identity else 1)
                self.assertEqual(runtime.calls, [])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_release_initial_autopilot_read_failure_leaves_intent_unsealed(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        original_get = runtime.get
        unavailable = True

        def get(url, timeout):
            if unavailable and url == BACKEND + "/api/robot/autopilot":
                raise shutdown.Unreachable("read timeout")
            return original_get(url, timeout)

        runtime.get = get
        seal = mock.Mock(side_effect=lambda: runtime.calls.append("STOP_INTENT") or True)
        result = runtime.orchestrator().run("all", before_mutation=seal)
        self.assertFalse(result.ok)
        self.assertIn("Autopilot state unavailable", result.message)
        seal.assert_not_called()
        self.assertEqual(runtime.calls, [])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

        unavailable = False
        result = runtime.orchestrator().run("all", before_mutation=seal)
        self.assertTrue(result.ok, result.message)
        seal.assert_called_once()
        self.assertEqual(runtime.calls, [
            "STOP_INTENT", "autopilot:off", "scanner:stop", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])

    def test_release_autopilot_off_observation_is_revalidated_after_seal(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "OFF"

        def seal():
            runtime.calls.append("STOP_INTENT")
            runtime.autopilot_mode = "PAPER_AUTO"
            return True

        result = runtime.orchestrator().run("all", before_mutation=seal)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.calls, [
            "STOP_INTENT", "autopilot:off", "scanner:stop", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])

    def test_release_autopilot_postcheck_read_failure_retains_sealed_intent(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        original_get = runtime.get

        def get(url, timeout):
            if url == BACKEND + "/api/robot/autopilot" and "autopilot:off" in runtime.calls:
                raise shutdown.Unreachable("postcheck timeout")
            return original_get(url, timeout)

        runtime.get = get
        seal = mock.Mock(side_effect=lambda: runtime.calls.append("STOP_INTENT") or True)
        result = runtime.orchestrator().run("all", before_mutation=seal)
        self.assertFalse(result.ok)
        seal.assert_called_once()
        self.assertEqual(runtime.calls, ["STOP_INTENT", "autopilot:off"])
        self.assertEqual(runtime.autopilot_mode, "OFF")
        self.assertEqual(runtime.scanner_mode, "SCANNER_RUNNING")
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_release_unknown_first_mutation_is_not_retried(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        runtime.autopilot_off_reply = OSError("lost response")
        result = runtime.orchestrator().run(
            "all", before_mutation=lambda: runtime.calls.append("STOP_INTENT") or True,
        )
        self.assertFalse(result.ok)
        self.assertEqual(runtime.calls, ["STOP_INTENT", "autopilot:off"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_robot_needing_backend_authority_keeps_runtime_alive(self):
        for robot in (("ROBOT_STOPPED", "RECONCILIATION_REQUIRED"), ("ROBOT_WEIRD", "X")):
            with self.subTest(robot=robot):
                runtime = FakeRuntime(robot=robot)
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls, ["scanner:stop"])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_open_trade_stop_refusal_pauses_admission_and_keeps_protection(self):
        runtime = FakeRuntime(robot=READY)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while OPEN Robot trades remain: jasmy-orphan"
        ))
        runtime.protection["covered_symbols"] = ["JASMYUSDT"]
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Robot PAUSED with OPEN trade", result.message)
        self.assertEqual(runtime.robot, PAUSED)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:pause"])
        self.assertEqual(result.steps, ("scanner:stop", "robot:pause"))
        self.assertEqual(runtime.protection["covered_symbols"], ["JASMYUSDT"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_ready_orphans_can_reach_only_explicit_handoff_after_paused_drain(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while OPEN Robot trades remain: JASMY,FLOW"
        ))
        observed = []

        def guarded_handoff():
            observed.append("one-proven-handoff")
            self.assertEqual(runtime.robot, PAUSED)
            self.assertEqual(runtime.scanner_mode, "SCANNER_STOPPED")
            self.assertEqual(runtime.autopilot_mode, "OFF")
            self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
            runtime.backend_alive = False
            return "INTERRUPT_EXIT_OBSERVED: backend exit; restart not performed"

        result = runtime.orchestrator(
            dual_orphan_handoff=guarded_handoff,
        ).run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(observed, ["one-proven-handoff"])
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:pause", "telegram:shutdown",
        ])
        self.assertEqual(result.steps, (
            "autopilot:off", "scanner:stop", "robot:pause",
            "backend:dual-orphan-handoff", "telegram:shutdown",
        ))

    def test_ready_orphans_failed_proof_never_stop_backend_or_telegram(self):
        runtime = FakeRuntime(robot=READY)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while OPEN Robot trades remain: JASMY,FLOW"
        ))
        attempts = []

        def blocked_proof():
            attempts.append("proof")
            raise RuntimeError("unexpected_active_robot_candidate")

        result = runtime.orchestrator(
            dual_orphan_handoff=blocked_proof,
        ).run("all")
        self.assertFalse(result.ok)
        self.assertFalse(result.runtime_stopped)
        self.assertIn("unexpected_active_robot_candidate", result.message)
        self.assertEqual(attempts, ["proof"])
        self.assertEqual(runtime.robot, PAUSED)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:pause"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_open_trade_natural_drain_resumes_same_full_stop_without_market(self):
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        original_stop = runtime.stop_robot
        original_sleep = runtime.sleep
        rejected_once = False

        def stop_after_proven_drain():
            nonlocal rejected_once
            if not rejected_once:
                rejected_once = True
                raise RobotControlRejected(
                    "stop_robot is rejected while OPEN Robot trades remain: trade-1"
                )
            self.assertFalse(runtime.robot_ownership_open)
            original_stop()

        def natural_stop_take_drain(seconds):
            original_sleep(seconds)
            runtime.robot_ownership_open = False

        runtime.stop_robot = stop_after_proven_drain
        runtime.sleep = natural_stop_take_drain
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:pause", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])

    def test_mixed_robot_and_nonrobot_exposure_drain_before_single_shutdown(self):
        """One P0 freeze drains both owners while protection stays available."""
        runtime = FakeRuntime(robot=READY)
        runtime.autopilot_mode = "PAPER_AUTO"
        runtime.protection.update({
            "covered_symbols": ["ROBOTUSDT", "MANUALUSDT"],
            "coverage_roles": {"ROBOTUSDT": "EXPOSURE", "MANUALUSDT": "EXPOSURE"},
        })
        canonical_stop = runtime.stop_robot
        canonical_sleep = runtime.sleep
        phases = []

        def stop_after_robot_drain():
            if runtime.robot_ownership_open:
                raise RobotControlRejected(
                    "stop_robot is rejected while OPEN Robot trades remain: robot-1"
                )
            self.assertEqual(runtime.autopilot_mode, "OFF")
            self.assertEqual(runtime.scanner_mode, "SCANNER_STOPPED")
            canonical_stop()

        def settle_protected_exposure(seconds):
            canonical_sleep(seconds)
            self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
            self.assertNotIn("backend:shutdown", runtime.calls)
            self.assertEqual(runtime.autopilot_mode, "OFF")
            if runtime.robot_ownership_open:
                phases.append("robot-stop-take")
                runtime.robot_ownership_open = False
                runtime.protection.update({
                    "covered_symbols": ["MANUALUSDT"],
                    "coverage_roles": {"MANUALUSDT": "EXPOSURE"},
                })
            else:
                phases.append("manual-stop-take")
                self.assertEqual(runtime.robot, STOPPED)
                runtime.protection.update({
                    "covered_symbols": [], "coverage_roles": {},
                })

        runtime.stop_robot = stop_after_robot_drain
        runtime.sleep = settle_protected_exposure
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(phases, ["robot-stop-take", "manual-stop-take"])
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:pause", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_partial_stop_retries_natural_drain_from_paused_without_repausing(self):
        runtime = FakeRuntime(robot=READY)
        canonical_stop = runtime.stop_robot
        canonical_sleep = runtime.sleep

        def reject_until_natural_exit():
            if runtime.robot_ownership_open:
                raise RobotControlRejected(
                    "stop_robot is rejected while OPEN Robot trades remain: trade-1"
                )
            canonical_stop()

        runtime.stop_robot = reject_until_natural_exit
        first = runtime.orchestrator().run("all")
        self.assertFalse(first.ok)
        self.assertIn("natural drain incomplete", first.message)
        self.assertEqual(runtime.robot, PAUSED)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:pause"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

        def natural_take_exit(seconds):
            canonical_sleep(seconds)
            runtime.robot_ownership_open = False

        runtime.sleep = natural_take_exit
        second = runtime.orchestrator().run("all")
        self.assertTrue(second.ok, second.message)
        self.assertTrue(second.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "scanner:stop", "robot:pause", "robot:stop",
            "backend:shutdown", "telegram:shutdown",
        ])

    def test_known_drain_continuation_only_completes_remaining_frozen_phases(self):
        runtime = FakeRuntime(robot=PAUSED)
        runtime.scanner_mode = "SCANNER_STOPPED"
        runtime.robot_ownership_open = False
        runtime.backend_health.update({"build_sha": "b" * 40, "paper_live_safe": True})
        result = runtime.orchestrator().continue_known_natural_drain("b" * 40)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "robot:stop", "backend:shutdown", "telegram:shutdown",
        ])
        self.assertEqual(runtime.robot, STOPPED)

    def test_unsealed_stopped_continuation_only_final_endpoints(self):
        for drift in (None, "instance", "robot", "scanner", "auto", "coverage",
                      "durable", "refused", "missing_endpoint"):
            with self.subTest(drift=drift):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.scanner_mode = "SCANNER_STOPPED"
                runtime.robot_ownership_open = False
                runtime.legacy_paper_blocker = None
                runtime.backend_health.update({"build_sha": "b" * 40, "paper_live_safe": True})
                if drift == "instance":
                    runtime.backend_health["process_instance_id"] = "replacement"
                elif drift == "robot":
                    runtime.robot = PAUSED
                elif drift == "scanner":
                    runtime.scanner_mode = "SCANNER_RUNNING"
                elif drift == "auto":
                    runtime.autopilot_mode = "PAPER_AUTO"
                elif drift == "coverage":
                    runtime.protection["armed_symbols"] = ["XUSDT"]
                elif drift == "durable":
                    runtime.legacy_paper_blocker = "unresolved durable obligation"
                elif drift == "refused":
                    runtime.shutdown_replies["backend"] = (503, {"ok": False, "error": "runtime_shutdown_unavailable"})
                elif drift == "missing_endpoint":
                    runtime.shutdown_replies["backend"] = (404, {})
                owner = runtime.orchestrator()
                owner._legacy_supported = False
                result = owner.continue_known_unsealed_shutdown("b" * 40, "fake-paper-process")
                if drift is None:
                    self.assertTrue(result.ok, result.message)
                    self.assertTrue(result.runtime_stopped)
                    self.assertEqual(runtime.calls, ["backend:shutdown", "telegram:shutdown"])
                else:
                    self.assertFalse(result.ok)
                    self.assertFalse(result.runtime_stopped)
                    self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                    self.assertEqual(runtime.calls, ["backend:shutdown"]
                                     if drift in ("refused", "missing_endpoint") else [])

    def test_known_drain_continuation_refuses_open_or_changed_ownership(self):
        for state, ownership_open, protected in (
            (PAUSED, True, False),
            (READY, False, False),
            (STOPPED, False, False),
            (PAUSED, False, True),
        ):
            with self.subTest(state=state, open=ownership_open, protected=protected):
                runtime = FakeRuntime(robot=state)
                runtime.scanner_mode = "SCANNER_STOPPED"
                runtime.robot_ownership_open = ownership_open
                runtime.backend_health.update({"build_sha": "b" * 40, "paper_live_safe": True})
                if protected:
                    runtime.protection.update({
                        "covered_symbols": ["XUSDT"],
                        "coverage_roles": {"XUSDT": "EXPOSURE"},
                    })
                result = runtime.orchestrator().continue_known_natural_drain("b" * 40)
                self.assertFalse(result.ok)
                self.assertFalse(result.runtime_stopped)
                self.assertEqual(runtime.calls, [])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_known_drain_continuation_requires_frozen_ingress_and_identity(self):
        for drift in ("scanner", "autopilot", "backend", "build_sha", "live"):
            with self.subTest(drift=drift):
                runtime = FakeRuntime(robot=PAUSED)
                runtime.scanner_mode = "SCANNER_STOPPED"
                runtime.robot_ownership_open = False
                if drift == "scanner":
                    runtime.scanner_mode = "SCANNER_RUNNING"
                elif drift == "autopilot":
                    runtime.autopilot_mode = "PAPER_AUTO"
                elif drift == "backend":
                    runtime.backend_health["database_identity"] = "foreign"
                runtime.backend_health.update({
                    "build_sha": "c" * 40 if drift == "build_sha" else "b" * 40,
                    "paper_live_safe": drift != "live",
                })
                result = runtime.orchestrator().continue_known_natural_drain("b" * 40)
                self.assertFalse(result.ok)
                self.assertFalse(result.runtime_stopped)
                self.assertEqual(runtime.calls, [])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_paused_open_trade_timeout_never_repauses_or_stops_backend(self):
        runtime = FakeRuntime(robot=PAUSED)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while OPEN Robot trades remain: trade-1"
        ))
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("natural drain incomplete", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.robot, PAUSED)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_durable_robot_ownership_read_is_account_scoped_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.sqlite3"
            db = sqlite3.connect(path)
            try:
                db.executescript("""
                    CREATE TABLE robot_trades (
                        trading_account_id TEXT, exit_time_ms INTEGER);
                    CREATE TABLE robot_candidates (
                        trading_account_id TEXT, status TEXT);
                    INSERT INTO robot_candidates VALUES ('other', 'OPEN');
                """)
                self.assertFalse(shutdown.read_open_robot_ownership(path))
                db.execute(
                    "INSERT INTO robot_candidates VALUES ('paper', 'UNEXPECTED')"
                )
                db.commit()
                self.assertTrue(shutdown.read_open_robot_ownership(path))
                db.execute("DELETE FROM robot_candidates WHERE trading_account_id='paper'")
                db.execute("INSERT INTO robot_trades VALUES ('paper', NULL)")
                db.commit()
                self.assertTrue(shutdown.read_open_robot_ownership(path))
                db.execute("UPDATE robot_trades SET exit_time_ms=10")
                db.commit()
                self.assertFalse(shutdown.read_open_robot_ownership(path))
            finally:
                db.close()

    def test_open_trade_natural_drain_still_blocks_if_ingress_reactivates(self):
        runtime = FakeRuntime(robot=READY)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while OPEN Robot trades remain: trade-1"
        ))
        original_sleep = runtime.sleep

        def reenable_during_drain(seconds):
            original_sleep(seconds)
            runtime.autopilot_mode = "PAPER_AUTO"

        runtime.sleep = reenable_during_drain
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Autopilot OFF", result.message)
        self.assertEqual(runtime.robot, PAUSED)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:pause"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_open_trade_pause_sync_failure_keeps_backend_alive(self):
        runtime = FakeRuntime(robot=READY)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected(
            "stop_robot is rejected while a Robot-owned position is open; call pause_robot()"
        ))
        runtime.pause_robot = mock.Mock(side_effect=RobotControlRejected(
            "pending entries unresolved; escalated to RECONCILIATION_REQUIRED"
        ))
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("pending entries unresolved", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_unrelated_stop_refusal_cannot_trigger_pause(self):
        runtime = FakeRuntime(robot=READY)
        runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected("owner mismatch"))
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("owner mismatch", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertEqual(runtime.robot, READY)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_nonrobot_protected_exposure_naturally_drains_in_same_stop(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.protection.update({
            "covered_symbols": ["MANUALUSDT"],
            "coverage_roles": {"MANUALUSDT": "EXPOSURE"},
        })
        original_sleep = runtime.sleep

        def natural_take(seconds):
            original_sleep(seconds)
            runtime.protection.update({
                "covered_symbols": [], "coverage_roles": {},
            })

        runtime.sleep = natural_take
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "scanner:stop", "backend:shutdown", "telegram:shutdown",
        ])
        self.assertGreater(runtime.now, 0)

    def test_nonrobot_protected_exposure_timeout_never_retires_or_stops(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.protection.update({
            "covered_symbols": ["MANUALUSDT"],
            "coverage_roles": {"MANUALUSDT": "EXPOSURE"},
        })
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("backend retained for STOP/TAKE", result.message)
        self.assertGreaterEqual(runtime.now, shutdown.NATURAL_ROBOT_DRAIN_WAIT_S)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_nonrobot_drain_reactivation_blocks_backend_shutdown(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.protection.update({
            "covered_symbols": ["MANUALUSDT"],
            "coverage_roles": {"MANUALUSDT": "EXPOSURE"},
        })
        original_sleep = runtime.sleep

        def competing_admission(seconds):
            original_sleep(seconds)
            runtime.autopilot_mode = "PAPER_AUTO"

        runtime.sleep = competing_admission
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("Autopilot OFF", result.message)
        self.assertEqual(runtime.calls, ["scanner:stop"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_missing_or_malformed_armed_symbols_cannot_prove_quiescence(self):
        # A missing field must never be interpreted as an empty protection
        # list before the owner-side shutdown proof is reached.
        for value in ("missing", None, {}, "", False):
            with self.subTest(value=value):
                runtime = FakeRuntime(robot=STOPPED)
                if value == "missing":
                    del runtime.protection["armed_symbols"]
                else:
                    runtime.protection["armed_symbols"] = value
                self.assertFalse(runtime.orchestrator()._protection_quiescent())
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertNotIn("backend:shutdown", runtime.calls)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_contradictory_protection_roles_or_failed_health_never_shutdown(self):
        # A malformed/untrusted health reply must not certify quiescence just
        # because its two summary lists are empty. The role map is independent
        # protection ownership evidence.
        for field, value in (
            ("coverage_roles", {"JASMYUSDT": "EXPOSURE"}),
            ("coverage_roles", {"BBUSDT": "ENTRY_PENDING"}),
            ("coverage_roles", None),
            ("coverage_roles", []),
            ("ok", False),
            ("ok", None),
        ):
            with self.subTest(field=field, value=value):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.protection[field] = value
                self.assertFalse(runtime.orchestrator()._protection_quiescent())
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.runtime_stopped)
                self.assertNotIn("backend:shutdown", runtime.calls)
                self.assertNotIn("telegram:shutdown", runtime.calls)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)


    def test_active_protection_coverage_keeps_runtime_alive(self):
        runtime = FakeRuntime(robot=READY)
        runtime.protection["covered_symbols"] = ["BTCUSDT"]
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:stop", "protection:retire-entry-arms"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_missing_armed_symbols_never_proves_protection_quiescent(self):
        # An incomplete healthy snapshot is not evidence that no ENTRY arms
        # remain. Check both full shutdown and Scanner-only behavior.
        for scope in ("all", "scanner"):
            with self.subTest(scope=scope):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.protection.pop("armed_symbols")
                result = runtime.orchestrator().run(scope)
                self.assertFalse(result.runtime_stopped)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                self.assertNotIn("backend:shutdown", runtime.calls)
                self.assertNotIn("telegram:shutdown", runtime.calls)
                if scope == "all":
                    self.assertFalse(result.ok)
                    self.assertIn("protection:retire-entry-arms", runtime.calls)
                else:
                    self.assertTrue(result.ok)
                    self.assertIn("protection coverage keeps the runtime alive", result.message)

    def test_robot_running_with_absent_backend_is_blocked_without_shutdown(self):
        runtime = FakeRuntime(robot=READY, backend=False)
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertEqual(runtime.calls, [])
        self.assertTrue(runtime.telegram_alive)


class ReconciliationShutdownTests(unittest.TestCase):
    def test_reconcile_then_canonical_stop_then_protection_then_shutdown(self):
        runtime = FakeRuntime(robot=RECON)
        original_get = runtime.get

        def get(url, timeout):
            if url == BACKEND + "/api/robot/protection-health":
                self.assertEqual(runtime.robot, STOPPED)
                runtime.calls.append("protection:quiescent")
            return original_get(url, timeout)

        runtime.get = get
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, [
            "scanner:stop", "robot:reconcile", "robot:stop", "protection:quiescent",
            "backend:shutdown", "telegram:shutdown",
        ])
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_confirmed_required_rejection_uses_single_explicit_protected_handoff(self):
        runtime = FakeRuntime(robot=RECON)
        runtime.reconcile_state = RECON
        runtime.autopilot_mode = "PAPER_AUTO"
        runtime.reconcile_reply = (
            409, {"ok": False, "success": False,
                  "recovery_status": "RECONCILIATION_REQUIRED"},
        )
        called = []

        def protected_handoff():
            self.assertEqual(runtime.scanner_mode, "SCANNER_STOPPED")
            self.assertEqual(runtime.autopilot_mode, "OFF")
            self.assertEqual(runtime.robot, RECON)
            self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
            called.append("handoff")
            runtime.backend_alive = False
            return "INTERRUPT_EXIT_OBSERVED: backend exit; restart not performed"

        result = runtime.orchestrator(dual_orphan_handoff=protected_handoff).run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(called, ["handoff"])
        self.assertEqual(runtime.calls, [
            "autopilot:off", "scanner:stop", "robot:reconcile", "telegram:shutdown",
        ])
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_unapproved_reconcile_rejection_never_uses_exceptional_handoff(self):
        runtime = FakeRuntime(robot=RECON)
        runtime.reconcile_reply = (
            409, {"ok": False, "success": False,
                  "recovery_status": "RECONCILIATION_REQUIRED"},
        )
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:reconcile"])

    def test_unknown_reconcile_outcome_never_triggers_dual_handoff(self):
        for reply in (
            TimeoutError("unknown"),
            (503, {"ok": False, "error": "robot_reconcile_unavailable"}),
            (409, {"ok": False, "error": "illegal_transition"}),
        ):
            with self.subTest(reply=reply):
                runtime = FakeRuntime(robot=RECON)
                runtime.reconcile_reply = reply
                called = []
                result = runtime.orchestrator(
                    dual_orphan_handoff=lambda: called.append("unsafe"),
                ).run("all")
                self.assertFalse(result.ok)
                self.assertEqual(called, [])
                self.assertEqual(runtime.calls, ["scanner:stop", "robot:reconcile"])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_dual_handoff_unknown_exit_or_robot_state_drift_remains_blocked(self):
        for result_text, changed_state in (
            ("OUTCOME_UNKNOWN: single SIGINT sent, do not retry or deploy", RECON),
            ("INTERRUPT_EXIT_OBSERVED: backend exit; restart not performed", READY),
        ):
            with self.subTest(result_text=result_text, state=changed_state):
                runtime = FakeRuntime(robot=RECON)
                runtime.reconcile_reply = (
                    409, {"ok": False, "success": False,
                          "recovery_status": "RECONCILIATION_REQUIRED"},
                )
                runtime.reconcile_state = changed_state
                called = []
                result = runtime.orchestrator(
                    dual_orphan_handoff=lambda: called.append("handoff") or result_text,
                ).run("all")
                self.assertFalse(result.ok)
                self.assertFalse(result.runtime_stopped)
                self.assertEqual(called, [] if changed_state != RECON else ["handoff"])
                self.assertNotIn("telegram:shutdown", runtime.calls)

    def test_unresolved_or_failed_reconcile_keeps_runtime_alive(self):
        for reply, state in (
            ((409, {"ok": False, "success": False}), RECON),
            ((503, {"ok": False, "error": "robot_reconcile_unavailable"}), RECON),
            ((200, {"ok": True, "success": False}), RECON),
            ((200, {"ok": True, "success": True}), RECON),
            ((200, {"ok": True, "success": True}), STOPPED),
            ((200, {"ok": True, "success": True}), None),
        ):
            with self.subTest(reply=reply, state=state):
                runtime = FakeRuntime(robot=RECON)
                runtime.reconcile_reply, runtime.reconcile_state = reply, state
                self.assert_blocked_after_one_reconcile(runtime)

    def test_ambiguous_reconcile_is_not_retried_even_if_state_became_paused(self):
        for reply in (TimeoutError("timed out"), ConnectionError("lost response"),
                      (200, None), (200, {"ok": True}),
                      (200, {"ok": False, "success": True})):
            with self.subTest(reply=reply):
                runtime = FakeRuntime(robot=RECON)
                runtime.reconcile_reply = reply
                result = self.assert_blocked_after_one_reconcile(runtime)
                self.assertIn("not retried", result.message)

    def assert_blocked_after_one_reconcile(self, runtime):
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertFalse(result.runtime_stopped)
        self.assertEqual(runtime.calls, ["scanner:stop", "robot:reconcile"])
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
        self.assertIn("runtime kept alive", result.message)
        return result

    def test_recovered_robot_still_requires_normal_stop_and_protection_gates(self):
        for gate in ("stop", "protection"):
            with self.subTest(gate=gate):
                runtime = FakeRuntime(robot=RECON)
                if gate == "stop":
                    runtime.stop_robot = mock.Mock(side_effect=RobotControlRejected("open position"))
                else:
                    runtime.protection["covered_symbols"] = ["BTCUSDT"]
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls.count("robot:reconcile"), 1)
                self.assertFalse(any(c.startswith(("resolve", "terminate")) for c in runtime.calls))
                self.assertNotIn("telegram:shutdown", runtime.calls)
                self.assertNotIn("backend:shutdown", runtime.calls)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)


class ShutdownArmFixture:
    """Real manager + HTTP handler + orchestrator; fake owner/hub, no runtime threads/network."""
    path = "/api/runtime/retire-entry-coverage"

    def __init__(self, robot=STOPPED):
        self.runtime = FakeRuntime(robot=robot)
        self.durable = {}
        self.store = mock.Mock()
        self.store.get_robot_autopilot_state.return_value = SimpleNamespace(mode="OFF")
        self.store.load_active_robot_candidate_states.return_value = ()
        self.store.load_active_paper_limits.return_value = ()
        self.store.load_open_position_projections.return_value = ()
        self.monitor = RobotBreakoutMonitor(
            lambda: self.store, TradingAccountId("paper"),
            get_closed_candle=lambda symbol: None, action_executor=mock.Mock(),
            tick_size_provider=lambda symbol: Decimal("0.01"), clock_ms=lambda: 1,
        )
        self.owner = SimpleNamespace(
            store=self.store, _robot_breakout_monitor=self.monitor,
            live_limit_acceptance_diagnostics=lambda: {"database_identity": IDENTITY},
            robot_runtime_state=lambda: SimpleNamespace(
                mode=self.runtime.robot[0], recovery_status=self.runtime.robot[1]),
            scanner_status=lambda: SimpleNamespace(mode="SCANNER_STOPPED"),
            robot_protection_coverage_symbols=lambda: tuple(self.durable),
            robot_protection_coverage_roles=lambda: dict(self.durable),
        )
        self.owner.robot_shutdown_idle_guard = lambda: PaperRuntime.robot_shutdown_idle_guard(self.owner)
        self.serialized = SimpleNamespace(call=lambda operation: operation(self.owner))
        self.hub = mock.Mock()
        self.hub.subscribe.side_effect = lambda symbol: mock.Mock(symbol=symbol)
        self.manager = RobotProtectionCoverageManager(self.hub, self.serialized)
        self.manager.arm_entry_coverage("AKEUSDT")
        self.manager.arm_entry_coverage("BLASTUSDT")
        original_get, original_post = self.runtime.get, self.runtime.post

        def get(url, timeout):
            if url == BACKEND + "/api/robot/protection-health":
                # The public HTTP handler supplies ok; manager.health()
                # alone is an internal fragment, not an API response.
                return 200, json.loads(json.dumps({"ok": True, **self.manager.health()}))
            return original_get(url, timeout)

        def post(url, payload, timeout):
            if url == BACKEND + self.path:
                self.runtime.calls.append("protection:retire-entry-arms")
                return self.request(payload)
            return original_post(url, payload, timeout)

        self.runtime.get, self.runtime.post = get, post

    def request(self, payload=None):
        payload = {"database_identity": IDENTITY} if payload is None else payload
        handler = object.__new__(PaperHttpHandler)
        handler.path = self.path
        handler.server = SimpleNamespace(robot_protection_coverage=self.manager)
        raw = json.dumps(payload).encode()
        handler.headers = {"Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        replies = []
        handler._json_response = lambda status, body: replies.append((status, json.loads(json.dumps(body))))
        handler.do_POST()
        return replies[0]


class BackendShutdownRefusalReasonTests(unittest.TestCase):
    def test_empty_internal_tuple_coverage_allows_shutdown(self):
        # health() returns tuples; only the public JSON projection uses lists.
        for covered, armed, expected_status in (
            ((), (), 200), ([], [], 200), (("BTCUSDT",), (), 409),
        ):
            with self.subTest(covered=covered, armed=armed):
                owner = SimpleNamespace(
                    live_limit_acceptance_diagnostics=lambda: {"database_identity": IDENTITY},
                    robot_runtime_state=lambda: SimpleNamespace(
                        mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED",
                    ),
                    scanner_status=lambda: SimpleNamespace(mode="SCANNER_STOPPED"),
                    scanner_worker_quiescent=lambda: True,
                    paper_shutdown_blocker=lambda: None,
                )
                runtime = SimpleNamespace(
                    call=lambda operation: operation(owner), seal_shutdown=mock.Mock(),
                )
                coverage = SimpleNamespace(
                    health=lambda: {
                        "healthy": True, "covered_symbols": covered,
                        "armed_symbols": armed,
                        "coverage_roles": {} if not covered else {"BTCUSDT": "EXPOSURE"},
                        "unhealthy_symbols": {},
                    },
                    shutdown_idle_guard=lambda: nullcontext(),
                )
                handler = object.__new__(PaperHttpHandler)
                handler.path = "/api/runtime/shutdown"
                handler.server = SimpleNamespace(
                    runtime=runtime, robot_protection_coverage=coverage,
                    shutdown=lambda: None,
                )
                handler._payload = lambda *_args: {"database_identity": IDENTITY}
                replies = []
                handler._json_response = lambda status, body: replies.append((status, body))
                with mock.patch("terminal.runtime.paper_http_server.threading.Thread") as thread:
                    handler.do_POST()
                self.assertEqual([status for status, _ in replies], [expected_status])
                if expected_status == 200:
                    runtime.seal_shutdown.assert_called_once_with()
                    thread.return_value.start.assert_called_once_with()
                else:
                    runtime.seal_shutdown.assert_not_called()
                    thread.assert_not_called()

    def test_preserves_durable_blocker_without_sealing_backend(self):
        for reason in ("active_robot_candidate", "unfinished_or_unknown_command"):
            with self.subTest(reason=reason):
                owner = SimpleNamespace(
                    live_limit_acceptance_diagnostics=lambda: {"database_identity": IDENTITY},
                    robot_runtime_state=lambda: SimpleNamespace(
                        mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED",
                    ),
                    scanner_status=lambda: SimpleNamespace(mode="SCANNER_STOPPED"),
                    scanner_worker_quiescent=lambda: True,
                    paper_shutdown_blocker=lambda: reason,
                )
                runtime = SimpleNamespace(
                    call=lambda operation: operation(owner),
                    seal_shutdown=mock.Mock(),
                )
                coverage = SimpleNamespace(
                    health=lambda: {
                        "healthy": True, "covered_symbols": [],
                        "armed_symbols": [], "coverage_roles": {},
                        "unhealthy_symbols": {},
                    },
                    shutdown_idle_guard=lambda: nullcontext(),
                )
                handler = object.__new__(PaperHttpHandler)
                handler.path = "/api/runtime/shutdown"
                handler.server = SimpleNamespace(
                    runtime=runtime, robot_protection_coverage=coverage,
                )
                handler._payload = lambda *_args: {"database_identity": IDENTITY}
                responses = []
                handler._json_response = lambda status, body: responses.append((status, body))
                handler.do_POST()
                self.assertEqual(
                    responses,
                    [(409, {"ok": False, "error": "runtime_still_required:" + reason})],
                )
                runtime.seal_shutdown.assert_not_called()


class ShutdownArmRetirementTests(unittest.TestCase):
    def test_orphan_arms_retire_after_stop_and_full_shutdown_completes(self):
        for state in (STOPPED, READY, PAUSED, RECON):
            with self.subTest(state=state):
                f = ShutdownArmFixture(state)
                result = f.runtime.orchestrator().run("all")
                self.assertTrue(result.ok, result.message)
                expected = ["scanner:stop"]
                if state == RECON:
                    expected.append("robot:reconcile")
                if state != STOPPED:
                    expected.append("robot:stop")
                expected += ["protection:retire-entry-arms", "backend:shutdown", "telegram:shutdown"]
                self.assertEqual(f.runtime.calls, expected)
                self.assertEqual(f.manager.health()["armed_symbols"], ())
                self.assertEqual(f.manager.health()["covered_symbols"], ())
                self.assertEqual(f.hub.discard.call_count, 2)
                for call in f.hub.discard.call_args_list:
                    call.args[0].remove_update_listener.assert_called_once_with("robot-protection")
                    call.args[0].remove_disconnect_listener.assert_called_once_with("robot-protection")
                self.assertFalse(f.runtime.backend_alive or f.runtime.telegram_alive)
                # Clean repeat is idempotent and never invents a second recovery.
                self.assertEqual(f.request()[0], 200)
                self.assertEqual(f.hub.discard.call_count, 2)

    def test_durable_roles_block_retirement_without_losing_coverage(self):
        for role in ("EXPOSURE", "OBLIGATION", "ENTRY_PENDING"):
            with self.subTest(role=role):
                f = ShutdownArmFixture()
                f.durable["AKEUSDT"] = role
                before = f.manager.health()
                result = f.runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(f.manager.health(), before)
                f.hub.discard.assert_not_called()
                self.assertEqual(f.runtime.calls, ["scanner:stop", "protection:retire-entry-arms"])
                self.assertTrue(f.runtime.backend_alive and f.runtime.telegram_alive)

    def test_not_stopped_or_wrong_identity_rejected_before_arm_mutation(self):
        for state in (READY, PAUSED, RECON, ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED")):
            with self.subTest(state=state):
                f = ShutdownArmFixture(state)
                self.assertEqual(f.request()[0], 409)
                self.assertEqual(len(f.manager.health()["armed_symbols"]), 2)
                f.hub.discard.assert_not_called()
        for payload, status in (({}, 400), ({"database_identity": "0" * 64}, 409),
                                ({"database_identity": IDENTITY, "force": True}, 400)):
            with self.subTest(payload=payload):
                f = ShutdownArmFixture()
                self.assertEqual(f.request(payload)[0], status)
                self.assertEqual(len(f.manager.health()["armed_symbols"]), 2)
                f.hub.discard.assert_not_called()

    def test_uncertain_entry_ownership_working_orders_or_unlinked_fill_block(self):
        for evidence in ("candidate", "order", "position", "unreadable"):
            with self.subTest(evidence=evidence):
                f = ShutdownArmFixture()
                if evidence == "candidate":
                    f.store.load_active_robot_candidate_states.return_value = (object(),)
                elif evidence == "order":
                    f.store.load_active_paper_limits.return_value = (object(),)
                elif evidence == "position":
                    f.store.load_open_position_projections.return_value = (
                        SimpleNamespace(position_key=SimpleNamespace(symbol=SimpleNamespace(value="AKEUSDT"))),)
                else:
                    f.store.load_active_paper_limits.side_effect = RuntimeError("unreadable")
                self.assertIn(f.request()[0], (409, 503))
                self.assertEqual(len(f.manager.health()["armed_symbols"]), 2)
                f.hub.discard.assert_not_called()

    def test_inflight_monitor_tick_blocks_retirement_without_wait_or_mutation(self):
        f = ShutdownArmFixture()
        entered, release = threading.Event(), threading.Event()
        def tick():
            entered.set()
            release.wait(5)
            return ()
        f.monitor._tick = tick
        thread = threading.Thread(target=f.monitor.tick)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(f.request()[0], 503)
            self.assertEqual(len(f.manager.health()["armed_symbols"]), 2)
            f.hub.discard.assert_not_called()
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_timed_out_owner_callback_cannot_retire_arms_later(self):
        f = ShutdownArmFixture()
        pending = []
        calls = 0
        def call(operation):
            nonlocal calls
            calls += 1
            if calls == 2:
                pending.append(operation)
                raise TimeoutError("owner reply timed out")
            return operation(f.owner)
        f.serialized.call = call
        self.assertEqual(f.request()[0], 503)
        self.assertEqual(len(pending), 1)
        pending[0](f.owner)  # queued work finishes after the HTTP guard has exited
        self.assertEqual(len(f.manager.health()["armed_symbols"]), 2)
        f.hub.discard.assert_not_called()

    def test_strict_resync_failure_is_not_reported_as_quiescent(self):
        for failure in ("read", "discard"):
            with self.subTest(failure=failure):
                f = ShutdownArmFixture()
                if failure == "read":
                    # Retire's symbol proof succeeds; strict resync's canonical
                    # role projection fails. It must not report quiescence.
                    f.owner.robot_protection_coverage_roles = mock.Mock(
                        side_effect=RuntimeError("resync unavailable"),
                    )
                else:
                    f.hub.discard.side_effect = RuntimeError("unsubscribe unavailable")
                result = f.runtime.orchestrator().run("all")
                if failure == "read":
                    f.owner.robot_protection_coverage_roles.assert_called_once_with()
                self.assertFalse(result.ok)
                self.assertEqual(f.runtime.calls, ["scanner:stop", "protection:retire-entry-arms"])
                self.assertTrue(f.manager.health()["covered_symbols"])
                self.assertTrue(f.runtime.backend_alive and f.runtime.telegram_alive)

    def test_ambiguous_transport_missing_endpoint_or_invalid_health_fails_closed_once(self):
        for reply in (TimeoutError("lost response"), (404, None), (503, {"ok": False}),
                      (200, {"ok": True}), (200, {"ok": True, "protection": {
                          "healthy": True, "covered_symbols": [], "armed_symbols": ["AKEUSDT"],
                          "unhealthy_symbols": {}}})):
            with self.subTest(reply=reply):
                f = ShutdownArmFixture()
                def request(payload):
                    if isinstance(reply, Exception):
                        raise reply
                    return reply
                f.request = request
                result = f.runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(f.runtime.calls, ["scanner:stop", "protection:retire-entry-arms"])
                self.assertTrue(f.runtime.backend_alive and f.runtime.telegram_alive)
                f.hub.discard.assert_not_called()



class LegacyEntryCoverageBridgeTests(unittest.TestCase):
    @staticmethod
    def stale_arm_runtime(status=404):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.retire_reply = (status, None)
        runtime.legacy_paper_blocker = None
        runtime.protection.update({
            "covered_symbols": ["AKEUSDT", "BLASTUSDT"],
            "armed_symbols": ["AKEUSDT", "BLASTUSDT"],
            "coverage_roles": {"AKEUSDT": "ENTRY_PENDING", "BLASTUSDT": "ENTRY_PENDING"},
        })
        runtime.legacy_chains = {"backend": (130, 120, 110, 105)}
        return runtime

    def test_old_backend_without_retire_endpoint_stops_once_after_full_proof(self):
        for status in (404, 501):
            with self.subTest(status=status):
                runtime = self.stale_arm_runtime(status)
                result = runtime.orchestrator().run("all")
                self.assertTrue(result.ok, result.message)
                self.assertTrue(result.runtime_stopped)
                self.assertEqual(result.steps, (
                    "scanner:stop", "protection:legacy-entry-proof",
                    "backend:legacy-terminate", "telegram:shutdown",
                ))
                self.assertEqual(runtime.calls, [
                    "scanner:stop", "protection:retire-entry-arms",
                    "resolve:backend:127.0.0.1:8765",
                    "resolve:backend:127.0.0.1:8765",
                    "terminate:[130, 120, 110, 105]", "telegram:shutdown",
                ])
                self.assertEqual(runtime.legacy_evidence_checks, 1)
                self.assertFalse(runtime.backend_alive or runtime.telegram_alive)
                self.assertNotIn("backend:shutdown", runtime.calls)

    def test_legacy_paths_never_call_http_under_sqlite_writer_barrier(self):
        for starved in (False, True):
            with self.subTest(starved=starved):
                runtime = self.stale_arm_runtime()
                if starved:
                    runtime.protection.update({
                        "healthy": False,
                        "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
                        "ingress": {
                            "capacity": 64, "current_pending": 63,
                            "high_watermark": 64,
                        },
                    })
                coordinator = runtime.orchestrator()
                barrier_held = [False]
                original_get = coordinator._get
                original_post = coordinator._post

                def get(url, timeout):
                    self.assertFalse(barrier_held[0], f"HTTP under writer barrier: {url}")
                    return original_get(url, timeout)

                def post(url, payload, timeout):
                    self.assertFalse(barrier_held[0], f"HTTP mutation under writer barrier: {url}")
                    return original_post(url, payload, timeout)

                @contextmanager
                def guard():
                    barrier_held[0] = True
                    try:
                        yield
                    finally:
                        barrier_held[0] = False

                coordinator._get = get
                coordinator._post = post
                coordinator._legacy_paper_guard = guard
                result = coordinator.run("all")
                self.assertTrue(result.ok, result.message)
                self.assertTrue(result.runtime_stopped)
                self.assertFalse(barrier_held[0])
                self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_legacy_exit_wait_releases_sqlite_writer_first(self):
        # Both exact-PID paths must finish the single termination inside the
        # barrier, but not keep the writer reserved while polling for exit.
        for starved in (False, True):
            with self.subTest(starved=starved):
                runtime = self.stale_arm_runtime()
                if starved:
                    runtime.protection.update({
                        "healthy": False,
                        "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
                        "ingress": {
                            "capacity": 64, "current_pending": 63,
                            "high_watermark": 64,
                        },
                    })
                coordinator = runtime.orchestrator()
                held = [False]
                original_terminate = coordinator._legacy_terminator
                original_wait = coordinator._wait_legacy_listener_gone

                @contextmanager
                def guard():
                    held[0] = True
                    try:
                        yield
                    finally:
                        held[0] = False

                def terminate(chain):
                    self.assertTrue(held[0], "termination must retain durable proof")
                    original_terminate(chain)

                def wait():
                    self.assertFalse(held[0], "exit must not wait under SQLite writer")
                    return original_wait()

                coordinator._legacy_paper_guard = guard
                coordinator._legacy_terminator = terminate
                coordinator._wait_legacy_listener_gone = wait
                result = coordinator.run("all")
                self.assertTrue(result.ok, result.message)
                self.assertTrue(result.runtime_stopped)
                self.assertFalse(held[0])
                self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_failed_legacy_backend_termination_retains_telegram_control(self):
        for starved in (False, True):
            with self.subTest(starved=starved):
                runtime = self.stale_arm_runtime()
                if starved:
                    runtime.protection.update({
                        "healthy": False,
                        "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
                        "ingress": {
                            "capacity": 64, "current_pending": 63,
                            "high_watermark": 64,
                        },
                    })
                attempts = []

                def reject_backend_termination(chain):
                    attempts.append(tuple(chain))
                    raise RuntimeError("backend still alive")

                runtime.terminate_legacy = reject_backend_termination
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertIn("legacy termination failed", result.message)
                self.assertEqual(attempts, [(130, 120, 110, 105)])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                self.assertNotIn("telegram:shutdown", runtime.calls)

    def test_durable_live_ownership_blocks_legacy_termination(self):
        for blocker in (
            "legacy PAPER shutdown blocked by OPEN Robot candidates",
            "legacy PAPER shutdown blocked by open Robot trades",
            "legacy PAPER shutdown blocked by working PAPER limits",
            "legacy PAPER shutdown blocked by open PAPER exposure",
            "legacy PAPER shutdown blocked by unresolved protection obligations",
        ):
            with self.subTest(blocker=blocker):
                runtime = self.stale_arm_runtime()
                runtime.legacy_paper_blocker = blocker
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertIn(blocker, result.message)
                self.assertEqual(
                    runtime.calls, ["scanner:stop", "protection:retire-entry-arms"],
                )
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                self.assertFalse(any(c.startswith(("resolve", "terminate")) for c in runtime.calls))

    def test_ingress_overflow_on_only_stale_temporary_arms_can_shutdown_legacy_backend(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
        })

        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)
        self.assertIn("backend:legacy-terminate", result.steps)

    def test_saturated_legacy_owner_queue_bypasses_scanner_call_after_full_durable_proof(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {
                "capacity": 64,
                "current_pending": 63,
                "high_watermark": 64,
            },
        })

        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(result.steps, (
            "runtime:legacy-starvation-proof",
            "backend:legacy-starvation-terminate",
            "telegram:shutdown",
        ))
        self.assertNotIn("scanner:stop", runtime.calls)
        self.assertEqual(runtime.legacy_evidence_checks, 1)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_starvation_trigger_may_recover_before_final_termination(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {
                "capacity": 64,
                "current_pending": 63,
                "high_watermark": 64,
            },
        })
        original_resolve = runtime.resolve_legacy
        first = True

        def recover_after_preflight(*args):
            nonlocal first
            chain = original_resolve(*args)
            if first:
                first = False
                runtime.protection.update({
                    "healthy": True,
                    "unhealthy_symbols": {},
                    "ingress": {
                        "capacity": 64,
                        "current_pending": 0,
                        "high_watermark": 64,
                    },
                })
            return chain

        runtime.resolve_legacy = recover_after_preflight
        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(result.steps, (
            "runtime:legacy-starvation-proof",
            "backend:legacy-starvation-terminate",
            "telegram:shutdown",
        ))
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_starvation_path_still_blocks_if_temporary_coverage_shape_changes(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {
                "capacity": 64,
                "current_pending": 63,
                "high_watermark": 64,
            },
        })
        original_resolve = runtime.resolve_legacy
        first = True

        def change_shape_after_preflight(*args):
            nonlocal first
            chain = original_resolve(*args)
            if first:
                first = False
                runtime.protection.update({
                    "healthy": True,
                    "unhealthy_symbols": {},
                    "coverage_roles": {
                        "AKEUSDT": "ENTRY_PENDING",
                        "BLASTUSDT": "POSITION",
                    },
                })
            return chain

        runtime.resolve_legacy = change_shape_after_preflight
        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("not stale temporary ENTRY_PENDING coverage", result.message)
        self.assertTrue(runtime.backend_alive)
        self.assertFalse(any(call.startswith("terminate:") for call in runtime.calls))

    def test_starvation_path_retries_transient_legacy_health_reproof(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 63, "high_watermark": 64},
        })
        original_get = runtime.get
        health_calls = 0

        def flaky_get(url, timeout):
            nonlocal health_calls
            if url == BACKEND + "/api/health":
                health_calls += 1
                if health_calls == 2:
                    raise shutdown.Unreachable("owner queue timeout")
            return original_get(url, timeout)

        runtime.get = flaky_get
        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(health_calls, 3)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_starvation_path_retries_503_owner_unavailable_health_reproof(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 63, "high_watermark": 64},
        })
        original_get = runtime.get
        health_calls = 0

        def flaky_get(url, timeout):
            nonlocal health_calls
            if url == BACKEND + "/api/health":
                health_calls += 1
                if health_calls == 2:
                    return 503, {"ok": False, "error": "paper_runtime_unavailable"}
            return original_get(url, timeout)

        runtime.get = flaky_get
        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(health_calls, 3)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_legacy_health_reproof_timeout_stays_fail_closed(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 64, "high_watermark": 64},
        })
        original_get = runtime.get
        health_calls = 0

        def unavailable_after_initial_probe(url, timeout):
            nonlocal health_calls
            if url == BACKEND + "/api/health":
                health_calls += 1
                if health_calls >= 2:
                    raise shutdown.Unreachable("owner queue timeout")
            return original_get(url, timeout)

        runtime.get = unavailable_after_initial_probe
        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("identity re-proof timed out", result.message)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
        self.assertFalse(any(call.startswith("terminate:") for call in runtime.calls))

    def test_legacy_health_identity_mismatch_is_not_retried(self):
        runtime = self.stale_arm_runtime()
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 64, "high_watermark": 64},
        })
        original_get = runtime.get
        health_calls = 0

        def changed_identity(url, timeout):
            nonlocal health_calls
            if url == BACKEND + "/api/health":
                health_calls += 1
                if health_calls == 2:
                    changed = dict(runtime.backend_health)
                    changed["database_identity"] = "other-db"
                    return 200, changed
            return original_get(url, timeout)

        runtime.get = changed_identity
        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("identity changed", result.message)
        self.assertEqual(health_calls, 2)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
        self.assertFalse(any(call.startswith("terminate:") for call in runtime.calls))

    def test_starvation_bypass_requires_robot_already_stopped(self):
        runtime = self.stale_arm_runtime()
        runtime.robot = READY
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 64, "high_watermark": 64},
        })

        result = runtime.orchestrator().run("all")

        self.assertTrue(result.ok, result.message)
        self.assertIn("scanner:stop", runtime.calls)
        self.assertIn("robot:stop", runtime.calls)
        self.assertNotIn("runtime:legacy-starvation-proof", result.steps)

    def test_starvation_bypass_requires_proven_capacity_saturation(self):
        for ingress in (
            None,
            {"capacity": 64, "current_pending": 63, "high_watermark": 63},
            {"capacity": 0, "current_pending": 0, "high_watermark": 64},
        ):
            with self.subTest(ingress=ingress):
                runtime = self.stale_arm_runtime()
                runtime.protection.update({
                    "healthy": False,
                    "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
                })
                if ingress is not None:
                    runtime.protection["ingress"] = ingress

                result = runtime.orchestrator().run("all")

                self.assertTrue(result.ok, result.message)
                self.assertIn("scanner:stop", runtime.calls)
                self.assertNotIn("runtime:legacy-starvation-proof", result.steps)

    def test_starvation_bypass_still_rejects_durable_robot_work(self):
        runtime = self.stale_arm_runtime()
        runtime.legacy_paper_blocker = "legacy PAPER shutdown blocked by working PAPER limits"
        runtime.protection.update({
            "healthy": False,
            "unhealthy_symbols": {"AKEUSDT": "ingress_overflow"},
            "ingress": {"capacity": 64, "current_pending": 64, "high_watermark": 64},
        })

        result = runtime.orchestrator().run("all")

        self.assertFalse(result.ok)
        self.assertIn("working PAPER limits", result.message)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
        self.assertFalse(any(c.startswith("terminate") for c in runtime.calls))

    def test_only_exact_temporary_entry_shape_is_eligible_for_legacy_bridge(self):
        cases = (
            {"armed_symbols": ["AKEUSDT"]},
            {"coverage_roles": {"AKEUSDT": "EXPOSURE", "BLASTUSDT": "ENTRY_PENDING"}},
            {"unhealthy_symbols": {"AKEUSDT": "subscribe_failed"}, "healthy": False},
            {"unhealthy_symbols": {"OTHERUSDT": "ingress_overflow"}, "healthy": False},
            {"unhealthy_symbols": {"AKEUSDT": "ingress_overflow"}, "healthy": True},
            {"unhealthy_symbols": {}, "healthy": False},
        )
        for override in cases:
            with self.subTest(override=override):
                runtime = self.stale_arm_runtime()
                runtime.protection.update(override)
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)
                self.assertFalse(any(c.startswith(("resolve", "terminate")) for c in runtime.calls))


class LegacyPaperQuiescenceTests(unittest.TestCase):
    @staticmethod
    def _check_held_quiescence(path):
        with shutdown.hold_legacy_paper_quiescence(path):
            pass

    @staticmethod
    def make_db(path: Path, blocker: str | None = None) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE robot_candidates (
                    trading_account_id TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT
                );
                CREATE TABLE robot_trades (
                    trading_account_id TEXT NOT NULL, symbol TEXT NOT NULL, exit_time_ms INTEGER
                );
                CREATE TABLE paper_limit_orders (
                    trading_account_id TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT
                );
                CREATE TABLE position_projections (
                    trading_account_id TEXT NOT NULL, category TEXT NOT NULL,
                    symbol TEXT NOT NULL, position_idx INTEGER NOT NULL,
                    side TEXT NOT NULL, quantity TEXT NOT NULL,
                    sync_state TEXT
                );
                CREATE TABLE paper_protection_obligations (
                    trading_account_id TEXT NOT NULL, status TEXT
                );
                CREATE TABLE trading_commands (
                    trading_account_id TEXT NOT NULL, current_state TEXT
                );
                CREATE TABLE reconciliation_checkpoints (
                    trading_account_id TEXT NOT NULL, completed_at_ms INTEGER
                );
                CREATE TABLE robot_autopilot_state (
                    trading_account_id TEXT NOT NULL, mode TEXT
                );
                INSERT INTO robot_autopilot_state VALUES ('paper', 'OFF');
                """
            )
            if blocker == "approved_candidate":
                connection.execute(
                    "INSERT INTO robot_candidates VALUES ('paper', 'ROBOTUSDT', 'APPROVED')"
                )
            elif blocker == "open_candidate":
                connection.execute(
                    "INSERT INTO robot_candidates VALUES ('paper', 'ROBOTUSDT', 'OPEN')"
                )
            elif blocker == "trade":
                connection.execute(
                    "INSERT INTO robot_trades VALUES ('paper', 'ROBOTUSDT', NULL)"
                )
            elif blocker == "limit":
                connection.execute(
                    "INSERT INTO paper_limit_orders VALUES ('paper', 'LIMITUSDT', 'open')"
                )
            elif blocker == "manual_exposure":
                connection.execute(
                    "INSERT INTO position_projections VALUES "
                    "('paper', 'linear', 'MANUALUSDT', 0, 'Long', '1','synced')"
                )
            elif blocker == "approved_exposure":
                connection.execute(
                    "INSERT INTO robot_candidates VALUES ('paper', 'ROBOTUSDT', 'APPROVED')"
                )
                connection.execute(
                    "INSERT INTO position_projections VALUES "
                    "('paper', 'linear', 'ROBOTUSDT', 0, 'Long', '1','synced')"
                )
            elif blocker == "obligation":
                connection.execute(
                    "INSERT INTO paper_protection_obligations VALUES ('paper', 'LATCHED')"
                )
            connection.commit()
        finally:
            connection.close()

    def test_read_only_durable_proof_accepts_only_inert_approved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approved.sqlite3"
            self.make_db(path, "approved_candidate")
            shutdown.prove_legacy_paper_quiescence(path)

    def test_nonrobot_exposure_keeps_legacy_backend_protecting_stop_take(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.sqlite3"
            self.make_db(path, "manual_exposure")
            before = path.read_bytes()
            for proof in (
                lambda: shutdown.prove_legacy_paper_quiescence(path),
                lambda: self._check_held_quiescence(path),
            ):
                with self.assertRaisesRegex(
                    shutdown.SafeStopError, "protected PAPER exposure: MANUALUSDT",
                ):
                    proof()
            self.assertEqual(path.read_bytes(), before)

    def test_read_only_durable_proof_rejects_live_or_ambiguous_robot_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            clean = Path(directory) / "clean.sqlite3"
            self.make_db(clean)
            shutdown.prove_legacy_paper_quiescence(clean)
            for blocker, phrase in (
                ("open_candidate", "OPEN Robot candidates: ROBOTUSDT"),
                ("trade", "open Robot trades: ROBOTUSDT"),
                ("limit", "working PAPER limits"),
                ("approved_exposure", "pending Robot exposure: ROBOTUSDT"),
                ("obligation", "unresolved protection obligations"),
            ):
                with self.subTest(blocker=blocker):
                    path = Path(directory) / f"{blocker}.sqlite3"
                    self.make_db(path, blocker)
                    with self.assertRaisesRegex(shutdown.SafeStopError, phrase):
                        shutdown.prove_legacy_paper_quiescence(path)


    def test_legacy_shutdown_requires_durable_autopilot_off_in_same_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.sqlite3"
            self.make_db(path)
            for mode in ("PAPER_AUTO", "SHADOW", None):
                with self.subTest(mode=mode):
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(
                            "UPDATE robot_autopilot_state SET mode=? "
                            "WHERE trading_account_id='paper'", (mode,),
                        )
                    with self.assertRaisesRegex(
                        shutdown.SafeStopError, "Autopilot OFF unproven",
                    ):
                        shutdown.prove_legacy_paper_quiescence(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DELETE FROM robot_autopilot_state")
            with self.assertRaisesRegex(
                shutdown.SafeStopError, "Autopilot OFF unproven",
            ):
                shutdown.prove_legacy_paper_quiescence(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO robot_autopilot_state VALUES ('paper','OFF')")
                db.execute("INSERT INTO robot_autopilot_state VALUES ('paper','OFF')")
            with self.assertRaisesRegex(
                shutdown.SafeStopError, "Autopilot OFF unproven",
            ):
                shutdown.prove_legacy_paper_quiescence(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DELETE FROM robot_autopilot_state")
                db.execute("INSERT INTO robot_autopilot_state VALUES ('paper','OFF')")
            shutdown.prove_legacy_paper_quiescence(path)
            with shutdown.hold_legacy_paper_quiescence(path):
                pass

    def test_legacy_quiescence_checks_all_paper_categories_and_hedge_indices(self):
        # Backend protection must not be stopped based only on linear/idx0:
        # a hedge leg or a non-linear PAPER projection remains exposure.
        cases = (
            ("linear", 1, "Long", "1"),
            ("linear", 2, "Short", "3"),
            ("inverse", 0, "Long", "2"),
            ("linear", 1, "Flat", "1"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for i, (category, idx, side, qty) in enumerate(cases):
                with self.subTest(category=category, idx=idx, side=side):
                    path = Path(directory) / f"projection-{i}.sqlite3"
                    self.make_db(path)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(
                            "INSERT INTO position_projections VALUES "
                            "('paper',?,?,?, ?, ?,'synced')",
                            (category, "HEDGEUSDT", idx, side, qty),
                        )
                    with self.assertRaises(shutdown.SafeStopError):
                        shutdown.prove_legacy_paper_quiescence(path)
                    with self.assertRaises(shutdown.SafeStopError):
                        with shutdown.hold_legacy_paper_quiescence(path):
                            pass
            # Unrelated account remains outside the PAPER gate.
            path = Path(directory) / "other.sqlite3"
            self.make_db(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "INSERT INTO position_projections VALUES "
                    "('other','linear','OTHERUSDT',1,'Long','1','synced')"
                )
            shutdown.prove_legacy_paper_quiescence(path)

    def test_legacy_quiescence_requires_position_sync_for_every_paper_projection(self):
        for status in (None, "", "stale", "unknown", "pending"):
            with self.subTest(sync_state=status):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "paper.sqlite3"
                    self.make_db(path)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(
                            "INSERT INTO position_projections VALUES "
                            "('paper','linear','BUSDT',0,'Flat','0',?)",
                            (status,),
                        )
                    with self.assertRaisesRegex(
                        shutdown.SafeStopError, "inconsistent position projection",
                    ):
                        shutdown.prove_legacy_paper_quiescence(path)
                    with self.assertRaisesRegex(
                        shutdown.SafeStopError, "inconsistent position projection",
                    ):
                        with shutdown.hold_legacy_paper_quiescence(path):
                            pass
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper.sqlite3"
            self.make_db(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "INSERT INTO position_projections VALUES "
                    "('paper','linear','BUSDT',0,'Flat','0','synchronized')"
                )
            shutdown.prove_legacy_paper_quiescence(path)

    def test_legacy_quiescence_rejects_inconsistent_paper_position_shapes(self):
        # Contradictory projection economics must be rejected before even
        # considering a protected non-Robot position for shutdown.
        cases = (
            ("Flat", "1"),
            ("Long", "0"),
            ("Short", "0"),
            ("UNKNOWN", "1"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for i, (side, qty) in enumerate(cases):
                with self.subTest(side=side, qty=qty):
                    path = Path(directory) / f"position-{i}.sqlite3"
                    self.make_db(path)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(
                            "INSERT INTO position_projections VALUES "
                            "('paper','linear','MANUALUSDT',0,?,?,'synced')",
                            (side, qty),
                        )
                    with self.assertRaisesRegex(
                        shutdown.SafeStopError, "inconsistent position projection",
                    ):
                        shutdown.prove_legacy_paper_quiescence(path)
                    with self.assertRaisesRegex(
                        shutdown.SafeStopError, "inconsistent position projection",
                    ):
                        with shutdown.hold_legacy_paper_quiescence(path):
                            pass

    def test_legacy_quiescence_rejects_unknown_and_inflight_ledgers(self):
        # Legacy exact-process fallback must not accept work the canonical
        # PAPER owner would reject. All fixtures are isolated from live DB.
        cases = (
            ("INSERT INTO robot_candidates VALUES ('paper','RISKUSDT','UNEXPECTED')",
             "unknown Robot candidate status"),
            ("INSERT INTO robot_candidates VALUES ('paper','RISKUSDT',NULL)",
             "unknown Robot candidate status"),
            ("INSERT INTO paper_limit_orders VALUES ('paper','RISKUSDT','unknown')",
             "working PAPER limits"),
            ("INSERT INTO paper_limit_orders VALUES ('paper','RISKUSDT',NULL)",
             "working PAPER limits"),
            ("INSERT INTO trading_commands VALUES ('paper','dispatching')",
             "unfinished PAPER commands"),
            ("INSERT INTO trading_commands VALUES ('paper',NULL)",
             "unfinished PAPER commands"),
            ("INSERT INTO paper_protection_obligations VALUES ('paper',NULL)",
             "unresolved protection obligations"),
            ("INSERT INTO reconciliation_checkpoints VALUES ('paper',NULL)",
             "unfinished reconciliation checkpoints"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for i, (mutation, reason) in enumerate(cases):
                with self.subTest(mutation=mutation):
                    path = Path(directory) / f"blocked-{i}.sqlite3"
                    self.make_db(path)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(mutation)
                    with self.assertRaisesRegex(shutdown.SafeStopError, reason):
                        shutdown.prove_legacy_paper_quiescence(path)

    def test_legacy_quiescence_ignores_other_account_and_terminal_ledgers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "terminal.sqlite3"
            self.make_db(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    INSERT INTO paper_limit_orders VALUES ('paper','DONEUSDT','filled');
                    INSERT INTO paper_protection_obligations VALUES ('paper','RESOLVED');
                    INSERT INTO trading_commands VALUES ('paper','filled');
                    INSERT INTO reconciliation_checkpoints VALUES ('paper',1234);
                    INSERT INTO trading_commands VALUES ('another','dispatching');
                    INSERT INTO paper_limit_orders VALUES ('another','OTHERUSDT','unknown');
                """)
            shutdown.prove_legacy_paper_quiescence(path)

    def test_final_guard_blocks_competing_writes_without_editing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guard.sqlite3"
            self.make_db(path)
            with shutdown.hold_legacy_paper_quiescence(path):
                competitor = sqlite3.connect(path, timeout=0.0)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        competitor.execute(
                            "INSERT INTO robot_candidates VALUES ('paper', 'RACEUSDT', 'APPROVED')"
                        )
                finally:
                    competitor.close()
            verify = sqlite3.connect(path)
            try:
                self.assertEqual(
                    verify.execute("SELECT COUNT(*) FROM robot_candidates").fetchone()[0], 0,
                )
            finally:
                verify.close()


    def test_final_guard_uses_bounded_writer_wait(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guard.sqlite3"
            self.make_db(path)
            real_connect = sqlite3.connect
            with mock.patch.object(
                shutdown.sqlite3, "connect", wraps=real_connect,
            ) as connect:
                with shutdown.hold_legacy_paper_quiescence(path):
                    pass

            self.assertEqual(
                connect.call_args.kwargs["timeout"],
                shutdown.LEGACY_WRITER_BARRIER_TIMEOUT_S,
            )
            self.assertGreater(shutdown.LEGACY_WRITER_BARRIER_TIMEOUT_S, 0)
            self.assertLessEqual(shutdown.LEGACY_WRITER_BARRIER_TIMEOUT_S, 5.0)


class OwnershipTests(unittest.TestCase):
    def test_wrong_backend_identity_blocks_every_mutation_and_shutdown(self):
        for override in ({"database_identity": "0" * 64}, {"component": "telegram_monitoring"},
                         {"mode": "live"}, {"ok": False}):
            with self.subTest(override=override):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.backend_health.update(override)
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls, [])

    def test_wrong_telegram_identity_blocks_every_mutation_and_shutdown(self):
        for override in ({"database_identity": "0" * 64}, {"database_identity": None},
                         {"component": "something_else"}):
            with self.subTest(override=override):
                runtime = FakeRuntime(robot=READY)
                runtime.telegram_health.update(override)
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls, [])
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_unprovable_legacy_owner_fails_closed_without_terminate(self):
        for status in (404, 501):
            with self.subTest(status=status):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.shutdown_replies["telegram"] = (status, None)
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertIn("that legacy process was not terminated", result.message)
                self.assertNotIn("close its window", result.message)
                self.assertFalse(any(c.startswith("terminate") for c in runtime.calls))
                self.assertEqual(runtime.calls.count("backend:shutdown"), 1)
                self.assertFalse(runtime.backend_alive)
                self.assertTrue(runtime.telegram_alive)

    def test_refused_backend_shutdown_is_not_retried(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.shutdown_replies["backend"] = (409, {"ok": False, "error": "runtime_still_required"})
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertEqual(runtime.calls.count("backend:shutdown"), 1)
        self.assertNotIn("telegram:shutdown", runtime.calls)
        self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_waits_boundedly_for_health_to_disappear(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.shutdown_replies["telegram"] = (200, {"ok": True})
        original = runtime.post

        def post(url, payload, timeout):
            reply = original(url, payload, timeout)
            if url == TELEGRAM + "/shutdown":
                runtime.telegram_alive = True  # accepted but never exits
            return reply

        runtime.post = post
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("did not exit", result.message)
        self.assertGreaterEqual(runtime.now, shutdown.EXIT_WAIT_S)
        self.assertEqual(runtime.calls.count("backend:shutdown"), 1)
        self.assertFalse(runtime.backend_alive)
        self.assertTrue(runtime.telegram_alive)

    def test_unreachable_health_with_live_listener_cannot_confirm_shutdown(self):
        runtime = FakeRuntime(robot=STOPPED)
        original_post = runtime.post
        original_get = runtime.get

        def post(url, payload, timeout):
            reply = original_post(url, payload, timeout)
            if url == TELEGRAM + "/shutdown":
                runtime.telegram_alive = True  # shutdown ACK but listener remains
            return reply

        def get(url, timeout):
            if url == TELEGRAM + "/health" and "telegram:shutdown" in runtime.calls:
                raise shutdown.Unreachable("health request timed out")
            return original_get(url, timeout)

        runtime.post = post
        runtime.get = get
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertFalse(result.runtime_stopped)
        self.assertIn("did not exit", result.message)
        self.assertEqual(runtime.calls.count("telegram:shutdown"), 1)
        self.assertEqual(runtime.calls.count("backend:shutdown"), 1)
        self.assertGreaterEqual(runtime.now, shutdown.EXIT_WAIT_S)
        self.assertTrue(runtime.telegram_alive)

    def test_unreachable_health_confirms_shutdown_only_after_listener_exits(self):
        runtime = FakeRuntime(robot=STOPPED)
        original_post = runtime.post
        original_get = runtime.get
        original_sleep = runtime.sleep

        def post(url, payload, timeout):
            reply = original_post(url, payload, timeout)
            if url == TELEGRAM + "/shutdown":
                runtime.telegram_alive = True
            return reply

        def get(url, timeout):
            if url == TELEGRAM + "/health" and "telegram:shutdown" in runtime.calls:
                raise shutdown.Unreachable("transient health timeout")
            return original_get(url, timeout)

        def sleep(seconds):
            original_sleep(seconds)
            if runtime.now >= shutdown.POLL_INTERVAL_S * 2:
                runtime.telegram_alive = False

        runtime.post = post
        runtime.get = get
        runtime.sleep = sleep
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.runtime_stopped)
        self.assertGreaterEqual(runtime.now, shutdown.POLL_INTERVAL_S * 2)
        self.assertFalse(runtime.backend_alive or runtime.telegram_alive)

    def test_no_broad_process_kill_exists(self):
        source = Path(shutdown.__file__).read_text(encoding="utf-8").lower()
        for forbidden in ("taskkill", "os.kill", "psutil", "terminate(", ".kill(", "netstat",
                          "_exit(", "stop-process"):
            self.assertNotIn(forbidden, source)
        fallback = Path(legacy.__file__).read_text(encoding="utf-8").lower()
        for forbidden in ("/im", '"/t"', "os.kill", "psutil", "stop-process", "killall", "pkill",
                          "_exit(", "get-process", "win32_process\"", "shell=true"):
            self.assertNotIn(forbidden, fallback)
        self.assertEqual(fallback.count("taskkill"), 1)  # only the exact /PID call

    def test_exact_pid_termination_uses_one_pid_per_call_without_tree_or_name(self):
        # The exact-PID taskkill fallback is Windows-only (refusal off Windows: test_stop_robot_linux).
        with mock.patch.object(legacy.os, "name", "nt"), mock.patch.object(legacy.subprocess, "run") as run:
            run.return_value.returncode = 0
            legacy.terminate_exact_pids((4321, 1234))
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [["taskkill", "/PID", "4321", "/F"], ["taskkill", "/PID", "1234", "/F"]],
        )
        for c in run.call_args_list:
            self.assertNotIn("shell", c.kwargs)


    def test_unconfirmed_exact_pid_termination_fails_closed_without_next_kill(self):
        with mock.patch.object(legacy.os, "name", "nt"), mock.patch.object(
            legacy.subprocess, "run", return_value=SimpleNamespace(returncode=1),
        ) as run:
            with self.assertRaisesRegex(
                LegacyOwnerUnproven, "exact legacy PID 4321 termination was not confirmed",
            ):
                legacy.terminate_exact_pids((4321, 1234))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "4321", "/F"])


class BootstrapSinglePaperOwnerTests(unittest.TestCase):
    def test_unreachable_backend_with_live_listener_never_spawns(self):
        from tools.runtime_intent import RuntimeIntentBootstrap, Unreachable
        spawned = []
        def unreachable(url, timeout):
            raise Unreachable("owner queue delayed health")
        bootstrap = RuntimeIntentBootstrap(
            root=ROOT, env={}, get=unreachable, require_telegram=False,
            spawn=lambda *args: spawned.append(args),
            sleep=lambda _: None, monotonic=iter([0.0, 1.0, 61.0]).__next__,
        )
        with mock.patch.object(legacy, "probe_listener_pids", return_value=(0,)):
            result = bootstrap.execute("ALL")
        self.assertFalse(result.ok)
        self.assertIn("did not prove READY", result.message)
        self.assertIn("listener is alive", result.message)
        self.assertEqual(spawned, [])

    def test_unreadable_backend_listener_state_never_spawns(self):
        from tools.runtime_intent import RuntimeIntentBootstrap, Unreachable
        spawned = []
        bootstrap = RuntimeIntentBootstrap(
            root=ROOT, env={},
            get=lambda url, timeout: (_ for _ in ()).throw(Unreachable("timeout")),
            require_telegram=False, spawn=lambda *args: spawned.append(args),
        )
        with mock.patch.object(
            legacy, "probe_listener_pids",
            side_effect=LegacyOwnerUnproven("no socket table"),
        ):
            result = bootstrap.execute("ALL")
        self.assertFalse(result.ok)
        self.assertIn("listener state cannot be proven", result.message)
        self.assertEqual(spawned, [])

    def test_unreachable_backend_without_listener_allows_existing_bootstrap(self):
        from tools.runtime_intent import RuntimeIntentBootstrap, Unreachable
        spawned = []
        bootstrap = RuntimeIntentBootstrap(
            root=ROOT, env={},
            get=lambda url, timeout: (_ for _ in ()).throw(Unreachable("refused")),
            require_telegram=False, spawn=lambda *args: spawned.append(args),
            monotonic=iter([0.0, 61.0]).__next__,
        )
        with mock.patch.object(legacy, "probe_listener_pids", return_value=()):
            result = bootstrap.execute("ALL")
        self.assertFalse(result.ok)
        self.assertIn("did not prove READY", result.message)
        self.assertEqual(len(spawned), 1)


def _p(pid, ppid, name, command_line, executable="", created=None):
    return ProcessInfo(pid, ppid, name, command_line, executable, created if created is not None else pid)


VENV_PY = str(ROOT / "venv" / "Scripts" / "python.exe")
BASE_PY = r"C:\Users\owner\AppData\Local\Programs\Python\Python312\python.exe"
BAT = str(ROOT / "start_paper_backend.bat")
TG = str(ROOT / "telegram_monitoring.py")


def _backend_cmd_k_shape():
    # P0.5 bootstrap: cmd.exe /k start_paper_backend.bat -> venv redirector -> base Python.
    return {
        10: _p(10, 1, "cmd.exe", f"cmd.exe /k {BAT}"),
        20: _p(20, 10, "python.exe", f'"{VENV_PY}" -m terminal.runtime.paper_http_server', VENV_PY),
        30: _p(30, 20, "python.exe", f'"{BASE_PY}" -m terminal.runtime.paper_http_server', BASE_PY),
    }


def _backend_powershell_shape():
    # Pre-P0.5 launcher: powershell -NoExit -> cmd /c bat -> venv redirector -> base Python.
    processes = _backend_cmd_k_shape()
    processes[5] = _p(5, 1, "powershell.exe",
                      f"powershell.exe -NoExit -Command \"Set-Location '{ROOT}\\'; & '{BAT}'\"")
    processes[10] = _p(10, 5, "cmd.exe", f'C:\\WINDOWS\\system32\\cmd.exe /c ""{BAT}""')
    return processes


def _backend_runtime_intent_shape():
    # Current tools.runtime_intent: CREATE_NEW_CONSOLE + cmd.exe /c start_paper_backend.bat.
    return {
        10: _p(10, 1, "cmd.exe", f'cmd.exe /c "{BAT}"'),
        20: _p(20, 10, "python.exe", f'"{VENV_PY}" -m terminal.runtime.paper_http_server', VENV_PY),
        30: _p(30, 20, "python.exe", f'"{BASE_PY}" -m terminal.runtime.paper_http_server', BASE_PY),
    }


def _telegram_cmd_k_shape():
    return {
        10: _p(10, 1, "cmd.exe", f"cmd.exe /k {VENV_PY} {TG}"),
        20: _p(20, 10, "python.exe", f'"{VENV_PY}" {TG}', VENV_PY),
        30: _p(30, 20, "python.exe", f'"{BASE_PY}" {TG}', BASE_PY),
    }


def _telegram_powershell_shape():
    processes = _telegram_cmd_k_shape()
    processes[10] = _p(10, 1, "powershell.exe",
                       f"powershell.exe -NoExit -Command \"Set-Location '{ROOT}\\'; & '{VENV_PY}' '{TG}'\"")
    return processes


def _telegram_runtime_intent_shape():
    # Current tools.runtime_intent: CREATE_NEW_CONSOLE + cmd.exe /c venv-python telegram_monitoring.py.
    return {
        10: _p(10, 1, "cmd.exe", f'cmd.exe /c "{VENV_PY}" "{TG}"'),
        20: _p(20, 10, "python.exe", f'"{VENV_PY}" "{TG}"', VENV_PY),
        30: _p(30, 20, "python.exe", f'"{BASE_PY}" "{TG}"', BASE_PY),
    }


class LegacyOwnershipProofTests(unittest.TestCase):
    def test_listener_probe_distinguishes_empty_and_live_exact_port(self):
        with mock.patch.object(legacy.os, "name", "nt"), \
                mock.patch.object(legacy, "_query_listener_chain", return_value=([], {})):
            self.assertEqual(legacy.probe_listener_pids("127.0.0.1", 8765), ())
        with mock.patch.object(legacy.os, "name", "nt"), \
                mock.patch.object(legacy, "_query_listener_chain", return_value=([700, 700], {})):
            self.assertEqual(legacy.probe_listener_pids("127.0.0.1", 8765), (700,))

    def test_current_legacy_console_shapes_prove_exact_chains(self):
        self.assertEqual(select_legacy_chain("backend", [30], _backend_cmd_k_shape(), ROOT), (30, 20, 10))
        self.assertEqual(
            select_legacy_chain("backend", [30], _backend_powershell_shape(), ROOT), (30, 20, 10, 5),
        )
        self.assertEqual(
            select_legacy_chain("backend", [30], _backend_runtime_intent_shape(), ROOT), (30, 20, 10),
        )
        self.assertEqual(select_legacy_chain("telegram", [30], _telegram_cmd_k_shape(), ROOT), (30, 20, 10))
        self.assertEqual(
            select_legacy_chain("telegram", [30], _telegram_powershell_shape(), ROOT), (30, 20, 10),
        )
        self.assertEqual(
            select_legacy_chain("telegram", [30], _telegram_runtime_intent_shape(), ROOT), (30, 20, 10),
        )

    def test_wrong_command_line_is_unproven(self):
        cases = []
        backend = _backend_cmd_k_shape()
        backend[30] = _p(30, 20, "python.exe", f'"{BASE_PY}" -m some.other.module', BASE_PY)
        cases.append(("backend", backend))
        telegram = _telegram_cmd_k_shape()
        telegram[30] = _p(30, 20, "python.exe", f'"{BASE_PY}" {ROOT / "main.py"}', BASE_PY)
        cases.append(("telegram", telegram))
        no_k = _backend_cmd_k_shape()
        no_k[10] = _p(10, 1, "cmd.exe", f"cmd.exe /s {BAT}")
        cases.append(("backend", no_k))
        wrong_cmd_c_backend = _backend_runtime_intent_shape()
        wrong_cmd_c_backend[10] = _p(10, 1, "cmd.exe", f"cmd.exe /c {ROOT / 'other_backend.bat'}")
        cases.append(("backend", wrong_cmd_c_backend))
        wrong_cmd_c_telegram = _telegram_runtime_intent_shape()
        wrong_cmd_c_telegram[10] = _p(10, 1, "cmd.exe", f"cmd.exe /c {TG}")
        cases.append(("telegram", wrong_cmd_c_telegram))
        not_noexit = _telegram_powershell_shape()
        not_noexit[10] = _p(10, 1, "powershell.exe", f"powershell.exe -Command \"& '{VENV_PY}' '{TG}'\"")
        cases.append(("telegram", not_noexit))
        foreign_parent = _backend_cmd_k_shape()
        foreign_parent[10] = _p(10, 1, "explorer.exe", BAT)
        cases.append(("backend", foreign_parent))
        for kind, processes in cases:
            with self.subTest(kind=kind, owner=processes[10].command_line):
                with self.assertRaises(LegacyOwnerUnproven):
                    select_legacy_chain(kind, [30], processes, ROOT)

    def test_wrong_project_root_is_unproven(self):
        other = Path(str(ROOT) + "-runtime-intent")
        for kind, shape in (("backend", _backend_cmd_k_shape), ("telegram", _telegram_cmd_k_shape)):
            with self.subTest(kind=kind):
                with self.assertRaises(LegacyOwnerUnproven):
                    select_legacy_chain(kind, [30], shape(), other)

    def test_ambiguous_listener_or_reused_ancestor_pid_is_unproven(self):
        for listeners in ([], [30, 31]):
            with self.subTest(listeners=listeners):
                with self.assertRaises(LegacyOwnerUnproven):
                    select_legacy_chain("backend", listeners, _backend_cmd_k_shape(), ROOT)
        reused = _backend_cmd_k_shape()
        reused[10] = _p(10, 1, "cmd.exe", f"cmd.exe /k {BAT}", created=999)
        with self.assertRaises(LegacyOwnerUnproven):
            select_legacy_chain("backend", [30], reused, ROOT)

    def test_resolver_is_unavailable_off_windows_or_off_localhost(self):
        with mock.patch.object(legacy.os, "name", "posix"), \
                mock.patch.object(legacy.subprocess, "run") as run:
            with self.assertRaises(LegacyOwnerUnproven):
                legacy.resolve_legacy_chain("backend", "127.0.0.1", 8765, ROOT)
        run.assert_not_called()
        with mock.patch.object(legacy.os, "name", "nt"), \
                mock.patch.object(legacy.subprocess, "run") as run:
            with self.assertRaises(LegacyOwnerUnproven):
                legacy.resolve_legacy_chain("backend", "0.0.0.0", 8765, ROOT)
        run.assert_not_called()


class LegacyFallbackOrchestrationTests(unittest.TestCase):
    def test_legacy_backend_then_telegram_exact_chains_are_terminated_in_order(self):
        for telegram_status, backend_status in ((501, 404), (501, 501)):
            with self.subTest(telegram=telegram_status, backend=backend_status):
                runtime = FakeRuntime(robot=READY)
                runtime.shutdown_replies = {"telegram": (telegram_status, None),
                                            "backend": (backend_status, {"ok": False})}
                runtime.legacy_chains = {"telegram": (30, 20, 10), "backend": (130, 120, 110, 105)}
                result = runtime.orchestrator().run("all")
                self.assertTrue(result.ok, result.message)
                self.assertEqual(runtime.calls, [
                    "scanner:stop", "robot:stop",
                    "backend:shutdown", "resolve:backend:127.0.0.1:8765", "terminate:[130, 120, 110, 105]",
                    "telegram:shutdown", "resolve:telegram:127.0.0.1:8766", "terminate:[30, 20, 10]",
                ])
                self.assertEqual(result.steps[-2:], ("backend:legacy-terminate", "telegram:legacy-terminate"))
                self.assertFalse(runtime.telegram_alive or runtime.backend_alive)

    def test_legacy_telegram_with_graceful_backend(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.shutdown_replies = {"telegram": (501, None)}
        runtime.legacy_chains = {"telegram": (30, 20, 10)}
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(runtime.calls[-2:], ["resolve:telegram:127.0.0.1:8766", "terminate:[30, 20, 10]"])
        self.assertIn("backend:shutdown", runtime.calls)

    def test_non_legacy_refusals_never_reach_the_fallback(self):
        for reply in ((409, {"ok": False, "error": "database_identity_mismatch"}),
                      (500, None), (400, {"ok": False}), TimeoutError("timed out")):
            with self.subTest(reply=reply):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.legacy_chains = {"telegram": (30, 20, 10), "backend": (130, 120, 110)}
                original = runtime.post

                def post(url, payload, timeout, reply=reply, original=original):
                    if url == TELEGRAM + "/shutdown":
                        runtime.calls.append("telegram:shutdown")
                        if isinstance(reply, Exception):
                            raise reply
                        return reply
                    return original(url, payload, timeout)

                runtime.post = post
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertFalse(any(c.startswith(("resolve", "terminate")) for c in runtime.calls))
                self.assertTrue(runtime.telegram_alive)
                self.assertFalse(runtime.backend_alive)

    def test_identity_mismatch_never_reaches_resolver_or_terminator(self):
        for target in ("backend", "telegram"):
            with self.subTest(target=target):
                runtime = FakeRuntime(robot=STOPPED)
                runtime.legacy_chains = {"telegram": (30,), "backend": (130,)}
                runtime.shutdown_replies = {"telegram": (404, None), "backend": (404, None)}
                getattr(runtime, f"{target}_health")["database_identity"] = "0" * 64
                result = runtime.orchestrator().run("all")
                self.assertFalse(result.ok)
                self.assertEqual(runtime.calls, [])

    def test_graceful_endpoints_are_preferred_and_never_invoke_fallback(self):
        runtime = FakeRuntime(robot=READY)
        runtime.legacy_chains = {"telegram": (30,), "backend": (130,)}
        result = runtime.orchestrator().run("all")
        self.assertTrue(result.ok)
        self.assertFalse(any(c.startswith(("resolve", "terminate")) for c in runtime.calls))
        self.assertEqual(result.steps[-2:], ("backend:shutdown", "telegram:shutdown"))

    def test_legacy_process_that_survives_termination_is_reported(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.shutdown_replies = {"telegram": (501, None)}
        runtime.legacy_chains = {"telegram": (30, 20, 10)}
        runtime.terminate_legacy = lambda pids: runtime.calls.append(f"terminate:{list(pids)}")
        result = runtime.orchestrator().run("all")
        self.assertFalse(result.ok)
        self.assertIn("did not exit", result.message)
        self.assertEqual(runtime.calls.count("backend:shutdown"), 1)
        self.assertFalse(runtime.backend_alive)
        self.assertTrue(runtime.telegram_alive)


class ScannerScopeTests(unittest.TestCase):
    def test_scanner_stop_with_stopped_robot_shuts_backend_then_telegram(self):
        runtime = FakeRuntime(robot=STOPPED)
        result = runtime.orchestrator().run("scanner")
        self.assertTrue(result.ok)
        self.assertTrue(result.runtime_stopped)
        self.assertEqual(runtime.calls, ["scanner:stop", "backend:shutdown", "telegram:shutdown"])

    def test_scanner_stop_keeps_runtime_for_a_live_robot_and_never_stops_it(self):
        for robot in (READY, PAUSED, RECON):
            with self.subTest(robot=robot):
                runtime = FakeRuntime(robot=robot)
                result = runtime.orchestrator().run("scanner")
                self.assertTrue(result.ok)
                self.assertFalse(result.runtime_stopped)
                self.assertEqual(runtime.calls, ["scanner:stop"])
                self.assertEqual(runtime.robot, robot)
                self.assertTrue(runtime.backend_alive and runtime.telegram_alive)

    def test_scanner_stop_keeps_runtime_while_protection_coverage_is_active(self):
        runtime = FakeRuntime(robot=STOPPED)
        runtime.protection["covered_symbols"] = ["BTCUSDT"]
        result = runtime.orchestrator().run("scanner")
        self.assertTrue(result.ok)
        self.assertFalse(result.runtime_stopped)
        self.assertEqual(runtime.calls, ["scanner:stop"])


class InterruptedStopRecoveryTests(unittest.TestCase):
    """Штатное восстановление прерванного STOP: только точная потерянная
    synchronize-эпоха, с повторной сверкой безопасности самим бэкендом."""

    def _interrupted_runtime(self):
        runtime = FakeRuntime(robot=STOPPED_REQUIRED)
        epoch = (*STOPPED_REQUIRED, _INTERRUPTED_STOP_SYNC_REASON, 41, 1000)
        runtime.robot_epoch_value = epoch
        completed = []

        def complete(actual):
            completed.append(actual)
            runtime.robot = STOPPED
            return SimpleNamespace(
                mode="ROBOT_STOPPED", recovery_status="ROBOT_STOPPED", reason=None,
            )

        return runtime, epoch, completed, complete

    def test_recovers_after_synchronize_reproves_safety(self):
        runtime, epoch, completed, complete = self._interrupted_runtime()
        result = runtime.orchestrator(complete_interrupted_stop_fn=complete).run("all")
        self.assertTrue(result.ok, result.message)
        self.assertIn("robot:synchronize-pending-entries", runtime.calls)
        self.assertEqual(completed, [epoch])
        self.assertIn("robot:interrupted-stop-completed", result.steps)
        self.assertTrue(result.runtime_stopped)
        self.assertNotIn("robot:stop", runtime.calls)

    def test_requires_exact_interrupted_stop_sync_reason(self):
        runtime = FakeRuntime(robot=STOPPED_REQUIRED)
        runtime.robot_epoch_value = (
            *STOPPED_REQUIRED, "manual reconciliation required", 41, 1000,
        )
        completed = []
        result = runtime.orchestrator(
            complete_interrupted_stop_fn=lambda actual: completed.append(actual),
        ).run("all")
        self.assertFalse(result.ok)
        self.assertIn("STOP BLOCKED", result.message)
        self.assertNotIn("robot:synchronize-pending-entries", runtime.calls)
        self.assertEqual(completed, [])
        self.assertEqual(runtime.robot, STOPPED_REQUIRED)

    def test_fails_closed_on_unresolved_candidates(self):
        runtime, _epoch, completed, complete = self._interrupted_runtime()
        runtime.synchronize_reply = (
            200, {"ok": True, "unresolved_candidate_ids": ["cand-1"],
                 "still_pending_protection": []},
        )
        result = runtime.orchestrator(complete_interrupted_stop_fn=complete).run("all")
        self.assertFalse(result.ok)
        self.assertIn("STOP BLOCKED", result.message)
        self.assertEqual(completed, [])
        self.assertEqual(runtime.robot, STOPPED_REQUIRED)

    def test_fails_closed_on_pending_protection(self):
        runtime, _epoch, completed, complete = self._interrupted_runtime()
        runtime.synchronize_reply = (
            200, {"ok": True, "unresolved_candidate_ids": [],
                 "still_pending_protection": ["cand-2"]},
        )
        result = runtime.orchestrator(complete_interrupted_stop_fn=complete).run("all")
        self.assertFalse(result.ok)
        self.assertEqual(completed, [])
        self.assertEqual(runtime.robot, STOPPED_REQUIRED)

    def test_fails_closed_when_safety_lists_are_not_explicit_empty(self):
        for reply in (
            (200, {"ok": True}),
            (200, {"ok": True, "unresolved_candidate_ids": None,
                   "still_pending_protection": None}),
            (200, {"ok": True, "unresolved_candidate_ids": "[]",
                   "still_pending_protection": "[]"}),
            (200, {"ok": True, "unresolved_candidate_ids": {},
                   "still_pending_protection": {}}),
            (200, {"ok": True, "unresolved_candidate_ids": [],
                   "still_pending_protection": None}),
            (200, {"ok": True, "unresolved_candidate_ids": None,
                   "still_pending_protection": []}),
        ):
            with self.subTest(reply=reply):
                runtime, _epoch, completed, complete = self._interrupted_runtime()
                runtime.synchronize_reply = reply
                result = runtime.orchestrator(
                    complete_interrupted_stop_fn=complete,
                ).run("all")
                self.assertFalse(result.ok)
                self.assertIn("STOP BLOCKED", result.message)
                self.assertEqual(completed, [])
                self.assertEqual(runtime.robot, STOPPED_REQUIRED)
                self.assertIn("robot:synchronize-pending-entries", runtime.calls)

    def test_fails_closed_on_unknown_synchronize_outcome(self):
        runtime, _epoch, completed, complete = self._interrupted_runtime()
        runtime.synchronize_reply = shutdown.Unreachable("read timed out")
        result = runtime.orchestrator(complete_interrupted_stop_fn=complete).run("all")
        self.assertFalse(result.ok)
        self.assertIn("STOP BLOCKED", result.message)
        self.assertEqual(completed, [])
        self.assertEqual(runtime.robot, STOPPED_REQUIRED)

    def test_completion_without_stopped_postcondition_is_blocked(self):
        runtime, epoch, completed, _complete = self._interrupted_runtime()

        def inert(actual):
            completed.append(actual)
            runtime.robot = STOPPED_REQUIRED  # durable completion unproven
            return SimpleNamespace(
                mode="ROBOT_STOPPED", recovery_status="RECONCILIATION_REQUIRED",
                reason=epoch[2],
            )

        result = runtime.orchestrator(complete_interrupted_stop_fn=inert).run("all")
        self.assertFalse(result.ok)
        self.assertIn("STOP BLOCKED", result.message)
        self.assertEqual(completed, [epoch])

    def test_read_robot_runtime_epoch_reads_full_durable_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "paper_runtime.sqlite3"
            connection = sqlite3.connect(db)
            connection.execute(
                "CREATE TABLE robot_runtime_state ("
                "trading_account_id TEXT PRIMARY KEY, mode TEXT NOT NULL,"
                " recovery_status TEXT NOT NULL, reason TEXT,"
                " version INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL)",
            )
            connection.execute(
                "INSERT INTO robot_runtime_state VALUES (?,?,?,?,?,?)",
                ("paper", "ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                 _INTERRUPTED_STOP_SYNC_REASON, 7, 1234),
            )
            connection.commit()
            connection.close()
            self.assertEqual(
                shutdown.read_robot_runtime_epoch(db),
                ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                 _INTERRUPTED_STOP_SYNC_REASON, 7, 1234),
            )


class HandoffAndCliTests(unittest.TestCase):
    def test_detached_helper_has_no_persistent_window(self):
        # Windows behaviour (console flags); the Linux session handoff is covered in test_stop_robot_linux.
        with mock.patch.object(shutdown.os, "name", "nt"),                 mock.patch("tools.stop_robot_runtime.subprocess.Popen") as popen:
            shutdown.launch_detached("all", notify_chat=42, root=ROOT)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][1:], ["-m", "tools.stop_robot_runtime", "all", "--notify-chat", "42"])
        self.assertEqual(kwargs["cwd"], str(ROOT))
        self.assertNotIn("shell", kwargs)
        flags = kwargs["creationflags"]
        self.assertEqual(flags & getattr(subprocess, "CREATE_NEW_CONSOLE", 0), 0)
        self.assertEqual(
            flags,
            getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(kwargs[stream], subprocess.DEVNULL)
        with self.assertRaises(ValueError):
            shutdown.launch_detached("robot", root=ROOT)

    def test_one_opt_in_cli_routes_through_existing_all_shutdown(self):
        flag = "--dual-orphan-handoff-20261103"
        self.assertEqual(shutdown.main(["scanner", flag]), 64)
        blocked = shutdown.ShutdownResult("all", False, "STOP BLOCKED: no runtime proof")
        with (
            mock.patch.object(shutdown, "_environment", return_value={}),
            mock.patch.object(shutdown, "RuntimeShutdown") as runtime,
            mock.patch(
                "tools.flat_paper_recovery_transition._service_pid",
                return_value=7654,
            ),
            mock.patch(
                "tools.flat_paper_recovery_transition.execute_flat_handoff",
                return_value="PRECHECK_ONLY: no signal",
            ) as transition,
        ):
            runtime.return_value.run.return_value = blocked
            self.assertEqual(shutdown.main(["all", flag]), 1)
            runtime.return_value.run.assert_called_once_with("all")
            callback = runtime.call_args.kwargs["dual_orphan_handoff"]
            self.assertTrue(callable(callback))
            callback()
            kwargs = transition.call_args.kwargs
            self.assertEqual(kwargs["expected_pid"], 7654)
            self.assertTrue(kwargs["execute"])
            self.assertTrue(kwargs["dual_orphan_incident_20261103"])
            self.assertEqual(kwargs["expected_build_sha"],
                             "f100ef369a1105443332b5729b558464c27be48f")
        with mock.patch.object(shutdown, "RuntimeShutdown") as ordinary:
            ordinary.return_value.run.return_value = blocked
            self.assertEqual(shutdown.main([]), 1)
            self.assertIsNone(ordinary.call_args.kwargs["dual_orphan_handoff"])

    def test_main_defaults_to_full_scope_and_notifies_result(self):
        result = shutdown.ShutdownResult("all", True, "Runtime STOPPED.", runtime_stopped=True)
        with mock.patch.object(shutdown.RuntimeShutdown, "run", return_value=result) as run, \
                mock.patch.object(shutdown, "_notify") as notify:
            self.assertEqual(shutdown.main([]), 0)
            self.assertEqual(shutdown.main(["scanner", "--notify-chat", "42"]), 0)
        self.assertEqual([c.args[0] for c in run.call_args_list], ["all", "scanner"])
        notify.assert_called_once_with("42", "✅ Остановлено: сканер, робот, Telegram и backend.")

    def test_blocked_result_is_nonzero_with_owner_blocker_text(self):
        blocked = shutdown.ShutdownResult("all", False, "STOP BLOCKED: Robot is busy")
        stream = io.StringIO()
        with mock.patch.object(shutdown.RuntimeShutdown, "run", return_value=blocked), \
                mock.patch("sys.stdout", stream):
            self.assertEqual(shutdown.main([]), 1)
        output = stream.getvalue()
        self.assertIn("[STOP] starting scope=all", output)
        self.assertIn("STOP BLOCKED: Robot is busy", output)
        self.assertIn("steps=", output)
        self.assertEqual(shutdown.owner_text(blocked), "⛔ Остановка не выполнена: Robot is busy")

    def test_unexpected_cli_crash_is_printed_and_nonzero(self):
        stream = io.StringIO()
        with mock.patch.object(shutdown.RuntimeShutdown, "run", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdout", stream):
            self.assertEqual(shutdown.main([]), 2)
        output = stream.getvalue()
        self.assertIn("[STOP CRASH] RuntimeError: boom", output)
        self.assertIn("Traceback", output)

    def test_desktop_wrapper_runs_full_scope_module(self):
        launcher = (ROOT / "stop_robot_runtime.bat").read_text()
        self.assertIn('"%~dp0venv\\Scripts\\python.exe" -m tools.stop_robot_runtime', launcher)


if __name__ == "__main__":
    unittest.main()
