import pytest
from Crypto.PublicKey import ECC
from tools import github_diagnostic_protocol as protocol
from tools import palantir_hpke_envelope as hpke
from tools.github_diagnostic_issuer import make_request

NOW = 1800000000
OP = "palantir_sync_inventory"
SUMMARY = {"state": "OBSERVED", "head": "1"*40, "stable_cached": "2"*40,
           "tracked_dirty": 0, "untracked": 3, "worktrees": 2,
           "stashes": 1, "truncated": True}


@pytest.fixture
def participants():
    issuer = ECC.generate(curve="Ed25519")
    responder = ECC.generate(curve="Ed25519")
    recipient = ECC.generate(curve="Curve25519")
    public = {"audience": "a"*32,
              "issuer_public": issuer.public_key().export_key(format="raw").hex(),
              "responder_public": responder.public_key().export_key(format="raw").hex()}
    request = {"request_id": "b"*32, "issued_at": NOW, "expires_at": NOW+60,
               "operation": OP, "recipient": recipient.public_key().export_key(format="raw").hex()}
    return issuer, responder, recipient, public, request


def test_sealed_roundtrip(participants):
    issuer, responder, recipient, public, request = participants
    wire = make_request(public, request, issuer.seed.hex(), NOW)
    payload = protocol._verify("request", wire, issuer.public_key())
    reply = hpke.seal_response(snapshot=SUMMARY, request=payload, request_wire=wire,
                               responder_key=responder, recipient_public=recipient.public_key(),
                               audience=public["audience"], observed_at=NOW)
    assert b"tracked_dirty" not in reply
    assert hpke.open_response(reply, issuer_public=issuer.public_key(),
                              responder_public=responder.public_key(), recipient_key=recipient,
                              audience=public["audience"], expected_request_wire=wire,
                              now=NOW)["snapshot"] == SUMMARY


def test_requires_recipient_and_pc_audience(participants):
    issuer, _, _, public, request = participants
    with pytest.raises(ValueError):
        make_request(public, {k:v for k,v in request.items() if k != "recipient"},
                     issuer.seed.hex(), NOW)
    with pytest.raises(ValueError):
        make_request(dict(public, audience=protocol.VPS_DIAGNOSTIC_AUDIENCE),
                     request, issuer.seed.hex(), NOW)


@pytest.mark.parametrize("change", [{"truncated": False}, {"untracked": -1},
                                    {"worktrees": 0}, {"head": "secret"},
                                    {"command": "git reset"}, {"stashes": True}])
def test_invalid_summary(change):
    with pytest.raises(ValueError):
        protocol._safe_sync_inventory(dict(SUMMARY, **change))


def test_real_git_inventory(tmp_path):
    import subprocess
    from tools.palantir_git_inventory import read_inventory, TRACKING

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    head = git("rev-parse", "HEAD").decode().strip()
    git("update-ref", TRACKING, head)
    (tmp_path / "owner.txt").write_text("preserve")
    before = git("status", "--porcelain=v1", "-z")
    def trace_runner(args, **kwargs):
        result = subprocess.run(args, **kwargs)
        if "config" in args and "--name-only" in args:
            keys = result.stdout.lower().split(b"\0")
            categories = [prefix.decode() for prefix in
                          (b"filter.", b"diff.", b"credential.", b"core.hookspath",
                           b"core.sshcommand", b"core.alternaterefscommand")
                          if any(key.startswith(prefix) for key in keys)]
            print("Rejected config categories:", categories)
        return result
    result = read_inventory(tmp_path, runner=trace_runner)
    assert result == {"state": "OBSERVED", "head": head, "stable_cached": head,
                      "tracked_dirty": 0, "untracked": 1, "worktrees": 1,
                      "stashes": 0, "truncated": True}
    assert git("status", "--porcelain=v1", "-z") == before
    assert (tmp_path / "owner.txt").read_text() == "preserve"
    git("remote", "set-url", "origin", "https://example.invalid/foreign")
    assert read_inventory(tmp_path) == {"state": "UNPROVEN"}


