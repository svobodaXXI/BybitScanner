"""Single owner command for safe PAPER maintenance on an already running VPS.

No direct database writes, no process kills, no LIVE operations. A blocked stop
does not advance to git or systemd: protection stays with the current backend.
"""
from __future__ import annotations

import argparse
import json
import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from decimal import Decimal
from contextlib import contextmanager

from tools.stop_robot_runtime import RuntimeShutdown, ShutdownResult, SCOPE_ALL, _environment


def _durable_editor_freeze(root: Path, env_file: Path | None) -> str:
    """Prove admission freeze from the existing PAPER SQLite, without writing it."""
    import sqlite3
    from tools.runtime_intent import expected_database_identity
    from tools.stop_robot_runtime import _database_path

    env = _environment(env_file)
    path = _database_path(root, env)
    if not path.is_file() or path.is_symlink():
        raise ValueError("PAPER_database_missing_or_symlink")
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("PAPER_database_integrity_unproven")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("PAPER_database_foreign_key_conflict")
        scanner = conn.execute(
            "SELECT mode FROM scanner_runtime_state WHERE trading_account_id='paper'"
        ).fetchone()
        autopilot = conn.execute(
            "SELECT mode FROM robot_autopilot_state WHERE trading_account_id='paper'"
        ).fetchone()
    if scanner != ("SCANNER_STOPPED",) or autopilot != ("OFF",):
        raise ValueError("EDITOR_ONLY_requires_durable_Scanner_STOPPED_and_Autopilot_OFF")
    return expected_database_identity(root, env)


def _editor_backend_ready(target: str, database_identity: str) -> bool:
    """Prove the running backend's exact release and frozen trading admission."""
    from tools.runtime_intent import http_get

    try:
        health = http_get("http://127.0.0.1:8765/api/health", 3)
        scanner = http_get("http://127.0.0.1:8765/api/scanner/status", 3)
        autopilot = http_get("http://127.0.0.1:8765/api/robot/autopilot", 3)
        if not all(x.status == 200 for x in (health, scanner, autopilot)):
            return False
        h, s, a = (x.json() for x in (health, scanner, autopilot))
        return (
            isinstance(h, dict) and h.get("ok") is True
            and h.get("component") == "paper_backend"
            and h.get("mode") == "paper"
            and h.get("paper_live_safe") is True
            and h.get("build_sha") == target
            and h.get("database_identity") == database_identity
            and isinstance(s, dict) and s.get("ok") is True
            and s.get("mode") == "SCANNER_STOPPED"
            and isinstance(a, dict) and a.get("ok") is True
            and a.get("trading_account_id") == {"value": "paper"}
            and a.get("mode") == "OFF"
        )
    except Exception:
        return False


def _editor_telegram_status(database_identity: str) -> str:
    """Distinguish a known same-DB non-ready worker from unknown identity.

    This is a health observation, not process ownership or delivery proof.
    A transport failure must not be reported as a successful Telegram check.
    """
    from tools.runtime_intent import http_get

    try:
        response = http_get("http://127.0.0.1:8766/health", 3)
        body = response.json()
        if (not isinstance(body, dict)
                or body.get("component") != "telegram_monitoring"
                or not isinstance(database_identity, str)
                or not database_identity
                or body.get("database_identity") != database_identity):
            return "UNPROVEN"
        if response.status == 200 and body.get("status") == "ready":
            return "READY"
        if response.status == 503 and body.get("status") == "not_ready":
            return "NOT_READY"
    except Exception:
        pass
    return "UNPROVEN"


def _editor_telegram_ready(database_identity: str) -> bool:
    return _editor_telegram_status(database_identity) == "READY"


def _editor_runtime_ready(target: str, database_identity: str) -> bool:
    return (_editor_backend_ready(target, database_identity)
            and _editor_telegram_ready(database_identity))


