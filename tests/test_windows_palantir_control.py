import subprocess
import contextlib
import sys
import os
import unittest
from unittest.mock import patch
from tools import windows_palantir_control as p


class DemandControlTests(unittest.TestCase):
    def setUp(self):
        self.env = {"SystemRoot": r"C:\Windows", "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
                    "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "secret", "GITHUB_TOKEN": "secret"}
        self.calls = []

    def result(self, status, code=0):
        def run(argv, **kwargs):
            self.calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, code, stdout=status, stderr="")
        return run

    @unittest.skipUnless(os.name == "nt", "Windows account resolution required")
    def test_owner_sid_resolution(self):
        script = p._SCRIPT.split("    $owner = $task.Principal.UserId", 1)[1].split("    if ($task.Principal.LogonType", 1)[0]
        prefix = "$ErrorActionPreference = 'Stop'\n$identity = [Security.Principal.WindowsIdentity]::GetCurrent()\n"
        for owner in ("$identity.User.Value", "$identity.Name", "($identity.Name.Split('\\')[-1])"):
            with self.subTest(owner=owner):
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     prefix + "$owner = " + owner + "\n" + script],
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
        for owner in ("'S-1-5-18'", "'BybitScanner-nonexistent-owner-4c210a48'"):
            with self.subTest(owner=owner):
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     prefix + "$owner = " + owner + "\n" + script],
                    capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)

    def test_linux_not_touched(self):
        self.assertEqual(p.ensure(platform="posix", runner=self.result("TASK_RUNNING"),
                                  env=self.env), "NOT_APPLICABLE")
        self.assertEqual(self.calls, [])

    def test_serial_demand_and_safe_output(self):
        self.assertEqual(p.ensure(platform="nt", runner=self.result("TASK_START_REQUESTED"),
                                  env=self.env), "TASK_START_REQUESTED")
        args, kwargs = self.calls[0]
        self.assertIn("$start = $true", args[-1])
        self.assertIn("IgnoreNew", args[-1])
        self.assertIn("Start-ScheduledTask -InputObject $task", args[-1])
        self.assertNotIn("GITHUB_TOKEN", kwargs["env"])
        self.assertNotIn("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN", kwargs["env"])
        self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(p.ensure(platform="nt", runner=self.result("TASK_RUNNING"),
                                  env=self.env), "TASK_RUNNING")
        self.assertEqual(p.ensure(platform="nt", runner=self.result("unexpected secret"),
                                  env=self.env), "TASK_UNPROVEN")

    def test_status_never_submits_and_failed_submission_not_retried(self):
        self.assertEqual(p.ensure(start=False, platform="nt", runner=self.result("TASK_READY"),
                                  env=self.env), "TASK_READY")
        self.assertTrue(self.calls[0][0][-1].startswith("$start = $false"))
        self.assertEqual(p.ensure(platform="nt", runner=self.result("TASK_UNPROVEN", 2),
                                  env=self.env), "TASK_UNPROVEN")
        self.assertEqual(len(self.calls), 2)

    def test_sidecar_failure_does_not_raise_to_trading(self):
        def failed():
            raise OSError("secret")
        lines = []
        p.report_after_start(out=lines.append, control=failed)
        p.report_after_start(out=lines.append, control=lambda: "TASK_UNPROVEN")
        self.assertEqual(lines, ["PALANTIR_TASK=TASK_UNPROVEN"])

    def test_runtime_hook_only_after_confirmed_robot_start(self):
        from tests.test_runtime_intent_bootstrap import FakeWorld, ROOT, _converged
        from tools.runtime_intent import expected_database_identity
        for intent, success, expected in (("ROBOT", True, 1),
                                           ("ALL", True, 1),
                                           ("SCANNER", True, 0),
                                           ("ROBOT", False, 0)):
            world = FakeWorld(expected_database_identity(ROOT, {}))
            world.backend = world.backend_health()
            world.telegram = world.telegram_health()
            world.intent_reply = _converged(intent) if success else OSError("lost")
            calls = []
            result = world.bootstrap(diagnostic_start=lambda **kw: calls.append(kw)).execute(intent)
            self.assertEqual(result.ok, success)
            self.assertEqual(len(calls), expected)
            self.assertEqual(len(world.posts), 1)

    def test_component_control_hook_only_on_success(self):
        from pathlib import Path
        from tools import component_control as cc
        for action, success, expected in (("start-robot", True, 1),
                                           ("autopilot-paper-auto", True, 1),
                                           ("robot-stop", True, 0),
                                           ("autopilot-paper-auto", False, 0)):
            calls = []
            with patch.object(cc, "execute", return_value="confirmed",
                              side_effect=None if success else cc.ControlBlocked("blocked")):
                code = cc.run(action, sha="a"*40, root=Path.cwd(), env={},
                              diagnostic_start=lambda: calls.append(True))
            self.assertEqual(code, 0 if success else 2)
            self.assertEqual(len(calls), expected)

    def test_production_wrappers_supply_callback_without_test_side_effects(self):
        from tools import runtime_intent as rt
        for intent in ("ALL", "ROBOT", "SCANNER"):
            with patch.object(rt, "RuntimeIntentBootstrap") as bootstrap, \
                 patch("tools.windows_lifecycle.lifecycle_lock", return_value=contextlib.nullcontext()):
                bootstrap.return_value.run.return_value = 0
                self.assertEqual(rt.main([intent]), 0)
                self.assertIs(bootstrap.call_args.kwargs["diagnostic_start"], p.report_after_start)
            with patch.object(rt, "RuntimeIntentBootstrap") as bootstrap:
                rt.execute_runtime_intent(intent, require_telegram=False)
                self.assertIs(bootstrap.call_args.kwargs["diagnostic_start"], p.report_after_start)

    def test_release_start_preserves_postcondition_gate(self):
        from tools import windows_release as release, runtime_intent as rt
        for ready in (True, False):
            r = rt.BootstrapResult("ALL", rt.OUTCOME_READY, "test",
                                   final={"robot": "READY", "scanner": "RUNNING",
                                          "protection": "HEALTHY" if ready else "UNKNOWN"})
            with patch.object(sys, "argv", ["-c", "a"*40]), \
                 patch.object(rt, "RuntimeIntentBootstrap") as bootstrap:
                bootstrap.return_value.execute.return_value = r
                with self.assertRaises(SystemExit) as result:
                    exec(release.START_CODE, {})
                self.assertEqual(result.exception.code, 0 if ready else 2)
                self.assertIs(bootstrap.call_args.kwargs["diagnostic_start"], p.report_after_start)


if __name__ == "__main__":
    unittest.main()
