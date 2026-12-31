"""Owner-protected host wiring. Fixed read-only GitHub diagnostic only."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import sqlite3
import subprocess
import time

from Crypto.Signature import eddsa
import requests

from tools import github_diagnostic_protocol as protocol
from tools.github_diagnostic_journal import DiagnosticJournal
from tools.github_diagnostic_transport import GitHubDiagnosticTransport
from tools.github_status_reporter import TOKEN_FILE, _get, _token
from tools.vps_release_identity import MANIFEST, ROOT, SHA40, git_blob_hash, _safe_file, verify_release
from tools.vps_gitless_release_activate import TRANSACTIONS, _atomic_file, _manifest, _trusted_file

CONFIG_DIR = Path("/etc/bybitscanner/github-diagnostic")
STATE_DIR = Path("/var/lib/bybitscanner-github-diagnostic")
NAMES = ("bybitscanner-github-diagnostic.service", "bybitscanner-github-diagnostic.timer")
SOURCES = ("tools/github_diagnostic_runtime.py", "tools/github_diagnostic_journal.py",
           "tools/github_diagnostic_protocol.py", "tools/github_diagnostic_transport.py",
           "tools/github_status_reporter.py", "tools/palantir_query_contract.py",
           "tools/palantir_hpke_envelope.py", "tools/windows_palantir.py",
           "tools/vps_release_identity.py",
           "tools/vps_gitless_release_activate.py")
PINNED = SOURCES + tuple("deploy/systemd/" + name for name in NAMES)
OWNER_SOURCES = ("tools/vps_owner_control.py", "tools/paper_maintenance.py",
                 "tools/runtime_intent.py", "tools/stop_robot_runtime.py")
START_SOURCES = ("tools/flat_paper_recovery_transition.py", "tools/vps_check.py",
                 "tools/vps_release_resume.py", "tools/vps_systemd_unit_prepare.py")


def _config(directory=CONFIG_DIR, *, uid=0):
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o077:
        raise ValueError("unprotected diagnostic configuration directory")
    fd = os.open(directory / "config.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o077:
            raise ValueError("unprotected diagnostic configuration")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversize diagnostic configuration")
    config = json.loads(raw, object_pairs_hook=protocol._unique_pairs)
    if (type(config) is not dict
            or set(config) != {"enabled", "release_sha", "audience", "issuer_public", "responder_seed"}
            or type(config["enabled"]) is not bool
            or type(config["release_sha"]) is not str or not SHA40.fullmatch(config["release_sha"])
            or type(config["audience"]) is not str or not protocol._HEX32.fullmatch(config["audience"])):
        raise ValueError("invalid diagnostic configuration")
    keys = []
    for name in ("issuer_public", "responder_seed"):
        value = config[name]
        if type(value) is not str or len(value) != 64:
            raise ValueError("invalid diagnostic key")
        raw = bytes.fromhex(value)
        if raw.hex() != value or len(raw) != 32:
            raise ValueError("noncanonical diagnostic key")
        keys.append(raw)
    issuer = eddsa.import_public_key(keys[0])
    responder = eddsa.import_private_key(keys[1])
    if issuer == responder.public_key():
        raise ValueError("diagnostic keys must be independent")
    return config, issuer, responder


def _pin_release(expected_sha, root=ROOT, manifest_path=MANIFEST, *, uid=0):
    manifest = _manifest(_trusted_file(manifest_path, uid))
    if manifest["build_sha"] != expected_sha:
        raise ValueError("diagnostic release pin differs")
    for name in PINNED:
        if manifest["blobs"].get(name) != git_blob_hash(_trusted_file(_safe_file(root, name), uid)):
            raise ValueError("diagnostic source not pinned")


def read_pin_status(expected_sha, *, root=ROOT, manifest_path=MANIFEST,
                    config_dir=CONFIG_DIR, uid=0):
    """Read only the local opt-in and exact release pin; not delivery health."""
    try:
        if os.geteuid() != uid:
            return "UNPROVEN"
        try:
            config_dir.lstat()
        except FileNotFoundError:
            return "UNCONFIGURED"
        config, _, _ = _config(config_dir, uid=uid)
        if not config["enabled"]:
            return "DISABLED"
        if config["release_sha"] != expected_sha:
            return "MISMATCH"
        _pin_release(expected_sha, root, manifest_path, uid=uid)
        return "MATCHED"
    except Exception:
        return "UNPROVEN"


def _retargeted_drain_proven(transactions, old_sha, target, transaction, *, uid):
    """Recognize only a protected PAUSED continuation to a different target.

    The caller holds the release/journal locks and has already verified the
    exact installed manifest and pinned receipt reader. This is diagnostic
    continuity only, never STOP/install authorization.
    """
    from tools.paper_maintenance import (
        _confirmed_stop_receipt, _known_drain_receipt,
        _unsealed_paused_payload, _unsealed_paused_receipt,
    )

    # A successor with its own STOP/deferred intent is not this transition.
    phases = ("deferred", "continuation-invoked", "completed")
    forbidden = (
        ".stop-invoked-" + target, ".stop-confirmed-" + target,
        *(".known-natural-drain-" + phase + "-" + target for phase in phases),
    )
    if any(os.path.lexists(transactions / name) for name in forbidden):
        raise ValueError("conflicting retargeted transition receipts")

    matches = []
    prefix = ".unsealed-paused-invoked-"
    for path in transactions.glob(prefix + "*"):
        prior = path.name.removeprefix(prefix)
        if not SHA40.fullmatch(prior) or prior in (old_sha, target):
            continue
        if _trusted_file(path, uid) == _unsealed_paused_payload(old_sha, prior, target):
            matches.append(prior)
    if len(matches) != 1:
        return False

    prior = matches[0]
    if os.path.lexists(transactions / prior):
        raise ValueError("prior transition already installed")
    if _confirmed_stop_receipt(transactions, prior, old_sha, uid=uid):
        raise ValueError("prior STOP unexpectedly confirmed")
    # The canonical legacy PAUSED continuation can seal both phases without
    # a deferred receipt. Validate a deferred receipt if present, but require
    # the exact protected invoked/completed pair in either case. The confirmed
    # STOP reader above also validates the original STOP intent bytes.
    _known_drain_receipt(
        transactions, prior, old_sha, phase="deferred", uid=uid,
    )
    if any(_known_drain_receipt(transactions, prior, old_sha, phase=phase, uid=uid)
           for phase in phases[1:]):
        raise ValueError("conflicting same-target drain continuation")
    if not _unsealed_paused_receipt(
        transactions, old_sha, prior, target, "completed", uid,
    ):
        return False
    _trusted_file(transaction / "units.json", uid)
    return True


def carry_forward_pin(*, root=ROOT, manifest_path=MANIFEST, transactions=TRANSACTIONS,
                      config_dir=CONFIG_DIR, state_dir=STATE_DIR,
                      unit_dir=Path("/etc/systemd/system"), uid=0):
    """Continue an existing opt-in across one proven owner UPDATE.

    No activation, polling, journal recreation or trading/service action.
    The canonical install lock and receipt bind the previous and new SHA.
    """
    if os.geteuid() != uid:
        raise ValueError("owner required")
    if not os.path.lexists(config_dir):
        return "SKIPPED_UNCONFIGURED"
    config, _, _ = _config(config_dir, uid=uid)
    if not config["enabled"]:
        return "SKIPPED_DISABLED"
    manifest = _manifest(_trusted_file(manifest_path, uid))
    old_sha, target = config["release_sha"], manifest["build_sha"]
    if old_sha == target:
        return "UNCHANGED"
    for directory, mask in ((transactions.parent, 0o022), (transactions, 0o077)):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & mask:
            raise ValueError("unprotected release transaction directory")
    fd = os.open(transactions / ".release.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            raise ValueError("unprotected release lock")
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        journal = DiagnosticJournal(state_dir)
        with journal._lock():
            journal._load()
            # Never overwrite a concurrent disable or a different owner pin.
            if _config(config_dir, uid=uid)[0] != config:
                raise ValueError("diagnostic configuration changed")
            if _manifest(_trusted_file(manifest_path, uid)) != manifest:
                raise ValueError("installed manifest changed")
            transaction = transactions / target
            info = transaction.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
                raise ValueError("unprotected target transaction")
            previous = _manifest(_trusted_file(transaction / "old.json", uid))
            successor = _manifest(_trusted_file(transaction / "target.json", uid))
            if previous["build_sha"] != old_sha or successor != manifest:
                raise ValueError("owner transition identity unproven")
            if verify_release(root, manifest_path, require_protected_manifest=(uid == 0)) != target:
                raise ValueError("installed release unproven")
            _pin_release(target, root, manifest_path, uid=uid)
            reader = "tools/paper_maintenance.py"
            if manifest["blobs"].get(reader) != git_blob_hash(
                _trusted_file(_safe_file(root, reader), uid)
            ):
                raise ValueError("release receipt reader not pinned")
            from tools.paper_maintenance import _confirmed_stop_receipt, _known_drain_receipt

            # The initial failed STOP never becomes an ordinary success.
            # Its same-target deferred continuation has its own three
            # immutable, exact predecessor/target receipts.
            if os.path.lexists(transactions / (".stop-invoked-" + target)):
                ordinary = _confirmed_stop_receipt(transactions, target, old_sha, uid=uid)
                phases = tuple(
                    _known_drain_receipt(transactions, target, old_sha, phase=phase, uid=uid)
                    for phase in ("deferred", "continuation-invoked", "completed")
                )
                if ordinary:
                    if any(phases):
                        raise ValueError("conflicting owner transition receipts")
                elif not all(phases):
                    raise ValueError("owner transition unproven")
            elif not _retargeted_drain_proven(
                transactions, old_sha, target, transaction, uid=uid,
            ):
                raise ValueError("owner transition unproven")
            info = unit_dir.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
                raise ValueError("unprotected unit directory")
            for name in NAMES:
                rel = "deploy/systemd/" + name
                if (previous["blobs"].get(rel) != successor["blobs"].get(rel)
                        or git_blob_hash(_trusted_file(unit_dir / name, uid)) != successor["blobs"].get(rel)):
                    raise ValueError("diagnostic unit continuity unproven")
            # The existing root-only opt-in, independent keys and replay
            # receipts survive unchanged; only the exact release pin advances.
            if _config(config_dir, uid=uid)[0] != config:
                raise ValueError("diagnostic configuration changed")
            _atomic_file(config_dir / "config.json",
                         json.dumps({**config, "release_sha": target}).encode("ascii"), 0o600)
            return "ADVANCED"


def assert_enable_ready(expected_sha, *, root=ROOT, manifest_path=MANIFEST,
                        config_dir=CONFIG_DIR, state_dir=STATE_DIR, uid=0):
    config, _, _ = _config(config_dir, uid=uid)
    if not config["enabled"] or config["release_sha"] != expected_sha:
        raise ValueError("owner opt-in or release pin absent")
    _pin_release(expected_sha, root, manifest_path, uid=uid)
    journal = DiagnosticJournal(state_dir)
    with journal._lock():
        journal._load()


def _paper_activity_snapshot(store, until_ms, expected_sha):
    from terminal.domain.models import TradingAccountId

    account = TradingAccountId("paper")
    since_ms = until_ms - protocol.ACTIVITY_WINDOW_MS
    with store.read_snapshot():
        if (store.get_robot_runtime_state(account) is None
                or store.get_robot_autopilot_state(account) is None):
            raise ValueError("PAPER runtime history unavailable")
        summary = store.summarize_recent_robot_auto_decisions(
            account, since_ms=since_ms, until_ms=until_ms,
            limit=protocol.ACTIVITY_SAMPLE_LIMIT, include_reentry_breakdown=True,
        )
        result = dict(state="OBSERVED", build_sha=expected_sha, since_ms=since_ms,
                      until_ms=until_ms, sample_count=summary["sample_count"],
                      truncated=summary["truncated"])
        result.update(dict.fromkeys(protocol._ACTIVITY_COUNTS, 0))
        for row in summary["counts"]:
            if row["mode"] != "PAPER_AUTO":
                continue
            outcome, reason, count = row["outcome"], row["reason_code"], row["count"]
            bucket = {"ALLOW": "paper_auto_allow", "WAIT": "paper_auto_wait"}.get(
                outcome, "paper_auto_other")
            result[bucket] += count
            if outcome == "WAIT":
                reason_bucket = {
                    "PORTFOLIO_AGGREGATE_CAP": "wait_portfolio_cap",
                    "REENTRY_THESIS_UNPROVEN": "wait_reentry",
                    "SYMBOL_OWNED": "wait_symbol_owned",
                }.get(reason)
                if reason_bucket is not None:
                    result[reason_bucket] += count
        result["last_attempt_trade_unproven"] = sum(
            row["count"] for row in summary["reentry_breakdown"]
            if row["blocker"] == "LAST_ATTEMPT_TRADE_UNPROVEN")
        result["approved_candidates"] = sum(
            c.status == "APPROVED" for c in store.load_active_robot_candidate_states(account))
        result["working_entry_limits"] = len(store.load_active_robot_entry_orders(account))
        result["entries"] = sum(
            since_ms <= t.entry_time_ms < until_ms
            for t in store.load_robot_trades_with_events_since(account, since_ms))
        result["open_positions"] = len(store.load_open_position_projections(account))
    return result


def _read_native_stages(since_ms, until_ms, *, run=subprocess.run):
    """Fixed bounded journal observation; never return messages or identities.

    The first flush is a boundary witness, not a counted sample: it can
    contain pre-window activity. Observed counts describe retained flushes,
    not proof of continuous journal coverage or a complete trading history.
    """
    unknown = {"state": "UNKNOWN"}
    unit = "bybitscanner-paper-backend.service"
    marker = "Native PAPER entry stages: "
    try:
        if (type(since_ms) is not int or type(until_ms) is not int
                or not 0 <= since_ms < until_ms
                or until_ms - since_ms > protocol.ACTIVITY_WINDOW_MS):
            return unknown

        def invocation():
            value = run(["systemctl", "show", "--property=InvocationID", "--value", unit],
                        capture_output=True, text=True, timeout=3, check=True).stdout.strip()
            if not protocol._HEX32.fullmatch(value) or value == "0" * 32:
                raise ValueError("unproven backend invocation")
            return value

        before = invocation()
        # Round the lower bound up, never include a pre-start journal record.
        limit = protocol.NATIVE_STAGE_SAMPLE_LIMIT + 2
        output = run([
            "journalctl", "--unit=" + unit, "_SYSTEMD_INVOCATION_ID=" + before,
            "--since=@" + str((since_ms + 999) // 1000),
            "--until=@" + str(until_ms // 1000), "--grep=" + marker,
            "--no-pager", "--output=json", "--output-fields=MESSAGE",
            "--reverse", "--lines=" + str(limit),
        ], capture_output=True, text=True, timeout=5, check=True).stdout
        if invocation() != before or len(output) > 2_000_000:
            return unknown
        # Explicit newest-first journal query; consume oldest first.
        rows = output.splitlines()[::-1]
        # The extra row is a truncation sentinel; do not claim a partial set.
        if not 2 <= len(rows) < limit:
            return unknown
        counts = dict.fromkeys(protocol.NATIVE_STAGE_COUNTS, 0)
        first = previous = None
        for line in rows:
            row = json.loads(line, object_pairs_hook=protocol._unique_pairs)
            stamp = row["__REALTIME_TIMESTAMP"]
            if type(stamp) is not str or not stamp.isascii() or not stamp.isdecimal():
                return unknown
            stamp = int(stamp) // 1000
            if (not since_ms <= stamp <= until_ms
                    or (previous is not None and stamp <= previous)):
                return unknown
            message = row["MESSAGE"]
            if type(message) is not str or marker not in message:
                return unknown
            values = json.loads(message.split(marker, 1)[1],
                                object_pairs_hook=protocol._unique_pairs)
            if type(values) is not dict or len(values) > 512:
                return unknown
            if first is None:
                first = stamp
            else:
                for key in counts:
                    value = values.get(key, 0)
                    if type(value) is not int or not 0 <= value <= 100_000 - counts[key]:
                        return unknown
                    counts[key] += value
            previous = stamp
        result = dict(state="OBSERVED", since_ms=first, until_ms=previous,
                      sample_count=len(rows) - 1, counts=counts)
        return protocol._safe_native_stages(
            result, dict(since_ms=since_ms, until_ms=until_ms))
    except Exception:
        return unknown


def _palantir_box_snapshot(store, *, since_ms=None, until_ms=None):
    """Bounded, consistent read using the store's verified candidate decoder."""
    from terminal.domain.models import TradingAccountId
    from terminal.persistence.sqlite_store import _robot_candidate_from_row
    from tools.palantir_query_contract import candidate_status_summary

    if (since_ms is None) != (until_ms is None):
        raise ValueError("incomplete diagnostic time window")
    if since_ms is not None and (type(since_ms) is not int or type(until_ms) is not int
                                  or not 0 <= since_ms < until_ms
                                  or until_ms - since_ms > 86_400_000):
        raise ValueError("invalid diagnostic time window")
    account = TradingAccountId("paper")
    with store.read_snapshot():
        if (store.get_robot_runtime_state(account) is None
                or store.get_robot_autopilot_state(account) is None):
            raise ValueError("PAPER runtime history unavailable")
        if since_ms is None:
            rows = store._connection.execute(
                "SELECT * FROM robot_candidates WHERE trading_account_id=? "
                "ORDER BY approved_at_ms, candidate_id LIMIT 2001", (account.value,),
            ).fetchall()
        else:
            rows = store._connection.execute(
                "SELECT * FROM robot_candidates WHERE trading_account_id=? "
                "AND ((approved_at_ms >= ? AND approved_at_ms < ?) "
                "OR status IN ('APPROVED', 'OPEN')) "
                "ORDER BY approved_at_ms, candidate_id LIMIT 2001",
                (account.value, since_ms, until_ms),
            ).fetchall()
        if len(rows) > 2000:
            raise ValueError("candidate snapshot exceeds safe bound")
        summary = candidate_status_summary(
            (_robot_candidate_from_row(row) for row in rows), max_candidates=2000)
        if since_ms is not None:
            from tools.palantir_query_contract import paper_wait_reason_summary
            admission = store.summarize_recent_robot_auto_decisions(
                account, since_ms=since_ms, until_ms=until_ms, limit=1000, pattern="IKIGAI_BOX")
            summary["admission"] = paper_wait_reason_summary(admission)
    return {"state": "OBSERVED", **summary}


