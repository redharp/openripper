import asyncio
import errno
import threading
from contextlib import aclosing
from pathlib import Path

import pytest
from sqlalchemy import event
from test_autorip import finish, make_service

from openripper.config import Settings
from openripper.db import Database
from openripper.metadata import MetadataMatch
from openripper.ripper import TitleInfo
from openripper.service import RipperService, stage_bytes
from openripper.simulation import SimulationBackend
from openripper.storage import StorageHealthError


def test_stage_bytes_counts_growing_mkv_files(tmp_path: Path) -> None:
    (tmp_path / "title-1.mkv").write_bytes(b"a" * 20)
    (tmp_path / "title-2.mkv").write_bytes(b"b" * 30)
    (tmp_path / "ignored.txt").write_bytes(b"c" * 100)

    assert stage_bytes(tmp_path) == 50


@pytest.mark.asyncio
async def test_simulated_disc_rips_then_waits_for_safe_publish(tmp_path: Path) -> None:
    settings = Settings(
        output_mode="library",
        auto_publish_confidence=0.99,
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'service.db'}",
        poll_interval=999,
        eject_on_success=False,
        udev_discovery=False,
        compatibility_check=True,
        simulate=True,
    )
    database = Database(settings.database_url)
    database.initialize()
    settings.library_root.mkdir(parents=True)
    settings.staging_root.mkdir(parents=True)
    service = RipperService(settings, database, SimulationBackend())

    await service.poll_once()
    running = list(service._tasks.values())
    await asyncio.gather(*running)

    overview = database.overview()
    assert len(overview["active_jobs"]) == 1
    job = overview["active_jobs"][0]
    assert job["status"] == "needs_review"
    detail = database.job_detail(job["id"])
    assert detail is not None
    selected = [title["id"] for title in detail["titles"] if title["selected"]]

    published = await service.update_metadata(
        job["id"],
        media_type="movie",
        title="Dune Part Two",
        year=2024,
        season=None,
        episode_start=None,
        edition="",
        selected_title_ids=selected,
    )
    assert published["status"] == "complete"
    destination = settings.movie_root / "Dune Part Two (2024)" / "Dune Part Two (2024).mkv"
    assert destination.is_file()


@pytest.mark.asyncio
async def test_simulated_movie_publishes_automatically_with_default_library_settings(
    tmp_path: Path,
) -> None:
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'service.db'}",
        eject_on_success=False,
        udev_discovery=False,
        compatibility_check=False,
        simulate=True,
    )
    database = Database(settings.database_url)
    database.initialize()
    service = RipperService(settings, database, SimulationBackend())

    await service.poll_once()
    await asyncio.gather(*list(service._tasks.values()))

    (job,) = service.overview()["history"]
    assert job["status"] == "complete"
    assert job["media_type"] == "movie"
    output = settings.movie_root / "Dune Part Two (2024)" / "Dune Part Two (2024).mkv"
    assert output.read_bytes() == b"OPENRIPPER SIMULATION\n"


@pytest.mark.asyncio
async def test_catalog_publishes_movie_with_mastering_suffix(tmp_path, monkeypatch):
    service = make_service(
        tmp_path,
        output_mode="library",
        integrations={
            "radarr": {"enabled": True, "url": "http://arr.test", "api_key": "test-key"}
        },
    )
    service.backend.label = "EXAMPLE_UPK76"

    async def scan(_device, progress=None):
        return [TitleInfo(index=0, duration_seconds=5400, name="MainFeature")]

    async def request(client, method, route, **kwargs):
        assert client.provider == "radarr"
        assert (method, route, kwargs) == ("GET", "movie", {})
        return [{"id": 7, "title": "Example", "year": 2001, "runtime": 90}]

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr("openripper.arr.ArrClient.request", request)
    await service.poll_once()
    await finish(service)

    (job,) = service.overview()["history"]
    assert job["status"] == "complete", job["error"]
    assert job["title"] == "Example"
    assert job["year"] == 2001
    output = service.settings.movie_root / "Example (2001)" / "Example (2001).mkv"
    assert output.read_bytes() == b"test video contents"


