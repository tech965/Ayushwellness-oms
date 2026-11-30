"""NimbusPostClient: v2 key/secret headers, HTTP transport, error
classification, retry/backoff. Uses `httpx.MockTransport` — no network
call, no real NimbusPost account. Mirrors `test_shiprocket_client.py`.
"""

from __future__ import annotations

import httpx
import pytest
from app.integrations.nimbuspost.client import NimbusPostClient
from app.integrations.nimbuspost.config import NimbusPostConfig
from app.integrations.nimbuspost.errors import NimbusPostApiError
from app.integrations.retry import RetryPolicy

pytestmark = pytest.mark.asyncio

_CONFIG = NimbusPostConfig(
    api_key="test-api-key",
    api_secret="test-api-secret",
    base_url="https://api-v2.nimbuspost.com",
)
_FAST_RETRY = RetryPolicy(max_retries=2, base_delay_seconds=0.01, max_delay_seconds=0.02)


def _client_with(handler) -> NimbusPostClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    return NimbusPostClient(_CONFIG, http_client=http_client, retry_policy=_FAST_RETRY)


async def test_client_sends_api_key_and_secret_headers_with_no_login() -> None:
    seen = {"calls": 0, "headers": None}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["calls"] += 1
        seen["headers"] = request.headers
        return httpx.Response(200, json={"status": True, "data": []})

    client = _client_with(handler)
    data = await client.request("GET", "v2/orders")

    assert data == {"status": True, "data": []}
    assert seen["calls"] == 1  # no separate login call
    assert seen["headers"]["x-api-key"] == "test-api-key"
    assert seen["headers"]["x-api-secret"] == "test-api-secret"
    assert "Authorization" not in seen["headers"]


async def test_client_joins_base_url_and_path_regardless_of_slashes() -> None:
    seen = {"url": None}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"status": True})

    client = _client_with(handler)
    await client.request("GET", "/v2/warehouses")
    assert seen["url"] == "https://api-v2.nimbuspost.com/v2/warehouses"


async def test_get_warehouses_calls_v2_warehouses_endpoint() -> None:
    seen = {"path": None}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json={"status": True, "data": []})

    client = _client_with(handler)
    data = await client.get_warehouses()
    assert data == {"status": True, "data": []}
    assert seen["path"] == "/v2/warehouses"


async def test_client_raises_authentication_error_on_401_without_retry() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(401, json={"status": False, "message": "bad key/secret"})

    client = _client_with(handler)
    with pytest.raises(NimbusPostApiError) as exc_info:
        await client.request("GET", "v2/warehouses")
    assert exc_info.value.error_type == "authentication_error"
    assert calls["count"] == 1  # never retried — same key/secret can't succeed differently


async def test_client_retries_transient_5xx_then_succeeds() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < 2:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"status": True})

    client = _client_with(handler)
    data = await client.request("GET", "v2/orders")
    assert data == {"status": True}
    assert calls["count"] == 2


async def test_client_gives_up_after_max_retries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={})

    client = _client_with(handler)
    with pytest.raises(NimbusPostApiError) as exc_info:
        await client.request("GET", "v2/orders")
    assert exc_info.value.error_type.startswith("http_5")


async def test_client_never_retries_validation_error() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(422, json={})

    client = _client_with(handler)
    with pytest.raises(NimbusPostApiError) as exc_info:
        await client.request("POST", "v2/shipments", json={})
    assert exc_info.value.error_type == "validation_error"
    assert calls["count"] == 1  # no retry attempted


async def test_client_classifies_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _client_with(handler)
    with pytest.raises(NimbusPostApiError) as exc_info:
        await client.request("GET", "v2/warehouses")
    assert exc_info.value.error_type in ("network_error", "timeout")
