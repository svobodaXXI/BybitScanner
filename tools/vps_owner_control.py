"""One remote owner command for VPS console, Windows CLI and VPS Manager.

The actual release/PAPER work belongs only to tools.paper_maintenance.  This
module submits that existing one-action command to a transient systemd service
so the action is not tied to the lifetime of the SSH/Termius connection.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import re
import subprocess
import sys
import uuid
import sys
from pathlib import Path

REPO = "/opt/BybitScanner"
PYTHON = REPO + "/venv/bin/python"
SHA = re.compile(r"[0-9a-f]{40}\Z")
REQUEST = re.compile(r"[0-9a-f]{32}\Z")
ORIGIN = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
ACTIONS = ("update", "start", "stop", "update-and-start", "provision-owner-pc", "telegram-recover", "update-take-closed", "github-status-enable", "github-diagnostic-enable", "owner-release-prepare", "update-after-readonly-stop-refusal", "stop-after-unsealed-refusal")
from tools.component_control import ACTIONS as COMPONENT_ACTIONS
ACTIONS += COMPONENT_ACTIONS
UNIT_PREFIX = "bybitscanner-owner-"


def unit_name(request: str) -> str:
    if REQUEST.fullmatch(request) is None:
        raise ValueError("invalid_request_id")
    return UNIT_PREFIX + request + ".service"


def _parse_systemd_fields(stdout: str) -> dict:
    """Reject ambiguous properties rather than accepting the last occurrence."""
    fields = {}
    for line in stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in fields:
            return {}
        fields[key] = value
    return fields


def _read_owner_fields(request: str, *, run=subprocess.run) -> dict:
    try:
        result = run(
            ["systemctl", "show", "--no-pager",
             "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus,Description,InvocationID",
             unit_name(request)],
            capture_output=True, text=True, timeout=12, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    fields = _parse_systemd_fields(result.stdout)
    return fields if fields.get("LoadState") == "loaded" else {}


def _owner_state(fields: dict) -> str:
    if not fields:
        return "UNPROVEN"
    if (fields.get("ActiveState") == "active"
            and fields.get("SubState") == "exited"
            and fields.get("Result") == "success"
            and fields.get("ExecMainStatus") == "0"):
        return "FINISHED_OK"
    elif fields.get("ActiveState") == "failed" or fields.get("Result") not in ("success", ""):
        return "FAILED"
    elif fields.get("ActiveState") == "activating":
        return "RUNNING"
    elif fields.get("ActiveState") == "active" and fields.get("SubState") == "running":
        return "RUNNING"
    else:
        # An inactive/dead or otherwise unexpected unit is not an executing
        # request. Never label an unknown lifecycle state RUNNING.
        return "UNPROVEN"


# Only an exact, public-safe canonical refusal is exported. Do not copy journal text.
_NATURAL_DRAIN_BLOCKER_LINE = (
    "BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: Robot PAUSED with OPEN trade: "
    "natural drain incomplete; backend retained for STOP/TAKE protection; no retry, no deployment"
)


def _diagnostic_drain_blocker(request: str, fields: dict, *, run) -> str | None:
    invocation = fields.get("InvocationID", "")
    if REQUEST.fullmatch(invocation) is None or invocation == "0" * 32:
        return None
    # Match the trusted journal metadata for this exact systemd invocation,
    # not a previous attempt for the same target or arbitrary free-form text.
    try:
        result = run(
            ["journalctl", "--no-pager", "--quiet", "--output=cat", "--lines=2",
             "--grep=^" + _NATURAL_DRAIN_BLOCKER_LINE + "$",
             "_SYSTEMD_UNIT=" + unit_name(request),
             "_SYSTEMD_INVOCATION_ID=" + invocation],
            capture_output=True, text=True, timeout=12, check=False,
        )
        if (result.returncode == 0
                and result.stdout.splitlines() == [_NATURAL_DRAIN_BLOCKER_LINE]):
            return "NATURAL_DRAIN_INCOMPLETE"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return None


def read_diagnostic_outcome(request: str, action: str, target: str, *, run=subprocess.run) -> dict:
    """Strict, public-safe read of one existing owner unit. Never submit or retry."""
    from contextlib import redirect_stdout
    from io import StringIO
    from tools.github_diagnostic_protocol import (
        OWNER_ACTIONS, OWNER_RESULTS, EDITOR_ACTIONS, START_ACTIONS,
    )

    unit_name(request)
    if action not in OWNER_ACTIONS or not isinstance(target, str) or SHA.fullmatch(target) is None:
        raise ValueError("invalid owner observation identity")
    unknown = dict(owner_request_id=request, owner_action=action, target_sha=target,
                   state="UNPROVEN", result="UNKNOWN", exit_code=None, postcheck="NOT_RUN")
    try:
        fields = _read_owner_fields(request, run=run)
        expected = "BybitScanner " + action + " " + target + " origin="
        description = fields.get("Description", "")
        # Legacy truncated SHA is insufficient for a public authenticated outcome.
        if not description.startswith(expected) or not ORIGIN.fullmatch(description[len(expected):]):
            return unknown
        if not {"ActiveState", "SubState", "Result", "ExecMainStatus"} <= set(fields):
            return unknown
        state = _owner_state(fields)
        if state == "UNPROVEN":
            return unknown
        result = fields["Result"] if fields["Result"] in OWNER_RESULTS else "UNKNOWN"
        code = fields["ExecMainStatus"]
        code = int(code) if re.fullmatch(r"[0-9]{1,3}", code) and int(code) <= 255 else None
        if state == "FINISHED_OK" and (result != "success" or code != 0):
            return unknown
        if state == "RUNNING":
            code = None
        postcheck = "NOT_RUN"
        if state == "FINISHED_OK":
            if action in EDITOR_ACTIONS:
                # Existing canonical verification remains the only source of the
                # EDITOR_ONLY verdict. Never publish its raw output or exception.
                postcheck = "BLOCKED"
                try:
                    with redirect_stdout(StringIO()) as proof:
                        rc = verify_update(target)
                    if rc == 0 and "POSTCHECK=VERIFIED_EDITOR_ONLY" in proof.getvalue().splitlines():
                        postcheck = "VERIFIED_EDITOR_ONLY"
                except Exception:
                    pass
            elif action in START_ACTIONS:
                postcheck = "BLOCKED"
                try:
                    with redirect_stdout(StringIO()) as proof:
                        rc = verify_start(target)
                    markers = [line for line in proof.getvalue().splitlines()
                               if line.startswith("POSTCHECK=")]
                    if rc == 0 and markers == ["POSTCHECK=VERIFIED_PAPER_READY"]:
                        postcheck = "VERIFIED_PAPER_READY"
                    elif (rc == 0 and markers == ["POSTCHECK=VERIFIED_PAPER_CORE_ONLY"]
                          and "PAPER_CORE_READINESS=READY" in proof.getvalue().splitlines()
                          and "TELEGRAM_READINESS=NOT_READY" in proof.getvalue().splitlines()):
                        postcheck = "VERIFIED_PAPER_CORE_ONLY"
                except Exception:
                    pass
            else:
                postcheck = "NOT_APPLICABLE"
        outcome = dict(unknown, state=state, result=result, exit_code=code, postcheck=postcheck)
        if (state == "FAILED" and result == "exit-code" and code == 2
                and action in ("update", "update-and-start")):
            blocker = _diagnostic_drain_blocker(request, fields, run=run)
            if blocker is not None:
                outcome["blocker_code"] = blocker
        return outcome
    except Exception:
        return unknown


def _print_diagnostic_pin_status(target: str) -> None:
    """Independent local observation; never alter the owner operation verdict."""
    try:
        from tools.github_diagnostic_runtime import read_pin_status
        value = read_pin_status(target)
        if value not in ("UNCONFIGURED", "DISABLED", "MISMATCH", "MATCHED", "UNPROVEN"):
            value = "UNPROVEN"
    except Exception:
        value = "UNPROVEN"
    print("DIAGNOSTIC_PIN_STATUS=" + value)


def status(request: str, *, run=subprocess.run, verify_sha: str = "",
           verify_start_sha: str = "") -> int:
    unit = unit_name(request)
    fields = _read_owner_fields(request, run=run)
    if not fields:
        print("STATUS=UNPROVEN REQUEST_ID=" + request)
        _print_unknown_request_intent(request)
        return 2
    state = _owner_state(fields)
    print("REQUEST_ID=" + request)
    print("UNIT=" + unit)
    print("STATUS=" + state)
    print("RESULT=" + fields.get("Result", "unknown"))
    print("EXIT_CODE=" + fields.get("ExecMainStatus", "unknown"))
    print("DESCRIPTION=" + fields.get("Description", "")[:180])
    if state == "FINISHED_OK" and verify_sha:
        if SHA.fullmatch(verify_sha) is None:
            print("POSTCHECK=BLOCKED_INVALID_SHA")
            return 2
        # A completed UUID may refer to STOP, START or another release.
        # Bind its immutable systemd description to this approved UPDATE.
        description = fields.get("Description", "")
        if not any(description.startswith(
            "BybitScanner " + verb + " " + pinned + " origin="
        ) for verb in ("update", "update-take-closed")
          for pinned in (verify_sha, verify_sha[:12])):
            print("POSTCHECK=BLOCKED_REQUEST_TARGET_MISMATCH")
            return 2
        rc = verify_update(verify_sha)
        _print_diagnostic_pin_status(verify_sha)
        return rc
    if state == "FINISHED_OK" and verify_start_sha:
        match = re.fullmatch(
            r"BybitScanner (start|update-and-start|update-after-readonly-stop-refusal) ([0-9a-f]{40}) origin=([A-Za-z0-9_.-]{1,64})",
            fields.get("Description", ""),
        )
        if not match or verify_start_sha not in ("installed", match.group(2)):
            print("POSTCHECK=BLOCKED_REQUEST_TARGET_MISMATCH")
            return 2
        rc = verify_start(match.group(2))
        _print_diagnostic_pin_status(match.group(2))
        return rc
    return 0 if state == "FINISHED_OK" else 3 if state == "RUNNING" else 2


def _verified_take_closed_stage(sha: str) -> Path:
    """Only an exact root-owned stable target worktree may run new recovery code.

    The installed old release intentionally cannot execute an unknown flag.
    This keeps the operation on the same one-shot owner UUID/monolith path;
    running an arbitrary local checkout or mutable Python module is forbidden.
    """
    from tools.paper_maintenance import _verified_staged_module_bootstrap

    stage = Path("/var/lib") / ("bybitscanner-stage-git-" + sha)
    if Path(__file__).resolve().parents[1] != stage:
        raise ValueError("take_closed_action_requires_verified_target_stage")
    if not _verified_staged_module_bootstrap(
        sha, stage, ((__name__, sys.modules[__name__]),),
    ):
        raise ValueError("take_closed_target_stage_or_module_unproven")
    return stage


def _owner_request_path(request: str, *, create: bool = False,
                        root: Path | None = None, trusted_uid: int = 0) -> Path:
    """Reuse the protected release journal; never trust a symlink or writable parent."""
    from tools.vps_gitless_release_activate import TRANSACTIONS, _sync_directory
    unit_name(request)
    directory = TRANSACTIONS if root is None else root
    parent = directory.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != trusted_uid
            or info.st_mode & 0o022):
        raise ValueError("owner_request_parent_untrusted")
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if not create:
            return directory / (".owner-request-" + request)
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != trusted_uid
            or info.st_mode & 0o077):
        raise ValueError("owner_request_journal_untrusted")
    if create:
        _sync_directory(parent)
    return directory / (".owner-request-" + request)


def _read_request_intent(path: Path) -> bytes | None:
    """Missing is distinct from corrupt/unsafe; no success is inferred from intent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != path.parent.stat().st_uid
            or info.st_mode & 0o077 or info.st_size > 4096):
        raise ValueError("owner_request_intent_untrusted")
    return path.read_bytes()


