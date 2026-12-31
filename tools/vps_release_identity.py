"""PAPER backend release provenance for Gitless VPS installs.

Generate an exact tracked-file manifest from a verified Git release checkout
during immutable staging. On systemd startup, recheck installed file contents
against that manifest before exec'ing the PAPER backend in the *same* PID.
The manifest is only as trusted as its protected installation by the deployer;
an arbitrary, unverified marker is not evidence of Git commit ancestry.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("/etc/bybitscanner/paper-release-manifest.json")
BACKEND = ("-m", "terminal.runtime.paper_http_server")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")


class ReleaseIdentityBlocked(ValueError):
    pass


def git_blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def _safe_file(root: Path, name: str) -> Path:
    part = PurePosixPath(name)
    if (not name or part.is_absolute() or "\\" in name
            or any(piece in ("", ".", "..") for piece in name.split("/"))):
        raise ReleaseIdentityBlocked("invalid_manifest_path")
    path = root
    for piece in part.parts:
        path = path / piece
        if path.is_symlink():
            raise ReleaseIdentityBlocked("tracked_symlink_not_supported")
    if not path.is_file():
        raise ReleaseIdentityBlocked("tracked_file_missing")
    return path


def _validate_manifest(manifest: dict) -> tuple[str, dict[str, str]]:
    if not isinstance(manifest, dict) or set(manifest) != {"build_sha", "blobs"}:
        raise ReleaseIdentityBlocked("invalid_release_manifest")
    commit, blobs = manifest["build_sha"], manifest["blobs"]
    if not isinstance(commit, str) or SHA40.fullmatch(commit) is None:
        raise ReleaseIdentityBlocked("invalid_build_sha")
    if not isinstance(blobs, dict) or not blobs or len(blobs) > 100000:
        raise ReleaseIdentityBlocked("invalid_tracked_file_set")
    for name, digest in blobs.items():
        if not isinstance(name, str) or not isinstance(digest, str) or not SHA40.fullmatch(digest):
            raise ReleaseIdentityBlocked("invalid_tracked_blob_entry")
    if "terminal/runtime/paper_http_server.py" not in blobs or "tools/vps_release_identity.py" not in blobs:
        raise ReleaseIdentityBlocked("backend_or_verifier_not_tracked")
    return commit, blobs


def verify_release(root: Path = ROOT, manifest_path: Path = MANIFEST, *,
                   require_protected_manifest: bool = True) -> str:
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ReleaseIdentityBlocked("release_manifest_missing_or_symlink")
        if require_protected_manifest:
            stat = manifest_path.stat()
            if stat.st_uid != 0 or stat.st_mode & 0o022:
                raise ReleaseIdentityBlocked("release_manifest_not_root_protected")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        commit, blobs = _validate_manifest(manifest)
        for name, digest in blobs.items():
            if git_blob_hash(_safe_file(root, name).read_bytes()) != digest:
                raise ReleaseIdentityBlocked("tracked_content_mismatch")
        return commit
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseIdentityBlocked("release_manifest_or_source_unreadable") from exc


def _windows_git_crlf_paths(root: Path) -> set[str]:
    """Use Git's own text/EOL classification, not a guessed text encoding.

    Git v2.49 ls-files --eol reports index and worktree line endings without
    executing clean/smudge filters. This is classification only; the manifest
    still proves content against the exact HEAD blob digest.
    """
    try:
        raw = subprocess.run(
            ["git", "--no-optional-locks", "ls-files", "--eol", "-z"], cwd=root,
            capture_output=True, check=True, timeout=30,
        ).stdout
        result = set()
        for row in raw.split(b"\0"):
            if not row:
                continue
            metadata, name = row.split(b"\t", 1)
            fields = metadata.strip().split(None, 2)
            if (len(fields) == 3 and fields[:2] == [b"i/lf", b"w/crlf"]
                    and fields[2] in {b"attr/", b"attr/text", b"attr/text=auto",
                                      b"attr/text eol=crlf", b"attr/text=auto eol=crlf"}):
                result.add(name.decode("utf-8"))
        return result
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ReleaseIdentityBlocked("staging_git_eol_unavailable") from exc


def create_manifest(root: Path, expected_sha: str, *, windows_text_eol=False) -> dict:
    """Verify tracked contents; VPS staging always requires byte equality."""
    if SHA40.fullmatch(expected_sha) is None:
        raise ReleaseIdentityBlocked("invalid_expected_sha")
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=root,
            capture_output=True, check=True, timeout=15,
        ).stdout.decode("ascii").strip()
        if head != expected_sha:
            raise ReleaseIdentityBlocked("staging_commit_mismatch")
        tree = subprocess.run(
            ["git", "ls-tree", "-rz", "--full-tree", "HEAD"], cwd=root,
            capture_output=True, check=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ReleaseIdentityBlocked("staging_git_unavailable") from exc
    blobs = {}
    crlf_paths = None
    for row in tree.split(b"\0"):
        if not row:
            continue
        try:
            metadata, name_bytes = row.split(b"\t", 1)
            mode, kind, sha = metadata.split(b" ")
            name = name_bytes.decode("utf-8")
            digest = sha.decode("ascii")
        except (ValueError, UnicodeError) as exc:
            raise ReleaseIdentityBlocked("invalid_git_tree") from exc
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ReleaseIdentityBlocked("non_regular_tracked_file")
        if not SHA40.fullmatch(digest):
            raise ReleaseIdentityBlocked("invalid_git_blob_sha")
        if name in blobs:
            raise ReleaseIdentityBlocked("duplicate_git_tree_path")
        data = _safe_file(root, name).read_bytes()
        if git_blob_hash(data) != digest:
            # Only exact line-ending equivalence, for Git-classified text.
            # Legacy text need not decode as UTF-8. Never invoke custom filters.
            if (not windows_text_eol or b"\0" in data
                    or git_blob_hash(data.replace(b"\r\n", b"\n")) != digest):
                raise ReleaseIdentityBlocked("staging_tracked_content_mismatch")
            if crlf_paths is None:
                crlf_paths = _windows_git_crlf_paths(root)
            if name not in crlf_paths:
                raise ReleaseIdentityBlocked("staging_tracked_content_mismatch")
        blobs[name] = digest
    _validate_manifest({"build_sha": head, "blobs": blobs})
    return {"build_sha": head, "blobs": blobs}


def windows_checkout_sha(root: Path = ROOT) -> str:
    """Best-effort identity of a clean local Git checkout, not a VPS attestation."""
    def git(*args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=root, capture_output=True, check=True, timeout=15,
        ).stdout

    try:
        if Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip())).resolve() != root.resolve():
            return ""
        head = git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
        if (git("ls-files", "--others", "--exclude-standard", "-z")
                or git("diff", "--cached", "--name-only", "HEAD")):
            return ""
        create_manifest(root, head, windows_text_eol=True)
        if (git("rev-parse", "--verify", "HEAD").decode("ascii").strip() != head
                or git("ls-files", "--others", "--exclude-standard", "-z")
                or git("diff", "--cached", "--name-only", "HEAD")):
            return ""
        return head
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def paper_backend_build_sha() -> str:
    """Preserve VPS/LIVE identity semantics; prove local PAPER identity at startup."""
    inherited = os.environ.get("BYBITSCANNER_BUILD_SHA", "")
    if sys.platform != "win32":
        return inherited
    from tools.runtime_intent import PAPER_SAFE_BACKEND_ENV
    if not all(os.environ.get(key, value).lower() == value
               for key, value in PAPER_SAFE_BACKEND_ENV.items() if key.startswith("LIVE_")):
        return inherited
    sha = windows_checkout_sha()
    if not sha:
        print("Windows checkout identity UNKNOWN; continuing without diagnostic identity",
              file=sys.stderr)
    return sha


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Fail-closed PAPER release identity")
    sub = parser.add_subparsers(dest="mode", required=True)
    generate = sub.add_parser("generate", help="staging checkout only; print verified manifest")
    generate.add_argument("--expected-sha", required=True)
    sub.add_parser("verify", help="verify installed root against root-owned manifest")
    sub.add_parser("exec-backend", help="verify and replace this process with PAPER backend")
    args = parser.parse_args(argv)
    try:
        if args.mode == "generate":
            print(json.dumps(create_manifest(ROOT, args.expected_sha), sort_keys=True))
            return 0
        sha = verify_release()
        if args.mode == "verify":
            print("VERIFIED: tracked release contents and approved manifest match " + sha)
            return 0
        # An inherited SHA is not authority; replace it only after verifying
        # the exact installed files against the manifest in this process.
        env = os.environ.copy()
        env["BYBITSCANNER_BUILD_SHA"] = sha
        os.execve(sys.executable, [sys.executable, *BACKEND], env)
        return 3
    except ReleaseIdentityBlocked as exc:
        print("BLOCKED: " + str(exc) + "; PAPER backend not started", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
