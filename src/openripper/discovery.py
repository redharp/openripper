from __future__ import annotations

import asyncio
import ctypes
import os
import re
import struct
import subprocess
import sys
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import suppress
from pathlib import Path

from .ripper import DriveInfo, drive_id

SG_IO = 0x2285
SG_DXFER_FROM_DEV = -3
MMC_GET_CONFIGURATION = 0x46
MMC_FEATURE_PROFILE_LIST = 0x0000
MMC_FEATURE_DRIVE_SERIAL = 0x0108

# Highest-capability optical profile first so names match standard BD-RE/DVD labels.
_PROFILE_PREFIXES: tuple[tuple[int, str], ...] = (
    (0x0043, "BD-RE"),
    (0x0042, "BD-R"),
    (0x0041, "BD-R"),
    (0x0040, "BD-ROM"),
    (0x002B, "DVD+R-DL"),
    (0x001B, "DVD+R"),
    (0x0011, "DVD-R"),
    (0x0010, "DVD-ROM"),
    (0x0008, "CD-ROM"),
)

# Cache static drive identity per (device, vendor, model, rev) so polling never sends
# SG_IO ioctls to a drive that is actively scanning or ripping.
_LINUX_DRIVE_IDENTITY_CACHE: dict[tuple[str, str, str, str], tuple[str, str]] = {}


def parse_blkid_label(output: str) -> str:
    match = re.search(r'\bLABEL="([^"]+)"', output)
    return match.group(1).strip() if match else ""


# DriveInfo answers from the volume manager; Win32_CDROMDrive can stall while
# MakeMKV holds the drive.
WINDOWS_MEDIA_QUERY = (
    "[System.IO.DriveInfo]::GetDrives() | "
    "Where-Object { $_.DriveType -eq 'CDRom' -and $_.IsReady } | "
    "ForEach-Object { $_.Name.Substring(0, 2) + '|' + $_.VolumeLabel }"
)


def parse_windows_media(output: str) -> dict[str, str]:
    """Parse `F:|LABEL` lines; a loaded disc without a label still counts."""
    labels: dict[str, str] = {}
    for line in output.splitlines():
        drive, _, label = line.strip().partition("|")
        if re.fullmatch(r"[A-Za-z]:", drive):
            labels[drive.upper()] = label.strip() or f"DISC_{drive[0].upper()}"
    return labels


