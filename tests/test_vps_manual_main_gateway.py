"""Gateway deployment preflight and failure-safety tests (no VPS actions)."""
from pathlib import Path
import json
from types import SimpleNamespace
from urllib.error import HTTPError
import os

import pytest

from tools import vps_manual_main_gateway as gateway

@pytest.fixture(autouse=True)
def _prepared_sealed_key(monkeypatch):
    # Host key attestation is covered independently; fake Nginx fixtures
    # cannot access a real root-owned encrypted systemd credential.
    monkeypatch.setattr(gateway, "verify_main_store_key", lambda: "VERIFIED")
    monkeypatch.setattr(gateway, "load_manual_main_policy", lambda: False)


def test_preflight_refuses_unproven_main_store_key_before_nginx(tmp_path, monkeypatch):
    root, ng, site, _ = _site(tmp_path)
    calls = []
    def missing():
        raise ValueError("not prepared")
    monkeypatch.setattr(gateway, "verify_main_store_key", missing)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_store_key_preflight_unproven"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, calls), nginx_dir=ng, uid=os.geteuid(),
        )
    assert calls == []



def _site(tmp_path: Path, *, content: str | None = None, claim_source: bool = False):
    ng = tmp_path / "nginx"
    ng.mkdir(mode=0o700)
    site = ng / "terminal-auth"
    baseline = (
        "server {\n"
        "    listen 127.0.0.1:8081;\n"
        "    location = /_auth {\n        internal;\n"
        "        proxy_pass http://127.0.0.1:8091;\n    }\n"
        "    location /api/ {\n"
        "        auth_request /_auth;\n"
        "        proxy_pass http://127.0.0.1:8765;\n"
        "    }\n"
        "}\n"
    )
    site.write_text(content if content is not None else baseline)
    root = tmp_path / "release"
    source = root / "deploy/terminal_ingress/nginx-authenticated.conf"
    source.parent.mkdir(parents=True)
    authoritative = Path("deploy/terminal_ingress/nginx-authenticated.conf").read_text()
    # Existing gateway tests exercise the exact previous installed release;
    # only the successor-specific test opts in to the new claim-route source.
    assert authoritative.count(gateway.BRIDGE_CLAIM_BLOCK) == 1
    source.write_text(
        authoritative if claim_source else authoritative.replace(
            gateway.BRIDGE_CLAIM_BLOCK, "", 1,
        )
    )
    (source.parent / "auth_server.py").write_bytes(Path("deploy/terminal_ingress/auth_server.py").read_bytes())
    unit_source = root / "deploy/systemd" / gateway.UNIT
    unit_source.parent.mkdir(parents=True)
    unit_source.write_text(Path("deploy/systemd", gateway.UNIT).read_text())
    return root, ng, site, baseline


def _runner(site: Path, calls: list, *, fail=()):
    def run(args, **kwargs):
        calls.append(tuple(args))
        if tuple(args) in fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="denied")
        if args == ["nginx", "-T"]:
            return SimpleNamespace(returncode=0, stdout=(
                f"# configuration file {site}:\n" + site.read_text() +
                "\n# configuration file /unrelated/nginx.conf:\nserver { listen 443 ssl; }\n"
            ))
        if args[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\nActiveState=inactive\nMainPID=0\n"
                f"FragmentPath={site.parent / 'units' / gateway.UNIT}\nDropInPaths=\n"
            ))
        return SimpleNamespace(returncode=0, stdout="")
    return run


def test_preflight_patches_only_protected_site_without_mutation(tmp_path):
    root, ng, site, before = _site(tmp_path)
    calls = []
    found, old, new = gateway.inspect_authenticated_site(
        root=root, run=_runner(site, calls), nginx_dir=ng, uid=os.geteuid(),
    )
    assert found == site
    assert old.decode() == before
    assert b"auth_request /_auth;" in new
    assert b"proxy_pass http://127.0.0.1:8771;" in new
    assert new.count(b"location ^~ /api/manual-main/ {") == 1
    assert site.read_text() == before
    assert calls == [("nginx", "-T")]


def test_preflight_rejects_missing_owner_auth_and_preserves_site(tmp_path):
    root, ng, site, before = _site(tmp_path)
    site.write_text(before.replace("auth_request /_auth;", ""))
    with pytest.raises(gateway.MainGatewayBlocked, match="security_boundary_changed"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )
    assert "auth_request /_auth;" not in site.read_text()


def test_preflight_rejects_unknown_existing_manual_route(tmp_path):
    root, ng, site, before = _site(tmp_path)
    malicious = before.replace("    location /api/ {",
        "    location ^~ /api/manual-main/ { proxy_pass http://127.0.0.1:8771; }\n"
        "    location /api/ {")
    site.write_text(malicious)
    with pytest.raises(gateway.MainGatewayBlocked, match="unknown_main_gateway_route"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )
    assert site.read_text() == malicious


def test_installed_exact_main_route_adopts_bridge_without_replacing_main(tmp_path):
    """Regression: the already-installed MAIN route is not an unknown route.

    Earlier Monolith code extracts all source text between MAIN and BACKEND
    markers. The new bridge must remain outside that exact legacy block.
    """
    root, ng, site, baseline = _site(tmp_path)
    main_route = gateway._route_from_source(root)
    bridge = gateway._simulator_bridge_from_source(root)
    assert "simulator-bridge" not in main_route
    assert "simulator-bridge" in bridge
    existing_main = baseline.replace(
        gateway.BACKEND_BLOCK, main_route + gateway.BACKEND_BLOCK, 1,
    )
    site.write_text(existing_main)
    _path, old, updated = gateway.inspect_authenticated_site(
        root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
    )
    assert old.decode() == existing_main
    assert updated.decode().count(main_route) == 1
    assert updated.decode().count(bridge) == 1
    assert updated.decode().count("location = /api/diary/simulator-bridge/poll {") == 1
    assert updated.decode().count("location = /api/diary/simulator-bridge/ack {") == 1
    assert "auth_request /_auth;" in updated.decode()
    assert site.read_text() == existing_main
    site.write_bytes(updated)
    _, same, next_bytes = gateway.inspect_authenticated_site(
        root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
    )
    assert same == next_bytes


