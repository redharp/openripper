import errno
import os
from pathlib import Path

import httpx
import pytest

from openripper.arr import ArrConfig
from openripper.artwork import save_thumbnail
from openripper.makemkv import TitleInfo
from openripper.metadata import (
    MetadataResolver,
    disc_media_type,
    disc_season,
    disc_title,
    episode_structure,
    generic_disc_name,
    resolve_library_movie,
    resolve_library_series,
)


@pytest.mark.parametrize(
    "label", ["EXAMPLE_S1_D1", "EXAMPLE_S02D02", "EXAMPLE_SEASON_3", "EXAMPLE_S01E01"]
)
def test_season_markers_are_tv(label):
    assert disc_media_type(label) == "tv"
    assert disc_season(label) is not None


def test_episode_cluster_does_not_mistake_feature_variants_or_bonus_material():
    def titles(durations):
        return [TitleInfo(index=i, duration_seconds=d) for i, d in enumerate(durations)]

    assert episode_structure(titles([2400, 2450, 2500]))
    assert not episode_structure(titles([7200, 2400, 2450, 2500]))
    assert not episode_structure(titles([4800, 4800, 4800]))
    assert not episode_structure(titles([1200, 2000, 5000]))


@pytest.mark.asyncio
async def test_episode_names_identify_tv_without_a_season_label():
    match = await MetadataResolver().resolve(
        "EXAMPLE_SHOW",
        [
            TitleInfo(index=0, name="Episode 1", duration_seconds=2700),
            TitleInfo(index=1, name="Episode 2", duration_seconds=2900),
        ],
    )
    assert match.media_type == "tv"
    assert match.source == "episode structure"


@pytest.mark.asyncio
async def test_tv_metadata_lookup_and_ambiguous_names(monkeypatch):
    results = [
        {"id": 1, "media_type": "tv", "name": "Example Show", "first_air_date": "2020-01-01"}
    ]
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"results": results})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    resolver = MetadataResolver("test-token")
    match = await resolver.resolve("EXAMPLE_SHOW_S02_D1")
    assert match.media_type == "tv"
    assert match.title == "Example Show"
    assert match.year == 2020
    assert requests[0].url.path == "/3/search/tv"
    assert requests[0].url.params["query"] == "Example Show"
    results.append(
        {"id": 2, "media_type": "movie", "title": "Example Show", "release_date": "2021-01-01"}
    )
    ambiguous = await resolver.resolve("EXAMPLE_SHOW")
    assert ambiguous.source == "disc-label"
    assert ambiguous.confidence < 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, year", [("movie", 2021), ("tv", 2020)])
async def test_manual_category_limits_metadata_matches(monkeypatch, kind, year):
    mock_metadata(monkeypatch, [
        {"id": 1, "media_type": "tv", "name": "Example", "first_air_date": "2020-01-01"},
        {"id": 2, "media_type": "movie", "title": "Example", "release_date": "2021-01-01"},
    ])
    match = await MetadataResolver("test").resolve("EXAMPLE", media_type=kind)
    assert (match.media_type, match.year, match.source) == (kind, year, "tmdb")


@pytest.mark.asyncio
async def test_generic_volume_uses_a_single_named_feature(monkeypatch):
    requests = mock_metadata(monkeypatch, [
        {"id": 2, "media_type": "movie", "title": "Example Movie", "release_date": "2021-01-01"},
    ])
    titles = [
        TitleInfo(index=0, name="Example Movie", duration_seconds=7200),
        TitleInfo(index=1, name="MainFeature", duration_seconds=7200),
        TitleInfo(index=2, name="Making Of", duration_seconds=400),
    ]
    match = await MetadataResolver("test").resolve("BLURAY_DISC", titles)
    assert requests[-1].url.params["query"] == "Example Movie"
    assert (match.title, match.year, match.source) == ("Example Movie", 2021, "tmdb")
    titles[1].name = "Another Film"
    match = await MetadataResolver("test").resolve("BLURAY_DISC", titles)
    assert match.source == "disc-label"


