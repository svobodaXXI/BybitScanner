"""Read-only proof of a dedicated, preallocated Windows VHD storage boundary.

No creation, attaching, formatting, resizing or disk cleanup. Windows must
already expose a locally provisioned fixed VHD and its private NTFS directory.
References: Microsoft OpenVirtualDisk, GetVirtualDiskInformation,
GetVirtualDiskPhysicalPath and IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS.
"""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import uuid

VOLUME_GUID = re.compile(r"\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\", re.IGNORECASE)
_PHYSICAL_DRIVE = re.compile(r"\\\\\.\\PhysicalDrive([0-9]+)", re.IGNORECASE)
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _StorageType(ctypes.Structure):
    _fields_ = [("DeviceId", wintypes.DWORD), ("VendorId", _GUID)]


class _OpenV2(ctypes.Structure):
    _fields_ = [("GetInfoOnly", wintypes.BOOL), ("ReadOnly", wintypes.BOOL),
                ("ResiliencyGuid", _GUID)]


class _OpenUnion(ctypes.Union):
    _fields_ = [("RWDepth", wintypes.ULONG), ("Version2", _OpenV2)]


class _OpenParameters(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("Version", wintypes.DWORD), ("value", _OpenUnion)]


class _Size(ctypes.Structure):
    _fields_ = [("VirtualSize", ctypes.c_uint64), ("PhysicalSize", ctypes.c_uint64),
                ("BlockSize", wintypes.ULONG), ("SectorSize", wintypes.ULONG)]


class _InfoUnion(ctypes.Union):
    _fields_ = [("Size", _Size), ("ProviderSubtype", wintypes.ULONG),
                ("Identifier", _GUID), ("StorageType", _StorageType)]


class _Info(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("Version", wintypes.DWORD), ("value", _InfoUnion)]


class _DiskExtent(ctypes.Structure):
    _fields_ = [("DiskNumber", wintypes.DWORD), ("StartingOffset", ctypes.c_int64),
                ("ExtentLength", ctypes.c_int64)]


class _VolumeExtents(ctypes.Structure):
    _fields_ = [("NumberOfDiskExtents", wintypes.DWORD), ("Extent", _DiskExtent)]


def _kernel():
    if os.name != "nt":
        raise OSError("Windows volume required")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def volume_identity(path):
    kernel = _kernel()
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
    if not VOLUME_GUID.fullmatch(guid.value):
        raise ValueError("unexpected volume identity")
    return guid.value.casefold()


def volume_disk_extent(guid):
    """Prove a single-volume extent with metadata-only access."""
    if not VOLUME_GUID.fullmatch(guid):
        raise ValueError("volume GUID required")
    kernel = _kernel()
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    ioctl = kernel.DeviceIoControl
    ioctl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                      wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    ioctl.restype = wintypes.BOOL
    handle = create(guid.rstrip("\\"), 0, 3, None, 3, 0, None)
    if handle in (None, _INVALID_HANDLE):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _VolumeExtents()
        used = wintypes.DWORD()
        # IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS (FILE_ANY_ACCESS).
        if not ioctl(handle, 0x00560000, None, 0, ctypes.byref(info),
                     ctypes.sizeof(info), ctypes.byref(used), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if (used.value < ctypes.sizeof(info) or info.NumberOfDiskExtents != 1
                or info.Extent.StartingOffset < 0 or info.Extent.ExtentLength <= 0):
            raise ValueError("ambiguous disk extent")
        return (info.Extent.DiskNumber, info.Extent.StartingOffset, info.Extent.ExtentLength)
    finally:
        kernel.CloseHandle(handle)


def fixed_vhd_info(image):
    """Read the fixed provider, allocated size and attached physical disk number."""
    kernel = _kernel()
    if Path(image).suffix.casefold() != ".vhd":
        raise ValueError("fixed VHD required")
    dll = ctypes.WinDLL("virtdisk", use_last_error=True)
    open_disk = dll.OpenVirtualDisk
    open_disk.argtypes = [ctypes.POINTER(_StorageType), wintypes.LPCWSTR,
                          wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OpenParameters),
                          ctypes.POINTER(wintypes.HANDLE)]
    open_disk.restype = wintypes.DWORD
    get_info = dll.GetVirtualDiskInformation
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG),
                         ctypes.POINTER(_Info), ctypes.POINTER(wintypes.ULONG)]
    get_info.restype = wintypes.DWORD
    get_path = dll.GetVirtualDiskPhysicalPath
    get_path.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG), wintypes.LPWSTR]
    get_path.restype = wintypes.DWORD

    # VIRTUAL_STORAGE_TYPE_DEVICE_VHD; Microsoft provider; V1 RWDepth=0.
    vendor = _GUID.from_buffer_copy(uuid.UUID("ec984aec-a0f9-47e9-901f-71415a66345b").bytes_le)
    kind = _StorageType(2, vendor)
    params = _OpenParameters()
    params.Version = 1
    params.RWDepth = 0
    handle = wintypes.HANDLE()
    # GET_INFO | DETACH is required to open permanently attached VHDs.
    # No attach, detach, resize or write API is invoked.
    status = open_disk(ctypes.byref(kind), str(image), 0x000C0000, 1,
                       ctypes.byref(params), ctypes.byref(handle))
    if status:
        raise ctypes.WinError(status)
    try:
        def query(version):
            value = _Info()
            value.Version = version
            size = wintypes.ULONG(ctypes.sizeof(value))
            used = wintypes.ULONG()
            result = get_info(handle, ctypes.byref(size), ctypes.byref(value), ctypes.byref(used))
            if result:
                raise ctypes.WinError(result)
            return value

        # GET_VIRTUAL_DISK_INFO_PROVIDER_SUBTYPE: 2=fixed, 3=dynamic, 4=differencing.
        if query(7).ProviderSubtype != 2:
            raise ValueError("VHD is not fixed")
        sizes = query(1).Size
        virtual, allocated = sizes.VirtualSize, sizes.PhysicalSize
        path = ctypes.create_unicode_buffer(260)
        size = wintypes.ULONG(ctypes.sizeof(path))
        status = get_path(handle, ctypes.byref(size), path)
        if status:
            raise ctypes.WinError(status)
        match = _PHYSICAL_DRIVE.fullmatch(path.value)
        if match is None:
            raise ValueError("VHD attachment unproven")
        return int(match.group(1)), virtual, allocated
    finally:
        kernel.CloseHandle(handle)