def test_preflight_upgrades_only_exact_previous_bridge_to_scoped_facts(tmp_path):
    root, ng, site, baseline = _site(tmp_path)
    reviewed = gateway._simulator_bridge_from_source(root)
    legacy = gateway._legacy_simulator_bridge_from_reviewed(reviewed)
    self_installed = baseline.replace(
        gateway.BACKEND_BLOCK, legacy + gateway.BACKEND_BLOCK, 1,
    )
    site.write_text(self_installed)
    _, original, updated = gateway.inspect_authenticated_site(
        root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
    )
    assert original.decode() == self_installed
    assert updated.decode().count("location = /api/diary/simulator-bridge/facts {") == 1
    assert updated.decode().count(reviewed) == 1
    assert site.read_text() == self_installed  # preflight cannot mutate
    site.write_bytes(updated)
    _, same, idempotent = gateway.inspect_authenticated_site(
        root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
    )
    assert same == idempotent

    # The manager must not "repair" even a single changed proxy destination.
    tampered = self_installed.replace(
        "proxy_pass http://127.0.0.1:8765;",
        "proxy_pass http://127.0.0.1:8777;", 1,
    )
    site.write_text(tampered)
    with pytest.raises(gateway.MainGatewayBlocked, match="unknown_simulator_bridge_route"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )
    assert site.read_text() == tampered


def test_pair_claim_requires_exact_installed_predecessor(tmp_path):
    root, ng, site, _ = _site(tmp_path, claim_source=True)

    def inspect():
        return gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )

    source = root / "deploy/terminal_ingress/nginx-authenticated.conf"
    successor = source.read_text()
    assert successor.count(gateway.BRIDGE_CLAIM_BLOCK) == 1
    source.write_text(successor.replace(gateway.BRIDGE_CLAIM_BLOCK, "", 1))
    _, _, predecessor = inspect()
    source.write_text(successor)
    with pytest.raises(gateway.MainGatewayBlocked, match="unknown_simulator_bridge_route"):
        inspect()
    site.write_bytes(predecessor)
    _, before, after = inspect()
    assert before == site.read_bytes() == predecessor
    claim = gateway.BRIDGE_CLAIM_BLOCK.encode()
    assert after.replace(claim, b"", 1) == predecessor
    assert after.count(b"location = /api/diary/simulator-bridge/pair-claim {") == 1
    assert b"limit_except POST { deny all; }\n        client_max_body_size 128;" in after
    assert b'proxy_set_header Cookie "";' in after
    assert b'proxy_set_header Authorization "";' in after
    assert b"auth_request /_auth;" in after  # Existing owner API remains protected.

    site.write_bytes(after)
    _, before, after = inspect()
    assert before == after
    site.write_bytes(after.replace(claim, claim * 2, 1))
    with pytest.raises(gateway.MainGatewayBlocked, match="duplicate_simulator_bridge_routes"):
        inspect()
    site.write_bytes(predecessor)
    source.write_text(successor.replace("client_max_body_size 128;", "client_max_body_size 1k;"))
    with pytest.raises(gateway.MainGatewayBlocked, match="reviewed_simulator_bridge_invalid"):
        inspect()


def test_successor_rejects_foreign_facts_route(tmp_path):
    root, ng, site, baseline = _site(tmp_path)
    site.write_text(baseline.replace(
        gateway.BACKEND_BLOCK,
        "    location = /api/diary/simulator-bridge/facts {\n"
        "        proxy_pass http://127.0.0.1:8777;\n"
        "    }\n" + gateway.BACKEND_BLOCK, 1,
    ))
    with pytest.raises(gateway.MainGatewayBlocked,
                       match="unknown_simulator_bridge_route"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )


def test_successor_rejects_malformed_facts_source(tmp_path):
    root, ng, site, _ = _site(tmp_path)
    source = root / "deploy/terminal_ingress/nginx-authenticated.conf"
    source.write_text(source.read_text().replace(
        "limit_except GET { deny all; }",
        "limit_except POST { deny all; }", 1,
    ))
    with pytest.raises(gateway.MainGatewayBlocked,
                       match="reviewed_simulator_bridge_invalid"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )


def test_preflight_rejects_unknown_simulator_bridge_route(tmp_path):
    root, ng, site, baseline = _site(tmp_path)
    unknown = baseline.replace(
        gateway.BACKEND_BLOCK,
        "    location = /api/diary/simulator-bridge/poll {\n"
        "        proxy_pass http://127.0.0.1:8777;\n"
        "    }\n" + gateway.BACKEND_BLOCK,
        1,
    )
    site.write_text(unknown)
    with pytest.raises(gateway.MainGatewayBlocked, match="unknown_simulator_bridge_route"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )
    assert site.read_text() == unknown


def test_preflight_refuses_site_escaping_trusted_nginx_tree(tmp_path):
    root, ng, site, before = _site(tmp_path)
    outside = tmp_path / "owner"
    outside.write_text(before)
    site.unlink()
    site.symlink_to(outside)
    with pytest.raises(gateway.MainGatewayBlocked, match="auth_site_escapes_nginx_tree"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, []), nginx_dir=ng, uid=os.geteuid(),
        )
    assert outside.read_text() == before


def test_preflight_existing_exact_route_is_idempotent(tmp_path):
    root, ng, site, before = _site(tmp_path)
    run = _runner(site, [])
    _, _, new = gateway.inspect_authenticated_site(
        root=root, run=run, nginx_dir=ng, uid=os.geteuid(),
    )
    site.write_bytes(new)
    _, old, same = gateway.inspect_authenticated_site(
        root=root, run=run, nginx_dir=ng, uid=os.geteuid(),
    )
    assert old == same


