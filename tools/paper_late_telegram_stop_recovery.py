"""Exact 08 Dec late Telegram exit continuation; never replay or certify failed STOP."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from tools.paper_interrupted_stop_recovery import _trusted_journal
from tools.vps_gitless_release_activate import _manifest, _sync_directory, _trusted_file

OLD = "8a78c054ca1c432a3aebdc8baf15ae18e73043a9"
PRIOR = "5be3febf72954ac95a2b90775713b5b09e724878"
REQUEST = "5be3febf72954ac95a2b907757131638"
UNIT = "bybitscanner-owner-" + REQUEST + ".service"
MARKER = b"STOP_INVOKED; not install authorization\\n"
REFUSAL = ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
           "Telegram monitoring did not exit within 60 s; no retry, no deployment")
TELEGRAM_EXIT = "Monitoring listener stopped by canonical runtime shutdown."
EXIT_SECOND = 1796687933
STATES = (
    ("ROBOT_STOPPED", "ROBOT_STOPPED", None, 500, 1796687857223),
    ("SCANNER_STOPPED", None, 145, 1796687851630),
    ("OFF", "owner", 137, 1796687851621),
)


def _require(value, reason):
    if not value:
        raise ValueError("late_telegram_stop:" + reason)


def _path(directory):
    return directory / (".late-telegram-stop-proven-" + PRIOR)


def _valid_target(target):
    return (isinstance(target, str) and re.fullmatch(r"[0-9a-f]{40}", target)
            and target not in (OLD, PRIOR))


def _original(directory, uid):
    _trusted_journal(directory, uid)
    marker = directory / (".stop-invoked-" + PRIOR)
    _require(_trusted_file(marker, uid) == MARKER
             and not marker.stat().st_mode & 0o077, "original_intent_unproven")
    for path in (directory / PRIOR, directory / (".stop-confirmed-" + PRIOR)):
        _require(not path.exists() and not path.is_symlink(), "original_install_or_STOP_success_exists")
    return marker


def _payload(target):
    return ("LATE_TELEGRAM_EXIT_PROVEN:" + OLD + ":" + PRIOR + ":" + REQUEST
            + ":" + target + "\n").encode("ascii")


def _run(*argv):
    result = subprocess.run(list(argv), capture_output=True, text=True,
                            timeout=15, check=False)
    _require(result.returncode == 0, "system_evidence_unavailable")
    return result.stdout


def _journal(*args):
    rows = [json.loads(line) for line in _run("journalctl", "--no-pager", "--quiet",
            "--output=json", *args).splitlines() if line.strip()]
    _require(all(isinstance(row, dict) for row in rows), "invalid_journal")
    return rows


def _prove_failure(marker):
    fields = {}
    for line in _run("systemctl", "show", UNIT, "--no-pager",
            "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus,Description,InvocationID").splitlines():
        key, value = line.split("=", 1)
        _require(key not in fields, "duplicate_unit_property")
        fields[key] = value
    expected = {"LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
                "Result": "exit-code", "ExecMainStatus": "2",
                "Description": "BybitScanner update-and-start " + PRIOR + " origin=windows-powershell"}
    _require(all(fields.get(key) == value for key, value in expected.items()), "failed_owner_identity")
    invocation = fields.get("InvocationID", "")
    _require(re.fullmatch(r"[0-9a-f]{32}", invocation) and invocation != "0"*32,
             "owner_invocation_unproven")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    rows = _journal("--unit="+UNIT, "_SYSTEMD_INVOCATION_ID="+invocation)
    refusals = [r for r in rows if isinstance(r.get("MESSAGE"), str)
                and r["MESSAGE"].startswith("BLOCKED:")]
    _require(len(refusals) == 1, "failed_owner_refusal_not_unique")
    row = refusals[0]
    observed = int(row["__REALTIME_TIMESTAMP"]) // 1000000
    marker_seconds = marker.stat().st_mtime_ns // 1000000000
    _require(row["MESSAGE"] == REFUSAL and row.get("_UID") == "0"
             and row.get("_SYSTEMD_UNIT") == UNIT
             and row.get("_SYSTEMD_INVOCATION_ID") == invocation
             and row.get("_BOOT_ID") == boot
             and marker_seconds <= observed <= marker_seconds + 300
             and abs(observed - EXIT_SECOND) <= 10,
             "failed_owner_refusal_unproven")
    rows = _journal("--unit=bybitscanner-telegram.service",
                    "--since=@"+str(EXIT_SECOND-1), "--until=@"+str(EXIT_SECOND+2))
    matching = [r for r in rows if r.get("MESSAGE") == TELEGRAM_EXIT
                and r.get("_BOOT_ID") == boot
                and r.get("_SYSTEMD_UNIT") == "bybitscanner-telegram.service"
                and r.get("_PID") == "1108276"
                and int(r["__REALTIME_TIMESTAMP"]) // 1000000 == EXIT_SECOND]
    _require(len(matching) == 1, "late_telegram_exit_unproven")


def _prove_stopped(root, env_file):
    from tools.stop_robot_runtime import _database_path, _environment, _assert_legacy_paper_quiescence
    from tools.vps_release_resume import check_resume
    from terminal.persistence.sqlite_store import SQLiteStore
    from terminal.domain.models import TradingAccountId
    from tools.paper_maintenance import _durable_editor_freeze

    _require(check_resume(OLD, root=root).startswith("RESUME_READY:"), "stopped_host_unproven")
    _durable_editor_freeze(root, env_file)
    db = _database_path(root, _environment(env_file))
    _require(db.is_file() and not db.is_symlink(), "database_unproven")
    connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        _assert_legacy_paper_quiescence(connection)
        connection.row_factory = sqlite3.Row
        store = SQLiteStore(connection, db, 1000)
        account = TradingAccountId("paper")
        robot = store.get_robot_runtime_state(account)
        scanner = store.get_scanner_runtime_state(account)
        auto = store.get_robot_autopilot_state(account)
        actual = ((robot.mode, robot.recovery_status, robot.reason, robot.version, robot.updated_at_ms),
                  (scanner.mode, scanner.reason, scanner.version, scanner.updated_at_ms),
                  (auto.mode, auto.reason, auto.version, auto.updated_at_ms))
        _require(actual == STATES, "durable_STOP_epoch_changed")
    finally:
        connection.close()
    _require(check_resume(OLD, root=root).startswith("RESUME_READY:"), "stopped_host_changed")


def seal(directory, target, *, stage, root, env_file, uid):
    """Called under the canonical owner lifecycle lock for a new exact successor."""
    from tools.vps_release_identity import create_manifest, verify_release
    _require(os.geteuid() == uid and _valid_target(target), "operator_or_target_unproven")
    marker = _original(directory, uid)
    _require(not _path(directory).exists() and not _path(directory).is_symlink(),
             "prior_continuation_exists_no_replay")
    _require(not (directory / target).exists() and not (directory / target).is_symlink(),
             "successor_transaction_exists")
    _require(verify_release(root) == OLD, "predecessor_changed")
    _require(create_manifest(stage, target)["build_sha"] == target, "stage_unproven")
    _run("git", "-C", str(stage), "merge-base", "--is-ancestor", PRIOR, target)
    _prove_failure(marker)
    _prove_stopped(root, env_file)
    _original(directory, uid)
    fd = os.open(_path(directory), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(_payload(target))
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(directory)


def successor_entitled(directory, target, old, *, uid):
    """Historical authority only for the exact separately sealed successor transaction."""
    if old != OLD or not _valid_target(target):
        return False
    try:
        _original(directory, uid)
        receipt = _path(directory)
        if _trusted_file(receipt, uid) != _payload(target) or receipt.stat().st_mode & 0o077:
            return False
        journal = directory / target
        if not journal.is_dir() or journal.is_symlink() or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077:
            return False
        from tools.vps_systemd_unit_prepare import UNITS
        units = json.loads(_trusted_file(journal / "units.json", uid))
        return (_manifest(_trusted_file(journal / "old.json", uid))["build_sha"] == OLD
                and _manifest(_trusted_file(journal / "target.json", uid))["build_sha"] == target
                and isinstance(units, dict) and set(units) == set(UNITS)
                and all(type(value) is bool for value in units.values()))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return False


def completed(directory, prior, *, uid):
    """Retire the earlier fence only after the actual successor completion receipt."""
    if prior != PRIOR:
        return False
    try:
        payload = _trusted_file(_path(directory), uid)
        target = payload.decode("ascii").rstrip("\n").rsplit(":", 1)[-1]
        if not successor_entitled(directory, target, OLD, uid=uid):
            return False
        journal = directory / target
        for name, expected in (("editor-ready", target.encode("ascii")),
                               ("paper-core-frozen", ("PAPER_CORE_FROZEN_TELEGRAM_NOT_READY:"+target+"\n").encode("ascii"))):
            path = journal / name
            if path.exists() or path.is_symlink():
                if _trusted_file(path, uid) == expected:
                    return True
        return False
    except (OSError, ValueError, RuntimeError, UnicodeError):
        return False
