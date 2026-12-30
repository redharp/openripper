from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

_LEGACY_BACKENDS = {"makemkv", "openripper-engine", "command"}

MEDIA_SERVER_PROVIDERS = ("jellyfin", "plex")
NOTIFICATION_PROVIDERS = ("webhook", "home_assistant")
NOTIFICATION_EVENTS = (
    "rip_started",
    "disc_ready_to_swap",
    "job_completed",
    "needs_review",
    "rip_failed",
    "storage_warning",
)

_MEDIA_SERVER_ENV = {
    "jellyfin": ("OPENRIPPER_JELLYFIN_URL", "OPENRIPPER_JELLYFIN_API_KEY"),
    "plex": ("OPENRIPPER_PLEX_URL", "OPENRIPPER_PLEX_TOKEN"),
}

_NOTIFICATION_ENV = {
    "webhook": ("OPENRIPPER_WEBHOOK_URL", "OPENRIPPER_WEBHOOK_SECRET", "secret"),
    "home_assistant": ("OPENRIPPER_HA_URL", "OPENRIPPER_HA_TOKEN", "token"),
}


def _normalize_media_server(raw: dict | None) -> dict:
    values = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(values.get("enabled", False)),
        "url": str(values.get("url") or "").strip().rstrip("/"),
        "api_key": str(values.get("api_key") or ""),
        "local_path": str(values.get("local_path") or "").strip(),
        "remote_path": str(values.get("remote_path") or "").strip(),
    }


def _normalize_notification_events(raw: object) -> dict[str, bool]:
    events = {event: True for event in NOTIFICATION_EVENTS}
    if isinstance(raw, dict):
        for event in NOTIFICATION_EVENTS:
            if event in raw:
                events[event] = bool(raw[event])
    return events


def _normalize_notification(provider: str, raw: dict | None) -> dict:
    values = raw if isinstance(raw, dict) else {}
    events = _normalize_notification_events(values.get("events"))
    if provider == "home_assistant":
        token_value = values.get("token")
        if token_value is None and "secret" in values:
            token_value = values.get("secret")
        prefix = str(values.get("event_prefix") or "openripper").strip() or "openripper"
        return {
            "enabled": bool(values.get("enabled", False)),
            "url": str(values.get("url") or "").strip().rstrip("/"),
            "token": str(token_value or ""),
            "event_prefix": prefix,
            "events": events,
        }
    return {
        "enabled": bool(values.get("enabled", False)),
        "url": str(values.get("url") or "").strip(),
        "secret": str(values.get("secret") or ""),
        "events": events,
    }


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


