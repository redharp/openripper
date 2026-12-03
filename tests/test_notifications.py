from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from openripper.db import Database
from openripper.notifications import (
    NOTIFICATION_EVENTS,
    NotificationConfig,
    NotificationDispatcher,
    redact_url,
)


def test_redact_url_strips_userinfo_and_query_values_without_breaking_clean_urls() -> None:
    assert (
        redact_url("https://user:s3cr3t@ntfy.example.com:8443/openripper?auth=tok123&priority=high")
        == "https://ntfy.example.com:8443/openripper?auth=REDACTED&priority=REDACTED"
    )
    assert (
        redact_url("http://admin:pw@[::1]:8123/hook?token=abc")
        == "http://[::1]:8123/hook?token=REDACTED"
    )
    assert (
        redact_url("https://hooks.example.com/notify?baresecret")
        == "https://hooks.example.com/notify?REDACTED"
    )
    assert redact_url("https://hooks.example.com/ripper") == "https://hooks.example.com/ripper"
    assert redact_url("") == ""


def test_notification_config_normalizes_events_accepts_token_and_hides_secrets() -> None:
    with pytest.raises(ValidationError):
        NotificationConfig(enabled=True)
    with pytest.raises(ValidationError):
        NotificationConfig(url="ftp://hooks.example.com/notify")
    with pytest.raises(ValidationError):
        NotificationConfig(url="http://ha.local:8123", event_prefix="../evil")

    cfg = NotificationConfig(
        enabled=True,
        url="https://user:pw@hooks.example.com/notify?token=query-secret",
        token="ha-bearer-token",
        events={"rip_started": False, "unknown_event": True},
    )
    assert set(cfg.events) == set(NOTIFICATION_EVENTS)
    assert cfg.events["rip_started"] is False
    assert cfg.events["job_completed"] is True
    assert "unknown_event" not in cfg.events

    public = cfg.public()
    assert public["url"] == "https://hooks.example.com/notify?token=REDACTED"
    assert public["secret_configured"] is True
    assert "secret" not in public
    assert "ha-bearer-token" not in str(public)
    assert "query-secret" not in str(public)
    assert "pw" not in str(public)
    assert cfg.private()["secret"] == "ha-bearer-token"
    assert cfg.private()["url"] == "https://user:pw@hooks.example.com/notify?token=query-secret"


async def test_webhook_dispatch_payload_hmac_signature_event_filter_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'webhook.db'}")
    database.initialize()
    try:
        database.upsert_drive({"id": "drive-1", "disc_index": 0, "name": "Pioneer"})
        database.create_job(
            {
                "id": "job-42",
                "drive_id": "drive-1",
                "disc_name": "DUNE",
                "fingerprint": "fp-42",
                "status": "complete",
            }
        )

        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(204)

        factory = httpx.AsyncClient
        monkeypatch.setattr(
            "openripper.notifications.httpx.AsyncClient",
            lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
        )

        webhook_secret = "whsec_signing_key_123"
        settings = SimpleNamespace(
            notifications={
                "webhook": {
                    "enabled": True,
                    "url": "https://user:pass@hooks.example.com/rip?token=url-token-999",
                    "secret": webhook_secret,
                    "events": {"job_completed": True, "rip_started": False},
                }
            }
        )
        dispatcher = NotificationDispatcher(settings, database, base_backoff=0.0)

        # Disabled event must neither make an HTTP request nor create a delivery row.
        skipped = await dispatcher.emit(
            "rip_started",
            title="Rip started",
            message="Started Dune",
            job_id="job-42",
        )
        assert skipped == []
        assert captured == []
        assert database.recent_notification_deliveries() == []

        results = await dispatcher.emit(
            "job_completed",
            title="Rip complete",
            message="Dune (2021) published",
            job_id="job-42",
            details={"title": "Dune", "year": 2021},
        )
        assert len(results) == 1
        assert results[0]["ok"] is True
        assert results[0]["http_status"] == 204
        assert len(captured) == 1

        req = captured[0]
        expected_sig = (
            "sha256="
            + hmac.new(webhook_secret.encode("utf-8"), req.content, hashlib.sha256).hexdigest()
        )
        assert req.headers["X-OpenRipper-Signature"] == expected_sig
        payload = json.loads(req.content.decode("utf-8"))
        assert payload["event"] == "job_completed"
        assert payload["title"] == "Rip complete"
        assert payload["message"] == "Dune (2021) published"
        assert payload["text"] == "Rip complete: Dune (2021) published"
        assert payload["content"] == "**Rip complete**\nDune (2021) published"
        assert payload["job_id"] == "job-42"
        assert payload["details"] == {"title": "Dune", "year": 2021}
        assert "timestamp" in payload

        history = database.recent_notification_deliveries()
        assert len(history) == 1
        assert history[0]["target"] == "https://hooks.example.com/rip?token=REDACTED"
        serialized = str(history)
        assert "url-token-999" not in serialized
        assert "pass" not in serialized
        assert webhook_secret not in serialized
    finally:
        database.engine.dispose()


