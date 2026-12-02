"""Celery task: retry safety net for automatic warehouse 402 shipment stock.

Tracking ingestion already triggers each shipment. This sweep covers runs that
were interrupted, shipments blocked by a problem since fixed (a SKU approved,
stock received) and late events. It returns at once, without touching the
database, unless the automation is activated on THIS service.
"""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.services.ims_shipment_stock_service import is_configured, sweep
from app.workers.celery_app import SYNC_TASK_SOFT_TIME_LIMIT, SYNC_TASK_TIME_LIMIT, celery_app

logger = get_logger(__name__)


async def _sweep() -> None:
    result = await sweep(AsyncSessionLocal)
    logger.info("ims_shipment_stock_sweep", **result)


@celery_app.task(
    name="ims.reconcile_shipment_stock",
    soft_time_limit=SYNC_TASK_SOFT_TIME_LIMIT,
    time_limit=SYNC_TASK_TIME_LIMIT,
)
def reconcile_shipment_stock_task() -> None:
    if not is_configured():
        return
    asyncio.run(run_with_cleanup(_sweep()))
