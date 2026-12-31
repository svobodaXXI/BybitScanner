"""Offline contracts for one-shot owner monolith operations."""
import os
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tools import vps_owner_control as control

R = "a" * 32
SHA = "b" * 40


def isolated_owner_request_journal(tmp_path, monkeypatch):
    original = control._owner_request_path
    def local(request, *, create=False):
        return original(request, create=create, root=tmp_path / "transactions",
                        trusted_uid=os.geteuid())
    monkeypatch.setattr(control, "_owner_request_path", local)


def completed(cmd, code=0, out=""):
    return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")


class OwnerControlTests(unittest.TestCase):
    def setUp(self):
        # Windows smoke uses stdlib unittest without pytest or POSIX fsync.
        # Systemd command contracts use an isolated in-memory journal seam;
        # Linux integration tests below exercise the real durable filesystem.
        intents = {}
        def reserve(request, payload):
            if request in intents:
                raise FileExistsError(request)
            intents[request] = payload
        for name, side_effect in (
            ("_owner_request_path", lambda request: request),
            ("_read_request_intent", lambda request: intents.get(request)),
            ("_reserve_request_intent", reserve),
        ):
            mock = patch.object(control, name, side_effect=side_effect)
            mock.start()
            self.addCleanup(mock.stop)

    def test_component_submit_remains_detached_under_exact_owner_request(self):
        calls = []
        def run(cmd, **kwargs):
            calls.append(cmd)
            return completed(cmd, out="LoadState=not-found\n" if cmd[0] == "systemctl" else "")
        for action, request in (("robot-stop", "c" * 32), ("autopilot-off", "d" * 32)):
            self.assertEqual(control.submit(action, SHA, request, "test", run=run, uid=0), 0)
            self.assertEqual(calls[-1][-4:], ["tools.paper_maintenance", SHA, "--action", action])
            self.assertIn("--no-block", calls[-1])
            self.assertIn("--unit=" + control.unit_name(request), calls[-1])

    def test_robot_close_all_passes_same_owner_uuid_to_maintenance(self):
        calls = []
        def run(cmd, **kwargs):
            calls.append(cmd)
            return completed(cmd, out="LoadState=not-found\n" if cmd[0] == "systemctl" else "")
        self.assertEqual(control.submit("robot-close-all", SHA, R, "test", run=run, uid=0), 0)
        self.assertEqual(calls[-1][-6:], ["tools.paper_maintenance", SHA, "--action",
                                         "robot-close-all", "--component-request-id", R])

    def test_unknown_status_reports_only_valid_bound_request_intent(self):
        import json
        from contextlib import redirect_stdout
        from io import StringIO

        record = dict(schema=1, request_id=R, action="update-and-start",
                      target_sha=SHA, origin="private-origin",
                      expected_installed_sha="c" * 40)

        def encode(value):
            return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")

        cases = [
            (None, "ABSENT"),
            (encode(record), "RECORDED"),
            (b"partial", "UNPROVEN"),
            (encode(dict(record, request_id="d" * 32)), "UNPROVEN"),
            (encode(dict(record, expected_installed_sha=SHA)), "UNPROVEN"),
            (encode(dict(record, schema=True)), "UNPROVEN"),
            (encode(dict(record, origin="bad\norigin")), "UNPROVEN"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                calls = []
                def run(cmd, **kwargs):
                    calls.append(cmd[0])
                    return completed(cmd, out="LoadState=not-found\n")
                with (patch.object(control, "_read_request_intent", return_value=raw),
                      patch.object(control, "_reserve_request_intent") as reserve,
                      patch.object(control, "verify_start") as verify,
                      redirect_stdout(StringIO()) as reply):
                    self.assertEqual(control.status(R, run=run, verify_start_sha=SHA), 2)
                output = reply.getvalue()
                self.assertIn("STATUS=UNPROVEN", output)
                self.assertIn("REQUEST_INTENT=" + expected, output)
                self.assertEqual("INTENT_TARGET_SHA=" in output, expected == "RECORDED")
                self.assertNotIn("private-origin", output)
                self.assertNotIn("POSTCHECK=VERIFIED", output)
                reserve.assert_not_called()
                verify.assert_not_called()
                self.assertEqual(calls, ["systemctl"])

    def test_update_postcheck_is_read_only_and_fails_closed(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        target = "b" * 40
        identity = "a" * 64
        data = {
            "/api/health": {"ok": True, "component": "paper_backend",
                            "mode": "paper", "build_sha": target,
                            "paper_live_safe": True, "robot_admission_ready": False,
                            "database_identity": identity},
            "/api/scanner/status": {"ok": True, "mode": "SCANNER_STOPPED",
                                     "worker_quiescent": True},
            "/api/robot/autopilot": {"ok": True, "mode": "OFF"},
            "/api/robot/protection-health": {"ok": True, "healthy": True,
                         "covered_symbols": [], "armed_symbols": [],
                         "coverage_roles": {}, "unhealthy_symbols": {}},
            "/health": {"component": "telegram_monitoring",
                         "status": "ready", "database_identity": identity},
        }

        def getter(url, timeout):
            self.assertEqual(timeout, 3)
            key = "/health" if ":8766" in url else url.split(":8765", 1)[1]
            return SimpleNamespace(status=200, json=lambda: data[key])

        def check():
            out = StringIO()
            with redirect_stdout(out):
                result = control.verify_update(target)
            return result, out.getvalue()

        from unittest.mock import Mock
        from unittest.mock import patch as mock_patch
        import sys
        fake = SimpleNamespace(
            _durable_editor_freeze=Mock(return_value=identity),
            _paper_start_quiescent=Mock(return_value=True),
        )
        with (patch("tools.vps_release_identity.verify_release", return_value=target),
              patch("tools.runtime_intent.http_get", side_effect=getter),
              mock_patch.dict(sys.modules, {"tools.paper_maintenance": fake})):
            self.assertEqual(check()[0], 0)
            self.assertIn("POSTCHECK=VERIFIED_EDITOR_ONLY", check()[1])
            data["/api/robot/protection-health"]["covered_symbols"] = ["BTCUSDT"]
            self.assertEqual(check()[0], 2)
            data["/api/robot/protection-health"]["covered_symbols"] = []
            data["/health"]["database_identity"] = "c" * 64
            self.assertEqual(check()[0], 2)
        self.assertEqual(control.verify_update("invalid"), 2)

    def test_finished_status_requires_bound_update_postcheck(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        output = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
                  "Result=success\nExecMainStatus=0\n"
                  "Description=BybitScanner update " + SHA[:12] + " origin=win-laptop\n")
        run = lambda cmd, **kw: completed(cmd, out=output)
        for proof, expected in ((0, 0), (2, 2)):
            with patch.object(control, "verify_update", return_value=proof) as check:
                with redirect_stdout(StringIO()) as reply:
                    self.assertEqual(control.status(R, run=run, verify_sha=SHA), expected)
                self.assertIn("STATUS=FINISHED_OK", reply.getvalue())
                check.assert_called_once_with(SHA)
        with patch.object(control, "verify_update") as check:
            self.assertEqual(control.status(R, run=run), 0)
            check.assert_not_called()
        # New units use the full SHA while old ones remain read-only queryable.
        full = output.replace(SHA[:12] + " origin=", SHA + " origin=")
        with patch.object(control, "verify_update", return_value=0) as check:
            self.assertEqual(control.status(
                R, run=lambda cmd, **kw: completed(cmd, out=full),
                verify_sha=SHA,
            ), 0)
            check.assert_called_once_with(SHA)
        unrelated = output.replace("BybitScanner update", "BybitScanner start")
        with patch.object(control, "verify_update") as check:
            with redirect_stdout(StringIO()) as receipt:
                self.assertEqual(
                    control.status(R, run=lambda cmd, **kw: completed(cmd, out=unrelated),
                                   verify_sha=SHA), 2)
            self.assertIn("POSTCHECK=BLOCKED_REQUEST_TARGET_MISMATCH", receipt.getvalue())
            check.assert_not_called()

    def test_finished_status_reports_pin_without_changing_paper_verdict(self):
        from contextlib import redirect_stdout
        from io import StringIO

        for action, proof_name, proof_arg in (
            ("update", "verify_update", "verify_sha"),
            ("update-and-start", "verify_start", "verify_start_sha"),
        ):
            out = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
                   "Result=success\nExecMainStatus=0\n"
                   f"Description=BybitScanner {action} {SHA} origin=win-pc\n")
            calls = []
            def run(cmd, **kw):
                calls.append(cmd)
                return completed(cmd, out=out)
            for rc in (0, 2):
                for pin, expected in (("MATCHED", "MATCHED"), ("MISMATCH", "MISMATCH"),
                                      ("private-detail", "UNPROVEN")):
                    # This cross-platform unit test checks the status adapter.
                    # The real POSIX pin reader is covered by Linux protocol tests.
                    import sys
                    from unittest.mock import Mock
                    read = Mock(return_value=pin)
                    fake = SimpleNamespace(read_pin_status=read)
                    with (patch.object(control, proof_name, return_value=rc) as proof,
                          patch.dict(sys.modules, {"tools.github_diagnostic_runtime": fake}),
                          redirect_stdout(StringIO()) as reply):
                        self.assertEqual(control.status(R, run=run, **{proof_arg: SHA}), rc)
                        proof.assert_called_once_with(SHA)
                        read.assert_called_once_with(SHA)
                    self.assertIn("DIAGNOSTIC_PIN_STATUS=" + expected, reply.getvalue())
                    self.assertNotIn("private-detail", reply.getvalue())
            self.assertTrue(all(cmd[:2] == ["systemctl", "show"] for cmd in calls))

    def test_invalid_update_proof_does_not_skip_durable_checks(self):
        import sys
        from unittest.mock import patch, Mock
        fake = SimpleNamespace(
            _durable_editor_freeze=Mock(side_effect=ValueError("PAPER_unproven")),
            _paper_start_quiescent=Mock(return_value=True),
        )
        with (patch("tools.vps_release_identity.verify_release", return_value=SHA),
              patch.dict(sys.modules, {"tools.paper_maintenance": fake}),
              patch("tools.runtime_intent.http_get") as getter):
            self.assertEqual(control.verify_update(SHA), 2)
            fake._durable_editor_freeze.assert_called_once()
            fake._paper_start_quiescent.assert_not_called()
            getter.assert_not_called()

    def test_submit_detaches_exact_action_without_shell_or_runtime_bypass(self):
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            if cmd[0] == "systemctl":
                return completed(cmd, out="LoadState=not-found\n")
            return completed(cmd, out="Running as unit")

        self.assertEqual(control.submit("update", SHA, R, "win-DESKTOP", run=run, uid=0), 0)
        self.assertEqual(len(calls), 2)
        started = calls[1]
        self.assertEqual(started[0], "systemd-run")
        self.assertIn("--no-block", started)
        self.assertIn("--remain-after-exit", started)
        self.assertIn("--property=Type=oneshot", started)
        self.assertIn("--unit=" + control.unit_name(R), started)
        self.assertIn("--description=BybitScanner update " + SHA + " origin=win-DESKTOP", started)
        self.assertEqual(started[-5:], ["-m", "tools.paper_maintenance", SHA,
                                         "--action", "update"])
        self.assertNotIn("systemctl stop", " ".join(started))

    def test_pairing_uses_existing_detached_owner_operation_without_secret_in_argv(self):
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            if cmd[0] == "systemctl":
                return completed(cmd, out="LoadState=not-found\n")
            return completed(cmd, out="Running as unit")

        self.assertEqual(control.submit("provision-owner-pc", SHA, R,
                                        "win-DESKTOP", run=run, uid=0), 0)
        started = calls[-1]
        self.assertEqual(started[-5:], ["-m", "tools.paper_maintenance", SHA,
                                         "--action", "provision-owner-pc"])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("BYBITSCANNER_SIMULATOR_BRIDGE", " ".join(started))

    def test_duplicate_request_never_restarts_release(self):
        calls = []
        description = f"BybitScanner stop {SHA} origin=vps-console"

        def run(cmd, **_kw):
            calls.append(cmd)
            if "--property=LoadState,Description" in cmd:
                return completed(cmd, out=f"LoadState=loaded\nDescription={description}\n")
            return completed(cmd, out=(
                "LoadState=loaded\nActiveState=active\nSubState=exited\n"
                f"Result=success\nExecMainStatus=0\nDescription={description}\n"))

        self.assertEqual(control.submit("stop", SHA, R, "vps-console",
                                        run=run, uid=0), 0)
        self.assertFalse(any(cmd[0] == "systemd-run" for cmd in calls))

    def test_same_uuid_different_action_sha_origin_or_legacy_unit_fails_closed(self):
        calls = []
        stored = f"BybitScanner update {SHA} origin=win-pc"

        def run(cmd, **_kw):
            calls.append(cmd)
            return completed(cmd, out="LoadState=loaded\nDescription=" + stored + "\n")

        for action, sha, origin in (
            ("start", SHA, "win-pc"),
            ("update", "c" * 40, "win-pc"),
            ("update", SHA, "win-laptop"),
        ):
            with self.subTest(action=action, sha=sha, origin=origin):
                self.assertEqual(
                    control.submit(action, sha, R, origin, run=run, uid=0), 2,
                )

        # The old short SHA is not a whole-payload identity. It can still be
        # examined through read-only status(), but cannot authorize a submit.
        stored = f"BybitScanner update {SHA[:12]} origin=win-pc"
        self.assertEqual(control.submit(
            "update", SHA, R, "win-pc", run=run, uid=0,
        ), 2)
        self.assertFalse(any(cmd[0] == "systemd-run" for cmd in calls))

    def test_existing_take_closed_uuid_can_be_queried_after_stage_was_removed(self):
        from unittest.mock import patch
        label = f"BybitScanner update-take-closed {SHA} origin=win-pc"
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            if "--property=LoadState,Description" in cmd:
                return completed(cmd, out=f"LoadState=loaded\nDescription={label}\n")
            return completed(cmd, out=(
                "LoadState=loaded\nActiveState=activating\nSubState=start\n"
                f"Result=success\nExecMainStatus=0\nDescription={label}\n"
            ))

        # Reading an existing detached request is independent of its staging
        # checkout; the status remains RUNNING and nothing can be re-submitted.
        with patch.object(control, "_verified_take_closed_stage") as stage:
            self.assertEqual(control.submit(
                "update-take-closed", SHA, R, "win-pc", run=run, uid=0,
            ), 3)
            stage.assert_not_called()
        self.assertFalse(any(cmd[0] == "systemd-run" for cmd in calls))

    def test_ambiguous_systemd_probe_never_reserves_or_dispatches(self):
        from contextlib import redirect_stdout
        from io import StringIO

        description = f"BybitScanner update {SHA} origin=win-pc"
        for output in (
            "LoadState=loaded\nLoadState=not-found\n",
            "LoadState=not-found\nLoadState=not-found\n",
            f"LoadState=loaded\nDescription=foreign\nDescription={description}\n",
            f"LoadState=not-found\nDescription=foreign\nDescription={description}\n",
        ):
            with self.subTest(output=output):
                calls = []

                def run(cmd, **_kw):
                    calls.append(cmd[0])
                    return completed(cmd, out=output)

                with (patch.object(control, "_reserve_request_intent") as reserve,
                      redirect_stdout(StringIO()) as reply):
                    rc = control.submit("update", SHA, R, "win-pc", run=run, uid=0)
                self.assertEqual(rc, 2)
                self.assertIn("SUBMISSION=UNPROVEN REQUEST_ID=" + R, reply.getvalue())
                reserve.assert_not_called()
                self.assertEqual(calls, ["systemctl"])

    def test_unknown_submission_is_never_automatically_replayed(self):
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            if cmd[0] == "systemctl":
                return completed(cmd, out="LoadState=not-found\n")
            return completed(cmd, 1)

        self.assertEqual(control.submit("update", SHA, R, "vps-console",
                                        run=run, uid=0), 2)
        self.assertEqual(sum(cmd[0] == "systemd-run" for cmd in calls), 1)

    def test_transport_failure_is_unproven_and_never_replayed(self):
        from contextlib import redirect_stdout
        from io import StringIO

        for failure in (OSError("transport"), subprocess.TimeoutExpired("systemd", 20)):
            request = R if isinstance(failure, OSError) else "c" * 32
            for phase in ("probe", "dispatch", "status"):
                with self.subTest(failure=type(failure).__name__, phase=phase):
                    calls = []

                    def run(cmd, **_kw):
                        calls.append(cmd[0])
                        if phase != "dispatch" or cmd[0] == "systemd-run":
                            raise failure
                        return completed(cmd, out="LoadState=not-found\n")

                    with redirect_stdout(StringIO()) as reply:
                        if phase == "status":
                            rc = control.status(request, run=run, verify_start_sha=SHA)
                        else:
                            rc = control.submit("update-and-start", SHA, request, "vps-console",
                                                run=run, uid=0)
                    self.assertEqual(rc, 2)
                    self.assertIn(request, reply.getvalue())
                    self.assertIn("STATUS=UNPROVEN" if phase == "status" else
                                  "SUBMISSION=UNPROVEN", reply.getvalue())
                    self.assertNotIn("FINISHED_OK", reply.getvalue())
                    self.assertNotIn("SUBMISSION=ACCEPTED", reply.getvalue())
                    self.assertEqual(calls, ["systemctl", "systemd-run"] if
                                     phase == "dispatch" else ["systemctl"])

    def test_invalid_inputs_rejected_before_systemd(self):
        def forbidden(*_a, **_kw):
            self.fail("no subprocess on invalid intent")

        for action, sha, req, origin, uid in (
            ("delete", SHA, R, "vps-console", 0),
            ("update", "installed", R, "vps-console", 0),
            ("update", SHA, "invalid", "vps-console", 0),
            ("update", SHA, R, "a;id", 0),
            ("stop", SHA, R, "vps-console", 1000),
        ):
            with self.subTest(action=action, sha=sha, req=req, origin=origin):
                with self.assertRaises(ValueError):
                    control.submit(action, sha, req, origin, run=forbidden, uid=uid)

    def test_status_distinguishes_finished_running_failed_and_unproven(self):
        template = "LoadState=loaded\nActiveState={active}\nSubState={sub}\nResult={result}\nExecMainStatus={code}\n"
        for active, sub, result, code, expected in (
            ("active", "exited", "success", "0", 0),
            ("activating", "start", "success", "0", 3),
            ("failed", "failed", "exit-code", "2", 2),
            ("inactive", "dead", "success", "0", 2),
            ("inactive", "dead", "", "0", 2),
            ("active", "running", "success", "0", 3),
            ("active", "exited", "success", "1", 2),
        ):
            with self.subTest(active=active):
                self.assertEqual(control.status(R, run=lambda cmd, **_kw: completed(
                    cmd, out=template.format(active=active, sub=sub, result=result, code=code))),
                    expected)
        self.assertEqual(control.status(R, run=lambda cmd, **_kw: completed(
            cmd, out="LoadState=not-found\n")), 2)

    def test_inactive_owner_unit_is_never_reported_as_running(self):
        response = ("LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                    "Result=success\nExecMainStatus=0\n")
        import io
        from contextlib import redirect_stdout
        printed = io.StringIO()
        with redirect_stdout(printed):
            exit_code = control.status(
                R, run=lambda cmd, **_kw: completed(cmd, out=response))
        self.assertEqual(exit_code, 2)
        self.assertIn("STATUS=UNPROVEN", printed.getvalue())
        self.assertNotIn("STATUS=RUNNING", printed.getvalue())

    def test_console_lists_same_requests_without_mutation(self):
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            return completed(cmd, out=control.unit_name(R) + " loaded active exited ...\n")

        self.assertEqual(control.list_requests(run=run), 0)
        self.assertEqual(calls[0][0:2], ["systemctl", "list-units"])




class StartReceiptOwnerTests(unittest.TestCase):
    def test_start_receipt_requires_exact_bound_current_paper_proof(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        for action, target, expected, rc in (
            ("start", SHA, "installed", 0),
            ("start", SHA, SHA, 0),
            ("update-and-start", SHA, SHA, 0),
            ("stop", SHA, SHA, 2),
            ("start", SHA[:12], "installed", 2),
            ("start", SHA, "c" * 40, 2),
        ):
            output = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
                      "Result=success\nExecMainStatus=0\n"
                      f"Description=BybitScanner {action} {target} origin=win-laptop\n")
            with patch.object(control, "verify_start", return_value=0) as verify:
                with redirect_stdout(StringIO()):
                    assert control.status(R, run=lambda cmd, **kw: completed(cmd, out=output),
                                          verify_start_sha=expected) == rc
                if rc == 0:
                    verify.assert_called_once_with(SHA)
                else:
                    verify.assert_not_called()


    def test_start_postcheck_uses_readonly_canonical_readiness(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch, Mock
        import sys

        readiness = Mock(return_value="READY: canonical full PAPER")
        fake = SimpleNamespace(_paper_full_readiness=readiness,
                               _sealed_degraded_core=Mock(return_value=False))
        with (patch("tools.vps_release_identity.verify_release", return_value=SHA) as identity,
              patch.dict(sys.modules, {"tools.paper_maintenance": fake})):
            with redirect_stdout(StringIO()) as receipt:
                assert control.verify_start(SHA) == 0
            assert "POSTCHECK=VERIFIED_PAPER_READY" in receipt.getvalue()
            assert "INSTALLED_SHA=" + SHA in receipt.getvalue()
            assert readiness.call_args.kwargs["target"] == SHA
            assert readiness.call_args.kwargs["require_gitless_telegram"] is True
            readiness.return_value = "BLOCKED: protection"
            with redirect_stdout(StringIO()) as receipt:
                assert control.verify_start(SHA) == 2
            assert "POSTCHECK=BLOCKED_PAPER_READINESS" in receipt.getvalue()
            def core_only(**kwargs):
                kwargs["component_report"].update(
                    paper_core="READY", telegram="NOT_READY")
                return "BLOCKED: Gitless_PAPER_Telegram_or_database_identity_unproven"

            readiness.side_effect = core_only
            with redirect_stdout(StringIO()) as receipt:
                assert control.verify_start(SHA) == 2
            assert "PAPER_CORE_READINESS=READY" in receipt.getvalue()
            assert "TELEGRAM_READINESS=NOT_READY" in receipt.getvalue()
            assert "POSTCHECK=BLOCKED_PAPER_READINESS" in receipt.getvalue()
            assert "POSTCHECK=VERIFIED_PAPER_READY" not in receipt.getvalue()
            fake._sealed_degraded_core.return_value = True
            with redirect_stdout(StringIO()) as receipt:
                assert control.verify_start(SHA) == 0
            assert "POSTCHECK=VERIFIED_PAPER_CORE_ONLY" in receipt.getvalue()
            assert "POSTCHECK=VERIFIED_PAPER_READY" not in receipt.getvalue()
            readiness.side_effect = None
            readiness.reset_mock()
            identity.return_value = "c" * 40
            assert control.verify_start(SHA) == 2
            readiness.assert_not_called()


if __name__ == "__main__":
    unittest.main()


def test_readonly_refusal_recovery_is_one_pinned_detached_owner_request(monkeypatch, tmp_path):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from pathlib import Path
    stage = Path("/var/lib/bybitscanner-stage-git-" + SHA)
    monkeypatch.setattr(control, "_verified_take_closed_stage", lambda sha: stage)
    action = "update-after-readonly-stop-refusal"
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return completed(cmd, out="LoadState=not-found\n" if cmd[0] == "systemctl" else "")

    assert control.submit(action, SHA, R, "win-pc", run=run, uid=0) == 0
    assert len(calls) == 2
    assert calls[1][0] == "systemd-run"
    assert "--working-directory=" + str(stage) in calls[1]
    assert calls[1][-5:] == ["-m", "tools.paper_maintenance", SHA, "--action", action]
    assert "--description=BybitScanner " + action + " " + SHA + " origin=win-pc" in calls[1]


def test_readonly_refusal_recovery_requires_exact_paper_postcheck(monkeypatch):
    action = "update-after-readonly-stop-refusal"
    output = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
              "Result=success\nExecMainStatus=0\nDescription=BybitScanner "
              + action + " " + SHA + " origin=win-pc\n")
    checked = []
    monkeypatch.setattr(control, "verify_start", lambda target: (checked.append(target), 0)[1])
    run = lambda cmd, **kw: completed(cmd, out=output)
    assert control.status(R, run=run, verify_start_sha="c" * 40) == 2
    assert checked == []
    assert control.status(R, run=run, verify_start_sha=SHA) == 0
    assert checked == [SHA]


def test_take_closed_update_is_one_detached_pinned_stage_owner_request(monkeypatch, tmp_path):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from pathlib import Path
    target_stage = Path("/var/lib/bybitscanner-stage-git-" + SHA)
    monkeypatch.setattr(control, "_verified_take_closed_stage", lambda sha: target_stage)
    calls = []
    def run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[0] == "systemctl":
            return completed(cmd, out="LoadState=not-found\n")
        return completed(cmd, out="Running as unit")
    assert control.submit("update-take-closed", SHA, R, "win-PC", run=run, uid=0) == 0
    assert len(calls) == 2
    unit = calls[1]
    assert unit[0] == "systemd-run"
    assert "--remain-after-exit" in unit
    assert "--working-directory=" + str(target_stage) in unit
    assert unit[-5:] == ["-m", "tools.paper_maintenance", SHA,
                         "--action", "update-take-closed"]
    assert all("PAPER_AUTO" not in str(s) for s in unit)


def test_staged_coordinator_preserves_exact_owner_request_and_predecessor(tmp_path, monkeypatch, capsys):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from pathlib import Path
    import json
    import pytest
    stage = Path("/var/lib/bybitscanner-stage-git-" + SHA)
    monkeypatch.setattr(control, "_verified_take_closed_stage", lambda sha: stage)
    old = "c" * 40
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "systemctl":
            return completed(cmd, out="LoadState=not-found\n")
        return completed(cmd)

    with pytest.raises(ValueError, match="staged_coordinator_requires"):
        control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                       staged_coordinator=True)
    assert not calls
    assert control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                          staged_coordinator=True, expected_installed_sha=old) == 0
    assert len(calls) == 2
    unit = calls[1]
    assert "--working-directory=" + str(stage) in unit
    assert unit[-7:] == ["-m", "tools.paper_maintenance", SHA,
                         "--action", "update-and-start",
                         "--expected-installed-sha", old]
    recorded = control._owner_request_path(R).read_bytes()
    assert json.loads(recorded)["staged_coordinator"] is True
    assert control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                          expected_installed_sha=old) == 2
    assert "IDENTITY_MISMATCH" in capsys.readouterr().out
    assert control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                          staged_coordinator=True, expected_installed_sha=old) == 2
    assert control._owner_request_path(R).read_bytes() == recorded
    assert sum(cmd[0] == "systemd-run" for cmd in calls) == 1
    control._print_unknown_request_intent(R)
    assert "REQUEST_INTENT=RECORDED" in capsys.readouterr().out


