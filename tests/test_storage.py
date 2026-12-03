import errno
import os
import shutil
import tempfile
from collections import namedtuple

import pytest

from openripper.storage import (
    StorageHealthError,
    check_storage_health,
    preflight_storage,
    summarize_destinations,
)

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
GIB = 1024**3


def test_check_storage_health_walks_up_missing_subfolders_on_local_fs(tmp_path):
    """Not-yet-created folders must probe their existing parent without false unmounted alarms."""
    target = tmp_path / "Movies" / "Dune (2021)"
    health = check_storage_health(target, required_bytes=1024, headroom_gb=0.0)

    assert health.ok is True
    assert health.status == "ok"
    assert health.writable is True
    assert health.mounted is True
    assert health.free_bytes is not None and health.free_bytes > 0
    assert health.total_bytes is not None and health.total_bytes >= health.free_bytes
    assert health.required_bytes == 1024
    assert health.headroom_bytes == 0
    assert health.message == "Healthy"
    assert health.to_dict() == {
        "path": str(target),
        "ok": True,
        "writable": True,
        "mounted": True,
        "free_bytes": health.free_bytes,
        "total_bytes": health.total_bytes,
        "required_bytes": 1024,
        "headroom_bytes": 0,
        "status": "ok",
        "message": "Healthy",
    }


def test_check_storage_health_enforces_required_plus_headroom_and_preflight_raises_enospc(
    tmp_path, monkeypatch
):
    """Low free space (including headroom) must fail preflight with ENOSPC and GB details."""
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: DiskUsage(total=100 * GIB, used=90 * GIB, free=10 * GIB),
    )

    low = check_storage_health(tmp_path, required_bytes=6 * GIB, headroom_gb=5.0)
    assert low.ok is False
    assert low.status == "low_space"
    assert low.mounted is True
    assert low.writable is True
    assert low.free_bytes == 10 * GIB
    assert low.required_bytes == 6 * GIB
    assert low.headroom_bytes == 5 * GIB
    assert "6.0 GB" in low.message
    assert "5.0 GB headroom" in low.message
    assert "10.0 GB free" in low.message

    with pytest.raises(StorageHealthError) as exc_info:
        preflight_storage(tmp_path, required_bytes=6 * GIB, headroom_gb=5.0)
    assert exc_info.value.errno == errno.ENOSPC
    assert "10.0 GB free" in str(exc_info.value)

    enough = preflight_storage(tmp_path, required_bytes=4 * GIB, headroom_gb=5.0)
    assert enough.ok is True
    assert enough.status == "ok"


