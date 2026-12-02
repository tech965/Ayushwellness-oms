"""Thin NimbusPost REST API v2 HTTP client.

All NimbusPost communication goes through `request()` — nothing else in
`app/integrations/nimbuspost/` (or anywhere in the OMS) makes an HTTP
call to NimbusPost directly. Handles headers, timeouts, and
retry/backoff for transient failures via `app.integrations.retry` —
mirrors `app.integrations.shiprocket.client.ShiprocketClient`.

Partner API v2 (confirmed, official docs: api-v2.nimbuspost.com/docs/
reference/v2, 2026-11-26): authentication is a static `x-api-key` /
`x-api-secret` header pair sent on every request. There is no login
step, no bearer token, and no token expiry — unlike the v1 email/
password -> bearer-token scheme this client used before. A 401
therefore means the configured key/secret itself is wrong or revoked,
not "the token expired"; it is never retried (retrying with the same
headers cannot succeed differently).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote

import httpx

from app.core.logging import get_logger
from app.integrations.nimbuspost.config import NimbusPostConfig
from app.integrations.nimbuspost.errors import (
    NimbusPostApiError,
    classify_http_error,
    classify_transport_error,
)
from app.integrations.retry import DEFAULT_RETRY_POLICY, RetryPolicy, compute_backoff_seconds

logger = get_logger(__name__)

_RETRYABLE_ERROR_TYPES = {
    "timeout",
    "network_error",
    "http_429",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
}
# The API allows 60 requests per minute per key; a longer wait than this after a
# 429 is not worth holding a worker for.
_MAX_RETRY_AFTER_SECONDS = 60.0


class NimbusPostClient:
    def __init__(
        self,
        config: NimbusPostConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        timeout_seconds: float = 30.0,
        min_interval_seconds: float = 0.0,
    ) -> None:
        self._config = config
        self._min_interval = min_interval_seconds
        self._last_request_at: float | None = None
        self._retry_policy = retry_policy
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        # Safe to compute per-request (cheap) — never logged, never
        # returned from any public method.
        return {
            "x-api-key": self._config.api_key,
            "x-api-secret": self._config.api_secret,
        }

    async def get_warehouses(self) -> dict[str, Any]:
        """`GET /v2/warehouses` — the one confirmed read-only v2 endpoint,
        used by `NimbusPostAdapter.authenticate()`/`health_check()` to
        verify the configured key/secret without any mutating call.
        """
        return await self.request("GET", "v2/warehouses")

    async def list_orders(self, params: dict[str, Any]) -> dict[str, Any]:
        """`GET /v2/orders` (read only). Cursor pagination: pass the previous
        page's `meta.pagination.next_cursor` as `cursor`, with the same filters
        and `limit`."""
        return await self.request("GET", "v2/orders", params=params)

    async def track_awb(self, awb: str) -> dict[str, Any]:
        """`GET /v2/tracking/{awb}` (read only): current tracking and every scan."""
        return await self.request("GET", f"v2/tracking/{quote(awb, safe='')}")

    async def _pace(self) -> None:
        """Spaces requests out to stay under the per-key rate limit."""
        if self._min_interval > 0 and self._last_request_at is not None:
            wait = self._last_request_at + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_request_at = time.monotonic()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Runs one REST request, retrying transient failures (timeout,
        network error, 429, 5xx) with exponential backoff. Raises
        `NimbusPostApiError` — never a raw `httpx` exception. `path` is
        relative to `base_url` (leading/trailing slashes on either side
        are normalized, so `v2/warehouses` and `/v2/warehouses` both join
        cleanly onto `https://api-v2.nimbuspost.com`).
        """
        url = f"{self._config.base_url.rstrip('/')}/{path.lstrip('/')}"
        attempt = 0
        while True:
            await self._pace()
            try:
                response = await self._client.request(
                    method, url, json=json, params=params, headers=self._headers()
                )
                response.raise_for_status()
                try:
                    return response.json()
                except ValueError as exc:
                    raise NimbusPostApiError(
                        "NimbusPost returned a response that is not JSON.",
                        error_type="permanent_error",
                        status_code=response.status_code,
                    ) from exc

            except httpx.HTTPStatusError as exc:
                error = classify_http_error(exc)
            except httpx.TransportError as exc:
                error = classify_transport_error(exc)

            attempt += 1
            if attempt > self._retry_policy.max_retries or error.error_type not in (
                _RETRYABLE_ERROR_TYPES
            ):
                raise error

            delay = compute_backoff_seconds(attempt=attempt, policy=self._retry_policy)
            if error.retry_after is not None:
                delay = min(error.retry_after, _MAX_RETRY_AFTER_SECONDS)
            logger.warning(
                "nimbuspost_request_retrying",
                attempt=attempt,
                error_type=error.error_type,
                delay_seconds=delay,
            )
            await asyncio.sleep(delay)
