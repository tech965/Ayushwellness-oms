"""Applies one normalized Delhivery scan to the OMS — and nothing else.

STOCK SAFETY: this module deliberately imports no inventory or IMS stock
code. A Delhivery scan never deducts, dispatches or restocks anything: it
does not call `InventoryService`, `run_shipment_stock_hook` or
`RTOService.verify_warehouse_receipt`. (The shared
`app.integrations.shiprocket.sync.apply_tracking_event` calls
`apply_dispatch` for dispatched statuses, which is exactly why Delhivery
has its own applier.) `tests/test_delhivery_tracking.py` pins this.

What it does, in order:
  1. append the `ShipmentEvent` once (idempotent on the event key; the
     shipment row is locked by `ShipmentService.add_tracking_event`, so the
     webhook and the poll cannot both insert the same scan);
  2. advance `Shipment.current_status` only when the scan is the newest one
     seen (an older scan arriving late must not move a shipment backwards);
  3. record first-value-wins milestone dates;
  4. record RTO state via `RTOService.process_courier_rto_status`, which only
     sets status fields (a physical-receipt check is a separate, manual step).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.integrations.delhivery.normalizer import COURIER_NAME
from app.models.enums import RTOStatus, ShipmentStatus
from app.models.mixins import SourceSystem
from app.models.shipment import Shipment
from app.repositories.courier import CourierRepository
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService

logger = get_logger(__name__)

_RTO_STATUS = {
    ShipmentStatus.RTO_INITIATED: RTOStatus.INITIATED,
    ShipmentStatus.RTO_DELIVERED: RTOStatus.RECEIVED,
}


_DISPATCHED = (
    ShipmentStatus.PICKED_UP,
    ShipmentStatus.IN_TRANSIT,
    ShipmentStatus.OUT_FOR_DELIVERY,
    ShipmentStatus.DELIVERED,
)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _milestones(shipment: Shipment, mapped_status: ShipmentStatus, when: datetime) -> dict:
    """First value wins, never overwritten (same rule as the other couriers;
    kept local so this module imports nothing from the stock code)."""
    updates: dict = {}
    if shipment.pickup_date is None and mapped_status in _DISPATCHED:
        updates["pickup_date"] = when
    if shipment.actual_delivery_date is None and mapped_status == ShipmentStatus.DELIVERED:
        updates["actual_delivery_date"] = when
    return updates


async def apply_delhivery_tracking_event(
    session: AsyncSession,
    shipment: Shipment,
    normalized: dict,
    *,
    shipment_service: ShipmentService,
    rto_service: RTOService,
    source: str,
) -> bool:
    """Returns True only when a genuinely new `ShipmentEvent` was stored; a
    replay (same event key) returns False and changes nothing."""
    shipment_id = shipment.id
    order_id = shipment.order_id
    awb = shipment.awb
    previous_update = shipment.last_tracking_update_at
    previous_location = shipment.current_location
    courier_id = shipment.courier_id
    event_ts = normalized["event_timestamp"]

    _, created = await shipment_service.add_tracking_event(
        shipment_id,
        external_event_id=normalized["external_event_id"],
        status=normalized["status"],
        location=normalized["location"],
        event_timestamp=event_ts,
        description=normalized["description"],
        courier_name=normalized["courier_name"],
        source=source,
        raw_payload=normalized["raw_payload"],
    )
    if not created:
        return False

    is_newest = previous_update is None or _utc(event_ts) >= _utc(previous_update)
    mapped_status = normalized["mapped_status"]
    updates: dict = {}

    if not is_newest:
        # `add_tracking_event` stamps every event onto the shipment; an older
        # scan must not overwrite what a newer one already set.
        updates["last_tracking_update_at"] = previous_update
        if previous_location:
            updates["current_location"] = previous_location

    if mapped_status is not None:
        updates.update(_milestones(shipment, mapped_status, event_ts))
        if is_newest:
            updates["current_status"] = mapped_status

    if courier_id is None:
        courier = await CourierRepository(session).get_by_name_ci(COURIER_NAME)
        if courier is not None:
            updates["courier_id"] = courier.id
            courier_id = courier.id

    if updates:
        await shipment_service.update_shipment(shipment_id, actor=None, **updates)

    rto_status = _RTO_STATUS.get(mapped_status) if mapped_status is not None else None
    if rto_status is not None and is_newest and awb:
        try:
            await rto_service.process_courier_rto_status(
                source_system=SourceSystem.DELHIVERY,
                external_id=awb,
                shipment_id=shipment_id,
                order_id=order_id,
                courier_id=courier_id,
                status=rto_status,
                external_reason=normalized["description"],
            )
        except Exception:  # noqa: BLE001 - RTO bookkeeping must never block tracking
            await session.rollback()
            logger.exception("delhivery_rto_status_failed", shipment_id=str(shipment_id))

    return True
