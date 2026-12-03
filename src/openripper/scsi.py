"""Synchronous SCSI pass-through for a single optical drive."""

from __future__ import annotations

import ctypes
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_SENSE_LENGTH = 64
_SG_IO = 0x2285
_IOCTL_SCSI_PASS_THROUGH = 0x0004D004
_LINUX_MAX_TRANSFER = 1024 * 1024
_WINDOWS_MAX_TRANSFER = 16 * 1024
_MAX_TIMEOUT_MS = 120_000
_READ_ONLY_CDBS = {
    0x00: 6,  # TEST UNIT READY
    0x03: 6,  # REQUEST SENSE
    0x12: 6,  # INQUIRY
    0x25: 10,  # READ CAPACITY
    0x28: 10,  # READ (10)
    0x46: 10,  # GET CONFIGURATION
    0x51: 10,  # READ DISC INFORMATION
    0xA8: 12,  # READ (12)
    0xAD: 12,  # READ DISC STRUCTURE
}


@dataclass(frozen=True, slots=True)
class ScsiResult:
    data: bytes
    sense: bytes
    status: int
    residual: int
    host_status: int = 0
    driver_status: int = 0


class ScsiDevice:
    def __init__(
        self,
        submit: Callable[[bytes, bytes, int, int], ScsiResult],
        *,
        writable: bool,
        max_transfer: int,
    ) -> None:
        self._submit = submit
        self._writable = writable
        self._max_transfer = max_transfer
        self._closed = False

    def execute(
        self,
        cdb: bytes,
        *,
        data_out: bytes = b"",
        read_length: int = 0,
        timeout_ms: int = 3000,
    ) -> ScsiResult:
        """Send one CDB and return transfer results, including SCSI check condition."""
        if self._closed:
            raise ValueError("SCSI device session is closed")
        if not 1 <= len(cdb) <= 16:
            raise ValueError("SCSI command must contain 1 to 16 bytes")
        if not 0 <= read_length <= self._max_transfer or len(data_out) > self._max_transfer:
            raise ValueError(f"SCSI transfer must be between 0 and {self._max_transfer} bytes")
        if not 1 <= timeout_ms <= _MAX_TIMEOUT_MS:
            raise ValueError(f"SCSI timeout must be between 1 and {_MAX_TIMEOUT_MS} ms")
        if data_out and read_length:
            raise ValueError("SCSI commands cannot transfer data in both directions")
        if not self._writable and (data_out or _READ_ONLY_CDBS.get(cdb[0]) != len(cdb)):
            raise PermissionError("SCSI command requires a writable optical device session")
        return self._submit(cdb, data_out, read_length, timeout_ms)


class _SgIoHeader(ctypes.Structure):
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


def _linux_submit(fd: int, cdb: bytes, data_out: bytes, size_in: int, timeout: int) -> ScsiResult:
    import fcntl

    command = ctypes.create_string_buffer(cdb, len(cdb))
    sense = ctypes.create_string_buffer(_SENSE_LENGTH)
    data = ctypes.create_string_buffer(size_in or len(data_out))
    direction = -1  # SG_DXFER_NONE
    if data_out:
        data.raw = data_out
        direction = -2  # SG_DXFER_TO_DEV
    elif size_in:
        direction = -3  # SG_DXFER_FROM_DEV
    header = _SgIoHeader(
        interface_id=ord("S"),
        dxfer_direction=direction,
        cmd_len=len(command),
        mx_sb_len=len(sense),
        dxfer_len=len(data),
        dxferp=ctypes.addressof(data) if data else None,
        cmdp=ctypes.addressof(command),
        sbp=ctypes.addressof(sense),
        timeout=timeout,
    )
    fcntl.ioctl(fd, _SG_IO, header)
    if header.resid > len(data) or header.sb_len_wr > len(sense):
        raise OSError("SG_IO reported an invalid transfer length")
    received = size_in - max(header.resid, 0) if size_in else 0
    return ScsiResult(
        data=data.raw[:received],
        sense=sense.raw[: header.sb_len_wr],
        status=header.status,
        residual=header.resid,
        host_status=header.host_status,
        driver_status=header.driver_status,
    )


def _linux_check_optical(fd: int) -> None:
    info = os.fstat(fd)
    if stat.S_ISBLK(info.st_mode):
        kind = "block"
    elif stat.S_ISCHR(info.st_mode):
        kind = "char"
    else:
        raise OSError("SCSI device is not a block or character device")
    # Verify the opened node. A container can map a host SCSI device to another name.
    identity = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    device_type = Path("/sys/dev", kind, identity, "device", "type")
    if device_type.read_text(encoding="ascii").strip() != "5":
        raise OSError("SCSI device is not an optical drive")


class _ScsiPassThrough(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint16),
        ("scsi_status", ctypes.c_ubyte),
        ("path_id", ctypes.c_ubyte),
        ("target_id", ctypes.c_ubyte),
        ("lun", ctypes.c_ubyte),
        ("cdb_length", ctypes.c_ubyte),
        ("sense_length", ctypes.c_ubyte),
        ("data_in", ctypes.c_ubyte),
        ("transfer_length", ctypes.c_uint32),
        ("timeout_seconds", ctypes.c_uint32),
        ("data_offset", ctypes.c_size_t),
        ("sense_offset", ctypes.c_uint32),
        ("cdb", ctypes.c_ubyte * 16),
    ]


