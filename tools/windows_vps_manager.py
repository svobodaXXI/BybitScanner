"""BybitScanner VPS Manager — standalone Windows, read-only MVP.

Reuses the repository's diagnostic entry points; never manages trading orders.
Requires Windows OpenSSH, separately configured SSH key and verified known_hosts.
Run: py -3 tools/windows_vps_manager.py
"""
from __future__ import annotations

import argparse
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

PROJECT = "/opt/BybitScanner"
VENV = f"{PROJECT}/venv/bin/python"
# The repo belongs to the service account; a per-command safe.directory lets
# the read-only manager user run git without any persistent config change.
GIT = f"git -c safe.directory={PROJECT} -C {PROJECT}"
# Installed immutable releases have no .git. This is not evidence of a clean
# worktree or authorization to deploy; report that status as UNKNOWN.
GIT_PROBE = (
    f"if test -e {PROJECT}/.git; then "
    "printf 'GIT_WORKTREE=PRESENT\\n'; "
    f"{GIT} status --porcelain=v1; "
    f"{GIT} branch --show-current; "
    f"{GIT} rev-parse HEAD; "
    "else printf 'GIT_WORKTREE=ABSENT\\nGIT_STATUS=UNKNOWN (release without .git)\\n'; "
    "fi"
)
HEALTH = "curl -fsS --connect-timeout 3 --max-time 6 http://127.0.0.1:8765/api/health"
HOST_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
USER_PATTERN = re.compile(r"^[a-z_][a-z0-9_-]*[$]?$")
# Without an explicit -i, OpenSSH only tries the default id_* names, so a
# purpose-built key such as ~/.ssh/bybitscanner_laptop is never offered.
# Known operator Windows profiles only; never silently reuse a laptop key on PC.
# This is a routing hint, not cryptographic device attestation.
KNOWN_ROUTES = {
    "pc": ("83.217.213.181", "root", "bybitscanner_vdsina_gateway_20261030"),
    "laptop": ("83.217.213.181", "root", "bybitscanner_laptop"),
}
# Owner-confirmed with Happ "Основной 1" ON; never use the laptop identity.
PC_HAPP_ROUTE = ("212.193.14.116", "root", "bybitscanner_vdsina_gateway_20261030")

# Fixed, audited commands: no free-form shell and no trading mutations.
ACTIONS = {
    "Состояние": (
        # Abort on an unavailable service query; the last successful status
        # must not hide an earlier systemctl failure as a successful check.
        "set -e; "
        "systemctl show bybitscanner-paper-backend.service "
        "-p ActiveState -p SubState -p MainPID; "
        "systemctl show bybitscanner-telegram.service -p ActiveState -p SubState; "
        "systemctl show bybitscanner-paper-start.service -p ActiveState -p SubState"
    ),
    # tools.vps_check is a pre-start gate (ports must be free, secret env file
    # readable), so on a running VPS it can only fail; read live health instead.
    "Диагностика PAPER": (
        "set -e; "
        "systemctl show bybitscanner-paper-backend.service "
        "-p ActiveState -p SubState -p MainPID -p NRestarts -p ActiveEnterTimestamp; "
        f"{HEALTH} | python3 -m json.tool"
    ),
    "Git / локальные изменения": (
        "set -e; "
        "printf '=== INSTALLED SOURCE ===\\n'; "
        f"{GIT_PROBE}; "
        "printf '=== BACKEND BUILD ===\\n'; "
        f"{HEALTH}"
    ),
    "Предпроверка обновления": (
        "set -e; "
        "printf '=== INSTALLED SOURCE ===\\n'; "
        f"{GIT_PROBE}; "
        "printf 'DEPLOY_PREFLIGHT=NOT_PROVEN (informational only)\\n'; "
        "printf '=== BACKEND ===\\n'; "
        "systemctl show bybitscanner-paper-backend.service "
        "-p ActiveState -p SubState -p MainPID; "
        "printf '=== PAPER HEALTH ===\\n'; "
        f"{HEALTH}"
    ),
    # Without journal read access journalctl prints "-- No entries --" and exits 0,
    # which looks like a healthy empty log; fail loudly instead.
    "Последние журналы": (
        "id -nG | grep -qwE 'systemd-journal|adm' || "
        "{ echo 'NO ACCESS: this SSH user cannot read the systemd journal "
        "(needs group systemd-journal or adm)'; exit 13; }; "
        "journalctl -u bybitscanner-paper-backend.service "
        "--no-pager -n 35 --output=short-iso"
    ),
}
# All probes are read-only. Successful command completion is evidence collection,
# not proof of PAPER admission, Telegram delivery or a full Scanner pass.
PREFLIGHT = (
    "set -e; cd /opt/BybitScanner; "
    "printf '=== VERIFIED_INSTALLED_RELEASE ===\\n'; "
    f"{VENV} -m tools.vps_release_identity verify; "
    "printf '=== SYSTEMD_UNITS ===\\n'; "
    "systemctl show --no-pager -p LoadState -p ActiveState -p SubState -p MainPID "
    "bybitscanner-paper-backend.service bybitscanner-telegram.service "
    "bybitscanner-paper-start.service bybitscanner-manual-main-read.service; "
    "printf '=== BACKEND_HEALTH ===\\n'; "
    f"{HEALTH}; "
    "printf '\\n=== SCANNER_STATUS ===\\n'; "
    "curl -fsS --connect-timeout 3 --max-time 6 http://127.0.0.1:8765/api/scanner/status; "
    "printf '\\n=== AUTOPILOT_STATUS ===\\n'; "
    "curl -fsS --connect-timeout 3 --max-time 6 http://127.0.0.1:8765/api/robot/autopilot; "
    "printf '\\n=== TELEGRAM_HEALTH ===\\n'; "
    "curl -fsS --connect-timeout 3 --max-time 6 http://127.0.0.1:8766/health; "
    "printf '\\nPREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED\\n'"
)
VPS_OBSERVE = (
    f"cd {PROJECT} && {VENV} -c "
    + shlex.quote("import json,importlib.util; from tools.github_status_reporter import observe; "
                  "from importlib import import_module; "
                  "f=import_module('tools.command_center_observation').observe_contour "
                  "if importlib.util.find_spec('tools.command_center_observation') else observe; "
                  "print(json.dumps(f()))")
)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EXACT_SHA = re.compile(r"[0-9a-f]{40}\Z")
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")


LOCAL_WORKSPACE = Path(r"C:\BybitScanner")
PAPER_ROOT_BINDING = "paper-runtime-root.txt"
LOCAL_ORIGINS = {
    "https://github.com/svobodaXXI/BybitScanner.git",
    "https://github.com/svobodaXXI/BybitScanner",
    "git@github.com:svobodaXXI/BybitScanner.git",
    "ssh://git@github.com/svobodaXXI/BybitScanner.git",
}


def local_paper_root(env=None) -> Path:
    """Read the explicit owner binding written by the shortcut cutover.

    No workspace/executable-directory fallback: a GUI build and a trading
    checkout are independent installations (including versioned GUI installs).
    """
    env = os.environ if env is None else env
    appdata = env.get("LOCALAPPDATA")
    if not appdata or not Path(appdata).is_absolute():
        raise ValueError("PC_PAPER_OWNER_UNBOUND")
    binding = Path(appdata) / "BybitScanner" / "VPSManager" / PAPER_ROOT_BINDING
    try:
        if binding.is_symlink() or not binding.is_file():
            raise ValueError("PC_PAPER_OWNER_UNBOUND")
        with binding.open("rb") as stream:
            raw = stream.read(4097)
        if not raw or len(raw) > 4096:
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        value = raw.decode("utf-8")
        # A local path passed to cmd.exe must not contain shell expansions
        # or control characters; no relative, UNC or device paths.
        if (any(ord(c) < 32 or c in '"%&|<>^()!' for c in value)
                or value.startswith(("\\", "//"))):
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        root = Path(value)
        if (not root.is_absolute() or root.resolve(strict=True) != root
                or not root.is_dir() or not (root / ".git").exists()
                or not all((root / name).is_file() and not (root / name).is_symlink()
                           for name in ("start_robot_runtime.bat", "stop_robot_runtime.bat"))):
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        return root
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise ValueError("PC_PAPER_OWNER_UNPROVEN") from exc


def local_recent_incidents(root: Path) -> str:
    """Historical PC evidence only; never infer effective runtime config or health."""
    import json
    from robot_failure_diagnostics import load_recent_robot_incidents

    # Windows temporary and user profile roots can use short-name aliases.
    # Normalize only the already bound root; descendants must remain unlinked.
    root = root.resolve(strict=True)
    # These are the existing recorder's default layouts: source defaults and
    # a PAPER_DB file at the bound worktree root. Other machine-local overrides
    # are not inferred from the GUI's different process environment.
    sources = (
        ("OWNER_DEFAULT", root / "runtime" / "terminal" / "owner_incidents", True),
        ("ROBOT_DEFAULT", root / "runtime" / "robot_incidents", False),
        ("OWNER_DB_AT_ROOT", root / "owner_incidents", True),
        ("ROBOT_DB_AT_ROOT", root / "robot_incidents", False),
    )
    owner_categories = {
        "OWNER_SLOW", "INGRESS_WATERMARK", "INGRESS_OVERFLOW",
        "RUNTIME_SOURCE_UNKNOWN", "RUNTIME_SOURCE_RESOLVED", "WS_DISCONNECT",
    }
    robot_categories = {"ROBOT_CANDIDATE_FAILURE"}
    numeric_fields = ("processing_ms", "queue_depth", "ingress_queue_latency_ms",
                      "ingress_pending", "capacity", "pending", "contexts", "generation")
    observed, records = {}, []
    for label, directory, owner in sources:
        try:
            if not directory.exists():
                observed[label] = "NOT_FOUND"
                continue
            if (not directory.is_dir() or directory.is_symlink()
                    or directory.resolve(strict=True) != directory.absolute()):
                observed[label] = "UNPROVEN"
                continue
            rows = load_recent_robot_incidents(incident_dir=directory, limit=35,
                                              max_record_bytes=16384)
            for row in rows:
                stamp = row.get("timestamp_ms")
                if type(stamp) is not int or not 0 <= stamp <= 253402300799999:
                    continue
                category = row.get("stage" if owner else "incident_type")
                allowed = owner_categories if owner else robot_categories
                if not isinstance(category, str) or category not in allowed:
                    category = "OTHER_OWNER_INCIDENT" if owner else "OTHER_ROBOT_INCIDENT"
                item = {"source": label, "timestamp_ms": stamp, "event": category}
                # Never echo free-form fields, IDs, symbols, stack traces or
                # exception texts into the GUI/copyable result.
                facts = row.get("facts")
                if owner and isinstance(facts, dict):
                    for key in numeric_fields:
                        v = facts.get(key)
                        if isinstance(v, str) and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,3})?", v):
                            v = float(v)
                        if type(v) in (int, float) and 0 <= v <= 1_000_000_000:
                            item[key] = v
                records.append(item)
            observed[label] = "RECORDS_OBSERVED" if any(
                item["source"] == label for item in records) else "NO_VALID_RECORDS"
        except (OSError, RuntimeError, ValueError):
            observed[label] = "UNPROVEN"
    records.sort(key=lambda item: item["timestamp_ms"], reverse=True)
    return json.dumps({
        "contour": "PC", "scope": "HISTORICAL_DEFAULT_INCIDENT_ARCHIVES_ONLY",
        "effective_runtime_config": "UNPROVEN",
        "sources": observed, "recent_incidents": records[:35],
        "assessment": "UNKNOWN",
    }, ensure_ascii=False, indent=2)


