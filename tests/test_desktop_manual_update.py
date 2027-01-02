"""Offline owner-clicked desktop update contracts; no network or VPS."""
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import subprocess
from zipfile import ZipFile

import pytest

from research.local_replay_viewer import desktop_update as updates
from research.local_replay_viewer.simulator_self_update import (
    _copy_state, _unpack_release,
)
from tools import manager_self_update as manager

from research.local_replay_viewer.component_paths import DesktopPaths


def test_desktop_paths_preserve_legacy_layout(tmp_path, monkeypatch):
    app_data = tmp_path / "AppData" / "Local"
    home = app_data / "BybitScanner"
    # A new project-location environment variable must not redirect installed apps.
    monkeypatch.setenv("BYBITSCANNER_HOME", str(tmp_path / "untrusted"))
    paths = DesktopPaths.legacy(app_data)
    assert paths.manager == home / "VPSManager"
    assert paths.machine_time == home / "MachineTime"
    assert paths.simulator2 == home / "Simulator2"
    assert paths.machine_time_releases == home / "MachineTime" / "releases"
    assert paths.machine_time_environments == home / "MachineTime" / "python-envs"
    assert paths.machine_time_public_cache == home / "MachineTime" / "public-m5-cache"
    assert not app_data.exists()


def test_desktop_paths_explicit_home_is_only_a_layout(tmp_path):
    old_home = tmp_path / "old" / "BybitScanner"
    old_home.mkdir(parents=True)
    evidence = old_home / "unique.txt"
    evidence.write_bytes(b"keep")
    planned = tmp_path / "project" / ".local"
    paths = DesktopPaths(planned)
    assert paths.manager == planned / "VPSManager"
    assert paths.machine_time_releases == planned / "MachineTime" / "releases"
    assert evidence.read_bytes() == b"keep"
    assert not planned.exists()


def test_machine_time_installed_root_uses_legacy_layout(tmp_path, monkeypatch):
    from research.local_replay_viewer import launch_bridge_agent

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    sha = "a" * 40
    root = tmp_path / "BybitScanner" / "MachineTime" / "releases"
    here = root / sha / "MachineTime"
    here.mkdir(parents=True)
    (here / "desktop-build-sha.txt").write_text(sha, encoding="ascii")
    assert launch_bridge_agent._installed_releases(here) == root.resolve()
    assert launch_bridge_agent._config_path(here) == root.resolve().parent / "simulator-v2-data" / "launch-bridge.json"
    assert launch_bridge_agent._installed_releases(tmp_path) is None


def test_machine_time_environment_keeps_legacy_fallback(tmp_path, monkeypatch):
    from research.local_replay_viewer import launch_environment as launch

    app_data = tmp_path / "AppData"
    release = tmp_path / "old-release"
    legacy = release / ".wedge-python"
    (legacy / "Scripts").mkdir(parents=True)
    python = legacy / "Scripts" / "python.exe"
    python.touch()
    monkeypatch.setattr(launch, "_usable", lambda env: env == legacy)
    assert launch.select_python(release, app_data) == python
    assert not app_data.exists()

    env = app_data / "BybitScanner" / "MachineTime" / "python-envs" / launch.CACHE_KEY
    env.mkdir(parents=True)
    (env / ".machine-time-ready").touch()
    monkeypatch.setattr(launch, "_usable", lambda candidate: candidate == env)
    assert launch.select_python(release, app_data) == env / "Scripts" / "python.exe"
    assert python.is_file()


