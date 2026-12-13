"""Exact 12 Dec sealed PAPER backend continuation under the owner lifecycle lock.

No canonical STOP replay, SQL mutation, or generic process-kill fallback.
Only the observed failed UUID, installed release, sealed process and durable
STOP epoch may authorize one new pinned lifecycle handoff.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time

from tools.flat_paper_recovery_transition import (
    _frozen_snapshot, _has_exact_local_listener, _process_start_token,
    _send_exact_sigint, _service_pid,
)
from tools.paper_interrupted_stop_recovery import _trusted_journal
from tools.stop_robot_runtime import (
    ABSENT, PRESENT, TELEGRAM, RuntimeShutdown, _assert_legacy_paper_quiescence,
    _database_path, _environment,
)
from tools.vps_gitless_release_activate import _manifest, _sync_directory, _trusted_file
from tools.vps_release_resume import (ResumeBlocked, _assert_no_ports, _systemd_state,
                                      _verify_reviewed_dropins)

OLD = "858785e5c97a36d57db9eaa4eaa2eeb5cafb4c32"
PRIOR = "21c040358576339f3d67dd0fba63e459d610eb5f"
REQUEST = "6f0a1a94291d4306bd0d597fc9179c46"
UNIT = "bybitscanner-owner-" + REQUEST + ".service"
BACKEND = "bybitscanner-paper-backend.service"
TELEGRAM_UNIT = "bybitscanner-telegram.service"
START_UNIT = "bybitscanner-paper-start.service"
PID = 2306716
START = "412263384"
TG_PID = 2306748
STATES = (
    ("ROBOT_STOPPED", "ROBOT_STOPPED", None, 613, 1797092968854),
    ("SCANNER_STOPPED", None, 215, 1797092963479),
    ("OFF", "owner", 207, 1797092962331),
)
# Exact bytes written by OLD's _record_one_shot_stop_intent (literal \n).
# Never normalize or rewrite the original failed STOP intent.
MARKER = br"STOP_INVOKED; not install authorization\n"
REFUSAL = ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
           "PAPER backend refused shutdown: runtime_shutdown_unavailable; no retry, no deployment")
SEAL_MESSAGE = "RuntimeError: PAPER shutdown sealed; book update refused"

# Exact consumed handoff: the owner request failed at the stopped-unit
# observation, then both original units exited. Never replay that signal.
INTERRUPTED_TARGET = "07f866861909befd53a3add09ddc4be10523f107"
INTERRUPTED_REQUEST = "a75c3e9b18f24d60b2e84719c65a03fd"
INTERRUPTED_UNIT = "bybitscanner-owner-" + INTERRUPTED_REQUEST + ".service"
INTERRUPTED_REFUSAL = ("BLOCKED: sealed_backend_stop_recovery_unproven:"
                       "ResumeBlocked:PAPER_unit_not_stopped; no STOP replay")
INTERRUPTED_EXITS = ((BACKEND, PID, 1797121651), (TELEGRAM_UNIT, TG_PID, 1797121652))


def _require(value, reason):
    if not value:
        raise ValueError("sealed_backend_stop:" + reason)


def _run(*argv):
    result = subprocess.run(list(argv), capture_output=True, text=True,
                            timeout=15, check=False)
    _require(result.returncode == 0, "system_evidence_unavailable")
    return result.stdout


def _fields(unit, properties):
    result = {}
    for line in _run("systemctl", "show", unit, "--no-pager",
                     "--property=" + properties).splitlines():
        key, value = line.split("=", 1)
        _require(key not in result, "duplicate_systemd_property")
        result[key] = value
    return result


def _journal(*args):
    rows = [json.loads(line) for line in _run(
        "journalctl", "--no-pager", "--quiet", "--output=json", *args
    ).splitlines() if line.strip()]
    _require(all(isinstance(row, dict) for row in rows), "invalid_journal")
    return rows


def _original(directory, uid):
    _trusted_journal(directory, uid)
    marker = directory / (".stop-invoked-" + PRIOR)
    _require(_trusted_file(marker, uid) == MARKER
             and not marker.stat().st_mode & 0o077, "original_STOP_intent_unproven")
    for path in (directory / PRIOR, directory / (".stop-confirmed-" + PRIOR)):
        _require(not path.exists() and not path.is_symlink(),
                 "original_install_or_STOP_success_exists")
    return marker


def _path(directory, phase):
    return directory / (".sealed-backend-stop-" + phase + "-" + PRIOR)


def _valid_target(target):
    return (isinstance(target, str) and re.fullmatch(r"[0-9a-f]{40}", target)
            and target not in (OLD, PRIOR))


def _payload(target):
    return ("SEALED_BACKEND_STOP:" + OLD + ":" + PRIOR + ":" + REQUEST
            + ":" + str(PID) + ":" + START + ":" + target + "\n").encode("ascii")


def _receipt(directory, phase, target, uid):
    path = _path(directory, phase)
    if not path.exists() and not path.is_symlink():
        return False
    _require(_trusted_file(path, uid) == _payload(target)
             and not path.stat().st_mode & 0o077, "receipt_mismatch:" + phase)
    return True


def _attempt_for_successor(directory, target, uid):
    """The original attempt is immutable; only the named incident can retarget it."""
    path = _path(directory, "attempt")
    if not path.exists() and not path.is_symlink():
        return None
    if target != INTERRUPTED_TARGET and _trusted_file(path, uid) == _payload(INTERRUPTED_TARGET):
        _require(_receipt(directory, "attempt", INTERRUPTED_TARGET, uid),
                 "interrupted_attempt_unproven")
        return INTERRUPTED_TARGET
    _require(_receipt(directory, "attempt", target, uid), "attempt_unproven")
    return target


def _record(directory, phase, target):
    fd = os.open(_path(directory, phase),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(_payload(target))
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(directory)


def _prove_failure(marker):
    fields = _fields(UNIT, "LoadState,ActiveState,SubState,Result,ExecMainStatus,Description,InvocationID")
    expected = {"LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
                "Result": "exit-code", "ExecMainStatus": "2",
                "Description": "BybitScanner update-and-start " + PRIOR + " origin=windows-pc"}
    _require(all(fields.get(key) == value for key, value in expected.items()),
             "failed_owner_identity")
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
             and marker_seconds <= observed <= marker_seconds + 300,
             "failed_owner_refusal_unproven")
    return boot, observed


def _prove_interrupted_handoff(directory, root, db, boot, uid):
    """Independently attest the consumed exact attempt, never infer exit from it."""
    from tools.vps_owner_control import _owner_request_path, _read_request_intent

    _require(_receipt(directory, "attempt", INTERRUPTED_TARGET, uid),
             "interrupted_attempt_missing")
    for path in (directory / INTERRUPTED_TARGET,
                 directory / (".stop-confirmed-" + INTERRUPTED_TARGET),
                 directory / (".stop-invoked-" + INTERRUPTED_TARGET)):
        _require(not path.exists() and not path.is_symlink(),
                 "interrupted_target_transaction_or_STOP_exists")
    payload = (json.dumps({
        "schema": 1, "request_id": INTERRUPTED_REQUEST, "action": "update",
        "target_sha": INTERRUPTED_TARGET, "origin": "windows-pc",
        "expected_installed_sha": OLD, "staged_coordinator": True,
    }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    request_path = _owner_request_path(INTERRUPTED_REQUEST, root=directory,
                                       trusted_uid=uid)
    _require(_read_request_intent(request_path) == payload,
             "interrupted_owner_intent_unproven")
    fields = _fields(INTERRUPTED_UNIT, "LoadState,ActiveState,SubState,Result,ExecMainStatus,Description,InvocationID")
    expected = {"LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
                "Result": "exit-code", "ExecMainStatus": "2",
                "Description": "BybitScanner update " + INTERRUPTED_TARGET + " origin=windows-pc"}
    _require(all(fields.get(key) == value for key, value in expected.items()),
             "interrupted_owner_identity_unproven")
    invocation = fields.get("InvocationID", "")
    _require(re.fullmatch(r"[0-9a-f]{32}", invocation) and invocation != "0"*32,
             "interrupted_owner_invocation_unproven")
    rows = _journal("--unit="+INTERRUPTED_UNIT, "_SYSTEMD_INVOCATION_ID="+invocation)
    refusals = [row for row in rows if isinstance(row.get("MESSAGE"), str)
                and row["MESSAGE"].startswith("BLOCKED:")]
    _require(len(refusals) == 1, "interrupted_owner_refusal_not_unique")
    row = refusals[0]
    refused = int(row["__REALTIME_TIMESTAMP"]) // 1000000
    attempted = _path(directory, "attempt").stat().st_mtime_ns // 1000000000
    _require(row["MESSAGE"] == INTERRUPTED_REFUSAL and row.get("_UID") == "0"
             and row.get("_SYSTEMD_UNIT") == INTERRUPTED_UNIT
             and row.get("_SYSTEMD_INVOCATION_ID") == invocation
             and row.get("_BOOT_ID") == boot
             and attempted <= refused <= attempted + 300
             and abs(refused - INTERRUPTED_EXITS[0][2]) <= 30,
             "interrupted_owner_refusal_unproven")
    for unit, pid, exited in INTERRUPTED_EXITS:
        state = _unit(root, unit, uid)
        _require(state.get("ActiveState") == "inactive" and state.get("MainPID") == "0"
                 and not Path(f"/proc/{pid}").exists()
                 and attempted <= exited <= attempted + 300,
                 "interrupted_unit_exit_unproven:"+unit)
        rows = _journal("--unit="+unit, "_PID=1", "_BOOT_ID="+boot,
                        "--since=@"+str(attempted))
        success = unit + ": Deactivated successfully."
        matching = [row for row in rows if row.get("MESSAGE") == success
                    and row.get("_PID") == "1" and row.get("_UID") == "0"
                    and row.get("_BOOT_ID") == boot
                    and int(row["__REALTIME_TIMESTAMP"]) // 1000000 == exited]
        _require(len(matching) == 1, "interrupted_unit_exit_journal_unproven:"+unit)
        # Any further lifecycle record after the matched exit except its
        # resource-accounting line is unknown: never retire a restarted owner.
        exit_stamp = int(matching[0]["__REALTIME_TIMESTAMP"])
        _require(all(row is matching[0] or int(row["__REALTIME_TIMESTAMP"]) < exit_stamp
                     or (row.get("_PID") == "1" and row.get("_UID") == "0"
                         and row.get("_BOOT_ID") == boot
                         and str(row.get("MESSAGE", "")).startswith(unit + ": Consumed "))
                     for row in rows), "interrupted_unit_later_lifecycle:"+unit)
    _prove_stopped(root, db, uid)


def _unit(root, unit, uid):
    local = Path("/etc/systemd/system") / unit
    _require(_trusted_file(local, uid) == (root / "deploy/systemd" / unit).read_bytes(),
             "unit_source_changed")
    fields = _fields(unit, "LoadState,ActiveState,MainPID,FragmentPath,DropInPaths,Restart,NRestarts,InvocationID")
    _require(fields.get("LoadState") == "loaded" and fields.get("FragmentPath") == str(local)
             and fields.get("Restart") == "no" and fields.get("NRestarts") == "0",
             "unit_identity_unproven")
    _verify_reviewed_dropins(unit, fields.get("DropInPaths", ""), trusted_uid=uid)
    return fields


def _attest_backend(root, db, boot, observed, uid):
    fields = _unit(root, BACKEND, uid)
    invocation = fields.get("InvocationID", "")
    _require(fields.get("ActiveState") == "active" and fields.get("MainPID") == str(PID)
             and re.fullmatch(r"[0-9a-f]{32}", invocation) and invocation != "0"*32
             and _service_pid() == PID and _process_start_token(PID) == START
             and _has_exact_local_listener(PID)
             and Path(f"/proc/{PID}/cwd").resolve() == root.resolve(),
             "sealed_process_identity_changed")
    # Read only the non-secret identity operands; never print process environment.
    values = {}
    for raw in Path(f"/proc/{PID}/environ").read_bytes().split(b"\0"):
        key, sep, value = raw.partition(b"=")
        if sep and key in (b"BYBITSCANNER_BUILD_SHA", b"BYBITSCANNER_PAPER_DB"):
            _require(key not in values, "duplicate_process_identity")
            values[key] = os.fsdecode(value)
    _require(values.get(b"BYBITSCANNER_BUILD_SHA") == OLD
             and _database_path(root, {
                 "BYBITSCANNER_PAPER_DB": values.get(b"BYBITSCANNER_PAPER_DB", "")
             }).resolve() == db.resolve(), "process_release_or_database_changed")
    _prove_seal(invocation, boot, observed)


def _prove_seal(invocation, boot, observed):
    # The owner observed repeated exact seal refusals at 20:05 MSK.
    # Require the immutable original journal, same boot, process and invocation.
    rows = _journal("--unit="+BACKEND, "_SYSTEMD_INVOCATION_ID="+invocation,
                    "--since=@1797095104", "--until=@1797095110")
    _require(any(row.get("_PID") == str(PID) and row.get("_BOOT_ID") == boot
                 and row.get("_SYSTEMD_UNIT") == BACKEND
                 and row.get("_SYSTEMD_INVOCATION_ID") == invocation
                 and int(row["__REALTIME_TIMESTAMP"]) // 1000000 >= observed
                 and SEAL_MESSAGE in str(row.get("MESSAGE", "")).splitlines()
                 for row in rows), "exact_seal_evidence_missing")


def _prove_epoch(conn, db):
    import sqlite3
    from terminal.persistence.sqlite_store import SQLiteStore
    from terminal.domain.models import TradingAccountId

    _assert_legacy_paper_quiescence(conn)
    conn.row_factory = sqlite3.Row
    store = SQLiteStore(conn, db, 1000)
    account = TradingAccountId("paper")
    robot = store.get_robot_runtime_state(account)
    scanner = store.get_scanner_runtime_state(account)
    auto = store.get_robot_autopilot_state(account)
    actual = ((robot.mode, robot.recovery_status, robot.reason, robot.version, robot.updated_at_ms),
              (scanner.mode, scanner.reason, scanner.version, scanner.updated_at_ms),
              (auto.mode, auto.reason, auto.version, auto.updated_at_ms))
    _require(actual == STATES and not store.load_active_robot_candidate_states(account),
             "durable_STOP_epoch_or_candidate_changed")


def _telegram_state(root, owner, uid):
    fields = _unit(root, TELEGRAM_UNIT, uid)
    if fields.get("ActiveState") in ("inactive", "failed"):
        _systemd_state(TELEGRAM_UNIT, trusted_uid=uid)
        _assert_no_ports((8766,))
        return ABSENT
    _require(fields.get("ActiveState") == "active" and fields.get("MainPID") == str(TG_PID)
             and owner._probe_telegram() == PRESENT, "Telegram_owner_unproven")
    return PRESENT


def _wait_exact_exit(unit, pid, port, uid, *, clock=time.monotonic,
                     sleep=time.sleep, pid_exists=lambda pid: Path(f"/proc/{pid}").exists()):
    """PID exit can precede systemd's terminal state; poll read-only, never signal."""
    deadline = clock() + 30
    while True:
        if not pid_exists(pid):
            try:
                _systemd_state(unit, trusted_uid=uid)
            except ResumeBlocked as exc:
                if str(exc) != "PAPER_unit_not_stopped":
                    raise
                fields = _fields(unit, "ActiveState,MainPID")
                _require(fields.get("MainPID") in ("0", str(pid))
                         and fields.get("ActiveState") in ("active", "deactivating", "inactive", "failed"),
                         "replacement_or_unknown_unit:"+unit)
            else:
                _assert_no_ports((port,))
                return
        remaining = deadline - clock()
        _require(remaining > 0, "unit_exit_unproven_no_retry:"+unit)
        sleep(min(0.25, remaining))


