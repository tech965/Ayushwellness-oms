"""Delhivery foundation: config, read-only tracking client, adapter,
registration, and proof that nothing runs automatically or touches other
providers. Uses `httpx.MockTransport` — no network call, no real account.
"""

from __future__ import annotations

import httpx
import pytest
from app.core.config import Settings, settings
from app.core.exceptions import IntegrationError
from app.integrations.bootstrap import register_all_adapters
from app.integrations.delhivery import DelhiveryAdapter
from app.integrations.delhivery.client import MAX_WAYBILLS_PER_CALL, DelhiveryClient
from app.integrations.delhivery.config import DelhiveryConfig
from app.integrations.delhivery.errors import DelhiveryApiError
from app.integrations.nimbuspost.adapter import NimbusPostAdapter
from app.integrations.registry import (
    clear_adapters,
    get_adapter,
    restore_adapters,
    snapshot_adapters,
)
from app.integrations.retry import RetryPolicy
from app.integrations.shiprocket.adapter import ShiprocketAdapter
from app.models.integration import IntegrationCode
from app.models.mixins import SourceSystem
from app.tasks.sync_tasks import _SCHEDULED_SYNC_ENTITIES

TOKEN = "super-secret-delhivery-token"
_CONFIG = DelhiveryConfig(api_token=TOKEN, base_url="https://track.delhivery.com")
_FAST_RETRY = RetryPolicy(max_retries=2, base_delay_seconds=0.01, max_delay_seconds=0.02)


@pytest.fixture(autouse=True)
def _reset_adapter_registry():
    snapshot = snapshot_adapters()
    yield
    restore_adapters(snapshot)


def _client_with(handler) -> DelhiveryClient:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DelhiveryClient(_CONFIG, http_client=http_client, retry_policy=_FAST_RETRY)


# --- settings / config -------------------------------------------------


def test_everything_automatic_is_off_and_optional_by_default() -> None:
    fresh = Settings(_env_file=None)
    assert fresh.DELHIVERY_API_TOKEN is None
    assert fresh.DELHIVERY_WEBHOOK_SECRET is None
    assert fresh.DELHIVERY_WEBHOOK_ENABLED is False
    assert fresh.DELHIVERY_SYNC_ENABLED is False
    assert fresh.DELHIVERY_BASE_URL == "https://track.delhivery.com"


def test_config_is_none_without_a_token(monkeypatch) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_API_TOKEN", None)
    assert DelhiveryConfig.from_settings() is None
    monkeypatch.setattr(settings, "DELHIVERY_API_TOKEN", "   ")
    assert DelhiveryConfig.from_settings() is None


def test_config_from_settings_and_token_never_in_repr(monkeypatch) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_API_TOKEN", f" {TOKEN} ")
    config = DelhiveryConfig.from_settings()
    assert config is not None and config.api_token == TOKEN
    assert TOKEN not in repr(config) and TOKEN not in str(config)


def test_source_system_constant_added_without_changing_others() -> None:
    assert SourceSystem.DELHIVERY == "delhivery"
    assert SourceSystem.SHIPROCKET == "shiprocket"
    assert SourceSystem.NIMBUSPOST == "nimbuspost"


# --- client ------------------------------------------------------------


async def test_client_sends_token_header_only_and_waybills_as_params() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        seen["url"] = str(request.url)
        seen["method"] = request.method
        return httpx.Response(200, json={"ShipmentData": []})

    data = await _client_with(handler).track(waybills=["111", " 222 ", ""], ref_ids=["ORD-1"])

    assert data == {"ShipmentData": []}
    assert seen["method"] == "GET"
    assert seen["headers"]["authorization"] == f"Token {TOKEN}"
    assert seen["url"].startswith("https://track.delhivery.com/api/v1/packages/json/?")
    assert "waybill=111%2C222" in seen["url"]
    assert "ref_ids=ORD-1" in seen["url"]
    assert TOKEN not in seen["url"]  # never a query parameter


async def test_client_requires_an_identifier_and_caps_batch_size() -> None:
    client = _client_with(lambda r: httpx.Response(200, json={}))
    with pytest.raises(DelhiveryApiError) as empty:
        await client.track()
    assert empty.value.error_type == "validation_error"
    with pytest.raises(DelhiveryApiError) as big:
        await client.track(waybills=[str(i) for i in range(MAX_WAYBILLS_PER_CALL + 1)])
    assert big.value.error_type == "validation_error"