async def test_home_assistant_and_webhook_emit_concurrently_with_token_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'ha.db'}")
    database.initialize()
    try:
        arrived = 0
        both_in_flight = asyncio.Event()
        captured: dict[str, httpx.Request] = {}

        class BarrierTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal arrived
                captured[request.url.host or ""] = request
                arrived += 1
                if arrived == 2:
                    both_in_flight.set()
                # If emit() dispatched sequentially instead of concurrently, this times out.
                await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
                return httpx.Response(200, json={"message": "Event fired."})

        factory = httpx.AsyncClient
        monkeypatch.setattr(
            "openripper.notifications.httpx.AsyncClient",
            lambda **kw: factory(transport=BarrierTransport(), **kw),
        )

        settings = SimpleNamespace(
            notifications={
                "webhook": {
                    "enabled": True,
                    "url": "https://hooks.test/notify",
                    "events": {"disc_ready_to_swap": True},
                },
                "home_assistant": {
                    "enabled": True,
                    "url": "http://ha.test:8123/",
                    "token": "ha-long-lived-token",
                    "event_prefix": "media_ripper",
                    "events": {"disc_ready_to_swap": True},
                },
            }
        )
        dispatcher = NotificationDispatcher(settings, database, base_backoff=0.0)
        results = await dispatcher.emit(
            "disc_ready_to_swap",
            title="Swap disc",
            message="Drive 0 ejected",
            details={"drive": "drive-0"},
        )
        assert len(results) == 2
        assert all(item["ok"] for item in results)

        ha_req = captured["ha.test"]
        assert ha_req.url.path == "/api/events/media_ripper_disc_ready_to_swap"
        assert ha_req.headers["Authorization"] == "Bearer ha-long-lived-token"
        ha_body = json.loads(ha_req.content.decode("utf-8"))
        assert ha_body["event"] == "disc_ready_to_swap"
        assert ha_body["title"] == "Swap disc"
        assert ha_body["details"] == {"drive": "drive-0"}
        assert "ha-long-lived-token" not in str(database.recent_notification_deliveries())
    finally:
        database.engine.dispose()


async def test_retry_policy_retries_5xx_429_and_network_errors_but_not_4xx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'retries.db'}")
    database.initialize()
    try:
        responses: list[httpx.Response | Exception] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        def handler(request: httpx.Request) -> httpx.Response:
            outcome = responses.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        factory = httpx.AsyncClient
        monkeypatch.setattr(
            "openripper.notifications.httpx.AsyncClient",
            lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
        )
        monkeypatch.setattr("openripper.notifications.asyncio.sleep", fake_sleep)

        settings = SimpleNamespace(
            notifications={
                "webhook": {
                    "enabled": True,
                    "url": "https://user:pw@hooks.test/notify?token=secret-q",
                    "secret": "signing-secret-xyz",
                }
            }
        )
        dispatcher = NotificationDispatcher(settings, database, max_attempts=3, base_backoff=0.25)

        # 500 -> 429 -> 200 retries with 0.25s then 0.5s backoff and succeeds on attempt 3.
        responses = [httpx.Response(500), httpx.Response(429), httpx.Response(200)]
        res = await dispatcher.emit("rip_failed", title="Failed", message="Read error")
        assert res[0]["status"] == "sent"
        assert res[0]["attempts"] == 3
        assert res[0]["http_status"] == 200
        assert sleeps == [0.25, 0.5]

        # 400 (non-429 4xx) must NOT retry.
        sleeps.clear()
        responses = [httpx.Response(400), httpx.Response(200)]
        res = await dispatcher.emit("rip_failed", title="Failed", message="Bad payload")
        assert res[0]["status"] == "failed"
        assert res[0]["attempts"] == 1
        assert res[0]["http_status"] == 400
        assert sleeps == []

        # Network errors retry up to max_attempts and redact secrets/query params from stored error.
        sleeps.clear()
        responses = [
            httpx.ConnectError(
                "boom https://user:pw@hooks.test/notify?token=secret-q signing-secret-xyz"
            ),
            httpx.ConnectError("boom secret-q"),
            httpx.ConnectError("boom pw signing-secret-xyz"),
        ]
        res = await dispatcher.emit("rip_failed", title="Failed", message="Offline")
        assert res[0]["status"] == "failed"
        assert res[0]["attempts"] == 3
        assert res[0]["http_status"] is None
        assert sleeps == [0.25, 0.5]
        stored_error = res[0]["error"]
        assert "secret-q" not in stored_error
        assert "signing-secret-xyz" not in stored_error
        assert "pw" not in stored_error
    finally:
        database.engine.dispose()


async def test_test_provider_uses_single_attempt_and_records_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database(f"sqlite:///{tmp_path / 'test_provider.db'}")
    database.initialize()
    try:
        calls: list[httpx.Request] = []
        status_code = 500

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(status_code)

        factory = httpx.AsyncClient
        monkeypatch.setattr(
            "openripper.notifications.httpx.AsyncClient",
            lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
        )

        dispatcher = NotificationDispatcher(SimpleNamespace(notifications={}), database)
        # Testing must work even before enabled=True is toggled on, and never retry on 500.
        cfg = NotificationConfig(enabled=False, url="https://hooks.test/ping?api_key=abc")
        failed = await dispatcher.test_provider("webhook", cfg)
        assert failed["ok"] is False
        assert failed["status_code"] == 500
        assert len(calls) == 1
        assert json.loads(calls[0].content.decode("utf-8"))["event"] == "test"

        status_code = 200
        passed = await dispatcher.test_provider("webhook", cfg)
        assert passed["ok"] is True
        assert passed["status_code"] == 200
        assert len(calls) == 2

        ha_cfg = NotificationConfig(
            enabled=False,
            url="http://ha.test:8123",
            token="ha-test-secret",
            event_prefix="openripper",
        )
        ha_passed = await dispatcher.test_provider("home_assistant", ha_cfg)
        assert ha_passed["ok"] is True
        assert calls[-1].url.path == "/api/events/openripper_test"
        assert calls[-1].headers["Authorization"] == "Bearer ha-test-secret"

        deliveries = database.recent_notification_deliveries()
        assert len(deliveries) == 3
        assert all(row["event"] == "test" for row in deliveries)
        assert "ha-test-secret" not in str(deliveries)
        assert deliveries[1]["target"] == "https://hooks.test/ping?api_key=REDACTED"
    finally:
        database.engine.dispose()