def test_take_closed_update_refuses_unverified_old_installed_source(monkeypatch, tmp_path):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from pathlib import Path
    import pytest
    monkeypatch.setattr(control, "__file__", "/opt/BybitScanner/tools/vps_owner_control.py")
    calls = []
    def read_only_probe(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[0] == "systemctl"  # UUID status is safe even on old source.
        return completed(cmd, out="LoadState=not-found\nDescription=\n")
    with pytest.raises(ValueError, match="verified_target_stage"):
        control.submit("update-take-closed", SHA, R, "win-PC",
                       run=read_only_probe, uid=0)
    assert len(calls) == 1  # Never submit a new stage from an old checkout.


def test_finished_take_closed_update_requires_same_exact_postcheck():
    from unittest.mock import patch
    output = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
              "Result=success\nExecMainStatus=0\n"
              "Description=BybitScanner update-take-closed " + SHA[:12]
              + " origin=win-PC\n")
    run = lambda cmd, **kw: completed(cmd, out=output)
    with patch.object(control, "verify_update", return_value=2) as checker:
        assert control.status(R, run=run, verify_sha=SHA) == 2
        checker.assert_called_once_with(SHA)



def test_owner_github_status_enable_is_one_pinned_detached_request(monkeypatch, tmp_path):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from tools import vps_release_identity as identity
    monkeypatch.setattr(identity, "verify_release", lambda root: SHA)
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return completed(cmd, out="LoadState=not-found\n" if cmd[0] == "systemctl" else "")
    assert control.submit("github-status-enable", "installed", R,
                          "win-laptop", run=run, uid=0) == 0
    assert len(calls) == 2
    assert calls[1][0] == "systemd-run"
    assert calls[1][-3:] == [SHA, "--action", "github-status-enable"]
    assert "--description=BybitScanner github-status-enable " + SHA + " origin=win-laptop" in calls[1]