async def test_client_never_retries_auth_failures_and_never_leaks_token() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"detail": f"bad token {TOKEN}"})

    with pytest.raises(DelhiveryApiError) as exc:
        await _client_with(handler).track(waybills=["1"])
    assert calls["n"] == 1
    assert exc.value.error_type == "authentication_error"
    assert TOKEN not in str(exc.value) and TOKEN not in exc.value.message


async def test_client_retries_429_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"ok": True})

    assert await _client_with(handler).track(waybills=["1"]) == {"ok": True}
    assert calls["n"] == 2


async def test_client_retries_5xx_then_gives_up_with_typed_error() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503)

    with pytest.raises(DelhiveryApiError) as exc:
        await _client_with(handler).track(waybills=["1"])
    assert exc.value.error_type == "http_503"
    assert calls["n"] == 1 + _FAST_RETRY.max_retries


async def test_client_transport_error_message_has_no_url_or_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    with pytest.raises(DelhiveryApiError) as exc:
        await _client_with(handler).track(waybills=["SECRETAWB"])
    assert exc.value.error_type == "network_error"
    assert "SECRETAWB" not in exc.value.message and TOKEN not in exc.value.message


async def test_client_rejects_non_json_and_non_object_bodies() -> None:
    with pytest.raises(DelhiveryApiError) as not_json:
        await _client_with(lambda r: httpx.Response(200, text="<html>")).track(waybills=["1"])
    assert not_json.value.error_type == "permanent_error"
    with pytest.raises(DelhiveryApiError) as not_obj:
        await _client_with(lambda r: httpx.Response(200, json=[1, 2])).track(waybills=["1"])
    assert not_obj.value.error_type == "permanent_error"


# --- adapter -----------------------------------------------------------


async def test_unconfigured_adapter_reports_not_configured_and_makes_no_call(monkeypatch) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_API_TOKEN", None)
    adapter = DelhiveryAdapter()
    result = await adapter.health_check()
    assert result.connected is False
    assert "DELHIVERY_API_TOKEN" in (result.error_message or "")
    with pytest.raises(IntegrationError):
        await adapter.authenticate()


async def test_health_check_connected_when_token_accepted() -> None:
    adapter = DelhiveryAdapter(_client_with(lambda r: httpx.Response(200, json={})))
    assert (await adapter.health_check()).connected is True


async def test_health_check_treats_bad_lookup_as_token_accepted() -> None:
    adapter = DelhiveryAdapter(_client_with(lambda r: httpx.Response(404, json={})))
    assert (await adapter.health_check()).connected is True


async def test_health_check_fails_on_auth_error_without_leaking_token() -> None:
    adapter = DelhiveryAdapter(_client_with(lambda r: httpx.Response(401)))
    result = await adapter.health_check()
    assert result.connected is False
    assert TOKEN not in (result.error_message or "")


async def test_health_check_fails_on_server_error() -> None:
    adapter = DelhiveryAdapter(_client_with(lambda r: httpx.Response(500)))
    assert (await adapter.health_check()).connected is False


async def test_adapter_is_tracking_only() -> None:
    from datetime import UTC, datetime

    adapter = DelhiveryAdapter(_client_with(lambda r: httpx.Response(200, json={})))
    with pytest.raises(IntegrationError):
        await adapter.fetch("shipments")
    with pytest.raises(IntegrationError):
        await adapter.fetch_incremental("shipments", since=datetime.now(UTC))
    with pytest.raises(IntegrationError):
        adapter.normalize("shipments", {})
    assert await adapter.process_webhook("scan", {"AWB": "1"}) == {
        "entity_type": None,
        "normalized": None,
    }


# --- registration / isolation -----------------------------------------


def test_register_all_adapters_registers_delhivery_and_keeps_the_others() -> None:
    clear_adapters()
    register_all_adapters()
    assert isinstance(get_adapter(IntegrationCode.DELHIVERY), DelhiveryAdapter)
    assert isinstance(get_adapter(IntegrationCode.SHIPROCKET), ShiprocketAdapter)
    assert isinstance(get_adapter(IntegrationCode.NIMBUSPOST), NimbusPostAdapter)


def test_delhivery_is_never_scheduled_by_the_generic_sync() -> None:
    assert IntegrationCode.DELHIVERY not in _SCHEDULED_SYNC_ENTITIES
    assert IntegrationCode.SHIPROCKET in _SCHEDULED_SYNC_ENTITIES
    assert IntegrationCode.NIMBUSPOST in _SCHEDULED_SYNC_ENTITIES
