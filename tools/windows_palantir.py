"""Owner-started Windows Palantir; no trading/runtime lifecycle commands.

Uses the existing GitHub diagnostic transport and signed receipt state machine.
The dedicated SQLite file is ONLY a durable diagnostic receipt journal, never
the Robot database. No keys are created, printed or published by this module.
"""
from contextlib import contextmanager
import argparse
import ctypes
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import subprocess
import time
import threading
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

from Crypto.Signature import eddsa
import requests

from tools import github_diagnostic_protocol as protocol
from tools import palantir_hpke_envelope as hpke
from tools.palantir_snapshot_readers import (
    read_local_snapshot, _paper_activity_snapshot, _palantir_box_snapshot,
)
from tools.github_diagnostic_journal import DiagnosticJournal, MAX_STATE
from tools.palantir_git_inventory import read_inventory
from tools.palantir_git_prepare import prepare_revision
from tools.palantir_git_apply import apply_revision, owner_context
from tools.palantir_storage_guard import VOLUME_GUID, volume_identity
from tools.windows_paper_owner import local_paper_root
from tools.github_diagnostic_transport import GitHubDiagnosticTransport

OPERATION = "palantir_native_entry"
VPS_AUDIENCE = protocol.VPS_DIAGNOSTIC_AUDIENCE
BASE = "http://127.0.0.1:8765"
HEALTH = BASE + "/api/health"
NATIVE = BASE + "/api/robot/native-entry-agent-snapshot"
MAX_HTTP = 256 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}")

# Invariant: only the current Windows user, SYSTEM, or Administrators may have
# an allow ACE. An explicitly protected directory is required; state files
# may inherit its ACL. SID-based, not localized account names.
_ACL_SCRIPT = """
$ErrorActionPreference = 'Stop'
$p = $env:PALANTIR_ACL_TARGET
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$paths = @($p)
if ($env:PALANTIR_ACL_DIR -eq '1') { $paths += ([System.IO.Path]::GetDirectoryName($p)) }
$allowed = @($sid,'S-1-5-18','S-1-5-32-544')
foreach ($path in $paths) {
    $isDir = [System.IO.Directory]::Exists($path)
    if ($isDir) {
        $a = [System.IO.DirectoryInfo]::new($path).GetAccessControl()
    } else {
        $a = [System.IO.FileInfo]::new($path).GetAccessControl()
    }
    $owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    # Elevated Windows tokens can create files owned by Administrators.
    # This principal is already privileged and allowed by our explicit ACL.
    # Directories remain owned by the exact current user.
    if (($isDir -and $owner -ne $sid) -or (-not $isDir -and $owner -notin $allowed)) { exit 21 }
    if ($isDir -and -not $a.AreAccessRulesProtected) { exit 22 }
    $raw = [System.Security.AccessControl.RawSecurityDescriptor]::new($a.GetSecurityDescriptorBinaryForm(),0)
    if ($null -eq $raw.DiscretionaryAcl -or $raw.DiscretionaryAcl.Count -eq 0) { exit 23 }
    foreach ($ace in $raw.DiscretionaryAcl) {
        if ($ace.AceType.ToString() -notin @('AccessAllowed','AccessDenied')) { exit 24 }
        if ($ace.AceType.ToString() -eq 'AccessAllowed' -and $ace.SecurityIdentifier.Value -notin $allowed) { exit 25 }
    }
}
exit 0
"""


