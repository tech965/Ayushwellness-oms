"""Stock Delivered: read-only customer shipment visibility for the IMS.

STRICTLY READ ONLY. Reads `Shipment`, `ShipmentEvent`, `Order`, `OrderItem`,
`ProductVariant`/`Product`, `Courier` and the Shiprocket `Integration` row
that the existing Shiprocket sync/webhook paths already wrote. Never writes
to any table, never calls Shiprocket and never touches stock.

One row per shipment (one AWB). Shipment contents:

* `Shipment` has no per-line table, so no parcel's contents are recorded.
  When the order has exactly ONE shipment record, its lines are shown with
  quantities BASED ON ORDER ITEMS (the existing Shiprocket order push sends
  every order line). Those rows carry `contents_from_order_items=True`.
  This is an inference, not a check of what was physically packed.
* When an order has several shipment records (split, re-shipped or a
  cancelled first attempt), the parcel contents are NOT recorded anywhere:
  the row says so (`contents_from_order_items=False`), lists the order lines as
  *ordered* quantities only, and never assigns them to this AWB.

Repeated order lines for the same product are summed once per product, so
quantities are never duplicated by a join.

Warehouse: every customer shipment originates from warehouse 402 (business
rule). This page only DISPLAYS that. Stock for those dispatches is moved only
by `ims_shipment_stock_service` (off unless activated), never by this page.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import NotFoundError, ValidationError
from app.integrations.delhivery.normalizer import normalize_status as normalize_delhivery_status
from app.integrations.nimbuspost.normalizer import normalize_tracking_status_code
from app.integrations.shiprocket.normalizer import normalize_shipment_status
from app.models.courier import Courier
from app.models.enums import ShipmentStatus
from app.models.integration import Integration, IntegrationCode
from app.models.order import Order, OrderItem
from app.models.product import Product, ProductVariant
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_service import day_range_utc

DISPATCH_WAREHOUSE_CODE = "402"
MAX_PAGE_SIZE = 100

STATUS_GROUPS: dict[str, tuple[ShipmentStatus, ...]] = {
    "pending": (ShipmentStatus.PENDING,),
    "dispatched": (ShipmentStatus.PICKED_UP,),
    "in_transit": (ShipmentStatus.IN_TRANSIT,),
    "out_for_delivery": (ShipmentStatus.OUT_FOR_DELIVERY,),
    "delivered": (ShipmentStatus.DELIVERED,),
    "ndr": (ShipmentStatus.NDR,),
    "rto": (ShipmentStatus.RTO_INITIATED, ShipmentStatus.RTO_DELIVERED),
    "cancelled": (ShipmentStatus.CANCELLED,),
}
_GROUP_OF = {s: g for g, statuses in STATUS_GROUPS.items() for s in statuses}
DATE_FIELDS = ("dispatch", "delivered")
_LATER_THAN_PICKUP = {
    ShipmentStatus.IN_TRANSIT,
    ShipmentStatus.OUT_FOR_DELIVERY,
    ShipmentStatus.DELIVERED,
    ShipmentStatus.NDR,
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _conditions(
    *,
    q: str | None,
    courier_id: uuid.UUID | None,
    date_field: str,
    date_from: date | None,
    date_to: date | None,
) -> list:
    conds: list = []
    if q and q.strip():
        like = f"%{q.strip()}%"
        product_match = exists(
            select(OrderItem.id)
            .outerjoin(ProductVariant, ProductVariant.id == OrderItem.product_variant_id)
            .outerjoin(Product, Product.id == ProductVariant.product_id)
            .where(
                OrderItem.order_id == Shipment.order_id,
                or_(
                    OrderItem.product_name.ilike(like),
                    OrderItem.sku.ilike(like),
                    Product.title.ilike(like),
                    Product.title_override.ilike(like),
                ),
            )
        )
        order_match = exists(
            select(Order.id).where(Order.id == Shipment.order_id, Order.order_number.ilike(like))
        )
        conds.append(or_(Shipment.awb.ilike(like), order_match, product_match))
    if courier_id:
        conds.append(Shipment.courier_id == courier_id)
    if date_from or date_to:
        if date_field not in DATE_FIELDS:
            raise ValidationError(f"date_field must be one of: {', '.join(DATE_FIELDS)}.")
        column = Shipment.pickup_date if date_field == "dispatch" else Shipment.actual_delivery_date
        start, end = day_range_utc(date_from, date_to)
        if start:
            conds.append(column >= start)
        if end:
            conds.append(column < end)
    return conds


def _event_status(event: ShipmentEvent) -> ShipmentStatus | None:
    """Each courier's own mapping. NimbusPost events are read by their status
    code, never by Shiprocket's status words. Delhivery events are read by their
    own StatusType + Status table."""
    if event.source.startswith("delhivery"):
        raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        return normalize_delhivery_status(event.status or "", str(raw.get("StatusType") or ""))
    if event.source.startswith("nimbuspost"):
        raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        mapped = normalize_tracking_status_code(str(raw.get("status_code") or "").strip())
        if mapped is None and (event.status or "").strip().lower() == "cancelled":
            return ShipmentStatus.CANCELLED
        return mapped
    return normalize_shipment_status(event.status)


def _dispatch_date(events: list[ShipmentEvent], shipment: Shipment) -> tuple[str | None, str]:
    """Earliest pickup scan; otherwise the earliest later scan (pickup scan
    missed); otherwise the shipment record's own pickup date."""
    mapped = [(e.event_timestamp, _event_status(e)) for e in events]
    pickups = sorted(ts for ts, st in mapped if st == ShipmentStatus.PICKED_UP)
    if pickups:
        return pickups[0].isoformat(), "pickup_scan"
    later = sorted(ts for ts, st in mapped if st in _LATER_THAN_PICKUP)
    if later:
        return later[0].isoformat(), "first_later_scan"
    if shipment.pickup_date:
        return shipment.pickup_date.isoformat(), "shipment_record"
    return None, "not_available"


