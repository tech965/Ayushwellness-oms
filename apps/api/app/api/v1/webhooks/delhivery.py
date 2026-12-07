"""Delhivery Scan Push webhook.

    POST /api/v1/webhooks/couriers/delhivery

Built for Delhivery's "HTTP 200 within 500 ms" expectation, so the request does
only cheap, durable work and the shipment update happens in Celery:

  1. off unless `DELHIVERY_WEBHOOK_ENABLED` (503, nothing stored);
  2. shared-secret check on a configurable custom header (401 otherwise) —
     see `app.integrations.delhivery.webhooks` (UNVERIFIED with Delhivery);
  3. parse the body (400 if it is not a JSON object);
  4. store a `WebhookEvent` keyed by the deterministic scan key, the SAME key
     the tracking poll uses, holding only the scan fields (no consignee data);
  5. enqueue `delhivery.process_event`; only then answer 200.

If the event cannot be stored or enqueued the answer is 5xx, so Delhivery
retries; the retry finds the stored event still RECEIVED and enqueues it again.
A redelivery of an event that is already being or has been handled is a plain
200 and changes nothing. Events that stay RECEIVED (for example the broker
failed) are re-driven by `webhooks.recover_stuck`, which hands Delhivery events
to the same processor.

Unusable bodies (no AWB, status or timestamp) are stored IGNORED and answered
200: a retry cannot make them usable.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import get_db
from app.integrations.delhivery.normalizer import (
    extract_webhook_identifiers,
    normalize_webhook,
    sanitize_webhook_payload,
)
from app.integrations.delhivery.webhooks import verify_webhook_secret
from app.models.enums import WebhookEventStatus
from app.models.integration import IntegrationCode
from app.repositories.integration import IntegrationRepository
from app.services.webhook_service import WebhookService
from app.tasks.delhivery_webhook import process_delhivery_event_task

router = APIRouter()
logger = get_logger(__name__)

EVENT_TYPE = "scan.push"
MAX_BODY_BYTES = 256 * 1024
_REDRIVE_STATUSES = (WebhookEventStatus.RECEIVED, WebhookEventStatus.FAILED)


def _parse_json_object(raw_body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


@router.post("/delhivery", status_code=200)
async def receive_delhivery_webhook(
    request: Request, session: AsyncSession = Depends(get_db)
) -> dict[str, bool]:
    if not settings.DELHIVERY_WEBHOOK_ENABLED:
        raise HTTPException(status_code=503, detail="Delhivery webhook is not enabled.")

    secret = (settings.DELHIVERY_WEBHOOK_SECRET or "").strip()
    provided = request.headers.get(settings.DELHIVERY_WEBHOOK_AUTH_HEADER)
    if not verify_webhook_secret(provided=provided, secret=secret):
        # Never log the header value, or whether it was present but wrong.
        logger.warning("delhivery_webhook_rejected", reason="invalid_or_missing_secret")
        raise HTTPException(status_code=401, detail="Invalid or missing webhook credentials.")

    raw_body = await request.body()
    if len(raw_body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large.")
    payload = _parse_json_object(raw_body)
    if payload is None:
        logger.warning("delhivery_webhook_malformed_payload")
        raise HTTPException(status_code=400, detail="Expected a JSON object payload.")

    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.DELHIVERY)
    if integration is None:
        raise HTTPException(status_code=404, detail="Delhivery integration is not configured.")
    integration_id = integration.id

    ids = extract_webhook_identifiers(payload)
    normalized = normalize_webhook(payload)
    stored_payload = sanitize_webhook_payload(payload)
    webhooks = WebhookService(session)

    try:
        event, created = await webhooks.ingest(
            integration_id=integration_id,
            event_type=EVENT_TYPE,
            payload=stored_payload,
            external_event_id=normalized["external_event_id"] if normalized else None,
            external_resource_id=ids["awb"],
        )
    except IntegrityError:
        # A concurrent identical delivery won the insert: treat this one as the duplicate.
        await session.rollback()
        existing_id = normalized["external_event_id"] if normalized else None
        event = (
            await webhooks.webhook_events.get_by_integration_and_external_event_id(
                integration_id=integration_id, external_event_id=existing_id
            )
            if existing_id
            else None
        )
        if event is None:
            logger.error("delhivery_webhook_ingest_failed")
            raise HTTPException(status_code=500, detail="Internal error storing webhook.") from None
        created = False

    # Plain values: ORM attributes may be expired by later commits/rollbacks.
    event_id = event.id
    status = event.status

    if normalized is None:
        if created:
            await webhooks.mark_ignored(event_id, reason="unusable_payload")
        logger.warning("delhivery_webhook_unusable_payload", webhook_event_id=str(event_id))
        return {"success": True}

    if not created and status not in _REDRIVE_STATUSES:
        logger.info("delhivery_webhook_duplicate_ignored", webhook_event_id=str(event_id))
        return {"success": True}

    try:
        # `retry=False`: if the broker is down, fail fast and let Delhivery retry,
        # rather than holding this request open past its response deadline.
        await run_in_threadpool(
            lambda: process_delhivery_event_task.apply_async(args=[str(event_id)], retry=False)
        )
    except Exception as exc:  # noqa: BLE001 - the event stays RECEIVED and is re-driven
        logger.error(
            "delhivery_webhook_enqueue_failed",
            webhook_event_id=str(event_id),
            error_type=type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="Webhook accepted but not queued.") from exc

    return {"success": True}
