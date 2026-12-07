"""Applying a stored courier webhook delivery again, safely.

A delivery is claimed with one conditional update before it is processed, so two
processes never apply it at the same time. Applying is idempotent (tracking
events and stock movements have once-only protection). The stored payload is
never changed, and automatic attempts stop after `MAX_ATTEMPTS`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import WebhookEventStatus
from app.models.integration import Integration, IntegrationCode, WebhookEvent
from app.services.audit_service import AuditService
from app.services.webhook_service import WebhookService

logger = get_logger(__name__)

COURIERS = {IntegrationCode.SHIPROCKET: "Shiprocket", IntegrationCode.NIMBUSPOST: "NimbusPost"}
UNMATCHED = "no_matching_shipment:"
INGESTION_OFF = "tracking_ingestion_off"
STALE_AFTER = timedelta(minutes=5)
MAX_ATTEMPTS = 5
_IN_PROGRESS = (WebhookEventStatus.RECEIVED, WebhookEventStatus.PROCESSING)


def stale_condition():  # noqa: ANN201
    cutoff = datetime.now(UTC) - STALE_AFTER
    return and_(WebhookEvent.status.in_(_IN_PROGRESS), WebhookEvent.updated_at < cutoff)


def needs_action_condition():  # noqa: ANN201
    """Failed, unmatched or stale: nothing more happens without a retry."""
    return or_(
        WebhookEvent.status == WebhookEventStatus.FAILED,
        and_(
            WebhookEvent.status == WebhookEventStatus.IGNORED,
            WebhookEvent.error_message.like(f"{UNMATCHED}%"),
        ),
        stale_condition(),
    )


def is_stale(event: WebhookEvent) -> bool:
    return event.status in _IN_PROGRESS and datetime.now(UTC) - event.updated_at > STALE_AFTER


def courier_may_retry(event: WebhookEvent) -> bool:
    """A repeat sent by the courier is processed only when the first attempt
    failed or was interrupted, and attempts remain."""
    interrupted = event.status == WebhookEventStatus.FAILED or is_stale(event)
    return interrupted and event.retry_count < MAX_ATTEMPTS


async def claim(
    session: AsyncSession, event_id: uuid.UUID, status: WebhookEventStatus, attempts: int
) -> bool:
    """Takes the delivery for processing. Only one caller can win. Commits."""
    result = await session.execute(
        update(WebhookEvent)
        .where(
            WebhookEvent.id == event_id,
            WebhookEvent.status == status,
            WebhookEvent.retry_count == attempts,
        )
        .values(
            status=WebhookEventStatus.PROCESSING,
            retry_count=attempts + 1,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount == 1


async def apply_delivery(
    session: AsyncSession,
    code: IntegrationCode,
    event_type: str,
    payload: dict[str, Any],
    received_at: datetime,
) -> Any | None:
    """The same processing the webhook endpoint does. None: unsupported type."""
    from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
    from app.services.shiprocket_webhook_service import ShiprocketWebhookService

    if code == IntegrationCode.SHIPROCKET:
        return await ShiprocketWebhookService(session).apply_tracking_webhook(
            payload, received_at=received_at
        )
    service = NimbusPostWebhookService(session)
    handler = {
        "tracking.updated": service.apply_tracking_webhook,
        "order.updated": service.apply_order_updated_webhook,
        "order.created": service.apply_order_created_webhook,
    }.get(event_type)
    return None if handler is None else await handler(payload)


async def process_claimed(
    session: AsyncSession,
    code: IntegrationCode,
    event_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    received_at: datetime,
) -> tuple[str, Any]:
    """("applied"|"unmatched"|"failed", match result). The delivery must have
    been claimed by this caller."""
    webhooks = WebhookService(session)
    if not settings.COURIER_TRACKING_INGESTION_ENABLED:
        await webhooks.mark_ignored(event_id, reason=f"{UNMATCHED}{INGESTION_OFF}")
        return "unmatched", None
    try:
        match = await apply_delivery(session, code, event_type, payload, received_at)
    except Exception as exc:  # noqa: BLE001 - kept on the delivery for staff
        await session.rollback()
        await webhooks.mark_failed(event_id, error_message=str(exc))
        logger.exception("courier_delivery_reprocessing_failed", webhook_event_id=str(event_id))
        return "failed", None
    if match is None:
        await webhooks.mark_ignored(event_id, reason=f"unsupported_event_type:{event_type}")
        return "unmatched", None
    if match.matched:
        await webhooks.mark_processed(event_id)
        return "applied", match
    await webhooks.mark_ignored(event_id, reason=f"{UNMATCHED}{match.match_strategy}")
    return "unmatched", match


async def recover_stale(session_factory: Any, *, limit: int = 100) -> dict[str, int]:
    """Reprocesses interrupted deliveries (stuck RECEIVED or PROCESSING)."""
    result = {"applied": 0, "unmatched": 0, "failed": 0, "gave_up": 0, "skipped": 0}
    if settings.SHOPIFY_LIVE_MODE or not settings.COURIER_TRACKING_INGESTION_ENABLED:
        return result
    async with session_factory() as session:
        stuck = (
            await session.execute(
                select(WebhookEvent, Integration.code)
                .join(Integration, Integration.id == WebhookEvent.integration_id)
                .where(Integration.code.in_(list(COURIERS)), stale_condition())
                .order_by(WebhookEvent.received_at, WebhookEvent.id)
                .limit(limit)
            )
        ).all()
        queue = [
            (e.id, e.status, e.retry_count, code, e.event_type, dict(e.payload), e.received_at)
            for e, code in stuck
        ]
    for event_id, status, attempts, code, event_type, payload, received_at in queue:
        async with session_factory() as session:
            if not await claim(session, event_id, status, attempts):
                result["skipped"] += 1
                continue
            if attempts >= MAX_ATTEMPTS:
                await WebhookService(session).mark_failed(
                    event_id,
                    error_message=f"processing_interrupted: gave up after {attempts} attempts",
                )
                result["gave_up"] += 1
                continue
            outcome, _ = await process_claimed(
                session, code, event_id, event_type, payload, received_at
            )
            result[outcome] += 1
            await AuditService(session).record(
                user=None,
                action="courier.webhook_recovered",
                entity_type="webhook_event",
                entity_id=str(event_id),
                new_value={"outcome": outcome, "attempt": attempts + 1},
            )
            await session.commit()
    return result
