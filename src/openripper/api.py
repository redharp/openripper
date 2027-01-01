from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import shutil
import tarfile
import tempfile
import zipfile
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy.exc import IntegrityError

from . import __version__, engine_upload, key_material
from .arr import PROVIDERS, ArrClient, ArrConfig, ArrError
from .artwork import dashboard_thumbnail_path, poster_path, published_videos, thumbnail_path
from .config import Settings, uvrip_mock_enabled
from .db import Database
from .handbrake import list_presets
from .integrations import handoff_state
from .media_servers import (
    MEDIA_SERVER_PROVIDERS,
    MediaServerClient,
    MediaServerConfig,
    MediaServerError,
)
from .notifications import (
    NOTIFICATION_EVENTS,
    NOTIFICATION_PROVIDERS,
    NotificationConfig,
    NotificationDispatcher,
    redact_url,
)
from .output import validate_template
from .ripper import (
    DriveInfo,
    RipperBackend,
    RipperError,
    UVRIPBackend,
)
from .service import RipperService
from .simulation import SimulationBackend
from .storage import summarize_destinations

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _command_available(command: str) -> bool:
    candidate = (command or "").strip()
    if not candidate:
        return False
    return bool(shutil.which(candidate))


def _coerce_int(value: Any, *, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid integer")
    return int(value)


def _origin_allowed(
    origin_header: str | None,
    host_header: str | None,
    forwarded_host_header: str | None = None,
) -> bool:
    if not origin_header:
        return True
    parsed = urlsplit(origin_header)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.hostname.lower() in LOOPBACK_HOSTS:
        return True
    origin_netloc = parsed.netloc.lower()
    allowed_hosts = {
        value.strip().lower()
        for raw in (host_header, forwarded_host_header)
        if raw
        for value in raw.split(",")
        if value.strip()
    }
    return origin_netloc in allowed_hosts


class IntegrationUpdate(BaseModel):
    enabled: bool = False
    url: str = ""
    api_key: SecretStr | None = None
    clear_api_key: bool = False
    local_path: str = ""
    remote_path: str = ""


class MediaServerUpdate(BaseModel):
    enabled: bool = False
    url: str = ""
    api_key: SecretStr | None = None
    clear_api_key: bool = False
    local_path: str = ""
    remote_path: str = ""


class NotificationUpdate(BaseModel):
    enabled: bool = False
    url: str = ""
    secret: SecretStr | None = None
    clear_secret: bool = False
    event_prefix: str = "openripper"
    events: dict[str, bool] | None = None


class DuplicateSkipRequest(BaseModel):
    eject: bool = True


class DiscardReviewsRequest(BaseModel, extra="forbid"):
    job_ids: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]] = Field(
        min_length=1, max_length=200
    )
    delete_staged: bool = Field(default=False, strict=True)


class DriveInitRequest(BaseModel):
    prepare_read: bool = False


class EncodeReorderRequest(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=200)


class ImportFile(BaseModel):
    title_id: int = Field(gt=0)
    episode_ids: list[int] = Field(default_factory=list, max_length=50)


class HandoffRequest(BaseModel):
    provider: str = Field(pattern="^(radarr|sonarr)$")
    target_id: int = Field(gt=0)
    files: list[ImportFile] = Field(min_length=1, max_length=100)


def persist_settings(settings: Settings) -> None:
    path = settings.preferences_path
    path.parent.mkdir(parents=True, exist_ok=True)
    persisted = settings.public_preferences()
    integrations = (
        settings.persisted_integrations()
        if hasattr(settings, "persisted_integrations")
        else settings.integrations
    )
    media_servers = (
        settings.persisted_media_servers()
        if hasattr(settings, "persisted_media_servers")
        else settings.media_servers
    )
    notifications = (
        settings.persisted_notifications()
        if hasattr(settings, "persisted_notifications")
        else settings.notifications
    )
    persisted.update(
        movie_root=str(settings.movie_root),
        tv_root=str(settings.tv_root),
        ffmpeg_bin=settings.ffmpeg_bin,
        integrations=integrations,
        media_servers=media_servers,
        notifications=notifications,
    )
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8"
    ) as output:
        temporary = Path(output.name)
        json.dump(persisted, output, indent=2)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class EpisodeAssignment(BaseModel):
    title_id: int = Field(gt=0)
    season: int = Field(ge=0, le=999)
    episode: int = Field(ge=1, le=9999)
    episode_end: int | None = Field(default=None, ge=1, le=9999)
    episode_title: str = Field(default="", max_length=180)


