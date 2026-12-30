import asyncio

import httpx
import pytest

from openripper.api import create_app
from openripper.config import Settings

ART_URL = "/api/jobs/current/disc-art"
JPEG = b"\xff\xd8\xff\xe0mock-jpeg\xff\xd9"
MOVIE = {
    "id": 42,
    "title": "Example",
    "release_date": "2022-04-30",
    "backdrop_path": "/example-wide.jpg",
    "poster_path": "/example-portrait.jpg",
}


@pytest.fixture
async def dashboard(tmp_path, monkeypatch):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        preferences_path=tmp_path / "prefs.json",
        library_root=tmp_path / "library",
        tmdb_token="dummy-secret",
    )
    app = create_app(settings)
    db = app.state.database
    db.initialize()
    db.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Example drive"})
    db.create_job(
        {
            "id": "current",
            "drive_id": "drive-1",
            "disc_name": "EXAMPLE_2022",
            "fingerprint": "demo",
            "title": "Example",
            "year": 2022,
            "media_type": "movie",
            "metadata_confidence": 0.95,
            "status": "ripping",
        }
    )
    requests = []
    results = [MOVIE.copy()]
    image = {"content": JPEG, "headers": {"Content-Type": "image/jpeg"}, "status_code": 200}

    async def respond(request):
        requests.append(request)
        if request.url.host == "api.themoviedb.org":
            return httpx.Response(200, json={"results": results})
        assert request.url.host == "image.tmdb.org"
        assert "authorization" not in request.headers
        await asyncio.sleep(0)
        return httpx.Response(**image)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    async with client(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser:
        yield browser, app.state, results, requests, image
    db.engine.dispose()


async def test_live_art_reuses_scan_match_and_shares_one_fetch_across_viewers(dashboard):
    browser, state, _, requests, _ = dashboard
    await state.service.metadata.resolve("EXAMPLE_2022", media_type="movie")
    assert [r.url.path for r in requests] == ["/3/search/movie"]

    first, second = await asyncio.gather(browser.get(ART_URL), browser.get(ART_URL))
    assert first.content == second.content == JPEG
    assert first.headers["content-type"] == "image/jpeg"
    assert (await browser.get(ART_URL)).content == JPEG
    assert [r.url.path for r in requests] == ["/3/search/movie", "/t/p/w1280/example-wide.jpg"]
    assert (await browser.get("/api/jobs/current/artwork")).status_code == 404
    assert not state.settings.library_root.exists()

    state.database.update_job("current", year=2021)
    assert (await browser.get(ART_URL)).status_code == 404
    assert requests[-1].url.params["primary_release_year"] == "2021"


async def test_series_backdrop_uses_series_identity_and_first_air_year(dashboard):
    browser, state, results, requests, _ = dashboard
    state.database.update_job("current", media_type="tv")
    results[:] = [
        {"id": 1, "name": "Example", "first_air_date": "2022-04-30", "backdrop_path": "/tv.jpg"}
    ]
    assert (await browser.get(ART_URL)).content == JPEG
    assert requests[0].url.path == "/3/search/tv"
    assert requests[0].url.params["first_air_date_year"] == "2022"
    assert requests[1].url.path == "/t/p/w1280/tv.jpg"


async def test_no_outbound_requests_for_disabled_artwork_or_uncertain_identity(dashboard):
    browser, state, _, requests, _ = dashboard
    for setting, value in (("simulate", True), ("artwork_enabled", False), ("tmdb_token", None)):
        previous = getattr(state.settings, setting)
        setattr(state.settings, setting, value)
        assert (await browser.get(ART_URL)).status_code == 404
        setattr(state.settings, setting, previous)
    assert (await browser.get("/api/jobs/missing/disc-art")).status_code == 404
    state.database.update_job("current", year=None)
    assert (await browser.get(ART_URL)).status_code == 404
    state.database.update_job("current", year=2022, metadata_confidence=0.45)
    assert (await browser.get(ART_URL)).status_code == 404
    assert not requests


@pytest.mark.parametrize(
    "invalid",
    [
        "ambiguous",
        "wrong_kind",
        "wrong_year",
        "near_title",
        "unsafe_path",
        "missing",
        "html",
        "truncated",
        "oversized",
        "upstream_503",
    ],
)
async def test_invalid_disc_art_is_not_served_or_repeatedly_fetched(dashboard, invalid):
    browser, _, results, requests, image = dashboard
    if invalid == "ambiguous":
        results.append({**MOVIE, "id": 43})
    elif invalid == "wrong_kind":
        results[0]["media_type"] = "tv"
    elif invalid == "wrong_year":
        results[0]["release_date"] = "2021-02-02"
    elif invalid == "near_title":
        results[0]["title"] = "Examples"
    elif invalid == "unsafe_path":
        results[0]["backdrop_path"] = "//example.org/a.jpg"
    elif invalid == "missing":
        del results[0]["backdrop_path"]
    elif invalid == "html":
        image["headers"] = {"Content-Type": "text/html"}
    elif invalid == "truncated":
        image["content"] = JPEG[:-2]
    elif invalid == "oversized":
        image["content"] = JPEG[:-2] + b"0" * 4_000_000 + JPEG[-2:]
    elif invalid == "upstream_503":
        image["status_code"] = 503

    for _ in range(2):
        response = await browser.get(ART_URL)
        assert response.status_code == 404
        assert response.json() == {"detail": "No disc artwork"}
    assert len(requests) == (
        2 if invalid in {"html", "truncated", "oversized", "upstream_503"} else 1
    )