def local_git_observation(root: Path, *, preflight=False, sha="", run=None) -> str:
    """Read the canonical PC worktree; never fetch, stage, merge or start runtime."""
    run = subprocess.run if run is None else run
    if preflight and sha and EXACT_SHA.fullmatch(sha) is None:
        raise ValueError("INVALID_EXACT_SHA")
    # Do not let inherited Git environment redirect observation to another worktree
    # or consult an external fsmonitor. Disable optional index writes.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    prefix = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
              "-C", str(root)]

    def git(*args, allowed=(0,)):
        result = run(prefix + list(args), env=env, stdin=subprocess.DEVNULL,
                     capture_output=True, text=True, errors="replace",
                     timeout=15, creationflags=NO_WINDOW, check=False)
        if result.returncode not in allowed:
            raise ValueError("GIT_OBSERVATION_UNPROVEN")
        return result.returncode, result.stdout.strip()

    _, top = git("rev-parse", "--show-toplevel")
    if Path(top).resolve() != root.resolve():
        raise ValueError("UNEXPECTED_WORKTREE")
    _, head = git("rev-parse", "--verify", "HEAD")
    if EXACT_SHA.fullmatch(head) is None:
        raise ValueError("UNPROVEN_HEAD")
    branch_rc, branch = git("symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
    _, changes = git("status", "--porcelain=v1", "--untracked-files=normal")
    rows = changes.splitlines()
    report = ["CONTOUR=PC", "WORKTREE_ROOT=" + str(root), "GIT_WORKTREE=PRESENT", "HEAD=" + head,
              "BRANCH=" + (branch if branch_rc == 0 else "DETACHED"),
              "GIT_STATUS=" + ("DIRTY" if rows else "CLEAN_OBSERVED"),
              "CHANGED_ROWS=" + str(len(rows)), *rows[:100]]
    if len(rows) > 100:
        report.append("MORE_CHANGED_ROWS=" + str(len(rows) - 100))
    if preflight:
        origin_rc, origin = git("config", "--get", "remote.origin.url", allowed=(0, 1))
        known = origin_rc == 0 and origin in LOCAL_ORIGINS
        report.append("ORIGIN=" + ("EXPECTED" if known else "UNPROVEN"))
        report.append("TARGET_SHA=" + (sha or "NOT_SPECIFIED"))
        if sha and known:
            rc, kind = git("cat-file", "-t", sha, allowed=(0, 128))
            if rc == 0 and kind == "commit":
                rc, _ = git("merge-base", "--is-ancestor", head, sha, allowed=(0, 1))
                report.append("TARGET_ANCESTRY=" + ("FAST_FORWARD_OR_EQUAL" if rc == 0 else "NOT_FAST_FORWARD"))
            else:
                report.append("TARGET_ANCESTRY=UNKNOWN (commit not available locally)")
        # This is not a release authorization, live runtime stop proof or installer.
        report.append("DEPLOY_PREFLIGHT=NOT_PROVEN (read-only local Git evidence)")
    _, after = git("rev-parse", "--verify", "HEAD")
    if after != head:
        raise ValueError("HEAD_CHANGED_DURING_OBSERVATION")
    return "\n".join(report)


def manager_version() -> str:
    """Show the version of this EXE, not the potentially different VPS release."""
    if not getattr(sys, "frozen", False):
        return "DEV"
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if not bundle_dir:
        return "UNKNOWN"
    try:
        root = Path(bundle_dir)
        sha = (root / "desktop-build-sha.txt").read_text(
            encoding="ascii").strip()
        run_number = (root / "desktop-build-number.txt").read_text(
            encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "UNKNOWN"
    if (EXACT_SHA.fullmatch(sha) is None
            or re.fullmatch(r"[1-9][0-9]{0,11}", run_number) is None):
        return "UNKNOWN"
    # GITHUB_RUN_NUMBER is monotonically increasing for this release workflow.
    return "v" + run_number + " (" + sha[:12] + ")"


def manager_title() -> str:
    return "BybitScanner VPS Manager — " + manager_version() + " — PAPER"


def request_id_store() -> Path:
    """Local, non-secret recovery pointer; never stores SSH credentials."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / ".config"
    return base / "BybitScanner" / "VPSManager" / "last_request_id"


def recover_last_request_context(
    path: Path | None = None,
) -> tuple[str, str, str]:
    """Recover one UUID plus its exact action/SHA; legacy UUID-only is valid."""
    target = path if path is not None else request_id_store()
    try:
        rows = target.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return "", "", ""
    if not rows or REQUEST_ID.fullmatch(rows[0]) is None:
        return "", "", ""
    if len(rows) == 1:
        return rows[0], "", ""  # old manager wrote only the UUID
    if (len(rows) not in (3, 4) or rows[1] not in CONTROL_ACTIONS.values()
            or (len(rows) == 4 and rows[3] not in ("PENDING", "DONE"))
            or (EXACT_SHA.fullmatch(rows[2]) is None
                and not (rows[2] == "installed" and rows[1] in INSTALLED_ACTIONS))):
        return rows[0], "", ""  # malformed context cannot authorize a postcheck
    return rows[0], rows[1], rows[2]


def recover_pending_request(path: Path | None = None) -> tuple[str, str, str]:
    """Only a persisted, unfinished, exact owner action is auto-observed."""
    target = path if path is not None else request_id_store()
    try:
        rows = target.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return "", "", ""
    if len(rows) != 4 or rows[3] != "PENDING":
        return "", "", ""
    request, action, sha = recover_last_request_context(target)
    return (request, action, sha) if action else ("", "", "")


def mark_request_terminal(request: str, path: Path | None = None) -> None:
    """Only mark the same durable UUID terminal; never submit anything."""
    target = path if path is not None else request_id_store()
    if REQUEST_ID.fullmatch(request) is None:
        return
    req, action, sha = recover_pending_request(target)
    if req != request or not action:
        return
    staged = target.with_suffix(".tmp")
    staged.write_text("\n".join((req, action, sha, "DONE")) + "\n", encoding="ascii")
    staged.replace(target)


def recover_last_request_id(path: Path | None = None) -> str:
    return recover_last_request_context(path)[0]


def remember_request_id(
    request: str, path: Path | None = None, *,
    action: str = "", sha: str = "",
) -> None:
    """Atomically persist the UUID/action/SHA before any owner submission."""
    if REQUEST_ID.fullmatch(request) is None:
        raise ValueError("invalid_request_id")
    if action and (action not in CONTROL_ACTIONS.values()
                   or (EXACT_SHA.fullmatch(sha) is None
                       and not (sha == "installed" and action in INSTALLED_ACTIONS))):
        raise ValueError("invalid_owner_context")
    target = path if path is not None else request_id_store()
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_suffix(".tmp")
    payload = request + ("\n" + action + "\n" + sha + "\nPENDING" if action else "") + "\n"
    staged.write_text(payload, encoding="ascii")
    staged.replace(target)


CONTROL_ACTIONS = {
    "Обновить EDITOR_ONLY": "update",
    "Запустить PAPER-ядро": "start",
    "Остановить PAPER-ядро": "stop",
    "Обновить и запустить PAPER": "update-and-start",
    "Сопрячь один ПК (EDITOR_ONLY)": "provision-owner-pc",
    "Остановить Робота": "robot-stop",
    "Выключить Автопилот": "autopilot-off",
    "Включить PAPER_AUTO": "autopilot-paper-auto",
    "Закрыть все позиции Робота": "robot-close-all",
    "Запустить Робота": "start-robot",
    "Запустить Сканер": "start-scanner",
    "Пауза Сканера": "scanner-pause",
    "Продолжить Сканер": "scanner-resume",
    "Остановить Сканер": "scanner-stop",
}
COMPONENT_ACTIONS = ("robot-stop", "autopilot-off", "autopilot-paper-auto", "robot-close-all",
                     "start-robot", "start-scanner", "scanner-pause", "scanner-resume", "scanner-stop")
INSTALLED_ACTIONS = ("start", "stop", *COMPONENT_ACTIONS)
CONTROL_MODULE = "cd /opt/BybitScanner && /opt/BybitScanner/venv/bin/python -m tools.vps_owner_control"


def component_confirmation(mode: str, target: str) -> str:
    if mode in ("start-robot", "start-scanner"):
        component = "Робота" if mode == "start-robot" else "Сканер"
        note = " Требуется уже работающий PAPER-ядро." if target == "VPS" else ""
        return f"{target}: запустить {component} отдельно?{note}"
    if mode == "autopilot-paper-auto":
        return f"{target}: включить PAPER_AUTO? Робот сможет открывать новые PAPER-сделки после штатных проверок."
    if mode == "robot-close-all":
        return (f"{target}: закрыть все текущие позиции Робота в PAPER? "
                "Ручные позиции не затрагиваются. Автопилот не выключается; "
                "при включённом Автопилоте возможны новые входы. При неизвестном результате не повторяйте запрос.")
    return ""



def gui_owner_status(
    stdout: str, returncode: int, request: str, *,
    verify_sha: str = "", verify_start_sha: str = "",
) -> str:
    """Bind successful owner status to UUID, exact release and PAPER proof."""
    lines = stdout.strip().splitlines()
    states = [line for line in lines if line.startswith("STATUS=")]
    if "REQUEST_ID=" + request not in lines or len(states) != 1:
        return "unproven"
    if verify_start_sha and states[0] == "STATUS=FINISHED_OK":
        descriptions = [line for line in lines if line.startswith("DESCRIPTION=")]
        match = (re.fullmatch(
            r"DESCRIPTION=BybitScanner (start|update-and-start) ([0-9a-f]{40}) origin=[A-Za-z0-9_.-]{1,64}",
            descriptions[0],
        ) if len(descriptions) == 1 else None)
        if (returncode == 0 and match
                and verify_start_sha in ("installed", match.group(2))
                and [line for line in lines if line.startswith("INSTALLED_SHA=")]
                    == ["INSTALLED_SHA=" + match.group(2)]):
            postchecks = [line for line in lines if line.startswith("POSTCHECK=")]
            if postchecks == ["POSTCHECK=VERIFIED_PAPER_READY"]:
                return "success"
            if (postchecks == ["POSTCHECK=VERIFIED_PAPER_CORE_ONLY"]
                    and [line for line in lines if line.startswith("PAPER_CORE_READINESS=")]
                        == ["PAPER_CORE_READINESS=READY"]
                    and [line for line in lines if line.startswith("TELEGRAM_READINESS=")]
                        == ["TELEGRAM_READINESS=NOT_READY"]):
                return "degraded"
        return "unproven"
    if verify_sha and states[0] == "STATUS=FINISHED_OK":
        if (returncode == 0 and EXACT_SHA.fullmatch(verify_sha)
                and "INSTALLED_SHA=" + verify_sha in lines
                and "POSTCHECK=VERIFIED_EDITOR_ONLY" in lines):
            return "success"
        return "unproven"
    return {
        (0, "STATUS=FINISHED_OK"): "success",
        (3, "STATUS=RUNNING"): "submitted",
        (2, "STATUS=FAILED"): "failed",
    }.get((returncode, states[0]), "unproven")


def update_status_target(command: list[str]) -> str:
    """Only a generated exact-SHA status command may request proof."""
    if not command:
        return ""
    match = re.fullmatch(
        re.escape(CONTROL_MODULE) + r" status [0-9a-f]{32} --verify-update ([0-9a-f]{40})",
        command[-1],
    )
    return match.group(1) if match else ""



def start_status_target(command: list[str]) -> str:
    """Only the generated status request can require exact START proof."""
    if not command:
        return ""
    match = re.fullmatch(
        re.escape(CONTROL_MODULE) + r" status [0-9a-f]{32} --verify-start (installed|[0-9a-f]{40})",
        command[-1],
    )
    return match.group(1) if match else ""


# Only the original request ID is polled. This is read-only monitoring, never
# a submission retry; bounded SSH failures preserve the original owner operation.
OWNER_POLL_LIMIT = 180  # up to 15 minutes of ordinary five-second polling
OWNER_POLL_SECONDS = 5
OWNER_POLL_UNKNOWN_LIMIT = 3
OWNER_POLL_TRANSPORT_LIMIT = 12  # bounded read-only reconnects; never resend submit


def transient_ssh_failure(result: subprocess.CompletedProcess) -> bool:
    """Retry only a transport failure, not authentication or server refusal."""
    return (result.returncode == 255 and
            preflight_failure_class(result.stderr or "", result.returncode) in {
                "SSH_CONNECT_TIMEOUT", "SSH_BANNER_FAILURE",
                "SSH_CONNECTION_RESET", "SSH_NETWORK_UNREACHABLE",
                "SSH_CONNECTION_REFUSED",
            })


def watch_owner_request(
    status_command: list[str], request: str, *, initially_submitted: bool,
    run=None, sleep=None, attempts: int = OWNER_POLL_LIMIT, progress=None,
) -> tuple[str, str]:
    if run is None:
        # Recovery belongs to the read-only status query, never to submit.
        def run(command: list[str], **kwargs):
            return run_readonly_ssh_with_laptop_agent_recovery(command, **kwargs)[0]
    sleep = sleep or time.sleep
    state = "submitted" if initially_submitted else "unproven"
    verify_sha = update_status_target(status_command)
    verify_start_sha = start_status_target(status_command)
    latest = ""
    unknown = 0
    transport_unknown = 0
    for attempt in range(attempts):
        if attempt:
            sleep(OWNER_POLL_SECONDS)
        if progress is not None:
            progress("checking")
        try:
            reply = run(
                status_command, capture_output=True, text=True, errors="replace",
                timeout=20, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                check=False,
            )
        except subprocess.TimeoutExpired:
            transient = True
        except OSError:
            return state, latest + "\nSTATUS_UNPROVEN; SSH client unavailable; operation not resubmitted"
        else:
            observed = gui_owner_status(
                reply.stdout, reply.returncode, request, verify_sha=verify_sha,
                verify_start_sha=verify_start_sha)
            if observed in ("success", "degraded", "failed"):
                return observed, reply.stdout.strip()
            if ((verify_sha or verify_start_sha) and "STATUS=FINISHED_OK" in reply.stdout.splitlines()
                    and "REQUEST_ID=" + request in reply.stdout.splitlines()):
                return "unproven", reply.stdout.strip() + "\nPOSTCHECK_UNPROVEN_NO_RESUBMIT"
            transient = transient_ssh_failure(reply)
            if observed == "submitted":
                state = "submitted"
                latest = reply.stdout.strip()
                unknown = 0
                if progress is not None:
                    progress("running")
            elif not transient:
                if reply.returncode == 255:
                    # Auth/host-key/identity failure cannot be fixed by reconnect.
                    return state, latest + "\nSTATUS_UNPROVEN; SSH rejected; operation not resubmitted"
                # Preserve the latest explicit unknown receipt for this UUID,
                # including the server's durable-intent evidence. A stale
                # RUNNING observation must not hide a lost transient unit.
                # This is diagnostic only: accepted submission, terminal
                # classification and the existing polling bounds stay unchanged.
                lines = reply.stdout.strip().splitlines()
                statuses = [line for line in lines if line.startswith("STATUS=")]
                identities = [line for line in lines if line.startswith("REQUEST_ID=")]
                if reply.returncode == 2 and (
                    (statuses == ["STATUS=UNPROVEN REQUEST_ID=" + request]
                     and not identities)
                    or (statuses == ["STATUS=UNPROVEN"]
                        and identities == ["REQUEST_ID=" + request])
                ):
                    latest = reply.stdout.strip()
                unknown += 1
                if progress is not None:
                    progress("unknown")
        if transient:
            if progress is not None:
                progress("reconnect")
            transport_unknown += 1
            if transport_unknown >= OWNER_POLL_TRANSPORT_LIMIT:
                return state, latest + "\nSTATUS_UNPROVEN; SSH reconnect limit; operation not resubmitted"
            continue
        transport_unknown = 0
        if unknown >= OWNER_POLL_UNKNOWN_LIMIT:
            return state, latest + "\nSTATUS_UNPROVEN; operation not resubmitted"
    return state, latest + "\nSTATUS_POLL_LIMIT; use the same request ID"


def ssh_command(host: str, user: str, action: str, key: str = "") -> list[str]:
    host = host.strip()
    user = user.strip()
    key = key.strip()
    if not HOST_PATTERN.fullmatch(host) or host.startswith("-"):
        raise ValueError("Недопустимое имя или адрес VPS")
    if not USER_PATTERN.fullmatch(user) and not (host == "bybitscanner-vps" and not user):
        raise ValueError("Недопустимое имя пользователя")
    if action not in ACTIONS:
        raise ValueError("Неизвестная операция")
    identity: list[str] = []
    if key:
        path = Path(key).expanduser()
        if not path.is_file():
            raise ValueError(f"Файл ключа SSH не найден: {path}")
        # IdentitiesOnly keeps the agent from racing ahead with other keys.
        identity = ["-o", "IdentitiesOnly=yes", "-i", str(path)]
    # Explicit known-device routes must not be diverted by an unrelated config.
    direct = preferred_key(host, user) == key and bool(key)
    return [
        "ssh", *(["-F", "none"] if direct else []),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=8", "-o", "NumberOfPasswordPrompts=0",
        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
        *identity, (f"{user}@{host}" if user else host), ACTIONS[action],
    ]


def known_windows_device(profile: str | None = None) -> str:
    """Identify only the two owner-confirmed Windows user profiles; else UNKNOWN."""
    value = profile if profile is not None else os.environ.get("USERPROFILE", "")
    normalized = value.strip().strip('"').replace("/", "\\").rstrip("\\").casefold()
    return {
        "c:\\users\\svobo": "pc",
        "c:\\users\\svoboda21": "laptop",
    }.get(normalized, "")


def preferred_key(host: str, user: str) -> str:
    """Only offer a pinned identity for a known device's exact VPS target."""
    device = known_windows_device()
    routes = [KNOWN_ROUTES[device]] if device in KNOWN_ROUTES else []
    if device == "pc":
        routes.append(PC_HAPP_ROUTE)
    for route in routes:
        if (host, user) == route[:2]:
            return str(Path.home() / ".ssh" / route[2])
    return ""


def happ_tun_active() -> bool:
    """Read-only Windows check; failure retains the previously pinned route."""
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$a=Get-NetAdapter -Name 'happ-default-tun' -ErrorAction SilentlyContinue; "
             "if ($a -and $a.Status -eq 'Up') { 'HAPP_TUN_UP' }"],
            capture_output=True, text=True, errors="replace", timeout=4,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == "HAPP_TUN_UP"
    except (OSError, subprocess.TimeoutExpired):
        return False


def preferred_route() -> tuple[str, str]:
    """Prefer the configured, owner-verified PC alias; preserve explicit routes.

    PC: the existing bybitscanner-vps SSH alias takes precedence when configured,
    regardless of Happ TUN state. Without that alias, retain the legacy device
    route selection. No automatic route fallback after SSH failure.
    Laptop: independently confirmed route with its own laptop key.
    Unknown profiles retain their explicit, preconfigured target.
    Never rewrite SSH configuration.
    """
    device = known_windows_device()
    # Do not let the PC alias override the independently pinned laptop route.
    if device != "laptop":
        config = Path.home() / ".ssh" / "config"
        try:
            if any("bybitscanner-vps" in line.split()[1:]
                   for line in config.read_text(encoding="utf-8").splitlines()
                   if line.strip().lower().startswith("host ")):
                return "bybitscanner-vps", ""
        except (OSError, UnicodeError):
            pass
    if device == "pc" and happ_tun_active():
        return PC_HAPP_ROUTE[:2]
    if device in KNOWN_ROUTES:
        return KNOWN_ROUTES[device][:2]
    remote = os.environ.get("BYBITSCANNER_VPS_SSH_TARGET", "")
    if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9-]*@[A-Za-z0-9._-]+", remote):
        user, host = remote.split("@", 1)
        return host, user
    return "", "bybitscanner"


