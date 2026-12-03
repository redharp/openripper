import ctypes
import stat
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openripper import discovery, scsi

INQUIRY = b"\x12\x00\x00\x00\x08\x00"
TEST_UNIT_READY = b"\x00" * 6
# Synthetic vendor CDB for exercising data-out marshaling through the mocked OS.
VENDOR_CDB = b"\xff\x00\x01\x02\x03\x04\x05\x06\x07\x00"


@pytest.fixture
def linux(monkeypatch):
    os_api = SimpleNamespace(
        O_RDWR=2,
        O_RDONLY=0,
        O_NONBLOCK=0x800,
        open=Mock(return_value=17),
        close=Mock(),
        fstat=Mock(return_value=SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=21)),
        major=lambda number: number,
        minor=lambda _: 4,
    )
    read_type = Mock(return_value="5\n")
    ioctl = Mock()
    monkeypatch.setattr(scsi, "os", os_api)
    monkeypatch.setattr(scsi.Path, "read_text", read_type)
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))
    monkeypatch.setattr(sys, "platform", "linux")
    return os_api, ioctl, read_type


def test_linux_returns_short_data_and_raw_command_status(linux):
    os_api, ioctl, _ = linux

    def response(fd, request, header):
        assert (fd, request) == (17, 0x2285)
        assert header.interface_id == ord("S")
        assert header.dxfer_direction == -3
        assert header.dxfer_len == 8
        assert header.timeout == 1200
        assert ctypes.string_at(header.cmdp, header.cmd_len) == INQUIRY
        ctypes.memmove(header.dxferp, b"abcXXXXX", 8)
        ctypes.memmove(header.sbp, b"\x72\x05\x24\x00", 4)
        header.resid = 5
        header.sb_len_wr = 4
        header.status = 2
        header.host_status = 3
        header.driver_status = 8

    ioctl.side_effect = response
    with scsi.open_scsi_device("/dev/sg4") as drive:
        ioctl.assert_not_called()
        result = drive.execute(INQUIRY, read_length=8, timeout_ms=1200)

    os_api.open.assert_called_once_with("/dev/sg4", 0x800)
    os_api.close.assert_called_once_with(17)
    assert result.data == b"abc"
    assert result.sense == b"\x72\x05\x24\x00"
    assert result.status == 2
    assert result.residual == 5
    assert result.host_status == 3
    assert result.driver_status == 8
    with pytest.raises(ValueError, match="session is closed"):
        drive.execute(TEST_UNIT_READY)


def test_linux_guards_writes_and_preserves_binary_payload_and_send_count(linux):
    os_api, ioctl, _ = linux
    payload = b"\x00\xaa\x00\xbb"
    with scsi.open_scsi_device("/dev/sr0") as drive:
        with pytest.raises(PermissionError):
            drive.execute(VENDOR_CDB, data_out=payload)
        with pytest.raises(PermissionError):
            drive.execute(VENDOR_CDB)
        with pytest.raises(ValueError, match="both directions"):
            drive.execute(VENDOR_CDB, data_out=payload, read_length=1)
    ioctl.assert_not_called()

    def response(_fd, _request, header):
        assert header.dxfer_direction == -2
        assert header.dxfer_len == 4
        assert ctypes.string_at(header.dxferp, header.dxfer_len) == payload
        assert ctypes.string_at(header.cmdp, header.cmd_len) == VENDOR_CDB
        header.resid = 1

    ioctl.side_effect = response
    with scsi.open_scsi_device("/dev/sr0", writable=True) as drive:
        result = drive.execute(VENDOR_CDB, data_out=payload)
    os_api.open.assert_called_with("/dev/sr0", 0x802)
    assert result.data == b""
    assert result.residual == 1


def test_linux_checks_opened_scsi_node_and_releases_it_on_failure(linux):
    os_api, ioctl, read_type = linux
    read_type.return_value = "0\n"
    with (
        pytest.raises(OSError, match="not an optical drive"),
        scsi.open_scsi_device("/dev/sg99", writable=True),
    ):
        pytest.fail("exposed a non-optical SCSI device")
    os_api.close.assert_called_once_with(17)
    ioctl.assert_not_called()


@pytest.mark.parametrize("serial_failure", [None, "short", "overrun", "scsi_status", "ioctl_error"])
def test_linux_discovery_ignores_failed_or_short_serial_transfers(linux, serial_failure):
    os_api, ioctl, _ = linux
    cdbs = []

    def response(_fd, _request, header):
        cdb = ctypes.string_at(header.cmdp, header.cmd_len)
        cdbs.append(cdb)
        if cdb[2:4] == b"\x00\x00":
            descriptor = b"\x00\x00\x01\x04\x00\x43\x01\x00"
        else:
            if serial_failure == "ioctl_error":
                raise OSError("Device stopped responding")
            descriptor = b"\x01\x08\x01\x08SERIAL01"
            if serial_failure == "scsi_status":
                header.status = 2
        payload = bytes(8) + descriptor
        ctypes.memmove(header.dxferp, payload, len(payload))
        actual_length = len(payload) - 4 if serial_failure == "short" and cdb[2] else len(payload)
        header.resid = header.dxfer_len - actual_length
        if serial_failure == "overrun" and cdb[2]:
            header.resid = -1

    ioctl.side_effect = response
    serial = "" if serial_failure else "SERIAL01"
    assert discovery._linux_mmc_identity("/dev/sr0", "generic model") == ("BD-RE", serial)
    assert cdbs == [
        b"\x46\x02\x00\x00\x00\x00\x00\x00\xff\x00",
        b"\x46\x02\x01\x08\x00\x00\x00\x00\xff\x00",
    ]
    os_api.open.assert_called_once_with("/dev/sr0", 0x800)
    os_api.close.assert_called_once_with(17)