@pytest.mark.asyncio
async def test_open_tray_refuses_active_drive(tmp_path: Path) -> None:
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'service.db'}",
        eject_on_success=False,
        udev_discovery=False,
        compatibility_check=False,
        simulate=True,
    )
    database = Database(settings.database_url)
    database.initialize()
    database.upsert_drive(
        {
            "id": "drive-demo-pioneer",
            "disc_index": 0,
            "name": "Pioneer",
            "device": "/dev/sr0",
            "disc_name": "MOVIE",
            "state": "ripping",
            "status_text": "Ripping",
        }
    )
    database.create_job(
        {
            "id": "job-active",
            "drive_id": "drive-demo-pioneer",
            "disc_name": "MOVIE",
            "fingerprint": "active",
            "title": "Movie",
            "status": "ripping",
        }
    )
    service = RipperService(settings, database, SimulationBackend())

    with pytest.raises(ValueError, match="active ingest"):
        await service.eject_drive("drive-demo-pioneer")


@pytest.mark.asyncio
async def test_queue_drive_reuses_existing_active_job(tmp_path: Path) -> None:
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'service.db'}",
        udev_discovery=False,
        compatibility_check=False,
        simulate=True,
    )
    database = Database(settings.database_url)
    database.initialize()
    drive = (await SimulationBackend().list_drives())[0]
    database.upsert_drive(drive.to_dict())
    database.create_job(
        {
            "id": "job-active",
            "drive_id": drive.id,
            "disc_name": drive.disc_name,
            "fingerprint": "active",
            "title": drive.disc_name,
            "status": "scanning",
        }
    )
    service = RipperService(settings, database, SimulationBackend())

    assert service.queue_drive(drive) == "job-active"
    assert database.fetchone("SELECT COUNT(*) AS count FROM jobs") == {"count": 1}


