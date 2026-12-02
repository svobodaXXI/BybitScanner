"""Offline exact-release owner authorization; no polling, CLI or automatic activation.

A future protected owner-confirmation adapter must provide an independent pinned
approval key (never the diagnostic issuer/responder or Telegram bot credential),
a trusted current-release reader and an explicitly enabled root-owned ledger.
Only the existing owner monolith may perform an explicitly authorized UPDATE
or UPDATE+START (PAPER only). No direct trading or activation authority.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from Crypto.PublicKey.ECC import EccKey
from Crypto.Signature import eddsa

from tools.github_diagnostic_protocol import _canonical, _unique_pairs

MAX_TTL = 300
MAX_WIRE = 4096
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX128 = re.compile(r"[0-9a-f]{128}")
DOMAIN = b"BybitScanner-Owner-Release-Grant-v1\x00"
ACTIONS = frozenset(("update", "update-and-start"))
FIELDS = {"version", "operation", "audience", "owner_request_id",
          "expected_installed_sha", "target_sha", "approved_at", "expires_at"}


def _key(key, private):
    if not isinstance(key, EccKey) or key.curve != "Ed25519" or key.has_private() != private:
        raise ValueError("invalid owner authority key")


def _hex(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _validate(payload, audience, now):
    if (type(payload) is not dict or set(payload) != FIELDS
            or type(payload["version"]) is not int or payload["version"] != 1
            or type(payload["operation"]) is not str
            or payload["operation"] not in ACTIONS
            or not _hex(audience, HEX32) or payload["audience"] != audience
            or not _hex(payload["owner_request_id"], HEX32)
            or not _hex(payload["expected_installed_sha"], HEX40)
            or not _hex(payload["target_sha"], HEX40)
            or payload["expected_installed_sha"] == payload["target_sha"]
            or type(now) is not int or type(payload["approved_at"]) is not int
            or type(payload["expires_at"]) is not int
            or not 0 <= payload["approved_at"] <= now < payload["expires_at"]
            or not 0 < payload["expires_at"] - payload["approved_at"] <= MAX_TTL):
        raise ValueError("invalid or expired owner update grant")


def sign_grant(payload, *, approval_key, audience, now):
    """Called only by an independently authorized owner signer; not a UI proof."""
    _key(approval_key, True)
    _validate(payload, audience, now)
    signature = eddsa.new(approval_key, "rfc8032").sign(DOMAIN + _canonical(payload))
    return _canonical({"payload": payload, "signature": signature.hex()})


def verify_grant(wire, *, approval_public, diagnostic_issuer_public,
                 diagnostic_responder_public, audience, now):
    for key in (approval_public, diagnostic_issuer_public, diagnostic_responder_public):
        _key(key, False)
    if (approval_public == diagnostic_issuer_public
            or approval_public == diagnostic_responder_public
            or diagnostic_issuer_public == diagnostic_responder_public):
        raise ValueError("owner and diagnostic keys must be independent")
    if type(wire) is not bytes or not 0 < len(wire) <= MAX_WIRE:
        raise ValueError("invalid owner grant size")
    try:
        envelope = json.loads(wire.decode("ascii"), object_pairs_hook=_unique_pairs)
        if (type(envelope) is not dict or set(envelope) != {"payload", "signature"}
                or not _hex(envelope["signature"], HEX128) or wire != _canonical(envelope)):
            raise ValueError("invalid grant envelope")
        payload = envelope["payload"]
        eddsa.new(approval_public, "rfc8032").verify(
            DOMAIN + _canonical(payload), bytes.fromhex(envelope["signature"]))
        _validate(payload, audience, now)
        return payload
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("owner update authorization unproven") from None


class GrantLedger:
    """Append-only, private local receipts; never recreates or prunes on dispatch.

    A separately authorized provisioning operation must create the directory
    and marker under a protected parent. An interrupted claim remains consumed.
    The host adapter must keep this dedicated directory across releases/reboots.
    """

    def __init__(self, directory):
        self.directory = Path(directory)

    @contextmanager
    def _open(self):
        parent = self.directory.parent
        parent_info = parent.lstat()
        if (not stat.S_ISDIR(parent_info.st_mode)
                or parent_info.st_uid != os.geteuid()
                or parent_info.st_mode & 0o022):
            raise ValueError("unprotected owner grant ledger parent")
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("unprotected owner grant ledger")
            yield fd
        finally:
            os.close(fd)

    def initialize(self):
        """Explicit provisioning only; never called by dispatch."""
        with self._open() as directory:
            if os.listdir(directory):
                raise ValueError("owner grant ledger not empty")
            self._write_once(directory, "initialized", b"owner-update-v1\n")

    @staticmethod
    def _write_once(directory, name, data):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)

    def reserve(self, request_id, digest):
        if not _hex(request_id, HEX32) or not _hex(digest, re.compile(r"[0-9a-f]{64}")):
            raise ValueError("invalid reservation identity")
        with self._open() as directory:
            fd = os.open("initialized", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or stream.read(64) != b"owner-update-v1\n"):
                    raise ValueError("owner grant ledger not initialized")
            try:
                self._write_once(directory, request_id + ".used", (digest + "\n").encode("ascii"))
            except FileExistsError:
                return False
            return True


def submit_granted_update(wire, *, enabled, approval_public, diagnostic_issuer_public,
                          diagnostic_responder_public, audience, ledger, installed_sha,
                          clock=lambda: int(time.time()), submit=None):
    """Root-host integration boundary, intentionally not wired to any transport.

    Only the trusted host supplies pins, ledger and release reader. The test
    seam substitutes canonical submit; production uses the existing verified
    staged coordinator, never the older installed maintenance implementation.
    A claimed UUID is never submitted again, including after staging failure
    or uncertain submission. Return code is submission evidence only.
    """
    if enabled is not True:
        raise ValueError("owner update transport disabled")
    pins = dict(approval_public=approval_public, diagnostic_issuer_public=diagnostic_issuer_public,
                diagnostic_responder_public=diagnostic_responder_public, audience=audience)
    grant = verify_grant(wire, now=clock(), **pins)
    if installed_sha() != grant["expected_installed_sha"]:
        raise ValueError("installed release changed")
    digest = hashlib.sha256(wire).hexdigest()
    if not ledger.reserve(grant["owner_request_id"], digest):
        raise ValueError("owner grant already consumed")
    # No retry when the release or clock changes after consumption.
    verify_grant(wire, now=clock(), **pins)
    if installed_sha() != grant["expected_installed_sha"]:
        raise ValueError("installed release changed after claim")
    verify_grant(wire, now=clock(), **pins)
    origin = "owner-grant-" + digest[:48]
    if submit is not None:
        return submit(grant["operation"], grant["target_sha"], grant["owner_request_id"],
                      origin, expected_installed_sha=grant["expected_installed_sha"])

    # This is the same protected Gitless preparation and target-module route
    # used by an explicitly authorized owner PowerShell release. It does not
    # STOP or switch the running release. The target module independently
    # checks its exact stage and seals the canonical owner request intent.
    from tools.paper_maintenance import _prepare_approved_editor_stage
    from tools.vps_owner_control import PYTHON

    if os.geteuid() != 0:
        raise ValueError("root required for staged owner grant")
    stage = _prepare_approved_editor_stage(grant["target_sha"])
    expected_stage = Path("/var/lib") / ("bybitscanner-stage-git-" + grant["target_sha"])
    if stage != expected_stage:
        raise ValueError("approved target stage unproven")

    # Staging can take time. Revalidate the original signature/TTL and the
    # predecessor, not a refreshed grant or the moving stable branch tip.
    if installed_sha() != grant["expected_installed_sha"]:
        raise ValueError("installed release changed during staging")
    verify_grant(wire, now=clock(), **pins)
    result = subprocess.run(
        [PYTHON, "-E", "-B", "-m", "tools.vps_owner_control", "submit",
         grant["operation"], grant["target_sha"],
         "--request-id", grant["owner_request_id"], "--origin", origin,
         "--staged-coordinator-from", grant["expected_installed_sha"]],
        cwd=stage, timeout=120, check=False,
    )
    return result.returncode