def _product_name(item: OrderItem) -> tuple[str, bool]:
    variant = item.product_variant
    product = variant.product if variant else None
    if product is None:
        return item.product_name, False
    name = product.title_override or product.title
    label = variant.title_override or variant.title
    if label and label.strip().lower() != "default title":
        name = f"{name} — {label}"
    return name, True


def _lines(order: Order | None) -> list[dict[str, Any]]:
    """Order lines summed once per product (variant, else SKU)."""
    grouped: dict[str, dict[str, Any]] = {}
    for item in order.items if order else []:
        key = str(item.product_variant_id) if item.product_variant_id else f"sku:{item.sku}"
        name, in_catalogue = _product_name(item)
        line = grouped.setdefault(
            key,
            {
                "product_name": name,
                "sku": item.sku,
                "in_catalogue": in_catalogue,
                "quantity": 0,
                "order_lines": 0,
            },
        )
        line["quantity"] += item.quantity
        line["order_lines"] += 1
    return sorted(grouped.values(), key=lambda line: line["product_name"])


async def list_delivered_shipments(
    session: AsyncSession,
    *,
    q: str | None = None,
    status: str | None = None,
    courier_id: uuid.UUID | None = None,
    date_field: str = "dispatch",
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    if status and status not in STATUS_GROUPS:
        raise ValidationError(f"status must be one of: {', '.join(STATUS_GROUPS)}.")
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))
    page = max(1, page)
    conds = _conditions(
        q=q, courier_id=courier_id, date_field=date_field, date_from=date_from, date_to=date_to
    )

    # Summary counts use every filter except status, so the cards stay usable as filters.
    counts = dict.fromkeys(STATUS_GROUPS, 0)
    for current, n in (
        await session.execute(
            select(Shipment.current_status, func.count())
            .where(*conds)
            .group_by(Shipment.current_status)
        )
    ).all():
        counts[_GROUP_OF.get(current, "pending")] += n

    if status:
        conds.append(Shipment.current_status.in_(STATUS_GROUPS[status]))
    total = (
        await session.execute(select(func.count()).select_from(Shipment).where(*conds))
    ).scalar_one()
    sort_key = func.coalesce(Shipment.pickup_date, Shipment.created_at)
    shipments = (
        (
            await session.execute(
                select(Shipment)
                .where(*conds)
                .options(
                    selectinload(Shipment.courier),
                    selectinload(Shipment.order)
                    .selectinload(Order.items)
                    .selectinload(OrderItem.product_variant)
                    .selectinload(ProductVariant.product),
                )
                .order_by(sort_key.desc(), Shipment.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )

    order_ids = {s.order_id for s in shipments}
    shipments_per_order: dict[Any, int] = (
        dict(
            (
                await session.execute(
                    select(Shipment.order_id, func.count())
                    .where(Shipment.order_id.in_(order_ids))
                    .group_by(Shipment.order_id)
                )
            ).all()
        )
        if order_ids
        else {}
    )
    events_by_shipment: dict[Any, list[ShipmentEvent]] = defaultdict(list)
    if shipments:
        for event in (
            await session.execute(
                select(ShipmentEvent)
                .where(ShipmentEvent.shipment_id.in_([s.id for s in shipments]))
                .order_by(ShipmentEvent.event_timestamp)
            )
        ).scalars():
            events_by_shipment[event.shipment_id].append(event)

    rows = []
    for s in shipments:
        events = events_by_shipment.get(s.id, [])
        latest = events[-1] if events else None
        siblings = shipments_per_order.get(s.order_id, 1)
        lines = _lines(s.order)
        from_order_items = siblings == 1 and bool(lines)
        dispatch_date, dispatch_source = _dispatch_date(events, s)
        rows.append(
            {
                "shipment_id": str(s.id),
                "order_id": str(s.order_id),
                "order_number": s.order.order_number if s.order else None,
                "awb": s.awb,
                "courier_name": s.courier.name if s.courier else None,
                "warehouse_code": DISPATCH_WAREHOUSE_CODE,
                "status": s.current_status.value,
                "status_group": _GROUP_OF.get(s.current_status, "pending"),
                "shipment_created_at": _iso(s.external_created_at or s.created_at),
                "dispatch_date": dispatch_date,
                "dispatch_date_source": dispatch_source,
                "expected_delivery_date": _iso(s.expected_delivery_date),
                "delivered_date": _iso(s.actual_delivery_date),
                "current_location": s.current_location,
                "latest_event": (
                    {
                        "status": latest.status,
                        "description": latest.description,
                        "location": latest.location,
                        "event_timestamp": _iso(latest.event_timestamp),
                    }
                    if latest
                    else None
                ),
                "event_count": len(events),
                "shipments_for_order": siblings,
                "contents_from_order_items": from_order_items,
                # Single-shipment rows: the order's items, taken as this
                # parcel's contents. Otherwise: the whole order's lines,
                # labelled as ordered, NOT as dispatched.
                "lines": lines,
                "dispatched_quantity": sum(line["quantity"] for line in lines)
                if from_order_items
                else None,
            }
        )

    return {
        "items": rows,
        "total_items": total,
        "page": page,
        "page_size": page_size,
        "summary": counts,
        "tracking_source": await tracking_source(session),
    }


async def tracking_source(session: AsyncSession) -> dict[str, Any] | None:
    integration = (
        await session.execute(
            select(Integration).where(Integration.code == IntegrationCode.SHIPROCKET)
        )
    ).scalar_one_or_none()
    if integration is None:
        return None
    return {
        "status": integration.status.value,
        "last_sync_at": _iso(integration.last_sync_at),
        "last_successful_sync_at": _iso(integration.last_successful_sync_at),
        "last_failure_at": _iso(integration.last_failure_at),
        "last_failure_message": integration.last_failure_message,
    }


async def courier_options(session: AsyncSession) -> list[dict[str, str]]:
    rows = (
        await session.execute(
            select(Courier.id, Courier.name)
            .where(exists(select(Shipment.id).where(Shipment.courier_id == Courier.id)))
            .order_by(Courier.name)
        )
    ).all()
    return [{"id": str(r[0]), "name": r[1]} for r in rows]


async def shipment_timeline(session: AsyncSession, shipment_id: uuid.UUID) -> dict[str, Any]:
    shipment = await session.get(Shipment, shipment_id)
    if shipment is None:
        raise NotFoundError("Shipment not found.")
    events = (
        (
            await session.execute(
                select(ShipmentEvent)
                .where(ShipmentEvent.shipment_id == shipment_id)
                .order_by(ShipmentEvent.event_timestamp.desc(), ShipmentEvent.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "shipment_id": str(shipment_id),
        "awb": shipment.awb,
        "events": [
            {
                "status": e.status,
                "mapped_status": (m.value if (m := _event_status(e)) else None),
                "description": e.description,
                "location": e.location,
                "courier_name": e.courier_name,
                "event_timestamp": _iso(e.event_timestamp),
                "source": e.source,
            }
            for e in events
        ],
    }
