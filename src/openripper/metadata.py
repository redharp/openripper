from __future__ import annotations

import asyncio
import errno
import os
import re
import tempfile
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

import httpx

from .arr import ArrClient, ArrConfig, ArrError, normalized_title, series_title_matches
from .naming import DISC_SUFFIX, NOISE, title_from_disc_label
from .ripper import TitleInfo

SEASON_WORDS = {
    word: index
    for index, word in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        ]
    )
}
SEASON_MARKER = re.compile(
    r"(?:^|[\s_.-])(?:S(?P<short>\d{1,3})(?:E\d+(?:(?:-?E\d+)+|-\d+)?)?(?:D\d+)?|"
    r"SEASON[\s_.-]*(?P<long>\d+|" + "|".join(SEASON_WORDS) + r")|"
    r"(?P<xseason>\d{1,2})x\d{2,3}(?:-\d{1,4})?)(?=$|[\s_.-])",
    re.I,
)
EPISODE_NAME_MARKER = re.compile(
    r"(?<![a-z0-9])(?:episode[\s_.-]*\d+|"
    r"s\d{1,3}e\d{1,4}(?:(?:-?e\d{1,4})+|-\d{1,4})?|"
    r"\d{1,2}x\d{2,3}(?:-\d{1,4})?)(?![a-z0-9])",
    re.I,
)
PLAY_ALL_MARKER = re.compile(r"(?<![a-z0-9])play[\s_.-]*all(?![a-z0-9])", re.I)
TRAILING_DISC_TOKEN = re.compile(
    r"\b(?:DISC|DISK|BD|D)\s*\d+(?:\s+OF\s+\d+)?\b",
    re.IGNORECASE,
)
GENERIC_DISC_NAME = re.compile(
    r"(?:dvd|blu\s*ray|bd|bdmv|uhd|avchd|video|disc|disk|volume|main\s*feature|"
    r"feature|movie|title|track|untitled|unknown|default)"
    r"(?:\s*(?:video|rom|ts|disc|disk|movie|feature|\d+))*"
    r"|\d+\s+(?:mpls|m2ts|vob|mkv)|0\d{2,}|\d{5,}"
)
MASTERING_SUFFIX = re.compile(r"[_-][A-Z]{2,5}[0-9]{2,5}$")
ROMAN_NUMERALS = {
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
    "xi": "11",
    "xii": "12",
    "xiii": "13",
    "xiv": "14",
    "xv": "15",
}
NUMBER_WORDS = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
}
SEQUEL_PREFIXES = {"part", "chapter", "volume", "vol", "book", "episode", "act"}
ABBREVIATION_STOP_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "but",
    "by",
    "for",
    "in",
    "of",
    "on",
    "or",
    "the",
    "to",
}


def _normalize_compare_title(value: str) -> str:
    collapsed = re.sub(r"['’]", "", value.casefold())
    return re.sub(r"[\W_]+", " ", collapsed).strip()


def _sequel_designators(normalized: str) -> tuple[str, ...]:
    tokens = normalized.split()
    designators: list[str] = []
    for index, token in enumerate(tokens):
        prev = tokens[index - 1] if index > 0 else ""
        if token.isdigit():
            designators.append(str(int(token)))
        elif token in ROMAN_NUMERALS:
            designators.append(ROMAN_NUMERALS[token])
        elif prev in SEQUEL_PREFIXES:
            if token == "i":
                designators.append("1")
            elif token in NUMBER_WORDS:
                designators.append(NUMBER_WORDS[token])
    return tuple(designators)


def _title_similarity(left: str, right: str) -> float:
    norm_left = _normalize_compare_title(left)
    norm_right = _normalize_compare_title(right)
    if not norm_left or not norm_right:
        return 0.0
    if _sequel_designators(norm_left) != _sequel_designators(norm_right):
        return 0.0
    return SequenceMatcher(None, norm_left, norm_right).ratio()


def _extract_trailing_year(tail: str) -> int | None:
    cleaned = tail.replace("_", " ").replace(".", " ").replace("-", " ")
    cleaned = NOISE.sub(" ", cleaned)
    cleaned = TRAILING_DISC_TOKEN.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = DISC_SUFFIX.sub("", cleaned).strip()
    match = re.fullmatch(r"(?:\(((?:19|20)\d{2})\)|((?:19|20)\d{2}))", cleaned)
    if not match:
        return None
    candidate = int(match.group(1) or match.group(2))
    return candidate if candidate <= date.today().year + 1 else None


