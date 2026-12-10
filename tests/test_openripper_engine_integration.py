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

from openripper.api import create_app, create_ripper_backend
from openripper.config import Settings
from openripper.db import Database
from openripper.desktop import desktop_settings
from openripper.makemkv import MakeMKVBackend
from openripper.metadata import MetadataMatch
from openripper.ripper import (
    CommandRipperBackend,
    DriveInfo,
    OpenRipperEngineBackend,
    RipperError,
    TitleInfo,
    drive_id,
    has_ambiguous_selection,
)
from openripper.service import RipperService

CODING_HEVC = 0x24
CODING_LPCM = 0x80
PID_VIDEO_HEVC = 0x1011
PID_AUDIO_LPCM = 0x1100
HEVC_VPS = (
    b"\x40\x01\x0c\x01\xff\xff\x01\x60\x00\x00\x03\x00\x90\x00\x00\x03\x00\x00\x03\x00\x3c\x95\x98\x09"
)
HEVC_SPS = (
    b"\x42\x01\x01\x01\x60\x00\x00\x03\x00\x90\x00\x00\x03\x00\x00\x03\x00\x3c\xa0\x0c\x08\x0d"
    b"\x96\x59\x59\xa4\x93\x2b\xc0\x5a\x02\x00\x00\x07\xd2\x00\x00\xbb\x80\x10"
)
HEVC_PPS = b"\x44\x01\xc1\x72\xb4\x62\x40"


def _locate_engine_binary() -> Path | None:
    if configured := os.getenv("OPENRIPPER_ENGINE_BIN", "").strip():
        candidate = Path(configured)
        if candidate.is_file():
            return candidate
    exe_name = "openripper-engine.exe" if os.name == "nt" else "openripper-engine"
    sibling = (
        Path(__file__).resolve().parents[2]
        / "openripper-engine"
        / "target"
        / "release"
        / exe_name
    )
    return sibling if sibling.is_file() else None


ENGINE_BIN = _locate_engine_binary()
requires_engine = pytest.mark.skipif(
    ENGINE_BIN is None,
    reason="compiled openripper-engine binary not found (set OPENRIPPER_ENGINE_BIN)",
)


def _encode_pes_packet(stream_id: int, pts_90khz: int, payload: bytes) -> bytes:
    p = pts_90khz & 0x1_FFFF_FFFF
    pts = bytes(
        [
            0x21 | (((p >> 30) & 0x07) << 1),
            (p >> 22) & 0xFF,
            0x01 | (((p >> 15) & 0x7F) << 1),
            (p >> 7) & 0xFF,
            0x01 | ((p & 0x7F) << 1),
        ]
    )
    pes_body_len = 3 + len(pts) + len(payload)
    return (
        b"\x00\x00\x01"
        + bytes([stream_id])
        + struct.pack(">H", pes_body_len)
        + bytes([0x80, 0x80, 5])
        + pts
        + payload
    )


def _push_bdav_ts_packets(
    out: bytearray,
    pid: int,
    continuity: int,
    arrival_ts: int,
    payload: bytes,
) -> tuple[int, int]:
    offset = 0
    first = True
    while offset < len(payload) or first:
        pkt = bytearray(b"\xff" * 192)
        struct.pack_into(">I", pkt, 0, arrival_ts & 0x3FFF_FFFF)
        arrival_ts = (arrival_ts + 192) & 0xFFFF_FFFF
        pkt[4] = 0x47
        pkt[5] = (0x40 if first else 0x00) | ((pid >> 8) & 0x1F)
        pkt[6] = pid & 0xFF
        remaining = len(payload) - offset
        if remaining >= 184:
            pkt[7] = 0x10 | (continuity & 0x0F)
            pkt[8:192] = payload[offset : offset + 184]
            offset += 184
        else:
            stuff = 184 - remaining
            pkt[7] = 0x30 | (continuity & 0x0F)
            pkt[8] = stuff - 1
            if stuff >= 2:
                pkt[9] = 0x00
            pkt[8 + stuff : 192] = payload[offset:]
            offset = len(payload)
        continuity = (continuity + 1) & 0x0F
        first = False
        out.extend(pkt)
    return continuity, arrival_ts


def _encode_minimal_mpls(
    clip_name: str,
    in_time: int,
    out_time: int,
    video_streams: list[tuple[int, int, bytes]],
    audio_streams: list[tuple[int, int, bytes]],
) -> bytes:
    app_info = struct.pack(">I", 14) + b"\x00" * 14
    playlist_start = 40 + len(app_info)

    stn = bytearray()
    stn.extend(struct.pack(">HBBB", 0, len(video_streams), len(audio_streams), 0))
    stn.extend(b"\x00" * 9)
    for pid, coding_type, lang in video_streams + audio_streams:
        stn.extend(struct.pack(">BBH", 9, 1, pid) + b"\x00" * 6)
        stn.extend(struct.pack(">BBB", 5, coding_type, 0x11) + lang)

    pi = bytearray()
    pi.extend(clip_name.encode("ascii")[:5].ljust(5, b"0"))
    pi.extend(b"M2TS")
    pi.extend(struct.pack(">HBII", 1, 0, in_time, out_time))
    pi.extend(b"\x00" * 8)
    pi.extend(struct.pack(">BBH", 0, 0, 0))
    pi.extend(struct.pack(">H", len(stn)))
    pi.extend(stn)

    pl_body = struct.pack(">HHH", 0, 1, 0) + struct.pack(">H", len(pi)) + bytes(pi)
    playlist_section = struct.pack(">I", len(pl_body)) + pl_body

    mark_start = playlist_start + len(playlist_section)
    mark_body = struct.pack(">HBBHIHI", 1, 0, 1, 0, in_time, 0xFFFF, 0)
    mark_section = struct.pack(">I", len(mark_body)) + mark_body

    header = b"MPLS0200" + struct.pack(">III", playlist_start, mark_start, 0) + b"\x00" * 20
    return header + app_info + playlist_section + mark_section