def test_desktop_paths_importable_in_direct_script_layout():
    import sys

    from research.local_replay_viewer import component_paths

    result = subprocess.run(
        [sys.executable, "-B", "-c",
         "from component_paths import DesktopPaths; "
         "from launch_environment import select_python; "
         "assert callable(select_python)"],
        cwd=Path(component_paths.__file__).parent,
        capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


SHA = "a" * 40
ASSET = b"fake manager binary for digest contract"
DIGEST = hashlib.sha256(ASSET).hexdigest()


class Reply(io.BytesIO):
    pass


def opener(request, timeout=0):
    url = request.full_url
    tag = "desktop-" + SHA
    metadata = {
        updates.API + "/branches/" + updates.BRANCH: {"commit": {"sha": SHA}},
        updates.API + "/git/ref/tags/" + tag: {"object": {"type": "commit", "sha": SHA}},
        updates.API + "/compare/" + SHA + "..." + SHA + updates.COMPARE_SUMMARY_PAGE: {
            "status": "identical", "behind_by": 0, "ahead_by": 0,
        },
        updates.API + "/releases?per_page=5&page=1": [{
            "tag_name": tag, "draft": False, "prerelease": False,
            "published_at": "2026-11-22T06:02:43Z", "assets": [{
                "name": updates.ASSETS["manager"], "state": "uploaded", "size": len(ASSET),
                "digest": "sha256:" + DIGEST,
                "browser_download_url": (
                    "https://github.com/svobodaXXI/BybitScanner/releases/download/"
                    + tag + "/" + updates.ASSETS["manager"]
                ),
            }],
        }],
    }
    if url in metadata:
        return Reply(json.dumps(metadata[url]).encode())
    if url.endswith("/" + updates.ASSETS["manager"]):
        return Reply(ASSET)
    raise AssertionError("unexpected network target " + url)


def test_exact_stable_tag_and_github_digest_protect_download(tmp_path):
    asset = updates.find_asset("manager", opener=opener)
    assert asset.sha == SHA
    destination = tmp_path / "staged.exe"
    updates.fetch_verified(asset, destination, opener=opener)
    assert destination.read_bytes() == ASSET


def test_exact_stable_release_does_not_request_redundant_compare():
    """A verified equal tag/head needs no network Compare response."""
    def exact(request, timeout=0):
        assert "/compare/" not in request.full_url
        return opener(request, timeout=timeout)

    assert updates.find_asset("manager", opener=exact).sha == SHA


def test_untrusted_release_ref_fails_without_download():
    def tampered(request, timeout=0):
        if "/git/ref/tags/" in request.full_url:
            return Reply(json.dumps({"object": {"type": "commit", "sha": "b" * 40}}).encode())
        return opener(request, timeout=timeout)
    with pytest.raises(updates.UpdateBlocked, match="release_tag_commit_mismatch"):
        updates.find_asset("manager", opener=tampered)


def test_untrusted_asset_hash_is_rejected_and_staging_removed(tmp_path):
    asset = updates.find_asset("manager", opener=opener)
    changed = updates.ReleaseAsset(asset.sha, asset.name, asset.url, asset.size, "f" * 64)
    out = tmp_path / "staged.exe"
    with pytest.raises(updates.UpdateBlocked, match="download_hash_mismatch"):
        updates.fetch_verified(changed, out, opener=opener)
    assert not out.exists()


def test_never_replace_existing_user_download(tmp_path):
    asset = updates.find_asset("manager", opener=opener)
    existing = tmp_path / "staged.exe"
    existing.write_bytes(b"owner file")
    with pytest.raises(FileExistsError):
        updates.fetch_verified(asset, existing, opener=opener)
    # A failed download must NEVER unlink an existing file.
    assert existing.read_bytes() == b"owner file"


def _zip(tmp_path, entries):
    archive = tmp_path / "viewer.zip"
    with ZipFile(archive, "w") as output:
        for name, body in entries.items():
            output.writestr(name, body)
    return archive


def test_simulator_archive_validates_exact_marker(tmp_path):
    archive = _zip(tmp_path, {
        "MachineTime/desktop-build-sha.txt": SHA + "\n",
        "MachineTime/server.py": "# server",
        "MachineTime/START_LOCAL.cmd": "@echo off",
        "MachineTime/dist/replay.html": "<html/>",
    })
    dest = tmp_path / "release"
    dest.mkdir()
    _unpack_release(archive, dest, sha=SHA)
    assert (dest / "desktop-build-sha.txt").read_text().strip() == SHA


@pytest.mark.parametrize("name", [
    "MachineTime/../sensitive.txt",
    "MachineTime/simulator-v2-data/manifest.json",
    "MachineTime/paper-episode-facts/episode.json",
])
def test_simulator_rejects_user_state_overwrite_and_traversal(tmp_path, name):
    archive = _zip(tmp_path, {name: "untrusted"})
    dest = tmp_path / "target"
    dest.mkdir()
    with pytest.raises(updates.UpdateBlocked):
        _unpack_release(archive, dest, sha=SHA)
    assert not (tmp_path / "sensitive.txt").exists()


def test_simulator_copy_preserves_exact_user_data(tmp_path):
    source = tmp_path / "state"
    source.mkdir()
    (source / "owner-facts.json").write_bytes(b'{"episode":"original"}')
    target = tmp_path / "new-state"
    _copy_state(source, target)
    assert (target / "owner-facts.json").read_bytes() == b'{"episode":"original"}'
    assert (source / "owner-facts.json").read_bytes() == b'{"episode":"original"}'


@pytest.mark.parametrize("change", ["none", "code", "missing", "extra", "state", "symlink"])
def test_simulator_staged_retry_requires_exact_package_and_current_state(
        tmp_path, monkeypatch, change):
    import shutil
    from research.local_replay_viewer import simulator_self_update as sim

    archive = _zip(tmp_path, {
        "MachineTime/desktop-build-sha.txt": SHA + "\n",
        "MachineTime/server.py": "# server",
        "MachineTime/START_LOCAL.cmd": "@echo off",
        "MachineTime/dist/replay.html": "<html/>",
    })
    asset = SimpleNamespace(sha=SHA, name="viewer.zip")
    fetch = Mock(side_effect=lambda _, path: shutil.copyfile(archive, path))
    monkeypatch.setattr(sim, "fetch_verified", fetch)
    here, root = tmp_path / "old", tmp_path / "releases"
    here.mkdir()
    root.mkdir()
    state = here / "simulator-v2-data"
    state.mkdir()
    (state / "owner.json").write_bytes(b"old")
    launcher, sha = sim._prepare_verified_version(here, root, asset)
    app = launcher.parent
    if change == "code":
        (app / "server.py").write_text("# unsafe")
    elif change == "missing":
        (app / "dist/replay.html").unlink()
    elif change == "extra":
        (app / "unexpected.py").write_text("# extra")
    elif change == "state":
        (state / "owner.json").write_bytes(b"new")
    elif change == "symlink":
        (app / "server.py").unlink()
        (here / "other.py").write_text("# server")
        (app / "server.py").symlink_to(here / "other.py")
    def snapshot():
        return {p.relative_to(app).as_posix(): (
            ("link", str(p.readlink())) if p.is_symlink() else ("file", p.read_bytes())
        ) for p in app.rglob("*") if p.is_file() or p.is_symlink()}
    before = snapshot()
    if change == "none":
        assert sim._prepare_verified_version(here, root, asset) == (launcher, sha)
    else:
        with pytest.raises(updates.UpdateBlocked, match="staged_release_"):
            sim._prepare_verified_version(here, root, asset)
    assert fetch.call_count == 2  # retry is not authorized by the SHA marker alone
    assert snapshot() == before
    assert (state / "owner.json").read_bytes() == (b"new" if change == "state" else b"old")
    assert list(root.iterdir()) == [root / SHA]


def test_simulator_rejects_symlinked_owner_data(tmp_path):
    source = tmp_path / "state"
    source.mkdir()
    other = tmp_path / "other"
    other.write_bytes(b"owner")
    (source / "alias").symlink_to(other)
    with pytest.raises(updates.UpdateBlocked, match="local_data_symlink"):
        _copy_state(source, tmp_path / "copy")
    assert other.read_bytes() == b"owner"


def test_manager_update_is_not_a_vps_operation():
    assert "gh release" not in manager.HELPER.lower()
    assert "systemctl" not in manager.HELPER.lower()
    assert "ssh " not in manager.HELPER.lower()
    assert "Get-FileHash" in manager.HELPER
    assert "Wait-Process" in manager.HELPER


def test_manager_bootstrap_probe_is_local_before_replacement(tmp_path):
    """Existing invalid UUID contract returns 2 before any SSH or GUI window."""
    exe = tmp_path / "BybitScanner-VPS-Manager.exe"
    exe.write_bytes(ASSET)
    run = Mock(return_value=SimpleNamespace(returncode=2))
    manager.probe_manager_bootstrap(exe, run=run)
    command = run.call_args.args[0]
    assert command == [str(exe), "--operation", "status", "--request-id",
                       "invalid", "--host", "127.0.0.1", "--user", "root"]
    assert run.call_args.kwargs["timeout"] == 30
    assert run.call_args.kwargs["stdin"] is subprocess.DEVNULL
    assert run.call_args.kwargs["check"] is False
    assert not any("submit" in part for part in command)


@pytest.mark.parametrize("outcome", [
    SimpleNamespace(returncode=1), SimpleNamespace(returncode=255),
    SimpleNamespace(returncode=0),
    OSError("missing DLL"), subprocess.TimeoutExpired("manager", 30),
])
def test_manager_bootstrap_unknown_never_advances_to_replacement(tmp_path, outcome):
    exe = tmp_path / "BybitScanner-VPS-Manager.exe"
    exe.write_bytes(ASSET)
    if isinstance(outcome, Exception):
        run = Mock(side_effect=outcome)
    else:
        run = Mock(return_value=outcome)
    with pytest.raises(updates.UpdateBlocked, match="manager_new_exe_bootstrap_unproven"):
        manager.probe_manager_bootstrap(exe, run=run)
    assert exe.read_bytes() == ASSET
    run.assert_called_once()


def test_local_update_requires_explicit_same_origin_browser_click(tmp_path):
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from research.local_replay_viewer.server import handler_factory, UPDATE_STATE

    host = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory(tmp_path))
    worker = Thread(target=host.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{host.server_address[1]}"
    try:
        status = Request(base + "/local-replay/desktop-update/status")
        with urlopen(status, timeout=5) as reply:
            assert json.loads(reply.read())["status"] in ("idle", "blocked", "checking")
        request = Request(
            base + "/local-replay/desktop-update",
            data=b"{}", method="POST", headers={
                "Content-Type": "application/json",
                "X-Local-Desktop-Update": "explicit-click",
                "Origin": "https://attacker.example",
            },
        )
        with pytest.raises(HTTPError) as error:
            urlopen(request, timeout=5)
        assert error.value.code == 403
        assert UPDATE_STATE["status"] != "restarting"
    finally:
        host.shutdown()
        host.server_close()
        worker.join(timeout=5)


def test_later_unrelated_stable_commits_do_not_invalidate_desktop_release():
    newer = "b" * 40

    def advanced(request, timeout=0):
        url = request.full_url
        if url == updates.API + "/branches/" + updates.BRANCH:
            return Reply(json.dumps({"commit": {"sha": newer}}).encode())
        if url == updates.API + "/compare/" + SHA + "..." + newer + updates.COMPARE_SUMMARY_PAGE:
            return Reply(json.dumps({"status": "ahead", "behind_by": 0, "ahead_by": 1}).encode())
        return opener(request, timeout=timeout)

    assert updates.find_asset("manager", opener=advanced).sha == SHA


def test_divergent_releases_fail_closed():
    newer = "b" * 40

    def diverged(request, timeout=0):
        url = request.full_url
        if url == updates.API + "/branches/" + updates.BRANCH:
            return Reply(json.dumps({"commit": {"sha": newer}}).encode())
        if url == updates.API + "/compare/" + SHA + "..." + newer + updates.COMPARE_SUMMARY_PAGE:
            return Reply(json.dumps({"status": "diverged", "behind_by": 1,
                                     "ahead_by": 1}).encode())
        return opener(request, timeout=timeout)

    with pytest.raises(updates.UpdateBlocked, match="desktop_release_not_ancestor_of_stable"):
        updates.find_asset("manager", opener=diverged)




def test_large_historical_compare_uses_summary_page_without_files():
    """A large Compare response must never block an otherwise valid update."""
    old = "0" * 40
    expected = (updates.API + "/compare/" + old + "..." + SHA
                + updates.COMPARE_SUMMARY_PAGE)
    requested = []

    def comparison(request, timeout=0):
        url = request.full_url
        requested.append(url)
        if url != expected:
            # GitHub's normal first Compare page may exceed the 256 KB limit.
            return Reply(b"x" * 256_001)
        return Reply(json.dumps({
            "status": "ahead", "ahead_by": 400, "behind_by": 0,
            "total_commits": 400,
        }).encode())

    updates.require_forward_update(old, SHA, opener=comparison)
    assert requested == [expected]


def test_known_installed_version_cannot_downgrade():
    old = "b" * 40
    def compare(request, timeout=0):
        if request.full_url == updates.API + "/compare/" + old + "..." + SHA + updates.COMPARE_SUMMARY_PAGE:
            return Reply(json.dumps({"status": "behind", "behind_by": 1,
                                     "ahead_by": 0}).encode())
        return opener(request, timeout=timeout)
    with pytest.raises(updates.UpdateBlocked, match="desktop_downgrade_or_diverged"):
        updates.require_forward_update(old, SHA, opener=compare)


def test_known_installed_version_can_advance():
    old = "0" * 40
    def compare(request, timeout=0):
        if request.full_url == updates.API + "/compare/" + old + "..." + SHA + updates.COMPARE_SUMMARY_PAGE:
            return Reply(json.dumps({"status": "ahead", "behind_by": 0,
                                     "ahead_by": 5}).encode())
        return opener(request, timeout=timeout)
    updates.require_forward_update(old, SHA, opener=compare)

def test_desktop_publication_owner_request_is_exact_and_one_shot():
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows"
                / "desktop-release-packages.yml").read_text(encoding="utf-8")
    assert "  workflow_dispatch:\n  push:" in workflow
    assert "- 'desktop-publish/*'" in workflow
    assert "- '.github/desktop-publish-request.txt'" in workflow
    assert "github.actor == 'svobodaXXI'" in workflow
    assert "DESKTOP_REQUEST_SHA_MISMATCH" in workflow
    assert "DESKTOP_REQUEST_UNEXPECTED_CHANGES" in workflow
    assert "DESKTOP_REQUEST_CONTENT_MISMATCH" in workflow
    assert "STABLE_MOVED_BEFORE_PUBLISH" in workflow
    assert "DESKTOP_TAG_ALREADY_EXISTS" in workflow
    assert workflow.count("gh release create") == 1


