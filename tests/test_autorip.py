import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from openripper.config import Settings
from openripper.db import Database
from openripper.metadata import MetadataMatch
from openripper.ripper import DriveInfo, RipperError, TitleInfo
from openripper.service import RipperService
from openripper.simulation import SimulationBackend


class FastBackend(SimulationBackend):
    label = "MY_DVD"
    eject_fails = False

    async def list_drives(self):
        return [DriveInfo("drive-test", 0, "Test DVD drive", "/dev/sr0", self.label, "ready")]

    async def scan_disc(self, device, progress=None):
        return [TitleInfo(index=0, name="MainFeature", duration_seconds=7200)]

    async def rip_title(self, device, title_index, destination, progress, **kwargs):
        destination.mkdir(parents=True, exist_ok=True)
        output = destination / "title00.mkv"
        output.write_bytes(b"test video contents")
        await progress(1, "Done")
        return output

    async def eject(self, device):
        if self.eject_fails:
            raise OSError("Tray stuck")


def make_service(tmp_path, **overrides):
    root = tmp_path / "library"
    overrides.setdefault("output_mode", "disc")
    settings = Settings(
        library_root=root,
        movie_root=root / "Movies",
        tv_root=root / "TV",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        preferences_path=tmp_path / "settings.json",
        udev_discovery=False,
        compatibility_check=False,
        simulate=True,
        **overrides,
    )
    database = Database(settings.database_url)
    database.initialize()
    return RipperService(settings, database, FastBackend())


async def finish(service):
    while True:
        tasks = [
            *list(service._tasks.values()),
            *list(getattr(service, "_encode_tasks", {}).values()),
        ]
        if not tasks:
            break
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_enabling_automatic_ripping_starts_a_persisted_waiting_disc_once(tmp_path):
    service = make_service(tmp_path, auto_rip=False, eject_on_success=False)
    await service.poll_once()
    (waiting,) = service.overview()["active_jobs"]
    assert waiting["status"] == "awaiting_start"

    # Recreate the service before enabling automation to exercise the persisted job.
    service = RipperService(service.settings, service.database, service.backend)
    service.settings.auto_rip = True
    await service.poll_once()
    await finish(service)
    await service.poll_once()
    (completed,) = service.overview()["history"]
    assert completed["id"] == waiting["id"]
    assert completed["status"] == "complete"
    assert not service.overview()["active_jobs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["failure", "cancel", "empty"])
async def test_retry_cleans_partials_and_starts_fresh(tmp_path, monkeypatch, interruption):
    service = make_service(tmp_path, rip_mode="all")
    interrupted = asyncio.Event()
    attempts = []

    async def scan(device, progress=None):
        return [TitleInfo(index=i, duration_seconds=7200 - i) for i in range(2)]

    async def rip(device, title_index, destination, progress, **kwargs):
        attempts.append(title_index)
        destination.mkdir(parents=True, exist_ok=True)
        output = destination / f"title_{title_index:02d}.mkv"
        if attempts == [0, 1]:
            if interruption == "empty":
                output.touch()
            else:
                output.with_suffix(".mkv.partial").write_bytes(b"partial")
            interrupted.set()
            if interruption == "cancel":
                await asyncio.Future()
            if interruption == "failure":
                raise RipperError("Read failed")
            return output
        assert not output.exists()
        output.write_bytes(f"complete title {title_index}".encode())
        return output

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr(service.backend, "rip_title", rip)
    await service.poll_once()
    job_id = service.database.fetchone("SELECT id FROM jobs")["id"]
    await asyncio.wait_for(interrupted.wait(), 5)
    if interruption == "cancel":
        await service.cancel_job(job_id)
    await finish(service)
    job = service.database.job_detail(job_id)
    assert job["status"] == ("cancelled" if interruption == "cancel" else "failed")
    assert all(not title["ripped_path"] for title in job["titles"])
    assert not list(service.settings.library_root.rglob("*.mkv*"))

    await service.retry_job(job_id)
    await finish(service)
    job = service.database.job_detail(job_id)
    assert job["status"] == "complete", job["error"]
    assert attempts == [0, 1, 0, 1]
    folder = Path(job["final_path"])
    assert folder == service.settings.movie_root / "MY_DVD"
    assert not (service.settings.movie_root / ".openripper-staging").exists()
    assert {p.name: p.read_bytes() for p in folder.glob("*.mkv")} == {
        "title_00.mkv": b"complete title 0",
        "title_01.mkv": b"complete title 1",
    }


@pytest.mark.asyncio
async def test_retry_rejects_a_different_disc_with_the_same_label(tmp_path, monkeypatch):
    service = make_service(tmp_path)

    async def fail(*args, **kwargs):
        raise RipperError("Read failed")

    monkeypatch.setattr(service.backend, "rip_title", fail)
    await service.poll_once()
    await finish(service)
    job_id = service.database.fetchone("SELECT id FROM jobs")["id"]
    assert service.database.job_detail(job_id)["status"] == "failed"

    async def scan(device, progress=None):
        return [TitleInfo(index=0, duration_seconds=900)]

    rip_calls = []

    async def rip(*args, **kwargs):
        rip_calls.append(args)

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr(service.backend, "rip_title", rip)
    await service.retry_job(job_id)
    await finish(service)
    job = service.database.job_detail(job_id)
    assert job["status"] == "failed"
    assert "Insert the original disc" in job["error"]
    assert not rip_calls


@pytest.mark.asyncio
async def test_cancel_before_queued_task_starts(tmp_path):
    service = make_service(tmp_path)
    await service.poll_once()
    job_id = service.database.fetchone("SELECT id FROM jobs")["id"]
    await service.cancel_job(job_id)
    assert service.database.job_detail(job_id)["status"] == "cancelled"
    assert not list(tmp_path.rglob("*.mkv"))


@pytest.mark.asyncio
async def test_rip_checks_free_space_before_reading_video(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    service.settings.simulate = False
    emitted: list[tuple[str, str]] = []

    async def fake_emit(event_name, *, title, message, job_id=None, details=None):
        emitted.append((event_name, message))
        return []

    async def scan(device, progress=None):
        return [TitleInfo(index=0, duration_seconds=7200, size_bytes=1_000)]

    async def rip(*args, **kwargs):
        pytest.fail("The rip started even though it would not fit")

    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr(
        "openripper.storage.shutil.disk_usage",
        lambda path: SimpleNamespace(free=100, total=1_000),
    )
    monkeypatch.setattr(service.notifications, "emit", fake_emit)
    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr(service.backend, "rip_title", rip)
    await service.poll_once()
    await finish(service)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))
    job = service.overview()["history"][0]
    assert job["status"] == "failed"
    assert "Low disk space" in job["error"]
    assert service.settings.movie_root.as_posix() in job["error"]
    assert any(event == "storage_warning" and "Low disk space" in msg for event, msg in emitted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("simulate", "ffmpeg_available"), [(False, True), (False, False), (True, True)]
)
async def test_rip_reports_preparation_real_writes_and_verification(
    tmp_path, monkeypatch, simulate, ffmpeg_available
):
    service = make_service(tmp_path, artwork_enabled=False)
    service.settings.simulate = simulate
    no_write = asyncio.Event()
    first_write = asyncio.Event()
    snapshots = []
    verified = []
    warning = "Disc read error; UVRIP is retrying"

    # Observe both zero-byte and growing-file samples without waiting two seconds each.
    original_wait = asyncio.wait

    async def sample_soon(tasks, *, timeout):
        return await original_wait(tasks, timeout=min(timeout, 0.01))

    async def capture(*, telemetry_only: bool = False):
        for job in service.overview()["active_jobs"]:
            if job["status"] != "ripping":
                continue
            telemetry = dict(job["telemetry"])
            snapshots.append(telemetry)
            if telemetry.get("bytes_written") == 0:
                no_write.set()
            if telemetry.get("bytes_written", 0) > 0:
                first_write.set()

    async def rip(device, title_index, destination, progress, **kwargs):
        output = destination / "title.mkv"
        await progress(0.2, "Ripping title")
        await progress(0, warning)
        await no_write.wait()
        output.write_bytes(b"video contents")
        await first_write.wait()
        return output

    async def verify(executable, video):
        verified.append(video.read_bytes())

    monkeypatch.setattr("openripper.service.asyncio.wait", sample_soon)
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr(
        "openripper.service.shutil.which", lambda _: "ffmpeg" if ffmpeg_available else None
    )
    monkeypatch.setattr("openripper.service.verify_video", verify)
    monkeypatch.setattr(service, "broadcast", capture)
    monkeypatch.setattr(service.backend, "rip_title", rip)

    await service.poll_once()
    await asyncio.wait_for(finish(service), timeout=5)
    (job,) = service.overview()["history"]
    assert job["status"] == "complete"
    unwritten = [state for state in snapshots if state.get("bytes_written") == 0]
    assert unwritten
    assert all(state.get("phase") == (None if simulate else "opening_title") for state in unwritten)
    assert all(state.get("read_warning") == warning for state in unwritten)

    observed_write = next(state for state in snapshots if state.get("bytes_written", 0) > 0)
    assert "phase" not in observed_write
    assert "read_warning" not in observed_write
    verification = [state for state in snapshots if state.get("phase") == "verifying_video"]
    if not simulate and ffmpeg_available:
        assert verification[0]["bytes_written"] == len(b"video contents")
        assert verified == [b"video contents"]
    else:
        assert not verification
        assert not verified


