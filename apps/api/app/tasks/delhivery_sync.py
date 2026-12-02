"""Celery task: the scheduled Delhivery tracking poll.

Does nothing — no database access, no network — unless `DELHIVERY_SYNC_ENABLED`
is on and a token is configured, and is skipped entirely in live-data mode
(external data is not persisted there). See `app.integrations.delhivery.sync`.
"""

from __future__ import annotations

import asyncio

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.integrations.delhivery.client import DelhiveryClient
from app.integrations.delhivery.config import DelhiveryConfig
from app.integrations.delhivery.sync import poll_tracking
from app.workers.celery_app import SYNC_TASK_SOFT_TIME_LIMIT, SYNC_TASK_TIME_LIMIT, celery_app

logger = get_logger(__name__)

_MIN_REQUEST_INTERVAL_SECONDS = 0.5


def is_enabled() -> bool:
    return bool(
        settings.DELHIVERY_SYNC_ENABLED
        and not settings.SHOPIFY_LIVE_MODE
        and DelhiveryConfig.from_settings() is not None
    )


async def _poll() -> dict:
    config = DelhiveryConfig.from_settings()
    assert config is not None
    # A fresh client per run: the worker runs each task in its own event loop.
    client = DelhiveryClient(config, min_interval_seconds=_MIN_REQUEST_INTERVAL_SECONDS)
    try:
        async with AsyncSessionLocal() as session:
            stats = await poll_tracking(session, client)
    finally:
        await client.aclose()
    return stats.as_dict()


@celery_app.task(
    name="delhivery.poll_tracking",
    soft_time_limit=SYNC_TASK_SOFT_TIME_LIMIT,
    time_limit=SYNC_TASK_TIME_LIMIT,
)
def poll_delhivery_tracking_task() -> dict | None:
    if not is_enabled():
        return None
    return asyncio.run(run_with_cleanup(_poll()))