def test_journal_inventory_receipt_survives_restart(tmp_path, participants):
    from tools.windows_palantir import WindowsJournal
    issuer, responder, recipient, public, request = participants
    wire = make_request(public, request, issuer.seed.hex(), NOW)
    calls = []
    def reader():
        calls.append(True)
        return SUMMARY
    def forbidden(*args):
        raise AssertionError("runtime API must not be used")
    def journal():
        return WindowsJournal(tmp_path, private=lambda *a, **kw: None)
    first = journal()
    first.initialize()
    kwargs = dict(issuer_public=issuer.public_key(), responder_key=responder,
                  audience=public["audience"], clock=lambda: NOW,
                  fetch=forbidden, sync_inventory=reader)
    receipt = first.process(wire, **kwargs)
    assert b"tracked_dirty" not in receipt
    restarted = journal()
    with pytest.raises(ValueError):
        restarted.process(wire, **kwargs)
    assert calls == [True]
    posted = []
    def post(req, response):
        posted.append((req, response))
        return True
    assert restarted.deliver_pending(issuer_public=issuer.public_key(),
                                     responder_public=responder.public_key(),
                                     audience=public["audience"], clock=lambda: NOW,
                                     post=post) == 1
    assert posted == [(wire, receipt)]
    assert hpke.open_response(receipt, issuer_public=issuer.public_key(),
                              responder_public=responder.public_key(), recipient_key=recipient,
                              audience=public["audience"], expected_request_wire=wire,
                              now=NOW)["snapshot"] == SUMMARY


def test_inventory_preserves_owner_data(tmp_path, monkeypatch):
    import subprocess
    from tools.palantir_git_inventory import read_inventory, TRACKING
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Isolate test fixture from machine-level configuration.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    root = tmp_path / "repo"
    root.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args])
    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (root / "tracked.txt").write_text("base")
    (root / ".gitignore").write_text("private.txt\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    git("update-ref", TRACKING, base)
    (root / "tracked.txt").write_text("stash")
    git("stash", "push")
    git("commit", "--allow-empty", "-m", "unpublished")
    (root / "tracked.txt").write_text("owner edits")
    (root / "untracked.txt").write_text("owner work")
    (root / "private.txt").write_text("ignored owner work")
    linked = tmp_path / "linked"
    git("worktree", "add", "--detach", str(linked), base)
    (linked / "tracked.txt").write_text("linked owner edits")
    def protected():
        return (git("show-ref"), git("worktree", "list", "--porcelain"),
                git("stash", "list"), (root / ".git/index").read_bytes(),
                tuple((root / p).read_bytes() for p in
                      ("tracked.txt", "untracked.txt", "private.txt")),
                (linked / "tracked.txt").read_bytes())
    before = protected()
    result = read_inventory(root)
    assert result["state"] == "OBSERVED"
    assert result["tracked_dirty"] == 1
    assert result["untracked"] == 1
    assert result["worktrees"] == 2
    assert result["stashes"] == 1
    assert result["head"] != result["stable_cached"]
    assert protected() == before
    git("config", "filter.owner.clean", "unexpected-external-command")
    assert read_inventory(root) == {"state": "UNPROVEN"}
    assert protected() == before


def test_owner_inventory_binding_failure(monkeypatch):
    from tools import windows_palantir as adapter

    def forbidden(*args):
        pytest.fail("unbound repository must not be inspected")

    monkeypatch.setattr(adapter, "read_inventory", forbidden)
    assert adapter.read_owner_inventory({}) == {"state": "UNPROVEN"}


def test_owner_inventory_uses_bound_root(tmp_path, monkeypatch):
    from tools import windows_palantir as adapter

    root = tmp_path / "owner"
    root.mkdir()
    (root / ".git").mkdir()
    for name in ("start_robot_runtime.bat", "stop_robot_runtime.bat"):
        (root / name).touch()
    binding = tmp_path / "BybitScanner" / "VPSManager" / "paper-runtime-root.txt"
    binding.parent.mkdir(parents=True)
    binding.write_text(str(root.resolve()), encoding="utf-8")
    calls = []

    def reader(path):
        calls.append(path)
        return SUMMARY

    monkeypatch.setattr(adapter, "read_inventory", reader)
    assert adapter.read_owner_inventory({"LOCALAPPDATA": str(tmp_path)}) == SUMMARY
    assert calls == [root.resolve()]


def test_linked_inventory_identity(tmp_path):
    import subprocess
    from tools.palantir_git_inventory import read_inventory, TRACKING

    root = tmp_path / "primary"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args])

    git("init")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    head = git("rev-parse", "HEAD").decode().strip()
    git("update-ref", TRACKING, head)
    linked = tmp_path / "linked"
    git("worktree", "add", "--detach", str(linked), head)
    assert read_inventory(linked)["state"] == "OBSERVED"

    def wrong_common(args, **kwargs):
        result = subprocess.run(args, **kwargs)
        if "--git-common-dir" in args:
            return subprocess.CompletedProcess(args, 0,
                str(tmp_path).encode() + b"\n", b"")
        return result

    assert read_inventory(linked, runner=wrong_common) == {"state": "UNPROVEN"}
    assert read_inventory(root, runner=wrong_common) == {"state": "UNPROVEN"}
    assert read_inventory(tmp_path / "missing") == {"state": "UNPROVEN"}


