"""Protected manual MAIN authorization intent, independent of release files.

Only the host owner may provision this non-secret policy. Missing policy is
read-only; malformed or untrusted policy is never authorization. Loading it
does not submit orders or change the durable command journal.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from decimal import Decimal
from pathlib import Path

POLICY_PATH = Path("/etc/bybitscanner/manual-main-policy.json")
_DISABLED = (False, Decimal("0"))
_CAP = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")


class ManualMainPolicyError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManualMainPolicyError("main_policy_duplicate_key")
        result[key] = value
    return result


def load_manual_main_policy(path: Path | None = None, *, uid: int = 0) -> tuple[bool, Decimal]:
    """Read one bounded, root-owned policy without following symbolic links.

    The canonical path is outside /opt/BybitScanner and the writable MAIN
    state directory. It must be readable by the service user, never writable.
    The release verifier uses the same parser as the worker.
    """
    path = POLICY_PATH if path is None else path
    try:
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return _DISABLED
        try:
            info = os.fstat(directory)
            if info.st_uid != uid or info.st_mode & 0o022:
                raise ManualMainPolicyError("main_policy_directory_untrusted")
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
            except FileNotFoundError:
                return _DISABLED
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                        or info.st_mode & 0o022 or info.st_nlink != 1
                        or not 0 < info.st_size <= 4096):
                    raise ManualMainPolicyError("main_policy_file_untrusted")
                raw = stream.read(4097)
        finally:
            os.close(directory)
    except OSError as exc:
        raise ManualMainPolicyError("main_policy_unreadable") from exc
    return parse_manual_main_policy(raw)


def parse_manual_main_policy(raw: bytes) -> tuple[bool, Decimal]:
    """The same strict schema for the protected writer and runtime loader."""
    if len(raw) > 4096:
        raise ManualMainPolicyError("main_policy_size_invalid")
    try:
        policy = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ManualMainPolicyError("main_policy_unreadable") from exc
    if (not isinstance(policy, dict)
            or set(policy) != {"version", "enabled", "max_order_usdt"}
            or type(policy["version"]) is not int or policy["version"] != 1
            or type(policy["enabled"]) is not bool):
        raise ManualMainPolicyError("main_policy_schema_invalid")
    cap = policy["max_order_usdt"]
    if not isinstance(cap, str) or len(cap) > 32 or _CAP.fullmatch(cap) is None:
        raise ManualMainPolicyError("main_policy_ceiling_invalid")
    ceiling = Decimal(cap)
    if policy["enabled"] and ceiling <= 0:
        raise ManualMainPolicyError("main_policy_ceiling_required")
    return policy["enabled"], ceiling


def manual_main_policy_revision(policy: tuple[bool, Decimal]) -> str:
    """Compare loaded settings without returning raw configuration in health."""
    enabled, ceiling = policy
    value = f"manual-main-policy-v1:{int(enabled)}:{ceiling}"
    return hashlib.sha256(value.encode("ascii")).hexdigest()
