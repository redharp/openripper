from __future__ import annotations

import asyncio
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openripper import discovery
from openripper.api import create_app
from openripper.compatibility import is_uhd_capable
from openripper.config import Settings
from openripper.makemkv import MakeMKVBackend, MakeMKVError, TitleInfo
from openripper.ripper import CommandRipperBackend, RipperError, has_ambiguous_selection
from openripper.service import stage_bytes


def test_linux_native_discovery_filters_dev_preserves_drive_id_and_caches(tmp_path, monkeypatch):
    dev_root = tmp_path / "dev"
    sys_block = tmp_path / "sys" / "class" / "block"
    dev_root.mkdir(parents=True)
    # Only sr1 exists inside the container; sr2 is host-only in sysfs and must be ignored.
    (dev_root / "sr1").touch()
    for sr, vendor, model, rev in (
        ("sr1", "HL-DT-ST", "BD-RE  WH16NS60 ", "1.03"),
        ("sr2", "PIONEER ", "BD-RW  BDR-XD08U", "1.02"),
    ):
        d = sys_block / sr / "device"
        d.mkdir(parents=True)
        (d / "vendor").write_text(vendor, encoding="utf-8")
        (d / "model").write_text(model, encoding="utf-8")
        (d / "rev").write_text(rev, encoding="utf-8")

    discovery._LINUX_DRIVE_IDENTITY_CACHE.clear()
    calls: list[tuple[str, str]] = []

    def fake_mmc(device: str, model: str) -> tuple[str, str]:
        calls.append((device, model))
        return "BD-RE", "KLSOBDA5910"

    monkeypatch.setattr(discovery, "_linux_mmc_identity", fake_mmc)

    first = discovery._linux_list_drives(dev_root=dev_root, sys_block_root=sys_block)
    assert first is not None
    assert len(first) == 1
    assert first[0].name == "BD-RE HL-DT-ST BD-RE  WH16NS60 1.03 KLSOBDA5910"
    assert first[0].device == str(dev_root / "sr1")
    # Recomputing against /dev/sr1 verifies exact MakeMKV drive_id hash parity.
    assert discovery.drive_id(0, first[0].name, "/dev/sr1") == "drive-f323766d9dd2"
    assert len(calls) == 1

    # Second poll must reuse cached identity without issuing another SG_IO call.
    second = discovery._linux_list_drives(dev_root=dev_root, sys_block_root=sys_block)
    assert second == first
    assert len(calls) == 1

    # Removing the drive evicts the cache entry.
    (dev_root / "sr1").unlink()
    third = discovery._linux_list_drives(dev_root=dev_root, sys_block_root=sys_block)
    assert third == []
    assert discovery._LINUX_DRIVE_IDENTITY_CACHE == {}


def test_mmc_and_windows_descriptor_parsers_handle_valid_and_truncated_buffers():
    serial_bytes = b"KLSOBDA5910 "
    serial_payload = (
        b"\x00" * 8
        + struct.pack(">HBB", discovery.MMC_FEATURE_DRIVE_SERIAL, 0, len(serial_bytes))
        + serial_bytes
    )
    assert discovery._parse_mmc_serial(serial_payload) == "KLSOBDA5910"
    assert discovery._parse_mmc_serial(b"\x00" * 6) == ""

    profile_entries = struct.pack(">HBxHBx", 0x0010, 0, 0x0043, 1)
    profile_payload = (
        b"\x00" * 8
        + struct.pack(">HBB", discovery.MMC_FEATURE_PROFILE_LIST, 0, len(profile_entries))
        + profile_entries
    )
    assert discovery._parse_mmc_profile_prefix(profile_payload) == "BD-RE"
    assert discovery._parse_mmc_profile_prefix(b"\x00" * 4) == ""

    strings = b"PIONEER \x00BD-RW  BDR-XD07U\x001.04\x00RADL000663JP\x00"
    base = 40
    v_off = base
    p_off = v_off + len(b"PIONEER \x00")
    r_off = p_off + len(b"BD-RW  BDR-XD07U\x00")
    s_off = r_off + len(b"1.04\x00")
    header = bytearray(base)
    struct.pack_into("<IIII", header, 12, v_off, p_off, r_off, s_off)
    assert discovery._parse_storage_device_descriptor(bytes(header) + strings) == (
        "PIONEER",
        "BD-RW  BDR-XD07U",
        "1.04",
        "RADL000663JP",
    )
    assert discovery._parse_storage_device_descriptor(b"short") == ("", "", "", "")


