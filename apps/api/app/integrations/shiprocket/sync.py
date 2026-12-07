"""OMS-shipment-driven tracking refresh.

Unlike NDR (a genuine provider-paginated list, routed through the
generic `SyncService.execute_sync` loop — see `app.integrations.entity_sync`),
Shiprocket has no documented "list every shipment that changed since X"
feed: the OMS already knows which AWBs it holds. This module composes
`SyncService`'s lifecycle primitives (`record_progress`/`record_error`)
directly, the same way `app.tasks.retry_processing` does, rather than
going through the generic provider-paginated `fetch()` loop — one set of
`SyncJob` primitives, two different looping strategies depending on
which side owns the record list.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.integrations.shiprocket.adapter import ShiprocketAdapter
from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER, extract_tracking_events
from app.models.enums import RTOStatus, ShipmentStatus
from app.models.integration import Integration, SyncJob
from app.models.mixins import SourceSystem
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.courier import CourierRepository
from app.services.ims_shipment_stock_service import run_shipment_stock_hook
from app.services.inventory_service import InventoryService
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService
from app.services.sync_service import SyncService

logger = get_logger(__name__)

RTO_STATUS_FROM_SHIPMENT_STATUS: dict[ShipmentStatus, RTOStatus] = {
    ShipmentStatus.RTO_INITIATED: RTOStatus.INITIATED,
    ShipmentStatus.RTO_DELIVERED: RTOStatus.RECEIVED,
}

# A shipment reaching any of these means the courier has physically taken
# the order out for delivery -- the "dispatched" signal that triggers
# `InventoryService.apply_dispatch`. Idempotent per (order, variant), so
# it's safe to keep firing as the shipment advances through later statuses.
_DISPATCHED_STATUSES = (
    ShipmentStatus.PICKED_UP,
    ShipmentStatus.IN_TRANSIT,
    ShipmentStatus.OUT_FOR_DELIVERY,
    ShipmentStatus.DELIVERED,
)

_TERMINAL_STATUSES = (
    ShipmentStatus.DELIVERED,
    ShipmentStatus.CANCELLED,
    ShipmentStatus.RTO_DELIVERED,
)


def _as_utc(value: datetime) -> datetime:
    """Courier timestamps are parsed without a time zone; stored ones are
    loaded with one. Comparing the two raises TypeError, which made a late or
    repeated pickup scan fail. A missing zone is read as UTC, as when stored."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def is_older_than_stored(
    session: AsyncSession, shipment_id: uuid.UUID, event_timestamp: datetime
) -> bool:
    """Whether a courier scan with a known meaning is already stored with a later
    time than this one."""
    from app.services.ims_shipment_stock_service import scan_status

    later = (
        await session.execute(
            select(ShipmentEvent).where(
                ShipmentEvent.shipment_id == shipment_id,
                ShipmentEvent.event_timestamp > _as_utc(event_timestamp),
            )
        )
    ).scalars()
    return any(scan_status(event) is not None for event in later)


def milestone_timestamp_updates(
    shipment: Shipment,
    *,
    mapped_status: ShipmentStatus | None,
    event_timestamp,
    expected_delivery_date=None,
) -> dict:
    """`pickup_date`/`actual_delivery_date`/`expected_delivery_date` are
    "first value wins, never overwritten" milestones -- a duplicate
    replay of an already-processed event, or a genuinely new event that
    happens to arrive out of chronological order (e.g. a delayed pickup
    scan reaching the OMS after a later in-transit/delivered update
    already did), must never move or erase a timestamp this shipment
    already has. Checking the *current* value on `shipment` (not
    `created`/some separate "is this a duplicate" flag) makes both cases
    safe with one guard: if it's already set, this call contributes
    nothing, regardless of why it was called again.

    `pickup_date` is set on the first event in `_DISPATCHED_STATUSES`
    (not only literal `PICKED_UP`) so a shipment whose first-ever ingested
    event is already IN_TRANSIT/OUT_FOR_DELIVERY/DELIVERED (a missed
    pickup scan) still gets a pickup timestamp, reusing the exact set
    `InventoryService.apply_dispatch` already keys its own "has this
    shipment been dispatched" decision on -- never a second, separately
    reasoned definition of "pickup happened."

    Returns a dict suitable for `ShipmentService.update_shipment(**updates)`
    -- empty when nothing newly qualifies. Never raises.
    """
    updates: dict = {}
    if (
        shipment.pickup_date is None
        and mapped_status is not None
        and mapped_status in _DISPATCHED_STATUSES
    ):
        updates["pickup_date"] = event_timestamp
    if (
        shipment.actual_delivery_date is None
        and mapped_status is not None
        and mapped_status == ShipmentStatus.DELIVERED
    ):
        updates["actual_delivery_date"] = event_timestamp
    if shipment.expected_delivery_date is None and expected_delivery_date is not None:
        updates["expected_delivery_date"] = expected_delivery_date
    return updates


