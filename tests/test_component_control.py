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
        for action in ("robot-stop", "autopilot-off", "autopilot-paper-auto", "robot-close-all",
                       "start-robot", "start-scanner", "scanner-pause", "scanner-resume", "scanner-stop"):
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

    def test_paper_auto_uses_shared_readiness_gate_and_owner_token(self):
        from tools.vps_paper_auto_start import StartupBlocked
        ready = {**health(), "robot_admission_ready": True, "scanner_acceptance_ready": True}
        paper = {"ok": True, "trading_account_id": {"value": "paper"}}
        scanner = {"ok": True, "mode": "SCANNER_RUNNING"}
        protection = {"ok": True, "healthy": True}
        fetch = Mock(side_effect=[ready, ready, scanner, protection, {**paper, "mode": "OFF"},
                                 ready, {**paper, "mode": "PAPER_AUTO"},
                                 {**paper, "mode": "PAPER_AUTO"}, ready])
        self.assertEqual(execute("autopilot-paper-auto", sha=SHA, database_identity=DB,
                                 token="t"*40, fetch=fetch),
                         "COMPONENT_POSTCONDITION=autopilot-paper-auto")
        posts = [x for x in fetch.call_args_list if len(x.args) == 2]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].args, ("/api/robot/autopilot", {
            "mode": "PAPER_AUTO", "confirm_paper_auto": True}))
        self.assertEqual(posts[0].kwargs, {"token": "t"*40})
        for seq, token in (
            ([ready], ""),
            ([ready, {**ready, "robot_admission_ready": False}], "t"*40),
            ([ready, ready, {"ok": True, "mode": "SCANNER_STOPPED"}], "t"*40),
            ([ready, ready, scanner, {"ok": True, "healthy": False}], "t"*40),
            ([ready, ready, scanner, protection, {**paper, "mode": "SHADOW"}], "t"*40),
        ):
            fetch = Mock(side_effect=seq)
            with self.assertRaises(StartupBlocked):
                execute("autopilot-paper-auto", sha=SHA, database_identity=DB, token=token, fetch=fetch)
            self.assertTrue(all(len(x.args) == 1 for x in fetch.call_args_list))

    def test_paper_auto_refuses_admission_loss_at_last_identity_probe(self):
        ready = {**health(), "robot_admission_ready": True, "scanner_acceptance_ready": True}
        fetch = Mock(side_effect=[
            ready, ready, {"ok": True, "mode": "SCANNER_RUNNING"},
            {"ok": True, "healthy": True},
            {"ok": True, "mode": "OFF", "trading_account_id": {"value": "paper"}},
            {**ready, "robot_admission_ready": False},
        ])
        with self.assertRaises(ControlBlocked):
            execute("autopilot-paper-auto", sha=SHA, database_identity=DB, token="t"*40, fetch=fetch)
        self.assertTrue(all(len(x.args) == 1 for x in fetch.call_args_list))

    def test_close_all_uses_bound_uuid_and_preserves_manual_positions(self):
        state = {"ok": True, "mode": "ROBOT_RUNNING", "recovery_status": "READY"}
        response = {"ok": True, "client_action_id": "cc-" + "1"*32,
                    "results": [{"status": "completed", "reconciliation_required": False}],
                    "positions": [{"symbol": "MANUALUSDT"}]}
        fetch = Mock(side_effect=[health(), state, health(), response, state, health()])
        self.assertEqual(execute("robot-close-all", sha=SHA, database_identity=DB,
                                 request_id="1"*32, fetch=fetch),
                         "COMPONENT_POSTCONDITION=robot-close-all")
        self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                         [("/api/robot/close-all-now", {"client_action_id": "cc-" + "1"*32})])
        for tail in (
            [TimeoutError()],
            [{**response, "client_action_id": "other"}],
            [{**response, "results": [{"status": "unknown", "reconciliation_required": True}]}],
            [response, {**state, "recovery_status": "RECONCILIATION_REQUIRED"}],
            [response, state, health("two")],
        ):
            fetch = Mock(side_effect=[health(), state, health(), *tail])
            with self.assertRaises((ControlBlocked, TimeoutError)):
                execute("robot-close-all", sha=SHA, database_identity=DB,
                        request_id="1"*32, fetch=fetch)
            self.assertEqual(sum(len(x.args) == 2 for x in fetch.call_args_list), 1)
        fetch = Mock()
        with self.assertRaises(ControlBlocked):
            execute("robot-close-all", sha=SHA, database_identity=DB, fetch=fetch)
        fetch.assert_not_called()

    def test_configured_mirror_refuses_manual_paper_auto(self):
        from tools.component_control import run
        with patch("tools.component_control.execute") as dispatch:
            for key in ("BYBITSCANNER_MIRROR_STANDALONE_ROBOT", "BYBITSCANNER_MIRROR_RETEST_ROBOT"):
                self.assertEqual(run("autopilot-paper-auto", sha=SHA, root=".", env={key: "1"}), 2)
            dispatch.assert_not_called()

    @skipIf(os.name == "nt", "VPS lifecycle guard runs only on Linux")
    def test_vps_autopilot_loads_protected_owner_env_and_close_passes_uuid(self):
        import stat
        from tools import paper_maintenance as maintenance
        env = {"BYBITSCANNER_PAPER_DB": "paper_runtime.sqlite3"}
        owner_file = Mock()
        owner_file.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
        with (patch.object(maintenance, "_owner_action_lifecycle_guard", return_value=nullcontext()),
              patch.object(maintenance, "_environment", side_effect=lambda _: dict(env)),
              patch.object(maintenance.os, "geteuid", return_value=0),
              patch("tools.vps_release_identity.verify_release", return_value=SHA),
              patch("tools.vps_check.OWNER_ENV_FILE", owner_file),
              patch("tools.vps_check.parse_env_file", return_value={"BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "t"*40}),
              patch("tools.component_control.run", return_value=0) as run):
            self.assertEqual(maintenance.main([SHA, "--action", "autopilot-paper-auto"]), 0)
            run.assert_called_once_with("autopilot-paper-auto", sha=SHA, root=maintenance.REPO,
                                        env={**env, "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "t"*40})
            run.reset_mock()
            self.assertEqual(maintenance.main([SHA, "--action", "robot-close-all",
                                              "--component-request-id", "1"*32]), 0)
            run.assert_called_once_with("robot-close-all", sha=SHA, root=maintenance.REPO,
                                        env=env, request_id="1"*32)
            run.reset_mock()
            owner_file.lstat.return_value.st_mode = stat.S_IFREG | 0o644
            self.assertEqual(maintenance.main([SHA, "--action", "autopilot-paper-auto"]), 2)
            run.assert_not_called()

    def test_component_start_uses_existing_runtime_intent_not_all(self):
        for action, intent, final, post in (
            ("start-robot", "ROBOT", {"robot": "READY", "protection": "HEALTHY"},
             [{"ok": True, "mode": "ROBOT_RUNNING", "recovery_status": "READY"},
              {"ok": True, "healthy": True}]),
            ("start-scanner", "SCANNER", {"scanner": "RUNNING"},
             [{"ok": True, "mode": "SCANNER_RUNNING"}]),
        ):
            fetch = Mock(side_effect=[health(), health(),
                                     {"ok": True, "intent": intent, "final": final, "blocked_by": []},
                                     *post, health()])
            self.assertEqual(self.execute(action, fetch), "COMPONENT_POSTCONDITION=" + action)
            self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                             [("/api/runtime/intent", {"intent": intent})])
            fetch = Mock(side_effect=[health(), health(),
                                     {"ok": True, "intent": "ALL", "final": final, "blocked_by": []}])
            with self.assertRaises(ControlBlocked):
                self.execute(action, fetch)
            self.assertEqual(fetch.call_count, 3)

    def test_scanner_pause_resume_only_explicit_expected_transition(self):
        ready = {**health(), "scanner_acceptance_ready": True}
        for action, current, expected in (("scanner-pause", "SCANNER_RUNNING", "SCANNER_PAUSED"),
                                           ("scanner-resume", "SCANNER_PAUSED", "SCANNER_RUNNING")):
            before, after = {"ok": True, "mode": current}, {"ok": True, "mode": expected}
            fetch = Mock(side_effect=[ready, before, ready, after, after, ready])
            self.assertEqual(self.execute(action, fetch), "COMPONENT_POSTCONDITION=" + action)
            self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                             [("/api/scanner/" + action.split("-")[1], {})])
        fetch = Mock(side_effect=[ready, {"ok": True, "mode": "SCANNER_STOPPED"}])
        with self.assertRaises(ControlBlocked):
            self.execute("scanner-resume", fetch)
        self.assertEqual(fetch.call_count, 2)
        fetch = Mock(side_effect=[ready, {"ok": True, "mode": "SCANNER_PAUSED"}, health()])
        with self.assertRaises(ControlBlocked):
            self.execute("scanner-resume", fetch)
        self.assertEqual(fetch.call_count, 3)

    def test_scanner_stop_waits_for_child_without_stopping_robot_or_backend(self):
        running = {"ok": True, "mode": "SCANNER_RUNNING"}
        stopped = {"ok": True, "mode": "SCANNER_STOPPED", "worker_quiescent": False}
        settled = {**stopped, "worker_quiescent": True}
        fetch = Mock(side_effect=[health(), running, health(), stopped, stopped, settled, health()])
        sleep = Mock()
        self.assertEqual(execute("scanner-stop", sha=SHA, database_identity=DB, fetch=fetch,
                                 clock=lambda: 0, sleep=sleep),
                         "COMPONENT_POSTCONDITION=scanner-stop")
        sleep.assert_called_once_with(0.5)
        self.assertEqual([x.args for x in fetch.call_args_list if len(x.args) == 2],
                         [("/api/scanner/stop", {})])
        fetch = Mock(side_effect=[health(), running, health(), stopped, stopped])
        with self.assertRaises(ControlBlocked):
            execute("scanner-stop", sha=SHA, database_identity=DB, fetch=fetch,
                    clock=Mock(side_effect=[0, 15]), sleep=Mock())
        self.assertEqual(sum(len(x.args) == 2 for x in fetch.call_args_list), 1)
        fetch = Mock(side_effect=[health(), running, health(), stopped,
                                 {"ok": True, "mode": "SCANNER_STOPPED"}])
        with self.assertRaises(ControlBlocked):
            self.execute("scanner-stop", fetch)
        self.assertEqual(sum(len(x.args) == 2 for x in fetch.call_args_list), 1)
