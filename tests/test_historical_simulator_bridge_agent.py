"""Offline proof that a paired local agent only opens typed Machine Time IDs."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.request import HTTPSHandler, ProxyHandler

from research.local_replay_viewer import launch_bridge_agent as agent


EPISODE = "te_" + "a" * 24
REQUEST = "b" * 32


class MockOpener:
    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        if timeout != 5:
            raise AssertionError("unbounded HTTP timeout")
        data = io.BytesIO(json.dumps(self.answers.pop(0)).encode("utf-8"))
        data.status = 200
        return data


class PairedAdapterTests(unittest.TestCase):
    def setUp(self):
        probe = patch.object(agent, "viewer_is_running", return_value=False)
        probe.start()
        self.addCleanup(probe.stop)
        self.config = {
            "origin": "https://example.test", "device_id": "owner-pc",
            "token": "A" * 64,
        }

    def test_desktop_flat_and_nested_imports_share_pairing_and_facts_root(self):
        import shutil
        import subprocess
        import sys
        from research.local_replay_viewer import protocol_launcher as protocol
        from research.local_replay_viewer import component_paths

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "MachineTime"
            nested = root / "research" / "local_replay_viewer"
            nested.mkdir(parents=True)
            for module in (protocol, agent, component_paths):
                source = Path(module.__file__)
                shutil.copyfile(source, root / source.name)
                shutil.copyfile(source, nested / source.name)
            for name in ("START_LOCAL.cmd", "server.py"):
                (root / name).touch()
            (root / "desktop-build-sha.txt").write_text("a" * 40 + "\n", encoding="ascii")
            (root / "trusted-statistics-origin.txt").write_text(
                "https://example.test\n", encoding="ascii")
            script = """