def device_origin() -> str:
    profile = known_windows_device() or "unknown"
    computer = re.sub(r"[^A-Za-z0-9_.-]", "-",
                      os.environ.get("COMPUTERNAME") or "unknown")
    return ("win-" + profile + "-" + computer)[:64]


def control_ssh_command(host: str, user: str, key: str, operation: str,
                        *, sha: str = "", request_id: str = "",
                        origin: str = "", verify_start_sha: str = "") -> list[str]:
    argv = ssh_command(host, user, "Состояние", key)
    if operation in CONTROL_ACTIONS.values():
        if sha == "installed" and operation in INSTALLED_ACTIONS:
            pass
        elif EXACT_SHA.fullmatch(sha) is None:
            raise ValueError("Нужен точный SHA релиза (40 символов)")
        if REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("Недопустимый ID операции")
        src = origin or device_origin()
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", src) is None:
            raise ValueError("Недопустимое имя устройства")
        args = ["submit", operation, sha, "--request-id", request_id, "--origin", src]
    elif operation == "status":
        if REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("Недопустимый ID операции")
        args = ["status", request_id]
        if sha:
            if EXACT_SHA.fullmatch(sha) is None:
                raise ValueError("Недопустимый SHA проверки обновления")
            args.extend(["--verify-update", sha])
        if verify_start_sha:
            if sha or (verify_start_sha != "installed" and EXACT_SHA.fullmatch(verify_start_sha) is None):
                raise ValueError("Недопустимый SHA проверки запуска")
            args.extend(["--verify-start", verify_start_sha])
    elif operation == "list":
        args = ["list"]
    elif operation == "preflight":
        argv[-1] = PREFLIGHT
        return argv
    else:
        raise ValueError("Неизвестная операция")
    argv[-1] = CONTROL_MODULE + " " + " ".join(shlex.quote(part) for part in args)
    return argv


def preflight_failure_class(stderr: str, exit_code: int) -> str:
    """Return a bounded, non-secret reason; never echo arbitrary SSH stderr."""
    reason = stderr.casefold()
    if exit_code == 255:
        for pattern, kind in (
            ("host key verification failed", "SSH_HOST_KEY_REJECTED"),
            ("remote host identification has changed", "SSH_HOST_KEY_REJECTED"),
            ("permission denied", "SSH_AUTH_REJECTED"),
            ("identity file", "SSH_IDENTITY_UNAVAILABLE"),
            ("could not resolve hostname", "SSH_DNS_FAILURE"),
            ("no route to host", "SSH_NETWORK_UNREACHABLE"),
            ("connection refused", "SSH_CONNECTION_REFUSED"),
            ("connection timed out", "SSH_CONNECT_TIMEOUT"),
            ("operation timed out", "SSH_CONNECT_TIMEOUT"),
            ("banner exchange", "SSH_BANNER_FAILURE"),
            ("kex_exchange_identification", "SSH_BANNER_FAILURE"),
            ("connection reset", "SSH_CONNECTION_RESET"),
        ):
            if pattern in reason:
                return kind
        return "SSH_TRANSPORT_UNCLASSIFIED"
    if "no such file or directory" in reason:
        return "REMOTE_REQUIRED_FILE_MISSING"
    if "command not found" in reason:
        return "REMOTE_COMMAND_NOT_FOUND"
    if "curl: (7)" in reason or "curl: (28)" in reason:
        return "REMOTE_API_UNREACHABLE"
    if "curl: (22)" in reason:
        return "REMOTE_API_HTTP_FAILURE"
    return "REMOTE_COMMAND_FAILED"



# Owner-confirmed Windows laptop fingerprint, public metadata only.
LAPTOP_AGENT_FINGERPRINT = "SHA256:NcIbbPki11WrAx0RjjtAuUnY/bsgsnou2Syp6fNRRc0"


def _pinned_laptop_ssh(command: list[str]) -> bool:
    """Exclude PC, custom routes, unknown identities and any noncanonical SSH."""
    if (known_windows_device() != "laptop" or len(command) < 4
            or command[0] != "ssh" or command[1:3] != ["-F", "none"]
            or command[-2] != "root@83.217.213.181"):
        return False
    if not all(flag in command for flag in
               ("IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes")):
        return False
    try:
        return command[command.index("-i") + 1] == str(
            Path.home() / ".ssh" / "bybitscanner_laptop")
    except (ValueError, IndexError):
        return False