@pytest.mark.parametrize("changed", ["status", "worktree", "stash", "show-ref"])
def test_inventory_rejects_concurrent_observation(tmp_path, changed):
    import subprocess
    from tools.palantir_git_inventory import read_inventory, TRACKING

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", "https://github.com/svobodaXXI/BybitScanner.git")
    git("update-ref", TRACKING, git("rev-parse", "HEAD").decode().strip())
    assert read_inventory(tmp_path)["state"] == "OBSERVED"
    calls = 0

    def changing_runner(args, **kwargs):
        nonlocal calls
        result = subprocess.run(args, **kwargs)
        if changed in args:
            calls += 1
            if calls == 2:
                return subprocess.CompletedProcess(args, result.returncode,
                    result.stdout + b"changed", result.stderr)
        return result

    assert read_inventory(tmp_path, runner=changing_runner) == {"state": "UNPROVEN"}
    assert calls == 2


def test_bounded_git_output():
    import os
    import subprocess
    import sys
    from tools.palantir_git_inventory import bounded_run, MAX_OUTPUT

    def run(code, timeout=10):
        return bounded_run([sys.executable, "-c", code], env=os.environ.copy(),
                           stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout, check=False)

    result = run("import sys; sys.stdout.buffer.write(b'ok'); sys.stderr.write('ignored')")
    assert result.returncode == 0
    assert result.stdout == b"ok"
    assert result.stderr == b""
    assert len(run(f"import sys; sys.stdout.buffer.write(b'x'*{MAX_OUTPUT})").stdout) == MAX_OUTPUT
    with pytest.raises(ValueError):
        run(f"import sys; sys.stdout.buffer.write(b'x'*{MAX_OUTPUT + 1})")
    with pytest.raises(subprocess.TimeoutExpired):
        run("import time; time.sleep(30)", timeout=0.5)


def test_bounded_inherited_stdout():
    import os
    import sys
    import time
    import subprocess
    import pytest
    from tools.palantir_git_inventory import bounded_run

    for delay in (30, 0):
        code = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(5)']); "
            f"time.sleep({delay})"
        )
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            bounded_run(
                [sys.executable, "-c", code],
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=1,
                check=False,
            )
        assert time.monotonic() - started < 3


def test_bounded_process_tree(tmp_path):
    import os
    import sys
    import time
    import subprocess
    import pytest
    from tools.palantir_git_inventory import bounded_run

    for delay in (30, 0):
        started = tmp_path / f"started-{delay}"
        survived = tmp_path / f"survived-{delay}"
        child = (
            "import time; from pathlib import Path; "
            f"Path({str(started)!r}).touch(); "
            "time.sleep(4); "
            f"Path({str(survived)!r}).touch()"
        )
        parent = (
            "import subprocess, sys, time; from pathlib import Path; "
            f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
            f"p = Path({str(started)!r}); "
            "exec('while not p.exists(): time.sleep(0.01)'); "
            f"time.sleep({delay})"
        )
        before = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            bounded_run(
                [sys.executable, "-c", parent],
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=2,
                check=False,
            )
        assert started.exists(), "CHILD_START_UNPROVEN"
        assert time.monotonic() - before < 3, "DEADLINE_VIOLATED"
        time.sleep(4.5)
        assert not survived.exists(), "DESCENDANT_SURVIVED"
