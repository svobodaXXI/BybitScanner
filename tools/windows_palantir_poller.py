"""Repeatable Windows Palantir task. No trading/runtime or key changes."""
import argparse
import base64
import ctypes
from ctypes import wintypes
import getpass
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import time
import warnings
import xml.etree.ElementTree as ET

from Crypto.Signature import eddsa
from tools import windows_palantir as agent

TASK_NAME = "BybitScanner-Palantir-PC"
TOKEN_NAME = "github-token.dpapi"
PREPARE_BINDING_NAME = "prepare.json"
APPLY_BINDING_NAME = "apply.json"
MAX_FILE = 8192
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{20,250}")


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data, *, protect=False):
    """Current-user DPAPI; no machine scope, optional entropy or UI."""
    if os.name != "nt" or not data or len(data) > MAX_FILE:
        raise ValueError("DPAPI input unavailable")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = Blob(len(data), buf)
    output = Blob()
    func = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    func.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.POINTER(Blob)]
    func.restype = wintypes.BOOL
    try:
        if not func(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise ValueError("DPAPI failed")
        if not 0 < output.size <= MAX_FILE:
            raise ValueError("invalid DPAPI size")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(buf, 0, len(data))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            free(output.data)


def read_private(path, *, private=agent.check_private):
    private(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE + 1)
    if not raw or len(raw) > MAX_FILE:
        raise ValueError("invalid private file size")
    return raw


def _seed_ciphertext(raw):
    # The original owner provisioning may have used raw ProtectedData,
    # base64 ProtectedData or PowerShell's no-key SecureString hex encoding.
    try:
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = raw.decode(encoding).strip()
    except UnicodeError:
        return raw
    if re.fullmatch(r"[0-9a-fA-F]+", text) and len(text) % 2 == 0:
        return bytes.fromhex(text)
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        return raw


def _seed_hex(raw):
    if len(raw) == 32:
        return raw.hex()
    for encoding in ("ascii", "utf-16-le"):
        try:
            candidate = raw.decode(encoding).strip().lower()
        except UnicodeError:
            continue
        if agent.HEX64.fullmatch(candidate):
            return candidate
    raise ValueError("invalid responder seed")


def _field(obj, name, pattern):
    value = obj.get(name) if isinstance(obj, dict) else None
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("invalid pinned configuration")
    return value


def load_settings(root, *, private=agent.check_private, decrypt=dpapi,
                  require_token=True):
    # check_private(journal, directory=True) also checks its parent ACL.
    private(root / "journal", True)
    private(root / "journal" / "diagnostic-receipts.sqlite3")
    read = lambda name: read_private(root / name, private=private)
    public = json.loads(read("public.json"))
    pin = json.loads(read("runtime-pin.json"))
    audience = _field(public, "audience", r"[0-9a-f]{32}")
    issuer = _field(public, "issuer_public", agent.HEX64)
    expected_pub = _field(public, "responder_public", agent.HEX64)
    if audience == agent.VPS_AUDIENCE or issuer == expected_pub:
        raise ValueError("separate PC identity required")
    seed = _seed_hex(decrypt(_seed_ciphertext(read("responder.dpapi"))))
    key = eddsa.import_private_key(bytes.fromhex(seed))
    if key.public_key().export_key(format="raw").hex() != expected_pub:
        raise ValueError("responder pin mismatch")
    values = {"ENABLED": "1", "AUDIENCE": audience, "ISSUER_PUBLIC": issuer,
              "RESPONDER_SEED": seed,
              "BUILD_SHA": _field(pin, "build_sha", r"[0-9a-f]{40}"),
              "DATABASE_IDENTITY": _field(pin, "database_identity", agent.HEX64)}
    if require_token:
        token = decrypt(read(TOKEN_NAME)).decode("ascii")
        if not TOKEN.fullmatch(token):
            raise ValueError("invalid diagnostic credential")
        values["GITHUB_TOKEN"] = token
    settings = {"BYBITSCANNER_PALANTIR_" + name: value for name, value in values.items()}
    # The canonical PAPER owner binding is a local path, not inherited secrets.
    if os.environ.get("LOCALAPPDATA"):
        settings["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
    return settings


def provision_token(root, token, *, private=agent.check_private, protect=dpapi):
    if not TOKEN.fullmatch(token):
        raise ValueError("fine-grained diagnostic PAT required")
    private(root / "journal", True)
    encrypted = protect(token.encode("ascii"), protect=True)
    # No replacement or silent rotation; the file contains only DPAPI ciphertext.
    path = root / TOKEN_NAME
    with path.open("xb") as stream:
        stream.write(encrypted)
        stream.flush()
        os.fsync(stream.fileno())
    private(path)


def load_prepare_binding(root, *, private=agent.check_private):
    """Absent, malformed or unprotected opt-in leaves the poller read-only."""
    path = root / PREPARE_BINDING_NAME
    if not os.path.lexists(path):
        return None
    try:
        private(root / "journal", True)
        binding = json.loads(read_private(path, private=private),
                             object_pairs_hook=agent.protocol._unique_pairs)
        return agent.validate_prepare_binding(binding)
    except (OSError, ValueError, TypeError, RuntimeError, UnicodeError,
            subprocess.SubprocessError):
        return None


def load_apply_binding(root, *, private=agent.check_private):
    """Separate local opt-in; no automatic creation or enabling."""
    path = root / APPLY_BINDING_NAME
    if not os.path.lexists(path):
        return None
    try:
        private(root / "journal", True)
        binding = json.loads(read_private(path, private=private),
                             object_pairs_hook=agent.protocol._unique_pairs)
        return agent.validate_apply_binding(binding)
    except (OSError, ValueError, TypeError, RuntimeError, UnicodeError,
            subprocess.SubprocessError):
        return None


def poll(root, *, loader=load_settings, runner=agent.run_once,
         prepare_loader=load_prepare_binding, apply_loader=load_apply_binding):
    settings = loader(root)
    binding = prepare_loader(root)
    extra = {} if binding is None else {"prepare_binding": binding}
    if binding is not None:
        application = apply_loader(root)
        if application is not None:
            extra["apply_binding"] = application
    result = runner(directory=root / "journal", settings=settings, **extra)
    if result.get("enabled") is not True:
        raise ValueError("poll not enabled")
    return result


def write_status(root, status, *, clock=time.time, private=agent.check_private):
    """Private, atomic local heartbeat; no keys, raw reply or trading authority."""
    private(root / "journal", True)
    path = root / "poller-status.json"
    if path.exists():
        private(path)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
            name = Path(stream.name)
            stream.write(json.dumps({"state": status, "observed_at": int(clock())}).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        private(name)
        os.replace(name, path)
        private(path)
    finally:
        if name is not None and name.exists():
            name.unlink()


def serve(root, *, runner=poll, heartbeat=write_status, sleep=time.sleep):
    """One foreground worker owned by the task, no additional daemon or retry queue."""
    while True:
        heartbeat(root, "POLLING")
        try:
            runner(root)
        except Exception:
            # Retry a later poll; signed journal remains the only replay authority.
            heartbeat(root, "POLL_FAILED")
        else:
            heartbeat(root, "POLL_OK")
        sleep(30)


def task_xml(pythonw, repo, root, account_sid):
    """Demand-only task under the already signed-in owner, without password."""
    for value in (pythonw, repo, root):
        if not Path(value).is_absolute() or any(c in str(value) for c in '"\r\n\0'):
            raise ValueError("absolute task path required")
    if not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", account_sid):
        raise ValueError("invalid task principal")
    ET.register_namespace("", NS)
    task = ET.Element(f"{{{NS}}}Task", version="1.2")
    def add(parent, name, value=None, **attrs):
        node = ET.SubElement(parent, f"{{{NS}}}{name}", attrs)
        if value is not None:
            node.text = value
        return node
    # Deliberately no BootTrigger, LogonTrigger or TimeTrigger.
    principals = add(task, "Principals")
    principal = add(principals, "Principal", id="Owner")
    add(principal, "UserId", account_sid)
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(task, "Settings")
    for name, value in (("MultipleInstancesPolicy", "IgnoreNew"),
                        ("DisallowStartIfOnBatteries", "false"),
                        ("StopIfGoingOnBatteries", "false"),
                        ("AllowStartOnDemand", "true"),
                        ("ExecutionTimeLimit", "PT0S"),
                        ("Enabled", "true")):
        add(settings, name, value)
    restart = add(settings, "RestartOnFailure")
    add(restart, "Interval", "PT1M")
    add(restart, "Count", "3")
    actions = add(task, "Actions", Context="Owner")
    action = add(actions, "Exec")
    add(action, "Command", str(pythonw))
    add(action, "Arguments", f'-E -s -m tools.windows_palantir_poller --state-root "{root}" --serve')
    add(action, "WorkingDirectory", str(repo))
    return ET.tostring(task, encoding="unicode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--provision-token", action="store_true")
    group.add_argument("--check", action="store_true")
    group.add_argument("--task-xml", action="store_true")
    group.add_argument("--serve", action="store_true")
    parser.add_argument("--account-sid")
    args = parser.parse_args()
    try:
        if os.name != "nt":
            raise ValueError("Windows required")
        root = args.state_root
        if args.provision_token:
            load_settings(root, require_token=False)
            if (root / TOKEN_NAME).exists() or not sys.stdin.isatty():
                raise ValueError("existing token or no secure console")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Fine-grained GitHub diagnostic PAT: ")
            provision_token(root, token)
            print("PALANTIR_TOKEN_PROVISIONED")
        elif args.check or args.task_xml:
            load_settings(root)
            if args.task_xml:
                pythonw = Path(sys.executable).with_name("pythonw.exe")
                if not pythonw.is_file():
                    raise ValueError("windowless interpreter missing")
                # No secret is passed in the task definition.
                print(task_xml(pythonw, Path(__file__).absolute().parents[1], root,
                               args.account_sid or ""))
            else:
                print("PALANTIR_CONFIG_OBSERVED")
        elif args.serve:
            serve(root)
        else:
            poll(root)
        return 0
    except Exception:
        # Even credential/ACL/transport errors must not echo contents or paths.
        if sys.stderr is not None:
            print("PALANTIR_POLLER_BLOCKED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
