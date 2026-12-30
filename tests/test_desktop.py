import json
import os
import sys
import time

import pytest
from websockets.sync.client import connect

from openripper.desktop import LocalServer, desktop_settings, is_openripper, read_json, server_url


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith("OPENRIPPER_"):
            monkeypatch.delenv(key)


def test_desktop_defaults_are_private_and_automatic(tmp_path):
    settings = desktop_settings(tmp_path)
    assert settings.auto_rip
    assert settings.output_mode == "library"
    assert settings.artwork_enabled
    assert not settings.udev_discovery
    assert settings.preferences_path == tmp_path / "preferences.json"
    assert str(tmp_path.as_posix()) in settings.database_url
    assert "OPENRIPPER_AUTO_RIP" not in os.environ


def test_portable_uvrip_follows_moved_app_and_respects_custom_path(tmp_path, monkeypatch):
    data = tmp_path / "settings"
    binary = "uvrip.exe" if os.name == "nt" else "uvrip"
    location = tmp_path / "Portable app"
    (location / "uvrip").mkdir(parents=True)
    (location / "uvrip" / binary).touch()
    monkeypatch.setattr(sys, "executable", str(location / "OpenRipper.exe"))
    first = desktop_settings(data)
    assert first.resolved_engine_command() == str(location / "uvrip" / binary)
    first.preferences_path.write_text(json.dumps(first.public_preferences()))

    moved = location.rename(tmp_path / "New location")
    monkeypatch.setattr(sys, "executable", str(moved / "OpenRipper.exe"))
    assert desktop_settings(data).resolved_engine_command() == str(moved / "uvrip" / binary)
    custom = str(tmp_path / "my engine" / binary)
    monkeypatch.setenv("OPENRIPPER_ENGINE_COMMAND", custom)
    assert desktop_settings(data).resolved_engine_command() == custom


def test_desktop_preserves_preferences_and_explicit_environment(tmp_path, monkeypatch):
    preferences = tmp_path / "custom.json"
    preferences.write_text(json.dumps({"auto_rip": False, "max_concurrent_rips": 4}))
    monkeypatch.setenv("OPENRIPPER_AUTO_RIP", "true")
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(preferences))
    settings = desktop_settings(tmp_path)
    assert not settings.auto_rip
    assert settings.max_concurrent_rips == 4
    assert os.environ["OPENRIPPER_AUTO_RIP"] == "true"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@host",
        "http://host/path",
        "http://host?token=x",
        "http://host#fragment",
        "http://host:wrong",
    ],
)
def test_remote_address_validation(url):
    with pytest.raises(ValueError):
        server_url(url)


def test_remote_address_accepts_origin():
    assert server_url("https://ripper.local/") == "https://ripper.local"


def test_bundled_server_lifecycle_isolated_from_real_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENRIPPER_AUTO_RIP", "true")
    monkeypatch.setenv("OPENRIPPER_DATABASE_URL", "sqlite:///do-not-use.db")
    (tmp_path / "preferences.json").write_text("{malformed user preferences")
    settings = desktop_settings(tmp_path, simulate=True)
    server = LocalServer(settings, port=0)
    try:
        url = server.start()
        assert is_openripper(url)
        assert read_json(url + "/healthz")["simulation"]
        assert read_json(url + "/api/settings")["auto_rip"] is False
        assert all(
            j["status"] == "awaiting_start" for j in read_json(url + "/api/overview")["active_jobs"]
        )
        with pytest.raises(OSError):
            LocalServer(settings, port=server.socket.getsockname()[1])
    finally:
        server.stop()
    assert not server.thread.is_alive()
    assert not is_openripper(url)


def test_closed_dashboard_releases_live_connection_without_next_poll(tmp_path):
    settings = desktop_settings(tmp_path, simulate=True)
    settings.poll_interval = 999
    server = LocalServer(settings, port=0)
    try:
        url = server.start()
        with connect(url.replace("http:", "ws:") + "/api/ws") as ws:
            assert "active_jobs" in json.loads(ws.recv())
        deadline = time.monotonic() + 2
        while server.server.server_state.tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not server.server.server_state.tasks
        assert not server.server.config.app.state.service._subscribers
    finally:
        server.stop()


def test_is_openripper_returns_false_on_non_dict_json(monkeypatch):
    monkeypatch.setattr("openripper.desktop.read_json", lambda _url: ["unexpected"])
    assert is_openripper("http://127.0.0.1:8080") is False