def _encode_minimal_clpi(stream_pid: int, pts_45khz: int, spn: int) -> bytes:
    clip_info = b"\x00" * 16
    seq_info_start = 40 + len(clip_info)
    prog_info_start = seq_info_start + 8
    cpi_start = prog_info_start + 8

    pts_90k = pts_45khz << 1
    pts_coarse = (pts_90k >> 19) & 0x3FFF
    pts_fine = (pts_90k >> 9) & 0x07FF
    spn_coarse = spn & ~0x1_FFFF
    spn_fine = spn & 0x1_FFFF

    w0 = pts_coarse
    fine_word = (pts_fine << 17) | spn_fine
    pid_ep_table = struct.pack(">IIII", 12, w0, spn_coarse, fine_word)

    packed_48 = (1 << 34) | (1 << 18) | 1
    packed_be = struct.pack(">Q", packed_48)[2:8]
    ep_map = (
        struct.pack(">BBH", 0, 1, stream_pid)
        + packed_be
        + struct.pack(">I", 14)
        + pid_ep_table
    )
    cpi = struct.pack(">IBB", 2 + len(ep_map), 0, 1) + ep_map

    header = (
        b"HDMV0200"
        + struct.pack(">IIIII", seq_info_start, prog_info_start, cpi_start, 0, 0)
        + b"\x00" * 12
    )
    return header + clip_info + struct.pack(">IIII", 4, 0, 4, 0) + cpi


def _write_minimal_unencrypted_bdmv(root: Path) -> int:
    (root / "BDMV" / "PLAYLIST").mkdir(parents=True, exist_ok=True)
    (root / "BDMV" / "CLIPINF").mkdir(parents=True, exist_ok=True)
    (root / "BDMV" / "STREAM").mkdir(parents=True, exist_ok=True)

    m2ts = bytearray()
    video_cc = 0
    audio_cc = 0
    arrival = 0

    idr_au = b"".join(
        b"\x00\x00\x00\x01" + nal
        for nal in (HEVC_VPS, HEVC_SPS, HEVC_PPS, b"\x26\x01\x11\x22\x33")
    )
    trail_au = b"\x00\x00\x00\x01\x02\x01\x44\x55\x66"
    for idx, au in enumerate((idr_au, trail_au)):
        pes = _encode_pes_packet(0xE0, 180_000 + idx * 3_753, au)
        video_cc, arrival = _push_bdav_ts_packets(
            m2ts, PID_VIDEO_HEVC, video_cc, arrival, pes
        )

    # 8 sample frames of 5.1 (6-channel) 16-bit 48 kHz Blu-ray LPCM (big-endian on disc).
    sample_frames = 8
    lpcm_payload = bytearray(struct.pack(">HBB", sample_frames * 6 * 2, (9 << 4) | 1, 1 << 6))
    for frame in range(sample_frames):
        for ch in range(6):
            lpcm_payload.extend(struct.pack(">H", (frame << 4) | (ch + 1)))
    lpcm_pes = _encode_pes_packet(0xBD, 180_000, bytes(lpcm_payload))
    audio_cc, arrival = _push_bdav_ts_packets(
        m2ts, PID_AUDIO_LPCM, audio_cc, arrival, lpcm_pes
    )

    mpls = _encode_minimal_mpls(
        clip_name="00001",
        in_time=90_000,
        out_time=180_000,
        video_streams=[(PID_VIDEO_HEVC, CODING_HEVC, b"und")],
        audio_streams=[(PID_AUDIO_LPCM, CODING_LPCM, b"eng")],
    )
    clpi = _encode_minimal_clpi(PID_VIDEO_HEVC, pts_45khz=90_000, spn=0)

    (root / "BDMV" / "PLAYLIST" / "00100.mpls").write_bytes(mpls)
    (root / "BDMV" / "CLIPINF" / "00001.clpi").write_bytes(clpi)
    (root / "BDMV" / "STREAM" / "00001.m2ts").write_bytes(bytes(m2ts))
    return len(m2ts)