@pytest.mark.asyncio
async def test_mastering_suffix_requires_corroborating_feature_name():
    resolver = MetadataResolver()
    feature = TitleInfo(index=0, name="Example Film", duration_seconds=5430)
    match = await resolver.resolve("Example_Film_UPK76", [feature])
    assert (match.title, match.year, match.source) == ("Example Film", None, "disc identity")
    assert match.confidence >= 0.88

    feature.name = "Other Film"
    match = await resolver.resolve("Example_Film_UPK76", [feature])
    assert match.confidence < 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label, feature, duration, expected",
    [
        ("DUNE_PART_TWO_2024_UHD", "MainFeature", 9540, ("Dune Part Two", 2024)),
        ("EXAMPLE_MOVIE", "Example Movie", 7200, ("Example Movie", None)),
        ("EXAMPLE_MOVIE", "Example Movie (2020)", 7200, ("Example Movie", 2020)),
        ("DVD_VIDEO", "Example Movie (2020)", 7200, ("Example Movie", 2020)),
        ("EXAMPLE_MOVIE_2020", "Other Feature", 7200, None),
        ("EXAMPLE_MOVIE_2020", "Example Movie (2018)", 7200, None),
        ("EXAMPLE_MOVIE", "MainFeature", 7200, None),
        ("DVD_VIDEO", "Example Movie", 7200, None),
        ("DVD_VIDEO", "00001.mpls", 7200, None),
        ("EXAMPLE_MOVIE_2020", "Example Movie", 1800, None),
    ],
)
async def test_offline_movie_identity_requires_evidence(label, feature, duration, expected):
    resolver = MetadataResolver()
    match = await resolver.resolve(
        label, [TitleInfo(index=0, name=feature, duration_seconds=duration)]
    )
    if expected is None:
        assert match.confidence < 0.88
    else:
        assert match.media_type == "movie"
        assert (match.title, match.year) == expected
        assert match.source == "disc identity"
        assert match.confidence >= 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "episode_titles, confident",
    [
        (["Example Show - S01E01", "EXAMPLE_SHOW_S01E02"], True),
        (["S01E01", "S01E02"], False),
        (["Example Show - S01E01", "Another Show - S01E02"], False),
        (["Example Show (2021) S01E01", "Example Show S01E02"], False),
    ],
)
async def test_offline_show_identity_requires_corroboration(episode_titles, confident):
    episodes = [
        TitleInfo(index=index, name=name, duration_seconds=2700)
        for index, name in enumerate(episode_titles)
    ]
    match = await MetadataResolver().resolve("EXAMPLE_SHOW_2022_S01_D01", episodes)
    assert (match.media_type, match.title, match.year) == ("tv", "Example Show", 2022)
    assert (match.confidence >= 0.88) is confident


@pytest.mark.asyncio
async def test_offline_show_identity_does_not_invent_first_air_year():
    episodes = [TitleInfo(index=0, name="Example Show S01E01", duration_seconds=2700)]
    match = await MetadataResolver().resolve("EXAMPLE_SHOW_S01_D01", episodes)
    assert (match.media_type, match.title, match.year) == ("tv", "Example Show", None)
    assert match.confidence >= 0.88


