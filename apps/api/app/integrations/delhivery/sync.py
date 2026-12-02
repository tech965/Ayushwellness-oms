"""Scheduled Delhivery tracking poll (read only, off by default).

Each run takes the next few batches of Delhivery shipments that are still in
flight, asks the Shipment Tracking API for them, and applies every scan through
`apply_delhivery_tracking_event` — the same applier and the same event key the
Scan Push webhook uses, so a scan that arrived by both routes is stored once.
Nothing here creates a shipment, and nothing here moves stock (see
`app.integrations.delhivery.tracking`).

Which shipments are polled: they have an AWB, are not DELIVERED / CANCELLED /
RTO_DELIVERED, were created within `DELHIVERY_SYNC_LOOKBACK_DAYS`, are not owned
by the Shiprocket or NimbusPost integrations, and are Delhivery's — their
`source_system` is delhivery, their courier is Delhivery, or Delhivery has
already sent a scan for them.

A run handles at most `MAX_BATCHES_PER_RUN` batches and stops early at its time
budget. Progress is a cursor on `Integration.configuration`, so successive runs
walk the whole set and wrap around. Auth failures and rate limiting stop the run
(every further call would fail the same way).

`dry_run=True` fetches and normalizes but writes nothing, and reports which
scans would be new and which status/type pairs are unmapped — for confirming the
status table against real Delhivery responses.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.integrations.delhivery.client import MAX_WAYBILLS_PER_CALL, DelhiveryClient
from app.integrations.delhivery.errors import DelhiveryApiError
from app.integrations.delhivery.normalizer import (
    SYNC_SOURCE,
    WEBHOOK_SOURCE,
    normalize_tracking_response,
)
from app.integrations.delhivery.tracking import apply_delhivery_tracking_event
from app.models.courier import Courier
from app.models.enums import ShipmentStatus
from app.models.integration import Integration, IntegrationCode
from app.models.mixins import SourceSystem
from app.models.shipment import Shipment, ShipmentEvent
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService

logger = get_logger(__name__)

POLL_STATE_KEY = "delhivery_poll_state"
MAX_BATCHES_PER_RUN = 8
TIME_BUDGET_SECONDS = 420
# A bad AWB can make Delhivery reject a whole batch; these retry AWB by AWB.
_BATCH_REJECTED = frozenset({"validation_error", "not_found"})
# Every further call in this run would fail the same way.
_STOP_ERRORS = frozenset({"authentication_error", "authorization_error", "http_429"})
_MAX_CONSECUTIVE_TRANSIENT_ERRORS = 3
_TERMINAL = (ShipmentStatus.DELIVERED, ShipmentStatus.CANCELLED, ShipmentStatus.RTO_DELIVERED)
_OTHER_COURIERS = (SourceSystem.SHIPROCKET, SourceSystem.NIMBUSPOST)


@dataclass
class PollStats:
    shipments_selected: int = 0
    batches: int = 0
    scans_seen: int = 0
    scans_created: int = 0
    scans_duplicate: int = 0
    scans_unknown_awb: int = 0
    awbs_without_data: int = 0
    errors: int = 0
    stopped_reason: str | None = None
    # (Status, StatusType) -> how many scans; `unmapped` lists the ones that move no state.
    status_counts: Counter = field(default_factory=Counter)
    unmapped: Counter = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {
            "shipments_selected": self.shipments_selected,
            "batches": self.batches,
            "scans_seen": self.scans_seen,
            "scans_created": self.scans_created,
            "scans_duplicate": self.scans_duplicate,
            "scans_unknown_awb": self.scans_unknown_awb,
            "awbs_without_data": self.awbs_without_data,
            "errors": self.errors,
            "stopped_reason": self.stopped_reason,
            "unmapped": {f"{s}|{t}": n for (s, t), n in self.unmapped.items()},
        }


def _candidates(*, lookback_days: int, now: datetime):
    delhivery_courier = exists().where(
        Courier.id == Shipment.courier_id,
        or_(
            func.lower(Courier.code) == "delhivery",
            func.lower(func.trim(Courier.name)) == "delhivery",
        ),
    )
    has_delhivery_scan = exists().where(
        ShipmentEvent.shipment_id == Shipment.id,
        ShipmentEvent.source.in_((WEBHOOK_SOURCE, SYNC_SOURCE)),
    )
    return select(Shipment).where(
        Shipment.awb.is_not(None),
        Shipment.current_status.not_in(_TERMINAL),
        Shipment.created_at >= now - timedelta(days=lookback_days),
        Shipment.shiprocket_shipment_id.is_(None),
        or_(Shipment.source_system.is_(None), Shipment.source_system.not_in(_OTHER_COURIERS)),
        or_(
            Shipment.source_system == SourceSystem.DELHIVERY,
            delhivery_courier,
            has_delhivery_scan,
        ),
    )


async def next_batch(
    session: AsyncSession,
    *,
    after: uuid.UUID | None,
    limit: int,
    lookback_days: int,
    now: datetime | None = None,
) -> list[Shipment]:
    """Up to `limit` shipments continuing after `after`, wrapping to the start."""
    base = _candidates(lookback_days=lookback_days, now=now or datetime.now(UTC))
    first: list[Shipment] = []
    if after is not None:
        first = list(
            (
                await session.execute(
                    base.where(Shipment.id > after).order_by(Shipment.id).limit(limit)
                )
            ).scalars()
        )
    if len(first) >= limit:
        return first
    taken = {s.id for s in first}
    rest = [
        s
        for s in (await session.execute(base.order_by(Shipment.id).limit(limit))).scalars()
        if s.id not in taken
    ]
    return first + rest[: limit - len(first)]


def _cursor(integration: Integration | None) -> uuid.UUID | None:
    raw = ((integration.configuration or {}) if integration else {}).get(POLL_STATE_KEY) or {}
    try:
        return uuid.UUID(raw["cursor"]) if raw.get("cursor") else None
    except (ValueError, TypeError, KeyError):
        return None


async def _save_state(
    session: AsyncSession,
    integration_id: uuid.UUID,
    *,
    cursor: uuid.UUID | None,
    stats: PollStats,
    now: datetime,
) -> None:
    integration = await session.get(Integration, integration_id, populate_existing=True)
    if integration is None:
        return
    config = dict(integration.configuration or {})
    config[POLL_STATE_KEY] = {
        "cursor": str(cursor) if cursor else None,
        "last_run_at": now.isoformat(),
        "last_run": stats.as_dict(),
    }
    integration.configuration = config
    integration.last_sync_at = now
    if stats.stopped_reason in _STOP_ERRORS:
        integration.last_failure_at = now
        integration.last_failure_message = (
            f"Delhivery tracking poll stopped: {stats.stopped_reason}"
        )
    elif stats.stopped_reason is None and stats.errors == 0:
        integration.last_successful_sync_at = now
    await session.commit()


async def _fetch(client: DelhiveryClient, awbs: list[str]) -> list[dict]:
    """Events for these AWBs. A batch Delhivery rejects is retried AWB by AWB so
    one bad number cannot hide the rest; an AWB it rejects alone just has no
    data (the caller counts those)."""
    try:
        return normalize_tracking_response(await client.track(waybills=awbs))
    except DelhiveryApiError as exc:
        if exc.error_type not in _BATCH_REJECTED:
            raise
        if len(awbs) == 1:
            return []
    events: list[dict] = []
    for awb in awbs:
        try:
            events.extend(normalize_tracking_response(await client.track(waybills=[awb])))
        except DelhiveryApiError as exc:
            if exc.error_type not in _BATCH_REJECTED:
                raise
    return events


async def poll_tracking(
    session: AsyncSession,
    client: DelhiveryClient,
    *,
    dry_run: bool = False,
    batch_size: int | None = None,
    max_batches: int = MAX_BATCHES_PER_RUN,
    time_budget_seconds: float = TIME_BUDGET_SECONDS,
    lookback_days: int | None = None,
) -> PollStats:
    stats = PollStats()
    started = time.monotonic()
    now = datetime.now(UTC)
    size = max(1, min(batch_size or settings.DELHIVERY_TRACKING_BATCH_SIZE, MAX_WAYBILLS_PER_CALL))
    lookback = lookback_days or settings.DELHIVERY_SYNC_LOOKBACK_DAYS

    integration = (
        await session.execute(
            select(Integration).where(Integration.code == IntegrationCode.DELHIVERY)
        )
    ).scalar_one_or_none()
    integration_id = integration.id if integration else None
    cursor = _cursor(integration)

    shipments = await next_batch(
        session, after=cursor, limit=size * max_batches, lookback_days=lookback, now=now
    )
    stats.shipments_selected = len(shipments)
    # Plain values up front: commits inside the loop expire ORM instances.
    by_awb = {s.awb: s.id for s in shipments if s.awb}
    ordered_awbs = list(by_awb)
    last_id: uuid.UUID | None = shipments[-1].id if shipments else None

    shipment_service = ShipmentService(session)
    rto_service = RTOService(session)
    transient = 0

    for start in range(0, len(ordered_awbs), size):
        if time.monotonic() - started > time_budget_seconds:
            stats.stopped_reason = "time_budget"
            break
        awbs = ordered_awbs[start : start + size]
        try:
            events = await _fetch(client, awbs)
        except DelhiveryApiError as exc:
            stats.errors += 1
            logger.warning("delhivery_poll_batch_failed", error_type=exc.error_type)
            if exc.error_type in _STOP_ERRORS:
                stats.stopped_reason = exc.error_type
                break
            transient += 1
            if transient >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                stats.stopped_reason = "repeated_errors"
                break
            continue
        transient = 0
        stats.batches += 1
        returned = {e["awb"] for e in events}
        stats.awbs_without_data += len([a for a in awbs if a not in returned])

        for event in events:
            stats.scans_seen += 1
            key = (event["status"], event["status_type"])
            stats.status_counts[key] += 1
            if event["mapped_status"] is None:
                stats.unmapped[key] += 1
            shipment_id = by_awb.get(event["awb"])
            if shipment_id is None:
                stats.scans_unknown_awb += 1
                continue
            if dry_run:
                known = (
                    await session.execute(
                        select(func.count())
                        .select_from(ShipmentEvent)
                        .where(
                            ShipmentEvent.shipment_id == shipment_id,
                            ShipmentEvent.external_event_id == event["external_event_id"],
                        )
                    )
                ).scalar_one()
                stats.scans_duplicate += 1 if known else 0
                stats.scans_created += 0 if known else 1
                continue
            try:
                shipment = await session.get(Shipment, shipment_id, populate_existing=True)
                if shipment is None:
                    continue
                created = await apply_delhivery_tracking_event(
                    session,
                    shipment,
                    event,
                    shipment_service=shipment_service,
                    rto_service=rto_service,
                    source=SYNC_SOURCE,
                )
            except Exception as exc:  # noqa: BLE001 - one bad scan must not stop the run
                await session.rollback()
                stats.errors += 1
                logger.error("delhivery_poll_scan_failed", error_type=type(exc).__name__)
                continue
            if created:
                stats.scans_created += 1
            else:
                stats.scans_duplicate += 1

    if not dry_run and integration_id is not None:
        # Wrap the cursor once a run reaches the end of the set.
        reached_end = stats.stopped_reason is None and len(shipments) < size * max_batches
        await _save_state(
            session,
            integration_id,
            cursor=None if reached_end else last_id,
            stats=stats,
            now=now,
        )
    logger.info(
        "delhivery_poll_finished",
        dry_run=dry_run,
        **{k: v for k, v in stats.as_dict().items() if isinstance(v, int)},
    )
    return stats
