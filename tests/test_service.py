import asyncio
from pathlib import Path

import pytest
from test_autorip import finish, make_service

from openripper.config import Settings
from openripper.db import Database
from openripper.makemkv import SimulationBackend, TitleInfo
from openripper.service import RipperService, stage_bytes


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

    async def scan(_device):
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
    (direct_dir / "partial.mkv").write_bytes(b"partial")
    (direct_dir / "makemkv.log").write_text("log", encoding="utf-8")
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
        assert not direct_dir.exists()

        unmarked = service.database.job_detail("job-unmarked")
        assert unmarked is not None
        assert unmarked["status"] == "failed"
        assert unmarked["stage_path"] == ""
        assert user_mkv.read_bytes() == b"existing library movie"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_cancel_job_protects_tracked_publishing_and_allows_needs_review(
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

    # needs_review job can be cancelled and its staging directory is cleaned up.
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

    await service.cancel_job("job-review")
    cancelled = service.database.job_detail("job-review")
    assert cancelled is not None
    assert cancelled["status"] == "cancelled"
    assert not stage.exists()
    assert not cancelled["titles"][0]["ripped_path"]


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
    snapshots: list[tuple[str, dict]] = []

    async def capture() -> None:
        for job in service.overview()["active_jobs"]:
            snapshots.append((job["status"], dict(job["telemetry"])))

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

    scanning_frames = [telemetry for status, telemetry in snapshots if status == "scanning"]
    assert any(
        frame.get("phase") == "scanning"
        and frame.get("scan_message") == "Opening Blu-ray disc"
        and frame.get("scan_progress") == 0.0
        for frame in scanning_frames
    )
    assert any(
        frame.get("phase") == "scanning"
        and frame.get("scan_message") == "Processing title sets"
        and frame.get("scan_progress") == pytest.approx(0.42)
        for frame in scanning_frames
    )
    (review_job,) = service.overview()["active_jobs"]
    assert review_job["status"] == "needs_review"
    assert review_job["telemetry"] == {}