@pytest.mark.asyncio
async def test_makemkv_list_drives_prefers_native_and_falls_back_when_disabled(monkeypatch):
    captured: list[tuple[str, ...]] = []

    async def fake_capture(self, *args, **kwargs):
        captured.append(args)
        return 'DRV:0,2,999,0,"BD-RE PIONEER BD-RW BDR-XD07U 1.04","","/dev/sr0"\n'

    monkeypatch.setattr(MakeMKVBackend, "_capture", fake_capture)
    monkeypatch.setattr(
        discovery,
        "native_list_drives",
        lambda: [
            discovery.DriveInfo(
                id="drive-native",
                disc_index=0,
                name="BD-RE PIONEER BD-RW BDR-XD07U 1.04",
                device="/dev/sr0",
                disc_name="",
                state="empty",
                status_text="Waiting for a disc",
            )
        ],
    )

    native_backend = MakeMKVBackend(settings=SimpleNamespace(native_discovery=True))
    drives = await native_backend.list_drives()
    assert [d.id for d in drives] == ["drive-native"]
    assert captured == []

    legacy_backend = MakeMKVBackend(settings=SimpleNamespace(native_discovery=False))
    fallback = await legacy_backend.list_drives()
    assert len(fallback) == 1
    assert captured and captured[0][-1] == "disc:9999"


@pytest.mark.asyncio
async def test_rip_title_aborts_hung_opening_phase_and_cleans_partial(tmp_path, monkeypatch):
    stream = asyncio.StreamReader()
    stream.feed_data(b'PRGT:1005,0,"Opening Blu-ray disc"\n')
    partial = tmp_path / "hung.mkv"

    class HungProcess:
        pid = 99999
        returncode = None
        stdout = stream

        async def wait(self):
            self.returncode = -15
            return -15

    stopped = False

    async def fake_stop_capture(proc, _stream):
        nonlocal stopped
        stopped = True
        proc.returncode = -15

    async def fake_exec(*_args, **_kwargs):
        partial.write_bytes(b"partial")
        return HungProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("openripper.makemkv._stop_capture", fake_stop_capture)

    backend = MakeMKVBackend(
        settings=SimpleNamespace(
            audio_mode="all",
            subtitle_mode="all",
            preferred_languages="eng",
            rip_open_timeout=0.05,
            rip_stall_timeout=5.0,
        )
    )

    async def noop(_frac, _msg):
        return None

    with pytest.raises(MakeMKVError, match="timed out opening disc"):
        await backend.rip_title("/dev/sr0", 0, tmp_path, noop)
    assert stopped
    assert not partial.exists()


