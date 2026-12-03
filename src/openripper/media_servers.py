"""Jellyfin and Plex library refresh clients. Never expose API keys or tokens."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, SecretStr, model_validator

from .arr import path_type

MEDIA_SERVER_PROVIDERS = ("jellyfin", "plex")
DEFAULT_TIMEOUT_SECONDS = 15.0


def _redact_secret(text: str, secret: str) -> str:
    if secret:
        return text.replace(secret, "REDACTED")
    return text


class MediaServerError(RuntimeError):
    """Raised when a media server request fails; strips credentials from messages."""

    def __init__(self, message: str, *, secret: str = "") -> None:
        super().__init__(_redact_secret(message, secret))


class MediaServerConfig(BaseModel):
    enabled: bool = False
    url: str = Field(default="", max_length=1000)
    api_key: SecretStr = SecretStr("")
    local_path: str = Field(default="", max_length=1000)
    remote_path: str = Field(default="", max_length=1000)

    @model_validator(mode="before")
    @classmethod
    def accept_token_alias(cls, data: Any) -> Any:
        if isinstance(data, dict) and "token" in data and not data.get("api_key"):
            updated = dict(data)
            updated["api_key"] = updated["token"]
            return updated
        return data

    @model_validator(mode="after")
    def validate_connection(self) -> MediaServerConfig:
        self.url = self.url.strip().rstrip("/")
        self.local_path = self.local_path.strip()
        self.remote_path = self.remote_path.strip()
        if self.url:
            try:
                parsed = urlsplit(self.url)
                valid = (
                    parsed.scheme in {"http", "https"}
                    and bool(parsed.hostname)
                    and not parsed.username
                    and not parsed.password
                    and not parsed.query
                    and not parsed.fragment
                )
                _ = parsed.port
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(
                    "Use an http(s) server URL without credentials or query parameters"
                )
        if bool(self.local_path) != bool(self.remote_path):
            raise ValueError("Set both sides of the path mapping, or leave both blank")
        for value in (self.local_path, self.remote_path):
            if value:
                parsed_path = path_type(value)(value)
                if not parsed_path.is_absolute() or ".." in parsed_path.parts:
                    raise ValueError(
                        "Path mappings must use absolute paths without parent traversal"
                    )
        if self.enabled and (not self.url or not self.api_key.get_secret_value()):
            raise ValueError(
                "A server URL and API key are required before enabling the integration"
            )
        return self

    def public(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "url": self.url,
            "local_path": self.local_path,
            "remote_path": self.remote_path,
            "key_configured": bool(self.api_key.get_secret_value()),
        }

    def private(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "url": self.url,
            "api_key": self.api_key.get_secret_value(),
            "local_path": self.local_path,
            "remote_path": self.remote_path,
        }


def _path_within(candidate: str, base: str) -> bool:
    if not candidate or not base:
        return False
    base_cls = path_type(base)
    candidate_cls = path_type(candidate)
    if base_cls is not candidate_cls:
        if base_cls is PureWindowsPath and candidate.startswith("//"):
            candidate_cls = PureWindowsPath
        else:
            return False
    try:
        candidate_cls(candidate).relative_to(base_cls(base))
    except ValueError:
        return False
    return True


class MediaServerClient:
    def __init__(self, provider: str, config: MediaServerConfig) -> None:
        if provider not in MEDIA_SERVER_PROVIDERS:
            raise MediaServerError("Choose Jellyfin or Plex")
        self.provider = provider
        self.config = config

    def map_path(self, local_path: str) -> str:
        value = local_path.strip()
        if not value:
            return value
        if ".." in path_type(value)(value).parts:
            raise MediaServerError("The media path contains parent traversal")
        if not self.config.local_path:
            return value
        source_cls = path_type(self.config.local_path)
        value_cls = path_type(value)
        if source_cls is not value_cls and not (
            source_cls is PureWindowsPath and value.startswith("//")
        ):
            return value
        try:
            relative = source_cls(value).relative_to(source_cls(self.config.local_path))
        except ValueError:
            return value
        target_cls = path_type(self.config.remote_path)
        return str(target_cls(self.config.remote_path).joinpath(*relative.parts))

    def _headers(self, token: str) -> dict[str, str]:
        if self.provider == "jellyfin":
            return {"X-Emby-Token": token, "Accept": "application/json"}
        return {"X-Plex-Token": token, "Accept": "application/json"}

    async def _request(
        self,
        method: str,
        route: str,
        *,
        allow_statuses: set[int] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        token = self.config.api_key.get_secret_value()
        if not self.config.url or not token:
            raise MediaServerError("Save a server URL and API key first", secret=token)
        headers = {**self._headers(token), **kwargs.pop("headers", {})}
        url = f"{self.config.url}/{route.lstrip('/')}" if route else f"{self.config.url}/"
        try:
            async with httpx.AsyncClient(
                timeout=DEFAULT_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                response = await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError:
            raise MediaServerError(
                "Could not reach the media server. Check the URL and connection",
                secret=token,
            ) from None
        if allow_statuses and response.status_code in allow_statuses:
            return response
        if response.status_code in {401, 403}:
            raise MediaServerError(
                "API key or token rejected. Check credentials and server permissions",
                secret=token,
            )
        if response.is_redirect:
            raise MediaServerError(
                "Server redirected the request. Use its final URL including any URL base",
                secret=token,
            )
        if response.is_error:
            raise MediaServerError(
                f"Server returned HTTP {response.status_code}. Check the media server log",
                secret=token,
            )
        return response

    def _parse_json(self, response: httpx.Response) -> Any:
        token = self.config.api_key.get_secret_value()
        try:
            return response.json()
        except ValueError:
            raise MediaServerError(
                "Media server returned an invalid JSON response",
                secret=token,
            ) from None

    async def test(self) -> dict[str, Any]:
        token = self.config.api_key.get_secret_value()
        if self.provider == "jellyfin":
            response = await self._request("GET", "System/Info")
            payload = self._parse_json(response)
            if not isinstance(payload, dict):
                raise MediaServerError(
                    "The URL did not return a Jellyfin system info response",
                    secret=token,
                )
            return {
                "provider": "jellyfin",
                "name": str(payload.get("ServerName") or "Jellyfin"),
                "version": str(payload.get("Version") or ""),
            }

        response = await self._request("GET", "")
        payload = self._parse_json(response)
        if not isinstance(payload, dict):
            raise MediaServerError(
                "The URL did not return a Plex status response",
                secret=token,
            )
        container = payload.get("MediaContainer", payload)
        if not isinstance(container, dict):
            raise MediaServerError(
                "The URL did not return a Plex MediaContainer response",
                secret=token,
            )
        name = container.get("friendlyName") or container.get("machineIdentifier") or "Plex"
        version = container.get("version") or ""
        return {
            "provider": "plex",
            "name": str(name),
            "version": str(version),
        }

    async def refresh_path(self, path: str, *, media_type: str = "movie") -> dict[str, Any]:
        token = self.config.api_key.get_secret_value()
        mapped = self.map_path(path)
        if self.provider == "jellyfin":
            response = await self._request(
                "POST",
                "Library/Media/Updated",
                json={"Updates": [{"Path": mapped, "UpdateType": "Created"}]},
                allow_statuses={404, 405},
            )
            if response.status_code in {404, 405}:
                await self._request("POST", "Library/Refresh")
                return {"provider": "jellyfin", "mode": "full", "path": mapped}
            return {"provider": "jellyfin", "mode": "targeted", "path": mapped}

        response = await self._request("GET", "library/sections")
        payload = self._parse_json(response)
        container = payload.get("MediaContainer", payload) if isinstance(payload, dict) else None
        directories = container.get("Directory", []) if isinstance(container, dict) else None
        if not isinstance(directories, list):
            raise MediaServerError(
                "Plex returned an invalid library sections response",
                secret=token,
            )

        matched_keys: list[str] = []
        for entry in directories:
            if not isinstance(entry, dict) or entry.get("key") is None:
                continue
            locations = entry.get("Location")
            if not isinstance(locations, list):
                continue
            if any(
                isinstance(loc, dict)
                and isinstance(loc.get("path"), str)
                and _path_within(mapped, loc["path"])
                for loc in locations
            ):
                key = str(entry["key"])
                if key not in matched_keys:
                    matched_keys.append(key)

        if matched_keys:
            for key in matched_keys:
                await self._request(
                    "GET",
                    f"library/sections/{key}/refresh",
                    params={"path": mapped},
                )
            return {"provider": "plex", "sections": matched_keys, "path": mapped}

        expected_type = "show" if media_type == "tv" else "movie"
        fallback_keys: list[str] = []
        for entry in directories:
            if not isinstance(entry, dict) or entry.get("key") is None:
                continue
            if entry.get("type") == expected_type:
                key = str(entry["key"])
                if key not in fallback_keys:
                    fallback_keys.append(key)

        for key in fallback_keys:
            await self._request("GET", f"library/sections/{key}/refresh")
        return {"provider": "plex", "sections": fallback_keys, "path": mapped}


class MediaServerRefresher:
    """Schedules non-blocking Jellyfin/Plex library refreshes for completed jobs."""

    def __init__(self, settings: Any, database: Any, broadcast: Any = None) -> None:
        self.settings = settings
        self.database = database
        self.broadcast = broadcast
        self.tasks: set[asyncio.Task[Any]] = set()

    def _config(self, provider: str) -> MediaServerConfig:
        configs = getattr(self.settings, "media_servers", None)
        raw = configs.get(provider, {}) if isinstance(configs, dict) else {}
        return MediaServerConfig(**(raw if isinstance(raw, dict) else {}))

    async def _notify_broadcast(self) -> None:
        if not self.broadcast:
            return
        result = self.broadcast()
        if inspect.isawaitable(result):
            await result

    async def _refresh_provider(
        self,
        job_id: str,
        provider: str,
        config: MediaServerConfig,
        paths: list[str],
        media_type: str,
    ) -> None:
        token = config.api_key.get_secret_value()
        try:
            client = MediaServerClient(provider, config)
            results = [await client.refresh_path(path, media_type=media_type) for path in paths]
            self.database.add_event(
                f"Media server refresh triggered for {provider.title()}",
                job_id=job_id,
                level="info",
                details={"provider": provider, "results": results},
            )
            await self._notify_broadcast()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_message = (
                _redact_secret(str(exc), token)
                if isinstance(exc, MediaServerError)
                else "Media server refresh failed. Check server settings and logs"
            )
            self.database.add_event(
                f"Media server refresh failed for {provider.title()}: {error_message}",
                job_id=job_id,
                level="warning",
                details={"provider": provider, "error": error_message},
            )
            await self._notify_broadcast()

    async def trigger_for_job(
        self,
        job_id: str,
        paths: list[str],
        media_type: str = "movie",
    ) -> list[asyncio.Task[Any]]:
        unique_paths = list(
            dict.fromkeys(p.strip() for p in paths if isinstance(p, str) and p.strip())
        )
        if not unique_paths:
            return []
        scheduled: list[asyncio.Task[Any]] = []
        for provider in MEDIA_SERVER_PROVIDERS:
            try:
                config = self._config(provider)
            except ValueError:
                self.database.add_event(
                    f"Media server refresh skipped for {provider.title()}: invalid configuration",
                    job_id=job_id,
                    level="warning",
                    details={"provider": provider},
                )
                continue
            if not config.enabled:
                continue
            task = asyncio.create_task(
                self._refresh_provider(job_id, provider, config, unique_paths, media_type)
            )
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            scheduled.append(task)
        return scheduled

    async def stop(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