@pytest.fixture
def windows(monkeypatch):
    handle = 0x123456789 if ctypes.sizeof(ctypes.c_void_p) == 8 else 0x12345678
    api = SimpleNamespace(
        GetDriveTypeW=Mock(return_value=5),
        CreateFileW=Mock(return_value=handle),
        DeviceIoControl=Mock(),
        CloseHandle=Mock(),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_, **__: api, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    return api, handle


@pytest.mark.parametrize("kind", ["read", "write", "none"])
def test_windows_spti_passes_handle_data_direction_and_short_transfers(windows, kind):
    api, handle = windows
    data_out = b"\x00\xff\x02\x00" if kind == "write" else b""
    read_size = 8 if kind == "read" else 0
    cdb = {"read": INQUIRY, "write": VENDOR_CDB, "none": TEST_UNIT_READY}[kind]

    def response(actual_handle, code, packet_in, length_in, packet_out, length_out, size_ptr, _):
        assert actual_handle == handle
        assert code == 0x4D004
        assert packet_in is packet_out
        assert length_in == length_out == len(packet_out)
        header = scsi._ScsiPassThrough.from_buffer(packet_in)
        assert header.length == (56 if ctypes.sizeof(ctypes.c_void_p) == 8 else 44)
        assert header.timeout_seconds == 2
        assert bytes(header.cdb[: header.cdb_length]) == cdb
        assert header.data_in == {"write": 0, "read": 1, "none": 2}[kind]
        assert header.transfer_length == (read_size or len(data_out))
        offset = header.data_offset
        if kind == "read":
            assert offset % 512 == 0
            packet_out[offset : offset + 3] = b"abc"
            header.transfer_length = 3
            header.scsi_status = 2
            packet_out[header.sense_offset : header.sense_offset + 4] = b"\x72\x05\x24\x00"
            header.sense_length = 4
            returned = offset + 3
        elif kind == "write":
            assert packet_in[offset : offset + 4] == data_out
            header.transfer_length = 2
            header.sense_length = 0
            returned = header.length
        else:
            assert offset == 0
            header.sense_length = 0
            returned = header.length
        ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = returned
        return 1

    api.DeviceIoControl.side_effect = response
    with scsi.open_scsi_device("d:", writable=kind == "write") as drive:
        api.DeviceIoControl.assert_not_called()
        result = drive.execute(cdb, data_out=data_out, read_length=read_size, timeout_ms=1100)

    api.GetDriveTypeW.assert_called_once_with("D:\\")
    api.CreateFileW.assert_called_once_with(r"\\.\D:", 0xC0000000, 3, None, 3, 0, None)
    assert api.CreateFileW.restype is ctypes.c_void_p
    assert api.DeviceIoControl.argtypes[0] is ctypes.c_void_p
    api.CloseHandle.assert_called_once_with(handle)
    assert result.data == (b"abc" if kind == "read" else b"")
    assert result.sense == (b"\x72\x05\x24\x00" if kind == "read" else b"")
    assert result.residual == {"read": 5, "write": 2, "none": 0}[kind]
    assert result.status == (2 if kind == "read" else 0)


def test_windows_rejects_truncated_result_and_closes_handle(windows):
    api, handle = windows
    api.DeviceIoControl.return_value = 1  # Driver failed to fill returned byte count.
    with (
        pytest.raises(OSError, match="invalid response length"),
        scsi.open_scsi_device("D:") as drive,
    ):
        drive.execute(INQUIRY, read_length=8)
    api.CloseHandle.assert_called_once_with(handle)


@pytest.mark.parametrize("field", ["length", "data_offset", "sense_offset"])
def test_windows_rejects_driver_changes_to_buffer_layout(windows, field):
    api, handle = windows

    def response(_handle, _code, packet, _length, _out, out_size, size_ptr, _):
        header = scsi._ScsiPassThrough.from_buffer(packet)
        setattr(header, field, getattr(header, field) + 1)
        ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = out_size
        return 1

    api.DeviceIoControl.side_effect = response
    with (
        pytest.raises(OSError, match="invalid buffer layout"),
        scsi.open_scsi_device("D:") as drive,
    ):
        drive.execute(INQUIRY, read_length=8)
    api.CloseHandle.assert_called_once_with(handle)
