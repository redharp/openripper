import json

import pytest
from fastapi.testclient import TestClient

from openripper.api import create_app
from openripper.config import Settings


def test_settings_persist_and_invalid_destination_does_not_replace_them(tmp_path, monkeypatch):
    root = tmp_path / "library"
    settings = Settings(
        library_root=root,
        movie_root=root / "Movies",
        tv_root=root / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=tmp_path / "preferences.json",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    with TestClient(create_app(settings)) as client:
        values = client.get("/api/settings").json()
        values["library_root"] = str(tmp_path / "new destination")
        values["output_mode"] = "disc"
        assert client.put("/api/settings", json=values).status_code == 200
        assert (
            json.loads(settings.preferences_path.read_text())["library_root"]
            == values["library_root"]
        )
        assert (
            client.put("/api/settings", json={**values, "library_root": "relative"}).status_code
            == 422
        )
        assert (
            client.put("/api/settings", json={**values, "output_mode": "invalid"}).status_code
            == 422
        )
        assert client.get("/api/settings").json() == values
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(settings.preferences_path))
    loaded = Settings.from_env()
    assert loaded.library_root == tmp_path / "new destination"
    assert loaded.output_mode == "disc"
    assert loaded.auto_rip is False


def test_advanced_settings_validate_and_persist_without_partial_updates(tmp_path, monkeypatch):
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=tmp_path / "preferences.json",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    with TestClient(create_app(settings)) as client:
        values = client.get("/api/settings").json()
        values.update(
            review_before_rip=True,
            subtitle_mode="preferred",
            preferred_languages="eng,jpn",
            movie_name_template="{title} ({year})",
            drive_paths={"offline-drive": str(tmp_path / "other")},
        )
        assert client.put("/api/settings", json=values).status_code == 200
        for bad in (
            {"movie_name_template": "../{title}"},
            {"tv_root": "relative"},
            {"preferred_languages": "English"},
            {"max_concurrent_rips": 0},
            {"disc_folder_template": "../{disc}"},
        ):
            assert client.put("/api/settings", json={**values, **bad}).status_code == 422
        assert client.get("/api/settings").json() == values
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(settings.preferences_path))
    loaded = Settings.from_env()
    assert loaded.review_before_rip is True
    assert loaded.preferred_languages == "eng,jpn"
    assert loaded.drive_paths == values["drive_paths"]


def test_environment_sets_default_media_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("OPENRIPPER_LIBRARY_ROOT", str(tmp_path / "library"))
    settings = Settings.from_env()
    assert settings.library_root == tmp_path / "library"
    assert settings.movie_root == tmp_path / "library" / "Movies"
    assert settings.tv_root == tmp_path / "library" / "TV"


def test_library_automation_defaults_preserve_existing_choices(tmp_path, monkeypatch):
    preferences = tmp_path / "preferences.json"
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    for name in ("AUTO_RIP", "OUTPUT_MODE", "ARTWORK_ENABLED", "FFMPEG_BIN"):
        monkeypatch.delenv(f"OPENRIPPER_{name}", raising=False)
    settings = Settings.from_env()
    assert (settings.auto_rip, settings.output_mode, settings.artwork_enabled) == (
        True, "library", True
    )

    preferences.write_text(json.dumps({
        "auto_rip": False, "output_mode": "disc", "artwork_enabled": False,
        "ffmpeg_bin": "custom-ffmpeg",
    }))
    settings = Settings.from_env()
    assert (settings.auto_rip, settings.output_mode, settings.artwork_enabled) == (
        False, "disc", False
    )
    assert settings.ffmpeg_bin == "custom-ffmpeg"
    monkeypatch.setenv("OPENRIPPER_FFMPEG_BIN", "override-ffmpeg")
    assert Settings.from_env().ffmpeg_bin == "override-ffmpeg"


