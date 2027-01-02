"""One explicit component action against the identified running PAPER owner.

No bootstrap, direct order engine, SQLite access, process stop or mutation retry.
VPS callers must use the existing detached owner operation and lifecycle lock.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from tools.runtime_intent import expected_database_identity

ACTIONS = ("robot-stop", "autopilot-off", "autopilot-paper-auto", "robot-close-all",
           "start-robot", "start-scanner", "scanner-pause", "scanner-resume", "scanner-stop")
BASE = "http://127.0.0.1:8765"
SHA = re.compile(r"[0-9a-f]{40}\Z")
IDENTITY = re.compile(r"[0-9a-f]{64}\Z")
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_REPLY = 1024 * 1024


class ControlBlocked(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ControlBlocked("unexpected_redirect")


def request(path, payload=None, *, token=None, expected_instance=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token is not None:
        from tools.vps_paper_auto_start import HEADER
        headers[HEADER] = token
    if expected_instance is not None:
        headers["X-BybitScanner-Expected-Process-Instance"] = expected_instance
    req = Request(BASE + path, method="GET" if payload is None else "POST",
                  data=None if payload is None else json.dumps(payload).encode("utf-8"),
                  headers=headers)
    with opener.open(req, timeout=180 if path in ("/api/robot/close-all-now", "/api/runtime/intent") else 40 if payload is not None else 5) as response:
        raw = response.read(MAX_REPLY + 1)
        if response.status != 200 or len(raw) > MAX_REPLY:
            raise ControlBlocked("unexpected_response")
    result = json.loads(raw)
    if type(result) is not dict or result.get("ok") is not True:
        raise ControlBlocked("backend_refused")
    return result


def execute(action, *, sha, database_identity, fetch=request, token="", request_id="",
            clock=time.monotonic, sleep=time.sleep, expected_instance=None):
    """Return a receipt only for a proven state on the same backend instance."""
    if (action not in ACTIONS or not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(database_identity, str) or not IDENTITY.fullmatch(database_identity)):
        raise ControlBlocked("invalid_target")
    def health(require_admission=False, require_scanner=False):
        body = fetch("/api/health")
        if (body.get("ok") is not True or body.get("component") != "paper_backend"
                or body.get("mode") != "paper" or body.get("paper_live_safe") is not True
                or body.get("build_sha") != sha or body.get("database_identity") != database_identity
                or type(body.get("process_instance_id")) is not str
                or not body["process_instance_id"]):
            raise ControlBlocked("paper_owner_identity_unproven")
        if require_admission and (body.get("robot_admission_ready") is not True
                                  or body.get("scanner_acceptance_ready") is not True):
            raise ControlBlocked("paper_admission_changed_before_dispatch")
        if require_scanner and body.get("scanner_acceptance_ready") is not True:
            raise ControlBlocked("scanner_acceptance_unproven")
        return body["process_instance_id"]

    if action == "robot-close-all":
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ControlBlocked("invalid_close_request_id")
    elif request_id:
        raise ControlBlocked("unexpected_request_id")
    instance = health()
    if expected_instance is not None and instance != expected_instance:
        raise ControlBlocked("bootstrap_owner_changed")
    if action in ("start-robot", "start-scanner"):
        # The VPS Backend is systemd-owned. Do not start it, Telegram or the
        # other component here. The canonical Runtime Intent owns convergence.
        intent = "ROBOT" if action == "start-robot" else "SCANNER"
        if health() != instance:
            raise ControlBlocked("owner_changed_before_dispatch")
        reply = fetch("/api/runtime/intent", {"intent": intent})
        expected = ({"robot": "READY", "protection": "HEALTHY"} if intent == "ROBOT"
                    else {"scanner": "RUNNING"})
        if (reply.get("ok") is not True or reply.get("intent") != intent
                or reply.get("blocked_by") != [] or reply.get("final") != expected):
            raise ControlBlocked("runtime_intent_unproven")
        if intent == "ROBOT":
            state = fetch("/api/robot/state")
            protection = fetch("/api/robot/protection-health")
            if (state.get("ok") is not True or state.get("mode") != "ROBOT_RUNNING"
                    or state.get("recovery_status") != "READY"
                    or protection.get("ok") is not True or protection.get("healthy") is not True):
                raise ControlBlocked("robot_start_postcondition_unproven")
        else:
            state = fetch("/api/scanner/status")
            if state.get("ok") is not True or state.get("mode") != "SCANNER_RUNNING":
                raise ControlBlocked("scanner_start_postcondition_unproven")
        if health() != instance:
            raise ControlBlocked("postcondition_unproven")
        return "COMPONENT_POSTCONDITION=" + action
    if action in ("scanner-pause", "scanner-resume", "scanner-stop"):
        transition = {
            "scanner-pause": ("pause", "SCANNER_RUNNING", "SCANNER_PAUSED"),
            "scanner-resume": ("resume", "SCANNER_PAUSED", "SCANNER_RUNNING"),
            "scanner-stop": ("stop", None, "SCANNER_STOPPED"),
        }
        verb, required, expected = transition[action]
        state = fetch("/api/scanner/status")
        if (state.get("ok") is not True
                or state.get("mode") not in ("SCANNER_RUNNING", "SCANNER_PAUSED", "SCANNER_STOPPED")
                or required is not None and state.get("mode") != required):
            raise ControlBlocked("scanner_transition_unproven")
        # A resume is not a start: never translate it to the SCANNER intent
        # (which could start a STOPPED scanner after a concurrent state change).
        if health(require_scanner=verb == "resume") != instance:
            raise ControlBlocked("scanner_owner_or_readiness_unproven")
        result = fetch("/api/scanner/" + verb, {})
        if result.get("ok") is not True or result.get("mode") != expected:
            raise ControlBlocked("scanner_command_unproven")
        # STOPPED is committed before the child drains (same boundary as the
        # canonical runtime shutdown). Poll only the read-only status, bounded;
        # never re-POST STOP or progress to Robot/Backend shutdown.
        deadline = clock() + 15
        while True:
            after = fetch("/api/scanner/status")
            if after.get("ok") is not True or after.get("mode") != expected:
                raise ControlBlocked("scanner_postcondition_unproven")
            if verb != "stop" or after.get("worker_quiescent") is True:
                break
            if after.get("worker_quiescent") is not False or clock() >= deadline:
                raise ControlBlocked("scanner_worker_quiescence_unproven")
            sleep(min(0.5, max(0, deadline - clock())))
        if health() != instance:
            raise ControlBlocked("scanner_postcondition_unproven")
        return "COMPONENT_POSTCONDITION=" + action
    if action == "autopilot-paper-auto":
        from tools.vps_paper_auto_start import enable_authorized_paper_auto

        def guarded_fetch(path, *, data=None, token=None):
            if data is not None:
                if health(require_admission=True) != instance:
                    raise ControlBlocked("owner_changed_before_dispatch")
                if expected_instance is not None:
                    return fetch(path, data, token=token,
                                 expected_instance=instance)
                return fetch(path, data, token=token)
            return fetch(path)

        enable_authorized_paper_auto(expected_db=database_identity, token=token,
                                     fetch=guarded_fetch)
        if health() != instance:
            raise ControlBlocked("postcondition_unproven")
        return "COMPONENT_POSTCONDITION=" + action
    if action == "robot-close-all":
        status = "/api/robot/state"
        before = fetch(status)
        if (before.get("ok") is not True or before.get("mode") != "ROBOT_RUNNING"
                or before.get("recovery_status") not in ("READY", "PAUSED")):
            raise ControlBlocked("close_all_state_unproven")
        if health() != instance:
            raise ControlBlocked("owner_changed_before_dispatch")
        client_id = "cc-" + request_id
        response = fetch("/api/robot/close-all-now", {"client_action_id": client_id})
        results = response.get("results")
        # positions may still contain MANUAL exposure, deliberately out of scope.
        # The canonical owner sets RECONCILIATION_REQUIRED on residual Robot
        # inventory, failed ownership/ledger proof or an unconfirmed close.
        if (response.get("ok") is not True or response.get("client_action_id") != client_id
                or type(response.get("positions")) is not list or type(results) is not list
                or any(type(item) is not dict or item.get("status") != "completed"
                       or item.get("reconciliation_required") is not False for item in results)):
            raise ControlBlocked("close_all_result_unproven")
        after = fetch(status)
        if (after.get("ok") is not True or after.get("mode") != "ROBOT_RUNNING"
                or after.get("recovery_status") not in ("READY", "PAUSED")
                or health() != instance):
            raise ControlBlocked("close_all_postcondition_unproven")
        return "COMPONENT_POSTCONDITION=" + action
    if action == "robot-stop":
        route, data, status = "/api/robot/stop", {}, "/api/robot/state"
        def proven(body):
            return (body.get("ok") is True and body.get("mode") == "ROBOT_STOPPED"
                    and body.get("recovery_status") == "ROBOT_STOPPED")
    else:
        route, data, status = "/api/robot/autopilot", {"mode": "OFF"}, "/api/robot/autopilot"
        def proven(body):
            return (body.get("ok") is True and body.get("mode") == "OFF"
                    and body.get("trading_account_id") == {"value": "paper"})
        if fetch(status).get("trading_account_id") != {"value": "paper"}:
            raise ControlBlocked("autopilot_account_unproven")
    if health() != instance:
        raise ControlBlocked("owner_changed_before_dispatch")
    # Exactly one POST. If transport loses its reply, fail closed; never replay,
    # fall back to monolith STOP or infer completion from an HTTP status alone.
    result = fetch(route, data)
    if result.get("ok") is not True:
        raise ControlBlocked("action_refused")
    if not proven(fetch(status)) or health() != instance:
        raise ControlBlocked("postcondition_unproven")
    return "COMPONENT_POSTCONDITION=" + action


def run(action, *, sha, root, env, request_id="", diagnostic_start=None,
        expected_instance=None):
    try:
        if action == "autopilot-paper-auto" and any(
            env.get(key, "").strip().lower() not in ("", "0", "false", "no", "off")
            for key in ("BYBITSCANNER_MIRROR_STANDALONE_ROBOT", "BYBITSCANNER_MIRROR_RETEST_ROBOT")
        ):
            raise ControlBlocked("mirror_configuration_not_off")
        result = execute(action, sha=sha,
                         database_identity=expected_database_identity(root, env),
                         token=env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN", ""),
                         request_id=request_id, expected_instance=expected_instance)
    except Exception as exc:
        # Never echo HTTP payloads, local identifiers or protected configuration.
        print("COMPONENT_CONTROL_UNPROVEN=" + type(exc).__name__ + "; no retry", flush=True)
        return 2
    print(result, flush=True)
    if diagnostic_start is not None and action in ("start-robot", "autopilot-paper-auto"):
        try:
            diagnostic_start()
        except Exception:
            pass  # Diagnostics cannot change the confirmed trading result.
    return 0


def main():
    parser = argparse.ArgumentParser(description="Local Windows PAPER component control")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("request_id", nargs="?", default="")
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    root = Path(__file__).resolve().parents[1]
    from tools.windows_lifecycle import LifecycleBusy, lifecycle_lock
    try:
        with lifecycle_lock(root):
            sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                          text=True, timeout=5).strip()
            from tools.windows_palantir_control import report_after_start
            return run(args.action, sha=sha, root=root, env=os.environ, request_id=args.request_id,
                       diagnostic_start=report_after_start)
    except (OSError, subprocess.SubprocessError, LifecycleBusy):
        print("COMPONENT_CONTROL_UNPROVEN=local_release_identity_or_lifecycle_lock; no mutation")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
