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
async def test_multititle_progress_is_weighted_by_size_and_promotes_active_uhd_drive(
    tmp_path: Path, monkeypatch
) -> None:
    service = make_service(tmp_path, output_mode="disc", rip_mode="all")
    service.backend.label = "GOTUHD_S7_D2_B5"

    async def scan(_device):
        return [
            TitleInfo(index=0, duration_seconds=3600, size_bytes=10_000_000_000, name="Ep 1"),
            TitleInfo(index=1, duration_seconds=3600, size_bytes=90_000_000_000, name="Ep 2"),
        ]

    observed_progress: list[float] = []
    broadcast_during_tick = 0
    in_tick = False

    original_broadcast = service.broadcast

    async def counting_broadcast() -> None:
        nonlocal broadcast_during_tick
        if in_tick:
            broadcast_during_tick += 1
        await original_broadcast()

    async def rip_title(_device, title_index, work_dir: Path, report):
        nonlocal in_tick
        out = work_dir / f"title-{title_index}.mkv"
        if title_index == 0:
            out.write_bytes(b"x" * 1024)
            await report(1.0, "Finished title")
            job = service.database.fetchone("SELECT progress FROM jobs")
            observed_progress.append(job["progress"])
            return out
        # Trigger a polling tick during title 2 to check single-broadcast and UHD promotion.
        in_tick = True
        out.write_bytes(b"y" * 2048)
        await asyncio.sleep(0.05)
        in_tick = False
        return out

    real_wait = asyncio.wait

    async def fast_wait(fs, *, timeout=None, **kwargs):
        return await real_wait(fs, timeout=0.01 if timeout == 2 else timeout, **kwargs)

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr(service.backend, "rip_title", rip_title)
    monkeypatch.setattr(service, "broadcast", counting_broadcast)
    monkeypatch.setattr("openripper.service.asyncio.wait", fast_wait)
    monkeypatch.setattr(service, "_check_space", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr("openripper.service._check_space", lambda *a, **kw: None)

    await service.poll_once()
    # Mark drive as needs_firmware before the UHD rip writes bytes.
    drive_row = service.database.fetchone("SELECT id FROM drives")
    service.database.update_drive(drive_row["id"], uhd_status="needs_firmware")
    await finish(service)

    # Title 0 is 10 GB out of 100 GB total -> 0.1 (not 0.5 from equal-title weighting).
    assert observed_progress == [0.1]
    # Drive that wrote bytes from a 100 GB UHD disc must be promoted out of needs_firmware.
    updated_drive = service.database.fetchone(
        "SELECT uhd_status FROM drives WHERE id=?", (drive_row["id"],)
    )
    assert updated_drive["uhd_status"] == "ready"
    # Poll loop must not double-broadcast per tick (<= ~5 ticks in 50ms at 10ms timeout).
    assert broadcast_during_tick <= 6