def test_diagnostic_owner_outcome_exact_identity_and_canonical_postcheck(monkeypatch):
    calls, proofs = [], []
    active, sub, result, code = "active", "exited", "success", "0"
    description = f"BybitScanner update {SHA} origin=PRIVATE-DESKTOP"

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[:2] == ["systemctl", "show"]
        assert cmd[-1] == control.unit_name(R)
        return completed(cmd, out=(
            f"LoadState=loaded\nActiveState={active}\nSubState={sub}\n"
            f"Result={result}\nExecMainStatus={code}\nDescription={description}\n"))

    def proof(target):
        proofs.append(target)
        print("POSTCHECK=VERIFIED_EDITOR_ONLY")
        print("PRIVATE_DATABASE_IDENTITY")
        return 0

    monkeypatch.setattr(control, "verify_update", proof)
    read = lambda: control.read_diagnostic_outcome(R, "update", SHA, run=run)
    value = read()
    assert value == dict(owner_request_id=R, owner_action="update", target_sha=SHA,
                         state="FINISHED_OK", result="success", exit_code=0,
                         postcheck="VERIFIED_EDITOR_ONLY")
    assert proofs == [SHA] and len(calls) == 1
    for wrong in (f"BybitScanner update {SHA[:12]} origin=win-pc",
                  f"BybitScanner stop {SHA} origin=win-pc",
                  f"BybitScanner update {'c'*40} origin=win-pc"):
        description = wrong
        assert read()["state"] == "UNPROVEN"
    description = f"BybitScanner update {SHA} origin=win-pc"
    active, sub, result, code = "failed", "failed", "exit-code", "2"
    value = read()
    assert (value["state"], value["exit_code"], value["postcheck"]) == ("FAILED", 2, "NOT_RUN")
    active, sub, result, code = "activating", "start", "success", "0"
    assert read()["state"] == "RUNNING"
    assert read()["exit_code"] is None
    assert proofs == [SHA]
    active, sub, result, code = "active", "exited", "success", "0"
    monkeypatch.setattr(control, "verify_update", lambda _: 0)
    assert read()["postcheck"] == "BLOCKED"
    assert all(cmd[0] == "systemctl" and cmd[1] == "show" for cmd in calls)