def test_desktop_release_publication_uses_scoped_app_workflows_permission():
    """An exact stable workflow-delta release requires workflows:write.

    The ordinary GITHUB_TOKEN stays read-only for validation; only the
    release creation step receives the short-lived repository-scoped token.
    """
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows"
                / "desktop-release-packages.yml").read_text(encoding="utf-8")
    assert "DESKTOP_RELEASE_APP_NOT_CONFIGURED" in workflow
    gate = workflow.index("Verify repository-scoped release identity is configured")
    build = workflow.index("Build local replay static UI")
    smoke = workflow.index("Smoke-test packaged Manager Python DLL")
    token_step = workflow.index("Mint short-lived repository-scoped release token")
    release = workflow.index("Publish owner-approved desktop release")
    assert gate < build < smoke < token_step < release

    scoped = workflow[token_step:release]
    assert "uses: actions/create-github-app-token@v3" in scoped
    assert "client-id: ${{ vars.DESKTOP_RELEASE_APP_CLIENT_ID }}" in scoped
    assert "private-key: ${{ secrets.DESKTOP_RELEASE_APP_PRIVATE_KEY }}" in scoped
    assert "permission-contents: write" in scoped
    assert "permission-workflows: write" in scoped
    assert not any(line.strip().startswith(("owner:", "repositories:"))
                   for line in scoped.splitlines())

    publication = workflow[release:]
    assert "GH_TOKEN: ${{ steps.desktop_release_token.outputs.token }}" in publication
    assert "GH_TOKEN: ${{ github.token }}" not in publication
    assert publication.count("gh release create") == 1
    assert "--target $env:DESKTOP_SHA" in publication
    assert "STABLE_MOVED_BEFORE_PUBLISH" in publication