def test_cannot_change_destination_during_rip(tmp_path):
    settings = Settings(
        library_root=tmp_path / "library",
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        preferences_path=tmp_path / "preferences.json",
        poll_interval=999,
        auto_rip=False,
        compatibility_check=False,
        udev_discovery=False,
        simulate=True,
    )
    with TestClient(create_app(settings)) as client:
        client.post("/api/poll")
        assert client.post("/api/drives/drive-demo-pioneer/rip").status_code == 202
        values = client.get("/api/settings").json()
        values["library_root"] = str(tmp_path / "different")
        assert client.put("/api/settings", json=values).status_code == 409
        values = client.get("/api/settings").json()
        values["max_concurrent_rips"] = 4
        assert client.put("/api/settings", json=values).status_code == 200
        assert client.get("/api/overview").json()["runtime"]["max_concurrent_rips"] == 4


@pytest.mark.parametrize(
    "template, expected",
    [("{disc} - {job_id}", "{disc}"), ("{title} ({year})", "{title} ({year})")],
)
def test_existing_default_folder_template_upgrades_without_replacing_custom_names(
    tmp_path, monkeypatch, template, expected
):
    preferences = tmp_path / "settings.json"
    preferences.write_text(json.dumps({"disc_folder_template": template}))
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    assert Settings.from_env().disc_folder_template == expected


