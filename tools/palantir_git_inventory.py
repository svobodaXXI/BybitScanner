"""Read-only local Git summary. No network or runtime operations."""
import os
from pathlib import Path
import subprocess

from tools.windows_release import ORIGINS, SHA

TRACKING = "refs/remotes/origin/stable/adfb50b-forward"


def read_inventory(root, *, runner=subprocess.run):
    root = Path(root).resolve()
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

    try:
        if Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve() != root:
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
        head, stable = revision("HEAD"), revision(TRACKING)
        records = git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--ignore-submodules=all", "--no-renames").split(b"\0")
        if records[-1] != b"" or any(len(row) < 4 or row[2:3] != b" " for row in records[:-1]):
            raise ValueError("invalid status")
        rows = records[:-1]
        untracked = sum(row.startswith(b"?? ") for row in rows)
        worktrees = sum(row.startswith(b"worktree ") for row in
                        git("worktree", "list", "--porcelain", "-z").split(b"\0"))
        stashes = len(git("stash", "list", "--format=%H").splitlines())
        if (head, stable) != (revision("HEAD"), revision(TRACKING)):
            raise ValueError("revision changed")
        return {"state": "OBSERVED", "head": head, "stable": stable,
                "tracked_dirty": len(rows) - untracked, "untracked": untracked,
                "worktrees": worktrees, "stashes": stashes, "truncated": True}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"state": "UNPROVEN"}
