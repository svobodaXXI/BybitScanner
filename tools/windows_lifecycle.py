"""Nonblocking, per-owner Windows lifecycle lock shared by canonical CLI actions."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path


class LifecycleBusy(RuntimeError):
    pass


@contextmanager
def lifecycle_lock(root: Path):
    # Linux continues to use its existing systemd/owner lock.
    if os.name != "nt":
        yield
        return
    import msvcrt
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise LifecycleBusy("local lifecycle lock directory unproven")
    key = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf-8")).hexdigest()
    directory = Path(base) / "BybitScanner" / "lifecycle"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / (key + ".lock")).open("a+b")
    except OSError as exc:
        raise LifecycleBusy("local lifecycle lock unavailable") from exc
    with handle:
        # Windows permits locking beyond EOF; don't truncate or replace the lock.
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise LifecycleBusy("another local lifecycle operation is active") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