@pytest.mark.asyncio
async def test_successful_but_ambiguous_catalog_lookup_holds_local_identity(monkeypatch):
    mock_metadata(monkeypatch, [
        {"id": 1, "media_type": "movie", "title": "Example", "release_date": "2020-01-01"},
        {"id": 2, "media_type": "movie", "title": "Example", "release_date": "2020-02-01"},
    ])
    match = await MetadataResolver("test").resolve(
        "EXAMPLE_2020",
        [TitleInfo(index=0, name="Example", duration_seconds=7200)],
    )
    assert match.confidence < 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label, feature, duration, other_title, result_year, queries",
    [
        ("EXAMPLE_MOVIE", "MainFeature", 5400, None, 2021, 1),
        ("EXAMPLE_MOVIE_XYZ42", "Example Movie", 5400, None, 2021, 1),
        ("EXAMPLE_MOVIE_XYZ42", "EXAMPLE_MOVIE_XYZ42", 5400, None, 2021, 1),
        ("EXAMPLE_MOVIE_2021_XYZ42", "MainFeature", 5400, "Example Movie", 2021, 1),
        ("EXAMPLE_MOVIE_2022_XYZ42", "MainFeature", 5400, None, None, 1),
        ("EXAMPLE_MOVIE_XYZ42", "MainFeature", 5400, "Example Movie", None, 1),
        ("EXAMPLE_MOVIE_XYZ42", "MainFeature", 5400, "Example Movie XYZ42", None, 1),
        ("EXAMPLE_MOVIE_XYZ42", "MainFeature", 7000, None, None, 1),
        ("EXAMPLE_MOVIE_XYZ42", "A different film", 5400, None, None, 0),
        ("EXAMPLE_MOVIE_42", "MainFeature", 5400, None, None, 1),
        ("EXAMPLE_MOVIE_S02_D01", "MainFeature", 5400, None, None, 0),
    ],
)
async def test_managed_movie_lookup(
    monkeypatch, label, feature, duration, other_title, result_year, queries
):
    movies = [{"id": 1, "title": "Example Movie", "year": 2021, "runtime": 90}]
    if other_title:
        movies.append({"id": 2, "title": other_title, "year": 1990, "runtime": 120})
    calls = []

    async def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=movies)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    match = await resolve_library_movie(
        label,
        [TitleInfo(index=0, name=feature, duration_seconds=duration)],
        ArrConfig(url="https://catalog.example.test", api_key="test-key"),
    )
    assert calls == [("GET", "/api/v3/movie")] * queries
    if result_year is None:
        assert match is None
    else:
        assert match is not None
        assert (match.title, match.year) == ("Example Movie", result_year)
        assert match.media_type == "movie"
        assert match.source == "radarr"
        assert match.confidence >= 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [502, "timeout", "incomplete"])
async def test_managed_movie_lookup_returns_no_match_without_valid_evidence(monkeypatch, error):
    async def respond(request):
        if error == "timeout":
            raise TimeoutError("lookup exceeded budget")
        if error == "incomplete":
            return httpx.Response(200, json=[{"id": 1, "title": "Example Movie", "year": 2021}])
        return httpx.Response(error)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    assert await resolve_library_movie(
        "EXAMPLE_MOVIE_XYZ42",
        [TitleInfo(index=0, name="MainFeature", duration_seconds=5400)],
        ArrConfig(url="https://catalog.example.test", api_key="test-key"),
    ) is None


@pytest.mark.parametrize(
    "label, season",
    [("Example Season One Disc 1", 1), ("EXAMPLE_SEASON_TWO_D2", 2), ("EXAMPLE_S00_D1", 0)],
)
def test_word_seasons_and_specials(label, season):
    assert disc_media_type(label) == "tv"
    assert disc_season(label) == season


@pytest.mark.asyncio
async def test_scan_title_season_identifies_tv_when_volume_label_is_generic():
    titles = [
        TitleInfo(index=i, name="Example Show Season One Disc 2", duration_seconds=2500 + i)
        for i in range(2)
    ]
    match = await MetadataResolver().resolve("BLURAY_DISC", titles)
    assert match.media_type == "tv"
    assert match.title == "Example Show"
    assert disc_season("BLURAY_DISC", titles) == 1
    titles[1].name = "Example Show Season Two Disc 1"
    assert disc_season("BLURAY_DISC", titles) is None
    assert (await MetadataResolver().resolve("BLURAY_DISC", titles)).media_type == "movie"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label",
    [
        "HARRY_POTTER_CHAMBER_SECRETS",
        "Harry Potter_DeathlyHallowsP1",
        "Harry Potter_DeathlyHallowsP2",
        "Harry_Potter_Half_Blood_Prince",
    ],
)
async def test_movie_disc_names_with_parts_are_not_tv(label):
    titles = [
        TitleInfo(index=i, duration_seconds=duration)
        for i, duration in enumerate([8502, 1200, 1210, 1220])
    ]
    match = await MetadataResolver().resolve(label, titles)
    assert match.media_type == "movie"
    assert disc_season(label, titles) is None


def mock_metadata(monkeypatch, results):
    requests = []

    async def respond(request):
        requests.append(request)
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=b"\xff\xd8test-poster")
        return httpx.Response(200, json={"results": results})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize("second_poster", ["/remake.jpg", None])
