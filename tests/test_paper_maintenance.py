import json
import os
import sqlite3
import subprocess
import pytest
from pathlib import Path
from types import SimpleNamespace

from tools.paper_maintenance import run_maintenance

# Existing maintenance fakes target the legacy dispatch; lifecycle lock
# behavior is exercised separately against a protected temp directory.
@pytest.fixture(autouse=True)
def fake_owner_action_lock_for_legacy_tests(monkeypatch):
    from contextlib import nullcontext
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_owner_action_lifecycle_guard", nullcontext)



@pytest.fixture(autouse=True)
def fake_git_checkout(monkeypatch):
    # Existing legacy Git-checkout tests intentionally exercise the
    # pre-verified checkout path with a fake command runner.
    original = Path.is_dir
    monkeypatch.setattr(
        Path, "is_dir",
        lambda path: True if path.name == ".git" else original(path),
    )


@pytest.fixture(autouse=True)
def fake_ready_api(monkeypatch):
    from tools.runtime_intent import expected_database_identity
    from tools.stop_robot_runtime import _environment

    identity = expected_database_identity(Path("/opt/BybitScanner"), _environment(None))

    def get(url, _timeout):
        if url.endswith("/api/health"):
            data = {"ok": True, "component": "paper_backend", "mode": "paper",
                    "paper_live_safe": True, "robot_admission_ready": True,
                    "scanner_acceptance_ready": True,
                    "database_identity": identity, "build_sha": "a" * 40}
        elif url.endswith("/api/robot/protection-health"):
            data = {"ok": True, "healthy": True}
        elif url.endswith("/api/scanner/status"):
            data = {"ok": True, "mode": "SCANNER_RUNNING"}
        else:
            data = {"ok": True, "mode": "PAPER_AUTO",
                    "trading_account_id": {"value": "paper"}}
        return SimpleNamespace(status=200, json=lambda: data)
    monkeypatch.setattr("tools.runtime_intent.http_get", get)


def fake_runner(calls, *, fail=None):
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=1 if tuple(argv) == fail else 0,
                               stdout=("a" * 40 if tuple(argv) == ("git", "rev-parse", "--verify", "HEAD") else "stable/adfb50b-forward\n" if tuple(argv) == ("git", "branch", "--show-current") else ""))
    return run




def test_exact_root_owned_git_stage_is_verified_before_monolith_bootstrap(
    tmp_path, monkeypatch,
):
    import subprocess
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    parent = tmp_path / "protected"
    parent.mkdir(mode=0o700)
    transport = parent / "transport"
    transport.mkdir()
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=transport, check=True, capture_output=True,
            text=True, timeout=15,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    tracked = (
        "tools/__init__.py",
        "tools/paper_maintenance.py",
        "tools/vps_release_identity.py",
        "tools/vps_gitless_release_activate.py",
        "tools/stop_robot_runtime.py",
        "terminal/runtime/paper_http_server.py",
    )
    for path in tracked:
        file = transport / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("# verified test source\n")
    git("add", ".")
    git("commit", "-qm", "verified target")
    target = git("rev-parse", "HEAD")
    stage = parent / ("bybitscanner-stage-git-" + target)
    git("worktree", "add", "--detach", str(stage), target)
    installed = tmp_path / "installed"
    installed.mkdir()
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(identity, "verify_release", lambda _root: "a" * 40)
    modules = (
        ("__main__", SimpleNamespace(__file__=str(stage / "tools/paper_maintenance.py"))),
        ("tools", SimpleNamespace(__file__=str(stage / "tools/__init__.py"),
                                   __path__=[str(stage / "tools")])),
        ("tools.vps_release_identity",
         SimpleNamespace(__file__=str(stage / "tools/vps_release_identity.py"))),
    )
    options = {"parent": parent, "trusted_uid": os.geteuid()}
    assert maintenance._verified_staged_module_bootstrap(
        target, stage, modules, **options,
    )
    # Actual project layout: terminal.runtime has no __init__.py.
    runtime = stage / "terminal/runtime"
    namespaces = (
        ("terminal", SimpleNamespace(__file__=None,
                                     __path__=[str(stage / "terminal")])),
        ("terminal.runtime", SimpleNamespace(__file__=None,
                                             __path__=[str(runtime)])),
        ("terminal.runtime.paper_http_server", SimpleNamespace(
            __file__=str(runtime / "paper_http_server.py"))),
    )
    assert maintenance._verified_staged_module_bootstrap(
        target, stage, modules + namespaces, **options,
    )
    untracked = stage / "terminal/untracked"
    untracked.mkdir()
    foreign = installed / "terminal/runtime"
    foreign.mkdir(parents=True)
    for name, paths in (
        ("terminal.runtime", [str(runtime), str(foreign)]),
        ("terminal.runtime", [str(foreign)]),
        ("terminal.runtime", []),
        ("terminal.runtime", [str(stage / "terminal")]),
        ("terminal.untracked", [str(untracked)]),
        ("tools", [str(stage / "tools")]),  # tracked regular package
    ):
        assert not maintenance._verified_staged_module_bootstrap(
            target, stage, modules + ((name, SimpleNamespace(
                __file__=None, __path__=paths)),), **options,
        )
    # The approved stage alone is not sufficient: mixed or untracked modules
    # and a mutated tracked checkout cannot bootstrap runtime actions.
    assert not maintenance._verified_staged_module_bootstrap(
        target, stage, modules + (
            ("tools.untracked",
             SimpleNamespace(__file__=str(stage / "tools/untracked.py"))),
        ), **options,
    )
    assert not maintenance._verified_staged_module_bootstrap(
        target, stage, (("__main__", SimpleNamespace(
            __file__=str(installed / "tools/paper_maintenance.py"))),),
        **options,
    )
    git("remote", "set-url", "origin", "https://example.invalid/untrusted")
    assert not maintenance._verified_staged_module_bootstrap(
        target, stage, modules, **options,
    )
    git("remote", "set-url", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    (stage / "tools/paper_maintenance.py").write_text("# changed post-checkout\n")
    assert not maintenance._verified_staged_module_bootstrap(
        target, stage, modules, **options,
    )


def test_verified_stage_module_bootstrap_rejects_writable_parent(
    tmp_path, monkeypatch,
):
    from tools import paper_maintenance as maintenance

    parent = tmp_path / "staging"
    parent.mkdir(mode=0o777)
    parent.chmod(0o777)
    target = "a" * 40
    stage = parent / ("bybitscanner-stage-git-" + target)
    stage.mkdir()
    assert not maintenance._verified_staged_module_bootstrap(
        target, stage, (), parent=parent, trusted_uid=os.geteuid(),
    )


def test_verified_stage_can_dispatch_gitless_update_without_wrong_root(
    monkeypatch, tmp_path, capsys,
):
    from tools import paper_maintenance as maintenance

    installed = tmp_path / "installed"
    installed.mkdir()
    target = "a" * 40
    stage = tmp_path / ("bybitscanner-stage-git-" + target)
    called = []
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(maintenance, "_verified_staged_module_bootstrap",
                        lambda *_a, **_kw: True)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_a, **_kw: (called.append("deploy"),
                                           "READY: EDITOR_ONLY")[1])
    assert maintenance.main([
        target, "--staged-gitless-editor-only", str(stage),
    ]) == 0
    assert called == ["deploy"]
    assert "READY: EDITOR_ONLY" in capsys.readouterr().out


def test_wrong_staging_module_root_refuses_before_any_gitless_action(
    monkeypatch, tmp_path, capsys,
):
    import tools.paper_maintenance as maintenance

    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(
        maintenance, "deploy_staged_editor_only",
        lambda *_args, **_kw: pytest.fail("wrong import root must not deploy"),
    )
    assert maintenance.main([
        "a" * 40, "--staged-gitless-editor-only", str(tmp_path / "stage"),
    ]) == 2
    assert "wrong_Gitless_module_root" in capsys.readouterr().out


@pytest.mark.parametrize("ready", [False, True])
def test_installed_ready_previous_release_seals_receipt_without_extra_stop(
    monkeypatch, tmp_path, ready,
):
    import json
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    previous, installed, target = ("c" * 40, "a" * 40, "b" * 40)
    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    journal = transactions / installed
    journal.mkdir(mode=0o700)

    blobs = {
        "terminal/runtime/paper_http_server.py": "f" * 40,
        "tools/vps_release_identity.py": "f" * 40,
    }
    for name, sha in (("old.json", previous), ("target.json", installed)):
        path = journal / name
        path.write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
        path.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)

    # Use the canonical writers: receipts are byte-pinned, not text guesses.
    assert maintenance._record_one_shot_stop_intent(
        transactions, installed, uid=os.geteuid(), root=root,
    )
    assert maintenance._confirmed_stop_receipt(
        transactions, installed, previous, uid=os.geteuid(), record=True,
    )

    current = [installed]
    monkeypatch.setattr(release, "verify_release", lambda *_args: current[0])
    monkeypatch.setattr(
        maintenance, "_durable_editor_freeze", lambda *_args: "d" * 64,
    )
    monkeypatch.setattr(
        maintenance, "_editor_runtime_ready", lambda *_args: ready,
    )
    stops = []

    def stop(_scope):
        stops.append("STOP")
        return SimpleNamespace(ok=True, runtime_stopped=True)

    def install(sha, **_kw):
        (transactions / sha).mkdir(mode=0o700)
        current[0] = sha
        return "INSTALLED_STOPPED: exact"

    result = maintenance.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_args, **_kw: None,
        stop=stop, installer=install,
        resume=lambda *_args, **_kw: "READY: EDITOR_ONLY",
    )
    old_ready = journal / "editor-ready"
    if ready:
        assert result == "READY: EDITOR_ONLY"
        assert old_ready.read_bytes() == installed.encode("ascii")
        assert (transactions / target / "editor-ready").read_bytes() == target.encode("ascii")
        assert stops == ["STOP"]
    else:
        assert result == "BLOCKED: prior_installed_EDITOR_ONLY_not_ready; no STOP"
        assert not old_ready.exists()
        assert stops == []
        assert not (transactions / (".stop-invoked-" + target)).exists()



@pytest.mark.parametrize("defect", (None, "no_stop_receipt", "unknown_owner", "unsafe_core"))
def test_owner_update_seals_late_frozen_predecessor_before_new_stop(
    monkeypatch, tmp_path, defect,
):
    import json
    from tools import paper_maintenance as m, vps_release_identity as release
    from tools.vps_gitless_release_activate import ActivationBlocked

    previous, installed, target = "c" * 40, "a" * 40, "b" * 40
    root, stage, transactions = (tmp_path / name for name in ("root", "stage", "transactions"))
    root.mkdir()
    stage.mkdir()
    transactions.mkdir(mode=0o700)
    journal = transactions / installed
    journal.mkdir(mode=0o700)
    uid = os.geteuid()
    blobs = {
        "terminal/runtime/paper_http_server.py": "f" * 40,
        "tools/vps_release_identity.py": "f" * 40,
    }
    for name, sha in (("old.json", previous), ("target.json", installed)):
        path = journal / name
        path.write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
        path.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)
    assert m._record_one_shot_stop_intent(transactions, installed, uid=uid, root=root)
    if defect != "no_stop_receipt":
        assert m._confirmed_stop_receipt(
            transactions, installed, previous, uid=uid, record=True,
        )
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: installed)
    monkeypatch.setattr(m, "_durable_editor_freeze", lambda *_a: "d" * 64)
    monkeypatch.setattr(m, "_editor_runtime_ready", lambda *_a: False)
    monkeypatch.setattr(m, "_editor_backend_ready", lambda *_a: True)
    monkeypatch.setattr(m, "_editor_robot_state", lambda *_a: ("ROBOT_STOPPED", "ROBOT_STOPPED"))
    monkeypatch.setattr(m, "_paper_start_quiescent", lambda *_a: defect != "unsafe_core")
    monkeypatch.setattr(m, "_telegram_degraded_owner", lambda *_a: defect != "unknown_owner")
    monkeypatch.setattr(m, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("no STOP before successor preflight"))
    reached = []

    def preflight(*_a, **_kw):
        reached.append("successor")
        assert m._ordinary_core_frozen_receipt(transactions, installed, uid=uid)
        raise ActivationBlocked("test_successor_preflight_blocked")

    result = m.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions, trusted_uid=uid,
        preflight=preflight, require_paper_preset=True,
        auto_prepare_paused=True, allow_degraded_telegram=True,
    )
    assert not (journal / "editor-ready").exists()
    assert not (transactions / (".stop-invoked-" + target)).exists()
    if defect is None:
        assert reached == ["successor"]
        assert "test_successor_preflight_blocked" in result
        assert m._ordinary_core_frozen_receipt(transactions, installed, uid=uid)
    else:
        assert reached == []
        assert result.startswith("BLOCKED: prior_installed_")
        assert not (journal / "paper-core-frozen").exists()


def test_post_start_http_warmup_does_not_trigger_service_restart():
    import tools.paper_maintenance as maintenance

    clock_value = [0.0]
    calls, probes = [], []

    def ready(_sha, _identity):
        probes.append(clock_value[0])
        return len(probes) >= 3

    result = maintenance.resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        resume_proof=lambda *_args, **_kw: "RESUME_READY: exact",
        freeze_proof=lambda *_args: "b" * 64,
        runner=lambda argv, **_kw: (
            calls.append(tuple(argv)), SimpleNamespace(returncode=0)
        )[1],
        runtime_ready=ready,
        clock=lambda: clock_value[0],
        sleep=lambda seconds: clock_value.__setitem__(0, clock_value[0] + seconds),
    )
    assert result.startswith("READY:")
    assert len(calls) == 3
    assert len(probes) == 3
    assert clock_value[0] > 0


def test_editor_receipt_committed_before_frontend_failure(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release
    import tools.vps_terminal_frontend_publish as frontend

    target = "a" * 40
    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_args: target)
    monkeypatch.setattr(frontend, "inspect_bundle", lambda *_args: None)
    events = []
    monkeypatch.setattr(
        maintenance, "_complete_stop_intent",
        lambda *_args, **_kw: events.append("editor-ready"),
    )
    result = maintenance.deploy_staged_editor_only(
        target, root=root, stage=stage,
        frontend_bundle=tmp_path / "dist",
        resume=lambda *_args, **_kw: "READY: EDITOR_ONLY",
        stop=lambda *_args: pytest.fail("no repeated STOP"),
        installer=lambda *_args, **_kw: pytest.fail("no repeated installer"),
        frontend_publisher=lambda *_args, **_kw: (
            events.append("publish"), "BLOCKED: static publication"
        )[1],
    )
    assert result == "BLOCKED: frontend_publisher_postcondition_unproven"
    assert events == ["editor-ready", "publish"]


def test_installed_target_active_telegram_503_preserves_blocker_without_installer(
    tmp_path, monkeypatch,
):
    """Already-installed exact SHA + active 503 never enters stopped installer."""
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as identity

    target = "a" * 40
    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    transactions = tmp_path / "transactions"
    (transactions / target).mkdir(parents=True)
    monkeypatch.setattr(identity, "verify_release", lambda *_args: target)
    calls = []
    blocked = (
        "BLOCKED: Telegram_running_not_ready:worker_active_health_unproven; "
        "no STOP, restart or deployment"
    )
    result = deploy_staged_editor_only(
        target, root=root, stage=stage, transactions=transactions,
        stop=lambda *_: pytest.fail("active existing release must never STOP"),
        installer=lambda *_args, **_kw: pytest.fail(
            "active 503 cannot be repaired through stopped-only installer"
        ),
        resume=lambda *_args, **_kw: (calls.append("resume"), blocked)[1],
    )
    assert result == blocked
    assert calls == ["resume"]


def test_installed_target_preserves_gateway_failure_without_installer_retry(tmp_path, monkeypatch):
    """Active EDITOR_ONLY target cannot be reinstalled after a gateway blocker."""
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as identity
    from tools import vps_manual_main_gateway as gateway

    target = "a" * 40
    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    root.mkdir()
    for name in (
        "deploy/systemd/bybitscanner-manual-main-read.service",
        "deploy/terminal_ingress/nginx-authenticated.conf",
    ):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("reviewed prerequisite")
    transactions = tmp_path / "transactions"
    (transactions / target).mkdir(parents=True)
    monkeypatch.setattr(identity, "verify_release", lambda *_args: target)
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_require_gateway_coordinator_contract", lambda *_: None)
    monkeypatch.setattr(gateway, "inspect_authenticated_site", lambda **_kw: None)
    def blocked_gateway(phase, sha, **_kw):
        assert phase == "prepare" and sha == target
        raise gateway.MainGatewayBlocked("main_gateway_nginx_reload_unproven")
    monkeypatch.setattr(maintenance, "_installed_gateway_phase", blocked_gateway)
    calls = []
    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        stop=lambda *_: calls.append("STOP"),
        installer=lambda *_args, **_kw: calls.append("INSTALL"),
        resume=lambda *_args, **_kw: (calls.append("RESUME"), "READY: EDITOR_ONLY")[1],
    )
    assert "manual_main_gateway_install_unproven" in result
    assert "main_gateway_nginx_reload_unproven" in result
    assert "PAPER_unit_not_stopped" not in result
    assert calls == ["RESUME"]


def test_main_gateway_auth_preflight_fails_before_any_canonical_stop(tmp_path, monkeypatch):
    """Missing authenticated route must not consume the single STOP attempt."""
    from tools.paper_maintenance import deploy_staged_editor_only
    from tools import vps_manual_main_gateway as gateway

    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    root.mkdir()
    for name in (
        "deploy/systemd/bybitscanner-manual-main-read.service",
        "deploy/terminal_ingress/nginx-authenticated.conf",
    ):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tracked prerequisite")
    calls = []
    def refuse_gateway(*, root):
        raise gateway.MainGatewayBlocked("authenticated_terminal_site_not_unique")
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_require_gateway_coordinator_contract", lambda *_: None)
    monkeypatch.setattr(gateway, "inspect_authenticated_site", refuse_gateway)
    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root,
        stop=lambda *_: calls.append("STOP"),
        preflight=lambda *_args, **_kw: calls.append("stage"),
        installer=lambda *_args, **_kw: calls.append("install"),
        resume=lambda *_args, **_kw: calls.append("resume"),
    )
    assert result.startswith("BLOCKED: manual_main_gateway_auth_preflight:")
    assert "no STOP or deployment" in result
    assert calls == []


def test_main_gateway_contract_mismatch_refuses_before_stop(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_manual_main_gateway as gateway

    root, stage = tmp_path / "installed", tmp_path / "stage"
    root.mkdir()
    for name in (
        "deploy/systemd/bybitscanner-manual-main-read.service",
        "deploy/terminal_ingress/nginx-authenticated.conf",
    ):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed target contract")
    monkeypatch.setattr(gateway, "inspect_authenticated_site",
                        lambda **_: pytest.fail("different contract cannot preflight"))
    result = maintenance.deploy_staged_editor_only(
        "a" * 40, root=root, stage=stage, transactions=tmp_path / "journal",
        stop=lambda *_: pytest.fail("must not STOP"),
        installer=lambda *_a, **_kw: pytest.fail("must not install"),
    )
    assert "main_gateway_requires_exact_staged_coordinator" in result
    assert "no STOP or deployment" in result


def test_old_main_gateway_preflight_refusal_preserves_paper(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_manual_main_gateway as gateway
    from tools import vps_release_identity as identity

    old, target = "a" * 40, "b" * 40
    root, stage = tmp_path / "installed", tmp_path / "stage"
    root.mkdir()
    for name in (
        "deploy/systemd/bybitscanner-manual-main-read.service",
        "deploy/terminal_ingress/nginx-authenticated.conf",
    ):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("reviewed prerequisite")
    monkeypatch.setattr(identity, "verify_release", lambda *_: old)
    monkeypatch.setattr(maintenance, "_require_gateway_coordinator_contract", lambda *_: None)
    monkeypatch.setattr(gateway, "inspect_authenticated_site", lambda **_: None)
    calls = []

    def refuse(phase, sha, **kwargs):
        assert phase == "preflight" and sha == old
        calls.append("old MAIN preflight")
        raise ValueError("main_gateway_phase_postcondition_unproven")

    monkeypatch.setattr(maintenance, "_installed_gateway_phase", refuse)
    transactions = tmp_path / "transactions"
    result = maintenance.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        preflight=lambda *_a, **_kw: calls.append("stage"),
        stop=lambda *_: pytest.fail("must not STOP"),
        installer=lambda *_a, **_kw: pytest.fail("must not install"),
        resume=lambda *_a, **_kw: pytest.fail("must not resume"),
    )
    assert result.startswith("BLOCKED: manual_main_gateway_pre_STOP_preflight:")
    assert calls == ["stage", "old MAIN preflight"]
    assert not (transactions / (".stop-invoked-" + target)).exists()


def test_main_gateway_phases_load_exact_installed_source_in_fresh_process(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    root = tmp_path / "installed"
    modules = root / "tools"
    modules.mkdir(parents=True)
    (modules / "__init__.py").write_text("")
    (modules / "vps_release_identity.py").write_text(
        "def verify_release(root, manifest):\n"
        "    return manifest.read_text()\n"
    )
    manifest = tmp_path / "manifest"
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    event_file = root / "events"
    old, target = "a" * 40, "b" * 40
    source = modules / "vps_manual_main_gateway.py"
    source.write_text(
        "UNIT = 'main.service'\n"
        "def _main_port_listening():\n"
        "    return False\n"
        "def _unit_attested(*_a, **_kw):\n"
        "    raise ValueError('old unit not trusted')\n"
        "def quiesce_gateway_after_paper_stop(*, root, unit_dir, uid):\n"
        "    assert unit_dir.is_dir()\n"
        "    (root / 'events').write_text('OLD_QUIESCE')\n"
        "    return 'READY: old'\n"
    )
    monkeypatch.setattr(identity, "verify_release", lambda root, manifest: manifest.read_text())
    manifest.write_text(old)
    kwargs = dict(root=root, manifest=manifest, unit_dir=unit_dir, uid=0)
    assert maintenance._installed_gateway_phase("preflight", old, **kwargs).startswith("READY:")
    assert not event_file.exists()
    installed_unit = unit_dir / "main.service"
    installed_unit.write_text("untrusted")
    with pytest.raises(ValueError, match="phase_postcondition_unproven"):
        maintenance._installed_gateway_phase("preflight", old, **kwargs)
    assert not event_file.exists()
    installed_unit.unlink()
    assert maintenance._installed_gateway_phase("quiesce", old, **kwargs).startswith("READY:")
    assert event_file.read_text() == "OLD_QUIESCE"
    # Replace the installed version exactly once. The new module has no
    # old quiesce method; a cached old module has no prepare method.
    source.write_text(
        "def prepare_gateway(sha, *, root, unit_dir, uid, verify, recover_stale_login):\n"
        "    assert verify(root) == sha and recover_stale_login is True\n"
        "    (root / 'events').write_text('NEW_PREPARE')\n"
        "    return 'READY: new'\n"
    )
    manifest.write_text(target)
    with pytest.raises(ValueError, match="release_mismatch"):
        maintenance._installed_gateway_phase("prepare", old, **kwargs)
    assert event_file.read_text() == "OLD_QUIESCE"
    assert maintenance._installed_gateway_phase("prepare", target, **kwargs).startswith("READY:")
    assert event_file.read_text() == "NEW_PREPARE"


def test_main_gateway_unknown_child_outcome_is_not_retried(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    target = "a" * 40
    monkeypatch.setattr(identity, "verify_release", lambda *_: target)
    calls = []
    def timeout(cmd, **kwargs):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 180)

    with pytest.raises(ValueError, match="phase_outcome_unknown"):
        maintenance._installed_gateway_phase(
            "quiesce", target, root=tmp_path, manifest=tmp_path / "manifest",
            unit_dir=tmp_path / "units", uid=0, runner=timeout,
        )
    assert len(calls) == 1


@pytest.mark.parametrize("arguments,reason", [
    (["a" * 40, "--unexpected-switch"], "unrecognized arguments: --unexpected-switch"),
    (["a" * 40, "--staged-gitless-editor-only"], "expected one argument"),
    (["a" * 40, "--proven-one-flat-orphan-handoff"],
     "one orphan handoff requires staged Gitless operation"),
])
def test_invalid_editor_cli_reports_single_line_without_mutation(
    arguments, reason, monkeypatch, capsys,
):
    import tools.paper_maintenance as maintenance

    monkeypatch.setattr(
        maintenance, "deploy_staged_editor_only",
        lambda *_args, **_kw: pytest.fail("no deployment after invalid CLI"),
    )
    with pytest.raises(SystemExit) as exc:
        maintenance.main(arguments)
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("BLOCKED: paper_maintenance_cli:")
    assert reason in output.err
    assert "\n" not in output.err.rstrip("\n")


def test_proven_one_orphan_editor_cli_accepts_exact_arguments(
    monkeypatch, capsys,
):
    import tools.paper_maintenance as maintenance

    target = "a" * 40
    stage = "/var/tmp/bybitscanner-editor-proof"
    calls = []
    def no_side_effect(*args, **kwargs):
        calls.append((args, kwargs))
        return "BLOCKED: TEST_ONLY_NO_RUNTIME_ACTION"

    monkeypatch.setattr(maintenance, "deploy_staged_editor_only", no_side_effect)
    assert maintenance.main([
        target, "--staged-gitless-editor-only", stage,
        "--proven-one-flat-orphan-handoff",
    ]) == 2
    assert len(calls) == 1
    assert calls[0][0] == (target,)
    assert calls[0][1]["stage"] == Path(stage)
    assert calls[0][1]["proven_one_flat_orphan_handoff"] is True
    assert capsys.readouterr().out == "BLOCKED: TEST_ONLY_NO_RUNTIME_ACTION\n"


def test_one_flat_successor_requires_exact_sealed_receipts_before_unlock(
    tmp_path, monkeypatch,
):
    import json
    from tools import paper_maintenance as maintenance
    from tools.paper_stopped_approved_recovery import (
        _one_flat_record, _one_flat_snapshot,
    )

    uid = os.geteuid()
    prior, old, target = "b" * 40, "a" * 40, "c" * 40
    transactions = tmp_path / "journal"
    transactions.mkdir(mode=0o700)
    installed = tmp_path / "installed"
    installed.mkdir()
    stop_marker = transactions / (".stop-invoked-" + prior)
    stop_marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    stop_marker.chmod(0o600)
    journal = transactions / target
    journal.mkdir(mode=0o700)
    files = {
        "terminal/runtime/paper_http_server.py": "d" * 40,
        "tools/vps_release_identity.py": "e" * 40,
    }
    for name, sha in (("old.json", old), ("target.json", target)):
        metadata = journal / name
        metadata.write_text(json.dumps({"build_sha": sha, "blobs": files}))
        metadata.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)
    _one_flat_snapshot(transactions, prior, uid=uid, value={
        "backend": {"build_sha": old, "ok": True,
                    "component": "paper_backend", "mode": "paper",
                    "paper_live_safe": True, "database_identity": "x" * 64,
                    "process_instance_id": "pinned"},
        "scanner": {"mode": "SCANNER_STOPPED"},
        "autopilot": {"mode": "OFF"},
        "protection": {"healthy": True, "covered_symbols": [],
                       "armed_symbols": [], "coverage_roles": {},
                       "unhealthy_symbols": {}, "ingress": {"current_pending": 0}},
    })
    for phase in ("handoff-attempt", "backend-exited"):
        _one_flat_record(transactions, prior, phase, target, uid=uid)
    monkeypatch.setattr("tools.vps_release_identity.verify_release",
                        lambda *_args, **_kwargs: target)
    monkeypatch.setattr(maintenance, "REPO", installed)
    assert not maintenance._proven_one_flat_successor(
        transactions, prior, target, uid=uid,
        root=installed, require_ready=False,
    )
    _one_flat_record(transactions, prior, "handoff-proven", target, uid=uid)
    assert maintenance._proven_one_flat_successor(
        transactions, prior, target, uid=uid,
        root=installed, require_ready=False,
    )
    assert not maintenance._proven_prior_exceptional_completion(
        transactions, prior, root=installed, uid=uid,
    )
    ready = journal / "editor-ready"
    ready.write_bytes(target.encode("ascii"))
    ready.chmod(0o600)
    assert maintenance._proven_prior_exceptional_completion(
        transactions, prior, root=installed, uid=uid,
    )
    assert maintenance._proven_stopped_backend_handoff_to(
        transactions, target, uid=uid,
    )
    ready.write_bytes(b"corrupt-ready")
    assert not maintenance._proven_prior_exceptional_completion(
        transactions, prior, root=installed, uid=uid,
    )


def test_rejects_bad_sha_without_stop_or_mutation():
    calls = []
    assert run_maintenance("bad", stop=lambda _: calls.append("stop")) .startswith("BLOCKED:")
    assert calls == []

def test_protected_open_exposure_never_fetches_or_restarts():
    calls = []
    blocked = SimpleNamespace(ok=False, runtime_stopped=False)
    result = run_maintenance("a" * 40, stop=lambda _: blocked, runner=fake_runner(calls), readiness=lambda: True)
    assert result.startswith("BLOCKED:")
    assert all(cmd != ("sudo", "-n", "systemctl", "start", "bybitscanner-paper-start.service") for cmd in calls)


def test_safe_stop_required_even_if_result_ok():
    calls = []
    incomplete = SimpleNamespace(ok=True, runtime_stopped=False)
    result = run_maintenance("a" * 40, stop=lambda _: incomplete, runner=fake_runner(calls), readiness=lambda: True)
    assert result.startswith("BLOCKED:")
    assert not any("systemctl" in cmd or cmd[:2] == ("git", "merge") for cmd in calls)


def test_approved_target_only_after_safe_stop():
    calls = []
    stopped = SimpleNamespace(ok=True, runtime_stopped=True)
    target = "a" * 40
    result = run_maintenance(target, stop=lambda _: stopped,
        runner=fake_runner(calls), readiness=lambda: True, root=Path("/opt/BybitScanner"))
    assert result.startswith("READY:")
    assert ("git", "merge-base", "--is-ancestor", target, "origin/stable/adfb50b-forward") in calls
    assert calls[-1] == ("sudo", "-n", "systemctl", "start", "bybitscanner-paper-start.service")


def test_unit_prepare_failure_blocks_paper_start_after_safe_stop():
    calls = []
    stopped = SimpleNamespace(ok=True, runtime_stopped=True)
    failure = ("sudo", "-n", "/opt/BybitScanner/venv/bin/python",
               "-m", "tools.vps_systemd_unit_prepare")
    result = run_maintenance(
        "a" * 40, stop=lambda _: stopped,
        runner=fake_runner(calls, fail=failure), readiness=lambda: True,
        root=Path("/opt/BybitScanner"),
    )
    assert result.startswith("BLOCKED: PAPER systemd units")
    assert failure in calls
    assert not any(cmd == ("sudo", "-n", "systemctl", "start",
                           "bybitscanner-paper-start.service") for cmd in calls)


def test_unapproved_target_never_updates_or_starts():
    calls = []
    stopped = SimpleNamespace(ok=True, runtime_stopped=True)
    fail = ("git", "merge-base", "--is-ancestor", "a" * 40, "origin/stable/adfb50b-forward")
    result = run_maintenance("a" * 40, stop=lambda _: stopped,
        runner=fake_runner(calls, fail=fail), readiness=lambda: True)
    assert result.startswith("BLOCKED:")
    assert not any(cmd[:2] == ("git", "merge") or "systemctl" in cmd for cmd in calls)


def test_canonical_stop_ambiguous_result_is_never_retried_even_with_wait():
    calls = []
    attempts = []
    def stop(_scope):
        attempts.append(len(attempts))
        return SimpleNamespace(ok=False, runtime_stopped=False)
    result = run_maintenance("a" * 40, stop=stop,
        runner=fake_runner(calls), readiness=lambda: True, wait_seconds=60, poll_seconds=10,
        sleep=lambda _: (_ for _ in ()).throw(AssertionError("no retry sleep")))
    assert result.startswith("BLOCKED: canonical safe-stop unproven")
    assert len(attempts) == 1
    assert not any(cmd[:2] == ("git", "merge") or "systemctl" in cmd for cmd in calls)


def test_gitless_vps_rejected_before_stop_and_before_any_git_or_systemd(monkeypatch):
    monkeypatch.setattr(Path, "is_dir", lambda path: False if path.name == ".git" else True)
    calls = []
    result = run_maintenance(
        "a" * 40, root=Path("/opt/BybitScanner"),
        runner=lambda argv, **_: calls.append(argv),
        stop=lambda _: (_ for _ in ()).throw(AssertionError("stop must not be called")),
    )
    assert result.startswith("BLOCKED: gitless_install_requires_verified_immutable_release_switch")
    assert calls == []


def test_expired_safe_stop_leaves_code_and_service_untouched():
    calls = []
    now = [0.]
    def sleep(seconds):
        now[0] += seconds
    blocked = SimpleNamespace(ok=False, runtime_stopped=False)
    result = run_maintenance("a" * 40, stop=lambda _: blocked,
        runner=fake_runner(calls), readiness=lambda: True, wait_seconds=20, poll_seconds=10,
        clock=lambda: now[0], sleep=sleep)
    assert result.startswith("BLOCKED:")
    assert not any(cmd[:2] == ("git", "merge") or "systemctl" in cmd for cmd in calls)


def test_wrong_branch_blocks_before_safe_stop():
    calls = []
    def runner(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=0, stdout="feature/other\n" if argv == ["git", "branch", "--show-current"] else "")
    result = run_maintenance("a" * 40, runner=runner,
        stop=lambda _: (_ for _ in ()).throw(AssertionError("stop must not run")))
    assert result.startswith("BLOCKED:")
    assert not any("systemctl" in cmd for cmd in calls)


def test_resume_installed_editor_only_from_verified_stopped_release_no_stop_or_git():
    from tools.paper_maintenance import resume_installed_release
    calls = []
    probes = []
    def ready(sha, identity):
        probes.append((sha, identity))
        return len(probes) == 2
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=lambda argv, **_: (
            calls.append(tuple(argv)),
            SimpleNamespace(returncode=0)
        )[1],
        resume_proof=lambda sha, **_: "RESUME_READY: installed release verified",
        freeze_proof=lambda *_: "b" * 64,
        runtime_ready=ready,
    )
    assert result.startswith("READY:")
    assert len(probes) == 2
    assert calls == [
        ("sudo", "-n", "/opt/BybitScanner/venv/bin/python",
         "-m", "tools.vps_systemd_unit_prepare"),
        ("sudo", "-n", "systemctl", "start", "bybitscanner-paper-backend.service"),
        ("sudo", "-n", "systemctl", "start", "bybitscanner-telegram.service"),
    ]
    assert not any("paper-start" in " ".join(call) or "merge" in call for call in calls)


@pytest.mark.parametrize("stdout,expected", [
    ("READY: units\nDIAGNOSTIC_PIN_CONTINUITY=ADVANCED\n", "ADVANCED"),
    ("READY: units\nDIAGNOSTIC_PIN_CONTINUITY=BLOCKED\n", "BLOCKED"),
    ("READY: units\n", "UNPROVEN"),
    ("DIAGNOSTIC_PIN_CONTINUITY=ADVANCED\nDIAGNOSTIC_PIN_CONTINUITY=BLOCKED\n", "UNPROVEN"),
    ("DIAGNOSTIC_PIN_CONTINUITY=private-detail\n", "UNPROVEN"),
])
def test_resume_reports_diagnostic_continuity_without_gating_paper(capsys, stdout, expected):
    from tools.paper_maintenance import resume_installed_release

    calls, probes = [], []
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=0, stdout=stdout)
    def ready(*_):
        probes.append(True)
        return len(probes) == 2
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=run, resume_proof=lambda *_a, **_kw: "RESUME_READY: installed",
        freeze_proof=lambda *_: "b" * 64, runtime_ready=ready,
    )
    assert result.startswith("READY:")
    assert calls[0][-1] == "tools.vps_systemd_unit_prepare"
    assert [c[-1] for c in calls[1:]] == [
        "bybitscanner-paper-backend.service", "bybitscanner-telegram.service",
    ]
    assert capsys.readouterr().out.splitlines() == ["DIAGNOSTIC_PIN_CONTINUITY=" + expected]


def test_resume_installed_editor_only_already_ready_never_mutates():
    from tools.paper_maintenance import resume_installed_release
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=lambda *_args, **_kwargs: pytest.fail("no command"),
        resume_proof=lambda *_args, **_kwargs: pytest.fail("no stopped proof"),
        freeze_proof=lambda *_: "b" * 64,
        runtime_ready=lambda *_: True,
    )
    assert result.startswith("READY:")
    assert "no mutation" in result


