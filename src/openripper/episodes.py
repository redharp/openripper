"""Explicit episode assignments; disc track order is not broadcast order."""

from __future__ import annotations

import re
from pathlib import Path

VIDEO_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm"}
EPISODE_TOKEN = re.compile(
    r"(?<![a-z0-9])s(\d{1,3})e(\d{1,4})((?:(?:-?e\d{1,4})+|-\d{1,4}(?![a-z0-9]))?)(?!\d)",
    re.I,
)
EPISODE_WORDS = re.compile(
    r"(?<![a-z0-9])season[\s_.-]+(\d{1,3})[\s_.-]+episode[\s_.-]+(\d{1,4})(?:-(\d{1,4}))?(?![a-z0-9])",
    re.I,
)
EPISODE_X_TOKEN = re.compile(
    r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?:-(\d{1,4}))?(?![a-z0-9])",
    re.I,
)
EPISODE_TITLE_DELIMITER = re.compile(r"^\s*(?:[-–—:]|\|)\s*")
TITLE_DELIMITER_BEFORE = re.compile(r"(?:\s[-–—]|[:|])")
ASPECT_RATIO_X_TOKENS = {(16, 10)}
GENERIC_EPISODE_TAIL = re.compile(r"^(?:main\s*feature|title\s*\d+|disc\s*\d+)$", re.I)


def _is_trailing_aspect_ratio(name: str, match: re.Match[str]) -> bool:
    if match[3] is not None or (int(match[1]), int(match[2])) not in ASPECT_RATIO_X_TOKENS:
        return False
    prefix = name[: match.start()]
    tail = re.sub(
        r"\.(?:mkv|mp4|m4v|avi|mov|ts|m2ts|wmv|webm)$",
        "",
        name[match.end() :],
        flags=re.I,
    ).strip()
    if prefix.rstrip().endswith("(") and tail == ")":
        return True
    return not tail and TITLE_DELIMITER_BEFORE.search(prefix) is not None


def named_episodes(filename: str) -> set[tuple[int, int]]:
    """Recognize canonical single, repeated, and ranged SxxExx filename tokens."""
    episodes: set[tuple[int, int]] = set()
    for match in EPISODE_TOKEN.finditer(filename):
        season, previous = int(match[1]), int(match[2])
        episodes.add((season, previous))
        suffix = match[3]
        if suffix.startswith("-") and suffix[1:2].lower() != "e":
            number = int(suffix[1:])
            if previous <= number <= previous + 49:
                episodes.update((season, n) for n in range(previous, number + 1))
        else:
            for extra in re.finditer(r"(-?)e(\d{1,4})", suffix, re.I):
                number = int(extra[2])
                if extra[1] and previous <= number <= previous + 49:
                    episodes.update((season, n) for n in range(previous, number + 1))
                else:
                    episodes.add((season, number))
                previous = number
    for match in EPISODE_WORDS.finditer(filename):
        season, first = int(match[1]), int(match[2])
        episodes.add((season, first))
        if match[3]:
            last = int(match[3])
            if first <= last <= first + 49:
                episodes.update((season, n) for n in range(first, last + 1))
    if not episodes:
        for match in EPISODE_X_TOKEN.finditer(filename):
            if _is_trailing_aspect_ratio(filename, match):
                continue
            season, first = int(match[1]), int(match[2])
            episodes.add((season, first))
            if match[3]:
                last = int(match[3])
                if first <= last <= first + 49:
                    episodes.update((season, n) for n in range(first, last + 1))
    return episodes


def _extract_episode_title(tail: str) -> str:
    delimiter = EPISODE_TITLE_DELIMITER.match(tail)
    if not delimiter:
        return ""
    candidate = re.sub(
        r"\.(?:mkv|mp4|m4v|avi|mov|ts|m2ts|wmv|webm)$",
        "",
        tail[delimiter.end() :],
        flags=re.I,
    )
    candidate = re.sub(r"\s+", " ", candidate).strip(" -_.")
    if not candidate or GENERIC_EPISODE_TAIL.match(candidate):
        return ""
    return candidate