def _make_executable_script(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    if os.name == "nt":
        wrapper = tmp_path / f"{script.stem}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return str(wrapper)
    return str(script)


def _engine_settings(tmp_path: Path, command: str) -> Settings:
    return Settings(
        library_root=tmp_path / "lib",
        movie_root=tmp_path / "lib" / "Movies",
        tv_root=tmp_path / "lib" / "TV",
        database_url=f"sqlite:///{tmp_path / 'openripper.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        ripper_backend="openripper-engine",
        engine_command=command,
        native_discovery=False,
        udev_discovery=False,
        compatibility_check=False,
        poll_interval=999,
    )


@requires_engine
@pytest.mark.asyncio
async def test_engine_drives_and_compatibility_end_to_end(tmp_path, monkeypatch):
    """Real binary drives and compatibility JSON round-trip through CommandRipperBackend."""
    assert ENGINE_BIN is not None
    monkeypatch.setenv("OPENRIPPER_ENGINE_MOCK", "1")
    settings = _engine_settings(tmp_path, str(ENGINE_BIN))
    backend = create_ripper_backend(settings)
    assert isinstance(backend, CommandRipperBackend)
    assert backend.cancel_on_stdin_eof is True

    drives = await backend.list_drives()
    assert len(drives) == 1
    drive = drives[0]
    assert drive.device == "/dev/sr0"
    assert drive.state == "ready"
    assert drive.id == drive_id(drive.disc_index, drive.name, drive.device)

    compat = await backend.compatibility_info("/dev/sr0")
    assert compat.status == "ready"
    assert compat.bd_raw_data_read is True
    assert compat.product


@requires_engine
@pytest.mark.asyncio
async def test_engine_scan_200_titles_exceeds_64kib_without_limit_overrun(tmp_path):
    """Regression: 200-title scan frame (> 64 KiB) must parse cleanly under the 1 MiB limit."""
    assert ENGINE_BIN is not None
    raw = subprocess.run(
        [str(ENGINE_BIN), "scan", "--json", "--device", "/dev/sr0", "--mock-titles", "200"],
        capture_output=True,
        check=True,
    )
    result_lines = [
        line for line in raw.stdout.splitlines() if b'"type":"result"' in line
    ]
    assert len(result_lines) == 1
    assert 65_536 < len(result_lines[0]) <= 1_048_576

    wrapper = _make_executable_script(
        tmp_path,
        "engine-scan-200.py",
        f"""#!{sys.executable}
import subprocess, sys
args = [{str(ENGINE_BIN)!r}, *sys.argv[1:]]
if len(sys.argv) > 1 and sys.argv[1] == "scan":
    args.extend(["--mock-titles", "200"])
raise SystemExit(subprocess.run(args, check=False).returncode)
""",
    )
    settings = _engine_settings(tmp_path, wrapper)
    backend = CommandRipperBackend(wrapper, settings)
    events: list[tuple[float, str]] = []

    async def on_progress(frac: float, phase: str) -> None:
        events.append((frac, phase))

    titles = await backend.scan_disc("/dev/sr0", on_progress)
    assert len(titles) == 200
    assert titles[0].index == 0
    assert titles[-1].index == 199
    assert events


@requires_engine
@pytest.mark.asyncio
async def test_engine_real_bdmv_scan_rip_and_verify_mkv_end_to_end(tmp_path):
    """Real unencrypted BDMV dir -> scan -> rip -> verify-mkv pass & exit-60 failure report."""
    assert ENGINE_BIN is not None
    bdmv_dir = tmp_path / "UNENCRYPTED_DISC"
    m2ts_size = _write_minimal_unencrypted_bdmv(bdmv_dir)
    out_dir = tmp_path / "out"

    settings = _engine_settings(tmp_path, str(ENGINE_BIN))
    backend = create_ripper_backend(settings)
    assert isinstance(backend, CommandRipperBackend)

    compat = await backend.compatibility_info(str(bdmv_dir))
    assert compat.status == "ready"
    assert compat.manufacturer == "LOCAL"

    scan_events: list[tuple[float, str]] = []

    async def on_scan(frac: float, phase: str) -> None:
        scan_events.append((frac, phase))

    titles = await backend.scan_disc(str(bdmv_dir), on_scan)
    assert len(titles) == 1
    assert titles[0].index == 0
    assert titles[0].playlist == "00100.mpls"
    assert titles[0].segment_map == "1"
    assert titles[0].duration_seconds == 2
    assert titles[0].chapters == 1
    assert titles[0].size_bytes == m2ts_size
    assert scan_events

    rip_events: list[tuple[float, str]] = []

    async def on_rip(frac: float, phase: str) -> None:
        rip_events.append((frac, phase))

    mkv_path = await backend.rip_title(str(bdmv_dir), 0, out_dir, on_rip)
    assert mkv_path.is_file()
    assert mkv_path.stat().st_size > 0
    assert mkv_path.parent == out_dir
    assert list(out_dir.glob("*.mkv.partial")) == []
    assert any(frac > 0.0 for frac, _ in rip_events)

    report = await backend.verify_mkv(mkv_path)
    assert report["passed"] is True
    assert report["issues"] == []
    codecs = {track["codec_id"] for track in report["tracks"]}
    assert "V_MPEGH/ISO/HEVC" in codecs
    assert "A_PCM/INT/LIT" in codecs

    # Regression: verify-mkv exits 60 with a valid JSON report on container defects;
    # CommandRipperBackend.verify_mkv must return that report instead of raising RipperError.
    mutated = tmp_path / "mutated-big-endian-lpcm.mkv"
    raw_mkv = mkv_path.read_bytes()
    assert b"A_PCM/INT/LIT" in raw_mkv
    mutated.write_bytes(raw_mkv.replace(b"A_PCM/INT/LIT", b"A_PCM/INT/BIG", 1))
    bad_report = await backend.verify_mkv(mutated)
    assert bad_report["passed"] is False
    issue_codes = {issue["code"] for issue in bad_report["issues"]}
    assert "big_endian_lpcm" in issue_codes

    # Missing file exits 20 without a verification report -> must raise RipperError.
    with pytest.raises(RipperError):
        await backend.verify_mkv(tmp_path / "does-not-exist.mkv")


def test_verify_mkv_timeout_scales_for_uhd_remux_files_and_caps_cleanly(tmp_path):
    """Regression: 84 GB 4K UHD remuxes over SMB exceeded the old fixed 120s verify-mkv timeout."""
    from openripper.ripper import VERIFY_MKV_MAX_TIMEOUT, VERIFY_MKV_TIMEOUT, _verify_mkv_timeout

    small = tmp_path / "small.mkv"
    small.write_bytes(b"\x1a\x45\xdf\xa3")
    assert VERIFY_MKV_TIMEOUT <= _verify_mkv_timeout(small) < VERIFY_MKV_TIMEOUT + 1.0

    uhd = tmp_path / "uhd-84gb.mkv"
    with uhd.open("wb") as fh:
        fh.truncate(84 * 1024 * 1024 * 1024)
    assert _verify_mkv_timeout(uhd) == float(VERIFY_MKV_MAX_TIMEOUT)
    assert _verify_mkv_timeout(tmp_path / "missing.mkv") == float(VERIFY_MKV_TIMEOUT)


@requires_engine
@pytest.mark.asyncio
async def test_engine_cancel_closes_stdin_and_cleans_partial_files(tmp_path):
    """Cancelling an openripper-engine rip closes stdin cleanly and removes .mkv.partial."""
    assert ENGINE_BIN is not None
    marker = tmp_path / "saw-stdin-eof.txt"
    wrapper = _make_executable_script(
        tmp_path,
        "engine-cancel-probe.py",
        f"""#!{sys.executable}
import json, pathlib, subprocess, sys
assert "--cancel-on-stdin-eof" in sys.argv
out = pathlib.Path(sys.argv[sys.argv.index("--output") + 1])
(out / "title_00.mkv.partial").write_bytes(b"staging")
event = {{"v": 1, "type": "progress", "fraction": 0.25, "phase": "Ripping title"}}
print(json.dumps(event), flush=True)
sys.stdin.read()
pathlib.Path({str(marker)!r}).write_text("eof", encoding="utf-8")
res = subprocess.run([{str(ENGINE_BIN)!r}, *sys.argv[1:]], stdin=subprocess.DEVNULL, check=False)
raise SystemExit(res.returncode)
""",
    )
    settings = _engine_settings(tmp_path, wrapper)
    backend = CommandRipperBackend(wrapper, settings)
    started = asyncio.Event()

    async def on_progress(_frac: float, _phase: str) -> None:
        started.set()

    out_dir = tmp_path / "cancel-out"
    task = asyncio.create_task(backend.rip_title("/dev/sr0", 0, out_dir, on_progress))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert marker.read_text(encoding="utf-8") == "eof"
    assert list(out_dir.glob("*.mkv")) == []
    assert list(out_dir.glob("*.mkv.partial")) == []


def test_openripper_engine_config_resolution_and_backend_factory(tmp_path, monkeypatch):
    """Config resolves openripper-engine command priority while preserving makemkv default."""
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(tmp_path / "absent.json"))
    for var in (
        "OPENRIPPER_RIPPER_BACKEND",
        "OPENRIPPER_ENGINE_COMMAND",
        "OPENRIPPER_RIPPER_COMMAND",
        "OPENRIPPER_SIMULATE",
    ):
        monkeypatch.delenv(var, raising=False)

    default_settings = Settings.from_env()
    assert default_settings.ripper_backend == "makemkv"
    assert isinstance(create_ripper_backend(default_settings), MakeMKVBackend)

    monkeypatch.setenv("OPENRIPPER_RIPPER_BACKEND", "openripper-engine")
    env_default = Settings.from_env()
    assert env_default.ripper_backend == "openripper-engine"
    assert env_default.resolved_engine_command() == "openripper-engine"
    backend = create_ripper_backend(env_default)
    assert isinstance(backend, CommandRipperBackend)
    assert backend.command == "openripper-engine"
    assert backend.cancel_on_stdin_eof is True

    monkeypatch.setenv("OPENRIPPER_RIPPER_COMMAND", "/opt/fallback/ripper")
    env_fallback = Settings.from_env()
    assert env_fallback.resolved_engine_command() == "/opt/fallback/ripper"
    assert create_ripper_backend(env_fallback).command == "/opt/fallback/ripper"

    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", "/opt/primary/openripper-engine")
    env_override = Settings.from_env()
    assert env_override.resolved_engine_command() == "/opt/primary/openripper-engine"
    assert create_ripper_backend(env_override).command == "/opt/primary/openripper-engine"

    app_settings = _engine_settings(tmp_path, "/opt/primary/openripper-engine")
    with TestClient(create_app(settings=app_settings)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["backend"] == "openripper-engine"

    with pytest.raises(ValueError, match="OPENRIPPER_RIPPER_COMMAND"):
        Settings(ripper_backend="command", ripper_command="")


def test_has_ambiguous_selection_near_twin_screen_pass_and_boundaries():
    """Near-twin Screen Pass permutations are caught without flagging disjoint TV or cuts."""
    # Near-twin Screen Pass permutation: +2s, +0.4% size, 80% shared segments reordered.
    main = TitleInfo(
        index=0,
        duration_seconds=7200,
        size_bytes=30_000_000_000,
        segment_map="10,20,30,40,50",
    )
    decoy = TitleInfo(
        index=1,
        duration_seconds=7202,
        size_bytes=30_120_000_000,
        segment_map="10,40,20,30,51",
    )
    assert has_ambiguous_selection([main], [main, decoy], media_type="movie")

    # Outside duration tolerance (> 2s) -> not flagged.
    too_far_dur = TitleInfo(
        index=2,
        duration_seconds=7203,
        size_bytes=30_000_000_000,
        segment_map="10,40,20,30,51",
    )
    assert not has_ambiguous_selection([main], [main, too_far_dur], media_type="movie")

    # Outside size tolerance (> 0.5%) -> not flagged.
    too_far_size = TitleInfo(
        index=3,
        duration_seconds=7200,
        size_bytes=30_200_000_000,
        segment_map="10,40,20,30,51",
    )
    assert not has_ambiguous_selection([main], [main, too_far_size], media_type="movie")

    # Below 50% shared segments (2 of 5 = 40%) -> not flagged.
    low_overlap = TitleInfo(
        index=4,
        duration_seconds=7200,
        size_bytes=30_000_000_000,
        segment_map="20,10,60,70,80",
    )
    assert not has_ambiguous_selection([main], [main, low_overlap], media_type="movie")

    # Disjoint TV episodes with identical duration/size -> never flagged.
    ep1 = TitleInfo(index=0, duration_seconds=2700, size_bytes=8_000_000_000, segment_map="1,2,3")
    ep2 = TitleInfo(index=1, duration_seconds=2700, size_bytes=8_000_000_000, segment_map="4,5,6")
    assert not has_ambiguous_selection([ep1, ep2], [ep1, ep2], media_type="tv")

    # Localized title-card swap preserves relative order of shared segments -> never flagged.
    en_cut = TitleInfo(
        index=0, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,20,30"
    )
    fr_cut = TitleInfo(
        index=1, duration_seconds=7200, size_bytes=30_000_000_000, segment_map="10,99,30"
    )
    assert not has_ambiguous_selection([en_cut], [en_cut, fr_cut], media_type="movie")


@pytest.mark.asyncio
async def test_include_extras_does_not_bypass_movie_decoy_ambiguity_review(tmp_path):
    """Regression: include_extras=True must still hold obfuscated movies for review."""
    drive = DriveInfo(
        id="drive-test",
        disc_index=0,
        name="BD-RE TEST",
        device="/dev/sr0",
        disc_name="SCREENPASS_MOVIE",
        state="ready",
    )
    ripped_titles: list[int] = []

    class DecoyBackend:
        async def list_drives(self) -> list[DriveInfo]:
            return [drive]

        async def scan_disc(self, device: str, progress=None) -> list[TitleInfo]:
            return [
                TitleInfo(
                    index=0,
                    name="Feature A",
                    duration_seconds=7200,
                    size_bytes=30_000_000_000,
                    playlist="00800.mpls",
                    segment_map="10,20,30,40,50",
                    chapters=16,
                ),
                TitleInfo(
                    index=1,
                    name="Feature Decoy",
                    duration_seconds=7201,
                    size_bytes=30_050_000_000,
                    playlist="00801.mpls",
                    segment_map="10,40,20,30,51",
                    chapters=16,
                ),
                TitleInfo(
                    index=2,
                    name="Making Of",
                    duration_seconds=600,
                    size_bytes=1_000_000_000,
                    playlist="00900.mpls",
                    segment_map="90",
                    chapters=2,
                ),
            ]

        async def rip_title(self, device, title_index, destination, progress):
            ripped_titles.append(title_index)
            out = destination / f"title_{title_index:02d}.mkv"
            out.write_bytes(b"video")
            return out

        async def eject(self, device: str) -> None:
            return None

        async def compatibility_info(self, device: str, product_hint: str = ""):
            return SimpleNamespace(
                firmware_version="",
                revision="",
                libredrive_status="",
                status="ready",
                message="Ready",
            )

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'openripper.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        poll_interval=999,
        auto_rip=True,
        include_extras=True,
        review_before_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        native_discovery=False,
        artwork_enabled=False,
        verify_video=False,
    )
    database = Database(settings.database_url)
    database.initialize()
    service = RipperService(settings, database, DecoyBackend())

    async def fake_resolve(disc_name, titles=None, *, media_type=None):
        return MetadataMatch(
            media_type="movie",
            title="Screenpass Movie",
            year=2025,
            confidence=0.95,
            source="test",
        )

    service.metadata.resolve = fake_resolve  # type: ignore[method-assign]

    await service.poll_once()
    while service._tasks:
        await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    active = service.overview()["active_jobs"]
    assert len(active) == 1
    job = database.job_detail(active[0]["id"])
    assert job is not None
    assert job["status"] == "needs_review"
    assert "alternate titles" in job["error"]
    assert ripped_titles == []
    # Only the single largest candidate (title 1) stays pre-selected for review;
    # include_extras must not auto-select the decoy or bonus titles before review.
    assert {t["title_index"] for t in job["titles"] if t["selected"]} == {1}