def test_resume_installed_live_or_wrong_release_never_starts():
    from tools.paper_maintenance import resume_installed_release
    from tools.vps_release_resume import ResumeBlocked
    calls = []
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=lambda argv, **_: calls.append(tuple(argv)),
        resume_proof=lambda *_args, **_kwargs: (
            _ for _ in ()
        ).throw(ResumeBlocked("PAPER_unit_not_stopped")),
        freeze_proof=lambda *_: "b" * 64,
        runtime_ready=lambda *_: False,
    )
    assert result.startswith("BLOCKED: installed_release_not_stopped")
    assert not calls


def test_resume_installed_unfrozen_paper_never_attempts_start():
    from tools.paper_maintenance import resume_installed_release
    calls = []
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=lambda argv, **_: calls.append(tuple(argv)),
        freeze_proof=lambda *_: (_ for _ in ()).throw(
            ValueError("Scanner is running")
        ),
    )
    assert result.startswith("BLOCKED: editor_only_freeze_unproven")
    assert not calls


def test_resume_installed_service_failure_preserves_backend_and_never_requests_paper_auto():
    from tools.paper_maintenance import resume_installed_release
    calls = []
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=1 if "bybitscanner-telegram.service" in argv else 0)
    result = resume_installed_release(
        "a" * 40, root=Path("/opt/BybitScanner"), env_file=None,
        runner=run,
        resume_proof=lambda *_args, **_kwargs: "RESUME_READY: installed",
        freeze_proof=lambda *_: "b" * 64,
        runtime_ready=lambda *_: False,
    )
    assert result.startswith("BLOCKED: telegram_start_failed_or_unknown")
    assert len(calls) == 3
    assert not any("bybitscanner-paper-start.service" in c for c in calls)


def test_partial_editor_resume_only_starts_absent_telegram(monkeypatch, tmp_path):
    from tools.paper_maintenance import resume_installed_release
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as identity
    import tools.vps_release_resume as resume
    import tools.legacy_runtime_process as legacy

    root = tmp_path / "release"
    original = root / "deploy/systemd/bybitscanner-telegram.service"
    original.parent.mkdir(parents=True)
    original.write_text("[Service]\nExecStart=/bin/true\n")
    units = tmp_path / "systemd"
    units.mkdir()
    (units / original.name).write_bytes(original.read_bytes())
    monkeypatch.setattr(resume, "UNIT_DIR", units)
    monkeypatch.setattr(resume, "_systemd_state",
                        lambda unit: {"ActiveState": "inactive", "MainPID": "0"})
    monkeypatch.setattr(identity, "verify_release", lambda path: "a" * 40)
    monkeypatch.setattr(legacy, "probe_listener_pids", lambda host, port: ())
    monkeypatch.setattr(maintenance, "_editor_backend_ready",
                        lambda target, db_identity: True)
    calls = []
    monkeypatch.setattr(maintenance, "_editor_telegram_ready",
                        lambda identity: len(calls) != 0)
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=0)
    result = resume_installed_release(
        "a" * 40, root=root, env_file=None, runner=run,
        freeze_proof=lambda *_: "b" * 64,
    )
    assert result.startswith("READY: Telegram recovered")
    assert calls == [
        ("sudo", "-n", "systemctl", "start", "bybitscanner-telegram.service"),
    ]


def test_partial_editor_resume_blocked_if_telegram_port_still_owned(monkeypatch, tmp_path):
    from tools.paper_maintenance import resume_installed_release
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as identity
    import tools.vps_release_resume as resume
    import tools.legacy_runtime_process as legacy

    root = tmp_path / "release"
    original = root / "deploy/systemd/bybitscanner-telegram.service"
    original.parent.mkdir(parents=True)
    original.write_text("[Service]\nExecStart=/bin/true\n")
    units = tmp_path / "systemd"
    units.mkdir()
    (units / original.name).write_bytes(original.read_bytes())
    monkeypatch.setattr(resume, "UNIT_DIR", units)
    monkeypatch.setattr(resume, "_systemd_state",
                        lambda unit: {"ActiveState": "inactive", "MainPID": "0"})
    monkeypatch.setattr(identity, "verify_release", lambda path: "a" * 40)
    monkeypatch.setattr(legacy, "probe_listener_pids", lambda host, port: (-1,))
    monkeypatch.setattr(maintenance, "_editor_backend_ready", lambda *args: True)
    monkeypatch.setattr(maintenance, "_editor_telegram_ready", lambda *_: False)
    calls = []
    result = resume_installed_release(
        "a" * 40, root=root, env_file=None,
        runner=lambda argv, **_: calls.append(argv),
        freeze_proof=lambda *_: "b" * 64,
    )
    assert result.startswith("BLOCKED: Telegram_owner_or_release_not_proven")
    assert not calls



def test_partial_editor_resume_rejects_active_telegram_unit_without_restarting(monkeypatch, tmp_path):
    from tools.paper_maintenance import resume_installed_release
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as identity
    import tools.vps_release_resume as resume
    import tools.legacy_runtime_process as legacy

    root = tmp_path / "release"
    source = root / "deploy/systemd/bybitscanner-telegram.service"
    source.parent.mkdir(parents=True)
    source.write_text("[Service]\\nExecStart=/bin/true\\n")
    units = tmp_path / "systemd"
    units.mkdir()
    (units / source.name).write_bytes(source.read_bytes())
    monkeypatch.setattr(resume, "UNIT_DIR", units)
    monkeypatch.setattr(resume, "_systemd_state",
                        lambda _: {"ActiveState": "active", "MainPID": "1234"})
    monkeypatch.setattr(identity, "verify_release", lambda _: "a" * 40)
    monkeypatch.setattr(legacy, "probe_listener_pids", lambda *_: ())
    monkeypatch.setattr(maintenance, "_editor_backend_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_editor_telegram_ready", lambda *_: False)
    calls = []
    result = resume_installed_release(
        "a" * 40, root=root, env_file=None,
        runner=lambda argv, **_: calls.append(tuple(argv)),
        freeze_proof=lambda *_: "b" * 64,
    )
    assert result.startswith(
        "BLOCKED: Telegram_running_not_ready:worker_active_health_unproven"
    )
    assert not calls


def test_staged_gitless_editor_executes_one_stop_then_install_and_resume(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    steps = []
    stopped = SimpleNamespace(ok=True, runtime_stopped=True)
    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root, env_file=None,
        preflight=lambda *_args, **_kw: steps.append("preflight"),
        stop=lambda scope: (steps.append("stop"), stopped)[1],
        installer=lambda *_args, **kw: (
            steps.append(("install", kw["stopped_proof"] is stopped)),
            "INSTALLED_STOPPED: exact"
        )[1],
        resume=lambda *_args, **_kw: (steps.append("resume"), "READY: EDITOR_ONLY")[1],
        transactions=tmp_path / "transactions", trusted_uid=os.geteuid(),
    )
    assert result == "READY: EDITOR_ONLY"
    assert steps == ["preflight", "stop", ("install", True), "resume"]


def test_one_proven_flat_orphan_uses_existing_stop_and_only_opted_callback(
    monkeypatch, tmp_path,
):
    import tools.stop_robot_runtime as stop_runtime
    import tools.vps_release_identity as release
    from tools.paper_maintenance import deploy_staged_editor_only

    target, old = "a" * 40, "b" * 40
    root, stage = tmp_path / "installed", tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_args: old)
    calls = []
    sentinel = lambda: "INTERRUPT_EXIT_OBSERVED: backend exit; restart not performed"
    def builder(env, previous_sha):
        assert previous_sha == old
        calls.append("build-one-proven-orphan")
        return sentinel
    class Runtime:
        def __init__(self, **kw):
            assert kw["dual_orphan_handoff"] is None
            assert kw["proven_one_flat_orphan_handoff"] is sentinel
            calls.append("existing-stop-controller")
        def run(self, scope, *, before_mutation):
            assert scope == "all"
            assert before_mutation() is True
            calls.append("stop")
            return SimpleNamespace(ok=True, runtime_stopped=True)

    monkeypatch.setattr(stop_runtime, "build_proven_one_flat_orphan_handoff", builder)
    monkeypatch.setattr("tools.paper_maintenance.RuntimeShutdown", Runtime)
    result = deploy_staged_editor_only(
        target, stage=stage, root=root,
        proven_one_flat_orphan_handoff=True,
        preflight=lambda *_args, **kw: calls.append("preflight"),
        installer=lambda *_args, **kw: (
            calls.append("install"), "INSTALLED_STOPPED: exact"
        )[1],
        resume=lambda *_args, **kw: (
            calls.append("resume"), "READY: EDITOR_ONLY"
        )[1],
        transactions=tmp_path/"journal", trusted_uid=os.geteuid(),
    )
    assert result == "READY: EDITOR_ONLY"
    assert calls == [
        "preflight","build-one-proven-orphan","existing-stop-controller",
        "stop","install","resume",
    ]


def test_competing_one_orphan_and_legacy_opt_ins_do_not_attempt_stop(tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    root,stage = tmp_path / "installed",tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    assert deploy_staged_editor_only(
        "a"*40, stage=stage, root=root,
        dual_orphan_handoff=True, proven_one_flat_orphan_handoff=True,
    ) == "BLOCKED: competing_exceptional_handoff_options"


def test_staged_gitless_editor_rejected_stop_never_installs(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    steps = []
    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root,
        preflight=lambda *_args, **_kw: steps.append("preflight"),
        stop=lambda scope: (
            steps.append("stop"),
            SimpleNamespace(
                ok=False, runtime_stopped=False,
                message="STOP BLOCKED: PAPER backend refused shutdown: active APPROVED",
            )
        )[1],
        installer=lambda *_args, **_kw: pytest.fail("no install after refused stop"),
        resume=lambda *_args, **_kw: pytest.fail("no resume after refused stop"),
        transactions=tmp_path / "transactions", trusted_uid=os.geteuid(),
    )
    assert result.startswith("BLOCKED: canonical_safe_stop_unproven")
    assert "PAPER backend refused shutdown: active APPROVED" in result
    assert result.endswith("; no retry, no deployment")
    assert steps == ["preflight", "stop"]



def test_known_paused_drain_is_sealed_waits_for_flat_and_resumes_once(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release
    from tools.stop_robot_runtime import ShutdownResult, SafeStopError

    target, old = "a" * 40, "b" * 40
    root, stage, transactions = (
        tmp_path / "installed", tmp_path / "stage", tmp_path / "transactions"
    )
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_k: old)
    actions = []
    closed = False

    class Owner:
        def __init__(self, **kwargs):
            actions.append("observe")
        def require_known_natural_drain_ready(self, expected_build_sha):
            assert expected_build_sha == old
            actions.append("read-only-gate")
            if not closed:
                raise SafeStopError("three protected positions remain")
        def continue_known_natural_drain(self, expected_build_sha):
            assert expected_build_sha == old
            actions.append("remaining-phases-only")
            return ShutdownResult("all", True, "Runtime STOPPED", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    original = ShutdownResult(
        "all", False, maintenance._NATURAL_DRAIN_REFUSAL,
        ("autopilot:off", "scanner:stop", "robot:pause"),
    )
    def original_stop(_scope):
        actions.append("canonical-stop")
        return original
    def installer(*_a, **kw):
        actions.append("install")
        assert kw["stopped_proof"].runtime_stopped is True
        return "INSTALLED_STOPPED: exact"

    kwargs = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: actions.append("preflight"),
        stop=original_stop,
        installer=installer,
        resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
    )
    first = maintenance.deploy_staged_editor_only(target, **kwargs)
    assert first.startswith("BLOCKED: canonical_safe_stop_unproven:")
    assert maintenance._known_drain_receipt(
        transactions, target, old, phase="deferred", uid=os.geteuid()
    )
    assert not (transactions / (".stop-confirmed-" + target)).exists()
    assert actions.count("canonical-stop") == 1
    assert "install" not in actions

    waiting = maintenance.deploy_staged_editor_only(target, **kwargs)
    assert waiting.startswith("BLOCKED: known_natural_drain_not_quiescent")
    assert actions.count("canonical-stop") == 1
    assert not maintenance._known_drain_receipt(
        transactions, target, old, phase="continuation-invoked", uid=os.geteuid()
    )

    closed = True
    ready = maintenance.deploy_staged_editor_only(target, **kwargs)
    assert ready == "READY: EDITOR_ONLY"
    assert actions.count("canonical-stop") == 1
    assert actions.count("remaining-phases-only") == 1
    assert actions.count("install") == 1
    assert maintenance._known_drain_receipt(
        transactions, target, old, phase="continuation-invoked", uid=os.geteuid()
    )
    assert maintenance._known_drain_receipt(
        transactions, target, old, phase="completed", uid=os.geteuid()
    )
    # Completion is independent of the failed original canonical STOP;
    # an interrupted immutable installer may reattest stopped state from
    # the sealed continuation proof without any Robot/Backend STOP replay.
    assert not (transactions / (".stop-confirmed-" + target)).exists()
    again = maintenance.deploy_staged_editor_only(target, **kwargs)
    assert again == "READY: EDITOR_ONLY"
    assert actions.count("canonical-stop") == 1
    assert actions.count("remaining-phases-only") == 1
    assert actions.count("install") == 2


def test_known_drain_continuation_unknown_outcome_is_never_retried(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release
    from tools.stop_robot_runtime import ShutdownResult

    target, old = "a" * 40, "b" * 40
    root, stage, journal = (
        tmp_path / "installed", tmp_path / "stage", tmp_path / "journal"
    )
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: old)
    called = []

    class Owner:
        def __init__(self, **_kwargs):
            pass
        def require_known_natural_drain_ready(self, expected_build_sha):
            assert expected_build_sha == old
        def continue_known_natural_drain(self, expected_build_sha):
            assert expected_build_sha == old
            called.append("continuation")
            raise OSError("response lost after possible Backend shutdown")

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    def stop(_scope):
        called.append("canonical")
        return ShutdownResult(
            "all", False, maintenance._NATURAL_DRAIN_REFUSAL,
            ("scanner:stop", "robot:pause"),
        )
    options = dict(
        stage=stage, root=root, transactions=journal,
        trusted_uid=os.geteuid(), preflight=lambda *_a, **_kw: None,
        stop=stop, installer=lambda *_a, **_kw: pytest.fail("never install"),
        resume=lambda *_a, **_kw: pytest.fail("never resume"),
    )
    assert maintenance.deploy_staged_editor_only(
        target, **options
    ).startswith("BLOCKED: canonical_safe_stop_unproven:")
    first = maintenance.deploy_staged_editor_only(target, **options)
    assert first.startswith("BLOCKED: known_natural_drain_continuation_unknown")
    assert maintenance._known_drain_receipt(
        journal, target, old, phase="continuation-invoked", uid=os.geteuid()
    )
    assert not maintenance._known_drain_receipt(
        journal, target, old, phase="completed", uid=os.geteuid()
    )
    second = maintenance.deploy_staged_editor_only(target, **options)
    assert second == "BLOCKED: known_natural_drain_continuation_already_invoked; no retry"
    assert called == ["canonical", "continuation"]


def test_known_drain_receipt_invalid_shape_cannot_resume(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release
    from tools.stop_robot_runtime import ShutdownResult

    target, old = "a" * 40, "b" * 40
    root, stage, transactions = (
        tmp_path / "installed", tmp_path / "stage", tmp_path / "transactions"
    )
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: old)
    steps = []

    result = maintenance.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: None,
        stop=lambda _scope: ShutdownResult(
            "all", False, maintenance._NATURAL_DRAIN_REFUSAL,
            ("backend:shutdown",),
        ),
        installer=lambda *_a, **_kw: pytest.fail("no install"),
    )
    assert result.startswith("BLOCKED: canonical_safe_stop_unproven")
    assert not maintenance._known_drain_receipt(
        transactions, target, old, phase="deferred", uid=os.geteuid()
    )

    marker = maintenance._known_drain_path(transactions, target, "deferred")
    marker.symlink_to(tmp_path / "untrusted")
    result = maintenance.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: None,
        stop=lambda _scope: pytest.fail("no STOP replay"),
        installer=lambda *_a, **_kw: pytest.fail("no install"),
    )
    assert result.startswith("BLOCKED:")
    assert not (transactions / (".stop-confirmed-" + target)).exists()


def test_staged_gitless_unknown_stop_never_replayed_without_install_journal(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    target = "a" * 40
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    calls = []
    def stop(_scope):
        calls.append("stop")
        raise OSError("stop outcome lost after dispatch")
    def blocked_installer(*_args, **_kwargs):
        pytest.fail("never install without successful STOP receipt")
    kwargs = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kwargs: None,
        stop=stop, installer=blocked_installer,
        resume=lambda *_args, **_kwargs: pytest.fail("must not resume"),
    )
    first = deploy_staged_editor_only(target, **kwargs)
    assert first.startswith("BLOCKED:")
    assert calls == ["stop"]
    assert (transactions / (".stop-invoked-" + target)).is_file()
    second = deploy_staged_editor_only(target, **kwargs)
    assert second.startswith("BLOCKED: prior_STOP_outcome_unproven_without_install_journal")
    assert calls == ["stop"]
    assert not (transactions / target).exists()



def test_staged_gitless_confirmed_stop_crash_window_resumes_without_stop(
    monkeypatch, tmp_path,
):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    target = "a" * 40
    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    transactions = tmp_path / "transactions"
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    events = []
    fail = [True]

    def stop(scope):
        events.append(("stop", scope))
        return SimpleNamespace(ok=True, runtime_stopped=True)

    def install(_sha, **kwargs):
        events.append(("install", kwargs["stopped_proof"].runtime_stopped))
        if fail[0]:
            raise OSError("crash before journal creation")
        return "INSTALLED_STOPPED: verified"

    def preflight(*_args, **_kw):
        events.append(("preflight", True))

    args = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=preflight,
        stop=stop, installer=install,
        resume=lambda *_args, **_kw: "READY: EDITOR_ONLY",
    )
    assert deploy_staged_editor_only(target, **args).startswith(
        "BLOCKED: Gitless_switch_unproven:OSError"
    )
    assert (transactions / (".stop-confirmed-" + target)).is_file()
    assert not (transactions / target).exists()
    fail[0] = False
    assert deploy_staged_editor_only(target, **args) == "READY: EDITOR_ONLY"
    assert events == [
        ("preflight", True), ("stop", "all"), ("install", True),
        ("preflight", True), ("install", True),
    ]


def test_staged_gitless_old_sha_change_blocks_stop_receipt_reuse(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    transactions = tmp_path / "transactions"
    root.mkdir()
    stage.mkdir()
    old = ["b" * 40]
    monkeypatch.setattr(release, "verify_release", lambda *_: old[0])
    events = []

    def stop(_scope):
        events.append("stop")
        return SimpleNamespace(ok=True, runtime_stopped=True)

    def install(*_args, **_kw):
        events.append("install")
        raise OSError("crash before journal")

    args = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kw: None,
        stop=stop, installer=install,
    )
    assert deploy_staged_editor_only("a" * 40, **args).startswith("BLOCKED:")
    old[0] = "c" * 40
    assert "stop_completed_receipt_mismatch" in deploy_staged_editor_only(
        "a" * 40, **args
    )
    assert events == ["stop", "install"]


def test_staged_gitless_corrupted_stop_confirmation_blocks_without_mutation(
    monkeypatch, tmp_path,
):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    transactions = tmp_path / "transactions"
    root.mkdir()
    stage.mkdir()
    transactions.mkdir(mode=0o700)
    target = "a" * 40
    (transactions / (".stop-invoked-" + target)).write_bytes(
        b"STOP_INVOKED; not install authorization\\n"
    )
    (transactions / (".stop-confirmed-" + target)).write_text("tampered")
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: pytest.fail("no preflight for corrupt receipt"),
        stop=lambda *_a: pytest.fail("no STOP replay"),
        installer=lambda *_a, **_kw: pytest.fail("no install"),
    )
    assert "stop_completed_receipt_mismatch" in result


def test_staged_gitless_unwritten_stop_confirmation_never_authorizes_install(
    monkeypatch, tmp_path,
):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    transactions = tmp_path / "transactions"
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    actual = maintenance._confirmed_stop_receipt
    def failed_record(*args, **kwargs):
        if kwargs.get("record"):
            raise OSError("write failed")
        return actual(*args, **kwargs)
    monkeypatch.setattr(maintenance, "_confirmed_stop_receipt", failed_record)
    calls = []
    kwargs = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_a, **_kw: None,
        stop=lambda *_: (calls.append("stop"),
                         SimpleNamespace(ok=True, runtime_stopped=True))[1],
        installer=lambda *_a, **_kw: pytest.fail("no install"),
    )
    assert deploy_staged_editor_only("a" * 40, **kwargs).startswith("BLOCKED:")
    assert deploy_staged_editor_only("a" * 40, **kwargs).startswith(
        "BLOCKED: prior_STOP_outcome_unproven_without_install_journal"
    )
    assert calls == ["stop"]


def test_staged_gitless_rejects_symlink_release_lock_before_stop(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    other = tmp_path / "owner-file"
    other.write_text("preserve")
    (transactions / ".release.lock").symlink_to(other)
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_args, **_kw: None,
        stop=lambda *_: pytest.fail("no STOP with untrusted lock"),
        installer=lambda *_args, **_kw: pytest.fail("no installation"),
    )
    assert result.startswith("BLOCKED: Gitless_switch_unproven")
    assert other.read_text() == "preserve"
    assert not (transactions / (".stop-invoked-" + "a" * 40)).exists()


def test_staged_gitless_unknown_stop_exception_is_bounded_and_not_replayed(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    calls = []
    def stop(_scope):
        calls.append("stop")
        raise RuntimeError("owner transport failed after dispatch")
    kwargs = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kw: None,
        stop=stop,
        installer=lambda *_args, **_kw: pytest.fail("no install on unknown stop"),
        resume=lambda *_args, **_kw: pytest.fail("no resume"),
    )
    first = deploy_staged_editor_only("a" * 40, **kwargs)
    assert first.startswith("BLOCKED: canonical_safe_stop_outcome_unknown:RuntimeError")
    second = deploy_staged_editor_only("a" * 40, **kwargs)
    assert second.startswith("BLOCKED: prior_STOP_outcome_unproven_without_install_journal")
    assert calls == ["stop"]
    assert not (transactions / ("a" * 40)).exists()


def test_staged_gitless_different_target_cannot_replay_unresolved_stop(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    monkeypatch.setattr(release, "verify_release", lambda *_: "c" * 40)
    calls = []
    def stop(_scope):
        calls.append("stop")
        raise OSError("unknown stop outcome")
    args = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kw: None,
        stop=stop,
        installer=lambda *_args, **_kw: pytest.fail("no installer"),
        resume=lambda *_args, **_kw: pytest.fail("no resume"),
    )
    assert deploy_staged_editor_only("a" * 40, **args).startswith("BLOCKED:")
    result = deploy_staged_editor_only("b" * 40, **args)
    assert result.startswith("BLOCKED: prior_STOP_outcome_unproven_without_install_journal")
    assert calls == ["stop"]



@pytest.mark.parametrize("opted", [False, True])
def test_monolith_routes_only_opted_single_prior_stop_to_existing_recovery(
    monkeypatch, tmp_path, opted,
):
    import tools.paper_stopped_approved_recovery as recovery
    import tools.vps_release_identity as release
    from tools.paper_maintenance import deploy_staged_editor_only

    root, stage, journal = (tmp_path / part for part in
                            ("installed", "stage", "transactions"))
    for path in (root, stage, journal):
        path.mkdir()
    target, previous, old = "a" * 40, "b" * 40, "c" * 40
    marker = journal / (".stop-invoked-" + previous)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    monkeypatch.setattr(release, "verify_release", lambda *_: old)
    calls = []

    def selected(**kwargs):
        calls.append(("recovery", kwargs["prior_stop"], kwargs["expected_old_sha"]))
        assert kwargs["target"] == target
        assert kwargs["transactions"] == journal
        return "READY: EDITOR_ONLY"

    monkeypatch.setattr(recovery, "recover_one_flat_after_failed_stop", selected)
    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=journal,
        trusted_uid=os.geteuid(), proven_one_flat_orphan_handoff=opted,
        preflight=lambda *_args, **_kw: pytest.fail("old STOP means no new preflight/STOP"),
        stop=None,
        installer=lambda *_args, **_kw: pytest.fail("no generic install"),
        resume=lambda *_args, **_kw: pytest.fail("no generic resume"),
    )
    if opted:
        assert result == "READY: EDITOR_ONLY"
        assert calls == [("recovery", previous, old)]
    else:
        assert result.startswith("BLOCKED: prior_STOP_outcome_unproven")
        assert calls == []


@pytest.mark.parametrize("extra_marker,same_target,override_stop", [
    (True, False, False),
    (False, True, False),
    (False, False, True),
])
def test_auto_recovery_never_replays_ambiguous_or_unauthorized_stop(
    monkeypatch, tmp_path, extra_marker, same_target, override_stop,
):
    import tools.paper_stopped_approved_recovery as recovery
    import tools.vps_release_identity as release
    from tools.paper_maintenance import deploy_staged_editor_only

    root, stage, journal = (tmp_path / part for part in
                            ("installed", "stage", "transactions"))
    for path in (root, stage, journal):
        path.mkdir()
    target, old = "a" * 40, "c" * 40
    prior = target if same_target else "b" * 40
    for sha in ((prior, "d" * 40) if extra_marker else (prior,)):
        marker = journal / (".stop-invoked-" + sha)
        marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
        marker.chmod(0o600)
    monkeypatch.setattr(release, "verify_release", lambda *_: old)
    monkeypatch.setattr(
        recovery, "recover_one_flat_after_failed_stop",
        lambda **kw: pytest.fail("ambiguous STOP cannot use recovery"),
    )
    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=journal,
        trusted_uid=os.geteuid(), proven_one_flat_orphan_handoff=True,
        preflight=lambda *_args, **_kw: pytest.fail("no new action"),
        stop=(lambda scope: pytest.fail("no STOP replay")) if override_stop else None,
        installer=lambda *_args, **_kw: pytest.fail("no installation"),
        resume=lambda *_args, **_kw: pytest.fail("no resume"),
    )
    assert result.startswith("BLOCKED:")
    if same_target:
        # Existing same-target STOP receipt validation retains its precise
        # missing-receipt diagnosis. No automatic exceptional route.
        assert "untrusted_stop_receipt_directory" in result
    else:
        assert "prior_STOP_outcome_unproven" in result


def test_auto_route_preserves_unknown_handoff_result_without_stop_retry(
    monkeypatch, tmp_path,
):
    import tools.paper_stopped_approved_recovery as recovery
    import tools.vps_release_identity as release
    from tools.paper_maintenance import deploy_staged_editor_only

    root, stage, journal = (tmp_path / part for part in
                            ("installed", "stage", "transactions"))
    for path in (root, stage, journal):
        path.mkdir()
    marker = journal / (".stop-invoked-" + "b" * 40)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    monkeypatch.setattr(release, "verify_release", lambda *_: "c" * 40)
    calls = []

    def blocked(**kwargs):
        calls.append("existing-recovery-only")
        raise recovery.PartialStopBlocked("backend_signal_outcome_unknown_no_retry")

    monkeypatch.setattr(recovery, "recover_one_flat_after_failed_stop", blocked)
    kwargs = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        proven_one_flat_orphan_handoff=True,
        installer=lambda *_args, **_kw: pytest.fail("no install"),
    )
    first = deploy_staged_editor_only("a" * 40, **kwargs)
    assert "backend_signal_outcome_unknown_no_retry" in first
    # Routing may observe the same protected marker again, but the existing
    # recovery rejects the prior signal. No canonical STOP is dispatched.
    assert calls == ["existing-recovery-only"]

def _proven_exceptional_prior_stop(monkeypatch, tmp_path):
    """Old STOP 094d was superseded by an immutable, separately proven handoff."""
    import json
    import tools.paper_interrupted_stop_recovery as recovery
    import tools.vps_release_identity as release

    installed = "4090641514b8f558a0054fd577b2750b944fd8d6"
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    journal = transactions / installed
    journal.mkdir(mode=0o700)
    blobs = {
        "terminal/runtime/paper_http_server.py": "c" * 40,
        "tools/vps_release_identity.py": "d" * 40,
    }
    for name, sha in (("old.json", recovery.OLD_BACKEND),
                      ("target.json", installed)):
        entry = journal / name
        entry.write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
        entry.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)
    original = transactions / (".stop-invoked-" + recovery.PRIOR_TARGET)
    original.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    original.chmod(0o600)
    chatops = transactions / (".chatops-invoked-" + recovery.PRIOR_TARGET)
    chatops.write_text(recovery.PRIOR_TARGET + "\n")
    chatops.chmod(0o600)
    for phase in ("handoff-attempt", "backend-exited", "handoff-proven"):
        receipt = transactions / (
            recovery.MARKER_PREFIX + phase + "-" + recovery.PRIOR_TARGET
        )
        receipt.write_text(installed + "\n")
        receipt.chmod(0o600)
    monkeypatch.setattr(release, "verify_release", lambda *_args: installed)
    return root, stage, transactions, original, installed


def test_proven_exceptional_old_stop_allows_new_target_without_replay(
    monkeypatch, tmp_path,
):
    from tools.paper_maintenance import deploy_staged_editor_only

    root, stage, transactions, old_stop, installed = (
        _proven_exceptional_prior_stop(monkeypatch, tmp_path)
    )
    target = "a" * 40
    stops = []

    def install(sha, **_kwargs):
        (transactions / sha).mkdir(mode=0o700)
        return "INSTALLED_STOPPED: exact"

    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_args, **_kwargs: None,
        stop=lambda scope: (stops.append(scope),
                            SimpleNamespace(ok=True, runtime_stopped=True))[1],
        installer=install,
        resume=lambda *_args, **_kwargs: "READY: EDITOR_ONLY",
    )
    assert result == "READY: EDITOR_ONLY"
    assert stops == ["all"]  # One new STOP, never replay the old one.
    assert old_stop.read_bytes() == b"STOP_INVOKED; not install authorization\\n"
    assert (transactions / installed / "editor-ready").exists() is False
    assert (transactions / target / "editor-ready").read_bytes() == target.encode()


@pytest.mark.parametrize("damage", [
    "missing_handoff", "invalid_editor_ready", "wrong_installed_release",
    "missing_backend_exit",
])
def test_unproven_exceptional_old_stop_still_blocks_new_stop(
    monkeypatch, tmp_path, damage,
):
    import tools.paper_interrupted_stop_recovery as recovery
    import tools.vps_release_identity as release
    from tools.paper_maintenance import deploy_staged_editor_only

    root, stage, transactions, old_stop, installed = (
        _proven_exceptional_prior_stop(monkeypatch, tmp_path)
    )
    if damage == "missing_handoff":
        (transactions / (
            recovery.MARKER_PREFIX + "handoff-proven-" + recovery.PRIOR_TARGET
        )).unlink()
    elif damage == "missing_backend_exit":
        (transactions / (
            recovery.MARKER_PREFIX + "backend-exited-" + recovery.PRIOR_TARGET
        )).unlink()
    elif damage == "invalid_editor_ready":
        (transactions / installed / "editor-ready").write_bytes(b"bad")
    elif damage == "wrong_installed_release":
        monkeypatch.setattr(release, "verify_release", lambda *_: "e" * 40)

    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_args, **_kwargs: pytest.fail("preflight after bad proof"),
        stop=lambda *_args: pytest.fail("new STOP must remain blocked"),
        installer=lambda *_args, **_kwargs: pytest.fail("no install"),
    )
    assert result.startswith(
        "BLOCKED: prior_STOP_outcome_unproven_without_install_journal"
    )
    assert old_stop.is_file()
    assert not (transactions / (".stop-invoked-" + "a" * 40)).exists()


def test_staged_gitless_completed_release_allows_later_target_without_stop_replay(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    old = "a" * 40
    new = "b" * 40
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    current = ["c" * 40]
    monkeypatch.setattr(release, "verify_release", lambda *_: current[0])
    calls = []

    def install(target, **_kw):
        (transactions / target).mkdir(mode=0o700, exist_ok=True)
        return "INSTALLED_STOPPED: exact"

    def resume(target, **_kw):
        current[0] = target
        return "READY: EDITOR_ONLY"

    def stop(_scope):
        calls.append("stop")
        return SimpleNamespace(ok=True, runtime_stopped=True)

    args = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kw: None,
        stop=stop, installer=install, resume=resume,
    )
    assert deploy_staged_editor_only(old, **args) == "READY: EDITOR_ONLY"
    assert (transactions / old / "editor-ready").read_bytes() == old.encode()
    assert deploy_staged_editor_only(new, **args) == "READY: EDITOR_ONLY"
    assert calls == ["stop", "stop"]
    assert (transactions / new / "editor-ready").read_bytes() == new.encode()


def test_staged_gitless_failed_resume_never_marks_prior_release_complete(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    monkeypatch.setattr(release, "verify_release", lambda *_: "c" * 40)
    calls = []

    def stop(_scope):
        calls.append("stop")
        return SimpleNamespace(ok=True, runtime_stopped=True)

    def install(target, **_kw):
        (transactions / target).mkdir(mode=0o700, exist_ok=True)
        return "INSTALLED_STOPPED: exact"

    args = dict(
        stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kw: None,
        stop=stop, installer=install,
        resume=lambda *_args, **_kw: "BLOCKED: editor_postconditions_unproven",
    )
    assert deploy_staged_editor_only("a" * 40, **args).startswith("BLOCKED:")
    assert not (transactions / ("a" * 40) / "editor-ready").exists()
    assert deploy_staged_editor_only("b" * 40, **args).startswith("BLOCKED:")
    assert calls == ["stop"]


def test_staged_gitless_corrupt_completed_receipt_blocks_next_stop(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    previous = "a" * 40
    intent = transactions / (".stop-invoked-" + previous)
    intent.write_bytes(b"STOP_INVOKED")
    intent.chmod(0o600)
    prior_journal = transactions / previous
    prior_journal.mkdir(mode=0o700)
    (prior_journal / "editor-ready").write_bytes(b"wrong-target")
    monkeypatch.setattr(release, "verify_release", lambda *_: "c" * 40)
    result = deploy_staged_editor_only(
        "b" * 40, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kwargs: None,
        stop=lambda *_: pytest.fail("corrupt receipt must not authorize STOP"),
        installer=lambda *_args, **_kwargs: pytest.fail("no install"),
    )
    assert result.startswith("BLOCKED: Gitless_switch_unproven:ActivationBlocked:")
    assert "completed_release_receipt_mismatch" in result
    assert not (transactions / (".stop-invoked-" + "b" * 40)).exists()


def test_staged_gitless_other_target_pending_transaction_blocks_new_stop(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    previous = "a" * 40
    (transactions / (".stop-invoked-" + previous)).write_text("STOP_INVOKED")
    (transactions / previous).mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "c" * 40)
    result = deploy_staged_editor_only(
        "b" * 40, stage=stage, root=root, transactions=transactions,
        trusted_uid=os.geteuid(), preflight=lambda *_args, **_kwargs: None,
        stop=lambda *_: pytest.fail("do not stop when another release owns transaction"),
        installer=lambda *_args, **_kw: pytest.fail("do not install"),
    )
    assert result.startswith("BLOCKED:")
    assert not (transactions / (".stop-invoked-" + "b" * 40)).exists()


def test_staged_gitless_editor_recovery_of_partial_install_never_replays_stop(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    from tools.vps_release_identity import ReleaseIdentityBlocked
    import tools.vps_release_identity as release
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    (transactions / ("a" * 40)).mkdir(parents=True)
    monkeypatch.setattr(
        release, "verify_release",
        lambda *_: (_ for _ in ()).throw(ReleaseIdentityBlocked("partial copy")),
    )
    steps = []
    result = deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root, transactions=transactions,
        stop=lambda *_: pytest.fail("a partial-install resume cannot stop again"),
        preflight=lambda *_args, **_kw: pytest.fail("old files may be partially copied"),
        installer=lambda *_args, **kw: (
            steps.append(("resumed_install", kw["stopped_proof"] is None)),
            "INSTALLED_STOPPED: exact"
        )[1],
        resume=lambda *_args, **_kw: (steps.append("editor"), "READY: EDITOR_ONLY")[1],
    )
    assert result == "READY: EDITOR_ONLY"
    assert steps == [("resumed_install", True), "editor"]


def test_staged_gitless_editor_existing_target_only_resumes(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_: "a" * 40)
    assert deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root,
        preflight=lambda *_args, **_kw: pytest.fail("no preflight after install"),
        stop=lambda *_: pytest.fail("no repeated stop"),
        installer=lambda *_args, **_kw: pytest.fail("no repeated install"),
        resume=lambda *_args, **_kw: "READY: existing install",
    ) == "READY: existing install"


def test_staged_gitless_manifest_committed_but_units_incomplete_replays_only_install(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    target = "a" * 40
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    (transactions / target).mkdir(parents=True)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    steps = []
    def resume(*_args, **_kw):
        steps.append("resume")
        return ("BLOCKED: installed_unit_mismatch" if steps.count("resume") == 1
                else "READY: EDITOR_ONLY")
    result = deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        preflight=lambda *_args, **_kw: pytest.fail("no preflight replay"),
        stop=lambda *_: pytest.fail("no STOP replay"),
        installer=lambda *_args, **kw: (
            steps.append(("install", kw["stopped_proof"] is None)),
            "INSTALLED_STOPPED: recovered"
        )[1],
        resume=resume,
    )
    assert result == "READY: EDITOR_ONLY"
    assert steps == ["resume", ("install", True), "resume"]


def test_staged_gitless_manifest_committed_and_ready_never_reopens_journal(monkeypatch, tmp_path):
    from tools.paper_maintenance import deploy_staged_editor_only
    import tools.vps_release_identity as release

    target = "a" * 40
    root = tmp_path / "installed"
    root.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    transactions = tmp_path / "transactions"
    (transactions / target).mkdir(parents=True)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    assert deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        stop=lambda *_: pytest.fail("no STOP after already-ready"),
        installer=lambda *_args, **_kw: pytest.fail("no installer against live units"),
        resume=lambda *_args, **_kw: "READY: already installed and running",
    ) == "READY: already installed and running"


