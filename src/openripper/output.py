"""Validated filename templates."""

import re
from string import Formatter

from .naming import clean_component

FIELDS = {
    "title",
    "disc",
    "job_id",
    "year",
    "year_suffix",
    "edition_suffix",
    "season",
    "episode",
    "episode_suffix",
    "title_index",
}


def validate_template(template: str) -> None:
    if (
        not template.strip()
        or len(template) > 200
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', re.sub(r"\{[^}]+\}", "", template))
    ):
        raise ValueError(
            "Naming templates must be a filename, without paths or reserved characters"
        )
    try:
        for _, name, spec, conversion in Formatter().parse(template):
            if name is None:
                continue
            if name not in FIELDS or conversion or spec not in {"", "02d", "03d"}:
                raise ValueError("Unsupported naming placeholder or format")
            if spec and name not in {"year", "season", "episode", "title_index"}:
                raise ValueError("Number formatting requires a numeric placeholder")
    except ValueError as exc:
        raise ValueError(f"Invalid naming template: {exc}") from exc


def render_name(template: str, **values) -> str:
    validate_template(template)
    defaults = {name: "" for name in FIELDS}
    defaults.update(year=0, season=1, episode=1, title_index=0)
    defaults.update(values)
    return clean_component(template.format_map(defaults))