def check_private(path, directory=False):
    """Fail closed on nonlocal drives, reparse points, or unproven Windows ACLs."""
    if os.name != "nt":
        raise ValueError("Windows required")
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise ValueError("local absolute path required")
    kernel = ctypes.windll.kernel32
    if kernel.GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) != 3:
        raise ValueError("fixed local drive required")
    flags = ctypes.c_ulong()
    fs_name = ctypes.create_unicode_buffer(32)
    if (not kernel.GetVolumeInformationW(ctypes.c_wchar_p(path.anchor), None, 0,
                                         None, None, ctypes.byref(flags), fs_name, len(fs_name))
            or not flags.value & 8 or fs_name.value != "NTFS"):
        raise ValueError("local NTFS with persistent ACLs required")
    for item in (path, *path.parents):
        if item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("reparse path forbidden")
    info = path.lstat()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("journal directory required")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("private regular file required")
    root = os.environ.get("SystemRoot", "")
    if not Path(root).is_absolute():
        raise ValueError("system root unavailable")
    powershell = Path(root) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _ACL_SCRIPT],
        env={"SystemRoot": root, "PALANTIR_ACL_TARGET": str(path),
             "PALANTIR_ACL_DIR": "1" if directory else "0"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise ValueError("private ACL unproven (stage %d)" % result.returncode)


class WindowsJournal(DiagnosticJournal):
    """SQLite transaction and EXTRA sync replace only POSIX storage primitives."""

    def __init__(self, directory, *, private=check_private):
        super().__init__(directory)
        self.path = self.directory / "diagnostic-receipts.sqlite3"
        self._private = private
        self._thread = threading.local()

    @property
    def _conn(self):
        return self._thread.conn

    @contextmanager
    def _transaction(self, *, create=False):
        self._private(self.directory, True)
        if not create:
            self._private(self.path, False)
            for suffix in ("-wal", "-shm"):
                if os.path.lexists(str(self.path) + suffix):
                    raise ValueError("unexpected SQLite sidecar")
            rollback = Path(str(self.path) + "-journal")
            if os.path.lexists(rollback):
                self._private(rollback, False)
        # Existing DB only during processing. An absent journal must fail.
        conn = sqlite3.connect(self.path.as_uri() + ("?mode=rwc" if create else "?mode=rw"),
                               uri=True, timeout=3, isolation_level=None)
        try:
            if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ValueError("unexpected journal mode")
            conn.execute("PRAGMA synchronous=EXTRA")
            if conn.execute("PRAGMA synchronous").fetchone() != (3,):
                raise ValueError("durability mode unproven")
            conn.execute("BEGIN IMMEDIATE")
            self._thread.conn = conn
            yield
            conn.execute("COMMIT")
        finally:
            self._thread.conn = None
            conn.close()

    def _lock(self):
        return self._transaction()

    def initialize(self):
        self._private(self.directory, True)
        if any(self.directory.iterdir()):
            raise ValueError("journal directory not empty")
        # No automatic initialization; caller explicitly requests it.
        with self._transaction(create=True):
            self._conn.execute("CREATE TABLE receipt_state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
            self._conn.execute("INSERT INTO receipt_state VALUES (1, ?)",
                               ('{"version":1,"last_now":0,"entries":{}}',))
        self._private(self.path, False)

    def _read_state(self):
        rows = self._conn.execute(
            "SELECT CASE WHEN length(body)<=? THEN body END FROM receipt_state WHERE id=1",
            (MAX_STATE,)).fetchall()
        if len(rows) != 1 or type(rows[0][0]) is not str:
            raise ValueError("diagnostic journal missing or oversized")
        return rows[0][0]

    def _save_state(self, state):
        body = json.dumps(state, separators=(",", ":"), ensure_ascii=True)
        if len(body) > MAX_STATE:
            raise ValueError("oversized diagnostic journal")
        if self._conn.execute("UPDATE receipt_state SET body=? WHERE id=1",
                              (body,)).rowcount != 1:
            raise ValueError("diagnostic journal missing")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("unexpected loopback redirect")


def fetch_local(url):
    if url not in (HEALTH, NATIVE):
        raise ValueError("unapproved local path")
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(Request(url, headers={"Accept": "application/json"}, method="GET"),
                     timeout=3) as reply:
        raw = reply.read(MAX_HTTP + 1)
    if len(raw) > MAX_HTTP:
        raise ValueError("local response exceeds limit")
    data = json.loads(raw, object_pairs_hook=protocol._unique_pairs)
    if type(data) is not dict:
        raise ValueError("invalid local response")
    return data


def _identity(health, build_sha, database_identity):
    if (health.get("ok") is not True or health.get("mode") != "paper"
            or health.get("component") != "paper_backend"
            or health.get("paper_live_safe") is not True
            or health.get("build_sha") != build_sha
            or health.get("database_identity") != database_identity
            or type(health.get("process_instance_id")) is not str
            or not health["process_instance_id"]):
        raise ValueError("local PAPER identity unproven")
    return health["process_instance_id"]


def _counts(rows, allowed):
    if type(rows) is not list or len(rows) > 256:
        raise ValueError("unbounded reason list")
    result, other, seen = {}, 0, set()
    for row in rows:
        if (type(row) is not dict or set(row) != {"reason", "count"}
                or type(row["reason"]) is not str or row["reason"] in seen
                or type(row["count"]) is not int or not 1 <= row["count"] <= 10_000_000):
            raise ValueError("invalid reason observation")
        reason = row["reason"]
        seen.add(reason)
        if reason in allowed:
            result[reason] = row["count"]
        else:
            other += row["count"]
    return result, other


def read_native(*, build_sha, database_identity, fetch=fetch_local, clock=time.time):
    """Aggregate the existing API; never expose raw payload or host identifiers."""
    try:
        before = _identity(fetch(HEALTH), build_sha, database_identity)
        raw = fetch(NATIVE)
        after = _identity(fetch(HEALTH), build_sha, database_identity)
        if (before != after or raw.get("ok") is not True
                or raw.get("schema") != "NATIVE_ENTRY_AGENT_SNAPSHOT_V1"
                or raw.get("status") != "OBSERVED"):
            return {"state": "UNKNOWN"}
        window = raw["window"]
        top, top_other = _counts(raw["top_reasons"], protocol.NATIVE_ENTRY_REASONS)
        boundary, boundary_other = _counts(raw["boundary_refusal_reasons"], protocol.NATIVE_QUOTE_REASONS)
        limitations = raw["evidence_limitations"]
        if type(limitations) is not list:
            raise ValueError("unproven evidence limitations")
        result = dict(state="OBSERVED", build_sha=build_sha,
                      start_ms=window["start_ms"], end_ms=window["end_ms"],
                      completed_intervals=window["completed_intervals"], gaps=window["gaps"],
                      top_counts=top, boundary_counts=boundary, other_top_count=top_other,
                      other_boundary_count=boundary_other, unattributed=raw["boundary_refusal_unattributed"],
                      limited=bool(limitations))
        return protocol._safe_native_entry(result, int(clock()))
    except Exception:
        return {"state": "UNKNOWN"}


def unseal_reply(wire, *, issuer_public, responder_public, recipient_seed,
                 audience, expected_request_wire, now):
    """Owner-side open of a sealed receipt; the seed never leaves this host."""
    return hpke.open_response(
        wire, issuer_public=issuer_public, responder_public=responder_public,
        recipient_key=hpke.recipient_key_from_seed(recipient_seed),
        audience=audience, expected_request_wire=expected_request_wire, now=now)


def read_owner_inventory(settings):
    """Missing or invalid owner binding is an explicit observation failure."""
    try:
        return read_inventory(local_paper_root(settings))
    except (OSError, ValueError, RuntimeError):
        return {"state": "UNPROVEN"}


def validate_prepare_binding(binding):
    """Only explicit, trusted local provisioning can make preparation available."""
    fields = {"version", "enabled", "owner_public", "service_root",
              "backing_image", "volume_guid", "max_bytes"}
    if (type(binding) is not dict or set(binding) != fields
            or type(binding["version"]) is not int or binding["version"] != 1
            or binding["enabled"] is not True
            or type(binding["owner_public"]) is not str
            or not HEX64.fullmatch(binding["owner_public"])
            or type(binding["volume_guid"]) is not str
            or not VOLUME_GUID.fullmatch(binding["volume_guid"])
            or type(binding["max_bytes"]) is not int or binding["max_bytes"] <= 0):
        raise ValueError("invalid preparation binding")
    for field in ("service_root", "backing_image"):
        value = binding[field]
        if (type(value) is not str or any(ord(char) < 32 for char in value)):
            raise ValueError("invalid local preparation path")
        path = PureWindowsPath(value)
        if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
                or ".." in path.parts or path == PureWindowsPath(path.anchor)):
            raise ValueError("invalid local preparation path")
    if PureWindowsPath(binding["backing_image"]).suffix.casefold() != ".vhd":
        raise ValueError("fixed VHD required")
    return dict(binding)


def prepare_owner_revision(target, baseline, *, settings, directory, binding):
    """Called only after independent authorization and durable consumption."""
    try:
        owner = local_paper_root(settings)
        service = Path(binding["service_root"])
        service_volume = volume_identity(service)
        if (service_volume == volume_identity(owner)
                or service_volume == volume_identity(directory)):
            return {"state": "UNPROVEN"}
        observation = read_inventory(owner)
        if (observation.get("state") != "OBSERVED"
                or baseline not in (observation.get("head"), observation.get("stable_cached"))):
            return {"state": "UNPROVEN"}
        return prepare_revision(
            target, baseline, service_root=service,
            expected_guid=binding["volume_guid"], max_bytes=binding["max_bytes"],
            backing_image=binding["backing_image"])
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return {"state": "UNPROVEN"}


def validate_apply_binding(binding):
    fields = {"version", "enabled", "owner_public", "owner_root", "min_free_bytes"}
    if (type(binding) is not dict or set(binding) != fields
            or type(binding["version"]) is not int or binding["version"] != 1
            or binding["enabled"] is not True
            or type(binding["owner_public"]) is not str
            or not HEX64.fullmatch(binding["owner_public"])
            or type(binding["min_free_bytes"]) is not int
            or not 512 * 1024 * 1024 <= binding["min_free_bytes"] <= 2**50):
        raise ValueError("invalid application binding")
    value = binding["owner_root"]
    if type(value) is not str or any(ord(c) < 32 for c in value):
        raise ValueError("invalid application owner")
    path = PureWindowsPath(value)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or ".." in path.parts or path == PureWindowsPath(path.anchor)):
        raise ValueError("invalid application owner")
    return dict(binding)


