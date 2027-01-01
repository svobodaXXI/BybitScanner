"""Read-only Windows storage boundary verification."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil


def volume_identity(path):
    if os.name != "nt":
        raise OSError("Windows volume required")

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    mount = ctypes.create_unicode_buffer(32768)
    guid = ctypes.create_unicode_buffer(128)

    get_path = kernel.GetVolumePathNameW
    get_path.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD
    ]
    get_path.restype = wintypes.BOOL

    get_name = kernel.GetVolumeNameForVolumeMountPointW
    get_name.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD
    ]
    get_name.restype = wintypes.BOOL

    resolved = str(Path(path).resolve(strict=True))

    if not get_path(resolved, mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())

    if not get_name(mount.value, guid, len(guid)):
        raise ctypes.WinError(ctypes.get_last_error())

    return guid.value.casefold()


def storage_verified(root, *, expected_guid, max_bytes):
    """Check trusted provisioning parameters without writing."""
    if not isinstance(expected_guid, str) or not expected_guid:
        return False
    if type(max_bytes) is not int or max_bytes <= 0:
        return False

    try:
        root = Path(root).resolve(strict=True)
        if not root.is_dir():
            return False

        actual = volume_identity(root)
        system = volume_identity(os.environ["SystemRoot"])

        return (
            actual == expected_guid.casefold()
            and actual != system
            and 0 < shutil.disk_usage(root).total <= max_bytes
        )
    except (OSError, ValueError, RuntimeError, KeyError):
        return False