def test_protected_gateway_unit_requires_exact_installed_bytes(tmp_path):
    root, ng, site, _ = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    target = unit_dir / gateway.UNIT
    target.write_text("unrelated owner service")
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_unit_untrusted"):
        gateway._unit_attested(root, unit_dir=unit_dir, uid=os.geteuid())
    assert target.read_text() == "unrelated owner service"



def test_quiesce_existing_main_only_after_proven_paper_stop(tmp_path):
    root, ng, _site_path, _old = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    installed = unit_dir / gateway.UNIT
    installed.write_bytes((root / "deploy/systemd" / gateway.UNIT).read_bytes())
    active = [True]
    calls = []

    def run(argv, **_kwargs):
        calls.append(tuple(argv))
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\n"
                f"ActiveState={'active' if active[0] else 'inactive'}\n"
                f"MainPID={'123' if active[0] else '0'}\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        if argv == ["systemctl", "stop", gateway.UNIT]:
            active[0] = False
        return SimpleNamespace(returncode=0, stdout="")

    result = gateway.quiesce_gateway_after_paper_stop(
        root=root, unit_dir=unit_dir, run=run, uid=os.geteuid(),
        port_listening=lambda: active[0],
    )
    assert result.startswith("READY:")
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1
    assert active == [False]
    gateway.quiesce_gateway_after_paper_stop(
        root=root, unit_dir=unit_dir, run=run, uid=os.geteuid(),
        port_listening=lambda: active[0],
    )
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1


@pytest.mark.parametrize("substate", ["auto-restart", "start-pre"])
def test_quiesce_cancels_pending_main_restart_before_switch(tmp_path, substate):
    root, ng, _site_path, _old = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    installed = unit_dir / gateway.UNIT
    installed.write_bytes((root / "deploy/systemd" / gateway.UNIT).read_bytes())
    pending = [True]
    calls = []

    def run(argv, **_kwargs):
        calls.append(tuple(argv))
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\n"
                f"ActiveState={'activating' if pending[0] else 'inactive'}\n"
                f"SubState={substate if pending[0] else 'dead'}\n"
                "MainPID=0\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        assert argv == ["systemctl", "stop", gateway.UNIT]
        pending[0] = False
        return SimpleNamespace(returncode=0, stdout="")

    result = gateway.quiesce_gateway_after_paper_stop(
        root=root, unit_dir=unit_dir, run=run, uid=os.geteuid(),
        port_listening=lambda: False,
    )
    assert result.startswith("READY:")
    assert not pending[0]
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1


def test_main_crash_recovery_unit_retains_release_and_authority_fences(tmp_path):
    root, ng, _site_path, _old = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    source = root / "deploy/systemd" / gateway.UNIT
    installed = unit_dir / gateway.UNIT
    original = source.read_bytes()
    installed.write_bytes(original)
    assert gateway._unit_attested(root, unit_dir=unit_dir, uid=os.geteuid()) == installed
    assert original.split(b"[Install]\n", 1)[1].strip() == b"WantedBy=multi-user.target"
    assert b"BYBITSCANNER_MANUAL_MAIN_TRADING_ENABLED" not in original
    assert b"BYBITSCANNER_MANUAL_MAIN_MAX_ORDER_USDT" not in original
    assert b"bybitscanner-paper-backend.service" not in original
    for changed in (
        original.replace(b"Restart=on-failure", b"Restart=always"),
        original.replace(b"ExecStartPre=", b"#ExecStartPre="),
        original.replace(b"WantedBy=multi-user.target", b"WantedBy=bybitscanner-paper-start.service"),
    ):
        assert changed != original
        source.write_bytes(changed)
        installed.write_bytes(changed)
        with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_unit_contract_changed"):
            gateway._unit_attested(root, unit_dir=unit_dir, uid=os.geteuid())


def test_unproven_main_gateway_stop_is_not_retried(tmp_path):
    root, ng, _site_path, _old = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    installed = unit_dir / gateway.UNIT
    installed.write_bytes((root / "deploy/systemd" / gateway.UNIT).read_bytes())
    calls = []

    def run(argv, **_kwargs):
        calls.append(tuple(argv))
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\nActiveState=active\nMainPID=123\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        return SimpleNamespace(returncode=1, stdout="")

    with pytest.raises(gateway.MainGatewayBlocked, match="gateway_command_failed"):
        gateway.quiesce_gateway_after_paper_stop(
            root=root, unit_dir=unit_dir, run=run, uid=os.geteuid(),
            port_listening=lambda: True,
        )
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1



class _GatewayHealth:
    status = 200
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False
    def read(self, *_args):
        return json.dumps({
            "ok": True, "component": "manual_main_read", "trading_enabled": False,
            "policy_revision": gateway.manual_main_policy_revision(False),
        }).encode("utf-8")