def _telegram_degraded_owner(root: Path, database_identity: str) -> bool:
    """Prove the installed, single local worker even when its polling is down.

    Only an exact same-DB 503 qualifies. An absent, foreign, malformed,
    ambiguous or unreachable worker is not an independently proven owner.
    No start/restart or external API call is performed here.
    """
    from tools.vps_release_resume import UNIT_DIR, _verify_reviewed_dropins

    unit = "bybitscanner-telegram.service"

    def state() -> dict:
        reply = subprocess.run(
            ["systemctl", "show", unit, "--no-pager",
             "--property=LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths,InvocationID"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if reply.returncode != 0:
            raise ValueError("telegram_systemd_unproven")
        fields = {}
        for line in reply.stdout.splitlines():
            key, sep, value = line.partition("=")
            if not sep or key in fields:
                raise ValueError("telegram_systemd_ambiguous")
            fields[key] = value
        return fields

    try:
        before = state()
        pid = before.get("MainPID", "")
        installed = UNIT_DIR / unit
        if (before.get("LoadState") != "loaded"
                or before.get("ActiveState") != "active"
                or before.get("SubState") != "running"
                or not pid.isascii() or not pid.isdecimal() or int(pid) <= 0
                or re.fullmatch(r"[0-9a-f]{32}", before.get("InvocationID", "")) is None
                or before.get("FragmentPath") != str(installed)
                or installed.is_symlink() or not installed.is_file()
                or installed.read_bytes() != (root / "deploy/systemd" / unit).read_bytes()):
            return False
        _verify_reviewed_dropins(unit, before.get("DropInPaths", ""))
        process = Path("/proc") / pid
        if (process.joinpath("cwd").resolve(strict=True) != root.resolve(strict=True)
                or process.joinpath("cmdline").read_bytes().split(b"\0")[:-1]
                != [os.fsencode(root / "venv/bin/python"),
                    os.fsencode(root / "telegram_monitoring.py")]):
            return False
        listeners = subprocess.run(
            ["ss", "-H", "-ltnp", "sport = :8766"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        lines = listeners.stdout.strip().splitlines()
        if (listeners.returncode != 0 or len(lines) != 1
                or len(lines[0].split()) < 6
                or lines[0].split()[3] != "127.0.0.1:8766"
                or re.findall(r"pid=(\d+)", lines[0]) != [pid]):
            return False
        return (_editor_telegram_status(database_identity) == "NOT_READY"
                and state() == before)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False


_CORE_FROZEN = "READY: PAPER_CORE_FROZEN; TELEGRAM_NOT_READY"
_CORE_RUNNING = "READY: PAPER_CORE_RUNNING; TELEGRAM_NOT_READY"


def _editor_core_frozen(target: str, identity: str, *, root: Path,
                        env_file: Path | None) -> bool:
    """Ordinary owner update only: no incident reconciliation on a 503."""
    return (_editor_backend_ready(target, identity)
            and _editor_robot_state(root, env_file) == ("ROBOT_STOPPED", "ROBOT_STOPPED")
            and _paper_start_quiescent(root, env_file)
            and _telegram_degraded_owner(root, identity))


def _resume_missing_telegram(
    target: str, database_identity: str, *, root: Path, runner, probe,
) -> str:
    """A partial successful resume only needs its proven-absent Telegram worker."""
    from tools.legacy_runtime_process import LegacyOwnerUnproven, probe_listener_pids
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
    from tools.vps_release_resume import ResumeBlocked, UNIT_DIR, _systemd_state

    unit = "bybitscanner-telegram.service"
    try:
        if verify_release(root) != target:
            raise ResumeBlocked("installed_release_differs")
        installed = UNIT_DIR / unit
        source = root / "deploy/systemd" / unit
        if (installed.is_symlink() or not installed.is_file()
                or installed.read_bytes() != source.read_bytes()):
            raise ResumeBlocked("telegram_unit_mismatch")
        state = _systemd_state(unit)
        if (isinstance(state, dict) and state.get("ActiveState") == "active"
                and str(state.get("MainPID", "0")).isdigit()
                and int(state["MainPID"]) > 0):
            # Backend and exact release are already proven. An active 503
            # Telegram worker must never be restarted just to fix an external
            # Cloudflare/Vercel or machine-local credential blocker.
            # Only the worker's live state is proven here. Do not guess a
            # cause from an unrelated config.py or turn VPS install identity
            # into a prerequisite for an independent Cloudflare upload.
            return ("BLOCKED: Telegram_running_not_ready:"
                    "worker_active_health_unproven; no STOP, restart or deployment")
        if (not isinstance(state, dict)
                or state.get("ActiveState") not in ("inactive", "failed")
                or str(state.get("MainPID")) != "0"):
            raise ResumeBlocked("telegram_unit_not_stopped")
        if probe_listener_pids("127.0.0.1", 8766):
            raise ResumeBlocked("telegram_listener_not_absent")
    except (ResumeBlocked, ReleaseIdentityBlocked, LegacyOwnerUnproven, OSError):
        return "BLOCKED: Telegram_owner_or_release_not_proven; no start attempted"
    try:
        result = runner(
            [*PREFIX, "systemctl", "start", unit],
            cwd=root, capture_output=True, text=True, timeout=180, check=False,
        )
        if result.returncode != 0:
            return "BLOCKED: Telegram_start_failed_or_unknown; no retry"
    except (OSError, subprocess.TimeoutExpired):
        return "BLOCKED: Telegram_start_outcome_unknown; no retry"
    if not probe(target, database_identity):
        return "BLOCKED: EDITOR_ONLY_postconditions_unproven; Backend preserved"
    return "READY: Telegram recovered in EDITOR_ONLY; Backend not restarted"


def resume_installed_release(
    target: str, *, root: Path, env_file: Path | None,
    runner=subprocess.run, resume_proof=None, freeze_proof=None,
    runtime_ready=None, readiness_wait_seconds: float = 8.0,
    clock=time.monotonic, sleep=time.sleep,
    allow_degraded_telegram: bool = False,
) -> str:
    """Resume a VERIFIED, already-installed Gitless release without STOP/deploy.

    An active-but-unreachable Backend cannot pass the stopped/listener proof.
    Each service start is attempted once; on unknown outcome, the next run
    must independently re-observe readiness, not re-send STOP or SIGINT.
    This is not an installer, and never starts Scanner or PAPER_AUTO.
    """
    from tools.vps_release_resume import ResumeBlocked, check_resume

    if len(target) != 40 or any(c not in "0123456789abcdef" for c in target):
        return "BLOCKED: invalid_approved_target"
    try:
        identity = (freeze_proof or _durable_editor_freeze)(root, env_file)
        if not isinstance(identity, str) or len(identity) != 64:
            return "BLOCKED: PAPER_database_identity_unproven"
    except (OSError, ValueError, sqlite3.Error) as exc:
        return "BLOCKED: editor_only_freeze_unproven:" + type(exc).__name__
    probe = runtime_ready or _editor_runtime_ready
    if probe(target, identity):
        from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
        if resume_proof is None:
            try:
                if verify_release(root) != target:
                    return "BLOCKED: installed_release_content_changed"
            except (ReleaseIdentityBlocked, OSError):
                return "BLOCKED: installed_release_content_unproven"
        return "READY: exact installed PAPER release, Telegram and EDITOR_ONLY already proven; no mutation"
    def degraded() -> bool:
        if not allow_degraded_telegram or runtime_ready is not None:
            return False
        from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
        try:
            return (verify_release(root) == target
                    and _editor_core_frozen(target, identity, root=root, env_file=env_file))
        except (ReleaseIdentityBlocked, OSError, ValueError, sqlite3.Error):
            return False

    if degraded():
        return _CORE_FROZEN
    # If the backend was started before a transport failure, do not restart
    # it or re-run STOP. Recover only a proven-absent worker, one time.
    if runtime_ready is None and _editor_backend_ready(target, identity):
        return _resume_missing_telegram(
            target, identity, root=root, runner=runner, probe=probe,
        )
    try:
        receipt = (resume_proof or check_resume)(target, root=root)
        if not isinstance(receipt, str) or not receipt.startswith("RESUME_READY:"):
            raise ResumeBlocked("installed_release_resume_unproven")
    except (ResumeBlocked, OSError, ValueError) as exc:
        return "BLOCKED: installed_release_not_stopped_and_verified:" + type(exc).__name__

    def command(*argv: str) -> bool:
        try:
            answer = runner(list(argv), cwd=root, capture_output=True, text=True,
                            timeout=180, check=False)
            if argv[-1] == "tools.vps_systemd_unit_prepare" and answer.returncode == 0:
                # Preserve only a fixed diagnostic observation, not child stdout.
                prefix = "DIAGNOSTIC_PIN_CONTINUITY="
                allowed = {"ADVANCED", "UNCHANGED", "SKIPPED_DISABLED",
                           "SKIPPED_UNCONFIGURED", "BLOCKED"}
                values = [line[len(prefix):] for line in
                          (getattr(answer, "stdout", "") or "").splitlines()
                          if line.startswith(prefix)]
                value = values[0] if len(values) == 1 and values[0] in allowed else "UNPROVEN"
                print(prefix + value, flush=True)
            return answer.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    if not command(*PREFIX, str(root / "venv/bin/python"), "-m",
                   "tools.vps_systemd_unit_prepare"):
        return "BLOCKED: unit_prepare_failed_or_unknown; no service started"
    if not command(*PREFIX, "systemctl", "start", "bybitscanner-paper-backend.service"):
        return "BLOCKED: backend_start_failed_or_unknown; do not retry before observing owner"
    if not command(*PREFIX, "systemctl", "start", "bybitscanner-telegram.service"):
        return "BLOCKED: telegram_start_failed_or_unknown; Backend preserved, no trade ingress requested"
    # Both starts returned, but HTTP health may still be warming up. Never
    # repeat a start or STOP just because the first read was too early.
    deadline = clock() + max(0, readiness_wait_seconds)
    while not probe(target, identity):
        remaining = deadline - clock()
        if remaining <= 0:
            if degraded():
                return _CORE_FROZEN
            return "BLOCKED: EDITOR_ONLY_postconditions_unproven; no Scanner or PAPER_AUTO requested"
        sleep(min(0.5, remaining))
    return "READY: exact installed PAPER release, Telegram and EDITOR_ONLY proven; no Scanner/PAPER_AUTO start"


REPO = Path("/opt/BybitScanner")
SERVICE = "bybitscanner-paper-start.service"
PREFIX = ("sudo", "-n")





def _proven_one_flat_successor(
    journal_root: Path, prior: str, target: str, *,
    uid: int, root: Path, require_ready: bool,
) -> bool:
    """Bind a failed STOP to one independently attested successor release."""
    from tools.paper_stopped_approved_recovery import (
        PartialStopBlocked, _one_flat_path, _one_flat_receipt, _one_flat_snapshot,
    )
    from tools.vps_gitless_release_activate import ActivationBlocked
    from tools.paper_interrupted_stop_recovery import _trusted_journal
    from tools.vps_gitless_release_activate import _manifest, _trusted_file
    from tools.vps_release_identity import verify_release

    try:
        _trusted_journal(journal_root, uid)
        if (len(prior) != 40 or len(target) != 40
                or any(ch not in "0123456789abcdef" for ch in prior + target)
                or prior == target
                or (journal_root / prior).exists()
                or (journal_root / (".stop-confirmed-" + prior)).exists()
                or _trusted_file(journal_root / (".stop-invoked-" + prior), uid)
                != b"STOP_INVOKED; not install authorization\\n"):
            return False
        handoff = _trusted_file(
            _one_flat_path(journal_root, prior, "handoff-proven"), uid,
        )
        if (len(handoff) != 41 or not handoff.endswith(b"\n")
                or any(c not in b"0123456789abcdef" for c in handoff[:-1])):
            return False
        original = handoff[:-1].decode("ascii")
        if original != target:
            if _trusted_file(
                _one_flat_path(journal_root, prior, "retarget"), uid,
            ) != (original + "\n" + target + "\n").encode("ascii"):
                return False
        elif (_one_flat_path(journal_root, prior, "retarget").exists()
              or _one_flat_path(journal_root, prior, "retarget").is_symlink()):
            return False
        if not all(_one_flat_receipt(
            journal_root, prior, phase, original, uid=uid,
        ) for phase in ("handoff-attempt", "backend-exited", "handoff-proven")):
            return False
        snapshot = _one_flat_snapshot(journal_root, prior, uid=uid)
        old_sha = snapshot["backend"].get("build_sha")
        if (not isinstance(old_sha, str) or len(old_sha) != 40
                or any(ch not in "0123456789abcdef" for ch in old_sha)
                or old_sha == target):
            return False
        journal = journal_root / target
        if (not journal.is_dir() or journal.is_symlink()
                or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077):
            return False
        old = _manifest(_trusted_file(journal / "old.json", uid))
        new = _manifest(_trusted_file(journal / "target.json", uid))
        _trusted_file(journal / "units.json", uid)
        if old["build_sha"] != old_sha or new["build_sha"] != target:
            return False
        if require_ready:
            done = journal / "editor-ready"
            return done.is_file() and not done.is_symlink() and (
                _trusted_file(done, uid) == target.encode("ascii")
            )
        return verify_release(root) == target
    except (OSError, ValueError, TypeError, KeyError, IndexError,
            sqlite3.Error, UnicodeError, ActivationBlocked, PartialStopBlocked):
        return False



def _proven_stopped_backend_handoff_to(
    journal_root: Path, target: str, *, uid: int,
) -> bool:
    """Attest the new one-shot handoff before sealing EDITOR_ONLY.

    This is *not* a canonical STOP receipt. The Backend must already have
    exited under the separately authorized pinned signal and the protected
    installer must have committed the verified target release.
    """
    from tools.paper_stopped_approved_recovery import (
        OLD_BACKEND, PRIOR_TARGET, PartialStopBlocked, _receipt,
    )
    from tools.paper_interrupted_stop_recovery import RecoveryBlocked, _trusted_journal
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, _manifest, _trusted_file,
    )
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
    # The same protected installer can be reached by the generic Flat/OPEN
    # one-shot continuation, but never by a second canonical STOP.
    for marker in journal_root.glob(".one-flat-handoff-handoff-proven-*"):
        prior = marker.name.removeprefix(".one-flat-handoff-handoff-proven-")
        if _proven_one_flat_successor(
            journal_root, prior, target, uid=uid, root=REPO, require_ready=False,
        ):
            return True
    try:
        _trusted_journal(journal_root, uid)
        if (verify_release(REPO) != target
                or (journal_root / PRIOR_TARGET).exists()
                or (journal_root / (".stop-confirmed-" + PRIOR_TARGET)).exists()
                or _trusted_file(journal_root / (".stop-invoked-" + PRIOR_TARGET), uid)
                != b"STOP_INVOKED; not install authorization\\n"):
            return False
        journal = journal_root / target
        if (not journal.is_dir() or journal.is_symlink()
                or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077):
            return False
        old = _manifest(_trusted_file(journal / "old.json", uid))
        new = _manifest(_trusted_file(journal / "target.json", uid))
        _trusted_file(journal / "units.json", uid)
        return (
            old["build_sha"] == OLD_BACKEND and new["build_sha"] == target
            and target not in (PRIOR_TARGET, OLD_BACKEND)
            and all(_receipt(journal_root, phase, uid, target=target)
                    for phase in ("handoff-attempt", "backend-exited", "handoff-proven"))
        )
    except (ActivationBlocked, PartialStopBlocked, RecoveryBlocked, ReleaseIdentityBlocked,
            OSError, ValueError, TypeError, KeyError):
        return False


def _ordinary_core_frozen_receipt(journal_root: Path, target: str, *, uid: int,
                                  record: bool = False) -> bool:
    """A distinct completion receipt for an ordinary, confirmed STOP/install.

    It never stands in for editor-ready in an exceptional recovery. Historical
    verification attests a sealed transaction, not current runtime readiness.
    """
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, _manifest, _sync_directory, _trusted_file,
    )

    journal = journal_root / target
    receipt = journal / "paper-core-frozen"
    if not record and not receipt.exists() and not receipt.is_symlink():
        return False
    if (re.fullmatch(r"[0-9a-f]{40}", target) is None
            or not journal.is_dir() or journal.is_symlink()
            or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077):
        raise ActivationBlocked("untrusted_core_completion_transaction")
    old = _manifest(_trusted_file(journal / "old.json", uid))
    installed = _manifest(_trusted_file(journal / "target.json", uid))
    _trusted_file(journal / "units.json", uid)
    from tools.paper_late_telegram_stop_recovery import successor_entitled
    from tools.paper_sealed_backend_recovery import successor_entitled as sealed_entitled
    if (installed["build_sha"] != target or old["build_sha"] == target
            or not (successor_entitled(journal_root, target, old["build_sha"], uid=uid)
                    or sealed_entitled(journal_root, target, old["build_sha"], uid=uid)
                    or any(
                        record is not None and record["old_sha"] == old["build_sha"]
                        for record in (
                            _interrupted_stop_successor_transaction(
                                journal_root, marker.name.removeprefix(".stop-invoked-"),
                                uid=uid, target=target,
                            )
                            for marker in journal_root.glob(".stop-invoked-*")
                        )
                    )
                    or _confirmed_stop_receipt(
                        journal_root, target, old["build_sha"], uid=uid))):
        raise ActivationBlocked("core_completion_requires_proven_stop_or_exact_continuation")
    payload = ("PAPER_CORE_FROZEN_TELEGRAM_NOT_READY:" + target + "\n").encode("ascii")
    if receipt.exists() or receipt.is_symlink():
        if _trusted_file(receipt, uid) != payload:
            raise ActivationBlocked("core_completion_receipt_mismatch")
        return True
    if not record:
        return False
    fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(journal)
    return True


def _late_telegram_successor(journal_root: Path, target: str, *, uid: int) -> bool:
    from tools.paper_late_telegram_stop_recovery import OLD, successor_entitled
    return successor_entitled(journal_root, target, OLD, uid=uid)


def _sealed_backend_successor(journal_root: Path, target: str, *, uid: int) -> bool:
    from tools.paper_sealed_backend_recovery import OLD, successor_entitled
    return successor_entitled(journal_root, target, OLD, uid=uid)


def _complete_stop_intent(journal_root: Path, target: str, *, uid: int) -> None:
    """Record post-resume success only; never grant STOP or install authority."""
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, _sync_directory, _trusted_file,
    )
    marker = journal_root / (".stop-invoked-" + target)
    journal = journal_root / target
    if not journal.exists():
        return  # No protected installer transaction to attest.
    if marker.exists() or marker.is_symlink():
        _trusted_file(marker, uid)
    elif _proven_stopped_backend_handoff_to(journal_root, target, uid=uid):
        pass  # A distinct, sealed one-shot handoff; no canonical STOP receipt.
    elif _late_telegram_successor(journal_root, target, uid=uid):
        pass  # The failed canonical STOP remains unconfirmed.
    elif _sealed_backend_successor(journal_root, target, uid=uid):
        pass  # Separate exact sealed-backend continuation; no STOP receipt.
    elif any(
        _interrupted_stop_successor_proven(
            journal_root, marker.name.removeprefix(".stop-invoked-"),
            root=REPO, uid=uid, target=target, require_ready=False,
        )
        for marker in journal_root.glob(".stop-invoked-*")
    ):
        pass  # Separate interrupted STOP proof, not a forged canonical receipt.
    elif any(
        _unsealed_paused_successor_proven(
            journal_root, marker.name.removeprefix(".stop-invoked-"),
            root=REPO, uid=uid, target=target, require_ready=False,
        )
        for marker in journal_root.glob(".stop-invoked-*")
    ):
        pass  # Separate proven continuation, never old STOP success.
    else:
        # An exceptional prior-target handoff can install the pinned release
        # without a same-target ordinary STOP marker. Only its *own* protected
        # transaction and proved installed bytes may close EDITOR_ONLY; an
        # arbitrary journal/READY string cannot mint a trading entitlement.
        from tools.paper_interrupted_stop_recovery import (
            PRIOR_TARGET, RecoveryBlocked, _receipt, _trusted_journal,
        )
        # Only the known prior-target exceptional STOP has a protected
        # alternate handoff. Legacy ordinary resumptions without either
        # marker keep their former no-receipt behavior.
        if not (journal_root / (".stop-invoked-" + PRIOR_TARGET)).exists():
            return
        from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
        from tools.vps_gitless_release_activate import _manifest
        try:
            _trusted_journal(journal_root, uid)
            original = _manifest(_trusted_file(journal / "old.json", uid))
            pinned = _manifest(_trusted_file(journal / "target.json", uid))
            _trusted_file(journal / "units.json", uid)
            prior_stop = _trusted_file(journal_root / (".stop-invoked-" + PRIOR_TARGET), uid)
            if (pinned["build_sha"] != target
                    or original["build_sha"] == target
                    or prior_stop != b"STOP_INVOKED; not install authorization\\n"
                    or not _receipt(journal_root, "handoff-proven", uid, target=target)
                    or not _receipt(journal_root, "backend-exited", uid, target=target)
                    or verify_release(REPO) != target):
                raise ActivationBlocked("exceptional_editor_receipt_proof_unproven")
        except (RecoveryBlocked, ReleaseIdentityBlocked, OSError, ValueError) as exc:
            raise ActivationBlocked("exceptional_editor_receipt_proof_unproven") from exc
    if (not journal.is_dir() or journal.is_symlink()
            or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077):
        raise ActivationBlocked("untrusted_completed_release_transaction")
    done = journal / "editor-ready"
    if done.exists():
        if _trusted_file(done, uid) != target.encode("ascii"):
            raise ActivationBlocked("completed_release_receipt_mismatch")
        return
    fd = os.open(done, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(target.encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(journal)


_NATURAL_DRAIN_REFUSAL = (
    "STOP BLOCKED: Robot PAUSED with OPEN trade: natural drain incomplete; "
    "backend retained for STOP/TAKE protection"
)
_KNOWN_DRAIN_ALLOWED_STEPS = frozenset((
    "autopilot:off", "scanner:stop", "robot:reconcile", "robot:pause",
))


def _known_drain_path(journal_root: Path, target: str, phase: str) -> Path:
    return journal_root / (".known-natural-drain-" + phase + "-" + target)


def _known_drain_payload(old_sha: str, target: str, phase: str) -> bytes:
    return (f"KNOWN_NATURAL_DRAIN:{phase}:{old_sha}:{target}" + chr(10)).encode("ascii")


def _known_drain_receipt(
    journal_root: Path, target: str, old_sha: str, *, phase: str, uid: int,
) -> bool:
    """Verify protected evidence; a missing receipt is not proof of refusal."""
    from tools.vps_gitless_release_activate import _trusted_file
    path = _known_drain_path(journal_root, target, phase)
    if not path.exists() and not path.is_symlink():
        return False
    if _trusted_file(path, uid) != _known_drain_payload(old_sha, target, phase):
        raise ValueError("known_natural_drain_receipt_mismatch")
    return True


def _write_known_drain_receipt(
    journal_root: Path, target: str, old_sha: str, *, phase: str, uid: int,
) -> None:
    """One protected, lock-serialized phase transition; no overwrite/retry."""
    from tools.vps_gitless_release_activate import _trusted_file, _sync_directory
    if phase not in ("deferred", "continuation-invoked", "completed"):
        raise ValueError("invalid_natural_drain_phase")
    if (not journal_root.is_dir() or journal_root.is_symlink()
            or journal_root.stat().st_uid != uid
            or journal_root.stat().st_mode & 0o077):
        raise ValueError("untrusted_natural_drain_journal")
    if _trusted_file(journal_root / (".stop-invoked-" + target), uid) != (
        b"STOP_INVOKED; not install authorization\\n"
    ):
        raise ValueError("original_stop_intent_unproven")
    confirmed = journal_root / (".stop-confirmed-" + target)
    if confirmed.exists() or confirmed.is_symlink():
        raise ValueError("original_stop_already_confirmed")
    fd = os.open(journal_root / ".release.lock", os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock:
        meta = os.fstat(lock.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid
                or meta.st_mode & 0o077):
            raise ValueError("untrusted_release_lock")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        prerequisite = (
            "deferred" if phase == "continuation-invoked"
            else "continuation-invoked" if phase == "completed" else None
        )
        if prerequisite and not _known_drain_receipt(
            journal_root, target, old_sha, phase=prerequisite, uid=uid,
        ):
            raise ValueError("known_natural_drain_phase_proof_missing")
        path = _known_drain_path(journal_root, target, phase)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(_known_drain_payload(old_sha, target, phase))
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(journal_root)


def _known_natural_drain_failure(result: object) -> bool:
    """Only the exact returned, non-ambiguous PAUSED drain refusal can resume."""
    return (
        isinstance(result, ShutdownResult)
        and result.scope == SCOPE_ALL and result.ok is False
        and result.runtime_stopped is False
        and result.message == _NATURAL_DRAIN_REFUSAL
        and isinstance(result.steps, tuple)
        and all(step in _KNOWN_DRAIN_ALLOWED_STEPS for step in result.steps)
    )


def _interrupted_stop_receipt_path(journal: Path, interrupted: str, phase: str) -> Path:
    return journal / (".interrupted-stop-" + phase + "-" + interrupted)


def _interrupted_stop_receipt(
    journal: Path, interrupted: str, phase: str, *, uid: int,
) -> dict | None:
    """Read one canonical resume receipt; malformed evidence never degrades to absent."""
    from tools.vps_gitless_release_activate import _trusted_file
    path = _interrupted_stop_receipt_path(journal, interrupted, phase)
    if not path.exists() and not path.is_symlink():
        return None
    raw = _trusted_file(path, uid)
    try:
        record = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("interrupted_stop_receipt_invalid") from exc
    fields = {
        "schema", "phase", "old_sha", "interrupted_target_sha", "target_sha",
        "request_id", "process_instance_id", "runtime_epoch",
    }
    epoch = record.get("runtime_epoch") if isinstance(record, dict) else None
    if (not isinstance(record, dict) or set(record) != fields or record.get("schema") != 1
            or record.get("phase") != phase
            or record.get("interrupted_target_sha") != interrupted
            or any(not isinstance(record.get(name), str) or not record[name]
                   for name in ("old_sha", "interrupted_target_sha", "target_sha",
                                "request_id", "process_instance_id"))
            or re.fullmatch(r"[0-9a-f]{40}", record["old_sha"]) is None
            or re.fullmatch(r"[0-9a-f]{40}", record["interrupted_target_sha"]) is None
            or re.fullmatch(r"[0-9a-f]{40}", record["target_sha"]) is None
            or re.fullmatch(r"[0-9a-f]{32}", record["request_id"]) is None
            or not isinstance(epoch, list) or len(epoch) != 5
            or epoch[:2] != ["ROBOT_STOPPED", "RECONCILIATION_REQUIRED"]
            or not isinstance(epoch[2], str) or not epoch[2]
            or type(epoch[3]) is not int or epoch[3] < 1
            or type(epoch[4]) is not int or epoch[4] < 0
            or raw != (json.dumps(record, sort_keys=True, separators=(",", ":"))
                       + "\n").encode("ascii")):
        raise ValueError("interrupted_stop_receipt_invalid")
    return record


def _write_interrupted_stop_receipt(
    journal: Path, identity: dict, phase: str, *, uid: int,
) -> None:
    """Fsync one epoch-bound resume phase under the existing release lock."""
    from tools.vps_gitless_release_activate import _sync_directory, _trusted_file
    interrupted = identity.get("interrupted_target_sha")
    if phase not in ("invoked", "completed") or not isinstance(interrupted, str):
        raise ValueError("invalid_interrupted_stop_phase")
    if (not journal.is_dir() or journal.is_symlink()
            or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077
            or _trusted_file(journal / (".stop-invoked-" + interrupted), uid)
            != b"STOP_INVOKED; not install authorization\\n"
            or (journal / (".stop-confirmed-" + interrupted)).exists()
            or (journal / interrupted).exists()):
        raise ValueError("interrupted_stop_journal_untrusted")
    record = dict(identity, schema=1, phase=phase)
    payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    lock_fd = os.open(journal / ".release.lock", os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(lock_fd, "rb") as lock:
        meta = os.fstat(lock.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid
                or meta.st_mode & 0o077):
            raise ValueError("untrusted_release_lock")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if phase == "completed":
            invoked = _interrupted_stop_receipt(journal, interrupted, "invoked", uid=uid)
            if invoked is None or {k: v for k, v in invoked.items() if k != "phase"} != {
                    k: v for k, v in record.items() if k != "phase"}:
                raise ValueError("interrupted_stop_invocation_missing")
        path = _interrupted_stop_receipt_path(journal, interrupted, phase)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(journal)


def _interrupted_stop_failure_invocation(
    request: str, action: str, target: str, origin: str, marker: Path,
    epoch: tuple, *, uid: int,
) -> bool:
    """Bind the canonical returned timeout to one failed owner invocation."""
    from terminal.application.robot_control import (
        _INTERRUPTED_STOP_SYNC_REASON, _INTERRUPTED_STOP_TIMEOUT_DETAIL,
    )
    if epoch[:3] != ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                     _INTERRUPTED_STOP_SYNC_REASON):
        return False
    return _returned_stop_failure_invocation(
        request, action, target, origin, marker, epoch,
        _INTERRUPTED_STOP_TIMEOUT_DETAIL, uid=uid,
    )


def _unsealed_shutdown_failure_invocation(
    request: str, action: str, target: str, origin: str, marker: Path,
    epoch: tuple, *, uid: int,
) -> bool:
    if epoch[:3] != ("ROBOT_STOPPED", "ROBOT_STOPPED", None):
        return False
    return _returned_stop_failure_invocation(
        request, action, target, origin, marker, epoch,
        "PAPER backend refused shutdown: runtime_shutdown_unavailable", uid=uid,
    )


def _returned_stop_failure_invocation(
    request: str, action: str, target: str, origin: str, marker: Path,
    epoch: tuple, detail: str, *, uid: int,
) -> bool:
    """Bind the exact returned refusal and durable epoch to one failed owner."""
    from tools import vps_owner_control as owner_control
    fields = owner_control._read_owner_fields(request)
    unit = owner_control.unit_name(request)
    expected = {
        "LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
        "Result": "exit-code", "ExecMainStatus": "2",
        "Description": "BybitScanner " + action + " " + target + " origin=" + origin,
    }
    invocation = fields.get("InvocationID", "")
    if (any(fields.get(key) != value for key, value in expected.items())
            or re.fullmatch(r"[0-9a-f]{32}", invocation) is None
            or invocation == "0" * 32):
        return False
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
        result = subprocess.run(
            ["journalctl", "--no-pager", "--quiet", "--output=json",
             "_SYSTEMD_UNIT=" + unit, "_SYSTEMD_INVOCATION_ID=" + invocation],
            capture_output=True, text=True, timeout=12, check=False,
        )
        if result.returncode != 0:
            return False
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        refusals = [row for row in rows if isinstance(row, dict)
                    and isinstance(row.get("MESSAGE"), str)
                    and row["MESSAGE"].startswith("BLOCKED:")]
        if len(refusals) != 1:
            return False
        row = refusals[0]
        observed_ms = int(row["__REALTIME_TIMESTAMP"]) // 1000
        invoked_ms = marker.stat().st_mtime_ns // 1000000
        expected_message = (
            "BLOCKED: canonical_PAPER_STOP_unproven: STOP BLOCKED: "
            + detail + "; no retry"
            if action == "stop" else
            "BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
            + detail + "; no retry, no deployment"
        )
        return (
            row["MESSAGE"] == expected_message
            and row.get("_UID") == str(uid)
            and row.get("_SYSTEMD_UNIT") == unit
            and row.get("_SYSTEMD_INVOCATION_ID") == invocation
            and row.get("_BOOT_ID") == boot
            and invoked_ms <= epoch[4] <= observed_ms <= invoked_ms + 300000
        )
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return False


def _failed_interrupted_stop_request(
    journal: Path, old_sha: str, target: str, epoch: tuple, *, uid: int,
    final_shutdown: bool = False, standalone: bool = False,
) -> str:
    """Prove the exact returned owner refusal; standalone IDs are not release SHAs."""
    if standalone and not final_shutdown:
        raise ValueError("standalone_requires_final_shutdown")
    from tools import vps_owner_control as owner_control
    from tools.vps_gitless_release_activate import _trusted_file

    marker = journal / (".stop-invoked-" + target)
    if (_trusted_file(marker, uid) != b"STOP_INVOKED; not install authorization\\n"
            or (journal / (".stop-confirmed-" + target)).exists()
            or (journal / (".stop-confirmed-" + target)).is_symlink()
            or (journal / target).exists() or (journal / target).is_symlink()
            or marker.stat().st_mode & 0o077):
        raise ValueError("interrupted_stop_original_intent_unproven")
    matches = []
    for path in journal.glob(".owner-request-*"):
        request = path.name.removeprefix(".owner-request-")
        if re.fullmatch(r"[0-9a-f]{32}", request) is None:
            raise ValueError("interrupted_stop_owner_request_untrusted")
        raw = _trusted_file(path, uid)
        try:
            record = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("interrupted_stop_owner_request_untrusted") from exc
        if (not isinstance(record, dict)
                or raw != (json.dumps(record, sort_keys=True, separators=(",", ":"))
                           + "\n").encode("ascii")):
            raise ValueError("interrupted_stop_owner_request_untrusted")
        fields = {"schema", "request_id", "action", "target_sha", "origin",
                  "expected_installed_sha"}
        ordinary = (set(record) == fields
                    and record["expected_installed_sha"] is None)
        staged = (set(record) == fields | {"staged_coordinator"}
                  and record["expected_installed_sha"] == old_sha
                  and record["staged_coordinator"] is True)
        if not ((ordinary if standalone else (ordinary or staged))
                and type(record.get("schema")) is int and record["schema"] == 1
                and record.get("request_id") == request
                and record.get("action") in (("stop",) if standalone else ("update", "update-and-start"))
                and record.get("target_sha") == (old_sha if standalone else target)
                and isinstance(record.get("origin"), str)
                and owner_control.ORIGIN.fullmatch(record["origin"])
                and not path.stat().st_mode & 0o077
                and path.stat().st_mtime_ns <= marker.stat().st_mtime_ns):
            continue
        # The ordinary request did not record its predecessor SHA. Never
        # synthesize that field: exact installed/running predecessor and
        # pre-STOP process continuity are independently re-proved by the caller.
        proof = (_unsealed_shutdown_failure_invocation if final_shutdown
                 else _interrupted_stop_failure_invocation)
        if proof(request, record["action"], record["target_sha"], record["origin"], marker, epoch, uid=uid):
            matches.append(request)
    if len(matches) != 1:
        raise ValueError("interrupted_stop_failed_owner_request_unproven")
    return matches[0]


def _interrupted_stop_epoch(db: Path) -> tuple | None:
    """Bind the exact timeout reason to the existing full FLAT proof."""
    from terminal.application.robot_control import _INTERRUPTED_STOP_SYNC_REASON
    epoch = _read_required_recovery_epoch(db)
    state = _active_required_flat_proof(db)
    if (epoch is None or state is None or epoch[:3] != state
            or epoch[:3] != ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                             _INTERRUPTED_STOP_SYNC_REASON)):
        return None
    return epoch


def _interrupted_stop_route(journal: Path, prior: str, root: Path,
                            env_file: Path | None) -> bool:
    """Select this route ONLY for its own epoch or one-shot receipts."""
    from terminal.application.robot_control import _INTERRUPTED_STOP_SYNC_REASON
    from tools.stop_robot_runtime import _database_path

    for phase in ("invoked", "completed"):
        receipt = _interrupted_stop_receipt_path(journal, prior, phase)
        if receipt.exists() or receipt.is_symlink():
            return True
    if (journal / (".stop-confirmed-" + prior)).exists():
        return False
    epoch = _read_required_recovery_epoch(_database_path(root, _environment(env_file)))
    return (epoch is not None
            and epoch[:3] == ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED",
                              _INTERRUPTED_STOP_SYNC_REASON))


def _interrupted_stop_successor_transaction(
    journal: Path, prior: str, *, uid: int, target: str | None = None,
) -> dict | None:
    """Match both one-shot receipts to the protected successor install."""
    from tools.vps_gitless_release_activate import _manifest, _trusted_file
    from terminal.application.robot_control import _INTERRUPTED_STOP_SYNC_REASON
    try:
        invoked = _interrupted_stop_receipt(journal, prior, "invoked", uid=uid)
        completed = _interrupted_stop_receipt(journal, prior, "completed", uid=uid)
        if (invoked is None or completed is None
                or {k: v for k, v in invoked.items() if k != "phase"}
                != {k: v for k, v in completed.items() if k != "phase"}
                or completed["runtime_epoch"][2] != _INTERRUPTED_STOP_SYNC_REASON
                or len({completed["old_sha"], prior, completed["target_sha"]}) != 3
                or (target is not None and completed["target_sha"] != target)
                or _trusted_file(journal / (".stop-invoked-" + prior), uid)
                    != b"STOP_INVOKED; not install authorization\\n"
                or (journal / (".stop-confirmed-" + prior)).exists()
                or (journal / prior).exists()):
            return None
        transaction = journal / completed["target_sha"]
        if (not transaction.is_dir() or transaction.is_symlink()
                or transaction.stat().st_uid != uid
                or transaction.stat().st_mode & 0o077):
            return None
        old = _manifest(_trusted_file(transaction / "old.json", uid))
        successor = _manifest(_trusted_file(transaction / "target.json", uid))
        _trusted_file(transaction / "units.json", uid)
        if (old["build_sha"] != completed["old_sha"]
                or successor["build_sha"] != completed["target_sha"]):
            return None
        return completed
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _interrupted_stop_successor_proven(
    journal: Path, prior: str, *, root: Path, uid: int,
    target: str | None = None, require_ready: bool,
) -> bool:
    from tools.vps_gitless_release_activate import _trusted_file
    from tools.vps_release_identity import verify_release
    try:
        record = _interrupted_stop_successor_transaction(journal, prior, uid=uid, target=target)
        if record is None:
            return False
        successor = record["target_sha"]
        if not require_ready:
            return verify_release(root) == successor
        ready = journal / successor / "editor-ready"
        if ready.exists() or ready.is_symlink():
            return _trusted_file(ready, uid) == successor.encode("ascii")
        return _ordinary_core_frozen_receipt(journal, successor, uid=uid)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _record_one_shot_stop_intent(
    journal_root: Path, target: str, *, uid: int, root: Path = REPO,
) -> bool:
    """Durably fence STOP replay before the first irreversible owner call.

    This is only a stop-attempt marker, never an install entitlement. A crash
    before the installer's protected transaction requires a separate verified
    recovery decision, not a second STOP or an unproven release switch.
    """
    from tools.vps_gitless_release_activate import ActivationBlocked, _sync_directory, _trusted_file

    parent = journal_root.parent
    if (not parent.is_dir() or parent.is_symlink()
            or parent.stat().st_uid != uid or parent.stat().st_mode & 0o022):
        raise ActivationBlocked("untrusted_stop_intent_parent")
    if not journal_root.exists():
        journal_root.mkdir(mode=0o700)
        _sync_directory(parent)
    if (not journal_root.is_dir() or journal_root.is_symlink()
            or journal_root.stat().st_uid != uid
            or journal_root.stat().st_mode & 0o077):
        raise ActivationBlocked("untrusted_stop_intent_directory")
    # Do not follow a user-substituted lock symlink or trust an externally
    # writable lock inode when serializing irreversible STOP intent.
    lock_path = journal_root / ".release.lock"
    descriptor = os.open(
        lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
    )
    with os.fdopen(descriptor, "a+b") as lock:
        meta = os.fstat(lock.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid
                or meta.st_mode & 0o077):
            raise ActivationBlocked("untrusted_release_lock")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # An unresolved STOP from another requested release is still the same
        # runtime side effect. Changing the target SHA must not replay it.
        for marker in journal_root.glob(".stop-invoked-*"):
            previous = marker.name.removeprefix(".stop-invoked-")
            if (len(previous) != 40 or any(ch not in "0123456789abcdef" for ch in previous)
                    or marker.is_symlink() or not marker.is_file()
                    or marker.stat().st_uid != uid or marker.stat().st_mode & 0o077):
                raise ActivationBlocked("untrusted_prior_STOP_intent")
            # A previous READY install may be superseded; a mere journal
            # directory or a STOP intent is not completion evidence.
            completed = journal_root / previous / "editor-ready"
            if completed.exists() or completed.is_symlink():
                if (journal_root / previous).is_symlink():
                    raise ActivationBlocked("untrusted_completed_release_transaction")
                if _trusted_file(completed, uid) != previous.encode("ascii"):
                    raise ActivationBlocked("completed_release_receipt_mismatch")
                continue
            if _ordinary_core_frozen_receipt(journal_root, previous, uid=uid):
                continue
            if _proven_prior_exceptional_completion(
                journal_root, previous, root=root, uid=uid,
            ):
                continue
            return False
        marker = journal_root / (".stop-invoked-" + target)
        if marker.exists() or marker.is_symlink():
            return False
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            fd = os.open(marker, flags, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"STOP_INVOKED; not install authorization\\n")
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(journal_root)
        return True



def _confirmed_stop_receipt(
    journal_root: Path, target: str, old_sha: str, *, uid: int,
    record: bool = False,
) -> bool:
    """A durable successful STOP return, distinct from the pre-call intent.

    Only the canonical successful response may create this receipt. Recovery
    also re-proves the old installed release, exact stage and stopped host;
    neither a STOP attempt marker nor absent listeners alone can grant it.
    """
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, _sync_directory, _trusted_file,
    )

    parent = journal_root.parent
    if (not parent.is_dir() or parent.is_symlink()
            or parent.stat().st_uid != uid or parent.stat().st_mode & 0o022
            or not journal_root.is_dir() or journal_root.is_symlink()
            or journal_root.stat().st_uid != uid
            or journal_root.stat().st_mode & 0o077):
        raise ActivationBlocked("untrusted_stop_receipt_directory")
    if (not isinstance(old_sha, str) or len(old_sha) != 40
            or any(ch not in "0123456789abcdef" for ch in old_sha)):
        raise ActivationBlocked("old_release_identity_unproven")
    marker = journal_root / (".stop-invoked-" + target)
    if _trusted_file(marker, uid) != b"STOP_INVOKED; not install authorization\\n":
        raise ActivationBlocked("stop_intent_receipt_mismatch")
    payload = f"CANONICAL_ALL_STOP_CONFIRMED:{old_sha}:{target}\n".encode("ascii")
    receipt = journal_root / (".stop-confirmed-" + target)
    if record:
        # O_EXCL means even a pre-existing apparently valid receipt cannot
        # turn another STOP invocation into a second confirmation.
        fd = os.open(
            receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(journal_root)
        return True
    if not receipt.exists() and not receipt.is_symlink():
        return False
    if _trusted_file(receipt, uid) != payload:
        raise ActivationBlocked("stop_completed_receipt_mismatch")
    return True



def _owner_stop_only_target(installed_sha: str, process_id: str) -> str:
    """Unique intent per exact installed release and observed process lifetime."""
    return hashlib.sha256(
        ("PAPER_OWNER_STOP_ONLY:" + installed_sha + ":" + process_id).encode("utf-8")
    ).hexdigest()[:40]


def _owner_stop_only_confirmed(
    journal_root: Path, stop_id: str, *, uid: int,
) -> bool:
    """A standalone STOP is historical only after both successful receipts."""
    from tools.vps_gitless_release_activate import _trusted_file
    try:
        receipt = _trusted_file(
            journal_root / (".owner-stop-only-ready-" + stop_id), uid,
        ).decode("ascii")
        old, recorded = receipt.removesuffix("\n").split(":")
        if (len(old) != 40 or any(c not in "0123456789abcdef" for c in old)
                or recorded != stop_id or receipt != old + ":" + stop_id + "\n"):
            return False
        return _confirmed_stop_receipt(journal_root, stop_id, old, uid=uid)
    except (OSError, ValueError, UnicodeError):
        return False


def _unsealed_paused_receipt_path(journal: Path, prior: str, phase: str) -> Path:
    return journal / (".unsealed-paused-" + phase + "-" + prior)


def _unsealed_paused_payload(old: str, prior: str, target: str) -> bytes:
    return ("UNSEALED_PAUSED_CONTINUATION:" + old + ":" + prior + ":"
            + target + "\n").encode("ascii")


def _unsealed_paused_receipt(
    journal: Path, old: str, prior: str, target: str, phase: str, uid: int,
) -> bool:
    from tools.vps_gitless_release_activate import _trusted_file
    path = _unsealed_paused_receipt_path(journal, prior, phase)
    if not path.exists() and not path.is_symlink():
        return False
    if _trusted_file(path, uid) != _unsealed_paused_payload(old, prior, target):
        raise ValueError("unsealed_paused_receipt_mismatch")
    return True


def _write_unsealed_paused_receipt(
    journal: Path, old: str, prior: str, target: str, phase: str, uid: int,
) -> None:
    """Seal an observed continuation at most once, not the old STOP outcome."""
    from tools.vps_gitless_release_activate import _sync_directory, _trusted_file
    if (phase not in ("invoked", "completed")
            or not journal.is_dir() or journal.is_symlink()
            or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077
            or _trusted_file(journal / (".stop-invoked-" + prior), uid)
                != b"STOP_INVOKED; not install authorization\\n"):
        raise ValueError("unsealed_paused_journal_untrusted")
    fd = os.open(journal / ".release.lock", os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock:
        meta = os.fstat(lock.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid
                or meta.st_mode & 0o077):
            raise ValueError("unsealed_paused_release_lock_untrusted")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if phase == "completed":
            if not _unsealed_paused_receipt(journal, old, prior, target, "invoked", uid):
                raise ValueError("unsealed_paused_invocation_missing")
        # O_EXCL ensures another invocation or uncertain result cannot retry.
        out = _unsealed_paused_receipt_path(journal, prior, phase)
        descriptor = os.open(
            out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_unsealed_paused_payload(old, prior, target))
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(journal)


def _legacy_paused_backend_predates_stop(marker: Path) -> bool:
    """Prove the *same running* protected Backend existed before STOP intent.

    A restart after the unknown attempt, an unowned socket, or uncertain clock
    provenance cannot justify completing the old partial shutdown.
    """
    from tools.flat_paper_recovery_transition import (
        _service_pid, _process_start_token, _has_exact_local_listener,
    )
    try:
        pid = _service_pid()
        start_ticks = _process_start_token(pid)
        if not _has_exact_local_listener(pid):
            return False
        boot = next(
            int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime ")
        )
        hz = os.sysconf("SC_CLK_TCK")
        if hz <= 0 or not start_ticks.isdecimal():
            return False
        born_ns = boot * 1_000_000_000 + int(start_ticks) * 1_000_000_000 // hz
        intent_time = marker.stat().st_mtime_ns
        # A conservative margin rejects ambiguous clock/mtime boundaries.
        if born_ns + 10_000_000_000 >= intent_time:
            return False
        return (_service_pid() == pid
                and _process_start_token(pid) == start_ticks
                and _has_exact_local_listener(pid))
    except (OSError, ValueError, TypeError, StopIteration):
        return False


# Exact 13 Dec timeout refusal: this installed Backend contains #1746's
# cancellation/commit gate. A returned 503 plus a live exact owner proves the
# prior final callback did not seal. Never apply this to older/unknown builds.
_UNSEALED_STOPPED_PRIOR = "7365dec310dec74317cb7b4a5f0c45edff5357ec"
_UNSEALED_STOPPED_OLD = "496adb04931a0c4a0e2f9ff9247f544a5bd86d11"
_UNSEALED_STOPPED_INSTANCE = "ed459508-0b54-4f8a-acd8-a1f21de71585"


def _require_unsealed_stopped_refusal(directory: Path, old: str, prior: str, uid: int) -> None:
    """Verify the exact returned refusal, not merely a missing install journal."""
    from tools.flat_paper_recovery_transition import (
        _service_pid, _process_start_token, _has_exact_local_listener,
    )
    from tools.paper_interrupted_stop_recovery import _trusted_journal
    from tools.vps_gitless_release_activate import _trusted_file

    def require(ok, reason):
        if not ok:
            raise ValueError("unsealed_stopped:" + reason)

    require(old == _UNSEALED_STOPPED_OLD and prior == _UNSEALED_STOPPED_PRIOR,
            "incident_build_changed")
    _trusted_journal(directory, uid)
    marker = directory / (".stop-invoked-" + prior)
    require(_trusted_file(marker, uid) == br"STOP_INVOKED; not install authorization\n"
            and not marker.stat().st_mode & 0o077, "original_STOP_intent_unproven")
    for path in (directory / prior, directory / (".stop-confirmed-" + prior)):
        require(not path.exists() and not path.is_symlink(), "original_success_or_install_exists")
    unit = "bybitscanner-owner-0e05473096da425ca35509d4e4523976.service"
    def run(*argv):
        result = subprocess.run(list(argv), capture_output=True, text=True,
                                timeout=12, check=False)
        require(result.returncode == 0, "system_evidence_unavailable")
        return result.stdout
    fields = {}
    for line in run("systemctl", "show", unit, "--no-pager",
                    "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus,Description,InvocationID").splitlines():
        key, value = line.split("=", 1)
        require(key not in fields, "duplicate_unit_property")
        fields[key] = value
    expected = {"LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
                "Result": "exit-code", "ExecMainStatus": "2",
                "Description": "BybitScanner update-and-start " + prior + " origin=windows-pc"}
    require(all(fields.get(key) == value for key, value in expected.items()),
            "failed_owner_identity")
    invocation = fields.get("InvocationID", "")
    require(re.fullmatch(r"[0-9a-f]{32}", invocation) and invocation != "0"*32,
            "failed_owner_invocation")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    rows = [json.loads(line) for line in run(
        "journalctl", "--no-pager", "--quiet", "--output=json", "--unit=" + unit,
        "_SYSTEMD_INVOCATION_ID=" + invocation,
    ).splitlines() if line.strip()]
    require(all(isinstance(row, dict) for row in rows), "invalid_journal")
    refusals = [row for row in rows if isinstance(row.get("MESSAGE"), str)
                and row["MESSAGE"].startswith("BLOCKED:")]
    require(len(refusals) == 1, "failed_owner_refusal_not_unique")
    row = refusals[0]
    observed = int(row["__REALTIME_TIMESTAMP"]) // 1000000
    intent = marker.stat().st_mtime_ns // 1000000000
    require(row["MESSAGE"] == ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
                               "PAPER backend refused shutdown: runtime_shutdown_unavailable; no retry, no deployment")
            and row.get("_UID") == "0" and row.get("_SYSTEMD_UNIT") == unit
            and row.get("_SYSTEMD_INVOCATION_ID") == invocation
            and row.get("_BOOT_ID") == boot and intent <= observed <= intent + 300,
            "failed_owner_refusal_unproven")
    require(_service_pid() == 2550987 and _process_start_token(2550987) == "419965112"
            and _has_exact_local_listener(2550987)
            and _legacy_paused_backend_predates_stop(marker), "original_owner_changed")


# Audited server sources contain the cancellation/commit gate: a returned
# runtime_shutdown_unavailable cannot race into a later irreversible seal.
# Scope by verified source, not a particular request, PID or release SHA.
# Unknown server implementations remain blocked until their contract is reviewed.
_UNSEALED_SHUTDOWN_SERVER_BLOBS = frozenset({
    "5977b9e64471c2aad5834cbf18ffc3035648a9d2",  # installed #1789/#1790
    "1d7aa8f1a5392add030c6b8e641748a67ac55bf2",  # #1791 selector reuse
})


def _prove_unsealed_shutdown_refusal(
    directory: Path, old: str, prior: str, *, root: Path, manifest: Path,
    owner: RuntimeShutdown, db: Path, uid: int, standalone: bool = False,
) -> tuple:
    """Prove a clean STOP and an explicitly unsealed final-phase refusal."""
    from tools.flat_paper_recovery_transition import _service_pid, _process_start_token
    from tools.paper_interrupted_stop_recovery import _trusted_journal
    from tools.stop_robot_runtime import PROBE_TIMEOUT_S
    from tools.vps_gitless_release_activate import _manifest, _trusted_file
    from tools.vps_release_identity import verify_release

    _trusted_journal(directory, uid)
    if old == prior or verify_release(root, manifest) != old:
        raise ValueError("unsealed_shutdown_old_release_unproven")
    installed = _manifest(_trusted_file(manifest, uid))
    if (installed["build_sha"] != old or
            installed["blobs"].get("terminal/runtime/paper_http_server.py")
            not in _UNSEALED_SHUTDOWN_SERVER_BLOBS):
        raise ValueError("unsealed_shutdown_server_contract_unproven")
    epoch = _read_required_recovery_epoch(db)
    if epoch is None or epoch[:3] != ("ROBOT_STOPPED", "ROBOT_STOPPED", None):
        raise ValueError("unsealed_shutdown_clean_epoch_unproven")
    request = _failed_interrupted_stop_request(
        directory, old, prior, epoch, uid=uid, final_shutdown=True,
        **({"standalone": True} if standalone else {}),
    )
    marker = directory / (".stop-invoked-" + prior)
    if not _legacy_paused_backend_predates_stop(marker):
        raise ValueError("unsealed_shutdown_original_owner_unproven")
    pid = _service_pid()
    token = _process_start_token(pid)
    status, health = owner._get(owner._backend + "/api/health", PROBE_TIMEOUT_S)
    instance = health.get("process_instance_id") if isinstance(health, dict) else None
    if (status != 200 or not isinstance(instance, str) or not instance
            or (standalone and _owner_stop_only_target(old, instance) != prior)):
        raise ValueError("unsealed_shutdown_instance_unproven")
    # Existing read-only complete ownership/protection/ledger proof. The final
    # canonical endpoint still repeats the atomic seal proof under its guards.
    owner.require_known_unsealed_shutdown_ready(old, instance)
    if (_read_required_recovery_epoch(db) != epoch
            or _service_pid() != pid or _process_start_token(pid) != token
            or not _legacy_paused_backend_predates_stop(marker)):
        raise ValueError("unsealed_shutdown_identity_changed")
    return request, epoch, instance, pid, token


def _unsealed_paused_successor_proven(
    journal: Path, prior: str, *, root: Path, uid: int,
    target: str | None = None, require_ready: bool,
) -> bool:
    """Do not retire an unknown prior STOP until a separate phase is sealed."""
    from tools.vps_gitless_release_activate import _manifest, _trusted_file
    from tools.vps_release_identity import verify_release
    try:
        if len(prior) != 40 or any(ch not in "0123456789abcdef" for ch in prior):
            return False
        raw = _trusted_file(_unsealed_paused_receipt_path(journal, prior, "invoked"), uid)
        parts = raw.decode("ascii").removesuffix("\n").split(":")
        if len(parts) != 4 or parts[0] != "UNSEALED_PAUSED_CONTINUATION":
            return False
        _, old, original, successor = parts
        if (original != prior or any(
                len(v) != 40 or any(ch not in "0123456789abcdef" for ch in v)
                for v in (old, successor))
                or old == successor or successor == prior
                or raw != _unsealed_paused_payload(old, prior, successor)
                or (target is not None and successor != target)
                or not _unsealed_paused_receipt(
                    journal, old, prior, successor, "completed", uid,
                )
                or _trusted_file(journal / (".stop-invoked-" + prior), uid)
                    != b"STOP_INVOKED; not install authorization\\n"):
            return False
        transaction = journal / successor
        if (not transaction.is_dir() or transaction.is_symlink()
                or transaction.stat().st_uid != uid
                or transaction.stat().st_mode & 0o077):
            return False
        installed = _manifest(_trusted_file(transaction / "old.json", uid))
        approved = _manifest(_trusted_file(transaction / "target.json", uid))
        _trusted_file(transaction / "units.json", uid)
        if installed["build_sha"] != old or approved["build_sha"] != successor:
            return False
        if require_ready:
            return _trusted_file(transaction / "editor-ready", uid) == successor.encode("ascii")
        return verify_release(root) == successor
    except (OSError, ValueError, UnicodeError, KeyError, TypeError):
        return False


def _unsealed_standalone_stop_completed(journal: Path, prior: str, *, uid: int) -> bool:
    """A separate final-phase completion, never a forged original STOP receipt."""
    from tools.paper_interrupted_stop_recovery import RecoveryBlocked, _trusted_journal
    from tools.vps_gitless_release_activate import ActivationBlocked, _trusted_file
    try:
        _trusted_journal(journal, uid)
        if re.fullmatch(r"[0-9a-f]{40}", prior) is None:
            return False
        raw = _trusted_file(_unsealed_paused_receipt_path(journal, prior, "invoked"), uid)
        prefix, old, original, target = raw.decode("ascii").removesuffix("\n").split(":")
        if (prefix != "UNSEALED_PAUSED_CONTINUATION" or original != prior
                or old != target or old == prior or re.fullmatch(r"[0-9a-f]{40}", old) is None
                or raw != _unsealed_paused_payload(old, prior, old)):
            return False
        if any(path.exists() or path.is_symlink() for path in (
            journal / prior, journal / (".stop-confirmed-" + prior),
            journal / (".owner-stop-only-ready-" + prior),
        )):
            return False
        for path in (
            journal / (".stop-invoked-" + prior),
            _unsealed_paused_receipt_path(journal, prior, "invoked"),
            _unsealed_paused_receipt_path(journal, prior, "completed"),
        ):
            if not path.is_file() or path.is_symlink() or path.stat().st_mode & 0o077:
                return False
        return (
            _trusted_file(journal / (".stop-invoked-" + prior), uid)
            == b"STOP_INVOKED; not install authorization\\n"
            and _unsealed_paused_receipt(journal, old, prior, old, "completed", uid)
        )
    except (ActivationBlocked, RecoveryBlocked, OSError, ValueError, UnicodeError, TypeError):
        return False


def _proven_prior_exceptional_completion(
    journal_root: Path, prior: str, *, root: Path, uid: int,
) -> bool:
    """Historical STOP intent is inert only after a durable verified handoff.

    Its original STOP remains unconfirmed. The protected successor release
    journal and handoff receipts, *not* the current installed SHA alone,
    prove the old intent was superseded. This remains true after later
    verified upgrades; unknown or incomplete handoffs remain a global fence.
    """
    # A confirmed STOP may be retired only by a separately sealed, one-shot
    # recovery of the exact previous EDITOR_ONLY release. Original STOP
    # receipts remain untouched and are validated by the recovery proof.
    if (_owner_stop_only_confirmed(journal_root, prior, uid=uid)
            or _unsealed_standalone_stop_completed(journal_root, prior, uid=uid)):
        return True
    from tools.paper_readonly_stop_refusal_recovery import proven_readonly_refusal
    if proven_readonly_refusal(journal_root, prior, uid=uid):
        return True
    from tools.paper_late_telegram_stop_recovery import completed as late_telegram_completed
    if late_telegram_completed(journal_root, prior, uid=uid):
        return True
    from tools.paper_sealed_backend_recovery import completed as sealed_completed
    if sealed_completed(journal_root, prior, uid=uid):
        return True
    if _interrupted_stop_successor_proven(
        journal_root, prior, root=root, uid=uid, require_ready=True,
    ):
        return True
    if _unsealed_paused_successor_proven(
        journal_root, prior, root=root, uid=uid, require_ready=True,
    ):
        return True
    from tools.paper_abandoned_stop_recovery import proven_abandoned_stop
    if proven_abandoned_stop(journal_root, prior, root=root, uid=uid, require_installed=False):
        return True
    from tools.paper_interrupted_stop_recovery import (
        OLD_BACKEND as LEGACY_BACKEND, PRIOR_TARGET as LEGACY_TARGET,
        MARKER_PREFIX as LEGACY_PREFIX, RecoveryBlocked,
        _receipt as legacy_receipt, _trusted_journal,
    )
    from tools.paper_stopped_approved_recovery import (
        OLD_BACKEND as NEW_BACKEND, PRIOR_TARGET as NEW_TARGET,
        MARKER_PREFIX as NEW_PREFIX, PartialStopBlocked,
        _receipt as new_receipt,
    )
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, _manifest, _trusted_file,
    )
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release

    if prior == LEGACY_TARGET:
        old_backend, prefix, receipt = LEGACY_BACKEND, LEGACY_PREFIX, legacy_receipt
    elif prior == NEW_TARGET:
        old_backend, prefix, receipt = NEW_BACKEND, NEW_PREFIX, new_receipt
    else:
        receipt_path = journal_root / (".one-flat-handoff-handoff-proven-" + prior)
        if not receipt_path.exists() and not receipt_path.is_symlink():
            return False
        from tools.vps_gitless_release_activate import _trusted_file
        try:
            successor = _trusted_file(receipt_path, uid).decode("ascii").removesuffix("\n")
        except (OSError, ValueError, UnicodeError):
            return False
        redirected = journal_root / (".one-flat-handoff-retarget-" + prior)
        if redirected.exists() or redirected.is_symlink():
            try:
                raw = _trusted_file(redirected, uid)
                if (len(raw) != 82 or raw[:41] != (successor + "\n").encode("ascii")
                        or raw[81:] != b"\n"):
                    return False
                successor = raw[41:-1].decode("ascii")
            except (OSError, ValueError, UnicodeError):
                return False
        return _proven_one_flat_successor(
            journal_root, prior, successor, uid=uid, root=root, require_ready=True,
        )
    try:
        _trusted_journal(journal_root, uid)
        if ((journal_root / prior).exists()
                or (journal_root / (".stop-confirmed-" + prior)).exists()
                or _trusted_file(journal_root / (".stop-invoked-" + prior), uid)
                != b"STOP_INVOKED; not install authorization\\n"):
            return False
        if prior == LEGACY_TARGET and (
            _trusted_file(journal_root / (".chatops-invoked-" + prior), uid)
            != (prior + "\n").encode("ascii")
        ):
            return False
        # The handoff-proven receipt binds the original STOP to exactly one
        # successor SHA, even when that successor is no longer installed.
        raw = _trusted_file(journal_root / (prefix + "handoff-proven-" + prior), uid)
        successor = raw.decode("ascii").removesuffix("\n")
        if (len(successor) != 40
                or any(ch not in "0123456789abcdef" for ch in successor)
                or successor in (old_backend, prior)
                or raw != (successor + "\n").encode("ascii")):
            return False
        journal = journal_root / successor
        if (not journal.is_dir() or journal.is_symlink()
                or journal.stat().st_uid != uid or journal.stat().st_mode & 0o077):
            return False
        old = _manifest(_trusted_file(journal / "old.json", uid))
        new = _manifest(_trusted_file(journal / "target.json", uid))
        _trusted_file(journal / "units.json", uid)
        if (old["build_sha"] != old_backend or new["build_sha"] != successor
                or not all(receipt(journal_root, phase, uid, target=successor)
                           for phase in ("handoff-attempt", "backend-exited",
                                         "handoff-proven"))):
            return False
        ready = journal / "editor-ready"
        if ready.exists() or ready.is_symlink():
            return _trusted_file(ready, uid) == successor.encode("ascii")
        # Only the earlier #855 legacy handoff may lack editor-ready; it
        # remains historical solely while its successor is *still* verified
        # as installed. A later release requires a sealed ready receipt.
        return prior == LEGACY_TARGET and verify_release(root) == successor
    except (ActivationBlocked, RecoveryBlocked, PartialStopBlocked,
            ReleaseIdentityBlocked, OSError, ValueError, TypeError,
            UnicodeError, KeyError):
        return False


# Each MAIN lifecycle phase must use the contract of the exact installed
# release, not a module cached by the coordinator before a Gitless switch.
_GATEWAY_INSTALLED_PHASE = r"""
import sys
from pathlib import Path
phase, root_arg, sha, manifest_arg, units_arg, uid_arg = sys.argv[1:]
root, manifest, units = map(Path, (root_arg, manifest_arg, units_arg))
sys.path.insert(0, str(root))
try:
    from tools import vps_release_identity as identity
    if Path(identity.__file__).resolve() != root / "tools/vps_release_identity.py":
        raise ValueError("main_gateway_verifier_origin_unproven")
    verify_release = identity.verify_release
    if verify_release(root, manifest) != sha:
        raise ValueError("main_gateway_phase_release_mismatch")
    from tools import vps_manual_main_gateway as gateway
    if Path(gateway.__file__).resolve() != root / "tools/vps_manual_main_gateway.py":
        raise ValueError("main_gateway_module_origin_unproven")
    if phase == "preflight":
        # Reuse the installed predecessor's exact unit/state contract without
        # calling its mutating quiesce function. An already stopped service
        # must not leave an unexplained listener; reattest after actual STOP.
        import subprocess
        installed = units / gateway.UNIT
        if not installed.exists():
            if installed.is_symlink() or gateway._main_port_listening():
                raise ValueError("unowned_main_gateway_port_or_unit")
        else:
            gateway._unit_attested(root, unit_dir=units, uid=int(uid_arg))
            state = gateway._service_state(run=subprocess.run, installed=installed)
            if state not in ("active", "starting", "inactive", "failed"):
                raise ValueError("main_gateway_state_unproven")
            if state in ("inactive", "failed") and gateway._main_port_listening():
                raise ValueError("main_gateway_stopped_listener_unproven")
        result = "READY: installed MAIN gateway preflight"
    elif phase == "quiesce":
        result = gateway.quiesce_gateway_after_paper_stop(
            root=root, unit_dir=units, uid=int(uid_arg))
    elif phase == "prepare":
        result = gateway.prepare_gateway(
            sha, root=root, unit_dir=units, uid=int(uid_arg),
            verify=lambda path: verify_release(path, manifest),
            recover_stale_login=True)
    else:
        raise ValueError("main_gateway_phase_invalid")
    if not isinstance(result, str) or not result.startswith("READY:"):
        raise ValueError("main_gateway_phase_postcondition_unproven")
except Exception:
    sys.exit(2)
print("MAIN_GATEWAY_PHASE_READY")
"""


def _installed_gateway_phase(
    phase: str, target: str, *, root: Path, manifest: Path,
    unit_dir: Path, uid: int, runner=subprocess.run,
) -> str:
    """Fixed synchronous child, inside the existing owner lifecycle lock.

    No second STOP, owner request, service authority or arbitrary command.
    Unknown child outcome is a blocker, never permission to retry.
    """
    from tools.vps_release_identity import verify_release

    if phase not in ("preflight", "quiesce", "prepare") or re.fullmatch(r"[0-9a-f]{40}", target) is None:
        raise ValueError("main_gateway_phase_invalid")
    if verify_release(root, manifest) != target:
        raise ValueError("main_gateway_phase_release_mismatch")
    try:
        result = runner(
            [sys.executable, "-I", "-B", "-X", "pycache_prefix=/dev/null",
             "-c", _GATEWAY_INSTALLED_PHASE, phase, str(root), target,
             str(manifest), str(unit_dir), str(uid)],
            cwd=root, capture_output=True, text=True, timeout=180, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("main_gateway_phase_outcome_unknown") from exc
    if result.returncode != 0 or result.stdout.strip() != "MAIN_GATEWAY_PHASE_READY":
        raise ValueError("main_gateway_phase_postcondition_unproven")
    return "READY: exact installed MAIN gateway phase verified"


def _require_gateway_coordinator_contract(stage: Path, *, source: Path | None = None) -> None:
    """A changed MAIN contract needs the already verified target coordinator.

    The ordinary installed-code launch cannot preflight a different target
    contract. Refuse before STOP rather than discover this after replacement.
    """
    source = source if source is not None else Path(__file__).resolve().parents[1]
    for name in (
        "tools/vps_manual_main_gateway.py",
        "tools/vps_main_store_key.py",
        "terminal/application/manual_main_policy.py",
        "deploy/systemd/bybitscanner-manual-main-read.service",
    ):
        old, new = source / name, stage / name
        if old.is_symlink() or new.is_symlink():
            raise ValueError("main_gateway_coordinator_contract_unproven")
        if old.exists() != new.exists() or (
                old.exists() and old.read_bytes() != new.read_bytes()):
            raise ValueError("main_gateway_requires_exact_staged_coordinator")


def deploy_staged_editor_only(
    target: str, *, stage: Path, root: Path = REPO, env_file: Path | None = None,
    dual_orphan_handoff: bool = False, proven_one_flat_orphan_handoff: bool = False,
    take_closed_approved_handoff: bool = False,
    stop=None, preflight=None,
    installer=None, resume=None, manifest=None, unit_dir=None,
    transactions=None, trusted_uid: int = 0,
    frontend_bundle: Path | None = None,
    frontend_expected_index_sha256: str | None = None,
    frontend_publisher=None,
    confirmed_stop_only: bool = False,
    require_paper_preset: bool = False,
    auto_prepare_paused: bool = False,
    allow_degraded_telegram: bool = False,
    sealed_backend_editor_only: bool = False,
) -> str:
    """Single bounded intent: preflight -> canonical STOP -> Gitless switch -> Editor.

    No stage mutation before exact old/target evidence. A durable prior
    installation transaction may resume read-only ownership proofs without
    invoking STOP or any other trading action again. EDITOR_ONLY does not
    resume Scanner or PAPER_AUTO.
    """
    from tools.vps_gitless_release_activate import (
        ActivationBlocked, TRANSACTIONS, UNIT_DIR, activate_staged_release,
        inspect_staged_release,
    )
    from tools.vps_release_identity import (
        MANIFEST, ReleaseIdentityBlocked, verify_release,
    )
    from tools.stop_robot_runtime import (
        build_dual_orphan_handoff, build_proven_one_flat_orphan_handoff,
        build_take_closed_approved_handoff,
    )

    if len(target) != 40 or any(ch not in "0123456789abcdef" for ch in target):
        return "BLOCKED: invalid_approved_target"
    if sum(bool(x) for x in (
        dual_orphan_handoff, proven_one_flat_orphan_handoff,
        take_closed_approved_handoff,
    )) > 1:
        return "BLOCKED: competing_exceptional_handoff_options"
    if take_closed_approved_handoff and stop is not None:
        return "BLOCKED: take_closed_requires_canonical_owner_stop"
    if confirmed_stop_only and (stop is not None or dual_orphan_handoff
                                or proven_one_flat_orphan_handoff or take_closed_approved_handoff):
        return "BLOCKED: confirmed_stop_only_conflicting_STOP_or_handoff"
    if (not root.is_dir() or root.is_symlink() or (root / ".git").exists()
            or not stage.is_dir() or stage.is_symlink()):
        return "BLOCKED: incorrect_Gitless_release_layout"
    manifest_path = manifest or MANIFEST
    installed_units = unit_dir or UNIT_DIR
    journal_root = transactions or TRANSACTIONS
    journal = journal_root / target

    if sealed_backend_editor_only and (
        auto_prepare_paused or require_paper_preset or allow_degraded_telegram
        or confirmed_stop_only or dual_orphan_handoff
        or proven_one_flat_orphan_handoff or take_closed_approved_handoff
        or stop is not None or resume is not None or installer is not None
    ):
        return "BLOCKED: sealed_backend_editor_only_conflicting_intent; no STOP"

    # The degraded path is deliberately unavailable to exceptional handoffs
    # or generic legacy invocations of the Editor-only installer.
    if allow_degraded_telegram and (
        not auto_prepare_paused or not require_paper_preset
        or confirmed_stop_only or dual_orphan_handoff
        or proven_one_flat_orphan_handoff or take_closed_approved_handoff
        or resume is not None or installer is not None or stop is not None
    ):
        return "BLOCKED: degraded_telegram_requires_ordinary_owner_update"
    resume_action = resume or resume_installed_release
    install_action = installer or activate_staged_release
    if frontend_bundle is not None:
        # Fail before *any* irreversible STOP if the UI artifact is absent,
        # from another SHA or changed after its build receipt.
        from tools.vps_terminal_frontend_publish import (
            FrontendPublishBlocked, inspect_bundle,
        )
        try:
            inspect_bundle(frontend_bundle, target)
        except (FrontendPublishBlocked, OSError, ValueError, UnicodeError) as exc:
            return "BLOCKED: frontend_preflight_unproven:" + type(exc).__name__

    # The protected Nginx ingress is a prerequisite to the *entire*
    # authorized monolith. Refuse BEFORE invoking irreversible canonical STOP,
    # not after switching a working PAPER release.
    gateway_scope = (
        (stage / "deploy/systemd/bybitscanner-manual-main-read.service").is_file()
        and (stage / "deploy/terminal_ingress/nginx-authenticated.conf").is_file()
    )
    if gateway_scope:
        from tools.vps_manual_main_gateway import (
            MainGatewayBlocked, inspect_authenticated_site,
        )
        try:
            _require_gateway_coordinator_contract(stage)
            inspect_authenticated_site(root=stage)
        except (MainGatewayBlocked, OSError, ValueError) as exc:
            return ("BLOCKED: manual_main_gateway_auth_preflight:"
                    + type(exc).__name__ + ":" + str(exc)[:160]
                    + "; no STOP or deployment")

    def finish_frontend(observed: str) -> str:
        if isinstance(observed, str) and observed.startswith("READY:"):
            if gateway_scope:
                try:
                    confirmation = _installed_gateway_phase(
                        "prepare", target, root=root, manifest=manifest_path,
                        unit_dir=installed_units, uid=trusted_uid,
                    )
                    if not confirmation.startswith("READY:"):
                        return "BLOCKED: manual_main_gateway_postcondition_unproven"
                except (OSError, ValueError) as exc:
                    return ("BLOCKED: manual_main_gateway_install_unproven:"
                            + type(exc).__name__ + ":" + str(exc)[:160]
                            + "; no STOP replay, PAPER retained")
            if frontend_bundle is not None:
                from tools.vps_terminal_frontend_publish import publish_frontend
                try:
                    sync = (frontend_publisher or publish_frontend)(
                        target, bundle=frontend_bundle, root=root,
                        expected_index_sha256=frontend_expected_index_sha256,
                    )
                    if not isinstance(sync, str) or not sync.startswith("FRONTEND_READY:"):
                        return "BLOCKED: frontend_publisher_postcondition_unproven"
                except (OSError, ValueError, UnicodeError) as exc:
                    return "BLOCKED: frontend_publication_unproven:" + type(exc).__name__
        return observed

    def finish_resume() -> str:
        observed = resume_action(
            target, root=root, env_file=env_file,
            **({"allow_degraded_telegram": True} if allow_degraded_telegram else {}),
        )
        if isinstance(observed, str) and observed.startswith("READY:"):
            # Distinct frozen-core receipt; do not mint editor-ready on HTTP 503.
            if observed == _CORE_FROZEN:
                if not allow_degraded_telegram:
                    return "BLOCKED: unexpected_degraded_editor_result"
                try:
                    identity = _durable_editor_freeze(root, env_file)
                    if (verify_release(root, manifest_path) != target
                            or not _editor_core_frozen(target, identity, root=root, env_file=env_file)
                            or not _ordinary_core_frozen_receipt(
                                journal_root, target, uid=trusted_uid, record=True)):
                        return "BLOCKED: core_frozen_receipt_unproven"
                except (ActivationBlocked, ReleaseIdentityBlocked, OSError, ValueError, sqlite3.Error):
                    return "BLOCKED: core_frozen_receipt_unproven"
            else:
                _complete_stop_intent(journal_root, target, uid=trusted_uid)
            return finish_frontend(observed)
        return observed

    try:
        try:
            current = verify_release(root, manifest_path)
        except (ReleaseIdentityBlocked, OSError):
            if not journal.is_dir() or journal.is_symlink():
                return "BLOCKED: installed_release_unproven_without_transaction"
            current = None
        if sealed_backend_editor_only:
            from tools.paper_sealed_backend_recovery import OLD, PRIOR
            if (current != OLD or target in (OLD, PRIOR)
                    or journal.exists() or journal.is_symlink()):
                return "BLOCKED: sealed_backend_editor_only_identity; no STOP"
        if confirmed_stop_only:
            # Owner authorized continuation of a durable, exact prior STOP, not a
            # second STOP or a new attempt. Refuse any different transaction shape.
            if not isinstance(current, str) or current == target or journal.exists():
                return "BLOCKED: confirmed_stop_only_release_or_journal_mismatch; no STOP"
            if not _confirmed_stop_receipt(journal_root, target, current, uid=trusted_uid):
                return "BLOCKED: confirmed_stop_only_receipt_missing; no STOP"
        if current != target and isinstance(current, str):
            # A previously installed and RUNNING release can be ready even if
            # the final editor-ready receipt was lost after its canonical STOP.
            # Retire that fence only against the sealed transaction AND live
            # EDITOR_ONLY proof; never invent a STOP receipt or replay STOP.
            prior = journal_root / current
            prior_done = prior / "editor-ready"
            if (prior.is_dir() and not prior.is_symlink()
                    and not prior_done.exists() and not prior_done.is_symlink()
                    and (journal_root / (".stop-invoked-" + current)).is_file()
                    and not _ordinary_core_frozen_receipt(journal_root, current, uid=trusted_uid)):
                from tools.vps_gitless_release_activate import _manifest, _trusted_file
                previous = _manifest(_trusted_file(prior / "old.json", trusted_uid))
                installed = _manifest(_trusted_file(prior / "target.json", trusted_uid))
                _trusted_file(prior / "units.json", trusted_uid)
                if (installed["build_sha"] != current
                        or previous["build_sha"] == current
                        or not _confirmed_stop_receipt(
                            journal_root, current, previous["build_sha"], uid=trusted_uid
                        )):
                    return "BLOCKED: prior_installed_transaction_unproven; no STOP"
                identity = _durable_editor_freeze(root, env_file)
                if _editor_runtime_ready(current, identity):
                    _complete_stop_intent(journal_root, current, uid=trusted_uid)
                elif allow_degraded_telegram and _editor_core_frozen(
                        current, identity, root=root, env_file=env_file):
                    # An ordinary installed release may have outlived its
                    # bounded initial health wait. Re-prove exact installed
                    # identity, frozen ownership and the same-DB local 503,
                    # then seal the existing confirmed STOP transaction.
                    # Never synthesize editor-ready or replay its STOP.
                    if (verify_release(root, manifest_path) != current
                            or not _ordinary_core_frozen_receipt(
                                journal_root, current, uid=trusted_uid, record=True)):
                        return "BLOCKED: prior_installed_core_frozen_receipt_unproven; no STOP"
                else:
                    return "BLOCKED: prior_installed_EDITOR_ONLY_not_ready; no STOP"

        if current == target:
            # Already-ready installations must be idempotent (and may have
            # live units); never touch their protected journal in that case.
            observed = finish_resume()
            if (not journal.is_dir() or
                    (isinstance(observed, str) and observed.startswith("READY:"))):
                return observed
            # MAIN gateway/frontend failures occur after the exact target is
            # already running. Never reinterpret them as an incomplete stopped
            # install: installer reattestation would mask the original failure
            # with PAPER_unit_not_stopped (and must not replay STOP).
            if (isinstance(observed, str)
                    and (observed.startswith("BLOCKED: manual_main_gateway_")
                         or observed.startswith("BLOCKED: frontend_")
                         or observed.startswith("BLOCKED: Telegram_running_not_ready:"))):
                # Active Telegram HTTP 503 cannot be fixed by reinstalling
                # bytes beneath a running, already-verified Backend. Preserve
                # its real blocker, rather than masking it with an installer
                # refusal such as PAPER_unit_not_stopped.
                return observed
            # If manifest commit preceded a crash copying systemd units, a
            # stopped-only installer can complete the pinned transaction.
            # It reattests stopped units and ports; no STOP is replayed.
            receipt = install_action(
                target, stage=stage, stopped_proof=None, root=root,
                manifest=manifest_path, unit_dir=installed_units,
                transactions=journal_root, uid=trusted_uid,
            )
            if (not isinstance(receipt, str)
                    or not receipt.startswith("INSTALLED_STOPPED:")):
                return "BLOCKED: installed_release_postcondition_unknown; do not start"
            return finish_resume()
        if not journal.is_dir():
            # A pending STOP for any other SHA remains a global one-shot fence.
            # For this SHA, only a separately fsynced successful STOP return
            # can bridge the crash window before the installer creates a journal.
            pending = [
                marker for marker in journal_root.glob(".stop-invoked-*")
                if not (journal_root / marker.name.removeprefix(".stop-invoked-")).is_dir()
                and not _proven_prior_exceptional_completion(
                    journal_root, marker.name.removeprefix(".stop-invoked-"),
                    root=root, uid=trusted_uid,
                )
            ] if journal_root.is_dir() else []
            if sealed_backend_editor_only and (
                len(pending) != 1
                or pending[0].name != ".stop-invoked-" + PRIOR
            ):
                return "BLOCKED: sealed_backend_editor_only_prior_STOP_missing_or_ambiguous; no STOP"
            if pending:
                from tools import paper_late_telegram_stop_recovery as late_stop
                from tools import paper_sealed_backend_recovery as sealed_stop
                incident = sealed_stop if (
                    len(pending) == 1
                    and pending[0].name == ".stop-invoked-" + sealed_stop.PRIOR
                ) else late_stop
                if (len(pending) == 1
                        and pending[0].name == ".stop-invoked-" + incident.PRIOR
                        and current == incident.OLD
                        and target not in (incident.PRIOR, incident.OLD)
                        and ((auto_prepare_paused and require_paper_preset
                              and allow_degraded_telegram)
                             or (sealed_backend_editor_only and incident is sealed_stop))
                        and not confirmed_stop_only and stop is None):
                    # Only an exact incident-scoped continuation. Original
                    # intent stays intact; no second STOP or invented STOP success.
                    (preflight or inspect_staged_release)(
                        target, stage=stage, root=root, manifest=manifest_path,
                        unit_dir=installed_units, uid=trusted_uid,
                    )
                    try:
                        preset = _impulse_preset_configuration_blocker(
                            _release_preset_environment(stage, _environment(env_file)))
                        if preset is not None:
                            return preset + "; no deployment"
                        incident.seal(journal_root, target, stage=stage, root=root,
                                      env_file=env_file, uid=trusted_uid,
                                      **({"allow_interrupted": True}
                                         if sealed_backend_editor_only and incident is sealed_stop else {}))
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError,
                            sqlite3.Error, subprocess.SubprocessError) as exc:
                        label = ("sealed_backend_stop_recovery_unproven:" if incident is sealed_stop
                                 else "late_telegram_stop_recovery_unproven:")
                        return ("BLOCKED: " + label
                                + type(exc).__name__ + ":" + str(exc).replace(chr(10), " ")[:160]
                                + "; no STOP replay")
                    result = ShutdownResult(
                        SCOPE_ALL, True, "Separate verified incident STOP continuation",
                        runtime_stopped=True,
                    )
                elif (len(pending) == 1
                        and re.fullmatch(r"\.stop-invoked-[0-9a-f]{40}", pending[0].name)
                            is not None
                        and isinstance(current, str)
                        and not confirmed_stop_only and stop is None
                        and not dual_orphan_handoff
                        and not proven_one_flat_orphan_handoff
                        and not take_closed_approved_handoff
                        and not _known_drain_receipt(
                            journal_root, pending[0].name.removeprefix(".stop-invoked-"),
                            current,
                            phase="deferred", uid=trusted_uid,
                        )
                        and _interrupted_stop_route(
                            journal_root, pending[0].name.removeprefix(".stop-invoked-"),
                            root, env_file,
                        )):
                    # The canonical Robot STOP committed STOPPED before its
                    # synchronize-pending-entries response was lost. Resume
                    # only from exact failed-owner, epoch, Flat ownership and
                    # old-process proofs. The ambiguous POST is never sent a
                    # second time; one receipt fences the durable completion
                    # plus existing Backend/Telegram final shutdown phases.
                    from tools.stop_robot_runtime import _database_path
                    env = _environment(env_file)
                    db = _database_path(root, env)
                    interrupted = pending[0].name.removeprefix(".stop-invoked-")
                    try:
                        invoked = _interrupted_stop_receipt(
                            journal_root, interrupted, "invoked", uid=trusted_uid,
                        )
                        completed = _interrupted_stop_receipt(
                            journal_root, interrupted, "completed", uid=trusted_uid,
                        )
                        if target == interrupted:
                            return "BLOCKED: interrupted_STOP_requires_distinct_successor"
                        if completed is None and invoked is not None:
                            return "BLOCKED: interrupted_STOP_continuation_already_invoked; no retry"
                        epoch = (tuple(completed["runtime_epoch"]) if completed is not None
                                 else _interrupted_stop_epoch(db))
                        if epoch is None:
                            return ("BLOCKED: interrupted_STOP_epoch_or_flat_ownership_unproven; "
                                    "no POST replay or deployment")
                        request = _failed_interrupted_stop_request(
                            journal_root, current, interrupted, epoch, uid=trusted_uid,
                        )
                    except (OSError, ValueError, TypeError) as exc:
                        return ("BLOCKED: interrupted_STOP_evidence_unproven:"
                                + type(exc).__name__ + ":" + str(exc)[:160]
                                + "; no POST replay or deployment")
                    if completed is not None:
                        if (invoked is None
                                or {k: v for k, v in invoked.items() if k != "phase"}
                                != {k: v for k, v in completed.items() if k != "phase"}
                                or completed["old_sha"] != current
                                or completed["interrupted_target_sha"] != interrupted
                                or completed["target_sha"] != target
                                or completed["request_id"] != request):
                            return "BLOCKED: interrupted_STOP_completion_receipt_mismatch"
                        (preflight or inspect_staged_release)(
                            target, stage=stage, root=root, manifest=manifest_path,
                            unit_dir=installed_units, uid=trusted_uid,
                        )
                        result = ShutdownResult(
                            SCOPE_ALL, True,
                            "Previously proven interrupted STOP continuation",
                            runtime_stopped=True,
                        )
                    else:
                        owner = RuntimeShutdown(root=root, env=env)
                        try:
                            instance = owner.require_interrupted_stop_resume_ready(
                                current, epoch,
                            )
                            if not _legacy_paused_backend_predates_stop(pending[0]):
                                raise ValueError("original_backend_continuity_missing")
                        except Exception as exc:
                            return ("BLOCKED: interrupted_STOP_owner_unproven:"
                                    + type(exc).__name__ + ":" + str(exc)[:160]
                                    + "; no POST replay")
                        (preflight or inspect_staged_release)(
                            target, stage=stage, root=root, manifest=manifest_path,
                            unit_dir=installed_units, uid=trusted_uid,
                        )
                        identity = {
                            "old_sha": current, "interrupted_target_sha": interrupted,
                            "target_sha": target,
                            "request_id": request,
                            "process_instance_id": instance,
                            "runtime_epoch": list(epoch),
                        }
                        try:
                            _write_interrupted_stop_receipt(
                                journal_root, identity, "invoked", uid=trusted_uid,
                            )
                            if (_failed_interrupted_stop_request(
                                    journal_root, current, interrupted, epoch,
                                    uid=trusted_uid) != request
                                    or _interrupted_stop_epoch(db) != epoch
                                    or not _legacy_paused_backend_predates_stop(pending[0])):
                                raise ValueError("interrupted_STOP_identity_changed")
                            result = owner.continue_interrupted_stop_after_sync_failure(
                                current, instance, epoch,
                            )
                        except Exception as exc:
                            return ("BLOCKED: interrupted_STOP_continuation_unknown:"
                                    + type(exc).__name__
                                    + "; no POST replay, retry or deployment")
                        if not (isinstance(result, ShutdownResult)
                                and result.ok is True and result.runtime_stopped is True
                                and result.scope == SCOPE_ALL):
                            return ("BLOCKED: interrupted_STOP_completion_unproven:"
                                    + str(getattr(result, "message", "unknown"))[:180]
                                    + "; no POST replay, retry or deployment")
                        try:
                            _write_interrupted_stop_receipt(
                                journal_root, identity, "completed", uid=trusted_uid,
                            )
                        except (OSError, ValueError) as exc:
                            return ("BLOCKED: interrupted_STOP_completion_receipt_unproven:"
                                    + type(exc).__name__
                                    + "; no POST replay, retry or deployment")
                elif (len(pending) == 1
                        and pending[0].name == ".stop-invoked-" + target
                        and isinstance(current, str)
                        and _known_drain_receipt(
                            journal_root, target, current,
                            phase="deferred", uid=trusted_uid,
                        )):
                    # A known returned PAUSED drain timeout, not an unknown
                    # STOP/POST outcome. While real exposure exists, leave
                    # its protection online; do not consume continuation.
                    (preflight or inspect_staged_release)(
                        target, stage=stage, root=root, manifest=manifest_path,
                        unit_dir=installed_units, uid=trusted_uid,
                    )
                    if _known_drain_receipt(
                        journal_root, target, current,
                        phase="completed", uid=trusted_uid,
                    ):
                        # Only this separately sealed successful continuation
                        # can authorize install recovery. Never forge a
                        # CANONICAL_ALL_STOP_CONFIRMED receipt for the earlier
                        # *failed* canonical invocation.
                        if not _known_drain_receipt(
                            journal_root, target, current,
                            phase="continuation-invoked", uid=trusted_uid,
                        ):
                            return "BLOCKED: natural_drain_completion_without_invocation"
                        result = ShutdownResult(
                            SCOPE_ALL, True, "Previously proven paused-drain continuation",
                            runtime_stopped=True,
                        )
                    else:
                        if _known_drain_receipt(
                            journal_root, target, current,
                            phase="continuation-invoked", uid=trusted_uid,
                        ):
                            return "BLOCKED: known_natural_drain_continuation_already_invoked; no retry"
                        owner = RuntimeShutdown(root=root, env=_environment(env_file))
                        try:
                            owner.require_known_natural_drain_ready(current)
                        except Exception as exc:
                            return ("BLOCKED: known_natural_drain_not_quiescent:"
                                    + type(exc).__name__ + ":"
                                    + str(exc).replace(chr(10), " ")[:160]
                                    + "; original STOP not replayed")
                        _write_known_drain_receipt(
                            journal_root, target, current,
                            phase="continuation-invoked", uid=trusted_uid,
                        )
                        try:
                            result = owner.continue_known_natural_drain(current)
                        except Exception as exc:
                            return ("BLOCKED: known_natural_drain_continuation_unknown:"
                                    + type(exc).__name__
                                    + "; no STOP replay, no retry or deployment")
                        if not (
                            isinstance(result, ShutdownResult)
                            and result.ok is True and result.runtime_stopped is True
                            and result.scope == SCOPE_ALL
                        ):
                            return ("BLOCKED: known_natural_drain_continuation_unproven:"
                                    + str(getattr(result, "message", "unknown"))[:180]
                                    + "; no STOP replay, no retry or deployment")
                        _write_known_drain_receipt(
                            journal_root, target, current,
                            phase="completed", uid=trusted_uid,
                        )
                elif (len(pending) == 1
                        and pending[0].name != ".stop-invoked-" + target
                        and len(pending[0].name.removeprefix(".stop-invoked-")) == 40
                        and all(c in "0123456789abcdef" for c in
                                pending[0].name.removeprefix(".stop-invoked-"))
                        and isinstance(current, str) and len(current) == 40
                        and not confirmed_stop_only
                        and not dual_orphan_handoff
                        and not proven_one_flat_orphan_handoff
                        and not take_closed_approved_handoff
                        and stop is None):
                    # Legacy STOP intents lacked PR #1039's deferred receipt.
                    # This never infers the old STOP's outcome: only when the
                    # original Backend demonstrably survived that intent and
                    # the current PAUSED/Flat state is independently quiescent
                    # may the remaining canonical shutdown phases execute once.
                    prior = pending[0].name.removeprefix(".stop-invoked-")
                    if _unsealed_paused_receipt(
                        journal_root, current, prior, target, "completed",
                        trusted_uid,
                    ):
                        if not _unsealed_paused_receipt(
                            journal_root, current, prior, target, "invoked",
                            trusted_uid,
                        ):
                            return "BLOCKED: legacy_paused_completion_without_invocation"
                        (preflight or inspect_staged_release)(
                            target, stage=stage, root=root, manifest=manifest_path,
                            unit_dir=installed_units, uid=trusted_uid,
                        )
                        result = ShutdownResult(
                            SCOPE_ALL, True,
                            "Previously proven separate PAUSED/Flat continuation",
                            runtime_stopped=True,
                        )
                    else:
                        if _unsealed_paused_receipt(
                            journal_root, current, prior, target, "invoked",
                            trusted_uid,
                        ):
                            return "BLOCKED: legacy_paused_continuation_already_invoked; no retry"
                        env = _environment(env_file)
                        owner = RuntimeShutdown(root=root, env=env)
                        stopped_refusal = prior == _UNSEALED_STOPPED_PRIOR
                        returned_refusal = None
                        try:
                            state = (owner._robot_state() if not stopped_refusal
                                     and auto_prepare_paused and require_paper_preset else None)
                            prepare_ready = state == ("ROBOT_RUNNING", "READY")
                            if stopped_refusal:
                                _require_unsealed_stopped_refusal(journal_root, current, prior, trusted_uid)
                                owner.require_known_unsealed_shutdown_ready(current, _UNSEALED_STOPPED_INSTANCE)
                            elif state == ("ROBOT_STOPPED", "ROBOT_STOPPED"):
                                from tools.stop_robot_runtime import _database_path
                                db = _database_path(root, env)
                                returned_refusal = _prove_unsealed_shutdown_refusal(
                                    journal_root, current, prior, root=root, manifest=manifest_path,
                                    owner=owner, db=db, uid=trusted_uid,
                                )
                            elif not prepare_ready:
                                owner.require_known_natural_drain_ready(current)
                            if not _legacy_paused_backend_predates_stop(pending[0]):
                                return ("BLOCKED: prior_STOP_outcome_unproven:"
                                        "legacy_backend_continuity_missing; no replay")
                        except Exception as exc:
                            return ("BLOCKED: prior_STOP_outcome_unproven:"
                                    + type(exc).__name__ + ":"
                                    + str(exc).replace(chr(10), " ")[:160]
                                    + "; no replay")
                        (preflight or inspect_staged_release)(
                            target, stage=stage, root=root, manifest=manifest_path,
                            unit_dir=installed_units, uid=trusted_uid,
                        )
                        if prepare_ready:
                            # Only the locked owner update-and-start may prepare
                            # READY -> PAUSED. All target and old-owner proofs
                            # precede the irreversible one-shot continuation.
                            from tools.stop_robot_runtime import _database_path
                            try:
                                if (prior == current or _confirmed_stop_receipt(
                                        journal_root, prior, current, uid=trusted_uid)):
                                    raise ValueError("legacy_prior_STOP_conflict")
                                if any(_known_drain_receipt(
                                    journal_root, prior, current, phase=phase, uid=trusted_uid,
                                ) for phase in ("continuation-invoked", "completed")):
                                    raise ValueError("legacy_prior_continuation_conflict")
                                preset = _impulse_preset_configuration_blocker(
                                    _release_preset_environment(stage, env))
                                if preset is not None:
                                    return preset + "; no STOP or deployment"
                                if gateway_scope:
                                    _installed_gateway_phase(
                                        "preflight", current, root=root, manifest=manifest_path,
                                        unit_dir=installed_units, uid=trusted_uid,
                                    )
                                db = _database_path(root, env)
                                flat = _active_required_flat_proof(db)
                                if (verify_release(root, manifest_path) != current
                                        or not _legacy_paused_backend_predates_stop(pending[0])
                                        or flat is None or flat[:2] != ("ROBOT_RUNNING", "READY")
                                        or not _paper_full_readiness(
                                            root=root, env_file=env_file, target=current,
                                            require_gitless_telegram=True,
                                        ).startswith("READY:")):
                                    raise ValueError("legacy_READY_flat_preflight_unproven")
                            except Exception as exc:
                                return ("BLOCKED: legacy_READY_preparation_preflight:"
                                        + type(exc).__name__ + ":" + str(exc)[:160]
                                        + "; no mutation")
                        _write_unsealed_paused_receipt(
                            journal_root, current, prior, target, "invoked",
                            trusted_uid,
                        )
                        try:
                            if prepare_ready:
                                # The existing invoked receipt fences every
                                # freeze/PAUSE/STOP side effect, even on a lost
                                # response. Reprove FLAT after closing ingress.
                                if (verify_release(root, manifest_path) != current
                                        or not _legacy_paused_backend_predates_stop(pending[0])):
                                    raise ValueError("legacy_READY_owner_changed_before_freeze")
                                owner.freeze_ingress_for_required_recovery()
                                flat = _active_required_flat_proof(db)
                                if (flat is None or flat[:2] != ("ROBOT_RUNNING", "READY")
                                        or not _legacy_paused_backend_predates_stop(pending[0])):
                                    raise ValueError("legacy_READY_flat_changed_after_freeze")
                                owner.pause_frozen_ready_for_drain(current)
                                flat = _active_required_flat_proof(db)
                                if (flat is None or flat[:2] != ("ROBOT_RUNNING", "PAUSED")
                                        or not _legacy_paused_backend_predates_stop(pending[0])):
                                    raise ValueError("legacy_PAUSED_flat_unproven")
                            if stopped_refusal:
                                # Recheck the exact old process after consuming the
                                # existing one-shot fence, before the final POST.
                                _require_unsealed_stopped_refusal(journal_root, current, prior, trusted_uid)
                                result = owner.continue_known_unsealed_shutdown(
                                    current, _UNSEALED_STOPPED_INSTANCE,
                                )
                            elif returned_refusal is not None:
                                if _prove_unsealed_shutdown_refusal(
                                    journal_root, current, prior, root=root, manifest=manifest_path,
                                    owner=owner, db=db, uid=trusted_uid,
                                ) != returned_refusal:
                                    raise ValueError("unsealed_shutdown_identity_changed")
                                result = owner.continue_known_unsealed_shutdown(
                                    current, returned_refusal[2],
                                )
                            else:
                                result = owner.continue_known_natural_drain(current)
                        except Exception as exc:
                            return ("BLOCKED: legacy_paused_continuation_unknown:"
                                    + type(exc).__name__
                                    + "; no STOP replay or retry")
                        if not (isinstance(result, ShutdownResult)
                                and result.ok is True
                                and result.runtime_stopped is True
                                and result.scope == SCOPE_ALL):
                            return ("BLOCKED: legacy_paused_completion_unproven:"
                                    + str(getattr(result, "message", "unknown"))[:180]
                                    + "; no STOP replay or retry")
                        _write_unsealed_paused_receipt(
                            journal_root, current, prior, target, "completed",
                            trusted_uid,
                        )
                elif (len(pending) == 1
                        and pending[0].name != ".stop-invoked-" + target
                        and (proven_one_flat_orphan_handoff
                             or take_closed_approved_handoff)
                        and not dual_orphan_handoff and stop is None
                        and isinstance(current, str) and len(current) == 40
                        and all(ch in "0123456789abcdef" for ch in current)
                        and pending[0].name.removeprefix(".stop-invoked-")
                            not in (current, target)):
                    # A previously failed canonical STOP can continue through
                    # the existing Flat/OPEN or TAKE-closed protected handoff,
                    # with no second canonical STOP or inferred old success.
                    # The existing recovery owns exact receipt, running release,
                    # immutable lot, PID/listener, snapshot and at-most-once
                    # handoff checks. An unknown outcome remains BLOCKED.
                    from tools.paper_stopped_approved_recovery import (
                        PartialStopBlocked, recover_one_flat_after_failed_stop,
                    )
                    try:
                        status = recover_one_flat_after_failed_stop(
                            target=target, stage=stage,
                            prior_stop=pending[0].name.removeprefix(".stop-invoked-"),
                            expected_old_sha=current, root=root,
                            transactions=journal_root, manifest=manifest_path,
                            uid=trusted_uid,
                            take_closed_approved=take_closed_approved_handoff,
                        )
                    except (PartialStopBlocked, ActivationBlocked,
                            ReleaseIdentityBlocked, OSError, ValueError) as exc:
                        return ("BLOCKED: proven_one_flat_recovery_unproven:"
                                + type(exc).__name__ + ":" + str(exc)
                                + "; no STOP replay or deployment retry")
                    return finish_frontend(status)
                else:
                    if (len(pending) != 1
                            or pending[0].name != ".stop-invoked-" + target
                            or not _confirmed_stop_receipt(
                                journal_root, target, current, uid=trusted_uid,
                            )):
                        return "BLOCKED: prior_STOP_outcome_unproven_without_install_journal; no replay"
                    (preflight or inspect_staged_release)(
                        target, stage=stage, root=root, manifest=manifest_path,
                        unit_dir=installed_units, uid=trusted_uid,
                    )
                    # An fsynced receipt documents the canonical success already
                    # observed, not a guess based on missing processes. The real
                    # installer independently reattests stopped units/listeners.
                    result = ShutdownResult(
                        SCOPE_ALL, True, "Verified prior canonical stop receipt",
                        runtime_stopped=True,
                    )
            else:
                if confirmed_stop_only:
                    return "BLOCKED: confirmed_stop_only_pending_intent_missing; no STOP"
                (preflight or inspect_staged_release)(
                    target, stage=stage, root=root, manifest=manifest_path,
                    unit_dir=installed_units, uid=trusted_uid,
                )
                # A fresh full-PAPER update must not stop a working predecessor
                # for a preset that the existing START gate will reject. Editor-only
                # recovery and continuations retain their existing semantics.
                if require_paper_preset:
                    try:
                        preset = _impulse_preset_configuration_blocker(
                            _release_preset_environment(stage, _environment(env_file)))
                    except (OSError, ValueError):
                        preset = "BLOCKED: PAPER_impulse_preset_configuration_unproven"
                    if preset is not None:
                        return preset + "; no STOP or deployment"
                # Refuse a known old MAIN unit/state blocker before consuming
                # a fresh canonical STOP intent. The actual quiesce still
                # reattests after confirmed PAPER shutdown.
                if gateway_scope:
                    try:
                        if not isinstance(current, str):
                            raise ValueError("main_gateway_predecessor_unproven")
                        _installed_gateway_phase(
                            "preflight", current, root=root, manifest=manifest_path,
                            unit_dir=installed_units, uid=trusted_uid,
                        )
                    except (OSError, ValueError) as exc:
                        return ("BLOCKED: manual_main_gateway_pre_STOP_preflight:"
                                + type(exc).__name__ + ":" + str(exc)[:160]
                                + "; no STOP or deployment")
                # Ordinary STOP is a single mutating action. The exact dual-orphan
                # fallback requires its own explicit opt-in, never implied by update.
                if stop is None:
                    # A known, live REQUIRED owner with non-FLAT/unknown
                    # durable obligations must not poison the entire release
                    # queue with a fresh one-shot STOP intent. Do not change
                    # the canonical STOP/reconcile/position safety contracts.
                    if (isinstance(current, str)
                            and not dual_orphan_handoff
                            and not proven_one_flat_orphan_handoff
                            and not take_closed_approved_handoff):
                        deferred = _pre_stop_required_nonflat_blocker(
                            current, root=root, env_file=env_file,
                        )
                        if deferred is not None:
                            return deferred
                    env = _environment(env_file)
                    if (proven_one_flat_orphan_handoff or take_closed_approved_handoff) and (
                        not isinstance(current, str)
                        or len(current) != 40
                        or any(c not in "0123456789abcdef" for c in current)
                    ):
                        return "BLOCKED: old_release_not_pinned_for_exceptional_handoff"
                    if take_closed_approved_handoff:
                        # Before creating an irreversible STOP intent, require
                        # exact old-release and immutable Flat+TAKE ownership
                        # proof. Real callback re-proves under the same writer
                        # barrier before signaling the pinned Backend PID.
                        try:
                            prechecked = build_take_closed_approved_handoff(
                                env, current, execute=False,
                            )()
                        except Exception as exc:
                            return ("BLOCKED: take_closed_pre_STOP_proof:"
                                    + type(exc).__name__ + "; no STOP intent")
                        if prechecked != (
                            "PRECHECK_ONLY: FLAT proven under writer barrier; no process action"
                        ):
                            return "BLOCKED: take_closed_pre_STOP_unproven; no STOP intent"
                    callback = build_dual_orphan_handoff(env) if dual_orphan_handoff else None
                    one_orphan = (
                        build_proven_one_flat_orphan_handoff(env, current)
                        if proven_one_flat_orphan_handoff else None
                    )
                    take_closed = (
                        build_take_closed_approved_handoff(env, current)
                        if take_closed_approved_handoff else None
                    )
                    action = RuntimeShutdown(
                        root=root, env=env, dual_orphan_handoff=callback,
                        proven_one_flat_orphan_handoff=one_orphan,
                        take_closed_approved_handoff=take_closed,
                    ).run
                else:
                    action = stop
                # Seal the irreversible STOP intent at the canonical engine's
                # transition from read-only identity probes to owner mutations.
                # A probe refusal must not poison the release journal. Injected
                # stop callbacks have no phase contract: fence before calling.
                intent_recorded = False

                def seal_stop_intent() -> bool:
                    nonlocal intent_recorded
                    if intent_recorded:
                        return False
                    intent_recorded = _record_one_shot_stop_intent(
                        journal_root, target, uid=trusted_uid, root=root,
                    )
                    return intent_recorded

                if stop is not None and not seal_stop_intent():
                    return "BLOCKED: prior_STOP_outcome_unproven_without_install_journal; no replay"
                try:
                    if stop is None:
                        result = action(SCOPE_ALL, before_mutation=seal_stop_intent)
                    else:
                        result = action(SCOPE_ALL)
                except Exception as exc:
                    # The stop may already have performed a trading/runtime action.
                    # The durable intent prevents replay; never install on an
                    # exception or try to infer completion from missing processes.
                    return ("BLOCKED: canonical_safe_stop_outcome_unknown:"
                            + type(exc).__name__ + "; no retry, no deployment")
                if not intent_recorded:
                    # Even a spurious success cannot grant install authority
                    # without the same fsynced STOP fence as before.
                    reason = getattr(result, "message", "reason_unavailable")
                    return ("BLOCKED: canonical_safe_stop_pre_mutation: "
                            + " ".join(str(reason).split())[:500]
                            + "; no STOP authorized, no deployment")
                if not (getattr(result, "ok", False) is True
                        and getattr(result, "runtime_stopped", False) is True):
                    if _known_natural_drain_failure(result):
                        # The old protected SHA must remain exact. Only a
                        # *returned* refusal gets durable deferred evidence;
                        # no inferred STOP result, no unknown POST replay.
                        if verify_release(root, manifest_path) != current:
                            return "BLOCKED: old_release_changed_after_known_drain; no retry"
                        _write_known_drain_receipt(
                            journal_root, target, current,
                            phase="deferred", uid=trusted_uid,
                        )
                    # Preserve the canonical refusal reason for the operator;
                    # never infer STOP success or authorize a replay from it.
                    reason = getattr(result, "message", None)
                    if not isinstance(reason, str) or not reason.strip():
                        reason = "reason_unavailable"
                    return (
                        "BLOCKED: canonical_safe_stop_unproven: "
                        + reason.replace(chr(10), " ").replace(chr(13), " ")[:500]
                        + "; no retry, no deployment"
                    )
                # Write the receipt only after a confirmed successful canonical
                # STOP. If this write fails, do not install or repeat STOP.
                _confirmed_stop_receipt(
                    journal_root, target, current, uid=trusted_uid, record=True,
                )
        else:
            result = None  # Already recorded protected transaction; no STOP replay.
        if gateway_scope and result is not None:
            # This non-trading worker must be stopped before replacing tracked
            # Python bytes. A confirmed canonical PAPER stop/receipt is mandatory;
            # never use a failed or unknown STOP to authorize this action.
            if not (getattr(result, "ok", False) is True
                    and getattr(result, "runtime_stopped", False) is True):
                return "BLOCKED: main_gateway_requires_confirmed_PAPER_stop"
            try:
                if not isinstance(current, str):
                    raise ValueError("main_gateway_predecessor_unproven")
                _installed_gateway_phase(
                    "quiesce", current, root=root, manifest=manifest_path,
                    unit_dir=installed_units, uid=trusted_uid,
                )
            except (OSError, ValueError) as exc:
                return ("BLOCKED: main_gateway_safe_quiescence_unproven:"
                        + type(exc).__name__ + ":" + str(exc)[:160]
                        + "; canonical STOP not retried")
        receipt = install_action(
            target, stage=stage, stopped_proof=result, root=root,
            manifest=manifest_path, unit_dir=installed_units,
            transactions=journal_root, uid=trusted_uid,
        )
        if not isinstance(receipt, str) or not receipt.startswith("INSTALLED_STOPPED:"):
            return "BLOCKED: installed_release_postcondition_unknown; do not start"
    except (ActivationBlocked, ReleaseIdentityBlocked, OSError, ValueError) as exc:
        return "BLOCKED: Gitless_switch_unproven:" + type(exc).__name__ + ":" + str(exc)
    return finish_resume()


def run_maintenance(target: str, *, root: Path = REPO, runner=subprocess.run,
                    stop=None, env_file: Path | None = None,
                    wait_seconds: float = 0, poll_seconds: float = 30,
                    clock=time.monotonic, sleep=time.sleep, readiness=None) -> str:
    if len(target) != 40 or any(char not in "0123456789abcdef" for char in target):
        return "BLOCKED: target must be an exact 40-character commit SHA"
    if wait_seconds < 0 or poll_seconds <= 0:
        return "BLOCKED: invalid waiting period"
    # An installed Gitless PAPER tree cannot be upgraded with git merge.
    # Reject this known VPS layout BEFORE attempting a live runtime stop.
    # The approved immutable-release activation must be provided by the
    # unified service path, never by hot-patching an active checkout.
    if not (root / ".git").is_dir():
        return "BLOCKED: gitless_install_requires_verified_immutable_release_switch; runtime unchanged"

    def execute(*argv: str):
        try:
            return runner(list(argv), cwd=root, capture_output=True,
                          text=True, timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def command(*argv: str) -> bool:
        reply = execute(*argv)
        return reply is not None and reply.returncode == 0

    # Preflight is read-only for runtime: do not stop a working protected
    # service to discover a dirty tree or invalid/unavailable target later.
    if not command("git", "fetch", "origin", "stable/adfb50b-forward"):
        return "BLOCKED: cannot fetch approved stable"
    # Ignore explicitly ignored runtime DB/log files but refuse any tracked
    # or untracked source change before touching an actively protected service.
    working = execute("git", "status", "--porcelain", "--untracked-files=normal")
    if working is None or working.returncode != 0 or working.stdout.strip():
        return "BLOCKED: working tree contains changes"
    branch = execute("git", "branch", "--show-current")
    if (branch is None or branch.returncode != 0
            or branch.stdout.strip() != "stable/adfb50b-forward"):
        return "BLOCKED: installed branch is not canonical stable"
    if not command("git", "merge-base", "--is-ancestor", target,
                   "origin/stable/adfb50b-forward"):
        return "BLOCKED: target is not on approved stable"
    if not command("git", "merge-base", "--is-ancestor", "HEAD", target):
        return "BLOCKED: target is not a fast-forward from installed HEAD"

    shutdown = stop if stop is not None else RuntimeShutdown(
        root=root, env=_environment(env_file)
    ).run
    # This is a trading/runtime mutation, not a health probe. An ambiguous
    # response cannot authorize a second STOP, even after a waiting period.
    # All retries/resumption must first observe exact owner/process state.
    result = shutdown(SCOPE_ALL)
    if not (result.ok and result.runtime_stopped):
        return "BLOCKED: canonical safe-stop unproven; no mutation retry; PAPER protection retained"

    if not command("git", "merge", "--ff-only", target):
        return "BLOCKED: fast-forward failed after safe-stop"
    installed = execute("git", "rev-parse", "--verify", "HEAD")
    if installed is None or installed.returncode != 0 or installed.stdout.strip() != target:
        return "BLOCKED: installed HEAD differs from approved target"
    # The target release owns this narrow helper. Reload and prove all three
    # installed units are loaded/stopped before any conditional reset-failed.
    # Do not start the PAPER core after an ambiguous systemd preparation.
    if not command(*PREFIX, str(root / "venv/bin/python"), "-m",
                   "tools.vps_systemd_unit_prepare"):
        return "BLOCKED: PAPER systemd units not proven ready; no start attempted"
    if not command(*PREFIX, "systemctl", "start", SERVICE):
        return "BLOCKED: PAPER core start failed; no admission bypass attempted"
    return _paper_full_readiness(root=root, env_file=env_file, readiness=readiness,
                                 target=target)


# These are existing PAPER opt-ins, not a new strategy policy. Keep their
# defaults and owner revocation intact. Only prove configuration; never
# manufacture consent by writing env.
_IMPULSE_PRESET_KEYS = (
    "BYBITSCANNER_ROBOT_PATTERN_FLOW_PAPER_AUTO",
    "BYBITSCANNER_ROBOT_IMPULSE_EARLY_PAPER_AUTO",
)


_BOX_CAPTURE = "BYBITSCANNER_BOX_PASSIVE_CAPTURE_PAPER"
_BOX_IMPULSE = "BYBITSCANNER_BOX_IMPULSE_LIMIT_PAPER"
_BOX_LIQUIDATION = "BYBITSCANNER_BOX_LIQUIDATION_CAPTURE_PAPER"
_WEDGE_REMAINDER = "BYBITSCANNER_ROBOT_WEDGE_REMAINDER_CATAPULT_PAPER_AUTO"
_RELEASE_PRESET_KEYS = (*_IMPULSE_PRESET_KEYS, _BOX_CAPTURE, _BOX_IMPULSE,
                        _BOX_LIQUIDATION, _WEDGE_REMAINDER)


def _release_preset_environment(root: Path, env) -> dict[str, str]:
    """Resolve the approved defaults from the exact release's tracked unit.

    Systemd EnvironmentFile assignments override Environment defaults. Never
    modify the owner file or infer an opt-in for a legacy release.
    """
    effective = dict(env)
    unit = root / "deploy/systemd/bybitscanner-paper-backend.service"
    if not unit.exists() and not unit.is_symlink():
        return effective
    if unit.is_symlink() or not unit.is_file():
        raise ValueError("PAPER release preset unit unproven")
    lines = unit.read_text(encoding="utf-8").splitlines()
    for key in (_BOX_IMPULSE, _BOX_LIQUIDATION, _WEDGE_REMAINDER):
        prefix = "Environment=" + key + "="
        assignments = [line.strip() for line in lines if line.strip().startswith(prefix)]
        if assignments == [prefix + "1"]:
            effective.setdefault(key, "1")
        elif assignments:
            raise ValueError("PAPER release preset declaration unproven")
    return effective


def _read_impulse_process_env(pid: int) -> dict[str, str]:
    # /proc contains secrets. Extract only this allowlist, never expose raw
    # environment bytes, runner stdout, or rejected values in a receipt.
    keys = (*_RELEASE_PRESET_KEYS, "BYBITSCANNER_BUILD_SHA")
    allowed = {key.encode("ascii"): key for key in keys}
    result = {}
    for entry in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
        key, sep, value = entry.partition(b"=")
        if key not in allowed:
            continue
        name = allowed[key]
        if not sep or name in result:
            raise ValueError("ambiguous_PAPER_process_environment")
        result[name] = value.decode("ascii")
    return result


def _impulse_preset_configuration_blocker(env) -> str | None:
    """Validate saved opt-ins and their production wiring prerequisites."""
    expected = tuple(env.get(key, "0") for key in _IMPULSE_PRESET_KEYS)
    if any(value not in ("0", "1") for value in expected) or expected == ("0", "1"):
        return "BLOCKED: PAPER_impulse_preset_invalid; no automatic override"
    if any(env.get(key, "0") not in ("0", "1") for key in _RELEASE_PRESET_KEYS):
        return "BLOCKED: PAPER_impulse_preset_invalid; no automatic override"
    flow, early = expected
    capture = env.get(_BOX_CAPTURE, "0")
    if ((env.get(_BOX_IMPULSE, "0") == "1"
         or env.get(_BOX_LIQUIDATION, "0") == "1")
            and (flow != "1" or capture != "1")):
        return "BLOCKED: PAPER_impulse_preset_invalid; Box source prerequisites missing"
    if env.get(_WEDGE_REMAINDER, "0") == "1" and (flow, early) != ("1", "1"):
        return "BLOCKED: PAPER_impulse_preset_invalid; Wedge source prerequisites missing"
    return None


def _impulse_preset_blocker(env, target: str) -> str | None:
    """Attest the explicitly saved impulse settings on the exact PAPER owner.

    Systemd already loads paper.env on each legitimate Backend start. Never
    rewrite it, enable an absent opt-in or restart a running owner for config.
    Legacy units without release defaults retain prior semantics.
    """
    if not any(key in env for key in _RELEASE_PRESET_KEYS):
        return None
    invalid = _impulse_preset_configuration_blocker(env)
    if invalid is not None:
        return invalid
    expected = tuple(env.get(key, "0") for key in _RELEASE_PRESET_KEYS)
    from tools.flat_paper_recovery_transition import (
        FlatRecoveryBlocked, _service_pid, _process_start_token,
        _has_exact_local_listener,
    )
    try:
        pid = _service_pid()
        token = _process_start_token(pid)
        if not _has_exact_local_listener(pid):
            raise ValueError("PAPER_listener_unproven")
        running = _read_impulse_process_env(pid)
        if (_service_pid() != pid or _process_start_token(pid) != token
                or not _has_exact_local_listener(pid)
                or running.get("BYBITSCANNER_BUILD_SHA") != target):
            raise ValueError("PAPER_process_identity_changed")
        actual = tuple(running.get(key, "0") for key in _RELEASE_PRESET_KEYS)
        if actual != expected:
            return "BLOCKED: PAPER_impulse_preset_not_loaded; preserve current Backend"
    except (FlatRecoveryBlocked, OSError, ValueError, subprocess.SubprocessError):
        return "BLOCKED: PAPER_impulse_preset_process_unproven; preserve current Backend"
    return None


def _paper_full_readiness(*, root: Path, env_file: Path | None, readiness=None,
                          target: str | None = None,
                          require_gitless_telegram: bool = False,
                          component_report: dict[str, str] | None = None) -> str:
    # The oneshot says only that startup was requested; do not report READY
    # unless the PAPER backend has independently proven its safety.
    if component_report is not None:
        component_report.update(paper_core="UNPROVEN", telegram="UNPROVEN")
    from tools.runtime_intent import Unreachable, expected_database_identity, http_get
    try:
        health = http_get("http://127.0.0.1:8765/api/health", 5)
        protection = http_get("http://127.0.0.1:8765/api/robot/protection-health", 5)
        scanner = http_get("http://127.0.0.1:8765/api/scanner/status", 5)
        autopilot = http_get("http://127.0.0.1:8765/api/robot/autopilot", 5)
        h, p, s, a = (reply.json() for reply in
                       (health, protection, scanner, autopilot))
        if not all(reply.status == 200 for reply in
                   (health, protection, scanner, autopilot)):
            raise ValueError("backend verification endpoint failed")
        if not all(isinstance(payload, dict) for payload in (h, p, s, a)):
            raise ValueError("malformed PAPER readiness evidence")
        if (h.get("ok") is not True or h.get("component") != "paper_backend"
                or any(payload.get("ok") is not True for payload in (p, s, a))
                or h.get("mode") != "paper" or h.get("paper_live_safe") is not True
                or h.get("robot_admission_ready") is not True
                or h.get("scanner_acceptance_ready") is not True
                or (target is not None and h.get("build_sha") != target)
                or p.get("healthy") is not True
                or s.get("mode") != "SCANNER_RUNNING"
                or a.get("mode") != "PAPER_AUTO"
                or a.get("trading_account_id") != {"value": "paper"}):
            raise ValueError("PAPER state not ready")
    except (Unreachable, ValueError, KeyError, OSError, TypeError):
        return "BLOCKED: PAPER core started but PAPER_AUTO/protection readiness not proven; do not enable new admission"
    # Both the checkout path and Gitless installer must prove the same PAPER
    # DB identity as the running Backend. Service health alone is not ownership.
    identity_block = ("BLOCKED: Gitless_PAPER_Telegram_or_database_identity_unproven"
                      if require_gitless_telegram
                      else "BLOCKED: PAPER_backend_database_identity_unproven")
    try:
        env = _environment(env_file)
        expected = expected_database_identity(root, env)
        if h.get("database_identity") != expected:
            return identity_block
        if target is not None:
            preset = _impulse_preset_blocker(_release_preset_environment(root, env), target)
            if preset is not None:
                return preset
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return identity_block
    # An enabled Autopilot is not proof that Robot can admit trades.
    # Read the canonical durable state without mutating the PAPER DB.
    try:
        if readiness is not None:
            if not readiness():
                raise ValueError("Robot readiness rejected")
        else:
            from tools.stop_robot_runtime import _database_path
            db = _database_path(root, _environment(env_file))
            with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
                row = conn.execute(
                    "SELECT mode, recovery_status FROM robot_runtime_state "
                    "WHERE trading_account_id='paper'"
                ).fetchone()
            if row != ("ROBOT_RUNNING", "READY"):
                raise ValueError("Robot is not READY")
            if _environment(env_file).get("BYBITSCANNER_STOP_REENTRY_AUTO") != "1":
                raise ValueError("STOP reentry is not enabled")
    except Exception:
        return "BLOCKED: PAPER core started but Robot READY/reentry not proven"
    # Only after all canonical trading safety proofs have succeeded may the
    # read-only status identify an independent PAPER core as READY. The
    # existing full-release gate still rejects non-ready/unknown Telegram.
    if component_report is not None:
        component_report["paper_core"] = "READY"
    if require_gitless_telegram:
        if component_report is None:
            if not _editor_telegram_ready(expected):
                return identity_block
        else:
            status = _editor_telegram_status(expected)
            component_report["telegram"] = status
            if status != "READY":
                return identity_block
    return "READY: exact HEAD, PAPER-only, Robot, Scanner, PAPER_AUTO, reentry and protection confirmed"


def _sealed_degraded_core(*, root: Path, env_file: Path | None,
                          target: str, report: dict) -> bool:
    """Current component proof AND historical ordinary release entitlement.

    The receipt is never a substitute for live protection/Robot readiness.
    """
    if report != {"paper_core": "READY", "telegram": "NOT_READY"}:
        return False
    from tools.runtime_intent import expected_database_identity
    from tools.vps_gitless_release_activate import ActivationBlocked, TRANSACTIONS
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release

    try:
        identity = expected_database_identity(root, _environment(env_file))
        return (verify_release(root) == target
                and _ordinary_core_frozen_receipt(TRANSACTIONS, target, uid=0)
                and _telegram_degraded_owner(root, identity))
    except (ActivationBlocked, ReleaseIdentityBlocked, OSError, ValueError,
            TypeError, sqlite3.Error):
        return False


def _paper_update_readiness(*, root: Path, env_file: Path | None,
                            target: str) -> str:
    """Full proof first; accept only the explicitly proven transport degradation."""
    report = {}
    proof = _paper_full_readiness(
        root=root, env_file=env_file, target=target,
        require_gitless_telegram=True, component_report=report,
    )
    if proof.startswith("READY:"):
        return proof
    if _sealed_degraded_core(root=root, env_file=env_file, target=target, report=report):
        return _CORE_RUNNING
    return proof


def _paper_start_quiescence_blocker(root: Path, env_file: Path | None) -> str | None:
    """Never re-enable PAPER_AUTO on unresolved incident owners or entry ideas.

    EDITOR_ONLY remains usable for canonical reconciliation. The existing
    oneshot may resume trading only after durable STOPPED/PAUSED/READY evidence
    and all old entry/exit ownership is fully retired. Canonical reconcile
    succeeds into PAUSED; the existing runtime intent owns PAUSED -> READY.
    No SQL mutations.
    """
    from tools.stop_robot_runtime import _database_path
    db = _database_path(root, _environment(env_file))
    if not db.is_file() or db.is_symlink():
        return "database_missing_or_symlink"
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        states = conn.execute(
            "SELECT mode, recovery_status FROM robot_runtime_state "
            "WHERE trading_account_id='paper'"
        ).fetchall()
        if len(states) != 1 or tuple(states[0]) not in (
            ("ROBOT_STOPPED", "ROBOT_STOPPED"),
            ("ROBOT_RUNNING", "PAUSED"),
            ("ROBOT_RUNNING", "READY"),
        ):
            return "robot_state_not_quiescent"
        # Robot ledgers can be empty while a separate manual PAPER position
        # remains open. Never restart ingress on that unprotected exposure.
        positions = conn.execute(
            "SELECT symbol, side, quantity, sync_state FROM position_projections "
            "WHERE trading_account_id='paper'"
        ).fetchall()
        for symbol, side, raw_quantity, sync_state in positions:
            try:
                quantity = Decimal(str(raw_quantity))
            except (ValueError, ArithmeticError):
                return "position_quantity_invalid"
            if (not symbol or side != "Flat" or not quantity.is_finite()
                    or quantity != 0 or sync_state not in ("synced", "synchronized")):
                return "position_not_flat_synchronized"
        for table, condition in (
            ("robot_trades", "exit_time_ms IS NULL"),
            ("robot_candidates",
             "status IS NULL OR status NOT IN "
             "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED')"),
            ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')"),
            ("trading_commands",
             "current_state IS NULL OR current_state NOT IN "
             "('filled','cancelled','amended','rejected','failed','owner_attested_closed')"),
            ("paper_protection_obligations", "status IS NULL OR status != 'RESOLVED'"),
            ("reconciliation_checkpoints", "completed_at_ms IS NULL"),
        ):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id='paper' "
                f"AND ({condition}) LIMIT 1"
            ).fetchone() is not None:
                return "unresolved_ledger:" + table
    return None



def _paper_start_quiescent(root: Path, env_file: Path | None) -> bool:
    return _paper_start_quiescence_blocker(root, env_file) is None


def _editor_robot_state(root: Path, env_file: Path | None) -> tuple[str, str] | None:
    """Read the exact durable Robot mode; unknown is never an incident."""
    from tools.stop_robot_runtime import _database_path

    db = _database_path(root, _environment(env_file))
    if not db.is_file() or db.is_symlink():
        return None
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT mode, recovery_status FROM robot_runtime_state "
            "WHERE trading_account_id='paper'"
        ).fetchall()
        return tuple(rows[0]) if len(rows) == 1 else None


