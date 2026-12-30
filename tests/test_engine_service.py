from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from openripper.config import Settings
from openripper.db import Database
from openripper.ripper import DriveInfo, RipperError, TitleInfo
from openripper.service import RipperService


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    root = tmp_path / "library"
    overrides.setdefault("output_mode", "disc")
    overrides.setdefault("eject_on_success", False)
    overrides.setdefault("udev_discovery", False)
    overrides.setdefault("compatibility_check", False)
    overrides.setdefault("artwork_enabled", False)
    overrides.setdefault("simulate", False)
    return Settings(
        library_root=root,
        movie_root=root / "Movies",
        tv_root=root / "TV",
        database_url=f"sqlite:///{tmp_path / 'engine_service.db'}",
        preferences_path=tmp_path / "settings.json",
        **overrides,
    )


async def _drain(service: RipperService) -> None:
    while True:
        tasks = [
            *list(service._tasks.values()),
            *list(service._encode_tasks.values()),
        ]
        if not tasks:
            break
        await asyncio.gather(*tasks)


class FakeEngineBackend:
    supports_drive_init = True

    def __init__(
        self,
        *,
        disc_name: str = "ARRIVAL_2016",
        scan_disc_name: str = "",
        titles: list[TitleInfo] | None = None,
        verify_report: dict[str, Any] | None = None,
        init_result: dict[str, Any] | None = None,
        rip_error: Exception | None = None,
    ) -> None:
        self.disc_name = disc_name
        self.scan_disc_name = scan_disc_name
        self.titles = titles if titles is not None else [
            TitleInfo(
                index=0,
                name="MainFeature",
                duration_seconds=6960,
                size_bytes=1_000_000_000,
                chapters=16,
                playlist="00800.mpls",
                segment_map="1,2",
                selection_id="a" * 64,
            )
        ]
        self.verify_report = (
            verify_report
            if verify_report is not None
            else {
                "passed": True,
                "tracks": [{"codec_id": "V_MPEGH/ISO/HEVC"}],
                "issues": [],
            }
        )
        self.init_result = (
            init_result
            if init_result is not None
            else {
                "model": "HL-DT-ST BD-RE WH16NS60",
                "firmware": "1.02",
                "outcome": "activated",
                "payload_submitted": True,
                "runtime_status_verified": True,
                "read_setup_completed": False,
            }
        )
        self.rip_error = rip_error
        self.rip_calls: list[dict[str, Any]] = []
        self.verify_calls: list[Path] = []
        self.init_calls: list[dict[str, Any]] = []

    async def list_drives(self) -> list[DriveInfo]:
        return [
            DriveInfo(
                id="drive-engine-0",
                disc_index=0,
                name="HL-DT-ST BD-RE WH16NS60",
                device="/dev/sr0",
                disc_name=self.disc_name,
                state="ready" if self.disc_name else "empty",
                status_text="Disc ready" if self.disc_name else "Waiting for a disc",
            )
        ]

    def last_scan_disc_name(self, device: str) -> str:
        return self.scan_disc_name if device == "/dev/sr0" else ""

    async def scan_disc(self, device: str, progress: Any = None) -> list[TitleInfo]:
        if progress is not None:
            await progress(0.5, "Scanning playlists")
        return list(self.titles)

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: Any,
        *,
        expected_selection: str | None = None,
        keydb_path: str | None = None,
        on_stats: Any = None,
    ) -> Path:
        self.rip_calls.append(
            {
                "device": device,
                "title_index": title_index,
                "expected_selection": expected_selection,
                "keydb_path": keydb_path,
                "has_on_stats": on_stats is not None,
            }
        )
        if self.rip_error is not None:
            raise self.rip_error
        destination.mkdir(parents=True, exist_ok=True)
        output = destination / f"title_{title_index:02d}.mkv"
        output.write_bytes(b"\x1a\x45\xdf\xa3fake-mkv-payload")
        await progress(1.0, "Finalizing Matroska")
        return output

    async def verify_mkv(self, video: Path) -> dict[str, Any]:
        self.verify_calls.append(video)
        return dict(self.verify_report)

    async def init_drive(self, device: str, *, prepare_read: bool = False) -> dict[str, Any]:
        self.init_calls.append({"device": device, "prepare_read": prepare_read})
        result = dict(self.init_result)
        result["read_setup_completed"] = bool(
            prepare_read or self.init_result.get("read_setup_completed", False)
        )
        return result

    async def eject(self, device: str) -> None:
        return None


