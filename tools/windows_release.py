"""Windows in-place owner PAPER release, reusing canonical STOP and Git stable proof.

No forced checkout, stash, clean, Close All, SQL writes, or implicit PAPER_AUTO.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping

from tools.windows_lifecycle import LifecycleBusy, lifecycle_lock

ROOT = Path(__file__).resolve().parents[1]
SHA = re.compile(r"[0-9a-f]{40}\Z")
STABLE = "refs/heads/stable/adfb50b-forward"
ORIGINS = frozenset((
    "https://github.com/svobodaXXI/BybitScanner",
    "https://github.com/svobodaXXI/BybitScanner.git",
    "git@github.com:svobodaXXI/BybitScanner.git",
    "ssh://git@github.com/svobodaXXI/BybitScanner.git",
))
# This runs the newly installed canonical bootstrap, not code imported from
# the old checkout. It is called only while the parent holds the lifecycle lock.
START_CODE = (
    "import sys; from tools.runtime_intent import RuntimeIntentBootstrap; "
    "from tools.windows_palantir_control import report_after_start; "
    "r=RuntimeIntentBootstrap(expected_build_sha=sys.argv[1], diagnostic_start=report_after_start).execute('ALL'); "
    "print(r.message, flush=True); "
    "sys.exit(0 if r.ok and r.final.get('robot') == 'READY' "
    "and r.final.get('scanner') == 'RUNNING' "
    "and r.final.get('protection') == 'HEALTHY' else 2)"
)


class ReleaseBlocked(RuntimeError):
    pass


def _config_gate(env: Mapping[str, str]) -> None:
    if (env.get("BYBITSCANNER_PAPER_BACKEND_URL", "http://127.0.0.1:8765").rstrip("/")
            != "http://127.0.0.1:8765"
            or env.get("BYBITSCANNER_TELEGRAM_MONITORING_PORT", "8766") != "8766"):
        raise ReleaseBlocked("LOCAL_ENDPOINTS_UNPROVEN")
    for key in ("BYBITSCANNER_MIRROR_STANDALONE_ROBOT", "BYBITSCANNER_MIRROR_RETEST_ROBOT"):
        if env.get(key, "").strip().lower() not in ("", "0", "false", "no", "off"):
            raise ReleaseBlocked("MIRROR_NOT_OFF")


def _runtime_shutdown(root, env):
    from tools.stop_robot_runtime import RuntimeShutdown
    return RuntimeShutdown(root=root, env=env, progress=lambda m: print("[STOP] " + m, flush=True))


def _prove_stopped(shutdown, root, env):
    # Reuse the canonical listener and read-only durable quiescence proofs.
    from tools.stop_robot_runtime import (
        ABSENT, ROBOT_STOPPED_PAIR, _database_path,
        prove_legacy_paper_quiescence, read_robot_state,
    )
    db = _database_path(root, env)
    if (shutdown._probe_backend() != ABSENT or shutdown._probe_telegram() != ABSENT
            or read_robot_state(db) != ROBOT_STOPPED_PAIR):
        raise ReleaseBlocked("RUNTIME_STOPPED_UNPROVEN")
    prove_legacy_paper_quiescence(db)
    if shutdown._probe_backend() != ABSENT or shutdown._probe_telegram() != ABSENT:
        raise ReleaseBlocked("RUNTIME_REAPPEARED")


def execute(action: str, target: str, *, root: Path, env: Mapping[str, str],
            runner=subprocess.run, shutdown_factory=_runtime_shutdown,
            stopped_proof=_prove_stopped, prepared=None) -> str:
    """One exact target. Caller holds the local lifecycle lock.

    No retry of a mutation. All ambiguous outcomes stop this sequence.
    """
    if action not in ("update", "update-and-start") or not SHA.fullmatch(target):
        raise ReleaseBlocked("INVALID_ACTION_OR_SHA")
    if prepared is not None and (action != "update" or target != prepared.target):
        raise ReleaseBlocked("PREPARED_RELEASE_UPDATE_ONLY")
    _config_gate(env)
    git_env = {k: v for k, v in env.items() if not k.upper().startswith("GIT_")}
    git_env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    prefix = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root)]

    def git(*args, allowed=(0,)):
        try:
            result = runner(prefix + list(args), env=git_env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, errors="replace", timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReleaseBlocked("GIT_COMMAND_UNPROVEN") from exc
        if result.returncode not in allowed:
            raise ReleaseBlocked("GIT_COMMAND_REFUSED")
        return result.returncode, result.stdout.strip()

    def clean():
        _, status = git("status", "--porcelain=v1", "--untracked-files=normal")
        if status:
            raise ReleaseBlocked("DIRTY_WORKTREE_PRESERVED")

    def current():
        _, h = git("rev-parse", "--verify", "HEAD")
        if SHA.fullmatch(h) is None:
            raise ReleaseBlocked("HEAD_UNPROVEN")
        return h

    _, top = git("rev-parse", "--show-toplevel")
    if Path(top).resolve() != root.resolve():
        raise ReleaseBlocked("WRONG_WORKTREE")
    _, origin = git("remote", "get-url", "origin")
    if origin not in ORIGINS:
        raise ReleaseBlocked("ORIGIN_UNPROVEN")
    branch_rc, branch = git("symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
    if branch_rc == 0 and branch != STABLE:
        raise ReleaseBlocked("NON_RELEASE_BRANCH_PRESERVED")
    clean()
    old = current()
    if prepared is None:
        git("fetch", "--no-tags", "--quiet", "origin", STABLE)
        _, stable = git("rev-parse", "--verify", "FETCH_HEAD")
    else:
        if old != prepared.baseline:
            raise ReleaseBlocked("PREPARED_BASELINE_CHANGED")
        # No STOP/START in this route. Prove stopped before importing objects.
        stop = shutdown_factory(root, env)
        prepared.before_import()
        stopped_proof(stop, root, env)
        git("fetch", "--no-tags", "--no-prune", "--no-prune-tags",
            "--no-recurse-submodules", "--no-auto-maintenance", "--no-write-fetch-head",
            "--refmap=", str(prepared.repository), prepared.ref)
        stable = target
        git("cat-file", "-e", target + "^{commit}")
    if SHA.fullmatch(stable) is None:
        raise ReleaseBlocked("STABLE_UNPROVEN")
    git("merge-base", "--is-ancestor", target, stable)
    git("merge-base", "--is-ancestor", old, target)
    # A Git fast-forward does not install dependencies. Don't stop an owner
    # only to discover that its venv requires a separate dependency update.
    _, requirements = git("diff", "--name-only", old, target, "--",
                          "requirements.txt", "pyproject.toml", "requirements-dev.txt")
    if requirements:
        raise ReleaseBlocked("DEPENDENCY_UPDATE_REQUIRED")
    if action == "update-and-start":
        git("cat-file", "-e", target + ":tools/windows_release.py")
        git("cat-file", "-e", target + ":tools/runtime_intent.py")

    def unchanged():
        clean()
        rc, ref = git("symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
        if current() != old or (rc, ref) != (branch_rc, branch):
            raise ReleaseBlocked("WORKTREE_CHANGED")
        return True

    unchanged()
    if prepared is None:
        stop = shutdown_factory(root, env)
    # A live runtime must match the installed build and safe PAPER before
    # touching it. The canonical shutdown owns every mutation and drain.
    if prepared is None:
        from tools.stop_robot_runtime import ABSENT, PRESENT
        state = stop._probe_backend()
        if state == PRESENT:
            stop._require_known_drain_owner_identity(old)
        elif state != ABSENT:
            raise ReleaseBlocked("BACKEND_IDENTITY_UNPROVEN")
        result = stop.run("all", before_mutation=unchanged)
        if not (result.ok and result.runtime_stopped):
            raise ReleaseBlocked("SAFE_STOP_UNPROVEN_NO_RETRY")
    unchanged()
    if prepared is not None:
        prepared.before_merge()
        unchanged()
    stopped_proof(stop, root, env)
    # Do not overwrite ignored local config or ignored runtime artifacts.
    git("merge", "--ff-only", "--no-overwrite-ignore", "--no-edit", target)
    if current() != target:
        raise ReleaseBlocked("INSTALLED_SHA_UNPROVEN")
    clean()
    stopped_proof(stop, root, env)
    if prepared is not None:
        prepared.after_merge()
    if action == "update":
        return "LOCAL_RELEASE=INSTALLED_STOPPED " + target

    # Start from the newly installed source, with the same machine-local
    # config and the parent lifecycle lock still held. No fallback or retry.
    try:
        reply = runner([sys.executable, "-c", START_CODE, target], cwd=str(root),
                       env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)
    except OSError as exc:
        raise ReleaseBlocked("INSTALLED_START_UNPROVEN_NO_RETRY") from exc
    if reply.returncode != 0 or current() != target:
        raise ReleaseBlocked("INSTALLED_START_UNPROVEN_NO_RETRY")
    return "LOCAL_RELEASE=INSTALLED_PAPER_INTENT_READY " + target


def main():
    parser = argparse.ArgumentParser(description="Windows PAPER exact stable release")
    parser.add_argument("action", choices=("update", "update-and-start"))
    parser.add_argument("sha")
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    try:
        with lifecycle_lock(ROOT):
            receipt = execute(args.action, args.sha, root=ROOT, env=os.environ)
    except (ReleaseBlocked, LifecycleBusy) as exc:
        print("LOCAL_RELEASE_BLOCKED=" + str(exc), flush=True)
        return 2
    except Exception as exc:
        # Don't leak local configuration, DB path or HTTP body; don't retry.
        print("LOCAL_RELEASE_UNPROVEN=" + type(exc).__name__ + "; no retry", flush=True)
        return 2
    print(receipt, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