async def test_ambiguous_remake_does_not_write_a_poster(monkeypatch, tmp_path, second_poster):
    requests = mock_metadata(monkeypatch, [
        {"id": 1, "title": "Example", "release_date": "1984-01-01", "poster_path": "/old.jpg"},
        {"id": 2, "title": "Example", "release_date": "2020-01-01", "poster_path": second_poster},
    ])
    assert not await MetadataResolver("test").save_poster(tmp_path, "Example", None, "movie")
    assert not (tmp_path / "poster.jpg").exists()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_poster_uses_confirmed_release_year(monkeypatch, tmp_path):
    requests = mock_metadata(monkeypatch, [
        {"id": 1, "title": "Example", "release_date": "1984-01-01", "poster_path": "/old.jpg"},
        {"id": 2, "title": "Example", "release_date": "2020-01-01", "poster_path": "/new.jpg"},
    ])
    assert await MetadataResolver("test").save_poster(tmp_path, "Example", 2020, "movie")
    assert requests[-1].url.path == "/t/p/w780/new.jpg"
    assert (tmp_path / "poster.jpg").read_bytes() == b"\xff\xd8test-poster"


@pytest.mark.asyncio
async def test_managed_series_lookup_resolves_unique_sonarr_show(monkeypatch):
    series = [{"id": 1, "title": "Example Show", "year": 2020}]
    calls = []

    async def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=series)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    match = await resolve_library_series(
        "EXAMPLE_SHOW_S02_D1",
        [TitleInfo(index=0, name="Episode 1", duration_seconds=2700)],
        ArrConfig(url="https://sonarr.example.test", api_key="test-key"),
    )
    assert calls == [("GET", "/api/v3/series")]
    assert match is not None
    assert (match.title, match.year, match.media_type, match.source) == (
        "Example Show",
        2020,
        "tv",
        "sonarr",
    )
    assert match.confidence >= 0.88


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["id", "release_date"])
async def test_incomplete_search_result_cannot_autopublish(monkeypatch, missing):
    candidate = {"id": 1, "media_type": "movie", "title": "Example", "release_date": "2020-01-01"}
    candidate.pop(missing)
    mock_metadata(monkeypatch, [candidate])
    match = await MetadataResolver("test").resolve("EXAMPLE_2020")
    assert match.source == "disc-label"
    assert match.confidence < 0.88


@pytest.mark.asyncio
async def test_movie_search_cannot_override_episode_structure(monkeypatch):
    mock_metadata(monkeypatch, [
        {"id": 1, "media_type": "movie", "title": "Example", "release_date": "2020-01-01"}
    ])
    titles = [TitleInfo(index=i, duration_seconds=d) for i, d in enumerate([2400, 2450, 2500])]
    match = await MetadataResolver("test").resolve("EXAMPLE", titles)
    assert match.media_type == "tv"
    assert match.source == "episode structure"


@pytest.mark.asyncio
async def test_empty_search_results_keep_disc_identity(monkeypatch):
    mock_metadata(monkeypatch, None)
    match = await MetadataResolver("test").resolve("1917")
    assert match.title == "1917"
    assert match.year is None
    assert match.source == "disc-label"


@pytest.mark.parametrize("title", ["1917", "300", "2012", "1408", "1883", "1923", "1899"])
def test_generic_disc_name_preserves_numeric_titles_and_rejects_playlist_ids(title):
    assert not generic_disc_name(title)
    assert generic_disc_name("00800.mpls")
    assert generic_disc_name("00800")
    assert generic_disc_name("12345")


def test_season_and_episode_structure_handle_underscores_x_notation_play_all_and_year():
    assert disc_title("THE_OFFICE_S01_2005") == ("The Office", 2005)
    assert disc_season("SHOW_1x02") == 1
    assert disc_season("SHOW_S01E01E02") == 1
    assert episode_structure(
        [
            TitleInfo(index=0, name="SHOW_S01E01E02", duration_seconds=2700),
            TitleInfo(index=1, name="SHOW_S01E03", duration_seconds=2720),
        ]
    )
    assert episode_structure(
        [
            TitleInfo(index=0, name="SHOW_1x01", duration_seconds=2600),
            TitleInfo(index=1, name="SHOW_1x02", duration_seconds=2650),
        ]
    )
    assert episode_structure(
        [
            TitleInfo(index=0, name="Play All", duration_seconds=7500),
            TitleInfo(index=1, duration_seconds=2400),
            TitleInfo(index=2, duration_seconds=2450),
            TitleInfo(index=3, duration_seconds=2500),
        ]
    )
    assert episode_structure(
        [
            TitleInfo(index=0, duration_seconds=7350),
            TitleInfo(index=1, duration_seconds=2400),
            TitleInfo(index=2, duration_seconds=2450),
            TitleInfo(index=3, duration_seconds=2500),
        ]
    )