def uvrip_mock_enabled() -> bool:
    # Match UVRIP v1's case-sensitive environment parser.
    return _env_nonempty("UVRIP_ENGINE_MOCK") in {"1", "true", "TRUE", "yes"}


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
    ripper_backend: str = "uvrip"
    engine_command: str = ""
    default_engine_command: str = "uvrip"
    keydb_path: str = ""
    native_discovery: bool = True
    rip_open_timeout: int = 600
    rip_stall_timeout: int = 600
    udev_discovery: bool = True
    compatibility_check: bool = True
    simulate: bool = False
    showcase: bool = False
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
    min_free_gb: float = 5.0
    max_concurrent_encodes: int = 1
    integrations: dict[str, dict] = field(default_factory=dict, repr=False)
    _file_integrations: dict[str, dict] = field(default_factory=dict, repr=False)
    _env_integration_fields: dict[str, set[str]] = field(default_factory=dict, repr=False)
    media_servers: dict[str, dict] = field(default_factory=dict, repr=False)
    _file_media_servers: dict[str, dict] = field(default_factory=dict, repr=False)
    _env_media_server_fields: dict[str, set[str]] = field(default_factory=dict, repr=False)
    notifications: dict[str, dict] = field(default_factory=dict, repr=False)
    _file_notifications: dict[str, dict] = field(default_factory=dict, repr=False)
    _env_notification_fields: dict[str, set[str]] = field(default_factory=dict, repr=False)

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
        self.ripper_backend = self.ripper_backend.strip().lower()
        self.engine_command = str(self.engine_command or "").strip()
        self.keydb_path = str(self.keydb_path or "").strip()
        if self.ripper_backend in _LEGACY_BACKENDS:
            self.ripper_backend = "uvrip"
        if self.ripper_backend == "simulation":
            # Use the same safety gates for both ways to enable the demo.
            self.simulate = True
            self.ripper_backend = "uvrip"
        if self.ripper_backend != "uvrip":
            raise ValueError("OPENRIPPER_RIPPER_BACKEND must be uvrip or simulation")
        executable = self.engine_command.replace("\\", "/").split("/")[-1].lower()
        if executable.removesuffix(".exe") in {"openripper-engine", "makemkvcon", "makemkvcon64"}:
            self.engine_command = ""
        if self.rip_open_timeout < 10:
            raise ValueError("OPENRIPPER_RIP_OPEN_TIMEOUT must be at least 10 seconds")
        if self.rip_stall_timeout < 10:
            raise ValueError("OPENRIPPER_RIP_STALL_TIMEOUT must be at least 10 seconds")
        if self.poll_interval < 1:
            raise ValueError("OPENRIPPER_POLL_INTERVAL must be at least 1 second")
        if not 1 <= self.max_concurrent_rips <= 16:
            raise ValueError("Concurrent rips must be between 1 and 16")
        if isinstance(self.min_free_gb, bool) or not isinstance(self.min_free_gb, (int, float)):
            raise ValueError("Minimum free space (GB) must be between 0 and 10000")
        self.min_free_gb = float(self.min_free_gb)
        if not math.isfinite(self.min_free_gb) or not 0.0 <= self.min_free_gb <= 10000.0:
            raise ValueError("Minimum free space (GB) must be between 0 and 10000")
        if isinstance(self.max_concurrent_encodes, bool) or not isinstance(
            self.max_concurrent_encodes, int
        ):
            raise ValueError("Concurrent encodes must be between 1 and 8")
        if not 1 <= self.max_concurrent_encodes <= 8:
            raise ValueError("Concurrent encodes must be between 1 and 8")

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

    def persisted_media_servers(self) -> dict[str, dict]:
        """Return media server config safe to persist without leaking env-only overrides."""
        persisted: dict[str, dict] = {}
        for provider, config in self.media_servers.items():
            entry = dict(config)
            file_entry = self._file_media_servers.get(provider, {})
            for field_name in self._env_media_server_fields.get(provider, ()):
                default = False if field_name == "enabled" else ""
                entry[field_name] = file_entry.get(field_name, default)
            persisted[provider] = entry
        return persisted

    def clear_env_media_server_override(self, provider: str) -> None:
        self._env_media_server_fields.pop(provider, None)

    def set_media_server(self, provider: str, private_config: dict) -> dict[str, dict]:
        normalized = _normalize_media_server(private_config)
        values = {**self.media_servers, provider: normalized}
        self.media_servers = values
        self._file_media_servers[provider] = dict(normalized)
        self._env_media_server_fields.pop(provider, None)
        return values

    def persisted_notifications(self) -> dict[str, dict]:
        """Return notification config safe to persist without leaking env-only overrides."""
        persisted: dict[str, dict] = {}
        for provider, config in self.notifications.items():
            entry = dict(config)
            if isinstance(entry.get("events"), dict):
                entry["events"] = dict(entry["events"])
            file_entry = self._file_notifications.get(provider, {})
            for field_name in self._env_notification_fields.get(provider, ()):
                default: object = False if field_name == "enabled" else ""
                if field_name in file_entry:
                    entry[field_name] = file_entry[field_name]
                elif field_name == "token" and "secret" in file_entry:
                    entry[field_name] = file_entry["secret"]
                else:
                    entry[field_name] = default
            persisted[provider] = entry
        return persisted

    def clear_env_notification_override(self, provider: str) -> None:
        self._env_notification_fields.pop(provider, None)

    def set_notification(self, provider: str, private_config: dict) -> dict[str, dict]:
        normalized = _normalize_notification(provider, private_config)
        values = {**self.notifications, provider: normalized}
        self.notifications = values
        file_copy = dict(normalized)
        if isinstance(file_copy.get("events"), dict):
            file_copy["events"] = dict(file_copy["events"])
        self._file_notifications[provider] = file_copy
        self._env_notification_fields.pop(provider, None)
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

    def resolved_engine_command(self) -> str:
        if self.engine_command:
            return os.path.expanduser(self.engine_command)
        return self.default_engine_command

    @property
    def active_backend(self) -> str:
        return "simulation" if self.simulate else self.ripper_backend

    @property
    def discovery_source(self) -> str:
        if self.simulate:
            return "simulation"
        source = "native" if self.native_discovery else self.ripper_backend
        return f"udev+{source}" if self.udev_discovery else source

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
            ripper_backend=_env_nonempty("OPENRIPPER_RIPPER_BACKEND", "uvrip"),
            engine_command=_env_nonempty("OPENRIPPER_ENGINE_COMMAND", ""),
            keydb_path=_env_nonempty("OPENRIPPER_KEYDB", ""),
            native_discovery=_bool("OPENRIPPER_NATIVE_DISCOVERY", True),
            rip_open_timeout=int(_env_nonempty("OPENRIPPER_RIP_OPEN_TIMEOUT", "600")),
            rip_stall_timeout=int(_env_nonempty("OPENRIPPER_RIP_STALL_TIMEOUT", "600")),
            udev_discovery=_bool("OPENRIPPER_UDEV_DISCOVERY", True),
            compatibility_check=_bool("OPENRIPPER_COMPATIBILITY_CHECK", True),
            simulate=_bool("OPENRIPPER_SIMULATE", False),
            showcase=_bool("OPENRIPPER_SHOWCASE", False),
            ffmpeg_bin=_env_nonempty("OPENRIPPER_FFMPEG_BIN", "ffmpeg"),
            verify_video=_bool("OPENRIPPER_VERIFY_VIDEO", True),
            output_mode=_env_nonempty("OPENRIPPER_OUTPUT_MODE", "library").lower(),
            artwork_enabled=_bool("OPENRIPPER_ARTWORK_ENABLED", True),
            min_free_gb=float(_env_nonempty("OPENRIPPER_MIN_FREE_GB", "5.0")),
            max_concurrent_encodes=int(_env_nonempty("OPENRIPPER_MAX_CONCURRENT_ENCODES", "1")),
            preferences_path=Path(
                _env_nonempty("OPENRIPPER_PREFERENCES_PATH", "config/openripper.json")
            ).expanduser(),
        )
        if settings.preferences_path.is_file():
            loaded = json.loads(settings.preferences_path.read_text(encoding="utf-8"))
            preferences = loaded if isinstance(loaded, dict) else {}
            # Legacy preferences may name an arbitrary external CLI with a different protocol.
            saved_backend = str(preferences.get("ripper_backend", "")).strip().lower()
            if saved_backend in _LEGACY_BACKENDS:
                preferences.pop("engine_command", None)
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
                env_vars = _ENV_PREFERENCE_OVERRIDES.get(name, ())
                if any(_env_nonempty(var) is not None for var in env_vars):
                    continue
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
            saved_media_servers = preferences.get("media_servers")
            if isinstance(saved_media_servers, dict):
                settings.media_servers = {
                    key: dict(val)
                    for key, val in saved_media_servers.items()
                    if isinstance(val, dict)
                }
            else:
                settings.media_servers = {}
            saved_notifications = preferences.get("notifications")
            if isinstance(saved_notifications, dict):
                settings.notifications = {
                    key: dict(val)
                    for key, val in saved_notifications.items()
                    if isinstance(val, dict)
                }
            else:
                settings.notifications = {}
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

        for provider, (url_env, key_env) in _MEDIA_SERVER_ENV.items():
            raw_file = settings.media_servers.get(provider)
            file_values = dict(raw_file) if isinstance(raw_file, dict) else {}
            settings._file_media_servers[provider] = dict(file_values)
            values = dict(file_values)
            env_url = _env_nonempty(url_env)
            env_key = _env_nonempty(key_env)
            overridden = set()
            if env_url is not None:
                file_url = str(file_values.get("url") or "").strip().rstrip("/")
                if env_url.rstrip("/") != file_url and env_key is None:
                    # Never send a saved API key/token to a different server URL.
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
                settings._env_media_server_fields[provider] = overridden
            settings.media_servers[provider] = _normalize_media_server(values)

        for provider, (url_env, secret_env, secret_field) in _NOTIFICATION_ENV.items():
            raw_file = settings.notifications.get(provider)
            file_values = dict(raw_file) if isinstance(raw_file, dict) else {}
            if isinstance(file_values.get("events"), dict):
                file_values["events"] = dict(file_values["events"])
            settings._file_notifications[provider] = dict(file_values)
            values = dict(file_values)
            env_url = _env_nonempty(url_env)
            env_secret = _env_nonempty(secret_env)
            overridden = set()
            if env_url is not None:
                file_url = str(file_values.get("url") or "").strip().rstrip("/")
                if env_url.rstrip("/") != file_url and env_secret is None:
                    # Never send a saved secret/token to a different server URL.
                    values[secret_field] = ""
                    if secret_field == "token" and "secret" in values:
                        values["secret"] = ""
                    overridden.add(secret_field)
                    if values.get("enabled"):
                        values["enabled"] = False
                        overridden.add("enabled")
                values["url"] = env_url
                overridden.add("url")
            if env_secret is not None:
                values[secret_field] = env_secret
                overridden.add(secret_field)
            if overridden:
                settings._env_notification_fields[provider] = overridden
            settings.notifications[provider] = _normalize_notification(provider, values)

        if settings.simulate and settings.showcase:
            # Keep the fictional discs offline without overwriting saved integrations.
            settings.tmdb_token = None
            for configs, overrides in (
                (settings.integrations, settings._env_integration_fields),
                (settings.media_servers, settings._env_media_server_fields),
                (settings.notifications, settings._env_notification_fields),
            ):
                for provider, config in configs.items():
                    config["enabled"] = False
                    overrides.setdefault(provider, set()).add("enabled")
        return settings


_ENV_PREFERENCE_OVERRIDES: dict[str, tuple[str, ...]] = {
    "ripper_backend": ("OPENRIPPER_RIPPER_BACKEND",),
    "engine_command": ("OPENRIPPER_ENGINE_COMMAND",),
    "keydb_path": ("OPENRIPPER_KEYDB",),
}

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
    "min_free_gb",
    "max_concurrent_encodes",
    "ripper_backend",
    "engine_command",
    "keydb_path",
)