def _gateway_deploy_fixture(tmp_path, *, fail_nginx_test=False):
    root, ng, site, original = _site(tmp_path)
    unit_dir = ng / "units"
    unit_dir.mkdir()
    installed = unit_dir / gateway.UNIT
    installed.write_bytes((root / "deploy/systemd" / gateway.UNIT).read_bytes())
    active = [False]
    calls = []
    validations = [0]

    def runner(argv, **_kwargs):
        calls.append(tuple(argv))
        if argv == ["nginx", "-T"]:
            return SimpleNamespace(returncode=0, stdout=
                f"# configuration file {site}:\n" + site.read_text())
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\n"
                f"ActiveState={'active' if active[0] else 'inactive'}\n"
                f"MainPID={'123' if active[0] else '0'}\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        if argv == ["systemctl", "start", gateway.UNIT]:
            active[0] = True
        if argv == ["nginx", "-t"]:
            validations[0] += 1
            if fail_nginx_test and validations[0] == 1:
                return SimpleNamespace(returncode=1, stdout="")
        return SimpleNamespace(returncode=0, stdout="")

    def open_url(url, **_kwargs):
        if url.startswith("http://127.0.0.1:8081/login?"):
            from deploy.terminal_ingress.auth_server import LOGIN_HTML
            class Login(_GatewayHealth):
                def read(self, *_args):
                    return LOGIN_HTML.encode()
            return Login()
        if url == "http://127.0.0.1:8771/api/manual-main/health":
            return _GatewayHealth()
        if url == "http://127.0.0.1:8081/api/manual-main/health":
            raise HTTPError(url, 401, "Unauthorized", {}, None)
        raise AssertionError("Unexpected URL " + url)

    return dict(root=root, run=runner, open_url=open_url, nginx_dir=ng,
                unit_dir=unit_dir, uid=os.geteuid(),
                verify=lambda _path: "a" * 40), site, original, calls


def test_gateway_accepts_only_the_persisted_authority(tmp_path, monkeypatch):
    params, site, original, calls = _gateway_deploy_fixture(tmp_path)
    monkeypatch.setattr(gateway, "load_manual_main_policy", lambda: True)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_health_invalid"):
        gateway.prepare_gateway("a" * 40, **params)
    assert site.read_text() == original
    assert not any(call[:2] == ("systemctl", "reload") for call in calls)
    original_open = params["open_url"]

    class WritableHealth(_GatewayHealth):
        def read(self, *_args):
            return json.dumps({
                "ok": True, "component": "manual_main_read", "trading_enabled": True,
                "policy_revision": gateway.manual_main_policy_revision(True),
            }).encode("utf-8")

    def open_url(url, **kwargs):
        if url == "http://127.0.0.1:8771/api/manual-main/health":
            return WritableHealth()
        return original_open(url, **kwargs)

    params["open_url"] = open_url
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    monkeypatch.setattr(gateway, "load_manual_main_policy", lambda: False)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_health_invalid"):
        gateway.prepare_gateway("a" * 40, **params)
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1


def test_untrusted_policy_blocks_before_main_gateway_preflight(tmp_path, monkeypatch):
    root, ng, site, _ = _site(tmp_path)
    calls = []

    def invalid_policy():
        raise gateway.ManualMainPolicyError("main_policy_untrusted")

    monkeypatch.setattr(gateway, "load_manual_main_policy", invalid_policy)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_policy_untrusted"):
        gateway.inspect_authenticated_site(
            root=root, run=_runner(site, calls), nginx_dir=ng, uid=os.geteuid(),
        )
    assert calls == []


def test_gateway_install_succeeds_once_and_remains_idempotent(tmp_path):
    params, site, original, calls = _gateway_deploy_fixture(tmp_path)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert site.read_text() != original
    assert "auth_request /_auth;" in site.read_text()
    assert site.read_text().count("location = /api/diary/simulator-bridge/poll {") == 1
    assert site.read_text().count("location = /api/diary/simulator-bridge/ack {") == 1
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "reload", "nginx")) == 1
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "reload", "nginx")) == 1
    assert not any("paper-backend" in " ".join(call) for call in calls)


def test_authorized_prepare_recovers_failed_main_once(tmp_path):
    params, _site_path, _original, calls = _gateway_deploy_fixture(tmp_path)
    original_run = params["run"]
    failed = [True]

    def runner(argv, **kwargs):
        if argv[:2] == ["systemctl", "show"] and failed[0]:
            calls.append(tuple(argv))
            installed = params["unit_dir"] / gateway.UNIT
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        if argv == ["systemctl", "reset-failed", gateway.UNIT]:
            calls.append(tuple(argv))
            failed[0] = False
            return SimpleNamespace(returncode=0, stdout="")
        return original_run(argv, **kwargs)

    params["run"] = runner
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert calls.count(("systemctl", "reset-failed", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert not any("paper-backend" in " ".join(call) or "enable" in call for call in calls)


def test_nginx_validation_failure_restores_exact_prior_auth_site(tmp_path):
    params, site, original, calls = _gateway_deploy_fixture(
        tmp_path, fail_nginx_test=True,
    )
    with pytest.raises(gateway.MainGatewayBlocked, match="nginx_validation_unproven"):
        gateway.prepare_gateway("a" * 40, **params)
    assert site.read_text() == original
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert calls.count(("nginx", "-t")) == 2
    assert calls.count(("systemctl", "reload", "nginx")) == 1
    assert not any("paper-backend" in " ".join(call) for call in calls)


def test_nginx_reload_failure_preserves_specific_phase_and_restores_site(tmp_path):
    params, site, original, calls = _gateway_deploy_fixture(tmp_path)
    run = params["run"]
    failed_once = [False]

    def failed_reload(argv, **kwargs):
        if argv == ["systemctl", "reload", "nginx"] and not failed_once[0]:
            failed_once[0] = True
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=1, stdout="")
        return run(argv, **kwargs)

    params["run"] = failed_reload
    with pytest.raises(gateway.MainGatewayBlocked, match="nginx_reload_unproven"):
        gateway.prepare_gateway("a" * 40, **params)
    assert site.read_text() == original
    assert calls.count(("systemctl", "reload", "nginx")) == 2
    assert not any("paper-backend" in " ".join(call) for call in calls)


def test_anonymous_route_must_fail_with_401_or_403():
    def allow(*args, **kwargs):
        return SimpleNamespace(__enter__=lambda x: x)
    with pytest.raises(gateway.MainGatewayBlocked, match="auth_bypassed"):
        class Open:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
        gateway._verify_anonymous_denial(open_url=lambda *_args, **_kwargs: Open())
    gateway._verify_anonymous_denial(
        open_url=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            HTTPError("http://127.0.0.1", 401, "Unauthorized", {}, None)),
    )