def test_standalone_gitless_editor_resume_records_completion_only_after_ready(monkeypatch):
    import tools.paper_maintenance as maintenance

    target = "a" * 40
    calls = []
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: "READY: EDITOR_ONLY")
    monkeypatch.setattr(maintenance, "_complete_stop_intent",
                        lambda *args, **kw: calls.append((args, kw)))
    assert maintenance.main([target, "--resume-installed-editor-only"]) == 0
    assert len(calls) == 1
    assert calls[0][0][1] == target
    assert calls[0][1] == {"uid": 0}

    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: "BLOCKED: editor_not_ready")
    assert maintenance.main([target, "--resume-installed-editor-only"]) == 2
    assert len(calls) == 1


def test_standalone_gitless_editor_resume_requires_durable_completion_receipt(monkeypatch):
    import tools.paper_maintenance as maintenance
    from tools.vps_gitless_release_activate import ActivationBlocked

    target = "a" * 40
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: "READY: EDITOR_ONLY")
    def reject_receipt(*_args, **_kw):
        raise ActivationBlocked("untrusted_completed_release_transaction")
    monkeypatch.setattr(maintenance, "_complete_stop_intent", reject_receipt)
    assert maintenance.main([target, "--resume-installed-editor-only"]) == 2


def test_gitless_editor_to_full_paper_reuses_owner_oneshot(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "PAUSED"))
    calls = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready",
                        lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER verified")

    def runner(args, **_kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0)

    result = maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY", runner=runner,
    )
    assert result == "READY: full PAPER verified"
    assert calls == [["sudo", "-n", "systemctl", "start",
                      "bybitscanner-paper-start.service"]]


def test_editor_stopped_release_uses_one_guarded_start_without_incident_reconcile(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    events = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_STOPPED", "ROBOT_STOPPED"))
    monkeypatch.setattr(maintenance, "_paper_start_quiescence_blocker", lambda *_: None)
    monkeypatch.setattr(maintenance, "_editor_reconcile_once",
                        lambda *_a, **_kw: pytest.fail("no incident reconcile"))
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals",
                        lambda *_a, **_kw: pytest.fail("no extra STOP"))
    monkeypatch.setattr(maintenance, "_start_active_stopped_paper",
                        lambda *_a, **_kw: events.append("start") or "READY: PAPER")
    assert maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=lambda *_a, **_kw: pytest.fail("no second START route"),
    ) == "READY: PAPER"
    assert events == ["start"]


@pytest.mark.parametrize("converges", [True, False])
def test_editor_stopped_quiescence_wait_is_read_only_until_proven(
    monkeypatch, tmp_path, converges,
):
    import tools.paper_maintenance as maintenance

    elapsed = [0.0]
    events = []
    def sleep(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_STOPPED", "ROBOT_STOPPED"))
    monkeypatch.setattr(maintenance, "_paper_start_quiescence_blocker",
                        lambda *_: None if converges and elapsed[0] >= 1
                        else "unresolved_ledger:robot_candidates")
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_start_active_stopped_paper",
                        lambda *_a, **_kw: events.append("start") or "READY: PAPER")
    result = maintenance._resume_stopped_editor_paper(
        "a" * 40, "d" * 64, root=tmp_path, env_file=None,
        wait_seconds=2, clock=lambda: elapsed[0], sleep=sleep,
    )
    if converges:
        assert result == "READY: PAPER"
        assert elapsed[0] == 1
        assert events == ["start"]
    else:
        assert result == ("BLOCKED: editor_stopped_quiescence:"
                          "unresolved_ledger:robot_candidates; START_not_attempted")
        assert elapsed[0] == 2
        assert events == []


@pytest.mark.parametrize("changed", ["state", "freeze", "runtime", "start"])
def test_editor_stopped_release_never_replays_or_falls_back(
    monkeypatch, tmp_path, changed,
):
    import tools.paper_maintenance as maintenance

    elapsed = [0.0]
    calls = []
    def sleep(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED")
                        if changed == "state" and elapsed[0] else
                        ("ROBOT_STOPPED", "ROBOT_STOPPED"))
    monkeypatch.setattr(maintenance, "_paper_start_quiescence_blocker",
                        lambda *_: "position_not_flat_synchronized"
                        if elapsed[0] == 0 else None)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_: "e" * 64 if changed == "freeze" else "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready",
                        lambda *_: changed != "runtime")
    monkeypatch.setattr(maintenance, "_start_active_stopped_paper",
                        lambda *_a, **_kw: calls.append("start") or "BLOCKED: unknown; no_replay")
    result = maintenance._resume_stopped_editor_paper(
        "a" * 40, "d" * 64, root=tmp_path, env_file=None,
        wait_seconds=2, clock=lambda: elapsed[0], sleep=sleep,
    )
    assert result.startswith("BLOCKED:")
    assert calls == (["start"] if changed == "start" else [])


def test_gitless_full_paper_start_refuses_unproven_editor_and_sha(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    calls = []
    runner = lambda *_args, **_kw: calls.append("start")
    assert maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="BLOCKED: editor",
        runner=runner,
    ).startswith("BLOCKED:")
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    assert maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=runner,
    ) == "BLOCKED: installed_release_differs_from_approved_target"
    assert calls == []


def test_gitless_full_paper_start_unknown_systemd_outcome_never_replays(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "PAUSED"))
    calls = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: True)

    def runner(*_args, **_kwargs):
        calls.append("start")
        raise subprocess.TimeoutExpired("systemctl", 300)

    result = maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY", runner=runner,
    )
    assert result == "BLOCKED: PAPER_core_start_outcome_unknown; no replay"
    assert calls == ["start"]


def test_editor_only_never_starts_paper_with_frozen_orphan_or_approvals(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"))
    calls = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals", lambda *_: None)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: False)
    monkeypatch.setattr(
        maintenance, "_editor_reconcile_once",
        lambda *_a, **_kw: "BLOCKED: Editor_Robot_reconcile_preflight_unproven; PAPER_START_not_attempted",
    )
    result = maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=lambda *_a, **_kw: calls.append("start"),
    )
    assert result == "BLOCKED: Editor_Robot_reconcile_preflight_unproven; PAPER_START_not_attempted"
    assert calls == []


def test_editor_only_reconciles_once_then_starts_only_after_full_postproof(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"))
    events = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals", lambda *_: None)
    proofs = iter([False, True, True])
    monkeypatch.setattr(maintenance, "_paper_start_quiescent",
                        lambda *_: next(proofs))
    monkeypatch.setattr(maintenance, "_editor_reconcile_once",
                        lambda *_a, **_kw: events.append("reconcile"))
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER proven")

    def runner(args, **_kwargs):
        events.append("start")
        return SimpleNamespace(returncode=0)

    assert maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=runner,
    ) == "READY: full PAPER proven"
    assert events == ["reconcile", "start"]


def test_editor_only_does_not_start_on_failed_reconcile_postproof(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED"))
    events = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: False)
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals", lambda *_: None)
    monkeypatch.setattr(maintenance, "_editor_reconcile_once",
                        lambda *_a, **_kw: events.append("reconcile"))
    assert maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=lambda *_a, **_kw: events.append("start"),
    ) == "BLOCKED: PAPER_stale_owners_after_reconcile; START_not_attempted"
    assert events == ["reconcile"]


def _frozen_approval_test_db(tmp_path, monkeypatch):
    db = tmp_path / "incident.sqlite3"
    monkeypatch.setenv("BYBITSCANNER_PAPER_DB", str(db))
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE robot_runtime_state (
                trading_account_id TEXT, mode TEXT, recovery_status TEXT);
            CREATE TABLE scanner_runtime_state (trading_account_id TEXT, mode TEXT);
            CREATE TABLE robot_autopilot_state (trading_account_id TEXT, mode TEXT);
            CREATE TABLE position_projections (
                trading_account_id TEXT, symbol TEXT, side TEXT, quantity TEXT,
                sync_state TEXT);
            CREATE TABLE robot_candidates (
                trading_account_id TEXT, candidate_id TEXT, symbol TEXT,
                status TEXT, approved_at_ms INTEGER);
            CREATE TABLE executions (
                trading_account_id TEXT, symbol TEXT, exchange_timestamp_ms INTEGER);
            CREATE TABLE robot_trades (
                trading_account_id TEXT, candidate_id TEXT, exit_time_ms INTEGER);
            CREATE TABLE paper_limit_orders (
                trading_account_id TEXT, symbol TEXT, created_at_ms INTEGER, status TEXT);
            CREATE TABLE trading_commands (
                trading_account_id TEXT, symbol TEXT, created_at_ms INTEGER,
                current_state TEXT);
            CREATE TABLE paper_protection_obligations (
                trading_account_id TEXT, status TEXT);
            CREATE TABLE reconciliation_checkpoints (
                trading_account_id TEXT, completed_at_ms INTEGER);
        """)
        conn.execute("INSERT INTO robot_runtime_state VALUES ('paper','ROBOT_RUNNING','PAUSED')")
        conn.execute("INSERT INTO scanner_runtime_state VALUES ('paper','SCANNER_STOPPED')")
        conn.execute("INSERT INTO robot_autopilot_state VALUES ('paper','OFF')")
        conn.execute("INSERT INTO position_projections VALUES ('paper','NEWUSDT','Flat','0','synced')")
        conn.execute("INSERT INTO robot_candidates VALUES "
                     "('paper','candidate-new','NEWUSDT','APPROVED',1000)")
    return db


@pytest.mark.parametrize(
    ("fill_time", "expected_safe"),
    [(None, False), (1000, False), (1001, False), (999, True)],
)
def test_active_required_flat_proof_rejects_unknown_or_new_approval_fills(
    monkeypatch, tmp_path, fill_time, expected_safe,
):
    from tools import paper_maintenance as maintenance

    db = _frozen_approval_test_db(tmp_path, monkeypatch)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE robot_runtime_state ADD COLUMN reason TEXT")
        conn.execute(
            "INSERT INTO executions VALUES ('paper','NEWUSDT',?)", (fill_time,),
        )
    proof = maintenance._active_required_flat_proof(db)
    if expected_safe:
        assert proof == ("ROBOT_RUNNING", "PAUSED", None)
    else:
        assert proof is None


def test_active_required_flat_proof_allows_no_approvals(monkeypatch, tmp_path):
    from tools import paper_maintenance as maintenance

    db = _frozen_approval_test_db(tmp_path, monkeypatch)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE robot_runtime_state ADD COLUMN reason TEXT")
        conn.execute("DELETE FROM robot_candidates")
    assert maintenance._active_required_flat_proof(db) == (
        "ROBOT_RUNNING", "PAUSED", None,
    )


@pytest.mark.parametrize(
    ("table", "insert", "time_value"),
    [
        ("executions", "INSERT INTO executions VALUES ('paper','NEWUSDT',?)", None),
        ("paper_limit_orders",
         "INSERT INTO paper_limit_orders VALUES ('paper','NEWUSDT',?,'filled')", None),
        ("trading_commands",
         "INSERT INTO trading_commands VALUES ('paper','NEWUSDT',?,'filled')", None),
    ],
)
def test_editor_retirement_refuses_unknown_timestamps_before_stop(
    monkeypatch, tmp_path, table, insert, time_value,
):
    from tools import paper_maintenance as maintenance
    from terminal.application import robot_control

    db = _frozen_approval_test_db(tmp_path, monkeypatch)
    with sqlite3.connect(db) as conn:
        conn.execute(insert, (time_value,))
    calls = []
    monkeypatch.setattr(robot_control, "stop_robot", lambda **_: calls.append("stop"))
    assert maintenance._editor_retire_inert_approvals(tmp_path, None) is False
    assert calls == []


def test_editor_retirement_uses_canonical_stop_for_new_inert_owner(monkeypatch, tmp_path):
    from tools import paper_maintenance as maintenance
    from terminal.application import robot_control

    db = _frozen_approval_test_db(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(robot_control, "stop_robot",
                        lambda **kw: calls.append(kw["database_path"]))
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: True)
    assert maintenance._editor_retire_inert_approvals(tmp_path, None) is True
    assert calls == [db]


def test_editor_retirement_refuses_new_execution_and_non_paused_phase(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as maintenance
    from terminal.application import robot_control

    db = _frozen_approval_test_db(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(robot_control, "stop_robot", lambda **_: calls.append("stop"))
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO executions VALUES ('paper','NEWUSDT',1001)")
    assert maintenance._editor_retire_inert_approvals(tmp_path, None) is False
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_runtime_state SET recovery_status='RECONCILIATION_REQUIRED'")
    assert maintenance._editor_retire_inert_approvals(tmp_path, None) is None
    assert calls == []


def test_editor_resumes_paused_frozen_candidates_without_replaying_reconcile(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "PAUSED"))
    events = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent",
                        lambda *_: len(events) > 0 and events[0] == "stop")
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals",
                        lambda *_: events.append("stop") or True)
    monkeypatch.setattr(maintenance, "_editor_reconcile_once",
                        lambda *_a, **_kw: events.append("reconcile"))
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER proven")
    result = maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=lambda *_a, **_kw: events.append("start") or SimpleNamespace(returncode=0),
    )
    assert result == "READY: full PAPER proven"
    assert events == ["stop", "start"]


def test_editor_unknown_robot_stop_does_not_reconcile_or_start(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_editor_robot_state",
                        lambda *_: ("ROBOT_RUNNING", "PAUSED"))
    events = []
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: False)
    monkeypatch.setattr(maintenance, "_editor_retire_inert_approvals",
                        lambda *_: events.append("stop") or False)
    monkeypatch.setattr(maintenance, "_editor_reconcile_once",
                        lambda *_a, **_kw: events.append("reconcile"))
    result = maintenance.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: EDITOR_ONLY",
        runner=lambda *_a, **_kw: events.append("start"),
    )
    assert result == "BLOCKED: PAPER_Robot_STOP_outcome_unknown_or_unproven; no_replay"
    assert events == ["stop"]


def test_editor_reconcile_never_retries_unknown_owner_outcome(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as http

    calls = []
    proofs = iter([True, True])
    intents = iter([True, False])
    monkeypatch.setattr(maintenance, "_editor_flat_reconcile_preflight",
                        lambda *_: next(proofs))
    monkeypatch.setattr(maintenance, "_record_editor_reconcile_once",
                        lambda *_a, **_kw: next(intents))

    def ambiguous(*_args):
        calls.append("post")
        raise http.Unreachable("timed out after the owner may have committed")

    monkeypatch.setattr(http, "http_post_json", ambiguous)
    assert maintenance._editor_reconcile_once(
        "a" * 40, "d" * 64, root=tmp_path, env_file=None,
    ) == "BLOCKED: Editor_Robot_reconcile_outcome_unknown; no_replay"
    assert maintenance._editor_reconcile_once(
        "a" * 40, "d" * 64, root=tmp_path, env_file=None,
    ) == "BLOCKED: prior_Editor_Robot_reconcile_outcome_unknown; no_replay"
    assert calls == ["post"]


def test_editor_reconcile_http_success_not_enough_without_durable_postproof(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as http

    monkeypatch.setattr(maintenance, "_editor_flat_reconcile_preflight",
                        lambda *_: True)
    monkeypatch.setattr(maintenance, "_record_editor_reconcile_once",
                        lambda *_a, **_kw: True)
    calls = []
    monkeypatch.setattr(
        http, "http_post_json",
        lambda url, payload, timeout: (
            calls.append((url, payload, timeout)) or
            SimpleNamespace(status=200, json=lambda: {"ok": True, "success": True})
        ),
    )
    assert maintenance._editor_reconcile_once(
        "a" * 40, "d" * 64, root=tmp_path, env_file=None,
    ) is None
    assert len(calls) == 1
    assert calls[0][0].endswith("/api/robot/reconcile")
    assert calls[0][1] == {}


def test_editor_reconcile_one_shot_receipt_cannot_replay(tmp_path):
    import tools.paper_maintenance as maintenance

    sha = "a" * 40
    identity = "d" * 64
    journal = tmp_path / sha
    journal.mkdir(mode=0o700)
    ready = journal / "editor-ready"
    ready.write_text(sha)
    ready.chmod(0o600)
    assert maintenance._record_editor_reconcile_once(
        sha, identity, journal_root=tmp_path, trusted_uid=os.getuid(),
    )
    assert (journal / "robot-reconcile-invoked").read_text() == sha + "\n" + identity + "\n"
    assert not maintenance._record_editor_reconcile_once(
        sha, identity, journal_root=tmp_path, trusted_uid=os.getuid(),
    )


def test_editor_flat_reconcile_preflight_refuses_exposure_or_unexpected_owner(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.stop_robot_runtime as shutdown
    from tools.paper_incident_approvals import (
        IDLE_APPROVALS, JASMY_CANDIDATE_ID, JASMY_TRADE_ID,
    )

    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.executescript(f"""
            CREATE TABLE robot_runtime_state (
                trading_account_id TEXT, mode TEXT, recovery_status TEXT);
            CREATE TABLE scanner_runtime_state (
                trading_account_id TEXT, mode TEXT);
            CREATE TABLE robot_autopilot_state (
                trading_account_id TEXT, mode TEXT);
            CREATE TABLE position_projections (
                trading_account_id TEXT, symbol TEXT, side TEXT,
                quantity TEXT, sync_state TEXT);
            CREATE TABLE robot_trades (
                trading_account_id TEXT, trade_id TEXT, candidate_id TEXT,
                symbol TEXT, exit_time_ms INTEGER);
            CREATE TABLE robot_candidates (
                trading_account_id TEXT, candidate_id TEXT, symbol TEXT, status TEXT,
                approved_at_ms INTEGER, state_revision INTEGER, robot_state_json TEXT);
            CREATE TABLE paper_limit_orders (
                trading_account_id TEXT, status TEXT, order_id TEXT,
                symbol TEXT, created_at_ms INTEGER);
            CREATE TABLE trading_commands (
                trading_account_id TEXT, current_state TEXT, symbol TEXT,
                created_at_ms INTEGER);
            CREATE TABLE executions (
                trading_account_id TEXT, symbol TEXT, exchange_timestamp_ms INTEGER);
            CREATE TABLE robot_entry_orders (
                trading_account_id TEXT, order_id TEXT);
            CREATE TABLE box_attempt_ownership (
                trading_account_id TEXT, candidate_id TEXT);
            CREATE TABLE paper_protection_obligations (
                trading_account_id TEXT, status TEXT);
            CREATE TABLE reconciliation_checkpoints (
                trading_account_id TEXT, completed_at_ms INTEGER);
            INSERT INTO robot_runtime_state VALUES
                ('paper','ROBOT_RUNNING','RECONCILIATION_REQUIRED');
            INSERT INTO scanner_runtime_state VALUES ('paper','SCANNER_STOPPED');
            INSERT INTO robot_autopilot_state VALUES ('paper','OFF');
            INSERT INTO position_projections VALUES
                ('paper','JASMYUSDT','Flat','0','synced');
            INSERT INTO position_projections VALUES
                ('paper','FLOWUSDT','Flat','0','synced');
            INSERT INTO robot_trades VALUES
                ('paper','{JASMY_TRADE_ID}','{JASMY_CANDIDATE_ID}','JASMYUSDT',NULL);
            INSERT INTO robot_trades VALUES
                ('paper','unattested-flow-trade','flow','FLOWUSDT',NULL);
            INSERT INTO robot_candidates VALUES
                ('paper','{JASMY_CANDIDATE_ID}','JASMYUSDT','OPEN',100,0,NULL);
            INSERT INTO robot_candidates VALUES
                ('paper','flow','FLOWUSDT','OPEN',100,0,NULL);
        """)
        for symbol, (prefix, suffix) in IDLE_APPROVALS.items():
            cid = prefix if not suffix else prefix + ("0" * 32) + suffix
            conn.execute(
                "INSERT INTO robot_candidates VALUES ('paper',?,?, 'APPROVED',200,0,NULL)",
                (cid, symbol),
            )

    monkeypatch.setattr(shutdown, "_database_path", lambda *_: db)
    preflight = lambda: maintenance._editor_flat_reconcile_preflight(tmp_path, None)
    assert preflight()

    # One or zero OPEN lots are not the exact historic two-orphan incident.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_trades SET exit_time_ms=200 WHERE symbol='FLOWUSDT'")
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_trades SET exit_time_ms=200 WHERE symbol='JASMYUSDT'")
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_trades SET exit_time_ms=NULL")
    assert preflight()

    # A new JASMY trade may be Flat and use the same symbol; it must not
    # inherit permission to invoke the historical owner reconciliation.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE robot_trades SET trade_id='foreign-jasmy-trade' "
            "WHERE symbol='JASMYUSDT'"
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE robot_trades SET trade_id=? WHERE symbol='JASMYUSDT'",
            (JASMY_TRADE_ID,),
        )
        conn.execute(
            "UPDATE robot_trades SET candidate_id='foreign-jasmy-candidate' "
            "WHERE symbol='JASMYUSDT'"
        )
        conn.execute(
            "UPDATE robot_candidates SET candidate_id='foreign-jasmy-candidate' "
            "WHERE symbol='JASMYUSDT' AND status='OPEN'"
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE robot_trades SET candidate_id=? WHERE symbol='JASMYUSDT'",
            (JASMY_CANDIDATE_ID,),
        )
        conn.execute(
            "UPDATE robot_candidates SET candidate_id=? "
            "WHERE symbol='JASMYUSDT' AND status='OPEN'",
            (JASMY_CANDIDATE_ID,),
        )
    assert preflight()

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE position_projections SET side='Long', quantity='1' "
            "WHERE symbol='FLOWUSDT'"
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE position_projections SET side='Flat', quantity='0' "
            "WHERE symbol='FLOWUSDT'"
        )
        conn.execute(
            "INSERT INTO robot_candidates VALUES "
            "('paper','alien','DOGEUSDT','APPROVED',200,0,NULL)"
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM robot_candidates WHERE candidate_id='alien'")
        conn.execute(
            "INSERT INTO paper_limit_orders (trading_account_id,status) "
            "VALUES ('paper','open')"
        )
    assert not preflight()


    # Neither a familiar symbol nor Flat is identity/admission evidence.
    bnc = IDLE_APPROVALS["BNCUSDT"][0]
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM paper_limit_orders")
        conn.execute(
            "UPDATE robot_candidates SET candidate_id='spoofed' WHERE candidate_id=?",
            (bnc,),
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE robot_candidates SET candidate_id=?, state_revision=1 "
            "WHERE candidate_id='spoofed'", (bnc,),
        )
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE robot_candidates SET state_revision=0 WHERE candidate_id=?", (bnc,)
        )
        conn.execute("INSERT INTO executions VALUES ('paper','BNCUSDT',200)")
    assert not preflight()
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM executions")
        conn.execute("INSERT INTO box_attempt_ownership VALUES ('paper',?)", (bnc,))
    assert not preflight()


def test_paper_start_quiescence_checks_durable_frozen_ledgers(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.stop_robot_runtime as shutdown

    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE robot_runtime_state (
                trading_account_id TEXT, mode TEXT, recovery_status TEXT
            );
            CREATE TABLE position_projections (
                trading_account_id TEXT, symbol TEXT, side TEXT,
                quantity TEXT, sync_state TEXT
            );
            CREATE TABLE robot_trades (trading_account_id TEXT, exit_time_ms INTEGER);
            CREATE TABLE robot_candidates (trading_account_id TEXT, status TEXT);
            CREATE TABLE paper_limit_orders (trading_account_id TEXT, status TEXT);
            CREATE TABLE trading_commands (trading_account_id TEXT, current_state TEXT);
            CREATE TABLE paper_protection_obligations (trading_account_id TEXT, status TEXT);
            CREATE TABLE reconciliation_checkpoints (
                trading_account_id TEXT, completed_at_ms INTEGER
            );
            INSERT INTO robot_runtime_state VALUES
                ('paper','ROBOT_STOPPED','ROBOT_STOPPED');
        """)
    monkeypatch.setattr(shutdown, "_database_path", lambda *_: db)
    assert maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO robot_candidates VALUES ('paper','APPROVED')")
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    # Only proven terminal Robot candidate states can coexist with a restart.
    # Unknown/corrupt future states must block instead of silently passing.
    for status in ("OPEN", "UNKNOWN_FUTURE_STATE", None):
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE robot_candidates SET status=?", (status,))
        assert not maintenance._paper_start_quiescent(tmp_path, None)
    for status in ("BOX_PLAN_ONLY", "CLOSED", "EXPIRED", "INVALIDATED"):
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE robot_candidates SET status=?", (status,))
        assert maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM robot_candidates")
        conn.execute("UPDATE robot_runtime_state "
                     "SET mode='ROBOT_RUNNING', recovery_status='RECONCILIATION_REQUIRED'")
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    # Canonical Robot reconcile commits PAUSED, not READY. Starting the
    # owner oneshot from proven PAUSED is the legitimate PAUSED -> READY path.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_runtime_state SET recovery_status='PAUSED'")
    assert maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO robot_candidates VALUES ('paper','APPROVED')")
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM robot_candidates")
        conn.execute("INSERT INTO robot_trades VALUES ('paper',NULL)")
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM robot_trades")
        conn.execute("UPDATE robot_runtime_state SET recovery_status='READY'")
    assert maintenance._paper_start_quiescent(tmp_path, None)

    # Manual PAPER exposure has no Robot-owned trade or approval. It must
    # still forbid the systemd oneshot from re-enabling entry admission.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO position_projections VALUES "
            "('paper','TESTUSDT','Long','2','synced')"
        )
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE position_projections SET side='Flat', quantity='0'"
        )
    assert maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE position_projections SET sync_state='unknown'")
    assert not maintenance._paper_start_quiescent(tmp_path, None)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE position_projections SET sync_state='synced', quantity='NaN'")
    assert not maintenance._paper_start_quiescent(tmp_path, None)


def test_gitless_repeated_full_start_is_read_only(monkeypatch):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(release, "verify_release", lambda *_args, **_kw: target)
    calls = []
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER proven")
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_args, **_kw: calls.append("deploy"))
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: calls.append("resume"))
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_args, **_kw: calls.append("start"))
    assert maintenance.main([
        target, "--staged-gitless-editor-only", "/staged/release",
        "--start-paper-after-editor",
    ]) == 0
    assert maintenance.main([
        target, "--resume-installed-editor-only", "--start-paper-after-editor",
    ]) == 0
    assert calls == []


def test_required_protection_ingress_load_gate_rejects_old_queue_pressure():
    from tools.paper_maintenance import _recent_ingress_quiet

    health = {
        "ok": True, "healthy": True, "unhealthy_symbols": {},
        "coverage_roles": {"FOLKSUSDT": "ENTRY_PENDING"},
        "covered_symbols": ["FOLKSUSDT"],
        "ingress": {
            "capacity": 64, "current_pending": 0,
            "last_overflow_symbol": "MSTUUSDT",
            "high_watermark": 64, "max_queue_latency_ms": 2356,
        },
        "ingress_recent": {
            "current_pending": 0, "recent_samples": 5,
            "recent_max_queue_latency_ms": 120, "recent_max_processing_ms": 1436,
        },
    }
    assert _recent_ingress_quiet(health, "MSTUUSDT")
    health["ingress"]["current_pending"] = 64
    assert not _recent_ingress_quiet(health, "MSTUUSDT")
    health["ingress"]["current_pending"] = 0
    health["ingress_recent"]["recent_max_queue_latency_ms"] = 2356
    assert not _recent_ingress_quiet(health, "MSTUUSDT")
    health["ingress_recent"]["recent_max_queue_latency_ms"] = 120
    health["coverage_roles"]["FOLKSUSDT"] = "EXPOSURE"
    assert not _recent_ingress_quiet(health, "MSTUUSDT")
    health["coverage_roles"]["FOLKSUSDT"] = "ENTRY_PENDING"
    health["ingress"]["last_overflow_symbol"] = "OTHERUSDT"
    assert not _recent_ingress_quiet(health, "MSTUUSDT")


@pytest.mark.parametrize("fault", [None, "epoch", "flat", "pressure", "scanner"])
def test_monolithic_reconcile_intent_once_with_no_restart(monkeypatch, tmp_path, fault):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release
    import tools.vps_paper_auto_start as auto_start

    target, identity = "a" * 40, "d" * 64
    reason = "ROBOT_PROTECTION_COVERAGE_LOST symbol=MSTUUSDT reason=ingress_overflow"
    db = tmp_path / "paper.sqlite3"
    db.touch()
    env = {
        "BYBITSCANNER_PAPER_DB": str(db),
        "BYBITSCANNER_VPS_PAPER_AUTO_ON_START": "1",
        "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 40,
    }
    phase = ["RECONCILIATION_REQUIRED"]
    scanner = ["SCANNER_RUNNING"]
    autopilot = ["PAPER_AUTO"]
    steps = []

    monkeypatch.setattr(maintenance, "_environment", lambda *_: env)
    now = [0.0]
    proof_calls = []
    def flat(*_):
        # The real VPS measured 107.048s for one complete FLAT proof.
        now[0] += 107.048
        proof_calls.append(phase[0])
        if len(proof_calls) == 2 and fault == "flat":
            return None
        return ("ROBOT_RUNNING", phase[0],
                reason if phase[0] == "RECONCILIATION_REQUIRED" else None)

    epoch = ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", reason, 37, 1000)
    def read_epoch(*_):
        if len(proof_calls) >= 2 and fault == "epoch":
            return (*epoch[:3], 38, 1001)
        return epoch

    monkeypatch.setattr(maintenance, "_active_required_flat_proof", flat)
    monkeypatch.setattr(maintenance, "_read_required_recovery_epoch", read_epoch)
    def seal(*_a, **kw):
        assert kw["expected_epoch"] == epoch
        steps.append("intent")
        return True
    monkeypatch.setattr(maintenance, "_record_required_reconcile_once", seal)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER proven")
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_a: identity)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    class FakeShutdown:
        def __init__(self, **_kw):
            pass
        def freeze_ingress_for_required_recovery(self):
            steps.append("freeze")
            scanner[0] = "SCANNER_STOPPED"
            autopilot[0] = "OFF"
            return ("autopilot:off", "scanner:stop")
    monkeypatch.setattr(shutdown, "RuntimeShutdown", FakeShutdown)

    def get(url, _timeout):
        if url.endswith("/api/health"):
            data = dict(ok=True, component="paper_backend", mode="paper",
                        build_sha=target, database_identity=identity, paper_live_safe=True,
                        process_instance_id="backend-proven-1")
        elif url.endswith("/api/scanner/status"):
            data = dict(ok=True, mode=("SCANNER_RUNNING"
                        if len(proof_calls) >= 2 and fault == "scanner" else scanner[0]))
        elif url.endswith("/api/robot/autopilot"):
            data = dict(ok=True, trading_account_id={"value": "paper"}, mode=autopilot[0])
        else:
            data = dict(ok=True, healthy=True, unhealthy_symbols={},
                        coverage_roles={"FOLKSUSDT": "ENTRY_PENDING"},
                        covered_symbols=["FOLKSUSDT"],
                        ingress=dict(capacity=64, current_pending=0,
                                     last_overflow_symbol="MSTUUSDT",
                                     high_watermark=64, max_queue_latency_ms=2356),
                        ingress_recent=dict(current_pending=0, recent_samples=10,
                                            recent_max_queue_latency_ms=130,
                                            recent_max_processing_ms=1436))
            if len(proof_calls) >= 2 and fault == "pressure":
                data["ingress_recent"]["current_pending"] = 1
        return SimpleNamespace(status=200, json=lambda: data)

    def post(url, payload, _timeout):
        if url.endswith("/api/robot/reconcile"):
            assert fault is None
            assert payload == {}
            assert steps == ["freeze", "intent"]
            assert proof_calls == ["RECONCILIATION_REQUIRED"] * 2
            steps.append("reconcile")
            phase[0] = "PAUSED"
            data = dict(ok=True, success=True, recovery_status="PAUSED")
        elif payload == {"intent": "ROBOT"}:
            steps.append("robot")
            phase[0] = "READY"
            data = dict(ok=True, intent="ROBOT",
                        final={"robot": "READY", "protection": "HEALTHY"})
        elif payload == {"intent": "SCANNER"}:
            steps.append("scanner")
            scanner[0] = "SCANNER_RUNNING"
            data = dict(ok=True, intent="SCANNER", final={"scanner": "RUNNING"})
        else:
            pytest.fail("unexpected POST")
        return SimpleNamespace(status=200, json=lambda: data)

    monkeypatch.setattr(runtime_intent, "http_get", get)
    monkeypatch.setattr(runtime_intent, "http_post_json", post)
    def enable(_env):
        steps.append("paper_auto")
        autopilot[0] = "PAPER_AUTO"
    monkeypatch.setattr(auto_start, "enable_from_authorized_start", enable)

    def sleep(seconds):
        now[0] += seconds

    result = maintenance._recover_active_ingress_overflow(
        target, root=tmp_path, env_file=None, clock=lambda: now[0], sleep=sleep,
    )
    if fault is None:
        assert result == "READY: full PAPER proven"
        assert steps == ["freeze", "intent", "reconcile", "robot", "scanner", "paper_auto"]
        assert proof_calls == ["RECONCILIATION_REQUIRED"] * 2 + ["PAUSED"]
    else:
        expected = {
            "epoch": "post_freeze_identity_changed",
            "flat": "post_freeze_identity_changed",
            "pressure": "ingress_not_quiet",
            "scanner": "ingress_reopened",
        }
        assert expected[fault] in result
        assert steps == ["freeze"]
        assert proof_calls == ["RECONCILIATION_REQUIRED"] * 2