def disc_season(disc_name: str, titles=()) -> int | None:
    match = SEASON_MARKER.search(disc_name)
    if match:
        value = (
            match.group("short") or match.group("long") or match.group("xseason")
        ).lower()
        return int(value) if value.isdigit() else SEASON_WORDS[value]
    seasons = {disc_season(t.name) for t in titles} - {None}
    return seasons.pop() if len(seasons) == 1 else None


def disc_title(disc_name: str) -> tuple[str, int | None]:
    # Strip disc/season suffixes for lookup, keeping the original label on the job.
    marker = SEASON_MARKER.search(disc_name)
    label = disc_name[: marker.start()] if marker else disc_name
    title, year = title_from_disc_label(label or disc_name)
    if marker and label.strip(" _-.") and year is None:
        year = _extract_trailing_year(disc_name[marker.end() :])
    return title, year


def disc_media_type(disc_name: str) -> str:
    """Season markers identify TV even before a scan is requested."""
    return "tv" if SEASON_MARKER.search(disc_name) else "movie"


def _is_play_all(
    title: TitleInfo, episodes: list[TitleInfo], distinct_durations: list[int]
) -> bool:
    if PLAY_ALL_MARKER.search(title.name or ""):
        return True
    totals = {sum(item.duration_seconds for item in episodes), sum(distinct_durations)}
    return any(
        total - 15 <= title.duration_seconds <= total * 1.03 + 30 for total in totals
    )


def episode_structure(titles) -> bool:
    episodes = [t for t in titles if 900 <= t.duration_seconds <= 5400]
    named = [t for t in episodes if EPISODE_NAME_MARKER.search(t.name or "")]
    if len(named) >= 2:
        return True
    # Equal-length feature variants alone are not an episode cluster. Require
    # at least three distinct durations, close running times, and no long movie
    # (a single "Play All" title spanning the episode cluster is allowed).
    durations = sorted({t.duration_seconds for t in episodes})
    if len(durations) < 3 or max(durations) > min(durations) * 1.25:
        return False
    long_titles = [t for t in titles if t.duration_seconds > 5400]
    if not long_titles:
        return True
    return len(long_titles) == 1 and _is_play_all(long_titles[0], episodes, durations)


def generic_disc_name(name: str) -> bool:
    normalized = re.sub(r"[\W_]+", " ", name.casefold()).strip()
    return not normalized or GENERIC_DISC_NAME.fullmatch(normalized) is not None


def _title_key(name: str) -> str:
    return "".join(char for char in name.casefold() if char.isalnum())


def _feature_names(titles) -> set[tuple[str, int | None]]:
    return {
        disc_title(title.name)
        for title in titles
        if title.duration_seconds >= 3600 and not generic_disc_name(title.name)
    }


def _track_series_names(titles, *, min_duration: int = 900) -> set[tuple[str, int | None]]:
    names: set[tuple[str, int | None]] = set()
    for item in titles:
        if item.duration_seconds < min_duration:
            continue
        marker = SEASON_MARKER.search(item.name or "")
        if not marker:
            continue
        if not item.name[: marker.start()].strip(" _-."):
            continue
        candidate_title, candidate_year = disc_title(item.name)
        if not generic_disc_name(candidate_title):
            names.add((candidate_title, candidate_year))
    return names


def _unanimous_name(
    names: set[tuple[str, int | None]],
    *,
    disc_year: int | None = None,
) -> tuple[str, int | None] | None:
    if not names:
        return None
    keys = {normalized_title(name) for name, _ in names}
    if len(keys) != 1 or "" in keys:
        return None
    track_years = {value for _, value in names if value}
    if len(track_years) > 1:
        return None
    track_year = next(iter(track_years), None)
    if disc_year is not None and track_year is not None and disc_year != track_year:
        return None
    chosen = sorted(name for name, _ in names)[0]
    if generic_disc_name(chosen):
        return None
    return chosen, track_year


def _is_ordered_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(char in it for char in needle)