def _local_agent_call(argv: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, timeout=12, creationflags=NO_WINDOW,
            check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def run_readonly_ssh_with_laptop_agent_recovery(
    command: list[str], **kwargs,
) -> tuple[subprocess.CompletedProcess, str]:
    """At most one same-request SSH retry after observed laptop publickey denial.

    Intended only for read-only callers. No key loading, passwords, config
    updates, SSH retries on banner timeout or retry of a mutating submit.
    """
    # Even an accidental call with a write-command must be rejected BEFORE
    # the first SSH launch, not merely excluded from its second attempt.
    if command and "tools.vps_owner_control submit " in command[-1]:
        raise ValueError("readonly_recovery_cannot_submit")
    first = subprocess.run(command, **kwargs)
    if (not _pinned_laptop_ssh(command) or first.returncode != 255
            or "permission denied (publickey" not in (first.stderr or "").casefold()):
        return first, ""

    windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
    ps = [str(windows / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"),
          "-NoProfile", "-NonInteractive", "-Command"]
    service = _local_agent_call(
        ps + ["$s=Get-Service -Name ssh-agent -ErrorAction Stop; "
              "$s.Status.ToString() + '/' + $s.StartType.ToString()"])
    if service is None or service.returncode != 0:
        return first, "SSH_AGENT_RECOVERY=BLOCKED_SERVICE_STATUS_UNKNOWN"
    if service.stdout.strip().casefold() != "stopped/manual":
        return first, "SSH_AGENT_RECOVERY=BLOCKED_SERVICE_NOT_STOPPED_MANUAL"

    started = _local_agent_call(
        ps + ["Start-Service -Name ssh-agent -ErrorAction Stop"])
    if started is None or started.returncode != 0:
        return first, "SSH_AGENT_RECOVERY=BLOCKED_SERVICE_START_FAILED"

    ssh_add = str(windows / "System32" / "OpenSSH" / "ssh-add.exe")
    identities = _local_agent_call([ssh_add, "-l"])
    if (identities is None or identities.returncode != 0
            or LAPTOP_AGENT_FINGERPRINT not in (identities.stdout or "").split()):
        return first, "SSH_AGENT_RECOVERY=BLOCKED_PINNED_KEY_NOT_IN_AGENT"

    # Same *read-only* request, once; no alternate IP, key, auth or SSH settings.
    second = subprocess.run(command, **kwargs)
    return second, ("SSH_AGENT_RECOVERY=RETRY_ONCE_OK" if second.returncode == 0
                    else "SSH_AGENT_RECOVERY=RETRY_ONCE_UNPROVEN")


def precheck_laptop_owner_submit(
    command: list[str],
) -> tuple[bool, str]:
    """Prove laptop transport using the canonical read-only owner list first.

    This is NOT a submit retry. On unproven transport there is no submit.
    A successful check says only that the remote owner-list request completed.
    """
    if not _pinned_laptop_ssh(command):
        return True, ""
    if "tools.vps_owner_control submit " not in command[-1]:
        raise ValueError("expected_canonical_owner_submit")

    probe = command.copy()
    probe[-1] = CONTROL_MODULE + " list"  # read-only, same host/key/SSH options
    try:
        receipt, agent = run_readonly_ssh_with_laptop_agent_recovery(
            probe, capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, timeout=35, creationflags=NO_WINDOW,
            check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False, "SSH_SUBMIT_PREFLIGHT=CLIENT_TIMEOUT_OR_SPAWN_FAILURE"

    if receipt.returncode != 0:
        reason = preflight_failure_class(receipt.stderr or "", receipt.returncode)
        return False, ("SSH_SUBMIT_PREFLIGHT=UNPROVEN\n"
                       "SSH_SUBMIT_PREFLIGHT_FAILURE_CLASS=" + reason
                       + ("\n" + agent if agent else ""))
    return True, ("SSH_SUBMIT_PREFLIGHT=REMOTE_LIST_OBSERVED"
                  + ("\n" + agent if agent else ""))


def _cli_owner_progress(*, clock=time.monotonic, emit=None):
    """Report observation, never infer remote progress from the local timer."""
    started = clock()
    last_running = None
    if emit is None:
        def emit(line):
            print(line, flush=True)

    def report(event):
        nonlocal last_running
        now = clock()
        if event == "running":
            last_running = now
        elapsed = max(0, int(now - started))
        age = ("нет" if last_running is None else
               str(max(0, int(now - last_running))) + " с назад")
        messages = {
            "submit": "Подготовка и отправка одной заявки; результат ещё неизвестен",
            "checking": "Проверяем состояние исходной заявки на VPS",
            "running": "VPS подтвердил: операция выполняется",
            "unknown": "Состояние VPS не подтверждено; продолжаем наблюдение",
            "reconnect": "Связь потеряна; повторяем только проверку статуса",
        }
        emit(f"[MONOLITH {elapsed // 60:02d}:{elapsed % 60:02d}] "
             f"{messages[event]}. Последний RUNNING от VPS: {age}")

    return report


def run_cli(options: argparse.Namespace) -> int:
    host, user = (options.host, options.user) if options.host else preferred_route()
    if not host:
        print("VPS_ROUTE_UNCONFIGURED: existing SSH alias or BYBITSCANNER_VPS_SSH_TARGET required")
        return 2
    key = options.key if options.key is not None else preferred_key(host, user)
    req = options.request_id or (uuid.uuid4().hex if options.operation in
                                  CONTROL_ACTIONS.values() else
                                  recover_last_request_id() if options.operation == "status" else "")
    sha = options.sha or ("installed" if options.operation in INSTALLED_ACTIONS else "")
    verify_start_sha = ""
    if options.operation == "status":
        saved_id, saved_action, saved_sha = recover_last_request_context()
        sha = saved_sha if req == saved_id and saved_action == "update" else ""
        if req == saved_id and saved_action in ("start", "update-and-start"):
            verify_start_sha = saved_sha
    try:
        argv = control_ssh_command(host, user, key, options.operation,
                                   sha=sha, request_id=req,
                                   verify_start_sha=verify_start_sha)
    except ValueError as exc:
        print("BLOCKED: " + str(exc))
        return 2
    if options.operation in CONTROL_ACTIONS.values():
        try:
            remember_request_id(req, action=options.operation, sha=sha)
        except (OSError, ValueError):
            print("BLOCKED: request ID cannot be preserved; no operation sent")
            return 2
        print("REQUEST_ID=" + req, flush=True)
        progress = _cli_owner_progress()
        progress("submit")
    if options.operation in CONTROL_ACTIONS.values():
        confirmed, proof = precheck_laptop_owner_submit(argv)
        if proof:
            print(proof, flush=True)
        if not confirmed:
            print("SUBMISSION=NOT_SENT; request_id=" + req)
            return 2
    try:
        if options.operation in ("status", "list", "preflight"):
            completed, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                argv, capture_output=True, text=True, timeout=35,
                stdin=subprocess.DEVNULL, check=False)
        else:
            completed = subprocess.run(argv, capture_output=True, text=True,
                                       timeout=35, stdin=subprocess.DEVNULL, check=False)
            recovery = ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        if (options.operation in CONTROL_ACTIONS.values()
                and isinstance(exc, subprocess.TimeoutExpired)):
            # The single submit might have reached the VPS. Never resubmit:
            # query its pre-persisted UUID via the existing read-only watcher.
            completed = subprocess.CompletedProcess(
                argv, 255, stdout="", stderr="SSH_SUBMIT_TIMEOUT")
            recovery = ""
        else:
            if options.operation == "preflight":
                failure = ("SSH_CLIENT_TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired)
                           else "SSH_CLIENT_SPAWN_FAILURE")
                print("PREFLIGHT_FAILURE_CLASS=" + failure)
                print("PREFLIGHT_BLOCKED_UNPROVEN")
            else:
                print("SSH_UNPROVEN; request_id=" + req + "; no submit retry")
            return 2
    output = completed.stdout.strip()
    print(output)
    if recovery:
        print(recovery)
    if options.operation == "preflight":
        print("PREFLIGHT_SSH_EXIT_CODE=" + str(completed.returncode))
        if completed.returncode == 0 and "PREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED" in output:
            print("PREFLIGHT_OBSERVED_NOT_ACCEPTED")
            return 0
        if completed.returncode != 0:
            print("PREFLIGHT_FAILURE_CLASS=" +
                  preflight_failure_class(completed.stderr or "", completed.returncode))
        else:
            print("PREFLIGHT_FAILURE_CLASS=REMOTE_RECEIPT_MISSING")
        print("PREFLIGHT_BLOCKED_UNPROVEN")
        return 2
    if options.operation == "status":
        lines = set(output.splitlines())
        # systemctl-backed status uses nonzero exit codes for known states.
        # Require the exact request ID and matching state/code; SSH failure
        # or an unrelated/partial reply must remain UNPROVEN.
        if "REQUEST_ID=" + req in lines:
            verdict = gui_owner_status(output, completed.returncode, req,
                                       verify_sha=sha, verify_start_sha=verify_start_sha)
            if verdict in ("success", "degraded"):
                print(("OPERATION_FINISHED_CORE_ONLY" if verdict == "degraded"
                       else "OPERATION_FINISHED_OK") + "; request_id=" + req)
                mark_request_terminal(req)
                return 0
            if completed.returncode == 3 and "STATUS=RUNNING" in lines:
                print("OPERATION_RUNNING; request_id=" + req)
                return 3
            if completed.returncode == 2 and "STATUS=FAILED" in lines:
                print("OPERATION_FAILED; request_id=" + req)
                return 2
        print("REMOTE_STATUS_UNPROVEN; request_id=" + req)
        return 2
    if options.operation in CONTROL_ACTIONS.values():
        submitted = (
            completed.returncode == 0
            and "REQUEST_ID=" + req in output.splitlines()
            and any(line.startswith("SUBMISSION=ACCEPTED")
                    for line in output.splitlines())
        )
        # Only an established transport-loss outcome may transition to
        # read-only UUID recovery. Auth/host-key refusal does not retry.
        transport_lost = (completed.stderr == "SSH_SUBMIT_TIMEOUT"
                          or transient_ssh_failure(completed))
        if not submitted and not transport_lost:
            print("SUBMISSION_UNPROVEN; request_id=" + req + "; no submit retry")
            return 2
        proof_cmd = control_ssh_command(
            host, user, key, "status", request_id=req,
            sha=sha if options.operation == "update" else "",
            verify_start_sha=sha if options.operation in ("start", "update-and-start") else "")
        state, proof = watch_owner_request(
            proof_cmd, req, initially_submitted=submitted, progress=progress)
        print(proof)
        print("OWNER_RESULT=" + state.upper() + "; request_id=" + req)
        if state in ("success", "degraded", "failed"):
            mark_request_terminal(req)
        return 0 if state in ("success", "degraded") else 2
    if completed.returncode != 0:
        print("REMOTE_STATUS_UNPROVEN; request_id=" + req)
        return 2
    return 0


def journal_event(owner, event, label, request="", target=None):
    journal = getattr(owner, "session_journal", None)
    if journal is not None:
        journal.add(event, target or owner.target.get(), label, request)


def confirm_owner(owner, label, title, text, *, target=None):
    accepted = messagebox.askyesno(title, text)
    journal_event(owner, "CONFIRMED" if accepted else "CANCELLED", label, target=target)
    return accepted


def switch_probe(target, root, route):
    """Fixed read-only probe on the pinned bound PC or SSH route."""
    import json
    from tools.command_center_switch import Evidence, SwitchBlocked
    if target == "PC":
        if local_paper_root() != root:
            raise SwitchBlocked("PC_BINDING_CHANGED")
        launcher = root / "command_center_runtime.bat"
        if not launcher.is_file() or launcher.is_symlink():
            raise SwitchBlocked("PC_PROBE_NOT_INSTALLED")
        reply = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), "switch-observe"], cwd=str(root),
            capture_output=True, text=True, errors="replace", timeout=45,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, check=False)
    elif target == "VPS":
        command = ssh_command(route[0], route[1], "Состояние", route[2])
        command[-1] = f"cd {PROJECT} && {VENV} -m tools.command_center_switch_probe"
        reply, _ = run_readonly_ssh_with_laptop_agent_recovery(
            command, capture_output=True, text=True, errors="replace", timeout=45,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, check=False)
    else:
        raise SwitchBlocked("INVALID_CONTOUR")
    if reply.returncode != 0:
        raise SwitchBlocked("OBSERVATION_UNPROVEN")
    return Evidence.parse(json.loads(reply.stdout))


