"""Owner-only retention of historical, completed frontend dependency trees.

Plan by default. Apply only an explicitly reviewed plan digest, under the
existing owner-action lifecycle lock. Never remove a checkout, sealed bundle,
journal, runtime data or the current/previous release. No trading IO.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from tools.paper_maintenance import _owner_action_lifecycle_guard
from tools.vps_gitless_release_activate import TRANSACTIONS, _manifest, _trusted_file
from tools.vps_release_identity import create_manifest, verify_release
from tools.vps_terminal_frontend_publish import inspect_bundle

PARENT = Path("/var/lib")
ROOT = Path("/opt/BybitScanner")
PREFIX = "bybitscanner-stage-git-"
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
DEPENDENCIES = "terminal/frontend/node_modules"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def protected_dir(path, uid):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid
            and not info.st_mode & 0o022, "untrusted_directory")
    return info


def completed(journal, sha, uid):
    directory = journal / sha
    protected_dir(directory, uid)
    require(_trusted_file(directory / "editor-ready", uid) == sha.encode("ascii"),
            "completion_unproven")
    target = _manifest(_trusted_file(directory / "target.json", uid))
    prior = _manifest(_trusted_file(directory / "old.json", uid))
    require(target["build_sha"] == sha and prior["build_sha"] != sha,
            "transaction_identity_mismatch")
    return target, prior["build_sha"]


def protected_recovery_predecessors(journal, uid):
    """Keep the old release referenced by any incomplete transaction."""
    protected = set()
    for entry in journal.iterdir():
        if SHA.fullmatch(entry.name) is None:
            continue
        protected_dir(entry, uid)
        receipt = entry / "editor-ready"
        if receipt.exists() or receipt.is_symlink():
            require(_trusted_file(receipt, uid) == entry.name.encode("ascii"),
                    "invalid_completion_receipt")
            continue
        prior = _manifest(_trusted_file(entry / "old.json", uid))
        protected.add(prior["build_sha"])
    return protected


def git(stage, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(stage), *args],
        stderr=subprocess.DEVNULL, timeout=30,
    )


def no_mounts(tree):
    # st_dev alone misses same-device bind mounts. Reject any mount at or
    # beneath the deletion root, including escaped spaces in mountinfo.
    for row in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = row.split()
        require(len(fields) >= 6, "mount_inventory_unproven")
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4]))
        require(not mount.is_relative_to(tree), "dependency_mount_present")


def check_npm_lock(frontend, tree, uid):
    declared = json.loads(_trusted_file(frontend / "package-lock.json", uid))
    installed = json.loads(_trusted_file(tree / ".package-lock.json", uid))
    expected, actual = declared.get("packages"), installed.get("packages")
    require(isinstance(expected, dict) and isinstance(actual, dict) and actual,
            "npm_lock_unproven")
    for name, metadata in actual.items():
        path = Path(name)
        require(name.startswith("node_modules/") and not path.is_absolute()
                and ".." not in path.parts and "\\" not in name
                and isinstance(metadata, dict) and name in expected
                and isinstance(expected[name], dict), "npm_package_unproven")
        package = frontend / name
        protected_dir(package, uid)
        require(package.resolve(strict=True).is_relative_to(tree), "npm_package_escapes_tree")
        original = expected[name]
        require(not metadata.get("link") and not original.get("link")
                and isinstance(metadata.get("integrity"), str)
                and isinstance(metadata.get("resolved"), str)
                and metadata["resolved"].startswith("https://")
                and all(metadata.get(k) == original.get(k)
                        for k in ("version", "resolved", "integrity")),
                "npm_package_not_reproducible")
    # Reject unexpected top-level packages, including unrecorded scope children.
    # Package contents are not individually re-downloaded or attested.
    for path in tree.iterdir():
        if path.name in (".bin", ".package-lock.json"):
            continue
        if path.name == ".vite-temp":
            # Vite may leave its temporary config directory after a build.
            # Only an empty trusted directory is disposable without npm metadata.
            protected_dir(path, uid)
            require(not any(path.iterdir()), "vite_temp_not_empty")
            continue
        members = list(path.iterdir()) if path.name.startswith("@") and path.is_dir() and not path.is_symlink() else [path]
        require(bool(members) and all(
            "node_modules/" + member.relative_to(tree).as_posix() in actual
            for member in members), "unexpected_dependency_entry")


def fingerprint(tree, uid):
    """Bound plan to observed inode metadata, without following symlinks."""
    root_stat = protected_dir(tree, uid)
    no_mounts(tree)
    digest = hashlib.sha256()
    allocated = 0
    count = 0
    seen = set()

    def visit(path):
        nonlocal allocated, count
        info = path.lstat()
        require(info.st_dev == root_stat.st_dev and info.st_uid == uid,
                "dependency_ownership_or_device_unproven")
        mode = info.st_mode
        link = None
        if stat.S_ISLNK(mode):
            link = os.readlink(path)
            require(not Path(link).is_absolute()
                    and path.resolve(strict=True).is_relative_to(tree),
                    "dependency_link_escapes_tree")
        else:
            require((stat.S_ISDIR(mode) or stat.S_ISREG(mode))
                    and not mode & 0o022, "untrusted_dependency_entry")
        digest.update(json.dumps([
            path.relative_to(tree).as_posix(), info.st_dev, info.st_ino,
            mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, link,
        ], ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
        count += 1
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            allocated += info.st_blocks * 512
            seen.add(key)
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()):
                visit(child)

    visit(tree)
    return {"fingerprint": digest.hexdigest(), "allocated_bytes": allocated,
            "entries": count}


def candidate(parent, journal, sha, current, previous, uid):
    require(SHA.fullmatch(sha) is not None, "invalid_target_sha")
    require(sha not in (current, previous), "current_or_previous_release")
    target, _ = completed(journal, sha, uid)
    stage = parent / (PREFIX + sha)
    protected_dir(stage, uid)
    no_mounts(stage)
    # A linked worktree only; the Git source repository itself is excluded.
    _trusted_file(stage / ".git", uid)
    require(create_manifest(stage, sha) == target, "stage_manifest_mismatch")
    require(not any(name == DEPENDENCIES or name.startswith(DEPENDENCIES + "/")
                    for name in target["blobs"]), "tracked_dependency_content")
    git(stage, "merge-base", "--is-ancestor", sha, current)
    require(not git(stage, "status", "--porcelain=v1", "--untracked-files=normal"),
            "local_checkout_content")
    terminal = stage / "terminal"
    frontend = terminal / "frontend"
    for path in (terminal, frontend, frontend / "dist"):
        protected_dir(path, uid)
    inspect_bundle(frontend / "dist", sha)
    _trusted_file(frontend / "dist/frontend-release.json", uid)
    tree = frontend / "node_modules"
    protected_dir(tree, uid)
    # Check all paths before reading package metadata; reject mounts/unsafe links.
    proof = fingerprint(tree, uid)
    check_npm_lock(frontend, tree, uid)
    return tree, {"sha": sha, **proof}


def run(installed_sha, targets, *, apply_plan=None, parent=PARENT,
        journal=TRANSACTIONS, root=ROOT, uid=0):
    require(SHA.fullmatch(installed_sha) is not None, "invalid_installed_sha")
    require(0 < len(targets) <= 64 and len(set(targets)) == len(targets),
            "invalid_target_batch")
    require(apply_plan is None or DIGEST.fullmatch(apply_plan) is not None,
            "invalid_plan_digest")
    require(os.geteuid() == uid, "owner_required")
    protected_dir(parent, uid)
    protected_dir(journal, uid)
    require(journal.parent == parent, "unexpected_journal_parent")
    with _owner_action_lifecycle_guard(trusted_uid=uid, journal_root=journal):
        current = verify_release(root)
        require(current == installed_sha, "installed_release_changed")
        _, previous = completed(journal, current, uid)
        protected = protected_recovery_predecessors(journal, uid)
        require(not protected.intersection(targets), "recovery_predecessor_protected")
        checked = [candidate(parent, journal, sha, current, previous, uid)
                   for sha in sorted(targets)]
        plan = {"installed_sha": current, "previous_sha": previous,
                "targets": [proof for _, proof in checked]}
        digest = hashlib.sha256(json.dumps(plan, sort_keys=True,
                                separators=(",", ":")).encode("ascii")).hexdigest()
        print("PLAN=" + json.dumps(plan, sort_keys=True), flush=True)
        print("PLAN_SHA256=" + digest, flush=True)
        if apply_plan is None:
            print("PLAN_ONLY; no dependency deletion", flush=True)
            return
        require(digest == apply_plan, "approved_plan_changed")
        require(shutil.rmtree.avoids_symlink_attacks, "unsafe_rmtree_platform")
        # Validate the entire batch before its first deletion. Never retry
        # a partial deletion automatically. Only the exact node_modules path
        # is removed; the sealed dist and every release receipt remain intact.
        for tree, proof in checked:
            require(fingerprint(tree, uid) == {
                key: value for key, value in proof.items() if key != "sha"
            }, "dependency_tree_changed")
            shutil.rmtree(tree)
            require(not tree.exists() and not tree.is_symlink(),
                    "dependency_removal_unconfirmed")
            print("REMOVED_SHA=" + proof["sha"], flush=True)
        print("RETENTION_FINISHED", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed-sha", required=True)
    parser.add_argument("--target", action="append", required=True)
    parser.add_argument("--apply-plan", help="exact previously owner-approved PLAN_SHA256")
    args = parser.parse_args(argv)
    try:
        run(args.installed_sha, args.target, apply_plan=args.apply_plan)
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # No raw file contents, credentials or command output.
        reason = str(exc) if type(exc) is ValueError and re.fullmatch(
            r"[a-z_]+", str(exc)) else type(exc).__name__
        print("BLOCKED=" + reason + "; inspect receipts, no automatic retry")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
