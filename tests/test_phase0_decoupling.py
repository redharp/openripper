from __future__ import annotations

import struct

from openripper import discovery
from openripper.ripper import TitleInfo, has_ambiguous_selection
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
    # Drive-specific output paths on existing installations rely on these IDs.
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


def test_stage_bytes_includes_uvrip_partial_without_counting_unrelated_files(tmp_path):
    (tmp_path / "title_00.mkv").write_bytes(b"1234")
    (tmp_path / "title_01.mkv.partial").write_bytes(b"56789")
    (tmp_path / "poster.jpg").write_bytes(b"000")
    assert stage_bytes(tmp_path) == 9