def test_min_free_gb_and_max_concurrent_encodes_env_persistence_and_validation(
    tmp_path, monkeypatch
):
    """min_free_gb and max_concurrent_encodes load from env/file, validate, and stay public."""
    preferences = tmp_path / "preferences.json"
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    monkeypatch.setenv("OPENRIPPER_MIN_FREE_GB", "12.5")
    monkeypatch.setenv("OPENRIPPER_MAX_CONCURRENT_ENCODES", "3")

    loaded = Settings.from_env()
    assert loaded.min_free_gb == 12.5
    assert loaded.max_concurrent_encodes == 3
    public = loaded.public_preferences()
    assert public["min_free_gb"] == 12.5
    assert public["max_concurrent_encodes"] == 3

    # Saved preferences override defaults when present in preferences.json.
    preferences.write_text(json.dumps({"min_free_gb": 25, "max_concurrent_encodes": 4}))
    monkeypatch.delenv("OPENRIPPER_MIN_FREE_GB", raising=False)
    monkeypatch.delenv("OPENRIPPER_MAX_CONCURRENT_ENCODES", raising=False)
    from_file = Settings.from_env()
    assert from_file.min_free_gb == 25.0
    assert from_file.max_concurrent_encodes == 4

    for bad_free in (-0.1, 10000.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            Settings(min_free_gb=bad_free)

    for bad_encodes in (0, -1, 9, True):
        with pytest.raises(ValueError):
            Settings(max_concurrent_encodes=bad_encodes)


def test_media_servers_env_isolation_and_secret_protection(tmp_path, monkeypatch):
    """Env overrides for Jellyfin/Plex must stay out of persisted config, public prefs, and repr."""
    preferences = tmp_path / "preferences.json"
    preferences.write_text(
        json.dumps(
            {
                "media_servers": {
                    "jellyfin": {
                        "enabled": True,
                        "url": "http://jf-saved.local:8096",
                        "api_key": "saved-jf-key",
                        "local_path": "/media/library",
                        "remote_path": "/data/media",
                    },
                    "plex": {
                        "enabled": True,
                        "url": "http://plex-saved.local:32400",
                        "api_key": "saved-plex-token",
                        "local_path": "",
                        "remote_path": "",
                    },
                }
            }
        )
    )
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    # Changing Jellyfin URL via env without a new key must not reuse the saved key.
    monkeypatch.setenv("OPENRIPPER_JELLYFIN_URL", "http://jf-other.local:8096")
    monkeypatch.delenv("OPENRIPPER_JELLYFIN_API_KEY", raising=False)
    # Plex env URL + token apply in-memory while persisted config retains saved values.
    monkeypatch.setenv("OPENRIPPER_PLEX_URL", "http://plex-env.local:32400/")
    monkeypatch.setenv("OPENRIPPER_PLEX_TOKEN", "env-plex-secret")

    loaded = Settings.from_env()

    assert loaded.media_servers["jellyfin"]["url"] == "http://jf-other.local:8096"
    assert loaded.media_servers["jellyfin"]["api_key"] == ""
    assert loaded.media_servers["jellyfin"]["enabled"] is False

    assert loaded.media_servers["plex"]["url"] == "http://plex-env.local:32400"
    assert loaded.media_servers["plex"]["api_key"] == "env-plex-secret"
    assert loaded.media_servers["plex"]["enabled"] is True

    # Persisted config must restore file values without leaking env URLs/secrets.
    persisted = loaded.persisted_media_servers()
    assert persisted["jellyfin"]["url"] == "http://jf-saved.local:8096"
    assert persisted["jellyfin"]["api_key"] == "saved-jf-key"
    assert persisted["jellyfin"]["enabled"] is True
    assert persisted["plex"]["url"] == "http://plex-saved.local:32400"
    assert persisted["plex"]["api_key"] == "saved-plex-token"
    assert "env-plex-secret" not in json.dumps(persisted)

    # Secrets must never appear in public_preferences or repr().
    public_json = json.dumps(loaded.public_preferences())
    assert "media_servers" not in loaded.public_preferences()
    assert "env-plex-secret" not in public_json
    assert "saved-jf-key" not in public_json
    assert "env-plex-secret" not in repr(loaded)
    assert "saved-jf-key" not in repr(loaded)

    # Explicit save clears env overrides so updated values are persisted.
    loaded.set_media_server(
        "plex",
        {
            "enabled": True,
            "url": "http://plex-new.local:32400/",
            "api_key": "new-plex-token",
            "local_path": "/media",
            "remote_path": "/plex-media",
        },
    )
    assert loaded.persisted_media_servers()["plex"]["url"] == "http://plex-new.local:32400"
    assert loaded.persisted_media_servers()["plex"]["api_key"] == "new-plex-token"

    loaded.clear_env_media_server_override("jellyfin")
    assert loaded.persisted_media_servers()["jellyfin"]["url"] == "http://jf-other.local:8096"


def test_notifications_env_isolation_and_secret_protection(tmp_path, monkeypatch):
    """Notification env overrides must isolate secrets and not reuse saved secrets on new URLs."""
    preferences = tmp_path / "preferences.json"
    preferences.write_text(
        json.dumps(
            {
                "notifications": {
                    "webhook": {
                        "enabled": True,
                        "url": "https://hooks.saved.test/events",
                        "secret": "saved-webhook-secret",
                        "events": {"rip_started": False, "job_completed": True},
                    },
                    "home_assistant": {
                        "enabled": True,
                        "url": "http://ha-saved.local:8123",
                        "token": "saved-ha-token",
                        "event_prefix": "ripper",
                        "events": {"storage_warning": True},
                    },
                }
            }
        )
    )
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    # Change HA URL via env without HA token -> must wipe token and disable provider.
    monkeypatch.setenv("OPENRIPPER_HA_URL", "http://ha-other.local:8123/")
    monkeypatch.delenv("OPENRIPPER_HA_TOKEN", raising=False)
    # Override webhook URL + secret via env -> must not leak into persisted_notifications().
    monkeypatch.setenv("OPENRIPPER_WEBHOOK_URL", "https://hooks.env.test/notify")
    monkeypatch.setenv("OPENRIPPER_WEBHOOK_SECRET", "env-webhook-secret")

    loaded = Settings.from_env()

    assert loaded.notifications["home_assistant"]["url"] == "http://ha-other.local:8123"
    assert loaded.notifications["home_assistant"]["token"] == ""
    assert loaded.notifications["home_assistant"]["enabled"] is False
    assert loaded.notifications["home_assistant"]["event_prefix"] == "ripper"

    assert loaded.notifications["webhook"]["url"] == "https://hooks.env.test/notify"
    assert loaded.notifications["webhook"]["secret"] == "env-webhook-secret"
    assert loaded.notifications["webhook"]["events"]["rip_started"] is False
    assert loaded.notifications["webhook"]["events"]["job_completed"] is True
    assert loaded.notifications["webhook"]["events"]["storage_warning"] is True

    persisted = loaded.persisted_notifications()
    assert persisted["home_assistant"]["url"] == "http://ha-saved.local:8123"
    assert persisted["home_assistant"]["token"] == "saved-ha-token"
    assert persisted["home_assistant"]["enabled"] is True
    assert persisted["webhook"]["url"] == "https://hooks.saved.test/events"
    assert persisted["webhook"]["secret"] == "saved-webhook-secret"
    assert "env-webhook-secret" not in json.dumps(persisted)

    # Secrets must never appear in public_preferences or repr().
    public_json = json.dumps(loaded.public_preferences())
    assert "notifications" not in loaded.public_preferences()
    assert "env-webhook-secret" not in public_json
    assert "saved-ha-token" not in public_json
    assert "env-webhook-secret" not in repr(loaded)
    assert "saved-ha-token" not in repr(loaded)

    # Explicit save clears env override and isolates event dict copies.
    loaded.set_notification(
        "home_assistant",
        {
            "enabled": True,
            "url": "http://ha-new.local:8123/",
            "token": "new-ha-token",
            "event_prefix": "media",
            "events": {"rip_failed": True, "rip_started": False},
        },
    )
    loaded.notifications["home_assistant"]["events"]["rip_failed"] = False
    assert loaded.persisted_notifications()["home_assistant"]["url"] == "http://ha-new.local:8123"
    assert loaded.persisted_notifications()["home_assistant"]["token"] == "new-ha-token"

    loaded.clear_env_notification_override("webhook")
    assert loaded.persisted_notifications()["webhook"]["secret"] == "env-webhook-secret"


@pytest.mark.parametrize("backend", ["makemkv", "openripper-engine", "command"])
def test_upgrading_preserves_library_preferences_without_running_old_commands(
    tmp_path, monkeypatch, backend
):
    prefs = tmp_path / "settings.json"
    prefs.write_text(json.dumps({
        "ripper_backend": backend, "engine_command": "/usr/bin/old-special-wrapper",
        "library_root": str(tmp_path / "archive"), "auto_rip": False
    }))
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(prefs))
    monkeypatch.delenv("OPENRIPPER_ENGINE_COMMAND", raising=False)
    monkeypatch.delenv("OPENRIPPER_RIPPER_BACKEND", raising=False)
    monkeypatch.setenv("OPENRIPPER_RIPPER_COMMAND", "/bin/legacy-command")
    loaded = Settings.from_env()
    assert loaded.resolved_engine_command() == "uvrip"
    assert loaded.library_root == tmp_path / "archive"
    assert not loaded.auto_rip
    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", "/opt/bin/uvrip")
    assert Settings.from_env().resolved_engine_command() == "/opt/bin/uvrip"