def test_signed_start_owner_outcome_checks_current_readiness_without_mutations(monkeypatch):
    for action in ("start", "update-and-start"):
        fields = dict(active="active", sub="exited", result="success", code="0",
                      description=f"BybitScanner {action} {SHA} origin=private-origin")
        calls, proofs = [], []

        def run(cmd, **kwargs):
            calls.append(cmd)
            assert cmd[:2] == ["systemctl", "show"]
            assert cmd[-1] == control.unit_name(R)
            return completed(cmd, out=(
                f"LoadState=loaded\nActiveState={fields['active']}\n"
                f"SubState={fields['sub']}\nResult={fields['result']}\n"
                f"ExecMainStatus={fields['code']}\nDescription={fields['description']}\n"))

        def proof(target):
            proofs.append(target)
            print("POSTCHECK=VERIFIED_PAPER_READY")
            print("PRIVATE_RUNTIME_DETAIL")
            return 0

        monkeypatch.setattr(control, "verify_start", proof)
        monkeypatch.setattr(control, "verify_update",
                            lambda *_: (_ for _ in ()).throw(AssertionError("wrong postcheck")))
        read = lambda: control.read_diagnostic_outcome(R, action, SHA, run=run)
        assert read() == dict(owner_request_id=R, owner_action=action, target_sha=SHA,
                              state="FINISHED_OK", result="success", exit_code=0,
                              postcheck="VERIFIED_PAPER_READY")
        assert proofs == [SHA]
        fields["description"] = f"BybitScanner {action} {'c' * 40} origin=private-origin"
        assert read()["state"] == "UNPROVEN"
        fields["description"] = f"BybitScanner {action} {SHA} origin=private-origin"
        fields.update(active="activating", sub="start")
        assert read()["postcheck"] == "NOT_RUN"
        fields.update(active="failed", sub="failed", result="exit-code", code="2")
        assert read()["postcheck"] == "NOT_RUN"
        assert proofs == [SHA]
        fields.update(active="active", sub="exited", result="success", code="0")
        monkeypatch.setattr(control, "verify_start", lambda _: 0)
        assert read()["postcheck"] == "BLOCKED"
        monkeypatch.setattr(control, "verify_start", lambda _: 2)
        assert read()["postcheck"] == "BLOCKED"
        assert len(calls) == 6