@pytest.mark.asyncio
async def test_startup_recovery_preserves_publishing_and_cleans_only_marked_direct_rips(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())

    # 1. Interrupted publishing job with completed staged output -> preserved as needs_review.
    pub_stage = service.staging_folder(drive.id, "movie", "job-pub")
    pub_stage.mkdir(parents=True)
    pub_mkv = pub_stage / "title00.mkv"
    pub_mkv.write_bytes(b"completed movie")
    service.database.create_job(
        {
            "id": "job-pub",
            "drive_id": drive.id,
            "disc_name": "PUB_DISC",
            "fingerprint": "fp-pub",
            "title": "Published Movie",
            "status": "publishing",
            "stage_path": str(pub_stage),
        }
    )
    service.database.replace_titles("job-pub", [TitleInfo(index=0, selected=True).to_dict()])
    service.database.execute(
        "UPDATE titles SET ripped_path=? WHERE job_id=?", (str(pub_mkv), "job-pub")
    )

    # 2. Interrupted direct rip marked with .openripper-in-progress -> cleaned up.
    direct_dir = service.settings.movie_root / "Interrupted Movie (2024)"
    direct_dir.mkdir(parents=True)
    (direct_dir / ".openripper-in-progress").write_text("job-direct", encoding="utf-8")
    (direct_dir / "title_00.mkv").write_bytes(b"completed")
    (direct_dir / "title_01.mkv.partial").write_bytes(b"partial")
    (direct_dir / "personal.mkv").write_bytes(b"preserve")
    service.database.create_job(
        {
            "id": "job-direct",
            "drive_id": drive.id,
            "disc_name": "DIRECT_DISC",
            "fingerprint": "fp-direct",
            "title": "Interrupted Movie",
            "status": "ripping",
            "stage_path": str(direct_dir),
        }
    )

    service.database.replace_titles(
        "job-direct", [TitleInfo(index=i, selected=True).to_dict() for i in range(2)]
    )

    # 3. Interrupted job pointing at an unmarked user folder -> user files untouched.
    other_drive = {**drive.to_dict(), "id": "drive-test-2", "disc_index": 1, "device": "/dev/sr1"}
    service.database.upsert_drive(other_drive)
    user_dir = service.settings.movie_root / "User Movie (2020)"
    user_dir.mkdir(parents=True)
    user_mkv = user_dir / "User Movie (2020).mkv"
    user_mkv.write_bytes(b"existing library movie")
    service.database.create_job(
        {
            "id": "job-unmarked",
            "drive_id": "drive-test-2",
            "disc_name": "USER_DISC",
            "fingerprint": "fp-user",
            "title": "User Movie",
            "status": "queued",
            "stage_path": str(user_dir),
        }
    )

    await service.start()
    try:
        pub = service.database.job_detail("job-pub")
        assert pub is not None
        assert pub["status"] == "needs_review"
        assert "Interrupted while publishing" in pub["error"]
        assert pub_mkv.read_bytes() == b"completed movie"

        direct = service.database.job_detail("job-direct")
        assert direct is not None
        assert direct["status"] == "failed"
        assert direct["stage_path"] == ""
        assert [p.name for p in direct_dir.iterdir()] == ["personal.mkv"]
        assert (direct_dir / "personal.mkv").read_bytes() == b"preserve"

        unmarked = service.database.job_detail("job-unmarked")
        assert unmarked is not None
        assert unmarked["status"] == "failed"
        assert unmarked["stage_path"] == ""
        assert user_mkv.read_bytes() == b"existing library movie"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_stale_cancel_protects_publishing_and_finished_review_files(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())

    # Tracked publishing task must be refused even though it is in service._tasks.
    service.database.create_job(
        {
            "id": "job-publishing",
            "drive_id": drive.id,
            "disc_name": "PUB_DISC",
            "fingerprint": "fp-pub",
            "title": "Publishing Movie",
            "status": "publishing",
        }
    )
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    service._track_task("job-publishing", task)
    try:
        with pytest.raises(ValueError, match="Files are being published"):
            await service.cancel_job("job-publishing")
        assert not task.cancelled()
    finally:
        gate.set()
        await task

    # A stale Cancel action must not double as consent to discard the finished files.
    stage = service.staging_folder(drive.id, "movie", "job-review")
    stage.mkdir(parents=True)
    staged_mkv = stage / "title00.mkv"
    staged_mkv.write_bytes(b"staged")
    service.database.create_job(
        {
            "id": "job-review",
            "drive_id": drive.id,
            "disc_name": "REVIEW_DISC",
            "fingerprint": "fp-review",
            "title": "Review Movie",
            "status": "needs_review",
            "stage_path": str(stage),
        }
    )
    service.database.replace_titles("job-review", [TitleInfo(index=0, selected=True).to_dict()])
    service.database.execute(
        "UPDATE titles SET ripped_path=? WHERE job_id=?", (str(staged_mkv), "job-review")
    )

    with pytest.raises(ValueError, match="Discard"):
        await service.cancel_job("job-review")
    review = service.database.job_detail("job-review")
    assert review["status"] == "needs_review"
    assert review["titles"][0]["ripped_path"] == str(staged_mkv)
    assert staged_mkv.read_bytes() == b"staged"


async def test_disabling_preview_cannot_release_an_in_progress_scan(tmp_path, monkeypatch):
    service = make_service(tmp_path, review_before_rip=True)
    original_scan = service.backend.scan_disc

    async def scan(device, progress=None):
        service.settings.review_before_rip = False
        return await original_scan(device, progress=progress)

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    await service.poll_once()
    await finish(service)
    (job,) = service.overview()["active_jobs"]
    assert job["status"] == "needs_review"
    assert not job["has_ripped_files"]
    assert not list(service.settings.library_root.rglob("*.mkv"))


@pytest.mark.asyncio
async def test_check_compatibility_rejects_active_drive(tmp_path: Path) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())
    service.database.create_job(
        {
            "id": "job-ripping",
            "drive_id": drive.id,
            "disc_name": drive.disc_name,
            "fingerprint": "fp-rip",
            "title": "Movie",
            "status": "ripping",
        }
    )
    with pytest.raises(ValueError, match="active ingest"):
        await service.check_compatibility(drive.id)


