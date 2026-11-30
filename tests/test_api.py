import json
from datetime import UTC, datetime

from openripper.api import websocket_payload


def test_websocket_payload_serializes_database_datetimes() -> None:
    payload = websocket_payload(
        {
            "drives": [{"id": "drive-1", "updated_at": datetime(2026, 7, 25, tzinfo=UTC)}],
            "active_jobs": [],
            "history": [],
        }
    )

    assert payload["drives"][0]["updated_at"] == "2026-07-25T00:00:00+00:00"
    json.dumps(payload)


def test_clear_failures_keeps_files_and_does_not_touch_running_jobs(tmp_path):
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    app = create_app(
        Settings(
            library_root=tmp_path / "library",
            movie_root=tmp_path / "movies",
            tv_root=tmp_path / "tv",
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            simulate=True,
            auto_rip=False,
            compatibility_check=False,
            udev_discovery=False,
            poll_interval=999,
        )
    )
    with TestClient(app) as client:
        client.post("/api/poll")
        db = app.state.database
        drive = client.get("/api/overview").json()["drives"][0]
        partial = tmp_path / "partial.mkv"
        partial.write_bytes(b"keep these bytes")
        for job_id, status in [("bad1", "failed"), ("bad2", "failed"), ("ok", "complete")]:
            db.create_job(
                dict(
                    id=job_id,
                    drive_id=drive["id"],
                    disc_name="Test",
                    fingerprint=job_id,
                    status=status,
                    stage_path=str(tmp_path),
                )
            )
        assert client.post("/api/jobs/ok/dismiss").status_code == 409
        assert client.post("/api/jobs/missing/dismiss").status_code == 404
        assert client.post("/api/jobs/bad1/dismiss").json() == {"cleared": 1}
        assert client.post("/api/jobs/failed/clear").json() == {"cleared": 1}
        assert client.post("/api/jobs/failed/clear").json() == {"cleared": 0}
        overview = client.get("/api/overview").json()
        assert overview["totals"]["failed"] == 0
        assert [j["id"] for j in overview["history"]] == ["ok"]
        assert overview["active_jobs"][0]["status"] == "awaiting_start"
        assert db.job_detail("bad1") is not None
        assert partial.read_bytes() == b"keep these bytes"
    # Windows cannot move an SQLite database while a pooled connection is open.
    (tmp_path / "test.db").rename(tmp_path / "closed.db")