def test_publication_order_not_api_list_order():
    def reordered(request, timeout=0):
        if request.full_url == updates.API + "/releases?per_page=5&page=1":
            latest = json.loads(opener(request, timeout=timeout).read())[0]
            older = {**latest, "tag_name": "desktop-" + "b" * 40,
                     "published_at": "2026-11-22T04:41:16Z"}
            draft = {**latest, "tag_name": "desktop-" + "c" * 40,
                     "draft": True, "published_at": None}
            return Reply(json.dumps([older, draft, latest]).encode())
        return opener(request, timeout=timeout)

    assert updates.find_asset("manager", opener=reordered).sha == SHA


@pytest.mark.parametrize("stamp", [None, "bad-date", "2026-02-30T01:00:00Z",
                                  "2026-11-22T06:02:43Z"])
def test_ambiguous_or_invalid_publication_never_selects_older_release(stamp):
    def unordered(request, timeout=0):
        if request.full_url == updates.API + "/releases?per_page=5&page=1":
            latest = json.loads(opener(request, timeout=timeout).read())[0]
            other = {**latest, "tag_name": "desktop-" + "b" * 40,
                     "published_at": stamp}
            return Reply(json.dumps([other, latest]).encode())
        return opener(request, timeout=timeout)

    with pytest.raises(updates.UpdateBlocked, match="desktop_release_publication_"):
        updates.find_asset("manager", opener=unordered)