async def apply_tracking_event(
    session: AsyncSession,
    shipment: Shipment,
    normalized: dict,
    *,
    shipment_service: ShipmentService,
    rto_service: RTOService,
    inventory_service: InventoryService,
    source: str = "shiprocket",
    source_system: str = "shiprocket",
) -> bool:
    """One normalized tracking event (the shape `TRACKING_NORMALIZER.
    normalize_event`/a webhook-flavored equivalent both produce) -> the
    same OMS writes every tracking source needs: append the
    `ShipmentEvent` (idempotent), advance `Shipment.current_status` when
    the event maps to a known status, derive an `RTO` row when that
    status is `RTO_INITIATED`/`RTO_DELIVERED`, and move OMS-tracked stock
    (dispatch decrement / RTO restock) accordingly. Shared by
    `refresh_tracking` (pull), `app.services.shiprocket_webhook_service`
    (push/webhook) AND `app.services.nimbuspost_webhook_service` (Module
    5) so every ingestion path, for every courier, can never silently
    diverge in behaviour. Returns True only when a genuinely new
    `ShipmentEvent` was created — a duplicate replay (same
    external_event_id, or same (status, event_timestamp) when no id is
    available) returns False.

    `source_system` (default `"shiprocket"`, unchanged for every
    existing call site) is the `RTO.source_system`/`external_id` key
    `process_courier_rto_status` upserts under -- it must match the
    courier that actually produced this event, not be hardcoded, so a
    NimbusPost-derived RTO is never recorded as if it were Shiprocket's.
    """
    if normalized["event_timestamp"] is None:
        return False

    # An older scan arriving late (a retry, a replay, a refresh) is stored, but
    # never moves the shipment's status or return state backwards.
    older = await is_older_than_stored(session, shipment.id, normalized["event_timestamp"])

    _, created = await shipment_service.add_tracking_event(
        shipment.id,
        external_event_id=normalized["external_event_id"],
        status=normalized["status"],
        location=normalized["location"],
        event_timestamp=normalized["event_timestamp"],
        description=normalized["description"],
        courier_name=normalized["courier_name"],
        source=source,
        raw_payload=normalized["raw_payload"],
    )

    mapped_status = normalized["mapped_status"]
    if mapped_status is not None:
        milestone_updates = milestone_timestamp_updates(
            shipment,
            mapped_status=mapped_status,
            event_timestamp=normalized["event_timestamp"],
            expected_delivery_date=normalized.get("expected_delivery_date"),
        )
        status_update = {} if older else {"current_status": mapped_status}
        if status_update or milestone_updates:
            await shipment_service.update_shipment(
                shipment.id, actor=None, **status_update, **milestone_updates
            )

    # Copy the real event times onto the denormalised columns analytics
    # reads. Only ever the courier's own event timestamp -- never "now".
    # Pickup keeps the EARLIEST pickup scan; delivery the first DELIVERED.
    event_ts = normalized["event_timestamp"]
    stamps: dict[str, datetime] = {}
    if mapped_status == ShipmentStatus.PICKED_UP and (
        shipment.pickup_date is None or _as_utc(event_ts) < _as_utc(shipment.pickup_date)
    ):
        stamps["pickup_date"] = event_ts
    if mapped_status == ShipmentStatus.DELIVERED and shipment.actual_delivery_date is None:
        stamps["actual_delivery_date"] = event_ts
    if shipment.courier_id is None and normalized.get("courier_name"):
        courier = await CourierRepository(session).get_by_name_ci(normalized["courier_name"])
        if courier is not None:
            stamps["courier_id"] = courier.id
    if stamps:
        await shipment_service.update_shipment(shipment.id, actor=None, **stamps)

    if mapped_status in _DISPATCHED_STATUSES:
        try:
            await inventory_service.apply_dispatch(
                order_id=shipment.order_id, shipment_id=shipment.id
            )
        except Exception:  # noqa: BLE001 - stock tracking must never block tracking ingestion
            await session.rollback()
            logger.exception(
                "inventory_dispatch_failed", shipment_id=str(shipment.id), source=source
            )

    rto_status = RTO_STATUS_FROM_SHIPMENT_STATUS.get(mapped_status)
    if rto_status is not None and not older:
        # No dedicated RTO listing endpoint was confirmed for Shiprocket
        # (see docs/integrations/shiprocket.md) — RTO records are derived
        # from tracking events instead of a separate, unverified sync path.
        # `process_courier_rto_status` is the ONE place every ingestion
        # path (this method -- shared by webhook + scheduled pull-sync --
        # and `ShiprocketService.refresh_tracking_for_shipment`'s manual
        # refresh) derives RTO state (Module 1 requirement 2); it never
        # restocks directly off a courier status (Module 1 requirement 1
        # — see `RTOService.verify_warehouse_receipt`), so no
        # `apply_rto_restock` call belongs here any more.
        try:
            await rto_service.process_courier_rto_status(
                source_system=source_system,
                external_id=shipment.awb,
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                courier_id=shipment.courier_id,
                status=rto_status,
                external_reason=normalized["description"],
            )
        except Exception:  # noqa: BLE001 - stock tracking must never block tracking ingestion
            await session.rollback()
            logger.exception(
                "rto_status_processing_failed", shipment_id=str(shipment.id), source=source
            )

    return created