def switch_action(target, action, evidence, root, route, origin, request_notice):
    """Call only the established owner launchers / detached UUID protocol."""
    from tools.command_center_switch import SwitchBlocked
    if action not in ("stop", "start"):
        raise SwitchBlocked("INVALID_SWITCH_ACTION")
    if target == "PC":
        if local_paper_root() != root:
            raise SwitchBlocked("PC_BINDING_CHANGED")
        launcher = root / ("stop_robot_runtime.bat" if action == "stop" else "start_robot_runtime.bat")
        if not launcher.is_file() or launcher.is_symlink():
            raise SwitchBlocked("PC_LAUNCHER_UNPROVEN")
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), *([] if action == "stop" else ["ALL"])],
            cwd=str(root), capture_output=True, text=True, errors="replace",
            timeout=600, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, check=False)
        return result.returncode == 0
    if target != "VPS" or recover_pending_request()[0]:
        raise SwitchBlocked("VPS_OWNER_REQUEST_PENDING_OR_INVALID")
    request = uuid.uuid4().hex
    command = control_ssh_command(*route, action, sha=evidence.build,
                                  request_id=request, origin=origin)
    # The canonical function's positional order is host, user, key, operation.
    confirmed, _ = precheck_laptop_owner_submit(command)
    if not confirmed:
        raise SwitchBlocked("VPS_SUBMISSION_NOT_SENT")
    remember_request_id(request, action=action, sha=evidence.build)
    request_notice(request, action)
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                timeout=35, stdin=subprocess.DEVNULL,
                                creationflags=NO_WINDOW, check=False)
    except (OSError, subprocess.TimeoutExpired):
        result = subprocess.CompletedProcess(command, 255, stdout="", stderr="")
    submitted = (result.returncode == 0
                 and "REQUEST_ID=" + request in result.stdout.splitlines()
                 and any(line.startswith("SUBMISSION=ACCEPTED") for line in result.stdout.splitlines()))
    status_command = [*command[:-1], CONTROL_MODULE + " status " + request
                      + (" --verify-start " + evidence.build if action == "start" else "")]
    state, details = watch_owner_request(status_command, request, initially_submitted=submitted)
    if state in ("success", "degraded", "failed"):
        mark_request_terminal(request)
    return (state == "success" and "REQUEST_ID=" + request in details.splitlines()
            and f"DESCRIPTION=BybitScanner {action} {evidence.build} origin={origin}"
                in details.splitlines())


class OverviewTracker:
    """One bounded read per target; observations never carry command authority."""
    def __init__(self):
        self.sequence = 0
        self.pending = {}
        self.visible = {}
        self.generation = {"PC": 0, "VPS": 0}

    def begin(self, target, route, now):
        if target in self.pending:
            return None
        self.sequence += 1
        self.pending[target] = (self.sequence, route, now, self.generation[target])
        return self.sequence

    def finish(self, target, ticket, route, now):
        record = self.pending.get(target)
        if record is None or record[0] != ticket:
            return False
        self.pending.pop(target)
        _, expected_route, started, generation = record
        if (route != expected_route or generation != self.generation[target]
                or now - started > 60):
            return False
        self.visible[target] = (route, started)
        return True

    def invalidate(self, target):
        self.generation[target] += 1
        self.visible.pop(target, None)

    def expire(self, routes, now):
        expired = [target for target, (route, started) in self.visible.items()
                   if routes[target] != route or now - started > 60]
        for target in expired:
            self.visible.pop(target, None)
        return expired