def test_durable_request_after_success(tmp_path, monkeypatch, capsys):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    _assert_durable_request_prevents_replay("success", capsys)


def test_durable_request_after_timeout(tmp_path, monkeypatch, capsys):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    _assert_durable_request_prevents_replay("timeout", capsys)


def _assert_durable_request_prevents_replay(dispatch_outcome, capsys):
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "systemctl":
            return completed(cmd, out="LoadState=not-found\n")
        assert control._owner_request_path(R).is_file()
        if dispatch_outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, 20)
        return completed(cmd)

    old = "c" * 40
    rc = control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                        expected_installed_sha=old)
    assert rc == (0 if dispatch_outcome == "success" else 2)
    path = control._owner_request_path(R)
    original = path.read_bytes()
    assert control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                          expected_installed_sha=old) == 2
    assert "durable intent exists" in capsys.readouterr().out
    assert control.submit("update-and-start", SHA, R, "win-pc", run=run, uid=0,
                          expected_installed_sha="d" * 40) == 2
    assert "IDENTITY_MISMATCH" in capsys.readouterr().out
    assert control.status(R, run=run, verify_start_sha=SHA) == 2
    output = capsys.readouterr().out
    assert "STATUS=UNPROVEN" in output
    assert "REQUEST_INTENT=RECORDED" in output
    assert "INTENT_ACTION=update-and-start" in output
    assert "INTENT_TARGET_SHA=" + SHA in output
    assert "INTENT_EXPECTED_INSTALLED_SHA=" + old in output
    assert "RECOVERY_BOUNDARY=DISPATCH_UNPROVEN" in output
    assert "POSTCHECK=VERIFIED" not in output
    assert path.read_bytes() == original
    assert calls == ["systemctl", "systemd-run", "systemctl", "systemctl"]


