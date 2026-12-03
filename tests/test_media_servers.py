from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from openripper.db import Database
from openripper.media_servers import (
    MediaServerClient,
    MediaServerConfig,
    MediaServerError,
    MediaServerRefresher,
)


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://jellyfin.local",
        "http://user:secret@jellyfin.local:8096",
        "http://jellyfin.local:8096/?api_key=leak",
        "http://jellyfin.local:8096/#frag",
    ],
)
def test_media_server_config_rejects_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        MediaServerConfig(url=bad_url)


def test_media_server_config_validates_paths_requires_credentials_and_hides_key() -> None:
    with pytest.raises(ValidationError):
        MediaServerConfig(enabled=True, url="http://jellyfin.local:8096")
    with pytest.raises(ValidationError):
        MediaServerConfig(local_path="/media/library")
    with pytest.raises(ValidationError):
        MediaServerConfig(local_path="relative/path", remote_path="/data/media")
    with pytest.raises(ValidationError):
        MediaServerConfig(local_path="/media/../etc", remote_path="/data/media")

    cfg = MediaServerConfig(
        enabled=True,
        url="http://plex.local:32400///",
        token="plex-secret-token",
        local_path="/media/library",
        remote_path="/data/media",
    )
    assert cfg.url == "http://plex.local:32400"
    public = cfg.public()
    assert public == {
        "enabled": True,
        "url": "http://plex.local:32400",
        "local_path": "/media/library",
        "remote_path": "/data/media",
        "key_configured": True,
    }
    assert "api_key" not in public
    assert "plex-secret-token" not in str(public)
    assert cfg.private()["api_key"] == "plex-secret-token"


def test_map_path_cross_platform_and_avoids_prefix_collisions() -> None:
    posix_client = MediaServerClient(
        "jellyfin",
        MediaServerConfig(
            enabled=True,
            url="http://jellyfin.local:8096",
            api_key="jf-key",
            local_path="/media/library",
            remote_path="/data/media",
        ),
    )
    assert (
        posix_client.map_path("/media/library/Movies/Dune (2021)/Dune (2021).mkv")
        == "/data/media/Movies/Dune (2021)/Dune (2021).mkv"
    )
    # Must not rewrite sibling paths that merely share a string prefix.
    assert (
        posix_client.map_path("/media/library-other/Movies/Dune.mkv")
        == "/media/library-other/Movies/Dune.mkv"
    )
    with pytest.raises(MediaServerError):
        posix_client.map_path("/media/library/../secret/file.mkv")

    win_to_posix = MediaServerClient(
        "plex",
        MediaServerConfig(
            enabled=True,
            url="http://plex.local:32400",
            api_key="px-key",
            local_path=r"D:\Media\Library",
            remote_path="/data/media",
        ),
    )
    assert (
        win_to_posix.map_path(r"D:\Media\Library\TV\Show\Season 01\ep1.mkv")
        == "/data/media/TV/Show/Season 01/ep1.mkv"
    )
    assert (
        win_to_posix.map_path("d:/media/library/Movies/Heat (1995)")
        == "/data/media/Movies/Heat (1995)"
    )

    unc_to_posix = MediaServerClient(
        "jellyfin",
        MediaServerConfig(
            enabled=True,
            url="http://jellyfin.local:8096",
            api_key="jf-key",
            local_path=r"\\nas\rips",
            remote_path="/mnt/rips",
        ),
    )
    assert unc_to_posix.map_path(r"\\nas\rips\Movies\Alien.mkv") == "/mnt/rips/Movies/Alien.mkv"

    posix_to_win = MediaServerClient(
        "plex",
        MediaServerConfig(
            enabled=True,
            url="http://plex.local:32400",
            api_key="px-key",
            local_path="/media/library",
            remote_path=r"Z:\Library",
        ),
    )
    assert posix_to_win.map_path("/media/library/Movies/Heat.mkv") == r"Z:\Library\Movies\Heat.mkv"


async def test_jellyfin_test_and_targeted_vs_full_refresh_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[httpx.Request] = []
    updated_status = 204

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/System/Info":
            return httpx.Response(200, json={"ServerName": "LivingRoomJF", "Version": "10.9.11"})
        if request.url.path == "/Library/Media/Updated":
            return httpx.Response(updated_status)
        if request.url.path == "/Library/Refresh":
            return httpx.Response(204)
        return httpx.Response(500)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.media_servers.httpx.AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )

    client = MediaServerClient(
        "jellyfin",
        MediaServerConfig(
            enabled=True,
            url="http://jf.test:8096",
            api_key="jf-super-secret",
            local_path="/media/library",
            remote_path="/data/media",
        ),
    )
    info = await client.test()
    assert info == {"provider": "jellyfin", "name": "LivingRoomJF", "version": "10.9.11"}
    assert calls[0].headers["X-Emby-Token"] == "jf-super-secret"

    targeted = await client.refresh_path("/media/library/Movies/Dune (2021)")
    assert targeted == {
        "provider": "jellyfin",
        "mode": "targeted",
        "path": "/data/media/Movies/Dune (2021)",
    }
    assert calls[1].method == "POST"
    assert calls[1].url.path == "/Library/Media/Updated"
    assert calls[1].headers["X-Emby-Token"] == "jf-super-secret"
    assert b'"UpdateType":"Created"' in calls[1].content.replace(b" ", b"")

    for fallback_code in (404, 405):
        updated_status = fallback_code
        calls.clear()
        full = await client.refresh_path("/media/library/Movies/Dune (2021)")
        assert full == {
            "provider": "jellyfin",
            "mode": "full",
            "path": "/data/media/Movies/Dune (2021)",
        }
        assert [c.url.path for c in calls] == ["/Library/Media/Updated", "/Library/Refresh"]


