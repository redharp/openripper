import asyncio
from pathlib import Path

import httpx
import pytest
from test_autorip import FastBackend

from openripper.api import create_app
from openripper.config import Settings

DISCARD = "/api/jobs/reviews/discard"


@pytest.fixture
async def reviews(tmp_path):
    settings = Settings(
        library_root=tmp_path,
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        simulate=True,
        output_mode="library",
        compatibility_check=False,
        auto_rip=True,
    )
    app = create_app(settings, FastBackend())
    service = app.state.service
    db = service.database
    db.initialize()
    (drive,) = await service.backend.list_drives()
    db.upsert_drive(drive.to_dict())
    for job_id in ("first", "second", "other"):
        stage = service.staging_folder(drive.id, "movie", job_id)
        db.create_job(
            dict(
                id=job_id,
                drive_id=drive.id,
                disc_name=drive.disc_name if job_id == "first" else job_id.upper(),
                fingerprint=job_id,
                status="needs_review",
                stage_path=str(stage),
                title=job_id.title(),
            )
        )
        db.replace_titles(job_id, [{"index": 0, "selected": True, "duration_seconds": 7200}])
        stage.mkdir(parents=True)
        video = stage / "title_00.mkv"
        video.write_bytes(job_id.encode())
        db.execute("UPDATE titles SET ripped_path=? WHERE job_id=?", (str(video), job_id))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield service, client
    finally:
        await service.stop()
        db.engine.dispose()


async def test_discard_keeps_files_blocks_stale_publication_and_ignores_loaded_disc(reviews):
    service, client = reviews
    db = service.database
    before = db.job_detail("first")
    source = Path(before["titles"][0]["ripped_path"])
    await service.poll_once()
    response = await client.post(DISCARD, json={"job_ids": ["first"]})
    assert response.json() == {"cleared": 1}
    await service.poll_once()
    for group in ("active_jobs", "history"):
        assert {job["id"] for job in service.overview()[group]} == {"second", "other"}
    stale_edit = await client.post(
        "/api/jobs/first/metadata", json={"title": "Renamed", "media_type": "movie"}
    )
    assert stale_edit.status_code == 409
    for publish in (service.publish_job, service._publish_automatically, service.complete_disc):
        with pytest.raises(ValueError, match="Discarded"):
            await publish("first")
    assert db.job_detail("first")["status"] == "dismissed"
    assert source.read_bytes() == b"first"
    assert not list(service.settings.movie_root.rglob("*.mkv"))
    service.backend.label = "A_DIFFERENT_DISC"
    service.settings.auto_rip = False
    await service.poll_once()
    assert any(j["disc_name"] == service.backend.label for j in service.overview()["active_jobs"])


async def test_explicit_cleanup_removes_only_selected_stages(reviews):
    service, client = reviews
    db = service.database
    first, second, other = (
        Path(db.job_detail(job_id)["stage_path"]) for job_id in ("first", "second", "other")
    )
    sibling = first.with_name("first.attempts")
    sibling.mkdir()
    (sibling / "notes").write_text("preserve")
    library = service.settings.movie_root / "published.mkv"
    library.parent.mkdir()
    library.write_bytes(b"published")
    db.execute("UPDATE titles SET ripped_path=? WHERE job_id='second'", (str(library),))
    response = await client.post(
        DISCARD, json={"job_ids": ["second", "first"], "delete_staged": True}
    )
    assert response.json() == {"cleared": 2}
    assert not first.exists() and not second.exists()
    assert db.job_detail("first")["titles"][0]["ripped_path"] == ""
    assert db.job_detail("second")["titles"][0]["ripped_path"] == str(library)
    assert library.read_bytes() == b"published"
    assert (sibling / "notes").read_text() == "preserve"
    assert (other / "title_00.mkv").read_bytes() == b"other"
    assert db.job_detail("other")["status"] == "needs_review"