def _resume_stopped_editor_paper(
    target: str, identity: str, *, root: Path, env_file: Path | None,
    wait_seconds: float = 8.0, clock=time.monotonic, sleep=time.sleep,
    allow_degraded_telegram: bool = False,
) -> str:
    """Allow bounded read-only settling, then one existing guarded START.

    Never send an incident reconcile for STOPPED, never retry a mutation,
    and never treat an ownership blocker as permission to clear that owner.
    """
    deadline = clock() + max(0, wait_seconds)
    while True:
        if _editor_robot_state(root, env_file) != ("ROBOT_STOPPED", "ROBOT_STOPPED"):
            return "BLOCKED: editor_stopped_Robot_state_changed; START_not_attempted"
        blocker = _paper_start_quiescence_blocker(root, env_file)
        if blocker is None:
            if (_durable_editor_freeze(root, env_file) != identity
                    or not (_editor_runtime_ready(target, identity)
                            or (allow_degraded_telegram and _editor_core_frozen(
                                target, identity, root=root, env_file=env_file)))):
                return "BLOCKED: editor_stopped_identity_or_freeze_changed; START_not_attempted"
            return _start_active_stopped_paper(
                target, root=root, env_file=env_file,
                **({"allow_degraded_telegram": True} if allow_degraded_telegram else {}),
            )
        remaining = deadline - clock()
        if remaining <= 0:
            return "BLOCKED: editor_stopped_quiescence:" + blocker + "; START_not_attempted"
        sleep(min(0.5, remaining))