def test_main_gateway_warmup_rechecks_health_without_restarting(tmp_path, monkeypatch):
    from urllib.error import URLError
    params, _site_path, _original, calls = _gateway_deploy_fixture(tmp_path)
    real_open = params["open_url"]
    health_checks = [0]

    def warming(url, **kwargs):
        if url == "http://127.0.0.1:8771/api/manual-main/health":
            health_checks[0] += 1
            if health_checks[0] == 1:
                raise URLError("worker still binding")
        return real_open(url, **kwargs)

    monkeypatch.setattr(gateway.time, "sleep", lambda _: None)
    params["open_url"] = warming
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert health_checks == [2]
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "reload", "nginx")) == 1


def test_stale_auth_login_cannot_complete_gateway_release(tmp_path):
    from deploy.terminal_ingress.auth_server import LOGIN_HTML
    params, _site_path, _original, calls = _gateway_deploy_fixture(tmp_path)
    real_open = params["open_url"]
    stale = LOGIN_HTML.replace(
        '["EDITOR","TERMINAL","AUTOPILOT"]', '["EDITOR","TERMINAL"]',
    )
    assert stale != LOGIN_HTML

    class StaleLogin(_GatewayHealth):
        def read(self, *_args):
            return stale.encode()

    def open_url(url, **kwargs):
        if url.startswith("http://127.0.0.1:8081/login?"):
            return StaleLogin()
        return real_open(url, **kwargs)

    params["open_url"] = open_url
    with pytest.raises(gateway.MainGatewayBlocked, match="terminal_auth_login_stale_or_mismatched"):
        gateway.prepare_gateway("a" * 40, **params)
    assert not any(call[:2] == ("systemctl", "restart") for call in calls)
    assert not any("paper-backend" in " ".join(call) for call in calls)


def _stale_auth_fixture(tmp_path, *, unit_delta=None, keep_stale=False,
                        restart_fails=False, denial_after=True, proxy_only=False,
                        systemd255=False, dbus_reply="a(sasbttttuii) 0",
                        dbus_exit=0, missing_field=None):
    params, _, _, calls = _gateway_deploy_fixture(tmp_path)
    root, unit_dir = params["root"], params["unit_dir"]
    installed = unit_dir / gateway.AUTH_UNIT
    installed.write_text("[Service]\nUser=bybitscanner\n")
    state = dict.fromkeys(gateway._AUTH_EMPTY_FIELDS, "")
    state.update(LoadState="loaded", ActiveState="active", SubState="running",
                 MainPID="4097926", FragmentPath=str(installed), NeedDaemonReload="no",
                 User="bybitscanner", Group="bybitscanner", WorkingDirectory=str(root),
                 ControlGroup="/system.slice/" + gateway.AUTH_UNIT, Type="simple",
                 Requires="-.mount system.slice sysinit.target", Wants="network.target",
                 WantedBy="multi-user.target", Conflicts="shutdown.target",
                 ExecStart=("{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 "
                            + str(root / "deploy/terminal_ingress/auth_server.py")
                            + " ; ignore_errors=no ; pid=4097926 ; status=0/0 }"))
    state.update(unit_delta or {})
    if systemd255:
        state["Wants"] = "tmp.mount"
        for field in gateway._AUTH_HOOK_FIELDS:
            del state[field]
    if missing_field is not None:
        del state[missing_field]
    old_run, old_open = params["run"], params["open_url"]
    restarted = [False]
    stale = b"<html>old login</html>"

    def run(argv, **kwargs):
        if argv[:3] == ["busctl", "--system", "get-property"]:
            assert argv[3:6] == [
                "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1/unit/bybitscanner_2dterminal_2dauth_2eservice",
                "org.freedesktop.systemd1.Service",
            ]
            assert argv[6] in gateway._AUTH_HOOK_FIELDS
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=dbus_exit, stdout=dbus_reply + "\n")
        if argv[:3] == ["systemctl", "show", gateway.AUTH_UNIT]:
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout="\n".join(
                key + "=" + value for key, value in state.items()))
        if argv == ["systemctl", "restart", gateway.AUTH_UNIT]:
            calls.append(tuple(argv))
            if restart_fails:
                return SimpleNamespace(returncode=1, stdout="")
            restarted[0] = True
            state["MainPID"] = "4097927"
            return SimpleNamespace(returncode=0, stdout="")
        return old_run(argv, **kwargs)

    def open_url(url, **kwargs):
        if url.startswith("http://127.0.0.1:8091/login?"):
            class DirectLogin(_GatewayHealth):
                def read(self, *_args):
                    return b"<html>other login</html>" if proxy_only else stale
            return DirectLogin()
        if url.startswith("http://127.0.0.1:8081/login?") and (
                not restarted[0] or keep_stale):
            class StaleLogin(_GatewayHealth):
                def read(self, *_args):
                    return stale
            return StaleLogin()
        if restarted[0] and not denial_after and url == "http://127.0.0.1:8081/api/manual-main/health":
            return _GatewayHealth()
        return old_open(url, **kwargs)

    params.update(run=run, open_url=open_url, recover_stale_login=True)
    return params, calls


def test_authorized_stale_login_refresh_once_then_gateway_ready(tmp_path):
    params, calls = _stale_auth_fixture(tmp_path)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert [call for call in calls if call[:2] == ("systemctl", "restart")] == [
        ("systemctl", "restart", gateway.AUTH_UNIT)]