@requires_engine
@pytest.mark.asyncio
async def test_engine_selection_id_binding_stats_keydb_and_stale_selection(tmp_path):
    """Real scan -> rip binds selection_id, forwards stats/keydb, and rejects stale selections."""
    assert ENGINE_BIN is not None
    bdmv_dir = tmp_path / "SELECTION_TEST_DISC"
    m2ts_size = _write_minimal_unencrypted_bdmv(bdmv_dir)
    keydb_file = tmp_path / "KEYDB.cfg"
    keydb_file.write_text("; empty unencrypted test keydb\n", encoding="utf-8")

    settings = _engine_settings(tmp_path, str(ENGINE_BIN))
    settings.keydb_path = str(keydb_file)
    backend = create_ripper_backend(settings)
    assert isinstance(backend, OpenRipperEngineBackend)
    assert backend.supports_drive_init is True

    titles = await backend.scan_disc(str(bdmv_dir))
    assert len(titles) == 1
    selection_id = titles[0].selection_id
    assert len(selection_id) == 64
    assert backend.selection_id_for(str(bdmv_dir), 0) == selection_id
    assert backend.last_scan_disc_name(str(bdmv_dir)) == "SELECTION_TEST_DISC"

    stats_frames: list[dict] = []

    async def on_progress(_frac: float, _phase: str) -> None:
        return None

    async def on_stats(frame: dict) -> None:
        stats_frames.append(frame)

    # Rip with settings.keydb_path + cached selection_id succeeds on unencrypted BDMV.
    out_dir = tmp_path / "rip-out"
    mkv_path = await backend.rip_title(
        str(bdmv_dir),
        0,
        out_dir,
        on_progress,
        on_stats=on_stats,
    )
    assert mkv_path.is_file()
    assert any(
        frame.get("total_bytes") == m2ts_size and frame.get("bytes_done") is not None
        for frame in stats_frames
    )

    # Mutate playlist after scan -> selection_id must trigger structured stale_selection error.
    playlist = bdmv_dir / "BDMV" / "PLAYLIST" / "00100.mpls"
    playlist.write_bytes(playlist.read_bytes() + b"\x00")
    with pytest.raises(RipperError) as exc_info:
        await backend.rip_title(
            str(bdmv_dir),
            0,
            tmp_path / "stale-out",
            on_progress,
            expected_selection=selection_id,
        )
    assert exc_info.value.code == "stale_selection"

    # Compatibility fallback on a non-optical path surfaces the engine error, not MakeMKV.
    missing_compat = await backend.compatibility_info(str(tmp_path / "no-such-device"), "BD-RE")
    assert missing_compat.status == "unknown"
    assert missing_compat.product == "BD-RE"
    assert "makemkv" not in missing_compat.message.casefold()