def storage_verified(root, *, expected_guid, max_bytes, backing_image=None):
    """Fail closed unless a private root belongs to the exact fixed VHD.

    The configured maximum includes the backing file overhead, not merely
    the logical volume. Provisioning is outside this read-only function.
    """
    if (type(expected_guid) is not str or not VOLUME_GUID.fullmatch(expected_guid)
            or type(max_bytes) is not int or max_bytes <= 0 or backing_image is None):
        return False

    try:
        # Reuse Palantir's fixed-local-NTFS, ACL, link and reparse checks.
        # Check the supplied paths before resolving anything.
        from tools.windows_palantir import check_private
        root, image = Path(root), Path(backing_image)
        if image.suffix.casefold() != ".vhd":
            return False
        check_private(root, directory=True)
        check_private(image.parent, directory=True)
        check_private(image)
        attrs = image.lstat()
        if (attrs.st_file_attributes & (stat.FILE_ATTRIBUTE_SPARSE_FILE
                                        | stat.FILE_ATTRIBUTE_COMPRESSED
                                        | stat.FILE_ATTRIBUTE_ENCRYPTED)
                or not 0 < attrs.st_size <= max_bytes):
            return False
        actual = volume_identity(root)
        system = volume_identity(os.environ["SystemRoot"])
        if (actual != expected_guid.casefold() or actual == system
                or volume_identity(image) == actual):
            return False

        disk, offset, length = volume_disk_extent(actual)
        image_disk, virtual, allocated = fixed_vhd_info(image)
        return (
            disk == image_disk
            and 0 < shutil.disk_usage(root).total <= length
            and offset >= 0 and offset + length <= virtual
            and 0 < virtual <= allocated <= max_bytes
            and virtual <= attrs.st_size <= max_bytes
            # Recheck the mount after collecting both independent identities.
            and volume_identity(root) == actual
        )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError):
        return False
