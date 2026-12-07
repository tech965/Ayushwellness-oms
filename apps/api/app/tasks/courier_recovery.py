"""Celery tasks for courier webhooks, activation reporting and the optional
scheduled Shiprocket tracking refresh."""

from __future__ import annotations

import asyncio

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.models.enums import SyncType
from app.models.integration import IntegrationCode
from app.repositories.integration import IntegrationRepository
from app.services.courier_recovery_service import recover_stale
from app.services.ims_shipment_stock_service import courier_controls, publish_own_state
from app.workers.celery_app import SHIPROCKET_QUEUE, celery_app

logger = get_logger(__name__)


async def _recover() -> None:
    result = await recover_stale(AsyncSessionLocal)
    if any(result.values()):
        logger.warning("courier_deliveries_recovered", **result)


@celery_app.task(name="couriers.recover_deliveries")
def recover_courier_deliveries_task() -> None:
    asyncio.run(run_with_cleanup(_recover()))


async def _heartbeat() -> None:
    logger.info("courier_controls", **courier_controls())
    async with AsyncSessionLocal() as session:
        await publish_own_state(session)


@celery_app.task(name="ims.activation_heartbeat")
def activation_heartbeat_task() -> None:
    asyncio.run(run_with_cleanup(_heartbeat()))


def tracking_schedule_allowed() -> bool:
    return bool(
        settings.SHIPROCKET_TRACKING_SCHEDULE_ENABLED
        and settings.COURIER_TRACKING_INGESTION_ENABLED
        and not settings.SHOPIFY_LIVE_MODE
    )


async def _schedule_tracking() -> str | None:
    from app.core.exceptions import ConflictError
    from app.services.sync_service import SyncService

    async with AsyncSessionLocal() as session:
        integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHIPROCKET)
        if integration is None or not integration.enabled:
            return None
        try:
            job = await SyncService(session).start_sync(
                integration_id=integration.id,
                sync_type=SyncType.INCREMENTAL,
                entity_type="tracking",
            )
        except ConflictError:  # a refresh is already queued or running
            return None
        return str(job.id)


@celery_app.task(name="shiprocket.scheduled_tracking")
def scheduled_tracking_task() -> None:
    """Off unless SHIPROCKET_TRACKING_SCHEDULE_ENABLED is set; returns without
    touching the database or Shiprocket otherwise."""
    if not tracking_schedule_allowed():
        return
    job_id = asyncio.run(run_with_cleanup(_schedule_tracking()))
    if job_id:
        from app.tasks.shiprocket_sync import refresh_tracking_task

        refresh_tracking_task.apply_async(args=[job_id], queue=SHIPROCKET_QUEUE)