def _wait_backend_exit(uid):
    _wait_exact_exit(BACKEND, PID, 8765, uid)


def _finish_telegram(root, owner, uid):
    # Requires=Backend can already be stopping this unit. Never issue a POST
    # to a transitioning or replaced process; wait only for that known exit.
    deadline = time.monotonic() + 30
    while _fields(TELEGRAM_UNIT, "ActiveState").get("ActiveState") == "deactivating":
        _require(time.monotonic() < deadline, "Telegram_exit_unproven_no_retry")
        time.sleep(0.25)
    if _telegram_state(root, owner, uid) == PRESENT:
        owner._shutdown(owner._telegram + "/shutdown", owner._telegram + "/health",
                        "Telegram monitoring", TELEGRAM, "telegram")
    _wait_exact_exit(TELEGRAM_UNIT, TG_PID, 8766, uid)


def _prove_stopped(root, db, uid):
    from tools.vps_release_resume import check_resume
    _require(check_resume(OLD, root=root).startswith("RESUME_READY:"), "stopped_host_unproven")
    with _frozen_snapshot(db) as conn:
        _prove_epoch(conn, db)
    for unit in (BACKEND, TELEGRAM_UNIT, START_UNIT):
        _systemd_state(unit, trusted_uid=uid)
    _assert_no_ports((8765, 8766))