def _is_title_abbreviation(label: str, full_title: str) -> bool:
    abbr = normalized_title(label)
    for suffix in ("uhd", "bdmv", "bdrom", "dvd", "bd", "hd", "4k"):
        if abbr.endswith(suffix) and len(abbr) > len(suffix) + 1:
            abbr = abbr[: -len(suffix)]
            break
    if len(abbr) < 2:
        return False
    # Studio volume labels occasionally carry typos (e.g. OUTBRTEAK -> Outbreak).
    if _title_similarity(label, full_title) >= 0.82:
        return True
    words = _normalize_compare_title(full_title).split()
    if not words:
        return False
    # Multi-word initialisms (e.g. GOTUHD -> Game of Thrones, TDK_UHD -> The Dark Knight).
    if len(words) >= 2 and abbr.isalpha() and len(abbr) <= len(words):
        reachable = {0}
        for word in words:
            nxt: set[int] = set()
            for idx in reachable:
                if idx < len(abbr) and word[0] == abbr[idx]:
                    nxt.add(idx + 1)
                if word in ABBREVIATION_STOP_WORDS:
                    nxt.add(idx)
            reachable = nxt
            if not reachable:
                break
        if len(abbr) in reachable:
            return True
    # Single-word consonant or compressed abbreviations (e.g. UHD_LNGL -> Longlegs,
    # BR2049 -> Blade Runner 2049, HP_DH1 -> Harry Potter and the Deathly Hallows Part 1).
    full_compact = normalized_title(full_title)
    if len(abbr) < 3 or not full_compact or len(abbr) >= len(full_compact):
        return False
    first_non_stop = next((w[0] for w in words if w not in ABBREVIATION_STOP_WORDS), words[0][0])
    if abbr[0] not in {words[0][0], first_non_stop}:
        return False
    abbr_digits = re.findall(r"\d+", abbr)
    full_digits = re.findall(r"\d+", full_compact)
    if abbr_digits and abbr_digits != full_digits:
        return False
    return _is_ordered_subsequence(abbr, full_compact)


def _local_identity(
    match: MetadataMatch,
    names: set[tuple[str, int | None]],
    *,
    volume_named: bool,
) -> MetadataMatch | None:
    if generic_disc_name(match.title) or not any(char.isalpha() for char in match.title):
        return None
    key = _title_key(match.title)
    if any(_title_key(name) != key for name, _ in names):
        return None
    years = {year for _, year in names if year}
    if match.year is not None:
        years.add(match.year)
    if len(years) > 1 or (not years and not (volume_named and names)):
        return None
    return MetadataMatch(
        title=match.title,
        year=next(iter(years), None),
        media_type=match.media_type,
        confidence=0.91,
        source="disc identity",
    )


@dataclass(slots=True)
class MetadataMatch:
    title: str
    year: int | None
    media_type: str = "movie"
    confidence: float = 0.0
    source: str = "disc-label"
    external_id: str | None = None