def test_drives_show_compatibility_and_flashing_is_gone(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        poll_interval=999,
        auto_rip=False,
        udev_discovery=False,
        simulate=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        client.post("/api/poll", json={})
        drives = {drive["id"]: drive for drive in client.get("/api/overview").json()["drives"]}
        assert drives["drive-demo-pioneer"]["uhd_status"] == "ready"
        assert drives["drive-demo-lg"]["uhd_status"] == "needs_firmware"
        assert "flash_candidate" not in drives["drive-demo-lg"]

        # Reset stored status so the compatibility endpoint must re-derive it.
        app.state.database.update_drive(
            "drive-demo-lg", uhd_status="unknown", firmware_message=""
        )
        rechecked = client.post("/api/drives/drive-demo-lg/compatibility")
        assert rechecked.status_code == 200
        assert rechecked.json()["uhd_status"] == "needs_firmware"
        assert client.post("/api/drives/drive-demo-lg/firmware/flash", json={}).status_code == 404
        assert client.post("/api/drives/nope/compatibility").status_code == 404


def test_artwork_rejects_symlinks_and_unsafe_job_ids(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    library_root = tmp_path / "library"
    movie_dir = library_root / "Movies" / "Example (2026)"
    movie_dir.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"do-not-serve")
    (movie_dir / "poster.jpg").symlink_to(secret)

    prefs = tmp_path / "config" / "openripper.json"
    cache_dir = prefs.parent / "artwork"
    cache_dir.mkdir(parents=True)
    (cache_dir / "job-symlink.jpg").symlink_to(secret)

    settings = Settings(
        library_root=library_root,
        movie_root=library_root / "Movies",
        tv_root=library_root / "TV",
        database_url=f"sqlite:///{tmp_path / 'art.db'}",
        preferences_path=prefs,
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        db = app.state.database
        db.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        db.create_job(
            {
                "id": "job-symlink",
                "drive_id": "drive-1",
                "disc_name": "EXAMPLE",
                "fingerprint": "fp",
                "media_type": "movie",
                "title": "Example",
                "year": 2026,
                "status": "complete",
            }
        )
        db.update_job("job-symlink", final_path=str(movie_dir))

        assert client.get("/api/jobs/job-symlink/artwork").status_code == 404
        assert client.get("/api/jobs/..%2Fsecret/artwork").status_code == 404


def test_healthz_reports_degraded_when_database_fails(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError

    from openripper.api import create_app
    from openripper.config import Settings

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'health.db'}",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

        def fail_connect(*_args, **_kwargs):
            raise OperationalError("SELECT 1", {}, RuntimeError("database offline"))

        monkeypatch.setattr(app.state.database.engine, "connect", fail_connect)
        response = client.get("/healthz")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "degraded"
        assert body["database_ready"] is False


def test_missing_job_returns_404_on_integration_handoff_endpoints(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'handoff.db'}",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    with TestClient(create_app(settings)) as client:
        start = client.post(
            "/api/jobs/does-not-exist/integration",
            json={
                "provider": "radarr",
                "target_id": 1,
                "files": [{"title_id": 1, "episode_ids": []}],
            },
        )
        assert start.status_code == 404
        check = client.post("/api/jobs/does-not-exist/integration/check")
        assert check.status_code == 404


def test_settings_busy_check_normalizes_paths_before_rejecting(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'busy.db'}",
        preferences_path=tmp_path / "preferences.json",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        db = app.state.database
        db.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        db.create_job(
            {
                "id": "active-job",
                "drive_id": "drive-1",
                "disc_name": "DISC",
                "fingerprint": "fp",
                "status": "ripping",
            }
        )
        values = client.get("/api/settings").json()
        # Equivalent unnormalized path with trailing "/." must not trigger a 409 busy conflict.
        values["library_root"] = f"{values['library_root']}/."
        values["auto_rip"] = True
        response = client.put("/api/settings", json=values)
        assert response.status_code == 200
        assert response.json()["auto_rip"] is True

        # A genuinely different destination path is still blocked while ripping.
        values["library_root"] = str(tmp_path / "other")
        assert client.put("/api/settings", json=values).status_code == 409


def test_index_sets_no_cache_and_ws_accepts_forwarded_host(tmp_path) -> None:
    import pytest
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from openripper import __version__
    from openripper.api import _origin_allowed, create_app
    from openripper.config import Settings

    # Reverse-proxied dashboards match X-Forwarded-Host rather than container Host.
    assert _origin_allowed(
        "https://ripper.example.test",
        "openripper:8080",
        "ripper.example.test",
    )
    assert _origin_allowed(
        "https://ripper.example.test",
        "openripper:8080",
        "ripper.example.test, internal-proxy:8080",
    )
    assert _origin_allowed("http://127.0.0.1:8080", "openripper:8080", None)
    assert not _origin_allowed(
        "https://evil.example.test",
        "openripper:8080",
        "ripper.example.test",
    )

    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'ws.db'}",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    with TestClient(create_app(settings)) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "no-cache" in index.headers.get("cache-control", "")

        overview = client.get("/api/overview").json()
        assert overview["runtime"]["version"] == __version__

        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                "/api/ws",
                headers={
                    "host": "openripper:8080",
                    "x-forwarded-host": "ripper.example.test",
                    "origin": "https://evil.example.test",
                },
            ) as ws,
        ):
            ws.receive_json()