@pytest.mark.asyncio
async def test_resolve_keeps_valid_disc_title_when_tracks_are_bare_episode_codes():
    titles = [
        TitleInfo(index=0, name="S01E01", duration_seconds=2700),
        TitleInfo(index=1, name="S01E02", duration_seconds=2750),
    ]
    match = await MetadataResolver().resolve("BREAKING_BAD", titles)
    assert match.media_type == "tv"
    assert match.title == "Breaking Bad"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disc_label, wrong_candidate",
    [
        ("FAST_AND_FURIOUS_6", "Fast and Furious 7"),
        ("ROCKY_II", "Rocky III"),
        ("MISSION_IMPOSSIBLE_2", "Mission: Impossible 3"),
    ],
)
async def test_sequel_mismatch_never_autopublishes_or_saves_poster(
    monkeypatch, tmp_path, disc_label, wrong_candidate
):
    mock_metadata(
        monkeypatch,
        [
            {
                "id": 99,
                "media_type": "movie",
                "title": wrong_candidate,
                "release_date": "2015-04-01",
                "poster_path": "/wrong.jpg",
            }
        ],
    )
    resolver = MetadataResolver("test")
    match = await resolver.resolve(disc_label)
    assert match.source != "tmdb"
    assert match.confidence < 0.88
    assert not await resolver.save_poster(
        tmp_path, disc_title(disc_label)[0], None, "movie"
    )
    assert not (tmp_path / "poster.jpg").exists()


@pytest.mark.asyncio
async def test_punctuated_title_matches_tmdb_and_saves_poster_with_year_param(
    monkeypatch, tmp_path
):
    requests = mock_metadata(
        monkeypatch,
        [
            {
                "id": 634649,
                "title": "Spider-Man: No Way Home",
                "release_date": "2021-12-15",
                "poster_path": "/spidey.jpg",
            }
        ],
    )
    resolver = MetadataResolver("test")
    match = await resolver.resolve("SPIDER_MAN_NO_WAY_HOME_2021", media_type="movie")
    assert (match.title, match.year, match.source) == ("Spider-Man: No Way Home", 2021, "tmdb")
    assert requests[0].url.path == "/3/search/movie"
    assert requests[0].url.params["primary_release_year"] == "2021"

    saved = await resolver.save_poster(tmp_path, "Spider Man No Way Home", 2021, "movie")
    assert saved
    assert requests[1].url.params["primary_release_year"] == "2021"
    assert (tmp_path / "poster.jpg").read_bytes() == b"\xff\xd8test-poster"


@pytest.mark.asyncio
async def test_tmdb_zero_results_and_malformed_payload_preserve_corroborated_offline_identity(
    monkeypatch,
):
    async def respond(request):
        return httpx.Response(200, json=["unexpected-list"])

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    titles = [TitleInfo(index=0, name="MainFeature", duration_seconds=9540)]
    match = await MetadataResolver("test").resolve("DUNE_PART_TWO_2024_UHD", titles)
    assert (match.title, match.year, match.source) == ("Dune Part Two", 2024, "disc identity")
    assert match.confidence >= 0.88