@pytest.mark.asyncio
async def test_queue_drive_records_season_and_year_without_fabricating_season_01(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    drive.disc_name = "GOTUHD_S4_D1_B5"
    service.database.upsert_drive(drive.to_dict())

    job_id = service.queue_drive(drive, hold=True)
    detail = service.database.job_detail(job_id)
    assert detail is not None
    assert detail["media_type"] == "tv"
    assert detail["season"] == 4
    assert detail["year"] is None

    (active,) = service.overview()["active_jobs"]
    assert Path(active["destination_folder"]) == service.settings.tv_root / "Gotuhd" / "Season 04"

    # A TV job with a year in its disc label captures year and season before scanning.
    drive2 = type(drive)(
        "drive-2", 1, "Test DVD drive", "/dev/sr1", "EXAMPLE_SHOW_2021_S3_D1", "ready"
    )
    service.database.upsert_drive(drive2.to_dict())
    job2_id = service.queue_drive(drive2, hold=True)
    detail2 = service.database.job_detail(job2_id)
    assert detail2 is not None
    assert detail2["year"] == 2021
    assert detail2["season"] == 3
    assert service.destination_folder(detail2) == (
        service.settings.tv_root / "Example Show (2021)" / "Season 03"
    )

    # A TV job with unknown season stays at the show folder instead of fabricating Season 01.
    no_season_job = {
        **detail,
        "title": "Unknown Season Show",
        "year": None,
        "season": None,
        "episode_start": None,
    }
    assert service.destination_folder(no_season_job) == (
        service.settings.tv_root / "Unknown Season Show"
    )
    # Explicit Season 00 (Specials) is still preserved.
    specials_job = {**no_season_job, "season": 0}
    assert service.destination_folder(specials_job) == (
        service.settings.tv_root / "Unknown Season Show" / "Season 00"
    )


@pytest.mark.asyncio
async def test_scan_disc_streams_progress_telemetry_and_clears_after_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path, output_mode="library", review_before_rip=True)
    snapshots: list[tuple[str, dict, bool]] = []

    async def capture(*, telemetry_only: bool = False) -> None:
        for job in service.overview()["active_jobs"]:
            snapshots.append((job["status"], dict(job["telemetry"]), telemetry_only))

    async def scan_with_progress(device: str, progress=None):
        assert progress is not None
        await progress(0.0, "Opening Blu-ray disc")
        await progress(0.42, "Processing title sets")
        await progress(1.0, "Processing title sets")
        return [TitleInfo(index=0, name="MainFeature", duration_seconds=7200)]

    monkeypatch.setattr(service, "broadcast", capture)
    monkeypatch.setattr(service.backend, "scan_disc", scan_with_progress)

    await service.poll_once()
    await finish(service)

    scanning_frames = [
        (telemetry, telemetry_only)
        for status, telemetry, telemetry_only in snapshots
        if status == "scanning"
    ]
    assert any(
        frame.get("phase") == "scanning"
        and frame.get("scan_message") == "Opening Blu-ray disc"
        and frame.get("scan_progress") == 0.0
        and telemetry_only
        for frame, telemetry_only in scanning_frames
    )
    assert any(
        frame.get("phase") == "scanning"
        and frame.get("scan_message") == "Processing title sets"
        and frame.get("scan_progress") == pytest.approx(0.42)
        and telemetry_only
        for frame, telemetry_only in scanning_frames
    )
    (review_job,) = service.overview()["active_jobs"]
    assert review_job["status"] == "needs_review"
    assert review_job["telemetry"] == {}


@pytest.mark.asyncio
async def test_storage_summary_caches_and_invalidates_on_settings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive_override = tmp_path / "dedicated"
    drive_override.mkdir()
    service = make_service(
        tmp_path,
        output_mode="library",
        auto_rip=False,
        min_free_gb=5.0,
        drive_paths={"drive-test": str(drive_override)},
    )
    calls: list[tuple[dict[str, Path], float]] = []

    def fake_summarize(paths: dict[str, Path], *, headroom_gb: float = 0.0) -> dict[str, dict]:
        calls.append((dict(paths), headroom_gb))
        return {
            name: {
                "path": str(path),
                "ok": True,
                "writable": True,
                "mounted": True,
                "free_bytes": 100 * 1024**3,
                "total_bytes": 500 * 1024**3,
                "required_bytes": 0,
                "headroom_bytes": int(headroom_gb * 1024**3),
                "status": "ok",
                "message": "Healthy",
            }
            for name, path in paths.items()
        }

    monkeypatch.setattr("openripper.service.summarize_destinations", fake_summarize)

    first = service.storage_summary()
    second = service.storage_summary()
    assert len(calls) == 1
    assert set(first) == {"library", "movies", "tv", "drive:drive-test"}
    assert first == second
    assert service.overview()["storage"] == first
    assert len(calls) == 1

    # Changing min_free_gb or destination path immediately invalidates the cache.
    service.settings.min_free_gb = 25.0
    updated = service.storage_summary()
    assert len(calls) == 2
    assert calls[-1][1] == 25.0
    assert updated["movies"]["headroom_bytes"] == 25 * 1024**3