def _read_palantir_box(*, root, manifest_path, expected_sha, fetch, clock, uid,
                       env_file=Path("/etc/bybitscanner/paper.env")):
    """Fail closed on release, source, database, or runtime identity ambiguity."""
    unknown = {"state": "UNKNOWN"}
    try:
        if verify_release(root, manifest_path, require_protected_manifest=(uid == 0)) != expected_sha:
            return unknown
        from tools.stop_robot_runtime import _database_path, _environment
        from terminal.persistence.sqlite_store import SQLiteStore
        from tools.github_status_reporter import BACKEND

        path = _database_path(root, _environment(env_file))
        if not path.is_file() or path.is_symlink():
            return unknown
        before = fetch(BACKEND + "/api/health")
        if (before.get("ok") is not True or before.get("component") != "paper_backend"
                or before.get("mode") != "paper" or before.get("paper_live_safe") is not True
                or before.get("build_sha") != expected_sha
                or not isinstance(before.get("process_instance_id"), str)
                or not before["process_instance_id"]):
            return unknown
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 2
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
            store = SQLiteStore(connection, path, 1000)
            if before.get("database_identity") != store.database_identity:
                return unknown
            now_ms = int(clock() * 1000)
            result = _palantir_box_snapshot(
                store, since_ms=max(0, now_ms - 86_400_000), until_ms=now_ms)
        finally:
            connection.close()
        after = fetch(BACKEND + "/api/health")
        identity_fields = ("ok", "component", "mode", "paper_live_safe", "build_sha",
                           "process_instance_id", "database_identity")
        if any(after.get(k) != before.get(k) for k in identity_fields):
            return unknown
        return result
    except Exception:
        return unknown