@pytest.mark.asyncio
async def test_managed_series_lookup_uses_tracks_seasons_and_year_disambiguated_titles(
    monkeypatch,
):
    series = [
        {
            "id": 10,
            "title": "Doctor Who (2005)",
            "year": 2005,
            "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
        },
        {
            "id": 11,
            "title": "Doctor Who (1963)",
            "year": 1963,
            "seasons": [{"seasonNumber": 1}],
        },
    ]

    async def respond(request):
        return httpx.Response(200, json=series)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    config = ArrConfig(url="https://sonarr.example.test", api_key="test-key")

    # Generic volume derives show name from titled tracks.
    derived = await resolve_library_series(
        "BLURAY_DISC",
        [TitleInfo(index=0, name="Doctor Who (2005) S02E01", duration_seconds=2700)],
        config,
    )
    assert derived is not None and derived.external_id == "10"

    # Year-disambiguated title matches by year and rejects missing seasons.
    year_match = await resolve_library_series(
        "DOCTOR_WHO_2005_S02_D1",
        [TitleInfo(index=0, name="Episode 1", duration_seconds=2700)],
        config,
    )
    assert year_match is not None and year_match.external_id == "10"

    missing_season = await resolve_library_series(
        "DOCTOR_WHO_2005_S09_D1",
        [TitleInfo(index=0, name="Episode 1", duration_seconds=2700)],
        config,
    )
    assert missing_season is None

    # Conflicting track show name rejects auto-match.
    conflict = await resolve_library_series(
        "DOCTOR_WHO_2005_S01_D1",
        [TitleInfo(index=0, name="Torchwood S01E01", duration_seconds=2700)],
        config,
    )
    assert conflict is None


@pytest.mark.asyncio
async def test_poster_and_thumbnail_atomic_writes_leave_no_truncated_file_on_enospc(
    monkeypatch, tmp_path
):
    mock_metadata(
        monkeypatch,
        [
            {
                "id": 1,
                "title": "Example",
                "release_date": "2020-01-01",
                "poster_path": "/ok.jpg",
            }
        ],
    )
    real_link = os.link

    def fail_enospc(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "link", fail_enospc)
    with pytest.raises(OSError):
        await MetadataResolver("test").save_poster(tmp_path, "Example", 2020, "movie")
    assert list(tmp_path.iterdir()) == []

    async def fake_frame(executable, video, seek):
        return b"\xff\xd8thumb\xff\xd9"

    monkeypatch.setattr("openripper.artwork._video_frame", fake_frame)
    thumb = tmp_path / "preview.jpg"
    with pytest.raises(OSError):
        await save_thumbnail("ffmpeg", Path("video.mkv"), thumb, 120)
    assert list(tmp_path.iterdir()) == []

    # Concurrent creation before os.link returns False without overwriting.
    def race_exists(src, dst):
        Path(dst).write_bytes(b"existing")
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", race_exists)
    assert not await MetadataResolver("test").save_poster(tmp_path, "Example", 2020, "movie")
    assert (tmp_path / "poster.jpg").read_bytes() == b"existing"
    assert [p.name for p in tmp_path.iterdir()] == ["poster.jpg"]


@pytest.mark.asyncio
async def test_abbreviated_tv_disc_matches_sonarr_via_unanimous_track_title(monkeypatch):
    series = [
        {
            "id": 42,
            "title": "Game of Thrones",
            "year": 2011,
            "seasons": [{"seasonNumber": number} for number in range(1, 9)],
        },
        {
            "id": 10,
            "title": "Doctor Who (2005)",
            "year": 2005,
            "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
        },
    ]
    calls = []

    async def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=series)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    config = ArrConfig(url="https://sonarr.example.test", api_key="test-key")

    # Abbreviated studio volume labels (GOTUHD_S4_D1_B5, GOTUHD_S7_D2_B5) match
    # Sonarr via unanimous episode track names while ignoring short bonus promos.
    s4_titles = [
        TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400),
        TitleInfo(index=1, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3300),
        TitleInfo(index=2, name="Other Show Season 1 Preview", duration_seconds=120),
    ]
    s4 = await resolve_library_series("GOTUHD_S4_D1_B5", s4_titles, config)
    assert s4 is not None
    assert (s4.title, s4.year, s4.media_type, s4.source, s4.external_id) == (
        "Game of Thrones",
        2011,
        "tv",
        "sonarr",
        "42",
    )
    assert s4.confidence >= 0.88

    s7 = await resolve_library_series(
        "GOTUHD_S7_D2_B5",
        [TitleInfo(index=0, name="Game Of Thrones Season 7 Disc 2", duration_seconds=3600)],
        config,
    )
    assert s7 is not None and s7.external_id == "42"

    # Season outside Sonarr's known seasons still rejects auto-match.
    s9 = await resolve_library_series(
        "GOTUHD_S9_D1_B5",
        [TitleInfo(index=0, name="Game Of Thrones Season 9 Disc 1", duration_seconds=3400)],
        config,
    )
    assert s9 is None

    # Never override a volume label that already matches another managed series.
    conflict = await resolve_library_series(
        "DOCTOR_WHO_2005_S01_D1",
        [TitleInfo(index=0, name="Game Of Thrones Season 1 Disc 1", duration_seconds=3400)],
        config,
    )
    assert conflict is None

    # Ambiguous track names or conflicting years refuse auto-match without querying Sonarr.
    calls.clear()
    ambiguous = await resolve_library_series(
        "GOTUHD_S4_D1_B5",
        [
            TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400),
            TitleInfo(index=1, name="House Of The Dragon Season 1 Disc 1", duration_seconds=3400),
        ],
        config,
    )
    assert ambiguous is None
    assert calls == []

    year_conflict = await resolve_library_series(
        "GOTUHD_2022_S4_D1_B5",
        [TitleInfo(index=0, name="Game Of Thrones (2011) Season 4 Disc 1", duration_seconds=3400)],
        config,
    )
    assert year_conflict is None
    assert calls == []


