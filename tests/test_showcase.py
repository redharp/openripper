import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from openripper import simulation
from openripper.api import create_ripper_backend
from openripper.config import Settings
from openripper.db import Database
from openripper.ripper import UVRIPBackend
from openripper.service import RipperService


@pytest.fixture
def demo_environment(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("OPENRIPPER_"):
            monkeypatch.delenv(key)
    prefs = tmp_path / "demo.json"
    monkeypatch.setenv("OPENRIPPER_PREFERENCES_PATH", str(prefs))
    monkeypatch.setenv("OPENRIPPER_LIBRARY_ROOT", str(tmp_path / "library"))
    monkeypatch.setenv("OPENRIPPER_DATABASE_URL", f"sqlite:///{tmp_path / 'demo.db'}")
    monkeypatch.setenv("OPENRIPPER_SHOWCASE", "1")
    return prefs


def test_showcase_alone_cannot_replace_the_real_engine_or_disable_services(
    demo_environment, monkeypatch
):
    demo_environment.write_text(
        json.dumps(
            {
                "notifications": {"webhook": {"enabled": True, "url": "https://example.invalid"}},
                "integrations": {
                    "radarr": {"enabled": True, "url": "https://example.invalid", "api_key": "test"}
                },
                "media_servers": {"plex": {"enabled": True, "url": "https://example.invalid"}},
            }
        )
    )
    monkeypatch.setenv("OPENRIPPER_TMDB_TOKEN", "test")
    real = Settings.from_env()
    assert isinstance(create_ripper_backend(real), UVRIPBackend)
    assert real.tmdb_token and real.notifications["webhook"]["enabled"]

    monkeypatch.setenv("OPENRIPPER_SIMULATE", "1")
    demo = Settings.from_env()
    assert not demo.tmdb_token
    assert not demo.notifications["webhook"]["enabled"]
    assert not demo.integrations["radarr"]["enabled"]
    assert not demo.media_servers["plex"]["enabled"]
    assert demo.persisted_notifications()["webhook"]["enabled"]
    assert demo.persisted_integrations()["radarr"]["enabled"]
    assert demo.persisted_media_servers()["plex"]["enabled"]


@pytest.mark.parametrize("automatic", [True, False])
async def test_showcase_uses_the_real_queue_and_manual_start(
    demo_environment, monkeypatch, automatic
):
    monkeypatch.setenv("OPENRIPPER_SIMULATE", "1")
    monkeypatch.setenv("OPENRIPPER_AUTO_RIP", str(automatic))
    settings = Settings.from_env()
    db = Database(settings.database_url)
    db.initialize()
    service = RipperService(settings, db, create_ripper_backend(settings))
    try:
        await service.poll_once()
        jobs = {job["title"]: job for job in service.overview()["active_jobs"]}
        assert {name: job["year"] for name, job in jobs.items()} == {
            "Afterlight": 2025,
            "Northbound": 2023,
            "Night Run": 2024,
        }
        if not automatic:
            assert all(job["status"] == "awaiting_start" for job in jobs.values())
            await service.start_pending(jobs["Night Run"]["id"], "auto")
        expected = {"Afterlight", "Northbound"} if automatic else {"Night Run"}
        async with asyncio.timeout(8):
            while True:
                jobs = {job["title"]: job for job in service.overview()["active_jobs"]}
                if all(jobs[name]["telemetry"].get("bytes_written") for name in expected):
                    break
                await asyncio.sleep(0.05)
        for name in expected:
            assert jobs[name]["status"] == "ripping"
            assert jobs[name]["telemetry"]["eta_seconds"] > 0
            assert jobs[name]["telemetry"]["bytes_per_second"] > 0
        for name in jobs.keys() - expected:
            assert jobs[name]["status"] == ("queued" if automatic else "awaiting_start")
    finally:
        await service.stop()
        db.engine.dispose()


async def test_showcase_staggers_transfers_and_writes_only_placeholders(
    demo_environment, monkeypatch, tmp_path
):
    monkeypatch.setenv("OPENRIPPER_SIMULATE", "1")
    backend = create_ripper_backend(Settings.from_env())
    elapsed = 0.0
    samples = {}

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def measure(fraction, phase):
        if elapsed >= 90:
            samples.setdefault(drive.disc_name, fraction)

    monkeypatch.setattr(simulation, "asyncio", SimpleNamespace(sleep=advance))
    for drive in await backend.list_drives():
        elapsed = 0.0
        output = await backend.rip_title(drive.device, 0, tmp_path / drive.id, measure)
        assert output.read_bytes() == b"OPENRIPPER SIMULATION\n"
    assert 0.60 < samples["AFTERLIGHT_2025"] < 0.70
    assert 0.25 < samples["NORTHBOUND_2023"] < 0.30
