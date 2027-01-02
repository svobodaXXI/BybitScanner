import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch, Mock

from tools import trading_start as start


class TradingStartTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(start.__file__).resolve().parents[1]

    def test_requires_explicit_authorization(self):
        with patch.object(start, "lifecycle_lock") as lock:
            self.assertEqual(
                start.start_trading(root=self.root, authorized=False), 2
            )
            lock.assert_not_called()

    def test_refuses_other_root(self):
        with patch.object(start, "lifecycle_lock") as lock:
            self.assertEqual(
                start.start_trading(root=self.root.parent, authorized=True), 2
            )
            lock.assert_not_called()

    def test_windows_sequence(self):
        if start.os.name != "nt":
            self.skipTest("Windows adapter")
        with (
            patch.dict(start.os.environ, {
                "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 32,
            }, clear=True),
            patch.object(start, "lifecycle_lock",
                         return_value=nullcontext()) as lock,
            patch.object(start.subprocess, "check_output",
                         return_value="a" * 40),
            patch.object(start.runtime_intent, "execute_runtime_intent",
                         return_value=Mock(ok=True, process_instance_id="instance-a")) as bootstrap,
            patch.object(start.component_control, "run",
                         return_value=0) as control,
        ):
            self.assertEqual(
                start.start_trading(root=self.root, authorized=True), 0
            )
            lock.assert_called_once_with(self.root)
            bootstrap.assert_called_once_with(
                "ALL", require_telegram=True, expected_build_sha="a" * 40
            )
            control.assert_called_once()
            self.assertEqual(
                control.call_args.args, ("autopilot-paper-auto",)
            )
            self.assertEqual(control.call_args.kwargs["expected_instance"], "instance-a")

            bootstrap.return_value = Mock(ok=True, process_instance_id=None)
            control.reset_mock()
            self.assertEqual(start.start_trading(root=self.root, authorized=True), 2)
            control.assert_not_called()

            bootstrap.return_value = Mock(ok=False)
            control.reset_mock()
            self.assertEqual(
                start.start_trading(root=self.root, authorized=True), 2
            )
            control.assert_not_called()


if __name__ == "__main__":
    unittest.main()
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from tools import trading_start as start
from tools.windows_lifecycle import LifecycleBusy


@unittest.skipUnless(start.os.name == "nt", "Windows adapter")
class TradingStartSafetyTests(unittest.TestCase):
    def test_preflight_refusals(self):
        root = Path(start.__file__).resolve().parents[1]
        cases = (
            {},
            {
                "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 32,
                "BYBITSCANNER_MIRROR_RETEST_ROBOT": "1",
            },
            {
                "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 32,
                "BYBITSCANNER_MIRROR_STANDALONE_ROBOT": "1",
            },
        )
        for env in cases:
            with self.subTest(env_keys=tuple(env)):
                with (
                    patch.dict(start.os.environ, env, clear=True),
                    patch.object(start, "lifecycle_lock",
                                 return_value=nullcontext()),
                    patch.object(start.runtime_intent,
                                 "execute_runtime_intent") as bootstrap,
                    patch.object(start.component_control, "run") as control,
                ):
                    self.assertEqual(
                        start.start_trading(root=root, authorized=True), 2
                    )
                    bootstrap.assert_not_called()
                    control.assert_not_called()

    def test_busy_lifecycle(self):
        root = Path(start.__file__).resolve().parents[1]
        with (
            patch.object(start, "lifecycle_lock",
                         side_effect=LifecycleBusy),
            patch.object(start.runtime_intent,
                         "execute_runtime_intent") as bootstrap,
            patch.object(start.component_control, "run") as control,
        ):
            self.assertEqual(
                start.start_trading(root=root, authorized=True), 2
            )
            bootstrap.assert_not_called()
            control.assert_not_called()

    def test_ambiguous_bootstrap_is_not_replayed(self):
        root = Path(start.__file__).resolve().parents[1]
        with (
            patch.dict(start.os.environ, {
                "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 32,
            }, clear=True),
            patch.object(start, "lifecycle_lock",
                         return_value=nullcontext()),
            patch.object(start.subprocess, "check_output",
                         return_value="a" * 40),
            patch.object(start.runtime_intent,
                         "execute_runtime_intent",
                         side_effect=TimeoutError) as bootstrap,
            patch.object(start.component_control, "run") as control,
        ):
            self.assertEqual(
                start.start_trading(root=root, authorized=True), 2
            )
            bootstrap.assert_called_once()
            control.assert_not_called()


class BootstrapIdentityTests(unittest.TestCase):
    def test_changed_backend_refuses_before_dispatch(self):
        control = start.component_control
        fetch = Mock(return_value={
            "ok": True,
            "component": "paper_backend",
            "mode": "paper",
            "paper_live_safe": True,
            "build_sha": "a" * 40,
            "database_identity": "b" * 64,
            "process_instance_id": "instance-b",
        })
        with self.assertRaisesRegex(
            control.ControlBlocked, "bootstrap_owner_changed"
        ):
            control.execute(
                "autopilot-paper-auto",
                sha="a" * 40,
                database_identity="b" * 64,
                expected_instance="instance-a",
                fetch=fetch,
            )
        fetch.assert_called_once_with("/api/health")


class ServerInstanceDispatchTests(unittest.TestCase):
    def test_expected_instance_is_forwarded_to_post(self):
        control = start.component_control
        instance = "instance-a"
        health = {
            "ok": True,
            "component": "paper_backend",
            "mode": "paper",
            "paper_live_safe": True,
            "build_sha": "a" * 40,
            "database_identity": "b" * 64,
            "process_instance_id": instance,
            "robot_admission_ready": True,
            "scanner_acceptance_ready": True,
        }
        fetch = Mock(return_value=health)

        def gate(*, expected_db, token, fetch):
            fetch("/api/robot/autopilot",
                  data={"mode": "PAPER_AUTO", "confirm_paper_auto": True},
                  token=token)

        from unittest.mock import patch
        with patch("tools.vps_paper_auto_start.enable_authorized_paper_auto",
                   side_effect=gate):
            result = control.execute(
                "autopilot-paper-auto",
                sha="a" * 40,
                database_identity="b" * 64,
                expected_instance=instance,
                token="t" * 32,
                fetch=fetch,
            )

        fetch.assert_any_call(
            "/api/robot/autopilot",
            {"mode": "PAPER_AUTO", "confirm_paper_auto": True},
            token="t" * 32,
            expected_instance=instance,
        )
        self.assertEqual(result, "COMPONENT_POSTCONDITION=autopilot-paper-auto")


class TradingStartCliTests(unittest.TestCase):
    def test_cli_requires_confirmation(self):
        with patch.object(start, "start_trading") as execute:
            for args in ([], ["ALL"], ["--confirm-paper-auto", "extra"]):
                self.assertEqual(start.main(args), 2)
            execute.assert_not_called()

    def test_cli_proof_only_after_success(self):
        for rc in (0, 2):
            with self.subTest(rc=rc):
                with (
                    patch.object(start, "start_trading", return_value=rc) as execute,
                    patch("builtins.print") as output,
                ):
                    self.assertEqual(start.main(["--confirm-paper-auto"]), rc)
                    execute.assert_called_once_with(
                        root=Path(start.__file__).resolve().parents[1],
                        authorized=True,
                    )
                    proof = "COMPONENT_POSTCONDITION=trading-start"
                    self.assertEqual(
                        any(proof in call.args for call in output.call_args_list),
                        rc == 0,
                    )