async def resolve_library_movie(
    disc_name: str, titles: Sequence[TitleInfo], config: ArrConfig
) -> MetadataMatch | None:
    """Use a unique, corroborated movie already managed by Radarr."""
    if not config.url or not config.api_key.get_secret_value():
        return None
    if disc_season(disc_name, titles) is not None or episode_structure(titles):
        return None
    longest = max((title.duration_seconds for title in titles), default=0)
    if longest < 3600:
        return None

    title, year = disc_title(disc_name)
    main_titles = [item for item in titles if item.duration_seconds >= max(3600, longest * 0.75)]
    feature_names = _feature_names(main_titles)
    fallback_keys: set[str] | None = None
    if generic_disc_name(title):
        feature_candidate = _unanimous_name(feature_names)
        if feature_candidate is None:
            return None
        feature_title, year = feature_candidate
        label_keys = {normalized_title(feature_title)}
    else:
        label_keys = {normalized_title(title)}
        label_forms = [title]
        prefix = MASTERING_SUFFIX.sub("", disc_name)
        if prefix != disc_name:
            prefix_title, prefix_year = disc_title(prefix)
            if not generic_disc_name(prefix_title):
                label_keys.add(normalized_title(prefix_title))
                label_forms.append(prefix_title)
                year = year or prefix_year

        # Named features can corroborate either form. A conflicting name or year
        # should reach review even if an exact catalog candidate exists.
        if any(normalized_title(name) not in label_keys for name, _ in feature_names):
            feature_candidate = _unanimous_name(feature_names, disc_year=year)
            if feature_candidate is None:
                return None
            feature_title, feature_year = feature_candidate
            if not any(_is_title_abbreviation(form, feature_title) for form in label_forms):
                return None
            fallback_keys = {normalized_title(feature_title)}
            year = year or feature_year
        else:
            years = {value for _, value in feature_names if value}
            if year:
                years.add(year)
            if len(years) > 1:
                return None
            year = next(iter(years), None)

    try:
        async with asyncio.timeout(5):
            movies = await ArrClient("radarr", config).request("GET", "movie")
    except (ArrError, TimeoutError):
        return None
    if not isinstance(movies, list):
        return None
    if fallback_keys is not None:
        # Never override a volume label that already matches a managed movie.
        if any(
            isinstance(movie, dict)
            and isinstance(movie.get("title"), str)
            and normalized_title(movie["title"]) in label_keys
            for movie in movies
        ):
            return None
        lookup_keys = fallback_keys
    else:
        lookup_keys = label_keys
    matches = [
        movie
        for movie in movies
        if isinstance(movie, dict)
        and isinstance(movie.get("title"), str)
        and normalized_title(movie["title"]) in lookup_keys
        and (not year or movie.get("year") == year)
    ]
    if len(matches) != 1:
        return None
    movie = matches[0]
    identity, release_year, runtime = (movie.get(key) for key in ("id", "year", "runtime"))
    if not (
        isinstance(identity, int)
        and identity > 0
        and isinstance(release_year, int)
        and release_year >= 1888
        and isinstance(runtime, int)
        and runtime > 0
    ):
        return None
    runtime_seconds = runtime * 60
    if abs(longest - runtime_seconds) > max(300, runtime_seconds * 0.1):
        return None
    return MetadataMatch(
        title=movie["title"],
        year=release_year,
        confidence=0.95,
        source="radarr",
        external_id=str(identity),
    )


async def resolve_library_series(
    disc_name: str, titles: Sequence[TitleInfo], config: ArrConfig
) -> MetadataMatch | None:
    """Use a unique TV series already managed by Sonarr."""
    if not config.url or not config.api_key.get_secret_value():
        return None
    title, year = disc_title(disc_name)
    track_names = _track_series_names(titles)
    fallback_keys: set[str] | None = None
    if generic_disc_name(title):
        track_candidate = _unanimous_name(track_names)
        if track_candidate is None:
            return None
        track_title, year = track_candidate
        label_keys = {normalized_title(track_title)}
    else:
        label_keys = {normalized_title(title)}
        prefix = MASTERING_SUFFIX.sub("", disc_name)
        if prefix != disc_name:
            prefix_title, prefix_year = disc_title(prefix)
            if not generic_disc_name(prefix_title):
                label_keys.add(normalized_title(prefix_title))
                year = year or prefix_year
        if any(normalized_title(name) not in label_keys for name, _ in track_names):
            track_candidate = _unanimous_name(track_names, disc_year=year)
            if track_candidate is None:
                return None
            track_title, track_year = track_candidate
            fallback_keys = {normalized_title(track_title)}
            year = year or track_year
        else:
            years = {value for _, value in track_names if value}
            if year:
                years.add(year)
            if len(years) > 1:
                return None
            year = next(iter(years), None)
    try:
        async with asyncio.timeout(5):
            series_list = await ArrClient("sonarr", config).request("GET", "series")
    except (ArrError, TimeoutError):
        return None
    if not isinstance(series_list, list):
        return None
    if fallback_keys is not None:
        # Never override a volume label that already matches a managed series.
        if any(
            isinstance(show, dict) and series_title_matches(show, label_keys, None)
            for show in series_list
        ):
            return None
        lookup_keys = fallback_keys
    else:
        lookup_keys = label_keys
    matches = [
        show
        for show in series_list
        if isinstance(show, dict) and series_title_matches(show, lookup_keys, year)
    ]
    if len(matches) != 1:
        return None
    show = matches[0]
    season = disc_season(disc_name, titles)
    if season is not None:
        seasons = show.get("seasons")
        if isinstance(seasons, list) and seasons:
            known_seasons = {
                entry.get("seasonNumber")
                for entry in seasons
                if isinstance(entry, dict) and type(entry.get("seasonNumber")) is int
            }
            if season not in known_seasons:
                return None
    identity, release_year = show.get("id"), show.get("year")
    if not (type(identity) is int and identity > 0):
        return None
    clean_year = release_year if type(release_year) is int and release_year >= 1920 else year
    return MetadataMatch(
        title=show["title"],
        year=clean_year,
        media_type="tv",
        confidence=0.95,
        source="sonarr",
        external_id=str(identity),
    )