def _read_paper_activity(*, root, manifest_path, expected_sha, fetch, clock, uid,
                         env_file=Path("/etc/bybitscanner/paper.env")):
    """One bounded off-owner read-only snapshot, with no public raw fields."""
    unknown = {"state": "UNKNOWN"}
    try:
        # Additional imported reader sources are authenticated against the
        # exact installed release before loading or touching persistence.
        if verify_release(root, manifest_path, require_protected_manifest=(uid == 0)) != expected_sha:
            return unknown
        from tools.stop_robot_runtime import _database_path, _environment
        from terminal.persistence.sqlite_store import SQLiteStore
        from terminal.domain.models import TradingAccountId
        from tools.github_status_reporter import BACKEND

        path = _database_path(root, _environment(env_file))
        if not path.is_file() or path.is_symlink():
            return unknown
        before = fetch(BACKEND + "/api/health")
        if (before.get("ok") is not True or before.get("component") != "paper_backend"
                or before.get("mode") != "paper" or before.get("paper_live_safe") is not True
                or before.get("build_sha") != expected_sha
                or not isinstance(before.get("process_instance_id"), str)
                or not before["process_instance_id"]):
            return unknown
        # SQLite mode=ro fails if the DB disappears; never create a database,
        # migrate, acquire a writer lock or import a second runtime owner.
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 2
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
            store = SQLiteStore(connection, path, 1000)
            if before.get("database_identity") != store.database_identity:
                return unknown
            account = TradingAccountId("paper")
            auto_before = store.get_robot_autopilot_state(account)
            result = _paper_activity_snapshot(store, clock() * 1000, expected_sha)
            auto_after = store.get_robot_autopilot_state(account)
        finally:
            connection.close()
        result["native_stages"] = {"state": "UNKNOWN"}
        if (auto_before is not None and auto_before == auto_after
                and auto_before.mode == "PAPER_AUTO"
                and type(auto_before.updated_at_ms) is int
                and 0 <= auto_before.updated_at_ms < result["until_ms"]):
            result["native_stages"] = _read_native_stages(
                max(result["since_ms"], auto_before.updated_at_ms), result["until_ms"])
        after = fetch(BACKEND + "/api/health")
        identity_fields = ("ok", "component", "mode", "paper_live_safe", "build_sha",
                           "process_instance_id", "database_identity")
        if any(after.get(k) != before.get(k) for k in identity_fields):
            return unknown
        return result
    except Exception:
        return unknown


