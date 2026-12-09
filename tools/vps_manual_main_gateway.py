"""Fail-closed independent MAIN gateway adoption inside the authorized Gitless monolith.

No PAPER/Robot/Scanner/DB actions. Requires the *already installed*, attested
release, a reviewed loopback systemd unit and the existing owner-authenticated
Nginx site. Never invents an unauthenticated route or overwrites an unknown site.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from terminal.application import manual_main_policy
from terminal.application.manual_main_policy import (
    ManualMainPolicyError, load_manual_main_policy, manual_main_policy_revision,
    parse_manual_main_policy,
)
from tools.vps_gitless_release_activate import _atomic_file
from tools.vps_release_identity import verify_release
from tools.vps_main_store_key import KEY_NAME, KEY_PATH, verify_main_store_key

UNIT = "bybitscanner-manual-main-read.service"
AUTH_UNIT = "bybitscanner-terminal-auth.service"
_LOGIN_QUERY = "/login?mode=AUTOPILOT&symbol=BTCUSDT&timeframe=5m"
UNIT_DIR = Path("/etc/systemd/system")
NGINX_DIR = Path("/etc/nginx")
AUTH_LISTENER = "    listen 127.0.0.1:8081;"
BACKEND_BLOCK = (
    "    location /api/ {\n"
    "        auth_request /_auth;\n"
    "        proxy_pass http://127.0.0.1:8765;\n"
)
AUTH_BLOCK = "    location = /_auth {\n        internal;"
BRIDGE_START = "    # Paired Windows Simulator agent only:"
BRIDGE_FACTS_START = "    # Exact owner-queued PAPER facts for the paired device ONLY."
BRIDGE_FACTS_ROUTE = "location = /api/diary/simulator-bridge/facts {"
BRIDGE_CLAIM_PATH = "/api/diary/simulator-bridge/pair-claim"
BRIDGE_CLAIM_BLOCK = (
    "    location = /api/diary/simulator-bridge/pair-claim {\n"
    "        limit_except POST { deny all; }\n"
    "        client_max_body_size 128;\n"
    "        proxy_pass http://127.0.0.1:8765;\n"
    "        proxy_set_header Host $host;\n"
    "        proxy_set_header X-Forwarded-Proto https;\n"
    "        proxy_set_header Cookie \"\";\n"
    "        proxy_set_header Authorization \"\";\n"
    "        proxy_cache off;\n"
    "        proxy_buffering off;\n"
    "        proxy_hide_header Cache-Control;\n"
    "        add_header Cache-Control \"no-store\" always;\n"
    "    }\n"
    "\n"
)
ROUTE_START = "    # MAIN reads are isolated from the PAPER backend."
ROUTE_END = "    # The backend is never publicly exposed"
MARKER = re.compile(r"(?m)^# configuration file ([^:\n]+):\s*$")


class MainGatewayBlocked(ValueError):
    pass


class _StaleAuthLogin(MainGatewayBlocked):
    def __init__(self, actual: bytes):
        super().__init__("terminal_auth_login_stale_or_mismatched")
        self.actual = actual


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise MainGatewayBlocked(reason)


def _command(argv: list[str], *, run: Callable) -> str:
    try:
        result = run(argv, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MainGatewayBlocked("gateway_command_unreachable") from exc
    _require(result.returncode == 0, "gateway_command_failed")
    return result.stdout


def _route_from_source(root: Path) -> str:
    path = root / "deploy/terminal_ingress/nginx-authenticated.conf"
    try:
        contents = path.read_text(encoding="utf-8")
        start = contents.index(ROUTE_START)
        end = contents.index(ROUTE_END, start)
        block = contents[start:end]
    except (OSError, UnicodeError, ValueError) as exc:
        raise MainGatewayBlocked("reviewed_main_auth_route_unavailable") from exc
    _require(block.count("location ^~ /api/manual-main/ {") == 1
             and "auth_request /_auth;" in block
             and "proxy_pass http://127.0.0.1:8771;" in block
             and "client_max_body_size 1k;" in block,
             "reviewed_main_auth_route_invalid")
    return block


def _simulator_bridge_from_source(root: Path) -> str:
    """An independently reviewed device-token route, outside the MAIN block.

    Keeping it separate retains byte-for-byte compatibility with the older
    installed Monolith preflight during the protected release transition.
    """
    path = root / "deploy/terminal_ingress/nginx-authenticated.conf"
    try:
        contents = path.read_text(encoding="utf-8")
        start = contents.index(BRIDGE_START)
        end = contents.index(ROUTE_START, start)
        block = contents[start:end]
    except (OSError, UnicodeError, ValueError) as exc:
        raise MainGatewayBlocked("reviewed_simulator_bridge_unavailable") from exc
    successor = block.endswith(BRIDGE_CLAIM_BLOCK)
    reviewed = block.removesuffix(BRIDGE_CLAIM_BLOCK)
    _require(not successor or BRIDGE_FACTS_ROUTE in reviewed,
             "reviewed_simulator_bridge_invalid")
    # Two immutable, precisely constrained source shapes are reviewed:
    # migration release poll+ack (accepted by the installed old monolith),
    # and the successor poll+ack+facts. Nothing in between is admissible.
    with_facts = (BRIDGE_FACTS_ROUTE in reviewed or BRIDGE_FACTS_START in reviewed)
    count = 3 if with_facts else 2
    _require(
        reviewed.count("location = /api/diary/simulator-bridge/poll {") == 1
        and reviewed.count("location = /api/diary/simulator-bridge/ack {") == 1
        and reviewed.count(BRIDGE_FACTS_ROUTE) == int(with_facts)
        and reviewed.count(BRIDGE_FACTS_START) == int(with_facts)
        and len(re.findall(
            r"location\s*=\s*/api/diary/simulator-bridge/[a-z-]+\s*\{", reviewed,
        )) == count
        and reviewed.count("limit_except GET { deny all; }") == 1 + int(with_facts)
        and reviewed.count("limit_except POST { deny all; }") == 1
        and reviewed.count("proxy_pass http://127.0.0.1:8765;") == count
        and reviewed.count('proxy_set_header Cookie "";') == count
        and reviewed.count('proxy_set_header Authorization "";') == count
        and reviewed.count("client_max_body_size 1k;") == count
        and reviewed.count("proxy_set_header X-BybitScanner-Simulator-Device-Token"
                        " $http_x_bybitscanner_simulator_device_token;")
            == int(with_facts)
        and "auth_request" not in reviewed,
        "reviewed_simulator_bridge_invalid",
    )
    return block


def _legacy_simulator_bridge_from_reviewed(bridge: str) -> str:
    """Exact previous poll/ack bytes, not a substring chosen from VPS state."""
    _require(bridge.count(BRIDGE_FACTS_START) == 1,
             "reviewed_simulator_bridge_invalid")
    legacy = bridge.split(BRIDGE_FACTS_START, 1)[0]
    _require(legacy.count("location = /api/diary/simulator-bridge/poll {") == 1
             and legacy.count("location = /api/diary/simulator-bridge/ack {") == 1
             and BRIDGE_FACTS_ROUTE not in legacy,
             "reviewed_simulator_bridge_invalid")
    return legacy


def _trusted_site(path: Path, *, nginx_dir: Path, uid: int) -> Path:
    # sites-enabled often contains an owner-controlled link to sites-available.
    # Follow only one root-owned link into the same protected Nginx tree.
    try:
        root = nginx_dir.resolve(strict=True)
        _require(path.is_relative_to(root), "untrusted_auth_site_path")
        for directory in (root, path.parent):
            info = directory.lstat()
            _require(directory.is_dir() and not directory.is_symlink()
                     and info.st_uid == uid and not info.st_mode & 0o022,
                     "untrusted_auth_site_directory")
        link = path.lstat()
        _require(link.st_uid == uid, "untrusted_auth_site_owner")
        resolved = path.resolve(strict=True)
        _require(resolved.is_relative_to(root), "auth_site_escapes_nginx_tree")
        for directory in (resolved.parent,):
            info = directory.lstat()
            _require(directory.is_dir() and not directory.is_symlink()
                     and info.st_uid == uid and not info.st_mode & 0o022,
                     "untrusted_auth_site_target_directory")
        info = resolved.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == uid
                 and not info.st_mode & 0o022,
                 "untrusted_auth_site_file")
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, MainGatewayBlocked):
            raise
        raise MainGatewayBlocked("auth_site_unreadable") from exc
    return resolved


def _main_policy():
    try:
        return load_manual_main_policy()
    except ManualMainPolicyError as exc:
        raise MainGatewayBlocked("main_gateway_policy_untrusted") from exc


def inspect_authenticated_site(
    *, root: Path, run: Callable = subprocess.run,
    nginx_dir: Path = NGINX_DIR, uid: int = 0,
) -> tuple[Path, bytes, bytes]:
    """Read-only attestation. The caller must perform this *before* STOP."""
    _main_policy()
    # Before any canonical STOP, attest the already-prepared sealed key for
    # releases whose MAIN service requires it. Never create/replace keys here.
    unit_source = root / "deploy/systemd" / UNIT
    marker = f"LoadCredentialEncrypted={KEY_NAME}:{KEY_PATH}".encode()
    if unit_source.is_file() and marker in unit_source.read_bytes():
        try:
            verify_main_store_key()
        except (OSError, ValueError) as exc:
            raise MainGatewayBlocked("main_store_key_preflight_unproven") from exc
    route = _route_from_source(root)
    bridge = _simulator_bridge_from_source(root)
    dump = _command(["nginx", "-T"], run=run)
    blocks = MARKER.split(dump)
    candidates = []
    count_route = dump.count("location ^~ /api/manual-main/ {")
    _require(count_route <= 1, "duplicate_main_gateway_routes")
    bridge_poll = "location = /api/diary/simulator-bridge/poll {"
    bridge_ack = "location = /api/diary/simulator-bridge/ack {"
    bridge_facts = BRIDGE_FACTS_ROUTE
    with_claim = bridge.endswith(BRIDGE_CLAIM_BLOCK)
    bridge_routes = re.findall(
        r"location\s*=\s*(/api/diary/simulator-bridge/[a-z-]+)\s*\{", dump,
    )
    _require(
        all(path in {
            "/api/diary/simulator-bridge/poll",
            "/api/diary/simulator-bridge/ack",
            "/api/diary/simulator-bridge/facts",
            BRIDGE_CLAIM_PATH,
        } for path in bridge_routes)
        and len(bridge_routes) == len(set(bridge_routes))
        and (with_claim or BRIDGE_CLAIM_PATH not in bridge_routes),
        "duplicate_simulator_bridge_routes",
    )
    for idx in range(1, len(blocks), 2):
        filename, body = blocks[idx], blocks[idx + 1]
        if AUTH_LISTENER in body and "location = /_auth {" in body:
            candidates.append(Path(filename))
    _require(len(candidates) == 1, "authenticated_terminal_site_not_unique")
    site = _trusted_site(candidates[0], nginx_dir=nginx_dir, uid=uid)
    try:
        original = site.read_bytes()
        contents = original.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise MainGatewayBlocked("auth_site_content_unreadable") from exc
    _require(contents.count(AUTH_LISTENER) == 1
             and contents.count(BACKEND_BLOCK) == 1
             and contents.count(AUTH_BLOCK) == 1,
             "authenticated_terminal_security_boundary_changed")
    if route in contents:
        updated = original
    else:
        _require("location ^~ /api/manual-main/" not in contents
                 and count_route == 0, "unknown_main_gateway_route")
        contents = contents.replace(BACKEND_BLOCK, route + BACKEND_BLOCK, 1)
        updated = contents.encode("utf-8")
    # Phase A must never inherit an unreviewed facts route. Phase B may
    # upgrade only byte-identical legacy poll/ack routes, never arbitrary site
    # contents. Installed site and other Nginx files remain protected.
    with_facts = BRIDGE_FACTS_ROUTE in bridge
    if not with_facts:
        _require(bridge_facts not in contents and dump.count(bridge_facts) == 0,
                 "unknown_simulator_bridge_route")
    if bridge not in contents:
        if with_claim:
            predecessor = bridge.removesuffix(BRIDGE_CLAIM_BLOCK)
            _require(contents.count(predecessor) == 1
                     and BRIDGE_CLAIM_PATH not in bridge_routes,
                     "unknown_simulator_bridge_route")
            contents = contents.replace(predecessor, bridge, 1)
        elif with_facts:
            legacy = _legacy_simulator_bridge_from_reviewed(bridge)
            if legacy in contents:
                _require(bridge_facts not in contents
                         and dump.count(bridge_facts) == 0
                         and contents.count(legacy) == 1,
                         "unknown_simulator_bridge_route")
                contents = contents.replace(legacy, bridge, 1)
            else:
                _require(bridge_poll not in contents and bridge_ack not in contents
                         and bridge_facts not in contents
                         and dump.count(bridge_poll) == 0
                         and dump.count(bridge_ack) == 0
                         and dump.count(bridge_facts) == 0,
                         "unknown_simulator_bridge_route")
                contents = contents.replace(BACKEND_BLOCK, bridge + BACKEND_BLOCK, 1)
        else:
            _require(bridge_poll not in contents and bridge_ack not in contents
                     and dump.count(bridge_poll) == 0
                     and dump.count(bridge_ack) == 0,
                     "unknown_simulator_bridge_route")
            contents = contents.replace(BACKEND_BLOCK, bridge + BACKEND_BLOCK, 1)
        updated = contents.encode("utf-8")
    _require(updated.decode("utf-8").count(f"location = {BRIDGE_CLAIM_PATH} {{") == int(with_claim),
             "simulator_bridge_route_not_unique")
    _require(updated.decode("utf-8").count("location ^~ /api/manual-main/ {") == 1,
             "main_gateway_route_not_unique")
    _require(updated.decode("utf-8").count(bridge_poll) == 1
             and updated.decode("utf-8").count(bridge_ack) == 1
             and updated.decode("utf-8").count(bridge_facts) == int(with_facts),
             "simulator_bridge_route_not_unique")
    return site, original, updated


def _unit_attested(root: Path, *, unit_dir: Path, uid: int) -> Path:
    source = root / "deploy/systemd" / UNIT
    installed = unit_dir / UNIT
    try:
        info = installed.lstat()
        raw = installed.read_bytes()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == uid
                 and not info.st_mode & 0o022
                 and raw == source.read_bytes(), "main_gateway_unit_untrusted")
        lines = raw.splitlines()
        _require(b"Restart=on-failure" in lines and b"RestartSec=5s" in lines
                 and b"StartLimitIntervalSec=60" in lines and b"StartLimitBurst=5" in lines
                 and b"ExecStartPre=/opt/BybitScanner/venv/bin/python -m tools.vps_release_identity verify" in lines
                 and b"StateDirectoryMode=0700" in lines
                 and b"User=bybitscanner" in raw
                 and b"ExecStart=/opt/BybitScanner/venv/bin/python -m terminal.runtime.manual_main_read_server" in raw
                 and lines.count(b"[Install]") == 1
                 and raw.split(b"[Install]\n", 1)[-1].strip() == b"WantedBy=multi-user.target",
                 "main_gateway_unit_contract_changed")
    except OSError as exc:
        raise MainGatewayBlocked("main_gateway_unit_not_installed") from exc
    return installed


def _service_state(*, run: Callable, installed: Path) -> str:
    text = _command([
        "systemctl", "show", UNIT,
        "--property=LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths",
        "--no-pager",
    ], run=run)
    state = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    _require(state.get("LoadState") == "loaded"
             and state.get("FragmentPath") == str(installed)
             and not state.get("DropInPaths"), "main_gateway_unit_origin_unproven")
    if state.get("ActiveState") == "active":
        _require(state.get("MainPID", "0").isdigit()
                 and int(state["MainPID"]) > 0, "main_gateway_process_unproven")
        return "active"
    _require(state.get("MainPID") == "0", "main_gateway_process_unproven")
    if state.get("ActiveState") == "activating":
        _require(state.get("SubState") in ("auto-restart", "start-pre"),
                 "main_gateway_transition_unproven")
        return "starting"
    _require(state.get("ActiveState") in ("inactive", "failed"),
             "main_gateway_not_stopped")
    return state["ActiveState"]


def _read_gateway_health(*, open_url: Callable, expected_enabled: bool,
                         expected_revision: str) -> None:
    try:
        with open_url("http://127.0.0.1:8771/api/manual-main/health", timeout=5) as res:
            status = res.status
            raw = res.read(4097)
    except (OSError, URLError, ValueError) as exc:
        raise MainGatewayBlocked("main_gateway_health_unavailable") from exc
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise MainGatewayBlocked("main_gateway_health_invalid") from exc
    _require(len(raw) <= 4096 and status == 200 and isinstance(data, dict)
             and data.get("ok") is True
             and data.get("component") == "manual_main_read"
             and data.get("trading_enabled") is expected_enabled
             and data.get("policy_revision") == expected_revision,
             "main_gateway_health_invalid")


def _verify_effective_login(*, root: Path, open_url: Callable) -> None:
    """Verify the served bootstrap, not just the installed release marker.

    A long-lived auth sidecar can retain old LOGIN_HTML across Gitless
    updates. Do not execute the source or restart a service from this probe.
    """
    try:
        source = root / "deploy/terminal_ingress/auth_server.py"
        parsed = ast.parse(source.read_text(encoding="utf-8"))
        values = [
            ast.literal_eval(node.value)
            for node in parsed.body
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "LOGIN_HTML"
                for target in node.targets
            )
        ]
        _require(len(values) == 1 and isinstance(values[0], str),
                 "terminal_auth_login_source_unproven")
        expected = values[0].encode("utf-8")
        _require(0 < len(expected) <= 65536, "terminal_auth_login_source_unproven")
    except (OSError, SyntaxError, ValueError, TypeError) as exc:
        if isinstance(exc, MainGatewayBlocked):
            raise
        raise MainGatewayBlocked("terminal_auth_login_source_unproven") from exc
    actual = _read_login(open_url=open_url, port=8081)
    if actual != expected:
        raise _StaleAuthLogin(actual)


def _read_login(*, open_url: Callable, port: int) -> bytes:
    try:
        with open_url(f"http://127.0.0.1:{port}" + _LOGIN_QUERY, timeout=5) as res:
            _require(res.status == 200, "terminal_auth_login_response_unproven")
            actual = res.read(65537)
            _require(isinstance(actual, bytes) and 0 < len(actual) <= 65536,
                     "terminal_auth_login_response_unproven")
            return actual
    except (OSError, URLError, ValueError) as exc:
        if isinstance(exc, MainGatewayBlocked):
            raise
        raise MainGatewayBlocked("terminal_auth_login_probe_unavailable") from exc


# The auth unit is host-owned, not a tracked systemd template. Prove its
# effective identity and isolation instead of assuming every named unit is safe.
_AUTH_HOOK_FIELDS = (
    "ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost",
)
_AUTH_EMPTY_FIELDS = (
    "DropInPaths", "BindsTo", "BoundBy", "PartOf", "ConsistsOf",
    "RequiredBy", "PropagatesStopTo", "StopPropagatedFrom",
    "Requisite", "Upholds", "OnFailure", "OnSuccess", "Triggers",
    *_AUTH_HOOK_FIELDS,
)
_AUTH_FIELDS = (
    "LoadState", "ActiveState", "SubState", "MainPID", "FragmentPath",
    "NeedDaemonReload", "User", "Group", "WorkingDirectory", "ControlGroup",
    "Type", "ExecStart", "Requires", "Wants", "WantedBy", "Conflicts",
    *_AUTH_EMPTY_FIELDS,
)
_AUTH_START_DEPS = frozenset({
    "-.mount", "system.slice", "sysinit.target", "basic.target",
    "network.target", "network-online.target",
})


def _auth_unit_identity(*, root: Path, unit_dir: Path, uid: int,
                        run: Callable) -> tuple[int, bytes]:
    installed = unit_dir / AUTH_UNIT
    try:
        info = installed.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == uid
                 and not info.st_mode & 0o022, "terminal_auth_unit_untrusted")
        raw = installed.read_bytes()
    except OSError as exc:
        raise MainGatewayBlocked("terminal_auth_unit_unproven") from exc
    output = _command(["systemctl", "show", AUTH_UNIT, "--all",
                       "--property=" + ",".join(_AUTH_FIELDS), "--no-pager"], run=run)
    pairs = [line.split("=", 1) for line in output.splitlines() if "=" in line]
    state = dict(pairs)
    _require(len(pairs) == len(state)
             and (set(_AUTH_FIELDS) - set(_AUTH_HOOK_FIELDS)) <= state.keys(),
             "terminal_auth_unit_properties_unproven")
    # systemd 255 omits empty Exec command arrays from systemctl show even
    # with --all. Absence is not evidence of emptiness: prove the exact typed
    # zero-length array from the same unit's Service D-Bus object instead.
    for field in _AUTH_HOOK_FIELDS:
        if field not in state:
            reply = _command([
                "busctl", "--system", "get-property", "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1/unit/bybitscanner_2dterminal_2dauth_2eservice",
                "org.freedesktop.systemd1.Service", field,
            ], run=run)
            _require(reply.strip() == "a(sasbttttuii) 0",
                     "terminal_auth_hook_emptiness_unproven")
            state[field] = ""
    _require(state["LoadState"] == "loaded"
             and state["ActiveState"] == "active" and state["SubState"] == "running"
             and state["FragmentPath"] == str(installed)
             and state["NeedDaemonReload"] == "no"
             and state["User"] == state["Group"] == "bybitscanner"
             and state["WorkingDirectory"] == str(root)
             and state["ControlGroup"] == "/system.slice/" + AUTH_UNIT
             and state["Type"] in ("simple", "exec")
             and state["MainPID"].isdigit() and int(state["MainPID"]) > 0
             and all(state[key] == "" for key in _AUTH_EMPTY_FIELDS)
             and set(state["Requires"].split()) <= _AUTH_START_DEPS
             # The observed Ubuntu unit also weakly wants the standard /tmp
             # mount. This permits neither a service nor a new Requires edge.
             and set(state["Wants"].split()) <= (_AUTH_START_DEPS | {"tmp.mount"})
             and set(state["WantedBy"].split()) <= {"multi-user.target"}
             and set(state["Conflicts"].split()) <= {"shutdown.target"},
             "terminal_auth_unit_identity_or_isolation_unproven")
    command = re.fullmatch(
        r"\{ path=([^ ;]+) ; argv\[\]=([^;]+) ; ignore_errors=no ; [^{}]*\}",
        state["ExecStart"],
    )
    _require(command is not None, "terminal_auth_exec_start_unproven")
    executable, argv = command.groups()
    args = argv.split()
    scripts = {str(root / "deploy/terminal_ingress/auth_server.py"),
               "deploy/terminal_ingress/auth_server.py"}
    _require(executable in {"/usr/bin/python3", "/usr/bin/python",
                            str(root / "venv/bin/python"),
                            str(root / "venv/bin/python3")}
             and len(args) >= 2 and args[0] == executable and args[-1] in scripts
             and all(arg in ("-B", "-u", "-Bu", "-uB") for arg in args[1:-1]),
             "terminal_auth_exec_start_unproven")
    return int(state["MainPID"]), raw


def _verify_or_refresh_login(*, root: Path, unit_dir: Path, uid: int,
                             run: Callable, open_url: Callable,
                             recover_stale_login: bool) -> None:
    try:
        _verify_effective_login(root=root, open_url=open_url)
        return
    except _StaleAuthLogin as exc:
        if not recover_stale_login:
            raise
        # A proxy-only mismatch, unavailable source or anonymous bypass cannot
        # authorize a restart. Confirm the stale bytes at the sidecar itself.
        _require(_read_login(open_url=open_url, port=8091) == exc.actual,
                 "terminal_auth_stale_sidecar_unproven")
    old_pid, unit_bytes = _auth_unit_identity(root=root, unit_dir=unit_dir, uid=uid, run=run)
    # This is the single additional mutation within an already authorized
    # monolith. Never retry a failed or unknown restart.
    _command(["systemctl", "restart", AUTH_UNIT], run=run)
    new_pid, after_bytes = _auth_unit_identity(root=root, unit_dir=unit_dir, uid=uid, run=run)
    _require(new_pid != old_pid and after_bytes == unit_bytes,
             "terminal_auth_restart_identity_unproven")
    # Only bounded read-only warm-up probes, not repeated service actions.
    deadline = time.monotonic() + 10.0
    while True:
        try:
            _verify_effective_login(root=root, open_url=open_url)
            break
        except MainGatewayBlocked as exc:
            if str(exc) != "terminal_auth_login_probe_unavailable" or time.monotonic() >= deadline:
                raise
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    _verify_anonymous_denial(open_url=open_url)


def _verify_anonymous_denial(*, open_url: Callable) -> None:
    try:
        with open_url("http://127.0.0.1:8081/api/manual-main/health", timeout=5):
            raise MainGatewayBlocked("main_gateway_auth_bypassed")
    except HTTPError as exc:
        _require(exc.code in (401, 403), "main_gateway_auth_denial_unknown")
    except (OSError, URLError, ValueError) as exc:
        if isinstance(exc, MainGatewayBlocked):
            raise
        raise MainGatewayBlocked("main_gateway_auth_probe_unavailable") from exc



def _main_port_listening(port: int = 8771) -> bool:
    """Read-only socket snapshot; unknown state is a blocker, never 'empty'."""
    try:
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            for record in Path(table).read_text().splitlines()[1:]:
                fields = record.split()
                if len(fields) < 4:
                    raise MainGatewayBlocked("main_gateway_socket_snapshot_malformed")
                if fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port:
                    return True
    except (OSError, IndexError, ValueError) as exc:
        if isinstance(exc, MainGatewayBlocked):
            raise
        raise MainGatewayBlocked("main_gateway_socket_snapshot_unavailable") from exc
    return False


def quiesce_gateway_after_paper_stop(
    *, root: Path, run: Callable = subprocess.run,
    unit_dir: Path = UNIT_DIR, uid: int = 0,
    port_listening: Callable = _main_port_listening,
) -> str:
    """Only after the caller proved canonical PAPER shutdown success.

    Stop just the independent read-only MAIN worker once. Never stop PAPER,
    write SQL, signal an unknown PID or guess service shutdown on failure.
    """
    installed = unit_dir / UNIT
    if not installed.exists():
        _require(not installed.is_symlink() and not port_listening(),
                 "unowned_main_gateway_port_or_unit")
        return "READY: MAIN gateway not previously installed"
    _unit_attested(root, unit_dir=unit_dir, uid=uid)
    state = _service_state(run=run, installed=installed)
    if state in ("active", "starting"):
        _command(["systemctl", "stop", UNIT], run=run)
        state = _service_state(run=run, installed=installed)
    _require(state in ("inactive", "failed") and not port_listening(),
             "main_gateway_shutdown_not_proven")
    return "READY: MAIN read-only gateway quiescent; PAPER stop was independently confirmed"


def prepare_gateway(
    target: str, *, root: Path, run: Callable = subprocess.run,
    open_url: Callable = urlopen, nginx_dir: Path = NGINX_DIR,
    unit_dir: Path = UNIT_DIR, uid: int = 0,
    verify: Callable = verify_release, recover_stale_login: bool = False,
) -> str:
    """Idempotently adopt existing gateway after EDITOR_ONLY proof.

    Only the explicitly authorized release path may refresh an attested stale
    auth sidecar once. No PAPER or Robot API or credential touches.
    Nginx patch is limited to one confirmed owner-authenticated site and can
    be rolled back to *exact* prior bytes if reload fails.
    """
    _require(len(target) == 40 and all(c in "0123456789abcdef" for c in target),
             "main_gateway_target_invalid")
    _require(verify(root) == target, "main_gateway_release_not_installed")
    installed = _unit_attested(root, unit_dir=unit_dir, uid=uid)
    site, before, updated = inspect_authenticated_site(
        root=root, run=run, nginx_dir=nginx_dir, uid=uid,
    )
    expected_policy = _main_policy()
    state = _service_state(run=run, installed=installed)
    if state == "failed":
        _command(["systemctl", "reset-failed", UNIT], run=run)
        state = _service_state(run=run, installed=installed)
        _require(state == "inactive", "main_gateway_reset_unproven")
    if state == "inactive":
        _command(["systemctl", "start", UNIT], run=run)
        _require(_service_state(run=run, installed=installed) == "active",
                 "main_gateway_start_unproven")
    # A newly started read-only worker can take a moment to bind port 8771.
    # Reobserve health only; never repeat systemctl start or relax the proof.
    deadline = time.monotonic() + 20.0
    while True:
        try:
            _read_gateway_health(open_url=open_url, expected_enabled=expected_policy,
                                 expected_revision=manual_main_policy_revision(expected_policy))
            break
        except MainGatewayBlocked as exc:
            if str(exc) != "main_gateway_health_unavailable" or time.monotonic() >= deadline:
                raise
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    _require(_service_state(run=run, installed=installed) == "active",
             "main_gateway_start_unproven")
    _require(site.read_bytes() == before, "auth_site_changed_after_preflight")
    if before != updated:
        info = site.stat()
        _atomic_file(site, updated, stat.S_IMODE(info.st_mode), group_gid=info.st_gid)
        phase = "nginx_validation"
        try:
            _command(["nginx", "-t"], run=run)
            phase = "nginx_reload"
            _command(["systemctl", "reload", "nginx"], run=run)
        except MainGatewayBlocked as exc:
            # Restore only our own narrowly proven previous site bytes.
            if site.read_bytes() == updated:
                _atomic_file(site, before, stat.S_IMODE(info.st_mode), group_gid=info.st_gid)
                try:
                    _command(["nginx", "-t"], run=run)
                    _command(["systemctl", "reload", "nginx"], run=run)
                except MainGatewayBlocked:
                    raise MainGatewayBlocked("main_gateway_nginx_rollback_unknown")
            raise MainGatewayBlocked("main_gateway_" + phase + "_unproven") from exc
    _verify_anonymous_denial(open_url=open_url)
    _verify_or_refresh_login(root=root, unit_dir=unit_dir, uid=uid, run=run,
                             open_url=open_url, recover_stale_login=recover_stale_login)
    _require(manual_main_policy_revision(_main_policy()) == manual_main_policy_revision(expected_policy),
             "main_gateway_policy_changed")
    return "READY: MAIN service healthy, configured authority and authenticated ingress proven; PAPER unchanged"


def _boot_registration(*, run: Callable, installed: Path, uid: int) -> str:
    """Prove persistent systemd registration, not a transient start."""
    state = _command(["systemctl", "show", UNIT, "--property=UnitFileState",
                      "--value", "--no-pager"], run=run).strip()
    link = installed.parent / "multi-user.target.wants" / UNIT
    if os.path.lexists(link.parent):
        parent = link.parent.lstat()
        _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid
                 and not parent.st_mode & 0o022, "main_gateway_boot_link_untrusted")
    if state == "disabled":
        _require(not os.path.lexists(link), "main_gateway_boot_link_conflict")
        return state
    _require(state == "enabled", "main_gateway_boot_state_unproven")
    try:
        info = link.lstat()
        parent = link.parent.lstat()
        _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid
                 and not parent.st_mode & 0o022
                 and stat.S_ISLNK(info.st_mode) and info.st_uid == uid
                 and link.resolve(strict=True) == installed.resolve(strict=True),
                 "main_gateway_boot_link_untrusted")
    except (OSError, RuntimeError) as exc:
        raise MainGatewayBlocked("main_gateway_boot_link_unproven") from exc
    return state


def enable_gateway_boot(
    target: str, *, root: Path, run: Callable = subprocess.run,
    open_url: Callable = urlopen, nginx_dir: Path = NGINX_DIR,
    unit_dir: Path = UNIT_DIR, uid: int = 0,
    verify: Callable = verify_release,
) -> str:
    """Separate owner-authorized operation; never called by ordinary release.

    Only register the already healthy independent MAIN service for boot.
    Do not start/restart a worker, edit policy, or enable any PAPER unit.
    """
    _require(os.geteuid() == uid, "main_gateway_boot_root_required")
    _require(len(target) == 40 and all(c in "0123456789abcdef" for c in target),
             "main_gateway_target_invalid")
    _require(verify(root) == target, "main_gateway_release_not_installed")
    installed = _unit_attested(root, unit_dir=unit_dir, uid=uid)
    site, before, updated = inspect_authenticated_site(
        root=root, run=run, nginx_dir=nginx_dir, uid=uid,
    )
    _require(before == updated, "main_gateway_boot_ingress_not_installed")
    _require(_service_state(run=run, installed=installed) == "active",
             "main_gateway_boot_requires_active_service")
    policy = _main_policy()
    revision = manual_main_policy_revision(policy)
    _read_gateway_health(open_url=open_url, expected_enabled=policy,
                         expected_revision=revision)
    _verify_anonymous_denial(open_url=open_url)
    _verify_effective_login(root=root, open_url=open_url)
    _require(site.read_bytes() == before and verify(root) == target
             and manual_main_policy_revision(_main_policy()) == revision,
             "main_gateway_boot_precondition_changed")
    if _boot_registration(run=run, installed=installed, uid=uid) == "disabled":
        _command(["systemctl", "enable", UNIT], run=run)
    _require(_boot_registration(run=run, installed=installed, uid=uid) == "enabled",
             "main_gateway_boot_enable_unproven")
    return "READY: MAIN persistent boot registration proven; no service start or order"


def set_gateway_policy(
    target: str, *, root: Path, enabled: bool,
    expected_revision: str, run: Callable = subprocess.run,
    open_url: Callable = urlopen, nginx_dir: Path = NGINX_DIR,
    unit_dir: Path = UNIT_DIR, uid: int = 0, verify: Callable = verify_release,
    port_listening: Callable = _main_port_listening,
) -> str:
    """Explicit owner policy transition. Caller holds the owner lifecycle lock.

    No exchange mutations, PAPER operations, implicit boot enablement or
    journal resets. Stop the attested MAIN process before publishing a new
    policy; an interrupted submission remains fenced by its existing ledger.
    """
    _require(os.geteuid() == uid, "main_gateway_policy_root_required")
    _require(re.fullmatch(r"[0-9a-f]{40}", target) is not None
             and verify(root) == target, "main_gateway_release_not_installed")
    installed = _unit_attested(root, unit_dir=unit_dir, uid=uid)
    previous = _main_policy()
    _require(manual_main_policy_revision(previous) == expected_revision,
             "main_gateway_policy_revision_conflict")
    _require(type(enabled) is bool, "main_gateway_policy_explicit_intent_required")
    payload = (json.dumps({"version": 2, "enabled": enabled}, separators=(",", ":")) + "\n").encode()
    desired = parse_manual_main_policy(payload)
    revision = manual_main_policy_revision(desired)
    path = manual_main_policy.POLICY_PATH
    parent = path.parent.lstat()
    _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == uid
             and not parent.st_mode & 0o022, "main_gateway_policy_directory_untrusted")
    site = before = None
    try:
        candidate, original, updated = inspect_authenticated_site(
            root=root, run=run, nginx_dir=nginx_dir, uid=uid,
        )
        _require(original == updated, "main_gateway_policy_ingress_not_installed")
        _verify_anonymous_denial(open_url=open_url)
        _verify_effective_login(root=root, open_url=open_url)
        site, before = candidate, original
    except (MainGatewayBlocked, OSError, ValueError):
        if enabled:
            raise
        # Revocation must not depend on a working mobile login. If ingress
        # cannot be attested, persist disabled intent and leave MAIN stopped.

    def unchanged() -> bool:
        return (verify(root) == target
                and (site is None or site.read_bytes() == before)
                and manual_main_policy_revision(_main_policy()) == expected_revision)

    state = _service_state(run=run, installed=installed)
    if state == "active":
        try:
            _read_gateway_health(open_url=open_url, expected_enabled=previous,
                                 expected_revision=expected_revision)
        except MainGatewayBlocked:
            if enabled:
                raise
            # Explicit disabling may stop an attested worker even if its old
            # policy health is unavailable. Never use that exception to enable.
        else:
            if revision == expected_revision and site is not None:
                _require(unchanged(), "main_gateway_policy_precondition_changed")
                return "READY: MAIN policy already effective; no restart or order"
    _require(state in ("active", "inactive", "failed") or
             (state == "starting" and not enabled), "main_gateway_policy_transition_unproven")
    _require(unchanged(), "main_gateway_policy_precondition_changed")
    if state in ("active", "starting"):
        _command(["systemctl", "stop", UNIT], run=run)
        state = _service_state(run=run, installed=installed)
    _require(state in ("inactive", "failed") and not port_listening(),
             "main_gateway_policy_stop_unproven")
    _require(unchanged(), "main_gateway_policy_precondition_changed")
    if revision != expected_revision:
        _atomic_file(path, payload, 0o644)
    _require(manual_main_policy_revision(_main_policy()) == revision,
             "main_gateway_policy_write_unproven")
    if site is None:
        return "BLOCKED: MAIN policy disabled and worker stopped; ingress recovery required"
    # No automatic replay of STOP or of a trading request if recovery fails.
    return prepare_gateway(target, root=root, run=run, open_url=open_url,
                           nginx_dir=nginx_dir, unit_dir=unit_dir, uid=uid,
                           verify=verify)


def main() -> int:
    import argparse
    from tools.vps_release_identity import ROOT

    from tools.paper_maintenance import _owner_action_lifecycle_guard

    parser = argparse.ArgumentParser(description="Explicit owner-authorized independent MAIN lifecycle")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--enable-boot", action="store_true")
    actions.add_argument("--set-policy", choices=("enabled", "disabled"))
    actions.add_argument("--recover-legacy-limit", action="store_true",
                         help="one incident only; read-only unless an exact proof is approved")
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--expected-policy-revision")
    parser.add_argument("--apply-recovery-proof")
    args = parser.parse_args()
    if args.enable_boot and args.expected_policy_revision is not None:
        parser.error("boot registration cannot change policy")
    if (args.set_policy or args.recover_legacy_limit) and args.expected_policy_revision is None:
        parser.error("operation requires exact previous revision")
    if args.apply_recovery_proof is not None and not args.recover_legacy_limit:
        parser.error("recovery proof requires the incident-specific operation")
    try:
        with _owner_action_lifecycle_guard():
            if args.enable_boot:
                result = enable_gateway_boot(args.expected_sha, root=ROOT)
            elif args.recover_legacy_limit:
                from tools.vps_manual_main_legacy_recovery import recover
                result = recover(
                    args.expected_sha, root=ROOT, expected_revision=args.expected_policy_revision,
                    apply_proof=args.apply_recovery_proof, run=subprocess.run,
                    open_url=urlopen, verify=verify_release,
                )
            else:
                result = set_gateway_policy(
                    args.expected_sha, root=ROOT, enabled=args.set_policy == "enabled",
                    expected_revision=args.expected_policy_revision,
                )
        print(result)
        return 0 if result.startswith("READY:") else 2
    except (MainGatewayBlocked, OSError, ValueError) as exc:
        print("BLOCKED: MAIN lifecycle: " + type(exc).__name__ + ":" + str(exc)[:120]
              + "; inspect persisted policy and worker state before retry")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