@pytest.mark.asyncio
async def test_storage_preflight_blocks_unhealthy_share_and_emits_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path, output_mode="library", min_free_gb=10.0)
    service.settings.simulate = False
    emitted: list[tuple[str, str, str | None]] = []

    async def fake_emit(event_name, *, title, message, job_id=None, details=None):
        emitted.append((event_name, message, job_id))
        return []

    def fail_preflight(folder, *, required_bytes=0, headroom_gb=0.0, **kwargs):
        assert headroom_gb == 10.0
        raise StorageHealthError(
            errno.EIO,
            f"Network share (cifs) at {folder} is unreachable: Host is down",
            str(folder),
        )

    async def fail_if_ripped(*args, **kwargs):
        pytest.fail("UVRIP rip_title should not run when storage pre-flight fails")

    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr("openripper.service.preflight_storage", fail_preflight)
    monkeypatch.setattr(service.notifications, "emit", fake_emit)
    monkeypatch.setattr(service.backend, "rip_title", fail_if_ripped)

    await service.poll_once()
    await finish(service)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))

    (job,) = service.overview()["history"]
    assert job["status"] == "failed"
    assert "unreachable" in job["error"]
    assert any(
        name == "storage_warning" and "unreachable" in msg and jid == job["id"]
        for name, msg, jid in emitted
    )
    assert any(name == "rip_failed" and jid == job["id"] for name, _, jid in emitted)


@pytest.mark.asyncio
async def test_telemetry_tick_executes_zero_sql_queries_and_preserves_snapshots(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())
    job_id = service.queue_drive(drive, hold=True)
    service._update_job(job_id, status="ripping", progress=0.42)
    service._telemetry[job_id] = {"title_name": "MainFeature", "bytes_written": 12345}

    sql_count = 0

    def count_sql(*args):
        nonlocal sql_count
        sql_count += 1

    event.listen(service.database.engine, "before_cursor_execute", count_sql)
    try:
        tick = service.telemetry_tick()
    finally:
        event.remove(service.database.engine, "before_cursor_execute", count_sql)

    assert sql_count == 0
    assert tick["type"] == "telemetry"
    assert tick["runtime"]["max_concurrent_rips"] == service.settings.max_concurrent_rips
    assert tick["runtime"]["encode_limit"] == service.settings.max_concurrent_encodes
    assert tick["runtime"]["encode_active"] == 0
    assert tick["runtime"]["encode_waiting"] == 0
    assert tick["jobs"][job_id] == {
        "status": "ripping",
        "progress": 0.42,
        "telemetry": {"title_name": "MainFeature", "bytes_written": 12345},
    }

    # overview_async runs off the event-loop thread.
    main_thread = threading.get_ident()
    observed_threads: list[int] = []
    original_overview = service.overview

    def tracked_overview():
        observed_threads.append(threading.get_ident())
        return original_overview()

    service.overview = tracked_overview  # type: ignore[method-assign]
    async_snap = await service.overview_async()
    assert observed_threads and observed_threads[0] != main_thread
    assert "storage" in async_snap and "encode_queue" in async_snap
    service.overview = original_overview  # type: ignore[method-assign]

    # Subscriber receives initial snapshot and never drops a queued snapshot for telemetry ticks.
    async with aclosing(service.subscribe()) as stream:
        initial = await anext(stream)
        assert initial["type"] == "snapshot"
        assert "drives" in initial and "active_jobs" in initial and "storage" in initial

        await service.broadcast(telemetry_only=False)
        service._telemetry[job_id]["bytes_written"] = 20000
        await service.broadcast(telemetry_only=True)
        service._telemetry[job_id]["bytes_written"] = 30000
        await service.broadcast(telemetry_only=True)

        first_queued = await anext(stream)
        second_queued = await anext(stream)
        assert first_queued["type"] == "snapshot"
        assert second_queued["type"] == "telemetry"
        assert second_queued["jobs"][job_id]["telemetry"]["bytes_written"] == 30000