@pytest.mark.asyncio
async def test_engine_adapter_contract_stats_phases_drive_init_and_compat_fallback(tmp_path):
    """OpenRipperEngineBackend handles transfer telemetry, drive init, key check & compat."""
    import json

    args_log = tmp_path / "argv-log.jsonl"
    fake_cli = _make_executable_script(
        tmp_path,
        "fake-engine.py",
        f"""#!{sys.executable}
import json, pathlib, sys
argv = sys.argv[1:]
with open({str(args_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")
cmd = argv[0]
dev = argv[argv.index("--device") + 1] if "--device" in argv else ""
if cmd == "compatibility":
    print("no BDMV directory on raw optical device", file=sys.stderr)
    raise SystemExit(20)
if cmd == "check-drive-init":
    print(json.dumps({{"v": 1, "type": "scsi_intent", "opcode": 18}}), flush=True)
    if dev == "/dev/sr-compat":
        print(json.dumps({{
            "v": 1, "type": "result", "model": "BW-16D1HT", "firmware": "3.10",
            "record_number": 42, "outcome": "compatible",
        }}), flush=True)
        raise SystemExit(0)
    if dev == "/dev/sr-active":
        print(json.dumps({{
            "v": 1, "type": "result", "model": "BDR-S13U", "firmware": "1.03",
            "record_number": 77, "outcome": "already_active",
        }}), flush=True)
        raise SystemExit(0)
    if dev == "/dev/sr-unsupported":
        print(json.dumps({{
            "v": 1, "type": "error", "code": "unsupported_drive_firmware",
            "message": "Drive firmware is not in the bundled profile table",
        }}), flush=True)
        raise SystemExit(20)
    print(json.dumps({{
        "v": 1, "type": "error", "code": "device_access_denied",
        "message": "Permission denied opening /dev/sr-denied",
    }}), flush=True)
    raise SystemExit(12)
if cmd == "init-drive":
    print(json.dumps({{"v": 1, "type": "scsi_command", "opcode": 18}}), flush=True)
    print(json.dumps({{
        "v": 1, "type": "result", "model": "BDR-S13U", "firmware": "1.03",
        "record_number": 77, "outcome": "activated", "payload_submitted": True,
        "runtime_status_verified": True, "read_setup_completed": "--prepare-read" in argv,
    }}), flush=True)
    raise SystemExit(0)
if cmd == "check-keys":
    print(json.dumps({{
        "v": 1, "type": "result", "source": "keydb" if "--keydb" in argv else "makemkv_hk_cache",
        "protected_sample_verified": True,
    }}), flush=True)
    raise SystemExit(0)
if cmd == "rip":
    out = pathlib.Path(argv[argv.index("--output") + 1])
    out.mkdir(parents=True, exist_ok=True)
    target = out / "title_00.mkv"
    target.write_bytes(b"mkv")
    print(json.dumps({{
        "v": 1, "type": "progress", "fraction": 0.0, "phase": "Preparing optical drive",
        "bytes_done": 0, "total_bytes": 1000, "bytes_per_sec": 0, "eta_seconds": 10,
    }}), flush=True)
    print(json.dumps({{
        "v": 1, "type": "progress", "fraction": 0.5, "phase": "Reading, decrypting & muxing",
        "bytes_done": 500, "total_bytes": 1000, "bytes_per_sec": 250, "eta_seconds": 2,
    }}), flush=True)
    print(json.dumps({{"v": 1, "type": "result", "path": str(target)}}), flush=True)
    raise SystemExit(0)
raise SystemExit(2)
""",
    )
    backend = OpenRipperEngineBackend(fake_cli, _engine_settings(tmp_path, fake_cli))

    compat_supported = await backend.compatibility_info("/dev/sr-compat", "FallbackModel")
    assert compat_supported.status == "ready"
    assert compat_supported.product == "BW-16D1HT"
    assert compat_supported.firmware_version == "3.10"
    assert compat_supported.libredrive_status == "Supported (bundled payload)"
    assert compat_supported.bd_raw_data_read is True

    compat_active = await backend.compatibility_info("/dev/sr-active")
    assert compat_active.status == "ready"
    assert compat_active.libredrive_status == "Active"

    compat_unsupported = await backend.compatibility_info("/dev/sr-unsupported", "BDR-212U")
    assert compat_unsupported.status == "needs_firmware"
    assert compat_unsupported.product == "BDR-212U"
    assert "bundled profile" in compat_unsupported.message

    compat_denied = await backend.compatibility_info("/dev/sr-denied", "BD-RE")
    assert compat_denied.status == "unknown"
    assert "Permission denied" in compat_denied.message
    assert "makemkv" not in compat_denied.message.casefold()

    sdf = tmp_path / "sdf.bin"
    sdf.write_bytes(b"sdf")
    init_res = await backend.init_drive("/dev/sr-active", prepare_read=True, sdf_path=sdf)
    assert init_res["outcome"] == "activated"
    assert init_res["read_setup_completed"] is True

    keydb = tmp_path / "KEYDB.cfg"
    keydb.write_text("", encoding="utf-8")
    hk = tmp_path / "_private_data.tar"
    hk.write_bytes(b"")
    keydb_res = await backend.check_keys("/mnt/disc", "BDMV/STREAM/00001.m2ts", keydb=keydb)
    assert keydb_res["source"] == "keydb"
    hk_res = await backend.check_keys("/mnt/disc", "BDMV/STREAM/00001.m2ts", hk_cache=hk)
    assert hk_res["source"] == "makemkv_hk_cache"
    with pytest.raises(ValueError):
        await backend.check_keys("/mnt/disc", "BDMV/STREAM/00001.m2ts")
    with pytest.raises(ValueError):
        await backend.check_keys("/mnt/disc", "BDMV/STREAM/00001.m2ts", keydb=keydb, hk_cache=hk)

    stats_received: list[dict] = []

    async def on_progress(_frac: float, _phase: str) -> None:
        return None

    async def on_stats(stats: dict) -> None:
        stats_received.append(stats)

    digest = "a" * 64
    ripped = await backend.rip_title(
        "/dev/sr-active",
        0,
        tmp_path / "out",
        on_progress,
        expected_selection=digest,
        keydb_path=str(keydb),
        on_stats=on_stats,
    )
    assert ripped.is_file()
    assert len(stats_received) == 2
    assert stats_received[1] == {
        "fraction": 0.5,
        "phase": "Reading, decrypting & muxing",
        "bytes_done": 500,
        "total_bytes": 1000,
        "bytes_per_sec": 250,
        "eta_seconds": 2,
    }

    logged = [json.loads(line) for line in args_log.read_text(encoding="utf-8").splitlines()]
    init_argv = next(argv for argv in logged if argv[0] == "init-drive")
    assert "--prepare-read" in init_argv
    assert "--sdf" in init_argv
    assert "--cancel-on-stdin-eof" in init_argv
    rip_argv = next(argv for argv in logged if argv[0] == "rip")
    assert "--keydb" in rip_argv and str(keydb) in rip_argv
    assert "--expected-selection" in rip_argv and digest in rip_argv


