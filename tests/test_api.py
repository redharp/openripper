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


def _make_settings(tmp_path, name="api"):
    from openripper.config import Settings

    return Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "library" / "Movies",
        tv_root=tmp_path / "library" / "TV",
        database_url=f"sqlite:///{tmp_path / f'{name}.db'}",
        preferences_path=tmp_path / "preferences.json",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )


def test_settings_allows_min_free_gb_and_encode_limit_while_busy_and_preserves_configs(
    tmp_path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app

    settings = _make_settings(tmp_path, "busy-limits")
    app = create_app(settings)
    encode_limits: list[int] = []

    async def set_encode_limit(limit: int) -> None:
        encode_limits.append(limit)

    monkeypatch.setattr(
        app.state.service, "set_max_concurrent_encodes", set_encode_limit, raising=False
    )

    with TestClient(app) as client:
        # Save a media server and notification first to ensure PUT /api/settings keeps them.
        assert (
            client.put(
                "/api/media-servers/jellyfin",
                json={
                    "enabled": True,
                    "url": "http://jf.local:8096",
                    "api_key": "jf-keep-key",
                },
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/notifications/webhook",
                json={
                    "enabled": True,
                    "url": "https://hooks.local/events",
                    "secret": "wh-keep-secret",
                },
            ).status_code
            == 200
        )

        db = app.state.database
        db.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        db.create_job(
            {
                "id": "rip-active",
                "drive_id": "drive-1",
                "disc_name": "DISC",
                "fingerprint": "fp-1",
                "status": "ripping",
            }
        )

        values = client.get("/api/settings").json()
        values["min_free_gb"] = 18.5
        values["max_concurrent_encodes"] = 3
        saved = client.put("/api/settings", json=values)
        assert saved.status_code == 200, saved.text
        assert saved.json()["min_free_gb"] == 18.5
        assert saved.json()["max_concurrent_encodes"] == 3
        assert encode_limits == [3]

        persisted = json.loads(settings.preferences_path.read_text(encoding="utf-8"))
        assert persisted["min_free_gb"] == 18.5
        assert persisted["max_concurrent_encodes"] == 3
        assert persisted["media_servers"]["jellyfin"]["api_key"] == "jf-keep-key"
        assert persisted["notifications"]["webhook"]["secret"] == "wh-keep-secret"

        # Invalid ranges must be rejected with 422.
        assert client.put("/api/settings", json={**values, "min_free_gb": -1.0}).status_code == 422
        assert (
            client.put("/api/settings", json={**values, "min_free_gb": 10001.0}).status_code == 422
        )
        assert (
            client.put("/api/settings", json={**values, "max_concurrent_encodes": 0}).status_code
            == 422
        )
        assert (
            client.put("/api/settings", json={**values, "max_concurrent_encodes": 9}).status_code
            == 422
        )


def test_storage_endpoint_uses_fallback_and_delegates_to_service_summary(
    tmp_path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app

    settings = _make_settings(tmp_path, "storage")
    settings.library_root.mkdir(parents=True, exist_ok=True)
    settings.movie_root.mkdir(parents=True, exist_ok=True)
    settings.tv_root.mkdir(parents=True, exist_ok=True)
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get("/api/storage")
        assert response.status_code == 200
        body = response.json()
        assert {"library", "movies", "tv"}.issubset(body.keys())
        assert body["library"]["path"] == str(settings.library_root)
        assert isinstance(body["library"]["ok"], bool)

        custom = {
            "movies": {
                "path": "/mnt/nas/Movies",
                "ok": False,
                "status": "unmounted",
                "free_bytes": None,
                "total_bytes": None,
                "message": "Share unavailable",
            }
        }
        monkeypatch.setattr(app.state.service, "storage_summary", lambda: custom, raising=False)
        delegated = client.get("/api/storage")
        assert delegated.status_code == 200
        assert delegated.json() == custom


def test_media_servers_crud_redaction_url_safety_and_test_endpoint(tmp_path, monkeypatch) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings

    settings = _make_settings(tmp_path, "media-servers")
    app = create_app(settings)
    seen_requests: list[httpx.Request] = []
    status_code = 200

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path.endswith("/System/Info"):
            return httpx.Response(
                status_code,
                json={"ServerName": "Home Jellyfin", "Version": "10.10.3"},
            )
        return httpx.Response(
            status_code,
            json={"MediaContainer": {"friendlyName": "Living Room Plex", "version": "1.41.0"}},
        )

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.media_servers.httpx.AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )

    with TestClient(app) as client:
        initial = client.get("/api/media-servers")
        assert initial.status_code == 200
        assert set(initial.json().keys()) == {"jellyfin", "plex"}
        assert initial.json()["jellyfin"]["key_configured"] is False
        assert "api_key" not in initial.text

        # Unknown provider rejected.
        assert client.put("/api/media-servers/emby", json={"enabled": False}).status_code == 404
        assert (
            client.post("/api/media-servers/emby/test", json={"enabled": False}).status_code == 404
        )

        # Save Jellyfin with key and path mapping.
        saved = client.put(
            "/api/media-servers/jellyfin",
            json={
                "enabled": True,
                "url": "http://jellyfin.local:8096/",
                "api_key": "super-secret-jf-key",
                "local_path": "/media/library",
                "remote_path": "/data/media",
            },
        )
        assert saved.status_code == 200
        assert "super-secret-jf-key" not in saved.text
        assert saved.json() == {
            "enabled": True,
            "url": "http://jellyfin.local:8096",
            "local_path": "/media/library",
            "remote_path": "/data/media",
            "key_configured": True,
        }

        # Re-saving same URL without api_key keeps saved key intact.
        resaved = client.put(
            "/api/media-servers/jellyfin",
            json={
                "enabled": True,
                "url": "http://jellyfin.local:8096",
                "local_path": "/media/library",
                "remote_path": "/data/media",
            },
        )
        assert resaved.status_code == 200
        assert resaved.json()["key_configured"] is True

        # Changing URL without providing a new key must drop saved key and fail validation.
        changed = client.put(
            "/api/media-servers/jellyfin",
            json={"enabled": True, "url": "http://evil.local:8096"},
        )
        assert changed.status_code == 422
        assert settings.media_servers["jellyfin"]["url"] == "http://jellyfin.local:8096"

        # Testing a new URL without a new key must NOT transmit the saved key.
        bad_test = client.post(
            "/api/media-servers/jellyfin/test",
            json={"enabled": False, "url": "http://evil.local:8096"},
        )
        assert bad_test.status_code == 422
        assert seen_requests == []

        # Testing the saved URL transmits the saved key and returns server info.
        ok_test = client.post(
            "/api/media-servers/jellyfin/test",
            json={"enabled": True, "url": "http://jellyfin.local:8096"},
        )
        assert ok_test.status_code == 200
        assert ok_test.json() == {
            "provider": "jellyfin",
            "name": "Home Jellyfin",
            "version": "10.10.3",
        }
        assert seen_requests[-1].headers["X-Emby-Token"] == "super-secret-jf-key"

        # Auth error from upstream maps to 422 without leaking the API key.
        status_code = 401
        failed_test = client.post(
            "/api/media-servers/jellyfin/test",
            json={"enabled": True, "url": "http://jellyfin.local:8096"},
        )
        assert failed_test.status_code == 422
        assert "super-secret-jf-key" not in failed_test.text
        status_code = 200

        # Plex save + test + reload from preferences.json.
        plex_save = client.put(
            "/api/media-servers/plex",
            json={
                "enabled": True,
                "url": "http://plex.local:32400",
                "api_key": "plex-secret-token",
            },
        )
        assert plex_save.status_code == 200
        assert "plex-secret-token" not in plex_save.text
        plex_test = client.post(
            "/api/media-servers/plex/test",
            json={"enabled": True, "url": "http://plex.local:32400"},
        )
        assert plex_test.status_code == 200
        assert plex_test.json()["name"] == "Living Room Plex"
        assert seen_requests[-1].headers["X-Plex-Token"] == "plex-secret-token"

        monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(settings.preferences_path))
        reloaded = Settings.from_env()
        assert reloaded.media_servers["jellyfin"]["api_key"] == "super-secret-jf-key"
        assert reloaded.media_servers["plex"]["api_key"] == "plex-secret-token"

        # Clear key clears stored credentials.
        cleared = client.put(
            "/api/media-servers/jellyfin",
            json={"enabled": False, "url": "http://jellyfin.local:8096", "clear_api_key": True},
        )
        assert cleared.status_code == 200
        assert cleared.json()["key_configured"] is False


