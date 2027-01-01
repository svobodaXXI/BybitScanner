import os
import subprocess
import pytest
from pathlib import Path

from tools import palantir_git_prepare as prepare

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows preparation boundary')


def test_isolated_prepare_preserves_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(
        prepare, "storage_verified",
        lambda *args, **kwargs: True,
    )

    owner = tmp_path / "owner"
    service = tmp_path / "service"
    owner.mkdir()
    service.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(owner), *args],
            stderr=subprocess.PIPE,
        ).strip()

    git("init", "--template=")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")

    tracked = owner / "tracked.txt"
    tracked.write_text("baseline", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-m", "baseline")
    baseline = git("rev-parse", "HEAD").decode()

    tracked.write_text("target", encoding="utf-8")
    git("commit", "-am", "target")
    target = git("rev-parse", "HEAD").decode()
    git("update-ref", prepare.STABLE, target)

    git("checkout", "-b", "owner-unpublished")
    tracked.write_text("unpublished commit", encoding="utf-8")
    git("commit", "-am", "unpublished")
    unpublished = git("rev-parse", "HEAD").decode()

    tracked.write_text("stashed modification", encoding="utf-8")
    git("stash", "push", "-m", "preserve fixture")

    linked = tmp_path / "linked"
    git("worktree", "add", "--detach", str(linked), baseline)
    (linked / "tracked.txt").write_text("linked modification")
    (linked / "local.txt").write_text("linked untracked")

    tracked.write_text("owner modification", encoding="utf-8")
    (owner / "untracked.txt").write_text("preserve")
    (owner / ".git" / "info").mkdir(exist_ok=True)
    (owner / ".git" / "info" / "exclude").write_text(
        "ignored.txt\n"
    )
    (owner / "ignored.txt").write_text("private fixture")

    def snapshot():
        return {
            p.relative_to(tmp_path).as_posix(): p.read_bytes()
            for root in (owner, linked)
            for p in root.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    real_runner = prepare.bounded_run
    monkeypatch.setenv("BYBITSCANNER_PALANTIR_RESPONDER_SEED", "private-fixture")
    monkeypatch.setenv("HTTPS_PROXY", "http://fixture.invalid")

    def fixture_runner(args, **kwargs):
        assert "BYBITSCANNER_PALANTIR_RESPONDER_SEED" not in kwargs["env"]
        assert "HTTPS_PROXY" not in kwargs["env"]
        assert kwargs["env"]["TEMP"] == str(service)
        assert kwargs["env"]["TMP"] == str(service)
        args = [
            str(owner) if arg == prepare.ORIGIN else
            "protocol.file.allow=always"
            if arg == "protocol.https.allow=always" else arg
            for arg in args
        ]
        return real_runner(args, **kwargs)

    monkeypatch.setattr(prepare, "bounded_run", fixture_runner)

    result = prepare.prepare_revision(
        target, baseline, service_root=service
    )
    assert result == {
        "state": "PREPARED",
        "target": target,
        "baseline": baseline,
    }

    assert snapshot() == before

    stages = list(service.glob('repository.git'))
    assert len(stages) == 1
    assert stages[0].name == "repository.git"

    def prepared_ref():
        return subprocess.check_output(
            ["git", "-C", str(stages[0]),
             "rev-parse", prepare.PREPARED_REF]
        ).strip().decode()

    assert prepared_ref() == target
    assert not (stages[0] / "objects" / "info" / "alternates").exists()

    result = prepare.prepare_revision(
        "0" * 40, baseline, service_root=service
    )
    assert result == {"state": "UNPROVEN"}
    assert snapshot() == before

    result = prepare.prepare_revision(
        target, "1" * 40, service_root=service
    )
    assert result == {"state": "UNPROVEN"}
    assert snapshot() == before


    # The unpublished owner commit is not an ancestor of stable.
    result = prepare.prepare_revision(
        target, unpublished, service_root=service
    )
    assert result == {"state": "UNPROVEN"}
    assert snapshot() == before

    assert prepared_ref() == target
    assert list(service.glob('repository.git')) == stages


    import msvcrt
    with (service / "prepare.lock").open("a+b") as handle:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            def forbidden_runner(*args, **kwargs):
                raise AssertionError("Git ran under contention")

            monkeypatch.setattr(
                prepare, "bounded_run", forbidden_runner
            )
            assert prepare.prepare_revision(
                target, baseline, service_root=service
            ) == {"state": "UNPROVEN"}
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    assert snapshot() == before
    assert prepared_ref() == target


    # Interrupt a subprocess during the fetch phase.
    import sys

    def interrupted_fetch_runner(args, **kwargs):
        if "fetch" in args:
            kwargs["timeout"] = 0.5
            return real_runner(
                [sys.executable, "-I", "-S", "-c",
                 "import time; time.sleep(60)"],
                **kwargs
            )
        return fixture_runner(args, **kwargs)

    monkeypatch.setattr(
        prepare, "bounded_run", interrupted_fetch_runner
    )

    assert prepare.prepare_revision(
        target, baseline, service_root=service
    ) == {"state": "UNPROVEN"}

    assert prepared_ref() == target
    assert snapshot() == before

    # Retry using the existing isolated repository.
    monkeypatch.setattr(
        prepare, "bounded_run", fixture_runner
    )

    assert prepare.prepare_revision(
        target, baseline, service_root=service
    ) == {
        "state": "PREPARED",
        "target": target,
        "baseline": baseline,
    }

    assert prepared_ref() == target
    assert snapshot() == before

    # A rewritten remote tip must not downgrade an already prepared ref,
    # even when the new request names an older, valid ancestor as baseline.
    git("update-ref", prepare.STABLE, baseline)
    rewritten = snapshot()
    assert prepare.prepare_revision(
        baseline, baseline, service_root=service
    ) == {"state": "UNPROVEN"}
    assert prepared_ref() == target
    assert snapshot() == rewritten


def test_lock_released_after_process_death(tmp_path, monkeypatch):
    monkeypatch.setattr(
        prepare, "storage_verified",
        lambda *args, **kwargs: True,
    )

    import os
    import sys
    import time
    import pytest

    if os.name != "nt":
        pytest.skip("Windows locking contract")

    service = tmp_path / "service"
    service.mkdir()
    lock = service / "prepare.lock"
    ready = tmp_path / "ready"

    child = subprocess.Popen([
        sys.executable, "-I", "-S", "-c",
        "import msvcrt, pathlib, sys, time; "
        "f = open(sys.argv[1], 'a+b'); "
        "f.seek(0); "
        "msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1); "
        "pathlib.Path(sys.argv[2]).touch(); "
        "time.sleep(60)",
        str(lock), str(ready),
    ])

    calls = []

    def fixture_prepare(*args, **kwargs):
        calls.append(True)
        return {"state": "TEST_ENTERED"}

    monkeypatch.setattr(
        prepare, "_prepare_revision", fixture_prepare
    )

    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert child.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.05)

        assert prepare.prepare_revision(
            "1" * 40, "2" * 40, service_root=service
        ) == {"state": "UNPROVEN"}
        assert not calls

    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)

    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=service
    ) == {"state": "TEST_ENTERED"}
    assert calls == [True]


