"""Celery task: process one stored Delhivery Scan Push `WebhookEvent`.

The HTTP receiver only authenticates, stores the event durably and enqueues it
here; the shipment is matched and updated by this task. Safe to run more than
once for the same event (webhook redelivery, Celery redelivery, the stuck-event
sweeper): the scan is stored once by its event key, so a repeat changes nothing.
Never touches stock (see `app.integrations.delhivery.tracking`).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.models.enums import WebhookEventStatus
from app.services.delhivery_webhook_service import DelhiveryWebhookService
from app.services.webhook_service import WebhookService
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

_DONE = (WebhookEventStatus.PROCESSED, WebhookEventStatus.IGNORED)


async def process_delhivery_event(session_factory: Any, webhook_event_id: uuid.UUID) -> str:
    """Returns the outcome: `processed`, `ignored`, `already_done` or `disabled`.
    Raises on a processing failure (the event is marked FAILED first)."""
    async with session_factory() as session:
        webhooks = WebhookService(session)
        event = await webhooks.get_event(webhook_event_id)
        event_id = event.id  # plain value: safe to read after a rollback
        if event.status in _DONE:
            return "already_done"
        if not settings.DELHIVERY_WEBHOOK_ENABLED:
            # Left RECEIVED so nothing is lost if processing is switched on later.
            logger.info("delhivery_event_not_processed_disabled", webhook_event_id=str(event_id))
            return "disabled"

        payload = event.payload
        await webhooks.mark_processing(event_id)
        try:
            result = await DelhiveryWebhookService(session).apply(payload)
        except Exception as exc:  # noqa: BLE001 - persisted, then re-raised for Celery's retry
            await session.rollback()
            logger.error(
                "delhivery_event_processing_failed",
                webhook_event_id=str(event_id),
                error_type=type(exc).__name__,
            )
            await webhooks.mark_failed(event_id, error_message=type(exc).__name__)
            raise

        if result.matched:
            await webhooks.mark_processed(event_id)
            return "processed"
        await webhooks.mark_ignored(
            event_id, reason=f"no_matching_shipment:{result.match_strategy}"
        )
        logger.warning(
            "delhivery_event_unmatched",
            webhook_event_id=str(event_id),
            match_strategy=result.match_strategy,
        )
        return "ignored"


@celery_app.task(name="delhivery.process_event", bind=True, max_retries=5)
def process_delhivery_event_task(self, webhook_event_id: str) -> str:
    logger.info("delhivery_event_task_started", webhook_event_id=webhook_event_id)
    try:
        return asyncio.run(
            run_with_cleanup(
                process_delhivery_event(AsyncSessionLocal, uuid.UUID(webhook_event_id))
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries)) from exc
