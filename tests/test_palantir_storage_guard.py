"""Storage policy tests, plus opt-in disposable Windows VHD integration in CI."""

import errno
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from tools import palantir_storage_guard as guard
from tools import windows_palantir

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows storage boundary")
GUID = "\\\\?\\Volume{11111111-2222-3333-4444-555555555555}\\"
OTHER = "\\\\?\\Volume{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}\\"
MAX = 1024 * 1024


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    root = tmp_path / "service"
    root.mkdir()
    image = tmp_path / "bound.vhd"
    image.write_bytes(b"x" * MAX)
    monkeypatch.setattr(windows_palantir, "check_private", lambda *a, **k: None)
    monkeypatch.setattr(guard, "volume_identity",
                        lambda path: GUID.casefold() if Path(path) == root else OTHER.casefold())
    monkeypatch.setattr(guard, "volume_disk_extent", lambda _: (5, 512, MAX - 1024))
    monkeypatch.setattr(guard, "fixed_vhd_info", lambda _: (5, MAX - 512, MAX))
    monkeypatch.setattr(guard.shutil, "disk_usage", lambda _: SimpleNamespace(total=MAX - 1024))
    return root, image


def test_preallocated_exact_volume_boundary(boundary):
    root, image = boundary
    assert guard.storage_verified(root, expected_guid=GUID, max_bytes=MAX, backing_image=image)
    assert not list(root.iterdir())


