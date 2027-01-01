"""Read-only local Git summary. No network or runtime operations."""
import os
from pathlib import Path
import subprocess
import threading

from tools.windows_release import ORIGINS, SHA

TRACKING = "refs/remotes/origin/stable/adfb50b-forward"


MAX_OUTPUT = 4 * 1024 * 1024


def bounded_run(args, *, env, stdin, capture_output, timeout, check):
    """Bound stdout memory; discard stderr; kill and reap on failure."""
    with subprocess.Popen(args, env=env, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        output = bytearray()
        errors = []

        def drain():
            try:
                while True:
                    chunk = process.stdout.read(min(65536, MAX_OUTPUT + 1 - len(output)))
                    if not chunk:
                        return
                    output.extend(chunk)
                    if len(output) > MAX_OUTPUT:
                        process.kill()
                        return
            except OSError as exc:
                errors.append(exc)

        worker = threading.Thread(target=drain, daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            process.kill()
            process.wait()
            worker.join()
            raise subprocess.TimeoutExpired(args, timeout)
        if errors or len(output) > MAX_OUTPUT:
            process.kill()
            process.wait()
            raise ValueError("Git output unproven")
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        return subprocess.CompletedProcess(args, code, bytes(output), b"")


def read_inventory(root, *, runner=bounded_run):
    try:
        root = Path(root).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return {"state": "UNPROVEN"}
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    # Do not inherit system/global filters, helpers or URL rewrites.
    # Local/worktree configuration is still inspected and rejected below.
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    prefix = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
              "-c", "core.untrackedCache=false", "-C", str(root)]

    def git(*args):
        result = runner(prefix + list(args), env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=15, check=False)
        if result.returncode != 0 or len(result.stdout) > 4 * 1024 * 1024:
            raise ValueError("Git observation unproven")
        return result.stdout

    def revision(ref):
        value = git("rev-parse", "--verify", ref).decode("ascii").strip()
        if not SHA.fullmatch(value):
            raise ValueError("Git revision unproven")
        return value

    def git_path(*args):
        path = Path(os.fsdecode(git("rev-parse", *args).rstrip(b"\r\n")))
        if not path.is_absolute():
            raise ValueError("relative Git identity")
        return path.resolve(strict=True)

    def identity():
        private = git_path("--absolute-git-dir")
        common = git_path("--path-format=absolute", "--git-common-dir")
        marker = root / ".git"
        if marker.is_symlink() or not private.is_dir() or not common.is_dir():
            raise ValueError("ambiguous Git identity")
        if marker.is_dir():
            if private != marker.resolve(strict=True) or common != private:
                raise ValueError("wrong primary Git directory")
        elif marker.is_file():
            if private.parent != common / "worktrees":
                raise ValueError("wrong linked Git directory")
            backlink = private / "gitdir"
            if backlink.is_symlink():
                raise ValueError("ambiguous worktree backlink")
            with backlink.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("oversized worktree backlink")
            target = Path(os.fsdecode(raw.rstrip(b"\r\n")))
            if not target.is_absolute() or target.resolve(strict=True) != marker:
                raise ValueError("wrong worktree backlink")
        else:
            raise ValueError("missing Git marker")
        return private, common

    try:
        if git_path("--path-format=absolute", "--show-toplevel") != root:
            raise ValueError("wrong worktree")
        if git("remote", "get-url", "origin").decode("ascii").strip() not in ORIGINS:
            raise ValueError("wrong origin")
        # Config inspection itself does not invoke worktree filters.
        keys = git("config", "--null", "--name-only", "--list").split(b"\0")
        if keys[-1] != b"" or any(
                key.lower().startswith((b"filter.", b"diff.", b"credential."))
                or key.lower() in (b"core.hookspath", b"core.sshcommand",
                                   b"core.alternaterefscommand")
                for key in keys[:-1]):
            raise ValueError("external Git handler unproven")
        directories = identity()
        head, stable = revision("HEAD"), revision(TRACKING)
        def observe():
            return (
                git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                    "--ignore-submodules=all", "--no-renames"),
                git("worktree", "list", "--porcelain", "-z"),
                git("stash", "list", "--format=%H"),
                git("show-ref"),
            )

        first = observe()
        if first != observe():
            raise ValueError("Git observation changed")
        records = first[0].split(b"\0")
        if records[-1] != b"" or any(len(row) < 4 or row[2:3] != b" " for row in records[:-1]):
            raise ValueError("invalid status")
        rows = records[:-1]
        untracked = sum(row.startswith(b"?? ") for row in rows)
        worktrees = sum(row.startswith(b"worktree ") for row in first[1].split(b"\0"))
        stashes = len(first[2].splitlines())
        if directories != identity() or (head, stable) != (revision("HEAD"), revision(TRACKING)):
            raise ValueError("revision changed")
        return {"state": "OBSERVED", "head": head, "stable_cached": stable,
                "tracked_dirty": len(rows) - untracked, "untracked": untracked,
                "worktrees": worktrees, "stashes": stashes, "truncated": True}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"state": "UNPROVEN"}