@pytest.mark.asyncio
async def test_invalid_video_is_removed_without_publication(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    service.settings.simulate = False

    async def verify(executable, output):
        assert output.read_bytes() == b"test video contents"
        raise ValueError("Output verification failed")

    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr("openripper.service.shutil.which", lambda _: "ffmpeg")
    monkeypatch.setattr("openripper.service.verify_video", verify)
    await service.poll_once()
    await finish(service)
    summary = service.overview()["history"][0]
    job = service.database.job_detail(summary["id"])
    assert job["status"] == "failed"
    assert "Output verification failed" in job["error"]
    assert not job["titles"][0]["ripped_path"]
    assert not job["final_path"]
    assert not list(service.settings.movie_root.rglob("*.mkv"))


@pytest.mark.asyncio
async def test_interrupted_artwork_keeps_completed_rip(tmp_path, monkeypatch):
    service = make_service(tmp_path, artwork_enabled=True)
    service.settings.tmdb_token = "test"
    entered = asyncio.Event()

    async def save_poster(*args):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(service.metadata, "save_poster", save_poster)
    await service.poll_once()
    job_id = service.database.fetchone("SELECT id FROM jobs")["id"]
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        await service.stop()
    job = service.database.job_detail(job_id)
    assert job["status"] == "complete"
    assert Path(job["titles"][0]["ripped_path"]).read_bytes() == b"test video contents"


@pytest.mark.asyncio
async def test_disc_folder_uses_label_and_duplicate_preserves_both_rips(tmp_path):
    service = make_service(tmp_path)
    await service.poll_once()
    await finish(service)
    first = service.database.overview()["history"][0]
    assert first["status"] == "complete"
    assert Path(first["final_path"]).parent == service.settings.movie_root
    original = Path(first["final_path"]) / "title00.mkv"
    assert original.read_bytes() == b"test video contents"
    await service.poll_once()
    assert service.database.overview()["totals"]["all_jobs"] == 1

    service.backend.label = ""
    await service.poll_once()
    service.backend.label = "MY_DVD"
    await service.poll_once()
    await finish(service)
    # In disc mode too, duplicate discs pause in needs_review until explicitly skipped or re-ripped.
    (pending_dup,) = service.overview()["active_jobs"]
    assert pending_dup["status"] == "needs_review"
    assert pending_dup["error"].startswith("Already ripped as ")
    assert pending_dup["duplicate_info"]["duplicate_job_id"] == first["id"]

    # Even if explicitly approved for re-rip, existing disc folder is never overwritten.
    await service.rerip_duplicate_job(pending_dup["id"])
    await finish(service)
    jobs = service.database.overview()["history"]
    assert len(jobs) == 2
    assert {job["status"] for job in jobs} == {"complete", "failed"}
    duplicate = next(job for job in jobs if job["status"] == "failed")
    assert "Refusing to overwrite" in duplicate["error"]
    assert not (service.settings.movie_root / ".openripper-staging").exists()
    assert Path(first["final_path"]).name == "MY_DVD"
    assert original.read_bytes() == b"test video contents"


@pytest.mark.asyncio
async def test_new_label_between_polls_is_a_new_disc(tmp_path):
    service = make_service(tmp_path)
    await service.poll_once()
    await finish(service)
    service.backend.label = "ANOTHER_BLURAY"
    await service.poll_once()
    await finish(service)
    assert service.database.overview()["totals"]["completed"] == 2


@pytest.mark.asyncio
async def test_paused_automation_allows_manual_rip(tmp_path):
    service = make_service(tmp_path, auto_rip=False)
    await service.poll_once()
    job = service.overview()["active_jobs"][0]
    assert job["status"] == "awaiting_start"
    assert not service._tasks
    await service.poll_once()
    assert service.database.overview()["totals"]["all_jobs"] == 1
    await service.start_pending(job["id"], "movie")
    await finish(service)
    assert service.database.overview()["totals"]["completed"] == 1


@pytest.mark.asyncio
async def test_pending_disc_is_removed_when_ejected_and_survives_restart(tmp_path):
    service = make_service(tmp_path, auto_rip=False)
    await service.poll_once()
    job = service.overview()["active_jobs"][0]
    await service.start()
    try:
        await service.poll_once()
        assert service.overview()["active_jobs"][0]["id"] == job["id"]
        assert not service._tasks
        service.backend.label = ""
        await service.poll_once()
        assert service.overview()["active_jobs"] == []
        with pytest.raises(ValueError, match="no longer waiting"):
            await service.start_pending(job["id"], "movie")
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_tv_disc_and_manual_override_hold_files_outside_tv_root(tmp_path, manual):
    service = make_service(tmp_path, auto_rip=not manual)
    service.backend.label = "UNLABELED_DISC" if manual else "EXAMPLE_SHOW_S1_D1"
    await service.poll_once()
    job = service.overview()["active_jobs"][0]
    if manual:
        assert job["status"] == "awaiting_start"
        await service.start_pending(job["id"], "tv")
        with pytest.raises(ValueError, match="no longer waiting"):
            await service.start_pending(job["id"], "tv")
    await finish(service)
    result = service.database.job_detail(job["id"])
    assert result["status"] == "needs_review"
    assert result["media_type"] == "tv"
    assert result["progress"] == 1
    assert not Path(result["stage_path"]).is_relative_to(service.settings.tv_root)
    assert not result["final_path"]
    assert not list(service.settings.tv_root.rglob("*.mkv"))
    assert service.overview()["runtime"]["slots_in_use"] == 0
    assert not list(service.settings.movie_root.rglob("*.mkv"))


@pytest.mark.asyncio
async def test_eject_failure_does_not_fail_saved_rip(tmp_path):
    service = make_service(tmp_path)
    service.backend.eject_fails = True
    await service.poll_once()
    await finish(service)
    job = service.database.overview()["history"][0]
    assert job["status"] == "complete"
    detail = service.database.job_detail(job["id"])
    assert any("Tray stuck" in event["message"] for event in detail["events"])


@pytest.mark.asyncio
async def test_polling_reads_os_media_without_udev(tmp_path, monkeypatch):
    service = make_service(tmp_path, verify_video=False)
    service.settings.simulate = False
    service.backend.label = ""
    monkeypatch.setattr(
        "openripper.service.optical_media_labels", lambda **_: {"/dev/sr0": "DVD"}
    )
    await service.poll_once()
    await finish(service)
    assert service.database.overview()["totals"]["completed"] == 1


@pytest.mark.asyncio
async def test_existing_destination_is_never_overwritten(tmp_path):
    service = make_service(tmp_path)
    await service.poll_once()
    occupied = service.settings.movie_root / "MY_DVD"
    occupied.mkdir(parents=True)
    (occupied / "keep.txt").write_text("keep")
    await finish(service)
    job = service.database.job_detail(service.database.fetchone("SELECT id FROM jobs")["id"])
    assert job["status"] == "failed"
    assert "Refusing to overwrite" in job["error"]
    assert (occupied / "keep.txt").read_text() == "keep"
    assert not list(occupied.glob("*.mkv"))


@pytest.mark.asyncio
async def test_failed_scan_can_retry_without_selected_titles(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    original_scan = service.backend.scan_disc

    async def failed_scan(device, progress=None):
        raise RipperError("Drive not ready")

    monkeypatch.setattr(service.backend, "scan_disc", failed_scan)
    await service.poll_once()
    await finish(service)
    job = service.database.overview()["history"][0]
    assert job["status"] == "failed"
    assert service.database.job_detail(job["id"])["titles"] == []
    monkeypatch.setattr(service.backend, "scan_disc", original_scan)
    await service.retry_job(job["id"])
    assert service.database.job_detail(job["id"])["status"] == "queued"
    await finish(service)
    assert service.database.job_detail(job["id"])["status"] == "complete"
    assert service.database.overview()["totals"]["all_jobs"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_waiting", [False, True])
async def test_waiting_drive_is_queued_until_a_slot_opens(tmp_path, monkeypatch, cancel_waiting):
    service = make_service(tmp_path, max_concurrent_rips=1)
    entered = asyncio.Event()
    release = asyncio.Event()
    scanned = []
    original_scan = service.backend.scan_disc

    async def scan(device, progress=None):
        scanned.append(device)
        entered.set()
        await release.wait()
        return await original_scan(device)

    drives = [
        DriveInfo(f"drive-{index}", index, "Test drive", f"/dev/sr{index}", f"DVD{index}", "ready")
        for index in range(2)
    ]
    monkeypatch.setattr(service.backend, "scan_disc", scan)
    for drive in drives:
        service.database.upsert_drive(drive.to_dict())
    first = service.queue_drive(drives[0])
    second = service.queue_drive(drives[1])
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert service.database.job_detail(first)["status"] == "scanning"
        assert service.database.job_detail(second)["status"] == "queued"
        assert scanned == ["/dev/sr0"]
        if cancel_waiting:
            await service.cancel_job(second)
            assert service.database.job_detail(second)["status"] == "cancelled"
    finally:
        release.set()
        await finish(service)
    assert service.database.job_detail(first)["status"] == "complete"
    assert service.database.job_detail(second)["status"] == (
        "cancelled" if cancel_waiting else "complete"
    )
    assert scanned == (["/dev/sr0"] if cancel_waiting else ["/dev/sr0", "/dev/sr1"])


@pytest.mark.asyncio
async def test_preview_waits_for_approval_then_rips_to_drive_override(tmp_path):
    override = tmp_path / "dedicated drive"
    service = make_service(
        tmp_path, review_before_rip=True, drive_paths={"drive-test": str(override)}
    )
    await service.poll_once()
    await finish(service)
    job = service.database.overview()["active_jobs"][0]
    assert job["status"] == "needs_review"
    assert not list(override.rglob("*.mkv"))
    assert service._semaphore.active == 0
    detail = service.database.job_detail(job["id"])
    await service.update_metadata(
        job["id"],
        media_type="movie",
        title="My Movie",
        year=2026,
        season=None,
        episode_start=None,
        edition="",
        selected_title_ids=[detail["titles"][0]["id"]],
    )
    await finish(service)
    completed = service.database.job_detail(job["id"])
    assert completed["status"] == "complete"
    assert Path(completed["final_path"]).parent == override / "Movies"


@pytest.mark.asyncio
async def test_extras_are_opt_in(tmp_path, monkeypatch):
    service = make_service(tmp_path, include_extras=True)

    async def scan(device, progress=None):
        return [
            TitleInfo(index=0, duration_seconds=7200),
            TitleInfo(index=1, duration_seconds=300),
            TitleInfo(index=2, duration_seconds=15),
        ]

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    service.settings.review_before_rip = True
    await service.poll_once()
    await finish(service)
    job = service.database.overview()["active_jobs"][0]
    detail = service.database.job_detail(job["id"])
    assert {t["title_index"] for t in detail["titles"] if t["selected"]} == {0, 1}


@pytest.mark.asyncio
async def test_duplicate_review_retains_titles_for_an_explicit_rerip(tmp_path):
    service = make_service(tmp_path)
    await service.poll_once()
    await finish(service)
    first = service.database.overview()["history"][0]
    service.settings.output_mode = "library"
    service.backend.label = ""
    await service.poll_once()
    service.backend.label = "MY_DVD"
    await service.poll_once()
    await finish(service)
    job = service.overview()["active_jobs"][0]
    detail = service.database.job_detail(job["id"])
    assert detail["status"] == "needs_review"
    assert detail["error"].startswith("Already ripped as ")
    assert job["duplicate_info"]["duplicate_job_id"] == first["id"]
    assert service.duplicate_info_for_job(detail)["duplicate_job_id"] == first["id"]
    assert len(detail["titles"]) == 1
    assert not detail["titles"][0]["ripped_path"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disc", "library"])
async def test_live_title_and_final_folder_match_published_output(tmp_path, monkeypatch, mode):
    override = tmp_path / "separate destination"
    service = make_service(tmp_path, output_mode=mode, drive_paths={"drive-test": str(override)})
    entered = asyncio.Event()
    release = asyncio.Event()
    original_rip = service.backend.rip_title

    async def rip(device, title_index, destination, progress, **kwargs):
        entered.set()
        await release.wait()
        return await original_rip(device, title_index, destination, progress)

    monkeypatch.setattr(service.backend, "rip_title", rip)
    await service.poll_once()
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        job = service.overview()["active_jobs"][0]
        assert job["telemetry"]["title_name"] == "MainFeature"
        displayed = Path(job["destination_folder"])
        assert displayed.is_relative_to(override)
        assert ".openripper-staging" not in displayed.parts
    finally:
        release.set()
        await finish(service)
    detail = service.database.job_detail(job["id"])
    if mode == "library" and detail["status"] == "needs_review":
        await service.publish_job(job["id"])
        detail = service.database.job_detail(job["id"])
    assert detail["status"] == "complete"
    output = Path(detail["titles"][0]["ripped_path"])
    assert output.parent == displayed


@pytest.mark.asyncio
async def test_rip_now_bypasses_only_selected_job_and_preserves_limit(tmp_path, monkeypatch):
    service = make_service(tmp_path, max_concurrent_rips=1)
    entered = {f"/dev/sr{i}": asyncio.Event() for i in range(3)}
    release = asyncio.Event()

    async def scan(device, progress=None):
        entered[device].set()
        await release.wait()
        return [TitleInfo(index=0, name="Feature", duration_seconds=7200)]

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    jobs = []
    for index in range(3):
        drive = DriveInfo(f"test-{index}", index, "Test", f"/dev/sr{index}", "DVD", "ready")
        service.database.upsert_drive(drive.to_dict())
        jobs.append(service.queue_drive(drive))
    try:
        await asyncio.wait_for(entered["/dev/sr0"].wait(), 2)
        await service.start_queued_now(jobs[2])
        await asyncio.wait_for(entered["/dev/sr2"].wait(), 2)
        assert not entered["/dev/sr1"].is_set()
        assert service.settings.max_concurrent_rips == service._semaphore.limit == 1
        assert service._semaphore.active == 2
        assert service.overview()["runtime"]["slot_overrides_active"] == 1
        assert service.overview()["totals"]["all_jobs"] == 3
        with pytest.raises(ValueError, match="no longer waiting"):
            await service.start_queued_now(jobs[2])
        await service.cancel_job(jobs[2])
        assert service._semaphore.active == 1
        assert not service._semaphore.active_overrides
        assert not entered["/dev/sr1"].is_set()
        await service.cancel_job(jobs[0])
        await asyncio.wait_for(entered["/dev/sr1"].wait(), 2)
        assert service._semaphore.active == 1
    finally:
        release.set()
        await finish(service)
    assert service._semaphore.active == 0
    assert not service._semaphore._overrides


@pytest.mark.asyncio
async def test_unknown_alternates_force_review_without_writing_video(tmp_path, monkeypatch):
    service = make_service(tmp_path, review_before_rip=False)
    service.backend.label = "EXAMPLE_SHOW_S1_D1"

    async def scan(device, progress=None):
        return [
            TitleInfo(index=i, duration_seconds=2700, size_bytes=1000, playlist=f"{i:05d}.mpls")
            for i in range(3)
        ]

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    await service.poll_once()
    await finish(service)
    job = service.overview()["active_jobs"][0]
    assert job["status"] == "needs_review"
    assert "alternate titles" in job["error"]
    assert not list(tmp_path.rglob("*.mkv"))
    assert service._semaphore.active == 0


@pytest.mark.asyncio
async def test_extras_do_not_reintroduce_known_duplicates_and_evidence_persists(
    tmp_path, monkeypatch
):
    service = make_service(tmp_path, include_extras=True, review_before_rip=True)

    async def scan(device, progress=None):
        return [
            TitleInfo(
                index=0,
                duration_seconds=7200,
                size_bytes=1000,
                playlist="00800.mpls",
                segment_map="50",
                chapters=10,
            ),
            TitleInfo(index=1, duration_seconds=7200, size_bytes=1000, playlist="00050.m2ts"),
            TitleInfo(
                index=2,
                duration_seconds=300,
                size_bytes=100,
                playlist="00801.mpls",
                segment_map="51",
                chapters=2,
            ),
            TitleInfo(index=3, duration_seconds=300, size_bytes=100, playlist="00051.m2ts"),
        ]

    monkeypatch.setattr(service.backend, "scan_disc", scan)
    await service.poll_once()
    await finish(service)
    job = service.overview()["active_jobs"][0]
    for _ in range(101):
        service.database.add_event("Later event", job_id=job["id"])
    detail = Database(service.settings.database_url).job_detail(job["id"])
    assert {t["title_index"] for t in detail["titles"] if t["selected"]} == {0, 2}
    by_index = {t["title_index"]: t for t in detail["titles"]}
    assert by_index[1]["duplicate_of"] == 0
    assert by_index[3]["duplicate_of"] == 2
    assert by_index[0]["segment_map"] == "50"


@pytest.mark.asyncio
@pytest.mark.parametrize("season", [0, 2])
async def test_tv_publish_keeps_disc_order_and_does_not_append_disc_label(tmp_path, season):
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())
    stage = tmp_path / "stage"
    stage.mkdir()
    service.database.create_job(
        dict(
            id="tv-order",
            drive_id=drive.id,
            fingerprint="tv-order",
            disc_name="EXAMPLE_SHOW_S2_D2",
            title="Example Show",
            media_type="tv",
            season=season,
            episode_start=4,
            status="needs_review",
            stage_path=str(stage),
        )
    )
    service.database.update_job("tv-order", season=season, episode_start=4)
    titles = [
        TitleInfo(
            index=i, name="Example Show Season Two Disc 2", duration_seconds=duration, selected=True
        ).to_dict()
        for i, duration in [(7, 2200), (9, 3300), (12, 2700)]
    ]
    service.database.replace_titles("tv-order", titles)
    for item in service.database.job_detail("tv-order")["titles"]:
        path = stage / f"title-{item['title_index']}.mkv"
        path.write_text(str(item["title_index"]))
        service.database.execute(
            "update titles set ripped_path=? where id=?", (str(path), item["id"])
        )
    assert [t["title_index"] for t in service.database.job_detail("tv-order")["titles"]] == [
        7,
        9,
        12,
    ]
    assignments = [
        {"title_id": t["id"], "season": season, "episode": number}
        for t, number in zip(
            service.database.job_detail("tv-order")["titles"], [6, 4, 5], strict=True
        )
    ]
    await service.update_metadata(
        "tv-order",
        media_type="tv",
        title="Example Show",
        year=None,
        season=season,
        episode_start=None,
        edition="",
        selected_title_ids=None,
        episode_assignments=assignments,
    )
    output = service.settings.tv_root / "Example Show" / f"Season {season:02d}"
    assert [
        (output / f"Example Show - S{season:02d}E{episode:02d}.mkv").read_text()
        for episode in [4, 5, 6]
    ] == ["9", "12", "7"]


@pytest.mark.asyncio
async def test_tv_publish_requires_episode_confirmation_without_mutating_job(tmp_path):
    service = make_service(tmp_path, output_mode="library", auto_rip=False)
    drive = (await service.backend.list_drives())[0]
    service.database.upsert_drive(drive.to_dict())
    stage = tmp_path / "stage"
    stage.mkdir()
    source = stage / "episode.mkv"
    source.write_bytes(b"episode")
    service.database.create_job(
        dict(
            id="tv-review",
            drive_id=drive.id,
            fingerprint="tv-review",
            disc_name="EXAMPLE_SHOW_S2_D2",
            title="Example Show",
            media_type="tv",
            season=2,
            status="needs_review",
            stage_path=str(stage),
        )
    )
    service.database.replace_titles("tv-review", [TitleInfo(index=0, selected=True).to_dict()])
    service.database.execute(
        "update titles set ripped_path=? where job_id=?", (str(source), "tv-review")
    )
    with pytest.raises(ValueError, match="Match every selected TV file"):
        await service.publish_job("tv-review")
    assert source.read_bytes() == b"episode"
    assert service.database.job_detail("tv-review")["status"] == "needs_review"


@pytest.mark.asyncio
async def test_pre_rip_metadata_update_does_not_mutate_when_disc_is_missing(tmp_path):
    service = make_service(tmp_path, review_before_rip=True)
    await service.poll_once()
    await finish(service)
    job = service.database.overview()["active_jobs"][0]
    original = service.database.job_detail(job["id"])
    assert original is not None
    assert original["status"] == "needs_review"

    service.backend.label = ""
    await service.poll_once()
    with pytest.raises(ValueError, match="Insert the original disc"):
        await service.update_metadata(
            job["id"],
            media_type="movie",
            title="Changed Title",
            year=2025,
            season=None,
            episode_start=None,
            edition="",
            selected_title_ids=[original["titles"][0]["id"]],
        )
    after = service.database.job_detail(job["id"])
    assert after is not None
    assert after["title"] == original["title"]
    assert after["metadata_confidence"] == original["metadata_confidence"]


@pytest.mark.asyncio
async def test_retry_preserves_manual_media_type_and_dismisses_stale_awaiting_start(
    tmp_path, monkeypatch
):
    service = make_service(tmp_path, auto_rip=False)
    service.backend.label = "UNLABELED_DISC"
    original_scan = service.backend.scan_disc

    async def fail_scan(device, progress=None):
        raise RipperError("Drive busy")

    monkeypatch.setattr(service.backend, "scan_disc", fail_scan)
    await service.poll_once()
    first_id = service.overview()["active_jobs"][0]["id"]
    await service.start_pending(first_id, "tv")
    await finish(service)
    assert service.database.job_detail(first_id)["status"] == "failed"

    # Simulate a stale awaiting_start job created on the same drive before retrying.
    service.database.create_job(
        {
            "id": "stale-pending",
            "drive_id": "drive-test",
            "disc_name": "UNLABELED_DISC",
            "fingerprint": "drive-test:UNLABELED_DISC",
            "title": "Unlabeled Disc",
            "media_type": "movie",
            "status": "awaiting_start",
        }
    )

    monkeypatch.setattr(service.backend, "scan_disc", original_scan)
    await service.retry_job(first_id)
    await finish(service)

    assert service.database.job_detail("stale-pending")["status"] == "dismissed"
    retried = service.database.job_detail(first_id)
    assert retried["media_type"] == "tv"
    assert retried["status"] == "needs_review"


@pytest.mark.asyncio
async def test_rip_phase_messages_stream_without_advancing_progress_before_writes(
    tmp_path, monkeypatch
):
    service = make_service(tmp_path, artwork_enabled=False, verify_video=False)
    service.settings.simulate = False
    opening_seen = asyncio.Event()
    processing_seen = asyncio.Event()
    first_write = asyncio.Event()
    snapshots: list[tuple[float, dict]] = []

    original_wait = asyncio.wait

    async def sample_soon(tasks, *, timeout):
        return await original_wait(tasks, timeout=min(timeout, 0.01))

    async def capture(*, telemetry_only: bool = False):
        for job in service.overview()["active_jobs"]:
            if job["status"] != "ripping":
                continue
            telemetry = dict(job["telemetry"])
            snapshots.append((job["progress"], telemetry))
            if telemetry.get("phase_message") == "Opening Blu-ray disc":
                opening_seen.set()
            if (
                telemetry.get("phase_message") == "Processing title sets"
                and telemetry.get("bytes_written") == 0
            ):
                processing_seen.set()
            if telemetry.get("bytes_written", 0) > 0:
                first_write.set()

    async def scan(device, progress=None):
        return [TitleInfo(index=0, name="Episode 1", duration_seconds=3600, size_bytes=10_000)]

    async def rip(device, title_index, destination, progress, **kwargs):
        output = destination / "title00.mkv"
        await progress(0.0, "Opening Blu-ray disc")
        await asyncio.wait_for(opening_seen.wait(), timeout=2)
        await progress(0.0, "Processing title sets")
        await asyncio.wait_for(processing_seen.wait(), timeout=2)
        output.write_bytes(b"x" * 3500)
        await progress(0.35, "Ripping title")
        await asyncio.wait_for(first_write.wait(), timeout=2)
        return output

    monkeypatch.setattr("openripper.service.asyncio.wait", sample_soon)
    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr(service, "broadcast", capture)
    monkeypatch.setattr(service.backend, "scan_disc", scan)
    monkeypatch.setattr(service.backend, "rip_title", rip)

    await service.poll_once()
    await asyncio.wait_for(finish(service), timeout=5)

    pre_write = [
        (prog, t)
        for prog, t in snapshots
        if t.get("bytes_written", 0) == 0 and t.get("phase_message")
    ]
    assert pre_write
    assert all(prog == 0 for prog, _ in pre_write)
    assert any(t["phase_message"] == "Opening Blu-ray disc" for _, t in pre_write)
    assert any(t["phase_message"] == "Processing title sets" for _, t in pre_write)
    # The zero-byte sampling loop must never clobber UVRIP's live phase message.
    assert all(t["phase_message"] != "Ripping title" for _, t in pre_write)

    post_write = [(prog, t) for prog, t in snapshots if t.get("bytes_written", 0) > 0]
    assert post_write
    assert any(prog >= 0.35 for prog, _ in post_write)
    assert all("phase" not in t and "phase_message" not in t for _, t in post_write)


@pytest.mark.asyncio
@pytest.mark.parametrize("output_mode", ["library", "disc"])
async def test_duplicate_disc_skip_and_rerip_flows(tmp_path, monkeypatch, output_mode):
    service = make_service(
        tmp_path,
        output_mode=output_mode,
        eject_on_success=False,
        artwork_enabled=False,
    )
    ejected_devices: list[str] = []
    emitted: list[str] = []

    async def fake_eject(device):
        if service.backend.eject_fails:
            raise OSError("Tray jammed")
        ejected_devices.append(device)

    async def fake_emit(event_name, *, title, message, job_id=None, details=None):
        emitted.append(event_name)
        return []

    async def fake_metadata(disc_name, titles, *, media_type=None):
        return MetadataMatch("Blade Runner", 1982, confidence=0.98, source="tmdb")

    monkeypatch.setattr(service.backend, "eject", fake_eject)
    monkeypatch.setattr(service.notifications, "emit", fake_emit)
    monkeypatch.setattr(service.metadata, "resolve", fake_metadata)

    # First rip completes normally.
    await service.poll_once()
    await finish(service)
    (first,) = service.overview()["history"]
    assert first["status"] == "complete", first["error"]

    # Re-insert identical disc -> held in needs_review with duplicate_info, then skipped & ejected.
    service.backend.label = ""
    await service.poll_once()
    service.backend.label = "MY_DVD"
    await service.poll_once()
    await finish(service)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))

    (dup_skip_job,) = service.overview()["active_jobs"]
    assert dup_skip_job["status"] == "needs_review"
    assert dup_skip_job["error"] == "Already ripped as Blade Runner"
    assert dup_skip_job["duplicate_info"]["duplicate_job_id"] == first["id"]
    assert dup_skip_job["duplicate_info"]["duplicate_title"] == "Blade Runner"
    assert dup_skip_job["duplicate_info"]["duplicate_final_path"] == first["final_path"]
    assert "needs_review" in emitted

    skip_result = await service.skip_duplicate_job(dup_skip_job["id"], eject=True)
    assert skip_result == {"status": "skipped", "ejected": True}
    assert ejected_devices == ["/dev/sr0"]
    skipped = service.database.job_detail(dup_skip_job["id"])
    assert skipped["status"] == "cancelled"
    assert skipped["error"] == "Skipped duplicate disc"

    # Re-insert again, remove original folder, and verify explicit re-rip succeeds end-to-end.
    service.backend.label = ""
    await service.poll_once()
    service.backend.label = "MY_DVD"
    await service.poll_once()
    await finish(service)

    (dup_rerip_job,) = service.overview()["active_jobs"]
    assert dup_rerip_job["status"] == "needs_review"
    shutil.rmtree(Path(first["final_path"]))

    rerip_result = await service.rerip_duplicate_job(dup_rerip_job["id"])
    assert rerip_result == {"status": "queued", "job_id": dup_rerip_job["id"]}
    await finish(service)

    reripped = service.database.job_detail(dup_rerip_job["id"])
    assert reripped["status"] == "complete", reripped["error"]
    assert Path(reripped["final_path"]).is_dir()


@pytest.mark.asyncio
async def test_decoupled_handbrake_encode_queue_frees_drive_and_supports_controls(
    tmp_path, monkeypatch
):
    service = make_service(
        tmp_path,
        output_mode="library",
        handbrake_enabled=True,
        handbrake_keep_original=True,
        max_concurrent_encodes=1,
        eject_on_success=True,
        verify_video=False,
        artwork_enabled=False,
    )
    service.settings.simulate = False
    ejected: list[str] = []
    emitted: list[tuple[str, str | None]] = []
    encode_order: list[str] = []
    encode_started = asyncio.Event()
    encode_gate = asyncio.Event()
    encode_telemetry_ticks: list[tuple[bool, float]] = []
    original_broadcast = service.broadcast

    async def spy_broadcast(*, telemetry_only: bool = False) -> None:
        if telemetry_only:
            for tel in service._telemetry.values():
                if tel.get("phase") == "encoding":
                    encode_telemetry_ticks.append((True, float(tel.get("encode_progress", 0))))
        await original_broadcast(telemetry_only=telemetry_only)

    async def fake_eject(device):
        ejected.append(device)

    async def fake_emit(event_name, *, title, message, job_id=None, details=None):
        emitted.append((event_name, job_id))
        return []

    async def fake_metadata(disc_name, titles, *, media_type=None):
        return MetadataMatch(disc_name.title(), 2024, confidence=0.98, source="tmdb")

    async def fake_encode(source: Path, settings, progress, *, verify=None):
        encode_order.append(source.parent.name)
        encode_started.set()
        await progress(0.25)
        await encode_gate.wait()
        await progress(1.0)
        encoded = source.with_name(f"{source.stem}.encoded.mkv")
        encoded.write_bytes(b"encoded-video")
        return encoded

    monkeypatch.setattr("openripper.service.optical_media_labels", lambda **_: {})
    monkeypatch.setattr("openripper.service.encode", fake_encode)
    monkeypatch.setattr(service, "broadcast", spy_broadcast)
    monkeypatch.setattr(service.backend, "eject", fake_eject)
    monkeypatch.setattr(service.notifications, "emit", fake_emit)
    monkeypatch.setattr(service.metadata, "resolve", fake_metadata)

    # Disc 1 rips, ejects tray immediately, frees optical drive, and starts encoding in background.
    service.backend.label = "DISC_ONE"
    await service.poll_once()
    await asyncio.gather(*list(service._tasks.values()))
    await asyncio.wait_for(encode_started.wait(), timeout=2)
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))

    job1_id = service.database.fetchone("SELECT id FROM jobs WHERE disc_name='DISC_ONE'")["id"]
    assert ejected == ["/dev/sr0"]
    assert ("disc_ready_to_swap", job1_id) in emitted
    assert service._semaphore.active == 0
    assert not service._drive_lock("drive-test").locked()

    # Disc 2 and Disc 3 can rip immediately on the SAME drive while Disc 1 is still encoding!
    service.backend.label = "DISC_TWO"
    await service.poll_once()
    await asyncio.gather(*list(service._tasks.values()))
    job2_id = service.database.fetchone("SELECT id FROM jobs WHERE disc_name='DISC_TWO'")["id"]

    service.backend.label = "DISC_THREE"
    await service.poll_once()
    await asyncio.gather(*list(service._tasks.values()))
    job3_id = service.database.fetchone("SELECT id FROM jobs WHERE disc_name='DISC_THREE'")["id"]

    # Give queued encode tasks a tick to register in EncodeQueue.
    await asyncio.sleep(0)
    overview = service.overview()
    active_by_id = {job["id"]: job for job in overview["active_jobs"]}
    history_ids = {job["id"] for job in overview["history"]}
    assert {job1_id, job2_id, job3_id}.issubset(active_by_id)
    assert not ({job1_id, job2_id, job3_id} & history_ids)
    assert active_by_id[job1_id]["status"] == "encoding"
    assert active_by_id[job2_id]["status"] == "encoding_queued"
    assert active_by_id[job3_id]["status"] == "encoding_queued"
    assert overview["encode_queue"]["active"] == [job1_id]
    assert overview["encode_queue"]["waiting"] == [job2_id, job3_id]
    assert overview["runtime"]["encode_active"] == 1
    assert overview["runtime"]["encode_waiting"] == 2
    assert overview["runtime"]["encode_limit"] == 1

    # Prioritize job3 ahead of job2, then reorder back to [job2, job3].
    prio = await service.prioritize_encode_job(job3_id)
    assert prio["waiting"] == [job3_id, job2_id]
    reordered = await service.reorder_encode_queue([job2_id, job3_id])
    assert reordered["waiting"] == [job2_id, job3_id]

    # Cancel waiting encode job3 cleanly and verify staging cleanup.
    job3_stage = Path(service.database.job_detail(job3_id)["stage_path"])
    await service.cancel_job(job3_id)
    assert service.database.job_detail(job3_id)["status"] == "cancelled"
    assert not job3_stage.exists()
    assert service.encode_queue_snapshot()["waiting"] == [job2_id]

    # Raise encode limit and release gate; job1 and job2 both finish and publish.
    await service.set_max_concurrent_encodes(2)
    assert service.overview()["runtime"]["encode_limit"] == 2
    encode_gate.set()
    await finish(service)

    assert service.database.job_detail(job1_id)["status"] == "complete"
    assert service.database.job_detail(job2_id)["status"] == "complete"
    assert encode_order == [job1_id, job2_id]
    assert any(is_tel and prog >= 0.25 for is_tel, prog in encode_telemetry_ticks)


@pytest.mark.asyncio
async def test_cancel_after_uvrip_returns_removes_only_its_unverified_output(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    real_wait = asyncio.wait

    async def cancel_before_processing_result(tasks, *, timeout):
        done, _ = await real_wait(tasks, timeout=timeout)
        (rip_task,) = done
        output = rip_task.result()
        assert output.read_bytes() == b"test video contents"
        (output.parent / "personal.mkv").write_bytes(b"unrelated movie")
        raise asyncio.CancelledError

    monkeypatch.setattr("openripper.service.asyncio.wait", cancel_before_processing_result)
    await service.poll_once()
    tasks = list(service._tasks.values())
    await asyncio.gather(*tasks, return_exceptions=True)
    (job,) = service.overview()["history"]
    assert job["status"] == "cancelled"
    folder = service.settings.movie_root / "MY_DVD"
    assert [p.name for p in folder.iterdir()] == ["personal.mkv"]
    assert (folder / "personal.mkv").read_bytes() == b"unrelated movie"