@pytest.mark.parametrize(
    "err_code",
    [
        code
        for name in ("ESTALE", "EIO", "EHOSTDOWN", "ENOTCONN", "ENODEV")
        if (code := getattr(errno, name, None)) is not None
    ],
)
def test_stale_or_disconnected_mount_errors_report_unmounted(tmp_path, monkeypatch, err_code):
    """Disconnect errnos during stat must classify as unmounted rather than missing."""
    target = tmp_path / "nas_share"
    real_stat = os.stat

    def failing_stat(path, *args, **kwargs):
        if str(path) == str(target):
            raise OSError(err_code, "Share disconnected", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", failing_stat)
    health = check_storage_health(target)
    assert health.ok is False
    assert health.status == "unmounted"
    assert health.mounted is False
    assert health.writable is False

    with pytest.raises(StorageHealthError) as exc_info:
        preflight_storage(target)
    assert exc_info.value.errno == errno.EIO


def test_write_probe_distinguishes_disconnected_share_from_permission_denied(tmp_path, monkeypatch):
    """Write probe EIO/ESTALE must report unmounted whereas EACCES/EROFS must report unwritable."""

    def raise_io(**_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(tempfile, "TemporaryFile", raise_io)
    io_health = check_storage_health(tmp_path)
    assert io_health.ok is False
    assert io_health.status == "unmounted"
    assert io_health.mounted is False

    def raise_perm(**_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(tempfile, "TemporaryFile", raise_perm)
    perm_health = check_storage_health(tmp_path)
    assert perm_health.ok is False
    assert perm_health.status == "unwritable"
    assert perm_health.mounted is True
    assert perm_health.writable is False

    with pytest.raises(StorageHealthError) as exc_info:
        preflight_storage(tmp_path)
    assert exc_info.value.errno == errno.EIO


def test_file_path_instead_of_directory_is_rejected_as_unwritable(tmp_path):
    """Pointing a destination at an existing file or beneath a file must fail preflight cleanly."""
    file_path = tmp_path / "not_a_dir"
    file_path.write_text("occupied", encoding="utf-8")

    direct = check_storage_health(file_path)
    assert direct.ok is False
    assert direct.status == "unwritable"

    nested = check_storage_health(file_path / "Movies")
    assert nested.ok is False
    assert nested.status == "unwritable"


def test_expected_mount_catches_root_overlay_fallback_without_false_positives(tmp_path):
    """Explicit expected_mount catches dropped mounts (with spaces) without flagging local dirs."""
    share_root = tmp_path / "nas media"
    share_root.mkdir()
    movies = share_root / "Movies"
    mounts_file = tmp_path / "proc_mounts"

    # Only root filesystem mounted: normal local check still passes, expected_mount fails.
    mounts_file.write_text("/dev/sda1 / ext4 rw,relatime 0 0\n", encoding="utf-8")

    local_health = check_storage_health(movies, mounts_path=mounts_file)
    assert local_health.ok is True
    assert local_health.status == "ok"
    assert local_health.mounted is True

    dropped_health = check_storage_health(
        movies, expected_mount=share_root, mounts_path=mounts_file
    )
    assert dropped_health.ok is False
    assert dropped_health.status == "unmounted"
    assert dropped_health.mounted is False

    # Autofs placeholder without a backing mount must also fail expected_mount.
    escaped_root = str(share_root).replace(" ", r"\040")
    mounts_file.write_text(
        f"/dev/sda1 / ext4 rw,relatime 0 0\nauto.nas {escaped_root} autofs rw 0 0\n",
        encoding="utf-8",
    )
    autofs_only = check_storage_health(movies, expected_mount=share_root, mounts_path=mounts_file)
    assert autofs_only.ok is False
    assert autofs_only.status == "unmounted"

    # Once the CIFS share is mounted at expected_mount, health succeeds.
    mounts_file.write_text(
        f"/dev/sda1 / ext4 rw,relatime 0 0\n//nas/media {escaped_root} cifs rw,vers=3.0 0 0\n",
        encoding="utf-8",
    )
    mounted_health = check_storage_health(
        movies, expected_mount=share_root, mounts_path=mounts_file
    )
    assert mounted_health.ok is True
    assert mounted_health.status == "ok"
    assert mounted_health.mounted is True


def test_network_mount_stale_option_and_unreachable_mountpoint_detected(tmp_path, monkeypatch):
    """Unhealthy mount options or stale network mountpoints must fail without expected_mount."""
    share_root = tmp_path / "nfs_share"
    movies = share_root / "Movies"
    movies.mkdir(parents=True)
    mounts_file = tmp_path / "proc_mounts"

    mounts_file.write_text(
        f"/dev/sda1 / ext4 rw 0 0\nnas:/export {share_root} nfs4 rw,stale 0 0\n",
        encoding="utf-8",
    )
    stale_opt = check_storage_health(movies, mounts_path=mounts_file)
    assert stale_opt.ok is False
    assert stale_opt.status == "unmounted"
    assert stale_opt.mounted is False

    mounts_file.write_text(
        f"/dev/sda1 / ext4 rw 0 0\nnas:/export {share_root} nfs4 rw 0 0\n",
        encoding="utf-8",
    )
    real_stat = os.stat

    def stale_mountpoint_stat(path, *args, **kwargs):
        if str(path) == str(share_root):
            raise OSError(errno.ESTALE, "Stale NFS file handle", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stale_mountpoint_stat)
    stale_net = check_storage_health(movies, mounts_path=mounts_file)
    assert stale_net.ok is False
    assert stale_net.status == "unmounted"
    assert "nfs4" in stale_net.message


def test_summarize_destinations_skips_write_probes_and_never_raises(tmp_path, monkeypatch):
    """Destination summary checks must be non-mutating and resilient when one mount is broken."""
    movies = tmp_path / "Movies"
    tv = tmp_path / "TV"
    broken = tmp_path / "BrokenShare"
    movies.mkdir()
    tv.mkdir()

    def forbid_temp_file(*_args, **_kwargs):
        raise AssertionError("summarize_destinations must not create temporary probe files")

    monkeypatch.setattr(tempfile, "TemporaryFile", forbid_temp_file)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: DiskUsage(
            total=100 * GIB,
            used=99 * GIB if str(path) == str(tv) else 10 * GIB,
            free=1 * GIB if str(path) == str(tv) else 90 * GIB,
        ),
    )

    real_stat = os.stat

    def broken_stat(path, *args, **kwargs):
        if str(path) == str(broken):
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", broken_stat)

    summary = summarize_destinations(
        {"movies": movies, "tv": tv, "broken": broken},
        headroom_gb=5.0,
    )
    assert summary["movies"]["ok"] is True
    assert summary["movies"]["status"] == "ok"
    assert summary["tv"]["ok"] is False
    assert summary["tv"]["status"] == "low_space"
    assert summary["broken"]["ok"] is False
    assert summary["broken"]["status"] == "unmounted"
    assert summary["broken"]["mounted"] is False


def test_readonly_mount_reports_unwritable_even_without_write_probe(tmp_path, monkeypatch):
    """Dashboard storage summary (check_writable=False) must flag read-only mounts as unwritable."""
    readonly_dir = tmp_path / "ReadOnlyShare"
    readonly_dir.mkdir()
    mounts_file = tmp_path / "mounts"
    mounts_file.write_text(
        f"//nas/media {readonly_dir} cifs ro,relatime 0 0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: DiskUsage(total=100 * GIB, used=10 * GIB, free=90 * GIB),
    )

    health = check_storage_health(
        readonly_dir,
        headroom_gb=5.0,
        check_writable=False,
        mounts_path=mounts_file,
    )
    assert health.ok is False
    assert health.writable is False
    assert health.mounted is True
    assert health.status == "unwritable"
    assert "read-only" in health.message.lower()