TRACKING_CURSOR_KEY = "tracking_refresh_cursor"
# These mean every further request in this batch would fail the same way.
_STOP_BATCH_ERROR_TYPES = frozenset({"authentication_error", "authorization_error"})


async def next_tracking_batch(
    session: AsyncSession, integration_id: uuid.UUID | None, batch_size: int
) -> list[Shipment]:
    """Up to `batch_size` unfinished shipments with an AWB, continuing after the
    last one the previous batch reached and wrapping round to the start, so every
    shipment is reached in turn however many there are."""
    base = select(Shipment).where(
        Shipment.awb.is_not(None),
        Shipment.current_status.not_in(_TERMINAL_STATUSES),
        # Another courier's AWB means nothing to Shiprocket.
        or_(
            Shipment.source_system.is_(None),
            Shipment.source_system != SourceSystem.NIMBUSPOST,
        ),
    )
    after = None
    if integration_id is not None:
        integration = await session.get(Integration, integration_id)
        raw = ((integration.configuration or {}) if integration else {}).get(TRACKING_CURSOR_KEY)
        try:
            after = uuid.UUID(raw) if raw else None
        except ValueError:
            after = None
    first = []
    if after is not None:
        first = list(
            (
                await session.execute(
                    base.where(Shipment.id > after).order_by(Shipment.id).limit(batch_size)
                )
            ).scalars()
        )
    rest = []
    if len(first) < batch_size:
        taken = {s.id for s in first}
        rest = [
            s
            for s in (
                await session.execute(base.order_by(Shipment.id).limit(batch_size))
            ).scalars()
            if s.id not in taken
        ][: batch_size - len(first)]
    return first + rest


async def _save_tracking_cursor(
    session: AsyncSession, integration_id: uuid.UUID | None, last: uuid.UUID | None
) -> None:
    if integration_id is None:
        return
    integration = await session.get(Integration, integration_id)
    if integration is None:
        return
    config = dict(integration.configuration or {})
    if last is None:
        config.pop(TRACKING_CURSOR_KEY, None)
    else:
        config[TRACKING_CURSOR_KEY] = str(last)
    integration.configuration = config
    await session.commit()


