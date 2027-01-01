"""Read-only, version-bound host evidence for the desktop handoff.

Executed on the *bound installed* PAPER checkout, never the editor checkout.
Unknown/absent HTTP alone is not a STOPPED observation.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3

from tools.command_center_switch import Evidence, SwitchBlocked

ROOT = Path(__file__).resolve().parents[1]


def read_epoch(db):
    from terminal.domain.models import TradingAccountId
    from terminal.persistence.schema import SCHEMA_VERSION
    from terminal.persistence.sqlite_store import SQLiteStore

    if not db.is_file() or db.is_symlink():
        raise SwitchBlocked("DATABASE_UNPROVEN")
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                          timeout=2, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise SwitchBlocked("SCHEMA_UNPROVEN")
        con.execute("BEGIN")
        store = SQLiteStore(con, db, 2000)
        account = TradingAccountId("paper")
        robot = store.get_robot_runtime_state(account)
        scanner = store.get_scanner_runtime_state(account)
        if robot is None or scanner is None:
            raise SwitchBlocked("EPOCH_UNPROVEN")
        epoch = (robot.mode, robot.recovery_status, robot.version, robot.updated_at_ms)
        if robot.mode == "ROBOT_STOPPED":
            if (robot.recovery_status != "ROBOT_STOPPED" or scanner.mode != "SCANNER_STOPPED"
                    or store._paper_shutdown_blocker_locked(account) is not None):
                raise SwitchBlocked("DURABLE_STOP_UNPROVEN")
        return epoch
    finally:
        con.close()


def observe(root, env, build, *, vps):
    from tools.command_center_observation import observe_contour, fetch_local, _owner, HEALTH, BACKEND
    from tools.legacy_runtime_process import probe_listener_pids
    from tools.runtime_intent import expected_database_identity, PAPER_SAFE_BACKEND_ENV
    from tools.windows_release import _config_gate
    from tools.telegram_poll_identity import digest

    _config_gate(env)
    if (env.get("BYBITSCANNER_PAPER_PORT", "8765") != "8765"
            or any(env.get(k, v).lower() != v for k, v in PAPER_SAFE_BACKEND_ENV.items()
                   if k.startswith("LIVE_"))):
        raise SwitchBlocked("PAPER_CONFIGURATION_UNPROVEN")
    db = Path(env.get("BYBITSCANNER_PAPER_DB") or "paper_runtime.sqlite3")
    if not db.is_absolute():
        db = root / db
    identity = expected_database_identity(root, env)
    epoch = read_epoch(db)
    if epoch[:2] == ("ROBOT_STOPPED", "ROBOT_STOPPED"):
        def absent():
            if any(probe_listener_pids("127.0.0.1", port) for port in (8765, 8766)):
                raise SwitchBlocked("PAPER_LISTENER_PRESENT")
            if vps:
                from tools.vps_release_resume import check_resume
                check_resume(build)
        absent()
        if read_epoch(db) != epoch:
            raise SwitchBlocked("EPOCH_CHANGED")
        absent()
        return Evidence("STOPPED", build, identity, "", *epoch[2:], False)

    if epoch[:2] != ("ROBOT_RUNNING", "READY"):
        raise SwitchBlocked("RUNNING_STATE_UNPROVEN")
    before = _owner(fetch_local(HEALTH))
    view = observe_contour()
    protection = fetch_local(BACKEND + "/api/robot/protection-health")
    after = _owner(fetch_local(HEALTH))
    status = view["status"]
    if (before is None or before != after or before[0] != identity or before[2] != build
            or view["identity"]["database"] != identity
            or view["identity"]["process"] != digest(before[1], "BybitScanner-PAPER-Process-v1")
            or status["robot"] != "ROBOT_RUNNING" or status["recovery"] != "READY"
            or read_epoch(db) != epoch):
        raise SwitchBlocked("LIVE_OWNER_UNPROVEN")
    # Canonical START itself owns readiness; this is an independent final
    # observation, not an admission grant. An existing degraded source may STOP.
    health = fetch_local(HEALTH)
    if _owner(health) != after:
        raise SwitchBlocked("LIVE_OWNER_CHANGED")
    ready = (health.get("robot_admission_ready") is True
             and health.get("scanner_acceptance_ready") is True
             and status["scanner"] == "SCANNER_RUNNING"
             and status["telegram"] == "READY"
             and status["assessment"] == "OBSERVED"
             and status["coverage"] in ("REPORTED_COVERED", "NOT_APPLICABLE")
             and protection.get("healthy") is True)
    return Evidence("RUNNING", build, identity, view["identity"]["process"],
                    *epoch[2:], ready)


def main():
    try:
        from tools.vps_release_identity import verify_release, windows_checkout_sha
        if os.name == "nt":
            from tools.windows_lifecycle import lifecycle_lock
            from tools.windows_release import ORIGINS
            import subprocess
            # The canonical release strips inherited Git redirection variables.
            # Do so in this isolated observer only; never change user settings.
            for key in list(os.environ):
                if key.upper().startswith("GIT_"):
                    del os.environ[key]
            with lifecycle_lock(ROOT):
                reply = subprocess.run(["git", "--no-optional-locks", "-C", str(ROOT),
                                        "remote", "get-url", "origin"],
                                       capture_output=True, text=True, timeout=10, check=False)
                if reply.returncode or reply.stdout.strip() not in ORIGINS:
                    raise SwitchBlocked("ORIGIN_UNPROVEN")
                build = windows_checkout_sha(ROOT)
                if not build:
                    raise SwitchBlocked("BUILD_UNPROVEN")
                evidence = observe(ROOT, os.environ, build, vps=False)
        else:
            from tools.paper_maintenance import _owner_action_lifecycle_guard
            from tools.stop_robot_runtime import _environment
            with _owner_action_lifecycle_guard():
                build = verify_release(ROOT)
                evidence = observe(ROOT, _environment(Path("/etc/bybitscanner/paper.env")),
                                   build, vps=True)
        print(json.dumps(asdict(Evidence.parse(asdict(evidence))), separators=(",", ":")))
        return 0
    except Exception:
        # Never disclose local paths, bot tokens or arbitrary protection data.
        print("SWITCH_OBSERVATION_UNPROVEN")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