@pytest.mark.asyncio
async def test_selection_id_captured_persisted_and_forwarded_with_keydb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selection IDs from scan must persist in evidence and bind rip_title with keydb_path."""
    digest = "0123456789abcdef" * 4
    keydb = tmp_path / "KEYDB.cfg"
    keydb.write_text("; test keydb\n", encoding="utf-8")
    settings = _make_settings(
        tmp_path,
        keydb_path=str(keydb),
        ffmpeg_bin="__nonexistent_ffmpeg__",
    )
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(
        titles=[
            TitleInfo(
                index=2,
                name="MainFeature",
                duration_seconds=7100,
                size_bytes=2048,
                playlist="00800.mpls",
                segment_map="10,11",
                selection_id=digest,
            )
        ]
    )
    service = RipperService(settings, database, backend)  # type: ignore[arg-type]
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    await service.poll_once()
    await _drain(service)

    (job,) = service.overview()["history"]
    assert job["status"] == "complete", job["error"]
    assert len(backend.rip_calls) == 1
    assert backend.rip_calls[0]["expected_selection"] == digest
    assert backend.rip_calls[0]["keydb_path"] == str(keydb)
    assert backend.rip_calls[0]["has_on_stats"] is True

    detail = database.job_detail(job["id"])
    assert detail is not None
    evidence_event = next(
        ev for ev in detail["events"] if ev["message"] == "Title scan evidence"
    )
    assert evidence_event["details"]["titles"]["2"]["selection_id"] == digest
    # Terminal status must release in-memory selection IDs for the finished job.
    assert job["id"] not in service._selection_ids


@pytest.mark.asyncio
async def test_selection_id_reloads_from_db_after_restart_on_duplicate_rerip_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jobs resumed from needs_review (even after restart) must still pass expected_selection."""
    digest = "fedcba9876543210" * 4
    settings = _make_settings(
        tmp_path,
        review_before_rip=True,
        ffmpeg_bin="__nonexistent_ffmpeg__",
    )
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(
        disc_name="DUNE_PART_TWO_2024",
        titles=[
            TitleInfo(
                index=0,
                name="MainFeature",
                duration_seconds=9900,
                size_bytes=4096,
                playlist="00801.mpls",
                segment_map="1,2,3",
                selection_id=digest,
            )
        ],
    )
    service = RipperService(settings, database, backend)  # type: ignore[arg-type]
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    # First pass pauses at review_before_rip.
    await service.poll_once()
    await _drain(service)
    (review_job,) = service.overview()["active_jobs"]
    assert review_job["status"] == "needs_review"
    assert backend.rip_calls == []

    # Approve via update_metadata -> retry_job -> _run_retry -> _rip.
    detail = database.job_detail(review_job["id"])
    assert detail is not None
    selected_ids = [t["id"] for t in detail["titles"] if t["selected"]]
    await service.update_metadata(
        review_job["id"],
        media_type="movie",
        title="Dune Part Two",
        year=2024,
        season=None,
        episode_start=None,
        edition="",
        selected_title_ids=selected_ids,
    )
    await _drain(service)
    assert len(backend.rip_calls) == 1
    assert backend.rip_calls[0]["expected_selection"] == digest

    # Re-insert the same disc with review_before_rip=False so duplicate detection holds it.
    settings.review_before_rip = False
    service._seen_drives.clear()
    await service.poll_once()
    await _drain(service)
    (dup_job,) = service.overview()["active_jobs"]
    assert dup_job["status"] == "needs_review"
    assert service.duplicate_info_for_job(dup_job) is not None

    # Recreate the service to simulate a restart with empty in-memory _selection_ids.
    restarted = RipperService(settings, database, backend)  # type: ignore[arg-type]
    assert dup_job["id"] not in restarted._selection_ids
    # Remove destination folder from first disc rip so second disc completion does not collide.
    first_final = Path(database.job_detail(review_job["id"])["final_path"])
    for child in first_final.iterdir():
        child.unlink()
    first_final.rmdir()

    await restarted.rerip_duplicate_job(dup_job["id"])
    await _drain(restarted)

    assert len(backend.rip_calls) == 2
    assert backend.rip_calls[1]["expected_selection"] == digest
    dup_after = database.job_detail(dup_job["id"])
    assert dup_after is not None and dup_after["status"] == "complete", dup_after