def test_large_release_catalog_paginates_without_losing_newest_publication():
    """Aggregate >256 KB must not force reinstall, rollback or older selection."""
    latest = json.loads(opener(
        SimpleNamespace(full_url=updates.API + "/releases?per_page=5&page=1"),
    ).read())[0]
    older = [{**latest, "tag_name": "desktop-" + format(i + 1, "040x"),
              "published_at": "2026-11-21T06:02:43Z",
              "body": "x" * 30000} for i in range(10)]
    # 11 metadata entries exceed the old single-response 256 KB limit.
    assert len(json.dumps(older + [latest]).encode()) > 256000
    requested = []

    def paged(request, timeout=0):
        url = request.full_url
        if "/releases?per_page=5&page=" in url:
            requested.append(url)
            page = int(url.rsplit("=", 1)[-1])
            rows = {1: older[:5], 2: older[5:10], 3: [latest]}.get(page, [])
            return Reply(json.dumps(rows).encode())
        return opener(request, timeout=timeout)

    assert updates.find_asset("manager", opener=paged).sha == SHA
    assert requested == [updates.API + f"/releases?per_page=5&page={i}" for i in (1, 2, 3)]


def test_unavailable_later_release_page_blocks_instead_of_downgrading():
    """No release is trusted when the remaining catalog cannot be inspected."""
    latest = json.loads(opener(
        SimpleNamespace(full_url=updates.API + "/releases?per_page=5&page=1"),
    ).read())[0]

    def truncated(request, timeout=0):
        if request.full_url == updates.API + "/releases?per_page=5&page=1":
            return Reply(json.dumps([latest] * 5).encode())
        if request.full_url == updates.API + "/releases?per_page=5&page=2":
            raise OSError("offline")
        return opener(request, timeout=timeout)

    with pytest.raises(updates.UpdateBlocked, match="release_metadata_unavailable"):
        updates.find_asset("manager", opener=truncated)