def preparation_context(settings, directory, binding):
    try:
        owner = local_paper_root(settings)
        service = Path(binding["service_root"])
        if volume_identity(service) == volume_identity(directory):
            return None
        return owner_context(owner, binding)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return None


def apply_owner_revision(request, *, settings, directory, binding, apply_binding, clock):
    """Actual execution remains separately disabled until local opt-in exists."""
    try:
        from tools.runtime_intent import expected_database_identity
        root = local_paper_root(settings)
        # Bind the running source and the pinned runtime DB to this exact
        # primary owner. An old poller/pin cannot perform another release.
        env = dict(os.environ)
        def guard():
            return (request["issued_at"] <= clock() < request["expires_at"]
                    and root == local_paper_root(settings) == Path(apply_binding["owner_root"])
                    and root == Path(__file__).resolve().parents[1]
                    and settings["BYBITSCANNER_PALANTIR_BUILD_SHA"] == request["baseline"]
                    and expected_database_identity(root, env) == settings["BYBITSCANNER_PALANTIR_DATABASE_IDENTITY"]
                    and preparation_context(settings, directory, binding) == request["owner_context"])
        if not guard():
            return {"state": "REFUSED_NO_MUTATION"}
        return apply_revision(request, root=root, binding=binding,
                              min_free_bytes=apply_binding["min_free_bytes"],
                              guard=guard, env=env)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return {"state": "UNPROVEN"}