def _print_unknown_request_intent(request: str) -> None:
    """Recover identity only, never dispatch or infer the last completed phase.

    A durable reservation predates systemd-run. It cannot distinguish a crash
    before dispatch from a lost/failed/completed unit. Target-scoped STOP and
    install receipts have separate canonical proof gates; do not attribute them
    to a UUID here or authorize continuation.
    """
    try:
        raw = _read_request_intent(_owner_request_path(request))
        if raw is None:
            print("REQUEST_INTENT=ABSENT")
            return
        record = json.loads(raw)
        fields = {"schema", "request_id", "action", "target_sha", "origin",
                  "expected_installed_sha"}
        if not isinstance(record, dict) or set(record) not in (
                fields, fields | {"staged_coordinator"}):
            raise ValueError("invalid_intent_shape")
        if "staged_coordinator" in record and (
                record["staged_coordinator"] is not True
                or record["expected_installed_sha"] is None):
            raise ValueError("invalid_staged_coordinator_intent")
        action, target, origin, old = (
            record["action"], record["target_sha"], record["origin"],
            record["expected_installed_sha"],
        )
        if (type(record["schema"]) is not int or record["schema"] != 1
                or record["request_id"] != request
                or not isinstance(action, str) or action not in ACTIONS
                or not isinstance(target, str) or SHA.fullmatch(target) is None
                or not isinstance(origin, str) or ORIGIN.fullmatch(origin) is None
                or (action == "stop-after-unsealed-refusal" and (
                    old is None or record.get("staged_coordinator") is not True))
                or (old is not None and (
                    action not in ("update", "update-and-start", "stop-after-unsealed-refusal")
                    or not isinstance(old, str) or SHA.fullmatch(old) is None
                    or old == target))
                or raw != (json.dumps(record, sort_keys=True, separators=(",", ":"))
                           + "\n").encode("ascii")):
            raise ValueError("invalid_intent_identity")
    except (OSError, ValueError, TypeError, UnicodeError):
        print("REQUEST_INTENT=UNPROVEN")
        return
    print("REQUEST_INTENT=RECORDED")
    print("INTENT_ACTION=" + action)
    print("INTENT_TARGET_SHA=" + target)
    print("INTENT_EXPECTED_INSTALLED_SHA=" + (old or "NOT_PINNED"))
    print("RECOVERY_BOUNDARY=DISPATCH_UNPROVEN; no retry")