def test_desktop_zip_imports_scoring_without_production_config(tmp_path, monkeypatch):
    """Regression for owner-PC HTTP 500: the release must bundle analyzer.scoring."""
    import subprocess
    import sys
    from zipfile import ZipFile
    from tools import build_machine_time_package as builder

    root = tmp_path / "source"
    viewer = root / "research" / "local_replay_viewer"
    (viewer / "dist").mkdir(parents=True)
    (viewer / "dist" / "replay.html").write_text("<!doctype html>", encoding="utf-8")
    (viewer / "trusted-statistics-origin.txt").write_text(
        "https://example.invalid\n", encoding="utf-8"
    )
    tracked = [
        "analyzer/__init__.py", "analyzer/scoring.py", "analyzer.py",
        "signal/quality.py", "signal/filter.py",
        "research/local_replay_viewer/trusted-statistics-origin.txt",
        "research/local_replay_viewer/component_paths.py",
    ]
    for relative in tracked[:5]:
        dest = root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((builder.ROOT / relative).read_bytes())
    (viewer / "component_paths.py").write_bytes(
        (builder.VIEWER / "component_paths.py").read_bytes()
    )
    for name in (
        "server.py", "public_m5_cache.py", "protocol_launcher.py",
        "launch_bridge_agent.py", "desktop_update.py",
        "simulator_self_update.py", "paper_episode_local_store.py",
    ):
        (viewer / name).write_text("# entrypoint fixture\n", encoding="utf-8")

    # Restrict the manifest to this miniature source fixture. Real package
    # completeness is exercised by historical-market-replay Windows smoke.
    aliases = ("component_paths.py", "trusted-statistics-origin.txt")
    tracked.extend([
        "terminal/runtime/paper_runtime.py",
        "terminal/exchange/bybit_v5_mutation_adapter.py",
        "terminal/persistence/credential_store.py",
        "signal/__init__.py",
    ])
    for relative in tracked[-4:]:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("raise RuntimeError('must not enter package')\n", encoding="utf-8")
    sources = tuple(p for p in tracked if p in {
        "analyzer/__init__.py", "analyzer/scoring.py",
        "signal/quality.py", "signal/filter.py",
        "research/local_replay_viewer/trusted-statistics-origin.txt",
        "research/local_replay_viewer/component_paths.py",
    })
    monkeypatch.setattr(builder, "SOURCE_FILES", sources)
    monkeypatch.setattr(builder, "ROOT_ALIASES", aliases)
    monkeypatch.setattr(builder, "ROOT", root)
    monkeypatch.setattr(builder, "VIEWER", viewer)
    monkeypatch.setattr(
        builder.subprocess, "check_output",
        lambda cmd: b"\0".join(path.encode() for path in tracked) + b"\0",
    )
    archive = tmp_path / "machine-time.zip"
    builder.package(archive, "a" * 40)
    with ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert "MachineTime/analyzer/__init__.py" in names
        assert "MachineTime/analyzer/scoring.py" in names
        assert "MachineTime/analyzer.py" not in names
        assert "MachineTime/config.py" not in names
        assert not any("terminal/runtime/" in n or "terminal/exchange/" in n or "credential_store" in n for n in names)
        assert "MachineTime/signal/quality.py" in names
        assert "MachineTime/signal/filter.py" in names
        assert "MachineTime/signal/__init__.py" not in names
        assert zf.read("MachineTime/component_paths.py") == zf.read(
            "MachineTime/research/local_replay_viewer/component_paths.py"
        )
        zf.extractall(tmp_path / "unpacked")

    extracted = tmp_path / "unpacked" / "MachineTime"
    script = (
        "import sys; sys.path.insert(0, " + repr(str(extracted)) + "); "
        "from component_paths import DesktopPaths; "
        "from research.local_replay_viewer.component_paths import DesktopPaths as NestedPaths; "
        "assert DesktopPaths.__name__ == NestedPaths.__name__; "
        "from analyzer.scoring import calculate_final_score; "
        "assert calculate_final_score({'score': 60}, "
        "{'confirmation_score': 15}) == 75; "
        "from importlib.util import spec_from_file_location, module_from_spec; "
        "from pathlib import Path; "
        "root=Path(" + repr(str(extracted)) + "); "
        "p=root/'signal'/'quality.py'; assert p.is_file(); "
        "s=spec_from_file_location('_offline_quality', p); "
        "m=module_from_spec(s); s.loader.exec_module(m); "
        "assert callable(m.evaluate_quality); "
        "p=root/'signal'/'filter.py'; assert p.is_file(); "
        "s=spec_from_file_location('_offline_filter', p); "
        "m=module_from_spec(s); s.loader.exec_module(m); "
        "assert callable(m.evaluate_signal)"
    )
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        check=True, capture_output=True, text=True, timeout=15,
    )