@pytest.mark.asyncio
async def test_startup_recovery_handles_interrupted_encoding_jobs(tmp_path: Path) -> None:
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())

    # Interrupted encoding job with a real staged MKV is preserved for review.
    stage_with_file = service.staging_folder(drive.id, "movie", "job-enc-keep")
    stage_with_file.mkdir(parents=True)
    staged_mkv = stage_with_file / "title00.mkv"
    staged_mkv.write_bytes(b"ripped movie awaiting encode")
    service.database.create_job(
        {
            "id": "job-enc-keep",
            "drive_id": drive.id,
            "disc_name": "ENC_KEEP",
            "fingerprint": "fp-enc-keep",
            "title": "Encode Keep",
            "status": "encoding",
            "stage_path": str(stage_with_file),
        }
    )
    service.database.replace_titles(
        "job-enc-keep", [TitleInfo(index=0, selected=True).to_dict()]
    )
    service.database.execute(
        "UPDATE titles SET ripped_path=? WHERE job_id=?", (str(staged_mkv), "job-enc-keep")
    )

    # Interrupted encoding_queued job whose staged file vanished fails cleanly.
    stage_missing = service.staging_folder(drive.id, "movie", "job-enc-missing")
    service.database.create_job(
        {
            "id": "job-enc-missing",
            "drive_id": drive.id,
            "disc_name": "ENC_MISSING",
            "fingerprint": "fp-enc-missing",
            "title": "Encode Missing",
            "status": "encoding_queued",
            "stage_path": str(stage_missing),
        }
    )
    service.database.replace_titles(
        "job-enc-missing", [TitleInfo(index=0, selected=True).to_dict()]
    )

    await service.start()
    try:
        kept = service.database.job_detail("job-enc-keep")
        assert kept is not None
        assert kept["status"] == "needs_review"
        assert "encoding" in kept["error"].lower()
        assert staged_mkv.read_bytes() == b"ripped movie awaiting encode"

        missing = service.database.job_detail("job-enc-missing")
        assert missing is not None
        assert missing["status"] == "failed"
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("output_mode", ["library", "disc"])
async def test_media_server_refresh_and_notifications_fire_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_mode: str
) -> None:
    service = make_service(
        tmp_path,
        output_mode=output_mode,
        eject_on_success=True,
        artwork_enabled=False,
    )
    refreshes: list[tuple[str, list[str], str]] = []
    notifications: list[tuple[str, str | None]] = []

    async def fake_trigger(job_id: str, paths: list[str], media_type: str = "movie"):
        refreshes.append((job_id, list(paths), media_type))
        return []

    async def fake_emit(event_name, *, title, message, job_id=None, details=None):
        notifications.append((event_name, job_id))
        if event_name == "rip_started":
            raise RuntimeError("simulated webhook bug must never break rip")
        return []

    async def fake_metadata(disc_name, titles, *, media_type=None):
        return MetadataMatch("Arrival", 2016, confidence=0.98, source="tmdb")

    monkeypatch.setattr(service.media_servers, "trigger_for_job", fake_trigger)
    monkeypatch.setattr(service.notifications, "emit", fake_emit)
    monkeypatch.setattr(service.metadata, "resolve", fake_metadata)

    await service.poll_once()
    await finish(service)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))

    (completed,) = service.overview()["history"]
    assert completed["status"] == "complete", completed["error"]
    assert len(refreshes) == 1
    refresh_job_id, refresh_paths, refresh_media_type = refreshes[0]
    assert refresh_job_id == completed["id"]
    assert refresh_media_type == "movie"
    assert len(refresh_paths) == 1 and Path(refresh_paths[0]).is_file()

    event_names = [name for name, jid in notifications if jid == completed["id"]]
    assert "rip_started" in event_names
    assert "job_completed" in event_names
    assert "disc_ready_to_swap" in event_names