@pytest.mark.asyncio
async def test_abbreviated_tv_disc_retries_tmdb_with_track_series_name(monkeypatch):
    queries = []

    async def respond(request):
        query = request.url.params["query"]
        queries.append((request.url.path, query))
        if query == "Game of Thrones":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 1399,
                            "name": "Game of Thrones",
                            "first_air_date": "2011-04-17",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"results": []})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    resolver = MetadataResolver("test-token")
    match = await resolver.resolve(
        "GOTUHD_S4_D1_B5",
        [TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400)],
    )
    assert queries == [("/3/search/tv", "Gotuhd"), ("/3/search/tv", "Game of Thrones")]
    assert (match.title, match.year, match.media_type, match.source, match.external_id) == (
        "Game of Thrones",
        2011,
        "tv",
        "tmdb",
        "1399",
    )
    assert match.confidence >= 0.88

    # Ambiguous track titles never trigger a guessed retry query.
    queries.clear()
    ambiguous = await resolver.resolve(
        "GOTUHD_S4_D1_B5",
        [
            TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400),
            TitleInfo(index=1, name="House Of The Dragon Season 1 Disc 1", duration_seconds=3400),
        ],
    )
    assert queries == [("/3/search/tv", "Gotuhd")]
    assert ambiguous.title == "Gotuhd"
    assert ambiguous.confidence < 0.88


@pytest.mark.asyncio
async def test_abbreviated_tv_disc_offline_falls_back_to_disc_titles_without_autopublish():
    resolver = MetadataResolver()
    s4 = await resolver.resolve(
        "GOTUHD_S4_D1_B5",
        [TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400)],
    )
    assert (s4.title, s4.year, s4.media_type, s4.source) == (
        "Game of Thrones",
        None,
        "tv",
        "disc titles",
    )
    assert 0.6 <= s4.confidence < 0.88

    s7 = await resolver.resolve(
        "GOTUHD_S7_D2_B5",
        [TitleInfo(index=0, name="Game Of Thrones Season 7 Disc 2", duration_seconds=3600)],
    )
    assert (s7.title, s7.year, s7.media_type, s7.source) == (
        "Game of Thrones",
        None,
        "tv",
        "disc titles",
    )
    assert 0.6 <= s7.confidence < 0.88

    # Ambiguous track names stay on the low-confidence disc-label fallback.
    ambiguous = await resolver.resolve(
        "GOTUHD_S4_D1_B5",
        [
            TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400),
            TitleInfo(index=1, name="House Of The Dragon Season 1 Disc 1", duration_seconds=3400),
        ],
    )
    assert ambiguous.title == "Gotuhd"
    assert ambiguous.confidence < 0.6

    # Generic volume label with season marker derives the show name without auto-publishing.
    generic_tv = await resolver.resolve(
        "BLURAY_DISC_S4_D1",
        [TitleInfo(index=0, name="Game Of Thrones Season 4 Disc 1", duration_seconds=3400)],
    )
    assert generic_tv.title == "Game of Thrones"
    assert generic_tv.media_type == "tv"
    assert generic_tv.confidence < 0.88