def test_untrusted_or_partial_intent_never_dispatches(tmp_path, monkeypatch):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    path = control._owner_request_path(R, create=True)
    path.write_bytes(b"partial")
    path.chmod(0o600)
    def forbidden(*args, **kwargs):
        raise AssertionError("no systemd operation on unsafe intent")
    assert control.submit("update", SHA, R, "win-pc", run=forbidden, uid=0) == 2
    assert path.read_bytes() == b"partial"
    path.unlink()
    target = tmp_path / "untouched"
    target.write_bytes(b"private")
    path.symlink_to(target)
    assert control.submit("update", SHA, R, "win-pc", run=forbidden, uid=0) == 2
    assert target.read_bytes() == b"private"


def test_fsync_failure_preserves_fence_and_prevents_dispatch(monkeypatch, tmp_path):
    isolated_owner_request_journal(tmp_path, monkeypatch)
    from tools import vps_gitless_release_activate as release
    sync = release._sync_directory
    def fail_on_intent_directory(path):
        if path.name == "transactions":
            raise OSError("fsync failure")
        sync(path)
    monkeypatch.setattr(release, "_sync_directory", fail_on_intent_directory)
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd[0])
        assert cmd[0] == "systemctl"
        return completed(cmd, out="LoadState=not-found\n")
    assert control.submit("update", SHA, R, "win-pc", run=run, uid=0) == 2
    assert control._owner_request_path(R).is_file()
    assert control.submit("update", SHA, R, "win-pc", run=run, uid=0) == 2
    assert calls == ["systemctl", "systemctl"]


