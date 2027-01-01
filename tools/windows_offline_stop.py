"""Explicit Windows offline PAPER STOP after an unclean machine shutdown.

No HTTP, runtime start, order/candidate mutation, schema migration or release
installation. An owner-approved exact epoch is required even for preflight.
May run from a separately verified source checkout against an older installed
PAPER checkout of the same schema; the caller loads that owner's local env.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import time

from terminal.domain.models import TradingAccountId
from terminal.persistence.sqlite_store import ConcurrentUpdate, PersistenceError, SQLiteStore
from terminal.persistence.schema import SCHEMA_VERSION
from tools.legacy_runtime_process import probe_listener_pids
from tools.runtime_intent import expected_database_identity, PAPER_SAFE_BACKEND_ENV
from tools.vps_release_identity import windows_checkout_sha
from tools.windows_lifecycle import lifecycle_lock
from tools.windows_release import _config_gate, ORIGINS, ReleaseBlocked

PORTS = (8765, 8766)
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA64 = re.compile(r"[0-9a-f]{64}\Z")


class OfflineStopBlocked(RuntimeError):
    pass


@contextmanager
def exclusive_ports(ports=PORTS):
    """Reserve the actual backend/poller singleton ports without listening.

    Windows SO_EXCLUSIVEADDRUSE prevents even a SO_REUSEADDR server from
    binding while recovery owns the reservation. Never kill a listener.
    """
    if os.name != "nt":
        raise OfflineStopBlocked("WINDOWS_ONLY")
    with ExitStack() as stack:
        try:
            for port in ports:
                sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise OfflineStopBlocked("PAPER_PORT_RESERVATION_UNPROVEN") from exc
        yield


# A worker may still be starting even though no socket is listening. Include
# known canonical commands regardless of root, and all Python/cmd/node
# processes attributable to this installed root. Never return command lines.
_PROCESS_CHECK = r"""
$ErrorActionPreference = 'Stop'
$root = $env:BS_OFFLINE_ROOT.TrimEnd('\') + '\'
$me = [int]$env:BS_OFFLINE_PID
$parent = [int]$env:BS_OFFLINE_PARENT
$runtime = 'terminal\.runtime\.paper_http_server|telegram_monitoring\.py|tools\.runtime_intent|tools\.stop_robot_runtime|tools\.component_control|start_robot_runtime\.bat|start_paper_backend\.bat|start_scanner\.bat|stop_robot_runtime\.bat|command_center_runtime\.bat|windows_release\.bat'
$owners = @(Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^(pythonw?|cmd|node)\.exe$' -and
    $_.ProcessId -ne $me -and
    -not ($_.ProcessId -eq $parent -and $_.CommandLine -match 'tools\.windows_offline_stop') -and
    (-not $_.CommandLine -or -not $_.ExecutablePath -or
     $_.CommandLine -match $runtime -or
     $_.CommandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
     $_.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase))
})
$owners.Count
"""


def prove_absent(root):
    if any(probe_listener_pids("127.0.0.1", port) for port in PORTS):
        raise OfflineStopBlocked("PAPER_LISTENER_PRESENT")
    env = dict(os.environ, BS_OFFLINE_ROOT=str(root), BS_OFFLINE_PID=str(os.getpid()),
               BS_OFFLINE_PARENT=str(os.getppid()))
    try:
        reply = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PROCESS_CHECK],
            env=env, capture_output=True, text=True, timeout=15, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OfflineStopBlocked("PAPER_PROCESS_PROOF_UNAVAILABLE") from exc
    if reply.returncode != 0 or reply.stdout.strip() != "0":
        raise OfflineStopBlocked("PAPER_PROCESS_ABSENCE_UNPROVEN")
    return True


def prove_checkout(root, build):
    if any(k.upper().startswith("GIT_") for k in os.environ):
        raise OfflineStopBlocked("INHERITED_GIT_ENVIRONMENT")
    reply = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "remote", "get-url", "origin"],
        capture_output=True, text=True, timeout=15, check=False)
    if (reply.returncode or reply.stdout.strip() not in ORIGINS
            or windows_checkout_sha(root) != build):
        raise OfflineStopBlocked("INSTALLED_PAPER_BUILD_UNPROVEN")


@contextmanager
def existing_store(path):
    """Open only the exact existing schema, no initialization/migration."""
    connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                                 timeout=5, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        if (connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                or connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"):
            raise OfflineStopBlocked("EXISTING_SCHEMA_UNPROVEN")
        yield SQLiteStore(connection, path, 5000)
    finally:
        connection.close()


def recover(*, root, build, database_identity, version, updated_ms, env,
            execute=False, clock=lambda: int(time.time() * 1000)):
    if (not SHA40.fullmatch(build) or not SHA64.fullmatch(database_identity)
            or not root.is_absolute() or root.resolve(strict=True) != root
            or type(version) is not int or version < 1
            or type(updated_ms) is not int or updated_ms < 0
            or type(execute) is not bool):
        raise OfflineStopBlocked("INVALID_RECOVERY_IDENTITY")
    _config_gate(env)
    if (env.get("BYBITSCANNER_PAPER_PORT", "8765") != "8765"
            or any(env.get(k, v).lower() != v for k, v in PAPER_SAFE_BACKEND_ENV.items()
                   if k.startswith("LIVE_"))):
        raise OfflineStopBlocked("PAPER_CONFIGURATION_UNPROVEN")
    if expected_database_identity(root, env) != database_identity:
        raise OfflineStopBlocked("PAPER_DATABASE_IDENTITY_MISMATCH")
    db = Path(env.get("BYBITSCANNER_PAPER_DB") or "paper_runtime.sqlite3")
    db = (db if db.is_absolute() else root / db).resolve(strict=True)
    if not db.is_file():
        raise OfflineStopBlocked("PAPER_DATABASE_UNAVAILABLE")
    with lifecycle_lock(root):
        prove_checkout(root, build)
        prove_absent(root)
        with exclusive_ports():
            with existing_store(db) as store:
                if store.database_identity != database_identity:
                    raise OfflineStopBlocked("PAPER_DATABASE_IDENTITY_MISMATCH")
                robot, scanner = store.recover_offline_paper_stop(
                    TradingAccountId("paper"), expected_version=version,
                    expected_updated_at_ms=updated_ms, updated_at_ms=clock(),
                    prove_absent=lambda: prove_absent(root), execute=execute,
                )
            # Never repeat a mutation on an ambiguous post-commit result.
            prove_absent(root)
            if execute:
                return f"OFFLINE_PAPER_STOP=RESTORED robot_version={robot.version} scanner={scanner.mode}"
            return "OFFLINE_PAPER_STOP=PROVEN_NOT_EXECUTED"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--expected-build-sha", required=True)
    parser.add_argument("--expected-database-identity", required=True)
    parser.add_argument("--expected-robot-version", type=int, required=True)
    parser.add_argument("--expected-robot-updated-ms", type=int, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        print("OFFLINE_PAPER_STOP_BLOCKED=WINDOWS_ONLY")
        return 2
    try:
        receipt = recover(
            root=args.root, build=args.expected_build_sha,
            database_identity=args.expected_database_identity,
            version=args.expected_robot_version, updated_ms=args.expected_robot_updated_ms,
            env=os.environ, execute=args.execute,
        )
        print(receipt)
        return 0
    except Exception as exc:
        # Never disclose paths, local environment or arbitrary DB contents.
        # After an unknown result observe the exact epoch; do not retry.
        reason = type(exc).__name__
        if isinstance(exc, (OfflineStopBlocked, ReleaseBlocked)) and re.fullmatch(r"[A-Z_]+", str(exc)):
            reason = str(exc)
        elif isinstance(exc, ConcurrentUpdate):
            reason = "OFFLINE_EPOCH_CHANGED_OR_NOT_RECOVERABLE"
        elif isinstance(exc, PersistenceError):
            match = re.fullmatch(r"offline PAPER STOP blocked: ([a-z_]+)", str(exc))
            if match:
                reason = match.group(1).upper()
        print("OFFLINE_PAPER_STOP_BLOCKED=" + reason + "; no retry")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