def test_foreign_repository_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(
        prepare, "storage_verified",
        lambda *args, **kwargs: True,
    )

    stage = tmp_path / "repository.git"
    stage.mkdir()
    subprocess.check_call([
        "git", "-C", str(stage),
        "init", "--bare", "--template="
    ])

    before = {
        p.relative_to(stage): p.read_bytes()
        for p in stage.rglob("*") if p.is_file()
    }

    def forbidden_runner(*args, **kwargs):
        raise AssertionError("Git ran against foreign repository")

    monkeypatch.setattr(prepare, "bounded_run", forbidden_runner)

    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}

    assert {
        p.relative_to(stage): p.read_bytes()
        for p in stage.rglob("*") if p.is_file()
    } == before


def test_unverified_storage_no_writes(tmp_path, monkeypatch):
    def forbidden_runner(*args, **kwargs):
        raise AssertionError("Git ran without storage authorization")

    monkeypatch.setattr(
        prepare, "bounded_run", forbidden_runner
    )

    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}

    assert not list(tmp_path.iterdir())


def test_external_config_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(
        prepare, "storage_verified",
        lambda *args, **kwargs: True,
    )

    stage = tmp_path / "repository.git"
    stage.mkdir()
    subprocess.check_call([
        "git", "-C", str(stage),
        "init", "--bare", "--template="
    ])
    (stage / "palantir-owner").write_bytes(
        b"BybitScanner:Palantir:prepare:v1"
    )

    with (stage / "config").open("ab") as handle:
        handle.write(
            b"\n[include]\n"
            b"    path = external-config\n"
        )

    real_runner = prepare.bounded_run
    calls = []

    def config_only(args, **kwargs):
        assert args[1] == "config"
        assert "--no-includes" in args
        calls.append(True)
        return real_runner(args, **kwargs)

    monkeypatch.setattr(prepare, "bounded_run", config_only)

    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}

    assert calls == [True]