@pytest.mark.parametrize("case", ["direct", "sibling", "untrusted", "symlink", "parent", "nested"])
async def test_cleanup_warns_and_keeps_unsafe_or_redirected_paths(reviews, tmp_path, case):
    service, client = reviews
    db = service.database
    stage = Path(db.job_detail("first")["stage_path"])
    library = service.settings.movie_root
    library.mkdir()
    if case == "direct":
        stage = library
    elif case == "sibling":
        stage = stage.with_name("other")
    elif case == "untrusted":
        stage = library / ".openripper-staging" / "first"
        stage.mkdir(parents=True)
    else:
        try:
            if case == "nested":
                (stage / "link").symlink_to(library, target_is_directory=True)
            else:
                redirect = stage.parent if case == "parent" else stage
                redirect.rename(tmp_path / "original")
                redirect.symlink_to(library, target_is_directory=True)
                stage.mkdir(exist_ok=True)
        except OSError as exc:
            pytest.skip(f"Creating symlinks requires permission on this system: {exc}")
    protected = stage / "protected.mkv"
    protected.write_bytes(b"keep")
    db.update_job("first", stage_path=str(stage))
    response = await client.post(DISCARD, json={"job_ids": ["first"], "delete_staged": True})
    assert response.json()["cleared"] == 1
    assert response.json()["warnings"]
    assert protected.read_bytes() == b"keep"
    assert db.job_detail("first")["stage_path"] == str(stage)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"job_ids": []}, 422),
        ({"job_ids": ["first"], "delete_staged": "yes"}, 422),
        ({"job_ids": ["first", "first"]}, 409),
        ({"job_ids": ["first", "missing"]}, 404),
        ({"job_ids": ["first", "second"]}, 409),
    ],
)
async def test_invalid_selection_never_partially_clears_reviews(reviews, payload, expected):
    service, client = reviews
    db = service.database
    db.update_job("second", status="complete")
    response = await client.post(DISCARD, json={"delete_staged": True, **payload})
    assert response.status_code == expected
    if expected == 404:
        assert "missing" not in service._job_locks
    assert db.job_detail("second")["status"] == "complete"
    first = db.job_detail("first")
    assert first["status"] == "needs_review"
    assert Path(first["titles"][0]["ripped_path"]).read_bytes() == b"first"


async def test_overlapping_discards_revalidate_after_waiting_for_metadata_lock(reviews):
    service, client = reviews
    async with service._job_lock("second"):
        calls = [
            asyncio.create_task(client.post(DISCARD, json={"job_ids": ids}))
            for ids in (["first", "second"], ["second", "first"])
        ]
        await asyncio.sleep(0)
        assert all(not call.done() for call in calls)
        service.database.update_job("second", status="publishing")
    async with asyncio.timeout(3):
        responses = await asyncio.gather(*calls)
    assert all(response.status_code == 409 for response in responses)
    assert service.database.job_detail("first")["status"] == "needs_review"
    assert service.database.job_detail("second")["status"] == "publishing"


async def test_cleanup_database_error_warns_without_reopening_discarded_jobs(reviews):
    service, client = reviews
    db = service.database
    db.execute(
        """
        CREATE TRIGGER deny_path_reset BEFORE UPDATE OF stage_path ON jobs
        WHEN OLD.id = 'first' BEGIN SELECT RAISE(ABORT, 'path locked'); END
        """
    )
    response = await client.post(
        DISCARD, json={"job_ids": ["first", "second"], "delete_staged": True}
    )
    assert response.json()["cleared"] == 2
    assert len(response.json()["warnings"]) == 1
    assert db.job_detail("first")["status"] == "dismissed"
    assert db.job_detail("second")["stage_path"] == ""


@pytest.mark.parametrize("reference", ["stage_path", "final_path", "ripped_path"])
async def test_cleanup_preserves_files_also_referenced_by_another_job(reviews, reference):
    service, client = reviews
    db = service.database
    source = Path(db.job_detail("first")["titles"][0]["ripped_path"])
    if reference == "ripped_path":
        db.execute("UPDATE titles SET ripped_path=? WHERE job_id='other'", (str(source),))
    else:
        db.update_job("other", **{reference: str(source.parent)})
    response = await client.post(DISCARD, json={"job_ids": ["first"], "delete_staged": True})
    assert response.json()["warnings"]
    assert source.read_bytes() == b"first"