@pytest.mark.parametrize("fault", [
    None, "missing_identity", "armed", "overflow_appears", "pressure",
    "epoch", "flat", "scanner", "backend", "paused", "required",
])
def test_monolithic_ready_continuation_without_overflow(monkeypatch, tmp_path, fault):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release
    import tools.vps_paper_auto_start as auto_start

    target, identity = "a" * 40, "d" * 64
    db = tmp_path / "paper.sqlite3"
    db.touch()
    env = {"BYBITSCANNER_PAPER_DB": str(db),
           "BYBITSCANNER_VPS_PAPER_AUTO_ON_START": "1",
           "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 40}
    phase = ("PAUSED" if fault == "paused" else
             "RECONCILIATION_REQUIRED" if fault == "required" else "READY")
    reason = ("ROBOT_PROTECTION_COVERAGE_LOST symbol=TESTUSDT reason=websocket_disconnect"
              if fault == "required" else None)
    state = ("ROBOT_RUNNING", phase, reason)
    epoch = (*state, 37, 1000)
    proof_calls = []
    steps = []
    now = [0.0]
    scanner = ["SCANNER_STOPPED"]
    autopilot = ["OFF"]

    def flat(*_):
        proof_calls.append(True)
        now[0] += 107.048
        return None if len(proof_calls) >= 2 and fault == "flat" else state

    def read_epoch(*_):
        return (*state, 38, 1001) if len(proof_calls) >= 2 and fault == "epoch" else epoch

    monkeypatch.setattr(maintenance, "_environment", lambda *_: env)
    monkeypatch.setattr(maintenance, "_active_required_flat_proof", flat)
    monkeypatch.setattr(maintenance, "_read_required_recovery_epoch", read_epoch)
    monkeypatch.setattr(maintenance, "_record_required_reconcile_once",
                        lambda *_a, **_kw: pytest.fail("no reconcile reservation"))
    monkeypatch.setattr(shutdown, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("no freeze or STOP"))
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER proven")
    monkeypatch.setattr(runtime_intent, "expected_database_identity", lambda *_: identity)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)

    def get(url, _timeout):
        if url.endswith("/api/health"):
            data = dict(ok=True, component="paper_backend", mode="paper",
                        build_sha=target, database_identity=identity, paper_live_safe=True,
                        process_instance_id=("changed" if len(proof_calls) >= 2
                                             and fault == "backend" else "backend-1"))
        elif url.endswith("/api/scanner/status"):
            data = dict(ok=True, mode=("SCANNER_RUNNING" if len(proof_calls) >= 2
                                      and fault == "scanner" else scanner[0]))
        elif url.endswith("/api/robot/autopilot"):
            data = dict(ok=True, mode=autopilot[0])
        else:
            data = dict(ok=True, healthy=True, unhealthy_symbols={},
                        coverage_roles={}, covered_symbols=[], armed_symbols=[],
                        ingress=dict(capacity=64, current_pending=0,
                                     last_overflow_symbol=None, last_overflow_role=None),
                        ingress_recent=dict(current_pending=0, recent_samples=0,
                                            recent_max_queue_latency_ms=0,
                                            recent_max_processing_ms=0))
            if fault == "missing_identity":
                del data["ingress"]["last_overflow_symbol"]
            if fault == "armed":
                data["armed_symbols"] = ["TESTUSDT"]
            if len(proof_calls) >= 2 and fault == "overflow_appears":
                data["ingress"]["last_overflow_symbol"] = "TESTUSDT"
            if len(proof_calls) >= 2 and fault == "pressure":
                data["ingress_recent"]["current_pending"] = 1
        return SimpleNamespace(status=200, json=lambda: data)

    def post(url, payload, _timeout):
        assert fault is None
        assert url.endswith("/api/runtime/intent") and payload == {"intent": "SCANNER"}
        assert len(proof_calls) == 2
        steps.append("scanner")
        scanner[0] = "SCANNER_RUNNING"
        return SimpleNamespace(status=200, json=lambda: dict(
            ok=True, intent="SCANNER", final={"scanner": "RUNNING"}))

    def enable(_env):
        assert fault is None and steps == ["scanner"]
        steps.append("paper_auto")
        autopilot[0] = "PAPER_AUTO"

    monkeypatch.setattr(runtime_intent, "http_get", get)
    monkeypatch.setattr(runtime_intent, "http_post_json", post)
    monkeypatch.setattr(auto_start, "enable_from_authorized_start", enable)

    def sleep(seconds):
        now[0] += seconds

    result = maintenance._recover_active_ingress_overflow(
        target, root=tmp_path, env_file=None, clock=lambda: now[0], sleep=sleep)
    if fault is None:
        assert result == "READY: full PAPER proven"
        assert steps == ["scanner", "paper_auto"]
    else:
        expected = {
            "missing_identity": "overflow_identity_unknown",
            "armed": "ingress_not_quiet",
            "overflow_appears": "ingress_not_quiet",
            "pressure": "ingress_not_quiet",
            "epoch": "post_freeze_identity_changed",
            "flat": "post_freeze_identity_changed",
            "scanner": "ingress_reopened",
            "backend": "post_freeze_identity_changed",
            "paused": "overflow_identity_unknown",
            "required": "recovery_not_proven_ingress_overflow",
        }
        assert expected[fault] in result
        assert steps == []


def test_monolithic_overflow_quiet_timeout_blocks_reconcile_and_keeps_backend(
    monkeypatch, tmp_path,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release

    db = tmp_path / "paper.sqlite3"
    db.touch()
    reason = "ROBOT_PROTECTION_COVERAGE_LOST symbol=MSTUUSDT reason=ingress_overflow"
    env = {"BYBITSCANNER_PAPER_DB": str(db),
           "BYBITSCANNER_VPS_PAPER_AUTO_ON_START": "1",
           "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 40}
    steps = []
    monkeypatch.setattr(maintenance, "_environment", lambda *_: env)
    monkeypatch.setattr(maintenance, "_active_required_flat_proof",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", reason))
    monkeypatch.setattr(maintenance, "_read_required_recovery_epoch",
                        lambda *_: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", reason, 37, 1000))
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_a: "d" * 64)
    monkeypatch.setattr(release, "verify_release", lambda *_: "a" * 40)
    class FakeShutdown:
        def __init__(self, **_kw):
            pass
        def freeze_ingress_for_required_recovery(self):
            steps.append("freeze")
    monkeypatch.setattr(shutdown, "RuntimeShutdown", FakeShutdown)
    def get(url, _timeout):
        data = (
            dict(ok=True, component="paper_backend", mode="paper",
                 build_sha="a" * 40, database_identity="d" * 64,
                 paper_live_safe=True,
                 process_instance_id="backend-proven-1")
            if url.endswith("/api/health") else
            dict(ok=True, mode="SCANNER_STOPPED")
            if url.endswith("/api/scanner/status") else
            dict(ok=True, mode="OFF")
            if url.endswith("/api/robot/autopilot") else
            dict(ok=True, healthy=True, unhealthy_symbols={},
                 coverage_roles={}, covered_symbols=[],
                 ingress={"capacity": 64, "current_pending": 64,
                          "last_overflow_symbol": "MSTUUSDT"},
                 ingress_recent={"current_pending": 64,
                                 "recent_samples": 10,
                                 "recent_max_queue_latency_ms": 2356,
                                 "recent_max_processing_ms": 1436})
        )
        return SimpleNamespace(status=200, json=lambda: data)
    monkeypatch.setattr(runtime_intent, "http_get", get)
    monkeypatch.setattr(runtime_intent, "http_post_json",
                        lambda *_a: pytest.fail("overloaded queue cannot reconcile"))
    now = [0.0]
    def sleep(seconds):
        now[0] += seconds
    result = maintenance._recover_active_ingress_overflow(
        "a" * 40, root=tmp_path, env_file=None,
        clock=lambda: now[0], sleep=sleep,
    )
    assert "ingress_not_quiet" in result
    assert steps == ["freeze"]


def test_required_reconcile_receipt_blocks_same_event_replay(tmp_path):
    from tools.paper_maintenance import _record_required_reconcile_once

    target, identity = "a" * 40, "d" * 64
    reason = "ROBOT_PROTECTION_COVERAGE_LOST symbol=MSTUUSDT reason=ingress_overflow"
    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE robot_runtime_state "
            "(trading_account_id TEXT, mode TEXT, recovery_status TEXT, "
            "reason TEXT, version INTEGER, updated_at_ms INTEGER)"
        )
        conn.execute(
            "INSERT INTO robot_runtime_state VALUES "
            "('paper','ROBOT_RUNNING','RECONCILIATION_REQUIRED',?,37,190402711884)",
            (reason,),
        )
    state = ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", reason)
    uid = os.getuid()
    assert _record_required_reconcile_once(
        target, identity, state, db=db, journal_root=tmp_path, trusted_uid=uid,
    )
    assert not _record_required_reconcile_once(
        target, identity, state, db=db, journal_root=tmp_path, trusted_uid=uid,
    )
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE robot_runtime_state SET version=38, updated_at_ms=190402711885")
    assert not _record_required_reconcile_once(
        target, identity, state, db=db, journal_root=tmp_path, trusted_uid=uid,
        expected_epoch=(*state, 37, 190402711884),
    )
    assert _record_required_reconcile_once(
        target, identity, state, db=db, journal_root=tmp_path, trusted_uid=uid,
    )


def test_monolithic_start_active_required_fails_closed_without_stop_or_restart(
    monkeypatch, tmp_path, capsys,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent
    import tools.vps_release_identity as release

    target = "a" * 40
    identity = "d" * 64
    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE robot_runtime_state "
            "(trading_account_id TEXT, mode TEXT, recovery_status TEXT, reason TEXT)"
        )
        conn.execute(
            "INSERT INTO robot_runtime_state VALUES "
            "('paper','ROBOT_RUNNING','RECONCILIATION_REQUIRED',"
            "'ROBOT_PROTECTION_COVERAGE_LOST ingress_overflow RDWUSDT')"
        )
    monkeypatch.setattr(maintenance, "REPO", tmp_path)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_environment",
                        lambda *_: {"BYBITSCANNER_PAPER_DB": str(db)})
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_: identity)
    monkeypatch.setattr(runtime_intent, "http_get", lambda *_a: SimpleNamespace(
        status=200, json=lambda: {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "build_sha": target, "database_identity": identity,
            "paper_live_safe": True, "robot_admission_ready": False,
        },
    ))
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "BLOCKED: admission not ready")
    for name in ("resume_installed_release", "deploy_staged_editor_only",
                 "start_installed_paper_from_editor"):
        monkeypatch.setattr(
            maintenance, name,
            lambda *_a, **_kw: pytest.fail("active PAPER must never be restarted"),
        )

    result = maintenance.main([
        target, "--resume-installed-editor-only", "--start-paper-after-editor",
    ])
    assert result == 2
    output = capsys.readouterr().out
    assert "active_PAPER_recovery_owner_auto_authority_unproven" in output


def test_monolithic_start_active_nonready_exact_release_does_not_deploy(
    monkeypatch, tmp_path, capsys,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent
    import tools.vps_release_identity as release

    target = "a" * 40
    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE robot_runtime_state "
            "(trading_account_id TEXT, mode TEXT, recovery_status TEXT, reason TEXT)"
        )
        conn.execute(
            "INSERT INTO robot_runtime_state VALUES "
            "('paper','ROBOT_RUNNING','READY',NULL)"
        )
    monkeypatch.setattr(maintenance, "REPO", tmp_path)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_environment",
                        lambda *_: {"BYBITSCANNER_PAPER_DB": str(db)})
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_: "d" * 64)
    monkeypatch.setattr(runtime_intent, "http_get", lambda *_a: SimpleNamespace(
        status=200, json=lambda: {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "build_sha": target, "database_identity": "d" * 64,
            "paper_live_safe": True, "robot_admission_ready": True,
        },
    ))
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "BLOCKED: protection uncertain")
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: pytest.fail("must not change running PAPER"))
    assert maintenance.main([
        target, "--resume-installed-editor-only", "--start-paper-after-editor",
    ]) == 2
    assert "active_PAPER_recovery_owner_auto_authority_unproven" in capsys.readouterr().out


def test_gitless_full_start_unproven_runtime_does_not_skip_recovery(monkeypatch):
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target = "a" * 40
    monkeypatch.setattr(release, "verify_release", lambda *_args, **_kw: target)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "BLOCKED: PAPER not proven")
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: "BLOCKED: EDITOR_ONLY freeze unproven")
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_args, **_kw: pytest.fail("must not start"))
    assert maintenance.main([
        target, "--resume-installed-editor-only", "--start-paper-after-editor",
    ]) == 2


@pytest.mark.parametrize("endpoint", (
    "/api/health",
    "/api/robot/protection-health",
    "/api/scanner/status",
    "/api/robot/autopilot",
))
def test_paper_readiness_unreachable_endpoint_blocks(monkeypatch, tmp_path, endpoint):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    payloads = {
        "/api/health": {"ok": True, "component": "paper_backend",
                        "mode": "paper", "paper_live_safe": True,
                        "scanner_acceptance_ready": True,
                        "robot_admission_ready": True},
        "/api/robot/protection-health": {"healthy": True},
        "/api/scanner/status": {"mode": "SCANNER_RUNNING"},
        "/api/robot/autopilot": {"ok": True, "mode": "PAPER_AUTO",
                                 "trading_account_id": {"value": "paper"}},
    }

    def api(url, _timeout):
        path = next(path for path in payloads if url.endswith(path))
        if path == endpoint:
            raise runtime_intent.Unreachable("connection refused")
        return SimpleNamespace(status=200, json=lambda: payloads[path])

    monkeypatch.setattr(runtime_intent, "http_get", api)
    result = maintenance._paper_full_readiness(
        root=tmp_path, env_file=None, readiness=lambda: True,
    )
    assert result.startswith("BLOCKED: PAPER core started but")


@pytest.mark.parametrize("endpoint", (
    "/api/health",
    "/api/robot/protection-health",
    "/api/scanner/status",
    "/api/robot/autopilot",
))
@pytest.mark.parametrize("malformed", (None, [], "not-an-object"))
def test_paper_readiness_rejects_malformed_http_json(monkeypatch, tmp_path, endpoint, malformed):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    payloads = {
        "/api/health": {"ok": True, "component": "paper_backend",
                        "mode": "paper", "paper_live_safe": True,
                        "scanner_acceptance_ready": True,
                        "robot_admission_ready": True, "build_sha": "a" * 40},
        "/api/robot/protection-health": {"healthy": True},
        "/api/scanner/status": {"mode": "SCANNER_RUNNING"},
        "/api/robot/autopilot": {"ok": True, "mode": "PAPER_AUTO",
                                 "trading_account_id": {"value": "paper"}},
    }

    def api(url, _timeout):
        path = next(path for path in payloads if url.endswith(path))
        body = malformed if path == endpoint else payloads[path]
        return SimpleNamespace(status=200, json=lambda: body)

    monkeypatch.setattr(runtime_intent, "http_get", api)
    result = maintenance._paper_full_readiness(
        root=tmp_path, env_file=None, target="a" * 40, readiness=lambda: True,
    )
    assert result.startswith("BLOCKED: PAPER core started but")


@pytest.mark.parametrize("admission", (False, None, 0, "true"))
def test_full_paper_readiness_requires_canonical_robot_admission(monkeypatch, tmp_path, admission):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    payloads = {
        "/api/health": {
            "ok": True, "component": "paper_backend",
            "mode": "paper", "paper_live_safe": True,
            "scanner_acceptance_ready": True,
            "robot_admission_ready": admission, "build_sha": "a" * 40,
        },
        "/api/robot/protection-health": {"healthy": True},
        "/api/scanner/status": {"mode": "SCANNER_RUNNING"},
        "/api/robot/autopilot": {"ok": True, "mode": "PAPER_AUTO",
                                 "trading_account_id": {"value": "paper"}},
    }

    def api(url, _timeout):
        path = next(path for path in payloads if url.endswith(path))
        return SimpleNamespace(status=200, json=lambda: payloads[path])

    monkeypatch.setattr(runtime_intent, "http_get", api)
    result = maintenance._paper_full_readiness(
        root=tmp_path, env_file=None, target="a" * 40, readiness=lambda: True,
    )
    assert result.startswith("BLOCKED: PAPER core started but")
    assert "readiness not proven" in result



@pytest.mark.parametrize("endpoint,field,invalid", (
    ("/api/health", "ok", False),
    ("/api/health", "component", "unrelated_backend"),
    ("/api/robot/protection-health", "ok", False),
    ("/api/scanner/status", "ok", False),
    ("/api/robot/autopilot", "ok", False),
    ("/api/health", "database_identity", "e" * 64),
    ("/api/health", "database_identity", None),
))
def test_paper_readiness_rejects_unattributed_or_foreign_owner(
    monkeypatch, tmp_path, endpoint, field, invalid,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    identity = "d" * 64
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_a, **_kw: identity)
    payloads = {
        "/api/health": {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "paper_live_safe": True, "robot_admission_ready": True,
            "scanner_acceptance_ready": True,
            "build_sha": "a" * 40, "database_identity": identity,
        },
        "/api/robot/protection-health": {"ok": True, "healthy": True},
        "/api/scanner/status": {"ok": True, "mode": "SCANNER_RUNNING"},
        "/api/robot/autopilot": {"ok": True, "mode": "PAPER_AUTO",
                                 "trading_account_id": {"value": "paper"}},
    }
    def api(url, _timeout):
        path = next(path for path in payloads if url.endswith(path))
        return SimpleNamespace(status=200, json=lambda: payloads[path])

    monkeypatch.setattr(runtime_intent, "http_get", api)
    args = dict(root=tmp_path, env_file=None, target="a" * 40,
                readiness=lambda: True)
    assert maintenance._paper_full_readiness(**args).startswith("READY:")
    payloads[endpoint][field] = invalid
    result = maintenance._paper_full_readiness(**args)
    assert result.startswith("BLOCKED:")
    if field == "database_identity":
        assert "database_identity_unproven" in result
    else:
        assert "readiness not proven" in result



@pytest.mark.parametrize("endpoint,field,bad", (
    ("/api/health", "scanner_acceptance_ready", False),
    ("/api/health", "scanner_acceptance_ready", None),
    ("/api/robot/autopilot", "trading_account_id", {"value": "live"}),
    ("/api/robot/autopilot", "trading_account_id", None),
))
def test_paper_readiness_matches_authorized_start_acceptance(
    monkeypatch, tmp_path, endpoint, field, bad,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    identity = "d" * 64
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_a, **_kw: identity)
    payloads = {
        "/api/health": {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "paper_live_safe": True, "robot_admission_ready": True,
            "scanner_acceptance_ready": True,
            "build_sha": "a" * 40, "database_identity": identity,
        },
        "/api/robot/protection-health": {"ok": True, "healthy": True},
        "/api/scanner/status": {"ok": True, "mode": "SCANNER_RUNNING"},
        "/api/robot/autopilot": {
            "ok": True, "mode": "PAPER_AUTO",
            "trading_account_id": {"value": "paper"},
        },
    }

    def get(url, _timeout):
        key = next(key for key in payloads if url.endswith(key))
        return SimpleNamespace(status=200, json=lambda: payloads[key])

    monkeypatch.setattr(runtime_intent, "http_get", get)
    args = dict(root=tmp_path, env_file=None, readiness=lambda: True,
                target="a" * 40)
    assert maintenance._paper_full_readiness(**args).startswith("READY:")
    payloads[endpoint][field] = bad
    assert maintenance._paper_full_readiness(**args).startswith(
        "BLOCKED: PAPER core started but"
    )


@pytest.mark.parametrize("endpoint,field,bad", (
    ("/api/scanner/status", "ok", False),
    ("/api/robot/autopilot", "ok", False),
    ("/api/robot/autopilot", "trading_account_id", {"value": "live"}),
))
def test_editor_only_probe_requires_proven_frozen_owner(
    monkeypatch, endpoint, field, bad,
):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    target = "a" * 40
    identity = "d" * 64
    payloads = {
        "/api/health": {
            "ok": True, "component": "paper_backend", "mode": "paper",
            "paper_live_safe": True, "build_sha": target,
            "database_identity": identity,
        },
        "/api/scanner/status": {"ok": True, "mode": "SCANNER_STOPPED"},
        "/api/robot/autopilot": {
            "ok": True, "mode": "OFF",
            "trading_account_id": {"value": "paper"},
        },
    }

    def get(url, _timeout):
        key = next(key for key in payloads if url.endswith(key))
        return SimpleNamespace(status=200, json=lambda: payloads[key])

    monkeypatch.setattr(runtime_intent, "http_get", get)
    assert maintenance._editor_backend_ready(target, identity)
    payloads[endpoint][field] = bad
    assert not maintenance._editor_backend_ready(target, identity)


def test_full_gitless_readiness_requires_same_db_telegram(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    target = "a" * 40
    identity = "d" * 64
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_args, **_kw: identity)

    def api(url, _timeout):
        if url.endswith("/api/health"):
            payload = dict(ok=True, component="paper_backend", mode="paper",
                           paper_live_safe=True, robot_admission_ready=True,
                           scanner_acceptance_ready=True,
                           build_sha=target, database_identity=identity)
        elif url.endswith("/api/robot/protection-health"):
            payload = {"ok": True, "healthy": True}
        elif url.endswith("/api/scanner/status"):
            payload = {"ok": True, "mode": "SCANNER_RUNNING"}
        else:
            payload = {"ok": True, "mode": "PAPER_AUTO",
                       "trading_account_id": {"value": "paper"}}
        return SimpleNamespace(status=200, json=lambda: payload)

    monkeypatch.setattr(runtime_intent, "http_get", api)
    telegram_ready = [False]
    monkeypatch.setattr(maintenance, "_editor_telegram_ready",
                        lambda observed: telegram_ready[0] and observed == identity)
    args = dict(root=tmp_path, env_file=None, target=target,
                readiness=lambda: True, require_gitless_telegram=True)
    assert maintenance._paper_full_readiness(**args).startswith(
        "BLOCKED: Gitless_PAPER_Telegram_or_database_identity_unproven"
    )
    telegram_ready[0] = True
    assert maintenance._paper_full_readiness(**args).startswith("READY:")


@pytest.mark.parametrize("http_status, worker_status, same_identity, expected", (
    (200, "ready", True, "READY"),
    (503, "not_ready", True, "NOT_READY"),
    (503, "not_ready", False, "UNPROVEN"),
    (200, "ready", False, "UNPROVEN"),
    (503, "ready", True, "UNPROVEN"),
    (200, "not_ready", True, "UNPROVEN"),
    (500, "not_ready", True, "UNPROVEN"),
))
def test_release_component_status_does_not_conflate_core_with_telegram(
    monkeypatch, tmp_path, http_status, worker_status, same_identity, expected,
):
    from tools import paper_maintenance as maintenance, runtime_intent

    target, identity = "a" * 40, "d" * 64
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_args, **_kw: identity)
    calls = []
    payloads = {
        "/api/health": dict(ok=True, component="paper_backend", mode="paper",
                            paper_live_safe=True, robot_admission_ready=True,
                            scanner_acceptance_ready=True, build_sha=target,
                            database_identity=identity),
        "/api/robot/protection-health": dict(ok=True, healthy=True),
        "/api/scanner/status": dict(ok=True, mode="SCANNER_RUNNING"),
        "/api/robot/autopilot": dict(ok=True, mode="PAPER_AUTO",
                                    trading_account_id={"value": "paper"}),
    }

    def get(url, _timeout):
        calls.append(url)
        if url.endswith(":8766/health"):
            payload = dict(component="telegram_monitoring", status=worker_status,
                           database_identity=identity if same_identity else "c" * 64)
            return SimpleNamespace(status=http_status, json=lambda: payload)
        payload = next(value for path, value in payloads.items() if url.endswith(path))
        return SimpleNamespace(status=200, json=lambda: payload)

    monkeypatch.setattr(runtime_intent, "http_get", get)
    report = {}
    args = dict(root=tmp_path, env_file=None, target=target,
                require_gitless_telegram=True, component_report=report)
    result = maintenance._paper_full_readiness(**args, readiness=lambda: True)
    assert report == dict(paper_core="READY", telegram=expected)
    assert result.startswith("READY:") == (expected == "READY")
    assert sum(url.endswith(":8766/health") for url in calls) == 1

    # A Telegram outage must never conceal failure of the canonical durable
    # Robot gate or turn it into trading readiness.
    calls.clear()
    result = maintenance._paper_full_readiness(**args, readiness=lambda: False)
    assert result.startswith("BLOCKED:")
    assert report == dict(paper_core="UNPROVEN", telegram="UNPROVEN")
    assert not any(url.endswith(":8766/health") for url in calls)


def test_full_gitless_readiness_rejects_wrong_backend_db_even_with_telegram(monkeypatch, tmp_path):
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as runtime_intent

    target = "a" * 40
    monkeypatch.setattr(runtime_intent, "expected_database_identity",
                        lambda *_args, **_kw: "d" * 64)
    def api(url, _timeout):
        payload = (
            {"ok": True, "component": "paper_backend", "mode": "paper",
             "paper_live_safe": True, "robot_admission_ready": True,
             "scanner_acceptance_ready": True,
             "build_sha": target, "database_identity": "e" * 64}
            if url.endswith("/api/health") else
            {"ok": True, "healthy": True} if url.endswith("/api/robot/protection-health") else
            {"ok": True, "mode": "SCANNER_RUNNING"} if url.endswith("/api/scanner/status") else
            {"ok": True, "mode": "PAPER_AUTO",
             "trading_account_id": {"value": "paper"}}
        )
        return SimpleNamespace(status=200, json=lambda: payload)
    monkeypatch.setattr(runtime_intent, "http_get", api)
    monkeypatch.setattr(maintenance, "_editor_telegram_ready",
                        lambda *_: pytest.fail("wrong backend DB must block before Telegram"))
    result = maintenance._paper_full_readiness(
        root=tmp_path, env_file=None, target=target,
        readiness=lambda: True, require_gitless_telegram=True,
    )
    assert result.startswith("BLOCKED: Gitless_PAPER_Telegram_or_database_identity_unproven")


def test_exceptional_gitless_receipt_reuses_original_protected_handoff(
    monkeypatch, tmp_path,
):
    import json
    import tools.paper_maintenance as maintenance
    import tools.paper_interrupted_stop_recovery as recovery
    import tools.vps_release_identity as release
    from tools.vps_gitless_release_activate import ActivationBlocked

    target, old = "a" * 40, "b" * 40
    journal_root = tmp_path / "transactions"
    journal = journal_root / target
    journal.mkdir(parents=True, mode=0o700)
    journal_root.chmod(0o700)
    journal.chmod(0o700)
    blobs = {
        "terminal/runtime/paper_http_server.py": "c" * 40,
        "tools/vps_release_identity.py": "d" * 40,
    }
    for filename, sha in (("old.json", old), ("target.json", target)):
        path = journal / filename
        path.write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
        path.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)
    stop = journal_root / (".stop-invoked-" + recovery.PRIOR_TARGET)
    stop.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    stop.chmod(0o600)
    for phase in ("handoff-proven", "backend-exited"):
        receipt = journal_root / (
            recovery.MARKER_PREFIX + phase + "-" + recovery.PRIOR_TARGET
        )
        receipt.write_text(target + "\n")
        receipt.chmod(0o600)
    monkeypatch.setattr(release, "verify_release", lambda *_args: target)

    maintenance._complete_stop_intent(journal_root, target, uid=os.getuid())
    ready = journal / "editor-ready"
    assert ready.read_bytes() == target.encode()
    assert ready.stat().st_mode & 0o777 == 0o600
    maintenance._complete_stop_intent(journal_root, target, uid=os.getuid())
    assert ready.read_bytes() == target.encode()

    ready.unlink()
    monkeypatch.setattr(release, "verify_release", lambda *_args: old)
    with pytest.raises(ActivationBlocked, match="exceptional_editor_receipt_proof_unproven"):
        maintenance._complete_stop_intent(journal_root, target, uid=os.getuid())
    assert not ready.exists()

    monkeypatch.setattr(release, "verify_release", lambda *_args: target)
    handoff = journal_root / (
        recovery.MARKER_PREFIX + "handoff-proven-" + recovery.PRIOR_TARGET
    )
    handoff.unlink()
    with pytest.raises(ActivationBlocked, match="exceptional_editor_receipt_proof_unproven"):
        maintenance._complete_stop_intent(journal_root, target, uid=os.getuid())
    assert not ready.exists()