@pytest.mark.asyncio
async def test_last_scan_disc_name_improves_generic_label_without_breaking_drive_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generic OS label uses engine scan disc_name for metadata while keeping job.disc_name."""
    settings = _make_settings(
        tmp_path,
        output_mode="library",
        review_before_rip=True,
        ffmpeg_bin="__nonexistent_ffmpeg__",
    )
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(
        disc_name="BDROM",
        scan_disc_name="Arrival (2016)",
    )
    service = RipperService(settings, database, backend)  # type: ignore[arg-type]
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    await service.poll_once()
    await _drain(service)

    (job,) = service.overview()["active_jobs"]
    assert job["status"] == "needs_review"
    assert job["disc_name"] == "BDROM"
    assert job["title"] == "Arrival"
    assert job["year"] == 2016

    # Drive validation must still succeed because job.disc_name matches drive.disc_name.
    drive = service._validate_drive_ready_for_job(database.job_detail(job["id"]))
    assert drive.disc_name == "BDROM"


@pytest.mark.asyncio
async def test_engine_on_stats_telemetry_not_overwritten_by_transfer_meter_and_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real-time engine stats must drive live telemetry without TransferMeter clobbering them."""
    settings = _make_settings(
        tmp_path,
        rip_mode="all",
        verify_video=False,
    )
    database = Database(settings.database_url)
    database.initialize()

    snapshots: list[dict[str, Any]] = []
    title0 = TitleInfo(
        index=0, name="Title 0", duration_seconds=3600, size_bytes=1_000_000_000, segment_map="1"
    )
    title1 = TitleInfo(
        index=1, name="Title 1", duration_seconds=3600, size_bytes=2_000_000_000, segment_map="2"
    )
    backend = FakeEngineBackend(titles=[title0, title1])

    real_wait = asyncio.wait

    async def fast_wait(fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        if timeout == 2:
            timeout = 0.03
        return await real_wait(fs, timeout=timeout, **kwargs)

    monkeypatch.setattr("openripper.service.asyncio.wait", fast_wait)
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    service = RipperService(settings, database, backend)  # type: ignore[arg-type]

    async def streaming_rip(
        device: str,
        title_index: int,
        destination: Path,
        progress: Any,
        *,
        expected_selection: str | None = None,
        keydb_path: str | None = None,
        on_stats: Any = None,
    ) -> Path:
        assert on_stats is not None
        job_id = next(iter(service._telemetry))
        if title_index == 0:
            await on_stats(
                {
                    "fraction": 0.0,
                    "phase": "Preparing optical drive",
                    "bytes_done": 0,
                    "total_bytes": 1_000_000_000,
                    "bytes_per_sec": None,
                    "eta_seconds": None,
                }
            )
            snapshots.append(("prep", dict(service._telemetry[job_id])))
            await on_stats(
                {
                    "fraction": 0.5,
                    "phase": "Reading, decrypting & muxing",
                    "bytes_done": 500_000_000,
                    "total_bytes": 1_000_000_000,
                    "bytes_per_sec": 42_000_000,
                    "eta_seconds": 12,
                }
            )
            # A late heartbeat must not wind the displayed transfer backward.
            await on_stats({"bytes_done": 490_000_000})
            # Let the polling loop run at least two ticks while no MKV bytes exist on disk.
            await asyncio.sleep(0.09)
            snapshots.append(("t0_after_poll", dict(service._telemetry[job_id])))
            await on_stats(
                {
                    "fraction": 1.0,
                    "phase": "Finalizing Matroska",
                    "bytes_done": 1_000_000_000,
                    "total_bytes": 1_000_000_000,
                    "bytes_per_sec": 40_000_000,
                    "eta_seconds": 0,
                }
            )
        else:
            await on_stats(
                {
                    "fraction": 0.25,
                    "phase": "Reading, decrypting & muxing",
                    "bytes_done": 500_000_000,
                    "total_bytes": 2_000_000_000,
                    "bytes_per_sec": 45_000_000,
                    "eta_seconds": 33,
                }
            )
            snapshots.append(("t1_active", dict(service._telemetry[job_id])))
        destination.mkdir(parents=True, exist_ok=True)
        out = destination / f"title_{title_index:02d}.mkv"
        out.write_bytes(b"small-file")
        await progress(1.0, "Done")
        return out

    monkeypatch.setattr(backend, "rip_title", streaming_rip)

    await service.poll_once()
    await _drain(service)

    by_stage = dict(snapshots)
    assert by_stage["prep"]["phase"] == "opening_title"
    assert by_stage["prep"]["phase_message"] == "Preparing optical drive"

    t0 = by_stage["t0_after_poll"]
    assert "phase" not in t0
    assert t0["phase_message"] == "Reading, decrypting & muxing"
    assert t0["bytes_written"] == 500_000_000
    assert t0["bytes_expected"] == 3_000_000_000
    assert t0["bytes_per_second"] == 42_000_000
    assert t0["eta_seconds"] == 12
    assert isinstance(t0["seconds_since_write"], int)

    t1 = by_stage["t1_active"]
    # Title 1 starts at title 0's 1 GB completed bytes, staying monotonic even though
    # the synthetic file on disk was smaller than source M2TS size.
    assert t1["bytes_written"] == 1_500_000_000
    assert t1["bytes_expected"] == 3_000_000_000
    assert t1["bytes_per_second"] == 45_000_000
    assert t1["eta_seconds"] == 33


@pytest.mark.asyncio
async def test_verify_video_runs_backend_verify_mkv_pass_and_failure_without_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native verify_mkv runs without ffmpeg, logs tracks on pass, and fails rip on defects."""
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    # Passing verification without ffmpeg installed.
    pass_dir = tmp_path / "pass"
    pass_dir.mkdir()
    pass_settings = _make_settings(
        pass_dir,
        verify_video=True,
        ffmpeg_bin="__nonexistent_ffmpeg__",
    )
    pass_db = Database(pass_settings.database_url)
    pass_db.initialize()
    pass_backend = FakeEngineBackend(
        verify_report={
            "passed": True,
            "tracks": [
                {"codec_id": "V_MPEGH/ISO/HEVC"},
                {"codec_id": "A_PCM/INT/LIT"},
            ],
            "issues": [],
        }
    )
    pass_service = RipperService(pass_settings, pass_db, pass_backend)  # type: ignore[arg-type]
    await pass_service.poll_once()
    await _drain(pass_service)

    (ok_job,) = pass_service.overview()["history"]
    assert ok_job["status"] == "complete", ok_job["error"]
    assert len(pass_backend.verify_calls) == 1
    ok_detail = pass_db.job_detail(ok_job["id"])
    assert ok_detail is not None
    verified_event = next(
        ev for ev in ok_detail["events"] if ev["message"] == "MKV structure verified"
    )
    assert verified_event["details"]["tracks"] == 2
    assert verified_event["details"]["codecs"] == ["V_MPEGH/ISO/HEVC", "A_PCM/INT/LIT"]

    # Failing verification must fail the rip with structured error_code="mux_error".
    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    fail_settings = _make_settings(
        fail_dir,
        verify_video=True,
        ffmpeg_bin="__nonexistent_ffmpeg__",
    )
    fail_db = Database(fail_settings.database_url)
    fail_db.initialize()
    fail_backend = FakeEngineBackend(
        verify_report={
            "passed": False,
            "tracks": [],
            "issues": [
                {"code": "big_endian_lpcm", "message": "LPCM must be little-endian"},
            ],
        }
    )
    fail_service = RipperService(fail_settings, fail_db, fail_backend)  # type: ignore[arg-type]
    await fail_service.poll_once()
    await _drain(fail_service)

    (bad_job,) = fail_service.overview()["history"]
    assert bad_job["status"] == "failed"
    assert "MKV verification failed" in bad_job["error"]
    assert "big_endian_lpcm: LPCM must be little-endian" in bad_job["error"]
    bad_detail = fail_db.job_detail(bad_job["id"])
    assert bad_detail is not None
    error_event = next(ev for ev in bad_detail["events"] if ev["level"] == "error")
    assert error_event["details"]["error_code"] == "mux_error"


@pytest.mark.asyncio
async def test_init_drive_updates_db_logs_event_and_enforces_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """service.init_drive updates drive state, logs an event, and enforces guards."""
    settings = _make_settings(tmp_path)
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(disc_name="")
    service = RipperService(settings, database, backend)  # type: ignore[arg-type]
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})

    await service.poll_once()

    # Unknown drive -> KeyError.
    with pytest.raises(KeyError):
        await service.init_drive("drive-missing")

    # Happy path with prepare_read=True.
    payload = await service.init_drive("drive-engine-0", prepare_read=True)
    assert backend.init_calls == [{"device": "/dev/sr0", "prepare_read": True}]
    assert payload["drive"]["firmware_version"] == "1.02"
    assert payload["drive"]["libredrive_status"] == "Active"
    assert payload["drive"]["uhd_status"] == "ready"
    assert "read setup completed" in payload["drive"]["firmware_message"].lower()
    assert payload["result"]["outcome"] == "activated"

    event_row = database.fetchone(
        "SELECT message, details FROM events "
        "WHERE message='Optical drive initialized' ORDER BY id DESC LIMIT 1"
    )
    assert event_row is not None
    event_details = (
        json.loads(event_row["details"])
        if isinstance(event_row["details"], str)
        else event_row["details"]
    )
    assert event_details["drive_id"] == "drive-engine-0"
    assert event_details["outcome"] == "activated"
    assert event_details["payload_submitted"] is True
    assert event_details["read_setup_completed"] is True

    # Compatible-only outcome maps to Supported rather than Active.
    backend.init_result = {
        "model": "HL-DT-ST BD-RE WH16NS60",
        "firmware": "1.02",
        "outcome": "compatible",
        "payload_submitted": False,
        "runtime_status_verified": False,
        "read_setup_completed": False,
    }
    compat_payload = await service.init_drive("drive-engine-0", prepare_read=False)
    assert compat_payload["drive"]["libredrive_status"] == "Supported"
    assert compat_payload["drive"]["uhd_status"] == "ready"

    # Active ingest job blocks drive initialization.
    database.create_job(
        {
            "id": "job-busy",
            "drive_id": "drive-engine-0",
            "disc_name": "BUSY_DISC",
            "fingerprint": "fp-busy",
            "status": "ripping",
        }
    )
    with pytest.raises(ValueError, match="active ingest job"):
        await service.init_drive("drive-engine-0")

    database.update_job("job-busy", status="complete")

    # Held drive lock blocks drive initialization.
    async with service._drive_lock("drive-engine-0"):
        with pytest.raises(ValueError, match="active operation"):
            await service.init_drive("drive-engine-0")

    # Backend without init_drive is rejected cleanly.
    class NoInitBackend:
        pass

    no_init_service = RipperService(settings, database, NoInitBackend())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="UVRIP"):
        await no_init_service.init_drive("drive-engine-0")


@pytest.mark.asyncio
async def test_failure_preserves_error_code_and_poll_records_backend_discovery_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure events/notifications record structured error_code and poll uses ripper_backend."""
    settings = _make_settings(
        tmp_path,
        native_discovery=False,
        udev_discovery=False,
        verify_video=False,
    )
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(
        rip_error=RipperError("No local key available", code="key_unavailable")
    )
    service = RipperService(settings, database, backend)  # type: ignore[arg-type]
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_kw: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)

    notified: list[dict[str, Any]] = []

    async def capture_emit(event_name: str, **kwargs: Any) -> list[dict[str, Any]]:
        notified.append({"event": event_name, **kwargs})
        return []

    monkeypatch.setattr(service.notifications, "emit", capture_emit)

    await service.poll_once()
    await _drain(service)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))

    drive = database.fetchone("SELECT discovery_source FROM drives WHERE id='drive-engine-0'")
    assert drive is not None
    assert drive["discovery_source"] == "uvrip"

    (failed_job,) = service.overview()["history"]
    assert failed_job["status"] == "failed"
    detail = database.job_detail(failed_job["id"])
    assert detail is not None
    err_event = next(ev for ev in detail["events"] if ev["level"] == "error")
    assert err_event["details"] == {"error_code": "key_unavailable"}

    fail_notif = next(item for item in notified if item["event"] == "rip_failed")
    assert fail_notif["details"]["error_code"] == "key_unavailable"


