from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from openripper.db import Database


def test_overview_round_trip(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'openripper.db'}")
    database.initialize()
    database.upsert_drive(
        {
            "id": "drive-1",
            "disc_index": 0,
            "name": "Pioneer",
            "device": "/dev/sr0",
            "disc_name": "MOVIE_2026",
            "state": "ready",
            "status_text": "Disc ready",
        }
    )
    database.create_job(
        {
            "id": "job-1",
            "drive_id": "drive-1",
            "disc_name": "MOVIE_2026",
            "fingerprint": "abc",
            "title": "Movie",
            "year": 2026,
            "status": "needs_review",
        }
    )
    overview = database.overview()
    assert overview["drives"][0]["name"] == "Pioneer"
    assert overview["active_jobs"][0]["id"] == "job-1"
    assert overview["totals"]["all_jobs"] == 1


def test_database_rejects_two_active_jobs_for_one_drive(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'openripper.db'}")
    database.initialize()
    database.upsert_drive(
        {
            "id": "drive-1",
            "disc_index": 0,
            "name": "Pioneer",
            "device": "/dev/sr0",
            "disc_name": "MOVIE",
            "state": "ready",
            "status_text": "Disc ready",
        }
    )
    base = {
        "drive_id": "drive-1",
        "disc_name": "MOVIE",
        "fingerprint": "movie",
        "title": "Movie",
        "status": "scanning",
    }
    database.create_job({"id": "job-1", **base})

    with pytest.raises(IntegrityError):
        database.create_job({"id": "job-2", **base})


def test_publishing_job_does_not_block_new_active_job_on_same_drive(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'openripper.db'}")
    database.initialize()
    database.upsert_drive(
        {
            "id": "drive-1",
            "disc_index": 0,
            "name": "Pioneer",
            "device": "/dev/sr0",
            "disc_name": "DISC_1",
            "state": "ready",
            "status_text": "Disc ready",
        }
    )
    database.create_job(
        {
            "id": "job-publishing",
            "drive_id": "drive-1",
            "disc_name": "DISC_1",
            "fingerprint": "fp-1",
            "status": "publishing",
        }
    )
    database.create_job(
        {
            "id": "job-scanning",
            "drive_id": "drive-1",
            "disc_name": "DISC_2",
            "fingerprint": "fp-2",
            "status": "scanning",
        }
    )
    assert database.job_detail("job-scanning") is not None