def test_historical_legacy_stop_remains_proven_across_release_upgrade(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as m
    import tools.paper_interrupted_stop_recovery as legacy
    import tools.vps_release_identity as release

    root, _, transactions, _, installed = _proven_exceptional_prior_stop(
        monkeypatch, tmp_path,
    )
    m._complete_stop_intent(transactions, installed, uid=os.geteuid())
    assert (transactions / installed / "editor-ready").read_bytes() == installed.encode()
    monkeypatch.setattr(release, "verify_release", lambda *_: "a" * 40)
    assert m._proven_prior_exceptional_completion(
        transactions, legacy.PRIOR_TARGET, root=root, uid=os.geteuid(),
    )


def test_new_handoff_ready_receipt_seals_original_stop_without_replay(
    monkeypatch, tmp_path,
):
    import json
    from tools import paper_maintenance as m
    import tools.paper_stopped_approved_recovery as partial
    import tools.paper_interrupted_stop_recovery as legacy
    import tools.vps_release_identity as release
    from tools.vps_gitless_release_activate import ActivationBlocked

    root, _, transactions, _, old = _proven_exceptional_prior_stop(
        monkeypatch, tmp_path,
    )
    uid = os.geteuid()
    m._complete_stop_intent(transactions, old, uid=uid)
    target = "a" * 40
    journal = transactions / target
    journal.mkdir(mode=0o700)
    blobs = {
        "terminal/runtime/paper_http_server.py": "c" * 40,
        "tools/vps_release_identity.py": "d" * 40,
    }
    for name, sha in (("old.json", old), ("target.json", target)):
        path = journal / name
        path.write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
        path.chmod(0o600)
    units = journal / "units.json"
    units.write_text("{}")
    units.chmod(0o600)
    marker = transactions / (".stop-invoked-" + partial.PRIOR_TARGET)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    for phase in ("handoff-attempt", "backend-exited", "handoff-proven"):
        receipt = transactions / (
            partial.MARKER_PREFIX + phase + "-" + partial.PRIOR_TARGET
        )
        receipt.write_text(target + "\n")
        receipt.chmod(0o600)

    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    assert not m._proven_prior_exceptional_completion(
        transactions, partial.PRIOR_TARGET, root=root, uid=uid,
    )
    m._complete_stop_intent(transactions, target, uid=uid)
    assert (journal / "editor-ready").read_bytes() == target.encode()
    for prior in (legacy.PRIOR_TARGET, partial.PRIOR_TARGET):
        assert m._proven_prior_exceptional_completion(
            transactions, prior, root=root, uid=uid,
        )
    monkeypatch.setattr(release, "verify_release", lambda *_: "b" * 40)
    for prior in (legacy.PRIOR_TARGET, partial.PRIOR_TARGET):
        assert m._proven_prior_exceptional_completion(
            transactions, prior, root=root, uid=uid,
        )
    # A tampered receipt cannot be accepted, even with the correct SHA.
    (journal / "editor-ready").unlink()
    exited = transactions / (
        partial.MARKER_PREFIX + "backend-exited-" + partial.PRIOR_TARGET
    )
    exited.unlink()
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    assert not m._proven_prior_exceptional_completion(
        transactions, partial.PRIOR_TARGET, root=root, uid=uid,
    )
    with pytest.raises(ActivationBlocked, match="exceptional_editor_receipt_proof_unproven"):
        m._complete_stop_intent(transactions, target, uid=uid)


def test_monolith_staged_update_auto_uses_sealed_frontend_before_paper_start(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance

    target = "a" * 40
    stage = tmp_path / "stage"
    bundle = stage / "terminal/frontend/dist"
    bundle.mkdir(parents=True)
    (bundle / "frontend-release.json").write_text("{}", encoding="utf-8")
    calls = []

    def update(*args, **kwargs):
        calls.append(("update", kwargs.get("frontend_bundle")))
        return "READY: EDITOR_ONLY"

    def start(*args, **kwargs):
        calls.append(("start", kwargs.get("editor_status")))
        return "READY: PAPER"

    monkeypatch.setattr(maintenance, "deploy_staged_editor_only", update)
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor", start)
    assert maintenance.main([
        target, "--staged-gitless-editor-only", str(stage),
        "--start-paper-after-editor",
    ]) == 0
    assert calls == [("update", bundle), ("start", "READY: EDITOR_ONLY")]
    assert capsys.readouterr().out == "READY: PAPER\n"


def test_monolith_frontend_failure_never_starts_paper(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance

    target = "a" * 40
    stage = tmp_path / "stage"
    bundle = stage / "terminal/frontend/dist"
    bundle.mkdir(parents=True)
    (bundle / "frontend-release.json").write_text("{}", encoding="utf-8")
    calls = []

    def blocked(*args, **kwargs):
        calls.append(kwargs["frontend_bundle"])
        return "BLOCKED: frontend_publication_unproven"

    monkeypatch.setattr(maintenance, "deploy_staged_editor_only", blocked)
    monkeypatch.setattr(
        maintenance, "start_installed_paper_from_editor",
        lambda *args, **kwargs: pytest.fail("PAPER start after failed frontend"),
    )
    assert maintenance.main([
        target, "--staged-gitless-editor-only", str(stage),
        "--start-paper-after-editor",
    ]) == 2
    assert calls == [bundle]
    assert capsys.readouterr().out == "BLOCKED: frontend_publication_unproven\n"


def test_frontend_only_command_requires_editor_proof_and_never_replays_stop(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_terminal_frontend_publish as frontend
    from tools import vps_release_identity as identity

    target = "a" * 40
    calls = []
    monkeypatch.setattr(identity, "verify_release", lambda root: target)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *args: "f" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *args: True)
    monkeypatch.setattr(frontend, "inspect_bundle",
                        lambda bundle, sha: calls.append(("inspect", bundle, sha)))
    monkeypatch.setattr(frontend, "publish_frontend",
                        lambda sha, **kw: calls.append(("publish", sha, kw))
                        or "FRONTEND_READY: test")
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *args, **kw: pytest.fail("frontend-only must not resume services"))
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *args, **kw: pytest.fail("frontend-only must not deploy"))
    bundle = tmp_path / "dist"
    assert maintenance.main([
        target, "--publish-frontend-only", "--frontend-bundle", str(bundle),
        "--frontend-current-index-sha256", "b" * 64,
    ]) == 0
    assert [row[0] for row in calls] == ["inspect", "publish"]
    assert capsys.readouterr().out == "FRONTEND_READY: test\n"


def test_frontend_only_refuses_unproven_editor_without_touching_assets(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_terminal_frontend_publish as frontend
    from tools import vps_release_identity as identity

    monkeypatch.setattr(identity, "verify_release", lambda root: "a" * 40)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze", lambda *args: "f" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready", lambda *args: False)
    monkeypatch.setattr(frontend, "publish_frontend",
                        lambda *args, **kw: pytest.fail("no UI mutation without editor proof"))
    assert maintenance.main([
        "a" * 40, "--publish-frontend-only", "--frontend-bundle", str(tmp_path),
    ]) == 2
    assert "BLOCKED: frontend_only_preflight_or_publication" in capsys.readouterr().out


def test_staged_ui_preflight_blocks_before_stop_without_exact_bundle(
    tmp_path, monkeypatch,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    root, stage, tx = (tmp_path / name for name in ("root", "stage", "transactions"))
    for path in (root, stage, tx):
        path.mkdir()
    monkeypatch.setattr(identity, "verify_release", lambda *args: "b" * 40)
    called = []
    status = maintenance.deploy_staged_editor_only(
        "a" * 40, stage=stage, root=root, transactions=tx,
        frontend_bundle=tmp_path / "missing",
        stop=lambda *_: called.append("stop"),
        preflight=lambda *_args, **_kw: called.append("preflight"),
    )
    assert status.startswith("BLOCKED: frontend_preflight_unproven")
    assert called == []


# Regression: sealed recovery after confirmed STOP without a deploy stage.
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import paper_abandoned_stop_recovery as recovery

OLD = "a" * 40
TARGET = "b" * 40
IDENTITY = "c" * 64


@pytest.fixture
def abandoned_stop_case(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as release

    journal = tmp_path / "transactions"
    journal.mkdir(mode=0o700)
    (journal / ".release.lock").write_bytes(b"")
    (journal / ".release.lock").chmod(0o600)
    (journal / (".stop-invoked-" + TARGET)).write_bytes(
        b"STOP_INVOKED; not install authorization\\n")
    (journal / (".stop-confirmed-" + TARGET)).write_bytes(
        f"CANONICAL_ALL_STOP_CONFIRMED:{OLD}:{TARGET}\n".encode("ascii"))
    monkeypatch.setattr(recovery, "verify_release", lambda root: OLD)
    monkeypatch.setattr(release, "verify_release", lambda root: OLD)
    monkeypatch.setattr(maintenance, "_confirmed_stop_receipt", lambda *a, **kw: True)
    monkeypatch.setattr(maintenance, "_proven_prior_exceptional_completion",
                        lambda *a, **kw: False)
    return journal


def run(journal, *, runner=None, ready=None, host=None):
    calls = []
    def start(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    result = recovery.recover_abandoned_stop(
        TARGET, OLD, root=Path("/release"), transactions=journal, uid=os.geteuid(),
        runner=runner or start,
        freeze=lambda *_: IDENTITY,
        host_preflight=host or (lambda *a, **kw: None),
        ready=ready or (lambda *a: True),
    )
    return result, calls


def test_exact_stop_recovery_is_once_and_keeps_original_receipts(abandoned_stop_case):
    before = {p.name: p.read_bytes() for p in abandoned_stop_case.glob(".stop-*")}
    status, calls = run(abandoned_stop_case)
    assert status.startswith("READY:")
    assert calls == [["sudo", "-n", "systemctl", "start",
                      "bybitscanner-paper-backend.service"]]
    assert {p.name: p.read_bytes() for p in abandoned_stop_case.glob(".stop-*")} == before
    assert recovery.proven_abandoned_stop(
        abandoned_stop_case, TARGET, root=Path("/release"), uid=os.geteuid())
    ready, calls = run(abandoned_stop_case)
    assert ready.startswith("READY:")
    assert not calls


def test_no_confirmed_stop_never_starts(abandoned_stop_case, monkeypatch):
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_confirmed_stop_receipt",
                        lambda *a, **kw: False)
    with pytest.raises(recovery.AbandonedStopBlocked, match="canonical_STOP_unproven"):
        run(abandoned_stop_case)
    assert not list(abandoned_stop_case.glob(".abandoned-stop-*"))


def test_unknown_result_has_durable_attempt_and_never_retries(abandoned_stop_case):
    count = []
    def unknown(argv, **kwargs):
        count.append(argv)
        raise OSError("transport lost")
    with pytest.raises(recovery.AbandonedStopBlocked, match="outcome_unknown"):
        run(abandoned_stop_case, runner=unknown)
    assert len(count) == 1
    assert (abandoned_stop_case / (".abandoned-stop-attempt-" + TARGET)).is_file()
    assert not (abandoned_stop_case / (".abandoned-stop-restored-" + TARGET)).exists()
    with pytest.raises(recovery.AbandonedStopBlocked, match="prior_recovery_attempt"):
        run(abandoned_stop_case)
    assert len(count) == 1


def test_missing_host_proof_never_writes_attempt(abandoned_stop_case):
    with pytest.raises(recovery.AbandonedStopBlocked, match="host_not_safe"):
        run(abandoned_stop_case, host=lambda *a, **kw: (_ for _ in ()).throw(
            recovery.AbandonedStopBlocked("host_not_safe")))
    assert not list(abandoned_stop_case.glob(".abandoned-stop-*"))


def test_other_unresolved_stop_remains_global_fence(abandoned_stop_case):
    other = "d" * 40
    (abandoned_stop_case / (".stop-invoked-" + other)).write_bytes(b"unresolved")
    with pytest.raises(recovery.AbandonedStopBlocked, match="another_unresolved"):
        run(abandoned_stop_case)
    assert not list(abandoned_stop_case.glob(".abandoned-stop-*"))


def test_target_install_journal_forbids_abandonment(abandoned_stop_case):
    (abandoned_stop_case / TARGET).mkdir()
    with pytest.raises(recovery.AbandonedStopBlocked, match="target_install_journal_exists"):
        run(abandoned_stop_case)


def test_existing_attempt_without_ready_receipt_must_not_replay(abandoned_stop_case):
    attempt, _ = recovery._paths(abandoned_stop_case, TARGET)
    attempt.write_bytes(recovery._receipt_payload(OLD, TARGET))
    with pytest.raises(recovery.AbandonedStopBlocked, match="prior_recovery_attempt"):
        run(abandoned_stop_case)


def test_dual_stopped_telegram_then_backend_exactly_once(abandoned_stop_case, monkeypatch):
    from tools import paper_maintenance as maintenance
    telegram_ready = [False]
    monkeypatch.setattr(maintenance, "_editor_telegram_ready", lambda *_: telegram_ready[0])
    commands = []
    def start(argv, **kwargs):
        commands.append(argv)
        if argv[-1] == "bybitscanner-telegram.service":
            telegram_ready[0] = True
        return SimpleNamespace(returncode=0)

    result, _ = run(abandoned_stop_case, runner=start,
                    host=lambda *args, **kwargs: True)
    assert result.startswith("READY:")
    assert commands == [
        ["sudo", "-n", "systemctl", "start", "bybitscanner-telegram.service"],
        ["sudo", "-n", "systemctl", "start", "bybitscanner-paper-backend.service"],
    ]
    assert recovery.proven_abandoned_stop(
        abandoned_stop_case, TARGET, root=Path("/release"), uid=os.geteuid())
    again, commands_after = run(abandoned_stop_case)
    assert again.startswith("READY:")
    assert commands_after == []


def test_dual_stopped_telegram_health_failure_fences_backend(abandoned_stop_case, monkeypatch):
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_editor_telegram_ready", lambda *_: False)
    calls = []
    def start(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)

    with pytest.raises(recovery.AbandonedStopBlocked,
                       match="telegram_postcondition_unproven_no_retry"):
        run(abandoned_stop_case, runner=start,
            host=lambda *args, **kwargs: True)
    assert [x[-1] for x in calls] == ["bybitscanner-telegram.service"]
    assert not (abandoned_stop_case / (".abandoned-stop-restored-" + TARGET)).exists()
    with pytest.raises(recovery.AbandonedStopBlocked,
                       match="prior_recovery_attempt_outcome_unknown_no_retry"):
        run(abandoned_stop_case)


def test_dual_stopped_telegram_unknown_result_never_restarts(abandoned_stop_case):
    commands = []
    def missing_reply(argv, **kwargs):
        commands.append(argv)
        raise OSError("unknown start outcome")

    with pytest.raises(recovery.AbandonedStopBlocked,
                       match="telegram_start_outcome_unknown_no_retry"):
        run(abandoned_stop_case, runner=missing_reply,
            host=lambda *args, **kwargs: True)
    assert [x[-1] for x in commands] == ["bybitscanner-telegram.service"]
    assert (abandoned_stop_case / (".abandoned-stop-attempt-" + TARGET)).is_file()
    with pytest.raises(recovery.AbandonedStopBlocked,
                       match="prior_recovery_attempt_outcome_unknown_no_retry"):
        run(abandoned_stop_case)


def test_dual_stopped_telegram_failed_start_never_reaches_backend(abandoned_stop_case):
    calls = []
    def failed(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=1)
    with pytest.raises(recovery.AbandonedStopBlocked,
                       match="telegram_start_failed_no_retry"):
        run(abandoned_stop_case, runner=failed,
            host=lambda *args, **kwargs: True)
    assert len(calls) == 1
    assert calls[0][-1] == "bybitscanner-telegram.service"


def test_resume_seals_editor_before_main_gateway_health_failure(tmp_path, monkeypatch, capsys):
    """A healthy Editor is durable even if independent MAIN is temporarily unavailable."""
    from tools import paper_maintenance as maintenance
    from tools import vps_manual_main_gateway as gateway

    root = tmp_path / "release"
    for name in (
        "deploy/systemd/bybitscanner-manual-main-read.service",
        "deploy/terminal_ingress/nginx-authenticated.conf",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test")
    target = "a" * 40
    events = []
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_args, **_kw: "READY: EDITOR_ONLY")
    monkeypatch.setattr(maintenance, "_complete_stop_intent",
                        lambda *_args, **_kw: events.append("editor-ready"))

    def unavailable(*_args, **_kw):
        events.append("gateway")
        raise gateway.MainGatewayBlocked("main_gateway_health_unavailable")

    monkeypatch.setattr(gateway, "prepare_gateway", unavailable)
    assert maintenance.main([target, "--resume-installed-editor-only"]) == 2
    assert events == ["editor-ready", "gateway"]
    assert "main_gateway_health_unavailable" in capsys.readouterr().out


def test_editor_update_self_stage_fetches_exact_stable_before_any_stop(tmp_path, monkeypatch):
    """Same monolith prepares an exact checkout without touching PAPER runtime."""
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, target = "a" * 40, "b" * 40
    stage_parent = tmp_path / "stages"
    stage_parent.mkdir()
    source = stage_parent / ("bybitscanner-stage-git-" + old[:7])
    source.mkdir()
    (source / ".git").write_text("gitdir: protected previous worktree")
    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(identity, "verify_release", lambda _root: old)
    manifests = []
    monkeypatch.setattr(identity, "create_manifest",
                        lambda path, sha: (manifests.append((path, sha)), {"build_sha": sha})[1])
    calls = []

    def git(argv, **kwargs):
        calls.append(argv[3:])
        if argv[3:] == ["rev-parse", "--verify", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout=old)
        if argv[3:] == ["remote", "get-url", "origin"]:
            return SimpleNamespace(returncode=0, stdout="https://github.com/svobodaXXI/BybitScanner.git")
        if argv[3:] == ["rev-parse", "--verify", "FETCH_HEAD"]:
            return SimpleNamespace(returncode=0, stdout=target)
        if argv[3:5] == ["worktree", "add"]:
            Path(argv[-2]).mkdir()
        return SimpleNamespace(returncode=0, stdout="")

    stage = maintenance._prepare_approved_editor_stage(
        target, root=root, parent=stage_parent, runner=git, trusted_uid=os.geteuid(),
    )
    assert stage == stage_parent / ("bybitscanner-stage-git-" + target)
    assert ["fetch", "--no-tags", "--quiet", "origin",
            "refs/heads/stable/adfb50b-forward"] in calls
    assert ["worktree", "add", "--detach", str(stage), target] in calls
    assert manifests == [(stage, target)]


def test_editor_update_reuses_proven_rotated_git_source_without_installed_sha_stage(
    tmp_path, monkeypatch,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, rotated, target = "a" * 40, "c" * 40, "b" * 40
    parent = tmp_path / "stages"
    parent.mkdir()
    source = parent / ("bybitscanner-stage-git-" + rotated)
    source.mkdir()
    (source / ".git").write_text("gitdir: root-protected rotating worktree")
    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(identity, "verify_release", lambda _root: old)
    monkeypatch.setattr(
        identity, "create_manifest",
        lambda _path, sha: {"build_sha": sha},
    )
    calls = []

    def git(argv, **kwargs):
        calls.append(argv[3:])
        if argv[3:] == ["rev-parse", "--verify", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout=rotated)
        if argv[3:] == ["remote", "get-url", "origin"]:
            return SimpleNamespace(
                returncode=0,
                stdout="https://github.com/svobodaXXI/BybitScanner.git",
            )
        if argv[3:] == ["rev-parse", "--verify", "FETCH_HEAD"]:
            return SimpleNamespace(returncode=0, stdout=target)
        if argv[3:5] == ["worktree", "add"]:
            Path(argv[-2]).mkdir()
        return SimpleNamespace(returncode=0, stdout="")

    stage = maintenance._prepare_approved_editor_stage(
        target, root=root, parent=parent, runner=git, trusted_uid=os.geteuid(),
    )
    assert stage == parent / ("bybitscanner-stage-git-" + target)
    assert ["rev-parse", "--verify", "HEAD"] in calls
    assert ["fetch", "--no-tags", "--quiet", "origin",
            "refs/heads/stable/adfb50b-forward"] in calls
    assert ["worktree", "add", "--detach", str(stage), target] in calls
    assert source.is_dir()


def test_editor_update_rotated_stage_wrong_commit_blocks_without_new_checkout(
    tmp_path, monkeypatch,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, candidate, target = "a" * 40, "c" * 40, "b" * 40
    parent = tmp_path / "stages"
    parent.mkdir()
    source = parent / ("bybitscanner-stage-git-" + candidate)
    source.mkdir()
    (source / ".git").write_text("gitdir: rotated worktree")
    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(identity, "verify_release", lambda _root: old)
    git_calls = []

    def git(argv, **kwargs):
        git_calls.append(argv[3:])
        return SimpleNamespace(returncode=0, stdout=target)

    with pytest.raises(ValueError, match="staging_source_commit_mismatch"):
        maintenance._prepare_approved_editor_stage(
            target, root=root, parent=parent, runner=git,
            trusted_uid=os.geteuid(),
        )
    assert git_calls == [["rev-parse", "--verify", "HEAD"]]
    assert not (parent / ("bybitscanner-stage-git-" + target)).exists()


def test_editor_update_stable_head_changed_blocks_before_worktree(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, target = "a" * 40, "b" * 40
    parent = tmp_path / "stages"
    parent.mkdir()
    source = parent / ("bybitscanner-stage-git-" + old[:7])
    source.mkdir()
    (source / ".git").write_text("gitdir: old checkout")
    monkeypatch.setattr(identity, "verify_release", lambda _root: old)
    calls = []

    def git(argv, **kwargs):
        calls.append(argv[3:])
        if argv[3:] == ["rev-parse", "--verify", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout=old)
        if argv[3:] == ["remote", "get-url", "origin"]:
            return SimpleNamespace(returncode=0, stdout="https://github.com/svobodaXXI/BybitScanner.git")
        if argv[3:] == ["rev-parse", "--verify", "FETCH_HEAD"]:
            return SimpleNamespace(returncode=0, stdout="c" * 40)
        if argv[3:5] == ["merge-base", "--is-ancestor"]:
            return SimpleNamespace(returncode=1, stdout="")
        return SimpleNamespace(returncode=0, stdout="")

    with pytest.raises(ValueError, match="approved_target_not_on_current_stable"):
        maintenance._prepare_approved_editor_stage(
            target, root=tmp_path, parent=parent, runner=git, trusted_uid=os.geteuid(),
        )
    assert not any(parts[:2] == ["worktree", "add"] for parts in calls)
    assert not (parent / ("bybitscanner-stage-git-" + target)).exists()


def test_editor_update_owner_pinned_ancestor_stages_after_stable_moves(
    tmp_path, monkeypatch,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, target, later = "a" * 40, "b" * 40, "c" * 40
    parent = tmp_path / "stages"
    parent.mkdir()
    source = parent / ("bybitscanner-stage-git-" + old[:7])
    source.mkdir()
    (source / ".git").write_text("gitdir: protected previous worktree")
    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(identity, "verify_release", lambda _root: old)
    monkeypatch.setattr(identity, "create_manifest",
                        lambda _path, sha: {"build_sha": sha})
    calls = []

    def git(argv, **kwargs):
        args = argv[3:]
        calls.append(args)
        if args == ["rev-parse", "--verify", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout=old)
        if args == ["remote", "get-url", "origin"]:
            return SimpleNamespace(
                returncode=0, stdout="https://github.com/svobodaXXI/BybitScanner.git",
            )
        if args == ["rev-parse", "--verify", "FETCH_HEAD"]:
            return SimpleNamespace(returncode=0, stdout=later)
        if args == ["merge-base", "--is-ancestor", target, later]:
            return SimpleNamespace(returncode=0, stdout="")
        if args[:2] == ["worktree", "add"]:
            Path(args[-2]).mkdir()
        return SimpleNamespace(returncode=0, stdout="")

    result = maintenance._prepare_approved_editor_stage(
        target, root=root, parent=parent, runner=git, trusted_uid=os.geteuid(),
    )
    assert result == parent / ("bybitscanner-stage-git-" + target)
    assert ["merge-base", "--is-ancestor", target, later] in calls
    assert ["worktree", "add", "--detach", str(result), target] in calls


def test_installed_frontend_exact_receipt_requires_index_and_assets(
    tmp_path,
):
    from tools import paper_maintenance as maintenance
    from tools.vps_terminal_frontend_publish import RECEIPT
    import hashlib
    import json

    target = "a" * 40
    webroot = tmp_path / "webroot"
    assets = webroot / "assets"
    assets.mkdir(parents=True)
    (assets / "app.js").write_text("console.log('loaded')")
    html = b'<script src="/assets/app.js"></script>'
    (webroot / "index.html").write_bytes(html)
    (webroot / RECEIPT).write_text(json.dumps({
        "source_sha": target,
        "index_sha256": hashlib.sha256(html).hexdigest(),
        "previous_index_sha256": "b" * 64,
    }))
    assert maintenance._installed_frontend_exact_receipt(
        target, webroot=webroot, trusted_uid=os.geteuid(),
    )
    assert not maintenance._installed_frontend_exact_receipt(
        "c" * 40, webroot=webroot, trusted_uid=os.geteuid(),
    )
    (webroot / "index.html").write_text("modified without receipt")
    assert not maintenance._installed_frontend_exact_receipt(
        target, webroot=webroot, trusted_uid=os.geteuid(),
    )
    (webroot / "index.html").write_bytes(html)
    (assets / "app.js").unlink()
    assert not maintenance._installed_frontend_exact_receipt(
        target, webroot=webroot, trusted_uid=os.geteuid(),
    )
    # Even with a matching index digest, reject path traversal in the HTML.
    tampered = b'<script src="/assets/../../secret.js"></script>'
    (webroot / "index.html").write_bytes(tampered)
    (webroot / RECEIPT).write_text(json.dumps({
        "source_sha": target,
        "index_sha256": hashlib.sha256(tampered).hexdigest(),
        "previous_index_sha256": "b" * 64,
    }))
    assert not maintenance._installed_frontend_exact_receipt(
        target, webroot=webroot, trusted_uid=os.geteuid(),
    )


def test_monolith_no_stage_update_restores_frontend_without_stop(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_terminal_frontend_publish as publish
    from tools import vps_release_identity as identity

    sha = "a" * 40
    stage = tmp_path / "stage"
    bundle = stage / "terminal/frontend/dist"
    root = tmp_path / "installed"
    root.mkdir()
    done = {"frontend": False}
    calls = []
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_a: None)
    monkeypatch.setattr(maintenance, "_installed_frontend_exact_receipt",
                        lambda *_a: done["frontend"])
    monkeypatch.setattr(maintenance, "_verified_installed_frontend_stage",
                        lambda *_a: stage)
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda _sha, *, stage, force_build: (
                            calls.append(("bundle", force_build)), bundle
                        )[1])
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: (
                            calls.append(("editor", sha)), "READY: editor"
                        )[1])
    monkeypatch.setattr(maintenance, "_complete_stop_intent",
                        lambda *_a, **_kw: None)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_a, **_kw: "b" * 64)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready",
                        lambda *_a, **_kw: True)
    monkeypatch.setattr(publish, "inspect_bundle",
                        lambda *_a, **_kw: None)
    def publish_once(*_args, **_kwargs):
        calls.append(("publish", sha))
        done["frontend"] = True
        return "FRONTEND_READY: exact"
    monkeypatch.setattr(publish, "publish_frontend", publish_once)
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("no STOP for installed release"))
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: pytest.fail("no PAPER START on update"))
    assert maintenance.main([sha, "--action", "update"]) == 0
    assert calls == [("bundle", True), ("editor", sha), ("publish", sha)]
    assert "READY: already installed exact release and frontend restored" in capsys.readouterr().out



def test_active_paper_same_sha_frontend_recovery_has_no_stop_or_restart(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_terminal_frontend_publish as publish
    from tools import vps_release_identity as identity

    sha = "a" * 40
    root = tmp_path / "installed"
    root.mkdir()
    bundle = tmp_path / "sealed-dist"
    done = {"frontend": False}
    calls = []
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage", lambda *_a: None)
    monkeypatch.setattr(maintenance, "_installed_frontend_exact_receipt",
                        lambda *_a: done["frontend"])
    monkeypatch.setattr(maintenance, "_verified_installed_frontend_stage",
                        lambda *_a: tmp_path / "trusted-stage")
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda *_a, **_kw: bundle)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: PAPER_AUTO / Robot / protection")
    monkeypatch.setattr(publish, "inspect_bundle",
                        lambda b, s: calls.append(("inspect", b, s)))
    def publish_once(s, **kw):
        calls.append(("publish", s, kw["bundle"]))
        done["frontend"] = True
        return "FRONTEND_READY: exact"
    monkeypatch.setattr(publish, "publish_frontend", publish_once)
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: pytest.fail("must not resume live PAPER"))
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("must not STOP live PAPER"))
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: pytest.fail("must not START live PAPER"))
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_a, **_kw: pytest.fail("must not deploy Gitless release"))
    assert maintenance.main([sha, "--action", "update-and-start"]) == 0
    assert calls == [("inspect", bundle, sha), ("publish", sha, bundle)]
    assert "active PAPER preserved" in capsys.readouterr().out


def test_active_paper_same_sha_frontend_publish_failure_preserves_runtime(
    tmp_path, monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_terminal_frontend_publish as publish
    from tools import vps_release_identity as identity

    sha = "a" * 40
    root = tmp_path / "installed"
    root.mkdir()
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage", lambda *_a: None)
    monkeypatch.setattr(maintenance, "_installed_frontend_exact_receipt", lambda *_a: False)
    monkeypatch.setattr(maintenance, "_verified_installed_frontend_stage",
                        lambda *_a: tmp_path / "trusted-stage")
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda *_a, **_kw: tmp_path / "sealed-dist")
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: PAPER_AUTO / Robot / protection")
    monkeypatch.setattr(publish, "inspect_bundle", lambda *_a: None)
    monkeypatch.setattr(publish, "publish_frontend",
                        lambda *_a, **_kw: (_ for _ in ()).throw(
                            publish.FrontendPublishBlocked("index changed")))
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: pytest.fail("must not resume live PAPER"))
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("must not STOP live PAPER"))
    assert maintenance.main([sha, "--action", "update-and-start"]) == 2
    assert "BLOCKED: active_PAPER_frontend_publication" in capsys.readouterr().out


def test_monolith_no_stage_update_does_not_claim_complete_without_frontend(
    monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance

    target = "a" * 40
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda _target: None)
    monkeypatch.setattr(maintenance, "_installed_frontend_exact_receipt",
                        lambda _target: False)
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: pytest.fail("must not claim READY"))
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: pytest.fail("must not start PAPER"))
    assert maintenance.main([target, "--action", "update-and-start"]) == 2
    assert "installed_frontend_recovery_preflight_unproven" in capsys.readouterr().out


def test_editor_update_existing_target_never_prepares_stage(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    target = "a" * 40
    monkeypatch.setattr(identity, "verify_release", lambda _root: target)
    assert maintenance._prepare_approved_editor_stage(
        target, root=tmp_path, parent=tmp_path, trusted_uid=os.geteuid(),
        runner=lambda *_args, **_kw: pytest.fail("no git when already installed"),
    ) is None


def test_editor_update_cli_delegates_to_existing_monolith_once(monkeypatch, capsys):
    from tools import paper_maintenance as maintenance

    target = "b" * 40
    stage = Path("/nonexistent/approved-gitless-stage-for-test")
    steps = []
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda sha: (steps.append(("stage", sha)), stage)[1])
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda _sha, *, stage: None)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda sha, **kwargs: (
                            steps.append(("monolith", sha, kwargs["stage"])),
                            "READY: EDITOR_ONLY"
                        )[1])
    assert maintenance.main([target, "--update-editor-only-from-stable"]) == 0
    assert steps == [("stage", target), ("monolith", target, stage)]
    assert "READY: EDITOR_ONLY" in capsys.readouterr().out


def test_editor_update_cli_rejects_competing_mode_before_staging(monkeypatch):
    from tools import paper_maintenance as maintenance

    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_: pytest.fail("must not stage conflicting options"))
    with pytest.raises(SystemExit) as exc:
        maintenance.main(["a" * 40, "--update-editor-only-from-stable",
                          "--resume-installed-editor-only"])
    assert exc.value.code == 2


def test_editor_update_seals_changed_frontend_before_stop(tmp_path, monkeypatch):
    """A Vite build is pinned to target and only run when UI sources changed."""
    import json
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity
    from tools.vps_terminal_frontend_publish import inspect_bundle

    target = "b" * 40
    stage = tmp_path / "stage"
    frontend = stage / "terminal/frontend"
    frontend.mkdir(parents=True)
    previous = {"build_sha": "a" * 40, "blobs": {"terminal/frontend/src/main.tsx": "a" * 40}}
    next_manifest = {"build_sha": target, "blobs": {"terminal/frontend/src/main.tsx": "b" * 40}}
    monkeypatch.setattr(activate, "_trusted_file", lambda *_args: b"unused")
    monkeypatch.setattr(activate, "_manifest", lambda _: previous)
    monkeypatch.setattr(identity, "create_manifest", lambda _path, _sha: next_manifest)
    commands = []

    def runner(argv, **_kwargs):
        commands.append(tuple(argv))
        if argv[:2] == ["npm", "run"]:
            bundle = frontend / "dist"
            (bundle / "assets").mkdir(parents=True)
            (bundle / "index.html").write_text('<script src="/assets/app.js"></script>')
            (bundle / "assets/app.js").write_text("console.log('editor')")
        return SimpleNamespace(returncode=0)

    bundle = maintenance._prepare_editor_frontend_bundle(
        target, stage=stage, runner=runner,
    )
    assert bundle == frontend / "dist"
    assert commands == [("npm", "ci", "--ignore-scripts"), ("npm", "run", "build")]
    assert inspect_bundle(bundle, target)["assets/app.js"]
    assert json.loads((bundle / "frontend-release.json").read_text())["source_sha"] == target


def test_editor_update_unavailable_build_fails_before_monolith(tmp_path, monkeypatch, capsys):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity

    target = "b" * 40
    stage = tmp_path / "stage"
    (stage / "terminal/frontend").mkdir(parents=True)
    monkeypatch.setattr(activate, "_trusted_file", lambda *_args: b"unused")
    monkeypatch.setattr(activate, "_manifest", lambda _: {
        "build_sha": "a" * 40, "blobs": {"terminal/frontend/src/main.tsx": "a" * 40}
    })
    monkeypatch.setattr(identity, "create_manifest", lambda _path, _sha: {
        "build_sha": target, "blobs": {"terminal/frontend/src/main.tsx": "b" * 40}
    })
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage", lambda _sha: stage)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_args, **_kwargs: pytest.fail("never STOP on UI build failure"))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kw: SimpleNamespace(returncode=127))
    assert maintenance.main([target, "--update-editor-only-from-stable"]) == 2
    result = capsys.readouterr().out
    assert "approved_editor_frontend_preflight_unproven" in result
    assert "no STOP attempted" in result


def test_editor_update_skips_build_if_frontend_sources_unchanged(tmp_path, monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity

    sha = "a" * 40
    same = {"build_sha": sha, "blobs": {"terminal/frontend/src/main.tsx": sha}}
    monkeypatch.setattr(activate, "_trusted_file", lambda *_args: b"unused")
    monkeypatch.setattr(activate, "_manifest", lambda _: same)
    monkeypatch.setattr(identity, "create_manifest", lambda _path, _sha: same)
    assert maintenance._prepare_editor_frontend_bundle(
        sha, stage=tmp_path, runner=lambda *_args, **_kw: pytest.fail("no npm"),
    ) is None


def test_editor_update_delegates_sealed_frontend_into_existing_monolith(monkeypatch):
    from tools import paper_maintenance as maintenance
    target = "b" * 40
    stage = Path("/unused/exact-stage")
    bundle = stage / "terminal/frontend/dist"
    seen = []
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage", lambda _sha: stage)
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda _sha, *, stage: bundle)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda _sha, **kw: (seen.append(kw["frontend_bundle"]), "READY: editor")[1])
    assert maintenance.main([target, "--update-editor-only-from-stable"]) == 0
    assert seen == [bundle]


# Owner-facing monolith: one exact-SHA action, no manual phase choreography.

def test_monolith_one_action_update_and_start_completes_full_pipeline(monkeypatch, capsys):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, target = "a" * 40, "b" * 40
    stage = Path("/unused/self-preflighted-stage")
    bundle = stage / "terminal/frontend/dist"
    calls = []
    monkeypatch.setattr(identity, "verify_release", lambda *_: old)
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda sha: (calls.append(("stage", sha)), stage)[1])
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda sha, *, stage: (calls.append(("frontend", sha, stage)), bundle)[1])
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda sha, **kw: (
                            calls.append(("deploy", sha, kw["stage"], kw["frontend_bundle"],
                                          kw["require_paper_preset"])),
                            "READY: exact EDITOR_ONLY"
                        )[1])
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda sha, **kw: (
                            calls.append(("start", sha, kw["editor_status"])),
                            "READY: exact PAPER runtime"
                        )[1])

    assert maintenance.main([target, "--action", "update-and-start"]) == 0
    assert calls == [
        ("stage", target),
        ("frontend", target, stage),
        ("deploy", target, stage, bundle, True),
        ("start", target, "READY: exact EDITOR_ONLY"),
    ]
    assert "READY: exact PAPER runtime" in capsys.readouterr().out


def test_monolith_one_action_update_only_never_starts_paper(monkeypatch, capsys):
    from tools import paper_maintenance as maintenance

    target = "b" * 40
    stage = Path("/unused/sealed-stage")
    calls = []
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_: stage)
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda _sha, *, stage: None)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_a, **_kw: (calls.append("deploy"), "READY: EDITOR_ONLY")[1])
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: pytest.fail("update only cannot start trading"))

    assert maintenance.main([target, "--action", "update"]) == 0
    assert calls == ["deploy"]
    assert "READY: EDITOR_ONLY" in capsys.readouterr().out


def test_monolith_one_action_start_uses_existing_installed_owner_no_staging(
    monkeypatch, capsys,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    target = "b" * 40
    calls = []
    monkeypatch.setattr(identity, "verify_release", lambda *_: target)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "BLOCKED: stopped, not yet ready")
    monkeypatch.setattr(maintenance, "_active_exact_paper_blocker",
                        lambda *_a, **_kw: None)
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_a, **_kw: pytest.fail("no staging for start"))
    monkeypatch.setattr(maintenance, "resume_installed_release",
                        lambda *_a, **_kw: (calls.append("editor"), "READY: exact editor")[1])
    monkeypatch.setattr(maintenance, "_complete_stop_intent", lambda *_a, **_kw: None)
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: (calls.append("paper"), "READY: full PAPER")[1])
    assert maintenance.main([target, "--action", "start"]) == 0
    assert calls == ["editor", "paper"]
    assert "READY: full PAPER" in capsys.readouterr().out


def test_monolith_one_action_update_blocked_never_attempts_paper_start(monkeypatch):
    from tools import paper_maintenance as maintenance

    target = "b" * 40
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_: Path("/unused/stage"))
    monkeypatch.setattr(maintenance, "_prepare_editor_frontend_bundle",
                        lambda _sha, *, stage: None)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only",
                        lambda *_a, **_kw: "BLOCKED: prior_STOP_outcome_unproven")
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: pytest.fail("blocked update cannot start PAPER"))
    assert maintenance.main([target, "--action", "update-and-start"]) == 2


def test_monolith_one_action_conflicting_flags_are_rejected_before_any_mutation(
    monkeypatch,
):
    from tools import paper_maintenance as maintenance
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_a, **_kw: pytest.fail("no staging on invalid action"))
    monkeypatch.setattr(maintenance, "_stop_exact_installed_paper_once",
                        lambda *_a, **_kw: pytest.fail("no STOP on invalid action"))
    with pytest.raises(SystemExit) as result:
        maintenance.main(["b" * 40, "--action", "stop",
                          "--start-paper-after-editor"])
    assert result.value.code == 2


def _monolith_stop_owner_health(monkeypatch, root, sha, instance="fixed-process"):
    from tools import paper_maintenance as maintenance
    from tools.runtime_intent import expected_database_identity

    database_identity = expected_database_identity(root, maintenance._environment(None))
    owner = {
        "ok": True, "component": "paper_backend", "mode": "paper",
        "paper_live_safe": True, "build_sha": sha,
        "database_identity": database_identity,
        "process_instance_id": instance,
    }
    monkeypatch.setattr(
        "tools.runtime_intent.http_get",
        lambda *_a, **_kw: SimpleNamespace(status=200, json=lambda: owner),
    )


def test_monolith_stop_action_blocks_unresolved_previous_release_before_stop(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity

    old, pending = "a" * 40, "b" * 40
    installed = tmp_path / "release"
    installed.mkdir()
    transactions = tmp_path / "transactions"
    transactions.mkdir(mode=0o700)
    lock = transactions / ".release.lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    marker = transactions / (".stop-invoked-" + pending)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(activate, "TRANSACTIONS", transactions)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: old)
    _monolith_stop_owner_health(monkeypatch, installed, old)
    monkeypatch.setattr(maintenance, "_proven_prior_exceptional_completion",
                        lambda *_a, **_kw: False)
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("never repeat STOP after unknown outcome"))
    result = maintenance._stop_exact_installed_paper_once(
        old, env_file=None, trusted_uid=os.geteuid(),
    )
    assert result == "BLOCKED: installed_STOP_prior_outcome_unproven; no_replay"
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"


def test_monolith_stop_action_invokes_existing_canonical_stop_only_once(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity
    from tools.stop_robot_runtime import ShutdownResult, SCOPE_ALL

    sha = "a" * 40
    installed = tmp_path / "release"
    installed.mkdir()
    journal = tmp_path / "transactions"
    journal.mkdir(mode=0o700)
    lock = journal / ".release.lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    calls = []
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(activate, "TRANSACTIONS", journal)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    _monolith_stop_owner_health(monkeypatch, installed, sha)
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: SimpleNamespace(run=lambda scope: (
                            calls.append(scope),
                            ShutdownResult(scope, True, "fully stopped", runtime_stopped=True)
                        )[1]))
    assert maintenance._stop_exact_installed_paper_once(
        sha, env_file=None, trusted_uid=os.geteuid(),
    ) == "READY: canonical PAPER STOP confirmed; no update or restart"
    assert calls == [SCOPE_ALL]
    stop_id = maintenance._owner_stop_only_target(sha, "fixed-process")
    assert (journal / (".stop-invoked-" + stop_id)).is_file()
    assert (journal / (".stop-confirmed-" + stop_id)).is_file()
    assert maintenance._proven_prior_exceptional_completion(
        journal, stop_id, root=installed, uid=os.geteuid(),
    )


