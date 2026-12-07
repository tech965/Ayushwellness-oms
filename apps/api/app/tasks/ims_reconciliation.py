"""Daily, read-only stock integrity check for warehouse 402.

It only reads, in a read-only transaction, and only logs. It never repairs
stock and does not depend on any stock automation setting: checking is always
safe. A finding is logged at ERROR level (`stock_reconciliation_findings`); a
check that could not run is logged and raised so the task shows as failed.
"""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.services.ims_reconciliation import read_only, reconcile
from app.workers.celery_app import celery_app

logger = get_logger(__name__)
WAREHOUSE_CODE = "402"


async def run_check() -> dict:
    async with AsyncSessionLocal() as session, read_only(session):
        result = await reconcile(session, WAREHOUSE_CODE)
    if result["ok"]:
        logger.info(
            "stock_reconciliation_ok",
            warehouse=result["warehouse"],
            checked_at=result["checked_at"],
            items_with_balance=result["items_with_balance"],
            total_units=result["total_units"],
            shipment_movements=result["shipment_movements"],
        )
    else:
        logger.error("stock_reconciliation_findings", **result)
    return result


async def _run() -> dict:
    try:
        return await run_check()
    except Exception:
        logger.exception("stock_reconciliation_failed", warehouse=WAREHOUSE_CODE)
        raise


@celery_app.task(name="ims.reconcile_warehouse_stock_daily")
def reconcile_warehouse_stock_task() -> dict:
    return asyncio.run(run_with_cleanup(_run()))