def test_notifications_crud_redaction_url_safety_test_and_history(tmp_path, monkeypatch) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from openripper.api import create_app
    from openripper.config import Settings
    from openripper.notifications import NOTIFICATION_EVENTS

    settings = _make_settings(tmp_path, "notifications")
    app = create_app(settings)
    seen_requests: list[httpx.Request] = []
    next_status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(next_status, json={"ok": next_status < 400})

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.notifications.httpx.AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )

    with TestClient(app) as client:
        listing = client.get("/api/notifications")
        assert listing.status_code == 200
        assert set(listing.json()["providers"].keys()) == {"webhook", "home_assistant"}
        assert listing.json()["events"] == list(NOTIFICATION_EVENTS)

        assert client.put("/api/notifications/slack", json={"enabled": False}).status_code == 404
        assert (
            client.post("/api/notifications/slack/test", json={"enabled": False}).status_code == 404
        )

        # Save webhook with query secret and HMAC secret: both must be redacted in public output.
        saved_wh = client.put(
            "/api/notifications/webhook",
            json={
                "enabled": True,
                "url": "https://hooks.local/notify?token=query-secret-val",
                "secret": "hmac-secret-val",
                "events": {"rip_started": False, "job_completed": True},
            },
        )
        assert saved_wh.status_code == 200
        assert "query-secret-val" not in saved_wh.text
        assert "hmac-secret-val" not in saved_wh.text
        wh_body = saved_wh.json()
        assert wh_body["url"] == "https://hooks.local/notify?token=REDACTED"
        assert wh_body["secret_configured"] is True
        assert wh_body["events"]["rip_started"] is False
        assert wh_body["events"]["job_completed"] is True

        # Re-saving with the echoed redacted URL preserves the real URL and HMAC secret.
        resaved_wh = client.put(
            "/api/notifications/webhook",
            json={
                "enabled": True,
                "url": wh_body["url"],
                "events": {"storage_warning": False},
            },
        )
        assert resaved_wh.status_code == 200
        assert settings.notifications["webhook"]["url"] == (
            "https://hooks.local/notify?token=query-secret-val"
        )
        assert settings.notifications["webhook"]["secret"] == "hmac-secret-val"
        assert resaved_wh.json()["events"]["rip_started"] is False
        assert resaved_wh.json()["events"]["storage_warning"] is False

        # Changing URL on test must NEVER send the saved HMAC secret to the new host.
        evil_test = client.post(
            "/api/notifications/webhook/test",
            json={"enabled": True, "url": "https://evil.local/capture"},
        )
        assert evil_test.status_code == 200
        assert evil_test.json()["ok"] is True
        assert str(seen_requests[-1].url) == "https://evil.local/capture"
        assert "X-OpenRipper-Signature" not in seen_requests[-1].headers

        # Testing the saved webhook (using redacted URL echo) uses the real URL and signature.
        wh_test = client.post(
            "/api/notifications/webhook/test",
            json={"enabled": True, "url": wh_body["url"]},
        )
        assert wh_test.status_code == 200
        assert wh_test.json()["ok"] is True
        assert str(seen_requests[-1].url) == "https://hooks.local/notify?token=query-secret-val"
        assert seen_requests[-1].headers["X-OpenRipper-Signature"].startswith("sha256=")

        # Home Assistant persists "token" key (matching config.py) and sends Bearer auth.
        saved_ha = client.put(
            "/api/notifications/home_assistant",
            json={
                "enabled": True,
                "url": "http://ha.local:8123/",
                "secret": "ha-llat-secret",
                "event_prefix": "ripper",
            },
        )
        assert saved_ha.status_code == 200
        assert "ha-llat-secret" not in saved_ha.text
        assert saved_ha.json()["secret_configured"] is True
        assert saved_ha.json()["event_prefix"] == "ripper"

        persisted = json.loads(settings.preferences_path.read_text(encoding="utf-8"))
        assert persisted["notifications"]["home_assistant"]["token"] == "ha-llat-secret"
        assert "secret" not in persisted["notifications"]["home_assistant"]
        assert persisted["notifications"]["webhook"]["secret"] == "hmac-secret-val"

        monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(settings.preferences_path))
        reloaded = Settings.from_env()
        assert reloaded.notifications["home_assistant"]["token"] == "ha-llat-secret"
        assert reloaded.notifications["webhook"]["secret"] == "hmac-secret-val"

        # Failed upstream returns ok=False and records history with redacted target.
        next_status = 500
        ha_test = client.post(
            "/api/notifications/home_assistant/test",
            json={"enabled": True, "url": "http://ha.local:8123"},
        )
        assert ha_test.status_code == 200
        assert ha_test.json()["ok"] is False
        assert ha_test.json()["status_code"] == 500
        assert seen_requests[-1].headers["Authorization"] == "Bearer ha-llat-secret"
        assert str(seen_requests[-1].url) == "http://ha.local:8123/api/events/ripper_test"

        # History endpoint lists recent deliveries without exposing query secrets.
        history = client.get("/api/notifications/history")
        assert history.status_code == 200
        entries = history.json()
        assert len(entries) == 3
        assert entries[0]["provider"] == "home_assistant"
        assert entries[0]["status"] == "failed"
        assert "query-secret-val" not in history.text
        assert "ha-llat-secret" not in history.text
        assert "hmac-secret-val" not in history.text

        # Clearing secret removes token.
        cleared_ha = client.put(
            "/api/notifications/home_assistant",
            json={"enabled": False, "url": "http://ha.local:8123", "clear_secret": True},
        )
        assert cleared_ha.status_code == 200
        assert cleared_ha.json()["secret_configured"] is False