def _editor_retire_inert_approvals(root: Path, env_file: Path | None) -> bool | None:
    """Retire proven inert APPROVED ideas via the existing canonical Robot STOP.

    None: not in PAUSED (reconcile may be needed); False: unsafe or unknown
    PAUSED/STOP outcome (do not replay reconcile); True: STOP and quiescence
    confirmed. No new candidate lifecycle writer or incident-specific IDs.
    """
    from tools.stop_robot_runtime import _database_path, _environment, _post_robot_json
    from terminal.application.robot_control import stop_robot

    db = _database_path(root, _environment(env_file))
    if not db.is_file() or db.is_symlink():
        return False
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                return False
            state = conn.execute(
                "SELECT mode, recovery_status FROM robot_runtime_state "
                "WHERE trading_account_id='paper'"
            ).fetchall()
            if state != [("ROBOT_RUNNING", "PAUSED")]:
                return None
            scanner = conn.execute(
                "SELECT mode FROM scanner_runtime_state WHERE trading_account_id='paper'"
            ).fetchall()
            autopilot = conn.execute(
                "SELECT mode FROM robot_autopilot_state WHERE trading_account_id='paper'"
            ).fetchall()
            if scanner != [("SCANNER_STOPPED",)] or autopilot != [("OFF",)]:
                return False
            positions = conn.execute(
                "SELECT symbol, side, quantity, sync_state FROM position_projections "
                "WHERE trading_account_id='paper'"
            ).fetchall()
            if not positions:
                return False
            for symbol, side, raw, sync in positions:
                quantity = Decimal(str(raw))
                if (not symbol or side != "Flat" or not quantity.is_finite()
                        or quantity != 0 or sync not in ("synced", "synchronized")):
                    return False
            candidates = conn.execute(
                "SELECT candidate_id, symbol, status, approved_at_ms "
                "FROM robot_candidates WHERE trading_account_id='paper' "
                "AND (status IS NULL OR status NOT IN "
                "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED'))"
            ).fetchall()
            if (not candidates
                    or len({row[0] for row in candidates}) != len(candidates)
                    or len({row[1] for row in candidates}) != len(candidates)
                    or any(not isinstance(cid, str) or not cid
                           or not isinstance(symbol, str) or not symbol
                           or status != "APPROVED"
                           or type(approved) is not int or approved <= 0
                           for cid, symbol, status, approved in candidates)):
                return False
            # Historical fills before approval are not new entry work.
            # A later fill/order/command/trade must instead block the STOP path.
            for cid, symbol, _, approved in candidates:
                if (conn.execute(
                    "SELECT 1 FROM executions WHERE trading_account_id='paper' "
                    "AND symbol=? AND (exchange_timestamp_ms IS NULL "
                    "OR exchange_timestamp_ms>=?) LIMIT 1",
                    (symbol, approved),
                ).fetchone() is not None or conn.execute(
                    "SELECT 1 FROM paper_limit_orders WHERE trading_account_id='paper' "
                    "AND symbol=? AND (created_at_ms IS NULL "
                    "OR created_at_ms>=?) LIMIT 1",
                    (symbol, approved),
                ).fetchone() is not None or conn.execute(
                    "SELECT 1 FROM trading_commands WHERE trading_account_id='paper' "
                    "AND symbol=? AND (created_at_ms IS NULL "
                    "OR created_at_ms>=?) LIMIT 1",
                    (symbol, approved),
                ).fetchone() is not None or conn.execute(
                    "SELECT 1 FROM robot_trades WHERE trading_account_id='paper' "
                    "AND candidate_id=? LIMIT 1",
                    (cid,),
                ).fetchone() is not None):
                    return False
            for table, condition in (
                ("robot_trades", "exit_time_ms IS NULL"),
                ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')"),
                ("trading_commands", "current_state IS NULL OR current_state NOT IN "
                 "('filled','cancelled','amended','rejected','failed','owner_attested_closed')"),
                ("paper_protection_obligations", "status IS NULL OR status != 'RESOLVED'"),
                ("reconciliation_checkpoints", "completed_at_ms IS NULL"),
            ):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE trading_account_id='paper' "
                    f"AND ({condition}) LIMIT 1"
                ).fetchone() is not None:
                    return False
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError):
        return False

    # One canonical operation, including its own safety checks and synchronous
    # candidate terminalization. No direct SQLite writes or repeated STOP.
    try:
        stop_robot(http_post=_post_robot_json, database_path=db)
    except Exception:
        return False  # STOP may have committed: never replay it here.
    return _paper_start_quiescent(root, env_file)