import launch_bridge_agent as flat
from research.local_replay_viewer import launch_bridge_agent as nested
from pathlib import Path
root = Path.cwd()
assert flat.HERE == nested.HERE == root
assert flat.CONFIG_PATH == nested.CONFIG_PATH == root / "simulator-v2-data" / "launch-bridge.json"
assert flat._trusted_statistics_origin() == nested._trusted_statistics_origin() == "https://example.test"
assert flat._expected_autostart_command() == nested._expected_autostart_command()
assert flat.HERE / "paper-episode-facts" == nested.HERE / "paper-episode-facts"
"""
            subprocess.run([sys.executable, "-B", "-c", script],
                           cwd=root, check=True, timeout=15)
            self.assertFalse((nested / "simulator-v2-data").exists())

    def test_installed_release_pairing_recovery_and_conflict_refusal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            releases = root / "BybitScanner" / "MachineTime" / "releases"
            def release(sha):
                app = releases / sha / "MachineTime"
                app.mkdir(parents=True)
                (app / "desktop-build-sha.txt").write_text(sha, encoding="ascii")
                (app / "trusted-statistics-origin.txt").write_text(
                    "https://example.test\n", encoding="ascii")
                return app
            old, new = release("a"*40), release("b"*40)
            old_config = old / "simulator-v2-data" / "launch-bridge.json"
            old_config.parent.mkdir()
            original = json.dumps({"schema": agent.SCHEMA, **self.config})
            old_config.write_text(original, encoding="utf-8")
            with patch.dict("os.environ", {"LOCALAPPDATA": str(root)}):
                shared = agent._config_path(new)
                self.assertEqual(shared, agent._config_path(old))
                with patch.object(agent, "HERE", new), patch.object(agent, "CONFIG_PATH", shared):
                    other = new / "simulator-v2-data" / "launch-bridge.json"
                    other.parent.mkdir()
                    other.write_text(json.dumps({"schema": agent.SCHEMA, **self.config,
                                                 "token": "B"*64}), encoding="utf-8")
                    with self.assertRaisesRegex(agent.AgentConfigError, "conflicting_legacy_pairings"):
                        agent.read_config()
                    self.assertFalse(shared.exists())
                    other.unlink()
                    self.assertEqual(agent.read_config(), self.config)
                    self.assertEqual(old_config.read_text(encoding="utf-8"), original)
                    self.assertTrue(shared.is_file())
                with patch.object(agent, "HERE", old), patch.object(agent, "CONFIG_PATH", shared):
                    self.assertEqual(agent.read_config(), self.config)

    def test_default_relay_transport_honors_configured_proxy_and_keeps_tls(self):
        from types import SimpleNamespace
        with patch.dict("os.environ", {"https_proxy": "http://127.0.0.1:1"}), \
                patch.object(agent, "os", SimpleNamespace(name="posix")):
            opener = agent._relay_https_opener()
        self.assertTrue(any(isinstance(h, ProxyHandler) and
                            h.proxies.get("https") == "http://127.0.0.1:1"
                            for h in opener.handlers))
        self.assertTrue(any(isinstance(h, agent._NoRedirect)
                            for h in opener.handlers))
        self.assertTrue(any(isinstance(h, HTTPSHandler)
                            for h in opener.handlers))

    def test_windows_native_opener_uses_only_fixed_script_and_stdin(self):
        import base64
        from types import SimpleNamespace
        from urllib.error import HTTPError, URLError
        from urllib.request import Request
        url = self.config["origin"] + "/api/diary/simulator-bridge/pair-claim"
        code = "C" * 24
        body = json.dumps({"device_id": "owner-pc", "code": code}).encode()
        request = Request(url, data=body, headers={
            "Content-Type": "application/json", "X-BybitScanner-Local-Pair-Claim": "v1",
        })
        def reply(status, data):
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "status": status, "body": base64.b64encode(data).decode(),
            }).encode())
        with patch.dict("os.environ", {"SystemRoot": "C:/Windows"}), \
                patch.object(agent.subprocess, "run", return_value=reply(200, b'{"ok":true}')) as run:
            with agent._WindowsRelayOpener().open(request, 5) as response:
                self.assertEqual(response.read(), b'{"ok":true}')
            run.assert_called_once()
            args, kwargs = run.call_args
            self.assertNotIn(code, str(args))
            self.assertNotIn(url, str(args))
            self.assertNotIn("env", kwargs)
            self.assertEqual(json.loads(kwargs["input"])["url"], url)
            self.assertEqual(base64.b64decode(json.loads(kwargs["input"])["body"]), body)
            self.assertEqual(kwargs["timeout"], 20)
            script = base64.b64decode(args[0][-1]).decode("utf-16-le")
            self.assertIn("AllowAutoRedirect = $false", script)
            self.assertNotIn("CertificateValidationCallback", script)
            for status in (302, 403):
                run.reset_mock()
                run.return_value = reply(status, b"rejected")
                with self.assertRaises(HTTPError) as error:
                    agent._WindowsRelayOpener().open(request, 5)
                self.assertEqual(error.exception.code, status)
                run.assert_called_once()
            run.reset_mock()
            run.return_value = SimpleNamespace(returncode=3, stdout=b"")
            with self.assertRaises(URLError):
                agent._WindowsRelayOpener().open(request, 5)
            run.assert_called_once()
            run.reset_mock()
            with self.assertRaises(agent.AgentConfigError):
                agent._WindowsRelayOpener().open(Request("http://example.test/api/diary/simulator-bridge/poll"), 5)
            run.assert_not_called()

    def test_windows_selects_native_transport(self):
        from types import SimpleNamespace
        with patch.object(agent, "os", SimpleNamespace(name="nt")):
            self.assertIsInstance(agent._relay_https_opener(), agent._WindowsRelayOpener)

    def test_send_uses_configured_transport_without_injected_opener(self):
        opener = MockOpener([{"ok": True, "state": "IDLE"}])
        with patch.object(agent, "_relay_https_opener", return_value=opener) as factory:
            self.assertEqual(agent._send(self.config, path="/api/diary/simulator-bridge/poll"),
                             {"ok": True, "state": "IDLE"})
        factory.assert_called_once_with()

    def test_default_remains_disabled_without_config(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "launch-bridge.json"
            self.assertIsNone(agent.read_config(path))
            with patch.object(agent, "CONFIG_PATH", path), patch.object(
                    agent, "read_config", return_value=None):
                self.assertEqual(agent.main(["--install-if-configured"]), 0)

    def test_rejects_invalid_local_pairing_and_untrusted_redirect_origins(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "launch-bridge.json"
            def load(raw):
                path.write_text(json.dumps(raw), encoding="utf-8")
                return agent.read_config(path)
            valid = {"schema": agent.SCHEMA, **self.config}
            self.assertEqual(load(valid), self.config)
            for bad in (
                {**valid, "origin": "http://example.test"},
                {**valid, "origin": "https://example.test/login"},
                {**valid, "origin": "https://example.test@evil.test"},
                {**valid, "token": "short"},
                {**valid, "device_id": "../../other"},
                {**valid, "command": "powershell"},
            ):
                with self.subTest(bad=bad), self.assertRaises(agent.AgentConfigError):
                    load(bad)

    def test_owner_pinned_pairing_is_verified_then_saved_only_once(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "simulator-v2-data"
            folder.mkdir()
            config_path = folder / "launch-bridge.json"
            (folder / "trusted-statistics-origin.txt").write_text(
                "https://example.test\n", encoding="ascii",
            )
            with patch.object(agent, "CONFIG_PATH", config_path), \
                 patch.object(agent, "_send", return_value={"ok": True, "state": "IDLE"}) as probe, \
                 patch.object(agent, "install_if_configured", return_value=True) as install:
                agent.pair_device("owner-pc", "A" * 64)
                self.assertEqual(agent.read_config(), self.config)
                self.assertEqual(json.loads(config_path.read_text())["schema"], agent.SCHEMA)
                self.assertEqual(probe.call_count, 1)
                self.assertEqual(probe.call_args.kwargs["path"],
                    "/api/diary/simulator-bridge/poll?device_id=owner-pc&viewer_running=0")
                # Same pairing is idempotent and never rewrites the file.
                content = config_path.read_bytes()
                agent.pair_device("owner-pc", "A" * 64)
                self.assertEqual(config_path.read_bytes(), content)
                self.assertEqual(probe.call_count, 1)
                self.assertEqual(install.call_count, 2)
                with self.assertRaisesRegex(agent.AgentConfigError, "existing_device_pairing_preserved"):
                    agent.pair_device("owner-laptop", "B" * 64)
                self.assertEqual(config_path.read_bytes(), content)

    def test_packaged_origin_is_the_reviewed_monolith_origin(self):
        from tools.vps_simulator_device_provision import ORIGIN
        from tools.build_machine_time_package import VIEWER
        pinned = (VIEWER / "trusted-statistics-origin.txt").read_text(encoding="ascii")
        self.assertEqual(pinned, ORIGIN + "\n")

    def test_laptop_pins_reviewed_package_origin_without_manual_file_copy(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "trusted-statistics-origin.txt").write_text(
                "https://example.test\n", encoding="ascii",
            )
            path = base / "simulator-v2-data" / "launch-bridge.json"
            with patch.object(agent, "HERE", base), \
                 patch.object(agent, "CONFIG_PATH", path), \
                 patch.object(agent, "_send", return_value={"ok": True, "state": "IDLE"}) as probe, \
                 patch.object(agent, "install_if_configured", return_value=True) as install:
                agent.pair_device("owner-laptop", "B" * 64)
                self.assertEqual(agent.read_config(), {
                    "origin": "https://example.test",
                    "device_id": "owner-laptop", "token": "B" * 64,
                })
                self.assertEqual(probe.call_count, 1)
                self.assertIn("device_id=owner-laptop", probe.call_args.kwargs["path"])
                install.assert_called_once()
                self.assertFalse((path.parent / "trusted-statistics-origin.txt").exists())

    def test_package_pin_missing_or_invalid_never_creates_device_token(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            path = base / "simulator-v2-data" / "launch-bridge.json"
            packaged = base / "trusted-statistics-origin.txt"
            with patch.object(agent, "HERE", base), \
                 patch.object(agent, "CONFIG_PATH", path), \
                 patch.object(agent, "_send") as send:
                with self.assertRaisesRegex(agent.AgentConfigError, "not_installed"):
                    agent.pair_device("owner-laptop", "B" * 64)
                packaged.write_text("http://evil.test\n", encoding="ascii")
                with self.assertRaisesRegex(agent.AgentConfigError, "invalid_trusted"):
                    agent.pair_device("owner-laptop", "B" * 64)
                self.assertFalse(path.exists())
                send.assert_not_called()

    def test_pairing_rejects_missing_origin_or_unverified_token_without_side_effects(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "simulator-v2-data"
            folder.mkdir()
            config_path = folder / "launch-bridge.json"
            pinned = folder / "trusted-statistics-origin.txt"
            with patch.object(agent, "HERE", Path(root)), \
                 patch.object(agent, "CONFIG_PATH", config_path), \
                 patch.object(agent, "install_if_configured") as install:
                with self.assertRaises(agent.AgentConfigError):
                    agent.pair_device("owner-pc", "A" * 64)
                pinned.write_text("https://evil.test/path\n")
                with self.assertRaises(agent.AgentConfigError):
                    agent.pair_device("owner-pc", "A" * 64)
                pinned.write_text("https://example.test\n")
                with patch.object(agent, "_send", return_value={"ok": True, "state": "QUEUED"}):
                    with self.assertRaises(agent.AgentConfigError):
                        agent.pair_device("owner-pc", "A" * 64)
                for token in ("short", "A" * 63 + "&"):
                    with self.assertRaises(agent.AgentConfigError):
                        agent.pair_device("owner-pc", token)
                self.assertFalse(config_path.exists())
                install.assert_not_called()

    def test_polls_only_fixed_https_endpoint_and_acks_exact_single_id(self):
        opener = MockOpener([
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": REQUEST, "episode_id": EPISODE},
            {"ok": True, "state": "LAUNCHED"},
        ])
        launched = []
        self.assertEqual(
            agent.poll_once(self.config, opener=opener, launch=launched.append),
            "OPEN_REQUESTED",
        )
        self.assertEqual(launched, [EPISODE])
        self.assertEqual(len(opener.requests), 2)
        get, post = opener.requests
        self.assertEqual(
            get.full_url,
            "https://example.test/api/diary/simulator-bridge/poll?device_id=owner-pc&viewer_running=0",
        )
        self.assertEqual(get.get_method(), "GET")
        self.assertEqual(post.full_url, "https://example.test/api/diary/simulator-bridge/ack")
        self.assertEqual(post.get_method(), "POST")
        self.assertEqual(json.loads(post.data.decode("utf-8")), {
            "device_id": "owner-pc", "request_id": REQUEST, "launched": True,
        })
        self.assertNotIn(self.config["token"], get.full_url + post.full_url)
        self.assertEqual(
            get.get_header("X-bybitscanner-simulator-device-token"), self.config["token"],
        )

    def test_reports_existing_local_viewer_without_sending_process_details(self):
        with patch.object(agent, "viewer_is_running", return_value=True):
            opener = MockOpener([{"ok": True, "state": "IDLE"}])
            self.assertEqual(agent.poll_once(self.config, opener=opener), "IDLE")
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(opener.requests[0].full_url,
                         "https://example.test/api/diary/simulator-bridge/poll?device_id=owner-pc&viewer_running=1")

    def test_forged_commands_never_reach_launcher_or_ack(self):
        for instruction in (
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": REQUEST, "episode_id": "calc.exe"},
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": REQUEST, "episode_id": EPISODE, "path": "C:\\Temp"},
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": "not_an_id", "episode_id": EPISODE},
            {"ok": True, "state": "RUN_SHELL", "command": "powershell"},
        ):
            opener = MockOpener([instruction])
            launches = []
            with self.subTest(instruction=instruction), self.assertRaises(agent.AgentConfigError):
                agent.poll_once(self.config, opener=opener, launch=launches.append)
            self.assertFalse(launches)
            self.assertEqual(len(opener.requests), 1)

    def test_open_failure_is_reported_without_retry(self):
        opener = MockOpener([
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": REQUEST, "episode_id": EPISODE},
            {"ok": True, "state": "FAILED"},
        ])
        def failed(_):
            raise OSError("Browser unavailable")
        self.assertEqual(
            agent.poll_once(self.config, opener=opener, launch=failed),
            "OPEN_FAILED",
        )
        ack = json.loads(opener.requests[1].data)
        self.assertIs(ack["launched"], False)

    def test_wrong_ack_cannot_claim_launch(self):
        opener = MockOpener([
            {"ok": True, "state": "OPEN_EPISODE",
             "request_id": REQUEST, "episode_id": EPISODE},
            {"ok": True, "state": "FAILED"},
        ])
        with self.assertRaises(agent.AgentConfigError):
            agent.poll_once(self.config, opener=opener, launch=lambda _: None)


    def test_old_poller_retires_after_successor_registers_without_killing_process(self):
        from types import SimpleNamespace
        kernel = SimpleNamespace(CloseHandle=Mock())
        with patch.object(agent, "_acquire_windows_singleton", return_value=123), \
             patch.object(agent, "_this_release_still_registered",
                          side_effect=[True, False]) as registered, \
             patch.object(agent, "poll_once", return_value="IDLE") as poll, \
             patch.object(agent.ctypes, "windll",
                          SimpleNamespace(kernel32=kernel), create=True), \
             patch.object(agent.time, "sleep") as sleep:
            agent.run_poll_loop(self.config)
        self.assertEqual(registered.call_count, 2)
        poll.assert_called_once_with(self.config)
        sleep.assert_called_once_with(agent.POLL_SECONDS)
        kernel.CloseHandle.assert_called_once_with(123)

    def test_new_poller_waits_for_old_mutex_and_never_runs_in_parallel(self):
        from types import SimpleNamespace
        kernel = SimpleNamespace(
            CreateMutexW=Mock(side_effect=[11, 22]),
            GetLastError=Mock(side_effect=[183, 0]),
            CloseHandle=Mock(),
        )
        with patch.object(agent, "os", SimpleNamespace(name="nt")), \
             patch.object(agent.ctypes, "windll",
                          SimpleNamespace(kernel32=kernel), create=True), \
             patch.object(agent.time, "sleep") as sleep:
            acquired = agent._acquire_windows_singleton()
        self.assertEqual(acquired, 22)
        kernel.CloseHandle.assert_called_once_with(11)
        sleep.assert_called_once_with(agent.POLL_SECONDS)

    def test_registered_run_entry_is_exact_release_identity(self):
        from types import SimpleNamespace
        import sys
        reg = SimpleNamespace(HKEY_CURRENT_USER=1, REG_SZ=1)
        reg.OpenKey = MagicMock()
        reg.OpenKey.return_value.__enter__ = lambda self: self
        reg.OpenKey.return_value.__exit__ = lambda self, *args: False
        reg.QueryValueEx = Mock(return_value=("current-release-command", 1))
        with patch.dict(sys.modules, {"winreg": reg}), \
             patch.object(agent, "os", SimpleNamespace(name="nt")), \
             patch.object(agent, "_expected_autostart_command",
                          return_value="current-release-command"):
            self.assertTrue(agent._this_release_still_registered())
            reg.QueryValueEx.return_value = ("older-release-command", 1)
            self.assertFalse(agent._this_release_still_registered())
        reg.OpenKey.assert_called_with(
            reg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
        )



if __name__ == "__main__":
    unittest.main()
