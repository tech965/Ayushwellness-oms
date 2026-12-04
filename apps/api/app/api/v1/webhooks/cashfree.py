"""Cashfree Payment Gateway webhook endpoint.

    POST /api/v1/webhooks/cashfree/payment

Verifies `x-webhook-signature` (HMAC-SHA256 of
`x-webhook-timestamp + RAW_REQUEST_BODY`, base64-encoded, keyed by the
Cashfree client secret — see `app.integrations.cashfree.webhooks`)
against the *raw* bytes Cashfree sent, BEFORE any JSON parsing, then
hands the parsed payload to the generic `WebhookService` for idempotent
ingestion (the same mechanism Shopify's/Shiprocket's webhooks use)
before applying it via `CashfreePaymentService.apply_payment_event` —
the one place a Cashfree result is ever written to OMS `Payment`/`Order`
state. The frontend is never involved in this path (spec: never mark an
order paid from anything but a verified Cashfree webhook/reconciliation
result).

Always acks with 200 once the signature is valid and the payload is
well-formed — including when the event can't be safely applied (unknown
order, amount mismatch, already paid, unrecognized event type; the
`WebhookEvent` is marked IGNORED with the reason, never fabricated) — so
Cashfree never retries a delivery this endpoint already understood. Only
a genuine processing failure (e.g. a database error) returns 5xx.

`data.order.order_id` is required — and its absence is a hard 400 — only
for the three recognized payment-outcome types
(`app.integrations.cashfree.normalizer.RECOGNIZED_WEBHOOK_TYPES`). A
signature-valid delivery of any other `type` (an event this integration
doesn't yet process, or Cashfree dashboard's undocumented, non-standard
"Test" delivery) is treated like any other unrecognized event: acked
200, recorded IGNORED. This never weakens validation for a genuine
payment webhook, which still requires its order id.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import get_db
from app.integrations.cashfree.normalizer import (
    RECOGNIZED_WEBHOOK_TYPES,
    SETTLEMENT_WEBHOOK_TYPES,
    extract_decimal_amount,
    extract_error_details,
    extract_gateway_details,
    extract_order_data,
    extract_payment_data,
    parse_iso_datetime,
)
from app.integrations.cashfree.webhooks import resolve_webhook_secret, verify_webhook_signature
from app.integrations.shopify.live_webhooks import process_live_webhook
from app.models.integration import IntegrationCode
from app.repositories.integration import IntegrationRepository
from app.services.cashfree_gateway_sync_service import CashfreeGatewaySyncService
from app.services.cashfree_payment_service import CashfreePaymentService
from app.services.cashfree_webhook_diagnostics import log_cashfree_payload_shape
from app.services.webhook_service import WebhookService

router = APIRouter()
logger = get_logger(__name__)


@router.post("/payment", status_code=200)
async def receive_cashfree_payment_webhook(
    request: Request,
    x_webhook_signature: str | None = Header(default=None, alias="x-webhook-signature"),
    x_webhook_timestamp: str | None = Header(default=None, alias="x-webhook-timestamp"),
    x_webhook_version: str | None = Header(default=None, alias="x-webhook-version"),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    # CRITICAL: read the raw body before any JSON parsing — signature
    # verification MUST run against these exact bytes (spec: never
    # reconstruct/reserialize the payload for verification).
    raw_body = await request.body()

    secret = resolve_webhook_secret(
        client_secret=settings.CASHFREE_CLIENT_SECRET,
        webhook_secret=settings.CASHFREE_WEBHOOK_SECRET,
    )
    signature_valid = verify_webhook_signature(
        raw_body=raw_body,
        timestamp=x_webhook_timestamp,
        signature=x_webhook_signature,
        secret=secret,
    )
    logger.info(
        "cashfree_webhook_received",
        webhook_version=x_webhook_version,
        signature_present=bool(x_webhook_signature),
        timestamp_present=bool(x_webhook_timestamp),
        secret_configured=bool(secret),
        signature_valid=signature_valid,
    )
    if not signature_valid:
        logger.warning("cashfree_webhook_rejected", reason="invalid_signature")
        raise HTTPException(status_code=401, detail="Invalid or missing webhook signature.")

    # Only parsed (and only ever trusted) after the signature above has
    # already verified these exact bytes came from Cashfree.
    try:
        payload = json.loads(raw_body)
    except ValueError:
        logger.warning("cashfree_webhook_malformed_payload", reason="invalid_json")
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from None
    if not isinstance(payload, dict):
        logger.warning("cashfree_webhook_malformed_payload", reason="not_a_json_object")
        raise HTTPException(status_code=400, detail="Expected a JSON object payload.")

    # A second, Decimal-safe parse used ONLY to extract the payment
    # amount (spec §9: never use floating point for payment amounts) —
    # `json.loads`'s default `float` would already have lost the
    # guarantee of exact decimal precision before `apply_payment_event`
    # ever saw the value. Never stored anywhere; `payload` (float-based,
    # like every other webhook payload this codebase stores) is what
    # `WebhookEvent.payload`/`PaymentTransaction.raw_payload` persist.
    precise_payload = json.loads(raw_body, parse_float=Decimal)

    event_type = payload.get("type")
    order_data = extract_order_data(payload)
    payment_data = extract_payment_data(payload)
    raw_order_id = order_data.get("order_id")
    cashfree_order_id = raw_order_id if isinstance(raw_order_id, str) and raw_order_id else None

    # `data.order.order_id` is only required for the three recognized
    # payment-outcome types below — genuinely enforced, never weakened,
    # for those. A signature-valid request with a different (or absent)
    # `type` — including Cashfree dashboard's "Test" delivery, which is
    # not one of the three documented payment webhook types and doesn't
    # carry a `data.order` at all — is handled exactly like any other
    # unrecognized event a few lines down: acked 200, recorded IGNORED,
    # never a hard 400. A payload that *claims* to be a real payment
    # outcome but is missing its order id is still rejected here, since
    # that's a genuine anomaly worth surfacing, not a test/unknown event.
    if event_type in RECOGNIZED_WEBHOOK_TYPES and cashfree_order_id is None:
        logger.warning("cashfree_webhook_malformed_payload", reason="missing_order_id")
        raise HTTPException(status_code=400, detail="Payload is missing data.order.order_id.")

    # TEMPORARY -- see app.services.cashfree_webhook_diagnostics for scope and
    # removal condition. Called directly here (not via the live-mode-only
    # `process_live_webhook` dispatch) so it runs exactly once per delivery
    # regardless of `SHOPIFY_LIVE_MODE` -- production evidence showed the
    # live-mode-gated version never ran because this deployment's payment
    # webhook took the non-live-mode path below. Never changes signature
    # verification, deduplication, or acknowledgement behavior.
    if event_type in RECOGNIZED_WEBHOOK_TYPES:
        await log_cashfree_payload_shape(session, str(event_type), payload)

    if settings.SHOPIFY_LIVE_MODE:
        # API-first: signature already verified above. Payment state is read
        # live from Cashfree, so this event needs no OMS-side effect; it is
        # acknowledged and de-duplicated by (type, cf_payment_id) only. The
        # payload is neither stored nor processed.
        live_payment_id = payment_data.get("cf_payment_id")
        await process_live_webhook(
            session=session,
            provider="cashfree",
            topic=str(event_type) if event_type else "unknown",
            delivery_id=(
                f"{event_type}:{live_payment_id}"
                if live_payment_id is not None
                else hashlib.sha256(raw_body).hexdigest()
            ),
            payload=payload,
        )
        return {"success": True}

    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.CASHFREE)
    if integration is None:
        raise HTTPException(status_code=404, detail="Cashfree integration is not configured.")

    cf_payment_id = payment_data.get("cf_payment_id")
    webhook_service = WebhookService(session)
    event, created = await webhook_service.ingest(
        integration_id=integration.id,
        event_type=str(event_type) if event_type else "unknown",
        payload=payload,
        # Cashfree's own documented idempotency guidance: track
        # cf_payment_id and process it only once, regardless of retries
        # — see app.integrations.cashfree.normalizer/docs/integrations/
        # cashfree.md. Falls back to the generic content-hash idempotency
        # key (WebhookService.compute_fallback_event_id) when absent —
        # e.g. for a test/unrecognized delivery with no cf_payment_id.
        external_event_id=str(cf_payment_id) if cf_payment_id is not None else None,
        external_resource_id=cashfree_order_id,
    )
    # Captured now, not read off `event` again after the `rollback()` below
    # -- a rollback expires every attribute on an already-loaded ORM object,
    # so reading `event.id` afterward silently triggers an implicit refresh
    # query, which async SQLAlchemy cannot run outside its own greenlet
    # context (`MissingGreenlet`). That masked the real processing error
    # with an unrelated crash and left the `WebhookEvent` stuck PROCESSING.
    event_id = event.id
    if not created:
        logger.info("cashfree_webhook_duplicate_ignored", webhook_event_id=str(event_id))
        return {"success": True}

    if event_type not in RECOGNIZED_WEBHOOK_TYPES:
        await webhook_service.mark_ignored(event_id, reason=f"unrecognized_event_type:{event_type}")
        logger.warning("cashfree_webhook_unrecognized_type", event_type=event_type)
        return {"success": True}

    # Guaranteed non-None: `event_type` is one of the three recognized
    # payment-outcome types, and the check above already rejected (400)
    # a recognized type with no order_id before this point.
    assert cashfree_order_id is not None

    await webhook_service.mark_processing(event_id)

    precise_payment_data = extract_payment_data(precise_payload)
    amount = extract_decimal_amount(precise_payment_data, "payment_amount")
    method = payment_data.get("payment_method")
    method_name = next(iter(method), None) if isinstance(method, dict) else None
    # Sanitized transaction record — the gateway/error details Cashfree
    # sent, never `customer_details` (PII already unavoidably captured on
    # `WebhookEvent.payload`; no reason to duplicate it here too).
    transaction_payload: dict[str, Any] = {
        "type": event_type,
        "event_time": payload.get("event_time"),
        "payment": {k: v for k, v in payment_data.items() if k != "payment_method"}
        | ({"payment_method": method_name} if method_name else {}),
        "payment_gateway_details": extract_gateway_details(payload),
        "error_details": extract_error_details(payload),
    }

    try:
        result = await CashfreePaymentService(session).apply_payment_event(
            cashfree_order_id=cashfree_order_id,
            cf_payment_id=str(cf_payment_id) if cf_payment_id is not None else None,
            raw_status=payment_data.get("payment_status"),
            amount=amount,
            currency=payment_data.get("payment_currency"),
            payment_method_name=method_name,
            paid_at=parse_iso_datetime(payment_data.get("payment_time")),
            raw_payload=transaction_payload,
        )
    except Exception as exc:  # noqa: BLE001 - persisted before Cashfree is told to retry
        await session.rollback()
        await webhook_service.mark_failed(event_id, error_message=str(exc))
        logger.error(
            "cashfree_webhook_processing_failed", webhook_event_id=str(event_id), error=str(exc)
        )
        raise HTTPException(status_code=500, detail="Internal error processing webhook.") from exc

    if result.applied:
        await webhook_service.mark_processed(event_id)
    else:
        await webhook_service.mark_ignored(event_id, reason=result.reason or "not_applied")
        logger.warning(
            "cashfree_webhook_not_applied",
            webhook_event_id=str(event_id),
            reason=result.reason,
        )

    return {"success": True}


@router.post("/settlement", status_code=200)
async def receive_cashfree_settlement_webhook(
    request: Request,
    x_webhook_signature: str | None = Header(default=None, alias="x-webhook-signature"),
    x_webhook_timestamp: str | None = Header(default=None, alias="x-webhook-timestamp"),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    """Settlement status webhooks (SETTLEMENT_INITIATED / _SUCCESS /
    _FAILED / _REVERSED). Same signature verification over the RAW body as
    the payment webhook. Updates only the settlement lot's status/UTR and
    its lines' status (never backwards, idempotent) and links bank evidence
    by UTR; it does NOT mark anything bank-confirmed by itself.
    """
    raw_body = await request.body()
    secret = resolve_webhook_secret(
        client_secret=settings.CASHFREE_CLIENT_SECRET,
        webhook_secret=settings.CASHFREE_WEBHOOK_SECRET,
    )
    if not verify_webhook_signature(
        raw_body=raw_body,
        timestamp=x_webhook_timestamp,
        signature=x_webhook_signature,
        secret=secret,
    ):
        logger.warning("cashfree_settlement_webhook_rejected", reason="invalid_signature")
        raise HTTPException(status_code=401, detail="Invalid or missing webhook signature.")
    try:
        payload = json.loads(raw_body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object payload.")

    event_type = payload.get("type")
    if event_type not in SETTLEMENT_WEBHOOK_TYPES or settings.SHOPIFY_LIVE_MODE:
        # Acked so Cashfree does not retry; nothing is applied or fabricated.
        logger.info("cashfree_settlement_webhook_ignored", event_type=str(event_type))
        return {"success": True}

    settlement = (payload.get("data") or {}).get("settlement") or {}
    settlement_id = settlement.get("settlement_id") or settlement.get("cf_settlement_id")
    if not settlement_id:
        raise HTTPException(status_code=400, detail="Payload is missing data.settlement.id.")

    event_id: Any = None
    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.CASHFREE)
    if integration is not None:
        webhook_service = WebhookService(session)
        event, created = await webhook_service.ingest(
            integration_id=integration.id,
            event_type=str(event_type),
            payload=payload,
            external_event_id=f"{event_type}:{settlement_id}:{payload.get('event_time') or ''}",
            external_resource_id=str(settlement_id),
        )
        event_id = event.id
        if not created:
            return {"success": True}
        await webhook_service.mark_processing(event_id)

    try:
        result = await CashfreeGatewaySyncService(session).apply_settlement_webhook(payload)
    except Exception as exc:  # noqa: BLE001 - recorded, then Cashfree is told to retry
        await session.rollback()
        if integration is not None and event_id is not None:
            await WebhookService(session).mark_failed(event_id, error_message=str(exc))
        logger.error("cashfree_settlement_webhook_failed", error=type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal error processing webhook.") from exc

    if integration is not None and event_id is not None:
        service = WebhookService(session)
        if result.get("applied"):
            await service.mark_processed(event_id)
        else:
            await service.mark_ignored(event_id, reason=str(result.get("reason") or "not_applied"))
    return {"success": True}