@pytest.mark.parametrize("delta", [
    {"PartOf": "bybitscanner-paper-backend.service"},
    {"ExecStop": "{ path=/bin/false }"},
    {"DropInPaths": "/etc/systemd/system/unknown.conf"},
    {"ExecStart": "{ path=/bin/sh ; argv[]=/bin/sh ; ignore_errors=no ; pid=1 }"},
    {"NeedDaemonReload": "yes"},
    {"Wants": "bybitscanner-paper-backend.service"},
    {"Requires": "-.mount tmp.mount"},
])
def test_stale_login_unknown_unit_blocks_without_restart(tmp_path, delta):
    params, calls = _stale_auth_fixture(tmp_path, unit_delta=delta)
    with pytest.raises(gateway.MainGatewayBlocked, match="terminal_auth_"):
        gateway.prepare_gateway("a" * 40, **params)
    assert not any(call[:2] == ("systemctl", "restart") for call in calls)


def test_systemd255_missing_hooks_proven_empty_and_tmp_mount_allowed(tmp_path):
    params, calls = _stale_auth_fixture(tmp_path, systemd255=True)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert [call[-1] for call in calls if call[0] == "busctl"] == [
        *gateway._AUTH_HOOK_FIELDS, *gateway._AUTH_HOOK_FIELDS,
    ]
    assert [call for call in calls if call[:2] == ("systemctl", "restart")] == [
        ("systemctl", "restart", gateway.AUTH_UNIT)]


@pytest.mark.parametrize("reply, exit_code", [
    ("a(sasbttttuii) 1", 0), ("as 0", 0), ("", 0),
    ("a(sasbttttuii) 0", 1),
])
def test_systemd255_missing_hook_without_exact_dbus_proof_blocks(tmp_path, reply, exit_code):
    params, calls = _stale_auth_fixture(tmp_path, systemd255=True,
                                        dbus_reply=reply, dbus_exit=exit_code)
    with pytest.raises(gateway.MainGatewayBlocked):
        gateway.prepare_gateway("a" * 40, **params)
    assert not any(call[:2] == ("systemctl", "restart") for call in calls)


def test_missing_non_hook_property_never_inferred_empty(tmp_path):
    params, calls = _stale_auth_fixture(tmp_path, systemd255=True, missing_field="PartOf")
    with pytest.raises(gateway.MainGatewayBlocked, match="terminal_auth_unit_properties_unproven"):
        gateway.prepare_gateway("a" * 40, **params)
    assert not any(call[0] == "busctl" or call[:2] == ("systemctl", "restart")
                   for call in calls)


def test_proxy_only_mismatch_does_not_restart_auth(tmp_path):
    params, calls = _stale_auth_fixture(tmp_path, proxy_only=True)
    with pytest.raises(gateway.MainGatewayBlocked, match="terminal_auth_stale_sidecar_unproven"):
        gateway.prepare_gateway("a" * 40, **params)
    assert not any(call[:2] == ("systemctl", "restart") for call in calls)


@pytest.mark.parametrize("kwargs, reason", [
    ({"keep_stale": True}, "terminal_auth_login_stale_or_mismatched"),
    ({"restart_fails": True}, "gateway_command_failed"),
    ({"denial_after": False}, "main_gateway_auth_bypassed"),
])
def test_auth_refresh_failure_blocks_without_retry(tmp_path, kwargs, reason):
    params, calls = _stale_auth_fixture(tmp_path, **kwargs)
    with pytest.raises(gateway.MainGatewayBlocked, match=reason):
        gateway.prepare_gateway("a" * 40, **params)
    assert [call for call in calls if call[:2] == ("systemctl", "restart")] == [
        ("systemctl", "restart", gateway.AUTH_UNIT)]


def test_unavailable_login_is_not_ready(tmp_path):
    from urllib.error import URLError
    params, _site_path, _original, _calls = _gateway_deploy_fixture(tmp_path)
    real_open = params["open_url"]
    def open_url(url, **kwargs):
        if url.startswith("http://127.0.0.1:8081/login?"):
            raise URLError("unavailable")
        return real_open(url, **kwargs)
    params["open_url"] = open_url
    with pytest.raises(gateway.MainGatewayBlocked, match="terminal_auth_login_probe_unavailable"):
        gateway.prepare_gateway("a" * 40, **params)


def test_main_boot_registration_is_explicit_idempotent_and_never_starts_paper(tmp_path):
    params, site, _, calls = _gateway_deploy_fixture(tmp_path)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert not any("enable" in call for call in calls)
    base_run = params["run"]
    installed = params["unit_dir"] / gateway.UNIT
    wants = installed.parent / "multi-user.target.wants"
    link = wants / gateway.UNIT

    def runner(argv, **kwargs):
        if "--property=UnitFileState" in argv:
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout="enabled\n" if link.is_symlink() else "disabled\n")
        if argv == ["systemctl", "enable", gateway.UNIT]:
            calls.append(tuple(argv))
            wants.mkdir()
            link.symlink_to(installed)
            return SimpleNamespace(returncode=0, stdout="")
        return base_run(argv, **kwargs)

    params["run"] = runner
    calls.clear()
    assert gateway.enable_gateway_boot("a" * 40, **params).startswith("READY:")
    assert gateway.enable_gateway_boot("a" * 40, **params).startswith("READY:")
    assert calls.count(("systemctl", "enable", gateway.UNIT)) == 1
    assert link.resolve() == installed
    assert not any(call[1:2] in (("start",), ("restart",), ("stop",), ("reload",)) for call in calls)
    assert not any("paper-backend" in " ".join(call) or "paper-start" in " ".join(call) for call in calls)
    # A subsequent ordinary release adoption neither enables nor disables MAIN.
    calls.clear()
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    assert not any("enable" in call or "disable" in call for call in calls)
    assert link.resolve() == installed


def test_main_boot_registration_refuses_uninstalled_ingress(tmp_path):
    params, _, _, calls = _gateway_deploy_fixture(tmp_path)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_boot_ingress_not_installed"):
        gateway.enable_gateway_boot("a" * 40, **params)
    assert not any(call[1:2] in (("enable",), ("start",), ("restart",)) for call in calls)