@pytest.mark.parametrize("defect", [
    "missing_image", "wrong_volume", "system_volume", "wrong_disk", "oversize_file",
    "oversize_virtual", "oversize_extent", "unallocated", "nonfixed", "unsafe_acl", "acl_timeout",
    "backing_on_target", "volume_too_large", "mount_changed",
])
def test_unproven_capacity_or_identity_refused(boundary, monkeypatch, defect):
    root, image = boundary
    args = dict(expected_guid=GUID, max_bytes=MAX, backing_image=image)

    def rejected(*a, **k):
        raise ValueError("unproven fixture")

    if defect == "missing_image":
        args.pop("backing_image")
    elif defect == "wrong_volume":
        args["expected_guid"] = OTHER
    elif defect == "system_volume":
        monkeypatch.setattr(guard, "volume_identity", lambda _: GUID.casefold())
    elif defect == "wrong_disk":
        monkeypatch.setattr(guard, "volume_disk_extent", lambda _: (9, 512, MAX - 1024))
    elif defect == "oversize_file":
        args["max_bytes"] = MAX - 1
    elif defect == "oversize_virtual":
        monkeypatch.setattr(guard, "fixed_vhd_info", lambda _: (5, MAX + 1, MAX + 1))
    elif defect == "oversize_extent":
        monkeypatch.setattr(guard, "volume_disk_extent", lambda _: (5, 512, MAX))
    elif defect == "unallocated":
        monkeypatch.setattr(guard, "fixed_vhd_info", lambda _: (5, MAX - 512, MAX // 2))
    elif defect == "nonfixed":
        monkeypatch.setattr(guard, "fixed_vhd_info", rejected)
    elif defect == "unsafe_acl":
        monkeypatch.setattr(windows_palantir, "check_private", rejected)
    elif defect == "acl_timeout":
        def timeout(*a, **k):
            raise subprocess.TimeoutExpired("private ACL check", 10)
        monkeypatch.setattr(windows_palantir, "check_private", timeout)
    elif defect == "backing_on_target":
        monkeypatch.setattr(guard, "volume_identity",
                            lambda path: GUID.casefold() if Path(path) in (root, image) else OTHER.casefold())
    elif defect == "volume_too_large":
        monkeypatch.setattr(guard.shutil, "disk_usage", lambda _: SimpleNamespace(total=MAX * 2))
    elif defect == "mount_changed":
        reads = iter([GUID.casefold(), OTHER.casefold()])
        monkeypatch.setattr(guard, "volume_identity",
                            lambda path: next(reads) if Path(path) == root else OTHER.casefold())

    assert not guard.storage_verified(root, **args)
    assert not list(root.iterdir())


def _powershell(script, **env):
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.check_output(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; " + script],
        env={**os.environ, **env}, stderr=subprocess.STDOUT, text=True, timeout=90)


def _create_image(directory, name, kind):
    image = directory / name
    assert not image.exists()
    script = directory / (name + ".diskpart.txt")
    assert kind in ("fixed", "expandable")
    script.write_text(f'create vdisk file="{image}" maximum=64 type={kind}\n', encoding="ascii")
    diskpart = Path(os.environ["SystemRoot"]) / "System32/diskpart.exe"
    subprocess.check_output([str(diskpart), "/s", str(script)],
                            stderr=subprocess.STDOUT, timeout=60)
    assert image.is_file()
    return image


@pytest.mark.skipif(os.environ.get("PALANTIR_TEST_VHD_FIXTURE") != "1"
                    or os.environ.get("GITHUB_ACTIONS") != "true",
                    reason="only opt-in disposable hosted CI runner may provision a VHD")
def test_real_fixed_vhd_caps_writes_and_binds_exact_attachment(tmp_path):
    # All mutations are confined to newly created fixture images on a hosted
    # runner. Never select, initialize or format any disk by a guessed number.
    from tests.test_windows_palantir import RealWindowsAclTests
    acl = RealWindowsAclTests()
    acl.set_acl(tmp_path)
    private = tmp_path / "private"
    private.mkdir()
    acl.set_acl(private)
    image = _create_image(private, "fixed.vhd", "fixed")
    dynamic = _create_image(private, "dynamic.vhd", "expandable")
    with pytest.raises(ValueError, match="not fixed"):
        guard.fixed_vhd_info(dynamic)

    try:
        _powershell("Mount-DiskImage -ImagePath $env:FIXTURE -Access ReadWrite | Out-Null",
                    FIXTURE=str(image))
        number, virtual, allocated = guard.fixed_vhd_info(image)
        assert virtual == 64 * 1024 * 1024
        assert allocated >= virtual
        # Independently bind the exact mounted image, size, and raw disk before
        # formatting the newly created fixture using Storage cmdlet objects.
        letter = _powershell(r"""
$i=Get-DiskImage -ImagePath $env:FIXTURE
if (-not $i.Attached -or $i.DevicePath -ne ('\\.\PhysicalDrive'+$env:FIXTURE_DISK)) { throw 'image mismatch' }
$d=Get-Disk -Number ([int]$env:FIXTURE_DISK)
if ($d.IsBoot -or $d.IsSystem -or $d.PartitionStyle -ne 'RAW' -or $d.Size -ne 64MB) { throw 'not raw fixture' }
$d=Initialize-Disk -InputObject $d -PartitionStyle MBR -PassThru
$p=New-Partition -InputObject $d -UseMaximumSize -AssignDriveLetter
Format-Volume -Partition $p -FileSystem NTFS -NewFileSystemLabel 'PalantirFixture' -Confirm:$false | Out-Null
if (-not $p.DriveLetter) { throw 'drive letter absent' }
$p.DriveLetter
""", FIXTURE=str(image), FIXTURE_DISK=str(number)).strip()
        assert len(letter) == 1 and letter.isalpha()
        parent = Path(letter + ":/") / "private"
        parent.mkdir()
        acl.set_acl(parent)
        root = parent / "service"
        root.mkdir()
        acl.set_acl(root)
        guid = guard.volume_identity(root)
        budget = 65 * 1024 * 1024
        windows_palantir.check_private(root, directory=True)
        windows_palantir.check_private(private, directory=True)
        windows_palantir.check_private(image)
        disk, offset, length = guard.volume_disk_extent(guid)
        assert disk == number and offset + length <= virtual
        assert guard.storage_verified(root, expected_guid=guid, max_bytes=budget, backing_image=image)
        assert not guard.storage_verified(root, expected_guid=guid, max_bytes=budget, backing_image=dynamic)
        assert not guard.storage_verified(root, expected_guid=guid, max_bytes=1, backing_image=image)
        before = image.stat().st_size
        assert before <= budget
        fill = root / "capacity.bin"
        with pytest.raises(OSError) as exhausted:
            with fill.open("xb", buffering=0) as stream:
                block = b"x" * (1024 * 1024)
                for _ in range(66):
                    stream.write(block)
                os.fsync(stream.fileno())
        assert (exhausted.value.errno == errno.ENOSPC
                or getattr(exhausted.value, "winerror", None) in (39, 112))
        assert fill.stat().st_size < virtual
        assert image.stat().st_size == before
    finally:
        _powershell("""
$i=Get-DiskImage -ImagePath $env:FIXTURE
if ($i.Attached) { Dismount-DiskImage -ImagePath $env:FIXTURE | Out-Null }
""", FIXTURE=str(image))
