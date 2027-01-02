"""Safety regression tests for standalone Windows VPS Manager commands."""
from __future__ import annotations

import io
import os
import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools.windows_vps_manager import (ACTIONS, VPSManager, OverviewTracker, local_git_observation, local_paper_root, control_ssh_command,
                                       preferred_route, parse_args, ssh_command,
                                       remember_request_id, recover_last_request_id, run_cli,
                                       known_windows_device, preferred_key, PREFLIGHT,
                                       manager_version, manager_title, watch_owner_request,
                                       run_readonly_ssh_with_laptop_agent_recovery,
                                       LAPTOP_AGENT_FINGERPRINT)


class TestWindowsVpsManager(unittest.TestCase):
    def test_manager_title_displays_newer_build_number_and_exact_short_sha(self):
        sha = "600d472d3221441b89fadc7e0ea5552d931beae5"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "desktop-build-sha.txt").write_text(
                sha + "\n", encoding="ascii")
            (Path(folder) / "desktop-build-number.txt").write_text(
                "126\n", encoding="ascii")
            with (patch.object(sys, "frozen", True, create=True),
                  patch.object(sys, "_MEIPASS", folder, create=True)):
                self.assertEqual(manager_version(), "v126 (" + sha[:12] + ")")
                self.assertEqual(
                    manager_title(), "BybitScanner VPS Manager — v126 (" +
                    sha[:12] + ") — PAPER")
                (Path(folder) / "desktop-build-number.txt").write_text(
                    "127\n", encoding="ascii")
                self.assertEqual(manager_version(), "v127 (" + sha[:12] + ")")

    def test_manager_version_unknown_for_missing_or_invalid_build_markers(self):
        sha = "600d472d3221441b89fadc7e0ea5552d931beae5"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(sys, "frozen", True, create=True),
                  patch.object(sys, "_MEIPASS", folder, create=True)):
                self.assertEqual(manager_version(), "UNKNOWN")
                (root / "desktop-build-sha.txt").write_text(
                    sha, encoding="ascii")
                self.assertEqual(manager_version(), "UNKNOWN")
                for bad in ("", "0", "-5", "1.2", "01", "abc", "9" * 13):
                    (root / "desktop-build-number.txt").write_text(
                        bad, encoding="ascii")
                    self.assertEqual(manager_version(), "UNKNOWN")
                (root / "desktop-build-number.txt").write_text(
                    "128", encoding="ascii")
                for bad in ("", "f" * 39, "f" * 40 + " injected", "G" * 40):
                    (root / "desktop-build-sha.txt").write_text(
                        bad, encoding="ascii")
                    self.assertEqual(manager_version(), "UNKNOWN")

    def test_source_launch_identifies_development_build(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(manager_version(), "DEV")
            self.assertIn("— DEV — PAPER", manager_title())

    def test_all_actions_use_strict_ssh_and_no_interactive_passwords(self) -> None:
        for action in ACTIONS:
            with self.subTest(action=action):
                command = ssh_command("vps.example.org", "bybitscanner", action)
                self.assertEqual(command[0], "ssh")
                self.assertIn("StrictHostKeyChecking=yes", command)
                self.assertIn("BatchMode=yes", command)
                self.assertEqual(command[-2], "bybitscanner@vps.example.org")
                self.assertEqual(command[-1], ACTIONS[action])

    def test_no_write_actions_or_arbitrary_shell(self) -> None:
        for action, remote in ACTIONS.items():
            with self.subTest(action=action):
                self.assertNotIn("systemctl stop", remote)
                self.assertNotIn("systemctl start", remote)
                self.assertNotIn("git pull", remote)
                self.assertNotIn("git reset", remote)
                self.assertNotIn("rm -", remote)
        with self.assertRaises(ValueError):
            ssh_command("vps.example.org", "bybitscanner", "rm -rf /")

    def test_status_action_fails_on_first_unavailable_service(self) -> None:
        # Even if the last service exists, a failure from an earlier
        # systemctl call must propagate to SSH and the GUI status indicator.
        command = ssh_command("vps.example.org", "bybitscanner", "Состояние")
        remote = command[-1]
        self.assertTrue(remote.startswith("set -e; "), remote)
        self.assertEqual(remote, ACTIONS["Состояние"])
        self.assertEqual(remote.count("systemctl show "), 3)
        self.assertNotIn("systemctl start", remote)
        self.assertNotIn("systemctl stop", remote)

    def test_paper_diagnostics_and_update_preflight_fail_on_early_errors(self) -> None:
        # A failed Git inspection or systemctl query must not be masked by
        # a later successful health response in the same SSH command.
        for action in ("Диагностика PAPER", "Предпроверка обновления"):
            with self.subTest(action=action):
                remote = ssh_command("vps.example.org", "bybitscanner", action)[-1]
                self.assertTrue(remote.startswith("set -e; "), remote)
                self.assertEqual(remote, ACTIONS[action])
                self.assertNotIn("systemctl start", remote)
                self.assertNotIn("systemctl stop", remote)


    def _pinned_laptop_command_for_agent_test(self):
        from tools.windows_vps_manager import Path as ManagerPath
        return ["ssh", "-F", "none", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
                "-i", str(ManagerPath.home() / ".ssh" / "bybitscanner_laptop"),
                "root@83.217.213.181", "echo SSH_OK"]

    def test_laptop_readonly_publickey_failure_starts_stopped_manual_agent_once(self):
        cmd = self._pinned_laptop_command_for_agent_test()
        replies = [
            subprocess.CompletedProcess(cmd, 255, "", "Permission denied (publickey,password)."),
            subprocess.CompletedProcess(["powershell", "Get-Service"], 0, "Stopped/Manual\n", ""),
            subprocess.CompletedProcess(["powershell", "Start-Service"], 0, "", ""),
            subprocess.CompletedProcess(["ssh-add", "-l"], 0,
                "256 " + LAPTOP_AGENT_FINGERPRINT + " bybitscanner-laptop (ED25519)\n", ""),
            subprocess.CompletedProcess(cmd, 0, "SSH_OK\n", ""),
        ]
        with (patch("tools.windows_vps_manager.known_windows_device", return_value="laptop"),
              patch("tools.windows_vps_manager.subprocess.run", side_effect=replies) as runner):
            result, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                cmd, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(recovery, "SSH_AGENT_RECOVERY=RETRY_ONCE_OK")
        self.assertEqual(runner.call_count, 5)
        self.assertEqual(runner.call_args_list[0].args[0], cmd)
        self.assertEqual(runner.call_args_list[-1].args[0], cmd)
        self.assertIn("Get-Service -Name ssh-agent",
                      runner.call_args_list[1].args[0][-1])
        self.assertIn("Start-Service -Name ssh-agent",
                      runner.call_args_list[2].args[0][-1])
        self.assertEqual(runner.call_args_list[3].args[0][-1], "-l")

    def test_laptop_agent_does_not_retry_on_banner_timeout_or_different_device(self):
        cmd = self._pinned_laptop_command_for_agent_test()
        for profile, command, err in (
            ("laptop", cmd, "Connection timed out during banner exchange"),
            ("pc", cmd, "Permission denied (publickey,password)"),
            ("laptop", [*cmd[:-2], "root@212.193.14.116", cmd[-1]],
             "Permission denied (publickey,password)"),
        ):
            with self.subTest(profile=profile, target=command[-2], err=err):
                reply = subprocess.CompletedProcess(command, 255, "", err)
                with (patch("tools.windows_vps_manager.known_windows_device",
                            return_value=profile),
                      patch("tools.windows_vps_manager.subprocess.run",
                            return_value=reply) as runner):
                    result, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                        command, capture_output=True, check=False)
                self.assertIs(result, reply)
                self.assertEqual(recovery, "")
                runner.assert_called_once()

    def test_laptop_agent_cannot_start_if_not_stopped_manual(self):
        cmd = self._pinned_laptop_command_for_agent_test()
        result = subprocess.CompletedProcess(cmd, 255, "", "Permission denied (publickey)")
        cases = (
            ("Running/Manual", 0, "BLOCKED_SERVICE_NOT_STOPPED_MANUAL"),
            ("Stopped/Disabled", 0, "BLOCKED_SERVICE_NOT_STOPPED_MANUAL"),
            ("Stopped/Manual", 1, "BLOCKED_SERVICE_STATUS_UNKNOWN"),
        )
        for service_out, code, expected in cases:
            with self.subTest(service=service_out, code=code):
                with (patch("tools.windows_vps_manager.known_windows_device",
                            return_value="laptop"),
                      patch("tools.windows_vps_manager.subprocess.run",
                            side_effect=[result, subprocess.CompletedProcess(
                                ["powershell", "Get-Service"], code, service_out, "SECRET")]) as runner):
                    reply, state = run_readonly_ssh_with_laptop_agent_recovery(
                        cmd, capture_output=True)
                self.assertIs(reply, result)
                self.assertEqual(state, "SSH_AGENT_RECOVERY=" + expected)
                self.assertEqual(runner.call_count, 2)
                self.assertNotIn("SECRET", state)

    def test_laptop_agent_start_denied_and_missing_identity_fail_closed(self):
        cmd = self._pinned_laptop_command_for_agent_test()
        denied = subprocess.CompletedProcess(cmd, 255, "", "Permission denied (publickey,password)")
        status = subprocess.CompletedProcess(["powershell"], 0, "Stopped/Manual", "")
        for start_code, expected_calls, expected in (
            (1, 3, "BLOCKED_SERVICE_START_FAILED"),
            (0, 4, "BLOCKED_PINNED_KEY_NOT_IN_AGENT"),
        ):
            replies = [denied, status,
                       subprocess.CompletedProcess(["powershell"], start_code, "", "ACCESS DENIED")]
            if start_code == 0:
                replies.append(subprocess.CompletedProcess(
                    ["ssh-add"], 0, "256 SHA256:untrusted different-key (ED25519)", ""))
            with self.subTest(start_code=start_code):
                with (patch("tools.windows_vps_manager.known_windows_device",
                            return_value="laptop"),
                      patch("tools.windows_vps_manager.subprocess.run",
                            side_effect=replies) as runner):
                    reply, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                        cmd, capture_output=True)
                self.assertIs(reply, denied)
                self.assertEqual(recovery, "SSH_AGENT_RECOVERY=" + expected)
                self.assertEqual(runner.call_count, expected_calls)
                self.assertNotIn("ACCESS DENIED", recovery)

    def test_failed_ssh_and_timeout_are_not_reported_as_success(self) -> None:
        for result, expected in (
            (subprocess.CompletedProcess(["ssh"], 0, stdout="healthy", stderr=""), "observed"),
            (subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="denied"), "failure"),
        ):
            with self.subTest(exit_code=result.returncode):
                state = SimpleNamespace(events=queue.Queue())
                with patch("tools.windows_vps_manager.subprocess.run", return_value=result):
                    VPSManager.worker(state, ["ssh", "example"])
                kind, output = state.events.get_nowait()
                self.assertEqual(kind, expected)
                self.assertIn(f"Exit code: {result.returncode}", output)

        state = SimpleNamespace(events=queue.Queue())
        with patch("tools.windows_vps_manager.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("ssh", 45)):
            VPSManager.worker(state, ["ssh", "example"])
        kind, output = state.events.get_nowait()
        self.assertEqual(kind, "failure")
        self.assertIn("TimeoutExpired", output)

    def test_status_bar_distinguishes_failures_from_success(self) -> None:
        for kind, expected in (("failure", "Ошибка"), ("success", "Успешно"),
                               ("failed", "Операция завершилась ошибкой"),
                               ("unproven", "Результат не доказан")):
            with self.subTest(kind=kind):
                status = Mock()
                button = Mock()
                fake = SimpleNamespace(
                    events=queue.Queue(), write_result=Mock(), status=status,
                    buttons=[button], after=Mock(), drain=Mock(), busy=True,
                    target=Mock(get=Mock(return_value="PC")),
                    command_target="VPS", expire_overviews=Mock(),
                    invalidate_overview=Mock(), poll_overviews=Mock(),
                )
                fake.events.put((kind, "diagnostic output"))
                VPSManager.drain(fake)
                self.assertFalse(fake.busy)
                self.assertTrue(status.set.call_args.args[0].startswith(expected))
                button.state.assert_called_with(["!disabled"])
                fake.write_result.assert_called_once_with("diagnostic output")
                fake.invalidate_overview.assert_called_once_with("VPS")
                self.assertIsNone(fake.command_target)

    def test_git_actions_are_safe_directory_scoped(self) -> None:
        for action, remote in ACTIONS.items():
            if "git " in remote:
                with self.subTest(action=action):
                    self.assertNotIn("git -C", remote)
                    self.assertIn("git -c safe.directory=/opt/BybitScanner -C /opt/BybitScanner", remote)
                    self.assertNotIn("config --global", remote)

    def test_gitless_installed_release_is_observable_without_false_clean_claim(self) -> None:
        for name in ("Git / локальные изменения", "Предпроверка обновления"):
            with self.subTest(name=name):
                remote = ACTIONS[name]
                self.assertTrue(remote.startswith("set -e; "))
                self.assertIn("test -e /opt/BybitScanner/.git", remote)
                self.assertIn("GIT_WORKTREE=ABSENT", remote)
                self.assertIn("GIT_STATUS=UNKNOWN", remote)
                self.assertIn("/api/health", remote)
                self.assertNotIn("git pull", remote)
                self.assertNotIn("git reset", remote)
        self.assertIn("DEPLOY_PREFLIGHT=NOT_PROVEN", ACTIONS["Предпроверка обновления"])

    def test_explicit_key_is_offered_and_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "bybitscanner_laptop"
            key.write_text("", encoding="utf-8")
            command = ssh_command("vps.example.org", "bybitscanner", "Состояние", str(key))
            self.assertEqual(command[command.index("-i") + 1], str(key))
            self.assertIn("IdentitiesOnly=yes", command)
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertEqual(command[-2], "bybitscanner@vps.example.org")
            self.assertEqual(command[-1], ACTIONS["Состояние"])

    def test_without_key_command_is_unchanged(self) -> None:
        self.assertEqual(
            ssh_command("vps.example.org", "bybitscanner", "Состояние"),
            ssh_command("vps.example.org", "bybitscanner", "Состояние", "   "),
        )
        self.assertNotIn("-i", ssh_command("vps.example.org", "bybitscanner", "Состояние"))

    def test_missing_key_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                ssh_command(
                    "vps.example.org", "bybitscanner", "Состояние",
                    str(Path(folder) / "absent_key"),
                )

    def test_shortcut_arguments_prefill_fields(self) -> None:
        args = parse_args(["--host", "vps.example.org", "--user", "vpsmanager", "--key", "C:/k"])
        self.assertEqual((args.host, args.user, args.key), ("vps.example.org", "vpsmanager", "C:/k"))
        defaults = parse_args([])
        self.assertEqual((defaults.host, defaults.user, defaults.key), ("", "bybitscanner", None))
        # Unknown switches must not crash a windowed executable.
        self.assertEqual(parse_args(["--bogus", "x"]).host, "")

    def test_invalid_remote_targets_rejected(self) -> None:
        for hostname, user in [
            ("-oProxyCommand=evil", "bybitscanner"),
            ("hostname;id", "bybitscanner"),
            ("host with spaces", "bybitscanner"),
            ("host", "root;id"),
            ("", "bybitscanner"),
            ("host", "-root"),
        ]:
            with self.subTest(hostname=hostname, user=user):
                with self.assertRaises(ValueError):
                    ssh_command(hostname, user, "Состояние")


    def test_owner_controls_share_validated_ssh_route_with_read_only_manager(self):
        request = "1" * 32
        cmd = control_ssh_command("bybitscanner-vps", "", "", "update",
                                  sha="a" * 40, request_id=request,
                                  origin="win-OWNER-PC")
        self.assertEqual(cmd[-2], "bybitscanner-vps")
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("tools.vps_owner_control submit update", cmd[-1])
        self.assertIn("--request-id " + request, cmd[-1])
        self.assertIn("win-OWNER-PC", cmd[-1])
        start = control_ssh_command("bybitscanner-vps", "", "", "start",
                                    sha="installed", request_id=request)
        self.assertIn("submit start installed", start[-1])
        self.assertIn("tools.vps_owner_control status " + request,
                      control_ssh_command("bybitscanner-vps", "", "", "status",
                                          request_id=request)[-1])

    def test_every_owner_command_enters_repository_before_module_import(self):
        request = "1" * 32
        for mode, sha in (
            ("update", "a" * 40),
            ("start", "installed"),
            ("stop", "installed"),
            ("update-and-start", "a" * 40),
            ("status", ""),
            ("list", ""),
        ):
            with self.subTest(mode=mode):
                command = control_ssh_command(
                    "bybitscanner-vps", "", "", mode, sha=sha,
                    request_id=request if mode != "list" else "",
                )
                self.assertEqual(command[-2], "bybitscanner-vps")
                self.assertTrue(
                    command[-1].startswith(
                        "cd /opt/BybitScanner && "
                        "/opt/BybitScanner/venv/bin/python -m tools.vps_owner_control "
                    ),
                    command[-1],
                )

    def test_owner_control_blocks_injection_and_unapproved_target(self):
        for name, args in (
            ("missing_sha", dict(operation="update", sha="", request_id="1"*32)),
            ("bad_sha", dict(operation="update", sha="x"*40, request_id="1"*32)),
            ("bad_request", dict(operation="stop", sha="installed", request_id="bad")),
            ("bad_mode", dict(operation="reset", sha="a"*40, request_id="1"*32)),
            ("bad_origin", dict(operation="start", sha="installed", request_id="1"*32,
                                origin="win; echo bad")),
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    control_ssh_command("bybitscanner-vps", "", "", **args)

    def test_completed_journal_entries_have_independent_copy_targets(self):
        fake = SimpleNamespace(log=Mock(), _copy_seq=0, copy_result=Mock())
        first = "PREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED\\nfirst"
        second = "REQUEST_ID=abc\\nSTATUS=FINISHED_OK\\nsecond"
        VPSManager.write_result(fake, first)
        VPSManager.write_result(fake, second)
        self.assertEqual(fake._copy_seq, 2)
        self.assertEqual(fake.log.tag_bind.call_count, 2)
        self.assertEqual(fake.log.insert.call_args_list[0].args[1], first + "\n")
        self.assertEqual(fake.log.insert.call_args_list[1].args[1],
                         "📋 Скопировать результат")
        self.assertEqual(fake.log.insert.call_args_list[2].args[1], "\n\n")
        self.assertEqual(fake.log.insert.call_args_list[3].args[1], second + "\n")
        self.assertEqual(fake.log.insert.call_args_list[4].args[1],
                         "📋 Скопировать результат")
        self.assertEqual(fake.log.insert.call_args_list[5].args[1], "\n\n")
        self.assertNotEqual(
            fake.log.tag_bind.call_args_list[0].args[0],
            fake.log.tag_bind.call_args_list[1].args[0],
        )
        fake.log.tag_bind.call_args_list[0].args[2](None)
        fake.log.tag_bind.call_args_list[1].args[2](None)
        self.assertEqual([c.args for c in fake.copy_result.call_args_list],
                         [(first, "copy_result_1"), (second, "copy_result_2")])
        self.assertEqual(fake.log.see.call_count, 2)

    def test_copy_result_uses_only_one_result_and_no_remote_call(self):
        fake = SimpleNamespace(
            clipboard_clear=Mock(), clipboard_append=Mock(),
            update_idletasks=Mock())
        output = "Preflight\\nline 1\\nline 2\\nfull output"
        VPSManager.copy_result(fake, output)
        fake.clipboard_clear.assert_called_once_with()
        fake.clipboard_append.assert_called_once_with(output)
        fake.update_idletasks.assert_called_once_with()

    def test_successful_copy_shows_green_confirmation_for_only_that_entry(self):
        log = Mock()
        log.index.return_value = "7.0"
        fake = SimpleNamespace(
            clipboard_clear=Mock(), clipboard_append=Mock(),
            update_idletasks=Mock(), log=log)
        output = "Preflight\nwhole result"
        VPSManager.copy_result(fake, output, "copy_result_2")
        fake.clipboard_append.assert_called_once_with(output)
        log.replace.assert_called_once_with(
            "7.0", "copy_result_2.last", "✓ Скопировано", "copy_result_2")
        log.tag_configure.assert_called_once_with(
            "copy_result_2", foreground="#17803d", underline=False)
        self.assertEqual(log.configure.call_args_list[0].kwargs["state"], "normal")
        self.assertEqual(log.configure.call_args_list[-1].kwargs["state"], "disabled")

    def test_failed_clipboard_copy_does_not_show_success(self):
        from tkinter import TclError
        fake = SimpleNamespace(
            clipboard_clear=Mock(),
            clipboard_append=Mock(side_effect=TclError("clipboard unavailable")),
            update_idletasks=Mock(), log=Mock())
        with patch("tools.windows_vps_manager.messagebox.showerror") as error:
            VPSManager.copy_result(fake, "result", "copy_result_1")
        error.assert_called_once()
        fake.log.replace.assert_not_called()
        fake.log.tag_configure.assert_not_called()

    def test_list_readonly_empty_is_not_monolith_success(self):
        cmd = ["ssh", "list-only"]
        cases = (
            (0, "", "", "observed", "REQUEST_LIST=EMPTY"),
            (0, "bybitscanner-owner-abc.service loaded active exited", "",
             "observed", "bybitscanner-owner-abc"),
            (255, "", "banner exchange timeout SECRET", "unproven",
             "LIST_FAILURE_CLASS=SSH_BANNER_FAILURE"),
            (2, "REQUEST_LIST=UNPROVEN", "secret message", "unproven",
             "LIST_FAILURE_CLASS=REMOTE_COMMAND_FAILED"),
        )
        for exit_code, stdout, stderr, expected_kind, expected_text in cases:
            with self.subTest(code=exit_code, stdout=stdout):
                fake = SimpleNamespace(events=queue.Queue())
                reply = subprocess.CompletedProcess(cmd, exit_code, stdout, stderr)
                with patch("tools.windows_vps_manager.subprocess.run",
                           return_value=reply) as remote:
                    VPSManager.worker_control(fake, cmd, "list", "")
                remote.assert_called_once()
                kind, output = fake.events.get_nowait()
                self.assertEqual(kind, expected_kind)
                self.assertIn(expected_text, output)
                self.assertNotIn("SECRET", output)
                self.assertNotIn("secret message", output)

    def test_list_transport_timeout_remains_unknown_without_retry(self):
        cmd = ["ssh", "list-only"]
        fake = SimpleNamespace(events=queue.Queue())
        with patch("tools.windows_vps_manager.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("ssh", 35)) as remote:
            VPSManager.worker_control(fake, cmd, "list", "")
        remote.assert_called_once()
        kind, output = fake.events.get_nowait()
        self.assertEqual(kind, "unproven")
        self.assertIn("LIST_FAILURE_CLASS=SSH_CLIENT_TIMEOUT", output)
        self.assertNotIn("повторять операцию нельзя", output)

    def test_sha_paste_accepts_exact_40_hex_and_focuses_field(self):
        entry = Mock()
        target = "940ab0aea54307e7b1da9cfda6475bb9476d8140"
        fake = SimpleNamespace(clipboard_get=Mock(return_value=target.upper() + "\n"),
                               sha=Mock(), sha_entry=entry)
        VPSManager.paste_sha(fake)
        fake.sha.set.assert_called_once_with(target)
        entry.icursor.assert_called_once_with("end")
        entry.focus_set.assert_called_once_with()

    def test_sha_paste_rejects_bad_clipboard_without_overwriting_field(self):
        from tkinter import TclError
        for value in ("", "f" * 39, "g" * 40, None):
            with self.subTest(value=value):
                clipboard = (Mock(side_effect=TclError("clipboard unavailable"))
                             if value is None else Mock(return_value=value))
                fake = SimpleNamespace(clipboard_get=clipboard, sha=Mock(),
                                       sha_entry=Mock())
                with patch("tools.windows_vps_manager.messagebox.showerror") as err:
                    VPSManager.paste_sha(fake)
                err.assert_called_once()
                fake.sha.set.assert_not_called()

    def test_sha_hotkey_works_in_english_and_russian_layout(self):
        for keysym, keycode in (("v", 86), ("V", 86), ("Cyrillic_em", 0),
                                ("unknown", 86)):
            fake = SimpleNamespace(paste_sha=Mock())
            event = SimpleNamespace(keysym=keysym, keycode=keycode, widget=Mock())
            self.assertEqual(VPSManager.paste_sha_hotkey(fake, event), "break")
            fake.paste_sha.assert_called_once_with(event.widget)
        fake = SimpleNamespace(paste_sha=Mock())
        self.assertIsNone(VPSManager.paste_sha_hotkey(
            fake, SimpleNamespace(keysym="x", keycode=88)))
        fake.paste_sha.assert_not_called()

    def test_generic_entry_paste_handles_russian_layout_and_selection(self):
        from tkinter import TclError
        entry = Mock()
        entry.delete.side_effect = TclError("no selection")
        fake = SimpleNamespace(clipboard_get=Mock(return_value="83.217.213.181"))
        event = SimpleNamespace(keysym="Cyrillic_em", keycode=0, widget=entry)
        self.assertEqual(VPSManager.paste_text_hotkey(fake, event), "break")
        entry.insert.assert_called_once_with("insert", "83.217.213.181")
        entry = Mock()
        fake.clipboard_get = Mock(return_value="root")
        event = SimpleNamespace(keysym="v", keycode=86, widget=entry)
        self.assertEqual(VPSManager.paste_text_hotkey(fake, event), "break")
        entry.delete.assert_called_once_with("sel.first", "sel.last")
        entry.insert.assert_called_once_with("insert", "root")
        entry.reset_mock()
        self.assertIsNone(VPSManager.paste_text_hotkey(
            fake, SimpleNamespace(keysym="x", keycode=88, widget=entry)))
        entry.insert.assert_not_called()

    def test_visible_id_paste_copies_32_hex_characters_to_entry_without_ssh(self):
        request = "ABCDEF0123456789ABCDEF0123456789"
        entry = Mock()
        fake = SimpleNamespace(
            clipboard_get=Mock(return_value=request + "\n"),
            request_id=Mock(), request_id_entry=entry)
        VPSManager.paste_request_id(fake)
        fake.request_id.set.assert_called_once_with(request.lower())
        entry.icursor.assert_called_once_with("end")
        entry.focus_set.assert_called_once_with()

    def test_id_paste_rejects_invalid_clipboard_without_overwriting_entry(self):
        from tkinter import TclError
        for value in ("", "status", "f" * 31, None):
            with self.subTest(value=value):
                clipboard = (Mock(side_effect=TclError("clipboard unavailable"))
                             if value is None else Mock(return_value=value))
                fake = SimpleNamespace(
                    clipboard_get=clipboard, request_id=Mock(),
                    request_id_entry=Mock())
                with patch("tools.windows_vps_manager.messagebox.showerror") as err:
                    VPSManager.paste_request_id(fake)
                err.assert_called_once()
                fake.request_id.set.assert_not_called()
                fake.request_id_entry.icursor.assert_not_called()

    def test_id_ctrl_v_works_with_english_and_russian_layout(self):
        for keysym, keycode in (("v", 86), ("V", 86), ("Cyrillic_em", 0),
                                ("unknown", 86)):
            with self.subTest(keysym=keysym):
                fake = SimpleNamespace(paste_request_id=Mock())
                event = SimpleNamespace(keysym=keysym, keycode=keycode)
                self.assertEqual(VPSManager.paste_request_id_hotkey(fake, event),
                                 "break")
                fake.paste_request_id.assert_called_once_with()
        fake = SimpleNamespace(paste_request_id=Mock())
        result = VPSManager.paste_request_id_hotkey(
            fake, SimpleNamespace(keysym="a", keycode=65))
        self.assertIsNone(result)
        fake.paste_request_id.assert_not_called()

    def test_status_gui_uses_explicit_exact_id_across_devices_read_only(self):
        request = "a" * 32
        fake = SimpleNamespace(
            target=Mock(get=Mock(return_value="VPS")),
            busy=False, sha=Mock(), request_id=Mock(), last_request_id="b" * 32,
            host=Mock(), user=Mock(), key=Mock(), origin="win-pc-test",
            status=Mock(), buttons=[Mock()], write=Mock(),
            worker_control=Mock(),
        )
        fake.sha.get.return_value = ""
        fake.request_id.get.return_value = request
        fake.host.get.return_value = "bybitscanner-vps"
        fake.user.get.return_value = ""
        fake.key.get.return_value = ""
        with (patch("tools.windows_vps_manager.control_ssh_command",
                    return_value=["ssh", "status-only"]) as cmd,
              patch("tools.windows_vps_manager.threading.Thread") as worker):
            VPSManager.run_control(fake, "status")
        cmd.assert_called_once()
        self.assertEqual(cmd.call_args.args[3], "status")
        self.assertEqual(cmd.call_args.kwargs["request_id"], request)
        self.assertNotEqual(cmd.call_args.kwargs["request_id"],
                            fake.last_request_id)
        worker.assert_called_once()
        self.assertEqual(worker.call_args.kwargs["args"][1:], ("status", request))
        fake.buttons[0].state.assert_called_once_with(["disabled"])

    def test_overview_pc_never_uses_ssh(self):
        fake = SimpleNamespace(events=Mock())
        with (patch("tools.command_center_observation.observe_contour", return_value={}) as observe,
              patch("tools.command_center_observation.validated_contour", return_value={}),
              patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery") as ssh):
            VPSManager.worker_overview(fake, "PC", None, 1)
        observe.assert_called_once_with()
        ssh.assert_not_called()
        fake.events.put.assert_called_once_with(("overview-PC", (1, "{}")))

    def test_overview_vps_never_reads_local_runtime(self):
        fake = SimpleNamespace(events=Mock())
        command = ["ssh", "fixed-read-only-command"]
        with (patch("tools.command_center_observation.observe_contour") as observe,
              patch("tools.command_center_observation.validated_contour", return_value={}),
              patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                    return_value=(SimpleNamespace(returncode=0, stdout="{}"), "")) as ssh):
            VPSManager.worker_overview(fake, "VPS", command, 2)
        observe.assert_not_called()
        self.assertEqual(ssh.call_args.args[0], command)
        fake.events.put.assert_called_once_with(("overview-VPS", (2, "{}")))

    def test_overview_vps_failure_does_not_fall_back_to_pc(self):
        fake = SimpleNamespace(events=Mock())
        with (patch("tools.command_center_observation.observe_contour") as observe,
              patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                    side_effect=OSError)):
            VPSManager.worker_overview(fake, "VPS", ["ssh", "fixed"], 3)
        observe.assert_not_called()
        fake.events.put.assert_called_once_with(("overview-VPS", (3, "")))

    def test_independence_display_forgets_invalidated_contour(self):
        fake = SimpleNamespace(
            overview={"PC": {"robot": Mock()}, "VPS": {"robot": Mock()}},
            observed_at={"PC": Mock(), "VPS": Mock()},
            contour_evidence={"PC": {"database": "a", "process": "b", "bot": "c"},
                              "VPS": {"database": "x", "process": "y", "bot": "z"}},
            independence=Mock())
        fake.update_independence = lambda: VPSManager.update_independence(fake)
        VPSManager.update_independence(fake)
        self.assertIn("разные наблюдаемые владельцы", fake.independence.set.call_args.args[0])
        VPSManager.clear_overview(fake, "VPS")
        self.assertIn("не доказано", fake.independence.set.call_args.args[0])
        self.assertIn("PC", fake.contour_evidence)
        self.assertNotIn("VPS", fake.contour_evidence)

    def test_overview_tracker_independent_generations(self):
        tracker = OverviewTracker()
        pc = tracker.begin("PC", (), 10)
        vps = tracker.begin("VPS", ("host",), 10)
        self.assertIsNone(tracker.begin("PC", (), 11))
        tracker.invalidate("PC")
        self.assertFalse(tracker.finish("PC", pc, (), 12))
        self.assertTrue(tracker.finish("VPS", vps, ("host",), 12))
        self.assertIn("VPS", tracker.visible)
        newer = tracker.begin("PC", (), 13)
        self.assertFalse(tracker.finish("PC", pc, (), 14))
        self.assertTrue(tracker.finish("PC", newer, (), 14))

    def test_overview_tracker_discard_wrong_route_and_stale_result(self):
        tracker = OverviewTracker()
        vps = tracker.begin("VPS", ("old",), 10)
        self.assertFalse(tracker.finish("VPS", vps, ("new",), 12))
        vps = tracker.begin("VPS", ("new",), 13)
        self.assertFalse(tracker.finish("VPS", vps, ("new",), 74))
        vps = tracker.begin("VPS", ("new",), 75)
        self.assertTrue(tracker.finish("VPS", vps, ("new",), 76))
        pc = tracker.begin("PC", (), 75)
        self.assertTrue(tracker.finish("PC", pc, (), 76))
        self.assertEqual(tracker.expire({"PC": (), "VPS": ("old",)}, 77), ["VPS"])
        self.assertEqual(tracker.expire({"PC": (), "VPS": ("old",)}, 136), ["PC"])

    def test_overview_poll_runs_both_targets_during_command(self):
        fake = SimpleNamespace(
            busy=True, observation_tracker=OverviewTracker(),
            overview_route=lambda target: () if target == "PC" else ("host", "user", ""),
            worker_overview=Mock(), invalidate_overview=Mock())
        with (patch("tools.windows_vps_manager.ssh_command", return_value=["ssh", "fixed"]),
              patch("tools.windows_vps_manager.threading.Thread") as thread):
            VPSManager.poll_overviews(fake)
            VPSManager.poll_overviews(fake)
        self.assertEqual(thread.call_count, 2)
        self.assertEqual([call.kwargs["args"][0] for call in thread.call_args_list],
                         ["PC", "VPS"])
        self.assertEqual(set(fake.observation_tracker.pending), {"PC", "VPS"})

    def test_target_selection_does_not_clear_other_observation(self):
        fake = SimpleNamespace(target=Mock(get=Mock(return_value="PC")),
                               status=Mock(), write=Mock(), overview=Mock())
        VPSManager.target_changed(fake)
        fake.status.set.assert_called_once_with("Управление: PC")
        self.assertEqual(fake.overview.mock_calls, [])

    def test_pc_git_observation_is_read_only_and_exact_sha(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            head, sha = "a" * 40, "b" * 40
            outputs = [(0, str(root)), (0, head), (1, ""),
                       (0, " M tests/file.py\n?? private.txt"), (0, "https://github.com/svobodaXXI/BybitScanner.git"),
                       (0, "commit"), (0, ""), (0, head)]
            run = Mock(side_effect=[SimpleNamespace(returncode=rc, stdout=value)
                                    for rc, value in outputs])
            result = local_git_observation(root, preflight=True, sha=sha, run=run)
            self.assertIn("GIT_STATUS=DIRTY", result)
            self.assertIn("BRANCH=DETACHED", result)
            self.assertIn("TARGET_ANCESTRY=FAST_FORWARD_OR_EQUAL", result)
            self.assertIn("DEPLOY_PREFLIGHT=NOT_PROVEN", result)
            commands = [c.args[0][6:] for c in run.call_args_list]
            self.assertEqual(commands, [["rev-parse", "--show-toplevel"],
                ["rev-parse", "--verify", "HEAD"], ["symbolic-ref", "--quiet", "--short", "HEAD"],
                ["status", "--porcelain=v1", "--untracked-files=normal"],
                ["config", "--get", "remote.origin.url"], ["cat-file", "-t", sha],
                ["merge-base", "--is-ancestor", head, sha], ["rev-parse", "--verify", "HEAD"]])
            for call in run.call_args_list:
                self.assertIn("--no-optional-locks", call.args[0])
                self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")

    def test_pc_git_wrong_root_invalid_sha_and_moving_head_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = Mock(return_value=SimpleNamespace(returncode=0, stdout=str(root.parent)))
            with self.assertRaisesRegex(ValueError, "UNEXPECTED_WORKTREE"):
                local_git_observation(root, run=run)
            run.reset_mock()
            with self.assertRaisesRegex(ValueError, "INVALID_EXACT_SHA"):
                local_git_observation(root, preflight=True, sha="--help", run=run)
            run.assert_not_called()
            run.side_effect = [SimpleNamespace(returncode=0, stdout=value)
                               for value in (str(root), "a"*40, "branch", "", "b"*40)]
            with self.assertRaisesRegex(ValueError, "HEAD_CHANGED"):
                local_git_observation(root, run=run)

    def test_pc_git_preflight_unproven_origin_never_checks_target(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            head = "a" * 40
            run = Mock(side_effect=[SimpleNamespace(returncode=0, stdout=value)
                                   for value in (str(root), head, "branch", "", "https://other.invalid/repo", head)])
            result = local_git_observation(root, preflight=True, sha="b"*40, run=run)
            self.assertIn("ORIGIN=UNPROVEN", result)
            self.assertNotIn("FAST_FORWARD", result)
            self.assertIn("DEPLOY_PREFLIGHT=NOT_PROVEN", result)
            self.assertNotIn("other.invalid", result)
            self.assertEqual(run.call_count, 6)

    def test_pc_git_routes_never_use_ssh(self):
        fake = SimpleNamespace(busy=False, target=Mock(get=Mock(return_value="PC")),
                               run_local_git=Mock())
        with patch("tools.windows_vps_manager.ssh_command") as ssh:
            VPSManager.run_action(fake, "Git / локальные изменения")
            fake.run_local_git.assert_called_once_with(preflight=False)
            fake.run_local_git.reset_mock()
            VPSManager.run_local_control(fake, "preflight")
            fake.run_local_git.assert_called_once_with(preflight=True)
            ssh.assert_not_called()

    def test_pc_update_validates_exact_sha_and_confirms_before_dispatch(self):
        fake = SimpleNamespace(sha=Mock(get=Mock(return_value="invalid")), busy=False,
                               status=Mock(), buttons=[], write=Mock(), worker_local=Mock())
        with (patch("tools.windows_vps_manager.messagebox.showerror") as error,
              patch("tools.windows_vps_manager.messagebox.askyesno", return_value=True) as confirm,
              patch("tools.windows_vps_manager.threading.Thread") as thread,
              patch("tools.windows_vps_manager.Path.is_file", return_value=True),
              patch("tools.windows_vps_manager.local_paper_root", return_value=Path("paper-release"))):
            VPSManager.run_local_control(fake, "update")
            error.assert_called_once()
            thread.assert_not_called()
            fake.sha.get.return_value = "b" * 40
            VPSManager.run_local_control(fake, "update-and-start")
            self.assertIn("b" * 40, confirm.call_args.args[1])
            self.assertEqual(thread.call_args.kwargs["args"][2], ["update-and-start", "b"*40])
            self.assertEqual(fake.command_target, "PC")

    def test_split_pc_owner_binding_dispatches_all_actions_only_to_release(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            workspace, paper = root / "BybitScanner", root / "BybitScanner-Paper-Release"
            for checkout in (workspace, paper):
                checkout.mkdir()
                (checkout / ".git").mkdir()
                for name in ("start_robot_runtime.bat", "stop_robot_runtime.bat",
                             "command_center_runtime.bat", "windows_release.bat"):
                    (checkout / name).touch()
            manager = root / "AppData" / "BybitScanner" / "VPSManager"
            manager.mkdir(parents=True)
            versioned_exe = manager / ("release-" + "f" * 40) / "BybitScanner-VPS-Manager.exe"
            versioned_exe.parent.mkdir()
            versioned_exe.touch()
            binding = manager / "paper-runtime-root.txt"
            env = {"LOCALAPPDATA": str(root / "AppData")}
            modes = {
                "start": ("start_robot_runtime.bat", ["ALL"]),
                "start-robot": ("start_robot_runtime.bat", ["ROBOT"]),
                "start-scanner": ("start_robot_runtime.bat", ["SCANNER"]),
                "stop": ("stop_robot_runtime.bat", []),
                **{mode: ("command_center_runtime.bat", [mode])
                   for mode in ("robot-stop", "autopilot-off", "autopilot-paper-auto",
                                "scanner-pause", "scanner-resume", "scanner-stop",
                                "robot-close-all")},
                "update": ("windows_release.bat", ["update", "b"*40]),
                "update-and-start": ("windows_release.bat", ["update-and-start", "b"*40]),
            }
            with (patch.dict(os.environ, env),
                  patch.object(sys, "executable", str(versioned_exe)),
                  patch("tools.windows_vps_manager.LOCAL_WORKSPACE", workspace),
                  patch("tools.windows_vps_manager.messagebox.showerror") as error,
                  patch("tools.windows_vps_manager.messagebox.askyesno", return_value=True) as confirm,
                  patch("tools.windows_vps_manager.threading.Thread") as thread,
                  patch("tools.windows_vps_manager.ssh_command") as ssh):
                fake = SimpleNamespace(sha=Mock(get=Mock(return_value="b"*40)),
                                       busy=False, status=Mock(), buttons=[], write=Mock(),
                                       worker_local=Mock())
                # A fully populated development checkout is NOT runtime authority.
                for mode in modes:
                    VPSManager.run_local_control(fake, mode)
                thread.assert_not_called()
                confirm.assert_not_called()
                self.assertEqual(error.call_count, len(modes))

                binding.write_text(str(paper), encoding="utf-8")
                self.assertEqual(local_paper_root(), paper)
                for mode, (launcher, args) in modes.items():
                    with self.subTest(mode=mode):
                        fake.busy = False
                        thread.reset_mock()
                        VPSManager.run_local_control(fake, mode)
                        actual_root, actual_path, actual_args = thread.call_args.kwargs["args"]
                        self.assertEqual((actual_root, actual_path), (paper, paper / launcher))
                        self.assertEqual(actual_args[:len(args)], args)
                        if mode == "robot-close-all":
                            self.assertRegex(actual_args[1], r"^[0-9a-f]{32}$")
                        else:
                            self.assertEqual(actual_args, args)
                        self.assertIn(str(paper), confirm.call_args.args[1])
                ssh.assert_not_called()

                # The editor's available coordinator cannot rescue an older
                # or incomplete release owner.
                (paper / "windows_release.bat").unlink()
                thread.reset_mock()
                fake.busy = False
                VPSManager.run_local_control(fake, "update")
                thread.assert_not_called()

    def test_pc_owner_binding_invalid_or_missing_is_not_a_workspace_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            manager = root / "BybitScanner" / "VPSManager"
            manager.mkdir(parents=True)
            binding = manager / "paper-runtime-root.txt"
            env = {"LOCALAPPDATA": str(root)}
            with self.assertRaisesRegex(ValueError, "PC_PAPER_OWNER_UNBOUND"):
                local_paper_root(env)
            for value in ("", "relative", str(root / "missing"),
                          str(root) + "\n", str(root) + "%TEMP%", "x"*4097,
                          str(root)):
                with self.subTest(value=value[:32]):
                    binding.write_text(value, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "PC_PAPER_OWNER_UNPROVEN"):
                        local_paper_root(env)

    def test_pc_git_preflight_uses_bound_release_not_editor(self):
        fake = SimpleNamespace(events=Mock())
        editor, paper = Path("editor"), Path("paper")
        with (patch("tools.windows_vps_manager.LOCAL_WORKSPACE", editor),
              patch("tools.windows_vps_manager.local_paper_root", return_value=paper),
              patch("tools.windows_vps_manager.local_git_observation", return_value="observed") as git):
            VPSManager.worker_local_git(fake, True, "b"*40)
            git.assert_called_once_with(paper, preflight=True, sha="b"*40)
            git.reset_mock()
            VPSManager.worker_local_git(fake, False, "")
            self.assertEqual([call.args[0] for call in git.call_args_list], [editor, paper])
            self.assertIn("PAPER_RELEASE", fake.events.put.call_args.args[0][1])
        with (patch("tools.windows_vps_manager.local_paper_root",
                    side_effect=ValueError("PC_PAPER_OWNER_UNBOUND")),
              patch("tools.windows_vps_manager.local_git_observation") as git):
            VPSManager.worker_local_git(fake, True, "b"*40)
            git.assert_not_called()
            self.assertEqual(fake.events.put.call_args.args[0],
                             ("unproven", "PC Git: PC_PAPER_OWNER_UNBOUND"))

    def test_pc_update_requires_exact_receipt_not_exit_code(self):
        fake = SimpleNamespace(events=Mock())
        target = "a"*40
        path = Path("windows_release.bat")
        for stdout, expected in (("", "unproven"),
            ("LOCAL_RELEASE=INSTALLED_STOPPED " + target, "local-release-observed"),
            ("LOCAL_RELEASE=INSTALLED_STOPPED " + "b"*40, "unproven")):
            with patch("tools.windows_vps_manager.subprocess.run",
                       return_value=SimpleNamespace(returncode=0, stdout=stdout)):
                VPSManager.worker_local(fake, Path("."), path, ["update", target])
            self.assertEqual(fake.events.put.call_args.args[0][0], expected)
        

    def test_local_status_reuses_existing_observer(self):
        fake = SimpleNamespace(events=Mock())
        with patch("tools.github_status_reporter.observe",
                   return_value={"assessment": "UNKNOWN"}) as observe:
            VPSManager.worker_local_status(fake)
        observe.assert_called_once_with()
        fake.events.put.assert_called_once()
        kind, payload = fake.events.put.call_args.args[0]
        self.assertEqual(kind, "local-observed")
        self.assertIn("UNKNOWN", payload)

    def test_local_worker_exit_is_not_runtime_acceptance(self):
        fake = SimpleNamespace(events=Mock())
        for rc, expected in ((0, "local-exited"), (1, "failed")):
            with self.subTest(rc=rc):
                fake.events.reset_mock()
                with patch("tools.windows_vps_manager.subprocess.run",
                           return_value=SimpleNamespace(returncode=rc)) as run:
                    VPSManager.worker_local(
                        fake, "C:/BybitScanner",
                        "C:/BybitScanner/start_robot_runtime.bat", ["ALL"])
                run.assert_called_once()
                fake.events.put.assert_called_once_with(
                    (expected, f"PC: launcher exit code={rc}"))

    def test_local_worker_reports_os_error(self):
        fake = SimpleNamespace(events=Mock())
        with patch("tools.windows_vps_manager.subprocess.run",
                   side_effect=OSError):
            VPSManager.worker_local(fake, "root", "launcher", [])
        fake.events.put.assert_called_once_with(("failure", "PC: OSError"))

    def test_busy_blocks_pc_and_vps_dispatch(self):
        for target in ("PC", "VPS"):
            fake = SimpleNamespace(
                busy=True, target=Mock(get=Mock(return_value=target)),
                run_local_control=Mock())
            with patch("tools.windows_vps_manager.control_ssh_command") as ssh:
                VPSManager.run_control(fake, "start")
                ssh.assert_not_called()
                fake.run_local_control.assert_not_called()

    def test_component_start_routes_explicit_intents_by_target(self):
        for mode in ("start-robot", "start-scanner"):
            fake = SimpleNamespace(
                busy=False, target=Mock(get=Mock(return_value="PC")),
                run_local_control=Mock(),
            )
            with patch("tools.windows_vps_manager.control_ssh_command") as ssh:
                VPSManager.run_control(fake, mode)
                fake.run_local_control.assert_called_once_with(mode)
                ssh.assert_not_called()
            cmd = control_ssh_command("bybitscanner-vps", "", "", mode,
                                      sha="installed", request_id="1" * 32,
                                      origin="test")
            self.assertIn("submit " + mode + " installed", cmd[-1])

    def test_unified_trading_start_is_pc_only(self):
        for target in ("PC", "VPS"):
            fake = SimpleNamespace(
                busy=False, target=Mock(get=Mock(return_value=target)),
                run_local_control=Mock(),
            )
            with (
                patch("tools.windows_vps_manager.control_ssh_command") as ssh,
                patch("tools.windows_vps_manager.messagebox.showerror") as error,
            ):
                VPSManager.run_control(fake, "trading-start")
                ssh.assert_not_called()
                if target == "PC":
                    fake.run_local_control.assert_called_once_with("trading-start")
                    error.assert_not_called()
                else:
                    fake.run_local_control.assert_not_called()
                    error.assert_called_once()

    def test_unified_trading_worker_requires_postcondition(self):
        from pathlib import Path
        fake = SimpleNamespace(events=Mock())
        proof = "COMPONENT_POSTCONDITION=trading-start"
        for rc, stdout, expected in (
            (0, proof, "component-observed"),
            (0, "", "unproven"),
            (2, proof, "unproven"),
        ):
            with self.subTest(rc=rc, stdout=stdout):
                fake.events.reset_mock()
                with patch(
                    "tools.windows_vps_manager.subprocess.run",
                    return_value=SimpleNamespace(returncode=rc, stdout=stdout),
                ) as run:
                    VPSManager.worker_local(
                        fake, "C:/BybitScanner",
                        Path("C:/BybitScanner/command_center_runtime.bat"),
                        ["trading-start", "--confirm-paper-auto"],
                    )
                    run.assert_called_once()
                    self.assertIsNone(run.call_args.kwargs["timeout"])
                    self.assertEqual(
                        fake.events.put.call_args.args[0][0], expected,
                    )

    def test_pc_control_never_routes_to_ssh(self):
        fake = SimpleNamespace(
            busy=False, target=Mock(get=Mock(return_value="PC")),
            run_local_control=Mock(),
        )
        with patch("tools.windows_vps_manager.control_ssh_command") as ssh:
            for mode in ("start", "stop", "update", "status"):
                VPSManager.run_control(fake, mode)
                fake.run_local_control.assert_called_with(mode)
            ssh.assert_not_called()

    def test_gui_automatically_watches_same_uuid_until_terminal_success(self):
        req = "9" * 32
        command = ["ssh", "exact-status"]
        sequence = iter([
            subprocess.CompletedProcess(command, 3, stdout=f"REQUEST_ID={req}\nSTATUS=RUNNING\n", stderr=""),
            subprocess.CompletedProcess(command, 3, stdout=f"REQUEST_ID={req}\nSTATUS=RUNNING\n", stderr=""),
            subprocess.CompletedProcess(command, 0, stdout=f"REQUEST_ID={req}\nSTATUS=FINISHED_OK\n", stderr=""),
        ])
        sleep = Mock()
        run = Mock(side_effect=lambda *_a, **_kw: next(sequence))
        state, details = watch_owner_request(
            command, req, initially_submitted=True, run=run, sleep=sleep)
        self.assertEqual(state, "success")
        self.assertIn("STATUS=FINISHED_OK", details)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(call.args[0] == command for call in run.call_args_list))

    def test_gui_watcher_unknown_connection_never_replays_owner_action(self):
        req = "a" * 32
        command = ["ssh", "status-only"]
        run = Mock(side_effect=subprocess.TimeoutExpired("ssh", 20))
        state, details = watch_owner_request(
            command, req, initially_submitted=True, run=run,
            sleep=lambda *_: None)
        self.assertEqual(state, "submitted")  # known accepted, terminal result unknown
        self.assertIn("STATUS_UNPROVEN", details)
        self.assertEqual(run.call_count, 12)  # bounded reconnect; no submit
        self.assertTrue(all(call.args[0] == command for call in run.call_args_list))
        self.assertNotIn(" submit ", " ".join(map(str, run.call_args_list)))

    def test_gui_watcher_preserves_lost_unit_receipt_instead_of_stale_running(self):
        req = "a" * 32
        command = ["ssh", "status-only"]
        running = subprocess.CompletedProcess(
            command, 3, "REQUEST_ID=" + req + "\nSTATUS=RUNNING\n", "")
        for receipt in (
            "STATUS=UNPROVEN REQUEST_ID=" + req + "\n"
            "REQUEST_INTENT=RECORDED\nINTENT_ACTION=update-and-start\n"
            "INTENT_TARGET_SHA=" + "b" * 40 + "\n"
            "RECOVERY_BOUNDARY=DISPATCH_UNPROVEN; no retry\n",
            "REQUEST_ID=" + req + "\nSTATUS=UNPROVEN\n",
        ):
            with self.subTest(receipt=receipt):
                unknown = subprocess.CompletedProcess(command, 2, receipt, "")
                run = Mock(side_effect=[running, unknown, unknown, unknown])
                state, details = watch_owner_request(
                    command, req, initially_submitted=True, run=run,
                    sleep=lambda _: None)
                self.assertEqual(state, "submitted")  # accepted, outcome unknown
                self.assertIn(receipt.strip(), details)
                self.assertNotIn("STATUS=RUNNING", details)
                self.assertIn("STATUS_UNPROVEN", details)
                self.assertEqual(run.call_count, 4)
                self.assertTrue(all(call.args[0] == command for call in run.call_args_list))

    def test_gui_watcher_does_not_preserve_unknown_receipt_for_other_uuid(self):
        req = "a" * 32
        command = ["ssh", "status-only"]
        for receipt in (
            "STATUS=UNPROVEN REQUEST_ID=" + "c" * 32 + "\n",
            "REQUEST_ID=" + "c" * 32 + "\nSTATUS=UNPROVEN\n",
            "STATUS=UNPROVEN REQUEST_ID=" + req + "\nREQUEST_ID=" + "c" * 32 + "\n",
            "STATUS=UNPROVEN REQUEST_ID=" + req + "\nSTATUS=FINISHED_OK\n",
        ):
            with self.subTest(receipt=receipt):
                run = Mock(return_value=subprocess.CompletedProcess(
                    command, 2, receipt + "REQUEST_INTENT=RECORDED\n", ""))
                state, details = watch_owner_request(
                    command, req, initially_submitted=False, run=run,
                    sleep=lambda _: None)
                self.assertEqual(state, "unproven")
                self.assertNotIn("REQUEST_INTENT=RECORDED", details)
                self.assertEqual(run.call_count, 3)

    def test_gui_watcher_unknown_submission_not_upgraded_to_success(self):
        req = "b" * 32
        command = ["ssh", "status-only"]
        reply = subprocess.CompletedProcess(
            command, 0, stdout="REQUEST_ID=" + "c" * 32 + "\nSTATUS=FINISHED_OK\n",
            stderr="")
        run = Mock(return_value=reply)
        state, details = watch_owner_request(
            command, req, initially_submitted=False, run=run,
            sleep=lambda *_: None)
        self.assertEqual(state, "unproven")
        self.assertIn("STATUS_UNPROVEN", details)
        self.assertEqual(run.call_count, 3)

    def test_owner_watcher_recovers_after_transient_banner_timeouts_same_uuid(self):
        req = "d" * 32
        command = ["ssh", "root@212.193.14.116",
                   "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python "
                   "-m tools.vps_owner_control status " + req]
        errors = [subprocess.CompletedProcess(command, 255, "",
                  "Connection timed out during banner exchange") for _ in range(3)]
        success = subprocess.CompletedProcess(
            command, 0, "REQUEST_ID=" + req + "\nSTATUS=FINISHED_OK\n", "")
        calls = Mock(side_effect=[*errors, success])
        state, details = watch_owner_request(
            command, req, initially_submitted=True, run=calls, sleep=lambda _: None)
        self.assertEqual(state, "success")
        self.assertEqual(details, success.stdout.strip())
        self.assertEqual(calls.call_count, 4)
        self.assertTrue(all(call.args[0] == command for call in calls.call_args_list))

    def test_cli_watcher_reports_actual_running_and_transport_loss(self):
        req = "d" * 32
        command = ["ssh", "status-only"]
        running = subprocess.CompletedProcess(
            command, 3, "REQUEST_ID=" + req + "\nSTATUS=RUNNING\n", "")
        failed = subprocess.CompletedProcess(
            command, 2, "REQUEST_ID=" + req + "\nSTATUS=FAILED\n", "")
        calls = Mock(side_effect=[
            running, subprocess.TimeoutExpired(command, 20), failed])
        events = []
        state, details = watch_owner_request(
            command, req, initially_submitted=True, run=calls,
            sleep=lambda _: None, progress=events.append)
        self.assertEqual(events, [
            "checking", "running", "checking", "reconnect", "checking"])
        self.assertEqual(state, "failed")
        self.assertEqual(details, failed.stdout.strip())
        self.assertEqual(calls.call_count, 3)
        self.assertTrue(all(call.args[0] == command for call in calls.call_args_list))

    def test_cli_progress_distinguishes_elapsed_time_from_last_running(self):
        from tools.windows_vps_manager import _cli_owner_progress

        lines = []
        clock = Mock(side_effect=[0, 0, 5, 65])
        report = _cli_owner_progress(clock=clock, emit=lines.append)
        report("submit")
        report("running")
        report("reconnect")
        self.assertIn("00:00", lines[0])
        self.assertIn("Последний RUNNING от VPS: нет", lines[0])
        self.assertIn("VPS подтвердил", lines[1])
        self.assertIn("01:05", lines[2])
        self.assertIn("60 с назад", lines[2])
        self.assertIn("только проверку статуса", lines[2])

    def test_owner_watcher_stops_on_ssh_auth_error_without_retry(self):
        req = "d" * 32
        command = ["ssh", "status-only"]
        call = Mock(return_value=subprocess.CompletedProcess(
            command, 255, "", "Permission denied (publickey)."))
        state, details = watch_owner_request(
            command, req, initially_submitted=False, run=call, sleep=lambda _: None)
        self.assertEqual(state, "unproven")
        self.assertIn("SSH rejected", details)
        call.assert_called_once()

    def test_gui_status_reconnects_after_subprocess_timeout_without_resubmit(self):
        req = "b" * 32
        command = ["ssh", "root@212.193.14.116",
                   "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python "
                   "-m tools.vps_owner_control status " + req]
        done = subprocess.CompletedProcess(
            command, 0, "REQUEST_ID=" + req + "\nSTATUS=FINISHED_OK\n", "")
        fake = SimpleNamespace(events=queue.Queue())
        with (patch("tools.windows_vps_manager.subprocess.run",
                    side_effect=[subprocess.TimeoutExpired(command, 35), done]) as runner,
              patch("tools.windows_vps_manager.time.sleep")):
            VPSManager.worker_control(fake, command, "status", req)
        kind, result = fake.events.get_nowait()
        self.assertEqual(kind, "success")
        self.assertIn("STATUS=FINISHED_OK", result)
        self.assertEqual(runner.call_count, 2)
        self.assertTrue(all(call.args[0] == command for call in runner.call_args_list))

    def test_gui_status_reconnects_readonly_after_banner_timeout(self):
        req = "a" * 32
        command = ["ssh", "root@212.193.14.116",
                   "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python "
                   "-m tools.vps_owner_control status " + req]
        first = subprocess.CompletedProcess(
            command, 255, "", "Connection timed out during banner exchange")
        second = subprocess.CompletedProcess(
            command, 0, "REQUEST_ID=" + req + "\nSTATUS=FINISHED_OK\n", "")
        fake = SimpleNamespace(events=queue.Queue())
        with (patch("tools.windows_vps_manager.subprocess.run",
                    side_effect=[first, second]) as runner,
              patch("tools.windows_vps_manager.time.sleep")):
            VPSManager.worker_control(fake, command, "status", req)
        kind, details = fake.events.get_nowait()
        self.assertEqual(kind, "success")
        self.assertIn("STATUS=FINISHED_OK", details)
        self.assertEqual(runner.call_count, 2)
        self.assertTrue(all(call.args[0] == command for call in runner.call_args_list))

    def test_happ_tun_selects_confirmed_pc_target_with_pinned_identity(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            key = root / ".ssh" / "bybitscanner_vdsina_gateway_20261030"
            key.parent.mkdir()
            key.write_text("test placeholder", encoding="ascii")
            with (patch.dict("tools.windows_vps_manager.os.environ",
                             {"USERPROFILE": r"C:\Users\svobo"}),
                  patch("tools.windows_vps_manager.Path.home", return_value=root),
                  patch("tools.windows_vps_manager.happ_tun_active", return_value=True)):
                self.assertEqual(preferred_route(), ("212.193.14.116", "root"))
                self.assertEqual(preferred_key("212.193.14.116", "root"), str(key))
                cmd = control_ssh_command(*preferred_route(), str(key), "list")
            self.assertEqual(cmd[:3], ["ssh", "-F", "none"])
            self.assertIn("IdentitiesOnly=yes", cmd)
            self.assertIn("StrictHostKeyChecking=yes", cmd)
            self.assertEqual(cmd[-2], "root@212.193.14.116")
            self.assertNotIn(" submit ", cmd[-1])

    def test_happ_detection_failure_preserves_existing_pc_route(self):
        with tempfile.TemporaryDirectory() as home:
            with (patch("tools.windows_vps_manager.known_windows_device", return_value="pc"),
                  patch("tools.windows_vps_manager.Path.home", return_value=Path(home)),
                  patch("tools.windows_vps_manager.happ_tun_active", return_value=False)):
                self.assertEqual(preferred_route(), ("83.217.213.181", "root"))

    def test_readonly_recovery_refuses_submit_before_any_ssh(self):
        command = ["ssh", "tools.vps_owner_control submit stop installed"]
        with patch("tools.windows_vps_manager.subprocess.run") as remote:
            with self.assertRaisesRegex(ValueError, "readonly_recovery_cannot_submit"):
                run_readonly_ssh_with_laptop_agent_recovery(command)
        remote.assert_not_called()

    def test_laptop_submit_precheck_uses_only_same_route_readonly_list(self):
        from tools.windows_vps_manager import precheck_laptop_owner_submit
        command = ["ssh", "-F", "none", "root@83.217.213.181",
                   "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python "
                   "-m tools.vps_owner_control submit stop installed"]
        expected = subprocess.CompletedProcess(
            command, 0, "", "")
        with (patch("tools.windows_vps_manager._pinned_laptop_ssh", return_value=True),
              patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                    return_value=(expected, "SSH_AGENT_RECOVERY=RETRY_ONCE_OK")) as read):
            okay, msg = precheck_laptop_owner_submit(command)
        self.assertTrue(okay)
        self.assertIn("REMOTE_LIST_OBSERVED", msg)
        self.assertIn("RETRY_ONCE_OK", msg)
        checked = read.call_args.args[0]
        self.assertEqual(checked[:-1], command[:-1])
        self.assertIn("tools.vps_owner_control list", checked[-1])
        self.assertNotIn(" submit ", checked[-1])

    def test_laptop_precheck_failure_prevents_any_mutating_submit(self):
        from tools.windows_vps_manager import precheck_laptop_owner_submit
        fake = SimpleNamespace(events=queue.Queue(), host=Mock(), user=Mock(), key=Mock())
        request = "3" * 32
        command = ["ssh", "read-only-approved-ssh", "root@83.217.213.181",
                   "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python "
                   "-m tools.vps_owner_control submit update " + "a" * 40]
        with (patch("tools.windows_vps_manager._pinned_laptop_ssh", return_value=True),
              patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                    return_value=(subprocess.CompletedProcess(
                        command, 255, "", "Permission denied (publickey,password)"),
                        "SSH_AGENT_RECOVERY=BLOCKED_SERVICE_START_FAILED")),
              patch("tools.windows_vps_manager.subprocess.run") as remote):
            VPSManager.worker_control(fake, command, "update", request)
        remote.assert_not_called()
        kind, result = fake.events.get_nowait()
        self.assertEqual(kind, "unproven")
        self.assertIn("SUBMISSION=NOT_SENT", result)
        self.assertIn("SSH_AUTH_REJECTED", result)
        self.assertIn(request, result)
        self.assertNotIn("Permission denied", result)

    def test_status_watcher_uses_readonly_laptop_agent_recovery_not_submit(self):
        request = "7" * 32
        command = ["ssh", "tools.vps_owner_control status " + request]
        response = subprocess.CompletedProcess(
            command, 0, "REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n", "")
        with patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                   return_value=(response, "SSH_AGENT_RECOVERY=RETRY_ONCE_OK")) as runner:
            state, _details = watch_owner_request(
                command, request, initially_submitted=True)
        self.assertEqual(state, "success")
        runner.assert_called_once()
        self.assertIs(runner.call_args.args[0], command)

    def test_update_requires_bound_status_proof_and_no_extra_ssh(self):
        from tools.windows_vps_manager import CONTROL_MODULE
        request = "1" * 32
        sha = "b" * 40
        command = ["ssh", "root@vps", CONTROL_MODULE +
                   " submit update " + sha + " --request-id " + request]
        submitted = subprocess.CompletedProcess(
            command, 0, "REQUEST_ID=" + request +
            "\nSUBMISSION=ACCEPTED; action continues on VPS independently of SSH\n", "")
        for observed, receipt, expected in (
            ("success", "STATUS=FINISHED_OK\nPOSTCHECK=VERIFIED_EDITOR_ONLY", "success"),
            ("success", "STATUS=FINISHED_OK\nPOSTCHECK=BLOCKED_UNPROVEN", "unproven"),
            ("unproven", "STATUS=FINISHED_OK\nPOSTCHECK=BLOCKED_UNPROVEN", "unproven"),
        ):
            fake = SimpleNamespace(events=queue.Queue())
            with (patch("tools.windows_vps_manager.precheck_laptop_owner_submit",
                        return_value=(True, "PREFLIGHT=PROVEN")),
                  patch("tools.windows_vps_manager.subprocess.run",
                        return_value=submitted) as send,
                  patch("tools.windows_vps_manager.watch_owner_request",
                        return_value=(observed, receipt)) as watcher,
                  patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery"
                        ) as postcheck):
                VPSManager.worker_control(fake, command, "update", request)
            kind, result = fake.events.get_nowait()
            self.assertEqual(kind, expected)
            self.assertIn("REQUEST_ID=" + request, result)
            send.assert_called_once()
            watcher.assert_called_once()
            self.assertIn("status " + request + " --verify-update " + sha,
                          watcher.call_args.args[0][-1])
            postcheck.assert_not_called()

    def test_request_context_survives_relaunch_and_rejects_mismatch(self):
        from tools.windows_vps_manager import recover_last_request_context
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "last_request_id"
            request, sha = "c" * 32, "d" * 40
            remember_request_id(request, path, action="update", sha=sha)
            self.assertEqual(recover_last_request_id(path), request)
            self.assertEqual(recover_last_request_context(path),
                             (request, "update", sha))
            path.write_text(request + "\nupdate\n" + "bad" + "\n", encoding="ascii")
            self.assertEqual(recover_last_request_context(path),
                             (request, "", ""))
            remember_request_id(request, path)
            self.assertEqual(recover_last_request_context(path),
                             (request, "", ""))

    def test_only_pending_uuid_is_auto_recovered_and_terminal_receipt_is_durable(self):
        from tools.windows_vps_manager import (
            recover_pending_request, recover_last_request_context,
            mark_request_terminal,
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "last_request_id"
            request, sha = "c" * 32, "d" * 40
            remember_request_id(request, path, action="update", sha=sha)
            self.assertEqual(recover_pending_request(path), (request, "update", sha))
            # An unrelated request cannot terminate the current durable intent.
            mark_request_terminal("a" * 32, path)
            self.assertEqual(recover_pending_request(path), (request, "update", sha))
            mark_request_terminal(request, path)
            self.assertEqual(recover_pending_request(path), ("", "", ""))
            self.assertEqual(recover_last_request_context(path), (request, "update", sha))
            # Legacy UUID-only and malformed action/SHA must not auto-execute.
            remember_request_id(request, path)
            self.assertEqual(recover_pending_request(path), ("", "", ""))
            path.write_text(request + "\nupdate\nINVALID\nPENDING\n", encoding="ascii")
            self.assertEqual(recover_pending_request(path), ("", "", ""))

    def test_only_resumed_running_status_watches_same_uuid_without_submit(self):
        from tools.windows_vps_manager import CONTROL_MODULE
        request = "a" * 32
        command = ["ssh", CONTROL_MODULE + " status " + request]
        response = subprocess.CompletedProcess(
            command, 3, stdout="REQUEST_ID=" + request +
            "\nSTATUS=RUNNING\n", stderr="")
        fake = SimpleNamespace(events=queue.Queue())
        with (patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                    return_value=(response, "")) as probe,
              patch("tools.windows_vps_manager.watch_owner_request",
                    return_value=("submitted", "STATUS=RUNNING")) as watcher,
              patch("tools.windows_vps_manager.subprocess.run") as submit):
            VPSManager.worker_control(fake, command, "resume", request)
        self.assertEqual(fake.events.get_nowait()[0], "submitted")
        probe.assert_called_once()
        watcher.assert_called_once()
        self.assertIs(watcher.call_args.args[0], command)
        submit.assert_not_called()

    def test_watcher_success_is_bound_to_exact_postcheck_sha(self):
        from tools.windows_vps_manager import CONTROL_MODULE
        request, sha = "f" * 32, "a" * 40
        cmd = ["ssh", CONTROL_MODULE + " status " + request +
               " --verify-update " + sha]
        for proof, expected in (
            ("STATUS=FINISHED_OK\nINSTALLED_SHA=" + sha +
             "\nPOSTCHECK=VERIFIED_EDITOR_ONLY", "success"),
            ("STATUS=FINISHED_OK\nPOSTCHECK=VERIFIED_EDITOR_ONLY", "unproven"),
            ("STATUS=FINISHED_OK\nINSTALLED_SHA=" + "b" * 40 +
             "\nPOSTCHECK=VERIFIED_EDITOR_ONLY", "unproven"),
        ):
            reply = subprocess.CompletedProcess(
                cmd, 0 if "INSTALLED_SHA=" + sha in proof else 2,
                "REQUEST_ID=" + request + "\n" + proof + "\n", "")
            with patch("tools.windows_vps_manager.run_readonly_ssh_with_laptop_agent_recovery",
                       return_value=(reply, "")) as reader:
                state, _ = watch_owner_request(cmd, request, initially_submitted=False,
                                               attempts=1)
            self.assertEqual(state, expected)
            reader.assert_called_once()
    def test_gui_unknown_submit_checks_status_without_resubmitting(self):
        fake = SimpleNamespace(events=queue.Queue(), host=Mock(), user=Mock(), key=Mock())
        fake.host.get.return_value = "bybitscanner-vps"
        fake.user.get.return_value = ""
        fake.key.get.return_value = ""
        request = "1" * 32
        submit = subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="lost")
        status = subprocess.CompletedProcess(["ssh"], 0, stdout=(
            "REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n"), stderr="")
        with patch("tools.windows_vps_manager.subprocess.run", side_effect=[submit, status]) as run:
            VPSManager.worker_control(fake, ["ssh", "submit"], "update", request)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(fake.events.get_nowait()[0], "unproven")  # no SHA/postcheck evidence

    def test_gui_submit_timeout_recovers_existing_uuid_without_resubmit(self):
        request = "a" * 32
        fake = SimpleNamespace(events=queue.Queue(), host=Mock(), user=Mock(), key=Mock())
        fake.host.get.return_value = "bybitscanner-vps"
        fake.user.get.return_value = ""
        fake.key.get.return_value = ""
        status = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n",
            stderr="")
        with patch("tools.windows_vps_manager.subprocess.run",
                   side_effect=[subprocess.TimeoutExpired("ssh", 35), status]) as remote:
            VPSManager.worker_control(fake, ["ssh", "submit"], "update", request)
        event, details = fake.events.get_nowait()
        self.assertEqual(event, "unproven")  # completed UUID alone is insufficient
        self.assertIn("REQUEST_ID=" + request, details)
        self.assertEqual(remote.call_count, 2)
        self.assertEqual(remote.call_args_list[0].args[0], ["ssh", "submit"])
        self.assertIn("tools.vps_owner_control status " + request,
                      remote.call_args_list[1].args[0][-1])
        self.assertNotIn(" submit ", remote.call_args_list[1].args[0][-1])

    def test_gui_status_never_claims_success_without_matching_request(self):
        request = "1" * 32
        for code, response, expected in (
            (0, "REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n", "success"),
            (3, "REQUEST_ID=" + request + "\nSTATUS=RUNNING\n", "submitted"),
            (2, "REQUEST_ID=" + request + "\nSTATUS=FAILED\n", "failed"),
            (0, "", "unproven"),
            (0, "REQUEST_ID=" + "2" * 32 + "\nSTATUS=FINISHED_OK\n", "unproven"),
            (255, "REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n", "unproven"),
            (0, "REQUEST_ID=" + request +
             "\nSTATUS=FINISHED_OK\nSTATUS=FAILED\n", "unproven"),
        ):
            with self.subTest(code=code, expected=expected):
                fake = SimpleNamespace(events=queue.Queue())
                response_obj = subprocess.CompletedProcess(
                    ["ssh"], code, stdout=response, stderr="")
                with patch("tools.windows_vps_manager.subprocess.run",
                           return_value=response_obj):
                    VPSManager.worker_control(fake, ["ssh", "status"], "status", request)
                self.assertEqual(fake.events.get_nowait()[0], expected)

    def test_gui_submit_unknown_response_is_not_success_or_resubmitted(self):
        request = "1" * 32
        fake = SimpleNamespace(events=queue.Queue(), host=Mock(), user=Mock(), key=Mock())
        fake.host.get.return_value = "bybitscanner-vps"
        fake.user.get.return_value = ""
        fake.key.get.return_value = ""
        for submit_code, submit_output, expected in (
            (255, "", "unproven"),
            (0, "REQUEST_ID=" + request + "\nSUBMISSION=ACCEPTED\n", "submitted"),
        ):
            with self.subTest(expected=expected):
                replies = [
                    subprocess.CompletedProcess(["ssh"], submit_code,
                                                stdout=submit_output, stderr="")
                ] + [
                    subprocess.CompletedProcess(["ssh"], 0,
                                                stdout="REQUEST_ID=" + "2" * 32 +
                                                "\nSTATUS=FINISHED_OK\n", stderr="")
                    for _ in range(3)
                ]
                with (patch("tools.windows_vps_manager.subprocess.run",
                            side_effect=replies) as remote,
                      patch("tools.windows_vps_manager.time.sleep")):
                    VPSManager.worker_control(fake, ["ssh", "submit"], "stop", request)
                self.assertEqual(fake.events.get_nowait()[0], expected)
                self.assertEqual(remote.call_count, 4)
                self.assertTrue(all(
                    "tools.vps_owner_control status " + request in call.args[0][-1]
                    for call in remote.call_args_list[1:]
                ))

    def test_request_id_persisted_and_validated_without_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "VPSManager" / "last_request_id"
            request = "f" * 32
            remember_request_id(request, path)
            self.assertEqual(recover_last_request_id(path), request)
            self.assertEqual(path.read_text(encoding="ascii"), request + "\n")
            path.write_text("invalid or malicious ID", encoding="ascii")
            self.assertEqual(recover_last_request_id(path), "")
            with self.assertRaises(ValueError):
                remember_request_id("invalid", path)

    def test_cli_timeout_automatically_recovers_uuid_without_resubmission(self):
        with tempfile.TemporaryDirectory() as folder:
            cached = Path(folder) / "last_request_id"
            request = "f" * 32
            with (patch("tools.windows_vps_manager.request_id_store", return_value=cached),
                  patch("tools.windows_vps_manager.preferred_route",
                        return_value=("bybitscanner-vps", "")),
                  patch("tools.windows_vps_manager.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("ssh", 35)) as remote,
                  patch("tools.windows_vps_manager.watch_owner_request",
                        return_value=("success", "STATUS=FINISHED_OK")) as watcher,
                  patch("sys.stdout", new_callable=io.StringIO) as stdout):
                self.assertEqual(run_cli(parse_args([
                    "--operation", "stop", "--request-id", request])), 0)
                self.assertEqual(recover_last_request_id(cached), request)
                self.assertIn("OWNER_RESULT=SUCCESS", stdout.getvalue())
            remote.assert_called_once()
            watcher.assert_called_once()
            self.assertIn("tools.vps_owner_control submit stop installed",
                          remote.call_args.args[0][-1])
            self.assertIn("tools.vps_owner_control status " + request,
                          watcher.call_args.args[0][-1])
            self.assertNotIn(" submit ", watcher.call_args.args[0][-1])
            self.assertFalse(watcher.call_args.kwargs["initially_submitted"])

    def test_cli_auth_refusal_does_not_poll_or_resubmit(self):
        request = "e" * 32
        refused = subprocess.CompletedProcess(
            ["ssh"], 255, stdout="", stderr="Permission denied (publickey)")
        with (patch("tools.windows_vps_manager.preferred_route",
                    return_value=("bybitscanner-vps", "")),
              patch("tools.windows_vps_manager.subprocess.run",
                    return_value=refused) as remote,
              patch("tools.windows_vps_manager.watch_owner_request") as watcher,
              patch("tools.windows_vps_manager.remember_request_id"),
              patch("sys.stdout", new_callable=io.StringIO)):
            self.assertEqual(run_cli(parse_args([
                "--operation", "update", "--sha", "a" * 40,
                "--request-id", request])), 2)
        remote.assert_called_once()
        watcher.assert_not_called()

    def test_cli_status_distinguishes_known_states_from_unknown_ssh(self):
        request = "e" * 32
        for code, response, expected, exit_code in (
            (0, "REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n",
             "OPERATION_FINISHED_OK", 0),
            (3, "REQUEST_ID=" + request + "\nSTATUS=RUNNING\n",
             "OPERATION_RUNNING", 3),
            (2, "REQUEST_ID=" + request + "\nSTATUS=FAILED\n",
             "OPERATION_FAILED", 2),
            (2, "STATUS=UNPROVEN REQUEST_ID=" + request + "\n",
             "REMOTE_STATUS_UNPROVEN", 2),
            (255, "REQUEST_ID=" + request + "\nSTATUS=RUNNING\n",
             "REMOTE_STATUS_UNPROVEN", 2),
            (3, "REQUEST_ID=" + "a" * 32 + "\nSTATUS=RUNNING\n",
             "REMOTE_STATUS_UNPROVEN", 2),
        ):
            with self.subTest(code=code, expected=expected):
                reply = subprocess.CompletedProcess(
                    ["ssh"], code, stdout=response, stderr="")
                with (patch("tools.windows_vps_manager.preferred_route",
                            return_value=("bybitscanner-vps", "")),
                      patch("tools.windows_vps_manager.subprocess.run",
                            return_value=reply) as remote,
                      patch("sys.stdout", new_callable=io.StringIO) as output):
                    result = run_cli(parse_args([
                        "--operation", "status", "--request-id", request]))
                self.assertEqual(result, exit_code)
                self.assertIn(expected + "; request_id=" + request,
                              output.getvalue())
                self.assertEqual(remote.call_count, 1)
                self.assertIn("tools.vps_owner_control status " + request,
                              remote.call_args.args[0][-1])


    def test_known_windows_device_uses_only_exact_confirmed_profiles(self):
        self.assertEqual(known_windows_device(r"C:\Users\svobo"), "pc")
        self.assertEqual(known_windows_device(r"c:/users/SVOBODA21/"), "laptop")
        self.assertEqual(known_windows_device(r"C:\Users\unexpected"), "")
        self.assertEqual(known_windows_device(r"D:\Users\svobo"), "")
        self.assertEqual(known_windows_device(""), "")

    def test_laptop_autoroutes_without_pc_alias_and_pins_its_own_key(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            key = root / ".ssh" / "bybitscanner_laptop"
            key.parent.mkdir()
            key.write_text("test placeholder", encoding="ascii")
            (root / ".ssh" / "config").write_text(
                "Host bybitscanner-vps\n  HostName 212.193.14.116\n", encoding="ascii")
            with (patch.dict("tools.windows_vps_manager.os.environ",
                             {"USERPROFILE": r"C:\Users\SVOBODA21"}),
                  patch("tools.windows_vps_manager.Path.home", return_value=root)):
                self.assertEqual(preferred_route(), ("83.217.213.181", "root"))
                self.assertEqual(preferred_key("83.217.213.181", "root"), str(key))
                self.assertEqual(preferred_key("212.193.14.116", "root"), "")
                cmd = control_ssh_command(*preferred_route(), str(key), "list")
            self.assertEqual(cmd[:3], ["ssh", "-F", "none"])
            self.assertIn("StrictHostKeyChecking=yes", cmd)
            self.assertEqual(cmd[cmd.index("-i") + 1], str(key))
            self.assertEqual(cmd[-2], "root@83.217.213.181")
            self.assertNotIn(" submit ", cmd[-1])

    def test_pc_prefers_verified_configured_alias_independent_of_tun(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            (root / ".ssh").mkdir()
            config = root / ".ssh" / "config"
            original = "Host bybitscanner-vps\n  HostName 212.193.14.116\n"
            config.write_text(original, encoding="ascii")
            key = root / ".ssh" / "bybitscanner_vdsina_gateway_20261030"
            key.write_text("test placeholder", encoding="ascii")
            with (patch.dict("tools.windows_vps_manager.os.environ",
                             {"USERPROFILE": r"C:\Users\svobo"}),
                  patch("tools.windows_vps_manager.Path.home", return_value=root)):
                for tun_active in (False, True):
                    with (self.subTest(tun_active=tun_active),
                          patch("tools.windows_vps_manager.happ_tun_active",
                                return_value=tun_active) as tun_probe):
                        self.assertEqual(preferred_route(), ("bybitscanner-vps", ""))
                        self.assertEqual(preferred_key(*preferred_route()), "")
                        for operation in ("preflight", "list"):
                            cmd = control_ssh_command(
                                *preferred_route(), "", operation)
                            self.assertEqual(cmd[-2], "bybitscanner-vps")
                            self.assertNotIn("-F", cmd)
                            self.assertNotIn("-i", cmd)
                            self.assertIn("StrictHostKeyChecking=yes", cmd)
                            self.assertIn("BatchMode=yes", cmd)
                            self.assertNotIn(" submit ", cmd[-1])
                        tun_probe.assert_not_called()
                # Explicit legacy addresses still use the existing PC key.
                self.assertEqual(preferred_key("83.217.213.181", "root"), str(key))
                self.assertEqual(preferred_key("212.193.14.116", "root"), str(key))
            self.assertEqual(config.read_text(encoding="ascii"), original)

    def test_preflight_is_single_read_only_command_not_runtime_acceptance(self):
        cmd = control_ssh_command("bybitscanner-vps", "", "", "preflight")
        self.assertEqual(cmd[-2], "bybitscanner-vps")
        remote = cmd[-1]
        self.assertEqual(remote, PREFLIGHT)
        for required in (
            "tools.vps_release_identity verify", "bybitscanner-paper-backend.service",
            "bybitscanner-telegram.service", "bybitscanner-manual-main-read.service",
            "/api/health", "/api/scanner/status", "/api/robot/autopilot",
            "8766/health", "PREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED",
        ):
            self.assertIn(required, remote)
        for forbidden in (
            "systemctl stop", "systemctl start", "submit ", "paper_maintenance --action",
            "sqlite3", "git reset", "curl -X POST", "LIVE",
        ):
            self.assertNotIn(forbidden, remote)
        with patch("tools.windows_vps_manager.subprocess.run",
                   return_value=subprocess.CompletedProcess(
                       cmd, 0, stdout="PREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED\\n",
                       stderr="")):
            fake = SimpleNamespace(events=queue.Queue())
            VPSManager.worker_control(fake, cmd, "preflight", "")
        self.assertEqual(fake.events.get_nowait()[0], "observed")
        self.assertIn("preflight", parse_args(["--operation", "preflight"]).operation)

    def test_preflight_ssh_failure_never_reports_success(self):
        cmd = control_ssh_command("bybitscanner-vps", "", "", "preflight")
        with patch("tools.windows_vps_manager.subprocess.run",
                   return_value=subprocess.CompletedProcess(
                       cmd, 255, stdout="", stderr="banner timeout")):
            fake = SimpleNamespace(events=queue.Queue())
            VPSManager.worker_control(fake, cmd, "preflight", "")
        self.assertEqual(fake.events.get_nowait()[0], "unproven")

    def test_cli_preflight_failure_reports_sanitized_cause_and_preserves_fail_closed(self):
        cases = (
            (255, "banner exchange: Connection to 1.2.3.4 port 22: invalid format",
             "SSH_BANNER_FAILURE"),
            (255, "Permission denied (publickey). key-private-secret",
             "SSH_AUTH_REJECTED"),
            (255, "Host key verification failed.", "SSH_HOST_KEY_REJECTED"),
            (1, "bash: /opt/BybitScanner/venv/bin/python: No such file or directory",
             "REMOTE_REQUIRED_FILE_MISSING"),
            (7, "curl: (7) Failed to connect to localhost", "REMOTE_API_UNREACHABLE"),
            (0, "", "REMOTE_RECEIPT_MISSING"),
        )
        for exit_code, stderr, kind in cases:
            with self.subTest(kind=kind):
                completed = subprocess.CompletedProcess(
                    ["ssh"], exit_code, stdout="partial stdout", stderr=stderr)
                with (patch("tools.windows_vps_manager.preferred_route",
                            return_value=("bybitscanner-vps", "")),
                      patch("tools.windows_vps_manager.subprocess.run",
                            return_value=completed) as ssh,
                      patch("sys.stdout", new_callable=io.StringIO) as output):
                    result = run_cli(parse_args(["--operation", "preflight"]))
                self.assertEqual(result, 2)
                self.assertEqual(ssh.call_count, 1)
                self.assertIn("PREFLIGHT_BLOCKED_UNPROVEN", output.getvalue())
                self.assertIn("PREFLIGHT_SSH_EXIT_CODE=" + str(exit_code),
                              output.getvalue())
                self.assertIn("PREFLIGHT_FAILURE_CLASS=" + kind, output.getvalue())
                self.assertNotIn("key-private-secret", output.getvalue())
                self.assertNotIn("1.2.3.4", output.getvalue())

    def test_preflight_timeout_is_classified_without_ssh_retry(self):
        with (patch("tools.windows_vps_manager.preferred_route",
                    return_value=("bybitscanner-vps", "")),
              patch("tools.windows_vps_manager.subprocess.run",
                    side_effect=subprocess.TimeoutExpired("ssh", 35)) as ssh,
              patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertEqual(run_cli(parse_args(["--operation", "preflight"])), 2)
        self.assertEqual(ssh.call_count, 1)
        self.assertIn("PREFLIGHT_FAILURE_CLASS=SSH_CLIENT_TIMEOUT", output.getvalue())
        self.assertIn("PREFLIGHT_BLOCKED_UNPROVEN", output.getvalue())

    def test_gui_preflight_failure_includes_safe_reason(self):
        cmd = control_ssh_command("bybitscanner-vps", "", "", "preflight")
        with patch("tools.windows_vps_manager.subprocess.run",
                   return_value=subprocess.CompletedProcess(
                       cmd, 255, stdout="", stderr="Permission denied (publickey) secret")):
            fake = SimpleNamespace(events=queue.Queue())
            VPSManager.worker_control(fake, cmd, "preflight", "")
        kind, output = fake.events.get_nowait()
        self.assertEqual(kind, "unproven")
        self.assertIn("PREFLIGHT_FAILURE_CLASS=SSH_AUTH_REJECTED", output)
        self.assertNotIn("secret", output)

    def test_unknown_profile_does_not_inherit_pc_or_laptop_key(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            (root / ".ssh").mkdir()
            (root / ".ssh" / "config").write_text(
                "Host bybitscanner-vps\n  HostName 212.193.14.116\n",
                encoding="ascii")
            with (patch.dict("tools.windows_vps_manager.os.environ",
                             {"USERPROFILE": r"C:\Users\unknown"},
                             clear=True),
                  patch("tools.windows_vps_manager.Path.home",
                        return_value=root)):
                self.assertEqual(preferred_route(), ("bybitscanner-vps", ""))
                self.assertEqual(preferred_key("83.217.213.181", "root"), "")
                self.assertEqual(preferred_key("212.193.14.116", "root"), "")






class StartReceiptWindowsTests(unittest.TestCase):
    def test_start_watcher_requires_exact_runtime_receipt_after_reconnect(self):
        from tools.windows_vps_manager import CONTROL_MODULE, watch_owner_request

        request = "a" * 32
        target = "b" * 40
        cmd = ["ssh", CONTROL_MODULE + " status " + request + " --verify-start installed"]
        base = ("REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n"
                "DESCRIPTION=BybitScanner start " + target + " origin=win-laptop\n"
                "INSTALLED_SHA=" + target + "\n")
        for suffix, code, expected in (
            ("POSTCHECK=VERIFIED_PAPER_READY\n", 0, "success"),
            ("PAPER_CORE_READINESS=READY\nTELEGRAM_READINESS=NOT_READY\n"
             "POSTCHECK=VERIFIED_PAPER_CORE_ONLY\n", 0, "degraded"),
            ("POSTCHECK=VERIFIED_PAPER_CORE_ONLY\n", 0, "unproven"),
            ("PAPER_CORE_READINESS=READY\nTELEGRAM_READINESS=READY\n"
             "POSTCHECK=VERIFIED_PAPER_CORE_ONLY\n", 0, "unproven"),
            ("PAPER_CORE_READINESS=READY\nTELEGRAM_READINESS=NOT_READY\n"
             "POSTCHECK=VERIFIED_PAPER_CORE_ONLY\nPOSTCHECK=VERIFIED_PAPER_READY\n",
             0, "unproven"),
            ("POSTCHECK=BLOCKED_PAPER_READINESS\n", 2, "unproven"),
            ("", 0, "unproven"),
            ("POSTCHECK=VERIFIED_EDITOR_ONLY\n", 0, "unproven"),
        ):
            runner = Mock(side_effect=[
                subprocess.TimeoutExpired("ssh", 20),
                subprocess.CompletedProcess(cmd, code, stdout=base + suffix, stderr=""),
            ])
            state, _ = watch_owner_request(
                cmd, request, initially_submitted=True, run=runner, sleep=lambda _: None,
            )
            assert state == expected
            assert runner.call_count == 2
            assert all(call.args[0] == cmd for call in runner.call_args_list)


    def test_start_status_rejects_wrong_action_or_sha(self):
        from tools.windows_vps_manager import gui_owner_status

        request, target = "a" * 32, "b" * 40
        reply = ("REQUEST_ID=" + request + "\nSTATUS=FINISHED_OK\n"
                 "DESCRIPTION=BybitScanner start " + target + " origin=win-laptop\n"
                 "INSTALLED_SHA=" + target + "\nPOSTCHECK=VERIFIED_PAPER_READY\n")
        assert gui_owner_status(reply, 0, request, verify_start_sha=target) == "success"
        assert gui_owner_status(reply, 0, request, verify_start_sha="c" * 40) == "unproven"
        assert gui_owner_status(reply.replace("BybitScanner start ", "BybitScanner stop "),
                                0, request, verify_start_sha="installed") == "unproven"
        assert gui_owner_status(reply.replace("INSTALLED_SHA=" + target,
                                "INSTALLED_SHA=" + "c" * 40),
                                0, request, verify_start_sha="installed") == "unproven"


if __name__ == "__main__":
    unittest.main()
