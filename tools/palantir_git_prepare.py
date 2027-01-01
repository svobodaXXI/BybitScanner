"""Isolated Git preparation. No owner checkout or release authority."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import shutil
import stat

from tools.palantir_git_inventory import bounded_run
from tools.palantir_storage_guard import storage_verified
from tools.windows_release import SHA, STABLE

ORIGIN = "https://github.com/svobodaXXI/BybitScanner.git"
PREPARED_REF = "refs/heads/palantir-prepared"
FETCH_REF = "refs/heads/palantir-incoming"


@contextmanager
def locked_service(*, service_root, expected_guid=None, max_bytes=None, backing_image=None):
    """Same nonblocking service lock for preparation and application."""
    if os.name != "nt":
        raise ValueError("Windows required")
    import msvcrt

    root = Path(service_root)
    if not storage_verified(
        root, expected_guid=expected_guid, max_bytes=max_bytes,
        backing_image=backing_image,
    ):
        raise ValueError("unproven service boundary")
    root = root.resolve(strict=True)
    # The dedicated directory may not contain other projects or data.
    if any(entry.name not in ("prepare.lock", "repository.git")
           for entry in root.iterdir()):
        raise ValueError("unproven service boundary")

    lock = root / "prepare.lock"
    if lock.is_symlink() or lock.is_junction():
        raise ValueError("unproven service boundary")

    if lock.exists():
        info = lock.lstat()
        if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("unproven service boundary")

    with lock.open("a+b") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unproven service boundary")
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            # Revalidate under the volume-local lock; forced administrative
            # remapping during execution is outside the trusted boundary.
            if not storage_verified(
                Path(service_root), expected_guid=expected_guid,
                max_bytes=max_bytes, backing_image=backing_image,
            ) or Path(service_root).resolve(strict=True) != root:
                raise ValueError("unproven service boundary")
            yield root
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def prepare_revision(target, baseline, *, service_root,
                     expected_guid=None, max_bytes=None, backing_image=None):
    """Serialize preparation; contention fails closed."""
    if not all(isinstance(value, str) and SHA.fullmatch(value) for value in (target, baseline)):
        return {"state": "UNPROVEN"}
    try:
        with locked_service(service_root=service_root, expected_guid=expected_guid,
                            max_bytes=max_bytes, backing_image=backing_image) as root:
            return _prepare_revision(target, baseline, service_root=root)
    except (OSError, ValueError):
        return {"state": "UNPROVEN"}


def _prepare_revision(target, baseline, *, service_root, verify_only=False):
    """Prepare an exact stable tip in a dedicated bare repository.

    The caller must supply a trusted, dedicated service directory.
    No automatic cleanup or publication on failure.
    """
    if not all(
        isinstance(value, str) and SHA.fullmatch(value)
        for value in (target, baseline)
    ):
        return {"state": "UNPROVEN"}

    try:
        root = Path(service_root).resolve(strict=True)
        if not root.is_dir():
            return {"state": "UNPROVEN"}

        # No diagnostic keys, PATs, proxy settings or arbitrary inherited
        # Git configuration reach the isolated subprocess tree.
        allowed_env = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH",
                       "PATHEXT", "COMSPEC", "NUMBER_OF_PROCESSORS",
                       "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
                       "PROCESSOR_LEVEL", "PROCESSOR_REVISION"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed_env}
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_ATTR_NOSYSTEM="1",
            TEMP=str(root), TMP=str(root), TMPDIR=str(root),
        )

        executable = shutil.which("git")
        if not executable:
            return {"state": "UNPROVEN"}

        stage = root / "repository.git"
        if stage.is_symlink() or stage.is_junction():
            return {"state": "UNPROVEN"}
        fresh = not stage.exists()
        if fresh:
            if verify_only:
                raise ValueError("Missing prepared repository")
            stage.mkdir()
        if not stage.is_dir():
            return {"state": "UNPROVEN"}

        def git(*args):
            result = bounded_run(
                [
                    executable, "--no-optional-locks", "--no-replace-objects",
                    "-c", "core.hooksPath=/dev/null",
                    "-c", "fetch.fsckObjects=true",
                    "-c", "protocol.allow=never",
                    "-c", "protocol.https.allow=always",
                    "-c", "credential.helper=",
                    "-c", "http.followRedirects=false",
                    "-c", "maintenance.auto=false",
                    "-c", "gc.auto=0",
                    "-C", str(stage), *args,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=120,
                check=False,
            )
            if result.returncode:
                raise ValueError("Git preparation unproven")
            return result.stdout.strip()

        marker = stage / "palantir-owner"
        identity = b"BybitScanner:Palantir:prepare:v1"

        if fresh:
            git("init", "--bare", "--template=",
                "--object-format=sha1")
            with marker.open("xb") as handle:
                handle.write(identity)
                handle.flush()
                os.fsync(handle.fileno())

        if marker.is_symlink() or marker.is_junction():
            raise ValueError("Invalid ownership marker")
        with marker.open("rb") as handle:
            if handle.read(len(identity) + 1) != identity:
                raise ValueError("Unknown repository ownership")

        for relative in (
            "objects", "objects/info", "objects/pack",
            "refs", "config", "HEAD",
        ):
            path = stage / relative
            if path.is_symlink() or path.is_junction():
                raise ValueError("External repository path")

        for relative in (
            "objects/info/alternates",
            "objects/info/http-alternates",
            "commondir", "gitdir", "worktrees", "info/grafts", "shallow",
            "hooks",
        ):
            path = stage / relative
            if path.exists() or path.is_symlink():
                raise ValueError("Shared repository state")

        # Reject reparse points and hard-linked files before Git
        # opens an existing repository.
        pending = [stage]
        while pending:
            directory = pending.pop()
            for entry in directory.iterdir():
                info = entry.lstat()
                if getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError("Repository reparse point")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unexpected repository file")

        # Parse only the explicit config file, without includes
        # or repository discovery.
        config = bounded_run(
            [
                executable, "config", "--file",
                str(stage / "config"), "--no-includes",
                "--null", "--list",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )

        allowed = {
            b"core.repositoryformatversion": {b"0"},
            b"core.filemode": {b"true", b"false"},
            b"core.bare": {b"true"},
            b"core.logallrefupdates": {b"false"},
            b"core.ignorecase": {b"true", b"false"},
            b"core.symlinks": {b"true", b"false"},
        }

        records = config.stdout.split(b"\0")
        if config.returncode or records[-1] != b"":
            raise ValueError("Invalid repository config")

        seen = set()
        for record in records[:-1]:
            key, separator, value = record.partition(b"\n")
            key = key.lower()
            if (
                not separator or key in seen
                or key not in allowed
                or value not in allowed[key]
            ):
                raise ValueError("Unexpected repository config")
            seen.add(key)

        if b"core.bare" not in seen:
            raise ValueError("Missing bare repository config")

        if git("rev-parse", "--is-bare-repository") != b"true":
            raise ValueError("Not a bare repository")

        for option in ("--git-dir", "--git-common-dir"):
            observed_dir = Path(
                os.fsdecode(git("rev-parse",
                                "--path-format=absolute", option))
            ).resolve(strict=True)
            if observed_dir != stage.resolve(strict=True):
                raise ValueError("Unexpected repository boundary")

        # The cached prepared ref must never roll back or diverge even if
        # a later request supplies an older owner baseline.
        previous = git("for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                       PREPARED_REF, FETCH_REF).decode("ascii").splitlines()
        old = "0" * 40
        for row in previous:
            name, oid, *rest = row.split()
            if name not in (PREPARED_REF, FETCH_REF) or rest or not SHA.fullmatch(oid):
                raise ValueError("Unexpected or symbolic preparation ref")
            if name == PREPARED_REF:
                old = oid

        if verify_only:
            if old != target or git("cat-file", "-t", target) != b"commit" or git("cat-file", "-t", baseline) != b"commit":
                raise ValueError("Prepared revision unproven")
            git("merge-base", "--is-ancestor", baseline, target)
            return {"state": "PREPARED", "target": target, "baseline": baseline}

        git(
            "fetch",
            "--no-tags",
            "--no-prune",
            "--no-prune-tags",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            "--no-write-fetch-head",
            ORIGIN,
            "+" + STABLE + ":" + FETCH_REF,
        )

        observed = git(
            "rev-parse", "--verify", FETCH_REF
        ).decode("ascii")

        if observed != target:
            raise ValueError("Unexpected remote revision")

        if git("cat-file", "-t", target) != b"commit":
            raise ValueError("Target is not a commit")

        if git("cat-file", "-t", baseline) != b"commit":
            raise ValueError("Baseline is not a commit")
        git("merge-base", "--is-ancestor", baseline, target)
        if old != "0" * 40:
            git("merge-base", "--is-ancestor", old, target)
        git("update-ref", "--no-deref", PREPARED_REF, target, old)

        return {
            "state": "PREPARED",
            "target": target,
            "baseline": baseline,
        }

    except (
        OSError, ValueError, RuntimeError,
        subprocess.SubprocessError,
    ):
        return {"state": "UNPROVEN"}