def test_monolith_stop_unknown_result_is_fenced_without_second_stop(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity

    sha = "a" * 40
    installed = tmp_path / "installed"
    installed.mkdir()
    journal = tmp_path / "transactions"
    journal.mkdir(mode=0o700)
    calls = []
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(activate, "TRANSACTIONS", journal)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    _monolith_stop_owner_health(monkeypatch, installed, sha)
    def unknown(**_kwargs):
        def stop(_scope):
            calls.append("STOP")
            raise OSError("lost SSH while POST was in flight")
        return SimpleNamespace(run=stop)
    monkeypatch.setattr(maintenance, "RuntimeShutdown", unknown)
    result = maintenance._stop_exact_installed_paper_once(
        sha, env_file=None, trusted_uid=os.geteuid(),
    )
    assert "outcome_unknown" in result
    stop_id = maintenance._owner_stop_only_target(sha, "fixed-process")
    assert (journal / (".stop-invoked-" + stop_id)).is_file()
    assert not (journal / (".stop-confirmed-" + stop_id)).exists()
    again = maintenance._stop_exact_installed_paper_once(
        sha, env_file=None, trusted_uid=os.geteuid(),
    )
    assert "prior_outcome_unproven" in again
    assert calls == ["STOP"]


def test_monolith_stop_only_ready_receipt_does_not_trust_unknown_result(
    monkeypatch, tmp_path,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import vps_release_identity as identity
    sha = "a" * 40
    installed = tmp_path / "installed"
    installed.mkdir()
    journal = tmp_path / "transactions"
    journal.mkdir(mode=0o700)
    monkeypatch.setattr(maintenance, "REPO", installed)
    monkeypatch.setattr(activate, "TRANSACTIONS", journal)
    monkeypatch.setattr(identity, "verify_release", lambda *_a: sha)
    _monolith_stop_owner_health(monkeypatch, installed, sha)
    stop_id = maintenance._owner_stop_only_target(sha, "fixed-process")
    marker = journal / (".stop-invoked-" + stop_id)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    # A forged/corrupted ready payload is not sufficient: canonical STOP
    # receipt is required even when the old intent and owner appear stable.
    ready = journal / (".owner-stop-only-ready-" + stop_id)
    ready.write_bytes((sha + ":" + stop_id + "\n").encode("ascii"))
    ready.chmod(0o600)
    assert not maintenance._owner_stop_only_confirmed(
        journal, stop_id, uid=os.geteuid(),
    )
    monkeypatch.setattr(maintenance, "RuntimeShutdown",
                        lambda **_kw: pytest.fail("never call STOP on unconfirmed intent"))
    assert "prior_outcome_unproven" in maintenance._stop_exact_installed_paper_once(
        sha, env_file=None, trusted_uid=os.geteuid(),
    )


@pytest.fixture
def unsealed_paused_case(monkeypatch, tmp_path):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    installed = tmp_path / "installed"
    stage = tmp_path / "stage"
    journal = tmp_path / "transactions"
    for directory in (installed, stage, journal):
        directory.mkdir(mode=0o700)
    (journal / ".release.lock").write_bytes(b"")
    (journal / ".release.lock").chmod(0o600)
    old, prior, target = "b" * 40, "c" * 40, "a" * 40
    marker = journal / (".stop-invoked-" + prior)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    monkeypatch.setattr(identity, "verify_release", lambda *_a, **_kw: old)
    return installed, stage, journal, old, prior, target, marker


@pytest.fixture
def interrupted_stop_case(monkeypatch, tmp_path):
    from tools import paper_maintenance as maintenance
    from tools import vps_owner_control as owner_control
    from tools import vps_release_identity as identity

    root = tmp_path / "installed"
    stage = tmp_path / "stage"
    journal = tmp_path / "transactions"
    for directory in (root, stage, journal):
        directory.mkdir(mode=0o700)
    (journal / ".release.lock").write_bytes(b"")
    (journal / ".release.lock").chmod(0o600)
    old, interrupted, target, request = "b" * 40, "c" * 40, "a" * 40, "d" * 32
    intent = {
        "schema": 1, "request_id": request, "action": "update-and-start",
        "target_sha": interrupted, "origin": "owner-test",
        "expected_installed_sha": None,
    }
    request_path = journal / (".owner-request-" + request)
    request_path.write_bytes(
        (json.dumps(intent, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))
    request_path.chmod(0o600)
    marker = journal / (".stop-invoked-" + interrupted)
    marker.write_bytes(b"STOP_INVOKED; not install authorization\\n")
    marker.chmod(0o600)
    monkeypatch.setattr(identity, "verify_release", lambda *_a, **_kw: old)
    reason = "stop_robot could not confirm pending Robot entries were reconciled (PAPER backend rejected synchronize-pending-entries at http://127.0.0.1:8765/api/robot/synchronize-pending-entries): Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): Read timed out. (read timeout=15.0)"
    epoch = ("ROBOT_STOPPED", "RECONCILIATION_REQUIRED", reason, 641,
             marker.stat().st_mtime_ns // 1000000 + 1000)
    monkeypatch.setattr(maintenance, "_read_required_recovery_epoch", lambda _db: epoch)
    invocation = "e" * 32
    unit = owner_control.unit_name(request)
    monkeypatch.setattr(owner_control, "_read_owner_fields", lambda rid: {
        "LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
        "Result": "exit-code", "ExecMainStatus": "2", "InvocationID": invocation,
        "Description": "BybitScanner update-and-start " + interrupted + " origin=owner-test",
    } if rid == request else {})
    row = {
        "MESSAGE": "BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: Robot backend request failed: HTTPConnectionPool(host='127.0.0.1', port=8765): Read timed out. (read timeout=15.0); no retry, no deployment",
        "_UID": str(os.geteuid()), "_SYSTEMD_UNIT": unit,
        "_SYSTEMD_INVOCATION_ID": invocation,
        "_BOOT_ID": Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", ""),
        "__REALTIME_TIMESTAMP": str((epoch[4] + 1000) * 1000),
    }
    def journal_read(argv, **kwargs):
        assert argv[0] == "journalctl"
        assert "_SYSTEMD_UNIT=" + unit in argv
        assert "_SYSTEMD_INVOCATION_ID=" + invocation in argv
        return subprocess.CompletedProcess(argv, 0, json.dumps(row) + "\n", "")
    monkeypatch.setattr(maintenance.subprocess, "run", journal_read)
    return root, stage, journal, old, interrupted, target, request, marker, epoch


@pytest.mark.parametrize("outcome", (
    "success", "lost_response", "state_drift", "active_ownership", "receipt_mismatch",
))
def test_interrupted_stop_resume_is_epoch_bound_and_never_replays_post(
    monkeypatch, interrupted_stop_case, outcome,
):
    from tools import paper_maintenance as maintenance
    from tools.stop_robot_runtime import ShutdownResult

    root, stage, journal, old, interrupted, target, request, marker, epoch = interrupted_stop_case
    calls = []
    epoch_reads = 0

    def read_epoch(_db):
        nonlocal epoch_reads
        epoch_reads += 1
        if outcome == "active_ownership":
            return None
        if outcome == "state_drift" and epoch_reads > 1:
            return None
        return epoch

    monkeypatch.setattr(maintenance, "_interrupted_stop_epoch", read_epoch)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda actual: actual == marker)

    class Owner:
        def __init__(self, **_kwargs):
            calls.append("owner")

        def require_interrupted_stop_resume_ready(self, sha, actual_epoch):
            assert (sha, actual_epoch) == (old, epoch)
            calls.append("owner-proof")
            return "process-instance"

        def continue_interrupted_stop_after_sync_failure(self, sha, instance, actual_epoch):
            assert (sha, instance, actual_epoch) == (old, "process-instance", epoch)
            assert maintenance._interrupted_stop_receipt(
                journal, interrupted, "invoked", uid=os.geteuid()) is not None
            calls.append("remaining-phases")
            if outcome == "lost_response":
                raise TimeoutError("final shutdown response lost")
            return ShutdownResult("all", True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    if outcome == "receipt_mismatch":
        bad = journal / (".interrupted-stop-invoked-" + interrupted)
        bad.write_bytes(b"{}\n")
        bad.chmod(0o600)

    def preflight(*_a, **_kw):
        calls.append("preflight")

    def install(_sha, **kw):
        assert kw["stopped_proof"].ok is True
        assert maintenance._interrupted_stop_receipt(
            journal, interrupted, "completed", uid=os.geteuid()) is not None
        calls.append("install")
        return "INSTALLED_STOPPED: exact"

    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        preflight=preflight, installer=install,
        resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
    )
    first = maintenance.deploy_staged_editor_only(target, **options)
    if outcome == "success":
        assert first == "READY: EDITOR_ONLY"
        assert calls == ["owner", "owner-proof", "preflight", "remaining-phases", "install"]
        assert maintenance.deploy_staged_editor_only(target, **options) == "READY: EDITOR_ONLY"
        assert calls.count("remaining-phases") == 1
    else:
        assert first.startswith("BLOCKED:")
        assert "install" not in calls
        if outcome in ("lost_response", "state_drift"):
            assert maintenance._interrupted_stop_receipt(
                journal, interrupted, "invoked", uid=os.geteuid()) is not None
            previous = calls[:]
            assert maintenance.deploy_staged_editor_only(target, **options) == (
                "BLOCKED: interrupted_STOP_continuation_already_invoked; no retry"
            )
            assert calls == previous
        else:
            assert "remaining-phases" not in calls
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"


def test_interrupted_stop_request_rejects_wrong_invocation_and_epoch(interrupted_stop_case):
    from tools import paper_maintenance as maintenance

    root, stage, journal, old, interrupted, target, request, marker, epoch = interrupted_stop_case
    assert maintenance._failed_interrupted_stop_request(
        journal, old, interrupted, epoch, uid=os.geteuid(),
    ) == request
    for wrong in ((*epoch[:4], epoch[4] - 10000),
                  (*epoch[:2], "unrelated HTTP rejection", *epoch[3:])):
        with pytest.raises(ValueError, match="failed_owner_request_unproven"):
            maintenance._failed_interrupted_stop_request(
                journal, old, interrupted, wrong, uid=os.geteuid(),
            )


def test_generic_unsealed_shutdown_binds_exact_returned_refusal(
    monkeypatch, interrupted_stop_case,
):
    from tools import paper_maintenance as maintenance

    root, stage, journal, old, prior, target, request, marker, epoch = interrupted_stop_case
    clean = ("ROBOT_STOPPED", "ROBOT_STOPPED", None, epoch[3], epoch[4])
    original_run = maintenance.subprocess.run
    detail = ["PAPER backend refused shutdown: runtime_shutdown_unavailable"]

    def journal_read(argv, **kwargs):
        response = original_run(argv, **kwargs)
        row = json.loads(response.stdout)
        row["MESSAGE"] = ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
                          + detail[0] + "; no retry, no deployment")
        return subprocess.CompletedProcess(argv, 0, json.dumps(row) + "\n", "")

    monkeypatch.setattr(maintenance.subprocess, "run", journal_read)
    assert maintenance._failed_interrupted_stop_request(
        journal, old, prior, clean, uid=os.geteuid(), final_shutdown=True,
    ) == request
    for wrong in (epoch, (*clean[:4], clean[4] - 10000)):
        with pytest.raises(ValueError, match="failed_owner_request_unproven"):
            maintenance._failed_interrupted_stop_request(
                journal, old, prior, wrong, uid=os.geteuid(), final_shutdown=True,
            )
    detail[0] = "PAPER backend shutdown outcome is unknown; not retried"
    with pytest.raises(ValueError, match="failed_owner_request_unproven"):
        maintenance._failed_interrupted_stop_request(
            journal, old, prior, clean, uid=os.geteuid(), final_shutdown=True,
        )


@pytest.mark.parametrize("defect", (None, "server", "epoch", "request", "continuity", "instance", "ledger", "epoch_drift", "pid_drift"))
def test_generic_unsealed_shutdown_proves_source_and_exact_live_owner(
    monkeypatch, interrupted_stop_case, defect,
):
    from tools import paper_maintenance as maintenance
    from tools import flat_paper_recovery_transition as transition
    from tools import paper_interrupted_stop_recovery as recovery

    root, stage, journal, old, prior, target, request, marker, old_epoch = interrupted_stop_case
    epoch = ("ROBOT_STOPPED", "ROBOT_STOPPED", None, old_epoch[3], old_epoch[4])
    manifest = root / "manifest.json"
    blob = ("f" * 40 if defect == "server"
            else next(iter(maintenance._UNSEALED_SHUTDOWN_SERVER_BLOBS)))
    manifest.write_text(json.dumps({"build_sha": old, "blobs": {
        "terminal/runtime/paper_http_server.py": blob,
        "tools/vps_release_identity.py": "d" * 40,
    }}))
    manifest.chmod(0o600)
    monkeypatch.setattr(recovery, "_trusted_journal", lambda *_a: None)
    reads = []
    pids = []
    proofs = []

    def read_epoch(_db):
        reads.append(True)
        if defect == "epoch":
            return old_epoch
        if defect == "epoch_drift" and len(reads) > 1:
            return (*epoch[:3], epoch[3] + 1, epoch[4] + 1)
        return epoch

    def prove_request(directory, sha, target_sha, observed, **kwargs):
        assert (directory, sha, target_sha, observed) == (journal, old, prior, epoch)
        assert kwargs["final_shutdown"] is True
        if defect == "request":
            raise ValueError("unproven request")
        return request

    def pid():
        pids.append(True)
        return 124 if defect == "pid_drift" and len(pids) > 1 else 123

    monkeypatch.setattr(maintenance, "_read_required_recovery_epoch", read_epoch)
    monkeypatch.setattr(maintenance, "_failed_interrupted_stop_request", prove_request)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda actual: actual == marker and defect != "continuity")
    monkeypatch.setattr(transition, "_service_pid", pid)
    monkeypatch.setattr(transition, "_process_start_token", lambda _pid: "456")

    class Owner:
        _backend = "http://127.0.0.1:8765"

        def _get(self, url, timeout):
            assert url == self._backend + "/api/health"
            return 200, {"process_instance_id": "" if defect == "instance" else "exact-instance"}

        def require_known_unsealed_shutdown_ready(self, sha, instance):
            assert (sha, instance) == (old, "exact-instance")
            proofs.append(True)
            if defect == "ledger":
                raise ValueError("ledger ownership unproven")

    def prove():
        return maintenance._prove_unsealed_shutdown_refusal(
            journal, old, prior, root=root, manifest=manifest,
            owner=Owner(), db=root / "paper.sqlite3", uid=os.geteuid(),
        )

    if defect is None:
        assert prove() == (request, epoch, "exact-instance", 123, "456")
        assert proofs == [True]
    else:
        with pytest.raises(ValueError):
            prove()


@pytest.mark.parametrize("outcome", ("success", "refusal_unproven", "owner_changed", "shutdown_unknown"))
def test_generic_unsealed_shutdown_reuses_existing_one_shot_fence(
    monkeypatch, unsealed_paused_case, outcome,
):
    from tools import paper_maintenance as maintenance
    from tools.stop_robot_runtime import ShutdownResult

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    calls = []

    def prove(directory, actual_old, actual_prior, **kwargs):
        assert (directory, actual_old, actual_prior) == (journal, old, prior)
        calls.append("refusal-proof")
        if outcome == "refusal_unproven":
            raise ValueError("unproven refusal")
        instance = ("changed-instance" if outcome == "owner_changed"
                    and calls.count("refusal-proof") > 1 else "original-instance")
        return ("d" * 32, ("ROBOT_STOPPED", "ROBOT_STOPPED", None, 1, 2),
                instance, 123, "456")

    class Owner:
        def __init__(self, **_kwargs):
            pass

        def _robot_state(self):
            return ("ROBOT_STOPPED", "ROBOT_STOPPED")

        def continue_known_unsealed_shutdown(self, sha, instance):
            assert (sha, instance) == (old, "original-instance")
            assert maintenance._unsealed_paused_receipt(
                journal, old, prior, target, "invoked", os.geteuid())
            calls.append("final-phases")
            if outcome == "shutdown_unknown":
                raise TimeoutError("unknown final POST")
            return ShutdownResult("all", True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "_prove_unsealed_shutdown_refusal", prove)
    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda original: original == marker)

    def install(_sha, **kwargs):
        assert kwargs["stopped_proof"].ok is True
        assert maintenance._unsealed_paused_receipt(
            journal, old, prior, target, "completed", os.geteuid())
        calls.append("install")
        return "INSTALLED_STOPPED: exact"

    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: calls.append("preflight"),
        installer=install, resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
        require_paper_preset=True, auto_prepare_paused=True,
    )
    first = maintenance.deploy_staged_editor_only(target, **options)
    if outcome == "success":
        assert first == "READY: EDITOR_ONLY"
        assert calls == ["refusal-proof", "preflight", "refusal-proof", "final-phases", "install"]
        assert maintenance.deploy_staged_editor_only(target, **options) == "READY: EDITOR_ONLY"
        assert calls.count("final-phases") == 1
    else:
        assert first.startswith("BLOCKED:")
        assert "install" not in calls
        assert not maintenance._unsealed_paused_receipt(
            journal, old, prior, target, "completed", os.geteuid())
        if outcome != "refusal_unproven":
            assert maintenance._unsealed_paused_receipt(
                journal, old, prior, target, "invoked", os.geteuid())
            previous = calls[:]
            assert maintenance.deploy_staged_editor_only(target, **options).startswith("BLOCKED:")
            assert calls == previous
        else:
            assert calls == ["refusal-proof"]


def test_interrupted_stop_successor_retires_original_intent_only_after_install(
    monkeypatch, interrupted_stop_case,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    root, stage, journal, old, interrupted, target, request, marker, epoch = interrupted_stop_case
    record = dict(old_sha=old, interrupted_target_sha=interrupted, target_sha=target,
                  request_id=request, process_instance_id="process-instance", runtime_epoch=list(epoch))
    for phase in ("invoked", "completed"):
        maintenance._write_interrupted_stop_receipt(journal, record, phase, uid=os.geteuid())
    assert not maintenance._proven_prior_exceptional_completion(
        journal, interrupted, root=root, uid=os.geteuid(),
    )
    tx = journal / target
    tx.mkdir(mode=0o700)
    blobs = {"terminal/runtime/paper_http_server.py": "d" * 40,
             "tools/vps_release_identity.py": "d" * 40}
    for name, sha in (("old.json", old), ("target.json", target)):
        (tx / name).write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
    (tx / "units.json").write_text("{}")
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(identity, "verify_release", lambda *_a, **_kw: target)
    assert not maintenance._proven_prior_exceptional_completion(
        journal, interrupted, root=root, uid=os.geteuid(),
    )
    maintenance._complete_stop_intent(journal, target, uid=os.geteuid())
    assert maintenance._proven_prior_exceptional_completion(
        journal, interrupted, root=root, uid=os.geteuid(),
    )
    assert not (journal / (".stop-confirmed-" + interrupted)).exists()
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"


def test_legacy_unsealed_paused_rejects_nonhistorical_lf_marker(
    unsealed_paused_case,
):
    from tools import paper_maintenance as maintenance

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    # The original persisted STOP marker ends with literal backslash+n (5c 6e).
    # A real LF is a different, unproven history: never create continuation.
    assert marker.read_bytes().endswith(b"\\n")
    marker.write_bytes(b"STOP_INVOKED; not install authorization\n")
    with pytest.raises(ValueError, match="unsealed_paused_journal_untrusted"):
        maintenance._write_unsealed_paused_receipt(
            journal, old, prior, target, "invoked", os.geteuid(),
        )
    assert not (journal / (".unsealed-paused-invoked-" + prior)).exists()


def test_legacy_unsealed_paused_flat_continues_only_remaining_phases_once(
    monkeypatch, unsealed_paused_case,
):
    from tools import paper_maintenance as maintenance
    from tools.stop_robot_runtime import ShutdownResult

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    calls = []

    class Owner:
        def __init__(self, **_kwargs):
            calls.append("owner")
        def require_known_natural_drain_ready(self, sha):
            assert sha == old
            calls.append("flat-proof")
        def continue_known_natural_drain(self, sha):
            assert sha == old
            calls.append("remaining-phases")
            return ShutdownResult("all", True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda original: original == marker)
    def install(_sha, **kw):
        calls.append("install")
        assert kw["stopped_proof"].ok is True
        assert kw["stopped_proof"].runtime_stopped is True
        return "INSTALLED_STOPPED: exact"

    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: calls.append("preflight"),
        installer=install,
        resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
    )
    first = maintenance.deploy_staged_editor_only(target, **options)
    assert first == "READY: EDITOR_ONLY"
    assert calls == ["owner", "flat-proof", "preflight", "remaining-phases", "install"]
    assert maintenance._unsealed_paused_receipt(
        journal, old, prior, target, "invoked", os.geteuid(),
    )
    assert maintenance._unsealed_paused_receipt(
        journal, old, prior, target, "completed", os.geteuid(),
    )
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"
    second = maintenance.deploy_staged_editor_only(target, **options)
    assert second == "READY: EDITOR_ONLY"
    assert calls.count("remaining-phases") == 1
    assert calls.count("install") == 2


@pytest.mark.parametrize("drift", [None, "message", "boot", "invocation", "pid",
                                  "start_token", "listener", "success_receipt"])
def test_unsealed_stopped_requires_exact_original_refusal(
    monkeypatch, unsealed_paused_case, drift,
):
    import json
    from types import SimpleNamespace
    from tools import paper_maintenance as maintenance
    from tools import flat_paper_recovery_transition as transition
    from tools import paper_interrupted_stop_recovery as recovery

    _, _, journal, old, prior, _, marker = unsealed_paused_case
    monkeypatch.setattr(maintenance, "_UNSEALED_STOPPED_PRIOR", prior)
    monkeypatch.setattr(maintenance, "_UNSEALED_STOPPED_OLD", old)
    # The shared trust helper has its own file-system tests. Preserve the actual
    # marker and success-receipt checks here; simulate only host evidence.
    monkeypatch.setattr(recovery, "_trusted_journal", lambda *_a: None)
    monkeypatch.setattr(transition, "_service_pid", lambda: 2550988 if drift == "pid" else 2550987)
    monkeypatch.setattr(transition, "_process_start_token",
                        lambda _pid: "419965113" if drift == "start_token" else "419965112")
    monkeypatch.setattr(transition, "_has_exact_local_listener", lambda _pid: drift != "listener")
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop", lambda _marker: True)

    unit = "bybitscanner-owner-0e05473096da425ca35509d4e4523976.service"
    invocation = "d" * 32
    boot = "e" * 32
    read_text = Path.read_text
    def read(path, *args, **kwargs):
        if str(path) == "/proc/sys/kernel/random/boot_id":
            return boot
        return read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    fields = dict(LoadState="loaded", ActiveState="failed", SubState="failed",
                  Result="exit-code", ExecMainStatus="2",
                  Description="BybitScanner update-and-start " + prior + " origin=windows-pc",
                  InvocationID=invocation)
    row = {
        "MESSAGE": ("BLOCKED: canonical_safe_stop_unproven: STOP BLOCKED: "
                    "PAPER backend refused shutdown: runtime_shutdown_unavailable; no retry, no deployment"),
        "_UID": "0", "_SYSTEMD_UNIT": unit, "_SYSTEMD_INVOCATION_ID": invocation,
        "_BOOT_ID": boot,
        "__REALTIME_TIMESTAMP": str(marker.stat().st_mtime_ns // 1000 + 1000000),
    }
    if drift == "message":
        row["MESSAGE"] = "BLOCKED: unknown POST outcome"
    elif drift == "boot":
        row["_BOOT_ID"] = "f" * 32
    elif drift == "invocation":
        row["_SYSTEMD_INVOCATION_ID"] = "a" * 32
    elif drift == "success_receipt":
        (journal / (".stop-confirmed-" + prior)).touch()
    def run(argv, **kwargs):
        if argv[0] == "systemctl":
            assert unit in argv
            stdout = "\n".join(f"{key}={value}" for key, value in fields.items())
        else:
            assert argv[0] == "journalctl" and "_SYSTEMD_INVOCATION_ID=" + invocation in argv
            stdout = json.dumps(row)
        return SimpleNamespace(returncode=0, stdout=stdout)
    monkeypatch.setattr(maintenance.subprocess, "run", run)
    if drift is None:
        maintenance._require_unsealed_stopped_refusal(journal, old, prior, os.geteuid())
    else:
        with pytest.raises(ValueError, match="unsealed_stopped:"):
            maintenance._require_unsealed_stopped_refusal(journal, old, prior, os.geteuid())


@pytest.mark.parametrize("outcome", ["success", "refusal_unproven", "owner_changed", "shutdown_unknown"])
def test_unsealed_stopped_refusal_reuses_one_shot_fence(
    monkeypatch, unsealed_paused_case, outcome,
):
    from tools import paper_maintenance as maintenance
    from tools.stop_robot_runtime import ShutdownResult

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    monkeypatch.setattr(maintenance, "_UNSEALED_STOPPED_PRIOR", prior)
    monkeypatch.setattr(maintenance, "_UNSEALED_STOPPED_OLD", old)
    calls = []

    def prove(directory, actual_old, actual_prior, uid):
        assert (directory, actual_old, actual_prior) == (journal, old, prior)
        calls.append("refusal-proof")
        if outcome == "refusal_unproven" or (
                outcome == "owner_changed" and calls.count("refusal-proof") > 1):
            raise ValueError("unsealed_stopped:original_owner_changed")

    class Owner:
        def __init__(self, **_kwargs):
            pass
        def require_known_unsealed_shutdown_ready(self, sha, instance):
            assert (sha, instance) == (old, maintenance._UNSEALED_STOPPED_INSTANCE)
            calls.append("stopped-proof")
        def continue_known_unsealed_shutdown(self, sha, instance):
            assert (sha, instance) == (old, maintenance._UNSEALED_STOPPED_INSTANCE)
            assert maintenance._unsealed_paused_receipt(
                journal, old, prior, target, "invoked", os.geteuid())
            calls.append("final-phases")
            if outcome == "shutdown_unknown":
                raise TimeoutError("unknown final POST")
            return ShutdownResult("all", True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "_require_unsealed_stopped_refusal", prove)
    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda original: original == marker)
    def install(_sha, **kw):
        assert kw["stopped_proof"].ok is True
        assert kw["stopped_proof"].runtime_stopped is True
        calls.append("install")
        return "INSTALLED_STOPPED: exact"

    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: calls.append("preflight"),
        installer=install, resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
    )
    first = maintenance.deploy_staged_editor_only(target, **options)
    if outcome == "success":
        assert first == "READY: EDITOR_ONLY"
        assert calls == ["refusal-proof", "stopped-proof", "preflight",
                         "refusal-proof", "final-phases", "install"]
        assert maintenance.deploy_staged_editor_only(target, **options) == "READY: EDITOR_ONLY"
        assert calls.count("final-phases") == 1
    else:
        assert first.startswith("BLOCKED:")
        assert "install" not in calls
        assert not maintenance._unsealed_paused_receipt(
            journal, old, prior, target, "completed", os.geteuid())
        if outcome != "refusal_unproven":
            assert maintenance._unsealed_paused_receipt(
                journal, old, prior, target, "invoked", os.geteuid())
            assert maintenance.deploy_staged_editor_only(target, **options).startswith("BLOCKED:")
            assert calls.count("final-phases") == (1 if outcome == "shutdown_unknown" else 0)
        else:
            assert calls == ["refusal-proof"]
    assert marker.read_bytes() == br"STOP_INVOKED; not install authorization\n"


def test_legacy_unsealed_paused_missing_original_process_continuity_never_preflights(
    monkeypatch, unsealed_paused_case,
):
    from tools import paper_maintenance as maintenance

    root, stage, journal, old, prior, target, marker = unsealed_paused_case

    class Owner:
        def __init__(self, **_kwargs):
            pass
        def require_known_natural_drain_ready(self, sha):
            assert sha == old
    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda _marker: False)
    result = maintenance.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=journal,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: pytest.fail("no stage without positive proof"),
        installer=lambda *_a, **_kw: pytest.fail("no deploy"),
    )
    assert result.startswith("BLOCKED: prior_STOP_outcome_unproven:")
    assert not maintenance._unsealed_paused_receipt(
        journal, old, prior, target, "invoked", os.geteuid(),
    )


def test_legacy_unsealed_paused_unknown_continuation_is_not_replayed(
    monkeypatch, unsealed_paused_case,
):
    from tools import paper_maintenance as maintenance

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    calls = []

    class Owner:
        def __init__(self, **_kwargs):
            pass
        def require_known_natural_drain_ready(self, sha):
            assert sha == old
        def continue_known_natural_drain(self, sha):
            calls.append("remaining-phases")
            raise OSError("lost response")

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda _marker: True)
    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: None,
        installer=lambda *_a, **_kw: pytest.fail("cannot install"),
    )
    first = maintenance.deploy_staged_editor_only(target, **options)
    assert first.startswith("BLOCKED: legacy_paused_continuation_unknown")
    assert maintenance._unsealed_paused_receipt(
        journal, old, prior, target, "invoked", os.geteuid(),
    )
    assert not maintenance._unsealed_paused_receipt(
        journal, old, prior, target, "completed", os.geteuid(),
    )
    second = maintenance.deploy_staged_editor_only(target, **options)
    assert second == "BLOCKED: legacy_paused_continuation_already_invoked; no retry"
    assert calls == ["remaining-phases"]


@pytest.mark.parametrize("defect", [
    None, "no_authority", "continuity", "flat", "readiness", "preset",
    "after_freeze", "unknown_freeze", "unknown_pause", "after_pause",
])
def test_owner_update_prepares_legacy_ready_once_or_fails_closed(
    monkeypatch, unsealed_paused_case, defect,
):
    from tools import paper_maintenance as maintenance
    from tools.stop_robot_runtime import ShutdownResult

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    calls = []
    state = ["ROBOT_RUNNING", "READY"]
    uid = os.geteuid()

    def invoked():
        return maintenance._unsealed_paused_receipt(
            journal, old, prior, target, "invoked", uid,
        )

    class Owner:
        def __init__(self, **_kwargs):
            pass

        def _robot_state(self):
            return tuple(state)

        def require_known_natural_drain_ready(self, sha):
            assert sha == old
            if state[1] != "PAUSED":
                raise ValueError("not paused")

        def freeze_ingress_for_required_recovery(self):
            assert invoked()
            calls.append("freeze")
            if defect == "unknown_freeze":
                raise OSError("lost freeze response")

        def pause_frozen_ready_for_drain(self, sha):
            assert sha == old and invoked()
            assert calls[-1] == "freeze"
            calls.append("pause")
            if defect == "unknown_pause":
                raise OSError("lost pause response")
            state[1] = "PAUSED"

        def continue_known_natural_drain(self, sha):
            assert sha == old and invoked()
            assert state[1] == "PAUSED"
            calls.append("remaining-phases")
            return ShutdownResult("all", True, "stopped", runtime_stopped=True)

    def flat(_db):
        if (defect == "flat"
                or defect == "after_freeze" and "freeze" in calls
                or defect == "after_pause" and "pause" in calls):
            return None
        return (*state, None)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    monkeypatch.setattr(maintenance, "_legacy_paused_backend_predates_stop",
                        lambda original: original == marker and defect != "continuity")
    monkeypatch.setattr(maintenance, "_active_required_flat_proof", flat)
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "BLOCKED: readiness" if defect == "readiness" else "READY: PAPER")
    monkeypatch.setattr(maintenance, "_release_preset_environment", lambda *_a: {})
    monkeypatch.setattr(maintenance, "_impulse_preset_configuration_blocker",
                        lambda _env: "BLOCKED: preset" if defect == "preset" else None)

    def preflight(*_a, **_kw):
        assert not invoked()
        calls.append("preflight")

    def install(_sha, **kw):
        assert kw["stopped_proof"].ok is True
        assert maintenance._unsealed_paused_receipt(
            journal, old, prior, target, "completed", uid,
        )
        calls.append("install")
        return "INSTALLED_STOPPED: exact"

    options = dict(
        stage=stage, root=root, transactions=journal, trusted_uid=uid,
        preflight=preflight, installer=install,
        resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
        require_paper_preset=True,
        auto_prepare_paused=defect != "no_authority",
    )
    result = maintenance.deploy_staged_editor_only(target, **options)
    if defect is None:
        assert result == "READY: EDITOR_ONLY"
        assert calls == ["preflight", "freeze", "pause", "remaining-phases", "install"]
    else:
        assert result.startswith("BLOCKED:")
        assert "install" not in calls
        assert "remaining-phases" not in calls
        if defect in ("no_authority", "continuity", "flat", "readiness", "preset"):
            assert not invoked()
            assert "freeze" not in calls
        else:
            assert invoked()
            assert not maintenance._unsealed_paused_receipt(
                journal, old, prior, target, "completed", uid,
            )
            previous = calls[:]
            assert maintenance.deploy_staged_editor_only(target, **options) == (
                "BLOCKED: legacy_paused_continuation_already_invoked; no retry"
            )
            assert calls == previous
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"


def test_legacy_unsealed_paused_successor_only_retires_prior_after_editor_ready(
    monkeypatch, unsealed_paused_case,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity
    import json

    root, stage, journal, old, prior, target, marker = unsealed_paused_case
    (journal / ".release.lock").write_bytes(b"")
    (journal / ".release.lock").chmod(0o600)
    maintenance._write_unsealed_paused_receipt(
        journal, old, prior, target, "invoked", os.geteuid(),
    )
    maintenance._write_unsealed_paused_receipt(
        journal, old, prior, target, "completed", os.geteuid(),
    )
    tx = journal / target
    tx.mkdir(mode=0o700)
    blobs = {
        "terminal/runtime/paper_http_server.py": "d" * 40,
        "tools/vps_release_identity.py": "d" * 40,
    }
    for name, sha in (("old.json", old), ("target.json", target)):
        (tx / name).write_text(json.dumps({"build_sha": sha, "blobs": blobs}))
    (tx / "units.json").write_text("{}")
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(identity, "verify_release", lambda *_a, **_kw: target)
    assert maintenance._unsealed_paused_successor_proven(
        journal, prior, root=root, uid=os.geteuid(), target=target,
        require_ready=False,
    )
    assert not maintenance._unsealed_paused_successor_proven(
        journal, prior, root=root, uid=os.geteuid(),
        require_ready=True,
    )
    assert not maintenance._proven_prior_exceptional_completion(
        journal, prior, root=root, uid=os.geteuid(),
    )
    maintenance._complete_stop_intent(journal, target, uid=os.geteuid())
    assert maintenance._unsealed_paused_successor_proven(
        journal, prior, root=root, uid=os.geteuid(),
        require_ready=True,
    )
    assert maintenance._proven_prior_exceptional_completion(
        journal, prior, root=root, uid=os.geteuid(),
    )
    assert marker.read_bytes() == b"STOP_INVOKED; not install authorization\\n"
    # Even valid continuation receipts cannot rehabilitate a changed STOP marker.
    marker.write_bytes(b"STOP_INVOKED; not install authorization\n")
    assert not maintenance._unsealed_paused_successor_proven(
        journal, prior, root=root, uid=os.geteuid(), target=target,
        require_ready=True,
    )


@pytest.mark.parametrize("duration, expected_status", ((17.475, 200), (61.0, 409)))
def test_robot_start_receipt_wait_covers_slow_owner_without_replay(
    monkeypatch, duration, expected_status,
):
    """Exercise the actual HTTP handler in the mandatory maintenance suite."""
    import threading
    from terminal.runtime.paper_http_server import PaperHttpHandler
    from tests.test_runtime_intent_backend import FakePaperRuntime, FakeProtection, STOPPED

    runtime = FakePaperRuntime(robot=STOPPED)
    start_waits = []

    def simulated_owner_call(operation, timeout=15.0):
        before = runtime.calls.count("robot:start")
        result = operation(runtime)
        if runtime.calls.count("robot:start") != before:
            start_waits.append(timeout)
            # Model a committed operation whose owner wait expires.
            if duration > timeout:
                raise TimeoutError("PAPER runtime operation timed out")
        return result

    monkeypatch.setattr(
        "terminal.runtime.paper_http_server._scanner_acceptance_ready", lambda: True,
    )
    handler = PaperHttpHandler.__new__(PaperHttpHandler)
    handler.path = "/api/runtime/intent"
    handler.server = SimpleNamespace(
        runtime=SimpleNamespace(call=simulated_owner_call),
        robot_protection_coverage=FakeProtection(),
        runtime_intent_lock=threading.Lock(),
        operator_token="",
    )
    handler._payload = lambda fields: {"intent": "ALL"}
    replies = []
    handler._json_response = lambda status, body: replies.append((status, body))
    handler.do_POST()
    assert len(replies) == 1
    status, payload = replies[0]
    assert status == expected_status
    assert start_waits == [60.0]
    assert runtime.calls.count("robot:start") == 1
    if expected_status == 200:
        assert payload["changed"] == ["robot:start", "scanner:start"]
        assert payload["final"] == {
            "robot": "READY", "scanner": "RUNNING", "protection": "HEALTHY",
        }
    else:
        assert payload["blocked_by"] == ["ROBOT_START_FAILED"]
        assert runtime.scanner == "SCANNER_STOPPED"
        assert runtime.calls == ["robot:start"]


@pytest.mark.parametrize("transport", ("ready", "degraded", "unsealed"))
@pytest.mark.parametrize("robot_reply", (
    "ok", "lost_committed", "lost_stopped", "lost_protection",
    "lost_identity", "lost_version", "lost_admission", "refused_committed",
    "malformed_committed",
))
def test_active_stopped_paper_monolith_runs_one_guarded_intent_sequence(
    monkeypatch, tmp_path, transport, robot_reply,
):
    """Live Backend + clean STOPPED Robot is resumed without systemctl/STOP."""
    import os
    from types import SimpleNamespace
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as intent
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release
    import tools.vps_paper_auto_start as auto_start
    import tools.vps_gitless_release_activate as gitless

    target, identity = "a" * 40, "d" * 64
    db = tmp_path / "paper.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE robot_runtime_state "
            "(trading_account_id TEXT, mode TEXT, recovery_status TEXT, "
            "reason TEXT, version INTEGER, updated_at_ms INTEGER)"
        )
        conn.execute(
            "INSERT INTO robot_runtime_state VALUES "
            "('paper','ROBOT_STOPPED','ROBOT_STOPPED',NULL,142,1795006259771)"
        )
    journal = tmp_path / "transactions"
    journal.mkdir(mode=0o700)
    journal.chmod(0o700)
    monkeypatch.setattr(gitless, "TRANSACTIONS", journal)
    monkeypatch.setattr(gitless, "_sync_directory", lambda *_: None)
    env = {
        "BYBITSCANNER_PAPER_DB": str(db),
        "BYBITSCANNER_VPS_PAPER_AUTO_ON_START": "1",
        "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 40,
    }
    monkeypatch.setattr(maintenance, "_environment", lambda *_: env)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: True)
    def flat_state(*_):
        with sqlite3.connect(db) as conn:
            return conn.execute(
                "SELECT mode, recovery_status, reason FROM robot_runtime_state"
            ).fetchone()
    monkeypatch.setattr(maintenance, "_active_required_flat_proof", flat_state)
    monkeypatch.setattr(maintenance, "_editor_telegram_ready",
                        lambda *_: transport == "ready")
    monkeypatch.setattr(maintenance, "_telegram_degraded_owner", lambda *_: True)
    monkeypatch.setattr(maintenance, "_ordinary_core_frozen_receipt",
                        lambda *_a, **_kw: transport == "degraded")
    monkeypatch.setattr(maintenance, "_paper_full_readiness",
                        lambda **_kw: "READY: full PAPER verified")
    monkeypatch.setattr(maintenance, "_paper_update_readiness",
                        lambda **_kw: maintenance._CORE_RUNNING)
    monkeypatch.setattr(shutdown, "_database_path", lambda *_: db)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(intent, "expected_database_identity", lambda *_: identity)
    steps = []
    auto = ["OFF"]
    scanner = ["SCANNER_STOPPED"]
    def get(url, _timeout):
        if url.endswith("/api/health"):
            value = {
                "ok": True, "component": "paper_backend", "mode": "paper",
                "build_sha": target, "database_identity": identity,
                "paper_live_safe": True,
                "process_instance_id": ("changed" if steps and robot_reply == "lost_identity"
                                        else "same-process"),
                "robot_admission_ready": not (steps and robot_reply == "lost_admission"),
                "scanner_acceptance_ready": True,
            }
        elif url.endswith("/api/scanner/status"):
            value = {"ok": True, "mode": scanner[0]}
        elif url.endswith("/api/robot/autopilot"):
            value = {"ok": True, "mode": auto[0]}
        elif url.endswith("/api/robot/protection-health"):
            value = {
                "ok": True, "healthy": not (steps and robot_reply == "lost_protection"),
                "unhealthy_symbols": {},
                "covered_symbols": [], "armed_symbols": [], "coverage_roles": {},
                "ingress": {"current_pending": 0},
                "ingress_recent": {"current_pending": 0},
            }
        else:
            raise AssertionError(url)
        return SimpleNamespace(status=200, json=lambda: value)
    def post(url, payload, _timeout):
        assert url.endswith("/api/runtime/intent")
        name = payload["intent"]
        assert _timeout == (intent.INTENT_TIMEOUT_S if name == "ROBOT" else 30)
        steps.append(name)
        if name == "SCANNER":
            scanner[0] = "SCANNER_RUNNING"
            result = {"scanner": "RUNNING"}
        else:
            assert name == "ROBOT"
            if robot_reply != "ok":
                if robot_reply != "lost_stopped":
                    with sqlite3.connect(db) as conn:
                        conn.execute(
                            "UPDATE robot_runtime_state SET mode='ROBOT_RUNNING', "
                            "recovery_status='READY', version=?, updated_at_ms=1795006259772",
                            (142 if robot_reply == "lost_version" else 144,),
                        )
                if robot_reply.startswith("lost_"):
                    raise TimeoutError("response lost after dispatch")
                if robot_reply == "refused_committed":
                    return SimpleNamespace(status=409, json=lambda: {"ok": False})
                if robot_reply == "malformed_committed":
                    return SimpleNamespace(status=200, json=lambda: {"ok": True, "intent": "ROBOT", "final": None})
                pytest.fail("unknown fixture")
            result = {"robot": "READY", "protection": "HEALTHY"}
        return SimpleNamespace(
            status=200, json=lambda: {
                "ok": True, "intent": name, "final": result,
            },
        )
    monkeypatch.setattr(intent, "http_get", get)
    monkeypatch.setattr(intent, "http_post_json", post)
    monkeypatch.setattr(
        auto_start, "enable_from_authorized_start",
        lambda _env: (steps.append("PAPER_AUTO"), auto.__setitem__(0, "PAPER_AUTO")),
    )

    result = maintenance._start_active_stopped_paper(
        target, root=tmp_path, env_file=None, trusted_uid=os.geteuid(),
        allow_degraded_telegram=transport != "ready",
    )
    if transport == "unsealed":
        assert result.startswith("BLOCKED:")
        assert steps == []
        assert not list(journal.glob(".robot-stopped-start-*"))
        return
    if robot_reply not in ("ok", "lost_committed"):
        assert result.startswith("BLOCKED: active_stopped_PAPER_Robot_READY_unproven")
        assert steps == ["ROBOT"]
        assert scanner == ["SCANNER_STOPPED"]
        assert auto == ["OFF"]
        assert len(list(journal.glob(".robot-stopped-start-*"))) == 1
        return
    assert result == (maintenance._CORE_RUNNING if transport == "degraded"
                      else "READY: full PAPER verified")
    assert steps == ["ROBOT", "SCANNER", "PAPER_AUTO"]
    assert len(list(journal.glob(".robot-stopped-start-*"))) == 1

    # Simulate an unknown owner response with durable STOPPED data intact:
    # the journal, not merely running-state guards, must prevent replay.
    auto[0] = "OFF"
    scanner[0] = "SCANNER_STOPPED"
    assert maintenance._start_active_stopped_paper(
        target, root=tmp_path, env_file=None, trusted_uid=os.geteuid(),
        allow_degraded_telegram=transport != "ready",
    ).startswith("BLOCKED:")
    assert steps == ["ROBOT", "SCANNER", "PAPER_AUTO"]