def seal(directory, target, *, stage, root, env_file, uid, allow_interrupted=False):
    """Continue only from the verified target coordinator and exact prior STOP."""
    from tools.vps_release_identity import create_manifest, verify_release

    _require(os.geteuid() == uid == 0 and _valid_target(target)
             and Path(__file__).resolve().parents[1] == stage.resolve(),
             "operator_or_target_stage_unproven")
    marker = _original(directory, uid)
    _require(not (directory / target).exists() and not (directory / target).is_symlink(),
             "successor_transaction_exists")
    _require(verify_release(root) == OLD and create_manifest(stage, target)["build_sha"] == target,
             "release_identity_unproven")
    _run("git", "-C", str(stage), "merge-base", "--is-ancestor", PRIOR, target)
    env = _environment(env_file)
    db = _database_path(root, env)
    _require(db.is_file() and not db.is_symlink(), "database_unproven")
    boot, observed = _prove_failure(marker)
    attempt = _attempt_for_successor(directory, target, uid)
    interrupted = attempt == INTERRUPTED_TARGET and target != INTERRUPTED_TARGET
    if interrupted:
        _require(allow_interrupted, "interrupted_handoff_requires_pinned_EDITOR_ONLY")
    if _receipt(directory, "proven", target, uid):
        _require(attempt is not None, "missing_attempt_receipt")
        _prove_stopped(root, db, uid)
        return
    if interrupted:
        # The new exact release must contain the entire attempted package.
        # This branch can only prove the already completed physical transition;
        # it cannot reach any signal, HTTP shutdown, or canonical STOP.
        _run("git", "-C", str(stage), "merge-base", "--is-ancestor", INTERRUPTED_TARGET, target)
        _prove_interrupted_handoff(directory, root, db, boot, uid)
        _original(directory, uid)
        _record(directory, "proven", target)
        return
    _require(attempt is None, "prior_handoff_attempt_no_replay")
    owner = RuntimeShutdown(root=root, env=env)
    _require(owner._backend == "http://127.0.0.1:8765"
             and owner._telegram == "http://127.0.0.1:8766", "runtime_endpoint_changed")
    _systemd_state(START_UNIT, trusted_uid=uid)
    _telegram_state(root, owner, uid)
    _attest_backend(root, db, boot, observed, uid)
    with _frozen_snapshot(db) as conn:
        _prove_epoch(conn, db)
        # No HTTP or foreign writer I/O under the barrier. Recheck exact
        # process and listener, then durably fence the single pinned signal.
        _require(_service_pid() == PID and _process_start_token(PID) == START
                 and _has_exact_local_listener(PID), "backend_changed_before_handoff")
        _original(directory, uid)
        _record(directory, "attempt", target)
        _send_exact_sigint(PID, START)
    _wait_backend_exit(uid)
    _finish_telegram(root, owner, uid)
    _prove_stopped(root, db, uid)
    _original(directory, uid)
    _record(directory, "proven", target)


def successor_entitled(directory, target, old, *, uid):
    if old != OLD or not _valid_target(target):
        return False
    try:
        _original(directory, uid)
        if not (_attempt_for_successor(directory, target, uid) is not None
                and _receipt(directory, "proven", target, uid)):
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
    if prior != PRIOR:
        return False
    try:
        target = _trusted_file(_path(directory, "proven"), uid).decode("ascii").rstrip("\n").rsplit(":", 1)[-1]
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