def test_diagnostic_failed_release_exports_only_exact_invocation_blocker():
    invocation = "d" * 32
    line = ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: Robot PAUSED with OPEN trade: "
            "natural drain incomplete; backend retained for STOP/TAKE protection; no retry, no deployment")
    calls = []

    def read(output, journal_exit=0, invocation_id=invocation):
        def run(cmd, **kwargs):
            calls.append(cmd)
            assert kwargs["timeout"] == 12
            if cmd[:2] == ["systemctl", "show"]:
                return completed(cmd, out=(
                    "LoadState=loaded\nActiveState=failed\nSubState=failed\n"
                    "Result=exit-code\nExecMainStatus=2\n"
                    f"Description=BybitScanner update-and-start {SHA} origin=owner-powershell\n"
                    f"InvocationID={invocation_id}\n"))
            assert cmd[0] == "journalctl"
            assert "_SYSTEMD_UNIT=" + control.unit_name(R) in cmd
            assert "_SYSTEMD_INVOCATION_ID=" + invocation in cmd
            assert "--lines=2" in cmd
            assert "--grep=^" + line + "$" in cmd
            return completed(cmd, code=journal_exit, out=output)

        return control.read_diagnostic_outcome(R, "update-and-start", SHA, run=run)

    assert read(line + "\n")["blocker_code"] == "NATURAL_DRAIN_INCOMPLETE"
    for output, code in (("", 0), (line + "\n" + line + "\n", 0),
                         ("PRIVATE_LOG_CONTENT\n", 0), (line + "\n", 1)):
        result = read(output, code)
        assert result["state"] == "FAILED"
        assert "blocker_code" not in result
        assert "PRIVATE_LOG_CONTENT" not in str(result)
    before = len(calls)
    assert "blocker_code" not in read(line, invocation_id="0" * 32)
    assert len(calls) == before + 1