def test_config_env_precedence_over_saved_preferences_and_desktop_discovery(tmp_path, monkeypatch):
    """Explicit env vars override stale saved prefs; desktop auto-discovers engine binary."""
    import json

    prefs = tmp_path / "prefs.json"
    saved_keydb = tmp_path / "saved.cfg"
    saved_keydb.write_text("", encoding="utf-8")
    prefs.write_text(
        json.dumps(
            {
                "ripper_backend": "openripper-engine",
                "engine_command": "/saved/openripper-engine",
                "keydb_path": str(saved_keydb),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(prefs))
    for var in (
        "OPENRIPPER_RIPPER_BACKEND",
        "OPENRIPPER_ENGINE_COMMAND",
        "OPENRIPPER_RIPPER_COMMAND",
        "OPENRIPPER_KEYDB",
    ):
        monkeypatch.delenv(var, raising=False)

    from_prefs = Settings.from_env()
    assert from_prefs.ripper_backend == "openripper-engine"
    assert from_prefs.engine_command == "/saved/openripper-engine"
    assert from_prefs.keydb_path == str(saved_keydb)

    # Explicit env vars must not be clobbered by stale preferences.json values.
    env_keydb = tmp_path / "env.cfg"
    env_keydb.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENRIPPER_RIPPER_BACKEND", "makemkv")
    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", "/env/openripper-engine")
    monkeypatch.setenv("OPENRIPPER_KEYDB", str(env_keydb))
    from_env = Settings.from_env()
    assert from_env.ripper_backend == "makemkv"
    assert from_env.engine_command == "/env/openripper-engine"
    assert from_env.keydb_path == str(env_keydb)

    # Desktop auto-discovery finds openripper-engine on PATH without changing default backend.
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()
    exe_name = "openripper-engine.exe" if os.name == "nt" else "openripper-engine"
    discovered = fake_bin_dir / exe_name
    discovered.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    discovered.chmod(discovered.stat().st_mode | stat.S_IXUSR)

    for var in (
        "OPENRIPPER_PREFERENCES_PATH",
        "OPENRIPPER_RIPPER_BACKEND",
        "OPENRIPPER_ENGINE_COMMAND",
        "OPENRIPPER_RIPPER_COMMAND",
        "OPENRIPPER_KEYDB",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(fake_bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    desk = desktop_settings(tmp_path / "desk-data")
    assert desk.ripper_backend == "makemkv"
    assert Path(desk.engine_command) == discovered

    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", "/explicit/engine")
    desk_explicit = desktop_settings(tmp_path / "desk-explicit")
    assert desk_explicit.engine_command == "/explicit/engine"


def test_api_live_backend_switch_capabilities_healthz_and_drive_init(tmp_path):
    """PUT /api/settings hot-swaps backend & compat cache; capabilities/healthz/init work."""
    fake_engine = _make_executable_script(tmp_path, "openripper-engine", "#!/bin/sh\nexit 0\n")
    keydb = tmp_path / "KEYDB.cfg"
    keydb.write_text("; test\n", encoding="utf-8")

    settings = Settings(
        library_root=tmp_path / "lib",
        movie_root=tmp_path / "lib" / "Movies",
        tv_root=tmp_path / "lib" / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        ripper_backend="makemkv",
        native_discovery=False,
        udev_discovery=False,
        compatibility_check=False,
        poll_interval=999,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        assert isinstance(app.state.service.backend, MakeMKVBackend)
        app.state.service._compatibility_checked.add("drive-1")

        cap_before = client.get("/api/capabilities").json()
        assert cap_before["ripper_backend"] == "makemkv"
        assert cap_before["drive_init_supported"] is False
        assert cap_before["verify_mkv_supported"] is False
        assert client.get("/healthz").json()["discovery"] == "makemkv-polling"

        base_payload = {
            "library_root": str(tmp_path / "lib"),
            "auto_rip": True,
            "eject_on_success": True,
            "output_mode": "library",
            "rip_mode": "smart",
        }

        # Invalid keydb_path (relative or missing) and command backend without command -> 422.
        rel_resp = client.put(
            "/api/settings",
            json={**base_payload, "keydb_path": "relative/KEYDB.cfg"},
        )
        assert rel_resp.status_code == 422
        missing_resp = client.put(
            "/api/settings",
            json={**base_payload, "keydb_path": str(tmp_path / "missing.cfg")},
        )
        assert missing_resp.status_code == 422
        cmd_resp = client.put(
            "/api/settings",
            json={**base_payload, "ripper_backend": "command"},
        )
        assert cmd_resp.status_code == 422

        # Hot-swap to openripper-engine with explicit executable and KEYDB.cfg.
        resp = client.put(
            "/api/settings",
            json={
                **base_payload,
                "ripper_backend": "openripper-engine",
                "engine_command": f"  {fake_engine}  ",
                "keydb_path": str(keydb),
            },
        )
        assert resp.status_code == 200
        saved = resp.json()
        assert saved["ripper_backend"] == "openripper-engine"
        assert saved["engine_command"] == fake_engine
        assert saved["keydb_path"] == str(keydb.resolve())
        assert isinstance(app.state.service.backend, OpenRipperEngineBackend)
        assert app.state.service.backend.command == fake_engine
        assert app.state.service._compatibility_checked == set()

        cap_after = client.get("/api/capabilities").json()
        assert cap_after["ripper_backend"] == "openripper-engine"
        assert cap_after["engine_available"] is True
        assert cap_after["engine_command"] == fake_engine
        assert cap_after["drive_init_supported"] is True
        assert cap_after["verify_mkv_supported"] is True
        assert client.get("/healthz").json()["discovery"] == "openripper-engine-polling"

        # Protected guard: cannot switch ripper_backend while a job is active (409).
        app.state.database.upsert_drive(
            DriveInfo(
                id="drive-1",
                disc_index=0,
                name="BD-RE TEST",
                device="/dev/sr0",
                disc_name="ACTIVE_DISC",
                state="ready",
            ).to_dict()
        )
        app.state.database.create_job(
            {
                "id": "job-active",
                "drive_id": "drive-1",
                "disc_name": "ACTIVE_DISC",
                "fingerprint": "fp-active",
                "status": "ripping",
            }
        )
        busy_resp = client.put(
            "/api/settings",
            json={**base_payload, "ripper_backend": "makemkv"},
        )
        assert busy_resp.status_code == 409

        # POST /api/drives/{drive_id}/init returns 409 when service.init_drive is absent,
        # and delegates cleanly when wired.
        if not hasattr(app.state.service, "init_drive"):
            assert client.post("/api/drives/drive-1/init").status_code == 409

        async def fake_init_drive(drive_id: str, *, prepare_read: bool = False):
            if drive_id == "missing":
                raise KeyError(drive_id)
            if drive_id == "busy":
                raise ValueError("Drive is busy")
            if drive_id == "err":
                raise RipperError("SCSI failure", code="drive_transport_failed")
            return {"drive_id": drive_id, "prepare_read": prepare_read, "outcome": "activated"}

        app.state.service.init_drive = fake_init_drive  # type: ignore[attr-defined]
        ok = client.post("/api/drives/drive-1/init", json={"prepare_read": True})
        assert ok.status_code == 200
        assert ok.json() == {"drive_id": "drive-1", "prepare_read": True, "outcome": "activated"}
        assert client.post("/api/drives/missing/init").status_code == 404
        assert client.post("/api/drives/busy/init").status_code == 409
        assert client.post("/api/drives/err/init").status_code == 503


@requires_engine
@pytest.mark.asyncio
async def test_service_end_to_end_real_engine_binary_scan_rip_verify_and_publish(tmp_path):
    """Full RipperService -> OpenRipperEngineBackend -> real Rust binary scan/rip/verify-mkv."""
    assert ENGINE_BIN is not None
    bdmv_dir = tmp_path / "REAL_ENGINE_DISC"
    _write_minimal_unencrypted_bdmv(bdmv_dir)
    argv_log = tmp_path / "rip-argv.txt"
    wrapper = _make_executable_script(
        tmp_path,
        "real-engine-service-wrapper.py",
        f"""#!{sys.executable}
import json, pathlib, subprocess, sys
if len(sys.argv) > 1 and sys.argv[1] == "drives":
    print(json.dumps({{"drives": [{{
        "id": "drive-real-bdmv",
        "disc_index": 0,
        "name": "BD-RE LOCAL ENGINE",
        "device": {str(bdmv_dir)!r},
        "disc_name": "REAL_ENGINE_DISC",
        "state": "ready",
        "status_text": "Disc ready",
    }}]}}))
    raise SystemExit(0)
if len(sys.argv) > 1 and sys.argv[1] == "rip":
    pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
res = subprocess.run([{str(ENGINE_BIN)!r}, *sys.argv[1:]], check=False)
raise SystemExit(res.returncode)
""",
    )
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'openripper.db'}",
        preferences_path=tmp_path / "config" / "openripper.json",
        ripper_backend="openripper-engine",
        engine_command=wrapper,
        output_mode="disc",
        min_title_seconds=1,
        auto_rip=True,
        eject_on_success=False,
        native_discovery=False,
        udev_discovery=False,
        compatibility_check=False,
        artwork_enabled=False,
        verify_video=True,
        ffmpeg_bin="__nonexistent_ffmpeg_for_native_verify_test__",
        poll_interval=999,
    )
    database = Database(settings.database_url)
    database.initialize()
    backend = create_ripper_backend(settings)
    assert isinstance(backend, OpenRipperEngineBackend)
    service = RipperService(settings, database, backend)

    await service.poll_once()
    while service._tasks:
        await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    jobs = database.fetchall("SELECT id, status, final_path, error FROM jobs")
    assert len(jobs) == 1
    job = database.job_detail(jobs[0]["id"])
    assert job is not None
    assert job["status"] == "complete", f"unexpected status/error: {job['status']} {job['error']}"
    assert job["final_path"]
    published = list(Path(job["final_path"]).glob("*.mkv"))
    assert len(published) == 1
    assert published[0].stat().st_size > 0

    events = job["events"]
    assert any(event["message"] == "MKV structure verified" for event in events)
    evidence_event = next(event for event in events if event["message"] == "Title scan evidence")
    selection_id = evidence_event["details"]["titles"]["0"]["selection_id"]
    assert len(selection_id) == 64

    import json as _json

    rip_argv = _json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--expected-selection" in rip_argv
    assert rip_argv[rip_argv.index("--expected-selection") + 1] == selection_id