def test_main_boot_registration_refuses_anonymous_access(tmp_path):
    params, _, _, calls = _gateway_deploy_fixture(tmp_path)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    base_open = params["open_url"]

    def open_url(url, **kwargs):
        if url == "http://127.0.0.1:8081/api/manual-main/health":
            return _GatewayHealth()
        return base_open(url, **kwargs)

    params["open_url"] = open_url
    calls.clear()
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_auth_bypassed"):
        gateway.enable_gateway_boot("a" * 40, **params)
    assert not any("enable" in call for call in calls)


def test_main_boot_registration_rejects_foreign_link(tmp_path):
    params, _, _, calls = _gateway_deploy_fixture(tmp_path)
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    base_run = params["run"]
    installed = params["unit_dir"] / gateway.UNIT
    wants = installed.parent / "multi-user.target.wants"
    wants.mkdir()
    unrelated = installed.parent / "unrelated.service"
    unrelated.write_text("owner-owned")
    link = wants / gateway.UNIT
    link.symlink_to(unrelated)

    def runner(argv, **kwargs):
        if "--property=UnitFileState" in argv:
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout="enabled\n")
        return base_run(argv, **kwargs)

    params["run"] = runner
    calls.clear()
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_boot_link_untrusted"):
        gateway.enable_gateway_boot("a" * 40, **params)
    assert not any("enable" in call or "disable" in call for call in calls)
    assert link.resolve() == unrelated
    assert unrelated.read_text() == "owner-owned"


def _policy_transition_fixture(tmp_path, monkeypatch):
    from terminal.application import manual_main_policy as policy
    params, _, _, calls = _gateway_deploy_fixture(tmp_path)
    policy_path = tmp_path / "manual-main-policy.json"
    monkeypatch.setattr(policy, "POLICY_PATH", policy_path)
    monkeypatch.setattr(gateway, "load_manual_main_policy",
                        lambda: policy.load_manual_main_policy(uid=os.geteuid()))
    assert gateway.prepare_gateway("a" * 40, **params).startswith("READY:")
    base_run, base_open = params["run"], params["open_url"]
    installed = params["unit_dir"] / gateway.UNIT
    active = [True]
    loaded = [gateway._main_policy()]
    stop_ok = [True]

    def runner(argv, **kwargs):
        if argv[:2] == ["systemctl", "show"]:
            calls.append(tuple(argv))
            return SimpleNamespace(returncode=0, stdout=(
                "LoadState=loaded\n"
                f"ActiveState={'active' if active[0] else 'inactive'}\n"
                f"MainPID={'123' if active[0] else '0'}\n"
                f"FragmentPath={installed}\nDropInPaths=\n"
            ))
        if argv == ["systemctl", "stop", gateway.UNIT]:
            calls.append(tuple(argv))
            if not stop_ok[0]:
                return SimpleNamespace(returncode=1, stdout="")
            active[0] = False
            return SimpleNamespace(returncode=0, stdout="")
        if argv == ["systemctl", "start", gateway.UNIT]:
            calls.append(tuple(argv))
            loaded[0] = gateway._main_policy()
            active[0] = True
            return SimpleNamespace(returncode=0, stdout="")
        return base_run(argv, **kwargs)

    def open_url(url, **kwargs):
        if url == "http://127.0.0.1:8771/api/manual-main/health":
            assert active[0]

            class Health(_GatewayHealth):
                def read(self, *_args):
                    return json.dumps({
                        "ok": True, "component": "manual_main_read",
                        "trading_enabled": loaded[0],
                        "policy_revision": policy.manual_main_policy_revision(loaded[0]),
                    }).encode()

            return Health()
        return base_open(url, **kwargs)

    params.update(run=runner, open_url=open_url, port_listening=lambda: active[0])
    calls.clear()
    return params, policy_path, calls, loaded, stop_ok


def test_main_policy_transition_restores_exact_intent_without_touching_paper(tmp_path, monkeypatch):
    params, path, calls, loaded, _ = _policy_transition_fixture(tmp_path, monkeypatch)
    rev = gateway.manual_main_policy_revision(False)
    assert gateway.set_gateway_policy("a" * 40, enabled=True,
                                      expected_revision=rev, **params).startswith("READY:")
    assert loaded[0] is True
    assert gateway._main_policy() == loaded[0]
    assert path.stat().st_mode & 0o777 == 0o644
    assert json.loads(path.read_text()) == {"version": 2, "enabled": True}
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    rev = gateway.manual_main_policy_revision(loaded[0])
    calls.clear()
    assert gateway.set_gateway_policy("a" * 40, enabled=True,
                                      expected_revision=rev, **params).startswith("READY:")
    assert not any(call[1:2] in (("stop",), ("start",)) for call in calls)
    assert gateway.set_gateway_policy("a" * 40, enabled=False,
                                      expected_revision=rev, **params).startswith("READY:")
    assert loaded[0] is False
    assert gateway._main_policy() == loaded[0]
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1
    assert calls.count(("systemctl", "start", gateway.UNIT)) == 1
    assert not any("paper-backend" in " ".join(call) or "paper-start" in " ".join(call)
                   or "enable" in call or "disable" in call for call in calls)


def test_main_policy_transition_rejects_stale_revision_and_non_boolean_before_stop(tmp_path, monkeypatch):
    params, path, calls, _, _ = _policy_transition_fixture(tmp_path, monkeypatch)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_policy_revision_conflict"):
        gateway.set_gateway_policy("a" * 40, enabled=True,
                                   expected_revision="stale", **params)
    rev = gateway.manual_main_policy_revision(False)
    with pytest.raises(gateway.MainGatewayBlocked, match="main_gateway_policy_explicit_intent_required"):
        gateway.set_gateway_policy("a" * 40, enabled="true",
                                   expected_revision=rev, **params)
    assert not path.exists()
    assert not any(call[1:2] in (("stop",), ("start",)) for call in calls)