def test_standalone_stop_continuation_is_pinned_detached_owner_request(monkeypatch, tmp_path, capsys):
    import json
    import pytest
    from pathlib import Path
    isolated_owner_request_journal(tmp_path, monkeypatch)
    stage = Path("/var/lib/bybitscanner-stage-git-" + SHA)
    monkeypatch.setattr(control, "_verified_take_closed_stage", lambda sha: stage)
    action, old = "stop-after-unsealed-refusal", "c" * 40
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return completed(cmd, out="LoadState=not-found\n" if cmd[0] == "systemctl" else "")
    with pytest.raises(ValueError, match="pinned_stage_and_predecessor"):
        control.submit(action, SHA, R, "win-pc", run=run, uid=0)
    with pytest.raises(ValueError, match="pinned_stage_and_predecessor"):
        control.submit(action, SHA, R, "win-pc", run=run, uid=0,
                       expected_installed_sha=old)
    assert not calls
    assert control.submit(action, SHA, R, "win-pc", run=run, uid=0,
                          expected_installed_sha=old, staged_coordinator=True) == 0
    assert len(calls) == 2
    assert "--working-directory=" + str(stage) in calls[1]
    assert calls[1][-7:] == ["-m", "tools.paper_maintenance", SHA,
                             "--action", action, "--expected-installed-sha", old]
    recorded = control._owner_request_path(R).read_bytes()
    record = json.loads(recorded)
    assert record["action"] == action and record["expected_installed_sha"] == old
    assert record["staged_coordinator"] is True
    assert control.submit(action, SHA, R, "win-pc", run=run, uid=0,
                          expected_installed_sha=old, staged_coordinator=True) == 2
    assert sum(cmd[0] == "systemd-run" for cmd in calls) == 1
    assert control._owner_request_path(R).read_bytes() == recorded
    control._print_unknown_request_intent(R)
    assert "REQUEST_INTENT=RECORDED" in capsys.readouterr().out