def test_active_stopped_paper_unhealthy_protection_never_posts(
    monkeypatch, tmp_path,
):
    import os
    from types import SimpleNamespace
    import tools.paper_maintenance as maintenance
    import tools.runtime_intent as intent
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release

    target, identity = "a" * 40, "d" * 64
    db = tmp_path / "paper.sqlite3"
    db.touch()
    monkeypatch.setattr(maintenance, "_environment", lambda *_: {
        "BYBITSCANNER_PAPER_DB": str(db),
        "BYBITSCANNER_VPS_PAPER_AUTO_ON_START": "1",
        "BYBITSCANNER_AUTOPILOT_OWNER_TOKEN": "x" * 40,
    })
    monkeypatch.setattr(shutdown, "_database_path", lambda *_: db)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(intent, "expected_database_identity", lambda *_: identity)
    monkeypatch.setattr(maintenance, "_paper_start_quiescent", lambda *_: True)
    monkeypatch.setattr(
        maintenance, "_active_required_flat_proof",
        lambda *_: ("ROBOT_STOPPED", "ROBOT_STOPPED", None),
    )
    monkeypatch.setattr(maintenance, "_editor_telegram_ready", lambda *_: True)
    def get(url, _timeout):
        data = (
            {"ok": True, "component": "paper_backend", "mode": "paper",
             "build_sha": target, "database_identity": identity,
             "paper_live_safe": True, "process_instance_id": "same-process"}
            if url.endswith("/api/health") else
            {"ok": True, "mode": "SCANNER_STOPPED"}
            if url.endswith("/api/scanner/status") else
            {"ok": True, "mode": "OFF"}
            if url.endswith("/api/robot/autopilot") else
            {"ok": True, "healthy": False}
        )
        return SimpleNamespace(status=200, json=lambda: data)
    monkeypatch.setattr(intent, "http_get", get)
    monkeypatch.setattr(
        intent, "http_post_json",
        lambda *_args: pytest.fail("protection not proven: no runtime POST"),
    )
    status = maintenance._start_active_stopped_paper(
        target, root=tmp_path, env_file=None, trusted_uid=os.geteuid(),
    )
    assert status.startswith("BLOCKED: active_stopped_PAPER_protection")

def test_known_required_nonflat_is_identified_before_any_stop_intent(monkeypatch, tmp_path):
    """Only a verified running REQUIRED owner triggers the early isolation."""
    import tools.paper_maintenance as maintenance
    import tools.stop_robot_runtime as shutdown

    monkeypatch.setattr(
        maintenance, "_active_exact_paper_blocker",
        lambda *_a, **_kw: (
            "BLOCKED: active_PAPER_Robot_RECONCILIATION_REQUIRED; "
            "admission_closed; protection_preserved"
        ),
    )
    monkeypatch.setattr(maintenance, "_environment", lambda _env: {})
    monkeypatch.setattr(shutdown, "_database_path", lambda *_: tmp_path / "db")
    monkeypatch.setattr(maintenance, "_active_required_flat_proof", lambda _db: None)
    observed = maintenance._pre_stop_required_nonflat_blocker(
        "b" * 40, root=tmp_path, env_file=None,
    )
    assert observed.startswith("BLOCKED: protected_REQUIRED_nonflat_or_unknown_before_STOP")
    assert "no STOP intent" in observed

    # A durable all-FLAT proof preserves the existing canonical STOP route.
    monkeypatch.setattr(
        maintenance, "_active_required_flat_proof",
        lambda _db: ("ROBOT_RUNNING", "RECONCILIATION_REQUIRED", "recoverable"),
    )
    assert maintenance._pre_stop_required_nonflat_blocker(
        "b" * 40, root=tmp_path, env_file=None,
    ) is None
    # READY or PAUSED is not broadened into a new pre-stop prohibition.
    monkeypatch.setattr(maintenance, "_active_exact_paper_blocker", lambda *_a, **_k: None)
    assert maintenance._pre_stop_required_nonflat_blocker(
        "b" * 40, root=tmp_path, env_file=None,
    ) is None

    # A missing HTTP reply does not claim REQUIRED exposure and does not
    # supplant the canonical STOP controller's established identity checks.
    from tools.runtime_intent import Unreachable
    def backend_unreachable(*_a, **_kw):
        raise Unreachable("no HTTP")
    monkeypatch.setattr(maintenance, "_active_exact_paper_blocker", backend_unreachable)
    assert maintenance._pre_stop_required_nonflat_blocker(
        "b" * 40, root=tmp_path, env_file=None,
    ) is None


def test_deferred_protected_required_leaves_no_stop_marker_and_can_retry_when_flat(
    monkeypatch, tmp_path,
):
    """Known protected failure cannot poison a future exact authorized release."""
    import tools.paper_maintenance as maintenance
    import tools.vps_release_identity as release

    target, previous = "a" * 40, "b" * 40
    root, stage, transactions = (
        tmp_path / "installed", tmp_path / "stage", tmp_path / "transactions"
    )
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_k: previous)
    allowed = {"flat": False}
    steps = []
    def gate(*_a, **_kw):
        return None if allowed["flat"] else (
            "BLOCKED: protected_REQUIRED_nonflat_or_unknown_before_STOP; "
            "no STOP intent, no reconcile, no deploy"
        )
    monkeypatch.setattr(maintenance, "_pre_stop_required_nonflat_blocker", gate)

    class Owner:
        def __init__(self, **_kw):
            pass
        def run(self, scope, *, before_mutation):
            assert scope == "all"
            assert before_mutation() is True
            steps.append("stop")
            return SimpleNamespace(ok=True, runtime_stopped=True)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    def installer(*_a, **_kw):
        steps.append("install")
        return "INSTALLED_STOPPED: exact"
    options = dict(
        root=root, stage=stage, transactions=transactions,
        trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: steps.append("preflight"),
        installer=installer,
        resume=lambda *_a, **_kw: (steps.append("resume"), "READY: EDITOR_ONLY")[1],
    )
    refused = maintenance.deploy_staged_editor_only(target, **options)
    assert refused.startswith("BLOCKED: protected_REQUIRED_nonflat_or_unknown_before_STOP")
    assert steps == ["preflight"]
    assert not (transactions / (".stop-invoked-" + target)).exists()

    allowed["flat"] = True  # independently proven durable FLAT, not a bypass
    accepted = maintenance.deploy_staged_editor_only(target, **options)
    assert accepted == "READY: EDITOR_ONLY"
    assert steps == ["preflight", "preflight", "stop", "install", "resume"]



def test_release_pre_mutation_refusal_does_not_poison_next_update(monkeypatch, tmp_path):
    """The real coordinator owns the marker, not a speculative probe outcome."""
    import tools.paper_maintenance as maintenance
    import tools.stop_robot_runtime as shutdown
    import tools.vps_release_identity as release

    target, previous = "a" * 40, "b" * 40
    root, stage, journal = (tmp_path / "installed", tmp_path / "stage",
                            tmp_path / "transactions")
    root.mkdir()
    stage.mkdir()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: previous)
    monkeypatch.setattr(maintenance, "_pre_stop_required_nonflat_blocker",
                        lambda *_a, **_kw: None)
    marker = journal / (".stop-invoked-" + target)
    mode = {"probe": False}
    calls = []

    class Owner:
        def __init__(self, **_kw):
            pass

        def run(self, scope, *, before_mutation):
            assert not marker.exists()
            if not mode["probe"]:
                return shutdown.ShutdownResult(scope, False, "initial owner health unavailable")
            assert before_mutation() is True
            assert marker.is_file()
            calls.append("stop")
            return shutdown.ShutdownResult(scope, True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    options = dict(
        root=root, stage=stage, transactions=journal, trusted_uid=os.geteuid(),
        preflight=lambda *_a, **_kw: None,
        installer=lambda *_a, **_kw: (calls.append("install"), "INSTALLED_STOPPED: exact")[1],
        resume=lambda *_a, **_kw: "READY: EDITOR_ONLY",
    )
    refused = maintenance.deploy_staged_editor_only(target, **options)
    assert refused.startswith("BLOCKED: canonical_safe_stop_pre_mutation")
    assert not marker.exists()
    assert calls == []
    mode["probe"] = True
    assert maintenance.deploy_staged_editor_only(target, **options) == "READY: EDITOR_ONLY"
    assert calls == ["stop", "install"]


def test_owner_github_status_enable_dispatch_is_isolated(monkeypatch):
    from tools import paper_maintenance as maintenance
    from tools import github_status_reporter as reporter
    calls = []
    monkeypatch.setattr(reporter, "enable_observer",
                        lambda sha: calls.append(sha) or "READY: observer timer")
    assert maintenance.main(["a" * 40, "--action", "github-status-enable"]) == 0
    assert calls == ["a" * 40]
    monkeypatch.setattr(reporter, "enable_observer", lambda sha: "BLOCKED: no token")
    assert maintenance.main(["a" * 40, "--action", "github-status-enable"]) == 2


@pytest.mark.parametrize("stopped_proof", [True, False])
def test_owner_start_after_stop_handles_actual_unreachable_health(
    monkeypatch, tmp_path, capsys, stopped_proof,
):
    """Regression: STOP succeeded, health connection refused before START.

    Exercise the real active-owner probe/Unreachable boundary, not a mock
    returning None. An unavailable active listener must not authorize resume.
    """
    from tools import paper_maintenance as maintenance
    from tools import runtime_intent as intent
    from tools import vps_release_identity as release
    from tools import vps_release_resume as resume

    target = "a" * 40
    identity = "d" * 64
    calls = []
    monkeypatch.setattr(maintenance, "REPO", tmp_path)
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: target)
    monkeypatch.setattr(intent, "expected_database_identity",
                        lambda *_a, **_kw: identity)

    def unavailable(*_a, **_kw):
        raise intent.Unreachable("connection refused")

    monkeypatch.setattr(intent, "http_get", unavailable)
    monkeypatch.setattr(maintenance, "_durable_editor_freeze",
                        lambda *_a, **_kw: identity)
    monkeypatch.setattr(maintenance, "_editor_backend_ready",
                        lambda *_a, **_kw: False)
    monkeypatch.setattr(maintenance, "_editor_runtime_ready",
                        lambda *_a, **_kw: False)

    def stopped_gate(*_a, **_kw):
        calls.append("stopped-proof")
        if not stopped_proof:
            raise resume.ResumeBlocked("PAPER_unit_not_stopped")
        return "RESUME_READY: exact stopped release"

    monkeypatch.setattr(resume, "check_resume", stopped_gate)
    original_resume = maintenance.resume_installed_release
    editor_ready = [False]

    def runner(argv, **_kw):
        calls.append(argv[-1])
        if argv[-1] == "bybitscanner-telegram.service":
            editor_ready[0] = True
        return SimpleNamespace(returncode=0)

    def resume_editor(*args, **kwargs):
        return original_resume(*args, **kwargs, runner=runner,
                               runtime_ready=lambda *_a: editor_ready[0])

    monkeypatch.setattr(maintenance, "resume_installed_release", resume_editor)
    monkeypatch.setattr(maintenance, "_complete_stop_intent",
                        lambda *_a, **_kw: None)
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor",
                        lambda *_a, **_kw: (calls.append("paper"), "READY: full PAPER")[1])
    monkeypatch.setattr(maintenance, "_prepare_approved_editor_stage",
                        lambda *_a, **_kw: pytest.fail("START must not stage a release"))
    monkeypatch.setattr(maintenance, "_stop_exact_installed_paper_once",
                        lambda *_a, **_kw: pytest.fail("never replay STOP"))

    result = maintenance.main([target, "--action", "start"])
    if stopped_proof:
        assert result == 0
        assert calls == ["stopped-proof", "tools.vps_systemd_unit_prepare",
                         "bybitscanner-paper-backend.service",
                         "bybitscanner-telegram.service", "paper"]
        assert "READY: full PAPER" in capsys.readouterr().out
    else:
        assert result == 2
        assert calls == ["stopped-proof"]
        assert "installed_release_not_stopped_and_verified" in capsys.readouterr().out


@pytest.mark.parametrize("configured,loaded,changed,expected", [
    (("1", "1"), ("1", "1"), False, None),
    (("1", "1"), ("1", "0"), False, "preset_not_loaded"),
    (("0", "0"), ("1", "1"), False, "preset_not_loaded"),
    (("1", "0"), ("1", "0"), False, None),
    (("0", "1"), ("0", "1"), False, "preset_invalid"),
    (("yes", "1"), ("1", "1"), False, "preset_invalid"),
    (("1", "1"), ("1", "1"), True, "preset_process_unproven"),
])
def test_explicit_paper_impulse_preset_matches_exact_running_owner(
    monkeypatch, configured, loaded, changed, expected,
):
    from tools import paper_maintenance as m
    from tools import flat_paper_recovery_transition as proof

    target = "a" * 40
    keys = m._IMPULSE_PRESET_KEYS
    env = dict(zip(keys, configured))
    process = dict(zip(keys, loaded))
    process["BYBITSCANNER_BUILD_SHA"] = target
    pids = iter((101, 102 if changed else 101))
    monkeypatch.setattr(proof, "_service_pid", lambda: next(pids))
    monkeypatch.setattr(proof, "_process_start_token", lambda _pid: "123")
    monkeypatch.setattr(proof, "_has_exact_local_listener", lambda _pid: True)
    monkeypatch.setattr(m, "_read_impulse_process_env", lambda _pid: process)
    observed = m._impulse_preset_blocker(env, target)
    if expected is None:
        assert observed is None
    else:
        assert expected in observed


@pytest.mark.parametrize("configured,full_paper,blocked", [
    (("0", "1"), True, True),
    (("yes", "1"), True, True),
    (("1", "1"), True, False),
    (None, True, False),
    (("0", "1"), False, False),
])
def test_fresh_update_preset_refusal_precedes_stop_intent(
    monkeypatch, tmp_path, configured, full_paper, blocked,
):
    from tools import paper_maintenance as m
    from tools import vps_release_identity as identity

    old, target = "a" * 40, "b" * 40
    root, stage = tmp_path / "installed", tmp_path / "stage"
    root.mkdir()
    stage.mkdir()
    transactions = tmp_path / "transactions"
    env = {} if configured is None else dict(zip(m._IMPULSE_PRESET_KEYS, configured))
    monkeypatch.setattr(identity, "verify_release", lambda *_: old)
    monkeypatch.setattr(m, "_environment", lambda *_: env)
    sealed = []
    # Stop at the existing intent boundary, even for the permitted cases.
    monkeypatch.setattr(m, "_record_one_shot_stop_intent",
                        lambda *_a, **_kw: (sealed.append(target), False)[1])
    result = m.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions,
        require_paper_preset=full_paper,
        preflight=lambda *_a, **_kw: None,
        stop=lambda *_: pytest.fail("must not STOP"),
        installer=lambda *_a, **_kw: pytest.fail("must not install"),
        resume=lambda *_a, **_kw: pytest.fail("must not resume"),
    )
    if blocked:
        assert "PAPER_impulse_preset_invalid" in result
        assert "no STOP or deployment" in result
        assert sealed == []
    else:
        assert sealed == [target]
        assert "prior_STOP_outcome_unproven" in result
    assert not (transactions / (".stop-invoked-" + target)).exists()


def test_preset_proof_does_not_expose_other_environment_values(monkeypatch):
    from tools import paper_maintenance as m
    from pathlib import Path

    key = m._IMPULSE_PRESET_KEYS[0]
    raw = (key + "=1\0BYBITSCANNER_BUILD_SHA=" + "a" * 40
           + "\0SECRET_TOKEN=DO_NOT_EXPORT\0").encode("ascii")
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw)
    assert m._read_impulse_process_env(101) == {
        key: "1", "BYBITSCANNER_BUILD_SHA": "a" * 40,
    }
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw + (key + "=0\0").encode("ascii"))
    with pytest.raises(ValueError, match="ambiguous_PAPER_process_environment"):
        m._read_impulse_process_env(101)


def test_preset_mismatch_blocks_start_without_stop_restart_or_admission(monkeypatch, tmp_path):
    from tools import paper_maintenance as m
    from tools import vps_release_identity as release
    target = "a" * 40
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(m, "_durable_editor_freeze", lambda *_: "d" * 64)
    monkeypatch.setattr(m, "_editor_runtime_ready", lambda *_: True)
    monkeypatch.setattr(m, "_environment", lambda *_: dict.fromkeys(m._IMPULSE_PRESET_KEYS, "1"))
    monkeypatch.setattr(m, "_read_impulse_process_env", lambda *_: {})
    from tools import flat_paper_recovery_transition as proof
    monkeypatch.setattr(proof, "_service_pid", lambda: 101)
    monkeypatch.setattr(proof, "_process_start_token", lambda _pid: "123")
    monkeypatch.setattr(proof, "_has_exact_local_listener", lambda _pid: True)
    monkeypatch.setattr(m, "_paper_start_quiescent", lambda *_: pytest.fail("must not start admission"))
    assert "preset_process_unproven" in m.start_installed_paper_from_editor(
        target, root=tmp_path, editor_status="READY: exact editor",
        runner=lambda *_a, **_kw: pytest.fail("must not invoke start"),
    )


def test_active_start_with_saved_preset_mismatch_never_restarts(monkeypatch, tmp_path, capsys):
    from tools import paper_maintenance as m
    from tools import vps_release_identity as release
    target = "a" * 40
    monkeypatch.setattr(m, "REPO", tmp_path)
    monkeypatch.setattr(release, "verify_release", lambda *_: target)
    monkeypatch.setattr(m, "_paper_full_readiness", lambda **_kw: "BLOCKED: not ready")
    monkeypatch.setattr(m, "_active_exact_paper_blocker", lambda *_a, **_kw:
                        "BLOCKED: active_exact_PAPER_not_ready; Robot=ROBOT_RUNNING/READY")
    monkeypatch.setattr(m, "_environment", lambda *_: dict.fromkeys(m._IMPULSE_PRESET_KEYS, "1"))
    monkeypatch.setattr(m, "_impulse_preset_blocker", lambda *_: "BLOCKED: PAPER_impulse_preset_not_loaded")
    for name in ("_recover_active_ingress_overflow", "resume_installed_release",
                 "_stop_exact_installed_paper_once", "_start_active_stopped_paper"):
        monkeypatch.setattr(m, name, lambda *_a, **_kw: pytest.fail("config drift must not mutate"))
    assert m.main([target, "--action", "start"]) == 2
    assert "preset_not_loaded" in capsys.readouterr().out


def test_legacy_no_explicit_impulse_configuration_retains_existing_default(monkeypatch):
    from tools import paper_maintenance as m
    from tools import flat_paper_recovery_transition as proof
    monkeypatch.setattr(proof, "_service_pid", lambda: pytest.fail("no new opt-in"))
    assert m._impulse_preset_blocker({}, "a" * 40) is None


@pytest.mark.parametrize("flag,requires_early", [
    ("_BOX_IMPULSE", False),
    ("_BOX_LIQUIDATION", False),
    ("_WEDGE_REMAINDER", True),
])
def test_new_release_preset_requires_existing_sources(flag, requires_early):
    from tools import paper_maintenance as m

    key = getattr(m, flag)
    flow, early = m._IMPULSE_PRESET_KEYS
    assert "preset_invalid" in m._impulse_preset_configuration_blocker({key: "1"})
    env = {key: "1", flow: "1"}
    assert "preset_invalid" in m._impulse_preset_configuration_blocker(env)
    env[early if requires_early else m._BOX_CAPTURE] = "1"
    assert m._impulse_preset_configuration_blocker(env) is None
    env[key] = "0"
    assert m._impulse_preset_configuration_blocker(env) is None
    env[key] = "yes"
    assert "preset_invalid" in m._impulse_preset_configuration_blocker(env)


@pytest.mark.parametrize("flag", ["_BOX_IMPULSE", "_BOX_LIQUIDATION", "_WEDGE_REMAINDER", "_BOX_CAPTURE"])
@pytest.mark.parametrize("configured,loaded", [("1", "1"), ("1", "0"), ("0", "1")])
def test_new_release_preset_matches_loaded_process(monkeypatch, flag, configured, loaded):
    from tools import paper_maintenance as m
    from tools import flat_paper_recovery_transition as proof

    target = "a" * 40
    key = getattr(m, flag)
    env = dict.fromkeys(m._IMPULSE_PRESET_KEYS, "1")
    env[m._BOX_CAPTURE] = "1"
    env[key] = configured
    process = dict(env, BYBITSCANNER_BUILD_SHA=target)
    process[key] = loaded
    monkeypatch.setattr(proof, "_service_pid", lambda: 101)
    monkeypatch.setattr(proof, "_process_start_token", lambda _pid: "123")
    monkeypatch.setattr(proof, "_has_exact_local_listener", lambda _pid: True)
    monkeypatch.setattr(m, "_read_impulse_process_env", lambda _pid: process)
    result = m._impulse_preset_blocker(env, target)
    if configured == loaded:
        assert result is None
    else:
        assert "preset_not_loaded" in result


def test_new_release_preset_process_reader_allowlist(monkeypatch):
    from tools import paper_maintenance as m
    from pathlib import Path

    flags = dict.fromkeys(m._RELEASE_PRESET_KEYS, "1")
    raw = "\0".join(f"{key}={value}" for key, value in flags.items())
    raw += "\0SECRET_TOKEN=DO_NOT_EXPORT\0"
    monkeypatch.setattr(Path, "read_bytes", lambda _path: raw.encode("ascii"))
    assert m._read_impulse_process_env(101) == flags


def test_release_unit_defaults_preserve_explicit_owner_settings(tmp_path):
    from pathlib import Path
    from tools import paper_maintenance as m

    source = Path(m.__file__).resolve().parents[1]
    flow, early = m._IMPULSE_PRESET_KEYS
    saved = {flow: "1", early: "1", m._BOX_CAPTURE: "1",
             "UNRELATED_SETTING": "unchanged"}
    expected = dict(saved, **{m._BOX_IMPULSE: "1", m._BOX_LIQUIDATION: "1",
                              m._WEDGE_REMAINDER: "1"})
    assert m._release_preset_environment(source, saved) == expected
    assert m._impulse_preset_configuration_blocker(expected) is None
    explicit = dict(saved, **{m._BOX_IMPULSE: "0", m._BOX_LIQUIDATION: "0"})
    resolved = m._release_preset_environment(source, explicit)
    assert resolved[m._BOX_IMPULSE] == resolved[m._BOX_LIQUIDATION] == "0"
    assert resolved[m._WEDGE_REMAINDER] == "1"
    assert saved == {flow: "1", early: "1", m._BOX_CAPTURE: "1",
                     "UNRELATED_SETTING": "unchanged"}
    # Legacy release / test tree must not inherit newer defaults.
    assert m._release_preset_environment(tmp_path, saved) == saved


def test_release_unit_defaults_do_not_manufacture_missing_sources():
    from pathlib import Path
    from tools import paper_maintenance as m

    source = Path(m.__file__).resolve().parents[1]
    effective = m._release_preset_environment(source, {})
    assert effective == dict.fromkeys(
        (m._BOX_IMPULSE, m._BOX_LIQUIDATION, m._WEDGE_REMAINDER), "1")
    assert "preset_invalid" in m._impulse_preset_configuration_blocker(effective)


def test_release_unit_defaults_reject_ambiguous_declaration(tmp_path):
    from tools import paper_maintenance as m

    unit = tmp_path / "deploy/systemd/bybitscanner-paper-backend.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nEnvironment={m._BOX_IMPULSE}=1\nEnvironment={m._BOX_IMPULSE}=0\n")
    with pytest.raises(ValueError, match="declaration unproven"):
        m._release_preset_environment(tmp_path, {})


@pytest.mark.parametrize("defect", (None, "foreign_pid", "duplicate_listener",
                                    "wrong_cmd", "wrong_db", "changed_invocation"))
def test_degraded_telegram_requires_exact_local_owner(monkeypatch, tmp_path, defect):
    from tools import paper_maintenance as m, vps_release_resume as resume

    root, units, proc = (tmp_path / name for name in ("release", "units", "proc"))
    root.mkdir()
    units.mkdir()
    proc.mkdir()
    source = root / "deploy/systemd"
    source.mkdir(parents=True)
    unit = "bybitscanner-telegram.service"
    (source / unit).write_text("exact unit")
    (units / unit).write_text("exact unit")
    worker = proc / "123"
    worker.mkdir()
    (worker / "cwd").symlink_to(root, target_is_directory=True)
    (worker / "cmdline").write_bytes(
        os.fsencode(root / "venv/bin/python") + b"\0"
        + os.fsencode(root / ("other.py" if defect == "wrong_cmd" else "telegram_monitoring.py"))
        + b"\0")
    monkeypatch.setattr(resume, "UNIT_DIR", units)
    monkeypatch.setattr(m, "Path", lambda name: proc if name == "/proc" else Path(name))
    monkeypatch.setattr(m, "_editor_telegram_status",
                        lambda _: "UNPROVEN" if defect == "wrong_db" else "NOT_READY")
    states = []
    def run(argv, **kwargs):
        if argv[0] == "systemctl":
            states.append(1)
            invocation = "b" * 32 if defect == "changed_invocation" and len(states) > 1 else "a" * 32
            out = ("LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=123\n"
                   f"FragmentPath={units / unit}\nDropInPaths=\nInvocationID={invocation}\n")
        else:
            assert argv[:3] == ["ss", "-H", "-ltnp"]
            pid = 124 if defect == "foreign_pid" else 123
            out = f'LISTEN 0 5 127.0.0.1:8766 0.0.0.0:* users:(("python",pid={pid},fd=3))\n'
            if defect == "duplicate_listener":
                out += out
        return SimpleNamespace(returncode=0, stdout=out)
    monkeypatch.setattr(m.subprocess, "run", run)
    assert m._telegram_degraded_owner(root, "d" * 64) is (defect is None)


@pytest.mark.parametrize("defect", (None, "no_stop_receipt", "unknown_owner", "unsafe_core"))
def test_ordinary_degraded_release_seals_distinct_frozen_core_only(
    monkeypatch, tmp_path, defect,
):
    import json
    from tools import paper_maintenance as m, vps_release_identity as release
    from tools import vps_gitless_release_activate as activation

    target, old, identity = "a" * 40, "b" * 40, "d" * 64
    root, stage, transactions = (tmp_path / n for n in ("root", "stage", "transactions"))
    root.mkdir()
    stage.mkdir()
    installed = [old]
    steps = []
    uid = os.geteuid()
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: installed[0])
    monkeypatch.setattr(m, "_pre_stop_required_nonflat_blocker", lambda *_a, **_kw: None)
    monkeypatch.setattr(m, "_impulse_preset_configuration_blocker", lambda *_a: None)
    monkeypatch.setattr(m, "_durable_editor_freeze", lambda *_a: identity)
    monkeypatch.setattr(m, "_editor_backend_ready", lambda *_a: True)
    monkeypatch.setattr(m, "_editor_robot_state", lambda *_a: ("ROBOT_STOPPED", "ROBOT_STOPPED"))
    monkeypatch.setattr(m, "_paper_start_quiescent", lambda *_a: defect != "unsafe_core")
    monkeypatch.setattr(m, "_telegram_degraded_owner", lambda *_a: defect != "unknown_owner")
    class Owner:
        def __init__(self, **_kw):
            pass
        def run(self, scope, *, before_mutation):
            assert scope == "all" and before_mutation()
            steps.append("STOP")
            return SimpleNamespace(ok=True, runtime_stopped=True)
    monkeypatch.setattr(m, "RuntimeShutdown", Owner)
    def install(sha, **kw):
        assert sha == target and kw["stopped_proof"].runtime_stopped
        steps.append("INSTALL")
        journal = transactions / target
        journal.mkdir(mode=0o700)
        blobs = {"terminal/runtime/paper_http_server.py": "e" * 40,
                 "tools/vps_release_identity.py": "e" * 40}
        for name, value in (("old.json", old), ("target.json", target)):
            (journal / name).write_text(json.dumps({"build_sha": value, "blobs": blobs}))
        (journal / "units.json").write_text("{}")
        if defect == "no_stop_receipt":
            (transactions / (".stop-confirmed-" + target)).unlink()
        installed[0] = target
        return "INSTALLED_STOPPED: exact"
    def resume(sha, **kw):
        assert sha == target and kw["allow_degraded_telegram"] is True
        steps.append("RESUME")
        return m._CORE_FROZEN
    monkeypatch.setattr(activation, "activate_staged_release", install)
    monkeypatch.setattr(m, "resume_installed_release", resume)
    result = m.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions, trusted_uid=uid,
        preflight=lambda *_a, **_kw: None, require_paper_preset=True,
        auto_prepare_paused=True, allow_degraded_telegram=True,
    )
    journal = transactions / target
    assert steps == ["STOP", "INSTALL", "RESUME"]
    assert not (journal / "editor-ready").exists()
    if defect is None:
        assert result == m._CORE_FROZEN
        assert m._ordinary_core_frozen_receipt(transactions, target, uid=uid)
        assert m._record_one_shot_stop_intent(transactions, "c" * 40, uid=uid, root=root)
    else:
        assert result.startswith("BLOCKED: core_frozen_receipt_unproven")
        assert not (journal / "paper-core-frozen").exists()


@pytest.mark.parametrize("defect", (None, "unsealed", "foreign_owner", "protection"))
def test_core_only_postcheck_requires_live_proof_and_sealed_transaction(
    monkeypatch, tmp_path, defect,
):
    from tools import paper_maintenance as m, runtime_intent, vps_release_identity
    target = "a" * 40
    monkeypatch.setattr(runtime_intent, "expected_database_identity", lambda *_a: "d" * 64)
    monkeypatch.setattr(vps_release_identity, "verify_release", lambda *_a: target)
    monkeypatch.setattr(m, "_ordinary_core_frozen_receipt",
                        lambda *_a, **_kw: defect != "unsealed")
    monkeypatch.setattr(m, "_telegram_degraded_owner",
                        lambda *_a: defect != "foreign_owner")
    def full(**kw):
        kw["component_report"].update(
            paper_core="UNPROVEN" if defect == "protection" else "READY",
            telegram="NOT_READY")
        return "BLOCKED: full proof"
    monkeypatch.setattr(m, "_paper_full_readiness", full)
    observed = m._paper_update_readiness(root=tmp_path, env_file=None, target=target)
    assert observed == (m._CORE_RUNNING if defect is None else "BLOCKED: full proof")