def run_once(*, directory, settings, clock=lambda: int(time.time()),
             fetch=fetch_local, session_factory=requests.Session, journal_factory=WindowsJournal,
             prepare_binding=None, apply_binding=None):
    if settings.get("BYBITSCANNER_PALANTIR_ENABLED") != "1":
        return {"enabled": False, "observed": 0, "delivered": 0}
    def required(name, regex):
        value = settings.get("BYBITSCANNER_PALANTIR_" + name, "")
        if not regex.fullmatch(value):
            raise ValueError("invalid diagnostic settings")
        return value
    audience = required("AUDIENCE", protocol._HEX32)
    if audience == VPS_AUDIENCE:
        raise ValueError("separate PC audience required")
    issuer = eddsa.import_public_key(bytes.fromhex(required("ISSUER_PUBLIC", HEX64)))
    responder = eddsa.import_private_key(bytes.fromhex(required("RESPONDER_SEED", HEX64)))
    build_sha = required("BUILD_SHA", protocol._OWNER_SHA)
    database_identity = required("DATABASE_IDENTITY", HEX64)
    token = settings.get("BYBITSCANNER_PALANTIR_GITHUB_TOKEN", "")
    db_path = Path(settings.get("BYBITSCANNER_PAPER_DB") or "paper_runtime.sqlite3")
    if not db_path.is_absolute():
        db_path = Path(__file__).resolve().parents[1] / db_path

    def snapshot(reader):
        return read_local_snapshot(
            path=db_path, build_sha=build_sha,
            database_identity=database_identity,
            fetch=fetch, clock=clock, reader=reader)

    # No prepare authority is derived from environment settings or from the
    # diagnostic issuer. The poller may supply a separately private binding.
    operations = {OPERATION, "palantir_bundle", "palantir_sync_inventory"}
    prepare_args = {}
    if prepare_binding is not None:
        try:
            binding = validate_prepare_binding(prepare_binding)
            owner_public = eddsa.import_public_key(bytes.fromhex(binding["owner_public"]))
            protocol._key(owner_public, False)
            if owner_public in (issuer, responder.public_key()):
                raise ValueError("independent prepare key required")
        except (ValueError, TypeError):
            pass  # keep observation available, preparation disabled
        else:
            operations.add(protocol.PREPARE_OPERATION)
            prepare_args = dict(prepare_public=owner_public,
                sync_prepare=lambda target, baseline: prepare_owner_revision(
                    target, baseline, settings=settings, directory=directory, binding=binding),
                prepare_context=lambda: preparation_context(settings, directory, binding))
            if apply_binding is not None:
                try:
                    application = validate_apply_binding(apply_binding)
                    apply_public = eddsa.import_public_key(bytes.fromhex(application["owner_public"]))
                    protocol._key(apply_public, False)
                    if apply_public in (owner_public, issuer, responder.public_key()):
                        raise ValueError("independent apply key required")
                except (ValueError, TypeError):
                    pass
                else:
                    operations.add(protocol.APPLY_OPERATION)
                    prepare_args.update(apply_public=apply_public,
                        sync_apply=lambda request: apply_owner_revision(
                            request, settings=settings, directory=directory, binding=binding,
                            apply_binding=application, clock=clock))

    journal = journal_factory(directory)
    with session_factory() as session:
        session.trust_env = False
        return journal.run_once(
            enabled=True, issuer_public=issuer, responder_key=responder, audience=audience,
            clock=clock, fetch=fetch, transport=GitHubDiagnosticTransport(request=session.request, token=token),
            operations=operations, **prepare_args,
            sync_inventory=lambda: read_owner_inventory(settings),
            paper_activity=lambda: snapshot(
                lambda store, now: _paper_activity_snapshot(store, now, build_sha)),
            palantir_box_summary=lambda: snapshot(
                lambda store, now: _palantir_box_snapshot(
                    store, since_ms=max(0, now - 86400000), until_ms=now)),
            palantir_pin_status=lambda: {"state": "UNPROVEN"},
            native_entry=lambda: read_native(
                build_sha=build_sha, database_identity=database_identity, fetch=fetch, clock=clock))


def main():
    parser = argparse.ArgumentParser(description="Windows Palantir diagnostic (one shot)")
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    try:
        if os.name != "nt":
            raise ValueError("Windows required")
        if args.initialize:
            WindowsJournal(args.state_dir).initialize()
            print("PALANTIR_JOURNAL_INITIALIZED")
        else:
            print(json.dumps(run_once(directory=args.state_dir, settings=os.environ)))
        return 0
    except Exception:
        print("PALANTIR_BLOCKED")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
