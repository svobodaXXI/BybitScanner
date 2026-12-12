"""Durable archive of the exact Telegram signal that produced a Robot candidate.

The Scanner posts a chart PNG plus text. The chart file on disk is overwritten
by the next signal for the same symbol, and the Telegram message ids were never
stored, so the original could not be shown again. This module keeps, per Robot
candidate id (an exact key, never a ticker match), an immutable copy of the
image bytes, the text and the original send time. The first record for a key
wins; a later send never replaces it. Writing is best effort and must never
affect signal delivery.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Iterable, Mapping

from signal_geometry_snapshot import validate_snapshot

ARCHIVE_VERSION = 1
ARCHIVE_ENV = "BYBITSCANNER_SIGNAL_ARCHIVE_DIR"
SYSTEMD_STATE_ENV = "STATE_DIRECTORY"
_DEFAULT_DIR = Path(__file__).resolve().parent / "review_queue" / "signal_archive"


def archive_dir(directory=None) -> Path:
    if directory is not None:
        return Path(directory)
    override = os.environ.get(ARCHIVE_ENV, "").strip()
    if override:
        return Path(override)
    # systemd StateDirectory=bybitscanner is shared by the PAPER backend and
    # Telegram worker, and writable by their unprivileged service account.
    # The release checkout need not be writable.
    state = os.environ.get(SYSTEMD_STATE_ENV, "").strip()
    if state:
        state_root = Path(state.split(os.pathsep, 1)[0])
        if state_root.is_absolute():
            return state_root / "signal_archive"
    return _DEFAULT_DIR


def _read_roots(directory=None) -> tuple[Path, ...]:
    preferred = archive_dir(directory)
    # Preserve records archived under the original checkout-relative path,
    # including when an explicit archive directory is configured later.
    if directory is None and preferred != _DEFAULT_DIR:
        return (preferred, _DEFAULT_DIR)
    return (preferred,)


def _key(candidate_id: str) -> str:
    return hashlib.sha256(str(candidate_id).encode("utf-8")).hexdigest()[:40]


def _largest_photo_file_id(response) -> str | None:
    """file_id of the biggest photo size in a successful sendPhoto response."""
    if not isinstance(response, Mapping) or response.get("ok") is not True:
        return None
    photos = (response.get("result") or {}).get("photo")
    if not isinstance(photos, list) or not photos:
        return None
    last = photos[-1]
    file_id = last.get("file_id") if isinstance(last, Mapping) else None
    return file_id if isinstance(file_id, str) and file_id else None


def _message_id(response) -> int | None:
    if not isinstance(response, Mapping) or response.get("ok") is not True:
        return None
    value = (response.get("result") or {}).get("message_id")
    return value if isinstance(value, int) else None


@contextmanager
def _archive_write_lock(root: Path, key: str):
    """Serialize same-key commits across writers without a lock file per signal."""
    # Keep a fixed number of lock files; never unlink an active lock inode.
    with (root / f".archive-write-{key[0]}.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + 1.0
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if (exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                        or time.monotonic() >= deadline):
                    raise
                time.sleep(0.01)
        # Closing the independently opened descriptor releases the OS lock,
        # including after a failed commit or process exit.
        yield


def _stage_image(root: Path, temporary: Path, image: bytes, digest: str,
                 reuse_image_from: str | None) -> None:
    """Share only a committed, exact-byte source in this archive root."""
    if isinstance(reuse_image_from, str) and reuse_image_from.strip():
        source_id = reuse_image_from.strip()
        source_key = _key(source_id)
        source_image = root / f"{source_key}.png"
        source_meta = root / f"{source_key}.json"
        try:
            if (source_image.is_symlink() or source_meta.is_symlink()
                    or not source_image.is_file() or not source_meta.is_file()
                    or source_image.stat().st_size != len(image)):
                raise ValueError("unusable shared image source")
            original = load_original_signal([source_id], directory=root)
            if original is not None and original.get("image_sha256") == digest:
                os.link(source_image, temporary, follow_symlinks=False)
                # Verify the linked inode itself, not just metadata or a path
                # checked before link(). Never write to a shared inode.
                if (not temporary.is_symlink() and temporary.is_file()
                        and temporary.read_bytes() == image):
                    return
        except (OSError, ValueError, TypeError, AttributeError, NotImplementedError):
            pass
        # The temporary path belongs to this invocation only. Unlink the
        # staged link before falling back; never truncate a shared image.
        temporary.unlink(missing_ok=True)
    temporary.write_bytes(image)


def record_original_signal(
    candidate_id, *, symbol, timeframe, pattern, text, image_bytes,
    photo_response=None, text_response=None, sent_at_ms=None, directory=None,
    source_formation_ids=None, source_campaign_first_id=None,
    geometry_snapshot=None, reuse_image_from: str | None = None,
) -> bool:
    """Persist the original signal for ``candidate_id``. Never raises; True if stored."""
    try:
        candidate_id = str(candidate_id or "").strip()
        if not candidate_id or not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            return False
        root = archive_dir(directory)
        # Do not overwrite an intact legacy original after switching storage.
        if directory is None and root != _DEFAULT_DIR:
            if load_original_signal([candidate_id], directory=_DEFAULT_DIR) is not None:
                return True
        root.mkdir(parents=True, exist_ok=True)
        key = _key(candidate_id)
        meta_path, image_path = root / f"{key}.json", root / f"{key}.png"
        with _archive_write_lock(root, key):
            if meta_path.exists():
                return True  # immutable: the first record is the original
            with tempfile.TemporaryDirectory(prefix=".archive-tmp-", dir=root) as work:
                staging = Path(work)
                image = bytes(image_bytes)
                digest = hashlib.sha256(image).hexdigest()
                tmp_image = staging / "image.png"
                _stage_image(root, tmp_image, image, digest, reuse_image_from)
                os.replace(tmp_image, image_path)
                geometry_meta = {}
                if geometry_snapshot is not None:
                    try:
                        raw, geometry_sha = validate_snapshot(
                            geometry_snapshot, candidate_id=candidate_id,
                            symbol=str(symbol), timeframe=str(timeframe),
                        )
                        geometry_file = root / f"{key}.geometry.json"
                        tmp_geometry = staging / "geometry.json"
                        tmp_geometry.write_bytes(raw)
                        os.replace(tmp_geometry, geometry_file)
                        geometry_meta = {
                            "geometry_file": geometry_file.name,
                            "geometry_sha256": geometry_sha,
                        }
                    except (OSError, ValueError, TypeError):
                        # Invalid visual snapshot must not block Telegram delivery.
                        pass
                meta = {
                    "version": ARCHIVE_VERSION,
                    "candidate_id": candidate_id,
                    "symbol": str(symbol),
                    "timeframe": str(timeframe),
                    "pattern": str(pattern),
                    "text": str(text or ""),
                    "source_formation_ids": sorted({str(v) for v in (source_formation_ids or ()) if v}),
                    "source_campaign_first_id": str(source_campaign_first_id) if source_campaign_first_id else None,
                    "sent_at_ms": int(time.time() * 1000) if sent_at_ms is None else int(sent_at_ms),
                    "image_sha256": digest,
                    "image_file": image_path.name,
                    "photo_file_id": _largest_photo_file_id(photo_response),
                    "photo_message_id": _message_id(photo_response),
                    "text_message_id": _message_id(text_response),
                }
                meta.update(geometry_meta)
                tmp_meta = staging / "meta.json"
                tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, sort_keys=True), encoding="utf-8")
                os.replace(tmp_meta, meta_path)  # the json is the commit marker
                return True
    except Exception as exc:  # delivery of the live signal must never depend on this
        print("[SIGNAL ARCHIVE ERROR]", type(exc).__name__, exc)
        return False


def load_original_signal(candidate_ids: Iterable, *, directory=None) -> dict | None:
    """The archived original for the first exact id that has an intact record, else None.

    A record is returned only if its key matches, the image exists and its bytes
    match the stored sha256. Anything else is treated as not archived. Legacy
    lookup is exact-ID-only and never substitutes another symbol's signal.
    """
    roots = _read_roots(directory)
    for candidate_id in candidate_ids:
        candidate_id = str(candidate_id or "").strip()
        if not candidate_id:
            continue
        key = _key(candidate_id)
        for root in roots:
            try:
                meta = json.loads((root / f"{key}.json").read_text(encoding="utf-8"))
                if (meta.get("version") != ARCHIVE_VERSION
                        or meta.get("candidate_id") != candidate_id
                        or meta.get("image_file") != f"{key}.png"):
                    continue
                image_path = root / meta["image_file"]
                if hashlib.sha256(image_path.read_bytes()).hexdigest() != meta.get("image_sha256"):
                    continue
                meta["image_path"] = str(image_path)
                return meta
            except (OSError, ValueError, TypeError, KeyError):
                continue
    return None


def load_frozen_signal_geometry(candidate_id: str, *, directory=None) -> dict | None:
    """Read one integrity-checked detector snapshot by immutable source ID."""
    original = load_original_signal([candidate_id], directory=directory)
    if original is None:
        return None
    key = _key(candidate_id)
    if original.get("geometry_file") != f"{key}.geometry.json" or not original.get("geometry_sha256"):
        return None
    # The record may have been read from the legacy directory, not the
    # current systemd state directory; keep image and geometry together.
    path = Path(original["image_path"]).parent / original["geometry_file"]
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != original["geometry_sha256"]:
            return None
        snapshot = json.loads(raw)
        canonical, _ = validate_snapshot(
            snapshot, candidate_id=str(candidate_id),
            symbol=original["symbol"], timeframe=original["timeframe"],
        )
        if canonical != raw:
            return None
        return snapshot
    except (OSError, ValueError, TypeError, KeyError):
        return None


LEGACY_SOURCE_MAX_DELAY_MS = 60_000
LEGACY_SOURCE_MAX_RECORDS = 20_000


def find_unique_legacy_frozen_source_id(original: Mapping) -> str | None:
    """Resolve a pre-lineage duplicate only from one exact, verified frozen source.

    This is a read-only compatibility lookup, not an archive repair. Neither
    ticker alone nor the current market supplies original Editor geometry.
    Unknown, excessive, or ambiguous archive contents fail closed.
    """
    return _find_unique_legacy_frozen_source_id(
        original, roots=_read_roots(), max_records=LEGACY_SOURCE_MAX_RECORDS,
    )


def _find_unique_legacy_frozen_source_id(
    original: Mapping, *, roots: tuple[Path, ...], max_records: int,
) -> str | None:
    """Shared proof; offline callers must supply a complete immutable snapshot."""
    fields = ("symbol", "timeframe", "pattern", "text", "image_sha256")
    if any(not isinstance(original.get(field), str) or not original[field]
           for field in fields):
        return None
    digest = original["image_sha256"]
    if (len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest)):
        return None
    timestamp = original.get("sent_at_ms")
    if type(timestamp) is not int or timestamp <= 0:
        return None

    # Prove the existing global record budget before opening any metadata.
    # An over-budget archive cannot establish uniqueness under this contract,
    # even if a matching record would have appeared early in enumeration.
    # Keep one bounded list of paths; never read 20,000 JSONs just to reject.
    paths = []
    try:
        for root in roots:
            if not root.exists():
                continue
            if root.is_symlink() or not root.is_dir():
                return None
            for path in root.glob("*.json"):
                if path.name.endswith(".geometry.json"):
                    continue
                if len(paths) >= max_records:
                    return None
                paths.append((root, path))
    except OSError:
        return None

    match = None
    try:
        for root, path in paths:
            if path.is_symlink() or path.stat().st_size > 65_536:
                return None  # Uninspected metadata could hide a second source.
            try:
                candidate = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, TypeError):
                continue
            if not isinstance(candidate, dict):
                continue
            source_id = candidate.get("candidate_id")
            if not (isinstance(source_id, str)
                    and source_id.startswith("source-original:")
                    and len(source_id) == len("source-original:") + 24
                    and all(ch in "0123456789abcdef" for ch in source_id[16:])
                    and path.name == _key(source_id) + ".json"):
                continue
            source_at = candidate.get("sent_at_ms")
            if (type(source_at) is not int or source_at <= 0
                    or not 0 <= timestamp - source_at <= LEGACY_SOURCE_MAX_DELAY_MS
                    or any(candidate.get(field) != original[field] for field in fields)):
                continue
            # Both the immutable image bytes and geometry have to validate
            # in this SAME root. No metadata-only or cross-root pairing.
            intact = load_original_signal([source_id], directory=root)
            if intact is None:
                continue
            frozen = load_frozen_signal_geometry(source_id, directory=root)
            if (frozen is None or frozen.get("signal_id") != source_id
                    or frozen.get("symbol") != original["symbol"]
                    or str(frozen.get("timeframe")) != original["timeframe"]):
                continue
            if match is not None:
                return None  # Multiple candidates: never guess.
            match = source_id
    except OSError:
        return None
    return match