async def refresh_tracking(
    session: AsyncSession,
    sync_job_id: uuid.UUID,
    adapter: ShiprocketAdapter,
    *,
    batch_size: int | None = None,
    pause_seconds: float | None = None,
    time_budget_seconds: float | None = None,
) -> None:
    """Refresh ONE batch of unfinished shipments (see `next_tracking_batch`).

    A full pass over thousands of shipments cannot finish inside the worker's
    time limit, so each run handles a small batch, paced between requests,
    stops early when its time budget is used, and records where it stopped.
    Login or permission failures stop the batch: they would fail every request.
    """
    sync_service = SyncService(session)
    shipment_service = ShipmentService(session)
    rto_service = RTOService(session)
    inventory_service = InventoryService(session)
    size = max(1, batch_size or settings.SHIPROCKET_TRACKING_BATCH_SIZE)
    pause = (
        settings.SHIPROCKET_TRACKING_PAUSE_SECONDS if pause_seconds is None else pause_seconds
    )
    budget = (
        settings.SHIPROCKET_TRACKING_TIME_BUDGET_SECONDS
        if time_budget_seconds is None
        else time_budget_seconds
    )

    job = await session.get(SyncJob, sync_job_id)
    integration_id = job.integration_id if job is not None else None
    shipments = await next_tracking_batch(session, integration_id, size)
    targets = [(s, s.id, s.awb) for s in shipments]
    rolled_back = False

    updated_count = 0
    failed_count = 0
    processed = 0
    last_done: uuid.UUID | None = None
    started = time.monotonic()

    for index, (loaded, shipment_id, awb) in enumerate(targets):
        if time.monotonic() - started > budget:
            logger.info("shiprocket_tracking_batch_time_budget_reached", processed=processed)
            break
        if index and pause > 0:
            await asyncio.sleep(pause)
        try:
            assert awb is not None  # guaranteed by the query filter above
            # A rollback after an earlier shipment's failure expires every loaded
            # object, which then fails on access: re-read from then on.
            shipment = (
                await session.get(Shipment, shipment_id, populate_existing=True)
                if rolled_back
                else loaded
            )
            if shipment is None:
                continue
            raw_response = await adapter.get_tracking(awb)
            any_new_event = False

            for raw_event in extract_tracking_events(raw_response):
                normalized = TRACKING_NORMALIZER.normalize_event(raw_event)
                created = await apply_tracking_event(
                    session,
                    shipment,
                    normalized,
                    shipment_service=shipment_service,
                    rto_service=rto_service,
                    inventory_service=inventory_service,
                )
                any_new_event = any_new_event or created

            if any_new_event:
                updated_count += 1
            await run_shipment_stock_hook(session, shipment_id)

        except IntegrationError as exc:
            await session.rollback()
            rolled_back = True
            if exc.details.get("error_type") in _STOP_BATCH_ERROR_TYPES:
                # Progress so far is kept; the caller records this as the failure.
                await sync_service.record_progress(
                    sync_job_id, received=processed, updated=updated_count, failed=failed_count
                )
                await _save_tracking_cursor(session, integration_id, last_done)
                raise
            failed_count += 1
            await _record_tracking_error(sync_service, sync_job_id, awb, exc)
        except Exception as exc:  # noqa: BLE001 - one bad shipment must not kill the job
            await session.rollback()
            rolled_back = True
            failed_count += 1
            await _record_tracking_error(sync_service, sync_job_id, awb, exc)
        processed += 1
        last_done = shipment_id

    finished_pass = processed == len(targets) and len(targets) < size
    await _save_tracking_cursor(session, integration_id, None if finished_pass else last_done)
    await sync_service.record_progress(
        sync_job_id,
        received=processed,
        updated=updated_count,
        failed=failed_count,
    )


async def _record_tracking_error(
    sync_service: SyncService, sync_job_id: uuid.UUID, awb: str | None, exc: Exception
) -> None:
    error_type = (
        exc.details.get("error_type", "integration_error")
        if isinstance(exc, IntegrationError)
        else "validation_error"
    )
    await sync_service.record_error(
        sync_job_id,
        entity_type="tracking",
        external_id=awb,
        error_type=error_type,
        error_message=getattr(exc, "message", None) or str(exc),
    )