def test_encode_queue_endpoints_and_error_mapping(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app

    app = create_app(_make_settings(tmp_path, "encode-queue"))
    queue_state = {
        "limit": 2,
        "active_count": 1,
        "waiting_count": 2,
        "active": [{"job_id": "job-1"}],
        "waiting": [{"job_id": "job-2", "position": 1}, {"job_id": "job-3", "position": 2}],
    }

    async def reorder(job_ids: list[str]) -> dict:
        if "bad" in job_ids:
            raise ValueError("Unknown waiting job")
        queue_state["waiting"] = [
            {"job_id": jid, "position": idx + 1} for idx, jid in enumerate(job_ids)
        ]
        return queue_state

    async def prioritize(job_id: str) -> dict:
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "job-1":
            raise ValueError("Job is already encoding")
        queue_state["waiting"] = [
            {"job_id": job_id, "position": 1},
            {"job_id": "job-2", "position": 2},
        ]
        return queue_state

    monkeypatch.setattr(
        app.state.service, "encode_queue_snapshot", lambda: queue_state, raising=False
    )
    monkeypatch.setattr(app.state.service, "reorder_encode_queue", reorder, raising=False)
    monkeypatch.setattr(app.state.service, "prioritize_encode_job", prioritize, raising=False)

    with TestClient(app) as client:
        snap = client.get("/api/encode-queue")
        assert snap.status_code == 200
        assert snap.json()["waiting"][0]["job_id"] == "job-2"

        reordered = client.post("/api/encode-queue/reorder", json={"job_ids": ["job-3", "job-2"]})
        assert reordered.status_code == 200
        assert [j["job_id"] for j in reordered.json()["waiting"]] == ["job-3", "job-2"]

        assert client.post("/api/encode-queue/reorder", json={"job_ids": []}).status_code == 422
        assert (
            client.post("/api/encode-queue/reorder", json={"job_ids": ["bad"]}).status_code == 409
        )

        prioritized = client.post("/api/encode-queue/job-3/prioritize")
        assert prioritized.status_code == 200
        assert prioritized.json()["waiting"][0]["job_id"] == "job-3"
        assert client.post("/api/encode-queue/missing/prioritize").status_code == 404
        assert client.post("/api/encode-queue/job-1/prioritize").status_code == 409


def test_duplicate_disc_endpoints_and_job_detail_duplicate_info(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import IntegrityError

    from openripper.api import create_app

    app = create_app(_make_settings(tmp_path, "duplicates"))
    skip_calls: list[tuple[str, bool]] = []
    dup_payload = {
        "duplicate_job_id": "prev-job",
        "duplicate_title": "The Matrix",
        "duplicate_final_path": "/media/library/Movies/The Matrix (1999)",
        "duplicate_completed_at": "2026-12-01T12:00:00+00:00",
    }

    def duplicate_info(job: dict) -> dict | None:
        return dup_payload if job["id"] == "dup-job" else None

    async def skip_duplicate(job_id: str, *, eject: bool = True) -> dict:
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "normal-job":
            raise ValueError("Job is not waiting for duplicate confirmation")
        skip_calls.append((job_id, eject))
        return {"job_id": job_id, "status": "cancelled", "ejected": eject}

    async def rerip_duplicate(job_id: str) -> dict:
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "normal-job":
            raise ValueError("Job is not a duplicate")
        if job_id == "conflict-job":
            raise IntegrityError("INSERT", {}, RuntimeError("drive busy"))
        return {"job_id": job_id, "status": "queued"}

    monkeypatch.setattr(app.state.service, "duplicate_info_for_job", duplicate_info, raising=False)
    monkeypatch.setattr(app.state.service, "skip_duplicate_job", skip_duplicate, raising=False)
    monkeypatch.setattr(app.state.service, "rerip_duplicate_job", rerip_duplicate, raising=False)

    with TestClient(app) as client:
        db = app.state.database
        db.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        for jid, status in [("dup-job", "needs_review"), ("normal-job", "complete")]:
            db.create_job(
                {
                    "id": jid,
                    "drive_id": "drive-1",
                    "disc_name": "THE_MATRIX",
                    "fingerprint": "fp-matrix",
                    "status": status,
                }
            )

        dup_detail = client.get("/api/jobs/dup-job")
        assert dup_detail.status_code == 200
        assert dup_detail.json()["duplicate_info"] == dup_payload

        normal_detail = client.get("/api/jobs/normal-job")
        assert normal_detail.status_code == 200
        assert "duplicate_info" not in normal_detail.json()

        # Skip with omitted body defaults eject=True; explicit eject=False is respected.
        r1 = client.post("/api/jobs/dup-job/duplicate/skip")
        assert r1.status_code == 200
        assert r1.json() == {"job_id": "dup-job", "status": "cancelled", "ejected": True}
        r2 = client.post("/api/jobs/dup-job/duplicate/skip", json={"eject": False})
        assert r2.status_code == 200
        assert r2.json() == {"job_id": "dup-job", "status": "cancelled", "ejected": False}
        assert skip_calls == [("dup-job", True), ("dup-job", False)]
        assert client.post("/api/jobs/missing/duplicate/skip").status_code == 404
        assert client.post("/api/jobs/normal-job/duplicate/skip").status_code == 409

        # Re-rip returns 202 and maps errors cleanly.
        rerip = client.post("/api/jobs/dup-job/duplicate/rerip")
        assert rerip.status_code == 202
        assert rerip.json() == {"job_id": "dup-job", "status": "queued"}
        assert client.post("/api/jobs/missing/duplicate/rerip").status_code == 404
        assert client.post("/api/jobs/normal-job/duplicate/rerip").status_code == 409
        assert client.post("/api/jobs/conflict-job/duplicate/rerip").status_code == 409


def test_overview_uses_overview_async_when_available(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from openripper.api import create_app

    app = create_app(_make_settings(tmp_path, "overview-async"))
    called = False

    async def fake_overview_async() -> dict:
        nonlocal called
        called = True
        return {"drives": [], "active_jobs": [], "history": [], "runtime": {"async": True}}

    monkeypatch.setattr(app.state.service, "overview_async", fake_overview_async, raising=False)

    with TestClient(app) as client:
        response = client.get("/api/overview")
        assert response.status_code == 200
        assert called is True
        assert response.json()["runtime"] == {"async": True}
