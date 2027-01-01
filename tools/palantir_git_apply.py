"""Stopped-only Palantir application, using the canonical release owner.

Trusted local PC, not an adversarial filesystem sandbox. No provisioning,
network fetch, STOP/START, reset, cleanup, automatic rollback or retry.
"""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import unicodedata

from tools import palantir_git_prepare as prepare
from tools.palantir_git_inventory import bounded_run
from tools.palantir_storage_guard import volume_identity, storage_verified
from tools.windows_lifecycle import lifecycle_lock, LifecycleBusy
from tools.windows_release import execute, ReleaseBlocked, ORIGINS, SHA, STABLE


def _plain(path, *, directory=False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & 0x400
            or (not stat.S_ISDIR(info.st_mode) if directory else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise ReleaseBlocked("LOCAL_PATH_UNPROVEN")
    return info


def _root(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ReleaseBlocked("LOCAL_ROOT_UNPROVEN")
    for parent in (path, *path.parents):
        _plain(parent, directory=True)
    return path


def owner_context(root, binding):
    """Fingerprint exact primary checkout, volume and protected preparation binding."""
    root = _root(root)
    marker = _plain(root / ".git", directory=True)
    ri = root.stat()
    if not ri.st_ino or not marker.st_ino:
        raise ReleaseBlocked("OWNER_IDENTITY_UNPROVEN")
    service = _root(binding["service_root"])
    if volume_identity(root) == volume_identity(service):
        raise ReleaseBlocked("STORAGE_NOT_ISOLATED")
    value = [os.path.normcase(str(root)), volume_identity(root), ri.st_ino,
             marker.st_ino, volume_identity(service), binding]
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def _git_tree(root):
    """Reject external mappings before Git reads the private/common directory."""
    pending = [root]
    seen = 0
    while pending:
        for path in pending.pop().iterdir():
            seen += 1
            if seen > 200000:
                raise ReleaseBlocked("GIT_METADATA_TOO_LARGE")
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                _plain(path, directory=True)
                pending.append(path)
            else:
                _plain(path)
            if path.name.endswith(".lock"):
                raise ReleaseBlocked("GIT_LOCK_PRESENT")


def _records(raw):
    rows = raw.split(b"\0")
    if rows[-1] != b"":
        raise ReleaseBlocked("GIT_OUTPUT_UNPROVEN")
    return rows[:-1]


def _config_allowed(key, value):
    # Unknown/local executable configuration is deliberately unsupported.
    if key == b"remote.origin.url":
        return value.decode("ascii") in ORIGINS
    if key == b"remote.origin.fetch":
        return value == b"+refs/heads/*:refs/remotes/origin/*"
    if key in (b"user.name", b"user.email"):
        return bool(value)
    if key == b"commit.gpgsign":
        return value == b"false"
    if key == b"core.repositoryformatversion":
        return value == b"0"
    if key == b"core.bare":
        return value == b"false"
    if key in (b"core.filemode", b"core.logallrefupdates", b"core.ignorecase",
               b"core.symlinks", b"core.longpaths", b"core.protectntfs"):
        return value in (b"true", b"false") and not (key == b"core.protectntfs" and value == b"false")
    if key == b"core.autocrlf":
        return value in (b"true", b"false", b"input")
    if key == b"core.safecrlf":
        return value in (b"true", b"false", b"warn")
    if key == b"core.eol":
        return value in (b"lf", b"crlf", b"native")
    if re.fullmatch(rb"branch\..+\.remote", key):
        return value in (b"origin", b".")
    if re.fullmatch(rb"branch\..+\.merge", key):
        return value.startswith(b"refs/heads/")
    return False


def _safe_path(raw):
    # Reject Windows aliases, ambiguous case-folding, device names and ADS.
    name = raw.decode("utf-8", "strict")
    if not name or "\\" in name or name.startswith("/"):
        raise ReleaseBlocked("UNSUPPORTED_TREE_PATH")
    for part in name.split("/"):
        if (part in ("", ".", "..") or part.casefold() == ".git"
                or part[-1] in ". " or any(ord(c) < 32 or c in '<>:"|?*' for c in part)
                or PureWindowsPath(part).is_reserved()):
            raise ReleaseBlocked("UNSUPPORTED_TREE_PATH")
    return name


def _manifest(raw):
    result, aliases = {}, {}
    total = 0
    for row in _records(raw):
        header, sep, path = row.partition(b"\t")
        fields = header.split()
        if (not sep or len(fields) != 4 or fields[0] not in (b"100644", b"100755")
                or fields[1] != b"blob" or not SHA.fullmatch(fields[2].decode("ascii"))):
            raise ReleaseBlocked("UNSUPPORTED_TREE_ENTRY")
        name = _safe_path(path)
        # Compare *every* prefix: Windows aliases may merge directories too.
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            folded = unicodedata.normalize("NFC", prefix).casefold()
            if aliases.setdefault(folded, prefix) != prefix:
                raise ReleaseBlocked("AMBIGUOUS_TREE_CASE")
        size = int(fields[3])
        if size < 0 or name in result:
            raise ReleaseBlocked("UNSUPPORTED_TREE_ENTRY")
        total += size
        result[name] = (fields[0], fields[2])
    return result, total


class PreparedRelease:
    ref = prepare.PREPARED_REF

    def __init__(self, *, root, service, target, baseline, binding, min_free_bytes, guard):
        self.root, self.service = _root(root), _root(service)
        self.repository = service / "repository.git"
        self.target, self.baseline = target, baseline
        self.binding, self.min_free_bytes, self.guard = binding, min_free_bytes, guard
        self.mutation_started = False
        executable = shutil.which("git")
        if not executable:
            raise ReleaseBlocked("GIT_UNAVAILABLE")
        self.executable = executable
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
                   "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
                   "PROCESSOR_LEVEL", "PROCESSOR_REVISION"}
        self.env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
                        GIT_NO_REPLACE_OBJECTS="1", GIT_ATTR_NOSYSTEM="1",
                        TEMP=str(service), TMP=str(service), TMPDIR=str(service))
        self.prefix = [executable, "--no-optional-locks", "--no-replace-objects",
                       "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                       "-c", "core.hooksPath=/dev/null", "-c", "core.protectNTFS=true",
                       "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                       "-c", "fetch.fsckObjects=true", "-c", "fetch.writeCommitGraph=false",
                       "-c", "fetch.unpackLimit=1", "-c", "transfer.unpackLimit=1",
                       "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                       "-c", "submodule.recurse=false", "-c", "merge.autoStash=false"]
        self._owner_config()
        self.branch = self._branch()
        self._source()
        self.previous, _ = _manifest(self.git(self.repository, "ls-tree", "-r", "-l", "-z", baseline))
        self.next, self.expanded = _manifest(self.git(self.repository, "ls-tree", "-r", "-l", "-z", target))
        # Case-only renames and directory/file transitions are unsupported.
        def prefixes(paths):
            return {"/".join(name.split("/")[:i]) for name in paths
                    for i in range(1, len(name.split("/")) + 1)}
        old_alias = {unicodedata.normalize("NFC", k).casefold(): k for k in prefixes(self.previous)}
        if any(old_alias.get(unicodedata.normalize("NFC", k).casefold(), k) != k
               for k in prefixes(self.next)):
            raise ReleaseBlocked("CASE_RENAME_UNSUPPORTED")
        self.tracked_directories = prefixes(self.previous) - self.previous.keys()
        self.changed = {p for p in self.previous.keys() | self.next.keys()
                        if self.previous.get(p) != self.next.get(p)}
        self.metadata = self._metadata()
        self._preflight()

    def _run(self, args, timeout):
        return bounded_run(args, env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout, check=False)

    def git(self, repository, *args, timeout=30):
        result = self._run(self.prefix + ["-C", str(repository), *args], timeout)
        if result.returncode:
            raise ReleaseBlocked("GIT_REFUSED")
        return result.stdout

    def runner(self, args, **kwargs):
        # Only the canonical release's fixed Git prefix is accepted. Never
        # forward runtime startup or arbitrary environment to this executor.
        if args[:6] != ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(self.root)]:
            raise ReleaseBlocked("UNEXPECTED_RELEASE_COMMAND")
        if args[6] in ("fetch", "merge"):
            if not self.guard():
                raise ReleaseBlocked("APPLICATION_AUTHORITY_STALE")
            self.mutation_started = True
        result = self._run(self.prefix + ["-C", str(self.root), *args[6:]], kwargs["timeout"])
        return subprocess.CompletedProcess(args, result.returncode, result.stdout.decode("utf-8", "strict"), "")

    def _owner_config(self):
        marker = self.root / ".git"
        _plain(marker, directory=True)
        _git_tree(marker)
        for name in ("commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates",
                     "info/grafts", "shallow", "config.worktree", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                     "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG",
                     "refs/replace", "modules", "info/sparse-checkout"):
            if os.path.lexists(marker / name):
                raise ReleaseBlocked("UNSUPPORTED_OWNER_GIT_STATE")
        _plain(marker / "config")
        result = self._run([self.executable, "config", "--file", str(marker / "config"),
                            "--no-includes", "--null", "--list"], 15)
        if result.returncode:
            raise ReleaseBlocked("OWNER_CONFIG_UNPROVEN")
        seen = set()
        for row in _records(result.stdout):
            key, sep, value = row.partition(b"\n")
            key = key.lower()
            if not sep or key in seen or not _config_allowed(key, value):
                raise ReleaseBlocked("OWNER_CONFIG_UNPROVEN")
            seen.add(key)
        if b"remote.origin.url" not in seen:
            raise ReleaseBlocked("OWNER_ORIGIN_UNPROVEN")
        for command in ("--absolute-git-dir", "--git-common-dir"):
            path = Path(os.fsdecode(self.git(self.root, "rev-parse", "--path-format=absolute", command).rstrip(b"\r\n")))
            if path.resolve(strict=True) != marker:
                raise ReleaseBlocked("OWNER_GIT_IDENTITY_UNPROVEN")
        head = self.git(self.root, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
        if not SHA.fullmatch(head):
            raise ReleaseBlocked("OWNER_HEAD_UNPROVEN")
        # No index flags that hide local changes, sparse entries, symlinks or submodules.
        for row in _records(self.git(self.root, "ls-files", "-v", "-z")):
            if not row.startswith(b"H "):
                raise ReleaseBlocked("OWNER_INDEX_FLAGS_UNPROVEN")
        for row in _records(self.git(self.root, "ls-files", "--stage", "-z")):
            if not row.startswith((b"100644 ", b"100755 ")) or row.split(b"\t", 1)[0].split()[-1] != b"0":
                raise ReleaseBlocked("OWNER_INDEX_UNPROVEN")

    def _source(self):
        if not self.guard():
            raise ReleaseBlocked("APPLICATION_AUTHORITY_STALE")
        if not storage_verified(self.service, expected_guid=self.binding["volume_guid"],
                                max_bytes=self.binding["max_bytes"], backing_image=self.binding["backing_image"]):
            raise ReleaseBlocked("STORAGE_UNPROVEN")
        if prepare._prepare_revision(self.target, self.baseline, service_root=self.service,
                                     verify_only=True) != {"state": "PREPARED", "target": self.target,
                                                           "baseline": self.baseline}:
            raise ReleaseBlocked("PREPARED_SOURCE_UNPROVEN")

    def _branch(self):
        result = self._run(self.prefix + ["-C", str(self.root), "symbolic-ref", "--quiet", "HEAD"], 15)
        if result.returncode == 1:
            return None
        if result.returncode != 0 or result.stdout.strip() != STABLE.encode("ascii"):
            raise ReleaseBlocked("NON_RELEASE_BRANCH_PRESERVED")
        return STABLE

    def _metadata(self):
        # Unrelated refs and private/shared metadata must not change.
        rows = self.git(self.root, "for-each-ref", "--format=%(refname) %(objectname) %(symref)").splitlines()
        if self._branch() != self.branch:
            raise ReleaseBlocked("OWNER_BRANCH_CHANGED")
        refs = tuple(row for row in rows if self.branch is None or not row.startswith(STABLE.encode("ascii") + b" "))
        marker = self.root / ".git"
        paths = [marker / "FETCH_HEAD", marker / "config", marker / "logs/refs/stash"]
        worktrees = marker / "worktrees"
        if worktrees.is_dir():
            paths.extend(sorted(p for p in worktrees.rglob("*") if p.is_file()))
        checks = {}
        for path in paths:
            if path.exists():
                _plain(path)
                if path.stat().st_size > 16 * 1024 * 1024:
                    raise ReleaseBlocked("METADATA_TOO_LARGE")
                checks[str(path)] = hashlib.sha256(path.read_bytes()).digest()
            else:
                checks[str(path)] = None
        return refs, checks

    def _preflight(self):
        if self.git(self.root, "rev-parse", "--verify", "HEAD").strip() != self.baseline.encode("ascii"):
            raise ReleaseBlocked("BASELINE_CHANGED")
        if self.git(self.root, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"):
            raise ReleaseBlocked("DIRTY_WORKTREE_PRESERVED")
        # Use the source tree to check dependency changes *before* importing.
        if any(p in self.changed for p in ("requirements.txt", "requirements-dev.txt", "pyproject.toml")):
            raise ReleaseBlocked("DEPENDENCY_UPDATE_REQUIRED")
        for name in self.changed:
            path = self.root / Path(name)
            # Refuse a new target path colliding with any existing user file
            # or directory, even ignored. No automatic file/dir conversions.
            for parent in path.parents:
                if parent == self.root:
                    break
                if os.path.lexists(parent):
                    _plain(parent, directory=True)
                    if parent.relative_to(self.root).as_posix() not in self.tracked_directories:
                        raise ReleaseBlocked("LOCAL_DIRECTORY_COLLISION_PRESERVED")
            if os.path.lexists(path):
                if name not in self.previous:
                    raise ReleaseBlocked("LOCAL_COLLISION_PRESERVED")
                _plain(path)
        if shutil.disk_usage(self.root).free < self.min_free_bytes + self.binding["max_bytes"] + 2 * self.expanded:
            raise ReleaseBlocked("DISK_RESERVE_UNPROVEN")
        if self._metadata() != self.metadata:
            raise ReleaseBlocked("OWNER_METADATA_CHANGED")

    def before_import(self):
        self._source()
        self._owner_config()
        self._preflight()

    before_merge = before_import

    def after_merge(self):
        self._owner_config()
        if (self._metadata() != self.metadata or not self.guard()
                or shutil.disk_usage(self.root).free < self.min_free_bytes):
            raise ReleaseBlocked("APPLICATION_POSTCONDITION_UNPROVEN")


def apply_revision(request, *, root, binding, min_free_bytes, guard, env,
                   shutdown_factory=None, stopped_proof=None):
    """No entry point from CLI. Default production path is Windows-only."""
    plan = None
    try:
        if os.name != "nt":
            raise ReleaseBlocked("WINDOWS_REQUIRED")
        with lifecycle_lock(root):
            with prepare.locked_service(service_root=binding["service_root"],
                                       expected_guid=binding["volume_guid"], max_bytes=binding["max_bytes"],
                                       backing_image=binding["backing_image"]) as service:
                plan = PreparedRelease(root=root, service=service, target=request["target"],
                                       baseline=request["baseline"], binding=binding,
                                       min_free_bytes=min_free_bytes, guard=guard)
                extra = {}
                if shutdown_factory is not None:
                    extra["shutdown_factory"] = shutdown_factory
                if stopped_proof is not None:
                    extra["stopped_proof"] = stopped_proof
                receipt = execute("update", plan.target, root=root, env=env,
                                  runner=plan.runner, prepared=plan, **extra)
                if receipt != "LOCAL_RELEASE=INSTALLED_STOPPED " + plan.target:
                    raise ReleaseBlocked("APPLICATION_RESULT_UNPROVEN")
        return {"state": "APPLIED_STOPPED", "target": request["target"], "baseline": request["baseline"]}
    except (ReleaseBlocked, LifecycleBusy, OSError):
        # A proven pre-import refusal is not an uncertain partial checkout.
        # A new owner-signed ID is still required; no retry of this request.
        if plan is None or not plan.mutation_started:
            return {"state": "REFUSED_NO_MUTATION"}
        return {"state": "UNPROVEN"}
    except Exception:
        # Journal's durable application reservation remains blocked on every
        # uncertain outcome, including a partial checkout or lost receipt.
        return {"state": "UNPROVEN"}