def test_main_policy_transition_unproven_stop_never_publishes_enable(tmp_path, monkeypatch):
    params, path, calls, loaded, stop_ok = _policy_transition_fixture(tmp_path, monkeypatch)
    stop_ok[0] = False
    rev = gateway.manual_main_policy_revision(False)
    with pytest.raises(gateway.MainGatewayBlocked, match="gateway_command_failed"):
        gateway.set_gateway_policy("a" * 40, enabled=True,
                                   expected_revision=rev, **params)
    assert not path.exists()
    assert loaded[0] is False
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1
    assert not any(call[1:2] == ("start",) for call in calls)


def test_main_policy_revocation_survives_ingress_failure(tmp_path, monkeypatch):
    params, path, calls, loaded, _ = _policy_transition_fixture(tmp_path, monkeypatch)
    rev = gateway.manual_main_policy_revision(False)
    assert gateway.set_gateway_policy("a" * 40, enabled=True,
                                      expected_revision=rev, **params).startswith("READY:")
    rev = gateway.manual_main_policy_revision(loaded[0])
    original_open = params["open_url"]

    def unavailable(url, **kwargs):
        if url.startswith("http://127.0.0.1:8081/"):
            raise OSError("ingress unavailable")
        return original_open(url, **kwargs)

    params["open_url"] = unavailable
    calls.clear()
    result = gateway.set_gateway_policy("a" * 40, enabled=False,
                                        expected_revision=rev, **params)
    assert result.startswith("BLOCKED: MAIN policy disabled and worker stopped;")
    assert gateway._main_policy() is False
    assert not params["port_listening"]()
    assert calls.count(("systemctl", "stop", gateway.UNIT)) == 1
    assert not any(call[1:2] == ("start",) for call in calls)


def test_legacy_recovery_preflight_is_read_only_and_exact_proof_required(tmp_path, monkeypatch):
    from tools import vps_manual_main_legacy_recovery as recovery

    pwd = pytest.importorskip("pwd")
    grp = pytest.importorskip("grp")
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1000))
    monkeypatch.setattr(grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=1000))
    monkeypatch.setattr(recovery.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gateway, "_main_policy", lambda: True)
    revision = gateway.manual_main_policy_revision(True)
    site = tmp_path / "nginx"
    site.write_bytes(b"unchanged")
    monkeypatch.setattr(gateway, "_unit_attested", lambda *a, **k: tmp_path / "unit")
    state = ["active"]
    monkeypatch.setattr(gateway, "_service_state", lambda **k: state[0])
    monkeypatch.setattr(gateway, "inspect_authenticated_site",
                        lambda **k: (site, b"unchanged", b"unchanged"))
    monkeypatch.setattr(gateway, "_read_gateway_health", lambda **k: None)
    monkeypatch.setattr(gateway, "_verify_anonymous_denial", lambda **k: None)
    monkeypatch.setattr(gateway, "_verify_effective_login", lambda **k: None)
    monkeypatch.setattr(gateway, "_main_port_listening", lambda: False)
    monkeypatch.setattr(recovery, "_sdk_evidence", lambda root: {"sdk": "a" * 64})
    monkeypatch.setattr(recovery, "_journal_evidence", lambda **k: "b" * 64)
    identity = ("bybit-main-one", "c" * 64)
    monkeypatch.setattr(recovery, "_ledger_evidence", lambda *a, **k: (identity, "d" * 64))
    events = []
    monkeypatch.setattr(recovery, "_observe",
                        lambda account, **k: events.append(("observe", k.get("resolved", False))))

    def command(argv, **kwargs):
        assert argv == ["systemctl", "stop", gateway.UNIT]
        events.append("stop")
        state[0] = "inactive"

    def commit(*args, **kwargs):
        assert state[0] == "inactive"
        events.append("commit")

    def prepare(*args, **kwargs):
        events.append("start")
        state[0] = "active"

    monkeypatch.setattr(gateway, "_command", command)
    monkeypatch.setattr(recovery, "_commit", commit)
    monkeypatch.setattr(gateway, "prepare_gateway", prepare)
    target = "e" * 40
    args = dict(root=tmp_path, expected_revision=revision, run=None, open_url=None,
                verify=lambda root: target)
    preflight = recovery.recover(target, apply_proof=None, **args)
    assert events == [("observe", False)]
    proof = preflight.split("proof_sha256=")[1]
    with pytest.raises(gateway.MainGatewayBlocked, match="approved_proof_changed"):
        recovery.recover(target, apply_proof="f" * 64, **args)
    assert events == [("observe", False), ("observe", False)]
    recovery.recover(target, apply_proof=proof, **args)
    assert events[-5:] == [("observe", False), "stop", "commit", "start", ("observe", True)]


@pytest.mark.parametrize("source_status", ["MATCHED", "UNAVAILABLE", "AMBIGUOUS"])
def test_legacy_recovery_rejects_nonmatching_exchange_observation(source_status):
    from io import BytesIO
    from tools import vps_manual_main_legacy_recovery as recovery

    evidence = {"ok": True, "evidence": {
        "status": "OBSERVATION_ONLY", "operation": "limit", "state": "UNKNOWN",
        "action_id": recovery.LEGACY_ZERO_ATTEMPT_ACTION,
        "sources": {"realtime": {"status": source_status},
                    "history": {"status": "NOT_FOUND_INCONCLUSIVE"}},
    }}

    def open_url(url, **kwargs):
        response = BytesIO(json.dumps(evidence).encode())
        response.status = 200
        return response

    with pytest.raises(gateway.MainGatewayBlocked, match="exchange_contradiction_or_unavailable"):
        recovery._observe("bybit-main-one", open_url=open_url)
