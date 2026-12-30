import httpx
import pytest

from openripper.api import create_app
from openripper.config import Settings


@pytest.fixture
async def history(tmp_path):
    app = create_app(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            preferences_path=tmp_path / "prefs.json",
            library_root=tmp_path / "library",
            simulate=True,
            auto_rip=False,
        )
    )
    db = app.state.database
    db.initialize()
    db.upsert_drive({"id": "drive", "disc_index": 0, "name": "Test drive"})
    for status in ("cancelled", "failed", "complete", "ripping", "needs_review"):
        folder = tmp_path / status
        folder.mkdir()
        (folder / "movie.mkv").write_bytes(status.encode())
        db.create_job(
            {
                "id": f"job-{status}",
                "drive_id": "drive",
                "disc_name": "Disc",
                "fingerprint": f"fingerprint-{status}",
                "status": status,
                "stage_path": str(folder),
            }
        )
    db.update_job("job-complete", final_path=str(tmp_path / "complete" / "movie.mkv"))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, db
    finally:
        db.engine.dispose()


async def test_dismiss_cancelled_hides_only_that_entry_and_keeps_staged_media(history, tmp_path):
    client, db = history
    url = "/api/jobs/job-cancelled/dismiss"
    assert (await client.post(url)).json() == {"cleared": 1}
    assert (await client.post(url)).status_code == 409
    assert (await client.post("/api/jobs/missing/dismiss")).status_code == 404
    for status in ("complete", "ripping", "needs_review"):
        assert (await client.post(f"/api/jobs/job-{status}/dismiss")).status_code == 409

    snapshot = (await client.get("/api/overview")).json()
    assert {j["status"] for j in snapshot["history"]} == {"failed", "complete", "needs_review"}
    assert db.job_detail("job-cancelled")["status"] == "dismissed"
    assert (tmp_path / "cancelled" / "movie.mkv").read_bytes() == b"cancelled"


async def test_bulk_clear_preserves_running_review_completed_and_all_files(history, tmp_path):
    client, db = history
    assert db.overview()["totals"]["cancelled"] == 1
    url = "/api/jobs/terminal/clear"
    assert (await client.post(url)).json() == {"cleared": 2}
    assert (await client.post(url)).json() == {"cleared": 0}

    snapshot = (await client.get("/api/overview")).json()
    assert {j["status"] for j in snapshot["active_jobs"]} == {"ripping", "needs_review"}
    assert {j["status"] for j in snapshot["history"]} == {"complete", "needs_review"}
    assert snapshot["totals"]["failed"] == 0
    assert snapshot["totals"]["cancelled"] == 0
    assert snapshot["totals"]["completed"] == 1
    assert db.job_detail("job-complete")["fingerprint"] == "fingerprint-complete"
    for status in ("cancelled", "failed", "complete", "ripping", "needs_review"):
        assert (tmp_path / status / "movie.mkv").read_bytes() == status.encode()


async def test_legacy_clear_failed_leaves_cancelled_jobs_visible(history):
    client, db = history
    assert (await client.post("/api/jobs/failed/clear")).json() == {"cleared": 1}
    assert db.job_detail("job-cancelled")["status"] == "cancelled"
    assert db.job_detail("job-failed")["status"] == "dismissed"
    assert (await client.post("/api/jobs/terminal/clear")).json() == {"cleared": 1}
