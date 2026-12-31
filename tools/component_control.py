"""One explicit component action against the identified running PAPER owner.

No bootstrap, order submission, SQLite access, process stop or mutation retry.
VPS callers must use the existing detached owner operation and lifecycle lock.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from tools.runtime_intent import expected_database_identity

ACTIONS = ("robot-stop", "autopilot-off")
BASE = "http://127.0.0.1:8765"
SHA = re.compile(r"[0-9a-f]{40}\Z")
IDENTITY = re.compile(r"[0-9a-f]{64}\Z")
MAX_REPLY = 1024 * 1024


class ControlBlocked(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ControlBlocked("unexpected_redirect")


def request(path, payload=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    req = Request(BASE + path, method="GET" if payload is None else "POST",
                  data=None if payload is None else json.dumps(payload).encode("utf-8"),
                  headers={"Accept": "application/json", "Content-Type": "application/json"})
    with opener.open(req, timeout=40 if payload is not None else 5) as response:
        raw = response.read(MAX_REPLY + 1)
        if response.status != 200 or len(raw) > MAX_REPLY:
            raise ControlBlocked("unexpected_response")
    result = json.loads(raw)
    if type(result) is not dict or result.get("ok") is not True:
        raise ControlBlocked("backend_refused")
    return result


def execute(action, *, sha, database_identity, fetch=request):
    """Return a receipt only for a proven state on the same backend instance."""
    if (action not in ACTIONS or not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(database_identity, str) or not IDENTITY.fullmatch(database_identity)):
        raise ControlBlocked("invalid_target")
    def health():
        body = fetch("/api/health")
        if (body.get("ok") is not True or body.get("component") != "paper_backend"
                or body.get("mode") != "paper" or body.get("paper_live_safe") is not True
                or body.get("build_sha") != sha or body.get("database_identity") != database_identity
                or type(body.get("process_instance_id")) is not str
                or not body["process_instance_id"]):
            raise ControlBlocked("paper_owner_identity_unproven")
        return body["process_instance_id"]

    instance = health()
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


def run(action, *, sha, root, env):
    try:
        result = execute(action, sha=sha,
                         database_identity=expected_database_identity(root, env))
    except Exception as exc:
        # Never echo HTTP payloads, local identifiers or protected configuration.
        print("COMPONENT_CONTROL_UNPROVEN=" + type(exc).__name__ + "; no retry", flush=True)
        return 2
    print(result, flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Local Windows PAPER component control")
    parser.add_argument("action", choices=ACTIONS)
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    root = Path(__file__).resolve().parents[1]
    try:
        sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                      text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        print("COMPONENT_CONTROL_UNPROVEN=local_release_identity; no mutation")
        return 2
    return run(args.action, sha=sha, root=root, env=os.environ)


if __name__ == "__main__":
    raise SystemExit(main())
