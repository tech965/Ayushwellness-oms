"""DelhiveryAdapter — Delhivery's `IntegrationAdapter` (foundation phase).

Delhivery is a tracking-only source here: it is not an order-pull source,
so `fetch`/`fetch_incremental`/`normalize` raise rather than silently
return empty data, and `process_webhook` returns nothing for the generic
`ENTITY_UPSERT_HANDLERS` dispatch (Delhivery scans are applied by a
dedicated tracking path added in a later phase, never by the generic one).

Optional by design: with no `DELHIVERY_API_TOKEN` the adapter is still
registered and simply reports "not configured". Nothing here runs on a
schedule.

`authenticate()` verifies the token with one read-only tracking lookup of
a sentinel AWB that cannot exist. A 401/403 (or any transport/server
failure) fails the check; a "bad lookup" answer (400/404/422) means the
token was accepted. UNVERIFIED against a live account — confirm what
Delhivery returns for an unknown AWB during staging.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.integrations.base import FetchPage, HealthCheckResult, IntegrationAdapter
from app.integrations.delhivery.client import DelhiveryClient
from app.integrations.delhivery.config import DelhiveryConfig
from app.integrations.delhivery.errors import DelhiveryApiError
from app.integrations.retry import RetryPolicy
from app.models.integration import IntegrationCode

logger = get_logger(__name__)

_RETRY_POLICY = RetryPolicy(max_retries=3, base_delay_seconds=2.0, max_delay_seconds=20.0)
_MIN_REQUEST_INTERVAL_SECONDS = 0.5
_PROBE_WAYBILL = "0000000000000"
_TOKEN_ACCEPTED_ERRORS = frozenset({"validation_error", "not_found"})
_NOT_CONFIGURED = "Delhivery integration is not configured (missing DELHIVERY_API_TOKEN)."


class DelhiveryAdapter(IntegrationAdapter):
    code = IntegrationCode.DELHIVERY

    def __init__(self, client: DelhiveryClient | None = None) -> None:
        self._client = client
        self._configured = client is not None or DelhiveryConfig.from_settings() is not None

    def _get_client(self) -> DelhiveryClient:
        if self._client is not None:
            return self._client
        config = DelhiveryConfig.from_settings()
        if config is None:
            logger.warning("delhivery_not_configured", reason="missing_api_token")
            raise IntegrationError(_NOT_CONFIGURED, details={"error_type": "not_configured"})
        self._client = DelhiveryClient(
            config, retry_policy=_RETRY_POLICY, min_interval_seconds=_MIN_REQUEST_INTERVAL_SECONDS
        )
        return self._client

    def client(self) -> DelhiveryClient:
        """The configured API client (for the tracking poll in a later phase)."""
        return self._get_client()

    async def aclose(self) -> None:
        if self._client is None:
            return
        client, self._client = self._client, None
        await client.aclose()

    # --- IntegrationAdapter interface --------------------------------

    async def authenticate(self) -> None:
        client = self._get_client()
        try:
            await client.track(waybills=[_PROBE_WAYBILL])
        except DelhiveryApiError as exc:
            if exc.error_type in _TOKEN_ACCEPTED_ERRORS:
                return
            raise IntegrationError(exc.message, details={"error_type": exc.error_type}) from exc

    async def health_check(self) -> HealthCheckResult:
        if not self._configured and self._client is None:
            return HealthCheckResult(connected=False, error_message=_NOT_CONFIGURED)
        started = time.perf_counter()
        try:
            await self.authenticate()
        except IntegrationError as exc:
            return HealthCheckResult(
                connected=False,
                response_time_ms=(time.perf_counter() - started) * 1000,
                error_message=exc.message,
            )
        return HealthCheckResult(
            connected=True, response_time_ms=(time.perf_counter() - started) * 1000
        )

    async def fetch(
        self, entity_type: str, *, cursor: str | None = None, limit: int = 50
    ) -> FetchPage:
        raise IntegrationError(
            "Delhivery adapter does not support fetch() — tracking only.",
            details={"error_type": "validation_error"},
        )

    async def fetch_incremental(
        self, entity_type: str, *, since: datetime, cursor: str | None = None, limit: int = 50
    ) -> FetchPage:
        raise IntegrationError(
            "Delhivery adapter does not support fetch_incremental() — tracking only.",
            details={"error_type": "validation_error"},
        )

    async def process_webhook(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"entity_type": None, "normalized": None}

    def normalize(self, entity_type: str, raw: dict[str, Any]) -> dict[str, Any]:
        raise IntegrationError(
            f"Delhivery adapter does not support entity_type '{entity_type}'.",
            details={"error_type": "validation_error"},
        )