def run_once(*, config_dir=CONFIG_DIR, root=ROOT, manifest_path=MANIFEST,
             state_dir=STATE_DIR, token_file=TOKEN_FILE, clock=lambda: int(time.time()),
             fetch=_get, session_factory=requests.Session, uid=0):
    config, issuer, responder = _config(config_dir, uid=uid)
    if not config["enabled"]:
        return {"enabled": False, "observed": 0, "delivered": 0}
    _pin_release(config["release_sha"], root, manifest_path, uid=uid)
    token = _token(token_file)

    def owner_status(request, action, target):
        # An unknown or mixed release cannot produce an authoritative owner
        # outcome. Check the additional reader sources before importing them.
        unknown = dict(owner_request_id=request, owner_action=action, target_sha=target,
                       state="UNPROVEN", result="UNKNOWN", exit_code=None, postcheck="NOT_RUN")
        try:
            manifest = _manifest(_trusted_file(manifest_path, uid))
            if manifest["build_sha"] != config["release_sha"]:
                return unknown
            sources = OWNER_SOURCES + (START_SOURCES if action in protocol.START_ACTIONS else ())
            for rel in sources:
                if manifest["blobs"].get(rel) != git_blob_hash(_trusted_file(_safe_file(root, rel), uid)):
                    return unknown
            from tools.vps_owner_control import read_diagnostic_outcome
            return read_diagnostic_outcome(request, action, target)
        except Exception:
            return unknown

    with session_factory() as session:
        session.trust_env = False
        transport = GitHubDiagnosticTransport(request=session.request, token=token)

        def native_entry():
            # Same loopback backend as the Windows adapter; identity and
            # release pin stay fail-closed through the existing reader.
            from tools.windows_palantir import read_native
            try:
                identity = fetch(BACKEND + "/api/health").get("database_identity")
                if type(identity) is not str or not protocol._HEX64.fullmatch(identity):
                    return {"state": "UNKNOWN"}
                return read_native(build_sha=config["release_sha"],
                                   database_identity=identity, fetch=fetch,
                                   clock=clock)
            except Exception:
                return {"state": "UNKNOWN"}

        return DiagnosticJournal(state_dir).run_once(
            enabled=True, issuer_public=issuer, responder_key=responder,
            audience=config["audience"], clock=clock, fetch=fetch, transport=transport,
            owner_status=owner_status,
            paper_activity=lambda: _read_paper_activity(
                root=root, manifest_path=manifest_path, expected_sha=config['release_sha'],
                fetch=fetch, clock=clock, uid=uid),
            palantir_pin_status=lambda: {"state": read_pin_status(
                config["release_sha"], root=root, manifest_path=manifest_path,
                config_dir=config_dir, uid=uid)},
            palantir_box_summary=lambda: _read_palantir_box(
                root=root, manifest_path=manifest_path, expected_sha=config["release_sha"],
                fetch=fetch, clock=clock, uid=uid),
            native_entry=native_entry)