@pytest.mark.asyncio
async def test_abbreviated_and_generic_movie_discs_use_unanimous_feature_title(monkeypatch):
    titles = [TitleInfo(index=0, name="The Dark Knight", duration_seconds=9120)]

    offline = await MetadataResolver().resolve("TDK_UHD", titles)
    assert (offline.title, offline.year, offline.media_type, offline.source) == (
        "The Dark Knight",
        None,
        "movie",
        "feature title",
    )
    assert offline.confidence < 0.88

    tmdb_queries = []

    async def respond_tmdb(request):
        query = request.url.params["query"]
        tmdb_queries.append(query)
        if query == "The Dark Knight":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 155,
                            "media_type": "movie",
                            "title": "The Dark Knight",
                            "release_date": "2008-07-16",
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"results": []})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.metadata.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond_tmdb), **kw),
    )
    tmdb_match = await MetadataResolver("test-token").resolve("TDK_UHD", titles)
    assert tmdb_queries == ["Tdk", "The Dark Knight"]
    assert (tmdb_match.title, tmdb_match.year, tmdb_match.source, tmdb_match.external_id) == (
        "The Dark Knight",
        2008,
        "tmdb",
        "155",
    )

    movies = [{"id": 7, "title": "The Dark Knight", "year": 2008, "runtime": 152}]

    async def respond_radarr(request):
        return httpx.Response(200, json=movies)

    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond_radarr), **kw),
    )
    config = ArrConfig(url="https://radarr.example.test", api_key="test-key")

    for label in ("TDK_UHD", "BLURAY_DISC"):
        radarr_match = await resolve_library_movie(label, titles, config)
        assert radarr_match is not None
        assert (radarr_match.title, radarr_match.year, radarr_match.source) == (
            "The Dark Knight",
            2008,
            "radarr",
        )

    # Never override an abbreviated label that matches another managed movie.
    movies.append({"id": 8, "title": "TDK", "year": 2008, "runtime": 152})
    assert await resolve_library_movie("TDK_UHD", titles, config) is None


@pytest.mark.asyncio
async def test_consonant_abbreviations_and_volume_typos_use_feature_title(monkeypatch):
    # Regression: real UHD movie volume labels like UHD_LNGL ("Longlegs"),
    # OUTBRTEAK ("Outbreak"), and HP_DH1 ("Harry Potter and the Deathly Hallows Part 1")
    # must resolve from MakeMKV's BDMV feature title instead of keeping raw codes.
    cases = [
        ("UHD_LNGL", "Longlegs", 6075, 2024, 101),
        ("OUTBRTEAK", "Outbreak", 7620, 1995, 127),
        ("HP_DH1", "Harry Potter and the Deathly Hallows Part 1", 8760, 2010, 146),
        ("BR2049", "Blade Runner 2049", 9840, 2017, 164),
    ]
    movies = [
        {"id": index + 1, "title": feature, "year": year, "runtime": runtime}
        for index, (_, feature, _, year, runtime) in enumerate(cases)
    ]
    movies.append({"id": 99, "title": "Shrek 3", "year": 2007, "runtime": 93})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "openripper.arr.httpx.AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=movies)), **kw
        ),
    )
    config = ArrConfig(url="https://radarr.example.test", api_key="test-key")

    for label, feature, duration, year, _ in cases:
        titles = [TitleInfo(index=0, name=feature, duration_seconds=duration)]
        offline = await MetadataResolver().resolve(label, titles)
        assert (offline.title, offline.source) == (feature, "feature title")

        radarr_match = await resolve_library_movie(label, titles, config)
        assert radarr_match is not None
        assert (radarr_match.title, radarr_match.year, radarr_match.source) == (
            feature,
            year,
            "radarr",
        )

    # Conflicting sequel numbers must still be rejected.
    mismatch_titles = [TitleInfo(index=0, name="Shrek 3", duration_seconds=5580)]
    assert await resolve_library_movie("SHREK2", mismatch_titles, config) is None
    offline_mismatch = await MetadataResolver().resolve("SHREK2", mismatch_titles)
    assert offline_mismatch.title == "Shrek2"

