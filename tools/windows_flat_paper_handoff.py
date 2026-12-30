"""Exceptional Windows-only handoff for CR-PAPER-LEGACY-FLAT-RECONCILIATION-001.

Normal STOP is unchanged. No writes to the original database, no deployment,
no restart, no automatic fallback. Execute only after separate owner approval
and canonical STOP has frozen ingress and refused the legacy FLAT label.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import SQLiteStore, SCHEMA_VERSION
from tools.flat_paper_recovery_transition import _assert, _frozen_snapshot, get_snapshots, PAPER_HTTP
from tools.flat_paper_recovery_gate import FlatRecoveryBlocked
from tools.legacy_runtime_process import (
    BACKEND, ProcessInfo, _query_listener_chain, select_legacy_chain,
)
from tools.runtime_intent import expected_database_identity, http_get
from tools.stop_robot_runtime import _assert_legacy_paper_quiescence

PAPER = TradingAccountId("paper")
PORT = 8765
BLOCKER = "paper_position_not_flat_and_synced"
PROOF_SECONDS = 60
EXIT_MS = 15000


@dataclass(frozen=True)
class Owner:
    chain: tuple[ProcessInfo, ...]


def _strict_inventory():
    # Unlike a missing-port query with SilentlyContinue, an unavailable
    # inventory must never be interpreted as "listener gone".
    script = r"""
$ErrorActionPreference = 'Stop'
$ports = @(Get-NetTCPConnection -State Listen | Where-Object {
    $_.LocalPort -eq 8765
} | ForEach-Object { [int]$_.OwningProcess })
$owners = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -match '(?i)(^|\s)-m\s+terminal\.runtime\.paper_http_server(\s|$)' } |
    ForEach-Object { [int]$_.ProcessId })
[pscustomobject]@{ ports = $ports; owners = $owners } | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=15, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    data = json.loads(result.stdout)
    _assert(all(isinstance(data.get(key), list) and
                all(type(pid) is int and pid > 0 for pid in data[key])
                for key in ("ports", "owners")), "windows_inventory_unproven")
    return set(data["ports"]), set(data["owners"])


def _resolve_owner(root: Path) -> Owner:
    listeners, processes = _query_listener_chain(PORT)
    chain = select_legacy_chain(BACKEND, listeners, processes, root)
    members = tuple(processes[pid] for pid in chain)
    ports, owners = _strict_inventory()
    _assert(ports == {chain[0]} and owners == {
        p.pid for p in members if p.name.lower() == "python.exe"
    }, "competing_or_unknown_backend_owner")
    return Owner(members)