def test_sqlite_pragmas_and_legacy_drive_table_upgrade(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy.db"
    # Simulate a pre-0003 SQLite database with NOT NULL firmware columns and a referencing job.
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE drives (
                id VARCHAR(80) PRIMARY KEY,
                disc_index INTEGER NOT NULL,
                name VARCHAR(255) NOT NULL,
                device VARCHAR(255) NOT NULL,
                disc_name VARCHAR(255) NOT NULL,
                state VARCHAR(32) NOT NULL,
                status_text TEXT NOT NULL,
                discovery_source VARCHAR(32) NOT NULL,
                online BOOLEAN NOT NULL,
                firmware_platform VARCHAR(80) NOT NULL,
                firmware_version VARCHAR(80) NOT NULL,
                firmware_date VARCHAR(80) NOT NULL,
                firmware_type VARCHAR(160) NOT NULL,
                libredrive_status VARCHAR(80) NOT NULL,
                uhd_status VARCHAR(32) NOT NULL,
                firmware_message TEXT NOT NULL,
                flash_candidate BOOLEAN NOT NULL,
                flash_profile VARCHAR(120) NOT NULL,
                updated_at DATETIME NOT NULL
            );
            CREATE TABLE jobs (
                id VARCHAR(64) PRIMARY KEY,
                drive_id VARCHAR(80) NOT NULL REFERENCES drives(id) ON DELETE RESTRICT,
                disc_name VARCHAR(255) NOT NULL,
                fingerprint VARCHAR(128) NOT NULL,
                media_type VARCHAR(24) NOT NULL,
                title VARCHAR(255) NOT NULL,
                year INTEGER,
                season INTEGER,
                episode_start INTEGER,
                edition VARCHAR(160) NOT NULL,
                status VARCHAR(32) NOT NULL,
                progress FLOAT NOT NULL,
                metadata_confidence FLOAT NOT NULL,
                stage_path TEXT NOT NULL,
                final_path TEXT NOT NULL,
                error TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                started_at DATETIME,
                completed_at DATETIME
            );
            CREATE UNIQUE INDEX jobs_one_active_per_drive_idx
                ON jobs (drive_id)
                WHERE status IN ('scanning','queued','ripping','publishing');
            INSERT INTO drives VALUES (
                'drive-1', 0, 'Pioneer', '/dev/sr0', '', 'empty', '', 'makemkv', 1,
                'MT1959', '1.02', '2020-01-01', 'BD', 'Enabled', 'ready', 'ok', 0, '',
                '2026-01-01T00:00:00+00:00'
            );
            INSERT INTO jobs VALUES (
                'job-old', 'drive-1', 'DISC', 'fp', 'movie', 'Movie', 2020, NULL, NULL,
                '', 'publishing', 100.0, 1.0, '', '', '', '2026-01-01T00:00:00+00:00', NULL, NULL
            );
            """
        )
    finally:
        con.close()

    database = Database(f"sqlite:///{db_path}")
    database.initialize()
    try:
        fk = database.fetchone("PRAGMA foreign_keys")
        journal = database.fetchone("PRAGMA journal_mode")
        assert fk is not None and next(iter(fk.values())) == 1
        assert journal is not None and str(next(iter(journal.values()))).lower() == "wal"

        # Foreign-key enforcement rejects jobs referencing a missing drive.
        with pytest.raises(IntegrityError):
            database.create_job(
                {
                    "id": "orphan-job",
                    "drive_id": "missing-drive",
                    "disc_name": "DISC",
                    "fingerprint": "fp-orphan",
                    "status": "queued",
                }
            )

        # Upserting a new drive succeeds now that pre-0003 NOT NULL columns were dropped.
        database.upsert_drive(
            {"id": "drive-2", "disc_index": 1, "name": "LG", "device": "/dev/sr1"}
        )
        # Rebuilt active index allows a new scanning job while job-old is publishing.
        database.create_job(
            {
                "id": "job-new",
                "drive_id": "drive-1",
                "disc_name": "DISC2",
                "fingerprint": "fp2",
                "status": "scanning",
            }
        )
    finally:
        database.engine.dispose()


def test_alembic_upgrade_head_on_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    db_url = f"sqlite:///{tmp_path / 'alembic.db'}"
    monkeypatch.setenv("OPENRIPPER_DATABASE_URL", db_url)
    repo_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    command.upgrade(cfg, "head")

    database = Database(db_url)
    try:
        version_row = database.fetchone("SELECT version_num FROM alembic_version")
        assert version_row == {"version_num": "0005_notification_deliveries"}
        assert "notification_deliveries" in inspect(database.engine).get_table_names()
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-pub",
                "drive_id": "drive-1",
                "disc_name": "D1",
                "fingerprint": "f1",
                "status": "publishing",
            }
        )
        database.create_job(
            {
                "id": "job-rip",
                "drive_id": "drive-1",
                "disc_name": "D2",
                "fingerprint": "f2",
                "status": "ripping",
            }
        )
        database.record_notification_delivery(
            "webhook",
            "job_completed",
            job_id="job-pub",
            target="https://hooks.example.com/rip",
            status="sent",
            http_status=200,
            attempts=1,
        )
        assert len(database.recent_notification_deliveries()) == 1
    finally:
        database.engine.dispose()

    command.downgrade(cfg, "0004_active_index")
    database = Database(db_url)
    try:
        assert "notification_deliveries" not in inspect(database.engine).get_table_names()
    finally:
        database.engine.dispose()

    command.upgrade(cfg, "head")
    database = Database(db_url)
    try:
        assert "notification_deliveries" in inspect(database.engine).get_table_names()
    finally:
        database.engine.dispose()


def test_create_job_persists_initial_season(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'season.db'}")
    database.initialize()
    try:
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-tv",
                "drive_id": "drive-1",
                "disc_name": "GOTUHD_S4_D1_B5",
                "fingerprint": "fp-got-s4",
                "media_type": "tv",
                "title": "Game of Thrones",
                "season": 4,
                "status": "scanning",
            }
        )
        detail = database.job_detail("job-tv")
        assert detail is not None
        assert detail["season"] == 4
    finally:
        database.engine.dispose()


def test_notification_deliveries_ordering_limit_and_job_delete_sets_null(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'deliveries.db'}")
    database.initialize()
    try:
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-1",
                "drive_id": "drive-1",
                "disc_name": "MOVIE",
                "fingerprint": "fp",
                "status": "complete",
            }
        )
        first = database.record_notification_delivery(
            "webhook",
            "rip_started",
            job_id="job-1",
            target="https://hooks.example.com/notify?token=REDACTED",
            status="sent",
            http_status=204,
            attempts=1,
        )
        second = database.record_notification_delivery(
            "home_assistant",
            "job_completed",
            job_id="job-1",
            target="http://ha.local:8123/api/events/openripper_job_completed",
            status="failed",
            http_status=503,
            attempts=3,
            error="HTTP 503",
        )
        third = database.record_notification_delivery(
            "webhook",
            "storage_warning",
            job_id=None,
            target="https://hooks.example.com/notify?token=REDACTED",
            status="sent",
            http_status=200,
            attempts=2,
        )

        recent = database.recent_notification_deliveries(limit=2)
        assert [row["id"] for row in recent] == [third["id"], second["id"]]
        assert recent[1]["http_status"] == 503
        assert recent[1]["attempts"] == 3
        assert recent[1]["error"] == "HTTP 503"

        # Deleting the job must keep delivery audit rows with job_id cleared via ON DELETE SET NULL.
        database.execute("DELETE FROM jobs WHERE id = ?", ("job-1",))
        all_rows = database.recent_notification_deliveries(limit=10)
        assert len(all_rows) == 3
        by_id = {row["id"]: row for row in all_rows}
        assert by_id[first["id"]]["job_id"] is None
        assert by_id[second["id"]]["job_id"] is None
    finally:
        database.engine.dispose()


def test_job_detail_keeps_latest_handoff_event_past_100_events(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'handoff.db'}")
    database.initialize()
    try:
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-1",
                "drive_id": "drive-1",
                "disc_name": "MOVIE",
                "fingerprint": "fp",
                "status": "complete",
            }
        )
        database.add_event(
            "Library handoff: Importing files",
            job_id="job-1",
            details={"integration": "radarr", "status": "running", "command_id": 42},
        )
        for index in range(105):
            database.add_event(f"Progress tick {index}", job_id="job-1")

        detail = database.job_detail("job-1")
        assert detail is not None
        assert len(detail["events"]) == 100
        assert detail["latest_handoff_event"] is not None
        assert detail["latest_handoff_event"]["details"]["command_id"] == 42
    finally:
        database.engine.dispose()