def test_auto_rip_switch_preserves_settings_and_does_not_apply_failed_save(tmp_path, monkeypatch):
    settings = Settings(
        library_root=tmp_path,
        movie_root=tmp_path / "Films",
        tv_root=tmp_path / "Shows",
        database_url=f"sqlite:///{tmp_path / 'app.db'}",
        preferences_path=tmp_path / "prefs.json",
        simulate=True,
        auto_rip=False,
        poll_interval=999,
        preferred_languages="fra,jpn",
        drive_paths={"drive-demo-lg": str(tmp_path / "alternate")},
        integrations={"sonarr": {"api_key": "test-value"}},
    )
    with TestClient(create_app(settings)) as client:
        before = client.get("/api/settings").json()
        response = client.patch("/api/settings", json={"auto_rip": True})
        assert response.status_code == 200
        assert response.json() == {**before, "auto_rip": True}
        assert client.get("/healthz").json()["auto_rip"] is True
        saved = json.loads(settings.preferences_path.read_text())
        assert saved["auto_rip"] is True
        assert saved["integrations"]["sonarr"]["api_key"] == "test-value"
        assert saved["drive_paths"] == settings.drive_paths
        assert saved["preferred_languages"] == "fra,jpn"
        for invalid in (
            {},
            {"auto_rip": "yes"},
            {"review_before_rip": 1},
            {"auto_rip": False, "review_before_rip": None},
            {"auto_rip": False, "library_root": "/elsewhere"},
        ):
            assert client.patch("/api/settings", json=invalid).status_code == 422

        def fail_save(_settings):
            raise OSError("Disk full")

        monkeypatch.setattr("openripper.api.persist_settings", fail_save)
        both = {"auto_rip": False, "review_before_rip": True}
        assert client.patch("/api/settings", json=both).status_code == 422
        assert client.get("/api/settings").json() == response.json()


