import os
from contextlib import nullcontext
from unittest import TestCase, skipIf
from unittest.mock import Mock, patch
from tools.component_control import ControlBlocked, execute
from types import SimpleNamespace
from tools.windows_vps_manager import VPSManager, control_ssh_command

SHA = "a" * 40
DB = "b" * 64


def health(instance="one", **changes):
    return dict(ok=True, component="paper_backend", mode="paper", paper_live_safe=True,
                database_identity=DB, build_sha=SHA, process_instance_id=instance, **changes)


class ComponentControlTests(TestCase):
    def execute(self, action, fetch):
        return execute(action, sha=SHA, database_identity=DB, fetch=fetch)

    def test_robot_stop_is_single_canonical_post_with_state_proof(self):
        fetch = Mock(side_effect=[
            health(), health(), {"ok": True, "robot": "ROBOT_STOPPED"},
            {"ok": True, "mode": "ROBOT_STOPPED", "recovery_status": "ROBOT_STOPPED"},
            health(),
        ])
        self.assertEqual(self.execute("robot-stop", fetch), "COMPONENT_POSTCONDITION=robot-stop")
        self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                         [("/api/robot/stop", {})])

    def test_robot_stop_refusal_never_falls_back_to_monolith_or_close_all(self):
        fetch = Mock(side_effect=[health(), health(), ControlBlocked("open_trade")])
        with self.assertRaises(ControlBlocked):
            self.execute("robot-stop", fetch)
        self.assertEqual(fetch.call_count, 3)
        fetch.assert_called_with("/api/robot/stop", {})

    def test_bad_identity_and_changed_instance_prevent_dispatch(self):
        for sequence in ([{**health(), "build_sha": "c" * 40}],
                         [{**health(), "paper_live_safe": False}],
                         [{**health(), "database_identity": "c" * 64}],
                         [health(), health("two")]):
            with self.subTest(sequence=sequence):
                fetch = Mock(side_effect=sequence)
                with self.assertRaises(ControlBlocked):
                    self.execute("robot-stop", fetch)
                self.assertTrue(all(len(x.args) == 1 for x in fetch.call_args_list))

    def test_lost_reply_or_unproven_state_never_replayed(self):
        for tail in ([TimeoutError()], [{"ok": True}, {"ok": True, "mode": "ROBOT_RUNNING"}],
                     [{"ok": True}, {"ok": True, "mode": "ROBOT_STOPPED",
                                     "recovery_status": "ROBOT_STOPPED"}, health("two")]):
            with self.subTest(tail=tail):
                fetch = Mock(side_effect=[health(), health(), *tail])
                with self.assertRaises((ControlBlocked, TimeoutError)):
                    self.execute("robot-stop", fetch)
                self.assertEqual(sum(len(x.args) == 2 for x in fetch.call_args_list), 1)

    def test_autopilot_off_requires_paper_account_and_final_state(self):
        paper = {"ok": True, "trading_account_id": {"value": "paper"}}
        fetch = Mock(side_effect=[health(), paper, health(), {"ok": True},
                                 {**paper, "mode": "OFF"}, health()])
        self.assertEqual(self.execute("autopilot-off", fetch), "COMPONENT_POSTCONDITION=autopilot-off")
        self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                         [("/api/robot/autopilot", {"mode": "OFF"})])
        fetch = Mock(side_effect=[health(), {"ok": True, "trading_account_id": {"value": "live"}}])
        with self.assertRaises(ControlBlocked):
            self.execute("autopilot-off", fetch)
        self.assertEqual(fetch.call_count, 2)

    def test_remote_commands_use_exact_existing_owner_submission(self):
        for action in ("robot-stop", "autopilot-off"):
            with self.subTest(action=action):
                cmd = control_ssh_command("bybitscanner-vps", "", "", action,
                                          sha="installed", request_id="1" * 32,
                                          origin="test")
                self.assertIn("tools.vps_owner_control submit " + action + " installed", cmd[-1])
                self.assertIn("--request-id " + "1" * 32, cmd[-1])
                self.assertNotIn("curl", cmd[-1])
        with self.assertRaises(ValueError):
            control_ssh_command("bybitscanner-vps", "", "", "close-all",
                                sha="installed", request_id="1" * 32, origin="test")

    def test_pc_component_actions_never_build_ssh_request(self):
        fake = SimpleNamespace(busy=False, target=Mock(get=Mock(return_value="PC")),
                               run_local_control=Mock())
        with patch("tools.windows_vps_manager.control_ssh_command") as ssh:
            for action in ("robot-stop", "autopilot-off"):
                VPSManager.run_control(fake, action)
                fake.run_local_control.assert_called_with(action)
            ssh.assert_not_called()

    @skipIf(os.name == "nt", "VPS lifecycle guard runs only on Linux")
    def test_vps_maintenance_uses_existing_lock_and_exact_release(self):
        from tools import paper_maintenance as maintenance
        env = {"BYBITSCANNER_PAPER_DB": "paper_runtime.sqlite3"}
        for action in ("robot-stop", "autopilot-off"):
            with (patch.object(maintenance, "_owner_action_lifecycle_guard",
                               return_value=nullcontext()) as guard,
                  patch.object(maintenance, "_environment", return_value=env),
                  patch.object(maintenance.os, "geteuid", return_value=0),
                  patch("tools.vps_release_identity.verify_release", return_value=SHA) as verify,
                  patch("tools.component_control.run", return_value=0) as run):
                self.assertEqual(maintenance.main([SHA, "--action", action]), 0)
                guard.assert_called_once_with()
                verify.assert_called_once_with(maintenance.REPO)
                run.assert_called_once_with(action, sha=SHA, root=maintenance.REPO, env=env)
        with (patch.object(maintenance, "_owner_action_lifecycle_guard",
                           return_value=nullcontext()),
              patch.object(maintenance.os, "geteuid", return_value=0),
              patch("tools.vps_release_identity.verify_release", return_value="c" * 40),
              patch("tools.component_control.run") as run):
            self.assertEqual(maintenance.main([SHA, "--action", "robot-stop"]), 2)
            run.assert_not_called()