@pytest.mark.parametrize("names, expected", [
    (["Машина времени.lnk"], "Машина времени.lnk"),
    (["Машина времени (актуальная).lnk"], "Машина времени (актуальная).lnk"),
    (["Машина времени.lnk", "Машина времени (актуальная).lnk"], None),
    (["unrelated.lnk"], None),
    ([], None),
])
def test_simulator_shortcut_discovery_exact_names(tmp_path, monkeypatch, names, expected):
    import base64
    import shutil
    from research.local_replay_viewer import simulator_self_update as sim

    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell unavailable")
    for name in names:
        (tmp_path / name).touch()
    monkeypatch.setenv("BS_MT_TEST_DESKTOP", str(tmp_path))
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)\n"
        "$dirs = @($env:BS_MT_TEST_DESKTOP)\n"
        + sim._SHORTCUT_DISCOVERY_SCRIPT
        + "\n[IO.Path]::GetFileName($links[0])\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, encoding="utf-8", timeout=15,
    )
    if expected is None:
        assert result.returncode != 0
        assert "shortcut_missing_or_ambiguous" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


def _shortcut_release(root, sha):
    app = root / sha / "MachineTime"
    app.mkdir(parents=True)
    launcher = app / "START_LOCAL.cmd"
    launcher.write_text("@echo off")
    (app / "desktop-build-sha.txt").write_text(sha)
    return launcher


def _shortcut_metadata(launcher):
    return {"path": "owner.lnk", "target": str(launcher),
            "workdir": str(launcher.parent), "arguments": ""}