async def test_plex_test_location_targeted_refresh_and_type_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[httpx.Request] = []
    sections_payload = {
        "MediaContainer": {
            "Directory": [
                {
                    "key": "1",
                    "type": "movie",
                    "Location": [{"path": "/data/movies"}],
                },
                {
                    "key": "2",
                    "type": "movie",
                    "Location": [{"path": "/data/movies-4k"}],
                },
                {
                    "key": "3",
                    "type": "show",
                    "Location": [{"path": "/data/tv"}],
                },
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/":
            return httpx.Response(
                200,
                json={"MediaContainer": {"friendlyName": "HomePlex", "version": "1.41.0"}},
            )
        if request.url.path == "/library/sections":
            return httpx.Response(200, json=sections_payload)
        if request.url.path.endswith("/refresh"):
            return httpx.Response(200)
        return httpx.Response(404)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.media_servers.httpx.AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )

    client = MediaServerClient(
        "plex",
        MediaServerConfig(
            enabled=True,
            url="http://plex.test:32400",
            api_key="plex-token-xyz",
            local_path="/media",
            remote_path="/data",
        ),
    )
    info = await client.test()
    assert info == {"provider": "plex", "name": "HomePlex", "version": "1.41.0"}
    assert calls[0].headers["X-Plex-Token"] == "plex-token-xyz"
    assert calls[0].headers["Accept"] == "application/json"

    # Location match must target ONLY section 2 (/data/movies-4k), not section 1 (/data/movies).
    calls.clear()
    matched = await client.refresh_path("/media/movies-4k/Dune (2021)", media_type="movie")
    assert matched == {
        "provider": "plex",
        "sections": ["2"],
        "path": "/data/movies-4k/Dune (2021)",
    }
    assert calls[-1].url.path == "/library/sections/2/refresh"
    assert calls[-1].url.params["path"] == "/data/movies-4k/Dune (2021)"

    # Unmatched path must fall back to sections matching media_type without a path param.
    calls.clear()
    fallback = await client.refresh_path("/unmapped/tv/Game of Thrones", media_type="tv")
    assert fallback == {
        "provider": "plex",
        "sections": ["3"],
        "path": "/unmapped/tv/Game of Thrones",
    }
    assert calls[-1].url.path == "/library/sections/3/refresh"
    assert "path" not in calls[-1].url.params


async def test_media_server_errors_never_leak_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "ultra-secret-token-999"
    mode = "401"

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "connect":
            raise httpx.ConnectError(f"failed with token {secret}")
        if mode == "401":
            return httpx.Response(401, text=f"bad token {secret}")
        if mode == "302":
            return httpx.Response(302, headers={"Location": f"https://other/?t={secret}"})
        if mode == "500":
            return httpx.Response(500, text=f"trace {secret}")
        return httpx.Response(200, text=f"not-json {secret}")

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.media_servers.httpx.AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )
    client = MediaServerClient(
        "jellyfin",
        MediaServerConfig(enabled=True, url="http://jf.test:8096", api_key=secret),
    )
    for current in ("connect", "401", "302", "500", "badjson"):
        mode = current
        with pytest.raises(MediaServerError) as exc:
            await client.test()
        assert secret not in str(exc.value)

    assert secret not in str(MediaServerError(f"upstream echoed {secret}", secret=secret))


async def test_refresher_schedules_non_blocking_logs_redacted_events_and_stops_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'refresher.db'}")
    database.initialize()
    try:
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-1",
                "drive_id": "drive-1",
                "disc_name": "DUNE",
                "fingerprint": "fp-dune",
                "status": "complete",
            }
        )

        jf_secret = "jf-secret-abc"
        plex_secret = "plex-secret-def"
        broadcast_calls = 0

        async def broadcast() -> None:
            nonlocal broadcast_calls
            broadcast_calls += 1

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "jf.test":
                return httpx.Response(204)
            return httpx.Response(401, text=f"rejected {plex_secret}")

        factory = httpx.AsyncClient
        monkeypatch.setattr(
            "openripper.media_servers.httpx.AsyncClient",
            lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
        )

        settings = SimpleNamespace(
            media_servers={
                "jellyfin": {
                    "enabled": True,
                    "url": "http://jf.test:8096",
                    "api_key": jf_secret,
                },
                "plex": {
                    "enabled": True,
                    "url": "http://plex.test:32400",
                    "api_key": plex_secret,
                },
            }
        )
        refresher = MediaServerRefresher(settings, database, broadcast)
        tasks = await refresher.trigger_for_job("job-1", ["/media/Movies/Dune (2021)"], "movie")
        assert len(tasks) == 2
        await asyncio.gather(*tasks)

        detail = database.job_detail("job-1")
        assert detail is not None
        messages = [event["message"] for event in detail["events"]]
        assert any("Jellyfin" in m and "triggered" in m for m in messages)
        assert any("Plex" in m and "failed" in m for m in messages)
        serialized = str(detail["events"])
        assert jf_secret not in serialized
        assert plex_secret not in serialized
        assert broadcast_calls == 2

        # Verify stop() cancels in-flight refreshes cleanly.
        started = asyncio.Event()
        never = asyncio.Event()

        async def slow_refresh(self, path: str, *, media_type: str = "movie"):
            started.set()
            await never.wait()

        monkeypatch.setattr(MediaServerClient, "refresh_path", slow_refresh)
        pending = await refresher.trigger_for_job("job-1", ["/media/Movies/Dune (2021)"], "movie")
        assert len(pending) == 2
        await started.wait()
        await refresher.stop()
        assert refresher.tasks == set()
        assert all(task.cancelled() for task in pending)
    finally:
        database.engine.dispose()
