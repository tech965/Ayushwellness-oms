"""Thin Cashfree Payments API HTTP client (API version 2025-01-01).

All Cashfree communication goes through `request()` — nothing else in
`app/integrations/cashfree/` (or anywhere in the OMS) calls Cashfree
directly. Unlike Shiprocket, Cashfree's Payments API has no login/token
step: every request carries `x-client-id`/`x-client-secret`/
`x-api-version` headers directly (confirmed via Cashfree's official
Node SDK docs — see docs/integrations/cashfree.md), so this client is
simpler than `ShiprocketClient` — no token cache, just retry/backoff for
transient failures via `app.integrations.retry`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.core.logging import get_logger
from app.integrations.cashfree.config import CashfreeConfig
from app.integrations.cashfree.errors import (
    CashfreeApiError,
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


def _as_settlement_id_int64s(cf_settlement_ids: list[str]) -> list[int]:
    """`/pg/settlements` documents `cf_settlement_id` as a string, but
    `/pg/settlement/recon`'s `filters.cf_settlement_ids` requires int64
    values (confirmed by a production `should be int64` validation error)
    -- convert here, at the one point a string settlement id is about to
    cross that boundary, never at storage/normalization. Each id is
    validated independently so one malformed value can't crash an
    otherwise-valid chunk.
    """
    valid: list[int] = []
    for raw_id in cf_settlement_ids:
        try:
            valid.append(int(raw_id))
        except (TypeError, ValueError):
            logger.warning("cashfree_settlement_id_not_int64", cf_settlement_id=raw_id)
    return valid


class CashfreeClient:
    def __init__(
        self,
        config: CashfreeConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._config = config
        self._retry_policy = retry_policy
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        # Never logged — see `CashfreeConfig`/`Settings` docstrings.
        return {
            "x-client-id": self._config.client_id,
            "x-client-secret": self._config.client_secret,
            "x-api-version": self._config.api_version,
            "content-type": "application/json",
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Runs one REST request against `{base_url}{path}`, retrying
        transient failures (timeout, network error, 429, 5xx) with
        exponential backoff. Raises `CashfreeApiError` — never a raw
        `httpx` exception. Returns whatever Cashfree's response body
        decodes to — a JSON object for most endpoints, a JSON array for
        `GET .../payments` (see `get_payments_for_order`).
        """
        attempt = 0
        while True:
            try:
                response = await self._client.request(
                    method,
                    f"{self._config.base_url}{path}",
                    json=json,
                    params=params,
                    headers=self._headers(),
                )
                response.raise_for_status()
                return response.json()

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
            logger.warning(
                "cashfree_request_retrying",
                attempt=attempt,
                error_type=error.error_type,
                delay_seconds=delay,
            )
            await asyncio.sleep(delay)

    # --- Concrete Cashfree Payments API operations ------------------

    async def create_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        """`POST /orders` — `payload` is exactly the body
        `app.integrations.cashfree.normalizer.build_create_order_payload`
        builds (order_id, order_amount, order_currency, customer_details,
        order_meta, ...). Returns Cashfree's order object, including
        `cf_order_id`/`payment_session_id`/`order_status`.
        """
        try:
            return await self.request("POST", "/orders", json=payload)
        except CashfreeApiError as exc:
            logger.warning(
                "cashfree_create_order_failed", error_type=exc.error_type, status=exc.status_code
            )
            raise

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """`GET /orders/{order_id}` — current order state
        (`order_status`: ACTIVE/PAID/EXPIRED/TERMINATED), used for
        reconciliation."""
        return await self.request("GET", f"/orders/{order_id}")

    async def get_payments_for_order(self, order_id: str) -> list[dict[str, Any]]:
        """`GET /orders/{order_id}/payments` — every payment attempt
        against this order (array; a customer can retry with a different
        instrument after a failed attempt, each getting its own
        `cf_payment_id`)."""
        result = await self.request("GET", f"/orders/{order_id}/payments")
        return result if isinstance(result, list) else []

    async def get_payment(self, order_id: str, cf_payment_id: str) -> dict[str, Any]:
        """`GET /orders/{order_id}/payments/{cf_payment_id}` — one
        specific payment attempt by its Cashfree id."""
        return await self.request("GET", f"/orders/{order_id}/payments/{cf_payment_id}")

    async def get_reconciliation(
        self,
        *,
        start_date: str,
        end_date: str,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """`POST /recon` (PG Reconciliation) — every payment/refund/
        dispute event across the whole merchant account in a date range,
        cursor-paginated. Confirmed against Cashfree's current official
        API reference (see docs/integrations/cashfree.md) — this is the
        one endpoint that lists transactions in bulk; every other method
        on this client is scoped to one already-known order. `limit`
        caps at 1000 per Cashfree's documented maximum page size.
        """
        payload: dict[str, Any] = {
            "pagination": {"limit": min(limit, 1000), "cursor": cursor},
            "filters": {"start_date": start_date, "end_date": end_date},
        }
        return await self.request("POST", "/recon", json=payload)

    async def get_settlements(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        settlement_status: list[str] | None = None,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """`POST /settlements` (Get All Settlements) — settlement lots
        for a date range and/or status, cursor-paginated. Confirmed
        against Cashfree's current official API reference. Cashfree
        requires at least one filter; callers always supply a date
        range (see `CashfreeSyncService.sync_settlements`).
        """
        filters: dict[str, Any] = {}
        if start_date:
            filters["start_date"] = start_date
        if end_date:
            filters["end_date"] = end_date
        if settlement_status:
            filters["settlement_status"] = settlement_status
        payload: dict[str, Any] = {
            "pagination": {"limit": min(limit, 1000), "cursor": cursor},
            "filters": filters,
        }
        return await self.request("POST", "/settlements", json=payload)

    async def get_settlement_reconciliation(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        cf_settlement_ids: list[str] | None = None,
        settlement_utrs: list[str] | None = None,
        cursor: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """`POST /settlement/recon` (Settlement Reconciliation) -- the
        transaction-level rows behind settlements: per event (payment /
        refund / dispute / chargeback / reversal) the settlement id, UTR,
        service charge, tax and the amount that was part of the settlement.
        Cursor-paginated (max 1000). Per the official reference exactly one
        of: settlement ids, UTRs, or a date range (here `*_initiated_on`,
        ISO 8601) is used per call.
        """
        filters: dict[str, Any] = {}
        if cf_settlement_ids:
            int64_ids = _as_settlement_id_int64s(cf_settlement_ids)
            if not int64_ids:
                # Every supplied id failed validation -- never fall through
                # to an unrestricted settlement_utrs/date-range filter (that
                # would silently widen the query to unrelated settlements).
                raise CashfreeApiError(
                    "No valid int64 settlement id in the supplied "
                    "cf_settlement_ids; refusing to query without a "
                    "settlement filter.",
                    error_type="validation_error",
                )
            filters["cf_settlement_ids"] = int64_ids
        elif settlement_utrs:
            filters["settlement_utrs"] = settlement_utrs
        else:
            if start_date:
                filters["start_date_initiated_on"] = start_date
            if end_date:
                filters["end_date_initiated_on"] = end_date
        payload: dict[str, Any] = {
            "pagination": {"limit": min(limit, 1000), "cursor": cursor},
            "filters": filters,
        }
        return await self.request("POST", "/settlement/recon", json=payload)

    async def get_order_settlements(self, order_id: str) -> dict[str, Any]:
        """`GET /orders/{order_id}/settlements` -- settlement details for
        one order (used to fill in a single order on demand)."""
        return await self.request("GET", f"/orders/{order_id}/settlements")
