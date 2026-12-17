"""One incident-scoped owner Windows recovery (CR-WINDOWS-INTERRUPTED-STOP-001).

Never attest an unknown build SHA. No STOP, sync, reconcile, trade, process kill,
install or START. The ordinary exact-build recovery path is unchanged.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import time

import requests

from terminal.application.robot_control import (
    _INTERRUPTED_STOP_SYNC_REASON, complete_interrupted_stop_after_sync_failure,
)
from tools.legacy_runtime_process import BACKEND, TELEGRAM, probe_listener_pids, resolve_legacy_chain
from tools.paper_recovery_proof import active_required_flat_proof, interrupted_stop_epoch, read_required_recovery_epoch
from tools.runtime_intent import expected_database_identity
from tools.stop_robot_runtime import prove_legacy_paper_quiescence

ROOT = r"C:\BybitScanner-P0-Replay"
CHECKOUT = "c445945784ff84ac72c76dd6b58c91ddde18b222"
DB_ID = "d4f26e687d2ef63c1a125f175dfd46aa2648f26b820836df45e5ee85a30436ce"
INSTANCE = "0242fbc4-19a3-498c-8e85-548afe08fb34"
EPOCH = ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED", _INTERRUPTED_STOP_SYNC_REASON, 11, 1797549050090)
STOPPED = ("ROBOT_STOPPED", "ROBOT_STOPPED", None)
AUTHORIZATION = "CR-WINDOWS-INTERRUPTED-STOP-001-v1.0-7824634843"
CHAINS = {
    BACKEND: ((3404, "2026-12-17T18:22:02.6416485Z"), (2972, "2026-12-17T18:22:02.6255375Z"),
              (16020, "2026-12-17T18:22:02.4876542Z")),
    TELEGRAM: ((20532, "2026-12-17T18:22:13.0064227Z"), (15392, "2026-12-17T18:22:12.9879329Z"),
               (6500, "2026-12-17T18:22:12.8492484Z")),
}
PORTS = {BACKEND: 8765, TELEGRAM: 8766}
JOURNAL_PREFIX = "windows-interrupted-stop-0242fbc4-v11-"
PHASES = ("invoked", "stop-completed", "backend-exited", "telegram-exited")


class RecoveryBlocked(RuntimeError):
    """Stop immediately; never retry an uncertain transition."""


def require(condition, reason: str) -> None:
    if condition is not True:
        raise RecoveryBlocked(reason)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "--no-pager", *args], cwd=root, capture_output=True,
                            text=True, timeout=15, check=True)
    return result.stdout.strip()


def _host_root() -> Path:
    require(os.name == "nt", "Windows owner PC only")
    root = Path.cwd().resolve()
    require(root == Path(ROOT).resolve(), "unexpected checkout root")
    require(_git(root, "rev-parse", "HEAD") == CHECKOUT, "unexpected checkout SHA")
    dirty = _git(root, "status", "--porcelain", "--untracked-files=normal").splitlines()
    require(all(line == "?? local-paper-state/" for line in dirty), "checkout changed")
    state = root / "local-paper-state"
    db = state / "paper_runtime.sqlite3"
    require(state.is_dir() and not state.is_symlink() and not state.is_junction()
            and state.resolve().parent == root, "untrusted local state directory")
    require(db.is_file() and not db.is_symlink() and db.resolve().parent == state.resolve(), "untrusted database path")
    require(expected_database_identity(root, {"BYBITSCANNER_PAPER_DB": str(db)}) == DB_ID,
            "database path identity changed")
    return root


def _process_tokens(pids: tuple[int, ...]) -> dict[int, str]:
    # Get-Process.StartTime is the exact FILETIME-based token attested by the owner.
    # Only fixed integer PIDs enter the command; no process command lines/secrets are printed.
    ids = ",".join(str(pid) for pid in pids)
    command = (f"$ErrorActionPreference = 'Stop'; $p = @(Get-Process -ErrorAction Stop | "
               f"Where-Object {{ $_.Id -in @({ids}) }} | "
               "ForEach-Object { @{id=$_.Id; start=$_.StartTime.ToUniversalTime().ToString('o',"
               "[Globalization.CultureInfo]::InvariantCulture)} }); ConvertTo-Json -InputObject $p -Compress")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, text=True, timeout=15, check=True)
    rows = json.loads(result.stdout)
    require(isinstance(rows, list), "process token evidence malformed")
    tokens = {}
    for row in rows:
        require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] in pids
                and isinstance(row.get("start"), str) and row["id"] not in tokens, "process token evidence malformed")
        tokens[row["id"]] = row["start"]
    return tokens


def _chain(root: Path, kind: str) -> None:
    expected = dict(CHAINS[kind])
    pids = tuple(expected)
    require(resolve_legacy_chain(kind, "127.0.0.1", PORTS[kind], root) == pids, "owner process chain changed: " + kind)
    require(_process_tokens(pids) == expected, "owner process creation time changed: " + kind)


def _http(kind: str, path: str, *, payload: dict | None = None) -> dict:
    # Explicit loopback, no redirect, no proxy derived from the environment.
    with requests.Session() as session:
        session.trust_env = False
        url = f"http://127.0.0.1:{PORTS[kind]}{path}"
        response = (session.get(url, timeout=15, allow_redirects=False) if payload is None else
                    session.post(url, json=payload, timeout=15, allow_redirects=False))
        require(response.status_code == 200, "HTTP refusal: " + kind + path)
        body = response.json()
        require(isinstance(body, dict), "HTTP evidence malformed: " + kind + path)
        return body


def _health(kind: str) -> None:
    health = _http(kind, "/api/health" if kind == BACKEND else "/health")
    if kind == BACKEND:
        require(health.get("ok") is True and health.get("component") == "paper_backend"
                and health.get("mode") == "paper" and health.get("paper_live_safe") is True
                and health.get("robot_admission_ready") is False
                and health.get("process_instance_id") == INSTANCE and health.get("build_sha") == ""
                and health.get("database_identity") == DB_ID, "backend identity or safety changed")
    else:
        require(health.get("component") == "telegram_monitoring" and health.get("status") == "ready"
                and health.get("database_identity") == DB_ID, "Telegram identity or readiness changed")


def _owner_health(root: Path, kind: str) -> None:
    _chain(root, kind)
    _health(kind)
    _chain(root, kind)


def _robot_state(expected: tuple) -> None:
    body = _http(BACKEND, "/api/robot/state")
    require(body.get("ok") is True and body.get("trading_account_id") == {"value": "paper"}
            and (body.get("mode"), body.get("recovery_status"), body.get("reason"),
                 body.get("version"), body.get("updated_at_ms")) == expected, "Robot epoch changed")


def _frozen(root: Path, db: Path, expected: tuple) -> None:
    _owner_health(root, BACKEND)
    _owner_health(root, TELEGRAM)
    _robot_state(expected)
    auto = _http(BACKEND, "/api/robot/autopilot")
    scanner = _http(BACKEND, "/api/scanner/status")
    protection = _http(BACKEND, "/api/robot/protection-health")
    require(auto.get("ok") is True and auto.get("trading_account_id") == {"value": "paper"}
            and auto.get("mode") == "OFF", "Autopilot not frozen")
    require(scanner.get("ok") is True and scanner.get("trading_account_id") == {"value": "paper"}
            and scanner.get("mode") == "SCANNER_STOPPED" and scanner.get("worker_quiescent") is True,
            "Scanner worker not frozen")
    require(protection.get("ok") is True and protection.get("healthy") is True
            and protection.get("covered_symbols") == [] and protection.get("armed_symbols") == []
            and protection.get("coverage_roles") == {} and protection.get("unhealthy_symbols") == {},
            "protection not quiescent")
    if expected == EPOCH:
        require(interrupted_stop_epoch(db) == EPOCH, "exact full FLAT interrupted epoch unproven")
    else:
        require(active_required_flat_proof(db) == STOPPED and read_required_recovery_epoch(db) == expected,
                "completed full FLAT epoch unproven")
    prove_legacy_paper_quiescence(db)
    _owner_health(root, BACKEND)
    _owner_health(root, TELEGRAM)
    _robot_state(expected)


def _receipt_path(state: Path, phase: str) -> Path:
    require(phase in PHASES, "unknown phase")
    return state / (JOURNAL_PREFIX + phase + ".json")


def _no_prior(state: Path) -> None:
    require(not any(state.glob(JOURNAL_PREFIX + "*")), "prior recovery receipt exists; no replay")


def _record(state: Path, phase: str, epoch: tuple) -> None:
    # Exclusive durable intent before any mutation; a partial/empty receipt also blocks replay.
    path = _receipt_path(state, phase)
    payload = (json.dumps({"authorization": AUTHORIZATION, "phase": phase, "database_identity": DB_ID,
                           "process_instance": INSTANCE, "build_sha": "", "epoch": epoch,
                           "chains": CHAINS}, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _wait_exited(kind: str) -> None:
    deadline = time.monotonic() + 60
    # The first two chain entries are the actual Python backend and venv redirector.
    expected = dict(CHAINS[kind][:2])
    while True:
        listeners = probe_listener_pids("127.0.0.1", PORTS[kind])
        require(not listeners or listeners == (CHAINS[kind][0][0],), "unexpected listener during shutdown")
        present = _process_tokens(tuple(expected))
        require(all(expected.get(pid) == token for pid, token in present.items()), "PID reused during shutdown")
        if not listeners and not present:
            return
        require(time.monotonic() < deadline, "graceful exit unproven; no replay")
        time.sleep(0.5)


def _graceful_stop(root: Path, kind: str) -> None:
    _owner_health(root, kind)
    body = _http(kind, "/api/runtime/shutdown" if kind == BACKEND else "/shutdown",
                 payload={"database_identity": DB_ID})
    require(body.get("ok") is True and body.get("shutdown") == "scheduled", "graceful shutdown not acknowledged")
    _wait_exited(kind)


def recover(*, execute: bool = False) -> str:
    root = _host_root()
    state = root / "local-paper-state"
    db = state / "paper_runtime.sqlite3"
    _no_prior(state)
    _frozen(root, db, EPOCH)
    if not execute:
        return "PREFLIGHT_PROVEN: exact legacy Windows owner; unknown build; no mutation"
    _record(state, "invoked", EPOCH)
    _frozen(root, db, EPOCH)
    result = complete_interrupted_stop_after_sync_failure(expected_epoch=EPOCH, database_path=db)
    completed = (result.mode, result.recovery_status, result.reason, result.version, result.updated_at_ms)
    require(completed[:3] == STOPPED and completed[3] == EPOCH[3] + 1 and completed[4] > EPOCH[4],
            "canonical STOP completion unproven")
    _frozen(root, db, completed)
    _record(state, "stop-completed", completed)
    _graceful_stop(root, BACKEND)
    _record(state, "backend-exited", completed)
    require(not probe_listener_pids("127.0.0.1", 8765), "backend listener reappeared")
    _graceful_stop(root, TELEGRAM)
    require(not probe_listener_pids("127.0.0.1", 8765), "backend listener reappeared")
    require(not probe_listener_pids("127.0.0.1", 8766), "Telegram listener reappeared")
    _record(state, "telegram-exited", completed)
    return "STOP_CONTINUATION_COMPLETE: exact Windows legacy owners exited; no install or START"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-owner-approved", choices=[AUTHORIZATION], default=None)
    args = parser.parse_args(argv)
    try:
        print(recover(execute=args.execute_owner_approved is not None))
        return 0
    except Exception as exc:
        # Do not log request/response secrets; stop on any unknown outcome.
        detail = str(exc) if isinstance(exc, RecoveryBlocked) else type(exc).__name__
        print("STOP_CONTINUATION_BLOCKED:", detail, "; no retry, no install, no START")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