@pytest.mark.parametrize("redirect", ["junction", "hardlink"])
def test_external_files_rejected(tmp_path, monkeypatch, redirect):
    import os

    monkeypatch.setattr(
        prepare, "storage_verified",
        lambda *args, **kwargs: True,
    )

    service = tmp_path / "service"
    service.mkdir()
    stage = service / "repository.git"
    stage.mkdir()

    subprocess.check_call([
        "git", "-C", str(stage),
        "init", "--bare", "--template="
    ])

    (stage / "palantir-owner").write_bytes(
        b"BybitScanner:Palantir:prepare:v1"
    )

    external = tmp_path / "external"
    external.mkdir()
    protected = external / "protected.txt"
    protected.write_bytes(b"preserve external data")

    if redirect == "junction":
        link = stage / "objects" / "redirect"
        subprocess.check_call([
            "cmd.exe", "/d", "/c", "mklink", "/J",
            str(link), str(external)
        ])
        assert link.is_junction()
    else:
        link = stage / "objects" / "redirect.txt"
        os.link(protected, link)
        assert link.stat().st_nlink == 2

    def forbidden_runner(*args, **kwargs):
        raise AssertionError("Git ran with external file mapping")

    monkeypatch.setattr(
        prepare, "bounded_run", forbidden_runner
    )

    try:
        assert prepare.prepare_revision(
            "1" * 40, "2" * 40, service_root=service
        ) == {"state": "UNPROVEN"}

        assert protected.read_bytes() == b"preserve external data"
    finally:
        if redirect == "junction":
            os.rmdir(link)
        else:
            link.unlink()


def test_shared_lock_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "storage_verified", lambda *a, **k: True)
    service = tmp_path / "service"
    service.mkdir()
    protected = tmp_path / "protected.txt"
    protected.write_bytes(b"preserve external data")
    os.link(protected, service / "prepare.lock")

    def forbidden(*args, **kwargs):
        raise AssertionError("Preparation ran with shared lock")

    monkeypatch.setattr(prepare, "_prepare_revision", forbidden)
    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=service
    ) == {"state": "UNPROVEN"}
    assert protected.read_bytes() == b"preserve external data"
    assert protected.stat().st_nlink == 2
    assert not (service / "repository.git").exists()


@pytest.mark.parametrize("relative", ["hooks/reference-transaction", "info/grafts", "shallow"])
def test_untrusted_git_execution_or_history_rejected(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(prepare, "storage_verified", lambda *a, **k: True)
    stage = tmp_path / "repository.git"
    stage.mkdir()
    subprocess.check_call(["git", "-C", str(stage), "init", "--bare", "--template="])
    (stage / "palantir-owner").write_bytes(b"BybitScanner:Palantir:prepare:v1")
    foreign = stage / relative
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_bytes(b"untrusted fixture")
    before = {p.relative_to(stage): p.read_bytes()
              for p in stage.rglob("*") if p.is_file()}

    def forbidden(*args, **kwargs):
        raise AssertionError("Git ran with unexpected hooks or history metadata")

    monkeypatch.setattr(prepare, "bounded_run", forbidden)
    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}
    assert {p.relative_to(stage): p.read_bytes()
            for p in stage.rglob("*") if p.is_file()} == before


def test_foreign_root_contents_refused_without_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "storage_verified", lambda *a, **k: True)
    project = tmp_path / "owner-project"
    project.mkdir()
    original = project / "notes.txt"
    original.write_bytes(b"keep")
    monkeypatch.setattr(prepare, "bounded_run",
                        lambda *a, **k: pytest.fail("Git started for mixed service root"))
    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}
    assert list(tmp_path.iterdir()) == [project]
    assert original.read_bytes() == b"keep"


def test_storage_revalidated_under_lock_before_git(tmp_path, monkeypatch):
    checks = iter([True, False])
    monkeypatch.setattr(prepare, "storage_verified", lambda *a, **k: next(checks))
    monkeypatch.setattr(prepare, "bounded_run",
                        lambda *a, **k: pytest.fail("Git started after storage proof failed"))
    assert prepare.prepare_revision(
        "1" * 40, "2" * 40, service_root=tmp_path
    ) == {"state": "UNPROVEN"}
    assert not (tmp_path / "repository.git").exists()
