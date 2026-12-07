"""Thin Delhivery HTTP client — READ ONLY (Shipment Tracking API).

All Delhivery communication goes through `request()`. This phase of the
integration implements tracking only; Fetch Waybill and Shipment Creation
are intentionally not implemented.

    GET {base_url}/api/v1/packages/json/?waybill=<awb[,awb...]>
    GET {base_url}/api/v1/packages/json/?ref_ids=<order-ref[,...]>
    Authorization: Token <API_TOKEN>

The token is sent in the header only (never as a query parameter, which
would end up in access logs) and is never logged or returned. A 401 means
the token itself is wrong or revoked, so it is never retried.

UNVERIFIED against live responses: the exact `ref_ids` parameter name and
the maximum AWBs per call. Confirm against the Delhivery documentation and
a staging sample before relying on them (`MAX_WAYBILLS_PER_CALL` is set
conservatively).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.core.logging import get_logger
from app.integrations.delhivery.config import DelhiveryConfig
from app.integrations.delhivery.errors import (
    DelhiveryApiError,
    classify_http_error,
    classify_transport_error,
)
from app.integrations.retry import DEFAULT_RETRY_POLICY, RetryPolicy, compute_backoff_seconds

logger = get_logger(__name__)

TRACKING_PATH = "api/v1/packages/json/"
# Conservative; raise only once the documented limit is confirmed.
MAX_WAYBILLS_PER_CALL = 25

_RETRYABLE_ERROR_TYPES = {
    "timeout",
    "network_error",
    "http_429",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
}
_MAX_RETRY_AFTER_SECONDS = 60.0


class DelhiveryClient:
    def __init__(
        self,
        config: DelhiveryConfig,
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
        # Computed per request; never logged, never returned.
        return {"Authorization": f"Token {self._config.api_token}", "Accept": "application/json"}

    async def track(
        self, *, waybills: list[str] | None = None, ref_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Tracking for AWBs and/or order reference ids (read only)."""
        waybills = [w.strip() for w in (waybills or []) if w and w.strip()]
        ref_ids = [r.strip() for r in (ref_ids or []) if r and r.strip()]
        if not waybills and not ref_ids:
            raise DelhiveryApiError(
                "Delhivery tracking needs at least one AWB or reference id.",
                error_type="validation_error",
            )
        if len(waybills) > MAX_WAYBILLS_PER_CALL:
            raise DelhiveryApiError(
                f"At most {MAX_WAYBILLS_PER_CALL} AWBs per tracking call.",
                error_type="validation_error",
            )
        params: dict[str, str] = {}
        if waybills:
            params["waybill"] = ",".join(waybills)
        if ref_ids:
            params["ref_ids"] = ",".join(ref_ids)
        return await self.request("GET", TRACKING_PATH, params=params)

    async def _pace(self) -> None:
        if self._min_interval > 0 and self._last_request_at is not None:
            wait = self._last_request_at + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_request_at = time.monotonic()

    async def request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """One request; retries transient failures (timeout, network, 429, 5xx)
        with backoff. Raises `DelhiveryApiError`, never a raw httpx exception."""
        url = f"{self._config.base_url.rstrip('/')}/{path.lstrip('/')}"
        attempt = 0
        while True:
            await self._pace()
            try:
                response = await self._client.request(
                    method, url, params=params, headers=self._headers()
                )
                response.raise_for_status()
                try:
                    body = response.json()
                except ValueError as exc:
                    raise DelhiveryApiError(
                        "Delhivery returned a response that is not JSON.",
                        error_type="permanent_error",
                        status_code=response.status_code,
                    ) from exc
                if not isinstance(body, dict):
                    raise DelhiveryApiError(
                        "Delhivery returned an unexpected JSON shape.",
                        error_type="permanent_error",
                        status_code=response.status_code,
                    )
                return body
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
                "delhivery_request_retrying",
                attempt=attempt,
                error_type=error.error_type,
                delay_seconds=delay,
            )
            await asyncio.sleep(delay)