@pytest.mark.asyncio
async def test_unresolved_uvrip_scan_requires_an_explicit_playlist_choice(tmp_path, monkeypatch):
    settings = _make_settings(tmp_path, include_extras=True, verify_video=False)
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(titles=[
        TitleInfo(
            index=0, duration_seconds=8400, size_bytes=18_000_000,
            playlist="00800.mpls", selection_id="a" * 64, recommended=False,
        ),
        TitleInfo(
            index=3, duration_seconds=6800, size_bytes=12_000_000,
            playlist="00803.mpls", selection_id="b" * 64, recommended=False,
        ),
    ])
    service = RipperService(settings, database, backend)
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)
    await service.poll_once()
    await _drain(service)

    (pending,) = service.overview()["active_jobs"]
    job = database.job_detail(pending["id"])
    assert job["status"] == "needs_review"
    assert "UVRIP" in job["error"]
    assert not any(title["selected"] for title in job["titles"])
    assert not backend.rip_calls
    chosen = next(t for t in job["titles"] if t["playlist"] == "00803.mpls")
    await service.update_metadata(
        job["id"], media_type="movie", title="Arrival", year=2016, season=None,
        episode_start=None, edition="", selected_title_ids=[chosen["id"]],
    )
    await _drain(service)
    (rip,) = backend.rip_calls
    assert rip["title_index"] == 3
    assert rip["expected_selection"] == "b" * 64


@pytest.mark.asyncio
async def test_retry_rejects_changed_playlist_with_same_fingerprint(tmp_path, monkeypatch):
    settings = _make_settings(tmp_path, verify_video=False)
    database = Database(settings.database_url)
    database.initialize()
    backend = FakeEngineBackend(rip_error=RipperError("Tray was busy"))
    service = RipperService(settings, database, backend)
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr("openripper.service.preflight_storage", lambda *_a, **_kw: None)
    await service.poll_once()
    await _drain(service)
    (failed,) = service.overview()["history"]
    assert "Tray was busy" in failed["error"]

    backend.rip_error = None
    backend.titles[0].selection_id = "c" * 64
    await service.retry_job(failed["id"])
    await _drain(service)
    retried = database.job_detail(failed["id"])
    assert retried["status"] == "failed"
    assert "playlist has changed" in retried["error"]
    assert len(backend.rip_calls) == 1
