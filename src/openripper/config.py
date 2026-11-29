from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    return os.getenv(name, default)


def _env_nonempty(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class Settings:
    library_root: Path = Path("/media/library")
    movie_root: Path = Path("/media/library/Movies")
    tv_root: Path = Path("/media/library/TV")
    database_url: str = field(
        default="postgresql+psycopg://openripper:openripper@localhost:5432/openripper",
        repr=False,
    )
    poll_interval: float = 8.0
    auto_rip: bool = True
    eject_on_success: bool = True
    max_concurrent_rips: int = 2
    min_title_seconds: int = 1200
    auto_publish_confidence: float = 0.88
    rip_mode: str = "smart"
    tmdb_token: str | None = field(default=None, repr=False)
    makemkv_bin: str = "makemkvcon"
    makemkv_key: str | None = field(default=None, repr=False)
    udev_discovery: bool = True
    compatibility_check: bool = True
    sdf_path: Path = Path("/opt/makemkv/appdata/sdf.bin")
    simulate: bool = False
    output_mode: str = "library"
    preferences_path: Path = Path("config/openripper.json")
    drive_paths: dict[str, str] = field(default_factory=dict)
    disc_folder_template: str = "{disc}"
    movie_name_template: str = "{title}{year_suffix}{edition_suffix}"
    tv_name_template: str = "{title} - S{season:02d}E{episode:02d}{episode_suffix}"
    include_extras: bool = False
    review_before_rip: bool = False
    extras_min_seconds: int = 60
    subtitle_mode: str = "all"
    audio_mode: str = "all"
    preferred_languages: str = "eng"
    artwork_enabled: bool = True
    ffmpeg_bin: str = "ffmpeg"
    verify_video: bool = True
    handbrake_enabled: bool = False
    handbrake_bin: str = "HandBrakeCLI"
    handbrake_preset: str = "Fast 1080p30"
    handbrake_keep_original: bool = True
    integrations: dict[str, dict] = field(default_factory=dict, repr=False)
    _file_integrations: dict[str, dict] = field(default_factory=dict, repr=False)
    _env_integration_fields: dict[str, set[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.library_root = self.library_root.expanduser()
        self.movie_root = self.movie_root.expanduser()
        self.tv_root = self.tv_root.expanduser()
        self.preferences_path = self.preferences_path.expanduser()
        # Upgrade the previous default, including saved preferences.
        if self.disc_folder_template == "{disc} - {job_id}":
            self.disc_folder_template = "{disc}"
        if self.output_mode not in {"disc", "library"}:
            raise ValueError("OPENRIPPER_OUTPUT_MODE must be disc or library")
        if self.rip_mode not in {"smart", "main_feature", "all"}:
            raise ValueError("OPENRIPPER_RIP_MODE must be smart, main_feature or all")
        if self.poll_interval < 1:
            raise ValueError("OPENRIPPER_POLL_INTERVAL must be at least 1 second")
        if not 1 <= self.max_concurrent_rips <= 16:
            raise ValueError("Concurrent rips must be between 1 and 16")

    def persisted_integrations(self) -> dict[str, dict]:
        """Return integration config safe to persist without leaking env-only overrides."""
        persisted: dict[str, dict] = {}
        for provider, config in self.integrations.items():
            entry = dict(config)
            file_entry = self._file_integrations.get(provider, {})
            for field_name in self._env_integration_fields.get(provider, ()):
                default = False if field_name == "enabled" else ""
                entry[field_name] = file_entry.get(field_name, default)
            persisted[provider] = entry
        return persisted

    def clear_env_integration_override(self, provider: str) -> None:
        self._env_integration_fields.pop(provider, None)

    def set_integration(self, provider: str, private_config: dict) -> dict[str, dict]:
        values = {**self.integrations, provider: dict(private_config)}
        self.integrations = values
        self._file_integrations[provider] = dict(private_config)
        self._env_integration_fields.pop(provider, None)
        return values

    def public_preferences(self) -> dict:
        return {
            "library_root": str(self.library_root.resolve()),
            "auto_rip": self.auto_rip,
            "eject_on_success": self.eject_on_success,
            "output_mode": self.output_mode,
            "rip_mode": self.rip_mode,
            "max_concurrent_rips": self.max_concurrent_rips,
            "movie_root": str(self.movie_root.resolve()),
            "tv_root": str(self.tv_root.resolve()),
            **{name: getattr(self, name) for name in ADVANCED_PREFERENCES},
        }

    @property
    def staging_root(self) -> Path:
        return self.library_root / ".openripper-staging"

    @property
    def artwork_cache_root(self) -> Path:
        return self.preferences_path.parent / "artwork"

    @classmethod
    def from_env(cls) -> Settings:
        library_root = Path(_env_nonempty("OPENRIPPER_LIBRARY_ROOT", "/media/library")).expanduser()
        settings = cls(
            library_root=library_root,
            movie_root=Path(
                _env_nonempty(
                    "OPENRIPPER_MOVIE_ROOT",
                    str(library_root / "Movies"),
                )
            ).expanduser(),
            tv_root=Path(
                _env_nonempty(
                    "OPENRIPPER_TV_ROOT",
                    str(library_root / "TV"),
                )
            ).expanduser(),
            database_url=_env_nonempty(
                "OPENRIPPER_DATABASE_URL",
                "postgresql+psycopg://openripper:openripper@localhost:5432/openripper",
            ),
            poll_interval=float(_env_nonempty("OPENRIPPER_POLL_INTERVAL", "8")),
            auto_rip=_bool("OPENRIPPER_AUTO_RIP", True),
            eject_on_success=_bool("OPENRIPPER_EJECT_ON_SUCCESS", True),
            max_concurrent_rips=max(1, int(_env_nonempty("OPENRIPPER_MAX_CONCURRENT_RIPS", "2"))),
            min_title_seconds=max(0, int(_env_nonempty("OPENRIPPER_MIN_TITLE_SECONDS", "1200"))),
            auto_publish_confidence=min(
                1.0,
                max(
                    0.0,
                    float(_env_nonempty("OPENRIPPER_AUTO_PUBLISH_CONFIDENCE", "0.88")),
                ),
            ),
            rip_mode=_env_nonempty("OPENRIPPER_RIP_MODE", "smart").lower(),
            tmdb_token=_env_nonempty("OPENRIPPER_TMDB_TOKEN"),
            makemkv_bin=_env_nonempty("OPENRIPPER_MAKEMKV_BIN", "makemkvcon"),
            makemkv_key=_env_nonempty("OPENRIPPER_MAKEMKV_KEY"),
            udev_discovery=_bool("OPENRIPPER_UDEV_DISCOVERY", True),
            compatibility_check=_bool("OPENRIPPER_COMPATIBILITY_CHECK", True),
            sdf_path=Path(
                _env_nonempty("OPENRIPPER_SDF_PATH", "/opt/makemkv/appdata/sdf.bin")
            ).expanduser(),
            simulate=_bool("OPENRIPPER_SIMULATE", False),
            ffmpeg_bin=_env_nonempty("OPENRIPPER_FFMPEG_BIN", "ffmpeg"),
            verify_video=_bool("OPENRIPPER_VERIFY_VIDEO", True),
            output_mode=_env_nonempty("OPENRIPPER_OUTPUT_MODE", "library").lower(),
            artwork_enabled=_bool("OPENRIPPER_ARTWORK_ENABLED", True),
            preferences_path=Path(
                _env_nonempty("OPENRIPPER_PREFERENCES_PATH", "config/openripper.json")
            ).expanduser(),
        )
        if settings.preferences_path.is_file():
            loaded = json.loads(settings.preferences_path.read_text(encoding="utf-8"))
            preferences = loaded if isinstance(loaded, dict) else {}
            root = preferences.get("library_root")
            saved_movie = preferences.get("movie_root")
            saved_tv = preferences.get("tv_root")
            if isinstance(root, str) and root.strip():
                settings.library_root = Path(root.strip()).expanduser()
                settings.movie_root = (
                    Path(saved_movie.strip()).expanduser()
                    if isinstance(saved_movie, str) and saved_movie.strip()
                    else settings.library_root / "Movies"
                )
                settings.tv_root = (
                    Path(saved_tv.strip()).expanduser()
                    if isinstance(saved_tv, str) and saved_tv.strip()
                    else settings.library_root / "TV"
                )
            else:
                if isinstance(saved_movie, str) and saved_movie.strip():
                    settings.movie_root = Path(saved_movie.strip()).expanduser()
                if isinstance(saved_tv, str) and saved_tv.strip():
                    settings.tv_root = Path(saved_tv.strip()).expanduser()
            for name in (
                "auto_rip",
                "eject_on_success",
                "output_mode",
                "rip_mode",
                "max_concurrent_rips",
            ) + ADVANCED_PREFERENCES:
                if name in preferences and preferences[name] is not None:
                    setattr(settings, name, preferences[name])
            settings.__post_init__()
            saved_integrations = preferences.get("integrations")
            if isinstance(saved_integrations, dict):
                settings.integrations = {
                    key: dict(val)
                    for key, val in saved_integrations.items()
                    if isinstance(val, dict)
                }
            else:
                settings.integrations = {}
            saved_ffmpeg = preferences.get("ffmpeg_bin")
            if _env_nonempty("OPENRIPPER_FFMPEG_BIN") is None and isinstance(saved_ffmpeg, str):
                settings.ffmpeg_bin = saved_ffmpeg.strip() or settings.ffmpeg_bin
        from .arr import ArrConfig

        for provider in ("radarr", "sonarr"):
            raw_file = settings.integrations.get(provider)
            file_values = dict(raw_file) if isinstance(raw_file, dict) else {}
            settings._file_integrations[provider] = dict(file_values)
            values = dict(file_values)
            env_url = _env_nonempty(f"OPENRIPPER_{provider.upper()}_URL")
            env_key = _env_nonempty(f"OPENRIPPER_{provider.upper()}_API_KEY")
            overridden: set[str] = set()
            if env_url is not None:
                file_url = str(file_values.get("url") or "").strip().rstrip("/")
                if env_url.rstrip("/") != file_url and env_key is None:
                    # Never send a saved API key to a different server URL.
                    values["api_key"] = ""
                    overridden.add("api_key")
                    if values.get("enabled"):
                        values["enabled"] = False
                        overridden.add("enabled")
                values["url"] = env_url
                overridden.add("url")
            if env_key is not None:
                values["api_key"] = env_key
                overridden.add("api_key")
            if overridden:
                settings._env_integration_fields[provider] = overridden
            settings.integrations[provider] = ArrConfig(**values).private()
        return settings


ADVANCED_PREFERENCES = (
    "review_before_rip",
    "drive_paths",
    "disc_folder_template",
    "movie_name_template",
    "tv_name_template",
    "include_extras",
    "extras_min_seconds",
    "min_title_seconds",
    "subtitle_mode",
    "audio_mode",
    "preferred_languages",
    "artwork_enabled",
    "handbrake_enabled",
    "handbrake_bin",
    "handbrake_preset",
    "handbrake_keep_original",
)
