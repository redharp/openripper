"""Webhook and Home Assistant notification dispatcher with strict secret redaction."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, Field, SecretStr, model_validator

NOTIFICATION_PROVIDERS = ("webhook", "home_assistant")
NOTIFICATION_EVENTS = (
    "rip_started",
    "disc_ready_to_swap",
    "job_completed",
    "needs_review",
    "rip_failed",
    "storage_warning",
)
DEFAULT_EVENTS = {event: True for event in NOTIFICATION_EVENTS}

_EVENT_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def redact_url(url: str) -> str:
    """Strip userinfo and replace query parameter values with REDACTED."""
    raw = url.strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return raw

    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    if host:
        netloc = f"{host}:{port}" if port is not None else host
    else:
        netloc = parsed.netloc.rsplit("@", 1)[-1]

    if parsed.query:
        parts = []
        for item in parsed.query.split("&"):
            if not item:
                continue
            if "=" in item:
                key, _ = item.split("=", 1)
                parts.append(f"{key}=REDACTED" if key else "REDACTED")
            else:
                parts.append("REDACTED")
        redacted_query = "&".join(parts)
    else:
        redacted_query = ""

    return urlunsplit((parsed.scheme, netloc, parsed.path, redacted_query, ""))


def _redact_error(text: str, *, secret: str = "", url: str = "") -> str:
    redacted = text
    if url:
        safe_url = redact_url(url)
        if safe_url != url:
            redacted = redacted.replace(url, safe_url)
        parsed = urlsplit(url)
        if "@" in parsed.netloc:
            redacted = redacted.replace(parsed.netloc, parsed.netloc.rsplit("@", 1)[-1])
        if parsed.username and len(parsed.username) >= 4:
            redacted = redacted.replace(parsed.username, "REDACTED")
        if parsed.password:
            redacted = redacted.replace(parsed.password, "REDACTED")
        if parsed.query:
            for item in parsed.query.split("&"):
                if "=" in item:
                    _, val = item.split("=", 1)
                    if val:
                        redacted = redacted.replace(val, "REDACTED")
                elif item:
                    redacted = redacted.replace(item, "REDACTED")
    if secret:
        redacted = redacted.replace(secret, "REDACTED")
    return redacted


class NotificationConfig(BaseModel):
    enabled: bool = False
    url: str = Field(default="", max_length=2000)
    secret: SecretStr = SecretStr("")
    event_prefix: str = Field(default="openripper", max_length=64)
    events: dict[str, bool] = Field(default_factory=lambda: dict(DEFAULT_EVENTS))

    @model_validator(mode="before")
    @classmethod
    def accept_token_alias(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        if "token" in updated and not updated.get("secret"):
            updated["secret"] = updated["token"]
        if updated.get("events") is None:
            updated["events"] = dict(DEFAULT_EVENTS)
        return updated

    @model_validator(mode="after")
    def validate_config(self) -> NotificationConfig:
        self.url = self.url.strip()
        if self.url:
            try:
                parsed = urlsplit(self.url)
                valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                _ = parsed.port
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Use a valid http(s) notification URL")

        prefix = self.event_prefix.strip() or "openripper"
        if not _EVENT_PREFIX_RE.fullmatch(prefix) or ".." in prefix:
            raise ValueError(
                "Event prefix may only contain letters, numbers, underscores, hyphens, and dots"
            )
        self.event_prefix = prefix

        raw_events = self.events if isinstance(self.events, dict) else {}
        self.events = {
            event: bool(raw_events.get(event, DEFAULT_EVENTS[event]))
            for event in NOTIFICATION_EVENTS
        }

        if self.enabled and not self.url:
            raise ValueError("A target URL is required before enabling notifications")
        return self

    def public(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "url": redact_url(self.url),
            "secret_configured": bool(self.secret.get_secret_value()),
            "event_prefix": self.event_prefix,
            "events": dict(self.events),
        }

    def private(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "url": self.url,
            "secret": self.secret.get_secret_value(),
            "event_prefix": self.event_prefix,
            "events": dict(self.events),
        }


class NotificationDispatcher:
    """Dispatches OpenRipper events to webhooks and Home Assistant with bounded retries."""

    def __init__(
        self,
        settings: Any,
        database: Any,
        *,
        max_attempts: int = 3,
        base_backoff: float = 0.25,
        timeout: float = 10.0,
    ) -> None:
        self.settings = settings
        self.database = database
        self.max_attempts = max(1, int(max_attempts))
        self.base_backoff = max(0.0, float(base_backoff))
        self.timeout = max(0.1, float(timeout))

    def _config(self, provider: str) -> NotificationConfig:
        configs = getattr(self.settings, "notifications", None)
        raw = configs.get(provider, {}) if isinstance(configs, dict) else {}
        return NotificationConfig(**(raw if isinstance(raw, dict) else {}))

    def _build_request(
        self,
        provider: str,
        config: NotificationConfig,
        event_name: str,
        *,
        title: str,
        message: str,
        job_id: str | None,
        details: dict[str, Any] | None,
    ) -> tuple[str, dict[str, str], bytes]:
        timestamp = datetime.now(UTC).isoformat()
        secret = config.secret.get_secret_value()
        headers = {"Content-Type": "application/json"}

        if provider == "webhook":
            payload: dict[str, Any] = {
                "event": event_name,
                "title": title,
                "message": message,
                "text": f"{title}: {message}",
                "content": f"**{title}**\n{message}",
                "job_id": job_id,
                "details": details or {},
                "timestamp": timestamp,
            }
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            if secret:
                digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
                headers["X-OpenRipper-Signature"] = f"sha256={digest}"
            return config.url, headers, body

        if provider == "home_assistant":
            ha_event = f"{config.event_prefix}_{event_name}"
            target_url = f"{config.url.rstrip('/')}/api/events/{ha_event}"
            payload = {
                "event": event_name,
                "title": title,
                "message": message,
                "job_id": job_id,
                "details": details or {},
                "timestamp": timestamp,
            }
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            if secret:
                headers["Authorization"] = f"Bearer {secret}"
            return target_url, headers, body

        raise ValueError(f"Unsupported notification provider: {provider}")

    async def _deliver(
        self,
        provider: str,
        config: NotificationConfig,
        event_name: str,
        *,
        title: str,
        message: str,
        job_id: str | None = None,
        details: dict[str, Any] | None = None,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        target_url, headers, body = self._build_request(
            provider,
            config,
            event_name,
            title=title,
            message=message,
            job_id=job_id,
            details=details,
        )
        secret = config.secret.get_secret_value()
        redacted_target = redact_url(target_url)
        attempts_limit = max(1, max_attempts if max_attempts is not None else self.max_attempts)

        status = "failed"
        http_status: int | None = None
        error = ""
        attempts = 0

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            for attempt in range(attempts_limit):
                attempts = attempt + 1
                try:
                    response = await client.post(target_url, content=body, headers=headers)
                    http_status = response.status_code
                    if 200 <= response.status_code < 300:
                        status = "sent"
                        error = ""
                        break
                    error = f"HTTP {response.status_code}"
                    retryable = response.status_code == 429 or response.status_code >= 500
                    if not retryable:
                        break
                except httpx.HTTPError as exc:
                    http_status = None
                    error = _redact_error(
                        f"{type(exc).__name__}: {exc}",
                        secret=secret,
                        url=target_url,
                    )
                if attempt + 1 < attempts_limit:
                    await asyncio.sleep(self.base_backoff * (2**attempt))

        recorded = self.database.record_notification_delivery(
            provider=provider,
            event=event_name,
            job_id=job_id,
            target=redacted_target,
            status=status,
            http_status=http_status,
            attempts=attempts,
            error=error,
        )
        return {
            **recorded,
            "ok": status == "sent",
            "status_code": http_status,
        }

    async def emit(
        self,
        event_name: str,
        *,
        title: str,
        message: str,
        job_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        tasks = []
        for provider in NOTIFICATION_PROVIDERS:
            try:
                config = self._config(provider)
            except ValueError:
                continue
            if not config.enabled or not config.url:
                continue
            if not config.events.get(event_name, False):
                continue
            tasks.append(
                self._deliver(
                    provider,
                    config,
                    event_name,
                    title=title,
                    message=message,
                    job_id=job_id,
                    details=details,
                )
            )
        if not tasks:
            return []
        return list(await asyncio.gather(*tasks))

    async def test_provider(self, provider: str, config: NotificationConfig) -> dict[str, Any]:
        if provider not in NOTIFICATION_PROVIDERS:
            raise ValueError(f"Unsupported notification provider: {provider}")
        if not config.url:
            return {
                "ok": False,
                "status_code": None,
                "message": "Save a target URL before testing notifications",
            }
        result = await self._deliver(
            provider,
            config,
            "test",
            title="OpenRipper test notification",
            message="Test notification from OpenRipper",
            max_attempts=1,
        )
        label = provider.replace("_", " ").title()
        if result["ok"]:
            return {
                "ok": True,
                "status_code": result["status_code"],
                "message": f"Delivered test notification to {label}",
            }
        return {
            "ok": False,
            "status_code": result["status_code"],
            "message": f"Test notification to {label} failed: {result['error']}",
        }