def enable_diagnostic(expected_sha: str, *, root=ROOT, unit_dir=Path("/etc/systemd/system"),
                      manifest_path=MANIFEST, config_dir=CONFIG_DIR, state_dir=STATE_DIR,
                      token_file=TOKEN_FILE, uid=0, run=subprocess.run):
    """Explicit owner-only activation through paper_maintenance, not a request."""
    from tools.github_status_reporter import _enable_pinned_timer
    try:
        if os.geteuid() != uid:
            raise ValueError("owner required")
        _token(token_file)
        assert_enable_ready(expected_sha, root=root, manifest_path=manifest_path,
                            config_dir=config_dir, state_dir=state_dir, uid=uid)
    except Exception:
        return "BLOCKED: diagnostic_config_release_or_journal_unproven"
    return _enable_pinned_timer(expected_sha, names=NAMES, source_paths=SOURCES,
                                label="diagnostic", root=root, unit_dir=unit_dir,
                                manifest_path=manifest_path, uid=uid, run=run)


def main():
    parser = argparse.ArgumentParser(description="Isolated owner diagnostics")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--initialize", action="store_true",
                      help="explicit first-time durable journal creation; no polling")
    mode.add_argument("--carry-forward", action="store_true",
                      help="internal owner UPDATE pin continuation; no polling")
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ValueError("root required")
        if args.carry_forward:
            print("DIAGNOSTIC_PIN_CONTINUITY=" + carry_forward_pin())
        elif args.initialize:
            config, _, _ = _config()
            _pin_release(config["release_sha"])
            # Never recreate a missing receipt in an existing installation.
            STATE_DIR.mkdir(mode=0o700, exist_ok=False)
            DiagnosticJournal(STATE_DIR).initialize()
            print("DIAGNOSTIC_JOURNAL_INITIALIZED")
        else:
            report = run_once()
            print("DIAGNOSTIC_RUN=" + json.dumps(report, sort_keys=True))
        return 0
    except Exception:
        print("DIAGNOSTIC_BLOCKED_OR_DEFERRED")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