def _title_episode_match(name: str) -> tuple[int, int, int, str] | None:
    codes = list(EPISODE_TOKEN.finditer(name))
    words = list(EPISODE_WORDS.finditer(name))
    if codes or words:
        if len(codes) + len(words) != 1:
            return None
        if words:
            match = words[0]
            tail = name[match.end() :]
            if re.match(r"-\d|\s*-\s*(?:e|episode[\s_.-]*)\d", tail, re.I):
                return None
            season, first = int(match[1]), int(match[2])
            last = first
            if match[3]:
                number = int(match[3])
                if number <= first:
                    return None
                last = number
            return season, first, last, _extract_episode_title(tail)

        match = codes[0]
        # A complete episode code is required; an alphanumeric suffix could be
        # a disc or title identifier. Likewise, do not discard a spaced or malformed range end.
        tail = name[match.end() :]
        if tail[:1].isalnum() or re.match(r"-\d|\s*-\s*e\d", tail, re.I):
            return None
        season, first = int(match[1]), int(match[2])
        last = first
        suffix = match[3]
        if suffix.startswith("-") and suffix[1:2].lower() != "e":
            number = int(suffix[1:])
            if number <= first:
                return None
            last = number
        else:
            for part in re.finditer(r"(-?)e(\d{1,4})", suffix, re.I):
                number = int(part[2])
                if number <= last or (not part[1] and number != last + 1):
                    return None
                last = number
        return season, first, last, _extract_episode_title(tail)

    xcodes = [m for m in EPISODE_X_TOKEN.finditer(name) if not _is_trailing_aspect_ratio(name, m)]
    if len(xcodes) != 1:
        return None
    match = xcodes[0]
    tail = name[match.end() :]
    if re.match(r"-\d|\s*-\s*e\d", tail, re.I):
        return None
    season, first = int(match[1]), int(match[2])
    last = first
    if match[3]:
        number = int(match[3])
        if number <= first:
            return None
        last = number
    return season, first, last, _extract_episode_title(tail)


def _title_episode_range(name: str) -> tuple[int, int, int] | None:
    matched = _title_episode_match(name)
    return matched[:3] if matched else None


def automatic_episode_assignments(
    titles: list[dict], *, season: int | None = None, disc_name: str = ""
) -> list[dict]:
    """Use explicit episode codes from individual title names once the show is known."""
    volume_episode = _title_episode_range(disc_name)
    assignments = []
    for title in titles:
        name = title["name"]
        matched = _title_episode_match(name)
        identity = matched[:3] if matched else None
        if not title["selected"]:
            # Do not silently skip an explicitly numbered episode that was
            # filtered out of the rip, unless it is a proven duplicate track.
            if identity and title.get("duplicate_of") is None:
                return []
            continue
        if not matched or identity == volume_episode:
            return []
        title_season, first, last, episode_title = matched
        if season is not None and title_season != season:
            return []
        entry: dict = {
            "title_id": title["id"],
            "season": title_season,
            "episode": first,
            "episode_end": last,
        }
        if episode_title:
            entry["episode_title"] = episode_title
        assignments.append(entry)
    try:
        return list(validate_assignments(titles, assignments).values())
    except ValueError:
        # Repeated episode labels, overlapping ranges and out-of-range numbers
        # go to review without publishing any files.
        return []


def has_explicit_episode(
    name: str, *, season: int | None = None, disc_name: str = ""
) -> bool:
    """Recognize an individually numbered episode for smart title selection."""
    identity = _title_episode_range(name)
    if not identity or identity == _title_episode_range(disc_name):
        return False
    title_season, first, last = identity
    return (season is None or title_season == season) and 1 <= first <= last <= first + 49


def check_existing_episodes(directory: Path, assignment: dict, source: Path) -> None:
    """A renamed or differently encoded copy still occupies the same episode."""
    if not directory.exists():
        return
    expected = {
        (assignment["season"], n)
        for n in range(assignment["episode"], assignment["episode_end"] + 1)
    }
    for existing in directory.iterdir():
        if existing == source or existing.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        overlap = expected & named_episodes(existing.stem)
        if overlap:
            season, episode = min(overlap)
            raise FileExistsError(
                f"Episode S{season:02d}E{episode:02d} already exists: {existing.name}. "
                "Review the existing episode before publishing another copy"
            )


def validate_assignments(titles: list[dict], assignments: list[dict] | None) -> dict[int, dict]:
    selected = {t["id"] for t in titles if t["selected"]}
    mapped = {}
    used = set()
    for item in assignments or []:
        title_id = item.get("title_id")
        if title_id not in selected or title_id in mapped:
            raise ValueError("Match each selected file once, using only files from this rip")
        season, episode = item.get("season"), item.get("episode")
        end = item.get("episode_end")
        end = episode if end is None else end
        if (
            type(season) is not int
            or not 0 <= season <= 999
            or type(episode) is not int
            or not 1 <= episode <= 9999
            or type(end) is not int
            or not episode <= end <= min(episode + 49, 9999)
        ):
            raise ValueError(
                "Match every file to a season and episode; episode ranges must increase"
            )
        for number in range(episode, end + 1):
            key = (season, number)
            if key in used:
                raise ValueError(f"Episode S{season:02d}E{number:02d} is assigned more than once")
            used.add(key)
        mapped[title_id] = {**item, "episode_end": end}
    if not selected or mapped.keys() != selected:
        raise ValueError("Match every selected TV file to an episode before publishing")
    return mapped


def episode_code(assignment: dict) -> str:
    code = f"S{assignment['season']:02d}E{assignment['episode']:02d}"
    if assignment["episode_end"] != assignment["episode"]:
        code += f"-E{assignment['episode_end']:02d}"
    return code