@dataclass(slots=True)
class _DiscArt:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    path: str = ""
    jpeg: bytes | None = None
    retry_at: float = 0


class MetadataResolver:
    def __init__(self, tmdb_token: str | None = None):
        self.tmdb_token = tmdb_token
        self._backdrops: OrderedDict[tuple[str, int, str], _DiscArt] = OrderedDict()

    def _disc_art(self, title: str, year: int, kind: str) -> _DiscArt:
        key = (title.strip().casefold(), year, kind)
        if key in self._backdrops:
            self._backdrops.move_to_end(key)
            return self._backdrops[key]
        # Up to 16 concurrent rips. Keep dashboard art out of the media library.
        if len(self._backdrops) >= 16:
            self._backdrops.popitem(last=False)
        entry = _DiscArt()
        self._backdrops[key] = entry
        return entry

    async def disc_art(self, title: str, year: int, kind: str) -> bytes | None:
        """Fetch only on dashboard demand. Concurrent viewers share one download."""
        if not self.tmdb_token or not title.strip() or not year or kind not in {"movie", "tv"}:
            return None
        entry = self._disc_art(title, year, kind)
        async with entry.lock:
            if entry.jpeg or entry.retry_at > time.monotonic():
                return entry.jpeg
            try:
                async with asyncio.timeout(8), httpx.AsyncClient(timeout=5) as client:
                    if not entry.path:
                        # Manual edits, library matches and restarts lack the original
                        # TMDB search result. Only an exact identity populates this entry.
                        await self._search_tmdb(client, title, year, kind)
                    if entry.path:
                        entry.jpeg = await self._download_backdrop(client, entry.path)
            except (httpx.HTTPError, TimeoutError, ValueError, TypeError, OSError):
                pass
            if not entry.jpeg:
                entry.retry_at = time.monotonic() + 60
            return entry.jpeg

    @staticmethod
    async def _download_backdrop(client: httpx.AsyncClient, path: str) -> bytes | None:
        # Never forward the TMDB API token to the image host.
        async with client.stream("GET", f"https://image.tmdb.org/t/p/w1280{path}") as image:
            image.raise_for_status()
            if image.headers.get("content-type", "").split(";")[0].lower() != "image/jpeg":
                return None
            data = bytearray()
            async for chunk in image.aiter_bytes(65536):
                if len(data) + len(chunk) > 4_000_000:
                    return None
                data.extend(chunk)
            if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
                return bytes(data)
            return None

    async def save_poster(
        self, folder: Path, title: str, year: int | None, media_type: str
    ) -> bool:
        destination = folder / "poster.jpg"
        if not self.tmdb_token or destination.exists():
            return False
        kind = "tv" if media_type == "tv" else "movie"
        params: dict[str, str] = {"query": title, "include_adult": "false"}
        if year:
            params["first_air_date_year" if kind == "tv" else "primary_release_year"] = str(year)
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"https://api.themoviedb.org/3/search/{kind}",
                headers={"Authorization": f"Bearer {self.tmdb_token}"},
                params=params,
            )
            response.raise_for_status()
            payload = response.json()
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                return False
            candidates = {}
            for candidate in results:
                if not isinstance(candidate, dict):
                    continue
                name = candidate.get("name" if kind == "tv" else "title") or ""
                date_str = candidate.get("first_air_date" if kind == "tv" else "release_date") or ""
                poster = candidate.get("poster_path") or ""
                if not isinstance(name, str) or not isinstance(date_str, str):
                    continue
                if _title_similarity(title, name) < 0.95:
                    continue
                if year and not date_str.startswith(str(year)):
                    continue
                identity = candidate.get("id")
                if type(identity) is not int or identity <= 0:
                    continue
                candidates[identity] = poster
            # A title alone can name several remakes. Never make the first search
            # result into a local poster, which library scanners prefer thereafter.
            if len(candidates) != 1:
                return False
            poster = next(iter(candidates.values()))
            if not isinstance(poster, str) or not re.fullmatch(r"/[A-Za-z0-9_-]+\.jpg", poster):
                return False
            image = await client.get(f"https://image.tmdb.org/t/p/w780{poster}")
            image.raise_for_status()
            if len(image.content) > 8_000_000 or not image.content.startswith(b"\xff\xd8"):
                raise ValueError("Invalid poster image")
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=folder, prefix=".poster.", suffix=".tmp", delete=False
                ) as output:
                    temporary = Path(output.name)
                    output.write(image.content)
                    output.flush()
                try:
                    os.link(temporary, destination)
                except FileExistsError:
                    return False
                except OSError as exc:
                    if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTSUP}:
                        raise
                    if destination.exists():
                        return False
                    temporary.replace(destination)
                    temporary = None
                return True
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return False

    async def _search_tmdb(
        self,
        client: httpx.AsyncClient,
        query_title: str,
        query_year: int | None,
        required_kind: str | None,
    ) -> tuple[str, MetadataMatch | None]:
        endpoint = required_kind or "multi"
        headers = {
            "Authorization": f"Bearer {self.tmdb_token}",
            "accept": "application/json",
        }
        params: dict[str, str | int | bool] = {
            "query": query_title,
            "include_adult": False,
            "language": "en-US",
            "page": 1,
        }
        if query_year and required_kind == "movie":
            params["primary_release_year"] = query_year
        elif query_year and required_kind == "tv":
            params["first_air_date_year"] = query_year
        try:
            response = await client.get(
                f"https://api.themoviedb.org/3/search/{endpoint}",
                headers=headers,
                params=params,
            )
            response.raise_for_status()
            payload = response.json()
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                results = []
        except (httpx.HTTPError, ValueError, TypeError):
            return "error", None

        candidates = []
        for candidate in results:
            if not isinstance(candidate, dict):
                continue
            candidate_kind = candidate.get("media_type") or required_kind
            if candidate_kind not in {"movie", "tv"}:
                continue
            if required_kind and candidate_kind != required_kind:
                continue
            name = candidate.get("name" if candidate_kind == "tv" else "title") or ""
            date_str = (
                candidate.get("first_air_date" if candidate_kind == "tv" else "release_date") or ""
            )
            if not isinstance(name, str) or not isinstance(date_str, str):
                continue
            # Automatic publication requires a real provider identity and release
            # year; an incomplete search record is only a review suggestion.
            if type(candidate.get("id")) is not int or candidate["id"] <= 0:
                continue
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
                continue
            score = _title_similarity(query_title, name)
            if score < 0.9 or (query_year and not date_str.startswith(str(query_year))):
                continue
            candidates.append((score, candidate_kind, candidate))
        candidates.sort(key=lambda item: item[0], reverse=True)
        if not candidates:
            return "no_match", None
        if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.05:
            return "ambiguous", None
        similarity, kind, candidate = candidates[0]
        candidate_title = candidate.get("name" if kind == "tv" else "title") or query_title
        release_date = candidate.get("first_air_date" if kind == "tv" else "release_date") or ""
        candidate_year = int(release_date[:4]) if release_date[:4].isdigit() else query_year
        year_bonus = 0.08 if query_year and query_year == candidate_year else 0
        confidence = min(0.99, 0.72 + similarity * 0.2 + year_bonus)
        backdrop = candidate.get("backdrop_path")
        if candidate_year:
            entry = self._disc_art(candidate_title, candidate_year, kind)
            if not isinstance(backdrop, str) or not re.fullmatch(r"/[A-Za-z0-9_-]+\.jpg", backdrop):
                entry.path = ""
                entry.jpeg = None
                entry.retry_at = time.monotonic() + 60
            elif entry.path != backdrop:
                entry.path = backdrop
                entry.jpeg = None
                entry.retry_at = 0
        return (
            "matched",
            MetadataMatch(
                title=candidate_title,
                year=candidate_year,
                media_type=kind,
                confidence=confidence,
                source="tmdb",
                external_id=str(candidate.get("id", "")) or None,
            ),
        )

    async def resolve(
        self, disc_name: str, titles=(), *, media_type: str | None = None
    ) -> MetadataMatch:
        title, year = disc_title(disc_name)
        raw_title = title
        kind = disc_media_type(disc_name)
        # Volume labels can be generic while playlist names carry the season.
        if kind != "tv" and disc_season(disc_name, titles) is not None:
            kind = "tv"
        if kind == "tv" and (generic_disc_name(disc_name) or generic_disc_name(title)):
            names = _track_series_names(titles, min_duration=0)
            track_candidate = _unanimous_name(names, disc_year=year)
            if track_candidate is not None:
                title, year = track_candidate
        source = "season marker" if kind == "tv" else "disc-label"
        if kind != "tv" and episode_structure(titles):
            kind, source = "tv", "episode structure"
        if media_type:
            kind, source = media_type, "manual override"
        feature_names = _feature_names(titles) if kind == "movie" else set()
        if kind == "movie" and generic_disc_name(disc_name) and len(feature_names) == 1:
            title, year = next(iter(feature_names))
            source = "feature title"
        elif kind == "movie" and feature_names:
            prefix = MASTERING_SUFFIX.sub("", disc_name)
            prefix_title, prefix_year = disc_title(prefix)
            if prefix != disc_name and all(
                _title_key(name) == _title_key(prefix_title) for name, _ in feature_names
            ):
                title, year = prefix_title, prefix_year
                source = "feature title"
        fallback = MetadataMatch(
            title=title,
            year=year,
            media_type=kind,
            confidence=0.68 if year else 0.48,
            source=source,
        )
        offline = fallback
        retry_candidate: tuple[str, int | None] | None = None
        if kind == "movie" and any(item.duration_seconds >= 3600 for item in titles):
            offline = _local_identity(
                fallback, feature_names, volume_named=not generic_disc_name(disc_name)
            ) or fallback
            if offline.confidence < 0.85:
                feature_candidate = _unanimous_name(feature_names, disc_year=year)
                if (
                    feature_candidate is not None
                    and _title_key(feature_candidate[0]) != _title_key(title)
                    and (
                        generic_disc_name(title)
                        or _is_title_abbreviation(title, feature_candidate[0])
                    )
                ):
                    retry_candidate = feature_candidate
                    offline = MetadataMatch(
                        title=feature_candidate[0],
                        year=feature_candidate[1],
                        media_type="movie",
                        confidence=0.68,
                        source="feature title",
                    )
        if kind == "tv":
            show_names = _track_series_names(titles)
            if disc_season(disc_name) is not None and show_names:
                # Only names with a real prefix corroborate a show. A bare S01E01 or
                # an inferred episode cluster does not identify a series.
                offline = (
                    _local_identity(
                        fallback, show_names, volume_named=not generic_disc_name(raw_title)
                    )
                    or fallback
                )
            if offline.confidence < 0.85:
                track_candidate = _unanimous_name(show_names, disc_year=year)
                if (
                    track_candidate is not None
                    and _title_key(track_candidate[0]) != _title_key(title)
                ):
                    retry_candidate = track_candidate
                    offline = MetadataMatch(
                        title=track_candidate[0],
                        year=track_candidate[1],
                        media_type="tv",
                        confidence=0.68,
                        source="disc titles",
                    )
        if not self.tmdb_token or not title:
            return offline

        required_kind = media_type or ("tv" if kind == "tv" else None)
        async with httpx.AsyncClient(timeout=10) as client:
            status, match = await self._search_tmdb(client, title, year, required_kind)
            if status == "matched" and match is not None:
                return match
            if status == "ambiguous":
                return fallback
            if status == "no_match" and retry_candidate is not None:
                retry_status, retry_match = await self._search_tmdb(
                    client, retry_candidate[0], retry_candidate[1], required_kind
                )
                if retry_status == "matched" and retry_match is not None:
                    return retry_match
        return offline