def _editor_flat_reconcile_preflight(root: Path, env_file: Path | None) -> bool:
    """Read-only, incident-scoped proof before invoking owner Robot reconciliation.

    No candidate/order is retired here. Never reconcile under live exposure,
    working LIMIT or unresolved dispatch. Only the old JASMY/FLOW orphan
    identities and exact six frozen entry ideas are eligible.
    """
    from tools.stop_robot_runtime import _database_path
    from tools.paper_incident_approvals import (
        IDLE_APPROVALS, JASMY_CANDIDATE_ID, JASMY_TRADE_ID,
        prove_six_inert_approvals,
    )
    from tools.flat_paper_recovery_gate import FlatRecoveryBlocked

    expected_symbols = frozenset({"JASMYUSDT", "FLOWUSDT"})
    frozen_symbols = frozenset(IDLE_APPROVALS)
    path = _database_path(root, _environment(env_file))
    if not path.is_file() or path.is_symlink():
        return False
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            return False
        states = conn.execute(
            "SELECT mode, recovery_status FROM robot_runtime_state "
            "WHERE trading_account_id='paper'"
        ).fetchall()
        if [tuple(x) for x in states] != [("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")]:
            return False
        scanner = conn.execute(
            "SELECT mode FROM scanner_runtime_state WHERE trading_account_id='paper'"
        ).fetchall()
        autopilot = conn.execute(
            "SELECT mode FROM robot_autopilot_state WHERE trading_account_id='paper'"
        ).fetchall()
        if scanner != [("SCANNER_STOPPED",)] or autopilot != [("OFF",)]:
            return False
        positions = conn.execute(
            "SELECT symbol, side, quantity, sync_state FROM position_projections "
            "WHERE trading_account_id='paper'"
        ).fetchall()
        if not positions:
            return False
        for symbol, side, raw_quantity, sync in positions:
            quantity = Decimal(str(raw_quantity))
            if (not symbol or side != "Flat" or not quantity.is_finite()
                    or quantity != 0 or sync not in ("synced", "synchronized")):
                return False
        trades = conn.execute(
            "SELECT trade_id, candidate_id, symbol FROM robot_trades "
            "WHERE trading_account_id='paper' AND exit_time_ms IS NULL"
        ).fetchall()
        if (len(trades) != 2
                or len({trade_id for trade_id, _, _ in trades}) != 2
                or len({cid for _, cid, _ in trades}) != 2
                or {symbol for _, _, symbol in trades} != expected_symbols
                or any((trade_id, cid) != (JASMY_TRADE_ID, JASMY_CANDIDATE_ID)
                       for trade_id, cid, symbol in trades if symbol == "JASMYUSDT")):
            return False
        for _, _, symbol in trades:
            if sum(position[0] == symbol for position in positions) != 1:
                return False
        rows = conn.execute(
            "SELECT candidate_id, symbol, status, approved_at_ms FROM robot_candidates "
            "WHERE trading_account_id='paper' "
            "AND (status IS NULL OR status NOT IN "
            "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED'))"
        ).fetchall()
        open_owners = {(candidate_id, symbol, "OPEN") for _, candidate_id, symbol in trades}
        approvals = [row for row in rows if row[2] == "APPROVED"]
        if (len(rows) != len(trades) + len(approvals)
                or len(set(rows)) != len(rows)
                or {(cid, sym, status) for cid, sym, status, _ in rows if status == "OPEN"}
                   != open_owners
                or len({sym for _, sym, _, _ in approvals}) != len(approvals)
                or any(sym not in frozen_symbols for _, sym, _, _ in approvals)):
            return False
        if approvals:
            # The same immutable six-owner proof used by the protected
            # handoff must hold before canonical reconciliation can run.
            # Reusing it here prevents a candidate that merely shares a
            # symbol from receiving the old incident's authority.
            try:
                prove_six_inert_approvals(conn, approvals, positions)
            except (FlatRecoveryBlocked, sqlite3.Error, ValueError, TypeError):
                return False
        for table, condition in (
            ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')"),
            ("trading_commands",
             "current_state IS NULL OR current_state NOT IN "
             "('filled','cancelled','amended','rejected','failed','owner_attested_closed')"),
            ("paper_protection_obligations", "status IS NULL OR status != 'RESOLVED'"),
            ("reconciliation_checkpoints", "completed_at_ms IS NULL"),
        ):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE trading_account_id='paper' "
                f"AND ({condition}) LIMIT 1"
            ).fetchone() is not None:
                return False
    return True


