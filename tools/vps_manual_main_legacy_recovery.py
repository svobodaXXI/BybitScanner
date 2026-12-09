"""One-incident, owner-only MAIN reconciliation (#930), never a trade or replay.

Called only from the protected MAIN lifecycle CLI. A read-only preflight binds
the exact unchanged historical ledger, verified startup and SDK provenance,
and current exchange observation. Empty exchange history is corroboration,
not the proof of non-dispatch. No generic UNKNOWN override.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import stat
from urllib.parse import quote

from terminal.application.manual_main_trading import (
    LEGACY_ZERO_ATTEMPT_ACTION, LEGACY_ZERO_ATTEMPT_BUILD, ManualMainTradeLedger,
)
from tools import vps_manual_main_gateway as gateway

LEDGER = Path("/var/lib/bybitscanner-manual-main/main.actions.sqlite3")
# Owner's exact stat receipt, 2026-12-02 09:52:04.133874016 UTC.
_LEDGER_STAMP = 1796205124133874016
_LEDGER_INODE = 1629918
_LEDGER_SIZE = 12288
_SDK_STAMPS = {
    "pybit/_http_manager.py": 1792931629761019994,
    "pybit/unified_trading.py": 1792931629768020116,
    "pybit-5.17.0.dist-info/METADATA": 1792931629768020116,
}
_REQUIRE = gateway._require


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sdk_evidence(root: Path) -> dict:
    dist = importlib.metadata.distribution("pybit")
    _REQUIRE(dist.version == "5.17.0", "legacy_main_sdk_version_changed")
    package_root = root / "venv/lib/python3.12/site-packages"
    facts = {}
    for name, stamp in _SDK_STAMPS.items():
        path = Path(dist.locate_file(name))
        _REQUIRE(path.resolve() == (package_root / name).resolve()
                 and not path.is_symlink(), "legacy_main_sdk_path_unproven")
        info = path.stat()
        _REQUIRE(stat.S_ISREG(info.st_mode)
                 and info.st_mtime_ns == info.st_ctime_ns == stamp,
                 "legacy_main_sdk_provenance_changed")
        facts[name] = _digest(path.read_bytes())
    # Both request loops use max_retries as the total attempt budget.
    lines = (package_root / "pybit/_http_manager.py").read_text().splitlines()
    for start in (230, 269):
        _REQUIRE(lines[start - 1].strip() == "retries_attempted = self.max_retries"
                 and lines[start + 1].strip() == "while retries_attempted > 0:"
                 and lines[start + 2].strip() == "retries_attempted -= 1",
                 "legacy_main_sdk_request_loop_changed")
    return facts


def _journal_evidence(*, run) -> str:
    raw = gateway._command([
        "journalctl", "-u", gateway.UNIT, "--since", "2026-12-02 09:30:00 UTC",
        "--until", "2026-12-02 10:00:00 UTC", "--utc", "--no-pager", "-o", "json",
    ], run=run)
    lifecycle = []
    for line in raw.splitlines():
        row = json.loads(line)
        msg = row.get("MESSAGE", "")
        if isinstance(msg, str) and msg.startswith(("VERIFIED:", "Starting ",
                                                    "Started ", "Stopping ", "Stopped ")):
            lifecycle.append(row)
    prefix = "bybitscanner-manual-main-read.service - BybitScanner independent manual MAIN gateway (loopback)"
    expected = [
        "Stopping " + prefix + "...", "Stopped " + prefix + ".",
        "Starting " + prefix + "...",
        "VERIFIED: tracked release contents and approved manifest match " + LEGACY_ZERO_ATTEMPT_BUILD,
        "Started " + prefix + ".",
    ]
    _REQUIRE([row.get("MESSAGE") for row in lifecycle] == expected
             and [row.get("_PID") for row in lifecycle] == ["1", "1", "1", "3729085", "1"]
             and lifecycle[3].get("_SYSTEMD_UNIT") == gateway.UNIT,
             "legacy_main_historical_unit_unproven")
    stamps = [int(row["__REALTIME_TIMESTAMP"]) for row in lifecycle]
    _REQUIRE(stamps == sorted(stamps)
             and stamps[-1] // 1_000_000 == 1796204397
             and stamps[-1] * 1000 < _LEDGER_STAMP,
             "legacy_main_historical_start_unproven")
    return _digest(json.dumps([expected, stamps], separators=(",", ":")).encode())


def _ledger_evidence(path: Path, *, uid: int, gid: int) -> tuple[tuple[str, str], str]:
    parent = path.parent.lstat()
    info = path.lstat()
    _REQUIRE(stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid
             and not parent.st_mode & 0o077
             and stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_gid == gid
             and not info.st_mode & 0o077 and info.st_nlink == 1
             and info.st_ino == _LEDGER_INODE and info.st_size == _LEDGER_SIZE
             and info.st_mtime_ns == info.st_ctime_ns == _LEDGER_STAMP,
             "legacy_main_ledger_provenance_changed")
    _REQUIRE(not any(os.path.lexists(str(path) + suffix)
                     for suffix in ("-journal", "-wal", "-shm")),
             "legacy_main_ledger_busy")
    digest = _digest(path.read_bytes())
    identity = ManualMainTradeLedger.inspect_legacy_zero_attempt(path)
    after = path.lstat()
    _REQUIRE((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
             == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
             and _digest(path.read_bytes()) == digest, "legacy_main_ledger_changed")
    return identity, digest


def _observe(account: str, *, open_url, resolved: bool = False) -> None:
    url = ("http://127.0.0.1:8771/api/manual-main/accounts/"
           + quote(account, safe="") + "/reconciliation-evidence")
    with open_url(url, timeout=30) as reply:
        raw = reply.read(4097)
        _REQUIRE(reply.status == 200 and len(raw) <= 4096, "legacy_main_evidence_unavailable")
    body = json.loads(raw)
    _REQUIRE(body.get("ok") is True, "legacy_main_evidence_unavailable")
    evidence = body.get("evidence", {})
    if resolved:
        _REQUIRE(evidence.get("status") == "NO_UNRESOLVED_ACTION",
                 "legacy_main_postcheck_unproven")
        return
    _REQUIRE(evidence.get("status") == "OBSERVATION_ONLY"
             and evidence.get("action_id") == LEGACY_ZERO_ATTEMPT_ACTION
             and evidence.get("operation") == "limit" and evidence.get("state") == "UNKNOWN"
             and evidence.get("sources") == {
                 "realtime": {"status": "NOT_FOUND_INCONCLUSIVE"},
                 "history": {"status": "NOT_FOUND_INCONCLUSIVE"},
             }, "legacy_main_exchange_contradiction_or_unavailable")


def _commit(path: Path, identity: tuple[str, str], proof: str, *, uid: int, gid: int) -> None:
    # Preserve the independent service's SQLite ownership, including any
    # rollback journal. The root lifecycle lock remains held by this process.
    old_gid = os.getegid()
    try:
        os.setegid(gid)
        os.seteuid(uid)
        try:
            ledger = ManualMainTradeLedger(path)
            try:
                ledger.reconcile_legacy_zero_attempt(identity, proof)
            finally:
                ledger.close()
        finally:
            os.seteuid(0)
    finally:
        os.setegid(old_gid)


def recover(target: str, *, root: Path, expected_revision: str,
            apply_proof: str | None, run, open_url, verify) -> str:
    """Preflight by default. Apply only the exact separately approved proof."""
    import pwd
    import grp

    _REQUIRE(os.geteuid() == 0, "legacy_main_root_required")
    _REQUIRE(verify(root) == target, "legacy_main_release_not_installed")
    policy = gateway._main_policy()
    _REQUIRE(policy is True and gateway.manual_main_policy_revision(policy) == expected_revision,
             "legacy_main_policy_changed")
    installed = gateway._unit_attested(root, unit_dir=gateway.UNIT_DIR, uid=0)
    _REQUIRE(gateway._service_state(run=run, installed=installed) == "active",
             "legacy_main_active_gateway_required")
    site, before, updated = gateway.inspect_authenticated_site(root=root, run=run)
    _REQUIRE(before == updated, "legacy_main_ingress_change_required")
    gateway._read_gateway_health(open_url=open_url, expected_enabled=policy,
                                 expected_revision=expected_revision)
    gateway._verify_anonymous_denial(open_url=open_url)
    gateway._verify_effective_login(root=root, open_url=open_url)
    uid = pwd.getpwnam("bybitscanner").pw_uid
    gid = grp.getgrnam("bybitscanner").gr_gid
    sdk = _sdk_evidence(root)
    journal = _journal_evidence(run=run)
    identity, digest = _ledger_evidence(LEDGER, uid=uid, gid=gid)
    _observe(identity[0], open_url=open_url)
    proof = _digest(json.dumps({
        "target": target, "policy": expected_revision, "incident": LEGACY_ZERO_ATTEMPT_BUILD,
        "action": LEGACY_ZERO_ATTEMPT_ACTION, "identity": identity,
        "ledger": digest, "sdk": sdk, "journal": journal,
    }, sort_keys=True, separators=(",", ":")).encode())
    if apply_proof is None:
        return "READY: legacy MAIN preflight only; proof_sha256=" + proof
    _REQUIRE(apply_proof == proof, "legacy_main_approved_proof_changed")
    # Quiesce only this independent worker; no queued trading request can
    # cross the resolution boundary. PAPER and the MAIN policy are untouched.
    gateway._command(["systemctl", "stop", gateway.UNIT], run=run)
    _REQUIRE(gateway._service_state(run=run, installed=installed) in ("inactive", "failed")
             and not gateway._main_port_listening(),
             "legacy_main_worker_stop_unproven")
    _REQUIRE(verify(root) == target and site.read_bytes() == before
             and gateway.manual_main_policy_revision(gateway._main_policy()) == expected_revision
             and _ledger_evidence(LEDGER, uid=uid, gid=gid) == (identity, digest),
             "legacy_main_post_stop_precondition_changed")
    _commit(LEDGER, identity, proof, uid=uid, gid=gid)
    # Only restore the already active worker under the exact unchanged policy.
    # A failure here is not a reason to repeat the durable resolution.
    try:
        _REQUIRE(site.read_bytes() == before, "legacy_main_ingress_changed")
        gateway.prepare_gateway(target, root=root, run=run, open_url=open_url, verify=verify)
        _observe(identity[0], open_url=open_url, resolved=True)
    except Exception as exc:
        raise gateway.MainGatewayBlocked(
            "legacy_main_resolution_committed_worker_postcheck_unproven_no_retry") from exc
    return "READY: exact legacy MAIN action resolved; original identity retained; no exchange order sent"