def test_resolve_sdf_path_finds_app_data_dir_from_settings_conf(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    makemkv_dir = fake_home / ".MakeMKV"
    data_dir = tmp_path / "custom_data"
    makemkv_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    (makemkv_dir / "settings.conf").write_text(
        f'app_DataDir = "{data_dir}"\n', encoding="utf-8"
    )
    sdf = data_dir / "sdf.bin"
    sdf.write_bytes(b"sdf")
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    backend = MakeMKVBackend(sdf_path=tmp_path / "missing.bin")
    assert backend._resolve_sdf_path() == sdf


def test_has_ambiguous_selection_catches_movie_twins_and_obfuscation_without_false_positives():
    # Regression: 1-element movie selection previously bypassed ambiguous_title_pairs(selected).
    missing_map_a = TitleInfo(index=0, duration_seconds=7200, size_bytes=30_000_000_000)
    missing_map_b = TitleInfo(index=1, duration_seconds=7200, size_bytes=30_000_000_000)
    assert has_ambiguous_selection(
        [missing_map_a], [missing_map_a, missing_map_b], media_type="movie"
    )

    # Reordered identical segments (playlist obfuscation) must trigger review on movies.
    obf_a = TitleInfo(
        index=0, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,20,30"
    )
    obf_b = TitleInfo(
        index=1, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,30,20"
    )
    assert has_ambiguous_selection([obf_a], [obf_a, obf_b], media_type="movie")

    # Distinct segment sets (e.g. localized title cards) must NOT false-positive.
    en_cut = TitleInfo(
        index=0, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,20,30"
    )
    fr_cut = TitleInfo(
        index=1, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,99,30"
    )
    assert not has_ambiguous_selection([en_cut], [en_cut, fr_cut], media_type="movie")

    # Unrelated identical bonus extras must NOT hold the main feature.
    extra_a = TitleInfo(index=2, duration_seconds=300, size_bytes=500_000_000)
    extra_b = TitleInfo(index=3, duration_seconds=300, size_bytes=500_000_000)
    assert not has_ambiguous_selection(
        [en_cut], [en_cut, extra_a, extra_b], media_type="movie"
    )


def test_pioneer_uhd_models_and_partial_stage_bytes(tmp_path):
    for model in ("BDR-XS08U", "BDR-XD06U"):
        assert is_uhd_capable(f"PIONEER BD-RW {model}")

    (tmp_path / "title.mkv").write_bytes(b"1234")
    (tmp_path / "next.mkv.partial").write_bytes(b"56789")
    assert stage_bytes(tmp_path) == 9


@pytest.mark.asyncio
async def test_command_ripper_backend_end_to_end_and_healthz(tmp_path):
    stub = tmp_path / "fake-ripper.py"
    stub.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
cmd = sys.argv[1]
if cmd == "drives":
    print(json.dumps([{{
        "disc_index": 0,
        "name": "BD-RE TEST DRIVE 1.0",
        "device": "/dev/sr0",
        "disc_name": "TEST_MOVIE",
    }}]))
elif cmd == "scan":
    print(json.dumps({{"type": "progress", "fraction": 0.5, "phase": "Reading disc"}}), flush=True)
    print(json.dumps({{"type": "result", "titles": [{{
        "index": 0,
        "name": "Main Feature",
        "duration_seconds": 6000,
        "size_bytes": 1024,
        "chapters": 12,
        "playlist": "00800.mpls",
        "segment_map": "1,2",
    }}]}}), flush=True)
elif cmd == "rip":
    out = pathlib.Path(sys.argv[sys.argv.index("--output") + 1])
    partial = out / "title0.mkv.partial"
    final = out / "title0.mkv"
    partial.write_bytes(b"half")
    print(json.dumps({{"type": "progress", "fraction": 0.5, "phase": "Ripping title"}}), flush=True)
    partial.rename(final)
    print(json.dumps({{"type": "result", "path": str(final)}}), flush=True)
elif cmd == "compatibility":
    print(json.dumps({{"product": "BDR-XD08U", "status": "ready", "message": "Ready"}}))
""",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    if os.name == "nt":
        wrapper = tmp_path / "fake-ripper.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{stub}" %*\r\n', encoding="utf-8")
        command = str(wrapper)
    else:
        command = str(stub)

    settings = Settings(
        library_root=tmp_path / "lib",
        movie_root=tmp_path / "lib" / "Movies",
        tv_root=tmp_path / "lib" / "TV",
        database_url=f"sqlite:///{tmp_path / 'openripper.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        ripper_backend="command",
        ripper_command=command,
        native_discovery=False,
        udev_discovery=False,
    )
    backend = CommandRipperBackend(command, settings)
    drives = await backend.list_drives()
    assert len(drives) == 1 and drives[0].disc_name == "TEST_MOVIE"

    scan_progress: list[tuple[float, str]] = []

    async def on_scan(frac: float, phase: str) -> None:
        scan_progress.append((frac, phase))

    titles = await backend.scan_disc("/dev/sr0", on_scan)
    assert len(titles) == 1 and titles[0].playlist == "00800.mpls"
    assert scan_progress == [(0.5, "Reading disc")]

    rip_progress: list[tuple[float, str]] = []

    async def on_rip(frac: float, phase: str) -> None:
        rip_progress.append((frac, phase))

    out_dir = tmp_path / "stage"
    ripped = await backend.rip_title("/dev/sr0", 0, out_dir, on_rip)
    assert ripped == out_dir / "title0.mkv"
    assert ripped.read_bytes() == b"half"
    assert rip_progress == [(0.5, "Ripping title")]

    compat = await backend.compatibility_info("/dev/sr0")
    assert compat.status == "ready"

    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        body = resp.json()
        assert body["backend"] == "command"
        assert body["discovery"] == "makemkv-polling"

    with pytest.raises(RipperError):
        await CommandRipperBackend(str(tmp_path / "does-not-exist"), settings).scan_disc("/dev/sr0")


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell entrypoint test")
def test_docker_entrypoint_offline_flag(tmp_path):
    entrypoint = Path(__file__).resolve().parent.parent / "docker" / "entrypoint.sh"
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    env = {
        **os.environ,
        "HOME": str(home),
        "OPENRIPPER_MAKEMKV_DATA_DIR": str(data_dir),
        "OPENRIPPER_MAKEMKV_OFFLINE": "true",
    }
    result = subprocess.run(["sh", str(entrypoint), "true"], env=env, check=False)
    assert result.returncode == 0
    conf_path = home / ".MakeMKV" / "settings.conf"
    conf = conf_path.read_text(encoding="utf-8")
    assert f'app_DataDir = "{data_dir}"' in conf
    assert 'app_UpdateEnable = "0"' in conf

    # Unset OPENRIPPER_MAKEMKV_OFFLINE preserves existing app_UpdateEnable.
    env_unset = {k: v for k, v in env.items() if k != "OPENRIPPER_MAKEMKV_OFFLINE"}
    result2 = subprocess.run(["sh", str(entrypoint), "true"], env=env_unset, check=False)
    assert result2.returncode == 0
    assert 'app_UpdateEnable = "0"' in conf_path.read_text(encoding="utf-8")