def test_changing_automation_does_not_approve_held_titles_or_publish_files(tmp_path):
    settings = Settings(
        library_root=tmp_path,
        movie_root=tmp_path / "Movies",
        tv_root=tmp_path / "TV",
        database_url=f"sqlite:///{tmp_path / 'app.db'}",
        preferences_path=tmp_path / "prefs.json",
        simulate=True,
        auto_rip=False,
        poll_interval=999,
        compatibility_check=False,
        udev_discovery=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        client.post("/api/poll")
        (pending,) = client.get("/api/overview").json()["active_jobs"]
        db = app.state.database
        db.update_job(pending["id"], status="needs_review")
        source = tmp_path / "staged.mkv"
        source.write_bytes(b"kept")
        db.create_job({
            "id": "finished",
            "drive_id": pending["drive_id"],
            "disc_name": "OTHER_DISC",
            "status": "needs_review",
            "fingerprint": "other",
        })
        db.replace_titles("finished", [{"index": 0, "selected": True}])
        db.execute("UPDATE titles SET ripped_path=? WHERE job_id='finished'", (str(source),))
        before = client.get("/api/settings").json()
        preview = client.patch("/api/settings", json={"review_before_rip": True})
        assert preview.json() == {**before, "review_before_rip": True}
        assert json.loads(settings.preferences_path.read_text())["review_before_rip"] is True
        changed = {"auto_rip": True, "review_before_rip": False}
        assert client.patch("/api/settings", json=changed).json() == {**before, **changed}
        client.post("/api/poll")
        snapshot = client.get("/api/overview").json()
        assert snapshot["runtime"]["auto_rip"] is True
        assert snapshot["runtime"]["review_before_rip"] is False
        for group in ("active_jobs", "history"):
            reviews = {
                j["id"]: j["has_ripped_files"]
                for j in snapshot[group] if j["status"] == "needs_review"
            }
            assert reviews == {pending["id"]: False, "finished": True}
        assert client.post("/api/jobs/finished/cancel").status_code == 409
        values = {**before, "auto_rip": True, "review_before_rip": True}
        assert client.put("/api/settings", json=values).json() == values
        assert client.get("/api/overview").json()["runtime"]["review_before_rip"] is True
        values["library_root"] = str(tmp_path / "elsewhere")
        assert client.put("/api/settings", json=values).status_code == 409
        assert db.job_detail("finished")["status"] == "needs_review"
        assert source.read_bytes() == b"kept"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes "])
def test_uvrip_mock_environment_cannot_send_placeholders_to_the_live_library(
    tmp_path, monkeypatch, value
):
    monkeypatch.setenv("UVRIP_ENGINE_MOCK", value)
    settings = Settings(
        library_root=tmp_path / "live",
        movie_root=tmp_path / "live" / "Movies",
        tv_root=tmp_path / "live" / "TV",
        database_url=f"sqlite:///{tmp_path / 'live.db'}",
    )
    with pytest.raises(ValueError, match="UVRIP_ENGINE_MOCK.*OPENRIPPER_SIMULATE"):
        create_app(settings)
    assert not settings.library_root.exists()
    settings.simulate = True
    settings.auto_rip = False
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json()["backend"] == "simulation"
        assert client.get("/api/capabilities").json()["drive_init_supported"] is False