def windows_media_labels() -> dict[str, str]:
    """Return loaded optical media labels keyed by drive letter, e.g. `F:`."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_MEDIA_QUERY],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A drive that is still spinning up can stall the query; retry next poll.
        return {}
    return parse_windows_media(result.stdout)


def _infer_drive_prefix(model: str) -> str:
    upper = model.upper()
    if any(token in upper for token in ("BD-RE", "BD-RW", "BDR-")):
        return "BD-RE"
    if "BD-R" in upper:
        return "BD-R"
    if "BD-ROM" in upper or "BLU-RAY" in upper:
        return "BD-ROM"
    return "DVD-ROM"


def _parse_mmc_serial(payload: bytes) -> str:
    if len(payload) < 12:
        return ""
    feature, _flags, additional_length = struct.unpack(">HBB", payload[8:12])
    if feature != MMC_FEATURE_DRIVE_SERIAL or additional_length <= 0:
        return ""
    end = min(len(payload), 12 + additional_length)
    raw = payload[12:end].decode("ascii", errors="ignore").strip()
    return raw if raw and raw.isprintable() else ""


def _parse_mmc_profile_prefix(payload: bytes) -> str:
    if len(payload) < 12:
        return ""
    feature, _flags, additional_length = struct.unpack(">HBB", payload[8:12])
    if feature != MMC_FEATURE_PROFILE_LIST or additional_length <= 0:
        return ""
    end = min(len(payload), 12 + additional_length)
    profiles: set[int] = set()
    for offset in range(12, end - 3, 4):
        profiles.add(struct.unpack(">H", payload[offset : offset + 2])[0])
    for code, label in _PROFILE_PREFIXES:
        if code in profiles:
            return label
    return ""


class _SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


def _linux_mmc_get_configuration(fd: int, feature: int) -> bytes:
    import fcntl

    cdb = (ctypes.c_ubyte * 10)(
        MMC_GET_CONFIGURATION,
        0x02,  # RT=2: return only the requested single feature descriptor
        (feature >> 8) & 0xFF,
        feature & 0xFF,
        0,
        0,
        0,
        0,
        0xFF,
        0,
    )
    buf = (ctypes.c_ubyte * 255)()
    sense = (ctypes.c_ubyte * 32)()
    hdr = _SgIoHdr(
        ord("S"),
        SG_DXFER_FROM_DEV,
        10,
        32,
        0,
        255,
        ctypes.addressof(buf),
        ctypes.addressof(cdb),
        ctypes.addressof(sense),
        3000,
    )
    fcntl.ioctl(fd, SG_IO, hdr)
    if hdr.status != 0 or hdr.host_status != 0 or hdr.driver_status != 0:
        return b""
    return bytes(buf)


def _linux_mmc_identity(device: str, model: str) -> tuple[str, str]:
    """Read standard MMC-5 drive profile prefix and serial number (read-only)."""
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return _infer_drive_prefix(model), ""
    try:
        profile_prefix = ""
        serial = ""
        with suppress(OSError, ImportError):
            profile_prefix = _parse_mmc_profile_prefix(
                _linux_mmc_get_configuration(fd, MMC_FEATURE_PROFILE_LIST)
            )
        with suppress(OSError, ImportError):
            serial = _parse_mmc_serial(
                _linux_mmc_get_configuration(fd, MMC_FEATURE_DRIVE_SERIAL)
            )
        return profile_prefix or _infer_drive_prefix(model), serial
    finally:
        with suppress(OSError):
            os.close(fd)


def format_drive_name(
    *,
    prefix: str = "",
    vendor: str = "",
    model: str = "",
    revision: str = "",
    serial: str = "",
    fallback: str = "",
) -> str:
    parts = [
        part.strip() for part in (prefix, vendor, model, revision, serial) if part and part.strip()
    ]
    return " ".join(parts) if parts else fallback


def _read_sysfs_field(device_dir: Path, field: str) -> str:
    try:
        return (device_dir / field).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _linux_list_drives(
    *,
    dev_root: Path = Path("/dev"),
    sys_block_root: Path = Path("/sys/class/block"),
) -> list[DriveInfo] | None:
    if not sys_block_root.is_dir():
        return None
    # Enumerate /dev/sr* rather than /sys/class/block/sr* so containers only expose
    # optical devices actually passed into the container.
    sr_devices = sorted(
        (path for path in dev_root.glob("sr*") if re.fullmatch(r"sr\d+", path.name)),
        key=lambda path: int(path.name[2:]),
    )
    present_keys: set[tuple[str, str, str, str]] = set()
    drives: list[DriveInfo] = []
    for index, dev_path in enumerate(sr_devices):
        device = str(dev_path)
        sys_device = sys_block_root / dev_path.name / "device"
        vendor = _read_sysfs_field(sys_device, "vendor")
        model = _read_sysfs_field(sys_device, "model")
        revision = _read_sysfs_field(sys_device, "rev")
        cache_key = (device, vendor, model, revision)
        present_keys.add(cache_key)
        cached = _LINUX_DRIVE_IDENTITY_CACHE.get(cache_key)
        if cached is None:
            cached = _linux_mmc_identity(device, model)
            _LINUX_DRIVE_IDENTITY_CACHE[cache_key] = cached
        prefix, serial = cached
        name = format_drive_name(
            prefix=prefix,
            vendor=vendor,
            model=model,
            revision=revision,
            serial=serial,
            fallback=f"Optical drive {index + 1}",
        )
        drives.append(
            DriveInfo(
                id=drive_id(index, name, device),
                disc_index=index,
                name=name,
                device=device,
                disc_name="",
                state="empty",
                status_text="Waiting for a disc",
            )
        )
    for stale_key in list(_LINUX_DRIVE_IDENTITY_CACHE):
        if stale_key not in present_keys:
            _LINUX_DRIVE_IDENTITY_CACHE.pop(stale_key, None)
    return drives


def _parse_storage_device_descriptor(data: bytes) -> tuple[str, str, str, str]:
    """Parse Windows STORAGE_DEVICE_DESCRIPTOR (IOCTL_STORAGE_QUERY_PROPERTY)."""
    if len(data) < 32:
        return "", "", "", ""
    vendor_off, product_off, rev_off, serial_off = struct.unpack_from("<IIII", data, 12)

    def read_cstr(offset: int) -> str:
        if offset <= 0 or offset >= len(data):
            return ""
        end = data.find(b"\x00", offset)
        raw = data[offset:] if end == -1 else data[offset:end]
        return raw.decode("ascii", errors="ignore").strip()

    return (
        read_cstr(vendor_off),
        read_cstr(product_off),
        read_cstr(rev_off),
        read_cstr(serial_off),
    )


def _windows_storage_descriptor(letter: str) -> tuple[str, str, str, str]:
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None:
        return "", "", "", ""
    k32 = kernel32.kernel32
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
    # dwDesiredAccess=0 opens a metadata-only handle that does not stall active rips.
    handle = k32.CreateFileW(
        f"\\\\.\\{letter}",
        0,
        FILE_SHARE_READ_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in (0, INVALID_HANDLE_VALUE):
        return "", "", "", ""
    try:
        # STORAGE_PROPERTY_QUERY: PropertyId=0 (StorageDeviceProperty), QueryType=0
        query = struct.pack("<II4B", 0, 0, 0, 0, 0, 0)
        out_buf = ctypes.create_string_buffer(1024)
        returned = ctypes.c_ulong(0)
        ok = k32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_QUERY_PROPERTY,
            query,
            len(query),
            out_buf,
            len(out_buf),
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value < 32:
            return "", "", "", ""
        return _parse_storage_device_descriptor(out_buf.raw[: returned.value])
    finally:
        k32.CloseHandle(handle)


def _windows_list_drives() -> list[DriveInfo] | None:
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None:
        return None
    k32 = kernel32.kernel32
    DRIVE_CDROM = 5
    buf = ctypes.create_unicode_buffer(512)
    length = k32.GetLogicalDriveStringsW(len(buf), buf)
    if not length:
        return None
    roots = [part for part in buf[:length].split("\x00") if part]
    drives: list[DriveInfo] = []
    for root in roots:
        if k32.GetDriveTypeW(root) != DRIVE_CDROM:
            continue
        letter = root[:2].upper()
        if not re.fullmatch(r"[A-Z]:", letter):
            continue
        index = len(drives)
        vendor, product, rev, serial = _windows_storage_descriptor(letter)
        prefix = _infer_drive_prefix(product) if product else ""
        name = format_drive_name(
            prefix=prefix,
            vendor=vendor,
            model=product,
            revision=rev,
            serial=serial,
            fallback=f"Optical drive {letter}",
        )
        drives.append(
            DriveInfo(
                id=drive_id(index, name, letter),
                disc_index=index,
                name=name,
                device=letter,
                disc_name="",
                state="empty",
                status_text="Waiting for a disc",
            )
        )
    return drives


def native_list_drives() -> list[DriveInfo] | None:
    """Enumerate optical drives via OS APIs without spawning MakeMKV.

    Returns `None` on unsupported platforms so callers can fall back cleanly.
    """
    if os.name == "nt":
        return _windows_list_drives()
    if sys.platform.startswith("linux"):
        return _linux_list_drives()
    return None


def linux_disc_loaded(device: str) -> bool:
    """Ask the drive, not cached block capacity or udev properties, about media."""
    try:
        import fcntl

        descriptor = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except (ImportError, OSError):
        return False
    try:
        # linux/cdrom.h: CDROM_DRIVE_STATUS, CDSL_CURRENT, CDS_DISC_OK.
        # O_NONBLOCK allows querying an empty/open tray without closing it.
        return fcntl.ioctl(descriptor, 0x5326, 0x7FFFFFFF) == 4
    except OSError:
        # Not ready, unsupported ioctls and permission failures are not media.
        return False
    finally:
        with suppress(OSError):
            os.close(descriptor)


def optical_media_labels(
    skip_devices: Collection[str] = (),
    existing_labels: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return loaded optical media labels keyed by device (/dev/sr* or a drive letter)."""
    if os.name == "nt":
        labels = windows_media_labels()
        if skip_devices:
            skip = {device.upper() for device in skip_devices}
            labels = {dev: label for dev, label in labels.items() if dev.upper() not in skip}
        return labels

    skipped = set(skip_devices)
    labels: dict[str, str] = {}
    for device in Path("/dev").glob("sr*"):
        name = str(device)
        if (
            name in skipped
            or not re.fullmatch(r"sr\d+", device.name)
            or not linux_disc_loaded(name)
        ):
            continue
        try:
            result = subprocess.run(
                # Low-level probing bypasses the blkid cache, which may still
                # describe an earlier disc. Udev labels can be stale too.
                ["blkid", "-p", name],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            if linux_disc_loaded(name):
                labels[name] = (existing_labels or {}).get(name) or f"DISC_{device.name}"
            continue
        label = parse_blkid_label(result.stdout) if result.returncode == 0 else ""
        # A user may eject the disc during the label probe. Unlabelled loaded
        # media is valid, but only another positive drive-status check proves it.
        if linux_disc_loaded(name):
            labels[name] = label or f"DISC_{device.name}"
    return labels


async def optical_hotplug_events() -> AsyncIterator[str]:
    """Yield Linux optical-device events; quietly idle on unsupported platforms."""
    if os.name == "nt":
        while True:
            await asyncio.sleep(3600)

    try:
        import pyudev

        context = pyudev.Context()
    except (ImportError, OSError):
        while True:
            await asyncio.sleep(3600)

    monitor = pyudev.Monitor.from_netlink(context)
    monitor.filter_by(subsystem="block")
    monitor.start()
    while True:
        device = await asyncio.to_thread(monitor.poll, 1)
        if device is None:
            await asyncio.sleep(0)
            continue
        name = device.get("DEVNAME", "")
        optical = (
            name.startswith("/dev/sr")
            or device.get("ID_CDROM") == "1"
            or device.get("ID_CDROM_MEDIA") == "1"
        )
        if optical:
            yield f"{device.action or 'change'}:{name}"