def _record_editor_reconcile_once(
    target: str, identity: str, *, journal_root: Path | None = None,
    trusted_uid: int = 0,
) -> bool:
    """Fsync one protected one-shot owner intent. Unknown result cannot replay."""
    from tools.vps_gitless_release_activate import (
        TRANSACTIONS, _sync_directory, _trusted_file,
    )
    root = journal_root or TRANSACTIONS
    journal = root / target
    if (not root.is_dir() or root.is_symlink()
            or root.stat().st_uid != trusted_uid or root.stat().st_mode & 0o077
            or not journal.is_dir() or journal.is_symlink()
            or journal.stat().st_uid != trusted_uid
            or journal.stat().st_mode & 0o077
            or _trusted_file(journal / "editor-ready", trusted_uid) != target.encode("ascii")):
        return False
    marker = journal / "robot-reconcile-invoked"
    if marker.exists() or marker.is_symlink():
        return False
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as stream:
        stream.write((target + "\n" + identity + "\n").encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(journal)
    return True


def _editor_reconcile_once(
    target: str, identity: str, *, root: Path, env_file: Path | None,
) -> str | None:
    """One canonical owner reconcile; never retry a POST with unknown outcome."""
    from tools.runtime_intent import http_post_json
    try:
        if not _editor_flat_reconcile_preflight(root, env_file):
            return "BLOCKED: Editor_Robot_reconcile_preflight_unproven; PAPER_START_not_attempted"
        if not _record_editor_reconcile_once(target, identity):
            return "BLOCKED: prior_Editor_Robot_reconcile_outcome_unknown; no_replay"
        response = http_post_json("http://127.0.0.1:8765/api/robot/reconcile", {}, 180.0)
        if response.status != 200:
            return "BLOCKED: canonical_Editor_Robot_reconcile_failed; no_replay"
        body = response.json()
        if (not isinstance(body, dict) or body.get("ok") is not True
                or body.get("success") is not True):
            return "BLOCKED: canonical_Editor_Robot_reconcile_not_proven; no_replay"
        # Do not infer success from an HTTP 200 or from a partial candidate
        # terminalization; actual durable postconditions are checked next.
        return None
    except Exception:
        return "BLOCKED: Editor_Robot_reconcile_outcome_unknown; no_replay"


def start_installed_paper_from_editor(
    target: str, *, root: Path = REPO, env_file: Path | None = None,
    runner=subprocess.run, editor_status: str,
    allow_degraded_telegram: bool = False,
) -> str:
    """Use existing owner PAPER oneshot only after verified Editor recovery."""
    if not editor_status.startswith("READY:"):
        return "BLOCKED: editor_only_not_ready; PAPER start not attempted"
    # Exact installed source is re-proved immediately before trading activation.
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
    try:
        if verify_release(root) != target:
            return "BLOCKED: installed_release_differs_from_approved_target"
        identity = _durable_editor_freeze(root, env_file)
        if editor_status == _CORE_FROZEN:
            from tools.vps_gitless_release_activate import TRANSACTIONS
            if (not allow_degraded_telegram
                    or not _ordinary_core_frozen_receipt(TRANSACTIONS, target, uid=0)
                    or not _editor_core_frozen(target, identity, root=root, env_file=env_file)):
                return "BLOCKED: degraded_core_start_proof_unproven"
        elif not _editor_runtime_ready(target, identity):
            return "BLOCKED: editor_only_runtime_not_proven"
        preset = _impulse_preset_blocker(
            _release_preset_environment(root, _environment(env_file)), target)
        if preset is not None:
            return preset
        state = _editor_robot_state(root, env_file)
        if state == ("ROBOT_STOPPED", "ROBOT_STOPPED"):
            return _resume_stopped_editor_paper(
                target, identity, root=root, env_file=env_file,
                **({"allow_degraded_telegram": True}
                   if editor_status == _CORE_FROZEN else {}),
            )
        if editor_status == _CORE_FROZEN:
            return "BLOCKED: degraded_core_requires_stopped_Robot"
        if state not in (
            ("ROBOT_RUNNING", "PAUSED"), ("ROBOT_RUNNING", "READY"),
            ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"),
        ):
            return "BLOCKED: editor_Robot_state_unproven; START_not_attempted"
        if not _paper_start_quiescent(root, env_file):
            # Resume the *observed* phase. A prior successful reconcile may
            # have left PAUSED with inert APPROVED rows; it cannot be replayed.
            retired = _editor_retire_inert_approvals(root, env_file)
            if retired is False:
                return "BLOCKED: PAPER_Robot_STOP_outcome_unknown_or_unproven; no_replay"
            if retired is None:
                outcome = _editor_reconcile_once(
                    target, identity, root=root, env_file=env_file,
                )
                if outcome is not None:
                    return outcome
                if (_durable_editor_freeze(root, env_file) != identity
                        or not _editor_runtime_ready(target, identity)):
                    return "BLOCKED: PAPER_editor_identity_changed_after_reconcile"
                if not _paper_start_quiescent(root, env_file):
                    retired = _editor_retire_inert_approvals(root, env_file)
                    if retired is not True:
                        return "BLOCKED: PAPER_stale_owners_after_reconcile; START_not_attempted"
            # Re-prove frozen ingress and complete ownership after the
            # actual canonical STOP, before starting the PAPER core.
            if (_durable_editor_freeze(root, env_file) != identity
                    or not _editor_runtime_ready(target, identity)
                    or not _paper_start_quiescent(root, env_file)):
                return "BLOCKED: PAPER_post_transition_reproof_failed; START_not_attempted"
    except (ReleaseIdentityBlocked, OSError, ValueError, sqlite3.Error):
        return "BLOCKED: editor_only_release_or_freeze_unproven"
    try:
        response = runner(
            [*PREFIX, "systemctl", "start", SERVICE],
            cwd=root, capture_output=True, text=True, timeout=300, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "BLOCKED: PAPER_core_start_outcome_unknown; no replay"
    if response.returncode != 0:
        return "BLOCKED: PAPER_core_start_failed; no replay"
    # The existing oneshot owns Scanner, Robot and PAPER_AUTO transitions;
    # these independent postconditions must also prove the exact release.
    return _paper_full_readiness(
        root=root, env_file=env_file, target=target,
        require_gitless_telegram=True,
    )


def _start_active_stopped_paper(
    target: str, *, root: Path, env_file: Path | None,
    trusted_uid: int = 0,
    allow_degraded_telegram: bool = False,
) -> str:
    """Owner START for an already-live exact PAPER backend with a stopped Robot.

    No systemd restart/STOP, SQLite writes or direct Autopilot toggle.
    Gate each single canonical intent on proven clean ownership and stable
    backend identity. Ambiguous effects are never replayed.
    """
    from tools.runtime_intent import (
        INTENT_TIMEOUT_S, expected_database_identity, http_get, http_post_json,
    )
    from tools.stop_robot_runtime import _database_path
    from tools.vps_paper_auto_start import (
        StartupBlocked, enable_from_authorized_start,
    )
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
    from tools.vps_gitless_release_activate import TRANSACTIONS, _sync_directory

    env = _environment(env_file)
    if not env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN"):
        from tools.vps_check import OWNER_ENV_FILE, parse_env_file
        try:
            if OWNER_ENV_FILE.is_file() and not OWNER_ENV_FILE.is_symlink():
                env.update(parse_env_file(OWNER_ENV_FILE))
        except OSError:
            pass
    if (env.get("BYBITSCANNER_VPS_PAPER_AUTO_ON_START") != "1"
            or len(env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN", "").strip()) < 32):
        return "BLOCKED: active_stopped_PAPER_owner_authority_unproven; no_mutation"

    db = _database_path(root, env)
    expected_state = ("ROBOT_STOPPED", "ROBOT_STOPPED", None)
    try:
        if verify_release(root) != target:
            return "BLOCKED: active_stopped_PAPER_release_changed; no_mutation"
        identity = expected_database_identity(root, env)

        def get(path: str) -> dict:
            reply = http_get("http://127.0.0.1:8765" + path, 5)
            body = reply.json()
            if (reply.status != 200 or not isinstance(body, dict)
                    or body.get("ok") is not True):
                raise ValueError("unproven PAPER response")
            return body

        health = get("/api/health")
        instance = health.get("process_instance_id")
        if (health.get("component") != "paper_backend"
                or health.get("mode") != "paper"
                or health.get("build_sha") != target
                or health.get("database_identity") != identity
                or health.get("paper_live_safe") is not True
                or not isinstance(instance, str) or not instance):
            return "BLOCKED: active_stopped_PAPER_backend_identity_unproven; no_mutation"

        def backend_same() -> bool:
            h = get("/api/health")
            return (h.get("process_instance_id") == instance
                    and h.get("build_sha") == target
                    and h.get("database_identity") == identity
                    and h.get("paper_live_safe") is True
                    and h.get("mode") == "paper")

        # Stronger than the incident-specific flat proof: also reject all
        # nonterminal candidates, including APPROVED entry ideas.
        if (not _paper_start_quiescent(root, env_file)
                or _active_required_flat_proof(db) != expected_state
                or get("/api/scanner/status").get("mode") != "SCANNER_STOPPED"
                or get("/api/robot/autopilot").get("mode") != "OFF"
                or not (_editor_telegram_ready(identity)
                        or (allow_degraded_telegram
                            and _ordinary_core_frozen_receipt(TRANSACTIONS, target, uid=trusted_uid)
                            and _telegram_degraded_owner(root, identity)))):
            return "BLOCKED: active_stopped_PAPER_ownership_or_editor_unproven; no_mutation"

        def protection_quiescent() -> bool:
            protection = get("/api/robot/protection-health")
            ingress = protection.get("ingress")
            recent = protection.get("ingress_recent")
            return (protection.get("healthy") is True
                    and protection.get("unhealthy_symbols") == {}
                    and protection.get("covered_symbols") in ([], ())
                    and protection.get("armed_symbols") in ([], ())
                    and protection.get("coverage_roles") == {}
                    and isinstance(ingress, dict)
                    and type(ingress.get("current_pending")) is int
                    and ingress["current_pending"] == 0
                    and isinstance(recent, dict)
                    and type(recent.get("current_pending")) is int
                    and recent["current_pending"] == 0)

        if not protection_quiescent():
            return "BLOCKED: active_stopped_PAPER_protection_or_ingress_unproven; no_mutation"
        if (not backend_same() or not _paper_start_quiescent(root, env_file)
                or _active_required_flat_proof(db) != expected_state):
            return "BLOCKED: active_stopped_PAPER_prestart_state_changed; no_mutation"

        # Durable one-shot fence before sending any state-changing intent.
        # A lost response cannot be retried with another owner request UUID.
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                "SELECT mode, recovery_status, reason, version, updated_at_ms "
                "FROM robot_runtime_state WHERE trading_account_id='paper'"
            ).fetchall()
        if (len(rows) != 1 or tuple(rows[0][:3]) != expected_state
                or type(rows[0][3]) is not int or type(rows[0][4]) is not int):
            return "BLOCKED: active_stopped_PAPER_state_version_unproven; no_mutation"
        if (not TRANSACTIONS.is_dir() or TRANSACTIONS.is_symlink()
                or TRANSACTIONS.stat().st_uid != trusted_uid
                or TRANSACTIONS.stat().st_mode & 0o077):
            return "BLOCKED: active_stopped_PAPER_owner_journal_unproven; no_mutation"
        key = hashlib.sha256(("\\n".join((
            target, identity, str(rows[0][3]), str(rows[0][4]),
        ))).encode("utf-8")).hexdigest()
        marker = TRANSACTIONS / (".robot-stopped-start-" + key)
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as receipt:
            receipt.write(b"ONE_SHOT_OWNER_STOPPED_START_INTENT\\n")
            receipt.flush()
            os.fsync(receipt.fileno())
        _sync_directory(TRANSACTIONS)

        def post_intent(intent: str) -> dict | None:
            reply = http_post_json(
                "http://127.0.0.1:8765/api/runtime/intent",
                # ROBOT may legitimately exceed the generic owner wait.
                # Use the canonical intent transport budget for this one
                # fenced call; the SCANNER timeout and all gates stay intact.
                {"intent": intent}, INTENT_TIMEOUT_S if intent == "ROBOT" else 30,
            )
            body = reply.json()
            return body if (reply.status == 200
                            and isinstance(body, dict)
                            and body.get("ok") is True) else None

        def robot_commit_observed() -> bool:
            # Only the already-fenced ROBOT call may use this read-only
            # continuation, and only on a missing transport response.
            # A returned refusal never qualifies. No ROBOT call is replayed.
            if (not backend_same()
                    or not _paper_start_quiescent(root, env_file)
                    or _active_required_flat_proof(db) != ("ROBOT_RUNNING", "READY", None)
                    or get("/api/scanner/status").get("mode") != "SCANNER_STOPPED"
                    or get("/api/robot/autopilot").get("mode") != "OFF"
                    or not protection_quiescent()):
                return False
            with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
                conn.execute("PRAGMA query_only=ON")
                observed = conn.execute(
                    "SELECT mode, recovery_status, reason, version, updated_at_ms "
                    "FROM robot_runtime_state WHERE trading_account_id='paper'"
                ).fetchall()
            if (len(observed) != 1
                    or tuple(observed[0][:3]) != ("ROBOT_RUNNING", "READY", None)
                    or type(observed[0][3]) is not int or observed[0][3] <= rows[0][3]
                    or type(observed[0][4]) is not int or observed[0][4] < rows[0][4]):
                return False
            h = get("/api/health")
            return (h.get("process_instance_id") == instance
                    and h.get("build_sha") == target
                    and h.get("database_identity") == identity
                    and h.get("component") == "paper_backend"
                    and h.get("paper_live_safe") is True and h.get("mode") == "paper"
                    and h.get("robot_admission_ready") is True
                    and h.get("scanner_acceptance_ready") is True
                    and (_editor_telegram_ready(identity) or (
                        allow_degraded_telegram
                        and _ordinary_core_frozen_receipt(TRANSACTIONS, target, uid=trusted_uid)
                        and _telegram_degraded_owner(root, identity))))

        if (not backend_same()
                or (allow_degraded_telegram and not (
                    _editor_telegram_ready(identity) or _telegram_degraded_owner(root, identity)))):
            return "BLOCKED: active_stopped_PAPER_backend_changed_before_Robot; no_replay"
        try:
            robot = post_intent("ROBOT")
        except OSError:
            # Transport loss is not evidence that the mutation failed.
            # Require the exact new durable state and live safety proof.
            if not robot_commit_observed():
                return "BLOCKED: active_stopped_PAPER_Robot_READY_unproven; no_replay"
        except Exception:
            return "BLOCKED: active_stopped_PAPER_Robot_READY_unproven; no_replay"
        else:
            if (robot is None or robot.get("intent") != "ROBOT"
                    or not isinstance(robot.get("final"), dict)
                    or robot["final"].get("robot") != "READY"
                    or robot["final"].get("protection") != "HEALTHY"):
                return "BLOCKED: active_stopped_PAPER_Robot_READY_unproven; no_replay"
        if not backend_same():
            return "BLOCKED: active_stopped_PAPER_backend_changed_before_Scanner; no_replay"
        try:
            scanner = post_intent("SCANNER")
        except Exception:
            scanner = None
        if (scanner is None or scanner.get("intent") != "SCANNER"
                or not isinstance(scanner.get("final"), dict)
                or scanner["final"].get("scanner") != "RUNNING"):
            return "BLOCKED: active_stopped_PAPER_Scanner_RUNNING_unproven; no_replay"
        if not backend_same():
            return "BLOCKED: active_stopped_PAPER_backend_changed_before_AUTO; no_replay"
        enable_from_authorized_start(env)
        if allow_degraded_telegram:
            return _paper_update_readiness(root=root, env_file=env_file, target=target)
        return _paper_full_readiness(
            root=root, env_file=env_file, target=target,
            require_gitless_telegram=True,
        )
    except (ReleaseIdentityBlocked, StartupBlocked, FileExistsError, OSError,
            ValueError, TypeError, sqlite3.Error):
        return "BLOCKED: active_stopped_PAPER_preflight_or_transition_unproven; no_replay"


def _pre_stop_required_nonflat_blocker(
    installed_sha: str, *, root: Path, env_file: Path | None,
) -> str | None:
    """Keep a known unresolved PAPER owner out of the irreversible STOP epoch.

    The active, exact-SHA REQUIRED state is diagnostic; an independent read-only
    all-FLAT ledger proof is needed before even attempting canonical STOP.
    Unknown or active exposure cannot safely become a durable STOP-intent fence.
    This does NOT license a release handover or turn REQUIRED into READY.
    """
    from tools.runtime_intent import Unreachable
    try:
        active = _active_exact_paper_blocker(
            installed_sha, root=root, env_file=env_file,
        )
    except Unreachable:
        # An unreachable backend is not proof of protected REQUIRED exposure.
        # Preserve the existing canonical shutdown's ownership checks.
        return None
    if not (isinstance(active, str) and active.startswith(
        "BLOCKED: active_PAPER_Robot_RECONCILIATION_REQUIRED;"
    )):
        return None
    from tools.stop_robot_runtime import _database_path

    db = _database_path(root, _environment(env_file))
    if _active_required_flat_proof(db) is not None:
        return None  # Canonical STOP must still prove its own safe transition.
    return (
        "BLOCKED: protected_REQUIRED_nonflat_or_unknown_before_STOP; "
        "no STOP intent, no reconcile, no deploy; existing backend retained"
    )


def _active_exact_paper_blocker(
    target: str, *, root: Path, env_file: Path | None,
) -> str | None:
    """Report active, exact-release PAPER without mutating it on failed START.

    A running backend with closed admission (notably Robot REQUIRED) is
    not EDITOR_ONLY. Never route it through a second STOP/deploy/start merely
    because the normal READY proof failed. The canonical owner must resolve
    the underlying durable reason under a separately authorized operation.
    """
    from tools.runtime_intent import expected_database_identity, http_get
    from tools.stop_robot_runtime import _database_path

    try:
        env = _environment(env_file)
        identity = expected_database_identity(root, env)
        reply = http_get("http://127.0.0.1:8765/api/health", 3)
        health = reply.json()
        if (reply.status != 200 or not isinstance(health, dict)
                or health.get("ok") is not True
                or health.get("component") != "paper_backend"
                or health.get("mode") != "paper"
                or health.get("build_sha") != target
                or health.get("database_identity") != identity):
            return None
        if health.get("paper_live_safe") is not True:
            return "BLOCKED: active_exact_PAPER_live_isolation_unproven; no_stop_or_restart"

        db = _database_path(root, env)
        if not db.is_file() or db.is_symlink():
            return "BLOCKED: active_exact_PAPER_database_unproven; no_stop_or_restart"
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT mode, recovery_status, reason FROM robot_runtime_state "
                "WHERE trading_account_id='paper'"
            ).fetchall()
        if len(rows) != 1:
            return "BLOCKED: active_exact_PAPER_Robot_state_unproven; no_stop_or_restart"
        mode, recovery, reason = rows[0]
        if (mode, recovery) == ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"):
            # Diagnostic only. Do not auto-reconcile unknown exposure or
            # invent an exit to manufacture admission readiness.
            detail = " ".join(str(reason or "unavailable").split())[:180]
            return (
                "BLOCKED: active_PAPER_Robot_RECONCILIATION_REQUIRED; "
                "admission_closed; protection_preserved; reason=" + detail
            )
        return (
            "BLOCKED: active_exact_PAPER_not_ready; "
            "Robot=" + str(mode)[:40] + "/" + str(recovery)[:40]
            + "; no_stop_or_restart"
        )
    except (OSError, TypeError, ValueError, sqlite3.Error):
        return None


_INGRESS_OVERFLOW_FENCE = re.compile(
    r"^ROBOT_PROTECTION_COVERAGE_LOST symbol=([A-Z0-9]+) reason=ingress_overflow$"
)


def _active_required_flat_proof(db: Path) -> tuple[str, str, str | None] | None:
    """One read-only PAPER ledger snapshot; APPROVED alone is not exposure.

    No admission can be revived while a trade, fill after approval, working
    LIMIT, command, obligation, checkpoint or position remains unresolved.
    """
    if not db.is_file() or db.is_symlink():
        return None
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                return None
            states = conn.execute(
                "SELECT mode, recovery_status, reason FROM robot_runtime_state "
                "WHERE trading_account_id='paper'"
            ).fetchall()
            if len(states) != 1:
                return None
            for symbol, side, raw, sync in conn.execute(
                "SELECT symbol, side, quantity, sync_state FROM position_projections "
                "WHERE trading_account_id='paper'"
            ):
                quantity = Decimal(str(raw))
                if (not symbol or side != "Flat" or not quantity.is_finite()
                        or quantity != 0 or sync not in ("synced", "synchronized")):
                    return None
            for table, condition in (
                ("robot_trades", "exit_time_ms IS NULL"),
                ("paper_limit_orders", "status IS NULL OR status NOT IN ('filled','cancelled')"),
                ("trading_commands", "current_state IS NULL OR current_state NOT IN "
                 "('filled','cancelled','amended','rejected','failed','owner_attested_closed')"),
                ("paper_protection_obligations", "status IS NULL OR status != 'RESOLVED'"),
                ("reconciliation_checkpoints", "completed_at_ms IS NULL"),
            ):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE trading_account_id='paper' "
                    f"AND ({condition}) LIMIT 1"
                ).fetchone() is not None:
                    return None
            candidates = conn.execute(
                "SELECT candidate_id, symbol, status, approved_at_ms "
                "FROM robot_candidates WHERE trading_account_id='paper' "
                "AND (status IS NULL OR status NOT IN "
                "('BOX_PLAN_ONLY','CLOSED','EXPIRED','INVALIDATED'))"
            ).fetchall()
            for cid, symbol, status, approved in candidates:
                if (not isinstance(cid, str) or not cid
                        or not isinstance(symbol, str) or not symbol
                        or status != "APPROVED"
                        or type(approved) is not int or approved <= 0):
                    return None
                if conn.execute(
                    "SELECT 1 FROM robot_trades WHERE trading_account_id='paper' "
                    "AND candidate_id=? LIMIT 1", (cid,),
                ).fetchone() is not None:
                    return None
                if conn.execute(
                    "SELECT 1 FROM executions WHERE trading_account_id='paper' "
                    "AND symbol=? AND (exchange_timestamp_ms IS NULL "
                    "OR exchange_timestamp_ms>=?) LIMIT 1",
                    (symbol, approved),
                ).fetchone() is not None:
                    return None
            return tuple(states[0])
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError):
        return None


def _recent_ingress_quiet(health: object, overflow_symbol: str | None) -> bool:
    """Read existing Autopilot 60s load window; ignore lifetime high-watermark."""
    if not isinstance(health, dict):
        return False
    if (health.get("ok") is not True or health.get("healthy") is not True
            or health.get("unhealthy_symbols") != {}):
        return False
    roles = health.get("coverage_roles")
    if not isinstance(roles, dict) or any(
        role != "ENTRY_PENDING" for role in roles.values()
    ):
        # EXPOSURE cannot be taken through this narrow FLAT recovery.
        return False
    covered = health.get("covered_symbols")
    if not isinstance(covered, (list, tuple)) or set(covered) != set(roles):
        return False
    metrics, recent = health.get("ingress"), health.get("ingress_recent")
    if not isinstance(metrics, dict) or not isinstance(recent, dict):
        return False
    if (metrics.get("last_overflow_symbol") != overflow_symbol
            or type(metrics.get("capacity")) is not int
            or metrics["capacity"] <= 0
            or type(metrics.get("current_pending")) is not int
            or metrics["current_pending"] != 0
            or type(recent.get("current_pending")) is not int
            or recent["current_pending"] != 0
            or type(recent.get("recent_samples")) is not int
            or (covered and recent["recent_samples"] < 1)):
        return False
    for key in ("recent_max_queue_latency_ms", "recent_max_processing_ms"):
        value = recent.get(key)
        if (type(value) not in (int, float) or
                not 0 <= value < 2000):
            return False
    return True


def _ready_without_overflow_quiet(health: object) -> bool:
    """A fresh READY owner has no overflow identity to recover.

    Admit only the explicitly empty, quiet protection context. Unknown or
    newly appearing overflow identity is not this continuation phase.
    """
    if not isinstance(health, dict):
        return False
    ingress = health.get("ingress")
    return (
        isinstance(ingress, dict)
        and "last_overflow_symbol" in ingress
        and ingress["last_overflow_symbol"] is None
        and "last_overflow_role" in ingress
        and ingress["last_overflow_role"] is None
        and health.get("covered_symbols") in ([], ())
        and health.get("armed_symbols") in ([], ())
        and health.get("coverage_roles") == {}
        and _recent_ingress_quiet(health, None)
    )


def _read_required_recovery_epoch(db: Path) -> tuple | None:
    """Cheap exact incident identity; never a substitute for the full FLAT proof."""
    if not db.is_file() or db.is_symlink():
        return None
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                "SELECT mode, recovery_status, reason, version, updated_at_ms "
                "FROM robot_runtime_state WHERE trading_account_id='paper'"
            ).fetchall()
        if (len(rows) != 1
                or type(rows[0][3]) is not int or rows[0][3] < 0
                or type(rows[0][4]) is not int or rows[0][4] < 0):
            return None
        return tuple(rows[0])
    except (OSError, sqlite3.Error):
        return None


def _record_required_reconcile_once(
    target: str, identity: str, state: tuple[str, str, str | None], *,
    db: Path, journal_root: Path | None = None, trusted_uid: int = 0,
    expected_epoch: tuple | None = None,
) -> bool:
    """Fsync an existing owner-journal intent BEFORE one canonical reconcile.

    The exact durable Robot version identifies a distinct continuity event.
    A lost response cannot cause a second reconcile on the same event, even
    from a new invocation. This receipt authorizes no trade or release switch.
    """
    from tools.vps_gitless_release_activate import TRANSACTIONS, _sync_directory

    root = journal_root or TRANSACTIONS
    if (not root.is_dir() or root.is_symlink()
            or root.stat().st_uid != trusted_uid
            or root.stat().st_mode & 0o077):
        return False
    if not db.is_file() or db.is_symlink():
        return False
    try:
        epoch = _read_required_recovery_epoch(db)
        if (epoch is None or epoch[:3] != state
                or (expected_epoch is not None and epoch != expected_epoch)):
            return False
        source = (target, identity, str(epoch[3]), str(epoch[4]), str(state[2]))
        key = hashlib.sha256("\n".join(source).encode("utf-8")).hexdigest()
        marker = root / (".robot-required-reconcile-" + key)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(marker, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"ONE_SHOT_CANONICAL_RECONCILE_INVOKED\n")
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(root)
        return True
    except (FileExistsError, OSError, ValueError, TypeError, sqlite3.Error):
        return False