def _reserve_request_intent(request: str, payload: bytes) -> None:
    """One durable dispatch reservation, even across systemd loss/reboot.

    An interruption before dispatch may strand the intent deliberately. Never
    remove or overwrite it, and never regard it as proof of execution.
    """
    from tools.vps_gitless_release_activate import _sync_directory
    path = _owner_request_path(request, create=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def submit(action: str, sha: str, request: str, origin: str,
           *, run=subprocess.run, uid: int | None = None,
           expected_installed_sha: str | None = None,
           staged_coordinator: bool = False) -> int:
    if action not in ACTIONS:
        raise ValueError("invalid_action")
    if sha == "installed" and action in ("start", "stop", "github-status-enable", "github-diagnostic-enable", "owner-release-prepare", *COMPONENT_ACTIONS):
        from pathlib import Path
        from tools.vps_release_identity import verify_release
        sha = verify_release(Path(REPO))
    if not isinstance(sha, str) or SHA.fullmatch(sha) is None:
        raise ValueError("invalid_exact_sha")
    if action == "stop-after-unsealed-refusal" and (
            not staged_coordinator or expected_installed_sha is None):
        raise ValueError("standalone_stop_requires_pinned_stage_and_predecessor")
    if expected_installed_sha is not None and (
            action not in ("update", "update-and-start", "stop-after-unsealed-refusal")
            or not isinstance(expected_installed_sha, str)
            or SHA.fullmatch(expected_installed_sha) is None
            or expected_installed_sha == sha):
        raise ValueError("invalid_approved_predecessor")
    if type(staged_coordinator) is not bool or (staged_coordinator and (
            action not in ("update", "update-and-start", "stop-after-unsealed-refusal")
            or expected_installed_sha is None)):
        raise ValueError("staged_coordinator_requires_exact_update_predecessor")
    if ORIGIN.fullmatch(origin) is None:
        raise ValueError("invalid_origin")
    unit = unit_name(request)
    if (os.geteuid() if uid is None else uid) != 0:
        raise ValueError("root_required_for_owner_operation")

    # A stable request ID is an idempotency fence. Successful one-shot units
    # remain loaded (RemainAfterExit), so an SSH retry cannot replay STOP/deploy.
    # Bind an idempotency UUID to its *whole* original action, SHA and origin.
    # Never treat a completed update as the result of another action/target.
    # Legacy units with 12-digit descriptions remain queryable by status()
    # but cannot silently accept a new submission under the same UUID.
    description = "BybitScanner " + action + " " + sha + " origin=" + origin
    payload = (json.dumps({
        "schema": 1, "request_id": request, "action": action, "target_sha": sha,
        "origin": origin, "expected_installed_sha": expected_installed_sha,
        **({"staged_coordinator": True} if staged_coordinator else {}),
    }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    try:
        recorded = _read_request_intent(_owner_request_path(request))
    except (OSError, ValueError):
        print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
        return 2
    if recorded is not None and recorded != payload:
        print("SUBMISSION=BLOCKED_REQUEST_IDENTITY_MISMATCH REQUEST_ID=" + request)
        return 2
    try:
        probe = run(
            ["systemctl", "show", "--no-pager",
             "--property=LoadState,Description", unit],
            capture_output=True, text=True, timeout=12, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
        return 2
    if probe.returncode != 0:
        print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
        return 2
    fields = _parse_systemd_fields(probe.stdout)
    if fields.get("LoadState") == "loaded":
        if fields.get("Description") != description:
            print("SUBMISSION=BLOCKED_REQUEST_IDENTITY_MISMATCH REQUEST_ID=" + request)
            return 2
        # Legacy loaded units have no durable predecessor fingerprint.
        if recorded is None and expected_installed_sha is not None:
            print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
            return 2
        print("SUBMISSION=EXISTS REQUEST_ID=" + request)
        return status(request, run=run)
    if fields.get("LoadState") != "not-found":
        print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
        return 2

    if recorded is not None:
        print("SUBMISSION=UNPROVEN; durable intent exists, never retry the action REQUEST_ID=" + request)
        return 2

    # Staging is necessary only for a *new* update, never to read an
    # already-detached operation after its verified stage has been retired.
    stage = (_verified_take_closed_stage(sha)
             if staged_coordinator or action in (
                 "update-take-closed", "update-after-readonly-stop-refusal")
             else None)

    cmd = [
        "systemd-run", "--no-block", "--remain-after-exit",
        "--property=Type=oneshot",
        "--working-directory=" + (str(stage) if stage is not None else REPO),
        "--unit=" + unit,
        "--description=" + description,
        PYTHON, "-m", "tools.paper_maintenance", sha, "--action", action,
        *(["--component-request-id", request] if action == "robot-close-all" else []),
        *(["--expected-installed-sha", expected_installed_sha]
          if expected_installed_sha is not None else []),
    ]
    try:
        _reserve_request_intent(request, payload)
    except (OSError, ValueError):
        # Includes concurrent reservation, incomplete writes and fsync failure.
        # No dispatch unless this exact invocation sealed a fresh intent.
        print("SUBMISSION=UNPROVEN REQUEST_ID=" + request)
        return 2
    try:
        result = run(cmd, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        # The service may already have been enqueued before the client failed.
        # Never infer non-dispatch or try a second systemd-run.
        print("REQUEST_ID=" + request)
        print("UNIT=" + unit)
        print("SUBMISSION=UNPROVEN; use status, never retry the action")
        return 2
    print("REQUEST_ID=" + request)
    print("UNIT=" + unit)
    if result.returncode != 0:
        # Do not rerun an operation after an uncertain systemd-run response.
        print("SUBMISSION=UNPROVEN; use status, never retry the action")
        return 2
    print("SUBMISSION=ACCEPTED; action continues on VPS independently of SSH")
    return 0



def verify_update(target: str) -> int:
    """Read-only proof for the exact installed EDITOR_ONLY update.

    Not an admission grant or a trading-readiness verdict. Unknown data
    fails closed; no service, DB, or order mutation is performed here.
    """
    if SHA.fullmatch(target) is None:
        print("POSTCHECK=BLOCKED_INVALID_SHA")
        return 2
    try:
        from pathlib import Path
        from tools.vps_release_identity import verify_release
        from tools.runtime_intent import http_get

        installed = verify_release(Path(REPO))
        if installed != target:
            print("POSTCHECK=BLOCKED_SHA_MISMATCH")
            return 2

        def fetch(url: str) -> dict:
            response = http_get(url, 3)
            if response.status != 200:
                raise ValueError("http_status_unproven")
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("http_payload_invalid")
            return payload

        # Reuse the existing canonical read-only durable PAPER guards:
        # healthy HTTP alone cannot prove FLAT positions or retired owners.
        from tools.paper_maintenance import _durable_editor_freeze, _paper_start_quiescent
        # Match the canonical maintenance action's systemd EnvironmentFile.
        # An SSH owner shell does not inherit the Backend's PAPER DB path.
        env_file = Path("/etc/bybitscanner/paper.env")
        expected_identity = _durable_editor_freeze(Path(REPO), env_file)
        if not _paper_start_quiescent(Path(REPO), env_file):
            print("POSTCHECK=BLOCKED_DURABLE_OWNERS")
            return 2

        backend = fetch("http://127.0.0.1:8765/api/health")
        scanner = fetch("http://127.0.0.1:8765/api/scanner/status")
        autopilot = fetch("http://127.0.0.1:8765/api/robot/autopilot")
        protection = fetch("http://127.0.0.1:8765/api/robot/protection-health")
        telegram = fetch("http://127.0.0.1:8766/health")
        identity = backend.get("database_identity")
        proven = (
            backend.get("ok") is True
            and backend.get("component") == "paper_backend"
            and backend.get("build_sha") == target
            and backend.get("mode") == "paper"
            and backend.get("paper_live_safe") is True
            and backend.get("robot_admission_ready") is False
            and isinstance(identity, str) and identity == expected_identity
            and telegram.get("component") == "telegram_monitoring"
            and telegram.get("status") == "ready"
            and telegram.get("database_identity") == identity
            and scanner.get("ok") is True
            and scanner.get("mode") == "SCANNER_STOPPED"
            and scanner.get("worker_quiescent") is True
            and autopilot.get("ok") is True
            and autopilot.get("mode") == "OFF"
            and protection.get("ok") is True
            and protection.get("healthy") is True
            and protection.get("covered_symbols") == []
            and protection.get("armed_symbols") == []
            and protection.get("coverage_roles") == {}
            and protection.get("unhealthy_symbols") == {}
        )
        print("INSTALLED_SHA=" + installed)
        print("BACKEND_TELEGRAM_DB_MATCH=" + str(
            isinstance(identity, str) and identity == expected_identity
            and telegram.get("database_identity") == identity))
        print("SCANNER_STOPPED=" + str(scanner.get("mode") == "SCANNER_STOPPED"))
        print("AUTOPILOT_OFF=" + str(autopilot.get("mode") == "OFF"))
        print("PROTECTION_QUIESCENT=" + str(
            protection.get("healthy") is True
            and protection.get("coverage_roles") == {}
            and protection.get("covered_symbols") == []
            and protection.get("armed_symbols") == []))
        print("POSTCHECK=" + ("VERIFIED_EDITOR_ONLY" if proven else "BLOCKED_UNPROVEN"))
        return 0 if proven else 2
    except Exception as exc:
        print("POSTCHECK=BLOCKED_UNPROVEN:" + type(exc).__name__)
        return 2


def verify_start(target: str) -> int:
    """Current read-only readiness, separate from historical START completion.

    Use the same canonical full-PAPER gates as maintenance. A prior successful
    unit is not proof that the release and trading contour are still ready.
    Never invoke the start path, reconciliation or service mutations.
    """
    if SHA.fullmatch(target) is None:
        print("POSTCHECK=BLOCKED_INVALID_SHA")
        return 2
    try:
        from tools.vps_release_identity import verify_release
        from tools.paper_maintenance import _paper_full_readiness

        root = Path(REPO)
        if verify_release(root) != target:
            print("POSTCHECK=BLOCKED_SHA_MISMATCH")
            return 2
        components = {}
        proof = _paper_full_readiness(
            root=root, env_file=Path("/etc/bybitscanner/paper.env"),
            target=target, require_gitless_telegram=True,
            component_report=components,
        )
        print("INSTALLED_SHA=" + target)
        # Separate observations; the legacy full acceptance gate is unchanged.
        print("PAPER_CORE_READINESS=" + (
            "READY" if components.get("paper_core") == "READY" else "UNPROVEN"))
        print("TELEGRAM_READINESS=" + (
            components["telegram"] if components.get("telegram") in ("READY", "NOT_READY")
            else "UNPROVEN"))
        if proof.startswith("READY:"):
            print("POSTCHECK=VERIFIED_PAPER_READY")
            return 0
        if components == {"paper_core": "READY", "telegram": "NOT_READY"}:
            from tools.paper_maintenance import _sealed_degraded_core
            if _sealed_degraded_core(
                    root=root, env_file=Path("/etc/bybitscanner/paper.env"),
                    target=target, report=components):
                print("POSTCHECK=VERIFIED_PAPER_CORE_ONLY")
                return 0
        # Do not expose exception text or raw journal data.
        print("POSTCHECK=BLOCKED_PAPER_READINESS")
        return 2
    except Exception as exc:
        print("POSTCHECK=BLOCKED_UNPROVEN:" + type(exc).__name__)
        return 2


def list_requests(*, run=subprocess.run) -> int:
    result = run(
        ["systemctl", "list-units", "--all", "--plain", "--no-legend",
         "--no-pager", UNIT_PREFIX + "*.service"],
        capture_output=True, text=True, timeout=12, check=False,
    )
    if result.returncode:
        print("REQUEST_LIST=UNPROVEN")
        return 2
    for line in result.stdout.splitlines()[:30]:
        if line.strip().startswith(UNIT_PREFIX):
            print(line[:240])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Owner monolith request/status via systemd")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("submit")
    s.add_argument("action", choices=ACTIONS)
    s.add_argument("sha")
    s.add_argument("--request-id", default=None)
    s.add_argument("--origin", default="vps-console")
    s.add_argument("--staged-coordinator-from", metavar="SHA",
                   help="execute an authorized operation from the verified exact target stage, "
                        "with the installed predecessor pinned under the lifecycle lock")
    q = sub.add_parser("status")
    q.add_argument("request_id")
    proof = q.add_mutually_exclusive_group()
    proof.add_argument("--verify-update", dest="verify_sha", default="")
    proof.add_argument("--verify-start", dest="verify_start_sha", default="")
    sub.add_parser("list")
    v = sub.add_parser("verify-update")
    v.add_argument("sha")
    args = parser.parse_args(argv)
    try:
        if args.command == "submit":
            return submit(args.action, args.sha, args.request_id or uuid.uuid4().hex,
                          args.origin, expected_installed_sha=args.staged_coordinator_from,
                          staged_coordinator=args.staged_coordinator_from is not None)
        if args.command == "status":
            return status(args.request_id, verify_sha=args.verify_sha,
                          verify_start_sha=args.verify_start_sha)
        if args.command == "verify-update":
            return verify_update(args.sha)
        return list_requests()
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print("OWNER_CONTROL_BLOCKED=" + type(exc).__name__ + ":" + str(exc)[:120],
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