class PinnedProcess:
    """A Win32 process object, not a later lookup of a recyclable PID."""

    def __init__(self, pid: int, *, terminate: bool):
        from ctypes import wintypes as w

        _assert(os.name == "nt" and pid > 1 and pid != os.getpid(),
                "windows_process_scope_invalid")
        self._api = api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
            ("OpenProcess", [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            ("GetProcessTimes", [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4, w.BOOL),
            ("QueryFullProcessImageNameW",
             [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)], w.BOOL),
            ("WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD),
            ("TerminateProcess", [w.HANDLE, w.UINT], w.BOOL),
            ("CloseHandle", [w.HANDLE], w.BOOL),
        ):
            fn = getattr(api, name)
            fn.argtypes, fn.restype = args, result
        self.handle = api.OpenProcess(0x101000 | int(terminate), False, pid)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            stamps = [w.FILETIME() for _ in range(4)]
            if not api.GetProcessTimes(self.handle, *(ctypes.byref(t) for t in stamps)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.created = (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime
            buffer = ctypes.create_unicode_buffer(32768)
            size = w.DWORD(len(buffer))
            if not api.QueryFullProcessImageNameW(self.handle, 0, buffer, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.image = buffer.value
            self._may_terminate = terminate
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            self._api.CloseHandle(self.handle)
            self.handle = None

    def exited(self, timeout_ms=0):
        status = self._api.WaitForSingleObject(self.handle, timeout_ms)
        _assert(status in (0, 258), "windows_process_wait_unproven")
        return status == 0

    def terminate_once(self):
        _assert(self._may_terminate and not self.exited(), "pinned_process_not_active")
        self._may_terminate = False
        if not self._api.TerminateProcess(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _pin_owner(owner: Owner):
    with ExitStack() as stack:
        pins = []
        for i, member in enumerate(owner.chain):
            # Also pin ancestors to detect PID reuse, but only the listener
            # receives termination rights. The venv redirector must exit
            # naturally; an interactive launcher shell is never killed.
            pin = PinnedProcess(member.pid, terminate=i == 0)
            stack.callback(pin.close)
            # CIM DMTF timestamps are represented to microsecond precision;
            # FILETIME is in 100ns ticks. The retained handle is authoritative.
            _assert(pin.created // 10 == member.created // 10
                    and os.path.normcase(pin.image) == os.path.normcase(member.executable)
                    and not pin.exited(), "windows_process_identity_changed")
            pins.append(pin)
        yield tuple(pins)


def _get_windows_snapshots():
    response = http_get(PAPER_HTTP + "/api/robot/state", 5)
    _assert(response.status == 200, "robot_api_unavailable")
    robot = response.json()
    return dict(get_snapshots(), robot=robot)


def _validate_snapshots(snapshots, identity, instance, build):
    health = snapshots["backend"]
    _assert(all(isinstance(snapshots[key], dict) and snapshots[key].get("ok") is True
                for key in ("backend", "scanner", "autopilot", "protection", "robot")),
            "api_evidence_unproven")
    _assert(health.get("component") == "paper_backend" and health.get("mode") == "paper"
            and health.get("paper_live_safe") is True
            and health.get("database_identity") == identity
            and health.get("process_instance_id") == instance
            and health.get("build_sha") == build, "backend_identity_or_live_safety_changed")
    _assert(snapshots["scanner"].get("mode") == "SCANNER_STOPPED"
            and snapshots["scanner"].get("worker_quiescent") is True,
            "scanner_worker_not_proven_stopped")
    _assert(snapshots["autopilot"].get("mode") == "OFF",
            "autopilot_not_off")
    _assert(snapshots["robot"].get("mode") == "ROBOT_STOPPED"
            and snapshots["robot"].get("recovery_status") == "ROBOT_STOPPED",
            "robot_not_fully_stopped")
    for key in ("robot", "scanner", "autopilot"):
        state = snapshots[key]
        _assert(state.get("trading_account_id") == {"value": "paper"}
                and type(state.get("version")) is int and state["version"] > 0
                and type(state.get("updated_at_ms")) is int and state["updated_at_ms"] >= 0,
                "runtime_epoch_unproven")
    protection = snapshots["protection"]
    _assert(protection.get("healthy") is True
            and protection.get("covered_symbols") == []
            and protection.get("armed_symbols") == []
            and protection.get("coverage_roles") == {}
            and protection.get("unhealthy_symbols") == {}, "protection_not_quiescent")


def _prove_recoverable_copy(path, held, deadline, snapshots):
    """Reuse the actual owner repair on an ephemeral SQLite backup, never source."""
    opened = [row[2] for row in held.execute("PRAGMA database_list") if row[1] == "main"]
    _assert(held.in_transaction and held.execute("PRAGMA query_only").fetchone()[0] == 1
            and len(opened) == 1 and Path(opened[0]).resolve() == path,
            "source_writer_barrier_unproven")
    fingerprint = path.stat()

    def check_time():
        _assert(time.monotonic() < deadline, "flat_handoff_proof_timeout")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as source, \
            closing(sqlite3.connect(":memory:", isolation_level=None)) as copy:
        # A separate read handle is necessary: backup on the connection
        # holding BEGIN IMMEDIATE can wait on its own writer transaction.
        _assert(os.path.samestat(fingerprint, path.stat()), "source_database_replaced")
        source.backup(copy, pages=128, sleep=0.01,
                      progress=lambda *_: check_time())
        _assert(os.path.samestat(fingerprint, path.stat()), "source_database_replaced")
        copy.row_factory = sqlite3.Row
        copy.execute("PRAGMA foreign_keys=ON")
        copy.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        _assert(copy.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION,
                "snapshot_schema_mismatch")
        _assert([tuple(row) for row in copy.execute("PRAGMA integrity_check")] == [("ok",)],
                "snapshot_integrity_unproven")
        # No migration/default insertion: the copy must already have the
        # current schema. Reuse SQLiteStore's owner methods without open().
        SQLiteStore._validate_required_tables(copy, version=SCHEMA_VERSION)
        store = SQLiteStore(copy, Path(":memory:"), 3000)
        # The stopped API epoch must be the same epoch held durably, not
        # a STOP → START → STOP sequence between observation and reservation.
        for key, state in (
            ("robot", store.get_robot_runtime_state(PAPER)),
            ("scanner", store.get_scanner_runtime_state(PAPER)),
            ("autopilot", store.get_robot_autopilot_state(PAPER)),
        ):
            observed = snapshots[key]
            _assert(state is not None and
                    (state.mode, state.version, state.updated_at_ms) ==
                    (observed["mode"], observed["version"], observed["updated_at_ms"]),
                    "runtime_epoch_changed_before_barrier")
        _assert(store.paper_shutdown_blocker(PAPER) == BLOCKER, "not_legacy_flat_blocker")
        journal = store.load_executions()
        before = [dict(row) for row in copy.execute(
            "SELECT * FROM position_projections ORDER BY trading_account_id, category, symbol, position_idx")]
        now_ms = int(time.time() * 1000)
        recovered = store.reconcile_legacy_flat_paper_positions(PAPER, updated_at_ms=now_ms)
        _assert(bool(recovered) and store.paper_shutdown_blocker(PAPER) is None,
                "legacy_flat_recovery_not_proven")
        _assert(store.reconcile_legacy_flat_paper_positions(PAPER, updated_at_ms=now_ms + 1) == (),
                "legacy_flat_recovery_not_idempotent")
        _assert(store.load_executions() == journal, "execution_journal_changed")
        expected = [dict(row, version=row["version"] + 1, sync_state="synced",
                         updated_at_ms=now_ms)
                    if row["trading_account_id"] == "paper" and row["symbol"] in recovered
                    else row for row in before]
        after = [dict(row) for row in copy.execute(
            "SELECT * FROM position_projections ORDER BY trading_account_id, category, symbol, position_idx")]
        _assert(after == expected, "position_economics_or_identity_changed")
        _assert_legacy_paper_quiescence(copy)
        check_time()
        return recovered


def _handoff(*, root, path, expected_identity, expected_pid, expected_start,
             expected_instance, expected_build, execute,
             resolve, pin_owner, snapshots, inventory):
    """One bounded attempt. Injection points are for isolated regression tests."""
    _assert(type(execute) is bool and type(expected_pid) is int and expected_pid > 1
            and type(expected_start) is int and expected_start > 0
            and isinstance(expected_instance, str) and bool(expected_instance.strip())
            and isinstance(expected_build, str)
            and (expected_build == "" or (len(expected_build) == 40
                 and all(c in "0123456789abcdef" for c in expected_build))),
            "expected_owner_identity_invalid")
    root, path = root.resolve(strict=True), path.resolve(strict=True)
    _assert(path.is_file() and expected_database_identity(
        root, {"BYBITSCANNER_PAPER_DB": str(path)}) == expected_identity,
        "expected_database_identity_mismatch")
    initial_file = path.stat()
    owner = resolve(root)
    _assert(bool(owner.chain) and owner.chain[0].pid == expected_pid
            and owner.chain[0].created == expected_start, "expected_process_changed")
    with pin_owner(owner) as pins:
        _assert(len(pins) == len(owner.chain), "process_chain_pins_missing")
        # All HTTP queries before the SQLite writer barrier.
        observed = snapshots()
        _validate_snapshots(observed, expected_identity, expected_instance, expected_build)
        _assert(resolve(root) == owner and all(not p.exited() for p in pins),
                "backend_owner_changed_before_barrier")
        deadline = time.monotonic() + PROOF_SECONDS
        with _frozen_snapshot(path) as held:
            _assert(os.path.samestat(initial_file, path.stat()), "source_database_replaced")
            recovered = _prove_recoverable_copy(path, held, deadline, observed)
            _assert(resolve(root) == owner and all(not p.exited() for p in pins)
                    and os.path.samestat(initial_file, path.stat())
                    and time.monotonic() < deadline, "owner_or_database_changed_during_proof")
            if not execute:
                return "PRECHECK_ONLY", recovered
            # No graceful STOP bypass except the specifically authorized old
            # FLAT-label case. Target one pinned listener once. Hold the
            # writer slot until exit is proven; never touch Telegram or start
            # a replacement here. A timeout/failure is UNKNOWN, not permission
            # to retry or deploy.
            try:
                pins[0].terminate_once()
                if not pins[0].exited(EXIT_MS):
                    return "OUTCOME_UNKNOWN", recovered
                for member, pin in zip(owner.chain[1:], pins[1:]):
                    if member.name.lower() == "python.exe" and not pin.exited(EXIT_MS):
                        return "OUTCOME_UNKNOWN", recovered
                if inventory() != (set(), set()):
                    return "OUTCOME_UNKNOWN", recovered
            except Exception:
                return "OUTCOME_UNKNOWN", recovered
            return "EXACT_OWNER_EXIT_OBSERVED", recovered


def execute_windows_handoff(*, exclusive_maintenance=False, **kwargs):
    _assert(os.name == "nt", "windows_handoff_unavailable")
    _assert(not kwargs.get("execute") or exclusive_maintenance is True,
            "exclusive_maintenance_not_confirmed")
    return _handoff(**kwargs, resolve=_resolve_owner, pin_owner=_pin_owner,
                    snapshots=_get_windows_snapshots, inventory=_strict_inventory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--expected-database-identity", required=True)
    parser.add_argument("--expected-pid", type=int, required=True)
    parser.add_argument("--expected-start-filetime", type=int, required=True,
                        help="Exact CIM CreationDate.ToFileTimeUtc() for listener")
    parser.add_argument("--expected-instance", required=True)
    build = parser.add_mutually_exclusive_group(required=True)
    build.add_argument("--expected-build-sha")
    build.add_argument("--legacy-unversioned", action="store_true",
                       help="Explicitly accept unset runtime build SHA, not proof of Git revision")
    parser.add_argument("--execute", action="store_true",
                        help="Separate owner approval; otherwise precheck only")
    parser.add_argument("--exclusive-maintenance", action="store_true",
                        help="No concurrent launches, manual trades or supervising restarts")
    args = parser.parse_args(argv)
    if args.execute and not args.exclusive_maintenance:
        parser.error("--execute requires --exclusive-maintenance")
    try:
        outcome, symbols = execute_windows_handoff(
            root=args.root, path=args.database, expected_identity=args.expected_database_identity,
            expected_pid=args.expected_pid, expected_start=args.expected_start_filetime,
            expected_instance=args.expected_instance,
            expected_build="" if args.legacy_unversioned else args.expected_build_sha,
            execute=args.execute, exclusive_maintenance=args.exclusive_maintenance,
        )
    except Exception as exc:
        print(f"BLOCKED_OR_UNKNOWN: {type(exc).__name__}: {exc}; do not retry or deploy")
        return 2
    print(f"{outcome}: recoverable_count={len(symbols)}; no restart or source repair performed")
    return 0 if outcome in ("PRECHECK_ONLY", "EXACT_OWNER_EXIT_OBSERVED") else 2


if __name__ == "__main__":
    raise SystemExit(main())