class MetadataUpdate(BaseModel):
    media_type: str = Field(pattern="^(movie|tv)$")
    title: str = Field(min_length=1, max_length=180)
    year: int | None = Field(default=None, ge=1888, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    episode_start: int | None = Field(default=None, ge=0, le=9999)
    edition: str = Field(default="", max_length=120)
    selected_title_ids: list[int] | None = None
    episode_assignments: list[EpisodeAssignment] | None = None


class StartRequest(BaseModel):
    media_type: str = Field(default="auto", pattern="^(auto|movie|tv)$")


class AutomationUpdate(BaseModel, extra="forbid"):
    auto_rip: bool | None = Field(default=None, strict=True)
    review_before_rip: bool | None = Field(default=None, strict=True)


class PreferencesUpdate(BaseModel):
    library_root: str = Field(min_length=1, max_length=1000)
    auto_rip: bool
    eject_on_success: bool
    output_mode: str = Field(pattern="^(disc|library)$")
    rip_mode: str = Field(pattern="^(smart|main_feature|all)$")
    max_concurrent_rips: int | None = Field(default=None, ge=1, le=16)
    movie_root: str | None = Field(default=None, min_length=1, max_length=1000)
    tv_root: str | None = Field(default=None, min_length=1, max_length=1000)
    drive_paths: dict[str, str] | None = None
    disc_folder_template: str | None = None
    movie_name_template: str | None = None
    tv_name_template: str | None = None
    include_extras: bool | None = None
    review_before_rip: bool | None = None
    extras_min_seconds: int | None = Field(default=None, ge=1, le=36000)
    min_title_seconds: int | None = Field(default=None, ge=0, le=36000)
    subtitle_mode: str | None = Field(default=None, pattern="^(all|preferred|none)$")
    audio_mode: str | None = Field(default=None, pattern="^(all|preferred)$")
    preferred_languages: str | None = Field(default=None, pattern=r"^[a-z]{3}(,[a-z]{3})*$")
    artwork_enabled: bool | None = None
    handbrake_enabled: bool | None = None
    handbrake_bin: str | None = Field(default=None, min_length=1, max_length=1000)
    handbrake_preset: str | None = Field(default=None, min_length=1, max_length=120)
    handbrake_keep_original: bool | None = None
    min_free_gb: float | None = Field(default=None, ge=0.0, le=10000.0, allow_inf_nan=False)
    max_concurrent_encodes: int | None = Field(default=None, ge=1, le=8)
    ripper_backend: str | None = Field(default=None, pattern="^uvrip$")
    engine_command: str | None = Field(default=None, max_length=1000)
    keydb_path: str | None = Field(default=None, max_length=1000)


def websocket_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    return jsonable_encoder(snapshot)


def create_ripper_backend(settings: Settings) -> RipperBackend:
    if settings.simulate:
        return SimulationBackend(showcase=settings.showcase)
    return UVRIPBackend(settings.resolved_engine_command(), settings)


def create_app(
    settings: Settings | None = None,
    backend: RipperBackend | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if not settings.simulate and uvrip_mock_enabled():
        raise ValueError(
            "UVRIP_ENGINE_MOCK would write placeholders to your media library. "
            "Unset it for real rips or use OPENRIPPER_SIMULATE=1 for the OpenRipper demo."
        )
    database = Database(settings.database_url)
    custom_backend = backend is not None
    if backend is None:
        backend = create_ripper_backend(settings)
    service = RipperService(settings, database, backend)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            await service.start()
            yield
        finally:
            try:
                await service.stop()
            finally:
                database.engine.dispose()

    app = FastAPI(
        title="OpenRipper",
        description="Self-hosted Blu-ray ripping with UVRIP",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.service = service

    static_root = Path(__file__).parent / "static"
    app.mount("/assets", StaticFiles(directory=static_root), name="assets")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(
            static_root / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/healthz")
    async def health() -> JSONResponse:
        database_ready = database.ping()
        payload = {
            "status": "ok" if database_ready else "degraded",
            "version": __version__,
            "simulation": settings.simulate,
            "auto_rip": settings.auto_rip,
            "output_mode": settings.output_mode,
            "library_root": str(settings.library_root),
            "movie_root": str(settings.movie_root),
            "tv_root": str(settings.tv_root),
            "database": "postgresql"
            if settings.database_url.startswith("postgresql")
            else "sqlite",
            "database_ready": database_ready,
            "backend": settings.active_backend,
            "discovery": (
                settings.discovery_source
                if settings.udev_discovery or settings.simulate
                else f"{settings.discovery_source}-polling"
            ),
        }
        return JSONResponse(payload, status_code=200 if database_ready else 503)

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return settings.public_preferences()

    def integration_config(provider: str, payload: IntegrationUpdate | None = None) -> ArrConfig:
        if provider not in PROVIDERS:
            raise HTTPException(404, "Unknown integration")
        values = dict(settings.integrations.get(provider, {}))
        if payload:
            # Never send a saved key to a newly entered server URL.
            changed_server = payload.url.strip().rstrip("/") != values.get("url", "")
            values.update(payload.model_dump(exclude={"api_key", "clear_api_key"}))
            if payload.clear_api_key or changed_server:
                values["api_key"] = ""
            if payload.api_key and payload.api_key.get_secret_value():
                values["api_key"] = payload.api_key.get_secret_value()
        try:
            return ArrConfig(**values)
        except ValidationError as exc:
            message = "; ".join(e["msg"] for e in exc.errors(include_input=False))
            raise HTTPException(422, message) from None

    @app.get("/api/integrations")
    async def get_integrations():
        return {provider: integration_config(provider).public() for provider in PROVIDERS}

    @app.put("/api/integrations/{provider}")
    async def save_integration(provider: str, payload: IntegrationUpdate):
        config = integration_config(provider, payload)
        async with service._poll_lock:
            if service.handoffs.tasks:
                raise HTTPException(
                    409, "Wait for active naming tasks to finish before changing connections"
                )
            values = {**settings.integrations, provider: config.private()}
            overrides = getattr(settings, "_env_integration_fields", None)
            extra = (
                {"_env_integration_fields": {k: set(v) for k, v in overrides.items()}}
                if isinstance(overrides, dict)
                else {}
            )
            updated = replace(settings, integrations=values, **extra)
            if hasattr(updated, "clear_env_integration_override"):
                updated.clear_env_integration_override(provider)
            try:
                persist_settings(updated)
            except OSError:
                raise HTTPException(422, "Could not save integration settings") from None
            if hasattr(settings, "set_integration"):
                settings.set_integration(provider, config.private())
            else:
                if hasattr(settings, "clear_env_integration_override"):
                    settings.clear_env_integration_override(provider)
                settings.integrations = values
        return config.public()

    @app.post("/api/integrations/{provider}/test")
    async def test_integration(provider: str, payload: IntegrationUpdate):
        try:
            return await ArrClient(provider, integration_config(provider, payload)).test()
        except ArrError as exc:
            raise HTTPException(422, str(exc)) from None

    def media_server_config(
        provider: str, payload: MediaServerUpdate | None = None
    ) -> MediaServerConfig:
        if provider not in MEDIA_SERVER_PROVIDERS:
            raise HTTPException(404, "Unknown media server")
        values = dict(settings.media_servers.get(provider, {}))
        if "token" in values and not values.get("api_key"):
            values["api_key"] = values["token"]
        values.pop("token", None)
        if payload:
            # Never send a saved key/token to a newly entered server URL.
            saved_url = str(values.get("url") or "").strip().rstrip("/")
            changed_server = payload.url.strip().rstrip("/") != saved_url
            values.update(payload.model_dump(exclude={"api_key", "clear_api_key"}))
            if payload.clear_api_key or changed_server:
                values["api_key"] = ""
            if payload.api_key and payload.api_key.get_secret_value():
                values["api_key"] = payload.api_key.get_secret_value()
        try:
            return MediaServerConfig(**values)
        except ValidationError as exc:
            message = "; ".join(e["msg"] for e in exc.errors(include_input=False))
            raise HTTPException(422, message) from None

    @app.get("/api/media-servers")
    async def get_media_servers() -> dict[str, Any]:
        return {
            provider: media_server_config(provider).public()
            for provider in MEDIA_SERVER_PROVIDERS
        }

    @app.put("/api/media-servers/{provider}")
    async def save_media_server(provider: str, payload: MediaServerUpdate) -> dict[str, Any]:
        config = media_server_config(provider, payload)
        async with service._poll_lock:
            values = {**settings.media_servers, provider: config.private()}
            overrides = getattr(settings, "_env_media_server_fields", None)
            extra = (
                {"_env_media_server_fields": {k: set(v) for k, v in overrides.items()}}
                if isinstance(overrides, dict)
                else {}
            )
            updated = replace(settings, media_servers=values, **extra)
            if hasattr(updated, "clear_env_media_server_override"):
                updated.clear_env_media_server_override(provider)
            try:
                persist_settings(updated)
            except OSError:
                raise HTTPException(422, "Could not save media server settings") from None
            if hasattr(settings, "set_media_server"):
                settings.set_media_server(provider, config.private())
            else:
                if hasattr(settings, "clear_env_media_server_override"):
                    settings.clear_env_media_server_override(provider)
                settings.media_servers = values
        return config.public()

    @app.post("/api/media-servers/{provider}/test")
    async def test_media_server(provider: str, payload: MediaServerUpdate) -> dict[str, Any]:
        try:
            return await MediaServerClient(provider, media_server_config(provider, payload)).test()
        except MediaServerError as exc:
            raise HTTPException(422, str(exc)) from None

    def _notification_private(provider: str, config: NotificationConfig) -> dict[str, Any]:
        private = config.private()
        if provider == "home_assistant":
            return {
                "enabled": private["enabled"],
                "url": private["url"].rstrip("/"),
                "token": private["secret"],
                "event_prefix": private["event_prefix"],
                "events": dict(private["events"]),
            }
        return {
            "enabled": private["enabled"],
            "url": private["url"],
            "secret": private["secret"],
            "events": dict(private["events"]),
        }

    def notification_config(
        provider: str, payload: NotificationUpdate | None = None
    ) -> NotificationConfig:
        if provider not in NOTIFICATION_PROVIDERS:
            raise HTTPException(404, "Unknown notification provider")
        values = dict(settings.notifications.get(provider, {}))
        if isinstance(values.get("events"), dict):
            values["events"] = dict(values["events"])
        if "token" in values and not values.get("secret"):
            values["secret"] = values["token"]
        values.pop("token", None)
        if payload:
            # Never send a saved secret/token to a newly entered URL, while allowing
            # clients that echo back the redacted URL to keep the saved URL unchanged.
            saved_url = str(values.get("url") or "").strip()
            payload_url = payload.url.strip()
            if provider == "home_assistant":
                payload_url = payload_url.rstrip("/")
            unchanged_redacted = bool(saved_url) and payload_url == redact_url(saved_url)
            if unchanged_redacted:
                effective_url = saved_url
                changed_server = False
            else:
                effective_url = payload_url
                changed_server = payload_url.rstrip("/") != saved_url.rstrip("/")
            values["enabled"] = payload.enabled
            values["url"] = effective_url
            if "event_prefix" in payload.model_fields_set or not values.get("event_prefix"):
                values["event_prefix"] = payload.event_prefix
            if payload.events is not None:
                existing_events = (
                    values.get("events") if isinstance(values.get("events"), dict) else {}
                )
                values["events"] = {**existing_events, **payload.events}
            if payload.clear_secret or changed_server:
                values["secret"] = ""
            if payload.secret and payload.secret.get_secret_value():
                values["secret"] = payload.secret.get_secret_value()
        try:
            return NotificationConfig(**values)
        except ValidationError as exc:
            message = "; ".join(e["msg"] for e in exc.errors(include_input=False))
            raise HTTPException(422, message) from None

    @app.get("/api/notifications")
    async def get_notifications() -> dict[str, Any]:
        return {
            "providers": {
                provider: notification_config(provider).public()
                for provider in NOTIFICATION_PROVIDERS
            },
            "events": list(NOTIFICATION_EVENTS),
        }

    @app.get("/api/notifications/history")
    async def notification_history(limit: int = 30) -> list[dict[str, Any]]:
        capped = min(max(1, limit), 100)
        return database.recent_notification_deliveries(limit=capped)

    @app.put("/api/notifications/{provider}")
    async def save_notification(provider: str, payload: NotificationUpdate) -> dict[str, Any]:
        config = notification_config(provider, payload)
        stored = _notification_private(provider, config)
        async with service._poll_lock:
            values = {**settings.notifications, provider: stored}
            overrides = getattr(settings, "_env_notification_fields", None)
            extra = (
                {"_env_notification_fields": {k: set(v) for k, v in overrides.items()}}
                if isinstance(overrides, dict)
                else {}
            )
            updated = replace(settings, notifications=values, **extra)
            if hasattr(updated, "clear_env_notification_override"):
                updated.clear_env_notification_override(provider)
            try:
                persist_settings(updated)
            except OSError:
                raise HTTPException(422, "Could not save notification settings") from None
            if hasattr(settings, "set_notification"):
                settings.set_notification(provider, stored)
            else:
                if hasattr(settings, "clear_env_notification_override"):
                    settings.clear_env_notification_override(provider)
                settings.notifications = values
        return config.public()

    @app.post("/api/notifications/{provider}/test")
    async def test_notification(provider: str, payload: NotificationUpdate) -> dict[str, Any]:
        config = notification_config(provider, payload)
        dispatcher = (
            service.notifications
            if hasattr(service, "notifications") and service.notifications is not None
            else NotificationDispatcher(settings, database)
        )
        try:
            return await dispatcher.test_provider(provider, config)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/integrations/{provider}/library")
    async def integration_library(provider: str, query: str = ""):
        integration_config(provider)
        try:
            items = await service.handoffs.client(provider).library(query)
        except ArrError as exc:
            raise HTTPException(422, str(exc)) from None
        if not isinstance(items, list):
            raise HTTPException(422, f"{provider.title()} returned an invalid library list")
        results = []
        for item in items[:100]:
            if (
                not isinstance(item, dict)
                or "id" not in item
                or not isinstance(item.get("title"), str)
            ):
                raise HTTPException(422, f"{provider.title()} returned an invalid library item")
            try:
                item_id = _coerce_int(item["id"])
                year = _coerce_int(item.get("year"), allow_none=True)
            except (TypeError, ValueError):
                raise HTTPException(
                    422, f"{provider.title()} returned an invalid library item"
                ) from None
            results.append({"id": item_id, "title": item["title"], "year": year})
        return results

    @app.get("/api/integrations/sonarr/episodes/{series_id}")
    async def integration_episodes(series_id: int):
        if series_id <= 0:
            raise HTTPException(422, "Series ID must be positive")
        try:
            items = await service.handoffs.client("sonarr").request(
                "GET", "episode", params={"seriesId": series_id}
            )
        except ArrError as exc:
            raise HTTPException(422, str(exc)) from None
        if not isinstance(items, list):
            raise HTTPException(422, "Sonarr returned an invalid episode list")
        episodes = []
        for item in items:
            if not isinstance(item, dict) or "id" not in item:
                raise HTTPException(422, "Sonarr returned an invalid episode item")
            title = item.get("title")
            if title is not None and not isinstance(title, str):
                raise HTTPException(422, "Sonarr returned an invalid episode item")
            try:
                episode_id = _coerce_int(item["id"])
                season_number = _coerce_int(item.get("seasonNumber"), allow_none=True)
                episode_number = _coerce_int(item.get("episodeNumber"), allow_none=True)
            except (TypeError, ValueError):
                raise HTTPException(422, "Sonarr returned an invalid episode item") from None
            episodes.append(
                {
                    "id": episode_id,
                    "title": title,
                    "seasonNumber": season_number,
                    "episodeNumber": episode_number,
                }
            )
        return episodes

    @app.post("/api/jobs/{job_id}/integration", status_code=202)
    async def start_handoff(job_id: str, payload: HandoffRequest):
        if not database.job_detail(job_id):
            raise HTTPException(404, "Job not found")
        try:
            await service.handoffs.start(
                job_id, payload.provider, payload.target_id, [f.model_dump() for f in payload.files]
            )
        except ArrError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"message": "Naming handoff started"}

    @app.post("/api/jobs/{job_id}/integration/check", status_code=202)
    async def check_handoff(job_id: str):
        if not database.job_detail(job_id):
            raise HTTPException(404, "Job not found")
        try:
            await service.handoffs.check(job_id)
        except ArrError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"message": "Checking the existing naming task"}

    @app.get("/api/capabilities")
    async def capabilities() -> dict[str, Any]:
        engine_cmd = settings.resolved_engine_command()
        available = _command_available(engine_cmd)
        return {
            "tmdb_configured": bool(settings.tmdb_token),
            "ffmpeg_available": _command_available(settings.ffmpeg_bin),
            "handbrake_available": _command_available(settings.handbrake_bin),
            "live_settings": True,
            "ripper_backend": settings.active_backend,
            "engine_available": available,
            "engine_command": engine_cmd,
            "engine_target": engine_upload.host_target(),
            "engine_override": engine_upload.engine_override(),
            "engine_upload_limit": engine_upload.MAX_UPLOAD,
            "engine_release": await asyncio.to_thread(engine_upload.known_release, engine_cmd),
            "engine_uploaded": Path(engine_cmd).parent.parent
            == engine_upload.engine_directory(settings.preferences_path),
            "key_upload_limit": key_material.MAX_UPLOAD,
            "keydb_default": str(key_material.keydb_default_path()),
            "private_data_default": str(key_material.private_data_path()),
            "hk_cache": str(key_material.hk_cache_path()),
            "keydb_installed": key_material.keydb_default_path().is_file(),
            "private_data_installed": key_material.private_data_path().is_file(),
            "drive_init_supported": available
            and bool(getattr(service.backend, "supports_drive_init", False)),
            "verify_mkv_supported": available
            and callable(getattr(service.backend, "verify_mkv", None)),
        }

    engine_update = asyncio.Lock()

    def check_engine_idle() -> None:
        if engine_upload.engine_override():
            raise HTTPException(409, "OPENRIPPER_ENGINE_COMMAND controls this server’s engine.")
        if database.fetchone(
            "SELECT id FROM jobs WHERE status IN "
            "('scanning','queued','ripping','publishing','needs_review',"
            "'encoding_queued','encoding') LIMIT 1"
        ):
            raise HTTPException(409, "Finish active jobs and reviews before changing UVRIP.")

    async def activate_engine(
        command: str, staged: Path | None = None, digest: str = ""
    ) -> dict[str, Any]:
        previous = settings.engine_command
        updated = replace(settings, engine_command=command)
        probe = UVRIPBackend(str(staged) if staged else updated.resolved_engine_command(), updated)
        try:
            async with asyncio.timeout(10):
                titles = await probe.scan_disc("mock://")
        except TimeoutError as exc:
            raise HTTPException(504, "The UVRIP test scan timed out.") from exc
        except RipperError as exc:
            raise HTTPException(422, f"UVRIP test failed. {exc}") from exc
        async with service._poll_lock:
            check_engine_idle()
            if previous != settings.engine_command:
                raise HTTPException(409, "The engine path changed during verification. Try again.")
            updated = replace(settings, engine_command=command)
            target = Path(command)
            installed = False
            try:
                if staged:
                    if target.parent.is_symlink() or target.is_symlink():
                        raise HTTPException(409, "The engine destination must not be a link.")
                    target.parent.mkdir(mode=0o700, exist_ok=True)
                    if target.exists():
                        with target.open("rb") as current:
                            if hashlib.file_digest(current, "sha256").hexdigest() != digest:
                                raise HTTPException(409, "The installed copy was modified.")
                    else:
                        staged.replace(target)
                        installed = True
                persist_settings(updated)
            except OSError as exc:
                if installed:
                    target.unlink(missing_ok=True)
                raise HTTPException(422, "Check write access to UVRIP settings.") from exc
            settings.engine_command = command
            if not custom_backend and not settings.simulate:
                service.backend = create_ripper_backend(settings)
                service._compatibility_checked.clear()
        return {"engine_command": command, "titles": len(titles), "sha256": digest}

    @app.post("/api/engine/upload")
    async def upload_engine(request: Request, check_latest: bool = False):
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Choose an extracted UVRIP executable.")
        if engine_update.locked():
            raise HTTPException(409, "An engine update is already in progress.")
        async with engine_update:
            check_engine_idle()
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > engine_upload.MAX_UPLOAD:
                    raise HTTPException(413, "The UVRIP executable exceeds 32 MiB.")
                data.extend(chunk)
            if not data:
                raise HTTPException(422, "The selected file is empty.")
            if data.startswith((b"PK\x03\x04", b"\x1f\x8b")):
                raise HTTPException(422, "Extract the archive and choose the UVRIP executable.")
            digest = hashlib.sha256(data).hexdigest()
            try:
                build = engine_upload.approved_build(settings.preferences_path, digest)
            except (OSError, UnicodeError) as exc:
                raise HTTPException(422, "Cannot read uvrip-trusted.sha256.") from exc
            if not build and check_latest:
                try:
                    async with asyncio.timeout(35):
                        build = await engine_upload.latest_build(digest)
                except (
                    TimeoutError,
                    httpx.HTTPError,
                    ValueError,
                    KeyError,
                    TypeError,
                    OSError,
                    EOFError,
                    tarfile.TarError,
                    zipfile.BadZipFile,
                ) as exc:
                    raise HTTPException(502, "Could not verify the latest GitHub release.") from exc
            if not build:
                raise HTTPException(
                    422,
                    f"Unrecognized build for {engine_upload.host_target()}. "
                    f"Use an official release or a server-approved SHA-256. File SHA-256: {digest}",
                )
            folder = engine_upload.engine_directory(settings.preferences_path)
            try:
                if folder.is_symlink():
                    raise HTTPException(409, "The engine directory must not be a link.")
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=folder) as temp:
                    staged = Path(temp) / engine_upload.EXECUTABLE
                    staged.write_bytes(data)
                    staged.chmod(0o700)
                    command = str(folder / digest / engine_upload.EXECUTABLE)
                    result = await activate_engine(command, staged, digest)
            except OSError as exc:
                raise HTTPException(422, "Cannot write to the engine directory.") from exc
            return {**result, "build": build}

    key_update = asyncio.Lock()

    @app.post("/api/keys/upload")
    async def upload_keys(request: Request):
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Choose KEYDB.cfg or MakeMKV’s _private_data.tar.")
        if key_update.locked():
            raise HTTPException(409, "A key file upload is already in progress.")
        async with key_update:
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > key_material.MAX_UPLOAD:
                    raise HTTPException(413, "Key files are limited to 128 MiB.")
                data.extend(chunk)
            try:
                result = await asyncio.to_thread(key_material.install, bytes(data))
            except key_material.KeyFileError as exc:
                raise HTTPException(422, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(422, "Check write access to the key destination.") from exc
            await service.broadcast()
            return result

    @app.post("/api/engine/default")
    async def restore_engine(request: Request):
        if request.headers.get("content-type") != "application/json":
            raise HTTPException(415, "Expected JSON.")
        if engine_update.locked():
            raise HTTPException(409, "An engine update is already in progress.")
        async with engine_update:
            check_engine_idle()
            return await activate_engine("")

    @app.post("/api/engine/test")
    async def test_engine() -> dict[str, int]:
        # Isolate the probe from live playlist selections and the simulation backend.
        probe = UVRIPBackend(settings.resolved_engine_command(), settings)
        try:
            async with asyncio.timeout(10):
                titles = await probe.scan_disc("mock://")
        except TimeoutError as exc:
            raise HTTPException(504, "UVRIP did not finish the test scan in 10 seconds.") from exc
        except RipperError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"titles": len(titles)}

    @app.get("/api/handbrake/presets")
    async def handbrake_presets():
        try:
            return await list_presets(settings.handbrake_bin)
        except (RipperError, TimeoutError):
            raise HTTPException(
                422, "Could not load HandBrake presets. Check the executable path and try again"
            ) from None

    async def clear_history(*, include_cancelled: bool) -> dict[str, int]:
        count = database.execute(
            "UPDATE jobs SET status='dismissed' "
            "WHERE status='failed' OR (status='cancelled' AND ?)",
            (include_cancelled,),
        )
        if count:
            noun = "entry" if count == 1 else "entries"
            scope = "failed or cancelled" if include_cancelled else "failed"
            database.add_event(f"Cleared {count} {scope} {noun}")
            await service.broadcast()
        return {"cleared": count}

    @app.post("/api/jobs/failed/clear")
    async def clear_failed():
        return await clear_history(include_cancelled=False)

    @app.post("/api/jobs/terminal/clear")
    async def clear_terminal():
        return await clear_history(include_cancelled=True)

    @app.post("/api/jobs/reviews/discard")
    async def discard_reviews(payload: DiscardReviewsRequest) -> dict[str, Any]:
        try:
            return await service.discard_reviews(
                payload.job_ids, delete_staged=payload.delete_staged
            )
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/jobs/{job_id}/dismiss")
    async def dismiss_terminal(job_id: str):
        job = database.fetchone("SELECT status FROM jobs WHERE id=?", (job_id,))
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] not in ("failed", "cancelled"):
            raise HTTPException(409, "Only failed or cancelled rips can be cleared")
        count = database.execute(
            "UPDATE jobs SET status='dismissed' WHERE id=? AND status=?", (job_id, job["status"])
        )
        if count == 0:
            raise HTTPException(409, "Job changed before it could be cleared")
        database.add_event(f"{job['status'].capitalize()} entry cleared", job_id=job_id)
        await service.broadcast()
        return {"cleared": count}

    @app.patch("/api/settings")
    async def set_automation(payload: AutomationUpdate) -> dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True)
        if not changes or None in changes.values():
            raise HTTPException(422, "Supply a boolean for auto_rip or review_before_rip")
        async with service._poll_lock:
            updated = replace(settings, **changes)
            try:
                persist_settings(updated)
            except OSError as exc:
                raise HTTPException(422, f"Could not save automation settings: {exc}") from exc
            settings.auto_rip = updated.auto_rip
            settings.review_before_rip = updated.review_before_rip
            if "auto_rip" in changes:
                database.add_event(
                    "Automatic ripping enabled" if settings.auto_rip else "Automatic ripping paused"
                )
            if "review_before_rip" in changes:
                database.add_event(
                    "Title preview enabled for future scans"
                    if settings.review_before_rip
                    else "Title preview disabled for future scans"
                )
        await service.broadcast()
        return settings.public_preferences()

    @app.put("/api/settings")
    async def save_settings(payload: PreferencesUpdate) -> dict[str, Any]:
        async with service._poll_lock:
            busy = database.fetchone(
                "SELECT id FROM jobs WHERE status IN "
                "('scanning','queued','ripping','publishing','needs_review',"
                "'encoding_queued','encoding') LIMIT 1"
            )
            values = payload.model_dump(exclude_none=True)
            for name in (
                "library_root",
                "movie_root",
                "tv_root",
                "handbrake_bin",
                "handbrake_preset",
            ):
                if name in values:
                    stripped = values[name].strip()
                    if not stripped:
                        raise HTTPException(422, f"{name} cannot be blank")
                    values[name] = stripped
            for name in ("engine_command", "keydb_path"):
                if name in values:
                    values[name] = values[name].strip()
            if values.get("keydb_path"):
                keydb_candidate = Path(values["keydb_path"]).expanduser()
                if not keydb_candidate.is_absolute():
                    raise HTTPException(422, "keydb_path must be an absolute path")
                if not keydb_candidate.is_file():
                    raise HTTPException(422, "keydb_path must point to an existing regular file")
                values["keydb_path"] = str(keydb_candidate.resolve())
            root = Path(values["library_root"]).expanduser()
            if not root.is_absolute():
                raise HTTPException(422, "Use an absolute destination path on the ripper host")
            root = root.resolve()
            values["library_root"] = root
            for name in ("movie_root", "tv_root"):
                if name in values:
                    candidate = Path(values[name]).expanduser()
                    if not candidate.is_absolute():
                        raise HTTPException(422, f"{name} must be an absolute path")
                    values[name] = candidate.resolve()
            if "drive_paths" in values:
                if len(values["drive_paths"]) > 32:
                    raise HTTPException(422, "At most 32 drive overrides are supported")
                normalized_drives: dict[str, str] = {}
                for key, path_value in values["drive_paths"].items():
                    stripped_key = key.strip()
                    stripped_path = path_value.strip()
                    if not stripped_key or not stripped_path:
                        raise HTTPException(422, "Drive destinations cannot be blank")
                    candidate = Path(stripped_path).expanduser()
                    if not candidate.is_absolute():
                        raise HTTPException(422, "Drive destinations must be absolute paths")
                    normalized_drives[stripped_key] = str(candidate.resolve())
                values["drive_paths"] = normalized_drives
            protected = set(values) - {
                "max_concurrent_rips",
                "auto_rip",
                "review_before_rip",
                "min_free_gb",
                "max_concurrent_encodes",
            }
            current = settings.public_preferences()
            if isinstance(current.get("drive_paths"), dict):
                current["drive_paths"] = {
                    k: str(Path(v).expanduser().resolve())
                    for k, v in current["drive_paths"].items()
                }
            if busy and any(
                (str(values[name]) if isinstance(values[name], Path) else values[name])
                != current[name]
                for name in protected
            ):
                raise HTTPException(
                    409,
                    "While jobs are active, only automatic ripping, title preview, "
                    "concurrent rips, concurrent encodes, and minimum free space can change",
                )
            try:
                for name in ("disc_folder_template", "movie_name_template", "tv_name_template"):
                    if name in values:
                        validate_template(values[name])
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            updated = replace(settings, **values)
            root_changed = root != settings.library_root.resolve()
            if root_changed:
                if payload.movie_root is None:
                    updated.movie_root = root / "Movies"
                if payload.tv_root is None:
                    updated.tv_root = root / "TV"
            handbrake_changed = (
                updated.handbrake_enabled != settings.handbrake_enabled
                or updated.handbrake_bin != settings.handbrake_bin
            )
            if (
                updated.handbrake_enabled
                and handbrake_changed
                and not shutil.which(updated.handbrake_bin)
            ):
                raise HTTPException(
                    422, "HandBrakeCLI was not found. Install it separately or fix its path"
                )
            try:
                if not busy:
                    destinations = {root, *(Path(p) for p in updated.drive_paths.values())}
                    destinations.update((updated.movie_root, updated.tv_root))
                    for destination in destinations:
                        destination.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryFile(dir=destination):
                            pass
                persist_settings(updated)
            except OSError as exc:
                raise HTTPException(422, f"Could not save destination/settings: {exc}") from exc
            backend_changed = (
                updated.engine_command != settings.engine_command
                or updated.keydb_path != settings.keydb_path
            )
            for field in (*values, "movie_root", "tv_root"):
                setattr(settings, field, getattr(updated, field))
            if backend_changed and not custom_backend and not settings.simulate:
                service.backend = create_ripper_backend(settings)
                service._compatibility_checked.clear()
            await service._semaphore.set_limit(settings.max_concurrent_rips)
            if hasattr(service, "set_max_concurrent_encodes"):
                await service.set_max_concurrent_encodes(settings.max_concurrent_encodes)
            database.add_event("Ripping settings saved")
        await service.broadcast()
        return settings.public_preferences()

    def _storage_destinations() -> dict[str, Path]:
        paths: dict[str, Path] = {
            "library": settings.library_root,
            "movies": settings.movie_root,
            "tv": settings.tv_root,
        }
        for drive_id, raw_path in settings.drive_paths.items():
            paths[f"drive:{drive_id}"] = Path(raw_path)
        return paths

    @app.get("/api/storage")
    async def storage_health() -> dict[str, Any]:
        if hasattr(service, "storage_summary"):
            result = await asyncio.to_thread(service.storage_summary)
            if inspect.isawaitable(result):
                return await result
            return result
        return await asyncio.to_thread(
            summarize_destinations,
            _storage_destinations(),
            headroom_gb=settings.min_free_gb,
        )

    @app.get("/api/encode-queue")
    async def get_encode_queue() -> dict[str, Any]:
        if hasattr(service, "encode_queue_snapshot"):
            return service.encode_queue_snapshot()
        return {
            "limit": settings.max_concurrent_encodes,
            "active_count": 0,
            "waiting_count": 0,
            "active": [],
            "waiting": [],
        }

    @app.post("/api/encode-queue/reorder")
    async def reorder_encode_queue(payload: EncodeReorderRequest) -> dict[str, Any]:
        if not hasattr(service, "reorder_encode_queue"):
            raise HTTPException(409, "Encode queue is unavailable")
        try:
            return await service.reorder_encode_queue(payload.job_ids)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/encode-queue/{job_id}/prioritize")
    async def prioritize_encode_job(job_id: str) -> dict[str, Any]:
        if not hasattr(service, "prioritize_encode_job"):
            raise HTTPException(409, "Encode queue is unavailable")
        try:
            return await service.prioritize_encode_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        if hasattr(service, "overview_async"):
            return await service.overview_async()
        return await asyncio.to_thread(service.overview)

    @app.get("/api/jobs/{job_id}")
    async def job_detail(job_id: str) -> dict[str, Any]:
        job = database.job_detail(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        job["telemetry"] = service._telemetry.get(job_id, {})
        job["integration"] = handoff_state(job)
        job["naming_supported"] = True
        if job["stage_path"] and (job["title"] or settings.output_mode == "disc"):
            job["destination_folder"] = str(service.destination_folder(job))
        if hasattr(service, "duplicate_info_for_job"):
            duplicate_info = service.duplicate_info_for_job(job)
            if duplicate_info is not None:
                job["duplicate_info"] = duplicate_info
        return job

    @app.post("/api/jobs/{job_id}/duplicate/skip")
    async def skip_duplicate(
        job_id: str,
        payload: Annotated[DuplicateSkipRequest | None, Body()] = None,
    ) -> dict[str, Any]:
        if not hasattr(service, "skip_duplicate_job"):
            raise HTTPException(409, "Duplicate skip is unavailable")
        try:
            return await service.skip_duplicate_job(
                job_id,
                eject=payload.eject if payload is not None else True,
            )
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RipperError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/api/jobs/{job_id}/duplicate/rerip", status_code=202)
    async def rerip_duplicate(job_id: str) -> dict[str, Any]:
        if not hasattr(service, "rerip_duplicate_job"):
            raise HTTPException(409, "Duplicate re-rip is unavailable")
        try:
            return await service.rerip_duplicate_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(409, "Another job is already active on this drive") from exc

    @app.post("/api/jobs/{job_id}/metadata")
    async def update_metadata(job_id: str, payload: MetadataUpdate) -> dict[str, Any]:
        if not database.job_detail(job_id):
            raise HTTPException(404, "Job not found")
        try:
            return await service.update_metadata(job_id, **payload.model_dump())
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(409, "Another job is already active on this drive") from exc

    @app.get("/api/jobs/{job_id}/disc-art")
    async def disc_art(job_id: str) -> Response:
        if (
            settings.simulate
            or not settings.tmdb_token
            or not settings.artwork_enabled
            or not JOB_ID_RE.fullmatch(job_id)
        ):
            raise HTTPException(404, "No disc artwork")
        job = database.fetchone(
            "SELECT title, year, media_type, metadata_confidence FROM jobs WHERE id=?", (job_id,)
        )
        if (
            not job
            or not job["year"]
            or job["metadata_confidence"] < settings.auto_publish_confidence
        ):
            raise HTTPException(404, "No disc artwork")
        image = await service.metadata.disc_art(job["title"], job["year"], job["media_type"])
        if not image:
            raise HTTPException(404, "No disc artwork")
        return Response(
            image,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/jobs/{job_id}/artwork")
    async def artwork(job_id: str) -> FileResponse:
        if not JOB_ID_RE.fullmatch(job_id):
            raise HTTPException(404, "No saved artwork")
        job = database.job_detail(job_id)
        if not job or not job["final_path"]:
            raise HTTPException(404, "No saved artwork")
        folder = Path(job["final_path"])
        kind = job["media_type"]
        cache_root = settings.artwork_cache_root.resolve()
        cached_thumb = dashboard_thumbnail_path(settings.artwork_cache_root, job_id)
        candidates: list[Path] = [
            poster_path(job),
            folder / "poster.jpg",  # Older TV jobs saved the poster beside the episodes.
        ]
        if not cached_thumb.is_symlink() and cached_thumb.resolve().is_relative_to(cache_root):
            candidates.append(cached_thumb)
        candidates.extend(
            thumbnail_path(Path(title["ripped_path"]), kind) for title in published_videos(job)
        )
        for path in candidates:
            if path.is_symlink() or not path.is_file():
                continue
            return FileResponse(path, media_type="image/jpeg")
        raise HTTPException(404, "No saved artwork")

    @app.post("/api/jobs/{job_id}/retry", status_code=202)
    async def retry(job_id: str) -> dict[str, str]:
        try:
            await service.retry_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(409, "Another job is already active on this drive") from exc
        return {"status": "queued"}

    @app.post("/api/jobs/{job_id}/start-now", status_code=202)
    async def start_queued_now(job_id: str) -> dict[str, str]:
        try:
            await service.start_queued_now(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"job_id": job_id}

    @app.post("/api/jobs/{job_id}/start", status_code=202)
    async def start_pending(job_id: str, payload: StartRequest):
        try:
            await service.start_pending(job_id, payload.media_type)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(409, "Another job is already active on this drive") from exc
        return {"job_id": job_id}

    @app.post("/api/jobs/{job_id}/cancel", status_code=202)
    async def cancel(job_id: str) -> dict[str, str]:
        try:
            await service.cancel_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, "Job not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "cancelling"}

    @app.post("/api/drives/{drive_id}/rip", status_code=202)
    async def rip_drive(drive_id: str) -> dict[str, str]:
        async with service._poll_lock:
            row = database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,))
            if not row:
                raise HTTPException(404, "Drive not found")
            if not row["disc_name"]:
                raise HTTPException(409, "There is no disc in this drive")
            if not row["online"]:
                raise HTTPException(409, "This drive is disconnected")
            drive = DriveInfo(
                id=row["id"],
                disc_index=row["disc_index"],
                name=row["name"],
                device=row["device"],
                disc_name=row["disc_name"],
                state=row["state"],
                status_text=row["status_text"],
            )
            try:
                job_id = service.queue_drive(drive)
                pending = database.job_detail(job_id)
                if pending and pending["status"] == "awaiting_start":
                    await service.start_pending(job_id, "auto")
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except IntegrityError as exc:
                raise HTTPException(409, "Another job is already active on this drive") from exc
        return {"job_id": job_id}

    @app.post("/api/drives/{drive_id}/eject", status_code=202)
    async def eject_drive(drive_id: str) -> dict[str, str]:
        try:
            await service.eject_drive(drive_id)
        except KeyError as exc:
            raise HTTPException(404, "Drive not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RipperError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"status": "tray_opened"}

    @app.post("/api/drives/{drive_id}/compatibility")
    async def check_compatibility(drive_id: str) -> dict[str, Any]:
        try:
            return await service.check_compatibility(drive_id)
        except KeyError as exc:
            raise HTTPException(404, "Drive not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/drives/{drive_id}/init")
    async def init_drive(
        drive_id: str,
        payload: Annotated[DriveInitRequest | None, Body()] = None,
    ) -> dict[str, Any]:
        if not hasattr(service, "init_drive"):
            raise HTTPException(409, "Drive initialization is unavailable")
        try:
            return await service.init_drive(
                drive_id,
                prepare_read=payload.prepare_read if payload is not None else False,
            )
        except KeyError as exc:
            raise HTTPException(404, "Drive not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RipperError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/api/poll", status_code=202)
    async def poll_now(
        _: Annotated[dict[str, Any] | None, Body()] = None,
    ) -> dict[str, str]:
        try:
            await service.poll_once()
        except RipperError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"status": "complete"}

    @app.websocket("/api/ws")
    async def websocket(websocket: WebSocket) -> None:
        if not _origin_allowed(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
            websocket.headers.get("x-forwarded-host"),
        ):
            await websocket.close(code=1008)
            return
        await websocket.accept()

        async def send_updates() -> None:
            async with aclosing(service.subscribe()) as snapshots:
                async for snapshot in snapshots:
                    await websocket.send_json(websocket_payload(snapshot))

        async def wait_for_disconnect() -> None:
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass

        tasks = [asyncio.create_task(send_updates()), asyncio.create_task(wait_for_disconnect())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (WebSocketDisconnect, RuntimeError, ConnectionResetError):
            return
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return app
