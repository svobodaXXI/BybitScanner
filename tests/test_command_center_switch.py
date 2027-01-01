"""Synthetic two-contour handoffs; no real runtime, SSH or Telegram."""
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import tempfile

from tools.command_center_switch import Evidence, SwitchBlocked, direction, transfer
from tools.command_center_session import SessionJournal
from tools import windows_vps_manager as gui
from tools import command_center_switch_probe as host
from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore

PC = Evidence("RUNNING", "a"*40, "a"*64, "c"*64, 10, 20, True)
VPS = Evidence("STOPPED", "b"*40, "b"*64, "", 5, 10, False)


class SwitchTests(unittest.TestCase):
    def scenario(self, source="PC", *, stop_ok=True, start_ok=True, change=None):
        target = "VPS" if source == "PC" else "PC"
        pair = {source: PC, target: VPS}
        state = dict(pair)
        actions = []
        def read(name):
            return state[name]
        def stop(name, evidence):
            actions.append(("stop", name, evidence))
            if stop_ok:
                state[name] = replace(evidence, state="STOPPED", process="",
                                      version=evidence.version+1, updated=evidence.updated+1, ready=False)
            if change == "target":
                state[target] = replace(state[target], version=state[target].version+1)
            if change == "source":
                state[name] = evidence
            return stop_ok
        def start(name, evidence):
            actions.append(("start", name, evidence))
            if start_ok:
                state[name] = replace(evidence, state="RUNNING", process="d"*64,
                                      version=evidence.version+1, updated=evidence.updated+1,
                                      ready=change != "not_ready")
            if change == "restart_source":
                state[source] = pair[source]
            return start_ok
        return pair, state, actions, read, stop, start

    def test_both_directions_stop_before_start(self):
        for source in ("PC", "VPS"):
            with self.subTest(source=source):
                pair, state, actions, read, stop, start = self.scenario(source)
                target = "VPS" if source == "PC" else "PC"
                self.assertEqual(direction(pair), (source, target))
                self.assertEqual(transfer(pair, read, stop, start), target)
                self.assertEqual([(a,b) for a,b,_ in actions], [("stop",source),("start",target)])
                self.assertEqual(state[source].state, "STOPPED")
                self.assertEqual(state[target].state, "RUNNING")

    def test_no_direction_for_unknown_both_live_both_stopped_or_db_collision(self):
        for pair in (None, {"PC": PC, "VPS": PC},
                     {"PC": VPS, "VPS": VPS},
                     {"PC": PC, "VPS": replace(VPS,database=PC.database)},
                     {"PC": PC, "VPS": None}):
            self.assertIsNone(direction(pair))

    def test_no_start_for_failed_stop_or_changed_state(self):
        for options in ({"stop_ok":False}, {"change":"target"}, {"change":"source"}):
            with self.subTest(options=options):
                pair, _, actions, read, stop, start = self.scenario(**options)
                with self.assertRaises(SwitchBlocked):
                    transfer(pair, read, stop, start)
                self.assertEqual([a for a,_,_ in actions], ["stop"])

    def test_recheck_before_any_mutation(self):
        pair, state, actions, read, stop, start = self.scenario()
        state["PC"] = replace(PC, process="e"*64)
        with self.assertRaisesRegex(SwitchBlocked, "CHANGED"):
            transfer(pair, read, stop, start)
        self.assertEqual(actions, [])

    def test_failed_or_unproven_start_never_rolls_back_or_retries(self):
        for options in ({"start_ok":False}, {"change":"not_ready"}, {"change":"restart_source"}):
            with self.subTest(options=options):
                pair, _, actions, read, stop, start = self.scenario(**options)
                with self.assertRaises(SwitchBlocked):
                    transfer(pair, read, stop, start)
                self.assertEqual([a for a,_,_ in actions], ["stop","start"])

    def test_evidence_schema_refuses_fake_inactive_health_and_raw_fields(self):
        self.assertEqual(Evidence.parse(asdict(PC)), PC)
        for raw in ({**asdict(VPS), "state":"UNKNOWN"}, {**asdict(VPS), "process":"c"*64},
                    {**asdict(PC), "version":True}, {**asdict(VPS), "token":"secret"},
                    {**asdict(VPS), "ready":True}):
            with self.assertRaises(SwitchBlocked):
                Evidence.parse(raw)

    def test_gui_cancel_sends_no_action_and_logs_confirmation(self):
        root = Path("PAPER")
        pair = {"PC": PC, "VPS": VPS}
        fake = SimpleNamespace(switch_plan=Mock(return_value=("PC","VPS")),
                               switch_cache=(0, root, ("h","u","k"), 0, pair),
                               session_journal=SessionJournal(), target=Mock())
        fake.target.get.return_value = "PC"
        with patch.object(gui, "local_paper_root", return_value=root), \
             patch.object(gui, "recover_pending_request", return_value=("", "", "")), \
             patch.object(gui.messagebox, "askyesno", return_value=False), \
             patch.object(gui.threading, "Thread") as thread:
            gui.VPSManager.run_switch(fake)
        thread.assert_not_called()
        self.assertIn("CANCELLED", fake.session_journal.render())

    def test_direction_arrow_and_disabled_unknown(self):
        for plan, label, enabled in ((("PC","VPS"),"Переключить →",True),
                                      (("VPS","PC"),"← Переключить",True),
                                      (None,"Переключить",False)):
            fake = SimpleNamespace(switch_plan=Mock(return_value=plan), switch_button=Mock(),
                                   update_robot_frames=Mock())
            gui.VPSManager.update_switch_button(fake)
            fake.switch_button.configure.assert_called_once_with(text=label)
            fake.switch_button.state.assert_called_once_with(["!disabled"] if enabled else ["disabled"])

    def test_robot_frames_independent_of_manual_target_and_clear_when_stale(self):
        for pair in ({"PC": PC, "VPS": VPS}, {"PC": VPS, "VPS": PC},
                     {"PC": PC, "VPS": PC}, None):
            for age in (0, 61):
                frames = {name: Mock() for name in ("PC", "VPS")}
                for frame in frames.values():
                    frame.cget.return_value = "neutral"
                fake = SimpleNamespace(busy=False, switch_cache=(0, None, (), 100-age, pair),
                                       overview_route=Mock(return_value=()), robot_frames=frames,
                                       target=Mock())
                with patch.object(gui.time, "monotonic", return_value=100):
                    gui.VPSManager.update_robot_frames(fake)
                for name, frame in frames.items():
                    color = "#22a447" if age == 0 and pair and pair[name].state == "RUNNING" else "neutral"
                    frame.configure.assert_called_once_with(highlightbackground=color, highlightcolor=color)
                fake.target.assert_not_called()

    def test_remote_stop_uses_one_pinned_uuid_even_after_timeout(self):
        import subprocess
        route = ("vps-host", "root", "pinned-key")
        with patch.object(gui, "recover_pending_request", return_value=("", "", "")), \
             patch.object(gui, "control_ssh_command", return_value=["ssh","pinned","submit"]) as command, \
             patch.object(gui, "precheck_laptop_owner_submit", return_value=(True,"")), \
             patch.object(gui, "remember_request_id") as remember, \
             patch.object(gui, "mark_request_terminal") as mark, \
             patch.object(gui.uuid, "uuid4", return_value=SimpleNamespace(hex="1"*32)), \
             patch.object(gui.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh",35)) as run, \
             patch.object(gui, "watch_owner_request", return_value=("success",
                     "REQUEST_ID="+"1"*32+"\nDESCRIPTION=BybitScanner stop "+PC.build+" origin=pc")) as watch:
            self.assertTrue(gui.switch_action("VPS","stop",PC,Path("PAPER"),route,"pc",Mock()))
        command.assert_called_once_with(*route,"stop",sha=PC.build,request_id="1"*32,origin="pc")
        remember.assert_called_once()
        run.assert_called_once()
        self.assertIn(" status "+ "1"*32, watch.call_args.args[0][-1])
        self.assertFalse(watch.call_args.kwargs["initially_submitted"])
        mark.assert_called_once_with("1"*32)

    def test_remote_start_requires_exact_start_postcheck_and_does_not_accept_degraded(self):
        route = ("vps-host", "root", "pinned-key")
        with patch.object(gui, "recover_pending_request", return_value=("", "", "")), \
             patch.object(gui, "control_ssh_command", return_value=["ssh","pinned","submit"]), \
             patch.object(gui, "precheck_laptop_owner_submit", return_value=(True,"")), \
             patch.object(gui, "remember_request_id"), patch.object(gui, "mark_request_terminal"), \
             patch.object(gui.subprocess, "run", return_value=SimpleNamespace(returncode=0,stdout="")), \
             patch.object(gui, "watch_owner_request", return_value=("degraded","")) as watch:
            self.assertFalse(gui.switch_action("VPS","start",VPS,Path("PAPER"),route,"pc",Mock()))
        self.assertIn("--verify-start "+VPS.build, watch.call_args.args[0][-1])

    def test_pc_actions_use_only_bound_canonical_launchers(self):
        from unittest.mock import MagicMock
        root = MagicMock()
        path = MagicMock()
        root.__truediv__ = Mock(return_value=path)
        path.is_file.return_value=True
        path.is_symlink.return_value=False
        path.__str__=lambda self: "owner-launcher.bat"
        root.__str__=lambda self: "owner-root"
        with patch.object(gui, "local_paper_root", return_value=root), \
             patch.object(gui.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(gui.switch_action("PC","stop",PC,root,(),"pc",Mock()))
            self.assertTrue(gui.switch_action("PC","start",VPS,root,(),"pc",Mock()))
        self.assertEqual(root.__truediv__.call_args_list[0].args, ("stop_robot_runtime.bat",))
        self.assertEqual(root.__truediv__.call_args_list[1].args, ("start_robot_runtime.bat",))
        self.assertEqual(run.call_args.args[0][-1],"ALL")

    def test_session_copy_only_static_button_labels_not_clipboard_or_raw_results(self):
        journal = SessionJournal(limit=3)
        fake = SimpleNamespace(session_journal=journal, target=Mock(), clipboard_clear=Mock(),
                               clipboard_append=Mock(), update_idletasks=Mock(), write=Mock())
        fake.target.get.return_value = "PC"
        gui.VPSManager.session_click(fake, "Вставить SHA", lambda: "SECRET_CLIPBOARD")
        gui.journal_event(fake, "RESULT", "success", "1"*32)
        gui.VPSManager.session_click(fake, "Скопировать журнал сеанса",
                                    lambda: gui.VPSManager.copy_session(fake))
        payload = fake.clipboard_append.call_args.args[0]
        self.assertIn("CLICK Вставить SHA", payload)
        self.assertIn("REQUEST_ID=" + "1"*32, payload)
        self.assertNotIn("SECRET_CLIPBOARD", payload)
        journal.add("SELECT", "VPS", "Контур")
        self.assertIn("DROPPED=1", journal.render())


class OfflineEvidenceTests(unittest.TestCase):
    def test_stopped_evidence_from_disposable_db_and_autopilot_off(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "paper.sqlite"
            store = SQLiteStore.open(db)
            try:
                account = TradingAccountId("paper")
                store.initialize_robot_runtime_state(account, updated_at_ms=10)
                store.initialize_scanner_runtime_state(account, updated_at_ms=10)
                store.initialize_robot_autopilot_state(account, updated_at_ms=10)
                self.assertEqual(host.read_epoch(db), ("ROBOT_STOPPED","ROBOT_STOPPED",1,10))
                env = {"BYBITSCANNER_PAPER_DB": str(db)}
                with patch("tools.legacy_runtime_process.probe_listener_pids", return_value=()):
                    proof = host.observe(root, env, "a"*40, vps=False)
                self.assertEqual(proof.state,"STOPPED")
                with patch("tools.legacy_runtime_process.probe_listener_pids", return_value=(99,)):
                    with self.assertRaisesRegex(SwitchBlocked, "LISTENER"):
                        host.observe(root, env, "a"*40, vps=False)
                store.update_robot_autopilot_state(account, mode="PAPER_AUTO",
                                                   expected_version=1, updated_at_ms=20)
                with self.assertRaisesRegex(SwitchBlocked, "DURABLE_STOP"):
                    host.read_epoch(db)
            finally:
                store.close()


class LocalIncidentArchiveTests(unittest.TestCase):
    def test_reads_existing_archives_only_and_does_not_echo_raw_fields(self):
        import json
        from robot_failure_diagnostics import record_robot_incident
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            directory = root / "runtime" / "terminal" / "owner_incidents"
            self.assertTrue(record_robot_incident(
                incident_type="PAPER_OWNER_OBSERVABILITY", stage="OWNER_SLOW",
                reason_code="OWNER_SLOW", timestamp_ms=1234,
                facts={"processing_ms": 205.5, "token": "SECRET", "task_label": "SECRET"},
                incident_dir=directory,
            ))
            self.assertTrue(record_robot_incident(
                incident_type="ROBOT_CANDIDATE_FAILURE", stage="SECRET",
                reason_code="SECRET", timestamp_ms=2345,
                incident_dir=root / "robot_incidents",
            ))
            (directory / "99999999999999999999-aaaaaaaa.json").write_text(
                "SECRET" * 3000, encoding="utf-8")
            result = gui.local_recent_incidents(root)
            snapshot = json.loads(result)
            self.assertNotIn("SECRET", result)
            self.assertEqual(snapshot["effective_runtime_config"], "UNPROVEN")
            self.assertEqual(snapshot["assessment"], "UNKNOWN")
            self.assertEqual([x["event"] for x in snapshot["recent_incidents"]],
                             ["ROBOT_CANDIDATE_FAILURE", "OWNER_SLOW"], snapshot["sources"])
            self.assertEqual(snapshot["recent_incidents"][1]["processing_ms"], 205.5)

    def test_missing_archive_is_not_a_healthy_empty_log_or_created(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            snapshot = json.loads(gui.local_recent_incidents(root))
            self.assertEqual(set(snapshot["sources"].values()), {"NOT_FOUND"})
            self.assertEqual(snapshot["assessment"], "UNKNOWN")
            self.assertEqual(list(root.iterdir()), [])

    def test_worker_uses_bound_root_and_no_runtime_subprocess(self):
        fake = SimpleNamespace(events=Mock())
        with patch.object(gui, "local_paper_root", return_value=Path("bound")), \
             patch.object(gui, "local_recent_incidents", return_value="archive") as reader, \
             patch.object(gui.subprocess, "run") as run:
            gui.VPSManager.worker_local_incidents(fake)
        reader.assert_called_once_with(Path("bound"))
        run.assert_not_called()
        fake.events.put.assert_called_once_with(("local-incidents-observed", "archive"))


if __name__ == "__main__":
    unittest.main()