@pytest.mark.parametrize("defect", (None, "no_late_exit", "wrong_epoch"))
def test_exact_late_telegram_exit_continues_without_replaying_stop(
    monkeypatch, tmp_path, defect,
):
    import json
    from tools import paper_maintenance as m, vps_release_identity as release
    from tools import paper_late_telegram_stop_recovery as late
    from tools import vps_gitless_release_activate as activation

    root, stage, transactions = (tmp_path / n for n in ("root", "stage", "transactions"))
    root.mkdir()
    stage.mkdir()
    transactions.mkdir(mode=0o700)
    marker = transactions / (".stop-invoked-" + late.PRIOR)
    marker.write_bytes(late.MARKER)
    marker.chmod(0o600)
    target = "a" * 40
    uid = os.geteuid()
    installed = [late.OLD]
    steps = []
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: installed[0])
    monkeypatch.setattr(release, "create_manifest", lambda *_a: {"build_sha": target})
    monkeypatch.setattr(m, "_impulse_preset_configuration_blocker", lambda *_a: None)
    monkeypatch.setattr(m, "_durable_editor_freeze", lambda *_a: "d" * 64)
    monkeypatch.setattr(m, "_editor_core_frozen", lambda *_a, **_kw: True)
    def failed_proof(_marker):
        if defect == "no_late_exit":
            raise ValueError("late exit missing")
    def stopped_proof(*_a):
        if defect == "wrong_epoch":
            raise ValueError("STOP epoch changed")
    monkeypatch.setattr(late, "_prove_failure", failed_proof)
    monkeypatch.setattr(late, "_prove_stopped", stopped_proof)
    monkeypatch.setattr(late, "_run", lambda *_a: "")
    def no_stop(*_a, **_kw):
        pytest.fail("canonical STOP replayed")
    monkeypatch.setattr(m, "RuntimeShutdown", no_stop)
    def install(sha, **kw):
        assert sha == target and kw["stopped_proof"].runtime_stopped
        steps.append("INSTALL")
        journal = transactions / target
        journal.mkdir(mode=0o700)
        blobs = {"terminal/runtime/paper_http_server.py": "e" * 40,
                 "tools/vps_release_identity.py": "e" * 40}
        for name, value in (("old.json", late.OLD), ("target.json", target)):
            (journal / name).write_text(json.dumps({"build_sha": value, "blobs": blobs}))
        (journal / "units.json").write_text(json.dumps({u: True for u in activation.UNITS}))
        installed[0] = target
        return "INSTALLED_STOPPED: exact"
    def resume(sha, **kw):
        assert sha == target and kw["allow_degraded_telegram"] is True
        steps.append("RESUME")
        return m._CORE_FROZEN
    monkeypatch.setattr(activation, "activate_staged_release", install)
    monkeypatch.setattr(m, "resume_installed_release", resume)
    result = m.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions, trusted_uid=uid,
        preflight=lambda *_a, **_kw: None, require_paper_preset=True,
        auto_prepare_paused=True, allow_degraded_telegram=True,
    )
    assert marker.read_bytes() == late.MARKER
    assert not (transactions / (".stop-confirmed-" + late.PRIOR)).exists()
    assert not (transactions / (".stop-confirmed-" + target)).exists()
    if defect:
        assert result.startswith("BLOCKED: late_telegram_stop_recovery_unproven")
        assert not steps and not late._path(transactions).exists()
    else:
        assert result == m._CORE_FROZEN and steps == ["INSTALL", "RESUME"]
        assert late.completed(transactions, late.PRIOR, uid=uid)
        assert not late.successor_entitled(transactions, "c" * 40, late.OLD, uid=uid)
        assert m._record_one_shot_stop_intent(transactions, "c" * 40, uid=uid, root=root)


@pytest.mark.parametrize("defect", (None, "foreign_invocation", "missing_exit", "wrong_pid"))
def test_late_telegram_failure_proof_requires_exact_journal_identity(
    monkeypatch, tmp_path, defect,
):
    from tools import paper_late_telegram_stop_recovery as late
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    marker = tmp_path / "marker"
    marker.write_bytes(late.MARKER)
    os.utime(marker, (late.EXIT_SECOND - 90, late.EXIT_SECOND - 90))
    invocation = "a" * 32
    fields = {
        "LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
        "Result": "exit-code", "ExecMainStatus": "2", "InvocationID": invocation,
        "Description": "BybitScanner update-and-start " + late.PRIOR + " origin=windows-powershell",
    }
    monkeypatch.setattr(late, "_run", lambda *_a: "\n".join(f"{k}={v}" for k, v in fields.items()))
    refusal = {"MESSAGE": late.REFUSAL, "_UID": "0", "_SYSTEMD_UNIT": late.UNIT,
               "_SYSTEMD_INVOCATION_ID": ("b"*32 if defect == "foreign_invocation" else invocation),
               "_BOOT_ID": boot, "__REALTIME_TIMESTAMP": str((late.EXIT_SECOND-2)*1000000)}
    exit_record = {"MESSAGE": late.TELEGRAM_EXIT, "_BOOT_ID": boot,
                   "_SYSTEMD_UNIT": "bybitscanner-telegram.service",
                   "_PID": "1" if defect == "wrong_pid" else "1108276",
                   "__REALTIME_TIMESTAMP": str(late.EXIT_SECOND*1000000)}
    monkeypatch.setattr(late, "_journal", lambda unit, *_a:
                        [refusal] if unit == "--unit="+late.UNIT else
                        ([] if defect == "missing_exit" else [exit_record]))
    if defect:
        with pytest.raises(ValueError, match="late_telegram_stop:"):
            late._prove_failure(marker)
    else:
        late._prove_failure(marker)



def test_sealed_backend_original_marker_matches_canonical_writer(tmp_path):
    from tools import paper_maintenance as m
    from tools import paper_sealed_backend_recovery as s

    directory = tmp_path / "transactions"
    uid = os.geteuid()
    assert m._record_one_shot_stop_intent(directory, s.PRIOR, uid=uid)
    marker = directory / (".stop-invoked-" + s.PRIOR)
    original = marker.read_bytes()
    assert original == br"STOP_INVOKED; not install authorization\n"
    assert s._original(directory, uid) == marker
    assert marker.read_bytes() == original
    for incorrect in (b"STOP_INVOKED; not install authorization\n", b""):
        marker.write_bytes(incorrect)
        with pytest.raises(ValueError, match="original_STOP_intent_unproven"):
            s._original(directory, uid)
    marker.write_bytes(original)
    marker.chmod(0o644)
    with pytest.raises(ValueError, match="original_STOP_intent_unproven"):
        s._original(directory, uid)


@pytest.mark.parametrize("defect", (None, "epoch", "prior_attempt", "unknown_exit"))
def test_sealed_backend_exact_handoff_is_one_shot(monkeypatch, tmp_path, defect):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from tools import paper_sealed_backend_recovery as s
    from tools import vps_release_identity as release

    root, stage, directory = (tmp_path / n for n in ("root", "stage", "transactions"))
    root.mkdir()
    stage.mkdir()
    directory.mkdir(mode=0o700)
    db = root / "paper.sqlite3"
    db.touch()
    marker = directory / (".stop-invoked-" + s.PRIOR)
    marker.write_bytes(s.MARKER)
    marker.chmod(0o600)
    target = "a" * 40
    uid = os.geteuid()
    steps = []
    # Simulate the protected staged execution boundary, not a local signal.
    monkeypatch.setattr(s, "__file__", str(stage / "tools" / "paper_sealed_backend_recovery.py"))
    monkeypatch.setattr(s.os, "geteuid", lambda: 0)
    monkeypatch.setattr(s, "_trusted_journal", lambda *_a: None)
    monkeypatch.setattr(s, "_trusted_file", lambda path, _uid: path.read_bytes())
    monkeypatch.setattr(release, "verify_release", lambda *_a: s.OLD)
    monkeypatch.setattr(release, "create_manifest", lambda *_a: {"build_sha": target})
    monkeypatch.setattr(s, "_run", lambda *_a: "")
    monkeypatch.setattr(s, "_environment", lambda *_a: {})
    monkeypatch.setattr(s, "_database_path", lambda *_a: db)
    monkeypatch.setattr(s, "_prove_failure", lambda *_a: ("boot", 123))
    monkeypatch.setattr(s, "RuntimeShutdown", lambda **_kw: SimpleNamespace(
        _backend="http://127.0.0.1:8765", _telegram="http://127.0.0.1:8766"))
    monkeypatch.setattr(s, "_systemd_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(s, "_telegram_state", lambda *_a: s.PRESENT)
    monkeypatch.setattr(s, "_attest_backend", lambda *_a: None)
    monkeypatch.setattr(s, "_frozen_snapshot", lambda *_a: nullcontext(object()))
    def epoch(*_a):
        if defect == "epoch":
            raise ValueError("epoch changed")
    monkeypatch.setattr(s, "_prove_epoch", epoch)
    monkeypatch.setattr(s, "_service_pid", lambda: s.PID)
    monkeypatch.setattr(s, "_process_start_token", lambda _pid: s.START)
    monkeypatch.setattr(s, "_has_exact_local_listener", lambda _pid: True)
    def signal(pid, start):
        assert (pid, start) == (s.PID, s.START)
        assert s._receipt(directory, "attempt", target, 0)
        steps.append("SIGNAL")
    monkeypatch.setattr(s, "_send_exact_sigint", signal)
    def wait(_uid):
        if defect == "unknown_exit":
            raise ValueError("exit unknown")
        steps.append("EXIT")
    monkeypatch.setattr(s, "_wait_backend_exit", wait)
    monkeypatch.setattr(s, "_finish_telegram", lambda *_a: steps.append("TELEGRAM"))
    monkeypatch.setattr(s, "_prove_stopped", lambda *_a: steps.append("STOPPED"))
    if defect == "prior_attempt":
        s._record(directory, "attempt", target)
    kwargs = dict(stage=stage, root=root, env_file=None, uid=0)
    if defect:
        with pytest.raises(ValueError):
            s.seal(directory, target, **kwargs)
        assert steps == (["SIGNAL"] if defect == "unknown_exit" else [])
        assert not s._path(directory, "proven").exists()
        if defect == "unknown_exit":
            with pytest.raises(ValueError, match="no_replay"):
                s.seal(directory, target, **kwargs)
            assert steps == ["SIGNAL"]
    else:
        s.seal(directory, target, **kwargs)
        assert steps == ["SIGNAL", "EXIT", "TELEGRAM", "STOPPED"]
        assert s._receipt(directory, "proven", target, 0)
        s.seal(directory, target, **kwargs)
        assert steps == ["SIGNAL", "EXIT", "TELEGRAM", "STOPPED", "STOPPED"]
    assert marker.read_bytes() == s.MARKER
    assert not (directory / (".stop-confirmed-" + s.PRIOR)).exists()


def test_sealed_handoff_waits_for_systemd_without_repeating_signal(monkeypatch):
    from tools import paper_sealed_backend_recovery as s
    from tools.vps_release_resume import ResumeBlocked

    attempts = []
    def state(unit, **_kw):
        attempts.append(unit)
        if len(attempts) == 1:
            raise ResumeBlocked("PAPER_unit_not_stopped")
        return {"ActiveState": "inactive", "MainPID": "0"}
    monkeypatch.setattr(s, "_systemd_state", state)
    monkeypatch.setattr(s, "_fields", lambda *_a: {"ActiveState": "deactivating", "MainPID": "0"})
    monkeypatch.setattr(s, "_assert_no_ports", lambda ports: assert_port(ports))
    def assert_port(ports):
        assert ports == (8765,)
    monkeypatch.setattr(s, "_send_exact_sigint", lambda *_a: pytest.fail("signal replay"))
    elapsed = [0.]
    s._wait_exact_exit(s.BACKEND, s.PID, 8765, 0,
                       clock=lambda: elapsed[0],
                       sleep=lambda delay: elapsed.__setitem__(0, elapsed[0] + delay),
                       pid_exists=lambda _pid: False)
    assert attempts == [s.BACKEND, s.BACKEND]
    assert elapsed[0] == 0.25


@pytest.mark.parametrize("defect", (
    None, "wrong_request", "wrong_boot", "missing_exit", "later_start",
    "wrong_epoch", "foreign_attempt", "target_transaction",
))
def test_consumed_sealed_handoff_continues_only_after_exact_exit_proof(
    monkeypatch, tmp_path, defect,
):
    import json
    from tools import paper_sealed_backend_recovery as s
    from tools import vps_release_identity as release
    from tools import vps_owner_control as control

    directory, root, stage = (tmp_path / n for n in ("transactions", "root", "stage"))
    directory.mkdir(mode=0o700)
    root.mkdir()
    stage.mkdir()
    db = root / "paper.sqlite3"
    db.touch()
    marker = directory / (".stop-invoked-" + s.PRIOR)
    marker.write_bytes(s.MARKER)
    marker.chmod(0o600)
    target = "a" * 40
    uid = os.geteuid()
    attempt_sha = "b" * 40 if defect == "foreign_attempt" else s.INTERRUPTED_TARGET
    s._record(directory, "attempt", attempt_sha)
    attempt = s._path(directory, "attempt")
    attempted = s.INTERRUPTED_EXITS[0][2] - 3
    os.utime(attempt, (attempted, attempted))
    attempt_bytes = attempt.read_bytes()
    if defect == "target_transaction":
        (directory / s.INTERRUPTED_TARGET).mkdir()
    intent = {
        "schema": 1, "request_id": s.INTERRUPTED_REQUEST, "action": "update",
        "target_sha": s.INTERRUPTED_TARGET, "origin": "windows-pc",
        "expected_installed_sha": s.OLD, "staged_coordinator": True,
    }
    if defect == "wrong_request":
        intent["origin"] = "foreign"
    path = control._owner_request_path(s.INTERRUPTED_REQUEST, root=directory, trusted_uid=uid)
    path.write_bytes((json.dumps(intent, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))
    path.chmod(0o600)
    invocation = "a" * 32
    boot = "b" * 32
    fields = {"LoadState": "loaded", "ActiveState": "failed", "SubState": "failed",
              "Result": "exit-code", "ExecMainStatus": "2", "InvocationID": invocation,
              "Description": "BybitScanner update " + s.INTERRUPTED_TARGET + " origin=windows-pc"}
    refusal = {"MESSAGE": s.INTERRUPTED_REFUSAL, "_UID": "0",
               "_SYSTEMD_UNIT": s.INTERRUPTED_UNIT, "_SYSTEMD_INVOCATION_ID": invocation,
               "_BOOT_ID": "foreign" if defect == "wrong_boot" else boot,
               "__REALTIME_TIMESTAMP": str(s.INTERRUPTED_EXITS[0][2] * 1000000)}
    def journal(*args):
        if args[0] == "--unit="+s.INTERRUPTED_UNIT:
            return [refusal]
        for unit, pid, second in s.INTERRUPTED_EXITS:
            if args[0] == "--unit="+unit:
                if defect == "missing_exit" and unit == s.TELEGRAM_UNIT:
                    return []
                row = {"MESSAGE": unit + ": Deactivated successfully.",
                       "_PID": "1", "_UID": "0", "_BOOT_ID": boot,
                       "__REALTIME_TIMESTAMP": str(second * 1000000)}
                if defect == "later_start":
                    return [row, {**row, "MESSAGE": "Started " + unit,
                                  "__REALTIME_TIMESTAMP": str((second+1)*1000000)}]
                return [row]
        pytest.fail("unexpected journal query")
    monkeypatch.setattr(s, "__file__", str(stage / "tools/paper_sealed_backend_recovery.py"))
    monkeypatch.setattr(s.os, "geteuid", lambda: 0)
    # Preserve real receipt bytes and canonical path contracts; test uid may differ from root.
    monkeypatch.setattr(s, "_trusted_journal", lambda *_a: None)
    monkeypatch.setattr(s, "_trusted_file", lambda p, _uid: p.read_bytes())
    monkeypatch.setattr(control, "_owner_request_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(release, "verify_release", lambda *_a: s.OLD)
    monkeypatch.setattr(release, "create_manifest", lambda *_a: {"build_sha": target})
    monkeypatch.setattr(s, "_run", lambda *_a: "")
    monkeypatch.setattr(s, "_environment", lambda *_a: {})
    monkeypatch.setattr(s, "_database_path", lambda *_a: db)
    monkeypatch.setattr(s, "_prove_failure", lambda *_a: (boot, attempted-1))
    monkeypatch.setattr(s, "_fields", lambda *_a: fields)
    monkeypatch.setattr(s, "_journal", journal)
    monkeypatch.setattr(s, "_unit", lambda *_a: {"ActiveState": "inactive", "MainPID": "0"})
    monkeypatch.setattr(s, "INTERRUPTED_EXITS", tuple(
        (unit, 99999990+i, second) for i, (unit, pid, second) in enumerate(s.INTERRUPTED_EXITS)))
    def stopped(*_a):
        if defect == "wrong_epoch":
            raise ValueError("epoch changed")
    monkeypatch.setattr(s, "_prove_stopped", stopped)
    monkeypatch.setattr(s, "RuntimeShutdown", lambda **_kw: pytest.fail("new runtime shutdown"))
    monkeypatch.setattr(s, "_send_exact_sigint", lambda *_a: pytest.fail("signal replay"))
    kwargs = dict(stage=stage, root=root, env_file=None, uid=0, allow_interrupted=True)
    if defect:
        with pytest.raises(ValueError):
            s.seal(directory, target, **kwargs)
        assert not s._path(directory, "proven").exists()
    else:
        with pytest.raises(ValueError, match="requires_pinned_EDITOR_ONLY"):
            s.seal(directory, target, **{**kwargs, "allow_interrupted": False})
        # Use the actual monolith coordinator and actual consumed-attempt seal
        # through all remaining phases. Only external I/O boundaries are faked.
        from tools import paper_maintenance as m
        from tools import vps_gitless_release_activate as activation
        from tools import vps_manual_main_gateway as gateway
        from tools import vps_terminal_frontend_publish as frontend

        steps = []
        installed = [s.OLD]
        monkeypatch.setattr(release, "verify_release", lambda *_a: installed[0])
        monkeypatch.setattr(m, "_impulse_preset_configuration_blocker", lambda *_a: None)
        monkeypatch.setattr(m, "_release_preset_environment", lambda *_a: {})
        monkeypatch.setattr(m, "_environment", lambda *_a: {})
        monkeypatch.setattr(m, "_require_gateway_coordinator_contract", lambda *_a: None)
        monkeypatch.setattr(gateway, "inspect_authenticated_site", lambda **_kw: steps.append("AUTH_PREFLIGHT"))
        monkeypatch.setattr(frontend, "inspect_bundle", lambda *_a: steps.append("BUNDLE_PREFLIGHT"))
        monkeypatch.setattr(m, "_proven_prior_exceptional_completion", lambda *_a, **_kw: False)
        monkeypatch.setattr(m, "RuntimeShutdown", lambda **_kw: pytest.fail("canonical STOP replay"))
        monkeypatch.setattr(m, "_start_active_stopped_paper", lambda *_a, **_kw: pytest.fail("PAPER START"))
        for rel in ("deploy/systemd/bybitscanner-manual-main-read.service",
                    "deploy/terminal_ingress/nginx-authenticated.conf"):
            f = stage / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()
        def gateway_phase(phase, sha, **_kw):
            assert sha == (s.OLD if phase == "quiesce" else target)
            assert phase in ("quiesce", "prepare")
            assert s._receipt(directory, "proven", target, 0)
            steps.append("MAIN_"+phase.upper())
            return "READY: gateway"
        monkeypatch.setattr(m, "_installed_gateway_phase", gateway_phase)
        def install(sha, **kw):
            assert sha == target and kw["stopped_proof"].runtime_stopped
            steps.append("INSTALL")
            journal = directory / target
            journal.mkdir(mode=0o700)
            blobs = {"terminal/runtime/paper_http_server.py": "e" * 40,
                     "tools/vps_release_identity.py": "e" * 40}
            for name, value in (("old.json", s.OLD), ("target.json", target)):
                (journal / name).write_text(json.dumps({"build_sha": value, "blobs": blobs}))
            (journal / "units.json").write_text(json.dumps({u: True for u in activation.UNITS}))
            installed[0] = target
            return "INSTALLED_STOPPED: exact"
        def resume(sha, **kw):
            assert sha == target and not kw.get("allow_degraded_telegram", False)
            steps.append("EDITOR")
            return "READY: exact EDITOR_ONLY"
        def publish(sha, **kw):
            assert sha == target and (directory / target / "editor-ready").read_bytes() == target.encode("ascii")
            steps.append("FRONTEND")
            return "FRONTEND_READY: exact"
        monkeypatch.setattr(activation, "activate_staged_release", install)
        monkeypatch.setattr(m, "resume_installed_release", resume)
        monkeypatch.setattr(frontend, "publish_frontend", publish)
        # Exercise the production root-only seal with simulated root identity,
        # while installer journals retain the real CI user's ownership.
        real_seal = s.seal
        monkeypatch.setattr(s, "seal", lambda *args, **kw: real_seal(
            *args, **{**kw, "uid": 0}))
        result = m.deploy_staged_editor_only(
            target, stage=stage, root=root, transactions=directory, trusted_uid=uid,
            preflight=lambda *_a, **_kw: steps.append("INSTALL_PREFLIGHT"),
            frontend_bundle=stage / "dist", sealed_backend_editor_only=True,
        )
        assert result == "READY: exact EDITOR_ONLY"
        assert steps == ["BUNDLE_PREFLIGHT", "AUTH_PREFLIGHT", "INSTALL_PREFLIGHT",
                         "MAIN_QUIESCE", "INSTALL", "EDITOR", "MAIN_PREPARE", "FRONTEND"]
        assert s.completed(directory, s.PRIOR, uid=uid)
        assert not s.successor_entitled(directory, "c"*40, s.OLD, uid=uid)
        with pytest.raises(ValueError):
            s.seal(directory, "c" * 40, **kwargs)
    assert attempt.read_bytes() == attempt_bytes
    assert marker.read_bytes() == s.MARKER
    assert not (directory / (".stop-confirmed-" + s.PRIOR)).exists()


@pytest.mark.parametrize("defect", (None, "missing_seal", "foreign_boot", "wrong_pid"))
def test_sealed_backend_continuation_requires_exact_seal_journal(monkeypatch, tmp_path, defect):
    from tools import paper_sealed_backend_recovery as s
    # Deliberately isolate the journal predicate from real host /proc.
    invocation = "a" * 32
    row = {"MESSAGE": s.SEAL_MESSAGE, "_PID": str(s.PID), "_BOOT_ID": "boot",
           "_SYSTEMD_UNIT": s.BACKEND, "_SYSTEMD_INVOCATION_ID": invocation,
           "__REALTIME_TIMESTAMP": str(1797095108000000)}
    if defect == "foreign_boot":
        row["_BOOT_ID"] = "other"
    if defect == "wrong_pid":
        row["_PID"] = "1"
    if defect == "missing_seal":
        row["MESSAGE"] = "unrelated"
    monkeypatch.setattr(s, "_journal", lambda *_a: [row])
    if defect:
        with pytest.raises(ValueError, match="exact_seal_evidence_missing"):
            s._prove_seal(invocation, "boot", 1797093000)
    else:
        s._prove_seal(invocation, "boot", 1797093000)


@pytest.mark.parametrize("defect, editor_only", (
    (None, False), ("no_late_exit", False), ("wrong_epoch", False),
    (None, True), ("no_late_exit", True), ("wrong_epoch", True),
    ("missing_marker", True), ("ambiguous_marker", True),
))
def test_exact_sealed_backend_exit_continues_without_replaying_stop(
    monkeypatch, tmp_path, defect, editor_only,
):
    import json
    from tools import paper_maintenance as m, vps_release_identity as release
    from tools import paper_sealed_backend_recovery as late
    from tools import vps_gitless_release_activate as activation

    root, stage, transactions = (tmp_path / n for n in ("root", "stage", "transactions"))
    root.mkdir()
    stage.mkdir()
    transactions.mkdir(mode=0o700)
    marker = transactions / (".stop-invoked-" + late.PRIOR)
    assert m._record_one_shot_stop_intent(
        transactions, late.PRIOR, uid=os.geteuid(), root=root,
    )
    if defect == "missing_marker":
        marker.unlink()
    if defect == "ambiguous_marker":
        extra = transactions / (".stop-invoked-" + "b" * 40)
        extra.write_bytes(late.MARKER)
        extra.chmod(0o600)
    target = "a" * 40
    uid = os.geteuid()
    installed = [late.OLD]
    steps = []
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: installed[0])
    monkeypatch.setattr(release, "create_manifest", lambda *_a: {"build_sha": target})
    monkeypatch.setattr(m, "_impulse_preset_configuration_blocker", lambda *_a: None)
    monkeypatch.setattr(m, "_durable_editor_freeze", lambda *_a: "d" * 64)
    monkeypatch.setattr(m, "_editor_core_frozen", lambda *_a, **_kw: True)
    def failed_proof(_marker):
        if defect == "no_late_exit":
            raise ValueError("late exit missing")
    def stopped_proof(*_a):
        if defect == "wrong_epoch":
            raise ValueError("STOP epoch changed")
    def seal(directory, sha, **kw):
        failed_proof(marker)
        stopped_proof()
        late._record(directory, "attempt", sha)
        late._record(directory, "proven", sha)
    monkeypatch.setattr(late, "seal", seal)
    def no_stop(*_a, **_kw):
        pytest.fail("canonical STOP replayed")
    monkeypatch.setattr(m, "RuntimeShutdown", no_stop)
    def install(sha, **kw):
        assert sha == target and kw["stopped_proof"].runtime_stopped
        steps.append("INSTALL")
        journal = transactions / target
        journal.mkdir(mode=0o700)
        blobs = {"terminal/runtime/paper_http_server.py": "e" * 40,
                 "tools/vps_release_identity.py": "e" * 40}
        for name, value in (("old.json", late.OLD), ("target.json", target)):
            (journal / name).write_text(json.dumps({"build_sha": value, "blobs": blobs}))
        (journal / "units.json").write_text(json.dumps({u: True for u in activation.UNITS}))
        installed[0] = target
        return "INSTALLED_STOPPED: exact"
    def resume(sha, **kw):
        assert sha == target
        assert kw.get("allow_degraded_telegram", False) is not editor_only
        steps.append("RESUME")
        return "READY: exact EDITOR_ONLY" if editor_only else m._CORE_FROZEN
    monkeypatch.setattr(activation, "activate_staged_release", install)
    monkeypatch.setattr(m, "resume_installed_release", resume)
    result = m.deploy_staged_editor_only(
        target, stage=stage, root=root, transactions=transactions, trusted_uid=uid,
        preflight=lambda *_a, **_kw: None, require_paper_preset=not editor_only,
        auto_prepare_paused=not editor_only, allow_degraded_telegram=not editor_only,
        sealed_backend_editor_only=editor_only,
    )
    if defect == "missing_marker":
        assert not marker.exists()
    else:
        assert marker.read_bytes() == late.MARKER
    assert not (transactions / (".stop-confirmed-" + late.PRIOR)).exists()
    assert not (transactions / (".stop-confirmed-" + target)).exists()
    if defect:
        expected = ("BLOCKED: sealed_backend_editor_only_prior_STOP_missing_or_ambiguous"
                    if defect in ("missing_marker", "ambiguous_marker")
                    else "BLOCKED: sealed_backend_stop_recovery_unproven")
        assert result.startswith(expected)
        assert not steps and not late._path(transactions, "proven").exists()
    else:
        expected = "READY: exact EDITOR_ONLY" if editor_only else m._CORE_FROZEN
        assert result == expected and steps == ["INSTALL", "RESUME"]
        assert late.completed(transactions, late.PRIOR, uid=uid)
        assert not late.successor_entitled(transactions, "c" * 40, late.OLD, uid=uid)
        assert m._record_one_shot_stop_intent(transactions, "c" * 40, uid=uid, root=root)



@pytest.mark.parametrize("verified_stage", (True, False))
def test_pinned_sealed_backend_owner_update_never_starts_paper(
    monkeypatch, tmp_path, verified_stage,
):
    from contextlib import nullcontext
    from tools import paper_maintenance as m, vps_release_identity as release
    from tools import paper_sealed_backend_recovery as late

    target = "a" * 40
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(m, "REPO", tmp_path)
    monkeypatch.setattr(m, "_owner_action_lifecycle_guard", lambda: nullcontext())
    monkeypatch.setattr(release, "verify_release", lambda *_a, **_kw: late.OLD)
    monkeypatch.setattr(m, "_verified_staged_module_bootstrap",
                        lambda *_a, **_kw: verified_stage)
    steps = []
    def prepare(sha):
        assert sha == target
        steps.append("STAGE")
        return stage
    monkeypatch.setattr(m, "_prepare_approved_editor_stage", prepare)
    monkeypatch.setattr(m, "_prepare_editor_frontend_bundle", lambda *_a, **_kw: None)
    def deploy(sha, **kw):
        assert sha == target and kw["stage"] == stage
        assert kw["sealed_backend_editor_only"] is True
        assert kw["require_paper_preset"] is False
        assert kw["auto_prepare_paused"] is False
        assert not kw.get("allow_degraded_telegram", False)
        steps.append("EDITOR_ONLY")
        return "READY: exact EDITOR_ONLY"
    monkeypatch.setattr(m, "deploy_staged_editor_only", deploy)
    def forbidden(*_a, **_kw):
        pytest.fail("unapproved runtime or generic maintenance action")
    monkeypatch.setattr(m, "start_installed_paper_from_editor", forbidden)
    monkeypatch.setattr(m, "run_maintenance", forbidden)
    rc = m.main([target, "--action", "update",
                 "--expected-installed-sha", late.OLD])
    assert rc == (0 if verified_stage else 2)
    assert steps == (["STAGE", "EDITOR_ONLY"] if verified_stage else [])


@pytest.mark.parametrize("defect", (None, "wrong_action", "wrong_target", "unknown_refusal"))
def test_standalone_unsealed_refusal_binds_original_owner_request(
    monkeypatch, interrupted_stop_case, defect,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_owner_control as owner_control

    root, stage, journal, old, original, target, request, marker, epoch = interrupted_stop_case
    clean = ("ROBOT_STOPPED", "ROBOT_STOPPED", None, epoch[3], epoch[4])
    prior = maintenance._owner_stop_only_target(old, "exact-instance")
    marker.rename(journal / (".stop-invoked-" + prior))
    path = journal / (".owner-request-" + request)
    record = json.loads(path.read_bytes())
    record["action"] = "update" if defect == "wrong_action" else "stop"
    record["target_sha"] = target if defect == "wrong_target" else old
    # Keep the protected request timestamp earlier than the original marker.
    path.write_bytes((json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))
    invoked = (journal / (".stop-invoked-" + prior)).stat().st_mtime_ns
    os.utime(path, ns=(invoked - 1, invoked - 1))
    original_fields = owner_control._read_owner_fields
    monkeypatch.setattr(owner_control, "_read_owner_fields", lambda rid: {
        **original_fields(rid),
        "Description": "BybitScanner stop " + old + " origin=owner-test",
    } if rid == request else {})
    original_run = maintenance.subprocess.run
    def journal_read(argv, **kwargs):
        response = original_run(argv, **kwargs)
        row = json.loads(response.stdout)
        row["MESSAGE"] = ("BLOCKED: canonical_PAPER_STOP_unproven: STOP BLOCKED: "
                          + ("unknown outcome" if defect == "unknown_refusal"
                             else "PAPER backend refused shutdown: runtime_shutdown_unavailable")
                          + "; no retry")
        return subprocess.CompletedProcess(argv, 0, json.dumps(row) + "\n", "")
    monkeypatch.setattr(maintenance.subprocess, "run", journal_read)
    if defect:
        with pytest.raises(ValueError, match="failed_owner_request_unproven"):
            maintenance._failed_interrupted_stop_request(
                journal, old, prior, clean, uid=os.geteuid(),
                final_shutdown=True, standalone=True,
            )
    else:
        assert maintenance._failed_interrupted_stop_request(
            journal, old, prior, clean, uid=os.geteuid(),
            final_shutdown=True, standalone=True,
        ) == request
        with pytest.raises(ValueError, match="failed_owner_request_unproven"):
            maintenance._failed_interrupted_stop_request(
                journal, old, prior, clean, uid=os.geteuid(), final_shutdown=True,
            )


@pytest.mark.parametrize("outcome", (
    "success", "unproven", "drift", "lost", "other_intent", "conflicting_ready",
))
def test_standalone_unsealed_stop_only_continues_final_phases(
    monkeypatch, unsealed_paused_case, outcome,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_gitless_release_activate as activate
    from tools import stop_robot_runtime as stop_runtime
    from tools.stop_robot_runtime import ShutdownResult, SCOPE_ALL

    root, stage, journal, old, original, target, marker = unsealed_paused_case
    prior = maintenance._owner_stop_only_target(old, "exact-instance")
    marker.rename(journal / (".stop-invoked-" + prior))
    if outcome == "other_intent":
        extra = journal / (".stop-invoked-" + "f" * 40)
        extra.write_bytes(b"STOP_INVOKED; not install authorization\\n")
        extra.chmod(0o600)
        monkeypatch.setattr(maintenance, "_proven_prior_exceptional_completion", lambda *_a, **_kw: False)
    if outcome == "conflicting_ready":
        ready = journal / (".owner-stop-only-ready-" + prior)
        ready.write_text(old + ":" + prior + "\n")
        ready.chmod(0o600)
    monkeypatch.setattr(maintenance, "REPO", root)
    monkeypatch.setattr(activate, "TRANSACTIONS", journal)
    monkeypatch.setattr(stop_runtime, "_database_path", lambda *_a: root / "paper.sqlite3")
    calls = []

    def prove(directory, actual_old, actual_prior, **kwargs):
        assert (directory, actual_old, actual_prior) == (journal, old, prior)
        assert kwargs["standalone"] is True
        calls.append("proof")
        if outcome == "unproven":
            raise ValueError("unproven")
        return ("d" * 32, ("ROBOT_STOPPED", "ROBOT_STOPPED", None, 1, 2),
                "exact-instance", 124 if outcome == "drift" and len(calls) > 1 else 123, "456")

    class Owner:
        _backend = "http://127.0.0.1:8765"
        def __init__(self, **_kwargs):
            pass
        def _get(self, *_a):
            return 200, {"process_instance_id": "exact-instance"}
        def run(self, *_a):
            pytest.fail("canonical STOP must never replay")
        def continue_known_unsealed_shutdown(self, sha, instance):
            assert (sha, instance) == (old, "exact-instance")
            assert maintenance._unsealed_paused_receipt(
                journal, old, prior, old, "invoked", os.geteuid())
            calls.append("final-phases")
            if outcome == "lost":
                raise TimeoutError("unknown final POST")
            return ShutdownResult(SCOPE_ALL, True, "stopped", runtime_stopped=True)

    monkeypatch.setattr(maintenance, "_prove_unsealed_shutdown_refusal", prove)
    monkeypatch.setattr(maintenance, "RuntimeShutdown", Owner)
    def run():
        return maintenance._continue_standalone_unsealed_stop(
            old, env_file=None, trusted_uid=os.geteuid(),
        )
    result = run()
    if outcome == "success":
        assert result.startswith("READY:")
        assert calls == ["proof", "proof", "final-phases"]
        assert maintenance._proven_prior_exceptional_completion(
            journal, prior, root=root, uid=os.geteuid(),
        )
    else:
        assert result.startswith("BLOCKED:")
        assert not maintenance._unsealed_standalone_stop_completed(journal, prior, uid=os.geteuid())
    assert not (journal / (".stop-confirmed-" + prior)).exists()
    assert not (journal / prior).exists()
    count = calls.count("final-phases")
    assert count == (1 if outcome in ("success", "lost") else 0)
    assert run().startswith("BLOCKED:")
    assert calls.count("final-phases") == count


@pytest.mark.parametrize("verified_stage, installed_matches", (
    (True, True), (False, True), (True, False),
))
def test_standalone_stop_owner_action_requires_stage_and_exact_predecessor(
    monkeypatch, tmp_path, verified_stage, installed_matches,
):
    from tools import paper_maintenance as maintenance
    from tools import vps_release_identity as identity

    old, stage_sha = "b" * 40, "a" * 40
    monkeypatch.setattr(maintenance, "REPO", tmp_path)
    monkeypatch.setattr(identity, "verify_release",
                        lambda *_a, **_kw: old if installed_matches else "c" * 40)
    monkeypatch.setattr(maintenance, "_verified_staged_module_bootstrap",
                        lambda *_a, **_kw: verified_stage)
    calls = []
    def continue_stop(sha, **kwargs):
        assert sha == old
        calls.append("final-only")
        return "READY: final phases"
    def forbidden(*_a, **_kw):
        pytest.fail("unapproved STOP, update or start")
    monkeypatch.setattr(maintenance, "_continue_standalone_unsealed_stop", continue_stop)
    monkeypatch.setattr(maintenance, "_stop_exact_installed_paper_once", forbidden)
    monkeypatch.setattr(maintenance, "deploy_staged_editor_only", forbidden)
    monkeypatch.setattr(maintenance, "start_installed_paper_from_editor", forbidden)
    monkeypatch.setattr(maintenance, "run_maintenance", forbidden)
    rc = maintenance.main([stage_sha, "--action", "stop-after-unsealed-refusal",
                           "--expected-installed-sha", old])
    allowed = verified_stage and installed_matches
    assert rc == (0 if allowed else 2)
    assert calls == (["final-only"] if allowed else [])