def test_simulator_shortcut_advances_only_verified_forward_release(tmp_path, monkeypatch):
    from research.local_replay_viewer import simulator_self_update as sim
    root = tmp_path / "releases"
    old = _shortcut_release(root, "a" * 40)
    new = _shortcut_release(root, "b" * 40)
    before, after = _shortcut_metadata(old), _shortcut_metadata(new)
    link = Mock(side_effect=[before, after])
    forward = Mock()
    monkeypatch.setattr(sim, "_owner_shortcut", link)
    monkeypatch.setattr(sim, "require_forward_update", forward)
    sim._advance_owner_shortcut(new, root)
    forward.assert_called_once_with("a" * 40, "b" * 40)
    assert link.call_args.kwargs == {"expected": before, "launcher": new}
    assert old.is_file() and new.is_file()


@pytest.mark.parametrize("failure", ["custom", "foreign", "downgrade", "already"])
def test_simulator_shortcut_never_overwrites_unproven_target(tmp_path, monkeypatch, failure):
    from research.local_replay_viewer import simulator_self_update as sim
    root = tmp_path / "releases"
    old = _shortcut_release(root, "a" * 40)
    new = _shortcut_release(root, "b" * 40)
    before = _shortcut_metadata(old)
    if failure == "custom":
        before["arguments"] = "--owner"
    elif failure == "foreign":
        before = _shortcut_metadata(_shortcut_release(tmp_path / "other", "c" * 40))
    elif failure == "already":
        before = _shortcut_metadata(new)
    link = Mock(return_value=before)
    forward = Mock(side_effect=updates.UpdateBlocked("desktop_downgrade_or_diverged"))
    monkeypatch.setattr(sim, "_owner_shortcut", link)
    monkeypatch.setattr(sim, "require_forward_update", forward)
    if failure == "already":
        sim._advance_owner_shortcut(new, root)
    else:
        with pytest.raises(updates.UpdateBlocked):
            sim._advance_owner_shortcut(new, root)
    link.assert_called_once_with()


@pytest.mark.parametrize("identity", [False, True])
def test_simulator_relaunch_checks_running_identity_before_shortcut(
        tmp_path, monkeypatch, identity):
    from research.local_replay_viewer import simulator_self_update as sim
    new = _shortcut_release(tmp_path, "b" * 40)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(sim, "_verified_launch_path", Mock())
    monkeypatch.setattr(sim.socket, "create_connection", Mock(side_effect=OSError))
    launch = Mock()
    wait = Mock(return_value=identity)
    advance = Mock()
    monkeypatch.setattr(sim, "launch_new_simulator", launch)
    monkeypatch.setattr(sim, "_wait_for_release_identity", wait)
    monkeypatch.setattr(sim, "_advance_owner_shortcut", advance)
    assert sim._relaunch_after_port_closes(new, 48765) == (0 if identity else 2)
    launch.assert_called_once_with(new)
    wait.assert_called_once_with(new, 48765)
    assert advance.call_count == int(identity)


from research.local_replay_viewer.paper_episode_local_store import (
    release_archive_root, recover_release_episode, store_episode, LocalEpisodeConflict,
)

def test_release_episode_continuity(tmp_path):
    root = tmp_path / "MachineTime"
    def release(sha):
        app = root / "releases" / sha / "MachineTime"
        app.mkdir(parents=True)
        (app / "desktop-build-sha.txt").write_text(sha, encoding="ascii")
        return app
    old, new = release("a"*40), release("b"*40)
    episode = "te_" + "c"*24
    doc = dict(ok=True, trade_episode_id=episode,
               schema="BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
               namespace="PAPER_READ_ONLY", account_id="paper",
               source="PAPER_EXECUTIONS_ATTRIBUTED",
               replay_evidence="EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
               owner="ROBOT", execution_allocations=[{"qty":"1"}])
    raw = json.dumps(doc).encode()
    store_episode(old / "paper-episode-facts", raw)
    assert release_archive_root(old) == release_archive_root(new)
    assert recover_release_episode(new, episode) == raw
    assert (old / "paper-episode-facts" / (episode+".json")).read_bytes() == raw
    doc["execution_allocations"] = [{"qty":"2"}]
    store_episode(new / "paper-episode-facts", json.dumps(doc).encode())
    with pytest.raises(LocalEpisodeConflict):
        recover_release_episode(new, episode)