def _recover_active_ingress_overflow(
    target: str, *, root: Path, env_file: Path | None,
    clock=time.monotonic, sleep=time.sleep,
) -> str:
    """One authorized live-PAPER recovery inside the existing monolithic START.

    Freeze new ingress through the canonical stop coordinator, retain Backend
    and all protection, prove FLAT and a calm queue, reconcile exactly once,
    resume via canonical Robot/Scanner intents, then use the existing
    token-protected PAPER_AUTO startup helper. Never replay uncertain POSTs.
    """
    from tools.runtime_intent import (
        expected_database_identity, http_get, http_post_json,
    )
    from tools.stop_robot_runtime import (
        RuntimeShutdown, SafeStopError, _database_path,
    )
    from tools.vps_paper_auto_start import (
        StartupBlocked, enable_from_authorized_start,
    )
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release

    env = _environment(env_file)
    # The owner oneshot uses the protected optional owner.env. Read it only
    # when it is not already inherited by this explicitly authorized command.
    if not env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN"):
        from tools.vps_check import OWNER_ENV_FILE, parse_env_file
        try:
            if OWNER_ENV_FILE.is_file() and not OWNER_ENV_FILE.is_symlink():
                env.update(parse_env_file(OWNER_ENV_FILE))
        except OSError:
            pass
    if (env.get("BYBITSCANNER_VPS_PAPER_AUTO_ON_START") != "1"
            or len(env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN", "").strip()) < 32):
        return "BLOCKED: active_PAPER_recovery_owner_auto_authority_unproven; no_mutation"

    db = _database_path(root, env)
    origin = (env.get("BYBITSCANNER_PAPER_BACKEND_URL")
              or "http://127.0.0.1:8765").rstrip("/")
    if origin != "http://127.0.0.1:8765":
        return "BLOCKED: active_PAPER_recovery_noncanonical_backend; no_mutation"

    def get(path: str) -> dict:
        reply = http_get(origin + path, 5)
        body = reply.json()
        if reply.status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            raise ValueError("PAPER read-only endpoint unproven: " + path)
        return body

    def post(path: str, payload: dict) -> dict | None:
        # Each call is made once. Timeout/unknown response is never replayed.
        try:
            reply = http_post_json(
                origin + path, payload,
                180 if path == "/api/robot/reconcile" else 30,
            )
            body = reply.json()
            if (reply.status != 200 or not isinstance(body, dict)
                    or body.get("ok") is not True):
                return None
            return body
        except Exception:
            return None

    try:
        if verify_release(root) != target:
            return "BLOCKED: active_PAPER_release_changed; no_mutation"
        expected = expected_database_identity(root, env)
        health = get("/api/health")
        if (health.get("build_sha") != target
                or health.get("component") != "paper_backend"
                or health.get("mode") != "paper"
                or health.get("database_identity") != expected
                or health.get("paper_live_safe") is not True):
            return "BLOCKED: active_PAPER_identity_or_LIVE_fence_unproven; no_mutation"
        def backend_same() -> bool:
            current = get("/api/health")
            return (
                current.get("component") == "paper_backend"
                and current.get("mode") == "paper"
                and current.get("build_sha") == target
                and current.get("database_identity") == expected
                and current.get("paper_live_safe") is True
                and current.get("process_instance_id") == process_instance
            )

        process_instance = health.get("process_instance_id")
        if not isinstance(process_instance, str) or not process_instance.strip():
            return "BLOCKED: active_PAPER_process_identity_unproven; no_mutation"
        epoch = _read_required_recovery_epoch(db)
        state = _active_required_flat_proof(db)
        if (state is None or epoch is None or epoch[:3] != state
                or _read_required_recovery_epoch(db) != epoch):
            return "BLOCKED: active_PAPER_flat_ownership_unproven; no_mutation"
        mode, recovery, reason = state
        incident = _INGRESS_OVERFLOW_FENCE.fullmatch(str(reason or ""))
        # PAUSED/READY are resumable post-reconcile phases only when ingress
        # is frozen. Other REQUIRED reasons never authorize this route.
        if not (mode == "ROBOT_RUNNING" and
                (recovery in ("PAUSED", "READY") or
                 (recovery == "RECONCILIATION_REQUIRED" and incident))):
            return "BLOCKED: active_PAPER_recovery_not_proven_ingress_overflow; no_mutation"
        symbol = incident.group(1) if incident else None
        if recovery == "RECONCILIATION_REQUIRED":
            RuntimeShutdown(root=root, env=env).freeze_ingress_for_required_recovery()
        else:
            if (get("/api/scanner/status").get("mode") != "SCANNER_STOPPED"
                    or get("/api/robot/autopilot").get("mode") != "OFF"):
                return "BLOCKED: active_PAPER_recovery_phase_not_frozen; no_mutation"

        # The 75s budget is for the ingress window, not for scanning the
        # complete ledger. Full FLAT proofs bracket this observation phase;
        # the exact durable incident epoch must remain unchanged throughout.
        deadline = clock() + 75.0
        streak = 0
        ready_without_overflow = False

        def quiet(coverage: dict) -> bool:
            if ready_without_overflow:
                return _ready_without_overflow_quiet(coverage)
            return isinstance(symbol, str) and bool(symbol) and _recent_ingress_quiet(coverage, symbol)

        while True:
            if _read_required_recovery_epoch(db) != epoch:
                return "BLOCKED: active_PAPER_durable_state_changed; no_replay"
            if (get("/api/scanner/status").get("mode") != "SCANNER_STOPPED"
                    or get("/api/robot/autopilot").get("mode") != "OFF"):
                return "BLOCKED: active_PAPER_ingress_reopened; no_replay"
            coverage = get("/api/robot/protection-health")
            ingress = coverage.get("ingress")
            last = ingress.get("last_overflow_symbol") if isinstance(ingress, dict) else None
            if symbol is None and not ready_without_overflow:
                if (recovery == "READY" and reason is None
                        and isinstance(ingress, dict)
                        and "last_overflow_symbol" in ingress and last is None):
                    ready_without_overflow = True
                else:
                    symbol = last
                    if not isinstance(symbol, str) or not symbol:
                        return "BLOCKED: active_PAPER_overflow_identity_unknown; no_replay"
            remaining = deadline - clock()
            if remaining <= 0:
                return "BLOCKED: active_PAPER_ingress_not_quiet; protection_preserved"
            if quiet(coverage):
                streak += 1
                if streak >= 2:
                    break
            else:
                streak = 0
            sleep(min(2.0, remaining))

        # A full ledger proof may outlast the ingress window. Do not rely on
        # the earlier quiet samples or owner identity after this expensive read.
        if (_active_required_flat_proof(db) != state or not backend_same()
                or _read_required_recovery_epoch(db) != epoch):
            return "BLOCKED: active_PAPER_post_freeze_identity_changed; no_replay"
        if (get("/api/scanner/status").get("mode") != "SCANNER_STOPPED"
                or get("/api/robot/autopilot").get("mode") != "OFF"):
            return "BLOCKED: active_PAPER_ingress_reopened; no_replay"
        if not quiet(get("/api/robot/protection-health")):
            return "BLOCKED: active_PAPER_ingress_not_quiet; protection_preserved"
        if _read_required_recovery_epoch(db) != epoch:
            return "BLOCKED: active_PAPER_durable_state_changed; no_replay"

        if recovery == "RECONCILIATION_REQUIRED":
            if not _record_required_reconcile_once(
                target, expected, state, db=db, expected_epoch=epoch,
            ):
                return "BLOCKED: active_PAPER_prior_reconcile_attempt; no_replay"
            reply = post("/api/robot/reconcile", {})
            if (reply is None or reply.get("success") is not True
                    or reply.get("recovery_status") != "PAUSED"
                    or (_active_required_flat_proof(db) or ())[:2]
                    != ("ROBOT_RUNNING", "PAUSED")):
                return "BLOCKED: active_PAPER_canonical_reconcile_unproven; no_replay"
        if recovery != "READY":
            if not backend_same():
                return "BLOCKED: active_PAPER_backend_changed_before_Robot; no_replay"
            robot = post("/api/runtime/intent", {"intent": "ROBOT"})
            if (robot is None or robot.get("intent") != "ROBOT"
                    or robot.get("final", {}).get("robot") != "READY"
                    or robot.get("final", {}).get("protection") != "HEALTHY"):
                return "BLOCKED: active_PAPER_Robot_READY_unproven; no_replay"
        # Never revive Scanner before Robot and protection have converged.
        if not backend_same():
            return "BLOCKED: active_PAPER_backend_changed_before_Scanner; no_replay"
        scanner = post("/api/runtime/intent", {"intent": "SCANNER"})
        if (scanner is None or scanner.get("intent") != "SCANNER"
                or scanner.get("final", {}).get("scanner") != "RUNNING"):
            return "BLOCKED: active_PAPER_Scanner_RUNNING_unproven; no_replay"
        if not backend_same():
            return "BLOCKED: active_PAPER_backend_changed_before_AUTO; no_replay"
        try:
            enable_from_authorized_start(env)
        except StartupBlocked:
            return "BLOCKED: active_PAPER_AUTO_enable_unproven; no_replay"
        return _paper_full_readiness(
            root=root, env_file=env_file, target=target,
            require_gitless_telegram=True,
        )
    except (ReleaseIdentityBlocked, SafeStopError, OSError, ValueError,
            TypeError, sqlite3.Error):
        return "BLOCKED: active_PAPER_recovery_preflight_or_transition_unproven; no_replay"


def _recover_active_take_closed(
    target: str, *, root: Path, env_file: Path | None,
) -> str:
    """Owner START: exact historical PAPER TAKE → one canonical reconcile → start.

    No STOP, install, new Market command or SQLite write. A failed proof does
    not seal an intent. After a sealed intent, an unknown POST is never replayed.
    This route is called only inside the existing owner lifecycle lock.
    """
    from tools.paper_take_closed_handoff_proof import (
        PROOF_LABEL, prove_take_closed_approved,
    )
    from tools.runtime_intent import (
        expected_database_identity, http_get, http_post_json,
    )
    from tools.stop_robot_runtime import _database_path
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
    from terminal.persistence.sqlite_store import SQLiteStore

    try:
        env = _environment(env_file)
        db = _database_path(root, env)
        if (verify_release(root) != target or not db.is_file() or db.is_symlink()):
            return "BLOCKED: take_closed_installed_or_database_unproven; no_mutation"
        identity = expected_database_identity(root, env)
        origin = "http://127.0.0.1:8765"

        def read(path: str) -> dict:
            response = http_get(origin + path, 5)
            body = response.json()
            if (response.status != 200 or not isinstance(body, dict)
                    or body.get("ok") is not True):
                raise ValueError("take_closed_read_unproven")
            return body

        snapshot = {
            "backend": read("/api/health"),
            "scanner": read("/api/scanner/status"),
            "autopilot": read("/api/robot/autopilot"),
            "protection": read("/api/robot/protection-health"),
        }
        backend = snapshot["backend"]
        instance = backend.get("process_instance_id")
        state = read("/api/robot/state")
        reason = state.get("reason")
        prefix = "reconcile_robot could not prove pending Robot entry safety: "
        if (backend.get("build_sha") != target
                or backend.get("database_identity") != identity
                or backend.get("paper_live_safe") is not True
                or backend.get("robot_admission_ready") is not False
                or not isinstance(instance, str) or not instance
                or snapshot["scanner"].get("worker_quiescent") is not True
                or snapshot["autopilot"].get("trading_account_id") != {"value": "paper"}
                or state.get("mode") != "ROBOT_RUNNING"
                or state.get("recovery_status") != "RECONCILIATION_REQUIRED"
                or not isinstance(reason, str) or not reason.startswith(prefix)):
            return "BLOCKED: take_closed_owner_or_backend_unproven; no_mutation"

        candidate_id = reason[len(prefix):]
        if not candidate_id or candidate_id.strip() != candidate_id:
            return "BLOCKED: take_closed_exact_candidate_unproven; no_mutation"

        with sqlite3.connect(
            db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if prove_take_closed_approved(
                conn, expected_identity=identity, expected_build_sha=target,
                **snapshot,
            ) != PROOF_LABEL:
                return "BLOCKED: take_closed_immutable_proof_unproven; no_mutation"
            store = SQLiteStore(conn, db, 5000)
            candidate = store.get_robot_candidate(candidate_id)
            execution = (
                candidate.robot_state.get("execution")
                if candidate is not None and isinstance(candidate.robot_state, dict)
                else None
            )
            if (candidate is None or candidate.status != "APPROVED"
                    or not isinstance(execution, dict)
                    or execution.get("emergency_close_pending") is not True
                    or execution.get("entry_mode") != "LATE_ADMISSION_MARKET"):
                return "BLOCKED: take_closed_reason_owner_mismatch; no_mutation"

        # A fresh *full* snapshot must satisfy the proof too. Reusing the
        # first protection snapshot could miss new exposure or pending ingress.
        current = {
            "backend": read("/api/health"),
            "scanner": read("/api/scanner/status"),
            "autopilot": read("/api/robot/autopilot"),
            "protection": read("/api/robot/protection-health"),
        }
        after = current["backend"]
        if (after.get("build_sha") != target
                or after.get("database_identity") != identity
                or after.get("process_instance_id") != instance
                or after.get("paper_live_safe") is not True
                or after.get("robot_admission_ready") is not False
                or current["scanner"].get("worker_quiescent") is not True
                or read("/api/robot/state").get("reason") != reason
                or not _editor_runtime_ready(target, identity)):
            return "BLOCKED: take_closed_runtime_changed; no_mutation"

        # Re-prove actual account and the latest protection/ingress immediately
        # before sealing a non-replayable intent.
        with sqlite3.connect(
            db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
        ) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if prove_take_closed_approved(
                conn, expected_identity=identity, expected_build_sha=target,
                **current,
            ) != PROOF_LABEL:
                return "BLOCKED: take_closed_proof_changed; no_mutation"

        state_tuple = ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", reason)
        if not _record_required_reconcile_once(
            target, identity, state_tuple, db=db,
        ):
            return "BLOCKED: take_closed_prior_reconcile_intent; no_replay"

        # A lost HTTP reply may mean the owner already committed reconciliation.
        # Never send the same mutable POST again, even under a new request UUID.
        try:
            response = http_post_json(origin + "/api/robot/reconcile", {}, 180)
            result = response.json()
            if (response.status != 200 or not isinstance(result, dict)
                    or result.get("ok") is not True
                    or result.get("success") is not True
                    or result.get("recovery_status") != "PAUSED"):
                return "BLOCKED: take_closed_reconcile_unproven; no_replay"
        except Exception:
            return "BLOCKED: take_closed_reconcile_outcome_unknown; no_replay"

        if (read("/api/health").get("process_instance_id") != instance
                or not _editor_runtime_ready(target, identity)):
            return "BLOCKED: take_closed_backend_changed_after_reconcile; no_replay"
        with sqlite3.connect(
            db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            store = SQLiteStore(conn, db, 5000)
            candidate = store.get_robot_candidate(candidate_id)
            trade = store.get_robot_trade("robot-trade-" + candidate_id)
            execution = (
                candidate.robot_state.get("execution")
                if candidate is not None and isinstance(candidate.robot_state, dict)
                else None
            )
            if (candidate is None or candidate.status != "CLOSED"
                    or not isinstance(execution, dict)
                    or execution.get("emergency_close_pending") is True
                    or not isinstance(execution.get("protected_postfill_recovery"), dict)
                    or execution["protected_postfill_recovery"].get("proof")
                       != "SINGLE_MARKET_FILL_INTERNAL_TAKE_FLAT_V1"
                    or trade is None or trade.exit_reason != "TAKE"
                    or trade.exit_time_ms is None):
                return "BLOCKED: take_closed_accounting_unproven; no_replay"

        if not _paper_start_quiescent(root, env_file):
            return "BLOCKED: take_closed_remaining_owner_unproven; START_not_attempted"
        return start_installed_paper_from_editor(
            target, root=root, env_file=env_file,
            editor_status="READY: existing active Editor and Telegram independently verified",
        )
    except Exception:
        # Unknown SQLite/HTTP/proof/postcondition outcomes never authorize replay.
        return "BLOCKED: take_closed_proof_or_runtime_unproven; no_replay"


def _verified_staged_module_bootstrap(
    target: str, stage: Path, modules: tuple, *,
    parent: Path = Path("/var/lib"), trusted_uid: int = 0,
) -> bool:
    """Allow target code before switch ONLY from an exact root-owned Git worktree.

    The installed release remains the runtime owner. This proves the executable
    source and all loaded project modules, not the outcome of a prior STOP.
    """
    from tools.vps_release_identity import (
        ReleaseIdentityBlocked, create_manifest, verify_release,
    )

    try:
        if (os.geteuid() != trusted_uid or len(target) != 40
                or any(ch not in "0123456789abcdef" for ch in target)
                or stage != parent / ("bybitscanner-stage-git-" + target)
                or not parent.is_dir() or parent.is_symlink()
                or not stage.is_dir() or stage.is_symlink()):
            return False
        for path in (parent, stage, stage / ".git"):
            meta = path.lstat()
            if (stat.S_ISLNK(meta.st_mode) or meta.st_uid != trusted_uid
                    or meta.st_mode & 0o022):
                return False
        # This route is for the exact prepared Git worktree, not an arbitrary
        # copied checkout or a synthetic .git directory.
        if not (stage / ".git").is_file():
            return False
        installed = verify_release(REPO)
        if installed == target:
            return False
        verified = create_manifest(stage, target)
        tracked = verified["blobs"]
        if not {"tools/paper_maintenance.py", "tools/vps_release_identity.py",
                "tools/vps_gitless_release_activate.py",
                "tools/stop_robot_runtime.py"}.issubset(tracked):
            return False
        result = subprocess.run(
            ["git", "-C", str(stage), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=15, check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if (result.returncode or result.stdout.strip() not in (
                "https://github.com/svobodaXXI/BybitScanner",
                "https://github.com/svobodaXXI/BybitScanner.git",
                "git@github.com:svobodaXXI/BybitScanner.git",
                "ssh://git@github.com/svobodaXXI/BybitScanner.git",
        )):
            return False
        for name, module in modules:
            path = getattr(module, "__file__", None)
            if path is None:
                # PEP 420 permits nested namespaces (e.g. terminal.runtime).
                # Require a single exact stage directory backed by tracked
                # descendants; an empty/untracked or mixed namespace is not proof.
                parts = name.split(".")
                if (parts[0] not in ("tools", "terminal")
                        or not all(part.isidentifier() for part in parts)):
                    return False
                namespace = stage.joinpath(*parts)
                prefix = "/".join(parts) + "/"
                if (not namespace.is_dir() or namespace.resolve() != namespace
                        or tuple(Path(p).resolve() for p in
                                 getattr(module, "__path__", ())) != (namespace,)
                        or prefix + "__init__.py" in tracked
                        or not any(blob.startswith(prefix) for blob in tracked)):
                    return False
                continue
            origin = Path(path).resolve()
            relative = origin.relative_to(stage).as_posix()
            if relative not in tracked:
                return False
            if name in ("tools", "terminal") and hasattr(module, "__path__"):
                if tuple(Path(p).resolve() for p in module.__path__) != (
                    stage / name,
                ):
                    return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError, ReleaseIdentityBlocked):
        return False


def _prepare_approved_editor_stage(
    target: str, *, root: Path = REPO, parent: Path = Path("/var/lib"),
    runner=subprocess.run, trusted_uid: int = 0,
) -> Path | None:
    """Pre-STOP Gitless staging from the trusted previous release checkout.

    This is staging only. It cannot grant STOP, switch installed bytes, start
    services or select a trading mode. Existing files are never overwritten
    or cleaned up on uncertain Git results.
    """
    from tools.vps_release_identity import create_manifest, verify_release

    if len(target) != 40 or any(ch not in "0123456789abcdef" for ch in target):
        raise ValueError("invalid_approved_target")
    current = verify_release(root)
    if current == target:
        return None
    if (not parent.is_dir() or parent.is_symlink()
            or parent.stat().st_uid != trusted_uid
            or parent.stat().st_mode & 0o022):
        raise ValueError("untrusted_staging_parent")

    stage = parent / ("bybitscanner-stage-git-" + target)
    if stage.is_symlink():
        raise ValueError("staged_checkout_symlink")
    if not stage.exists():
        previous_paths = (
            parent / ("bybitscanner-stage-git-" + current),
            parent / ("bybitscanner-stage-git-" + current[:7]),
        )
        # The transport checkout is only a Git source for fetching exact
        # approved stable, not a proof of the installed runtime. Requiring
        # its HEAD to equal the installed SHA falsely blocks a safe update
        # when the prior protected worktree was rotated or not retained.
        # Never choose a user-owned checkout or mutate an existing stage.
        protected_sources = [
            path for path in sorted(parent.glob("bybitscanner-stage-git-*"))
            if path not in previous_paths and path.is_dir() and not path.is_symlink()
            and path.stat().st_uid == trusted_uid
            and not path.stat().st_mode & 0o022
            and len(path.name.removeprefix("bybitscanner-stage-git-")) == 40
            and all(ch in "0123456789abcdef"
                    for ch in path.name.removeprefix("bybitscanner-stage-git-"))
        ]
        source = next((path for path in (*previous_paths, *protected_sources)
                       if path.is_dir() and not path.is_symlink()), None)
        if source is None:
            raise ValueError("verified_staging_source_missing")
        git_file = source / ".git"
        for path in (source, git_file):
            if (path.is_symlink() or not path.exists()
                    or path.stat().st_uid != trusted_uid
                    or path.stat().st_mode & 0o022):
                raise ValueError("untrusted_previous_staging_checkout")

        def git(*parts: str) -> str:
            try:
                result = runner(
                    ["git", "-C", str(source), *parts],
                    capture_output=True, text=True, timeout=90, check=False,
                    env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError("staging_git_unavailable") from exc
            if result.returncode:
                raise ValueError("staging_git_command_failed")
            return result.stdout.strip()

        expected_checkout = (current if source in previous_paths
                             else source.name.removeprefix("bybitscanner-stage-git-"))
        if git("rev-parse", "--verify", "HEAD") != expected_checkout:
            raise ValueError("staging_source_commit_mismatch")
        origin = git("remote", "get-url", "origin")
        if origin not in (
            "https://github.com/svobodaXXI/BybitScanner",
            "https://github.com/svobodaXXI/BybitScanner.git",
            "git@github.com:svobodaXXI/BybitScanner.git",
            "ssh://git@github.com/svobodaXXI/BybitScanner.git",
        ):
            raise ValueError("untrusted_release_git_origin")
        git("fetch", "--no-tags", "--quiet", "origin",
            "refs/heads/stable/adfb50b-forward")
        stable_head = git("rev-parse", "--verify", "FETCH_HEAD")
        if (len(stable_head) != 40
                or any(ch not in "0123456789abcdef" for ch in stable_head)):
            raise ValueError("stable_head_identity_unproven")
        # Owner authorizes the exact SHA, not a moving branch tip. Permit
        # a pinned previous stable commit when later unrelated PRs advance
        # the branch. Git itself must prove ancestry of the *fetched* stable
        # head before preparing any stage or touching PAPER runtime.
        try:
            git("merge-base", "--is-ancestor", target, stable_head)
        except ValueError as exc:
            raise ValueError("approved_target_not_on_current_stable") from exc
        git("worktree", "add", "--detach", str(stage), target)
    if (not stage.is_dir() or stage.is_symlink()
            or stage.stat().st_uid != trusted_uid
            or stage.stat().st_mode & 0o022):
        raise ValueError("untrusted_prepared_stage")
    if create_manifest(stage, target)["build_sha"] != target:
        raise ValueError("staged_release_not_exact")
    return stage


def _installed_frontend_exact_receipt(
    target: str, *, webroot: Path | None = None, trusted_uid: int = 0,
) -> bool:
    """Read-only exact frontend proof for an already installed source SHA.

    An installed Backend is not proof that HTTPS static assets were published.
    Only a trusted receipt, matching current index bytes, and all referenced
    asset files allow the one-action UPDATE to report success without a stage.
    """
    from tools.vps_terminal_frontend_publish import (
        ASSET_REF, RECEIPT, SHA256, WEBROOT, _content, _trusted_directory,
    )

    path = webroot if webroot is not None else WEBROOT
    try:
        if len(target) != 40 or any(ch not in "0123456789abcdef" for ch in target):
            return False
        _trusted_directory(path, trusted_uid)
        receipt_path = path / RECEIPT
        meta = receipt_path.stat()
        if (receipt_path.is_symlink() or meta.st_uid != trusted_uid
                or meta.st_mode & 0o022):
            return False
        receipt = json.loads(_content(receipt_path))
        if (not isinstance(receipt, dict)
                or set(receipt) != {"source_sha", "index_sha256",
                                    "previous_index_sha256"}
                or receipt["source_sha"] != target
                or not isinstance(receipt["index_sha256"], str)
                or SHA256.fullmatch(receipt["index_sha256"]) is None
                or not isinstance(receipt["previous_index_sha256"], str)
                or SHA256.fullmatch(receipt["previous_index_sha256"]) is None):
            return False
        html = _content(path / "index.html")
        if hashlib.sha256(html).hexdigest() != receipt["index_sha256"]:
            return False
        references = ASSET_REF.findall(html.decode("utf-8"))
        if not any(name.endswith(".js") for name in references):
            return False
        for name in references:
            if re.fullmatch(r"assets/[A-Za-z0-9_.-]+", name) is None:
                return False  # Never follow index-controlled relative paths.
            asset = path / name
            _content(asset)  # No absent files or symlinked assets.
        return True
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        return False


def _verified_installed_frontend_stage(
    target: str, *, parent: Path = Path("/var/lib"), trusted_uid: int = 0,
) -> Path:
    """Reuse an exact protected Git worktree; never build in live /opt."""
    from tools.vps_release_identity import create_manifest

    stage = parent / ("bybitscanner-stage-git-" + target)
    git_file = stage / ".git"
    for directory in (parent, stage):
        if (not directory.is_dir() or directory.is_symlink()
                or directory.stat().st_uid != trusted_uid
                or directory.stat().st_mode & 0o022):
            raise ValueError("installed_frontend_stage_untrusted")
    if (not git_file.exists() or git_file.is_symlink()
            or git_file.stat().st_uid != trusted_uid
            or git_file.stat().st_mode & 0o022):
        raise ValueError("installed_frontend_git_source_untrusted")
    if create_manifest(stage, target)["build_sha"] != target:
        raise ValueError("installed_frontend_stage_sha_unproven")
    return stage


def _prepare_editor_frontend_bundle(
    target: str, *, stage: Path, root: Path = REPO,
    runner=subprocess.run, force_build: bool = False,
) -> Path | None:
    """Build a pinned UI before STOP or when recovering missing exact UI.

    Reuse the current Gitless manifest and static publisher; never install
    dependencies or replace an untrusted build artifact under a live runtime.
    A missing Node toolchain blocks before STOP, rather than reporting a
    backend-only release as a complete Editor/Finrez UI update.
    """
    from tools.vps_gitless_release_activate import _manifest, _trusted_file
    from tools.vps_release_identity import MANIFEST, create_manifest
    from tools.vps_terminal_frontend_publish import (
        _paths, inspect_bundle,
    )

    installed = _manifest(_trusted_file(MANIFEST, 0))
    approved = create_manifest(stage, target)
    def ui_files(release: dict) -> dict[str, str]:
        return {name: digest for name, digest in release["blobs"].items()
                if name.startswith("terminal/frontend/")}
    if ui_files(installed) == ui_files(approved) and not force_build:
        return None

    frontend = stage / "terminal/frontend"
    bundle = frontend / "dist"
    if bundle.exists() or bundle.is_symlink():
        inspect_bundle(bundle, target)
        return bundle

    # npm ci removes node_modules; do not silently erase a previous,
    # potentially owner-created or interrupted build in a reused worktree.
    node_modules = frontend / "node_modules"
    if node_modules.exists() or node_modules.is_symlink():
        raise ValueError("frontend_dependency_tree_exists_without_sealed_bundle")
    if not frontend.is_dir() or frontend.is_symlink():
        raise ValueError("frontend_source_missing_or_untrusted")

    for args, name in (
        (["npm", "ci", "--ignore-scripts"], "frontend_npm_ci"),
        (["npm", "run", "build"], "frontend_vite_build"),
    ):
        try:
            result = runner(
                args, cwd=frontend, capture_output=True, text=True,
                timeout=240, check=False,
                env={**os.environ, "CI": "true", "npm_config_audit": "false",
                     "npm_config_fund": "false"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(name + "_unavailable") from exc
        if result.returncode != 0:
            raise ValueError(name + "_failed")

    # Seal exactly the same asset set as the existing frontend-release CI.
    files = _paths(bundle)
    receipt = bundle / "frontend-release.json"
    payload = json.dumps({
        "source_sha": target,
        "files": {name: hashlib.sha256(data).hexdigest()
                  for name, data in files.items()},
    }, sort_keys=True).encode("utf-8") + b"\n"
    descriptor = os.open(
        receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
    )
    with os.fdopen(descriptor, "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    if create_manifest(stage, target) != approved:
        raise ValueError("frontend_build_changed_tracked_source")
    inspect_bundle(bundle, target)
    return bundle


@contextmanager
def _owner_action_lifecycle_guard(*, trusted_uid: int = 0, journal_root: Path | None = None):
    """Serialize ALL supported --action requests across their entire lifecycle.

    The ordinary protected .release.lock only fences an intent/write phase.
    This distinct root-owned owner-action lock remains held through safe STOP,
    owner-only configuration commit and EDITOR_ONLY recovery; a competing
    start/update/stop/provision owner UUID fails before touching PAPER.
    Recursive main() calls carry only legacy flags and do not acquire it twice.
    """
    from tools.vps_gitless_release_activate import TRANSACTIONS
    directory = journal_root if journal_root is not None else TRANSACTIONS
    parent = directory.parent
    if os.geteuid() != trusted_uid:
        raise ValueError("owner_action_root_required")
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or parent.is_symlink()
            or info.st_uid != trusted_uid or info.st_mode & 0o022):
        raise ValueError("owner_action_parent_untrusted")
    if not directory.exists():
        directory.mkdir(mode=0o700)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or directory.is_symlink()
            or info.st_uid != trusted_uid or info.st_mode & 0o077):
        raise ValueError("owner_action_journal_untrusted")
    fd = os.open(directory / ".owner-action.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+b") as lock:
        meta = os.fstat(lock.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != trusted_uid
                or meta.st_mode & 0o077):
            raise ValueError("owner_action_lock_untrusted")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class _MaintenanceParser(argparse.ArgumentParser):
    """Keep CLI refusal visible even when PowerShell truncates stderr usage."""

    def error(self, message: str) -> None:
        # A parsing error is always before STOP intent, deployment and API calls.
        # One bounded line survives SSH/PowerShell's native-command error surface.
        self.exit(2, "BLOCKED: paper_maintenance_cli: " + message.replace("\n", " ")[:240] + "\n")



def _stop_exact_installed_paper_once(
    approved_sha: str, *, env_file: Path | None, trusted_uid: int = 0,
) -> str:
    """One canonical STOP, durably fenced before any irreversible transition.

    The intent is tied to the exact installed release and current Backend
    process lifetime, so a second authorized start can later have its own
    STOP without replaying any unknown previous attempt.
    """
    from tools.runtime_intent import expected_database_identity, http_get
    from tools.vps_gitless_release_activate import (
        TRANSACTIONS, _sync_directory, _trusted_file,
    )
    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release

    try:
        if (len(approved_sha) != 40
                or any(ch not in "0123456789abcdef" for ch in approved_sha)
                or os.geteuid() != trusted_uid):
            return "BLOCKED: installed_STOP_requires_exact_SHA_and_root"
        if verify_release(REPO) != approved_sha:
            return "BLOCKED: installed_STOP_release_mismatch"
        if (not TRANSACTIONS.is_dir() or TRANSACTIONS.is_symlink()
                or TRANSACTIONS.stat().st_uid != trusted_uid
                or TRANSACTIONS.stat().st_mode & 0o077):
            return "BLOCKED: installed_STOP_release_journal_unproven"

        env = _environment(env_file)
        identity = expected_database_identity(REPO, env)
        reply = http_get("http://127.0.0.1:8765/api/health", 3)
        health = reply.json()
        if (reply.status != 200 or not isinstance(health, dict)
                or health.get("ok") is not True
                or health.get("component") != "paper_backend"
                or health.get("mode") != "paper"
                or health.get("paper_live_safe") is not True
                or health.get("build_sha") != approved_sha
                or health.get("database_identity") != identity
                or not isinstance(health.get("process_instance_id"), str)
                or not health["process_instance_id"]):
            return "BLOCKED: installed_STOP_exact_running_owner_unproven"
        stop_id = _owner_stop_only_target(
            approved_sha, health["process_instance_id"],
        )
        # Existing release transaction owns the lock and global STOP fence.
        # This helper seals a unique STOP_INVOKED before invoking any callback.
        if not _record_one_shot_stop_intent(
            TRANSACTIONS, stop_id, uid=trusted_uid, root=REPO,
        ):
            return "BLOCKED: installed_STOP_prior_outcome_unproven; no_replay"
        try:
            result = RuntimeShutdown(root=REPO, env=env).run(SCOPE_ALL)
        except Exception as exc:
            return ("BLOCKED: installed_STOP_outcome_unknown:"
                    + type(exc).__name__ + "; no_retry")
        if result.ok is not True or result.runtime_stopped is not True:
            reason = str(getattr(result, "message", "unknown"))
            return ("BLOCKED: canonical_PAPER_STOP_unproven: "
                    + " ".join(reason.split())[:240] + "; no retry")

        # Record only a successful canonical STOP. Never forge this receipt
        # from an absent listener or a guessed outcome after disconnect.
        _confirmed_stop_receipt(
            TRANSACTIONS, stop_id, approved_sha, uid=trusted_uid, record=True,
        )
        seal = TRANSACTIONS / (".owner-stop-only-ready-" + stop_id)
        payload = (approved_sha + ":" + stop_id + "\n").encode("ascii")
        fd = os.open(
            seal, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
        )
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        _sync_directory(TRANSACTIONS)
        return "READY: canonical PAPER STOP confirmed; no update or restart"
    except (ReleaseIdentityBlocked, OSError, ValueError, TypeError, sqlite3.Error):
        return "BLOCKED: installed_STOP_preflight_or_receipt_unproven; no STOP retry"



def _continue_standalone_unsealed_stop(
    old: str, *, env_file: Path | None, trusted_uid: int = 0,
) -> str:
    """Complete only the proven final shutdown under the owner lifecycle lock."""
    from tools.paper_interrupted_stop_recovery import _trusted_journal
    from tools.stop_robot_runtime import _database_path, PROBE_TIMEOUT_S
    from tools.vps_gitless_release_activate import TRANSACTIONS, _trusted_file
    from tools.vps_release_identity import MANIFEST, verify_release

    journal = TRANSACTIONS
    try:
        if os.geteuid() != trusted_uid or verify_release(REPO) != old:
            raise ValueError("standalone_stop_installed_release_unproven")
        _trusted_journal(journal, trusted_uid)
        env = _environment(env_file)
        owner = RuntimeShutdown(root=REPO, env=env)
        status, health = owner._get(owner._backend + "/api/health", PROBE_TIMEOUT_S)
        instance = health.get("process_instance_id") if isinstance(health, dict) else None
        if status != 200 or not isinstance(instance, str) or not instance:
            raise ValueError("standalone_stop_instance_unproven")
        prior = _owner_stop_only_target(old, instance)
        marker = journal / (".stop-invoked-" + prior)
        if _trusted_file(marker, trusted_uid) != b"STOP_INVOKED; not install authorization\\n":
            raise ValueError("standalone_stop_intent_unproven")
        for path in journal.glob(".stop-invoked-*"):
            previous = path.name.removeprefix(".stop-invoked-")
            if (re.fullmatch(r"[0-9a-f]{40}", previous) is None
                    or path.is_symlink() or not path.is_file()
                    or path.stat().st_uid != trusted_uid or path.stat().st_mode & 0o077):
                raise ValueError("standalone_stop_other_intent_untrusted")
            if previous == prior:
                continue
            ready = journal / previous / "editor-ready"
            if ready.exists() or ready.is_symlink():
                if ((journal / previous).is_symlink()
                        or _trusted_file(ready, trusted_uid) != previous.encode("ascii")):
                    raise ValueError("standalone_stop_other_transaction_unproven")
                continue
            if (_ordinary_core_frozen_receipt(journal, previous, uid=trusted_uid)
                    or _proven_prior_exceptional_completion(
                        journal, previous, root=REPO, uid=trusted_uid)):
                continue
            raise ValueError("standalone_stop_other_unresolved_intent")
        # A conflicting ready receipt must block before any new final POST,
        # even when the original canonical STOP receipt is missing.
        ready = journal / (".owner-stop-only-ready-" + prior)
        if ready.exists() or ready.is_symlink():
            raise ValueError("standalone_stop_conflicting_ready_receipt")
        # No new STOP or release transaction is authorized. Equal old/target
        # distinguishes this final-phase receipt from an update handoff.
        for phase in ("invoked", "completed"):
            path = _unsealed_paused_receipt_path(journal, prior, phase)
            if path.exists() or path.is_symlink():
                raise ValueError("standalone_stop_continuation_already_invoked")
        db = _database_path(REPO, env)
        def prove():
            return _prove_unsealed_shutdown_refusal(
                journal, old, prior, root=REPO, manifest=MANIFEST,
                owner=owner, db=db, uid=trusted_uid, standalone=True,
            )
        proof = prove()
        if proof[2] != instance:
            raise ValueError("standalone_stop_instance_changed")
        _write_unsealed_paused_receipt(journal, old, prior, old, "invoked", trusted_uid)
        if prove() != proof:
            raise ValueError("standalone_stop_identity_changed")
        result = owner.continue_known_unsealed_shutdown(old, instance)
        if not (isinstance(result, ShutdownResult) and result.ok is True
                and result.runtime_stopped is True and result.scope == SCOPE_ALL):
            raise ValueError("standalone_stop_final_shutdown_unproven")
        _write_unsealed_paused_receipt(journal, old, prior, old, "completed", trusted_uid)
        if not _unsealed_standalone_stop_completed(journal, prior, uid=trusted_uid):
            raise ValueError("standalone_stop_completion_receipt_unproven")
        return "READY: standalone PAPER STOP continuation confirmed; no update or restart"
    except Exception as exc:
        # A lost response or a second refusal retains the one-shot fence.
        return ("BLOCKED: standalone_STOP_continuation_unproven:"
                + type(exc).__name__ + ":" + str(exc).replace("\n", " ")[:160]
                + "; no STOP replay or retry")


def main(argv=None, *, _owner_update_and_start: bool = False,
         _sealed_backend_editor_only: bool = False) -> int:
    from tools.component_control import ACTIONS as component_actions
    parser = _MaintenanceParser(description="Fail-closed one-action PAPER maintenance")
    parser.add_argument("sha")
    parser.add_argument("--action", choices=("stop", "start", "update", "update-and-start", "provision-owner-pc", "telegram-recover", "update-take-closed", "github-status-enable", "github-diagnostic-enable", "owner-release-prepare", "update-after-readonly-stop-refusal", "stop-after-unsealed-refusal", *component_actions),
                        help="single owner action: canonical STOP, PAPER START, or exact stable UPDATE")
    parser.add_argument("--component-request-id", default="", help="exact owner UUID for Robot Close All")
    parser.add_argument("--env-file", type=Path, default=Path("/etc/bybitscanner/paper.env"))
    parser.add_argument("--wait-seconds", type=float, default=0)
    parser.add_argument("--resume-installed-editor-only", action="store_true",
                        help="only after an exact Gitless release was safely installed")
    parser.add_argument("--update-editor-only-from-stable", action="store_true",
                        help="single EDITOR_ONLY update: prepare exact stable Gitless stage and run canonical monolith")
    parser.add_argument("--staged-gitless-editor-only", type=Path,
                        help="owner-approved exact staged checkout; safe-stop and install once")
    parser.add_argument("--continue-confirmed-stop-only", action="store_true",
                        help="continue exact prior confirmed STOP; never invoke STOP again")
    parser.add_argument("--start-paper-after-editor", action="store_true",
                        help="after safe Gitless Editor recovery, start owner PAPER oneshot")
    parser.add_argument("--publish-frontend-only", action="store_true",
                        help="verified existing EDITOR_ONLY; static-only publication, no systemd or STOP")
    parser.add_argument("--frontend-bundle", type=Path,
                        help="exact-SHA Vite artifact; publish static files after EDITOR_ONLY proof")
    parser.add_argument("--frontend-current-index-sha256",
                        help="required for first adoption of an untracked HTTPS index")
    parser.add_argument("--dual-orphan-handoff-20261103", action="store_true",
                        help="separate explicit opt-in to exact JASMY/FLOW protected handoff")
    parser.add_argument("--proven-one-flat-orphan-handoff", action="store_true",
                        help="explicit owner opt-in: one immutable manual Flat/OPEN close, no trade replay")
    parser.add_argument("--take-closed-approved-handoff", action="store_true",
                        help="explicit owner opt-in: one proven legacy APPROVED+PAPER TAKE FLAT handoff")
    parser.add_argument("--resume-one-flat-from-prior-stop", metavar="SHA",
                        help="separately authorized continuation of a proven failed STOP; never replay STOP")
    parser.add_argument("--expected-old-backend", metavar="SHA",
                        help="exact installed Backend observed at the failed STOP")
    parser.add_argument("--expected-installed-sha", metavar="SHA",
                        help="exact independently authorized installed release for staged owner operation")
    args = parser.parse_args(argv)
    if (args.action == "robot-close-all" and not re.fullmatch(r"[0-9a-f]{32}", args.component_request_id)
            or args.component_request_id and args.action != "robot-close-all"):
        parser.error("component-request-id is required only for Robot Close All")
    if args.action == "stop-after-unsealed-refusal" and args.expected_installed_sha is None:
        parser.error("standalone STOP continuation requires an exact installed predecessor")
    if args.expected_installed_sha is not None and (
            args.action not in ("update", "update-and-start", "stop-after-unsealed-refusal")
            or re.fullmatch(r"[0-9a-f]{40}", args.expected_installed_sha) is None
            or args.expected_installed_sha == args.sha):
        parser.error("expected-installed-sha requires a distinct exact owner operation predecessor")
    if args.action is not None:
        try:
            with _owner_action_lifecycle_guard():
                if (args.wait_seconds or args.resume_installed_editor_only
                        or args.update_editor_only_from_stable or args.staged_gitless_editor_only
                        or args.continue_confirmed_stop_only or args.start_paper_after_editor
                        or args.publish_frontend_only or args.frontend_bundle
                        or args.frontend_current_index_sha256 or args.dual_orphan_handoff_20261103
                        or args.proven_one_flat_orphan_handoff
                        or args.take_closed_approved_handoff or args.resume_one_flat_from_prior_stop
                        or args.expected_old_backend):
                    parser.error("one action cannot combine with legacy lifecycle flags")
                if args.expected_installed_sha is not None:
                    # Check after acquiring the existing lifecycle lock, before
                    # staging, STOP or any mutation. A signed request cannot
                    # authorize upgrading a different intervening release.
                    from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
                    try:
                        predecessor = verify_release(REPO)
                    except (ReleaseIdentityBlocked, OSError, ValueError):
                        print("BLOCKED: approved_predecessor_unproven; no mutation")
                        return 2
                    if predecessor != args.expected_installed_sha:
                        print("BLOCKED: approved_predecessor_changed; no mutation")
                        return 2
                if args.action in component_actions:
                    from tools.component_control import run
                    from tools.vps_release_identity import verify_release
                    try:
                        if os.geteuid() != 0 or verify_release(REPO) != args.sha:
                            print("BLOCKED: component_release_identity_unproven")
                            return 2
                        env = _environment(args.env_file)
                        if args.action == "autopilot-paper-auto":
                            from tools.vps_check import OWNER_ENV_FILE, parse_env_file
                            try:
                                meta = OWNER_ENV_FILE.lstat()
                            except FileNotFoundError:
                                pass
                            else:
                                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0
                                        or meta.st_mode & 0o077):
                                    raise ValueError("untrusted_owner_env")
                                env.update(parse_env_file(OWNER_ENV_FILE))
                    except Exception:
                        print("BLOCKED: component_release_or_configuration_unproven")
                        return 2
                    if args.action == "robot-close-all":
                        return run(args.action, sha=args.sha, root=REPO, env=env,
                                   request_id=args.component_request_id)
                    return run(args.action, sha=args.sha, root=REPO, env=env)
                if args.action == "github-diagnostic-enable":
                    from tools.github_diagnostic_runtime import enable_diagnostic
                    status = enable_diagnostic(args.sha)
                    print(status)
                    return 0 if status.startswith("READY:") else 2
                if args.action == "github-status-enable":
                    from tools.github_status_reporter import enable_observer
                    status = enable_observer(args.sha)
                    print(status)
                    return 0 if status.startswith("READY:") else 2
                if args.action == "owner-release-prepare":
                    # Explicit owner UUID under the existing global lock.
                    # Prepare only disabled local files; never STOP, START,
                    # enable a timer or adopt/overwrite credentials.
                    from tools.owner_release_telegram_provision import prepare
                    try:
                        status = prepare(args.sha)
                    except (OSError, ValueError, BlockingIOError):
                        print("BLOCKED: owner_release_prepare_unproven; no runtime change")
                        return 2
                    print(status)
                    return 0
                if args.action == "telegram-recover":
                    # One owner-controlled action: no global resume, gateway, release
                    # switch, STOP, reconcile or trading mutation.
                    from tools.telegram_only_recover import (
                        TelegramRecoveryBlocked, recover,
                    )
                    try:
                        result = recover(args.sha)
                    except TelegramRecoveryBlocked as exc:
                        print("BLOCKED: telegram_only_recovery:"
                              + str(exc)[:160] + "; no retry")
                        return 2
                    except Exception as exc:
                        # Transport, release identity, JSON and other unknown
                        # errors must never trigger a full resume fallback.
                        print("BLOCKED: telegram_only_recovery_unproven:"
                              + type(exc).__name__ + "; no retry")
                        return 2
                    print("READY: " + result)
                    return 0
                if args.action == "stop-after-unsealed-refusal":
                    # New recovery code runs only from the verified exact stage.
                    # The installed release and all service files stay untouched.
                    stage = Path("/var/lib") / ("bybitscanner-stage-git-" + args.sha)
                    project_modules = tuple(
                        (name, mod) for name, mod in sys.modules.items()
                        if name in ("tools", "terminal")
                        or name.startswith(("tools.", "terminal."))
                    )
                    if not _verified_staged_module_bootstrap(
                        args.sha, stage, (("__main__", sys.modules[__name__]),) + project_modules,
                    ):
                        print("BLOCKED: standalone_STOP_stage_unproven; no mutation")
                        return 2
                    status = _continue_standalone_unsealed_stop(
                        args.expected_installed_sha, env_file=args.env_file,
                    )
                    print(status)
                    return 0 if status.startswith("READY:") else 2
                if args.action == "stop":
                    status = _stop_exact_installed_paper_once(args.sha, env_file=args.env_file)
                    print(status)
                    return 0 if status.startswith("READY:") else 2
                if args.action == "provision-owner-pc":
                    # Exactly one owner-controlled monolith action; secrets never cross argv.
                    from tools.vps_simulator_device_provision import provision_owner_pc
                    status = provision_owner_pc(args.sha, env_file=args.env_file)
                    print(status)
                    return 0 if status.startswith("READY:") else 2
                if args.action == "update-after-readonly-stop-refusal":
                    # Exact incident recovery from a verified target stage.
                    # Retire only the proven non-mutating refusal; the normal
                    # successor STOP/activation/start gates still own delivery.
                    from tools.paper_readonly_stop_refusal_recovery import (
                        PRIOR, OLD, seal_readonly_refusal,
                    )
                    from tools.vps_gitless_release_activate import TRANSACTIONS
                    stage = Path("/var/lib") / ("bybitscanner-stage-git-" + args.sha)
                    project_modules = tuple(
                        (name, mod) for name, mod in sys.modules.items()
                        if name in ("tools", "terminal")
                        or name.startswith(("tools.", "terminal."))
                    )
                    if args.sha in (PRIOR, OLD) or not _verified_staged_module_bootstrap(
                        args.sha, stage, (("__main__", sys.modules[__name__]),) + project_modules,
                    ):
                        print("BLOCKED: readonly_stop_recovery_stage_unproven; no STOP")
                        return 2
                    try:
                        ancestry = subprocess.run(
                            ["git", "-C", str(stage), "merge-base", "--is-ancestor", PRIOR, args.sha],
                            capture_output=True, text=True, timeout=15, check=False,
                        )
                        if ancestry.returncode != 0:
                            print("BLOCKED: readonly_stop_successor_missing_prior_package; no STOP")
                            return 2
                        bundle = _prepare_editor_frontend_bundle(args.sha, stage=stage)
                        seal_readonly_refusal(
                            root=REPO, env_file=args.env_file, directory=TRANSACTIONS,
                        )
                    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                        print("BLOCKED: readonly_stop_recovery_unproven:"
                              + type(exc).__name__ + ":" + str(exc)[:200] + "; no STOP")
                        return 2
                    return main([
                        args.sha, "--env-file", str(args.env_file),
                        "--staged-gitless-editor-only", str(stage),
                        "--start-paper-after-editor",
                        *(["--frontend-bundle", str(bundle)] if bundle is not None else []),
                    ])
                if args.action == "update-take-closed":
                    # One exceptional owner UUID, not a second SSH recovery
                    # controller. Only the fully verified exact stable target
                    # stage may execute code missing from the old Backend.
                    stage = Path("/var/lib") / ("bybitscanner-stage-git-" + args.sha)
                    project_modules = tuple(
                        (name, mod) for name, mod in sys.modules.items()
                        if name in ("tools", "terminal")
                        or name.startswith(("tools.", "terminal."))
                    )
                    if not _verified_staged_module_bootstrap(
                        args.sha, stage, (("__main__", sys.modules[__name__]),) + project_modules,
                    ):
                        print("BLOCKED: take_closed_owner_stage_unproven; no STOP")
                        return 2
                    # This exceptional release still includes all merged UI
                    # changes. Build the exact-SHA frontend BEFORE recording
                    # any STOP intent, using the same canonical bundle gate.
                    try:
                        bundle = _prepare_editor_frontend_bundle(args.sha, stage=stage)
                    except (OSError, ValueError) as exc:
                        print("BLOCKED: take_closed_frontend_preflight:"
                              + type(exc).__name__ + "; no STOP")
                        return 2
                    return main([
                        args.sha, "--env-file", str(args.env_file),
                        "--staged-gitless-editor-only", str(stage),
                        "--take-closed-approved-handoff",
                        *(
                            ["--frontend-bundle", str(bundle)]
                            if bundle is not None else []
                        ),
                    ])
                sealed_editor = False
                if args.action == "update" and args.expected_installed_sha is not None:
                    from tools.paper_sealed_backend_recovery import OLD
                    if args.expected_installed_sha == OLD:
                        # The pinned staged update is an exact continuation,
                        # never a fallback to ordinary STOP or PAPER_AUTO.
                        stage = Path("/var/lib") / ("bybitscanner-stage-git-" + args.sha)
                        project_modules = tuple(
                            (name, mod) for name, mod in sys.modules.items()
                            if name in ("tools", "terminal")
                            or name.startswith(("tools.", "terminal."))
                        )
                        if not _verified_staged_module_bootstrap(
                            args.sha, stage, (("__main__", sys.modules[__name__]),) + project_modules,
                        ):
                            print("BLOCKED: sealed_backend_editor_stage_unproven; no STOP")
                            return 2
                        sealed_editor = True
                owner_flags = (
                    ["--update-editor-only-from-stable"] if args.action.startswith("update")
                    else ["--resume-installed-editor-only"]
                )
                if args.action in ("start", "update-and-start"):
                    owner_flags.append("--start-paper-after-editor")
                return main([args.sha, "--env-file", str(args.env_file), *owner_flags],
                            _owner_update_and_start=args.action == "update-and-start",
                            **({"_sealed_backend_editor_only": True} if sealed_editor else {}))
        except (OSError, ValueError, BlockingIOError) as exc:
            print("BLOCKED: owner_action_global_lock_unproven; no mutation")
            return 2
    if args.update_editor_only_from_stable:
        if (args.staged_gitless_editor_only or args.resume_installed_editor_only
                or args.publish_frontend_only
                or args.frontend_bundle or args.frontend_current_index_sha256
                or args.dual_orphan_handoff_20261103
                or args.proven_one_flat_orphan_handoff
                or args.take_closed_approved_handoff
                or args.resume_one_flat_from_prior_stop
                or args.expected_old_backend or args.wait_seconds
                or args.continue_confirmed_stop_only):
            parser.error("automatic Editor update cannot combine with other operations")
        try:
            stage = _prepare_approved_editor_stage(args.sha)
        except (OSError, ValueError) as exc:
            print("BLOCKED: approved_editor_staging_unproven:"
                  + str(exc).replace(chr(10), " ")[:160] + "; no STOP attempted")
            return 2
        if _sealed_backend_editor_only and stage is None:
            print("BLOCKED: sealed_backend_editor_stage_missing; no STOP")
            return 2
        # UI binaries are ignored by Git. Seal them before STOP if Editor
        # sources changed; a backend-only READY cannot prove the web UI.
        bundle = None
        if stage is not None:
            try:
                bundle = _prepare_editor_frontend_bundle(args.sha, stage=stage)
            except (OSError, ValueError) as exc:
                print("BLOCKED: approved_editor_frontend_preflight_unproven:"
                      + str(exc).replace(chr(10), " ")[:160] + "; no STOP attempted")
                return 2
        elif not _installed_frontend_exact_receipt(args.sha):
            # A previous release may have completed Backend/Editor while
            # frontend publication failed. Reuse the sealed exact stage to
            # finish the already-authorized source SHA. No new STOP, Gitless
            # install or LIVE mutation is permitted on this branch.
            try:
                existing_stage = _verified_installed_frontend_stage(args.sha)
                bundle = _prepare_editor_frontend_bundle(
                    args.sha, stage=existing_stage, force_build=True,
                )
                if bundle is None:
                    raise ValueError("installed_frontend_bundle_unavailable")
            except (OSError, ValueError) as exc:
                print("BLOCKED: installed_frontend_recovery_preflight_unproven:"
                      + str(exc).replace(chr(10), " ")[:160]
                      + "; no STOP, restart or PAPER START")
                return 2
            # Recovery of an already installed exact-SHA UI does not need to
            # interrupt a proven healthy PAPER owner. This is NOT permission to
            # publish frontend sources from a newer commit or a second release.
            active_paper = _paper_full_readiness(
                root=REPO, env_file=args.env_file, target=args.sha,
                require_gitless_telegram=True,
            )
            if active_paper.startswith("READY:"):
                from tools.vps_terminal_frontend_publish import (
                    FrontendPublishBlocked, inspect_bundle, publish_frontend,
                )
                try:
                    inspect_bundle(bundle, args.sha)
                    published = publish_frontend(
                        args.sha, bundle=bundle, root=REPO,
                    )
                except (FrontendPublishBlocked, OSError, ValueError, UnicodeError) as exc:
                    print("BLOCKED: active_PAPER_frontend_publication:"
                          + type(exc).__name__ + "; no STOP or restart")
                    return 2
                if (not published.startswith("FRONTEND_READY:")
                        or not _installed_frontend_exact_receipt(args.sha)):
                    print("BLOCKED: active_PAPER_frontend_postcondition_unproven;"
                          " no STOP or restart")
                    return 2
                print("READY: active PAPER preserved; exact installed frontend"
                      " restored without STOP")
                return 0
            # Otherwise keep the original protected EDITOR_ONLY-only recovery.
            if main([args.sha, "--env-file", str(args.env_file),
                     "--resume-installed-editor-only"]) != 0:
                return 2
            if main([args.sha, "--env-file", str(args.env_file),
                     "--publish-frontend-only",
                     "--frontend-bundle", str(bundle)]) != 0:
                return 2
            if not _installed_frontend_exact_receipt(args.sha):
                print("BLOCKED: installed_frontend_recovery_postcondition_unproven;"
                      " no PAPER START")
                return 2
            if args.start_paper_after_editor:
                return main([args.sha, "--env-file", str(args.env_file),
                             "--resume-installed-editor-only",
                             "--start-paper-after-editor"])
            print("READY: already installed exact release and frontend restored")
            return 0
        # Delegate to the owned monolith with the exact preflighted bundle.
        mode = (["--resume-installed-editor-only"] if stage is None
                else ["--staged-gitless-editor-only", str(stage)])
        frontend_flags = (["--frontend-bundle", str(bundle)]
                          if bundle is not None else [])
        return main([args.sha, "--env-file", str(args.env_file),
                     *mode, *frontend_flags,
                     *(["--start-paper-after-editor"] if args.start_paper_after_editor else [])],
                    _owner_update_and_start=_owner_update_and_start,
                    **({"_sealed_backend_editor_only": True} if _sealed_backend_editor_only else {}))
    if args.continue_confirmed_stop_only and (
        not args.staged_gitless_editor_only or args.resume_installed_editor_only
        or args.start_paper_after_editor or args.publish_frontend_only
        or args.dual_orphan_handoff_20261103 or args.proven_one_flat_orphan_handoff
        or args.take_closed_approved_handoff
        or args.resume_one_flat_from_prior_stop or args.expected_old_backend
    ):
        parser.error("confirmed STOP continuation requires only exact Gitless staging")
    if args.take_closed_approved_handoff and args.start_paper_after_editor:
        parser.error("TAKE-closed handoff only installs frozen EDITOR_ONLY; no PAPER START")
    if args.staged_gitless_editor_only and REPO.is_dir():
        # Source must be consistently loaded from the installed release OR
        # from the exact root-owned/stable target worktree. The latter allows
        # new recovery code to run before the old Gitless release is switched,
        # without importing mixed code or modifying the running Backend.
        from tools import vps_gitless_release_activate, vps_release_identity
        project_modules = tuple(
            (name, mod) for name, mod in sys.modules.items()
            if (name in ("tools", "terminal")
                or name.startswith(("tools.", "terminal.")))
        )
        modules = ((sys.modules[__name__], vps_gitless_release_activate,
                    vps_release_identity))
        if any(Path(mod.__file__).resolve().parents[1] != REPO for mod in modules):
            if not _verified_staged_module_bootstrap(
                args.sha, args.staged_gitless_editor_only,
                (("__main__", sys.modules[__name__]),) + project_modules,
            ):
                print("BLOCKED: wrong_Gitless_module_root; unverified target stage")
                return 2
    # A sealed build staged with the Gitless release belongs to the same
    # owner-approved monolith operation; it needs no second frontend command.
    if args.staged_gitless_editor_only is not None and args.frontend_bundle is None:
        staged_bundle = args.staged_gitless_editor_only / "terminal/frontend/dist"
        if (staged_bundle / "frontend-release.json").is_file():
            args.frontend_bundle = staged_bundle
    if args.resume_installed_editor_only and args.staged_gitless_editor_only:
        parser.error("choose exactly one Gitless operation")
    if args.frontend_bundle and not (args.publish_frontend_only
                                    or args.staged_gitless_editor_only):
        parser.error("frontend publication requires --publish-frontend-only or staged Gitless update")
    if args.publish_frontend_only and (not args.frontend_bundle
            or args.resume_installed_editor_only or args.staged_gitless_editor_only
            or args.start_paper_after_editor or args.proven_one_flat_orphan_handoff
            or args.take_closed_approved_handoff
            or args.dual_orphan_handoff_20261103
            or args.resume_one_flat_from_prior_stop
            or args.expected_old_backend):
        parser.error("frontend-only cannot replay STOP, resume, start or exceptional handoff")
    if args.frontend_current_index_sha256 and not args.frontend_bundle:
        parser.error("frontend index pin requires a frontend bundle")
    if args.start_paper_after_editor and not (
        args.staged_gitless_editor_only or args.resume_installed_editor_only
    ):
        parser.error("full PAPER start requires verified Gitless Editor recovery")
    if args.dual_orphan_handoff_20261103 and not args.staged_gitless_editor_only:
        parser.error("exceptional handoff requires staged Gitless operation")
    if args.proven_one_flat_orphan_handoff and not args.staged_gitless_editor_only:
        parser.error("one orphan handoff requires staged Gitless operation")
    if args.take_closed_approved_handoff and not args.staged_gitless_editor_only:
        parser.error("TAKE-closed handoff requires exact staged Gitless operation")
    if sum(bool(x) for x in (
        args.proven_one_flat_orphan_handoff,
        args.dual_orphan_handoff_20261103,
        args.take_closed_approved_handoff,
    )) > 1:
        parser.error("choose exactly one exceptional handoff policy")
    if bool(args.resume_one_flat_from_prior_stop) != bool(args.expected_old_backend):
        parser.error("partial continuation requires both exact old Backend and STOP SHA")
    if args.resume_one_flat_from_prior_stop and (
        not args.staged_gitless_editor_only
        or args.proven_one_flat_orphan_handoff
        or args.take_closed_approved_handoff
        or args.dual_orphan_handoff_20261103
        or args.resume_installed_editor_only
        or args.start_paper_after_editor
    ):
        parser.error("partial one-flat continuation requires Editor staging alone")
    if args.publish_frontend_only:
        # This branch never invokes shutdown, service start, release switch,
        # Robot commands or a DB write. Installed EDITOR_ONLY must be proven.
        from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
        from tools.vps_terminal_frontend_publish import (
            FrontendPublishBlocked, inspect_bundle, publish_frontend,
        )
        try:
            if verify_release(REPO) != args.sha:
                raise FrontendPublishBlocked("installed_frontend_source_sha_mismatch")
            identity = _durable_editor_freeze(REPO, args.env_file)
            if not _editor_runtime_ready(args.sha, identity):
                raise FrontendPublishBlocked("editor_only_runtime_not_proven")
            inspect_bundle(args.frontend_bundle, args.sha)
            status = publish_frontend(
                args.sha, bundle=args.frontend_bundle, root=REPO,
                expected_index_sha256=args.frontend_current_index_sha256,
            )
        except (ReleaseIdentityBlocked, FrontendPublishBlocked,
                OSError, ValueError, UnicodeError, sqlite3.Error) as exc:
            status = "BLOCKED: frontend_only_preflight_or_publication:" + type(exc).__name__
        print(status)
        return 0 if status.startswith("FRONTEND_READY:") else 2
    if args.start_paper_after_editor and (
        args.staged_gitless_editor_only or args.resume_installed_editor_only
    ):
        # A repeated one-action START is read-only when the exact approved
        # Gitless release and all PAPER postconditions are already proven.
        # Do not route an active trading runtime through EDITOR_ONLY freeze,
        # canonical STOP, or systemctl start a second time.
        from tools.vps_release_identity import ReleaseIdentityBlocked, verify_release
        if (len(args.sha) == 40
                and all(ch in "0123456789abcdef" for ch in args.sha)):
            try:
                installed = verify_release(REPO)
            except (ReleaseIdentityBlocked, OSError):
                installed = None
            if installed == args.sha:
                components = {}
                observed = _paper_full_readiness(
                    root=REPO, env_file=args.env_file, target=args.sha,
                    require_gitless_telegram=True, component_report=components,
                )
                if observed.startswith("READY:"):
                    print("READY: exact installed Gitless PAPER already running; no mutation")
                    return 0
                if components.get("paper_core") == "READY":
                    # Never route a healthy trading owner into incident
                    # recovery merely because its Telegram proof failed.
                    if _owner_update_and_start and _sealed_degraded_core(
                            root=REPO, env_file=args.env_file, target=args.sha,
                            report=components):
                        print(_CORE_RUNNING + "; no mutation")
                        return 0
                    print(observed + "; PAPER core preserved; no mutation")
                    return 2
                # A degraded but live PAPER owner must not be mistaken for a
                # stopped EDITOR_ONLY state. In particular REQUIRED with
                # PAPER_AUTO still configured is closed admission, not READY.
                from tools.runtime_intent import Unreachable
                try:
                    blocked = _active_exact_paper_blocker(
                        args.sha, root=REPO, env_file=args.env_file,
                    )
                except Unreachable:
                    # No HTTP reply is not proof of a stopped owner. Continue
                    # only through the existing Editor freeze, exact release,
                    # inactive unit and absent-listener resume gates.
                    blocked = None
                if blocked is not None:
                    # Before selecting any active-owner START/recovery path,
                    # compare configured flags with the proven current process.
                    # A mismatch is not authorization for STOP or a restart.
                    try:
                        preset = _impulse_preset_blocker(
                            _release_preset_environment(REPO, _environment(args.env_file)), args.sha)
                    except (OSError, ValueError):
                        preset = "BLOCKED: PAPER_impulse_preset_configuration_unproven"
                    if preset is not None:
                        print(preset)
                        return 2
                    if blocked.startswith(
                        "BLOCKED: active_exact_PAPER_not_ready; "
                        "Robot=ROBOT_STOPPED/ROBOT_STOPPED"
                    ):
                        blocked = _start_active_stopped_paper(
                            args.sha, root=REPO, env_file=args.env_file,
                        )
                    elif ((blocked.startswith(
                            "BLOCKED: active_PAPER_Robot_RECONCILIATION_REQUIRED")
                            and "reason=ROBOT_PROTECTION_COVERAGE_LOST" in blocked)
                            or blocked.startswith(
                                "BLOCKED: active_exact_PAPER_not_ready; "
                                "Robot=ROBOT_RUNNING/PAUSED")
                            or blocked.startswith(
                                "BLOCKED: active_exact_PAPER_not_ready; "
                                "Robot=ROBOT_RUNNING/READY")):
                        blocked = _recover_active_ingress_overflow(
                            args.sha, root=REPO, env_file=args.env_file,
                        )
                    elif blocked.startswith(
                        "BLOCKED: active_PAPER_Robot_RECONCILIATION_REQUIRED"
                    ):
                        blocked = _recover_active_take_closed(
                            args.sha, root=REPO, env_file=args.env_file,
                        )
                    print(blocked)
                    return 0 if blocked.startswith("READY:") else 2
    if args.resume_one_flat_from_prior_stop:
        from tools.paper_stopped_approved_recovery import (
            recover_one_flat_after_failed_stop,
        )
        try:
            status = recover_one_flat_after_failed_stop(
                target=args.sha, stage=args.staged_gitless_editor_only,
                prior_stop=args.resume_one_flat_from_prior_stop,
                expected_old_sha=args.expected_old_backend,
            )
        except Exception as exc:
            status = ("BLOCKED: one_flat_partial_STOP_recovery:"
                      + type(exc).__name__ + ":"
                      + str(exc).replace(chr(10), " ")[:280]
                      + "; no STOP replay or deployment on unknown outcome")
    elif args.staged_gitless_editor_only:
        status = deploy_staged_editor_only(
            args.sha, stage=args.staged_gitless_editor_only,
            env_file=args.env_file,
            dual_orphan_handoff=args.dual_orphan_handoff_20261103,
            proven_one_flat_orphan_handoff=args.proven_one_flat_orphan_handoff,
            take_closed_approved_handoff=args.take_closed_approved_handoff,
            frontend_bundle=args.frontend_bundle,
            frontend_expected_index_sha256=args.frontend_current_index_sha256,
            confirmed_stop_only=args.continue_confirmed_stop_only,
            require_paper_preset=args.start_paper_after_editor,
            auto_prepare_paused=_owner_update_and_start,
            **({"sealed_backend_editor_only": True} if _sealed_backend_editor_only else {}),
            **({"allow_degraded_telegram": True} if _owner_update_and_start else {}),
        )
    elif args.resume_installed_editor_only:
        status = resume_installed_release(args.sha, root=REPO, env_file=args.env_file)
        if status.startswith("READY:"):
            # EDITOR_ONLY belongs to the exact installed PAPER/Telegram runtime,
            # not the independent MAIN gateway. Seal its proven transaction
            # before MAIN health/ingress checks so a warming gateway cannot
            # strand a ready Editor or force another owner intervention.
            from tools.vps_gitless_release_activate import ActivationBlocked, TRANSACTIONS
            try:
                _complete_stop_intent(TRANSACTIONS, args.sha, uid=0)
            except (ActivationBlocked, OSError, ValueError) as exc:
                status = ("BLOCKED: completed_release_receipt_unproven:"
                          + type(exc).__name__)
        if status.startswith("READY:") and (
            (REPO / "deploy/systemd/bybitscanner-manual-main-read.service").is_file()
            and (REPO / "deploy/terminal_ingress/nginx-authenticated.conf").is_file()
        ):
            from tools.vps_manual_main_gateway import (
                MainGatewayBlocked, prepare_gateway,
            )
            try:
                confirmation = prepare_gateway(
                    args.sha, root=REPO, recover_stale_login=args.start_paper_after_editor,
                )
                if not confirmation.startswith("READY:"):
                    status = "BLOCKED: manual_main_gateway_postcondition_unproven"
            except (MainGatewayBlocked, OSError, ValueError) as exc:
                status = ("BLOCKED: manual_main_gateway_install_unproven:"
                          + type(exc).__name__ + ":" + str(exc)[:160])

    else:
        status = run_maintenance(args.sha, env_file=args.env_file,
                                 wait_seconds=args.wait_seconds)
    if args.start_paper_after_editor and status.startswith("READY:"):
        status = start_installed_paper_from_editor(
            args.sha, root=REPO, env_file=args.env_file, editor_status=status,
            **({"allow_degraded_telegram": True} if _owner_update_and_start else {}),
        )
    print(status)
    return 0 if status.startswith("READY:") else 2


if __name__ == "__main__":
    sys.exit(main())