def _windows_api():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetDriveTypeW.argtypes = (ctypes.c_wchar_p,)
    api.GetDriveTypeW.restype = ctypes.c_uint32
    api.CreateFileW.argtypes = (
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    )
    api.CreateFileW.restype = ctypes.c_void_p
    api.DeviceIoControl.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    )
    api.DeviceIoControl.restype = ctypes.c_int32
    api.CloseHandle.argtypes = (ctypes.c_void_p,)
    api.CloseHandle.restype = ctypes.c_int32
    return api


def _windows_submit(
    api, handle: int, cdb: bytes, data_out: bytes, size_in: int, timeout: int,
) -> ScsiResult:
    size = size_in or len(data_out)
    header_size = ctypes.sizeof(_ScsiPassThrough)
    sense_end = header_size + _SENSE_LENGTH
    # Align the transfer offset independently of the host pointer size.
    data_offset = 4096 if size else 0
    packet_size = data_offset + size if size else sense_end
    packet = ctypes.create_string_buffer(packet_size)
    header = _ScsiPassThrough.from_buffer(packet)
    header.length = header_size
    header.cdb_length = len(cdb)
    header.cdb[: len(cdb)] = cdb
    header.sense_length = _SENSE_LENGTH
    header.sense_offset = header_size
    header.transfer_length = size
    header.timeout_seconds = (timeout + 999) // 1000
    header.data_offset = data_offset
    header.data_in = 1 if size_in else 0 if data_out else 2
    if data_out:
        packet[data_offset : data_offset + size] = data_out

    returned = ctypes.c_uint32()
    if not api.DeviceIoControl(
        handle, _IOCTL_SCSI_PASS_THROUGH, packet, packet_size, packet, packet_size,
        ctypes.byref(returned), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())

    if not header_size <= returned.value <= packet_size:
        raise OSError("SCSI pass-through returned an invalid response length")
    if (
        header.length != header_size
        or header.data_offset != data_offset
        or header.sense_offset != header_size
    ):
        raise OSError("SCSI pass-through returned an invalid buffer layout")
    sense_length = header.sense_length
    transferred = header.transfer_length
    if (
        transferred > size
        or sense_length > _SENSE_LENGTH
        or (sense_length and header_size + sense_length > returned.value)
        or (size_in and transferred and data_offset + transferred > returned.value)
    ):
        raise OSError("SCSI pass-through reported an invalid transfer length")
    return ScsiResult(
        data=packet[data_offset : data_offset + transferred] if size_in else b"",
        sense=packet[header_size : header_size + sense_length],
        status=header.scsi_status,
        residual=size - transferred,
    )


@contextmanager
def _open_linux(device: str, writable: bool) -> Iterator[ScsiDevice]:
    if not re.fullmatch(r"/dev/(?:sr|sg)\d+", device):
        raise ValueError("Expected a Linux optical device path such as /dev/sr0 or /dev/sg0")
    flags = os.O_RDWR if writable else os.O_RDONLY
    fd = os.open(device, flags | os.O_NONBLOCK)
    try:
        _linux_check_optical(fd)
        session = ScsiDevice(
            lambda cdb, data_out, size_in, timeout: _linux_submit(
                fd, cdb, data_out, size_in, timeout,
            ),
            writable=writable,
            max_transfer=_LINUX_MAX_TRANSFER,
        )
        try:
            yield session
        finally:
            session._closed = True
    finally:
        os.close(fd)


@contextmanager
def _open_windows(device: str, writable: bool) -> Iterator[ScsiDevice]:
    if not re.fullmatch(r"[A-Za-z]:", device):
        raise ValueError("Expected a Windows optical drive letter such as D:")
    letter = device.upper()
    api = _windows_api()
    if api.GetDriveTypeW(letter + "\\") != 5:  # DRIVE_CDROM
        raise OSError("SCSI device is not an optical drive")
    # Windows SPTI requires read/write handle access even for data-in CDBs.
    handle = api.CreateFileW(rf"\\.\{letter}", 0xC0000000, 3, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    session = ScsiDevice(
        lambda cdb, data_out, size_in, timeout: _windows_submit(
            api, handle, cdb, data_out, size_in, timeout,
        ),
        writable=writable,
        max_transfer=_WINDOWS_MAX_TRANSFER,
    )
    try:
        yield session
    finally:
        session._closed = True
        api.CloseHandle(handle)


@contextmanager
def open_scsi_device(device: str, *, writable: bool = False) -> Iterator[ScsiDevice]:
    """Open an optical drive for explicit commands for the lifetime of the context."""
    if sys.platform == "win32":
        opener = _open_windows
    elif sys.platform.startswith("linux"):
        opener = _open_linux
    else:
        raise OSError("Optical SCSI pass-through is unavailable on this platform")
    with opener(device, writable) as session:
        yield session
