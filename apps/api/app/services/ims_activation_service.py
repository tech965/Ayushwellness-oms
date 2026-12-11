"""Cross-process activation check for warehouse 402 shipment stock.

The API and the worker each read their OWN settings and report them to one
shared table. Courier stock moves only while both have reported, recently, the
same enabled configuration running the same stock rules. A missing table, a
missing or old report, or any difference means nothing moves.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tables import table_exists
from app.models.ims_stock_activation import ImsStockActivationState

# Change this whenever the stock rules change, so that an API and a worker
# running different rules refuse to move stock.
STOCK_RULES_VERSION = "2026-12-11.1"  # Picked Up only; pickup-time boundary
ROLES = ("api", "worker")
HEARTBEAT_SECONDS = 300
REPORT_TTL = timedelta(minutes=15)

_role = "api"


def set_process_role(role: str) -> None:
    global _role
    if role not in ROLES:
        raise ValueError(role)
    _role = role


def process_role() -> str:
    return _role


def fingerprint(values: dict[str, Any]) -> str:
    body = json.dumps({**values, "rules": STOCK_RULES_VERSION}, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


async def ready(session: AsyncSession) -> bool:
    return await table_exists(session, ImsStockActivationState.role)


async def publish(session: AsyncSession, *, mine: str, enabled: bool) -> None:
    """Records this process's own configuration. Commits."""
    if not await ready(session):
        return
    now = datetime.now(UTC)
    row = (
        await session.execute(
            select(ImsStockActivationState)
            .where(ImsStockActivationState.role == process_role())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    unchanged = bool(row and row.enabled and enabled and row.fingerprint == mine)
    since = row.enabled_since if unchanged else (now if enabled else None)
    if row is None:
        row = ImsStockActivationState(role=process_role())
        session.add(row)
    row.fingerprint, row.enabled, row.enabled_since, row.seen_at = mine, enabled, since, now
    try:
        await session.commit()
    except IntegrityError:  # another process of this role created the row first
        await session.rollback()


async def agreement(session: AsyncSession, mine: str) -> tuple[list[str], datetime | None]:
    """(why the two processes do not agree, since when they have agreed)."""
    if not await ready(session):
        return [
            "The activation state table is missing (run database migrations up to e5b1d7f3a9c4)."
        ], None
    rows = {
        r.role: r
        for r in (
            await session.execute(
                select(ImsStockActivationState).execution_options(populate_existing=True)
            )
        ).scalars()
    }
    problems: list[str] = []
    since: list[datetime] = []
    for role, name in (("api", "API"), ("worker", "worker")):
        row = rows.get(role)
        if row is None:
            problems.append(f"The {name} has not reported its stock settings.")
        elif datetime.now(UTC) - row.seen_at > REPORT_TTL:
            problems.append(f"The {name} has not reported its stock settings recently.")
        elif not row.enabled:
            problems.append(f"The {name} reports that automation is off or incomplete.")
        elif row.fingerprint != mine:
            problems.append(f"The {name} has different stock settings or code.")
        elif row.enabled_since is not None:
            since.append(row.enabled_since)
    if problems:
        return problems, None
    return [], max(since).replace(microsecond=0) if since else None