class VPSManager(tk.Tk):
    def __init__(self, host: str = "", user: str = "bybitscanner", key: str | None = None) -> None:
        super().__init__()
        self.title(manager_title())
        self.geometry("880x660")
        self.minsize(780, 380)
        automatic = preferred_route() if not host else (host, user)
        self.host = tk.StringVar(value=automatic[0])
        self.user = tk.StringVar(value=automatic[1])
        if key is None:
            key = preferred_key(*automatic)
        self.sha = tk.StringVar(value="")
        self.last_request_id = recover_last_request_id()
        self.request_id = tk.StringVar(value=self.last_request_id)
        self.origin = device_origin()
        self.key = tk.StringVar(value=key)
        self.status = tk.StringVar(value="Не подключено · PAPER only")
        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.busy = False
        self._copy_seq = 0
        from tools.command_center_session import SessionJournal
        self.session_journal = SessionJournal()
        self.switch_cache = None
        self.switch_pending = False
        self.switch_generation = 0
        top = ttk.Frame(self, padding=12)
        top.pack(fill="x")
        self.target = tk.StringVar(value="VPS")
        selector = ttk.Frame(top)
        selector.pack(fill="x")
        ttk.Label(selector, text="\u041a\u043e\u043d\u0442\u0443\u0440:").pack(side="left")
        self.target_buttons = []
        self.robot_frames = {}
        for value, label in (("PC", "\u041f\u041a"), ("VPS", "VPS")):
            if value == "VPS":
                self.switch_button = ttk.Button(selector, text="Переключить", command=self.run_switch)
                self.switch_button.pack(side="left", padx=8)
                self.switch_button.state(["disabled"])
            frame = tk.Frame(selector, highlightthickness=2)
            frame.configure(highlightbackground=frame.cget("background"))
            frame.pack(side="left", padx=8)
            self.robot_frames[value] = frame
            button = ttk.Radiobutton(
                frame, text=label, value=value,
                variable=self.target, command=self.target_changed
            )
            button.pack(side="left", padx=4, pady=2)
            self.target_buttons.append(button)
        ttk.Label(top, textvariable=self.status).pack(anchor="w")
        panels = ttk.Frame(top)
        panels.pack(fill="x", pady=(6, 0))
        self.overview = {}
        self.observed_at = {}
        self.contour_evidence = {}
        self.independence = tk.StringVar(value="Разделение ПК/VPS: не доказано")
        self.observation_tracker = OverviewTracker()
        self.command_target = None
        for column, target in enumerate(("PC", "VPS")):
            overview = ttk.LabelFrame(panels, text=target + " · наблюдение, не приёмка", padding=6)
            overview.grid(row=0, column=column, sticky="nsew", padx=3)
            panels.columnconfigure(column, weight=1)
            fields = self.overview[target] = {}
            stamp = self.observed_at[target] = tk.StringVar(value="Нет наблюдения")
            ttk.Label(overview, textvariable=stamp).grid(row=8, column=0, columnspan=2, sticky="w")
            for index, (key, label) in enumerate((
                ("backend", "Монолит"), ("robot", "Робот"),
                ("scanner", "Сканер"), ("autopilot", "Автопилот"),
                ("coverage", "Защита"), ("position_count", "Позиций"),
                ("telegram", "Telegram"), ("assessment", "Оценка"),
            )):
                value = tk.StringVar(value="UNKNOWN")
                fields[key] = value
                ttk.Label(overview, text=label).grid(row=index, column=0, sticky="w")
                ttk.Label(overview, textvariable=value).grid(row=index, column=1, sticky="w", padx=6)
        ttk.Label(top, textvariable=self.independence).pack(anchor="w", pady=(3, 0))
        tabs = ttk.Notebook(self)
        tabs.pack(fill="x", padx=12, pady=(0, 9))
        groups = {}
        for category in ("Монолит", "Робот", "Сканер", "GitHub", "Диагностика", "Настройки"):
            frame = ttk.Frame(tabs, padding=8)
            tabs.add(frame, text=category)
            groups[category] = frame
            for column in range(3):
                frame.columnconfigure(column, weight=1)

        settings = ttk.Frame(groups["Настройки"])
        settings.grid(row=0, column=0, columnspan=3, sticky="ew")
        ttk.Label(settings, text="VPS адрес:").grid(row=0, column=0, sticky="w")
        host_entry = ttk.Entry(settings, textvariable=self.host, width=30)
        host_entry.grid(row=0, column=1, padx=6)
        ttk.Label(settings, text="SSH пользователь:").grid(row=0, column=2)
        user_entry = ttk.Entry(settings, textvariable=self.user, width=18)
        user_entry.grid(row=0, column=3, padx=6)
        ttk.Label(settings, text="SSH ключ:").grid(row=1, column=0, sticky="w")
        key_entry = ttk.Entry(settings, textvariable=self.key, width=60)
        key_entry.grid(row=1, column=1, columnspan=3, padx=6, sticky="ew")
        for entry in (host_entry, user_entry, key_entry):
            entry.bind("<Control-KeyPress>", self.paste_text_hotkey)
        ttk.Label(settings, text="Устройство: " + self.origin).grid(
            row=2, column=0, columnspan=4, sticky="w")

        for category in ("Монолит", "GitHub"):
            update_form = ttk.Frame(groups[category])
            update_form.grid(row=0, column=0, columnspan=3, sticky="ew")
            ttk.Label(update_form, text="Целевой SHA (для обновления):").pack(side="left")
            entry = ttk.Entry(update_form, textvariable=self.sha, width=48)
            entry.pack(side="left", padx=6)
            entry.bind("<Control-KeyPress>", self.paste_sha_hotkey)
            ttk.Button(update_form, text="Вставить SHA",
                       command=lambda target=entry: self.session_click("Вставить SHA", lambda: self.paste_sha(target))).pack(side="left")
            self.sha_entry = entry

        id_controls = ttk.Frame(groups["Диагностика"])
        id_controls.grid(row=0, column=0, columnspan=3, sticky="ew")
        ttk.Label(id_controls, text="ID операции:").pack(side="left")
        self.request_id_entry = ttk.Entry(
            id_controls, textvariable=self.request_id, width=36, show="")
        self.request_id_entry.pack(side="left", padx=6)
        self.request_id_entry.bind("<Control-KeyPress>", self.paste_request_id_hotkey)
        ttk.Button(id_controls, text="Вставить ID",
                   command=lambda: self.session_click("Вставить ID", self.paste_request_id)).pack(side="left", padx=6)
        self.buttons = list(self.target_buttons)
        counts = dict.fromkeys(groups, 3)

        def add_button(category, label, command, *, disable_busy=True):
            index = counts[category]
            button = ttk.Button(groups[category], text=label,
                                command=lambda: self.session_click(label, command))
            button.grid(row=index // 3, column=index % 3,
                        padx=(0, 7), pady=3, sticky="ew")
            counts[category] += 1
            if disable_busy:
                self.buttons.append(button)

        action_groups = {
            "Состояние": "Монолит",
            "Диагностика PAPER": "Диагностика",
            "Git / локальные изменения": "GitHub",
            "Предпроверка обновления": "GitHub",
            "Последние журналы": "Диагностика",
        }
        for name in ACTIONS:
            add_button(action_groups[name], name,
                       lambda selected=name: self.run_action(selected))
        control_groups = {
            "update": "GitHub",
            "start": "Монолит",
            "stop": "Монолит",
            "update-and-start": "Монолит",
            "provision-owner-pc": "Настройки",
            "robot-stop": "Робот",
            "autopilot-off": "Робот",
            "autopilot-paper-auto": "Робот",
            "robot-close-all": "Робот",
            "start-robot": "Робот",
            "start-scanner": "Сканер",
            "scanner-pause": "Сканер",
            "scanner-resume": "Сканер",
            "scanner-stop": "Сканер",
        }
        for label, mode in CONTROL_ACTIONS.items():
            add_button(control_groups[mode], label,
                       lambda selected=mode: self.run_control(selected))
        for label, mode in (
            ("Предпроверка контура (только чтение)", "preflight"),
            ("Статус по ID операции", "status"),
            ("Все операции монолита", "list"),
        ):
            add_button("Диагностика", label,
                       lambda selected=mode: self.run_control(selected))
        add_button("Диагностика", "Скопировать журнал сеанса", self.copy_session,
                   disable_busy=False)
        add_button("Настройки", "Обновление приложения", self.update_desktop)
        ttk.Label(self, text="Журнал (только чтение)", padding=(12, 3)).pack(anchor="w")
        frame = ttk.Frame(self, padding=(12, 0, 12, 12))
        frame.pack(fill="both", expand=True)
        self.log = tk.Text(frame, wrap="word", state="disabled", font=("Consolas", 10))
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.after(100, self.drain)
        self.after(1000, self.refresh_overviews)
        self.after(1500, self.refresh_switch)
        pending_id, pending_action, _ = recover_pending_request()
        if pending_id and pending_action:
            # Same local UUID, read-only status. Never replay submit on relaunch.
            self.after(200, lambda: self.run_control("resume") if self.target.get() == "VPS" else None)
        else:
            self.after(200, lambda: self.run_control("preflight") if self.target.get() == "VPS" else None)

    def session_click(self, label, callback):
        journal_event(self, "CLICK", label)
        return callback()

    def copy_session(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(self.session_journal.render())
            self.update_idletasks()
            self.write("Журнал сеанса скопирован.")
        except tk.TclError:
            messagebox.showerror("Диагностика", "Не удалось скопировать журнал сеанса")

    def refresh_switch(self):
        self.poll_switch()
        self.after(30000, self.refresh_switch)

    def poll_switch(self):
        if self.busy or self.switch_pending:
            return
        try:
            root = local_paper_root()
            route = self.overview_route("VPS")
        except ValueError:
            self.switch_cache = None
            return
        self.switch_pending = True
        stamp = time.monotonic()
        generation = self.switch_generation
        def collect():
            try:
                pair = {target: switch_probe(target, root, route)
                        for target in ("PC", "VPS")}
            except Exception:
                pair = None
            self.events.put(("switch-observation", (generation, root, route, stamp, pair)))
        threading.Thread(target=collect, daemon=True).start()

    def switch_plan(self):
        from tools.command_center_switch import direction
        cache = self.switch_cache
        if (self.busy or cache is None or time.monotonic() - cache[3] > 60
                or cache[2] != self.overview_route("VPS")):
            return None
        return direction(cache[4])

    def update_switch_button(self):
        plan = self.switch_plan()
        self.switch_button.configure(text=("Переключить →" if plan == ("PC", "VPS")
                                           else "← Переключить" if plan else "Переключить"))
        self.switch_button.state(["!disabled"] if plan else ["disabled"])
        self.update_robot_frames()

    def update_robot_frames(self):
        from tools.command_center_switch import Evidence
        cache = self.switch_cache
        pair = None
        if (not self.busy and cache is not None and time.monotonic() - cache[3] <= 60
                and cache[2] == self.overview_route("VPS")):
            pair = cache[4]
        for target, frame in self.robot_frames.items():
            evidence = pair.get(target) if pair else None
            running = isinstance(evidence, Evidence) and evidence.state == "RUNNING"
            color = "#22a447" if running else frame.cget("background")
            frame.configure(highlightbackground=color, highlightcolor=color)

    def run_switch(self):
        from tools.command_center_switch import transfer, SwitchBlocked
        journal_event(self, "CLICK", "Переключить", target="PC/VPS")
        plan = self.switch_plan()
        if plan is None:
            return
        _, root, route, _, pair = self.switch_cache
        try:
            if local_paper_root() != root or recover_pending_request()[0]:
                raise SwitchBlocked("OWNER_BINDING_OR_PENDING_REQUEST")
        except (ValueError, SwitchBlocked):
            messagebox.showerror("Переключение", "Привязка или предыдущая операция не доказана.")
            return
        source, target = plan
        arrow = source + " → " + target
        if not confirm_owner(self, "Переключить " + arrow, "Подтверждение PAPER",
                             f"Переключить {arrow}?\n"
                             "Штатно остановить исходный PAPER-контур, доказать STOPPED, "
                             "затем запустить целевой. Базы независимы. "
                             "Без Close All, без повторов и автоматического восстановления. "
                             "PAPER_AUTO отдельно не включается.",
                             target="PC/VPS"):
            return
        if self.switch_plan() != plan or self.overview_route("VPS") != route:
            return
        self.busy = True
        self.switch_generation += 1
        self.switch_cache = None
        self.command_target = "PC/VPS"
        self.status.set("Переключение: " + arrow)
        for button in self.buttons:
            button.state(["disabled"])
        self.update_switch_button()
        origin = self.origin
        def worker():
            try:
                result = transfer(
                    pair,
                    lambda contour: switch_probe(contour, root, route),
                    lambda contour, evidence: switch_action(contour, "stop", evidence, root,
                        route, origin, lambda req, act: self.events.put(("switch-request", (req, act)))),
                    lambda contour, evidence: switch_action(contour, "start", evidence, root,
                        route, origin, lambda req, act: self.events.put(("switch-request", (req, act)))),
                    progress=lambda phase: self.events.put(("switch-progress", phase)))
                self.events.put(("switch-complete", result))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, SwitchBlocked) else type(exc).__name__
                self.events.put(("unproven", "SWITCH_BLOCKED=" + reason + "; no retry"))
        threading.Thread(target=worker, daemon=True).start()

    def overview_route(self, target):
        return () if target == "PC" else (self.host.get(), self.user.get(), self.key.get())

    def refresh_overviews(self) -> None:
        """Independent read-only polls continue even while a command runs."""
        self.poll_overviews()
        self.after(30000, self.refresh_overviews)

    def poll_overviews(self) -> None:
        for target in ("PC", "VPS"):
            if target in self.observation_tracker.pending:
                continue
            command = None
            route = self.overview_route(target)
            if target == "VPS":
                try:
                    command = ssh_command(route[0], route[1], "Состояние", route[2])
                    command[-1] = VPS_OBSERVE
                except ValueError:
                    self.invalidate_overview(target)
                    continue
            ticket = self.observation_tracker.begin(target, route, time.monotonic())
            threading.Thread(target=self.worker_overview,
                             args=(target, command, ticket), daemon=True).start()

    def clear_overview(self, target) -> None:
        for value in self.overview[target].values():
            value.set("UNKNOWN")
        self.observed_at[target].set("Нет актуальных данных")
        self.contour_evidence.pop(target, None)
        self.update_independence()

    def update_independence(self) -> None:
        from tools.command_center_observation import compare_contours
        result = compare_contours(self.contour_evidence.get("PC"), self.contour_evidence.get("VPS"))
        labels = {
            "UNKNOWN": "Разделение ПК/VPS: не доказано",
            "PAPER_IDENTITY_COLLISION": "ВНИМАНИЕ: совпадает идентичность PAPER — контуры не доказаны",
            "TELEGRAM_COLLISION": "ВНИМАНИЕ: один Telegram-бот на двух контурах",
            "PAPER_SEPARATE_TELEGRAM_UNKNOWN": "PAPER: разные наблюдаемые владельцы · Telegram: не доказано",
            "SEPARATE_OBSERVED": "PAPER и Telegram: разные наблюдаемые владельцы · не приёмка",
        }
        self.independence.set(labels[result])

    def invalidate_overview(self, target) -> None:
        self.observation_tracker.invalidate(target)
        self.clear_overview(target)

    def expire_overviews(self) -> None:
        routes = {target: self.overview_route(target) for target in ("PC", "VPS")}
        for target in self.observation_tracker.expire(routes, time.monotonic()):
            self.clear_overview(target)

    def worker_overview(self, target, command, ticket) -> None:
        try:
            import json
            from tools.command_center_observation import observe_contour, validated_contour
            if target == "PC":
                snapshot = observe_contour()
            elif target == "VPS" and command:
                result, _ = run_readonly_ssh_with_laptop_agent_recovery(
                    command, capture_output=True, text=True, errors="replace",
                    timeout=35, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                    check=False)
                if result.returncode != 0:
                    raise ValueError("VPS observation failed")
                snapshot = json.loads(result.stdout)
            else:
                raise ValueError("unknown target")
            payload = json.dumps(validated_contour(snapshot))
        except Exception:
            payload = ""
        self.events.put(("overview-" + target, (ticket, payload)))

    def accept_overview(self, target, ticket, payload) -> None:
        import json
        if not self.observation_tracker.finish(
                target, ticket, self.overview_route(target), time.monotonic()):
            return
        self.clear_overview(target)
        if not payload:
            self.observation_tracker.invalidate(target)
            return
        observation = json.loads(payload)
        snapshot = observation["status"]
        self.contour_evidence[target] = observation["identity"]
        self.update_independence()
        for key, value in self.overview[target].items():
            field = snapshot.get(key)
            value.set(str(field) if field is not None else "UNKNOWN")
        self.observed_at[target].set(time.strftime("%H:%M:%S") + " · наблюдение")

    def target_changed(self) -> None:
        """Select the command destination without changing either runtime."""
        journal_event(self, "SELECT", "Контур")
        self.status.set("Управление: " + self.target.get())
        self.write("Контур: " + self.target.get() + " · требуется новое наблюдение")

    def update_desktop(self) -> None:
        """Update ONLY this local manager, never call owner VPS monolith."""
        if self.busy:
            return
        if not confirm_owner(self, "Обновление приложения", "Обновление VPS Manager",
                                  "Проверить и установить опубликованный релиз VPS Manager?"):
            return
        self.busy = True
        self.command_target = None
        self.status.set("Обновление локального VPS Manager")
        for button in self.buttons:
            button.state(["disabled"])
        threading.Thread(target=self._update_worker, daemon=True).start()

    def _update_worker(self) -> None:
        from tools.manager_self_update import stage_manager
        from research.local_replay_viewer.desktop_update import UpdateBlocked
        try:
            self.events.put(("desktop-update-handoff", stage_manager()))
        except (UpdateBlocked, OSError, ValueError) as exc:
            # Never reveal arbitrary remote URLs or exception details.
            reason = str(exc) if isinstance(exc, UpdateBlocked) else type(exc).__name__
            self.events.put(("failure", "LOCAL_UPDATE_BLOCKED=" + reason))

    def write(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def copy_result(self, result: str, tag: str | None = None) -> None:
        """Copy one finished action and visibly acknowledge a successful click."""
        journal_event(self, "CLICK", "Скопировать результат")
        try:
            self.clipboard_clear()
            self.clipboard_append(result)
            self.update_idletasks()
        except tk.TclError:
            messagebox.showerror("VPS Manager", "Не удалось скопировать результат")
            return
        if tag is not None:
            self.log.configure(state="normal")
            try:
                first = self.log.index(f"{tag}.first")
                self.log.replace(first, f"{tag}.last", "✓ Скопировано", tag)
                self.log.tag_configure(tag, foreground="#17803d", underline=False)
            finally:
                self.log.configure(state="disabled")

    def write_result(self, result: str) -> None:
        """Append an action's output, then its visible independent copy link."""
        self._copy_seq += 1
        tag = f"copy_result_{self._copy_seq}"
        self.log.configure(state="normal")
        self.log.insert("end", result + "\n")
        self.log.insert("end", "📋 Скопировать результат", (tag,))
        self.log.insert("end", "\n\n")
        self.log.tag_configure(tag, foreground="#0066bb", underline=True)
        self.log.tag_bind(tag, "<Button-1>",
                          lambda _event, output=result, target=tag:
                          self.copy_result(output, target))
        self.log.see("end")
        self.log.configure(state="disabled")

    def run_action(self, name: str) -> None:
        if self.busy:
            return
        if self.target.get() == "PC":
            if name in ("Состояние", "Диагностика PAPER"):
                self.busy = True
                self.command_target = "PC"
                self.status.set("PC: collecting runtime status")
                for button in self.buttons:
                    button.state(["disabled"])
                threading.Thread(
                    target=self.worker_local_status,
                    args=(name != "Состояние",), daemon=True
                ).start()
            elif name == "Последние журналы":
                self.busy = True
                self.command_target = "PC"
                self.status.set("ПК: чтение истории инцидентов")
                for button in self.buttons:
                    button.state(["disabled"])
                threading.Thread(target=self.worker_local_incidents, daemon=True).start()
            elif name == "Git / локальные изменения":
                self.run_local_git(preflight=False)
            elif name == "Предпроверка обновления":
                self.run_local_git(preflight=True)
            else:
                messagebox.showinfo("PC", "Local operation not connected.")
            return
        try:
            command = ssh_command(self.host.get(), self.user.get(), name, self.key.get())
        except ValueError as exc:
            messagebox.showerror("VPS Manager", str(exc))
            return
        self.busy = True
        self.command_target = "VPS"
        self.status.set(f"Выполняется: {name}")
        for button in self.buttons:
            button.state(["disabled"])
        self.write(f"\n> {name}")
        threading.Thread(target=self.worker, args=(command,), daemon=True).start()

    def paste_sha(self, entry=None) -> None:
        """Paste an exact release SHA locally; never send a remote operation."""
        try:
            value = self.clipboard_get().strip().lower()
        except tk.TclError:
            messagebox.showerror("VPS Manager", "Буфер обмена пуст или недоступен")
            return
        if EXACT_SHA.fullmatch(value) is None:
            messagebox.showerror("VPS Manager", "В буфере нет SHA релиза (40 hex символов)")
            return
        self.sha.set(value)
        target = entry if entry is not None else self.sha_entry
        target.icursor("end")
        target.focus_set()

    def paste_sha_hotkey(self, event: tk.Event) -> str | None:
        if (event.keysym.casefold() in ("v", "cyrillic_em")
                or event.keycode == 86):
            journal_event(self, "CLICK", "Вставить SHA (Ctrl+V)")
            self.paste_sha(event.widget)
            return "break"
        return None

    def paste_text_hotkey(self, event: tk.Event) -> str | None:
        """Layout-independent Ctrl+V for ordinary connection fields."""
        if (event.keysym.casefold() not in ("v", "cyrillic_em")
                and event.keycode != 86):
            return None
        try:
            value = self.clipboard_get()
        except tk.TclError:
            messagebox.showerror("VPS Manager", "Буфер обмена пуст или недоступен")
            return "break"
        try:
            event.widget.delete("sel.first", "sel.last")
        except tk.TclError:
            pass
        event.widget.insert("insert", value)
        return "break"

    def paste_request_id(self) -> None:
        """Paste and show the exact operation ID without an SSH call."""
        try:
            request = self.clipboard_get().strip().lower()
        except tk.TclError:
            messagebox.showerror("VPS Manager", "Буфер обмена пуст или недоступен")
            return
        if REQUEST_ID.fullmatch(request) is None:
            messagebox.showerror(
                "VPS Manager", "В буфере нет ID операции (32 шестнадцатеричных символа)")
            return
        self.request_id.set(request)
        self.request_id_entry.icursor("end")
        self.request_id_entry.focus_set()

    def paste_request_id_hotkey(self, event: tk.Event) -> str | None:
        """Handle Ctrl+V regardless of English or Russian keyboard layout."""
        if (event.keysym.casefold() in ("v", "cyrillic_em")
                or event.keycode == 86):
            journal_event(self, "CLICK", "Вставить ID (Ctrl+V)")
            self.paste_request_id()
            return "break"
        return None

    def run_local_git(self, *, preflight: bool) -> None:
        if self.busy:
            return
        sha = self.sha.get().strip() if preflight else ""
        if sha and EXACT_SHA.fullmatch(sha) is None:
            messagebox.showerror("ПК", "Введите точный SHA (40 hex символов)")
            return
        self.busy = True
        self.command_target = None  # observation never mutates runtime
        self.status.set("ПК: Git · только чтение")
        for button in self.buttons:
            button.state(["disabled"])
        threading.Thread(target=self.worker_local_git,
                         args=(preflight, sha), daemon=True).start()

    def worker_local_git(self, preflight, sha) -> None:
        try:
            if preflight:
                result = local_git_observation(local_paper_root(), preflight=True, sha=sha)
            else:
                try:
                    result = "EDITOR_WORKSPACE\n" + local_git_observation(LOCAL_WORKSPACE)
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    result = "EDITOR_WORKSPACE=UNPROVEN"
                try:
                    owner = local_paper_root()
                    if owner != LOCAL_WORKSPACE or result == "EDITOR_WORKSPACE=UNPROVEN":
                        result += "\n\nPAPER_RELEASE\n" + local_git_observation(owner)
                    else:
                        result += "\nPAPER_RELEASE=EDITOR_WORKSPACE (same bound root)"
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    result += "\nPAPER_RELEASE=UNPROVEN"
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            reason = str(exc) if isinstance(exc, ValueError) and str(exc) in {
                "INVALID_EXACT_SHA", "GIT_OBSERVATION_UNPROVEN", "UNEXPECTED_WORKTREE",
                "UNPROVEN_HEAD", "HEAD_CHANGED_DURING_OBSERVATION",
                "PC_PAPER_OWNER_UNBOUND", "PC_PAPER_OWNER_UNPROVEN",
            } else type(exc).__name__
            self.events.put(("unproven", "PC Git: " + reason))
            return
        self.events.put(("local-git-observed", result))

    def run_local_control(self, mode: str) -> None:
        if mode == "preflight":
            self.run_local_git(preflight=True)
            return
        if mode in ("update", "update-and-start"):
            sha = self.sha.get().strip()
            if EXACT_SHA.fullmatch(sha) is None:
                messagebox.showerror("ПК", "Введите точный SHA (40 hex символов)")
                return
            try:
                root = local_paper_root()
            except ValueError as exc:
                messagebox.showerror("ПК", str(exc))
                return
            path = root / "windows_release.bat"
            if not path.is_file() or path.is_symlink():
                messagebox.showerror("ПК", "Штатный Windows-координатор не установлен. Поставка не выполнена.")
                return
            suffix = ("После установки запустить PAPER ALL." if mode == "update-and-start"
                      else "После установки ядро останется остановленным.")
            if not confirm_owner(self, mode, "Подтверждение PAPER", 
                    f"ПК: {root}\nУстановить точный stable SHA {sha}?\n"
                    "Штатный STOP; открытые сделки не закрываются принудительно. "
                    "При отказе или неизвестном результате повторов нет. " + suffix):
                return
            self.busy = True
            self.command_target = "PC"
            self.status.set("ПК: локальная поставка")
            for button in self.buttons:
                button.state(["disabled"])
            self.write(f"PC: {root} · {mode} {sha}")
            threading.Thread(target=self.worker_local, args=(root, path, [mode, sha]),
                             daemon=True).start()
            return
        launchers = {
            "start": ("start_robot_runtime.bat", "ALL"),
            "start-robot": ("start_robot_runtime.bat", "ROBOT"),
            "start-scanner": ("start_robot_runtime.bat", "SCANNER"),
            "stop": ("stop_robot_runtime.bat",),
            "robot-stop": ("command_center_runtime.bat", "robot-stop"),
            "autopilot-off": ("command_center_runtime.bat", "autopilot-off"),
            "autopilot-paper-auto": ("command_center_runtime.bat", "autopilot-paper-auto"),
            "robot-close-all": ("command_center_runtime.bat", "robot-close-all"),
            "scanner-pause": ("command_center_runtime.bat", "scanner-pause"),
            "scanner-resume": ("command_center_runtime.bat", "scanner-resume"),
            "scanner-stop": ("command_center_runtime.bat", "scanner-stop"),
        }
        if mode not in launchers:
            messagebox.showinfo("PC", "Local operation not connected.")
            return
        try:
            root = local_paper_root()
        except ValueError as exc:
            messagebox.showerror("ПК", str(exc))
            return
        launcher, *args = launchers[mode]
        path = root / launcher
        if not path.is_file() or path.is_symlink():
            messagebox.showerror("PC", "Canonical launcher not found.")
            return
        warning = component_confirmation(mode, "ПК")
        if not confirm_owner(self, mode,
            "PAPER", f"ПК: {root}\n" + (warning or f"Execute {mode} on local PC?")
        ):
            return
        if mode == "robot-close-all":
            args.append(uuid.uuid4().hex)
        self.busy = True
        self.command_target = "PC"
        self.status.set(f"PC: {mode} in progress")
        for button in self.buttons:
            button.state(["disabled"])
        self.write(f"PC: {root} · {mode}" + (" · REQUEST_ID=" + args[1] if mode == "robot-close-all" else ""))
        threading.Thread(
            target=self.worker_local,
            args=(root, path, args),
            daemon=True,
        ).start()

    def worker_local_incidents(self) -> None:
        try:
            result = local_recent_incidents(local_paper_root())
        except Exception as exc:
            self.events.put(("unproven", "PC incident archive: " + type(exc).__name__))
            return
        self.events.put(("local-incidents-observed", result))

    def worker_local_status(self, detailed=False) -> None:
        try:
            import json
            from tools.github_status_reporter import observe
            if detailed:
                from urllib.error import HTTPError, URLError
                from tools.github_status_reporter import _get

                probes = {}

                def fetch(url):
                    try:
                        value = _get(url)
                    except HTTPError as exc:
                        probes[url] = f"HTTP_{exc.code}"
                        raise
                    except (TimeoutError, ConnectionError) as exc:
                        probes[url] = type(exc).__name__
                        raise
                    except URLError as exc:
                        probes[url] = type(exc.reason).__name__
                        raise
                    except ValueError:
                        probes[url] = "INVALID_RESPONSE"
                        raise
                    except Exception:
                        probes[url] = "REQUEST_FAILED"
                        raise
                    probes[url] = "RESPONSE_RECEIVED"
                    return value

                status = observe(fetch=fetch)
                from tools.github_status_reporter import TELEGRAM

                telegram_url = f"{TELEGRAM}/health"
                if telegram_url not in probes:
                    try:
                        fetch(telegram_url)
                    except Exception:
                        pass

                snapshot = {"status": status, "api_probes": probes}
            else:
                snapshot = observe()
            result = json.dumps(snapshot, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.events.put(("unproven", "PC: " + type(exc).__name__))
            return
        self.events.put(("local-observed", result))

    def worker_local(self, root, path, args) -> None:
        if getattr(path, "name", "") == "windows_release.bat":
            try:
                result = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(path), *args],
                    cwd=str(root), creationflags=NO_WINDOW, capture_output=True,
                    text=True, errors="replace", stdin=subprocess.DEVNULL, check=False,
                )
                expected = ("LOCAL_RELEASE=INSTALLED_STOPPED " if args[0] == "update"
                            else "LOCAL_RELEASE=INSTALLED_PAPER_INTENT_READY ") + args[1]
                lines = result.stdout.splitlines()
                if result.returncode == 0 and expected in lines:
                    self.events.put(("local-release-observed", expected))
                    return
                refusal = next((line for line in lines if re.fullmatch(
                    r"LOCAL_RELEASE_BLOCKED=[A-Z0-9_]{1,100}", line)), "")
                output = refusal or "LOCAL_RELEASE_UNPROVEN; no retry"
            except OSError:
                output = "LOCAL_RELEASE_UNPROVEN; no retry"
            self.events.put(("unproven", output))
            return
        if getattr(path, "name", "") == "command_center_runtime.bat":
            try:
                result = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(path), *args],
                    cwd=str(root), creationflags=NO_WINDOW, capture_output=True,
                    text=True, errors="replace", timeout=230 if args[0] == "robot-close-all" else 90, check=False,
                )
                expected = "COMPONENT_POSTCONDITION=" + args[0]
                ok = result.returncode == 0 and expected in result.stdout.splitlines()
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            self.events.put(("component-observed" if ok else "unproven",
                             "PC: " + (expected if ok else "COMPONENT_CONTROL_UNPROVEN; no retry")))
            return
        try:
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", str(path), *args],
                cwd=str(root),
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                check=False,
            )
        except OSError as exc:
            self.events.put(("failure", "PC: " + type(exc).__name__))
            return
        kind = "local-exited" if result.returncode == 0 else "failed"
        self.events.put((kind, f"PC: launcher exit code={result.returncode}"))

    def run_control(self, mode: str) -> None:
        if self.busy:
            return
        if self.target.get() == "PC":
            self.run_local_control(mode)
            return
        sha = ("installed" if mode in COMPONENT_ACTIONS else
               self.sha.get().strip() or ("installed" if mode in INSTALLED_ACTIONS else ""))
        request = (uuid.uuid4().hex if mode in CONTROL_ACTIONS.values()
                   else self.request_id.get().strip() if mode == "status"
                   else self.last_request_id)
        if mode in ("status", "resume") and not request:
            messagebox.showinfo("VPS Manager", "Введите точный ID операции (32 символа)")
            return
        verify_start_sha = ""
        if mode in ("status", "resume"):
            prior_id, prior_action, prior_sha = recover_last_request_context()
            sha = prior_sha if prior_id == request and prior_action == "update" else ""
            if prior_id == request and prior_action in ("start", "update-and-start"):
                verify_start_sha = prior_sha
        try:
            command = control_ssh_command(
                self.host.get(), self.user.get(), self.key.get(),
                "status" if mode == "resume" else mode,
                sha=sha, request_id=request, origin=self.origin,
                verify_start_sha=verify_start_sha)
        except ValueError as exc:
            messagebox.showerror("VPS Manager", str(exc))
            return
        if mode in CONTROL_ACTIONS.values():
            if not confirm_owner(self, mode,
                "Подтверждение PAPER", component_confirmation(mode, "VPS")
                or f"Отправить на VPS действие {mode} для {sha}?"):
                return
            try:
                remember_request_id(request, action=mode, sha=sha)
            except (OSError, ValueError):
                messagebox.showerror(
                    "VPS Manager", "Не удалось сохранить ID операции. Действие не отправлено."
                )
                return
            self.last_request_id = request
            self.request_id.set(request)
        self.busy = True
        self.command_target = "VPS"
        self.status.set("Выполняется: " + mode)
        for button in self.buttons:
            button.state(["disabled"])
        self.write(f"\n> {mode} · {request}")
        threading.Thread(target=self.worker_control,
                         args=(command, mode, request), daemon=True).start()

    def worker_control(self, command: list[str], mode: str, request: str) -> None:
        try:
            precheck_receipt = ""
            if mode in CONTROL_ACTIONS.values():
                confirmed, precheck_receipt = precheck_laptop_owner_submit(command)
                if not confirmed:
                    self.events.put(("unproven",
                                     ("SUBMISSION=NOT_SENT; REQUEST_ID=" + request
                                      + "\n" + precheck_receipt)))
                    return
            if mode not in CONTROL_ACTIONS.values():
                try:
                    result, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                        command, capture_output=True, text=True, errors="replace",
                        timeout=35, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                        check=False)
                except subprocess.TimeoutExpired:
                    if mode not in ("status", "resume"):
                        raise
                    # A timed-out status query has no side effect. Continue
                    # with the original UUID on the same SSH route only.
                    state, details = watch_owner_request(
                        command, request, initially_submitted=False)
                    self.events.put((state, details + "\nREQUEST_ID=" + request))
                    return
            else:
                try:
                    result = subprocess.run(
                        command, capture_output=True, text=True, errors="replace",
                        timeout=35, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                        check=False)
                except subprocess.TimeoutExpired:
                    # Submit may have reached the VPS before SSH timed out.
                    # Never resend it; inspect only the original durable UUID.
                    result = subprocess.CompletedProcess(
                        command, 255, stdout="", stderr="SSH_SUBMIT_TIMEOUT")
                recovery = ""
            output = result.stdout.strip()
            if mode not in CONTROL_ACTIONS.values():
                if mode in ("status", "resume"):
                    state = gui_owner_status(
                        output, result.returncode, request,
                        verify_sha=update_status_target(command),
                        verify_start_sha=start_status_target(command))
                    if transient_ssh_failure(result):
                        # Only retry the same read-only UUID status query.
                        state, output = watch_owner_request(
                            command, request, initially_submitted=False)
                    elif mode == "resume" and state == "submitted":
                        state, output = watch_owner_request(
                            command, request, initially_submitted=True)
                    if state in ("success", "degraded", "failed"):
                        mark_request_terminal(request)
                elif mode == "preflight":
                    state = ("observed" if result.returncode == 0 and
                             "PREFLIGHT_READ_ONLY_DATA_COLLECTED_NOT_ACCEPTED" in output
                             else "unproven")
                elif mode == "list":
                    if result.returncode != 0 or output == "REQUEST_LIST=UNPROVEN":
                        state = "unproven"
                        output = ("REQUEST_LIST=UNPROVEN\nLIST_EXIT_CODE=" +
                                  str(result.returncode) +
                                  "\nLIST_FAILURE_CLASS=" +
                                  preflight_failure_class(result.stderr or "",
                                                          result.returncode))
                    elif not output:
                        state = "observed"
                        output = ("REQUEST_LIST=EMPTY\n"
                                  "Список сохранённых операций пуст; это не "
                                  "доказательство отсутствия прежних операций.")
                    else:
                        state = "observed"
                else:
                    state = "observed" if result.returncode == 0 else "unproven"
                if mode == "preflight" and state == "unproven":
                    reason = (preflight_failure_class(result.stderr or "", result.returncode)
                              if result.returncode != 0 else "REMOTE_RECEIPT_MISSING")
                    output += ("\nPREFLIGHT_SSH_EXIT_CODE=" + str(result.returncode) +
                               "\nPREFLIGHT_FAILURE_CLASS=" + reason)
                if recovery:
                    output = (output + "\n" + recovery).strip()
                self.events.put((state, output or "Статус не доказан"))
                return
            # Lost submit reply => only query the same request; never replay it.
            # Pin status to the exact authorized submit route and UUID even
            # if GUI fields are edited while the detached action is running.
            target = re.search(
                r" submit update ([0-9a-f]{40})(?: |$)", command[-1]
            ) if mode == "update" else None
            verify_sha = target.group(1) if target else ""
            start_target = re.search(
                r" submit (?:start|update-and-start) (installed|[0-9a-f]{40})(?: |$)",
                command[-1],
            ) if mode in ("start", "update-and-start") else None
            verify_start_sha = start_target.group(1) if start_target else ""
            status_command = [*command[:-1], CONTROL_MODULE + " status " + request
                              + (" --verify-update " + verify_sha if verify_sha else "")
                              + (" --verify-start " + verify_start_sha if verify_start_sha else "")]
            state = ("submitted" if result.returncode == 0
                     and "REQUEST_ID=" + request in output.splitlines()
                     and any(line.startswith("SUBMISSION=ACCEPTED")
                             for line in output.splitlines())
                     else "unproven")
            state, details = watch_owner_request(
                status_command, request, initially_submitted=(state == "submitted"))
            # The same UUID status response now carries the read-only postcheck.
            # No extra SSH request, no mutation replay and no unbound success.
            if mode == "update" and (not verify_sha or state == "success"
                                     and "POSTCHECK=VERIFIED_EDITOR_ONLY" not in details):
                state = "unproven"
                details += "\nPOSTCHECK=UNPROVEN_TARGET_OR_RECEIPT"
            if mode in ("start", "update-and-start") and (
                    not verify_start_sha
                    or state == "success" and "POSTCHECK=VERIFIED_PAPER_READY" not in details
                    or state == "degraded" and (
                        "POSTCHECK=VERIFIED_PAPER_CORE_ONLY" not in details.splitlines()
                        or "PAPER_CORE_READINESS=READY" not in details.splitlines()
                        or "TELEGRAM_READINESS=NOT_READY" not in details.splitlines())):
                state = "unproven"
                details += "\nPOSTCHECK=UNPROVEN_START_TARGET_OR_RECEIPT"
            if state in ("success", "degraded", "failed"):
                mark_request_terminal(request)
            self.events.put((state, (precheck_receipt + "\n" if precheck_receipt else "")
                             + (output or "Ответ запуска неизвестен")
                             + "\n" + details + "\nREQUEST_ID=" + request))
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            if mode == "list":
                reason = ("SSH_CLIENT_TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired)
                          else "SSH_CLIENT_SPAWN_FAILURE")
                self.events.put(("unproven", "REQUEST_LIST=UNPROVEN\n"
                                 "LIST_FAILURE_CLASS=" + reason))
            else:
                self.events.put(("failure", "SSH_STATUS_UNPROVEN; REQUEST_ID=" + request
                                 + "; повторять операцию нельзя, проверяйте статус"))

    def worker(self, command: list[str]) -> None:
        try:
            result, recovery = run_readonly_ssh_with_laptop_agent_recovery(
                command, capture_output=True, text=True, errors="replace",
                timeout=45, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                env=os.environ.copy(), check=False,
            )
            output = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
            if recovery:
                output = (output + "\n" + recovery).strip()
            status = "observed" if result.returncode == 0 else "failure"
            self.events.put((status, f"{output or '(нет вывода)'}\nExit code: {result.returncode}"))
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.events.put(("failure", f"Ошибка SSH: {type(exc).__name__}"))

    def drain(self) -> None:
        self.expire_overviews()
        try:
            while True:
                kind, result = self.events.get_nowait()
                if kind in ("overview-PC", "overview-VPS"):
                    target = kind.split("-", 1)[1]
                    ticket, payload = result
                    self.accept_overview(target, ticket, payload)
                    continue
                if kind == "switch-observation":
                    generation, root, route, stamp, pair = result
                    self.switch_pending = False
                    if not self.busy and generation == self.switch_generation:
                        self.switch_cache = (generation, root, route, stamp, pair)
                    continue
                if kind == "switch-progress":
                    journal_event(self, "PHASE", result, target="PC/VPS")
                    self.status.set(result)
                    self.write(result)
                    continue
                if kind == "switch-request":
                    request, action = result
                    self.last_request_id = request
                    self.request_id.set(request)
                    journal_event(self, "PHASE", action, request, target="VPS")
                    self.write("VPS REQUEST_ID=" + request)
                    continue
                if kind == "switch-complete":
                    result = "SWITCH_OBSERVED=" + result + " · приёмка владельцем отдельно"
                    kind = "success"
                if kind == "desktop-update-handoff":
                    self.write("Обновление проверено; передаю запуск новой версии.")
                    self.destroy()
                    return
                if self.command_target is not None:
                    # Invalidate only the contour that owned this operation.
                    # A read started before its completion cannot restore stale data.
                    for contour in (("PC", "VPS") if self.command_target == "PC/VPS"
                                    else (self.command_target,)):
                        self.invalidate_overview(contour)
                    self.after(100, self.poll_overviews)
                request = re.search(r"(?m)^REQUEST_ID=([0-9a-f]{32})$", result) if isinstance(result, str) else None
                switch_code = re.fullmatch(r"SWITCH_BLOCKED=([A-Z_]{1,80}); no retry", result) if isinstance(result, str) else None
                journal_event(self, "RESULT", kind + (": " + switch_code.group(1) if switch_code else ""), request.group(1) if request else "",
                              target=self.command_target)
                self.command_target = None
                if hasattr(self, "switch_cache"):
                    self.switch_generation += 1
                    self.switch_cache = None
                    self.after(100, self.poll_switch)
                self.write_result(result)
                self.busy = False
                labels = {
                    "local-observed": "PC: status collected; readiness unproven",
                    "local-incidents-observed": "ПК: архив инцидентов прочитан · состояние не подтверждено",
                    "local-git-observed": "ПК: Git-данные получены · поставка не подтверждена",
                    "local-release-observed": "ПК: результат поставки подтверждён · приёмка отдельно",
                    "local-exited": "PC: launcher exited; runtime readiness unproven",
                    "component-observed": "ПК: состояние компонента подтверждено",
                    "success": "Успешно · монолит завершил операцию; приёмка владельцем отдельно",
                    "degraded": "PAPER подтверждён · Telegram недоступен; полная приёмка не пройдена",
                    "observed": "Данные VPS получены · готовность ещё не доказана",
                    "submitted": "Отправлено / выполняется",
                    "failed": "Операция завершилась ошибкой",
                    "unproven": "Результат не доказан · проверьте статус",
                }
                self.status.set(labels.get(kind, "Ошибка / результат не доказан"))
                for button in self.buttons:
                    button.state(["!disabled"])
        except queue.Empty:
            pass
        if hasattr(self, "switch_button"):
            self.update_switch_button()
        self.after(100, self.drain)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # Lets a local desktop shortcut prefill the fields, so the VPS address
    # lives on the owner's machine and never in the repository.
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--host", default="")
    parser.add_argument("--user", default="bybitscanner")
    parser.add_argument("--key", default=None)
    parser.add_argument("--operation", choices=(*CONTROL_ACTIONS.values(),
                                                 "status", "list", "preflight"), default=None)
    parser.add_argument("--sha", default="")
    parser.add_argument("--request-id", default="")
    args, _unknown = parser.parse_known_args(argv)
    return args


if __name__ == "__main__":
    options = parse_args()
    if options.operation:
        sys.exit(run_cli(options))
    VPSManager(options.host, options.user, options.key).mainloop()
